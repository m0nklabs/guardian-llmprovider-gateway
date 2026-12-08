"""Unit tests for the capture WAL writer (plain active JSONL, gzip on rotation).

Since feedback C3 (2026-08-30) the ACTIVE file is plain UTF-8 JSONL so it
stays readable line-by-line while the writer is mid-stream; the completed
artifact is gzip (``.jsonl.gz``, produced atomically on rotation) with a
``.sha256`` sidecar over the final gzip bytes.
"""

import asyncio
import errno
import gzip
import hashlib
import json
import logging
import os
import threading
import time
import tracemalloc
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Callable
from unittest.mock import patch

import pytest

from app.capture.config import CaptureConfig
from app.capture.schema import RECORD_AUTH_SECRET_ENV
from app.capture.sink import CaptureEvent, CaptureSink
from app.capture.wal_writer import (
    ACTIVE_FILENAME,
    CORRUPT_MARKER_SUFFIX,
    LEGACY_ACTIVE_FILENAME,
    STATE_FILENAME,
    CaptureWALWriter,
    RotationResult,
    RotationStatus,
    _verify_gzip_stream,
)


def _read_active_text(active: Path) -> str:
    """Read the active WAL via the shared crash-tolerant reader."""
    from app.capture.gzip_reader import read_all_text

    return read_all_text(active)


def _active_contains(active: Path, needle: str) -> bool:
    """True when the active WAL currently contains ``needle``.

    A missing active file reads as "not yet written" — after a rotation the
    new active file only appears when the writer opens it again.
    """
    try:
        return needle in _read_active_text(active)
    except OSError:
        return False


def _rotated_path(result: RotationResult) -> Path:
    """The path of the segment a ``rotate()`` call produced (issue #168).

    Asserts the whole point of the result type: only a ``ROTATED`` outcome
    carries a path, so a test that expects a segment cannot silently pass on
    an empty or failed rotation.
    """
    assert result.status is RotationStatus.ROTATED, f"expected a rotation, got {result}"
    assert result.path, "a ROTATED result must carry the segment path"
    return Path(result.path)


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    message: str,
    timeout: float = 10.0,
    interval: float = 0.01,
) -> None:
    """Poll ``predicate`` until true, failing after a bounded deadline.

    The writer drains the sink on its own task: one ``asyncio.to_thread`` hop
    plus an ``fsync`` per record, so "push events, then sleep N ms" bets on
    scheduler and disk speed. That bet lost once on ``python-ci`` (PR #39:
    ``test_manual_rotate_opens_new_active`` asserted on a batch that had not
    been fsynced yet). Polling the observable state is deterministic on a
    slow runner and returns immediately on a fast one.
    """
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:g}s waiting for: {message}")
        await asyncio.sleep(interval)


async def _wait_for_records(
    writer: CaptureWALWriter,
    active: Path,
    needle: str,
    *,
    message: str,
) -> None:
    """Wait until ``needle`` is in the active file AND the writer accounted bytes.

    ``rotate()`` refuses to rotate while ``_active_file_size == 0``, and the
    size counter is bumped *after* ``fsync()`` — later than the bytes become
    visible through a read. Waiting only for file content can therefore call
    ``rotate()`` in the window between "record flushed" and "size counted",
    which is how the pre-fix tests failed on a loaded runner.
    """
    await _wait_until(
        lambda: writer._active_file_size > 0 and _active_contains(active, needle),
        message=message,
    )


def _fd_path(fd: int) -> str | None:
    """Filesystem path behind an open descriptor (Linux ``/proc``), else ``None``."""
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def _open_fds_targeting(path: Path) -> list[int] | None:
    """Descriptors of this process that currently point at ``path``.

    ``None`` means ``/proc/self/fd`` cannot be inspected here, so a caller can
    tell "no descriptor points at this file" from "not observable on this
    platform" instead of reading both as an empty list.
    """
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        return None
    wanted = path.resolve()
    found: list[int] = []
    for entry in fd_dir.iterdir():
        try:
            fd = int(entry.name)
        except ValueError:
            continue
        target = _fd_path(fd)
        if target is None:
            continue
        if Path(target).resolve() == wanted:
            found.append(fd)
    return found


def _append_partial_line(active: Path, text: str) -> None:
    """Simulate a crash mid-write: append a record WITHOUT its trailing newline.

    With the plain active file a crash can leave a partial final record (no
    newline yet); the reader must drop it and the next writer start must
    not let the next record join it.
    """
    with open(active, "ab") as fh:
        fh.write(text.encode("utf-8"))
    # no trailing newline -> partial (crash)


