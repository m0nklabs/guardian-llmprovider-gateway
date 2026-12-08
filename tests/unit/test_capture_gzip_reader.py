"""Unit tests for the crash-tolerant WAL reader (gzip and plain).

The ACTIVE capture file is plain JSONL (readable mid-write, feedback C3);
completed/rotated files — and legacy active files from the previous
stream-gzip writer — are gzip with Z_SYNC_FLUSH per record, so a crash can
leave a member without a trailer and a restart can append a NEW gzip
member.  These tests pin the reader's recovery behavior across those
layouts, and that both formats read through the same API.
"""

import asyncio
import time
import zlib

import pytest

from app.capture.gzip_reader import iter_events, iter_records, read_all_text


def _write_member(fh, text: str, finish: bool) -> None:
    """Write one gzip member; ``finish=False`` simulates a crash (no trailer)."""
    comp = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    fh.write(comp.compress(text.encode("utf-8")))
    fh.write(comp.flush(zlib.Z_SYNC_FLUSH))
    if finish:
        fh.write(comp.flush(zlib.Z_FINISH))


@pytest.fixture
def make_file(tmp_path):
    """Return a helper that writes a multi-member gzip file and returns its path."""
    def _make(members):
        path = tmp_path / "wal.jsonl.gz"
        with open(path, "wb") as fh:
            for text, finish in members:
                _write_member(fh, text, finish)
        return path
    return _make


class TestGzipReaderSingleMember:
    def test_clean_single_member(self, make_file):
        path = make_file([('{"seq": 0}\n{"seq": 1}\n', True)])
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 1]

    def test_truncated_member_without_restart(self, make_file):
        path = make_file([('{"seq": 0}\n{"seq": 1}\n', False)])
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 1]

    def test_empty_file(self, tmp_path):
        path = tmp_path / "empty.jsonl.gz"
        path.write_bytes(b"")
        assert list(iter_records(path)) == []
        assert read_all_text(path) == ""


class TestGzipReaderMultiMember:
    def test_two_complete_members(self, make_file):
        path = make_file([
            ('{"seq": 0}\n', True),
            ('{"seq": 1}\n', True),
        ])
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 1]

    def test_crash_then_restart_recovers_both_members(self, make_file):
        """Complete member + crashed (truncated) member + new complete member."""
        path = make_file([
            ('{"seq": 0}\n', True),
            ('{"seq": 99}\n', False),   # crash after restart
            ('{"seq": 100}\n', True),
        ])
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 99, 100]

    def test_multiple_crashes_in_a_row(self, make_file):
        path = make_file([
            ('{"seq": 0}\n', False),
            ('{"seq": 1}\n', False),
            ('{"seq": 2}\n', True),
        ])
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 1, 2]

    def test_partial_tail_after_crash_is_dropped(self, make_file):
        """A record truncated mid-write (no trailing newline) is not emitted."""
        path = make_file([
            ('{"seq": 0}\n', True),
            ('{"seq": 99}\n{"incomplete', False),  # partial tail
            ('{"seq": 100}\n', True),
        ])
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 99, 100]

    def test_garbage_between_members_is_skipped(self, make_file):
        path = make_file([
            ('{"seq": 0}\n', True),
        ])
        with open(path, "ab") as fh:
            fh.write(b"GARBAGE-NOT-GZIP")
            _write_member(fh, '{"seq": 1}\n', True)
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 1]

    def test_bad_json_records_skipped_by_iter_events(self, make_file):
        path = make_file([
            ('NOT JSON\n{"seq": 0}\n', True),
        ])
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0]

    def test_read_all_text_joins_records(self, make_file):
        path = make_file([
            ('{"seq": 0}\n', True),
            ('{"seq": 1}\n', False),
        ])
        assert read_all_text(path) == '{"seq": 0}\n{"seq": 1}'


