"""Durable notices for engine-routing changes that a reload actually applied.

Why this exists (2026-12-10): a `default_engine` flip and its revert were applied by
Guardian's admin reload while caretaker refused the same catalogue file outright, so
routing moved twice and no component wrote down that it had. The consumer of the bare
model id — a nightly automation on a different host — saw a failed run with a transport
error and could not distinguish "the engine was deliberately moved" from "caretaker is
broken". That ambiguity cost a day of misattribution.

The rule this module encodes: **the component that applies a change is the component that
records it.** A required notice (refuse the write when none is on file) was considered and
rejected — absence would then mean "the write was blocked", which proves nothing about
what is running. Write-on-accept keeps the meaning clean:

* a line exists  → the change landed, with who/when/from/to and an optional ``hold_until``;
* no line        → no change landed.

The record is append-only JSON Lines so a reader can tail it without parsing the whole
history, and a torn final line from a crash costs one record, not the file.

Nothing here may break a reload: every failure is logged and swallowed. A reload that
succeeded must not be reported as failed because its bookkeeping could not be written.
"""

from __future__ import annotations

import datetime as _datetime
import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app import paths
from app.gateway.engine_routing import DEFAULT_ENGINE

logger = logging.getLogger(__name__)

#: One JSON object per line. Read by an external monitor; written only from here.
NOTICES_FILENAME = "engine-notices.jsonl"


def notices_path() -> Path:
    """Where the notices are appended.

    ``GUARDIAN_ENGINE_NOTICES_FILE`` overrides the location (a second host, a test, a
    monitor that expects a different mount); the default sits beside the other runtime
    data so a deployment gets it without configuration.
    """
    override = os.getenv("GUARDIAN_ENGINE_NOTICES_FILE")
    if override:
        return Path(override).expanduser()
    return Path(paths.DATA_DIR) / NOTICES_FILENAME


def snapshot_default_engines(models: Any) -> dict[str, str]:
    """Map each catalogue model to the engine a BARE name resolves to, **effective value**.

    An entry without ``default_engine`` resolves to :data:`engine_routing.DEFAULT_ENGINE`,
    so that is what gets recorded rather than nothing. Omitting it looked tidier but lost
    exactly the transition this module exists to catch: a model gaining (or losing) an
    explicit default moves its traffic while staying present in the catalogue, and with the
    implicit side missing it never appears in the before/after intersection.

    Recording the effective value keeps that case visible, and ``default_engine_changes``
    still ignores a model that genuinely appears or disappears — it reports only names
    present in both snapshots, so the intersection does the excluding, not this function.
    """
    if not isinstance(models, Mapping):
        return {}
    snapshot: dict[str, str] = {}
    for name, entry in models.items():
        if not isinstance(name, str) or not isinstance(entry, Mapping):
            continue
        engine = entry.get("default_engine")
        if isinstance(engine, str) and engine.strip():
            snapshot[name] = engine.strip()
        else:
            snapshot[name] = DEFAULT_ENGINE
    return snapshot


def default_engine_changes(
    before: Mapping[str, str], after: Mapping[str, str]
) -> list[dict[str, str]]:
    """The models whose bare id would resolve to a different engine than before.

    A model that appears or disappears is NOT a routing change for an existing id, so it
    is deliberately not reported here: the question this answers is "did traffic for a
    name I already use move", and a new name has no traffic yet.
    """
    changes: list[dict[str, str]] = []
    for name in sorted(set(before) & set(after)):
        if before[name] != after[name]:
            changes.append(
                {"model": name, "engine_from": before[name], "engine_to": after[name]}
            )
    return changes


