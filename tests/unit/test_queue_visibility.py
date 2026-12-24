"""A queued streaming request must say it is waiting, and stay alive (#221).

While a request waits for a slot the SSE stream used to carry nothing: no
response headers, no events, and the comment heartbeat is dropped by
event-parsing clients (measured: comment-only -> ``[]``).  These tests pin the
accepted design: a normal SSE ``queue`` event with position and reason, an
event-shaped keepalive at the existing heartbeat interval while queued and
until the first real upstream line, both protocol-shaped for OpenAI SDK
parsers, and a completion record with ``keepalives_emitted`` and an end reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import ExitStack, suppress
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import Response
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
# Full chat.completion.chunk empty-delta choice shared by keepalives and queue
# events; queue events are identified by QUEUE_EVENT_MARKER, not by choices.
KEEPALIVE_MARKER = b'"delta": {}, "finish_reason": null'
QUEUE_EVENT_MARKER = b'"type": "queue"'


def _expected_responses_object(response_id: str, model: str, created_at: int) -> dict:
    return {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "completed_at": None,
        "status": "in_progress",
        "model": model,
        "output": [],
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "metadata": {},
        "parallel_tool_calls": True,
        "temperature": 1.0,
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1.0,
        "top_logprobs": 0,
        "max_output_tokens": None,
        "previous_response_id": None,
        "safety_identifier": None,
        "reasoning": None,
        "service_tier": "auto",
        "store": False,
        "text": {"format": {"type": "text"}},
        "truncation": "disabled",
        "background": False,
        "usage": None,
    }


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
        await asyncio.sleep(0.35)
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
        # A missing keepalive is seconds/minutes wide; allow several ticks of
        # scheduling headroom so a busy CI runner cannot flake this.
        assert max(gaps) < 0.4, f"silent gap while queued: {gaps}"

        queue.finish(blocker)
        assert await asyncio.wait_for(wait_task, timeout=2.0) == waiter
        assert queue.get_request_status(waiter)["status"] == "running"

        # Events stop once the request is running: nothing more while it runs.
        after_running = len(events)
        await asyncio.sleep(0.25)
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
        await asyncio.sleep(0.1)
        assert events and events[0]["position"] == 2
        queue.cancel(first, reason="client_disconnected")
        await asyncio.sleep(0.1)
        positions = [event["position"] for event in events if event["type"] == "queue"]
        assert positions[-1] == 1, positions
        assert positions[0] == 2
        queue.finish(blocker)
        assert await asyncio.wait_for(wait_task, timeout=2.0) == second
    finally:
        if not wait_task.done():
            wait_task.cancel()
            with suppress(asyncio.CancelledError):
                await wait_task
        queue.finish(blocker)
        queue.finish(second)


async def test_keepalives_are_not_starved_by_other_clients_signal_churn():
    """Other clients' submit/cancel wakes must not restart the heartbeat timer."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=60, history_ttl=300)
    blocker = queue.submit("blocker", "model-x", owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    waiter = queue.submit("waiter", "model-x", owner_id="key:waiter")
    events: list[tuple[float, dict]] = []

    async def on_event(event: dict) -> None:
        events.append((time.monotonic(), dict(event)))

    wait_task = asyncio.create_task(
        queue.wait_for_turn(waiter, heartbeat_interval_s=0.15, on_event=on_event)
    )
    churn_others: list[str] = []
    stop_churn = False

    async def churn() -> None:
        index = 0
        while not stop_churn:
            other = queue.submit(
                f"other-{index}", "model-x", owner_id=f"key:other-{index}"
            )
            churn_others.append(other)
            await asyncio.sleep(0.02)
            queue.cancel(other, reason="client_disconnected")
            await asyncio.sleep(0.02)
            index += 1

    churn_task = asyncio.create_task(churn())
    try:
        await asyncio.sleep(0.55)
        kinds = [event["type"] for _stamp, event in events]
        assert kinds[0] == "queue", kinds
        # The waiter's position/reason never changes while the others churn,
        # so only keepalive events can keep the client alive.
        assert kinds.count("queue") == 1, kinds
        keepalives = [
            stamp for stamp, event in events if event["type"] == "keepalive"
        ]
        assert len(keepalives) >= 3, events
        stamps = [stamp for stamp, _event in events]
        gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
        assert max(gaps) < 0.4, f"starved keepalive gaps: {gaps}"
        assert queue.get_request_status(waiter)["status"] == "queued"
        queue.finish(blocker)
        assert await asyncio.wait_for(wait_task, timeout=2.0) == waiter
        assert queue.get_request_status(waiter)["status"] == "running"
    finally:
        stop_churn = True
        churn_task.cancel()
        with suppress(asyncio.CancelledError):
            await churn_task
        if not wait_task.done():
            wait_task.cancel()
            with suppress(asyncio.CancelledError):
                await wait_task
        queue.finish(blocker)
        queue.finish(waiter)
        for other in churn_others:
            queue.cancel(other, reason="test_cleanup")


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


def test_queue_state_event_is_a_valid_openai_chunk_envelope_with_queue_fields():
    state = {
        "type": "queue",
        "request_id": "req-1",
        "position": 2,
        "reason": "slot_busy",
        "waiting_s": 1.5,
    }
    event = streaming.build_queue_state_sse_event(
        state, path="chat/completions", model="test-model", created=1700000000
    )
    assert event == (
        'data: {"id": "chatcmpl-req-1", "object": "chat.completion.chunk", '
        '"created": 1700000000, "model": "test-model", '
        '"choices": [{"index": 0, "delta": {}, "finish_reason": null}], '
        '"type": "queue", "request_id": "req-1", "position": 2, '
        '"reason": "slot_busy", "waiting_s": 1.5}\n\n'
    )
    assert not event.startswith(":")
    assert event.endswith("\n\n")
    payload = json.loads(event.removeprefix("data: ").strip())
    # SDK-style loops index choices[0]; the same single empty choice as the
    # keepalive keeps them from raising IndexError on a queue event.
    assert payload["id"].startswith("chatcmpl-")
    assert payload["object"] == "chat.completion.chunk"
    assert isinstance(payload["created"], int)
    assert payload["model"] == "test-model"
    assert payload["choices"] == [
        {"index": 0, "delta": {}, "finish_reason": None}
    ]
    assert set(payload) == {
        "id",
        "object",
        "created",
        "model",
        "choices",
        "type",
        "request_id",
        "position",
        "reason",
        "waiting_s",
    }
    assert payload["type"] == "queue"
    assert payload["request_id"] == "req-1"
    assert payload["position"] == 2
    assert payload["reason"] == "slot_busy"
    assert payload["waiting_s"] == 1.5


def test_queue_state_event_uses_text_completion_envelope_for_completions():
    event = streaming.build_queue_state_sse_event(
        {"type": "queue", "request_id": "r", "position": 1, "reason": "slot_busy", "waiting_s": 0.0},
        path="completions",
        model="m",
        created=1700000000,
    )
    payload = json.loads(event.removeprefix("data: ").strip())
    assert payload["id"] == "cmpl-r"
    assert payload["object"] == "text_completion"
    assert payload["choices"] == [{"text": "", "index": 0, "finish_reason": None}]


def test_queue_state_event_on_anthropic_is_typed_and_responses_is_suppressed():
    state = {
        "type": "queue",
        "request_id": "req-2",
        "position": 1,
        "reason": "slot_busy",
        "waiting_s": 0.0,
    }
    messages_event = streaming.build_queue_state_sse_event(
        state, path="messages", model="m", created=1700000000
    )
    assert messages_event == (
        'data: {"type": "queue", "request_id": "req-2", "position": 1, '
        '"reason": "slot_busy", "waiting_s": 0.0}\n\n'
    )
    assert "choices" not in json.loads(messages_event.removeprefix("data: ").strip())
    # A strict Responses stream parser rejects an unknown event type.
    assert streaming.build_queue_state_sse_event(
        state, path="responses", model="m", created=1700000000
    ) == ""


def test_queued_keepalive_events_are_valid_protocol_shaped_events():
    chat = streaming.build_queued_keepalive_sse_event(
        "chat/completions", request_id="req-a", model="test-model", created=1700000000
    )
    assert chat == (
        'data: {"id": "chatcmpl-req-a", "object": "chat.completion.chunk", '
        '"created": 1700000000, "model": "test-model", '
        '"choices": [{"index": 0, "delta": {}, "finish_reason": null}]}\n\n'
    )
    payload = json.loads(chat.removeprefix("data: ").strip())
    assert set(payload) == {"id", "object", "created", "model", "choices"}
    assert payload["id"].startswith("chatcmpl-")
    assert payload["object"] == "chat.completion.chunk"
    assert payload["created"] == 1700000000
    assert payload["model"] == "test-model"
    assert payload["choices"] == [{"index": 0, "delta": {}, "finish_reason": None}]

    completions = streaming.build_queued_keepalive_sse_event(
        "completions", request_id="req-b", model="m", created=1700000000
    )
    completion_payload = json.loads(completions.removeprefix("data: ").strip())
    assert completion_payload == {
        "id": "cmpl-req-b",
        "object": "text_completion",
        "created": 1700000000,
        "model": "m",
        "choices": [{"text": "", "index": 0, "finish_reason": None}],
    }

    messages = streaming.build_queued_keepalive_sse_event("messages")
    assert messages.startswith("event: ping\ndata: ")
    assert json.loads(messages.split("data: ", 1)[1].strip()) == {"type": "ping"}

    responses = streaming.build_queued_keepalive_sse_event(
        "responses", request_id="req-r", model="m", created=1700000000, sequence_number=3
    )
    assert responses == (
        "event: response.in_progress\ndata: "
        + json.dumps(
            {
                "type": "response.in_progress",
                "sequence_number": 3,
                "response": _expected_responses_object(
                    "resp_req-r", "m", 1700000000
                ),
            }
        )
        + "\n\n"
    )
    for event in (chat, completions, messages, responses):
        assert not event.startswith(":")
        assert event.endswith("\n\n")


def test_responses_error_event_is_a_valid_responses_stream_event():
    event = streaming.build_sse_error_event(
        "responses",
        message="queue_timeout",
        code="request_cancelled",
        sequence_number=4,
    )
    assert event == (
        "event: error\ndata: "
        + json.dumps(
            {
                "type": "error",
                "code": "request_cancelled",
                "message": "queue_timeout",
                "param": None,
                "sequence_number": 4,
            }
        )
        + "\n\n"
    )
    payload = json.loads(event.split("data: ", 1)[1].strip())
    assert set(payload) == {"type", "code", "message", "param", "sequence_number"}


async def test_responses_sink_suppresses_queue_event_and_emits_valid_keepalives():
    sink = streaming.QueueWaitEventSink(
        path="responses",
        heartbeat_interval_s=0.05,
        route="/v1/responses",
        client_id=CLIENT,
        model_name=MODEL,
    )
    sink.bind_request_id("req-r")
    await sink.emit(
        {"type": "queue", "request_id": "req-r", "position": 1, "reason": "slot_busy", "waiting_s": 0.0}
    )
    assert sink.waiting.is_set(), "the early-open signal must still fire"
    assert sink.queue_events_emitted == 0
    assert sink.events.qsize() == 0, "no unknown event type on a Responses stream"

    await sink.emit({"type": "keepalive"})
    await sink.emit({"type": "keepalive"})
    assert sink.events.qsize() == 2
    first = sink.events.get_nowait()
    second = sink.events.get_nowait()
    assert first.startswith("event: response.created\ndata: ")
    assert second.startswith("event: response.in_progress\ndata: ")
    assert sink.responses_created_emitted is True
    first_payload = json.loads(first.split("data: ", 1)[1].strip())
    second_payload = json.loads(second.split("data: ", 1)[1].strip())
    expected_response = _expected_responses_object("resp_req-r", MODEL, sink.created)
    assert expected_response["metadata"] == {}
    assert expected_response["temperature"] == 1.0
    assert expected_response["tools"] == []
    assert expected_response["parallel_tool_calls"] is True
    assert expected_response["text"] == {"format": {"type": "text"}}
    assert first_payload == {
        "type": "response.created",
        "sequence_number": 0,
        "response": expected_response,
    }
    assert second_payload["type"] == "response.in_progress"
    assert second_payload["sequence_number"] == 1
    assert second_payload["response"] == first_payload["response"]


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
        queue_event = sink.events.get_nowait()
        assert '"choices": [{"index": 0, "delta": {}, "finish_reason": null}]' in queue_event
        assert '"type": "queue"' in queue_event
        assert '"id": "chatcmpl-req-9"' in queue_event
        assert f'"model": "{MODEL}"' in queue_event

        await sink.emit({"type": "keepalive"})
        await sink.emit({"type": "keepalive"})
        assert sink.keepalives_emitted == 2
        assert sink.events.qsize() == 2
        keepalive = sink.events.get_nowait()
        assert '"object": "chat.completion.chunk"' in keepalive
        assert '"delta": {}, "finish_reason": null' in keepalive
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


async def test_stream_summary_reads_a_callable_pre_count_at_finally(caplog):
    """A relay's post-grant keepalives are counted when the summary is written."""
    caplog.set_level(logging.INFO, logger="Guardian")

    class _Response:
        def __init__(self):
            self.request = server.httpx.Request(
                "POST", "http://127.0.0.1:11440/v1/chat/completions"
            )

        async def aiter_lines(self):
            yield "data: one"

    counter = {"n": 1}
    async for _line in streaming.iter_sse_lines_with_watchdog(
        _Response(),
        streaming.StreamProgressWatchdog(base_timeout_s=60.0),
        request_id="req-callable",
        keepalives_pre_counted=lambda: counter["n"],
    ):
        counter["n"] = 4

    summaries = [r.getMessage() for r in caplog.records if "stream closed" in r.getMessage()]
    assert len(summaries) == 1
    assert "keepalives_emitted=4" in summaries[0], summaries[0]


async def test_stream_summary_survives_a_failing_pre_count_callable(caplog):
    """A broken diagnostics counter must never break the shared SSE iterator."""
    caplog.set_level(logging.INFO, logger="Guardian")

    class _Response:
        def __init__(self):
            self.request = server.httpx.Request(
                "POST", "http://127.0.0.1:11440/v1/chat/completions"
            )

        async def aiter_lines(self):
            yield "data: one"

    class _BadCount:
        def __int__(self):
            raise RuntimeError("bad int conversion")

    def boom():
        return _BadCount()

    lines = [
        line
        async for line in streaming.iter_sse_lines_with_watchdog(
            _Response(),
            streaming.StreamProgressWatchdog(base_timeout_s=60.0),
            request_id="req-bad-counter",
            keepalives_pre_counted=boom,
        )
    ]
    assert lines == ["data: one"]
    summaries = [r.getMessage() for r in caplog.records if "stream closed" in r.getMessage()]
    assert len(summaries) == 1
    assert "end_reason=upstream_done" in summaries[0]
    assert "keepalives_emitted=0" in summaries[0]


# ── Mid-generation silence (heartbeat after the first real upstream chunk) ──


async def test_midstream_silence_emits_openai_event_keepalives_and_comments(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    stall_gate = asyncio.Event()
    upstream = _StalledSSEStream(
        ['data: {"choices": [{"delta": {"reasoning_content": "thinking"}}]}'],
        stall_after=0,
        stall_event=stall_gate,
    )
    chunks: list[bytes] = []
    errors: list = []
    consumer = None
    with ExitStack() as stack:
        for cm in _patches(
            queue,
            None,
            heartbeat=0.06,
            backend=partial(_BackendClient, response=upstream),
            real_iterator=True,
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)
            consumer = _start_consumer(response, chunks, errors=errors)
            assert await _wait_until(
                lambda: sum(
                    1 for c in chunks if KEEPALIVE_MARKER in c
                ) >= 2,
                timeout=4.0,
            ), b"".join(chunks)
            first_real = next(
                i for i, c in enumerate(chunks) if b'"reasoning_content": "thinking"' in c
            )
            keepalive_chunks = [
                c for c in chunks[first_real + 1 :] if KEEPALIVE_MARKER in c
            ]
            assert len(keepalive_chunks) >= 2, chunks
            for chunk in keepalive_chunks:
                assert chunk.startswith(b"data: "), chunk
                payload = json.loads(chunk.removeprefix(b"data: ").strip())
                assert payload["id"].startswith("chatcmpl-")
                assert payload["object"] == "chat.completion.chunk"
                assert isinstance(payload["created"], int)
                assert payload["model"] == MODEL
                assert payload["choices"] == [
                    {"index": 0, "delta": {}, "finish_reason": None}
                ]
            comments = [
                c for c in chunks[first_real + 1 :] if c.startswith(b": guardian-keepalive")
            ]
            assert len(comments) >= 2, "comment heartbeat for intermediaries must remain"
            stall_gate.set()
            await asyncio.wait_for(consumer, timeout=4.0)
            assert not errors, errors
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert any("end_reason=upstream_done" in s for s in summaries), summaries
        finally:
            stall_gate.set()
            if consumer is not None and not consumer.done():
                consumer.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await consumer
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])


