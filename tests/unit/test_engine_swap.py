"""Engine swap: a start conflict releases the warm engine, then retries once.

Measured defect (2026-12-09): two catalogue entries share ONE Strata engine on
port 11460 and only one can be warm (~24.2 GiB each on a 28 GiB host).  Asking
Guardian for the other model made the activation path POST ``/strata/ensure``,
caretaker answered its typed ``strata_start_conflict`` (caretaker's remedy is
literally "release, then ensure") and Guardian surfaced that as an error.  A
model switch through the gateway was therefore impossible without an operator.

Operator decision (2026-12-09, verbatim): "als guardian een ander model
aanspreekt via dezelfde caretaker, dan moet het oude model/profiel unloaden, en
het andere profiel/model geladen worden".

Contract pinned here:

* ONLY the typed start conflict (``strata_start_conflict``) triggers a swap;
  every other rejection — including a ``409`` for another reason — keeps
  today's typed failure and touches no engine (killing a running engine because
  of an unrelated 400/500 is the failure mode this must not introduce);
* the swap is bounded: exactly one release and ONE retry of the ensure, never a
  retry loop;
* it is serialised: a second request during a swap neither releases again nor
  starts a second swap — it waits, then re-ensures into the engine the first
  request started;
* fail closed: a failed release or a failed retry raises a typed error naming
  the FAILED STAGE, so the client never sees a silent success or a half-swapped
  engine reported as healthy;
* the swap is logged as one greppable line naming BOTH models, so a
  measurement can tell a swap happened.

The caretaker here is a hermetic stand-in behind ``httpx.MockTransport``: by
default a state machine that mirrors the real surface (``/strata/ensure``
refuses another model while one is warm, ``/strata/release`` frees it), and for
error cases a scripted responder.  It records ``(method, path, status)`` in call
order, so the tests assert the exact call sequence rather than just the final
status.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.engine.manager import ModelLoadError
from app.gateway import caretaker_runtime as crt
from app.gateway.caretaker_client import CaretakerClient

STRATA_URL = "http://127.0.0.1:11460/v1"
LLAMA_URL = "http://127.0.0.1:11440/v1"
MANAGEMENT_URL = "http://caretaker.test:11441"

ENGINE = "strata"
# The two catalogue entries that share the one engine: the normal qwen4 profile
# and the Loop variant.  Only one can be warm at a time.
WARM_MODEL = "qwen4-35b-a3b"
REQUESTED_MODEL = "qwen4-35b-a3b-loop"

CONFLICT_CODE = "strata_start_conflict"


def _conflict_body(running: str = WARM_MODEL, wanted: str = REQUESTED_MODEL) -> dict:
    """The real ``strata_start_conflict`` body (caretaker's top-level shape)."""
    return {
        "error": CONFLICT_CODE,
        "message": (
            f"this caretaker started the engine for model {running!r} "
            f"(profile '/state/strata/{running}.profile.json'); release it "
            f"before starting model {wanted!r} "
            f"(profile '/state/strata/{wanted}.profile.json')"
        ),
    }


def _ensure_body(model: str, *, already_running: bool = False) -> dict:
    """``POST /strata/ensure`` 200 body, as caretaker actually returns it."""
    return {
        "engine": ENGINE,
        "up": True,
        "pid": None,
        "candidates": [model],
        "configured": True,
        "model": model,
        "profile": f"/state/strata/{model}.profile.json",
        "profile_source": "model",
        "idle_seconds": 600.0,
        "idle_error": None,
        "ok": True,
        "already_running": already_running,
    }


def _release_body(released: str | None) -> dict:
    """``POST /strata/release`` 200 body (caretaker's ``_snapshot(up=False)``)."""
    return {
        "engine": ENGINE,
        "up": False,
        "pid": None,
        "candidates": [WARM_MODEL, REQUESTED_MODEL],
        "configured": False,
        "model": released,
        "profile": None if released is None else f"/state/strata/{released}.profile.json",
        "profile_source": "model" if released else "env",
        "idle_seconds": 600.0,
        "idle_error": None,
        "ok": True,
    }


def _stopped_body() -> dict:
    return {
        "error": "strata_stop_failed",
        "message": "strata did not stop: process group survived SIGKILL",
    }


def _wake_timeout_body() -> dict:
    return {"error": "strata_wake_timeout", "message": "strata did not become ready within 120s"}


class _FakeCaretaker:
    """Caretaker's strata surface behind ``httpx.MockTransport``.

    Two modes:

    * ``ensure_script`` given — the ensures are answered from that list, in
      order (error cases and exact boundedness).  An extra ensure raises, so a
      retry loop cannot pass silently.
    * otherwise — a state machine: ``warm`` is the model currently served
      (``None`` = down).  An ensure for another model is refused with the real
      ``strata_start_conflict`` body, exactly like caretaker's
      ``_refuse_target_switch``; a release frees the engine and reports which
      model it released, exactly like ``_snapshot(up=False)``.
    """

    def __init__(
        self,
        *,
        warm: str | None = WARM_MODEL,
        release_status: int = 200,
        ensure_script: list[tuple[int, dict]] | None = None,
    ) -> None:
        self.warm = warm
        self.release_status = release_status
        self.ensure_script = list(ensure_script) if ensure_script is not None else None
        self.calls: list[tuple[str, str, int]] = []
        self.released_models: list[str | None] = []
        self.release_bodies: list[dict] = []
        self.ensure_bodies: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        # A real yield point: concurrent callers interleave exactly like they
        # would against the daemon (the swap lock is what serialises them).
        await asyncio.sleep(0)
        path = request.url.path
        body = json.loads(request.content or b"{}")
        if path == "/strata/ensure":
            self.ensure_bodies.append(body)
            status, payload = self._ensure(body.get("model"))
        elif path == "/strata/release":
            self.release_bodies.append(body)
            status, payload = self._release()
        else:  # pragma: no cover - a wrong route is a test bug, not a case
            raise AssertionError(f"unexpected caretaker call: {request.method} {path}")
        self.calls.append((request.method, path, status))
        return httpx.Response(status, json=payload)

    def _ensure(self, model: str | None) -> tuple[int, dict]:
        if self.ensure_script is not None:
            if not self.ensure_script:
                raise AssertionError("unexpected extra /strata/ensure (retry loop?)")
            return self.ensure_script.pop(0)
        if self.warm is not None and self.warm != model:
            return 503, _conflict_body(self.warm, model or "")
        already_running = self.warm == model
        self.warm = model
        return 200, _ensure_body(model or "", already_running=already_running)

    def _release(self) -> tuple[int, dict]:
        if self.release_status != 200:
            return self.release_status, _stopped_body()
        released = self.warm
        self.released_models.append(released)
        self.warm = None
        return 200, _release_body(released)

    def client(self) -> CaretakerClient:
        return CaretakerClient(
            management_url=MANAGEMENT_URL,
            api_key="secret",
            _transport=httpx.MockTransport(self),
        )

    @property
    def release_calls(self) -> list[tuple[str, str, int]]:
        return [call for call in self.calls if call[1] == "/strata/release"]

    @property
    def ensure_calls(self) -> list[tuple[str, str, int]]:
        return [call for call in self.calls if call[1] == "/strata/ensure"]


def _manager() -> SimpleNamespace:
    """The ModelManager surface the activation path touches, in memory only."""
    models = {
        WARM_MODEL: {"engines": {ENGINE: {}}, "default_engine": ENGINE},
        REQUESTED_MODEL: {"engines": {ENGINE: {}}, "default_engine": ENGINE},
    }
    return SimpleNamespace(
        models=models,
        is_switch_allowed=Mock(return_value=True),
        resolve_model=Mock(side_effect=lambda name: name),
        current_runtime_uses_mmproj=Mock(return_value=False),
        current_model=WARM_MODEL,
        save_current_context=AsyncMock(),
        restore_current_context=AsyncMock(),
        mark_loaded_by_caretaker=Mock(),
        backend_serves_model=AsyncMock(return_value=False),
        backend_health_ok=AsyncMock(return_value=False),
        _config_drifted=Mock(return_value=False),
    )


@pytest.fixture(autouse=True)
def _reset_runtime_state():
    """Reset the runtime's module-global state (dependencies + swap bookkeeping).

    ``getattr`` keeps the fixture from masking the behaviour under test on a
    head that has no swap state: the tests must fail on the missing swap, not on
    the fixture.
    """
    crt.init(model_manager=None, caretaker_client=None)
    getattr(crt, "_swap_locks", {}).clear()
    getattr(crt, "_swap_generations", {}).clear()
    yield
    crt.init(model_manager=None, caretaker_client=None)
    getattr(crt, "_swap_locks", {}).clear()
    getattr(crt, "_swap_generations", {}).clear()


def _wire(fake: _FakeCaretaker) -> SimpleNamespace:
    manager = _manager()
    crt.init(model_manager=manager, caretaker_client=fake.client())
    return manager


async def _activate(model: str = REQUESTED_MODEL) -> str:
    """Run the activation path exactly as the request hotpath does."""
    return await crt.ensure_backend(
        model=model,
        engine=ENGINE,
        local_fallback=AsyncMock(),
    )


# ── the swap itself ──────────────────────────────────────────────────


async def test_a_start_conflict_swaps_and_succeeds_with_the_exact_sequence() -> None:
    """The whole point: ensure → conflict → release → ensure → 200.

    The recorded sequence is the evidence — a passing final status alone could
    also come from a restart or a lucky retry.
    """
    fake = _FakeCaretaker()
    manager = _wire(fake)

    result = await _activate()

    assert result == "remote"
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),
        ("POST", "/strata/release", 200),
        ("POST", "/strata/ensure", 200),
    ]
    # The release reported the warm profile, and the retry asked for the
    # requested model — not a repeat of the model that was just released.
    assert fake.released_models == [WARM_MODEL]
    assert [body["model"] for body in fake.ensure_bodies] == [
        REQUESTED_MODEL,
        REQUESTED_MODEL,
    ]
    assert fake.warm == REQUESTED_MODEL
    # The swap ends exactly like a normal remote ensure: the requested model is
    # mirrored into the gateway state, so the request forwards to the engine.
    manager.mark_loaded_by_caretaker.assert_called_once_with(
        REQUESTED_MODEL, enable_vision=False, context_hint=None, llama_launch=False
    )