def _write_legacy_gzip_active(root: Path, records: list) -> Path:
    """Create a legacy stream-gzip active file as the previous version did."""
    legacy = root / LEGACY_ACTIVE_FILENAME
    with gzip.open(legacy, "wt", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")
    return legacy


@pytest.fixture
def tmp_capture_root(tmp_path):
    root = tmp_path / "capture"
    root.mkdir()
    return root


@pytest.fixture
def config(tmp_capture_root):
    return CaptureConfig(
        enabled=True,
        local_capture=True,
        cloud_capture=False,
        instance_id="test-instance-wal",
        policy_version="1.0.0",
        capture_root=str(tmp_capture_root),
        max_file_bytes=1024,  # Small for testing rotation
        max_file_age_seconds=3600,
        retention_days=7,
        max_pending_events=100,
        file_mode=0o640,
        directory_mode=0o750,
    )


@pytest.fixture
def sink(config):
    return CaptureSink(max_pending_events=config.max_pending_events)


@pytest.fixture
def writer(config, sink):
    return CaptureWALWriter(sink, config)


class TestWALWriterPathSafety:
    def test_write_path_is_within_capture_root(self, writer, tmp_capture_root):
        path = writer.get_write_path()
        assert str(path).startswith(str(tmp_capture_root.resolve()))

    def test_no_symlink_traversal(self, writer, tmp_capture_root):
        """Writer must not follow symlinks outside capture root."""
        path = writer.get_write_path()
        assert str(path).startswith(str(tmp_capture_root.resolve()))


class TestWALWriterFilePermissions:
    @pytest.mark.asyncio
    async def test_files_created_with_restricted_mode(self, writer, sink, config):
        """Files must be 0640 (no world access)."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"test": "data"}))
        await asyncio.sleep(0.1)
        await writer.stop()

        root = Path(config.capture_root)
        files = list(root.rglob("*"))
        for f in files:
            if f.is_file():
                mode = f.stat().st_mode & 0o777
                assert mode <= 0o640, f"File {f} has mode {oct(mode)}, expected <= 0o640"

    def test_config_rejects_world_readable_file_mode(self, tmp_capture_root):
        with pytest.raises(ValueError, match="world access"):
            CaptureConfig(
                enabled=True,
                capture_root=str(tmp_capture_root),
                file_mode=0o644,  # world-readable
            )

    def test_config_rejects_world_readable_dir_mode(self, tmp_capture_root):
        with pytest.raises(ValueError, match="world access"):
            CaptureConfig(
                enabled=True,
                capture_root=str(tmp_capture_root),
                directory_mode=0o755,  # world-readable
            )


class TestWALWriterWriting:
    @pytest.mark.asyncio
    async def test_event_written_to_jsonl(self, writer, sink, config):
        await writer.start()
        sink.try_put(CaptureEvent(data={"schema_name": "test", "data": "hello"}))
        await asyncio.sleep(0.1)
        await writer.stop()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        assert active.exists()
        content = _read_active_text(active)
        lines = [line for line in content.strip().split("\n") if line]
        assert len(lines) >= 1
        for line in lines:
            parsed = json.loads(line)
            assert parsed["schema_name"] == "test"

    @pytest.mark.asyncio
    async def test_multiple_events_written_in_order(self, writer, sink, config):
        await writer.start()
        for i in range(5):
            sink.try_put(CaptureEvent(data={"seq": i}))
        await asyncio.sleep(0.2)
        await writer.stop()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        assert active.exists()
        content = _read_active_text(active)
        lines = [json.loads(line) for line in content.strip().split("\n") if line]
        assert len(lines) == 5
        for i, line in enumerate(lines):
            assert line["seq"] == i

    @pytest.mark.asyncio
    async def test_write_failure_is_logged_not_raised(self, writer, sink, tmp_capture_root, caplog):
        """Write failures must be counted and logged, never raised (fail-open).

        Fail-open is the capture contract: an I/O error on the telemetry path
        is counted and logged, and nothing is raised into the caller.  The
        pre-fix version of this test slept 200 ms and asserted
        ``write_failures >= 0``, which holds in every possible state — with
        the fail-open path removed, with the counter never incremented, and
        with the writer task never running at all.

        The write fails through the method the loop resolves when it *drains*
        an event (``_run`` calls ``asyncio.to_thread(self._write_event_sync,
        event)``), so a sleep decides nothing (same race as the sibling
        disk-full test fixed in #137).  Each step waits on state this test can
        observe:

        * seq 1 is durable before the failure is armed, so the loop is
          provably draining and the active file exists for the last step;
        * the OSError has actually reached the loop (the patched call log) and
          has then been *counted* — a writer that swallows the failure
          uncounted now fails on a bounded timeout instead of passing;
        * the loop is still alive right after that failure, and seq 3 becomes
          durable afterwards: fail-open means continue, not fail-stop;
        * ``stop()`` returns normally and the task ends without an exception,
          which is where a writer that re-raised the OSError would surface it.
        """
        await writer.start()
        active = tmp_capture_root / ACTIVE_FILENAME

        sink.try_put(CaptureEvent(data={"seq": 1}))
        await _wait_for_records(
            writer,
            active,
            '"seq":1',
            message="seq 1 to be fsynced and accounted before the write is armed to fail",
        )

        with caplog.at_level(logging.WARNING):
            with patch.object(writer, "_write_event_sync", side_effect=OSError("disk full")) as failing_write:
                sink.try_put(CaptureEvent(data={"seq": 2}))
                # The loop resolves _write_event_sync only when it drains the
                # event: the call log is the proof that the patch was still in
                # place when the write happened.
                await _wait_until(
                    lambda: failing_write.call_count == 1,
                    message="the writer to drain seq 2 through the failing write",
                )
                await _wait_until(
                    lambda: writer.snapshot()["writer_metrics"]["write_failures"] == 1,
                    message="the drained OSError to be counted in write_failures",
                )

                # Fail-open, not fail-stop: the loop survived the error.
                assert writer._task is not None and not writer._task.done(), (
                    "the writer loop died on a write failure instead of continuing"
                )

        # ...and it keeps writing for later events.
        sink.try_put(CaptureEvent(data={"seq": 3}))
        await _wait_for_records(
            writer,
            active,
            '"seq":3',
            message="seq 3 to be fsynced after the failing write, proving the loop continued",
        )

        # No exception escapes to the caller.  stop() awaits the writer task,
        # so a re-raising writer fails here instead of being swallowed.
        await writer.stop()
        assert writer._task is not None and writer._task.done()
        assert writer._task.exception() is None, f"writer loop died with {writer._task.exception()!r}"

        # Counted, exactly: the failing write is the only failure, so ">= 0"
        # (true in every state) becomes a fact that can be wrong.
        assert writer.snapshot()["writer_metrics"]["write_failures"] == 1

        # Logged, as the fail-open contract requires.
        warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
        assert any("disk full" in rec.getMessage() for rec in warnings), caplog.text

    @pytest.mark.asyncio
    async def test_in_method_fail_open_handler_counts_closes_and_recovers(
        self, writer, sink, tmp_capture_root, caplog
    ):
        """The writer's own ``except OSError`` handler counts, closes and returns.

        ``_write_event_sync`` carries the writer's in-method fail-open handler
        (``app/capture/wal_writer.py:699-704``): log, ``write_failures += 1``,
        ``_close_active_file()``, ``return False``.  Both earlier write-failure
        tests — ``test_write_failure_is_logged_not_raised`` above and
        ``test_writer_survives_disk_full_simulated`` — replace
        ``writer._write_event_sync`` itself, so the injected exception is
        raised at the *call site* inside ``_run`` and lands in the loop's
        generic ``except Exception``.  The method body never fails, and that
        is why rewriting this handler's ``return False`` into ``raise`` left
        the whole suite green (#143, measured during #140).

        Here nothing on the writer is replaced.  The failure is injected at
        the last step of the real durable-write sequence (``write`` ->
        ``flush`` -> ``fsync``): a patched ``os.fsync`` raises
        ``OSError(ENOSPC)`` for the writer's own descriptor — the syscall a
        full disk fails at, after the record has travelled the real append
        handle.  That is the faithful failure for this handler: a storage
        error reaching the method body, with the writer state production would
        be in (descriptor open, bytes flushed, durability refused).  Closing
        the descriptor underneath the writer instead raises ``EBADF`` from
        ``write()`` — a writer bug rather than the disk-full condition this
        handler exists for — and it has to poke the writer's private handle to
        get there.

        Asserted, each synchronised on state this test can observe:

        * the failure is counted exactly once (``write_failures`` +1; a
          handler that re-raises is counted twice, here and by the loop);
        * the active file is closed: the public snapshot reports no active
          file and no descriptor in this process still points at the active
          path, so the handle was released instead of dropped on the floor;
        * nothing is raised into the caller: the loop is still running after
          the failure, the error was handled by the method rather than caught
          by the loop's generic ``except``, ``stop()`` returns and the task
          ends without an exception;
        * the writer recovers: the next event is durably on disk and
          accounted, which is the entire point of ``return False``.
        """
        await writer.start()
        caplog.set_level(logging.WARNING)
        active = tmp_capture_root / ACTIVE_FILENAME

        sink.try_put(CaptureEvent(data={"seq": 1}))
        await _wait_for_records(
            writer,
            active,
            '"seq":1',
            message="seq 1 to be fsynced and accounted before the disk fills up",
        )
        # ``_wait_for_records`` gates on ``_active_file_size``, which
        # ``_write_event_sync`` bumps one line *before* ``bytes_written`` — both
        # after ``fsync()``, but two separate statements in a worker thread.  A
        # baseline taken between them would miss seq 1's bytes and make the
        # exact byte-delta assertion below count them as recovered data, so wait
        # for the accounting counter itself rather than for the size proxy.
        await _wait_until(
            lambda: writer.snapshot()["writer_metrics"]["bytes_written"] > 0,
            message="seq 1's bytes to be accounted before the baseline is taken",
        )
        before = writer.snapshot()["writer_metrics"]
        assert before["write_failures"] == 0
        assert before["bytes_written"] > 0, (
            "the baseline must be taken after seq 1 is accounted, otherwise the "
            f"recovery delta below would include it: {before!r}"
        )

        intercepted: list[tuple[int, tuple[int, int] | None, str | None]] = []

        def _enospc_fsync(fd: int) -> None:
            """Stand in for a full disk: fsync on this descriptor reports ENOSPC.

            The descriptor is still open here, so this is the only place that can
            both ``fstat`` it and resolve it through ``/proc``.  The file identity
            is captured now precisely because the handler closes the descriptor
            before the assertions run, where an ``fstat`` would only raise EBADF.
            """
            try:
                st = os.fstat(fd)
                identity: tuple[int, int] | None = (st.st_dev, st.st_ino)
            except OSError:  # pragma: no cover - fstat on a live fd does not fail
                identity = None
            intercepted.append((fd, identity, _fd_path(fd)))
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC) + " (injected by the test)")

        try:
            with patch.object(os, "fsync", _enospc_fsync):
                sink.try_put(CaptureEvent(data={"seq": 2}))
                await _wait_until(
                    lambda: writer.snapshot()["writer_metrics"]["write_failures"] >= 1,
                    message="the drained ENOSPC to be counted in write_failures",
                )
                # The handler counts before it closes, so the published
                # snapshot naming no active file is what proves the close ran.
                await _wait_until(
                    lambda: writer.snapshot()["capture_active_file"] is None,
                    message="the in-method handler to close the active file",
                )

            # The injection happened on the writer's own active file, not on
            # some unrelated fsync elsewhere in the process.
            assert len(intercepted) == 1, f"expected exactly one injected fsync, got {intercepted!r}"
            injected_fd, injected_identity, injected_path = intercepted[0]
            # Attribution by file identity works on every platform; the /proc
            # path is a Linux-only extra that is merely reported when present.
            expected = active.stat()
            assert injected_identity == (expected.st_dev, expected.st_ino), (
                f"the injected ENOSPC fired on fd {injected_fd} "
                f"(dev/ino {injected_identity!r}, path {injected_path!r}), not on the writer's "
                f"active capture file ({active}, dev/ino {(expected.st_dev, expected.st_ino)!r})"
            )
            if injected_path is not None:
                assert Path(injected_path).resolve() == active.resolve(), (
                    f"the injected ENOSPC fired on fd {injected_fd} -> {injected_path!r}, "
                    "not on the writer's active capture file"
                )

            # Closed means released, not "attribute cleared": nothing in this
            # process may still hold the file open.  A handler that skipped
            # _close_active_file() leaks exactly here.
            open_fds = _open_fds_targeting(active)
            if open_fds is not None:
                assert open_fds == [], (
                    f"the active capture file is still open on descriptors {open_fds!r} "
                    "after the failed write"
                )
            assert writer.snapshot()["capture_active_file_format"] is None

            # Fail-open, not fail-stop: the loop is alive after the failure.
            assert writer._task is not None and not writer._task.done(), (
                "the writer loop died inside the failing write instead of returning False"
            )
            handled = [
                rec for rec in caplog.records if "Failed to write capture event" in rec.getMessage()
            ]
            assert any("No space left on device" in rec.getMessage() for rec in handled), (
                f"the handler did not log the real ENOSPC: {caplog.text}"
            )

            # Recovery: the next event must be written and accounted, i.e. the
            # writer reopened the file it just closed.  os.fsync is unpatched
            # again here, so this write takes the real durability path.
            sink.try_put(CaptureEvent(data={"seq": 3}))
            # bytes_written is bumped only *after* fsync returns, so waiting on
            # it waits for a durable record; the file content alone shows up
            # earlier, when the record has merely been flushed.
            await _wait_until(
                lambda: writer.snapshot()["writer_metrics"]["bytes_written"] > before["bytes_written"],
                message="seq 3 to be fsynced and accounted after the ENOSPC",
            )

            after = writer.snapshot()["writer_metrics"]
            # Exact, because ">= 1" is satisfied by the double count a
            # re-raising handler produces: once here, once in _run's catch.
            assert after["write_failures"] == before["write_failures"] + 1, (
                "expected the ENOSPC to be counted exactly once, got "
                f"{after['write_failures'] - before['write_failures']} counts — an exception "
                "escaping _write_event_sync is counted again by the writer loop"
            )
            escaped = [rec for rec in caplog.records if "unexpected error" in rec.getMessage().lower()]
            assert escaped == [], (
                "the OSError escaped the in-method handler into the writer loop: "
                f"{[rec.getMessage() for rec in escaped]}"
            )
            # Durable recovery, exactly accounted: the record is on disk and
            # bytes_written (bumped only after fsync) grew by that record only.
            # Every line still parses, so the failed write left no torn record.
            lines = [line for line in active.read_bytes().decode("utf-8").split("\n") if line]
            records = [json.loads(line) for line in lines]
            recovered = lines[-1]
            assert records[-1]["seq"] == 3, f"the recovered record is not last in the file: {records!r}"
            assert after["bytes_written"] - before["bytes_written"] == len(recovered.encode("utf-8")) + 1, (
                "the recovered event was not accounted exactly once "
                f"(bytes_written +{after['bytes_written'] - before['bytes_written']}, "
                f"record is {len(recovered.encode('utf-8')) + 1} bytes)"
            )
        finally:
            await writer.stop()

        # Nothing escaped into the caller, and the handler's single count stands.
        assert writer._task is not None and writer._task.done()
        assert writer._task.exception() is None, f"writer loop died with {writer._task.exception()!r}"
        assert writer.snapshot()["writer_metrics"]["write_failures"] == before["write_failures"] + 1


class TestC3PlainActiveFile:
    """Feedback C3 regression: the ACTIVE file is plain JSONL, readable
    line-by-line WHILE the writer is mid-stream (the previous stream-gzip
    active file raised EOFError for standard readers)."""

    @pytest.mark.asyncio
    async def test_active_file_plain_and_readable_mid_stream(self, writer, sink, config, tmp_capture_root):
        await writer.start()
        for i in range(5):
            sink.try_put(CaptureEvent(data={"seq": i}))

        # Wait until the records are on disk WITHOUT stopping the writer.
        active = tmp_capture_root / ACTIVE_FILENAME
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if active.exists() and len(active.read_text(encoding="utf-8").strip().splitlines()) >= 5:
                break
            await asyncio.sleep(0.05)

        # Mid-stream: the writer task is still running.  A plain, standard
        # read must return every complete record — no EOFError, no special
        # casing (this is the exact consumer complaint).
        assert writer._task is not None and not writer._task.done()
        lines = [json.loads(ln) for ln in active.read_text(encoding="utf-8").splitlines() if ln]
        assert [ln["seq"] for ln in lines] == list(range(5))

        await writer.stop()
        # The file is unchanged by stop (plain format, no trailer step).
        lines_after = [json.loads(ln) for ln in active.read_text(encoding="utf-8").splitlines() if ln]
        assert [ln["seq"] for ln in lines_after] == list(range(5))

    @pytest.mark.asyncio
    async def test_active_file_is_not_gzip(self, writer, sink, tmp_capture_root):
        """The active file must not start with the gzip magic bytes."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 0}))
        active = tmp_capture_root / ACTIVE_FILENAME
        # Wait for the writer to fsync the record instead of betting 100 ms:
        # the open+write+fsync of that one record is a thread hop away, and a
        # loaded runner loses that bet (same family as #122/#137).
        await _wait_for_records(
            writer, active, '"seq":0', message="the record to be fsynced and accounted"
        )

        assert active.exists()
        assert active.read_bytes()[:2] != b"\x1f\x8b"
        assert active.suffix == ".jsonl"

        await writer.stop()

    @pytest.mark.asyncio
    async def test_rotation_thresholds_count_plain_bytes(self, config, sink, tmp_capture_root):
        """Rotation fires on the plain file's byte size (uncompressed)."""
        small = replace(config, max_file_bytes=200)
        writer = CaptureWALWriter(sink, small)
        await writer.start()
        root = Path(small.capture_root)
        for i in range(20):
            sink.try_put(CaptureEvent(data={"seq": i, "data": "x" * 40}))
        # Observe the rotation while the writer runs.  Asserting on whatever
        # stop()'s drain leaves behind measured a file this test does not own:
        # the drain writes without a size check (one final rotation at exit),
        # so the leftover active file's size says nothing about the threshold.
        await _wait_until(
            lambda: bool(list(root.glob("guardian_capture_*.jsonl.gz"))),
            message="the plain-byte threshold to trigger a rotation",
        )
        await writer.stop()

        # Every rotated segment holds at least max_file_bytes of PLAIN records:
        # the threshold is crossed by the write that triggers the rotation.
        # The gzip bytes of these records are far below 200, so a threshold
        # compared against the compressed size could never fire at all.
        rotated = list(root.glob("guardian_capture_*.jsonl.gz"))
        assert rotated, "plain-byte threshold should have triggered rotation"
        for segment in rotated:
            plain_bytes = len(gzip.decompress(segment.read_bytes()))
            assert plain_bytes >= small.max_file_bytes, (
                f"{segment.name} holds {plain_bytes} plain bytes, below the "
                f"{small.max_file_bytes} B threshold — rotation must count plain bytes"
            )


class TestWALWriterRotation:
    @pytest.mark.asyncio
    async def test_rotation_on_size(self, writer, sink, config):
        """File should rotate when max_file_bytes is exceeded."""
        await writer.start()
        # Write enough events to exceed 1024 bytes
        for i in range(50):
            event_data = {"seq": i, "data": "x" * 50}
            sink.try_put(CaptureEvent(data=event_data))
        await asyncio.sleep(0.5)
        await writer.stop()

        root = Path(config.capture_root)
        gz_files = list(root.glob("guardian_capture_*.jsonl.gz"))
        assert len(gz_files) >= 1, f"Expected at least one rotated file, found: {[f.name for f in root.iterdir()]}"

    @pytest.mark.asyncio
    async def test_rotated_file_has_checksum(self, writer, sink, config):
        await writer.start()
        for i in range(50):
            sink.try_put(CaptureEvent(data={"seq": i, "data": "x" * 50}))
        await asyncio.sleep(0.5)
        await writer.stop()

        root = Path(config.capture_root)
        checksum_files = list(root.glob("*.sha256"))
        assert len(checksum_files) >= 1
        for cs_file in checksum_files:
            content = cs_file.read_text().strip()
            parts = content.split()
            assert len(parts) >= 1
            assert len(parts[0]) == 64  # SHA-256 hex

    @pytest.mark.asyncio
    async def test_rotated_file_is_valid_gzip_round_trip(self, writer, sink, config):
        """Rotation produces a valid .jsonl.gz: a standard gzip round-trip
        reads back exactly the written records (no EOFError, no multi-member
        special casing)."""
        await writer.start()
        for i in range(50):
            sink.try_put(CaptureEvent(data={"seq": i, "data": "x" * 50}))
        await asyncio.sleep(0.5)
        await writer.stop()

        root = Path(config.capture_root)
        gz_files = list(root.glob("guardian_capture_*.jsonl.gz"))
        assert gz_files
        for gz in gz_files:
            with gzip.open(str(gz), "rb") as f:  # standard gzip — must not raise
                content = f.read()
                assert len(content) > 0
                lines = content.decode("utf-8").strip().split("\n")
                for line in lines:
                    if line:
                        json.loads(line)  # Should not raise

    @pytest.mark.asyncio
    async def test_rotated_sidecar_matches_final_gz_bytes(self, writer, sink, config):
        """The .sha256 sidecar is computed over the FINAL .gz bytes (after
        compression), not over the pre-compression plain bytes."""
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        for i in range(10):
            sink.try_put(CaptureEvent(data={"seq": i, "data": "x" * 50}))
        await _wait_for_records(
            writer,
            Path(config.capture_root) / ACTIVE_FILENAME,
            '"seq":9',
            message="the pre-rotation batch to be fsynced and accounted",
        )

        rotated_path = _rotated_path(writer.rotate())
        sidecar = rotated_path.with_suffix(".sha256")
        assert sidecar.exists()
        expected = hashlib.sha256(rotated_path.read_bytes()).hexdigest()
        assert sidecar.read_text() == f"{expected}  {rotated_path.name}\n"

        await writer.stop()

    @pytest.mark.asyncio
    async def test_active_file_not_read_by_keanu(self, writer, sink, config):
        """Active file should not have the completed pattern."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"test": "active"}))

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        await _wait_for_records(
            writer, active, '"test":"active"', message="the record to be fsynced and accounted"
        )
        assert active.exists()

        # No completed files yet (no rotation) — the active file does not
        # match the completed pattern (plain .jsonl vs .jsonl.gz).
        completed = list(root.glob("guardian_capture_*.jsonl.gz"))
        assert len(completed) == 0

        await writer.stop()

    @pytest.mark.asyncio
    async def test_manual_rotate_returns_path(self, writer, sink, config):
        """Manual rotate() should return the path of the rotated .gz file."""
        # NB: use a roomy file limit so the automatic size-based rotation
        # never fires inside this test (10 events > 1024 bytes would rotate
        # on their own and make the manual rotate() report EMPTY).
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        # Write some events to have content
        for i in range(10):
            sink.try_put(CaptureEvent(data={"seq": i, "data": "x" * 50}))
        await _wait_for_records(
            writer,
            Path(config.capture_root) / ACTIVE_FILENAME,
            '"seq":9',
            message="the pre-rotation batch to be fsynced and accounted",
        )

        rotated = _rotated_path(writer.rotate())
        assert str(rotated).endswith(".gz")

        await writer.stop()

    @pytest.mark.asyncio
    async def test_rotate_before_the_first_write_reports_not_open(self, writer, config):
        """No active file yet: NOT_OPEN, which is not the same as "nothing to
        rotate" and not a failure (issue #168, case 1).

        The writer opens its active file lazily on the first event, so a
        freshly started writer has no file at all.
        """
        await writer.start()
        # Don't write anything
        result = writer.rotate()
        assert result.status is RotationStatus.NOT_OPEN
        assert result.path is None
        assert result.error is None
        assert result.rotated is False
        await writer.stop()

    @pytest.mark.asyncio
    async def test_manual_rotate_on_empty_reports_nothing_to_rotate(self, writer, sink, config):
        """An open-but-empty active file reports EMPTY — the ordinary no-op.

        Issue #168, case 2: after a rotation ``rotate()`` re-opens a fresh
        active file, so a second call has nothing to rotate.  This used to be
        ``None``, which the API turned into ``rotated: true`` with no file.
        """
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 0, "data": "x" * 50}))
        await _wait_for_records(writer, active, '"seq":0', message="the seed record")

        assert writer.rotate().status is RotationStatus.ROTATED
        # The rotation re-opened a fresh, empty active file.
        result = writer.rotate()
        assert result.status is RotationStatus.EMPTY
        assert result.path is None
        assert result.error is None
        assert result.rotated is False
        await writer.stop()

    @pytest.mark.asyncio
    async def test_manual_rotate_opens_new_active(self, writer, sink, config):
        """After rotation, a new active file should be opened for writes."""
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        for i in range(10):
            sink.try_put(CaptureEvent(data={"seq": i, "data": "x" * 50}))

        # rotate() only rotates (and re-opens the active file) when bytes have
        # been written, so wait for the first batch to be fsynced rather than
        # guessing that 200 ms is enough.
        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        await _wait_for_records(
            writer,
            active,
            '"seq":9',
            message="the pre-rotation batch to be fsynced and accounted",
        )

        writer.rotate()

        # Write more events — they should go to a new active file
        for i in range(5):
            sink.try_put(CaptureEvent(data={"seq": 100 + i, "data": "y" * 50}))

        # Bounded poll for the post-rotation batch instead of a fixed sleep.
        await _wait_until(
            lambda: _active_contains(active, '"seq":100'),
            message="the post-rotation batch to be written to the new active file",
        )

        assert active.exists()
        active_content = _read_active_text(active)
        assert '"seq":100' in active_content or '"seq": 100' in active_content

        await writer.stop()


class TestWALWriterRetention:
    @pytest.mark.asyncio
    async def test_old_files_removed_by_retention(self, config, sink, tmp_capture_root):
        """Files older than retention_days should be removed."""
        old_config = replace(config, retention_days=0)  # Immediate retention
        writer = CaptureWALWriter(sink, old_config)
        await writer.start()

        # Write and rotate a file
        for i in range(50):
            sink.try_put(CaptureEvent(data={"seq": i, "data": "x" * 50}))
        await asyncio.sleep(0.5)

        # Create an old file manually
        old_file = tmp_capture_root / "guardian_capture_0000000000_999.jsonl.gz"
        old_file.write_bytes(b"old data")
        old_time = time.time() - (2 * 24 * 3600)  # 2 days ago
        os.utime(str(old_file), (old_time, old_time))

        # Trigger retention
        writer._enforce_retention_sync()
        await asyncio.sleep(0.1)

        assert not old_file.exists(), "Old file should have been removed by retention"
        await writer.stop()

    @pytest.mark.asyncio
    async def test_quota_loop_skips_age_removed_entries(self, config, sink, tmp_capture_root):
        """Review fix: entries removed by the age loop must be dropped from
        `units` — the byte-quota loop popped them again, subtracting their
        size twice, which deflated the quota accounting and could leave a
        real over-quota file in place until the next sweep."""
        # quota 500 B; OLD1 (1000 B + sidecar) is pruned by age (10 d old,
        # retention_days=7), NEW (600 B + sidecar) is fresh.  After the age
        # loop the real total (~710 B) still exceeds the quota, so NEW must
        # be removed by the quota loop — with the stale-pop bug the double
        # subtraction drove the total below the quota and NEW survived.
        writer = CaptureWALWriter(sink, replace(config, max_capture_bytes=500))
        await writer.start()

        old_data = tmp_capture_root / "guardian_capture_1000000000_1.jsonl.gz"
        old_data.write_bytes(b"x" * 1000)
        old_sidecar = tmp_capture_root / "guardian_capture_1000000000_1.jsonl.sha256"
        old_sidecar.write_text("0" * 64 + "  guardian_capture_1000000000_1.jsonl.sha256\n")
        new_data = tmp_capture_root / "guardian_capture_1000000000_2.jsonl.gz"
        new_data.write_bytes(b"n" * 600)
        new_sidecar = tmp_capture_root / "guardian_capture_1000000000_2.jsonl.sha256"
        new_sidecar.write_text("0" * 64 + "  guardian_capture_1000000000_2.jsonl.sha256\n")
        old_time = time.time() - (10 * 24 * 3600)  # 10 days ago (> retention_days)
        os.utime(str(old_data), (old_time, old_time))
        os.utime(str(old_sidecar), (old_time, old_time))

        writer._enforce_retention_sync()

        assert not old_data.exists(), "old file must be pruned by age"
        assert not old_sidecar.exists(), "old sidecar must go with its data file"
        assert not new_data.exists(), "fresh file must be pruned by the byte quota"
        assert not new_sidecar.exists(), "fresh sidecar must go with its data file"
        await writer.stop()

    @pytest.mark.asyncio
    async def test_retention_removes_sidecar_with_data_file(self, config, sink, tmp_capture_root):
        """A .sha256 sidecar never outlives its data file."""
        writer = CaptureWALWriter(sink, replace(config, retention_days=0))
        await writer.start()

        old_time = time.time() - (2 * 24 * 3600)
        old_gz = tmp_capture_root / "guardian_capture_0000000000_1.jsonl.gz"
        old_gz.write_bytes(b"\x1f\x8b old")
        old_sidecar = old_gz.with_suffix(".sha256")
        old_sidecar.write_text("0" * 64 + "  guardian_capture_0000000000_1.jsonl.sha256\n")
        for f in (old_gz, old_sidecar):
            os.utime(str(f), (old_time, old_time))

        writer._enforce_retention_sync()

        assert not old_gz.exists()
        assert not old_sidecar.exists(), "sidecar must be removed together with its data file"
        await writer.stop()

    @pytest.mark.asyncio
    async def test_retention_prunes_orphan_sidecar(self, config, sink, tmp_capture_root):
        """A sidecar whose data file is already gone is pruned by its own mtime."""
        writer = CaptureWALWriter(sink, replace(config, retention_days=0))
        await writer.start()

        orphan = tmp_capture_root / "guardian_capture_0000000000_2.jsonl.sha256"
        orphan.write_text("0" * 64 + "  guardian_capture_0000000000_2.jsonl.sha256\n")
        writer._enforce_retention_sync()

        assert not orphan.exists()
        await writer.stop()

    @pytest.mark.asyncio
    async def test_retention_never_touches_active_or_state_file(self, config, sink, tmp_capture_root):
        """The sweep must skip the active file and the state file even with
        retention_days=0 (which prunes everything else)."""
        writer = CaptureWALWriter(sink, replace(config, retention_days=0))
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 0}))
        active = tmp_capture_root / ACTIVE_FILENAME
        await _wait_for_records(
            writer, active, '"seq":0', message="the record to be fsynced and accounted"
        )
        writer._save_state()  # ensure the state file exists

        state = tmp_capture_root / STATE_FILENAME
        assert active.exists() and state.exists()

        writer._enforce_retention_sync()

        assert active.exists(), "active file must never be pruned by retention"
        assert state.exists(), "state file must never be pruned by retention"
        await writer.stop()

    def test_retention_never_touches_legacy_active_file(self, config, sink, tmp_capture_root):
        """Compound-failure scenario: the startup migration of the legacy
        active WAL failed (fail-open), so guardian_capture_current.jsonl.gz
        is still in the capture root when retention runs. It matches the
        completed-file glob but holds un-rotated records — retention must
        prune real completed files while never touching it."""
        legacy = tmp_capture_root / LEGACY_ACTIVE_FILENAME
        legacy.write_bytes(b'{"schema_name":"guardian_capture_v1","seq":0}\n')
        completed = tmp_capture_root / "guardian_capture_20260830T000000Z.jsonl.gz"
        completed.write_bytes(b"stale-completed-content")

        # No start(): the startup sweep (which migrates the legacy active
        # file) is exactly the step that failed in this scenario.
        writer = CaptureWALWriter(sink, replace(config, retention_days=0))
        writer._enforce_retention_sync()

        assert legacy.exists(), "legacy active file must never be pruned by retention"
        assert not completed.exists(), "real completed files must still be pruned"

    @pytest.mark.asyncio
    async def test_retention_removes_leftover_plain_completed_files(self, config, sink, tmp_capture_root):
        """Leftover plain completed .jsonl files are retention candidates too."""
        writer = CaptureWALWriter(sink, replace(config, retention_days=0))
        await writer.start()

        old_time = time.time() - (2 * 24 * 3600)
        old_plain = tmp_capture_root / "guardian_capture_0000000000_3.jsonl"
        old_plain.write_text('{"seq": 0}\n')
        os.utime(str(old_plain), (old_time, old_time))

        writer._enforce_retention_sync()
        assert not old_plain.exists()
        await writer.stop()

    @pytest.mark.parametrize(
        "record_auth",
        [
            pytest.param(False, id="plain-records"),
            pytest.param(True, id="record-auth"),
        ],
    )
    @pytest.mark.asyncio
    async def test_byte_quota_enforced(self, config, sink, tmp_capture_root, monkeypatch, record_auth):
        """Rotated segments are deleted when the byte quota is exceeded.

        The quota is asserted on the completed files retention owns — the
        rotated ``*.jsonl.gz`` segments plus their ``.sha256`` sidecars — and
        never on the whole capture root. The active WAL is deliberately
        excluded: retention never deletes it (by design), and its size is
        decided by how much of the batch reached the last rotation check,
        which this test does not control. On a loaded runner ``stop()`` can
        also cancel the shutdown drain at its 10 s bound and leave the entire
        tail in the active file, so the old whole-root total measured the sink
        backlog rather than retention — ``assert 6735 <= 1500`` on
        ``origin/main`` (issue #155), where 6735 B is exactly the byte length
        of the first 95 records of this payload.

        **The batch is not one segment (measured, 2026-12-03).** This test
        never asserted a fixed layout, but it used to *depend* on one: the
        batch is cut by an explicit ``rotate()``, and that only holds while a
        batch stays under ``max_file_bytes``.  The record size is not a
        constant of this test — ``compute_record_auth`` appends a
        ``record_auth`` object (~137 B) to every record whenever
        ``GUARDIAN_CAPTURE_RECORD_AUTH_SECRET`` is in the environment, and
        ``app.main`` calls ``load_dotenv(.env)`` at import, i.e. during pytest
        collection of the full suite (``tests/unit/test_service_ports.py``
        imports it at module scope).  On a host with that secret in ``.env``
        the records here are 207–208 B, so a 10-record batch is 2070–2080 B —
        over ``max_file_bytes=1024`` — and the writer's own size rotation
        fires after records 5 *and* 10.  The 10th lands on the batch boundary:
        the writer rotates the last record away and the explicit ``rotate()``
        then reports ``EMPTY`` ("nothing to rotate") although the segment
        exists.  Observed on ``origin/main``: either
        ``AssertionError: batch 4 produced no completed segment`` or a
        10-segment layout failing the "5 rotated segments" precondition, in
        the same full-suite runs that failed the pre-restart gate.

        So both shapes are exercised here — ``record_auth`` off gives the
        5-segment layout (700–710 B per batch), on gives the writer-rotated
        10-segment layout — and the assertions are written against what is
        actually true in both: the batch is in a completed segment once the
        active WAL is drained, no record is lost, and the sweep must prune the
        completed bytes back under the quota.

        That also fixes the second half of the same assumption: the
        pre-rotation synchronisation used to hunt the batch's last record in
        the ACTIVE file, which never succeeds once the writer has already
        rotated it away (measured: the active file is gone,
        ``_active_file_size`` is 0, and the record exists only inside a
        completed segment — the wait then burned its full 10 s bound).
        """
        # Pin the ambient record-auth secret instead of inheriting it, so the
        # record size is decided by the parameter and not by whether some
        # module happened to load .env into os.environ first.
        if record_auth:
            monkeypatch.setenv(RECORD_AUTH_SECRET_ENV, "quota-test-record-auth")
        else:
            monkeypatch.delenv(RECORD_AUTH_SECRET_ENV, raising=False)

        # Set a small max_capture_bytes
        small_config = replace(config,
            max_capture_bytes=500,  # Very small
            retention_days=365,  # Don't remove old files by age
        )
        writer = CaptureWALWriter(sink, small_config)
        await writer.start()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        # Same bound as ``_wait_until``: long enough for a loaded runner to
        # finish a rotation, short enough to fail a genuinely stuck writer.
        drain_timeout_seconds = 10.0

        from app.capture.gzip_reader import iter_records

        def completed_segments() -> list[Path]:
            """Rotated data files — the units retention accounts for."""
            return sorted(root.glob("guardian_capture_*.jsonl.gz"))

        def active_is_drained() -> bool:
            """True once the active WAL holds no bytes.

            After a rotation the writer either re-opened an empty active file
            (explicit ``rotate()``) or left none behind (its own size
            rotation), so both shapes read as "drained".
            """
            try:
                return active.stat().st_size == 0
            except OSError:
                return True

        def durable_records() -> int:
            """Records readable from the active WAL plus the completed segments.

            A batch's last record may already sit in a completed segment when
            the writer rotated the batch boundary itself, so looking for it in
            the active file only (as ``_wait_for_records`` does) would wait for
            a record that is safely on disk.
            """
            total = 0
            try:
                total += len(list(iter_records(active)))
            except OSError:
                pass  # rotated away and not re-opened yet
            for segment in completed_segments():
                total += len(list(iter_records(segment)))
            return total

        async def drain_into_segment(batch: int) -> None:
            """Get the batch's bytes out of the active WAL into a segment.

            The explicit ``rotate()`` is retried, never asserted on: it reports
            ``EMPTY`` both when the writer has just rotated the batch boundary
            itself and when the size accounting has not caught up yet, and
            neither is an error.  The loop waits on the observable state
            instead — an empty active WAL.
            """
            deadline = time.monotonic() + drain_timeout_seconds
            while not active_is_drained():
                writer.rotate()
                if active_is_drained():
                    return
                assert time.monotonic() < deadline, (
                    f"batch {batch} did not drain out of the active WAL: "
                    f"{writer._active_file_size} B still in flight after "
                    f"{drain_timeout_seconds:g}s"
                )
                await asyncio.sleep(0.01)

        # Cut the segments through the real writer API: wait until the batch is
        # durable and accounted, ask for the rotation, then wait for the
        # observable result — the batch's bytes are in a completed segment and
        # the active WAL is empty.
        batch_size = 10
        batches = 5
        records_written = 0
        for batch in range(batches):
            first_seq = batch * batch_size
            last_seq = first_seq + batch_size - 1
            segments_at_batch_start = len(completed_segments())
            for seq in range(first_seq, last_seq + 1):
                sink.try_put(CaptureEvent(data={"seq": seq, "data": "x" * 50}))
            records_written += batch_size
            await _wait_until(
                lambda: durable_records() >= records_written,
                message=f"batch {batch} ({records_written} records) to be durable",
            )
            await drain_into_segment(batch)
            assert len(completed_segments()) > segments_at_batch_start, (
                f"batch {batch} produced no completed segment "
                f"({writer._active_file_size} B left in the active WAL, "
                f"{len(completed_segments())} segment(s) on disk)"
            )

        # Stop before sweeping: retention runs INSIDE the writer loop in
        # production (never concurrently with rotation), so the manual sweep
        # must not race an in-flight rotation either.
        await writer.stop()

        def completed_bytes() -> int:
            """Bytes retention counts: each segment plus its sidecar.

            Sidecar naming: "<data>.jsonl.sha256" for data "<name>.jsonl.gz",
            i.e. the sidecar is data_path.with_suffix(".sha256").
            """
            return sum(
                f.stat().st_size
                for data_file in completed_segments()
                for f in (data_file, data_file.with_suffix(".sha256"))
                if f.is_file()
            )

        def completed_records() -> int:
            """Records readable back out of the completed segments."""
            from app.capture.gzip_reader import iter_records

            return sum(len(list(iter_records(segment))) for segment in completed_segments())

        segments_before = completed_segments()
        bytes_before = completed_bytes()
        # Lower bound, not equality: the writer may add segments of its own
        # when a batch crosses max_file_bytes (see the docstring).
        assert len(segments_before) >= batches, (
            f"precondition: at least {batches} rotated segments expected "
            f"({records_written} records in {batches} batches), "
            f"found {[f.name for f in segments_before]}"
        )
        # Nothing may be lost or stranded in the active WAL on the way there.
        records_in_segments = completed_records()
        assert records_in_segments == records_written, (
            f"every record must end up in a completed segment: "
            f"{records_in_segments} of {records_written} are in "
            f"{len(segments_before)} segment(s)"
        )
        assert bytes_before > small_config.max_capture_bytes, (
            f"precondition: rotated segments ({bytes_before} B) must exceed the "
            f"{small_config.max_capture_bytes} B quota, otherwise the sweep below proves nothing"
        )

        # Trigger retention manually (the writer checks every 60s, too slow for tests)
        writer._enforce_retention_sync()

        segments_after = completed_segments()
        bytes_after = completed_bytes()
        assert bytes_after <= small_config.max_capture_bytes, (
            f"retention must prune rotated segments back to the quota: "
            f"{bytes_after} B > {small_config.max_capture_bytes} B"
        )
        assert len(segments_after) < len(segments_before), (
            "retention must delete rotated segments when the quota is exceeded, "
            f"but {len(segments_after)} of {len(segments_before)} survived"
        )

        # No orphaned sidecars may remain after quota pruning.
        for sidecar in tmp_capture_root.glob("*.sha256"):
            data_file = sidecar.with_suffix(".gz")
            assert data_file.exists(), f"orphan sidecar after retention: {sidecar.name}"


class TestWALWriterPartialLineRecovery:
    @pytest.mark.asyncio
    async def test_partial_final_line_does_not_corrupt(self, writer, sink, config):
        """A partial record left by a crash tail should not corrupt parsing."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await asyncio.sleep(0.1)
        await writer.stop()

        # Simulate a crash mid-write: a complete record plus an incomplete
        # partial record without its trailing newline.
        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        _append_partial_line(active, '{"seq": 2, "event_type": "crashed"}\n{"incomplete')

        # The reader recovers the complete records; the partial tail is
        # dropped.  Both the pre-crash record (seq 1) and the crashed
        # complete record (seq 2) must be present and valid.
        content = _read_active_text(active)
        lines = [json.loads(line) for line in content.strip().split("\n") if line.strip()]
        seqs = [line["seq"] for line in lines]
        assert 1 in seqs
        assert 2 in seqs

    @pytest.mark.asyncio
    async def test_restart_terminates_partial_line(self, writer, sink, config, tmp_capture_root):
        """On restart the writer terminates a partial trailing line so the
        next record cannot join it (plain-format replacement for the old
        gzip-member isolation)."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await asyncio.sleep(0.1)
        await writer.stop()

        active = tmp_capture_root / ACTIVE_FILENAME
        _append_partial_line(active, '{"partial": true, "cu')
        assert not active.read_bytes().endswith(b"\n")

        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 2}))
        await writer2.stop()

        lines = []
        for ln in active.read_text().splitlines():
            if not ln.strip():
                continue
            try:
                lines.append(json.loads(ln))
            except json.JSONDecodeError:
                continue  # the isolated partial record — dropped by readers
        # seq 2 must be a clean standalone record; the partial record is
        # isolated on its own (invalid) line and never merged into it.
        assert any(ln.get("seq") == 2 for ln in lines)
        merged = [ln for ln in lines if "partial" in ln and ln.get("seq") == 2]
        assert not merged, "partial record must not be merged with the next record"

    @pytest.mark.asyncio
    async def test_multiple_partial_lines_tolerance(self, writer, sink, config, tmp_capture_root):
        """Multiple consecutive partial lines from repeated crashes are all tolerated."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await asyncio.sleep(0.1)
        await writer.stop()

        active = tmp_capture_root / ACTIVE_FILENAME
        _append_partial_line(active, '{"broken1": true}\n')
        _append_partial_line(active, '{"broken2": tru')

        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 2}))
        await writer2.stop()

        seqs = []
        for line in _read_active_text(active).strip().split("\n"):
            if not line.strip():
                continue
            try:
                seqs.append(json.loads(line)["seq"])
            except (json.JSONDecodeError, KeyError):
                continue
        assert 1 in seqs
        assert 2 in seqs


class TestWALWriterLifecycle:
    @pytest.mark.asyncio
    async def test_start_stop_clean(self, writer, sink, config):
        await writer.start()
        sink.try_put(CaptureEvent(data={"test": "lifecycle"}))
        await asyncio.sleep(0.1)
        await writer.stop()
        # Should complete without error

    @pytest.mark.asyncio
    async def test_stop_drains_remaining_events(self, writer, sink, config):
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 0}))
        sink.try_put(CaptureEvent(data={"seq": 1}))
        sink.try_put(CaptureEvent(data={"seq": 2}))
        await writer.stop()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        content = _read_active_text(active)
        lines = [json.loads(line) for line in content.strip().split("\n") if line]
        assert len(lines) == 3
        for i, line in enumerate(lines):
            assert line["seq"] == i