async def test_midstream_silence_emits_responses_event_keepalives():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True, path="/v1/responses")
    stall_gate = asyncio.Event()
    upstream = _StalledSSEStream(
        ['data: {"type": "response.output_text.delta", "delta": "hi"}'],
        stall_after=0,
        stall_event=stall_gate,
    )
    chunks: list[bytes] = []
    errors: list = []
    consumer = None
    with ExitStack() as stack:
        for cm in _patches(
            queue,
            None,
            heartbeat=0.06,
            backend=partial(_BackendClient, response=upstream),
            real_iterator=True,
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("responses", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)
            consumer = _start_consumer(response, chunks, errors=errors)
            assert await _wait_until(
                lambda: b"".join(chunks).count(b"event: response.in_progress") >= 2,
                timeout=4.0,
            ), b"".join(chunks)
            text = b"".join(chunks).decode("utf-8")
            keepalive_frames = []
            for frame in text.split("\n\n"):
                if "event: response.in_progress" not in frame:
                    continue
                data_lines = [
                    line.removeprefix("data: ")
                    for line in frame.splitlines()
                    if line.startswith("data: ")
                ]
                assert data_lines, frame
                keepalive_frames.append(json.loads(data_lines[-1]))
            assert len(keepalive_frames) >= 2, text
            # The upstream event and the injected keepalives share one
            # monotonic sequence_number space.
            all_event_frames = []
            for frame in text.split("\n\n"):
                data_lines = [
                    line.removeprefix("data: ")
                    for line in frame.splitlines()
                    if line.startswith("data: ")
                ]
                for data_line in data_lines:
                    try:
                        payload = json.loads(data_line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(payload, dict) and str(payload.get("type", "")).startswith(
                        "response."
                    ):
                        all_event_frames.append(payload)
            assert [f["sequence_number"] for f in all_event_frames] == list(
                range(len(all_event_frames))
            ), all_event_frames
            assert len(all_event_frames) > len(keepalive_frames)
            for payload in keepalive_frames:
                assert payload["type"] == "response.in_progress"
                assert payload["response"]["object"] == "response"
                assert payload["response"]["status"] == "in_progress"
                assert payload["response"]["model"] == MODEL
                assert payload["response"]["output"] == []
                assert payload["response"]["metadata"] == {}
                assert payload["response"]["temperature"] == 1.0
                assert payload["response"]["tools"] == []
                assert payload["response"]["parallel_tool_calls"] is True
                assert payload["response"]["text"] == {"format": {"type": "text"}}
            assert ": guardian-keepalive" in text
            stall_gate.set()
            await asyncio.wait_for(consumer, timeout=4.0)
            assert not errors, errors
        finally:
            stall_gate.set()
            if consumer is not None and not consumer.done():
                consumer.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await consumer
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])


