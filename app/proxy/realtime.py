"""Authenticated realtime WebSocket relay (G5 named use case).

``WEBSOCKET /v1/realtime`` carries one realtime-voice session to a configured
cloud provider. The handshake is authenticated, scoped and rate-limited by the
shared auth core before the socket is accepted; this module owns everything
after that: model-key allowlists, provider routing, the destination-policy
check, bounded message sizes, the idle watchdog and the transparent event relay.

The relay is deliberately protocol-agnostic: it forwards text and binary frames
in both directions without interpreting payloads. Gateway-side errors use the
OpenAI Realtime ``error`` event shape, and upstream close codes are forwarded
when the WebSocket RFC allows them on the wire. No frame content is logged,
captured or stored, and there is one upstream per session with no mid-session
provider failover.

Deployment note (G5): only providers that declare ``realtime_url`` can serve the
route. The upstream is dialled directly (no environment proxy) to the address
the destination policy validated, with Host and TLS SNI kept at the approved
hostname, so a DNS answer that changes after the check cannot redirect the
connection.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect
from starlette.status import (
    WS_1000_NORMAL_CLOSURE,
    WS_1008_POLICY_VIOLATION,
    WS_1009_MESSAGE_TOO_BIG,
    WS_1011_INTERNAL_ERROR,
)
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from app import config_loader as _config_loader
from app.destination_policy import Destination, DestinationDenied, current_policy
from app.log_safety import REDACTED, clean_log_value, redact_secrets
from app.proxy.auth import get_request_auth_context, key_allows_model

logger = logging.getLogger("Realtime")

#: Upstream handshake timeout when the caller does not override it.
_DEFAULT_CONNECT_TIMEOUT_S = 10.0
#: A realtime frame is bounded in both directions; the default matches the
#: documented OpenRouter frame ceiling (4,000,000 characters for duplex).
_DEFAULT_MAX_MESSAGE_BYTES = 4_000_000
#: Idle means no frame in either direction for this long. OpenRouter closes a
#: session at 5 minutes of idleness, so the default watchdog agrees with it.
_DEFAULT_IDLE_TIMEOUT_S = 300.0
#: Close reasons are capped at the WebSocket 123-byte control-frame payload.
_MAX_CLOSE_REASON_BYTES = 120
#: How long the relay waits for the upstream close handshake while unwinding.
_CLOSE_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class RealtimeLimits:
    idle_timeout_seconds: float
    max_message_bytes: int
    connect_timeout_seconds: float


def load_limits() -> RealtimeLimits:
    """Read and normalize the configured realtime limits."""
    raw = _config_loader.load_realtime_config()
    return RealtimeLimits(
        idle_timeout_seconds=float(raw.get("idle_timeout_seconds", _DEFAULT_IDLE_TIMEOUT_S)),
        max_message_bytes=int(raw.get("max_message_bytes", _DEFAULT_MAX_MESSAGE_BYTES)),
        connect_timeout_seconds=float(raw.get("connect_timeout_seconds", _DEFAULT_CONNECT_TIMEOUT_S)),
    )


def _bounded_reason(reason: Any) -> str:
    """Return a short single-line reason that fits a close frame."""
    text = clean_log_value(reason or "closed", limit=300)
    encoded = text.encode("utf-8")[: _MAX_CLOSE_REASON_BYTES]
    return encoded.decode("utf-8", "ignore").strip() or "closed"


def _error_event(
    *,
    error_type: str,
    code: str,
    message: str,
    retryable: bool | None = None,
    status: int | None = None,
) -> dict[str, Any]:
    """Build an OpenAI Realtime style ``error`` event."""
    error: dict[str, Any] = {
        "type": error_type,
        "code": code,
        "message": clean_log_value(message, limit=400),
    }
    if retryable is not None:
        error["retryable"] = bool(retryable)
    if status is not None:
        error["status"] = status
    return {"type": "error", "error": error}


def build_upstream_url(realtime_url: str, upstream_model: str) -> str:
    """Return the provider WebSocket URL for one model.

    Accepts an ``http(s)`` provider URL (the form stored in configuration) and
    converts it to ``ws(s)``. Any configured query parameters are preserved;
    an existing ``model`` parameter is replaced so one session always names
    exactly one upstream model. Userinfo, fragments and non-HTTP schemes are
    rejected.
    """
    if not isinstance(realtime_url, str) or not realtime_url.strip():
        raise ValueError("realtime_url is not configured")
    if not isinstance(upstream_model, str) or not upstream_model.strip():
        raise ValueError("upstream model is empty")
    parts = urlsplit(realtime_url.strip())
    scheme = parts.scheme.lower()
    if scheme == "https":
        scheme = "wss"
    elif scheme == "http":
        scheme = "ws"
    else:
        raise ValueError("realtime_url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("realtime_url must not include userinfo")
    if parts.fragment:
        raise ValueError("realtime_url must not include a fragment")
    if not parts.hostname:
        raise ValueError("realtime_url has no host")
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "model"
    ]
    query.append(("model", upstream_model.strip()))
    return urlunsplit((scheme, parts.netloc, parts.path, urlencode(query, safe="/"), ""))


async def ensure_upstream_allowed(provider: Any, realtime_url: str) -> Destination:
    """Enforce the configured destination policy and return its validated target."""
    return await current_policy().check(
        realtime_url,
        purpose=f"provider:{provider.name}:realtime_url",
        owner=provider.name,
        has_credential=bool(provider.api_key),
    )


async def connect_upstream(
    url: str,
    headers: Mapping[str, str],
    *,
    max_size: int,
    open_timeout: float,
    destination: Destination,
):
    """Open the upstream WebSocket at the address the policy validated.

    ``websockets`` normally resolves the hostname inside ``loop.create_connection``.
    Passing the validated address as ``host`` keeps the URI hostname for the
    Host header and TLS SNI while preventing a second DNS answer from choosing
    another target. IP-literal destinations have no resolved addresses and need
    no override.
    """
    connect_kwargs: dict[str, Any] = {
        "additional_headers": dict(headers),
        "max_size": max_size,
        "open_timeout": open_timeout,
        # Never let an environment proxy bypass the validated destination.
        "proxy": None,
    }
    addresses = destination.connect_addresses()
    if not addresses:
        return await ws_connect(url, **connect_kwargs)
    last_error: Exception | None = None
    for address in addresses:
        try:
            return await ws_connect(url, host=address, **connect_kwargs)
        except (OSError, TimeoutError) as exc:
            last_error = exc
        except WebSocketException as exc:
            # A handshake refusal came from the validated target itself; another
            # address of the same name would only repeat it.
            raise exc
    if last_error is not None:
        raise last_error
    raise OSError("destination resolved to no connectable address")


def upstream_headers(provider: Any) -> dict[str, str]:
    """Build upstream request headers without ever logging them."""
    headers = {
        str(key): str(value)
        for key, value in (getattr(provider, "extra_headers", None) or {}).items()
    }
    if getattr(provider, "api_key", None):
        headers["Authorization"] = f"Bearer {provider.api_key}"
    return headers


async def _send_error(websocket: WebSocket, event: Mapping[str, Any]) -> None:
    """Send an error event; a client that already vanished is not an error."""
    try:
        await websocket.send_json(event)
    except (RuntimeError, WebSocketDisconnect):
        pass


async def _close_client(websocket: WebSocket, code: int, reason: str) -> None:
    """Close the client socket once, tolerating an already closed peer."""
    try:
        await websocket.close(code=code, reason=_bounded_reason(reason))
    except (RuntimeError, WebSocketDisconnect):
        pass


async def _reject(
    websocket: WebSocket,
    *,
    code: int,
    reason: str,
    error_type: str = "invalid_request_error",
    close_code: int = WS_1008_POLICY_VIOLATION,
    retryable: bool | None = False,
) -> None:
    """Tell the client why the session cannot start, then close it."""
    await _send_error(
        websocket,
        _error_event(
            error_type=error_type,
            code=code,
            message=reason,
            retryable=retryable,
        ),
    )
    await _close_client(websocket, close_code, reason)


def _upstream_close_outcome(exc: ConnectionClosed) -> tuple[str, int, str]:
    """Turn an upstream close into the relay outcome serve() forwards."""
    frame = getattr(exc, "rcvd", None) or getattr(exc, "sent", None)
    code = getattr(frame, "code", None)
    reason = getattr(frame, "reason", "") or "upstream closed"
    if isinstance(code, int):
        return ("upstream_closed", code, str(reason))
    return ("upstream_closed", WS_1011_INTERNAL_ERROR, str(reason))


async def _client_to_upstream(
    websocket: WebSocket,
    upstream: Any,
    *,
    max_message_bytes: int,
    activity: list[float],
) -> tuple[str, int, str]:
    """Relay client frames upstream; returns the termination outcome."""
    while True:
        message = await websocket.receive()
        message_type = message.get("type")
        if message_type == "websocket.disconnect":
            return ("client_closed", 1000, "client disconnected")
        if message_type != "websocket.receive":
            continue
        text = message.get("text")
        binary = message.get("bytes")
        if text is not None:
            size = len(text.encode("utf-8"))
            payload: str | bytes = text
        elif binary is not None:
            size = len(binary)
            payload = binary
        else:
            continue
        if size > max_message_bytes:
            return ("message_too_large", WS_1009_MESSAGE_TOO_BIG, "client message too large")
        activity[0] = time.monotonic()
        try:
            await upstream.send(payload)
        except ConnectionClosed as exc:
            # The upstream can close while a client frame is in flight; keep its
            # close code instead of letting this task turn the session into 1011.
            return _upstream_close_outcome(exc)


async def _upstream_to_client(
    websocket: WebSocket,
    upstream: Any,
    *,
    max_message_bytes: int,
    activity: list[float],
) -> tuple[str, int, str]:
    """Relay upstream frames to the client; returns the termination outcome."""
    while True:
        try:
            item = await upstream.recv()
        except ConnectionClosed as exc:
            return _upstream_close_outcome(exc)
        if isinstance(item, str):
            size = len(item.encode("utf-8"))
            if size > max_message_bytes:
                return ("upstream_too_large", WS_1009_MESSAGE_TOO_BIG, "upstream message too large")
            activity[0] = time.monotonic()
            await websocket.send_text(item)
        else:
            size = len(item)
            if size > max_message_bytes:
                return ("upstream_too_large", WS_1009_MESSAGE_TOO_BIG, "upstream message too large")
            activity[0] = time.monotonic()
            await websocket.send_bytes(item)


async def _idle_watchdog(
    activity: list[float], idle_timeout_seconds: float
) -> tuple[str, int, str]:
    """Close the session after one idle window with no frame either way."""
    while True:
        remaining = idle_timeout_seconds - (time.monotonic() - activity[0])
        if remaining <= 0:
            return ("idle_timeout", WS_1000_NORMAL_CLOSURE, "idle timeout")
        await asyncio.sleep(min(remaining, 1.0))


def _forwardable_close_code(code: int) -> int:
    """Map an upstream close code onto one that may be sent on the wire."""
    if code in {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014}:
        return code
    if 3000 <= code <= 4999:
        return code
    return WS_1011_INTERNAL_ERROR


async def _relay(
    websocket: WebSocket,
    upstream: Any,
    *,
    limits: RealtimeLimits,
) -> tuple[str, int, str]:
    """Relay frames both ways until one side ends the session."""
    activity = [time.monotonic()]
    tasks = [
        asyncio.create_task(
            _client_to_upstream(
                websocket,
                upstream,
                max_message_bytes=limits.max_message_bytes,
                activity=activity,
            )
        ),
        asyncio.create_task(
            _upstream_to_client(
                websocket,
                upstream,
                max_message_bytes=limits.max_message_bytes,
                activity=activity,
            )
        ),
        asyncio.create_task(_idle_watchdog(activity, limits.idle_timeout_seconds)),
    ]
    done: set[asyncio.Task] = set()
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Cancellation of serve() must not leave the watchdog or relay tasks
        # running after the sockets are gone.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    # Prefer a concrete outcome over a task that died because another finished.
    outcome: tuple[str, int, str] | None = None
    for task in tasks:
        if task not in done:
            continue
        if task.cancelled():
            continue
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "⚠️  Realtime relay task failed: %s",
                clean_log_value(type(exc).__name__),
            )
            outcome = outcome or ("relay_failed", WS_1011_INTERNAL_ERROR, "realtime relay failed")
            continue
        result = task.result()
        if outcome is None or outcome[0] == "relay_failed":
            outcome = result
    return outcome or ("relay_failed", WS_1011_INTERNAL_ERROR, "realtime relay failed")


def _parse_model(websocket: WebSocket) -> tuple[str | None, str | None]:
    """Extract the single ``model`` query parameter or return an error."""
    items = websocket.query_params.multi_items()
    models = [value for key, value in items if key == "model"]
    if any(key != "model" for key, _ in items):
        return None, "only the model query parameter is supported"
    if len(models) != 1 or not models[0].strip():
        return None, "exactly one non-empty model query parameter is required"
    return models[0].strip(), None


def _upstream_rejection_message(
    exc: InvalidStatus, *, secrets: tuple[str, ...] = ()
) -> tuple[int, str]:
    """Summarize an upstream handshake refusal without leaking credentials."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        return 0, "upstream rejected the realtime handshake"
    body = getattr(response, "body", b"") or b""
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", "replace")
    else:
        text = str(body)
    text = redact_secrets(text)
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, REDACTED)
    text = clean_log_value(text, limit=300)
    message = f"upstream rejected realtime handshake: HTTP {status}"
    if text:
        message = f"{message}: {text}"
    return status, message