async def test_a_start_conflict_carried_as_a_409_still_swaps() -> None:
    """The conflict is recognised by its CODE, whichever status carries it.

    The issue reported this refusal as ``409``; caretaker's own strata surface
    answers ``503`` for every ``StrataLifecycleError`` (``caretaker/server.py``).
    Keying the swap on the status alone would either never fire or fire on
    unrelated 409s; the typed code is the discriminator, and both carriers
    reach the same bounded swap.
    """
    fake = _FakeCaretaker(
        ensure_script=[(409, _conflict_body()), (200, _ensure_body(REQUESTED_MODEL))]
    )
    _wire(fake)

    result = await _activate()

    assert result == "remote"
    assert fake.calls == [
        ("POST", "/strata/ensure", 409),
        ("POST", "/strata/release", 200),
        ("POST", "/strata/ensure", 200),
    ]


# ── everything else keeps today's behaviour ──────────────────────────


async def test_another_409_keeps_the_typed_failure_and_releases_nothing() -> None:
    """A 409 for a different reason is not a license to kill the engine.

    ``model_engine_not_served`` means "wrong route", ``model_entry_not_launchable``
    means "bad entry", ``strata_engine_running`` means "the other engine holds
    the GPU": none is repaired by unloading a healthy engine, and that
    unrelated-rejection release is precisely the failure mode to avoid.
    """
    bodies = (
        {
            "error": "model_engine_not_served",
            "message": "use POST /strata/ensure for it",
            "serve_route": "/strata/ensure",
        },
        {"error": "model_entry_not_launchable", "message": "no launch spec"},
        {"error": "strata_engine_running", "message": "the other engine holds the GPU"},
    )
    for body in bodies:
        fake = _FakeCaretaker(ensure_script=[(409, body)])
        _wire(fake)

        with pytest.raises(ModelLoadError) as excinfo:
            await _activate()

        assert "409" in str(excinfo.value), body["error"]
        assert fake.calls == [("POST", "/strata/ensure", 409)], body["error"]


