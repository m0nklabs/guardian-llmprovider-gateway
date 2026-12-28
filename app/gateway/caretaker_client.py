"""Caretaker control-API client.

F5 (GATEWAY_MANAGER_SPLIT): the local llama-server lifecycle *execution*
(load/switch/unload) moves to the caretaker daemon exposed at
``{management_url}`` (http://127.0.0.1:11441), authenticated with a Bearer
``CARETAKER_KEY``.  The gateway keeps the *decisions* (idle-unload, switch
permission, connect-error retry-once) and only talks to the caretaker over
HTTP.

This module is a thin, dependency-light HTTP client for the caretaker
endpoints (m0nklabs/caretaker-llamacpp contract):

- ``POST {management_url}/ensure``  body ``{model, enable_vision?, context_hint?}``
- ``POST {management_url}/{engine}/ensure``  for every engine but llama — the
  same body on that engine's own control surface (caretaker #53: exactly one
  route per engine, a typed ``409`` when a model is sent to the wrong one)
- ``POST {management_url}/unload`` — llama's release
- ``POST {management_url}/{engine}/release``  for every engine but llama — the
  release half of that engine's surface (stop it, free its VRAM; idempotent)
- ``GET  {management_url}/status``

All of them require ``Authorization: Bearer <CARETAKER_KEY>`` when a key is set;
``api_key=None`` clients send no header and log a warning on construction.

A refusal is typed, never a generic failure: in particular an ENGINE surface that
is warm with another profile answers its own start-conflict code
(:data:`START_CONFLICT_CODES`), which :class:`CaretakerEngineStartConflict`
carries to the activation path. That distinction is what lets the runtime swap
engines without ever unloading one because of an unrelated rejection.

A start that caretaker stopped WAITING for inside its own wake budget is a
start timeout, not a failed load: its flat code is in
:data:`WAKE_TIMEOUT_CODES` and it becomes :class:`CaretakerStartTimedOut`, so
the runtime can retry once and the client is never told the engine "failed to
load".
"""

from __future__ import annotations

import logging
import os
import re
import socket
from typing import Any, Self

import httpx

from app.destination_policy import guarded_async_client
from app.gateway.engine_routing import caretaker_ensure_path, caretaker_release_path

logger = logging.getLogger("Guardian")

# Matches ``${ENV_VAR}`` in config strings (mirrors app/proxy/providers._expand_env
# so this module stays free of proxy-service imports and thus of import cycles).
_ENV_VAR_PATTERN = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}")

CONTEXT_HINT_FALLBACK_CTX = 131072

#: Caretaker's typed "this engine is warm with another profile" refusal
#: (``caretaker/strata.py`` ``CODE_START_CONFLICT``), the code caretaker itself
#: documents the remedy for: "release, then ensure".
#:
#: ONLY these codes may trigger the destructive release-and-retry swap, so
#: widening the set is a deliberate decision: an unrelated rejection must never
#: unload a warm engine. The code — not the HTTP status — is the discriminator:
#: caretaker's Strata surface reports every lifecycle failure as a ``503`` with
#: the code in the body, while other refusals use ``409`` for entirely different
#: conflicts (``model_engine_not_served``, ``strata_engine_running``, …).
START_CONFLICT_CODES = frozenset({"strata_start_conflict"})

#: Caretaker's typed "the start did not finish inside the daemon's wake budget"
#: codes (guardian#226).  ``strata_wake_timeout`` comes from the Strata surface;
#: ``model_wake_timeout`` is the companion llama readiness timeout.  Both mean
#: the daemon stopped the unready start BEFORE answering (its timeout response
#: is not left behind a load that keeps running), NOT that the engine failed to
#: load, so they may never become
#: :class:`CaretakerModelLoadFailed`: the runtime retries the ensure once inside
#: Guardian's own activation deadline and otherwise reports a start timeout.
WAKE_TIMEOUT_CODES = frozenset({"strata_wake_timeout", "model_wake_timeout"})

