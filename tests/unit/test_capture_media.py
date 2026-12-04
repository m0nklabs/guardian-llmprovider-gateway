"""Unit tests for raw-capture media extraction (images out-of-band, WAL refs)."""

import base64
import contextlib
import hashlib
import os
import signal
import stat
import string
import struct
import threading
from pathlib import Path

import pytest

from app.capture.config import CaptureConfig
from app.capture.media import (
    ensure_media_directory,
    extract_media_from_messages,
    is_media_reference,
    media_file_name,
)

# A tiny 1x1 PNG (valid enough for base64 round-trip + dimension sniffing).
PNG_1PX = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _png_bytes() -> bytes:
    return base64.b64decode(PNG_1PX)


def _png_payload(width: int, height: int) -> bytes:
    """A PNG-*shaped* payload with the given IHDR dimensions.

    Distinct bytes from :func:`_png_bytes` (which matters for #169), and real
    enough that the dimension sniffer records ``width``/``height`` for it.
    """
    ihdr = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"IDAT"


def _config(**overrides) -> CaptureConfig:
    """The capture config the writer takes its modes from (no literals there)."""
    return CaptureConfig(**overrides)


def _image_message() -> list[dict]:
    return [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG_1PX}"}},
        ],
    }]


def _message_with_image(raw: bytes, *, text_first: bool = False) -> list[dict]:
    """One user message carrying *raw* as a data-URL image.

    With ``text_first`` the image sits at block index 1 instead of 0, which is
    what pins the per-message index behaviour.
    """
    encoded = base64.b64encode(raw).decode("ascii")
    blocks: list[dict] = []
    if text_first:
        blocks.append({"type": "text", "text": "look at this"})
    blocks.append(
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}
    )
    return [{"role": "user", "content": blocks}]


def _media_name(request_id: str, idx: int, raw: bytes, mime: str = "image/png") -> str:
    """The file name the writer must use for *raw* under ``(request_id, idx)``."""
    return media_file_name(request_id, idx, hashlib.sha256(raw).hexdigest(), mime)


class HungOpen(AssertionError):
    """A test blocked longer than its guard allows (an ``OSError``-shaped signal
    would be indistinguishable from the failure path under test)."""


@contextlib.contextmanager
def no_hang(seconds: float = 5.0):
    """Fail this test if it blocks longer than *seconds* (#169, round 3).

    A blocking ``os.open`` on a FIFO never returns — no reader or writer ever
    arrives — so a regression there would hang the whole suite instead of
    producing a result.  ``SIGALRM`` interrupts the blocked syscall and turns the
    hang into a failure.  POSIX and main-thread only, which is where pytest runs
    tests.
    """
    if not hasattr(signal, "SIGALRM"):  # pragma: no cover - non-POSIX only
        yield
        return

    def handler(signum, frame):
        # Deliberately *not* a ``TimeoutError``: it subclasses ``OSError``, and
        # ``capture`` treats every ``OSError`` as a fail-open write failure, so a
        # guard that raises one would be swallowed by the code under test and the
        # test would go green while blocking.
        raise HungOpen(f"blocked for more than {seconds}s - a blocking open?")

    previous = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@contextlib.contextmanager
def umask(value: int):
    """Temporarily set the process umask; always restore it afterwards."""
    original = os.umask(value)
    try:
        yield
    finally:
        os.umask(original)


