"""Queue lifecycle helpers — request registration, disconnect watch, cancel.

Extracted from ``app.proxy.server`` as part of Phase 5 (Structural Separation).
These helpers manage the inference-queue lifecycle around each request.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from fastapi import HTTPException, Request
from starlette.status import HTTP_401_UNAUTHORIZED

from app.log_safety import clean_log_value
from app.proxy import admission as _admission
from app.proxy import drain as _drain
from app.proxy.queue import QueueDepthExceeded, QueueDraining, QueueRequestCancelled

logger = logging.getLogger("Guardian")

# ── Injected ─────────────────────────────────────────────────────────
_inference_queue = None
_get_queue_owner_id = None  # callable(request, client_id) -> str | None
_update_live_request_usage = None  # callable(request, **kwargs) -> None
STREAM_CLOSE_TIMEOUT_S: float = 5.0

#: ``request.state`` attribute carrying the optional queue-wait event sink (#221).
QUEUE_WAIT_SINK_ATTR = "guardian_queue_wait_sink"


def init(inference_queue, get_queue_owner_id, update_live_request_usage, close_timeout_s: float) -> None:
    """Inject the queue singleton and helper callables. Called once at startup."""
    global _inference_queue, _get_queue_owner_id, _update_live_request_usage, STREAM_CLOSE_TIMEOUT_S
    _inference_queue = inference_queue
    _get_queue_owner_id = get_queue_owner_id
    _update_live_request_usage = update_live_request_usage
    STREAM_CLOSE_TIMEOUT_S = close_timeout_s


def attach_queue_wait_sink(request, sink) -> None:
    """Attach the queue-wait event sink the streaming response listens on (#221)."""
    state = getattr(request, "state", None)
    if state is not None:
        try:
            setattr(state, QUEUE_WAIT_SINK_ATTR, sink)
        except Exception:  # noqa: BLE001 - a read-only state must not break admission
            pass


def get_queue_wait_sink(request):
    """Return the attached queue-wait event sink, or ``None``."""
    state = getattr(request, "state", None)
    if state is None:
        return None
    return getattr(state, QUEUE_WAIT_SINK_ATTR, None)


# ── Cancel exception ─────────────────────────────────────────────────


class GuardianRequestCancelled(Exception):
    """Raised when Guardian cancels or abandons a tracked request lifecycle."""

    def __init__(self, request_id: str, reason: str = "cancelled"):
        super().__init__(f"request {request_id} cancelled: {reason}")
        self.request_id = request_id
        self.reason = reason


# ── Public functions ─────────────────────────────────────────────────


def queue_headers(request_id: str, queue_wait_ms: float) -> dict[str, str]:
    return {
        "X-Request-Id": request_id,
        "X-Queue-Wait-Ms": str(int(queue_wait_ms)),
    }


def request_cancel_http_exception(request_id: str, reason: str) -> HTTPException:
    """Translate internal request cancellation into a client-facing HTTP error.

    A cancellation caused by a graceful shutdown is **not** the client's fault
    and produced nothing: it answers ``503 shutting_down`` with ``Retry-After``
    (the retry hint the drain window advertises), not the ``499
    request_cancelled`` used for a disconnect or a queue-timeout cancellation.
    """
    if reason in _drain.DRAIN_REASONS:
        return _admission.draining_error(reason=reason, request_id=request_id)
    return HTTPException(
        status_code=499,
        detail={
            "error": "request_cancelled",
            "request_id": request_id,
            "message": reason,
        },
    )


async def stop_background_task(task: asyncio.Task | None) -> None:
    """Cancel and await a background task without leaking cancellation noise."""
    if task is None:
        return
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=STREAM_CLOSE_TIMEOUT_S)
    except asyncio.CancelledError:
        pass
    except asyncio.TimeoutError:
        logger.warning(
            "Timed out after %.1fs while stopping background task %s",
            STREAM_CLOSE_TIMEOUT_S,
            task.get_name(),
        )


async def _consume_disconnect(request: Request) -> bool:
    """Consume the raw ASGI receive channel until ``http.disconnect``.

    Deliberately NOT ``request.is_disconnected()`` polling: the gateway's
    usage middleware is a BaseHTTPMiddleware, whose wrapped receive channel
    breaks starlette's cancel-scope polling trick — proven 2026-09-02 (mini
    tests: polling fires without the middleware and never with it; the
    production watcher had 0 fires in a week of traffic). A raw-receive
    consumer works through the middleware.

    Safe to start once the request body has been consumed: with the body
    fully read, the only message left on the channel is ``http.disconnect``.

    Returns True on disconnect. Returns False when the request object does
    not expose a receive channel (test doubles) — callers treat that as "no
    disconnect signal" (legacy behavior).
    """
    receive = getattr(request, "receive", None)
    if receive is None:
        return False
    try:
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return True
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


async def watch_client_disconnect(request: Request, disconnect_event: asyncio.Event) -> None:
    """Set ``disconnect_event`` as soon as the downstream client disconnects.

    Queue-independent companion to :func:`watch_request_disconnect`: cloud
    routes bypass the inference queue (no tracked request id to cancel
    through ``_inference_queue``), so the caller races its upstream call
    against the event instead. If the request does not expose a receive
    channel (test doubles), the watcher exits without setting the event and
    the caller falls back to awaiting the upstream result — legacy behavior.
    """
    if await _consume_disconnect(request):
        disconnect_event.set()


async def watch_request_disconnect(request: Request, request_id: str, client_id: str) -> None:
    """Cancel the tracked queue request as soon as the downstream client disconnects."""
    if await _consume_disconnect(request):
        snapshot = _inference_queue.cancel(
            request_id,
            client_id=client_id,
            reason="client_disconnected",
        )
        logger.info(
            "🔌 [%s] Client '%s' disconnected (%s)",
            request_id[:8],
            clean_log_value(client_id),
            (snapshot or {}).get("status", "unknown"),
        )


