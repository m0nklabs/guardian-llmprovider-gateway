"""The connect-error recovery must ensure the engine the request was routed to.

guardian#222 reported that a request routed to strata failed once (connect error) and the
recovery then POSTed llama's ``/ensure`` to caretaker and started llama-server on 11440.
The discriminator named in the issue is the caretaker URL the recovery actually posts for
``engine="strata"`` — with the caretaker client stubbed, no engine needed.

Pinned here as regression protection (the llama fallback is absent on current main; see
the PR/issue note for the re-analysis of the 2026-12-13 production log):

* ``ensure_backend(engine="strata", engine_is_explicit=True)`` and the surrounding
  ``reload_backend_after_connect_error(..., engine="strata")`` post ONLY
  ``POST /strata/ensure`` — never llama's ``/ensure`` — and never start llama-server;
* the routed engine flows from the proxy connect-error call site
  (``routing.py`` → ``reload_backend_after_connect_error``) into recovery: a request
  routed to strata that fails once with a connect error posts ``/strata/ensure``
  (never ``/ensure``) and its retry succeeds;
* the explicit id travels as ``<model>@strata`` in the body (guardian#208);
* a strata ensure that fails — a mapped 503, a 409 refusal, a transport failure, or a
  start conflict answered by the bounded swap — never falls back to llama; the swap
  releases and re-ensures strata only;
* the llama health probe (``backend_health_ok``) is not consulted for a strata engine
  (guardian#218), success or failure;
* forbidden llama entry points are plain spies asserted untouched *after* the call, so
  a swallowed exception inside a recovery ``try/except`` cannot hide a llama start or
  probe.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from app import config_loader
from app.engine.manager import ModelLoadError
from app.gateway import caretaker_runtime as crt
from app.gateway import routing as gw_routing
from app.gateway.caretaker_client import CaretakerClient
from app.local_inference import models as models_mod
from app.paths import local_models_file
from app.proxy import server
from tests.unit._strata_fixtures import STRATA_MODEL, make_strata_manager

LOCAL_PROVIDER = local_models_file().name.removesuffix(".settings.yaml")

LLAMA_URL = "http://127.0.0.1:11440/v1"
STRATA_URL = "http://127.0.0.1:11460/v1"

STRATA_ROUTE = "/strata/ensure"
STRATA_RELEASE_ROUTE = "/strata/release"


def _strata_ensure_body(model: str = STRATA_MODEL) -> dict:
    """``POST /strata/ensure`` 200 body, as caretaker returns it."""
    return {
        "engine": "strata",
        "up": True,
        "ok": True,
        "already_running": False,
        "model": model,
        "profile": f"/state/strata/{model}.profile.json",
        "profile_source": "model",
    }


def _install_engine_urls(monkeypatch) -> None:
    """Publish an ``engine_urls`` block in the live CONFIG provider section."""
    providers = dict(config_loader.CONFIG.get("providers") or {})
    providers[LOCAL_PROVIDER] = {
        "engine_urls": {"llama": LLAMA_URL, "strata": STRATA_URL}
    }
    monkeypatch.setitem(config_loader.CONFIG, "providers", providers)


def _recording_client(handler) -> tuple[CaretakerClient, list[httpx.Request]]:
    """A real ``CaretakerClient`` over ``MockTransport`` that records requests."""
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = CaretakerClient(
        management_url="http://caretaker.test:11441",
        api_key="secret",
        _transport=httpx.MockTransport(_handler),
    )
    return client, seen


def _paths(seen: list[httpx.Request]) -> list[str]:
    return [request.url.path for request in seen]


def _assert_no_llama_activity(manager) -> None:
    """Every forbidden llama lifecycle/probe entry point must remain untouched.

    The spies are plain ``AsyncMock``/``Mock`` objects (no raising side effect): the
    assertion runs AFTER the call, so a recovery ``try/except`` that maps an exception
    to a typed error cannot swallow the evidence of a llama start or probe.
    """
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()
    manager._start_server.assert_not_awaited()
    manager.backend_health_ok.assert_not_awaited()
    manager.backend_serves_model.assert_not_awaited()


@pytest.fixture(autouse=True)
def _isolate_runtime(tmp_path, monkeypatch):
    """Keep manager state files in tmp and reset the runtime globals per test."""
    config_dir = tmp_path / "config"
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_ARGS_FILE", config_dir / "current_model.args"
    )
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_ENV_FILE", config_dir / "current_model.env"
    )
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_SIG_FILE", config_dir / "current_model.sig"
    )
    _install_engine_urls(monkeypatch)
    crt.init(model_manager=None, caretaker_client=None)
    saved_generations = dict(crt._swap_generations)
    monkeypatch.setattr(crt, "_swap_generations", {})
    yield
    monkeypatch.setattr(crt, "_swap_generations", saved_generations)
    crt.init(model_manager=None, caretaker_client=None)


class _FakeManager:
    """The manager surface the recovery path touches before the ensure."""

    def __init__(self) -> None:
        self.is_unloaded = False
        self.current_model = STRATA_MODEL
        self.resolve_model = Mock(side_effect=lambda name: name)
        self.adopt_daemon_state = Mock()
        self.mark_loaded_by_caretaker = Mock()
        # Forbidden llama entry points are plain spies, asserted untouched AFTER the
        # call (see _assert_no_llama_activity) — never via a raising
        # side effect that a recovery try/except could swallow.
        self.load = AsyncMock()
        self.switch_model = AsyncMock()
        self._start_server = AsyncMock()
        self.backend_health_ok = AsyncMock(return_value=True)
        self.backend_serves_model = AsyncMock(return_value=False)

    async def get_current_model(self):
        return STRATA_MODEL

    def resolve_reload_target(self, requested_model):
        return requested_model or STRATA_MODEL


def _make_manager(tmp_path):
    """A real strata manager whose llama lifecycle entry points are spies."""
    manager = make_strata_manager(tmp_path)
    manager.load = AsyncMock()
    manager.switch_model = AsyncMock()
    manager._start_server = AsyncMock()
    manager.backend_health_ok = AsyncMock(return_value=True)
    manager.backend_serves_model = AsyncMock(return_value=False)
    return manager


def _wire_reload(monkeypatch, manager, client):
    """Bind ``models.reload_backend_after_connect_error`` to in-memory fakes."""
    crt.init(model_manager=manager, caretaker_client=client)
    monkeypatch.setattr(models_mod, "_model_manager", manager)
    monkeypatch.setattr(models_mod, "_model_switch_lock", asyncio.Lock())
    monkeypatch.setattr(
        models_mod, "_reset_startup_check_status", lambda **kwargs: 1
    )

    async def _run_operation(**kwargs):
        return await kwargs["operation"]()

    monkeypatch.setattr(models_mod, "_run_guardian_operation", _run_operation)
    monkeypatch.setattr(models_mod, "_ModelLoadError", ModelLoadError)


# ── ensure_backend: the caretaker URL is the strata one ──────────────


async def test_explicit_strata_ensure_posts_only_the_strata_route(tmp_path):
    """The discriminator: ``engine="strata"`` → ``POST /strata/ensure`` with ``@strata``."""
    manager = _make_manager(tmp_path)
    local_fallback = AsyncMock()
    client, seen = _recording_client(lambda req: httpx.Response(200, json=_strata_ensure_body()))
    crt.init(model_manager=manager, caretaker_client=client)

    result = await crt.ensure_backend(
        model=STRATA_MODEL,
        engine="strata",
        engine_is_explicit=True,
        local_fallback=local_fallback,
    )

    assert result == "remote"
    assert _paths(seen) == [STRATA_ROUTE]
    assert json.loads(seen[0].content)["model"] == f"{STRATA_MODEL}@strata"
    local_fallback.assert_not_awaited()
    _assert_no_llama_activity(manager)


async def test_strata_ensure_503_failure_maps_to_typed_error_and_never_touches_llama(tmp_path):
    """A mapped 503 from ``/strata/ensure`` never falls back to llama's ``/ensure``."""
    manager = _make_manager(tmp_path)
    local_fallback = AsyncMock()
    client, seen = _recording_client(
        lambda req: httpx.Response(
            503, json={"error": "strata_start_failed", "message": "start failed"}
        )
    )
    crt.init(model_manager=manager, caretaker_client=client)

    with pytest.raises(ModelLoadError, match="strata_start_failed|failed"):
        await crt.ensure_backend(
            model=STRATA_MODEL,
            engine="strata",
            engine_is_explicit=True,
            local_fallback=local_fallback,
        )

    assert _paths(seen) == [STRATA_ROUTE]
    local_fallback.assert_not_awaited()
    _assert_no_llama_activity(manager)


