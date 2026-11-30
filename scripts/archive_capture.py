#!/usr/bin/env python3
"""Archive rotated capture segments to a verified external archive.

**The problem this solves (measured 2026-11-30).**  ``data/capture`` held 43 GB
on a root filesystem at 95%: 1795 rotated ``guardian_capture_<ts>_<n>.jsonl.gz``
segments (33.2 GB) plus ``media/`` (9 GB, 21943 files) and the active WAL.
Capture retention is deliberately infinite (``capture.retention_days: -1``), so
Guardian never deletes a segment, and rotation adds one per hour-ish — roughly
450 MB/day that nothing reclaims.  A one-off manual archive to
``/mnt/barracuda2/guardian-capture-archive`` freed 33 GB; this script is that
procedure, repeatable and unattended.

**The order of operations is the safety design.**  Each step exists because
skipping it loses data or fills a disk, and the run stops at the first step that
cannot be proven:

1. **Target mount.**  ``--dest`` must sit on a *dedicated* mount point.  If
   ``/mnt/barracuda2`` is not mounted, ``/mnt/barracuda2/guardian-capture-archive``
   is just a directory on ``/`` — the exact disk that is already tight — so a
   naive write would move 33 GB from one directory to another on the same full
   filesystem and then delete the originals.  A destination whose mount root is
   ``/`` is refused (exit 2) and never written to.
2. **Source.**  The source directory must exist and be readable; a typo must
   not look like "nothing to do".
3. **Single instance.**  An ``fcntl`` lock, non-blocking: two concurrent runs
   would interleave a copy and a delete over the same file.
4. **Freeze the list.**  Candidates are regular ``*.jsonl.gz`` files **directly
   in** the source directory, older than the age gate, that start with the gzip
   magic bytes, and never a name containing ``current`` (the active WAL is not
   archived).  The age gate has **two** bounds and the stricter one wins::

       minimum age = max(--min-age-days days, --grace-minutes minutes)

   ``--min-age-days`` (default **7**) is the operator's retention policy: the
   last week of segments stays local so recent traffic can be debugged on the
   fast disk, and only cold material goes to the slow archive.  A week at the
   measured ~450 MB/day is ~3-4 GB, which is what keeps the root filesystem
   stable instead of growing forever.  ``--grace-minutes`` (default 10) is the
   race margin: rotation writes ``max_file_bytes``/``max_file_age_seconds``
   segments and compresses them right after the rename, so a segment that
   finished a moment ago must not be touched.  One combined threshold keeps both
   guarantees with one comparison — ``--min-age-days 0`` still leaves the
   grace window intact.

   The list is frozen *before* anything is copied, so what gets deleted is a
   subset of what was verified — not a re-scan a concurrent rotation could have
   changed.  ``media/`` is never entered: media files are referenced from the WAL
   events, so moving them breaks replay of the very records being archived.
5. **Plan, then space.**  The destination is compared against the source *first*
   (hash, not name), and the free-space requirement is computed from the bytes
   this run will really write — ``bytes still missing + 1 GiB`` must be free on
   the target mount.  Sizing it from the whole frozen list instead is a trap: a
   run interrupted after copying and before deleting (``systemctl stop``, a
   reboot, an OOM kill, or the unit's own ``TimeoutStartSec`` during the first
   backlog run) leaves every segment already archived, and a rerun demanding
   their full size again would refuse with exit 2 every hour while needing to
   write nothing — an unattended timer wedged forever.
6. **Copy** with ``rsync -a --checksum --chmod=F640,D750`` (or a ``shutil``
   copy when rsync is unavailable): owners, modes and times preserved, so the
   archive is a faithful mirror of the capture tree.
7. **Verify** every candidate with SHA-256 **on both sides**.  A single mismatch
   keeps every source file, deletes nothing, and exits 1 naming the files.
8. **Delete** only files that verified, only from the frozen list, re-checking
   that each path is still a regular file directly inside the source directory.
9. **Record** the run in ``<dest>/ARCHIVE.log`` and fold this run's hashes into
   ``<dest>/SHA256SUMS`` (kept sorted and pruned of entries whose file is gone).

Deletion happens only when *every* frozen candidate copied and verified: a
partial archive is a bug report, not a partial delete.

**Never touched.**  The active WAL, ``media/``, ``*.tmp`` leftovers (the writer's
startup sweep owns those), and anything outside the source directory.  A
segment's ``.sha256`` sidecar travels with it (copied, verified, removed
together) because nothing else would ever prune it: retention is disabled, and
an orphaned sidecar is exactly what the manual run of 2026-11-30 left behind.

**A stale sidecar does not block the run.**  The writer names it with the same
``with_suffix(".sha256")`` call this script uses (``wal_writer._write_sidecar``),
so ``guardian_capture_<ts>_<n>.jsonl.gz`` pairs with
``guardian_capture_<ts>_<n>.jsonl.sha256``.  Occasionally the registration does
not describe the bytes it names — the 2026-11-30 restore found exactly one such
pair among 1631 (``guardian_capture_1788307867_137``: sidecar 4 s older than the
segment, 386 readable records, ``gzip -t`` clean).  The **segment** is what
authorises a delete, and it is verified byte-for-byte on both sides; the sidecar
is a claim *about* the segment.  So a disagreement is reported loudly, the stale
sidecar is neither archived nor deleted (it is the evidence of the defect), the
segment is still archived, and neither the deletion nor the hourly timer stalls.

**Idempotent.**  A file already in the destination with a matching hash is
skipped, not copied again; re-running after a completed run is a no-op that
appends exactly one ``result=nothing-to-do`` audit line.

Usage::

    ./venv/bin/python scripts/archive_capture.py --dry-run
    ./venv/bin/python scripts/archive_capture.py
    ./venv/bin/python scripts/archive_capture.py --json

Exit codes: ``0`` success or nothing to do, ``1`` failure (copy, verify or
delete), ``2`` refused for safety (unmounted target, missing source, no space).
``--dry-run`` changes nothing at all — no directory, no lock file, no log line.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
from typing import Callable, Sequence

REPO = pathlib.Path(__file__).resolve().parent.parent

DEFAULT_SOURCE = REPO / "data" / "capture"
DEFAULT_DEST = pathlib.Path("/mnt/barracuda2/guardian-capture-archive")
DEFAULT_DEST_MOUNT = pathlib.Path("/mnt/barracuda2")

#: Retention policy: the last week stays on the fast local disk, only colder
#: segments are archived (operator decision, 2026-11-30).
DEFAULT_MIN_AGE_DAYS = 7.0
#: Race margin for a segment that rotated moments ago (``max_file_age_seconds``
#: is 3600 and compression follows the rename, but a just-finished rotation must
#: never be touched).  The effective bound is the stricter of the two.
DEFAULT_GRACE_MINUTES = 10.0
SECONDS_PER_DAY = 86400.0

#: Step verdicts.  ``PASS`` is proven, ``SKIP`` is deliberately not done,
#: ``FAIL`` blocks — and a blocking guard turns into :data:`EXIT_REFUSED`.
PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_REFUSED = 2

#: Completed-segment naming from :mod:`app.capture.wal_writer`
#: (``COMPLETED_PATTERN = "guardian_capture_{timestamp}_{seq}.jsonl.gz"``).
SEGMENT_SUFFIX = ".jsonl.gz"
SIDECAR_SUFFIX = ".sha256"

#: The writer's active files.  Both are excluded twice over: the plain one does
#: not carry the ``.jsonl.gz`` suffix, and the legacy gzip one is caught by
#: :data:`FORBIDDEN_NAME_FRAGMENT` so a future rename cannot slip it through.
ACTIVE_NAMES = frozenset(
    {"guardian_capture_current.jsonl", "guardian_capture_current.jsonl.gz"}
)
FORBIDDEN_NAME_FRAGMENT = "current"

#: Modes the capture tree uses for its artefacts (``CaptureConfig.file_mode`` /
#: ``directory_mode``), applied to the archive so both sides look the same. They
#: are overridable (``--file-mode``/``--dir-mode``) because an installation may
#: configure different ones.
FILE_MODE = 0o640
DIR_MODE = 0o750
#: The single-instance lock file carries no data and nobody but its owner ever
#: opens it, so it does not follow the archive modes.
LOCK_MODE = 0o600

#: Headroom demanded on the target beyond the bytes being transferred.
SPACE_MARGIN_BYTES = 1 << 30  # 1 GiB

HASH_CHUNK = 1 << 20
GZIP_MAGIC = b"\x1f\x8b"
RSYNC_TIMEOUT_S = 900.0

LOG_NAME = "ARCHIVE.log"
SUMS_NAME = "SHA256SUMS"
LOCK_NAME = ".archive.lock"

#: ``ARCHIVE.log`` result tokens (one audit line per run, after the guards).
RESULT_OK = "ok"
RESULT_NOTHING = "nothing-to-do"
RESULT_COPY_FAILED = "copy-failed"
RESULT_VERIFY_FAILED = "verify-failed"
RESULT_DELETE_FAILED = "delete-failed"

_RESULT_EXIT = {
    RESULT_COPY_FAILED: EXIT_FAILURE,
    RESULT_VERIFY_FAILED: EXIT_FAILURE,
    RESULT_DELETE_FAILED: EXIT_FAILURE,
}


# ── Small helpers ──────────────────────────────────────────────────────


def utc_stamp(timestamp: float | None = None) -> str:
    """Return an ISO-8601 UTC stamp (``2026-11-30T12:34:56Z``)."""
    if timestamp is None:
        moment = dt.datetime.now(dt.timezone.utc)
    else:
        moment = dt.datetime.fromtimestamp(timestamp, dt.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: pathlib.Path) -> str:
    """Return the hex SHA-256 of *path*, read in bounded chunks."""
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_sidecar_digest(path: pathlib.Path) -> str:
    """Return the first field of a ``sha256sum``-style sidecar, or ``""``."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text.split()[0].lower() if text else ""