#: Activated-engine budget (guardian#192).  An ACTIVATION — caretaker's
#: ``/ensure`` or ``/<engine>/ensure`` — is not a control call: the daemon BLOCKS
#: that request until the engine is ready, so the cold-start duration is the
#: response time.  Measured on this host (2026-12-09): 50 s for the Strata loop
#: profile and ~64 s for the MTP profile, both cold.  The control timeout
#: (``caretaker.client_timeout_seconds``, 5 s) is therefore simply shorter than
#: the operation, and using it here turned every cold start into a transport
#: timeout the gateway reported as a 503 the client had to retry away.
#:
#: The shipped default is 180 s:
#:   * 2.8x the measured maximum (64 s), leaving room for a larger model, a cold
#:     page cache or a loaded host;
#:   * 1.5x caretaker's OWN cold-start readiness budget (its
#:     ``CARETAKER_STRATA_WAKE_TIMEOUT`` defaults to 120 s), so Guardian never
#:     abandons an activation the daemon still considers on time — it would lose
#:     the daemon's own typed diagnosis (``strata_wake_timeout``) in the process;
#:   * it leaves headroom for the work a cold start does *around* the readiness
#:     wait: caretaker serialises ensure/release on one lifecycle lock, so an
#:     in-flight release (adapter stop budget 35 s + 5 s SIGKILL reap) can run
#:     first — 120 s readiness + 40 s drain = 160 s, inside 180 s.
#: Operators raise it (``caretaker.activation_deadline_seconds``) for slower
#: hardware, not to restore the old fail-fast behaviour.
_DEFAULT_ACTIVATION_DEADLINE_S = 180.0

#: Grace added on top of the policy deadline for the activation call's READ
#: budget.  The policy deadline is enforced by the runtime
#: (``asyncio.wait_for``), which owns the typed "not ready in time" error and
#: therefore has to be the bound that fires first; the transport budget sits
#: just above it so a hung connection cannot preempt that verdict and turn it
#: back into a bare ``httpx.ReadTimeout``.  It applies to the READ only: connect,
#: write and pool keep the control timeout, so an unreachable daemon still says
#: so instead of being reported as a slow engine (see
#: ``CaretakerClient._activation_timeout``).
_ACTIVATION_TRANSPORT_GRACE_S = 5.0


def activation_deadline_seconds() -> float:
    """The live activation deadline (hot-reloadable, bounded).

    Reads ``caretaker.activation_deadline_seconds`` from the LIVE config, so
    ``POST /api/config/reload`` retunes it without a restart — the same rule the
    poll windows in that section follow.

    The fallback is the shipped default, deliberately NOT the client's
    constructor timeout: falling back to 5 s would silently restore the defect
    this budget exists to remove.  A malformed/downgraded accessor therefore
    fails SAFE (a long wait) instead of fail-fast.
    """
    try:
        from app.config_loader import load_caretaker_runtime_config

        return float(
            load_caretaker_runtime_config()["activation_deadline_seconds"]
        )
    except Exception:  # noqa: BLE001 — defensive: config must not break the wait
        return _DEFAULT_ACTIVATION_DEADLINE_S


class CaretakerError(Exception):
    """Base class for all caretaker control-API failures."""


class CaretakerUnavailable(CaretakerError):
    """Transport/timeout failure reaching the caretaker daemon.

    ``status_code`` is set when the daemon IS alive but answered with an
    unexpected HTTP status (e.g. 401/403 auth rejection, 5xx) instead of the
    expected control-API contract — callers can then distinguish "daemon
    gone" (status_code None) from "daemon alive but rejects us" (status_code
    set), which matters for the local-lifecycle fallback decision (a live
    daemon still owns the backend).
    """

    def __init__(self, management_url: str, status_code: int | None = None) -> None:
        if status_code is not None:
            super().__init__(
                f"Caretaker unreachable at {management_url} (unexpected status {status_code})"
            )
        else:
            super().__init__(f"Caretaker unreachable at {management_url}")
        self.management_url = management_url
        self.status_code = status_code


class CaretakerModelNotFound(CaretakerError):
    """Caretaker returned 404 model_not_found for the requested model."""

    def __init__(self, model: str) -> None:
        super().__init__(f"Caretaker does not know model '{model}'")
        self.model = model


class CaretakerModelLoadFailed(CaretakerError):
    """Caretaker returned 503 model_load_failed (optionally with crash details)."""

    def __init__(self, model: str, crash_details: Any | None = None) -> None:
        detail = "" if crash_details is None else f" — crash_details={crash_details}"
        super().__init__(f"Caretaker failed to load model '{model}'{detail}")
        self.model = model
        self.crash_details = crash_details


