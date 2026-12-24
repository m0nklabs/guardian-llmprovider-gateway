"""A queued streaming request must say it is waiting, and stay alive (#221).

While a request waits for a slot the SSE stream used to carry nothing: no
response headers, no events, and the comment heartbeat is dropped by
event-parsing clients (measured: comment-only -> ``[]``).  These tests pin the
accepted design: a normal SSE ``queue`` event with position and reason, an
event-shaped keepalive at the existing heartbeat interval while queued, both
ending once the request starts running, and a completion record with
``keepalives_emitted`` and an end reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import ExitStack, suppress
from functools import partial
from unittest.mock import AsyncMock, Mock, patch

from fastapi.responses import StreamingResponse

from app.gateway import queue_helpers
from app.gateway import routing as gw_routing
from app.gateway import streaming
from app.proxy import server
from app.proxy.queue import InferenceQueue
from tests.unit.test_live_row_exit_paths import (
    CLIENT,
    MODEL,
    _BackendClient,
    _UpstreamStream,
    _request,
    _scope,
)

SSE_LINES = [
    'data: {"choices": [{"delta": {"content": "hi"}}]}',
    "data: [DONE]",
]
KEEPALIVE_MARKER = b'"delta": {}, "index": 0'
QUEUE_EVENT_MARKER = b'"type": "queue"'


# ── Queue-level wait events ────────────────────────────────────────────


async def test_wait_for_turn_emits_queue_state_and_keepalives_then_stops_running():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=60, history_ttl=300)
    blocker = queue.submit("blocker", "model-x", owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    waiter = queue.submit("waiter", "model-x", owner_id="key:waiter")

    events: list[tuple[float, dict]] = []

    async def on_event(event: dict) -> None:
        events.append((time.monotonic(), dict(event)))

    wait_task = asyncio.create_task(
        queue.wait_for_turn(waiter, heartbeat_interval_s=0.05, on_event=on_event)
    )
    try:
        await asyncio.sleep(0.22)
        assert not wait_task.done()

        kinds = [event["type"] for _stamp, event in events]
        assert kinds[0] == "queue", kinds
        assert kinds.count("queue") == 1, kinds
        assert kinds.count("keepalive") >= 2, kinds

        first = events[0][1]
        assert first["request_id"] == waiter
        assert first["position"] == 1
        assert first["reason"] == "slot_busy"
        assert first["waiting_s"] >= 0.0

        stamps = [stamp for stamp, _event in events]
        gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
        assert max(gaps) < 0.2, f"silent gap while queued: {gaps}"

        queue.finish(blocker)
        assert await asyncio.wait_for(wait_task, timeout=1.0) == waiter
        assert queue.get_request_status(waiter)["status"] == "running"

        # Events stop once the request is running: nothing more while it runs.
        after_running = len(events)
        await asyncio.sleep(0.16)
        assert len(events) == after_running, events[after_running:]
    finally:
        if not wait_task.done():
            wait_task.cancel()
            with suppress(asyncio.CancelledError):
                await wait_task
        queue.finish(blocker)
        queue.finish(waiter)


async def test_position_change_is_emitted_while_waiting():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=60, history_ttl=300)
    blocker = queue.submit("blocker", "model-x", owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    first = queue.submit("first", "model-x", owner_id="key:first")
    second = queue.submit("second", "model-x", owner_id="key:second")

    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(dict(event))

    wait_task = asyncio.create_task(
        queue.wait_for_turn(second, heartbeat_interval_s=5.0, on_event=on_event)
    )
    try:
        await asyncio.sleep(0.05)
        assert events and events[0]["position"] == 2
        queue.cancel(first, reason="client_disconnected")
        await asyncio.sleep(0.05)
        positions = [event["position"] for event in events if event["type"] == "queue"]
        assert positions[-1] == 1, positions
        assert positions[0] == 2
        queue.finish(blocker)
        assert await asyncio.wait_for(wait_task, timeout=1.0) == second
    finally:
        if not wait_task.done():
            wait_task.cancel()
            with suppress(asyncio.CancelledError):
                await wait_task
        queue.finish(blocker)
        queue.finish(second)


async def test_wait_reason_vocabulary():
    queue = InferenceQueue(max_concurrent=2, queue_timeout=60, history_ttl=300)
    active = queue.submit("busy", "model-x", owner_id="key:busy")
    await queue.wait_for_turn(active)
    waiter = queue.submit("waiter", "model-x", owner_id="key:busy")
    state = queue.queue_wait_state(waiter)
    assert state is not None
    assert state["reason"] == "owner_active", state
    other = queue.submit("other", "model-x", owner_id="key:other")
    assert queue.queue_wait_state(other)["reason"] == "ahead_in_queue"
    queue.finish(active)
    assert await queue.wait_for_turn(waiter) == waiter
    assert queue.queue_wait_state(waiter) is None
    queue.finish(waiter)
    queue.cancel(other, reason="test_cleanup")


# ── SSE event shape (pinned) ───────────────────────────────────────────


def test_queue_state_event_shape_is_a_normal_data_event():
    state = {
        "type": "queue",
        "request_id": "req-1",
        "position": 2,
        "reason": "slot_busy",
        "waiting_s": 1.5,
    }
    event = streaming.build_queue_state_sse_event(state)
    assert event == (
        'data: {"type": "queue", "request_id": "req-1", "position": 2, '
        '"reason": "slot_busy", "waiting_s": 1.5}\n\n'
    )
    assert not event.startswith(":")
    assert event.endswith("\n\n")
    payload = json.loads(event.removeprefix("data: ").strip())
    assert payload == state
    assert set(payload) == {"type", "request_id", "position", "reason", "waiting_s"}


def test_queued_keepalive_events_are_protocol_shaped_events_not_comments():
    chat = streaming.build_queued_keepalive_sse_event("chat/completions")
    assert chat == 'data: {"choices": [{"delta": {}, "index": 0}]}\n\n'
    assert json.loads(chat.removeprefix("data: ").strip()) == {
        "choices": [{"delta": {}, "index": 0}]
    }

    messages = streaming.build_queued_keepalive_sse_event("messages")
    assert messages.startswith("event: ping\ndata: ")
    assert json.loads(messages.split("data: ", 1)[1].strip()) == {"type": "ping"}

    responses = streaming.build_queued_keepalive_sse_event("responses")
    assert responses.startswith("event: response.in_progress\ndata: ")
    assert json.loads(responses.split("data: ", 1)[1].strip()) == {
        "type": "response.in_progress"
    }
    for event in (chat, messages, responses):
        assert not event.startswith(":")


def test_sink_counts_keepalives_and_sets_waiting_on_first_queue_event():
    async def scenario():
        sink = streaming.QueueWaitEventSink(
            path="chat/completions",
            heartbeat_interval_s=0.05,
            route="/v1/chat/completions",
            client_id=CLIENT,
            model_name=MODEL,
        )
        sink.bind_request_id("req-9")
        assert not sink.waiting.is_set()
        await sink.emit(
            {"type": "queue", "request_id": "req-9", "position": 1, "reason": "slot_busy", "waiting_s": 0.0}
        )
        assert sink.waiting.is_set()
        assert sink.queue_events_emitted == 1
        await sink.emit({"type": "keepalive"})
        await sink.emit({"type": "keepalive"})
        assert sink.keepalives_emitted == 2
        assert sink.events.qsize() == 3
        sink.finish_wait()
        assert sink.wait_finished.is_set()

    asyncio.run(scenario())


async def test_stream_summary_counts_pre_counted_queue_keepalives(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")

    class _Response:
        def __init__(self):
            self.request = server.httpx.Request(
                "POST", "http://127.0.0.1:11440/v1/chat/completions"
            )

        async def aiter_lines(self):
            yield "data: one"

    async for _line in streaming.iter_sse_lines_with_watchdog(
        _Response(),
        streaming.StreamProgressWatchdog(base_timeout_s=60.0),
        request_id="req-pre",
        keepalives_pre_counted=3,
    ):
        pass

    summaries = [r.getMessage() for r in caplog.records if "stream closed" in r.getMessage()]
    assert len(summaries) == 1
    assert "end_reason=upstream_done" in summaries[0]
    assert "keepalives_emitted=3" in summaries[0]


# ── Integration: real route, real queue, fake backend ─────────────────


def _sse_factory(lines, captured: dict, *, on_start=None):
    async def generator(response, watchdog, **kwargs):
        captured["kwargs"] = kwargs
        if on_start is not None:
            on_start()
        for line in lines:
            yield line

    return generator


def _patches(queue, sse_factory, *, captured: dict | None = None, heartbeat: float = 0.05):
    captured = captured if captured is not None else {}

    def noop(*args, **kwargs):
        return None

    del captured  # the SSE factory already captured its kwargs; keep the parameter explicit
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
        patch.object(gw_routing, "_record_usage_from_payload", noop),
        patch.object(gw_routing, "_record_request_token_usage", noop),
        patch.object(gw_routing, "_close_on_request_cancel", lambda *a, **k: asyncio.sleep(3600)),
        patch.object(gw_routing, "_dispatch_capture_stream_completed", noop),
        patch.object(gw_routing, "_dispatch_capture_request_cancelled", noop),
        patch.object(gw_routing, "_dispatch_capture_request_failed", noop),
        # Real queue wait: the real helper attaches the sink and emits wait events.
        patch.object(gw_routing, "_begin_queued_request", queue_helpers.begin_queued_request),
        patch.object(gw_routing, "_inference_queue", queue),
        patch.object(gw_routing, "_set_request_usage_metadata", noop),
        patch.object(gw_routing, "_update_live_request_usage", noop),
        patch.object(gw_routing, "_finish_live_request_usage", noop),
        patch.object(gw_routing, "_iter_sse_lines_with_watchdog", sse_factory),
        patch.object(gw_routing, "_stream_heartbeat_interval_s", heartbeat),
        patch.object(queue_helpers, "_inference_queue", queue),
        patch.object(queue_helpers, "_update_live_request_usage", noop),
        patch("httpx.AsyncClient", partial(_BackendClient, response=_UpstreamStream())),
    )


async def _wait_until(predicate, *, timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return False


async def test_queued_streaming_request_emits_queue_state_and_keepalives_until_running():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    chunks: list[bytes] = []
    stamps: list[float] = []

    async def consume(response):
        try:
            async for chunk in response.body_iterator:
                data = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
                chunks.append(data)
                stamps.append(time.monotonic())
        except BaseException as exc:  # pragma: no cover - surfaced by assertions
            captured["consumer_error"] = exc

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), captured=captured):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=1.0,
            )
            assert isinstance(response, StreamingResponse)
            assert response.status_code == 200
            assert response.headers.get("content-type", "").startswith("text/event-stream")

            consumer = asyncio.create_task(consume(response))
            try:
                queued_ready = await _wait_until(
                    lambda: not consumer.done()
                    and any(QUEUE_EVENT_MARKER in chunk for chunk in chunks)
                    and len([c for c in chunks if KEEPALIVE_MARKER in c]) >= 2
                )
                assert queued_ready, (
                    f"queued client saw no queue-state+keepalive events: {chunks!r}"
                )
                assert queue.waiting_count == 1
                assert queue.active_count == 1  # the blocker still owns the slot

                queue_chunks = [c for c in chunks if QUEUE_EVENT_MARKER in c]
                keepalive_chunks = [c for c in chunks if KEEPALIVE_MARKER in c]
                assert queue_chunks and keepalive_chunks
                first_event = json.loads(
                    queue_chunks[0].decode("utf-8").removeprefix("data: ").strip()
                )
                assert first_event["type"] == "queue"
                assert first_event["position"] == 1
                assert first_event["reason"] == "slot_busy"
                assert first_event["request_id"]
                assert first_event["waiting_s"] >= 0.0

                gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
                assert gaps and max(gaps) < 0.25, f"silent gap while queued: {gaps}"

                # The wait ends when the slot is granted; then the real stream runs.
                queue.finish(blocker)
                await asyncio.wait_for(consumer, timeout=2.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer

            assert "consumer_error" not in captured, captured.get("consumer_error")
            assert b"".join(chunks)
            upstream_indices = [
                index
                for index, chunk in enumerate(chunks)
                if b'"content": "hi"' in chunk or b"data: [DONE]" in chunk
            ]
            assert upstream_indices, chunks
            first_upstream = upstream_indices[0]
            # Stop emitting once running: no queue event or keepalive after the stream starts.
            assert all(
                QUEUE_EVENT_MARKER not in chunk and KEEPALIVE_MARKER not in chunk
                for chunk in chunks[first_upstream:]
            ), chunks[first_upstream:]

            # Existing SSE contract preserved: the heartbeat interval is passed through.
            assert captured["kwargs"]["heartbeat_interval_s"] == 0.05
            assert captured["kwargs"]["keepalives_pre_counted"] >= 2
            assert queue.active_count == 0
            assert queue.waiting_count == 0
        finally:
            queue.finish(blocker)


async def test_immediate_slot_keeps_the_original_stream_without_queue_events():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    captured: dict = {}

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), captured=captured):
            stack.enter_context(cm)
        response = await asyncio.wait_for(
            server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
            timeout=1.0,
        )
        assert isinstance(response, StreamingResponse)
        chunks = [
            chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
            async for chunk in response.body_iterator
        ]

    payload = b"".join(chunks)
    assert b'"content": "hi"' in payload
    assert QUEUE_EVENT_MARKER not in payload
    assert KEEPALIVE_MARKER not in payload
    assert captured["kwargs"]["heartbeat_interval_s"] == 0.05
    assert captured["kwargs"]["keepalives_pre_counted"] == 0
    assert queue.active_count == 0
    assert queue.waiting_count == 0


async def test_client_disconnect_while_queued_cancels_request_and_reports_end_reason(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), captured=captured):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=1.0,
            )
            disconnect = asyncio.Event()
            seen: list[bytes] = []

            async def send(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    seen.append(message["body"])
                    disconnect.set()

            async def receive():
                await disconnect.wait()
                return {"type": "http.disconnect"}

            with suppress(BaseException):
                await asyncio.wait_for(response(_scope(), receive, send), timeout=2.0)

            assert seen and any(QUEUE_EVENT_MARKER in chunk for chunk in seen), seen

            settled = await _wait_until(
                lambda: queue.waiting_count == 0
                and queue.get_status(client_id=CLIENT).get("your_status") == "cancelled"
            )
            assert settled, queue.get_status(client_id=CLIENT)
            status = queue.get_status(client_id=CLIENT)
            assert status["your_status"] == "cancelled", status
            assert status["your_cancel_reason"] == "client_disconnected", status
            assert queue.waiting_count == 0
            assert queue.active_count == 1, "the queued request must never take the slot"

            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert "end_reason=client_disconnect" in summaries[0], summaries[0]
            assert "keepalives_emitted=" in summaries[0]
            assert f"request_id={status['your_request_id']}" in summaries[0]
            assert "queue_events_emitted=" in summaries[0]
        finally:
            queue.finish(blocker)
    assert queue.active_count == 0
