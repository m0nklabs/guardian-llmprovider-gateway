"""F5 gateway-wiring (tranche 2): remote-first lifecycle execution for the
request hotpath.

The gateway no longer spawns llama-server itself on the happy path; the
request-path lifecycle calls (auto-reload, auto-switch, connect-error
recovery) go to the caretaker daemon via ``POST /ensure`` first.  Only when
the caretaker is not configured or is unreachable does the gateway fall back
to its own ``ModelManager`` spawn/switch (the pre-F5 behaviour), so a
caretaker outage never takes local inference down if the backend can be
(started) from the gateway.

Decision logic:

- ``CaretakerClient`` built and reachable → ``POST /ensure``; on 200 the
  manager state is mirrored via ``mark_loaded_by_caretaker`` and the result is
  ``"remote"``.
- ACTIVATION DEADLINE (#192): the ensure (and, when a start conflict licenses
  it, the swap that follows) is one bounded WAIT, not a probe.  Caretaker holds
  ``/<engine>/ensure`` open until the engine is ready — measured cold starts
  here are 50 s (loop profile) and ~64 s (MTP profile) — so it is measured
  against ``caretaker.activation_deadline_seconds`` (180 s default) and never
  against the 5 s control timeout.  The request waits; there is no
  client-visible retry loop.  When the deadline passes the raise is
  :class:`ModelActivationTimeout`, typed and naming the measured elapsed time,
  so the 503 it becomes carries a diagnosis.  A typed refusal (crash, VRAM
  limit, start conflict, wrong engine) is not slowed down by this: ``wait_for``
  re-raises it the moment it arrives.
- SWITCHES (``pre_switch_save=True``) restore the target's session context
  only when the daemon reports ``fresh_load`` (observed via
  ``CaretakerClient.supports_fresh_load``, re-validated on every /ensure
  response).  Until the field ships, remote switches run WITHOUT context
  restore and log a loud warning; the pre-save is gated on the same
  capability so no wasteful slot-save/ps-scan runs.  The switch itself stays
  remote-first: a local-lifecycle switch while the daemon is alive would
  race a second controller on the backend (see the unreachable branch), so
  the local lifecycle is only ever used when the daemon is confirmed
  down/absent.  Reload sites (no ``pre_switch_save``) always go remote-first.
- ``CaretakerUnavailable`` (transport/timeout/auth) → a single re-probe of
  ``/ensure`` happens first (a live daemon mid-switch would otherwise race a
  local spawn — two controllers on the same backend).  A read/write timeout
  means the daemon accepted the connection (alive): a second one fails closed
  UNLESS the backend now serves the requested model — the adoption probe polls
  a bounded ~60s window (a cold load can outlast the client timeout and pre-F5
  ``load()``/``switch_model()`` waited for backend health, so a single probe
  right after ~2× the client timeout would 503 most cold switches; the
  in-flight /ensure is the only controller, so adopting the confirmed load is
  safe).  Connection-refused/DNS/ConnectTimeout mean the daemon may be gone:
  the backend may still be healthy (daemon died but llama-server survived) —
  if so, adopt the loaded state without spawning.  A hard connection-refused
  with a healthy backend is the one case that preserves the pre-F5
  auto-switch: nothing listening on the management port is the strongest
  evidence the daemon process is gone, so after a short bounded re-bind poll
  (15× 1s — a restarting daemon's port can stay closed for RestartSec +
  startup; skipped entirely when the daemon has never been observed up in
  this process lifetime, since it then cannot be "restarting") the local
  lifecycle runs — unless any poll attempt finds the daemon re-bound and rejecting (status_code) or re-bound and busy
  (read/write timeout), which fail closed like every other live-daemon case.
  Transport errors where a connection WAS established (``ReadError``/
  ``WriteError`` resets, ``RemoteProtocolError``, ``PoolTimeout``) mean the
  daemon accepted a connection — it is alive (or was when it dropped us) and
  still owns the backend, even when the backend health probe fails; those
  fail closed too.  Only a hard refused/ConnectTimeout reaches the local
  lifecycle with the backend down.  If the backend is ALIVE but not serving
  the requested model (or serves it without the requested vision config),
  the local lifecycle would race a second controller → fail closed.  Only
  when the backend is confirmed DOWN does the original local lifecycle
  (``local_fallback``) run — safe, because with the daemon down nothing else
  owns the backend port.
- Vision integrity: whenever state is mirrored to the gateway manager
  (``mark_loaded_by_caretaker``) — on the success path or on adoption — and
  the request needs vision, the LIVE process must confirm mmproj via
  ``current_runtime_uses_mmproj`` (the daemon writes the args file it launches
  with, same path the gateway reads).  Stamping ``current_vision_enabled=True``
  on a text-only process would forward image requests to a backend that cannot
  serve them; both paths fail closed instead.
- Any other ``CaretakerError`` (model not found, VRAM limit, load failed,
  invalid request) → mapped to the same error types the hotpath callers
  already handle (``ModelLoadError`` / ``ValueError``), so crash recording
  (the daemon's ``crash_details`` become the raised ``crash_record``) and the
  503 paths keep working unchanged.
- ENGINE SWAP (two catalogue entries sharing one exclusive engine): the engine
  surface refuses a start while it is warm with another profile
  (``strata_start_conflict``, whose documented repair is "release, then
  ensure"). That ONE refusal — recognised by its code, never by its status —
  is answered with a bounded swap: release the warm engine, then retry the
  ensure exactly once (``EngineSwapError``, naming the failed stage, on either
  failure). Every other rejection keeps the typed no-destructive-action
  behaviour above. Swaps are serialised per engine: a request that is past its
  own conflict while another swap is in flight re-ensures into what that swap
  started instead of releasing a second time.
- Client ``None`` (no caretaker configured) → ``local_fallback`` directly —
  exact pre-F5 behaviour.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.config_loader import load_caretaker_runtime_config
from app.engine.manager import CrashRecord, ModelLoadError
from app.gateway import engine_routing
from app.gateway.caretaker_client import (
    CaretakerEngineStartConflict,
    CaretakerError,
    CaretakerInvalidRequest,
    CaretakerModelLoadFailed,
    CaretakerModelNotFound,
    CaretakerStartTimedOut,
    CaretakerUnavailable,
    CaretakerVramExceeded,
    activation_deadline_seconds,
)
from app.log_safety import clean_log_value

logger = logging.getLogger("Guardian")

# Injected by server.init(); None = no caretaker configured (legacy behaviour).
_caretaker_client = None  # CaretakerClient | None
_model_manager = None  # ModelManager | None


class EngineSwapError(ModelLoadError):
    """A bounded engine swap failed, at a named stage.

    Raised instead of a silent success or a half-swapped engine reported as
    healthy.  ``stage`` is ``"release"`` (the warm engine did not unload, so the
    swap never started the requested model) or ``"ensure"`` (it unloaded, but the
    requested model did not come up).  ``released`` names the profile the release
    actually freed, or ``None`` when none was released (or the daemon could not
    name it).

    A :class:`ModelLoadError` subclass on purpose: every existing hotpath handler
    (crash recording, the ``503 model_switch_failed`` mapping) keeps working
    untouched, while the stage and the two model names stay available to a
    caller and to the log evidence.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        engine: str | None,
        model: str,
        released: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.engine = engine
        self.model = model
        self.released = released


class ModelActivationTimeout(ModelLoadError):
    """The engine did not become ready inside the activation deadline.

    The one case where waiting is the wrong answer: the request held for the
    whole budget (``caretaker.activation_deadline_seconds``) and the engine is
    still not ready.  It says so — the model, the engine, the route that was
    called, the deadline that bounded it and the MEASURED elapsed seconds — so
    the client's 503 carries a diagnosis instead of a bare "did not load".

    A :class:`ModelLoadError` subclass on purpose: every existing hotpath handler
    (``except ModelLoadError`` → the ``503 model_switch_failed`` detail, crash
    recording) keeps working untouched, while the condition stays distinguishable
    from a load that failed, a refusal and an unreachable daemon.
    """

    def __init__(
        self,
        *,
        model: str,
        engine: str | None,
        route: str,
        deadline_seconds: float,
        elapsed_seconds: float,
    ) -> None:
        engine_name = engine or "llama"
        super().__init__(
            f"Engine '{engine_name}' did not become ready in time for model "
            f"'{model}': waited {elapsed_seconds:.1f}s of a "
            f"{deadline_seconds:.1f}s activation deadline on caretaker {route}"
        )
        self.model = model
        self.engine = engine
        self.route = route
        self.deadline_seconds = deadline_seconds
        self.elapsed_seconds = elapsed_seconds