async def test_a_server_error_keeps_the_typed_failure_and_releases_nothing() -> None:
    """A 500 must never turn into a destructive release."""
    fake = _FakeCaretaker(ensure_script=[(500, {"detail": "boom"})])
    _wire(fake)

    with pytest.raises(ModelLoadError) as excinfo:
        await _activate()

    assert "500" in str(excinfo.value)
    assert fake.calls == [("POST", "/strata/ensure", 500)]


async def test_a_different_503_code_keeps_the_load_failed_mapping() -> None:
    """A non-conflict 503 that is a real failed load keeps its mapping.

    Pinned: the pre-existing engine-503 mapping is ``ModelLoadError`` with the
    model named, and this change must not alter it.  Caretaker's own wake timeout
    is the one typed 503 exception (see the next test).
    """
    fake = _FakeCaretaker(
        ensure_script=[(503, {"error": "model_load_failed", "message": "start failed"})]
    )
    _wire(fake)

    with pytest.raises(ModelLoadError) as excinfo:
        await _activate()

    assert type(excinfo.value) is ModelLoadError  # not an EngineSwapError
    assert REQUESTED_MODEL in str(excinfo.value)
    assert fake.release_calls == []


async def test_a_wake_timeout_retries_once_and_is_not_a_start_conflict() -> None:
    """A caretaker wake timeout is a START TIMEOUT, never a swap trigger.

    The daemon stopped the unready start and stopped waiting for readiness; that
    is not a warm-engine start conflict, so no release may run.  The ensure is
    retried once inside the remaining activation deadline; a second wake timeout
    surfaces as the typed ``ModelStartTimeout`` (a ``ModelLoadError``), never an
    ``EngineSwapError`` and never "failed to load model".
    """
    fake = _FakeCaretaker(
        ensure_script=[(503, _wake_timeout_body()), (503, _wake_timeout_body())]
    )
    _wire(fake)

    with pytest.raises(crt.ModelStartTimeout) as excinfo:
        await _activate()

    error = excinfo.value
    assert isinstance(error, ModelLoadError)
    assert "start timed out" in str(error)
    assert "failed to load model" not in str(error)
    assert fake.release_calls == []
    assert len(fake.ensure_calls) == 2, "the wake timeout, then ONE retry"


