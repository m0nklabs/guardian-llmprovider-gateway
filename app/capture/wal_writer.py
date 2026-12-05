"""Append-only JSONL writer with rotation, retention, and integrity checksums.

The writer runs as a single background task that consumes from the
:class:`CaptureSink` queue and appends complete JSON lines (plain UTF-8, one
record per line) to the ACTIVE file.  When the file reaches
``max_file_bytes`` or ``max_file_age_seconds``, it is closed, renamed to its
completed name, and gzip-compressed atomically.  Each completed file gets a
SHA-256 checksum stored alongside it so Keanu can validate integrity.

Compression (since 2026-08-30, feedback C3): the ACTIVE file is PLAIN
``.jsonl`` so consumers can stream it line-by-line with standard tools
(``tail -f``, ``jq``, plain ``open()``) while the writer is mid-stream — the
previous stream-gzip active file raised ``EOFError`` for any reader that did
not special-case the missing gzip trailer.  Gzip compression happens ON
ROTATION: the closed plain file is renamed to its ``.jsonl.gz`` completed
name and compressed via a temp file + ``os.replace`` (atomic), so the final
artifact stays a clean single-member gzip for downstream gzip readers.
Legacy active files written by the previous stream-gzip writer are renamed
to a completed-style name at startup and never appended to.

Key invariants:
- One writer only (no concurrent file access).  Callers outside the writer
  task (the manual rotation endpoint runs ``rotate()`` in its own worker
  thread) are serialised against the writer by ``_fs_lock``.
- All writes are anchored beneath the capture root (no symlink traversal).
- The active file is plain UTF-8 JSONL (readable mid-write); completed
  files are single-member gzip (``.jsonl.gz``) readable by ``gzip`` or the
  crash-tolerant reader (which also reads plain files transparently).
- A completed segment is VERIFIED as a readable gzip stream at rotation time
  (issue #156), before it is registered with a ``.sha256`` sidecar.  A segment
  that fails verification keeps its bytes and gains a ``.jsonl.corrupt``
  marker instead: the readable prefix is the only surviving record of those
  requests, so it is never deleted, never renamed away and never silently
  certified.
- Rotation and retention are enforced atomically; a ``.sha256`` sidecar is
  never orphaned from its data file.
"""

from __future__ import annotations

import asyncio
import errno
import gzip
import hashlib
import json
import logging
import os
import shutil
import threading
import time
import zlib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from app.capture.config import CaptureConfig
from app.capture.schema import compute_record_auth
from app.capture.sink import CaptureEvent, CaptureSink

logger = logging.getLogger("Guardian.Capture.WAL")

ACTIVE_FILENAME = "guardian_capture_current.jsonl"
LEGACY_ACTIVE_FILENAME = "guardian_capture_current.jsonl.gz"
STATE_FILENAME = ".capture_state.json"
COMPLETED_PATTERN = "guardian_capture_{timestamp}_{seq}.jsonl.gz"

_GZIP_MAGIC = b"\x1f\x8b"

#: Suffix of the marker written next to a segment that failed verification.
#: ``with_suffix`` keeps it in the same family as the ``.sha256`` sidecar:
#: ``guardian_capture_<ts>_<n>.jsonl.corrupt`` next to ``..._.jsonl.gz``.
CORRUPT_MARKER_SUFFIX = ".corrupt"

#: Chunk size for the rotation-time decompress-verify (1 MiB matches the
#: compressor's copy chunk, so the verification is sequential disk I/O).
GZIP_VERIFY_CHUNK_BYTES = 1024 * 1024

#: Cap on the decompressed bytes materialised by a single ``zlib`` call.
#: ``decompressobj().decompress(data)`` without a limit builds the WHOLE
#: expanded payload of ``data`` before returning it: a single 1 MiB read of
#: repetitive JSON can expand up to ~1 GiB (gzip's ~1030:1 maximum ratio) in
#: one object, which would blow the gateway's memory while it verifies a
#: legacy segment (review finding 1, #156).  Feeding the input in capped
#: slices keeps peak memory at one 256 KiB piece plus the input chunk,
#: whatever the payload is.  Measured with ``tracemalloc`` on a 32 MiB
#: repetitive payload: 0.9 MiB peak capped, 77.5 MiB uncapped.
GZIP_VERIFY_MAX_OUTPUT_BYTES = 256 * 1024

#: Where a corrupt segment is reported from the marker payload.
ISSUE_156_URL = "https://github.com/m0nklabs/guardian-llmprovider-gateway/issues/156"


def _is_gzip_file(path: Path) -> bool:
    """True when the file starts with the gzip magic bytes.

    NB: this is a *header* check only.  A truncated or partially rewritten
    stream also starts with these two bytes, which is why it must never be
    used to conclude that a segment is readable — see
    :func:`_verify_gzip_stream` (issue #156).
    """
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == _GZIP_MAGIC
    except OSError:
        return False


def _decompress_capped(
    decompressor,
    chunk: bytes,
    *,
    max_output: int = GZIP_VERIFY_MAX_OUTPUT_BYTES,
):
    """Yield ``chunk``'s decompressed output in pieces of at most ``max_output``.

    ``zlib.decompressobj().decompress(data)`` materialises the entire expanded
    payload of ``data`` before it returns, so a small compressed read of
    highly repetitive content can allocate hundreds of megabytes at once
    (review finding 1).  Passing ``max_length`` caps the output per call and
    leaves the unprocessed input in ``unconsumed_tail``; feeding that back
    until the input is consumed keeps peak memory bounded while still
    counting every decompressed byte exactly once.

    The caller keeps ownership of ``decompressor``: it must inspect ``eof``
    and ``unused_data`` itself after the pieces are exhausted.
    """
    while True:
        piece = decompressor.decompress(chunk, max_output)
        if piece:
            yield piece
        if decompressor.eof:
            return
        if decompressor.unconsumed_tail:
            chunk = decompressor.unconsumed_tail
            continue
        if len(piece) == max_output:
            # Output was capped with no input left: zlib still holds state to
            # drain, so keep pulling with an empty feed instead of returning.
            chunk = b""
            continue
        return


