"""The activation deadline (guardian#192): wait for a cold start, once, bounded.

Measured defect (production host, 2026-12-09, deployed ``0294334``): caretaker's
``POST /strata/ensure`` BLOCKS until the engine is ready — 50 s for the loop
profile, ~64 s for the MTP profile, both cold — while the gateway measured that
call against the 5 s control timeout (``caretaker.client_timeout_seconds``).
Every cold start therefore ended as a transport timeout that the hotpath reported
as a ``503``, and the client only got past it by retrying until some attempt
happened to find the engine already warm.

Contract pinned here:

* an ACTIVATION is measured against its own budget
  (``caretaker.activation_deadline_seconds``), never against the control
  timeout, so a slow-but-successful cold start returns a completion;
* the request WAITS — one wait, no client-visible retry loop in the gateway;
* concurrent requests for one target issue ONE ensure;
* the wait is bounded and honest: expiry raises the typed
  :class:`...caretaker_runtime.ModelActivationTimeout` naming the measured
  elapsed seconds;
* a real refusal (caretaker's typed ``503``, a crash) still surfaces
  immediately and is not retried until the deadline;
* caretaker's OWN wake timeout (``strata_wake_timeout`` / ``model_wake_timeout``)
  is a start timeout, not a failed load: the ensure is retried ONCE inside the
  remaining deadline and otherwise raises ``ModelStartTimeout`` (#226);
* the ordinary control calls keep the short control timeout.

Everything is an in-memory fake: no socket, no live service, no config file.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import HTTPException

from app.config_loader import CONFIG, load_caretaker_runtime_config
from app.engine.manager import ModelLoadError
from app.gateway import caretaker_runtime as crt
from app.gateway import routing as gw_routing
from app.gateway.caretaker_client import (
    CaretakerClient,
    _DEFAULT_ACTIVATION_DEADLINE_S,
    activation_deadline_seconds,
)
from app.paths import local_models_file
from app.proxy import server

MODEL = "qwen4-35b-a3b"
OTHER = "llama-3.2-3b"
STRATA_URL = "http://127.0.0.1:11460/v1"
LLAMA_URL = "http://127.0.0.1:11440/v1"
LOCAL_PROVIDER = local_models_file().name.removesuffix(".settings.yaml")

#: Deliberately just above the SHIPPED control timeout (5.0 s): it is the real
#: shape of the defect — an activation that legitimately outlives the control
#: timeout — so this one test pays the wall clock to prove it.
SLOW_BUT_LEGITIMATE_S = 5.5


def _strata_ensure_body(model: str | None = MODEL) -> dict:
    """``POST /strata/ensure`` 200 body, as caretaker actually returns it."""
    return {
        "engine": "strata",
        "up": True,
        "pid": None,
        "candidates": [MODEL],
        "configured": True,
        "model": model,
        "profile": None if model is None else f"/state/strata/{model}.profile.json",
        "profile_source": "unknown" if model is None else "model",
        "idle_seconds": 900.0,
        "idle_error": None,
        "idle_for_seconds": 1.0,
        "last_use_epoch": 1765248000.0,
        "ok": True,
        "already_running": False,
    }


class _FakeCaretaker(httpx.AsyncBaseTransport):
    """A caretaker whose ensure route blocks until the engine is ready.

    ``httpx.MockTransport`` answers instantly and never sees a timeout enforced,
    so it cannot exercise the property under test.  This transport enforces
    ``request.extensions["timeout"]["read"]`` the way httpcore does: the
    readiness wait IS the response time, and a call that outlives its read
    budget raises ``httpx.ReadTimeout`` — which is exactly what the gateway saw
    in production.

    ``refuse`` answers immediately with a caretaker refusal body (no wait), so a
    typed rejection and a slow start stay distinguishable.
    """

    def __init__(
        self,
        *,
        ensure_seconds: float = 0.0,
        refuse: tuple[int, dict] | None = None,
        body: dict | None = None,
        connect_error: bool = False,
    ) -> None:
        self.ensure_seconds = ensure_seconds
        self.refuse = refuse
        self.body = body
        self.connect_error = connect_error
        self.calls: list[str] = []
        self.read_timeouts: list[float | None] = []
        self.timeouts: list[dict] = []
        self.ensure_waits: list[float] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        timeout = request.extensions.get("timeout") or {}
        read = timeout.get("read")
        self.calls.append(path)
        self.read_timeouts.append(read)
        self.timeouts.append(timeout)
        if self.connect_error:
            # A management port that DROPs (no RST): nothing answers, so the
            # handshake blocks for the whole ``connect`` budget and httpcore then
            # raises ConnectTimeout.  Modelled faithfully — a fake that raised
            # instantly would hide the difference between a connect budget under
            # the control timeout and one under the activation deadline.
            await asyncio.sleep(timeout.get("connect") or 0)
            raise httpx.ConnectTimeout("connect timeout", request=request)
        if not path.endswith("/ensure"):
            # Control surface: answers at once, like status/unload/release.
            return httpx.Response(200, json={"ok": True})
        if self.refuse is not None:
            status, body = self.refuse
            return httpx.Response(status, json=body)
        started = time.monotonic()
        try:
            await asyncio.wait_for(asyncio.sleep(self.ensure_seconds), timeout=read)
        except TimeoutError:
            self.ensure_waits.append(time.monotonic() - started)
            raise httpx.ReadTimeout("read timeout", request=request) from None
        self.ensure_waits.append(time.monotonic() - started)
        return httpx.Response(200, json=self.body or _strata_ensure_body())

    @property
    def ensure_calls(self) -> list[str]:
        return [path for path in self.calls if path.endswith("/ensure")]


def _client(transport: _FakeCaretaker, **kwargs) -> CaretakerClient:
    return CaretakerClient(
        management_url="http://caretaker.test:11441",
        api_key="secret",
        _transport=transport,
        **kwargs,
    )


def _manager(models: dict, *, current: str | None = OTHER):
    """Minimal model manager for the activation path (in-memory only)."""
    state = {"current": current}
    manager = SimpleNamespace(
        models=models,
        is_switch_allowed=Mock(return_value=True),
        resolve_model=Mock(side_effect=lambda name: name),
        current_runtime_uses_mmproj=Mock(return_value=False),
        save_current_context=AsyncMock(),
        restore_current_context=AsyncMock(),
    )
    manager.get_current_model = AsyncMock(side_effect=lambda: state["current"])
    manager.mark_loaded_by_caretaker = Mock(
        side_effect=lambda model, **_kw: state.update(current=model)
    )
    manager._state = state
    return manager


def _set_caretaker_config(monkeypatch, **overrides) -> dict:
    """Publish a ``caretaker`` section in the live CONFIG (hot-reload path)."""
    section = dict(load_caretaker_runtime_config(), **overrides)
    monkeypatch.setitem(CONFIG, "caretaker", section)
    return section


@pytest.fixture(autouse=True)
def _reset_runtime():
    """Reset the runtime's process-lifetime state around every test."""
    crt._ever_reached_caretaker = False
    crt.init(model_manager=None, caretaker_client=None)
    yield
    crt._ever_reached_caretaker = False
    crt.init(model_manager=None, caretaker_client=None)


