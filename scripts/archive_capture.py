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
3. **Single instance, shared with the backfill.**  An ``fcntl`` lock,
   non-blocking: two concurrent runs would interleave a copy and a delete over the
   same file — and so would a run of ``scripts/backfill_archived_media.py``, which
   moves the same media out of the same tree.  Both tools take **this one** lock
   file, so only one of them mutates the media set at a time; a run that finds it
   held skips this iteration (exit 0) rather than refusing, because an hourly timer
   must not turn a transient condition into a wedged unit.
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

   The margin follows the same logic (:func:`required_margin`): it exists to
   absorb a *partially written* copy, so a plan with nothing pending writes
   nothing and demands no headroom at all.  A kill between the copy and the
   delete step plus an archive filesystem that has since drifted below the
   margin would otherwise refuse every hourly run while the already-verified
   sources sit there undeleted — the same wedge, reachable only via the margin.
6. **Copy** with ``rsync -a --checksum --chmod=F640,D750`` (or a ``shutil``
   copy when rsync is unavailable): owners, modes and times preserved, so the
   archive is a faithful mirror of the capture tree.
7. **Verify** every candidate with SHA-256 **on both sides**.  A single mismatch
   keeps every source file, deletes nothing, and exits 1 naming the files.
8. **Delete** only files that verified, only from the frozen list, re-checking
   that each path is still a regular file directly inside the source directory.
9. **Record** the run in ``<dest>/ARCHIVE.log`` and fold this run's hashes into
   ``<dest>/SHA256SUMS`` (kept sorted and pruned of entries whose file is gone).

   The audit line never mixes populations: ``files=``/``bytes=`` are what this
   run actually moved (segments and their sidecars, deleted after the archive
   copy verified), ``scanned=`` is the whole frozen candidate list it looked at,
   and ``freed=`` is ``bytes=`` plus ``media_bytes=``.  A run that withholds
   candidates therefore reports ``bytes=0`` with a non-zero ``scanned=`` — the
   scan total was reported as "moved" until issue #170.

**Media travels with its segment (operator decision, 2026-11-30).**  A capture
segment is not self-contained: image payloads live in ``media/`` and the event
carries a reference (``{"type": "image_media", "image_media": {"path":
"media/<name>", "sha256": "<hex>", ...}}``).  Archiving the segment alone left the
archive with references into a tree that no longer held the bytes, and the
measured tree had **11 311 media files / 4.47 GB referenced only by segments that
were already archived**.  Each frozen segment is now parsed, every referenced file
is copied to ``<dest>/media/<name>`` (the same relative layout, so
``image_media.path`` resolves against the archive root), verified against **the
sha256 the reference itself records**, registered in ``SHA256SUMS`` as
``media/<name>``, and deleted from the source only when **no remaining local
segment references it** — the reference set of the segments that stay local is
computed, not assumed, because a re-sent image can legitimately produce a shared
reference.  No symlinks: media moves.  ``--no-media`` restores segments-only
archiving.

**Deletion happens only when *every* frozen candidate copied and verified**: a
partial archive is a bug report, not a partial delete.  A **media** defect is
finer-grained on purpose: it keeps the one segment that references it local (that
segment is still replayable there, and the pair stays inspectable as a pair),
continues with every other segment — an unattended hourly job that stops archiving
everything over one damaged file is the wedge this script exists to avoid — and
exits 1 with ``result=media-failed`` so the operator sees it.  A reference whose
file is already gone is *not* a defect: there is nothing to move and nothing to
delete, so it is reported as ``[SKIP]`` and the segment still archives.

**Never touched.**  The active WAL, ``*.tmp`` leftovers (the writer's startup sweep
owns those), and anything outside the source directory.  ``media/`` is entered only
for a file a frozen segment references: no directory walk, no unreferenced file.
The one exception is the opt-in below: ``--remove-orphan-media`` lists ``media/``
one level deep to find the files only the *archive* names, and then only to
compare their bytes with the archive's own record.
A segment's ``.sha256`` sidecar travels with it (copied, verified, removed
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

**Orphaned media: an opt-in, recorded removal (issue #175).**  The media rule
above is the reason retention stalled at **zero**: a frozen segment whose file
does not hash to its reference is kept local, and the 41 local segments older
than the retention gate each reference at least one file from the pre-#169
overwritten set.  Measured 2026-12-04/05 on the real trees: of 12 530 archived
media names, **5 171** files on disk match **no** archived reference recorded for
their name, **6 140** match some reference, 1 219 names have no local file, and no
archived media name is referenced by a local segment.  The 5 171 are orphaned
bytes: no archived record describes them under that name, so they cannot ever
serve as evidence for the segment that lists them.  Operator decision 2026-12-04:
delete them — not with ``rm``, as a recorded tool behaviour.

``--remove-orphan-media`` is **off by default**; without it this script behaves
exactly as it did before.  With it, **both** populations of orphaned bytes are
planned, judged and removed by the same code:

* a file a **frozen segment** names but whose digest matches the reference (the
  41 blocked segments above — the removal unblocks them in the same run);
* a file **only the archive names** (the 5 171): no local segment mentions it,
  and the archive's own record names it but describes other bytes.  The
  frozen-candidate path never sees these files, so they are collected by listing
  ``media/`` one level deep and comparing them with the archive's record.  That
  population does not depend on any segment of the run, so it is swept even when
  there is nothing to archive.  Comparing costs one digest measurement per file
  whose name the archive records and that no local segment mentions: the
  archive's record holds the digests it *expects*, and condition 2 is about the
  bytes on disk, so there is nothing cheaper that is still an answer.

A file is removed only when **all three** facts are measured:

1. it is a regular file directly under ``media/`` (never a symlink, never a
   path that resolves elsewhere);
2. its own digest matches **no** archived reference for that name — the union
   of the references recorded by the archive's own segments (an index, see
   below), the ``SHA256SUMS`` entries under ``media/``, and the digest of any
   file at that name in ``<archive>/media/``;
3. no local segment references it — for the frozen-candidate population: no
   segment that **stays local**; for the archive-only population: no segment at
   all, which is what makes it that population.

Anything else keeps the file **and, for a file a frozen segment names, its
segment** local and says why.  A file whose bytes match *some* archived
reference is never removed: those are the bytes a backfill can still move, and
deleting them is the #157 loss class.  Removal of a frozen-candidate file happens
only after the segments that reference it are verified in the archive (step 7)
and deleted, so this run archives them too.  A segment whose own ``unlink``
failed is still on disk, so the run's fresh reference scan protects its media
again; a failed orphan ``unlink`` is recorded as failed (the log gets a second
line saying so) and leaves the bytes where they are.  Every removal — either
population — is re-measured immediately before the ``unlink``: a file whose bytes
changed, or that a segment which appeared mid-run now names, is kept.

**The archive's own reference index.**  Answering condition 2 needs every digest
the archive records for a name, and the archive's segments are gzip: there is no
random access.  ``<archive>/MEDIA_REF_INDEX.json`` records, per archived segment,
the references it carries (name -> digest), plus the segments it covers (size and
mtime).  It is built by one full pass over the archive the first time a run needs
it (measured ~35 min over the 2026-12-05 archive), topped up incrementally for
segments a later run archived, and only ever *adds* digests — a stale entry keeps
a file, never removes one.  An archived segment the scan cannot read leaves its
references unknown, so **no** file is removed in that run; the reason is printed
with the segment names.  The operator resolves exactly that doubt by naming the
segment with ``--accept-unreadable-archive-segment``: the acceptance is stored in
the index for that exact ``(size, mtime_ns)`` (a changed segment is doubt again,
and a quarantined one is no longer in the archive's record), so it is one
decision, not a flag in the timer.  Without the opt-in the index is neither read
nor written.

**Every removal is recorded, once, before the unlink.**  One line per file is
appended to ``<archive>/ORPHAN-MEDIA.log``, fsynced together with the directory
entry that names it, and printed by the run; a removal can never outlive its
record::

    orphan-media-removed name=req_7_1_<sha>.png measured=<sha256>
        expected=<sha256>,<sha256> archived=<sha256>|none
        segments=<segment>,<segment> size=12345

``measured=`` is the digest on disk, ``expected=`` the digest(s) the frozen
segment(s) in ``segments=`` recorded for that name (the reason it blocked),
``archived=`` every digest the archive records for it (``none`` when it records
none — ``measured`` is never among them, that is condition 2), and ``size=`` the
bytes freed.  An archive-only removal has no frozen segment to name, so its
``expected=`` and ``segments=`` read ``none`` and ``archived=`` carries the
evidence that was failed — the archive's own references for that name.
``--dry-run`` prints the same list with ``orphan-media-would-remove`` and writes
nothing.  The audit line counts them
(``orphans_removed=``/``orphan_bytes=``/``orphans_kept=``) and so does ``--json``;
``freed=`` includes their bytes, so with the opt-in
``freed == bytes + media_bytes + orphan_bytes``.  The bytes are **gone**: no
recycle bin, no copy in the archive (the archive never accepts a payload that
disagrees with its reference), no way back.

**Idempotent.**  A file already in the destination with a matching hash is
skipped, not copied again; re-running after a completed run is a no-op that
appends exactly one ``result=nothing-to-do`` audit line.

**One known, harmless gap.**  Segments are deleted before their media, so a run
interrupted *between* those two passes leaves a verified archive copy in place and
a now-unreferenced media file in the source.  That is not corruption and not a
dangling reference — the archive is complete — it is only unreclaimed space, and a
rerun leaves it too (nothing references the file any more).  The one-off
``scripts/backfill_archived_media.py`` reclaims exactly this, because it walks the
archived segments' references instead of the local ones.

Usage::

    ./venv/bin/python scripts/archive_capture.py --dry-run
    ./venv/bin/python scripts/archive_capture.py
    ./venv/bin/python scripts/archive_capture.py --json

    # the opt-in, off by default: remove orphaned media (issue #175), recorded
    ./venv/bin/python scripts/archive_capture.py --remove-orphan-media --dry-run
    ./venv/bin/python scripts/archive_capture.py --remove-orphan-media

Exit codes: ``0`` success or nothing to do, ``1`` failure (copy, verify or
delete), ``2`` refused for safety (unmounted target, missing source, no space).
``--dry-run`` changes nothing at all — no directory, no lock file, no log line.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import errno
import fcntl
import gzip
import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import zlib
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, BinaryIO, Callable, Collection, Iterator, Sequence, TextIO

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

#: The media tree (``app/capture/media.py``).  Image payloads are stored
#: out-of-band beneath ``<capture root>/media/`` and referenced from the WAL
#: events as ``{"type": "image_media", "image_media": {"path": "media/<name>",
#: "sha256": "<hex>", ...}}``, so a segment and the files it references are one
#: archive unit: moving the segment without them leaves an archive whose
#: references point into a tree that no longer has the bytes.
MEDIA_SUBDIR = "media"
MEDIA_REF_TYPE = "image_media"
MEDIA_REF_KEY = "image_media"
#: Byte marker every reference necessarily carries in its serialized JSON (the
#: producer's own ``"type": "image_media"`` literal).  It gates the expensive
#: JSON parse: the overwhelming majority of segments contain no image at all, so
#: a plain substring scan over the decompressed stream answers "nothing here"
#: without parsing a line.  :func:`read_segment_media` stays authoritative.
MEDIA_MARKER = b"image_media"
MEDIA_REF_MARKER = "image_media"
#: Suffixes of the local files that can carry a reference and therefore protect
#: a media file from deletion: rotated segments and the *active* WAL (which is
#: uncompressed and also references media).
LOCAL_REF_SUFFIXES = (SEGMENT_SUFFIX, ".jsonl")
#: A media file name is ``<request_id>_<idx>_<sha256><ext>`` since issue #169 —
#: a *content address*, so two different payloads can never share a path.  Names
#: written before #169 are ``<request_id>_<idx><ext>`` and must keep resolving
#: (the archive holds 1 691 such segments), so **nothing here parses the shape**:
#: a name is validated structurally, as one component directly under ``media/``.
#: The allowlist is deliberately narrow: a name ends up in a ``SHA256SUMS`` line
#: and is joined to a directory path, so whitespace, a separator or a leading dot
#: is refused rather than sanitised — a sanitised name could collide with a
#: different real file.  Both formats fit it (a UUID, digits, ``_`` and hex).
MEDIA_NAME_MAX_LEN = 200
_MEDIA_NAME_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789._+-"
)
_HEX_DIGITS = frozenset("0123456789abcdef")

#: Everything a truncated or corrupt gzip stream can raise.  ``zlib.error`` is the
#: one that matters: it is **not** an ``OSError``, so a bare ``except OSError``
#: around a segment read lets a damaged stream escape as a crash.  The archive of
#: 2026-11-30 held exactly one such segment (see ``docs/HANDOFF.md``), which is why
#: every decompression in this script goes through :data:`GZIP_ERRORS`.
GZIP_ERRORS = (OSError, EOFError, ValueError, zlib.error)

#: Modes the capture tree uses for its artefacts (``CaptureConfig.file_mode`` /
#: ``directory_mode``), applied to the archive so both sides look the same. They
#: are overridable (``--file-mode``/``--dir-mode``) because an installation may
#: configure different ones.
FILE_MODE = 0o640
DIR_MODE = 0o750
#: The single-instance lock file carries no data and nobody but its owner ever
#: opens it, so it does not follow the archive modes.
LOCK_MODE = 0o600

#: Headroom demanded on the target beyond the bytes being transferred.  It is only
#: ever demanded when bytes are actually transferred: see :func:`required_margin`.
SPACE_MARGIN_BYTES = 1 << 30  # 1 GiB

HASH_CHUNK = 1 << 20
GZIP_MAGIC = b"\x1f\x8b"
RSYNC_TIMEOUT_S = 900.0

LOG_NAME = "ARCHIVE.log"
SUMS_NAME = "SHA256SUMS"
#: The one lock of the capture-archive pair.  Both tools that copy into
#: ``<archive>/media/`` and delete the local originals take it — this archiver and
#: ``scripts/backfill_archived_media.py`` — so the media set is never mutated by
#: both at once.  Two separate lock files refused neither of them, and that is how
#: a concurrent run could delete the verified copy the other had just made
#: (issue #157): one resource, one lock.
LOCK_NAME = ".archive.lock"

#: The archive's own record of the media references its archived segments carry
#: (``MEDIA_REF_INDEX.json``): the only way to answer "does any archived record
#: describe these bytes under this name" without decompressing 31 GB of segments
#: on every run.  Its first build is one full pass; later runs top it up with the
#: segments that were archived since.  It lives in the archive because it
#: describes the archive, and it is only read or written with
#: ``--remove-orphan-media`` — a default run leaves the archive untouched.
MEDIA_REF_INDEX_NAME = "MEDIA_REF_INDEX.json"
#: Version 2 added ``provenance``: the removal record has to name the archived
#: segment (or the manifest) that recorded each digest it failed, and a version-1
#: index cannot answer that.  Mismatch means one full re-read, never a guess.
MEDIA_REF_INDEX_VERSION = 2

#: The one-line-per-file record of orphan-media removals (issue #175).  It is
#: append-only, fsynced — the file **and** the directory entry that names it —
#: **before** the ``unlink``, and an operator sees it without a tool: the removal
#: is irreversible, so the record is the safety net.
ORPHAN_LOG_NAME = "ORPHAN-MEDIA.log"
ORPHAN_REMOVED = "orphan-media-removed"
ORPHAN_WOULD_REMOVE = "orphan-media-would-remove"
#: A record whose ``unlink`` failed: the line above claims a removal, this one says
#: it did not happen (and why), so the log never quietly over-reports a delete.
ORPHAN_REMOVE_FAILED = "orphan-media-remove-failed"

#: ``ARCHIVE.log`` result tokens (one audit line per run, after the guards).
RESULT_OK = "ok"
RESULT_NOTHING = "nothing-to-do"
RESULT_COPY_FAILED = "copy-failed"
RESULT_VERIFY_FAILED = "verify-failed"
RESULT_DELETE_FAILED = "delete-failed"
#: A media reference could not be archived (unsafe path, digest mismatch, copy or
#: verify failure).  Distinct from the segment results on purpose: a media defect
#: keeps one segment local, it never blocks the other segments, and it must not be
#: reported as a clean run.
RESULT_MEDIA_FAILED = "media-failed"