class TestOpenAIImageExtraction:
    def test_data_url_image_written_to_media_file(self, tmp_path):
        msg = [{
            "role": "user",
            "content": [
                {"type": "text", "text": "look at this"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG_1PX}"}},
            ],
        }]
        out = extract_media_from_messages(msg, tmp_path, "req-1", _config())
        blocks = out[0]["content"]
        assert len(blocks) == 2
        ref = blocks[1]
        assert ref["type"] == "image_media"
        media = ref["image_media"]
        assert media["mime_type"] == "image/png"
        assert media["size_bytes"] == len(_png_bytes())
        assert "sha256" in media and len(media["sha256"]) == 64
        # #169: the name is a content address, not a reusable ``req-1_1`` slot.
        assert media["path"] == f"media/{_media_name('req-1', 1, _png_bytes())}"
        # File exists with matching hash
        target = tmp_path / media["path"]
        assert target.exists()
        assert hashlib.sha256(target.read_bytes()).hexdigest() == media["sha256"]

    def test_remote_url_untouched(self, tmp_path):
        msg = [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
            ],
        }]
        out = extract_media_from_messages(msg, tmp_path, "req-2", _config())
        block = out[0]["content"][0]
        assert block["type"] == "image_url"
        assert block["image_url"]["url"] == "https://example.com/x.png"

    def test_malformed_data_url_is_error_reference(self, tmp_path):
        msg = [{
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,@@not-base64@@"}}],
        }]
        out = extract_media_from_messages(msg, tmp_path, "req-3", _config())
        ref = out[0]["content"][0]
        assert ref["type"] == "image_media"
        assert "error" in ref["image_media"]

    def test_text_only_messages_unchanged(self, tmp_path):
        msg = [{"role": "user", "content": "hello"}]
        out = extract_media_from_messages(msg, tmp_path, "req-4", _config())
        assert out == msg

    def test_non_list_input_passthrough(self, tmp_path):
        assert extract_media_from_messages(None, tmp_path, "req-5", _config()) is None
        assert extract_media_from_messages("string", tmp_path, "req-5", _config()) == "string"


class TestAnthropicImageExtraction:
    def test_base64_source_written_to_media_file(self, tmp_path):
        msg = [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_1PX}},
            ],
        }]
        out = extract_media_from_messages(msg, tmp_path, "req-a", _config())
        ref = out[0]["content"][0]
        assert ref["type"] == "image_media"
        media = ref["image_media"]
        assert media["mime_type"] == "image/png"
        assert media["path"].startswith("media/req-a_")
        assert (tmp_path / media["path"]).exists()

    def test_url_source_untouched(self, tmp_path):
        msg = [{
            "role": "user",
            "content": [{"type": "image", "source": {"type": "url", "url": "https://x/y.png"}}],
        }]
        out = extract_media_from_messages(msg, tmp_path, "req-b", _config())
        block = out[0]["content"][0]
        assert block["source"]["type"] == "url"


class TestMediaReferenceHelper:
    def test_is_media_reference(self):
        assert is_media_reference({"type": "image_media", "image_media": {"path": "media/x"}})
        assert not is_media_reference({"type": "text", "text": "hi"})
        assert not is_media_reference(None)
        assert not is_media_reference({"type": "image_media"})  # missing payload


class TestMediaNamingContract:
    """#169: a name is ``<request_id>_<idx>_<sha256><ext>`` — a content address."""

    def test_the_name_carries_the_request_the_index_and_the_digest(self):
        digest = hashlib.sha256(_png_bytes()).hexdigest()
        assert media_file_name("req-1", 2, digest, "image/png") == f"req-1_2_{digest}.png"
        assert media_file_name("req-1", 2, digest, "image/jpeg") == f"req-1_2_{digest}.jpg"
        assert media_file_name("req-1", 2, digest, "image/tiff") == f"req-1_2_{digest}.bin"

    def test_the_same_bytes_map_to_the_same_name(self):
        digest = hashlib.sha256(_png_bytes()).hexdigest()
        assert media_file_name("req-1", 0, digest, "image/png") == media_file_name(
            "req-1", 0, digest, "image/png"
        )

    def test_different_bytes_map_to_different_names(self):
        first = hashlib.sha256(_png_bytes()).hexdigest()
        second = hashlib.sha256(_png_payload(2, 2)).hexdigest()
        assert media_file_name("req-1", 0, first, "image/png") != media_file_name(
            "req-1", 0, second, "image/png"
        )

    def test_the_name_is_a_plain_file_directly_under_media(self):
        """The readers' structural contract: one component, narrow charset."""
        digest = hashlib.sha256(_png_bytes()).hexdigest()
        allowed = set(string.ascii_letters + string.digits + "._+-")
        for request_id in ("req-1", "9f0b0f6e-1f4b-4a4e-8f0a-2e2f0f4b6c11"):
            name = media_file_name(request_id, 12, digest, "image/png")
            assert "/" not in name and "\\" not in name
            assert not name.startswith(".")
            assert set(name) <= allowed
            assert len(name) <= 200