# ── the shipped number, and where it may live ─────────────────────────


def test_the_default_deadline_covers_the_measured_cold_start_with_headroom() -> None:
    """The default is justified against the measurement, not picked for roundness.

    Measured cold starts: 50 s (Strata loop profile) and ~64 s (MTP profile).
    60 s would be the measured MAXIMUM, i.e. a bound that is already reached in
    the very workload it must cover, and it would also sit below caretaker's own
    120 s readiness budget (``CARETAKER_STRATA_WAKE_TIMEOUT``) — so Guardian
    would abandon activations the daemon still considers on time and lose the
    daemon's own typed diagnosis on the way out.
    """
    measured_max_cold_start_s = 64.0
    caretaker_wake_budget_s = 120.0

    assert _DEFAULT_ACTIVATION_DEADLINE_S > measured_max_cold_start_s * 2
    assert _DEFAULT_ACTIVATION_DEADLINE_S > caretaker_wake_budget_s


def test_the_new_setting_is_bounded_and_defaulted_like_its_neighbours(monkeypatch) -> None:
    """Defaults, clamp direction and hot-reload, through the ONE accessor."""
    monkeypatch.delitem(CONFIG, "caretaker", raising=False)
    assert activation_deadline_seconds() == _DEFAULT_ACTIVATION_DEADLINE_S
    # The code default and the schema default must not drift apart.
    assert load_caretaker_runtime_config()["activation_deadline_seconds"] == pytest.approx(
        _DEFAULT_ACTIVATION_DEADLINE_S
    )

    for raw, expected in ((0.0, 1.0), (-5, 1.0), (10_000, 900.0), ("abc", 180.0)):
        monkeypatch.setitem(CONFIG, "caretaker", {"activation_deadline_seconds": raw})
        assert load_caretaker_runtime_config()["activation_deadline_seconds"] == expected

    # Hot-reloadable: the live section is what the accessor (and the client)
    # reads, so POST /api/config/reload retunes it without a restart.
    _set_caretaker_config(monkeypatch, activation_deadline_seconds=42.0)
    assert activation_deadline_seconds() == 42.0