async def test_strata_ensure_409_refusal_never_touches_llama(tmp_path):
    """A 409 engine refusal stays typed and names the strata route; no llama call."""
    manager = _make_manager(tmp_path)
    local_fallback = AsyncMock()
    client, seen = _recording_client(
        lambda req: httpx.Response(
            409,
            json={
                "error": "strata_engine_running",
                "message": "engine busy",
                "serve_route": STRATA_ROUTE,
            },
        )
    )
    crt.init(model_manager=manager, caretaker_client=client)

    with pytest.raises(ModelLoadError) as excinfo:
        await crt.ensure_backend(
            model=STRATA_MODEL,
            engine="strata",
            engine_is_explicit=True,
            local_fallback=local_fallback,
        )

    assert STRATA_ROUTE in str(excinfo.value)
    assert "409" in str(excinfo.value)
    assert _paths(seen) == [STRATA_ROUTE]
    local_fallback.assert_not_awaited()
    _assert_no_llama_activity(manager)


async def test_strata_ensure_transport_failure_reprobes_only_strata(tmp_path):
    """A transport failure re-probes once, still on ``/strata/ensure`` — never llama.

    The llama-path transport branch runs the adopt poll and then the local lifecycle;
    for an engine-owned model the recovery must fail closed instead, and the llama
    health probe must not be consulted at all (guardian#218).
    """
    manager = _make_manager(tmp_path)
    local_fallback = AsyncMock()
    client, seen = _recording_client(
        lambda req: (_ for _ in ()).throw(httpx.ConnectError("caretaker refused"))
    )
    crt.init(model_manager=manager, caretaker_client=client)

    with pytest.raises(ModelLoadError, match="no local lifecycle"):
        await crt.ensure_backend(
            model=STRATA_MODEL,
            engine="strata",
            engine_is_explicit=True,
            local_fallback=local_fallback,
        )

    # One transport re-probe (the documented once-only retry), all strata.
    assert _paths(seen) == [STRATA_ROUTE, STRATA_ROUTE]
    local_fallback.assert_not_awaited()
    _assert_no_llama_activity(manager)