async def test_midstream_silence_emits_anthropic_ping_keepalives():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True, path="/v1/messages")
    stall_gate = asyncio.Event()
    upstream = _StalledSSEStream(
        ['data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}}'],
        stall_after=0,
        stall_event=stall_gate,
    )
    chunks: list[bytes] = []
    errors: list = []
    consumer = None
    with ExitStack() as stack:
        for cm in _patches(
            queue,
            None,
            heartbeat=0.06,
            backend=partial(_BackendClient, response=upstream),
            real_iterator=True,
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("messages", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)
            consumer = _start_consumer(response, chunks, errors=errors)
            assert await _wait_until(
                lambda: b"".join(chunks).count(b"event: ping") >= 2, timeout=4.0
            ), b"".join(chunks)
            text = b"".join(chunks).decode("utf-8")
            pings = []
            for frame in text.split("\n\n"):
                if "event: ping" not in frame:
                    continue
                data_lines = [
                    line.removeprefix("data: ")
                    for line in frame.splitlines()
                    if line.startswith("data: ")
                ]
                assert data_lines, frame
                payload = json.loads(data_lines[-1])
                assert payload == {"type": "ping"}
                pings.append(payload)
            assert len(pings) >= 2, text
            stall_gate.set()
            await asyncio.wait_for(consumer, timeout=4.0)
            assert not errors, errors
        finally:
            stall_gate.set()
            if consumer is not None and not consumer.done():
                consumer.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await consumer
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])


async def test_normal_upstream_stream_injects_no_silence_keepalives(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    upstream = _StalledSSEStream(SSE_LINES)
    chunks: list[bytes] = []
    errors: list = []
    with ExitStack() as stack:
        for cm in _patches(
            queue,
            None,
            heartbeat=0.08,
            backend=partial(_BackendClient, response=upstream),
            real_iterator=True,
        ):
            stack.enter_context(cm)
        response = await asyncio.wait_for(
            server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
            timeout=3.0,
        )
        assert isinstance(response, StreamingResponse)
        consumer = _start_consumer(response, chunks, errors=errors)
        await asyncio.wait_for(consumer, timeout=4.0)
    assert not errors, errors
    joined = b"".join(chunks)
    assert b'"content": "hi"' in joined
    assert b"guardian-keepalive" not in joined, joined
    assert KEEPALIVE_MARKER not in joined, joined
    summaries = [
        record.getMessage()
        for record in caplog.records
        if "stream closed" in record.getMessage()
    ]
    assert any("end_reason=upstream_done" in s for s in summaries), summaries


async def test_pre_first_chunk_close_logs_one_summary_with_queue_counts(caplog):
    """A queued relay closed before the first inner chunk must still log its summary."""
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    upstream = _SilentSSEStream()
    upstream_sent = asyncio.Event()
    backend = partial(
        _BackendClient, response=upstream, on_send=upstream_sent.set
    )
    baseline_active = server.model_manager.active_requests
    iterator = None
    with ExitStack() as stack:
        for cm in _patches(
            queue,
            None,
            heartbeat=5.0,
            backend=backend,
            real_iterator=True,
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            iterator = response.body_iterator
            first_chunk = await asyncio.wait_for(iterator.__anext__(), timeout=3.0)
            assert QUEUE_EVENT_MARKER in first_chunk, first_chunk
            queue.finish(blocker)
            assert await _wait_until(upstream_sent.is_set)
            assert await _wait_until(lambda: queue.waiting_count == 0)
            await asyncio.sleep(0.05)
            # The relay has obtained the inner StreamingResponse and is waiting
            # for its first chunk; no chunk has been pulled yet.
            await iterator.aclose()
            iterator = None
            assert await _wait_until(lambda: queue.active_count == 0), queue.get_status()
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            summary = summaries[0]
            assert "end_reason=client_disconnect" in summary, summary
            assert "keepalives_emitted=" in summary, summary
            assert "queue_events_emitted=1" in summary, summary
            assert server.model_manager.active_requests == baseline_active
        finally:
            upstream.release.set()
            if iterator is not None:
                with suppress(BaseException):
                    await iterator.aclose()
            queue.finish(blocker)
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])