class TestWALWriterMetrics:
    def test_snapshot_returns_metrics(self, writer, sink, config):
        snap = writer.snapshot()
        assert "writer_metrics" in snap
        assert "sink_metrics" in snap
        assert "capture_disk_bytes" in snap
        assert "capture_active_file_format" in snap

    def test_snapshot_includes_disk_bytes(self, writer, sink, config):
        # Create a file to have some disk usage
        root = Path(config.capture_root)
        (root / "test.jsonl").write_text('{"test": true}\n')
        snap = writer.snapshot()
        assert snap["capture_disk_bytes"] >= 1

    def test_snapshot_reports_plain_active_format(self, writer, sink, config):
        writer._active_file = Path(config.capture_root) / ACTIVE_FILENAME
        assert writer.snapshot()["capture_active_file_format"] == "plain"
        writer._active_file = Path(config.capture_root) / LEGACY_ACTIVE_FILENAME
        assert writer.snapshot()["capture_active_file_format"] == "legacy_gzip"
        writer._active_file = None
        assert writer.snapshot()["capture_active_file_format"] is None


# ── Per-record HMAC in WAL writes (Decision 2A) ─────────────────────────

class TestWALRecordAuth:
    """Tests for per-record HMAC authentication in WAL output."""

    @pytest.mark.asyncio
    async def test_record_auth_added_when_secret_set(self, writer, sink, config, monkeypatch):
        """WAL lines carry a record_auth field when RECORD_AUTH_SECRET is set."""
        monkeypatch.setenv("GUARDIAN_CAPTURE_RECORD_AUTH_SECRET", "test-auth-secret")
        await writer.start()
        sink.try_put(CaptureEvent(data={"event_type": "request_received", "seq": 0}))
        await writer.stop()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        content = _read_active_text(active)
        line = json.loads(content.strip())
        assert "record_auth" in line
        assert line["record_auth"]["alg"] == "hmac-sha256"
        assert "key_id" in line["record_auth"]
        assert "mac" in line["record_auth"]

    @pytest.mark.asyncio
    async def test_no_record_auth_when_secret_unset(self, writer, sink, config, monkeypatch):
        """WAL lines have no record_auth field when the secret is unset."""
        monkeypatch.delenv("GUARDIAN_CAPTURE_RECORD_AUTH_SECRET", raising=False)
        await writer.start()
        sink.try_put(CaptureEvent(data={"event_type": "request_received", "seq": 0}))
        await writer.stop()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        content = _read_active_text(active)
        line = json.loads(content.strip())
        assert "record_auth" not in line

    @pytest.mark.asyncio
    async def test_record_auth_mac_verifiable(self, writer, sink, config, monkeypatch):
        """The MAC in record_auth can be verified by recomputing."""
        import hashlib
        import hmac as _hmac
        monkeypatch.setenv("GUARDIAN_CAPTURE_RECORD_AUTH_SECRET", "verify-secret")
        await writer.start()
        sink.try_put(CaptureEvent(data={"event_type": "request_received", "seq": 0}))
        await writer.stop()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        content = _read_active_text(active)
        line_dict = json.loads(content.strip())

        # Strip record_auth, re-serialize, recompute MAC
        stored_auth = line_dict.pop("record_auth")
        line_without_auth = json.dumps(line_dict, separators=(",", ":"), sort_keys=False, default=str)
        expected_mac = _hmac.new(
            b"verify-secret",
            line_without_auth.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        assert stored_auth["mac"] == expected_mac

    @pytest.mark.asyncio
    async def test_record_auth_key_id_consistent(self, writer, sink, config, monkeypatch):
        """All records in one file share the same key_id (same secret)."""
        monkeypatch.setenv("GUARDIAN_CAPTURE_RECORD_AUTH_SECRET", "consistent-secret")
        await writer.start()
        sink.try_put(CaptureEvent(data={"event_type": "request_received", "seq": 0}))
        sink.try_put(CaptureEvent(data={"event_type": "request_completed", "seq": 1}))
        await writer.stop()

        root = Path(config.capture_root)
        active = root / ACTIVE_FILENAME
        lines = [json.loads(line) for line in _read_active_text(active).strip().split("\n")]
        assert len(lines) == 2
        key_ids = {line["record_auth"]["key_id"] for line in lines}
        assert len(key_ids) == 1


# ── Crash-recovery tests (Phase 6) ─────────────────────────────────────


class TestWALWriterCrashRecovery:
    """Simulate crashes mid-write and verify the writer recovers cleanly on restart.

    Each test uses a fresh sink for the second writer instance because
    ``writer.stop()`` closes the sink (puts a sentinel + sets ``_closed``).
    """

    @pytest.mark.asyncio
    async def test_restart_resumes_writing_after_clean_stop(self, writer, sink, config, tmp_capture_root):
        """After a clean stop and restart, the writer appends to the existing
        plain active file (no gzip-member logic involved)."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1, "event_type": "request_received"}))
        sink.try_put(CaptureEvent(data={"seq": 2, "event_type": "request_received"}))
        await writer.stop()

        # Restart with a fresh writer + fresh sink
        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 3, "event_type": "request_received"}))
        await writer2.stop()

        active = tmp_capture_root / ACTIVE_FILENAME
        lines = [json.loads(line) for line in _read_active_text(active).strip().split("\n") if line.strip()]
        seqs = [e["seq"] for e in lines]
        assert seqs == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_partial_line_after_restart_is_appended_not_corrupted(
        self, writer, sink, config, tmp_capture_root
    ):
        """A partial line left by a crash is tolerated — the restart
        terminates it so new writes stay parseable."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1, "event_type": "request_received"}))
        await writer.stop()

        # Simulate crash: a complete record plus an unterminated partial.
        active = tmp_capture_root / ACTIVE_FILENAME
        _append_partial_line(active, '{"seq": 99, "event_type": "crashed"}\n{"partial": true, "cu')

        # Restart writer with fresh sink
        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 2, "event_type": "request_completed"}))
        await writer2.stop()

        # Reader recovers the pre-crash complete records AND the post-restart
        # record; the partial crash tail is dropped (invalid JSON line).
        seqs = []
        for line in _read_active_text(active).strip().split("\n"):
            if not line.strip():
                continue
            try:
                seqs.append(json.loads(line)["seq"])
            except (json.JSONDecodeError, KeyError):
                continue  # partial record — reader may surface or drop it
        assert 1 in seqs
        assert 99 in seqs
        assert 2 in seqs

    @pytest.mark.asyncio
    async def test_state_persisted_across_restart(self, writer, sink, config, tmp_capture_root):
        """Rotation sequence persists across restarts so file names don't collide."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1, "event_type": "request_received"}))
        # Wait until the writer fsynced the record: rotate() would otherwise
        # short-circuit on an empty active file and report EMPTY (the same
        # timing race that failed test_manual_rotate_opens_new_active).
        await _wait_for_records(
            writer,
            tmp_capture_root / ACTIVE_FILENAME,
            '"seq":1',
            message="the first record to be fsynced and accounted before the first rotation",
        )
        # Force a rotation to increment rotation_seq
        _rotated_path(writer.rotate())
        await writer.stop()

        # Restart — the writer should load the persisted rotation_seq
        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        writer2._load_state()
        assert writer2._rotation_seq > 0, "rotation_seq should have been persisted"

        # Next rotation should use the incremented seq
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 2, "event_type": "request_received"}))
        await _wait_for_records(
            writer2,
            tmp_capture_root / ACTIVE_FILENAME,
            '"seq":2',
            message="the post-restart record to be fsynced and accounted before the second rotation",
        )
        result = writer2.rotate()
        assert result.status is RotationStatus.ROTATED
        await writer2.stop()

        # The rotated filename should contain a higher sequence number
        rotated_files = [f for f in tmp_capture_root.iterdir() if f.name.endswith(".jsonl.gz")]
        assert len(rotated_files) >= 2

    @pytest.mark.asyncio
    async def test_corrupt_state_file_falls_back_to_defaults(self, writer, sink, config, tmp_capture_root):
        """If the state file is corrupt, the writer resets to safe defaults."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await writer.stop()

        # Corrupt the state file
        state_path = tmp_capture_root / STATE_FILENAME
        if state_path.exists():
            state_path.write_text('{" BROKEN JSON {{{')

        # Should not raise on restart
        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        writer2._load_state()
        assert writer2._rotation_seq == 0
        assert "started_at" in writer2._state

    @pytest.mark.asyncio
    async def test_no_active_file_after_crash_creates_new_on_restart(
        self, writer, sink, config, tmp_capture_root
    ):
        """If the active file was deleted during a crash, the writer creates a new one."""
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await writer.stop()

        # Simulate crash: delete the active file
        active = tmp_capture_root / ACTIVE_FILENAME
        active.unlink()
        assert not active.exists()

        # Restart — should create a new active file
        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 2}))
        await writer2.stop()

        assert active.exists()
        lines = [json.loads(line) for line in _read_active_text(active).strip().split("\n") if line.strip()]
        assert len(lines) == 1
        assert lines[0]["seq"] == 2

    @pytest.mark.asyncio
    async def test_empty_file_after_crash_is_safe(self, writer, sink, config, tmp_capture_root):
        """An empty active file (crash before any writes) is safe on restart."""
        await writer.start()
        await writer.stop()

        active = tmp_capture_root / ACTIVE_FILENAME
        # File may or may not exist — if it does, it's empty
        if active.exists():
            assert _read_active_text(active) == ""

        # Restart and write
        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 1}))
        await writer2.stop()

        lines = [line for line in _read_active_text(active).strip().split("\n") if line.strip()]
        assert len(lines) == 1
        assert json.loads(lines[0])["seq"] == 1

    @pytest.mark.asyncio
    async def test_writer_survives_disk_full_simulated(self, writer, sink, config, tmp_capture_root):
        """If writes fail (simulated disk full), the writer logs but doesn't crash.

        The failure is installed by monkeypatching ``_write_event_sync``, and
        the writer resolves that attribute only when it drains the *next*
        event — not when the patch is set.  A fixed ``asyncio.sleep`` before
        the restore therefore races the drain: under load the restore won, the
        "lost" write went through, and ``assert 2 not in seqs`` failed 3 of 40
        isolated runs on pristine ``dec09ac`` (#137).  Each step below waits on
        state this test can observe instead:

        * seq 1 is durable *before* the patch goes in, so the failing write can
          only ever be attributed to seq 2 — this file's ``_wait_for_records``
          helper, which also waits for the writer's byte accounting to reach
          the flushed record;
        * the failing write has actually been *called* for seq 2, which is what
          proves the patch was still in place when the writer drained it;
        * seq 3 is durable after the restore, before the writer is stopped.

        The three assertions are unchanged; waiting for the call makes
        ``assert 2 not in seqs`` verified instead of assumed.
        """
        await writer.start()
        active = tmp_capture_root / ACTIVE_FILENAME

        sink.try_put(CaptureEvent(data={"seq": 1}))
        await _wait_for_records(
            writer,
            active,
            '"seq":1',
            message="seq 1 to be fsynced and accounted before the write is patched",
        )

        # Patch _write_event_sync to simulate failure.  The call log is the
        # synchronisation point: it fills in only once the writer has resolved
        # and invoked the patched method for its event.
        original_write = writer._write_event_sync
        failed_seqs: list[int | None] = []

        def failing_write(event):
            failed_seqs.append(event.data.get("seq"))
            return False  # Simulate write failure

        writer._write_event_sync = failing_write
        try:
            sink.try_put(CaptureEvent(data={"seq": 2}))
            # The patch may only be lifted once the failure has actually fired:
            # restoring it earlier lets the still-queued write succeed instead.
            await _wait_until(
                lambda: 2 in failed_seqs,
                message="the writer to drain seq 2 through the patched (failing) write",
            )
        finally:
            writer._write_event_sync = original_write

        # Restore and verify recovery
        sink.try_put(CaptureEvent(data={"seq": 3}))
        await _wait_for_records(
            writer,
            active,
            '"seq":3',
            message="seq 3 to be fsynced and accounted after the write was restored",
        )
        await writer.stop()

        lines = [json.loads(line) for line in _read_active_text(active).strip().split("\n") if line.strip()]
        seqs = [e["seq"] for e in lines]
        # seq 1 was written before failure; seq 2 was lost; seq 3 recovered
        assert 1 in seqs
        assert 3 in seqs
        assert 2 not in seqs

    @pytest.mark.asyncio
    async def test_hmac_preserved_across_restart(self, writer, sink, config, tmp_capture_root, monkeypatch):
        """Per-record HMAC continues to work after a writer restart."""
        monkeypatch.setenv("GUARDIAN_CAPTURE_RECORD_AUTH_SECRET", "crash-recovery-secret")
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1, "event_type": "request_received"}))
        await writer.stop()

        # Restart with fresh sink
        sink2 = CaptureSink(max_pending_events=config.max_pending_events)
        writer2 = CaptureWALWriter(sink2, config)
        await writer2.start()
        sink2.try_put(CaptureEvent(data={"seq": 2, "event_type": "request_completed"}))
        await writer2.stop()

        active = tmp_capture_root / ACTIVE_FILENAME
        lines = [json.loads(line) for line in _read_active_text(active).strip().split("\n") if line.strip()]
        assert len(lines) == 2
        for line in lines:
            assert "record_auth" in line
            assert line["record_auth"]["alg"] == "hmac-sha256"
        # Both should have the same key_id (same secret)
        key_ids = {line["record_auth"]["key_id"] for line in lines}
        assert len(key_ids) == 1


