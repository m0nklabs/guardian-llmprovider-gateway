"""A live request row must never outlive the request that created it (guardian#200).

``/api/stats`` ``api_usage.active_requests`` and the queue's own ``active``
list are the two places the dashboard's "Live Throughput" reads. A request that
ended by cancellation, by queue timeout, by client disconnect or by an
unexpected exception used to leave both behind:

* the usage middleware only finished the row on ``Exception`` — a cancelled
  request raises ``CancelledError`` (a ``BaseException``, and through
  ``BaseHTTPMiddleware`` a ``BaseExceptionGroup`` wrapping it), so the row was
  never removed;
* the SSE generator that owns the row during a stream is not closed by
  ``StreamingResponse``. When the client stopped draining, the producer sat on
  its ``yield`` while the ASGI task was cancelled, so the generator's
  ``finally`` — the only place that released the queue slot and finished the
  row — never ran. One leaked slot is enough to stall the whole queue
  (``queue.max_concurrent: 1``).

These tests drive the real middleware, the real routing function, a real
``InferenceQueue`` and a real ``ApiUsageTracker``. Every assertion is on the
row count, not on a status code.
"""

import asyncio
import builtins
import json
from contextlib import ExitStack, suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.gateway import queue_helpers
from app.gateway import routing as gw_routing
from app.gateway import usage as gateway_usage
from app.proxy import server
from app.proxy import usage as usage_module
from app.proxy.queue import InferenceQueue, QueueRequestCancelled
from app.proxy.usage import ApiUsageTracker

MODEL = "test-local-model"
CLIENT = "tester"

_SSE_LINES = [
    'data: {"choices":[{"delta":{"content":"aa"}}]}',
    'data: {"choices":[{"delta":{"content":"bb"}}]}',
    'data: {"choices":[{"delta":{"content":"cc"}}]}',
    'data: {"choices":[{"delta":{"content":"dd"}}]}',
    'data: [DONE]',
]


# ── Real tracker wiring ────────────────────────────────────────────────


class _FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


@pytest.fixture()
def live_tracker(monkeypatch, tmp_path):
    """Point the live-usage helpers at a real tracker with a real clock."""
    tracker = ApiUsageTracker(state_file=tmp_path / "usage_state.json")
    monkeypatch.setattr(
        gateway_usage, "_state", SimpleNamespace(api_usage=tracker), raising=False
    )
    return tracker


@pytest.fixture()
def frozen_tracker(monkeypatch, tmp_path):
    """A real tracker whose clock the test drives by hand."""
    clock = _FakeClock()
    monkeypatch.setattr(usage_module, "time", clock)
    tracker = ApiUsageTracker(state_file=tmp_path / "usage_state.json")
    monkeypatch.setattr(
        gateway_usage, "_state", SimpleNamespace(api_usage=tracker), raising=False
    )
    return tracker, clock


def _rows(tracker) -> list[dict]:
    return tracker.snapshot()["active_requests"]


def _recent(tracker) -> list[dict]:
    return tracker.snapshot()["recent_requests"]


# ── Request / backend doubles ─────────────────────────────────────────


def _request(*, stream: bool, path: str = "/v1/chat/completions"):
    request = SimpleNamespace(
        headers={"Content-Type": "application/json"},
        state=SimpleNamespace(auth_context={"key_fingerprint": "test-key"}),
        url=SimpleNamespace(path=path),
        method="POST",
    )

    async def body() -> bytes:
        return json.dumps({"model": MODEL, "stream": stream}).encode("utf-8")

    request.body = body
    return request


class _UpstreamStream:
    """Minimal streaming upstream response (only what routing reads)."""

    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.headers = {"content-type": "text/event-stream"}
        self.content = b""
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class _BackendClient:
    """httpx.AsyncClient stand-in for the streaming path."""

    def __init__(self, *, response=None, on_send=None, transport=None, **kwargs) -> None:
        # ``transport``/``kwargs`` come from guarded_async_client's own call.
        self._response = response
        self._on_send = on_send
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def build_request(self, method, url, **kwargs):
        return SimpleNamespace(method=method, url=url, kwargs=kwargs)

    async def send(self, request, stream=False):
        if self._on_send is not None:
            self._on_send()
        return self._response

    async def aclose(self) -> None:
        self.closed = True