async def test_strata_start_conflict_swaps_only_strata(tmp_path):
    """The start-conflict repair releases and re-ensures strata — never llama."""
    manager = _make_manager(tmp_path)
    local_fallback = AsyncMock()
    ensure_calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == STRATA_ROUTE:
            ensure_calls["n"] += 1
            if ensure_calls["n"] == 1:
                return httpx.Response(
                    503,
                    json={"error": "strata_start_conflict", "message": "release it"},
                )
            return httpx.Response(200, json=_strata_ensure_body())
        if req.url.path == STRATA_RELEASE_ROUTE:
            return httpx.Response(200, json={"ok": True, "up": False, "model": STRATA_MODEL})
        return httpx.Response(500, json={"error": "unexpected_route", "path": req.url.path})

    client, seen = _recording_client(handler)
    crt.init(model_manager=manager, caretaker_client=client)

    result = await crt.ensure_backend(
        model=STRATA_MODEL,
        engine="strata",
        engine_is_explicit=True,
        local_fallback=local_fallback,
    )

    assert result == "remote"
    assert _paths(seen) == [STRATA_ROUTE, STRATA_RELEASE_ROUTE, STRATA_ROUTE]
    for request in seen:
        if request.url.path == STRATA_ROUTE:
            assert json.loads(request.content)["model"] == f"{STRATA_MODEL}@strata"
        else:
            assert json.loads(request.content) == {}
    local_fallback.assert_not_awaited()
    _assert_no_llama_activity(manager)