# ── the defect: a cold start longer than the control timeout ──────────


async def test_a_legitimate_cold_start_waits_and_returns_a_completion(monkeypatch) -> None:
    """RED on ``0294334``: this is a 503 after 2×5 s. GREEN here: one 5.5 s wait.

    The fake caretaker's ensure blocks for longer than the SHIPPED control
    timeout (5 s) and far less than the activation deadline, which is exactly
    what a cold Strata start does on this host.  The request must come back as a
    completion, and caretaker must have been asked ONCE — the old head needed
    the client's retry loop because each attempt timed out.
    """
    fake = _FakeCaretaker(ensure_seconds=SLOW_BUT_LEGITIMATE_S)
    crt.init(
        model_manager=_manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}),
        caretaker_client=_client(fake),
    )
    local_fallback = AsyncMock()

    started = time.monotonic()
    outcome = await crt.ensure_backend(
        model=MODEL, engine="strata", local_fallback=local_fallback
    )
    elapsed = time.monotonic() - started

    assert outcome == "remote"
    assert fake.ensure_calls == ["/strata/ensure"], "one activation, not a retry loop"
    assert elapsed >= SLOW_BUT_LEGITIMATE_S, "the request genuinely waited"
    local_fallback.assert_not_awaited()


async def test_a_concurrent_pair_for_one_target_issues_one_ensure(monkeypatch) -> None:
    """Two requests for one cold target: the second joins the first activation.

    The single-flight lives in the caller, not in the client: routing takes the
    model-switch lock and RE-READS the current model under it, so a waiter that
    arrives during an activation finds nothing to do once the winner has
    stamped the loaded model.  Both requests get a 200, and caretaker's ensure
    was called once.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    fake = _FakeCaretaker(ensure_seconds=0.2)
    manager = _manager(
        {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}, current=OTHER
    )
    crt.init(model_manager=manager, caretaker_client=_client(fake))
    _wire_request_stack(monkeypatch, manager)

    request_a = _FakeRequest("chat/completions", {"model": MODEL, "stream": False, "messages": []})
    request_b = _FakeRequest("chat/completions", {"model": MODEL, "stream": False, "messages": []})
    _RecordingTransport.calls = []
    with patch.object(gw_routing.httpx, "AsyncClient", _RecordingTransport):
        responses = await asyncio.gather(
            server.proxy_v1_post("chat/completions", request_a, client_id="pair"),
            server.proxy_v1_post("chat/completions", request_b, client_id="pair"),
        )

    assert [response.status_code for response in responses] == [200, 200]
    assert fake.ensure_calls == ["/strata/ensure"], "one ensure for the pair"
    assert len(_RecordingTransport.calls) == 2, "both requests were forwarded"


# ── bounded, and honest when it expires ──────────────────────────────


async def test_deadline_expiry_is_typed_and_names_the_measured_elapsed(monkeypatch) -> None:
    """The engine never becomes ready: the error is typed and carries the wait."""
    _set_caretaker_config(monkeypatch, activation_deadline_seconds=1.0)
    fake = _FakeCaretaker(ensure_seconds=30.0)
    crt.init(
        model_manager=_manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}),
        caretaker_client=_client(fake),
    )

    started = time.monotonic()
    with pytest.raises(crt.ModelActivationTimeout) as excinfo:
        await crt.ensure_backend(model=MODEL, engine="strata", local_fallback=AsyncMock())
    elapsed = time.monotonic() - started

    error = excinfo.value
    assert isinstance(error, ModelLoadError), "hotpath handlers keep working"
    assert error.deadline_seconds == pytest.approx(1.0)
    assert error.elapsed_seconds >= 1.0
    assert error.elapsed_seconds == pytest.approx(elapsed, abs=0.5)
    assert fake.ensure_calls == ["/strata/ensure"], "not retried past the deadline"

    message = str(error)
    assert "did not become ready in time" in message
    assert re.search(r"waited 1\.\ds of a 1\.0s activation deadline", message), message
    assert "strata" in message and MODEL in message


async def test_a_real_refusal_surfaces_immediately_and_is_not_retried(monkeypatch) -> None:
    """A crashed start is not a slow start: it fails at once, under the deadline.

    Caretaker's own typed refusal (``503 model_load_failed`` with its crash
    record) must reach the caller as a load failure — not as the new
    "not ready in time" error, and not after waiting the deadline out.
    """
    fake = _FakeCaretaker(
        refuse=(
            503,
            {
                "error": "model_load_failed",
                "message": "llama-server exited",
                "crash_details": {"model": MODEL, "error_message": "exit 137", "exit_code": 137},
            },
        )
    )
    crt.init(
        model_manager=_manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}),
        caretaker_client=_client(fake),
    )

    started = time.monotonic()
    with pytest.raises(ModelLoadError) as excinfo:
        await crt.ensure_backend(model=MODEL, engine="strata", local_fallback=AsyncMock())
    elapsed = time.monotonic() - started

    assert not isinstance(excinfo.value, crt.ModelActivationTimeout)
    assert excinfo.value.crash_record is not None
    assert elapsed < 1.0, "the deadline is a ceiling, never a fixed wait"
    assert fake.ensure_calls == ["/strata/ensure"]


async def test_the_engines_own_wake_timeout_is_a_start_timeout_after_one_retry(
    monkeypatch,
) -> None:
    """Caretaker's ``strata_wake_timeout`` is a START TIMEOUT, not a failed load.

    The daemon bounded the start by its OWN wake budget and stopped WAITING
    (``strata_wake_timeout``); the start itself may still be in flight.  Guardian
    retries the ensure ONCE inside the remaining activation deadline (#226); when
    that also times out the client gets a typed START timeout — never "failed to
    load model" — and the daemon's verdict is not held until Guardian's deadline.
    """
    _set_caretaker_config(monkeypatch, activation_deadline_seconds=60.0)
    fake = _FakeCaretaker(
        refuse=(503, {"error": "strata_wake_timeout", "message": "strata did not become ready within 120s"})
    )
    crt.init(
        model_manager=_manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}),
        caretaker_client=_client(fake),
    )

    started = time.monotonic()
    with pytest.raises(crt.ModelStartTimeout) as excinfo:
        await crt.ensure_backend(model=MODEL, engine="strata", local_fallback=AsyncMock())
    elapsed = time.monotonic() - started

    error = excinfo.value
    assert isinstance(error, ModelLoadError), "hotpath handlers keep working"
    assert not isinstance(error, crt.ModelActivationTimeout)
    assert error.code == "strata_wake_timeout"
    assert "start timed out" in str(error)
    assert "failed to load model" not in str(error)
    assert elapsed < 1.0, "the daemon's verdict is not held until our deadline"
    assert fake.ensure_calls == ["/strata/ensure", "/strata/ensure"], "ONE retry"


# ── the transport budgets ───────────────────────────────────────────


async def test_control_calls_keep_the_control_timeout_and_ensure_gets_the_deadline(
    monkeypatch,
) -> None:
    """One call gets the activation budget; every ordinary control call does not.

    Asserts the timeout handed to the transport, because that is the value the
    HTTP layer enforces (a ``MockTransport`` never enforces one).  The split is
    per FIELD: only ``read`` grows for the activation — the readiness wait — while
    connect/write/pool stay on the control budget.
    """
    _set_caretaker_config(
        monkeypatch, client_timeout_seconds=3.0, activation_deadline_seconds=42.0
    )
    fake = _FakeCaretaker()
    # Constructor timeout distinct from every value above, so a fallback that
    # silently used it would be visible.
    client = _client(fake, timeout=1.25)

    await client.ensure(MODEL, engine="strata")
    await client.status()
    await client.unload()
    await client.release(engine="strata")

    grace = 5.0  # the traffic grace that keeps the policy deadline the first bound
    assert fake.calls == ["/strata/ensure", "/status", "/unload", "/strata/release"]
    assert fake.read_timeouts == [42.0 + grace, 3.0, 3.0, 3.0]
    ensure_timeout = fake.timeouts[0]
    assert ensure_timeout["connect"] == 3.0, "a stalled connect is not the activation wait"
    assert ensure_timeout["write"] == 3.0
    assert ensure_timeout["pool"] == 3.0
    # ...and the control calls are uniformly short.
    for control_timeout in fake.timeouts[1:]:
        assert control_timeout == {
            "connect": 3.0,
            "read": 3.0,
            "write": 3.0,
            "pool": 3.0,
        }


async def test_an_unreachable_daemon_still_reads_as_unreachable(monkeypatch) -> None:
    """A DROPped management port must not be billed to the activation deadline.

    The extended budget belongs to readiness only.  If ``connect`` inherited it,
    a stalled handshake would burn the whole deadline and surface as "the engine
    did not become ready in time" — the wrong diagnosis, and it would skip the
    unavailable-daemon recovery (adopt a surviving backend, or the llama-path
    local fallback) that a ``ConnectTimeout`` is supposed to reach.
    """
    _set_caretaker_config(
        monkeypatch, client_timeout_seconds=0.5, activation_deadline_seconds=42.0
    )
    fake = _FakeCaretaker(connect_error=True)
    manager = _manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}})
    # Down: no backend to adopt, so the local lifecycle is the sole controller.
    manager.backend_health_ok = AsyncMock(return_value=False)
    manager.backend_serves_model = AsyncMock(return_value=False)
    crt.init(model_manager=manager, caretaker_client=_client(fake))
    local_fallback = AsyncMock()

    started = time.monotonic()
    outcome = await crt.ensure_backend(
        model=MODEL, engine="llama", local_fallback=local_fallback
    )
    elapsed = time.monotonic() - started

    assert outcome == "local", "an unreachable daemon still reaches the fallback"
    local_fallback.assert_awaited_once()
    assert fake.timeouts[0]["connect"] == 0.5
    assert fake.timeouts[0]["read"] == 42.0 + 5.0
    # Two probes, each bounded by the CONTROL connect budget — never held to the
    # activation deadline the read side is allowed to use.
    assert elapsed < 5.0


def test_the_activation_timeout_never_falls_back_to_the_control_timeout(monkeypatch) -> None:
    """A broken config must fail SAFE (long wait), never back to 5 s.

    The regression this guards is silent: falling back to the control timeout
    would restore exactly the fail-fast behaviour the setting removes, and every
    cold start would 503 again without a single failing test.
    """
    from app import config_loader

    def _raise() -> dict:
        raise RuntimeError("config unavailable")

    monkeypatch.setattr(config_loader, "load_caretaker_runtime_config", _raise)
    client = _client(_FakeCaretaker(), timeout=5.0)

    assert client._activation_timeout() == httpx.Timeout(
        connect=5.0,
        read=_DEFAULT_ACTIVATION_DEADLINE_S + 5.0,
        write=5.0,
        pool=5.0,
    )
    assert client._request_timeout() == httpx.Timeout(5.0)


# ── request-path harness (the single-flight lives in routing) ─────────


class _FakeRequest:
    """The request parts ``route_v1_post`` touches, and nothing else."""

    def __init__(self, route: str, payload: dict) -> None:
        self.headers = {"Content-Type": "application/json"}
        self.state = SimpleNamespace(auth_context={"key_fingerprint": "activation-test"})
        self.url = SimpleNamespace(path=f"/v1/{route}")
        self.method = "POST"
        self.payload = payload

    async def body(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


class _FakeUpstreamResponse:
    status_code = 200
    content = b'{"ok": true, "usage": {}}'
    headers = {"content-type": "application/json"}

    def json(self):
        return {"ok": True, "usage": {}}


class _RecordingTransport:
    """Records ``(url, body)`` for every outbound local inference hop."""

    calls: list[tuple[str, bytes]] = []

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def post(self, url, content=None, headers=None):
        type(self).calls.append((str(url), content))
        return _FakeUpstreamResponse()

    async def aclose(self) -> None:
        return None


def _install_engine_urls(monkeypatch, engine_urls: dict) -> None:
    """Publish an ``engine_urls`` block in the live CONFIG provider section."""
    providers = dict(CONFIG.get("providers") or {})
    providers[LOCAL_PROVIDER] = {"engine_urls": engine_urls}
    monkeypatch.setitem(CONFIG, "providers", providers)


def _wire_request_stack(monkeypatch, manager) -> None:
    """Wire the local request path to in-memory fakes (no queue, no sockets)."""
    monkeypatch.setattr(server.model_manager, "models", manager.models)
    monkeypatch.setattr(server.model_manager, "resolve_model", manager.resolve_model)
    monkeypatch.setattr(
        server.model_manager, "get_current_model", manager.get_current_model
    )
    monkeypatch.setattr(server.model_manager, "is_unloaded", False)
    monkeypatch.setattr(server.model_manager, "is_switch_allowed", Mock(return_value=True))
    monkeypatch.setattr(
        server.model_manager, "current_runtime_uses_mmproj", lambda *a, **k: False
    )
    monkeypatch.setattr(server.model_manager, "save_current_context", AsyncMock())
    monkeypatch.setattr(server.model_manager, "restore_current_context", AsyncMock())
    monkeypatch.setattr(
        server.model_manager, "mark_loaded_by_caretaker", manager.mark_loaded_by_caretaker
    )
    monkeypatch.setattr(gw_routing, "_desired_runtime_vision_enabled", lambda *a, **k: False)
    monkeypatch.setattr(gw_routing, "_set_request_usage_metadata", lambda *a, **k: None)
    monkeypatch.setattr(
        gw_routing, "_begin_queued_request", AsyncMock(return_value=("req-activation", None))
    )
    monkeypatch.setattr(gw_routing, "_reset_startup_check_status", lambda **kwargs: 1)
    monkeypatch.setattr(crt, "_model_manager", server.model_manager)

    async def _run_operation(**kwargs):
        return await kwargs["operation"]()

    monkeypatch.setattr(gw_routing, "_run_guardian_operation", _run_operation)


async def test_auto_reload_wake_timeout_reaches_the_client_as_a_start_timeout(
    monkeypatch,
) -> None:
    """The measured #226 incident, at routing's auto-reload call site.

    Caretaker's wake timeout (its start budget, not a failed load) must not
    reach the client as ``Auto-reload failed: ... failed to load model ...``.
    After one bounded retry inside the deadline, the detail reads as a START
    timeout.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    _set_caretaker_config(monkeypatch, activation_deadline_seconds=60.0)
    fake = _FakeCaretaker(
        refuse=(
            503,
            {
                "error": "strata_wake_timeout",
                "message": "strata did not become ready within 120s",
            },
        )
    )
    manager = _manager(
        {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}},
        current=OTHER,
    )
    crt.init(model_manager=manager, caretaker_client=_client(fake))
    _wire_request_stack(monkeypatch, manager)
    monkeypatch.setattr(server.model_manager, "is_unloaded", True)
    monkeypatch.setattr(gw_routing, "_resolve_auto_reload_model", lambda model: MODEL)
    request = _FakeRequest(
        "chat/completions", {"model": MODEL, "stream": False, "messages": []}
    )

    with pytest.raises(HTTPException) as excinfo:
        await server.proxy_v1_post(
            "chat/completions", request, client_id="auto-reload-226"
        )

    assert excinfo.value.status_code == 503
    detail = str(excinfo.value.detail)
    assert "Auto-reload failed" in detail
    assert "start timed out" in detail
    assert "failed to load model" not in detail
    assert fake.ensure_calls == ["/strata/ensure", "/strata/ensure"], "ONE retry"