# ── Startup sweep + legacy migration (feedback C3, 2026-08-30) ─────────


class TestWALWriterStartupSweep:
    """start() hardening: temp cleanup, leftover compression, legacy migration."""

    @pytest.mark.asyncio
    async def test_sweep_compresses_leftover_plain_completed_file(self, config, tmp_capture_root):
        leftover = tmp_capture_root / "guardian_capture_1690000000_5.jsonl"
        leftover.write_text('{"seq": 0}\n{"seq": 1}\n')

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        await writer.stop()

        assert not leftover.exists(), "plain leftover must be compressed into its .gz"
        target = tmp_capture_root / "guardian_capture_1690000000_5.jsonl.gz"
        assert target.exists()
        with gzip.open(target, "rt", encoding="utf-8") as f:
            assert [json.loads(ln)["seq"] for ln in f if ln.strip()] == [0, 1]
        sidecar = target.with_suffix(".sha256")
        assert sidecar.exists()
        assert sidecar.read_text() == (
            f"{hashlib.sha256(target.read_bytes()).hexdigest()}  {target.name}\n"
        )

    @pytest.mark.asyncio
    async def test_sweep_removes_stale_tmp_files(self, config, tmp_capture_root):
        stale_tmp = tmp_capture_root / "guardian_capture_1690000000_4.jsonl.gz.tmp"
        stale_tmp.write_bytes(b"partial-gzip")
        stale_state_tmp = tmp_capture_root / ".capture_state.json.tmp"
        stale_state_tmp.write_text("{}")

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        await writer.stop()

        assert not stale_tmp.exists()
        assert not stale_state_tmp.exists()

    @pytest.mark.asyncio
    async def test_sweep_completes_interrupted_rotation(self, config, tmp_capture_root):
        """A crash between rename and compression leaves plain bytes under a
        .jsonl.gz name; the sweep compresses them in place."""
        interrupted = tmp_capture_root / "guardian_capture_1690000000_7.jsonl.gz"
        interrupted.write_text('{"seq": 0}\n{"seq": 1}\n')  # plain, despite the name

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        await writer.stop()

        assert interrupted.exists()
        assert interrupted.read_bytes()[:2] == b"\x1f\x8b", "must be real gzip now"
        with gzip.open(interrupted, "rt", encoding="utf-8") as f:
            assert [json.loads(ln)["seq"] for ln in f if ln.strip()] == [0, 1]
        assert interrupted.with_suffix(".sha256").exists()

    @pytest.mark.asyncio
    async def test_sweep_never_touches_new_active_file(self, config, tmp_capture_root):
        active = tmp_capture_root / ACTIVE_FILENAME
        active.write_text('{"pre_existing": true}\n')

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await writer.stop()

        # The pre-existing plain active file is appended to, not archived.
        lines = [json.loads(ln) for ln in active.read_text().splitlines() if ln.strip()]
        assert lines[0] == {"pre_existing": True}
        assert lines[-1]["seq"] == 1


