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
* the explicit id travels as ``<model>@strata`` in the body (guardian#208);
* a strata ensure that fails — a mapped 503, a 409 refusal, a transport failure, or a
  start conflict answered by the bounded swap — never falls back to llama; the swap
  releases and re-ensures strata only;
* the llama health probe (``backend_health_ok``) is not consulted for a strata engine
  (guardian#218), success or failure.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from app import config_loader
from app.engine.manager import ModelLoadError
from app.gateway import caretaker_runtime as crt
from app.gateway.caretaker_client import CaretakerClient
from app.local_inference import models as models_mod
from app.paths import local_models_file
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
        self.load = AsyncMock(side_effect=AssertionError("llama local fallback must not run"))
        self.switch_model = AsyncMock(
            side_effect=AssertionError("llama local switch must not run")
        )
        self.backend_health_ok = AsyncMock(
            side_effect=AssertionError("llama health probe must not run for strata")
        )

    async def get_current_model(self):
        return STRATA_MODEL

    def resolve_reload_target(self, requested_model):
        return requested_model or STRATA_MODEL


def _make_manager(tmp_path):
    """A real strata manager whose llama lifecycle entry points are spies."""
    manager = make_strata_manager(tmp_path)
    manager.load = AsyncMock(side_effect=AssertionError("llama local load must not run"))
    manager.switch_model = AsyncMock(
        side_effect=AssertionError("llama local switch must not run")
    )
    manager._start_server = AsyncMock(
        side_effect=AssertionError("llama-server must not be started")
    )
    manager.backend_health_ok = AsyncMock(
        side_effect=AssertionError("llama health probe must not run for strata")
    )
    manager.backend_serves_model = AsyncMock(
        side_effect=AssertionError("llama identity probe must not run for strata")
    )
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
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()
    manager.backend_health_ok.assert_not_called()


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
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.backend_health_ok.assert_not_called()
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.backend_health_ok.assert_not_called()
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()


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
    manager.backend_health_ok.assert_not_called()
    manager.load.assert_not_awaited()
    manager.switch_model.assert_not_awaited()