async def test_the_happy_path_issues_no_release() -> None:
    """A warm engine already serving the requested model is adopted as it is."""
    fake = _FakeCaretaker(warm=REQUESTED_MODEL)
    _wire(fake)

    result = await _activate()

    assert result == "remote"
    assert fake.calls == [("POST", "/strata/ensure", 200)]
    assert fake.release_calls == []


# ── fail closed, naming the stage ────────────────────────────────────


async def test_a_release_failure_fails_closed_naming_the_release_stage() -> None:
    """Release failed → typed error, no retry, no success claim."""
    fake = _FakeCaretaker(release_status=503, ensure_script=[(503, _conflict_body())])
    manager = _wire(fake)

    with pytest.raises(crt.EngineSwapError) as excinfo:
        await _activate()

    error = excinfo.value
    assert error.stage == "release"
    assert error.engine == ENGINE
    assert error.model == REQUESTED_MODEL
    assert error.released is None
    # One ensure + one release attempt: the retry must NOT run on a half-swapped
    # engine (the script would raise on a third call as well).
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),
        ("POST", "/strata/release", 503),
    ]
    assert "strata_stop_failed" in str(error)
    # A half-swapped engine is never reported as healthy: the gateway must not
    # stamp the requested model as loaded.
    manager.mark_loaded_by_caretaker.assert_not_called()


async def test_a_failed_retry_fails_closed_naming_the_ensure_stage() -> None:
    """The release worked, the start failed → typed error naming the retry.

    The second ensure answers a genuine failed start (``strata_start_failed``),
    not caretaker's wake timeout: a wake timeout is retried once by the
    activation path (see the wake-timeout swap tests below).
    """
    fake = _FakeCaretaker(
        ensure_script=[
            (503, _conflict_body()),
            (503, {"error": "strata_start_failed", "message": "engine start failed"}),
        ]
    )
    manager = _wire(fake)

    with pytest.raises(crt.EngineSwapError) as excinfo:
        await _activate()

    error = excinfo.value
    assert error.stage == "ensure"
    assert error.released == WARM_MODEL
    assert "the ensure stage" in str(error)
    assert WARM_MODEL in str(error)  # what was freed stays visible
    manager.mark_loaded_by_caretaker.assert_not_called()
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),
        ("POST", "/strata/release", 200),
        ("POST", "/strata/ensure", 503),
    ]