class TestWALWriterLegacyMigration:
    """Legacy stream-gzip active files are renamed at startup, never appended."""

    @pytest.mark.asyncio
    async def test_legacy_gzip_active_renamed_at_startup(self, config, tmp_capture_root):
        legacy = _write_legacy_gzip_active(tmp_capture_root, [{"seq": 0}])
        old_time = time.time() - 7200
        os.utime(str(legacy), (old_time, old_time))

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()

        assert not legacy.exists(), "legacy active file must be renamed away"
        # The migrated file is a completed-style .jsonl.gz (timestamp from
        # its mtime) and remains valid gzip with the original records.
        migrated = [p for p in tmp_capture_root.glob("guardian_capture_*.jsonl.gz")]
        assert len(migrated) == 1
        assert migrated[0].name != LEGACY_ACTIVE_FILENAME
        with gzip.open(migrated[0], "rt", encoding="utf-8") as f:
            assert [json.loads(ln)["seq"] for ln in f if ln.strip()] == [0]
        assert migrated[0].with_suffix(".sha256").exists(), "migrated file gets a sidecar"

        # New writes go to a fresh PLAIN active file.
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await asyncio.sleep(0.2)
        await writer.stop()

        active = tmp_capture_root / ACTIVE_FILENAME
        assert active.exists()
        assert active.read_bytes()[:2] != b"\x1f\x8b"
        assert [json.loads(ln)["seq"] for ln in active.read_text().splitlines() if ln.strip()] == [1]
        # The migrated legacy file was never appended to.
        with gzip.open(migrated[0], "rt", encoding="utf-8") as f:
            assert [json.loads(ln)["seq"] for ln in f if ln.strip()] == [0]

    @pytest.mark.asyncio
    async def test_legacy_active_seq_persisted(self, config, tmp_capture_root):
        """Migrating the legacy file consumes a rotation_seq so later
        rotations cannot collide with the migrated name."""
        legacy = _write_legacy_gzip_active(tmp_capture_root, [{"seq": 0}])

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        # The legacy .gz active file is renamed as-is at startup — it is
        # never appended to, so the plain active file takes over.
        assert not Path(legacy).exists(), "legacy active file must be migrated away"
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await _wait_for_records(
            writer,
            tmp_capture_root / ACTIVE_FILENAME,
            '"seq":1',
            message="the record to be fsynced and accounted before the manual rotation",
        )
        rotated = _rotated_path(writer.rotate())
        await writer.stop()

        migrated = [p for p in tmp_capture_root.glob("guardian_capture_*.jsonl.gz")
                    if rotated != p]
        assert migrated, "legacy file should be present under a completed name"
        assert rotated.name != migrated[0].name, "no name collision"

    @pytest.mark.asyncio
    async def test_stale_mtime_plain_active_still_active(self, config, tmp_capture_root):
        """A plain 'current' file is the NEW-format active file regardless of
        age — it is appended to, never archived (only the legacy .gz active
        file is migrated at startup)."""
        active = tmp_capture_root / ACTIVE_FILENAME
        active.write_text('{"pre_existing": true}\n')
        old_time = time.time() - 7200
        os.utime(str(active), (old_time, old_time))

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        sink.try_put(CaptureEvent(data={"seq": 1}))
        await asyncio.sleep(0.2)
        await writer.stop()

        lines = [json.loads(ln) for ln in active.read_text().splitlines() if ln.strip()]
        assert lines[0] == {"pre_existing": True}
        assert lines[-1]["seq"] == 1
        assert not list(tmp_capture_root.glob("guardian_capture_*.jsonl.gz")), \
            "the plain active file must not be rotated away by startup"


