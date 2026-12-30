"""Local model registry + choice/discovery.

Phase F4 (GATEWAY_MANAGER_SPLIT step 0): the registry/choice/discovery
concerns formerly embedded in ``app.engine.manager.ModelManager`` now live
here in a standalone :class:`ModelRegistry`. It is the owner of the local
model registry data (``models`` / ``config_path`` / the vision-capability
cache) and all choice/discovery logic, and is used by both ``ModelManager``
(lifecycle) and the gateway modules.

Pure structural refactor — no behaviour change. Bodies are moved verbatim.
The runtime state that ``ModelManager`` owns (``current_model`` /
``current_vision_enabled``, the pinned/verified/backend model bookkeeping,
and the live launch-args file path) is read through the bound owner
(``bind_runtime_state``) so this module observes the manager's authoritative
state and honors test monkeypatching of
``app.engine.manager.CURRENT_MODEL_ARGS_FILE``.
"""

import copy
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from app.log_safety import clean_log_value
from app.paths import local_models_file

logger = logging.getLogger("model-registry")

MISMATCH_MODEL_NAME = "__MISMATCH__"

# Fields owned by the caretaker's models file (phase B, 2026-10-25): the
# caretaker launches llama-server from its own settings, so this registry
# adopts these per-model values at read time instead of carrying copies.
# ``engines`` is the per-model engine-variant block that engine-suffix routing
# (``<model-id>@<engine>``) advertises and routes; absent means no variants.
# ``default_engine`` is the engine a BARE name is served by (caretaker's own
# resolution rule), which selects the upstream engine URL and the caretaker
# activation route — both are engine-selection data caretaker owns, exactly
# like ``path`` and ``kv_type``.
# Identity fields (canonical name, ``brand``) stay registry-owned.
_LAUNCH_SOURCED_FIELDS: frozenset[str] = frozenset({
    "path",
    "context",
    "ngl",
    "kv_type",
    "tensor_split",
    "mmproj",
    "vision_context",
    "vision_ngl",
    "vision_tensor_split",
    "spec_type",
    "spec_draft_n_max",
    "spec_draft_n_min",
    "draft_model_path",
    "draft_cache_type_k",
    "draft_cache_type_v",
    "default_enable_thinking",
    "extra_args",
    "total_layers",
    "grammar_decoding",
    "benchmark_context_limit",
    "model_type",
    "engines",
    "default_engine",
})


@dataclass
class VisionCapability:
    """Runtime multimodal capability state for a configured model.

    Vision is normally provided by a separate llama.cpp ``mmproj`` file. A
    non-llama engine (currently Basalt) can instead carry its image encoder
    natively inside the model pack, configured by its own engine config; those
    capabilities set ``native=True`` and do not require an mmproj file.
    """
    configured: bool
    mmproj: str | None
    mmproj_exists: bool
    status: str
    signature: tuple[str, ...]
    last_checked_at: str | None = None
    last_error: str | None = None
    native: bool = False
    engine: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "mmproj": self.mmproj,
            "mmproj_exists": self.mmproj_exists,
            "native": self.native,
            "engine": self.engine,
            "status": self.status,
            "validated": self.status in {"supported", "unsupported", "loading", "load_failed", "misconfigured"},
            "last_checked_at": self.last_checked_at,
            "last_error": self.last_error,
        }


@dataclass(frozen=True)
class _NativeVision:
    """Engine-native vision resolution for one configured model.

    ``vision`` is ``(engine, config_path, mode)`` when the selected engine
    config enables native vision. ``error`` is set when the model references a
    Basalt router config that is missing, unreadable or invalid, so the caller
    can surface a ``misconfigured`` capability instead of silently reporting
    the model as text-only. Both are ``None`` when native vision is simply not
    configured.
    """

    vision: tuple[str, ...] | None = None
    error: str | None = None
    engine: str | None = None
    config_path: str | None = None