def _sse_generator(*lines: str):
    async def generator(response, watchdog, **kwargs):
        for line in lines:
            yield line
            await asyncio.sleep(0.01)

    return generator


# ── Real-route harness ────────────────────────────────────────────────


def _routing_patches(tracker, queue, backend):
    """Real routing + real queue + real live-usage helpers, faked transport."""

    async def begin_queued_request(request, client_id, model):
        request_id = queue.submit(client_id, model, owner_id=client_id)
        gateway_usage.update_live_request_usage(
            request, queue_request_id=request_id, phase="queued"
        )
        try:
            await queue.wait_for_turn(request_id)
        except QueueRequestCancelled as exc:
            # queue_helpers.begin_queued_request translates it the same way.
            raise gw_routing._GuardianRequestCancelled(request_id, exc.reason) from exc
        gateway_usage.update_live_request_usage(request, phase="running")
        return request_id, None

    return (
        patch.object(gw_routing, "_model_manager", server.model_manager),
        patch.object(server.model_manager, "get_current_model", AsyncMock(return_value=MODEL)),
        patch.object(server.model_manager, "models", {MODEL: {}}),
        patch.object(server.model_manager, "is_unloaded", False),
        patch.object(server.model_manager, "is_switch_allowed", Mock(return_value=True)),
        patch.object(server.model_manager, "resolve_model", Mock(side_effect=lambda name: name)),
        patch.object(
            server.model_manager, "current_runtime_uses_mmproj", Mock(return_value=False)
        ),
        patch.object(
            gw_routing, "_resolve_or_reject_inference_model", lambda model, current=None: MODEL
        ),
        patch.object(gw_routing, "_is_cloud_or_guardian_route", lambda model: False),
        patch.object(gw_routing, "_messages_contain_image_input", lambda messages: False),
        patch.object(gw_routing, "_desired_runtime_vision_enabled", lambda *a, **k: False),
        patch.object(gw_routing, "_preflight_multimodal_request", AsyncMock(return_value=None)),
        patch.object(gw_routing, "_get_model_timeout", lambda model: 5.0),
        patch.object(gw_routing, "_record_usage_from_payload", lambda *a, **k: None),
        patch.object(gw_routing, "_record_request_token_usage", lambda *a, **k: None),
        patch.object(
            gw_routing, "_close_on_request_cancel", lambda *a, **k: asyncio.sleep(3600)
        ),
        patch.object(gw_routing, "_dispatch_capture_stream_completed", lambda *a, **k: None),
        patch.object(gw_routing, "_dispatch_capture_request_cancelled", lambda *a, **k: None),
        # The live-usage plumbing stays REAL; only its tracker is a fixture.
        patch.object(gw_routing, "_begin_queued_request", begin_queued_request),
        patch.object(gw_routing, "_inference_queue", queue),
        patch.object(gw_routing, "_set_request_usage_metadata", gateway_usage.set_request_usage_metadata),
        patch.object(gw_routing, "_update_live_request_usage", gateway_usage.update_live_request_usage),
        patch.object(gw_routing, "_finish_live_request_usage", gateway_usage.finish_live_request_usage),
        patch.object(gw_routing, "_iter_sse_lines_with_watchdog", _sse_generator(*_SSE_LINES)),
        patch.object(queue_helpers, "_inference_queue", queue),
        patch("httpx.AsyncClient", backend),
        patch.object(gateway_usage, "_state", SimpleNamespace(api_usage=tracker)),
    )


async def _open_local_stream(patch_stack, request):
    """Run the real routing function behind the real usage middleware."""
    return await gateway_usage.track_api_usage(
        request,
        lambda _request: server.proxy_v1_post(
            "chat/completions", request, client_id=CLIENT
        ),
    )


def _scope(path: str = "/v1/chat/completions") -> dict:
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 40000),
        "server": ("guardian.test", 80),
        "root_path": "",
    }