def is_gzip_artifact(path: pathlib.Path) -> bool:
    """True when *path* starts with the gzip magic bytes."""
    try:
        with open(str(path), "rb") as handle:
            return handle.read(2) == GZIP_MAGIC
    except OSError:
        return False


def is_regular_file(path: pathlib.Path) -> bool:
    """True for a regular file that is not a symlink (``lstat``, no follow)."""
    try:
        return stat.S_ISREG(os.lstat(str(path)).st_mode)
    except OSError:
        return False


def _is_within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    """True when *child* is *parent* or lives below it (both already resolved)."""
    return child == parent or parent in child.parents


# ── Guard 1: the target is a mount point ───────────────────────────────


def derive_mount_root(
    path: pathlib.Path,
    *,
    is_mount: Callable[[str], bool] = os.path.ismount,
) -> pathlib.Path | None:
    """Return the nearest ancestor of *path* (itself included) that is a mount.

    ``None`` only when even ``/`` reports "not a mount", which means the probe is
    broken — the caller refuses rather than guessing.
    """
    real = pathlib.Path(os.path.realpath(path))
    for candidate in (real, *real.parents):
        if is_mount(str(candidate)):
            return candidate
    return None


def judge_target_mount(
    dest: pathlib.Path,
    dest_mount: pathlib.Path | None = None,
    *,
    is_mount: Callable[[str], bool] = os.path.ismount,
) -> tuple[str, str]:
    """Judge whether *dest* sits on a dedicated mount; return ``(status, line)``.

    A destination whose mount root is ``/`` is the failure this guard exists for:
    with ``/mnt/barracuda2`` unmounted, ``/mnt/barracuda2/guardian-capture-archive``
    is an ordinary directory on the root filesystem, so an "archive" would copy
    33 GB within the already-tight disk and then delete the originals.
    """
    real_dest = pathlib.Path(os.path.realpath(dest))

    if dest_mount is not None:
        real_mount = pathlib.Path(os.path.realpath(dest_mount))
        if not is_mount(str(real_mount)):
            return FAIL, (
                f"{real_mount} is not a mount point — refusing to write to "
                f"{real_dest}: an unmounted target is an ordinary directory, so "
                "the archive would land on the disk it is meant to relieve"
            )
        if not _is_within(real_dest, real_mount):
            return FAIL, (
                f"destination {real_dest} is not inside the declared mount "
                f"{real_mount} — refusing"
            )
        root = real_mount
    else:
        root = derive_mount_root(real_dest, is_mount=is_mount)

    if root is None:
        return FAIL, (
            f"cannot determine the mount point of {real_dest} — refusing to write "
            "to an unproven target"
        )
    if str(root) == "/":
        return FAIL, (
            f"{real_dest} is on the root filesystem (mount root /) — refusing: the "
            "archive must live on its own mount, or it consumes the disk Guardian "
            "writes to"
        )
    return PASS, f"{real_dest} is on mount {root}"


# ── Frozen candidate list ──────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class Candidate:
    """One frozen archive unit: a ``.jsonl.gz`` segment plus its sidecar.

    The ``.sha256`` sidecar (``wal_writer._write_sidecar``) is the segment's own
    integrity record.  It travels with the segment — copied, verified and removed
    together — because leaving it behind orphans it: the writer's retention sweep
    is disabled here (``retention_days: -1``), so nothing else ever prunes it.
    """

    path: pathlib.Path
    size: int
    sidecar: pathlib.Path | None = None
    sidecar_size: int = 0
    #: Age at freeze time, in days — printed by ``--dry-run`` as the evidence
    #: that the retention boundary is doing what it says.
    age_days: float = 0.0

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def total_bytes(self) -> int:
        return self.size + self.sidecar_size