async def test_cancel_while_continuation_sits_in_cleanup_finally_releases_slot(caplog):
    """Cancellation inside the local cleanup finally must not leak the slot/queue."""
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    baseline_active = server.model_manager.active_requests
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()
    stop_calls = 0
    original_stop = gw_routing._stop_background_task

    async def blocked_stop(task):
        nonlocal stop_calls
        stop_calls += 1
        if stop_calls == 1:
            stop_entered.set()
            await release_stop.wait()
        else:
            await original_stop(task)

    iterator = None
    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured)):
            stack.enter_context(cm)
        stack.enter_context(patch.object(gw_routing, "_stop_background_task", blocked_stop))
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            iterator = response.body_iterator
            first_chunk = await asyncio.wait_for(iterator.__anext__(), timeout=3.0)
            assert QUEUE_EVENT_MARKER in first_chunk, first_chunk

            # The continuation acquires the slot, constructs the inner response
            # and sits in _serve_local_inference's finally cleanup.
            queue.finish(blocker)
            assert await _wait_until(stop_entered.is_set)
            assert await _wait_until(lambda: queue.waiting_count == 0)
            assert queue.active_count == 1
            assert server.model_manager.active_requests == baseline_active + 1

            # Client disconnect -> relay _abort cancels the continuation while it
            # is inside that finally await.
            await iterator.aclose()
            iterator = None

            assert await _wait_until(
                lambda: queue.active_count == 0 and queue.waiting_count == 0
            ), queue.get_status()
            assert server.model_manager.active_requests == baseline_active, (
                "engine slot leaked after cancellation inside cleanup finally: "
                f"active_requests={server.model_manager.active_requests}"
            )
            status = queue.get_status(client_id=CLIENT)
            assert status["your_status"] in ("completed", "cancelled"), status
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert "end_reason=client_disconnect" in summaries[0], summaries[0]
        finally:
            release_stop.set()
            if iterator is not None:
                with suppress(BaseException):
                    await iterator.aclose()
            queue.finish(blocker)
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])


async def test_cleanup_error_does_not_drop_built_stream_response(caplog):
    """A failing stop_background_task must not lose the built response or its slot."""
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    upstream_sent = asyncio.Event()
    backend = partial(_BackendClient, response=_UpstreamStream(), on_send=upstream_sent.set)
    baseline_active = server.model_manager.active_requests
    stop_calls = 0
    original_stop = gw_routing._stop_background_task

    async def failing_stop(task):
        nonlocal stop_calls
        stop_calls += 1
        if stop_calls == 1:
            raise RuntimeError("stop failed")
        await original_stop(task)

    iterator = None
    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), backend=backend):
            stack.enter_context(cm)
        stack.enter_context(patch.object(gw_routing, "_stop_background_task", failing_stop))
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            iterator = response.body_iterator
            first_chunk = await asyncio.wait_for(iterator.__anext__(), timeout=3.0)
            assert QUEUE_EVENT_MARKER in first_chunk, first_chunk
            queue.finish(blocker)
            assert await _wait_until(upstream_sent.is_set)
            assert await _wait_until(lambda: queue.waiting_count == 0)
            await asyncio.sleep(0.05)
            assert queue.active_count == 1
            assert server.model_manager.active_requests == baseline_active + 1
            await iterator.aclose()
            iterator = None
            assert await _wait_until(
                lambda: queue.active_count == 0 and queue.waiting_count == 0
            ), queue.get_status()
            assert server.model_manager.active_requests == baseline_active
            warnings = [
                record.getMessage()
                for record in caplog.records
                if "Local inference cleanup failed" in record.getMessage()
            ]
            assert len(warnings) == 1, warnings
            assert "stop failed" in warnings[0], warnings[0]
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert "end_reason=client_disconnect" in summaries[0], summaries[0]
        finally:
            if iterator is not None:
                with suppress(BaseException):
                    await iterator.aclose()
            queue.finish(blocker)
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])


# ── Integration: real route, real queue, fake backend ─────────────────


def _sse_factory(lines, captured: dict, *, on_start=None):
    async def generator(response, watchdog, **kwargs):
        captured["kwargs"] = kwargs
        if on_start is not None:
            on_start()
        for line in lines:
            yield line

    return generator


class _StalledSSEStream(_UpstreamStream):
    """Real-shaped upstream response for testing the real watchdog iterator."""

    def __init__(self, lines, *, stall_after=None, stall_event=None) -> None:
        super().__init__()
        self.request = server.httpx.Request(
            "POST", "http://127.0.0.1:11440/v1/chat/completions"
        )
        self._lines = list(lines)
        self._stall_after = stall_after
        self._stall_event = stall_event

    async def aiter_lines(self):
        for index, line in enumerate(self._lines):
            yield line
            if self._stall_event is not None and index == self._stall_after:
                await self._stall_event.wait()


class _SilentSSEStream(_UpstreamStream):
    """An upstream that sends headers then stays silent until released."""

    def __init__(self) -> None:
        super().__init__()
        self.request = server.httpx.Request(
            "POST", "http://127.0.0.1:11440/v1/chat/completions"
        )
        self.release = asyncio.Event()

    async def aiter_lines(self):
        await self.release.wait()
        yield "data: never"


def _patches(
    queue,
    sse_factory,
    *,
    heartbeat: float = 0.05,
    get_current_model=None,
    preflight=None,
    image_inputs: bool = False,
    run_operation=None,
    ensure_backend=None,
    backend=None,
    real_iterator: bool = False,
):
    def noop(*args, **kwargs):
        return None

    patches = [
        patch.object(gw_routing, "_model_manager", server.model_manager),
        patch.object(
            server.model_manager,
            "get_current_model",
            get_current_model if get_current_model is not None else AsyncMock(return_value=MODEL),
        ),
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
        patch.object(
            gw_routing, "_messages_contain_image_input", lambda messages: image_inputs
        ),
        patch.object(gw_routing, "_desired_runtime_vision_enabled", lambda *a, **k: False),
        patch.object(
            gw_routing,
            "_preflight_multimodal_request",
            preflight if preflight is not None else AsyncMock(return_value=None),
        ),
        patch.object(gw_routing, "_get_model_timeout", lambda model: 5.0),
        patch.object(gw_routing, "_record_usage_from_payload", noop),
        patch.object(gw_routing, "_record_request_token_usage", noop),
        patch.object(gw_routing, "_close_on_request_cancel", lambda *a, **k: asyncio.sleep(3600)),
        patch.object(gw_routing, "_dispatch_capture_stream_completed", noop),
        patch.object(gw_routing, "_dispatch_capture_request_cancelled", noop),
        patch.object(gw_routing, "_dispatch_capture_request_failed", noop),
        patch.object(gw_routing, "_reset_startup_check_status", lambda **kwargs: 1),
        # Real queue wait: the real helper attaches the sink and emits wait events.
        patch.object(gw_routing, "_begin_queued_request", queue_helpers.begin_queued_request),
        patch.object(gw_routing, "_inference_queue", queue),
        patch.object(gw_routing, "_set_request_usage_metadata", noop),
        patch.object(gw_routing, "_update_live_request_usage", noop),
        patch.object(gw_routing, "_finish_live_request_usage", noop),
        patch.object(gw_routing, "_stream_heartbeat_interval_s", heartbeat),
        patch.object(queue_helpers, "_inference_queue", queue),
        patch.object(queue_helpers, "_update_live_request_usage", noop),
        patch(
            "httpx.AsyncClient",
            backend if backend is not None else partial(_BackendClient, response=_UpstreamStream()),
        ),
    ]
    if not real_iterator:
        patches.append(patch.object(gw_routing, "_iter_sse_lines_with_watchdog", sse_factory))
    if run_operation is not None:
        patches.append(patch.object(gw_routing, "_run_guardian_operation", run_operation))
    if ensure_backend is not None:
        patches.append(
            patch.object(gw_routing._caretaker_runtime, "ensure_backend", ensure_backend)
        )
    return tuple(patches)


