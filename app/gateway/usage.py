"""API usage tracking — live dashboard request lifecycle + token accounting.

Extracted from ``app.proxy.server`` as part of Phase 5 (Structural Separation).
Tracks in-flight requests for the dashboard, folds finished requests into
history, and records token usage from response payloads. The single injected
dependency is the server ``State`` object (its ``api_usage`` tracker).
"""

from __future__ import annotations

import asyncio
import builtins
import inspect
import math
import time
import uuid
from typing import Any

from starlette.requests import ClientDisconnect

from fastapi import Request, Response
from fastapi.responses import StreamingResponse

from app.proxy.auth import (
    build_request_auth_context,
    get_request_auth_context,
    set_request_auth_context,
)

logger = None  # reserved; no logging currently

#: Status recorded for a request whose client went away before a response was
#: delivered (nginx's ``client closed request`` convention).
CLIENT_CLOSED_STATUS_CODE = 499

HTTP_500_INTERNAL_SERVER_ERROR = 500

# ── Injected (set once at startup by init()) ─────────────────────────
_state = None


def init(state) -> None:
    """Inject the server State object (holds the ApiUsageTracker)."""
    global _state
    _state = state


def _api_usage():
    """Return the live usage tracker, never None at runtime."""
    return _state.api_usage


def coerce_usage_int(value: object) -> int:
    """Convert token usage values to non-negative integers.

    Non-finite floats (``inf``/``nan`` — Python parses JSON ``1e999`` as
    ``inf``) yield 0: ``int(inf)`` raises OverflowError and an infinite
    counter is not a real value (review finding, capture PR #17).
    """
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return 0
        return max(int(value), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def coerce_header_int(value: object) -> int:
    """Convert a header-like byte count to a non-negative integer."""
    try:
        return max(int(str(value).strip()), 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def request_size_bytes(request: Request) -> int:
    """Best-effort byte count for the inbound request body."""
    return coerce_header_int(request.headers.get("content-length"))


def response_size_bytes(response: Response) -> int:
    """Best-effort byte count for the outbound response body."""
    header_value = response.headers.get("content-length")
    if header_value not in (None, ""):
        return coerce_header_int(header_value)
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return len(body)
    return 0


def should_track_api_usage(path: str) -> bool:
    """Return whether the request path should count toward API usage."""
    if path in {"/healthz", "/metrics"}:
        return False
    return path.startswith("/api/") or path.startswith("/v1/") or path.startswith("/admin/")


def get_usage_client_id(request: Request) -> str | None:
    """Extract the authenticated client name attached by auth."""
    user = getattr(request.state, "user", None)
    if isinstance(user, dict):
        name = user.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    auth_context = getattr(request.state, "auth_context", None)
    if isinstance(auth_context, dict):
        name = auth_context.get("client_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def get_usage_attribution(request: Request) -> dict[str, Any] | None:
    """Return request attribution details collected during auth."""
    auth_context = get_request_auth_context(request)
    if isinstance(auth_context, dict):
        return auth_context
    return build_request_auth_context(request)


def get_live_usage_request_id(request: Request) -> str | None:
    """Return the dashboard request id bound to the current FastAPI request."""
    state_obj = getattr(request, "state", None)
    if state_obj is None:
        return None
    request_id = getattr(state_obj, "guardian_usage_request_id", None)
    if isinstance(request_id, str) and request_id.strip():
        return request_id.strip()
    return None


def start_live_request_usage(request: Request) -> None:
    """Register the current API request as in-flight for dashboard polling.

    Idempotent per request. The usage middleware opens the live entry, and the
    cloud forwarding path calls this again to pick up the model/streamed
    metadata it only learns later. A second fresh id would register a second
    row (the dashboard then shows the same request twice) and ``finish`` only
    pops the latest one, leaving the first row in ``active_requests`` forever —
    a phantom request that reports ``tokens_per_second: 0.0`` with nothing
    running. Re-using the id keeps exactly one live row per request, which is
    also the row every update and the widget read.
    """
    if not isinstance(get_request_auth_context(request), dict):
        set_request_auth_context(request, build_request_auth_context(request))
    live_request_id = get_live_usage_request_id(request)
    if live_request_id is None:
        live_request_id = str(uuid.uuid4())
        request.state.guardian_usage_request_id = live_request_id
        request.state.guardian_usage_started_monotonic = time.monotonic()
    _state.api_usage.start_request(
        request_id=live_request_id,
        client_id=get_usage_client_id(request),
        endpoint=request.url.path,
        method=request.method,
        model=getattr(request.state, "guardian_usage_model", None),
        request_bytes=request_size_bytes(request),
        streamed=bool(getattr(request.state, "guardian_usage_streamed", False)),
        attribution=get_usage_attribution(request),
    )


def update_live_request_usage(
    request: Request,
    *,
    client_id: str | None = None,
    model: str | None = None,
    streamed: bool | None = None,
    queue_request_id: str | None = None,
    phase: str | None = None,
    queue_wait_ms: float | None = None,
    prompt_tokens: object | None = None,
    completion_tokens: object | None = None,
    output_chars_delta: object = 0,
    response_bytes_delta: object = 0,
) -> None:
    """Push incremental request metadata into the live dashboard tracker."""
    live_request_id = get_live_usage_request_id(request)
    if live_request_id is None:
        return
    _state.api_usage.update_active_request(
        request_id=live_request_id,
        client_id=client_id,
        model=model,
        streamed=streamed,
        queue_request_id=queue_request_id,
        phase=phase,
        queue_wait_ms=queue_wait_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        output_chars_delta=output_chars_delta,
        response_bytes_delta=response_bytes_delta,
    )


def finish_live_request_usage(
    request: Request,
    *,
    status_code: int,
    response_bytes: int | None = None,
) -> None:
    """Finalize the live dashboard request entry and fold it into history."""
    live_request_id = get_live_usage_request_id(request)
    if live_request_id is None or getattr(request.state, "guardian_usage_finished", False):
        return
    started = getattr(request.state, "guardian_usage_started_monotonic", None)
    duration_ms = None
    if isinstance(started, (int, float)):
        duration_ms = max((time.monotonic() - float(started)) * 1000.0, 0.0)
    _state.api_usage.finish_request(
        request_id=live_request_id,
        client_id=get_usage_client_id(request),
        endpoint=request.url.path,
        method=request.method,
        status_code=status_code,
        model=getattr(request.state, "guardian_usage_model", None),
        duration_ms=duration_ms,
        request_bytes=request_size_bytes(request),
        response_bytes=response_bytes,
        streamed=bool(getattr(request.state, "guardian_usage_streamed", False)),
        attribution=get_usage_attribution(request),
    )
    request.state.guardian_usage_finished = True


def set_request_usage_metadata(
    request: Request,
    *,
    model: str | None = None,
    streamed: bool | None = None,
) -> None:
    """Attach request metadata for dashboard usage snapshots."""
    if model is not None:
        request.state.guardian_usage_model = model
    if streamed is not None:
        request.state.guardian_usage_streamed = streamed
    # The middleware opens the row before authentication runs, so this is the
    # first point that knows the real client. Without the refresh the dashboard
    # shows a live request as "unauthenticated" (guardian#200).
    update_live_request_usage(
        request,
        client_id=get_usage_client_id(request),
        model=model,
        streamed=streamed,
    )


def record_request_token_usage(
    client_id: str | None,
    endpoint: str,
    model: str | None,
    *,
    request: Request | None = None,
    attribution: dict[str, Any] | None = None,
    prompt_tokens: object = 0,
    completion_tokens: object = 0,
) -> None:
    """Store token usage for a completed request when available."""
    resolved_attribution = attribution
    if resolved_attribution is None and request is not None:
        resolved_attribution = get_usage_attribution(request)
    _state.api_usage.record_tokens(
        client_id=client_id,
        endpoint=endpoint,
        model=model,
        prompt_tokens=coerce_usage_int(prompt_tokens),
        completion_tokens=coerce_usage_int(completion_tokens),
        attribution=resolved_attribution,
    )


def record_usage_from_payload(
    client_id: str | None,
    endpoint: str,
    model: str | None,
    payload: dict[str, Any] | None,
    *,
    request: Request | None = None,
    attribution: dict[str, Any] | None = None,
) -> None:
    """Extract OpenAI-style usage fields from a JSON payload."""
    if not isinstance(payload, dict):
        return
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return
    record_request_token_usage(
        client_id,
        endpoint,
        model,
        request=request,
        attribution=attribution,
        prompt_tokens=usage.get("prompt_tokens", usage.get("input_tokens", 0)),
        completion_tokens=usage.get("completion_tokens", usage.get("output_tokens", 0)),
    )






async def track_api_usage(request: Request, call_next):
    """Track aggregate API usage for dashboard monitoring.

    The live row's lifetime is the request's lifetime, so the one ``finally``
    below is what guarantees it is removed on *every* exit (guardian#200):

    * cancellation raises ``asyncio.CancelledError`` — a ``BaseException``, and
      through ``BaseHTTPMiddleware``'s anyio task group a
      ``BaseExceptionGroup`` wrapping it, which is why the old
      ``except Exception`` never saw it and the row leaked;
    * a timeout or any other late failure unwinds the same way, as does a
      client disconnect that reaches this task;
    * a normal response finishes the row once, with its real status code.

    Only a streaming body takes ownership of the row, because the body outlives
    this call. ``StreamingResponse.__call__`` never closes its iterator, so the
    route hands back an :class:`OwnedStreamingResponse`; that, plus the row's
    age bound in the tracker, is what closes a stream's exits.
    """
    path = request.url.path
    if not should_track_api_usage(path):
        return await call_next(request)

    start_live_request_usage(request)
    status_code = HTTP_500_INTERNAL_SERVER_ERROR
    response_bytes = 0
    handed_off_to_stream = False
    try:
        try:
            response = await call_next(request)
        except BaseException as exc:
            # A client that vanished before the response existed is not a
            # server error: cancellation, OSError and ClientDisconnect all
            # record as a client close (guardian#200).
            status_code = _exit_status_code(exc, status_code)
            raise
        # ``call_next`` always hands back Starlette's internal
        # ``_StreamingResponse``, which subclasses ``Response`` — not
        # ``StreamingResponse``. The old type check therefore never matched, and
        # every streaming row was finished as soon as its headers were ready:
        # the dashboard never saw a request while it streamed (guardian#200).
        # A body iterator is the honest signal that the body outlives this call.
        if bool(getattr(request.state, "guardian_usage_streamed", False)) and hasattr(
            response, "body_iterator"
        ):
            # The body owns the row from here; finish_live_request_usage() is
            # idempotent, so the body's own finish wins and this wrapper only
            # guarantees the row is removed when the body ends or is abandoned.
            handed_off_to_stream = True
            if isinstance(response, OwnedStreamingResponse):
                return response
            return OwnedResponse(
                response,
                on_close=lambda status_code: finish_live_request_usage(
                    request, status_code=status_code
                ),
            )
        status_code = getattr(response, "status_code", status_code)
        response_bytes = response_size_bytes(response)
        return response
    finally:
        if not handed_off_to_stream:
            finish_live_request_usage(
                request,
                status_code=status_code,
                response_bytes=response_bytes,
            )


def _cancellation_status_code(exc: BaseException) -> int | None:
    """Return the status that records a cancelled request, or ``None``.

    ``BaseHTTPMiddleware`` re-raises a cancelled downstream app as a
    ``BaseExceptionGroup`` rather than a bare ``CancelledError``, so a plain
    ``isinstance`` check is not enough.
    """
    if isinstance(exc, asyncio.CancelledError):
        return CLIENT_CLOSED_STATUS_CODE
    if isinstance(exc, builtins.BaseExceptionGroup):
        for nested in exc.exceptions:
            if _cancellation_status_code(nested) is not None:
                return CLIENT_CLOSED_STATUS_CODE
    return None


def _exit_status_code(exc: BaseException, default: int) -> int:
    """Status to record for a response that ended with *exc*.

    A client that disappears mid-response surfaces either as a cancellation or
    as a connection error (``OSError``; Starlette's own ``ClientDisconnect`` on
    the newer ASGI path). Neither is a successful request, and both must not be
    recorded as the upstream's status.
    """
    if _cancellation_status_code(exc) is not None:
        return CLIENT_CLOSED_STATUS_CODE
    if isinstance(exc, OSError | ClientDisconnect):
        return CLIENT_CLOSED_STATUS_CODE
    return default


async def _close_owned_body(response, on_close, status_code: int) -> None:
    """Close a response's body iterator, then run its close callback.

    Closing the body can itself be interrupted (a re-entrant cancellation), so
    the callback that finishes the row runs even then — it is synchronous and
    cannot be cut.
    """
    try:
        close = getattr(getattr(response, "body_iterator", None), "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:  # pragma: no cover - best-effort resource close
                pass
    finally:
        if on_close is not None:
            try:
                pending = on_close(status_code)
                if inspect.isawaitable(pending):
                    await pending
            except Exception:  # pragma: no cover - must not mask the exit
                pass


class OwnedResponse:
    """Delegating wrapper that closes a streamed body when the call ends.

    Used where the response object must stay opaque: the middleware's
    ``call_next`` returns a response the gateway did not build, so its
    ``__call__`` is delegated unchanged (keepalives, ``pathsend`` messages,
    debug info) and only the close callback is added.
    """

    def __init__(self, response, on_close=None) -> None:
        self._response = response
        self._on_close = on_close

    def __getattr__(self, name):
        return getattr(self._response, name)

    async def __call__(self, scope, receive, send):
        status_code = getattr(self._response, "status_code", CLIENT_CLOSED_STATUS_CODE)
        try:
            await self._response(scope, receive, send)
        except BaseException as exc:
            status_code = _exit_status_code(exc, status_code)
            raise
        finally:
            await _close_owned_body(self._response, self._on_close, status_code)


class OwnedStreamingResponse(StreamingResponse):
    """A streaming response that closes its body when the ASGI call ends.

    ``StreamingResponse.__call__`` iterates ``body_iterator`` and never closes
    it. When a client stops draining its socket, the producer is parked on a
    ``yield`` while the request task is cancelled, so the generator's
    ``finally`` — the only code that finishes the live row and releases the
    queue slot — never runs and both are leaked (guardian#200). Closing the
    iterator in this class's ``finally`` makes that unwind deterministic; the
    bookkeeping inside the generator itself stays where it is.

    ``on_close`` runs once the body is done (or abandoned) with the status the
    request should be recorded under: the response's own, or
    ``CLIENT_CLOSED_STATUS_CODE`` when a cancellation was the reason. It may be
    sync or async; an async callback lets the owner release the upstream
    resources of a body that never started.
    """

    def __init__(self, response: StreamingResponse, on_close=None) -> None:
        # Inherit the built response verbatim (iterator, status, headers,
        # media type, background) instead of re-running header initialization.
        self.__dict__.update(response.__dict__)
        self._on_close = on_close

    async def __call__(self, scope, receive, send):
        status_code = getattr(self, "status_code", CLIENT_CLOSED_STATUS_CODE)
        try:
            await super().__call__(scope, receive, send)
        except BaseException as exc:
            status_code = _exit_status_code(exc, status_code)
            raise
        finally:
            await self._close_body(status_code)

    async def _close_body(self, status_code: int) -> None:
        await _close_owned_body(self, self._on_close, status_code)
