"""Model discovery endpoints — Ollama /api/tags, /v1/models, /api/show.

Extracted from ``app.proxy.server`` as part of Phase 5 (Structural Separation).
The route decorators and thin wrappers stay in server.py; the handler logic
lives here.

Since the cloud-access redesign (2026-08-21) the cloud section of
``/v1/models`` is provider-global (not per-key): every enabled + configured
provider contributes its dynamic ``CloudModelCatalog`` entries as
``{provider}/{brand}/{model}`` addresses.  A Guardian key with
``cloud_gateway_access=false`` sees no cloud entries.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import HTTPException, Request

from app.gateway import engine_routing
from app.gateway.metadata_enrichment import attach_parity_metadata
from app.local_inference.models import (
    reject_unserved_inference_model,
    strip_namespaced_local_address,
)
from app.log_safety import clean_log_value
from app.paths import local_models_file

logger = logging.getLogger("Guardian")


# ── Injected (set once at startup by init()) ─────────────────────────
_model_manager = None
_provider_registry = None
_cloud_catalog = None
_reference_catalog = None
_failover_registry = None
_get_request_auth_context = None
resolve_cloud_attempts = None
build_model_metadata_entry = None
enrich_model_context_metadata = None
resolve_context_window = None
get_model_size = None

# One background catalog self-heal at a time (see _schedule_catalog_self_heal).
_ensure_fresh_inflight = False


def _local_namespaced_addresses() -> dict[str, str]:
    """Return namespaced local addresses as ``canonical model → address``.

    The address prefix is the managed provider that owns the local registry
    document (``local_models_file()`` stem). Only registry entries with a
    valid per-model ``brand:`` field are namespaced (unified provider model,
    phase A). Empty when the managed provider cannot be determined uniquely.
    """
    if _provider_registry is None or _model_manager is None:
        return {}
    # Provider name = document basename minus the ".settings.yaml" suffix
    # (same derivation as provider_names() in app/paths.py).
    doc_name = local_models_file().name
    if doc_name.endswith(".settings.yaml"):
        doc_name = doc_name[: -len(".settings.yaml")]
    managed = [p for p in _provider_registry.get_enabled_providers() if p.managed]
    provider = next((p for p in managed if p.name == doc_name), None)
    if provider is None and len(managed) == 1:
        provider = managed[0]
    if provider is None:
        return {}
    try:
        return {c: a for a, c in _model_manager.namespaced_addresses(provider.name).items()}
    except Exception:
        return {}


def local_model_addresses() -> dict[str, str]:
    """Canonical model name -> the address ``/v1/models`` advertises for it.

    Public name for :func:`_local_namespaced_addresses`, which is the single place that
    derives the ``{provider}/{brand}/{model}`` prefix. A consumer that only ever sees the
    advertised id should not have to reconstruct it from the catalogue key.
    """
    return _local_namespaced_addresses()


def init(
    *,
    _model_manager,
    _provider_registry,
    _cloud_catalog,
    _failover_registry,
    _get_request_auth_context,
    _resolve_cloud_attempts,
    _build_model_metadata_entry,
    _enrich_model_context_metadata,
    _resolve_context_window,
    _get_model_size,
    _reference_catalog=None,
) -> None:
    """Inject all dependencies. Called once at startup."""
    globals()["_model_manager"] = _model_manager
    globals()["_provider_registry"] = _provider_registry
    globals()["_cloud_catalog"] = _cloud_catalog
    globals()["_reference_catalog"] = _reference_catalog
    globals()["_failover_registry"] = _failover_registry
    globals()["_get_request_auth_context"] = _get_request_auth_context
    globals()["resolve_cloud_attempts"] = _resolve_cloud_attempts
    globals()["build_model_metadata_entry"] = _build_model_metadata_entry
    globals()["enrich_model_context_metadata"] = _enrich_model_context_metadata
    globals()["resolve_context_window"] = _resolve_context_window
    globals()["get_model_size"] = _get_model_size


def _is_failover_address(model_name: str) -> bool:
    """Return True when *model_name* is a ``failover/{group}`` address."""
    first, sep, _ = (model_name or "").partition("/")
    return bool(sep and first == "failover")


def _key_can_access_cloud(request: Request, client_id: str) -> bool:
    """Return whether the requesting key may see / use cloud entries."""
    auth_ctx = _get_request_auth_context(request) or {}
    return bool(auth_ctx.get("cloud_gateway_access", True))


def _key_allowed_models(request: Request) -> list[str] | None:
    """Return the requesting key's model allowlist, or ``None`` when unrestricted.

    Mirrors the request-path gate in ``app.cloud_inference.routing``: an absent
    or empty ``allowed_models`` means the key keeps its full reach.
    """
    auth_ctx = _get_request_auth_context(request) or {}
    allowed = auth_ctx.get("allowed_models")
    return list(allowed) if allowed else None


def _assert_model_allowed(request: Request, model_id: str) -> None:
    """Raise 404 when a restricted key asks about a model outside its allowlist.

    404 rather than 403: a restricted key should not learn which models exist
    beyond the ones it was granted.
    """
    allowed = _key_allowed_models(request)
    if allowed is not None and model_id not in allowed:
        raise HTTPException(status_code=404, detail=f"Model '{model_id}' not found")


def _cloud_entries_for_provider(provider_name: str) -> list[str]:
    """Return the full ``{provider}/{brand}/{model}`` addresses for a provider.

    Uses the dynamic catalog when available; falls back to the configured
    ``models:`` names (with their ``{provider}`` prefix) on cold start.
    """
    catalog = _cloud_catalog.get_models_for_provider(provider_name)
    if catalog:
        return [f"{provider_name}/{normalized}" for normalized in catalog]
    provider = _provider_registry._providers.get(provider_name)
    if provider is None:
        return []
    return [f"{provider_name}/{m}" for m in provider.models]


async def _build_cloud_entry(full_id: str, provider_name: str) -> dict[str, Any]:
    """Build and context-enrich a single cloud model entry."""
    entry = _provider_registry.build_model_metadata_entry(full_id)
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
    entry = await enrich_model_context_metadata(entry)
    _attach_reasoning_metadata(entry, provider_name)
    attach_parity_metadata(
        entry,
        catalog=_cloud_catalog,
        reference_catalog=_reference_catalog,
        provider_name=provider_name,
    )
    return entry


def _attach_reasoning_metadata(model_entry: dict[str, Any], provider_name: str) -> None:
    """Attach per-model reasoning-effort metadata when the catalog has it.

    Uses the ``{brand}/{model}`` remainder of the full ``{provider}/...``
    address as the catalog key and only annotates entries whose provider
    catalog actually advertised a ``reasoning`` block (OpenRouter-style).
    Local / failover entries never carry the field.
    """
    full_id = model_entry.get("id")
    if not isinstance(full_id, str):
        return
    _prefix = f"{provider_name}/"
    normalized = full_id.removeprefix(_prefix)
    reasoning = _cloud_catalog.get_model_reasoning(provider_name, normalized)
    if reasoning:
        model_entry["reasoning"] = reasoning


async def tags_ollama() -> dict[str, Any]:
    """Build the Ollama /api/tags model list (Phase 5: delegated)."""
    import traceback
    models = []
    try:
        # Get models from our manager config
        if not hasattr(_model_manager, 'models') or _model_manager.models is None:
            logger.error("_model_manager.models is missing or None")
            return {"models": []}

        namespaced = _local_namespaced_addresses()
        for name in _model_manager.models.keys():
            # Namespaced-only advertising (operator decision 2026-10-22):
            # same contract as /v1/models — ``{provider}/{brand}/{model}``
            # when the registry entry carries a brand, bare name otherwise
            # (unbranded fallback so nothing becomes invisible). Size lookups
            # keep the canonical name.
            surface = namespaced.get(name) or name
            models.append({
                "name": surface,
                "model": surface,
                "modified_at": "2024-01-01T00:00:00.0000000+00:00",
                "size": get_model_size(name) * 1024 * 1024,
                "digest": "000000000000",
                "details": {
                    "parent_model": "",
                    "format": "gguf",
                    "family": "llama",
                    "families": ["llama"],
                    "parameter_size": "7B",
                    "quantization_level": "Q4_0"
                }
            })
    except Exception as e:
        logger.error(f"Error in proxy_tags_ollama: {e}")
        traceback.print_exc()
        # Return empty list instead of crashing
    return {"models": models}


def _schedule_catalog_self_heal() -> None:
    """Fire-and-forget the TTL-gated catalog refresh (one in flight at most).

    Wired into ``/v1/models``: discovery is the natural trigger, and
    ``CloudModelCatalog.ensure_all_fresh()`` is a no-op for every provider
    whose in-memory catalog is younger than the TTL — a healthy deployment
    costs zero network traffic while a stale catalog self-heals. Fail-open by
    construction: refresh errors are caught inside ``ensure_fresh`` and the
    persisted disk cache keeps discovery working. Before this wiring (2026-09-02)
    nothing called ``ensure_fresh`` — catalogs only refreshed on startup,
    ``POST /api/cloud/catalog/refresh``, or a cold disk cache.
    """
    global _ensure_fresh_inflight
    if _cloud_catalog is None or _ensure_fresh_inflight:
        return
    _ensure_fresh_inflight = True

    async def _run() -> None:
        global _ensure_fresh_inflight
        try:
            await _cloud_catalog.ensure_all_fresh()
        except Exception as exc:  # fail-open: never break discovery
            logger.warning("☁️  Background catalog refresh failed: %s", exc)
        finally:
            _ensure_fresh_inflight = False

    asyncio.create_task(_run())


async def list_models(request: Request, client_id: str) -> dict[str, Any]:
    """List available models from config and cloud providers (Phase 5: delegated)."""
    _schedule_catalog_self_heal()
    models_list = []
    try:
        namespaced = _local_namespaced_addresses()
        # Engine-suffix routing (additive): empty unless the local provider
        # document maps at least one engine to its own URL. Without it this
        # loop produces exactly the pre-feature list.
        engine_urls = engine_routing.configured_engine_urls()
        seen_canonical: set[str] = set()
        for public_name, canonical_name in _model_manager.get_public_model_map().items():
            # Namespaced-only advertising (operator decision 2026-10-22): the
            # listing surfaces ``{provider}/{brand}/{model}`` only. Bare names
            # remain resolvable for requests but are no longer advertised. An
            # unbranded canonical keeps its bare entry so nothing becomes
            # invisible.
            addr = namespaced.get(canonical_name)
            if addr is not None:
                if canonical_name in seen_canonical:
                    continue
                seen_canonical.add(canonical_name)
                advertised_id = addr
            else:
                advertised_id = public_name
            models_list.append(
                await build_model_metadata_entry(advertised_id, canonical_name, client_id)
            )
            # One extra entry per engine variant the caretaker declares AND the
            # provider can route: ``<advertised-id>@<engine>``. The variant id
            # is what a client sends to select that engine; the bare id keeps
            # the default route.
            for engine in engine_routing.model_engines(
                _model_manager.models, canonical_name
            ):
                if engine not in engine_urls:
                    continue
                variant = await build_model_metadata_entry(
                    f"{advertised_id}{engine_routing.SUFFIX_SEPARATOR}{engine}",
                    canonical_name,
                    client_id,
                    engine=engine,
                )
                variant["engine"] = engine
                models_list.append(variant)
    except Exception as e:
        logger.error(f"Failed to list models: {e}")

    # Append provider-global cloud models from the dynamic catalog
    # ({provider}/{brand}/{model}). Per-key gated on cloud_gateway_access.
    # Managed (local) providers are excluded: they are served by Guardian's own
    # lifecycle and must not surface as cloud entries here.
    if _key_can_access_cloud(request, client_id):
        try:
            for provider_name in [
                p.name for p in _provider_registry.get_enabled_providers()
                if p.is_configured and not p.managed
            ]:
                for full_id in _cloud_entries_for_provider(provider_name):
                    models_list.append(await _build_cloud_entry(full_id, provider_name))
        except Exception as e:
            logger.error(f"Failed to list cloud models: {e}")

    # Append failover groups as synthetic model entries (failover/{group}).
    # A failover group spans multiple providers; surface it so discovery clients
    # (Goose, Open WebUI, etc.) can offer cross-provider failover routes without
    # the caller needing to know the underlying (provider, model) candidates.
    try:
        for group_name in _failover_registry._groups.keys():
            try:
                cloud_attempts, _ = resolve_cloud_attempts(
                    f"failover/{group_name}",
                    request,
                    client_id,
                )
            except HTTPException as exc:
                if exc.status_code == 403:
                    logger.debug("Skipping unauthorized failover group '%s' from discovery", group_name)
                    continue
                raise
            entry = {
                "id": f"failover/{group_name}",
                "object": "model",
                "created": int(time.time()),
                "owned_by": "failover",
                "permission": [],
                "served_by": "failover",
                "provider": "failover",
                "failover_group": group_name,
            }
            models_list.append(
                await enrich_model_context_metadata(entry, cloud_attempts=cloud_attempts)
            )
    except Exception as e:
        logger.error(f"Failed to list failover groups: {e}")

    # Per-key model allowlist: a restricted key is advertised exactly what it may
    # call, so discovery clients cannot offer a model the request path rejects.
    allowed = _key_allowed_models(request)
    if allowed is not None:
        allowed_set = set(allowed)
        models_list = [m for m in models_list if m.get("id") in allowed_set]

    return {"object": "list", "data": models_list}


async def model_metadata(model_id: str, request: Request, client_id: str) -> dict[str, Any]:
    """Return metadata for a configured canonical model, public alias, or cloud model (Phase 5: delegated)."""
    _assert_model_allowed(request, model_id)
    # Failover groups surface as failover/{group}; resolve them here so
    # /v1/models/<id> returns a stable shape rather than 404'ing on the discovery
    # entry the list endpoint just advertised.
    if _is_failover_address(model_id):
        group_name = model_id.partition("/")[2]
        if _failover_registry.get_group(group_name) is not None:
            cloud_attempts, _ = resolve_cloud_attempts(model_id, request, client_id)
            return await enrich_model_context_metadata({
                "id": model_id,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "failover",
                "permission": [],
                "served_by": "failover",
                "provider": "failover",
                "failover_group": group_name,
            }, cloud_attempts=cloud_attempts)
        raise HTTPException(status_code=404, detail=f"Failover group '{group_name}' not found")

    # Cloud-provider models first (they may contain slashes like "openai/gpt-4o").
    _addr = _provider_registry._provider_from_address(model_id)
    if _provider_registry.is_cloud_model(model_id) or (
        _addr is not None and not _addr.managed
    ):
        entry = _provider_registry.build_model_metadata_entry(model_id)
        if entry is not None:
            cloud_attempts = None
            try:
                cloud_attempts, _ = resolve_cloud_attempts(model_id, request, client_id)
            except HTTPException:
                cloud_attempts = None
            entry = await enrich_model_context_metadata(entry, cloud_attempts=cloud_attempts)
            provider_name = entry.get("provider") or model_id.partition("/")[0]
            _attach_reasoning_metadata(entry, provider_name)
            attach_parity_metadata(
                entry,
                catalog=_cloud_catalog,
                reference_catalog=_reference_catalog,
                provider_name=provider_name,
            )
            return entry

    # Engine-suffixed local ids (``<model-id>@<engine>``): advertised by
    # list_models, so metadata must resolve them too. Cloud addresses were
    # resolved (and returned) above; an unknown tail is not a suffix at all and
    # keeps the pre-existing unknown-model path.
    engine_urls = engine_routing.configured_engine_urls()
    lookup_id, engine = engine_routing.split_engine_suffix(model_id, engine_urls)

    public_models = _model_manager.get_public_model_map()
    canonical_name = public_models.get(lookup_id)
    if canonical_name is None:
        try:
            stripped = strip_namespaced_local_address(lookup_id)
            canonical_name = _model_manager.resolve_model(
                stripped if stripped is not None else lookup_id
            )
        except ValueError as exc:
            # The resolver's message is not relayed: the 404 is the stable
            # model_not_served body shared with inference, and the cause is
            # logged with the requesting key and the requested path (#176).
            logger.warning(
                "Model metadata lookup rejected unknown model for client=%s "
                "path=/v1/models/%s: %s",
                clean_log_value(str(client_id)),
                clean_log_value(model_id),
                clean_log_value(str(exc)),
            )
            reject_unserved_inference_model(model_id)
        except Exception as exc:  # noqa: BLE001 — an internal lookup failure is still ours
            logger.exception(
                "Model metadata lookup failed for client=%s path=/v1/models/%s: %s",
                clean_log_value(str(client_id)),
                clean_log_value(model_id),
                clean_log_value(str(exc)),
            )
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "model_lookup_failed",
                    "message": "Model metadata lookup failed; see the server log for the cause",
                },
            ) from exc
    if engine is not None:
        try:
            engine_routing.served_engine_url(
                engine,
                canonical_name,
                _model_manager.models.get(canonical_name),
                engine_urls,
            )
        except engine_routing.EngineVariantNotServed:
            reject_unserved_inference_model(model_id)
    return await build_model_metadata_entry(
        model_id, canonical_name, client_id, engine=engine
    )


async def show_model(request: Request, client_id: str) -> dict[str, Any]:
    """Return Ollama-compatible metadata with an always-present context size (Phase 5: delegated)."""
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    model_name = body.get("model", body.get("name"))
    if not isinstance(model_name, str) or not model_name.strip():
        raise HTTPException(status_code=400, detail="'model' must be a non-empty string")
    model_name = model_name.strip()
    _assert_model_allowed(request, model_name)

    canonical_name: str | None = None
    cloud_attempts: list[tuple[Any, str]] | None = None
    engine: str | None = None
    if _is_failover_address(model_name):
        group_name = model_name.partition("/")[2]
        if _failover_registry.get_group(group_name) is None:
            raise HTTPException(status_code=404, detail=f"Failover group '{group_name}' not found")
        cloud_attempts, _ = resolve_cloud_attempts(model_name, request, client_id)
    elif (
        _provider_registry.is_cloud_model(model_name)
        or (
            (_addr := _provider_registry._provider_from_address(model_name)) is not None
            and not _addr.managed
        )
    ):
        cloud_attempts, _ = resolve_cloud_attempts(model_name, request, client_id)
    else:
        engine_urls = engine_routing.configured_engine_urls()
        lookup_name, engine = engine_routing.split_engine_suffix(
            model_name, engine_urls
        )
        try:
            stripped = strip_namespaced_local_address(lookup_name)
            canonical_name = _model_manager.resolve_model(
                stripped if stripped is not None else lookup_name
            )
        except ValueError as exc:
            logger.warning(
                "Show model lookup rejected unknown model for client=%s "
                "path=/api/show model=%s: %s",
                clean_log_value(str(client_id)),
                clean_log_value(model_name),
                clean_log_value(str(exc)),
            )
            reject_unserved_inference_model(model_name)
        except Exception as exc:  # noqa: BLE001 — an internal lookup failure is still ours
            logger.exception(
                "Show model lookup failed for client=%s path=/api/show model=%s: %s",
                clean_log_value(str(client_id)),
                clean_log_value(model_name),
                clean_log_value(str(exc)),
            )
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "model_lookup_failed",
                    "message": "Model metadata lookup failed; see the server log for the cause",
                },
            ) from exc
        if engine is not None:
            try:
                engine_routing.served_engine_url(
                    engine,
                    canonical_name,
                    _model_manager.models.get(canonical_name),
                    engine_urls,
                )
            except engine_routing.EngineVariantNotServed:
                reject_unserved_inference_model(model_name)

    context_window = await resolve_context_window(
        model_name,
        canonical_name,
        cloud_attempts,
        engine=engine,
    )
    return {
        "modelfile": "",
        "parameters": f"num_ctx {context_window}",
        "template": "",
        "details": {"family": "guardian"},
        "model_info": {
            "general.context_length": context_window,
            "guardian.context_length": context_window,
        },
        "model": model_name,
        "context_window": context_window,
    }
