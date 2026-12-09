"""Live throughput accounting through both streaming transports.

The dashboard's "Live Throughput" widget reads ``active_requests[]`` from
``/api/stats``. A measured token rate exists only after a provider usage chunk
(usually the final chunk, sometimes never), so the tracker additionally
publishes a derived, explicitly named estimate from the character stream it
already counts.

These tests drive a faux SSE stream through the real cloud forwarder and the
real local routing path, feed the real live-usage plumbing into a real
``ApiUsageTracker``, and assert the numbers the dashboard would serve — before
usage (estimate only), after usage (measured wins), and for a blocking request
(no rate at all). The clock is deterministic, so the asserted rates are exact
rather than sampled.
"""

import asyncio
import json
from contextlib import ExitStack, suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from app.cloud_inference import forwarding
from app.gateway import usage as gateway_usage
from app.proxy import server
from app.proxy import usage as usage_module
from app.proxy.usage import ApiUsageTracker

MODEL = "test-local-model"
LIVE_MODEL = "openrouter/provider/model"


class _FakeClock:
    """Deterministic clock so elapsed time — and every rate — is exact."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


class _Request:
    """Minimal request shape the live-usage helpers actually read."""

    def __init__(self, path: str = "/v1/chat/completions", payload: dict | None = None) -> None:
        self.headers = {"Content-Type": "application/json"}
        self.state = SimpleNamespace(auth_context={"key_fingerprint": "test-key"})
        self.url = SimpleNamespace(path=path)
        self.method = "POST"
        self._payload = payload or {}

    async def body(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def _install_live_tracker(monkeypatch, tmp_path):
    """Wire the real live-usage helpers to a real tracker, with a fake clock."""
    clock = _FakeClock()
    monkeypatch.setattr(usage_module, "time", clock)
    tracker = ApiUsageTracker(state_file=tmp_path / "usage_state.json")
    monkeypatch.setattr(gateway_usage, "_state", SimpleNamespace(api_usage=tracker))
    return tracker, clock


def _active_rows(tracker):
    return tracker.snapshot()["active_requests"]


def _only_row(tracker):
    rows = _active_rows(tracker)
    assert len(rows) == 1, rows
    return rows[0]


# ── Live row lifecycle ────────────────────────────────────────────────


def test_repeated_start_keeps_one_live_row_and_finish_removes_it(monkeypatch, tmp_path):
    """The middleware starts the live entry and the cloud path starts it again
    to pick up model/streamed metadata. That second start must reuse the row:
    a fresh id left the first row in ``active_requests`` forever, so the widget
    showed a phantom request that reported ``0 tok/s`` with nothing running."""
    tracker, _clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request()

    gateway_usage.start_live_request_usage(request)  # tracking middleware
    gateway_usage.set_request_usage_metadata(request, model=LIVE_MODEL, streamed=True)
    gateway_usage.start_live_request_usage(request)  # cloud forwarding

    row = _only_row(tracker)
    assert row["model"] == LIVE_MODEL
    assert row["streamed"] is True

    gateway_usage.finish_live_request_usage(request, status_code=200)

    assert _active_rows(tracker) == []


# ── Cloud transport ───────────────────────────────────────────────────


class _FakeStreamClient:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response

    def build_request(self, *args, **kwargs):
        return object()

    async def send(self, request, stream=False):
        return self.response

    async def aclose(self) -> None:
        return None


class _FakeNonStreamClient:
    """Fake httpx.AsyncClient for the non-streaming ``async with`` path."""

    def __init__(self, response: httpx.Response, on_post=None) -> None:
        self.response = response
        self._on_post = on_post

    async def post(self, url, content=None, headers=None):
        if self._on_post is not None:
            self._on_post()
        return self.response

    async def aclose(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


class _FakeRateLimiter:
    config = SimpleNamespace(enabled=False)

    async def execute_with_retry(self, fingerprint, provider_name, operation, **kwargs):
        return await operation()


class _FakeHealthTracker:
    def record_success(self, provider_name, model_name):
        return None

    def record_failure(self, provider_name, model_name):
        return None

    def record_rate_limited(self, provider_name, model_name):
        return None


def _cloud_provider():
    return SimpleNamespace(
        name="openrouter",
        base_url="https://provider.example/v1",
        api_key="test-key",
        timeout_seconds=30,
        extra_headers={},
    )


def _patch_cloud(monkeypatch, provider, sse_lines):
    """Fake the transport, keep the real live-usage + tracker plumbing."""
    async def iter_sse_lines(response, watchdog, **kwargs):
        for line in sse_lines:
            yield line

    monkeypatch.setattr(
        forwarding,
        "_resolve_cloud_attempts",
        lambda *args, **kwargs: ([(provider, "provider/model")], None),
    )
    monkeypatch.setattr(
        forwarding,
        "_prepare_cloud_candidate_request",
        lambda provider, upstream_model, path, body, fingerprint: (
            path,
            body,
            b"{}",
            False,
        ),
    )
    monkeypatch.setattr(forwarding, "_messages_contain_image_input", lambda messages: False)
    monkeypatch.setattr(
        forwarding, "_get_cloud_key_fingerprint", lambda request, client_id: "fingerprint"
    )
    # Real live-usage runtime, real tracker.
    monkeypatch.setattr(forwarding, "_coerce_usage_int", gateway_usage.coerce_usage_int)
    monkeypatch.setattr(
        forwarding, "_set_request_usage_metadata", gateway_usage.set_request_usage_metadata
    )
    monkeypatch.setattr(
        forwarding, "_start_live_request_usage", gateway_usage.start_live_request_usage
    )
    monkeypatch.setattr(
        forwarding, "_update_live_request_usage", gateway_usage.update_live_request_usage
    )
    monkeypatch.setattr(
        forwarding, "_finish_live_request_usage", gateway_usage.finish_live_request_usage
    )
    monkeypatch.setattr(
        forwarding, "_record_request_token_usage", gateway_usage.record_request_token_usage
    )
    monkeypatch.setattr(forwarding, "_guardian_debug_headers", lambda *args, **kwargs: {})
    monkeypatch.setattr(forwarding, "_is_retryable_cloud_error", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        forwarding, "_sanitize_proxied_response_headers", lambda headers: {}
    )
    monkeypatch.setattr(forwarding, "_iter_sse_lines_with_watchdog", iter_sse_lines)
    monkeypatch.setattr(forwarding, "cloud_rate_limiter", _FakeRateLimiter())
    monkeypatch.setattr(forwarding, "failover_health", _FakeHealthTracker())
    monkeypatch.setattr(
        forwarding, "_GuardianRequestCancelled", type("RequestCancelled", (Exception,), {})
    )


async def _open_cloud_stream(monkeypatch, request, sse_lines):
    _patch_cloud(monkeypatch, _cloud_provider(), sse_lines)
    response = httpx.Response(200, headers={"content-type": "text/event-stream"})
    with patch.object(forwarding.httpx, "AsyncClient", return_value=_FakeStreamClient(response)):
        stream = await forwarding.forward_to_cloud_provider(
            "chat/completions",
            b"{}",
            {
                "model": LIVE_MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            LIVE_MODEL,
            request,
            "dsh",
        )
    return stream


_NO_USAGE_SSE = [
    'data: {"choices":[{"delta":{"content":"Hello"}}]}',
    'data: {"choices":[{"delta":{"content":" world"}}]}',
    'data: [DONE]',
]

_USAGE_SSE = [
    'data: {"choices":[{"delta":{"content":"Hello"}}]}',
    'data: {"choices":[{"delta":{"content":" world"}}]}',
    'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":8}}',
    'data: [DONE]',
]


async def test_cloud_stream_reports_a_moving_estimate_and_no_measured_rate(
    monkeypatch, tmp_path
):
    """Red on the old head (``tokens_per_second`` stayed 0.0 and nothing else
    moved); green now: the derived rate moves per chunk and the measured field
    stays untouched until a real usage chunk exists."""
    tracker, clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request()
    gateway_usage.start_live_request_usage(request)  # tracking middleware

    stream = await _open_cloud_stream(monkeypatch, request, _NO_USAGE_SSE)
    iterator = stream.body_iterator

    clock.now += 1.0  # elapsed 1 s
    await iterator.__anext__()  # "Hello" — 5 chars
    row = _only_row(tracker)
    assert row["output_chars"] == 5
    assert row["output_chars_per_second"] == 5.0
    assert row["tokens_per_second"] == 0.0
    assert row["estimated_tokens_per_second"] == 1.2
    assert row["throughput_source"] == "estimated"

    clock.now += 1.0  # elapsed 2 s
    await iterator.__anext__()  # " world" — 11 chars
    row = _only_row(tracker)
    assert row["output_chars"] == 11
    assert row["output_chars_per_second"] == 5.5
    assert row["estimated_tokens_per_second"] == 1.4
    assert row["throughput_source"] == "estimated"
    assert row["tokens_per_second"] == 0.0

    remaining = [chunk async for chunk in iterator]
    assert remaining, "the stream must still deliver its tail"
    assert _active_rows(tracker) == []  # finish pops the one live row


async def test_cloud_stream_measures_the_rate_once_usage_ends_the_stream(
    monkeypatch, tmp_path
):
    """When the final chunk carries usage, the measured rate replaces the
    estimate for that request and the estimate stops being reported."""
    tracker, clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request()
    gateway_usage.start_live_request_usage(request)

    stream = await _open_cloud_stream(monkeypatch, request, _USAGE_SSE)
    iterator = stream.body_iterator

    clock.now += 1.0
    await iterator.__anext__()
    assert _only_row(tracker)["throughput_source"] == "estimated"

    clock.now += 1.0
    await iterator.__anext__()
    assert _only_row(tracker)["estimated_tokens_per_second"] == 1.4

    clock.now += 1.0  # elapsed 3 s
    await iterator.__anext__()  # usage chunk: 8 completion tokens
    row = _only_row(tracker)
    assert row["tokens_per_second"] == 2.7  # 8 measured tokens / 3 s
    assert row["estimated_tokens_per_second"] == 0.0
    assert row["throughput_source"] == "measured"

    _ = [chunk async for chunk in iterator]
    assert _active_rows(tracker) == []


async def test_cloud_non_streaming_request_never_shows_a_derived_rate(
    monkeypatch, tmp_path
):
    """A blocking request has no stream: while it is in flight the live row
    must not fabricate a rate, and it must be gone once the response lands."""
    tracker, _clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request()
    gateway_usage.start_live_request_usage(request)
    observed: dict[str, object] = {}

    payload = {
        "choices": [{"finish_reason": "stop", "message": {"content": "OK"}}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 8},
    }

    def _snapshot_mid_request() -> None:
        observed["rows"] = _active_rows(tracker)

    _patch_cloud(monkeypatch, _cloud_provider(), [])
    monkeypatch.setattr(
        forwarding,
        "_iter_sse_lines_with_watchdog",
        lambda *args, **kwargs: iter(()),
    )
    client = _FakeNonStreamClient(
        httpx.Response(200, json=payload), on_post=_snapshot_mid_request
    )
    with patch.object(forwarding.httpx, "AsyncClient", return_value=client):
        response = await forwarding.forward_to_cloud_provider(
            "chat/completions",
            b"{}",
            {"model": LIVE_MODEL, "messages": [{"role": "user", "content": "hi"}]},
            LIVE_MODEL,
            request,
            "dsh",
        )

    assert response.status_code == 200
    assert observed["rows"], "the live row must exist while the request is in flight"
    live_row = observed["rows"][0]
    assert live_row["streamed"] is False
    assert live_row["tokens_per_second"] == 0.0
    assert live_row["estimated_tokens_per_second"] == 0.0
    assert live_row["throughput_source"] is None

    # The tracking middleware finishes a blocking request once the handler
    # returns; the row then disappears with no derived rate ever recorded.
    gateway_usage.finish_live_request_usage(request, status_code=response.status_code)
    assert _active_rows(tracker) == []


# ── Local transport ───────────────────────────────────────────────────


class _JsonResponse:
    """Minimal upstream response stand-in for the local SSE path."""

    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.headers = {"content-type": "text/event-stream"}
        self.content = b""
        self.closed = False

    def json(self) -> dict:
        return {}

    async def aread(self) -> bytes:
        return self.content

    async def aclose(self) -> None:
        self.closed = True


class _BackendClient:
    def __init__(self, *, send_handler=None, **kwargs) -> None:
        self._send_handler = send_handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def build_request(self, method, url, **kwargs):
        return SimpleNamespace(method=method, url=url, kwargs=kwargs)

    async def send(self, request, stream=False):
        return await self._send_handler(request, stream)

    async def aclose(self) -> None:
        return None


def _manager_patches():
    return (
        patch.object(server.model_manager, "get_current_model", AsyncMock(return_value=MODEL)),
        patch.object(server.model_manager, "models", {MODEL: {}}),
        patch.object(server.model_manager, "is_unloaded", False),
        patch.object(server.model_manager, "is_switch_allowed", Mock(return_value=True)),
        patch.object(server.model_manager, "resolve_model", Mock(side_effect=lambda name: name)),
        patch.object(
            server.model_manager, "current_runtime_uses_mmproj", Mock(return_value=False)
        ),
    )


def _sse_generator(*lines: str):
    async def generator(response, watchdog, **kwargs):
        for line in lines:
            yield line

    return generator


def _routing_patches(backend, sse_lines):
    """Reach the real local streaming loop with the real live-usage runtime."""
    return (
        patch.object(server._gw_routing, "_model_manager", server.model_manager),
        patch.object(
            server._gw_routing, "_set_request_usage_metadata",
            gateway_usage.set_request_usage_metadata,
        ),
        patch.object(
            server._gw_routing, "_update_live_request_usage",
            gateway_usage.update_live_request_usage,
        ),
        patch.object(
            server._gw_routing, "_finish_live_request_usage",
            gateway_usage.finish_live_request_usage,
        ),
        patch.object(
            server._gw_routing, "_begin_queued_request",
            AsyncMock(return_value=("req-120", None)),
        ),
        patch.object(
            server._gw_routing, "_resolve_or_reject_inference_model",
            lambda model, current=None: MODEL,
        ),
        patch.object(server._gw_routing, "_is_cloud_or_guardian_route", lambda model: False),
        patch.object(server._gw_routing, "_messages_contain_image_input", lambda messages: False),
        patch.object(
            server._gw_routing, "_desired_runtime_vision_enabled", lambda *a, **k: False
        ),
        patch.object(
            server._gw_routing, "_preflight_multimodal_request", AsyncMock(return_value=None)
        ),
        patch.object(server._gw_routing, "_get_model_timeout", lambda model: 5.0),
        patch.object(server._gw_routing, "_record_usage_from_payload", lambda *a, **k: None),
        patch.object(
            server._gw_routing, "_record_request_token_usage", lambda *a, **k: None
        ),
        patch.object(
            server._gw_routing, "_close_on_request_cancel",
            lambda *a, **k: asyncio.sleep(3600),
        ),
        patch.object(server._gw_routing, "_iter_sse_lines_with_watchdog", _sse_generator(*sse_lines)),
        patch("httpx.AsyncClient", backend),
        *_manager_patches(),
    )


async def _open_local_stream(request, sse_lines):
    """Return the streaming response and the patch stack that keeps the fakes
    active while the body is consumed (the SSE generator runs lazily)."""

    async def send(request_obj, stream=False):
        return _JsonResponse()

    backend = partial(_BackendClient, send_handler=send)
    stack = ExitStack()
    for cm in _routing_patches(backend, sse_lines):
        stack.enter_context(cm)
    try:
        response = await server.proxy_v1_post(
            "chat/completions", request, client_id="tester"
        )
    except BaseException:
        stack.close()
        raise
    return response, stack


async def test_local_stream_reports_a_moving_estimate_until_usage(monkeypatch, tmp_path):
    """The local path already counted output characters; now the dashboard can
    show a moving rate before the usage chunk lands."""
    tracker, clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request(payload={"model": MODEL, "messages": [], "stream": True})
    gateway_usage.start_live_request_usage(request)

    response, patches = await _open_local_stream(request, _NO_USAGE_SSE)
    try:
        assert response.status_code == 200
        iterator = response.body_iterator

        clock.now += 1.0
        await iterator.__anext__()
        row = _only_row(tracker)
        assert row["output_chars"] == 5
        assert row["output_chars_per_second"] == 5.0
        assert row["tokens_per_second"] == 0.0
        assert row["estimated_tokens_per_second"] == 1.2
        assert row["throughput_source"] == "estimated"
        assert row["streamed"] is True

        clock.now += 1.0
        await iterator.__anext__()
        row = _only_row(tracker)
        assert row["output_chars"] == 11
        assert row["estimated_tokens_per_second"] == 1.4
        assert row["tokens_per_second"] == 0.0
    finally:
        patches.close()


async def test_local_stream_measures_the_rate_once_usage_ends_the_stream(
    monkeypatch, tmp_path
):
    tracker, clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request(payload={"model": MODEL, "messages": [], "stream": True})
    gateway_usage.start_live_request_usage(request)

    response, patches = await _open_local_stream(request, _USAGE_SSE)
    try:
        iterator = response.body_iterator

        clock.now += 1.0
        await iterator.__anext__()
        assert _only_row(tracker)["throughput_source"] == "estimated"

        clock.now += 1.0
        await iterator.__anext__()
        assert _only_row(tracker)["estimated_tokens_per_second"] == 1.4

        clock.now += 1.0
        await iterator.__anext__()  # usage chunk: 8 completion tokens
        row = _only_row(tracker)
        assert row["tokens_per_second"] == 2.7
        assert row["estimated_tokens_per_second"] == 0.0
        assert row["throughput_source"] == "measured"
    finally:
        patches.close()


# ── Dashboard widget contract ─────────────────────────────────────────

UI_SOURCE = (
    Path(__file__).resolve().parents[2] / "app" / "ui" / "index.html"
).read_text(encoding="utf-8")


def test_dashboard_widget_labels_the_estimate_and_prefers_measured():
    """The widget must never render the derived figure as a measured token
    count: it carries its own label, a ``≈`` marker and a title that names the
    derivation, and a measured value always outranks it."""
    assert 'id="live-request-tps-label"' in UI_SOURCE
    assert "estimated_tokens_per_second" in UI_SOURCE
    assert "output_chars_per_second" in UI_SOURCE
    assert "throughput_source" in UI_SOURCE
    assert "const throughputMeasured = throughputSource === 'measured' || measuredThroughput > 0" in UI_SOURCE
    assert "const throughputIsEstimated = !throughputMeasured" in UI_SOURCE
    # a measured rate that rounds to 0.00 still counts as measured
    assert "'Measured from provider-reported token usage'" in UI_SOURCE
    assert "'Live Throughput (est.)'" in UI_SOURCE
    assert "≈${formatRate(estimatedThroughput)} tok/s" in UI_SOURCE
    assert "`${formatRate(measuredThroughput)} tok/s`" in UI_SOURCE
    assert "no measured provider usage yet" in UI_SOURCE

# ── Cloud stream exits (guardian#200) ─────────────────────────────────


async def _drive_cloud_response(response, tracker, *, mode: str, timeout: float = 10.0) -> list[int]:
    """Drive the cloud response through ASGI with a client that stops reading.

    Returns the row count observed at each body chunk, so a test can prove the
    row existed and moved *while* the stream was open.
    """
    rows_per_chunk: list[int] = []
    first_body = asyncio.Event()
    release_send = asyncio.Event()
    disconnect = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            rows_per_chunk.append(len(_active_rows(tracker)))
            first_body.set()
            await release_send.wait()  # the client stops draining its socket

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
        "query_string": b"", "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 40000), "server": ("guardian.test", 80), "root_path": "",
    }
    task = asyncio.create_task(response(scope, receive, send))
    await asyncio.wait_for(first_body.wait(), timeout)
    await asyncio.sleep(0.05)  # the producer parks on its yield
    if mode == "cancel":
        task.cancel()
    else:
        disconnect.set()
    with suppress(asyncio.CancelledError, Exception):
        await asyncio.wait_for(task, timeout)
    release_send.set()
    await asyncio.sleep(0.05)
    return rows_per_chunk


@pytest.mark.parametrize("mode", ["cancel", "disconnect"])
async def test_cloud_stream_that_is_cut_leaves_no_live_row(monkeypatch, tmp_path, mode):
    """The cloud stream owns the row after the middleware returns.

    ``StreamingResponse.__call__`` never closes its iterator, so a client that
    stops reading used to leave the row — and its counters — behind forever.
    """
    tracker, _clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request()
    gateway_usage.start_live_request_usage(request)  # tracking middleware

    stream = await _open_cloud_stream(monkeypatch, request, _NO_USAGE_SSE)
    rows_while_streaming = await _drive_cloud_response(stream, tracker, mode=mode)

    assert rows_while_streaming, "the row must exist while the stream is open"
    assert set(rows_while_streaming) == {1}
    assert _active_rows(tracker) == [], "the cut stream kept its live row"


async def test_cloud_stream_updates_the_row_it_started(monkeypatch, tmp_path):
    """Start id, update id and finish id are one row.

    The lead measurement suggested the start row was never updated (0 chars,
    0 bytes) while the request streamed; these are the counters that row must
    receive, from the same id the middleware opened.
    """
    tracker, _clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request()
    gateway_usage.start_live_request_usage(request)

    stream = await _open_cloud_stream(monkeypatch, request, _NO_USAGE_SSE)
    iterator = stream.body_iterator
    await iterator.__anext__()
    row = _only_row(tracker)

    assert row["request_id"] == request.state.guardian_usage_request_id
    assert row["output_chars"] > 0
    assert row["response_bytes"] > 0
    assert row["last_update_at"] >= row["started_at"]

    assert [chunk async for chunk in iterator]
    assert _active_rows(tracker) == []


async def test_cloud_stream_closed_by_the_owner_is_recorded_as_cancelled(monkeypatch, tmp_path):
    """A client that stops reading cuts the stream; it did not succeed.

    The response owner closes the generator, which raises ``GeneratorExit`` at
    its ``yield`` — not one of the transport exceptions. Without handling it the
    row was folded with the upstream's 200 and the capture was recorded as
    completed rather than cancelled.
    """
    tracker, _clock = _install_live_tracker(monkeypatch, tmp_path)
    request = _Request()
    gateway_usage.start_live_request_usage(request)

    stream = await _open_cloud_stream(monkeypatch, request, _NO_USAGE_SSE)
    await _drive_cloud_response(stream, tracker, mode="disconnect")

    assert _active_rows(tracker) == []
    assert [row["status_code"] for row in tracker.snapshot()["recent_requests"]] == [499]
