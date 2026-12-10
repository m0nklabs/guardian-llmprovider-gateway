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


def test_a_snapshot_records_only_explicit_default_engines() -> None:
    """A model that declares no default resolves implicitly; that is not a decision."""
    snapshot = notices.snapshot_default_engines(
        _entries(a="strata", b=None, c="basalt")
    )

    assert snapshot == {"a": "strata", "c": "basalt"}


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