async def _wait_until(predicate, *, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return False


async def _collect(response) -> list[bytes]:
    chunks: list[bytes] = []
    async for chunk in response.body_iterator:
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
    return chunks


def _start_consumer(response, chunks: list[bytes], stamps: list[float] | None = None, errors: list | None = None):
    async def consume():
        try:
            async for chunk in response.body_iterator:
                data = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
                chunks.append(data)
                if stamps is not None:
                    stamps.append(time.monotonic())
        except BaseException as exc:  # pragma: no cover - surfaced by assertions
            if errors is not None:
                errors.append(exc)
            else:
                raise

    return asyncio.create_task(consume())


async def test_queued_streaming_request_emits_queue_state_and_keepalives_until_running():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    chunks: list[bytes] = []
    stamps: list[float] = []
    errors: list = []

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured)):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)
            assert response.status_code == 200
            assert response.headers.get("content-type", "").startswith("text/event-stream")

            consumer = _start_consumer(response, chunks, stamps, errors)
            try:
                queued_ready = await _wait_until(
                    lambda: not consumer.done()
                    and any(QUEUE_EVENT_MARKER in chunk for chunk in chunks)
                    and len(
                        [
                            c
                            for c in chunks
                            if KEEPALIVE_MARKER in c and QUEUE_EVENT_MARKER not in c
                        ]
                    )
                    >= 2
                )
                assert queued_ready, (
                    f"queued client saw no queue-state+keepalive events: {chunks!r}"
                )
                assert queue.waiting_count == 1
                assert queue.active_count == 1  # the blocker still owns the slot

                queue_chunks = [c for c in chunks if QUEUE_EVENT_MARKER in c]
                keepalive_chunks = [
                    c
                    for c in chunks
                    if KEEPALIVE_MARKER in c and QUEUE_EVENT_MARKER not in c
                ]
                assert queue_chunks and keepalive_chunks
                first_payload = json.loads(
                    queue_chunks[0].decode("utf-8").removeprefix("data: ").strip()
                )
                assert first_payload["id"].startswith("chatcmpl-")
                assert first_payload["object"] == "chat.completion.chunk"
                assert first_payload["choices"] == [
                    {"index": 0, "delta": {}, "finish_reason": None}
                ]
                assert first_payload["type"] == "queue"
                assert first_payload["position"] == 1
                assert first_payload["reason"] == "slot_busy"
                assert first_payload["request_id"]
                assert first_payload["waiting_s"] >= 0.0

                gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
                assert gaps and max(gaps) < 0.5, f"silent gap while queued: {gaps}"

                # The wait ends when the slot is granted; then the real stream runs.
                queue.finish(blocker)
                await asyncio.wait_for(consumer, timeout=5.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer

            assert not errors, errors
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
            pre_counted = captured["kwargs"]["keepalives_pre_counted"]
            pre_count = pre_counted() if callable(pre_counted) else pre_counted
            assert pre_count >= 2
            assert queue.active_count == 0
            assert queue.waiting_count == 0
        finally:
            queue.finish(blocker)


async def test_keepalives_continue_after_slot_grant_until_first_upstream_line():
    """The idle timeout also covers the slow model-load / upstream-connect window."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    chunks: list[bytes] = []
    stamps: list[float] = []
    errors: list = []

    calls = 0
    post_grant_gate = asyncio.Event()
    first_byte_gate = asyncio.Event()

    async def slow_current_model():
        nonlocal calls
        calls += 1
        if calls >= 2:
            await post_grant_gate.wait()
        return MODEL

    async def slow_first_line(response, watchdog, **kwargs):
        captured["kwargs"] = kwargs
        await first_byte_gate.wait()
        for line in SSE_LINES:
            yield line

    with ExitStack() as stack:
        for cm in _patches(queue, slow_first_line, get_current_model=slow_current_model):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            consumer = _start_consumer(response, chunks, stamps, errors)
            try:
                assert await _wait_until(
                    lambda: any(QUEUE_EVENT_MARKER in chunk for chunk in chunks)
                )
                queue.finish(blocker)
                assert await _wait_until(lambda: queue.active_count == 1)
                assert await _wait_until(lambda: queue.waiting_count == 0)

                # Phase A: slot granted, but model setup is still blocked.
                at_grant = len(chunks)
                assert await _wait_until(lambda: len(chunks) >= at_grant + 2)
                phase_a = chunks[at_grant:]
                assert phase_a and all(KEEPALIVE_MARKER in c for c in phase_a), phase_a
                assert all(QUEUE_EVENT_MARKER not in c for c in phase_a), phase_a

                post_grant_gate.set()

                # Phase B: upstream generator blocked before its first real line.
                at_upstream_gate = len(chunks)
                assert await _wait_until(lambda: len(chunks) >= at_upstream_gate + 2)
                phase_b = chunks[at_upstream_gate:]
                assert phase_b and all(KEEPALIVE_MARKER in c for c in phase_b), phase_b
                assert all(QUEUE_EVENT_MARKER not in c for c in phase_b), phase_b
                assert not any(b'"content": "hi"' in c for c in chunks)

                first_byte_gate.set()
                await asyncio.wait_for(consumer, timeout=5.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer

            assert not errors, errors
            first_upstream = next(
                index for index, chunk in enumerate(chunks) if b'"content": "hi"' in chunk
            )
            assert all(
                QUEUE_EVENT_MARKER not in chunk and KEEPALIVE_MARKER not in chunk
                for chunk in chunks[first_upstream:]
            ), chunks[first_upstream:]
            # Both slow windows stayed alive within the heartbeat interval.
            gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
            assert gaps and max(gaps) < 0.5, f"silent gap after slot grant: {gaps}"
            assert queue.active_count == 0
            assert queue.waiting_count == 0
        finally:
            post_grant_gate.set()
            first_byte_gate.set()
            queue.finish(blocker)


async def test_responses_stream_queued_wait_emits_only_valid_responses_events():
    """Strict Responses parsers must never see the queue event or a bare keepalive."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True, path="/v1/responses")
    captured: dict = {}
    chunks: list[bytes] = []
    errors: list = []

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured)):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("responses", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)
            consumer = _start_consumer(response, chunks, errors=errors)
            try:
                assert await _wait_until(lambda: len(chunks) >= 2)
                queued_chunks = [c for c in chunks if b'"content"' not in c]
                assert queued_chunks, chunks
                assert all(b'"type": "queue"' not in c for c in chunks), chunks
                assert queued_chunks[0].startswith(b"event: response.created\ndata: ")
                assert all(
                    c.startswith(b"event: response.in_progress\ndata: ")
                    for c in queued_chunks[1:]
                ), queued_chunks
                parsed = [
                    json.loads(c.split(b"data: ", 1)[1].strip()) for c in queued_chunks
                ]
                request_id = response.headers.get("x-request-id")
                assert request_id
                canonical_id = f"resp_{request_id}"
                for sequence, payload in enumerate(parsed):
                    assert payload["type"] == (
                        "response.created" if sequence == 0 else "response.in_progress"
                    )
                    assert payload["sequence_number"] == sequence
                    assert payload["response"]["object"] == "response"
                    assert payload["response"]["status"] == "in_progress"
                    assert payload["response"]["model"] == MODEL
                    assert payload["response"]["id"] == canonical_id
                    assert payload["response"]["output"] == []

                queue.finish(blocker)
                await asyncio.wait_for(consumer, timeout=5.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer

            assert not errors, errors
            first_upstream = next(
                index
                for index, chunk in enumerate(chunks)
                if b'"content": "hi"' in chunk or b"data: [DONE]" in chunk
            )
            assert all(
                b"event: response.in_progress" not in chunk
                for chunk in chunks[first_upstream:]
            ), chunks[first_upstream:]
        finally:
            queue.finish(blocker)
    assert queue.active_count == 0
    assert queue.waiting_count == 0


async def test_responses_stream_late_failure_emits_valid_responses_error_event(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=0.12, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True, path="/v1/responses")
    captured: dict = {}

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), heartbeat=0.04):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("responses", request, client_id=CLIENT),
                timeout=3.0,
            )
            chunks = await asyncio.wait_for(_collect(response), timeout=5.0)
            joined = b"".join(chunks)
            assert b'"type": "queue"' not in joined, chunks
            error_chunks = [c for c in chunks if c.startswith(b"event: error\ndata: ")]
            assert len(error_chunks) == 1, chunks
            keepalive_payloads = [
                json.loads(c.split(b"data: ", 1)[1].strip())
                for c in chunks
                if c.startswith(b"event: response.created\ndata: ")
                or c.startswith(b"event: response.in_progress\ndata: ")
            ]
            assert keepalive_payloads, chunks
            assert keepalive_payloads[0]["type"] == "response.created"
            assert all(p["type"] == "response.in_progress" for p in keepalive_payloads[1:])
            assert [p["sequence_number"] for p in keepalive_payloads] == list(
                range(len(keepalive_payloads))
            )
            error_payload = json.loads(
                error_chunks[0].split(b"data: ", 1)[1].strip()
            )
            assert error_payload == {
                "type": "error",
                "code": "request_cancelled",
                "message": "queue_timeout",
                "param": None,
                "sequence_number": len(keepalive_payloads),
            }
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert "end_reason=cancelled" in summaries[0], summaries[0]
        finally:
            queue.finish(blocker)
    assert queue.waiting_count == 0


