import asyncio
import copy
import hashlib
import json
import logging
import math
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from app.destination_policy import guarded_async_client
from app.local_inference.model_registry import (
    MISMATCH_MODEL_NAME,
    ModelRegistry,
    VisionCapability,
)
from app.log_safety import clean_log_value
from app.paths import (
    CURRENT_MODEL_ARGS_FILE,
    CURRENT_MODEL_ENV_FILE,
    CURRENT_MODEL_SIG_FILE,
    LLAMA_SLOTS_DIR,
    OFFICIAL_LLAMA_SERVER_BIN,
    global_settings_file,
    local_models_file,
)

logger = logging.getLogger("model-manager")

MAX_CRASH_HISTORY = 50  # Keep last N crash records

# llama.cpp multi-part GGUF convention: <name>-<part>-of-<total>.gguf
_MODEL_SHARD_RE = re.compile(r"^(?P<prefix>.+)-(?P<part>\d+)-of-(?P<total>\d+)\.gguf$")
# Upper bound for a multi-part model: a filename claiming more parts than
# this is refused (no fingerprint / cannot verify) rather than expanding a
# huge path list from user-controlled naming.  512 covers large MoE quants
# (a 671B Q4 is ~160 shards) while staying bounded.
MAX_MODEL_SHARDS = 512
# Auto-save state sidecar version.  Version 2 adds the ``layout`` component
# (effective runtime launch identity + llama-server binary, issue #250); a v1
# sidecar without it is safe-skipped at restore.
AUTO_SAVE_META_VERSION = 2

# Crash provenance vocabulary.  A crash record answers two separate questions:
# WHERE Guardian learned about the death (``origin``) and WHY the process
# stopped when the reporter knows it (``cause``, absent otherwise).
#
# - ``load_failure``: Guardian's own load/switch health-wait detected the
#   death, or the caretaker answered ``/ensure`` with ``503 model_load_failed``
#   and its ``crash_details``.  No cause is known; the launch snapshot and the
#   journal lines are the evidence.
# - ``reported_death``: the caretaker reported a death that did NOT happen
#   during an ``/ensure`` (its ``GET /status`` death signal, issue #34).  The
#   daemon's vocabulary supplies ``cause`` (``oom`` / ``signal`` / ``exit_code``).
CRASH_ORIGIN_LOAD_FAILURE = "load_failure"
CRASH_ORIGIN_REPORTED_DEATH = "reported_death"


@dataclass
class CrashRecord:
    """Record of a llama-server crash event."""
    timestamp: str
    model: str
    error_message: str
    exit_code: int | None = None
    config_snapshot: dict | None = None
    # Provenance of the record: load_failure | reported_death (see the
    # CRASH_ORIGIN_* constants).  The default keeps every pre-existing record
    # (Guardian's own crash detection) stable.
    origin: str = CRASH_ORIGIN_LOAD_FAILURE
    # Daemon-reported death cause (oom | signal | exit_code); None for a load
    # failure, which is never given a cause Guardian did not observe.
    cause: str | None = None

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "model": self.model,
            "error_message": self.error_message,
            "exit_code": self.exit_code,
            "config_snapshot": self.config_snapshot,
            "origin": self.origin,
            "cause": self.cause,
        }


class ModelLoadError(Exception):
    """Raised when llama-server fails to load a model."""
    def __init__(self, message: str, crash_record: CrashRecord | None = None):
        super().__init__(message)
        self.crash_record = crash_record


class ModelConfigError(ModelLoadError):
    """A model entry cannot be launched by llama-server at all.

    Engine-owned catalogue entries (caretaker's ``default_engine: strata``
    models) describe a separate engine — ``model``, ``data_dir``, ``gpu``, an
    ``exe`` — and carry no GGUF ``path``: there is nothing for llama-server to
    launch and nothing for the launch-args/signature builders to fingerprint.
    The local lifecycle must never reach that launch; if a caller does, this
    typed error replaces the bare ``KeyError('path')`` that the request hotpath
    used to surface as HTTP 500.  Subclassing ``ModelLoadError`` keeps every
    caller that already maps a load failure (the gateway returns a typed 503
    with the message) working unchanged.
    """


class ActiveRequestSlot:
    """One in-flight request's ``active_requests`` slot, released at most once.

    The local inference paths acquire a slot before forwarding to llama-server
    and must give it back on every exit path: success, error response,
    exception, cancellation and — for streams — when the SSE body ends.  Those
    exit paths overlap: an early ``return`` still runs the function-level
    ``finally`` block, so a separate decrement in both places released the same
    slot twice and drove the in-flight counter below the number of requests
    actually running (issue #120).  That counter is the idle-unload guard
    (``app/proxy/lifespan.py``), so an under-count admits an idle-unload or a
    model switch mid-request.

    This guard makes the release idempotent and refuses to release a slot that
    was never acquired, so a request that fails before forwarding cannot
    consume another request's count.  ``max(0, ...)`` stays as a defensive
    floor only; correctness comes from the guard, never from the clamp.

    A stream whose response body is never started at all is the one remaining
    transfer gap: the SSE generator owns the release from the moment the
    ``StreamingResponse`` is returned.
    """

    __slots__ = ("_manager", "_acquired", "_released")

    def __init__(self, manager: Any) -> None:
        self._manager = manager
        self._acquired = False
        self._released = False

    def acquire(self) -> None:
        """Take the slot: the single increment of ``active_requests``."""
        self._manager.active_requests += 1
        self._acquired = True

    def release(self) -> bool:
        """Give the slot back once; return whether this call released it."""
        if not self._acquired or self._released:
            return False
        self._released = True
        self._manager.active_requests = max(0, self._manager.active_requests - 1)
        return True