_RESULT_EXIT = {
    RESULT_COPY_FAILED: EXIT_FAILURE,
    RESULT_VERIFY_FAILED: EXIT_FAILURE,
    RESULT_DELETE_FAILED: EXIT_FAILURE,
    RESULT_MEDIA_FAILED: EXIT_FAILURE,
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


@dataclasses.dataclass(frozen=True)
class PathState:
    """What an inspection established about one path — and never a fourth answer.

    ``absent`` is a fact about the filesystem; ``error`` is the *absence of a
    fact*.  ``os.path.exists()``, ``os.path.lexists()``, ``Path.exists()``,
    ``Path.is_file()`` and :func:`is_regular_file` all answer ``False`` for both.
    That is harmless while the answer only decides what to copy or skip, and it is
    how a removal ends up resting on evidence nobody could read: an archived
    record, an archive copy or a local segment that could not be inspected reads
    as "not there", and only "there" protects the last copy of a payload.

    So a removal decision asks :func:`inspect_path`, keeps the file on
    ``unreadable``, and proceeds only on ``absent`` — the rule the manifest, the
    archive media target and the archive directory now share.
    """

    info: os.stat_result | None = None
    absent: bool = False
    error: str = ""

    @property
    def unreadable(self) -> bool:
        """True when the path exists as a question, but could not be inspected."""
        return self.info is None and not self.absent

    @property
    def regular(self) -> bool:
        """True for a present regular file (``lstat``: a symlink is not one)."""
        return self.info is not None and stat.S_ISREG(self.info.st_mode)


def inspect_path(path: pathlib.Path) -> PathState:
    """``lstat`` *path* without following a link and without swallowing the error.

    ``FileNotFoundError`` is the only established absence; every other ``OSError``
    is doubt.  This is the shape the manifest reader needed first, then the archive
    media target, and now every place where "is there evidence here?" decides
    whether bytes may be deleted — one implementation, so the answer cannot drift
    per call site.
    """
    try:
        return PathState(info=os.lstat(str(path)))
    except FileNotFoundError:
        return PathState(absent=True)
    except OSError as exc:
        return PathState(error=str(exc))


def is_regular_file(path: pathlib.Path) -> bool:
    """True for a regular file that is not a symlink (``lstat``, no follow).

    Its ``False`` covers absence *and* an inspection failure, so it may answer
    "copy, skip or refuse" but never "delete": a removal must use
    :func:`inspect_path`.
    """
    return inspect_path(path).regular


def _is_within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    """True when *child* is *parent* or lives below it (both already resolved)."""
    return child == parent or parent in child.parents


def fsync_directory(path: pathlib.Path) -> None:
    """Make the *entries* of *path* itself durable; raise ``OSError`` on failure.

    ``fsync`` on a file covers its contents, never the directory entry that names
    it, so a record created for the first time can disappear in a power loss while
    the removal it describes survives.  Opening the directory and fsyncing that
    descriptor is the way to pin the entry; the caller must treat a failure here as
    a failure to record, because a removal may not outlive its record.
    """
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def required_margin(pending: int, margin_bytes: int = SPACE_MARGIN_BYTES) -> int:
    """Headroom to demand beyond *pending*, the bytes this run still has to write.

    The margin exists to absorb a **partially written copy**, so it only exists
    while something is being written.  ``pending == 0`` is the state a run is
    killed into after the copy step and before the delete step: every segment is
    already in the archive, the rerun has nothing to write, and demanding a margin
    it cannot use refuses that rerun with exit 2 forever — the wedge this script
    exists to avoid, reachable only through the margin (issue #153).  So a
    zero-write plan demands no headroom at all, while every non-empty plan keeps
    the original, equally strict rule ``pending + margin``.

    Sibling note: ``scripts/backfill_archived_media.py`` already skips its guard
    when nothing is pending; the archiver was the one that did not.
    """
    written = max(0, int(pending))
    return 0 if written == 0 else max(0, int(margin_bytes))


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


# ── Media: the payload a segment references ────────────────────────────
#
# A capture segment is not self-contained.  An image arrives as a content block,
# ``app/capture/media.py`` writes the bytes to ``<capture root>/media/<name>`` and
# replaces the block with a reference that carries the file's SHA-256.  Archiving
# the segment alone therefore leaves the archive with references into a tree that
# no longer holds the bytes (and the measured tree had 11 311 such files, 4.47 GB,
# referenced only by segments that were already archived).  Media moves with its
# segment, into the same relative layout (``<archive>/media/<name>``), so
# ``image_media.path`` resolves against the archive root instead of ``data/capture``.
#
# Two safety properties this section exists for:
#
# * a copy is verified against the **reference digest the segment carries**, not
#   against the copy itself — an independent check that the right bytes travelled;
# * a source media file is deleted only when **no remaining local segment**
#   references it.  That set is computed from the segments that stay local, never
#   assumed: the trees are disjoint today, but the same image sent twice would
#   produce a shared reference and deleting it would break a local segment.


@dataclasses.dataclass(frozen=True)
class MediaReference:
    """One ``image_media`` reference: a path relative to the capture root.

    ``sha256`` is the producer's digest of the bytes (see
    ``app.capture.media._write_media_file``).  It is the authority a copy is
    checked against, which is why a reference without a usable digest is a
    problem rather than something to work around.
    """

    rel: str
    sha256: str
    size_bytes: int = 0

    @property
    def name(self) -> str:
        """The bare file name (``<request_id>_<idx>_<sha256><ext>``).

        Pre-#169 names are ``<request_id>_<idx><ext>``; the name is opaque here
        (it is keyed, joined and hashed, never parsed), so both keep working.
        """
        return self.rel.split("/", 1)[1]

    @property
    def archive_name(self) -> str:
        """The archive- and manifest-relative name (``media/<name>``)."""
        return f"{MEDIA_SUBDIR}/{self.name}"


def is_hex_digest(value: object) -> bool:
    """True for a 64-character lowercase hex SHA-256."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in _HEX_DIGITS for char in value)
    )


def safe_media_name(rel: object) -> str | None:
    """Return the basename of a safe ``media/<name>`` reference, or ``None``.

    The reference is resolved by whoever reads the capture tree, so it must be
    exactly one component below ``media/``: not absolute, no ``.``/``..``, no
    nested directory, no backslash, no NUL, no whitespace (a manifest line would
    otherwise become unparsable).  A rejected name is refused, never repaired.
    """
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    parts = rel.split("/")
    if len(parts) != 2 or parts[0] != MEDIA_SUBDIR:
        return None
    name = parts[1]
    if not name or len(name) > MEDIA_NAME_MAX_LEN or name.startswith("."):
        return None
    if "\\" in name or name != os.path.basename(name):
        return None
    if any(char not in _MEDIA_NAME_CHARS for char in name):
        return None
    return name


def iter_media_references(event: object) -> Iterator[dict[str, Any]]:
    """Yield every ``image_media`` payload in a parsed capture event.

    Walks arbitrary JSON instead of a fixed path: the reference sits inside the
    request ``messages`` today, but a reader that hard-codes that position breaks
    silently the day the shape changes — and "no reference found" is exactly the
    answer that would let a delete proceed.  A payload the producer wrote with an
    ``error`` marker (no ``path``) references no file and is skipped.
    """
    stack: list[Any] = [event]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("type") == MEDIA_REF_TYPE:
                payload = node.get(MEDIA_REF_KEY)
                if isinstance(payload, dict) and "path" in payload:
                    yield payload
                    # The payload's own values are scalars; not worth descending
                    # into, and a second visit would duplicate the reference.
                    continue
            # Reversed so the stack pops them back into document order.
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))


def segment_mentions_media(path: pathlib.Path) -> bool | None:
    """Does *path* contain a media reference at all?  ``None`` when unreadable.

    A streaming substring scan over the decompressed bytes, with a one-marker
    overlap so a literal split across two chunks is still found.  ``False`` is
    trustworthy: a reference is impossible without the ``image_media`` literal in
    the JSON text, which is what the producer serializes (pinned against the real
    producer in the tests).
    """
    carry = b""
    try:
        with open_segment_bytes(path) as handle:
            while True:
                chunk = handle.read(HASH_CHUNK)
                if not chunk:
                    return False
                if MEDIA_MARKER in carry + chunk:
                    return True
                carry = chunk[-(len(MEDIA_MARKER) - 1) :]
    except GZIP_ERRORS:
        return None


@contextlib.contextmanager
def open_segment_bytes(path: pathlib.Path) -> Iterator[BinaryIO]:
    """Open a capture file for reading, decompressing it only when it is gzipped.

    The rotated segments are ``.jsonl.gz``, but the **active** WAL
    (``guardian_capture_current.jsonl``) is plain JSONL — and it references media
    too.  Treating every local file as gzip would make the one file that is
    certainly live unreadable, which would withhold all media deletion forever.
    """
    if path.name.endswith(".gz"):
        with gzip.open(str(path), "rb") as handle:
            yield handle
        return
    with open(str(path), "rb") as handle:
        yield handle


@contextlib.contextmanager
def open_segment_text(path: pathlib.Path) -> Iterator[TextIO]:
    """The text-mode counterpart of :func:`open_segment_bytes`."""
    if path.name.endswith(".gz"):
        with gzip.open(str(path), "rt", encoding="utf-8", errors="replace") as handle:
            yield handle
        return
    with open(str(path), "rt", encoding="utf-8", errors="replace") as handle:
        yield handle


@dataclasses.dataclass(frozen=True)
class MediaReferenceProblem:
    """One reason a recorded reference cannot be trusted, with the name it names.

    ``name`` is the media file name the problem is about, or ``""`` when the
    problem is the record itself (an unparsable line, a path that is not a plain
    file under ``media/``).  The archive reference index keeps a *named* problem as
    an opaque entry: a file with that name is then never removed, because the
    archive holds a record that may describe it and cannot be compared with it
    (issue #175's "any doubt" rule).
    """

    name: str
    reason: str

    def format(self) -> str:
        """The human-readable form (the strings :func:`read_segment_media` returns)."""
        if not self.name:
            return self.reason
        return f"{MEDIA_SUBDIR}/{self.name}: {self.reason}"


def read_segment_references(
    path: pathlib.Path,
) -> tuple[
    tuple[MediaReference, ...],
    tuple[MediaReferenceProblem, ...],
    dict[str, tuple[str, ...]],
    str,
]:
    """Read one gzip JSONL segment: references, problems, all name digests, error.

    Returns ``(references, problems, digests, error)``.  ``references`` carries one
    reference per name (the first, as the plan has always used); ``digests`` maps
    every name to **every** usable digest the segment records for it, including
    repeats later in the file.  That second map exists for the archive reference
    index: "this name was recorded with these bytes" must not depend on which
    occurrence came first, or a file could be removed while a record in the same
    segment still describes it.

    ``error`` is ``""`` when the whole segment was parsed; a problem makes its
    segment stay local — moving it while leaving unverifiable bytes behind is the
    failure mode this guards.
    """
    references: list[MediaReference] = []
    problems: list[MediaReferenceProblem] = []
    digests: dict[str, list[str]] = {}
    seen: set[str] = set()
    try:
        with open_segment_text(path) as handle:
            for line in handle:
                if MEDIA_REF_MARKER not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    problems.append(
                        MediaReferenceProblem(
                            "", "a line carrying an image_media marker is not valid JSON"
                        )
                    )
                    continue
                for payload in iter_media_references(event):
                    name = safe_media_name(payload.get("path"))
                    if name is None:
                        problems.append(
                            MediaReferenceProblem(
                                "",
                                f"unsafe media path {payload.get('path')!r} "
                                "(not a plain file directly under media/)",
                            )
                        )
                        continue
                    digest = payload.get("sha256")
                    normalised = digest.lower() if isinstance(digest, str) else ""
                    if not is_hex_digest(normalised):
                        normalised = ""
                    else:
                        digests.setdefault(name, []).append(normalised)
                    # An unusable record of a name is doubt even when an earlier
                    # record of the same name carried a digest: the archive refers
                    # to these bytes and no comparison can be made.  This is
                    # recorded before ``seen`` skips the repeat, because ``seen``
                    # exists to keep the *copy* path at one reference per name, not
                    # to silence the doubt.
                    if not normalised:
                        problems.append(
                            MediaReferenceProblem(
                                name,
                                "the reference carries no usable sha256, so the copy "
                                "could not be verified against it",
                            )
                        )
                    if name in seen:
                        continue
                    seen.add(name)
                    recorded_size = payload.get("size_bytes")
                    references.append(
                        MediaReference(
                            rel=f"{MEDIA_SUBDIR}/{name}",
                            sha256=normalised,
                            size_bytes=recorded_size
                            if isinstance(recorded_size, int)
                            else 0,
                        )
                    )
    except GZIP_ERRORS as exc:
        return (
            tuple(references),
            tuple(problems),
            {name: tuple(values) for name, values in digests.items()},
            f"{type(exc).__name__}: {exc}",
        )
    return (
        tuple(references),
        tuple(problems),
        {name: tuple(values) for name, values in digests.items()},
        "",
    )


def read_segment_media(
    path: pathlib.Path,
) -> tuple[tuple[MediaReference, ...], tuple[str, ...], str]:
    """Read every media reference out of one gzip JSONL segment.

    Returns ``(references, problems, error)``: ``error`` is ``""`` when the whole
    segment was parsed, ``problems`` are per-reference reasons the reference
    cannot be trusted (an unsafe path, no usable digest).  A reference that
    cannot be trusted makes its segment stay local — moving the segment while
    leaving unverifiable bytes behind is the failure mode this guards.
    """
    references, problems, _digests, error = read_segment_references(path)
    return references, tuple(problem.format() for problem in problems), error


@dataclasses.dataclass(frozen=True)
class MediaScan:
    """The media names referenced by the segments that stay local."""

    names: frozenset[str] = frozenset()
    #: Every media name a staying segment *mentions*, including a record whose
    #: digest is unusable.  A name is a reason to keep the file even when its
    #: bytes cannot be compared, so the archive-only sweep filters on this
    #: stricter set: "no local segment references it" has to mean no local
    #: segment names it at all, not just no comparable record of it.
    mentioned: frozenset[str] = frozenset()
    #: Segments that really contributed references (not merely scanned).
    segments: int = 0
    #: Local files whose reference set could not be read.  Their references are
    #: unknown, so no media file may be deleted while one exists.
    unreadable: tuple[str, ...] = ()
    #: Local segments carrying a record that names no file (an unparsable line,
    #: a path outside ``media/``).  Which media files they reference is unknown,
    #: which is doubt for the same reason an unreadable segment is: the file on
    #: disk may be exactly the one that record describes.
    unnamed: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class _LocalSegmentScan:
    """One local segment's parsed references, cached under its version stamp."""

    stamp: tuple[int, int]
    names: frozenset[str] = frozenset()
    mentioned: frozenset[str] = frozenset()
    unreadable: bool = False
    unnamed: bool = False


class LocalReferenceCache:
    """The media references of the segments that stay local, read incrementally.

    The plan establishes this set once, before any write; step 8 must establish it
    again immediately before **every** unlink, because a run takes minutes and a
    segment that rotates in while an earlier file is hashed or its removal record
    is fsynced names a file that is still in the plan (review finding "Stale
    protections").  Re-reading every segment per removal would decompress the whole
    source tree once per file, so each segment's parsed references are cached under
    its ``(size, mtime_ns)`` stamp: a refresh costs one directory pass plus the
    segments that are new or changed, and never the ones already read.

    The answer is exactly what one full pass over the current directory state
    yields: a segment that is gone no longer protects anything, an unreadable one
    and a record that names no file both stay doubt, and a name a segment mentions
    is protected even when the digest it recorded cannot be compared.
    """

    def __init__(self, source: pathlib.Path) -> None:
        self._source = source
        self._scans: dict[str, _LocalSegmentScan] = {}

    def refresh(self, *, excluded: Collection[pathlib.Path] = ()) -> MediaScan:
        """Scan the source directory again; only new or changed segments are read."""
        excluded_paths = {str(path) for path in excluded}
        names: set[str] = set()
        mentioned: set[str] = set()
        segments = 0
        unreadable: list[str] = []
        unnamed: list[str] = []
        seen: dict[str, _LocalSegmentScan] = {}
        try:
            with os.scandir(self._source) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink() or not entry.is_file(
                            follow_symlinks=False
                        ):
                            continue
                    except OSError:
                        # A rotation race can drop an entry between ``scandir`` and
                        # this check: a segment that is provably gone cannot protect
                        # anything.  Every other failure leaves its kind *unknown*,
                        # and skipping it would drop its references out of the set
                        # that protects media — so that is doubt, and doubt withholds
                        # the media deletes.
                        if inspect_path(pathlib.Path(entry.path)).absent:
                            continue
                        unreadable.append(entry.name)
                        continue
                    if entry.name.startswith("."):
                        continue
                    if not entry.name.endswith(LOCAL_REF_SUFFIXES):
                        continue
                    path = pathlib.Path(entry.path)
                    if str(path) in excluded_paths:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        # Its version cannot be established, so a cached scan may be
                        # stale; re-reading is the only honest answer, and a failed
                        # inspection is doubt rather than an empty reference set.
                        if inspect_path(path).absent:
                            continue
                        unreadable.append(entry.name)
                        continue
                    stamp = (info.st_size, info.st_mtime_ns)
                    cached = self._scans.get(entry.name)
                    if cached is not None and cached.stamp == stamp:
                        scan = cached
                    else:
                        scan = self._read(path, stamp)
                    seen[entry.name] = scan
                    if scan.unreadable:
                        unreadable.append(entry.name)
                        continue
                    if scan.names:
                        segments += 1
                    names.update(scan.names)
                    mentioned.update(scan.mentioned)
                    if scan.unnamed:
                        unnamed.append(entry.name)
        except OSError:
            # An unreadable source directory was already refused by the source
            # guard; reaching here means it vanished mid-run.
            unreadable.append(str(self._source))
        # A segment that vanished — or whose version could not be established and
        # was reported as doubt — no longer answers for anything, so its cache
        # entry must not survive this refresh.
        self._scans = seen
        return MediaScan(
            names=frozenset(names),
            mentioned=frozenset(mentioned),
            segments=segments,
            unreadable=tuple(unreadable),
            unnamed=tuple(unnamed),
        )

    @staticmethod
    def _read(path: pathlib.Path, stamp: tuple[int, int]) -> _LocalSegmentScan:
        """Read one segment once, into the shape a refresh merges."""
        mentions = segment_mentions_media(path)
        if mentions is None:
            return _LocalSegmentScan(stamp=stamp, unreadable=True)
        if not mentions:
            return _LocalSegmentScan(stamp=stamp)
        references, problems, _digests, error = read_segment_references(path)
        if error:
            return _LocalSegmentScan(stamp=stamp, unreadable=True)
        return _LocalSegmentScan(
            stamp=stamp,
            names=frozenset(reference.name for reference in references),
            mentioned=frozenset(
                [reference.name for reference in references]
                + [problem.name for problem in problems if problem.name]
            ),
            unnamed=any(not problem.name for problem in problems),
        )


def collect_local_media_references(
    source: pathlib.Path,
    *,
    excluded: Collection[pathlib.Path] = (),
    cache: LocalReferenceCache | None = None,
) -> MediaScan:
    """Collect the media files referenced by every segment that stays local.

    *exclude* holds the segments this run is archiving.  Everything else in the
    source directory that can carry a reference counts as local and protects its
    media: the young segments inside the retention window, a segment the age gate
    or gzip check rejected, and the active WAL — which is uncompressed and does
    reference media.  Directories are never entered, so ``media/`` is not scanned
    (it holds no references, only bytes).

    An unreadable local file is named in :attr:`MediaScan.unreadable` rather than
    silently contributing an empty set: "this segment references nothing" and "I
    could not read this segment" are opposite answers with opposite consequences.
    A record that names no file is reported the same way in
    :attr:`MediaScan.unnamed`, and a *named* record with an unusable digest still
    contributes its name through :attr:`MediaScan.mentioned`.

    ``cache`` is for a caller that asks this question repeatedly — the removal
    loop, once per file, immediately before each unlink — so it pays only for the
    segments that changed since its previous answer.  Without one, every call is a
    full pass.
    """
    return (cache if cache is not None else LocalReferenceCache(source)).refresh(
        excluded=excluded
    )


@dataclasses.dataclass(frozen=True)
class UnreferencedMedia:
    """Local media files no local segment references, and what could not be read."""

    #: ``name -> size`` for every regular file directly under ``media/`` that the
    #: caller's reference set does not mention.
    files: dict[str, int] = dataclasses.field(default_factory=dict)
    #: Directory entries whose kind or size could not be established.  Each one
    #: may be a regular file the archive describes, so the sweep is incomplete
    #: while one exists — and an incomplete sweep is reported, never skipped.
    unreadable: tuple[str, ...] = ()
    #: Non-empty when the media directory itself could not be inspected or
    #: listed: then the population is unknown, which is doubt about every file.
    error: str = ""


def collect_unreferenced_media(
    source: pathlib.Path, *, referenced: Collection[str]
) -> UnreferencedMedia:
    """List ``media/`` one level deep and keep the files *referenced* does not name.

    This is where the archive-only population starts.  Until this finding the
    orphan plan was filled only while processing a frozen candidate, so a file
    that only the *archive* names — measured 2026-12-08: 5 171 of 12 530 archived
    names — could never enter it.  The same name-level rule as the media copy path
    applies: a file whose name any local segment mentions is not this population.
    A symlink, a directory and a nested path are never candidates (condition 1),
    and neither is an entry whose kind or size could not be inspected — that one
    is reported instead.
    """
    media_dir = source / MEDIA_SUBDIR
    probe = inspect_path(media_dir)
    if probe.absent:
        return UnreferencedMedia()
    if probe.unreadable:
        return UnreferencedMedia(
            error=f"{media_dir} cannot be inspected ({probe.error})"
        )
    files: dict[str, int] = {}
    unreadable: list[str] = []
    try:
        with os.scandir(media_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    if inspect_path(pathlib.Path(entry.path)).absent:
                        continue
                    unreadable.append(entry.name)
                    continue
                name = safe_media_name(f"{MEDIA_SUBDIR}/{entry.name}")
                if name is None or name in referenced:
                    continue
                files[name] = size
    except OSError as exc:
        return UnreferencedMedia(error=f"{media_dir} cannot be listed ({exc})")
    return UnreferencedMedia(files=files, unreadable=tuple(unreadable))


@dataclasses.dataclass(frozen=True)
class MediaTransfer:
    """One distinct media file a run takes responsibility for.

    Keyed by file name because that is what the reference names: two frozen
    segments can reference the same file (a re-sent image with the same request
    id), and it must then be copied and deleted exactly once.
    """

    reference: MediaReference
    source_path: pathlib.Path
    #: Size of the file on disk (the reference's ``size_bytes`` is a claim).
    size: int
    source_digest: str = ""
    copy: bool = True
    #: A remaining local segment also references this file: it may be archived,
    #: never deleted from the source.
    protected: bool = False

    @property
    def name(self) -> str:
        return self.reference.name

    @property
    def archive_name(self) -> str:
        return self.reference.archive_name

    @property
    def bytes_needed(self) -> int:
        return self.size if self.copy else 0


# ── The archive's own record of media references ───────────────────────
#
# Removing a file that no local segment references still needs one more fact:
# does the **archive** record these bytes under this name?  If it does, they are
# the bytes a backfill can still move, and deleting them is the #157 loss class;
# if it does not, the payload is orphaned and can never serve as evidence for the
# segment that lists it (issue #175).
#
# The archive's segments are gzip, so there is no seeking: answering that
# question for every archived segment means one full decompression pass (measured
# ~35 minutes over the 2026-12-05 archive, 1703 segments / 31 GB).  The index
# caches the answer, is built once on first use, topped up with the segments each
# later run archives, and only ever *adds* a digest — a stale entry keeps a file,
# never removes one.  ``SHA256SUMS`` media entries and the digest of a file under
# ``<archive>/media/`` are unioned in as well: every source of "the archive
# describes these bytes" makes a removal less likely, never more.


def archived_segments(
    archive: pathlib.Path, max_age_days: float | None = None
) -> Iterator[pathlib.Path]:
    """Every archived ``*.jsonl.gz`` segment directly in *archive*, by name.

    ``max_age_days`` narrows the pass by mtime, which is what the backfill uses to
    work in slices; the archiver covers the whole archive because its answer must
    be complete.  Symlinks and the writer's active names are never included.
    """
    cutoff = (
        None
        if max_age_days is None
        else dt.datetime.now().timestamp() - float(max_age_days) * SECONDS_PER_DAY
    )
    try:
        entries = sorted(archive.iterdir(), key=lambda path: path.name)
    except OSError:
        return
    for path in entries:
        if not is_segment_name(path.name) or not is_regular_file(path):
            continue
        if cutoff is not None:
            try:
                if os.lstat(str(path)).st_mtime > cutoff:
                    continue
            except OSError:
                continue
        yield path


def archive_segment_inventory(
    archive: pathlib.Path,
) -> dict[str, tuple[int, int]] | None:
    """Archived segment name -> ``(size, mtime_ns)``, the index's coverage claim.

    Read in one directory pass.  ``None`` means the directory could not be listed
    **or** a segment in it could not be inspected: "there are no archived
    segments", "I could not look" and "I could not look at one of them" are
    opposite answers to "no segment describes these bytes", and only a complete
    inventory may ever authorise a removal.  A segment is re-scanned
    when this stamp changes, so an archive copy that was replaced cannot leave
    stale references behind unnoticed; a segment that vanished leaves its entries
    behind, which only makes the index more conservative.
    """
    inventory: dict[str, tuple[int, int]] = {}
    try:
        with os.scandir(archive) as entries:
            for entry in entries:
                if not is_segment_name(entry.name):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    # A segment that could not be inspected is a segment whose
                    # references are unknown: dropping it would turn "I could not
                    # look" into "it records nothing", which authorises a removal.
                    return None
                inventory[entry.name] = (info.st_size, info.st_mtime_ns)
    except OSError:
        return None
    return inventory


@dataclasses.dataclass
class ArchiveMediaIndex:
    """What the archive's segments record about media names, and its coverage.

    ``segments`` claims which archived segments were read and at which stamp;
    ``opaque`` names files whose recorded reference carries no usable digest (so
    "does the archive describe these bytes" cannot be answered); ``unreadable`` maps
    a segment that could not be fully read to its error — its references are
    unknown, which is doubt, not an empty answer.

    ``provenance`` is what makes a removal record honest: per media name, per
    digest, the archived segments that recorded it.  Without it the record of a
    file only the *archive* names had ``segments=none`` while archived segments
    were exactly the evidence that authorised the removal (review finding "Missing
    provenance").  The manifest's own rows are added at read time, naming
    ``SHA256SUMS`` as their origin.

    It is also the **only** store of that evidence.  ``references`` — the
    ``name -> digests`` view this index has always exposed — is derived from it, so
    the two cannot name different (name, digest) pairs even for a writer that adds
    one: :meth:`record_reference` is the single mutator, and it writes the digest
    and its origin in one move.  That matters beyond tidiness: the loader rejects an
    index whose two maps disagree, so a reference written without its origin did not
    merely lose an audit field — it invalidated the cache, and the next run paid the
    full archive decompression again (review finding "Invalidated index").
    """

    segments: dict[str, tuple[int, int]] = dataclasses.field(default_factory=dict)
    #: media name -> digest -> the archived segments that recorded it.
    provenance: dict[str, dict[str, set[str]]] = dataclasses.field(
        default_factory=dict
    )
    opaque: dict[str, str] = dataclasses.field(default_factory=dict)
    unreadable: dict[str, str] = dataclasses.field(default_factory=dict)
    #: ``segment -> (size, mtime_ns)`` the operator explicitly accepted as
    #: unreadable.  The doubt is per file version, so a changed segment is doubt
    #: again; an archived segment that has vanished (quarantined) is no longer in
    #: the inventory and stops being doubt at all.
    accepted: dict[str, tuple[int, int]] = dataclasses.field(default_factory=dict)

    @property
    def references(self) -> Mapping[str, frozenset[str]]:
        """``media name -> every digest``, derived from :attr:`provenance`.

        Read-only on purpose.  The evidence lives once, so there is no second map a
        writer could forget to update — an assignment to this view raises instead of
        leaving the index unusable for the next run.
        """
        return MappingProxyType(
            {name: frozenset(by_digest) for name, by_digest in self.provenance.items()}
        )

    def record_reference(self, name: str, digest: str, origin: str) -> bool:
        """Record one ``(name, digest)`` pair and the archived segment naming it.

        The one mutator for the archive's evidence: the reference follows from
        :attr:`provenance`, so the two are always written together.  *origin* is the
        archived segment that recorded the digest — the record a removal cites — and
        every argument is validated against what the loader accepts, so a bad value
        fails here instead of invalidating the index for a later run.

        Returns ``True`` when this added an origin the pair did not have yet.
        """
        if safe_media_name(f"{MEDIA_SUBDIR}/{name}") is None:
            raise ValueError(f"not a safe media name: {name!r}")
        normalised = digest.lower() if isinstance(digest, str) else ""
        if not is_hex_digest(normalised):
            raise ValueError(f"not a usable SHA-256 digest: {digest!r}")
        if not is_segment_name(origin):
            raise ValueError(f"not an archived segment name: {origin!r}")
        origins = self.provenance.setdefault(name, {}).setdefault(normalised, set())
        before = len(origins)
        origins.add(origin)
        return len(origins) != before


def load_archive_media_index(path: pathlib.Path) -> ArchiveMediaIndex | None:
    """Read ``MEDIA_REF_INDEX.json``; ``None`` when it is missing or unusable.

    A corrupt, truncated or unexpected index is treated as absent, not repaired:
    the caller then does the one full pass, which is slow but cannot be wrong.
    A reference list is only accepted when **every** value in it is a usable
    digest: filtering the invalid ones out would silently shrink the evidence the
    archive is known to describe, and the matching segment stamps would keep the
    archive from ever being read again.

    ``provenance`` is validated against ``references`` for the same reason: the
    two must name exactly the same (name, digest) pairs, or the index is rejected
    and rebuilt instead of letting a removal record cite an origin that is not in
    the evidence (or lose the origin of a digest that is).  The pairs are stored
    once (``provenance``) and ``references`` is derived from them, so a writer
    cannot create that disagreement in the first place; the check stays because
    rejecting a hand-edited or truncated file is not optional.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != MEDIA_REF_INDEX_VERSION:
        return None
    raw_segments = data.get("segments")
    raw_references = data.get("references")
    if not isinstance(raw_segments, dict) or not isinstance(raw_references, dict):
        return None
    index = ArchiveMediaIndex()
    for name, stamp in raw_segments.items():
        if not isinstance(name, str) or not is_segment_name(name):
            return None
        if (
            not isinstance(stamp, list)
            or len(stamp) != 2
            or not all(isinstance(value, int) for value in stamp)
        ):
            return None
        index.segments[name] = (int(stamp[0]), int(stamp[1]))
    references: dict[str, set[str]] = {}
    for name, values in raw_references.items():
        if not isinstance(name, str) or safe_media_name(f"{MEDIA_SUBDIR}/{name}") is None:
            return None
        # A reference list is either usable as a whole or not usable at all: an
        # invalid value is not dropped from it (that would leave a name with a
        # smaller evidence set than the archive really describes, and a matching
        # stamp would stop the archive from ever being re-read), it rejects the
        # index, so the caller rebuilds it from the segments.
        if (
            not isinstance(values, list)
            or not values
            or not all(
                isinstance(value, str) and is_hex_digest(value.lower())
                for value in values
            )
        ):
            return None
        references[name] = {value.lower() for value in values}
    raw_provenance = data.get("provenance")
    if not isinstance(raw_provenance, dict):
        # Missing provenance is an unusable index, not an index without origins:
        # the removal record must name the segment that recorded each digest, and a
        # version-1 cache cannot say.  One full re-read rebuilds it.
        return None
    for name, by_digest in raw_provenance.items():
        if not isinstance(name, str) or safe_media_name(f"{MEDIA_SUBDIR}/{name}") is None:
            return None
        if not isinstance(by_digest, dict) or not by_digest:
            return None
        origins: dict[str, set[str]] = {}
        for digest, segments in by_digest.items():
            if not isinstance(digest, str) or not is_hex_digest(digest.lower()):
                return None
            if (
                not isinstance(segments, list)
                or not segments
                or not all(
                    isinstance(segment, str) and is_segment_name(segment)
                    for segment in segments
                )
            ):
                return None
            origins[digest.lower()] = {str(segment) for segment in segments}
        index.provenance[name] = origins
    # The two maps describe the same evidence.  An index that disagrees with itself
    # would let a record name an origin the reference does not have, or lose the
    # origin of a digest it does have — so it is unusable as a whole.
    if set(index.provenance) != set(references):
        return None
    for name, digests in index.provenance.items():
        if set(digests) != references[name]:
            return None
    for key, target in (("opaque", index.opaque), ("unreadable", index.unreadable)):
        raw = data.get(key, {})
        if not isinstance(raw, dict) or not all(
            isinstance(name, str) and isinstance(reason, str)
            for name, reason in raw.items()
        ):
            return None
        target.update({str(name): str(reason) for name, reason in raw.items()})
    raw_accepted = data.get("accepted_unreadable", {})
    if not isinstance(raw_accepted, dict):
        return None
    for name, stamp in raw_accepted.items():
        if not isinstance(name, str) or not is_segment_name(name):
            return None
        if (
            not isinstance(stamp, list)
            or len(stamp) != 2
            or not all(isinstance(value, int) for value in stamp)
        ):
            return None
        index.accepted[name] = (int(stamp[0]), int(stamp[1]))
    return index


def write_archive_media_index(
    path: pathlib.Path, index: ArchiveMediaIndex, file_mode: int
) -> None:
    """Write the index atomically; an unchanged index is not rewritten."""
    body = (
        json.dumps(
            {
                "version": MEDIA_REF_INDEX_VERSION,
                "segments": {
                    name: [size, mtime_ns]
                    for name, (size, mtime_ns) in sorted(index.segments.items())
                },
                "references": {
                    name: sorted(values)
                    for name, values in sorted(index.references.items())
                },
                "provenance": {
                    name: {
                        digest: sorted(segments)
                        for digest, segments in sorted(by_digest.items())
                    }
                    for name, by_digest in sorted(index.provenance.items())
                },
                "opaque": dict(sorted(index.opaque.items())),
                "unreadable": dict(sorted(index.unreadable.items())),
                "accepted_unreadable": {
                    name: [size, mtime_ns]
                    for name, (size, mtime_ns) in sorted(index.accepted.items())
                },
            },
            indent=1,
        )
        + "\n"
    )
    try:
        if path.read_text(encoding="utf-8") == body:
            return
    except (OSError, ValueError):
        # A cache that cannot be read *or decoded* is unusable, so there is nothing
        # to compare: the rebuilt index has to replace it, and a decoding failure
        # escaping here would abort the run instead of doing that.
        pass
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with open(str(tmp), "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(tmp), file_mode)
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            try:
                os.unlink(str(tmp))
            except OSError:
                pass


def scan_archive_media_index(
    archive: pathlib.Path,
    inventory: dict[str, tuple[int, int]],
    *,
    base: ArchiveMediaIndex | None = None,
) -> ArchiveMediaIndex:
    """Read every archived segment not covered by *base* and merge its references.

    This is the one expensive pass: it decompresses the archive, and it walks
    *inventory* itself — the population this answer is over — rather than listing
    the directory again.  A segment whose body cannot be read, or which carries a
    reference problem that names no file (an unparsable line, an unsafe path), is
    recorded in ``unreadable`` — its references are unknown, so the caller removes
    nothing — and whatever references were decoded before the error are still
    merged.  A name whose reference carries no usable digest is recorded as
    ``opaque``, for the same reason, whether or not another segment records a
    usable digest for that name, and whether or not it is the first reference to
    that name in its own segment.
    """
    index = ArchiveMediaIndex()
    if base is not None:
        index.segments = dict(base.segments)
        index.provenance = {
            name: {digest: set(segments) for digest, segments in by_digest.items()}
            for name, by_digest in base.provenance.items()
        }
        index.opaque = dict(base.opaque)
        index.unreadable = dict(base.unreadable)
        index.accepted = dict(base.accepted)
    for segment_name in sorted(inventory):
        stamp = inventory[segment_name]
        if index.segments.get(segment_name) == stamp:
            continue
        # The inventory is the population this answer is over, so it is also the
        # list to read: a second directory pass here could fail and silently leave
        # every inventoried segment unread — references unknown, but not recorded
        # as doubt, which is exactly the answer that authorises a removal.
        path = archive / segment_name
        _references, problems, digests, error = read_segment_references(path)
        for name, values in digests.items():
            for digest in values:
                # The record of a removal must name the record it failed; this is
                # where that origin is learned, per digest, from the segment itself.
                index.record_reference(name, digest, segment_name)
        for problem in problems:
            # A *named* problem is doubt about that name's bytes even when another
            # segment records a usable digest for it: the unusable record may still
            # describe the file on disk and cannot be compared with it.
            if problem.name:
                index.opaque.setdefault(problem.name, problem.reason)
        unnamed = tuple(problem.format() for problem in problems if not problem.name)
        # An unparsable line or an unsafe path leaves the segment's whole reference
        # set unknown — the opposite of the empty answer that authorises a removal.
        if error or unnamed:
            index.unreadable[segment_name] = error or "; ".join(unnamed)
        else:
            index.unreadable.pop(segment_name, None)
        index.segments[segment_name] = stamp
    return index


def manifest_media_digests(
    archive: pathlib.Path,
) -> tuple[dict[str, frozenset[str]] | None, str]:
    """``media/<name>`` -> digest(s) from the archive's own ``SHA256SUMS``.

    A union source for "the archive describes these bytes": the manifest is where
    every verified media copy is registered, and a stale line (whose file is gone)
    still records that those bytes once travelled to the archive.

    Returns ``(digests, "")`` for a manifest that was read, and ``(None, reason)``
    for one that exists but cannot be read *or understood* — that is doubt.  Only a
    provably absent manifest is an empty evidence set: "the archive records
    nothing" and "I could not read the record" are opposite answers, and only the
    first may ever authorise a removal.
    """
    manifest = archive / SUMS_NAME
    # ``Path.exists()`` follows the link and turns every error into ``False``, so a
    # dangling symlink and a failed inspection both pass for "no manifest".
    # ``inspect_path`` answers the question that matters: is anything here, and did
    # the answer come from a completed inspection at all?
    probe = inspect_path(manifest)
    if probe.absent:
        return {}, ""
    if probe.unreadable:
        return None, f"{manifest} cannot be inspected ({probe.error})"
    try:
        # Strict decoding on purpose: with ``errors="replace"`` a corrupt byte
        # silently invents a *different* file name, so the row that names these
        # bytes is lost while the rest of the manifest still parses cleanly.
        text = manifest.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return None, f"{manifest} cannot be read ({exc})"
    digests: dict[str, set[str]] = {}
    rejected: list[str] = []
    prefix = f"{MEDIA_SUBDIR}/"
    for raw in text.splitlines():
        parsed = _parse_sums_line(raw)
        if parsed is None:
            if raw.strip():
                rejected.append(raw.strip())
            continue
        if not parsed[0].startswith(prefix):
            continue
        digests.setdefault(parsed[0][len(prefix) :], set()).add(parsed[1])
    if rejected:
        # A rejected row may be the one that names a candidate's bytes, and an
        # unparsable row cannot be attributed to any name — so the manifest is
        # unusable as a whole rather than partially trusted.  Named, never
        # swallowed: the operator has to be able to see what could not be read.
        listed = ", ".join(repr(row) for row in rejected[:3])
        if len(rejected) > 3:
            listed += f" and {len(rejected) - 3} more"
        return None, (
            f"{manifest} has {len(rejected)} row(s) that cannot be parsed ({listed})"
        )
    return {name: frozenset(values) for name, values in digests.items()}, ""


@dataclasses.dataclass(frozen=True)
class ArchivedMediaFacts:
    """Everything the archive itself records about media bytes, ready to consult."""

    digests: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict)
    #: media name -> digest -> every record that supplied it: an archived segment
    #: name, or ``SHA256SUMS`` for a row of the archive's own manifest.  A removal
    #: record cites these, so an archive-only removal can name its real origin
    #: instead of ``segments=none``.
    provenance: dict[str, dict[str, frozenset[str]]] = dataclasses.field(
        default_factory=dict
    )
    opaque: dict[str, str] = dataclasses.field(default_factory=dict)
    #: Archived segments whose references could not be read.  No removal is
    #: provably safe while one is *unaccepted*.
    unreadable: tuple[str, ...] = ()
    #: The subset the operator explicitly accepted, at this exact file version.
    accepted_unreadable: tuple[str, ...] = ()
    #: Archived segments the index covers (the population the answer is over).
    segments: int = 0
    #: Non-empty when the archive's own record could not be established at all;
    #: every candidate is then kept for that reason.
    doubt: str = ""


def archived_media_facts(
    archive: pathlib.Path,
    index: ArchiveMediaIndex,
    inventory: dict[str, tuple[int, int]],
) -> ArchivedMediaFacts:
    """Combine the index with the manifest into one "does the archive know it" view.

    ``unreadable`` is narrowed to the segments that are *still in the archive*: a
    corrupt segment that was quarantined out of it is no longer part of the record
    the answer is over.  An acceptance only counts for the exact ``(size,
    mtime_ns)`` the operator saw — a segment that changed is doubt again.
    """
    digests = {name: set(values) for name, values in index.references.items()}
    provenance = {
        name: {digest: set(segments) for digest, segments in by_digest.items()}
        for name, by_digest in index.provenance.items()
    }
    manifest, doubt = manifest_media_digests(archive)
    if doubt:
        return ArchivedMediaFacts(doubt=doubt)
    for name, values in manifest.items():
        digests.setdefault(name, set()).update(values)
        for value in values:
            # A manifest row is an archive reference too, and it is the only one a
            # name can have when no archived segment recorded it: the record names
            # the file it was read from rather than inventing a segment.
            provenance.setdefault(name, {}).setdefault(value, set()).add(SUMS_NAME)
    unreadable = tuple(
        sorted(name for name in index.unreadable if name in inventory)
    )
    accepted = tuple(
        sorted(
            name
            for name in unreadable
            if index.accepted.get(name) == inventory.get(name)
        )
    )
    return ArchivedMediaFacts(
        digests={name: frozenset(values) for name, values in digests.items()},
        provenance={
            name: {
                digest: frozenset(segments)
                for digest, segments in sorted(by_digest.items())
            }
            for name, by_digest in sorted(provenance.items())
        },
        opaque=dict(index.opaque),
        unreadable=unreadable,
        accepted_unreadable=accepted,
        segments=len(index.segments),
    )


# ── The run ────────────────────────────────────────────────────────────


@dataclasses.dataclass
class RunOutcome:
    """What one run did, for the audit line and ``--json``."""

    result: str = RESULT_NOTHING
    files_frozen: int = 0
    files_moved: int = 0
    files_skipped: int = 0
    #: Bytes this run actually moved: the segment and sidecar bytes it deleted from
    #: the source after the archive copy verified.  A dry run reports what it would
    #: move.  It is deliberately **not** :attr:`bytes_scanned`: on a partial run the
    #: two describe different populations, and reporting the scan total as "moved"
    #: is what made one 1.5 MB segment read as 1.78 GB moved (issue #170).
    bytes_moved: int = 0
    #: Every frozen candidate the run looked at (segments plus sidecars), moved or
    #: withheld.  This is the backlog the retention gate produced, not the work the
    #: run did; it is the number the audit line used to report as ``bytes=``.
    bytes_scanned: int = 0
    #: Bytes this run freed on the local filesystem: :attr:`bytes_moved` plus the
    #: media it deleted (:attr:`media_bytes`) and, only with
    #: ``--remove-orphan-media``, the orphaned bytes (:attr:`orphan_bytes`).  With
    #: the opt-in off the identity is ``bytes_freed == bytes_moved + media_bytes``;
    #: with it on, that plus ``orphan_bytes``.
    bytes_freed: int = 0
    stale_sidecars: int = 0
    #: Distinct media files this run took responsibility for.
    media_references: int = 0
    #: Media files copied *and* deleted from the source (moved).
    media_files: int = 0
    media_bytes: int = 0
    #: Media files kept local because a remaining local segment references them.
    media_kept: int = 0
    #: References whose file is already absent: nothing to move, nothing deleted.
    media_skipped: int = 0
    #: Media files the run deliberately did not delete (unknown reference set).
    media_withheld: int = 0
    #: Media files removed as orphaned bytes (``--remove-orphan-media``, issue
    #: #175).  Their content is **gone**; :attr:`orphan_bytes` is in ``freed``.
    orphans_removed: int = 0
    orphan_bytes: int = 0
    #: Mismatching files a missing fact kept (each printed with its reason).
    orphans_kept: int = 0
    #: Archived segments whose references could not be read, and how many of them
    #: the operator had explicitly accepted.  Both zero on a normal run.
    archive_unreadable: int = 0
    archive_unreadable_accepted: int = 0
    failures: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return _RESULT_EXIT.get(self.result, EXIT_OK)


@dataclasses.dataclass(frozen=True)
class OrphanMedia:
    """One media file that fails its reference but no record describes its bytes.

    ``expected`` is the evidence for the block: digest -> the records that recorded
    it for this name, and those records are kept in the removal record because it
    must say which row of evidence this file failed, not just that some check
    failed.  A frozen candidate's records are its frozen segments; a file only the
    *archive* names has archived segments (or the archive's own ``SHA256SUMS``) as
    its records — naming them is the whole point of :attr:`origin` (review finding
    "Missing provenance").  ``segments`` is therefore never empty for a removal
    that may happen: a candidate no record names at all is doubt and is kept.
    """

    name: str
    size: int
    #: The digest measured on disk — what is about to become unrecoverable.
    measured: str
    expected: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: Every digest the archive itself records for this name.  ``measured`` is in
    #: none of them (that is condition 2), and the record says so explicitly, so a
    #: removal can be audited from its own line.
    archived: tuple[str, ...] = ()
    #: ``"frozen"`` when a frozen segment's reference is what the file failed (that
    #: segment still has to verify before the removal); ``"archive"`` when only the
    #: archive's own record names it (nothing of this run's has to verify first).
    origin: str = "frozen"

    @property
    def rel(self) -> str:
        return f"{MEDIA_SUBDIR}/{self.name}"

    @property
    def expected_digests(self) -> tuple[str, ...]:
        return tuple(sorted({digest for digest, _segments in self.expected}))

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(
            sorted({name for _digest, names in self.expected for name in names})
        )

    def record(self, status: str, stamp: str) -> str:
        """The one line per removal: name, measured digest, expected, segments.

        Comma-joined fields are unambiguous because neither a segment name nor a
        media name can contain a comma (see :data:`_MEDIA_NAME_CHARS` and the
        writer's ``guardian_capture_<timestamp>_<seq>.jsonl.gz`` shape), and
        ``SHA256SUMS`` cannot collide with a segment name.

        ``expected`` and ``segments`` describe the comparison that was made and the
        record that supplied it: the frozen segment(s) for a file that failed its
        own reference, and the archived segment(s) — or ``SHA256SUMS`` — for the
        population only the archive names.  ``none`` in ``segments`` therefore means
        "no record named this file at all", which is doubt: such a file never
        reaches this method.  ``archived`` carries every digest the archive records,
        which is a superset of ``expected`` for an archive-only removal.
        """
        return (
            f"{stamp} {status} name={self.name} measured={self.measured} "
            f"expected={','.join(self.expected_digests) or 'none'} "
            f"archived={','.join(sorted(self.archived)) or 'none'} "
            f"segments={','.join(self.segments) or 'none'} size={self.size}"
        )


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
        media: bool = True,
        remove_orphan_media: bool = False,
        accept_unreadable: Sequence[str] | None = None,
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
        #: Archive media together with the segments that reference it (operator
        #: decision 2026-11-30).  ``--no-media`` restores segments-only behaviour.
        self.media = bool(media)
        #: Remove a media file that fails its reference when no archived record and
        #: no local segment describes its bytes (issue #175, operator decision
        #: 2026-12-04).  **Off by default**: without it this script behaves exactly
        #: as it did — a mismatching file and its segment stay local, forever.
        self.remove_orphan_media = bool(remove_orphan_media)
        #: Archived segments the operator explicitly accepted as unreadable.  The
        #: acceptance is recorded per exact ``(size, mtime_ns)`` in the reference
        #: index, so it survives later runs and a changed segment is doubt again.
        #: Without it, an unreadable archived segment keeps every candidate.
        self.accept_unreadable = tuple(
            sorted({str(name) for name in (accept_unreadable or ())})
        )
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
        #: Candidate name -> its media references (each scanned at most once).
        self._candidate_media: dict[str, tuple[MediaReference, ...]] = {}
        #: Candidate name -> every digest its references record per media name.  The
        #: plan copies the first digest; the orphan decision needs them all, or a
        #: later occurrence in the same segment could describe bytes being removed.
        self._candidate_media_digests: dict[str, dict[str, tuple[str, ...]]] = {}
        #: Media files this run will copy/verify/delete, keyed by file name.
        self._media_transfers: tuple[MediaTransfer, ...] = ()
        #: Media names a remaining local segment references: never deleted.
        self._protected_media: frozenset[str] = frozenset()
        #: Candidate name -> why it must stay local (media defect).
        self._blocked: dict[str, str] = {}
        #: Reasons media deletion is withheld for the whole run.
        self._media_delete_withheld: str = ""
        #: Media failures: reported, and never allowed to pass as a clean run.
        self._media_failures: list[str] = []
        #: Every media name a frozen candidate mentions, comparable or not.  The
        #: archive-only sweep must not touch a file one of them names.
        self._frozen_media_names: set[str] = set()
        #: Regular files directly under ``media/`` that no local segment mentions
        #: (name -> size).  The archive-only population is this set intersected
        #: with the names the archive records (flag only).
        self._archive_only_media: dict[str, int] = {}
        #: media name -> the measured orphan file this run may remove (flag only).
        self._orphan_media: dict[str, OrphanMedia] = {}
        #: media name -> why a doubt kept it: the record is the answer, not silence.
        self._orphan_kept: list[tuple[str, str]] = []
        #: Media files whose removal was recorded but whose unlink failed.
        self._orphan_failed: list[str] = []
        #: Frozen segments kept local because their orphan file could not be removed.
        self._orphan_blocked_segments: set[str] = set()
        #: The index this run read (and maybe topped up); written back in step 9.
        self._archive_index: ArchiveMediaIndex | None = None
        #: The references of the segments that stay local, cached per segment
        #: version: the plan asks once, and step 8 asks again immediately before
        #: every unlink so a segment that rotated in mid-run still protects its file.
        self._local_references = LocalReferenceCache(self.source)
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
        if self.remove_orphan_media and not self.media:
            # Orphan removal lives in the media plan; with segments-only archiving
            # there is no plan, so the flag would silently do nothing.  Say it.
            self._line(
                FAIL,
                "--remove-orphan-media needs media planning, which --no-media "
                "turns off — refusing rather than ignoring the flag",
            )
            self._record("orphan-media", FAIL)
            return self._refuse("--remove-orphan-media and --no-media contradict each other")
        if self.accept_unreadable and not self.remove_orphan_media:
            self._line(
                FAIL,
                "--accept-unreadable-archive-segment only resolves the doubt of "
                "--remove-orphan-media, which is not set — refusing rather than "
                "ignoring the flag",
            )
            self._record("orphan-media", FAIL)
            return self._refuse(
                "--accept-unreadable-archive-segment without --remove-orphan-media"
            )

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
                # A skip, not a refusal: this tool runs from an hourly timer, and a
                # transient holder of the shared lock (the one-off media backfill,
                # or an earlier run that is still going) must cost one iteration,
                # never a wedged unit or a red one.  The backfill's side of the
                # same lock is a refusal instead — see its docstring.
                self._line(
                    SKIP,
                    f"already running (lock {self.lock_path} is held) — the archiver "
                    "and the media backfill share this lock, so the media set is "
                    "never mutated by both at once",
                )
                self._record("lock", SKIP)
                return self._finish(
                    EXIT_OK, "already running — nothing to do; the next iteration retries"
                )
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
        # The scan total is recorded here, once, so no later step can mistake it
        # for the bytes this run moved (issue #170).
        self.outcome.bytes_scanned = scan.total_bytes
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
            f"{scan.ignored_dirs} directory(ies) — media/ is entered only for a "
            "file a frozen segment references"
            + (
                ", and listed one level deep by the archive-only sweep"
                if self.remove_orphan_media
                else "; no directory walk, no unreferenced file"
            )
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
        # Media is planned after the segments and before the space guard: the guard
        # must count the bytes this run really writes, and a media defect has to
        # withdraw that one segment before anything is copied.
        if self.media:
            self._plan_media()
        to_copy, already, pending = self._plan_totals()
        # The margin scales with what is actually written: a plan with nothing
        # pending writes nothing, so it needs no headroom and must never be
        # refused for space (issue #153 — the wedge, reachable only via the
        # margin).  A non-empty plan keeps the original `pending + margin` rule.
        margin = required_margin(pending, self.margin_bytes)
        needed = pending + margin
        free = self._free_bytes(self._mount_root if self._mount_root else self.dest)
        scope = (
            f"{pending} byte(s) to copy for {to_copy} of {len(self._transfers)} "
            f"segment(s) ({already} already archived) + {margin} margin"
            + ("" if pending else " — nothing to write, so no margin is demanded")
        )
        media_pending = sum(media.bytes_needed for media in self._media_transfers)
        if media_pending:
            scope += (
                f", {len(self._media_transfers)} media file(s) / "
                f"{media_pending} byte(s)"
            )
        if free < needed:
            self._line(FAIL, f"{free} byte(s) free on the target, {needed} needed ({scope})")
            self._record("free-space", FAIL)
            return self._refuse("insufficient free space on the target")
        self._line(PASS, f"{free} byte(s) free, {needed} needed ({scope})")
        self._record("free-space", PASS)

        if not scan.candidates:
            # "Nothing to copy" is not "nothing to reclaim": the files only the
            # archive names depend on no segment of this run, so the sweep still
            # runs — and is still recorded through the one removal path.
            orphan_failures, orphan_freed, _orphan_removed = (
                self._remove_orphan_media()
            )
            self.outcome.bytes_freed += orphan_freed
            self._line(PASS, "nothing to archive — copy, verify and delete skipped")
            self.outcome.result = RESULT_NOTHING
            self._record("copy", PASS)
            self._record("verify", PASS)
            self._record("delete", FAIL if orphan_failures else PASS)
            return self._finish(self._record_run())

        # 6. copy
        self._step("6/9 copy to archive")
        # Media first: a media copy failure withdraws its segment here, before the
        # segment's own bytes are written, so the archive never receives a segment
        # whose referenced bytes could not travel with it.
        media_copy_failures = self._copy_media() if self.media else []
        copy_failures = self._copy_all()
        if copy_failures:
            self._line(FAIL, "copy failed for: " + ", ".join(copy_failures))
            self._record("copy", FAIL)
        elif media_copy_failures:
            self._line(
                FAIL,
                "media copy failed for: "
                + ", ".join(media_copy_failures)
                + " — the segment(s) referencing them stay local",
            )
            self._record("copy", FAIL)
        elif self.dry_run:
            to_copy, already, pending = self._plan_totals()
            self._line(
                SKIP,
                f"dry-run: {to_copy} of {len(self._transfers)} segment(s) to copy "
                f"({already} already present), {pending} byte(s) to {self.dest}"
                + (
                    f", {len(self._media_transfers)} media file(s) "
                    f"({sum(m.bytes_needed for m in self._media_transfers)} byte(s))"
                    if self._media_transfers
                    else ""
                ),
            )
            self._record("copy", SKIP)
        else:
            self._line(
                PASS,
                f"{len(self._transfers)} segment(s) in place in {self.dest}"
                + (
                    f" ({self.outcome.files_skipped} already present)"
                    if self.outcome.files_skipped
                    else ""
                )
                + (
                    f", with {len(self._media_transfers)} media file(s)"
                    if self._media_transfers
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
        media_mismatches = self._verify_media() if self.media else []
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
                f"dry-run: would verify {len(self._transfers)} segment(s) with "
                "SHA-256 on both sides"
                + (
                    f" plus {len(self._media_transfers)} media file(s) against the "
                    "sha256 their own reference records"
                    if self._media_transfers
                    else ""
                ),
            )
            self._record("verify", SKIP)
        else:
            self._line(
                PASS,
                f"{len(self._transfers)}/{len(self._transfers)} segment(s) verified "
                f"identical on both sides; {len(self._dest_hashes)} file(s) "
                "registered in the manifest",
            )
            self._record("verify", FAIL if media_mismatches else PASS)

        # 8. delete
        self._step("8/9 delete verified source segments")
        if self.dry_run:
            for transfer in self._transfers:
                self._detail(f"would delete {transfer.candidate.name}")
            for media in self._media_transfers:
                if media.protected:
                    self._detail(
                        f"would keep {media.archive_name} — a local segment still "
                        "references it"
                    )
                elif self._media_delete_withheld:
                    self._detail(
                        f"would keep {media.archive_name} — media deletion is "
                        "withheld for this run"
                    )
                else:
                    self._detail(
                        f"would delete {media.archive_name} from the source"
                    )
            freed = self._freed_if_deleted()
            media_freed = sum(
                media.size
                for media in self._media_transfers
                if not media.protected and not self._media_delete_withheld
            )
            orphan_failures, orphan_freed, orphan_removed = self._remove_orphan_media()
            if self._media_delete_withheld:
                self._line(
                    SKIP,
                    f"dry-run: media deletion would be withheld — "
                    f"{self._media_delete_withheld}; {len(self._media_transfers)} "
                    "media file(s) would stay local with their verified archive "
                    "copies in place",
                )
            self._line(
                SKIP,
                f"dry-run: would delete {len(self._transfers)} segment(s), freeing "
                f"{freed} byte(s)"
                + (
                    f"; {sum(1 for m in self._media_transfers if not m.protected)} "
                    f"media file(s) / {media_freed} byte(s)"
                    if self._media_transfers
                    else ""
                )
                + (
                    f"; {orphan_removed} orphan media file(s) / {orphan_freed} "
                    f"byte(s) would be removed, {len(self._orphan_kept)} kept"
                    if orphan_removed or self._orphan_kept
                    else ""
                ),
            )
            self._record("delete", SKIP)
            self.outcome.files_moved = len(self._transfers)
            # "Would move" is the same population as "would delete": the frozen
            # candidates that survive the media plan, not the whole scan (issue #170).
            self.outcome.bytes_moved = freed
            self._fill_dry_run_media_totals()
            self.outcome.bytes_freed = (
                freed + self.outcome.media_bytes + orphan_freed
            )
            self._step("9/9 record")
            self._line(SKIP, f"dry-run: would append to {self.dest / LOG_NAME}")
            self._record("record", SKIP)
            withheld = len(scan.candidates) - len(self._transfers)
            return self._finish(
                EXIT_OK,
                f"✅ DRY RUN complete — {len(self._transfers)} segment(s), "
                f"{self.outcome.bytes_moved} byte(s) would move"
                + (
                    f" of {len(scan.candidates)} frozen segment(s) / "
                    f"{self.outcome.bytes_scanned} byte(s); {withheld} withheld"
                    if withheld
                    else ""
                )
                + (
                    f"; {self.outcome.media_files} media file(s) / "
                    f"{self.outcome.media_bytes} byte(s) would move, "
                    f"{self.outcome.media_kept} kept local"
                    if self._media_transfers
                    else ""
                )
                + (
                    f"; {orphan_removed} orphan media file(s) / {orphan_freed} "
                    f"byte(s) would be removed, {len(self._orphan_kept)} kept"
                    if orphan_removed or self._orphan_kept
                    else ""
                )
                + "; nothing changed",
            )

        delete_failures, freed, deleted = self._delete_all()
        self.outcome.files_moved = deleted
        # What `_delete_all` really unlinked — never the frozen-candidate scan total,
        # which is what made a partial run report 1.78 GB moved (issue #170).
        self.outcome.bytes_moved = freed
        self.outcome.bytes_freed = freed
        # Orphan media is removed only after the segments that reference it verified
        # **and** were deleted: the archive copy it depends on is proven by then, and
        # a segment whose unlink failed is still on disk and protects it again.
        orphan_failures, orphan_freed, orphan_deleted = self._remove_orphan_media()
        self.outcome.bytes_freed += orphan_freed
        media_failures, media_freed, media_deleted = self._delete_media()
        self.outcome.bytes_freed += media_freed
        if delete_failures:
            self._line(FAIL, "could not delete: " + ", ".join(delete_failures))
            self._record("delete", FAIL)
            self.outcome.result = RESULT_DELETE_FAILED
            self.outcome.failures = tuple(delete_failures)
        else:
            self._line(
                PASS,
                f"deleted {deleted} segment(s) and their sidecars, freed {freed} byte(s)"
                + (
                    f"; {media_deleted} media file(s) freed {media_freed} byte(s), "
                    f"{self.outcome.media_kept} kept for a local segment"
                    if self._media_transfers
                    else ""
                )
                + (
                    f"; {orphan_deleted} orphan media file(s) freed {orphan_freed} "
                    f"byte(s) for good, {self.outcome.orphans_kept} kept"
                    if orphan_deleted or self.outcome.orphans_kept
                    else ""
                ),
            )
            self._record(
                "delete", FAIL if (media_failures or orphan_failures) else PASS
            )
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
        """``(segments_to_copy, already_present, bytes_to_write)`` from the plan.

        The byte count includes the planned media: the free-space guard has to see
        everything this run writes, or a segment backlog plus its images can pass a
        check that only counted the segments.
        """
        to_copy = sum(1 for transfer in self._transfers if transfer.copy_segment)
        pending = sum(transfer.bytes_needed for transfer in self._transfers)
        pending += sum(media.bytes_needed for media in self._media_transfers)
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

    # ── media (the payload a segment references) ───────────────────────

    def _media_source_path(self, name: str) -> pathlib.Path:
        return self.source / MEDIA_SUBDIR / name

    def _media_dest_path(self, name: str) -> pathlib.Path:
        return self.dest / MEDIA_SUBDIR / name

    def _block_referencing(self, media_name: str, reason: str) -> None:
        """Withdraw every frozen segment that references *media_name*."""
        for candidate in self._frozen:
            references = self._candidate_media.get(candidate.name, ())
            if any(reference.name == media_name for reference in references):
                self._block_segment(candidate.name, reason)

    def _block_segment(self, candidate_name: str, reason: str) -> None:
        """Keep one frozen segment local: its media cannot travel with it.

        Only that segment is withdrawn — the rest of the run continues, because an
        unattended hourly job that stops archiving everything over one damaged
        file is the wedge this script exists to avoid.
        """
        if candidate_name in self._blocked:
            return
        self._blocked[candidate_name] = reason
        self._transfers = tuple(
            transfer
            for transfer in self._transfers
            if transfer.candidate.name != candidate_name
        )

    def _plan_media(self) -> None:
        """Work out which media bytes belong with the frozen segments.

        Runs inside the plan step, before the free-space guard and before any
        write, so a media defect withdraws its segment while nothing has been
        copied yet.  The reference digest is the authority: a file that does not
        hash to what the segment records is left alone entirely, and the segment
        that names it stays local so the pair can still be inspected as a pair.

        A reference whose file is already *gone* is not a defect of this run: there
        is nothing to move and nothing to delete, so it is counted and reported and
        the segment still archives — refusing it instead would keep the archive
        stalled on a condition this script cannot repair.
        """
        for transfer in tuple(self._transfers):
            candidate = transfer.candidate
            references, problems, digests, error = read_segment_references(
                candidate.path
            )
            self._candidate_media[candidate.name] = references
            self._candidate_media_digests[candidate.name] = digests
            if error:
                self._block_segment(candidate.name, "unreadable")
                self._media_delete_withheld = (
                    f"{candidate.name} could not be read, so which media files stay "
                    "local is unknown"
                )
                self._line(
                    FAIL, f"{candidate.name}: cannot be read ({error}) — kept local"
                )
                self._media_failures.append(f"{candidate.name}: unreadable segment")
                continue
            if problems:
                self._block_segment(candidate.name, "unusable media reference")
                # A record that names no file may describe *any* media file: which
                # files this segment needs is unknown, so "no local segment
                # references it" cannot be established for any candidate and no
                # media file may be deleted in this run.
                self._frozen_media_names.update(
                    problem.name for problem in problems if problem.name
                )
                for problem in problems:
                    self._line(
                        FAIL,
                        f"{candidate.name}: {problem.format()} — segment kept local",
                    )
                self._media_failures.append(
                    f"{candidate.name}: unusable media reference"
                )
                if any(not problem.name for problem in problems):
                    self._media_delete_withheld = (
                        f"{candidate.name} carries a media record that names no file, "
                        "so which media files stay local is unknown"
                    )

        wanted: dict[str, MediaReference] = {}
        order: list[str] = []
        conflicted: set[str] = set()
        for candidate in self._frozen:
            if candidate.name in self._blocked:
                continue
            for reference in self._candidate_media.get(candidate.name, ()):
                known = wanted.get(reference.name)
                if known is None:
                    wanted[reference.name] = reference
                    order.append(reference.name)
                elif known.sha256 != reference.sha256:
                    # Two segments claim different bytes for one name: no copy can
                    # satisfy both, so neither segment moves and nothing is copied.
                    conflicted.add(reference.name)
                    self._line(
                        FAIL,
                        f"{reference.rel}: two frozen segments record different "
                        "sha256 values for this file — nothing copied, both segments "
                        "kept local",
                    )
                    self._media_failures.append(
                        f"{reference.rel}: conflicting sha256 between references"
                    )
        # A frozen candidate must reference a file for the copy plan to have work,
        # but the archive-only population does not: a run with nothing to archive
        # still owes that sweep an answer when the opt-in is on.
        if not order and not self.remove_orphan_media:
            return

        # The protected set: every media file a segment that stays local refers to.
        scan = collect_local_media_references(
            self.source,
            excluded=[candidate.path for candidate in self._frozen],
            cache=self._local_references,
        )
        # ``mentioned``, not ``names``: a segment that names a file keeps it even
        # when the digest it recorded cannot be compared with the bytes on disk.
        self._protected_media = scan.mentioned
        if scan.unreadable:
            self._media_delete_withheld = (
                f"{scan.unreadable[0]}"
                + (
                    f" and {len(scan.unreadable) - 1} other local file(s)"
                    if len(scan.unreadable) > 1
                    else ""
                )
                + " could not be read, so which media files stay local is unknown"
            )
            for name in scan.unreadable:
                self._line(
                    FAIL,
                    f"{name}: local segment cannot be read — its media references "
                    "are unknown, so no media file is deleted in this run",
                )
        if scan.unnamed:
            self._media_delete_withheld = (
                f"{scan.unnamed[0]}"
                + (
                    f" and {len(scan.unnamed) - 1} other local file(s)"
                    if len(scan.unnamed) > 1
                    else ""
                )
                + " carries a media record that names no file, so which media files "
                "stay local is unknown"
            )
            for name in scan.unnamed:
                self._line(
                    FAIL,
                    f"{name}: a media record in this local segment names no file — "
                    "its media references are unknown, so no media file is deleted "
                    "in this run",
                )
        if scan.names:
            self._detail(
                f"{len(scan.names)} media file(s) are referenced by a segment that "
                "stays local and are therefore never deleted"
            )

        for name in conflicted:
            # Whichever bytes were copied, one of the two segments would be wrong.
            self._block_referencing(name, "conflicting reference")

        transfers: list[MediaTransfer] = []
        for name in order:
            if name in conflicted:
                continue
            reference = wanted[name]
            source_path = self._media_source_path(name)
            if not is_regular_file(source_path):
                if source_path.is_symlink() or os.path.lexists(str(source_path)):
                    # A symlink is exactly what the operator ruled out, and a
                    # non-regular file has no verifiable content: never follow it.
                    self._block_referencing(name, "media is not a regular file")
                    self._line(
                        FAIL,
                        f"{reference.rel}: not a regular file in {self.source / MEDIA_SUBDIR} — "
                        "nothing copied, nothing deleted, segment kept local",
                    )
                    self._media_failures.append(
                        f"{reference.rel}: not a regular file"
                    )
                else:
                    self.outcome.media_skipped += 1
                    self._line(
                        SKIP,
                        f"{reference.rel}: referenced by a frozen segment but absent "
                        f"from {self.source / MEDIA_SUBDIR} — nothing to move, nothing "
                        "deleted",
                    )
                continue
            try:
                size = os.lstat(str(source_path)).st_size
                digest = sha256_file(source_path)
            except OSError as exc:
                self._block_referencing(name, "media unreadable")
                self._line(
                    FAIL,
                    f"{reference.rel}: cannot be read ({exc}) — segment kept local",
                )
                self._media_failures.append(f"{reference.rel}: unreadable source file")
                continue
            if digest != reference.sha256:
                if not self.remove_orphan_media:
                    self._block_referencing(name, "media digest mismatch")
                    self._line(
                        FAIL,
                        f"{reference.rel}: the file hashes to {digest[:16]}… but the "
                        f"reference records {reference.sha256[:16]}… — nothing copied, "
                        "nothing deleted, segment kept local",
                    )
                    self._media_failures.append(
                        f"{reference.rel}: SHA-256 differs from the reference"
                    )
                    continue
                # Opt-in (issue #175).  The segment is **not** withdrawn here: the
                # three conditions are judged once every name's evidence is
                # collected, and a file that passes them unblocks its segment in
                # this same run.  Nothing is removed during planning.
                self._orphan_media[name] = OrphanMedia(
                    name=name,
                    size=size,
                    measured=digest,
                    expected=self._expected_digests(name),
                )
                continue
            target = self._media_dest_path(name)
            copy = True
            if is_regular_file(target):
                try:
                    copy = sha256_file(target) != digest
                except OSError:
                    copy = True  # an unreadable archive copy is overwritten
            transfers.append(
                MediaTransfer(
                    reference=reference,
                    source_path=source_path,
                    size=size,
                    source_digest=digest,
                    copy=copy,
                    protected=name in self._protected_media,
                )
            )
        self._media_transfers = tuple(transfers)
        self.outcome.media_references = len(self._media_transfers)
        if self.remove_orphan_media:
            self._collect_archive_only_media(scan.mentioned)
        # One plan, one judging pass: the frozen-candidate population and the
        # archive-only population go through the same function.
        if self._orphan_media or self._archive_only_media:
            self._judge_orphan_media()

    def _collect_archive_only_media(self, staying_mentioned: frozenset[str]) -> None:
        """Find the local files only the *archive* names (issue #175, 2026-12-08).

        The population the frozen-candidate path cannot reach: a media file on
        disk whose name an archived segment (or the archive's manifest) records,
        while no local segment names it.  Measured 2026-12-05 on the real trees:
        5 171 of 12 530 archived names are exactly that.  Nothing is decided here
        — which of them the archive describes is read from the index in
        :meth:`_judge_orphan_media` — but the plan cannot be complete without the
        candidate list, and an incomplete plan is the defect this closes.
        """
        referenced = set(staying_mentioned) | self._frozen_media_names
        referenced.update(
            reference.name
            for references in self._candidate_media.values()
            for reference in references
        )
        population = collect_unreferenced_media(self.source, referenced=referenced)
        if population.error:
            self._line(
                FAIL,
                f"{population.error} — the files only the archive names cannot be "
                "swept in this run",
            )
            self._media_failures.append(
                f"{MEDIA_SUBDIR}/: the archive-only sweep could not be prepared "
                f"({population.error})"
            )
            return
        for entry in population.unreadable:
            self._line(
                FAIL,
                f"{MEDIA_SUBDIR}/{entry}: cannot be inspected — it may be a file the "
                "archive describes, so the sweep is incomplete",
            )
            self._media_failures.append(
                f"{MEDIA_SUBDIR}/{entry}: unreadable during the archive-only sweep"
            )
        self._archive_only_media = population.files

    def _expected_digests(
        self, media_name: str
    ) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """``(digest, segments)`` for every digest a frozen segment records for a name.

        The record of a removal names the evidence that was failed, so it needs all
        of it — not just the first reference the copy path happened to keep.
        """
        by_digest: dict[str, set[str]] = {}
        for candidate in self._frozen:
            recorded = self._candidate_media_digests.get(candidate.name, {})
            for digest in recorded.get(media_name, ()):
                by_digest.setdefault(digest, set()).add(candidate.name)
        return tuple(
            (digest, tuple(sorted(segments)))
            for digest, segments in sorted(by_digest.items())
        )

    # ── orphan media: the opt-in removal (issue #175) ──────────────────

    def _archived_media_facts(self) -> ArchivedMediaFacts:
        """Load the archive's own record of media references, building it if needed.

        The index is the archive's memory of what its segments recorded; without
        it, every run would have to decompress the whole archive.  It is read and
        written **only** here, which is only reached with ``--remove-orphan-media``
        and at least one mismatching file: a default run never touches it.
        """
        probe = inspect_path(self.dest)
        if probe.absent:
            # Nothing has ever been archived here, so no archived record can
            # describe the bytes on disk.  An *unreadable* archive is different and
            # is handled below as doubt: "no segments" and "I could not look" are
            # opposite answers.
            self._detail(
                f"{self.dest} does not exist yet — the archive describes no media bytes"
            )
            self._archive_index = ArchiveMediaIndex()
            return ArchivedMediaFacts()
        if probe.unreadable:
            # A failed inspection is not "nothing has ever been archived here": an
            # archived segment may still record these very bytes, so every candidate
            # is kept and the reason says what could not be established.
            return ArchivedMediaFacts(
                doubt=f"the archive {self.dest} cannot be inspected ({probe.error})"
            )
        inventory = archive_segment_inventory(self.dest)
        if inventory is None:
            return ArchivedMediaFacts(doubt=f"the archive {self.dest} cannot be listed")
        index_path = self.dest / MEDIA_REF_INDEX_NAME
        loaded = load_archive_media_index(index_path)
        retried: list[str] = []
        if loaded is not None:
            # ``scan_archive_media_index`` stamps every segment it walked, including
            # one whose body never opened, because the stamp is what a later run
            # reads as "already in the index".  For a segment that *was* read that
            # is the whole point; for one that only *failed to open* it turns a
            # transient cause into a permanent answer — access can come back (an I/O
            # error passes, a permission is fixed) without the file changing at all,
            # so no later run would retry the read and every orphan would stay
            # withheld behind a doubt whose cause is long gone.  A failed read is
            # therefore not coverage; only an acceptance — the operator naming that
            # exact version as unreadable — buys it a pass on the retry.
            for name in tuple(loaded.unreadable):
                if (
                    name in inventory
                    and loaded.accepted.get(name) != inventory[name]
                ):
                    loaded.segments.pop(name, None)
                    retried.append(name)
        uncovered = [
            name
            for name, stamp in inventory.items()
            if loaded is None or loaded.segments.get(name) != stamp
        ]
        if uncovered:
            if loaded is None:
                why = "first use — one full pass over the archive"
            elif retried:
                listed = ", ".join(sorted(retried)[:3])
                if len(retried) > 3:
                    listed += f" and {len(retried) - 3} more"
                why = (
                    f"a previous read of {listed} failed and the file is unchanged "
                    "since, so that coverage claim is not final"
                )
            else:
                why = f"{len(uncovered)} segment(s) not in the index yet"
            self._line(
                PASS,
                f"{MEDIA_REF_INDEX_NAME}: reading {len(uncovered)} archived "
                f"segment(s) to learn the media references the archive records "
                f"({why}; this is the expensive step, later runs only top it up)",
            )
            self._archive_index = scan_archive_media_index(
                self.dest, inventory, base=loaded
            )
            self._detail(
                f"{len(self._archive_index.references)} media name(s) described by "
                f"{len(self._archive_index.segments)} archived segment(s)"
            )
        else:
            self._archive_index = loaded if loaded is not None else ArchiveMediaIndex()
            self._detail(
                f"{MEDIA_REF_INDEX_NAME}: {len(self._archive_index.references)} "
                f"media name(s) from {len(self._archive_index.segments)} archived "
                "segment(s), no re-read needed"
            )
        accepted_now = self._apply_unreadable_acceptances(inventory)
        if (uncovered or accepted_now) and not self.dry_run:
            try:
                self.dest.mkdir(parents=True, exist_ok=True)
                write_archive_media_index(
                    index_path, self._archive_index, self.file_mode
                )
            except OSError as exc:
                self._line(
                    SKIP,
                    f"{index_path.name}: could not be written ({exc}) — this run "
                    "uses what it read, the next run reads the archive again",
                )
        return archived_media_facts(self.dest, self._archive_index, inventory)

    def _apply_unreadable_acceptances(
        self, inventory: dict[str, tuple[int, int]]
    ) -> int:
        """Record the segments the operator accepted as unreadable, per version.

        An unreadable archived segment hides its references, which is doubt about
        every candidate.  The operator can resolve exactly that doubt by naming the
        segment; the acceptance is stored with the ``(size, mtime_ns)`` it was
        given for, so it holds for that file and no other, and it survives later
        runs instead of being retyped into the timer.  Returns how many were new.
        """
        if not self.accept_unreadable or self._archive_index is None:
            return 0
        index = self._archive_index
        applied = 0
        for name in self.accept_unreadable:
            if not is_segment_name(name):
                self._line(FAIL, f"{name}: not an archived segment name — not accepted")
                continue
            if name not in inventory:
                self._line(
                    SKIP,
                    f"{name}: named for acceptance but not in {self.dest} — nothing "
                    "to accept",
                )
                continue
            if name not in index.unreadable:
                self._line(
                    SKIP,
                    f"{name}: readable, so there is no unknown-reference doubt to "
                    "accept",
                )
                continue
            stamp = inventory[name]
            if index.accepted.get(name) == stamp:
                self._detail(f"{name}: already accepted at this size/mtime")
                continue
            index.accepted[name] = stamp
            applied += 1
            self._line(
                SKIP,
                f"{name}: operator accepted its unreadable references at {stamp[0]} "
                f"byte(s) / mtime_ns {stamp[1]} — recorded in "
                f"{MEDIA_REF_INDEX_NAME}, so a changed segment is doubt again",
            )
        return applied

    def _judge_orphan_media(self) -> None:
        """Decide whether all three conditions hold for each candidate.

        Runs only with the opt-in, after every reference has been read (so the
        evidence for a name is complete) and before anything is copied.  Every
        doubt keeps the file **and the segments referencing it** local and says
        why: an archived segment that records the same bytes is the #157 class (a
        backfill can still move it), a segment that stays local still needs the
        file, an archived reference that cannot be read is doubt about every name.
        Nothing is removed here — step 8 does that, after the segments verified.

        Two populations meet here and are judged by the same function: a file a
        frozen segment names but no record describes, and a file only the archive
        names (see :meth:`_add_archived_reference_only_media`).
        """
        self._detail(
            f"{len(self._orphan_media)} media file(s) fail their reference — judging "
            "whether any archive record describes their bytes, plus the files only "
            "the archive names"
        )
        facts = self._archived_media_facts()
        self.outcome.archive_unreadable = len(facts.unreadable)
        self.outcome.archive_unreadable_accepted = len(facts.accepted_unreadable)
        if self._media_delete_withheld:
            self._keep_all_orphans(
                "media deletion is withheld: " + self._media_delete_withheld
            )
            return
        # Everything that stays local and can carry a reference protects its media.
        staying = set(self._protected_media)
        for candidate in self._frozen:
            if candidate.name in self._blocked:
                staying.update(
                    reference.name
                    for reference in self._candidate_media.get(candidate.name, ())
                )
        if facts.doubt:
            self._keep_all_orphans(facts.doubt)
            return
        unaccepted = tuple(
            name for name in facts.unreadable if name not in facts.accepted_unreadable
        )
        if unaccepted:
            listed = ", ".join(unaccepted[:3])
            if len(unaccepted) > 3:
                listed += f" and {len(unaccepted) - 3} more"
            self._keep_all_orphans(
                f"archived segment(s) {listed} could not be read, so the archive's "
                "references are unknown — name each one with "
                "--accept-unreadable-archive-segment (or quarantine it out of the "
                "archive) to resolve that doubt explicitly"
            )
            return
        if facts.unreadable:
            self._line(
                SKIP,
                f"{len(facts.unreadable)} unreadable archived segment(s) accepted at "
                "their exact size/mtime: their readable prefix is the whole reference "
                "set they contribute — " + ", ".join(facts.unreadable),
            )

        # The second population, into the same plan and the same pass below.
        self._add_archived_reference_only_media(facts)

        # The archive-side evidence, per candidate: what it records for the name.
        for name, orphan in list(self._orphan_media.items()):
            self._orphan_media[name] = dataclasses.replace(
                orphan, archived=tuple(facts.digests.get(name, ()))
            )

        kept: set[str] = set()
        # Judging one file can block the segment that references another, which
        # then may not be removed either — including a candidate that was already
        # approved in this pass because the segment was not blocked yet.  The pass
        # therefore repeats until it stops keeping anything, and the removal list is
        # only finalised after that fixpoint: a preview must not promise a deletion
        # a real run would withhold (and vice versa).
        while True:
            newly_kept: list[tuple[str, str]] = []
            for name in sorted(self._orphan_media):
                if name in kept:
                    continue
                reason = self._orphan_keep_reason(
                    self._orphan_media[name], facts, staying
                )
                if reason:
                    newly_kept.append((name, reason))
            if not newly_kept:
                break
            for name, reason in newly_kept:
                orphan = self._orphan_media[name]
                kept.add(name)
                self.outcome.orphans_kept += 1
                self._orphan_kept.append((name, reason))
                self._line(FAIL, f"{orphan.rel}: kept — {reason}")
                self._block_referencing(name, reason)
                self._media_failures.append(f"{orphan.rel}: kept — {reason}")
            # Every segment that stays local now protects what it references.
            staying.update(
                reference.name
                for candidate in self._frozen
                if candidate.name in self._blocked
                for reference in self._candidate_media.get(candidate.name, ())
            )
        for name in sorted(self._orphan_media):
            if name in kept:
                continue
            orphan = self._orphan_media[name]
            self._line(
                SKIP,
                f"{orphan.rel}: orphaned bytes — no archive record describes "
                f"{orphan.measured[:16]}… and no local segment references it; "
                + (
                    "removed after the segment(s) naming it verify in the archive"
                    if orphan.origin == "frozen"
                    else "nothing has to verify first, the archive's own record was "
                    "read"
                ),
            )
        self._orphan_media = {
            name: orphan
            for name, orphan in self._orphan_media.items()
            if name not in kept
        }

    def _add_archived_reference_only_media(self, facts: ArchivedMediaFacts) -> None:
        """Add the files only the *archive* names to the one orphan plan.

        These are the measured 5 171: the archive records a digest for the name,
        no local segment names the file, and the bytes on disk match none of the
        recorded digests.  No frozen candidate references them, so the copy path
        above never sees them; they are added here, before the single judging
        pass, and then go through exactly the same three conditions, the same
        keep reasons and the same durable removal record.

        A file whose bytes *do* match an archived reference is counted and left
        alone: those are the bytes a backfill can still move (the #157 class), so
        it never enters the plan at all.  A file whose name only appears as an
        opaque record stays in the plan and is kept by
        :meth:`_orphan_keep_reason` with that reason — an unanswerable question is
        reported, not silently skipped.  The digest is measured here because
        condition 2 needs the bytes on disk, and a file that cannot be read is
        doubt about that file: it stays and the run fails.

        The evidence each candidate failed is carried into the plan as ``expected``
        — digest -> the archived segment(s) or ``SHA256SUMS`` row that recorded it,
        read from :attr:`ArchivedMediaFacts.provenance` — so the removal record can
        name its real origin instead of writing ``segments=none`` over archived
        segments that were exactly what authorised the removal.  A name the archive
        records a digest for but not an origin is doubt: it is kept and the run
        fails, because no auditable record could be written for its removal.
        """
        names = [
            name
            for name in sorted(self._archive_only_media)
            if name in facts.digests or name in facts.opaque
        ]
        if not names:
            return
        matched = 0
        planned = 0
        for name in names:
            path = self._media_source_path(name)
            probe = inspect_path(path)
            if probe.absent:
                continue
            if probe.unreadable:
                self._line(
                    FAIL,
                    f"{MEDIA_SUBDIR}/{name}: cannot be inspected ({probe.error}) — "
                    "kept",
                )
                self._media_failures.append(
                    f"{MEDIA_SUBDIR}/{name}: unreadable, kept"
                )
                continue
            if not probe.regular:
                # Condition 1: a symlink or a directory is never a candidate.
                continue
            try:
                measured = sha256_file(path)
            except OSError as exc:
                self._line(
                    FAIL, f"{MEDIA_SUBDIR}/{name}: cannot be read ({exc}) — kept"
                )
                self._media_failures.append(
                    f"{MEDIA_SUBDIR}/{name}: unreadable, kept"
                )
                continue
            if measured in facts.digests.get(name, frozenset()):
                matched += 1
                continue
            provenance = facts.provenance.get(name, {})
            recorded = facts.digests.get(name, frozenset())
            if recorded and not provenance:
                # The archive records a digest for the name but not where it read
                # it: the evidence cannot be audited, and a removal record that said
                # ``segments=none`` would hide exactly that.  Doubt keeps the file.
                self._line(
                    FAIL,
                    f"{MEDIA_SUBDIR}/{name}: the archive records a digest for this "
                    "name but not the record it came from — kept",
                )
                self._media_failures.append(
                    f"{MEDIA_SUBDIR}/{name}: archive provenance unknown, kept"
                )
                continue
            self._orphan_media[name] = OrphanMedia(
                name=name,
                size=probe.info.st_size,
                measured=measured,
                # The digest comparison that authorised this candidate, and the
                # record that supplied each digest: the archived segment that
                # recorded it, or the archive's own SHA256SUMS row.
                expected=tuple(
                    (digest, tuple(sorted(segments)))
                    for digest, segments in sorted(provenance.items())
                ),
                origin="archive",
            )
            planned += 1
        self._detail(
            f"{len(names)} media file(s) the archive records are referenced by no "
            f"local segment: {matched} match an archived reference and are never "
            f"removed, {planned} enter the orphan plan"
        )

    def _orphan_keep_reason(
        self, orphan: OrphanMedia, facts: ArchivedMediaFacts, staying: set[str]
    ) -> str:
        """Why this file may not be removed; ``""`` when all three conditions hold.

        A record that cannot be *compared* is not a condition that failed, it is a
        question that could not be answered — an archived reference that cannot be
        decoded, an archive target that cannot be inspected, or one that is not a
        regular file.  All of those keep the candidate: "keep" is the only answer
        that cannot destroy the last copy.
        """
        if orphan.measured in orphan.expected_digests:
            return "a frozen segment records these bytes for this name"
        if orphan.name in staying:
            return "a segment that stays local references it"
        if orphan.name in facts.opaque:
            return (
                "an archived reference to this name cannot be compared "
                f"({facts.opaque[orphan.name]})"
            )
        if not orphan.expected and not orphan.archived:
            # Nothing named these bytes, so there is no comparison to record and no
            # evidence a removal record could cite: doubt, never a delete.
            return (
                "no record names these bytes at all, so no digest comparison can "
                "authorise a removal"
            )
        archived = facts.digests.get(orphan.name, frozenset())
        if orphan.measured in archived:
            return (
                "the archive records these bytes under this name, so a backfill can "
                "still move them (the #157 loss class)"
            )
        archive_media = self._media_dest_path(orphan.name)
        # Only an established absence is safe here: an un-inspectable target may
        # hold these very bytes, so the candidate stays and the reason names what
        # could not be established.
        probe = inspect_path(archive_media)
        if probe.absent:
            return ""
        if probe.unreadable:
            return f"the archive copy under this name cannot be inspected ({probe.error})"
        if not probe.regular:
            return "the archive path under this name is not a regular file"
        try:
            digest = sha256_file(archive_media)
        except OSError as exc:
            return f"the archive copy under this name cannot be read ({exc})"
        if digest == orphan.measured:
            return "the archive already holds these bytes under this name"
        return ""

    def _keep_all_orphans(self, reason: str) -> None:
        """Keep every candidate for one global doubt: report it once, with a count."""
        total = len(self._orphan_media)
        if total:
            self._line(FAIL, f"{total} orphan candidate(s) kept — {reason}")
        else:
            # The archive-only population is established *from* the record that
            # could not be read, so a doubt can leave the plan empty: saying
            # "0 kept" would read as "nothing to do", which is the opposite of
            # what an unreadable record means.
            self._line(FAIL, f"no orphan removal could be judged — {reason}")
        for name in sorted(self._orphan_media):
            self._orphan_kept.append((name, reason))
            self._block_referencing(name, reason)
        self.outcome.orphans_kept = total
        self._media_failures.append(
            f"{total} media file(s) kept — {reason}"
            if total
            else f"the orphan sweep could not be judged — {reason}"
        )
        self._orphan_media = {}

    def _remove_orphan_media(self) -> tuple[list[str], int, int]:
        """Remove the files the opt-in authorised; ``(failures, bytes, files)``.

        Called after the segments verified (step 7) and after they were deleted, so
        a removal can never precede the archive copy it depends on, and a segment
        whose unlink failed is still on disk and protects its media again.  The
        three conditions are re-measured in the loop: the bytes are re-read, the
        path is re-checked, and — immediately before the removal record and again
        immediately before the ``unlink`` — the protected set is re-established
        from the directory as it is *now*.  A run takes minutes, and a segment that
        rotates in while an earlier file is hashed or its record fsynced names a
        file that is still in the plan; one scan before the whole loop would delete
        it anyway (review finding "Stale protections").  The second check closes the
        record's own fsync window: the record is already durable there, so a keep is
        spelled out by a second, additive line — a record without a removal is the
        allowed direction.

        The record is appended **before** the unlink — a crash can leave a record
        without a removal, never a removal without a record.
        """
        if not self._orphan_media:
            return [], 0, 0
        if self.dry_run:
            stamp = utc_stamp(self._now())
            for name in sorted(self._orphan_media):
                orphan = self._orphan_media[name]
                self._line(
                    SKIP, orphan.record(ORPHAN_WOULD_REMOVE, stamp)
                )
            self.outcome.orphans_removed = len(self._orphan_media)
            self.outcome.orphan_bytes = sum(
                orphan.size for orphan in self._orphan_media.values()
            )
            return (
                [],
                self.outcome.orphan_bytes,
                self.outcome.orphans_removed,
            )
        media_root = pathlib.Path(os.path.realpath(self.source / MEDIA_SUBDIR))
        fresh = self._local_references.refresh()
        if fresh.unreadable or fresh.unnamed:
            # An unreadable segment *and* a record that names no file both leave the
            # reference set unknown: which files stay local cannot be established,
            # so nothing is removed and the run says so.
            return self._withhold_orphan_removals(
                fresh, sorted(self._orphan_media)
            )
        failures: list[str] = []
        freed = 0
        removed = 0
        pending = sorted(self._orphan_media)
        for index, name in enumerate(pending):
            orphan = self._orphan_media[name]
            source_path = self._media_source_path(name)
            if name in fresh.mentioned:
                self._keep_orphan_for_a_local_reference(orphan)
                continue
            if not self._deletable(source_path, media_root):
                self._line(
                    FAIL,
                    f"{orphan.rel}: no longer a regular file directly under "
                    f"{self.source / MEDIA_SUBDIR} — kept",
                )
                failures.append(orphan.rel)
                continue
            try:
                digest = sha256_file(source_path)
            except OSError as exc:
                self._line(FAIL, f"{orphan.rel}: cannot be re-read ({exc}) — kept")
                failures.append(orphan.rel)
                continue
            if digest != orphan.measured:
                self._line(
                    FAIL,
                    f"{orphan.rel}: the bytes changed since they were measured "
                    f"({digest[:16]}… now) — kept, this removal no longer applies",
                )
                failures.append(orphan.rel)
                continue
            # Hashing took time.  Re-establish the protected set before the record is
            # written: the common case — a segment that appeared mid-run — then
            # leaves no "removed" line to correct.
            fresh = self._local_references.refresh()
            if fresh.unreadable or fresh.unnamed:
                return self._withhold_orphan_removals(
                    fresh,
                    pending[index:],
                    failures=failures,
                    freed=freed,
                    removed=removed,
                )
            if name in fresh.mentioned:
                self._keep_orphan_for_a_local_reference(orphan)
                continue
            stamp = utc_stamp(self._now())
            record = orphan.record(ORPHAN_REMOVED, stamp)
            try:
                self._append_orphan_record(record)
            except OSError as exc:
                self._line(
                    FAIL,
                    f"{orphan.rel}: the removal record could not be written ({exc}) — "
                    "nothing removed",
                )
                failures.append(orphan.rel)
                continue
            # ... and once more immediately before the unlink.  Writing the record
            # is fsync'd time as well, so the window it opens is the last one a
            # protection check can close.
            fresh = self._local_references.refresh()
            if fresh.unreadable or fresh.unnamed:
                reason = "the reference set became unknown while the record was written"
                recorded = self._append_orphan_abort(
                    orphan, "withheld-unknown-reference-set"
                )
                self._line(FAIL, f"{orphan.rel}: kept — {reason}")
                self.outcome.orphans_kept += 1
                self._orphan_kept.append((name, reason))
                # The removal is withheld, so this run could not make the check it
                # set out to make: that is a media failure either way.  When the
                # additive line could not be written the log over-reports a delete,
                # which is reported as a removal failure on top of it.
                failures.append(orphan.rel)
                if not recorded:
                    self._line(
                        FAIL,
                        f"{orphan.rel}: the withheld removal could not be recorded "
                        "in addition to its removal line",
                    )
                continue
            if name in fresh.mentioned:
                recorded = self._append_orphan_abort(
                    orphan, "withheld-new-local-reference"
                )
                if not recorded:
                    failures.append(orphan.rel)
                self._keep_orphan_for_a_local_reference(orphan)
                continue
            try:
                os.unlink(str(source_path))
            except OSError as exc:
                self._line(
                    FAIL, f"{orphan.rel}: unlink failed ({exc}) — kept"
                )
                failures.append(orphan.rel)
                self._append_orphan_failure(orphan, exc)
                continue
            freed += orphan.size
            removed += 1
            self._line(PASS, record)
        for name in failures:
            self._media_failures.append(f"{name}: orphan removal failed")
        self.outcome.orphans_removed = removed
        self.outcome.orphan_bytes = freed
        return failures, freed, removed

    def _keep_orphan_for_a_local_reference(self, orphan: OrphanMedia) -> None:
        """Keep a candidate that a segment on disk now names; report it as a keep."""
        reason = "a segment that stays local references it"
        self._line(SKIP, f"{orphan.rel}: kept — {reason}")
        self.outcome.orphans_kept += 1
        self._orphan_kept.append((orphan.name, reason))

    def _withhold_orphan_removals(
        self,
        fresh: MediaScan,
        names: Collection[str],
        *,
        failures: Collection[str] = (),
        freed: int = 0,
        removed: int = 0,
    ) -> tuple[list[str], int, int]:
        """Keep every remaining candidate: the reference set cannot be established.

        Reached both before the loop and mid-loop, when a segment that rotated in
        turns unreadable (or carries a record that names no file) *after* planning.
        The removals are withheld — that is the only safe answer — but reporting
        ``ok`` over them is not: the reference check that authorises a removal could
        not be made, so the run is a media failure and ``_finalize_result`` turns
        that into ``result=media-failed`` and a non-zero exit.
        """
        reason = "a local segment that stays cannot be read"
        unknown = fresh.unreadable
        if fresh.unreadable:
            self._line(
                FAIL,
                f"{fresh.unreadable[0]}: a local segment that stays cannot be "
                "read — no orphan media file is removed in this run",
            )
        else:
            reason = (
                "a local segment that stays carries a media record that names no file"
            )
            self._line(
                FAIL,
                f"{fresh.unnamed[0]}: a local segment that stays carries a media "
                "record that names no file — no orphan media file is removed in "
                "this run",
            )
            unknown = fresh.unnamed
        kept = sorted(names)
        for name in kept:
            self.outcome.orphans_kept += 1
            self._orphan_kept.append((name, reason))
        listed = ", ".join(unknown[:3])
        if len(unknown) > 3:
            listed += f" and {len(unknown) - 3} more"
        self._media_failures.append(
            f"{len(kept)} orphan media file(s) kept — {reason} "
            f"({listed}), so no removal was made"
        )
        # The removals that already happened keep their counters, and the earlier
        # per-file failures keep their report: a mid-loop withhold may not reset
        # what this run really did.
        for name in failures:
            self._media_failures.append(f"{name}: orphan removal failed")
        self.outcome.orphans_removed = removed
        self.outcome.orphan_bytes = freed
        return [self._orphan_media[name].rel for name in kept] + list(failures), freed, removed

    def _append_orphan_record(self, line: str) -> None:
        """Append one removal record to ``ORPHAN-MEDIA.log`` and make it durable.

        The file's own ``fsync`` makes its *contents* durable, not its **name**: the
        first removal creates the log, and without a directory fsync a power loss
        can persist the source unlink while losing the log's directory entry — a
        removal outliving its record.  The containing archive directory is therefore
        fsynced before this returns, and any failure propagates so that the caller
        removes nothing.
        """
        log = self.dest / ORPHAN_LOG_NAME
        with open(str(log), "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        # The entry, not the content: ``open`` may have created this name, and an
        # fsync of the file says nothing about the directory that carries it.
        fsync_directory(self.dest)
        try:
            os.chmod(str(log), self.file_mode)
        except OSError:
            pass

    def _append_orphan_abort(self, orphan: OrphanMedia, code: str) -> bool:
        """Say in the record that the removal the recorded line claims did not happen.

        ``orphan-media-removed`` is written before the unlink by design, so the one
        case that can contradict it afterwards — a segment that appeared while that
        record was being fsynced — is recorded additively, exactly like a failed
        unlink.  Returns whether the correction itself could be made durable.
        """
        try:
            self._append_orphan_record(
                orphan.record(ORPHAN_REMOVE_FAILED, utc_stamp(self._now()))
                + f" error={code}"
            )
        except OSError:
            self._line(FAIL, f"{orphan.rel}: could not record the withheld removal")
            return False
        return True

    def _append_orphan_failure(self, orphan: OrphanMedia, exc: OSError) -> None:
        """Say in the record that the removal the line above claims did not happen."""
        try:
            self._append_orphan_record(
                orphan.record(ORPHAN_REMOVE_FAILED, utc_stamp(self._now()))
                + f" error=unlink-failed errno={exc.errno}"
            )
        except OSError:
            self._line(FAIL, f"{orphan.rel}: could not record the failed removal")

    def _copy_media(self) -> list[str]:
        """Copy the planned media into ``<dest>/media/``; return the failures."""
        if not self._media_transfers:
            return []
        failures: list[str] = []
        media_root = self.dest / MEDIA_SUBDIR
        if self.dry_run:
            for media in self._media_transfers:
                if not media.copy:
                    self._detail(
                        f"would skip {media.archive_name} — already archived with a "
                        "matching hash"
                    )
                    continue
                self._detail(
                    f"would copy {media.archive_name} ({media.size} bytes) to "
                    f"{media_root}"
                )
            for media in self._media_transfers:
                if media.protected:
                    self._detail(
                        f"would keep {media.archive_name} in place — a segment that "
                        "stays local references it"
                    )
            return failures

        try:
            media_root.mkdir(parents=True, exist_ok=True)
            os.chmod(str(media_root), self.dir_mode)
        except OSError as exc:
            for media in self._media_transfers:
                failures.append(media.archive_name)
                self._block_referencing(media.name, "media directory unwritable")
            self._line(
                FAIL,
                f"cannot create {media_root} ({exc}) — no media copied, the "
                "segment(s) referencing them stay local",
            )
            self._media_failures.append(f"{media_root}: cannot be created ({exc})")
            self._media_transfers = ()
            return failures

        survivors: list[MediaTransfer] = []
        for media in self._media_transfers:
            if not media.copy:
                self._detail(
                    f"{media.archive_name}: already archived with a matching hash — "
                    "not copied again"
                )
                survivors.append(media)
                continue
            try:
                self._copy_one(media.source_path, media_root / media.name)
            except (OSError, RuntimeError) as exc:
                self._detail(f"{media.archive_name}: {exc}")
                failures.append(media.archive_name)
                self._block_referencing(media.name, "media copy failed")
                self._line(
                    FAIL,
                    f"{media.archive_name}: copy failed ({exc}) — nothing deleted, "
                    "the segment referencing it stays local",
                )
                self._media_failures.append(f"{media.archive_name}: copy failed")
                continue
            self._detail(f"copied {media.archive_name} ({media.size} bytes)")
            survivors.append(media)
        self._media_transfers = tuple(survivors)
        return failures

    def _verify_media(self) -> list[str]:
        """Verify every archive media copy against the digest its reference records.

        The reference is the independent claim — reading the copy's hash and
        comparing it with a hash taken from the copy would prove nothing.  A copy
        that fails keeps its source file and withdraws the segment that names it.
        """
        mismatches: list[str] = []
        if self.dry_run or not self._media_transfers:
            return mismatches
        survivors: list[MediaTransfer] = []
        for media in self._media_transfers:
            try:
                actual = sha256_file(self._media_dest_path(media.name))
            except OSError as exc:
                self._detail(f"{media.archive_name}: archive copy unreadable ({exc})")
                mismatches.append(media.archive_name)
                self._block_referencing(media.name, "archive copy unreadable")
                self._media_failures.append(
                    f"{media.archive_name}: archive copy unreadable"
                )
                continue
            if actual != media.reference.sha256:
                mismatches.append(media.archive_name)
                self._block_referencing(media.name, "archive copy does not verify")
                self._line(
                    FAIL,
                    f"{media.archive_name}: the archive copy hashes to "
                    f"{actual[:16]}… but the reference records "
                    f"{media.reference.sha256[:16]}… — source kept, segment kept local",
                )
                self._media_failures.append(
                    f"{media.archive_name}: archive copy does not match the reference"
                )
                continue
            self._dest_hashes[media.archive_name] = actual
            survivors.append(media)
        self._media_transfers = tuple(survivors)
        return mismatches

    def _delete_media(self) -> tuple[list[str], int, int]:
        """Delete source media files that no remaining local segment references.

        Returns ``(failures, bytes_freed, files_deleted)``.

        The remaining-local set is computed here, from evidence, not from the plan:
        the segments that were never candidates (protected set), plus every frozen
        segment that is *still on disk* — withdrawn by a media defect, or a failed
        unlink — because such a segment still references its media from a tree that
        is meant to be replayable.  When any local file's references could not be
        read, nothing is deleted at all: "it references nothing" is a claim only a
        readable file can make.
        """
        if not self.media or not self._media_transfers:
            return [], 0, 0
        failures: list[str] = []
        if self._media_delete_withheld:
            self.outcome.media_withheld = len(self._media_transfers)
            self._line(
                SKIP,
                f"media deletion withheld — {self._media_delete_withheld}. "
                f"{len(self._media_transfers)} media file(s) stay local; their "
                "verified archive copies are in place",
            )
            self._media_failures.append(
                f"media deletion withheld: {self._media_delete_withheld}"
            )
            return failures, 0, 0

        still_local = set(self._protected_media)
        for candidate in self._frozen:
            # A frozen segment that is still on disk (a withdrawn one, or one whose
            # unlink failed) keeps the media it names, because that segment is meant
            # to stay replayable.  An inspection failure is not "it has gone": only
            # an established absence drops that protection, or the media delete
            # strips a segment that is still there.
            probe = inspect_path(candidate.path)
            if probe.unreadable:
                self._line(
                    FAIL,
                    f"{candidate.name}: cannot be inspected ({probe.error}) — the media "
                    "it references stays local",
                )
            if probe.unreadable or probe.regular:
                still_local.update(
                    reference.name
                    for reference in self._candidate_media.get(candidate.name, ())
                )

        media_root_real = pathlib.Path(os.path.realpath(self.source / MEDIA_SUBDIR))
        survivors: list[MediaTransfer] = []
        freed = 0
        deleted = 0
        for media in self._media_transfers:
            if media.archive_name not in self._dest_hashes:
                # Its archive copy never verified (step 7 said so): keep the source.
                failures.append(media.archive_name)
                survivors.append(media)
                continue
            if media.name in still_local:
                self.outcome.media_kept += 1
                survivors.append(media)
                continue
            if not self._deletable(media.source_path, media_root_real):
                self._detail(
                    f"{media.archive_name}: no longer a regular file in "
                    f"{self.source / MEDIA_SUBDIR} — kept"
                )
                failures.append(media.archive_name)
                survivors.append(media)
                continue
            try:
                os.unlink(str(media.source_path))
            except OSError as exc:
                self._detail(f"{media.archive_name}: unlink failed ({exc})")
                failures.append(media.archive_name)
                survivors.append(media)
                continue
            freed += media.size
            deleted += 1
        for name in failures:
            self._media_failures.append(f"{name}: media not deleted")
        for media in survivors:
            if media.name in still_local:
                self._line(
                    SKIP,
                    f"{media.archive_name}: kept local — a remaining local segment "
                    "references it (its archive copy is verified and registered)",
                )
        self._media_transfers = tuple(survivors)
        self.outcome.media_files = deleted
        self.outcome.media_bytes = freed
        return failures, freed, deleted

    def _fill_dry_run_media_totals(self) -> None:
        """Dry-run counters: what a real run would move and what it would keep.

        Honest about the withheld case: when a local reference set could not be
        read, a real run would copy the media and delete none of it, so promising
        deletions here would be the one number an operator plans on being wrong.
        """
        self.outcome.media_references = len(self._media_transfers)
        self.outcome.media_kept = sum(
            1 for media in self._media_transfers if media.protected
        )
        if self._media_delete_withheld:
            self.outcome.media_withheld = len(self._media_transfers)
            self.outcome.media_files = 0
            self.outcome.media_bytes = 0
            return
        self.outcome.media_files = sum(
            1 for media in self._media_transfers if not media.protected
        )
        self.outcome.media_bytes = sum(
            media.size for media in self._media_transfers if not media.protected
        )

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
        self._finalize_result()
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

        self._record_archived_references()

        line = (
            f"{utc_stamp()} files={self.outcome.files_moved} "
            f"bytes={self.outcome.bytes_moved} "
            f"scanned={self.outcome.bytes_scanned} "
            f"freed={self.outcome.bytes_freed} "
            f"skipped={self.outcome.files_skipped} "
            f"stale_sidecar={self.outcome.stale_sidecars} "
            f"media_files={self.outcome.media_files} "
            f"media_bytes={self.outcome.media_bytes} "
            f"media_kept={self.outcome.media_kept} "
            f"media_skipped={self.outcome.media_skipped} "
            f"media_withheld={self.outcome.media_withheld} "
            f"orphans_removed={self.outcome.orphans_removed} "
            f"orphan_bytes={self.outcome.orphan_bytes} "
            f"orphans_kept={self.outcome.orphans_kept} "
            f"archive_unreadable={self.outcome.archive_unreadable} "
            f"archive_unreadable_accepted={self.outcome.archive_unreadable_accepted} "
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

    def _finalize_result(self) -> None:
        """A media defect never passes as a clean run.

        Segments can still archive (that is the point of keeping the failure local
        to one segment), but the audit line and the exit code say ``media-failed``:
        an operator reading a green timer would never learn that a reference could
        not be moved.
        """
        if not self._media_failures:
            return
        self.outcome.failures = self.outcome.failures + tuple(self._media_failures)
        if self.outcome.result in (RESULT_OK, RESULT_NOTHING):
            self.outcome.result = RESULT_MEDIA_FAILED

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
        """Merge this run's verified hashes into ``<dest>/SHA256SUMS``."""
        return update_manifest(self.dest, self.file_mode, self._dest_hashes)

    def _record_archived_references(self) -> None:
        """Fold this run's archived segments into the archive reference index.

        Only reached with the opt-in, and only when this run already read the index
        (a run with no removal candidate never writes it): merging a partial view
        over a complete one is exactly the kind of quiet damage this must not do.
        The references are what the segment *records*, whether or not the media
        travelled, because that record is what the next run compares against.
        """
        if self._archive_index is None:
            return
        index = self._archive_index
        added = 0
        for name in list(self._dest_hashes):
            if not is_segment_name(name):
                continue
            try:
                info = os.lstat(str(self._dest_path(name)))
            except OSError:
                continue
            index.segments[name] = (info.st_size, info.st_mtime_ns)
            for media_name, values in self._candidate_media_digests.get(name, {}).items():
                for digest in values:
                    # The segment that just archived is the origin of every
                    # reference it records, and both halves are written in this one
                    # move: a reference folded in without its provenance would not
                    # merely lose the audit field, it would make the index this run
                    # writes unusable for the next one (review finding "Invalidated
                    # index").
                    index.record_reference(media_name, digest, name)
            for reference in self._candidate_media.get(name, ()):
                if not reference.sha256:
                    index.opaque.setdefault(
                        reference.name, "the reference carries no usable sha256"
                    )
            added += 1
        if not added:
            return
        try:
            write_archive_media_index(
                self.dest / MEDIA_REF_INDEX_NAME, index, self.file_mode
            )
        except OSError as exc:
            self._line(
                SKIP,
                f"{MEDIA_REF_INDEX_NAME}: could not be updated ({exc}) — the next run "
                "reads the new segments from the archive again",
            )
        else:
            self._detail(
                f"{MEDIA_REF_INDEX_NAME}: {added} newly archived segment(s) folded in"
            )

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
                    f"; {self.outcome.media_files} media file(s) "
                    f"({self.outcome.media_bytes} byte(s)) moved, "
                    f"{self.outcome.media_kept} kept local"
                    if self.media and (self.outcome.media_files or self.outcome.media_kept)
                    else ""
                )
                + (
                    f" — {self.outcome.stale_sidecars} stale .sha256 sidecar(s) "
                    "left in the source (see the [SKIP] line)"
                    if self.outcome.stale_sidecars
                    else ""
                )
                + (
                    f" — {self.outcome.orphans_removed} orphan media file(s) "
                    f"({self.outcome.orphan_bytes} byte(s)) removed for good, "
                    f"{self.outcome.orphans_kept} kept; see {ORPHAN_LOG_NAME}"
                    if self.outcome.orphans_removed or self.outcome.orphans_kept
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
            "media": self.media,
            "remove_orphan_media": self.remove_orphan_media,
            "age_gate_days": age_threshold_seconds(
                self.min_age_days, self.grace_minutes
            ) / SECONDS_PER_DAY,
            "result": self.outcome.result,
            "files_frozen": self.outcome.files_frozen,
            "files_moved": self.outcome.files_moved,
            "files_skipped": self.outcome.files_skipped,
            "stale_sidecars": self.outcome.stale_sidecars,
            "bytes_moved": self.outcome.bytes_moved,
            "bytes_scanned": self.outcome.bytes_scanned,
            "bytes_freed": self.outcome.bytes_freed,
            "media_references": self.outcome.media_references,
            "media_files": self.outcome.media_files,
            "media_bytes": self.outcome.media_bytes,
            "media_kept": self.outcome.media_kept,
            "media_skipped": self.outcome.media_skipped,
            "media_withheld": self.outcome.media_withheld,
            "orphans_removed": self.outcome.orphans_removed,
            "orphan_bytes": self.outcome.orphan_bytes,
            "orphans_kept": self.outcome.orphans_kept,
            "archive_unreadable": self.outcome.archive_unreadable,
            "archive_unreadable_accepted": self.outcome.archive_unreadable_accepted,
            "orphans_kept_reasons": [
                {"name": name, "reason": reason}
                for name, reason in self._orphan_kept
            ],
            "orphans": [
                {
                    "name": orphan.name,
                    "measured": orphan.measured,
                    "expected": list(orphan.expected_digests),
                    "archived": list(orphan.archived),
                    "segments": list(orphan.segments),
                    "size": orphan.size,
                }
                for orphan in sorted(self._orphan_media.values(), key=lambda o: o.name)
            ],
            "media_blocked_segments": sorted(self._blocked),
            "failures": list(self.outcome.failures),
            "steps": {name: status for name, status in self.results},
        }


def update_manifest(
    dest: pathlib.Path, file_mode: int, new_entries: dict[str, str]
) -> int:
    """Merge verified hashes into ``<dest>/SHA256SUMS``; return the entry count.

    Existing entries are preserved — re-hashing 33 GB every hour is not an
    option — but entries whose file is gone are pruned, so the manifest stays
    self-consistent; the result is sorted and written atomically.  Shared with
    ``scripts/backfill_archived_media.py``: an archive must have exactly one
    manifest, maintained by one implementation.
    """
    manifest = dest / SUMS_NAME
    entries: dict[str, str] = {}
    if manifest.is_file():
        text = manifest.read_text(encoding="utf-8", errors="replace")
        for raw in text.splitlines():
            parsed = _parse_sums_line(raw)
            if parsed is not None:
                entries[parsed[0]] = parsed[1]
    for name in [name for name in entries if not (dest / name).is_file()]:
        del entries[name]
    entries.update(new_entries)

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
        os.chmod(str(tmp), file_mode)
        os.replace(str(tmp), str(manifest))
    finally:
        if tmp.exists():
            try:
                os.unlink(str(tmp))
            except OSError:
                pass
    return len(entries)


def manifest_entry_name(name: str) -> str | None:
    """Return *name* when it is a safe manifest entry, else ``None``.

    Two shapes are allowed and nothing else: a bare archived filename (segments
    and their sidecars), and ``media/<name>`` where the name passes
    :func:`safe_media_name`.  A ``media/`` prefix with a separator, a ``..`` or
    whitespace in the tail is refused, so a corrupted or hand-edited manifest can
    never make this script touch anything outside the destination directory.
    """
    if not name or "\x00" in name:
        return None
    if "/" in name:
        tail = safe_media_name(name)
        return f"{MEDIA_SUBDIR}/{tail}" if tail else None
    if name.startswith(".") or name != os.path.basename(name):
        return None
    return name


def _parse_sums_line(line: str) -> tuple[str, str] | None:
    """Parse one ``sha256sum`` line into ``(name, digest)``, or ``None``."""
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
    checked = manifest_entry_name(name)
    if checked is None:
        return None
    return checked, digest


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
            "Archive rotated Guardian capture segments (*.jsonl.gz) — with the "
            "media files their image_media references point at — to a verified "
            "external archive, deleting a source file only after it hashes "
            "identically on both sides and no remaining local segment needs it."
        ),
        epilog=(
            "Exit codes: 0 success or nothing to do, 1 copy/verify/delete/media "
            "failure, 2 refused for safety (target not a mount point, missing "
            "source, no space). The active WAL is never touched, and media/ is "
            "entered only for a file a frozen segment references."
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
    parser.add_argument(
        "--no-media",
        dest="media",
        action="store_false",
        help=(
            "archive segments only and leave the media/ tree completely alone "
            "(the pre-2026-11-30 behaviour); by default every media file a frozen "
            "segment references moves with it"
        ),
    )
    parser.add_argument(
        "--accept-unreadable-archive-segment",
        action="append",
        default=[],
        metavar="SEGMENT",
        help=(
            "name an archived segment whose gzip body cannot be read; its unknown "
            "references stop every orphan removal otherwise. The acceptance is "
            "stored in <dest>/MEDIA_REF_INDEX.json for that exact file version "
            "(size + mtime), so a changed segment is doubt again. Repeatable, and "
            "only meaningful with --remove-orphan-media"
        ),
    )
    parser.add_argument(
        "--remove-orphan-media",
        action="store_true",
        help=(
            "OFF by default (issue #175). Remove an orphaned media file only when "
            "all three hold: it is a regular file directly under media/, its own "
            "digest matches NO archived reference for that name, and no local "
            "segment references it. Covers both populations: files a frozen segment "
            "names but no record describes, and files only the archive names (no "
            "local segment mentions them), which are swept even in a run with "
            "nothing to archive. Each removal is recorded in <dest>/ORPHAN-MEDIA.log "
            "and counted in ARCHIVE.log and --json; the bytes are UNRECOVERABLE. "
            "Without this flag a mismatching file and the segment that names it stay "
            "local exactly as before"
        ),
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
        media=args.media,
        remove_orphan_media=args.remove_orphan_media,
        accept_unreadable=args.accept_unreadable_archive_segment,
    )
    try:
        return archiver.run()
    except Exception as exc:  # noqa: BLE001 - report, never exit with a bare traceback
        print(f"  [{FAIL}] unexpected error: {exc!r}", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