async def _drive_stream(response, *, mode: str, timeout: float = 10.0) -> None:
    """Drive a streaming response through ASGI like uvicorn does.

    ``send`` blocks after the first body chunk, i.e. the client stops draining
    its socket. That is the state in which the producer parks on its ``yield``;
    a cancellation arriving there never reaches the generator's own frame.
    """
    first_body = asyncio.Event()
    release_send = asyncio.Event()
    disconnect = asyncio.Event()
    chunks = {"sent": 0}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            chunks["sent"] += 1
            first_body.set()
            await release_send.wait()  # a client that does not drain

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    task = asyncio.create_task(response(_scope(), receive, send))
    await asyncio.wait_for(first_body.wait(), timeout)
    await asyncio.sleep(0.05)  # let the producer park on its yield
    if mode == "cancel":
        task.cancel()  # uvicorn cancels the request task on a dropped socket
    elif mode == "disconnect":
        disconnect.set()  # StreamingResponse.listen_for_disconnect
    else:  # pragma: no cover - defensive
        raise AssertionError(f"unknown drive mode {mode!r}")
    # The client stays stalled until the response task has actually ended, so
    # the producer is parked on its ``yield`` — never inside its own frame.
    with suppress(asyncio.CancelledError, Exception):
        await asyncio.wait_for(task, timeout)
    release_send.set()
    await asyncio.sleep(0.05)


# ── Usage middleware: every exit shape ────────────────────────────────


async def test_completed_request_removes_the_live_row(live_tracker):
    """The unchanged normal path: one row while it runs, none afterwards."""
    request = _request(stream=False)

    async def call_next(_request):
        assert len(_rows(live_tracker)) == 1, "the row must exist while it runs"
        return Response(content=b"ok", status_code=200)

    response = await gateway_usage.track_api_usage(request, call_next)

    assert response.status_code == 200
    assert _rows(live_tracker) == []
    assert [row["status_code"] for row in _recent(live_tracker)] == [200]


async def test_cancelled_request_removes_the_live_row(live_tracker):
    """``CancelledError`` is a BaseException: ``except Exception`` missed it."""
    request = _request(stream=False)

    async def call_next(_request):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await gateway_usage.track_api_usage(request, call_next)

    assert _rows(live_tracker) == []
    assert [row["status_code"] for row in _recent(live_tracker)] == [499]


async def test_cancellation_group_from_the_middleware_removes_the_live_row(live_tracker):
    """A real stack unwinds as ``BaseExceptionGroup(CancelledError)``.

    ``BaseHTTPMiddleware`` runs the downstream app in an anyio task group and
    only catches ``Exception``, so a cancelled request surfaces to the dispatch
    function as a group, not as a bare ``CancelledError``.
    """
    request = _request(stream=False)

    async def call_next(_request):
        raise builtins.BaseExceptionGroup("cancelled", [asyncio.CancelledError()])

    with pytest.raises(builtins.BaseExceptionGroup):
        await gateway_usage.track_api_usage(request, call_next)

    assert _rows(live_tracker) == []
    assert [row["status_code"] for row in _recent(live_tracker)] == [499]


async def test_client_that_vanished_before_the_response_is_not_a_server_error(live_tracker):
    """A dropped connection at the middleware is a client close, not a 500."""
    request = _request(stream=False)

    async def call_next(_request):
        raise ConnectionResetError("client vanished")

    with pytest.raises(ConnectionResetError):
        await gateway_usage.track_api_usage(request, call_next)

    assert _rows(live_tracker) == []
    assert [row["status_code"] for row in _recent(live_tracker)] == [499]


async def test_unexpected_exception_removes_the_live_row(live_tracker):
    request = _request(stream=False)

    async def call_next(_request):
        raise RuntimeError("backend exploded")

    with pytest.raises(RuntimeError):
        await gateway_usage.track_api_usage(request, call_next)

    assert _rows(live_tracker) == []
    assert [row["status_code"] for row in _recent(live_tracker)] == [500]