async def test_strata_swap_release_failure_stays_typed_and_never_touches_llama(tmp_path):
    """A failed strata release fails closed at the swap stage — no llama detour."""
    manager = _make_manager(tmp_path)
    local_fallback = AsyncMock()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == STRATA_ROUTE:
            return httpx.Response(
                503, json={"error": "strata_start_conflict", "message": "release it"}
            )
        if req.url.path == STRATA_RELEASE_ROUTE:
            return httpx.Response(
                503, json={"error": "strata_stop_failed", "message": "SIGKILL survived"}
            )
        return httpx.Response(500, json={"error": "unexpected_route", "path": req.url.path})

    client, seen = _recording_client(handler)
    crt.init(model_manager=manager, caretaker_client=client)

    with pytest.raises(crt.EngineSwapError) as excinfo:
        await crt.ensure_backend(
            model=STRATA_MODEL,
            engine="strata",
            engine_is_explicit=True,
            local_fallback=local_fallback,
        )

    assert excinfo.value.stage == "release"
    assert _paths(seen) == [STRATA_ROUTE, STRATA_RELEASE_ROUTE]
    local_fallback.assert_not_awaited()
    _assert_no_llama_activity(manager)


async def test_strata_ensure_reporting_another_model_fails_closed_without_llama(tmp_path):
    """An ensure that reports a different model (not serving the request) fails closed."""
    manager = _make_manager(tmp_path)
    local_fallback = AsyncMock()
    client, seen = _recording_client(
        lambda req: httpx.Response(200, json=_strata_ensure_body(model="llama-3.2-3b"))
    )
    crt.init(model_manager=manager, caretaker_client=client)

    with pytest.raises(ModelLoadError, match="instead of requested"):
        await crt.ensure_backend(
            model=STRATA_MODEL,
            engine="strata",
            engine_is_explicit=True,
            local_fallback=local_fallback,
        )

    assert _paths(seen) == [STRATA_ROUTE]
    local_fallback.assert_not_awaited()
    _assert_no_llama_activity(manager)


# ── reload_backend_after_connect_error: the recovery call site ───────


async def test_reload_after_connect_error_for_strata_ensures_strata_not_llama(monkeypatch):
    """The 2026-12-13 05:20:11 recovery shape: strata request → ``/strata/ensure``."""
    manager = _FakeManager()
    client, seen = _recording_client(lambda req: httpx.Response(200, json=_strata_ensure_body()))
    _wire_reload(monkeypatch, manager, client)

    await models_mod.reload_backend_after_connect_error(
        "chat/completions", ConnectionError("All connection attempts failed"), engine="strata"
    )

    assert _paths(seen) == [STRATA_ROUTE]
    assert json.loads(seen[0].content)["model"] == f"{STRATA_MODEL}@strata"
    _assert_no_llama_activity(manager)


