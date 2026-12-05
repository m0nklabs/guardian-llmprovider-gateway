"""Contract tests for ``POST /api/capture/rotate`` (issue #168).

The endpoint used to answer ``{"rotated": true, "rotated_file": null}`` for
three different situations — nothing to rotate, no active file at all, and a
rotation that *failed* — because ``rotate()`` returned ``None`` for all of
them.  These tests pin the corrected contract on the real route:

- ``rotated: true`` only with a ``rotated_file`` that exists on disk;
- ``rotated: false`` plus a stable ``reason`` for every "nothing happened"
  outcome, on a 2xx;
- ``rotated: false``, ``reason: "rotation_failed"`` and an ``error`` with a
  non-2xx when the rotation was attempted and failed.

The writer-side states are covered in ``test_capture_wal_writer.py`` against
the real writer (including the injected-``OSError`` failure); here the subject
is how the endpoint reports each of them.
"""

import asyncio
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.capture.config import CaptureConfig
from app.capture.sink import CaptureEvent, CaptureSink
from app.capture.wal_writer import CaptureWALWriter, RotationResult, RotationStatus
from app.gateway import admin_api
from app.proxy import server


# ── Doubles ───────────────────────────────────────────────────────────


class _FakeController:
    def __init__(self, writer, *, active: bool = True):
        self.writer = writer
        self.config = _FakeCaptureConfig(active)


class _FakeCaptureConfig:
    def __init__(self, active: bool):
        self.is_active = active


class _ScriptedWriter:
    """A writer that returns (or raises) exactly what the test dictates."""

    def __init__(self, result=None, *, raises=None, root: Path | None = None):
        self._result = result
        self._raises = raises
        self._root = root if root is not None else Path("/tmp/capture")

    def rotate(self):
        if self._raises is not None:
            raise self._raises
        return self._result

    def get_write_path(self) -> Path:
        return self._root


@pytest.fixture
def client(monkeypatch):
    """The real app, with authentication stubbed out of the way.

    The route (``app/proxy/server.py``) and the handler (``admin_api``) are the
    production ones; only ``verify_api_key`` is overridden, because these tests
    assert the response contract, not the authorization model (that is
    ``test_privilege_scopes.py``).
    """
    server.app.dependency_overrides[server.verify_api_key] = lambda: "test-client"
    try:
        yield TestClient(server.app)
    finally:
        server.app.dependency_overrides.pop(server.verify_api_key, None)


def _post(client: TestClient):
    return client.post("/api/capture/rotate")


# ── The three states through the real route ───────────────────────────


def test_success_returns_a_real_path(client, monkeypatch, tmp_path):
    """``rotated: true`` implies ``rotated_file`` is there on disk."""
    segment = tmp_path / "guardian_capture_1_0.jsonl.gz"
    segment.write_bytes(b"segment")
    writer = _ScriptedWriter(
        RotationResult(RotationStatus.ROTATED, path=str(segment)), root=tmp_path
    )
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    response = _post(client)

    assert response.status_code == 200
    body = response.json()
    assert body["rotated"] is True
    assert body["rotated_file"] == str(segment)
    assert Path(body["rotated_file"]).exists(), "rotated: true must name a real file"
    assert body["active_file"] == str(tmp_path)
    assert "reason" not in body, "a rotation is not a reason-coded no-op"


def test_empty_active_file_is_a_reason_coded_no_op(client, monkeypatch):
    """Nothing to rotate: 2xx, ``rotated: false``, stable ``reason``."""
    writer = _ScriptedWriter(RotationResult(RotationStatus.EMPTY))
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    response = _post(client)

    assert response.status_code == 200
    body = response.json()
    assert body["rotated"] is False
    assert body["rotated_file"] is None
    assert body["reason"] == "nothing_to_rotate"


def test_no_active_file_is_a_distinct_reason_code(client, monkeypatch):
    """No active file at all is not the same state as an empty one."""
    writer = _ScriptedWriter(RotationResult(RotationStatus.NOT_OPEN))
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    response = _post(client)

    assert response.status_code == 200
    body = response.json()
    assert body["rotated"] is False
    assert body["rotated_file"] is None
    assert body["reason"] == "writer_not_open"