async def test_timeout_removes_the_live_row(live_tracker):
    """A timeout the route reports as a response still folds the row."""
    request = _request(stream=False)

    async def call_next(_request):
        raise HTTPException(status_code=504, detail="upstream timed out")

    with pytest.raises(HTTPException):
        await gateway_usage.track_api_usage(request, call_next)

    assert _rows(live_tracker) == []


async def test_stream_handoff_keeps_the_row_until_the_body_ends(live_tracker):
    """A streaming row belongs to the body, not to the middleware call."""
    request = _request(stream=True)

    async def body():
        yield b"data: one\n\n"
        yield b"data: two\n\n"

    async def call_next(_request):
        gateway_usage.set_request_usage_metadata(request, model=MODEL, streamed=True)
        return StreamingResponse(body(), media_type="text/event-stream")

    rows_while_streaming: list[int] = []

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            rows_while_streaming.append(len(_rows(live_tracker)))

    async def receive():  # pragma: no cover - the client never disconnects
        await asyncio.Event().wait()

    response = await gateway_usage.track_api_usage(request, call_next)

    assert hasattr(response, "body_iterator")
    assert len(_rows(live_tracker)) == 1, "the stream still owns the row"

    await response(_scope(), receive, send)

    assert rows_while_streaming and set(rows_while_streaming) == {1}
    assert _rows(live_tracker) == []


async def _call_asgi_app(app, path: str) -> tuple[dict, bytes]:
    """Run an ASGI app to completion and return its start message and body."""
    sent: list[dict] = []
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await asyncio.Event().wait()  # pragma: no cover - nothing more arrives
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await asyncio.wait_for(app(_scope(path), receive, send), 10)
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"")
        for message in sent
        if message["type"] == "http.response.body"
    )
    return start, body


async def test_streaming_request_is_visible_for_its_whole_body(live_tracker):
    """The dashboard must see a streaming request while it streams.

    Red on 5394948: ``BaseHTTPMiddleware.call_next`` hands the middleware
    Starlette's internal ``_StreamingResponse`` — a ``Response`` subclass, not a
    ``StreamingResponse`` — so the old ``isinstance`` check never matched. The
    row was finished as soon as the headers were ready, which is exactly the
    "the live request never appeared" half of the report, and the history
    recorded 0 response bytes.
    """
    app = FastAPI()
    rows_per_chunk: list[int] = []

    @app.middleware("http")
    async def tracking(request, call_next):  # pragma: no cover - wiring
        return await gateway_usage.track_api_usage(request, call_next)

    @app.post("/v1/chat/completions")
    async def route(request: Request):
        gateway_usage.set_request_usage_metadata(request, model=MODEL, streamed=True)

        async def body():
            for index in range(3):
                chunk = (
                    'data: {"choices":[{"delta":{"content":"c%d"}}]}\n\n' % index
                ).encode()
                gateway_usage.update_live_request_usage(
                    request,
                    output_chars_delta=2,
                    response_bytes_delta=len(chunk),
                )
                rows_per_chunk.append(len(_rows(live_tracker)))
                yield chunk

        return StreamingResponse(body(), media_type="text/event-stream")

    start, body = await _call_asgi_app(app, "/v1/chat/completions")

    assert start["status"] == 200
    assert body.count(b"data: ") == 3, body
    assert rows_per_chunk and set(rows_per_chunk) == {1}, (
        f"the streaming row was not visible for the whole body: {rows_per_chunk}"
    )
    assert _rows(live_tracker) == []

    recorded = _recent(live_tracker)
    assert len(recorded) == 1
    assert recorded[0]["status_code"] == 200
    assert recorded[0]["response_bytes"] > 0, "the streamed bytes never reached history"


# ── Local routing: cancelled stream, disconnected client ──────────────


