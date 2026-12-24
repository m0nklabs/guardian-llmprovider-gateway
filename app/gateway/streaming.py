"""SSE streaming helpers — watchdog, keepalives, Anthropic enrichment.

Extracted from ``app.proxy.server`` as part of Phase 5 (Structural Separation).

These helpers handle the mechanics of reading SSE lines from an upstream
provider (llama.cpp or cloud), detecting stall/infinite-loop conditions,
emitting heartbeat comments, and enriching Anthropic-format SSE lines
with token usage metadata.
"""

from __future__ import annotations
from app.log_safety import clean_log_value

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger("Guardian")

# ── Constants ───────────────────────────────────────────────────────

STREAM_TIMEOUT_EXTENSION_STEPS: list[tuple[int, float]] = [
    (5, 1.5),
    (10, 2.0),
    (20, 3.0),
]

STREAM_LOOP_REPEAT_THRESHOLD = 12

# ── Injected ─────────────────────────────────────────────────────────
_inference_queue = None
_GuardianRequestCancelled = None
STREAM_HEARTBEAT_INTERVAL_S: float = 15.0
STREAM_CLOSE_TIMEOUT_S: float = 5.0


def init(inference_queue, guardian_request_cancelled_exc, heartbeat_interval_s: float, close_timeout_s: float) -> None:
    """Inject the inference queue, cancel exception, and streaming constants."""
    global _inference_queue, _GuardianRequestCancelled
    global STREAM_HEARTBEAT_INTERVAL_S, STREAM_CLOSE_TIMEOUT_S
    _inference_queue = inference_queue
    _GuardianRequestCancelled = guardian_request_cancelled_exc
    STREAM_HEARTBEAT_INTERVAL_S = heartbeat_interval_s
    STREAM_CLOSE_TIMEOUT_S = close_timeout_s


# ── Text extraction ─────────────────────────────────────────────────


def extract_assistant_message_text(message: dict[str, object]) -> str:
    """Extract text from an OpenAI-format assistant message."""
    content = str(message.get("content") or "")
    if content:
        return content
    return str(message.get("reasoning_content") or "")


def extract_assistant_delta_text(delta: dict[str, object]) -> str:
    """Extract incremental text from an SSE delta object."""
    content = str(delta.get("content") or "")
    if content:
        return content
    return str(delta.get("reasoning_content") or "")


def normalize_stream_progress_text(text: object) -> str:
    """Normalise whitespace for progress comparison."""
    import re
    return re.sub(r"\s+", " ", str(text or "")).strip()


def extract_stream_progress_text(line: str) -> str:
    """Join all content deltas in a single SSE data line for loop detection."""
    try:
        payload = json.loads(line.removeprefix("data: ").strip())
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
        if isinstance(delta, dict):
            return normalize_stream_progress_text(extract_assistant_delta_text(delta))
    return ""


# ── Watchdog ────────────────────────────────────────────────────────


@dataclass
class StreamProgressWatchdog:
    """Bound streaming stall time while rewarding healthy non-looping output."""

    base_timeout_s: float
    current_timeout_s: float = field(init=False)
    healthy_chunk_count: int = 0
    repeated_chunk_count: int = 0
    last_chunk: str = ""
    loop_detected: bool = False

    def __post_init__(self) -> None:
        self.base_timeout_s = max(float(self.base_timeout_s), 1.0)
        self.current_timeout_s = self.base_timeout_s

    def observe_sse_line(self, line: str) -> None:
        """Grow the stall timeout only when the stream keeps making novel progress."""
        normalized = normalize_stream_progress_text(extract_stream_progress_text(line))
        if not normalized:
            return

        if normalized == self.last_chunk:
            self.repeated_chunk_count += 1
            if self.repeated_chunk_count >= STREAM_LOOP_REPEAT_THRESHOLD:
                self.loop_detected = True
            return

        self.last_chunk = normalized
        self.repeated_chunk_count = 1
        self.loop_detected = False
        self.healthy_chunk_count += 1

        multiplier = 1.0
        for minimum_chunks, candidate_multiplier in STREAM_TIMEOUT_EXTENSION_STEPS:
            if self.healthy_chunk_count >= minimum_chunks:
                multiplier = candidate_multiplier
                break

        self.current_timeout_s = self.base_timeout_s * multiplier