async def test_reload_after_connect_error_for_strata_503_never_starts_llama(monkeypatch):
    """A failing strata ensure is a typed 503 and starts no llama-server."""
    manager = _FakeManager()
    client, seen = _recording_client(
        lambda req: httpx.Response(
            503, json={"error": "strata_start_failed", "message": "start failed"}
        )
    )
    _wire_reload(monkeypatch, manager, client)

    with pytest.raises(HTTPException) as excinfo:
        await models_mod.reload_backend_after_connect_error(
            "chat/completions",
            ConnectionError("All connection attempts failed"),
            engine="strata",
        )

    assert excinfo.value.status_code == 503
    assert _paths(seen) == [STRATA_ROUTE]
    _assert_no_llama_activity(manager)


async def test_reload_after_connect_error_for_strata_transport_failure_never_starts_llama(
    monkeypatch,
):
    """Caretaker unreachable during a strata recovery: 503, two strata probes, no llama."""
    manager = _FakeManager()
    client, seen = _recording_client(
        lambda req: (_ for _ in ()).throw(httpx.ConnectError("caretaker refused"))
    )
    _wire_reload(monkeypatch, manager, client)

    with pytest.raises(HTTPException) as excinfo:
        await models_mod.reload_backend_after_connect_error(
            "chat/completions",
            ConnectionError("All connection attempts failed"),
            engine="strata",
        )

    assert excinfo.value.status_code == 503
    assert _paths(seen) == [STRATA_ROUTE, STRATA_ROUTE]
    _assert_no_llama_activity(manager)


# ── the proxy call site: the routed engine flows into recovery ───────


class _FakeUpstreamResponse:
    status_code = 200
    content = b'{"ok": true, "usage": {}}'
    headers = {"content-type": "application/json"}

    def json(self):
        return {"ok": True, "usage": {}}


class _ConnectErrorOnceTransport:
    """The first upstream hop raises a connect error; the retry answers 200."""

    calls: list[tuple[str, bytes]] = []
    failures_remaining = 1

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def post(self, url, content=None, headers=None):
        type(self).calls.append((str(url), content))
        if type(self).failures_remaining:
            type(self).failures_remaining -= 1
            raise httpx.ConnectError("All connection attempts failed")
        return _FakeUpstreamResponse()

    async def aclose(self) -> None:
        return None