async def test_cancelled_stream_removes_row_and_queue_slot(live_tracker):
    """Red on 5394948: one row and one queue slot survived the cancel."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)

    with ExitStack() as stack:
        for patch_cm in _routing_patches(
            live_tracker, queue, partial(_BackendClient, response=_UpstreamStream())
        ):
            stack.enter_context(patch_cm)
        response = await _open_local_stream(stack, request)

        assert isinstance(response, StreamingResponse)
        assert len(_rows(live_tracker)) == 1
        assert queue.active_count == 1

        await _drive_stream(response, mode="cancel")

    assert _rows(live_tracker) == [], "the cancelled request kept a live row"
    assert queue.active_count == 0, "the cancelled request kept the only queue slot"
    assert queue.waiting_count == 0


async def test_disconnected_client_removes_row_and_queue_slot(live_tracker):
    """Same defect on the ``http.disconnect`` path (no task cancellation)."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)

    with ExitStack() as stack:
        for patch_cm in _routing_patches(
            live_tracker, queue, partial(_BackendClient, response=_UpstreamStream())
        ):
            stack.enter_context(patch_cm)
        response = await _open_local_stream(stack, request)
        await _drive_stream(response, mode="disconnect")

    assert _rows(live_tracker) == []
    assert queue.active_count == 0
    assert queue.waiting_count == 0


async def test_queue_timeout_removes_row_and_queue_entry(live_tracker):
    """A request whose queue wait budget elapses leaves nothing behind."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=0.05, history_ttl=300)
    blocker = queue.submit(CLIENT, MODEL, owner_id=CLIENT)
    await queue.wait_for_turn(blocker)  # the single GPU slot is busy

    request = _request(stream=False, path="/v1/chat/completions")
    gateway_usage.start_live_request_usage(request)

    async def call_next(_request):
        return await server.proxy_v1_post("chat/completions", request, client_id="other")

    with ExitStack() as stack:
        for patch_cm in _routing_patches(
            live_tracker, queue, partial(_BackendClient, response=_UpstreamStream())
        ):
            stack.enter_context(patch_cm)
        with pytest.raises(HTTPException) as excinfo:
            await gateway_usage.track_api_usage(request, call_next)

    assert excinfo.value.status_code in (499, 504), excinfo.value.detail
    assert _rows(live_tracker) == []
    assert queue.waiting_count == 0, "the expired request stayed in the waiting list"
    # The blocker still owns the slot; the expired request must not have leaked one.
    assert queue.active_count == 1
    queue.finish(blocker)
    assert queue.active_count == 0


async def test_completed_stream_leaves_no_row_and_frees_the_slot(live_tracker):
    """The normal completion path is unchanged."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)

    with ExitStack() as stack:
        for patch_cm in _routing_patches(
            live_tracker, queue, partial(_BackendClient, response=_UpstreamStream())
        ):
            stack.enter_context(patch_cm)
        response = await _open_local_stream(stack, request)
        chunks = [chunk async for chunk in response.body_iterator]

    assert chunks
    assert _rows(live_tracker) == []
    assert queue.active_count == 0
    assert [row["status_code"] for row in _recent(live_tracker)] == [200]