async def test_responses_upstream_events_are_renumbered_and_reid_after_injected_events():
    """Upstream numbering from 0 and its own ids must not collide with injected events."""
    numbered_lines = [
        "event: response.created",
        'data: {"type": "response.created", "sequence_number": 0, "response": {"id": "resp_up", "object": "response", "status": "in_progress", "model": "upstream-model", "output": [], "error": null, "usage": null}}',
        "",
        "event: response.output_text.delta",
        'data: {"type": "response.output_text.delta", "sequence_number": 1, "item_id": "msg_resp_up_1", "output_index": 0, "content_index": 0, "delta": "hi"}',
        "",
        "event: response.completed",
        'data: {"type": "response.completed", "sequence_number": 2, "response": {"id": "resp_up", "object": "response", "status": "completed", "model": "upstream-model", "output": [{"type": "message", "id": "msg_resp_up_1", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": "hi", "annotations": []}]}, {"type": "function_call", "id": "fc_resp_up_2", "call_id": "call_resp_up_2", "name": "f", "arguments": "{}", "status": "completed"}], "error": null, "usage": null}}',
        "",
    ]
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True, path="/v1/responses")
    captured: dict = {}
    chunks: list[bytes] = []
    with ExitStack() as stack:
        for cm in _patches(
            queue, _sse_factory(numbered_lines, captured), heartbeat=0.05
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("responses", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)
            request_id = response.headers.get("x-request-id")
            assert request_id
            canonical_id = f"resp_{request_id}"
            iterator = response.body_iterator
            while not any(b"response.in_progress" in c for c in chunks):
                chunk = await asyncio.wait_for(iterator.__anext__(), timeout=3.0)
                chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode())
            # Injected created + in_progress exist before the upstream stream
            # (which numbers from 0 and uses its own response/item ids) begins.
            queue.finish(blocker)
            async for chunk in iterator:
                chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode())
            text = b"".join(chunks).decode("utf-8")
            frames = [frame for frame in text.split("\n\n") if frame.strip()]
            # No orphan event name: every client-visible event frame that
            # carries an `event:` line also carries its data line.
            for frame in frames:
                if any(line.startswith("event: ") for line in frame.splitlines()):
                    assert any(
                        line.startswith("data: ") for line in frame.splitlines()
                    ), frame
            events = []
            for frame in frames:
                data_lines = [
                    line.removeprefix("data: ")
                    for line in frame.splitlines()
                    if line.startswith("data: ")
                ]
                for data_line in data_lines:
                    try:
                        payload = json.loads(data_line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(payload, dict) and str(
                        payload.get("type", "")
                    ).startswith("response."):
                        events.append(payload)
            assert len(events) >= 4, events
            assert events[0]["type"] == "response.created", events
            assert [e["sequence_number"] for e in events] == list(range(len(events))), events
            assert len({e["sequence_number"] for e in events}) == len(events)
            created_events = [e for e in events if e["type"] == "response.created"]
            assert len(created_events) == 1
            assert created_events[0] is events[0]
            # Every response id, output item id, call id and embedded item_id
            # now agrees with the injected keepalive's canonical id.
            for event in events:
                if isinstance(event.get("response"), dict):
                    assert event["response"]["id"] == canonical_id, event
                if "item_id" in event:
                    assert event["item_id"] == f"msg_{canonical_id}_1", event
            assert "resp_up" not in text, text
            completed = [e for e in events if e["type"] == "response.completed"]
            assert len(completed) == 1
            output = completed[0]["response"]["output"]
            assert [item["id"] for item in output] == [
                f"msg_{canonical_id}_1",
                f"fc_{canonical_id}_2",
            ]
            assert output[1]["call_id"] == f"call_{canonical_id}_2"
        finally:
            queue.finish(blocker)
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])


async def test_slow_upstream_delivers_each_event_before_the_next_is_produced():
    """The ticket's instrument: each SSE event reaches the client before the next exists."""
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    captured: dict = {}
    lines = [
        'data: {"choices": [{"delta": {"content": "one"}}]}',
        'data: {"choices": [{"delta": {"content": "two"}}]}',
        'data: {"choices": [{"delta": {"content": "three"}}]}',
        "data: [DONE]",
    ]
    markers = [
        b'"content": "one"',
        b'"content": "two"',
        b'"content": "three"',
        b"[DONE]",
    ]
    seen = {index: asyncio.Event() for index in range(len(lines))}
    produced: list[int] = []

    async def slow_upstream(response, watchdog, **kwargs):
        captured["kwargs"] = kwargs
        for index, line in enumerate(lines):
            produced.append(index)
            yield line
            if index + 1 < len(lines):
                # The next event cannot be produced until the client saw this one.
                await asyncio.wait_for(seen[index].wait(), timeout=2.0)

    chunks: list[bytes] = []
    errors: list = []

    async def consume(response):
        try:
            async for chunk in response.body_iterator:
                data = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
                chunks.append(data)
                for index, marker in enumerate(markers):
                    if marker in data:
                        seen[index].set()
        except BaseException as exc:  # pragma: no cover - surfaced by assertions
            errors.append(exc)

    with ExitStack() as stack:
        for cm in _patches(queue, slow_upstream):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)
            consumer = asyncio.create_task(consume(response))
            try:
                await asyncio.wait_for(consumer, timeout=8.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer
        finally:
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])

    assert not errors, errors
    assert produced == [0, 1, 2, 3], produced
    joined = b"".join(chunks)
    for marker in markers:
        assert marker in joined, chunks
    assert queue.active_count == 0
    assert queue.waiting_count == 0


async def test_real_sse_iterator_delivers_each_line_before_the_next_is_read():
    """Same instrument against the real pump/watchdog iterator (no route stub)."""
    lines = [
        'data: {"choices": [{"delta": {"content": "one"}}]}',
        'data: {"choices": [{"delta": {"content": "two"}}]}',
        'data: {"choices": [{"delta": {"content": "three"}}]}',
        "data: [DONE]",
    ]
    markers = [
        b'"content": "one"',
        b'"content": "two"',
        b'"content": "three"',
        b"[DONE]",
    ]
    gates = [asyncio.Event() for _ in lines]
    produced: list[int] = []

    async def aiter_lines():
        for index, line in enumerate(lines):
            produced.append(index)
            yield line
            if index + 1 < len(lines):
                await asyncio.wait_for(gates[index].wait(), timeout=2.0)

    response = SimpleNamespace(
        request=server.httpx.Request("POST", "http://127.0.0.1:11440/v1/chat/completions"),
        aiter_lines=aiter_lines,
    )
    iterator = streaming.iter_sse_lines_with_watchdog(
        response,
        streaming.StreamProgressWatchdog(base_timeout_s=60.0),
        request_id="slow-real",
        heartbeat_interval_s=5.0,
    )
    collected: list[str] = []
    try:
        async for line in iterator:
            collected.append(line)
            for index, marker in enumerate(markers):
                if marker in line.encode("utf-8"):
                    # The next line cannot have been read before this one reached us.
                    assert produced == list(range(index + 1)), (produced, index, line)
                    gates[index].set()
    finally:
        await iterator.aclose()

    assert collected == lines
    assert produced == list(range(len(lines)))