# ── Rotation-time integrity verification (issue #156) ───────────────────
#
# Three archived segments turned out not to be valid gzip months after they
# were written; their ``.sha256`` sidecars matched the corrupt bytes, so the
# writer had hashed and closed a broken stream.  The writer now verifies every
# segment it produces, and a segment that fails is KEPT (its readable prefix is
# the only surviving record) and flagged with a ``.jsonl.corrupt`` marker.

SEGMENT_GLOB = "guardian_capture_*.jsonl.gz"


def _corrupt_marker_for(segment: Path) -> Path:
    """The marker the writer pairs with ``segment`` (``with_suffix`` family)."""
    return segment.with_suffix(CORRUPT_MARKER_SUFFIX)


def _truncated_gzip_bytes(payload: bytes) -> bytes:
    """A gzip stream cut short of its trailer: valid magic, no valid stream."""
    return gzip.compress(payload)[:-8]


def _scrambled_gzip_bytes(payload: bytes) -> bytes:
    """A gzip stream whose deflate body was overwritten (the #156 third shape)."""
    data = bytearray(gzip.compress(payload))
    for index in range(10, max(11, len(data) - 8)):
        data[index] ^= 0xFF
    return bytes(data)


def _gzip_payload_of(segment: Path) -> bytes:
    with gzip.open(str(segment), "rb") as handle:
        return handle.read()


def _records_in(segment: Path) -> list:
    """The ``seq`` values of every record in a readable segment."""
    lines = [
        line for line in _gzip_payload_of(segment).decode("utf-8").split("\n") if line.strip()
    ]
    return [json.loads(line)["seq"] for line in lines]


class _ArmedFileHandle:
    """The writer's live active handle, paused on its next ``write``.

    Models the window that matters for #156/Q2: a write that has already been
    handed to the active descriptor while a rotation closes that descriptor and
    renames the file under it.
    """

    def __init__(self, handle, armed: threading.Event, release: threading.Event) -> None:
        self._handle = handle
        self._armed = armed
        self._release = release

    def write(self, data):
        self._armed.set()
        if not self._release.wait(timeout=10):
            raise AssertionError("the test never released the armed write")
        return self._handle.write(data)

    def __getattr__(self, name):
        return getattr(self._handle, name)


def _run_in_thread(target: Callable[[], object]):
    """Run ``target`` in a thread, capturing its result and any exception."""
    holder: dict = {}

    def _runner() -> None:
        try:
            holder["result"] = target()
        except BaseException as exc:  # noqa: BLE001 — the assertion is about what escapes
            holder["error"] = exc

    thread = threading.Thread(target=_runner, name="capture-rotate-test")
    thread.start()
    return thread, holder


class TestGzipVerification:
    """``_verify_gzip_stream`` is the check the rotation path trusts."""

    def test_valid_stream_verifies(self, tmp_path):
        payload = b'{"seq": 1}\n{"seq": 2}\n'
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(gzip.compress(payload))
        assert _verify_gzip_stream(segment) is None
        assert _verify_gzip_stream(segment, expected_plain_bytes=len(payload)) is None

    def test_truncated_stream_is_rejected(self, tmp_path):
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(_truncated_gzip_bytes(b'{"seq": 1}\n' * 5))
        problem = _verify_gzip_stream(segment)
        assert problem is not None
        assert "truncated" in problem

    def test_scrambled_stream_is_rejected(self, tmp_path):
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(_scrambled_gzip_bytes(b'{"seq": 1}\n' * 5))
        problem = _verify_gzip_stream(segment)
        assert problem is not None
        assert problem.startswith("invalid gzip stream")

    def test_plain_jsonl_is_rejected(self, tmp_path):
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(b'{"seq": 1}\n')
        problem = _verify_gzip_stream(segment)
        assert problem is not None
        assert problem.startswith("not gzip")

    def test_trailing_bytes_are_rejected(self, tmp_path):
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(gzip.compress(b'{"seq": 1}\n') + b"garbage")
        problem = _verify_gzip_stream(segment)
        assert problem is not None
        assert "unexpected bytes after the gzip trailer" in problem

    def test_missing_file_reports_unreadable(self, tmp_path):
        problem = _verify_gzip_stream(tmp_path / "absent.jsonl.gz")
        assert problem is not None
        assert problem.startswith("unreadable")

    def test_multi_member_stream_verifies(self, tmp_path):
        """Concatenated gzip members are valid gzip and must not be flagged.

        The previous stream-gzip writer appended a fresh member on every
        restart, so a migrated legacy file is legitimately multi-member.
        """
        payload_a = b'{"seq": 1}\n'
        payload_b = b'{"seq": 2}\n'
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(gzip.compress(payload_a) + gzip.compress(payload_b))
        assert _verify_gzip_stream(segment) is None
        assert _verify_gzip_stream(segment, expected_plain_bytes=len(payload_a + payload_b)) is None

    def test_truncated_final_member_is_rejected(self, tmp_path):
        """A multi-member artifact whose LAST member is cut is still corrupt."""
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(gzip.compress(b'{"seq": 1}\n') + _truncated_gzip_bytes(b'{"seq": 2}\n'))
        problem = _verify_gzip_stream(segment)
        assert problem is not None
        assert "truncated" in problem and "member 2" in problem

    def test_short_payload_is_rejected_though_the_stream_is_valid(self, tmp_path):
        """The decisive case: a *self-consistent* stream of the wrong length.

        Nothing in the deflate stream is broken — zlib is happy — so only the
        comparison against the plain byte count catches it.  This is the shape
        that would otherwise be silently wrong.
        """
        plain = b'{"seq": 1, "data": "x"}\n' * 20
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(gzip.compress(plain[: len(plain) // 2]))  # valid, half the data
        assert _verify_gzip_stream(segment) is None, "a valid short stream decodes cleanly"
        problem = _verify_gzip_stream(segment, expected_plain_bytes=len(plain))
        assert problem is not None
        assert "decompressed payload is" in problem


class TestRotationVerifiesItsOutput:
    """A rotation that produces a corrupt segment is detected at once."""

    @pytest.mark.asyncio
    async def test_corrupt_rotation_is_detected_marked_and_kept(
        self, writer, sink, config, caplog
    ):
        """A rotation that "succeeds" but leaves an invalid gzip is caught.

        The compressor is replaced by the exact shape #156 reports: gzip
        framing, a stream that dies, and no exception — so the rotation itself
        believes it worked.  Before this check the segment was certified with a
        sidecar and never looked at again.
        """
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 200}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the rotation")

        payload = b"".join(json.dumps({"seq": i}).encode() + b"\n" for i in range(5))
        corrupt = _truncated_gzip_bytes(payload)

        def _compress_corruptly(src_path, dst_path):
            dst_path.write_bytes(corrupt)

        with caplog.at_level(logging.ERROR):
            with patch.object(writer, "_compress_atomically_sync", side_effect=_compress_corruptly):
                result = writer.rotate()

        # A segment that was produced but does not verify is still ROTATED: the
        # file exists and is kept, and its path reports exactly that (#168).
        segment = _rotated_path(result)
        assert segment.exists(), "the corrupt segment must be kept"
        assert segment.read_bytes() == corrupt, "the segment bytes must be untouched"
        assert not segment.with_suffix(".sha256").exists(), (
            "a segment that does not decompress must not be certified with a sidecar"
        )

        marker = _corrupt_marker_for(segment)
        assert marker.exists(), "the defect must be visible next to the segment"
        record = json.loads(marker.read_text())
        assert record["segment"] == segment.name
        assert record["failure"] and "truncated" in record["failure"]
        assert record["size_bytes"] == len(corrupt)
        assert record["readable_records"] == 5, record
        assert "kept in place" in record["action"]

        metrics = writer.snapshot()["writer_metrics"]
        assert metrics["segments_corrupt"] == 1
        assert metrics["files_rotated"] == 1, "the segment was still produced"

        errors = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR]
        assert any("CAPTURE SEGMENT CORRUPT" in message for message in errors), caplog.text
        assert any(segment.name in message for message in errors), caplog.text

        await writer.stop()

    @pytest.mark.asyncio
    async def test_corrupt_segment_survives_stop_and_retention(
        self, writer, sink, config
    ):
        """Nothing deletes a corrupt segment behind the operator's back."""
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 200}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the rotation")

        corrupt = _truncated_gzip_bytes(b'{"seq": 1}\n{"seq": 2}\n')

        def _compress_corruptly(src_path, dst_path):
            dst_path.write_bytes(corrupt)

        with patch.object(writer, "_compress_atomically_sync", side_effect=_compress_corruptly):
            segment = _rotated_path(writer.rotate())

        await writer.stop()
        assert segment.exists() and segment.read_bytes() == corrupt, "stop() must not touch it"

        # A retention sweep that keeps 7 days must not remove a fresh segment,
        # and the marker must never be swept as a unit of its own.
        writer._enforce_retention_sync()
        assert segment.exists() and segment.read_bytes() == corrupt
        assert _corrupt_marker_for(segment).exists()
        assert writer.snapshot()["writer_metrics"]["segments_corrupt"] == 1

    @pytest.mark.asyncio
    async def test_short_payload_rotation_is_detected(self, writer, sink, config):
        """A rotation whose segment decompresses cleanly but is short is caught.

        This is the answer to #156's "can it be silently wrong?" question, as a
        test: the produced stream is perfectly valid gzip, and only the plain
        byte count reveals that records went missing.
        """
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        for seq in range(4):
            sink.try_put(CaptureEvent(data={"seq": seq, "data": "x" * 100}))
        await _wait_for_records(writer, active, '"seq":3', message="the batch before the rotation")

        def _compress_half(src_path, dst_path):
            raw = src_path.read_bytes()
            dst_path.write_bytes(gzip.compress(raw[: len(raw) // 2]))  # valid, truncated payload

        with patch.object(writer, "_compress_atomically_sync", side_effect=_compress_half):
            segment = _rotated_path(writer.rotate())

        assert _verify_gzip_stream(segment) is None, "the artifact is a valid gzip stream"
        marker = _corrupt_marker_for(segment)
        assert marker.exists(), "a valid-but-short segment must still be flagged"
        assert "decompressed payload is" in json.loads(marker.read_text())["failure"]
        assert not segment.with_suffix(".sha256").exists()
        assert writer.snapshot()["writer_metrics"]["segments_corrupt"] == 1
        await writer.stop()

    @pytest.mark.asyncio
    async def test_failed_rotation_recovery_does_not_certify_a_corrupt_segment(
        self, writer, sink, config, caplog
    ):
        """The recovery path used to treat gzip *magic bytes* as success.

        A rotation that fails after the compression step (here: the compressor
        writes gzip framing and then raises) reaches
        ``_recover_failed_rotation``: it now verifies instead of trusting two
        magic bytes, so the segment is flagged rather than counted as a clean
        rotation with a sidecar.
        """
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 200}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the rotation")

        corrupt = _scrambled_gzip_bytes(b'{"seq": 1}\n' * 4)

        def _compress_then_fail(src_path, dst_path):
            dst_path.write_bytes(corrupt)
            raise OSError(errno.EIO, "simulated compression failure")

        with caplog.at_level(logging.ERROR):
            with patch.object(writer, "_compress_atomically_sync", side_effect=_compress_then_fail):
                result = writer.rotate()

        assert result.status is RotationStatus.FAILED, "a failed rotation reports FAILED"
        assert result.path is None, "a failed rotation reports no segment"
        assert "simulated compression failure" in (result.error or ""), result.error
        segments = list(Path(config.capture_root).glob(SEGMENT_GLOB))
        assert len(segments) == 1
        segment = segments[0]
        assert segment.read_bytes() == corrupt, "the corrupt segment must be kept"
        assert not segment.with_suffix(".sha256").exists(), "the recovery path must not certify it"
        assert _corrupt_marker_for(segment).exists()
        metrics = writer.snapshot()["writer_metrics"]
        assert metrics["write_failures"] == 1
        assert metrics["segments_corrupt"] == 1
        await writer.stop()

    @pytest.mark.asyncio
    async def test_healthy_rotation_still_produces_a_verified_segment(self, writer, sink, config):
        """The verification must not disturb a healthy rotation."""
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        for seq in range(3):
            sink.try_put(CaptureEvent(data={"seq": seq, "data": "x" * 100}))
        await _wait_for_records(writer, active, '"seq":2', message="the batch before the rotation")

        segment = _rotated_path(writer.rotate())
        assert _verify_gzip_stream(segment) is None
        assert _records_in(segment) == [0, 1, 2]
        sidecar = segment.with_suffix(".sha256")
        assert sidecar.exists()
        assert sidecar.read_text() == f"{hashlib.sha256(segment.read_bytes()).hexdigest()}  {segment.name}\n"
        assert not _corrupt_marker_for(segment).exists()
        assert writer.snapshot()["writer_metrics"]["segments_corrupt"] == 0
        await writer.stop()

    @pytest.mark.asyncio
    async def test_manual_rotate_is_serialised_against_an_in_flight_write(
        self, writer, sink, config
    ):
        """The rotation endpoint must not close the file a write is using.

        ``POST /api/capture/rotate`` runs ``rotate()`` through
        ``asyncio.to_thread``, i.e. in a worker thread the writer task does not
        control.  The write below is paused with its record already handed to
        the live active descriptor — the exact window in which a rotation that
        is not serialised closes that descriptor and renames its file.  Without
        ``_fs_lock`` the write then raises ``ValueError`` from the closed file
        object (and the record is gone); with the lock the rotation waits, the
        write finishes, and the segment holds both records.
        """
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 100}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the race")

        armed = threading.Event()
        release = threading.Event()
        writer._active_fd = _ArmedFileHandle(writer._active_fd, armed, release)

        write_thread, write_holder = _run_in_thread(
            lambda: writer._write_event_sync(CaptureEvent(data={"seq": 2, "data": "y" * 100}))
        )
        assert armed.wait(timeout=10), "the write under test never armed"
        rotate_thread, rotate_holder = _run_in_thread(writer.rotate)
        # Widen the window: an unserialised rotation reaches the close and the
        # rename while the write is still in flight.  Not an assertion itself.
        time.sleep(0.2)
        release.set()
        write_thread.join(timeout=10)
        rotate_thread.join(timeout=10)

        assert not write_thread.is_alive(), "the write never finished"
        assert not rotate_thread.is_alive(), "the rotation never finished"
        assert "error" not in write_holder, (
            f"the in-flight write failed: {write_holder.get('error')!r}"
        )
        assert "error" not in rotate_holder, (
            f"the rotation failed: {rotate_holder.get('error')!r}"
        )
        assert write_holder.get("result") is True, "the in-flight record must be written"

        segment = _rotated_path(rotate_holder["result"])
        assert _verify_gzip_stream(segment) is None
        assert _records_in(segment) == [1, 2], (
            "the record written during rotation was lost or torn out of the segment"
        )
        assert writer.snapshot()["writer_metrics"]["segments_corrupt"] == 0
        await writer.stop()

    @pytest.mark.asyncio
    async def test_retention_removes_the_marker_with_its_segment(self, writer, sink, config):
        """The marker travels with its segment; it is never swept on its own."""
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 200}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the rotation")

        def _compress_corruptly(src_path, dst_path):
            dst_path.write_bytes(_truncated_gzip_bytes(b'{"seq": 1}\n'))

        with patch.object(writer, "_compress_atomically_sync", side_effect=_compress_corruptly):
            segment = _rotated_path(writer.rotate())
        marker = _corrupt_marker_for(segment)
        assert marker.exists()

        old = time.time() - 30 * 86400
        for path in (segment, marker):
            os.utime(str(path), (old, old))
        writer._enforce_retention_sync()

        assert not segment.exists(), "retention still retires old segments"
        assert not marker.exists(), "the marker must not outlive its segment"
        await writer.stop()