class CaretakerStartTimedOut(CaretakerError):
    """Caretaker's own wake budget expired before the engine became ready.

    The flat 503 code is in :data:`WAKE_TIMEOUT_CODES` (``strata_wake_timeout``
    or ``model_wake_timeout``).  Unlike :class:`CaretakerModelLoadFailed` the
    daemon did not report a failed load: it stopped the unready start before
    answering, so Guardian's single retry is a fresh activation.  The gateway
    retries the ensure once inside its activation deadline and otherwise
    reports a start timeout — never "failed to load model" (guardian#226).
    """

    def __init__(self, model: str, code: str, detail: str = "") -> None:
        detail = (detail or "")[:300]
        super().__init__(
            f"Caretaker start timed out for model '{model}' ({code})"
            + (f" — {detail}" if detail else "")
        )
        self.model = model
        self.code = code
        self.detail = detail


class CaretakerVramExceeded(CaretakerError):
    """Caretaker returned 503 vram_limit_exceeded for the requested model."""

    def __init__(self, model: str) -> None:
        super().__init__(f"Caretaker refused model '{model}': VRAM limit exceeded")
        self.model = model


class CaretakerInvalidRequest(CaretakerError):
    """Caretaker returned 422 invalid_request for a malformed ensure payload."""

    def __init__(self, message: str = "Caretaker rejected the request (422 invalid_request)") -> None:
        super().__init__(message)


class CaretakerUnloadFailed(CaretakerError):
    """Caretaker returned 500 unload_failed during an unload."""

    def __init__(self, message: str = "Caretaker failed to unload (500 unload_failed)") -> None:
        super().__init__(message)


class CaretakerReleaseFailed(CaretakerError):
    """Caretaker refused or failed an engine release (typed ``503`` code).

    The release HALF of an engine surface reports every lifecycle failure as a
    ``503`` with its own code (``strata_stop_failed``, ``strata_not_configured``,
    …).  Distinct from :class:`CaretakerUnloadFailed` (llama's unload contract)
    because the engine route's body carries the machine-readable reason, which is
    what an operator needs to repair the host.
    """

    def __init__(
        self,
        *,
        engine: str | None,
        code: str | None = None,
        status_code: int = 503,
        message: str = "",
    ) -> None:
        engine_name = engine or "llama"
        reason = code or f"status {status_code}"
        detail = f": {message}" if message else ""
        super().__init__(
            f"Caretaker failed to release engine '{engine_name}' ({reason}){detail}"
        )
        self.engine = engine
        self.code = code
        self.status_code = status_code
        self.detail = message


class CaretakerEngineStartConflict(CaretakerError):
    """Caretaker refused a start because its engine is warm with another model.

    The engine surface's typed refusal (:data:`START_CONFLICT_CODES`): the model
    exists, the request reached the right surface, and what conflicts is the
    warm engine.  Caretaker documents the remedy itself — release the running
    engine, then ensure — which is why this gets its own type instead of
    :class:`CaretakerUnavailable` (a rejection the gateway must not react to) or
    :class:`CaretakerModelLoadFailed` (a failed load, where a release would be
    pointless destruction).

    ``engine`` is the engine the caller targeted (the client's own resolution),
    ``status_code`` how the daemon carried the refusal, and ``detail`` its
    message, which names the profile that is currently warm.
    """

    def __init__(
        self,
        model: str,
        *,
        engine: str | None,
        code: str,
        status_code: int,
        detail: str = "",
    ) -> None:
        engine_name = engine or "llama"
        super().__init__(
            f"Caretaker refused '{model}' on engine '{engine_name}': {code}"
            + (f" — {detail}" if detail else "")
        )
        self.model = model
        self.engine = engine
        self.code = code
        self.status_code = status_code
        self.detail = detail


def _expand_env(value: str) -> str:
    """Expand ``${VAR}`` references in a string using process environment.

    Unknown variables are replaced with an empty string so misconfiguration
    fails loudly at request time rather than leaking the literal placeholder
    (mirrors ``app/proxy/providers._expand_env`` semantics).
    """

    def _replace(match: re.Match) -> str:
        return os.environ.get(match.group("name"), "")

    return _ENV_VAR_PATTERN.sub(_replace, value)