def _describe_oserror(exc: OSError) -> str:
    """A *usable* description of ``exc`` for a :class:`RotationResult`.

    Three real shapes stringify to nothing useful: ``OSError()`` -> ``""``,
    ``OSError("")`` -> ``""``, and ``OSError(errno.EIO)`` -> ``"5"``.  A failed
    rotation must name a cause (the API reports this as ``error``), so those
    become the class name plus the errno name rather than an empty string, a
    bare number, or a constructor that refuses to build.
    """
    text = str(exc).strip()
    err_no = getattr(exc, "errno", None)
    if err_no is None and exc.args and isinstance(exc.args[0], int):
        # ``OSError(5)`` keeps the number in ``args`` and leaves ``errno`` None.
        err_no = exc.args[0]
    if text and not (err_no is not None and text.isdigit()):
        return text
    if err_no is not None:
        name = errno.errorcode.get(err_no)
        suffix = f" {name}" if name else ""
        return f"{type(exc).__name__} (errno {err_no}{suffix}, no message)"
    return f"{type(exc).__name__} (no message)"


def _count_complete_lines(piece: bytes, *, continuing_line: bool) -> tuple[int, bool]:
    """Count the complete non-blank lines in ``piece``; update the carry flag.

    ``continuing_line`` says whether the bytes before ``piece`` already belong
    to an unfinished line, so the first line ending inside ``piece`` closes
    that record.  Only the FLAG travels between pieces, never the text:
    keeping the unfinished record in memory and re-splitting it against every
    following piece made a segment holding one huge JSONL record cost that
    record's size again per piece — the same unbounded-growth failure as the
    uncapped decompress, one layer deeper (review finding, #156).

    Returns ``(complete_lines, trailing_line_has_content)``.  ``strip()`` is
    applied per piece, so the transient copies stay bounded by the chunk size
    instead of by the record length.
    """
    parts = piece.split(b"\n")
    complete = 0
    for line in parts[:-1]:
        if continuing_line or line.strip():
            complete += 1
        continuing_line = False
    if parts[-1].strip():
        continuing_line = True
    return complete, continuing_line


def _verify_gzip_stream(path: Path, *, expected_plain_bytes: int | None = None) -> str | None:
    """Verify that ``path`` is a complete, readable gzip stream.

    Every member must decompress to its trailer: gzip header, every deflate
    block, and the trailing CRC-32/ISIZE that zlib checks when it reaches the
    end of a stream — the same acceptance rule as ``gzip -t``.  Concatenated
    members are valid gzip (RFC 1952) and are read transparently, because the
    previous stream-gzip writer appended a fresh member on every restart
    (``_open_active_file``: "a pre-existing file (restart) gets a fresh gzip
    member, which is valid multi-member gzip"); such a file is a legitimate
    artifact and must not be flagged.

    Returns ``None`` when the whole artifact is readable, otherwise a short
    reason a log line and a marker can carry.

    ``expected_plain_bytes`` closes the one hole a decompress alone cannot:
    a compressor that read a short source produces a *self-consistent* stream
    whose payload is simply wrong (no CRC failure, ``eof`` reached, no
    exception), so a stream that decodes cleanly but is not the size of the
    plain segment it came from is reported instead of being blessed.
    """
    payload_bytes = 0
    members = 0
    try:
        with open(path, "rb") as handle:
            header = handle.read(len(_GZIP_MAGIC))
            if header != _GZIP_MAGIC:
                return f"not gzip: starts with {header!r}, not the gzip magic bytes"
            handle.seek(0)
            pending = b""
            while True:
                decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                member_payload = 0
                chunk = pending or handle.read(GZIP_VERIFY_CHUNK_BYTES)
                pending = b""
                if not chunk:
                    break
                while True:
                    for piece in _decompress_capped(decompressor, chunk):
                        member_payload += len(piece)
                    if decompressor.eof:
                        break
                    chunk = handle.read(GZIP_VERIFY_CHUNK_BYTES)
                    if not chunk:
                        return (
                            f"truncated deflate stream: member {members + 1} has no "
                            f"gzip trailer after "
                            f"{payload_bytes + member_payload} decompressed bytes"
                        )
                payload_bytes += member_payload
                members += 1
                # Either the tail of this read belongs to the next member, or
                # the next read starts on a member boundary.
                rest = decompressor.unused_data or handle.read(GZIP_VERIFY_CHUNK_BYTES)
                if not rest:
                    break
                if len(rest) < len(_GZIP_MAGIC):
                    # A member can end one byte before a read boundary, leaving
                    # ``unused_data`` holding only the FIRST magic byte of the
                    # next member.  Complete the header before judging it, or a
                    # valid concatenated stream is rejected as garbage
                    # (review finding 3).
                    rest += handle.read(len(_GZIP_MAGIC) - len(rest))
                if not rest.startswith(_GZIP_MAGIC):
                    return (
                        f"{len(rest)} unexpected bytes after the gzip trailer "
                        f"of member {members}"
                    )
                pending = rest
    except zlib.error as exc:  # invalid block type, bad CRC, not gzip, …
        return f"invalid gzip stream: {exc}"
    except OSError as exc:
        return f"unreadable: {exc.strerror or exc}"

    if expected_plain_bytes is not None and payload_bytes != expected_plain_bytes:
        return (
            f"decompressed payload is {payload_bytes} B but the plain segment "
            f"held {expected_plain_bytes} B"
        )
    return None


@dataclass
class WALWriterMetrics:
    """Metrics tracked by the WAL writer."""

    files_written: int = 0
    bytes_written: int = 0
    write_failures: int = 0
    files_rotated: int = 0
    files_retired: int = 0  # removed by retention
    checksum_failures: int = 0
    #: Completed segments that failed rotation-time gzip verification and were
    #: kept in place (issue #156).  Counted in addition to ``files_rotated``:
    #: the file was produced, but its contents are not readable.
    segments_corrupt: int = 0


class RotationStatus(str, Enum):
    """Outcome of one rotation attempt (issue #168).

    ``rotate()`` used to signal every outcome with ``None``, so a caller could
    not tell "there was nothing to rotate" from "the rotation failed" — both
    looked like success.  Each caller now receives exactly one of these.
    """

    #: A completed ``.jsonl.gz`` segment was produced; ``RotationResult.path``
    #: names it.
    ROTATED = "rotated"
    #: The active file is open but holds no bytes — the ordinary no-op.
    EMPTY = "empty"
    #: No active file is open: the writer never opened one, or the last open
    #: failed.  Nothing was attempted, so nothing failed.
    NOT_OPEN = "not_open"
    #: The rotation was attempted and raised; ``RotationResult.error`` says why.
    FAILED = "failed"