async def test_swap_post_release_wake_timeout_retries_once_as_a_plain_ensure() -> None:
    """A wake timeout on the swap's cold ensure still gets the single retry.

    The release succeeded, the post-release ensure answered caretaker's wake
    timeout, and the activation deadline still had room: the activation-level
    retry re-runs a PLAIN ensure (no second release/swap) and the request
    completes as remote (#226).
    """
    fake = _FakeCaretaker(
        ensure_script=[
            (503, _conflict_body()),
            (503, _wake_timeout_body()),
            (200, _ensure_body(REQUESTED_MODEL)),
        ]
    )
    manager = _wire(fake)

    result = await _activate()

    assert result == "remote"
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),
        ("POST", "/strata/release", 200),
        ("POST", "/strata/ensure", 503),
        ("POST", "/strata/ensure", 200),
    ]
    assert len(fake.release_calls) == 1, "one release, never a second swap"
    manager.mark_loaded_by_caretaker.assert_called_once()


async def test_swap_post_release_wake_timeout_twice_reports_typed_start_timeout() -> None:
    """The swap's cold ensure wake timeout gets ONE retry; a second is final."""
    fake = _FakeCaretaker(
        ensure_script=[
            (503, _conflict_body()),
            (503, _wake_timeout_body()),
            (503, _wake_timeout_body()),
        ]
    )
    manager = _wire(fake)

    with pytest.raises(crt.ModelStartTimeout) as excinfo:
        await _activate()

    error = excinfo.value
    assert isinstance(error, ModelLoadError)
    assert not isinstance(error, crt.EngineSwapError)
    assert "start timed out" in str(error)
    assert "failed to load model" not in str(error)
    assert len(fake.ensure_calls) == 3, "conflict, cold ensure, ONE immediate retry"
    assert len(fake.release_calls) == 1
    manager.mark_loaded_by_caretaker.assert_not_called()


async def test_swap_post_release_wake_timeout_without_budget_is_not_retried(
    monkeypatch,
) -> None:
    """No remaining activation budget: the swap's wake timeout is not retried."""
    monkeypatch.setattr(crt, "activation_deadline_seconds", lambda: 10.0)
    fake = _FakeCaretaker(
        ensure_script=[
            (503, _conflict_body()),
            (503, _wake_timeout_body()),
        ]
    )
    manager = _wire(fake)
    ticks = iter([1000.0, 1010.0])
    monkeypatch.setattr(crt, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    with pytest.raises(crt.ModelStartTimeout) as excinfo:
        await _activate()

    assert "start timed out" in str(excinfo.value)
    assert len(fake.ensure_calls) == 2, "conflict + cold ensure, no retry"
    assert len(fake.release_calls) == 1
    manager.mark_loaded_by_caretaker.assert_not_called()


async def test_swap_wake_retry_conflict_is_wrapped_as_ensure_stage_swap_error() -> None:
    """A conflict on the post-swap wake retry is still a typed swap failure.

    Another request can warm a different profile in the gap after the swap's
    wake timeout.  The plain retry then conflicts; that must surface as the
    same ensure-stage :class:`EngineSwapError` shape `_swap_engine` produces
    (not a bare ``ModelLoadError``), with ``released=None`` and NO second
    release/swap.
    """
    fake = _FakeCaretaker(
        ensure_script=[
            (503, _conflict_body()),
            (503, _wake_timeout_body()),
            (503, _conflict_body()),
        ]
    )
    manager = _wire(fake)

    with pytest.raises(crt.EngineSwapError) as excinfo:
        await _activate()

    error = excinfo.value
    assert type(error) is crt.EngineSwapError
    assert error.stage == "ensure"
    assert error.engine == ENGINE
    assert error.model == REQUESTED_MODEL
    assert error.released is None
    assert "the ensure stage" in str(error)
    assert REQUESTED_MODEL in str(error)
    assert len(fake.release_calls) == 1, "no second release/swap"
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),
        ("POST", "/strata/release", 200),
        ("POST", "/strata/ensure", 503),
        ("POST", "/strata/ensure", 503),
    ]
    manager.mark_loaded_by_caretaker.assert_not_called()


async def test_a_second_conflict_on_the_retry_is_not_retried_again() -> None:
    """One swap attempt, never a loop.

    A retry that conflicts again means something else owns the engine now.  The
    answer is a typed failure, not another release — repeating release/ensure
    would let one request unload another request's freshly started engine.
    """
    fake = _FakeCaretaker(
        ensure_script=[(503, _conflict_body()), (503, _conflict_body())]
    )
    manager = _wire(fake)

    with pytest.raises(crt.EngineSwapError) as excinfo:
        await _activate()

    assert excinfo.value.stage == "ensure"
    manager.mark_loaded_by_caretaker.assert_not_called()
    assert len(fake.release_calls) == 1
    assert len(fake.ensure_calls) == 2  # the conflict, then ONE retry