def test_failed_rotation_is_non_2xx_without_the_cause(client, monkeypatch, caplog):
    """A rotation that was attempted and failed must not read as success."""
    writer = _ScriptedWriter(
        RotationResult(RotationStatus.FAILED, error="simulated compression failure")
    )
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    with caplog.at_level(logging.ERROR):
        response = _post(client)

    assert response.status_code == 500
    body = response.json()
    assert body["rotated"] is False
    assert body["rotated_file"] is None
    assert body["reason"] == "rotation_failed"
    # The body stays flat: no opaque {"detail": ...} envelope.
    assert "detail" not in body
    assert "error" not in body, "the cause is logged, not returned"


def test_the_exception_text_never_reaches_the_response(client, monkeypatch, caplog):
    """CodeQL #191/#192: stack-trace text must not be exposed to the client.

    The cause has to survive *somewhere* or debugging gets worse: it goes to
    the server log, with the requester and the capture root, and nowhere else.
    """
    marker = "geheim-pad-marker"
    writer = _ScriptedWriter(raises=OSError(marker))
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    with caplog.at_level(logging.ERROR):
        response = _post(client)

    assert response.status_code == 500
    assert marker not in response.text, "the exception text is exposed to the client"
    body = response.json()
    assert body["reason"] == "rotation_failed"
    assert body["message"] == "Rotation failed; see the server log for the cause"
    assert marker in caplog.text, "the cause must be logged server-side"


def test_a_failed_result_keeps_the_cause_out_of_the_body_too(client, monkeypatch, caplog):
    """The normal failure path leaks as little as the defensive one."""
    marker = "geheim-pad-marker"
    writer = _ScriptedWriter(
        RotationResult(RotationStatus.FAILED, error=f"[Errno 5] {marker}")
    )
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    with caplog.at_level(logging.ERROR):
        response = _post(client)

    assert response.status_code == 500
    assert marker not in response.text
    assert "error" not in response.json()
    assert marker in caplog.text, "the writer's cause must still be recorded"


def test_a_failed_result_with_an_empty_message_still_answers_in_contract(
    client, monkeypatch, caplog
):
    """A message-less FAILED result is answered, not crashed."""
    writer = _ScriptedWriter(RotationResult(RotationStatus.FAILED))
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    with caplog.at_level(logging.ERROR):
        response = _post(client)

    assert response.status_code == 500
    body = response.json()
    assert body["reason"] == "rotation_failed"
    assert body["message"] == "Rotation failed; see the server log for the cause"
    assert "error" not in body
    assert caplog.text.strip(), "the failure must still be logged"


def test_a_message_less_oserror_still_answers_in_contract(client, monkeypatch, caplog):
    """``OSError()`` has an empty ``str()``; that must not break the answer."""
    writer = _ScriptedWriter(raises=OSError())
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    with caplog.at_level(logging.ERROR):
        response = _post(client)

    assert response.status_code == 500
    body = response.json()
    assert body["rotated"] is False
    assert body["reason"] == "rotation_failed"
    assert "error" not in body


def test_a_raising_rotate_is_reported_as_a_failed_rotation(client, monkeypatch):
    """Defensive branch: a bug in ``rotate()`` still answers in the contract."""
    writer = _ScriptedWriter(raises=OSError("disk on fire"))
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))

    response = _post(client)

    assert response.status_code == 500
    body = response.json()
    assert body["rotated"] is False
    assert body["reason"] == "rotation_failed"
    assert "disk on fire" not in response.text


def test_capture_inactive_keeps_its_reason_code(client, monkeypatch):
    writer = _ScriptedWriter(RotationResult(RotationStatus.EMPTY))
    monkeypatch.setattr(
        admin_api, "_get_capture_controller", lambda: _FakeController(writer, active=False)
    )

    response = _post(client)

    assert response.status_code == 200
    body = response.json()
    assert body["rotated"] is False
    assert body["reason"] == "capture_inactive"


def test_missing_writer_keeps_its_reason_code(client, monkeypatch):
    monkeypatch.setattr(
        admin_api, "_get_capture_controller", lambda: _FakeController(None)
    )

    response = _post(client)

    assert response.status_code == 200
    body = response.json()
    assert body["rotated"] is False
    assert body["reason"] == "writer_not_initialized"