@dataclasses.dataclass(frozen=True)
class CandidateScan:
    """The frozen list plus why everything else was left alone."""

    candidates: tuple[Candidate, ...] = ()
    #: ``(name, age_in_days)`` for segments the age gate rejected.
    too_young: tuple[tuple[str, float], ...] = ()
    not_gzip: tuple[str, ...] = ()
    ignored_files: int = 0
    ignored_dirs: int = 0

    @property
    def total_bytes(self) -> int:
        return sum(candidate.total_bytes for candidate in self.candidates)


@dataclasses.dataclass(frozen=True)
class Transfer:
    """One frozen candidate and what still has to be *written* for it.

    The plan exists because the free-space guard must size itself from the bytes
    that this run will really write, not from the whole frozen list.  A run that
    is interrupted after copying and before deleting (``systemctl stop``, reboot,
    OOM, or the unit's own ``TimeoutStartSec`` during the first backlog run)
    leaves every segment already in the archive; a rerun that demanded their full
    size again would refuse with exit 2 forever while needing to write nothing —
    the archive would silently stop working, which for an unattended timer is
    worse than the disk filling up.
    """

    candidate: Candidate
    source_digest: str
    copy_segment: bool = True
    copy_sidecar: bool = False
    #: The source sidecar records a digest that is not this segment's: the
    #: writer's integrity registration is stale (a real, pre-existing defect in
    #: the capture tree, e.g. ``guardian_capture_1788307867_137``).  The bytes
    #: are what count, so the segment is still archived — but the sidecar is
    #: neither copied nor deleted, and the run says so out loud.
    sidecar_stale: bool = False

    @property
    def bytes_needed(self) -> int:
        """Bytes this run still has to write to the target for this candidate."""
        needed = self.candidate.size if self.copy_segment else 0
        if self.copy_sidecar:
            needed += self.candidate.sidecar_size
        return needed


def is_segment_name(name: str) -> bool:
    """True when *name* is a completed, archivable segment name."""
    if name in ACTIVE_NAMES:
        return False
    if FORBIDDEN_NAME_FRAGMENT in name.lower():
        return False
    return name.endswith(SEGMENT_SUFFIX) and len(name) > len(SEGMENT_SUFFIX)


def age_threshold_seconds(
    min_age_days: float = DEFAULT_MIN_AGE_DAYS,
    grace_minutes: float = DEFAULT_GRACE_MINUTES,
) -> float:
    """The effective minimum age: the stricter of the retention and grace bounds.

    Both bounds are mandatory by default (7 days of local retention, 10 minutes of
    rotation grace); taking the maximum means neither can be defeated by setting
    the other to zero.
    """
    return max(
        max(0.0, float(min_age_days)) * SECONDS_PER_DAY,
        max(0.0, float(grace_minutes)) * 60.0,
    )


def select_candidates(
    source: pathlib.Path,
    *,
    min_age_days: float = DEFAULT_MIN_AGE_DAYS,
    grace_minutes: float = DEFAULT_GRACE_MINUTES,
    now: float | None = None,
) -> CandidateScan:
    """Freeze the candidate list: one directory, regular files, cold enough.

    ``source`` is scanned with ``os.scandir`` and never recursed into, so
    ``media/`` is unreachable by construction; symlinks are ignored (they are not
    regular files, and following one could point anywhere).  Everything younger
    than :func:`age_threshold_seconds` is reported by name with its age and is
    **not** in the frozen list, so it can be neither copied nor deleted — even if
    a copy of it already sits in the archive.
    """
    moment = now if now is not None else dt.datetime.now().timestamp()
    min_age_seconds = age_threshold_seconds(min_age_days, grace_minutes)

    candidates: list[Candidate] = []
    too_young: list[tuple[str, float]] = []
    not_gzip: list[str] = []
    ignored_files = 0
    ignored_dirs = 0

    with os.scandir(source) as entries:
        for entry in entries:
            try:
                if entry.is_symlink():
                    ignored_files += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    ignored_dirs += 1
                    continue
                if not entry.is_file(follow_symlinks=False):
                    ignored_files += 1
                    continue
            except OSError:
                ignored_files += 1
                continue

            if not is_segment_name(entry.name):
                ignored_files += 1
                continue

            path = pathlib.Path(entry.path)
            try:
                stat_result = entry.stat(follow_symlinks=False)
            except OSError:
                # A rotation race can drop an entry between scandir and stat.
                ignored_files += 1
                continue
            age_seconds = moment - stat_result.st_mtime
            if age_seconds < min_age_seconds:
                too_young.append((entry.name, age_seconds / SECONDS_PER_DAY))
                continue
            if not is_gzip_artifact(path):
                # A crash between rename and compression leaves plain bytes under
                # a .gz name; the writer's startup sweep recompresses it.
                # Archiving it would put a mislabelled file in the mirror.
                not_gzip.append(entry.name)
                continue

            sidecar_path = path.with_suffix(SIDECAR_SUFFIX)
            sidecar: pathlib.Path | None = None
            sidecar_size = 0
            if is_regular_file(sidecar_path):
                try:
                    sidecar_size = os.lstat(str(sidecar_path)).st_size
                    sidecar = sidecar_path
                except OSError:
                    sidecar_size = 0

            candidates.append(
                Candidate(
                    path=path,
                    size=stat_result.st_size,
                    sidecar=sidecar,
                    sidecar_size=sidecar_size,
                    age_days=age_seconds / SECONDS_PER_DAY,
                )
            )

    candidates.sort(key=lambda candidate: candidate.name)
    too_young.sort()
    not_gzip.sort()
    return CandidateScan(
        candidates=tuple(candidates),
        too_young=tuple(too_young),
        not_gzip=tuple(not_gzip),
        ignored_files=ignored_files,
        ignored_dirs=ignored_dirs,
    )


# ── Guard 3: single instance ───────────────────────────────────────────