# ── Timeout / keepalive ─────────────────────────────────────────────


def build_stream_timeout(base_timeout_s: float) -> httpx.Timeout:
    """Allow streaming reads to run under Guardian's own watchdog instead of a fixed read timeout."""
    base_timeout_s = max(float(base_timeout_s), 1.0)
    return httpx.Timeout(connect=10.0, read=None, write=base_timeout_s, pool=base_timeout_s)


def build_sse_keepalive_comment(request_id: str | None = None) -> str:
    """Emit a lightweight SSE comment to keep downstream clients from idling out."""
    suffix = f" request_id={request_id}" if request_id else ""
    return f": guardian-keepalive{suffix}"


# ── Queue wait visibility (#221) ────────────────────────────────────

QUEUE_SSE_EVENT_TYPE = "queue"


def _openai_chunk_envelope(
    path: str,
    *,
    request_id: str | None,
    model: str | None,
    created: int,
    choices: list,
) -> dict:
    """Build the full OpenAI chunk envelope SDK-style parsers expect (#221 review)."""
    if path == "completions":
        return {
            "id": f"cmpl-{request_id or 'queued'}",
            "object": "text_completion",
            "created": created,
            "model": model or "",
            "choices": choices,
        }
    return {
        "id": f"chatcmpl-{request_id or 'queued'}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model or "",
        "choices": choices,
    }


def _empty_openai_choices(path: str) -> list:
    """A single empty choice so SDK loops indexing choices[0] never raise."""
    if path == "completions":
        return [{"text": "", "index": 0, "finish_reason": None}]
    return [{"index": 0, "delta": {}, "finish_reason": None}]


def build_queue_state_sse_event(
    state: dict,
    *,
    path: str = "chat/completions",
    model: str | None = None,
    created: int | None = None,
) -> str:
    """Format a queue-state payload as a normal SSE ``data:`` event (#221).

    The stable queue fields are ``{"type": "queue", "request_id", "position",
    "reason", "waiting_s"}``. On OpenAI endpoints the event also carries the
    full ``chat.completion.chunk``/``text_completion`` envelope with a single
    empty choice (the same ``choices[0]`` shape as the keepalive, so a client
    loop indexing ``choices[0].delta.content`` cannot raise ``IndexError``),
    and the queue fields remain readable for identification. Anthropic streams
    keep the bare typed event. ``/v1/responses`` gets no queue-state event at
    all (empty string): strict Responses parsers reject unknown event types, so
    that path only emits valid in-progress keepalives (see
    :func:`build_queued_keepalive_sse_event`).
    """
    queue_fields = {
        "type": QUEUE_SSE_EVENT_TYPE,
        "request_id": state.get("request_id"),
        "position": state.get("position"),
        "reason": state.get("reason"),
        "waiting_s": state.get("waiting_s"),
    }
    if path == "messages":
        payload = queue_fields
    elif path == "responses":
        return ""
    else:
        payload = _openai_chunk_envelope(
            path,
            request_id=state.get("request_id"),
            model=model,
            created=int(time.time()) if created is None else int(created),
            choices=_empty_openai_choices(path),
        )
        payload.update(queue_fields)
    return f"data: {json.dumps(payload)}\n\n"


def _responses_in_progress_object(
    response_id: str, model: str, created_at: int,
) -> dict:
    """Full in-progress Responses object matching the local bridge skeleton."""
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


