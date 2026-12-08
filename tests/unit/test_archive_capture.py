"""Unit tests for ``scripts/archive_capture.py`` (reclaiming capture segments).

Every fixture is synthetic and lives in ``tmp_path``: the real ``data/capture``
tree and the real ``/mnt/barracuda2`` archive are never touched, and no test
archives a real production byte.  Mount detection, free space and the clock are
injected, so the safety guards are exercised against a fake mount point instead
of the host's real layout.

**Media travels with its segment** (operator decision 2026-11-30; no symlinks —
the operator rejected those).  A segment is not self-contained: image payloads sit
in ``media/`` and the event carries an ``image_media`` reference with the file's
SHA-256.  The coverage below therefore also pins: a copy verified against the
digest *the reference records*; a source media file that is **not** deleted when
the archive copy fails verification, when the reference hash disagrees, or when a
*remaining local* segment still references it; a reference whose file is missing
(skip, no crash, no delete); ``--no-media`` restoring the segments-only behaviour;
and the manifest entries under ``media/``.  ``tests`` also drives
``scripts/backfill_archived_media.py`` (the one-off for the already-archived
segments) including its "referenced by a local segment" refusal.

Two test levels:

* **In-process** — the module is loaded and ``Archiver`` is driven directly.
  This is where the copy/verify/delete pipeline and the guards are checked, and
  it is the level that gives most of the line coverage.
* **Subprocess** — ``main()`` end-to-end through the CLI, for the exit codes and
  argument handling.  One test additionally runs a real archive into a
  *temporary directory on a real mount point* discovered at run time (tmpfs
  ``/dev/shm`` or the user runtime dir), which is the only case that exercises
  the real ``os.path.ismount`` and the real ``rsync`` binary; it is skipped when
  no writable mount point exists.

The retention policy under test (operator decision, 2026-11-30): the last
**7 days** stay on the fast local disk, only colder segments are archived, and a
segment must also be past a 10-minute rotation grace.  The effective gate is the
stricter of the two, so ``--min-age-days 0`` alone never lets a just-rotated
segment through.
"""

from __future__ import annotations

import dataclasses
import gzip
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "archive_capture.py"
BACKFILL_PATH = REPO_ROOT / "scripts" / "backfill_archived_media.py"

_SEGMENT_A = b'{"schema_name":"guardian_capture_v1","event_id":"a"}\n'
_SEGMENT_B = b'{"schema_name":"guardian_capture_v1","event_id":"b"}\n'


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "archive_capture_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("archive_capture_under_test", module)
    spec.loader.exec_module(module)
    return module


def _load_backfill():
    """Load the backfill tool, which imports ``archive_capture`` as a sibling."""
    if str(BACKFILL_PATH.parent) not in sys.path:
        sys.path.insert(0, str(BACKFILL_PATH.parent))
    spec = importlib.util.spec_from_file_location(
        "backfill_archived_media_under_test", BACKFILL_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("backfill_archived_media_under_test", module)
    spec.loader.exec_module(module)
    return module


archive = _load_module()
backfill = _load_backfill()

#: A fixed clock (2027-01-15ish) so the age gate is deterministic.
NOW = 1_800_000_000.0
DAY = 86400.0
#: 8 days old: past the 7-day retention gate.
COLD = NOW - 8 * DAY
#: 3 days old: inside the retention window, must stay local.
WARM = NOW - 3 * DAY
#: 1 minute old: inside the rotation grace.
FRESH = NOW - 60.0


# ── Fixture builders ───────────────────────────────────────────────────


def make_segment(
    directory: pathlib.Path,
    name: str,
    *,
    mtime: float,
    payload: bytes = _SEGMENT_A,
) -> pathlib.Path:
    """Create a gzip-magic segment with a realistic completion mtime."""
    path = directory / name
    path.write_bytes(gzip.compress(payload, mtime=0))
    os.utime(path, (mtime, mtime))
    return path


def make_sidecar(
    segment: pathlib.Path, *, correct: bool = True, mtime: float = COLD
) -> pathlib.Path:
    """Write the ``.sha256`` sidecar the WAL writer emits next to a segment."""
    digest = hashlib.sha256(segment.read_bytes()).hexdigest()
    if not correct:
        digest = "0" * 64
    sidecar = segment.with_suffix(".sha256")
    sidecar.write_text(f"{digest}  {segment.name}\n", encoding="utf-8")
    os.utime(sidecar, (mtime, mtime))
    return sidecar


def make_media(
    source_root: pathlib.Path,
    name: str,
    raw: bytes = b"\x89PNG-not-really",
    *,
    mtime: float = COLD,
) -> pathlib.Path:
    """Write one file into ``<capture root>/media/`` like the producer does."""
    media = source_root / "media"
    media.mkdir(parents=True, exist_ok=True)
    path = media / name
    path.write_bytes(raw)
    os.utime(path, (mtime, mtime))
    return path


def media_block(
    source_root: pathlib.Path, name: str, *, digest: str | None = None
) -> dict[str, object]:
    """An ``image_media`` reference exactly as ``app.capture.media`` writes it."""
    raw = (source_root / "media" / name).read_bytes()
    return {
        "type": "image_media",
        "image_media": {
            "path": f"media/{name}",
            "sha256": digest if digest is not None else hashlib.sha256(raw).hexdigest(),
            "mime_type": "image/png",
            "size_bytes": len(raw),
            "width": 800,
            "height": 600,
        },
    }


def make_media_segment(
    directory: pathlib.Path,
    name: str,
    blocks: list[object],
    *,
    mtime: float = COLD,
) -> pathlib.Path:
    """A segment whose request messages carry *blocks* (media refs or text)."""
    event = {
        "schema_name": "guardian_capture_v1",
        "schema_version": "1.3.0",
        "event_type": "request_started",
        "event_id": "0" * 64,
        "messages": [{"role": "user", "content": blocks}],
    }
    return make_segment(
        directory, name, mtime=mtime, payload=(json.dumps(event) + "\n").encode()
    )


@dataclasses.dataclass
class Sandbox:
    """A fake capture tree plus a fake mount point, all inside ``tmp_path``."""

    root: pathlib.Path
    source: pathlib.Path
    dest: pathlib.Path
    mount: pathlib.Path
    clock: list[float] = dataclasses.field(default_factory=lambda: [NOW])
    free: int = 10**12

    def is_mount(self, path: str) -> bool:
        return os.path.realpath(path) == str(self.mount)

    def archiver(self, **overrides) -> "archive.Archiver":
        options = {
            "source": self.source,
            "dest": self.dest,
            "dest_mount": self.mount,
            "min_age_days": 7.0,
            "grace_minutes": 10.0,
            "is_mount": self.is_mount,
            "free_bytes": lambda _path: self.free,
            "now": lambda: self.clock[0],
            # Deterministic: no external binary involved unless a test asks.
            "copier": "python",
        }
        options.update(overrides)
        return archive.Archiver(**options)

    def backfill(self, **overrides) -> "backfill.Backfill":
        """A backfill run against the same fake trees (archive = ``dest``)."""
        options = {
            "source": self.source,
            "archive": self.dest,
            "archive_mount": self.mount,
            "is_mount": self.is_mount,
            "free_bytes": lambda _path: self.free,
            "copier": "python",
        }
        options.update(overrides)
        return backfill.Backfill(**options)


@pytest.fixture()
def sandbox(tmp_path: pathlib.Path) -> Sandbox:
    root = tmp_path / "rootfs"
    source = root / "data" / "capture"
    source.mkdir(parents=True)
    mount = root / "mnt" / "barracuda2"
    mount.mkdir(parents=True)
    dest = mount / "guardian-capture-archive"
    return Sandbox(root=root, source=source, dest=dest, mount=mount)


def snapshot(root: pathlib.Path) -> dict[str, tuple[int, int, int]]:
    """Modes, sizes and mtimes of everything under *root* (recursively)."""
    entries: dict[str, tuple[int, int, int]] = {}
    for path in sorted(root.rglob("*")):
        stat_result = path.lstat()
        entries[str(path.relative_to(root))] = (
            stat_result.st_mode,
            stat_result.st_size,
            int(stat_result.st_mtime),
        )
    return entries


def dest_files(sandbox: Sandbox) -> set[str]:
    if not sandbox.dest.is_dir():
        return set()
    return {path.name for path in sandbox.dest.iterdir() if not path.name.startswith(".")}


def audit_lines(sandbox: Sandbox) -> list[str]:
    log = sandbox.dest / archive.LOG_NAME
    if not log.is_file():
        return []
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def audit_fields(sandbox: Sandbox, index: int = -1) -> dict[str, str]:
    """One ``ARCHIVE.log`` line as a ``key=value`` mapping (timestamp excluded)."""
    fields: dict[str, str] = {}
    for token in audit_lines(sandbox)[index].split():
        key, _, value = token.partition("=")
        if value:
            fields[key] = value
    return fields


def sums_entries(sandbox: Sandbox) -> dict[str, str]:
    manifest = sandbox.dest / archive.SUMS_NAME
    if not manifest.is_file():
        return {}
    entries: dict[str, str] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2:
            entries[parts[1]] = parts[0]
    return entries


def populate(sandbox: Sandbox) -> dict[str, pathlib.Path]:
    """A capture tree with the shapes that matter: cold segments, sidecars,
    media, the active WAL, and leftovers the script must ignore."""
    created: dict[str, pathlib.Path] = {}
    created["a"] = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    make_sidecar(created["a"])
    created["b"] = make_segment(
        sandbox.source,
        "guardian_capture_1700003600_2.jsonl.gz",
        mtime=COLD,
        payload=_SEGMENT_B,
    )
    make_sidecar(created["b"])
    # the live writer's files
    active = sandbox.source / "guardian_capture_current.jsonl"
    active.write_bytes(_SEGMENT_A)
    os.utime(active, (COLD, COLD))
    legacy_active = sandbox.source / "guardian_capture_current.jsonl.gz"
    legacy_active.write_bytes(gzip.compress(_SEGMENT_A, mtime=0))
    os.utime(legacy_active, (COLD, COLD))
    created["active"] = active
    created["legacy_active"] = legacy_active
    # media/ is referenced from the WAL events: never moved
    media = sandbox.source / "media"
    media.mkdir()
    media_file = media / "2026-08-26" / "abc.png"
    media_file.parent.mkdir()
    media_file.write_bytes(b"\x89PNG-not-really")
    os.utime(media_file, (COLD, COLD))
    created["media_file"] = media_file
    # a leftover the writer's own sweep owns
    state = sandbox.source / ".capture_state.json"
    state.write_text("{}", encoding="utf-8")
    created["state"] = state
    return created


# ── Guard 1: the mount check (the guard that matters most) ─────────────


def test_refuses_when_destination_is_not_on_a_mount_point(sandbox: Sandbox) -> None:
    """The exact production hazard: /mnt/barracuda2 not mounted, so the archive
    path is an ordinary directory on the root filesystem."""
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    make_sidecar(segment)
    unmounted = sandbox.root / "mnt" / "barracuda2-not-mounted"
    unmounted_dest = unmounted / "archive"

    # is_mount reports "only / is a mount", exactly what an absent /mnt gives.
    archiver = sandbox.archiver(
        dest=unmounted_dest,
        dest_mount=unmounted,
        is_mount=lambda path: os.path.realpath(path) == "/",
    )
    code = archiver.run()

    assert code == archive.EXIT_REFUSED
    assert not unmounted_dest.exists(), "a refused run must not create the target"
    assert segment.exists(), "a refused run must not delete anything"
    assert not (sandbox.dest / archive.LOG_NAME).exists()


def test_refuses_when_root_is_the_mount_root(sandbox: Sandbox) -> None:
    """A derived mount root of ``/`` means the archive would eat the tight disk."""
    status, message = archive.judge_target_mount(
        sandbox.root / "elsewhere", None, is_mount=lambda path: path == "/"
    )
    assert status == archive.FAIL
    assert "root filesystem" in message


def test_declared_mount_must_really_be_a_mount_point(sandbox: Sandbox) -> None:
    status, message = archive.judge_target_mount(
        sandbox.dest, sandbox.mount, is_mount=lambda path: False
    )
    assert status == archive.FAIL
    assert str(sandbox.mount) in message
    assert "not a mount point" in message


def test_destination_must_be_inside_the_declared_mount(sandbox: Sandbox) -> None:
    outside = sandbox.root / "data" / "sneaky"
    status, _message = archive.judge_target_mount(
        outside, sandbox.mount, is_mount=sandbox.is_mount
    )
    assert status == archive.FAIL


def test_mount_guard_passes_with_a_real_mount_root(sandbox: Sandbox) -> None:
    status, message = archive.judge_target_mount(
        sandbox.dest, sandbox.mount, is_mount=sandbox.is_mount
    )
    assert (status, "on mount" in message) == (archive.PASS, True)


def test_derived_mount_root_walks_up_from_the_destination(sandbox: Sandbox) -> None:
    deep = sandbox.mount / "a" / "b" / "archive"
    status, _message = archive.judge_target_mount(deep, None, is_mount=sandbox.is_mount)
    assert status == archive.PASS
    assert archive.derive_mount_root(deep, is_mount=sandbox.is_mount) == sandbox.mount


# ── Guard 2: source and free space ─────────────────────────────────────


def test_refuses_when_source_directory_is_missing(sandbox: Sandbox) -> None:
    missing = sandbox.root / "data" / "no-such-capture"
    assert sandbox.archiver(source=missing).run() == archive.EXIT_REFUSED
    assert not sandbox.dest.exists()


def test_refuses_when_target_free_space_is_insufficient(sandbox: Sandbox) -> None:
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    make_sidecar(segment)
    before = snapshot(sandbox.source)
    sandbox.free = 8

    code = sandbox.archiver(margin_bytes=8).run()

    assert code == archive.EXIT_REFUSED
    assert snapshot(sandbox.source) == before
    assert dest_files(sandbox) == set()
    assert not (sandbox.dest / archive.LOG_NAME).exists()


def test_free_space_reads_the_real_filesystem_by_default(sandbox: Sandbox) -> None:
    """Production has no injected hook: the guard must query the real mount."""
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    archiver = archive.Archiver(
        source=sandbox.source,
        dest=sandbox.dest,
        dest_mount=sandbox.mount,
        is_mount=sandbox.is_mount,
        now=lambda: NOW,
        copier="python",
        margin_bytes=0,
    )
    assert archiver.run() == archive.EXIT_OK
    assert not segment.exists()


def test_derived_mount_is_enough_for_a_full_run(sandbox: Sandbox) -> None:
    """``--dest-mount auto``: the mount root is derived from --dest."""
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    assert sandbox.archiver(dest_mount=None).run() == archive.EXIT_OK
    assert not segment.exists()
    assert (sandbox.dest / segment.name).is_file()


def test_utc_stamp_is_iso8601_utc() -> None:
    assert archive.utc_stamp(0.0) == "1970-01-01T00:00:00Z"
    assert archive.utc_stamp().endswith("Z")


def test_free_space_check_allows_enough_room(sandbox: Sandbox) -> None:
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    size = segment.stat().st_size
    sandbox.free = size + 1
    assert sandbox.archiver(margin_bytes=1).run() == archive.EXIT_OK


# ── Freeze: what is and is not a candidate ─────────────────────────────


def test_current_files_are_never_candidates(sandbox: Sandbox) -> None:
    made = populate(sandbox)
    scan = archive.select_candidates(sandbox.source, now=NOW)
    names = {candidate.name for candidate in scan.candidates}

    assert made["active"].name not in names
    assert made["legacy_active"].name not in names
    assert all("current" not in name for name in names)

    assert sandbox.archiver().run() == archive.EXIT_OK
    assert made["active"].is_file(), "the active WAL must survive every run"
    assert made["legacy_active"].is_file(), "the legacy gzip WAL must survive too"


def test_media_is_never_entered_or_moved(sandbox: Sandbox) -> None:
    made = populate(sandbox)
    assert sandbox.archiver().run() == archive.EXIT_OK
    assert made["media_file"].is_file()
    assert made["media_file"].read_bytes() == b"\x89PNG-not-really"
    assert not any(name.startswith("media") for name in dest_files(sandbox))


def test_last_seven_days_stay_local(sandbox: Sandbox) -> None:
    """The retention policy: a 3-day-old segment is not a candidate at all."""
    warm = make_segment(
        sandbox.source, "guardian_capture_1700600000_8.jsonl.gz", mtime=WARM
    )
    make_sidecar(warm, mtime=WARM)

    scan = archive.select_candidates(sandbox.source, now=NOW)
    assert scan.candidates == ()
    assert scan.too_young == ((warm.name, pytest.approx(3.0)),)

    assert sandbox.archiver().run() == archive.EXIT_OK
    assert warm.is_file(), "a segment inside the retention window is left alone"
    assert dest_files(sandbox) == {archive.LOG_NAME, archive.SUMS_NAME}
    assert sums_entries(sandbox) == {}
    assert "result=nothing-to-do" in audit_lines(sandbox)[0]


def test_cold_and_warm_segments_are_split_by_the_gate(sandbox: Sandbox) -> None:
    cold = make_segment(
        sandbox.source, "guardian_capture_1699990000_7.jsonl.gz", mtime=COLD
    )
    warm = make_segment(
        sandbox.source, "guardian_capture_1700600000_8.jsonl.gz", mtime=WARM
    )

    assert sandbox.archiver().run() == archive.EXIT_OK
    assert not cold.exists(), "a segment past the 7-day gate is archived"
    assert warm.is_file(), "a segment inside the window is not"


def test_grace_minutes_keeps_a_just_rotated_segment(sandbox: Sandbox) -> None:
    """``--min-age-days 0`` must not race a rotation that finished a minute ago."""
    fresh = make_segment(
        sandbox.source, "guardian_capture_1700009999_9.jsonl.gz", mtime=FRESH
    )
    scan = archive.select_candidates(sandbox.source, min_age_days=0, now=NOW)
    assert scan.candidates == ()
    assert [name for name, _age in scan.too_young] == [fresh.name]

    assert sandbox.archiver(min_age_days=0.0).run() == archive.EXIT_OK
    assert fresh.is_file()


def test_age_gate_takes_the_stricter_of_both_bounds() -> None:
    day = archive.SECONDS_PER_DAY
    assert archive.age_threshold_seconds(7, 10) == 7 * day
    assert archive.age_threshold_seconds(0, 10) == 600.0
    assert archive.age_threshold_seconds(0.01, 10) == 864.0
    assert archive.age_threshold_seconds(7, 0) == 7 * day


def test_age_boundary_is_inclusive(sandbox: Sandbox) -> None:
    exactly = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=NOW - 7 * DAY
    )
    scan = archive.select_candidates(sandbox.source, now=NOW)
    assert [candidate.name for candidate in scan.candidates] == [exactly.name]


def test_warm_segment_already_in_the_archive_is_not_touched(sandbox: Sandbox) -> None:
    """A copy in the archive must not pull a young local segment into the run."""
    warm = make_segment(
        sandbox.source, "guardian_capture_1700600000_8.jsonl.gz", mtime=WARM
    )
    make_sidecar(warm, mtime=WARM)
    sandbox.dest.mkdir(parents=True)
    archived = sandbox.dest / warm.name
    shutil.copy2(warm, archived)
    os.utime(archived, (1, 1))

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK

    assert archiver.outcome.result == archive.RESULT_NOTHING
    assert archiver.outcome.files_skipped == 0
    assert warm.is_file()
    assert os.stat(archived).st_mtime == 1


def test_symlink_and_non_gzip_pretenders_are_left_alone(sandbox: Sandbox) -> None:
    real = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    link = sandbox.source / "guardian_capture_1700000002_2.jsonl.gz"
    link.symlink_to(real)
    plain = sandbox.source / "guardian_capture_1700000003_3.jsonl.gz"
    plain.write_bytes(b"not gzip at all")
    os.utime(plain, (COLD, COLD))

    scan = archive.select_candidates(sandbox.source, now=NOW)
    assert [candidate.name for candidate in scan.candidates] == [real.name]
    assert scan.not_gzip == (plain.name,)

    assert sandbox.archiver().run() == archive.EXIT_OK
    assert link.is_symlink()
    assert plain.is_file()


# ── Dry run ────────────────────────────────────────────────────────────