class TestUniqueMediaPathPerPayload:
    """#169: a repeat write must never destroy the earlier payload's bytes."""

    def test_two_different_payloads_under_one_request_id_and_idx_both_resolve(
        self, tmp_path
    ):
        first, second = _png_bytes(), _png_payload(2, 2)
        out_first = extract_media_from_messages(
            _message_with_image(first, text_first=True), tmp_path, "req-169", _config()
        )
        out_second = extract_media_from_messages(
            _message_with_image(second, text_first=True), tmp_path, "req-169", _config()
        )
        ref_first = out_first[0]["content"][1]["image_media"]
        ref_second = out_second[0]["content"][1]["image_media"]

        assert ref_first["path"] != ref_second["path"], (
            "one (request_id, idx) must not be one file for two payloads"
        )
        for reference, payload in ((ref_first, first), (ref_second, second)):
            stored = tmp_path / reference["path"]
            assert stored.read_bytes() == payload
            assert reference["sha256"] == hashlib.sha256(payload).hexdigest()
            assert reference["size_bytes"] == len(payload)
        assert sorted(path.name for path in (tmp_path / "media").iterdir()) == sorted(
            [Path(ref_first["path"]).name, Path(ref_second["path"]).name]
        )

    def test_two_images_at_the_same_block_index_in_one_request_both_resolve(
        self, tmp_path
    ):
        """``idx`` restarts per message, so this collided *within* one request."""
        first, second = _png_bytes(), _png_payload(2, 2)
        messages = _message_with_image(first) + _message_with_image(second)
        out = extract_media_from_messages(messages, tmp_path, "req-169-b", _config())
        refs = [message["content"][0]["image_media"] for message in out]

        assert refs[0]["path"] != refs[1]["path"]
        assert (tmp_path / refs[0]["path"]).read_bytes() == first
        assert (tmp_path / refs[1]["path"]).read_bytes() == second

    def test_identical_bytes_twice_reuse_one_file_without_rewriting_it(self, tmp_path):
        first = extract_media_from_messages(_image_message(), tmp_path, "req-same", _config())
        ref = first[0]["content"][0]["image_media"]
        target = tmp_path / ref["path"]
        before = (target.stat().st_ino, target.stat().st_mtime_ns)

        again = extract_media_from_messages(_image_message(), tmp_path, "req-same", _config())
        ref_again = again[0]["content"][0]["image_media"]

        assert ref_again["path"] == ref["path"]
        assert ref_again["sha256"] == ref["sha256"]
        assert target.read_bytes() == _png_bytes()
        assert (target.stat().st_ino, target.stat().st_mtime_ns) == before, (
            "a duplicate payload must reuse the stored file, not rewrite it"
        )
        assert [path.name for path in (tmp_path / "media").iterdir()] == [target.name]

    def test_a_foreign_file_at_the_target_is_refused_not_truncated(self, tmp_path):
        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-foreign", 0, raw)
        target.parent.mkdir()
        foreign = b"\x89PNG\r\n\x1a\nsomeone else's payload"
        target.write_bytes(foreign)

        out = extract_media_from_messages(
            _image_message(), tmp_path, "req-foreign", _config()
        )

        reference = out[0]["content"][0]["image_media"]
        assert reference == {"error": "write_conflict"}
        assert "sha256" not in reference and "path" not in reference
        assert target.read_bytes() == foreign, "the stored bytes must survive"
        assert [path.name for path in target.parent.iterdir()] == [target.name]

    def test_an_oversized_foreign_file_is_refused_from_its_size(self, tmp_path):
        """A file larger than the payload cannot be it: refused, not sampled.

        The writer decides this from ``lstat`` alone, so a foreign file of any
        size costs it no memory.
        """
        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-big", 0, raw)
        target.parent.mkdir()
        foreign = b"\x89PNG\r\n\x1a\n" + b"x" * (len(raw) * 4)
        target.write_bytes(foreign)

        out = extract_media_from_messages(
            _image_message(), tmp_path, "req-big", _config()
        )

        assert out[0]["content"][0]["image_media"] == {"error": "write_conflict"}
        assert target.read_bytes() == foreign
        assert [path.name for path in target.parent.iterdir()] == [target.name]

    def test_a_symlink_swapped_in_after_the_check_is_never_read(self, tmp_path, monkeypatch):
        """The existence read validates the *descriptor*, not a stale ``lstat``.

        The window: something able to write ``media/`` replaces the regular file
        at the target with a symlink between the check and the open.  Simulated
        deterministically by making ``os.lstat`` describe the file that used to
        be there (a regular file that *would* be accepted) while the path itself
        is a symlink to other bytes.  An ``lstat``-then-``open`` read follows the
        link; opening once with ``O_NOFOLLOW`` cannot.
        """
        import app.capture.media as media_module

        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-swap", 0, raw)
        target.parent.mkdir()
        decoy = tmp_path / "decoy.bin"  # what the stale lstat claims is at target
        decoy.write_bytes(raw)
        victim = tmp_path / "victim.bin"  # what the symlink actually points at
        victim.write_bytes(b"\x89PNG" + b"v" * (len(raw) * 4))
        target.symlink_to(victim)

        real_lstat = os.lstat

        def stale_lstat(path):
            if str(path) == str(target):
                return real_lstat(str(decoy))
            return real_lstat(path)

        monkeypatch.setattr(media_module.os, "lstat", stale_lstat)

        out = extract_media_from_messages(_image_message(), tmp_path, "req-swap", _config())

        reference = out[0]["content"][0]["image_media"]
        assert reference == {"error": "write_failed"}, (
            "a symlink at the target must be refused by the open, not resolved"
        )
        assert victim.read_bytes() == b"\x89PNG" + b"v" * (len(raw) * 4)
        # ``Path.is_symlink`` goes through the patched ``lstat``; ask the real one.
        assert stat.S_ISLNK(real_lstat(str(target)).st_mode)

    def test_a_large_payload_is_reused_after_a_chunked_comparison(self, tmp_path):
        """The dedupe compares in fixed-size chunks; equality still holds."""
        from app.capture.media import PAYLOAD_COMPARE_CHUNK

        raw = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * (PAYLOAD_COMPARE_CHUNK // 128)
        assert len(raw) > 2 * PAYLOAD_COMPARE_CHUNK, "must span three chunks"
        first = extract_media_from_messages(_message_with_image(raw), tmp_path, "req-big-ok", _config())
        ref = first[0]["content"][0]["image_media"]
        target = tmp_path / ref["path"]
        before = (target.stat().st_ino, target.stat().st_mtime_ns)

        again = extract_media_from_messages(_message_with_image(raw), tmp_path, "req-big-ok", _config())
        assert again[0]["content"][0]["image_media"]["path"] == ref["path"]
        assert (target.stat().st_ino, target.stat().st_mtime_ns) == before
        assert target.stat().st_size == len(raw)

    def test_a_file_that_grows_while_it_is_read_is_refused(self, tmp_path, monkeypatch):
        """Growth past the payload is refused at the byte it stops matching.

        The comparison streams in fixed chunks against the payload already in
        memory, so the read cannot be made to allocate without bound: it stops
        one chunk past the payload and records a conflict.
        """
        import app.capture.media as media_module

        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-grow", 0, raw)
        target.parent.mkdir()
        target.write_bytes(raw[: len(raw) // 2])  # a legitimate prefix at open
        real_read = media_module.os.read
        state = {"grown": False}

        def growing_read(fd, size):
            chunk = real_read(fd, size)
            if chunk and not state["grown"]:
                state["grown"] = True
                with open(str(target), "ab") as handle:  # grows mid-read
                    handle.write(b"Z" * (len(raw) * 2))
            return chunk

        monkeypatch.setattr(media_module.os, "read", growing_read)

        out = extract_media_from_messages(_image_message(), tmp_path, "req-grow", _config())

        assert out[0]["content"][0]["image_media"] == {"error": "write_conflict"}
        assert state["grown"] is True, "the read really saw the grown file"
        assert target.read_bytes().endswith(b"Z" * (len(raw) * 2)), (
            "the file is left exactly as it was found, never truncated"
        )

    def test_an_interrupted_write_of_the_same_payload_is_repaired(self, tmp_path):
        """A crash between truncate and the last byte must not wedge the name."""
        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-crash", 0, raw)
        target.parent.mkdir()
        target.write_bytes(raw[: len(raw) // 2])  # what a killed write leaves

        out = extract_media_from_messages(_image_message(), tmp_path, "req-crash", _config())

        reference = out[0]["content"][0]["image_media"]
        assert reference["path"] == f"media/{target.name}"
        assert target.read_bytes() == raw
        assert hashlib.sha256(target.read_bytes()).hexdigest() == reference["sha256"]

    def test_a_preexisting_file_under_an_old_name_is_untouched(self, tmp_path):
        """The pre-#169 name is a different file: a write must not reuse it."""
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        legacy = media_dir / "req-legacy_0.png"
        legacy.write_bytes(b"an older payload, from before #169")

        out = extract_media_from_messages(_image_message(), tmp_path, "req-legacy", _config())

        reference = out[0]["content"][0]["image_media"]
        assert reference["path"] != "media/req-legacy_0.png"
        assert legacy.read_bytes() == b"an older payload, from before #169"
        assert (tmp_path / reference["path"]).read_bytes() == _png_bytes()


class TestNonRegularTargets:
    """A single open site, and it refuses a non-regular target by *returning*.

    The shared primitive adds ``O_NONBLOCK`` for a structural reason: a FIFO at
    the path blocks inside the ``open`` itself, so without it the ``fstat``
    validation never gets its turn and capture hangs instead of failing open.
    Every test here is bounded by :func:`no_hang`, so a regression fails rather
    than wedging the suite.
    """

    def test_the_open_helper_refuses_a_fifo_for_every_flag_set(self, tmp_path):
        """``O_RDONLY`` waits for a writer, ``O_WRONLY`` for a reader: both hang."""
        import app.capture.media as media_module

        fifo = tmp_path / "media" / "fifo"
        fifo.parent.mkdir()
        os.mkfifo(fifo)

        for flags in (os.O_RDONLY, os.O_WRONLY, os.O_RDWR):
            with no_hang(5):
                with pytest.raises(OSError):
                    media_module._open_regular_file(fifo, flags)
            assert stat.S_ISFIFO(os.lstat(fifo).st_mode), "the FIFO is left alone"

    def test_a_fifo_at_the_target_is_refused_and_left_alone(self, tmp_path):
        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-fifo", 0, raw)
        target.parent.mkdir()
        os.mkfifo(target)

        with no_hang(5):
            out = extract_media_from_messages(
                _image_message(), tmp_path, "req-fifo", _config()
            )

        assert out[0]["content"][0]["image_media"] == {"error": "write_failed"}
        assert stat.S_ISFIFO(os.lstat(target).st_mode)
        assert [path.name for path in target.parent.iterdir()] == [target.name]

    def test_a_fifo_planted_between_the_create_and_the_open_is_refused(
        self, tmp_path, monkeypatch
    ):
        """The window the review named: a byte-identical target turns into a FIFO.

        The exclusive create raises ``EEXIST`` (the file exists), and before the
        follow-up open the path is replaced by a FIFO — the old
        ``O_WRONLY``-after-a-check shape hung there forever.
        """
        import app.capture.media as media_module

        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-swap-fifo", 0, raw)
        target.parent.mkdir()
        target.write_bytes(raw)  # byte-identical: the reuse case, not a conflict
        real_open = media_module.os.open
        state = {"planted": False}

        def planting_open(path, flags, *args, **kwargs):
            try:
                return real_open(path, flags, *args, **kwargs)
            except FileExistsError:
                if not state["planted"] and str(path) == str(target):
                    state["planted"] = True
                    os.unlink(path)  # "another process replaces the target"
                    os.mkfifo(path)
                raise

        monkeypatch.setattr(media_module.os, "open", planting_open)

        with no_hang(5):
            out = extract_media_from_messages(
                _image_message(), tmp_path, "req-swap-fifo", _config()
            )

        assert state["planted"] is True, "the swap really happened mid-write"
        assert out[0]["content"][0]["image_media"] == {"error": "write_failed"}
        assert stat.S_ISFIFO(os.lstat(target).st_mode)

    def test_a_directory_at_the_target_is_refused(self, tmp_path):
        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-dir", 0, raw)
        target.mkdir(parents=True)

        out = extract_media_from_messages(_image_message(), tmp_path, "req-dir", _config())

        assert out[0]["content"][0]["image_media"] == {"error": "write_failed"}
        assert target.is_dir()

    def test_reuse_keeps_the_inode_and_repairs_the_mode(self, tmp_path):
        """The dedupe still works on the single descriptor, mode included."""
        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-reuse", 0, raw)
        target.parent.mkdir()
        with umask(0o077):
            target.write_bytes(raw)
        assert _mode(target) == 0o600
        inode = target.stat().st_ino

        out = extract_media_from_messages(_image_message(), tmp_path, "req-reuse", _config())

        reference = out[0]["content"][0]["image_media"]
        assert reference["path"] == f"media/{target.name}"
        assert reference["sha256"] == hashlib.sha256(raw).hexdigest()
        assert target.stat().st_ino == inode, "the stored file is reused, not replaced"
        assert _mode(target) == _config().file_mode
        assert target.read_bytes() == raw


class TestConcurrentWriters:
    """Slot audit for #171 round 4: the interleavings of one content-addressed name.

    Two payloads under one ``(request_id, idx)`` reach one file only when they are
    byte-identical (the name is the digest), so every interleaving here is between
    writers of *the same bytes*. That is what makes resuming at the verified
    offset safe instead of needing a lock, and it is what these tests measure.
    """

    def test_two_writers_of_identical_bytes_converge_on_one_valid_file(self, tmp_path):
        """Case 1: simultaneous writers of the same payload, same name."""
        raw = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 64
        digest = hashlib.sha256(raw).hexdigest()
        config = _config()
        references: list[dict] = []
        failures: list[BaseException] = []
        ready = threading.Barrier(2)

        def writer():
            try:
                ready.wait(timeout=10)
                out = extract_media_from_messages(
                    _message_with_image(raw), tmp_path, "req-race", config
                )
                references.append(out[0]["content"][0]["image_media"])
            except BaseException as exc:  # noqa: BLE001 - reported below
                failures.append(exc)

        threads = [threading.Thread(target=writer) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert not any(thread.is_alive() for thread in threads), "a writer hung"
        assert failures == []
        assert len(references) == 2
        assert references[0]["path"] == references[1]["path"]
        assert references[0]["sha256"] == references[1]["sha256"] == digest
        target = tmp_path / references[0]["path"]
        assert target.read_bytes() == raw, "the interleaving left a complete payload"
        assert [path.name for path in (tmp_path / "media").iterdir()] == [target.name]

    def test_a_writer_completing_mid_race_is_never_truncated(self, tmp_path, monkeypatch):
        """Case 2: A finishes the file while B is deciding, then B's write fails.

        This is the harm the review described: with a truncate in B's path, A's
        already-published bytes are discarded and the reference A returned stops
        resolving.  B must resume (or fail) without ever shortening the file.
        """
        import app.capture.media as media_module

        raw = b"\x89PNG\r\n\x1a\n" + b"tail-bytes" * 16
        target = tmp_path / "media" / _media_name("req-mid", 0, raw)
        target.parent.mkdir()
        half = len(raw) // 2
        target.write_bytes(raw[:half])  # A is midway through its own write
        real_pwrite = media_module.os.pwrite
        state = {"completed": False}

        def completing_pwrite(fd, data, offset):
            if not state["completed"]:
                state["completed"] = True
                # A finishes the payload exactly where B was about to write.
                with open(str(target), "r+b") as handle:
                    handle.seek(half)
                    handle.write(raw[half:])
                raise OSError("simulated write failure for B")
            return real_pwrite(fd, data, offset)

        monkeypatch.setattr(media_module.os, "pwrite", completing_pwrite)

        with no_hang(5):
            out = extract_media_from_messages(
                _message_with_image(raw), tmp_path, "req-mid", _config()
            )

        assert state["completed"] is True, "the other writer really finished mid-race"
        assert target.read_bytes() == raw, "B must not discard bytes A published"
        assert out[0]["content"][0]["image_media"] == {"error": "write_failed"}

    def test_a_crashed_writer_is_completed_not_merely_accepted(self, tmp_path):
        """Case 3: A dies halfway; B must make the reference resolve again."""
        raw = b"\x89PNG\r\n\x1a\n" + b"crashed" * 32
        target = tmp_path / "media" / _media_name("req-crash2", 0, raw)
        target.parent.mkdir()
        target.write_bytes(raw[: len(raw) // 3])  # what a killed write leaves
        with umask(0o077):
            os.chmod(target, 0o600)  # and a mode that drifted

        out = extract_media_from_messages(
            _message_with_image(raw), tmp_path, "req-crash2", _config()
        )

        reference = out[0]["content"][0]["image_media"]
        assert reference["path"] == f"media/{target.name}"
        assert reference["sha256"] == hashlib.sha256(raw).hexdigest()
        assert target.read_bytes() == raw, "the tail was written, not accepted as is"
        assert _mode(target) == _config().file_mode

    def test_a_same_length_file_with_other_bytes_is_a_conflict(self, tmp_path):
        """Case 4: different bytes cannot share the name, and a tampered file is caught."""
        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-same-len", 0, raw)
        target.parent.mkdir()
        tampered = bytes([raw[0] ^ 0xFF]) + raw[1:]  # same length, one byte off
        target.write_bytes(tampered)

        out = extract_media_from_messages(
            _image_message(), tmp_path, "req-same-len", _config()
        )

        assert out[0]["content"][0]["image_media"] == {"error": "write_conflict"}
        assert target.read_bytes() == tampered

    def test_reusing_a_complete_file_writes_nothing(self, tmp_path, monkeypatch):
        """Case 5: the mode is repaired on the descriptor, the payload is not touched."""
        import app.capture.media as media_module

        raw = _png_bytes()
        target = tmp_path / "media" / _media_name("req-nowrite", 0, raw)
        target.parent.mkdir()
        target.write_bytes(raw)
        os.chmod(target, 0o600)
        digest = hashlib.sha256(raw).hexdigest()

        def forbidden_pwrite(fd, data, offset):
            raise AssertionError("reuse must not write a payload byte")

        monkeypatch.setattr(media_module.os, "pwrite", forbidden_pwrite)

        out = extract_media_from_messages(
            _image_message(), tmp_path, "req-nowrite", _config()
        )

        reference = out[0]["content"][0]["image_media"]
        assert reference["sha256"] == digest
        assert target.read_bytes() == raw
        assert _mode(target) == _config().file_mode


class TestMediaPermissions:
    """Issue #49: media modes come from config, never from the process umask."""

    def test_defaults_are_the_wal_pair_and_never_world_accessible(self):
        cfg = CaptureConfig()
        assert cfg.file_mode == 0o640  # group read is deliberate (WAL pair)
        assert cfg.directory_mode == 0o750
        assert not cfg.file_mode & 0o007
        assert not cfg.directory_mode & 0o007

    def test_writer_requires_the_config(self):
        """No config-supplied modes must not silently mean "use the umask"."""
        with pytest.raises(TypeError):
            extract_media_from_messages(_image_message(), Path("."), "req-x")

    @pytest.mark.parametrize("umask_value", [0o000, 0o022, 0o002, 0o077])
    def test_file_and_directory_modes_are_umask_independent(
        self, tmp_path, umask_value
    ):
        cfg = _config()
        with umask(umask_value):
            out = extract_media_from_messages(
                _image_message(), tmp_path, "req-mode", cfg
            )

        ref = out[0]["content"][0]["image_media"]
        target = tmp_path / ref["path"]
        # Exactly the configured modes, not merely "no world bits".
        assert _mode(tmp_path / "media") == cfg.directory_mode
        assert _mode(target) == cfg.file_mode
        assert not _mode(target) & 0o007
        assert target.read_bytes() == _png_bytes()

    def test_configured_non_default_modes_are_applied(self, tmp_path):
        cfg = _config(file_mode=0o600, directory_mode=0o700)
        with umask(0o000):
            out = extract_media_from_messages(
                _image_message(), tmp_path, "req-custom", cfg
            )

        ref = out[0]["content"][0]["image_media"]
        assert _mode(tmp_path / "media") == 0o700
        assert _mode(tmp_path / ref["path"]) == 0o600

    def test_anthropic_source_files_get_the_configured_mode(self, tmp_path):
        cfg = _config()
        with umask(0o000):
            out = extract_media_from_messages(
                [{
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_1PX}},
                    ],
                }],
                tmp_path,
                "req-ant-mode",
                cfg,
            )
        ref = out[0]["content"][0]["image_media"]
        assert _mode(tmp_path / ref["path"]) == cfg.file_mode

    def test_existing_looser_file_is_tightened(self, tmp_path):
        """A target this payload owns is tightened instead of left alone.

        Chosen behaviour: the configured mode is authoritative for Guardian's
        own capture artefacts, so a path that is written again (retry, replay,
        the same image twice) repairs a file that predates the explicit-mode fix
        instead of preserving world-readable permissions — exactly the state
        issue #49 reports for the 305 historical files.  The bytes are already
        this payload's, so #169 leaves them alone and only the mode changes.
        """
        media_dir = tmp_path / "media"
        # Drift created the way it actually happened: default creation modes
        # under a permissive umask (a 0022 shell), no explicit chmod.
        with umask(0o022):
            media_dir.mkdir()
        existing = media_dir / _media_name("req-tighten", 0, _png_bytes())
        with umask(0o022):
            existing.write_bytes(_png_bytes())
        assert _mode(media_dir) == 0o755
        assert _mode(existing) == 0o644

        cfg = _config()
        with umask(0o000):
            out = extract_media_from_messages(
                _image_message(), tmp_path, "req-tighten", cfg
            )

        ref = out[0]["content"][0]["image_media"]
        assert ref["path"] == f"media/{existing.name}"
        assert _mode(existing) == cfg.file_mode
        assert _mode(media_dir) == cfg.directory_mode
        assert existing.read_bytes() == _png_bytes()

    def test_existing_tighter_file_is_relaxed_to_the_configured_mode(self, tmp_path):
        """0600 file, configured 0640 -> 0640 (config wins, matching the WAL).

        The WAL writer behaves the same way (``os.open(..., file_mode)`` then
        ``chmod``), so a stricter ambient umask cannot make the two writers
        disagree about the same capture tree.
        """
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        existing = media_dir / _media_name("req-relax", 0, _png_bytes())
        with umask(0o077):
            existing.write_bytes(_png_bytes())
        assert _mode(existing) == 0o600

        cfg = _config()
        out = extract_media_from_messages(_image_message(), tmp_path, "req-relax", cfg)
        ref = out[0]["content"][0]["image_media"]
        assert ref["path"] == f"media/{existing.name}"
        assert _mode(existing) == cfg.file_mode

    def test_symlinked_target_is_refused_and_never_followed(self, tmp_path):
        """O_NOFOLLOW: a writable media dir cannot redirect the write."""
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"must not change")
        (media_dir / _media_name("req-sym", 0, _png_bytes())).symlink_to(outside)

        out = extract_media_from_messages(
            _image_message(), tmp_path, "req-sym", _config()
        )
        ref = out[0]["content"][0]["image_media"]
        assert ref["error"] == "write_failed"  # fail-open, no payload written
        assert outside.read_bytes() == b"must not change"

    def test_startup_hardening_fixes_directory_but_never_touches_files(self, tmp_path):
        """Directory drift is repaired at writer start; files are not.

        Historical files are operator data: correcting them is the documented
        one-shot (`find ... -perm -004 -exec chmod`), never a service startup
        side effect.
        """
        media_dir = tmp_path / "media"
        with umask(0o022):
            media_dir.mkdir()
        legacy = media_dir / "legacy_0.png"
        with umask(0o022):
            legacy.write_bytes(b"historical drift")
        assert _mode(media_dir) == 0o755
        assert _mode(legacy) == 0o644

        cfg = _config()
        with umask(0o000):
            assert ensure_media_directory(tmp_path, cfg) is True

        assert _mode(media_dir) == cfg.directory_mode
        assert _mode(legacy) == 0o644  # untouched

    def test_startup_hardening_is_a_noop_without_a_media_dir(self, tmp_path):
        assert ensure_media_directory(tmp_path, _config()) is False
        assert not (tmp_path / "media").exists()