class InstanceLock:
    """Non-blocking single-instance lock on a file (``fcntl.flock``).

    The lock dies with the process, so a killed run never wedges the timer.
    """

    def __init__(self, path: pathlib.Path, mode: int = LOCK_MODE) -> None:
        self.path = path
        self.mode = mode
        self._fd: int | None = None

    def acquire(self) -> bool:
        """Take the lock; ``False`` when another run already holds it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, self.mode)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> InstanceLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def probe_lock(path: pathlib.Path) -> str:
    """Report ``"free"``, ``"busy"`` or ``"unknown"`` without creating anything.

    Used by ``--dry-run``, which must not write: the lock file is opened only
    when it already exists.
    """
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return "unknown"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        return "busy" if exc.errno in (errno.EACCES, errno.EAGAIN) else "unknown"
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return "free"
    finally:
        os.close(fd)


# ── The run ────────────────────────────────────────────────────────────


@dataclasses.dataclass
class RunOutcome:
    """What one run did, for the audit line and ``--json``."""

    result: str = RESULT_NOTHING
    files_frozen: int = 0
    files_moved: int = 0
    files_skipped: int = 0
    bytes_moved: int = 0
    bytes_freed: int = 0
    stale_sidecars: int = 0
    failures: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return _RESULT_EXIT.get(self.result, EXIT_OK)


class Archiver:
    """One archive run: guards, copy, verify, delete, record.

    Every external fact is injectable (``is_mount``, ``free_bytes``, ``now``,
    ``copier``) so the tests drive the real control flow against tmp fixtures and
    never touch the production capture tree or the real archive mount.
    """

    def __init__(
        self,
        *,
        source: pathlib.Path = DEFAULT_SOURCE,
        dest: pathlib.Path = DEFAULT_DEST,
        dest_mount: pathlib.Path | None = DEFAULT_DEST_MOUNT,
        min_age_days: float = DEFAULT_MIN_AGE_DAYS,
        grace_minutes: float = DEFAULT_GRACE_MINUTES,
        dry_run: bool = False,
        json_output: bool = False,
        copier: str = "auto",
        lock_path: pathlib.Path | None = None,
        margin_bytes: int = SPACE_MARGIN_BYTES,
        file_mode: int = FILE_MODE,
        dir_mode: int = DIR_MODE,
        is_mount: Callable[[str], bool] = os.path.ismount,
        free_bytes: Callable[[pathlib.Path], int] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.source = pathlib.Path(source)
        self.dest = pathlib.Path(dest)
        self.dest_mount = None if dest_mount is None else pathlib.Path(dest_mount)
        self.min_age_days = float(min_age_days)
        self.grace_minutes = float(grace_minutes)
        self.dry_run = bool(dry_run)
        self.json_output = bool(json_output)
        self.copier = copier
        self.lock_path = pathlib.Path(lock_path) if lock_path else self.dest / LOCK_NAME
        self.margin_bytes = int(margin_bytes)
        # Modes mirror the capture tree's own configuration
        # (``capture.file_mode``/``capture.directory_mode``, 0640/0750 on this
        # host); they are options because a deployment may legitimately differ.
        self.file_mode = int(file_mode)
        self.dir_mode = int(dir_mode)
        self._is_mount = is_mount
        self._free_bytes_hook = free_bytes
        self._now = now if now is not None else dt.datetime.now().timestamp

        self.outcome = RunOutcome()
        self.results: list[tuple[str, str]] = []
        self._mount_root: pathlib.Path | None = None
        self._frozen: tuple[Candidate, ...] = ()
        #: What this run must still write, computed before the space guard.
        self._transfers: tuple[Transfer, ...] = ()
        #: name -> SHA-256 measured on the SOURCE side during the copy step.
        self._source_hashes: dict[str, str] = {}
        #: name -> SHA-256 measured on the DESTINATION side during verification.
        self._dest_hashes: dict[str, str] = {}
        self._use_rsync = self.copier == "rsync" or (
            self.copier == "auto" and shutil.which("rsync") is not None
        )

    # ── output ─────────────────────────────────────────────────────────

    def _emit(self, text: str = "") -> None:
        """Print a progress line (stdout, or stderr when ``--json`` owns stdout)."""
        stream = sys.stderr if self.json_output else sys.stdout
        print(text, file=stream)

    def _step(self, title: str) -> None:
        self._emit(f"── {title}")

    def _line(self, status: str, message: str) -> None:
        self._emit(f"  [{status}] {message}")

    def _detail(self, message: str) -> None:
        self._emit(f"    · {message}")

    def _record(self, name: str, status: str) -> None:
        self.results.append((name, status))

    # ── guards ─────────────────────────────────────────────────────────

    def _free_bytes(self, path: pathlib.Path) -> int:
        if self._free_bytes_hook is not None:
            return int(self._free_bytes_hook(path))
        probe = pathlib.Path(os.path.realpath(path))
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return int(shutil.disk_usage(str(probe)).free)

    # ── main flow ──────────────────────────────────────────────────────

    def run(self) -> int:
        self._emit(f"Capture archive: {self.source} → {self.dest}")
        if self.dry_run:
            self._emit("DRY RUN — nothing is copied, deleted, logged or created.")

        # 1. target mount (the guard that matters most)
        self._step("1/9 target mount")
        status, message = judge_target_mount(
            self.dest, self.dest_mount, is_mount=self._is_mount
        )
        self._line(status, message)
        self._record("target-mount", status)
        if status == FAIL:
            return self._refuse("target is not on a dedicated mount point")
        if self.dest_mount is not None:
            self._mount_root = pathlib.Path(os.path.realpath(self.dest_mount))
        else:
            self._mount_root = derive_mount_root(self.dest, is_mount=self._is_mount)

        # 2. source directory
        self._step("2/9 source directory")
        if not self.source.is_dir():
            self._line(FAIL, f"source directory {self.source} does not exist")
            self._record("source", FAIL)
            return self._refuse("source directory is missing")
        if not os.access(str(self.source), os.R_OK | os.X_OK):
            self._line(FAIL, f"source directory {self.source} is not readable")
            self._record("source", FAIL)
            return self._refuse("source directory is unreadable")
        self._line(PASS, f"source directory {self.source} exists")
        self._record("source", PASS)

        # 3. single-instance lock
        self._step("3/9 single-instance lock")
        lock = InstanceLock(self.lock_path, LOCK_MODE)
        if self.dry_run:
            state = probe_lock(self.lock_path)
            if state == "busy":
                self._line(SKIP, f"already running (lock {self.lock_path} is held)")
                self._record("lock", SKIP)
                return self._finish(EXIT_OK, "already running — nothing to do")
            self._line(SKIP, f"not taken in dry-run (lock file {self.lock_path})")
            self._record("lock", SKIP)
        else:
            try:
                acquired = lock.acquire()
            except OSError as exc:
                self._line(FAIL, f"cannot take lock {self.lock_path}: {exc}")
                self._record("lock", FAIL)
                return self._refuse("the single-instance lock is unusable")
            if not acquired:
                self._line(SKIP, f"already running (lock {self.lock_path} is held)")
                self._record("lock", SKIP)
                return self._finish(EXIT_OK, "already running — nothing to do")
            self._line(PASS, f"lock acquired ({self.lock_path})")
            self._record("lock", PASS)

        try:
            return self._run_under_lock()
        finally:
            lock.release()

    def _run_under_lock(self) -> int:
        # 4. freeze the candidate list
        self._step("4/9 freeze candidate list")
        scan = select_candidates(
            self.source,
            min_age_days=self.min_age_days,
            grace_minutes=self.grace_minutes,
            now=self._now(),
        )
        self._frozen = scan.candidates
        self.outcome.files_frozen = len(scan.candidates)
        threshold_seconds = age_threshold_seconds(self.min_age_days, self.grace_minutes)
        self._line(
            PASS,
            f"{len(scan.candidates)} segment(s) frozen, {scan.total_bytes} byte(s); "
            f"age gate {threshold_seconds / SECONDS_PER_DAY:.2f} day(s) "
            f"(min-age-days {self.min_age_days:g}, grace {self.grace_minutes:g} min)",
        )
        for candidate in scan.candidates:
            if self.dry_run:
                self._detail(
                    f"{candidate.name}: {candidate.age_days:.2f} day(s) old — "
                    "over the age gate, eligible"
                )
        if scan.too_young:
            ages = ", ".join(
                f"{name} ({age_days:.2f} day(s) old)" for name, age_days in scan.too_young
            )
            self._detail(
                "kept local, younger than the age gate: " + ages
            )
        if scan.not_gzip:
            self._detail(
                "not a gzip artifact yet (left alone): " + ", ".join(scan.not_gzip)
            )
        self._detail(
            f"ignored: {scan.ignored_files} non-segment file(s), "
            f"{scan.ignored_dirs} directory(ies) — media/ is never entered"
        )
        self._record("candidates", PASS)

        # 5. plan what this run must still write, then check the free space
        self._step("5/9 plan transfers + target free space")
        plan_failures = self._plan_transfers()
        if plan_failures:
            for name in plan_failures:
                self._line(FAIL, f"{name}: cannot be planned (unreadable) — nothing deleted")
            self._record("plan", FAIL)
            self.outcome.result = RESULT_COPY_FAILED
            self.outcome.failures = tuple(plan_failures)
            self._line(SKIP, "deletion withheld: nothing is ever deleted unverified")
            self._record("delete", SKIP)
            return self._finish(self._record_run())
        to_copy, already, pending = self._plan_totals()
        needed = pending + self.margin_bytes
        free = self._free_bytes(self._mount_root if self._mount_root else self.dest)
        scope = (
            f"{pending} byte(s) to copy for {to_copy} of {len(self._transfers)} "
            f"segment(s) ({already} already archived) + {self.margin_bytes} margin"
        )
        if self._transfers and free < needed:
            self._line(FAIL, f"{free} byte(s) free on the target, {needed} needed ({scope})")
            self._record("free-space", FAIL)
            return self._refuse("insufficient free space on the target")
        self._line(PASS, f"{free} byte(s) free, {needed} needed ({scope})")
        self._record("free-space", PASS)

        if not scan.candidates:
            self._line(PASS, "nothing to archive — copy, verify and delete skipped")
            self.outcome.result = RESULT_NOTHING
            self._record("copy", PASS)
            self._record("verify", PASS)
            self._record("delete", PASS)
            return self._finish(self._record_run())

        # 6. copy
        self._step("6/9 copy to archive")
        copy_failures = self._copy_all()
        if copy_failures:
            self._line(FAIL, "copy failed for: " + ", ".join(copy_failures))
            self._record("copy", FAIL)
        elif self.dry_run:
            to_copy, already, pending = self._plan_totals()
            self._line(
                SKIP,
                f"dry-run: {to_copy} of {len(self._transfers)} segment(s) to copy "
                f"({already} already present), {pending} byte(s) to {self.dest}",
            )
            self._record("copy", SKIP)
        else:
            self._line(
                PASS,
                f"{len(scan.candidates)} segment(s) in place in {self.dest}"
                + (
                    f" ({self.outcome.files_skipped} already present)"
                    if self.outcome.files_skipped
                    else ""
                ),
            )
            self._record("copy", PASS)

        # 7. verify
        self._step("7/9 verify SHA-256 on both sides")
        mismatches, sidecar_defects = self._verify_all()
        for name in sidecar_defects:
            # Metadata, not data: reported, kept out of the manifest, never deleted
            # from the source, and it must not hold a verified segment hostage.
            self.outcome.stale_sidecars += 1
            self._line(
                SKIP,
                f"{name}: archive copy does not match the source sidecar — not "
                "registered in SHA256SUMS, source sidecar kept",
            )
        if copy_failures or mismatches:
            for name in copy_failures:
                self._line(FAIL, f"{name}: copy failed — source kept")
            for name in mismatches:
                self._line(FAIL, f"{name}: SHA-256 differs between source and archive")
            self._record("verify", FAIL)
            self.outcome.result = (
                RESULT_COPY_FAILED if copy_failures else RESULT_VERIFY_FAILED
            )
            self.outcome.failures = tuple(copy_failures + mismatches)
            self._line(SKIP, "deletion withheld: nothing is ever deleted unverified")
            self._record("delete", SKIP)
            return self._finish(self._record_run())
        if self.dry_run:
            self._line(
                SKIP,
                f"dry-run: would verify {len(scan.candidates)} segment(s) with "
                "SHA-256 on both sides",
            )
            self._record("verify", SKIP)
        else:
            self._line(
                PASS,
                f"{len(scan.candidates)}/{len(scan.candidates)} segment(s) verified "
                f"identical on both sides; {len(self._dest_hashes)} file(s) "
                "registered in the manifest",
            )
            self._record("verify", PASS)

        # 8. delete
        self._step("8/9 delete verified source segments")
        if self.dry_run:
            for candidate in scan.candidates:
                self._detail(f"would delete {candidate.name}")
            freed = self._freed_if_deleted()
            to_copy, already, pending = self._plan_totals()
            self._line(
                SKIP,
                f"dry-run: would delete {len(scan.candidates)} segment(s), freeing "
                f"{freed} byte(s)",
            )
            self._record("delete", SKIP)
            self.outcome.files_moved = len(scan.candidates)
            self.outcome.bytes_moved = pending
            self.outcome.bytes_freed = freed
            self._step("9/9 record")
            self._line(SKIP, f"dry-run: would append to {self.dest / LOG_NAME}")
            self._record("record", SKIP)
            return self._finish(
                EXIT_OK,
                f"✅ DRY RUN complete — {len(scan.candidates)} segment(s), "
                f"{scan.total_bytes} byte(s) would move; nothing changed",
            )

        delete_failures, freed, deleted = self._delete_all()
        self.outcome.files_moved = deleted
        self.outcome.bytes_moved = scan.total_bytes
        self.outcome.bytes_freed = freed
        if delete_failures:
            self._line(FAIL, "could not delete: " + ", ".join(delete_failures))
            self._record("delete", FAIL)
            self.outcome.result = RESULT_DELETE_FAILED
            self.outcome.failures = tuple(delete_failures)
        else:
            self._line(
                PASS,
                f"deleted {deleted} segment(s) and their sidecars, freed {freed} byte(s)",
            )
            self._record("delete", PASS)
            self.outcome.result = RESULT_OK

        # 9. record
        return self._finish(self._record_run())

    # ── step 6: copy ───────────────────────────────────────────────────

    def _dest_path(self, name: str) -> pathlib.Path:
        return self.dest / name

    def _copy_one(self, source: pathlib.Path, target: pathlib.Path) -> None:
        """Copy *source* to *target*, preserving owner/mode/time where possible.

        Raises :class:`OSError` on any copy problem; the caller turns that into a
        ``[FAIL]`` line and withholds every deletion.
        """
        if not self._use_rsync:
            shutil.copy2(str(source), str(target))
            os.chmod(str(target), self.file_mode)
            return
        command = [
            "rsync",
            "--archive",
            "--checksum",
            f"--chmod=F{self.file_mode:o},D{self.dir_mode:o}",
            str(source),
            str(target),
        ]
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=RSYNC_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OSError(f"rsync failed to run: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise OSError(
                f"rsync exited {proc.returncode}"
                + (f": {detail[-1]}" if detail else "")
            )

    def _plan_transfers(self) -> list[str]:
        """Decide, per frozen candidate, what still has to be written.

        The destination comparison happens *here*, before the space guard, for two
        reasons: the guard must size itself from the bytes this run will really
        write (see :class:`Transfer`), and the copy step should not hash the same
        files twice.  Returns the names that could not be planned.
        """
        failures: list[str] = []
        transfers: list[Transfer] = []
        for candidate in self._frozen:
            try:
                digest = sha256_file(candidate.path)
            except OSError as exc:
                self._detail(f"{candidate.name}: cannot read source ({exc})")
                failures.append(candidate.name)
                continue
            self._source_hashes[candidate.name] = digest

            target = self._dest_path(candidate.name)
            copy_segment = True
            if is_regular_file(target):
                try:
                    copy_segment = sha256_file(target) != digest
                except OSError:
                    copy_segment = True  # an unreadable dest copy is overwritten

            copy_sidecar = False
            sidecar_stale = False
            if candidate.sidecar is not None:
                recorded = read_sidecar_digest(candidate.sidecar)
                if recorded and recorded != digest:
                    # The writer's registration does not describe these bytes.  The
                    # segment itself is still verified on both sides before it is
                    # deleted, but a wrong sidecar must not travel into the archive
                    # and must not be deleted: it is the evidence of the defect.
                    sidecar_stale = True
                else:
                    sidecar_target = self._dest_path(candidate.sidecar.name)
                    copy_sidecar = True
                    if is_regular_file(sidecar_target):
                        try:
                            copy_sidecar = (
                                sha256_file(sidecar_target)
                                != sha256_file(candidate.sidecar)
                            )
                        except OSError:
                            copy_sidecar = True

            transfers.append(
                Transfer(
                    candidate=candidate,
                    source_digest=digest,
                    copy_segment=copy_segment,
                    copy_sidecar=copy_sidecar,
                    sidecar_stale=sidecar_stale,
                )
            )
        self._transfers = tuple(transfers)
        return failures

    def _stale_sidecar_line(self, transfer: Transfer) -> None:
        """Report a stale writer registration; counted once per segment."""
        candidate = transfer.candidate
        self.outcome.stale_sidecars += 1
        recorded = (
            read_sidecar_digest(candidate.sidecar) if candidate.sidecar else ""
        )
        self._line(
            SKIP,
            f"{candidate.name}: the .sha256 sidecar records {recorded[:16]}… but the "
            f"segment hashes to {transfer.source_digest[:16]}… — sidecar neither "
            "archived nor deleted (the segment itself is verified on both sides "
            "before it is removed)",
        )

    def _plan_totals(self) -> tuple[int, int, int]:
        """``(segments_to_copy, already_present, bytes_to_write)`` from the plan."""
        to_copy = sum(1 for transfer in self._transfers if transfer.copy_segment)
        pending = sum(transfer.bytes_needed for transfer in self._transfers)
        return to_copy, len(self._transfers) - to_copy, pending

    def _freed_if_deleted(self) -> int:
        """Bytes a real run would free: verified segments plus their usable sidecars."""
        freed = 0
        for transfer in self._transfers:
            freed += transfer.candidate.size
            if transfer.candidate.sidecar is not None and not transfer.sidecar_stale:
                freed += transfer.candidate.sidecar_size
        return freed

    def _copy_all(self) -> list[str]:
        """Copy whatever the plan says is still missing; return failures."""
        failures: list[str] = []
        if self.dry_run:
            # Same plan as a real run: only what is actually missing is "copied",
            # so the numbers an operator plans on cannot overstate the backlog.
            for transfer in self._transfers:
                candidate = transfer.candidate
                if transfer.sidecar_stale:
                    self._stale_sidecar_line(transfer)
                if not transfer.copy_segment:
                    self._detail(
                        f"would skip {candidate.name} — already archived with a "
                        f"matching hash ({candidate.age_days:.2f} day(s) old)"
                    )
                    continue
                self._detail(
                    f"would copy {candidate.name} ({candidate.size} bytes, "
                    f"{candidate.age_days:.2f} day(s) old)"
                    + (
                        " + its .sha256 sidecar"
                        if transfer.copy_sidecar
                        else ""
                    )
                )
            return failures

        self.dest.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(str(self.dest), self.dir_mode)
        except OSError:
            pass

        for transfer in self._transfers:
            candidate = transfer.candidate
            if transfer.sidecar_stale:
                self._stale_sidecar_line(transfer)

            if not transfer.copy_segment:
                self._detail(
                    f"{candidate.name}: already archived with a matching hash — "
                    "not copied again"
                )
                self.outcome.files_skipped += 1
            else:
                try:
                    self._copy_one(candidate.path, self._dest_path(candidate.name))
                except (OSError, RuntimeError) as exc:
                    self._detail(f"{candidate.name}: {exc}")
                    failures.append(candidate.name)
                    continue
                self._detail(f"copied {candidate.name} ({candidate.size} bytes)")

            if transfer.copy_sidecar and candidate.sidecar is not None:
                try:
                    self._copy_one(
                        candidate.sidecar,
                        self._dest_path(candidate.sidecar.name),
                    )
                except (OSError, RuntimeError) as exc:
                    self._detail(f"{candidate.sidecar.name}: {exc}")
                    failures.append(candidate.sidecar.name)
        return failures

    # ── step 7: verify ─────────────────────────────────────────────────

    def _verify_all(self) -> tuple[list[str], list[str]]:
        """Verify every file this run takes responsibility for.

        Returns ``(segment_mismatches, sidecar_defects)``.

        The **segment** is what authorises a delete: its SHA-256 is recomputed on
        the destination and must equal the source digest measured during planning.
        That happens *unconditionally*, including for a segment that was already in
        the archive before this run — otherwise the manifest would silently cover
        only what this particular run had to copy, and a run killed between copying
        and recording would leave the skipped files permanently outside
        ``SHA256SUMS`` while the audit line still said ``result=ok``.

        Sidecars are metadata *about* a segment, so their defects are reported and
        kept out of the manifest instead of withholding a verified segment's
        deletion: a stale registration (the writer's digest does not describe the
        bytes) and an archive copy that differs from its source sidecar are both
        surfaced, never registered, and never deleted from the source.  Every other
        sidecar is hashed and registered even when it did not need copying — they
        are ~100 bytes, and a complete manifest is the point.
        """
        segment_mismatches: list[str] = []
        sidecar_defects: list[str] = []
        if self.dry_run:
            for transfer in self._transfers:
                self._detail(f"would verify {transfer.candidate.name} on both sides")
            return segment_mismatches, sidecar_defects

        for transfer in self._transfers:
            candidate = transfer.candidate
            target = self._dest_path(candidate.name)
            try:
                actual = sha256_file(target)
            except OSError as exc:
                self._detail(f"{candidate.name}: archive copy unreadable ({exc})")
                segment_mismatches.append(candidate.name)
                continue
            if actual != transfer.source_digest:
                segment_mismatches.append(candidate.name)
                continue
            # Registered whether or not this run had to copy it: the manifest
            # describes the archive, not this run's work.
            self._dest_hashes[candidate.name] = actual

            if candidate.sidecar is None or transfer.sidecar_stale:
                continue
            sidecar_target = self._dest_path(candidate.sidecar.name)
            try:
                source_digest = sha256_file(candidate.sidecar)
                dest_digest = sha256_file(sidecar_target)
            except OSError as exc:
                self._detail(f"{candidate.sidecar.name}: unreadable ({exc})")
                sidecar_defects.append(candidate.sidecar.name)
                continue
            if dest_digest != source_digest:
                sidecar_defects.append(candidate.sidecar.name)
                continue
            self._dest_hashes[candidate.sidecar.name] = dest_digest
        return segment_mismatches, sidecar_defects

    # ── step 8: delete ─────────────────────────────────────────────────

    def _delete_all(self) -> tuple[list[str], int, int]:
        """Delete verified files from the frozen list.

        Returns ``(failures, bytes_freed, segments_deleted)``.  The segment is the
        deletion unit: its sidecar goes only after the segment itself is gone, so a
        failed unlink can never strip a live segment of its integrity record.  A
        *stale* sidecar is never deleted — it is the only evidence of the defect
        that made it stale.
        """
        failures: list[str] = []
        freed = 0
        deleted = 0
        source_real = pathlib.Path(os.path.realpath(self.source))
        for transfer in self._transfers:
            candidate = transfer.candidate
            if candidate.name not in self._dest_hashes:
                failures.append(candidate.name)
                continue
            if not self._deletable(candidate.path, source_real):
                self._detail(
                    f"{candidate.name}: no longer a regular file in {self.source} — kept"
                )
                failures.append(candidate.name)
                continue
            try:
                os.unlink(str(candidate.path))
            except OSError as exc:
                self._detail(f"{candidate.name}: unlink failed ({exc})")
                failures.append(candidate.name)
                continue
            freed += candidate.size
            deleted += 1

            if candidate.sidecar is None or transfer.sidecar_stale:
                continue
            if candidate.sidecar.name not in self._dest_hashes:
                # Its archive copy did not verify (see the step 7 [SKIP] line), so
                # the source sidecar is the only trustworthy registration left.
                self._detail(
                    f"{candidate.sidecar.name}: archive copy unverified — source "
                    "sidecar kept"
                )
                continue
            if not self._deletable(candidate.sidecar, source_real):
                self._detail(f"{candidate.sidecar.name}: no longer a regular file — kept")
                failures.append(candidate.sidecar.name)
                continue
            try:
                os.unlink(str(candidate.sidecar))
            except OSError as exc:
                self._detail(f"{candidate.sidecar.name}: unlink failed ({exc})")
                failures.append(candidate.sidecar.name)
                continue
            freed += candidate.sidecar_size
        return failures, freed, deleted

    def _deletable(self, path: pathlib.Path, source_real: pathlib.Path) -> bool:
        """Last check before a delete: a regular file directly in the source dir."""
        if path.is_symlink() or not is_regular_file(path):
            return False
        return os.path.realpath(str(path.parent)) == str(source_real)

    # ── step 9: record ─────────────────────────────────────────────────

    def _record_run(self) -> int:
        """Write the audit line and fold this run's hashes into ``SHA256SUMS``."""
        self._step("9/9 record")
        if self.dry_run:
            self._line(SKIP, "dry-run: nothing recorded")
            self._record("record", SKIP)
            return EXIT_OK
        try:
            self.dest.mkdir(parents=True, exist_ok=True)
            entries = self._update_manifest()
            self._line(PASS, f"{SUMS_NAME}: {entries} entr(ies) in {self.dest}")
            self._record("record", PASS)
        except OSError as exc:
            self._line(FAIL, f"could not write {SUMS_NAME}: {exc}")
            self._record("record", FAIL)
            self.outcome.failures = self.outcome.failures + (f"{SUMS_NAME}: {exc}",)
            if self.outcome.result in (RESULT_OK, RESULT_NOTHING):
                self.outcome.result = RESULT_COPY_FAILED
            return EXIT_FAILURE

        line = (
            f"{utc_stamp()} files={self.outcome.files_moved} "
            f"bytes={self.outcome.bytes_moved} freed={self.outcome.bytes_freed} "
            f"skipped={self.outcome.files_skipped} "
            f"stale_sidecar={self.outcome.stale_sidecars} "
            f"result={self.outcome.result}"
        )
        try:
            self._append_audit(line)
        except OSError as exc:
            self._line(FAIL, f"could not append to {LOG_NAME}: {exc}")
            self._record("audit", FAIL)
            return EXIT_FAILURE
        self._line(PASS, f"{LOG_NAME}: {line}")
        self._record("audit", PASS)
        return self.outcome.exit_code

    def _append_audit(self, line: str) -> None:
        log = self.dest / LOG_NAME
        with open(str(log), "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(str(log), self.file_mode)
        except OSError:
            pass

    def _update_manifest(self) -> int:
        """Merge this run's verified hashes into ``<dest>/SHA256SUMS``.

        Existing entries are preserved — re-hashing 33 GB every hour is not an
        option — but entries whose file is gone are pruned, so the manifest stays
        self-consistent; the result is sorted by name and written atomically.
        """
        manifest = self.dest / SUMS_NAME
        entries: dict[str, str] = {}
        if manifest.is_file():
            text = manifest.read_text(encoding="utf-8", errors="replace")
            for raw in text.splitlines():
                parsed = _parse_sums_line(raw)
                if parsed is not None:
                    entries[parsed[0]] = parsed[1]
        for name in [name for name in entries if not self._dest_path(name).is_file()]:
            del entries[name]
        entries.update(self._dest_hashes)

        body = "".join(f"{entries[name]}  {name}\n" for name in sorted(entries))
        if manifest.is_file() and manifest.read_text(
            encoding="utf-8", errors="replace"
        ) == body:
            # An hourly no-op run must not rewrite (and fsync) a 33 GB manifest
            # entry list that already says exactly this.
            return len(entries)
        tmp = manifest.with_name(f".{SUMS_NAME}.tmp")
        try:
            with open(str(tmp), "w", encoding="utf-8") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(str(tmp), self.file_mode)
            os.replace(str(tmp), str(manifest))
        finally:
            if tmp.exists():
                try:
                    os.unlink(str(tmp))
                except OSError:
                    pass
        return len(entries)

    # ── finish ─────────────────────────────────────────────────────────

    def _refuse(self, reason: str) -> int:
        """Report a safety refusal (exit 2) and stop before writing anything."""
        return self._finish(
            EXIT_REFUSED,
            f"🛑 REFUSED — {reason}. Nothing was copied, deleted or logged.",
        )

    def _finish(self, exit_code: int, verdict: str | None = None) -> int:
        if self.results:
            self._emit("──")
            for name, status in self.results:
                self._emit(f"  {name}: {status}")
        if verdict is not None:
            self._emit(verdict)
        elif exit_code == EXIT_OK:
            self._emit(
                f"✅ archive run complete ({self.outcome.result}): "
                f"{self.outcome.files_moved} segment(s), "
                f"{self.outcome.bytes_freed} byte(s) freed"
                + (
                    f" — {self.outcome.stale_sidecars} stale .sha256 sidecar(s) "
                    "left in the source (see the [SKIP] line)"
                    if self.outcome.stale_sidecars
                    else ""
                )
            )
        elif exit_code == EXIT_FAILURE:
            self._emit(
                "❌ FAILURE — sources kept, read the [FAIL] lines above: "
                + (", ".join(self.outcome.failures) or "storage or verification error")
            )
        if self.json_output:
            print(json.dumps(self.as_json(exit_code), indent=2, sort_keys=True))
        return exit_code

    def as_json(self, exit_code: int) -> dict[str, object]:
        return {
            "exit_code": exit_code,
            "dry_run": self.dry_run,
            "source": str(self.source),
            "dest": str(self.dest),
            "dest_mount": None if self.dest_mount is None else str(self.dest_mount),
            "min_age_days": self.min_age_days,
            "grace_minutes": self.grace_minutes,
            "file_mode": f"{self.file_mode:o}",
            "dir_mode": f"{self.dir_mode:o}",
            "age_gate_days": age_threshold_seconds(
                self.min_age_days, self.grace_minutes
            ) / SECONDS_PER_DAY,
            "result": self.outcome.result,
            "files_frozen": self.outcome.files_frozen,
            "files_moved": self.outcome.files_moved,
            "files_skipped": self.outcome.files_skipped,
            "stale_sidecars": self.outcome.stale_sidecars,
            "bytes_moved": self.outcome.bytes_moved,
            "bytes_freed": self.outcome.bytes_freed,
            "failures": list(self.outcome.failures),
            "steps": {name: status for name, status in self.results},
        }


def _parse_sums_line(line: str) -> tuple[str, str] | None:
    """Parse one ``sha256sum`` line into ``(name, digest)``, or ``None``.

    Bare filenames only: an entry carrying a path separator is dropped, so a
    corrupted or hand-edited manifest can never make this script touch anything
    outside the destination directory.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    parts = stripped.split(None, 1)
    if len(parts) != 2:
        return None
    digest, name = parts[0].lower(), parts[1].strip()
    if name.startswith("*"):
        name = name[1:]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        return None
    if not name or name != os.path.basename(name) or name.startswith("."):
        return None
    return name, digest


# ── CLI ────────────────────────────────────────────────────────────────


def _mode_argument(value: str) -> int:
    """Parse an octal mode (``640``, ``0640`` or ``0o640``) for the mode options."""
    text = value.strip().lower()
    if text.startswith("0o"):
        text = text[2:]
    try:
        mode = int(text, 8)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an octal mode: {value!r}") from None
    if not 0 < mode <= 0o777:
        raise argparse.ArgumentTypeError(
            f"mode must be between 001 and 777 (octal): {value!r}"
        )
    return mode


def _mount_argument(value: str) -> pathlib.Path | None:
    """``--dest-mount`` value: a path, or ``auto`` to derive it from ``--dest``."""
    if value.strip().lower() in ("", "auto", "none"):
        return None
    return pathlib.Path(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Archive rotated Guardian capture segments (*.jsonl.gz) to a verified "
            "external archive, deleting a source file only after both sides hash "
            "identically."
        ),
        epilog=(
            "Exit codes: 0 success or nothing to do, 1 copy/verify/delete failure, "
            "2 refused for safety (target not a mount point, missing source, no "
            "space). The active WAL and media/ are never touched."
        ),
    )
    parser.add_argument(
        "--source",
        type=pathlib.Path,
        default=DEFAULT_SOURCE,
        help=f"capture directory to archive from (default: {DEFAULT_SOURCE})",
    )
    parser.add_argument(
        "--dest",
        type=pathlib.Path,
        default=DEFAULT_DEST,
        help=f"archive directory (default: {DEFAULT_DEST})",
    )
    parser.add_argument(
        "--dest-mount",
        type=_mount_argument,
        default=DEFAULT_DEST_MOUNT,
        metavar="PATH",
        help=(
            "mount point the destination must be on "
            f"(default: {DEFAULT_DEST_MOUNT}); probed with os.path.ismount and "
            "refused when not mounted. 'auto' derives it by walking up from --dest"
        ),
    )
    parser.add_argument(
        "--min-age-days",
        type=float,
        default=DEFAULT_MIN_AGE_DAYS,
        help=(
            "keep segments younger than this on the fast local disk and archive "
            f"only colder ones (default: {DEFAULT_MIN_AGE_DAYS:g} = the retention "
            "policy; a segment must ALSO be past --grace-minutes)"
        ),
    )
    parser.add_argument(
        "--grace-minutes",
        type=float,
        default=DEFAULT_GRACE_MINUTES,
        help=(
            "race margin for a just-finished rotation; the stricter of this and "
            f"--min-age-days wins (default: {DEFAULT_GRACE_MINUTES:g})"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would move; create, copy, delete and log nothing",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print a JSON summary on stdout (progress lines go to stderr)",
    )
    parser.add_argument(
        "--copier",
        choices=("auto", "rsync", "python"),
        default="auto",
        help=(
            "'rsync' uses rsync -a --checksum (the default when rsync exists), "
            "'python' uses shutil.copy2; verification is identical either way"
        ),
    )
    parser.add_argument(
        "--file-mode",
        type=_mode_argument,
        default=FILE_MODE,
        metavar="OCTAL",
        help=(
            "mode for archived files, matching capture.file_mode "
            f"(default: {FILE_MODE:o})"
        ),
    )
    parser.add_argument(
        "--dir-mode",
        type=_mode_argument,
        default=DIR_MODE,
        metavar="OCTAL",
        help=(
            "mode for the archive directory, matching capture.directory_mode "
            f"(default: {DIR_MODE:o})"
        ),
    )
    parser.add_argument(
        "--lock-file",
        type=pathlib.Path,
        default=None,
        help=f"single-instance lock file (default: <dest>/{LOCK_NAME})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    archiver = Archiver(
        source=args.source,
        dest=args.dest,
        dest_mount=args.dest_mount,
        min_age_days=args.min_age_days,
        grace_minutes=args.grace_minutes,
        dry_run=args.dry_run,
        json_output=args.json,
        copier=args.copier,
        lock_path=args.lock_file,
        file_mode=args.file_mode,
        dir_mode=args.dir_mode,
    )
    try:
        return archiver.run()
    except Exception as exc:  # noqa: BLE001 - report, never exit with a bare traceback
        print(f"  [{FAIL}] unexpected error: {exc!r}", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