class TestPlainReader:
    """The plain active file (new format) reads through the same API."""

    def test_plain_file_records(self, tmp_path):
        path = tmp_path / "active.jsonl"
        path.write_text('{"seq": 0}\n{"seq": 1}\n', encoding="utf-8")
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 1]

    def test_plain_file_iter_records_bytes(self, tmp_path):
        path = tmp_path / "active.jsonl"
        path.write_bytes(b'{"a": 1}\n{"b": 2}\n')
        assert list(iter_records(path)) == [b'{"a": 1}', b'{"b": 2}']

    def test_plain_file_read_all_text(self, tmp_path):
        path = tmp_path / "active.jsonl"
        path.write_bytes(b'{"seq": 0}\n{"seq": 1}\n')
        assert read_all_text(path) == '{"seq": 0}\n{"seq": 1}'

    def test_plain_file_partial_tail_dropped(self, tmp_path):
        """A record without its trailing newline (writer mid-write / crash)
        is not emitted — same contract as the gzip crash tail."""
        path = tmp_path / "active.jsonl"
        path.write_bytes(b'{"seq": 0}\n{"seq": 1}\n{"incomplete')
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0, 1]

    def test_plain_file_empty(self, tmp_path):
        path = tmp_path / "empty.jsonl"
        path.write_bytes(b"")
        assert list(iter_records(path)) == []
        assert read_all_text(path) == ""

    def test_plain_file_bad_json_skipped_by_iter_events(self, tmp_path):
        path = tmp_path / "active.jsonl"
        path.write_bytes(b'NOT JSON\n{"seq": 0}\n')
        recs = list(iter_events(path))
        assert [r["seq"] for r in recs] == [0]

    def test_plain_file_large_multichunk(self, tmp_path):
        """Records spanning read chunks (bigger than the 64 KiB chunk) parse."""
        path = tmp_path / "active.jsonl"
        big = {"seq": 0, "blob": "x" * 200_000}
        path.write_bytes((__import__("json").dumps(big) + "\n").encode())
        recs = list(iter_events(path))
        assert len(recs) == 1 and recs[0]["seq"] == 0

    def test_legacy_gzip_and_plain_same_api(self, make_file, tmp_path):
        """A gzip completed file and a plain active file yield identical
        results through the identical calls."""
        gz_path = make_file([('{"seq": 0}\n{"seq": 1}\n', True)])
        plain_path = tmp_path / "active.jsonl"
        plain_path.write_bytes(b'{"seq": 0}\n{"seq": 1}\n')
        assert list(iter_records(gz_path)) == list(iter_records(plain_path))
        assert list(iter_events(gz_path)) == list(iter_events(plain_path))
        assert read_all_text(gz_path) == read_all_text(plain_path)