def build_queued_keepalive_sse_event(
    path: str,
    *,
    request_id: str | None = None,
    model: str | None = None,
    created: int | None = None,
    sequence_number: int = 0,
    event_type: str | None = None,
) -> str:
    """Format an event-shaped keepalive for a queued streaming request (#221).

    Event-parsing clients drop SSE comment lines (``: guardian-keepalive``), so
    a queued request gets a real event at the existing heartbeat interval:
    a valid OpenAI ``chat.completion.chunk`` (or ``text_completion`` on
    ``/v1/completions``) with an empty delta and ``finish_reason: null``, an
    Anthropic ``ping`` for ``/v1/messages``, or a valid Responses
    ``response.in_progress`` event (``sequence_number`` plus an in-progress
    ``response`` object) on ``/v1/responses``.
    """
    if path == "messages":
        return f"event: ping\ndata: {json.dumps({'type': 'ping'})}\n\n"
    if path == "responses":
        created_ts = int(time.time()) if created is None else int(created)
        response_type = event_type or "response.in_progress"
        payload = {
            "type": response_type,
            "sequence_number": int(sequence_number),
            "response": _responses_in_progress_object(
                f"resp_{request_id or 'queued'}", model or "", created_ts
            ),
        }
        return (
            f"event: {response_type}\n"
            f"data: {json.dumps(payload)}\n\n"
        )
    created_ts = int(time.time()) if created is None else int(created)
    choices = _empty_openai_choices(path)
    payload = _openai_chunk_envelope(
        path,
        request_id=request_id,
        model=model,
        created=created_ts,
        choices=choices,
    )
    return f"data: {json.dumps(payload)}\n\n"


def build_sse_error_event(
    path: str,
    *,
    message: str,
    code: str | None = None,
    error_type: str | None = None,
    status_code: int | None = None,
    sequence_number: int = 0,
) -> str:
    """Format an in-stream error event for a stream that already sent its headers.

    On ``/v1/responses`` this is a valid Responses ``error`` stream event
    (``event: error`` with ``type: "error"``, ``code``, ``message``, ``param``
    and ``sequence_number``) instead of the OpenAI ``data: {"error": ...}``
    shape that a strict Responses parser would not recognise.
    """
    safe_message = str(message)
    if path == "messages":
        payload = {
            "type": "error",
            "error": {"type": error_type or "api_error", "message": safe_message},
        }
        return f"event: error\ndata: {json.dumps(payload)}\n\n"
    if path == "responses":
        payload = {
            "type": "error",
            "code": code or "stream_error",
            "message": safe_message,
            "param": None,
            "sequence_number": int(sequence_number),
        }
        return f"event: error\ndata: {json.dumps(payload)}\n\n"
    error: dict[str, object] = {
        "message": safe_message,
        "type": error_type or "api_error",
        "code": code or "stream_error",
    }
    if status_code is not None:
        error["status"] = status_code
    return f"data: {json.dumps({'error': error})}\n\n"


