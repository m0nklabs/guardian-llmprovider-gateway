import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware import Middleware

# ── Cloud inference helpers (Phase 5 extraction) ────────────────────
import app.cloud_inference as _cloud_inf

# ── Configuration loading (Phase 5 extraction) ───────────────────────
from app import config_loader as _config_loader

# ── Capture subsystem (opt-in, fail-open, disabled by default) ───────
from app.destination_policy import guarded_async_client
from app.upstream_url import backend_v1_url
from app.capture.integration import (
    capture_controller,
    get_capture_controller,
    get_capture_sink_snapshot,
)
from app.capture.policy import PolicyResult
from app.capture.schema import BuildContext
from app.capture.stream_assembler import StreamResponseAssembler

# ── Cloud inference forwarding (Phase 5 extraction) ──────────────────
from app.cloud_inference import forwarding as _cloud_forwarding

# ── Cloud inference routing (Phase 5 extraction) ────────────────────
from app.cloud_inference import routing as _cloud_routing
from app.engine.manager import ModelLoadError, ModelManager

# ── Admin API (Phase 5 extraction) ────────────────────────────────────
from app.gateway import admin_api as _admin_api

# ── Gateway capture dispatch (Phase 5 extraction) ────────────────────
from app.gateway import capture_dispatch as _capture_dispatch

# ── F5 remote lifecycle execution (caretaker /ensure hotpath) ────────
from app.gateway import caretaker_runtime as _caretaker_runtime

# ── Issue #34: caretaker-reported backend deaths (the /status death signal) ─
from app.gateway import backend_death as _backend_death

# ── Gateway helpers (Phase 5 extraction) ─────────────────────────────
from app.gateway import context_metadata as _ctx_meta

# ── Model discovery (Phase 5 extraction) ─────────────────────────────
from app.gateway import model_discovery as _model_discovery

# ── Model endpoints surface (OpenRouter-parity /v1/models/{id}/endpoints) ──
from app.gateway import model_endpoints as _model_endpoints

# ── Gateway normalization (Phase 5 extraction) ───────────────────────
from app.gateway import normalization as _normalization

# ── Gateway queue helpers (Phase 5 extraction) ──────────────────────
from app.gateway import queue_helpers as _queue_helpers

# ── Gateway v1 routing (Phase 5 extraction) ─────────────────────────
from app.gateway import routing as _gw_routing
from app.gateway import tts as _tts
from app.gateway import stt as _stt
from app.proxy import realtime as _realtime

# ── Session slots (Phase 5 extraction) ───────────────────────────────
from app.gateway import sessions as _sessions

# ── Gateway streaming helpers (Phase 5 extraction) ──────────────────
from app.gateway import streaming as _streaming

# ── Gateway usage tracking (Phase 5 extraction) ──────────────────────
from app.gateway import usage as _usage
from app.gateway.caretaker_client import (
    CaretakerError,
    CaretakerUnavailable,
    build_caretaker_client,
)

# ── Local model helpers (Phase 5 extraction) ──────────────────────────
from app.local_inference import models as _local_models

# ── Local inference (Phase 5 extraction) ─────────────────────────────
from app.local_inference import ollama as _local_ollama
from app.log_safety import clean_log_value
from app.paths import LLAMA_SLOTS_DIR

# ── Proxy lifespan (Phase 5 extraction) ──────────────────────────────
from app.proxy import admission as _admission
from app.proxy import drain as _drain
from app.proxy import lifespan as _lifespan

# ── Proxy process management (Phase 5 extraction) ───────────────────
from app.proxy import process as _process
from app.proxy.anthropic_bridge import (
    translate_openai_error_to_anthropic,
    translate_openai_response_to_anthropic,
    translate_openai_stream_to_anthropic,
)
from app.proxy.responses_bridge import (
    translate_chat_error_to_responses,
    translate_chat_response_to_responses,
    translate_openai_stream_to_responses,
)
from app.proxy.auth import (
    _token_fingerprint,
    enforce_key_model_allowed,
    generate_api_key,
    get_request_auth_context,
    load_api_keys,
    verify_api_key,
    verify_websocket_api_key,
)
from app.proxy.cloud_catalog import CloudModelCatalog
from app.proxy.openrouter_reference import ModelReferenceCatalog
from app.proxy.failover import (
    COOLDOWN_SECONDS,
    FAILURE_THRESHOLD,
    RATE_LIMIT_COOLDOWN_SECONDS,
    FailoverRegistry,
    ProviderHealthTracker,
)
from app.proxy.metrics import (
    get_metrics_output,
    update_capture_metrics,
    update_gpu_metrics_cached,
    update_queue_metrics,
    update_system_metrics,
)
from app.proxy.providers import CloudProvider, ProviderRegistry
from app.proxy.queue import DEFAULT_QUEUE_TIMEOUT_S, InferenceQueue
from app.proxy.ratelimit import RateLimitConfig, RateLimitRetryManager

# ── Proxy state container (Phase 5 extraction) ───────────────────────
from app.proxy.state import State as _State


def load_config() -> dict:
    """Load configuration from settings.yaml with sensible defaults (Phase 5: delegated)."""
    return _config_loader.load_config()


# Load config at module level
CONFIG = _config_loader.CONFIG

# Cloud LLM provider registry (OpenRouter, NVIDIA, …) — enables Guardian to
# act as a unified LLM router alongside its local GPU-backed llama-server.
provider_registry = ProviderRegistry()

# Initialize cloud_inference helpers with singleton registry
_cloud_inf.init(provider_registry)

# Dynamic cloud model catalog — fetches/normalizes/caches each provider's
# /v1/models into {provider}/{brand}/{model} addresses (cloud-access redesign).
cloud_catalog = CloudModelCatalog(provider_registry)
# Catalog consolidation (2026-09-02): the dynamic catalog is the SINGLE fetch
# source for provider /models — bind it as the registry's context-window reader
# (replaces the registry's own second HTTP fetch).
provider_registry.set_context_catalog_lookup(cloud_catalog.get_context_window)

# Cross-provider metadata reference catalog (OpenRouter-parity gap filling).
# Some providers advertise almost nothing in their own /v1/models (openai,
# google and nvidia return ids only), while another provider's catalog knows the
# same model in detail.  This reference source is keyed on the model identity
# ({brand}/{model}) and only ever FILLS a gap — it never changes which models are
# advertised, routed or allowlisted.  See docs/OPENROUTER_PARITY.md §2.
reference_catalog = ModelReferenceCatalog(provider_registry)


# ── Bare-name catalog probe (G3, 2026-09-02) ────────────────────────────
# Several providers may claim the same model_prefixes namespace (the G3
# incident: "z-ai/" was declared on both nvidia and openrouter, so bare
# "z-ai/glm-5.3-flash" resolved to nvidia — which 404s because its free-tier
# catalog contains no z-ai model). The probe gives the registry positive
# evidence: it answers whether the provider's live serving catalog actually
# contains the canonical model id. CloudModelCatalog.get_models_for_provider
# already applies each provider's catalog_allowlist, so the probe sees the
# true serving set. It must never raise: any failure counts as "no evidence"
# and resolution falls back to declaration order (cold start safe).
def _catalog_probe(canonical_model_id: str, provider_name: str) -> bool:
    try:
        return canonical_model_id in cloud_catalog.get_models_for_provider(provider_name)
    except Exception:  # noqa: BLE001 — fail-safe back to declaration order
        return False


provider_registry.set_catalog_probe(_catalog_probe)

# Cross-provider failover — lets a single logical model (e.g. minimax-m3) be
# served by multiple cloud providers via failover/{group} routes,
# automatically skipping a provider that is currently erroring/degraded.
failover_registry = FailoverRegistry()


def _catalog_input_modalities(provider_name: str, model_id: str) -> tuple[str, ...] | None:
    """Bridge the catalog modality reader into the failover lookup shape."""
    mods = cloud_catalog.get_model_modalities(provider_name, model_id)
    if not mods:
        return None
    input_mods = mods.get("input")
    return tuple(input_mods) if input_mods else None


# Trap 2 (2026-09-02): failover candidates without explicit config
# ``modalities`` are judged by the catalog's upstream-advertised capability.
failover_registry.set_modality_lookup(_catalog_input_modalities)
_failover_health_cfg = CONFIG.get("failover_health", {}) or {}
failover_health = ProviderHealthTracker(
    failure_threshold=int(_failover_health_cfg.get("failure_threshold", FAILURE_THRESHOLD)),
    cooldown_seconds=float(_failover_health_cfg.get("cooldown_seconds", COOLDOWN_SECONDS)),
    rate_limit_cooldown_seconds=float(_failover_health_cfg.get("rate_limit_cooldown_seconds", RATE_LIMIT_COOLDOWN_SECONDS)),
)
cloud_rate_limiter = RateLimitRetryManager(
    RateLimitConfig.from_mapping(CONFIG.get("cloud_retry", {}))
)

# Configuration
LLAMA_SERVER_URL = str(CONFIG.get("proxy", {}).get("target", "http://127.0.0.1:11440"))

def _load_vram_limit() -> int:
    """Return the VRAM budget (MB) from proxy.vram_limit_mb (Phase 5: delegated)."""
    return _config_loader.load_vram_limit(CONFIG)


SAFE_VRAM_LIMIT_MB = _load_vram_limit()


def _load_stream_heartbeat_interval_s() -> float | None:
    """Return the configured SSE heartbeat interval, or None when disabled (Phase 5: delegated)."""
    return _config_loader.load_stream_heartbeat_interval_s(CONFIG)


def _get_catalog_refresh_interval_seconds() -> float:
    return _config_loader.get_catalog_refresh_interval_seconds(CONFIG)


STREAM_HEARTBEAT_INTERVAL_S = _load_stream_heartbeat_interval_s()


def _load_stream_close_timeout_s() -> float:
    """Return the bounded timeout used for upstream stream cleanup (Phase 5: delegated)."""
    return _config_loader.load_stream_close_timeout_s(CONFIG)


STREAM_CLOSE_TIMEOUT_S = _load_stream_close_timeout_s()


def _load_grammar_config() -> dict:
    """Return the grammar section of the configuration (Phase 5: delegated)."""
    return _config_loader.load_grammar_config(CONFIG)