async def test_cancelled_stream_does_not_take_a_concurrent_request_with_it(live_tracker):
    """Only the cancelled row goes; the queued sibling keeps its row and runs."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    cancelled_request = _request(stream=True)
    gateway_usage.start_live_request_usage(cancelled_request)

    sibling_request = _request(stream=True)
    gateway_usage.start_live_request_usage(sibling_request)

    with ExitStack() as stack:
        for patch_cm in _routing_patches(
            live_tracker, queue, partial(_BackendClient, response=_UpstreamStream())
        ):
            stack.enter_context(patch_cm)

        response = await _open_local_stream(stack, cancelled_request)
        # The sibling waits behind the single slot and holds its own live row.
        sibling_task = asyncio.create_task(
            server.proxy_v1_post("chat/completions", sibling_request, client_id=CLIENT)
        )
        await asyncio.sleep(0.05)
        assert len(_rows(live_tracker)) == 2, _rows(live_tracker)

        await _drive_stream(response, mode="cancel")

        # The slot the cancelled request held must reach the queued sibling;
        # a leaked slot is what stalled the whole queue in production.
        for _ in range(200):
            if queue.active_count == 1 and queue.waiting_count == 0:
                break
            await asyncio.sleep(0.01)
        assert (queue.active_count, queue.waiting_count) == (1, 0), (
            f"the freed slot never reached the queued sibling: "
            f"active={queue.active_count} waiting={queue.waiting_count}"
        )

        sibling = await asyncio.wait_for(sibling_task, 5)
        sibling_rows = _rows(live_tracker)
        assert len(sibling_rows) == 1, f"the sibling's row must survive: {sibling_rows}"
        assert (
            sibling_rows[0]["request_id"]
            != cancelled_request.state.guardian_usage_request_id
        )
        assert [chunk async for chunk in sibling.body_iterator]
        assert _rows(live_tracker) == []

    assert queue.active_count == 0


async def test_response_cut_before_its_first_chunk_still_frees_the_slot(live_tracker):
    """A body that never starts must not keep the row or the queue slot.

    The generator's ``finally`` cannot run for a generator that was never
    iterated, so the response owner releases what the stream held.
    """
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)
    upstream = _UpstreamStream()
    backend_clients: list[_BackendClient] = []

    def backend_factory(**kwargs):
        client = _BackendClient(response=upstream, **kwargs)
        backend_clients.append(client)
        return client

    async def send(_message):
        raise ConnectionResetError("client vanished before the body started")

    async def receive():  # pragma: no cover - never read
        await asyncio.Event().wait()

    with ExitStack() as stack:
        for patch_cm in _routing_patches(live_tracker, queue, backend_factory):
            stack.enter_context(patch_cm)
        response = await _open_local_stream(stack, request)
        assert queue.active_count == 1

        with suppress(BaseException):
            await asyncio.wait_for(response(_scope(), receive, send), 5)

    assert _rows(live_tracker) == []
    assert queue.active_count == 0, "a body that never started kept the queue slot"
    assert upstream.closed, "the unstarted body left the upstream stream open"
    assert [row["status_code"] for row in _recent(live_tracker)] == [499], (
        "a client that vanished before the body started was recorded as a success"
    )
    assert backend_clients and all(client.closed for client in backend_clients), (
        "the unstarted body left its backend client open"
    )


# ── Age bound: the last line of defence ───────────────────────────────


def test_streaming_row_survives_a_long_stream_that_keeps_updating(frozen_tracker):
    """A genuine long stream is not cut: the bound is silence, not age.

    Every SSE chunk and every keepalive comment refreshes ``last_update_at``
    (``proxy.stream_heartbeat_seconds: 15``), so a stream that is still
    producing can never be silent for the bound.
    """
    tracker, clock = frozen_tracker
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)
    gateway_usage.set_request_usage_metadata(request, streamed=True)

    # Two hours of streaming, a chunk every 10 s: far past every bound.
    for _ in range(720):
        clock.now += 10.0
        gateway_usage.update_live_request_usage(request, output_chars_delta=4)

    assert len(_rows(tracker)) == 1, "a live stream was cut by the age bound"


def test_silent_streaming_row_is_dropped(frozen_tracker):
    """A row that stops producing is dropped even if nothing finished it."""
    tracker, clock = frozen_tracker
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)
    gateway_usage.set_request_usage_metadata(request, streamed=True)

    clock.now += 30.0
    assert len(_rows(tracker)) == 1

    clock.now += usage_module.LIVE_ROW_MAX_SILENCE_S + 1.0
    assert _rows(tracker) == [], "a silently dead stream kept its live row"


def test_dropping_a_stale_row_does_not_double_count_the_request(frozen_tracker):
    """Dropping a row folds nothing, so the later real finish counts once."""
    tracker, clock = frozen_tracker
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)
    gateway_usage.set_request_usage_metadata(request, streamed=True)

    clock.now += usage_module.LIVE_ROW_MAX_SILENCE_S + 1.0
    assert _rows(tracker) == []

    gateway_usage.finish_live_request_usage(request, status_code=200)
    assert [row["status_code"] for row in _recent(tracker)] == [200]


def test_blocking_row_is_not_dropped_before_the_configured_timeout(frozen_tracker):
    """A blocking request legitimately sends no updates for many minutes."""
    tracker, clock = frozen_tracker
    request = _request(stream=False)
    gateway_usage.start_live_request_usage(request)

    clock.now += usage_module.LIVE_ROW_MAX_AGE_S - 1.0
    assert len(_rows(tracker)) == 1, "a blocking request was cut while it could still run"

    clock.now += 2.0
    assert _rows(tracker) == []


# ── Truth about who the live request is ───────────────────────────────


def test_authenticated_client_id_replaces_the_pre_auth_placeholder(live_tracker):
    """The row is opened before auth runs; auth must correct it.

    The dashboard must not present traffic as "unauthenticated" when the
    request authenticated a moment later.
    """
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)
    assert _rows(live_tracker)[0]["client_id"] == "unauthenticated"
    assert _rows(live_tracker)[0]["live_eligible"] is False

    request.state.auth_context = {"client_name": CLIENT, "key_fingerprint": "test-key"}
    gateway_usage.set_request_usage_metadata(request, model=MODEL, streamed=True)

    row = _rows(live_tracker)[0]
    assert row["client_id"] == CLIENT
    assert row["live_eligible"] is True


def test_unauthenticated_row_is_not_eligible_to_be_the_live_request(live_tracker):
    request = _request(stream=False)
    gateway_usage.start_live_request_usage(request)

    row = _rows(live_tracker)[0]
    assert row["client_id"] == "unauthenticated"
    assert row["live_eligible"] is False
    # Freshness is published so a client can prefer the row that is moving.
    assert "since_update_ms" in row

def test_queued_row_is_not_judged_on_stream_silence(frozen_tracker):
    """A request still waiting in the queue produces no SSE traffic at all.

    The streamed flag is set after the queue grants the slot, so a row that is
    still ``queued`` must be judged on the absolute age bound — the queue wait
    budget (1800 s) is far longer than the stream silence bound.
    """
    tracker, clock = frozen_tracker
    request = _request(stream=True)
    gateway_usage.start_live_request_usage(request)
    # The state a reordered route would produce: the streamed intent is known
    # before the queue grants the slot, so there is no SSE traffic to judge.
    gateway_usage.set_request_usage_metadata(request, streamed=True)
    gateway_usage.update_live_request_usage(request, phase="queued", queue_request_id="q-1")

    clock.now += usage_module.LIVE_ROW_MAX_SILENCE_S + 1.0
    assert len(_rows(tracker)) == 1, "a queued request was dropped as a silent stream"

    clock.now += usage_module.LIVE_ROW_MAX_AGE_S
    assert _rows(tracker) == [], "the absolute bound no longer applies to a queued row"


# ── Dashboard selection (source contract, no JS runner) ───────────────

_UI_SOURCE = (
    Path(__file__).resolve().parents[2] / "app" / "ui" / "index.html"
).read_text(encoding="utf-8")


def test_dashboard_only_promotes_rows_the_tracker_stands_behind():
    """A row the tracker marked ineligible must not become "the live request"."""
    assert "entry.live_eligible !== false" in _UI_SOURCE
    pick = _UI_SOURCE.split("function pickLiveRequest", 1)[1].split("\n        }", 1)[0]
    assert ".filter(isLiveEligible)" in pick


def test_queue_slot_without_telemetry_cannot_mask_the_live_row():
    """A leaked queue slot used to render 0.00 tok/s while a stream moved."""
    resolve = _UI_SOURCE.split("function resolveLiveRequest", 1)[1].split(
        "\n        }", 1
    )[0]
    # Only a telemetry row the tracker stands behind may answer for the queue
    # slot; a slot with no such row is not evidence of a live request.
    assert "if (matchingEntry && isLiveEligible(matchingEntry)) {" in resolve
    assert "return telemetryEntry;" in resolve
    assert "buildLiveRequestFromQueue(queueEntry, matchingEntry)" in resolve
    # the unverified-slot promotion is gone
    assert "telemetryEntry || buildLiveRequestFromQueue" not in resolve


def test_queue_view_never_inherits_the_unauthenticated_placeholder():
    """The merged queue view must not present the pre-auth placeholder."""
    merge = _UI_SOURCE.split("function buildLiveRequestFromQueue", 1)[1].split(
        "\n        }", 1
    )[0]
    assert "merged.client_id !== 'unauthenticated'" in merge
    assert "queueEntry?.client_id" in merge
