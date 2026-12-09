"""Cloud forwarding — the full upstream forwarding path for cloud routes.

Extracted from ``app.proxy.server`` as part of Phase 5 (Structural Separation).
Contains ``forward_to_cloud_provider``: streaming/non-streaming forwarding to
cloud providers with failover attempt ordering, per-key rate-limit handling,
Anthropic\u2194OpenAI translation, live usage tracking, and capture dispatch.
All external dependencies are injected once at startup via :func:`init`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from contextlib import suppress
from typing import Any

import httpx

from app.destination_policy import guarded_async_client
from app.gateway.degeneration import log_cutoff, make_detector
from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.cloud_inference.routing import CloudPolicyRequestError
from app.capture.policy import PolicyResult
from app.capture.schema import BuildContext, sanitize_upstream_model
from app.capture.stream_assembler import StreamResponseAssembler
from app.config_loader import CONFIG
from app.gateway.caretaker_client import (
    CaretakerModelLoadFailed,
    CaretakerModelNotFound,
    CaretakerUnavailable,
    CaretakerVramExceeded,
)
from app.gateway.queue_helpers import (
    request_cancel_http_exception,
    stop_background_task,
    watch_client_disconnect,
)
from app.gateway.streaming import StreamProgressWatchdog, extract_assistant_delta_text
from app.gateway.usage import OwnedStreamingResponse
from app.log_safety import clean_log_value
from app.proxy.providers import ProviderRegistry, _expand_env
from app.sse import sse_data_payload

logger = logging.getLogger("Guardian")


# ── Injected (set once at startup by init()) ─────────────────────────
_resolve_cloud_attempts = None
_prepare_cloud_candidate_request = None
_extract_cloud_response_content = None
_model_manager = None
_extract_cloud_reasoning_content = None
_extract_cloud_finish_reason = None
_guardian_debug_headers = None
_is_retryable_cloud_error = None
_sanitize_proxied_response_headers = None
_messages_contain_image_input = None
_get_cloud_key_fingerprint = None
_set_request_usage_metadata = None
_start_live_request_usage = None
_update_live_request_usage = None
_finish_live_request_usage = None
_record_request_token_usage = None
_record_usage_from_payload = None
_coerce_usage_int = None
_dispatch_capture_request_completed = None
_dispatch_capture_request_cancelled = None
_dispatch_capture_request_failed = None
_classify_capture_error = None
_sanitize_capture_error_message = None
_iter_sse_lines_with_watchdog = None
_translate_openai_error_to_anthropic = None
_translate_openai_response_to_anthropic = None
_translate_openai_stream_to_anthropic = None
_translate_chat_error_to_responses = None
_translate_chat_response_to_responses = None
_translate_openai_stream_to_responses = None
cloud_rate_limiter = None
failover_health = None
_GuardianRequestCancelled = None
STREAM_HEARTBEAT_INTERVAL_S = 15.0
_grammar_cloud_auto_convert_json = False
_grammar_cloud_strict_mode = False
_grammar_enabled = True


def init(
    *,
    resolve_cloud_attempts,
    prepare_cloud_candidate_request,
    extract_cloud_response_content,
    extract_cloud_reasoning_content,
    extract_cloud_finish_reason,
    guardian_debug_headers,
    is_retryable_cloud_error,
    sanitize_proxied_response_headers,
    messages_contain_image_input,
    get_cloud_key_fingerprint,
    set_request_usage_metadata,
    start_live_request_usage,
    update_live_request_usage,
    finish_live_request_usage,
    record_request_token_usage,
    record_usage_from_payload,
    coerce_usage_int,
    dispatch_capture_request_completed,
    dispatch_capture_request_cancelled,
    dispatch_capture_request_failed,
    classify_capture_error,
    sanitize_capture_error_message,
    iter_sse_lines_with_watchdog,
    translate_openai_error_to_anthropic,
    translate_openai_response_to_anthropic,
    translate_openai_stream_to_anthropic,
    translate_chat_error_to_responses,
    translate_chat_response_to_responses,
    translate_openai_stream_to_responses,
    rate_limiter,
    health_tracker,
    guardian_request_cancelled,
    stream_heartbeat_interval_s,
    model_manager=None,
    grammar_enabled=True,
    grammar_cloud_auto_convert_json=False,
    grammar_cloud_strict_mode=False,
) -> None:
    """Inject all dependencies. Called once at startup."""
    global _resolve_cloud_attempts, _prepare_cloud_candidate_request
    global _extract_cloud_response_content, _guardian_debug_headers
    global _is_retryable_cloud_error, _sanitize_proxied_response_headers
    global _messages_contain_image_input, _get_cloud_key_fingerprint
    global _set_request_usage_metadata, _start_live_request_usage
    global _update_live_request_usage, _finish_live_request_usage
    global _record_request_token_usage, _record_usage_from_payload, _coerce_usage_int
    global _dispatch_capture_request_completed, _dispatch_capture_request_cancelled
    global _dispatch_capture_request_failed, _classify_capture_error
    global _sanitize_capture_error_message, _iter_sse_lines_with_watchdog
    global _model_manager
    global _translate_openai_error_to_anthropic, _translate_openai_response_to_anthropic
    global _translate_openai_stream_to_anthropic
    global _translate_chat_error_to_responses, _translate_chat_response_to_responses
    global _translate_openai_stream_to_responses
    global cloud_rate_limiter, failover_health, _GuardianRequestCancelled
    global STREAM_HEARTBEAT_INTERVAL_S
    global _grammar_cloud_auto_convert_json, _grammar_cloud_strict_mode, _grammar_enabled
    global _extract_cloud_reasoning_content, _extract_cloud_finish_reason
    _resolve_cloud_attempts = resolve_cloud_attempts
    _prepare_cloud_candidate_request = prepare_cloud_candidate_request
    _extract_cloud_response_content = extract_cloud_response_content
    _extract_cloud_reasoning_content = extract_cloud_reasoning_content
    _extract_cloud_finish_reason = extract_cloud_finish_reason
    _guardian_debug_headers = guardian_debug_headers
    _is_retryable_cloud_error = is_retryable_cloud_error
    _sanitize_proxied_response_headers = sanitize_proxied_response_headers
    _messages_contain_image_input = messages_contain_image_input
    _get_cloud_key_fingerprint = get_cloud_key_fingerprint
    _set_request_usage_metadata = set_request_usage_metadata
    _start_live_request_usage = start_live_request_usage
    _update_live_request_usage = update_live_request_usage
    _finish_live_request_usage = finish_live_request_usage
    _record_request_token_usage = record_request_token_usage
    _record_usage_from_payload = record_usage_from_payload
    _coerce_usage_int = coerce_usage_int
    _dispatch_capture_request_completed = dispatch_capture_request_completed
    _dispatch_capture_request_cancelled = dispatch_capture_request_cancelled
    _dispatch_capture_request_failed = dispatch_capture_request_failed
    _classify_capture_error = classify_capture_error
    _sanitize_capture_error_message = sanitize_capture_error_message
    _model_manager = model_manager
    _iter_sse_lines_with_watchdog = iter_sse_lines_with_watchdog
    _translate_openai_error_to_anthropic = translate_openai_error_to_anthropic
    _translate_openai_response_to_anthropic = translate_openai_response_to_anthropic
    _translate_openai_stream_to_anthropic = translate_openai_stream_to_anthropic
    _translate_chat_error_to_responses = translate_chat_error_to_responses
    _translate_chat_response_to_responses = translate_chat_response_to_responses
    _translate_openai_stream_to_responses = translate_openai_stream_to_responses
    cloud_rate_limiter = rate_limiter
    failover_health = health_tracker
    _GuardianRequestCancelled = guardian_request_cancelled
    STREAM_HEARTBEAT_INTERVAL_S = stream_heartbeat_interval_s
    _grammar_enabled = grammar_enabled
    _grammar_cloud_auto_convert_json = grammar_cloud_auto_convert_json
    _grammar_cloud_strict_mode = grammar_cloud_strict_mode


# ── Remote caretaker ensure for passive failover candidates (F6) ─────────
# A failover candidate whose provider declares ``management_url`` runs its
# ensure through THAT host's caretaker before the forward — otherwise
# llama-server silently serves whatever model happens to be loaded there (it
# ignores the request's model name; the 2026-09-01 mismatch incident class,
# observed live 2026-09-23: a windows/qwen35-abliterated fallback answered
# with its loaded qwen3.5-9b).  The remote caretaker is the same daemon
# contract as the local one (NSSM on Windows vs systemd here), so this
# mirrors the TTS/STT remote-ensure pattern (speech_routing +
# ``tts._try_backend``), including the provider-file ``management_key`` over
# LAN http (firewall-restricted LAN, established F6 practice; the
# cleartext-key refusal in ``caretaker_client.build_caretaker_client`` is a
# CARETAKER_KEY local-lifecycle rule and does not apply here).

_REMOTE_ENSURE_TIMEOUT_DEFAULT_S = 120.0
_REMOTE_ENSURE_TIMEOUT_MIN_S = 30.0
_REMOTE_ENSURE_TIMEOUT_MAX_S = 600.0


def _remote_ensure_timeout_s() -> float:
    """Configured remote-ensure window (hot-reloadable, bounded).

    Reads ``failover.remote_ensure_timeout_seconds`` from global settings; a
    fresh cold load on the Windows host can take ~30-60 s, so the default
    (120 s) must exceed the local daemon ``client_timeout_seconds`` ceiling.
    Invalid/missing values fall back to the default; out-of-bounds values are
    clamped (fail-safe: a config typo cannot turn the ensure into an
    unbounded hang or an always-timed-out probe).
    """
    section = CONFIG.get("failover") if isinstance(CONFIG, dict) else None
    raw = section.get("remote_ensure_timeout_seconds") if isinstance(section, dict) else None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _REMOTE_ENSURE_TIMEOUT_DEFAULT_S
    return min(max(value, _REMOTE_ENSURE_TIMEOUT_MIN_S), _REMOTE_ENSURE_TIMEOUT_MAX_S)


def _candidate_remote_management(provider_name: str) -> tuple[str, str] | None:
    """``(management_url, management_key)`` for a passive candidate whose
    provider doc declares ``management_url``; ``None`` otherwise.

    Mirrors ``speech_routing.resolve_speech_route``: raw provider docs from
    CONFIG, ``${VAR}``-expanded, ``management_key`` falling back to
    ``api_key``.  Cloud providers declare no ``management_url`` and therefore
    never get an ensure attempt.
    """
    doc = (CONFIG.get("providers") or {}).get(provider_name) if isinstance(CONFIG, dict) else None
    if not isinstance(doc, dict):
        return None
    mgmt_url = _expand_env(str(doc.get("management_url") or "")).rstrip("/")
    if not mgmt_url:
        return None
    return mgmt_url, _expand_env(str(doc.get("management_key") or doc.get("api_key") or ""))


async def _ensure_remote_candidate(
    provider_name: str, model: str, *, _transport: httpx.AsyncBaseTransport | None = None
) -> dict:
    """POST ``/ensure`` on a passive candidate's own caretaker (remote host).

    ``model`` arrives in the failover-group form, brand-prefixed
    (``windows/<model>``); the caretaker knows the BARE model id, so the
    provider's ``brand`` prefix is stripped before the call.  Raises the same
    error taxonomy as the local caretaker client on any failure so the
    failover loop skips to the next candidate — never silently forwards to a
    host that serves a different model.  ``_transport`` is a test-only
    override (httpx.MockTransport), not part of the public contract.
    """
    resolved = _candidate_remote_management(provider_name)
    if resolved is None:  # defensive: the loop gates on this before calling
        raise CaretakerUnavailable(f"provider '{provider_name}' declares no management_url")
    mgmt_url, key = resolved
    doc = (CONFIG.get("providers") or {}).get(provider_name) or {}
    brand = str(doc.get("brand") or "")
    bare_model = model
    if brand and bare_model.startswith(f"{brand}/"):
        bare_model = bare_model[len(brand) + 1:]
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        async with guarded_async_client(
            timeout=_remote_ensure_timeout_s(),
            transport=_transport,
            purpose="remote-ensure",
            credential_owner=provider_name,
        ) as client:
            resp = await client.post(
                f"{mgmt_url}/ensure", json={"model": bare_model}, headers=headers
            )
    except httpx.HTTPError as exc:
        raise CaretakerUnavailable(mgmt_url) from exc
    if resp.status_code == 200:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and body.get("ok") is False:
            raise CaretakerModelLoadFailed(
                bare_model, str(body.get("reason") or body)[:160]
            )
        return body if isinstance(body, dict) else {}
    if resp.status_code == 404:
        raise CaretakerModelNotFound(bare_model)
    if resp.status_code == 503:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        if body.get("error") == "vram_limit_exceeded":
            raise CaretakerVramExceeded(bare_model)
        raise CaretakerModelLoadFailed(bare_model, body.get("crash_details"))
    raise CaretakerUnavailable(mgmt_url, status_code=resp.status_code)


def _derive_response_format_from_grammar(grammar: Any, json_schema: Any) -> dict[str, Any] | None:
    """Convert a JSON-targeting grammar/schema to OpenAI-native response_format.

    Returns ``None`` when the payload cannot be converted (a real GBNF
    grammar string is not convertible without a full GBNF parser).
    """
    if isinstance(json_schema, dict):
        return {"type": "json_schema", "json_schema": json_schema}
    if isinstance(grammar, str):
        try:
            parsed = json.loads(grammar)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if isinstance(parsed, dict):
            return {"type": "json_schema", "json_schema": parsed}
    return None


def _strip_cloud_grammar(body: dict[str, Any], *, allow_json_convert: bool) -> dict[str, Any]:
    """Strip GBNF/llama-server-specific grammar fields from a cloud-bound body.

    Cloud providers do not accept GBNF grammar strings or llama-server's
    ``json_schema`` field. OpenAI-native ``response_format`` is preserved
    as-is. When ``allow_json_convert`` is True, a JSON-targeting grammar
    or schema is converted to the OpenAI-native ``response_format`` form.
    """
    if not isinstance(body, dict):
        return body
    stripped = dict(body)
    grammar = stripped.pop("grammar", None)
    json_schema = stripped.pop("json_schema", None)
    if allow_json_convert and (grammar is not None or json_schema is not None):
        converted = _derive_response_format_from_grammar(grammar, json_schema)
        if converted is not None and "response_format" not in stripped:
            stripped["response_format"] = converted
    return stripped


def _extract_cloud_native_finish_reason(payload: Any) -> str | None:
    """Extract the provider-reported native stop reason from a response.

    OpenRouter reports ``choices[0].native_finish_reason`` alongside the
    OpenAI-normalized ``finish_reason``; plain OpenAI-compatible backends
    (llama.cpp, NVIDIA, …) omit it.  Returns None when absent.
    """
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0] if isinstance(choices[0], dict) else {}
        native = choice.get("native_finish_reason")
        if isinstance(native, str) and native:
            return native
        message = choice.get("message")
        if isinstance(message, dict):
            native = message.get("native_finish_reason")
            if isinstance(native, str) and native:
                return native
    return None


def _extract_cloud_usage_mirror(payload: Any) -> dict[str, Any]:
    """Mirror rich upstream usage fields from a non-streaming response.

    Returns a dict with any of ``completion_tokens_details``,
    ``native_tokens_reasoning``, ``native_tokens_cached``, ``cost``,
    ``provider_name`` and ``upstream_model`` — only the keys the upstream
    actually reported.
    """
    mirror: dict[str, Any] = {}
    if not isinstance(payload, dict):
        return mirror
    usage = payload.get("usage")
    if isinstance(usage, dict):
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict) and details:
            mirror["completion_tokens_details"] = details
        ntr = usage.get("native_tokens_reasoning")
        # math.isfinite guards JSON 1e999 → inf: int(inf) raises OverflowError,
        # which would turn an already-successful 200 into a client-facing
        # failure (review finding).
        if isinstance(ntr, (int, float)) and not isinstance(ntr, bool) and math.isfinite(ntr):
            mirror["native_tokens_reasoning"] = int(ntr)
        ntc = usage.get("native_tokens_cached")
        if isinstance(ntc, (int, float)) and not isinstance(ntc, bool) and math.isfinite(ntc):
            mirror["native_tokens_cached"] = int(ntc)
        cost = usage.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost):
            mirror["cost"] = float(cost)
    reported_provider = payload.get("provider")
    if isinstance(reported_provider, str) and reported_provider:
        mirror["provider_name"] = reported_provider
    # Provider-reported served model id (issue #127), the non-streaming twin
    # of the stream assembler's capture.  Only a usable identifier is kept.
    reported_model = sanitize_upstream_model(payload.get("model"))
    if reported_model is not None:
        mirror["upstream_model"] = reported_model
    return mirror


def _live_output_chars_delta(payload: object) -> int:
    """Return the assistant-text characters carried by one parsed SSE payload.

    Covers the three SSE envelopes the cloud streaming paths emit: an OpenAI
    chat chunk (pass-through), an Anthropic ``content_block_delta`` and a
    Responses text/reasoning delta (both translated). Only text the client
    receives as assistant output counts — control events, usage reports and
    tool-call argument fragments do not, matching the local path, which counts
    ``content``/``reasoning_content`` deltas through
    :func:`app.gateway.streaming.extract_assistant_delta_text`.
    """
    if not isinstance(payload, dict):
        return 0
    delta = payload.get("delta")
    if isinstance(delta, str):
        # Responses: response.output_text.delta / response.reasoning_text.delta.
        return len(delta)
    if isinstance(delta, dict):
        # Anthropic: content_block_delta carries text_delta/thinking_delta;
        # signature_delta/input_json_delta carry no assistant text.
        text = delta.get("text") or delta.get("thinking")
        if isinstance(text, str) and text:
            return len(text)
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        choice_delta = choices[0].get("delta")
        if isinstance(choice_delta, dict):
            return len(extract_assistant_delta_text(choice_delta))
    return 0


def _sse_data_payload(line: str) -> str | None:
    """Return the payload of one ordinary SSE data line, ``None`` for the rest.

    The rule itself lives in one place — :func:`app.sse.sse_data_payload`,
    importable from ``app.capture`` without the cycle that kept a third copy
    alive (issue #133).  This name stays as the cloud-forwarding seam because
    both consumers here (the model sniffer and the degeneration guard) call it
    and ``tests/unit/test_cloud_forwarding.py`` pins the rule through it; it
    holds no rule of its own, so the copies cannot drift apart again.
    """
    return sse_data_payload(line)


def _reported_model_from_line(line: str) -> str | None:
    """Return the usable provider-reported model id of one raw SSE line.

    Only the real ``data: [DONE]`` sentinel is skipped: a JSON chunk whose
    content happens to spell ``[DONE]`` is an ordinary data line and may carry
    the model (review finding on PR #128: a substring test dropped exactly
    those chunks, losing their model id).
    """
    payload = _sse_data_payload(line)
    if payload is None:
        return None
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return sanitize_upstream_model(data.get("model"))


class _CloudClientDisconnected(Exception):
    """Internal signal: the downstream client vanished mid-upstream-call.

    Converted to the canonical 499 ``request_cancelled`` HTTP contract at the
    forward boundary — deliberately NOT funneled through the failover loop's
    generic failure handling, since the provider never failed (there is no
    upstream answer to record) and must not be health-penalized.
    """

    def __init__(self, request_id: str | None, reason: str) -> None:
        super().__init__(reason)
        self.request_id = request_id or ""
        self.reason = reason


#: Endpoints whose successful responses must contain a ``choices`` list.
#: ``embeddings`` answers with a ``data`` list — different contract, excluded.
#: ``responses`` ingress is translated to chat/completions upstream, so the
#: upstream answer still carries ``choices``.
_CHOICES_REQUIRED_PATHS = frozenset({"chat/completions", "completions", "messages", "responses"})

#: Terminal Responses SSE event types whose payload carries the full response
#: object (including usage) — used for live usage extraction in the stream.
_TERMINAL_RESPONSE_EVENTS = ("response.completed", "response.incomplete")


def _detect_upstream_invalid_response(path: str, payload: Any) -> str | None:
    """Return a reason string when an HTTP-200 body is not a usable completion.

    Two upstream failure shapes pass through as HTTP 200 today (setup-agent
    handoff, 2026-09-09): OpenRouter embeds per-choice errors
    (``choices[].error``) and some providers return a body with no ``choices``
    at all.  Callers cannot distinguish "empty answer" from "provider down"
    without bespoke parsing, so the gateway surfaces a real 502 instead.
    """
    if not isinstance(payload, dict):
        return "upstream response is not a JSON object"
    if path in _CHOICES_REQUIRED_PATHS and "choices" not in payload:
        return "upstream response has no choices"
    choices = payload.get("choices")
    if isinstance(choices, list) and isinstance(choices[0], dict):
        err = choices[0].get("error")
        if isinstance(err, dict):
            return (
                f"upstream embedded error {err.get('code')}: "
                f"{err.get('error_type') or err.get('message') or 'unknown'}"
            )
    return None


async def forward_to_cloud_provider(
    path: str,
    body: bytes,
    json_body: dict[str, Any],
    model_name: str,
    request: Request,
    client_id: str,
    *,
    capture_ctx: BuildContext | None = None,
    capture_policy_result: PolicyResult | None = None,
    cloud_request_id: str | None = None,
    cloud_capture_start_time: float | None = None,
) -> Response:
    """Forward an inference request to a cloud LLM provider.

    Cloud requests bypass the VRAM scheduler, model switch logic, and inference
    queue — the cloud API handles its own rate limiting and concurrency.
    Streaming responses are proxied in real-time so SSE tokens reach the client
    without buffering.

    Supports three routing modes:
    - **Global cloud models** (e.g. ``openai/gpt-4o``): routed via the
      ``ProviderRegistry`` using the provider's global API key from settings.yaml.
    - **Cloud addresses** (e.g. ``openrouter/deepseek/deepseek-v4-flash-0731``):
      routed via the dynamic ``CloudModelCatalog`` using the provider's settings
      API key, gated on the requesting key's ``cloud_gateway_access``.
    - **Failover groups** (``failover/{group}``): tries each provider
      candidate configured for *group* in health-ordered priority, skipping a
      candidate that is currently tripped (see :mod:`app.proxy.failover`) and
      falling through to the next one on a connection failure or retryable
      upstream error (429/5xx). A successful response resets that candidate's
      health so Guardian prefers it again once it recovers.
    """
    requires_vision = _messages_contain_image_input(json_body.get("messages", []))
    attempts, failover_group = _resolve_cloud_attempts(
        model_name,
        request,
        client_id,
        requires_vision=requires_vision,
    )

    # ── Grammar-Constrained Decoding (GCD): cloud path ──────────────
    # Cloud providers do not accept GBNF grammar strings or llama-server's
    # ``json_schema`` field. Strip them (or, in strict mode, reject the
    # request outright). OpenAI-native ``response_format`` is preserved.
    if "grammar" in json_body or "json_schema" in json_body:
        # Kill-switch takes precedence over strict-mode and auto-convert: when
        # ``grammar.enabled`` is false, strip unconditionally on both local and
        # cloud paths (per settings.yaml) — never 400 in kill-switch mode.
        if not _grammar_enabled:
            json_body = _strip_cloud_grammar(json_body, allow_json_convert=False)
        elif _grammar_cloud_strict_mode:
            provider_name = attempts[0][0].name if attempts else "cloud provider"
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Grammar-Constrained Decoding is not supported by cloud provider "
                    f"'{provider_name}'. Use OpenAI-native `response_format` instead, "
                    f"or enable grammar.cloud_auto_convert_json for JSON-targeting grammars."
                ),
            )
        else:
            json_body = _strip_cloud_grammar(
                json_body,
                allow_json_convert=_grammar_cloud_auto_convert_json,
            )
    cloud_key_fingerprint = _get_cloud_key_fingerprint(request, client_id)

    is_stream = bool(json_body.get("stream", False))
    _set_request_usage_metadata(request, model=model_name, streamed=is_stream)
    _start_live_request_usage(request)
    stream_http_client: httpx.AsyncClient | None = None

    # Track cloud capture metadata
    _cloud_capture_attempts = 0

    # ── Responses bridge support (lazy import, routing.py pattern) ──────
    # Used below to (1) reject unsupported Responses requests with a
    # client-actionable 400 instead of forwarding upstream, and (2) translate
    # upstream errors back into the Responses error envelope.
    from app.proxy.responses_bridge import (
        ResponsesRequestError,
        translate_chat_error_to_responses as _responses_error_fn,
    )

    # Original ingress body, captured before the per-candidate preparation
    # rebinds ``json_body`` to the translated chat body on the streaming
    # path — used to echo Responses request parameters on the streamed
    # response.completed object.
    responses_source_body = json_body if path == "responses" else None

    for attempt_index, (provider, upstream_model) in enumerate(attempts):
        is_last_attempt = attempt_index == len(attempts) - 1

        # ── Failover-candidate lifecycle (F6 cross-host) ────────────────────
        # A candidate's backend must actually serve the requested model BEFORE
        # the forward, or llama-server silently serves whatever model happens
        # to be loaded there (it ignores the request's model name; the
        # 2026-09-01 mismatch incident class).
        #
        # - managed candidate: THIS gateway's own llama-server — its lifecycle
        #   runs via the local caretaker first (ensure_backend is idempotent:
        #   no-op fast-path when the backend already serves the model, and
        #   raises on load failure).
        # - passive candidate whose provider declares management_url: the SAME
        #   caretaker daemon contract on that host — remote ensure via
        #   ``_ensure_remote_candidate`` (Windows NSSM caretaker, F6).
        # Either failure skips to the next candidate exactly like a failed
        # cloud send; on the last attempt it surfaces 503 (model_load_failed).
        ensure_error: Exception | None = None
        if getattr(provider, "managed", False):
            from app.gateway import caretaker_runtime

            try:
                await caretaker_runtime.ensure_backend(
                    model=upstream_model,
                    local_fallback=lambda: _model_manager.switch_model(upstream_model),
                )
            except Exception as exc:
                ensure_error = exc
        elif _candidate_remote_management(provider.name) is not None:
            try:
                await _ensure_remote_candidate(provider.name, upstream_model)
            except Exception as exc:
                ensure_error = exc

        if ensure_error is not None:
            logger.warning(
                "🔀 Failover: %s candidate '%s/%s' could not be ensured (%s) — next candidate",
                "local" if getattr(provider, "managed", False) else "remote",
                provider.name, clean_log_value(upstream_model), clean_log_value(ensure_error),
            )
            if not is_last_attempt:
                continue
            _finish_live_request_usage(request, status_code=503, response_bytes=0)
            _dispatch_capture_request_failed(
                capture_ctx,
                error_code="model_load_failed",
                http_status=503,
                sanitized_message=f"failover candidate failed to load: {upstream_model}",
                queue_wait_ms=0,
                duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                attempts=attempt_index + 1,
                policy_result=capture_policy_result,
            ) if capture_ctx is not None else None
            raise HTTPException(
                status_code=503,
                detail=f"Failover candidate '{upstream_model}' failed to load: {ensure_error}",
            )

        # Capture: record the resolved provider on the capture context (C11)
        # so every terminal event for this request reports which provider
        # actually served it (failover candidates update it per attempt).
        if capture_ctx is not None:
            try:
                capture_ctx.provider = provider.name
            except Exception:
                pass
        # ── Responses request translation failure → client 400 ──────────
        # Unsupported Responses features (previous_response_id, item_reference,
        # input_file, …) raise ResponsesRequestError inside the per-candidate
        # preparation.  The error is deterministic — every candidate would fail
        # identically — so return immediately without forwarding upstream.
        try:
            effective_path, candidate_json_body, candidate_body, needs_translation = (
                _prepare_cloud_candidate_request(provider, upstream_model, path, json_body, cloud_key_fingerprint)
            )
        except CloudPolicyRequestError as exc:
            _finish_live_request_usage(request, status_code=400, response_bytes=0)
            _dispatch_capture_request_failed(
                capture_ctx,
                error_code="service_tier_policy_conflict",
                http_status=400,
                sanitized_message=str(exc),
                queue_wait_ms=0,
                duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                attempts=attempt_index + 1,
                policy_result=capture_policy_result,
            ) if capture_ctx is not None else None
            raise HTTPException(status_code=400, detail={
                "error": "service_tier_policy_conflict", "message": str(exc),
            }) from exc
        except ResponsesRequestError as exc:
            logger.info(
                "🌉 Responses bridge: rejecting /v1/responses request for '%s': %s",
                clean_log_value(model_name), clean_log_value(exc),
            )
            _finish_live_request_usage(request, status_code=400, response_bytes=0)
            _dispatch_capture_request_failed(
                capture_ctx,
                error_code="responses_request_unsupported",
                http_status=400,
                sanitized_message=str(exc),
                queue_wait_ms=0,
                duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                attempts=attempt_index + 1,
                policy_result=capture_policy_result,
            ) if capture_ctx is not None else None
            error_payload = _responses_error_fn(400, str(exc))
            return Response(
                content=json.dumps(error_payload).encode("utf-8"),
                status_code=400,
                headers={"Content-Type": "application/json"},
            )

        if needs_translation:
            logger.info(
                "🌉 Anthropic→OpenAI bridge: translating /v1/messages for provider '%s'",
                provider.name,
            )

        forward_headers = ProviderRegistry.build_forward_headers(provider, cloud_key_fingerprint, app_name=client_id)
        forward_url = ProviderRegistry.build_forward_url(provider, effective_path)
        timeout = httpx.Timeout(provider.timeout_seconds, connect=15.0)

        if failover_group is not None:
            logger.info(
                "🔀 Failover group '%s': attempt %d/%d via '%s'",
                clean_log_value(failover_group),
                attempt_index + 1,
                len(attempts),
                provider.name,
            )
        logger.info(
            "☁️  Cloud route: client '%s' → %s /v1/%s (model: %s, stream: %s)",
            clean_log_value(client_id),
            provider.name,
            clean_log_value(path),
            clean_log_value(model_name),
            is_stream,
        )

        if is_stream:
            stream_client: httpx.AsyncClient | None = None

            async def send_stream_request() -> httpx.Response:
                nonlocal stream_client
                stream_client = guarded_async_client(
                    timeout=timeout,
                    purpose="cloud-forward",
                    credential_owner=provider.name,
                )
                req = stream_client.build_request(
                    "POST",
                    forward_url,
                    content=candidate_body,
                    headers=forward_headers,
                )
                return await stream_client.send(req, stream=True)

            async def read_stream_rate_limit(response: httpx.Response) -> str:
                nonlocal stream_client
                try:
                    body_bytes = await response.aread()
                finally:
                    try:
                        await response.aclose()
                    finally:
                        if stream_client is not None:
                            await stream_client.aclose()
                            stream_client = None
                return body_bytes.decode("utf-8", errors="replace")

            try:
                resp = await cloud_rate_limiter.execute_with_retry(
                    cloud_key_fingerprint,
                    provider.name,
                    send_stream_request,
                    on_429=read_stream_rate_limit,
                    retry_429=failover_group is None,
                )
            except Exception as e:
                if stream_client is not None:
                    await stream_client.aclose()
                failover_health.record_failure(provider.name, upstream_model)
                logger.error(
                    "☁️  Cloud provider '%s' request failed (attempt %d/%d): %s",
                    provider.name, attempt_index + 1, len(attempts), e,
                )
                if not is_last_attempt:
                    _cloud_capture_attempts = attempt_index + 1
                    continue
                _finish_live_request_usage(request, status_code=502, response_bytes=0)
                _dispatch_capture_request_failed(
                    capture_ctx,
                    error_code=_classify_capture_error(e),
                    http_status=502,
                    sanitized_message=_sanitize_capture_error_message(e),
                    queue_wait_ms=0,
                    duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                    attempts=_cloud_capture_attempts,
                    policy_result=capture_policy_result,
                ) if capture_ctx is not None else None
                raise HTTPException(status_code=502, detail=f"Cloud provider request failed: {e}")

            # ── Failover 429 probe: wait and retry once before falling through ──
            # When a failover candidate returns HTTP 429, the priority source
            # (e.g. NVIDIA's free tier) gets one more chance after a 60s wait.
            # Concurrent requests skip the rate-limited candidate and go
            # directly to the next one (OR), keeping them responsive.
            # Skipped when cloud_retry.enabled=false (agent harness owns 429s).
            if (
                getattr(resp, "status_code", 0) == 429
                and failover_group is not None
                and not is_last_attempt
                and cloud_rate_limiter.config.enabled
            ):
                _probe_wait = failover_health._rate_limit_cooldown_seconds
                logger.info(
                    "⏳ Failover 429: '%s' rate-limited; waiting %.0fs before one retry...",
                    provider.name, _probe_wait,
                )
                failover_health.record_rate_limited(provider.name, upstream_model)
                await asyncio.sleep(_probe_wait)
                failover_health.clear_rate_limit(provider.name, upstream_model)
                resp = await cloud_rate_limiter.execute_with_retry(
                    cloud_key_fingerprint,
                    provider.name,
                    send_stream_request,
                    on_429=read_stream_rate_limit,
                    retry_429=False,
                )

            stream_http_client = stream_client

            # ── Error translation for Anthropic clients ───────────────────
            # If the upstream provider returned an error (non-SSE body), translate
            # it to Anthropic error format instead of trying to stream it.
            if resp.status_code >= 400:
                body_bytes = await resp.aread()
                await resp.aclose()
                if stream_http_client is not None:
                    await stream_http_client.aclose()
                if resp.status_code != 429:
                    # 429 (rate limited) does not count against a provider's
                    # health — Claude Code already retries these itself and
                    # the provider is usually fine, just busy.
                    failover_health.record_failure(provider.name, upstream_model)
                else:
                    # Mark provider as rate-limited so concurrent requests
                    # skip it and fall through to the next candidate directly.
                    failover_health.record_rate_limited(provider.name, upstream_model)
                if _is_retryable_cloud_error(resp.status_code, body_bytes.decode("utf-8", errors="replace")) and not is_last_attempt:
                    logger.warning(
                        "☁️  Cloud provider '%s' returned %s after local retry budget "
                        "(attempt %d/%d); trying next candidate",
                        provider.name, resp.status_code, attempt_index + 1, len(attempts),
                    )
                    continue
                _finish_live_request_usage(request, status_code=resp.status_code, response_bytes=len(body_bytes))
                # ── Capture: request_failed (streaming HTTP error) ──
                _dispatch_capture_request_failed(
                    capture_ctx,
                    error_code=f"cloud_http_{resp.status_code}",
                    http_status=resp.status_code,
                    sanitized_message=f"Cloud provider returned HTTP {resp.status_code}",
                    queue_wait_ms=0,
                    duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                    attempts=_cloud_capture_attempts,
                    policy_result=capture_policy_result,
                ) if capture_ctx is not None else None
                if needs_translation:
                    try:
                        error_payload = json.loads(body_bytes)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        error_payload = body_bytes.decode("utf-8", errors="replace")
                    anthropic_error = _translate_openai_error_to_anthropic(resp.status_code, error_payload)
                    logger.warning(
                        "🌉 Anthropic bridge: translated %s error from %s: %s",
                        resp.status_code,
                        provider.name,
                        anthropic_error["error"]["message"][:200],
                    )
                    return Response(
                        content=json.dumps(anthropic_error).encode("utf-8"),
                        status_code=resp.status_code,
                        headers={"Content-Type": "application/json"},
                    )
                if path == "responses":
                    # Same treatment as the Anthropic branch: upstream errors
                    # on a streaming request carry a non-SSE JSON body —
                    # translate it into the Responses error envelope.
                    try:
                        error_payload = json.loads(body_bytes)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        error_payload = body_bytes.decode("utf-8", errors="replace")
                    responses_error = _translate_chat_error_to_responses(
                        resp.status_code, error_payload
                    )
                    logger.warning(
                        "🌉 Responses bridge: translated %s error from %s: %s",
                        resp.status_code,
                        provider.name,
                        responses_error["error"]["message"][:200],
                    )
                    return Response(
                        content=json.dumps(responses_error).encode("utf-8"),
                        status_code=resp.status_code,
                        headers={"Content-Type": "application/json"},
                    )
                return Response(
                    content=body_bytes,
                    status_code=resp.status_code,
                    headers={
                        **_sanitize_proxied_response_headers(resp.headers),
                        **_guardian_debug_headers(provider, upstream_model, failover_group),
                    },
                )

            # Success — this candidate wins. Bind the winning json_body and
            # fall through to the streaming response construction below.
            failover_health.record_success(provider.name, upstream_model)
            # Winning 1-based attempt for capture events: the streaming branch
            # breaks out here, before the non-streaming capture block (which
            # sets the counter), so a first-attempt streaming success would
            # otherwise report attempts=0.
            _cloud_capture_attempts = attempt_index + 1
            json_body = candidate_json_body
            break

        # Non-streaming
        async with guarded_async_client(
            timeout=timeout,
            purpose="cloud-forward",
            credential_owner=provider.name,
        ) as non_stream_http_client:
            async def send_non_stream_request() -> httpx.Response:
                return await non_stream_http_client.post(
                    forward_url,
                    content=candidate_body,
                    headers=forward_headers,
                )

            # G2 (2026-09-02): cloud routes bypass the inference queue, so the
            # local-path disconnect watcher never runs here — a downstream
            # abort used to leave the upstream call running to completion as
            # an orphan (live repro 2026-09-02: client killed at +8 s, the
            # upstream call kept burning tokens for another 56 s to full
            # completion). Race the upstream call against a lightweight
            # client-disconnect watcher and abort the upstream on disconnect.
            disconnect_event: asyncio.Event = asyncio.Event()
            disconnect_watcher = asyncio.create_task(
                watch_client_disconnect(request, disconnect_event)
            )
            try:
                upstream_task = asyncio.create_task(
                    cloud_rate_limiter.execute_with_retry(
                        cloud_key_fingerprint,
                        provider.name,
                        send_non_stream_request,
                        retry_429=failover_group is None,
                    )
                )
                done, _pending = await asyncio.wait(
                    {upstream_task, disconnect_watcher},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if upstream_task not in done and disconnect_event.is_set():
                    # Downstream client disconnected mid-flight: cancel the
                    # upstream request instead of letting it run to completion.
                    logger.info(
                        "☁️  Cloud provider '%s': downstream client disconnected "
                        "mid-call — aborting upstream request (attempt %d/%d)",
                        provider.name,
                        attempt_index + 1,
                        len(attempts),
                    )
                    upstream_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await upstream_task
                    _finish_live_request_usage(request, status_code=499, response_bytes=0)
                    if capture_ctx is not None:
                        _dispatch_capture_request_cancelled(
                            capture_ctx,
                            cancel_reason="client_disconnect",
                            duration_ms=(
                                (time.monotonic() - cloud_capture_start_time) * 1000
                                if cloud_capture_start_time
                                else None
                            ),
                            attempts=attempt_index + 1,
                            policy_result=capture_policy_result,
                        )
                    raise _CloudClientDisconnected(cloud_request_id, "client_disconnect")
                if upstream_task in done:
                    resp = upstream_task.result()
                else:
                    # Watcher exited without a disconnect signal (a request
                    # object without a receive channel — test doubles): fall
                    # back to awaiting the upstream call to completion, the
                    # legacy pre-G2 behavior. NOTE: Task.result() is NOT
                    # awaitable — it raises InvalidStateError on a pending
                    # task, so this branch must await.
                    resp = await upstream_task
            except _CloudClientDisconnected as exc:
                raise request_cancel_http_exception(exc.request_id, exc.reason) from None
            except Exception as e:
                failover_health.record_failure(provider.name, upstream_model)
                logger.error(
                    "☁️  Cloud provider '%s' request failed (attempt %d/%d): %s",
                    provider.name, attempt_index + 1, len(attempts), e,
                )
                if not is_last_attempt:
                    _cloud_capture_attempts = attempt_index + 1
                    continue
                _finish_live_request_usage(request, status_code=502, response_bytes=0)
                _dispatch_capture_request_failed(
                    capture_ctx,
                    error_code=_classify_capture_error(e),
                    http_status=502,
                    sanitized_message=_sanitize_capture_error_message(e),
                    queue_wait_ms=0,
                    duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                    attempts=_cloud_capture_attempts,
                    policy_result=capture_policy_result,
                ) if capture_ctx is not None else None
                raise HTTPException(status_code=502, detail=f"Cloud provider request failed: {e}")
            finally:
                # The watcher's job is done once the upstream call resolved
                # (or the attempt exited): stop it so no poll loop leaks
                # across the remaining attempt body or the next attempt.
                await stop_background_task(disconnect_watcher)

            # ── Failover 429 probe: wait and retry once before falling through ──
            # Skipped when cloud_retry.enabled=false (agent harness owns 429s).
            if (
                getattr(resp, "status_code", 0) == 429
                and failover_group is not None
                and not is_last_attempt
                and cloud_rate_limiter.config.enabled
            ):
                _probe_wait = failover_health._rate_limit_cooldown_seconds
                logger.info(
                    "⏳ Failover 429: '%s' rate-limited; waiting %.0fs before one retry...",
                    provider.name, _probe_wait,
                )
                failover_health.record_rate_limited(provider.name, upstream_model)
                await asyncio.sleep(_probe_wait)
                failover_health.clear_rate_limit(provider.name, upstream_model)
                resp = await cloud_rate_limiter.execute_with_retry(
                    cloud_key_fingerprint,
                    provider.name,
                    send_non_stream_request,
                    retry_429=False,
                )

            if (
                resp.status_code >= 400
                and _is_retryable_cloud_error(resp.status_code, resp.text)
                and not is_last_attempt
            ):
                if resp.status_code != 429:
                    failover_health.record_failure(provider.name, upstream_model)
                else:
                    failover_health.record_rate_limited(provider.name, upstream_model)
                logger.warning(
                    "☁️  Cloud provider '%s' returned %s after local retry budget "
                    "(attempt %d/%d); trying next candidate",
                    provider.name, resp.status_code, attempt_index + 1, len(attempts),
                )
                continue

            if resp.status_code < 400:
                failover_health.record_success(provider.name, upstream_model)
            elif resp.status_code != 429:
                # 429 (rate limited) does not count against a provider's health
                # — Claude Code already retries these itself and the provider is
                # usually fine, just busy.
                failover_health.record_failure(provider.name, upstream_model)

            # Record token usage from response payload
            try:
                payload = resp.json()
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = None
            _record_usage_from_payload(client_id, f"/v1/{path}", model_name, payload, request=request)

            # ── Capture: request_completed or request_failed (non-streaming) ──
            _cloud_capture_attempts = attempt_index + 1
            _cloud_capture_duration_ms = (
                (time.monotonic() - cloud_capture_start_time) * 1000
                if cloud_capture_start_time else None
            )
            if resp.status_code >= 400:
                _dispatch_capture_request_failed(
                    capture_ctx,
                    error_code=f"cloud_http_{resp.status_code}",
                    http_status=resp.status_code,
                    sanitized_message=f"Cloud provider returned HTTP {resp.status_code}",
                    queue_wait_ms=0,
                    duration_ms=_cloud_capture_duration_ms,
                    attempts=_cloud_capture_attempts,
                    policy_result=capture_policy_result,
                ) if capture_ctx is not None else None
            else:
                # HTTP 200 with a non-completion body: surface a REAL error
                # instead of passing 200-with-garbage through (setup-agent
                # handoff, 2026-09-09 — nemotron 200+null+embedded error,
                # poolside body without choices).
                _upstream_invalid = _detect_upstream_invalid_response(path, payload)
                if _upstream_invalid is not None:
                    _dispatch_capture_request_failed(
                        capture_ctx,
                        error_code="upstream_invalid_response",
                        http_status=502,
                        sanitized_message=f"Upstream answered 200 but body is not a usable completion: {_upstream_invalid}",
                        queue_wait_ms=0,
                        duration_ms=_cloud_capture_duration_ms,
                        attempts=_cloud_capture_attempts,
                        policy_result=capture_policy_result,
                    ) if capture_ctx is not None else None
                    logger.warning(
                        "⚠️  Upstream '%s' answered 200 with an unusable body (%s); returning 502",
                        clean_log_value(model_name),
                        clean_log_value(_upstream_invalid),
                    )
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "error": "upstream_invalid_response",
                            "message": _upstream_invalid,
                        },
                    )
                _cloud_degeneration_cut = False
                _cloud_content, _cloud_tool_calls = _extract_cloud_response_content(payload)
                # Reasoning is always captured separately from content, and
                # content stays null when the model returned null content
                # (e.g. OpenRouter puts reasoning at message.reasoning).
                _cloud_reasoning = _extract_cloud_reasoning_content(payload)
                _cloud_finish_reason = _extract_cloud_finish_reason(payload)
                # ── Degeneration guard (non-stream): trim a repetition loop ──
                _deg_content = _cloud_content or ""
                if _deg_content:
                    _deg_det = make_detector()
                    _deg_v = _deg_det.run_full(_deg_content)
                    if _deg_v is not None:
                        _cloud_degeneration_cut = True
                        _deg_cut = len(_deg_content) - _deg_v.cut_from_end
                        _deg_marked = _deg_content[:_deg_cut]
                        _deg_marker = _deg_det.marker_delta()
                        if _deg_marker:
                            _deg_marked += _deg_marker
                        try:
                            payload["choices"][0]["message"]["content"] = _deg_marked
                            payload["choices"][0]["finish_reason"] = "length"
                        except (KeyError, IndexError, TypeError):
                            pass
                        _cloud_finish_reason = "length"
                        log_cutoff(model_name, _deg_v)
                _cloud_native_finish_reason = _extract_cloud_native_finish_reason(payload)
                _cloud_usage_mirror = _extract_cloud_usage_mirror(payload)
                # Token counts, None-safe and int-coerced (C2): a missing or
                # malformed usage object must not raise here (which would
                # silently drop the whole completed event) nor leak floats.
                _cloud_usage = payload.get("usage") if isinstance(payload, dict) else None
                _cloud_usage = _cloud_usage if isinstance(_cloud_usage, dict) else {}
                _cloud_prompt_tokens = _coerce_usage_int(
                    _cloud_usage.get("prompt_tokens", _cloud_usage.get("input_tokens", 0))
                )
                _cloud_completion_tokens = _coerce_usage_int(
                    _cloud_usage.get("completion_tokens", _cloud_usage.get("output_tokens", 0))
                )
                _dispatch_capture_request_completed(
                    capture_ctx,
                    policy_result=capture_policy_result,
                    response_content=_cloud_content,
                    tool_calls=_cloud_tool_calls,
                    reasoning_content=_cloud_reasoning,
                    finish_reason=_cloud_finish_reason,
                    native_finish_reason=_cloud_native_finish_reason,
                    prompt_tokens=_cloud_prompt_tokens,
                    completion_tokens=_cloud_completion_tokens,
                    completion_tokens_details=_cloud_usage_mirror.get("completion_tokens_details"),
                    native_tokens_reasoning=_cloud_usage_mirror.get("native_tokens_reasoning"),
                    native_tokens_cached=_cloud_usage_mirror.get("native_tokens_cached"),
                    cost=_cloud_usage_mirror.get("cost"),
                    provider_name=_cloud_usage_mirror.get("provider_name"),
                    upstream_model=_cloud_usage_mirror.get("upstream_model"),
                    http_status=resp.status_code,
                    degeneration_cutoff=_cloud_degeneration_cut,
                    streamed=False,
                    # Non-streaming cloud request: neither leg streamed.
                    streamed_ingress=False,
                    streamed_upstream=False,
                    incomplete=(_cloud_finish_reason is None or _cloud_finish_reason == "null"),
                    attempts=_cloud_capture_attempts,
                    duration_ms=_cloud_capture_duration_ms,
                ) if capture_ctx is not None else None

            debug_headers = _guardian_debug_headers(provider, upstream_model, failover_group)
            # Suffix the client-visible model field with the winning provider on
            # failover routes only, so an ambiguous "which provider answered?"
            # is resolvable from the response body itself.
            response_model_name = f"{model_name}@{provider.name}" if failover_group else model_name

            # ── Anthropic response translation (non-streaming) ───────────
            if needs_translation and payload and isinstance(payload, dict):
                # Translate errors first
                if resp.status_code >= 400:
                    anthropic_error = _translate_openai_error_to_anthropic(resp.status_code, payload)
                    return Response(
                        content=json.dumps(anthropic_error).encode("utf-8"),
                        status_code=resp.status_code,
                        headers={"Content-Type": "application/json", **debug_headers},
                    )
                anthropic_response = _translate_openai_response_to_anthropic(
                    payload,
                    response_model_name,
                    request_stop_sequences=candidate_json_body.get("stop_sequences"),
                )
                translated_content = json.dumps(anthropic_response).encode("utf-8")
                return Response(
                    content=translated_content,
                    status_code=resp.status_code,
                    headers={"Content-Type": "application/json", **debug_headers},
                )

            # ── Responses response translation (non-streaming) ───────────
            # Mutually exclusive with the Anthropic branch above: for
            # path == "responses" needs_translation (Anthropic) is False.
            if path == "responses" and payload and isinstance(payload, dict):
                if resp.status_code >= 400:
                    responses_error = _translate_chat_error_to_responses(
                        resp.status_code, payload
                    )
                    return Response(
                        content=json.dumps(responses_error).encode("utf-8"),
                        status_code=resp.status_code,
                        headers={"Content-Type": "application/json", **debug_headers},
                    )
                responses_response = _translate_chat_response_to_responses(
                    payload,
                    response_model_name,
                    source_body=json_body,
                )
                return Response(
                    content=json.dumps(responses_response).encode("utf-8"),
                    status_code=resp.status_code,
                    headers={"Content-Type": "application/json", **debug_headers},
                )

            response_content = resp.content
            if (getattr(provider, "service_tier_policy", "disabled") == "lowest_cost"
                    and resp.status_code < 400 and isinstance(payload, dict) and "model" in payload
                    and "error" not in payload and payload.get("type") != "error"):
                # :floor is upstream routing syntax, not a new client model.
                payload["model"] = response_model_name
                response_content = json.dumps(payload).encode("utf-8")
            return Response(
                content=response_content,
                status_code=resp.status_code,
                headers={**_sanitize_proxied_response_headers(resp.headers), **debug_headers},
            )

    if stream_http_client is None:
        _finish_live_request_usage(request, status_code=502, response_bytes=0)
        raise HTTPException(status_code=502, detail="Cloud streaming client was not initialized")
    stream_response_client = stream_http_client

    # ── Streaming response construction ─────────────────────────────────
    # Only reached after a successful `break` in the streaming branch above —
    # the non-streaming branch always returns from within the loop.
    debug_headers = _guardian_debug_headers(provider, upstream_model, failover_group)
    # Suffix the client-visible model field with the winning provider on
    # failover routes only (see _guardian_debug_headers docstring).
    response_model_name = f"{model_name}@{provider.name}" if failover_group else model_name
    usage_totals = {"prompt_tokens": 0, "completion_tokens": 0}

    # ── Capture: streaming assembler for cloud route ──
    # Assembled via StreamResponseAssembler().add_sse_line() (raw SSE lines),
    # matching the local paths in gateway/routing.py and local_inference/ollama.py.
    # Every assembler call is fail-open: capture must never break the stream
    # (this path returned HTTP 500 on 2026-08-26 when the assembler was called
    # with a wrong API — pinned by scripts/pre_restart_check.py call-site check).
    _cloud_assembler: StreamResponseAssembler | None = None
    if capture_ctx is not None:
        _cloud_assembler = StreamResponseAssembler()

    _cloud_deg_detector = make_detector()
    _cloud_degeneration_cut = False
    # Provider-reported served model id (issue #127).  Sniffed from the RAW
    # upstream chunks: the Anthropic/Responses cloud branches below hand the
    # client — and therefore the capture assembler — Guardian's own
    # client-facing model name, which is the requested identity, not what
    # served the request.  Every chunk is inspected and the LAST usable value
    # wins (the assembler's "latest usable wins" contract); a later chunk
    # without a usable model never erases an earlier one.  Cost: one extra
    # JSON parse per upstream chunk, and only while capture is on.
    _cloud_reported_model: str | None = None

    async def _read_sse_lines():
        """Yield raw SSE lines from the upstream response with watchdog.

        Degeneration guard: feed every chunk's content delta — the real
        ``data: [DONE]`` sentinel is the only line skipped, so a chunk whose
        text merely spells the marker is observed like any other.  On a
        detected repetition loop stop consuming upstream and synthesize a
        clean OpenAI finish (finish_reason "length") so the client sees a
        normal stream end — no budget burned on the loop."""
        nonlocal _cloud_reported_model
        watchdog = StreamProgressWatchdog(provider.timeout_seconds)
        async for line in _iter_sse_lines_with_watchdog(
            resp,
            watchdog,
            request_id=str(uuid.uuid4()),
            route=f"/v1/{path}",
            client_id=client_id,
            model_name=model_name,
            heartbeat_interval_s=STREAM_HEARTBEAT_INTERVAL_S,
        ):
            if _cloud_assembler is not None:
                _chunk_model = _reported_model_from_line(line)
                # Only a usable value overwrites: an earlier valid id is never
                # erased by a chunk that carries none.
                if _chunk_model is not None:
                    _cloud_reported_model = _chunk_model
            # Only a real chunk is fed to the detector: ``_sse_data_payload``
            # rejects the ``data: [DONE]`` sentinel by exact comparison, so a
            # chunk whose content merely spells the marker is still observed
            # (issue #129).
            _deg_payload = _sse_data_payload(line) if _cloud_deg_detector.enabled else None
            if _deg_payload is not None:
                try:
                    _deg_data = json.loads(_deg_payload)
                    _deg_delta = (_deg_data.get("choices") or [{}])[0].get("delta") or {}
                    _deg_text = (
                        _deg_delta.get("content")
                        or _deg_delta.get("reasoning_content")
                        or ""
                    )
                    if _deg_text:
                        _deg_v = _cloud_deg_detector.feed(_deg_text)
                        if _deg_v is not None:
                            nonlocal _cloud_degeneration_cut
                            _cloud_degeneration_cut = True
                            log_cutoff(model_name, _deg_v)
                            _deg_marker = _cloud_deg_detector.marker_delta()
                            if _deg_marker:
                                yield "data: " + json.dumps(
                                    {
                                        "id": f"guardian-deg-{uuid.uuid4().hex[:12]}",
                                        "object": "chat.completion.chunk",
                                        "created": int(time.time()),
                                        "model": model_name,
                                        "choices": [
                                            {
                                                "index": 0,
                                                "delta": {"content": _deg_marker},
                                            }
                                        ],
                                    }
                                )
                            _deg_fin = {
                                "id": f"guardian-deg-{uuid.uuid4().hex[:12]}",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": model_name,
                                "choices": [
                                    {"index": 0, "delta": {}, "finish_reason": "length"}
                                ],
                            }
                            yield "data: " + json.dumps(_deg_fin)
                            yield "data: [DONE]"
                            return
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
            yield line

    _cloud_stream_cancelled = False

    async def cloud_stream():
        nonlocal _cloud_stream_cancelled
        try:
            if needs_translation:
                # ── Anthropic streaming translation ───────────────
                # Translate OpenAI SSE chunks to Anthropic SSE events
                async for event_line in _translate_openai_stream_to_anthropic(
                    _read_sse_lines(),
                    response_model_name,
                    request_stop_sequences=json_body.get("stop_sequences") if needs_translation else None,
                ):
                    # Extract usage from the translated events, plus the text
                    # characters the client actually receives (the live rate's
                    # only honest input until a usage chunk lands).
                    output_chars_delta = 0
                    if "message_delta" in event_line or "content_block_delta" in event_line:
                        try:
                            # Parse the data line to get output_tokens
                            for part in event_line.split("\n"):
                                if part.startswith("data: "):
                                    data = json.loads(part[6:])
                                    if data.get("type") == "message_delta":
                                        usage_totals["completion_tokens"] = max(
                                            usage_totals["completion_tokens"],
                                            _coerce_usage_int(
                                                data.get("usage", {}).get("output_tokens", 0)
                                            ),
                                        )
                                    output_chars_delta += _live_output_chars_delta(data)
                        except (json.JSONDecodeError, TypeError):
                            pass
                    # ── Capture: feed every translated data: line to assembler ──
                    if _cloud_assembler is not None:
                        for part in event_line.split("\n"):
                            if part.startswith("data: "):
                                try:
                                    _cloud_assembler.add_sse_line(part)
                                except Exception:
                                    pass
                    encoded_line = event_line.encode("utf-8")
                    _update_live_request_usage(
                        request,
                        prompt_tokens=usage_totals["prompt_tokens"],
                        completion_tokens=usage_totals["completion_tokens"],
                        output_chars_delta=output_chars_delta,
                        response_bytes_delta=len(encoded_line),
                    )
                    yield encoded_line
            elif path == "responses":
                # ── Responses streaming translation ───────────────
                # The upstream stream is chat-format (the request was
                # translated to chat/completions in the candidate prep);
                # pipe it through the Responses stream translator so the
                # client sees the Responses event flow.  Sits AFTER the
                # watchdog (_read_sse_lines), same layering as Anthropic.
                async for event_line in _translate_openai_stream_to_responses(
                    _read_sse_lines(),
                    model=response_model_name,
                    source_body=responses_source_body,
                ):
                    # Extract usage from the terminal event (response.completed
                    # or response.incomplete — both carry the full response
                    # object including usage), and text characters from the
                    # per-delta events.
                    output_chars_delta = 0
                    if any(name in event_line for name in _TERMINAL_RESPONSE_EVENTS) or (
                        "response.output_text.delta" in event_line
                        or "response.reasoning_text.delta" in event_line
                    ):
                        try:
                            for part in event_line.split("\n"):
                                if part.startswith("data: "):
                                    data = json.loads(part[6:])
                                    if data.get("type") in _TERMINAL_RESPONSE_EVENTS:
                                        resp_usage = (data.get("response") or {}).get("usage") or {}
                                        usage_totals["prompt_tokens"] = max(
                                            usage_totals["prompt_tokens"],
                                            _coerce_usage_int(resp_usage.get("input_tokens", 0)),
                                        )
                                        usage_totals["completion_tokens"] = max(
                                            usage_totals["completion_tokens"],
                                            _coerce_usage_int(resp_usage.get("output_tokens", 0)),
                                        )
                                    output_chars_delta += _live_output_chars_delta(data)
                        except (json.JSONDecodeError, TypeError):
                            pass
                    # ── Capture: feed every translated data: line to assembler ──
                    if _cloud_assembler is not None:
                        for part in event_line.split("\n"):
                            if part.startswith("data: "):
                                try:
                                    _cloud_assembler.add_sse_line(part)
                                except Exception:
                                    pass
                    encoded_line = event_line.encode("utf-8")
                    _update_live_request_usage(
                        request,
                        prompt_tokens=usage_totals["prompt_tokens"],
                        completion_tokens=usage_totals["completion_tokens"],
                        output_chars_delta=output_chars_delta,
                        response_bytes_delta=len(encoded_line),
                    )
                    yield encoded_line
            else:
                # ── Pass-through (no translation needed) ──────────
                async for line in _read_sse_lines():
                    output_chars_delta = 0
                    if line.startswith("data: "):
                        try:
                            data = json.loads(line[6:])
                            if (getattr(provider, "service_tier_policy", "disabled") == "lowest_cost"
                                    and isinstance(data, dict) and "error" not in data
                                    and data.get("type") != "error"):
                                identity_changed = "model" in data
                                if identity_changed:
                                    data["model"] = response_model_name
                                message = data.get("message")
                                if isinstance(message, dict) and "model" in message:
                                    message["model"] = response_model_name
                                    identity_changed = True
                                if identity_changed:
                                    line = "data: " + json.dumps(data)
                            usage = data.get("usage") or {}
                            if isinstance(usage, dict):
                                usage_totals["prompt_tokens"] = max(
                                    usage_totals["prompt_tokens"],
                                    _coerce_usage_int(usage.get("prompt_tokens", usage.get("input_tokens", 0))),
                                )
                                usage_totals["completion_tokens"] = max(
                                    usage_totals["completion_tokens"],
                                    _coerce_usage_int(
                                        usage.get("completion_tokens", usage.get("output_tokens", 0))
                                    ),
                                )
                            output_chars_delta = _live_output_chars_delta(data)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            pass
                    encoded_line = (line + "\n").encode("utf-8")
                    _update_live_request_usage(
                        request,
                        prompt_tokens=usage_totals["prompt_tokens"],
                        completion_tokens=usage_totals["completion_tokens"],
                        output_chars_delta=output_chars_delta,
                        response_bytes_delta=len(encoded_line),
                    )
                    # ── Capture: feed raw SSE line to assembler (fail-open) ──
                    if _cloud_assembler is not None:
                        try:
                            _cloud_assembler.add_sse_line(line)
                        except Exception:
                            pass
                    yield encoded_line
        except (asyncio.CancelledError, _GuardianRequestCancelled, httpx.StreamClosed, httpx.ReadError, httpx.RemoteProtocolError):
            _cloud_stream_cancelled = True
        except GeneratorExit:
            # Closed by the response owner (the client stopped reading) rather
            # than finished: the same exit the local streaming path records as
            # cancelled. Upstream's status would call this a success.
            _cloud_stream_cancelled = True
            raise
        finally:
            # ── Bookkeeping first, awaits after ──────────────────────
            # This is the only place a cloud stream folds its counters and
            # finishes its live row (guardian#200). It can run while the
            # request is being cancelled — a client disconnect, or the
            # generator closed while parked on a ``yield`` — and a re-entrant
            # CancelledError can be raised at ANY await. Everything that must
            # hold afterwards is therefore finished before the first await.
            _record_request_token_usage(
                client_id,
                f"/v1/{path}",
                model_name,
                request=request,
                prompt_tokens=usage_totals["prompt_tokens"],
                completion_tokens=usage_totals["completion_tokens"],
            )
            _finish_live_request_usage(
                request,
                status_code=499 if _cloud_stream_cancelled else resp.status_code,
            )
            with suppress(asyncio.CancelledError, Exception):
                await resp.aclose()
            with suppress(asyncio.CancelledError, Exception):
                await stream_response_client.aclose()
            # ── Capture: request_completed or request_cancelled (streaming, cloud) ──
            if capture_ctx is not None:
                if _cloud_stream_cancelled:
                    _dispatch_capture_request_cancelled(
                        capture_ctx,
                        cancel_reason="client_disconnect",
                        duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                        attempts=_cloud_capture_attempts,
                        policy_result=capture_policy_result,
                    )
                else:
                    _cloud_stream_content = None
                    _cloud_stream_tool_calls = None
                    _cloud_stream_reasoning = None
                    # Fail-open defaults: no finish reason and the HTTP status
                    # decides incompleteness when the assembler is unavailable.
                    _cloud_stream_finish = None
                    _cloud_stream_incomplete = resp.status_code != 200
                    _cloud_stream_mirror: dict[str, Any] = {}
                    if _cloud_assembler is not None:
                        try:
                            _cloud_assembled = _cloud_assembler.assemble()
                            _cloud_stream_content = _cloud_assembled.get("content")
                            _cloud_stream_tool_calls = _cloud_assembled.get("tool_calls")
                            _cloud_stream_reasoning = _cloud_assembled.get("reasoning_content")
                            _cloud_stream_finish = _cloud_assembled.get("finish_reason")
                            _cloud_stream_incomplete = _cloud_assembled.get("incomplete")
                            # Rich usage mirror collected from the final
                            # usage chunk by the stream assembler (C5).
                            for _mirror_key in (
                                "native_finish_reason",
                                "completion_tokens_details",
                                "native_tokens_reasoning",
                                "native_tokens_cached",
                                "cost",
                                "provider_name",
                                # In-stream upstream error metadata
                                # (issue #125) — present only when the
                                # assembler saw an error payload.
                                "error_code",
                                "error_type",
                            ):
                                _mirror_val = _cloud_assembled.get(_mirror_key)
                                if _mirror_val is not None:
                                    _cloud_stream_mirror[_mirror_key] = _mirror_val
                        except Exception:
                            # Fail-open: a broken assembler must never turn a
                            # successful upstream response into a 500.
                            _cloud_stream_content = None
                            _cloud_stream_tool_calls = None
                            _cloud_stream_reasoning = None
                            _cloud_stream_finish = None
                            _cloud_stream_incomplete = resp.status_code != 200
                            _cloud_stream_mirror = {}
                    _dispatch_capture_request_completed(
                        capture_ctx,
                        policy_result=capture_policy_result,
                        response_content=_cloud_stream_content,
                        tool_calls=_cloud_stream_tool_calls,
                        reasoning_content=_cloud_stream_reasoning,
                        finish_reason=_cloud_stream_finish,
                        native_finish_reason=_cloud_stream_mirror.get("native_finish_reason"),
                        completion_tokens_details=_cloud_stream_mirror.get("completion_tokens_details"),
                        native_tokens_reasoning=_cloud_stream_mirror.get("native_tokens_reasoning"),
                        native_tokens_cached=_cloud_stream_mirror.get("native_tokens_cached"),
                        cost=_cloud_stream_mirror.get("cost"),
                        provider_name=_cloud_stream_mirror.get("provider_name"),
                        # Provider-reported model, sniffed from the raw
                        # upstream chunks — never the assembler's value,
                        # which can be Guardian's translated client-facing
                        # model name on the translation branches (#127).
                        upstream_model=_cloud_reported_model,
                        error_code=_cloud_stream_mirror.get("error_code"),
                        error_type=_cloud_stream_mirror.get("error_type"),
                        prompt_tokens=usage_totals["prompt_tokens"],
                        completion_tokens=usage_totals["completion_tokens"],
                        http_status=resp.status_code,
                        degeneration_cutoff=_cloud_degeneration_cut,
                        streamed=True,
                        # Cloud streaming: the upstream leg streams because the
                        # client requested streaming (is_stream gates both).
                        streamed_ingress=True,
                        streamed_upstream=True,
                        incomplete=_cloud_stream_incomplete,
                        attempts=_cloud_capture_attempts,
                        duration_ms=(time.monotonic() - cloud_capture_start_time) * 1000 if cloud_capture_start_time else None,
                    )

    async def _release_cloud_stream_ownership(status_code: int) -> None:
        """Finish the row and close the upstream legs of an abandoned body.

        The generator's ``finally`` is the normal path; this covers a response
        that is closed before its first iteration, where that ``finally`` never
        runs and the upstream stream and its client would stay open.
        """
        # Sync first: a re-entrant cancellation can cut the awaits below.
        _finish_live_request_usage(request, status_code=status_code)
        with suppress(asyncio.CancelledError, Exception):
            await resp.aclose()
        with suppress(asyncio.CancelledError, Exception):
            await stream_response_client.aclose()

    return OwnedStreamingResponse(
        StreamingResponse(
            cloud_stream(),
            status_code=resp.status_code,
            media_type="text/event-stream",
            headers={
                **_sanitize_proxied_response_headers(resp.headers),
                **debug_headers,
            },
        ),
        on_close=_release_cloud_stream_ownership,
    )