class QueueWaitEventSink:
    """Buffers the queue-wait SSE events for a streaming request (#221).

    ``InferenceQueue.wait_for_turn`` calls :meth:`emit` while a request is
    queued; routing races :attr:`waiting` against the request completing so a
    genuine wait opens the SSE response immediately and drains :attr:`events`.
    :attr:`wait_finished` is set by the queue helper when the request leaves the
    queued state, so no queue event/keepalive is emitted after it starts running.
    """

    def __init__(
        self,
        *,
        path: str,
        heartbeat_interval_s: float | None,
        route: str | None = None,
        client_id: str | None = None,
        model_name: str | None = None,
    ) -> None:
        self.path = path
        self.heartbeat_interval_s = heartbeat_interval_s
        self.route = route
        self.client_id = client_id
        self.model_name = model_name
        self.request_id: str | None = None
        self.events: asyncio.Queue[str] = asyncio.Queue()
        self.waiting = asyncio.Event()
        self.wait_finished = asyncio.Event()
        self.keepalives_emitted = 0
        self.queue_events_emitted = 0
        self.created = int(time.time())
        self.responses_sequence_number = 0
        self.responses_created_emitted = False
        self.inner_summary_logged = False

    def bind_request_id(self, request_id: str) -> None:
        self.request_id = request_id

    def next_responses_sequence_number(self) -> int:
        """Return the next monotonic Responses stream event sequence number."""
        sequence = self.responses_sequence_number
        self.responses_sequence_number += 1
        return sequence

    def build_keepalive_event(self) -> str:
        """Return and count the next event-shaped keepalive for this stream.

        The first Responses keepalive is a ``response.created`` event (so a
        queued client never sees ``response.in_progress`` before the stream's
        response was created); later ones are ``response.in_progress``.
        """
        self.keepalives_emitted += 1
        sequence_number = 0
        event_type: str | None = None
        if self.path == "responses":
            sequence_number = self.next_responses_sequence_number()
            if not self.responses_created_emitted:
                self.responses_created_emitted = True
                event_type = "response.created"
        return build_queued_keepalive_sse_event(
            self.path,
            request_id=self.request_id,
            model=self.model_name,
            created=self.created,
            sequence_number=sequence_number,
            event_type=event_type,
        )

    async def emit(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type == QUEUE_SSE_EVENT_TYPE:
            payload = dict(event)
            payload.setdefault("request_id", self.request_id)
            if self.path == "responses":
                # A strict Responses stream parser rejects an unknown event
                # type; the wait is still opened early and kept visible by the
                # valid response.in_progress keepalives, without breaking the
                # stream contract. Queue position stays available via
                # /v1/queue/status.
                self.waiting.set()
                return
            self.queue_events_emitted += 1
            await self.events.put(
                build_queue_state_sse_event(
                    payload,
                    path=self.path,
                    model=self.model_name,
                    created=self.created,
                )
            )
            self.waiting.set()
        elif event_type == "keepalive":
            await self.events.put(self.build_keepalive_event())

    def finish_wait(self) -> None:
        self.wait_finished.set()


def log_stream_summary(
    *,
    request_id: str | None,
    route: str | None,
    client_id: str | None,
    model_name: str | None,
    end_reason: str,
    keepalives_emitted: int,
    lines: int,
    queue_events_emitted: int | None = None,
) -> None:
    """Log the one-line stream completion record; diagnostics never break a stream."""
    try:
        # Every value in the context can originate with a client, so each goes
        # through the repo's sanitizer: a raw newline in a model name would forge
        # a second log record (CodeQL log-injection, and why log_safety exists).
        if queue_events_emitted is None:
            logger.info(
                "stream closed request_id=%s route=%s client=%s model=%s "
                "end_reason=%s keepalives_emitted=%d lines=%d",
                clean_log_value(request_id or "-"),
                clean_log_value(route or "-"),
                clean_log_value(client_id or "-"),
                clean_log_value(model_name or "-"),
                end_reason,
                keepalives_emitted,
                lines,
            )
        else:
            logger.info(
                "stream closed request_id=%s route=%s client=%s model=%s "
                "end_reason=%s keepalives_emitted=%d queue_events_emitted=%d lines=%d",
                clean_log_value(request_id or "-"),
                clean_log_value(route or "-"),
                clean_log_value(client_id or "-"),
                clean_log_value(model_name or "-"),
                end_reason,
                keepalives_emitted,
                queue_events_emitted,
                lines,
            )
    except Exception:  # noqa: BLE001 - diagnostics are never load-bearing
        pass


# ── Anthropic SSE enrichment ────────────────────────────────────────


def enrich_anthropic_sse_line(line: str, *, input_tokens: int = 0, cache_read_tokens: int = 0) -> tuple[str, int, int]:
    """Enrich an Anthropic SSE line from llama-server with missing usage fields.

    llama-server's ``/v1/messages`` endpoint is missing:
    - ``input_tokens`` and ``cache_creation_input_tokens`` in ``message_delta`` usage
    - ``cache_creation_input_tokens`` in ``message_start`` usage

    Returns ``(enriched_line, new_input_tokens, new_cache_read_tokens)``.
    """
    if not line.startswith("data: "):
        return line, input_tokens, cache_read_tokens

    data_str = line[6:].strip()
    if not data_str:
        return line, input_tokens, cache_read_tokens

    try:
        data = json.loads(data_str)
    except (json.JSONDecodeError, TypeError):
        return line, input_tokens, cache_read_tokens

    changed = False

    # Enrich message_start usage
    if data.get("type") == "message_start":
        msg = data.get("message", {})
        usage = msg.get("usage", {})
        if isinstance(usage, dict):
            if "input_tokens" in usage:
                input_tokens = usage["input_tokens"]
            if "cache_read_input_tokens" in usage:
                cache_read_tokens = usage["cache_read_input_tokens"]
            if "cache_creation_input_tokens" not in usage:
                usage["cache_creation_input_tokens"] = 0
                changed = True
            msg["usage"] = usage

    # Enrich message_delta usage (cumulative — must include input_tokens)
    if data.get("type") == "message_delta":
        delta = data.get("delta", {})
        usage = data.get("usage", {})
        if isinstance(usage, dict):
            if "input_tokens" not in usage:
                usage["input_tokens"] = input_tokens
                changed = True
            if "cache_creation_input_tokens" not in usage:
                usage["cache_creation_input_tokens"] = 0
                changed = True
            if "cache_read_input_tokens" not in usage:
                usage["cache_read_input_tokens"] = cache_read_tokens
                changed = True
            data["usage"] = usage

        # Fix stop_reason: llama-server returns "end_turn" even when a
        # stop_sequence was matched. Anthropic expects "stop_sequence".
        if isinstance(delta, dict):
            if delta.get("stop_reason") == "end_turn" and delta.get("stop_sequence"):
                delta["stop_reason"] = "stop_sequence"
                changed = True

    if changed:
        return f"data: {json.dumps(data)}\n", input_tokens, cache_read_tokens

    return line, input_tokens, cache_read_tokens


def enrich_anthropic_response(payload: dict) -> dict:
    """Enrich a non-streaming Anthropic response from llama-server with missing fields."""
    usage = payload.get("usage", {})
    if isinstance(usage, dict):
        if "cache_creation_input_tokens" not in usage:
            usage["cache_creation_input_tokens"] = 0
        if "cache_read_input_tokens" not in usage:
            usage["cache_read_input_tokens"] = 0
        if "input_tokens" not in usage:
            usage["input_tokens"] = 0
        if "output_tokens" not in usage:
            usage["output_tokens"] = 0
        payload["usage"] = usage
    else:
        payload["usage"] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }

    # Fix stop_reason: llama-server returns "end_turn" even when a stop_sequence
    # was matched. Anthropic expects "stop_sequence" in that case.
    if payload.get("stop_reason") == "end_turn" and payload.get("stop_sequence"):
        payload["stop_reason"] = "stop_sequence"

    return payload