async def begin_queued_request(request: Request, client_id: str, model: str) -> tuple[str, asyncio.Task]:
    """Register a queue request immediately and wait until Guardian grants a slot."""
    normalized_client_id = client_id.strip() if isinstance(client_id, str) else ""
    if not normalized_client_id or normalized_client_id.lower() == "unauthenticated":
        logger.warning("🚫 Rejecting queue access without an authenticated client id")
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="Authenticated client required for queue access",
            headers={"WWW-Authenticate": "Bearer"},
        )

    queue_owner_id = _get_queue_owner_id(request, normalized_client_id)
    if not queue_owner_id:
        logger.warning("🚫 Rejecting queue access without an authenticated API key fingerprint")
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="Authenticated API key fingerprint required for queue access",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # G1-03: a queue-depth bound that cannot be resolved refuses the submission
    # (checked live, so a malformed retry hint after a config reload is caught
    # here rather than silently dropped when the queue fills).
    _admission.check_queue_admission()

    try:
        request_id = _inference_queue.submit(
            normalized_client_id,
            model,
            owner_id=queue_owner_id,
        )
    except QueueDraining as exc:
        # Graceful shutdown: the queue is being emptied. Nothing was registered
        # and nothing reached a backend, so the client is told to retry.
        _update_live_request_usage(request, phase="refused")
        raise _admission.draining_error(reason=exc.reason) from exc
    except QueueDepthExceeded as exc:
        # G1-03: the waiting queue is at its bound. Stable 503 `queue_full` with
        # the configured Retry-After; the request is refused before it is
        # registered, so the queue wait budget never applies to it.
        raise _admission.queue_depth_error(exc) from exc
    # Bind the queue id to the request the drain gate registered, so a request
    # terminated at the drain window's edge is named once (with its streaming
    # flag) instead of twice.
    _drain.get_coordinator().bind_queue_request_id(request_id)
    _update_live_request_usage(request, queue_request_id=request_id, phase="queued")
    disconnect_task = asyncio.create_task(watch_request_disconnect(request, request_id, normalized_client_id))
    wait_sink = get_queue_wait_sink(request)
    if wait_sink is not None:
        wait_sink.bind_request_id(request_id)
    try:
        if wait_sink is not None:
            await _inference_queue.wait_for_turn(
                request_id,
                heartbeat_interval_s=wait_sink.heartbeat_interval_s,
                on_event=wait_sink.emit,
            )
        else:
            await _inference_queue.wait_for_turn(request_id)
    except QueueRequestCancelled as exc:
        _update_live_request_usage(request, queue_request_id=request_id, phase="cancelled")
        await stop_background_task(disconnect_task)
        raise GuardianRequestCancelled(request_id, exc.reason) from exc
    except asyncio.CancelledError:
        # The streaming response was abandoned while queued: the disconnect
        # watcher is this request's background task and must not be leaked.
        await stop_background_task(disconnect_task)
        raise
    finally:
        if wait_sink is not None:
            wait_sink.finish_wait()
    _update_live_request_usage(
        request,
        queue_request_id=request_id,
        phase="running",
        queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id),
    )
    return request_id, disconnect_task


async def await_or_cancel_request(
    operation_task: asyncio.Task,
    request_id: str,
    cleanup: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    """Wait for backend work to finish, but abort promptly if the tracked request is cancelled."""
    cancel_event = _inference_queue.get_cancel_event(request_id)
    if cancel_event is None:
        return await operation_task

    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, pending = await asyncio.wait(
            {operation_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done and cancel_event.is_set():
            if cleanup is not None:
                with suppress(Exception):
                    await asyncio.wait_for(cleanup(), timeout=STREAM_CLOSE_TIMEOUT_S)
            if not operation_task.done():
                operation_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(operation_task, timeout=STREAM_CLOSE_TIMEOUT_S)
            snapshot = _inference_queue.get_request_status(request_id)
            reason = (snapshot or {}).get("cancel_reason", "cancelled")
            raise GuardianRequestCancelled(request_id, reason)
        return await operation_task
    finally:
        cancel_task.cancel()
        with suppress(asyncio.CancelledError):
            await cancel_task


async def close_stream_resources(response, client) -> None:
    """Close the upstream streaming response and client without surfacing cleanup noise."""
    for resource_name, closer in (
        ("response", response.aclose),
        ("client", client.aclose),
    ):
        try:
            await asyncio.wait_for(closer(), timeout=STREAM_CLOSE_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning(
                "Timed out after %.1fs closing upstream stream %s during cancellation",
                STREAM_CLOSE_TIMEOUT_S,
                resource_name,
            )
        except Exception:
            pass


async def close_on_request_cancel(
    request_id: str,
    cleanup: Callable[[], Awaitable[None]],
) -> None:
    """Wait for request cancellation and then run the provided cleanup coroutine."""
    cancel_event = _inference_queue.get_cancel_event(request_id)
    if cancel_event is None:
        return
    await cancel_event.wait()
    try:
        await asyncio.wait_for(cleanup(), timeout=STREAM_CLOSE_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning(
            "Timed out after %.1fs while closing upstream resources for cancelled request %s",
            STREAM_CLOSE_TIMEOUT_S,
            request_id[:8],
        )


def request_outcome(request_id: str) -> str:
    """Map the tracked request lifecycle to a final queue outcome."""
    return "cancelled" if _inference_queue.is_cancel_requested(request_id) else "completed"