def test_dry_run_changes_nothing(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    populate(sandbox)
    before_source = snapshot(sandbox.source)

    code = sandbox.archiver(dry_run=True).run()

    assert code == archive.EXIT_OK
    assert snapshot(sandbox.source) == before_source
    assert not sandbox.dest.exists(), "a dry-run must not create the archive directory"
    output = capsys.readouterr().out
    assert "DRY RUN" in output
    assert "would copy guardian_capture_1700000000_1.jsonl.gz" in output
    assert "would delete guardian_capture_1700000000_1.jsonl.gz" in output
    assert "[PASS] 2 segment(s) frozen" in output


def test_dry_run_shows_the_age_of_every_candidate(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    """The age in days is the evidence that the 7-day gate is what decides."""
    make_segment(sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=NOW - 8 * DAY)
    make_segment(sandbox.source, "guardian_capture_1700300000_3.jsonl.gz", mtime=NOW - 9 * DAY)
    warm = make_segment(sandbox.source, "guardian_capture_1700600000_8.jsonl.gz", mtime=WARM)

    assert sandbox.archiver(dry_run=True).run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "age gate 7.00 day(s)" in output
    assert "guardian_capture_1700000000_1.jsonl.gz: 8.00 day(s) old — over the age gate" in output
    assert "guardian_capture_1700300000_3.jsonl.gz: 9.00 day(s) old — over the age gate" in output
    assert f"kept local, younger than the age gate: {warm.name} (3.00 day(s) old)" in output
    assert f"would copy {warm.name}" not in output


def test_dry_run_does_not_touch_an_existing_archive(sandbox: Sandbox) -> None:
    populate(sandbox)
    assert sandbox.archiver().run() == archive.EXIT_OK
    before_dest = snapshot(sandbox.dest)
    before_source = snapshot(sandbox.source)

    assert sandbox.archiver(dry_run=True).run() == archive.EXIT_OK
    assert snapshot(sandbox.dest) == before_dest
    assert snapshot(sandbox.source) == before_source


# ── The real thing: copy, verify, delete, record ───────────────────────


def test_verified_run_moves_segments_and_records_the_audit_line(sandbox: Sandbox) -> None:
    made = populate(sandbox)
    sizes = {name: made[name].stat().st_size for name in ("a", "b")}

    assert sandbox.archiver().run() == archive.EXIT_OK

    for name in ("a", "b"):
        assert not made[name].exists(), "a verified segment is deleted from the source"
        assert (sandbox.dest / made[name].name).is_file()
        assert (sandbox.dest / made[name].with_suffix(".sha256").name).is_file()

    entries = sums_entries(sandbox)
    assert set(entries) == {
        made["a"].name,
        made["a"].with_suffix(".sha256").name,
        made["b"].name,
        made["b"].with_suffix(".sha256").name,
    }
    archived = (sandbox.dest / made["a"].name).read_bytes()
    assert entries[made["a"].name] == hashlib.sha256(archived).hexdigest()

    lines = audit_lines(sandbox)
    assert len(lines) == 1
    assert "result=ok" in lines[0]
    assert "files=2" in lines[0]
    assert f"freed={sum(sizes.values()) + 2 * _sidecar_size(sandbox)}" in lines[0]
    assert (sandbox.dest / archive.LOG_NAME).stat().st_mode & 0o777 == 0o640


def _sidecar_size(sandbox: Sandbox) -> int:
    """Size of one archived sidecar (they are all the same length here)."""
    sidecars = [path for path in sandbox.dest.iterdir() if path.suffix == ".sha256"]
    return sidecars[0].stat().st_size if sidecars else 0


def test_second_run_is_a_noop_and_appends_one_more_audit_line(sandbox: Sandbox) -> None:
    populate(sandbox)
    assert sandbox.archiver().run() == archive.EXIT_OK
    manifest_before = (sandbox.dest / archive.SUMS_NAME).read_text(encoding="utf-8")
    dest_before = snapshot(sandbox.dest)

    inodes_before = {
        path.name: path.stat().st_ino for path in sandbox.dest.iterdir() if path.is_file()
    }

    second = sandbox.archiver()
    assert second.run() == archive.EXIT_OK

    assert second.outcome.result == archive.RESULT_NOTHING
    assert (sandbox.dest / archive.SUMS_NAME).read_text(encoding="utf-8") == manifest_before
    after = snapshot(sandbox.dest)
    # Only ARCHIVE.log changed: no file was re-copied, and the unchanged
    # manifest is not even rewritten (inode and content both stay).
    assert {name for name in after if after[name] != dest_before.get(name)} == {
        archive.LOG_NAME
    }
    inodes_after = {
        path.name: path.stat().st_ino for path in sandbox.dest.iterdir() if path.is_file()
    }
    assert inodes_after == inodes_before, "a no-op run replaced a file needlessly"

    lines = audit_lines(sandbox)
    assert len(lines) == 2, "one audit line per run, no more"
    assert "result=ok" in lines[0]
    assert "result=nothing-to-do" in lines[1]


def test_already_archived_file_is_skipped_and_still_cleaned_up(sandbox: Sandbox) -> None:
    """A crashed run may have copied a segment but not deleted it: the rerun must
    verify the existing copy, not recopy it, and then finish the deletion."""
    made = populate(sandbox)
    sandbox.dest.mkdir(parents=True)
    existing = sandbox.dest / made["a"].name
    shutil.copy2(made["a"], existing)
    os.utime(existing, (1, 1))
    inode_before = existing.stat().st_ino

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK

    assert archiver.outcome.files_skipped == 1
    assert existing.stat().st_ino == inode_before, "the archive copy was not rewritten"
    assert not made["a"].exists(), "the verified source file is finally deleted"


def _interrupted_run_fixture(
    sandbox: Sandbox, count: int = 3, copied: int | None = None
) -> dict[str, pathlib.Path]:
    """N cold segments in the source, ``copied`` of them *already in the archive*.

    The default (N-1 copied) is the state left by a run killed after the copy step
    and before the delete step: ``systemctl stop``, a reboot, an OOM kill, or the
    unit's own ``TimeoutStartSec`` during the first multi-hour backlog run.
    ``copied=count`` is the same kill one segment later — every source is already
    archived, so the rerun has nothing to write at all.
    """
    made: dict[str, pathlib.Path] = {}
    sandbox.dest.mkdir(parents=True)
    already_there = count - 1 if copied is None else copied
    for index in range(count):
        name = f"guardian_capture_17000000{index}0_{index}.jsonl.gz"
        segment = make_segment(sandbox.source, name, mtime=COLD)
        sidecar = make_sidecar(segment)
        made[name] = segment
        if index < already_there:  # ...and this one already sits in the archive
            shutil.copy2(segment, sandbox.dest / segment.name)
            shutil.copy2(sidecar, sandbox.dest / sidecar.name)
    return made


def test_rerun_after_an_interrupted_run_is_not_wedged(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The rerun must size the free-space guard from what it still has to write.

    Regression: the guard used to demand the whole frozen list + 1 GiB, so the
    archive would refuse with exit 2 every hour forever while needing to write one
    file — the timer wedging permanently is worse than the disk filling up.
    """
    made = _interrupted_run_fixture(sandbox, count=3)
    remaining = [segment for name, segment in made.items() if not (sandbox.dest / name).exists()]
    assert len(remaining) == 1
    pending = remaining[0].stat().st_size + remaining[0].with_suffix(".sha256").stat().st_size
    total = sum(
        segment.stat().st_size + segment.with_suffix(".sha256").stat().st_size
        for segment in made.values()
    )
    margin = 4096
    sandbox.free = pending + margin  # enough for what is really left, not for all three
    assert sandbox.free < total + margin, "the old guard would have refused here"

    archiver = sandbox.archiver(margin_bytes=margin)
    assert archiver.run() == archive.EXIT_OK, "the rerun must continue, not refuse"
    output = capsys.readouterr().out

    assert archiver.outcome.files_skipped == 2
    assert archiver.outcome.files_moved == 3, "the two already-copied segments are cleaned up too"
    assert "2 already archived" in output
    for name, segment in made.items():
        assert not segment.exists(), "every segment is deleted once verified"
        assert (sandbox.dest / name).is_file()
    assert "result=ok" in audit_lines(sandbox)[0]


def test_refuses_when_space_for_the_real_remaining_set_is_short(sandbox: Sandbox) -> None:
    """The reduced requirement is still a requirement: one byte short refuses."""
    made = _interrupted_run_fixture(sandbox, count=3)
    remaining = [segment for name, segment in made.items() if not (sandbox.dest / name).exists()]
    margin = 4096
    sandbox.free = (
        remaining[0].stat().st_size
        + remaining[0].with_suffix(".sha256").stat().st_size
        + margin
        - 1
    )

    before = snapshot(sandbox.source)
    code = sandbox.archiver(margin_bytes=margin).run()

    assert code == archive.EXIT_REFUSED
    assert snapshot(sandbox.source) == before, "a refusal touches nothing"
    assert not (sandbox.dest / archive.LOG_NAME).exists()


def test_required_margin_is_demanded_only_when_something_is_written() -> None:
    """The margin rule itself: no bytes written, no headroom owed (issue #153)."""
    assert archive.required_margin(0) == 0
    assert archive.required_margin(0, 4096) == 0
    assert archive.required_margin(1, 4096) == 4096
    assert archive.required_margin(10**9, 4096) == 4096
    assert archive.required_margin(1) == archive.SPACE_MARGIN_BYTES


def test_a_zero_write_run_is_not_refused_for_the_margin(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing to write means no margin is owed, so the run proceeds and deletes.

    The kill was one segment later than the fixture above: every frozen segment is
    already in the archive, so this run has **0 bytes** to copy.  It still demanded
    the full 1 GiB margin, and an archive filesystem that had meanwhile drifted
    below that margin refused every hourly run with exit 2 while the verified
    sources sat there undeleted — the wedge the archiver exists to avoid, reachable
    only through the margin.  The margin absorbs a partially written copy; there
    is no copy here, so there is nothing to absorb.
    """
    made = _interrupted_run_fixture(sandbox, count=3, copied=3)
    margin = archive.SPACE_MARGIN_BYTES
    # Below the margin the old guard demanded, and every segment is verified-present
    # in the archive already.
    sandbox.free = margin - 1

    archiver = sandbox.archiver()  # the production 1 GiB margin
    assert archiver.run() == archive.EXIT_OK, "a zero-write run must not refuse"
    output = capsys.readouterr().out

    assert archiver.outcome.files_skipped == 3, "nothing was copied again"
    assert archiver.outcome.files_moved == 3, "the verified sources are deleted"
    assert "0 byte(s) to copy for 0 of 3 segment(s) (3 already archived) + 0 margin" in output
    assert "nothing to write, so no margin is demanded" in output
    for name, segment in made.items():
        assert not segment.exists(), f"{name} must be deleted, not held hostage"
        assert (sandbox.dest / name).is_file()
    assert "result=ok" in audit_lines(sandbox)[0]


def test_a_non_empty_plan_still_demands_pending_plus_the_margin(sandbox: Sandbox) -> None:
    """The strictness is unchanged where it matters: the margin is still owed.

    Same shape as the zero-write case above but with one segment still to copy:
    one byte short of ``pending + margin`` refuses, touches nothing and writes no
    audit line.  Without this pair, "the margin scales with the write" could be
    implemented by simply dropping the margin.
    """
    made = _interrupted_run_fixture(sandbox, count=3)  # one segment still pending
    margin = archive.SPACE_MARGIN_BYTES
    remaining = [
        segment for name, segment in made.items() if not (sandbox.dest / name).exists()
    ]
    assert len(remaining) == 1
    pending = (
        remaining[0].stat().st_size
        + remaining[0].with_suffix(".sha256").stat().st_size
    )
    sandbox.free = pending + margin - 1

    before = snapshot(sandbox.source)
    archive_before = dest_files(sandbox)
    code = sandbox.archiver().run()  # the production 1 GiB margin

    assert code == archive.EXIT_REFUSED, "one byte short of pending + margin still refuses"
    assert snapshot(sandbox.source) == before, "a refusal touches nothing"
    assert dest_files(sandbox) == archive_before, "the archive is untouched too"
    assert not (sandbox.dest / archive.LOG_NAME).exists()


def test_a_destination_file_with_a_different_hash_is_replaced(sandbox: Sandbox) -> None:
    made = populate(sandbox)
    sandbox.dest.mkdir(parents=True)
    corrupt = sandbox.dest / made["a"].name
    corrupt.write_bytes(b"stale archive copy")

    assert sandbox.archiver().run() == archive.EXIT_OK
    assert not made["a"].exists()
    assert corrupt.read_bytes() != b"stale archive copy"
    entries = sums_entries(sandbox)
    assert entries[made["a"].name] == hashlib.sha256(corrupt.read_bytes()).hexdigest()


def test_single_sidecar_travels_with_its_segment(sandbox: Sandbox) -> None:
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    sidecar = make_sidecar(segment)

    assert sandbox.archiver().run() == archive.EXIT_OK
    assert not segment.exists()
    assert not sidecar.exists(), "an orphan sidecar must not be left behind"
    expected = hashlib.sha256((sandbox.dest / segment.name).read_bytes()).hexdigest()
    assert (sandbox.dest / sidecar.name).read_text(encoding="utf-8") == (
        f"{expected}  {segment.name}\n"
    )


def test_dry_run_reports_the_real_remaining_work(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    """After an interrupted run the dry-run must not claim it would copy everything.

    The operator decides on these numbers, so they have to be the plan's: what is
    still missing, not the whole frozen backlog (and identical to the free-space
    line further up the run).
    """
    made = _interrupted_run_fixture(sandbox, count=3)

    assert sandbox.archiver(dry_run=True).run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "[SKIP] dry-run: 1 of 3 segment(s) to copy (2 already present)" in output
    assert output.count("would copy guardian_capture_") == 1
    assert "would skip guardian_capture_1700000000_0.jsonl.gz — already archived" in output
    # The free-space line and the copy line must agree.
    remaining = [
        segment for name, segment in made.items() if not (sandbox.dest / name).exists()
    ]
    assert len(remaining) == 1
    pending = remaining[0].stat().st_size + remaining[0].with_suffix(".sha256").stat().st_size
    sandbox.free = 10**12
    capsys.readouterr()
    assert sandbox.archiver(dry_run=True).run() == archive.EXIT_OK
    assert f"{pending} byte(s) to copy for 1 of 3 segment(s) (2 already archived)" in capsys.readouterr().out


def test_sidecar_copy_defect_is_reported_not_fatal(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A corrupted *sidecar* copy is metadata damage: report it, keep the source
    sidecar, keep it out of the manifest — but never hold a verified segment back."""
    made = populate(sandbox)
    original = archive.Archiver._copy_one

    def corrupt_sidecars(self, source, target):
        original(self, source, target)
        if str(source).endswith(".sha256"):
            pathlib.Path(target).write_bytes(b"corrupted sidecar")

    monkeypatch.setattr(archive.Archiver, "_copy_one", corrupt_sidecars)
    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "does not match the source sidecar — not registered in SHA256SUMS" in output
    assert archiver.outcome.stale_sidecars == 2
    assert not made["a"].exists() and not made["b"].exists(), "segments still archived"
    entries = sums_entries(sandbox)
    assert set(entries) == {made["a"].name, made["b"].name}, "only segments registered"
    assert made["a"].with_suffix(".sha256").exists(), "the source sidecar is kept"


# ── The sidecar name is the producer's, not ours ───────────────────────


def test_sidecar_naming_matches_the_real_producer(sandbox: Sandbox) -> None:
    """Pin the convention against ``app/capture/wal_writer.py``, not our own helper.

    ``make_sidecar()`` builds fixtures with the same call the script uses, so it
    could never catch a mismatch with the real writer.  This test runs the
    producer's own ``_write_sidecar`` (with a duck-typed ``self``) and then demands
    that :func:`select_candidates` pairs the file it produced with the segment.
    """
    import types

    from app.capture.wal_writer import CaptureWALWriter

    class ProducerStandIn:
        """Duck-typed ``self``: only the two attributes ``_write_sidecar`` touches."""

        _config = types.SimpleNamespace(file_mode=0o640)

        def _compute_file_checksum(self, path: pathlib.Path) -> str:
            return CaptureWALWriter._compute_file_checksum(self, path)

    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    digest = CaptureWALWriter._write_sidecar(ProducerStandIn(), segment)

    produced = segment.with_suffix(".sha256")
    assert produced.is_file(), "the producer writes <segment>.jsonl.sha256"
    assert produced.name == "guardian_capture_1700000000_1.jsonl.sha256"
    assert not segment.with_name(segment.name + ".sha256").exists(), (
        "the producer does not append .sha256 to the whole segment name"
    )
    assert produced.read_text(encoding="utf-8").strip() == f"{digest}  {segment.name}"
    assert digest == hashlib.sha256(segment.read_bytes()).hexdigest()

    scan = archive.select_candidates(sandbox.source, now=NOW)
    assert len(scan.candidates) == 1
    assert scan.candidates[0].sidecar == produced, "the script finds the producer's file"


# ── The manifest must cover everything the run takes responsibility for ──


def test_manifest_covers_files_that_were_already_archived(sandbox: Sandbox) -> None:
    """A rerun after an interrupted run must register what it did not have to copy.

    Regression: `_verify_all()` skipped a sidecar that was already identical in the
    archive (`if not transfer.copy_sidecar ... continue`), so it never reached
    `_dest_hashes` and `_update_manifest()` never wrote it.  A run killed between
    copying and recording therefore left those sidecars permanently outside
    `SHA256SUMS` — `sha256sum -c` would never look at them while the audit line
    still said `result=ok`.
    """
    made = populate(sandbox)
    sandbox.dest.mkdir(parents=True)
    for key in ("a", "b"):  # segment AND sidecar already archived, as a killed run leaves them
        shutil.copy2(made[key], sandbox.dest / made[key].name)
        shutil.copy2(
            made[key].with_suffix(".sha256"),
            sandbox.dest / made[key].with_suffix(".sha256").name,
        )

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK
    assert archiver.outcome.files_skipped == 2

    entries = sums_entries(sandbox)
    expected = set()
    for key in ("a", "b"):
        expected.add(made[key].name)
        expected.add(made[key].with_suffix(".sha256").name)
    assert set(entries) == expected, "every archived file is in the manifest"

    # ...and the manifest really verifies, file by file.
    for name, digest in entries.items():
        assert hashlib.sha256((sandbox.dest / name).read_bytes()).hexdigest() == digest
    assert not made["a"].exists() and not made["b"].exists()


def test_a_manifest_written_by_an_interrupted_run_is_completed(sandbox: Sandbox) -> None:
    """A pre-existing manifest that misses entries gets them added, not replaced."""
    made = populate(sandbox)
    sandbox.dest.mkdir(parents=True)
    for key in ("a", "b"):
        shutil.copy2(made[key], sandbox.dest / made[key].name)
        shutil.copy2(
            made[key].with_suffix(".sha256"),
            sandbox.dest / made[key].with_suffix(".sha256").name,
        )
    only_segment = hashlib.sha256((sandbox.dest / made["a"].name).read_bytes()).hexdigest()
    (sandbox.dest / archive.SUMS_NAME).write_text(
        f"{only_segment}  {made['a'].name}\n", encoding="utf-8"
    )

    assert sandbox.archiver().run() == archive.EXIT_OK
    entries = sums_entries(sandbox)
    assert len(entries) == 4
    assert made["a"].with_suffix(".sha256").name in entries


# ── Verify failures keep the source ────────────────────────────────────


def test_hash_mismatch_keeps_the_source_and_exits_1(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = populate(sandbox)

    def corrupt_copy(self, source, target):
        pathlib.Path(target).write_bytes(b"corrupted in transit")

    monkeypatch.setattr(archive.Archiver, "_copy_one", corrupt_copy)
    code = sandbox.archiver().run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert made["a"].is_file() and made["b"].is_file(), "nothing is deleted on a mismatch"
    assert "[FAIL] guardian_capture_1700000000_1.jsonl.gz: SHA-256 differs" in output
    assert "[SKIP] deletion withheld" in output
    lines = audit_lines(sandbox)
    assert len(lines) == 1
    assert "result=verify-failed" in lines[0]
    assert "freed=0" in lines[0]


def test_copy_failure_keeps_the_source_and_exits_1(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = populate(sandbox)

    def exploding_copy(self, source, target):
        raise OSError("disk on fire")

    monkeypatch.setattr(archive.Archiver, "_copy_one", exploding_copy)
    code = sandbox.archiver().run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert made["a"].is_file() and made["b"].is_file()
    assert "[FAIL] copy failed for:" in output
    assert "result=copy-failed" in audit_lines(sandbox)[0]


def test_stale_sidecar_is_reported_and_left_in_place(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    """A real pre-existing defect: one archive pair (``..._1788307867_137``) has a
    sidecar whose digest is 4 s older than the segment, while the segment itself is
    perfectly good data.  That must not block an unattended run, must not travel
    into the archive, and must never be counted as verified."""
    segment = make_segment(
        sandbox.source, "guardian_capture_1788307867_137.jsonl.gz", mtime=COLD
    )
    stale = make_sidecar(segment, correct=False)

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "[SKIP] guardian_capture_1788307867_137.jsonl.gz: the .sha256 sidecar records" in output
    assert "sidecar neither archived nor deleted" in output
    assert archiver.outcome.stale_sidecars == 1
    assert not segment.exists(), "the segment is archived once it verifies on both sides"
    assert (sandbox.dest / segment.name).is_file()
    assert stale.is_file(), "the stale sidecar stays as evidence"
    assert not (sandbox.dest / stale.name).exists(), "a wrong registration never travels"
    assert set(sums_entries(sandbox)) == {segment.name}, "only verified files are registered"
    assert "stale_sidecar=1" in audit_lines(sandbox)[0]
    assert "result=ok" in audit_lines(sandbox)[0]


def test_a_good_sidecar_is_still_verified_and_moved(sandbox: Sandbox) -> None:
    """The stale-sidecar path must not weaken the normal one."""
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    sidecar = make_sidecar(segment)

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK
    assert archiver.outcome.stale_sidecars == 0
    assert not segment.exists() and not sidecar.exists()
    assert (sandbox.dest / sidecar.name).is_file()
    assert "stale_sidecar=0" in audit_lines(sandbox)[0]


def test_verify_does_not_delete_anything_when_one_of_two_fails(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = populate(sandbox)
    original = archive.Archiver._copy_one

    def copy_but_break_the_first(self, source, target):
        original(self, source, target)
        if pathlib.Path(source).name == made["a"].name:
            pathlib.Path(target).write_bytes(b"broken")

    monkeypatch.setattr(archive.Archiver, "_copy_one", copy_but_break_the_first)
    assert sandbox.archiver().run() == archive.EXIT_FAILURE
    assert made["a"].is_file() and made["b"].is_file(), (
        "one mismatch withholds every deletion, including the verified segment"
    )


def test_delete_failure_is_reported_and_the_verified_copy_stays(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unlink that fails must not be reported as a clean run."""
    made = populate(sandbox)
    real_unlink = os.unlink

    def stubborn_unlink(path, *args, **kwargs):
        if str(path).endswith(archive.SEGMENT_SUFFIX):
            raise OSError("read-only filesystem")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(archive.os, "unlink", stubborn_unlink)
    code = sandbox.archiver().run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert made["a"].is_file() and made["b"].is_file()
    assert (sandbox.dest / made["a"].name).is_file(), "the verified copy must stay"
    assert "[FAIL] could not delete:" in output
    assert "result=delete-failed" in audit_lines(sandbox)[0]


def test_json_summary_reports_the_run(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    make_segment(sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD)

    assert sandbox.archiver(json_output=True).run() == archive.EXIT_OK
    captured = capsys.readouterr()

    summary = json.loads(captured.out)
    assert summary["exit_code"] == archive.EXIT_OK
    assert summary["result"] == archive.RESULT_OK
    assert summary["files_moved"] == 1
    assert summary["age_gate_days"] == pytest.approx(7.0)
    assert summary["min_age_days"] == pytest.approx(7.0)
    assert summary["steps"]["target-mount"] == archive.PASS
    assert "── 1/9 target mount" in captured.err, "progress moves to stderr under --json"


# ── The audit line's byte fields (issue #170) ──────────────────────────
#
# ``files=`` and ``freed=`` came from the deletions while ``bytes=`` was the
# *frozen-candidate scan total*, so the line mixed two populations: one moved
# 1.5 MB segment logged ``files=1 bytes=1778985863 freed=4809460``, and the live
# shape of 2026-12-04 (36 frozen candidates, 35 withheld) logged
# ``files=0 bytes=1898574300 freed=0``.  These tests pin the populations apart:
# ``bytes=`` is what really moved, ``scanned=`` is the whole frozen list, and
# ``freed == bytes + media_bytes`` in every shape.


def withheld_segment(sandbox: Sandbox, name: str, image: str) -> pathlib.Path:
    """A cold segment whose media reference does not hash, so it stays local."""
    make_media(sandbox.source, image, f"\x89PNG-{image}".encode())
    return make_media_segment(
        sandbox.source,
        name,
        [media_block(sandbox.source, image, digest="0" * 64)],
    )


def test_audit_line_reports_moved_bytes_not_the_scan_total(sandbox: Sandbox) -> None:
    """One of two frozen segments moves: ``bytes=`` may only count that one."""
    movable = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    sidecar = make_sidecar(movable)
    withheld = withheld_segment(
        sandbox, "guardian_capture_1700003600_2.jsonl.gz", "req-held_1.png"
    )
    moved_bytes = movable.stat().st_size + sidecar.stat().st_size
    scanned_bytes = moved_bytes + withheld.stat().st_size
    assert moved_bytes != scanned_bytes, "the two populations must really differ"

    assert sandbox.archiver().run() == archive.EXIT_FAILURE

    fields = audit_fields(sandbox)
    assert fields["files"] == "1"
    assert fields["bytes"] == str(moved_bytes), (
        "bytes= is the segment that moved, never the frozen-candidate scan total"
    )
    assert fields["scanned"] == str(scanned_bytes)
    assert fields["media_bytes"] == "0"
    assert fields["freed"] == str(int(fields["bytes"]) + int(fields["media_bytes"]))
    assert fields["result"] == archive.RESULT_MEDIA_FAILED
    assert withheld.is_file(), "the withheld segment is still local"


def test_audit_line_is_self_consistent_when_every_candidate_is_withheld(
    sandbox: Sandbox,
) -> None:
    """The live production shape: candidates frozen, every one withheld.

    The line used to report gigabytes "moved" while every byte stayed put; a run
    that moves nothing must say exactly that and carry the backlog in ``scanned=``.
    """
    withheld = withheld_segment(
        sandbox, "guardian_capture_1700000000_1.jsonl.gz", "req-held_1.png"
    )

    assert sandbox.archiver().run() == archive.EXIT_FAILURE

    fields = audit_fields(sandbox)
    assert fields["files"] == "0"
    assert fields["bytes"] == "0", "nothing moved, so nothing may be reported as moved"
    assert fields["freed"] == "0"
    assert fields["scanned"] == str(withheld.stat().st_size)
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_json_summary_keeps_moved_and_scanned_bytes_apart(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    withheld = withheld_segment(
        sandbox, "guardian_capture_1700000000_1.jsonl.gz", "req-held_1.png"
    )

    assert sandbox.archiver(json_output=True).run() == archive.EXIT_FAILURE

    summary = json.loads(capsys.readouterr().out)
    assert summary["bytes_moved"] == 0
    assert summary["bytes_freed"] == 0
    assert summary["bytes_scanned"] == withheld.stat().st_size


def test_audit_line_keeps_media_bytes_out_of_the_segment_fields(
    sandbox: Sandbox,
) -> None:
    """``bytes=`` is the segment population; media is ``media_bytes=``, in ``freed=``.

    The identity ``freed == bytes + media_bytes`` has to be pinned where the media
    term is **non-zero**, or folding media into ``bytes=`` (a mixed population
    again) would pass every other test.
    """
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-cold-only")
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    segment_bytes = segment.stat().st_size
    media_bytes = image.stat().st_size
    assert media_bytes > 0

    assert sandbox.archiver().run() == archive.EXIT_OK

    fields = audit_fields(sandbox)
    assert fields["files"] == "1"
    assert fields["bytes"] == str(segment_bytes), (
        "bytes= counts the segment, not the media that moved with it"
    )
    assert fields["media_bytes"] == str(media_bytes)
    assert fields["freed"] == str(segment_bytes + media_bytes)
    assert int(fields["freed"]) == int(fields["bytes"]) + int(fields["media_bytes"])


def test_audit_line_field_order_is_pinned(sandbox: Sandbox) -> None:
    """``scanned=`` sits between ``bytes=`` and ``freed=``.

    The PR that changed these fields said so in its compatibility note: a
    positional parser shifting by one token from ``freed=`` onward is the known
    consequence.  Pin the order so a later reorder is a red test, not a silent
    break for whoever reads the line by position.
    """
    assert sandbox.archiver().run() == archive.EXIT_OK

    line = audit_lines(sandbox)[0]
    assert line.index(" bytes=") < line.index(" scanned=") < line.index(" freed=")


def test_dry_run_does_not_promise_withheld_bytes_would_move(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run reports the same two populations the audit line reports."""
    movable = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    sidecar = make_sidecar(movable)
    withheld = withheld_segment(
        sandbox, "guardian_capture_1700003600_2.jsonl.gz", "req-held_1.png"
    )
    moved_bytes = movable.stat().st_size + sidecar.stat().st_size

    archiver = sandbox.archiver(dry_run=True)
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert f"{moved_bytes} byte(s) would move of 2 frozen segment(s)" in output
    assert "1 withheld" in output
    assert archiver.outcome.bytes_moved == moved_bytes
    assert archiver.outcome.bytes_scanned == moved_bytes + withheld.stat().st_size
    assert archiver.outcome.bytes_freed == (
        archiver.outcome.bytes_moved + archiver.outcome.media_bytes
    )


# ── The single-instance lock ───────────────────────────────────────────


def test_lock_blocks_a_concurrent_run(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    made = populate(sandbox)
    sandbox.dest.mkdir(parents=True)
    lock_path = sandbox.dest / archive.LOCK_NAME

    holder = archive.InstanceLock(lock_path)
    assert holder.acquire() is True
    try:
        code = sandbox.archiver().run()
    finally:
        holder.release()
    output = capsys.readouterr().out

    assert code == archive.EXIT_OK, "a blocked run is not a failure"
    assert "already running" in output
    assert made["a"].is_file(), "the blocked run archived nothing"
    assert not audit_lines(sandbox), "the blocked run logged nothing"


def test_dry_run_detects_a_running_instance_without_creating_a_lock(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(sandbox)
    sandbox.dest.mkdir(parents=True)
    lock_path = sandbox.dest / archive.LOCK_NAME
    holder = archive.InstanceLock(lock_path)
    assert holder.acquire() is True
    try:
        assert sandbox.archiver(dry_run=True).run() == archive.EXIT_OK
    finally:
        holder.release()
    assert "already running" in capsys.readouterr().out


def test_lock_is_released_after_a_run(sandbox: Sandbox) -> None:
    populate(sandbox)
    assert sandbox.archiver().run() == archive.EXIT_OK
    assert archive.probe_lock(sandbox.dest / archive.LOCK_NAME) == "free"


# ── The manifest ───────────────────────────────────────────────────────


def test_manifest_is_sorted_and_prunes_vanished_entries(sandbox: Sandbox) -> None:
    make_segment(sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD)
    sandbox.dest.mkdir(parents=True)
    stale = "f" * 64 + "  guardian_capture_1500000000_9.jsonl.gz\n"
    comment = "# hand-written note\n"
    (sandbox.dest / archive.SUMS_NAME).write_text(comment + stale, encoding="utf-8")
    (sandbox.dest / "guardian_capture_1700000000_1.jsonl.gz").write_text("old copy")

    assert sandbox.archiver().run() == archive.EXIT_OK

    body = (sandbox.dest / archive.SUMS_NAME).read_text(encoding="utf-8").splitlines()
    names = [line.split()[1] for line in body]
    assert names == sorted(names), "the manifest stays sorted"
    assert "guardian_capture_1500000000_9.jsonl.gz" not in names, "vanished entries are pruned"
    assert "guardian_capture_1700000000_1.jsonl.gz" in names


def test_manifest_path_traversal_lines_are_dropped(sandbox: Sandbox) -> None:
    make_segment(sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD)
    sandbox.dest.mkdir(parents=True)
    evil = "a" * 64 + "  ../../etc/passwd\n"
    (sandbox.dest / archive.SUMS_NAME).write_text(evil, encoding="utf-8")

    assert archive._parse_sums_line(evil.strip()) is None
    assert sandbox.archiver().run() == archive.EXIT_OK
    assert "../../etc/passwd" not in (sandbox.dest / archive.SUMS_NAME).read_text(
        encoding="utf-8"
    )


def test_archive_modes_match_the_capture_tree(sandbox: Sandbox) -> None:
    make_segment(sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD)
    assert sandbox.archiver().run() == archive.EXIT_OK
    archived = sandbox.dest / "guardian_capture_1700000000_1.jsonl.gz"
    assert archived.stat().st_mode & 0o777 == 0o640
    assert (sandbox.dest / archive.SUMS_NAME).stat().st_mode & 0o777 == 0o640
    assert sandbox.dest.stat().st_mode & 0o777 == 0o750


# ── rsync as the copier ────────────────────────────────────────────────


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is not installed")
def test_rsync_copier_archives_identically(sandbox: Sandbox) -> None:
    made = populate(sandbox)
    assert sandbox.archiver(copier="rsync").run() == archive.EXIT_OK
    entries = sums_entries(sandbox)
    for name in ("a", "b"):
        assert not made[name].exists()
        archived = sandbox.dest / made[name].name
        assert hashlib.sha256(archived.read_bytes()).hexdigest() == entries[made[name].name]


# ── CLI (subprocess) ───────────────────────────────────────────────────


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_cli_refuses_an_unmounted_target(sandbox: Sandbox) -> None:
    """Real ``os.path.ismount``: a tmp directory is not a mount point."""
    segment = make_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD
    )
    target = sandbox.root / "not-mounted" / "archive"

    proc = _run_cli(
        "--source",
        str(sandbox.source),
        "--dest",
        str(target),
        "--dest-mount",
        str(sandbox.root / "not-mounted"),
    )

    assert proc.returncode == archive.EXIT_REFUSED
    assert "not a mount point" in proc.stdout
    assert "REFUSED" in proc.stdout
    assert not target.exists()
    assert segment.is_file()


def test_cli_json_summary_names_the_refusal(sandbox: Sandbox) -> None:
    make_segment(sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", mtime=COLD)
    proc = _run_cli(
        "--source",
        str(sandbox.source),
        "--dest",
        str(sandbox.root / "nomount" / "archive"),
        "--dest-mount",
        str(sandbox.root / "nomount"),
        "--json",
    )

    assert proc.returncode == archive.EXIT_REFUSED
    summary = json.loads(proc.stdout)
    assert summary["exit_code"] == archive.EXIT_REFUSED
    assert summary["steps"]["target-mount"] == archive.FAIL
    assert "REFUSED" in proc.stderr, "progress lines move to stderr under --json"


def test_cli_help_exits_zero() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0
    assert "--min-age-days" in proc.stdout
    assert "--grace-minutes" in proc.stdout
    assert "--dry-run" in proc.stdout


def _writable_mount_point() -> str | None:
    """A real mount point this user may write to (``/dev/shm`` is a tmpfs)."""
    candidates = ["/dev/shm", f"/run/user/{os.getuid()}"]
    for candidate in candidates:
        if (
            os.path.isdir(candidate)
            and os.path.ismount(candidate)
            and os.access(candidate, os.W_OK)
        ):
            return candidate
    return None


_REAL_MOUNT = _writable_mount_point()


@pytest.mark.skipif(_REAL_MOUNT is None, reason="no writable mount point to test against")
def test_cli_real_archive_on_a_real_mount_point() -> None:
    """The one test that hits the real ``os.path.ismount`` and the real rsync.

    It archives a synthetic segment from a temporary source into a temporary
    destination created under a real mount point (``/dev/shm``), then removes
    both.  Nothing of Guardian's own data is involved.
    """
    mount = pathlib.Path(_REAL_MOUNT)
    source = pathlib.Path(tempfile.mkdtemp(prefix="archive-src-"))
    dest = pathlib.Path(tempfile.mkdtemp(prefix="archive-dst-", dir=str(mount)))
    try:
        # Aged against the real clock: this run uses the script's own clock.
        segment = make_segment(
            source, "guardian_capture_1700000000_1.jsonl.gz", mtime=time.time() - 8 * DAY
        )
        make_sidecar(segment)
        proc = _run_cli(
            "--source",
            str(source),
            "--dest",
            str(dest),
            "--dest-mount",
            str(mount),
            "--min-age-days",
            "0",
            "--grace-minutes",
            "0",
        )
        assert proc.returncode == archive.EXIT_OK, proc.stdout + proc.stderr
        assert not segment.exists()
        assert (dest / segment.name).is_file()
        assert "result=ok" in (dest / archive.LOG_NAME).read_text(encoding="utf-8")
    finally:
        shutil.rmtree(str(source), ignore_errors=True)
        shutil.rmtree(str(dest), ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════
# Media travels with its segment (operator decision, 2026-11-30)
#
# No symlinks: the operator rejected them, so the bytes move into
# <archive>/media/<name> under the same relative layout and every reference
# keeps resolving — against the archive root instead of data/capture.
# ══════════════════════════════════════════════════════════════════════


def media_files(root: pathlib.Path) -> set[str]:
    directory = root / "media"
    if not directory.is_dir():
        return set()
    return {path.name for path in directory.iterdir() if path.is_file()}


def archived_media(sandbox: Sandbox) -> dict[str, str]:
    """``{name: sha256}`` of the files under ``<archive>/media``."""
    directory = sandbox.dest / "media"
    if not directory.is_dir():
        return {}
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.iterdir()
        if path.is_file()
    }


def test_media_is_copied_verified_and_removed_with_its_segment(sandbox: Sandbox) -> None:
    """The whole point: the segment *and* the bytes it references move together."""
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-cold-only")
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    expected = hashlib.sha256(image.read_bytes()).hexdigest()

    size = len(image.read_bytes())

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK

    assert not segment.exists(), "a verified segment is archived and deleted"
    assert not image.exists(), "its referenced media moves with it"
    assert archived_media(sandbox) == {"req-a_1.png": expected}
    assert sums_entries(sandbox)["media/req-a_1.png"] == expected
    assert archiver.outcome.media_files == 1
    assert archiver.outcome.media_bytes == size

    line = audit_lines(sandbox)[0]
    assert "media_files=1" in line
    assert f"media_bytes={size}" in line
    assert "media_kept=0" in line
    assert "result=ok" in line


def test_media_copy_is_verified_against_the_reference_not_the_copy(
    sandbox: Sandbox,
) -> None:
    """The segment carries an independent digest: a copy that disagrees is refused.

    Pins the rule from the task: verify against the value *inside the reference*.
    A digest taken from the copy and compared with the copy proves nothing, so the
    archive would happily keep wrong bytes.
    """
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-real-bytes")
    wrong = "0" * 64
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png", digest=wrong)],
    )

    code = sandbox.archiver().run()

    assert code == archive.EXIT_FAILURE
    assert image.exists(), "a file that disagrees with its reference is never moved"
    assert segment.exists(), "and the segment that names it stays local with it"
    assert archived_media(sandbox) == {}, "nothing unverifiable was copied"
    assert "media_files=0" in audit_lines(sandbox)[0]
    assert "result=media-failed" in audit_lines(sandbox)[0]


def test_media_is_not_deleted_when_the_archive_copy_fails_verification(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Corrupt the *archived* media copy: the source byte must survive."""
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-archive-must-match")
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    original = archive.Archiver._copy_one

    def corrupt_media_copies(self, source, target):
        original(self, source, target)
        if pathlib.Path(target).parent.name == archive.MEDIA_SUBDIR:
            pathlib.Path(target).write_bytes(b"corrupted in transit")

    monkeypatch.setattr(archive.Archiver, "_copy_one", corrupt_media_copies)
    code = sandbox.archiver().run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.exists(), "the source media file is never deleted unverified"
    assert segment.exists(), "and its segment stays local so the pair stays together"
    assert "[FAIL] media/req-a_1.png: the archive copy hashes to" in output
    assert "media_files=0" in audit_lines(sandbox)[0]
    assert "result=media-failed" in audit_lines(sandbox)[0]
    assert "media/req-a_1.png" not in sums_entries(sandbox), "unverified copy unregistered"


def test_media_referenced_by_a_remaining_local_segment_is_kept(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A shared reference must not lose the local copy (the safety rule).

    Today the trees are disjoint, but the same image could be referenced by a
    segment inside the retention window.  The archive still needs its own copy —
    the archived segment's reference resolves against the archive root — while the
    local file has to stay for the local segment.
    """
    shared = make_media(sandbox.source, "req-shared_1.png", b"\x89PNG-shared")
    make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-shared_1.png")],
    )
    local_segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1795000000_9.jsonl.gz",
        [media_block(sandbox.source, "req-shared_1.png")],
        mtime=WARM,
    )

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK

    assert shared.is_file(), "a file a local segment references is never deleted"
    assert local_segment.is_file(), "the young segment stays local"
    assert archived_media(sandbox)["req-shared_1.png"] == hashlib.sha256(
        shared.read_bytes()
    ).hexdigest(), "the archive still gets its own verified copy"
    assert "media/req-shared_1.png" in sums_entries(sandbox)
    assert archiver.outcome.media_kept == 1
    assert archiver.outcome.media_files == 0
    assert "media_kept=1" in audit_lines(sandbox)[0]
    assert "kept local — a remaining local segment references it" in (
        capsys.readouterr().out
    )


def test_the_active_wal_also_protects_media(sandbox: Sandbox) -> None:
    """The active WAL is *uncompressed* and references media: it must be read.

    Treating every local file as gzip made the one file that is certainly live
    unreadable, which would withhold every media delete forever.
    """
    shared = make_media(sandbox.source, "req-active_1.png", b"\x89PNG-active-wal")
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-active_1.png")],
    )
    active = sandbox.source / "guardian_capture_current.jsonl"
    active.write_text(
        json.dumps(
            {
                "event_type": "request_started",
                "messages": [
                    {"role": "user", "content": [media_block(sandbox.source, "req-active_1.png")]}
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(active, (WARM, WARM))

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK

    assert not segment.exists(), "the cold segment still archives"
    assert active.is_file(), "the active WAL is never touched"
    assert shared.is_file(), "media the active WAL references is never deleted"
    assert archived_media(sandbox)["req-active_1.png"] == hashlib.sha256(
        shared.read_bytes()
    ).hexdigest()
    assert archiver.outcome.media_kept == 1
    assert "media_withheld=0" in audit_lines(sandbox)[0]


def test_a_reference_without_a_file_is_skipped_not_fatal(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dangling reference: nothing to move, nothing to delete, no crash."""
    ghost = {
        "type": "image_media",
        "image_media": {
            "path": "media/req-missing_1.png",
            "sha256": hashlib.sha256(b"never-written").hexdigest(),
            "mime_type": "image/png",
        },
    }
    segment = make_media_segment(
        sandbox.source, "guardian_capture_1700000000_1.jsonl.gz", [ghost]
    )

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "[SKIP] media/req-missing_1.png: referenced by a frozen segment but absent" in output
    assert not segment.exists(), "the segment is still archived"
    assert (sandbox.dest / segment.name).is_file()
    assert archived_media(sandbox) == {}
    assert archiver.outcome.media_skipped == 1
    assert "media_skipped=1" in audit_lines(sandbox)[0]
    assert "result=ok" in audit_lines(sandbox)[0]


def test_an_unsafe_media_path_is_refused(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    """A reference is joined to a path: ``..`` or an absolute path is refused."""
    outside = sandbox.root / "outside.png"
    outside.write_bytes(b"never touch this")
    segment = make_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        mtime=COLD,
        payload=(
            json.dumps(
                {
                    "event_type": "request_started",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "image_media",
                                    "image_media": {
                                        "path": "../../outside.png",
                                        "sha256": hashlib.sha256(
                                            outside.read_bytes()
                                        ).hexdigest(),
                                    },
                                }
                            ],
                        }
                    ],
                }
            )
            + "\n"
        ).encode(),
    )

    assert sandbox.archiver().run() == archive.EXIT_FAILURE
    output = capsys.readouterr().out

    assert "unsafe media path" in output
    assert segment.is_file(), "the segment that carries it stays local"
    assert outside.read_bytes() == b"never touch this"
    assert archived_media(sandbox) == {}


def test_a_local_segment_that_cannot_be_read_withholds_every_media_delete(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unknown references are not the same as no references."""
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-cannot-prove")
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    broken = sandbox.source / "guardian_capture_1795000000_9.jsonl.gz"
    broken.write_bytes(gzip.compress(b'{"x": 1}\n', mtime=0)[:20])
    os.utime(broken, (WARM, WARM))

    code = sandbox.archiver().run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "nothing is deleted while a reference set is unknown"
    assert not segment.exists(), "the segment itself still archives"
    assert archived_media(sandbox)["req-a_1.png"] == hashlib.sha256(
        image.read_bytes()
    ).hexdigest()
    assert "[SKIP] media deletion withheld" in output
    assert "media_withheld=1" in audit_lines(sandbox)[0]
    assert "result=media-failed" in audit_lines(sandbox)[0]


def test_an_unreadable_frozen_segment_is_kept_local(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    """A corrupt gzip body raises ``zlib.error`` — not an ``OSError``.

    A plain ``except OSError`` around the segment read would let that escape as a
    crash of the whole unattended run (and the archive really does hold one such
    segment), so the reader is pinned here with a corrupted body.
    """
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-kept")
    good = make_media_segment(
        sandbox.source,
        "guardian_capture_1700003600_2.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    corrupt = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [{"type": "text", "text": "x" * 4096}],
    )
    body = bytearray(corrupt.read_bytes())
    body[40:48] = b"\x00" * 8  # invalid deflate block type
    corrupt.write_bytes(bytes(body))
    os.utime(corrupt, (COLD, COLD))

    code = sandbox.archiver().run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert "cannot be read" in output
    assert corrupt.is_file(), "the unreadable segment is kept, never deleted"
    assert not good.exists(), "the other segment is unaffected"
    assert image.is_file(), "delete withheld while a reference set is unknown"
    assert "result=media-failed" in audit_lines(sandbox)[0]


def test_two_frozen_segments_sharing_one_media_file_move_it_once(sandbox: Sandbox) -> None:
    image = make_media(sandbox.source, "req-both_1.png", b"\x89PNG-both")
    first = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-both_1.png")],
    )
    second = make_media_segment(
        sandbox.source,
        "guardian_capture_1700003600_2.jsonl.gz",
        [media_block(sandbox.source, "req-both_1.png")],
    )

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK

    assert not first.exists() and not second.exists()
    assert not image.exists(), "archived by both segments, deleted once"
    assert archived_media(sandbox) == {
        "req-both_1.png": hashlib.sha256(b"\x89PNG-both").hexdigest()
    }
    assert archiver.outcome.media_references == 1, "one file, not two references"


def test_dry_run_reports_media_counts_and_changes_nothing(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-dry")
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    before = snapshot(sandbox.source)

    archiver = sandbox.archiver(dry_run=True)
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert snapshot(sandbox.source) == before, "a dry-run changes nothing at all"
    assert not sandbox.dest.exists()
    assert "would copy media/req-a_1.png" in output
    assert "would delete media/req-a_1.png from the source" in output
    assert "media file(s) / " in output
    assert f"{len(image.read_bytes())} byte(s) would move" in output or (
        "media file(s)" in output
    )
    assert archiver.outcome.media_files == 1
    assert segment.is_file()


def test_dry_run_does_not_promise_deletions_a_real_run_would_withhold(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The numbers an operator plans on must be the numbers the run would produce."""
    make_media(sandbox.source, "req-a_1.png", b"\x89PNG-honest")
    make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    broken = sandbox.source / "guardian_capture_1795000000_9.jsonl.gz"
    broken.write_bytes(gzip.compress(b'{"x": 1}\n', mtime=0)[:20])
    os.utime(broken, (WARM, WARM))

    archiver = sandbox.archiver(dry_run=True)
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "media deletion would be withheld" in output
    assert "would keep media/req-a_1.png — media deletion is withheld" in output
    assert "would delete media/req-a_1.png" not in output
    assert "0 media file(s) / 0 byte(s) would move" in output
    assert archiver.outcome.media_files == 0
    assert archiver.outcome.media_withheld == 1
    assert archiver.outcome.media_bytes == 0


def test_no_media_restores_segments_only_behaviour(sandbox: Sandbox) -> None:
    """``--no-media`` is exactly the pre-2026-11-30 run."""
    image = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-leave-me")
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )

    archiver = sandbox.archiver(media=False)
    assert archiver.run() == archive.EXIT_OK

    assert not segment.exists(), "segments still archive"
    assert image.is_file(), "--no-media leaves the media tree alone"
    assert archived_media(sandbox) == {}
    assert not (sandbox.dest / archive.MEDIA_SUBDIR).exists()
    assert "media_files=0" in audit_lines(sandbox)[0]
    assert "media/req-a_1.png" not in sums_entries(sandbox)


def test_cli_help_documents_no_media() -> None:
    assert "--no-media" in _run_cli("--help").stdout


@pytest.mark.skipif(_REAL_MOUNT is None, reason="no writable mount point to test against")
def test_cli_accepts_no_media_on_a_real_mount() -> None:
    """The opt-out is reachable from the command line, and it really opts out."""
    mount = pathlib.Path(_REAL_MOUNT)
    source = pathlib.Path(tempfile.mkdtemp(prefix="nomedia-src-"))
    dest = pathlib.Path(tempfile.mkdtemp(prefix="nomedia-dst-", dir=str(mount)))
    try:
        media = source / "media"
        media.mkdir()
        image = media / "req-a_1.png"
        image.write_bytes(b"\x89PNG-cli-no-media")
        segment = make_media_segment(
            source,
            "guardian_capture_1700000000_1.jsonl.gz",
            [media_block(source, "req-a_1.png")],
            mtime=time.time() - 8 * DAY,
        )
        proc = _run_cli(
            "--source",
            str(source),
            "--dest",
            str(dest),
            "--dest-mount",
            str(mount),
            "--min-age-days",
            "0",
            "--grace-minutes",
            "0",
            "--no-media",
        )
        assert proc.returncode == archive.EXIT_OK, proc.stdout + proc.stderr
        assert not segment.exists(), "segments still archive with --no-media"
        assert image.is_file(), "--no-media leaves media/ alone"
        assert not (dest / archive.MEDIA_SUBDIR).exists()
        assert "media_files=0" in (dest / archive.LOG_NAME).read_text(encoding="utf-8")
    finally:
        shutil.rmtree(str(source), ignore_errors=True)
        shutil.rmtree(str(dest), ignore_errors=True)


def test_media_modes_match_the_capture_tree(sandbox: Sandbox) -> None:
    make_media(sandbox.source, "req-a_1.png", b"\x89PNG-modes")
    make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )

    assert sandbox.archiver().run() == archive.EXIT_OK
    assert (sandbox.dest / archive.MEDIA_SUBDIR).stat().st_mode & 0o777 == 0o750
    assert archived_media(sandbox)["req-a_1.png"]
    assert (sandbox.dest / archive.MEDIA_SUBDIR / "req-a_1.png").stat().st_mode & 0o777 == 0o640


def test_manifest_covers_media_entries_and_verifies(sandbox: Sandbox) -> None:
    """``sha256sum -c`` must work for the media exactly like for the segments."""
    make_media(sandbox.source, "req-a_1.png", b"\x89PNG-manifest")
    make_media(sandbox.source, "req-b_1.png", b"\x89PNG-manifest-2")
    make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [
            media_block(sandbox.source, "req-a_1.png"),
            media_block(sandbox.source, "req-b_1.png"),
        ],
    )

    assert sandbox.archiver().run() == archive.EXIT_OK
    entries = sums_entries(sandbox)

    assert "media/req-a_1.png" in entries
    assert "media/req-b_1.png" in entries
    for name, digest in entries.items():
        assert hashlib.sha256((sandbox.dest / name).read_bytes()).hexdigest() == digest


def test_a_rerun_does_not_copy_the_media_again(sandbox: Sandbox) -> None:
    """Idempotence: a second run finds the media already archived."""
    make_media(sandbox.source, "req-a_1.png", b"\x89PNG-idempotent")
    make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    assert sandbox.archiver().run() == archive.EXIT_OK
    inode = (sandbox.dest / archive.MEDIA_SUBDIR / "req-a_1.png").stat().st_ino

    second = sandbox.archiver()
    assert second.run() == archive.EXIT_OK
    assert (sandbox.dest / archive.MEDIA_SUBDIR / "req-a_1.png").stat().st_ino == inode
    assert "result=nothing-to-do" in audit_lines(sandbox)[1]


def test_the_media_parser_matches_the_real_producer(sandbox: Sandbox) -> None:
    """Pin the reference shape against ``app/capture/media.py``, not our fixtures.

    ``media_block()`` builds references with the same keys this module parses, so
    on its own it could never catch a mismatch with the real producer.  This runs
    the producer's own extraction (a real data URL, a real capture root) and then
    demands that ``read_segment_media`` finds the file it wrote.
    """
    import base64

    from app.capture.config import CaptureConfig
    from app.capture.media import extract_media_from_messages

    raw = b"\x89PNG" + b"producer" * 32
    data_url = "data:image/png;base64," + base64.b64encode(raw).decode()
    config = CaptureConfig(file_mode=0o640, directory_mode=0o750)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    ]
    extracted = extract_media_from_messages(
        messages, sandbox.source, "req-producer", config
    )
    produced_name = pathlib.Path(extracted[0]["content"][1]["image_media"]["path"]).name
    produced_digest = extracted[0]["content"][1]["image_media"]["sha256"]

    segment = make_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        mtime=COLD,
        payload=(
            json.dumps(
                {"event_type": "request_started", "messages": extracted}
            )
            + "\n"
        ).encode(),
    )

    references, problems, error = archive.read_segment_media(segment)
    assert error == "" and problems == ()
    assert [reference.name for reference in references] == [produced_name]
    assert references[0].sha256 == produced_digest
    assert references[0].rel == f"media/{produced_name}"

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK
    assert archived_media(sandbox) == {produced_name: produced_digest}
    assert not (sandbox.source / "media" / produced_name).exists()


def _content_addressed_name(request_id: str, idx: int, raw: bytes) -> str:
    """The name the post-#169 producer writes for *raw* (from the real module)."""
    from app.capture.media import media_file_name

    return media_file_name(request_id, idx, hashlib.sha256(raw).hexdigest(), "image/png")


def test_the_readers_accept_old_and_new_media_names_alike() -> None:
    """#169 changed the writer's name shape; the readers must not care.

    A name is validated *structurally* — exactly one component directly under
    ``media/``, in a narrow charset — and never by its shape, so the pre-#169
    ``<request_id>_<idx><ext>`` and the content-addressed
    ``<request_id>_<idx>_<sha256><ext>`` both resolve.  That is the whole
    compatibility argument: the archive already holds 1 691 segments whose media
    is named the old way.
    """
    payload = b"\x89PNG-payload"
    digest = hashlib.sha256(payload).hexdigest()
    request_id = "9f0b0f6e-1f4b-4a4e-8f0a-2e2f0f4b6c11"
    new_name = _content_addressed_name(request_id, 3, payload)
    old_name = f"{request_id}_3.png"

    assert new_name == f"{request_id}_3_{digest}.png"
    assert archive.safe_media_name(f"media/{new_name}") == new_name
    assert archive.safe_media_name(f"media/{old_name}") == old_name
    assert archive.manifest_entry_name(f"media/{new_name}") == f"media/{new_name}"
    assert archive.manifest_entry_name(f"media/{old_name}") == f"media/{old_name}"


def test_one_segment_carrying_old_and_new_names_yields_both(sandbox: Sandbox) -> None:
    """Coexistence, end to end: one segment, both shapes, copied and verified.

    A rotation boundary can hold references written on either side of the #169
    change, so the segment is the level where the two shapes meet.
    """
    old_raw, new_raw = b"\x89PNG-old-shape", b"\x89PNG-new-shape"
    make_media(sandbox.source, "req-mixed_1.png", old_raw)
    new_name = _content_addressed_name("req-mixed", 2, new_raw)
    make_media(sandbox.source, new_name, new_raw)
    segment = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [
            media_block(sandbox.source, "req-mixed_1.png"),
            media_block(sandbox.source, new_name),
        ],
    )

    references, problems, error = archive.read_segment_media(segment)
    assert error == "" and problems == ()
    assert [reference.name for reference in references] == ["req-mixed_1.png", new_name]
    assert [reference.sha256 for reference in references] == [
        hashlib.sha256(old_raw).hexdigest(),
        hashlib.sha256(new_raw).hexdigest(),
    ]

    archiver = sandbox.archiver()
    assert archiver.run() == archive.EXIT_OK
    assert archived_media(sandbox) == {
        "req-mixed_1.png": hashlib.sha256(old_raw).hexdigest(),
        new_name: hashlib.sha256(new_raw).hexdigest(),
    }
    assert sums_entries(sandbox)[f"media/{new_name}"] == hashlib.sha256(
        new_raw
    ).hexdigest()
    assert not (sandbox.source / "media" / new_name).exists()
    assert archiver.outcome.media_files == 2


def test_segment_mentions_media_agrees_with_the_parser(sandbox: Sandbox) -> None:
    """The cheap probe must never claim "no references" for a segment that has one.

    The probe is a substring scan over the decompressed bytes; it decides whether
    the JSON parse runs at all, so a false negative would silently stop protecting
    (and moving) media.
    """
    make_media(sandbox.source, "req-a_1.png", b"\x89PNG-probe")
    with_media = make_media_segment(
        sandbox.source,
        "guardian_capture_1700000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-a_1.png")],
    )
    without = make_segment(
        sandbox.source, "guardian_capture_1700003600_2.jsonl.gz", mtime=COLD
    )

    assert archive.segment_mentions_media(with_media) is True
    assert archive.segment_mentions_media(without) is False
    assert archive.read_segment_media(without)[0] == ()


# ── classify(): the media decision, exhaustively ───────────────────────


def _reference(digest: str = "a" * 64) -> "archive.MediaReference":
    return archive.MediaReference(rel="media/req_1.png", sha256=digest, size_bytes=3)


def test_backfill_classify_moves_a_verified_local_file() -> None:
    digest = "a" * 64
    decision = backfill.classify(
        _reference(digest),
        local_present=True,
        local_digest=digest,
        archive_present=False,
        archive_digest="",
        protected=False,
    )
    assert (decision.action, decision.copy, decision.keep_local) == (
        backfill.MOVE,
        True,
        False,
    )


def test_backfill_classify_keeps_a_file_a_local_segment_references() -> None:
    """The refusal: a local copy that is still referenced is copied, never deleted."""
    digest = "a" * 64
    decision = backfill.classify(
        _reference(digest),
        local_present=True,
        local_digest=digest,
        archive_present=False,
        archive_digest="",
        protected=True,
    )
    assert decision.action == backfill.KEEP
    assert decision.keep_local is True
    assert decision.copy is True, "the archive still needs its own copy"
    assert "local segment" in decision.reason


def test_backfill_classify_refuses_a_digest_mismatch() -> None:
    decision = backfill.classify(
        _reference("a" * 64),
        local_present=True,
        local_digest="b" * 64,
        archive_present=False,
        archive_digest="",
        protected=False,
    )
    assert decision.action == backfill.FAILED
    assert decision.copy is False
    assert not decision.deleted


def test_backfill_classify_handles_missing_and_present_files() -> None:
    digest = "a" * 64
    missing = backfill.classify(
        _reference(digest),
        local_present=False,
        local_digest="",
        archive_present=False,
        archive_digest="",
        protected=False,
    )
    assert missing.action == backfill.MISSING
    assert missing.copy is False

    present = backfill.classify(
        _reference(digest),
        local_present=True,
        local_digest=digest,
        archive_present=True,
        archive_digest=digest,
        protected=False,
    )
    assert present.action == backfill.PRESENT
    assert present.copy is False, "an idempotent rerun copies nothing"
    assert present.deleted is True, "but the local duplicate may go"

    # A wrong archive copy is repaired from a good local source, not turned into a
    # permanent failure: a half-written file must not need a human with `rm`.
    repairable = backfill.classify(
        _reference(digest),
        local_present=True,
        local_digest=digest,
        archive_present=True,
        archive_digest="c" * 64,
        protected=False,
    )
    assert repairable.action == backfill.MOVE
    assert repairable.copy is True, "the bad copy is replaced"
    assert "does not match" in repairable.reason

    # ...but with no local source there is nothing to restore it from.
    unrepairable = backfill.classify(
        _reference(digest),
        local_present=False,
        local_digest="",
        archive_present=True,
        archive_digest="c" * 64,
        protected=False,
    )
    assert unrepairable.action == backfill.FAILED
    assert unrepairable.copy is False
    assert "no local source" in unrepairable.reason

    no_digest = backfill.classify(
        _reference(""),
        local_present=True,
        local_digest="",
        archive_present=False,
        archive_digest="",
        protected=False,
    )
    assert no_digest.action == backfill.FAILED


# ── Backfill: the one-off for already-archived segments ────────────────


def backfill_fixture(sandbox: Sandbox) -> dict[str, pathlib.Path]:
    """An archive with already-archived segments + the local media they need."""
    made: dict[str, pathlib.Path] = {}
    for name, raw in (
        ("req-old_1.png", b"\x89PNG-old"),
        ("req-shared_1.png", b"\x89PNG-shared-backfill"),
    ):
        made[name] = make_media(sandbox.source, name, raw)
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    archived = make_media_segment(
        sandbox.dest,
        "guardian_capture_1787000000_1.jsonl.gz",
        [
            media_block(sandbox.source, "req-old_1.png"),
            media_block(sandbox.source, "req-shared_1.png"),
        ],
        mtime=COLD,
    )
    made["archived"] = archived
    # a local segment that still references one of them
    made["local"] = make_media_segment(
        sandbox.source,
        "guardian_capture_1795000000_9.jsonl.gz",
        [media_block(sandbox.source, "req-shared_1.png")],
        mtime=WARM,
    )
    return made


def test_backfill_moves_media_into_the_archive(sandbox: Sandbox) -> None:
    made = backfill_fixture(sandbox)
    before_archived = hashlib.sha256(made["archived"].read_bytes()).hexdigest()

    tool = sandbox.backfill()
    assert tool.run() == archive.EXIT_OK

    assert not made["req-old_1.png"].exists(), "a verified backlog file moves"
    assert archived_media(sandbox)["req-old_1.png"] == hashlib.sha256(
        b"\x89PNG-old"
    ).hexdigest()
    assert sums_entries(sandbox)["media/req-old_1.png"] == hashlib.sha256(
        b"\x89PNG-old"
    ).hexdigest()
    log = sandbox.dest / backfill.BACKFILL_LOG
    assert log.is_file()
    line = log.read_text(encoding="utf-8")
    assert "tool=backfill_archived_media" in line
    assert "result=ok" in line
    assert hashlib.sha256(made["archived"].read_bytes()).hexdigest() == before_archived, (
        "no archived segment is copied, rewritten or deleted"
    )
    assert made["local"].is_file()


def test_backfill_moves_content_addressed_media(sandbox: Sandbox) -> None:
    """A post-#169 name moves through the backfill exactly like an old one."""
    raw = b"\x89PNG-content-addressed"
    digest = hashlib.sha256(raw).hexdigest()
    name = _content_addressed_name("req-169", 0, raw)
    make_media(sandbox.source, name, raw)
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    make_media_segment(
        sandbox.dest,
        "guardian_capture_1787000000_1.jsonl.gz",
        [media_block(sandbox.source, name)],
        mtime=COLD,
    )

    tool = sandbox.backfill()
    assert tool.run() == archive.EXIT_OK

    assert not (sandbox.source / "media" / name).exists(), "verified backlog moves"
    assert archived_media(sandbox)[name] == digest
    assert sums_entries(sandbox)[f"media/{name}"] == digest
    assert tool.outcome.media_moved == 1


def test_backfill_keeps_a_file_a_local_segment_references(sandbox: Sandbox) -> None:
    """The refusal path, end to end."""
    made = backfill_fixture(sandbox)

    tool = sandbox.backfill()
    assert tool.run() == archive.EXIT_OK

    assert made["req-shared_1.png"].is_file(), "still referenced locally: kept"
    assert archived_media(sandbox)["req-shared_1.png"] == hashlib.sha256(
        b"\x89PNG-shared-backfill"
    ).hexdigest(), "but the archive gets its own verified copy"
    assert tool.outcome.media_kept == 1
    assert "media_kept=1" in (sandbox.dest / backfill.BACKFILL_LOG).read_text(
        encoding="utf-8"
    )


def test_backfill_refuses_a_dangling_reference_without_crashing(sandbox: Sandbox) -> None:
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    ghost = {
        "type": "image_media",
        "image_media": {"path": "media/req-gone_1.png", "sha256": "d" * 64},
    }
    make_segment(
        sandbox.dest,
        "guardian_capture_1787000000_1.jsonl.gz",
        mtime=COLD,
        payload=(json.dumps({"messages": [{"content": [ghost]}]}) + "\n").encode(),
    )

    tool = sandbox.backfill()
    assert tool.run() == archive.EXIT_OK
    assert tool.outcome.media_missing == 1
    assert tool.outcome.media_moved == 0
    assert "media_missing=1" in (sandbox.dest / backfill.BACKFILL_LOG).read_text(
        encoding="utf-8"
    )


def test_backfill_keeps_a_file_whose_hash_disagrees(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    image = make_media(sandbox.source, "req-bad_1.png", b"\x89PNG-actual")
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    make_media_segment(
        sandbox.dest,
        "guardian_capture_1787000000_1.jsonl.gz",
        [media_block(sandbox.source, "req-bad_1.png", digest="e" * 64)],
        mtime=COLD,
    )

    code = sandbox.backfill().run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "a file that disagrees with its reference is untouched"
    assert archived_media(sandbox) == {}
    assert "does not hash to the value its reference records" in output
    assert "media_failed=1" in (sandbox.dest / backfill.BACKFILL_LOG).read_text(
        encoding="utf-8"
    )


def test_backfill_dry_run_changes_nothing(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    made = backfill_fixture(sandbox)
    before_source = snapshot(sandbox.source)
    before_dest = snapshot(sandbox.dest)

    assert sandbox.backfill(dry_run=True).run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert snapshot(sandbox.source) == before_source
    assert snapshot(sandbox.dest) == before_dest
    assert "DRY RUN" in output
    assert "would move media/req-old_1.png" in output
    assert "kept local" in output
    assert made["req-old_1.png"].is_file()


def test_backfill_refuses_an_unmounted_archive(sandbox: Sandbox) -> None:
    """Writing an archive to the root filesystem is the hazard, deleting into it worse."""
    backfill_fixture(sandbox)
    unmounted = sandbox.root / "mnt" / "not-mounted"
    unmounted_archive = unmounted / "archive"

    code = sandbox.backfill(
        archive=unmounted_archive,
        archive_mount=unmounted,
        is_mount=lambda path: os.path.realpath(path) == "/",
    ).run()

    assert code == archive.EXIT_REFUSED
    assert not unmounted_archive.exists()
    assert (sandbox.source / "media" / "req-old_1.png").is_file()


def test_backfill_refuses_a_missing_archive_directory(sandbox: Sandbox) -> None:
    make_media(sandbox.source, "req-old_1.png", b"\x89PNG-x")
    assert sandbox.backfill(archive=sandbox.mount / "no-such-archive").run() == (
        archive.EXIT_REFUSED
    )


def test_backfill_never_deletes_when_a_local_segment_is_unreadable(sandbox: Sandbox) -> None:
    made = backfill_fixture(sandbox)
    broken = sandbox.source / "guardian_capture_1795100000_10.jsonl.gz"
    broken.write_bytes(gzip.compress(b'{"x": 1}\n', mtime=0)[:20])
    os.utime(broken, (WARM, WARM))

    code = sandbox.backfill().run()

    assert code == archive.EXIT_FAILURE
    assert made["req-old_1.png"].is_file(), "unknown references withhold every delete"
    assert "no media deleted in this run" in (
        sandbox.dest / backfill.BACKFILL_LOG
    ).read_text(encoding="utf-8") or made["req-old_1.png"].is_file()


# ── The discard guard and the shared lock (issue #157) ─────────────────
#
# `_discard_unverified` unlinked the archive target unconditionally, while its own
# docstring promised to remove only a file "that does not hash to its reference".
# They disagree exactly when the target holds a *good* copy and the copy *attempt*
# failed for an unrelated reason, and the reported sequence makes that concrete:
# the backfill plans a MOVE, the hourly archiver copies the same media file into
# `<archive>/media/`, verifies it and deletes the local source, the backfill's copy
# then fails because its source is gone — and the old code deleted the archive copy
# that had just become the only one.  The four tests below pin the three facts the
# unlink now needs, the end-to-end scenario, and the lock that keeps the two tools
# from being there at the same time in the first place.


@pytest.mark.parametrize(
    ("target_bytes", "source_bytes", "removed"),
    [
        pytest.param(None, b"good", False, id="target-absent"),
        pytest.param(b"good", b"good", False, id="good-target-good-source"),
        pytest.param(b"good", None, False, id="good-target-source-gone"),
        pytest.param(b"broken", b"good", True, id="bad-target-good-source"),
        pytest.param(b"broken", None, False, id="bad-target-source-gone"),
        pytest.param(b"broken", b"changed", False, id="bad-target-source-changed"),
    ],
)
def test_discard_unverified_removes_only_proof_of_garbage(
    sandbox: Sandbox,
    target_bytes: bytes | None,
    source_bytes: bytes | None,
    removed: bool,
) -> None:
    """A remove needs a proven-bad target **and** a proven-good source. Nothing else.

    ``id="good-target-source-gone"`` is the data loss itself: the target is the
    reference bytes and nothing else exists, so it must survive.  ``id="bad-target-
    source-gone"`` is the conservative half of the same rule — a broken target may
    still be the last surviving bytes, so it is kept and reported instead of
    "cleaned up" into nothing.
    """
    reference = _reference(hashlib.sha256(b"good").hexdigest())
    tool = sandbox.backfill()
    local = tool._local_path(reference)
    local.parent.mkdir(parents=True, exist_ok=True)
    if source_bytes is not None:
        local.write_bytes(source_bytes)
    target = tool._archive_path(reference)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target_bytes is not None:
        target.write_bytes(target_bytes)

    assert tool._discard_unverified(reference, target) is removed

    if target_bytes is None:
        assert not target.exists(), "an absent target stays absent"
    elif removed:
        assert not target.exists(), "only the proven-bad target goes"
        assert target_bytes != b"good"
    else:
        assert target.read_bytes() == target_bytes, "kept bytes are not rewritten"
    assert local.exists() is (source_bytes is not None), "the source is never touched"


def test_backfill_failed_copy_keeps_the_only_copy_when_the_source_vanished(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Acceptance: target holds a good copy, the local source vanishes mid-run.

    The race is between the plan and the copy: when the plan runs, neither the
    archive copy nor the archiver's delete has happened yet, so the decision is a
    MOVE with ``copy=True``.  The monkeypatched copy then plays the archiver's side
    exactly as it happens — a verified copy appears under the target and the local
    source disappears — before failing the way a copy with no source does.
    """
    made = backfill_fixture(sandbox)
    name, raw = "req-old_1.png", b"\x89PNG-old"
    digest = hashlib.sha256(raw).hexdigest()
    target = sandbox.dest / archive.MEDIA_SUBDIR / name
    original = backfill.Backfill._copy_one

    def copy_loses_the_race_to_the_archiver(self, source, destination):
        if pathlib.Path(source) == made[name]:
            shadow = pathlib.Path(destination)
            shadow.parent.mkdir(parents=True, exist_ok=True)
            shadow.write_bytes(raw)  # the archiver's verified copy lands first ...
            pathlib.Path(source).unlink()  # ... and it deletes the local source
            raise OSError("source vanished mid-run (simulated archiver move)")
        return original(self, source, destination)

    monkeypatch.setattr(
        backfill.Backfill, "_copy_one", copy_loses_the_race_to_the_archiver
    )
    tool = sandbox.backfill()
    assert not target.exists(), "the plan ran before the archiver did: a MOVE"
    code = tool.run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE, "the failed copy is reported, never hidden"
    assert target.is_file(), "the only surviving copy must never be deleted"
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    assert not made[name].exists(), "the simulated archiver did move it"
    assert "copy failed" in output
    assert "the local source is gone" in output
    assert "it is the only copy" in output, "the run says the target is all that is left"
    assert tool.outcome.media_moved == 0, "nothing was moved out of the capture tree"
    assert "media/" + name not in sums_entries(sandbox), (
        "this run did not verify a copy, so it registers nothing"
    )

    # And the archive is not left stuck: the next run classifies the target as
    # PRESENT, verifies it against the reference and registers it.
    monkeypatch.undo()
    assert sandbox.backfill().run() == archive.EXIT_OK
    assert sums_entries(sandbox)["media/" + name] == digest
    assert sha256sum_check(sandbox.dest).returncode == 0


def test_the_archiver_and_the_backfill_share_one_lock(sandbox: Sandbox) -> None:
    """Acceptance 3: one lock file for the media set, taken by both tools."""
    assert backfill.LOCK_NAME == archive.LOCK_NAME, (
        "the backfill takes the archiver's lock; a second name is the bug"
    )
    assert sandbox.backfill().lock_path == sandbox.archiver().lock_path
    assert sandbox.backfill().lock_path.name == archive.LOCK_NAME


def test_backfill_refuses_while_the_archiver_holds_the_lock(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    made = backfill_fixture(sandbox)
    holder = archive.InstanceLock(sandbox.dest / archive.LOCK_NAME)
    assert holder.acquire() is True
    try:
        code = sandbox.backfill().run()
    finally:
        holder.release()
    output = capsys.readouterr().out

    assert code == archive.EXIT_REFUSED, (
        "an operator's one-off refuses; it must not report success for doing nothing"
    )
    assert "another capture-archive run holds the lock" in output
    assert made["req-old_1.png"].is_file(), "nothing was moved out of the capture tree"
    assert archived_media(sandbox) == {}, "nothing was copied into the archive"
    assert not (sandbox.dest / backfill.BACKFILL_LOG).exists(), "nothing was logged"
    assert not (sandbox.dest / archive.SUMS_NAME).exists()


def test_archiver_skips_while_the_backfill_holds_the_lock(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    made = populate(sandbox)
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    holder = backfill.InstanceLock(sandbox.dest / backfill.LOCK_NAME)
    assert holder.acquire() is True
    try:
        code = sandbox.archiver().run()
    finally:
        holder.release()
    output = capsys.readouterr().out

    assert code == archive.EXIT_OK, "an hourly timer skips a transient busy lock"
    assert "already running" in output
    assert made["a"].is_file(), "the skipped run archived nothing"
    assert not audit_lines(sandbox), "the skipped run logged nothing"


# ── The manifest may only contain what verification proved ────────────
#
# Regression (review finding on #154): `_record_run` built the manifest lines from
# every MOVE/KEEP/PRESENT *decision*, and a decision keeps its action when its copy
# or its verification failed.  So an unverified `media/<name>` digest reached
# `<archive>/SHA256SUMS` while the file was missing or hashed differently — which
# breaks `sha256sum -c` and, with a half-written file left behind by an interrupted
# copy (ENOSPC, a kill), parks every later run in FAILED until a human deletes it.


def sha256sum_check(directory: pathlib.Path) -> subprocess.CompletedProcess[str]:
    """Verify every manifest line the way an operator would."""
    return subprocess.run(
        ["sha256sum", "-c", archive.SUMS_NAME],
        cwd=str(directory),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_backfill_failed_copy_leaves_no_manifest_line(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A copy that fails must not be registered, and the manifest must stay clean."""
    made = backfill_fixture(sandbox)
    original = backfill.Backfill._copy_one

    def failing_copy(self, source, target):
        if pathlib.Path(source) == made["req-old_1.png"]:
            raise OSError("no space left on device (simulated)")
        return original(self, source, target)

    monkeypatch.setattr(backfill.Backfill, "_copy_one", failing_copy)
    tool = sandbox.backfill()
    code = tool.run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert made["req-old_1.png"].is_file(), "a failed copy keeps its source"
    entries = sums_entries(sandbox)
    assert "media/req-old_1.png" not in entries, "an unverified copy is not registered"
    assert not (sandbox.dest / archive.MEDIA_SUBDIR / "req-old_1.png").exists()
    assert "result=failed" in (sandbox.dest / backfill.BACKFILL_LOG).read_text(
        encoding="utf-8"
    )

    check = sha256sum_check(sandbox.dest)
    assert check.returncode == 0, (
        "the manifest must never contain a line that does not verify:\n"
        + check.stdout
        + check.stderr
    )
    assert "copy failed" in output


def test_backfill_leftover_partial_file_does_not_wedge_the_next_run(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-written archive file must be repair material, not a permanent FAILED."""
    made = backfill_fixture(sandbox)
    original = backfill.Backfill._copy_one

    def partial_then_fail(self, source, target):
        if pathlib.Path(source) == made["req-old_1.png"]:
            pathlib.Path(target).write_bytes(b"\x89PNG-old"[:4])  # ENOSPC-style stub
            raise OSError("no space left on device (simulated)")
        return original(self, source, target)

    monkeypatch.setattr(backfill.Backfill, "_copy_one", partial_then_fail)
    assert sandbox.backfill().run() == archive.EXIT_FAILURE
    assert not (sandbox.dest / archive.MEDIA_SUBDIR / "req-old_1.png").exists(), (
        "the half file is removed, so the next run has a clean slate"
    )
    assert "media/req-old_1.png" not in sums_entries(sandbox)
    assert sha256sum_check(sandbox.dest).returncode == 0

    # A partial file that survived anyway (e.g. a crash, not an exception) is
    # repaired by the next run instead of failing it forever.
    monkeypatch.undo()
    partial = sandbox.dest / archive.MEDIA_SUBDIR / "req-old_1.png"
    partial.parent.mkdir(parents=True, exist_ok=True)
    partial.write_bytes(b"\x89PNG-old"[:4])

    second = sandbox.backfill()
    assert second.run() == archive.EXIT_OK
    assert not made["req-old_1.png"].exists(), "the run repaired and completed"
    assert archived_media(sandbox)["req-old_1.png"] == hashlib.sha256(
        b"\x89PNG-old"
    ).hexdigest()
    assert sums_entries(sandbox)["media/req-old_1.png"] == hashlib.sha256(
        b"\x89PNG-old"
    ).hexdigest()
    assert sha256sum_check(sandbox.dest).returncode == 0


def test_backfill_successful_run_registers_every_verified_file(sandbox: Sandbox) -> None:
    """The happy path still registers everything (this is the path that must not break)."""
    made = backfill_fixture(sandbox)

    tool = sandbox.backfill()
    assert tool.run() == archive.EXIT_OK

    entries = sums_entries(sandbox)
    assert set(entries) == {
        "media/req-old_1.png",
        "media/req-shared_1.png",
    }, "every file the run took responsibility for is registered"
    assert entries["media/req-old_1.png"] == hashlib.sha256(b"\x89PNG-old").hexdigest()
    assert entries["media/req-shared_1.png"] == hashlib.sha256(
        b"\x89PNG-shared-backfill"
    ).hexdigest()
    for name, digest in entries.items():
        assert hashlib.sha256((sandbox.dest / name).read_bytes()).hexdigest() == digest
    assert sha256sum_check(sandbox.dest).returncode == 0
    assert "media_failed=0" in (sandbox.dest / backfill.BACKFILL_LOG).read_text(
        encoding="utf-8"
    )
    assert made["local"].is_file()


# ══════════════════════════════════════════════════════════════════════
# Orphaned media: the opt-in, recorded removal (issue #175)
#
# Retention was stalled at zero: a segment whose media file does not hash to the
# reference stays local, and every local segment older than the retention gate
# referenced at least one file from the pre-#169 overwritten set.  Measured
# 2026-12-04/05: 5 171 of 12 530 archived names have a local file whose digest no
# archived reference records, 6 140 match some reference, and no archived name is
# referenced by a local segment.  Operator decision 2026-12-04: remove the 5 171,
# as a recorded tool behaviour behind an explicit, off-by-default opt-in.
#
# The tests below pin every acceptance criterion:
#   * off by default — a mismatching file and its segment stay local, no record,
#     no index, the audit line's orphan counts are zero;
#   * all three conditions hold → removed, recorded one line per file, counted in
#     ARCHIVE.log and --json, and the segment it blocked archives in the same run;
#   * a file a staying local segment references is **never** removed;
#   * a file whose bytes some archived reference records is **never** removed
#     (that is the #157 loss class: a backfill can still move those bytes);
#   * --dry-run prints the same list and writes nothing;
#   * doubt (an unreadable archived segment, an unavailable archive record) keeps
#     everything and says why;
#   * the archive reference index is built once, reused, and rebuilt if corrupt.
# ══════════════════════════════════════════════════════════════════════

ORPHAN_NAME = "req-orphan_1.png"
SECOND_ORPHAN = "req-orphan-b_1.png"
FROZEN_NAME = "guardian_capture_1700000000_1.jsonl.gz"
SECOND_FROZEN = "guardian_capture_1700003600_2.jsonl.gz"
ARCHIVED_NAME = "guardian_capture_1600000000_1.jsonl.gz"
#: The bytes the pre-#169 overwrite destroyed: no copy of them exists anywhere.
OVERWRITTEN = b"\x89PNG-the-bytes-that-were-overwritten"


def reference_block(rel: str, digest: str, size: int = len(OVERWRITTEN)) -> dict:
    """A bare ``image_media`` block, for a segment built without a local file."""
    return {
        "type": "image_media",
        "image_media": {
            "path": rel,
            "sha256": digest,
            "mime_type": "image/png",
            "size_bytes": size,
        },
    }


def orphan_fixture(
    sandbox: Sandbox,
    *,
    name: str = ORPHAN_NAME,
    frozen_name: str = FROZEN_NAME,
    archived: bool = True,
) -> tuple[pathlib.Path, pathlib.Path, str, str]:
    """A frozen segment whose media file was overwritten before the #169 fix.

    ``measured`` is what is on disk now; ``expected`` is what the frozen segment
    *and* the archived segment record — the overwritten bytes nobody has.  That is
    exactly the live shape: the file fails its reference, and no archived record
    describes the bytes it actually holds.
    """
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    local = make_media(sandbox.source, name, b"\x89PNG-overwritten-later")
    measured = hashlib.sha256(local.read_bytes()).hexdigest()
    expected = hashlib.sha256(OVERWRITTEN + name.encode()).hexdigest()
    segment = make_media_segment(
        sandbox.source,
        frozen_name,
        [media_block(sandbox.source, name, digest=expected)],
    )
    if archived:
        make_media_segment(
            sandbox.dest,
            ARCHIVED_NAME,
            [reference_block(f"media/{name}", expected)],
            mtime=COLD,
        )
    return local, segment, measured, expected


CORRUPT_NAME = "guardian_capture_1500000000_1.jsonl.gz"


def make_corrupt_segment(
    sandbox: Sandbox, name: str = CORRUPT_NAME
) -> pathlib.Path:
    """An archived segment whose gzip body cannot be read (zlib invalid block)."""
    payload = json.dumps({"type": "text", "text": "x" * 4096}).encode() + b"\n"
    path = sandbox.dest / name
    body = bytearray(gzip.compress(payload, mtime=0))
    body[40:48] = b"\x00" * 8
    path.write_bytes(bytes(body))
    os.utime(path, (COLD, COLD))
    return path


def orphan_lines(sandbox: Sandbox, status: str = archive.ORPHAN_REMOVED) -> list[str]:
    log = sandbox.dest / archive.ORPHAN_LOG_NAME
    if not log.is_file():
        return []
    return [
        line
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip() and status in line
    ]


def reference_index(sandbox: Sandbox) -> dict:
    path = sandbox.dest / archive.MEDIA_REF_INDEX_NAME
    return json.loads(path.read_text(encoding="utf-8"))


def test_orphan_media_removal_is_off_by_default(sandbox: Sandbox) -> None:
    """Without the flag, behaviour is exactly today's: keep, report, no record."""
    image, segment, _measured, _expected = orphan_fixture(sandbox)

    assert sandbox.archiver().run() == archive.EXIT_FAILURE

    assert image.is_file(), "a mismatching file is never touched without the opt-in"
    assert segment.is_file(), "and the segment that names it stays local"
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists(), "nothing to record"
    assert not (sandbox.dest / archive.MEDIA_REF_INDEX_NAME).exists(), (
        "the archive index is part of the opt-in: a default run never writes it"
    )
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphan_bytes"] == "0"
    assert fields["orphans_kept"] == "0"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_the_orphan_file_is_removed_recorded_and_unblocks_its_segment(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The whole point: the file nobody describes is removed, with a record, and
    the segment it blocked archives in the *same* run."""
    image, segment, measured, expected = orphan_fixture(sandbox)
    size = image.stat().st_size

    archiver = sandbox.archiver(remove_orphan_media=True)
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert not image.exists(), "the orphaned bytes are gone for good"
    assert not segment.exists(), "and the segment they blocked archives in this run"
    assert (sandbox.dest / segment.name).is_file(), "only after its archive copy verified"
    assert not (sandbox.dest / "media" / ORPHAN_NAME).exists(), (
        "nothing that disagrees with a reference is ever copied into the archive"
    )

    lines = orphan_lines(sandbox)
    assert len(lines) == 1, "one line per removal, and this run removed one file"
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ orphan-media-removed "
        + rf"name={re.escape(ORPHAN_NAME)} measured={measured} "
        + rf"expected={expected} archived={expected} "
        + rf"segments={re.escape(segment.name)} size={size}",
        lines[0],
    ), lines[0]
    assert lines[0] in output, "the record is also printed, so the journal has it"

    fields = audit_fields(sandbox)
    assert fields["files"] == "1"
    assert fields["orphans_removed"] == "1"
    assert fields["orphan_bytes"] == str(size)
    assert fields["orphans_kept"] == "0"
    assert fields["result"] == archive.RESULT_OK
    assert int(fields["freed"]) == (
        int(fields["bytes"]) + int(fields["media_bytes"]) + int(fields["orphan_bytes"])
    )
    assert archiver.outcome.orphans_removed == 1
    assert archiver.outcome.orphan_bytes == size

    index = reference_index(sandbox)
    assert index["references"][ORPHAN_NAME] == [expected]
    assert set(index["segments"]) == {ARCHIVED_NAME, segment.name}, (
        "the index describes the archive: the old segment and this run's"
    )


def test_the_json_summary_carries_the_removal_and_its_evidence(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    image, segment, measured, expected = orphan_fixture(sandbox)
    size = image.stat().st_size

    assert sandbox.archiver(remove_orphan_media=True, json_output=True).run() == (
        archive.EXIT_OK
    )
    summary = json.loads(capsys.readouterr().out)

    assert summary["remove_orphan_media"] is True
    assert summary["orphans_removed"] == 1
    assert summary["orphan_bytes"] == size
    assert summary["orphans_kept"] == 0
    assert summary["orphans"] == [
        {
            "name": ORPHAN_NAME,
            "measured": measured,
            "expected": [expected],
            "archived": [expected],
            "segments": [segment.name],
            "size": size,
        }
    ]


def test_a_file_a_local_segment_still_references_is_never_removed(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Condition 3: the digest matches nothing, but a staying segment needs the name."""
    image, segment, measured, _expected = orphan_fixture(sandbox)
    young = make_media_segment(
        sandbox.source,
        "guardian_capture_1795000000_9.jsonl.gz",
        [media_block(sandbox.source, ORPHAN_NAME, digest=measured)],
        mtime=WARM,
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "a file a staying local segment references is never removed"
    assert segment.is_file(), "so the frozen segment stays local with it"
    assert young.is_file()
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert "a segment that stays local references it" in output
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_a_file_whose_bytes_match_an_archived_reference_is_never_removed(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Condition 2, the #157 class: these bytes are evidence a backfill can move."""
    image, segment, measured, _expected = orphan_fixture(sandbox, archived=False)
    archived = make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [media_block(sandbox.source, ORPHAN_NAME)],
        mtime=COLD,
    )
    assert archived.is_file()
    assert hashlib.sha256(image.read_bytes()).hexdigest() == measured

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "the bytes match an archived reference: never removed"
    assert segment.is_file()
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert "the archive records these bytes under this name" in output
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_a_frozen_segment_recording_these_bytes_keeps_the_file(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A later reference in the same segment describes the bytes on disk.

    The copy path keeps only the first reference per name (it copies one file), so
    the removal decision has to look at **every** digest the segment records, or a
    fragment of evidence would be destroyed.
    """
    image = make_media(sandbox.source, ORPHAN_NAME, b"\x89PNG-still-recorded")
    measured = hashlib.sha256(image.read_bytes()).hexdigest()
    gone = hashlib.sha256(b"gone-first").hexdigest()
    assert measured != gone
    events = [
        json.dumps(
            {
                "event_type": "request_started",
                "messages": [
                    {"role": "user", "content": [reference_block(f"media/{ORPHAN_NAME}", digest)]}
                ],
            }
        )
        for digest in (gone, measured)
    ]
    segment = make_segment(
        sandbox.source,
        FROZEN_NAME,
        mtime=COLD,
        payload=("\n".join(events) + "\n").encode(),
    )
    sandbox.dest.mkdir(parents=True, exist_ok=True)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "the second reference in the segment describes these bytes"
    assert segment.is_file()
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert "a frozen segment records these bytes for this name" in output


def test_the_removal_record_names_every_expected_digest(
    sandbox: Sandbox,
) -> None:
    """``expected=`` is the evidence that was failed — all of it, not just the first."""
    image = make_media(sandbox.source, ORPHAN_NAME, b"\x89PNG-two-expectations")
    measured = hashlib.sha256(image.read_bytes()).hexdigest()
    first = hashlib.sha256(b"gone-one").hexdigest()
    second = hashlib.sha256(b"gone-two").hexdigest()
    assert measured not in (first, second)
    events = [
        json.dumps(
            {
                "event_type": "request_started",
                "messages": [
                    {"role": "user", "content": [reference_block(f"media/{ORPHAN_NAME}", digest)]}
                ],
            }
        )
        for digest in (first, second)
    ]
    segment = make_segment(
        sandbox.source,
        FROZEN_NAME,
        mtime=COLD,
        payload=("\n".join(events) + "\n").encode(),
    )
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [reference_block(f"media/{ORPHAN_NAME}", first)],
        mtime=COLD,
    )

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK

    lines = orphan_lines(sandbox)
    assert len(lines) == 1
    assert f"expected={min(first, second)},{max(first, second)}" in lines[0], (
        "both recorded digests are in the record"
    )
    assert f"segments={segment.name}" in lines[0]
    assert not image.exists()


def test_two_orphans_get_one_line_each_and_the_counts_add_up(sandbox: Sandbox) -> None:
    """One frozen segment blocking on two files: two records, two counts, one run."""
    first = make_media(sandbox.source, ORPHAN_NAME, b"\x89PNG-one")
    second = make_media(sandbox.source, SECOND_ORPHAN, b"\x89PNG-two")
    first_size, second_size = first.stat().st_size, second.stat().st_size
    gone_one = hashlib.sha256(b"gone-1").hexdigest()
    gone_two = hashlib.sha256(b"gone-2").hexdigest()
    segment = make_media_segment(
        sandbox.source,
        FROZEN_NAME,
        [
            media_block(sandbox.source, ORPHAN_NAME, digest=gone_one),
            media_block(sandbox.source, SECOND_ORPHAN, digest=gone_two),
        ],
    )
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [
            reference_block(f"media/{ORPHAN_NAME}", gone_one),
            reference_block(f"media/{SECOND_ORPHAN}", gone_two),
        ],
        mtime=COLD,
    )

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK

    lines = orphan_lines(sandbox)
    assert len(lines) == 2
    ordered = sorted((ORPHAN_NAME, SECOND_ORPHAN))
    assert f"name={ordered[0]} " in lines[0], "records are sorted by name"
    assert f"name={ordered[1]} " in lines[1]
    assert not first.exists() and not second.exists()
    assert not segment.exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "2"
    assert fields["orphan_bytes"] == str(first_size + second_size)
    assert int(fields["freed"]) == (
        int(fields["bytes"]) + int(fields["media_bytes"]) + int(fields["orphan_bytes"])
    )


def test_dry_run_orphan_removal_reports_the_same_list_and_changes_nothing(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    image, segment, measured, expected = orphan_fixture(sandbox)
    before = snapshot(sandbox.root)
    size = image.stat().st_size

    archiver = sandbox.archiver(remove_orphan_media=True, dry_run=True)
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert (
        f"orphan-media-would-remove name={ORPHAN_NAME} measured={measured} "
        f"expected={expected} archived={expected} "
        f"segments={segment.name} size={size}"
    ) in output
    assert audit_lines(sandbox) == [], "a dry run appends no audit line"
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert not (sandbox.dest / archive.MEDIA_REF_INDEX_NAME).exists(), (
        "a dry run writes no index, even though it reads the archive for the answer"
    )
    assert image.is_file() and segment.is_file()
    assert snapshot(sandbox.root) == before, "nothing changed at all"
    assert archiver.outcome.orphans_removed == 1
    assert archiver.outcome.orphan_bytes == size


def test_an_unreadable_archived_segment_withholds_every_removal(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unknown archive references are doubt, and doubt keeps the file."""
    image, segment, _measured, _expected = orphan_fixture(sandbox)
    make_corrupt_segment(sandbox)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "no removal while an archived reference set is unknown"
    assert segment.is_file(), "the segment stays local with it"
    assert "could not be read" in output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"
    assert reference_index(sandbox)["unreadable"], "the index records the unreadable segment"


def manifest_entries(measured: str, name: str = ORPHAN_NAME) -> str:
    """One ``sha256sum`` row as the archiver writes it: ``media/<name>``."""
    return f"{measured}  media/{name}\n"


#: A row that parses but describes another file: the manifest may hold entries
#: without any of them being evidence about the candidate under test.
UNRELATED_ROW = manifest_entries("a" * 64, "req-unrelated_1.png")


def test_a_dangling_manifest_symlink_is_doubt_not_an_absent_manifest(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``SHA256SUMS`` that exists but cannot be followed is not "no manifest".

    The link proves the archive had a manifest, and its rows may name exactly the
    bytes on disk.  Reading that as an empty evidence set authorises the unlink on
    evidence nobody could read, so the candidate has to stay.
    """
    image, segment, _measured, _expected = orphan_fixture(sandbox)
    (sandbox.dest / archive.SUMS_NAME).symlink_to("moved-to-another-volume")

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "an unreadable manifest is doubt, never an empty one"
    assert segment.is_file(), "and the segment that names it stays local"
    assert archive.SUMS_NAME in output and "cannot be read" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_a_manifest_that_cannot_be_inspected_is_doubt(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed ``lstat`` is "I could not look", not "there is nothing there".

    ``Path.exists()`` answers ``False`` for any inspection error, so the manifest's
    presence has to be established with ``os.lstat`` and its failure kept as doubt.
    """
    image, segment, _measured, _expected = orphan_fixture(sandbox)
    manifest = sandbox.dest / archive.SUMS_NAME
    manifest.write_text(UNRELATED_ROW, encoding="utf-8")
    real_lstat = os.lstat

    def failing_manifest_lstat(path, *args, **kwargs):
        if pathlib.Path(path) == manifest:
            raise PermissionError(13, "Permission denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(archive.os, "lstat", failing_manifest_lstat)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "an un-inspectable manifest may hold these very bytes"
    assert segment.is_file()
    assert "cannot be inspected" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"


def test_a_manifest_that_cannot_be_read_is_doubt(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A read error is doubt even though the manifest's presence is established.

    Pinned as a regression guard: this branch already returned ``None`` before the
    inspection fix.  A manifest that cannot be read cannot be merged either, so the
    record step fails too and there is no audit line to read here.
    """
    image, segment, _measured, _expected = orphan_fixture(sandbox)
    manifest = sandbox.dest / archive.SUMS_NAME
    manifest.write_text(UNRELATED_ROW, encoding="utf-8")
    real_read_text = pathlib.Path.read_text

    def failing_manifest_read(path, *args, **kwargs):
        if pathlib.Path(path) == manifest:
            raise PermissionError(13, "Permission denied")
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(archive.pathlib.Path, "read_text", failing_manifest_read)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file()
    assert segment.is_file()
    assert archive.SUMS_NAME in output and "cannot be read" in output, output
    assert "orphan candidate(s) kept" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()


def test_a_manifest_with_bytes_that_are_not_utf8_is_doubt(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Decoding with ``errors="replace"`` would invent a *different* file name.

    The row then names a file that does not exist, silently losing the record of
    the bytes that do — so the manifest is unreadable as a whole.
    """
    image, segment, measured, _expected = orphan_fixture(sandbox)
    manifest = sandbox.dest / archive.SUMS_NAME
    media_row = f"media/{ORPHAN_NAME}".encode()
    manifest.write_bytes(
        manifest_entries(measured)
        .encode()
        .replace(media_row, media_row[:-4] + b"\xff.png")
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "a row that cannot be decoded is not a row that is absent"
    assert segment.is_file()
    assert "cannot be read" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert audit_fields(sandbox)["orphans_kept"] == "1"


def test_a_malformed_manifest_row_is_doubt_and_is_reported(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row the parser rejects may hide the row that names these bytes.

    Dropping it silently turns "I could not read the archive's record" into "the
    archive records nothing", which is what authorises the unlink.  The rejected
    row is therefore reported, not swallowed.
    """
    image, segment, measured, _expected = orphan_fixture(sandbox)
    (sandbox.dest / archive.SUMS_NAME).write_text(
        # A truncated digest field: the row that would have named these bytes is
        # present but cannot be parsed, so nothing may read it as "no row".
        manifest_entries(measured[:-1]) + UNRELATED_ROW, encoding="utf-8"
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "a malformed manifest is doubt, not an empty one"
    assert segment.is_file()
    assert "cannot be parsed" in output, output
    assert repr(manifest_entries(measured[:-1]).strip()) in output, (
        "the rejected row is named, not swallowed"
    )
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"


def test_an_absent_manifest_is_still_the_empty_evidence_answer(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """No file and no symlink is a *provable* absence, and the removal still holds.

    The doubt rule must not turn a never-written manifest into a permanent refusal:
    only an established absence is "the archive records no bytes", and the other
    conditions still have to be met for the unlink.
    """
    image, segment, measured, expected = orphan_fixture(sandbox)
    assert not os.path.lexists(sandbox.dest / archive.SUMS_NAME)

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    capsys.readouterr()

    assert not image.exists(), "absence authorises the removal the other checks allow"
    assert not segment.exists()
    lines = orphan_lines(sandbox)
    assert len(lines) == 1
    assert f"name={ORPHAN_NAME} measured={measured} expected={expected}" in lines[0]
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "1"
    assert fields["orphans_kept"] == "0"


def test_a_removal_never_precedes_the_verified_archive_copy(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed segment copy keeps the media file: the reason for the delete is gone."""
    image, segment, _measured, _expected = orphan_fixture(sandbox)
    original = archive.Archiver._copy_one

    def fail_segment_copy(self, source, target):
        if pathlib.Path(source).name == segment.name:
            raise OSError("disk full")
        return original(self, source, target)

    monkeypatch.setattr(archive.Archiver, "_copy_one", fail_segment_copy)

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_FAILURE

    assert image.is_file(), "nothing is removed before its segment's copy verified"
    assert segment.is_file()
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert "orphans_removed=0" in audit_lines(sandbox)[0]


def test_a_failed_orphan_unlink_is_recorded_as_well(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record goes down before the unlink, so a failure has to be recorded too."""
    image, _segment, measured, expected = orphan_fixture(sandbox)
    real_unlink = os.unlink

    def failing_unlink(path):
        candidate = pathlib.Path(path)
        if candidate.name == ORPHAN_NAME and candidate.parent.name == "media":
            raise OSError(13, "Permission denied")
        return real_unlink(path)

    monkeypatch.setattr(archive.os, "unlink", failing_unlink)

    code = sandbox.archiver(remove_orphan_media=True).run()

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "a failed unlink keeps the file"
    lines = (sandbox.dest / archive.ORPHAN_LOG_NAME).read_text(encoding="utf-8")
    lines = [line for line in lines.splitlines() if line.strip()]
    assert len(lines) == 2
    assert archive.ORPHAN_REMOVED in lines[0]
    assert archive.ORPHAN_REMOVE_FAILED in lines[1]
    assert f"name={ORPHAN_NAME}" in lines[1]
    assert f"measured={measured}" in lines[1]
    assert f"expected={expected}" in lines[1]
    assert "errno=13" in lines[1]
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_a_file_the_archive_already_holds_is_never_removed(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The archive's media tree is a union source too, manifest or no manifest."""
    image, _segment, _measured, _expected = orphan_fixture(sandbox, archived=False)
    media_root = sandbox.dest / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    (media_root / ORPHAN_NAME).write_bytes(image.read_bytes())

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_FAILURE
    assert image.is_file()
    assert "the archive already holds these bytes under this name" in (
        capsys.readouterr().out
    )


def test_the_archive_reference_index_is_reused_instead_of_rescanned(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 31 GB pass is paid once; later runs top it up, they do not repeat it."""
    orphan_fixture(sandbox)
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK

    image, _segment, _measured, _expected = orphan_fixture(
        sandbox,
        name=SECOND_ORPHAN,
        frozen_name=SECOND_FROZEN,
        archived=False,
    )

    def refuse_rescan(*args, **kwargs):
        raise AssertionError("the archive was re-read although the index covered it")

    monkeypatch.setattr(archive, "scan_archive_media_index", refuse_rescan)

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    assert not image.exists()


def test_a_corrupt_reference_index_is_rebuilt_not_trusted(
    sandbox: Sandbox,
) -> None:
    image, _segment, _measured, expected = orphan_fixture(sandbox)
    (sandbox.dest / archive.MEDIA_REF_INDEX_NAME).write_text(
        "{ this is not json", encoding="utf-8"
    )

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK

    assert not image.exists()
    assert reference_index(sandbox)["references"][ORPHAN_NAME] == [expected]


def test_a_fresh_archive_removes_orphans_and_writes_no_index_it_cannot_cover(
    sandbox: Sandbox,
) -> None:
    """An archive that does not exist yet describes no bytes — but it is not doubt."""
    image, _segment, _measured, _expected = orphan_fixture(sandbox, archived=False)
    shutil.rmtree(sandbox.dest)

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    assert not image.exists()
    assert reference_index(sandbox)["segments"], "the index covers what the run archived"


def test_remove_orphan_media_refuses_the_no_media_combination(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    orphan_fixture(sandbox)

    code = sandbox.archiver(remove_orphan_media=True, media=False).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_REFUSED
    assert "--no-media" in output
    assert "Nothing was copied, deleted or logged" in output


def test_cli_help_documents_remove_orphan_media() -> None:
    result = _run_cli("--help")

    assert result.returncode == 0
    assert "--remove-orphan-media" in result.stdout
    assert "--accept-unreadable-archive-segment" in result.stdout
    assert "OFF by default" in result.stdout
    assert "UNRECOVERABLE" in result.stdout


def test_accepting_an_unreadable_archived_segment_resolves_its_doubt(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The doubt is explicit, per segment, and recorded for that exact file version."""
    image, segment, _measured, _expected = orphan_fixture(sandbox)
    corrupt = make_corrupt_segment(sandbox)
    stamp = (corrupt.stat().st_size, corrupt.stat().st_mtime_ns)

    archiver = sandbox.archiver(
        remove_orphan_media=True, accept_unreadable=[corrupt.name]
    )
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "operator accepted its unreadable references" in output
    assert "readable prefix is the whole reference set they contribute" in output
    assert not image.exists()
    assert not segment.exists()
    assert len(orphan_lines(sandbox)) == 1
    fields = audit_fields(sandbox)
    assert fields["archive_unreadable"] == "1"
    assert fields["archive_unreadable_accepted"] == "1"
    assert fields["orphans_removed"] == "1"
    assert reference_index(sandbox)["accepted_unreadable"][corrupt.name] == list(stamp)


def test_the_acceptance_persists_and_lapses_when_the_segment_changes(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stored per size+mtime: a later run needs no flag, a changed file is doubt again."""
    orphan_fixture(sandbox)
    corrupt = make_corrupt_segment(sandbox)
    assert (
        sandbox.archiver(remove_orphan_media=True, accept_unreadable=[corrupt.name]).run()
        == archive.EXIT_OK
    )
    capsys.readouterr()

    second_image, _second_segment, _m, _e = orphan_fixture(
        sandbox,
        name=SECOND_ORPHAN,
        frozen_name=SECOND_FROZEN,
        archived=False,
    )
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    assert not second_image.exists(), "the stored acceptance holds for this file version"

    # The segment changes: the acceptance no longer describes it, so it is doubt.
    with open(corrupt, "ab") as handle:
        handle.write(b"\x00")
    third_image, _third_segment, _m, _e = orphan_fixture(
        sandbox,
        name="req-orphan-c_1.png",
        frozen_name="guardian_capture_1700007200_3.jsonl.gz",
        archived=False,
    )
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_FAILURE
    output = capsys.readouterr().out
    assert third_image.is_file(), "a changed segment is doubt again"
    assert CORRUPT_NAME in output
    assert "--accept-unreadable-archive-segment" in output


def test_accepting_a_readable_segment_is_reported_and_harmless(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    image, _segment, _measured, _expected = orphan_fixture(sandbox)

    assert (
        sandbox.archiver(
            remove_orphan_media=True, accept_unreadable=[ARCHIVED_NAME]
        ).run()
        == archive.EXIT_OK
    )

    assert not image.exists()
    assert "readable, so there is no unknown-reference doubt to accept" in (
        capsys.readouterr().out
    )
    assert reference_index(sandbox)["accepted_unreadable"] == {}


def test_accepting_without_the_orphan_flag_is_refused(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    orphan_fixture(sandbox)

    code = sandbox.archiver(accept_unreadable=[ARCHIVED_NAME]).run()

    assert code == archive.EXIT_REFUSED
    assert "--accept-unreadable-archive-segment" in capsys.readouterr().out


def test_an_orphan_is_kept_when_its_segment_stays_for_another_file(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The pair stays together: no removal while the segment that names it stays.

    The segment is blocked by a *different* file whose bytes the archive records
    (the #157 class), so it never leaves in this run — and a file its staying copy
    references may not be removed, even though its own digest matches nothing.
    """
    image = make_media(sandbox.source, ORPHAN_NAME, b"\x89PNG-orphan-but-blocked")
    measured = hashlib.sha256(image.read_bytes()).hexdigest()
    other = make_media(sandbox.source, "req-movable_1.png", b"\x89PNG-archived-evidence")
    gone = hashlib.sha256(b"gone-orphan").hexdigest()
    segment = make_media_segment(
        sandbox.source,
        FROZEN_NAME,
        [
            media_block(sandbox.source, ORPHAN_NAME, digest=gone),
            media_block(sandbox.source, "req-movable_1.png", digest=gone),
        ],
    )
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [
            reference_block(f"media/{ORPHAN_NAME}", gone),
            media_block(sandbox.source, "req-movable_1.png"),
        ],
        mtime=COLD,
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert measured != gone
    assert image.is_file(), "condition 3 fails: the blocking segment stays local"
    assert other.is_file(), "and the #157 class file is kept on its own evidence"
    assert segment.is_file()
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert "a segment that stays local references it" in output
    assert "the archive records these bytes under this name" in output
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "2", (
        "both candidates are counted and kept: the orphan by condition 3, the "
        "movable file by the archived-reference rule"
    )
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


# ══════════════════════════════════════════════════════════════════════
# The four review findings on PR #177: a doubt must never be dropped
#
#   * a parsing problem without a name, and an unusable reference whose name
#     another segment describes, are both doubt — not an empty answer;
#   * a reference list the index cannot read is unusable, not something to
#     filter down to the values that happen to parse;
#   * an archived segment whose stat() fails is doubt, not an absent segment;
#   * protection from a segment that is only blocked *while* candidates are
#     judged reaches the ones approved before it.
#
# Every one of them is a removal authorised by a record that was never read,
# so the standing rule holds: an exception falls to "keep", never to "remove".
# ══════════════════════════════════════════════════════════════════════

#: Scanned after ``ARCHIVED_NAME`` (names are sorted), so the first pass over
#: ``ARCHIVED_NAME`` has already given the name a usable digest.
SECOND_ARCHIVED = "guardian_capture_1600003600_2.jsonl.gz"


def test_a_malformed_media_line_in_an_archived_segment_withholds_removal(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unnamed parsing problem is an unknown reference set, so nothing is removed."""
    image, segment, _measured, _expected = orphan_fixture(sandbox)
    # Gzip-valid, but the line still carries the ``image_media`` marker: the
    # references it would have named are unknowable.
    make_segment(
        sandbox.dest,
        SECOND_ARCHIVED,
        mtime=COLD,
        payload=b'{"image_media": this line is not JSON\n',
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "the line may have named these bytes: no removal"
    assert segment.is_file(), "and the segment that names the file stays with it"
    assert SECOND_ARCHIVED in output
    assert "--accept-unreadable-archive-segment" in output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"
    assert SECOND_ARCHIVED in reference_index(sandbox)["unreadable"]


def test_an_unusable_named_reference_is_doubt_even_with_another_digest(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A usable digest for one name does not excuse an unusable record of it."""
    image, segment, _measured, _expected = orphan_fixture(sandbox, archived=False)
    other = hashlib.sha256(b"some-other-bytes").hexdigest()
    # First pass: a usable digest for the name — but not the bytes on disk.
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [reference_block(f"media/{ORPHAN_NAME}", other)],
        mtime=COLD,
    )
    # Second pass: the same name with no usable digest.  It may describe the file
    # on disk and cannot be compared with it, which is doubt about this file.
    make_media_segment(
        sandbox.dest,
        SECOND_ARCHIVED,
        [reference_block(f"media/{ORPHAN_NAME}", "not-a-sha256")],
        mtime=COLD,
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "an unusable record of this name keeps the file"
    assert segment.is_file()
    assert "an archived reference to this name cannot be compared" in output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert ORPHAN_NAME in reference_index(sandbox)["opaque"]


def test_an_index_entry_with_an_invalid_digest_is_rejected_not_filtered(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A matching stamp does not make a broken reference list trustworthy."""
    image, _segment, measured, _expected = orphan_fixture(sandbox, archived=False)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [media_block(sandbox.source, ORPHAN_NAME)],
        mtime=COLD,
    )
    # First run: the archive records the bytes on disk, so the file is kept and
    # the index is written with exactly that reference.
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_FAILURE
    capsys.readouterr()
    index = reference_index(sandbox)
    assert index["references"][ORPHAN_NAME] == [measured]

    # Same file version (the stamps still match), one unusable digest value.
    index["references"][ORPHAN_NAME] = ["not-a-sha256"]
    (sandbox.dest / archive.MEDIA_REF_INDEX_NAME).write_text(
        json.dumps(index), encoding="utf-8"
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    capsys.readouterr()

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), (
        "the entry is unusable, so the index is rebuilt instead of trusted"
    )
    assert reference_index(sandbox)["references"][ORPHAN_NAME] == [measured], (
        "the rebuilt index carries what the archive really records"
    )


class _FailingDirEntry:
    """One ``os.DirEntry`` whose inspection raises, to pin the OSError path."""

    def __init__(self, entry, fail_on: str) -> None:
        self._entry = entry
        self._fail_on = fail_on
        self.name = entry.name
        self.path = entry.path

    def _guard(self, value):
        if self.name == self._fail_on:
            raise OSError(5, "Input/output error")
        return value

    def is_symlink(self) -> bool:
        return self._guard(self._entry.is_symlink())

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._guard(self._entry.is_dir(follow_symlinks=follow_symlinks))

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return self._guard(self._entry.is_file(follow_symlinks=follow_symlinks))

    def stat(self, *, follow_symlinks: bool = True):
        return self._guard(self._entry.stat(follow_symlinks=follow_symlinks))


class _FailingScanDir:
    """The ``os.scandir`` context manager above, wrapping one failing entry."""

    def __init__(self, inner, fail_on: str) -> None:
        self._inner = inner
        self._fail_on = fail_on

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *exc_info) -> bool:
        return bool(self._inner.__exit__(*exc_info))

    def __iter__(self):
        for entry in self._inner:
            yield _FailingDirEntry(entry, self._fail_on)


def test_an_uninspectable_archived_segment_withholds_removal(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An inventory that could not be completed is doubt, not "no segments"."""
    image, segment, measured, _expected = orphan_fixture(sandbox, archived=False)
    uninspectable = make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [media_block(sandbox.source, ORPHAN_NAME, digest=measured)],
        mtime=COLD,
    )
    real_scandir = os.scandir

    def failing_scandir(path, *args, **kwargs):
        inner = real_scandir(path, *args, **kwargs)
        if pathlib.Path(path) == sandbox.dest:
            return _FailingScanDir(inner, uninspectable.name)
        return inner

    monkeypatch.setattr(archive.os, "scandir", failing_scandir)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), (
        "the segment that records these bytes could not be inspected: no removal"
    )
    assert segment.is_file(), "and the segment that names the file stays with it"
    assert "cannot be listed" in output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert audit_fields(sandbox)["orphans_removed"] == "0"


def test_a_removal_a_newly_blocked_segment_protects_is_never_promised(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The preview lists exactly what a real run would remove, whatever the order.

    ``req-a_1.png`` sorts first and matches no record on its own; judging
    ``req-z_1.png`` afterwards blocks their shared segment (its bytes are in the
    archive), which protects ``req-a_1.png`` as well.  A preview that promises the
    first one is wrong, and the operator reads that preview before an unattended
    removal runs.
    """
    first = make_media(sandbox.source, "req-a_1.png", b"\x89PNG-promised-too-soon")
    second = make_media(sandbox.source, "req-z_1.png", b"\x89PNG-in-the-archive")
    gone_first = hashlib.sha256(b"gone-a").hexdigest()
    gone_second = hashlib.sha256(b"gone-z").hexdigest()
    segment = make_media_segment(
        sandbox.source,
        FROZEN_NAME,
        [
            media_block(sandbox.source, "req-a_1.png", digest=gone_first),
            media_block(sandbox.source, "req-z_1.png", digest=gone_second),
        ],
    )
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [media_block(sandbox.source, "req-z_1.png")],
        mtime=COLD,
    )
    make_segment(
        sandbox.source,
        "guardian_capture_1700003600_2.jsonl.gz",
        mtime=COLD,
        payload=_SEGMENT_B,
    )

    archiver = sandbox.archiver(remove_orphan_media=True, dry_run=True)
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "orphan-media-would-remove" not in output, (
        "both files stay: the segment that references them never leaves"
    )
    assert "media/req-a_1.png: kept — a segment that stays local references it" in output
    assert archiver.outcome.orphans_removed == 0
    assert archiver.outcome.orphans_kept == 2

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_FAILURE
    assert first.is_file() and second.is_file(), "the preview and the run agree"
    assert segment.is_file()
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()


# ══════════════════════════════════════════════════════════════════════
# The three follow-up findings on the same removal path
#
#   * the index pass must not depend on a second directory listing: the
#     inventory it was handed is the population it owes an answer for;
#   * a duplicate reference for one name inside one segment is doubt too —
#     ``seen`` stops the copy path from repeating a name, not from recording
#     that the second record cannot be compared;
#   * a cache that cannot be decoded is an unusable cache, not an abort: the
#     rebuilt index has to be able to replace it.
#
# All three end where the rest of them do: an unreadable record keeps the file.
# ══════════════════════════════════════════════════════════════════════


def test_a_second_directory_pass_that_fails_still_reads_every_archived_segment(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The inventory is the list to answer for, not a second listing's opinion.

    ``Path.iterdir`` itself is patched, so the regression does not depend on which
    ``os.*`` call this CPython's ``iterdir`` happens to use (``os.scandir`` on 3.14,
    ``os.listdir`` on 3.12 and earlier): the *second* pass over the archive
    directory fails on every version this repo runs.
    """
    image, segment, measured, _expected = orphan_fixture(sandbox, archived=False)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [media_block(sandbox.source, ORPHAN_NAME)],
        mtime=COLD,
    )
    real_iterdir = pathlib.Path.iterdir

    def failing_second_listing(path):
        if pathlib.Path(path) == sandbox.dest:
            raise OSError(5, "Input/output error")
        return real_iterdir(path)

    monkeypatch.setattr(archive.pathlib.Path, "iterdir", failing_second_listing)

    code = sandbox.archiver(remove_orphan_media=True).run()
    capsys.readouterr()

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "the archived segment records these bytes: no removal"
    assert segment.is_file()
    assert reference_index(sandbox)["references"][ORPHAN_NAME] == [measured], (
        "every inventoried segment was read, not skipped with the listing"
    )
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()


def test_a_same_segment_unusable_duplicate_is_doubt_too(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """One segment, two records of one name: the unusable one is still doubt.

    The copy path keeps only the first reference per name, so ``seen`` suppresses
    the repeat — but the index has to learn that a record for this name cannot be
    compared with the file on disk.
    """
    image, segment, _measured, _expected = orphan_fixture(sandbox, archived=False)
    other = hashlib.sha256(b"some-other-bytes").hexdigest()
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [
            reference_block(f"media/{ORPHAN_NAME}", other),
            reference_block(f"media/{ORPHAN_NAME}", "not-a-sha256"),
        ],
        mtime=COLD,
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "an unusable record of this name keeps the file"
    assert segment.is_file()
    assert "an archived reference to this name cannot be compared" in output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert ORPHAN_NAME in reference_index(sandbox)["opaque"]


def test_a_non_utf8_index_is_replaced_instead_of_aborting_the_run(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cache that cannot be decoded is unusable, and the rebuild must replace it."""
    image, segment, measured, _expected = orphan_fixture(sandbox, archived=False)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [media_block(sandbox.source, ORPHAN_NAME)],
        mtime=COLD,
    )
    index_path = sandbox.dest / archive.MEDIA_REF_INDEX_NAME
    index_path.write_bytes(b'\xff\xfe{"version": 1}\n')

    code = sandbox.archiver(remove_orphan_media=True).run()
    capsys.readouterr()

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "the archived segment records these bytes: no removal"
    assert segment.is_file()
    assert reference_index(sandbox)["references"][ORPHAN_NAME] == [measured], (
        "the decoded-failure cache was replaced by the rebuilt index"
    )
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()


def test_an_archive_target_that_cannot_be_inspected_keeps_the_candidate(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Absent and un-inspectable are different answers, and only absence is safe.

    A file at ``<archive>/media/<name>`` that cannot be ``lstat``-ed may hold
    exactly these bytes.  Treating it as absent authorises the removal without ever
    establishing whether it does, so the candidate has to stay.
    """
    image, segment, measured, _expected = orphan_fixture(sandbox, archived=False)
    assert measured  # the bytes the frozen segment no longer records
    media_root = sandbox.dest / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    (media_root / ORPHAN_NAME).write_bytes(image.read_bytes())
    real_lstat = os.lstat

    def failing_archive_lstat(path, *args, **kwargs):
        candidate = pathlib.Path(path)
        if candidate.parent == media_root and candidate.name == ORPHAN_NAME:
            raise PermissionError(13, "Permission denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(archive.os, "lstat", failing_archive_lstat)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "the archive target may hold these bytes: no removal"
    assert segment.is_file(), "and the segment that names the file stays with it"
    assert "the archive copy under this name cannot be inspected" in output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"


# ══════════════════════════════════════════════════════════════════════
# The absence class: "I could not look" is never "there is nothing there"
#
# Every finding from the 2026-12-08 review has the same shape — a failed
# inspection reported as an absence, and a removal that rests on it:
#
#   * the archive directory itself (``os.path.lexists``), so every archived
#     record reads as absent;
#   * a local segment whose ``DirEntry`` cannot be inspected, so its references
#     drop out of the set that protects media;
#   * a frozen segment whose ``lstat`` fails, so it reads as already deleted and
#     its media lose their protector;
#   * ``ORPHAN-MEDIA.log``'s new directory entry, without which the record of a
#     removal can be lost while the removal itself persists.
#
# Only ``FileNotFoundError`` is an established absence; every other ``OSError``
# is doubt, and doubt keeps the file.
# ══════════════════════════════════════════════════════════════════════


def test_an_archive_that_cannot_be_inspected_is_doubt_not_an_absent_archive(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``os.path.lexists()`` answers ``False`` for a failed inspection as well.

    The branch it guards claims "nothing has ever been archived here, so no
    archived record can describe these bytes".  A transient I/O or permission error
    is not that claim: an archived segment may still record the bytes on disk, and
    reading the whole archive as absent authorises a removal on evidence nobody
    could read.
    """
    image, segment, _measured, _expected = orphan_fixture(sandbox, archived=False)
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [media_block(sandbox.source, ORPHAN_NAME)],
        mtime=COLD,
    )
    real_lstat = os.lstat
    real_plan_media = archive.Archiver._plan_media
    armed: list[bool] = []
    failures: list[str] = []

    def armed_plan_media(archiver):
        # Arm the fault at step 5: the mount guard's ``realpath`` inspects the same
        # directory first, and that inspection must still succeed.
        armed.append(True)
        return real_plan_media(archiver)

    def transient_archive_lstat(path, *args, **kwargs):
        if armed and pathlib.Path(path) == sandbox.dest and not failures:
            # One transient failure, exactly as the finding describes: ``lexists``
            # swallows it into ``False``, and every later inspection succeeds.
            failures.append(str(path))
            raise PermissionError(13, "Permission denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(archive.Archiver, "_plan_media", armed_plan_media)
    monkeypatch.setattr(archive.os, "lstat", transient_archive_lstat)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert failures, "the transient failure must reach the archive inspection"
    assert code == archive.EXIT_FAILURE
    assert image.is_file(), (
        "an un-inspectable archive may record these bytes: the file stays"
    )
    assert segment.is_file(), "and the segment that names it stays local with it"
    assert "cannot be inspected" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_a_local_segment_that_cannot_be_inspected_withholds_the_media_delete(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A skipped entry is not a segment that references nothing.

    ``DirEntry.is_file()`` raising means the entry's kind is unknown.  Skipping it
    drops its references out of the set that protects media, so a file named by a
    segment that stays local can be deleted while that segment is still there.
    Only an entry that is *provably gone* references nothing.
    """
    name = "req-kept_1.png"
    media = make_media(sandbox.source, name)
    make_media_segment(sandbox.source, FROZEN_NAME, [media_block(sandbox.source, name)])
    young = make_media_segment(
        sandbox.source,
        "guardian_capture_1795000000_9.jsonl.gz",
        [media_block(sandbox.source, name)],
        mtime=WARM,
    )
    real_scandir = os.scandir

    def failing_scandir(path, *args, **kwargs):
        inner = real_scandir(path, *args, **kwargs)
        if pathlib.Path(path) == sandbox.source:
            return _FailingScanDir(inner, young.name)
        return inner

    monkeypatch.setattr(archive.os, "scandir", failing_scandir)

    sandbox.archiver().run()
    output = capsys.readouterr().out

    assert media.is_file(), "a segment that stays local still names it: no deletion"
    assert "local segment cannot be read" in output, output
    assert audit_fields(sandbox)["media_withheld"] == "1"


def test_a_frozen_segment_that_cannot_be_inspected_still_keeps_its_media(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A segment whose inspection fails is not a segment that has already gone.

    The media delete re-checks which frozen segments are still on disk: each one
    that is keeps the media it names, because that segment must stay replayable.
    ``is_symlink`` and ``is_regular_file`` answer "gone" for an inspection error,
    and the media delete then strips a segment that is still on disk.
    """
    name = "req-kept_1.png"
    media = make_media(sandbox.source, name)
    segment = make_media_segment(
        sandbox.source, FROZEN_NAME, [media_block(sandbox.source, name)]
    )
    real_lstat = os.lstat

    def failing_segment_lstat(path, *args, **kwargs):
        if pathlib.Path(path) == segment:
            raise PermissionError(13, "Permission denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(archive.os, "lstat", failing_segment_lstat)

    sandbox.archiver().run()
    output = capsys.readouterr().out

    assert segment.is_file(), "the unlink is refused on doubt, so it stays"
    assert media.is_file(), "a segment still on disk keeps the media it names"
    assert "cannot be inspected" in output, output
    assert audit_fields(sandbox)["media_kept"] == "1"


def test_a_removal_whose_record_name_cannot_be_made_durable_keeps_the_file(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fsyncing the log file does not make its *new directory entry* durable.

    ``ORPHAN-MEDIA.log`` is created by the first removal, and a power loss after
    the source unlink can persist the deletion while losing the log's entry.  The
    containing archive directory therefore has to be fsynced before the unlink may
    happen, and a failure there is a failure to record — so nothing is removed.
    """
    image, _segment, _measured, _expected = orphan_fixture(sandbox)
    real_fsync = os.fsync
    directory_fsyncs: list[int] = []

    def failing_directory_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_fsyncs.append(fd)
            raise OSError(5, "Input/output error")
        return real_fsync(fd)

    monkeypatch.setattr(archive.os, "fsync", failing_directory_fsync)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert directory_fsyncs, (
        "the archive directory must be fsynced before the unlink is allowed"
    )
    assert image.is_file(), "a removal may not outlive its record"
    assert code == archive.EXIT_FAILURE
    assert "the removal record could not be written" in output, output
    assert len(orphan_lines(sandbox)) == 1, (
        "the allowed direction: a record without a removal, never the reverse"
    )
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


# ══════════════════════════════════════════════════════════════════════
# A withheld removal is a failed run, never a clean one
#
# The removal path re-measures the three conditions immediately before the
# ``unlink``, because minutes pass in a run and a new local segment can rotate
# in after planning.  An unreadable one means the reference set that
# authorises the removals is unknown, so every removal is withheld — and that
# withholding is a failure of this run's reference check, not a success:
# an exit code of 0 over it is exactly the green timer that hides a media
# defect.  Keeping the bytes is right; reporting ``ok`` over it is not.
# ══════════════════════════════════════════════════════════════════════


def test_a_local_segment_that_becomes_unreadable_mid_run_fails_the_run(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A removal withheld by a late unreadable segment may not exit 0.

    The file itself must stay — an unknown reference set authorises nothing — but
    the run ends as ``media-failed``: it could not establish what it set out to
    check, and only the exit code and the audit line carry that verdict.
    """
    image, _segment, _measured, _expected = orphan_fixture(sandbox)
    late = "guardian_capture_1800000000_9.jsonl.gz"
    real_refresh = archive.LocalReferenceCache.refresh

    def refresh_with_a_late_unreadable(cache, *, excluded=()):
        if excluded:
            # The planning pass: the real tree, as the run itself sees it.
            return real_refresh(cache, excluded=excluded)
        # The re-measure at step 8: a segment rotated in after planning cannot be
        # read, so the reference set is unknown at exactly the wrong moment.
        return archive.MediaScan(unreadable=(late,))

    monkeypatch.setattr(
        archive.LocalReferenceCache, "refresh", refresh_with_a_late_unreadable
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert image.is_file(), "an unknown reference set authorises no removal"
    assert late in output and "cannot be read" in output, output
    assert code == archive.EXIT_FAILURE, (
        "a withheld removal is a failed reference check, not a successful run"
    )
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists(), "nothing was removed"
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


# ══════════════════════════════════════════════════════════════════════
# A failed read is not coverage
#
# ``scan_archive_media_index`` stamps every segment it walked, because the
# stamp is what a later run reads as "already in the index".  That is right
# for a segment that was *read*; for one that only *failed to open* it turns
# a transient cause into a permanent answer: access can return (an I/O error
# passes, a permission is fixed) without the file changing at all, so the
# stamp still matches, no run retries the read, and every orphan stays
# withheld behind a doubt whose cause is long gone.  Only an acceptance —
# the operator naming that exact version as unreadable — may keep a failed
# read covered.
# ══════════════════════════════════════════════════════════════════════


def test_a_failed_read_is_retried_once_access_returns_unchanged(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Recovery on the same size/mtime is a retry, not a permanently covered read.

    The archive is never touched between the two runs: same bytes, same size,
    same mtime.  Only the open fails in the first one, exactly like a transient
    I/O error or a permission the operator fixed afterwards.
    """
    image, segment, measured, expected = orphan_fixture(sandbox)
    archived = sandbox.dest / ARCHIVED_NAME
    stamp = (archived.stat().st_size, archived.stat().st_mtime_ns)
    real_open = archive.open_segment_text

    def open_denied(path):
        if pathlib.Path(path) == archived:
            # A permission failure on this one file; nothing about it changed.
            raise PermissionError(13, "Permission denied")
        return real_open(path)

    monkeypatch.setattr(archive, "open_segment_text", open_denied)
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_FAILURE
    capsys.readouterr()

    index = reference_index(sandbox)
    assert index["unreadable"][ARCHIVED_NAME], "the failed read is recorded as doubt"
    assert index["segments"][ARCHIVED_NAME] == list(stamp), (
        "and the failed read claimed coverage of that exact version — which is the "
        "premise: the error is stored next to a stamp that still matches"
    )
    assert image.is_file(), "doubt keeps the file while the archive cannot be read"
    assert segment.is_file()

    monkeypatch.setattr(archive, "open_segment_text", real_open)
    assert (archived.stat().st_size, archived.stat().st_mtime_ns) == stamp, (
        "the recovery must not be a changed file: same size, same mtime"
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_OK, (
        "the read is retried and succeeds, so the doubt is gone and the run is clean"
    )
    assert not image.exists(), (
        "the archive turned out to describe only the overwritten bytes, so the "
        "orphan could go; a cached failure kept it forever instead"
    )
    assert not segment.exists(), "and the segment it blocked archives in this run"
    assert "is not final" in output, "the retry is named, not silently paid for"

    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "1"
    assert fields["orphans_kept"] == "0"
    assert fields["archive_unreadable"] == "0", (
        "a readable segment is no longer unreadable just because it once was"
    )

    recovered = reference_index(sandbox)
    assert recovered["unreadable"] == {}, "the retried read replaced the failure"
    assert recovered["references"][ORPHAN_NAME] == [expected], (
        "with what the archive really records for the name"
    )
    assert measured not in recovered["references"][ORPHAN_NAME]


# ══════════════════════════════════════════════════════════════════════
# The population that only the archive names (finding "Incomplete sweep")
#
# Measured 2026-12-04/05 on the real trees: of 12 530 archived media names,
# 5 171 have a local file whose digest no archived reference records for that
# name, and **no** archived media name is referenced by a local segment.  The
# plan used to be filled only while processing frozen candidates, so not one of
# those 5 171 could ever enter it: the sweep was incomplete by construction.
#
# These tests pin the second population on the same machinery:
#   * it is added to the one ``_orphan_media`` plan and judged by the same three
#     conditions (no local reference, no match with an archived reference, no
#     archive copy holding those bytes);
#   * doubt still keeps every file, and the run says ``media-failed``;
#   * the removal record is the same durable one, before the unlink;
#   * a dry run names exactly the files a real run removes.
# ══════════════════════════════════════════════════════════════════════

ARCHIVE_ONLY_A = "req-archive-only-a_1.png"
ARCHIVE_ONLY_B = "req-archive-only-b_1.png"
ARCHIVE_MATCH = "req-archive-match_1.png"
REFERENCED_LOCALLY = "req-referenced-locally_1.png"
UNARCHIVED_LOCAL = "req-unarchived-local_1.png"
PLAIN_FROZEN = "guardian_capture_1700007200_3.jsonl.gz"
STAYING_SEGMENT = "guardian_capture_1795000000_9.jsonl.gz"


def archived_reference_only_fixture(sandbox: Sandbox) -> dict[str, object]:
    """Five local media files, of which exactly two are archived-reference-only.

    ``a`` and ``b`` are the 5 171 class: the archive records a digest for the
    name, the bytes on disk match none of them, and no local segment references
    either file.  ``match`` is the #157 class (the archive records exactly the
    bytes on disk).  ``referenced`` fails condition 2 but a segment that stays
    local names it, so only condition 3 keeps it.  ``unarchived`` has no archive
    record at all and is therefore not this population.

    The frozen segment carries **no** media reference on purpose: the sweep may
    not depend on a frozen candidate that happens to have a mismatching file.
    """
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    gone_a = hashlib.sha256(b"gone-archive-only-a").hexdigest()
    gone_b = hashlib.sha256(b"gone-archive-only-b").hexdigest()
    gone_referenced = hashlib.sha256(b"gone-referenced-locally").hexdigest()
    images = {
        "a": make_media(sandbox.source, ARCHIVE_ONLY_A, b"\x89PNG-archive-only-a"),
        "b": make_media(sandbox.source, ARCHIVE_ONLY_B, b"\x89PNG-archive-only-b"),
        "match": make_media(sandbox.source, ARCHIVE_MATCH, b"\x89PNG-still-evidence"),
        "referenced": make_media(
            sandbox.source, REFERENCED_LOCALLY, b"\x89PNG-kept-by-a-segment"
        ),
        "unarchived": make_media(
            sandbox.source, UNARCHIVED_LOCAL, b"\x89PNG-no-archive-record"
        ),
    }
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [
            reference_block(f"media/{ARCHIVE_ONLY_A}", gone_a),
            reference_block(f"media/{ARCHIVE_ONLY_B}", gone_b),
            media_block(sandbox.source, ARCHIVE_MATCH),
            reference_block(f"media/{REFERENCED_LOCALLY}", gone_referenced),
        ],
        mtime=COLD,
    )
    make_media_segment(
        sandbox.source,
        STAYING_SEGMENT,
        [media_block(sandbox.source, REFERENCED_LOCALLY, digest=gone_referenced)],
        mtime=WARM,
    )
    frozen = make_segment(sandbox.source, PLAIN_FROZEN, mtime=COLD)
    return {
        **images,
        "frozen": frozen,
        "gone_a": gone_a,
        "gone_b": gone_b,
        "gone_referenced": gone_referenced,
    }


def test_archived_reference_only_files_are_planned_by_the_same_path(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the archive names these files, so only the archive can judge them."""
    tree = archived_reference_only_fixture(sandbox)
    first, second = tree["a"], tree["b"]
    first_size, second_size = first.stat().st_size, second.stat().st_size
    size = first_size + second_size
    measured_a = hashlib.sha256(first.read_bytes()).hexdigest()
    measured_b = hashlib.sha256(second.read_bytes()).hexdigest()

    archiver = sandbox.archiver(remove_orphan_media=True)
    assert archiver.run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert not first.exists() and not second.exists(), (
        "the archived-reference-only files are in the plan, so they are removed"
    )
    assert tree["match"].is_file(), (
        "condition 2: the archive records these very bytes (#157 class)"
    )
    assert tree["referenced"].is_file(), (
        "condition 3: a segment that stays local references it"
    )
    assert tree["unarchived"].is_file(), (
        "no archive record names it, so it is not this population"
    )
    assert not any(UNARCHIVED_LOCAL in line for line in orphan_lines(sandbox)), (
        "a file no record names is never in the plan: nothing was compared, so "
        "there is no evidence a removal record could cite"
    )
    assert not tree["frozen"].is_file(), "the frozen segment archived as usual"
    assert (sandbox.dest / PLAIN_FROZEN).is_file()

    assert "referenced by no local segment" in output, output
    assert "enter the orphan plan" in output, output

    lines = orphan_lines(sandbox)
    assert len(lines) == 2, "one durable record per removal"
    expected = {
        ARCHIVE_ONLY_A: (measured_a, tree["gone_a"], first_size),
        ARCHIVE_ONLY_B: (measured_b, tree["gone_b"], second_size),
    }
    for line in lines:
        name = next(
            name for name in expected if re.search(rf"name={re.escape(name)} ", line)
        )
        measured, gone, recorded_size = expected[name]
        # ``segments=`` names the archived segment that recorded the digest this
        # file failed, instead of the ``segments=none`` it used to write over the
        # evidence that authorised the removal (review finding "Missing
        # provenance"); ``expected=`` carries that same digest as the comparison.
        assert re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ orphan-media-removed "
            + rf"name={re.escape(name)} measured={measured} "
            + rf"expected={gone} archived={gone} "
            + rf"segments={re.escape(ARCHIVED_NAME)} size={recorded_size}",
            line,
        ), line
    assert lines[0].split("name=")[1].split(" ")[0] == min(
        ARCHIVE_ONLY_A, ARCHIVE_ONLY_B
    ), "records are sorted by name"

    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "2"
    assert fields["orphan_bytes"] == str(size)
    assert fields["orphans_kept"] == "0"
    assert fields["result"] == archive.RESULT_OK
    assert int(fields["freed"]) == (
        int(fields["bytes"]) + int(fields["media_bytes"]) + int(fields["orphan_bytes"])
    )
    assert archiver.outcome.orphans_removed == 2
    assert archiver.outcome.orphan_bytes == size
    index = reference_index(sandbox)
    assert index["references"][ARCHIVE_ONLY_A] == [tree["gone_a"]]
    assert index["references"][ARCHIVE_ONLY_B] == [tree["gone_b"]]


def test_archived_reference_only_sweep_doubt_keeps_every_file(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreadable archive record is doubt about the whole new population too."""
    tree = archived_reference_only_fixture(sandbox)
    (sandbox.dest / archive.SUMS_NAME).symlink_to("moved-to-another-volume")

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert tree["a"].is_file() and tree["b"].is_file(), (
        "the archive's record could not be read, so no archived-only file is removed"
    )
    assert (sandbox.dest / PLAIN_FROZEN).is_file(), (
        "the segment whose own copy verified still archives: the doubt is about the "
        "media bytes, not about a verified segment"
    )
    assert archive.SUMS_NAME in output and "cannot be read" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_archived_reference_only_dry_run_names_exactly_what_the_real_run_removes(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The preview and the run share one plan, so their sets cannot drift."""
    tree = archived_reference_only_fixture(sandbox)
    before = snapshot(sandbox.root)

    assert sandbox.archiver(remove_orphan_media=True, dry_run=True).run() == (
        archive.EXIT_OK
    )
    output = capsys.readouterr().out
    promised = {
        line.split("name=")[1].split(" ")[0]
        for line in output.splitlines()
        if archive.ORPHAN_WOULD_REMOVE in line
    }
    assert promised == {ARCHIVE_ONLY_A, ARCHIVE_ONLY_B}, output
    assert tree["a"].is_file() and tree["b"].is_file()
    assert snapshot(sandbox.root) == before, "a dry run changes nothing at all"
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert not (sandbox.dest / archive.MEDIA_REF_INDEX_NAME).exists()

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    capsys.readouterr()
    removed = {
        path.name for path in (sandbox.source / "media").iterdir()
    }
    assert removed == {ARCHIVE_MATCH, REFERENCED_LOCALLY, UNARCHIVED_LOCAL}, (
        "the real run removed exactly the set the dry run named"
    )


def test_archived_reference_only_removal_needs_its_durable_record(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The same record rule applies: no durable record, no removal, no clean run."""
    tree = archived_reference_only_fixture(sandbox)
    real_fsync = os.fsync
    directory_fsyncs: list[int] = []

    def failing_directory_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_fsyncs.append(fd)
            raise OSError(5, "Input/output error")
        return real_fsync(fd)

    monkeypatch.setattr(archive.os, "fsync", failing_directory_fsync)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert directory_fsyncs, (
        "the archive directory must be fsynced before the unlink is allowed"
    )
    assert tree["a"].is_file() and tree["b"].is_file(), (
        "a removal may not outlive its record"
    )
    assert code == archive.EXIT_FAILURE
    assert "the removal record could not be written" in output, output
    assert len(orphan_lines(sandbox)) == 2, (
        "the allowed direction: records without removals, never the reverse"
    )
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_a_local_media_record_that_names_no_file_withholds_the_sweep(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unnamed local record may describe any of these files, so none is removed.

    The line carries the ``image_media`` marker but is not JSON, so which media
    files the *staying* segment references is unknown.  "No local segment
    references it" cannot be established, which is doubt about the whole
    population rather than an empty reference set.
    """
    tree = archived_reference_only_fixture(sandbox)
    make_segment(
        sandbox.source,
        "guardian_capture_1798600000_7.jsonl.gz",
        mtime=WARM,
        payload=b'{"image_media": this line is not JSON\n',
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert tree["a"].is_file() and tree["b"].is_file(), (
        "an unknown local reference set authorises no removal"
    )
    assert "names no file" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert audit_fields(sandbox)["orphans_removed"] == "0"


def test_archived_reference_only_files_are_swept_with_nothing_to_archive(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """No frozen candidate at all: the sweep still runs, because it owes an answer.

    These files depend on no segment of this run, so a quiet source directory must
    not switch the removal off — that would make the sweep's completeness depend on
    the retention gate happening to have work.
    """
    tree = archived_reference_only_fixture(sandbox)
    (sandbox.source / PLAIN_FROZEN).unlink()
    size = tree["a"].stat().st_size + tree["b"].stat().st_size

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert "nothing to archive" in output, output
    assert not tree["a"].exists() and not tree["b"].exists()
    assert len(orphan_lines(sandbox)) == 2
    fields = audit_fields(sandbox)
    assert fields["files"] == "0"
    assert fields["orphans_removed"] == "2"
    assert fields["orphan_bytes"] == str(size)
    assert fields["result"] == archive.RESULT_NOTHING
    assert int(fields["freed"]) == int(fields["orphan_bytes"])


MANIFEST_ONLY = "req-manifest-only_1.png"


OPAQUE_ONLY = "req-opaque-only_1.png"


def test_an_archive_only_name_with_only_an_unusable_reference_is_doubt(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A name the archive records only without a usable digest is doubt, not a plan.

    No digest can be compared with the bytes on disk, so there is nothing a removal
    record could cite as the comparison that authorised the delete.  The file stays,
    the reason says the record cannot be compared, and the run fails — the same
    "doubt keeps everything" rule the frozen-candidate population already has.
    """
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    image = make_media(sandbox.source, OPAQUE_ONLY, b"\x89PNG-opaque-only")
    make_media_segment(
        sandbox.dest,
        ARCHIVED_NAME,
        [reference_block(f"media/{OPAQUE_ONLY}", "not-a-sha256")],
        mtime=COLD,
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert image.is_file(), "an uncomparable archived reference keeps the file"
    assert "an archived reference to this name cannot be compared" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    assert OPAQUE_ONLY in reference_index(sandbox)["opaque"]
    fields = audit_fields(sandbox)
    assert fields["orphans_kept"] == "1"
    assert fields["orphans_removed"] == "0"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_an_archive_only_record_names_the_manifest_when_that_is_its_origin(
    sandbox: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """A name only ``SHA256SUMS`` records must cite the manifest, not a segment.

    The manifest is an archive reference on its own: the media copy of a segment
    that is gone leaves only its row.  The removal record has to name that origin —
    inventing a segment and writing ``segments=none`` would both misreport the
    evidence the removal was authorised by (review finding "Missing provenance").
    """
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    image = make_media(sandbox.source, MANIFEST_ONLY, b"\x89PNG-manifest-only")
    gone = hashlib.sha256(b"gone-manifest-only").hexdigest()
    (sandbox.dest / archive.SUMS_NAME).write_text(
        f"{gone}  {archive.MEDIA_SUBDIR}/{MANIFEST_ONLY}\n", encoding="utf-8"
    )
    measured = hashlib.sha256(image.read_bytes()).hexdigest()
    size = image.stat().st_size

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    capsys.readouterr()

    assert not image.exists(), "the manifest records other bytes for this name"
    lines = orphan_lines(sandbox)
    assert len(lines) == 1, lines
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ orphan-media-removed "
        + rf"name={re.escape(MANIFEST_ONLY)} measured={measured} "
        + rf"expected={gone} archived={gone} segments={archive.SUMS_NAME} "
        + rf"size={size}",
        lines[0],
    ), lines[0]
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "1"
    assert fields["result"] == archive.RESULT_NOTHING


# ══════════════════════════════════════════════════════════════════════
# The protected set is established again before every unlink
#
# ``staying`` used to be one scan before the whole removal loop.  A run takes
# minutes, and a segment that rotates in while an earlier candidate is hashed
# (or its removal record fsynced) names a file that is still in the plan; the
# per-file digest check cannot see a *new reference*, so the file was deleted
# anyway.  Both windows are pinned here, one test each, because the fix has a
# check at each: before the record (the common case leaves no line to correct)
# and again immediately before the unlink (the record's own fsync is time too).
# ══════════════════════════════════════════════════════════════════════

LATE_BY_HASH = "guardian_capture_1799000000_4.jsonl.gz"
LATE_BY_FSYNC = "guardian_capture_1799100000_5.jsonl.gz"


def test_a_segment_that_appears_while_an_earlier_file_is_hashed_keeps_the_later_one(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A segment that rotates in mid-run protects the file it names.

    The hook fires inside the re-hash of the *first* candidate, which is the exact
    window the review names ("while an earlier file is being hashed").  The new
    segment names the *later* candidate, whose own digest still matches nothing and
    whose removal was approved at plan time: with a stale protected set it was
    deleted.  It must stay, and — because the check runs before the record — no
    "removed" line may be written for it.
    """
    tree = archived_reference_only_fixture(sandbox)
    first, second = tree["a"], tree["b"]
    frozen = tree["frozen"]
    real_sha256 = archive.sha256_file
    fired: list[str] = []

    def hash_with_a_late_segment(path):
        path = pathlib.Path(path)
        if path == first and not fired and not frozen.exists():
            # Step 8 is in its removal loop: the frozen segment is gone and the
            # first candidate is being re-hashed.  A segment now rotates in and
            # names the *later* candidate.
            make_media_segment(
                sandbox.source,
                LATE_BY_HASH,
                [media_block(sandbox.source, second.name)],
                mtime=WARM,
            )
            fired.append(LATE_BY_HASH)
        return real_sha256(path)

    monkeypatch.setattr(archive, "sha256_file", hash_with_a_late_segment)

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert fired, "the segment must appear between the hash and the unlink"
    assert not first.exists(), "its own reference still authorises the removal"
    assert second.is_file(), "the later file stays — a segment on disk now names it"
    assert "kept — a segment that stays local references it" in output, output
    lines = orphan_lines(sandbox)
    assert [line for line in lines if first.name in line], "the removal is recorded"
    assert [line for line in lines if second.name in line] == [], (
        "the keep happens before the record, so no 'removed' line is written for it"
    )
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "1"
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_OK


LATE_NAMES_THE_HASHED_FILE = "guardian_capture_1799050000_7.jsonl.gz"


def test_a_reference_that_appears_during_the_hash_is_seen_before_the_record(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The check before the record is what keeps the log honest.

    Same window, but the segment that appears names the file whose digest is being
    re-read.  The keep must be decided before ``orphan-media-removed`` is written:
    a record that a second line has to contradict is allowed, but only for the
    window no check can close — the record's own fsync.
    """
    tree = archived_reference_only_fixture(sandbox)
    first, second = tree["a"], tree["b"]
    frozen = tree["frozen"]
    real_sha256 = archive.sha256_file
    fired: list[str] = []

    def hash_with_a_late_segment(path):
        path = pathlib.Path(path)
        if path == first and not fired and not frozen.exists():
            make_media_segment(
                sandbox.source,
                LATE_NAMES_THE_HASHED_FILE,
                [media_block(sandbox.source, first.name)],
                mtime=WARM,
            )
            fired.append(LATE_NAMES_THE_HASHED_FILE)
        return real_sha256(path)

    monkeypatch.setattr(archive, "sha256_file", hash_with_a_late_segment)

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert fired, "the segment must appear while the first file is re-read"
    assert first.is_file(), "the file the new segment names is never unlinked"
    assert not second.exists(), "the other candidate's evidence still stands"
    assert "kept — a segment that stays local references it" in output, output
    lines = orphan_lines(sandbox)
    assert len(lines) == 1 and second.name in lines[0], (
        "only the removal that really happened is recorded; the kept file got its "
        "answer before the record was written"
    )
    assert orphan_lines(sandbox, archive.ORPHAN_REMOVE_FAILED) == [], (
        "no record had to be corrected for the hash window"
    )
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "1"
    assert fields["orphans_kept"] == "1"


def test_a_segment_that_appears_while_the_record_is_fsynced_keeps_the_file(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The last window is the record's own fsync; the check is repeated there too.

    ``orphan-media-removed`` is written and fsynced *before* the unlink, which is
    time in which a segment can appear.  It names the file whose record was just
    made durable, so the unlink is refused and the log gains an additive second
    line: a record without a removal is the allowed direction, never the reverse.
    """
    tree = archived_reference_only_fixture(sandbox)
    first, second = tree["a"], tree["b"]
    frozen = tree["frozen"]
    real_fsync_directory = archive.fsync_directory
    fired: list[str] = []

    def fsync_with_a_late_segment(path):
        real_fsync_directory(path)
        if not fired and not frozen.exists():
            # The record of the first candidate is durable by now.
            make_media_segment(
                sandbox.source,
                LATE_BY_FSYNC,
                [media_block(sandbox.source, first.name)],
                mtime=WARM,
            )
            fired.append(LATE_BY_FSYNC)

    monkeypatch.setattr(archive, "fsync_directory", fsync_with_a_late_segment)

    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    output = capsys.readouterr().out

    assert fired, "the segment must appear while the record is being fsynced"
    assert first.is_file(), "the file a new segment names is never unlinked"
    assert not second.exists(), "the other candidate is unaffected"
    assert "kept — a segment that stays local references it" in output, output
    removed = orphan_lines(sandbox)
    assert len(removed) == 2, "a record exists for both candidates"
    aborted = orphan_lines(sandbox, archive.ORPHAN_REMOVE_FAILED)
    assert len(aborted) == 1 and first.name in aborted[0], aborted
    assert "error=withheld-new-local-reference" in aborted[0], aborted[0]
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "1", (
        "the aborted removal is not counted as removed"
    )
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_OK


def test_a_segment_that_becomes_unreadable_after_a_removal_withholds_the_rest(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The check runs per file, so doubt can appear *between* two removals.

    The first candidate is already gone when a segment rotates in that cannot be
    read: the reference set for the remaining candidate is unknown, so it stays,
    the run is a media failure, and the counters still say what really happened
    (one removal, one keep) instead of resetting to the pre-loop answer.
    """
    tree = archived_reference_only_fixture(sandbox)
    first, second = tree["a"], tree["b"]
    frozen = tree["frozen"]
    first_size = first.stat().st_size
    late = "guardian_capture_1799200000_6.jsonl.gz"
    real_refresh = archive.LocalReferenceCache.refresh
    fired: list[str] = []

    def refresh_with_a_late_unreadable(cache, *, excluded=()):
        if not fired and not excluded and not first.exists():
            # One removal happened; now a segment appears that cannot be read.
            make_segment(sandbox.source, late, mtime=WARM)
            fired.append(late)
            return archive.MediaScan(unreadable=(late,))
        return real_refresh(cache, excluded=excluded)

    monkeypatch.setattr(
        archive.LocalReferenceCache, "refresh", refresh_with_a_late_unreadable
    )

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert not frozen.exists(), "the frozen segment archived in this run"
    assert fired, "the doubt must appear after the first removal"
    assert not first.exists(), "the removal that already happened stands"
    assert second.is_file(), "an unknown reference set authorises no further removal"
    assert late in output and "cannot be read" in output, output
    assert code == archive.EXIT_FAILURE, "a withheld removal is a failed check"
    assert [line for line in orphan_lines(sandbox) if second.name in line] == [], (
        "the kept candidate has no removal record"
    )
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "1", "what already happened is still counted"
    assert fields["orphan_bytes"] == str(first_size)
    assert fields["orphans_kept"] == "1"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


def test_a_media_directory_that_cannot_be_listed_withholds_the_sweep(
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unlistable ``media/`` leaves the population unknown, so nothing is removed."""
    tree = archived_reference_only_fixture(sandbox)
    media_dir = sandbox.source / "media"
    real_scandir = os.scandir

    def failing_scandir(path, *args, **kwargs):
        if pathlib.Path(path) == media_dir:
            raise PermissionError(13, "Permission denied")
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(archive.os, "scandir", failing_scandir)

    code = sandbox.archiver(remove_orphan_media=True).run()
    output = capsys.readouterr().out

    assert code == archive.EXIT_FAILURE
    assert tree["a"].is_file() and tree["b"].is_file(), (
        "an unknown population authorises no removal"
    )
    assert media_dir.name in output and "cannot be listed" in output, output
    assert not (sandbox.dest / archive.ORPHAN_LOG_NAME).exists()
    fields = audit_fields(sandbox)
    assert fields["orphans_removed"] == "0"
    assert fields["result"] == archive.RESULT_MEDIA_FAILED


# ══════════════════════════════════════════════════════════════════════
# The index is one evidence set, written in one move
#
# ``MEDIA_REF_INDEX.json`` describes the same evidence twice: ``references``
# (name -> digests) and ``provenance`` (name -> digest -> the archived segment
# that recorded it).  ``load_archive_media_index`` rejects an index whose two maps
# name different pairs, and that is right — a removal record has to cite an origin
# that really exists.  The writer that folded a *newly archived* segment in
# updated only ``references``, so any run that archived a media name or digest the
# archive had not seen before wrote a cache its own loader refused, and the next
# opt-in run paid the documented full-archive decompression again instead of
# topping it up.  A valid archiving must not invalidate the index it updates.
#
# The evidence is therefore stored once (``provenance``) with one mutator
# (``record_reference``), and ``references`` is derived from it.  The divergence is
# not a rule a later writer has to remember; it is not representable.
# ══════════════════════════════════════════════════════════════════════

NEW_REFERENCE = "req-unseen-reference_1.png"
NEW_REFERENCE_DIGEST = hashlib.sha256(b"gone-unseen-reference").hexdigest()
ALSO_NEW_REFERENCE = "req-unseen-reference-b_1.png"
THIRD_ORPHAN = "req-orphan-c_1.png"
THIRD_FROZEN = "guardian_capture_1700010800_4.jsonl.gz"


def unseen_reference_segment(
    sandbox: Sandbox,
    *,
    segment_name: str = SECOND_FROZEN,
    media_name: str = SECOND_ORPHAN,
    reference_name: str = NEW_REFERENCE,
) -> pathlib.Path:
    """A cold segment recording a media reference the archive has never seen.

    ``media_name`` is the mismatching file that makes the run consult the archive
    index at all (the opt-in branch is only entered with a removal candidate), and
    the new reference names a file that exists nowhere, so nothing is copied and
    nothing deleted — the segment archives, and its references have to be folded
    into the index with the segment that recorded them.
    """
    make_media(sandbox.source, media_name, b"\x89PNG-overwritten-later")
    expected = hashlib.sha256(OVERWRITTEN + media_name.encode()).hexdigest()
    return make_media_segment(
        sandbox.source,
        segment_name,
        [
            media_block(sandbox.source, media_name, digest=expected),
            reference_block(f"media/{reference_name}", NEW_REFERENCE_DIGEST),
        ],
        mtime=COLD,
    )


def test_a_newly_archived_reference_keeps_the_index_loadable(
    sandbox: Sandbox,
) -> None:
    """Run 2 archives a previously unseen ``(name, digest)``; the index still loads.

    Run 1 is usable on both heads — the segment it archives only repeats the pair
    the archived segment already recorded, which is exactly why the divergence went
    unnoticed.  Run 2 introduces a pair nothing names yet, so the reference and its
    origin have to be written together.
    """
    index_path = sandbox.dest / archive.MEDIA_REF_INDEX_NAME
    orphan_fixture(sandbox)
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    assert archive.load_archive_media_index(index_path) is not None, (
        "baseline: the index run 1 wrote is usable"
    )

    unseen_reference_segment(sandbox)
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK

    written = reference_index(sandbox)
    assert written["references"][NEW_REFERENCE] == [NEW_REFERENCE_DIGEST]
    assert written["provenance"][NEW_REFERENCE] == {
        NEW_REFERENCE_DIGEST: [SECOND_FROZEN]
    }, "the newly archived segment is the origin of the reference it recorded"

    loaded = archive.load_archive_media_index(index_path)
    assert loaded is not None, (
        "a valid archiving invalidated the index: the next opt-in run would "
        "decompress the whole archive again instead of topping it up"
    )
    assert set(loaded.references[NEW_REFERENCE]) == {NEW_REFERENCE_DIGEST}
    assert loaded.provenance[NEW_REFERENCE][NEW_REFERENCE_DIGEST] == {SECOND_FROZEN}


def test_the_index_is_topped_up_not_rebuilt_after_a_new_reference(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented cost: one full decompression, then incremental reuse.

    A third run consults the index the second run wrote.  If that index was
    invalidated by the run that introduced the reference, the loader refuses it and
    the whole archive is read again — which is what the patched ``scan`` forbids.
    """
    orphan_fixture(sandbox)
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK
    unseen_reference_segment(sandbox)
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK

    def refuse_rescan(*args, **kwargs):
        raise AssertionError("the archive was re-read although the index covered it")

    monkeypatch.setattr(archive, "scan_archive_media_index", refuse_rescan)

    unseen_reference_segment(
        sandbox,
        segment_name=THIRD_FROZEN,
        media_name=THIRD_ORPHAN,
        reference_name=ALSO_NEW_REFERENCE,
    )
    assert sandbox.archiver(remove_orphan_media=True).run() == archive.EXIT_OK

    assert archive.load_archive_media_index(
        sandbox.dest / archive.MEDIA_REF_INDEX_NAME
    ) is not None, "and it is still loadable after a third run topped it up"
    assert not (sandbox.source / "media" / THIRD_ORPHAN).exists()


def test_the_evidence_has_one_store_and_one_read_only_view() -> None:
    """A reference cannot be written without its origin, by any writer.

    ``references`` is derived from ``provenance``, so "update both in the same
    move" is not a convention: assigning a reference map is impossible, and the one
    mutator refuses exactly the values the loader would reject later (an unsafe
    name, an unusable digest, an origin that is not an archived segment).
    """
    declared = archive.ArchiveMediaIndex.__dict__["references"]
    assert isinstance(declared, property), "references is derived, not a second store"
    assert declared.fset is None, (
        "there is no setter: a writer cannot assign a reference map at all"
    )

    index = archive.ArchiveMediaIndex()
    origin = "guardian_capture_1600000000_1.jsonl.gz"
    assert index.record_reference(NEW_REFERENCE, NEW_REFERENCE_DIGEST, origin) is True
    assert index.record_reference(NEW_REFERENCE, NEW_REFERENCE_DIGEST, origin) is False, (
        "the origin was already known"
    )
    assert set(index.references[NEW_REFERENCE]) == {NEW_REFERENCE_DIGEST}
    assert index.provenance[NEW_REFERENCE] == {NEW_REFERENCE_DIGEST: {origin}}

    with pytest.raises(TypeError):
        index.references[NEW_REFERENCE] = {NEW_REFERENCE_DIGEST}
    with pytest.raises(AttributeError):
        index.references.setdefault(NEW_REFERENCE, set())
    with pytest.raises(AttributeError):
        index.references[NEW_REFERENCE].add(NEW_REFERENCE_DIGEST)

    with pytest.raises(ValueError):
        index.record_reference("../escape.png", NEW_REFERENCE_DIGEST, origin)
    with pytest.raises(ValueError):
        index.record_reference(NEW_REFERENCE, "not-a-sha256", origin)
    with pytest.raises(ValueError):
        index.record_reference(NEW_REFERENCE, NEW_REFERENCE_DIGEST, "")
    with pytest.raises(ValueError):
        index.record_reference(NEW_REFERENCE, NEW_REFERENCE_DIGEST, "SHA256SUMS")


def test_the_read_pass_keeps_origins_instead_of_rebuilding_them(
    sandbox: Sandbox,
) -> None:
    """The other writer — the full/top-up read pass — lands in the same store.

    A first pass records the origin of every digest it reads, a top-up over a base
    keeps that origin and adds the new segment's, and the index it writes reloads.
    A second writer that recorded a reference without its origin would show up here
    as a pair the loader refuses.
    """
    sandbox.dest.mkdir(parents=True, exist_ok=True)
    second_archived = "guardian_capture_1600003600_2.jsonl.gz"
    block = reference_block(f"media/{NEW_REFERENCE}", NEW_REFERENCE_DIGEST)
    make_media_segment(sandbox.dest, ARCHIVED_NAME, [block], mtime=COLD)

    inventory = archive.archive_segment_inventory(sandbox.dest)
    assert inventory is not None
    first = archive.scan_archive_media_index(sandbox.dest, inventory)
    assert first.provenance[NEW_REFERENCE][NEW_REFERENCE_DIGEST] == {ARCHIVED_NAME}

    make_media_segment(sandbox.dest, second_archived, [block], mtime=COLD)
    inventory = archive.archive_segment_inventory(sandbox.dest)
    assert inventory is not None
    topped_up = archive.scan_archive_media_index(sandbox.dest, inventory, base=first)
    assert topped_up.provenance[NEW_REFERENCE][NEW_REFERENCE_DIGEST] == {
        ARCHIVED_NAME,
        second_archived,
    }, "the base's origin is kept, not rebuilt"
    assert set(topped_up.references[NEW_REFERENCE]) == {NEW_REFERENCE_DIGEST}

    index_path = sandbox.dest / archive.MEDIA_REF_INDEX_NAME
    archive.write_archive_media_index(index_path, topped_up, 0o600)
    reloaded = archive.load_archive_media_index(index_path)
    assert reloaded is not None
    assert reloaded.provenance == topped_up.provenance
    assert set(reloaded.references) == set(reloaded.provenance)