class TestSchedulerRotationIsFailOpen:
    """A failed rotation must never kill the writer task (issue #168).

    The writer task rotates by calling ``_rotate_file_sync()`` directly and
    ignores its result, so a failed rotation has to be *reported*, never
    raised, or the capture stream would stop for the rest of the process.
    """

    @pytest.mark.asyncio
    async def test_writer_task_survives_a_failed_rotation(self, writer, sink, config):
        writer._config = replace(config, max_file_bytes=1024)
        await writer.start()

        def _fail(src_path, dst_path):
            raise OSError(errno.EIO, "simulated compression failure")

        # Enough bytes to make the writer's own size threshold fire mid-run.
        with patch.object(writer, "_compress_atomically_sync", side_effect=_fail):
            for seq in range(5):
                sink.try_put(CaptureEvent(data={"seq": seq, "data": "x" * 200}))
            await _wait_until(
                lambda: writer.snapshot()["writer_metrics"]["write_failures"] >= 1,
                message="the automatic rotation to fail once",
            )

            # The loop must still be alive: the next record is written and
            # fsynced.  Asserted on the writer's own byte counter, not on the
            # active file's contents: the size threshold is still armed, so a
            # later write can rotate the record we just looked for into a
            # segment (the same move that made #167 flaky).
            written_before = writer.snapshot()["writer_metrics"]["bytes_written"]
            sink.try_put(CaptureEvent(data={"seq": 99, "data": "y" * 20}))
            await _wait_until(
                lambda: writer.snapshot()["writer_metrics"]["bytes_written"] > written_before,
                message="a record written and fsynced after the failed rotation",
            )

        assert not writer._task.done(), "the writer task must survive a failed rotation"
        assert writer.snapshot()["writer_metrics"]["write_failures"] >= 1
        await writer.stop()



class TestFailedRotationRecoveryOutcomes:
    """What a failed rotation leaves behind, both shapes (issue #168).

    ``rotation_failed`` says the rotation did not complete — it is *not* a
    promise that the records are back in the active file.  Recovery either
    restores the plain file (nothing was compressed yet) or keeps the segment
    where it is (the bytes already existed, so there is nothing to move back).
    Both are documented in ``docs/API_REFERENCE.md``; both are pinned here.
    """

    @pytest.mark.asyncio
    async def test_failed_rotation_keeps_the_records(self, writer, sink, config):
        """Outcome 1: the plain file comes back to the active slot."""
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 100}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the rotation")

        def _fail(src_path, dst_path):
            raise OSError(errno.EIO, "simulated compression failure")

        with patch.object(writer, "_compress_atomically_sync", side_effect=_fail):
            result = writer.rotate()

        assert result.status is RotationStatus.FAILED
        assert result.path is None
        assert "simulated compression failure" in (result.error or "")
        assert active.exists(), "the failed rotation restored the active file"
        assert '"seq":1' in _read_active_text(active), "no record may be lost"
        assert not list(Path(config.capture_root).glob(SEGMENT_GLOB)), (
            "a failed rotation must not leave a segment behind"
        )
        await writer.stop()

    @pytest.mark.asyncio
    async def test_failure_after_compression_keeps_a_verified_segment(
        self, writer, sink, config
    ):
        """Outcome 2: the segment bytes exist, so recovery keeps and seals it.

        Compression writes a valid gzip and *then* a later step raises.  The
        plain source is gone, so nothing can be restored to the active slot:
        the records live in the segment.  This is why ``rotation_failed`` must
        not be read as "the records are back in the active file".
        """
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 100}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the rotation")

        def _compress_then_fail(src_path, dst_path):
            dst_path.write_bytes(gzip.compress(src_path.read_bytes()))
            raise OSError(errno.EIO, "post-compression stage failed")

        with patch.object(writer, "_compress_atomically_sync", side_effect=_compress_then_fail):
            result = writer.rotate()

        assert result.status is RotationStatus.FAILED
        assert result.path is None, "the rotation did not complete"
        assert "post-compression stage failed" in (result.error or "")

        segments = list(Path(config.capture_root).glob(SEGMENT_GLOB))
        assert len(segments) == 1, "the produced segment is kept, never deleted"
        segment = segments[0]
        assert _verify_gzip_stream(segment) is None
        assert _records_in(segment) == [1], "the records are in the segment"
        assert segment.with_suffix(".sha256").exists(), (
            "recovery sealed the segment it could read"
        )
        assert not _corrupt_marker_for(segment).exists()
        assert not _active_contains(active, '"seq":1'), (
            "the records were NOT restored to the active file — that is the "
            "second recovery outcome, not a bug"
        )
        await writer.stop()

    @pytest.mark.asyncio
    async def test_rotate_never_raises_on_a_message_less_oserror(self, writer, sink, config):
        """``OSError()`` has an empty ``str()``; the contract still holds.

        The result type must never turn a message-less failure into a
        ``ValueError`` on the failure path — that would break ``rotate()``'s
        never-raise promise exactly where the writer task depends on it.
        """
        writer._config = replace(config, max_file_bytes=1 << 20)
        await writer.start()
        active = Path(config.capture_root) / ACTIVE_FILENAME
        sink.try_put(CaptureEvent(data={"seq": 1, "data": "x" * 100}))
        await _wait_for_records(writer, active, '"seq":1', message="seq 1 before the rotation")

        def _fail_silently(src_path, dst_path):
            raise OSError()

        with patch.object(writer, "_compress_atomically_sync", side_effect=_fail_silently):
            result = writer.rotate()  # must not raise

        assert result.status is RotationStatus.FAILED
        assert result.error, "an empty exception message is normalised"
        assert "OSError" in result.error
        assert '"seq":1' in _read_active_text(active), "no record may be lost"
        await writer.stop()


class TestStartupSweepIntegrity:
    """The startup sweep must not certify (or compress) a corrupt artifact."""

    @pytest.mark.asyncio
    async def test_truncated_legacy_active_file_is_marked_not_certified(
        self, config, tmp_capture_root, caplog
    ):
        """The historic shape: a crash left the legacy stream-gzip active file
        truncated; the sweep renamed it as-is and hashed the broken bytes.

        Now the migrated file is verified: it is kept, marked and *not*
        registered with a sidecar.
        """
        legacy = tmp_capture_root / LEGACY_ACTIVE_FILENAME
        legacy.write_bytes(_truncated_gzip_bytes(b'{"seq": 0, "event": "crashed"}\n'))

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        with caplog.at_level(logging.ERROR):
            await writer.start()
            await writer.stop()

        assert not legacy.exists(), "the legacy active file must still be renamed away"
        migrated = list(tmp_capture_root.glob(SEGMENT_GLOB))
        assert len(migrated) == 1
        segment = migrated[0]
        assert segment.exists() and segment.stat().st_size > 0, "the segment must be kept"
        assert not segment.with_suffix(".sha256").exists(), (
            "a truncated segment must not be certified with a sidecar"
        )
        record = json.loads(_corrupt_marker_for(segment).read_text())
        assert "truncated" in record["failure"]
        assert record["readable_records"] == 1
        assert writer.snapshot()["writer_metrics"]["segments_corrupt"] == 1
        errors = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR]
        assert any("CAPTURE SEGMENT CORRUPT" in message for message in errors), caplog.text

    @pytest.mark.asyncio
    async def test_multi_member_legacy_active_file_migrates_as_healthy(
        self, config, tmp_capture_root, caplog
    ):
        """A valid multi-member legacy file keeps its sidecar and is not flagged.

        This is the false positive the verifier must not produce: the legacy
        writer appended a fresh gzip member per restart, and concatenated
        members are valid gzip (RFC 1952).
        """
        legacy = tmp_capture_root / LEGACY_ACTIVE_FILENAME
        legacy.write_bytes(
            gzip.compress(b'{"seq": 0}\n') + gzip.compress(b'{"seq": 1}\n')
        )

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        with caplog.at_level(logging.ERROR):
            await writer.start()
            await writer.stop()

        migrated = list(tmp_capture_root.glob(SEGMENT_GLOB))
        assert len(migrated) == 1
        segment = migrated[0]
        assert segment.with_suffix(".sha256").exists(), "a healthy artifact keeps its sidecar"
        assert not _corrupt_marker_for(segment).exists(), "a valid multi-member file is not corrupt"
        assert writer.snapshot()["writer_metrics"]["segments_corrupt"] == 0
        with gzip.open(str(segment), "rt", encoding="utf-8") as handle:
            assert [json.loads(line)["seq"] for line in handle if line.strip()] == [0, 1]
        assert not [rec for rec in caplog.records if "CORRUPT" in rec.getMessage()]

    @pytest.mark.asyncio
    async def test_sweep_does_not_compress_a_corrupt_marker(self, config, tmp_capture_root):
        """A ``.corrupt`` marker matches the sweep's glob; it must be ignored."""
        marker = tmp_capture_root / f"guardian_capture_111_1.jsonl{CORRUPT_MARKER_SUFFIX}"
        marker.write_text(json.dumps({"segment": "guardian_capture_111_1.jsonl.gz"}))

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        await writer.stop()

        assert marker.exists(), "the marker must survive the sweep untouched"
        assert marker.read_text() == json.dumps({"segment": "guardian_capture_111_1.jsonl.gz"})
        assert not (tmp_capture_root / "guardian_capture_111_1.jsonl.gz").exists(), (
            "the sweep must never compress a marker into a bogus segment"
        )


# ── Review findings on the first round of #156 work ─────────────────────
#
# Three verified defects in the verification code itself: unbounded expansion
# in one decompress call, the startup sweep rewriting already-flagged evidence,
# and a gzip member header split across a read boundary being misjudged.

#: A payload that would expand to 32 MiB in a single decompress call.  Small
#: enough for CI, hostile enough that an uncapped call peaks at ~33 MiB while
#: the capped path stays under a megabyte.
_REPETITIVE_PAYLOAD = b'{"z": "' + b"a" * (32 * 1024 * 1024) + b'"}\n'

#: Peak traced memory the capped verification may use for that payload.
#: Measured after the fix: ~0.9 MiB.  The pre-fix code allocates the whole
#: 32 MiB expansion (plus the input chunk) in one object.
_CAPPED_PEAK_LIMIT_BYTES = 8 * 1024 * 1024


