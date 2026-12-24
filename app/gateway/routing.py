"""Gateway v1 routing — the /v1/{path} inference dispatch node.

Extracted from ``app.proxy.server`` as part of Phase 5 (Structural Separation).
Routes inference requests: count_tokens interception, cloud-vs-local dispatch
with vision fallback, queue admission, model auto-reload/switch, multimodal
preflight, local llama-server transport (streaming + non-streaming), Anthropic
enrichment, usage tracking, and capture dispatch.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.destination_policy import guarded_async_client
from app.upstream_url import backend_v1_url
from app.capture.config import PROTOCOL_ANTHROPIC, PROTOCOL_OPENAI, ROUTE_LOCAL
from app.capture.policy import PolicyResult
from app.capture.redactor import (
    anthropic_messages_to_openai,
    completions_capture_request,
    embeddings_capture_request,
)
from app.capture.schema import BuildContext, _utc_now_iso
from app.capture.stream_assembler import StreamResponseAssembler
from app.engine.manager import ActiveRequestSlot, ModelLoadError
from app.gateway import caretaker_runtime as _caretaker_runtime
from app.gateway import engine_routing as _engine_routing
from app.gateway.normalization import openai_error_response
from app.gateway.queue_helpers import attach_queue_wait_sink as _attach_queue_wait_sink
from app.gateway.streaming import (
    QueueWaitEventSink,
    StreamProgressWatchdog,
    build_sse_error_event,
    log_stream_summary,
)
from app.gateway.usage import OwnedStreamingResponse
from app.local_inference.models import reject_unserved_inference_model
from app.log_safety import clean_log_value
from app.proxy.anthropic_bridge import _format_sse_event
from app.proxy.responses_bridge import (
    responses_capture_request,
    responses_contains_image_input,
)

logger = logging.getLogger("Guardian")


# ── Injected (set once at startup by init()) ─────────────────────────
_resolve_or_reject_inference_model = None
_resolve_inference_model = None
_is_cloud_or_guardian_route = None
_enforce_key_model_allowed = None
_resolve_cloud_attempts = None
_resolve_cloud_vision_fallback = None
_setup_cloud_capture = None
_forward_to_cloud_provider = None
_apply_anthropic_thinking_to_llama_params = None
_apply_request_reasoning_defaults = None
_sanitize_messages_for_qwen_chat_template = None
_messages_contain_image_input = None
_begin_queued_request = None
_request_cancel_http_exception = None
_capture_client_fingerprint = None
_capture_endpoint_from_request = None
_capture_ingress_protocol = None
_dispatch_capture_request_received = None
_dispatch_capture_request_cancelled = None
_dispatch_capture_request_failed = None
_dispatch_capture_nonstream_completed = None
_dispatch_capture_stream_completed = None
_classify_capture_error = None
_sanitize_capture_error_message = None
_resolve_auto_reload_model = None
_reset_startup_check_status = None
_run_guardian_operation = None
_desired_runtime_vision_enabled = None
_preflight_multimodal_request = None
_map_multimodal_backend_error = None
_set_request_usage_metadata = None
_update_live_request_usage = None
_finish_live_request_usage = None
_record_request_token_usage = None
_record_usage_from_payload = None
_coerce_usage_int = None
_get_model_timeout = None
_build_stream_timeout = None
_await_or_cancel_request = None
_close_on_request_cancel = None
_close_stream_resources = None
_iter_sse_lines_with_watchdog = None
_extract_assistant_delta_text = None
_stringify_message_content = None
_reload_backend_after_connect_error = None
_request_outcome = None
_stop_background_task = None
_queue_headers = None
_enrich_anthropic_response = None
_enrich_anthropic_sse_line = None
_GuardianRequestCancelled = None
_model_switch_lock = None
_llama_server_url = None
_stream_heartbeat_interval_s = None
_model_manager = None
_inference_queue = None
_capture_controller = None
_grammar_enabled = True
_validate_grammar_field = None


def init(
    *,
    resolve_or_reject_inference_model,
    resolve_inference_model,
    is_cloud_or_guardian_route,
    enforce_key_model_allowed,
    resolve_cloud_attempts,
    resolve_cloud_vision_fallback,
    setup_cloud_capture,
    forward_to_cloud_provider,
    apply_anthropic_thinking_to_llama_params,
    apply_request_reasoning_defaults,
    sanitize_messages_for_qwen_chat_template,
    messages_contain_image_input,
    begin_queued_request,
    request_cancel_http_exception,
    capture_client_fingerprint,
    capture_endpoint_from_request,
    capture_ingress_protocol,
    dispatch_capture_request_received,
    dispatch_capture_request_cancelled,
    dispatch_capture_request_failed,
    dispatch_capture_nonstream_completed,
    dispatch_capture_stream_completed,
    classify_capture_error,
    sanitize_capture_error_message,
    resolve_auto_reload_model,
    reset_startup_check_status,
    run_guardian_operation,
    desired_runtime_vision_enabled,
    preflight_multimodal_request,
    map_multimodal_backend_error,
    set_request_usage_metadata,
    update_live_request_usage,
    finish_live_request_usage,
    record_request_token_usage,
    record_usage_from_payload,
    coerce_usage_int,
    get_model_timeout,
    build_stream_timeout,
    await_or_cancel_request,
    close_on_request_cancel,
    close_stream_resources,
    iter_sse_lines_with_watchdog,
    extract_assistant_delta_text,
    stringify_message_content,
    reload_backend_after_connect_error,
    request_outcome,
    stop_background_task,
    queue_headers,
    enrich_anthropic_response,
    enrich_anthropic_sse_line,
    guardian_request_cancelled,
    model_switch_lock,
    llama_server_url,
    stream_heartbeat_interval_s,
    model_manager,
    inference_queue,
    capture_controller,
    grammar_enabled=True,
    validate_grammar_field=None,
) -> None:
    """Inject all dependencies. Called once at startup."""
    _vars = [
        "_resolve_or_reject_inference_model", "_resolve_inference_model",
        "_is_cloud_or_guardian_route", "_enforce_key_model_allowed",
        "_resolve_cloud_attempts", "_resolve_cloud_vision_fallback",
        "_setup_cloud_capture", "_forward_to_cloud_provider",
        "_apply_anthropic_thinking_to_llama_params", "_apply_request_reasoning_defaults",
        "_sanitize_messages_for_qwen_chat_template", "_messages_contain_image_input",
        "_begin_queued_request", "_request_cancel_http_exception",
        "_capture_client_fingerprint", "_capture_endpoint_from_request",
        "_capture_ingress_protocol", "_dispatch_capture_request_received",
        "_dispatch_capture_request_cancelled", "_dispatch_capture_request_failed",
        "_dispatch_capture_nonstream_completed", "_dispatch_capture_stream_completed",
        "_classify_capture_error", "_sanitize_capture_error_message",
        "_resolve_auto_reload_model", "_reset_startup_check_status",
        "_run_guardian_operation", "_desired_runtime_vision_enabled",
        "_preflight_multimodal_request", "_map_multimodal_backend_error",
        "_set_request_usage_metadata", "_update_live_request_usage",
        "_finish_live_request_usage", "_record_request_token_usage",
        "_record_usage_from_payload", "_coerce_usage_int", "_get_model_timeout",
        "_build_stream_timeout", "_await_or_cancel_request",
        "_close_on_request_cancel", "_close_stream_resources",
        "_iter_sse_lines_with_watchdog", "_extract_assistant_delta_text",
        "_stringify_message_content", "_reload_backend_after_connect_error",
        "_request_outcome", "_stop_background_task", "_queue_headers",
        "_enrich_anthropic_response", "_enrich_anthropic_sse_line",
        "_model_switch_lock", "_llama_server_url",
        "_stream_heartbeat_interval_s", "_model_manager", "_inference_queue",
        "_capture_controller",
    ]
    for _v in _vars:
        globals()[_v] = locals()[_v[1:]]
    # Special cases: camelCase global vs snake_case parameter, plus an
    # underscore-prefixed param that does not map 1:1 via the loop above.
    globals()["_GuardianRequestCancelled"] = guardian_request_cancelled
    globals()["_get_model_timeout"] = get_model_timeout
    globals()["_grammar_enabled"] = grammar_enabled
    globals()["_validate_grammar_field"] = validate_grammar_field


async def route_v1_post(path: str, request: Request, client_id: str):
    # Validate the client-supplied path *before* anything is read or routed
    # (issue #75): `path` may only select an endpoint under the backend's /v1
    # namespace. The destination allowlist below the transport cannot see this
    # — `httpx` normalizes `/v1/../props` to `/props` on the approved host — so
    # the URL is built once here, from the template plus this validated
    # component, and every local hop reuses it.
    upstream_url = backend_v1_url(_llama_server_url, path)
    body = await request.body()
    _set_request_usage_metadata(request, streamed=False)

    # Intercept count_tokens locally — no cloud/local model needed.
    # Claude Code uses this for context window management; a rough estimate
    # is sufficient.  Without this, the request would be forwarded to the
    # local llama-server which is down in cloud-only setups → 500 error.
    if path == "messages/count_tokens" or path.startswith("messages/count_tokens"):
        try:
            ct_body = json.loads(body)
        except (json.JSONDecodeError, TypeError):
            ct_body = {}
        # Estimate tokens from message content (~4 chars per token)
        total_chars = 0
        for msg in ct_body.get("messages", []):
            content = msg.get("content", "")
            if isinstance(content, str):
                total_chars += len(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        total_chars += len(block.get("text", ""))
        system_field = ct_body.get("system", "")
        if isinstance(system_field, str):
            total_chars += len(system_field)
        elif isinstance(system_field, list):
            for block in system_field:
                if isinstance(block, dict) and block.get("type") == "text":
                    total_chars += len(block.get("text", ""))
        estimated_tokens = max(1, total_chars // 4)
        return Response(
            content=json.dumps({"input_tokens": estimated_tokens}).encode("utf-8"),
            status_code=200,
            headers={"Content-Type": "application/json", "X-Token-Count-Estimate": "true"},
        )

    # Only queue inference endpoints; everything else passes through directly
    # ("responses" = OpenAI Responses API — llama.cpp implements it natively,
    # so it takes the same queue/model-routing pipeline as chat/completions).
    is_inference = path in (
        "chat/completions", "completions", "embeddings", "messages", "responses",
    )

    if not is_inference:
        timeout = httpx.Timeout(600.0, connect=10.0)
        async with guarded_async_client(timeout=timeout, purpose="local-inference") as client:
            resp = await client.post(
                upstream_url,
                content=body,
                headers={"Content-Type": request.headers.get("Content-Type", "application/json")}
            )
            return Response(content=resp.content, status_code=resp.status_code, headers=resp.headers)

    try:
        json_body = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_request",
                "reason": "invalid_json_body",
                "message": "Inference requests must provide a valid JSON object body.",
                "parse_error": str(exc),
            },
        )

    if not isinstance(json_body, dict):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_request",
                "reason": "invalid_json_body",
                "message": "Inference requests must provide a JSON object body.",
            },
        )

    requested_model = json_body.get("model")
    if not requested_model:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_request",
                "reason": "model_not_specified",
                "message": "Inference requests must include a model name.",
            },
        )

    # ── Per-key model allowlist on the direct local path (issue #117) ──
    # Decided once here, on the public ID the client sent, before any
    # ``_model_manager`` resolution and before queue admission/forwarding.
    # An absent model never reaches this point: it is rejected above with 400
    # ``model_not_specified`` because these endpoints resolve no implicit
    # default, so no unlisted default can be served. A listed ID is matched
    # exactly as sent (no alias or case folding); cloud addresses keep the
    # cloud resolver's gate, which checks ``cloud_gateway_access`` first.
    if not _is_cloud_or_guardian_route(requested_model):
        _enforce_key_model_allowed(request, requested_model)

    # ── Engine-suffixed local ids: <model-id>@<engine> ─────────────────
    # Decided on the id AS SENT (the allowlist above already matched it),
    # before model resolution: only a tail that names a configured engine is a
    # suffix. An unknown tail keeps the whole string as the model id and dies
    # in the normal unserved-model path below — never a silent base_url
    # fallback. Without `engine_urls` configured this block is a no-op.
    engine_urls = _engine_routing.configured_engine_urls()
    engine_requested_id = requested_model
    requested_model, engine = _engine_routing.split_engine_suffix(
        requested_model, engine_urls
    )
    # Whether the CLIENT asked for an engine with `@engine` — distinct from
    # the engine the catalogue resolves for a bare name below. Only the
    # suffix-derived engine travels as `<model>@<engine>` to caretaker (#208);
    # a catalogue-resolved engine keeps the bare id because caretaker
    # resolves the same default on its side.
    explicit_engine = engine

    # Client may request a smaller context window than configured. Header is
    # preferred (no OpenAI-spec clash); body field is a fallback for clients
    # that can't set custom headers.
    ctx_hint = request.headers.get("x-guardian-context")
    if not ctx_hint:
        ctx_hint = json_body.get("guardian_context")
    ctx_hint_int: int | None = None
    if ctx_hint:
        try:
            ctx_hint_int = int(str(ctx_hint).strip())
            ctx_hint_int = max(ctx_hint_int, 4096)  # floor
        except (ValueError, TypeError):
            ctx_hint_int = None  # invalid hint → ignore

    current_model = await _model_manager.get_current_model()
    requested_model = _resolve_or_reject_inference_model(requested_model, current_model)
    json_body["model"] = requested_model

    # The engine this request targets — decided ONCE, reusing the suffix parsed
    # above.  An explicit ``@<engine>`` variant keeps its existing not-served
    # rejection; a BARE name follows its catalogue entry's ``default_engine``
    # (or its only variant, or a flat ``kind``), which is caretaker's own rule
    # for the bare name.  This single value drives both the caretaker
    # activation route further down (``/strata/ensure`` vs ``/ensure``) and the
    # upstream hop here; the id is never re-parsed in a second place.
    #
    # The upstream hop follows the resolved engine too: a strata-only model
    # cannot be served by ``base_url`` (llama's port), so a bare name whose
    # default engine is strata must reach the engine URL.  The historical llama
    # default keeps ``base_url`` exactly as before — an explicit ``@llama``
    # suffix keeps its engine-map hop, unchanged.
    model_entry = _engine_routing.catalog_entry(_model_manager, requested_model)
    engine_base_url: str | None = None
    if engine is not None:
        try:
            engine_base_url = _engine_routing.served_engine_url(
                engine,
                requested_model,
                model_entry,
                engine_urls,
            )
        except _engine_routing.EngineVariantNotServed:
            reject_unserved_inference_model(engine_requested_id)
        engine_source = _engine_routing.ENGINE_SOURCE_SUFFIX
    else:
        engine_decision = _engine_routing.engine_resolution(model_entry, engine_urls)
        engine = engine_decision.engine
        engine_source = engine_decision.source
        if engine is not None and engine != _engine_routing.DEFAULT_ENGINE:
            engine_base_url = engine_urls.get(engine)
    if engine_base_url is not None:
        upstream_url = backend_v1_url(
            _engine_routing.engine_target_url(engine_base_url), path
        )

    # The route line names the SOURCE of the engine decision, not only the
    # engine: the historical llama default and a deliberate catalogue llama
    # share a URL by design, so without the source a silent fallback and a
    # chosen route log identically. The decision and the URL above are already
    # final; nothing here may change them. Only an installation with engine
    # routing configured gets these lines (without ``engine_urls`` the feature
    # is off and every request keeps its pre-existing, quiet llama route), and
    # cloud routes are not engine-routed and keep their own logs.
    if engine_urls and not _is_cloud_or_guardian_route(requested_model):
        if engine_source != _engine_routing.ENGINE_SOURCE_FALLBACK:
            _engine_routing.note_routed_engine(requested_model, engine)
        logger.info(
            "🔀 Engine route '%s': model '%s' via engine '%s' engine_source=%s",
            clean_log_value(engine_requested_id),
            clean_log_value(requested_model),
            clean_log_value(engine or _engine_routing.DEFAULT_ENGINE),
            engine_source,
        )
        if engine_source == _engine_routing.ENGINE_SOURCE_FALLBACK:
            expected = _engine_routing.fallback_expected_engines(
                requested_model, model_entry
            )
            if expected:
                logger.warning(
                    "⚠️ Engine route fallback: model '%s' fell back to engine '%s' "
                    "(engine_source=%s); expected engines: %s",
                    clean_log_value(requested_model),
                    clean_log_value(_engine_routing.DEFAULT_ENGINE),
                    engine_source,
                    ", ".join(
                        clean_log_value(name, limit=64) for name in expected
                    ),
                )

    def _engine_for_activation(target: str | None) -> str | None:
        """Engine the caretaker activation must target for ``target``.

        The request's single resolution applies when the activation target IS
        the resolved model (an explicit ``@engine`` suffix included). A
        different target — the auto-reload / pinned fallback — is resolved from
        its own catalogue entry against the SAME ``engine_urls`` snapshot this
        request routed with.

        Never ``None``: a request that resolved to no engine hop is on llama's
        path, and saying so explicitly keeps the activation bound to the
        decision the upstream hop already used. Passing ``None`` would let
        ``ensure_backend`` resolve again from the LIVE config, so a
        ``POST /api/config/reload`` landing between admission and the queued
        activation could start another engine while the hop stays on llama's
        port.
        """
        if target == requested_model:
            return engine or _engine_routing.DEFAULT_ENGINE
        return (
            _engine_routing.resolved_engine(
                _engine_routing.catalog_entry(_model_manager, target), engine_urls
            )
            or _engine_routing.DEFAULT_ENGINE
        )

    # ── Detect image inputs early (needed for cloud vision fallback + local path) ──
    has_image_inputs = False
    if path in ("chat/completions", "messages"):
        has_image_inputs = _messages_contain_image_input(json_body.get("messages", []))
    elif path == "responses":
        has_image_inputs = responses_contains_image_input(json_body.get("input"))

    # ── Cloud LLM router: forward to OpenRouter / NVIDIA / … ─────────
    # Cloud models bypass the VRAM scheduler, model switch logic, and inference
    # queue entirely — the cloud API handles its own rate limiting.
    #
    # When a text-only cloud model receives image input, Guardian transparently
    # redirects to its configured local vision fallback. Image-capable cloud
    # models continue to use their native cloud image support.
    if _is_cloud_or_guardian_route(requested_model):
        if has_image_inputs:
            vision_fallback = _resolve_cloud_vision_fallback(requested_model)
            if vision_fallback:
                # Preserve cloud-route authorization even though the image is
                # handled locally. This prevents arbitrary cloud routes
                # from using a local model fallback.
                _resolve_cloud_attempts(requested_model, request, client_id)
                logger.info(
                    "🖼️  Cloud route '%s' is text-only with image input — "
                    "redirecting to local vision model '%s'",
                    requested_model, vision_fallback,
                )
                # Resolve alias → canonical model name so the local inference
                # path (model switch, vision preflight, mmproj loading) works.
                requested_model = _resolve_inference_model(vision_fallback, current_model)
                json_body["model"] = requested_model
                # Fall through to local inference path below.
            else:
                body = json.dumps(json_body).encode("utf-8")
                # ── Capture: cloud request_received (fail-open) ──
                _cloud_ctx, _cloud_policy, _cloud_req_id, _cloud_start = _setup_cloud_capture(
                    request, client_id,
                    model_name=requested_model,
                    json_body=json_body,
                    path=path,
                )
                return await _forward_to_cloud_provider(
                    path=path,
                    body=body,
                    json_body=json_body,
                    model_name=requested_model,
                    request=request,
                    client_id=client_id,
                    capture_ctx=_cloud_ctx,
                    capture_policy_result=_cloud_policy,
                    cloud_request_id=_cloud_req_id,
                    cloud_capture_start_time=_cloud_start,
                )
        else:
            # ── Capture: cloud request_received (fail-open, no image) ──
            body = json.dumps(json_body).encode("utf-8")
            _cloud_ctx2, _cloud_policy2, _cloud_req_id2, _cloud_start2 = _setup_cloud_capture(
                request, client_id,
                model_name=requested_model,
                json_body=json_body,
                path=path,
            )
            return await _forward_to_cloud_provider(
                path=path,
                body=body,
                json_body=json_body,
                model_name=requested_model,
                request=request,
                client_id=client_id,
                capture_ctx=_cloud_ctx2,
                capture_policy_result=_cloud_policy2,
                cloud_request_id=_cloud_req_id2,
                cloud_capture_start_time=_cloud_start2,
            )

    _apply_anthropic_thinking_to_llama_params(json_body)
    _apply_request_reasoning_defaults(path, json_body, requested_model)

    # ── Grammar-Constrained Decoding (GCD): local path ──────────────
    # Kill-switch: when grammar.enabled=false, strip llama-server-specific
    # grammar fields so no GCD reaches the backend.
    if not _grammar_enabled:
        json_body.pop("grammar", None)
        json_body.pop("json_schema", None)
        if path == "responses":
            # Responses structured output (text.format) is a GCD vector too:
            # llama.cpp applies it as a grammar, so the kill-switch must
            # strip it as well when grammar is disabled.
            json_body.pop("text", None)
    # Optional GBNF pre-validation (fail-open, off by default).
    _grammar_error = None
    if _validate_grammar_field is not None:
        _grammar_error = _validate_grammar_field(json_body)
    if _grammar_error is not None:
        return _grammar_error

    if path in ("chat/completions", "messages"):
        json_body["messages"] = _sanitize_messages_for_qwen_chat_template(
            json_body.get("messages", [])
        )
    # Re-serialize from json_body so EVERY mutation above (model rewrite,
    # reasoning defaults, GCD kill-strip, qwen template sanitize) reaches the
    # backend; the later stream-detection block re-parses these bytes, so a
    # stale body would resurrect stripped fields.
    body = json.dumps(json_body).encode("utf-8")
    # has_image_inputs already computed above


    request_start_time = time.monotonic()
    # Wall-clock request start for capture (C1): captured BEFORE queue
    # admission so cancelled/terminal events can reference the true request
    # start even when the request waited in the queue.
    _capture_started_wall = _utc_now_iso()
    return await _dispatch_local_inference(
        request,
        path,
        client_id,
        requested_model=requested_model,
        json_body=json_body,
        body=body,
        upstream_url=upstream_url,
        current_model=current_model,
        engine=engine,
        explicit_engine=explicit_engine,
        engine_base_url=engine_base_url,
        ctx_hint_int=ctx_hint_int,
        has_image_inputs=has_image_inputs,
        request_start_time=request_start_time,
        capture_started_wall=_capture_started_wall,
        engine_for_activation=_engine_for_activation,
    )


async def _dispatch_local_inference(
    request: Request,
    path: str,
    client_id: str,
    *,
    requested_model: str,
    json_body: dict,
    body: bytes,
    upstream_url: str,
    current_model: str | None,
    engine: str | None,
    explicit_engine: str | None,
    engine_base_url: str | None,
    ctx_hint_int: int | None,
    has_image_inputs: bool,
    request_start_time: float,
    capture_started_wall: str,
    engine_for_activation,
) -> Response:
    """Run one local inference request, opening the SSE stream during a queue wait (#221).

    A streaming request is normally served synchronously until its response object
    exists. When the queue does not grant a slot immediately, the request runs as a
    task instead and the route returns a streaming response that first emits
    queue-state and keepalive events; the real response is relayed once it exists.
    Requests that acquire a slot with no wait keep the original code path (and
    error status codes) untouched.
    """
    if not bool(json_body.get("stream", False)):
        return await _serve_local_inference(
            request,
            path,
            client_id,
            requested_model=requested_model,
            json_body=json_body,
            body=body,
            upstream_url=upstream_url,
            current_model=current_model,
            engine=engine,
            explicit_engine=explicit_engine,
            engine_base_url=engine_base_url,
            ctx_hint_int=ctx_hint_int,
            has_image_inputs=has_image_inputs,
            request_start_time=request_start_time,
            capture_started_wall=capture_started_wall,
            engine_for_activation=engine_for_activation,
        )

    sink = QueueWaitEventSink(
        path=path,
        heartbeat_interval_s=_stream_heartbeat_interval_s,
        route=f"/v1/{path}",
        client_id=client_id,
        model_name=requested_model,
    )
    continuation = asyncio.create_task(
        _serve_local_inference(
            request,
            path,
            client_id,
            requested_model=requested_model,
            json_body=json_body,
            body=body,
            upstream_url=upstream_url,
            current_model=current_model,
            engine=engine,
            explicit_engine=explicit_engine,
            engine_base_url=engine_base_url,
            ctx_hint_int=ctx_hint_int,
            has_image_inputs=has_image_inputs,
            request_start_time=request_start_time,
            capture_started_wall=capture_started_wall,
            engine_for_activation=engine_for_activation,
            queue_wait_sink=sink,
        )
    )
    wait_task = asyncio.create_task(sink.waiting.wait())
    try:
        done, _pending = await asyncio.wait(
            {continuation, wait_task}, return_when=asyncio.FIRST_COMPLETED
        )
    except BaseException:
        wait_task.cancel()
        with suppress(asyncio.CancelledError):
            await wait_task
        continuation.cancel()
        result = None
        try:
            result = await continuation
        except (asyncio.CancelledError, Exception):
            result = None
        if isinstance(result, Response):
            # The cancel arrived while the continuation was already returning
            # its constructed response; close it so its ownership hook still
            # releases the slot and queue entry (guardian #221 review).
            close_body = getattr(result, "_close_body", None)
            if callable(close_body):
                with suppress(asyncio.CancelledError, Exception):
                    await close_body(499)
            else:
                aclose = getattr(getattr(result, "body_iterator", None), "aclose", None)
                if aclose is not None:
                    with suppress(asyncio.CancelledError, Exception):
                        await aclose()
        raise
    if continuation in done:
        wait_task.cancel()
        with suppress(asyncio.CancelledError):
            await wait_task
        return await continuation
    wait_task.cancel()
    with suppress(asyncio.CancelledError):
        await wait_task
    return _queued_stream_response(sink, continuation, request)


async def _serve_local_inference(
    request: Request,
    path: str,
    client_id: str,
    *,
    requested_model: str,
    json_body: dict,
    body: bytes,
    upstream_url: str,
    current_model: str | None,
    engine: str | None,
    explicit_engine: str | None,
    engine_base_url: str | None,
    ctx_hint_int: int | None,
    has_image_inputs: bool,
    request_start_time: float,
    capture_started_wall: str,
    engine_for_activation,
    queue_wait_sink=None,
) -> Response:
    """Local inference from queue admission to response construction."""
    _capture_started_wall = capture_started_wall

    _capture_policy_result: PolicyResult | None = None
    _capture_ctx: BuildContext | None = None
    if queue_wait_sink is not None:
        _attach_queue_wait_sink(request, queue_wait_sink)

    try:
        request_id, disconnect_task = await _begin_queued_request(request, client_id, requested_model)
    except _GuardianRequestCancelled as exc:
        # Capture: request_cancelled before queue admission
        _capture_ctx = BuildContext(
            request_id=exc.request_id,
            endpoint=_capture_endpoint_from_request(request),
            ingress_protocol=PROTOCOL_OPENAI,
            route_type=ROUTE_LOCAL,
            requested_model=requested_model,
            resolved_model=requested_model,
            capture_policy_version=_capture_controller.config.policy_version,
            instance_id=_capture_controller.config.instance_id,
            client_fingerprint=_capture_client_fingerprint(request, client_id),
            started_at_utc=_capture_started_wall,
        )
        _dispatch_capture_request_cancelled(
            _capture_ctx, cancel_reason=exc.reason,
            duration_ms=(time.monotonic() - request_start_time) * 1000,
        )
        raise _request_cancel_http_exception(exc.request_id, exc.reason)

    # ── Capture: request_received event (fail-open, disabled by default) ──
    # Dispatch only for local OpenAI chat/completions — the first delivery slice.
    # The hook is wrapped in try/except so capture failures never block inference.
    _capture_client_fp = _capture_client_fingerprint(request, client_id)
    _capture_endpoint = _capture_endpoint_from_request(request)
    _capture_protocol = _capture_ingress_protocol(path, _capture_endpoint)

    # Translate request messages to OpenAI format for capture if Anthropic
    _capture_request_messages = None
    _capture_request_params = None
    if isinstance(json_body, dict):
        if _capture_protocol == PROTOCOL_ANTHROPIC:
            # Anthropic /v1/messages: content is [messages, system, ...]
            _capture_request_messages = anthropic_messages_to_openai(
                messages=json_body.get("messages", []),
                system=json_body.get("system"),
            )
            _capture_request_params = {
                k: v for k, v in json_body.items()
                if k not in ("messages", "system")
            }
        else:
            # Non-chat OpenAI-protocol endpoints normalize their own request
            # shape for capture (all normalize to OpenAI-style messages).
            if _capture_endpoint == "/v1/responses":
                _capture_request_messages, _capture_request_params = (
                    responses_capture_request(json_body)
                )
            elif _capture_endpoint == "/v1/completions":
                _capture_request_messages, _capture_request_params = (
                    completions_capture_request(json_body)
                )
            elif _capture_endpoint == "/v1/embeddings":
                _capture_request_messages, _capture_request_params = (
                    embeddings_capture_request(json_body)
                )
            else:
                _capture_request_messages = json_body.get("messages")
                _capture_request_params = {
                    k: v for k, v in json_body.items() if k != "messages"
                }

    _capture_policy_result = _dispatch_capture_request_received(
        request, client_id,
        request_id=request_id,
        endpoint=_capture_endpoint,
        ingress_protocol=_capture_protocol,
        route_type=ROUTE_LOCAL,
        requested_model=requested_model,
        resolved_model=requested_model,
        request_messages=_capture_request_messages,
        request_parameters=_capture_request_params,
        queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id),
    )
    if _capture_policy_result is not None and _capture_policy_result.should_capture:
        _capture_ctx = BuildContext(
            request_id=request_id,
            endpoint=_capture_endpoint,
            ingress_protocol=_capture_protocol,
            route_type=ROUTE_LOCAL,
            requested_model=requested_model,
            resolved_model=requested_model,
            capture_policy_version=_capture_controller.config.policy_version,
            instance_id=_capture_controller.config.instance_id,
            client_fingerprint=_capture_client_fp,
            started_at_utc=_capture_started_wall,
        )

    # Active-request accounting (issue #120): this request owns exactly one
    # in-flight slot.  ``_slot.release()`` is idempotent, so the early exit
    # paths below and this function's ``finally`` block cannot release the same
    # slot twice.  The streaming branch transfers the release to the SSE
    # generator; ``_stream_generator_owns_release`` keeps the ``finally`` block
    # from releasing before the response body has been consumed.
    _slot = ActiveRequestSlot(_model_manager)
    _stream_generator_owns_release = False
    # Model-mismatch contract (incident 2026-09-01): set when a switch/ensure
    # attempt for the REQUESTED local model completed successfully.  Before
    # forwarding, the live backend must actually serve that model — verified
    # once after the switch phase below (a same-model reload passes by
    # definition: requested == loaded).
    _switch_ensure_verified_pending = False
    capture_dispatched = False
    try:
        # If llama-server was unloaded, auto-reload before forwarding
        if _model_manager.is_unloaded:
            reload_model = _resolve_auto_reload_model(requested_model)
            logger.info(f"🔄 Incoming request while unloaded — auto-reloading '{reload_model}'...")
            try:
                generation = _reset_startup_check_status(
                    source="proxy",
                    phase="auto_reload",
                    target_model=reload_model,
                    requested_model=requested_model or current_model,
                    owner=client_id,
                )
                async with _model_switch_lock:
                    if _model_manager.is_unloaded:  # double-check under lock
                        await _run_guardian_operation(
                            source="proxy",
                            phase="auto_reload",
                            target_model=reload_model,
                            requested_model=requested_model or current_model,
                            owner=client_id,
                            operation=lambda: _caretaker_runtime.ensure_backend(
                                model=reload_model,
                                engine=engine or engine_for_activation(reload_model),
                                engine_is_explicit=explicit_engine is not None,
                                enable_vision=_desired_runtime_vision_enabled(
                                    reload_model,
                                    has_image_inputs,
                                    engine=engine or engine_for_activation(reload_model),
                                ),
                                context_hint=ctx_hint_int,
                                local_fallback=lambda: _model_manager.load(
                                    reload_model,
                                    enable_vision=_desired_runtime_vision_enabled(
                                        reload_model,
                                        has_image_inputs,
                                        engine=engine or engine_for_activation(reload_model),
                                    ),
                                    context_hint=ctx_hint_int,
                                ),
                            ),
                            generation=generation,
                        )
                        # The reload target IS the requested model → the ensure
                        # above is contract-bound to have the backend serve it
                        # (same-model cold reload; verified below before
                        # forwarding).  A different reload target (pinned /
                        # fallback model) is handled by the auto-switch phase,
                        # which sets the flag on its own ensure.
                        if reload_model == requested_model:
                            _switch_ensure_verified_pending = True
            except Exception as e:
                raise HTTPException(status_code=503, detail=f"Auto-reload failed: {e}")

        # Track last request time for idle-unload
        _model_manager.last_request_time = time.time()
        _slot.acquire()

        # Auto-switch logic for GPU-backed inference routes (with concurrency lock)
        if path in ("chat/completions", "messages", "completions", "embeddings", "responses"):
            try:
                current_model = await _model_manager.get_current_model()
                desired_model = requested_model or current_model
                if desired_model in _model_manager.models:
                    desired_vision = (
                        _desired_runtime_vision_enabled(
                            desired_model,
                            has_image_inputs,
                            engine=engine or engine_for_activation(desired_model),
                        )
                        if path in ("chat/completions", "messages")
                        else False
                    )
                    current_vision = _model_manager.current_runtime_uses_mmproj(current_model)
                    needs_model_switch = desired_model != current_model
                    needs_runtime_reload = desired_model == current_model and desired_vision != current_vision

                    if needs_model_switch and not _model_manager.is_switch_allowed(client_id):
                        logger.warning(
                            "🔒 Client '%s' not in switch_allowlist, blocked switch to '%s'. Forwarding to current model.",
                            clean_log_value(client_id),
                            clean_log_value(desired_model),
                        )
                    elif needs_model_switch or needs_runtime_reload or ctx_hint_int is not None:
                        phase = "auto_switch" if needs_model_switch else "runtime_reload"
                        generation = _reset_startup_check_status(
                            source="proxy",
                            phase=phase,
                            target_model=desired_model,
                            requested_model=json_body.get("model"),
                            owner=client_id,
                        )
                        async with _model_switch_lock:
                            current_model = await _model_manager.get_current_model()
                            desired_model = requested_model or current_model
                            desired_vision = (
                                _desired_runtime_vision_enabled(
                                    desired_model,
                                    has_image_inputs,
                                    engine=engine or engine_for_activation(desired_model),
                                )
                                if path in ("chat/completions", "messages")
                                else False
                            )
                            current_vision = _model_manager.current_runtime_uses_mmproj(current_model)
                            needs_model_switch = desired_model != current_model
                            needs_runtime_reload = desired_model == current_model and desired_vision != current_vision

                            if needs_model_switch or needs_runtime_reload or ctx_hint_int is not None:
                                logger.info(
                                    "🔄 Adjusting backend from %s [%s] to %s [%s] (client: %s)",
                                    clean_log_value(current_model),
                                    "vision" if current_vision else "text",
                                    clean_log_value(desired_model),
                                    "vision" if desired_vision else "text",
                                    clean_log_value(client_id),
                                )
                                try:
                                    if needs_model_switch or ctx_hint_int is not None:
                                        # Remote-first switch: the caretaker
                                        # /ensure is idempotent + drift-checked.
                                        # Context auto-save stays a gateway
                                        # responsibility (pre_switch_save).
                                        def operation():
                                            return _caretaker_runtime.ensure_backend(
                                                model=desired_model,
                                                engine=engine or engine_for_activation(desired_model),
                                                engine_is_explicit=explicit_engine is not None,
                                                enable_vision=desired_vision,
                                                context_hint=ctx_hint_int,
                                                pre_switch_save=True,
                                                client_id=client_id,
                                                local_fallback=lambda: _model_manager.switch_model(
                                                    desired_model,
                                                    client_id=client_id,
                                                    enable_vision=desired_vision,
                                                    context_hint=ctx_hint_int,
                                                ),
                                            )
                                    else:
                                        def operation():
                                            return _caretaker_runtime.ensure_backend(
                                                model=desired_model,
                                                engine=engine or engine_for_activation(desired_model),
                                                engine_is_explicit=explicit_engine is not None,
                                                enable_vision=desired_vision,
                                                context_hint=ctx_hint_int,
                                                local_fallback=lambda: _model_manager.load(
                                                    desired_model,
                                                    enable_vision=desired_vision,
                                                    context_hint=ctx_hint_int,
                                                ),
                                            )
                                    await _run_guardian_operation(
                                        source="proxy",
                                        phase=phase,
                                        target_model=desired_model,
                                        requested_model=json_body.get("model"),
                                        owner=client_id,
                                        operation=operation,
                                        generation=generation,
                                    )
                                    # The /ensure for the requested model
                                    # returned OK — the backend must actually
                                    # serve it before this request forwards
                                    # (verified after the lock is released;
                                    # the incident's /ensure 200 left the old
                                    # model running while the gateway stamped
                                    # the requested one).
                                    _switch_ensure_verified_pending = True
                                except ModelLoadError as e:
                                    if has_image_inputs and desired_model:
                                        _model_manager.mark_vision_validation(
                                            desired_model,
                                            "load_failed",
                                            str(e),
                                            engine=engine or engine_for_activation(desired_model),
                                        )
                                    crash = e.crash_record
                                    detail = {
                                        "error": f"Model '{desired_model}' failed to load",
                                        "message": str(e),
                                        "crash_details": crash.to_dict() if crash else None,
                                    }
                                    logger.error(f"💥 Model load crash: {detail}")
                                    raise HTTPException(status_code=503, detail=detail)
                                except ValueError as e:
                                    logger.warning(f"🔒 Switch denied: {e}")
                                except Exception as e:
                                    logger.error(f"❌ Switch failed: {e}")
                                    raise HTTPException(status_code=500, detail="Model switch failed")
            except HTTPException:
                raise  # Let model-load errors propagate to the client
            except Exception as e:
                logger.error(f"Error checking model switch: {e}")

        # Model-mismatch contract (incident 2026-09-01): a successful /ensure
        # can still leave the backend serving a DIFFERENT model than the one
        # this request asked for.  When a switch/ensure attempt ran for the
        # requested local model, verify the live backend before forwarding —
        # never silently answer from another model.  The same-model reload
        # path passes this check by definition (requested == loaded).
        #
        # Llama only: the probe reads the LIVE llama-server process, and a
        # model served by another engine is not on that backend at all.  On the
        # strata path the probe can only be blind (llama-server was unloaded
        # for the engine's exclusive start) or — when a llama-server happens to
        # run alongside — report a false mismatch that 503s a healthy engine
        # request.  The engine's own answer to the forwarded request is the
        # authority there; caretaker's /strata/ensure has already confirmed the
        # engine is up (and the catalog model it started, when it owns it).
        if _switch_ensure_verified_pending and engine not in (
            None,
            _engine_routing.DEFAULT_ENGINE,
        ):
            logger.info(
                "🔀 Skipping the llama-backend identity probe for '%s' — "
                "engine '%s' serves it",
                clean_log_value(requested_model),
                clean_log_value(engine),
            )
        elif _switch_ensure_verified_pending:
            _actual_backend_model = await _caretaker_runtime.verify_requested_model_served(
                requested_model
            )
            if _actual_backend_model is not None:
                return openai_error_response(
                    status_code=503,
                    message=(
                        f"Model '{requested_model}' failed to load; "
                        f"backend serves '{_actual_backend_model}'"
                    ),
                    error_type="model_switch_failed",
                    code="model_switch_failed",
                    headers=_queue_headers(
                        request_id,
                        _inference_queue.get_queue_wait_ms(request_id),
                    ),
                )

        active_model_for_request = requested_model or await _model_manager.get_current_model()
        _set_request_usage_metadata(request, model=active_model_for_request)
        if path in ("chat/completions", "messages", "responses") and has_image_inputs:
            queue_wait_ms = _inference_queue.get_queue_wait_ms(request_id)
            vision_backend_url = _llama_server_url
            if engine_base_url:
                resolved_backend = _engine_routing.engine_target_url(engine_base_url)
                if resolved_backend:
                    vision_backend_url = resolved_backend
            preflight_error = await _preflight_multimodal_request(
                active_model_for_request,
                request_id,
                queue_wait_ms,
                backend_url=vision_backend_url,
                engine=engine or engine_for_activation(active_model_for_request),
            )
            if preflight_error is not None:
                _slot.release()
                return preflight_error

        timeout_sec = float(_get_model_timeout(active_model_for_request))
        timeout = httpx.Timeout(timeout_sec, connect=10.0)
        logger.info(
            "OpenAI-compat request from client '%s': POST /v1/%s",
            clean_log_value(client_id),
            clean_log_value(path),
        )

        # Detect streaming requests — must proxy SSE in real-time. Applies to
        # chat/completions, messages, and responses (all use "stream": true).
        is_stream = False
        try:
            json_body = json.loads(body)
            is_stream = json_body.get("stream", False)
            if path in ("chat/completions", "messages"):
                # WORKAROUND: llama.cpp "Assistant response prefill is incompatible with enable_thinking"
                msgs = json_body.get("messages", [])

                # Consolidate ALL trailing assistant messages
                trailing_assistant_contents = []
                while len(msgs) > 0 and msgs[-1].get("role") == "assistant":
                    popped = msgs.pop()
                    content = popped.get("content", "")
                    if content:
                        # Handle both string content and Anthropic content blocks
                        trailing_assistant_contents.insert(0, _stringify_message_content(content))

                if trailing_assistant_contents and len(msgs) >= 1:
                    combined_prefill = "\\n".join(trailing_assistant_contents)

                    # Find the last user message and append the prefill instruction
                    last_user_idx = -1
                    for i in range(len(msgs)-1, -1, -1):
                        if msgs[i].get("role") == "user":
                            last_user_idx = i
                            break

                    if last_user_idx != -1:
                        user_content = _stringify_message_content(msgs[last_user_idx].get("content", ""))
                        msgs[last_user_idx]["content"] = user_content + f"\n\n[System directive: Please start your response exactly with the following text: {combined_prefill}]"
                        json_body["messages"] = msgs
                        body = json.dumps(json_body).encode("utf-8")
                    else:
                        import logging
                        logging.getLogger("uvicorn.error").warning("Found trailing assistant messages but no user message to attach to.")
        except (json.JSONDecodeError, Exception):
            pass

        if is_stream:
            _set_request_usage_metadata(request, streamed=True)
            # Stream SSE chunks in real-time instead of buffering entire response
            stream_timeout = _build_stream_timeout(timeout_sec)
            client = guarded_async_client(timeout=stream_timeout, purpose="local-inference")
            req = client.build_request(
                "POST",
                upstream_url,
                content=body,
                headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
            )
            try:
                send_task = asyncio.create_task(client.send(req, stream=True))
                resp = await _await_or_cancel_request(
                    send_task,
                    request_id,
                    cleanup=client.aclose,
                )
            except httpx.ConnectError as e:
                await client.aclose()
                await _reload_backend_after_connect_error(path, e, engine=engine)

                client = guarded_async_client(timeout=stream_timeout, purpose="local-inference")
                req = client.build_request(
                    "POST",
                    upstream_url,
                    content=body,
                    headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
                )
                try:
                    send_task = asyncio.create_task(client.send(req, stream=True))
                    resp = await _await_or_cancel_request(
                        send_task,
                        request_id,
                        cleanup=client.aclose,
                    )
                except _GuardianRequestCancelled as exc:
                    # ── Capture: request_cancelled (streaming, pre-stream) ──
                    if _capture_ctx is not None:
                        _dispatch_capture_request_cancelled(
                            _capture_ctx, cancel_reason=exc.reason,
                            queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id),
                            duration_ms=(time.monotonic() - request_start_time) * 1000,
                        )
                    await client.aclose()
                    raise _request_cancel_http_exception(exc.request_id, exc.reason)
                except Exception as retry_error:
                    # ── Capture: request_failed (streaming, pre-stream) ──
                    if _capture_ctx is not None:
                        _dispatch_capture_request_failed(
                            _capture_ctx,
                            error_code="backend_reload_failed",
                            http_status=502,
                            sanitized_message="Backend request failed after reload",
                            queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id),
                            duration_ms=(time.monotonic() - request_start_time) * 1000,
                        )
                    await client.aclose()
                    raise HTTPException(status_code=502, detail=f"Backend request failed after reload: {retry_error}")
            except _GuardianRequestCancelled as exc:
                # ── Capture: request_cancelled (streaming, pre-stream outer) ──
                if _capture_ctx is not None:
                    _dispatch_capture_request_cancelled(
                        _capture_ctx, cancel_reason=exc.reason,
                        queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id),
                        duration_ms=(time.monotonic() - request_start_time) * 1000,
                    )
                await client.aclose()
                raise _request_cancel_http_exception(exc.request_id, exc.reason)
            except Exception as e:
                # ── Capture: request_failed (streaming, pre-stream outer) ──
                if _capture_ctx is not None:
                    _dispatch_capture_request_failed(
                        _capture_ctx,
                        error_code="backend_request_failed",
                        http_status=502,
                        sanitized_message="Backend request failed",
                        queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id),
                        duration_ms=(time.monotonic() - request_start_time) * 1000,
                    )
                await client.aclose()
                raise HTTPException(status_code=502, detail=f"Backend request failed: {e}")

            if has_image_inputs:
                queue_wait_ms = _inference_queue.get_queue_wait_ms(request_id)
                if 200 <= resp.status_code < 400:
                    _model_manager.mark_vision_validation(
                        active_model_for_request,
                        "supported",
                        engine=engine or engine_for_activation(active_model_for_request),
                    )
                else:
                    body_bytes = await resp.aread()
                    headers = {
                        k: v for k, v in resp.headers.items()
                        if k.lower() not in ("transfer-encoding", "content-length")
                    }
                    await resp.aclose()
                    await client.aclose()
                    _slot.release()
                    mapped = _map_multimodal_backend_error(
                        active_model_for_request,
                        resp.status_code,
                        body_bytes,
                        request_id,
                        queue_wait_ms,
                        engine=engine or engine_for_activation(active_model_for_request),
                    )
                    if mapped is not None:
                        return mapped
                    return Response(
                        content=body_bytes,
                        status_code=resp.status_code,
                        headers=headers | _queue_headers(request_id, queue_wait_ms),
                    )

            usage_totals = {"prompt_tokens": 0, "completion_tokens": 0}

            # ── Capture: per-request stream assembler (fail-open) ──────
            _local_capture_assembler: StreamResponseAssembler | None = None
            if _capture_ctx is not None and _capture_policy_result is not None and _capture_policy_result.should_capture:
                _local_capture_assembler = StreamResponseAssembler()

            queue_wait_sink_ref = queue_wait_sink

            def _queued_keepalive_count() -> int:
                """Count the keepalives the relay emitted, read when the summary is written."""
                if queue_wait_sink_ref is None:
                    return 0
                return queue_wait_sink_ref.keepalives_emitted

            def _queued_queue_event_count() -> int:
                if queue_wait_sink_ref is None:
                    return 0
                return queue_wait_sink_ref.queue_events_emitted

            responses_sequence_fallback = 0

            def _next_responses_sequence() -> int:
                nonlocal responses_sequence_fallback
                if queue_wait_sink_ref is not None:
                    return queue_wait_sink_ref.next_responses_sequence_number()
                sequence = responses_sequence_fallback
                responses_sequence_fallback += 1
                return sequence

            responses_canonical_id = f"resp_{request_id}"
            responses_known_upstream_ids: set[str] = set()

            def _replace_upstream_response_ids(value: str) -> str:
                for old_id in responses_known_upstream_ids:
                    if old_id and old_id != responses_canonical_id and old_id in value:
                        value = value.replace(old_id, responses_canonical_id)
                return value

            responses_id_keys = {"id", "item_id", "call_id", "response_id"}

            def _rewrite_responses_id_fields(node) -> None:
                if isinstance(node, dict):
                    for key, value in node.items():
                        if isinstance(value, str) and key in responses_id_keys:
                            node[key] = _replace_upstream_response_ids(value)
                        elif isinstance(value, (dict, list)):
                            _rewrite_responses_id_fields(value)
                elif isinstance(node, list):
                    for entry in node:
                        _rewrite_responses_id_fields(entry)

            def _rewrite_responses_response_id(payload: dict) -> None:
                response_obj = payload.get("response")
                if isinstance(response_obj, dict):
                    old_id = response_obj.get("id")
                    if isinstance(old_id, str) and old_id != responses_canonical_id:
                        responses_known_upstream_ids.add(old_id)
                _rewrite_responses_id_fields(payload)

            def _renumber_responses_event_line(
                line: str, *, drop_created: bool = False,
            ) -> tuple[str, str | None]:
                """Give every emitted Responses event a monotonic sequence_number.

                Also rewrites the response id to this stream's canonical id
                (``resp_<request_id>``) so injected keepalives and upstream
                events agree, and returns the event type so the caller can
                drop a duplicate upstream ``response.created``.
                """
                if not line.startswith("data: "):
                    return line, None
                payload_text = line[6:].strip()
                if not payload_text or payload_text == "[DONE]":
                    return line, None
                try:
                    payload = json.loads(payload_text)
                except (TypeError, ValueError, json.JSONDecodeError):
                    return line, None
                if not isinstance(payload, dict):
                    return line, None
                event_type = payload.get("type")
                if not isinstance(event_type, str):
                    return line, None
                if event_type != "error" and not event_type.startswith("response."):
                    return line, None
                if event_type.startswith("response."):
                    _rewrite_responses_response_id(payload)
                if event_type == "response.created" and drop_created:
                    # Consumed for capture only: do not burn a sequence number
                    # the client will never see, but keep the id rewrite and
                    # record the upstream id for later item_id rewriting.
                    return "data: " + json.dumps(payload), event_type
                payload["sequence_number"] = _next_responses_sequence()
                return "data: " + json.dumps(payload), event_type

            def _on_stream_summary_logged() -> None:
                if queue_wait_sink_ref is not None:
                    queue_wait_sink_ref.inner_summary_logged = True

            async def stream_passthrough():
                cancel_cleanup_task = asyncio.create_task(
                    _close_on_request_cancel(
                        request_id,
                        lambda: _close_stream_resources(resp, client),
                    )
                )
                is_anthropic_stream = path == "messages"
                anthropic_input_tokens = 0
                anthropic_cache_read = 0
                # Set by every non-success exit (cancellation, closed stream,
                # client disconnect) so the row and the history record the
                # request as cancelled rather than completed.
                stream_cancelled = False
                sse_lines = None
                try:
                    watchdog = StreamProgressWatchdog(timeout_sec)
                    sse_lines = _iter_sse_lines_with_watchdog(
                        resp,
                        watchdog,
                        request_id=request_id,
                        route=f"/v1/{path}",
                        client_id=client_id,
                        model_name=active_model_for_request,
                        heartbeat_interval_s=_stream_heartbeat_interval_s,
                        cancel_event=_inference_queue.get_cancel_event(request_id),
                        keepalives_pre_counted=_queued_keepalive_count,
                        keepalive_path=path,
                        queue_events_pre_counted=_queued_queue_event_count,
                        on_summary_logged=_on_stream_summary_logged,
                    )
                    async for line in sse_lines:
                        # Responses events (upstream and injected) share one
                        # monotonic sequence_number space across the queued
                        # phase and the relayed stream (#221 review).
                        skip_responses_created = False
                        if path == "responses":
                            created_already_emitted = (
                                queue_wait_sink_ref is not None
                                and getattr(
                                    queue_wait_sink_ref,
                                    "responses_created_emitted",
                                    False,
                                )
                            )
                            if line.startswith("event:"):
                                event_name = line[len("event:"):].strip()
                                if event_name == "response.created" and created_already_emitted:
                                    # Drop the upstream event line together with
                                    # its duplicate data line so the client never
                                    # sees an orphan event name.
                                    skip_responses_created = True
                            else:
                                line, responses_event_type = _renumber_responses_event_line(
                                    line, drop_created=created_already_emitted
                                )
                                if (
                                    responses_event_type == "response.created"
                                    and created_already_emitted
                                ):
                                    # The queued phase already emitted a valid
                                    # response.created; do not duplicate it when
                                    # the upstream's own created event arrives.
                                    skip_responses_created = True
                        # ── Anthropic /v1/messages enrichment ───────────────────
                        # llama-server's Anthropic endpoint is missing some fields
                        # that Claude Code expects. Enrich SSE events on the fly.
                        if is_anthropic_stream:
                            # Convert keepalive comments to Anthropic ping events
                            if line.startswith(": guardian-keepalive"):
                                ping_event = _format_sse_event("ping", {"type": "ping"})
                                encoded_line = ping_event.encode("utf-8")
                                _update_live_request_usage(request, response_bytes_delta=len(encoded_line))
                                yield encoded_line
                                continue

                            # Enrich Anthropic SSE data lines with missing usage fields
                            if line.startswith("data: "):
                                enriched, anthropic_input_tokens, anthropic_cache_read = _enrich_anthropic_sse_line(
                                    line,
                                    input_tokens=anthropic_input_tokens,
                                    cache_read_tokens=anthropic_cache_read,
                                )
                                line = enriched

                        if line.startswith("data: "):
                            try:
                                data = json.loads(line[6:])
                                usage = data.get("usage") or {}
                                if not usage and isinstance(data.get("response"), dict):
                                    # Responses SSE (e.g. response.completed): usage
                                    # is nested under the response object.
                                    usage = data["response"].get("usage") or {}
                                output_chars_delta = 0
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
                                if "choices" in data and isinstance(data.get("choices"), list) and data["choices"]:
                                    delta = data["choices"][0].get("delta", {})
                                    if isinstance(delta, dict):
                                        output_chars_delta = len(_extract_assistant_delta_text(delta))
                                elif data.get("type") == "response.output_text.delta" and isinstance(data.get("delta"), str):
                                    # Responses SSE text delta — count it toward
                                    # the live output-chars metric.
                                    output_chars_delta = len(data["delta"])
                                encoded_line = (line + "\n").encode("utf-8")
                                _update_live_request_usage(
                                    request,
                                    prompt_tokens=usage_totals["prompt_tokens"],
                                    completion_tokens=usage_totals["completion_tokens"],
                                    output_chars_delta=output_chars_delta,
                                    response_bytes_delta=len(encoded_line),
                                )
                            except (TypeError, ValueError, json.JSONDecodeError):
                                encoded_line = (line + "\n").encode("utf-8")
                                _update_live_request_usage(request, response_bytes_delta=len(encoded_line))
                        else:
                            encoded_line = (line + "\n").encode("utf-8")
                            _update_live_request_usage(request, response_bytes_delta=len(encoded_line))
                        # ── Capture: feed SSE line to stream assembler ──
                        if _local_capture_assembler is not None:
                            try:
                                _local_capture_assembler.add_sse_line(line)
                            except Exception:
                                pass
                        if skip_responses_created:
                            continue
                        yield encoded_line
                except (asyncio.CancelledError, _GuardianRequestCancelled, httpx.StreamClosed, httpx.ReadError, httpx.RemoteProtocolError):
                    stream_cancelled = True
                except GeneratorExit:
                    # Closed by the response owner (client went away) rather
                    # than finished: record it as cancelled, not as a success.
                    stream_cancelled = True
                    raise
                finally:
                    # ── Bookkeeping first, awaits after ──────────────────
                    # This block is the only place a streaming request releases
                    # its live row and its queue slot (guardian#200). It can run
                    # under a cancellation (a client disconnect, or the async
                    # generator being closed while it was parked on a ``yield``),
                    # and a re-entrant CancelledError can be raised at ANY await
                    # below. Awaits therefore come last: everything that must be
                    # true afterwards is already done before the first one.
                    _record_request_token_usage(
                        client_id,
                        f"/v1/{path}",
                        active_model_for_request,
                        request=request,
                        prompt_tokens=usage_totals["prompt_tokens"],
                        completion_tokens=usage_totals["completion_tokens"],
                    )
                    _finish_live_request_usage(
                        request,
                        status_code=499
                        if stream_cancelled or _inference_queue.is_cancel_requested(request_id)
                        else resp.status_code,
                    )
                    _slot.release()
                    _model_manager.last_request_time = time.time()
                    _inference_queue.finish(request_id, outcome=_request_outcome(request_id))

                    # ── Capture: request_completed or request_cancelled ──
                    # Last of the sync steps: capture is fail-open and must not
                    # stand between the release above and the exit below.
                    _dispatch_capture_stream_completed(
                        request, request_id, client_id,
                        active_model_for_request, _capture_ctx,
                        _capture_policy_result, _local_capture_assembler,
                        usage_totals, path, resp.status_code,
                    )

                    # ── Resources: best-effort, after the bookkeeping ────
                    cancel_cleanup_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await cancel_cleanup_task
                    if sse_lines is not None:
                        aclose = getattr(sse_lines, "aclose", None)
                        if aclose is not None:
                            with suppress(asyncio.CancelledError, Exception):
                                await aclose()
                    with suppress(asyncio.CancelledError, Exception):
                        await resp.aclose()
                    with suppress(asyncio.CancelledError, Exception):
                        await client.aclose()
                    await _stop_background_task(disconnect_task)

            async def _release_stream_ownership(status_code: int) -> None:
                """Release everything the stream owned, whichever exit ran.

                The generator's ``finally`` is the normal path; this runs when
                the body ends or is abandoned, and covers what the generator
                cannot: a response that is closed before its first iteration
                never runs its ``finally`` at all. Every step is idempotent, so
                the two paths cannot double-count or double-release.
                """
                # Sync first: a re-entrant cancellation can cut any await
                # below, and these are the steps that must have happened.
                _finish_live_request_usage(request, status_code=status_code)
                _slot.release()
                _inference_queue.finish(request_id, outcome=_request_outcome(request_id))
                # Then the upstream resources the generator would have closed
                # had it started.
                await _close_stream_resources(resp, client)
                await _stop_background_task(disconnect_task)

            queue_wait_ms = _inference_queue.get_queue_wait_ms(request_id)
            response = OwnedStreamingResponse(
                StreamingResponse(
                    stream_passthrough(),
                    status_code=resp.status_code,
                    media_type="text/event-stream",
                    headers={
                        k: v for k, v in resp.headers.items()
                        if k.lower() not in ("transfer-encoding", "content-length")
                    } | {"X-Request-Id": request_id, "X-Queue-Wait-Ms": str(int(queue_wait_ms))},
                ),
                on_close=_release_stream_ownership,
            )
            _stream_generator_owns_release = True
            return response
        else:
            async with guarded_async_client(timeout=timeout, purpose="local-inference") as client:
                try:
                    post_task = asyncio.create_task(
                        client.post(
                            upstream_url,
                            content=body,
                            headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
                        )
                    )
                    resp = await _await_or_cancel_request(
                        post_task,
                        request_id,
                        cleanup=client.aclose,
                    )
                except httpx.ConnectError as e:
                    await _reload_backend_after_connect_error(path, e, engine=engine)
                    try:
                        post_task = asyncio.create_task(
                            client.post(
                                upstream_url,
                                content=body,
                                headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
                            )
                        )
                        resp = await _await_or_cancel_request(
                            post_task,
                            request_id,
                            cleanup=client.aclose,
                        )
                    except Exception as retry_error:
                        raise HTTPException(status_code=502, detail=f"Backend request failed after reload: {retry_error}")
                except _GuardianRequestCancelled as exc:
                    # ── Capture: request_cancelled (non-streaming) ──
                    _dispatch_capture_request_cancelled(
                        _capture_ctx, cancel_reason=exc.reason,
                        queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id),
                        duration_ms=(time.monotonic() - request_start_time) * 1000,
                    ) if _capture_ctx is not None else None
                    raise _request_cancel_http_exception(exc.request_id, exc.reason)
                except Exception as e:
                    # ── Capture: request_failed ──
                    _capture_error_code = _classify_capture_error(e)
                    _dispatch_capture_request_failed(
                        _capture_ctx,
                        error_code=_capture_error_code,
                        http_status=502,
                        sanitized_message=_sanitize_capture_error_message(e),
                        queue_wait_ms=_inference_queue.get_queue_wait_ms(request_id) if request_id else None,
                        duration_ms=(time.monotonic() - request_start_time) * 1000,
                    ) if _capture_ctx is not None else None
                    raise HTTPException(status_code=502, detail=f"Backend request failed: {e}")
                _slot.release()
                _model_manager.last_request_time = time.time()
                queue_wait_ms = _inference_queue.get_queue_wait_ms(request_id)
                if path in ("chat/completions", "completions", "embeddings", "messages", "responses"):
                    try:
                        payload = resp.json()
                    except (TypeError, ValueError, json.JSONDecodeError):
                        payload = None
                    _record_usage_from_payload(client_id, f"/v1/{path}", active_model_for_request, payload, request=request)
                # ── Capture: request_completed (non-streaming) ──
                if path in ("chat/completions", "messages", "responses", "completions", "embeddings") and not capture_dispatched:
                    _dispatch_capture_nonstream_completed(
                        request, request_id, client_id,
                        active_model_for_request, _capture_ctx,
                        _capture_policy_result, payload, resp.status_code,
                        request_start_time,
                    )
                    capture_dispatched = True
                if has_image_inputs:
                    if 200 <= resp.status_code < 400:
                        _model_manager.mark_vision_validation(
                            active_model_for_request,
                            "supported",
                            engine=engine or engine_for_activation(active_model_for_request),
                        )
                    else:
                        mapped = _map_multimodal_backend_error(
                            active_model_for_request,
                            resp.status_code,
                            resp.content,
                            request_id,
                            queue_wait_ms,
                            engine=engine or engine_for_activation(active_model_for_request),
                        )
                        if mapped is not None:
                            return mapped
                # ── Anthropic /v1/messages non-streaming enrichment ──────
                # Enrich llama-server's Anthropic response with missing usage
                # fields (cache_creation_input_tokens, etc.) that Claude Code expects.
                if path == "messages" and 200 <= resp.status_code < 400:
                    try:
                        anthropic_payload = json.loads(resp.content)
                        if isinstance(anthropic_payload, dict):
                            anthropic_payload = _enrich_anthropic_response(anthropic_payload)
                            enriched_content = json.dumps(anthropic_payload).encode("utf-8")
                            # Strip content-length/transfer-encoding — enriched
                            # content has a different size than the original.
                            safe_headers = {
                                k: v for k, v in resp.headers.items()
                                if k.lower() not in ("transfer-encoding", "content-length", "content-encoding")
                            }
                            return Response(
                                content=enriched_content,
                                status_code=resp.status_code,
                                headers=safe_headers | _queue_headers(request_id, queue_wait_ms),
                                media_type="application/json",
                            )
                    except (TypeError, ValueError, json.JSONDecodeError):
                        pass
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    headers=dict(resp.headers) | _queue_headers(request_id, queue_wait_ms),
                )
    finally:
        # Cancellation can land in this cleanup while the function is already
        # unwinding or returning an already-built response (guardian #221
        # review). Shield the background-task await, complete the release
        # bookkeeping on every path, and let a constructed streaming response
        # be returned so its owner/relay can close it; otherwise re-raise the
        # cancellation after the release.
        disconnect_task = locals().get("disconnect_task")
        cleanup_task = asyncio.ensure_future(_stop_background_task(disconnect_task))
        cleanup_cancelled = False
        cleanup_error: BaseException | None = None
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            cleanup_cancelled = True
        except BaseException as exc:  # noqa: BLE001 - released below, then re-raised
            cleanup_error = exc
        if cleanup_cancelled and not cleanup_task.done():
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await cleanup_task
        elif cleanup_task.done() and not cleanup_task.cancelled():
            try:
                cleanup_task.result()
            except BaseException as exc:  # noqa: BLE001
                if cleanup_error is None:
                    cleanup_error = exc
        if not _stream_generator_owns_release:
            _slot.release()
            _inference_queue.finish(request_id, outcome=_request_outcome(request_id))
            if cleanup_cancelled:
                raise asyncio.CancelledError()
        if cleanup_error is not None:
            # A cleanup failure must not discard an already-built response or
            # skip the release: log it and let the pending return/exception
            # proceed (the stream owner closes a streaming response).
            logger.warning(
                "Local inference cleanup failed for request %s: %s",
                clean_log_value(str(request_id)),
                clean_log_value(str(cleanup_error)),
            )


# ── Queue-visibility stream (#221) ────────────────────────────────────


def _http_exception_event_parts(exc: HTTPException) -> tuple[str, str, int]:
    """Extract ``(message, code, status)`` from a FastAPI HTTPException detail."""
    detail = exc.detail
    message = str(detail)
    code = "stream_error"
    if isinstance(detail, dict):
        raw_message = detail.get("message")
        if isinstance(raw_message, str) and raw_message:
            message = raw_message
        elif isinstance(detail.get("error"), str):
            message = str(detail.get("error"))
        for key in ("error", "code"):
            raw = detail.get(key)
            if isinstance(raw, str) and raw:
                code = raw
                break
    return message, code, int(exc.status_code)


def _http_status_end_reason(
    status_code: int, code: str | None = None, message: str | None = None
) -> str:
    """Map a late HTTP refusal (after SSE headers) to a stream end reason."""
    if message == "client_disconnected":
        return "client_disconnect"
    if status_code == 499 or code in ("request_cancelled", "shutting_down"):
        return "cancelled"
    return "exception"


def _response_error_message(response: Response) -> str:
    """Best-effort message from a non-streaming error Response produced after SSE start."""
    body = getattr(response, "body", b"")
    try:
        payload = json.loads(body) if isinstance(body, (bytes, bytearray)) else None
    except (TypeError, ValueError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
        if isinstance(error, str):
            return error
        detail = payload.get("detail")
        if isinstance(detail, str):
            return detail
        if isinstance(detail, dict) and isinstance(detail.get("message"), str):
            return detail["message"]
    return "Guardian could not start the stream"


def _is_keepalive_chunk(chunk: bytes) -> bool:
    """Whether an inner-stream chunk carries only a keepalive, not upstream data.

    The relay keeps emitting event-shaped keepalives until a real upstream byte
    arrives (#221 review): a comment line, a blank separator line, or the
    Anthropic ``ping`` event (converted from the comment by ``stream_passthrough``)
    does not end that window.
    """
    stripped = chunk.strip()
    if not stripped:
        return True
    if stripped.startswith(b": guardian-keepalive"):
        return True
    if stripped.startswith(b"event: ping"):
        return True
    first_line = stripped.split(b"\n", 1)[0]
    if first_line.startswith(b"data: "):
        try:
            payload = json.loads(first_line[6:])
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if isinstance(payload, dict) and payload.get("type") == "ping":
            return True
    return False


def _sse_error_event(
    sink: QueueWaitEventSink,
    *,
    message: str,
    code: str | None = None,
    error_type: str | None = None,
    status_code: int | None = None,
) -> str:
    """Build a late in-stream error event, monotonic on Responses streams."""
    sequence_number = (
        sink.next_responses_sequence_number() if sink.path == "responses" else 0
    )
    return build_sse_error_event(
        sink.path,
        message=message,
        code=code,
        error_type=error_type,
        status_code=status_code,
        sequence_number=sequence_number,
    )


class _QueuedStreamRelay:
    """Own a queued request's early SSE response until the real response is ready (#221).

    Phase 1 yields the queue-state/keepalive events collected by the sink while
    the request waited. Phase 2 relays the real response once the request runs.
    A request cancelled or disconnected while queued finalizes with the matching
    stream end reason, and the summary record carries the queue-phase
    ``keepalives_emitted`` count.
    """

    def __init__(
        self,
        sink: QueueWaitEventSink,
        continuation: asyncio.Task,
        request: Request,
    ) -> None:
        self._sink = sink
        self._continuation = continuation
        self._request = request
        self._closed = False
        self._relayed_stream = False
        self._logged = False
        self._inner_response: Response | None = None
        self._inner_closed = False
        self._lines = 0
        self._end_reason = "exception"
        self._heartbeat_s: float | None = None
        if sink.heartbeat_interval_s is not None:
            try:
                candidate = float(sink.heartbeat_interval_s)
            except (TypeError, ValueError):
                candidate = 0.0
            if candidate > 0:
                self._heartbeat_s = candidate

    def _deliver(self, text: str) -> bytes:
        chunk = text.encode("utf-8")
        self._lines += 1
        if callable(_update_live_request_usage):
            try:
                _update_live_request_usage(self._request, response_bytes_delta=len(chunk))
            except Exception:  # noqa: BLE001 - telemetry must not break the stream
                pass
        return chunk

    async def aiter_bytes(self):
        sink = self._sink
        try:
            # ── Phase 1: events while the request waits for a slot ──────
            while not sink.wait_finished.is_set() or not sink.events.empty():
                if sink.wait_finished.is_set():
                    while not sink.events.empty():
                        event = sink.events.get_nowait()
                        if event:
                            yield self._deliver(event)
                    break
                get_task = asyncio.create_task(sink.events.get())
                finished_task = asyncio.create_task(sink.wait_finished.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {get_task, finished_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    for task in (get_task, finished_task):
                        if not task.done():
                            task.cancel()
                    for task in (get_task, finished_task):
                        with suppress(asyncio.CancelledError):
                            await task
                if get_task in done:
                    event = get_task.result()
                    if event:
                        yield self._deliver(event)

            # ── Phase 2: the real response, now that the request runs ───
            # No queue-state events after the slot is granted, but model
            # resolution, backend loading and the upstream connect can still
            # outlast a client's event-counting idle timeout: keepalive events
            # continue until the first real upstream line is forwarded (#221
            # review), then stop.
            while not self._continuation.done():
                done, _pending = await asyncio.wait(
                    {self._continuation}, timeout=self._heartbeat_s
                )
                if done:
                    break
                yield self._deliver(self._sink.build_keepalive_event())
            response = await self._continuation
            self._inner_response = response
            if isinstance(response, StreamingResponse):
                self._relayed_stream = True
                body_iterator = response.body_iterator
                iterator = body_iterator.__aiter__()
                pending: asyncio.Future | None = None
                first_real_seen = False
                try:
                    while True:
                        if not first_real_seen and self._heartbeat_s:
                            if pending is None:
                                pending = asyncio.ensure_future(iterator.__anext__())
                            done, _pending = await asyncio.wait(
                                {pending}, timeout=self._heartbeat_s
                            )
                            if not done:
                                yield self._deliver(self._sink.build_keepalive_event())
                                continue
                            next_task, pending = pending, None
                            try:
                                chunk = next_task.result()
                            except StopAsyncIteration:
                                break
                        else:
                            try:
                                chunk = await iterator.__anext__()
                            except StopAsyncIteration:
                                break
                        data = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
                        if not first_real_seen and not _is_keepalive_chunk(data):
                            first_real_seen = True
                        self._lines += 1
                        yield data
                finally:
                    if pending is not None and not pending.done():
                        pending.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await pending
                    aclose = getattr(body_iterator, "aclose", None)
                    if aclose is not None:
                        with suppress(Exception):
                            await aclose()
                self._end_reason = "upstream_done"
            elif isinstance(response, Response):
                # A plain Response produced after the SSE headers were committed
                # (model-switch/preflight/backend refusal): report it in-stream.
                status_code = int(getattr(response, "status_code", 500))
                message = _response_error_message(response)
                self._end_reason = _http_status_end_reason(status_code, message=message)
                yield self._deliver(
                    _sse_error_event(
                        self._sink,
                        message=message,
                        code="stream_start_failed",
                        status_code=status_code,
                    )
                )
            else:
                raise RuntimeError("unexpected response type after queue wait")
        except (asyncio.CancelledError, GeneratorExit):
            self._end_reason = "client_disconnect"
            await self._abort("client_disconnected")
            raise
        except _GuardianRequestCancelled as exc:
            self._end_reason = (
                "client_disconnect" if exc.reason == "client_disconnected" else "cancelled"
            )
            try:
                yield self._deliver(
                    _sse_error_event(
                        self._sink,
                        message=str(exc.reason),
                        code="request_cancelled",
                        error_type="request_cancelled",
                    )
                )
            except Exception:  # noqa: BLE001 - stream is already being torn down
                pass
        except HTTPException as exc:
            message, code, status_code = _http_exception_event_parts(exc)
            self._end_reason = _http_status_end_reason(status_code, code, message)
            try:
                yield self._deliver(
                    _sse_error_event(
                        self._sink,
                        message=message,
                        code=code,
                        status_code=status_code,
                    )
                )
            except Exception:  # noqa: BLE001 - stream is already being torn down
                pass
        except Exception:  # noqa: BLE001 - reported in-stream and in the summary
            self._end_reason = "exception"
            try:
                yield self._deliver(
                    _sse_error_event(
                        self._sink,
                        message="Guardian failed while starting the stream",
                        code="stream_start_failed",
                    )
                )
            except Exception:  # noqa: BLE001 - stream is already being torn down
                pass
        finally:
            await self._finalize()

    async def _abort(self, reason: str) -> None:
        """Stop the continuation and record the disconnect on the queue entry."""
        continuation = self._continuation
        request_id = self._sink.request_id
        if not self._sink.wait_finished.is_set():
            # Still queued: stop the waiter first so its cancellation
            # bookkeeping cannot overwrite the reason recorded below.
            if not continuation.done():
                continuation.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await continuation
            if request_id:
                with suppress(Exception):
                    _inference_queue.cancel(request_id, reason=reason)
            return
        # Running (or already finished): request cancellation through the queue
        # first so the response's own bookkeeping records the cancelled outcome.
        if request_id:
            with suppress(Exception):
                _inference_queue.cancel(request_id, reason=reason)
        if not continuation.done():
            continuation.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await continuation

    async def _finalize(self) -> None:
        if self._closed:
            return
        self._closed = True
        continuation = self._continuation
        if not continuation.done():
            await self._abort("client_disconnected")
        else:
            with suppress(BaseException):
                continuation.result()
        await self._close_inner_response(self._inner_close_status_code())
        if self._logged:
            return
        if self._relayed_stream and getattr(self._sink, "inner_summary_logged", False):
            return
        self._logged = True
        log_stream_summary(
            request_id=self._sink.request_id,
            route=f"/v1/{self._sink.path}",
            client_id=self._sink.client_id,
            model_name=self._sink.model_name,
            end_reason=self._end_reason,
            keepalives_emitted=self._sink.keepalives_emitted,
            lines=self._lines,
            queue_events_emitted=self._sink.queue_events_emitted,
        )

    def _inner_close_status_code(self) -> int:
        """Status recorded when the inner response has to be closed unrelayed."""
        if self._end_reason == "client_disconnect":
            return 499
        response = self._inner_response
        status = getattr(response, "status_code", 200)
        return status if isinstance(status, int) else 200

    async def _close_inner_response(self, status_code: int) -> None:
        """Close the real response when the relay obtained it but never relayed it.

        The relay iterates ``response.body_iterator`` directly, so the inner
        ``OwnedStreamingResponse`` never runs its own ASGI close path. An
        unstarted async generator's ``aclose()`` runs no ``finally``, so without
        this the inner response's own-close hook (slot release, queue finish,
        live-row finish, upstream resource close) never runs when the client
        disconnects between continuation completion and the first inner chunk
        (guardian #221 blocking review). The hook is idempotent, so closing a
        response whose generator did run is harmless.
        """
        if self._inner_closed:
            return
        response = self._inner_response
        if response is None:
            continuation = self._continuation
            if continuation.done() and not continuation.cancelled():
                try:
                    result = continuation.result()
                except BaseException:
                    result = None
                if isinstance(result, Response):
                    self._inner_response = result
                    response = result
        if response is None:
            return
        self._inner_closed = True
        close_body = getattr(response, "_close_body", None)
        if callable(close_body):
            try:
                await close_body(status_code)
            except Exception:  # noqa: BLE001 - best-effort resource close
                pass
            return
        aclose = getattr(getattr(response, "body_iterator", None), "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001 - best-effort resource close
                pass

    async def on_body_closed(self, status_code: int) -> None:
        """OwnedStreamingResponse hook: the body was closed before its first chunk."""
        if not self._closed and not self._relayed_stream:
            self._end_reason = "client_disconnect"
        await self._finalize()


def _queued_stream_response(
    sink: QueueWaitEventSink,
    continuation: asyncio.Task,
    request: Request,
) -> OwnedStreamingResponse:
    """Build the early SSE response returned while a request still waits in the queue."""
    relay = _QueuedStreamRelay(sink, continuation, request)
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    if sink.request_id:
        headers["X-Request-Id"] = sink.request_id
    return OwnedStreamingResponse(
        StreamingResponse(
            relay.aiter_bytes(),
            status_code=200,
            media_type="text/event-stream",
            headers=headers,
        ),
        on_close=relay.on_body_closed,
    )