async def test_immediate_slot_keeps_the_original_stream_without_queue_events():
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    request = _request(stream=True)
    captured: dict = {}

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured)):
            stack.enter_context(cm)
        response = await asyncio.wait_for(
            server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
            timeout=3.0,
        )
        assert isinstance(response, StreamingResponse)
        chunks = await asyncio.wait_for(_collect(response), timeout=3.0)

    payload = b"".join(chunks)
    assert b'"content": "hi"' in payload
    assert QUEUE_EVENT_MARKER not in payload
    assert KEEPALIVE_MARKER not in payload
    assert captured["kwargs"]["heartbeat_interval_s"] == 0.05
    pre_counted = captured["kwargs"]["keepalives_pre_counted"]
    assert (pre_counted() if callable(pre_counted) else pre_counted) == 0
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
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured)):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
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
                await asyncio.wait_for(response(_scope(), receive, send), timeout=3.0)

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


# ── Early relay exit after the continuation finished ──────────────────


async def test_early_relay_exit_at_phase1_yield_releases_inner_response(caplog):
    """Client gone before the first inner chunk: the inner stream must still close.

    Regression for the blocking leak: the relay obtained (or can obtain) the real
    response but never closes it; ``aclose()`` on an unstarted async generator runs
    no ``finally``, so the engine slot and queue entry stayed held forever.
    """
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    upstream_sent = asyncio.Event()
    backend = partial(
        _BackendClient, response=_UpstreamStream(), on_send=upstream_sent.set
    )
    baseline_active = server.model_manager.active_requests
    iterator = None

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), backend=backend):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            iterator = response.body_iterator
            first_chunk = await asyncio.wait_for(iterator.__anext__(), timeout=3.0)
            assert QUEUE_EVENT_MARKER in first_chunk, first_chunk

            # Slot granted and the continuation completes while the relay is
            # parked at the Phase-1 queue-event yield.
            queue.finish(blocker)
            assert await _wait_until(upstream_sent.is_set)
            assert await _wait_until(lambda: queue.waiting_count == 0)
            await asyncio.sleep(0.05)
            assert queue.active_count == 1
            assert server.model_manager.active_requests == baseline_active + 1

            # Client disconnects before any inner chunk is pulled.
            await iterator.aclose()
            iterator = None

            assert await _wait_until(
                lambda: queue.active_count == 0 and queue.waiting_count == 0
            ), queue.get_status()
            assert server.model_manager.active_requests == baseline_active, (
                "engine slot leaked after early relay exit: "
                f"active_requests={server.model_manager.active_requests}"
            )
            status = queue.get_status(client_id=CLIENT)
            assert status["your_status"] in ("completed", "cancelled"), status
        finally:
            if iterator is not None:
                with suppress(BaseException):
                    await iterator.aclose()
            queue.finish(blocker)
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])
    summaries = [
        record.getMessage()
        for record in caplog.records
        if "stream closed" in record.getMessage()
    ]
    assert len(summaries) == 1, summaries
    assert "end_reason=client_disconnect" in summaries[0], summaries[0]
    assert "queue_events_emitted=1" in summaries[0], summaries[0]
    assert "keepalives_emitted=" in summaries[0], summaries[0]


async def test_early_response_closed_before_body_starts_releases_inner_response(caplog):
    """Early response returned, body never pulled, client gone: capacity must not leak."""
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    upstream_sent = asyncio.Event()
    backend = partial(
        _BackendClient, response=_UpstreamStream(), on_send=upstream_sent.set
    )
    baseline_active = server.model_manager.active_requests

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), backend=backend):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            assert isinstance(response, StreamingResponse)

            # Slot granted and the continuation completes before the body starts.
            queue.finish(blocker)
            assert await _wait_until(upstream_sent.is_set)
            assert await _wait_until(lambda: queue.waiting_count == 0)
            await asyncio.sleep(0.05)
            assert queue.active_count == 1
            assert server.model_manager.active_requests == baseline_active + 1

            # The ASGI call ends before the first body chunk: OwnedStreamingResponse
            # runs its close path on the unstarted relay generator.
            await response._close_body(499)

            assert await _wait_until(
                lambda: queue.active_count == 0 and queue.waiting_count == 0
            ), queue.get_status()
            assert server.model_manager.active_requests == baseline_active, (
                "engine slot leaked after closing an unstarted early response: "
                f"active_requests={server.model_manager.active_requests}"
            )
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert any("end_reason=client_disconnect" in s for s in summaries), summaries
        finally:
            queue.finish(blocker)
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])
    summaries = [
        record.getMessage()
        for record in caplog.records
        if "stream closed" in record.getMessage()
    ]
    assert len(summaries) == 1, summaries
    assert "end_reason=client_disconnect" in summaries[0], summaries[0]
    assert "queue_events_emitted=1" in summaries[0], summaries[0]
    assert "keepalives_emitted=" in summaries[0], summaries[0]