async def serve(
    websocket: WebSocket,
    *,
    client_id: str,
    provider_registry: Any,
    limits: RealtimeLimits | None = None,
) -> None:
    """Relay one authenticated realtime session.

    Authentication and route scoping happen in the ``verify_websocket_api_key``
    dependency before this coroutine runs; everything below is either a local
    policy refusal or one upstream session.
    """
    await websocket.accept()

    model, parse_error = _parse_model(websocket)
    if parse_error or model is None:
        await _reject(
            websocket,
            code="invalid_request",
            reason=parse_error or "invalid model",
        )
        return

    auth_context = get_request_auth_context(websocket)
    if not key_allows_model(auth_context, model):
        await _reject(
            websocket,
            error_type="invalid_request_error",
            code="model_not_allowed",
            reason="this Guardian key is restricted to a fixed model list",
        )
        return

    provider = provider_registry.get_provider_for_model(model)
    if provider is None or not getattr(provider, "enabled", False):
        await _reject(
            websocket,
            code="model_not_found",
            reason="no enabled provider serves this model",
        )
        return
    if not getattr(provider, "is_configured", False):
        await _reject(
            websocket,
            code="provider_not_configured",
            reason="the provider serving this model has no API key",
            close_code=WS_1011_INTERNAL_ERROR,
        )
        return
    if not getattr(provider, "realtime_url", None):
        await _reject(
            websocket,
            error_type="invalid_request_error",
            code="realtime_not_supported",
            reason="the provider serving this model does not configure a realtime endpoint",
        )
        return

    upstream_model = provider_registry.canonical_model_id(model)
    try:
        destination = await ensure_upstream_allowed(provider, provider.realtime_url)
    except DestinationDenied as exc:
        await _reject(
            websocket,
            code="destination_not_allowed",
            reason=f"realtime upstream is not an approved destination ({exc.reason})",
        )
        return
    except Exception as exc:  # noqa: BLE001 — policy failure must not crash the socket
        logger.warning(
            "⚠️  Realtime destination check failed: %s",
            clean_log_value(type(exc).__name__),
        )
        await _reject(
            websocket,
            code="destination_policy_unavailable",
            reason="realtime destination could not be validated",
            close_code=WS_1011_INTERNAL_ERROR,
        )
        return

    try:
        upstream_url = build_upstream_url(provider.realtime_url, upstream_model)
    except ValueError as exc:
        logger.warning("⚠️  Realtime provider URL invalid: %s", clean_log_value(exc))
        await _reject(
            websocket,
            code="provider_configuration_error",
            reason="the provider realtime endpoint is not configured correctly",
            close_code=WS_1011_INTERNAL_ERROR,
        )
        return

    active_limits = limits if limits is not None else load_limits()
    try:
        upstream = await connect_upstream(
            upstream_url,
            upstream_headers(provider),
            max_size=active_limits.max_message_bytes,
            open_timeout=active_limits.connect_timeout_seconds,
            destination=destination,
        )
    except InvalidStatus as exc:
        status, message = _upstream_rejection_message(
            exc, secrets=(str(getattr(provider, "api_key", "") or ""),)
        )
        retryable = status in (429, 503)
        logger.warning(
            "⚠️  Realtime upstream rejected handshake: client=%s provider=%s status=%s",
            clean_log_value(client_id),
            clean_log_value(provider.name),
            status,
        )
        await _send_error(
            websocket,
            _error_event(
                error_type="upstream_error",
                code="upstream_rejected",
                message=message,
                retryable=retryable,
                status=status or None,
            ),
        )
        await _close_client(websocket, WS_1011_INTERNAL_ERROR, "upstream rejected session")
        return
    except (WebSocketException, OSError, TimeoutError) as exc:
        logger.warning(
            "⚠️  Realtime upstream unavailable: client=%s provider=%s error=%s",
            clean_log_value(client_id),
            clean_log_value(provider.name),
            clean_log_value(type(exc).__name__),
        )
        await _send_error(
            websocket,
            _error_event(
                error_type="upstream_error",
                code="upstream_unavailable",
                message="realtime upstream is unavailable",
                retryable=True,
            ),
        )
        await _close_client(websocket, WS_1011_INTERNAL_ERROR, "upstream unavailable")
        return
    except Exception as exc:  # noqa: BLE001 — a failed dial is reported, not raised
        logger.warning(
            "⚠️  Realtime upstream connect failed: client=%s provider=%s error=%s",
            clean_log_value(client_id),
            clean_log_value(provider.name),
            clean_log_value(type(exc).__name__),
        )
        await _send_error(
            websocket,
            _error_event(
                error_type="upstream_error",
                code="upstream_unavailable",
                message="realtime upstream is unavailable",
                retryable=True,
            ),
        )
        await _close_client(websocket, WS_1011_INTERNAL_ERROR, "upstream unavailable")
        return

    started = time.monotonic()
    logger.info(
        "🎧 Realtime session open: client=%s model=%s provider=%s",
        clean_log_value(client_id),
        clean_log_value(model),
        clean_log_value(provider.name),
    )
    outcome = ("relay_failed", WS_1011_INTERNAL_ERROR, "realtime relay failed")
    try:
        outcome = await _relay(websocket, upstream, limits=active_limits)
    finally:
        try:
            await asyncio.wait_for(upstream.close(), timeout=_CLOSE_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — closing upstream is best-effort
            pass

    kind, code, reason = outcome
    if kind in ("message_too_large", "upstream_too_large"):
        await _send_error(
            websocket,
            _error_event(
                error_type="invalid_request_error",
                code="message_too_large",
                message="realtime frame exceeds the configured size limit",
                retryable=False,
            ),
        )
        await _close_client(websocket, WS_1009_MESSAGE_TOO_BIG, "message too large")
        close_code = WS_1009_MESSAGE_TOO_BIG
    elif kind == "upstream_closed":
        if code == WS_1009_MESSAGE_TOO_BIG:
            # websockets closes its own connection with 1009 when an upstream
            # frame exceeds max_size, so the client still gets the documented
            # error event before the close frame is forwarded.
            await _send_error(
                websocket,
                _error_event(
                    error_type="invalid_request_error",
                    code="message_too_large",
                    message="realtime frame exceeds the configured size limit",
                    retryable=False,
                ),
            )
            reason = "message too large"
        close_code = _forwardable_close_code(code)
        await _close_client(websocket, close_code, reason)
    elif kind == "idle_timeout":
        await _close_client(websocket, WS_1000_NORMAL_CLOSURE, "idle timeout")
        close_code = WS_1000_NORMAL_CLOSURE
    elif kind == "client_closed":
        # The client already left; a close attempt is a harmless no-op.
        close_code = 1000
        await _close_client(websocket, WS_1000_NORMAL_CLOSURE, "client disconnected")
    else:
        logger.warning(
            "⚠️  Realtime relay failed: client=%s model=%s reason=%s",
            clean_log_value(client_id),
            clean_log_value(model),
            clean_log_value(kind),
        )
        await _send_error(
            websocket,
            _error_event(
                error_type="server_error",
                code="relay_failed",
                message="realtime relay failed",
                retryable=False,
            ),
        )
        await _close_client(websocket, WS_1011_INTERNAL_ERROR, "realtime relay failed")
        close_code = WS_1011_INTERNAL_ERROR

    logger.info(
        "🎧 Realtime session closed: client=%s model=%s provider=%s kind=%s close_code=%s duration_ms=%.0f",
        clean_log_value(client_id),
        clean_log_value(model),
        clean_log_value(provider.name),
        clean_log_value(kind),
        close_code,
        (time.monotonic() - started) * 1000.0,
    )