def _gzip_stored_member(payload: bytes) -> bytes:
    """A single gzip member using stored blocks (length = 23 + len(payload))."""
    compressor = zlib.compressobj(0, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return compressor.compress(payload) + compressor.flush()


def _peak_traced_bytes(func) -> tuple[object, int]:
    """Run ``func`` and return ``(result, peak traced bytes)``."""
    tracemalloc.start()
    try:
        result = func()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return result, peak


class TestVerificationMemoryBound:
    """Finding 1: one ``decompress()`` call must never materialise a whole payload."""

    def test_repetitive_segment_verifies_with_bounded_memory(self, tmp_path):
        """A 32 MiB expansion is counted exactly, without a 32 MiB allocation.

        ``decompressobj().decompress(chunk)`` builds the ENTIRE expanded
        payload of ``chunk`` before ``len()`` can see it, so a legacy segment
        of repetitive JSON would blow the gateway's memory during the startup
        migration.  The fix caps the output per call and drains
        ``unconsumed_tail``, so the count stays exact and the peak stays flat.
        """
        payload = _REPETITIVE_PAYLOAD
        segment = tmp_path / "repetitive.jsonl.gz"
        segment.write_bytes(gzip.compress(payload, compresslevel=6))
        assert segment.stat().st_size < 1024 * 1024, "the artifact itself stays tiny"

        problem, peak = _peak_traced_bytes(
            lambda: _verify_gzip_stream(segment, expected_plain_bytes=len(payload))
        )

        assert problem is None, problem
        assert peak < _CAPPED_PEAK_LIMIT_BYTES, (
            f"verification peaked at {peak / 1024 / 1024:.1f} MiB for a "
            f"{len(payload) / 1024 / 1024:.0f} MiB payload — the decompress output "
            "is not capped"
        )

    def test_wrong_size_on_a_repetitive_segment_is_still_detected(self, tmp_path):
        """The cap must not blunt the byte-count cross-check."""
        payload = _REPETITIVE_PAYLOAD
        segment = tmp_path / "repetitive.jsonl.gz"
        segment.write_bytes(gzip.compress(payload))
        problem = _verify_gzip_stream(segment, expected_plain_bytes=len(payload) - 1)
        assert problem is not None and "decompressed payload is" in problem

    def test_readable_record_count_is_capped_too(self, writer, tmp_path):
        """The corrupt-segment counter runs the same capped decompress.

        It only ever runs on a segment that FAILED verification — i.e. on
        content of unknown expansion — so it must not materialise the payload
        either, and it must still count the records in the readable prefix.
        Measured: 3.2 MiB peak with the cap, 58.9 MiB without it (the uncapped
        call hands ``split()`` one 9.9 MB string and 900k line objects at
        once), which is why the bound below separates the two cleanly.
        """
        payload = b'{"seq":1}\n' * 900000  # ~9.9 MB of short records
        segment = tmp_path / "segment.jsonl.gz"
        segment.write_bytes(_truncated_gzip_bytes(payload))

        records, peak = _peak_traced_bytes(lambda: writer._count_readable_records(segment))

        assert records == 900000, records
        assert peak < 12 * 1024 * 1024, f"counter peaked at {peak / 1024 / 1024:.1f} MiB"


class TestSplitMemberHeader:
    """Finding 3: a member ending one byte before a read boundary is valid."""

    def test_member_header_split_across_a_read_boundary_is_accepted(self, tmp_path):
        """The boundary case that made a valid concatenated stream look corrupt.

        With a 32-byte read size and a first member of exactly 31 bytes, the
        first read ends on the next member's FIRST magic byte, so
        ``unused_data`` is a single ``b"\\x1f"``.  A two-byte prefix check
        without padding rejects a perfectly valid multi-member artifact, marks
        a legitimate legacy segment corrupt and withholds its sidecar.
        """
        member_one = _gzip_stored_member(b'{"a":1}\n')
        member_two = _gzip_stored_member(b'{"b":2}\n')
        assert len(member_one) == 31, f"fixture must end 1 byte before the boundary, got {len(member_one)}"

        segment = tmp_path / "split.jsonl.gz"
        segment.write_bytes(member_one + member_two)

        with patch("app.capture.wal_writer.GZIP_VERIFY_CHUNK_BYTES", 32):
            problem = _verify_gzip_stream(segment)
        assert problem is None, f"valid multi-member stream rejected: {problem}"

    def test_split_header_still_counts_both_members(self, tmp_path):
        """Padding the header must not lose or double-count payload bytes."""
        member_one = _gzip_stored_member(b'{"a":1}\n')
        segment = tmp_path / "split.jsonl.gz"
        segment.write_bytes(member_one + _gzip_stored_member(b'{"b":2}\n'))

        with patch("app.capture.wal_writer.GZIP_VERIFY_CHUNK_BYTES", 32):
            assert _verify_gzip_stream(segment, expected_plain_bytes=16) is None
            problem = _verify_gzip_stream(segment, expected_plain_bytes=8)
        assert problem is not None and "decompressed payload is" in problem

    def test_single_trailing_byte_is_still_rejected(self, tmp_path):
        """Padding may not turn a broken tail into a pass."""
        segment = tmp_path / "tail.jsonl.gz"
        segment.write_bytes(_gzip_stored_member(b'{"a":1}\n') + b"\x1f")
        problem = _verify_gzip_stream(segment)
        assert problem is not None
        assert "unexpected bytes after the gzip trailer" in problem


class TestSweepPreservesFlaggedEvidence:
    """Finding 2: a data file with a ``.corrupt`` marker must not be rewritten."""

    @pytest.mark.asyncio
    async def test_marked_corrupt_data_file_is_not_touched(
        self, config, tmp_capture_root, caplog
    ):
        """Recompressing flagged bytes would rewrite the evidence and bless it.

        The damaged artifact sits under a completed ``.jsonl.gz`` name without
        gzip framing; without the marker check the sweep takes it for the
        "plain bytes under a .gz name" crash shape, wraps it in gzip and writes
        a checksum sidecar — turning forensic evidence into a certified
        segment.
        """
        damaged = tmp_capture_root / "guardian_capture_1690000000_9.jsonl.gz"
        damaged_bytes = b"\x00\x01\x02damaged-bytes-without-gzip-framing\xff"
        damaged.write_bytes(damaged_bytes)
        marker = damaged.with_suffix(CORRUPT_MARKER_SUFFIX)
        marker_text = json.dumps(
            {"segment": damaged.name, "failure": "invalid gzip stream: synthetic"}
        )
        marker.write_text(marker_text)

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        with caplog.at_level(logging.WARNING):
            await writer.start()
            await writer.stop()

        assert damaged.exists(), "the damaged artifact must be kept"
        assert damaged.read_bytes() == damaged_bytes, "the bytes must not be rewritten"
        assert not damaged.with_suffix(".sha256").exists(), (
            "flagged evidence must not be certified with a sidecar"
        )
        assert marker.exists() and marker.read_text() == marker_text
        warnings = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING]
        assert any("marked corrupt" in message for message in warnings), caplog.text

    @pytest.mark.asyncio
    async def test_unmarked_plain_bytes_under_gz_name_are_still_recovered(
        self, config, tmp_capture_root
    ):
        """The crash shape this branch exists for still works (no marker)."""
        damaged = tmp_capture_root / "guardian_capture_1690000000_8.jsonl.gz"
        damaged.write_bytes(b'{"seq": 0}\n{"seq": 1}\n')
        assert not damaged.with_suffix(CORRUPT_MARKER_SUFFIX).exists()

        sink = CaptureSink(max_pending_events=config.max_pending_events)
        writer = CaptureWALWriter(sink, config)
        await writer.start()
        await writer.stop()

        assert _verify_gzip_stream(damaged) is None, "the sweep must recover the plain bytes"
        assert damaged.with_suffix(".sha256").exists(), "recovered segments get their sidecar"
        assert not damaged.with_suffix(CORRUPT_MARKER_SUFFIX).exists()
        with gzip.open(str(damaged), "rt", encoding="utf-8") as handle:
            assert [json.loads(line)["seq"] for line in handle if line.strip()] == [0, 1]

    def test_single_huge_record_is_counted_without_buffering_it(self, writer, tmp_path):
        """A 32 MiB record must not be carried in memory just to count it.

        The counter used to keep the unfinished line's TEXT in ``tail`` and
        re-join it with every following piece, so this segment — 32 KiB on
        disk, one 32 MiB record, truncated trailer — peaked at 96.2 MiB
        (tracemalloc) and spent 2.4 s copying before the corrupt marker could
        even be written.  Carrying only a flag: 1.2 MiB and 0.02 s, same count.
        """
        payload = b'{"x": "' + b"a" * (32 * 1024 * 1024) + b'"}\n'  # ONE record
        segment = tmp_path / "one_huge_record.jsonl.gz"
        segment.write_bytes(_truncated_gzip_bytes(payload))
        assert segment.stat().st_size < 1024 * 1024, "the artifact itself stays small"

        records, peak = _peak_traced_bytes(lambda: writer._count_readable_records(segment))

        # The single record spans ~128 capped pieces: if the carry flag were
        # dropped, every piece would count as its own record.
        assert records == 1, records
        assert peak < 8 * 1024 * 1024, (
            f"counter peaked at {peak / 1024 / 1024:.1f} MiB for one "
            f"{len(payload) / 1024 / 1024:.0f} MiB record — the unfinished line is "
            "still being buffered"
        )

    def test_record_count_keeps_blank_line_semantics(self, writer, tmp_path):
        """Only non-blank complete lines count, as before the flag rewrite."""
        payload = b'{"a":1}\n   \n\n{"b":2}\n'  # a blank and a whitespace-only line
        segment = tmp_path / "blanks.jsonl.gz"
        segment.write_bytes(_truncated_gzip_bytes(payload))
        assert writer._count_readable_records(segment) == 2

    def test_truncated_mid_record_tail_is_not_counted(self, writer, tmp_path):
        """``{"seq":1}\n{"seq":`` holds ONE recoverable record, not two.

        The trailing tail is an unterminated record: the crash-tolerant reader
        drops it, so counting it made the ``.corrupt`` marker promise data that
        nothing can deliver (review finding, round 4).
        """
        segment = tmp_path / "tail.jsonl.gz"
        segment.write_bytes(_truncated_gzip_bytes(b'{"seq":1}\n{"seq":'))
        assert writer._count_readable_records(segment) == 1

    def test_complete_json_without_trailing_newline_is_not_counted(self, writer, tmp_path):
        """Deliberate: a newline-less final record is not recoverable either.

        The bytes parse, but no bundled tool hands them back — the reader
        yields newline-terminated records only — so the marker must not count
        them.  Counting would need a size policy too: capture records carry
        request/response bodies, so no prefix cap is a safe "record cannot be
        larger" assumption.
        """
        segment = tmp_path / "nonewline.jsonl.gz"
        segment.write_bytes(_truncated_gzip_bytes(b'{"seq":1}\n{"seq":2}'))
        assert json.loads(b'{"seq":2}') == {"seq": 2}, "the tail really does parse"
        assert writer._count_readable_records(segment) == 1

    def test_count_matches_the_recovery_reader(self, writer, tmp_path):
        """The count is defined by the reader that recovers the data.

        ``app.capture.gzip_reader.iter_records()`` (behind ``guardianctl
        export``, ``keanu_redact`` and ``capture_query``) drops unterminated
        tails in both its plain and gzip paths.  Binding the counter to that
        reader — rather than to a constant — means the marker can never
        overstate recoverability again, whatever the damage shape.
        """
        from app.capture.gzip_reader import iter_records

        one = b'{"seq":1}\n'
        shapes = {
            "truncated mid-record": _truncated_gzip_bytes(one + b'{"seq":'),
            "complete json without newline": _truncated_gzip_bytes(one + b'{"seq":2}'),
            "multi-member, final member truncated": (
                gzip.compress(b'{"seq":1}\n{"seq":2}\n')
                + _truncated_gzip_bytes(b'{"seq":3}\n{"seq":')
            ),
            # The legacy writer appended a member per restart; a clean boundary
            # can split a record and the reader concatenates it.
            "record split across a clean member boundary": (
                gzip.compress(b'{"a":1}\n{"b":2}')
                + gzip.compress(b'\n{"c":3}\n')
            ),
            "blank and whitespace-only lines": _truncated_gzip_bytes(b'{"a":1}\n   \n\n{"b":2}\n'),
            "huge unterminated tail": _truncated_gzip_bytes(
                one + b'{"big":"' + b"a" * (4 * 1024 * 1024)
            ),
            "healthy single member": gzip.compress(one * 3),
            "healthy two members": gzip.compress(one * 2) + gzip.compress(one),
            "cut inside the deflate data": gzip.compress(
                one * 3 + b'{"x":"' + b"b" * 100000
            )[:40],
        }
        for label, blob in shapes.items():
            segment = tmp_path / f"{label.replace(' ', '_')}.jsonl.gz"
            segment.write_bytes(blob)
            expected = len([rec for rec in iter_records(segment) if rec.strip()])
            assert writer._count_readable_records(segment) == expected, label

        # Where the readable prefix ENDS at a corrupt member the counter stops,
        # while the reader resynchronises at the next header.  The marker may
        # therefore report fewer recoverable records than the reader can still
        # extract — never more, which is the direction that misleads.
        corrupt_then_readable = (
            _truncated_gzip_bytes(one)  # member 1: no trailer
            + gzip.compress(one * 2)    # member 2: intact
        )
        segment = tmp_path / "corrupt_then_readable.jsonl.gz"
        segment.write_bytes(corrupt_then_readable)
        counted = writer._count_readable_records(segment)
        recovered = len([rec for rec in iter_records(segment) if rec.strip()])
        assert counted <= recovered, (counted, recovered)

    def test_huge_unterminated_tail_is_bounded_and_not_counted(self, writer, tmp_path):
        """Both properties at once: no memory blow-up AND no over-count.

        Round 3 bounded the memory by dropping the buffer; this pins that the
        bound did not come back together with a phantom record.
        """
        payload = b'{"a":1}\n{"big":"' + b"a" * (32 * 1024 * 1024)  # no closing, no newline
        segment = tmp_path / "huge_tail.jsonl.gz"
        segment.write_bytes(_truncated_gzip_bytes(payload))

        records, peak = _peak_traced_bytes(lambda: writer._count_readable_records(segment))

        assert records == 1, records
        assert peak < 8 * 1024 * 1024, (
            f"counter peaked at {peak / 1024 / 1024:.1f} MiB for a "
            f"{len(payload) / 1024 / 1024:.0f} MiB unterminated tail"
        )

    def test_record_count_spans_complete_members(self, writer, tmp_path):
        """A truncated FINAL member must not hide the earlier members' records.

        The legacy writer appended a gzip member per restart, so the historic
        crash shape is "N complete members + one truncated".  Reporting only
        the first member's records understates exactly the number the operator
        uses to judge what a corrupt segment is still worth.
        """
        segment = tmp_path / "multi.jsonl.gz"
        segment.write_bytes(
            gzip.compress(b'{"seq": 0}\n{"seq": 1}\n')
            + _truncated_gzip_bytes(b'{"seq": 2}\n{"seq": 3}\n')
        )
        assert writer._count_readable_records(segment) == 4
