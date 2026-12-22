"""Admin API — keys, cloud credentials, status, capture, scaler, queue.

Extracted from ``app.proxy.server`` as part of Phase 5 (Structural Separation).
The route decorators and thin wrappers stay in server.py; the handler logic
lives here.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import httpx  # noqa: F401 — kept as a monkeypatch target (tests patch <module>.httpx.AsyncClient)
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from app.capture.wal_writer import RotationStatus
from app.destination_policy import current_policy, guarded_async_client
from app.gateway import backend_death as _backend_death
from app.gateway import engine_notices as _engine_notices
from app.gateway import engine_routing as _engine_routing
from app.gateway import model_discovery as _model_discovery
from app.gateway.context_metadata import enrich_model_context_metadata
from app.gateway.metadata_enrichment import attach_parity_metadata
from app.log_safety import clean_log_value
from app.proxy import scopes as _scopes

logger = logging.getLogger("Guardian")


# ── Injected (set once at startup by init()) ─────────────────────────
_model_manager = None
_provider_registry = None
_cloud_catalog = None
_cloud_rate_limiter = None
_inference_queue = None
_state = None
_llama_server_url = None
_proxy_port = None
_PROVIDER_BASE_URLS: dict[str, str] = {}
_get_cloud_key_fingerprint = None
_get_request_auth_context = None
_get_queue_owner_id = None
_get_startup_check_status = None
_startup_state_is_in_progress = None
_get_proxy_listener_info = None
_get_pid_file_status = None
_get_capture_controller = None
_get_gpu_metrics = None
_get_model_size = None
_load_api_keys = None
_generate_api_key = None
_token_fingerprint = None
_model_switch_lock = None
_reset_startup_check_status = None
_run_guardian_operation = None
# Caretaker backend-death observer (issue #34).  Optional by design: no
# caretaker configured — or an older wiring that predates the observer — keeps
# `/api/status` byte-identical to the pre-#34 body.
_caretaker_death_observer = None

# Config-reload plumbing (injected at startup; see reload_runtime_config)
_reload_settings_config = None  # callable() -> reloaded settings dict
_failover_registry = None
_failover_health = None
# Cross-provider metadata reference catalog (OpenRouter-parity enrichment).
_reference_catalog = None


def init(
    *,
    _model_manager,
    _provider_registry,
    _cloud_catalog,
    _cloud_rate_limiter,
    _inference_queue,
    _state,
    _llama_server_url,
    _proxy_port,
    _PROVIDER_BASE_URLS,
    _get_cloud_key_fingerprint,
    _get_request_auth_context,
    _get_queue_owner_id,
    _get_startup_check_status,
    _startup_state_is_in_progress,
    _get_proxy_listener_info,
    _get_pid_file_status,
    _get_capture_controller,
    _get_gpu_metrics,
    _get_model_size,
    _load_api_keys,
    _generate_api_key,
    _token_fingerprint,
    _model_switch_lock,
    _reset_startup_check_status,
    _run_guardian_operation,
    _reload_settings_config=None,
    _failover_registry=None,
    _failover_health=None,
    _reference_catalog=None,
    _caretaker_death_observer=None,
) -> None:
    """Inject all dependencies. Called once at startup."""
    globals().update({k: v for k, v in locals().items() if k != "_init"})


def _minting_key_entry(request: Request) -> dict[str, Any] | None:
    """Return the authenticated key entry that is minting, if resolvable."""
    state = getattr(request, "state", None)
    entry = getattr(state, "user", None)
    return entry if isinstance(entry, dict) else None


def resolve_mint_grant(
    request: Request,
    metadata: Any,
    cloud_gateway_access: Any = None,
    *,
    source: str = "api",
) -> "_scopes.MintGrant":
    """Apply the B-08 minting rule and map a rejection to a typed HTTP error.

    Shared by the proxy (``:11434``) and dashboard (``:11437``) key-minting
    routes so both surfaces enforce the same envelope.
    """
    try:
        return _scopes.mint_metadata(
            _minting_key_entry(request),
            metadata,
            requested_cloud_access=cloud_gateway_access,
            source=source,
        )
    except _scopes.ScopeError as exc:
        status = 400 if exc.code == "invalid_scope" else 403
        minter = _minting_key_entry(request)
        raise HTTPException(
            status_code=status,
            detail={
                "type": exc.code,
                "message": str(exc),
                "scope": exc.scope,
                "key": clean_log_value(minter.get("name")) if minter else None,
            },
        ) from exc


async def list_api_keys(client_id: str) -> Any:
    keys = _load_api_keys()
    result = []
    for token, data in keys.items():
        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        scopes = _scopes.resolve_key_scopes(data)
        result.append({
            "key_fingerprint": _token_fingerprint(token),
            "key_prefix": token.split("_")[0] if "_" in token else "legacy",
            "name": data.get("name"),
            "created_at": data.get("created_at"),
            "cloud_gateway_access": bool(data.get("cloud_gateway_access", True)),
            "metadata": metadata,
            # Migration visibility: an absent ``scopes`` list marks a key the
            # grace window still covers; ``effective`` is what it holds now.
            "scopes": metadata.get("scopes"),
            "effective_scopes": sorted(scope.value for scope in scopes.granted),
            "scope_mode": scopes.mode,
        })
    result.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    return {"keys": result}



async def create_api_key(request: Request, client_id: str) -> Any:
    body = await request.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    prefix = body.get("prefix")
    grant = resolve_mint_grant(
        request,
        body.get("metadata"),
        body.get("cloud_gateway_access"),
        source="proxy",
    )
    try:
        api_key = _generate_api_key(
            name,
            metadata=grant.metadata,
            prefix=prefix,
            cloud_gateway_access=grant.cloud_gateway_access,
        )
    except ValueError as exc:
        # A name that cannot yield a prefix, and no explicit prefix: the caller
        # gets a 400, not the 500 an unhandled ValueError would produce
        # (guardian#231 — PR-Piet finding on the first head).
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info(
        "🔑 Admin '%s' generated new API key for '%s' (scopes=%s, cloud_gateway_access=%s)",
        clean_log_value(client_id),
        clean_log_value(name),
        clean_log_value(grant.metadata.get("scopes", "inherit/unscoped")),
        grant.cloud_gateway_access,
    )
    return {
        "api_key": api_key,
        "key_fingerprint": _token_fingerprint(api_key),
        "name": name,
        "scopes": grant.metadata.get("scopes"),
        "cloud_gateway_access": grant.cloud_gateway_access,
        "message": "Store this key securely — it will not be shown again.",
    }



async def _build_catalog_entry(full_id: str, provider_name: str) -> dict[str, Any]:
    """Build one OpenRouter-parity cloud entry for the admin/dashboard surface.

    Mirrors the enrichment ``/v1/models`` applies so the dashboard presents the
    same metadata the public discovery endpoint returns — including values
    filled in from the cross-provider reference catalog.  Fail-open: a metadata
    lookup failure still yields a renderable entry.
    """
    try:
        entry = _provider_registry.build_model_metadata_entry(full_id)
    except Exception as exc:  # fail-open: the dashboard must still render
        logger.debug(
            "Registry entry build failed for %s: %s",
            clean_log_value(full_id),
            clean_log_value(exc),
        )
        entry = None
    if entry is None:
        entry = {
            "id": full_id,
            "object": "model",
            "created": int(time.time()),
            "owned_by": provider_name,
            "permission": [],
            "served_by": "cloud",
            "provider": provider_name,
        }
    try:
        entry = await enrich_model_context_metadata(entry)
    except Exception as exc:  # fail-open: the dashboard must still render
        logger.debug(
            "Context enrichment failed for %s: %s",
            clean_log_value(full_id),
            clean_log_value(exc),
        )
    attach_parity_metadata(
        entry,
        catalog=_cloud_catalog,
        reference_catalog=_reference_catalog,
        provider_name=provider_name,
    )
    return entry


async def list_cloud_catalog(client_id: str) -> Any:
    """Return the current dynamic cloud catalog state (per provider).

    Cloud-access redesign (2026-08-21): the catalog replaces the removed
    per-key credential/link model listings. Per provider it reports the
    model count, the full ``{provider}/{brand}/{model}`` addresses, and the
    last successful fetch time (``None`` when not yet fetched).

    Since the OpenRouter-parity work each provider also carries a ``models``
    array with the fully enriched entries, so the dashboard can present
    architecture, pricing, supported parameters and provenance instead of a
    flat list of address strings.  ``addresses`` is retained unchanged for
    clients that only need the identifiers.
    """
    providers = []
    for p in _provider_registry.get_enabled_providers():
        data = _cloud_catalog._catalogs.get(p.name)
        fetched_at = None
        if isinstance(data, dict) and data.get("fetched_at"):
            fetched_at = data["fetched_at"]
        catalog = _cloud_catalog.get_models_for_provider(p.name)
        addresses = [f"{p.name}/{normalized}" for normalized in catalog]
        models = [await _build_catalog_entry(address, p.name) for address in addresses]
        providers.append({
            "name": p.name,
            "configured": p.is_configured,
            "credential_status": (
                "broken" if _cloud_catalog.is_auth_error(p.name) else
                ("ok" if p.is_configured else "unconfigured")
            ),
            "model_count": len(catalog),
            "addresses": addresses,
            "models": models,
            "last_fetch": fetched_at,
        })
    return {"catalog": providers}


async def refresh_cloud_catalog(client_id: str) -> Any:
    """Force a background-fresh fetch of every configured provider's catalog.

    Also forces the cross-provider reference catalog, so a manual refresh makes
    the metadata gap filling immediately visible instead of waiting out its own
    (longer) TTL.  Reference refresh failures are swallowed — reference data is
    optional and must never fail the provider catalog refresh.
    """
    await _cloud_catalog.refresh_all()
    if _reference_catalog is not None:
        try:
            await _reference_catalog.refresh_all()
        except Exception as exc:  # fail-open
            logger.warning("📚 Reference catalog refresh failed: %s", exc)
    providers = []
    for p in _provider_registry.get_enabled_providers():
        data = _cloud_catalog._catalogs.get(p.name)
        fetched_at = None
        if isinstance(data, dict) and data.get("fetched_at"):
            fetched_at = data["fetched_at"]
        catalog = _cloud_catalog.get_models_for_provider(p.name)
        providers.append({
            "name": p.name,
            "configured": p.is_configured,
            "credential_status": (
                "broken" if _cloud_catalog.is_auth_error(p.name) else
                ("ok" if p.is_configured else "unconfigured")
            ),
            "model_count": len(catalog),
            "last_fetch": fetched_at,
        })
    return {"status": "refreshed", "catalog": providers}


async def get_cloud_ratelimit_stats(request: Request, client_id: str) -> Any:
    key_fingerprint = _get_cloud_key_fingerprint(request, client_id)
    return _cloud_rate_limiter.get_stats(key_fingerprint)


async def list_cloud_providers(client_id: str) -> Any:
    providers = []
    for p in _provider_registry.get_enabled_providers():
        denied = getattr(p, "destination_error", None)
        providers.append({
            "name": p.name,
            "base_url": p.base_url,
            "configured": p.is_configured,
            # G1-02: an unapproved provider URL is refused at configuration
            # load and on every request; surface it here instead of hiding it.
            "destination_status": (
                "approved"
                if not denied
                else {
                    "denied": denied,
                    "field": getattr(p, "destination_error_field", None),
                }
            ),
            "credential_status": (
                "broken" if _cloud_catalog.is_auth_error(p.name) else
                ("ok" if p.is_configured else "unconfigured")
            ),
            "model_count": len(p.models),
            "models": p.models,
        })
    # Include known providers even if not in settings.yaml
    known = set(_PROVIDER_BASE_URLS.keys())
    configured = {p["name"] for p in providers}
    for name in known - configured:
        providers.append({"name": name, "base_url": _PROVIDER_BASE_URLS[name], "configured": False, "credential_status": "unconfigured", "model_count": 0, "models": []})
    return {"providers": providers}



async def list_cloud_models(request: Request, client_id: str) -> Any:
    """List provider-global cloud models from the dynamic catalog.

    Cloud-access redesign (2026-08-21): the per-key linked-route listing is
    gone; every enabled + configured provider's catalog is listed.
    """
    models = []
    for p in _provider_registry.get_enabled_providers():
        if not p.is_configured:
            continue
        catalog = _cloud_catalog.get_models_for_provider(p.name)
        if not catalog:
            catalog = {m: m for m in p.models}
        for normalized in catalog:
            models.append(await _build_catalog_entry(f"{p.name}/{normalized}", p.name))
    return {"models": models}



async def get_crash_history(client_id: str) -> Any:
    return {
        "total_crashes": len(_model_manager.crash_history),
        "last_crash": _model_manager.last_crash.to_dict() if _model_manager.last_crash else None,
        # Issue #34: the newest death the caretaker reported outside /ensure.
        # Null when every record came from a load failure, so the field is
        # additive for clients that only ever saw load-failure crashes.
        "last_reported_death": (
            _model_manager.last_reported_death.to_dict()
            if _model_manager.last_reported_death
            else None
        ),
        "history": _model_manager.get_crash_history(),
    }


async def _probe_backend_health() -> bool:
    """Direct ``/health`` probe of the managed backend (pre-#34 behaviour)."""
    try:
        async with guarded_async_client(timeout=5.0, purpose="backend-health") as client:
            resp = await client.get(f"{_llama_server_url}/health")
            return resp.status_code == 200
    except Exception:
        return False


async def _observe_caretaker_death() -> _backend_death.CaretakerObservation:
    """Read the caretaker's backend-death signal (issue #34).

    Fail-open by construction: no observer (no caretaker configured, or older
    wiring) yields the ``not_configured`` observation and the observer itself
    turns every read failure into ``unavailable`` — neither can claim the
    backend is alive.
    """
    observer = _caretaker_death_observer
    if observer is None:
        return _backend_death.CaretakerObservation()
    try:
        return await observer.observe()
    except Exception as exc:  # noqa: BLE001 — /api/status must always answer
        logger.error(
            "Caretaker death observation failed (%s); reporting the backend "
            "state as unknown rather than alive",
            clean_log_value(exc),
        )
        return _backend_death.CaretakerObservation(
            configured=True,
            reachable=False,
            death_signal=_backend_death.DEATH_SIGNAL_UNAVAILABLE,
        )


def _destination_policy_report() -> dict[str, Any]:
    """Provenance of the **live** destination policy (issue #84).

    ``/api/status`` is where the post-restart verifier reads it: the check must
    judge the policy the running process holds — ``config`` versus the shipped
    fallback — instead of re-parsing a YAML file next to the script.  A broken
    policy document must never break the endpoint, so failures are reported as
    ``source: "unavailable"`` and never as a pass.
    """
    try:
        return current_policy().report()
    except Exception as exc:  # noqa: BLE001 — /api/status must always answer
        logger.error(
            "Destination policy report failed (%s); reporting it as unavailable",
            clean_log_value(exc),
        )
        return {"source": "unavailable", "detail": clean_log_value(exc)}


async def get_server_status(client_id: str) -> Any:
    current_model = await _model_manager.get_current_model()
    startup_status = _get_startup_check_status()
    queue_status = _inference_queue.get_status()
    switch_in_progress = _startup_state_is_in_progress(startup_status.get("_state")) and startup_status.get("phase") != "idle"
    current_requested_target = startup_status.get("target_model") if switch_in_progress else None
    active_switch_owner = startup_status.get("owner") if switch_in_progress else None
    # The probe and the death-signal read are independent, so run them
    # together: the observation's own short timeout must not add to the probe's.
    healthy, observation = await asyncio.gather(
        _probe_backend_health(),
        _observe_caretaker_death(),
    )
    observer = _caretaker_death_observer
    death_fields = _backend_death.status_fields(
        observation,
        probe_healthy=healthy,
        gateway_unloaded=_model_manager.is_unloaded,
        last_report=observer.last_report if observer is not None else None,
    )

    preferred_tool_model = _model_manager.get_preferred_tool_model(current_model)
    preferred_reasoning_model = _model_manager.get_preferred_reasoning_model(current_model)
    # Structural rule: pgrep never runs on the event loop — offload.
    backend_model_path = await asyncio.to_thread(_model_manager._get_backend_model_path)
    backend_model_name = _model_manager._last_backend_model
    if backend_model_name is None and backend_model_path:
        backend_model_name = _model_manager._identify_model_by_path(backend_model_path)
    vram = await asyncio.to_thread(_get_gpu_metrics)
    idle_minutes = _model_manager.idle_unload_minutes
    idle_secs = time.time() - _model_manager.last_request_time
    return {
        "current_model": current_model,
        "backend_healthy": healthy,
        # Issue #34 (additive): the combined backend judgement, the last
        # backend death Guardian has observed (null when none) and how the
        # caretaker answered this read.  `backend_healthy` keeps its pre-#34
        # meaning (the direct probe); `backend_state` never reports "alive"
        # from an unreachable daemon's silence.
        "backend_state": death_fields["backend_state"],
        "backend_death": death_fields["backend_death"],
        "caretaker": death_fields["caretaker"],
        "is_unloaded": _model_manager.is_unloaded,
        "idle_seconds": round(idle_secs),
        "idle_unload_minutes": idle_minutes,
        "backend_url": _llama_server_url,
        # Engine-suffix routing (additive): the configured engine→API-base map
        # and the engines the caretaker catalogue declares for the ACTIVE
        # model, so a `<model>@<engine>` measurement is traceable from this
        # body. Both are empty when `engine_urls` is not configured.
        "engine_routing": {
            "configured": _engine_routing.configured_engine_urls(),
            "current_model_engines": list(
                _engine_routing.model_engines(
                    getattr(_model_manager, "models", None), current_model
                )
            ),
        },
        "total_crashes": len(_model_manager.crash_history),
        "last_crash": _model_manager.last_crash.to_dict() if _model_manager.last_crash else None,
        "vram": vram,
        "vram_model_mb": _get_model_size(current_model),
        # Issue #84: the provenance of the LIVE outbound policy.  The
        # post-restart verifier must read this instead of a YAML file next to
        # itself; `source == "shipped-default"` is the condition it exists to
        # catch.  Additive: older readers ignore the key.
        "policy": _destination_policy_report(),
        "security": {
            "pinned_model": _model_manager.pinned_model,
            "switch_allowlist": list(_model_manager._switch_allowlist) if _model_manager._switch_allowlist else None,
            "backend_verified": _model_manager._model_verified,
            "last_backend_verification_at": _model_manager._last_verification_at,
            "last_successful_backend_verification_at": _model_manager._last_successful_verification_at,
            "last_verified_model": _model_manager._last_verified_model,
            "backend_model": backend_model_name,
            "backend_model_path": backend_model_path,
        },
        "startup": startup_status,
        "current_requested_target": current_requested_target,
        "switch": {
            "active": switch_in_progress,
            "_state": startup_status.get("_state"),
            "phase": startup_status.get("phase"),
            "owner": active_switch_owner,
            "requested_target": current_requested_target,
            "requested_model": startup_status.get("requested_model"),
            "lock_held": _model_switch_lock.locked(),
        },
        "queue": queue_status,
        "routing": {
            "tool_model": preferred_tool_model,
            "reasoning_model": preferred_reasoning_model,
            "auto_behavior": "tool_friendly_same_weights_if_available",
        },
        "proxy": {
            "pid": os.getpid(),
            "port": _proxy_port,
            # Structural rule: ss + ps subprocesses never on the loop.
            "listener": await asyncio.to_thread(_get_proxy_listener_info),
            "pid_file": _get_pid_file_status(),
        },
        "scaler": {
            "enabled": _state.scaler.config.get("enabled", False),
            "profiles": list(_state.scaler.config.get("profiles", {}).keys()),
        },
    }


async def engine_notices(client_id: str, *, limit: int = 50) -> Any:
    """The recent engine-routing notices, newest last.

    The file is an implementation detail of this deployment; a consumer on another host
    should read this route instead of assuming ``data/engine-notices.jsonl`` exists at a
    path it can see. Admin-authenticated like the reload that writes them: they name the
    admin label and the models, which is operational detail, not public status.
    """
    records = _engine_notices.read_notices(limit=limit)
    return {"count": len(records), "notices": records}


async def reload_config(client_id: str, *, hold_until: str | None = None) -> Any:
    """Re-read settings.yaml live WITHOUT restarting.

    Reloads every subsystem that can safely swap config at runtime, in
    dependency order:

    1. settings.yaml: re-parsed into the shared ``CONFIG`` dict (config_loader
       keeps the same dict object, so all existing accessors see the update).
    2. ``ProviderRegistry.reload()`` — provider lists / prefixes / models.
    3. ``FailoverRegistry.reload()`` — ``failover_groups`` (settings.yaml).
    4. ``CloudModelCatalog.reload()`` — re-reads cloud_models.yaml overrides.
    5. ``CaptureController.reload_config()`` — capture config, incl.
       cloud_capture / cloud_model_prefixes; WAL writer re-initialised when
       capture becomes active or sink bounds change.
    6. Failover health thresholds + cloud_retry limits — retuned in place.

    Anything that cannot change at runtime (listen port, pid file, TLS, ...
    stays as-is and is reported in the ``not_reloaded`` list.  Fail-safe:
    a YAML/JSON parse error anywhere leaves the previous state intact.
    """
    from app.proxy.ratelimit import RateLimitConfig

    reloaded: list[str] = []
    not_reloaded: list[str] = []
    errors: list[str] = []

    # Engine routing baseline, read BEFORE the reload: this reload is the component that
    # can move a bare model id to another engine, so it is also the one that has to leave
    # a record (app/gateway/engine_notices.py). Read first — afterwards there is nothing
    # left to compare against.
    try:
        hold_until = _engine_notices.normalize_hold_until(hold_until)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    engines_before = _engine_notices.snapshot_default_engines(
        getattr(_model_manager, "models", None)
    )

    # 1. config files (global.settings.yaml + providers.*) → shared CONFIG
    #    (atomic in-place swap).  The telemetry label keeps the legacy name so
    #    dashboards/scripts that grep for it keep working.
    try:
        new_config = _reload_settings_config() if _reload_settings_config else None
        reloaded.append("settings.yaml (CONFIG)")
    except Exception as exc:  # pragma: no cover - defensive
        errors.append(f"settings.yaml: {exc}")
        not_reloaded.append("settings.yaml")

    # 2. Provider registry (re-reads the config/providers/ directory itself)
    try:
        _provider_registry.reload()
        reloaded.append("providers")
        # G1-02: the destination policy is re-read per request, so a changed
        # allowlist is live after this reload; log the effective policy and any
        # still-unmigrated cleartext credential hop.
        from app.destination_policy import log_startup_summary

        log_startup_summary()
        reloaded.append("destination_policy")
    except Exception as exc:  # pragma: no cover - defensive
        errors.append(f"providers: {exc}")
        not_reloaded.append("providers")

    # 3. Failover groups (settings.yaml)
    try:
        _failover_registry.reload()
        reloaded.append("failover_groups")
    except Exception as exc:  # pragma: no cover - defensive
        errors.append(f"failover_groups: {exc}")
        not_reloaded.append("failover_groups")

    # 4. Cloud model catalog (re-reads cloud_models.yaml overrides; keeps
    #    fetched per-provider lists, dropping providers no longer configured).
    try:
        _cloud_catalog.reload()
        reloaded.append("cloud_catalog")
    except Exception as exc:  # pragma: no cover - defensive
        errors.append(f"cloud_catalog: {exc}")
        not_reloaded.append("cloud_catalog")

    # 4b. Cross-provider reference catalog: re-reads the `reference_catalog`
    #     sources from provider settings and re-checks its disk cache, so a
    #     hot config reload picks up an added/changed/removed reference source
    #     without a restart (fail-open — reference data is optional).
    if _reference_catalog is not None:
        try:
            _reference_catalog.reload()
            reloaded.append("reference_catalog")
        except Exception as exc:  # pragma: no cover - defensive
            errors.append(f"reference_catalog: {exc}")
            not_reloaded.append("reference_catalog")

    # 5. Capture controller + WAL writer (settings.yaml capture block)
    try:
        controller = _get_capture_controller()
        await controller.reload_config()
        reloaded.append("capture (cloud_capture, prefixes, policies)")
    except Exception as exc:  # pragma: no cover - defensive
        errors.append(f"capture: {exc}")
        not_reloaded.append("capture")

    # 6a/6b: failover health + cloud_retry apply only when settings.yaml
    # actually reloaded — otherwise their previous values stay untouched
    # (avoids defaulting cloud_retry.enabled back to true on a failed parse).
    if new_config is None:
        not_reloaded.append("failover_health")
        not_reloaded.append("cloud_retry")
    else:
        try:
            fh_cfg = new_config.get("failover_health", {}) or {}
            _failover_health.reconfigure(
                failure_threshold=fh_cfg.get("failure_threshold"),
                cooldown_seconds=fh_cfg.get("cooldown_seconds"),
                rate_limit_cooldown_seconds=fh_cfg.get("rate_limit_cooldown_seconds"),
            )
            reloaded.append("failover_health")
        except Exception as exc:  # pragma: no cover - defensive
            errors.append(f"failover_health: {exc}")
            not_reloaded.append("failover_health")

        try:
            _cloud_rate_limiter.config = RateLimitConfig.from_mapping(
                new_config.get("cloud_retry", {})
            )
            reloaded.append("cloud_retry")
        except Exception as exc:  # pragma: no cover - defensive
            errors.append(f"cloud_retry: {exc}")
            not_reloaded.append("cloud_retry")

    # The catalogue file has ALREADY changed when a reload is requested, so `models` before
    # this refresh is the state that was in effect until now — the correct "from" side. The
    # "after" side must be read through a refresh, or it is the same stale dict and no
    # change is ever visible (production, 2026-12-10 18:02Z).
    engine_notices_available = True
    refresh_catalogue = getattr(_model_manager, "refresh_models", None)
    if callable(refresh_catalogue):
        try:
            refresh_catalogue()
            reloaded.append("model_catalogue")
        except Exception as exc:  # pragma: no cover - defensive
            errors.append(f"model_catalogue: {exc}")
            not_reloaded.append("model_catalogue")
            # A refresh that RAISED leaves the same stale dict a missing hook would: the
            # comparison below would report zero while claiming it could observe.
            engine_notices_available = False
    else:
        # A manager without the refresh hook cannot report a routing change: the two
        # snapshots below would be the same stale dict and the answer would be a confident
        # zero. `engine_notices: 0` must mean "nothing moved", never "I could not tell", so
        # the absence is named in `not_reloaded` where a caller can see it.
        logger.warning(
            "ENGINE_NOTICES_UNAVAILABLE model manager offers no refresh_models(); "
            "this reload cannot report routing changes"
        )
        # Its own field rather than `not_reloaded`: the catalogue WAS reloaded (the
        # accessors do it lazily); what is missing is the ability to observe the change.
        # Claiming "not reloaded" would be a different, false statement.
        engine_notices_available = False

    engines_after = _engine_notices.snapshot_default_engines(
        getattr(_model_manager, "models", None)
    )
    engine_changes = _engine_notices.default_engine_changes(engines_before, engines_after)
    if engine_changes:
        # Name the model the way the CLIENT names it: the advertised id is what a consumer
        # matches on, and deriving that from the catalogue key is our job, not theirs.
        # Falls back to the catalogue key, which IS the advertised id for unbranded models.
        addresses = _model_discovery.local_model_addresses()
        for change in engine_changes:
            change["address"] = addresses.get(change["model"], change["model"])
    notices_written = _engine_notices.record_changes(
        engine_changes, by=client_id, hold_until=hold_until
    )

    logger.info(
        "🔄 Config reload by admin '%s': reloaded=%s errors=%s engine_notices=%d",
        clean_log_value(client_id), reloaded, errors or "none", notices_written,
    )
    finalized_not_reloaded = sorted(set(not_reloaded))
    return {
        "status": "ok" if not errors and not finalized_not_reloaded else "partial",
        "engine_notices": notices_written,
        "engine_notices_available": engine_notices_available,
        "reloaded": reloaded,
        "not_reloaded": finalized_not_reloaded,
        "errors": errors,
        "note": (
            "Runtime-only value (port/pid/TLS) can NOT be reloaded — "
            "change those in settings.yaml and restart."
        ),
    }


# --- Capture status endpoint (admin) ---


async def get_capture_status(client_id: str) -> Any:
    controller = _get_capture_controller()
    cfg = controller.config

    # Build config summary (without secrets)
    config_summary = {
        "enabled": cfg.enabled,
        "active": cfg.is_active,
        "local_capture": cfg.local_capture,
        "cloud_capture": cfg.cloud_capture,
        "per_client_opt_in": cfg.per_client_opt_in,
        "allowed_client_refs_count": len(cfg.allowed_client_refs),
        "policy_version": cfg.policy_version,
        "instance_id": cfg.instance_id,
        "capture_root": cfg.capture_root,
        "retention_days": cfg.retention_days,
        "max_capture_bytes": cfg.max_capture_bytes,
        "max_pending_events": cfg.max_pending_events,
        "max_file_bytes": cfg.max_file_bytes,
        "max_file_age_seconds": cfg.max_file_age_seconds,
        "file_mode": oct(cfg.file_mode),
        "directory_mode": oct(cfg.directory_mode),
        "field_policies": {
            "system_prompts": cfg.system_prompts,
            "reasoning": cfg.reasoning,
            "tool_definitions": cfg.tool_definitions,
            "tool_calls": cfg.tool_calls,
            "tool_results": cfg.tool_results,
            "images": cfg.images,
            "unknown_content_blocks": cfg.unknown_content_blocks,
        },
    }

    # Sink snapshot (queue depth, dropped events, etc.)
    # Structural rule: disk I/O (stat) off the event loop.
    sink_snap = await asyncio.to_thread(controller.sink.snapshot)

    # Writer snapshot (if writer exists)
    writer_snap = {}
    if controller.writer is not None:
        writer_snap = await asyncio.to_thread(controller.writer.snapshot)
        writer_snap["running"] = controller._writer_started
    else:
        writer_snap = {"running": False, "reason": "writer_not_initialized"}

    # Disk usage
    disk_bytes = 0
    capture_root_path = None
    if controller.writer is not None:
        disk_bytes = writer_snap.get("capture_disk_bytes", 0) or 0
        capture_root_path = str(controller.writer.get_write_path())
    else:
        try:
            root = __import__("pathlib").Path(cfg.capture_root).resolve()
            if root.exists():
                capture_root_path = str(root)
                disk_bytes = sum(
                    f.stat().st_size for f in root.rglob("*") if f.is_file()
                )
        except OSError:
            pass

    return {
        "config": config_summary,
        "sink": sink_snap,
        "writer": writer_snap,
        "disk": {
            "bytes_used": disk_bytes,
            "bytes_budget": cfg.max_capture_bytes,
            "root": capture_root_path,
            "retention_days": cfg.retention_days,
        },
    }



async def rotate_capture_file(client_id: str) -> Any:
    """Force a rotation of the active capture file (issue #168).

    The body distinguishes the outcomes instead of claiming success for all of
    them:

    - ``rotated: true`` — a completed segment exists and ``rotated_file`` is
      its path (the only way ``rotated`` is true);
    - ``rotated: false`` + ``reason`` — nothing was rotated, with
      ``reason: "nothing_to_rotate"`` (empty active file), ``reason:
      "writer_not_open"`` (no active file), ``reason: "capture_inactive"`` or
      ``reason: "writer_not_initialized"``;
    - ``rotated: false`` + ``reason: "rotation_failed"`` with **HTTP 500** —
      the rotation was attempted and failed.

    The failure is the one response that is not 2xx: a rotation an operator
    asked for did not happen, and ``scripts/guardianctl.py rotate`` maps any
    non-2xx to a non-zero exit.  The body keeps the same flat shape there, so
    a consumer that reads it still gets ``rotated``/``reason`` instead of an
    opaque ``detail``.

    The failure body deliberately carries **no exception text**: an
    ``OSError`` message names filesystem paths and internal detail, and it
    reaches an authenticated client (CodeQL ``py/stack-trace-exposure``,
    alerts #191/#192).  ``reason: "rotation_failed"`` is the machine-readable
    signal; the cause is logged server-side here and by the writer itself, so
    debugging does not get worse (issue #168, review round 3).
    """
    controller = _get_capture_controller()
    if not controller.config.is_active:
        return {
            "message": "Capture is not active",
            "rotated": False,
            "reason": "capture_inactive",
            "rotated_file": None,
        }

    writer = controller.writer
    if writer is None:
        return {
            "message": "Capture writer is not initialized",
            "rotated": False,
            "reason": "writer_not_initialized",
            "rotated_file": None,
        }

    try:
        result = await asyncio.to_thread(writer.rotate)
    except Exception:  # noqa: BLE001 — a rotation bug must not 500 opaquely
        # Defensive only: with RotationResult a rotation failure arrives as
        # FAILED below.  A bug still gets the contract answer, and the full
        # traceback goes to the log instead of the response (issue #168 r3).
        logger.exception(
            "Capture rotation raised for client=%s", clean_log_value(str(client_id))
        )
        return _rotation_failed_response()

    active_path = _capture_root_safely(writer)

    if result.status is RotationStatus.ROTATED:
        return {
            "message": "Rotation complete",
            "rotated": True,
            "rotated_file": result.path,
            "active_file": active_path,
        }

    if result.status is RotationStatus.FAILED:
        # The writer logged the OSError already; record who asked for it, with
        # the capture root, so an operator can find both halves of the story.
        logger.error(
            "Capture rotation failed for client=%s (root %s): %s",
            clean_log_value(str(client_id)),
            clean_log_value(active_path),
            clean_log_value(result.error or "unknown error"),
        )
        return _rotation_failed_response()

    # EMPTY / NOT_OPEN: nothing was rotated, and nothing went wrong.
    empty = result.status is RotationStatus.EMPTY
    return {
        "message": (
            "Nothing to rotate: the active capture file is empty"
            if empty
            else "Nothing to rotate: no active capture file is open"
        ),
        "rotated": False,
        "reason": "nothing_to_rotate" if empty else "writer_not_open",
        "rotated_file": None,
        "active_file": active_path,
    }


#: The fixed text of the one failure answer.  Deliberately non-informative:
#: the cause carries paths and internal detail, and it is a client that asked
#: for the rotation (issue #168, review round 3 / CodeQL alerts #191, #192).
_ROTATION_FAILED_MESSAGE = "Rotation failed; see the server log for the cause"


def _rotation_failed_response() -> JSONResponse:
    """The one non-2xx rotation answer: the attempt ran and failed (#168).

    Carries no exception text at all — not a scrubbed or truncated version of
    it, none.  ``reason: "rotation_failed"`` is the stable signal a client
    branches on; the cause is in the server log, written by the caller here and
    by :meth:`CaptureWALWriter._rotate_file_sync` before it returns ``FAILED``.
    """
    return JSONResponse(
        status_code=500,
        content={
            "message": _ROTATION_FAILED_MESSAGE,
            "rotated": False,
            "reason": "rotation_failed",
            "rotated_file": None,
        },
    )


def _capture_root_safely(writer: Any) -> str:
    """The capture root as text, or ``""`` when it cannot be resolved.

    ``get_write_path()`` resolves a path and can raise ``OSError`` on a broken
    mount.  Losing the rotation answer over a diagnostic field would break the
    contract this handler exists to keep, so the root is best-effort.
    """
    try:
        return str(writer.get_write_path())
    except OSError:
        return ""



async def get_scaler_config(client_id: str) -> Any:
    return _state.scaler.get_config()



async def update_scaler_config(request: Request, client_id: str) -> Any:
    patch = await request.json()
    persist = patch.pop("_persist", True)
    updated = _state.scaler.update_config(patch, persist=persist)
    return {"status": "updated", "config": updated}



async def reset_scaler_config(client_id: str) -> Any:
    config = _state.scaler.reset_config()
    return {"status": "reset", "config": config}



async def scaler_recommend(request: Request, client_id: str) -> Any:
    body = await request.json()
    messages = body.get("messages", [])

    # Classify complexity
    profile_name, complexity = _state.scaler._classify_complexity(messages)
    profile = _state.scaler.config["profiles"].get(profile_name, {})

    base_thinking = profile.get("thinking_budget", -1)
    base_max_tokens = profile.get("max_tokens", 8192)

    # Apply queue pressure
    thinking_budget, max_tokens = _state.scaler._apply_queue_pressure(
        base_thinking, base_max_tokens, _inference_queue.waiting_count
    )
    pressure = _state.scaler._pressure_label(_inference_queue.waiting_count)

    if _state.scaler.config.get("log_decisions"):
        logger.info(
            "📋 [%s] Scaler recommend: profile=%s pressure=%s → thinking_budget=%s, max_tokens=%s",
            clean_log_value(client_id),
            profile_name,
            pressure,
            thinking_budget,
            max_tokens,
        )

    return {
        "profile": profile_name,
        "complexity": complexity,
        "pressure": pressure,
        "recommended": {
            "thinking_budget_tokens": thinking_budget,
            "max_tokens": max_tokens,
        },
    }



async def queue_status(request: Request, client_id: str) -> Any:
    return _inference_queue.get_status(
        client_id=client_id,
        owner_id=_get_queue_owner_id(request, client_id),
    )



async def queue_request_status(request_id: str, request: Request, client_id: str) -> Any:
    snapshot = _inference_queue.get_request_status(
        request_id,
        client_id=client_id,
        owner_id=_get_queue_owner_id(request, client_id),
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Queue request not found")
    return snapshot



async def cancel_queue_request(request_id: str, request: Request, client_id: str) -> Any:
    snapshot = _inference_queue.cancel(
        request_id,
        client_id=client_id,
        owner_id=_get_queue_owner_id(request, client_id),
        reason="client_requested_cancel",
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Queue request not found")
    return snapshot

async def admin_load(request: Request, client_id: str) -> Any:
    """Reload llama-server. Optionally pass {"model": "name"} to load a specific model."""
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    target = body.get("model", None)
    if target:
        try:
            target = _model_manager.resolve_model(target)
        except ValueError:
            pass
    enable_vision = body.get("enable_vision")
    runtime_overrides = body.get("runtime_overrides")
    if runtime_overrides is not None and not isinstance(runtime_overrides, dict):
        raise HTTPException(status_code=400, detail="runtime_overrides must be an object")
    generation = _reset_startup_check_status(
        source="admin",
        phase="manual_load",
        target_model=target or _model_manager.current_model,
        requested_model=body.get("model"),
        owner=client_id,
    )
    _model_manager.last_request_time = time.time()
    _model_manager.active_requests += 1
    try:
        async with _model_switch_lock:
            await _run_guardian_operation(
                source="admin",
                phase="manual_load",
                target_model=target or _model_manager.current_model,
                requested_model=body.get("model"),
                owner=client_id,
                operation=lambda: _model_manager.load(
                    target,
                    enable_vision=enable_vision,
                    runtime_overrides=runtime_overrides,
                ),
                generation=generation,
            )
    except ValueError as e:
        # Client-input validation (model name, runtime_overrides contract):
        # echoing it back is the documented 400 behaviour (API_REFERENCE.md).
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        # The exception text can name internal paths/backends (issue #176):
        # log it with the requesting key and the route, and return a fixed,
        # non-informative message plus a stable error code.
        logger.exception(
            "Admin model load failed for client=%s path=/admin/load model=%s: %s",
            clean_log_value(str(client_id)),
            clean_log_value(str(target or _model_manager.current_model)),
            clean_log_value(str(e)),
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "model_load_failed",
                "reason": "load_error",
                "message": "Model load failed; see the server log for the cause",
            },
        ) from e
    finally:
        _model_manager.active_requests = max(0, _model_manager.active_requests - 1)
        _model_manager.last_request_time = time.time()
    return {"status": "loaded", "model": _model_manager.current_model}