class ModelManager:
    def __init__(self, config_path: str | None = None):
        if config_path is None:
            config_path = str(local_models_file())
        self.config_path = Path(config_path)
        self.registry = ModelRegistry(config_path=config_path)
        self.registry.bind_runtime_state(self)
        # Mirror the registry's registry data so existing call-sites/tests that
        # read ModelManager.models / ModelManager._vision_capabilities keep working.
        # The delegators that drive a registry-level refresh (resolve_model /
        # resolve_reload_target / get_public_model_map) re-sync these mirrors via
        # _sync_registry_mirror() so a hot config edit never leaves them stale.
        self.models = self.registry.models
        self._vision_capabilities: dict[
            tuple[str, str | None], VisionCapability
        ] = self.registry._vision_capabilities
        self.server_process: int | None = None # Systemd manages main process, but we might control it via systemctl
        self.server_url = "http://127.0.0.1:11440"
        self.crash_history: list[CrashRecord] = []
        self.last_crash: CrashRecord | None = None

        # === SECURITY: Model pinning & switch protection ===
        self._pinned_model: str | None = self._load_pinned_model()
        self._switch_allowlist: set[str] = self._load_switch_allowlist()
        self._model_verified = False  # True after startup verification passes
        self._last_verification_at: str | None = None
        self._last_successful_verification_at: str | None = None
        self._last_verified_model: str | None = None
        self._last_backend_model: str | None = None
        # Adopted daemon state (#216): what caretaker says the process runs with.
        # Separate from the file probe, which stays the fallback for a daemon that
        # predates these fields or runs on another host.
        self._daemon_vision: dict[str, bool] = {}
        self._daemon_context: int | None = None
        self._daemon_context_known = False
        #: True while the daemon's last word was "nothing is loaded". Independent of
        #: attribution: an unloaded engine has no runtime to describe, so no model can
        #: be reported as running with mmproj.
        self._daemon_unloaded = False
        self.current_vision_enabled = False
        # Issue #223: snapshot of the model files at the moment llama-server
        # was activated with them.  Auto-save metadata records this loaded
        # snapshot, never a fresh disk hash at save time: a shard replaced
        # while the server runs must not make the old-layout state look
        # current.  None means no activation captured an identity yet.
        self._loaded_model_fingerprint: dict[str, Any] | None = None

        # Initial model: use pinned model if set, otherwise fallback
        self.current_model = self._pinned_model or self._detect_initial_model()
        logger.info(f"📌 Initial model set to: {self.current_model}")
        self.current_vision_enabled = self.current_runtime_uses_mmproj(self.current_model)

        # === VRAM management: unload state and idle tracking ===
        self.is_unloaded: bool = False  # True when llama-server stopped to free VRAM
        self.last_request_time: float = time.time()  # Used for idle-unload timeout
        self.active_requests: int = 0  # Counter for in-flight requests (prevents idle-unload during streaming)

    # --- Registry composition: current runtime state + launch-args accessor.
    # ModelRegistry reads these through the bound owner (bind_runtime_state)
    # so it always observes the manager's authoritative current_model /
    # current_vision_enabled and the monkeypatchable CURRENT_MODEL_ARGS_FILE.
    def _read_launch_args_file(self) -> str:
        """Return the current launch-args file text (module attribute read at
        call time so tests can monkeypatch CURRENT_MODEL_ARGS_FILE)."""
        return CURRENT_MODEL_ARGS_FILE.read_text()

    # --- Registry delegators: same public names/signatures so gateway modules
    # and tests that call _model_manager.<method> keep working unchanged.
    def _sync_registry_mirror(self) -> None:
        """Re-point the manager's registry-data mirrors at the registry's
        current dicts. Called after any delegator that drives a registry-level
        refresh (resolve_model / resolve_reload_target / get_public_model_map),
        so a hot config edit never leaves ModelManager.models /
        _vision_capabilities stale (used by direct readers in gateway modules)."""
        self.models = self.registry.models
        self._vision_capabilities = self.registry._vision_capabilities

    def refresh_models(self) -> None:
        """Re-read the catalogue NOW and re-point this manager's mirror.

        The gateway's model manager is this wrapper, not the registry: `self.models` is a
        mirror of `registry.models`, and gateway modules read the MIRROR directly. A caller
        that refreshes only the registry leaves the mirror stale, so both halves happen
        here — the registry owns the file read, the manager owns the attribute everybody
        else looks at.
        """
        self.registry.refresh_models()
        self._sync_registry_mirror()

    def resolve_model(self, name: str) -> str:
        try:
            return self.registry.resolve_model(name)
        finally:
            self._sync_registry_mirror()

    def resolve_reload_target(self, requested_model: str | None = None) -> str:
        try:
            return self.registry.resolve_reload_target(requested_model)
        finally:
            self._sync_registry_mirror()

    def get_preferred_tool_model(self, model_name: str | None = None) -> str | None:
        return self.registry.get_preferred_tool_model(model_name)

    def get_preferred_reasoning_model(self, model_name: str | None = None) -> str | None:
        return self.registry.get_preferred_reasoning_model(model_name)

    def get_advertised_context_window(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        return self.registry.get_advertised_context_window(model_name, engine=engine)

    def get_runtime_context_window(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        return self.registry.get_runtime_context_window(model_name, engine=engine)

    def get_benchmark_context_limit(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        return self.registry.get_benchmark_context_limit(model_name, engine=engine)

    def get_context_engine(
        self, model_name: str, engine: str | None = None
    ) -> str | None:
        return self.registry.get_context_engine(model_name, engine=engine)

    def get_public_model_map(self) -> dict[str, str]:
        try:
            return self.registry.get_public_model_map()
        finally:
            self._sync_registry_mirror()

    def get_model_brand(self, model_name: str) -> str | None:
        """Return the model-maker brand of a canonical local model, or None."""
        try:
            return self.registry.get_model_brand(model_name)
        finally:
            self._sync_registry_mirror()

    def namespaced_addresses(self, local_provider_name: str) -> dict[str, str]:
        """Return namespaced local addresses keyed by address → canonical name."""
        try:
            return self.registry.namespaced_addresses(local_provider_name)
        finally:
            self._sync_registry_mirror()

    def get_vision_capability(
        self, model_name: str, engine: str | None = None
    ) -> dict[str, Any]:
        return self.registry.get_vision_capability(model_name, engine=engine)

    def reset_vision_validation(
        self, model_name: str, engine: str | None = None
    ) -> None:
        self.registry.reset_vision_validation(model_name, engine=engine)

    def mark_vision_validation(
        self,
        model_name: str,
        status: str,
        error: str | None = None,
        engine: str | None = None,
    ) -> None:
        self.registry.mark_vision_validation(model_name, status, error, engine=engine)

    def adopt_daemon_state(self, payload: dict[str, Any], *, model: str | None = None) -> None:
        """Adopt what the caretaker says the loaded process actually runs with.

        Presence is the signal, not truthiness. A key that is **present** with ``null``
        is an authoritative "nothing is loaded"; an **absent** key means the daemon
        predates the field, and the local args probe stays the fallback. Reading null
        as "did not say" sends the caller back to a file that does not exist on this
        host -- which is the defect (#216) this adoption exists to end.
        """
        # No fallback to `current_model`: an answer caretaker could not attribute must
        # adopt nothing per-model, or a `loaded_model: null` payload would paint its
        # fields onto whatever happens to be current -- contradicting the runtime
        # contract that an unattributed response adopts nothing.
        target = model
        # An explicit "nothing is loaded" answer outranks a per-field read: a daemon
        # that says so is telling us the process the probe would describe is gone.
        nothing_loaded = "loaded_model" in payload and payload.get("loaded_model") is None

        if nothing_loaded or target is None:
            # A response we cannot attribute must not leave an older one standing: an
            # `ensure` that omits both the identity and the field would otherwise keep a
            # previous model's `true` authoritative. Same rule as an explicit unload,
            # for the same reason -- a cached answer may not outlive the process it
            # describes.
            self._daemon_vision.clear()
        self._daemon_unloaded = nothing_loaded

        vision = payload.get("vision_enabled")
        if target is not None:
            if isinstance(vision, bool):
                self._daemon_vision[target] = vision
            elif "vision_enabled" in payload or nothing_loaded:
                # Present but null (or an explicit unloaded answer) is authoritative:
                # no mmproj is loaded, whatever a previous generation reported.
                self._daemon_vision[target] = False
            else:
                # Absent key: an older daemon. The local probe is in charge again, and
                # keeping the old answer would let a stale generation outlive its
                # process — the failure this whole issue is about.
                self._daemon_vision.pop(target, None)

        if "launched_context" in payload:
            value = payload.get("launched_context")
            # bool is an int subclass: a `true` here would render as context 1.
            self._daemon_context = (
                value if isinstance(value, int) and not isinstance(value, bool) else None
            )
            self._daemon_context_known = True
        elif nothing_loaded:
            self._daemon_context = None
            self._daemon_context_known = True
        else:
            # Same reasoning as vision: an absent key means this daemon cannot answer,
            # so the probe resumes instead of a stale number staying authoritative.
            self._daemon_context = None
            self._daemon_context_known = False

    def current_runtime_uses_mmproj(self, model_name: str | None = None) -> bool:
        if self._daemon_unloaded:
            # The daemon said nothing is loaded: there is no running process to describe,
            # and a stale per-model answer must not outrank that.
            return False
        target = model_name or self.current_model
        adopted = self._daemon_vision.get(target) if target else None
        if adopted is not None:
            return adopted
        return self.registry.current_runtime_uses_mmproj(model_name)

    def current_launch_context(self) -> int | None:
        if self._daemon_context_known:
            return self._daemon_context
        return self.registry.current_launch_context()

    def build_runtime_config(
        self,
        model_name: str,
        *,
        enable_vision: bool | None = None,
        context_hint: int | None = None,
    ) -> dict[str, Any]:
        return self.registry.build_runtime_config(
            model_name, enable_vision=enable_vision, context_hint=context_hint
        )

    def _build_crash_config_snapshot(
        self,
        model_name: str,
        *,
        runtime_config: dict[str, Any] | None = None,
        vision_enabled: bool | None = None,
    ) -> dict[str, Any]:
        return self.registry._build_crash_config_snapshot(
            model_name, runtime_config=runtime_config, vision_enabled=vision_enabled
        )

    def _resolve_runtime_vision_flag(self, model_name: str, enable_vision: bool | None) -> bool:
        return self.registry._resolve_runtime_vision_flag(model_name, enable_vision)

    def _resolve_runtime_value(self, config: dict[str, Any], key: str, *, enable_vision: bool) -> Any:
        return self.registry._resolve_runtime_value(config, key, enable_vision=enable_vision)

    def _sync_vision_capabilities(self) -> None:
        self.registry._sync_vision_capabilities()
        self._vision_capabilities = self.registry._vision_capabilities

    def _uses_reasoning(self, config: dict) -> bool:
        return self.registry._uses_reasoning(config)

    def _reasoning_budget(self, config: dict) -> int | None:
        return self.registry._reasoning_budget(config)

    def _load_aliases(self) -> dict[str, str]:
        return self.registry._load_aliases()

    def _refresh_model_registry(self) -> None:
        """Reload registry state and re-sync the manager's mirrors so both stay
        in lock-step after a hot config edit."""
        self.registry._refresh_model_registry()
        self.models = self.registry.models
        self._vision_capabilities = self.registry._vision_capabilities

    # --- Pinned model config (persisted in models.yaml under 'guardian:') ---
    def _load_pinned_model(self) -> str | None:
        """Load pinned_model from models.yaml guardian section."""
        try:
            with open(self.config_path, "r") as f:
                cfg = yaml.safe_load(f)
            pinned = cfg.get("guardian", {}).get("pinned_model")
            if pinned:
                logger.info(f"🔒 Model pin active: {pinned}")
            return pinned
        except Exception:
            return None

    def _load_switch_allowlist(self) -> set[str]:
        """Load set of client names allowed to trigger model switches.

        mtime-gated: fires on pre-switch checks; re-parses only on edits."""
        try:
            mtime = os.stat(self.config_path).st_mtime_ns
        except OSError:
            mtime = None
        cached = getattr(self, "_switch_allowlist_cache", None)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            with open(self.config_path, "r") as f:
                cfg = yaml.safe_load(f)
            allowlist = cfg.get("guardian", {}).get("switch_allowlist", [])
            if allowlist:
                logger.info(f"🔑 Switch allowlist: {allowlist}")
            result = set(allowlist)
            self._switch_allowlist_cache = (mtime, result)
            return result
        except Exception:
            return set()

    @property
    def pinned_model(self) -> str | None:
        return self._pinned_model

    def _detect_initial_model(self) -> str:
        """Detect which model the backend is running by reading current_model.args.
        Falls back to first model in config if detection fails.
        """
        # Prefer the persisted launch signature: it names the last-launched model
        # authoritatively (arg-scoring is fragile when the config changed).
        persisted = self._read_persisted_signature()
        if persisted and persisted.get("model") in self.models:
            logger.info(f"🔍 Detected last-launched model from signature file: {persisted['model']}")
            return persisted["model"]

        try:
            args_file = self.config_path.parent / "current_model.args"
            if args_file.exists():
                args = args_file.read_text().strip()
                args_tokens = set(shlex.split(args))
                candidates = []
                for model_name, config in self.models.items():
                    model_path = config.get("path")
                    if not model_path or model_path not in args:
                        continue

                    score = 1
                    context = str(config.get("context", config.get("ctx", 4096)))
                    tensor_split = str(config.get("tensor_split", "")).strip()
                    mmproj = str(config.get("mmproj", "")).strip()
                    extra_args = str(config.get("extra_args", "")).strip()

                    if f"-c {context}" in args:
                        score += 2
                    if tensor_split and f"--tensor-split {tensor_split}" in args:
                        score += 2
                    if mmproj and mmproj in args:
                        score += 2
                    if extra_args:
                        extra_tokens = shlex.split(extra_args)
                        if all(token in args_tokens for token in extra_tokens):
                            score += 10 + len(extra_tokens)
                        else:
                            score -= 2
                    else:
                        score += 1

                    candidates.append((score, len(extra_args), model_name))

                if candidates:
                    _, _, detected_model = max(candidates, key=lambda candidate: (candidate[0], candidate[1]))
                    logger.info(f"🔍 Detected running model from args file: {detected_model}")
                    return detected_model
        except Exception as e:
            logger.warning(f"Failed to detect initial model: {e}")
        # Fallback: first model in config
        fallback = next(iter(self.models.keys()), "unknown")
        logger.warning(f"⚠️ Could not detect running model, falling back to: {fallback}")
        return fallback

    def is_switch_allowed(self, client_id: str) -> bool:
        """Check if a client is allowed to trigger model switches.
        If no allowlist is configured, all clients can switch (backward compat).
        If allowlist exists, only listed clients can switch.
        """
        self._switch_allowlist = self._load_switch_allowlist()
        if not self._switch_allowlist:
            return True  # No allowlist = unrestricted (backward compat)
        return client_id in self._switch_allowlist

    async def verify_backend_model(self) -> bool:
        """SECURITY: Verify the actual running llama-server model matches what Guardian thinks.

        Checks the llama-server process commandline to extract the real .gguf path,
        then matches it against the expected model config.
        Returns True if match, False if mismatch detected.
        """
        try:
            actual_gguf = await asyncio.to_thread(self._get_backend_model_path)
            if not actual_gguf:
                logger.warning("⚠️ Could not detect running backend model (no llama-server process?)")
                return False

            expected_config = self.models.get(self.current_model, {})
            expected_gguf = expected_config.get("path", "")

            # Path.resolve(): the models dir may be reached via symlink
            # (/home/flip/models vs a mountpoint), and the adoption gate leans
            # on this comparison — a false mismatch here would force-switch a
            # healthy shared backend.
            if Path(actual_gguf).resolve() == Path(expected_gguf).resolve():
                logger.info(f"✅ Backend model verified: {self.current_model} ({Path(actual_gguf).name})")
                self._model_verified = True
                self._last_verification_at = datetime.now(UTC).isoformat()
                self._last_successful_verification_at = self._last_verification_at
                self._last_verified_model = self.current_model
                self._last_backend_model = self.current_model
                return True
            else:
                # MISMATCH — find which model is actually loaded
                actual_model_name = self._identify_model_by_path(actual_gguf)
                logger.error(
                    f"🚨 MODEL MISMATCH! Guardian thinks: {self.current_model} "
                    f"but backend runs: {actual_model_name or 'UNKNOWN'} ({Path(actual_gguf).name})"
                )
                self._model_verified = False
                self._last_verification_at = datetime.now(UTC).isoformat()
                self._last_backend_model = actual_model_name
                return False
        except Exception as e:
            logger.error(f"❌ Backend verification failed: {e}")
            self._last_verification_at = datetime.now(UTC).isoformat()
            return False

    def _get_backend_model_path(self) -> str | None:
        """Extract the .gguf model path from the running llama-server process."""
        try:
            result = subprocess.run(
                ["pgrep", "-a", "llama-server"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode != 0:
                return None
            
            for line in result.stdout.strip().splitlines():
                # Parse "-m /path/to/model.gguf" from commandline
                match = re.search(r'-m\s+(\S+\.gguf)', line)
                if match:
                    return match.group(1)
            return None
        except Exception:
            return None

    def _backend_cmdline(self) -> str | None:
        """Return the commandline of the first llama-server process that carries
        a ``-m <model.gguf>`` argument (None when none runs)."""
        try:
            result = subprocess.run(
                ["pgrep", "-a", "llama-server"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode != 0:
                return None
            for line in result.stdout.strip().splitlines():
                if re.search(r"-m\s+(\S+\.gguf)", line):
                    return line
            return None
        except Exception:
            return None

    def _backend_has_mmproj(self) -> bool | None:
        """Detect --mmproj on the SAME process line the model path comes from.

        Returns None when no llama-server process can be inspected (the caller
        falls back to the args-file heuristic); True/False reflect the LIVE
        process, which is authoritative in shared-backend topologies where the
        args state file may be stale or absent. Scoped to the matched process
        so a second, unrelated llama-server cannot flip the flag.
        """
        line = self._backend_cmdline()
        if line is None:
            return None
        return "--mmproj" in line

    def _identify_model_by_path(self, gguf_path: str) -> str | None:
        """Reverse-lookup: find model name by its .gguf path.

        Compared with Path.resolve() so symlinked model directories match
        (see verify_backend_model)."""
        try:
            live = Path(gguf_path).resolve()
        except OSError:
            return None
        for name, cfg in self.models.items():
            configured = cfg.get("path")
            if configured and Path(configured).resolve() == live:
                return name
        return None

    async def startup_check(self):
        """Run on Guardian startup: verify backend or force correct model.
        
        Called from server.py lifespan. If the backend runs the wrong model,
        this triggers a forced switch to the pinned/default model.
        """
        # Startup only observes an already-running backend; it is not a
        # launch, so no loaded fingerprint may be captured from the current
        # disk (a shard can be replaced while the old process keeps serving).
        # A later actual launch (load/switch_model/caretaker ensure) captures
        # afresh; until then saves write no sidecar and restores skip.
        self._loaded_model_fingerprint = None
        target = self.resolve_reload_target(self._pinned_model or self.current_model)
        logger.info(f"🔍 Startup check: expecting model '{target}'")

        # If the running backend's persisted signature doesn't match current models.yaml,
        # force a reload even if the backend process looks alive (settings changed).
        startup_drift = self._config_drifted(target, enable_vision=self.current_vision_enabled)
        if startup_drift:
            logger.info(
                f"🔄 Startup config drift for '{target}' — forcing reload to apply new models.yaml settings"
            )

        verified = await self.verify_backend_model()
        if verified and not startup_drift:
            logger.info(f"✅ Startup check passed — backend matches '{self.current_model}'")
            return

        # Backend mismatch detected — force switch
        actual_gguf = await asyncio.to_thread(self._get_backend_model_path)
        actual_name = self._identify_model_by_path(actual_gguf) if actual_gguf else "NONE"
        logger.warning(
            f"🔄 Startup mismatch: forcing switch from actual '{actual_name}' to target '{target}'"
        )

        # Adopt a known live backend unless an explicit pin demands the target.
        # With args-state drift this is restricted to the cross-model case: when
        # the backend serves the target model itself, a forced reload still
        # applies the new settings (same-model drift); when it serves a
        # DIFFERENT known model, a startup must never swap the shared
        # production model because of stale bookkeeping (cut-over safety).
        adopt_allowed = (not startup_drift) or (actual_name != target)
        adopt_only = os.environ.get("GUARDIAN_STARTUP_ADOPT_ONLY", "").strip().lower() in ("1", "true", "yes")
        if not self._pinned_model and actual_name in self.models and adopt_allowed:
            if startup_drift:
                logger.warning(
                    "🔄 Args state drifted but the live backend serves a different "
                    "known model '%s' — adopting it; new settings are NOT applied "
                    "at startup (use an explicit reload to apply them)",
                    actual_name,
                )
            else:
                logger.warning(
                    "🔄 Startup mismatch has a known live backend and no model pin; "
                    "adopting '%s' instead of replacing it with stale args state",
                    actual_name,
                )
            self.current_model = actual_name
            # Derive the vision flag from the LIVE process when possible: the
            # args state file may be stale or absent in shared-backend
            # topologies, and stamping the wrong flag triggers an avoidable
            # reload on the first image request.
            # Structural rule: pgrep (timeout 5s worst case) never runs on the
            # event loop — offload to a thread.
            live_mmproj = await asyncio.to_thread(self._backend_has_mmproj)
            if live_mmproj is not None:
                self.current_vision_enabled = live_mmproj
            else:
                self.current_vision_enabled = self.current_runtime_uses_mmproj(actual_name)
            if await self.verify_backend_model():
                logger.info(f"✅ Startup adopted live backend '{actual_name}'")
                # Seed the persisted signature with what is ACTUALLY live:
                # without it every restart re-detects the stale target, and a
                # missing signature reads as config drift (forced-reload trap).
                launch_sig = self._compute_launch_signature(
                    actual_name, enable_vision=self.current_vision_enabled
                )
                if launch_sig is not None:
                    self._write_persisted_signature(launch_sig)
                return

        if adopt_only and not self._pinned_model:
            # Cut-over kill-switch: startup may adopt or abstain, but never
            # force-switch the shared backend. An unknown live model or a pin
            # less target fall-through must not be able to reload production.
            logger.warning(
                "🛑 GUARDIAN_STARTUP_ADOPT_ONLY is set: refusing to force-switch "
                "the backend (actual='%s', target='%s'). Leaving state as-is; "
                "requests route through the normal hotpath.",
                actual_name, target,
            )
            return

        self.current_model = MISMATCH_MODEL_NAME  # Force switch_model to not skip

        try:
            await self.switch_model(target)
            logger.info(f"✅ Startup forced switch to '{target}' succeeded")
        except Exception as e:
            self.current_model = target
            self.current_vision_enabled = self.current_runtime_uses_mmproj(target)
            self.is_unloaded = True
            logger.error(f"❌ Startup forced switch FAILED: {e}")

    async def get_current_model(self) -> str:
        # We can implement a health check or store internal state
        return self.current_model

    async def backend_serves_model(self, model_name: str) -> bool:
        """F5: True when the running llama-server actually serves ``model_name``.

        Unlike ``verify_backend_model`` (which checks against
        ``self.current_model``), this compares the running backend's .gguf
        against the requested model's config path — so the gateway can
        distinguish "backend is up" from "backend is up AND serving the model
        a request needs" after a caretaker outage, without adopting a wrong
        loaded-state.  Canonicalizes aliases the way mark_loaded_by_caretaker
        does, so a client-facing alias still hits the local-healthy adoption
        instead of needlessly reloading an already-serving backend.
        """
        try:
            model_name = self.resolve_model(model_name)
        except ValueError:
            return False
        actual_gguf = await asyncio.to_thread(self._get_backend_model_path)
        if not actual_gguf:
            return False
        expected = self.models.get(model_name, {}).get("path", "")
        if not expected:
            return False
        return Path(actual_gguf).resolve() == Path(expected).resolve()

    async def backend_serving_model_name(self) -> str | None:
        """Return the model name the RUNNING llama-server actually serves.

        Live probe (process commandline → .gguf path → reverse lookup through
        the configured models), independent of the gateway's stamped
        ``current_model`` state — a caretaker /ensure mirrors that state on a
        200 response before the backend is re-verified, so it cannot decide
        whether the request's model is really being served.  This probe can.

        Returns ``None`` when no llama-server process is visible (e.g. a
        remote F6 backend the gateway cannot inspect) or its model cannot be
        identified — callers must treat ``None`` as "cannot verify", never as
        a mismatch.  A mismatch is only ever reported on POSITIVE evidence
        (the probe identified a configured model that differs from the
        requested one).
        """
        actual_gguf = await asyncio.to_thread(self._get_backend_model_path)
        if not actual_gguf:
            return None
        return self._identify_model_by_path(actual_gguf)

    async def backend_health_ok(self) -> bool:
        """Return True when the managed llama-server backend accepts requests."""
        try:
            async with guarded_async_client(timeout=5.0, purpose="backend-health") as client:
                resp = await client.get(f"{self.server_url}/health")
            return resp.status_code == 200
        except httpx.ConnectError:
            return False
        except Exception as e:
            logger.debug(f"Backend health probe failed: {e}")
            return False

    def _require_llama_launch_config(self, model_name: str, *, operation: str) -> None:
        """Refuse a local llama lifecycle for a model with no GGUF ``path``.

        Engine-owned catalogue entries (caretaker's ``default_engine: strata``
        models) describe another engine; llama-server has nothing to launch for
        them.  This is checked BEFORE the lifecycle touches the running backend
        — ``switch_model`` stops llama-server and only then builds the args —
        so a misdirected local switch fails as a typed ``ModelConfigError``
        instead of stopping the backend and then raising ``KeyError('path')``.
        """
        config = self.models.get(model_name) or {}
        if not str(config.get("path") or "").strip():
            raise ModelConfigError(
                f"Cannot {operation} '{model_name}': the entry has no llama "
                "'path' — it is served by its own engine, not by llama-server"
            )

    async def switch_model(
        self,
        model_name: str,
        client_id: str = "_system",
        force: bool = False,
        enable_vision: bool | None = None,
        context_hint: int | None = None,
    ):
        # Re-read models.yaml so config edits take effect without Guardian restart
        self._refresh_model_registry()
        if model_name not in self.models:
            raise ValueError(f"Model {model_name} not found in configuration")
        # A model owned by another engine has no llama launch: refuse before the
        # lifecycle stops the running backend (step 2 below).
        self._require_llama_launch_config(model_name, operation="switch to")

        # SECURITY: Pinned model protection
        # Allowlisted clients can override the pin (they're trusted)
        client_can_override = self.is_switch_allowed(client_id)
        if self._pinned_model and model_name != self._pinned_model and not force and not client_can_override:
            logger.warning(
                f"🔒 BLOCKED: Client '{client_id}' tried to switch to '{model_name}' "
                f"but model is pinned to '{self._pinned_model}'. Use force=True or unpin first."
            )
            raise ValueError(
                f"Model switch blocked: '{self._pinned_model}' is pinned. "
                f"Remove guardian.pinned_model from models.yaml to allow switches."
            )
        if self._pinned_model and model_name != self._pinned_model and client_can_override:
            logger.info(
                f"🔓 Allowlisted client '{client_id}' overriding pin "
                f"('{self._pinned_model}' → '{model_name}')"
            )

        desired_vision = self._resolve_runtime_vision_flag(model_name, enable_vision)
        current_vision = self.current_vision_enabled if model_name == self.current_model else self.current_runtime_uses_mmproj(model_name)

        drifted = self._config_drifted(model_name, enable_vision=desired_vision, context_hint=context_hint)
        if model_name == self.current_model and desired_vision == current_vision and not drifted:
            logger.info(f"Model {model_name} is already active")
            return
        if drifted:
            logger.info(
                f"🔄 Config drift detected for '{model_name}' "
                "(settings changed in models.yaml) — reloading to apply new settings"
            )

        logger.info(
            "Switching from %s [%s] to %s [%s]",
            self.current_model,
            "vision" if self.current_vision_enabled else "text",
            model_name,
            "vision" if desired_vision else "text",
        )
        
        # 1. Auto-save current context
        await self._save_context(f"auto_save_{self.current_model}")

        # 2. Stop llama-server
        await self._stop_server()

        # 3. Write new model args + binary selection
        target_config = self.build_runtime_config(
            model_name, enable_vision=desired_vision, context_hint=context_hint
        )
        logger.info(
            "Runtime config for %s [%s]: context=%s ngl=%s split=%s mmproj=%s",
            model_name,
            "vision" if desired_vision else "text",
            target_config.get("context"),
            target_config.get("ngl"),
            target_config.get("tensor_split") or "auto",
            target_config.get("mmproj") or "none",
        )
        self._write_server_args(target_config)
        
        # 4. Free GPU memory (kill non-Frigate processes)
        await self._free_gpu_memory()

        # 5. Start llama-server
        await self._start_server()
        
        # 6. Wait for health with crash detection
        healthy = await self._wait_for_health(model_name)
        
        if not healthy:
            # Server crashed or failed to start — record and raise
            crash = await self._detect_crash(
                model_name,
                config_snapshot=self._build_crash_config_snapshot(
                    model_name,
                    runtime_config=target_config,
                    vision_enabled=desired_vision,
                ),
            )
            raise ModelLoadError(
                f"Model '{model_name}' failed to load: {crash.error_message}",
                crash_record=crash,
            )
        
        self.current_model = model_name
        self.current_vision_enabled = desired_vision
        # Persist the launch signature so future same-model requests can detect
        # config drift and reload instead of skipping.
        launch_sig = self._compute_launch_signature(
            model_name, enable_vision=desired_vision, context_hint=context_hint
        )
        if launch_sig is not None:
            self._write_persisted_signature(launch_sig)
        self._capture_loaded_model_fingerprint(
            model_name,
            runtime_config=target_config,
            enable_vision=desired_vision,
            context_hint=context_hint,
        )
        self.reset_vision_validation(model_name)
        logger.info(f"✅ Model '{model_name}' loaded successfully")

        # SECURITY: Post-switch verification — confirm backend actually loaded right model
        if not await self.verify_backend_model():
            logger.error(f"🚨 POST-SWITCH VERIFICATION FAILED for '{model_name}'!")
        
        # 7. Restore context if exists
        try:
             await self._load_context(f"auto_save_{model_name}")
        except Exception:
             logger.info(f"No auto-save found for {model_name}, starting fresh.")

    @property
    def idle_unload_minutes(self) -> float | None:
        """Return idle_unload_minutes from guardian config, or None if disabled.

        mtime-gated: the idle-unload watcher reads this every 60s and admin
        status reads it per poll — a sync yaml read per access stalls the
        shared event loop for all routes."""
        try:
            mtime = os.stat(self.config_path).st_mtime_ns
        except OSError:
            mtime = None
        cached = getattr(self, "_idle_minutes_cache", None)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            with open(self.config_path, 'r') as f:
                raw = yaml.safe_load(f)
            value = raw.get('guardian', {}).get('idle_unload_minutes', None)
        except Exception:
            value = None
        self._idle_minutes_cache = (mtime, value)
        return value

    async def unload(self) -> None:
        """Stop llama-server to free all VRAM. Guard against double-unload."""
        if self.is_unloaded:
            logger.info("⚡ Already unloaded — nothing to do")
            return
        logger.info(f"🔌 Unloading model '{self.current_model}' to free VRAM...")
        await self._stop_server()
        self.is_unloaded = True
        logger.info("✅ llama-server stopped — VRAM is free")

    def mark_unloaded_by_caretaker(self) -> None:
        """F5: the caretaker daemon confirmed an unload it performed itself.

        The gateway's own ``unload()`` used to be the only way the flag flipped;
        with the remote lifecycle split the caretaker can unload on its own (its
        own idle-unload, a direct operator call).  This method brings the
        gateway-local manager into the same end-state ``unload()`` would have
        produced — the model is no longer served (``is_unloaded``), its backend
        is no longer verified (``_model_verified``), so the hotpath auto-reload
        fires on the next request and a stale health/verification run does not
        treat the caretaker-killed process as a crash and respawn it.
        """
        self.is_unloaded = True
        self._model_verified = False
        self._last_verification_at = None
        self._last_backend_model = None

    def snapshot_unload_state(self) -> dict:
        """Capture the pre-unload state so an optimistic
        mark_unloaded_by_caretaker() can be fully rolled back."""
        return {
            "is_unloaded": self.is_unloaded,
            "model_verified": self._model_verified,
            "last_verification_at": self._last_verification_at,
            "last_backend_model": self._last_backend_model,
        }

    def rollback_unload_state(
        self,
        *,
        is_unloaded: bool,
        model_verified: bool,
        last_verification_at: str | None,
        last_backend_model: str | None,
    ) -> None:
        """F5: undo an optimistic mark_unloaded_by_caretaker() after the
        caretaker refused the unload (the backend was never stopped).  Restore
        the exact pre-mark state so nothing looks unloaded/unknown when nothing
        actually changed — otherwise a follow-up request or health check would
        trigger an avoidable reload or mismatch on a still-running model."""
        self.is_unloaded = is_unloaded
        self._model_verified = model_verified
        self._last_verification_at = last_verification_at
        self._last_backend_model = last_backend_model

    def rollback_unload_if_unchanged(self, prev_state: dict) -> bool:
        """F5: guarded rollback after a caretaker refusal.

        Only restore the pre-mark snapshot when the state still looks exactly
        like the optimistic mark set it (is_unloaded True, verification
        cleared).  A request that arrived during the round-trip may have
        started a reload which flips is_unloaded False / _model_verified True —
        in that case the snapshot is stale and must NOT clobber the fresh
        state.  Returns True when the rollback happened.
        """
        if (
            self.is_unloaded is True
            and self._model_verified is False
            and self._last_verification_at is None
            and self._last_backend_model is None
        ):
            self.rollback_unload_state(**prev_state)
            return True
        return False

    def mark_loaded_by_caretaker(
        self,
        model_name: str,
        enable_vision: bool | None = None,
        context_hint: int | None = None,
        *,
        llama_launch: bool = True,
        fresh_load: bool = False,
    ) -> None:
        """F5: the caretaker daemon confirmed (``POST /ensure`` 200) that
        ``model_name`` is loaded and healthy on the backend.

        The remote lifecycle split means the gateway no longer spawns
        llama-server itself on the happy path; this mirror brings the
        gateway-local manager into the same end-state ``load()`` /
        ``switch_model()`` would have produced — current model + vision flag
        updated, unloaded flag cleared, backend marked verified (the caretaker
        verified at ensure time), launch signature persisted so same-model
        context-hint caching and the drift check keep working, and the
        vision-validation cache reset.

        ``llama_launch`` is False when a non-llama engine (caretaker's
        ``/<engine>/ensure`` surface) serves the model: there is no
        llama-server launch whose arguments could be fingerprinted, so no
        launch signature is computed or persisted.  The caller resolves the
        engine and owns that dispatch; this flag keeps the manager free of
        engine-name knowledge.

        ``fresh_load`` is the daemon's explicit freshness signal for a
        llama-server model (``/ensure`` ``fresh_load: true``).  Only a fresh
        launch captures the loaded model-file fingerprint.  A repeat ensure,
        already-active response or adopt path (``fresh_load`` false) never
        captures current on-disk files: it retains a capture already taken
        at an actual launch of the SAME model, and clears one belonging to a
        different model (or a missing capture).  The default is False so a
        caller that does not know whether this was a fresh launch takes the
        safe path (no new capture).
        """
        self._refresh_model_registry()
        # Accept client-facing aliases the way the hotpath resolves them
        # (resolve_model canonicalizes aliases / case-insensitive names and
        # raises for unknown names). The caretaker has already switched the
        # backend by the time we mirror the state, so a ValueError here would
        # leave a stale current_model while the backend runs another model.
        model_name = self.resolve_model(model_name)
        if model_name not in self.models:
            raise ValueError(f"Model '{model_name}' not found in configuration")
        # Same semantics as load()/switch_model(): resolve the vision flag with
        # the OLD active model still in place — enable_vision=None keeps the
        # current flag only when the target IS the already-active model, and
        # otherwise falls back to the target model's own default (False when it
        # has no mmproj). Copying current_vision_enabled blindly would stamp a
        # stale flag + launch signature onto a different model (e.g. the
        # connect-error recovery path switching to another model).
        desired_vision = self._resolve_runtime_vision_flag(model_name, enable_vision)
        self.current_model = model_name
        # Always set the vision flag: resolve already kept the previous flag
        # for the same model and fell back to the model default otherwise
        # (mirrors load()/switch_model()).
        self.current_vision_enabled = desired_vision
        self.is_unloaded = False
        self._model_verified = True
        self._last_backend_model = model_name
        if llama_launch:
            launch_sig = self._compute_launch_signature(
                model_name, enable_vision=desired_vision, context_hint=context_hint
            )
            if launch_sig is not None:
                self._write_persisted_signature(launch_sig)
            if fresh_load:
                self._capture_loaded_model_fingerprint(
                    model_name,
                    enable_vision=desired_vision,
                    context_hint=context_hint,
                )
            else:
                loaded = self._loaded_model_fingerprint
                if (
                    isinstance(loaded, dict)
                    and loaded.get("model") == model_name
                ):
                    logger.info(
                        "F5: '%s' confirmed loaded without a fresh launch — "
                        "retaining the loaded model fingerprint captured at "
                        "launch",
                        clean_log_value(model_name),
                    )
                else:
                    self._loaded_model_fingerprint = None
                    logger.info(
                        "F5: '%s' confirmed loaded without a fresh launch and "
                        "no matching loaded model fingerprint — no capture",
                        clean_log_value(model_name),
                    )
        else:
            self._loaded_model_fingerprint = None
            logger.info(
                "F5: '%s' is served by another engine — no llama launch "
                "signature to persist",
                clean_log_value(model_name),
            )
        self.reset_vision_validation(model_name)
        logger.info("F5: caretaker confirmed model '%s' loaded", clean_log_value(model_name))

    async def save_current_context(self) -> None:
        """F5: persist the currently loaded model's session context (auto-save).

        The remote ``/ensure`` switch path no longer runs the local
        ``switch_model`` body (which owned the context auto-save); the gateway
        calls this before handing a switch to the caretaker so long-running
        sessions survive a remote model swap the same way they survive a local
        one. Tolerates a missing/corrupt save file (mirrors load()'s restore).
        """
        if not self.current_model or self.is_unloaded:
            return
        # Guard on stale state: after a caretaker-initiated switch the gateway
        # may still believe another model is active while the backend serves
        # something else.  Saving would write the live backend context under
        # auto_save_<current_model> and a later switch back would restore the
        # wrong conversation into the wrong model.  Skip when the backend does
        # not actually serve what the gateway thinks is loaded.
        if not await self.backend_serves_model(self.current_model):
            logger.warning(
                "Context auto-save skipped: backend does not serve '%s'",
                self.current_model,
            )
            return
        try:
            await self._save_context(f"auto_save_{self.current_model}")
        except Exception as exc:  # noqa: BLE001 — save must never block a model switch
            logger.warning(
                "Context auto-save failed for %s (switch continues): %s",
                self.current_model,
                exc,
            )

    async def restore_current_context(self) -> None:
        """F5: restore the just-activated model's auto-saved session context.

        The remote ``/ensure`` switch path no longer runs the local
        ``switch_model`` body (which owned the context restore); the gateway
        calls this after a successful remote ensure so an A->B->A switch
        recovers A's saved context exactly like the local lifecycle.
        Tolerates a missing/corrupt save file (mirrors switch_model's
        restore).  Restore must never block the hotpath.
        """
        if not self.current_model or self.is_unloaded:
            return
        try:
            await self._load_context(f"auto_save_{self.current_model}")
        except Exception as exc:  # noqa: BLE001 — restore must never block the hotpath
            logger.warning(
                "Context restore failed for %s (switch continues): %s",
                clean_log_value(self.current_model),
                clean_log_value(exc),
            )

    async def _free_gpu_memory(self) -> None:
        """Ask coexisting GPU services to release VRAM before loading a model.

        Instead of killing processes, this asks services politely via their APIs:
        - ComfyUI: POST /free {"unload_models": true, "free_memory": true}
        - Frigate: NEVER touched (cameras are sacred)

        Any unknown GPU processes are logged but left alone.
        """
        logger.info("🧹 Requesting GPU memory release from coexisting services...")

        # Ask ComfyUI to unload models and free VRAM
        await self._request_comfyui_free()

        # Log remaining GPU consumers for visibility.
        # Structural rule: the event loop must NEVER block — nvidia-smi can
        # take 100-300ms (10s timeout worst case), so it runs in a thread.
        await asyncio.to_thread(self._log_gpu_processes_sync)

    def _log_gpu_processes_sync(self) -> None:
        try:
            result = subprocess.run(
                ["nvidia-smi", "--query-compute-apps=pid,process_name,used_gpu_memory",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip():
                for line in result.stdout.strip().splitlines():
                    logger.info(f"📊 GPU process: {line.strip()}")
        except Exception:
            pass

    def _get_comfyui_url(self) -> str:
        """Read ComfyUI URL from global.settings.yaml, fallback to default.

        mtime-gated: runs during every engine switch/load (via
        _free_gpu_memory); re-parses the yaml only when the file changed."""
        try:
            settings_path = global_settings_file()
            mtime = os.stat(settings_path).st_mtime_ns
        except OSError:
            return "http://127.0.0.1:8188"
        cached = getattr(self, "_comfyui_url_cache", None)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            with open(settings_path, "r") as f:
                cfg = yaml.safe_load(f) or {}
            url = cfg.get("services", {}).get("comfyui_url", "http://127.0.0.1:8188")
        except Exception:
            url = "http://127.0.0.1:8188"
        self._comfyui_url_cache = (mtime, url)
        return url

    async def _request_comfyui_free(self) -> None:
        """Ask ComfyUI to unload all models and free GPU memory via its API."""
        comfyui_url = self._get_comfyui_url()
        try:
            async with guarded_async_client(timeout=15.0, purpose="comfyui-free") as client:
                resp = await client.post(
                    f"{comfyui_url}/free",
                    json={"unload_models": True, "free_memory": True},
                )
                if resp.status_code == 200:
                    logger.info("✅ ComfyUI released GPU memory (models unloaded)")
                    # Give CUDA a moment to actually release the memory
                    await asyncio.sleep(1)
                else:
                    logger.warning(f"⚠️ ComfyUI /free returned HTTP {resp.status_code}")
        except httpx.ConnectError:
            logger.info("ℹ️ ComfyUI not running — no memory to free")
        except Exception as e:
            logger.warning(f"⚠️ Failed to request ComfyUI memory free: {e}")

    async def load(
        self,
        model_name: str | None = None,
        enable_vision: bool | None = None,
        runtime_overrides: dict[str, Any] | None = None,
        context_hint: int | None = None,
    ) -> None:
        """Reload llama-server with current (or specified) model."""
        # Re-read models.yaml so config edits take effect without Guardian restart
        self._refresh_model_registry()
        target = model_name or self.current_model
        if target not in self.models:
            if model_name is None:
                target = self.resolve_reload_target()
            else:
                raise ValueError(f"Model '{target}' not found in configuration")
        if target not in self.models:
            raise ValueError(f"Model '{target}' not found in configuration")
        # A model owned by another engine has no llama launch: refuse before any
        # local lifecycle side effect (see _require_llama_launch_config).
        self._require_llama_launch_config(target, operation="load")
        desired_vision = self._resolve_runtime_vision_flag(target, enable_vision)
        logger.info(f"🔄 Loading model '{target}' in {'vision' if desired_vision else 'text'} mode...")
        target_config = self.build_runtime_config(
            target, enable_vision=desired_vision, context_hint=context_hint
        )
        if runtime_overrides is not None:
            if not isinstance(runtime_overrides, dict):
                raise ValueError(
                    f"runtime_overrides must be an object/dict, got {type(runtime_overrides).__name__!r}"
                )
            runtime_total_layers: int | None = None
            total_layers_value = self._resolve_runtime_value(target_config, "total_layers", enable_vision=desired_vision)
            if total_layers_value not in (None, ""):
                try:
                    runtime_total_layers = int(total_layers_value)
                except (TypeError, ValueError):
                    runtime_total_layers = None
            allowed_keys = {"context", "ngl", "tensor_split", "kv_type"}
            allowed_kv_types = {
                "f16",
                "bf16",
                "q8_0",
                "q4_0",
                "q4_1",
                "iq4_nl",
                "q5_0",
                "q5_1",
                # TurboQuant KV-cache types supported by the cuda128-laguna-tq-full
                # fork-binary (GGML_TYPE_TURBO2_0/3_0/4_0); CLI token via ggml_type_name().
                # Added STAP7 so runtime_overrides.kv_type can select turbo4 (e.g. STAP8
                # test #3 Qwen3.6+turbo4); base-config kv_type is read unvalidated anyway.
                "turbo2",
                "turbo3",
                "turbo4",
            }
            unknown_keys = set(runtime_overrides) - allowed_keys
            if unknown_keys:
                unknown_keys_list = ", ".join(sorted(repr(key) for key in unknown_keys))
                raise ValueError(
                    "runtime_overrides contains unsupported keys: "
                    f"{unknown_keys_list}. Allowed keys: context, ngl, tensor_split, kv_type"
                )
            for key in ("context", "ngl", "tensor_split", "kv_type"):
                if key not in runtime_overrides:
                    continue
                value = runtime_overrides[key]
                if key in {"context", "ngl"}:
                    if not isinstance(value, (int, str)) or isinstance(value, bool):
                        raise ValueError(
                            f"runtime_overrides.{key} must be an integer, got {type(value).__name__!r}"
                        )
                    if isinstance(value, str):
                        stripped_value = value.strip()
                        if not re.fullmatch(r"[0-9]+", stripped_value):
                            raise ValueError(
                                f"runtime_overrides.{key} string values must contain only digits, got {value!r}"
                            )
                        try:
                            int_value = int(stripped_value)
                        except ValueError:
                            raise ValueError(
                                f"runtime_overrides.{key} string values must contain only digits, got {value!r}"
                            ) from None
                    else:
                        int_value = int(value)
                    if key == "context" and int_value <= 0:
                        raise ValueError(
                            f"runtime_overrides.context must be a positive integer, got {int_value}"
                        )
                    if key == "ngl" and int_value < 0:
                        raise ValueError(
                            f"runtime_overrides.ngl must be a non-negative integer, got {int_value}"
                        )
                    if key == "ngl" and runtime_total_layers is not None and int_value > runtime_total_layers:
                        raise ValueError(
                            "runtime_overrides.ngl must not exceed the configured total_layers "
                            f"({runtime_total_layers}), got {int_value}"
                        )
                    target_config[key] = int_value
                elif key == "tensor_split" and value in (None, ""):
                    target_config.pop("tensor_split", None)
                elif key == "tensor_split":
                    tensor_split = str(value)
                    raw_split_parts = tensor_split.split(",")
                    if len(raw_split_parts) != 2:
                        raise ValueError(
                            "runtime_overrides.tensor_split must contain exactly two comma-separated values, "
                            f"got {len(raw_split_parts)} parts: {tensor_split}"
                        )
                    split_parts = [part.strip() for part in raw_split_parts]
                    if any(not part for part in split_parts):
                        raise ValueError(
                            "runtime_overrides.tensor_split must contain two non-empty comma-separated values"
                        )
                    parsed_split_parts = []
                    for raw_part in split_parts:
                        try:
                            parsed_part = float(raw_part)
                        except ValueError as exc:
                            raise ValueError("runtime_overrides.tensor_split must contain numeric values") from exc
                        if not math.isfinite(parsed_part):
                            raise ValueError(
                                "runtime_overrides.tensor_split values must be finite numbers, "
                                f"got {raw_part!r}"
                            )
                        parsed_split_parts.append(parsed_part)
                    if any(part < 0 for part in parsed_split_parts):
                        raise ValueError(
                            "runtime_overrides.tensor_split values must be non-negative"
                        )
                    split_total = sum(parsed_split_parts)
                    if split_total <= 0:
                        raise ValueError("runtime_overrides.tensor_split must have a positive total")
                    target_config["tensor_split"] = ",".join(split_parts)
                elif key == "kv_type":
                    if not isinstance(value, str):
                        raise ValueError(
                            f"runtime_overrides.kv_type must be a string, got {type(value).__name__!r}"
                        )
                    kv_type = value.strip().lower()
                    if kv_type not in allowed_kv_types:
                        allowed_values = ", ".join(sorted(allowed_kv_types))
                        raise ValueError(
                            f"runtime_overrides.kv_type must be one of: {allowed_values}; got {value!r}"
                        )
                    target_config["kv_type"] = kv_type
        logger.info(
            "Runtime config for %s [%s]: context=%s ngl=%s kv=%s split=%s mmproj=%s",
            target,
            "vision" if desired_vision else "text",
            target_config.get("context"),
            target_config.get("ngl"),
            target_config.get("kv_type"),
            target_config.get("tensor_split") or "auto",
            target_config.get("mmproj") or "none",
        )
        self._write_server_args(target_config)
        await self._stop_server()
        await self._free_gpu_memory()
        await self._start_server()
        healthy = await self._wait_for_health(target)
        if not healthy:
            crash = await self._detect_crash(
                target,
                config_snapshot=self._build_crash_config_snapshot(
                    target,
                    runtime_config=target_config,
                    vision_enabled=desired_vision,
                ),
            )
            raise ModelLoadError(
                f"Model '{target}' failed to load: {crash.error_message}",
                crash_record=crash,
            )
        self.current_model = target
        self.current_vision_enabled = desired_vision
        self.reset_vision_validation(target)
        self.is_unloaded = False
        self.last_request_time = time.time()
        self._capture_loaded_model_fingerprint(
            target,
            runtime_config=target_config,
            enable_vision=desired_vision,
            context_hint=context_hint,
        )
        logger.info(f"✅ Model '{target}' loaded and ready")

    async def _save_context(self, filename: str):
        if self._auto_save_state_path(filename) is None:
            logger.warning(
                "Refusing auto-save for unsafe slot filename %s",
                clean_log_value(filename),
            )
            return
        try:
            async with guarded_async_client(purpose="local-backend") as client:
                resp = await client.post(
                    f"{self.server_url}/slots/0?action=save",
                    json={"filename": filename},
                    timeout=30.0
                )
                if resp.status_code == 200:
                    logger.info(f"Auto-saved context to {filename}")
                    self._write_auto_save_meta(filename)
        except Exception as e:
            logger.warning(f"Failed to auto-save context: {e}")

    async def _load_context(self, filename: str):
        state_path = self._auto_save_state_path(filename)
        if state_path is None:
            logger.warning(
                "Refusing auto-restore for unsafe slot filename %s",
                clean_log_value(filename),
            )
            return
        try:
            state_path.stat()
        except FileNotFoundError:
            # No saved state (cold start, or the operator removed a stale
            # file): never send a restore request that llama-server could
            # turn into a cancelled task.
            logger.info(
                "No auto-save slot state found for %s; starting fresh",
                clean_log_value(filename),
            )
            return
        except OSError as exc:
            # Permission/IO error checking the state (Path.exists() hides
            # EACCES as False on Python 3.14): skip without sending a
            # restore request or raising.
            logger.warning(
                "Cannot check auto-save slot state %s (%s); skipping restore",
                clean_log_value(filename),
                clean_log_value(exc),
            )
            return
        stale, reason = self._auto_save_is_stale(filename)
        if stale:
            logger.warning(
                "Skipping auto-restore of stale slot state %s (%s); starting fresh",
                clean_log_value(filename),
                reason,
            )
            return
        async with guarded_async_client(purpose="local-backend") as client:
            resp = await client.post(
                f"{self.server_url}/slots/0?action=restore",
                json={"filename": filename},
                timeout=60.0
            )
            if resp.status_code == 200:
                logger.info("Auto-restored context from %s", clean_log_value(filename))
            else:
                raise Exception("Restore failed")

    # ── Auto-saved slot-state staleness guard (issue #223) ─────────────
    #
    # A saved sequence state describes the model's layer layout.  Replacing
    # a GGUF shard invalidates it, and llama-server then cancels the task
    # that tried to restore it ("Unable to restore slot: No available slot
    # state").  Every fresh instance inherited the stale auto_save_* file and
    # lost its first task.  Record a small fingerprint sidecar next to each
    # auto-save and skip the restore when the model files no longer match;
    # the stale file stays on disk (non-destructive) and the next save
    # refreshes both it and the sidecar.
    #
    # The guard only ever skips a restore.  A missing state file skips the
    # restore request entirely (info log, no exception).  Identity requires
    # the sidecar: an auto_save_* state whose model fingerprint is absent or
    # does not match the current model files is skipped.  When the model
    # configuration names model files but any of them is missing/unstat-able,
    # the identity cannot be verified and the restore is skipped (even
    # without a sidecar); when no model files are configured at all, a
    # recorded sidecar still skips (do not restore past a recorded identity)
    # and without one the short-circuit stays non-blocking.  An HTTP restore
    # failure still raises and callers tolerate it.

    @staticmethod
    def _auto_save_model_name(filename: str) -> str | None:
        prefix = "auto_save_"
        if not filename.startswith(prefix):
            return None
        model_name = filename[len(prefix):]
        return model_name or None

    @staticmethod
    def _auto_save_slot_name_is_safe(name: str) -> bool:
        """True only for one plain path component in the slots directory."""
        if not isinstance(name, str) or not name or name in {".", ".."}:
            return False
        if "/" in name or "\\" in name or "\x00" in name:
            return False
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            return False
        return os.path.basename(name) == name

    @staticmethod
    def _contained_slots_path(name: str) -> Path | None:
        """Return the normalised, contained slots path for ``name`` or None.

        Uses the same barrier shape as ``app/gateway/sessions.py`` (G1-05):
        basename whitelist, then ``os.path.realpath`` normalisation of both
        the slots directory and the candidate followed by a ``startswith``
        containment check — the normalisation + safe-access-check pair
        CodeQL's ``py/path-injection`` model recognises.  The returned path
        is the realpath inside the slots directory and is the only value the
        call sites touch; an unsafe name never builds a filesystem path.
        """
        if not ModelManager._auto_save_slot_name_is_safe(name):
            return None
        slots_dir = os.path.realpath(str(LLAMA_SLOTS_DIR))
        candidate = os.path.realpath(os.path.join(slots_dir, name))
        if not candidate.startswith(slots_dir + os.sep):
            return None
        return Path(candidate)

    @staticmethod
    def _auto_save_state_path(filename: str) -> Path | None:
        return ModelManager._contained_slots_path(filename)

    @staticmethod
    def _auto_save_meta_path(filename: str) -> Path | None:
        if not ModelManager._auto_save_slot_name_is_safe(filename):
            return None
        return ModelManager._contained_slots_path(f"{filename}.meta.json")

    @staticmethod
    def _auto_save_meta_tmp_path(filename: str) -> Path | None:
        if not ModelManager._auto_save_slot_name_is_safe(filename):
            return None
        return ModelManager._contained_slots_path(f"{filename}.meta.json.tmp")

    @staticmethod
    def _expand_model_shards(path: Path) -> list[Path] | None:
        """Return ``path`` plus its sibling multi-part GGUF shards.

        llama.cpp names multi-part weights ``<name>-<part>-of-<total>.gguf``
        and launches from shard 1; a replaced shard 2 must invalidate the
        saved state exactly like a replaced single-file model.  The expected
        paths for every part are derived from the naming convention even
        when a part is missing or unstat-able, so a missing shard is an
        incomplete identity rather than silently absent from the set.

        Returns ``None`` when the parsed total is outside
        ``1..MAX_MODEL_SHARDS`` (512): an absurd total is refused instead of
        expanding a huge path list, and the caller treats the model identity
        as incomplete.
        """
        match = _MODEL_SHARD_RE.match(path.name)
        if not match:
            return [path]
        prefix = match.group("prefix")
        total = match.group("total")
        try:
            total_parts = int(total)
        except ValueError:
            return [path]
        if total_parts <= 0 or total_parts > MAX_MODEL_SHARDS:
            logger.warning(
                "Refusing model shard expansion for %s: total %s is outside "
                "1..%d",
                clean_log_value(path.name),
                clean_log_value(total),
                MAX_MODEL_SHARDS,
            )
            return None
        part_width = len(match.group("part"))
        shards = [path]
        for part in range(1, total_parts + 1):
            shard = path.parent / f"{prefix}-{part:0{part_width}d}-of-{total}.gguf"
            if shard not in shards:
                shards.append(shard)
        return shards

    def _model_state_files(self, model_name: str) -> list[Path] | None:
        """Every file that shapes a model's sequence-state layout, or None
        when a shard expansion is refused (incomplete identity)."""
        config = self.models.get(model_name) or {}
        candidates: list[str] = []

        def collect(entry: dict[str, Any]) -> None:
            for key in ("path", "mmproj", "draft_model_path"):
                value = entry.get(key)
                if isinstance(value, str) and value.strip():
                    candidates.append(value.strip())
            shards = entry.get("shards")
            if isinstance(shards, (list, tuple)):
                for item in shards:
                    if isinstance(item, str) and item.strip():
                        candidates.append(item.strip())

        collect(config)
        engines = config.get("engines")
        if isinstance(engines, dict):
            for engine_cfg in engines.values():
                if isinstance(engine_cfg, dict):
                    collect(engine_cfg)

        files: dict[str, Path] = {}
        for candidate in candidates:
            path = Path(candidate).expanduser().resolve()
            expanded = self._expand_model_shards(path)
            if expanded is None:
                return None
            for shard in expanded:
                files.setdefault(str(shard), shard)
        return [files[key] for key in sorted(files)]

    def _model_files_identity(
        self, model_name: str
    ) -> tuple[str | None, list[dict[str, Any]], bool]:
        """Return ``(fingerprint, entries, has_configured_files)``.

        ``has_configured_files`` distinguishes "the model config names no
        model files at all" (False) from "the config names files but the
        identity cannot be verified" (True: a configured file is missing or
        unstat-able, or a shard expansion was refused).  A partial hash would
        let a replaced unstat-able shard look unchanged, so incomplete
        identity is never hashed.
        """
        files = self._model_state_files(model_name)
        if files is None:
            return None, [], True
        if not files:
            return None, [], False
        entries: list[dict[str, Any]] = []
        for path in files:
            try:
                stat = os.stat(path)
            except OSError:
                return None, [], True
            entries.append(
                {
                    "path": str(path),
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                }
            )
        entries.sort(key=lambda entry: entry["path"])
        encoded = json.dumps(entries, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), entries, True

    def _model_files_fingerprint(
        self, model_name: str
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Hash the existing model files' path + size + mtime.

        Returns ``(None, [])`` when no configured files exist or when ANY one
        of them cannot be stat-ed: a partial hash would let a replaced
        unstat-able shard look unchanged, so incomplete identity is never
        hashed.
        """
        fingerprint, entries, _ = self._model_files_identity(model_name)
        return fingerprint, entries

    @staticmethod
    def _llama_server_binary_identity() -> dict[str, Any]:
        """Identity of the llama-server binary the manager launches (issue #250).

        A sequence-state file is tied to the llama-server build that wrote it,
        so a replaced/updated binary invalidates a saved slot state even when
        the model files and launch args are unchanged.  Returns the resolved
        path plus size and mtime.  A missing/unstat-able binary is recorded as
        ``available: False`` instead of failing the capture: the identity is
        then stable across a save/restore pair that both lack it, while a
        binary appearing or disappearing later still changes the hash.
        """
        binary = Path(str(OFFICIAL_LLAMA_SERVER_BIN))
        try:
            resolved = binary.resolve()
        except OSError:
            resolved = binary
        identity: dict[str, Any] = {"path": str(resolved), "available": False}
        try:
            stat = os.stat(resolved)
        except OSError:
            return identity
        identity.update(
            {
                "available": True,
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        )
        return identity

    def _runtime_layout_identity(
        self,
        model_name: str,
        *,
        runtime_config: dict[str, Any] | None = None,
        enable_vision: bool | None = None,
        context_hint: int | None = None,
    ) -> dict[str, Any] | None:
        """Hash the effective llama-server runtime launch identity (issue #250).

        Covers the launch argv the manager builds (``_build_args_string`` is
        the single source of truth: context size, KV-cache quantisation,
        ngl, tensor split, mmproj, draft/DFlash settings, parallel slots and
        ``extra_args``), the environment overrides it emits, and the
        llama-server binary identity.  Changing any of those without touching
        a GGUF file changes the layout fingerprint and makes a saved slot
        state stale.

        Returns ``None`` when the model has no llama launch config (a
        path-less engine-owned entry) or the effective config cannot be
        built; callers then safe-skip the restore.  Never mutates launch
        behaviour: this only reads what a launch would use.
        """
        if runtime_config is None:
            try:
                runtime_config = self.build_runtime_config(
                    model_name,
                    enable_vision=enable_vision,
                    context_hint=context_hint,
                )
            except (ModelConfigError, ValueError, KeyError, TypeError, OSError):
                return None
        try:
            args_str, env_dict = self._build_args_string(runtime_config)
        except (ModelConfigError, ValueError, KeyError, TypeError, OSError):
            return None
        binary = self._llama_server_binary_identity()
        args_sha256 = hashlib.sha256(args_str.encode("utf-8")).hexdigest()
        env_sha256 = hashlib.sha256(
            json.dumps(env_dict, sort_keys=True).encode("utf-8")
        ).hexdigest()
        payload = {
            "args": args_str,
            "env": env_dict,
            "binary": binary,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return {
            "fingerprint": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            "args": args_str,
            "args_sha256": args_sha256,
            "env": env_dict,
            "env_sha256": env_sha256,
            "binary": binary,
        }

    @staticmethod
    def _sidecar_layout_component(layout: dict[str, Any]) -> dict[str, Any]:
        """Persistable subset of a layout identity for the slot-state sidecar.

        Restore only compares ``layout.fingerprint``; the raw argv/env can
        carry launch-time credentials (e.g. ``--api-key`` or a token in
        ``extra_args``/env) and must not be copied into the plaintext
        ``auto_save_<model>.meta.json`` under the slots directory.  The
        hashes and the non-secret binary identity are enough to document and
        compare the layout.  Extra fields on an older sidecar are ignored.
        """
        safe: dict[str, Any] = {
            "fingerprint": layout.get("fingerprint"),
            "args_sha256": layout.get("args_sha256"),
            "env_sha256": layout.get("env_sha256"),
        }
        binary = layout.get("binary")
        if isinstance(binary, dict):
            safe["binary"] = {
                key: binary[key]
                for key in ("path", "available", "size", "mtime_ns")
                if key in binary
            }
        return safe

    def _current_runtime_layout(self, model_name: str) -> dict[str, Any] | None:
        """Effective launch layout for ``model_name`` from the CURRENT config.

        Rebuilt now (not read from the launch capture) so a config edit made
        after the save is detected even when no relaunch recaptured.  A
        context hint captured for the active model stays part of the
        effective args; the vision mode is the manager's current flag for the
        active model (the model default otherwise).
        """
        enable_vision = (
            self.current_vision_enabled if model_name == self.current_model else None
        )
        context_hint: int | None = None
        loaded = self._loaded_model_fingerprint
        if isinstance(loaded, dict) and loaded.get("model") == model_name:
            hint = loaded.get("context_hint")
            if isinstance(hint, int) and not isinstance(hint, bool):
                context_hint = hint
        return self._runtime_layout_identity(
            model_name, enable_vision=enable_vision, context_hint=context_hint
        )

    def _capture_loaded_model_fingerprint(
        self,
        model_name: str,
        *,
        runtime_config: dict[str, Any] | None = None,
        enable_vision: bool | None = None,
        context_hint: int | None = None,
    ) -> None:
        """Snapshot the model files and runtime layout as llama-server loaded them.

        Called only at an actual launch: local ``load`` / ``switch_model``,
        and ``mark_loaded_by_caretaker`` when ``fresh_load=True`` (caretaker
        ``/ensure`` confirmed a llama launch).  It is NOT called by
        ``startup_check``, its adopt branch, or a non-fresh caretaker
        confirmation: startup observation clears ``_loaded_model_fingerprint``;
        a non-fresh confirmation retains an existing capture for the same
        model and clears one for a different model.  An already-running
        backend cannot be fingerprinted from on-disk files that may have
        changed since it loaded.

        ``_write_auto_save_meta`` records this snapshot instead of re-hashing
        the disk at save time: a shard replaced while the server runs would
        otherwise make the old-layout state look current.  A missing
        fingerprint leaves the manager with no capture; saves then write no
        sidecar, so the state is skipped at restore.

        The capture also records the effective runtime launch layout (issue
        #250): the launch args/env built from ``runtime_config`` when the
        launch had one (``switch_model``/``load``, including runtime overrides
        and a client context hint) or from the current config for a caretaker
        launch, plus the llama-server binary identity.  ``context_hint`` is
        retained so the restore-time layout rebuild reproduces the effective
        ``-c`` of the active launch.  A missing layout (path-less engine
        entry) also clears the capture: no sidecar is written and the
        restore skips.
        """
        # Capture is best-effort and must never fail a launch: a config or
        # layout-build error clears the capture (saves then write no sidecar
        # and restores safe-skip) instead of raising from switch_model before
        # post-switch verification or from load after the server is up.
        try:
            fingerprint, files = self._model_files_fingerprint(model_name)
            if fingerprint is None:
                self._loaded_model_fingerprint = None
                logger.info(
                    "No loaded model fingerprint captured for %s: model files "
                    "not found",
                    clean_log_value(model_name),
                )
                return
            layout = self._runtime_layout_identity(
                model_name,
                runtime_config=runtime_config,
                enable_vision=enable_vision,
                context_hint=context_hint,
            )
            if layout is None or not layout.get("fingerprint"):
                self._loaded_model_fingerprint = None
                logger.warning(
                    "No loaded runtime layout captured for %s: no llama launch "
                    "config to fingerprint; saves write no sidecar and "
                    "restores skip",
                    clean_log_value(model_name),
                )
                return
            self._loaded_model_fingerprint = {
                "model": model_name,
                "fingerprint": fingerprint,
                "files": files,
                "layout": layout,
                "context_hint": context_hint,
            }
        except (ModelConfigError, ValueError, KeyError, TypeError, OSError) as exc:
            self._loaded_model_fingerprint = None
            logger.warning(
                "Loaded fingerprint not captured for %s: runtime layout/config "
                "error (%s); saves write no sidecar and restores skip",
                clean_log_value(model_name),
                clean_log_value(exc),
            )

    def _write_auto_save_meta(self, filename: str) -> None:
        model_name = self._auto_save_model_name(filename)
        if model_name is None:
            return
        meta_path = self._auto_save_meta_path(filename)
        tmp_path = self._auto_save_meta_tmp_path(filename)
        if meta_path is None or tmp_path is None:
            logger.warning(
                "Refusing auto-save state metadata for unsafe slot filename %s",
                clean_log_value(filename),
            )
            return
        loaded = self._loaded_model_fingerprint
        layout = loaded.get("layout") if isinstance(loaded, dict) else None
        if (
            not isinstance(loaded, dict)
            or loaded.get("model") != model_name
            or not loaded.get("fingerprint")
            or not isinstance(layout, dict)
            or not layout.get("fingerprint")
        ):
            # No captured loaded identity for the model being saved (never
            # activated, unknown model, files were not stat-able at
            # activation, or no runtime layout could be built).  Never
            # re-hash the disk here and never write a null fingerprint/layout:
            # drop any pre-existing sidecar so the state stays sidecar-less
            # and the next restore safe-skips it.
            logger.warning(
                "Auto-save state metadata not written for %s: no captured "
                "loaded fingerprint or runtime layout for model %s; leaving the state "
                "sidecar-less so a later restore skips it",
                clean_log_value(filename),
                clean_log_value(model_name),
            )
            try:
                meta_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    "Failed to remove stale auto-save state metadata for %s: %s",
                    clean_log_value(filename),
                    clean_log_value(exc),
                )
            return
        fingerprint = loaded["fingerprint"]
        files = loaded.get("files") or []
        meta = {
            "version": AUTO_SAVE_META_VERSION,
            "model": model_name,
            "fingerprint": fingerprint,
            "files": files,
            "layout": self._sidecar_layout_component(layout),
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        try:
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(meta, sort_keys=True), encoding="utf-8")
            os.replace(tmp_path, meta_path)
        except OSError as exc:
            logger.warning(
                "Failed to record auto-save state metadata for %s: %s",
                clean_log_value(filename),
                clean_log_value(exc),
            )
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _auto_save_is_stale(self, filename: str) -> tuple[bool, str]:
        """Return ``(stale, reason)`` for an auto-saved slot state (issue #223)."""
        model_name = self._auto_save_model_name(filename)
        if model_name is None:
            return False, ""
        state_path = self._auto_save_state_path(filename)
        if state_path is None:
            return True, "unsafe slot filename"
        try:
            state_path.stat()
        except FileNotFoundError:
            # Nothing saved: no restore request should be sent at all.
            return True, "no saved state"
        except OSError as exc:
            logger.warning(
                "Cannot check auto-save slot state %s (%s); skipping restore",
                clean_log_value(filename),
                clean_log_value(exc),
            )
            return True, "saved state cannot be checked"
        meta_path = self._auto_save_meta_path(filename)
        if meta_path is None:
            return True, "unsafe slot filename"
        current_fingerprint, _, has_configured_files = self._model_files_identity(
            model_name
        )
        if current_fingerprint is None:
            if has_configured_files:
                # The config names model files, but one is absent/unstat-able
                # (or a shard expansion was refused): the identity cannot be
                # verified, so skip the restore regardless of a sidecar.
                logger.warning(
                    "Configured model file missing for %s; skipping restore",
                    clean_log_value(filename),
                )
                return True, "configured model file missing"
            # No model files are configured at all (e.g. an engine-only
            # entry): keep the deliberate non-blocking short-circuit.  A
            # recorded sidecar still proves an identity existed and may no
            # longer match, so skip rather than restore past it; without one,
            # let llama-server decide.
            try:
                meta_path.stat()
            except FileNotFoundError:
                return False, ""
            except OSError as exc:
                logger.warning(
                    "Cannot check auto-save state metadata for %s (%s); "
                    "skipping restore",
                    clean_log_value(filename),
                    clean_log_value(exc),
                )
                return True, "saved state metadata cannot be checked"
            return True, "model files cannot be verified"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return True, "no metadata for saved state"
        except (OSError, ValueError) as exc:
            logger.warning(
                "Ignoring unreadable auto-save state metadata for %s: %s",
                clean_log_value(filename),
                clean_log_value(exc),
            )
            return True, "saved state metadata is unreadable"
        if not isinstance(meta, dict):
            return True, "no metadata for saved state"
        if meta.get("model") not in (None, model_name):
            return True, "saved state metadata belongs to a different model"
        recorded = meta.get("fingerprint")
        if not recorded:
            # A sidecar without a fingerprint carries no identity; never
            # treat it as fresh.
            return True, "saved state has no fingerprint"
        if recorded != current_fingerprint:
            return True, "model files changed since the state was saved"
        if meta.get("version") != AUTO_SAVE_META_VERSION:
            return True, (
                "saved state metadata has no runtime layout (outdated version)"
            )
        recorded_layout = meta.get("layout")
        if (
            not isinstance(recorded_layout, dict)
            or not recorded_layout.get("fingerprint")
        ):
            return True, "saved state has no runtime layout"
        current_layout = self._current_runtime_layout(model_name)
        if current_layout is None or not current_layout.get("fingerprint"):
            # The model's llama launch layout cannot be rebuilt (e.g. a
            # path-less config): never restore past a recorded layout we
            # cannot compare.
            logger.warning(
                "Runtime layout cannot be verified for %s; skipping restore",
                clean_log_value(filename),
            )
            return True, "runtime layout cannot be verified"
        loaded = self._loaded_model_fingerprint
        if isinstance(loaded, dict) and loaded.get("model") == model_name:
            captured_layout = loaded.get("layout")
            if (
                not isinstance(captured_layout, dict)
                or not captured_layout.get("fingerprint")
                or captured_layout.get("fingerprint")
                != current_layout["fingerprint"]
            ):
                # The layout captured from the actual launch config (which
                # may carry launch-time overrides that build_runtime_config
                # cannot reproduce) disagrees with the rebuilt layout: the
                # live server may not run what the sidecar matched.
                return True, "runtime layout changed since the state was saved"
        if recorded_layout.get("fingerprint") != current_layout["fingerprint"]:
            return True, "runtime layout changed since the state was saved"
        return False, ""

    def _build_args_string(self, config: dict[str, Any]) -> tuple[str, dict[str, str]]:
        """Build the llama-server CLI args string + env vars from a runtime config.
        MUST be byte-identical to what _write_server_args writes to current_model.args
        and current_model.env. Single source of truth for both launch and signature.

        The ``path`` (the GGUF llama-server launches) is mandatory: an entry
        without one is served by its own engine, never by llama-server, so this
        is a typed configuration error rather than a ``KeyError`` — the 500 the
        request hotpath used to return when a remote engine activation
        succeeded and the local launch mirror then read the missing field.
        """
        path = str(config.get("path") or "").strip()
        if not path:
            raise ModelConfigError(
                "llama-server launch config has no 'path': the model entry is "
                "not llama-served (engine-owned entries carry no GGUF path)"
            )
        ctx = config.get("context", 4096)
        ngl = config.get("ngl", 99)
        kv_type = config.get("kv_type", "q4_0")
        tensor_split = config.get("tensor_split", "")
        mmproj = config.get("mmproj", "")
        extra_args = config.get("extra_args", "")
        cuda_visible_devices = config.get("cuda_visible_devices", "")
        # DFlash / speculative-decoding draft model (llama-server b2111+)
        draft_model_path = str(config.get("draft_model_path", "")).strip()
        spec_type = str(config.get("spec_type", "draft-dflash")).strip()
        spec_draft_n_max = config.get("spec_draft_n_max", 8)
        spec_draft_n_min = config.get("spec_draft_n_min", 1)
        draft_cache_type_k = str(config.get("draft_cache_type_k", "f16")).strip()
        draft_cache_type_v = str(config.get("draft_cache_type_v", "f16")).strip()

        logger.info(f"Using official llama.cpp binary: {OFFICIAL_LLAMA_SERVER_BIN}")

        # Build args string
        args_content = (
            f"-m {path} -c {ctx} -ngl {ngl} -ctk {kv_type} -ctv {kv_type} "
            f"--host 127.0.0.1 --port 11440 --slot-save-path {LLAMA_SLOTS_DIR} --load-mode none"
        )

        # Multi-GPU weight distribution (e.g. "0.55,0.45" for 2 GPUs)
        if tensor_split:
            args_content += f" --tensor-split {tensor_split}"
            logger.info(f"Tensor split: {tensor_split}")

        # Vision-language projector (required for VL/multimodal models)
        if mmproj:
            mmproj_path = Path(mmproj)
            if not mmproj_path.exists():
                logger.error(f"❌ mmproj file not found: {mmproj} — vision input will NOT work!")
            else:
                args_content += f" --mmproj {mmproj}"
                logger.info(f"🖼️  mmproj: {mmproj}")

        # DFlash / speculative-decoding draft model (llama.cpp b2111+).
        # If draft_model_path is set and exists, llama-server will use --spec-type
        # with --model-draft to draft N tokens at a time before main-model verification.
        if draft_model_path:
            draft_path = Path(draft_model_path)
            if not draft_path.exists():
                logger.warning(
                    f"⚠️  draft_model_path set but file missing: {draft_model_path} — "
                    "speculative decoding will be DISABLED"
                )
            else:
                args_content += (
                    f" --spec-type {spec_type}"
                    f" --model-draft {draft_model_path}"
                    f" --spec-draft-n-max {spec_draft_n_max}"
                    f" --spec-draft-n-min {spec_draft_n_min}"
                    f" --cache-type-k-draft {draft_cache_type_k}"
                    f" --cache-type-v-draft {draft_cache_type_v}"
                )
                logger.info(
                    f"⚡ Speculative decoding enabled: spec_type={spec_type}, "
                    f"draft={draft_path.name}, n_max={spec_draft_n_max}, n_min={spec_draft_n_min}"
                )
        elif spec_type not in ("", "none", "draft-dflash"):
            # Speculative decoding WITHOUT an external draft model: either native
            # MTP layers (draft-mtp — requires model-architecture MTP heads) or
            # n-gram lookup (ngram-simple/ngram-map-k/ngram-mod/ngram-cache — works
            # on any model, uses prompt-context lookup tables). Emit only --spec-type.
            args_content += f" --spec-type {spec_type}"
            logger.info(f"⚡ Speculative decoding enabled (no draft): spec_type={spec_type}")
        elif spec_type == "draft-dflash":
            # draft-dflash requires an external draft model; without one it cannot
            # launch — treat as a config error and emit nothing. Note: the spec_type
            # default IS "draft-dflash", so only warn when it was explicitly set
            # (an absent field just means "no speculation configured" — silent).
            if "spec_type" in config:
                logger.warning(
                    "⚠️  spec_type=draft-dflash without draft_model_path — "
                    "speculative decoding DISABLED (draft-dflash needs --model-draft)"
                )

        # Optional per-model parallel slot count (--parallel). Higher slot counts
        # pair naturally with client-hinted smaller contexts: more concurrent
        # requests fit in the freed KV VRAM. Part of args_content, so a n_slots
        # change also triggers launch-signature drift (correct: launch-param change).
        n_slots = config.get("n_slots")
        if n_slots and int(n_slots) > 1:
            args_content += f" --parallel {int(n_slots)}"
            logger.info(f"Parallel slots: {n_slots}")

        # Pass-through for any extra flags not covered above
        if extra_args:
            args_content += f" {extra_args}"
            logger.info(f"Extra args: {extra_args}")

        # Optional per-model GPU pinning for the systemd launch wrapper.
        # scripts/start_llama.sh sources current_model.env before launching llama-server.
        env_dict: dict[str, str] = {}
        cuda_visible_devices = str(cuda_visible_devices).strip()
        if cuda_visible_devices:
            env_dict["CUDA_VISIBLE_DEVICES"] = cuda_visible_devices
        return args_content, env_dict

    def _write_server_args(self, config: dict):
        """Build llama-server CLI arguments from model config and write to args file.

        Supported config keys (from models.yaml):
            path, context, ngl, kv_type, tensor_split, mmproj, extra_args,
            cuda_visible_devices, draft_model_path, spec_type,
            spec_draft_n_max, spec_draft_n_min, draft_cache_type_k, draft_cache_type_v
        """
        args_file = CURRENT_MODEL_ARGS_FILE
        env_file = CURRENT_MODEL_ENV_FILE

        args_content, env_dict = self._build_args_string(config)

        with open(args_file, "w") as f:
            f.write(args_content)

        # Optional per-model GPU pinning for the systemd launch wrapper.
        # scripts/start_llama.sh sources current_model.env before launching llama-server.
        if env_dict:
            with open(env_file, "w") as f:
                f.write(f"export CUDA_VISIBLE_DEVICES={env_dict['CUDA_VISIBLE_DEVICES']}\n")
            logger.info(f"CUDA_VISIBLE_DEVICES={env_dict['CUDA_VISIBLE_DEVICES']}")
        elif env_file.exists():
            env_file.unlink()
            logger.info("Cleared model environment file (no CUDA_VISIBLE_DEVICES override)")

    def _compute_launch_signature(
        self,
        model_name: str,
        *,
        enable_vision: bool | None,
        context_hint: int | None = None,
    ) -> dict | None:
        """Compute the launch signature for a model+vision-mode from CURRENT models.yaml.
        Returns None if the model is unknown or is not llama-served (no ``path``:
        another engine owns its launch, so there is no llama argument string to
        fingerprint). Uses build_runtime_config (so vision/text overrides and
        the client context hint resolve correctly)."""
        if model_name not in self.models:
            return None
        runtime_config = self.build_runtime_config(
            model_name, enable_vision=enable_vision, context_hint=context_hint
        )
        if not str(runtime_config.get("path") or "").strip():
            logger.info(
                "Launch signature not applicable for '%s': no llama launch path "
                "(another engine serves the model)",
                clean_log_value(model_name),
            )
            return None
        args_str, env_dict = self._build_args_string(runtime_config)
        return {
            "model": model_name,
            "vision": bool(self._resolve_runtime_vision_flag(model_name, enable_vision)),
            "args_sha256": hashlib.sha256(args_str.encode("utf-8")).hexdigest(),
            "env_sha256": hashlib.sha256(json.dumps(env_dict, sort_keys=True).encode("utf-8")).hexdigest(),
        }

    def _read_persisted_signature(self) -> dict | None:
        try:
            text = CURRENT_MODEL_SIG_FILE.read_text()
            return json.loads(text)
        except Exception:
            return None

    def _write_persisted_signature(self, sig: dict) -> None:
        try:
            CURRENT_MODEL_SIG_FILE.write_text(json.dumps(sig, sort_keys=True))
        except Exception as e:
            logger.warning(f"Failed to persist launch signature: {e}")

    def _config_drifted(
        self,
        model_name: str,
        *,
        enable_vision: bool | None,
        context_hint: int | None = None,
    ) -> bool:
        """True if the model must be reloaded to apply current models.yaml settings.
        Drift = persisted sig missing, OR model/vision differ, OR args/env hash differ.
        context_hint is folded into the computed signature, so a client-hinted
        context different from the persisted one counts as drift (triggers reload)."""
        persisted = self._read_persisted_signature()
        if not persisted:
            return True
        current = self._compute_launch_signature(
            model_name, enable_vision=enable_vision, context_hint=context_hint
        )
        if not current:
            return True
        return persisted != current

    async def _stop_server(self):
        # Use create_subprocess_exec (no shell) — the command is static, but
        # avoiding shell=True closes the injection surface if this ever gains
        # parameters sourced from config/user input.
        proc = await asyncio.create_subprocess_exec(
            "sudo", "systemctl", "stop", "llama-server",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        await proc.communicate()

    async def _start_server(self):
        proc = await asyncio.create_subprocess_exec(
            "sudo", "systemctl", "start", "llama-server",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        await proc.communicate()

    async def _wait_for_health(self, model_name: str = "") -> bool:
        """Poll llama-server health endpoint. Returns True if healthy, False if crashed.
        
        Detects crashes by monitoring systemd restart counter (NRestarts).
        If NRestarts increases, the service is crash-looping.
        """
        initial_restarts = await self._get_restart_count()
        max_crash_restarts = 3  # If service restarts 3+ times, it's definitely broken

        for i in range(120):  # 120 seconds timeout for large models
            try:
                async with guarded_async_client(purpose="local-backend") as client:
                    resp = await client.get(f"{self.server_url}/health", timeout=5.0)
                    if resp.status_code == 200:
                        logger.info(f"✅ Server healthy after {i}s (model: {model_name})")
                        return True
            except Exception:
                pass

            # Every 5 seconds, check if the service is crash-looping
            if i > 3 and i % 5 == 0:
                current_restarts = await self._get_restart_count()
                restart_delta = current_restarts - initial_restarts
                if restart_delta >= max_crash_restarts:
                    logger.error(
                        f"❌ llama-server crash-looping ({restart_delta} restarts) "
                        f"while loading '{model_name}'"
                    )
                    return False

                # Also check if service entered failed state (Restart=on-failure with limit)
                if await self._is_service_failed():
                    logger.error(f"❌ llama-server service failed while loading '{model_name}'")
                    return False

            await asyncio.sleep(1)

        logger.error(f"❌ Server health timeout after 120s for '{model_name}'")
        return False

    async def _get_restart_count(self) -> int:
        """Get the NRestarts counter from systemd for llama-server."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "show", "llama-server", "--property=NRestarts", "--no-pager",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            # Output like: NRestarts=16
            val = stdout.decode().strip().split("=")[-1]
            return int(val)
        except Exception:
            return 0

    async def _is_service_failed(self) -> bool:
        """Check if the llama-server systemd service is in a failed state."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "is-failed", "llama-server",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            return stdout.decode().strip() == "failed"
        except Exception:
            return False

    async def _detect_crash(self, model_name: str, config_snapshot: dict[str, Any] | None = None) -> CrashRecord:
        """Extract error details from journalctl and record the crash."""
        error_msg = await self._get_crash_error()
        config_snap = copy.deepcopy(config_snapshot) if config_snapshot is not None else self.models.get(model_name, {}).copy()

        crash = CrashRecord(
            timestamp=datetime.now().isoformat(),
            model=model_name,
            error_message=error_msg,
            exit_code=await self._get_service_exit_code(),
            config_snapshot=config_snap,
        )

        self.record_crash(crash)

        runtime_mode = config_snap.get("runtime_mode") if isinstance(config_snap, dict) else None
        effective = config_snap.get("effective_runtime_config") if isinstance(config_snap, dict) else None
        logger.error(
            "💥 Crash recorded: model=%s runtime_mode=%s effective_runtime=%s error=%s",
            model_name,
            runtime_mode or "unknown",
            effective or {},
            error_msg,
        )

        # Stop the service to prevent restart loops
        await self._stop_server()

        return crash

    async def _get_crash_error(self) -> str:
        """Extract the relevant error lines from journalctl for the last llama-server run."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "journalctl", "-u", "llama-server", "-n", "120", "--no-pager", "-o", "cat",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            lines = stdout.decode().strip().splitlines()
            return self._extract_crash_error_from_lines(lines)
        except Exception as e:
            return f"Failed to read crash logs: {e}"

    @staticmethod
    def _extract_crash_error_from_lines(lines: list[str]) -> str:
        """Summarize the most relevant llama-server crash lines from recent logs."""
        error_keywords = [
            "cudamalloc failed",
            "cuda error",
            "out of memory",
            "failed to load model",
            "failed to allocate",
            "failed to fit params to free device memory",
            "cannot meet free memory targets",
            "failed to initialize the context",
            "failed to allocate compute pp buffers",
            "error loading model",
            "unknown model architecture",
            "alloc_tensor_range: failed",
            "graph_reserve: failed",
            "segmentation fault",
            "core dumped",
            "exiting due to",
        ]

        error_lines: list[str] = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            lower = line.lower()
            if any(keyword in lower for keyword in error_keywords):
                if not error_lines or error_lines[-1] != line:
                    error_lines.append(line)

        if error_lines:
            return " | ".join(error_lines[-6:])
        return "Unknown error (no recognizable error pattern in logs)"

    async def _get_service_exit_code(self) -> int | None:
        """Get the exit code of the last llama-server run."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "show", "llama-server", "--property=ExecMainStatus", "--no-pager",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            # Output like: ExecMainStatus=1
            val = stdout.decode().strip().split("=")[-1]
            return int(val)
        except Exception:
            return None

    def record_crash(self, crash: CrashRecord) -> CrashRecord:
        """Append ``crash`` to the bounded history and make it the last crash.

        The single choke point for crash records: Guardian's own load/switch
        detection (``_detect_crash``) and a caretaker-reported backend death
        (``app/gateway/backend_death.py``, issue #34) share one history, one
        ``MAX_CRASH_HISTORY`` bound and one ``last_crash`` pointer, so
        ``/api/crashes`` stays complete without a second store.
        """
        self.last_crash = crash
        self.crash_history.append(crash)
        if len(self.crash_history) > MAX_CRASH_HISTORY:
            self.crash_history = self.crash_history[-MAX_CRASH_HISTORY:]
        return crash

    @property
    def last_reported_death(self) -> CrashRecord | None:
        """Newest crash whose origin is a caretaker-reported backend death.

        ``None`` when every record came from a load failure — the pre-#34
        behaviour, and the reason an absent death signal changes nothing.
        """
        for crash in reversed(self.crash_history):
            if crash.origin == CRASH_ORIGIN_REPORTED_DEATH:
                return crash
        return None

    def get_crash_history(self) -> list[dict]:
        """Return crash history as a list of dicts (for API responses)."""
        return [c.to_dict() for c in self.crash_history]

manager = ModelManager()