class _FakeRequest:
    def __init__(self, route: str, payload: dict) -> None:
        self.headers = {"Content-Type": "application/json"}
        self.state = SimpleNamespace(
            auth_context={"key_fingerprint": "strata-recovery-test"}
        )
        self.url = SimpleNamespace(path=f"/v1/{route}")
        self.method = "POST"
        self.payload = payload

    async def body(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def _route_handoff_stack(monkeypatch, *, current: str, models: dict):
    """Wire the local request hotpath + recovery call site to in-memory fakes.

    No queue, no sockets, no files: ``_begin_queued_request`` is stubbed, the
    upstream hop is ``_ConnectErrorOnceTransport`` and the caretaker client is a
    recording ``CaretakerClient`` over ``MockTransport``.
    """
    def resolve(name: str) -> str:
        if name in models:
            return name
        raise ValueError(f"Model '{name}' not found")

    manager = server.model_manager
    monkeypatch.setattr(manager, "models", models)
    monkeypatch.setattr(manager, "resolve_model", resolve)
    monkeypatch.setattr(manager, "get_current_model", AsyncMock(return_value=current))
    monkeypatch.setattr(manager, "is_unloaded", False)
    monkeypatch.setattr(manager, "is_switch_allowed", Mock(return_value=True))
    monkeypatch.setattr(manager, "current_runtime_uses_mmproj", lambda *a, **k: False)
    monkeypatch.setattr(manager, "save_current_context", AsyncMock())
    monkeypatch.setattr(manager, "restore_current_context", AsyncMock())
    monkeypatch.setattr(manager, "mark_loaded_by_caretaker", Mock())
    monkeypatch.setattr(manager, "adopt_daemon_state", Mock())
    monkeypatch.setattr(
        manager, "resolve_reload_target", lambda requested=None: requested or current
    )
    # Forbidden llama entry points: plain spies, asserted untouched AFTER the call.
    monkeypatch.setattr(manager, "load", AsyncMock())
    monkeypatch.setattr(manager, "switch_model", AsyncMock())
    monkeypatch.setattr(manager, "_start_server", AsyncMock())
    monkeypatch.setattr(manager, "backend_health_ok", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "backend_serves_model", AsyncMock(return_value=False))
    monkeypatch.setattr(manager, "_config_drifted", Mock(return_value=False))

    monkeypatch.setattr(gw_routing, "_desired_runtime_vision_enabled", lambda *a, **k: False)
    monkeypatch.setattr(gw_routing, "_set_request_usage_metadata", lambda *a, **k: None)
    monkeypatch.setattr(
        gw_routing,
        "_begin_queued_request",
        AsyncMock(return_value=("req-strata-recovery", None)),
    )
    monkeypatch.setattr(gw_routing, "_reset_startup_check_status", lambda **kwargs: 1)

    async def _run_operation(**kwargs):
        return await kwargs["operation"]()

    monkeypatch.setattr(gw_routing, "_run_guardian_operation", _run_operation)
    monkeypatch.setattr(models_mod, "_model_manager", manager)
    monkeypatch.setattr(models_mod, "_model_switch_lock", asyncio.Lock())
    monkeypatch.setattr(models_mod, "_reset_startup_check_status", lambda **kwargs: 1)
    monkeypatch.setattr(models_mod, "_run_guardian_operation", _run_operation)
    monkeypatch.setattr(models_mod, "_ModelLoadError", ModelLoadError)
    return manager


@pytest.mark.parametrize(
    ("model_id", "models"),
    [
        (
            STRATA_MODEL,
            {STRATA_MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}},
        ),
        # Default is llama: if the route's resolved engine were dropped before the
        # recovery call, ensure_backend would resolve llama and post `/ensure`.
        (
            f"{STRATA_MODEL}@strata",
            {
                STRATA_MODEL: {
                    "engines": {"llama": {}, "strata": {}},
                    "default_engine": "llama",
                }
            },
        ),
    ],
    ids=["bare-default-strata", "explicit-strata-over-llama-default"],
)
async def test_proxy_connect_error_recovery_posts_strata_ensure(
    monkeypatch, model_id, models
):
    """The routed engine flows from the proxy connect-error call site into recovery.

    Exercises the call site itself (``routing.py`` connect-error handler →
    ``reload_backend_after_connect_error(path, error, engine=engine)``) instead of
    passing ``engine="strata"`` to the recovery directly: a request routed to strata
    whose first upstream hop fails with a connect error must post ``/strata/ensure``
    (never llama's ``/ensure``), and the retried request must return 200.
    """
    manager = _route_handoff_stack(monkeypatch, current=STRATA_MODEL, models=models)
    client, seen = _recording_client(
        lambda req: httpx.Response(200, json=_strata_ensure_body())
    )
    crt.init(model_manager=manager, caretaker_client=client)
    _ConnectErrorOnceTransport.calls = []
    _ConnectErrorOnceTransport.failures_remaining = 1
    monkeypatch.setattr(
        gw_routing.httpx, "AsyncClient", _ConnectErrorOnceTransport
    )
    request = _FakeRequest(
        "chat/completions",
        {"model": model_id, "stream": False, "messages": []},
    )

    response = await server.proxy_v1_post(
        "chat/completions", request, client_id="strata-recovery-test"
    )

    assert response.status_code == 200
    assert [url for url, _body in _ConnectErrorOnceTransport.calls] == [
        f"{STRATA_URL}/chat/completions",
        f"{STRATA_URL}/chat/completions",
    ]
    assert _paths(seen) == [STRATA_ROUTE]
    assert json.loads(seen[0].content)["model"] == f"{STRATA_MODEL}@strata"
    _assert_no_llama_activity(manager)