_GRAMMAR_CFG = _load_grammar_config()

# Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("Guardian")

PID_FILE = str(CONFIG.get("proxy", {}).get("pid_file", "guardian.pid"))
PROXY_PORT = int(CONFIG.get("proxy", {}).get("port", 11434))
_VISION_PROBE_IMAGE_DATA_URL: str | None = None


def _get_pid_file_path() -> Path:
    """Return the guardian pid file path (Phase 5: delegated)."""
    return _process.get_pid_file_path()


def _describe_process(pid: int) -> str | None:
    """Describe a process via ps (Phase 5: delegated)."""
    return _process.describe_process(pid)


def _get_process_cgroup(pid: int) -> str | None:
    """Return the cgroup slice for a pid (Phase 5: delegated)."""
    return _process.get_process_cgroup(pid)


def _get_proxy_listener_info(port: int = PROXY_PORT) -> dict[str, object | None] | None:
    """Inspect the process listening on the proxy port (Phase 5: delegated)."""
    return _process.get_proxy_listener_info(port=port)


def _get_pid_file_status() -> dict[str, object | None]:
    """Return pid file existence/alive status (Phase 5: delegated)."""
    return _process.get_pid_file_status()


async def _wait_for_proxy_listener_release(old_pid: int, timeout: float = 3.0) -> bool:
    """Wait until the old pid no longer owns the proxy port (Phase 5: delegated)."""
    return await _process.wait_for_proxy_listener_release(old_pid, timeout=timeout)


def _is_guardian_uvicorn_listener(listener: dict[str, object | None] | None) -> bool:
    """Return whether a listener looks like this Guardian app (Phase 5: delegated)."""
    return _process.is_guardian_uvicorn_listener(listener)


async def _stop_stale_guardian_listener(
    listener: dict[str, object | None] | None, timeout: float = 3.0
) -> bool:
    """Terminate a stale Guardian listener before rebinding (Phase 5: delegated)."""
    return await _process.stop_stale_guardian_listener(listener, timeout=timeout)


def _operation_state_for_phase(phase: str) -> str:
    """Map an operation phase to its startup-state value (Phase 5: delegated)."""
    return _process.operation_state_for_phase(phase)


def _startup_state_is_in_progress(state: str | None) -> bool:
    """Return whether a startup state is still in progress (Phase 5: delegated)."""
    return _process.startup_state_is_in_progress(state)


# ── Streaming helpers (delegated to app.gateway.streaming) ──────────
# Phase 5: extracted to app/gateway/streaming.py.

STREAM_TIMEOUT_EXTENSION_STEPS = _streaming.STREAM_TIMEOUT_EXTENSION_STEPS
STREAM_LOOP_REPEAT_THRESHOLD = _streaming.STREAM_LOOP_REPEAT_THRESHOLD

def _extract_assistant_message_text(message: dict[str, object]) -> str:
    return _streaming.extract_assistant_message_text(message)

def _extract_assistant_delta_text(delta: dict[str, object]) -> str:
    return _streaming.extract_assistant_delta_text(delta)

def _normalize_stream_progress_text(text: object) -> str:
    return _streaming.normalize_stream_progress_text(text)

def _extract_stream_progress_text(line: str) -> str:
    return _streaming.extract_stream_progress_text(line)

StreamProgressWatchdog = _streaming.StreamProgressWatchdog

def _build_stream_timeout(base_timeout_s: float) -> httpx.Timeout:
    return _streaming.build_stream_timeout(base_timeout_s)

def _build_sse_keepalive_comment(request_id: str | None = None) -> str:
    return _streaming.build_sse_keepalive_comment(request_id)

def _enrich_anthropic_sse_line(line: str, *, input_tokens: int = 0, cache_read_tokens: int = 0) -> tuple[str, int, int]:
    return _streaming.enrich_anthropic_sse_line(line, input_tokens=input_tokens, cache_read_tokens=cache_read_tokens)

def _enrich_anthropic_response(payload: dict) -> dict:
    return _streaming.enrich_anthropic_response(payload)

async def _iter_sse_lines_with_watchdog(
    response: httpx.Response,
    watchdog: StreamProgressWatchdog,
    *,
    request_id: str | None = None,
    route: str | None = None,
    client_id: str | None = None,
    model_name: str | None = None,
    heartbeat_interval_s: float | None = None,
    cancel_event: asyncio.Event | None = None,
) -> AsyncIterator[str]:
    async for line in _streaming.iter_sse_lines_with_watchdog(
        response,
        watchdog,
        request_id=request_id,
        route=route,
        client_id=client_id,
        model_name=model_name,
        heartbeat_interval_s=heartbeat_interval_s,
        cancel_event=cancel_event,
    ):
        yield line




def _reset_startup_check_status(
    *,
    source: str,
    phase: str,
    target_model: str | None,
    requested_model: str | None = None,
    owner: str | None = None,
) -> int:
    """Start a new startup-check generation (Phase 5: delegated)."""
    return _process.reset_startup_check_status(
        source=source,
        phase=phase,
        target_model=target_model,
        requested_model=requested_model,
        owner=owner,
    )


def _mark_startup_check_status(
    state: str,
    error: str | None = None,
    *,
    generation: int | None = None,
    phase: str | None = None,
    source: str | None = None,
    owner: str | None = None,
    target_model: str | None = None,
    requested_model: str | None = None,
    effective_model: str | None = None,
) -> None:
    """Update the startup-check state machine (Phase 5: delegated)."""
    _process.mark_startup_check_status(
        state,
        error,
        generation=generation,
        phase=phase,
        source=source,
        owner=owner,
        target_model=target_model,
        requested_model=requested_model,
        effective_model=effective_model,
    )


def _get_startup_check_status() -> dict[str, object | None]:
    """Return a snapshot of the startup-check state (Phase 5: delegated)."""
    return _process.get_startup_check_status()


async def _run_guardian_operation(
    *,
    source: str,
    phase: str,
    target_model: str | None,
    requested_model: str | None,
    owner: str | None,
    operation,
    generation: int,
):
    """Run a model operation with startup-state tracking (Phase 5: delegated)."""
    return await _process.run_guardian_operation(
        source=source,
        phase=phase,
        target_model=target_model,
        requested_model=requested_model,
        owner=owner,
        operation=operation,
        generation=generation,
    )


async def _run_startup_check_in_background(generation: int, target_model: str | None) -> None:
    """Run the startup check under the switch lock (Phase 5: delegated)."""
    await _process.run_startup_check_in_background(generation, target_model)


def _resolve_inference_model(raw_model: str | None, current_model: str) -> str | None:
    """Resolve an inference model name (Phase 5: delegated)."""
    return _local_models.resolve_inference_model(raw_model, current_model)


def _reject_unserved_inference_model(raw_model: str | None) -> None:
    """Raise a client-facing error for a model Guardian does not serve (Phase 5: delegated)."""
    _local_models.reject_unserved_inference_model(raw_model)


def _resolve_or_reject_inference_model(raw_model: str | None, current_model: str) -> str:
    """Resolve an inference model name and reject unknown or unserved values (Phase 5: delegated)."""
    return _local_models.resolve_or_reject_inference_model(raw_model, current_model)


def _resolve_auto_reload_model(requested_model: str | None = None) -> str:
    """Resolve the model Guardian should load when the backend is absent (Phase 5: delegated)."""
    return _local_models.resolve_auto_reload_model(requested_model)


# ── Queue helpers (delegated to app.gateway.queue_helpers) ──────────
# Phase 5: extracted to app/gateway/queue_helpers.py.

_GuardianRequestCancelled = _queue_helpers.GuardianRequestCancelled

def _queue_headers(request_id: str, queue_wait_ms: float) -> dict[str, str]:
    return _queue_helpers.queue_headers(request_id, queue_wait_ms)

def _request_cancel_http_exception(request_id: str, reason: str) -> HTTPException:
    return _queue_helpers.request_cancel_http_exception(request_id, reason)

async def _stop_background_task(task: asyncio.Task | None) -> None:
    await _queue_helpers.stop_background_task(task)

async def _watch_request_disconnect(request: Request, request_id: str, client_id: str) -> None:
    await _queue_helpers.watch_request_disconnect(request, request_id, client_id)

async def _begin_queued_request(request: Request, client_id: str, model: str) -> tuple[str, asyncio.Task]:
    return await _queue_helpers.begin_queued_request(request, client_id, model)