@dataclass(frozen=True)
class RotationResult:
    """What :meth:`CaptureWALWriter.rotate` did (issue #168).

    The invariants are enforced at construction, so an impossible result
    cannot be built and ``rotated: true`` in the API can never mean "there is
    no rotated file":

    - ``ROTATED`` carries a real ``path`` and no ``error``;
    - ``FAILED`` carries an ``error`` and no ``path`` — an empty message is
      normalised into a usable one rather than rejected, because the failure
      path must never raise (see ``__post_init__``);
    - ``EMPTY`` and ``NOT_OPEN`` carry neither.

    A segment that was produced but failed verification is ``ROTATED``: the
    file exists and is kept (with its corrupt marker), which is what the path
    reports.  ``FAILED`` therefore never hides a file the caller can use — see
    :meth:`CaptureWALWriter._rotate_file_sync`.
    """

    status: RotationStatus
    #: Completed segment path; set only for ``ROTATED``.
    path: str | None = None
    #: The ``OSError`` text; set only for ``FAILED``.
    error: str | None = None

    def __post_init__(self) -> None:
        if self.status is RotationStatus.ROTATED:
            if not self.path:
                raise ValueError("a rotated segment must report its path")
            if self.error is not None:
                raise ValueError("a rotated segment must not report an error")
            return
        if self.status is RotationStatus.FAILED:
            if self.path is not None:
                raise ValueError("a failed rotation must not report a path")
            # Normalise here, never demand: ``OSError()`` and ``OSError("")``
            # are real, and ``str()`` of them is empty.  Raising from the
            # failure path would make ``rotate()`` violate its "never raises
            # for a failed rotation" contract exactly where the writer task
            # relies on it, so an empty message becomes a usable one instead
            # of a ``ValueError``.  ``_rotate_file_sync`` passes the better
            # class-name fallback; this is the backstop.
            if not (self.error or "").strip():
                object.__setattr__(self, "error", "rotation failed (no message)")
            return
        if self.path is not None or self.error is not None:
            raise ValueError(
                f"{self.status.value} carries neither a path nor an error"
            )

    @property
    def rotated(self) -> bool:
        """True only when a completed segment path was produced."""
        return self.status is RotationStatus.ROTATED