async def test_a_failed_swap_never_runs_the_local_lifecycle() -> None:
    """Even a failed swap keeps the daemon as the only controller.

    The caretaker owns this engine (it is warm and its surface answered), so a
    local ``load()``/``switch_model()`` would race a second controller on the same
    GPU and launch-args file. The typed failure is the safe outcome — the exact
    invariant every other caretaker rejection already preserves.
    """
    fake = _FakeCaretaker(release_status=503, ensure_script=[(503, _conflict_body())])
    _wire(fake)
    fallback = AsyncMock()

    with pytest.raises(crt.EngineSwapError):
        await crt.ensure_backend(
            model=REQUESTED_MODEL, engine=ENGINE, local_fallback=fallback
        )

    fallback.assert_not_awaited()


# ── concurrency ──────────────────────────────────────────────────────


async def test_two_concurrent_requests_release_once_and_both_succeed() -> None:
    """A second request during a swap must not release (or swap) again.

    Both callers ask for the same model while the other one is warm.  The winner
    performs the swap; the waiter must re-ensure into the engine the winner just
    started instead of unloading it and starting it a second time — otherwise
    two concurrent requests cost two 24 GiB load cycles and can leave the engine
    down.
    """
    fake = _FakeCaretaker()
    _wire(fake)

    first, second = await asyncio.gather(_activate(), _activate())

    assert (first, second) == ("remote", "remote")
    assert fake.released_models == [WARM_MODEL], "exactly one release"
    assert len(fake.release_calls) == 1
    assert fake.warm == REQUESTED_MODEL
    # Both callers were satisfied by an ensure that returned 200; the waiter's
    # retry did not ask for a release.
    assert [call[2] for call in fake.ensure_calls].count(200) == 2
    assert len(fake.ensure_calls) == 4  # 2 conflicts + 2 served ensures


# ── the log line is evidence ─────────────────────────────────────────


async def test_the_swap_logs_one_greppable_line_naming_both_models(caplog) -> None:
    """The log line is how a measurement sees that a swap happened.

    Stable tag (``ENGINE_SWAP``) plus the two model names on one line: a grep
    must find the event and both identities without parsing prose.
    """
    fake = _FakeCaretaker()
    _wire(fake)

    with caplog.at_level(logging.INFO, logger="Guardian"):
        await _activate()

    swaps = [
        record.getMessage()
        for record in caplog.records
        if "ENGINE_SWAP" in record.getMessage()
    ]
    assert len(swaps) == 1, swaps
    line = swaps[0]
    assert f"engine={ENGINE}" in line
    assert f"released={WARM_MODEL}" in line
    assert f"started={REQUESTED_MODEL}" in line
    assert CONFLICT_CODE in line


async def test_a_failed_swap_logs_the_failure_with_the_stage(caplog) -> None:
    """A failed swap is logged as a failure naming the stage — never as success."""
    fake = _FakeCaretaker(release_status=503, ensure_script=[(503, _conflict_body())])
    _wire(fake)

    with caplog.at_level(logging.INFO, logger="Guardian"):
        with pytest.raises(crt.EngineSwapError):
            await _activate()

    failures = [
        record.getMessage()
        for record in caplog.records
        if "ENGINE_SWAP" in record.getMessage()
    ]
    assert len(failures) == 1, failures
    line = failures[0]
    assert "stage=release" in line
    assert "released=none" in line
    assert f"started={REQUESTED_MODEL}" in line


# ── every exit invalidates the conflict (the stale-release race) ──────
#
# Reviewer finding on #194: when two requests observe the same conflict, the
# first can release the old model and then fail (or be cancelled) during the
# cold ensure while the daemon keeps starting it.  While the generation advanced
# only on SUCCESS, the waiter treated its original conflict as current and issued
# a SECOND destructive release against that start.  The fix advances it on every
# exit of the attempt; these tests pin the property on the RECORDED CALL
# SEQUENCE, because a status-code assertion alone cannot tell "B joined the
# in-flight start" from "B unloaded it and started it again".


