"""The engine-notice record: what a reload applied, written by the component that applied it.

The property under test is not "a file appears" but the meaning the reader relies on:

* a line exists  -> a bare model id moved to another engine, with who/when/from/to;
* no line        -> nothing moved;
* a broken write -> the reload still succeeds (bookkeeping must never fail a reload).

Measured motivation (2026-12-10): a flip and its revert were applied twice by Guardian's
admin reload while caretaker refused the same catalogue file, and nothing recorded that
routing had moved — a monitor on another host could not tell a deliberate hold from a
broken caretaker, and spent a day misattributing it.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.gateway import engine_notices as notices


def _entries(**defaults: str | None) -> dict[str, dict[str, object]]:
    return {
        name: ({"default_engine": engine} if engine is not None else {"brand": "x"})
        for name, engine in defaults.items()
    }


def test_a_snapshot_records_the_effective_default() -> None:
    """An entry without `default_engine` resolves to llama, so that is its effective value.

    Recording only the explicit ones looked tidier and lost the transition this module
    exists to catch (review, 2026-12-10).
    """
    snapshot = notices.snapshot_default_engines(
        _entries(a="strata", b=None, c="basalt")
    )

    assert snapshot == {"a": "strata", "b": "llama", "c": "basalt"}


def test_gaining_an_explicit_default_is_a_routing_change() -> None:
    """implicit llama -> explicit strata moves traffic for a bare id that always existed."""
    changes = notices.default_engine_changes(
        notices.snapshot_default_engines({"m": {}}),
        notices.snapshot_default_engines({"m": {"default_engine": "strata"}}),
    )

    assert changes == [{"model": "m", "engine_from": "llama", "engine_to": "strata"}]


def test_losing_an_explicit_default_is_a_routing_change() -> None:
    """The other direction: dropping the key silently returns the id to llama."""
    changes = notices.default_engine_changes(
        notices.snapshot_default_engines({"m": {"default_engine": "strata"}}),
        notices.snapshot_default_engines({"m": {}}),
    )

    assert changes == [{"model": "m", "engine_from": "strata", "engine_to": "llama"}]


def test_a_snapshot_survives_an_opaque_or_missing_catalogue() -> None:
    assert notices.snapshot_default_engines(None) == {}
    assert notices.snapshot_default_engines(object()) == {}
    assert notices.snapshot_default_engines({"m": "not-a-mapping"}) == {}


def test_a_changed_default_is_reported_with_both_ends() -> None:
    changes = notices.default_engine_changes(
        {"qwen4": "strata", "other": "strata"}, {"qwen4": "basalt", "other": "strata"}
    )

    assert changes == [
        {"model": "qwen4", "engine_from": "strata", "engine_to": "basalt"}
    ]


def test_an_added_or_removed_model_is_not_a_routing_change() -> None:
    """The question is "did traffic for a name I already use move", not "what is new"."""
    changes = notices.default_engine_changes(
        {"gone": "strata"}, {"qwen4": "strata", "gone": "strata"}
    )

    assert changes == []


def test_recording_appends_one_json_line_per_change(tmp_path: Path) -> None:
    target = tmp_path / "engine-notices.jsonl"
    changes = [
        {"model": "a", "engine_from": "strata", "engine_to": "basalt"},
        {"model": "b", "engine_from": "strata", "engine_to": "llama"},
    ]

    written = notices.record_changes(
        changes,
        by="tmp-flip-reload",
        hold_until="2026-12-10T04:39:00+00:00",
        path=target,
        at="2026-12-10T04:34:13+00:00",
    )

    assert written == 2
    lines = [json.loads(line) for line in target.read_text().splitlines()]
    assert [line["model"] for line in lines] == ["a", "b"]
    assert all(line["component"] == "guardian" for line in lines)
    assert all(line["by"] == "tmp-flip-reload" for line in lines)
    assert all(line["at"] == "2026-12-10T04:34:13+00:00" for line in lines)
    assert all(line["hold_until"] == "2026-12-10T04:39:00+00:00" for line in lines)


def test_nothing_changed_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "engine-notices.jsonl"

    assert notices.record_changes([], by="admin", path=target) == 0
    assert not target.exists(), "an empty change set must not create an empty record"


def test_a_failed_write_is_reported_and_swallowed(tmp_path: Path) -> None:
    """A reload that succeeded must never be reported as failed by its bookkeeping."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")

    written = notices.record_changes(
        [{"model": "a", "engine_from": "strata", "engine_to": "basalt"}],
        by="admin",
        path=blocker / "engine-notices.jsonl",
    )

    assert written == 0