class CaretakerClient:
    """Async HTTP client for the caretaker control-API (management_url).

    None of the methods are request-hotpath (the blueprint keeps those for the
    real manager in tranche 2); this client is used for background idle-unload
    and the admin routes.
    """

    def __init__(
        self,
        management_url: str,
        api_key: str | None = None,
        timeout: float = 5.0,
        logger: logging.Logger | None = None,
        _transport: httpx.AsyncBaseTransport | None = None,
        credential_owner: str | None = None,
    ) -> None:
        self._management_url = management_url.rstrip("/")
        self._api_key = api_key or None
        # G1-02 credential isolation: the Bearer key may only travel to this
        # provider's own approved destination (app/destination_policy.py).  The
        # owner is the local provider whose management_url this client talks to.
        self._credential_owner = credential_owner
        self._timeout = timeout
        self._log = logger or logging.getLogger("Guardian.CaretakerClient")
        # Capability flag: set True once a successful /ensure response carries
        # the daemon's own "fresh_load" field.  The gateway runtime uses it to
        # decide whether a remote switch can restore session context with
        # daemon-confirmed freshness; until the field is observed, switches
        # keep the local lifecycle (which has switch_model's save/restore
        # parity).
        self.supports_fresh_load = False
        # _transport is an internal override used only by tests (MockTransport);
        # it is not part of the public constructor contract.
        self._client = guarded_async_client(
            timeout=httpx.Timeout(timeout),
            transport=_transport,
            purpose="caretaker-management",
            credential_owner=credential_owner,
        )
        if self._api_key is None:
            self._log.warning(
                "Caretaker api_key is not set; requests to %s will be sent without "
                "an Authorization header (set CARETAKER_KEY in the gateway env/config).",
                self._management_url,
            )

    @property
    def management_url(self) -> str:
        return self._management_url

    def _headers(self) -> dict:
        headers: dict = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _request_timeout(self) -> httpx.Timeout:
        """Per-request timeout for the CONTROL calls (hot-reloadable).

        The AsyncClient keeps the construction-time timeout as its default;
        every control-API call overrides it with the live ``caretaker.
        client_timeout_seconds`` so POST /api/config/reload retunes the
        daemon-timeout windows (e.g. slower hosts, F6) without a restart.
        Falls back to the constructor timeout when config is unavailable.

        This is the budget for calls that ANSWER: status, unload, release.  An
        ACTIVATION blocks until the engine is ready and gets
        :meth:`_activation_timeout` instead — see
        :func:`activation_deadline_seconds`.
        """
        try:
            from app.config_loader import load_caretaker_runtime_config

            return httpx.Timeout(
                float(load_caretaker_runtime_config()["client_timeout_seconds"])
            )
        except Exception:  # noqa: BLE001 — defensive: config must not break calls
            return httpx.Timeout(self._timeout)

    def _activation_timeout(self) -> httpx.Timeout:
        """Per-request timeout for an ACTIVATION (``ensure``, hot-reloadable).

        A cold start is a known, bounded operation rather than an unanswered
        control call: caretaker's ensure route holds the request open until the
        engine reports ready (measured 50-64 s here), so measuring it against
        the 5 s control timeout was a category error that turned every cold
        start into a client-visible 503.  It is measured against the activation
        deadline instead, plus :data:`_ACTIVATION_TRANSPORT_GRACE_S` so the
        runtime's deadline (the typed, elapsed-time-carrying verdict) is always
        the bound that fires first.

        ONLY ``read`` gets that budget.  ``connect``/``write``/``pool`` stay on
        the control timeout, because they bound a different failure: an
        unreachable daemon.  A management port that DROPs (a firewall rule, a
        dead host — no RST) answers nothing on connect, so extending ``connect``
        would let a stalled handshake consume the whole activation deadline and
        be reported as "the engine did not become ready in time" — when the
        truthful answer is "the daemon is unreachable", which is what routes the
        request into the unavailable-daemon recovery and the llama-path local
        fallback.  The wait belongs to readiness only, so only ``read`` grows.
        """
        control = self._request_timeout()
        return httpx.Timeout(
            connect=control.connect,
            read=activation_deadline_seconds() + _ACTIVATION_TRANSPORT_GRACE_S,
            write=control.write,
            pool=control.pool,
        )

    async def ensure(
        self,
        model: str,
        *,
        engine: str | None = None,
        engine_is_explicit: bool = False,
        enable_vision: bool | None = None,
        context_hint: int | None = None,
    ) -> dict:
        """POST the engine's ensure route — idempotently load (or switch to) ``model``.

        ``engine`` is the resolved engine of ``model`` (``engine_routing``
        decides it once, from the request's ``@engine`` suffix or the entry's
        ``default_engine``). It selects caretaker's control surface: ``/ensure``
        drives llama, every other engine has its own ``/<engine>/ensure``
        surface (caretaker #53). The route is picked ONCE and there is no
        fallback chain: trying the other route "just in case" would activate
        two engines and hide the real refusal.

        Success returns the caretaker response dict (``{ok, loaded_model, ...}``).
        HTTP error bodies are parsed into the specific :class:`CaretakerError`
        subclasses; transport/timeout failures become :class:`CaretakerUnavailable`.
        The engine surface's start conflict is the one refusal that arrives with
        a documented repair, so it becomes :class:`CaretakerEngineStartConflict`
        — the signal the activation path may swap engines on.

        The request budget is the ACTIVATION deadline
        (:meth:`_activation_timeout`), not the control timeout: this call blocks
        in the daemon until the engine is ready, so a legitimate cold start
        (measured 50-64 s) must not be measured against the 5 s control window.
        """
        route = caretaker_ensure_path(engine)
        # The ROUTE names the engine surface; the BODY names which model it should serve.
        # Caretaker resolves that model's engine from the id, so a bare name falls back to
        # the entry's ``default_engine`` — and an ``engines`` entry whose default is strata
        # then refuses `/ensure` even though the request asked for its llama variant
        # (measured 2026-12-10 13:55Z, caretaker#69). Sending the suffix Guardian already
        # resolved keeps the routing decision and caretaker's resolution the same fact.
        payload: dict[str, Any] = {
            "model": f"{model}@{engine}" if engine_is_explicit and engine else model
        }
        if enable_vision is not None:
            payload["enable_vision"] = bool(enable_vision)
        if context_hint is not None:
            payload["context_hint"] = int(context_hint)
        try:
            resp = await self._client.post(
                f"{self._management_url}{route}",
                json=payload,
                headers=self._headers(),
                timeout=self._activation_timeout(),
            )
        except httpx.HTTPError as exc:
            # WARNING, not ERROR: this still includes a daemon that is busy or
            # restarting.  The activation deadline covers a cold start, so a
            # timeout here means the engine did NOT reach readiness inside the
            # budget the operator configured — the runtime turns that into the
            # typed "not ready in time" error with the measured elapsed time.
            logger.warning(
                "Caretaker %s transport error (activation): %s", route, exc
            )
            raise CaretakerUnavailable(self._management_url) from exc

        if resp.status_code == 200:
            value = await self._ok_json(resp, route)
            if isinstance(value, dict):
                # Capability is re-validated on EVERY successful /ensure: the
                # daemon may be rolled back/downgraded later, and a stale True
                # would keep switches on the remote path while restore stays
                # dormant (save runs, nothing restores) — silent
                # session-context loss.  Absence of the field disables the
                # capability again.
                self.supports_fresh_load = "fresh_load" in value
            return value

        body = _safe_json(resp)
        # The engine surface's start conflict, recognised by its CODE — the one
        # refusal whose documented repair is a release, so it must be handled
        # before the generic status branches below swallow it (it arrives as a
        # ``503`` from caretaker's Strata surface; a caller-facing ``409``
        # carrier is accepted too, because the code is what identifies it).
        #
        # ``isinstance(..., str)`` is part of the test, not a nicety: an ``error``
        # carrying an object or array (an intermediary's JSON error page, a
        # future caretaker shape) is not a code, and a frozenset membership test
        # on it raises ``TypeError: unhashable type`` — before any status
        # handling, i.e. outside the typed ``CaretakerError`` contract the
        # runtime's failure handlers rely on.
        error_code = body.get("error")
        if (
            isinstance(error_code, str)
            and error_code in START_CONFLICT_CODES
            and resp.status_code in (409, 503)
        ):
            raise CaretakerEngineStartConflict(
                model,
                engine=engine,
                code=error_code,
                status_code=resp.status_code,
                detail=str(body.get("message") or "")[:300],
            )
        # Caretaker's own wake budget expired: a START TIMEOUT, not a failed
        # load (guardian#226).  Recognised by its flat machine-readable code
        # before the generic 503 branch turns every other 503 into
        # ``CaretakerModelLoadFailed`` — the runtime's retry-once decision
        # (``ensure_backend``) needs the distinction, and the client must never
        # see "failed to load model" for a start that merely stopped waiting.
        if (
            resp.status_code == 503
            and isinstance(error_code, str)
            and error_code in WAKE_TIMEOUT_CODES
        ):
            raise CaretakerStartTimedOut(
                model,
                error_code,
                detail=str(body.get("message") or ""),
            )
        # ``404 model_not_found`` is the llama route's contract. An engine route
        # answers a model it cannot serve with ``422`` (or a typed ``409`` for a
        # model owned by another engine), so a 404 there means the ROUTE is
        # missing — a caretaker that predates #53, or a wrong management_url —
        # and reporting it as "unknown model" would send the operator after the
        # wrong thing. That case falls through to the unexpected-status branch:
        # typed, and the local fallback stays forbidden.
        if resp.status_code == 404 and route == "/ensure":
            raise CaretakerModelNotFound(model)
        if resp.status_code == 503:
            # The caretaker error body is top-level:
            #   {"error": "model_load_failed"|"vram_limit_exceeded", ...} on the
            #   llama route, a flat engine code (e.g. "strata_wake_timeout") on
            #   an engine route, with "message" in both cases.
            if error_code == "vram_limit_exceeded":
                raise CaretakerVramExceeded(model)
            crash_details = body.get("crash_details") if isinstance(body, dict) else None
            raise CaretakerModelLoadFailed(model, crash_details)
        if resp.status_code == 422:
            raise CaretakerInvalidRequest()
        # Unexpected status → treat as unavailable so the gateway never claims
        # success from an unknown caretaker response.  The status is carried
        # on the exception so the runtime can tell "daemon gone" (transport)
        # from "daemon alive but rejected the gateway" (e.g. 401/403 after a
        # key rotation, or the 409 a model lands on when it is sent to another
        # engine's route) and refuse the local-lifecycle fallback for the latter.
        logger.error(
            "Caretaker %s unexpected status %s: %s",
            route,
            resp.status_code,
            _safe_body_text(resp),
        )
        raise CaretakerUnavailable(self._management_url, status_code=resp.status_code)

    async def unload(self) -> dict:
        """POST /unload — idempotent-safe unload.

        ``200`` is always ok (including the caretaker-side "already unloaded"
        no-op second call).  ``500 unload_failed`` raises :class:`CaretakerUnloadFailed`.
        """
        try:
            resp = await self._client.post(
                f"{self._management_url}/unload",
                headers=self._headers(),
                timeout=self._request_timeout(),
            )
        except httpx.HTTPError as exc:
            logger.error("Caretaker /unload transport error: %s", exc)
            raise CaretakerUnavailable(self._management_url) from exc

        if resp.status_code == 200:
            return await self._ok_json(resp, "/unload")
        if resp.status_code in (401, 403, 404):
            # The daemon rejected our credentials (missing/mismatched
            # CARETAKER_KEY — e.g. multi-host/non-loopback where the daemon
            # requires Bearer auth) or the endpoint is missing (older daemon /
            # wrong management_url path).  The unload was NOT processed.
            # Classify as availability (not a definitive refusal) so callers
            # fall back to the idempotent local unload — otherwise a key
            # misconfiguration or deployment mismatch silently disables VRAM
            # freeing (review: possible bug).
            logger.error(
                "Caretaker /unload not processed (status %s): %s — check CARETAKER_KEY/management_url",
                resp.status_code,
                _safe_body_text(resp),
            )
            raise CaretakerUnavailable(self._management_url, status_code=resp.status_code)
        logger.error("Caretaker /unload failed (status %s): %s", resp.status_code, _safe_body_text(resp))
        raise CaretakerUnloadFailed()

    async def release(self, engine: str | None = None) -> dict:
        """POST the engine's release route — stop it and free its VRAM.

        ``engine`` selects the control surface exactly like :meth:`ensure` (one
        route per engine): llama keeps ``/unload``, every other engine owns
        ``/<engine>/release`` (caretaker's Strata contract: "stop the engine,
        freeing its VRAM; idempotent"). The body is an empty JSON object — the
        engine route takes no parameters, and ``{}`` keeps the request an
        explicit JSON document instead of a body-less POST an intermediary may
        rewrite.

        This is a DESTRUCTIVE call: an engine that is warm is stopped. Callers
        must only reach it from the typed start conflict
        (:class:`CaretakerEngineStartConflict`), never from an unrelated
        rejection — that distinction is the whole safety property.

        ``200`` returns the caretaker response dict, whose ``model`` names the
        profile the daemon released (its ``_snapshot(up=False)`` report) when it
        can prove one. A typed ``503`` raises :class:`CaretakerReleaseFailed`
        with the daemon's code, and any other unexpected status fails closed the
        same way; 401/403/404 stay :class:`CaretakerUnavailable` (the release was
        NOT processed — bad key, missing route, wrong management_url); transport
        failures are :class:`CaretakerUnavailable`.

        A stop is bounded by the adapter's own budget (tens of seconds), so it can
        outlive the shared ``caretaker.client_timeout_seconds`` window; that
        surfaces as :class:`CaretakerUnavailable` (a transport timeout) while the
        daemon keeps stopping the engine. Callers must treat it as "not confirmed",
        never as "the engine is still serving".
        """
        route = caretaker_release_path(engine)
        try:
            resp = await self._client.post(
                f"{self._management_url}{route}",
                json={},
                headers=self._headers(),
                timeout=self._request_timeout(),
            )
        except httpx.HTTPError as exc:
            logger.error("Caretaker %s transport error: %s", route, exc)
            raise CaretakerUnavailable(self._management_url) from exc

        if resp.status_code == 200:
            return await self._ok_json(resp, route)
        body = _safe_json(resp)
        code = body.get("error") if isinstance(body.get("error"), str) else None
        message = str(body.get("message") or "")[:300]
        if resp.status_code in (401, 403, 404):
            # Not processed: the daemon rejected our credentials or the route
            # does not exist (older daemon / wrong management_url). Classified
            # as availability so a caller can tell it from a stop that ran and
            # failed, exactly like /unload.
            logger.error(
                "Caretaker %s not processed (status %s): %s — check "
                "CARETAKER_KEY/management_url",
                route,
                resp.status_code,
                _safe_body_text(resp),
            )
            raise CaretakerUnavailable(self._management_url, status_code=resp.status_code)
        logger.error(
            "Caretaker %s failed (status %s): %s",
            route,
            resp.status_code,
            _safe_body_text(resp),
        )
        raise CaretakerReleaseFailed(
            engine=engine,
            code=code,
            status_code=resp.status_code,
            message=message,
        )

    async def status(self, *, timeout: float | None = None) -> dict:
        """GET /status — return the caretaker runtime status dict.

        ``timeout`` overrides the configured control-API timeout for this one
        read.  The backend-death observation (issue #34) uses a shorter window
        so a hung daemon cannot stall the dashboard's status poll; every other
        caller keeps the live ``caretaker.client_timeout_seconds`` budget.
        """
        request_timeout = (
            httpx.Timeout(timeout) if timeout is not None else self._request_timeout()
        )
        try:
            resp = await self._client.get(
                f"{self._management_url}/status",
                headers=self._headers(),
                timeout=request_timeout,
            )
        except httpx.HTTPError as exc:
            logger.error("Caretaker /status transport error: %s", exc)
            raise CaretakerUnavailable(self._management_url) from exc
        if resp.status_code != 200:
            logger.error("Caretaker /status failed (status %s): %s", resp.status_code, _safe_body_text(resp))
            raise CaretakerUnavailable(self._management_url, status_code=resp.status_code)
        return await self._ok_json(resp, "/status")

    async def close(self) -> None:
        """Close the underlying httpx client."""
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.close()

    async def _ok_json(self, resp: httpx.Response, endpoint: str) -> dict:
        """Parse a 200 response defensively.

        A caretaker 200 whose body is not a JSON dict (empty body, or an
        HTML/error page returned by an intermediary) must not surface as
        ``ValueError`` — callers only catch :class:`CaretakerError`, so this
        would leak as an HTTP 500 instead of the intended 503 mapping.  Any
        non-dict body is treated as :class:`CaretakerUnavailable`.
        """
        try:
            value = resp.json()
        except ValueError:
            logger.error("Caretaker %s returned non-JSON 200 body", endpoint)
            raise CaretakerUnavailable(self._management_url, status_code=200) from None
        if not isinstance(value, dict):
            logger.error("Caretaker %s returned non-dict 200 body: %r", endpoint, value)
            raise CaretakerUnavailable(self._management_url, status_code=200)
        return value