class ModelStartTimeout(ModelLoadError):
    """Caretaker's own wake budget expired before the engine became ready.

    Distinct from :class:`ModelActivationTimeout` (Guardian's activation
    deadline expired): here the daemon itself stopped waiting and answered with
    a flat code from :data:`~app.gateway.caretaker_client.WAKE_TIMEOUT_CODES`
    (``strata_wake_timeout`` / ``model_wake_timeout``).  Caretaker stops the
    unready start before answering, so any retry is a fresh activation; the
    message says the start timed out — never that the model "failed to load"
    (guardian#226).

    A :class:`ModelLoadError` subclass on purpose: every existing hotpath handler
    (``except ModelLoadError`` → the ``503`` detail, crash recording) keeps
    working untouched, while the condition stays distinguishable from a load
    that actually failed.
    """

    def __init__(
        self,
        message: str,
        *,
        model: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.model = model
        self.code = code


# ── engine-swap bookkeeping ──────────────────────────────────────────
#
# One swap at a time PER ENGINE.  A dedicated lock rather than the caller's
# model-switch lock, because the resource being serialised is the engine's single
# warm slot: two interleaved release/ensure pairs would unload the model the other
# request just started (and, for the same target, pay a second ~24 GiB load).
# Keyed per engine so a Strata swap cannot block a llama reload.
_swap_locks: dict[str, asyncio.Lock] = {}

# Swap-generation per engine: advanced on EVERY exit of a swap attempt (success,
# typed failure, unexpected exception, cancellation — see ``_swap_engine``).  A
# request that detected its conflict BEFORE a swap attempt ended re-ensures
# instead of releasing again: the attempt may have released the engine, so the
# conflict evidence is stale, and a release there would unload an engine another
# request is serving or starting.  The counter is read before the first ensure
# (the fail-SAFE side: the worst case is a spurious typed failure, never an
# unloading of a serving engine).  It carries no other meaning — in particular it
# is not a "model is loaded"/"engine is up" flag, and there is deliberately only
# one of these per engine.
_swap_generations: dict[str, int] = {}


def _swap_key(engine: str | None) -> str:
    """The per-engine key of the swap bookkeeping (``None`` is llama)."""
    return engine or engine_routing.DEFAULT_ENGINE


def _swap_lock(engine: str | None) -> asyncio.Lock:
    """The lock serialising swaps of ``engine`` (created on first use)."""
    key = _swap_key(engine)
    lock = _swap_locks.get(key)
    if lock is None:
        lock = _swap_locks[key] = asyncio.Lock()
    return lock


def _released_model_name(result: object) -> str | None:
    """The profile a successful release reports it freed, when it can name one.

    Caretaker's ``POST /<engine>/release`` answers with its ``_snapshot(up=False)``
    body, whose ``model`` names the profile behind the engine it stopped (``null``
    when it cannot prove one — an override profile, or an engine it adopted).
    Reporting the daemon's own answer keeps the swap log measured instead of
    guessed.
    """
    if not isinstance(result, dict):
        return None
    name = result.get("model")
    return name.strip() if isinstance(name, str) and name.strip() else None


def _swap_failure(
    *,
    stage: str,
    model: str,
    engine: str | None,
    released: str | None,
    cause: Exception,
    joined: bool = False,
) -> EngineSwapError:
    """Build the typed, stage-naming error of a failed swap."""
    engine_name = _swap_key(engine)
    if stage == "release":
        state = "the warm engine could not be unloaded"
    elif joined:
        state = (
            "a concurrent swap settled the engine, but the requested model "
            "still cannot be started"
        )
    elif released is None:
        state = "the engine was released, but the requested model did not come up"
    else:
        state = f"'{released}' was released, but the requested model did not come up"
    return EngineSwapError(
        f"Engine swap for '{model}' on engine '{engine_name}' failed at the "
        f"{stage} stage: {state} ({cause})",
        stage=stage,
        engine=engine_name,
        model=model,
        released=released,
    )


# True once the caretaker daemon has answered ANY control-API call (success
# or rejection) in this process lifetime.  The refused re-bind poll exists to
# avoid racing a daemon that is merely RESTARTING (systemd Restart=always);
# a daemon that has never been observed up cannot be "restarting" from this
# process's point of view (roll-out / not yet deployed), so skipping the poll
# there just saves ~15s of lock-hold per local-fallback switch instead of
# protecting anything.  Once the daemon is ever observed, the full poll stays.
_ever_reached_caretaker = False

# Bounded adoption-poll window in seconds.  The poll runs under the caller's
# model-switch lock (auto-reload/auto-switch hold it for the whole ensure), so
# the bound must stay tight — but pre-F5 load()/switch_model() waited on
# backend health WITHOUT any cap, so a too-short bound would 503 cold loads
# (the in-flight /ensure is the only controller; the daemon is healthy and
# mid-load).  120 covers the documented 10-30s cold-load range, the ~10s the
# two /ensure attempts already consumed, and the deployment's largest models
# (homelab-class GGUFs can exceed 60s on a cold start); the poll is bounded
# and exits as soon as the backend confirms, so the window only costs lock
# time while a cold load is genuinely in flight.  Configurable via settings
# once the runtime is wired to global.settings.yaml; tests patch asyncio.sleep.
_ADOPT_POLL_SECONDS = 120


def _adopt_poll_window() -> float:
    """Return the adoption-poll window from config (hot-reloadable).

    Falls back to the module constant when the config loader is unavailable
    (unit tests patch the runtime in isolation) or the section is missing.
    Reading LIVE config keeps ``POST /api/config/reload`` effective without a
    restart (F5 follow-up: the window-shift cycle ends here).
    """
    try:
        from app.config_loader import load_caretaker_runtime_config

        return float(load_caretaker_runtime_config()["adopt_poll_seconds"])
    except Exception:  # noqa: BLE001 — defensive: config must not break ensure
        return float(_ADOPT_POLL_SECONDS)


def init(*, model_manager, caretaker_client) -> None:
    """Bind the runtime dependencies (mirrors the Phase-5 init() pattern)."""
    global _caretaker_client, _model_manager
    _caretaker_client = caretaker_client
    _model_manager = model_manager


def _activation_engine(model: str) -> str | None:
    """The catalogue engine of an activation target whose caller named none.

    The request hotpath passes its own SINGLE resolution (an explicit
    ``@engine`` suffix, else the catalogue's ``default_engine``) down to
    :func:`ensure_backend`. Callers that only know the model name — the Ollama
    bridge, the cloud vision fallback — get the catalogue default here, from
    the same resolver, so a strata-only model never lands on caretaker's llama
    ``/ensure`` (which refuses it with a typed 409).

    A client-facing **alias** is a valid target too (caretaker resolves it
    against its own alias map), but the engine declaration lives on the
    CANONICAL entry: resolve first — exactly like the post-ensure identity
    comparison does — or an alias of a strata model would fall back to llama's
    ``/ensure`` and get the same 409.

    ``None`` means "no engine routing for this target": the historical llama
    model, or an installation without ``engine_urls``.
    """
    if _model_manager is None:
        return None
    name = model
    try:
        name = _model_manager.resolve_model(model)
    except ValueError:
        name = model
    return engine_routing.resolved_engine(
        engine_routing.catalog_entry(_model_manager, name),
        engine_routing.configured_engine_urls(),
    )


def _llama_engine(engine: str | None) -> bool:
    """True when ``engine`` is llama's — the backend the local adopt-poll probes.

    ``None`` is the historical llama model (or engine routing switched off), so
    both keep the pre-existing adoption behaviour unchanged.
    """
    return engine in (None, engine_routing.DEFAULT_ENGINE)


async def _backend_now_serving(
    model: str,
    *,
    enable_vision: bool | None,
    context_hint: int | None,
) -> dict | None:
    """Return a synthetic /ensure success if the backend now serves ``model``.

    Used when the daemon's in-flight /ensure outlived our re-probe timeouts (a
    cold large-model load can take 10-30s while the client timeout is seconds):
    adoption only mirrors state the live process already reports — no spawn,
    no args-file write, no second controller — so the daemon stays the sole
    controller.  ``None`` when the backend does not serve the requested model
    or is not healthy, and when the gateway already believes the requested
    model is current but its launch config drifts from what this request needs
    (a genuine same-model config change worth failing on; during a switch to a
    DIFFERENT model the persisted signature is stale by construction, so the
    live GGUF identity + health are the validations that count).  The vision
    guard runs in the common success path that consumes this dict.
    """
    mgr = _model_manager
    if mgr is None:
        return None
    if not await mgr.backend_serves_model(model):
        return None
    if not await mgr.backend_health_ok():
        return None
    # The persisted launch signature is stale BY CONSTRUCTION while a
    # timed-out switch to a different model is in flight: the gateway only
    # rewrites it via mark_loaded_by_caretaker, which runs after a successful
    # /ensure response or an adoption.  Comparing the requested signature
    # against the persisted one during an A->B switch would therefore always
    # report "drift" (persisted still describes A), adoption would be refused
    # even after the daemon finishes loading B, and the poll would burn the
    # full _ADOPT_POLL_SECONDS window before failing closed — a spurious 503
    # on exactly the cold switch the poll exists to rescue (pre-F5
    # switch_model waited for backend health and succeeded).  The live GGUF
    # identity (backend_serves_model) and backend_health_ok checks above
    # already validate the running process.
    #
    # Drift only means a real config change worth failing on when the gateway
    # ALREADY believes the requested model is current AND the request carries
    # no parameter delta: then the persisted signature describes the same
    # model+launch the backend serves, and a mismatch (settings edited in
    # models.yaml) means the running process does not match what this request
    # needs.  A request WITH a parameter delta (enable_vision/context_hint
    # different from the persisted launch) is exactly a same-model switch in
    # flight — the persisted sig is stale by construction until the daemon's
    # reload completes and mark_loaded_by_caretaker rewrites it — so drift is
    # expected there and must not block adoption: the live GGUF identity +
    # backend health (plus the vision mmproj guard on the success path)
    # validate the running process.
    if (
        mgr.current_model == model
        and enable_vision is None
        and context_hint is None
        and mgr._config_drifted(
            model, enable_vision=enable_vision, context_hint=context_hint
        )
    ):
        return None
    return {"loaded_model": model}


async def _await_backend_serving(
    model: str,
    *,
    enable_vision: bool | None,
    context_hint: int | None,
) -> dict | None:
    """Poll a bounded window for the backend to confirm it serves ``model``.

    A cold model load can outlast the client timeout more than once; the
    daemon's in-flight /ensure is the only controller.  Pre-F5
    load()/switch_model() waited for backend health, so fail-closing on a
    single probe would still 503 most cold switches — the probe runs right
    after ~2× the client timeout (10s at the 5s default), while a 10-30s load
    is barely started.  Poll once per second up to the bounded
    ``_ADOPT_POLL_SECONDS`` window (wall-clock deadline, not just iteration
    count: a hung backend that never answers the health probe stretches each
    iteration to the probe's ~5s timeout, so the deadline keeps the lock-hold
    at ~``_ADOPT_POLL_SECONDS`` seconds instead of multiplying it); ``None``
    if the load never confirms.
    Each probe is local and cheap (no daemon round-trip), and the loop exits
    as soon as the backend confirms — a healthy loading daemon only costs the
    lock-hold time a cold switch inherently needs.

    A HEALTHY backend that does not serve the requested model is NOT a
    determined outcome: the daemon's switch is stop→start (stop old
    llama-server, free GPU, start new), so while a model is actually loading
    the backend is DOWN — but the pre-stop phases (VRAM acquire, context
    auto-save) and the post-switch window between two /ensure requests from
    concurrent clients can leave a HEALTHY backend serving the OLD model for
    several seconds or longer while our /ensure is next in line (the daemon
    serializes switches through its event loop).  Bailing out after a short
    grace would fail a legitimate cold switch that completes moments later —
    exactly the switches this adoption poll exists to protect (pre-F5 waited
    without a cap; the bounded _ADOPT_POLL_SECONDS window is strictly
    better).  Poll the full window: the outcome is either our model appears
    (adopt — the daemon got the switch there) or the window elapses and it
    failed closed (the daemon serves a different model the whole time —
    confirmed by the earlier two /ensure timeouts that the daemon was busy).
    """
    # Read the window once per poll so the deadline and the iteration cap use
    # the SAME value even if a config reload lands mid-poll.
    window = int(_adopt_poll_window())
    deadline = time.monotonic() + window
    for _ in range(window):
        await asyncio.sleep(1.0)
        adopted = await _backend_now_serving(
            model,
            enable_vision=enable_vision,
            context_hint=context_hint,
        )
        if adopted is not None:
            return adopted
        # Keep polling for the FULL bounded window even when the backend is
        # healthy and serves a different model: the daemon's pre-stop phases
        # (VRAM acquire, context auto-save) and the serialization of
        # concurrent /ensure requests leave a healthy old-model backend while
        # our switch is still on its way.  A short grace would turn a
        # legitimate cold switch that completes moments later into a spurious
        # 503 — pre-F5 waited without a cap, so the bounded window is the
        # safe, strictly-better behavior.
        # The loop is ALSO wall-clock bounded: a hung backend that accepts
        # connections but never answers the health probe stretches each
        # iteration to the probe's ~5s timeout (plus the 1s sleep), which
        # would otherwise turn the 120-iteration bound into ~12 minutes of
        # lock-hold instead of the promised ~120s.  The iteration cap stays
        # as a hard safety net; the deadline is what bounds the real cost.
        if time.monotonic() >= deadline:
            break
    return None


def _map_caretaker_error(exc: CaretakerError) -> Exception:
    """Map a caretaker error to the error type the hotpath callers handle.

    ``CaretakerModelNotFound``/``CaretakerVramExceeded``/``CaretakerModelLoadFailed``
    become ``ModelLoadError`` (the daemon's ``crash_details`` — its
    ``CrashRecord.to_dict()`` — become the raised ``crash_record`` so the
    hotpath crash recording keeps working unchanged); ``CaretakerStartTimedOut``
    becomes :class:`ModelStartTimeout` (a start timeout, never a failed load);
    ``CaretakerInvalidRequest`` becomes ``ValueError``; anything else fails
    closed into ``ModelLoadError``.
    """
    if isinstance(exc, CaretakerModelNotFound):
        return ModelLoadError(str(exc))
    if isinstance(exc, CaretakerVramExceeded):
        return ModelLoadError(str(exc))
    if isinstance(exc, CaretakerStartTimedOut):
        return ModelStartTimeout(str(exc), model=exc.model, code=exc.code)
    if isinstance(exc, CaretakerModelLoadFailed):
        crash_record = None
        details = exc.crash_details
        if isinstance(details, dict):
            try:
                crash_record = CrashRecord(
                    timestamp=details.get("timestamp", ""),
                    model=details.get("model", getattr(exc, "model", "")),
                    error_message=details.get("error_message", str(exc)),
                    exit_code=details.get("exit_code"),
                    config_snapshot=details.get("config_snapshot"),
                )
            except Exception:  # noqa: BLE001 — telemetry mapping must never break the error path
                crash_record = None
        return ModelLoadError(str(exc), crash_record=crash_record)
    if isinstance(exc, CaretakerInvalidRequest):
        return ValueError(str(exc))
    logger.error("F5: caretaker ensure failed unexpectedly: %s", exc)
    return ModelLoadError(str(exc))


def _reported_model(result: dict[str, Any], route: str) -> str | None:
    """The model caretaker says it loaded, or ``None`` when it cannot prove one.

    Adoption is keyed by THIS, never by the model the caller requested: caching B's
    answer under A is how a retargeted or rejected ensure would hand another model's
    mode to the routing path. ``None`` means caretaker adopted an engine it cannot
    attribute, and then nothing is adopted at all.
    """
    if "loaded_model" in result:
        # Present wins even when it is null: that is an explicit "nothing loaded", and
        # the identity handling in `_complete_remote` reads it the same way. Falling
        # through to ``model`` here would let the two paths disagree about one response
        # and cache an answer the identity check treats as unattributed.
        reported = result["loaded_model"]
    elif route != "/ensure":
        # caretaker's engine surfaces report the catalog model they STARTED in ``model``
        # (llama's ``/ensure`` contract is ``loaded_model``).
        reported = result.get("model")
    else:
        reported = None
    return reported if isinstance(reported, str) else None


async def _complete_remote(
    model: str,
    result: dict,
    *,
    enable_vision: bool | None,
    context_hint: int | None,
    pre_switch_save: bool,
    engine: str | None = None,
) -> str:
    """Finalize a SUCCESSFUL remote ensure: verify the response names the
    requested model, guard vision integrity, mirror the loaded state and
    return ``"remote"``.

    Shared by the primary path and the bounded re-probe after a refused
    connection (restart window), so both run identical validation.

    ``engine`` is the resolved engine of ``model``. The identity field differs
    per caretaker surface: llama's ``/ensure`` reports ``loaded_model``, an
    engine surface (``/strata/ensure``) reports the catalog ``model`` it serves
    and reports ``None`` for an engine this caretaker ADOPTED (its launch
    configuration is not knowable — caretaker's ``profile_source: "unknown"``).
    """
    # The caretaker response names the model it actually loaded.  Without a
    # truthful loaded_model the gateway cannot tell whether the backend now
    # serves the requested model — never claim success from an unknown
    # caretaker state.  The same holds when the caretaker resolved the request
    # to a different model (caretaker-side alias/fallback/partial load): do
    # NOT adopt the requested model's loaded state, the backend would desync
    # from gateway state.
    #
    # NOTE: fail CLOSED here (ModelLoadError), not local_fallback().  The
    # local lifecycle safety rationale ("nothing else owns the backend port")
    # only holds when the caretaker is DOWN.  Here the daemon is alive and
    # owns the backend — running gateway load()/switch_model() against an
    # already-running instance would be a no-op that still flips current_model
    # to the requested model while the backend actually serves the caretaker's
    # different model: the exact desync we are preventing.  The hotpath maps
    # ModelLoadError to its existing crash/503 handling.
    route = engine_routing.caretaker_ensure_path(engine)
    result = result if isinstance(result, dict) else {}
    # Adopt the typed answer the moment it arrives, keyed by the model the daemon says it
    # loaded -- NOT by the one this call requested. Caching B's answer under A is how a
    # retargeted or rejected ensure would report another model's mode to the routing path.
    # ``None`` means caretaker cannot prove the identity (an adopted engine), and then
    # nothing is adopted at all. Presence of a key is the signal, so a reported
    # `launched_context: null` ("nothing loaded") is believed, while an omitted key leaves
    # the local args probe in charge (#216).
    try:
        _model_manager.adopt_daemon_state(result, model=_reported_model(result, route))
    except Exception:  # noqa: BLE001 - adoption must never break an ensure
        logger.debug("could not adopt daemon state from %s", route, exc_info=True)
    identity_known = True
    if "loaded_model" in result:
        loaded = result["loaded_model"]
    elif route != "/ensure" and "model" in result:
        # caretaker's engine surfaces report the catalog model they STARTED in
        # ``model`` (llama's ``/ensure`` contract is ``loaded_model``).
        loaded = result.get("model")
        if loaded is None:
            # The engine was ADOPTED (started by hand, or before a caretaker
            # restart), so caretaker cannot prove its launch configuration:
            # it reports ``model: null`` with ``profile_source: "unknown"``.
            # "Unknown" is not the incident's "a DIFFERENT model was reported":
            # failing closed here would 503 every request against an engine
            # caretaker legitimately adopted — the availability bug this route
            # fixes — so warn loudly, skip the comparison, and let the engine's
            # own answer to the forwarded request decide.  This mirrors the
            # established probe-blindness rule (verify_requested_model_served):
            # a mismatch is only ever acted on as POSITIVE evidence.
            logger.warning(
                "F5: caretaker %s adopted the %s engine — its model identity "
                "is unknown; forwarding '%s' to the engine's own model check",
                route,
                clean_log_value(engine),
                clean_log_value(model),
            )
            identity_known = False
            loaded = None
    else:
        logger.warning(
            "F5: caretaker %s response did not name the model it serves — "
            "failing closed to avoid a second controller on the backend",
            route,
        )
        raise ModelLoadError(
            f"Caretaker {route} succeeded but did not report the loaded model"
        )
    if identity_known:
        # Canonicalize BOTH sides through the gateway's resolver before
        # comparing: the caretaker may report the canonical name for an alias we
        # sent (or vice versa), and a raw string compare would turn a legitimate
        # alias-load into a false ModelLoadError/503 on every such request.
        # Unknown names on either side fall back to the raw string (the equality
        # then fails closed, which is correct).
        # The id we SEND carries the engine suffix (so caretaker resolves the right
        # variant), and an identity-reporting surface may echo it back verbatim. Strip
        # it before comparing: the engine is already proven by the route that served the
        # call, and comparing "model@engine" against "model" would fail a load that
        # succeeded exactly as asked.
        resolved_loaded = _canonical_model_id(loaded)
        resolved_requested = _canonical_model_id(model)
        if resolved_loaded != resolved_requested:
            logger.warning(
                "F5: caretaker loaded '%s' instead of requested '%s' — "
                "failing closed to avoid a second controller on the backend",
                clean_log_value(loaded),
                clean_log_value(model),
            )
            raise ModelLoadError(
                f"Caretaker loaded '{loaded}' instead of requested '{model}'"
            )

    if _model_manager is not None and not _llama_engine(engine):
        # A non-llama engine serves this model: none of the llama-only mirror
        # state describes it.  The args-file mmproj probe reads a STALE llama
        # args file (and would veto a legitimate vision request), slot-0
        # context save/restore is llama-server's API, and the launch signature
        # is built from llama CLI arguments — for a pathless engine catalogue
        # entry that is exactly the ``KeyError('path')`` this dispatch removes
        # (measured: ``/strata/ensure`` 200, then the mirror raised, HTTP 500).
        # The daemon's 200 plus the engine's own answer to the forwarded
        # request are the authority; only the active-model identity is
        # mirrored, so the gateway's routing and llama-only paths stay
        # coherent.  The llama-side vision flag is cleared explicitly: this
        # model name may also have a llama variant, so keeping a stale
        # ``current_vision_enabled`` would describe a backend that is not
        # serving the request.
        logger.info(
            "🔀 %s serves '%s' — no llama launch signature or slot context "
            "to mirror",
            route,
            clean_log_value(model),
        )
        _model_manager.mark_loaded_by_caretaker(
            model,
            enable_vision=False,
            context_hint=context_hint,
            llama_launch=False,
        )
    elif _model_manager is not None:
        # A daemon-confirmed ``vision_enabled`` bool in the /ensure response
        # is the AUTHORITATIVE vision state whenever the daemon ships it:
        # the gateway-local args-file probe is only reliable while the
        # caretaker runs on the SAME host and writes the shared
        # CURRENT_MODEL_ARGS_FILE (the F5 topology — the daemon writes the
        # file it launches with, in the same file the gateway reads).  In the
        # F6 remote-host topology (daemon on the Windows/homelab host) the
        # probe reads stale/absent local state, so the daemon's own
        # confirmation must win.  Older daemons omit the field -> the probe
        # remains the fallback.
        daemon_vision = result.get("vision_enabled")
        live_vision = (
            daemon_vision
            if isinstance(daemon_vision, bool)
            else _model_manager.current_runtime_uses_mmproj(model)
        )
        # Mirror the adopt-path guard: when the request EXPLICITLY needs
        # vision (enable_vision=True) the daemon may have resolved it
        # differently than the gateway (own config / hot config edit /
        # daemon-side vision resolution dropping mmproj).  Stamping
        # current_vision_enabled=True on a text-only process would forward
        # image requests to a backend that cannot serve them — fail closed
        # instead of desyncing (the probe is reliable here: the daemon writes
        # the args file it launches with, in the same CURRENT_MODEL_ARGS_FILE
        # the gateway reads).
        #
        # With enable_vision=None (ollama bridge / connect-error recovery
        # reloads) the resolved flag reflects the gateway's CURRENT stamp,
        # not the request's need — a daemon legitimately serving a
        # vision-capable model text-only (VRAM limits, daemon config without
        # mmproj) must NOT 503 a text request.  Mirror the LIVE process's
        # mmproj state instead so current_vision_enabled stays truthful and a
        # later image request still triggers a (vision-enabled) switch.
        if (
            enable_vision is True
            and live_vision is not True
        ):
            raise ModelLoadError(
                f"Caretaker loaded '{loaded}' without mmproj while vision "
                "was requested"
            )
        effective_vision = (
            live_vision
            if enable_vision is None
            else bool(enable_vision)
        )
        _model_manager.mark_loaded_by_caretaker(
            model,
            enable_vision=effective_vision,
            context_hint=context_hint,
            fresh_load=(result.get("fresh_load") is True),
        )
        # The remote path no longer runs the local switch_model body, which
        # owned the context restore — mirror it so a fresh remote load
        # recovers the target's auto-saved session history (missing/corrupt
        # save is tolerated inside the manager; restore never blocks the
        # hotpath).  Restore ONLY on the daemon's explicit "fresh_load": true
        # confirmation — the /ensure response is the authoritative freshness
        # signal.  A gateway-side probe (parsing the running llama-server's
        # command line) can misdetect a caretaker-launched process and would
        # clobber a live slot-0 session with a stale auto-save, so never
        # restore on a probe result alone.  The pre-save above ALWAYS ran
        # first (unconditional with pre_switch_save), so the current session
        # is saved before any restore — there is no "restore without save"
        # asymmetry to guard against (dropping the old capability_before gate;
        # the response-level fresh_load check is the only freshness signal).
        # Reload sites (auto-reload, connect-error recovery) start a fresh
        # context via load() and must not re-inject a stale auto-save — they
        # never set pre_switch_save.
        if (
            pre_switch_save
            and result.get("fresh_load") is True
            and _model_manager is not None
        ):
            await _model_manager.restore_current_context()
    return "remote"


async def _remote_ensure(
    model: str,
    *,
    engine: str | None = None,
    enable_vision: bool | None = None,
    context_hint: int | None = None,
    engine_is_explicit: bool = False,
) -> dict:
    """POST the engine's ensure route via the injected client, recording that the
    daemon answered.

    ``engine`` is the resolved engine of ``model`` and selects caretaker's
    control surface (``/ensure`` for llama, ``/<engine>/ensure`` otherwise —
    caretaker #53, one route per engine, no fallback chain).

    The refused re-bind decision needs to know whether the daemon has EVER
    been observed up in this process lifetime.  Any actual HTTP response —
    success or a mapped rejection (status_code) — proves a live daemon exists;
    only a pure transport failure leaves ``_ever_reached_caretaker`` unset.
    """
    global _ever_reached_caretaker
    try:
        result = await _caretaker_client.ensure(
            model,
            engine=engine,
            enable_vision=enable_vision,
            context_hint=context_hint,
            engine_is_explicit=engine_is_explicit,
        )
    except CaretakerUnavailable as exc:
        if exc.status_code is not None:
            _ever_reached_caretaker = True
        raise
    except CaretakerError:
        # A mapped error (model not found / VRAM / load failed / invalid
        # request) is still a daemon answer — it exists.
        _ever_reached_caretaker = True
        raise
    _ever_reached_caretaker = True
    return result


async def _ensure_with_retry(
    model: str,
    *,
    engine: str | None = None,
    engine_is_explicit: bool = False,
    enable_vision: bool | None = None,
    context_hint: int | None = None,
) -> dict:
    """POST the engine's ensure route, re-probing once on ``CaretakerUnavailable``.

    ``CaretakerUnavailable`` covers transport timeouts, connection-refused and
    unexpected HTTP statuses.  The transport cause matters for the fallback
    decision:

    - status_code set (≠200) → daemon alive but rejected the request
      (auth/ownership/malformed status — deterministic, no re-probe).
    - ``status_code == 200`` with a non-dict/empty body → the daemon answered
      but the body was unparseable (transient intermediary HTML/empty page,
      momentary glitch).  That is NOT an auth/ownership rejection, so it is
      re-probed once like transport errors; a second 200-body failure still
      fails closed (the daemon is demonstrably alive — it answered 200 — so
      the local lifecycle stays forbidden).
    - ``__cause__`` is :class:`httpx.ReadTimeout`/:class:`httpx.WriteTimeout`
      → a connection was ESTABLISHED, so the daemon is alive but busy (likely
      mid-switch; VRAM freeing + a large-model load can outlast the client
      timeout).  Re-probe once; a second such timeout must NOT run the local
      lifecycle — a live daemon would race a local spawn (two controllers on
      the same backend port / launch-args file).  Fail closed instead.
      ``ConnectTimeout`` is deliberately excluded from that branch: no
      connection was ever accepted there (SYN never answered — backlog,
      firewall DROP, restart window), so it is NOT proof the daemon is alive;
      it gets the plain transport re-probe below, and the OUTER caller
      (``ensure_backend``) decides from the backend health whether the local
      lifecycle is safe.  ``PoolTimeout`` is NOT a "no connection" error: the
      pool was exhausted because the daemon accepted and held connections —
      ``ensure_backend`` groups it with the connection-established errors
      (ReadError/WriteError/RemoteProtocolError) and fails closed.
    - any other transport error (connection refused, DNS, …) → the daemon is
      really gone; re-probe once more so the caller can adopt a surviving
      backend or run the local fallback (it is then the only controller).
    """
    try:
        return await _remote_ensure(
            model,
            engine=engine,
            engine_is_explicit=engine_is_explicit,
            enable_vision=enable_vision,
            context_hint=context_hint,
        )
    except CaretakerUnavailable as exc:
        # A body-parse failure is mapped with status_code=200 (the daemon
        # answered, so it IS alive) — but it is not an auth/ownership
        # rejection, so give it the transport re-probe instead of failing
        # closed on a single transient glitch (intermediary HTML/empty page).
        # A second 200-body failure still fails closed below: the daemon is
        # demonstrably alive, so the local lifecycle stays forbidden.
        if exc.status_code is not None and exc.status_code != 200:
            raise  # daemon alive but rejected us — no point re-probing
        cause = exc.__cause__
        if isinstance(cause, (httpx.ReadTimeout, httpx.WriteTimeout)):
            # Alive but busy: re-probe once; a second timeout must not spawn
            # locally against a live daemon.
            try:
                return await _remote_ensure(
                    model,
                    engine=engine,
                    engine_is_explicit=engine_is_explicit,
                    enable_vision=enable_vision,
                    context_hint=context_hint,
                )
            except CaretakerUnavailable as exc2:
                if exc2.status_code is not None:
                    raise
                if isinstance(exc2.__cause__, (httpx.ReadTimeout, httpx.WriteTimeout)):
                    # A cold model load can outlast the client timeout more
                    # than once; the daemon's in-flight /ensure is the only
                    # controller.  Pre-F5 load()/switch_model() waited for
                    # backend health, so 503ing on a single probe would be a
                    # regression on every cold switch (the probe runs right
                    # after ~2× the client timeout, while a 10-30s load is
                    # barely started).  Poll a bounded window for the load to
                    # confirm before failing closed — llama only: the poll
                    # probes the llama backend, so for another engine it can
                    # never confirm and the honest answer is the typed failure
                    # (caretaker's own in-flight start keeps running; a retry
                    # then hits the warm engine).
                    adopted = (
                        await _await_backend_serving(
                            model,
                            enable_vision=enable_vision,
                            context_hint=context_hint,
                        )
                        if _llama_engine(engine)
                        else None
                    )
                    if adopted is not None:
                        logger.info(
                            "F5: %s timed out but backend now serves "
                            "'%s' — adopting loaded state",
                            engine_routing.caretaker_ensure_path(engine),
                            clean_log_value(model),
                        )
                        return adopted
                    raise ModelLoadError(
                        "Caretaker alive but unresponsive on "
                        f"{engine_routing.caretaker_ensure_path(engine)}; "
                        "refusing local fallback to avoid a second controller "
                        "on the backend"
                    ) from exc2
                raise
        # Non-timeout transport errors (connection refused, DNS, ConnectTimeout,
        # ...) mean the daemon is really gone: re-probe once more so the caller
        # can adopt a surviving backend or run the local fallback.  A READ/WRITE
        # timeout on that re-probe means the daemon came back but is busy
        # (alive) — running the local lifecycle would race a live daemon, so
        # fail closed the same way the timeout branch does.
        try:
            return await _remote_ensure(
                model,
                engine=engine,
                engine_is_explicit=engine_is_explicit,
                enable_vision=enable_vision,
                context_hint=context_hint,
            )
        except CaretakerUnavailable as exc2:
            if isinstance(exc2.__cause__, (httpx.ReadTimeout, httpx.WriteTimeout)):
                # Same as above: the daemon came back but is busy — poll a
                # bounded window for the backend to confirm the load (llama
                # only, see above), else fail closed.
                adopted = (
                    await _await_backend_serving(
                        model,
                        enable_vision=enable_vision,
                        context_hint=context_hint,
                    )
                    if _llama_engine(engine)
                    else None
                )
                if adopted is not None:
                    logger.info(
                        "F5: %s re-probe timed out but backend now serves "
                        "'%s' — adopting loaded state",
                        engine_routing.caretaker_ensure_path(engine),
                        clean_log_value(model),
                    )
                    return adopted
                raise ModelLoadError(
                    "Caretaker alive but unresponsive on "
                    f"{engine_routing.caretaker_ensure_path(engine)}; "
                    "refusing local fallback to avoid a second controller "
                    "on the backend"
                ) from exc2
            raise


def _canonical_model_id(name: str) -> str:
    """The model identity of ``name``: engine suffix stripped, alias resolved.

    ONE helper, called for both sides of every identity comparison. Two copies of these
    steps is the defect this check exists to catch, wearing a second costume: one edit
    desynchronises the pair and the comparison silently starts comparing different things
    (raised by the engine tuner against #208, which had exactly that duplication).

    Deliberately fail-open at every step. A strip or resolve that raises must leave the raw
    string — a raw name never accidentally equals a resolved one, and an identity check that
    raises would fail a load that may well have succeeded.
    """
    stripped = name
    try:
        stripped, _engine = engine_routing.split_engine_suffix(
            name, engine_routing.configured_engine_urls()
        )
    except Exception:  # noqa: BLE001 — a strip failure must never fail the load
        stripped = name
    try:
        return _model_manager.resolve_model(stripped) if _model_manager else stripped
    except ValueError:
        return stripped


async def _swap_engine(
    model: str,
    *,
    engine: str | None,
    conflict: CaretakerEngineStartConflict,
    observed_generation: int,
    enable_vision: bool | None,
    context_hint: int | None,
    engine_is_explicit: bool = False,
) -> dict:
    """Swap the engine to ``model``: release the warm profile, retry the ensure once.

    Called ONLY from the engine surface's typed start conflict — the refusal whose
    documented repair is caretaker's own "release, then ensure". The swap is
    deliberately narrow and bounded:

    * exactly one release and one retried ensure, never a retry loop: a second
      conflict means something else owns the engine now, and repeating the pair
      would let one request unload another request's freshly started model;
    * serialised per engine (``_swap_lock``): a concurrent request cannot release
      twice or start two engines. A waiter whose conflict predates the END of
      another attempt re-ensures instead of releasing, so an engine the winner is
      serving or still starting is never unloaded — and, for the same target,
      never loaded twice;
    * invalidating on EVERY exit of the attempt (``try/finally``): success, typed
      failure, an unexpected exception and cancellation all advance the
      generation. This is what closes the race that used to leave a stale
      conflict behind — a first request that released the engine and then failed
      (or was cancelled) during the cold ensure no longer licenses a second
      destructive release from a waiter that observed the same conflict;
    * fail closed with :class:`EngineSwapError` naming the failed stage.

    ``observed_generation`` is the swap generation the caller read BEFORE its
    first ensure: an attempt that ended after that point makes the caller's
    conflict stale. The worst case of a false "stale" verdict is a spurious typed
    failure (the waiter re-ensures and conflicts again); the case this must never
    allow is a release that unloads an engine another request is serving or
    starting. `"remote"` consumers see the ordinary success path afterwards (the
    caller runs :func:`_complete_remote` on the returned result), so identity and
    vision validation are not duplicated here.

    A wake timeout on the retried ensure (``CaretakerStartTimedOut``) is NOT
    wrapped into :class:`EngineSwapError`: it propagates to
    :func:`ensure_backend`'s single activation-level wake-timeout retry, which
    runs a PLAIN ensure (never a second release/swap) while the shared retry
    counter has room.  The generation/finally bookkeeping is unchanged, so a
    concurrent waiter's conflict observed before this attempt still reads as
    stale.

    The retried ensure is a COLD start (the engine was just released), so it is
    measured against the ACTIVATION deadline (``caretaker.
    activation_deadline_seconds``, #192) and not against the 5 s control timeout:
    caretaker holds the call open until the engine is ready, and a cold profile
    takes 50-64 s on this host. A retry that still outlives the deadline fails
    closed with ``stage="ensure"`` — never a success claim the gateway cannot
    verify — and the caller raises :class:`ModelActivationTimeout` with the
    measured wait. The daemon's own start keeps running server-side, so the next
    ensure finds the requested model warm and adopts it (this exit advances the
    generation like any other, so a waiter that observed the same conflict
    re-ensures instead of releasing the start in flight).
    """
    key = _swap_key(engine)
    engine_label = clean_log_value(key)
    model_label = clean_log_value(model)
    async with _swap_lock(engine):
        if _swap_generations.get(key, 0) > observed_generation:
            # Another request's swap attempt ENDED while this one waited for the
            # lock — it may have released and restarted the engine, or failed or
            # been cancelled after releasing it. Either way this request's conflict
            # is stale evidence. Re-ensure instead: releasing here could unload an
            # engine that is serving or still starting, and for the same target it
            # would pay a second full load for nothing.
            logger.info(
                "ENGINE_SWAP_JOIN engine=%s model=%s — a concurrent swap attempt "
                "ended while this request waited for it; retrying the ensure "
                "without a release",
                engine_label,
                model_label,
            )
            try:
                return await _ensure_with_retry(
                    model,
                    engine=engine,
                    engine_is_explicit=engine_is_explicit,
                    enable_vision=enable_vision,
                    context_hint=context_hint,
                )
            except CaretakerStartTimedOut:
                # Retryable at the activation level (#226): let it reach
                # ensure_backend's single wake-timeout retry instead of
                # wrapping it as a failed swap.
                raise
            except (CaretakerError, ModelLoadError) as exc:
                logger.error(
                    "ENGINE_SWAP_FAILED engine=%s released=none started=%s "
                    "stage=ensure error=%s",
                    engine_label,
                    model_label,
                    clean_log_value(str(exc)),
                )
                raise _swap_failure(
                    stage="ensure",
                    model=model,
                    engine=engine,
                    released=None,
                    cause=exc,
                    joined=True,
                ) from exc

        # ── the attempt ──────────────────────────────────────────────
        # EVERY exit of the attempt below invalidates the conflicts that were
        # observed before it: success, typed failure, an unexpected exception,
        # and cancellation.  The release is what makes a concurrent waiter's
        # conflict stale — once it has been issued, the engine is stopping or
        # restarting, so "the engine is warm with another profile" no longer
        # describes the engine that waiter would act on.
        #
        # The failure and cancellation exits need this just as much as the
        # success exit (the founding bug: A released, its cold ensure timed out
        # while the daemon kept starting the model, and B — whose conflict was
        # observed before A's attempt — treated that conflict as current and
        # issued a SECOND destructive release against the start in flight).
        # A cancelled attempt is the same gap: the release may already have
        # reached the daemon, and nothing came back to prove what state the
        # engine ended in.
        #
        # ``try/finally`` rather than ``except`` clauses because this must also
        # cover ``asyncio.CancelledError`` (a BaseException, so no exception
        # list catches it) with ONE bookkeeping path instead of one per exit.
        # It sits INSIDE the lock so the counter advances before a waiter can
        # acquire the lock and read it; a context manager would work too and
        # save nothing here — the increment is a single statement whose
        # relationship to the exits is clearer in place.
        try:
            # The release: caretaker's documented repair, and the only
            # destructive call in this module's request path.
            try:
                released_body = await _caretaker_client.release(engine)
            except CaretakerError as exc:
                logger.error(
                    "ENGINE_SWAP_FAILED engine=%s released=none started=%s "
                    "stage=release error=%s",
                    engine_label,
                    model_label,
                    clean_log_value(str(exc)),
                )
                raise _swap_failure(
                    stage="release",
                    model=model,
                    engine=engine,
                    released=None,
                    cause=exc,
                ) from exc
            released = _released_model_name(released_body)
            released_label = (
                clean_log_value(released) if released is not None else "unknown"
            )

            # ONE retry. A conflict here means something else owns the engine
            # again; a loop would unload whatever that is on every iteration.
            try:
                result = await _ensure_with_retry(
                    model,
                    engine=engine,
                    engine_is_explicit=engine_is_explicit,
                    enable_vision=enable_vision,
                    context_hint=context_hint,
                )
            except CaretakerStartTimedOut:
                # Same as the joined branch: a wake timeout is retried once by
                # the activation path as a plain ensure, not a failed swap.
                raise
            except (CaretakerError, ModelLoadError) as exc:
                logger.error(
                    "ENGINE_SWAP_FAILED engine=%s released=%s started=%s "
                    "stage=ensure error=%s",
                    engine_label,
                    released_label,
                    model_label,
                    clean_log_value(str(exc)),
                )
                raise _swap_failure(
                    stage="ensure",
                    model=model,
                    engine=engine,
                    released=released,
                    cause=exc,
                ) from exc

            logger.info(
                "ENGINE_SWAP engine=%s released=%s started=%s trigger=%s",
                engine_label,
                released_label,
                model_label,
                clean_log_value(conflict.code),
            )
            return result
        finally:
            # Advance the generation on the way out, whatever the exit was:
            # a conflict observed before this attempt must never license a
            # second release against the engine this attempt touched.
            _swap_generations[key] = _swap_generations.get(key, 0) + 1


async def verify_requested_model_served(model: str) -> str | None:
    """Post-ensure contract check: the backend must actually serve ``model``.

    Model-mismatch incident (2026-09-01): a caretaker ``/ensure`` returned 200
    while the backend still served a DIFFERENT model — the post-ensure
    verification only logged MODEL MISMATCH, the gateway's stamped
    ``current_model`` said the requested model, and the request was forwarded
    anyway, silently answering from the wrong model with HTTP 200.

    This helper is the last line of defense before local forwarding.  It
    LIVE-probes which model the backend process serves (independent of the
    stamped state) and reports the ACTUAL model name when it differs from the
    requested one.  Callers MUST fail the request closed (503
    ``model_switch_failed``) instead of forwarding to the wrong model.

    Returns ``None`` when the backend serves the requested model (both sides
    canonicalized through ``resolve_model`` so client-facing aliases never
    produce a false mismatch) or when the live process cannot be probed
    (``ModelManager.backend_serving_model_name()`` → ``None`` — e.g. a remote
    F6 backend the gateway cannot inspect; the request then behaves exactly as
    before instead of 503ing on probe blindness).  Returns the actual model
    name only on positive evidence of a mismatch.
    """
    if _model_manager is None:
        return None
    actual = await _model_manager.backend_serving_model_name()
    if actual is None:
        return None
    try:
        resolved_requested = _model_manager.resolve_model(model)
    except ValueError:
        resolved_requested = model
    try:
        resolved_actual = _model_manager.resolve_model(actual)
    except ValueError:
        resolved_actual = actual
    if resolved_actual == resolved_requested:
        return None
    logger.error(
        "🚨 Requested model '%s' was not loaded — backend serves '%s'; "
        "failing the request closed (model_switch_failed)",
        clean_log_value(model),
        clean_log_value(actual),
    )
    return actual


async def ensure_backend(
    *,
    model: str,
    engine: str | None = None,
    engine_is_explicit: bool = False,
    enable_vision: bool | None = None,
    context_hint: int | None = None,
    local_fallback: Callable[[], Awaitable[None]],
    pre_switch_save: bool = False,
    client_id: str | None = None,
) -> str:
    """Ensure ``model`` is loaded/active on its engine.

    Returns ``"remote"`` (caretaker performed the ensure), ``"local"`` (the
    gateway's own lifecycle ran) or ``"local-healthy"`` (no spawn — the
    backend was already healthy after a caretaker outage).  Raises the same
    error types the hotpath callers already handle (``ModelLoadError`` /
    ``ValueError``).

    ``engine`` is the engine resolved for ``model`` and decides caretaker's
    control surface (``/ensure`` for llama, ``/<engine>/ensure`` otherwise —
    caretaker #53). The request hotpath passes the SINGLE resolution it already
    made (an explicit ``@engine`` suffix, else the catalogue's
    ``default_engine``); callers that only know a model name omit it and the
    catalogue default is resolved here, never a second parse of the id.

    Engine dispatch: llama (or ``None``) keeps the local lifecycle as the
    fallback when the daemon is absent or unreachable.  Every other engine has
    NO local lifecycle in Guardian — caretaker owns it exclusively — so a
    successful remote ensure mirrors only the active-model identity (no llama
    launch signature, no slot-0 context restore), and a daemon that cannot
    activate the model fails closed with a typed error naming the route,
    instead of building llama arguments for an engine-owned catalogue entry.

    ``client_id`` is optional defense-in-depth: the request-hotpath switch
    sites already gate on ``is_switch_allowed(client_id)`` before calling
    this (routing.py / ollama.py), but the switch sites also pass their
    client id through so a future un-gated call site cannot trigger a remote
    switch for an allowlist-excluded client.  Reload sites (same-model
    reload) deliberately omit it — they are not switches.

    An engine surface that is warm with another profile is the one refusal this
    function acts on: its typed start conflict is answered with a bounded swap
    (:func:`_swap_engine` — release, then ONE retried ensure) whose result goes
    through the same :func:`_complete_remote` validation as a normal ensure.
    Every other rejection keeps the typed, non-destructive behaviour below, so an
    unrelated 4xx/5xx can never unload a warm engine.

    The whole activation attempt — the ensure and that swap — runs under ONE
    deadline (``caretaker.activation_deadline_seconds``, #192), because both are
    the same request waiting for the same engine to become ready.  A cold start
    is a known, bounded operation (50-64 s measured here) and the request WAITS
    for it instead of being failed fast and retried by the client; when the
    deadline passes the raise is :class:`ModelActivationTimeout`, which names the
    elapsed seconds.  Concurrent requests for one target do not each start an
    activation: the caller holds its model-switch lock and re-reads the current
    model under it, so a waiter finds nothing to do once the winner stamped the
    loaded model.

    Caretaker's own wake timeout (``strata_wake_timeout`` /
    ``model_wake_timeout``) is a START TIMEOUT, not a failed load (#226): the
    daemon stops the unready start before answering, so the retry is a fresh
    activation.  The ensure is retried ONCE inside the remaining activation
    deadline; a success continues as a normal remote activation, and a second
    timeout (or no remaining budget) raises :class:`ModelStartTimeout` — never
    "failed to load model".  A retry refused by a live daemon (status-bearing
    ``CaretakerUnavailable``) re-reports the original start timeout only for
    caretaker's ``409 lifecycle_busy`` concurrency refusal; other statuses
    propagate truthfully.  A swap's post-release cold ensure is covered by the
    same single retry (as a plain ensure, never a second swap).
    """
    if engine is None:
        engine = _activation_engine(model)
    route = engine_routing.caretaker_ensure_path(engine)

    if _caretaker_client is None:
        if not _llama_engine(engine):
            # No caretaker to drive the engine, and Guardian has no local
            # lifecycle for anything but llama.  Refuse BEFORE calling
            # local_fallback: building llama args for an engine-owned model
            # raised KeyError('path') in the request hotpath (HTTP 500), and
            # running a llama launch for it would start the wrong backend
            # instead of the engine the caller asked for.
            raise ModelLoadError(
                f"Model '{model}' is served by engine '{engine}' ({route}); "
                "Guardian runs no local lifecycle for that engine and no "
                "caretaker control client is configured, so it cannot be "
                "activated here"
            )
        await local_fallback()
        return "local"

    if (
        client_id is not None
        and _model_manager is not None
        and not _model_manager.is_switch_allowed(client_id)
    ):
        raise ValueError(f"Client '{client_id}' is not allowed to switch models")

    # Snapshot the daemon capability BEFORE the /ensure call for the WARNING
    # only: while the daemon does not ship fresh_load, remote switches save
    # but cannot restore (the response-level fresh_load check fails), so the
    # operator gets a loud heads-up that A->B->A recovery is suspended until
    # the caretaker follow-up ships the field (self-healing: the capability is
    # re-validated on every /ensure response).  The RESTORE is gated on the
    # RESPONSE's fresh_load (see _complete_remote) — the response-level
    # daemon-confirmed freshness is the only authoritative signal, and the
    # pre-save always runs first, so a restore can never re-inject a stale
    # auto-save over an unsaved current session.
    #
    # The SWITCH itself stays remote-first.  A local-lifecycle switch
    # (switch_model) while the caretaker daemon is alive would race a second
    # controller on the backend (the thread-2 invariant: local lifecycle is
    # only safe when the daemon is down/absent, which the CaretakerUnavailable
    # branch below already routes to the fallback).  Until the daemon ships
    # fresh_load, remote switches run WITHOUT context restore and log a loud
    # warning; the field ships as the immediate caretaker follow-up, after
    # which the capability is observed on the first reload/switch /ensure and
    # restore comes back automatically (self-healing).
    capability_before = getattr(_caretaker_client, "supports_fresh_load", False)
    if pre_switch_save and _model_manager is not None:
        # ALWAYS save before a remote switch: with pre_switch_save the caller
        # explicitly asked for context persistence, and skipping it loses the
        # active session on every A->B->A cycle (pre-F5 switch_model always
        # saved).  The restore in _complete_remote then runs on the daemon's
        # response-level fresh_load confirmation — the save always happened
        # first, so there is no "restore without save" asymmetry to guard.
        if not capability_before:
            logger.warning(
                "F5: /ensure cannot confirm fresh_load — remote switch to "
                "'%s' SAVES context but will NOT restore it until the daemon "
                "ships the field",
                clean_log_value(model),
            )
        await _model_manager.save_current_context()

    # Read the swap-generation BEFORE the ensure. It is the fail-SAFE side of the
    # staleness test in _swap_engine: a conflict is treated as stale when a swap
    # ATTEMPT ended after this point (success or not — a failed or cancelled
    # attempt may already have released the engine), so the worst case is a
    # spurious typed failure — never a release that unloads an engine another
    # request is serving or starting.
    swap_observed_generation = _swap_generations.get(_swap_key(engine), 0)

    # The activation deadline (#192).  A cold start is a known, bounded operation
    # — caretaker holds the ensure request open until the engine is ready, so its
    # response time IS the cold-start duration (measured here: 50 s loop profile,
    # ~64 s MTP profile).  Bounding that by the 5 s control timeout made every
    # cold start a transport timeout the gateway reported as a 503, which the
    # client could only get past by retrying until the engine happened to be warm.
    #
    # Holding the request is the fix, and this is the bound on it: the wait is
    # one deadline, never a client-visible retry loop.  A typed refusal (crash,
    # VRAM limit, start conflict, wrong engine) still raises immediately and is
    # NOT retried until the deadline — only the wait itself is bounded, because
    # `wait_for` re-raises whatever the attempt raised.  The ONE exception is
    # caretaker's own wake timeout (#226): the daemon stopped the unready start
    # before answering, not failed a load, so the ensure is retried ONCE inside
    # the remaining deadline as a fresh activation.
    deadline_seconds = activation_deadline_seconds()
    activation_started = time.monotonic()
    activation_deadline_at = activation_started + deadline_seconds
    wake_timeout_retries_left = 1

    async def _activate() -> dict:
        """One activation attempt: the ensure, a swap on conflict, ONE wake retry.

        Both halves are inside the deadline because both are the same request
        waiting for the same engine to become ready — a swap's retried ensure is
        a COLD start (the engine was just released) and must be covered by the
        activation budget, not by the control timeout.

        A :class:`CaretakerStartTimedOut` is not a start conflict and never
        licenses a release: while the request's activation deadline still has
        room the ensure is retried exactly once.  Caretaker stops the unready
        start before answering its wake timeout, so the retry is a fresh
        activation; a second wake timeout, or no remaining budget, re-raises
        the typed timeout for the outer mapping.  The single retry also covers
        a wake timeout from :func:`_swap_engine`'s post-release cold ensure
        (shared ``wake_timeout_retries_left`` counter, so at most one wake
        retry per activation); a retry after a swap is a PLAIN ensure, never a
        second release/swap.  A conflict on that post-swap plain ensure is
        wrapped as an ensure-stage :class:`EngineSwapError` (same shape as
        :func:`_swap_engine`'s ensure failure, ``released=None``) with no
        second release.  A retry refused with caretaker's ``409
        lifecycle_busy`` concurrency refusal re-raises the ORIGINAL wake
        timeout, so the client still gets a start timeout; any other status
        propagates truthfully rather than being masked as a timeout.  The
        retry window is only what remains of the activation deadline after
        caretaker's wake timeout (deployed: 180 s deadline vs
        ``CARETAKER_STRATA_WAKE_TIMEOUT=170`` → ~10 s; caretaker's 120 s default
        → ~60 s), and it is empty when the deadline is already spent.
        Aligning the two budgets is an operator/caretaker policy decision, not
        changed here (#226).
        """
        nonlocal wake_timeout_retries_left
        # The wake timeout that opened the single retry window: if the retry
        # is refused with caretaker's 409 lifecycle_busy concurrency refusal,
        # re-raise this original timeout below so the client keeps the typed
        # start-timeout diagnosis (#226).  Any other status is truthful and
        # propagates instead of being masked as a timeout.
        retried_from_wake_timeout: CaretakerStartTimedOut | None = None
        # Once a conflict has triggered the swap, a later wake-timeout retry
        # must be a PLAIN ensure: re-running _swap_engine would issue a second
        # destructive release for a request that already released the engine.
        swapped = False
        while True:
            try:
                if swapped:
                    # A retry after a swap is a plain ensure, never a second
                    # release: the engine was already released for this request.
                    # A conflict here is still an ensure-stage SWAP failure (the
                    # requested model did not come up after the release), so wrap
                    # it like _swap_engine's ensure branch — without a second
                    # release/swap.
                    try:
                        return await _ensure_with_retry(
                            model,
                            engine=engine,
                            engine_is_explicit=engine_is_explicit,
                            enable_vision=enable_vision,
                            context_hint=context_hint,
                        )
                    except CaretakerEngineStartConflict as conflict:
                        logger.error(
                            "ENGINE_SWAP_FAILED engine=%s released=none started=%s "
                            "stage=ensure error=%s",
                            clean_log_value(_swap_key(engine)),
                            clean_log_value(model),
                            clean_log_value(str(conflict)),
                        )
                        raise _swap_failure(
                            stage="ensure",
                            model=model,
                            engine=engine,
                            released=None,
                            cause=conflict,
                        ) from conflict
                try:
                    return await _ensure_with_retry(
                        model,
                        engine=engine,
                        engine_is_explicit=engine_is_explicit,
                        enable_vision=enable_vision,
                        context_hint=context_hint,
                    )
                except CaretakerEngineStartConflict as conflict:
                    # The engine surface's own refusal ("release, then ensure"). This is
                    # the ONLY rejection that may unload the engine: it says the model is
                    # right and the warm profile is the obstacle. Everything else stays
                    # typed.
                    swapped = True
                    return await _swap_engine(
                        model,
                        engine=engine,
                        conflict=conflict,
                        observed_generation=swap_observed_generation,
                        enable_vision=enable_vision,
                        context_hint=context_hint,
                        engine_is_explicit=engine_is_explicit,
                    )
            except CaretakerUnavailable as unavailable:
                if (
                    retried_from_wake_timeout is not None
                    and unavailable.status_code == 409
                ):
                    logger.warning(
                        "ACTIVATION_WAKE_TIMEOUT_RETRY_REFUSED engine=%s model=%s "
                        "route=%s status=409 — reporting the original start timeout",
                        clean_log_value(_swap_key(engine)),
                        clean_log_value(model),
                        route,
                    )
                    raise retried_from_wake_timeout from unavailable
                raise
            except CaretakerStartTimedOut as wake_timeout:
                remaining = activation_deadline_at - time.monotonic()
                if wake_timeout_retries_left <= 0 or remaining <= 0:
                    raise
                wake_timeout_retries_left -= 1
                retried_from_wake_timeout = wake_timeout
                logger.warning(
                    "ACTIVATION_WAKE_TIMEOUT_RETRY engine=%s model=%s route=%s "
                    "code=%s remaining=%.1fs — retrying the ensure once",
                    clean_log_value(_swap_key(engine)),
                    clean_log_value(model),
                    route,
                    wake_timeout.code,
                    remaining,
                )

    try:
        result = await asyncio.wait_for(_activate(), timeout=deadline_seconds)
    except TimeoutError:
        elapsed_seconds = time.monotonic() - activation_started
        logger.error(
            "ACTIVATION_DEADLINE_EXCEEDED engine=%s model=%s route=%s "
            "deadline=%.1fs elapsed=%.1fs — the engine did not become ready in time",
            clean_log_value(_swap_key(engine)),
            clean_log_value(model),
            route,
            deadline_seconds,
            elapsed_seconds,
        )
        raise ModelActivationTimeout(
            model=model,
            engine=engine,
            route=route,
            deadline_seconds=deadline_seconds,
            elapsed_seconds=elapsed_seconds,
        ) from None
    except CaretakerUnavailable as exc:
        if not _llama_engine(engine):
            # A non-llama engine has no local lifecycle at all, so the
            # transport-failure decision tree below — adopt a surviving llama
            # backend, poll for a load, run local_fallback — describes a
            # backend that cannot serve this model.  Fail closed, typed, and
            # naming the control surface: never unload or spawn anything, and
            # never fall into the local llama path that raised KeyError('path').
            status = f" (status {exc.status_code})" if exc.status_code is not None else ""
            raise ModelLoadError(
                f"Caretaker control surface {route} failed{status} for engine "
                f"'{engine}'; Guardian has no local lifecycle for that engine, "
                f"so '{model}' cannot be activated from here"
            ) from exc
        # CaretakerUnavailable covers transport/timeout failures AND unexpected
        # HTTP statuses.  A status_code means the daemon IS alive but rejected
        # the gateway (e.g. 401/403 after a key rotation, or the 409 a model
        # lands on when it reached another engine's route): running the local
        # lifecycle would create a second controller on a backend the daemon
        # still owns — fail closed, naming the route that was refused so the
        # mismatch is diagnosable.  Only status_code None (transport/timeout)
        # means the daemon may be gone; then the backend may still be running
        # (daemon died, llama-server survived).
        if exc.status_code is not None:
            raise ModelLoadError(
                f"Caretaker control-API rejected the request on {route} "
                f"(status {exc.status_code}); refusing local fallback to avoid "
                "a second controller on the backend"
            ) from exc
        # Caretaker unreachable — the backend may still be running (daemon
        # died, llama-server survived).  Only adopt the loaded state when the
        # running backend actually serves the requested model AND accepts
        # requests (a hung-but-alive llama-server must not be adopted as
        # healthy) AND its launch configuration still matches what this
        # request needs (no vision/context drift — otherwise the drift-checked
        # local load/switch fallback must run instead of forwarding to a
        # mismatched backend).  Otherwise the original local lifecycle is the
        # fallback (safe — with the daemon down nothing else owns the backend
        # port).
        if (
            _model_manager is not None
            and await _model_manager.backend_serves_model(model)
            and await _model_manager.backend_health_ok()
            # The persisted-signature drift check is only meaningful when the
            # gateway believes THIS model is already loaded AND the request
            # carries no explicit parameter need: in that narrow case the sig
            # is the only source of truth about how the backend was launched.
            # Cross-model or parameter-delta requests (enable_vision /
            # context_hint set) describe a launch the sig never described —
            # the sig then says nothing useful and must not veto adoption of
            # a serving, healthy backend (the daemon may have legitimately
            # reloaded with different args; the persisted signature is stale
            # until mark_loaded_by_caretaker rewrites it AFTER adoption).
            and not (
                _model_manager.current_model == model
                and enable_vision is None
                and context_hint is None
                and _model_manager._config_drifted(
                    model,
                    enable_vision=enable_vision,
                    context_hint=context_hint,
                )
            )
            # The drift check above only compares GATEWAY-side persisted
            # state; the daemon may have launched the backend with settings
            # that differ from the gateway's persisted signature (e.g. a hot
            # config edit or a daemon-side vision resolution that drops
            # mmproj).  Adopting then stamps current_vision_enabled=True via
            # mark_loaded_by_caretaker even though the real process is
            # text-only — a subsequent image request would be forwarded to a
            # backend that cannot serve it.  So when the request EXPLICITLY
            # needs vision (enable_vision=True), also require the LIVE
            # process to actually use mmproj (the args file is written by
            # whoever launched the backend — gateway OR daemon — so the
            # probe reflects the real process).  With enable_vision=None
            # (reloads) the request has no vision need, so adoption must not
            # fail closed on the stamp mismatch — the mark below mirrors the
            # live state instead.
            and not (
                enable_vision is True
                and not _model_manager.current_runtime_uses_mmproj(model)
            )
        ):
            logger.warning(
                "F5: caretaker unreachable but backend already serves '%s' — "
                "adopting loaded state without respawn",
                clean_log_value(model),
            )
            effective_vision = (
                _model_manager.current_runtime_uses_mmproj(model)
                if enable_vision is None
                else bool(enable_vision)
            )
            _model_manager.mark_loaded_by_caretaker(
                model,
                enable_vision=effective_vision,
                context_hint=context_hint,
                fresh_load=False,
            )
            # NO restore on the adopt path: adoption only happens when the
            # daemon is UNREACHABLE, so there is no /ensure response to
            # confirm the model was freshly loaded (the timed-out ensure may
            # or may not have completed the switch).  Restoring on a
            # gateway-side probe alone risks clobbering a live slot-0 session
            # (the gguf-arg probe can misdetect a caretaker-launched
            # process) — the live session is authoritative.  A later A->B->A
            # re-ensure restores correctly once the daemon reports fresh_load.
            return "local-healthy"
        # A transport failure does NOT by itself prove the daemon is gone: a
        # firewall DROP on the management port, saturated accept backlog or a
        # restart window all surface as timeouts while the daemon still owns
        # llama-server.  If the backend is ALIVE (a real llama-server answers),
        # spawning/switching locally would race a second controller on it
        # (args-file write + systemctl stop/start) — the same hazard the
        # timeout branch fails closed on, and the state may be a live daemon
        # serving a different model than requested.
        #
        # A hard connection-refused is the one exception: nothing is listening
        # on the management port (RST on connect), which is the strongest
        # evidence the daemon process is definitively gone — no live daemon
        # owns the backend, so the local lifecycle is the sole controller and
        # the pre-F5 auto-switch is preserved.  ConnectTimeout is a SUBCLASS
        # of ConnectError and stays fail-closed (SYN never answered — DROP,
        # not dead).  The re-bind poll below also covers the backend-DOWN
        # restart window (KillMode=control-group takes llama-server down with
        # the daemon) when the daemon was ever observed up: a hard-refused +
        # ever-observed daemon may simply be restarting, so we poll before
        # handing the backend to the local lifecycle.
        backend_healthy = (
            _model_manager is not None
            and await _model_manager.backend_health_ok()
        )
        hard_refused = (
            isinstance(exc.__cause__, httpx.ConnectError)
            and not isinstance(exc.__cause__, httpx.ConnectTimeout)
        )
        # The re-bind poll protects against racing a RESTARTING daemon.  With
        # systemd KillMode=control-group the daemon's llama-server child dies
        # with it, so during a restart BOTH the management port and the
        # backend are down — backend_healthy is False there, but an
        # ever-observed daemon can still be restarting.  Poll for a re-bind
        # whenever the daemon may exist: healthy backend (the classic case) or
        # hard-refused + daemon ever observed up (KillMode restart window).  A
        # never-observed daemon (roll-out) is skipped in both cases.
        if backend_healthy or (hard_refused and _ever_reached_caretaker):
            if hard_refused:
                # A daemon that is merely RESTARTING (systemd Restart=always,
                # deploy window) can have its management port momentarily
                # closed (RST) for LONGER than a single re-bind wait while its
                # llama-server child survives (RestartSec + startup).  Poll
                # the port in small bounded steps so a re-bind within the
                # window completes the remote path instead of taking over the
                # backend as a second controller, which would then race the
                # restarting daemon on the shared backend / launch-args file.
                # The 15s window covers the deployment's RestartSec + python
                # startup budget (commonly >7s); both probes only take ~1s
                # each on refused connects, so the poll dominates the
                # restart-window wait as intended.  A daemon that has NEVER
                # been observed up in this process lifetime (roll-out / not
                # deployed) cannot be "restarting" — the poll is skipped there
                # and the local lifecycle runs immediately (see below).
                rechecked = None
                if not _ever_reached_caretaker:
                    # The daemon has never answered a control-API call in this
                    # process lifetime (roll-out: caretaker configured but the
                    # daemon not yet deployed, or removed).  It cannot be
                    # "restarting" from this process's point of view, so the
                    # 15s re-bind poll would only add lock-hold to every
                    # local-fallback switch during rollout.  Fall straight to
                    # the local lifecycle — with the daemon down/absent it is
                    # the sole controller (pre-F5 behaviour).
                    logger.warning(
                        "F5: caretaker management port closed and the daemon "
                        "was never observed up in this process — running the "
                        "local lifecycle immediately for '%s'",
                        clean_log_value(model),
                    )
                else:
                    # Poll windows are hot-reloadable config (caretaker
                    # section); read once per poll like the adoption window.
                    _rt = load_caretaker_runtime_config()
                    for _ in range(int(_rt["rebind_poll_attempts"])):
                        await asyncio.sleep(_rt["rebind_poll_interval_seconds"])
                        try:
                            rechecked = await _remote_ensure(
                                model,
                                engine=engine,
                                engine_is_explicit=engine_is_explicit,
                                enable_vision=enable_vision,
                                context_hint=context_hint,
                            )
                            break  # daemon re-bound: remote path completes below
                        except CaretakerUnavailable as recheck_unavail:
                            # The re-probe result decides whether the daemon is
                            # really gone or merely still up:
                            # - status_code set → the daemon re-bound its port and
                            #   rejected us (e.g. 401/403 after a key rotation):
                            #   it owns the backend — fail closed like the outer
                            #   branch.
                            # - Read/WriteTimeout → the daemon re-bound and
                            #   accepted the connection but is busy: alive — fail
                            #   closed.
                            # - any other transport error (refused/DNS/
                            #   ConnectTimeout) → still nothing listening: keep
                            #   polling; if the window elapses the local lifecycle
                            #   is treated as the sole controller.
                            if recheck_unavail.status_code is not None:
                                raise ModelLoadError(
                                    f"Caretaker control-API rejected the request on "
                                    f"{route} (status {recheck_unavail.status_code}); "
                                    "refusing local fallback to avoid a second "
                                    "controller on the backend"
                                ) from recheck_unavail
                            if isinstance(
                                recheck_unavail.__cause__,
                                (httpx.ReadTimeout, httpx.WriteTimeout),
                            ):
                                raise ModelLoadError(
                                    "Caretaker re-bound but unresponsive; refusing "
                                    "local fallback to avoid a second controller on "
                                    "the backend"
                                ) from recheck_unavail
                            # still down — continue polling; rechecked stays None
                        except CaretakerError as recheck_exc:
                            # The daemon is back and answered with an error: map it
                            # the same way the main path does (fail closed).
                            raise _map_caretaker_error(recheck_exc) from recheck_exc
                if rechecked is not None:
                    logger.info(
                        "F5: caretaker re-bound after restart window — "
                        "completing remote ensure for '%s'",
                        clean_log_value(model),
                    )
                    return await _complete_remote(
                        model,
                        rechecked,
                        enable_vision=enable_vision,
                        context_hint=context_hint,
                        pre_switch_save=pre_switch_save,
                        engine=engine,
                    )
                logger.warning(
                    "F5: caretaker management port closed (connection refused) "
                    "— running local lifecycle fallback for '%s'",
                    clean_log_value(model),
                )
            else:
                raise ModelLoadError(
                    "Caretaker unreachable but backend is alive; refusing local "
                    "fallback to avoid a second controller on the backend"
                ) from exc
        # Transport errors where a connection was ESTABLISHED (read/write
        # resets, protocol errors, pool exhaustion) mean the daemon accepted a
        # connection — it is alive (or was alive when it dropped us) and still
        # owns the backend, even when the backend health probe fails (the
        # daemon is busy mid-switch and dropped the control connection while
        # llama-server restarts).  Spawning/switching locally would race it;
        # fail closed instead — same rationale as the timeout branch.  Only a
        # hard connection-refused (RST) or ConnectTimeout is strong evidence
        # the daemon process is truly gone, and only those reach the local
        # lifecycle below.  ReadTimeout/WriteTimeout are handled inside
        # _ensure_with_retry and never surface here.
        cause = exc.__cause__
        if isinstance(
            cause,
            (
                httpx.ReadError,
                httpx.WriteError,
                httpx.PoolTimeout,
                httpx.RemoteProtocolError,
            ),
        ):
            raise ModelLoadError(
                "Caretaker unreachable but accepted a connection "
                f"({type(cause).__name__}); refusing local fallback to avoid "
                "a second controller on the backend"
            ) from exc
        logger.warning(
            "F5: caretaker unavailable and backend %s — local load fallback "
            "for '%s'",
            "not serving the requested model" if backend_healthy else "down",
            clean_log_value(model),
        )
        await local_fallback()
        return "local"
    except CaretakerError as exc:
        raise _map_caretaker_error(exc) from exc

    return await _complete_remote(
        model,
        result,
        enable_vision=enable_vision,
        context_hint=context_hint,
        pre_switch_save=pre_switch_save,
        engine=engine,
    )