async def _wait_for_captured_records(
    writer,
    sink,
    active,
    expected_seqs,
    *,
    timeout: float = 10.0,
    interval: float = 0.01,
) -> None:
    """Wait until the WAL writer has durably captured ``expected_seqs``.

    The writer drains the sink on its own task — one ``asyncio.to_thread`` hop
    plus an ``fsync`` per record — so sleeping a fixed time bets on scheduler
    and disk latency.  Under load the buffer can still be empty when
    ``rotate()`` runs, which then reports "nothing to rotate" (``None``).

    The predicate mirrors what ``rotate()`` and the assertions need:

    * the active file, read through the same crash-tolerant reader the test
      asserts on, holds exactly ``expected_seqs`` (the records are on disk);
    * ``sink.queue_depth == 0`` (nothing is left pending in the queue);
    * the writer's own ``bytes_written`` counter covers the active file's
      size.  ``rotate()`` refuses to rotate while the internal size counter is
      zero, and that counter is bumped only *after* ``fsync()`` — i.e. after
      the bytes are already readable — so counting on content alone can rotate
      in the window between "record flushed" and "size counted".  The counter
      is read from the public ``snapshot()``, not from writer internals.

    Fails with ``AssertionError`` after ``timeout`` seconds, so a writer that
    stops draining fails the test instead of hanging the suite.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            seqs = [record.get("seq") for record in iter_events(active)]
            active_bytes = active.stat().st_size
        except OSError:
            # Active file not opened (or already rotated away) yet.
            seqs, active_bytes = None, 0
        written = writer.snapshot()["writer_metrics"]["bytes_written"]
        queue_depth = sink.queue_depth
        if (
            seqs == expected_seqs
            and active_bytes > 0
            and written >= active_bytes
            and queue_depth == 0
        ):
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"timed out after {timeout:g}s waiting for the capture writer to "
                f"persist {expected_seqs!r}: records={seqs!r}, "
                f"active_bytes={active_bytes}, bytes_written={written}, "
                f"queue_depth={queue_depth}"
            )
        await asyncio.sleep(interval)


class TestGzipReaderRoundTripWithWriter:
    """End-to-end: CaptureWALWriter output (plain active, gzip rotated) is readable."""

    @pytest.mark.asyncio
    async def test_writer_clean_stop_then_read(self, tmp_path, monkeypatch):
        from app.capture.config import CaptureConfig
        from app.capture.sink import CaptureEvent, CaptureSink
        from app.capture.wal_writer import ACTIVE_FILENAME, CaptureWALWriter

        cfg = CaptureConfig(
            enabled=True, local_capture=True, cloud_capture=False,
            instance_id="rt", policy_version="1.0.0",
            capture_root=str(tmp_path), max_file_bytes=1 << 20,
            max_file_age_seconds=3600, retention_days=-1,
            max_pending_events=100, file_mode=0o640, directory_mode=0o750,
        )
        sink = CaptureSink(max_pending_events=100)
        writer = CaptureWALWriter(sink, cfg)
        await writer.start()
        for i in range(10):
            sink.try_put(CaptureEvent(data={"seq": i, "event_type": "test"}))
        await writer.stop()

        active = tmp_path / ACTIVE_FILENAME
        recs = list(iter_events(active))
        assert [r["seq"] for r in recs] == list(range(10))

    @pytest.mark.asyncio
    async def test_writer_rotate_then_read_completed(self, tmp_path):
        from app.capture.config import CaptureConfig
        from app.capture.sink import CaptureEvent, CaptureSink
        from app.capture.wal_writer import ACTIVE_FILENAME, CaptureWALWriter, RotationStatus

        cfg = CaptureConfig(
            enabled=True, local_capture=True, cloud_capture=False,
            instance_id="rt", policy_version="1.0.0",
            capture_root=str(tmp_path), max_file_bytes=1 << 20,
            max_file_age_seconds=3600, retention_days=-1,
            max_pending_events=100, file_mode=0o640, directory_mode=0o750,
        )
        sink = CaptureSink(max_pending_events=100)
        writer = CaptureWALWriter(sink, cfg)
        await writer.start()
        expected_seqs = list(range(5))
        rotated = None
        try:
            for i in expected_seqs:
                sink.try_put(CaptureEvent(data={"seq": i, "event_type": "test"}))
            # Wait on the writer's real state instead of fixed sleeps (issue #122:
            # under load the buffer was still empty, so rotate() found nothing
            # to rotate and the read below saw no segment).
            await _wait_for_captured_records(
                writer, sink, tmp_path / ACTIVE_FILENAME, expected_seqs
            )
            rotated = writer.rotate()
        finally:
            # The wait raises on its deadline, which is the supported way this
            # test fails; the started writer must still be stopped.
            await writer.stop()
        # Issue #168: the outcome is explicit — EMPTY is a no-op, not a segment.
        assert rotated.status is RotationStatus.ROTATED, rotated
        assert rotated.path
        recs = list(iter_events(rotated.path))
        assert [r["seq"] for r in recs] == expected_seqs
