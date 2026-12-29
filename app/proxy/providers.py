"""Cloud LLM provider registry for Guardian's multi-backend router.

Guardian traditionally proxies every inference request to a single local
``llama-server`` backend.  This module adds support for *cloud* providers —
currently OpenRouter, NVIDIA, Poolside, Google, OpenAI and Groq — so Guardian
can act as a unified LLM router.

Since F2 (docs/CONFIG_PROVIDER_FILES.md) each provider has one config file
``config/providers/<name>.settings.yaml``::

    # config/providers/openrouter.settings.yaml
    enabled: true
    base_url: https://openrouter.ai/api/v1
    api_key: ${OPENROUTER_API_KEY}
    timeout_seconds: 600
    model_prefixes: [anthropic/, openai/, ...]
    models:                      # per-model overrides (context_window, defaults)
      gpt-4o:
        max_tokens: 4096
        temperature: 0.7

When a requested model matches a cloud provider entry, Guardian forwards the
request directly to that provider instead of routing through the local
GPU-backed ``llama-server``.  Cloud models bypass the VRAM scheduler, model
switch logic, and inference queue entirely — the cloud API handles its own
rate limiting and concurrency.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from app.config_loader import provider_settings_documents
from app.destination_policy import current_policy, provider_destination_errors
from app.paths import (
    PROVIDERS_SETTINGS_FILE,
    is_local_provider_name,
)

logger = logging.getLogger("Guardian.Providers")

# Matches ``${ENV_VAR}`` or ``$ENV_VAR`` in config strings.
_ENV_VAR_PATTERN = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}")

def _expand_env(value: str) -> str:
    """Expand ``${VAR}`` references in a string using process environment.

    Unknown variables are replaced with an empty string so misconfiguration
    fails loudly at request time rather than leaking the literal placeholder.
    """
    def _replace(match: re.Match) -> str:
        return os.environ.get(match.group("name"), "")

    return _ENV_VAR_PATTERN.sub(_replace, value)


def _normalize_bool_marker(value):
    """Normalize a YAML boolean marker (``local`` / ``managed``).

    Quoted booleans (``"false"``/``"true"``, as editors/templates emit) are
    truthy strings in Python — without normalization a quoted ``managed:
    "false"`` would silently defeat the F6 ``local: false`` override.
    Recognized tokens map to True/False; unknown/empty strings and None mean
    "no marker" (the name-suffix fallback keeps deciding).
    """
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off"):
            return False
        return None
    return bool(value)


#: OpenRouter-style service tiers accepted for the provider-level default
#: (``CloudProvider.service_tier``). ``fast`` is OpenAI's alias for
#: ``priority``; OpenRouter accepts both spellings.
VALID_SERVICE_TIERS: frozenset[str] = frozenset(
    {"default", "flex", "priority", "fast", "ultrafast"}
)


@dataclass
class CloudProvider:
    """A single upstream cloud LLM provider."""

    name: str
    base_url: str
    api_key: str
    models: list[str] = field(default_factory=list)
    enabled: bool = True
    timeout_seconds: float = 600.0
    # Provider-specific extra headers (e.g. OpenRouter ranking headers).
    extra_headers: dict[str, str] = field(default_factory=dict)
    # Catalog path override (default "/models"). Lets a provider advertise the
    # models actually reachable through its guardrails/privacy filters, e.g.
    # openrouter -> "/models/user". Empty/None -> "/models".
    catalog_url: str | None = None
    # Realtime WebSocket upstream (e.g. OpenRouter's /api/alpha/realtime). Only
    # providers that declare one can serve WEBSOCKET /v1/realtime.
    realtime_url: str | None = None
    # Catalog discovery opt-out (default on). When False the catalog refresh
    # performs NO HTTP request for this provider and its catalogue stays empty
    # (no repeating fetch-failure warning). Explicit opt-out beats inferring
    # from ``speech_adapter``: a provider that cannot enumerate models is
    # indistinguishable from a misconfigured one otherwise. See issue #202.
    catalog_discovery: bool = True
    # Optional allowlist of normalized {brand}/{model} ids to advertise from the
    # dynamic catalog. Used e.g. for NVIDIA's free tier, whose /v1/models lists
    # every model regardless of what the free token can actually reach. When
    # non-empty, only these ids are surfaced in discovery and routed.
    catalog_allowlist: list[str] | None = None
    # Namespace brand for bare upstream model ids: the ``{brand}`` segment of
    # the ``{provider}/{brand}/{model}`` address. Set it when the upstream
    # advertises bare ids and the model maker differs from the provider name
    # (e.g. the F6 LAN llama-server hosts, whose ``qwen3.5-9b`` must surface
    # as ``{provider}/qwen/qwen3.5-9b``, not ``{provider}/{provider}/...``).
    # None falls back to the catalog's DEFAULT_BRAND_BY_PROVIDER map, then to
    # the provider name.
    brand: str | None = None
    # Managed providers are served by Guardian's own lifecycle (engine/manager):
    # the local llama-server is the only ``managed: true`` entry (F3, docs/
    # LAN_GPU_BACKENDS.md §Unificatie). Everything else (Windows, cloud) is a
    # passive endpoint Guardian only sends traffic to. A managed provider is
    # recognised as *local*, never cloud-routed, and is keyless (no upstream
    # api_key; its catalog comes from llama-server /v1/models).
    managed: bool = False
    # Default OpenRouter-style service tier (``default``/``flex``/``priority``/
    # ``fast``/``ultrafast``) injected into cloud requests when the client did
    # not send one. Precedence: client value > model-default > this. None =
    # no default (requests without a tier use the provider's standard tier).
    service_tier: str | None = None
    # Opt-in routing policy, not a request parameter or a model override.
    service_tier_policy: str = "disabled"
    # G1-02: set when one of this provider's configured URLs is not an approved
    # destination (app/destination_policy.py). The provider stays visible for
    # diagnosis, but no request can reach it: the guarded transport refuses the
    # destination with a typed ``destination_denied`` before a socket is opened.
    destination_error: str | None = None
    #: The offending provider field ("base_url", "management_url", ...).
    destination_error_field: str | None = None

    @property
    def is_configured(self) -> bool:
        """True when the provider has a non-empty API key.

        Managed (local) providers are keyless by design and are always
        considered configured so their catalog is fetched.
        """
        if self.managed:
            return True
        return bool(self.api_key and self.api_key.strip())


class ProviderRegistry:
    """Registry of cloud LLM providers and their model-to-provider mapping.

    The registry is cheap to reconstruct and designed for hot-reload: call
    :meth:`reload` after editing ``settings.yaml`` to pick up new providers or
    model lists without restarting Guardian.
    """

    def __init__(self, settings_path: Path | None = None) -> None:
        # When no explicit settings_path is given (production default), read the
        # per-provider files in config/providers/ (F2 directory scan, excluding
        # the local provider).  An explicit path (tests/legacy) reads that single
        # file, keeping its providers + context_overrides keys.
        self._explicit_settings = settings_path is not None
        if settings_path is None:
            settings_path = PROVIDERS_SETTINGS_FILE
        self._settings_path = settings_path
        self._providers: dict[str, CloudProvider] = {}
        self._model_to_provider: dict[str, CloudProvider] = {}
        # Ordered (prefix, provider) pairs for namespace-based cloud
        # recognition; populated in :meth:`reload` from each provider's
        # ``model_prefixes`` config.  Exact ``models`` entries always win
        # over prefix matches (see :meth:`get_provider_for_model`).
        self._prefix_to_provider: list[tuple[str, CloudProvider]] = []
        # (provider name, raw invalid value) pairs already warned about while
        # parsing ``catalog_discovery``. Survives :meth:`reload` so a hot
        # reload repeating the same invalid value stays quiet; a changed
        # invalid value is a new pair and warns again.
        self._bad_catalog_discovery_warned: set[tuple[str, str]] = set()
        # Optional catalog probe injected via :meth:`set_catalog_probe` (G3,
        # 2026-09-02): used to disambiguate bare-name models whose namespace
        # prefix is claimed by more than one provider.  ``None`` keeps the
        # legacy declaration-order behavior.  Survives :meth:`reload`.
        self._catalog_probe: Callable[[str, str], bool] | None = None
        self._context_overrides: dict[str, int] = {}
        # Optional context-window reader injected via
        # :meth:`set_context_catalog_lookup` (catalog consolidation, 2026-09-02):
        # the dynamic CloudModelCatalog is the SINGLE fetch source for the
        # provider /models endpoint and now also stores context sizes, so this
        # registry no longer performs its own second HTTP fetch.  ``None``
        # (before wiring) yields no upstream context data.
        self._context_catalog_lookup: Callable[[str, str], int | None] | None = None
        self.reload()

    # ── Loading ──────────────────────────────────────────────────────

    def reload(self) -> None:
        """Re-read provider configuration from the providers/ directory."""
        # Parse into fresh collections. A failed reload must not replace an
        # enforced policy with a partially parsed (possibly disabled) one.
        providers: dict[str, CloudProvider] = {}
        model_to_provider: dict[str, CloudProvider] = {}
        prefix_to_provider: list[tuple[str, CloudProvider]] = []

        raw_config = self._load_settings_config()
        raw_overrides = raw_config.get("context_overrides", {})
        context_overrides = self._parse_context_overrides(raw_overrides)
        raw_providers = raw_config.get("providers", {})
        if not isinstance(raw_providers, dict):
            logger.warning("⚠️  'providers' in settings.yaml is not a dict; ignoring")
            raw_providers = {}
        for provider_name, cfg in raw_providers.items():
            if not isinstance(cfg, dict):
                logger.warning("⚠️  Provider '%s' config is not a dict; skipping", provider_name)
                continue

            enabled = bool(cfg.get("enabled", True))
            base_url = str(cfg.get("base_url", "")).rstrip("/")
            api_key = _expand_env(str(cfg.get("api_key", "")))
            # `models` may be a LIST of model names (legacy single-file / older
            # cloud config) or a DICT of per-model overrides (F2 per-provider
            # files).  Only a list registers explicit model→provider mappings;
            # a dict is the provider's per-model override block (its
            # context_window overrides are already surfaced via
            # ``_context_overrides``) and does not list served models.
            raw_models = cfg.get("models") or []
            models = [str(m) for m in raw_models if m] if isinstance(raw_models, list) else []
            # Namespace prefixes (e.g. ``nvidia/``) let Guardian recognise a
            # cloud model by its raw upstream name without an explicit listing.
            # A trailing ``/`` is enforced so prefixes match whole namespace
            # segments, not partial names.
            prefixes = [
                (p if p.endswith("/") else p + "/")
                for p in (cfg.get("model_prefixes") or [])
                if isinstance(p, str) and p.strip()
            ]
            timeout = float(cfg.get("timeout_seconds", 600.0))
            extra_headers: dict[str, str] = {}
            if isinstance(cfg.get("extra_headers"), dict):
                extra_headers = {
                    str(k): _expand_env(str(v))
                    for k, v in cfg["extra_headers"].items()
                }
            catalog_url = cfg.get("catalog_url")
            if isinstance(catalog_url, str):
                catalog_url = catalog_url.strip() or None
            realtime_url: str | None = None
            raw_realtime_url = cfg.get("realtime_url")
            if isinstance(raw_realtime_url, str):
                realtime_url = raw_realtime_url.strip() or None
            # Explicit catalog-discovery opt-out (default: discovery enabled).
            # Quoted booleans are normalised like ``local``/``managed``; an
            # unparseable value fails open to the default with a warning.
            raw_catalog_discovery = cfg.get("catalog_discovery")
            catalog_discovery = _normalize_bool_marker(raw_catalog_discovery)
            if catalog_discovery is None:
                if raw_catalog_discovery is not None:
                    warned_key = (provider_name, str(raw_catalog_discovery))
                    if warned_key not in self._bad_catalog_discovery_warned:
                        self._bad_catalog_discovery_warned.add(warned_key)
                        logger.warning(
                            "⚠️  Provider '%s' has invalid catalog_discovery '%s' — "
                            "expected a boolean; keeping catalog discovery enabled",
                            provider_name, raw_catalog_discovery,
                        )
                catalog_discovery = True
            allowlist = cfg.get("catalog_allowlist")
            if isinstance(allowlist, list):
                allowlist = [str(a).strip() for a in allowlist if isinstance(a, str) and a.strip()] or None
            else:
                allowlist = None

            # A configured policy must never silently disappear on a typo or
            # unsupported provider. Reject the configuration rather than route
            # requests without the operator's cost constraint.
            service_tier_policy = cfg.get("service_tier_policy", "disabled")
            if service_tier_policy not in ("disabled", "lowest_cost"):
                raise ValueError(f"Provider '{provider_name}': invalid service_tier_policy")
            if service_tier_policy == "lowest_cost" and provider_name != "openrouter":
                raise ValueError("service_tier_policy lowest_cost is supported only by openrouter")

            # Provider-level default service tier (OpenRouter-style). Invalid
            # values are ignored with a warning — fail-open, the request then
            # simply carries no tier.
            service_tier = cfg.get("service_tier")
            if isinstance(service_tier, str) and service_tier.strip():
                service_tier = service_tier.strip().lower()
                if service_tier not in VALID_SERVICE_TIERS:
                    logger.warning(
                        "⚠️  Provider '%s' has invalid service_tier '%s' — "
                        "expected one of %s; ignoring",
                        provider_name, service_tier,
                        sorted(VALID_SERVICE_TIERS),
                    )
                    service_tier = None
            else:
                service_tier = None

            # Namespace brand override for bare upstream model ids (see
            # CloudProvider.brand). Lowercase single segment; anything else is
            # ignored with a warning — fail-open to the catalog default.
            raw_brand = cfg.get("brand")
            if isinstance(raw_brand, str) and raw_brand.strip():
                raw_brand = raw_brand.strip().lower()
                if raw_brand and "/" not in raw_brand:
                    brand = raw_brand
                else:
                    logger.warning(
                        "⚠️  Provider '%s' has invalid brand '%s' — must be a "
                        "single namespace segment; ignoring",
                        provider_name, raw_brand,
                    )
                    brand = None
            else:
                brand = None

            # Managed: Guardian owns the lifecycle. A local provider is
            # recognised by `local: true` and/or the `-local` name suffix
            # (F2), and/or an explicit `managed: true` (F3 generalisation).
            # An EXPLICIT document marker (`local: false`) overrides the
            # name-based fallback: F6's `windows-gpu-local` carries the -local
            # suffix from the plan naming but is a REMOTE LAN host managed
            # by its own caretaker — a passive LAN provider, never owned by
            # this gateway's lifecycle.  Quoted booleans ("false"/"true",
            # as YAML editors/templates emit) are normalized first — a
            # truthy string must not silently defeat the override.
            explicit_local = _normalize_bool_marker(cfg.get("local"))
            explicit_managed = _normalize_bool_marker(cfg.get("managed"))
            if explicit_local is not None:
                managed = bool(explicit_local) or bool(explicit_managed)
            else:
                managed = bool(
                    explicit_managed
                    or is_local_provider_name(provider_name)
                )

            provider = CloudProvider(
                name=provider_name,
                base_url=base_url,
                api_key=api_key,
                models=models,
                enabled=enabled,
                timeout_seconds=timeout,
                extra_headers=extra_headers,
                catalog_url=catalog_url,
                realtime_url=realtime_url,
                catalog_discovery=catalog_discovery,
                catalog_allowlist=allowlist,
                brand=brand,
                managed=managed,
                service_tier=service_tier,
                service_tier_policy=service_tier_policy,
            )
            providers[provider_name] = provider

            if not enabled:
                logger.info("☁️  Provider '%s' is disabled", provider_name)
                continue

            # G1-02: reject an unapproved destination at configuration load.  The
            # shipped config (config/providers/*.settings.yaml) is validated
            # against destination_policy; a provider whose URL is not an explicit
            # allowlist entry (a placeholder host, an unapproved port, a
            # non-http(s) scheme, URL userinfo) is flagged here — loudly, once
            # per load — and stays unreachable at request time.
            destination_errors = provider_destination_errors(
                provider_name, cfg, current_policy()
            )
            if destination_errors:
                field, denied = destination_errors[0]
                provider.destination_error = denied.reason
                provider.destination_error_field = field
                # Never echo the configured URL: it may carry userinfo, and a
                # URL password is not a registered provider secret, so the
                # redaction filter would not catch it (PR-Piet, G1-02).
                logger.error(
                    "🛑 Provider '%s' rejected at configuration load: %s=%s is not "
                    "an approved destination (%s). Add it to "
                    "destination_policy.allow — requests to this provider are "
                    "refused with destination_denied.",
                    provider_name,
                    field,
                    denied.destination or "<unparseable>",
                    denied.reason,
                )
            if not provider.is_configured:
                logger.warning(
                    "⚠️  Provider '%s' has no API key — global cloud models will not be advertised",
                    provider_name,
                )
            for model_name in models:
                if model_name in model_to_provider:
                    existing = model_to_provider[model_name]
                    logger.warning(
                        "⚠️  Model '%s' is registered on both '%s' and '%s'; "
                        "keeping the first ('%s')",
                        model_name,
                        existing.name,
                        provider_name,
                        existing.name,
                    )
                    continue
                model_to_provider[model_name] = provider

            # Register namespace prefixes for this enabled provider.  Exact
            # ``models`` entries above take priority at lookup time; prefixes
            # provide key-independent recognition for unlisted cloud models
            # that share a namespace with a configured model.
            for prefix in prefixes:
                prefix_to_provider.append((prefix, provider))

        self._providers = providers
        self._model_to_provider = model_to_provider
        self._prefix_to_provider = prefix_to_provider
        self._context_overrides = context_overrides

        if self._model_to_provider:
            logger.info(
                "☁️  Loaded %d cloud model(s) across %d provider(s): %s",
                len(self._model_to_provider),
                sum(1 for p in self._providers.values() if p.enabled),
                ", ".join(sorted(self._model_to_provider.keys())),
            )
        if self._prefix_to_provider:
            logger.info(
                "☁️  Loaded %d cloud namespace prefix(es): %s",
                len(self._prefix_to_provider),
                ", ".join(sorted(p for p, _ in self._prefix_to_provider)),
            )

    def _load_settings_config(self) -> dict[str, Any]:
        """Read the complete config document.

        With an explicit ``settings_path`` (tests/legacy single file) this reads
        that file directly, keeping its ``providers`` + ``context_overrides``
        keys.  Otherwise (production default) it scans the ``providers/``
        directory (F2, docs/CONFIG_PROVIDER_FILES.md): one document per
        provider; local providers (``*-local`` name / ``local: true``) are
        excluded from the *cloud* registry; ``context_overrides`` is derived
        from the ``context_window`` entries in the cloud providers' ``models:``
        blocks (formerly ``models.cloud.overrides.yaml``).
        """
        if self._explicit_settings:
            try:
                if not self._settings_path.exists():
                    return {}
                with open(self._settings_path, "r", encoding="utf-8") as f:
                    cfg = yaml.safe_load(f) or {}
                return cfg if isinstance(cfg, dict) else {}
            except Exception as e:
                logger.warning(
                    "Failed to load providers config from %s: %s", self._settings_path, e
                )
                return {}

        # Production default: per-provider directory scan.
        try:
            documents = provider_settings_documents()
            providers: dict[str, Any] = {}
            context_overrides: dict[str, int] = {}
            for name, doc in documents.items():
                if not isinstance(doc, dict):
                    continue
                # The local provider (F3) is a *managed* entry: it stays in the
                # registry so `{local-provider}/...` addresses resolve here, but
                # it is flagged managed (``local: true`` / ``-local`` suffix) and
                # is never cloud-routed. Its context overrides are read from its
                # models: block like any other provider.
                providers[name] = doc
                # context_window overrides from the provider's models: block
                # (formerly models.cloud.overrides.yaml).
                model_overrides = doc.get("models")
                if isinstance(model_overrides, dict):
                    for model, entry in model_overrides.items():
                        if isinstance(entry, dict):
                            cw = entry.get("context_window")
                            if isinstance(cw, int) and not isinstance(cw, bool) and cw > 0:
                                context_overrides[model] = cw

            return {"providers": providers, "context_overrides": context_overrides}
        except Exception as e:
            logger.warning("Failed to load per-provider config from providers/: %s", e)
            return {}

    @staticmethod
    def _parse_positive_integer(value: Any) -> int | None:
        """Return *value* as a positive integer, or ``None`` when invalid."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value > 0 else None
        if isinstance(value, str) and value.isdigit():
            parsed = int(value)
            return parsed if parsed > 0 else None
        return None

    @classmethod
    def canonical_model_id(cls, model_name: str) -> str:
        """Normalize supported OpenRouter and cloud route prefixes.

        Since the cloud-access redesign (2026-08-21) the ``guardian/``
        prefix is gone; cloud models are addressed as
        ``{provider}/{brand}/{model}``.  A leading ``openrouter/`` segment
        (which historically names the serving router *and* the brand
        namespace degenerates to for OpenRouter-served models) is stripped so
        ``openrouter/openai/gpt-4o`` canonicalizes to ``openai/gpt-4o`` just
        like the bare name / context-override key.
        """
        if not isinstance(model_name, str):
            return ""
        canonical = model_name
        canonical = canonical.removeprefix("openrouter/")
        return canonical

    @classmethod
    def _parse_context_overrides(cls, raw_overrides: Any) -> dict[str, int]:
        """Normalize configured context override values by canonical model ID."""
        if not isinstance(raw_overrides, dict):
            logger.warning("⚠️  'context_overrides' in settings.yaml is not a map; ignoring")
            return {}

        overrides: dict[str, int] = {}
        for model_name, value in raw_overrides.items():
            context_window = cls._parse_positive_integer(value)
            canonical_name = cls.canonical_model_id(str(model_name))
            if context_window is None or not canonical_name:
                logger.warning("⚠️  Ignoring invalid context override for '%s'", model_name)
                continue
            overrides[canonical_name] = context_window
        return overrides

    # ── Public API ───────────────────────────────────────────────────

    def set_catalog_probe(self, probe: Callable[[str, str], bool]) -> None:
        """Inject a catalog probe for bare-name prefix disambiguation (G3).

        *probe* has the contract ``probe(canonical_model_id, provider_name)
        -> bool`` and must answer ``True`` exactly when *provider_name*'s live
        catalog actually contains *canonical_model_id*.  Production wiring
        passes a closure over
        :class:`~app.proxy.cloud_catalog.CloudModelCatalog`.  Its
        ``get_models_for_provider`` already applies each provider's
        ``catalog_allowlist``, so the probe sees the provider's true serving
        set rather than its full upstream listing.

        Why this exists: several providers may declare the same
        ``model_prefixes`` namespace (e.g. ``z-ai/`` on both nvidia and
        openrouter).  Prefix matching alone then resolves to the first
        declaration, which can hijack a model the first provider cannot
        actually serve (NVIDIA 404s on z-ai models its free tier does not
        list).  The probe lets :meth:`_get_configured_provider_for_model`
        disambiguate on positive catalog evidence; it only *breaks ties*, it
        never narrows resolution to ``None``.

        The probe is injected wiring, not config-derived state: it survives
        :meth:`reload`.  It must never raise — the production closure wraps
        defensively and :meth:`_get_configured_provider_for_model` additionally
        treats a raising probe as "no evidence" and falls back to declaration
        order.
        """
        self._catalog_probe = probe

    def is_cloud_model(self, model_name: str) -> bool:
        """Return True if *model_name* is served by a cloud provider.

        A model counts as cloud-hosted when it is either explicitly listed in
        a provider's ``models`` config **or** matches one of that provider's
        ``model_prefixes`` namespace patterns (e.g. ``nvidia/...``).  This
        recognition is purely name-based and independent of the requesting
        client's API key — Guardian classifies cloud vs. local before any
        per-key credential lookup happens.

        Managed (local) providers are never cloud models — they are served by
        Guardian's own lifecycle and stay on the local path.
        """
        provider = self.get_provider_for_model(model_name)
        if provider is None or provider.managed:
            return False
        return True

    def get_provider_for_model(self, model_name: str) -> CloudProvider | None:
        """Return the :class:`CloudProvider` that serves *model_name*.

        Resolution order: an exact ``models`` entry wins (this preserves
        explicit disambiguation when a model is listed on more than one
        provider); otherwise the first matching ``model_prefixes`` entry in
        provider declaration order is used, so a cloud model can be reached by
        its raw upstream name.

        Since the cloud-access redesign (2026-08-21) a model may also be
        addressed as ``{provider}/{brand}/{model}`` where the first segment is
        the configured provider name (e.g. ``google/google/gemini-3.5-flash``).
        That explicit provider wins over any prefix/namespace match.
        """
        provider = self._provider_from_address(model_name)
        if provider is not None:
            return provider
        if model_name.startswith("openrouter/"):
            canonical_name = self.canonical_model_id(model_name)
            if canonical_name.startswith("openrouter/"):
                return None
            provider = self._get_configured_provider_for_model(canonical_name)
            if provider is not None and provider.name == "openrouter":
                return provider
            return None

        return self._get_configured_provider_for_model(model_name)

    def _provider_from_address(self, model_name: str) -> CloudProvider | None:
        """Resolve a ``{provider}/{brand}/{model}`` address by its first segment.

        Returns the provider whose configured name matches the first path
        segment, or ``None`` when the first segment is not a known provider.
        """
        if not isinstance(model_name, str) or not model_name:
            return None
        first, sep, _ = model_name.partition("/")
        if not sep or not first:
            return None
        provider = self._providers.get(first)
        return provider if provider is not None and provider.enabled else None

    def _get_configured_provider_for_model(self, model_name: str) -> CloudProvider | None:
        """Resolve an unprefixed model against configured exact names and namespaces.

        Resolution order:

        1. An exact ``models`` entry always wins (preserves explicit
           disambiguation when a model is listed on more than one provider).
        2. Otherwise ALL providers whose ``model_prefixes`` claim a matching
           namespace are collected in declaration order (the same prefix may
           legitimately be claimed by more than one provider, e.g. ``z-ai/``).
           When a catalog probe is injected and positively confirms the model
           in one candidate's live serving catalog, the first confirmed
           candidate wins; when there is no probe, the catalogs are not loaded
           yet (cold start), or the model is in no catalog (new upstream model
           not cached yet), the first declared candidate wins — the probe only
           disambiguates on positive evidence and never narrows to ``None``.
        """
        provider = self._model_to_provider.get(model_name)
        if provider is not None:
            return provider
        candidates = [
            candidate
            for prefix, candidate in self._prefix_to_provider
            if model_name.startswith(prefix)
        ]
        if not candidates:
            return None
        if self._catalog_probe is not None:
            canonical_name = self.canonical_model_id(model_name)
            for candidate in candidates:
                try:
                    if self._catalog_probe(canonical_name, candidate.name):
                        return candidate
                except Exception:  # noqa: BLE001 — a broken probe must never break routing
                    logger.warning(
                        "⚠️  Catalog probe raised for provider '%s'; ignoring its vote",
                        candidate.name,
                    )
                    continue
        return candidates[0]

    def get_all_cloud_models(self) -> list[str]:
        """Return global cloud models backed by configured provider keys.

        Managed (local) providers are excluded: they are keyless yet
        ``is_configured`` (catalog from llama-server), so without this guard
        their local model names would be misreported as cloud here.
        """
        return [
            model_name
            for model_name, provider in self._model_to_provider.items()
            if provider.is_configured and not provider.managed
        ]

    def get_enabled_providers(self) -> list[CloudProvider]:
        """Return all enabled providers (regardless of API-key presence)."""
        return [p for p in self._providers.values() if p.enabled]

    def get_context_override(self, model_name: str) -> int | None:
        """Return a configured context override for any supported ID variant."""
        return self._context_overrides.get(self.canonical_model_id(model_name))

    @staticmethod
    def _catalog_cache_key(provider: CloudProvider) -> str:
        """Return a non-secret cache key scoped to the effective credential.

        The hash is a *cache-scope discriminator*, not password storage and not
        credential verification: it only has to make two different configured
        credentials produce two different keys, so a rotated key cannot reuse a
        catalog fetched with the old one. A fast hash is the right tool because
        the input is a high-entropy provider credential (a low-entropy password
        would need a slow KDF — irrelevant here), and the truncated digest is
        never stored as a secret, never compared against a presented key, and
        never logged. Authentication compares presented tokens against the key
        store by exact lookup; nothing in the auth path reads this value. The
        reasoning and the alert disposition are recorded in
        ``docs/decisions/G1-06-credential-fingerprint-hashing.md``.
        """
        credential_fingerprint = hashlib.sha256(provider.api_key.encode("utf-8")).hexdigest()[:16]
        return f"{provider.name}:{provider.base_url}:{credential_fingerprint}"

    def _get_cloud_context_target(
        self,
        model_name: str,
    ) -> tuple[CloudProvider | None, str]:
        """Return the upstream provider and canonical model ID for a cloud route."""
        canonical_name = self.canonical_model_id(model_name)
        provider = self.get_provider_for_model(model_name)
        return provider, canonical_name

    def set_context_catalog_lookup(
        self,
        lookup: Callable[[str, str], int | None] | None,
    ) -> None:
        """Bind the single-source context reader (CloudModelCatalog.get_context_window).

        The reader receives ``(provider_name, canonical_model_id)`` and returns
        the upstream-advertised context window, or ``None`` when unknown.
        """
        self._context_catalog_lookup = lookup

    async def get_cloud_context_window(
        self,
        model_name: str,
        provider: CloudProvider | None = None,
    ) -> int | None:
        """Return the configured or upstream-catalog context size for a cloud model."""
        override = self.get_context_override(model_name)
        if override is not None:
            return override

        resolved_provider, canonical_name = self._get_cloud_context_target(model_name)
        effective_provider = provider or resolved_provider
        if effective_provider is None or not canonical_name:
            return None
        if self._context_catalog_lookup is None:
            return None
        return self._context_catalog_lookup(effective_provider.name, canonical_name)

    # ── Model metadata ───────────────────────────────────────────────

    def build_model_metadata_entry(self, model_name: str) -> dict[str, Any] | None:
        """Build an OpenAI-style ``/v1/models`` entry for a cloud model."""
        provider = self.get_provider_for_model(model_name)
        if provider is None:
            return None
        return {
            "id": model_name,
            "object": "model",
            "created": int(time.time()),
            "owned_by": provider.name,
            "permission": [],
            "served_by": "cloud",
            "provider": provider.name,
        }

    # ── Request forwarding helpers ───────────────────────────────────

    @staticmethod
    def build_forward_headers(
        provider: CloudProvider,
        client_user_id: str | None = None,
        app_name: str | None = None,
    ) -> dict[str, str]:
        """Build the HTTP headers for forwarding a request to *provider*.

        When *app_name* is provided, it is used for OpenRouter attribution
        (``X-Title`` and ``HTTP-Referer``) so each app appears separately in
        OpenRouter analytics/rankings instead of all showing as "Guardian".

        When *client_user_id* is provided and the provider is OpenRouter, it is
        **not** sent as a header — OpenRouter expects the per-user identifier
        in the request body ``user`` field (see :mod:`app.proxy.server`).
        This parameter is accepted here for future providers that may use a
        header-based approach.
        """
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {provider.api_key}",
        }
        if getattr(provider, "managed", False):
            # Managed (local) providers are keyless: llama-server serves
            # /v1/models without an upstream api_key, so no Authorization
            # header is sent. A mock lacking `.managed` (SimpleNamespace) is
            # treated as non-managed for backward compatibility.
            headers.pop("Authorization", None)
        # OpenRouter benefits from attribution headers for ranking/leaderboards.
        if provider.name == "openrouter":
            # Per-app attribution: show the actual app name (e.g. "goose")
            # instead of a generic "Guardian" so analytics/rankings on
            # OpenRouter distinguish between apps.
            #
            # The app identifier is encoded as a SUBDOMAIN (not a URL path)
            # because OpenRouter's dashboard groups attributions by request
            # origin and strips the path component of HTTP-Referer — a path
            # like https://guardian.local/goose would collapse back to the bare
            # origin https://guardian.local and all apps would merge. A subdomain
            # like https://goose.guardian.local keeps each app as a distinct
            # origin in OpenRouter's logs/dashboard. App names are lowercased
            # (subdomains are case-insensitive; lowercase is the convention).
            if app_name:
                app_slug = app_name.lower()
                referer = f"https://{app_slug}.guardian.local"
                display_name = f"Guardian/{app_name}"
            else:
                referer = "https://guardian.local"
                display_name = "Guardian"
            headers.setdefault("HTTP-Referer", referer)
            headers.setdefault("X-Title", display_name)
            # Enable response caching so identical requests from the same app
            # get zero-cost cache hits.  The cache key includes a SHA-256 of
            # the request body, and the per-client ``user`` field injected by
            # the proxy ensures different apps get separate cache entries.
            headers.setdefault("X-OpenRouter-Cache", "true")
        headers.update(provider.extra_headers)
        return headers

    @staticmethod
    def build_forward_url(provider: CloudProvider, path: str) -> str:
        """Build the full upstream URL for a given OpenAI-style *path*.

        ``path`` is the part after ``/v1/`` (e.g. ``chat/completions``).
        """
        return f"{provider.base_url}/{path}"