class ModelRegistry:
    """Registry of local models + the choice/discovery logic built on it.

    Owns the local ``models`` dict, the ``config_path`` it loads from, and the
    vision-capability cache. Runtime-dependent helpers read the lifecycle
    ``ModelManager``'s authoritative state (``current_model`` /
    ``current_vision_enabled`` / pinned / verified / backend bookkeeping /
    launch-args path) through the bound owner set by :meth:`bind_runtime_state`.
    """

    def __init__(self, config_path: str | None = None):
        if config_path is None:
            config_path = str(local_models_file())
        self.config_path = Path(config_path)
        # mtime-gated parse cache: resolve_model() runs per local request and
        # used to re-open + re-parse models.yaml every time. The key covers
        # both the registry document and its optional launch-settings source.
        self._config_cache: tuple[tuple[int | None, int | None], dict] | None = None
        # Parsed Basalt router config documents, keyed by config path and
        # gated on the file's mtime_ns. Vision capabilities are refreshed on
        # every registry accessor call, so re-reading these JSON files each
        # time put synchronous file I/O on the per-request path.
        self._basalt_config_cache: dict[str, tuple[int, dict[str, Any]]] = {}
        # Provider-level engine bases from the same registry document. The
        # routing probe target comes from ``engine_urls``; the vision
        # signature includes the value so a backend move invalidates cached
        # validation.
        self._engine_urls: dict[str, Any] = {}
        # Runtime state mirror (the authoritative values live on the bound
        # lifecycle owner; these provide a sane standalone default).
        self._current_model: str | None = None
        self._current_vision_enabled: bool = False
        self._owner: Any | None = None
        self.models = self._load_config()
        self._vision_capabilities: dict[
            tuple[str, str | None], VisionCapability
        ] = {}
        self._sync_vision_capabilities()

    def bind_runtime_state(self, owner: Any) -> None:
        """Attach the lifecycle ``ModelManager`` so runtime-dependent helpers
        read the manager's authoritative runtime state (``current_model`` /
        ``current_vision_enabled`` / pinned / verified / backend bookkeeping /
        live launch-args path). Called once by ``ModelManager.__init__``."""
        self._owner = owner

    # -- runtime state accessors (read the authoritative bound owner) --------
    @property
    def _current_model_value(self) -> str | None:
        if self._owner is not None:
            return self._owner.current_model
        return self._current_model

    @property
    def _current_vision_enabled_value(self) -> bool:
        if self._owner is not None:
            return self._owner.current_vision_enabled
        return self._current_vision_enabled

    def _read_launch_args(self) -> str:
        """Return the current launch-args file text, read through the bound
        owner (which reads the monkeypatchable ``app.engine.manager`` global)."""
        if self._owner is not None:
            return self._owner._read_launch_args_file()
        raise FileNotFoundError("no bound runtime owner (launch args unavailable)")

    # ------------------------------------------------------------------------

    def _launch_settings_mtime(self) -> int | None:
        """Return the mtime of the configured ``launch_settings_file``."""
        try:
            with open(self.config_path, "r", encoding="utf-8") as fh:
                source = (yaml.safe_load(fh) or {}).get("launch_settings_file")
        except (OSError, yaml.YAMLError):
            return None
        if not source:
            return None
        try:
            return Path(str(source)).stat().st_mtime_ns
        except OSError:
            return None

    def _merge_launch_settings(self, cfg: dict, source: str) -> None:
        """Adopt per-model launch/capability fields from the caretaker-owned
        models file (phase B, 2026-10-25: the caretaker owns model settings;
        this registry keeps identity — canonical names, ``brand``, aliases).

        Missing keys are adopted from the source document; an explicit value
        in this registry wins (override escape hatch). A missing or invalid
        source file leaves entries as they are.
        """
        try:
            with open(source, "r", encoding="utf-8") as fh:
                launch_models = (yaml.safe_load(fh) or {}).get("models", {}) or {}
        except OSError:
            logger.warning("launch_settings_file not readable: %s", source)
            return
        except yaml.YAMLError as exc:
            logger.warning("launch_settings_file invalid YAML (%s): %s", source, exc)
            return
        adopted = 0
        for name, entry in cfg.items():
            if not isinstance(entry, dict):
                continue
            launch_entry = launch_models.get(name)
            if not isinstance(launch_entry, dict):
                continue
            for field in _LAUNCH_SOURCED_FIELDS:
                if field not in entry and field in launch_entry:
                    entry[field] = launch_entry[field]
                    adopted += 1
        if adopted:
            logger.info("Registry adopted %d launch fields from %s", adopted, source)

    def _load_config(self) -> dict:
        try:
            mtime = self.config_path.stat().st_mtime_ns
        except OSError:
            mtime = None
        cache_key = (mtime, self._launch_settings_mtime())
        if self._config_cache and self._config_cache[0] == cache_key:
            return self._config_cache[1]
        if not self.config_path.exists():
            logger.warning(f"Config not found at {self.config_path}")
            self._engine_urls = {}
            return {}
        with open(self.config_path, "r", encoding="utf-8") as f:
            doc = yaml.safe_load(f) or {}
        cfg = doc.get("models", {}) or {}
        raw_engine_urls = doc.get("engine_urls")
        self._engine_urls = raw_engine_urls if isinstance(raw_engine_urls, dict) else {}
        launch_source = doc.get("launch_settings_file")
        if launch_source:
            self._merge_launch_settings(cfg, str(launch_source))
        self._config_cache = (cache_key, cfg)
        return cfg

    def _refresh_model_registry(self) -> None:
        """Reload models.yaml-derived registry state for hot config edits."""
        self.models = self._load_config()
        self._sync_vision_capabilities()

    def refresh_models(self) -> None:
        """Re-read the catalogue NOW instead of on the next accessor call.

        Every accessor refreshes lazily against the file's mtime, so `self.models` can lag
        the file by one operation. A caller that has to compare "before" against "after"
        around a hot reload cannot rely on that: reading the same stale dict twice yields
        no difference at all (measured 2026-12-10 18:02Z on production — a `default_engine`
        flip was applied, routed, and left no notice for exactly this reason).
        """
        self._refresh_model_registry()

    def _load_aliases(self) -> dict[str, str]:
        """Load model aliases from models.yaml aliases section."""
        try:
            with open(self.config_path, "r") as f:
                cfg = yaml.safe_load(f)
            aliases = cfg.get("aliases", {})
            if aliases:
                logger.info(f"🏷️  Loaded {len(aliases)} model aliases")
            return aliases
        except Exception:
            return {}

    def resolve_model(self, name: str) -> str:
        """Resolve a model name or alias to the canonical model name.

        Lookup order:
        1. Exact match in models dict
        2. Alias lookup from models.yaml aliases section
        3. Case-insensitive match against model names
        Raises ValueError if not found.
        """
        self._refresh_model_registry()

        # 1. Exact match
        if name in self.models:
            return name

        # 2. Alias lookup
        aliases = self._load_aliases()
        if name in aliases:
            target = aliases[name]
            if target in self.models:
                logger.info(
                    "🏷️  Resolved alias %s → %s", clean_log_value(repr(name)), repr(target)
                )
                return target
            logger.warning(
                "⚠️ Alias %s points to %s which is not in models config",
                clean_log_value(repr(name)),
                repr(target),
            )

        # 3. Case-insensitive fallback
        name_lower = name.lower()
        for model_name in self.models:
            if model_name.lower() == name_lower:
                logger.info(
                    "🏷️  Resolved case-insensitive %s → %s",
                    clean_log_value(repr(name)),
                    repr(model_name),
                )
                return model_name

        raise ValueError(f"Model '{name}' not found in configuration (no alias match)")

    def resolve_reload_target(self, requested_model: str | None = None) -> str:
        """Return a configured model that is safe to use for backend reloads."""
        self._refresh_model_registry()

        candidates: list[str | None] = []
        if self._owner is not None and self._owner._pinned_model:
            candidates.append(self._owner._pinned_model)
        if requested_model and requested_model not in {"auto", MISMATCH_MODEL_NAME}:
            try:
                candidates.append(self.resolve_model(requested_model))
            except ValueError:
                pass
        candidates.extend(
            [
                self._current_model_value,
                self._owner._last_verified_model if self._owner is not None else None,
                self._owner._last_backend_model if self._owner is not None else None,
            ]
        )

        for candidate in candidates:
            if candidate and candidate != MISMATCH_MODEL_NAME and candidate in self.models:
                return candidate

        for candidate in self.models:
            if candidate != MISMATCH_MODEL_NAME:
                return candidate

        raise ValueError("No configured model is available for backend reload")

    def _uses_reasoning(self, config: dict) -> bool:
        extra_args = str(config.get("extra_args", ""))
        if "--reasoning off" in extra_args:
            return False
        return "--reasoning on" in extra_args or self._reasoning_budget(config) is not None

    def _reasoning_budget(self, config: dict) -> int | None:
        extra_args = str(config.get("extra_args", ""))
        match = re.search(r"--reasoning-budget(?:=|\s+)(-?\d+)", extra_args)
        if not match:
            return None
        try:
            return int(match.group(1))
        except ValueError:
            return None

    def _resolve_vision_mmproj(self, config: dict[str, Any]) -> str | None:
        """Return the mmproj path used for vision runtime, if any."""
        mmproj = str(config.get("vision_mmproj") or config.get("mmproj") or "").strip()
        return mmproj or None

    @staticmethod
    def _basalt_vision_enabled(value: Any) -> bool:
        """Whether a Basalt ``vision`` config value enables image input.

        Basalt accepts ``off``, ``dynamic``, ``cpu`` or a GPU number; ``off``
        (or an absent value) is the only disabled state. A GPU number can be
        0, so booleans are handled before integers.
        """
        if value is None or value is False:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return True
        if isinstance(value, str):
            return value.strip().lower() not in {"", "off", "none", "false"}
        return False

    @staticmethod
    def _declared_engine_variants(config: dict[str, Any]) -> dict[str, Any]:
        """Declared ``engines`` variants keyed by their routing engine name."""
        engines = config.get("engines")
        if not isinstance(engines, dict):
            return {}
        variants: dict[str, Any] = {}
        for key, variant in engines.items():
            if not isinstance(key, str) or not key.strip():
                continue
            variants[key.strip()] = variant
        return variants

    def _default_engine_key(self, config: dict[str, Any]) -> str | None:
        """The declared engine variant key a BARE model name resolves to."""
        variants = self._declared_engine_variants(config)
        if not variants:
            return None
        default_engine = config.get("default_engine")
        if isinstance(default_engine, str) and default_engine.strip() in variants:
            return default_engine.strip()
        if len(variants) == 1:
            return next(iter(variants))
        return None

    def _capability_key(
        self, model_name: str, engine: str | None = None
    ) -> tuple[str, str | None]:
        """Resolve the per-engine capability key for a model lookup."""
        config = self.models.get(model_name, {})
        if not isinstance(config, dict):
            return (model_name, None)
        variants = self._declared_engine_variants(config)
        if not variants:
            return (model_name, None)
        normalized = engine.strip() if isinstance(engine, str) else None
        if normalized and normalized in variants:
            return (model_name, normalized)
        default_key = self._default_engine_key(config)
        if default_key is not None:
            return (model_name, default_key)
        return (model_name, None)

    @staticmethod
    def _positive_int(value: Any) -> int | None:
        """Return *value* when it is a positive int (bools excluded)."""
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value if value > 0 else None

    @staticmethod
    def _positive_int_token(value: Any) -> int | None:
        """Return a positive int from an int or an ASCII digit string."""
        parsed = ModelRegistry._positive_int(value)
        if parsed is not None:
            return parsed
        if isinstance(value, str):
            text = value.strip()
            if text.isascii() and text.isdigit():
                parsed = int(text)
                return parsed if parsed > 0 else None
        return None

    def _context_variant(
        self, config: dict[str, Any], engine: str | None = None
    ) -> tuple[str, dict[str, Any]] | None:
        """Return ``(engine_key, variant)`` whose context applies to a lookup.

        An explicit ``engine`` wins when it names a declared variant; otherwise
        the entry's ``default_engine``, then a declared ``llama`` variant (the
        historical default engine), then the single declared variant. Flat
        entries declare no variants and keep the top-level-only behavior.
        """
        if not isinstance(config, dict):
            return None
        variants = self._declared_engine_variants(config)
        if not variants:
            return None
        key: str | None = None
        normalized = engine.strip() if isinstance(engine, str) else None
        if normalized and normalized in variants:
            key = normalized
        else:
            default_engine = config.get("default_engine")
            if isinstance(default_engine, str) and default_engine.strip() in variants:
                key = default_engine.strip()
            elif "llama" in variants:
                key = "llama"
            elif len(variants) == 1:
                key = next(iter(variants))
        if key is None:
            return None
        variant = variants.get(key)
        if not isinstance(variant, dict):
            return None
        return key, variant

    def get_context_engine(
        self, model_name: str, engine: str | None = None
    ) -> str | None:
        """Return the engine whose variant context applies to a lookup.

        Uses the same variant-key rule as the context getters. Flat entries
        (no ``engines`` block) return ``None`` so callers keep the legacy
        llama-probe behavior.
        """
        config = self.models.get(model_name, {})
        resolved = self._context_variant(config, engine)
        if resolved is None:
            return None
        return resolved[0]

    @staticmethod
    def _strata_context_from_args(args: Any) -> int | None:
        """Return the positive ``--max-context`` value from Strata launch args."""
        if not isinstance(args, list):
            return None
        for index, token in enumerate(args):
            if not isinstance(token, str):
                continue
            stripped = token.strip()
            if stripped == "--max-context":
                if index + 1 < len(args):
                    parsed = ModelRegistry._positive_int_token(args[index + 1])
                    if parsed is not None:
                        return parsed
            elif stripped.startswith("--max-context="):
                parsed = ModelRegistry._positive_int_token(stripped.split("=", 1)[1])
                if parsed is not None:
                    return parsed
        return None

    def _basalt_variant_context(
        self, model_name: str, variant: dict[str, Any]
    ) -> int | None:
        """Return the Basalt config's per-alias ``max-context`` for a variant."""
        basalt = variant.get("basalt")
        if not isinstance(basalt, dict):
            return None
        config_path = str(basalt.get("config") or "").strip()
        if config_path:
            document, error = self._load_basalt_config_document(config_path, model_name)
            if error is None and document is not None:
                models = document.get("models")
                if isinstance(models, list):
                    entry: dict[str, Any] | None = None
                    for candidate in models:
                        if (
                            isinstance(candidate, dict)
                            and str(candidate.get("alias") or "").strip() == model_name
                        ):
                            entry = candidate
                            break
                    if entry is None and len(models) == 1 and isinstance(models[0], dict):
                        entry = models[0]
                    if entry is not None:
                        for key in ("max-context", "max_context", "context"):
                            parsed = self._positive_int_token(entry.get(key))
                            if parsed is not None:
                                return parsed
        for key in ("context", "ctx"):
            parsed = self._positive_int(basalt.get(key))
            if parsed is not None:
                return parsed
        return None

    def _resolve_variant_context(
        self,
        model_name: str,
        config: dict[str, Any],
        engine: str | None,
        *,
        enable_vision: bool,
    ) -> int | None:
        """Resolve the active engine variant's context window, if any."""
        resolved = self._context_variant(config, engine)
        if resolved is None:
            return None
        engine_key, variant = resolved
        kind = str(variant.get("engine") or engine_key).strip()
        value: int | None = None
        if kind == "llama":
            raw = self._resolve_runtime_value(
                variant, "context", enable_vision=enable_vision
            )
            if raw is None:
                raw = variant.get("ctx")
            value = self._positive_int(raw)
        elif kind == "strata":
            strata = variant.get("strata")
            if isinstance(strata, dict):
                value = self._strata_context_from_args(strata.get("args"))
                if value is None:
                    value = self._positive_int(strata.get("context"))
                if value is None:
                    value = self._positive_int(strata.get("ctx"))
        elif kind == "basalt":
            value = self._basalt_variant_context(model_name, variant)
        if value is None:
            value = self._positive_int(variant.get("context"))
        if value is None:
            value = self._positive_int(variant.get("ctx"))
        return value

    def _resolve_engine_native_vision(
        self, model_name: str, engine_key: str | None, variant: Any
    ) -> _NativeVision:
        """Resolve engine-native image encoder configuration for one variant.

        ``engine_key`` is the variant's routing engine name (its ``engines``
        key). Only a Basalt variant has native vision: it keeps its ``vision``
        switch in its own JSON router config, per alias or at the engine
        level, so the GUI/registry reads that file instead of demanding a
        separate ``mmproj`` path. The resolved tuple carries every value that
        selects the backend target (engine, config path, vision mode, model
        pack path and base URLs) so a target change invalidates cached
        validation. A referenced config that is missing, unreadable or invalid
        is returned as ``error`` so sync can report the variant as
        ``misconfigured``.
        """
        if engine_key is None or not isinstance(variant, dict):
            return _NativeVision()
        engine = str(variant.get("engine") or engine_key).strip()
        if engine != "basalt":
            return _NativeVision()
        engine_config = variant.get("basalt")
        if not isinstance(engine_config, dict):
            return _NativeVision()
        config_path = str(engine_config.get("config") or "").strip()
        if not config_path:
            return _NativeVision()
        document, error = self._load_basalt_config_document(config_path, model_name)
        if error is not None:
            return _NativeVision(error=error, engine=engine, config_path=config_path)
        if document is None:
            return _NativeVision()
        engine_section = document.get("engine")
        if not isinstance(engine_section, dict):
            engine_section = {}
        models = document.get("models")
        if not isinstance(models, list):
            return _NativeVision(
                error=f"basalt vision config has no models list: {config_path}",
                engine=engine,
                config_path=config_path,
            )
        entry: dict[str, Any] | None = None
        for candidate in models:
            if (
                isinstance(candidate, dict)
                and str(candidate.get("alias") or "").strip() == model_name
            ):
                entry = candidate
                break
        if entry is None:
            return _NativeVision()
        vision = entry.get("vision") if "vision" in entry else engine_section.get("vision")
        if not self._basalt_vision_enabled(vision):
            return _NativeVision()
        pack_path = str(entry.get("model") or "").strip()
        base_url = str(engine_config.get("base_url") or "").strip()
        provider_base_url = self._engine_urls.get(engine)
        if not isinstance(provider_base_url, str):
            provider_base_url = ""
        return _NativeVision(
            vision=(
                engine,
                config_path,
                str(vision).strip(),
                pack_path,
                base_url,
                provider_base_url.strip(),
            ),
            engine=engine,
            config_path=config_path,
        )

    def _load_basalt_config_document(
        self, config_path: str, model_name: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return ``(document, error)`` for a referenced Basalt router config.

        Only a changed ``mtime_ns`` triggers a re-read, so repeated registry
        refreshes with an unchanged file perform no file I/O or JSON parsing.
        The ``mode`` used in the capability signature comes from this same
        cached document, so edits still invalidate the cached capability.
        ``error`` is a readable reason when the referenced file is missing,
        unreadable or invalid, so capability sync can report ``misconfigured``
        instead of silently falling back to text-only.
        """
        try:
            mtime_ns = Path(config_path).stat().st_mtime_ns
        except FileNotFoundError:
            self._basalt_config_cache.pop(config_path, None)
            error = f"basalt vision config not found: {config_path}"
            logger.debug(
                "basalt vision config unreadable for %s (%s): %s",
                clean_log_value(model_name),
                clean_log_value(config_path),
                clean_log_value(error),
            )
            return None, error
        except OSError as exc:
            self._basalt_config_cache.pop(config_path, None)
            error = f"basalt vision config not readable: {config_path}: {exc}"
            logger.debug(
                "basalt vision config unreadable for %s (%s): %s",
                clean_log_value(model_name),
                clean_log_value(config_path),
                clean_log_value(error),
            )
            return None, error
        cached = self._basalt_config_cache.get(config_path)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1], None
        try:
            with open(config_path, "r", encoding="utf-8") as fh:
                document = json.load(fh)
        except (OSError, ValueError) as exc:
            self._basalt_config_cache.pop(config_path, None)
            error = f"basalt vision config unreadable or invalid JSON: {config_path}: {exc}"
            logger.debug(
                "basalt vision config unreadable for %s (%s): %s",
                clean_log_value(model_name),
                clean_log_value(config_path),
                clean_log_value(error),
            )
            return None, error
        if not isinstance(document, dict):
            self._basalt_config_cache.pop(config_path, None)
            error = f"basalt vision config is not a JSON object: {config_path}"
            logger.debug(
                "basalt vision config unreadable for %s (%s): %s",
                clean_log_value(model_name),
                clean_log_value(config_path),
                clean_log_value(error),
            )
            return None, error
        self._basalt_config_cache[config_path] = (mtime_ns, document)
        return document, None

    def _resolve_runtime_value(self, config: dict[str, Any], key: str, *, enable_vision: bool) -> Any:
        """Return the effective runtime value for text or vision mode."""
        override_key = f"vision_{key}" if enable_vision else f"text_{key}"
        override_value = config.get(override_key)
        if override_value not in (None, ""):
            return override_value
        return config.get(key)

    def _resolve_runtime_vision_flag(self, model_name: str, enable_vision: bool | None) -> bool:
        """Resolve whether a load/switch should start the model with mmproj."""
        config = self.models.get(model_name, {})
        if not self._resolve_vision_mmproj(config):
            return False
        if enable_vision is None:
            if model_name == self._current_model_value:
                return self._current_vision_enabled_value
            return False
        return bool(enable_vision)

    def build_runtime_config(
        self,
        model_name: str,
        *,
        enable_vision: bool | None = None,
        context_hint: int | None = None,
    ) -> dict[str, Any]:
        """Build the effective runtime config for text or vision mode."""
        if model_name not in self.models:
            raise ValueError(f"Model {model_name} not found in configuration")

        runtime_config = copy.deepcopy(self.models[model_name])
        vision_enabled = self._resolve_runtime_vision_flag(model_name, enable_vision)

        runtime_config["context"] = self._resolve_runtime_value(runtime_config, "context", enable_vision=vision_enabled)
        runtime_config["ngl"] = self._resolve_runtime_value(runtime_config, "ngl", enable_vision=vision_enabled)

        # Client context hint: clamp to a safe range. Always cap at the configured
        # context (never enlarge beyond config — clients can't grow the model's KV).
        # Floor at 4096 (llama-server requires a sane minimum).
        if context_hint is not None:
            cfg_ctx = runtime_config.get("context") or 4096
            hinted = max(4096, min(int(context_hint), int(cfg_ctx)))
            runtime_config["context"] = hinted

        tensor_split = self._resolve_runtime_value(runtime_config, "tensor_split", enable_vision=vision_enabled)
        if tensor_split not in (None, ""):
            runtime_config["tensor_split"] = tensor_split
        else:
            runtime_config.pop("tensor_split", None)

        if vision_enabled:
            mmproj = self._resolve_vision_mmproj(runtime_config)
            if mmproj:
                runtime_config["mmproj"] = mmproj
        else:
            runtime_config.pop("mmproj", None)

        return runtime_config

    def _build_crash_config_snapshot(
        self,
        model_name: str,
        *,
        runtime_config: dict[str, Any] | None = None,
        vision_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Capture both the configured profile and the resolved runtime shape for crash reports."""
        snapshot = copy.deepcopy(self.models.get(model_name, {}))
        if vision_enabled is not None:
            snapshot["runtime_mode"] = "vision" if vision_enabled else "text"
        if runtime_config is not None:
            snapshot["effective_runtime_config"] = copy.deepcopy(runtime_config)
        return snapshot

    def current_runtime_uses_mmproj(self, model_name: str | None = None) -> bool:
        """Return whether the current backend args include the model's mmproj path."""
        target = model_name or self._current_model_value
        config = self.models.get(target, {})
        mmproj_candidates = [self._resolve_vision_mmproj(config)]
        base_mmproj = str(config.get("mmproj", "")).strip() or None
        if base_mmproj and base_mmproj not in mmproj_candidates:
            mmproj_candidates.append(base_mmproj)

        try:
            args = self._read_launch_args()
        except Exception:
            return self._current_vision_enabled_value if target == self._current_model_value else False

        return any(candidate and candidate in args for candidate in mmproj_candidates)

    def current_launch_context(self) -> int | None:
        """Return the context window (-c) the currently running backend was launched
        with, or None if the args file is unreadable/unparsable. Convenience accessor
        for the client context-hint feature (lets clients discover the active ctx)."""
        try:
            args = self._read_launch_args()
        except Exception:
            return None
        match = re.search(r"-c (\d+)", args)
        if not match:
            return None
        return int(match.group(1))

    def _is_tool_friendly_config(self, config: dict) -> bool:
        extra_args = str(config.get("extra_args", ""))
        profile_role = str(config.get("profile_role", "")).strip().lower()
        return (
            config.get("tool_profile") is True
            or profile_role in {"agent", "tool", "tool_agent"}
            or "chat-template-file" in extra_args
            or not self._uses_reasoning(config)
        )

    def _matching_model_candidates(self, model_name: str) -> list[str]:
        config = self.models.get(model_name, {})
        if not config:
            return []

        path = config.get("path")
        mmproj = self._resolve_vision_mmproj(config)
        candidates: list[str] = []
        for candidate_name, candidate_cfg in self.models.items():
            if candidate_name == model_name:
                continue
            if candidate_cfg.get("path") != path:
                continue
            if self._resolve_vision_mmproj(candidate_cfg) != mmproj:
                continue
            candidates.append(candidate_name)
        return candidates

    def _sort_preferred_candidates(self, model_names: list[str]) -> list[str]:
        def sort_key(name: str):
            cfg = self.models.get(name, {})
            context = self.get_runtime_context_window(name) or 0
            budget = self._reasoning_budget(cfg)
            bounded_reasoning = budget is not None and budget > 0
            return (
                0 if "Agent" in name else 1,
                0 if self._is_tool_friendly_config(cfg) else 1,
                0 if bounded_reasoning else 1,
                budget if bounded_reasoning else 999999,
                -context,
                name,
            )

        return sorted(model_names, key=sort_key)

    def get_preferred_tool_model(self, model_name: str | None = None) -> str | None:
        """Return a tool-friendly sibling profile for a model family when available."""
        target = model_name or self._current_model_value
        config = self.models.get(target)
        if not config:
            return None
        if self._is_tool_friendly_config(config):
            return target

        candidates = [
            name for name in self._matching_model_candidates(target)
            if self._is_tool_friendly_config(self.models.get(name, {}))
        ]
        if not candidates:
            return target
        return self._sort_preferred_candidates(candidates)[0]

    def get_preferred_reasoning_model(self, model_name: str | None = None) -> str | None:
        """Return the deepest reasoning-capable sibling profile for a model family."""
        target = model_name or self._current_model_value
        config = self.models.get(target)
        if not config:
            return None
        if self._uses_reasoning(config) and self._reasoning_budget(config) == -1:
            return target

        candidates = [
            name for name in self._matching_model_candidates(target)
            if self._uses_reasoning(self.models.get(name, {}))
        ]
        if not candidates:
            return target

        def sort_key(name: str):
            cfg = self.models.get(name, {})
            extra_args = str(cfg.get("extra_args", ""))
            context = self.get_runtime_context_window(name) or 0
            unbounded_reasoning = "--reasoning-budget -1" in extra_args
            return (
                0 if unbounded_reasoning else 1,
                -context,
                name,
            )

        return sorted(candidates, key=sort_key)[0]

    def get_advertised_context_window(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        """Return a conservative context window to advertise to clients.

        Use the active runtime profile size only, then reserve a small headroom
        buffer so clients compact before hitting the llama.cpp hard limit.

        The separate benchmark_context_limit value in models.yaml is treated as
        a benchmark or paper ceiling, not as part of Guardian's runtime sizing
        logic.
        """
        config = self.models.get(model_name, {})
        runtime_context = self.get_runtime_context_window(model_name, engine=engine)

        if runtime_context is None:
            return None

        advertised_override = config.get("advertised_context")
        if isinstance(advertised_override, int) and advertised_override > 0:
            return min(advertised_override, runtime_context)

        variant = self._context_variant(config, engine)
        if variant is not None:
            variant_override = variant[1].get("advertised_context")
            parsed_override = self._positive_int(variant_override)
            if parsed_override is not None:
                return min(parsed_override, runtime_context)

        headroom = max(1024, min(4096, runtime_context // 32))
        return max(1024, runtime_context - headroom)

    def get_runtime_context_window(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        """Return the active runtime profile context for a model, if set."""
        config = self.models.get(model_name, {})
        vision_enabled = model_name == self._current_model_value and self._current_vision_enabled_value
        configured_context = self._resolve_runtime_value(
            config,
            "context",
            enable_vision=vision_enabled,
        )
        if configured_context is None:
            configured_context = config.get("ctx")
        if isinstance(configured_context, int) and configured_context > 0:
            return configured_context
        return self._resolve_variant_context(
            model_name,
            config,
            engine,
            enable_vision=vision_enabled,
        )

    def get_benchmark_context_limit(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        """Return the non-runtime benchmark ceiling from models.yaml.

        This mirrors the config's benchmark_context_limit semantics: the paper
        or tested upper bound where further benchmark attempts stop being useful.
        Guardian should not treat it as the active runtime context.
        """
        config = self.models.get(model_name, {})
        benchmark_context_limit = config.get("benchmark_context_limit")
        if isinstance(benchmark_context_limit, int) and benchmark_context_limit > 0:
            return benchmark_context_limit
        variant = self._context_variant(config, engine)
        if variant is not None:
            parsed = self._positive_int(variant[1].get("benchmark_context_limit"))
            if parsed is not None:
                return parsed
        return None

    def get_public_model_map(self) -> dict[str, str]:
        """Return public model IDs mapped to their canonical model names.

        Include both canonical model names and valid aliases so OpenAI-compatible
        clients can look up metadata using the exact ID they use
        for inference requests.
        """
        self._refresh_model_registry()
        public_models: dict[str, str] = {name: name for name in self.models}

        for alias, target in self._load_aliases().items():
            if alias in public_models:
                continue
            if target not in self.models:
                logger.warning(f"⚠️ Skipping alias '{alias}' in public model list; target '{target}' not found")
                continue
            public_models[alias] = target

        return public_models

    def get_model_brand(self, name: str) -> str | None:
        """Return the model-maker brand of a canonical model entry, or None.

        The brand is the per-model ``brand:`` field in the local registry
        (unified provider model, phase A): the ``{brand}`` segment of the
        namespaced local address ``{local-provider}/{brand}/{model}``. Values
        are lowercased single namespace segments; anything else is ignored.
        """
        self._refresh_model_registry()
        entry = self.models.get(name)
        if isinstance(entry, dict):
            brand = entry.get("brand")
            if isinstance(brand, str):
                brand = brand.strip().lower()
                if brand and "/" not in brand:
                    return brand
        return None

    def namespaced_addresses(self, local_provider_name: str) -> dict[str, str]:
        """Return ``{provider}/{brand}/{model}`` addresses for branded models.

        Keyed by the namespaced address, valued by the canonical model name.
        Only models with a valid ``brand:`` field are listed; the alias map
        stays untouched (bare aliases remain the compat surface).
        """
        self._refresh_model_registry()
        addresses: dict[str, str] = {}
        for model_name in self.models:
            brand = self.get_model_brand(model_name)
            if brand:
                addresses[f"{local_provider_name}/{brand}/{model_name}"] = model_name
        return addresses

    def _vision_signature(
        self,
        config: dict,
        native_vision: tuple[str, ...] | None = None,
    ) -> tuple[str, ...]:
        if native_vision is not None:
            return ("engine", *native_vision)
        return (
            str(config.get("path", "")).strip(),
            str(self._resolve_vision_mmproj(config) or "").strip(),
        )

    def _build_vision_capability(
        self,
        model_name: str,
        config: dict[str, Any],
        engine_key: str | None,
        variant: Any,
        existing: VisionCapability | None,
    ) -> VisionCapability:
        """Build the capability for one model engine variant from config."""
        mmproj = self._resolve_vision_mmproj(config)
        native_vision = self._resolve_engine_native_vision(
            model_name, engine_key, variant
        )

        if not mmproj and native_vision.error is not None:
            return VisionCapability(
                configured=True,
                mmproj=None,
                mmproj_exists=False,
                status="misconfigured",
                signature=(
                    "engine",
                    native_vision.engine or engine_key or "",
                    native_vision.config_path or "",
                    f"error: {native_vision.error}",
                ),
                last_error=native_vision.error,
                native=True,
                engine=native_vision.engine,
            )

        signature = self._vision_signature(
            config, native_vision.vision if not mmproj else None
        )

        if not mmproj and native_vision.vision is not None:
            engine = native_vision.engine or native_vision.vision[0]
            if (
                existing
                and existing.signature == signature
                and existing.native
                and existing.status in {"supported", "unsupported", "loading", "load_failed"}
            ):
                return VisionCapability(
                    configured=True,
                    mmproj=None,
                    mmproj_exists=False,
                    status=existing.status,
                    signature=signature,
                    last_checked_at=existing.last_checked_at,
                    last_error=existing.last_error,
                    native=True,
                    engine=engine,
                )
            return VisionCapability(
                configured=True,
                mmproj=None,
                mmproj_exists=False,
                status="unverified",
                signature=signature,
                native=True,
                engine=engine,
            )

        if not mmproj:
            return VisionCapability(
                configured=False,
                mmproj=None,
                mmproj_exists=False,
                status="text_only",
                signature=signature,
            )

        mmproj_exists = Path(mmproj).exists()
        if not mmproj_exists:
            return VisionCapability(
                configured=True,
                mmproj=mmproj,
                mmproj_exists=False,
                status="misconfigured",
                signature=signature,
                last_error=f"mmproj file not found: {mmproj}",
            )

        if (
            existing
            and existing.signature == signature
            and existing.status in {"supported", "unsupported", "loading", "load_failed"}
        ):
            return VisionCapability(
                configured=True,
                mmproj=mmproj,
                mmproj_exists=True,
                status=existing.status,
                signature=signature,
                last_checked_at=existing.last_checked_at,
                last_error=existing.last_error,
            )

        return VisionCapability(
            configured=True,
            mmproj=mmproj,
            mmproj_exists=True,
            status="unverified",
            signature=signature,
        )

    def _sync_vision_capabilities(self) -> None:
        """Refresh cached multimodal capability state from the current config.

        Capabilities are stored per ``(model, engine)`` for models that declare
        engine variants, so a validation of one engine's backend is never
        reused for another. Legacy single-engine models keep one
        ``(model, None)`` entry and behave exactly as before.
        """
        previous = getattr(self, "_vision_capabilities", {})
        refreshed: dict[tuple[str, str | None], VisionCapability] = {}

        for model_name, config in self.models.items():
            if not isinstance(config, dict):
                config = {}
            variants = self._declared_engine_variants(config)
            if variants:
                target_keys: list[str | None] = list(variants)
                if self._default_engine_key(config) is None:
                    # No declared default (llama fallback): keep a legacy key
                    # so a bare request still resolves to a capability.
                    target_keys.append(None)
            else:
                target_keys = [None]

            for engine_key in target_keys:
                variant = variants.get(engine_key) if engine_key is not None else None
                refreshed[(model_name, engine_key)] = self._build_vision_capability(
                    model_name,
                    config,
                    engine_key,
                    variant,
                    previous.get((model_name, engine_key)),
                )

        self._vision_capabilities = refreshed

    def get_vision_capability(
        self, model_name: str, engine: str | None = None
    ) -> dict[str, Any]:
        """Return multimodal capability metadata for a configured model.

        ``engine`` selects an engine variant (the ``engines`` key / suffix
        name); omitted, the model's default engine variant is used, preserving
        the pre-engine-aware behavior for single-engine models.
        """
        capability = self._vision_capabilities.get(
            self._capability_key(model_name, engine)
        )
        if capability is None:
            return VisionCapability(
                configured=False,
                mmproj=None,
                mmproj_exists=False,
                status="unknown",
                signature=("", ""),
            ).to_dict()
        return capability.to_dict()

    @staticmethod
    def _reset_capability_validation(capability: VisionCapability) -> None:
        if not capability.configured:
            capability.status = "text_only"
            capability.last_error = None
            capability.last_checked_at = None
            return
        if capability.native and capability.status == "misconfigured":
            # An unreadable/invalid Basalt engine config is a configuration
            # error, not runtime validation state; keep it across resets.
            return
        if not capability.native and not capability.mmproj_exists:
            capability.status = "misconfigured"
            capability.last_error = f"mmproj file not found: {capability.mmproj}"
            capability.last_checked_at = None
            return
        capability.status = "unverified"
        capability.last_error = None
        capability.last_checked_at = None

    def reset_vision_validation(
        self, model_name: str, engine: str | None = None
    ) -> None:
        """Reset runtime validation after a fresh backend load or switch.

        Without ``engine`` every cached engine variant of the model is reset;
        with ``engine`` only that variant is.
        """
        if engine is None:
            keys = [key for key in self._vision_capabilities if key[0] == model_name]
        else:
            keys = [self._capability_key(model_name, engine)]
        for key in keys:
            capability = self._vision_capabilities.get(key)
            if capability is not None:
                self._reset_capability_validation(capability)

    def mark_vision_validation(
        self,
        model_name: str,
        status: str,
        error: str | None = None,
        engine: str | None = None,
    ) -> None:
        """Persist the latest observed multimodal state for a model engine."""
        capability = self._vision_capabilities.get(
            self._capability_key(model_name, engine)
        )
        if capability is None:
            return

        checked_at = datetime.now(UTC).isoformat()
        if not capability.configured:
            capability.status = "text_only"
            capability.last_error = error
            capability.last_checked_at = checked_at
            return
        if not capability.native and not capability.mmproj_exists:
            capability.status = "misconfigured"
            capability.last_error = f"mmproj file not found: {capability.mmproj}"
            capability.last_checked_at = checked_at
            return

        capability.status = status
        capability.last_error = error
        capability.last_checked_at = checked_at