def record_changes(
    changes: list[dict[str, str]],
    *,
    by: str | None,
    hold_until: str | None = None,
    component: str = "guardian",
    path: Path | None = None,
    at: str | None = None,
) -> int:
    """Append one line per change; return how many were written.

    ``by`` is the admin label that applied the reload (Guardian already logs it, so it is
    the same name the operator sees). ``hold_until`` is the caller's declaration that this
    is a temporary hold rather than a lasting decision — the loader cannot derive it, and
    a monitor needs it to say "a tick may be skipped" instead of "this is now permanent".
    """
    if not changes:
        return 0
    timestamp = at or _datetime.datetime.now(_datetime.UTC).isoformat()
    target: Path | None = None
    try:
        # Resolution belongs INSIDE the guard: `Path.expanduser()` raises on an
        # unresolvable `~user`, and that would escape after routing already changed —
        # turning a bookkeeping failure into a failed reload, the one thing forbidden here.
        target = path or notices_path()
        # Serialisation lives INSIDE the guard: a change dict carrying something
        # non-serialisable must fail this write, not the reload that already applied.
        lines = [
            json.dumps(
                {
                    "at": timestamp,
                    "component": component,
                    "by": by,
                    "hold_until": hold_until,
                    **change,
                },
                sort_keys=True,
            )
            for change in changes
        ]
        target.parent.mkdir(parents=True, exist_ok=True)
        # A crash can leave a partial final line with no newline. Appending straight onto
        # it would glue the next record to that fragment, and `read_notices` would then
        # discard BOTH as one malformed line — while this function reported the new record
        # as written. Repair the boundary first: the fragment stays unreadable (it already
        # is), the new records start on a line of their own.
        needs_leading_newline = _ends_mid_line(target)
        payload = ("\n" if needs_leading_newline else "") + "\n".join(lines) + "\n"
        with target.open("a", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception as exc:  # noqa: BLE001 — see below, the contract is unconditional
        # The reload already succeeded; a monitor losing its evidence must not turn that
        # into a failed reload. Loud, because the evidence *is* the point of this module.
        #
        # Deliberately not `OSError`: a serialisation error raised by `json.dumps` above
        # would otherwise escape this module and 500 a reload that had already applied —
        # the exact failure this file exists to make impossible to be silent about. The
        # change dicts are strings today; "today" is not a guarantee worth a 500.
        logger.error(
            "ENGINE_NOTICE_WRITE_FAILED path=%s changes=%d error=%s",
            target if target is not None else (path or NOTICES_FILENAME),
            len(changes),
            exc,
        )
        return 0
    return len(lines)


def _ends_mid_line(target: Path) -> bool:
    """True when the file exists, is non-empty and does not end with a newline."""
    try:
        if target.stat().st_size == 0:
            return False
        with target.open("rb") as probe:
            probe.seek(-1, os.SEEK_END)
            return probe.read(1) != b"\n"
    except OSError:
        return False


def _tail_lines(target: Path, cap: int, block: int = 8192) -> list[str]:
    """The last ``cap`` lines, read BACKWARDS, allocating only the tail.

    The response limit used to bound the number of records but not the memory: every call
    read and split the whole append-only file. Reading the tail keeps a monitor's polling
    cheap however long the history grows.

    The first element is dropped when the scan did not reach the start of the file — that
    line is a fragment cut by the block boundary, and a fragment parses as garbage anyway.
    """
    with target.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        if position == 0:
            return []
        data = b""
        # One extra newline beyond `cap` means the block holds `cap` complete lines.
        while position > 0 and data.count(b"\n") <= cap:
            step = min(block, position)
            position -= step
            handle.seek(position)
            data = handle.read(step) + data
    lines = data.decode("utf-8", errors="replace").splitlines()
    if position > 0 and lines:
        lines = lines[1:]
    return lines[-cap:]


def read_notices(*, limit: int = 50, path: Path | None = None) -> list[dict[str, Any]]:
    """The most recent notices, oldest first, capped at ``limit``.

    Exists so a consumer never has to assume this host's layout: the file is an
    implementation detail, and the endpoint that exposes this is the interface. A
    malformed line (a torn write from a crash) is skipped rather than failing the read —
    losing one record is the reason the format is line-based in the first place.
    """
    try:
        target = path or notices_path()
        cap = int(limit)
    except Exception as exc:  # noqa: BLE001 — a monitoring read reports, never 500s
        logger.warning("ENGINE_NOTICE_READ_FAILED error=%s", exc)
        return []
    if cap <= 0:
        # Never the whole history: an append-only file grows without bound, and a caller
        # asking for zero records must not receive every record ever written.
        return []
    try:
        raw = _tail_lines(target, cap)
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("ENGINE_NOTICE_READ_FAILED path=%s error=%s", target, exc)
        return []
    records: list[dict[str, Any]] = []
    for line in raw:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def normalize_hold_until(value: str | None) -> str | None:
    """Canonical UTC form of a caller's hold declaration, or ``ValueError``.

    Measured on production 2026-12-10 23:30Z: an unencoded ``+00:00`` in the query string
    arrives as a SPACE (that is what ``+`` means there), and the record stored
    ``"2026-12-10T23:35:04 00:00"`` — a timestamp no consumer can parse. A reader that
    treats an unparseable hold as "no hold" would silently mis-report exactly the state
    this record exists to make visible.

    So the value is validated and re-emitted in one canonical shape, and a caller that sends
    something unparseable is told rather than recorded.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    # A bare trailing " 00:00" is the unencoded-offset case described above; treating it as
    # the offset it clearly is beats rejecting a caller for a URL-encoding slip.
    tail = text[-5:]
    if len(text) > 6 and text[-6] == " " and tail[2] == ":" and tail.replace(":", "").isdigit():
        text = f"{text[:-6]}+{tail}"
    try:
        parsed = _datetime.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_datetime.UTC)
        # Conversion lives inside the guard: `0001-01-01T00:00:00+01:00` parses cleanly and
        # then overflows on the way to UTC, which would escape as a 500 from a caller-supplied
        # value. A timestamp this file cannot represent is an invalid parameter, not a bug.
        return parsed.astimezone(_datetime.UTC).isoformat()
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError(
            "hold_until must be a representable ISO-8601 timestamp "
            "(URL-encode a '+' offset, or send 'Z')"
        ) from exc