class _RacingCaretaker(_FakeCaretaker):
    """Caretaker whose cold start outlives (or is cancelled inside) the client.

    The race needs a waiter that observed the conflict BEFORE the first attempt
    ended.  Events make that interleaving deterministic instead of
    timing-dependent: ``release_reached`` is set when a swap's release arrives
    (so the swap holds the lock), and the release is only ANSWERED once both
    callers have been refused with the start conflict — so the waiter has always
    read its generation before the attempt exits.

    ``cold_start`` chooses how the post-release ensure behaves:

    * ``"timeout"`` — the client times out twice (its own re-probe lands inside
      the same window) while the daemon's start keeps running, so the attempt
      ends in a typed failure and the engine comes up afterwards;
    * ``"hang"`` — the ensure never answers, so the test cancels the swap task;
      the daemon's start survives that cancellation, like caretaker's in-flight
      start;
    * ``"success"`` — the cold start completes.

    ``release_raises`` makes the FIRST release raise an unexpected exception (not
    a caretaker failure), to pin that exit too.  A release that arrives while a
    start is in flight reports the STARTING profile as what it stopped — that is
    the destructive act the old head performed on stale evidence.
    """

    def __init__(
        self,
        *,
        cold_start: str = "timeout",
        release_raises: Exception | None = None,
    ) -> None:
        super().__init__()
        self.cold_start = cold_start
        self.release_raises = release_raises
        self.cold_ensures = 0
        self.conflicts = 0
        self.starting: str | None = None
        self.release_reached = asyncio.Event()  # a swap's release arrived
        self.both_conflicted = asyncio.Event()  # both callers were refused
        self.start_parked = asyncio.Event()  # the "hang" ensure is waiting

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        path = request.url.path
        body = json.loads(request.content or b"{}")
        if path == "/strata/ensure":
            return await self._racing_ensure(body.get("model") or "")
        if path == "/strata/release":
            return await self._racing_release()
        raise AssertionError(f"unexpected caretaker call: {request.method} {path}")

    async def _racing_ensure(self, model: str) -> httpx.Response:
        if self.warm is not None and self.warm != model:
            self.calls.append(("POST", "/strata/ensure", 503))
            self.conflicts += 1
            if self.conflicts >= 2:
                # Everyone who is going to observe this conflict has observed it.
                self.both_conflicted.set()
            return httpx.Response(503, json=_conflict_body(self.warm, model))
        if self.warm == model:
            self.calls.append(("POST", "/strata/ensure", 200))
            return httpx.Response(
                200, json=_ensure_body(model, already_running=True)
            )
        # The engine is down: this is the cold start after a release.
        self.cold_ensures += 1
        if self.cold_start == "timeout" and self.cold_ensures <= 2:
            self.starting = model
            self.calls.append(("POST", "/strata/ensure", "timeout"))
            raise httpx.ReadTimeout("caretaker did not answer within 5s")
        if self.cold_start == "hang" and self.cold_ensures == 1:
            self.starting = model
            self.calls.append(("POST", "/strata/ensure", "hang"))
            self.start_parked.set()
            await asyncio.Event().wait()  # the test cancels the request
        self.warm = model
        self.starting = None
        self.calls.append(("POST", "/strata/ensure", 200))
        return httpx.Response(200, json=_ensure_body(model))

    async def _racing_release(self) -> httpx.Response:
        self.release_reached.set()
        await asyncio.wait_for(self.both_conflicted.wait(), timeout=5)
        if self.release_raises is not None:
            error, self.release_raises = self.release_raises, None
            self.calls.append(("POST", "/strata/release", "raised"))
            raise error
        # A start in flight is what this release stops — the destructive act.
        released = self.starting if self.starting is not None else self.warm
        self.released_models.append(released)
        self.warm = None
        self.starting = None
        self.calls.append(("POST", "/strata/release", 200))
        return httpx.Response(200, json=_release_body(released))


async def _race(
    fake: _RacingCaretaker,
) -> tuple[BaseException | str, BaseException | str]:
    """Run A, then B while A holds the swap lock, and return both outcomes."""
    first = asyncio.create_task(_activate())
    await asyncio.wait_for(fake.release_reached.wait(), timeout=5)
    second = asyncio.create_task(_activate())
    results = await asyncio.wait_for(
        asyncio.gather(first, second, return_exceptions=True), timeout=5
    )
    return results[0], results[1]