class CaptureWALWriter:
    """Single-background-writer append-only JSONL capture sink.

    Lifecycle:
    1. Construct with a :class:`CaptureSink` and :class:`CaptureConfig`.
    2. Call :meth:`start` (asynchronously) to begin consuming events.
    3. Call :meth:`stop` to flush and shut down cleanly.

    The writer is fail-open: any I/O error is logged and the event is
    counted as a write failure, but the writer continues operating.
    """

    def __init__(
        self,
        sink: CaptureSink,
        config: CaptureConfig,
    ) -> None:
        self._sink = sink
        self._config = config
        self._metrics = WALWriterMetrics()
        self._task: asyncio.Task | None = None
        self._stopping = False

        # Serialises the writer's mutating filesystem steps: write, rotate
        # (close/rename/compress/verify/reopen) and retention.  The writer
        # task runs each of them in a worker thread (``asyncio.to_thread``)
        # and the manual rotation endpoint runs ``rotate()`` in *another*
        # worker thread, so without this a rotation can close and rename the
        # active file underneath an in-flight write, and two rotations can
        # chase the same completed name (issue #156, Q2).
        # Reentrant: ``rotate()`` holds it across the whole sequence and the
        # methods it calls re-enter it on the same thread.  ``stop()``'s
        # best-effort ``_close_active_file`` deliberately does NOT take it —
        # that runs on the event loop and must never wait for a compression.
        self._fs_lock = threading.RLock()

        # File rotation state
        self._rotation_seq = 0
        self._active_file: Path | None = None
        self._active_fd = None  # raw file descriptor for append-only writes
        self._active_file_size = 0  # plain byte count used for rotation thresholds
        self._active_file_start = 0.0  # monotonic time of file (re)open

        # State file (persisted across restarts)
        self._state_path = Path(config.capture_root) / STATE_FILENAME
        self._state: dict[str, Any] = {}

        # Capture root
        self._capture_root = Path(config.capture_root)

    # ── Lifecycle ──────────────────────────────────────────────────────

    def get_write_path(self) -> Path:
        """Return the capture root, validated and anchored (no symlink escape)."""
        root = self._capture_root.resolve()
        return root

    async def start(self) -> None:
        """Start the background writer task."""
        if self._task is not None and not self._task.done():
            logger.warning("Capture WAL writer already started")
            return

        root = self.get_write_path()
        try:
            root.mkdir(parents=True, exist_ok=True)
            os.chmod(str(root), self._config.directory_mode)
        except OSError as exc:
            logger.error("Failed to create capture root %s: %s — disabling capture writer", root, exc)
            self._metrics.write_failures += 1
            return

        # Load persisted state, then run the idempotent startup sweep
        # (temp cleanup, leftover compression, legacy active migration)
        # before any event can be written.
        self._load_state()
        try:
            self._sweep_startup()
        except Exception as exc:  # defensive: the sweep must never block startup
            logger.warning("Capture startup sweep failed (continuing): %s", exc)

        self._stopping = False
        self._sink.register_consumer()
        self._task = asyncio.create_task(self._run(), name="capture-wal-writer")
        logger.info("Capture WAL writer started (root=%s, max_file_bytes=%d, max_file_age=%ds, retention=%dd)",
                     root, self._config.max_file_bytes, self._config.max_file_age_seconds,
                     self._config.retention_days)

    async def stop(self) -> None:
        """Signal the writer to drain and stop."""
        if self._task is None:
            return
        self._stopping = True
        self._sink.close()
        try:
            await asyncio.wait_for(self._task, timeout=10.0)
        except asyncio.TimeoutError:
            logger.warning("Capture WAL writer did not stop within 10s — cancelling")
            self._task.cancel()
            with __import__("contextlib").suppress(asyncio.CancelledError):
                await self._task
        finally:
            self._sink.unregister_consumer()
            self._close_active_file()
            logger.info("Capture WAL writer stopped (files_written=%d, bytes_written=%d, write_failures=%d)",
                        self._metrics.files_written, self._metrics.bytes_written, self._metrics.write_failures)

    # ── State persistence ──────────────────────────────────────────────

    def _load_state(self) -> None:
        """Load persisted rotation/retention state from disk."""
        if not self._state_path.exists():
            self._state = {"rotation_seq": 0, "started_at": time.time()}
            return
        try:
            with open(self._state_path, "r") as f:
                self._state = json.load(f)
            self._rotation_seq = int(self._state.get("rotation_seq", 0))
        except Exception:
            self._state = {"rotation_seq": 0, "started_at": time.time()}
            self._rotation_seq = 0

    def _save_state(self) -> None:
        """Persist rotation/retention state to disk."""
        state_path = self._state_path
        tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
        try:
            with open(tmp_path, "w") as f:
                json.dump(self._state, f, indent=2)
            os.replace(str(tmp_path), str(state_path))
        except OSError:
            pass

    # ── Startup sweep (migration + crash hardening) ────────────────────

    def _next_completed_path(self, timestamp: int) -> tuple[Path, int]:
        """Return a free completed-file path and its sequence number.

        Bumps the sequence until the name is not already taken (guards
        against collisions after a state reset or a same-second rotation).
        """
        seq = self._state.get("rotation_seq", 0) + 1
        candidate: Path | None = None
        for _ in range(1000):
            path = self._capture_root / COMPLETED_PATTERN.format(timestamp=timestamp, seq=seq)
            if not path.exists():
                candidate = path
                break
            seq += 1
        if candidate is None:  # pragma: no cover — 1000 collisions is pathological
            candidate = self._capture_root / COMPLETED_PATTERN.format(
                timestamp=timestamp, seq=f"{seq}-{os.getpid()}")
        return candidate, seq

    def _compress_atomically_sync(self, src_path: Path, dst_path: Path) -> None:
        """Gzip-compress ``src_path`` into ``dst_path`` atomically.

        The gzip data is written to ``<dst_path>.tmp`` in the same directory
        and then ``os.replace``d over ``dst_path``.  The source file is NOT
        removed; callers decide whether to unlink it.  Raises OSError on
        failure (after cleaning up the temp file).
        """
        tmp_path = dst_path.with_name(dst_path.name + ".tmp")
        try:
            with open(src_path, "rb") as src, open(tmp_path, "wb") as dst:
                # filename="" keeps the gzip header free of the temp name;
                # mtime=0 keeps the output deterministic.
                with gzip.GzipFile(filename="", mode="wb", fileobj=dst,
                                   compresslevel=6, mtime=0) as gz:
                    shutil.copyfileobj(src, gz, length=1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(str(tmp_path), str(dst_path))
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _write_sidecar(self, data_path: Path) -> str:
        """Write the ``.sha256`` sidecar for ``data_path`` and return the hash."""
        checksum = self._compute_file_checksum(data_path)
        checksum_path = data_path.with_suffix(".sha256")
        with open(checksum_path, "w") as f:
            f.write(f"{checksum}  {data_path.name}\n")
        os.chmod(str(checksum_path), self._config.file_mode)
        return checksum

    def _sweep_startup(self) -> None:
        """Idempotent startup hardening (migration + crash recovery).

        (a) Delete stale ``*.tmp`` leftovers in the capture root (a previous
            crash during an atomic write/compress can leave them).
        (b) Compress leftover plain completed files: a
            ``guardian_capture_{ts}_{seq}.jsonl`` without its ``.gz``, or a
            crash mid-rotation that left plain bytes under a ``.jsonl.gz``
            name (renamed but not yet compressed).
        (c) Migrate a LEGACY active file ``guardian_capture_current.jsonl.gz``
            (written by the previous stream-gzip writer): rename it as-is to
            a completed-style name (timestamp from its mtime, next
            rotation_seq from state).  It is no longer the active file and
            is never appended to.

        Every step is best-effort: failures are logged and counted, never
        raised (fail-open).
        """
        root = self._capture_root
        if not root.is_dir():
            return

        # (a) stale temp files
        try:
            for entry in root.glob("*.tmp"):
                try:
                    entry.unlink()
                    logger.info("Startup sweep: removed stale temp file %s", entry.name)
                except OSError as exc:
                    logger.warning("Startup sweep: could not remove temp file %s: %s", entry.name, exc)
        except OSError as exc:
            logger.warning("Startup sweep: failed to list capture root for temp cleanup: %s", exc)

        # (b) leftover plain completed files
        try:
            leftovers = sorted(root.glob("guardian_capture_*.jsonl*"))
        except OSError as exc:
            logger.warning("Startup sweep: failed to list capture root: %s", exc)
            leftovers = []
        for entry in leftovers:
            name = entry.name
            if name in (ACTIVE_FILENAME, LEGACY_ACTIVE_FILENAME):
                continue
            if name.endswith((".sha256", ".tmp", CORRUPT_MARKER_SUFFIX)):
                continue
            if not entry.is_file():
                continue
            marker = entry.with_suffix(CORRUPT_MARKER_SUFFIX)
            if marker.is_file():
                # This data file already failed rotation-time verification and
                # was flagged.  Re-compressing it would wrap the damaged bytes
                # in a fresh gzip container and hand them a checksum — i.e.
                # rewrite the forensic evidence and certify garbage (review
                # finding 2).  The bytes and the marker are the evidence; both
                # are left exactly as they are for the operator to decide on.
                logger.warning(
                    "Startup sweep: %s is marked corrupt (%s) — left untouched",
                    name, marker.name)
                continue
            if _is_gzip_file(entry):
                # Already a gzip artifact: left alone.  The sweep only verifies
                # what it produces itself — decompressing every segment on
                # every start would turn startup into an O(capture bytes) scan.
                continue
            try:
                if name.endswith(".gz"):
                    # Plain bytes under a .gz name: rotation crashed between
                    # rename and compression — compress in place.
                    target = entry
                    source = None
                else:
                    # Plain completed file without its .gz.
                    target = entry.with_suffix(".jsonl.gz")
                    source = entry
                try:
                    plain_bytes: int | None = entry.stat().st_size
                except OSError:
                    plain_bytes = None
                self._compress_atomically_sync(entry, target)
                if source is not None:
                    source.unlink(missing_ok=True)
                checksum = self._seal_segment_sync(target, expected_plain_bytes=plain_bytes)
                os.chmod(str(target), self._config.file_mode)
                self._metrics.files_rotated += 1
                if checksum is None:
                    logger.error("Startup sweep: produced segment %s is corrupt — kept in place",
                                 target.name)
                else:
                    logger.info("Startup sweep: compressed leftover plain capture file -> %s", target.name)
            except OSError as exc:
                logger.warning("Startup sweep: could not compress leftover %s: %s", entry.name, exc)

        # (c) legacy gzip active file — rename as-is, never append
        legacy = root / LEGACY_ACTIVE_FILENAME
        if legacy.is_file():
            try:
                if _is_gzip_file(legacy):
                    mtime = int(legacy.stat().st_mtime)
                    target, seq = self._next_completed_path(mtime)
                    self._rotation_seq = seq
                    self._state["rotation_seq"] = seq
                    os.replace(str(legacy), str(target))
                    # A legacy active file is the one artifact this sweep
                    # renames *without* rewriting it, so it is also the one
                    # that can already be a truncated stream (the legacy
                    # writer appended to a live gzip member).  Verify it
                    # before certifying it with a sidecar (#156).
                    checksum = self._seal_segment_sync(target)
                    os.chmod(str(target), self._config.file_mode)
                    self._metrics.files_rotated += 1
                    self._save_state()
                    if checksum is None:
                        logger.error(
                            "Startup sweep: migrated legacy active file %s does not "
                            "decompress — kept in place with a .corrupt marker", target.name)
                    else:
                        logger.info(
                            "Startup sweep: renamed legacy gzip active file -> %s (never appended to)",
                            target.name)
                else:
                    # Even older plain active leftover: archive it as gzip.
                    mtime = int(legacy.stat().st_mtime)
                    target, seq = self._next_completed_path(mtime)
                    self._rotation_seq = seq
                    self._state["rotation_seq"] = seq
                    try:
                        plain_bytes = legacy.stat().st_size
                    except OSError:
                        plain_bytes = None
                    self._compress_atomically_sync(legacy, target)
                    legacy.unlink(missing_ok=True)
                    checksum = self._seal_segment_sync(target, expected_plain_bytes=plain_bytes)
                    os.chmod(str(target), self._config.file_mode)
                    self._metrics.files_rotated += 1
                    self._save_state()
                    if checksum is None:
                        logger.error(
                            "Startup sweep: migrated legacy plain active file -> %s is "
                            "corrupt — kept in place with a .corrupt marker", target.name)
                    else:
                        logger.info(
                            "Startup sweep: compressed legacy plain active file -> %s (never appended to)",
                            target.name)
            except OSError as exc:
                logger.warning("Startup sweep: could not migrate legacy active file: %s", exc)

    # ── File management ────────────────────────────────────────────────

    def _terminate_partial_line_sync(self, active_path: Path) -> None:
        """Ensure an existing active file ends with a newline before appending.

        A crash mid-write can leave a partial record without its trailing
        newline.  Appending after it would join the partial record and the
        next record into one corrupt line.  Terminating the partial line
        isolates it: the reader drops the incomplete record and every
        subsequent record stays parseable.  (This replaces the gzip-member
        isolation of the previous stream-gzip format.)
        """
        try:
            size = active_path.stat().st_size
            if size == 0:
                return
            with open(active_path, "rb") as fh:
                fh.seek(-1, os.SEEK_END)
                last = fh.read(1)
            if last != b"\n":
                with open(active_path, "ab") as fh:
                    fh.write(b"\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                logger.warning("Terminated partial trailing record in %s (crash recovery)",
                               active_path.name)
        except OSError:
            pass  # fail-open: worst case one appended record joins a partial line

    def _open_active_file(self) -> None:
        """Open (or reopen) the active JSONL file for append-only writes."""
        root = self.get_write_path()
        active_path = root / ACTIVE_FILENAME

        # Security: ensure the file path is within the capture root
        # (prevents symlink traversal if the path is manipulated)
        try:
            resolved = active_path.resolve()
            if not str(resolved).startswith(str(root.resolve())):
                logger.error("Active file path escapes capture root — refusing to open")
                self._metrics.write_failures += 1
                return
        except OSError:
            pass

        try:
            # Isolate any partial trailing record left by a crash BEFORE
            # appending (plain text has no gzip-member boundaries to rely on).
            if active_path.exists():
                self._terminate_partial_line_sync(active_path)
            # Open with O_APPEND for atomic appends; create if needed.
            # Binary mode: records are plain UTF-8 JSON lines.
            fd = os.open(
                str(active_path),
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                self._config.file_mode,
            )
            os.chmod(str(active_path), self._config.file_mode)
            self._active_fd = os.fdopen(fd, "ab")
            self._active_file = active_path
            # Rotation thresholds count the plain file's byte size directly;
            # seed from the on-disk size so a restarted writer rotates on the
            # real file size, not just this session's appended bytes.
            try:
                self._active_file_size = active_path.stat().st_size
            except OSError:
                self._active_file_size = 0
            self._active_file_start = time.monotonic()
            logger.debug("Opened active capture file: %s (size=%d)", active_path, self._active_file_size)
        except OSError as exc:
            logger.error("Failed to open active capture file %s: %s", active_path, exc)
            self._metrics.write_failures += 1
            self._active_fd = None
            self._active_file = None

    def _close_active_file(self) -> None:
        """Close the active file without rotating."""
        if self._active_fd is not None:
            try:
                self._active_fd.close()
            except Exception:
                pass
            self._active_fd = None
        self._active_file = None
        # Keep the size/start consistent: a closed file has no pending bytes.
        # (Bug: after an automatic rotation the stale size made rotate()
        # refuse to rotate the already-rotated data and report None.)
        self._active_file_size = 0
        self._active_file_start = 0.0

    def rotate(self) -> RotationResult:
        """Force rotation of the active file.

        Returns a :class:`RotationResult` naming the rotated (.gz) file, or
        why there is none.  The three situations the old ``str | None`` value
        collapsed are separable by the caller (issue #168): nothing to rotate
        (``EMPTY``), no active file at all (``NOT_OPEN``) and a rotation that
        failed (``FAILED``).

        Also called from the manual rotation endpoint (``POST
        /api/capture/rotate`` → ``asyncio.to_thread(writer.rotate)``), i.e.
        from a worker thread the writer task does not control: the whole
        close/rename/compress/reopen sequence runs under ``_fs_lock`` so no
        write can slip into a segment that is being compressed (issue #156).

        Never raises for a failed rotation: the failure is reported as
        ``FAILED`` so the writer task (which calls
        :meth:`_rotate_file_sync` directly) cannot be killed by one.
        """
        with self._fs_lock:
            if self._active_file is None:
                return RotationResult(RotationStatus.NOT_OPEN)
            if self._active_file_size == 0:
                return RotationResult(RotationStatus.EMPTY)
            result = self._rotate_file_sync()
            # Re-open a new active file for subsequent writes
            self._open_active_file()
            return result

    def _needs_rotation(self) -> bool:
        """Check if the active file needs rotation (size or age limit)."""
        if self._active_file is None or self._active_file_size == 0:
            return False
        if self._active_file_size >= self._config.max_file_bytes:
            return True
        if time.monotonic() - self._active_file_start >= self._config.max_file_age_seconds:
            return True
        return False

    def _count_readable_records(self, path: Path) -> int:
        """Count the complete JSONL records in the recoverable prefix of ``path``.

        Runs only on the failure path and reports the number an operator needs
        to decide what a corrupt segment is still worth (issue #156: "73
        readable lines").

        **What counts is defined by the reader that will be used to recover
        the data**, not by what a lenient parse could scrape together:
        ``gzip_reader.iter_records()`` — the crash-tolerant reader behind
        ``guardianctl export``, ``keanu_redact`` and ``capture_query`` —
        yields newline-terminated records only and DROPS an unterminated tail,
        both in its plain path ("unterminated tail (if any) is dropped") and
        at a truncated gzip member ("drop any unterminated partial record
        (crash tail)").  So this counts complete, non-blank, newline-terminated
        lines and drops the trailing tail, like the reader — while carrying
        the unfinished line across a CLEAN member boundary, where the reader
        concatenates it.  Where the prefix stops being readable (a corrupt
        member followed by more members) the counter stops at the damage while
        the reader resynchronises, so the reported number can be lower than
        what the reader could still extract, never higher.

        Counting the tail instead would OVERSTATE recoverability: a segment
        ending in ``{"seq":1}\n{"seq":`` has one recoverable record, and a
        valid-JSON tail without its newline is not handed back by any bundled
        tool either (a ``json.loads``-style check would still promise a record
        the reader never yields, and it would need a size policy for records
        larger than any prefix cap — capture records carry request/response
        bodies, so no cap is safe).  ``tests`` pin this against the reader
        itself, not against a constant.

        Decompression is capped per call, because the content is by definition
        of unknown expansion, and it spans every complete gzip member: a
        truncated FINAL member must not hide the records in the members before
        it (that is the legacy crash shape this count exists for).  The
        unfinished line is tracked as a flag, never as text, so a single
        enormous record costs no memory either.  Never raises — an unreadable
        file simply reports 0.
        """
        records = 0
        # Only whether an unfinished line still holds content is carried; the
        # text itself is never buffered (see ``_count_complete_lines``).  The
        # final value is never turned into a record: an unterminated tail is
        # dropped, like the reader does.
        partial_line = False
        try:
            with open(path, "rb") as handle:
                pending = b""
                while True:
                    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    chunk = pending or handle.read(GZIP_VERIFY_CHUNK_BYTES)
                    pending = b""
                    if not chunk:
                        break
                    died = False
                    while True:
                        try:
                            for piece in _decompress_capped(decompressor, chunk):
                                complete, partial_line = _count_complete_lines(
                                    piece, continuing_line=partial_line)
                                records += complete
                        except zlib.error:
                            died = True
                            break  # the prefix before this chunk is what survives
                        if decompressor.eof:
                            break
                        chunk = handle.read(GZIP_VERIFY_CHUNK_BYTES)
                        if not chunk:
                            died = True
                            break
                    if died or not decompressor.eof:
                        break
                    # This member is complete; another one may follow (the
                    # legacy writer appended a member per restart), so keep
                    # counting instead of stopping at the first boundary.
                    rest = decompressor.unused_data or handle.read(GZIP_VERIFY_CHUNK_BYTES)
                    if not rest:
                        break
                    if len(rest) < len(_GZIP_MAGIC):
                        rest += handle.read(len(_GZIP_MAGIC) - len(rest))
                    if not rest.startswith(_GZIP_MAGIC):
                        break
                    pending = rest
                    # The carry crosses a CLEAN member boundary: the legacy
                    # writer appended a member per restart, and the reader
                    # concatenates a record that a clean boundary splits (it
                    # only drops the partial when it detects a header while
                    # the current member has not reached its trailer).
        except OSError:
            pass
        return records

    def _mark_corrupt_sync(self, data_path: Path, problem: str) -> None:
        """Flag a segment that failed verification and report it loudly.

        The segment itself is left exactly where it is: its readable prefix is
        the only surviving record of the requests it holds.  The marker pairs
        with it (``<name>.jsonl.corrupt`` next to ``<name>.jsonl.gz``) so the
        operator — and anything scanning the capture root — sees the defect
        without decompressing months-old data.
        """
        self._metrics.segments_corrupt += 1
        try:
            size = data_path.stat().st_size
        except OSError:
            size = 0
        marker = data_path.with_suffix(CORRUPT_MARKER_SUFFIX)
        payload = {
            "segment": data_path.name,
            "detected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "failure": problem,
            "size_bytes": size,
            "readable_records": self._count_readable_records(data_path),
            "action": "kept in place; the readable prefix is the only surviving record",
            "issue": ISSUE_156_URL,
        }
        try:
            with open(marker, "w") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.chmod(str(marker), self._config.file_mode)
        except OSError as exc:
            logger.error("Could not write corrupt-segment marker %s: %s", marker.name, exc)
        logger.error(
            "CAPTURE SEGMENT CORRUPT — %s (%d B) failed rotation-time gzip "
            "verification: %s. The segment is KEPT IN PLACE (marker %s, %d "
            "readable record(s)); its readable prefix is the only surviving "
            "record of those requests. Do not delete it without operator "
            "sign-off. See %s",
            data_path.name, size, problem, marker.name,
            payload["readable_records"], ISSUE_156_URL,
        )

    def _seal_segment_sync(
        self, data_path: Path, *, expected_plain_bytes: int | None = None
    ) -> str | None:
        """Verify a freshly completed segment, then register its checksum.

        Returns the segment's SHA-256, or ``None`` when it did not verify as a
        complete readable gzip stream.  On failure the segment is marked
        corrupt and the failure is counted and logged; it is **not** deleted,
        not renamed away and gets **no** ``.sha256`` sidecar.

        No sidecar on failure is deliberate: a checksum is a claim about the
        bytes, and a sidecar next to an unreadable segment is exactly the
        signal that made the three segments in issue #156 look registered and
        healthy.  The marker says what is true instead.
        """
        problem = _verify_gzip_stream(data_path, expected_plain_bytes=expected_plain_bytes)
        if problem is not None:
            self._mark_corrupt_sync(data_path, problem)
            return None
        return self._write_sidecar(data_path)

    def _recover_failed_rotation(self, active_path: Path, completed_path: Path,
                                 plain_bytes: int | None = None) -> None:
        """Best-effort recovery after a failed rotation (fail-open, no data loss).

        - remove any leftover temp file;
        - if the data was renamed but not yet compressed (still plain under
          the ``.gz`` name), move it back to the active slot so the next
          rotation attempt can retry;
        - if compression already succeeded, VERIFY the produced segment before
          certifying it: gzip bytes are not proof of a readable stream, and a
          corrupt one is marked corrupt and kept instead of being counted as a
          clean rotation (issue #156).
        """
        tmp_path = completed_path.with_name(completed_path.name + ".tmp")
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

        if not completed_path.exists():
            return
        if not _is_gzip_file(completed_path):
            if not active_path.exists():
                try:
                    os.replace(str(completed_path), str(active_path))
                    logger.warning("Rotation failed — data restored to %s for retry", active_path.name)
                except OSError:
                    logger.error("Rotation failed and data could not be restored to %s", active_path.name)
            return

        # Compression produced gzip bytes; only the sidecar/chmod stage failed.
        try:
            checksum = self._seal_segment_sync(completed_path, expected_plain_bytes=plain_bytes)
            os.chmod(str(completed_path), self._config.file_mode)
            self._metrics.files_rotated += 1
            self._metrics.files_written += 1
            self._save_state()
            if checksum is None:
                logger.error("Rotation failed mid-flight and the produced segment is "
                             "corrupt — kept as %s (see marker)", completed_path.name)
                return
            logger.warning("Rotation failed mid-flight — completed file kept: %s", completed_path.name)
        except OSError as exc:
            logger.error("Rotation failed and sidecar regeneration failed for %s: %s",
                         completed_path.name, exc)

    def _rotate_file_sync(self) -> RotationResult:
        """Close the active plain file, rename it to its completed name,
        gzip-compress it atomically and verify the result.

        Returns a :class:`RotationResult`: ``ROTATED`` with the completed path,
        ``NOT_OPEN`` when there is no active file, or ``FAILED`` with the
        ``OSError`` text after :meth:`_recover_failed_rotation` ran.

        A segment that fails verification is still ``ROTATED``: it is kept in
        place with its corrupt marker and the path names it, because the
        readable prefix is the only surviving record of those requests
        (issue #156).  ``FAILED`` therefore never reports a file the caller
        could have used — except the mid-flight case where recovery salvaged
        a segment, which stays ``FAILED`` on purpose: the rotation did not
        complete, so the caller must not count it as a clean rotation.  The
        recovery path logs the kept file.

        The writer task calls this directly (never through ``rotate()``) and
        ignores the result, so a failed rotation leaves it running.
        """
        with self._fs_lock:
            if self._active_file is None:
                return RotationResult(RotationStatus.NOT_OPEN)

            # Save the path before closing — _close_active_file sets _active_file to None
            active_path = self._active_file
            self._close_active_file()

            # Ground truth for the verification: the plain byte count that is
            # about to be compressed (the counter is not used because a
            # restarted writer or a terminated partial line can differ from it).
            try:
                plain_bytes: int | None = active_path.stat().st_size
            except OSError:
                plain_bytes = None

            timestamp = int(time.time())
            completed_path, seq = self._next_completed_path(timestamp)
            self._rotation_seq = seq
            self._state["rotation_seq"] = seq

            try:
                # 1. Rename the closed plain active file to its completed name
                #    (atomic on the same filesystem).  At this instant the file
                #    under the .gz name is still plain; step 2 replaces it with
                #    gzip bytes before anything else consumes it.
                os.replace(str(active_path), str(completed_path))

                # 2. Gzip-compress atomically: compress to a temp file in the
                #    same directory, then os.replace over the final .gz name.
                self._compress_atomically_sync(completed_path, completed_path)

                # 3. Verify the produced segment, then checksum it.  A segment
                #    that does not decompress is kept in place with a marker —
                #    never deleted, never certified with a sidecar (#156).
                checksum = self._seal_segment_sync(
                    completed_path, expected_plain_bytes=plain_bytes
                )

                os.chmod(str(completed_path), self._config.file_mode)

                self._metrics.files_rotated += 1
                self._metrics.files_written += 1

                # Persist state after successful rotation
                self._save_state()

                if checksum is None:
                    # _seal_segment_sync already logged at ERROR, counted the
                    # segment and wrote the marker; the file stays where it is.
                    return RotationResult(
                        RotationStatus.ROTATED, path=str(completed_path)
                    )

                logger.info("Rotated capture file -> %s (checksum=%s)", completed_path.name, checksum[:16])
                return RotationResult(RotationStatus.ROTATED, path=str(completed_path))

            except OSError as exc:
                logger.error("Failed to rotate capture file: %s", exc)
                self._metrics.write_failures += 1
                self._recover_failed_rotation(active_path, completed_path, plain_bytes)
                return RotationResult(
                    RotationStatus.FAILED, error=_describe_oserror(exc)
                )

    def _compute_file_checksum(self, path: Path) -> str:
        """Compute SHA-256 checksum of a file."""
        sha = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                sha.update(chunk)
        return sha.hexdigest()

    # ── Retention ──────────────────────────────────────────────────────

    def _enforce_retention_sync(self) -> None:
        """Remove completed capture files older than retention_days.

        ``retention_days=0`` means remove all completed files immediately.
        ``retention_days < 0`` disables retention entirely.  A ``.sha256``
        sidecar and a ``.corrupt`` marker are always removed together with
        their data file (never orphaned); one whose data file is already gone
        is pruned on its own mtime.  The active file and the state file are
        never touched.
        """
        if self._config.retention_days < 0:
            return

        with self._fs_lock:
            root = self.get_write_path()
            cutoff = time.time() - (self._config.retention_days * 86400)
            cut_bytes = self._config.max_capture_bytes

            try:
                # Collect removable units: (paths_to_unlink, mtime, total_size).
                # A data file carries its sidecar and its corruption marker
                # (removed together — a marker outliving its segment is noise,
                # and a segment outliving its marker is a silent defect).
                units: list[tuple[list[Path], float, int]] = []
                seen_attachments: set = set()
                total_size = 0
                for entry in root.iterdir():
                    name = entry.name
                    if name in (ACTIVE_FILENAME, LEGACY_ACTIVE_FILENAME, STATE_FILENAME):
                        # The legacy active file matches the completed-file
                        # pattern below; if the startup migration failed
                        # (fail-open), it still holds un-rotated records and
                        # must never be swept.
                        continue
                    if not entry.is_file():
                        continue
                    if not name.startswith("guardian_capture_"):
                        continue
                    if name.endswith((".tmp", ".sha256", CORRUPT_MARKER_SUFFIX)):
                        continue
                    stat = entry.stat()
                    attachments = (
                        entry.with_suffix(".sha256"),
                        entry.with_suffix(CORRUPT_MARKER_SUFFIX),
                    )
                    paths = [entry]
                    size = stat.st_size
                    for attachment in attachments:
                        if attachment.is_file():
                            paths.append(attachment)
                            size += attachment.stat().st_size
                            seen_attachments.add(attachment.name)
                    units.append((paths, stat.st_mtime, size))
                    total_size += size

                # Orphan attachments (data file already gone) — prune by their
                # own mtime.
                for entry in root.iterdir():
                    name = entry.name
                    if (name.startswith("guardian_capture_")
                            and name.endswith((".sha256", CORRUPT_MARKER_SUFFIX))
                            and name not in seen_attachments and entry.is_file()):
                        stat = entry.stat()
                        units.append(([entry], stat.st_mtime, stat.st_size))
                        total_size += stat.st_size

                # Sort by modification time (oldest first)
                units.sort(key=lambda u: u[1])

                def _remove(paths: list[Path]) -> None:
                    for path in paths:
                        try:
                            path.unlink()
                            self._metrics.files_retired += 1
                            logger.debug("Retention: removed %s", path.name)
                        except OSError:
                            pass

                # Remove old files first (data + sidecar together).  Entries
                # removed here are dropped from `units` so the byte-quota loop
                # below cannot pop stale entries and subtract their size twice
                # (which deflated the quota accounting and could leave real
                # files over the quota until the next sweep — review finding).
                survivors: list[tuple[list[Path], float, int]] = []
                for unit in units:
                    paths, mtime, size = unit
                    if mtime < cutoff:
                        _remove(paths)
                        total_size -= size
                    else:
                        survivors.append(unit)
                units = survivors

                # If still over the byte limit, remove oldest until under quota.
                # max_capture_bytes < 0 = unlimited budget (matches infinite
                # retention, operator decision 2026-08-26).
                if cut_bytes >= 0:
                    while total_size > cut_bytes and units:
                        paths, mtime, size = units.pop(0)
                        _remove(paths)
                        total_size -= size

            except OSError as exc:
                logger.warning("Retention enforcement error: %s", exc)

    # ── Core write logic ───────────────────────────────────────────────

    def _write_event_sync(self, event: CaptureEvent) -> bool:
        """Write one event to the active file.  Returns True on success."""
        with self._fs_lock:
            if self._active_fd is None:
                self._open_active_file()
                if self._active_fd is None:
                    return False

            try:
                # Serialize the event first, then add per-record HMAC if configured.
                event_dict = dict(event.data)  # shallow copy
                line_no_auth = json.dumps(event_dict, separators=(",", ":"), sort_keys=False, default=str)
                record_auth = compute_record_auth(line_no_auth)
                if record_auth is not None:
                    event_dict["record_auth"] = record_auth
                    line = json.dumps(event_dict, separators=(",", ":"), sort_keys=False, default=str)
                else:
                    line = line_no_auth
                line_bytes = (line + "\n").encode("utf-8")

                # Plain UTF-8 append: one complete JSON record per line.  The
                # active file stays readable line-by-line (tail -f, jq, plain
                # open) while the writer is mid-stream (feedback C3).
                self._active_fd.write(line_bytes)
                self._active_fd.flush()
                os.fsync(self._active_fd.fileno())
                # Rotation thresholds count the plain file's bytes directly.
                self._active_file_size += len(line_bytes)
                self._metrics.bytes_written += len(line_bytes)
                self._metrics.files_written = max(self._metrics.files_written, 1)
                return True
            except OSError as exc:
                logger.error("Failed to write capture event: %s", exc)
                self._metrics.write_failures += 1
                # Try to reopen on next call
                self._close_active_file()
                return False

    async def _run(self) -> None:
        """Main writer loop — consumes events from the sink."""
        logger.info("Capture WAL writer loop started")
        last_retention_check = 0.0
        consecutive_errors = 0

        while not self._stopping:
            try:
                event = await self._sink.get()
                if event is None:
                    # Sentinel — sink closed
                    if self._stopping:
                        break
                    continue

                # Write the event — structural rule: file I/O + fsync never
                # run on the event loop (streaming clients share it).
                await asyncio.to_thread(self._write_event_sync, event)
                consecutive_errors = 0

                # Check rotation
                if self._needs_rotation():
                    # Gzip of up to 256MB takes seconds — MUST stay off the loop.
                    # The result is deliberately ignored: a failed rotation is
                    # reported as RotationStatus.FAILED, never raised, so it
                    # cannot kill this writer task (issue #168).
                    await asyncio.to_thread(self._rotate_file_sync)

                # Check retention periodically (every ~60s)
                now = time.monotonic()
                if now - last_retention_check > 60:
                    last_retention_check = now
                    await asyncio.to_thread(self._enforce_retention_sync)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                # Fail-open: log and continue — but never busy-spin on a
                # persistent error (e.g. a queue bound to a stale event loop).
                consecutive_errors += 1
                self._metrics.write_failures += 1
                logger.warning(
                    "Capture writer unexpected error (%d consecutive, continuing): %s",
                    consecutive_errors, exc,
                )
                if consecutive_errors >= 50:
                    logger.error(
                        "Capture writer stopping after %d consecutive errors (fail-open)",
                        consecutive_errors,
                    )
                    break
                await asyncio.sleep(0.5)

        # Final drain on shutdown
        remaining = await self._sink.drain_remaining()
        for event in remaining:
            await asyncio.to_thread(self._write_event_sync, event)

        # Final rotation
        if self._needs_rotation():
            # Result ignored for the same reason as the in-loop rotation.
            await asyncio.to_thread(self._rotate_file_sync)

        logger.info("Capture WAL writer loop exited (wrote %d bytes, %d failures)",
                     self._metrics.bytes_written, self._metrics.write_failures)

    # ── Metrics ────────────────────────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        """Return a metrics snapshot."""
        root = self.get_write_path()
        disk_bytes = 0
        try:
            if root.exists():
                for entry in root.rglob("*"):
                    if entry.is_file():
                        disk_bytes += entry.stat().st_size
        except OSError:
            pass

        active_format = None
        if self._active_file is not None:
            active_format = "legacy_gzip" if self._active_file.suffix == ".gz" else "plain"

        sink_metrics = self._sink.metrics
        return {
            "writer_metrics": {
                "files_written": self._metrics.files_written,
                "bytes_written": self._metrics.bytes_written,
                "write_failures": self._metrics.write_failures,
                "files_rotated": self._metrics.files_rotated,
                "files_retired": self._metrics.files_retired,
                "segments_corrupt": self._metrics.segments_corrupt,
            },
            "sink_metrics": sink_metrics.to_dict(),
            "capture_disk_bytes": disk_bytes,
            "capture_active_file": str(self._active_file) if self._active_file else None,
            "capture_active_file_format": active_format,
            "capture_queue_depth": self._sink.queue_depth,
        }
