#!/usr/bin/env python3
"""Move the media of **already-archived** capture segments into the archive.

**Why this exists (one-off backfill, 2026-11-30).**  ``scripts/archive_capture.py``
archived segments without the media their ``image_media`` references point at, so
the archive holds 1 631 segments whose references resolve against a local
``data/capture`` that is supposed to shed them.  Measured on the real trees:
**11 311 media files / 4.47 GB are referenced only by already-archived segments**
and 10 633 files / 4.42 GB are still referenced by the 168 local segments and must
stay.  Moving the first set takes ``data/capture`` from 16 GB to about 11.5 GB and
makes the archive self-contained.

This is a **separate, explicitly run one-off**: nothing schedules it, and after the
backlog there is nothing left for it to do (the archiver moves media with its
segments from now on).  ``--dry-run`` is off by default so an operator who typed
the command gets the work done, but the run says loudly which mode it is in and
the plan is printed before anything is touched.

**Same safety rules as the archiver, because they are the same risks:**

1. **Target mount.**  ``--archive`` must sit on a dedicated mount (``--archive-mount``,
   default ``/mnt/barracuda2``).  Unmounted, the "archive" is an ordinary directory
   on the tight root filesystem, so the guard refuses (exit 2) before any write —
   and a *deleted* local file in that state would be a data loss, not a nuisance.
2. **Source and archive must exist** and be readable: a typo must not read as
   "nothing to do".
3. **One lock with the archiver** (``fcntl``, non-blocking, ``<archive>/.archive.lock``).
   Both tools copy into ``<archive>/media/`` and delete the local originals, so a
   run of each at the same time mutates one media set — and exactly that
   concurrency is what turned a failed copy into a deleted *verified* copy
   (issue #157).  The lock file is the archiver's own, deliberately: one shared
   resource, one lock, no second mechanism to keep in step.  The archiver still
   skips its hourly iteration when the lock is held (exit 0 — an unattended timer
   must not wedge on a transient condition); this tool **refuses** (exit 2),
   because a one-off an operator typed must never report success for doing
   nothing.
4. **Verify against the reference, never against the copy.**  Every media file is
   hashed and compared with the ``sha256`` its own reference records; a file that
   does not match is left in place, reported as ``[FAIL]``, and the run exits 1.
5. **A file a local segment still references is never deleted.**  The reference set
   of *all* local segments (plus the active WAL, which is uncompressed) is
   computed explicitly, and a member of it is copied into the archive but kept —
   regex-based guessing is not used, and a local file whose references cannot be
   read withholds **every** delete for the run.
6. **Manifest.**  Every verified copy is folded into ``<archive>/SHA256SUMS`` as
   ``media/<name>``, so ``sha256sum -c`` covers the media like the segments.
7. **Audit.**  One line per run in ``<archive>/BACKFILL.log`` (its own log: the
   segments' ``ARCHIVE.log`` keeps describing segment archives).
8. **Never discards a verified copy.**  After a failed copy or a failed
   verification the archive target is removed only when three facts are measured
   *immediately* before the ``unlink``: it is a regular file, its own SHA-256 is
   **not** the digest the reference records, and the local source is still present
   and still hashes to that digest.  Anything else — a target that verifies, a
   vanished or changed source, an unreadable file, an absent target — changes
   nothing and is reported.  A target that verifies is a good copy and, after a
   failed copy, may be the only one left.

**Never touched.**  No segment is copied, moved, rewritten or deleted — this tool
only moves media files and the archive manifest.  No symlink is created anywhere:
the operator rejected symlinks, media moves.

Usage::

    ./venv/bin/python scripts/backfill_archived_media.py --dry-run
    ./venv/bin/python scripts/backfill_archived_media.py
    ./venv/bin/python scripts/backfill_archived_media.py --json

Exit codes: ``0`` success or nothing to do, ``1`` failure (a media file that could
not be verified, copied or deleted), ``2`` refused for safety (archive not on a
mount, missing source/archive, no space, another capture-archive run holds the
lock).  ``--dry-run`` changes nothing at all — no directory, no lock file, no log
line, no manifest.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
from typing import Iterator, Sequence

# ``scripts/`` is not a package: this file reuses the archiver's verified-move
# primitives instead of growing a second, subtly different implementation of the
# same safety rules (path validation, reference parsing, manifest, modes, mount
# guard).  The scripts directory goes first on the path only when it is missing,
# so running ``python scripts/backfill_archived_media.py`` from any directory works.
_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from archive_capture import (
    DIR_MODE,
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_REFUSED,
    FAIL,
    FILE_MODE,
    LOCK_MODE,
    LOCK_NAME,
    MEDIA_SUBDIR,
    PASS,
    SECONDS_PER_DAY,
    SKIP,
    SPACE_MARGIN_BYTES,
    SUMS_NAME,
    InstanceLock,
    MediaReference,
    collect_local_media_references,
    derive_mount_root,
    is_regular_file,
    judge_target_mount,
    probe_lock,
    read_segment_media,
    safe_media_name,
    sha256_file,
    update_manifest,
    utc_stamp,
)

REPO = pathlib.Path(__file__).resolve().parent.parent

DEFAULT_SOURCE = REPO / "data" / "capture"
DEFAULT_ARCHIVE = pathlib.Path("/mnt/barracuda2/guardian-capture-archive")
DEFAULT_ARCHIVE_MOUNT = pathlib.Path("/mnt/barracuda2")

BACKFILL_LOG = "BACKFILL.log"
# ``LOCK_NAME`` is imported from ``archive_capture`` on purpose: it is the
# archiver's own lock file, not a second one.  Both tools copy into
# ``<archive>/media/`` and delete the local originals, so they must not run at the
# same time (issue #157) — and two separate lock files refuse neither of them.

#: What to do with one referenced media file.  ``MOVE`` is the normal outcome;
#: the rest exist so a report can say *why* a file stayed where it is.
MOVE = "move"
KEEP = "keep"
PRESENT = "present"
MISSING = "missing"
FAILED = "failed"

RESULT_OK = "ok"
RESULT_NOTHING = "nothing-to-do"
RESULT_FAILED = "failed"

_RESULT_EXIT = {RESULT_FAILED: EXIT_FAILURE}


# ── The decision (pure: no filesystem access, exhaustively testable) ────


@dataclasses.dataclass(frozen=True)
class Decision:
    """What to do with one referenced media file, and why.

    ``action`` is one of :data:`MOVE`, :data:`KEEP`, :data:`PRESENT`,
    :data:`MISSING`, :data:`FAILED`.  ``keep_local`` is separate from the action
    so a file can be *copied* (the archive needs it) and *kept* (a local segment
    still references it) at the same time.
    """

    reference: MediaReference
    action: str
    reason: str = ""
    copy: bool = True
    keep_local: bool = False

    @property
    def failed(self) -> bool:
        return self.action == FAILED

    @property
    def deleted(self) -> bool:
        """True when this file may be removed from the source tree."""
        return self.action in (MOVE, PRESENT) and not self.keep_local


def classify(
    reference: MediaReference,
    *,
    local_present: bool,
    local_digest: str,
    archive_present: bool,
    archive_digest: str,
    protected: bool,
) -> Decision:
    """Decide one media file's fate from measured facts.

    The order of the checks is the safety design, not an optimisation:

    1. the reference must be trustworthy at all (a record with no digest cannot
       be verified, so nothing is moved on its behalf);
    2. a local file that does not hash to the recorded value is **damaged** — it
       is neither copied nor deleted, and the run fails, because copying it would
       put wrong bytes in the archive and deleting it would destroy the only copy;
    3. an already-archived copy that verifies needs no copy (idempotent rerun),
       but the local copy may still be deleted if nothing else references it;
    4. an already-archived copy that does **not** verify is *repairable* while a
       good local source exists: it is replaced instead of parking the tool in a
       permanent failure state.  Only when there is no local source to restore it
       from is it a failure — a half-written file from an interrupted copy must not
       need a human with ``rm`` to unblock the next run;
    5. a local segment that still references the file makes it ``KEEP``: the
       archive gets its copy, the source keeps its own;
    6. a reference with no local file is ``MISSING``: there is nothing to move and
       nothing to delete, which is information, not a failure.
    """
    if not reference.sha256:
        return Decision(
            reference=reference,
            action=FAILED,
            reason="the reference records no usable sha256, so a copy could not be "
            "verified against it",
            copy=False,
        )
    if local_present and local_digest != reference.sha256:
        return Decision(
            reference=reference,
            action=FAILED,
            reason="the local file does not hash to the value its reference records",
            copy=False,
        )
    # An archived copy that does not hash to the reference is *wrong bytes*, not a
    # reason to give up: while a good local source exists it can be replaced, and a
    # half-written file from an interrupted copy (ENOSPC, a kill) must not park the
    # tool in a permanent failure state that only a human with `rm` can clear.
    repair = archive_present and archive_digest != reference.sha256
    if repair and not (local_present and local_digest == reference.sha256):
        return Decision(
            reference=reference,
            action=FAILED,
            reason="the archived copy does not hash to the recorded value and there "
            "is no local source to restore it from",
            copy=False,
        )
    if not local_present:
        if archive_present:
            return Decision(
                reference=reference,
                action=PRESENT,
                reason="already in the archive, no local file left to move",
                copy=False,
            )
        return Decision(
            reference=reference,
            action=MISSING,
            reason="no local file and no archived copy: nothing to move",
            copy=False,
        )
    if protected:
        return Decision(
            reference=reference,
            action=KEEP,
            reason="a local segment that stays behind references it",
            copy=repair or not archive_present,
            keep_local=True,
        )
    return Decision(
        reference=reference,
        action=PRESENT if (archive_present and not repair) else MOVE,
        reason=(
            "the archived copy does not match the recorded value and will be "
            "replaced"
            if repair
            else ("archived copy verified" if archive_present else "")
        ),
        copy=repair or not archive_present,
    )


# ── The run ────────────────────────────────────────────────────────────


@dataclasses.dataclass
class BackfillOutcome:
    """What one backfill run did, for the audit line and ``--json``."""

    result: str = RESULT_NOTHING
    segments_scanned: int = 0
    segments_unreadable: int = 0
    references: int = 0
    media_moved: int = 0
    media_bytes: int = 0
    media_kept: int = 0
    media_present: int = 0
    media_missing: int = 0
    media_failed: int = 0
    failures: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return _RESULT_EXIT.get(self.result, EXIT_OK)


class Backfill:
    """One backfill run: guards, plan, copy, verify, delete, record."""

    def __init__(
        self,
        *,
        source: pathlib.Path = DEFAULT_SOURCE,
        archive: pathlib.Path = DEFAULT_ARCHIVE,
        archive_mount: pathlib.Path | None = DEFAULT_ARCHIVE_MOUNT,
        dry_run: bool = False,
        json_output: bool = False,
        file_mode: int = FILE_MODE,
        dir_mode: int = DIR_MODE,
        margin_bytes: int = SPACE_MARGIN_BYTES,
        max_age_days: float | None = None,
        is_mount=os.path.ismount,
        free_bytes=None,
        copier: str = "auto",
        lock_path: pathlib.Path | None = None,
    ) -> None:
        self.source = pathlib.Path(source)
        self.archive = pathlib.Path(archive)
        self.archive_mount = (
            None if archive_mount is None else pathlib.Path(archive_mount)
        )
        self.dry_run = bool(dry_run)
        self.json_output = bool(json_output)
        self.file_mode = int(file_mode)
        self.dir_mode = int(dir_mode)
        self.margin_bytes = int(margin_bytes)
        self.max_age_days = None if max_age_days is None else float(max_age_days)
        self.copier = copier
        self.lock_path = (
            pathlib.Path(lock_path) if lock_path else self.archive / LOCK_NAME
        )
        self._is_mount = is_mount
        self._free_bytes_hook = free_bytes

        self.outcome = BackfillOutcome()
        self.results: list[tuple[str, str]] = []
        self._mount_root: pathlib.Path | None = None
        self._decisions: tuple[Decision, ...] = ()
        #: ``media/<name>`` -> digest proven on disk by this run.  The manifest is
        #: built from this, never from the plan: a decision keeps its action even
        #: when its copy failed, so planning is not evidence.
        self._verified_entries: dict[str, str] = {}
        #: Set when the local reference set could not be fully read: then no
        #: delete is provably safe, so none happens (copies still do).
        self._deletes_withheld: str = ""
        self._use_rsync = self.copier == "rsync" or (
            self.copier == "auto" and shutil.which("rsync") is not None
        )

    # ── output ─────────────────────────────────────────────────────────

    def _emit(self, text: str = "") -> None:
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

    def _free_bytes(self) -> int:
        if self._free_bytes_hook is not None:
            return int(self._free_bytes_hook(self.archive))
        probe = pathlib.Path(
            os.path.realpath(self._mount_root if self._mount_root else self.archive)
        )
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return int(shutil.disk_usage(str(probe)).free)

    # ── main flow ──────────────────────────────────────────────────────

    def run(self) -> int:
        self._emit(f"Archived-media backfill: {self.source} → {self.archive}")
        if self.dry_run:
            self._emit(
                "DRY RUN — nothing is copied, deleted, logged or created. "
                "Drop --dry-run to perform the move."
            )
        else:
            self._emit(
                "LIVE RUN — this moves media files out of the capture tree. "
                "Use --dry-run first if you have not reviewed the plan."
            )

        self._step("1/7 archive mount")
        status, message = judge_target_mount(
            self.archive, self.archive_mount, is_mount=self._is_mount
        )
        self._line(status, message)
        self._record("archive-mount", status)
        if status == FAIL:
            return self._refuse("the archive is not on a dedicated mount point")
        self._mount_root = (
            pathlib.Path(os.path.realpath(self.archive_mount))
            if self.archive_mount is not None
            else derive_mount_root(self.archive, is_mount=self._is_mount)
        )

        self._step("2/7 source and archive directories")
        for label, path, recorder in (
            ("source", self.source, "source"),
            ("archive", self.archive, "archive"),
        ):
            if not path.is_dir():
                self._line(FAIL, f"{label} directory {path} does not exist")
                self._record(recorder, FAIL)
                return self._refuse(f"the {label} directory is missing")
            if not os.access(str(path), os.R_OK | os.X_OK):
                self._line(FAIL, f"{label} directory {path} is not readable")
                self._record(recorder, FAIL)
                return self._refuse(f"the {label} directory is unreadable")
            self._line(PASS, f"{label} directory {path} exists")
            self._record(recorder, PASS)

        self._step("3/7 shared lock with the archiver")
        lock = InstanceLock(self.lock_path, LOCK_MODE)
        if self.dry_run:
            if probe_lock(self.lock_path) == "busy":
                self._line(
                    SKIP,
                    f"another capture-archive run holds the lock "
                    f"({self.lock_path}) — no plan is measured against a media set "
                    "that is being changed; rerun when it has finished",
                )
                self._record("lock", SKIP)
                return self._finish(
                    EXIT_OK, "another capture-archive run is active — nothing planned"
                )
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
                # The archiver's lock, taken by both tools: this is a refusal, not a
                # quiet "nothing to do", because an operator's one-off must never
                # look like it ran.  The archiver's side of the same lock is a
                # skip (exit 0) instead — it is on a timer and self-heals.
                self._line(
                    SKIP,
                    f"another capture-archive run holds the lock "
                    f"({self.lock_path}) — the archiver and this backfill share it "
                    "so the media set is never mutated by both at once",
                )
                self._record("lock", SKIP)
                return self._refuse(
                    "another capture-archive run is mutating this archive — "
                    "retry when it has finished"
                )
            self._line(PASS, f"lock acquired ({self.lock_path})")
            self._record("lock", PASS)

        try:
            return self._run_under_lock()
        finally:
            lock.release()

    def _run_under_lock(self) -> int:
        # 4. collect the references of the archived segments
        self._step("4/7 references in the archived segments")
        references, scanned, unreadable = self._collect_archived_references()
        self.outcome.segments_scanned = scanned
        self.outcome.segments_unreadable = len(unreadable)
        self.outcome.references = len(references)
        self._line(
            PASS,
            f"{len(references)} referenced media file(s) across {scanned} archived "
            "segment(s)",
        )
        for name in unreadable:
            # An unreadable archived segment hides its references: its media files
            # simply stay where they are, which is safe but incomplete — say so.
            self._line(
                SKIP,
                f"{name}: not readable ({unreadable[name]}) — its media references "
                "are unknown and stay local",
            )
        if not references:
            self._line(PASS, "nothing to backfill")
            self.outcome.result = RESULT_NOTHING
            self._record("plan", PASS)
            self._record("copy", PASS)
            self._record("delete", PASS)
            return self._finish(self._record_run())

        # 5. the local reference set, then the plan
        self._step("5/7 plan + target free space")
        protected, local_unreadable = self._collect_local_references()
        if local_unreadable:
            self._deletes_withheld = (
                f"{len(local_unreadable)} local file(s) could not be read, so which "
                "media files stay local is unknown"
            )
            self._line(
                FAIL,
                f"{len(local_unreadable)} local file(s) could not be read "
                f"({', '.join(local_unreadable[:3])}"
                + (", …" if len(local_unreadable) > 3 else "")
                + ") — their media references are unknown, so nothing is deleted "
                "in this run",
            )
        self._line(
            PASS,
            f"{len(protected)} media file(s) are still referenced by the local tree "
            "and are never deleted",
        )
        self._decisions = self._build_plan(references, protected)
        self._report_plan()
        pending = sum(
            self._local_size(decision.reference) for decision in self._decisions
            if decision.copy
        )
        needed = pending + self.margin_bytes
        if pending:
            free = self._free_bytes()
            if free < needed:
                self._line(
                    FAIL,
                    f"{free} byte(s) free on the archive, {needed} needed "
                    f"({pending} byte(s) + {self.margin_bytes} margin)",
                )
                self._record("free-space", FAIL)
                return self._refuse("insufficient free space on the archive")
            self._line(PASS, f"{free} byte(s) free, {needed} needed")
        else:
            self._line(PASS, "no media bytes to write — every file is in the archive")
        self._record("plan", PASS)

        if self.outcome.media_failed:
            self._line(
                SKIP,
                f"{self.outcome.media_failed} media file(s) could not be verified — "
                "they are neither copied nor deleted",
            )

        if self.dry_run:
            self._step("6/7 copy + verify (skipped)")
            self._line(SKIP, "dry-run: nothing copied")
            self._record("copy", SKIP)
            self._step("7/7 delete + record (skipped)")
            self._line(
                SKIP,
                f"dry-run: would move {self.outcome.media_moved} media file(s) "
                f"({self.outcome.media_bytes} byte(s)) and keep "
                f"{self.outcome.media_kept}",
            )
            self._record("delete", SKIP)
            self._record("record", SKIP)
            self.outcome.result = (
                RESULT_FAILED if self.outcome.media_failed else RESULT_OK
            )
            return self._finish(
                EXIT_OK,
                f"✅ DRY RUN complete — {self.outcome.media_moved} media file(s) "
                f"({self.outcome.media_bytes} byte(s)) would move into "
                f"{self.archive / MEDIA_SUBDIR}"
                + (
                    f", {self.outcome.media_kept} kept for a local segment"
                    if self.outcome.media_kept
                    else ""
                )
                + (
                    f", {self.outcome.media_missing} missing"
                    if self.outcome.media_missing
                    else ""
                )
                + (
                    f", {self.outcome.media_failed} FAILED"
                    if self.outcome.media_failed
                    else ""
                )
                + "; nothing changed",
            )

        # 6. copy + verify
        self._step("6/7 copy + verify against the reference")
        verified, copy_failures = self._copy_and_verify()
        if copy_failures:
            self._line(FAIL, "copy or verify failed for: " + ", ".join(copy_failures))
            self._record("copy", FAIL)
        else:
            self._line(
                PASS,
                f"{len(verified)} media file(s) verified in "
                f"{self.archive / MEDIA_SUBDIR}",
            )
            self._record("copy", PASS)

        # 7. delete + record
        self._step("7/7 delete + record")
        delete_failures, freed = self._delete_local(verified)
        if delete_failures:
            self._line(FAIL, "could not delete: " + ", ".join(delete_failures))
            self._record("delete", FAIL)
        else:
            self._line(
                PASS,
                f"moved {self.outcome.media_moved} media file(s), freed {freed} "
                f"byte(s) from the capture tree"
                + (
                    f"; {self.outcome.media_kept} kept for a local segment"
                    if self.outcome.media_kept
                    else ""
                ),
            )
            self._record("delete", PASS)

        if copy_failures or delete_failures or self.outcome.media_failed:
            self.outcome.result = RESULT_FAILED
            self.outcome.failures = tuple(
                copy_failures + delete_failures + list(self.outcome.failures)
            )
        else:
            self.outcome.result = RESULT_OK
        return self._finish(self._record_run())

    # ── scanning ───────────────────────────────────────────────────────

    def _archived_segments(self) -> Iterator[pathlib.Path]:
        """Every archived segment this run should look at, in name order.

        ``--max-age-days`` narrows the scan by file mtime, which is useful when a
        large archive should be backfilled in slices rather than one pass; the
        default covers the whole archive because that is the backlog's shape.
        """
        cutoff = (
            None
            if self.max_age_days is None
            else dt.datetime.now().timestamp() - self.max_age_days * SECONDS_PER_DAY
        )
        try:
            entries = sorted(self.archive.iterdir(), key=lambda path: path.name)
        except OSError:
            return
        for path in entries:
            if not path.is_file() or path.is_symlink():
                continue
            if not path.name.endswith(".jsonl.gz"):
                continue
            if cutoff is not None:
                try:
                    if os.lstat(str(path)).st_mtime > cutoff:
                        continue
                except OSError:
                    continue
            yield path

    def _collect_archived_references(
        self,
    ) -> tuple[dict[str, MediaReference], int, dict[str, str]]:
        """Map ``media/<name>`` -> reference for every archived segment."""
        references: dict[str, MediaReference] = {}
        scanned = 0
        unreadable: dict[str, str] = {}
        for path in self._archived_segments():
            refs, problems, error = read_segment_media(path)
            if error:
                unreadable[path.name] = error
                continue
            if problems:
                # A reference this tool cannot trust protects nothing and moves
                # nothing; report it and keep the segment's media in place.
                for problem in problems:
                    unreadable[f"{path.name} ({problem})"] = problem
            scanned += 1
            for reference in refs:
                references.setdefault(reference.archive_name, reference)
        return references, scanned, unreadable

    def _collect_local_references(self) -> tuple[frozenset[str], tuple[str, ...]]:
        """Media names the local tree still references (never deletable)."""
        scan = collect_local_media_references(self.source)
        if scan.unreadable:
            # Unknown references anywhere in the local tree mean no delete is
            # provably safe, so the caller withholds them.
            self.outcome.failures = tuple(
                f"{name}: local file unreadable — no media deleted in this run"
                for name in scan.unreadable
            )
        return scan.names, scan.unreadable

    # ── the plan ───────────────────────────────────────────────────────

    def _local_path(self, reference: MediaReference) -> pathlib.Path:
        return self.source / MEDIA_SUBDIR / reference.name

    def _archive_path(self, reference: MediaReference) -> pathlib.Path:
        return self.archive / MEDIA_SUBDIR / reference.name

    def _local_size(self, reference: MediaReference) -> int:
        try:
            return os.lstat(str(self._local_path(reference))).st_size
        except OSError:
            return 0

    def _digest(self, path: pathlib.Path) -> str:
        try:
            return sha256_file(path)
        except OSError:
            return ""

    def _build_plan(
        self,
        references: dict[str, MediaReference],
        protected: frozenset[str],
    ) -> tuple[Decision, ...]:
        """Measure every referenced file once and classify it."""
        decisions: list[Decision] = []
        for archive_name in sorted(references):
            reference = references[archive_name]
            name = safe_media_name(reference.rel)
            if name is None:
                # Defensive: read_segment_media already refuses an unsafe path.
                decisions.append(
                    Decision(
                        reference=reference,
                        action=FAILED,
                        reason="the recorded path is not a safe name under media/",
                        copy=False,
                    )
                )
                continue
            local = self._local_path(reference)
            archived = self._archive_path(reference)
            local_present = is_regular_file(local)
            archive_present = is_regular_file(archived)
            decisions.append(
                classify(
                    reference,
                    local_present=local_present,
                    local_digest=self._digest(local) if local_present else "",
                    archive_present=archive_present,
                    archive_digest=self._digest(archived) if archive_present else "",
                    protected=name in protected,
                )
            )
        return tuple(decisions)

    def _report_plan(self) -> None:
        """Print and count the plan before anything is touched."""
        for decision in self._decisions:
            reference = decision.reference
            if decision.action == FAILED:
                self.outcome.media_failed += 1
                self._line(
                    FAIL,
                    f"{reference.rel}: {decision.reason} — nothing copied, nothing "
                    "deleted",
                )
                # Named in the closing FAILURE line too: an operator reading only the
                # last line must still learn which file needs attention.
                self.outcome.failures = self.outcome.failures + (
                    f"{reference.rel}: {decision.reason}",
                )
            elif decision.action == MISSING:
                self.outcome.media_missing += 1
                self._line(
                    SKIP,
                    f"{reference.rel}: referenced by an archived segment but absent "
                    "from both trees — nothing to move",
                )
            elif decision.action == KEEP:
                self.outcome.media_kept += 1
                self._line(
                    SKIP,
                    f"{reference.rel}: kept local — {decision.reason} "
                    + (
                        "(its archive copy is verified and registered)"
                        if not decision.copy
                        else "(a copy goes into the archive)"
                    ),
                )
            elif decision.action == PRESENT:
                self.outcome.media_present += 1
                self._detail(f"{reference.rel}: already in the archive, nothing to copy")
            else:
                self.outcome.media_moved += 1
                self.outcome.media_bytes += self._local_size(reference)
                self._detail(
                    f"{'would move' if self.dry_run else 'to move'} "
                    f"{reference.rel} ({self._local_size(reference)} byte(s))"
                )

    # ── copy / verify / delete ─────────────────────────────────────────

    def _copy_one(self, source: pathlib.Path, target: pathlib.Path) -> None:
        """Copy one file preserving mode and times (rsync when available)."""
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
                command, capture_output=True, text=True, check=False, timeout=900
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OSError(f"rsync failed to run: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise OSError(
                f"rsync exited {proc.returncode}"
                + (f": {detail[-1]}" if detail else "")
            )

    def _source_still_verified(self, reference: MediaReference) -> bool:
        """Re-measure the local source: present *and* still the reference bytes?

        Planning hashed it once, but this run is not alone in the tree: the archiver
        moves local media into the archive and deletes it, so "verified at plan
        time" is a fact about the past.  Recomputing the digest here covers both a
        source that vanished and one that changed.
        """
        local = self._local_path(reference)
        if not is_regular_file(local):
            return False
        return self._digest(local) == reference.sha256

    def _discard_unverified(
        self, reference: MediaReference, target: pathlib.Path
    ) -> bool:
        """Remove an archive file **only** when it is proven not to be the reference copy.

        The docstring this replaces promised exactly that and the code did not: it
        unlinked whatever sat at the target after a failed copy or verify.  Those
        two facts disagree when the target is a *good* copy and the copy attempt
        failed for an unrelated reason — and that is not hypothetical, it is the
        archiver running: it copies the local media file into ``<archive>/media/``,
        verifies it and deletes the local source, so the backfill's copy then fails
        with its source gone while the target holds the only copy left (issue #157).

        So three independent facts are measured immediately before the ``unlink``,
        and all three must hold:

        1. the target is a regular file;
        2. its own SHA-256 differs from the digest the reference records — a target
           that matches is good bytes and is never removed;
        3. the local source is still present *and still hashes to the reference*,
           which is what makes the removal lossless: the next run repairs from that
           file.  A vanished (or no-longer-matching) source means the target may be
           the last surviving copy, so it is left alone whatever it holds.

        Returns ``True`` only when a file was actually removed.  Everything else —
        an absent target, an unreadable target, a good target, an unproven source,
        a failed unlink — changes nothing and is reported, never guessed at.
        """
        if not is_regular_file(target):
            return False
        try:
            actual = sha256_file(target)
        except OSError as exc:
            self._line(
                FAIL,
                f"{target.name}: the archive copy cannot be read ({exc}) — kept, "
                "nothing is removed unproven",
            )
            return False
        source_verified = self._source_still_verified(reference)
        if actual == reference.sha256:
            # Good bytes.  Removing them would be the data loss this guard exists
            # for, whichever side of the copy the failure came from.
            if source_verified:
                self._detail(
                    f"{target.name}: the archive copy verifies against the "
                    "reference — kept"
                )
            else:
                self._line(
                    SKIP,
                    f"{target.name}: the archive copy verifies against the "
                    "reference and no matching local source is left — kept, it is "
                    "the only copy",
                )
            return False
        if not source_verified:
            self._line(
                FAIL,
                f"{target.name}: the archive copy does not hash to the reference, "
                "but the local source is gone or no longer matches it, so this may "
                "be the last surviving copy — kept for inspection, the next run "
                "fails on it instead of removing it",
            )
            return False
        try:
            os.unlink(str(target))
        except OSError as exc:
            self._line(
                FAIL,
                f"{target.name}: could not remove the unverified archive copy "
                f"({exc}) — it is replaced on the next run",
            )
            return False
        # Only ever now: a broken target with a proven good source is repair
        # material for the next run, and leaving it would park every later run in
        # FAILED.
        self._detail(
            f"removed the unverified archive copy of {target.name} — the local "
            "source still verifies, so nothing is lost"
        )
        return True

    def _copy_and_verify(self) -> tuple[list[Decision], list[str]]:
        """Copy what the plan says and verify every copy against its reference."""
        media_root = self.archive / MEDIA_SUBDIR
        failures: list[str] = []
        verified: list[Decision] = []
        try:
            media_root.mkdir(parents=True, exist_ok=True)
            os.chmod(str(media_root), self.dir_mode)
        except OSError as exc:
            self._line(FAIL, f"cannot create {media_root}: {exc}")
            return verified, [f"{media_root}: cannot be created"]
        for decision in self._decisions:
            if decision.failed or decision.action in (MISSING,):
                continue
            reference = decision.reference
            target = self._archive_path(reference)
            if decision.copy:
                try:
                    self._copy_one(self._local_path(reference), target)
                except (OSError, RuntimeError) as exc:
                    failures.append(reference.rel)
                    self._line(
                        FAIL,
                        f"{reference.rel}: copy failed ({exc}) — "
                        + (
                            "source kept"
                            if is_regular_file(self._local_path(reference))
                            else "the local source is gone"
                        ),
                    )
                    # A partial file from a failed copy (ENOSPC, a kill) must not be
                    # left behind: the next run would classify it as a broken archive
                    # copy forever.  Dropping it is only safe when the target is
                    # provably not the reference bytes *and* the local source still
                    # is — and after a failed copy the target may instead hold the
                    # only good copy (the archiver moved the source out from under
                    # this run), which is why the decision is measured, not assumed
                    # (issue #157).
                    self._discard_unverified(reference, target)
                    continue
            # Verify the copy against the REFERENCE digest, not against itself.
            actual = self._digest(target)
            if not is_regular_file(target) or actual != reference.sha256:
                failures.append(reference.rel)
                self._line(
                    FAIL,
                    f"{reference.rel}: the archived copy hashes to "
                    f"{actual[:16] or '(unreadable)'}… but the reference records "
                    f"{reference.sha256[:16]}… — source kept",
                )
                self._discard_unverified(reference, target)
                continue
            verified.append(decision)
            # Registered only here, and only now: this is the proof the manifest needs.
            self._verified_entries[reference.archive_name] = reference.sha256
        return verified, failures

    def _delete_local(self, verified: Sequence[Decision]) -> tuple[list[str], int]:
        """Delete only what verified and what no local segment references.

        Withheld entirely when a local file's references could not be read: an
        empty reference set and an unknown one look identical from the outside and
        have opposite consequences, so the copy is kept and reported.
        """
        failures: list[str] = []
        freed = 0
        moved = 0
        if self._deletes_withheld:
            self._line(
                SKIP,
                f"deletion withheld — {self._deletes_withheld}. "
                f"{sum(1 for d in verified if d.deleted)} media file(s) stay local; "
                "their verified archive copies are in place",
            )
            self.outcome.failures = self.outcome.failures + (
                f"deletion withheld: {self._deletes_withheld}",
            )
            self.outcome.media_moved = 0
            self.outcome.media_bytes = 0
            return failures, 0
        media_root_real = pathlib.Path(os.path.realpath(self.source / MEDIA_SUBDIR))
        for decision in verified:
            reference = decision.reference
            if decision.keep_local:
                self._line(
                    SKIP,
                    f"{reference.rel}: kept local — {decision.reason}",
                )
                continue
            local = self._local_path(reference)
            if not is_regular_file(local):
                self._detail(f"{reference.rel}: already gone from the source")
                continue
            if pathlib.Path(os.path.realpath(local.parent)) != media_root_real:
                failures.append(reference.rel)
                self._detail(
                    f"{reference.rel}: not directly inside "
                    f"{self.source / MEDIA_SUBDIR} — kept"
                )
                continue
            size = self._local_size(reference)
            try:
                os.unlink(str(local))
            except OSError as exc:
                failures.append(reference.rel)
                self._detail(f"{reference.rel}: unlink failed ({exc})")
                continue
            freed += size
            moved += 1
        self.outcome.media_moved = moved
        self.outcome.media_bytes = freed
        return failures, freed

    # ── record ─────────────────────────────────────────────────────────

    def _record_run(self) -> int:
        """Fold the verified copies into the manifest and append the audit line."""
        if self.dry_run:
            self._line(SKIP, "dry-run: nothing recorded")
            self._record("audit", SKIP)
            return EXIT_OK
        verdict = RESULT_OK
        if self.outcome.result == RESULT_FAILED or self.outcome.failures:
            verdict = RESULT_FAILED
        self.outcome.result = verdict
        try:
            entries = update_manifest(
                self.archive, self.file_mode, self._verified_entries
            )
            self._line(PASS, f"{SUMS_NAME}: {entries} entr(ies) in {self.archive}")
            self._record("manifest", PASS)
        except OSError as exc:
            self._line(FAIL, f"could not write {SUMS_NAME}: {exc}")
            self._record("manifest", FAIL)
            return EXIT_FAILURE

        line = (
            f"{utc_stamp()} tool=backfill_archived_media "
            f"media_files={self.outcome.media_moved} "
            f"media_bytes={self.outcome.media_bytes} "
            f"media_kept={self.outcome.media_kept} "
            f"media_present={self.outcome.media_present} "
            f"media_missing={self.outcome.media_missing} "
            f"media_failed={self.outcome.media_failed} "
            f"segments={self.outcome.segments_scanned} "
            f"result={self.outcome.result}"
        )
        try:
            self._append_audit(line)
        except OSError as exc:
            self._line(FAIL, f"could not append to {BACKFILL_LOG}: {exc}")
            self._record("audit", FAIL)
            return EXIT_FAILURE
        self._line(PASS, f"{BACKFILL_LOG}: {line}")
        self._record("audit", PASS)
        return self.outcome.exit_code

    def _append_audit(self, line: str) -> None:
        log = self.archive / BACKFILL_LOG
        with open(str(log), "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(str(log), self.file_mode)
        except OSError:
            pass

    # ── finish ─────────────────────────────────────────────────────────

    def _refuse(self, reason: str) -> int:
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
                f"✅ backfill complete ({self.outcome.result}): "
                f"{self.outcome.media_moved} media file(s), "
                f"{self.outcome.media_bytes} byte(s) moved"
                + (
                    f" — {self.outcome.media_kept} kept for a local segment"
                    if self.outcome.media_kept
                    else ""
                )
            )
        elif exit_code == EXIT_FAILURE:
            self._emit(
                "❌ FAILURE — nothing unverified was deleted: "
                + (", ".join(self.outcome.failures) or "storage or verification error")
            )
        if self.json_output:
            print(json.dumps(self.as_json(exit_code), indent=2, sort_keys=True))
        return exit_code

    def as_json(self, exit_code: int) -> dict[str, object]:
        return {
            "exit_code": exit_code,
            "tool": "backfill_archived_media",
            "dry_run": self.dry_run,
            "source": str(self.source),
            "archive": str(self.archive),
            "archive_mount": None
            if self.archive_mount is None
            else str(self.archive_mount),
            "file_mode": f"{self.file_mode:o}",
            "dir_mode": f"{self.dir_mode:o}",
            "result": self.outcome.result,
            "segments_scanned": self.outcome.segments_scanned,
            "segments_unreadable": self.outcome.segments_unreadable,
            "references": self.outcome.references,
            "media_moved": self.outcome.media_moved,
            "media_bytes": self.outcome.media_bytes,
            "media_kept": self.outcome.media_kept,
            "media_present": self.outcome.media_present,
            "media_missing": self.outcome.media_missing,
            "media_failed": self.outcome.media_failed,
            "failures": list(self.outcome.failures),
            "steps": {name: status for name, status in self.results},
        }


# ── CLI ────────────────────────────────────────────────────────────────


def _mode_argument(value: str) -> int:
    """Parse an octal mode (``640``, ``0640`` or ``0o640``)."""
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
    if value.strip().lower() in ("", "auto", "none"):
        return None
    return pathlib.Path(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "One-off backfill: move the media files referenced by ALREADY "
            "ARCHIVED capture segments into <archive>/media/, verifying each "
            "against the sha256 its own reference records and never deleting a "
            "file a local segment still references."
        ),
        epilog=(
            "Exit codes: 0 success or nothing to do, 1 a media file could not be "
            "verified/copied/deleted, 2 refused for safety (archive not on a mount "
            "point, missing source or archive, no space). This tool never moves, "
            "rewrites or deletes a segment. --dry-run is off by default: pass it to "
            "see the plan without changing anything."
        ),
    )
    parser.add_argument(
        "--source",
        type=pathlib.Path,
        default=DEFAULT_SOURCE,
        help=f"local capture directory holding media/ (default: {DEFAULT_SOURCE})",
    )
    parser.add_argument(
        "--archive",
        type=pathlib.Path,
        default=DEFAULT_ARCHIVE,
        help=f"archive directory with the archived segments (default: {DEFAULT_ARCHIVE})",
    )
    parser.add_argument(
        "--archive-mount",
        type=_mount_argument,
        default=DEFAULT_ARCHIVE_MOUNT,
        metavar="PATH",
        help=(
            "mount point the archive must be on "
            f"(default: {DEFAULT_ARCHIVE_MOUNT}); 'auto' derives it by walking up "
            "from --archive"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "print the plan and change nothing — no copy, no delete, no manifest, "
            "no log, no lock file (off by default: this is a one-off backfill)"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print a JSON summary on stdout (progress lines go to stderr)",
    )
    parser.add_argument(
        "--max-age-days",
        type=float,
        default=None,
        metavar="DAYS",
        help=(
            "only consider archived segments older than this (default: none — the "
            "backfill is meant to cover the whole archive)"
        ),
    )
    parser.add_argument(
        "--file-mode",
        type=_mode_argument,
        default=FILE_MODE,
        metavar="OCTAL",
        help=f"mode for archived media files (default: {FILE_MODE:o})",
    )
    parser.add_argument(
        "--dir-mode",
        type=_mode_argument,
        default=DIR_MODE,
        metavar="OCTAL",
        help=f"mode for <archive>/media (default: {DIR_MODE:o})",
    )
    parser.add_argument(
        "--lock-file",
        type=pathlib.Path,
        default=None,
        help=(
            "lock file (default: "
            f"<archive>/{LOCK_NAME} — the archiver's own, taken by both tools so "
            "the two never mutate the media set at the same time)"
        ),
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    backfill = Backfill(
        source=args.source,
        archive=args.archive,
        archive_mount=args.archive_mount,
        dry_run=args.dry_run,
        json_output=args.json,
        file_mode=args.file_mode,
        dir_mode=args.dir_mode,
        max_age_days=args.max_age_days,
        copier=args.copier,
        lock_path=args.lock_file,
    )
    try:
        return backfill.run()
    except Exception as exc:  # noqa: BLE001 - report, never exit with a bare traceback
        print(f"  [{FAIL}] unexpected error: {exc!r}", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())