def test_the_path_is_overridable_for_a_second_host(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.jsonl"
    monkeypatch.setenv("GUARDIAN_ENGINE_NOTICES_FILE", str(target))

    assert notices.notices_path() == target


# ── the read side: a consumer must not have to know this host's layout ──


def test_reading_returns_the_most_recent_records_oldest_first(tmp_path: Path) -> None:
    target = tmp_path / "engine-notices.jsonl"
    notices.record_changes(
        [{"model": f"m{i}", "engine_from": "strata", "engine_to": "basalt"} for i in range(3)],
        by="admin",
        path=target,
        at="2026-12-10T04:34:13+00:00",
    )

    records = notices.read_notices(limit=2, path=target)

    assert [record["model"] for record in records] == ["m1", "m2"]


def test_reading_a_missing_file_is_an_empty_list(tmp_path: Path) -> None:
    assert notices.read_notices(path=tmp_path / "absent.jsonl") == []


def test_a_torn_line_costs_one_record_not_the_read(tmp_path: Path) -> None:
    """The line-based format exists so a crash mid-write loses a record, not the file."""
    target = tmp_path / "engine-notices.jsonl"
    target.write_text(
        '{"model": "a", "engine_from": "strata", "engine_to": "basalt"}\n{"model": "b", "engi',
        encoding="utf-8",
    )

    records = notices.read_notices(path=target)

    assert [record["model"] for record in records] == ["a"]


def test_a_serialisation_error_does_not_escape_the_writer(tmp_path: Path) -> None:
    """Nit from review: a non-serialisable change must not 500 a reload that applied."""
    written = notices.record_changes(
        [{"model": "a", "engine_from": "strata", "engine_to": object()}],  # type: ignore[dict-item]
        by="admin",
        path=tmp_path / "engine-notices.jsonl",
    )

    assert written == 0


def test_appending_after_a_torn_line_keeps_the_new_record(tmp_path: Path) -> None:
    """A crash fragment must not swallow the record that lands after it (review finding)."""
    target = tmp_path / "engine-notices.jsonl"
    target.write_text('{"model": "old", "engi', encoding="utf-8")  # no trailing newline

    written = notices.record_changes(
        [{"model": "new", "engine_from": "strata", "engine_to": "basalt"}],
        by="admin",
        path=target,
    )

    assert written == 1
    records = notices.read_notices(path=target)
    assert [record["model"] for record in records] == ["new"]


def test_a_zero_limit_returns_no_records_never_the_history(tmp_path: Path) -> None:
    """`limit=0` is falsy, and the first version of the reader answered it with everything."""
    target = tmp_path / "engine-notices.jsonl"
    notices.record_changes(
        [{"model": f"m{i}", "engine_from": "strata", "engine_to": "basalt"} for i in range(5)],
        by="admin",
        path=target,
    )

    assert notices.read_notices(limit=0, path=target) == []
    assert notices.read_notices(limit=-3, path=target) == []
    assert len(notices.read_notices(limit=2, path=target)) == 2


def test_an_unresolvable_path_does_not_escape_the_writer(tmp_path: Path, monkeypatch) -> None:
    """A bad `~user` must not turn a finished reload into a failure (review finding)."""
    monkeypatch.setenv(
        "GUARDIAN_ENGINE_NOTICES_FILE", "~definitely-no-such-user-here/notices.jsonl"
    )

    written = notices.record_changes(
        [{"model": "a", "engine_from": "strata", "engine_to": "basalt"}],
        by="admin",
    )

    assert written == 0


def test_the_reader_returns_the_last_records_of_a_long_history(tmp_path: Path) -> None:
    """The cap bounds the tail that is read, not just the records that are returned."""
    target = tmp_path / "engine-notices.jsonl"
    with target.open("w", encoding="utf-8") as handle:
        for i in range(5000):
            handle.write(
                json.dumps(
                    {"model": f"m{i}", "engine_from": "strata", "engine_to": "basalt"}
                )
                + "\n"
            )

    records = notices.read_notices(limit=3, path=target)

    assert [record["model"] for record in records] == ["m4997", "m4998", "m4999"]


def test_the_reader_crosses_several_blocks_backwards(tmp_path: Path) -> None:
    """A tiny block size forces the multi-block path, which is where a fragment appears."""
    target = tmp_path / "engine-notices.jsonl"
    with target.open("w", encoding="utf-8") as handle:
        for i in range(40):
            handle.write(json.dumps({"model": f"m{i}"}) + "\n")

    lines = notices._tail_lines(target, 5, block=32)

    assert [json.loads(line)["model"] for line in lines] == ["m35", "m36", "m37", "m38", "m39"]


def test_the_reader_goes_through_the_tail_reader(tmp_path: Path, monkeypatch) -> None:
    """Wiring, not output: reverting to a whole-file read must fail a test.

    Correctness cannot distinguish the two implementations — the last N lines are the last
    N lines either way — so the property is pinned where it is observable: the reader must
    ask `_tail_lines` for the tail rather than materialise the file itself.
    """
    seen: list[tuple[Path, int]] = []

    def fake(path, cap, block=8192):
        seen.append((path, cap))
        return []

    monkeypatch.setattr(notices, "_tail_lines", fake)
    notices.read_notices(limit=7, path=tmp_path / "engine-notices.jsonl")

    assert seen == [(tmp_path / "engine-notices.jsonl", 7)]


def test_an_address_travels_with_the_record_verbatim(tmp_path: Path) -> None:
    """The advertised id is what a consumer compares against — no normalising on the way in."""
    target = tmp_path / "engine-notices.jsonl"

    notices.record_changes(
        [
            {
                "model": "qwen4-35b-a3b",
                "engine_from": "strata",
                "engine_to": "basalt",
                "address": "ai-kvm2-local/qwen/qwen4-35b-a3b",
            }
        ],
        by="admin",
        path=target,
    )

    record = notices.read_notices(path=target)[0]
    assert record["address"] == "ai-kvm2-local/qwen/qwen4-35b-a3b"
    assert record["model"] == "qwen4-35b-a3b"


# ── the hold declaration a consumer will parse ──


def test_the_unencoded_offset_is_repaired_rather_than_stored_broken() -> None:
    """`+` in a query string arrives as a space; the record must not keep it.

    Measured on production 2026-12-10 23:30Z: the stored value was
    "2026-12-10T23:35:04 00:00", which no consumer can parse.
    """
    assert (
        notices.normalize_hold_until("2026-12-10T23:35:04 00:00")
        == "2026-12-10T23:35:04+00:00"
    )


def test_a_hold_is_canonicalised_to_utc() -> None:
    assert (
        notices.normalize_hold_until("2026-12-10T23:35:04+02:00")
        == "2026-12-10T21:35:04+00:00"
    )
    assert (
        notices.normalize_hold_until("2026-12-10T23:35:04Z")
        == "2026-12-10T23:35:04+00:00"
    )
    assert (
        notices.normalize_hold_until("2026-12-10T23:35:04")
        == "2026-12-10T23:35:04+00:00"
    )


def test_an_unparseable_hold_is_rejected() -> None:
    """Better a 400 than a record a monitor cannot interpret."""
    import pytest

    with pytest.raises(ValueError):
        notices.normalize_hold_until("tomorrow-ish")


def test_no_hold_stays_none() -> None:
    assert notices.normalize_hold_until(None) is None
    assert notices.normalize_hold_until("   ") is None


def test_a_timestamp_that_overflows_on_the_way_to_utc_is_a_400_not_a_500() -> None:
    """`0001-01-01T00:00:00+01:00` parses fine and then overflows (review finding).

    A caller-supplied value must never reach the server as an uncaught exception.
    """
    import pytest

    for value in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-05:00"):
        with pytest.raises(ValueError):
            notices.normalize_hold_until(value)