# ── SSE pump ────────────────────────────────────────────────────────


async def _pump_sse_lines(
    iterator: AsyncIterator[str],
    queue: asyncio.Queue[tuple[str, Any | None]],
) -> None:
    """Read upstream SSE lines without cancelling the underlying iterator during keepalive gaps."""
    try:
        async for line in iterator:
            await queue.put(("line", line))
    except Exception as exc:
        await queue.put(("error", exc))
    else:
        await queue.put(("eof", None))


# ── SSE line iterator with watchdog ─────────────────────────────────


async def iter_sse_lines_with_watchdog(
    response: httpx.Response,
    watchdog: StreamProgressWatchdog,
    *,
    request_id: str | None = None,
    route: str | None = None,
    client_id: str | None = None,
    model_name: str | None = None,
    heartbeat_interval_s: float | None = None,
    cancel_event: asyncio.Event | None = None,
    keepalives_pre_counted: int | Callable[[], int] = 0,
    keepalive_path: str | None = None,
    queue_events_pre_counted: int | Callable[[], int] | None = None,
    on_summary_logged: Callable[[], None] | None = None,
) -> AsyncIterator[str]:
    """Yield SSE lines while enforcing a dynamic stall timeout and optional downstream keepalives.

    While upstream is silent, the existing SSE comment heartbeat keeps
    intermediaries from timing out. When ``keepalive_path`` is supplied (a
    local ``/v1/*`` stream), a silence heartbeat *after* the first upstream
    line also emits an event-shaped keepalive for that protocol (a full empty
    OpenAI chunk, a Responses ``response.in_progress`` event, or an Anthropic
    ``ping``) so event-counting SDK clients stay alive during long generation.
    The pre-first-line silence keeps the comment shape so the queued relay's
    own event keepalives stay the only post-slot keepalives until real data
    starts (guardian #221 review).
    """
    queue: asyncio.Queue[tuple[str, Any | None]] = asyncio.Queue()
    pump_task = asyncio.create_task(_pump_sse_lines(response.aiter_lines(), queue))
    last_data_at = time.monotonic()
    local_sequence_number = 0

    def _event_keepalive_lines() -> list[str]:
        nonlocal local_sequence_number
        path = keepalive_path
        if path is None:
            return []
        sequence = 0
        if path == "responses":
            # The route's Responses renumbering pass assigns the final
            # monotonic sequence_number; this is only a placeholder for direct
            # iterator users.
            sequence = local_sequence_number
            local_sequence_number += 1
        event = build_queued_keepalive_sse_event(
            path,
            request_id=request_id,
            model=model_name,
            sequence_number=sequence,
        )
        lines = event.splitlines()
        if path == "messages":
            # The route converts pre-first-line comments to Anthropic ping
            # events; post-first-line silence emits the ping directly, without
            # a duplicate comment that would be converted a second time.
            return lines
        return [build_sse_keepalive_comment(request_id), *lines]
    # Diagnostics for a stream that ends without saying why. Two fields decide the question
    # that three wrong hypotheses could not (#221): how many keepalives this stream emitted,
    # and which of the four ways it ended. Without them a stall can only be argued about.
    keepalive_count = 0
    line_count = 0
    end_reason = "unknown"

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                reason = "cancelled"
                if request_id:
                    snapshot = _inference_queue.get_request_status(request_id)
                    reason = (snapshot or {}).get("cancel_reason") or reason
                raise _GuardianRequestCancelled(request_id or "unknown", reason)

            timeout_exc: asyncio.TimeoutError | None = None
            elapsed_without_data_s = time.monotonic() - last_data_at
            remaining_timeout_s = watchdog.current_timeout_s - elapsed_without_data_s
            if remaining_timeout_s <= 0:
                timeout_exc = asyncio.TimeoutError()
                elapsed_without_data_s = max(elapsed_without_data_s, watchdog.current_timeout_s)
            else:
                wait_timeout_s = remaining_timeout_s
                if heartbeat_interval_s is not None:
                    wait_timeout_s = min(wait_timeout_s, heartbeat_interval_s)
                try:
                    if cancel_event is None:
                        event_type, payload = await asyncio.wait_for(queue.get(), timeout=wait_timeout_s)
                    else:
                        queue_task = asyncio.create_task(queue.get())
                        cancel_task = asyncio.create_task(cancel_event.wait())
                        try:
                            done, pending = await asyncio.wait(
                                {queue_task, cancel_task},
                                timeout=wait_timeout_s,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            for pending_task in pending:
                                pending_task.cancel()
                            for pending_task in pending:
                                with suppress(asyncio.CancelledError):
                                    await pending_task
                            if not done:
                                raise asyncio.TimeoutError()
                            if cancel_task in done and cancel_event.is_set():
                                reason = "cancelled"
                                if request_id:
                                    snapshot = _inference_queue.get_request_status(request_id)
                                    reason = (snapshot or {}).get("cancel_reason") or reason
                                raise _GuardianRequestCancelled(request_id or "unknown", reason)
                            event_type, payload = queue_task.result()
                        finally:
                            if not queue_task.done():
                                queue_task.cancel()
                            if not cancel_task.done():
                                cancel_task.cancel()
                except asyncio.TimeoutError as exc:
                    timeout_exc = exc
                    elapsed_without_data_s = time.monotonic() - last_data_at
                    remaining_timeout_s = watchdog.current_timeout_s - elapsed_without_data_s
                    if heartbeat_interval_s is not None and remaining_timeout_s > 0:
                        # Count before yielding: when the consumer closes right after
                        # receiving this value, GeneratorExit lands at the yield and an
                        # increment placed after it never runs — the summary would then
                        # undercount, reporting zero for a keepalive that was delivered.
                        keepalive_count += 1
                        event_lines: list[str] = []
                        if keepalive_path is not None and line_count > 0:
                            try:
                                event_lines = _event_keepalive_lines()
                            except Exception:  # noqa: BLE001 - keepalives never break a stream
                                event_lines = []
                        if event_lines:
                            for keepalive_line in event_lines:
                                yield keepalive_line
                        else:
                            yield build_sse_keepalive_comment(request_id)
                            yield ""
                        continue
                else:
                    if event_type == "eof":
                        end_reason = "upstream_done"
                        return
                    if event_type == "error":
                        error = payload
                        if isinstance(error, Exception):
                            raise error
                        raise RuntimeError(f"Unexpected SSE pump error payload: {error!r}")

                    line = str(payload or "")
                    last_data_at = time.monotonic()
                    watchdog.observe_sse_line(line)
                    # Same reasoning as the keepalive: the count is "handed to the
                    # consumer", and the generator suspends exactly when it has been.
                    line_count += 1
                    yield line
                    continue

            context_parts = []
            if request_id:
                context_parts.append(f"request_id={request_id}")
            if route:
                context_parts.append(f"route={route}")
            if client_id:
                context_parts.append(f"client={client_id}")
            if model_name:
                context_parts.append(f"model={model_name}")
            context_suffix = f" [{' '.join(context_parts)}]" if context_parts else ""
            message = (
                f"Guardian stream stalled after {watchdog.current_timeout_s:.0f}s without new SSE data "
                f"(healthy_chunks={watchdog.healthy_chunk_count}, loop_detected={watchdog.loop_detected}, "
                f"silence_s={elapsed_without_data_s:.1f})"
                f"{context_suffix}"
            )
            logger.warning(message)
            end_reason = "stalled"
            if timeout_exc is None:
                raise httpx.ReadTimeout(message, request=response.request)
            raise httpx.ReadTimeout(message, request=response.request) from timeout_exc
    except _GuardianRequestCancelled:
        end_reason = "cancelled"
        raise
    except GeneratorExit:
        # The downstream client stopped pulling from this generator: it went away.
        end_reason = "client_disconnect"
        raise
    except httpx.ReadTimeout:
        # The watchdog path sets "stalled" before raising; a ReadTimeout arriving from the
        # pump is the UPSTREAM's transport timeout and must not masquerade as our own
        # watchdog firing — conflating them is what this diagnostic exists to prevent.
        if end_reason != "stalled":
            end_reason = "exception"
        raise
    except BaseException:
        if end_reason == "unknown":
            end_reason = "exception"
        raise
    finally:
        pump_task.cancel()
        with suppress(asyncio.CancelledError):
            await pump_task
        # A queue-visibility stream passes the events it already delivered (the
        # queue phase and the post-grant pre-upstream keepalives) as a counter, so
        # the one summary record reports the whole stream's total. The counter is
        # read here, after the relay has stopped emitting.
        try:
            pre_counted = (
                keepalives_pre_counted()
                if callable(keepalives_pre_counted)
                else keepalives_pre_counted
            )
            total_keepalives = max(int(pre_counted or 0), 0) + keepalive_count
        except Exception:  # noqa: BLE001 - diagnostics never break a closing stream
            total_keepalives = keepalive_count
        queue_events_total: int | None = None
        if queue_events_pre_counted is not None:
            try:
                pre_queue_events = (
                    queue_events_pre_counted()
                    if callable(queue_events_pre_counted)
                    else queue_events_pre_counted
                )
                queue_events_total = max(int(pre_queue_events or 0), 0)
            except Exception:  # noqa: BLE001 - diagnostics never break a closing stream
                queue_events_total = 0
        log_stream_summary(
            request_id=request_id,
            route=route,
            client_id=client_id,
            model_name=model_name,
            end_reason=end_reason,
            keepalives_emitted=total_keepalives,
            lines=line_count,
            queue_events_emitted=queue_events_total,
        )
        if on_summary_logged is not None:
            try:
                on_summary_logged()
            except Exception:  # noqa: BLE001 - diagnostics never break a closing stream
                pass