# ── The real writer, end to end ───────────────────────────────────────


@pytest.fixture
def real_config(tmp_path):
    root = tmp_path / "capture"
    root.mkdir()
    return CaptureConfig(
        enabled=True,
        local_capture=True,
        cloud_capture=False,
        capture_root=str(root),
        max_file_bytes=1 << 20,
        max_file_age_seconds=3600,
        retention_days=-1,
        max_capture_bytes=-1,
    )


async def _wait_until(predicate, *, message: str, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"timed out waiting for: {message}")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_real_writer_success_names_a_file_that_exists(monkeypatch, real_config):
    """The real writer through the real handler: the path is on disk."""
    sink = CaptureSink(max_pending_events=real_config.max_pending_events)
    writer = CaptureWALWriter(sink, real_config)
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))
    await writer.start()
    try:
        sink.try_put(CaptureEvent(data={"seq": 0, "data": "x" * 50}))
        active = Path(real_config.capture_root) / "guardian_capture_current.jsonl"
        await _wait_until(
            lambda: active.exists() and '"seq":0' in active.read_text(errors="replace"),
            message="the seed record to be fsynced",
        )

        body = await admin_api.rotate_capture_file("test-client")
    finally:
        await writer.stop()

    assert body["rotated"] is True
    assert Path(body["rotated_file"]).exists(), "rotated: true must name a real file"
    assert body["rotated_file"].endswith(".jsonl.gz")


@pytest.mark.asyncio
async def test_real_writer_empty_active_file_is_not_a_rotation(
    monkeypatch, real_config
):
    """Second rotate after a fresh re-open: nothing to rotate, not a failure."""
    sink = CaptureSink(max_pending_events=real_config.max_pending_events)
    writer = CaptureWALWriter(sink, real_config)
    monkeypatch.setattr(admin_api, "_get_capture_controller", lambda: _FakeController(writer))
    await writer.start()
    try:
        sink.try_put(CaptureEvent(data={"seq": 0, "data": "x" * 50}))
        active = Path(real_config.capture_root) / "guardian_capture_current.jsonl"
        await _wait_until(
            lambda: active.exists() and '"seq":0' in active.read_text(errors="replace"),
            message="the seed record to be fsynced",
        )
        first = await admin_api.rotate_capture_file("test-client")
        second = await admin_api.rotate_capture_file("test-client")
    finally:
        await writer.stop()

    assert first["rotated"] is True
    assert second["rotated"] is False
    assert second["reason"] == "nothing_to_rotate"
    assert second["rotated_file"] is None


# ── The result type itself ────────────────────────────────────────────


def test_a_rotation_cannot_be_constructed_without_a_path():
    """The contract is unrepresentable rather than merely documented."""
    with pytest.raises(ValueError):
        RotationResult(RotationStatus.ROTATED)
    with pytest.raises(ValueError):
        RotationResult(RotationStatus.ROTATED, path="")


def test_a_failed_rotation_always_ends_up_with_a_message():
    """An empty message is normalised, never rejected (review round 2).

    ``OSError()`` and ``OSError("")`` are real and their ``str()`` is empty.
    The constructor must not raise on the failure path: ``rotate()`` promises
    not to raise there, and the writer task relies on that promise.
    """
    for empty in (None, "", "   "):
        result = RotationResult(RotationStatus.FAILED, error=empty)
        assert isinstance(result.error, str)
        assert result.error.strip(), "a FAILED result must carry usable text"
        assert result.rotated is False


def test_a_failed_rotation_must_not_report_a_path():
    with pytest.raises(ValueError):
        RotationResult(RotationStatus.FAILED, path="/some/segment.jsonl.gz")


def test_a_no_op_must_not_carry_a_path_or_an_error():
    for status in (RotationStatus.EMPTY, RotationStatus.NOT_OPEN):
        with pytest.raises(ValueError):
            RotationResult(status, path="/some/segment.jsonl.gz")
        with pytest.raises(ValueError):
            RotationResult(status, error="nope")
        assert RotationResult(status).rotated is False