async def test_early_relay_exit_at_phase2_keepalive_yield_releases_inner_response(caplog):
    """Same capacity leak with the continuation completing during a Phase-2 keepalive."""
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    upstream_sent = asyncio.Event()
    backend = partial(
        _BackendClient, response=_UpstreamStream(), on_send=upstream_sent.set
    )
    calls = 0
    post_grant_gate = asyncio.Event()

    async def slow_current_model():
        nonlocal calls
        calls += 1
        if calls >= 2:
            await post_grant_gate.wait()
        return MODEL

    baseline_active = server.model_manager.active_requests
    iterator = None

    with ExitStack() as stack:
        for cm in _patches(
            queue,
            _sse_factory(SSE_LINES, captured),
            heartbeat=0.2,
            get_current_model=slow_current_model,
            backend=backend,
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            iterator = response.body_iterator
            first_chunk = await asyncio.wait_for(iterator.__anext__(), timeout=3.0)
            assert QUEUE_EVENT_MARKER in first_chunk, first_chunk

            queue.finish(blocker)
            assert await _wait_until(lambda: queue.active_count == 1)
            assert await _wait_until(lambda: queue.waiting_count == 0)
            # The continuation is blocked in post-grant model setup; the relay
            # is in Phase 2 and yields a keepalive event.
            keepalive_chunk = await asyncio.wait_for(iterator.__anext__(), timeout=3.0)
            assert KEEPALIVE_MARKER in keepalive_chunk, keepalive_chunk
            assert not upstream_sent.is_set()

            # The continuation completes while the relay is parked at the
            # Phase-2 keepalive yield; no inner chunk has been pulled.
            post_grant_gate.set()
            assert await _wait_until(upstream_sent.is_set)
            await asyncio.sleep(0.05)
            assert queue.active_count == 1
            assert server.model_manager.active_requests == baseline_active + 1

            await iterator.aclose()
            iterator = None

            assert await _wait_until(
                lambda: queue.active_count == 0 and queue.waiting_count == 0
            ), queue.get_status()
            assert server.model_manager.active_requests == baseline_active, (
                "engine slot leaked after early relay exit: "
                f"active_requests={server.model_manager.active_requests}"
            )
            status = queue.get_status(client_id=CLIENT)
            assert status["your_status"] in ("completed", "cancelled"), status
        finally:
            post_grant_gate.set()
            if iterator is not None:
                with suppress(BaseException):
                    await iterator.aclose()
            queue.finish(blocker)
            for entry in queue.get_status().get("active_requests", []):
                queue.finish(entry["request_id"])
    summaries = [
        record.getMessage()
        for record in caplog.records
        if "stream closed" in record.getMessage()
    ]
    assert len(summaries) == 1, summaries
    assert "end_reason=client_disconnect" in summaries[0], summaries[0]
    assert "queue_events_emitted=1" in summaries[0], summaries[0]
    assert "keepalives_emitted=" in summaries[0], summaries[0]


# ── Late failures after an early SSE start ─────────────────────────────


async def test_queue_timeout_after_early_start_emits_in_stream_error_and_cancelled_end_reason(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=0.12, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}

    with ExitStack() as stack:
        for cm in _patches(queue, _sse_factory(SSE_LINES, captured), heartbeat=0.04):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            chunks = await asyncio.wait_for(_collect(response), timeout=5.0)
            joined = b"".join(chunks)
            assert QUEUE_EVENT_MARKER in joined
            error_chunks = [chunk for chunk in chunks if b'"error"' in chunk]
            assert len(error_chunks) == 1, chunks
            payload = json.loads(error_chunks[0].decode("utf-8").removeprefix("data: ").strip())
            assert payload == {
                "error": {
                    "message": "queue_timeout",
                    "type": "api_error",
                    "code": "request_cancelled",
                    "status": 499,
                }
            }
            status = queue.get_status(client_id=CLIENT)
            assert status["your_status"] == "expired", status
            assert status["your_cancel_reason"] == "queue_timeout", status
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert "end_reason=cancelled" in summaries[0], summaries[0]
            assert f"request_id={status['your_request_id']}" in summaries[0]
            assert "queue_events_emitted=1" in summaries[0]
        finally:
            queue.finish(blocker)
    assert queue.waiting_count == 0


async def test_ensure_failure_after_early_start_emits_in_stream_error_and_exception_reason(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")

    async def run_operation(**kwargs):
        return await kwargs["operation"]()

    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    chunks: list[bytes] = []
    errors: list = []

    with ExitStack() as stack:
        for cm in _patches(
            queue,
            _sse_factory(SSE_LINES, captured),
            get_current_model=AsyncMock(return_value="old-model"),
            run_operation=run_operation,
            ensure_backend=AsyncMock(side_effect=RuntimeError("ensure exploded")),
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            consumer = _start_consumer(response, chunks, errors=errors)
            try:
                assert await _wait_until(
                    lambda: any(QUEUE_EVENT_MARKER in chunk for chunk in chunks)
                )
                queue.finish(blocker)
                await asyncio.wait_for(consumer, timeout=5.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer

            assert not errors, errors
            error_chunks = [chunk for chunk in chunks if b'"error"' in chunk]
            assert len(error_chunks) == 1, chunks
            payload = json.loads(error_chunks[0].decode("utf-8").removeprefix("data: ").strip())
            assert payload == {
                "error": {
                    "message": "Model switch failed",
                    "type": "api_error",
                    "code": "stream_error",
                    "status": 500,
                }
            }
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert "end_reason=exception" in summaries[0], summaries[0]
        finally:
            queue.finish(blocker)
    assert queue.active_count == 0
    assert queue.waiting_count == 0


@pytest.mark.parametrize(
    ("preflight_response", "expected_message", "expected_end_reason"),
    [
        (
            Response(
                status_code=415,
                content=json.dumps({"error": {"message": "unsupported image"}}).encode("utf-8"),
                media_type="application/json",
            ),
            "unsupported image",
            "exception",
        ),
        (
            Response(
                status_code=499,
                content=json.dumps({"error": {"message": "client_disconnected"}}).encode("utf-8"),
                media_type="application/json",
            ),
            "client_disconnected",
            "client_disconnect",
        ),
    ],
    ids=["plain-415", "plain-499-client-disconnected"],
)
async def test_plain_error_response_after_early_start_is_delivered_in_stream(
    caplog, preflight_response, expected_message, expected_end_reason
):
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    chunks: list[bytes] = []
    errors: list = []

    with ExitStack() as stack:
        for cm in _patches(
            queue,
            _sse_factory(SSE_LINES, captured),
            image_inputs=True,
            preflight=AsyncMock(return_value=preflight_response),
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            consumer = _start_consumer(response, chunks, errors=errors)
            try:
                assert await _wait_until(
                    lambda: any(QUEUE_EVENT_MARKER in chunk for chunk in chunks)
                )
                queue.finish(blocker)
                await asyncio.wait_for(consumer, timeout=5.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer

            assert not errors, errors
            error_chunks = [chunk for chunk in chunks if b'"error"' in chunk]
            assert len(error_chunks) == 1, chunks
            payload = json.loads(error_chunks[0].decode("utf-8").removeprefix("data: ").strip())
            assert payload == {
                "error": {
                    "message": expected_message,
                    "type": "api_error",
                    "code": "stream_start_failed",
                    "status": preflight_response.status_code,
                }
            }
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert f"end_reason={expected_end_reason}" in summaries[0], summaries[0]
        finally:
            queue.finish(blocker)
    assert queue.active_count == 0
    assert queue.waiting_count == 0


async def test_generic_failure_after_early_start_emits_in_stream_error_and_exception_reason(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")
    queue = InferenceQueue(max_concurrent=1, queue_timeout=1800, history_ttl=300)
    blocker = queue.submit("blocker", MODEL, owner_id="key:blocker")
    await queue.wait_for_turn(blocker)
    request = _request(stream=True)
    captured: dict = {}
    chunks: list[bytes] = []
    errors: list = []

    with ExitStack() as stack:
        for cm in _patches(
            queue,
            _sse_factory(SSE_LINES, captured),
            image_inputs=True,
            preflight=AsyncMock(side_effect=RuntimeError("preflight exploded")),
        ):
            stack.enter_context(cm)
        try:
            response = await asyncio.wait_for(
                server.proxy_v1_post("chat/completions", request, client_id=CLIENT),
                timeout=3.0,
            )
            consumer = _start_consumer(response, chunks, errors=errors)
            try:
                assert await _wait_until(
                    lambda: any(QUEUE_EVENT_MARKER in chunk for chunk in chunks)
                )
                queue.finish(blocker)
                await asyncio.wait_for(consumer, timeout=5.0)
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await consumer

            assert not errors, errors
            error_chunks = [chunk for chunk in chunks if b'"error"' in chunk]
            assert len(error_chunks) == 1, chunks
            payload = json.loads(error_chunks[0].decode("utf-8").removeprefix("data: ").strip())
            assert payload == {
                "error": {
                    "message": "Guardian failed while starting the stream",
                    "type": "api_error",
                    "code": "stream_start_failed",
                }
            }
            summaries = [
                record.getMessage()
                for record in caplog.records
                if "stream closed" in record.getMessage()
            ]
            assert len(summaries) == 1, summaries
            assert "end_reason=exception" in summaries[0], summaries[0]
        finally:
            queue.finish(blocker)
    assert queue.active_count == 0
    assert queue.waiting_count == 0


async def test_relay_guardian_request_cancelled_branch_reports_cancelled(caplog):
    caplog.set_level(logging.INFO, logger="Guardian")
    sink = streaming.QueueWaitEventSink(
        path="chat/completions",
        heartbeat_interval_s=0.05,
        route="/v1/chat/completions",
        client_id=CLIENT,
        model_name=MODEL,
    )
    sink.bind_request_id("req-cancel")
    sink.finish_wait()

    async def raises():
        raise gw_routing._GuardianRequestCancelled("req-cancel", "queue_timeout")

    continuation = asyncio.create_task(raises())
    request = _request(stream=True)
    relay = gw_routing._QueuedStreamRelay(sink, continuation, request)
    with patch.object(gw_routing, "_update_live_request_usage", lambda *a, **k: None):
        chunks = [
            chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
            async for chunk in relay.aiter_bytes()
        ]
    payload = json.loads(
        b"".join(chunks).decode("utf-8").removeprefix("data: ").strip()
    )
    assert payload["error"]["code"] == "request_cancelled"
    assert payload["error"]["message"] == "queue_timeout"
    summaries = [
        record.getMessage() for record in caplog.records if "stream closed" in record.getMessage()
    ]
    assert len(summaries) == 1, summaries
    assert "end_reason=cancelled" in summaries[0], summaries[0]