async def _await_or_cancel_request(
    operation_task: asyncio.Task,
    request_id: str,
    cleanup: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    return await _queue_helpers.await_or_cancel_request(operation_task, request_id, cleanup)

async def _close_stream_resources(response: httpx.Response, client: httpx.AsyncClient) -> None:
    await _queue_helpers.close_stream_resources(response, client)

async def _close_on_request_cancel(
    request_id: str,
    cleanup: Callable[[], Awaitable[None]],
) -> None:
    await _queue_helpers.close_on_request_cancel(request_id, cleanup)

def _request_outcome(request_id: str) -> str:
    return _queue_helpers.request_outcome(request_id)


# ── Capture helpers (fail-open, never block inference) ──────────────────

# ── Capture dispatch (delegated to app.gateway.capture_dispatch) ─────
# Phase 5: extracted to app/gateway/capture_dispatch.py.  Thin wrappers
# preserve existing call sites in server.py.

def _capture_client_fingerprint(request: Request, client_id: str) -> str | None:
    return _capture_dispatch.capture_client_fingerprint(request, client_id)

def _capture_ingress_protocol(path: str, endpoint: str) -> str:
    return _capture_dispatch.capture_ingress_protocol(path, endpoint)

def _capture_endpoint_from_request(request: Request) -> str:
    return _capture_dispatch.capture_endpoint_from_request(request)

def _dispatch_capture_request_received(
    request: Request,
    client_id: str,
    *,
    request_id: str,
    endpoint: str,
    ingress_protocol: str,
    route_type: str,
    requested_model: str | None,
    resolved_model: str | None = None,
    request_messages: list[dict[str, Any]] | None = None,
    request_parameters: dict[str, Any] | None = None,
    queue_wait_ms: float | None = None,
) -> Optional["PolicyResult"]:
    return _capture_dispatch.dispatch_capture_request_received(
        request, client_id,
        request_id=request_id, endpoint=endpoint,
        ingress_protocol=ingress_protocol, route_type=route_type,
        requested_model=requested_model, resolved_model=resolved_model,
        request_messages=request_messages, request_parameters=request_parameters,
        queue_wait_ms=queue_wait_ms,
    )

def _dispatch_capture_request_completed(
    ctx: BuildContext,
    *,
    policy_result: Optional["PolicyResult"] = None,
    response_content: str | None = None,
    tool_calls: list | None = None,
    tool_results: list | None = None,
    reasoning_content: str | None = None,
    finish_reason: str | None = None,
    native_finish_reason: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    completion_tokens_details: dict[str, Any] | None = None,
    native_tokens_reasoning: int | None = None,
    native_tokens_cached: int | None = None,
    cost: float | None = None,
    provider_name: str | None = None,
    queue_wait_ms: float | None = None,
    duration_ms: float | None = None,
    http_status: int | None = None,
    streamed: bool | None = None,
    streamed_ingress: bool | None = None,
    streamed_upstream: bool | None = None,
    incomplete: bool | None = None,
    attempts: int | None = None,
) -> None:
    _capture_dispatch.dispatch_capture_request_completed(
        ctx,
        policy_result=policy_result,
        response_content=response_content,
        tool_calls=tool_calls,
        tool_results=tool_results,
        reasoning_content=reasoning_content,
        finish_reason=finish_reason,
        native_finish_reason=native_finish_reason,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        completion_tokens_details=completion_tokens_details,
        native_tokens_reasoning=native_tokens_reasoning,
        native_tokens_cached=native_tokens_cached,
        cost=cost,
        provider_name=provider_name,
        queue_wait_ms=queue_wait_ms,
        duration_ms=duration_ms,
        http_status=http_status,
        streamed=streamed,
        streamed_ingress=streamed_ingress,
        streamed_upstream=streamed_upstream,
        incomplete=incomplete,
        attempts=attempts,
    )

def _dispatch_capture_request_failed(
    ctx: BuildContext,
    *,
    error_code: str,
    http_status: int | None = None,
    sanitized_message: str | None = None,
    queue_wait_ms: float | None = None,
    duration_ms: float | None = None,
    attempts: int | None = None,
    policy_result: Optional["PolicyResult"] = None,
) -> None:
    _capture_dispatch.dispatch_capture_request_failed(
        ctx,
        error_code=error_code,
        http_status=http_status,
        sanitized_message=sanitized_message,
        queue_wait_ms=queue_wait_ms,
        duration_ms=duration_ms,
        attempts=attempts,
    )

def _dispatch_capture_request_cancelled(
    ctx: BuildContext,
    *,
    cancel_reason: str,
    queue_wait_ms: float | None = None,
    duration_ms: float | None = None,
    attempts: int | None = None,
    policy_result: Optional["PolicyResult"] = None,
) -> None:
    _capture_dispatch.dispatch_capture_request_cancelled(
        ctx,
        cancel_reason=cancel_reason,
        queue_wait_ms=queue_wait_ms,
        duration_ms=duration_ms,
        attempts=attempts,
    )

def _dispatch_capture_stream_completed(
    request: Request,
    request_id: str,
    client_id: str,
    model_name: str,
    ctx: BuildContext | None,
    policy_result: Optional["PolicyResult"],
    assembler: StreamResponseAssembler | None,
    usage_totals: dict[str, Any],
    path: str,
    status_code: int,
) -> None:
    _capture_dispatch.dispatch_capture_stream_completed(
        request, request_id, client_id, model_name,
        ctx, policy_result, assembler, usage_totals, path, status_code,
    )

def _dispatch_capture_nonstream_completed(
    request: Request,
    request_id: str,
    client_id: str,
    model_name: str,
    ctx: BuildContext | None,
    policy_result: Optional["PolicyResult"],
    payload: dict[str, Any] | None,
    status_code: int,
    request_start_time: float,
) -> None:
    _capture_dispatch.dispatch_capture_nonstream_completed(
        request, request_id, client_id, model_name,
        ctx, policy_result, payload, status_code, request_start_time,
    )

def _classify_capture_error(exc: Exception) -> str:
    return _capture_dispatch.classify_capture_error(exc)

def _sanitize_capture_error_message(exc: Exception) -> str:
    return _capture_dispatch.sanitize_capture_error_message(exc)

def _messages_contain_image_input(messages: Any) -> bool:
    """Return True when any message carries an image input (Phase 5: delegated)."""
    return _normalization.messages_contain_image_input(messages)


def _build_probe_image_data_url() -> str:
    """Build a tiny white PNG data URL for multimodal runtime probes (Phase 5: delegated)."""
    return _normalization.build_probe_image_data_url()


def _extract_backend_error_message(body: bytes) -> str:
    """Extract a human-readable error message from a backend error body (Phase 5: delegated)."""
    return _normalization.extract_backend_error_message(body)


def _truncate_error_message(message: str, limit: int = 300) -> str:
    """Collapse and truncate an error message (Phase 5: delegated)."""
    return _normalization.truncate_error_message(message, limit=limit)


def _openai_error_response(
    *,
    status_code: int,
    message: str,
    error_type: str,
    code: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build a standard OpenAI-style error response (Phase 5: delegated)."""
    return _normalization.openai_error_response(
        status_code=status_code,
        message=message,
        error_type=error_type,
        code=code,
        headers=headers,
    )


async def _probe_multimodal_runtime(model_name: str) -> dict[str, Any]:
    """Probe the loaded backend for vision capability (Phase 5: delegated)."""
    return await _normalization.probe_multimodal_runtime(model_name)


async def _preflight_multimodal_request(
    model_name: str,
    request_id: str,
    queue_wait_ms: float,
) -> JSONResponse | None:
    """Return an error response when the backend cannot serve image input (Phase 5: delegated)."""
    return await _normalization.preflight_multimodal_request(model_name, request_id, queue_wait_ms)


def _desired_runtime_vision_enabled(model_name: str, has_image_inputs: bool) -> bool:
    """Return whether the backend should run with vision enabled (Phase 5: delegated)."""
    return _normalization.desired_runtime_vision_enabled(model_name, has_image_inputs)


def _model_disables_thinking_by_default(model_name: str) -> bool:
    """Return whether a configured model is a non-reasoning/special runtime (Phase 5: delegated)."""
    return _normalization.model_disables_thinking_by_default(model_name)


def _request_explicitly_disables_thinking(payload: dict[str, Any]) -> bool:
    """Return whether the request body disables thinking explicitly (Phase 5: delegated)."""
    return _normalization.request_explicitly_disables_thinking(payload)


def _apply_anthropic_thinking_to_llama_params(payload: dict[str, Any]) -> bool:
    """Translate Anthropic thinking blocks to llama-server params (Phase 5: delegated)."""
    return _normalization.apply_anthropic_thinking_to_llama_params(payload)


def _apply_request_reasoning_defaults(path: str, payload: dict[str, Any], model_name: str) -> bool:
    """Apply model-specific reasoning defaults to the request body (Phase 5: delegated)."""
    return _normalization.apply_request_reasoning_defaults(path, payload, model_name)


def _stringify_message_content(content: Any) -> str:
    """Flatten message content blocks into a plain string (Phase 5: delegated)."""
    return _normalization.stringify_message_content(content)


def _sanitize_messages_for_qwen_chat_template(messages: Any) -> Any:
    """Strip unsupported content shapes for the qwen chat template (Phase 5: delegated)."""
    return _normalization.sanitize_messages_for_qwen_chat_template(messages)


def _map_multimodal_backend_error(
    model_name: str,
    status_code: int,
    body: bytes,
    request_id: str,
    queue_wait_ms: float,
) -> JSONResponse | None:
    """Map multimodal backend failures to OpenAI error responses (Phase 5: delegated)."""
    return _normalization.map_multimodal_backend_error(
        model_name, status_code, body, request_id, queue_wait_ms,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown orchestration (Phase 5: delegated to app.proxy.lifespan)."""
    async with _lifespan.run_lifespan(app):
        yield


app = FastAPI(lifespan=lifespan)

# CORS — allow the dashboard UI on :11437 to call the proxy API on :11434
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# G1-03 admission: bound the request body on this surface too. Installed behind
# CORS (an oversized browser request still gets readable CORS headers on its
# typed 413) and ahead of the router (the body is never buffered past the
# bound). The dashboard surface gets the same middleware in app/main.py.
_admission.install_body_limit(app)

# Graceful shutdown (app/proxy/drain.py): once a drain begins, this gate answers
# every new request with the typed `503 shutting_down` + `Retry-After` before the
# router sees it, and it is where an admitted request registers itself so one
# that outlives the drain window can be terminated. Inserted between CORS and
# the body bound: a refused request must not be read off the socket first (the
# bound below would answer 413 for a body the drain never looked at), and a
# browser still gets readable headers on the 503.
app.user_middleware.insert(1, Middleware(_drain.DrainGateMiddleware))

model_manager = ModelManager()

# Initialize gateway context_metadata with singleton dependencies
_ctx_meta.init(
    model_manager,
    provider_registry,
    failover_registry,
    llama_server_url=LLAMA_SERVER_URL,
    cloud_catalog=cloud_catalog,
    reference_catalog=reference_catalog,
)

DEFAULT_CONTEXT_WINDOW = _ctx_meta.DEFAULT_CONTEXT_WINDOW
BACKEND_CONTEXT_CACHE_SECONDS = 5.0
_backend_context_cache: dict[str, tuple[float, int]] = {}
_backend_context_lock = asyncio.Lock()
_context_fallback_warnings: set[str] = set()


async def _idle_unload_watcher():
    """Background task: auto-unload llama-server after N minutes of inactivity (Phase 5: delegated)."""
    await _lifespan.idle_unload_watcher()


def get_gpu_metrics():
    """Query nvidia-smi totals (Phase 5: delegated)."""
    return _local_models.get_gpu_metrics()


def get_model_size(model_name: str) -> int:
    """Estimate model VRAM footprint in MB (Phase 5: delegated)."""
    return _local_models.get_model_size(model_name)


def get_model_timeout(model_name: str) -> int:
    """Calculate timeout based on model size using config tiers (Phase 5: delegated)."""
    return _local_models.get_model_timeout(model_name)


# Model switch concurrency lock - prevents race conditions when
# multiple requests try to switch models simultaneously
_model_switch_lock = asyncio.Lock()

# Initialize process management with constants + singletons
_process.init(
    model_manager=model_manager,
    model_switch_lock=_model_switch_lock,
    pid_file=PID_FILE,
    proxy_port=PROXY_PORT,
)



# Auth replaced by verify_api_key imported from app.proxy.auth

_local_models.init(
    model_manager=model_manager,
    provider_registry=provider_registry,
    failover_registry=failover_registry,
    config=CONFIG,
    safe_vram_limit_mb=SAFE_VRAM_LIMIT_MB,
    model_switch_lock=_model_switch_lock,
    reset_startup_check_status=_reset_startup_check_status,
    run_guardian_operation=_run_guardian_operation,
    model_load_error_cls=ModelLoadError,
)




# State container (Phase 5: delegated to app.proxy.state)
state = _State(vram_limit_mb=SAFE_VRAM_LIMIT_MB)

# Initialize usage tracking with the server State object
_usage.init(state)

# Initialize normalization with model manager + queue header helper
_normalization.init(
    model_manager=model_manager,
    llama_server_url=LLAMA_SERVER_URL,
    queue_headers=_queue_headers,
    grammar_validate_gbnf=_GRAMMAR_CFG.get("validate_gbnf", False),
)


def _get_queue_owner_id(request: Request, client_id: str | None) -> str | None:
    """Return the per-key queue ownership identity for the current request."""
    state_obj = getattr(request, "state", None)
    auth_context = getattr(state_obj, "auth_context", None)
    if isinstance(auth_context, dict):
        fingerprint = auth_context.get("key_fingerprint")
        if isinstance(fingerprint, str) and fingerprint.strip():
            return f"key:{fingerprint.strip()}"
    if isinstance(client_id, str) and client_id.strip():
        return f"client:{client_id.strip()}"
    return None


def _get_cloud_key_fingerprint(request: Request, client_id: str | None) -> str:
    """Return the stable Guardian-key identity used for cloud rate limiting."""
    auth_context = get_request_auth_context(request) or {}
    fingerprint = auth_context.get("key_fingerprint")
    if isinstance(fingerprint, str) and fingerprint.strip():
        return fingerprint.strip()
    return str(client_id or "unknown-client")

def _coerce_usage_int(value: object) -> int:
    """Convert token usage values to non-negative integers (Phase 5: delegated)."""
    return _usage.coerce_usage_int(value)


# Initialize capture dispatch with injected helpers
_capture_dispatch.init(get_request_auth_context, _coerce_usage_int)

# Initialize cloud routing with all dependencies
_cloud_routing.init(
    provider_registry, cloud_catalog, failover_registry, failover_health,
    get_request_auth_context,
    _capture_dispatch.capture_client_fingerprint,
    _capture_dispatch.capture_endpoint_from_request,
    _capture_dispatch.dispatch_capture_request_received,
    get_capture_controller,
    _cloud_inf.cloud_provider_for_request,
    _cloud_inf.cloud_provider_unavailable_error,
    _cloud_inf.adapt_openai_reasoning_params,
)


def _coerce_header_int(value: object) -> int:
    """Convert a header-like byte count to a non-negative integer (Phase 5: delegated)."""
    return _usage.coerce_header_int(value)


def _request_size_bytes(request: Request) -> int:
    """Best-effort byte count for the inbound request body (Phase 5: delegated)."""
    return _usage.request_size_bytes(request)


def _response_size_bytes(response: Response) -> int:
    """Best-effort byte count for the outbound response body (Phase 5: delegated)."""
    return _usage.response_size_bytes(response)


def _should_track_api_usage(path: str) -> bool:
    """Return whether the request path should count toward API usage (Phase 5: delegated)."""
    return _usage.should_track_api_usage(path)


def _get_usage_client_id(request: Request) -> str | None:
    """Extract the authenticated client name attached by auth (Phase 5: delegated)."""
    return _usage.get_usage_client_id(request)


def _get_usage_attribution(request: Request) -> dict[str, Any] | None:
    """Return request attribution details collected during auth (Phase 5: delegated)."""
    return _usage.get_usage_attribution(request)


def _get_live_usage_request_id(request: Request) -> str | None:
    """Return the dashboard request id bound to the current FastAPI request (Phase 5: delegated)."""
    return _usage.get_live_usage_request_id(request)


def _start_live_request_usage(request: Request) -> None:
    """Register the current API request as in-flight for dashboard polling (Phase 5: delegated)."""
    _usage.start_live_request_usage(request)


def _update_live_request_usage(
    request: Request,
    *,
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
    """Push incremental request metadata into the live dashboard tracker (Phase 5: delegated)."""
    _usage.update_live_request_usage(
        request,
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


def _finish_live_request_usage(
    request: Request,
    *,
    status_code: int,
    response_bytes: int | None = None,
) -> None:
    """Finalize the live dashboard request entry and fold it into history (Phase 5: delegated)."""
    _usage.finish_live_request_usage(request, status_code=status_code, response_bytes=response_bytes)


def _set_request_usage_metadata(
    request: Request,
    *,
    model: str | None = None,
    streamed: bool | None = None,
) -> None:
    """Attach request metadata for dashboard usage snapshots (Phase 5: delegated)."""
    _usage.set_request_usage_metadata(request, model=model, streamed=streamed)


def _record_request_token_usage(
    client_id: str | None,
    endpoint: str,
    model: str | None,
    *,
    request: Request | None = None,
    attribution: dict[str, Any] | None = None,
    prompt_tokens: object = 0,
    completion_tokens: object = 0,
) -> None:
    """Store token usage for a completed request when available (Phase 5: delegated)."""
    _usage.record_request_token_usage(
        client_id,
        endpoint,
        model,
        request=request,
        attribution=attribution,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


def _record_usage_from_payload(
    client_id: str | None,
    endpoint: str,
    model: str | None,
    payload: dict[str, Any] | None,
    *,
    request: Request | None = None,
    attribution: dict[str, Any] | None = None,
) -> None:
    """Extract OpenAI-style usage fields from a JSON payload (Phase 5: delegated)."""
    _usage.record_usage_from_payload(
        client_id,
        endpoint,
        model,
        payload,
        request=request,
        attribution=attribution,
    )


@app.middleware("http")
async def track_api_usage_middleware(request: Request, call_next):
    """Track aggregate API usage for dashboard monitoring (Phase 5: delegated)."""
    return await _usage.track_api_usage(request, call_next)


# --- Inference queue: serializes access to single-slot backend ---
def _load_queue_config() -> dict:
    """Return the queue section of the configuration (Phase 5: delegated)."""
    return _config_loader.load_queue_config(CONFIG)


_queue_cfg = _load_queue_config()
# G1-03: the waiting depth is an admission bound (`admission.queue_max_depth`),
# resolved once here because the queue object is built at startup — restart-only,
# exactly like the rest of the queue section. `None` means "the configured bound
# could not be resolved"; the queue then refuses every submission (fail-closed)
# instead of silently waiting unbounded.
_admission_limits = _admission.resolve_limits()
inference_queue = InferenceQueue(
    max_concurrent=_queue_cfg.get("max_concurrent", 1),
    queue_timeout=_queue_cfg.get("queue_timeout_seconds", DEFAULT_QUEUE_TIMEOUT_S),
    history_ttl=_queue_cfg.get("history_ttl", 300),
    max_queue_depth=_admission_limits.queue_max_depth,
)

# Graceful shutdown: the coordinator owns the drain policy (app/proxy/drain.py)
# and needs the queue so a request that is still waiting when the drain begins
# can be shed with 503 + Retry-After instead of being woken up for a slot on a
# process that is going away.
shutdown_coordinator = _drain.get_coordinator()
shutdown_coordinator.attach_queue(inference_queue)

# Build the remote caretaker control-API client (F5 GATEWAY_MANAGER_SPLIT).
# management_url comes from the local provider config; CARETAKER_KEY comes from
# the gateway env (loaded early by app/main.py's load_dotenv).  Built eagerly so
# the lifespan idle-unload watcher and /admin/unload share one client.  On build
# failure the service stays bootable and the lifecycle-execution call sites log
# an error at call time instead of at import.
try:
    caretaker_client = build_caretaker_client(CONFIG)
except ValueError as _caretaker_build_err:
    logger.error("Caretaker client could not be built: %s", _caretaker_build_err)
    caretaker_client = None

# F5 tranche 2: the request hotpath (auto-reload/switch, connect-error
# recovery) executes lifecycle through the caretaker /ensure first, with the
# gateway's own ModelManager as the local fallback.
_caretaker_runtime.init(
    model_manager=model_manager,
    caretaker_client=caretaker_client,
)

# Issue #34: the out-of-band backend-death signal.  The observer reads the
# caretaker's optional `last_death`/`backend_alive` fields where /api/status
# already reads backend state, and turns a reported death into a CrashRecord.
# Built even with `caretaker_client is None`: it then reports `not_configured`
# and the status body keeps its pre-#34 meaning.
backend_death_observer = _backend_death.BackendDeathObserver(
    caretaker_client, model_manager
)

_lifespan.init(
    proxy_port=PROXY_PORT,
    pid_file=PID_FILE,
    get_pid_file_path=_process.get_pid_file_path,
    get_pid_file_status=_process.get_pid_file_status,
    get_proxy_listener_info=_process.get_proxy_listener_info,
    wait_for_proxy_listener_release=_process.wait_for_proxy_listener_release,
    is_guardian_uvicorn_listener=_process.is_guardian_uvicorn_listener,
    stop_stale_guardian_listener=_process.stop_stale_guardian_listener,
    reset_startup_check_status=_process.reset_startup_check_status,
    mark_startup_check_status=_process.mark_startup_check_status,
    operation_state_for_phase=_process.operation_state_for_phase,
    run_startup_check_in_background=_process.run_startup_check_in_background,
    set_startup_check_task=_process.set_startup_check_task,
    cancel_startup_check_task=_process.cancel_startup_check_task,
    model_manager=model_manager,
    capture_controller=capture_controller,
    inference_queue=inference_queue,
    shutdown_coordinator=shutdown_coordinator,
    caretaker_client=caretaker_client,
    cloud_catalog=cloud_catalog,
    reference_catalog=reference_catalog,
    catalog_refresh_interval_s=_get_catalog_refresh_interval_seconds(),
)

# Initialize session slots with the llama-server URL + slots dir
_sessions.init(
    llama_server_url=LLAMA_SERVER_URL,
    session_slots_dir=LLAMA_SLOTS_DIR,
)

# Initialize streaming helpers with queue + timeout constants
_streaming.init(inference_queue, _GuardianRequestCancelled, STREAM_HEARTBEAT_INTERVAL_S, STREAM_CLOSE_TIMEOUT_S)

# Initialize queue helpers with queue + usage helpers
_queue_helpers.init(inference_queue, _get_queue_owner_id, _update_live_request_usage, STREAM_CLOSE_TIMEOUT_S)

# Initialize cloud forwarding with all dependencies
_cloud_forwarding.init(
    resolve_cloud_attempts=_cloud_routing.resolve_cloud_attempts,
    prepare_cloud_candidate_request=_cloud_routing.prepare_cloud_candidate_request,
    extract_cloud_response_content=_cloud_routing.extract_cloud_response_content,
    extract_cloud_reasoning_content=_cloud_routing.extract_cloud_reasoning_content,
    extract_cloud_finish_reason=_cloud_routing.extract_cloud_finish_reason,
    guardian_debug_headers=_cloud_inf.guardian_debug_headers,
    is_retryable_cloud_error=_cloud_inf.is_retryable_cloud_error,
    sanitize_proxied_response_headers=_cloud_inf.sanitize_proxied_response_headers,
    messages_contain_image_input=_messages_contain_image_input,
    get_cloud_key_fingerprint=_get_cloud_key_fingerprint,
    set_request_usage_metadata=_set_request_usage_metadata,
    start_live_request_usage=_start_live_request_usage,
    update_live_request_usage=_update_live_request_usage,
    finish_live_request_usage=_finish_live_request_usage,
    record_request_token_usage=_record_request_token_usage,
    record_usage_from_payload=_record_usage_from_payload,
    coerce_usage_int=_coerce_usage_int,
    dispatch_capture_request_completed=_capture_dispatch.dispatch_capture_request_completed,
    dispatch_capture_request_cancelled=_capture_dispatch.dispatch_capture_request_cancelled,
    dispatch_capture_request_failed=_capture_dispatch.dispatch_capture_request_failed,
    classify_capture_error=_capture_dispatch.classify_capture_error,
    sanitize_capture_error_message=_capture_dispatch.sanitize_capture_error_message,
    iter_sse_lines_with_watchdog=_streaming.iter_sse_lines_with_watchdog,
    translate_openai_error_to_anthropic=translate_openai_error_to_anthropic,
    translate_openai_response_to_anthropic=translate_openai_response_to_anthropic,
    translate_openai_stream_to_anthropic=translate_openai_stream_to_anthropic,
    translate_chat_error_to_responses=translate_chat_error_to_responses,
    translate_chat_response_to_responses=translate_chat_response_to_responses,
    translate_openai_stream_to_responses=translate_openai_stream_to_responses,
    rate_limiter=cloud_rate_limiter,
    health_tracker=failover_health,
    guardian_request_cancelled=_GuardianRequestCancelled,
    stream_heartbeat_interval_s=STREAM_HEARTBEAT_INTERVAL_S,
    model_manager=model_manager,
    grammar_enabled=_GRAMMAR_CFG.get("enabled", True),
    grammar_cloud_auto_convert_json=_GRAMMAR_CFG.get("cloud_auto_convert_json", False),
    grammar_cloud_strict_mode=_GRAMMAR_CFG.get("cloud_strict_mode", False),
)




async def _reload_backend_after_connect_error(
    path: str, error: Exception, *, engine: str | None = None
) -> None:
    """Reload llama-server once after Guardian detects stale backend state (Phase 5: delegated)."""
    await _local_models.reload_backend_after_connect_error(path, error, engine=engine)


@app.post("/api/chat")
async def proxy_chat_ollama(request: Request, client_id: str = Depends(verify_api_key)):
    """Bridge Ollama-style chat requests to OpenAI-style Llama Server.

    Phase 5: implementation extracted to :mod:`app.local_inference.ollama`.
    """
    return await _local_ollama.chat_ollama(request, client_id)

@app.post("/api/generate")
async def proxy_generate_ollama(request: Request, client_id: str = Depends(verify_api_key)):
    """Bridge Ollama /api/generate (prompt-based) to /api/chat logic.

    Phase 5: implementation extracted to :mod:`app.local_inference.ollama`.
    """
    return await _local_ollama.generate_ollama(request, client_id)

@app.get("/api/tags")
async def proxy_tags_ollama(client_id: str = Depends(verify_api_key)):
    """Simulate Ollama /api/tags endpoint (Phase 5: delegated)."""
    return await _model_discovery.tags_ollama()


# Public liveness probe — no auth, no info leak.
# Used by external monitoring (monifuse, uptime checks). Returns 200 if Guardian
# proxy process is up; does NOT reflect llama-server backend health.
@app.get("/healthz")
async def healthz():
    return {"ok": True}


# ── Context metadata helpers (delegated to app.gateway.context_metadata) ──
# Phase 5: extracted to app/gateway/context_metadata.py.  These thin
# wrappers preserve the existing call sites in server.py.

def _apply_context_metadata(model_entry: dict[str, Any], context_window: int) -> dict[str, Any]:
    """Delegate to app.gateway.context_metadata.apply_context_metadata."""
    return _ctx_meta.apply_context_metadata(model_entry, context_window)


async def _get_loaded_backend_context_window(
    canonical_name: str, engine: str | None = None
) -> int | None:
    """Delegate to app.gateway.context_metadata.get_loaded_backend_context_window."""
    return await _ctx_meta.get_loaded_backend_context_window(
        canonical_name, engine=engine
    )


async def _resolve_context_window(
    public_name: str,
    canonical_name: str | None = None,
    cloud_attempts: list[tuple[CloudProvider, str]] | None = None,
    *,
    engine: str | None = None,
) -> int:
    """Delegate to app.gateway.context_metadata.resolve_context_window."""
    return await _ctx_meta.resolve_context_window(
        public_name, canonical_name, cloud_attempts, engine=engine
    )


def _warn_context_fallback(model_name: str) -> None:
    """Delegate to app.gateway.context_metadata.warn_context_fallback."""
    _ctx_meta.warn_context_fallback(model_name)


async def _enrich_model_context_metadata(
    model_entry: dict[str, Any],
    canonical_name: str | None = None,
    cloud_attempts: list[tuple[CloudProvider, str]] | None = None,
    *,
    engine: str | None = None,
) -> dict[str, Any]:
    """Delegate to app.gateway.context_metadata.enrich_model_context_metadata."""
    return await _ctx_meta.enrich_model_context_metadata(
        model_entry, canonical_name, cloud_attempts, engine=engine
    )


async def _build_model_metadata_entry(
    public_name: str,
    canonical_name: str,
    client_id: str,
    *,
    engine: str | None = None,
) -> dict[str, Any]:
    """Delegate to app.gateway.context_metadata.build_model_metadata_entry."""
    return await _ctx_meta.build_model_metadata_entry(
        public_name, canonical_name, client_id, engine=engine
    )


@app.get("/v1/models")
async def list_models(request: Request, client_id: str = Depends(verify_api_key)):
    """List available models from config and cloud providers (Phase 5: delegated)."""
    return await _model_discovery.list_models(request, client_id)


@app.get("/v1/models/{model_id:path}/endpoints")
async def get_model_endpoints(
    model_id: str,
    request: Request,
    client_id: str = Depends(verify_api_key),
):
    """Return OpenRouter-shaped serving endpoints for one model.

    Registered BEFORE the ``/v1/models/{model_id:path}`` catch-all: the ``path``
    converter is greedy, so the more specific ``/endpoints`` suffix must be
    matched first.  See app/gateway/model_endpoints.py.
    """
    return await _model_endpoints.model_endpoints(model_id, request, client_id)


@app.get("/v1/models/{model_id:path}")
async def get_model_metadata(
    model_id: str,
    request: Request,
    client_id: str = Depends(verify_api_key),
):
    """Return metadata for a configured canonical model, public alias, or cloud model (Phase 5: delegated)."""
    return await _model_discovery.model_metadata(model_id, request, client_id)


@app.post("/api/show")
async def show_model_ollama(request: Request, client_id: str = Depends(verify_api_key)):
    """Return Ollama-compatible metadata with an always-present context size (Phase 5: delegated)."""
    return await _model_discovery.show_model(request, client_id)


# --- Crash history & status endpoints ---

@app.post("/admin/unload")
async def admin_unload(client_id: str = Depends(verify_api_key)):
    """Stop llama-server immediately to free all VRAM (e.g. before running ComfyUI).

    Lifecycle *execution* is delegated to the caretaker control-API (F5
    GATEWAY_MANAGER_SPLIT).  The gateway keeps the invocation decision and maps
    the caretaker response back into the existing admin response shape.
    """
    # The caretaker is the INDEPENDENT lifecycle owner (F5 split): the
    # gateway-local flag can be stale relative to it — e.g. a direct operator
    # call to the caretaker's POST /ensure loads a model while the flag still
    # says unloaded.  A subsequent /admin/unload must then still free VRAM, not
    # report "already_unloaded" (review: focus-area, stale local flag).
    if model_manager.is_unloaded and caretaker_client is not None:
        try:
            status = await caretaker_client.status()
            caretaker_idle = bool(status.get("is_unloaded", False))
        except CaretakerUnavailable:
            # Unknown state (daemon down / transport blip / non-JSON 200): fail
            # safe — fall through and attempt the idempotent unload, rather
            # than reporting already_unloaded while an externally restarted
            # backend may still be holding VRAM (review: possible issue).
            caretaker_idle = False
        if caretaker_idle:
            return {"status": "already_unloaded", "message": "llama-server is already stopped"}
        # The caretaker only counts as idle when it confirms so explicitly;
        # otherwise fall through and unload (idempotent).
    elif model_manager.is_unloaded:
        return {"status": "already_unloaded", "message": "llama-server is already stopped"}
    if caretaker_client is None:
        # No remote caretaker configured (management_url/CARETAKER_KEY/daemon
        # absent): fall back to the local unload so VRAM freeing keeps working
        # during the F5 transition (review: deployment-dependency regression if
        # merged without a fallback).  The remote path takes over automatically
        # once build_caretaker_client succeeds.
        logger.warning("/admin/unload: caretaker client not configured; falling back to local unload")
        await model_manager.unload()
        return {"status": "unloaded", "message": f"Model '{model_manager.current_model}' unloaded — VRAM is free"}
    # Optimistic mark BEFORE the round-trip (same pattern as the idle-unload
    # watcher): a request arriving while the caretaker stops the backend sees
    # is_unloaded=True and the hotpath reloads instead of routing at a stopping
    # backend.  A concurrent reload completing during the round-trip flips the
    # state back to loaded; the guarded rollback below refuses to clobber it
    # (review: possible race — marking after the fact would undo that reload).
    prev_state = model_manager.snapshot_unload_state()
    model_manager.mark_unloaded_by_caretaker()
    try:
        await caretaker_client.unload()
    except CaretakerUnavailable as e:
        # Transport failure (daemon down / not deployed yet during F5 / network
        # down): we cannot know whether the unload happened; the local
        # systemctl stop is idempotent either way, so fall back to it instead
        # of a 503 — the operator must always be able to free VRAM (review:
        # possible regression).  Only when the optimistic state is still ours
        # (no concurrent reload) do we fall back; otherwise another path
        # manages the backend.
        if model_manager.rollback_unload_if_unchanged(prev_state):
            if prev_state["is_unloaded"]:
                # The local flag was stale-True and the caretaker reported a
                # loaded backend (or is unreachable); a local unload() would
                # no-op on the stale flag, so we cannot confirm VRAM was freed —
                # fail with 503 instead of claiming success (review: possible
                # bug).
                logger.error(
                    "/admin/unload failed for client=%s path=/admin/unload: caretaker "
                    "unavailable and local state says unloaded; cannot confirm VRAM freed: %s",
                    clean_log_value(str(client_id)),
                    clean_log_value(str(e)),
                )
                raise HTTPException(
                    status_code=503,
                    detail="unload_failed: caretaker unreachable and local state says unloaded",
                ) from e
            logger.warning(
                "/admin/unload caretaker unavailable for client=%s; falling back to local unload: %s",
                clean_log_value(str(client_id)),
                clean_log_value(str(e)),
            )
            try:
                await model_manager.unload()
            except Exception as exc:
                # Wrap the fallback: a failing local unload must surface as a
                # clear 503 (with cause), not escape the handler as a raw 500.
                logger.exception(
                    "/admin/unload local fallback unload failed for client=%s path=/admin/unload: %s",
                    clean_log_value(str(client_id)),
                    clean_log_value(str(exc)),
                )
                raise HTTPException(
                    status_code=503,
                    detail="unload_failed: local fallback unload failed",
                ) from exc
        else:
            logger.error(
                "/admin/unload failed for client=%s path=/admin/unload: caretaker call failed: %s",
                clean_log_value(str(client_id)),
                clean_log_value(str(e)),
            )
            raise HTTPException(
                status_code=503,
                detail="unload_failed: caretaker unreachable and backend state changed",
            ) from e
    except CaretakerError as e:
        # Expected: remote refusal — the caretaker never stopped the backend.
        # Roll back the optimistic mark; a concurrent reload is left untouched
        # because rollback_unload_if_unchanged refuses to clobber fresh state.
        model_manager.rollback_unload_if_unchanged(prev_state)
        logger.error(
            "/admin/unload failed for client=%s path=/admin/unload: caretaker call failed: %s",
            clean_log_value(str(client_id)),
            clean_log_value(str(e)),
        )
        raise HTTPException(
            status_code=503,
            detail="unload_failed: caretaker refused the unload",
        ) from e
    # 200 is always a success; the optimistic mark already reconciled the
    # manager.  A repeat /admin/unload reports already_unloaded via the guard
    # above; the hotpath auto-reload fires on the next request.
    return {"status": "unloaded", "message": f"Model '{model_manager.current_model}' unloaded — VRAM is free"}


@app.post("/admin/load")
async def admin_load(request: Request, client_id: str = Depends(verify_api_key)):
    """Reload llama-server. Optionally pass {"model": "name"} to load a specific model (Phase 5: delegated)."""
    return await _admin_api.admin_load(request, client_id)


# ── Cloud credential management API ───────────────────────────────────


@app.get("/api/keys")
async def list_api_keys(client_id: str = Depends(verify_api_key)):
    """list_api_keys (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.list_api_keys(client_id)


@app.post("/api/keys")
async def create_api_key(request: Request, client_id: str = Depends(verify_api_key)):
    """create_api_key (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.create_api_key(request, client_id)



@app.get("/api/cloud/ratelimit-stats")
async def get_cloud_ratelimit_stats(request: Request, client_id: str = Depends(verify_api_key)):
    """get_cloud_ratelimit_stats (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.get_cloud_ratelimit_stats(request, client_id)


@app.get("/api/cloud/providers")
async def list_cloud_providers(client_id: str = Depends(verify_api_key)):
    """list_cloud_providers (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.list_cloud_providers(client_id)


@app.get("/api/cloud/catalog")
async def list_cloud_catalog(client_id: str = Depends(verify_api_key)):
    """Return the current dynamic cloud catalog state (per provider)."""
    return await _admin_api.list_cloud_catalog(client_id)


@app.post("/api/cloud/catalog/refresh")
async def refresh_cloud_catalog(client_id: str = Depends(verify_api_key)):
    """Force a refresh of every configured provider's dynamic cloud catalog."""
    return await _admin_api.refresh_cloud_catalog(client_id)


@app.get("/api/engine-notices")
async def list_engine_notices(client_id: str = Depends(verify_api_key), limit: int = 50):
    """Engine-routing notices written by the reload path (Phase 5: delegated).

    ``limit`` caps how many of the most recent records are returned (default 50).
    """
    return await _admin_api.engine_notices(client_id, limit=limit)


@app.post("/api/config/reload")
async def reload_config(
    client_id: str = Depends(verify_api_key), hold_until: str | None = None
):
    """Live-reload settings.yaml without restarting.

    Admin-only (any valid Guardian key that can reach the admin API).
    Re-reads provider lists, failover groups, the cloud model catalog,
    capture (cloud_capture / cloud_model_prefixes / policies), failover
    health and cloud_retry. See app/gateway/admin_api.py:reload_config.

    ``hold_until`` is an optional ISO timestamp declaring that any engine-routing
    change this reload applies is a TEMPORARY hold (a verification flip) rather
    than a lasting decision. It lands in the engine-notice record so a monitor can
    say "engine held until <ts>, a tick may be skipped" instead of diagnosing a
    broken caretaker. Omitted means the change is intended to last.
    """
    return await _admin_api.reload_config(client_id, hold_until=hold_until)


@app.get("/api/cloud/models")
async def list_cloud_models(request: Request, client_id: str = Depends(verify_api_key)):
    """list_cloud_models (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.list_cloud_models(request, client_id)



@app.get("/api/crashes")
async def get_crash_history(client_id: str = Depends(verify_api_key)):
    """get_crash_history (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.get_crash_history(client_id)


@app.get("/api/status")
async def get_server_status(client_id: str = Depends(verify_api_key)):
    """get_server_status (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.get_server_status(client_id)


@app.get("/api/capture/status")
async def get_capture_status(client_id: str = Depends(verify_api_key)):
    """get_capture_status (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.get_capture_status(client_id)


@app.post("/api/capture/rotate")
async def rotate_capture_file(client_id: str = Depends(verify_api_key)):
    """rotate_capture_file (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.rotate_capture_file(client_id)



# --- Prometheus metrics endpoint (client scope — issue #46) ---

@app.get("/metrics")
async def prometheus_metrics(client_id: str = Depends(verify_api_key)):
    """Expose Prometheus-compatible metrics for Grafana/alerting.

    Requires a key holding the ``client`` scope: the payload names models and
    exposes queue depth and process state, i.e. reconnaissance data, so it is
    no longer an anonymous LAN surface (issue #46). ``GET /healthz`` remains
    public because a liveness probe must not need a key.
    """
    update_queue_metrics(inference_queue)
    await update_gpu_metrics_cached()
    update_system_metrics(model_manager)
    update_capture_metrics(await get_capture_sink_snapshot())
    body, content_type = get_metrics_output()
    return Response(content=body, media_type=content_type)


# --- Scaler configuration endpoints ---

@app.get("/api/scaler")
async def get_scaler_config(client_id: str = Depends(verify_api_key)):
    """get_scaler_config (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.get_scaler_config(client_id)


@app.put("/api/scaler")
async def update_scaler_config(request: Request, client_id: str = Depends(verify_api_key)):
    """update_scaler_config (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.update_scaler_config(request, client_id)


@app.post("/api/scaler/reset")
async def reset_scaler_config(client_id: str = Depends(verify_api_key)):
    """reset_scaler_config (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.reset_scaler_config(client_id)


@app.post("/api/scaler/recommend")
async def scaler_recommend(request: Request, client_id: str = Depends(verify_api_key)):
    """scaler_recommend (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.scaler_recommend(request, client_id)



# --- Queue status endpoint (non-queued, always immediately available) ---

@app.get("/v1/queue/status")
async def queue_status(request: Request, client_id: str = Depends(verify_api_key)):
    """queue_status (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.queue_status(request, client_id)


@app.get("/v1/queue/requests/{request_id}")
async def queue_request_status(request_id: str, request: Request, client_id: str = Depends(verify_api_key)):
    """queue_request_status (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.queue_request_status(request_id, request, client_id)


@app.delete("/v1/queue/requests/{request_id}")
async def cancel_queue_request(request_id: str, request: Request, client_id: str = Depends(verify_api_key)):
    """cancel_queue_request (Phase 5: delegated to app.gateway.admin_api)."""
    return await _admin_api.cancel_queue_request(request_id, request, client_id)



# OpenAI-compatible /v1/ routes (used by OpenClaw and other OpenAI-compatible clients)
@app.get("/v1/{path:path}")
async def proxy_v1_get(path: str, request: Request, client_id: str = Depends(verify_api_key)):
    # Same rule as the POST path (issue #75): a GET may only reach an endpoint
    # under the backend's /v1 namespace. The query string is forwarded as typed
    # parameters — it selects among endpoints, it cannot change which one.
    upstream_url = backend_v1_url(LLAMA_SERVER_URL, path)
    # Per-key model allowlist (issue #159): this model-less passthrough has no
    # model ID to match against ``allowed_models``. A restricted key must not
    # cause local backend contact through it, so any non-empty allowlist denies
    # the route before the transport is built. Absent/null/empty stays
    # unrestricted and keeps the passthrough behaviour unchanged.
    if (get_request_auth_context(request) or {}).get("allowed_models"):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "model_not_allowed",
                "model": None,
                "message": "this Guardian key is restricted to a fixed model list",
            },
        )
    async with guarded_async_client(purpose="v1-passthrough") as client:
        resp = await client.get(upstream_url, params=request.query_params)
        return Response(content=resp.content, status_code=resp.status_code, headers=resp.headers)


# ── Cloud LLM router: forward to OpenRouter / NVIDIA / … ─────────────

# ── Cloud inference helpers (delegated to app.cloud_inference) ──────
# Phase 5: extracted to app/cloud_inference/__init__.py.  These thin
# wrappers preserve the existing call sites in server.py.

_PROVIDER_BASE_URLS = _cloud_inf.get_provider_base_urls()
_GOOGLE_MODEL_CATALOG_URL = _cloud_inf._GOOGLE_MODEL_CATALOG_URL
_GOOGLE_MODEL_CATALOG_TIMEOUT_S = _cloud_inf._GOOGLE_MODEL_CATALOG_TIMEOUT_S

def _normalize_google_model_id(model_id: str) -> str:
    return _cloud_inf.normalize_google_model_id(model_id)

def _parse_google_model_catalog(payload: Any) -> list[str]:
    return _cloud_inf.parse_google_model_catalog(payload)

def _provider_base_url(provider_name: str) -> str:
    return _cloud_inf.provider_base_url(provider_name)

def _cloud_provider_for_request(model_name: str) -> CloudProvider | None:
    return _cloud_inf.cloud_provider_for_request(model_name)

def _is_cloud_or_guardian_route(model_name: str) -> bool:
    return _cloud_inf.is_cloud_or_guardian_route(model_name)

def _cloud_provider_unavailable_error(provider: CloudProvider) -> HTTPException:
    return _cloud_inf.cloud_provider_unavailable_error(provider)

_RETRYABLE_STATUS_CODES = _cloud_inf._RETRYABLE_STATUS_CODES
_DEGRADED_ERROR_MARKERS = _cloud_inf._DEGRADED_ERROR_MARKERS

def _is_retryable_cloud_error(status_code: int, error_body_text: str) -> bool:
    return _cloud_inf.is_retryable_cloud_error(status_code, error_body_text)

_HOP_BY_HOP_RESPONSE_HEADERS = _cloud_inf._HOP_BY_HOP_RESPONSE_HEADERS

def _sanitize_proxied_response_headers(headers: Any) -> dict[str, str]:
    return _cloud_inf.sanitize_proxied_response_headers(headers)

def _guardian_debug_headers(
    provider: CloudProvider,
    upstream_model: str,
    failover_group: str | None,
) -> dict[str, str]:
    return _cloud_inf.guardian_debug_headers(provider, upstream_model, failover_group)


# ── Cloud routing (delegated to app.cloud_inference.routing) ────────
# Phase 5: extracted to app/cloud_inference/routing.py.

def _resolve_cloud_attempts(model_name: str, request: Request, client_id: str, *, requires_vision: bool = False) -> tuple[list[tuple[CloudProvider, str]], str | None]:
    return _cloud_routing.resolve_cloud_attempts(model_name, request, client_id, requires_vision=requires_vision)

def _resolve_cloud_vision_fallback(model_name: str) -> str | None:
    return _cloud_routing.resolve_cloud_vision_fallback(model_name)

# OpenAI reasoning wrappers (delegated to app.cloud_inference)
def _is_openai_reasoning_model(model_name: str) -> bool:
    return _cloud_inf.is_openai_reasoning_model(model_name)

def _adapt_openai_reasoning_params(provider: CloudProvider, upstream_model: str, body: dict[str, Any]) -> dict[str, Any]:
    return _cloud_inf.adapt_openai_reasoning_params(provider, upstream_model, body)

def _prepare_cloud_candidate_request(provider: CloudProvider, upstream_model: str, path: str, base_json_body: dict[str, Any], client_user_id: str | None = None) -> tuple[str, dict[str, Any], bytes, bool]:
    return _cloud_routing.prepare_cloud_candidate_request(provider, upstream_model, path, base_json_body, client_user_id)

def _extract_cloud_response_content(payload: dict[str, Any] | None) -> tuple[str | None, list | None]:
    return _cloud_routing.extract_cloud_response_content(payload)

def _setup_cloud_capture(request: Request, client_id: str, *, model_name: str, json_body: dict[str, Any], path: str) -> tuple[BuildContext | None, Optional["PolicyResult"], str | None, float | None]:
    return _cloud_routing.setup_cloud_capture(request, client_id, model_name=model_name, json_body=json_body, path=path)
async def _forward_to_cloud_provider(
    path: str,
    body: bytes,
    json_body: dict[str, Any],
    model_name: str,
    request: Request,
    client_id: str,
    *,
    capture_ctx: BuildContext | None = None,
    capture_policy_result: Optional["PolicyResult"] = None,
    cloud_request_id: str | None = None,
    cloud_capture_start_time: float | None = None,
) -> Response:
    """Forward an inference request to a cloud LLM provider.

    Phase 5: implementation extracted to :mod:`app.cloud_inference.forwarding`;
    this wrapper preserves the server-side call sites and test surface.
    """
    return await _cloud_forwarding.forward_to_cloud_provider(
        path,
        body,
        json_body,
        model_name,
        request,
        client_id,
        capture_ctx=capture_ctx,
        capture_policy_result=capture_policy_result,
        cloud_request_id=cloud_request_id,
        cloud_capture_start_time=cloud_capture_start_time,
    )

# TTS routing (F6 extension): OpenAI-compatible speech via the Windows engine.
# Registered BEFORE the /v1/{path:path} catch-all so Starlette matches the
# specific path first.
@app.post("/v1/audio/speech")
async def tts_audio_speech(request: Request, client_id: str = Depends(verify_api_key)):
    """OpenAI-compatible /v1/audio/speech → qwen3tts-http engine (app/gateway/tts.py)."""
    return await _tts.handle_audio_speech(request, client_id)


@app.post("/v1/audio/transcriptions")
async def stt_audio_transcriptions(request: Request, client_id: str = Depends(verify_api_key)):
    """OpenAI-compatible /v1/audio/transcriptions → qwen3-asr sidecar (app/gateway/stt.py)."""
    return await _stt.handle_audio_transcriptions(request, client_id)


@app.websocket("/v1/realtime")
async def realtime_websocket(
    websocket: WebSocket,
    client_id: str | None = Depends(verify_websocket_api_key),
):
    """Relay one authenticated realtime-voice session to a cloud provider."""
    if client_id is None:
        # The dependency already sent the handshake denial response.
        return
    await _realtime.serve(websocket, client_id=client_id, provider_registry=provider_registry)


@app.post("/v1/{path:path}")
async def proxy_v1_post(path: str, request: Request, client_id: str = Depends(verify_api_key)):
    """OpenAI-compatible inference endpoint — cloud/local dispatch.

    Phase 5: implementation extracted to :mod:`app.gateway.routing`;
    this wrapper preserves the route registration and test surface.
    """
    return await _gw_routing.route_v1_post(path, request, client_id)

# Initialize local Ollama inference with all dependencies
_local_ollama.init(
    resolve_or_reject_inference_model=_resolve_or_reject_inference_model,
    is_cloud_or_guardian_route=_is_cloud_or_guardian_route,
    enforce_key_model_allowed=enforce_key_model_allowed,
    forward_to_cloud_provider=_forward_to_cloud_provider,
    begin_queued_request=_queue_helpers.begin_queued_request,
    request_cancel_http_exception=_queue_helpers.request_cancel_http_exception,
    capture_client_fingerprint=_capture_dispatch.capture_client_fingerprint,
    dispatch_capture_request_received=_capture_dispatch.dispatch_capture_request_received,
    resolve_auto_reload_model=_resolve_auto_reload_model,
    reset_startup_check_status=_reset_startup_check_status,
    run_guardian_operation=_run_guardian_operation,
    set_request_usage_metadata=_set_request_usage_metadata,
    build_stream_timeout=_streaming.build_stream_timeout,
    await_or_cancel_request=_queue_helpers.await_or_cancel_request,
    close_on_request_cancel=_queue_helpers.close_on_request_cancel,
    close_stream_resources=_queue_helpers.close_stream_resources,
    iter_sse_lines_with_watchdog=_streaming.iter_sse_lines_with_watchdog,
    coerce_usage_int=_coerce_usage_int,
    extract_assistant_delta_text=_streaming.extract_assistant_delta_text,
    update_live_request_usage=_update_live_request_usage,
    record_request_token_usage=_record_request_token_usage,
    finish_live_request_usage=_finish_live_request_usage,
    dispatch_capture_stream_completed=_capture_dispatch.dispatch_capture_stream_completed,
    request_outcome=_queue_helpers.request_outcome,
    stop_background_task=_queue_helpers.stop_background_task,
    extract_assistant_message_text=_streaming.extract_assistant_message_text,
    record_usage_from_payload=_record_usage_from_payload,
    dispatch_capture_request_cancelled=_capture_dispatch.dispatch_capture_request_cancelled,
    dispatch_capture_request_failed=_capture_dispatch.dispatch_capture_request_failed,
    classify_capture_error=_capture_dispatch.classify_capture_error,
    sanitize_capture_error_message=_capture_dispatch.sanitize_capture_error_message,
    dispatch_capture_nonstream_completed=_capture_dispatch.dispatch_capture_nonstream_completed,
    get_model_timeout=get_model_timeout,
    guardian_request_cancelled=_GuardianRequestCancelled,
    model_switch_lock=_model_switch_lock,
    llama_server_url=LLAMA_SERVER_URL,
    model_manager=model_manager,
    inference_queue=inference_queue,
    capture_controller=capture_controller,
    grammar_enabled=_GRAMMAR_CFG.get("enabled", True),
)

# Initialize gateway v1 routing with all dependencies
_gw_routing.init(
    resolve_or_reject_inference_model=_resolve_or_reject_inference_model,
    resolve_inference_model=_resolve_inference_model,
    is_cloud_or_guardian_route=_is_cloud_or_guardian_route,
    enforce_key_model_allowed=enforce_key_model_allowed,
    resolve_cloud_attempts=_cloud_routing.resolve_cloud_attempts,
    resolve_cloud_vision_fallback=_cloud_routing.resolve_cloud_vision_fallback,
    setup_cloud_capture=_cloud_routing.setup_cloud_capture,
    forward_to_cloud_provider=_forward_to_cloud_provider,
    apply_anthropic_thinking_to_llama_params=_normalization.apply_anthropic_thinking_to_llama_params,
    apply_request_reasoning_defaults=_normalization.apply_request_reasoning_defaults,
    sanitize_messages_for_qwen_chat_template=_normalization.sanitize_messages_for_qwen_chat_template,
    messages_contain_image_input=_normalization.messages_contain_image_input,
    begin_queued_request=_queue_helpers.begin_queued_request,
    request_cancel_http_exception=_queue_helpers.request_cancel_http_exception,
    capture_client_fingerprint=_capture_dispatch.capture_client_fingerprint,
    capture_endpoint_from_request=_capture_dispatch.capture_endpoint_from_request,
    capture_ingress_protocol=_capture_dispatch.capture_ingress_protocol,
    dispatch_capture_request_received=_capture_dispatch.dispatch_capture_request_received,
    dispatch_capture_request_cancelled=_capture_dispatch.dispatch_capture_request_cancelled,
    dispatch_capture_request_failed=_capture_dispatch.dispatch_capture_request_failed,
    dispatch_capture_nonstream_completed=_capture_dispatch.dispatch_capture_nonstream_completed,
    dispatch_capture_stream_completed=_capture_dispatch.dispatch_capture_stream_completed,
    classify_capture_error=_capture_dispatch.classify_capture_error,
    sanitize_capture_error_message=_capture_dispatch.sanitize_capture_error_message,
    resolve_auto_reload_model=_resolve_auto_reload_model,
    reset_startup_check_status=_reset_startup_check_status,
    run_guardian_operation=_run_guardian_operation,
    desired_runtime_vision_enabled=_normalization.desired_runtime_vision_enabled,
    preflight_multimodal_request=_normalization.preflight_multimodal_request,
    map_multimodal_backend_error=_normalization.map_multimodal_backend_error,
    set_request_usage_metadata=_set_request_usage_metadata,
    update_live_request_usage=_update_live_request_usage,
    finish_live_request_usage=_finish_live_request_usage,
    record_request_token_usage=_record_request_token_usage,
    record_usage_from_payload=_record_usage_from_payload,
    coerce_usage_int=_coerce_usage_int,
    get_model_timeout=get_model_timeout,
    build_stream_timeout=_streaming.build_stream_timeout,
    await_or_cancel_request=_queue_helpers.await_or_cancel_request,
    close_on_request_cancel=_queue_helpers.close_on_request_cancel,
    close_stream_resources=_queue_helpers.close_stream_resources,
    iter_sse_lines_with_watchdog=_streaming.iter_sse_lines_with_watchdog,
    extract_assistant_delta_text=_streaming.extract_assistant_delta_text,
    stringify_message_content=_normalization.stringify_message_content,
    reload_backend_after_connect_error=_reload_backend_after_connect_error,
    request_outcome=_queue_helpers.request_outcome,
    stop_background_task=_queue_helpers.stop_background_task,
    queue_headers=_queue_helpers.queue_headers,
    enrich_anthropic_response=_streaming.enrich_anthropic_response,
    enrich_anthropic_sse_line=_streaming.enrich_anthropic_sse_line,
    guardian_request_cancelled=_GuardianRequestCancelled,
    model_switch_lock=_model_switch_lock,
    llama_server_url=LLAMA_SERVER_URL,
    stream_heartbeat_interval_s=STREAM_HEARTBEAT_INTERVAL_S,
    model_manager=model_manager,
    inference_queue=inference_queue,
    capture_controller=capture_controller,
    grammar_enabled=_GRAMMAR_CFG.get("enabled", True),
    validate_grammar_field=_normalization.validate_grammar_field,
)

# Initialize model discovery with injected helpers (after _gw_routing.init so
# the shared cloud-attempt resolver is available)
_model_discovery.init(
    _model_manager=model_manager,
    _provider_registry=provider_registry,
    _cloud_catalog=cloud_catalog,
    _failover_registry=failover_registry,
    _get_request_auth_context=get_request_auth_context,
    _resolve_cloud_attempts=_cloud_routing.resolve_cloud_attempts,
    _build_model_metadata_entry=_build_model_metadata_entry,
    _enrich_model_context_metadata=_enrich_model_context_metadata,
    _resolve_context_window=_resolve_context_window,
    _get_model_size=get_model_size,
    _reference_catalog=reference_catalog,
)

# Initialize the OpenRouter-parity endpoints surface
# (/v1/models/{model_id}/endpoints).  Reuses the same singletons as discovery.
_model_endpoints.init(
    _provider_registry=provider_registry,
    _cloud_catalog=cloud_catalog,
    _reference_catalog=reference_catalog,
    _failover_registry=failover_registry,
    _model_manager=model_manager,
    _resolve_cloud_attempts=_cloud_routing.resolve_cloud_attempts,
    _resolve_context_window=_resolve_context_window,
)

# Initialize admin API with injected helpers (after all helpers are defined)
_admin_api.init(
    _model_manager=model_manager,
    _provider_registry=provider_registry,
    _cloud_catalog=cloud_catalog,
    _cloud_rate_limiter=cloud_rate_limiter,
    _inference_queue=inference_queue,
    _state=state,
    _llama_server_url=LLAMA_SERVER_URL,
    _proxy_port=PROXY_PORT,
    _PROVIDER_BASE_URLS=_PROVIDER_BASE_URLS,
    _get_cloud_key_fingerprint=_get_cloud_key_fingerprint,
    _get_request_auth_context=get_request_auth_context,
    _get_queue_owner_id=_get_queue_owner_id,
    _get_startup_check_status=_get_startup_check_status,
    _startup_state_is_in_progress=_startup_state_is_in_progress,
    _get_proxy_listener_info=_get_proxy_listener_info,
    _get_pid_file_status=_get_pid_file_status,
    _get_capture_controller=get_capture_controller,
    _get_gpu_metrics=get_gpu_metrics,
    _get_model_size=get_model_size,
    _load_api_keys=load_api_keys,
    _generate_api_key=generate_api_key,
    _token_fingerprint=_token_fingerprint,
    _model_switch_lock=_model_switch_lock,
    _reset_startup_check_status=_reset_startup_check_status,
    _run_guardian_operation=_run_guardian_operation,
    _reload_settings_config=_config_loader.reload_config,
    _failover_registry=failover_registry,
    _failover_health=failover_health,
    _reference_catalog=reference_catalog,
    _caretaker_death_observer=backend_death_observer,
)

async def start_proxy():
    import uvicorn
    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=PROXY_PORT,
        log_level="info",
        ws_max_size=_config_loader.REALTIME_MAX_MESSAGE_BYTES_LIMIT,
    )
    server = uvicorn.Server(config)
    await server.serve()


# ── Session slot filename sanitization ─────────────────────────────────
# Slots are written by llama-server under --slot-save-path ($HOME/llama_slots).
# Block path traversal: strip directory components, allow only
# [A-Za-z0-9_-]+.bin, then confirm the resolved path stays inside the slots
# dir (defense in depth — redundant after basename + regex, but explicit).
_SESSION_SLOTS_DIR = LLAMA_SLOTS_DIR


def _sanitize_session_filename(raw: object) -> str:
    """Return a safe basename for a session slot, or raise HTTP 400 (Phase 5: delegated)."""
    return _sessions.sanitize_session_filename(raw)


@app.post("/api/session/save")
async def save_session(request: Request, client_id: str = Depends(verify_api_key)):
    """Save the current llama-server slot state to a session file (Phase 5: delegated)."""
    return await _sessions.save_session(request, client_id)


@app.post("/api/session/load")
async def load_session(request: Request, client_id: str = Depends(verify_api_key)):
    """Restore a llama-server slot state from a session file (Phase 5: delegated)."""
    return await _sessions.load_session(request, client_id)


@app.get("/api/session/list")
async def list_sessions(client_id: str = Depends(verify_api_key)):
    """List available session files (Phase 5: delegated)."""
    return await _sessions.list_sessions(client_id)


# ── Metadata-only audit (G1-03 part 2) ────────────────────────────────
# One record per allow/deny decision on this surface; see
# docs/decisions/G1-03-admission-and-audit.md §11. Installed below the route
# definitions on purpose: the handler line numbers pinned in
# docs/G0_ENDPOINT_AUTH_MATRIX.md stay valid, and Starlette builds the
# middleware stack at startup, so registration order here is irrelevant —
# ``install`` puts it at index 0, i.e. outermost, so it also sees the 413 from
# the body bound and a 401 from the auth dependency.
from app.proxy import audit as _audit  # noqa: E402 - deliberate late import

_audit.install(app, surface="proxy")


if __name__ == "__main__":
    import asyncio
    asyncio.run(start_proxy())