async def test_a_cold_start_timeout_does_not_license_a_second_release() -> None:
    """The reviewer's regression: A times out, B must not release the start again.

    A observes the conflict, releases the warm profile, and its cold ensure
    outlives the client timeout while the daemon keeps starting the requested
    model.  B observed the SAME conflict before A's attempt ended, so on the old
    head its generation test still said "current" and it released again —
    unloading the start A had just triggered (visible as
    ``released_models == [WARM_MODEL, REQUESTED_MODEL]``).

    With every exit invalidating, B passes the staleness test, joins the start
    without a release, and succeeds.  The assertion is on the recorded sequence:
    exactly ONE ``/strata/release`` call in the whole race.
    """
    fake = _RacingCaretaker(cold_start="timeout")
    _wire(fake)

    first, second = await _race(fake)

    # A fails closed (typed, stage=ensure) — never a success claim it cannot
    # verify; the daemon's start is left running for the next ensure.
    assert isinstance(first, crt.EngineSwapError)
    assert first.stage == "ensure"
    assert first.released == WARM_MODEL
    # B is satisfied by joining the in-flight start.
    assert second == "remote"
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),  # A: the start conflict
        ("POST", "/strata/ensure", 503),  # B: the same conflict, observed first
        ("POST", "/strata/release", 200),  # A: the ONE destructive call
        ("POST", "/strata/ensure", "timeout"),  # A: cold start outlives the client
        ("POST", "/strata/ensure", "timeout"),  # A: its own re-probe, same window
        ("POST", "/strata/ensure", 200),  # B: joins the start, no release
    ], "the waiter must not issue a second release after A's attempt exited"
    assert len(fake.release_calls) == 1, "exactly one release for one conflict"
    assert fake.released_models == [WARM_MODEL], "no in-flight start was unloaded"
    assert fake.warm == REQUESTED_MODEL


async def test_cancelling_a_swap_leaves_no_stale_conflict_behind() -> None:
    """Cancellation mid-swap invalidates too: B joins instead of releasing.

    A released the warm profile and its cold ensure is in flight when the request
    is cancelled (client disconnect).  The release already reached the daemon and
    nothing came back to prove the engine's state, so A's attempt must invalidate
    the conflicts observed before it exactly like a completed or failed one.  B —
    which observed the same conflict before A was cancelled — then joins the
    daemon's surviving start instead of unloading it.
    """
    fake = _RacingCaretaker(cold_start="hang")
    _wire(fake)

    cancelled = asyncio.create_task(_activate())
    await asyncio.wait_for(fake.release_reached.wait(), timeout=5)
    waiter = asyncio.create_task(_activate())
    await asyncio.wait_for(fake.start_parked.wait(), timeout=5)

    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled

    assert await asyncio.wait_for(waiter, timeout=5) == "remote"
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),  # A: the start conflict
        ("POST", "/strata/ensure", 503),  # B: the same conflict, observed first
        ("POST", "/strata/release", 200),  # A: released before it was cancelled
        ("POST", "/strata/ensure", "hang"),  # A: cancelled during the cold start
        ("POST", "/strata/ensure", 200),  # B: joins the start, no release
    ]
    assert len(fake.release_calls) == 1, "the cancelled attempt released once"
    assert fake.released_models == [WARM_MODEL], "the surviving start was not unloaded"
    assert fake.warm == REQUESTED_MODEL


async def test_an_unexpected_failure_also_invalidates_the_conflict() -> None:
    """An exception that is not a caretaker failure invalidates as well.

    The release path can blow up with something that is not a ``CaretakerError``
    (a client bug, an unexpected transport failure).  That attempt still began
    with the only destructive call in the path, so its exit must invalidate the
    waiter's conflict — otherwise a crash turns into a second release.  B fails
    TYPED instead (the engine is still warm with the old profile and B may not
    release against the engine the failed attempt touched).
    """
    fake = _RacingCaretaker(release_raises=RuntimeError("boom"))
    _wire(fake)

    first, second = await _race(fake)

    assert isinstance(first, RuntimeError)
    assert first.args == ("boom",)
    # The waiter fails closed (typed), it does not unload the engine.
    assert isinstance(second, crt.EngineSwapError)
    assert second.stage == "ensure"
    assert fake.calls == [
        ("POST", "/strata/ensure", 503),  # A: the start conflict
        ("POST", "/strata/ensure", 503),  # B: the same conflict, observed first
        ("POST", "/strata/release", "raised"),  # A: the unexpected failure
        ("POST", "/strata/ensure", 503),  # B: joins, conflicts, fails typed
    ]
    assert len(fake.release_calls) == 1, "no second release after an unexpected exit"
    assert fake.released_models == []