def _safe_json(resp: httpx.Response) -> dict:
    try:
        value = resp.json()
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _safe_body_text(resp: httpx.Response) -> str:
    try:
        return (resp.text or "")[:300]
    except Exception:  # noqa: BLE001 - defensive: never fail on body reading
        return ""


def build_caretaker_client(config: dict) -> CaretakerClient:
    """Build a :class:`CaretakerClient` from the gateway provider config.

    Resolution order:
    - ``management_url``: from the local provider document
      (``config/providers/ai-kvm2-local.settings.yaml``; ``CONFIG["providers"][...]``),
      ``${VAR}``-expanded.  Mandatory — a missing value raises ``ValueError``.
    - ``api_key``: ``CARETAKER_KEY`` env-only (never from YAML).  ``None`` when
      absent (the client then sends no Authorization header and logs a warning).

    The key must come from the gateway's own secret source (``.env`` loaded
    early by ``app.main.load_dotenv``); it is never committed to
    ``config/providers/*.settings.yaml`` — those are tracked and a Bearer key
    read from them would leak over the LAN in cleartext (review: sensitive
    key over cleartext).  A non-loopback ``management_url`` (multi-host F5)
    therefore also requires ``CARETAKER_KEY`` to be set explicitly; without it
    the client simply sends no Authorization header and the caretaker 401s.
    """
    providers = config.get("providers") or {}
    local_doc = None
    local_name = None

    def _is_local(name: str, doc: dict) -> bool:
        return name.endswith("-local") or bool(doc.get("local"))

    def _is_this_host(mgmt: str) -> bool:
        """True when the management_url binds THIS host: loopback, or the
        host's own hostname / resolved LAN IP (F5 deploys reach the local
        caretaker via e.g. http://192.168.1.G:11441, which is NOT loopback).
        This prevents dict order from sending lifecycle commands (/unload) to
        a different GPU host's caretaker once a second local provider exists."""
        if mgmt.startswith(
            ("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost")
        ):
            return True
        host = mgmt.split("://", 1)[-1].split(":", 1)[0].split("/", 1)[0].lower()
        if not host:
            return False
        try:
            hostname, aliases, ips = socket.gethostbyname_ex(socket.gethostname())
        except OSError:
            return False
        own = {hostname.lower(), *(a.lower() for a in aliases), *(ip.lower() for ip in ips)}
        return host in own

    # Pass 1: prefer a local provider whose management_url binds THIS host —
    # this is the gateway's own caretaker (ai-kvm-2 talks to its own daemon,
    # never to a Windows/remote GPU host, for lifecycle execution).  Loopback
    # OR this host's hostname/LAN-IP.  Dict ordering must not decide which
    # caretaker the gateway unloads (F5 multi-host: ai-kvm2-local vs a future
    # windows-gpu-local).
    for name, doc in providers.items():
        doc = doc or {}
        if not _is_local(name, doc):
            continue
        mgmt = _expand_env(str(doc.get("management_url", "")))
        if _is_this_host(mgmt):
            local_doc, local_name = doc, name
            break
    # Pass 2 (single-provider fallback): when none of the local providers binds
    # THIS host (e.g. /etc/hosts maps the hostname to 127.0.1.1 instead of the
    # LAN IP), a single local provider is unambiguous.  But with MULTIPLE local
    # providers none binding this host, dict order must never decide which GPU
    # host's caretaker receives lifecycle commands (and possibly CARETAKER_KEY)
    # — fail closed instead (review: possible issue).
    if local_doc is None:
        local_candidates = [
            (name, doc or {}) for name, doc in providers.items() if _is_local(name, doc or {})
        ]
        if len(local_candidates) == 1:
            local_name, local_doc = local_candidates[0]
        elif len(local_candidates) > 1:
            raise ValueError(
                "Multiple local providers configured and none binds this host; "
                "refusing to pick one by dict order (check management_url and "
                "host/IP resolution)."
            )
    if local_name is not None:
        logger.info(
            "Caretaker client uses local provider %s (%s)",
            local_name,
            _expand_env(str((local_doc or {}).get("management_url", ""))),
        )

    management_url = _expand_env(str((local_doc or {}).get("management_url") or "")) if local_doc else ""
    if not management_url:
        raise ValueError(
            "management_url is missing for the local provider; add it to "
            "config/providers/*-local.settings.yaml so the gateway can reach the caretaker."
        )

    # Secret resolution: env-only (CARETAKER_KEY).  No YAML fallback — a
    # caretaker_key in a tracked provider file would leak the Bearer secret
    # over the LAN and violate the secrets rule (review: sensitive key over
    # cleartext).
    api_key = _expand_env(os.environ.get("CARETAKER_KEY", "")).strip() or None

    # Fail closed (review: sensitive key): never send the Bearer secret over
    # cleartext HTTP to a foreign host (F5 multi-host LAN addresses like
    # http://192.168.1.x:11441).  THIS host's caretaker — loopback or the own
    # hostname/LAN-IP (per _is_this_host) — stays allowed; anything else with a
    # key configured raises instead of leaking the key on the wire.
    if api_key and management_url.lower().startswith("http://") and not _is_this_host(management_url):
        raise ValueError(
            "Refusing to send CARETAKER_KEY over cleartext http to non-loopback "
            f"management_url {management_url}; use https:// or a loopback address."
        )

    return CaretakerClient(
        management_url=management_url, api_key=api_key, credential_owner=local_name
    )
