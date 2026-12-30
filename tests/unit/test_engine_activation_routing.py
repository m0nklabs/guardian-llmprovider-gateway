"""Engine-routed caretaker activation, and the catalogue data that decides it.

Measured defect (production host, 2026-12-09): Guardian resolved the ``@strata``
suffix correctly and then asked caretaker's LLAMA route (``POST /ensure``) to
reload a strata model.  Caretaker #53 answers ``409 model_engine_not_served``
with ``serve_route: /strata/ensure``; Guardian correctly refused a local
fallback and surfaced a 503 — but it never tried the route that can serve the
model.  A BARE name whose catalogue ``default_engine`` is strata failed for the
same reason, because that field was not adopted from caretaker's catalog at all.

Contract pinned here:

* the resolved engine (an explicit ``@engine`` suffix, else the catalogue's
  ``default_engine`` / its only variant / a flat ``kind``) picks caretaker's
  control surface: ``/ensure`` for llama, ``/<engine>/ensure`` otherwise — chosen
  ONCE, never as a fallback chain (which would activate twice and hide the real
  refusal);
* a caretaker rejection stays a typed error that NAMES the route, and never
  becomes a local-backend fallback (Guardian must not become a second
  controller);
* a bare name follows the engine the catalogue resolves it to, for the upstream
  hop as well as the activation;
* caretaker's engine surface has its own response shape (``up`` / ``model``),
  including an ADOPTED engine whose identity caretaker reports as unknown;
* ``engines`` and ``default_engine`` are adopted from caretaker's catalog
  through the existing launch-field merge, so discovery advertises
  ``<model>@strata`` and a bare name can be routed at all.

Every dependency is an in-memory fake or an ``httpx.MockTransport``: these tests
open no socket and touch no live service or configuration file.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import HTTPException

from app import config_loader
from app.engine.manager import ModelLoadError
from app.gateway import caretaker_runtime as crt
from app.gateway import engine_routing
from app.gateway import routing as gw_routing
from app.gateway.caretaker_client import (
    CaretakerClient,
    CaretakerModelNotFound,
    CaretakerUnavailable,
)
from app.local_inference.model_registry import ModelRegistry
from app.paths import local_models_file
from app.proxy import server
from tests.unit._strata_fixtures import make_strata_manager

LOCAL_PROVIDER = local_models_file().name.removesuffix(".settings.yaml")

DEFAULT_URL = server.LLAMA_SERVER_URL
LLAMA_URL = "http://127.0.0.1:11440/v1"
STRATA_URL = "http://127.0.0.1:11460/v1"
BASALT_URL = "http://127.0.0.1:11470/v1"

MODEL = "qwen4-35b-a3b"
RELOAD_TARGET = "qwen4-35b-a3b-loop"
OTHER = "llama-3.2-3b"


# ── fixtures shared by the groups below ──────────────────────────────


def _install_engine_urls(monkeypatch, engine_urls, *, provider=LOCAL_PROVIDER):
    """Publish an ``engine_urls`` block in the live CONFIG provider section."""
    providers = dict(config_loader.CONFIG.get("providers") or {})
    document: dict = {}
    if engine_urls is not None:
        document["engine_urls"] = engine_urls
    providers[provider] = document
    monkeypatch.setitem(config_loader.CONFIG, "providers", providers)


def _without_engine_urls(monkeypatch):
    """A configuration written before engine routing: no engine_urls at all."""
    monkeypatch.setitem(config_loader.CONFIG, "providers", {})


@pytest.fixture(autouse=True)
def _reset_runtime():
    crt.init(model_manager=None, caretaker_client=None)
    yield
    crt.init(model_manager=None, caretaker_client=None)


def _strata_ensure_body(model: str | None = MODEL) -> dict:
    """``POST /strata/ensure`` 200 body, as caretaker actually returns it.

    ``model``/``profile``/``profile_source`` describe the engine's start
    target; an engine caretaker ADOPTED (started by hand, or before a caretaker
    restart) reports them as ``None``/``"unknown"`` because its launch
    configuration cannot be proven (caretaker's ``_profile_report``).
    """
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
        "already_running": True,
    }


# ── the client: which caretaker route is called ──────────────────────


def _recording_client(status: int = 200, body: dict | None = None) -> tuple[CaretakerClient, list]:
    """A real ``CaretakerClient`` over ``MockTransport`` that records requests."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body if body is not None else {"ok": True})

    client = CaretakerClient(
        management_url="http://caretaker.test:11441",
        api_key="secret",
        _transport=httpx.MockTransport(handler),
    )
    return client, seen


async def test_a_strata_engine_posts_to_the_strata_route() -> None:
    """(a) ``engine="strata"`` → ``POST /strata/ensure``, not llama's ``/ensure``."""
    client, seen = _recording_client(body=_strata_ensure_body())

    await client.ensure(MODEL, engine="strata")

    assert len(seen) == 1
    assert seen[0].url.path == "/strata/ensure"
    assert json.loads(seen[0].content)["model"] == MODEL


async def test_b_llama_and_no_engine_keep_the_plain_ensure_route() -> None:
    """(b) llama — explicit or implied by no engine — keeps ``POST /ensure``."""
    for engine in ("llama", None):
        client, seen = _recording_client()
        await client.ensure(MODEL, engine=engine)
        assert [request.url.path for request in seen] == ["/ensure"], engine


async def test_c_a_wrong_route_rejection_stays_typed() -> None:
    """(c) caretaker's ``409 model_engine_not_served`` is a typed rejection.

    The body is the real #53 shape. It must not be mistaken for an unknown
    model, and it must carry the status so the runtime can refuse the local
    fallback instead of spawning a second controller.
    """
    body = {
        "error": "model_engine_not_served",
        "message": "POST /ensure drives the llama engine only — use POST /strata/ensure for it",
        "model": MODEL,
        "engine": "strata",
        "serve_route": "/strata/ensure",
    }
    client, _ = _recording_client(status=409, body=body)

    with pytest.raises(CaretakerUnavailable) as excinfo:
        await client.ensure(MODEL)

    assert excinfo.value.status_code == 409


async def test_c_a_missing_engine_route_is_not_an_unknown_model() -> None:
    """A 404 on an engine route means the ROUTE is missing (older caretaker).

    The llama route's ``404 model_not_found`` contract does not apply there:
    caretaker answers a model it cannot serve on an engine surface with 422 or a
    typed 409, so reporting "unknown model" would send the operator after the
    wrong thing. It stays an unexpected-status rejection (typed, no fallback).
    """
    client, _ = _recording_client(status=404, body={"detail": "Not Found"})

    with pytest.raises(CaretakerUnavailable) as excinfo:
        await client.ensure(MODEL, engine="strata")

    assert excinfo.value.status_code == 404
    assert not isinstance(excinfo.value, CaretakerModelNotFound)


# ── the runtime: rejection naming, response shape, engine resolution ──


class _StubClient:
    """Injected caretaker client: records the activation and answers ``result``."""

    def __init__(self, result: dict | None = None, side_effect=None) -> None:
        self.ensure = AsyncMock(return_value=result, side_effect=side_effect)
        self.supports_fresh_load = False


def _runtime_manager(models: dict) -> SimpleNamespace:
    return SimpleNamespace(
        models=models,
        is_switch_allowed=Mock(return_value=True),
        resolve_model=Mock(side_effect=lambda name: name),
        current_runtime_uses_mmproj=Mock(return_value=False),
        current_model=None,
        save_current_context=AsyncMock(),
        restore_current_context=AsyncMock(),
        mark_loaded_by_caretaker=Mock(),
    )


async def test_d_rejection_names_the_engine_route_and_never_falls_back(monkeypatch) -> None:
    """(d) The 409 stays typed, names ``/strata/ensure``, and no local fallback.

    This is the safety property that was already right: a caretaker rejection
    means the daemon owns the backend, so Guardian must not spawn/switch
    locally. The message gains the route so the operator can see WHICH control
    surface refused.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    refusal = CaretakerUnavailable("http://caretaker.test:11441", status_code=409)
    client = _StubClient(side_effect=refusal)
    manager = _runtime_manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}})
    crt.init(model_manager=manager, caretaker_client=client)
    local_fallback = AsyncMock()

    with pytest.raises(ModelLoadError) as excinfo:
        await crt.ensure_backend(model=MODEL, engine="strata", local_fallback=local_fallback)

    message = str(excinfo.value)
    assert "/strata/ensure" in message
    assert "409" in message
    local_fallback.assert_not_awaited()
    client.ensure.assert_awaited_once()
    assert client.ensure.await_args.kwargs["engine"] == "strata"


async def test_e_an_adopted_engine_is_accepted_and_not_a_mismatch() -> None:
    """(e) ``/strata/ensure`` 200 for an engine caretaker adopted.

    Caretaker reports ``model: null`` / ``profile_source: "unknown"`` for an
    engine it did not start. That is "cannot prove", not "a different model":
    failing closed here would 503 every request against a legitimate warm
    engine.
    """
    client = _StubClient(result=_strata_ensure_body(model=None))
    manager = _runtime_manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}})
    crt.init(model_manager=manager, caretaker_client=client)

    result = await crt.ensure_backend(
        model=MODEL, engine="strata", local_fallback=AsyncMock()
    )

    assert result == "remote"
    manager.mark_loaded_by_caretaker.assert_called_once_with(
        MODEL, enable_vision=False, context_hint=None, llama_launch=False
    )


async def test_e_an_engine_naming_another_model_still_fails_closed() -> None:
    """(e) Positive evidence of a different model keeps the incident contract."""
    client = _StubClient(result=_strata_ensure_body(model=OTHER))
    manager = _runtime_manager({MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}})
    crt.init(model_manager=manager, caretaker_client=client)

    with pytest.raises(ModelLoadError, match="instead of requested"):
        await crt.ensure_backend(model=MODEL, engine="strata", local_fallback=AsyncMock())

    manager.mark_loaded_by_caretaker.assert_not_called()


async def test_f_activation_without_a_named_engine_resolves_the_catalogue_default(
    monkeypatch,
) -> None:
    """(f) Callers that only know a model name get the catalogue default engine.

    The Ollama bridge and the cloud vision fallback call ``ensure_backend`` with
    a name and no engine; a strata-default model must still reach
    ``/strata/ensure`` instead of the route that refuses it.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result=_strata_ensure_body())
    manager = _runtime_manager(
        {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}
    )
    crt.init(model_manager=manager, caretaker_client=client)

    result = await crt.ensure_backend(model=MODEL, local_fallback=AsyncMock())

    assert result == "remote"
    assert client.ensure.await_args.kwargs["engine"] == "strata"


async def test_f_activation_resolves_an_alias_to_the_canonical_engine(
    monkeypatch,
) -> None:
    """(f) An ALIAS targets the canonical entry's engine, not llama's route.

    ``ensure_backend`` is also called with a client-facing alias (the Ollama
    bridge does, and caretaker resolves aliases itself), while the engine
    declaration lives on the canonical entry. A direct name lookup would send an
    alias of a strata model to llama's ``/ensure`` and get the same 409.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result=_strata_ensure_body())
    manager = _runtime_manager(
        {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}
    )
    manager.resolve_model = Mock(
        side_effect=lambda name: MODEL if name == "qwen" else name
    )
    crt.init(model_manager=manager, caretaker_client=client)

    result = await crt.ensure_backend(model="qwen", local_fallback=AsyncMock())

    assert result == "remote"
    # The caller's id travels unchanged; caretaker resolves the alias itself.
    assert client.ensure.await_args.args[0] == "qwen"
    assert client.ensure.await_args.kwargs["engine"] == "strata"


async def test_f_activation_of_a_llama_model_sends_no_engine(monkeypatch) -> None:
    """(f) The historical llama model resolves to llama's route, unchanged."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result={"ok": True, "loaded_model": MODEL})
    manager = _runtime_manager({MODEL: {"engines": {"llama": {}, "strata": {}}, "default_engine": "llama"}})
    crt.init(model_manager=manager, caretaker_client=client)

    result = await crt.ensure_backend(model=MODEL, local_fallback=AsyncMock())

    assert result == "remote"
    assert client.ensure.await_args.kwargs["engine"] == "llama"
    assert engine_routing.caretaker_ensure_path("llama") == "/ensure"


# ── request routing: the bare name follows the resolved engine ────────


class _FakeRequest:
    """The request parts ``route_v1_post`` touches, and nothing else."""

    def __init__(self, route: str, payload: dict) -> None:
        self.headers = {"Content-Type": "application/json"}
        self.state = SimpleNamespace(auth_context={"key_fingerprint": "engine-test"})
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


def _resolver(models):
    def resolve(name: str) -> str:
        if name in models:
            return name
        raise ValueError(f"Model '{name}' not found")

    return resolve


def _request_stack(
    monkeypatch,
    models,
    *,
    current=OTHER,
    before_activation=None,
    mark_loaded_by_caretaker=None,
    is_unloaded=False,
    current_vision=False,
    auto_reload_model=None,
):
    """Wire the local path to in-memory fakes (no queue, no sockets, no files)."""
    monkeypatch.setattr(server.model_manager, "models", models)
    monkeypatch.setattr(server.model_manager, "resolve_model", _resolver(models))
    monkeypatch.setattr(
        server.model_manager, "get_current_model", AsyncMock(return_value=current)
    )
    monkeypatch.setattr(server.model_manager, "is_unloaded", is_unloaded)
    monkeypatch.setattr(server.model_manager, "is_switch_allowed", Mock(return_value=True))
    monkeypatch.setattr(
        server.model_manager,
        "current_runtime_uses_mmproj",
        lambda *a, **k: current_vision,
    )
    monkeypatch.setattr(server.model_manager, "save_current_context", AsyncMock())
    monkeypatch.setattr(server.model_manager, "restore_current_context", AsyncMock())
    monkeypatch.setattr(
        server.model_manager,
        "mark_loaded_by_caretaker",
        mark_loaded_by_caretaker or Mock(),
    )
    # Local llama probes the caretaker-outage decision tree may consult: these
    # must never run live from a test (and an engine-served model must never
    # consult them at all).
    monkeypatch.setattr(
        server.model_manager, "backend_health_ok", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        server.model_manager, "backend_serves_model", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        server.model_manager, "_config_drifted", Mock(return_value=False)
    )
    monkeypatch.setattr(
        gw_routing, "_desired_runtime_vision_enabled", lambda *a, **k: False
    )
    monkeypatch.setattr(gw_routing, "_set_request_usage_metadata", lambda *a, **k: None)
    monkeypatch.setattr(
        gw_routing,
        "_begin_queued_request",
        AsyncMock(return_value=("req-engine", None)),
    )
    monkeypatch.setattr(
        gw_routing,
        "_reset_startup_check_status",
        lambda **kwargs: 1,
    )
    if auto_reload_model is not None:
        monkeypatch.setattr(
            gw_routing,
            "_resolve_auto_reload_model",
            lambda requested=None: auto_reload_model,
        )

    # The runtime resolves a caller-omitted engine through ITS model manager;
    # bind it here so a routing test exercises the real lookup (and so the
    # split-resolution case below can prove the activation does NOT go back to
    # the live configuration).
    monkeypatch.setattr(crt, "_model_manager", server.model_manager)

    async def _run_operation(**kwargs):
        if before_activation is not None:
            before_activation()
        return await kwargs["operation"]()

    monkeypatch.setattr(gw_routing, "_run_guardian_operation", _run_operation)


async def _post(
    monkeypatch,
    model_id: str,
    *,
    models,
    current=OTHER,
    before_activation=None,
    mark_loaded_by_caretaker=None,
    is_unloaded=False,
    current_vision=False,
    auto_reload_model=None,
):
    _request_stack(
        monkeypatch,
        models,
        current=current,
        before_activation=before_activation,
        mark_loaded_by_caretaker=mark_loaded_by_caretaker,
        is_unloaded=is_unloaded,
        current_vision=current_vision,
        auto_reload_model=auto_reload_model,
    )
    request = _FakeRequest(
        "chat/completions",
        {"model": model_id, "stream": False, "messages": []},
    )
    _RecordingTransport.calls = []
    with patch.object(gw_routing.httpx, "AsyncClient", _RecordingTransport):
        response = await server.proxy_v1_post(
            "chat/completions", request, client_id="engine-test"
        )
    return response


def _single_call() -> tuple[str, dict]:
    assert len(_RecordingTransport.calls) == 1
    url, body = _RecordingTransport.calls[0]
    return url, json.loads(body)


async def test_g_a_bare_name_follows_the_declared_default_engine(monkeypatch) -> None:
    """(g) ``default_engine: strata`` → strata hop AND ``/strata/ensure``.

    Both halves of the measured defect: the control call must reach the route
    that serves the model, and the hop must not stay on llama's ``base_url``
    (11440 cannot serve a strata-only model).
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result=_strata_ensure_body())
    monkeypatch.setattr(crt, "_caretaker_client", client)
    models = {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}

    response = await _post(monkeypatch, MODEL, models=models)

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{STRATA_URL}/chat/completions"
    assert body["model"] == MODEL
    client.ensure.assert_awaited_once()
    assert client.ensure.await_args.args[0] == MODEL
    assert client.ensure.await_args.kwargs["engine"] == "strata"


async def test_g_a_bare_name_follows_the_single_declared_variant(monkeypatch) -> None:
    """(g) One variant is its own default — caretaker's rule, no field needed.

    ``default_engine`` is mandatory only from two variants on (caretaker #46),
    so Guardian must not invent a llama route for a strata-only entry that omits
    the field: the two sides would disagree about who serves the bare name.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result=_strata_ensure_body())
    monkeypatch.setattr(crt, "_caretaker_client", client)
    models = {MODEL: {"engines": {"strata": {}}}}

    response = await _post(monkeypatch, MODEL, models=models)

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{STRATA_URL}/chat/completions"
    assert client.ensure.await_args.kwargs["engine"] == "strata"


async def test_g_a_bare_name_follows_the_list_form_variants(monkeypatch) -> None:
    """(g) The list form ``engines: [strata]`` declares the same variant.

    Both declaration forms are documented (#190 normalizes them through
    ``declared_engines``), so a list-shaped entry must not read as "no
    engines": that would keep llama's hop AND llama's activation for a
    strata-only model — the 409 this PR removes.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result=_strata_ensure_body())
    monkeypatch.setattr(crt, "_caretaker_client", client)
    models = {MODEL: {"engines": ["strata"]}}

    response = await _post(monkeypatch, MODEL, models=models)

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{STRATA_URL}/chat/completions"
    assert client.ensure.await_args.kwargs["engine"] == "strata"


def test_g_resolved_engine_normalizes_both_declaration_forms() -> None:
    """(g) Mapping and list form resolve identically; nothing else is invented."""
    urls = {"strata": STRATA_URL, "llama": LLAMA_URL}
    for entry in (
        {"engines": {"strata": {}}},
        {"engines": ["strata"]},
        {"engines": ["strata"], "default_engine": "strata"},
    ):
        assert engine_routing.resolved_engine(entry, urls) == "strata", entry
    assert (
        engine_routing.resolved_engine(
            {"engines": ["llama", "strata"], "default_engine": "strata"},
            urls,
            selected="llama",
        )
        == "llama"
    )
    # A configured engine the entry does not offer, and an entry with no
    # engine declaration, stay unresolvable: no route is guessed.
    assert engine_routing.resolved_engine({"engines": ["vllm"]}, urls) is None
    assert engine_routing.resolved_engine({}, urls) is None
    # Without engine routing configured, nothing resolves at all.
    assert engine_routing.resolved_engine({"engines": ["strata"]}, {}) is None


async def test_g_an_activation_keeps_the_requests_engine_decision(monkeypatch) -> None:
    """(g) A config reload between admission and activation cannot split them.

    The request resolves its engine ONCE, from the ``engine_urls`` snapshot it
    also builds the hop with. ``engine_urls`` enabled afterwards (``POST
    /api/config/reload``) must not re-resolve the queued activation: the hop
    stays on llama's ``base_url``, so starting strata would leave the request
    pointed at a backend that is not serving it.
    """
    _without_engine_urls(monkeypatch)
    client = _StubClient(result={"ok": True, "loaded_model": MODEL})
    monkeypatch.setattr(crt, "_caretaker_client", client)
    models = {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}

    def _enable_engine_urls_mid_flight() -> None:
        providers = dict(config_loader.CONFIG.get("providers") or {})
        providers[LOCAL_PROVIDER] = {
            "engine_urls": {"llama": LLAMA_URL, "strata": STRATA_URL}
        }
        config_loader.CONFIG["providers"] = providers

    response = await _post(
        monkeypatch,
        MODEL,
        models=models,
        before_activation=_enable_engine_urls_mid_flight,
    )

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    # The activation follows the decision the hop was built from: llama's
    # route, not the strata engine the reload made visible.
    assert client.ensure.await_args.kwargs["engine"] == engine_routing.DEFAULT_ENGINE


async def test_g_an_explicit_llama_suffix_beats_a_strata_default(monkeypatch) -> None:
    """(g) The client's explicit choice wins over the catalogue default.

    ``qwen4@llama`` must activate llama (``/ensure``) and hop to the llama
    engine URL — inheriting the default (strata) would start the engine the
    client did not ask for.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result={"ok": True, "loaded_model": MODEL})
    monkeypatch.setattr(crt, "_caretaker_client", client)
    models = {MODEL: {"engines": {"llama": {}, "strata": {}}, "default_engine": "strata"}}

    response = await _post(monkeypatch, f"{MODEL}@llama", models=models)

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{LLAMA_URL}/chat/completions"
    assert body["model"] == MODEL
    assert client.ensure.await_args.kwargs["engine"] == "llama"


async def test_g_a_llama_default_keeps_base_url_and_the_plain_route(monkeypatch) -> None:
    """(g) A llama-default model routes exactly as before both halves."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result={"ok": True, "loaded_model": MODEL})
    monkeypatch.setattr(crt, "_caretaker_client", client)
    models = {MODEL: {"engines": {"llama": {}, "strata": {}}, "default_engine": "llama"}}

    response = await _post(monkeypatch, MODEL, models=models)

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert client.ensure.await_args.kwargs["engine"] == "llama"


# ── #241: the explicit-engine flag on the three hotpath activation sites ──


@pytest.mark.parametrize(
    ("activation_site", "stack_kwargs"),
    [
        ("auto_switch", {"current": OTHER}),
        ("runtime_reload", {"current": MODEL, "current_vision": True}),
        ("auto_reload", {"current": MODEL, "is_unloaded": True, "auto_reload_model": MODEL}),
    ],
)
@pytest.mark.parametrize(
    ("requested_id", "expected_wire_model"),
    [
        (MODEL, MODEL),
        (f"{MODEL}@strata", f"{MODEL}@strata"),
    ],
    ids=["bare-catalogue-resolved", "explicit-strata-suffix"],
)
async def test_hotpath_activation_wire_body_follows_the_208_contract(
    monkeypatch, activation_site, stack_kwargs, requested_id, expected_wire_model
) -> None:
    """(#241) Only a client ``@engine`` suffix travels as ``<model>@<engine>``.

    PR #208's contract distinguishes the CLIENT's explicit ``@engine`` suffix
    (send ``<model>@<engine>``) from an engine resolved from the catalogue
    (send the bare id; caretaker resolves the same default). All three hotpath
    activation call sites passed ``engine_is_explicit=bool(engine)``, which
    marks a catalogue-resolved engine explicit too: a bare request whose
    ``default_engine`` is strata reached ``/strata/ensure`` as
    ``<model>@strata`` instead of the bare id.

    Each call site (auto-switch, same-model runtime reload, auto-reload while
    unloaded) is exercised with both request shapes and the wire body is
    recorded by a real ``CaretakerClient`` over ``MockTransport``.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client, seen = _recording_client(body=_strata_ensure_body())
    monkeypatch.setattr(crt, "_caretaker_client", client)
    models = {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}

    response = await _post(
        monkeypatch,
        requested_id,
        models=models,
        **stack_kwargs,
    )

    assert response.status_code == 200, activation_site
    assert [request.url.path for request in seen] == ["/strata/ensure"], activation_site
    assert json.loads(seen[0].content)["model"] == expected_wire_model, activation_site


async def test_206_explicit_suffix_wins_on_the_unloaded_auto_reload_activation(
    monkeypatch,
) -> None:
    """(#206) The request's ``@basalt`` wins over the catalogue default on auto-reload.

    Regression guard for the #205 precedence at the unloaded auto-reload ensure:
    reverting ``engine or engine_for_activation(reload_model)`` to
    ``engine=engine_for_activation(reload_model)`` must fail this test.

    The reload target is deliberately a DIFFERENT bare catalogue model from the
    resolved request (the pinned/fallback shape the auto-reload branch
    supports). A namespaced ``<local-provider>/<brand>/<model>@basalt`` request
    resolves to its bare canonical name before activation, so a reload target
    equal to that canonical name makes ``target == requested_model`` true and
    the old expression passes — vacuous. Only a different target reaches the
    ``_engine_for_activation`` fallback that resolves the catalogue default
    (strata) and drops the request's explicit engine.
    """
    _install_engine_urls(
        monkeypatch,
        {"strata": STRATA_URL, "basalt": BASALT_URL, "llama": LLAMA_URL},
    )
    ensure_body = _strata_ensure_body(model=RELOAD_TARGET)
    ensure_body["engine"] = "basalt"
    client, seen = _recording_client(body=ensure_body)
    monkeypatch.setattr(crt, "_caretaker_client", client)

    # Record every activation invocation, not only the last one, so the
    # assertion names the call site the auto-reload branch actually ran.
    activations: list[tuple[str | None, str | None, bool]] = []
    original_ensure_backend = crt.ensure_backend

    async def _recording_ensure_backend(**kwargs):
        activations.append(
            (
                kwargs.get("model"),
                kwargs.get("engine"),
                kwargs.get("engine_is_explicit"),
            )
        )
        return await original_ensure_backend(**kwargs)

    monkeypatch.setattr(crt, "ensure_backend", _recording_ensure_backend)

    models = {
        MODEL: {
            "brand": "qwen",
            "engines": {"strata": {}, "basalt": {}, "llama": {}},
            "default_engine": "strata",
        },
        RELOAD_TARGET: {
            "brand": "qwen",
            "engines": {"strata": {}, "basalt": {}, "llama": {}},
            "default_engine": "strata",
        },
    }

    response = await _post(
        monkeypatch,
        f"{LOCAL_PROVIDER}/qwen/{MODEL}@basalt",
        models=models,
        current=MODEL,
        is_unloaded=True,
        auto_reload_model=RELOAD_TARGET,
    )

    assert response.status_code == 200
    # The auto-reload activation targets the engine the CLIENT named, for the
    # reload target it actually activates.
    assert activations == [(RELOAD_TARGET, "basalt", True)]
    # The outgoing caretaker route/body proves which control surface and
    # variant the auto-reload call used (not just a recorded kwarg).
    assert [request.url.path for request in seen] == ["/basalt/ensure"]
    assert json.loads(seen[0].content)["model"] == f"{RELOAD_TARGET}@basalt"
    # The upstream hop follows the same explicit suffix and carries the
    # canonical request model.
    url, body = _single_call()
    assert url == f"{BASALT_URL}/chat/completions"
    assert body["model"] == MODEL


# ── the request hotpath: a strata switch never enters the llama path ──


def _isolate_manager_state_files(monkeypatch, tmp_path) -> None:
    """Keep the llama runtime-state files out of the repository."""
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


async def test_i_a_strata_switch_never_builds_llama_args_or_starts_llama(
    monkeypatch, tmp_path
) -> None:
    """(i) A working ``/strata/ensure`` must not touch the llama lifecycle.

    Measured on the deployed ``0294334``: the remote activation answered 200,
    then the llama-only state mirror built CLI args from the pathless strata
    entry and raised ``KeyError('path')`` — the request 500'd although the
    engine was serving it.  The mirror now dispatches on the resolved engine,
    so the request keeps its strata hop and no llama args are built, no launch
    signature is written and ``load``/``switch_model`` never run.

    The real manager's ``mark_loaded_by_caretaker`` is wired in on purpose:
    the stub used by the other activation tests hid this defect.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(result=_strata_ensure_body())
    monkeypatch.setattr(crt, "_caretaker_client", client)
    _isolate_manager_state_files(monkeypatch, tmp_path)
    manager = make_strata_manager(tmp_path, model=MODEL)
    built = Mock(wraps=manager._build_args_string)
    manager._build_args_string = built
    local_start = AsyncMock()
    monkeypatch.setattr(server.model_manager, "switch_model", local_start)
    monkeypatch.setattr(server.model_manager, "load", local_start)
    models = {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}

    response = await _post(
        monkeypatch,
        MODEL,
        models=models,
        mark_loaded_by_caretaker=manager.mark_loaded_by_caretaker,
    )

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{STRATA_URL}/chat/completions"
    assert body["model"] == MODEL
    # No llama args were built and no local llama lifecycle was started.
    built.assert_not_called()
    local_start.assert_not_awaited()
    assert not (tmp_path / "config" / "current_model.sig").exists()
    # The active-model identity is still mirrored for the gateway's routing.
    assert manager.current_model == MODEL


async def test_i_an_unreachable_caretaker_for_a_strata_model_is_a_typed_503(
    monkeypatch,
) -> None:
    """(i) No local fallback for an engine-owned model: typed 503, no spawn.

    The historical caretaker-outage fallback runs the local llama lifecycle.
    For a model served by another engine that path has nothing to launch (the
    ``KeyError('path')`` 500) and would start the wrong backend, so it must
    fail closed with a typed, explanatory error only.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client = _StubClient(side_effect=CaretakerUnavailable("http://caretaker.test:11441"))
    monkeypatch.setattr(crt, "_caretaker_client", client)
    local_start = AsyncMock()
    monkeypatch.setattr(server.model_manager, "switch_model", local_start)
    monkeypatch.setattr(server.model_manager, "load", local_start)
    models = {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}}

    with pytest.raises(HTTPException) as excinfo:
        await _post(monkeypatch, MODEL, models=models)

    assert excinfo.value.status_code == 503
    assert "no local lifecycle" in str(excinfo.value.detail)
    local_start.assert_not_awaited()


# ── adoption: caretaker's catalog drives discovery ───────────────────


def _write_catalogue(tmp_path: Path) -> tuple[Path, dict]:
    """A provider document + caretaker catalog entry, as production has them."""
    catalogue = {
        "health_polls": 400,
        "models": {
            MODEL: {
                # Exactly the production shape (caretaker #46/#47): an engines
                # block plus the default engine for the bare name.
                "default_engine": "strata",
                "engines": {
                    "strata": {
                        "engine": "strata",
                        "strata": {"model": "UD-Q4_K_XL", "port": 11460},
                    }
                },
            },
            OTHER: {"path": "/models/llama-3.2-3b.gguf", "ngl": 99},
        },
    }
    catalogue_path = tmp_path / "models.local.settings.yaml"
    catalogue_path.write_text(json.dumps(catalogue), encoding="utf-8")
    provider_doc = {
        # The provider document carries identity only (brand), never the
        # engine fields — those are caretaker-owned, adopted at read time.
        "models": {MODEL: {"brand": "qwen"}, OTHER: {"brand": "llama"}},
        "launch_settings_file": str(catalogue_path),
    }
    provider_path = tmp_path / "ai-kvm2-local.settings.yaml"
    provider_path.write_text(json.dumps(provider_doc), encoding="utf-8")
    return provider_path, catalogue


def test_h_the_caretaker_catalog_is_adopted_into_the_registry(tmp_path) -> None:
    """(h) ``engines`` AND ``default_engine`` reach the registry from the catalog.

    Both are engine-selection data caretaker owns, exactly like ``path`` and
    ``kv_type``: without ``engines`` discovery has nothing to attach a suffix
    to, and without ``default_engine`` a bare name cannot be routed to the
    engine that serves it. A field the provider document sets itself still wins
    (the merge is an adoption default, not an overwrite).
    """
    provider_path, _catalogue = _write_catalogue(tmp_path)

    registry = ModelRegistry(config_path=str(provider_path))

    assert registry.models[MODEL]["engines"] == {
        "strata": {"engine": "strata", "strata": {"model": "UD-Q4_K_XL", "port": 11460}}
    }
    assert registry.models[MODEL]["default_engine"] == "strata"
    # Identity stays registry-owned and the existing behaviour is untouched.
    assert registry.models[MODEL]["brand"] == "qwen"


def test_h_a_provider_override_still_wins_over_the_catalog(tmp_path) -> None:
    """(h) An explicit value in the provider document is not overwritten."""
    provider_path, _catalogue = _write_catalogue(tmp_path)
    document = json.loads(provider_path.read_text(encoding="utf-8"))
    document["models"][MODEL]["default_engine"] = "llama"
    provider_path.write_text(json.dumps(document), encoding="utf-8")

    registry = ModelRegistry(config_path=str(provider_path))

    assert registry.models[MODEL]["default_engine"] == "llama"


async def test_h_adopted_engines_are_advertised_as_a_suffixed_model(
    tmp_path, monkeypatch
) -> None:
    """(h) ``/v1/models`` goes from one id to two, driven only by the catalog.

    This is the discovery half of the measured defect: with the suffix missing a
    client cannot even select the engine, whatever the routing does with an
    id it never saw.
    """
    import app.gateway.model_discovery as model_discovery

    provider_path, _catalogue = _write_catalogue(tmp_path)
    registry = ModelRegistry(config_path=str(provider_path))
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})

    manager = SimpleNamespace(
        models=registry.models,
        get_public_model_map=lambda: {MODEL: MODEL, OTHER: OTHER},
    )
    monkeypatch.setattr(model_discovery, "_model_manager", manager)
    monkeypatch.setattr(
        model_discovery, "_local_namespaced_addresses", lambda: {}
    )

    async def _fake_entry(public_name, canonical, client_id, *, engine=None):
        return {"id": public_name, "object": "model"}

    monkeypatch.setattr(model_discovery, "build_model_metadata_entry", _fake_entry)
    monkeypatch.setattr(
        model_discovery, "_key_can_access_cloud", lambda request, client_id: False
    )
    monkeypatch.setattr(
        model_discovery, "_failover_registry", SimpleNamespace(_groups={})
    )
    monkeypatch.setattr(model_discovery, "_schedule_catalog_self_heal", lambda: None)

    payload = await model_discovery.list_models(
        request=SimpleNamespace(headers={}, state=SimpleNamespace()),
        client_id="engine-test",
    )

    ids = [entry["id"] for entry in payload["data"]]
    assert MODEL in ids
    assert f"{MODEL}@strata" in ids
    # The llama-only entry has no engine variants: no suffix is invented.
    assert f"{OTHER}@strata" not in ids


# ── the re-bind poll: explicit engine suffix on the wire ──────────────


def _rebind_poll_manager() -> SimpleNamespace:
    """The manager surface ``ensure_backend`` touches during a restart window."""
    return SimpleNamespace(
        models={
            MODEL: {"engines": {"llama": {}, "strata": {}}, "default_engine": "strata"}
        },
        is_switch_allowed=Mock(return_value=True),
        resolve_model=Mock(side_effect=lambda name: name),
        current_runtime_uses_mmproj=Mock(return_value=False),
        current_model=None,
        save_current_context=AsyncMock(),
        restore_current_context=AsyncMock(),
        mark_loaded_by_caretaker=Mock(),
        adopt_daemon_state=Mock(),
        backend_health_ok=AsyncMock(return_value=True),
        backend_serves_model=AsyncMock(return_value=False),
        _config_drifted=Mock(return_value=False),
    )


def _restart_window_client(
    *, success_body: dict, fail_first: int = 3
) -> tuple[CaretakerClient, list[tuple[str, dict]]]:
    """A real ``CaretakerClient`` over ``MockTransport`` in a restart window.

    The first two probes and the first poll attempt get a hard
    connection-refused (the daemon's management port is momentarily closed);
    the next poll attempt succeeds. Every request is recorded as
    ``(path, json_body)`` so the test pins what the re-bind poll puts on the wire.
    """
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        if len(seen) <= fail_first:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json=success_body)

    client = CaretakerClient(
        management_url="http://caretaker.test:11441",
        api_key="secret",
        _transport=httpx.MockTransport(handler),
    )
    return client, seen


async def test_rebind_poll_sends_the_explicit_engine_suffix(monkeypatch) -> None:
    """(#238) The re-bind poll must carry ``<model>@<engine>`` for an explicit engine.

    An explicit ``@llama`` request that hits a caretaker restart window reaches
    the re-bind poll. Before the fix that poll called ``_remote_ensure`` without
    ``engine_is_explicit``, so it sent the BARE id and caretaker resolved the
    catalogue default (strata), refusing ``/ensure`` with ``409
    model_engine_not_served`` instead of adopting the restarted daemon.
    """
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client, seen = _restart_window_client(
        success_body={"ok": True, "loaded_model": MODEL}
    )
    monkeypatch.setattr(crt, "_ever_reached_caretaker", True)
    crt.init(model_manager=_rebind_poll_manager(), caretaker_client=client)
    local_fallback = AsyncMock()

    result = await crt.ensure_backend(
        model=MODEL,
        engine="llama",
        engine_is_explicit=True,
        local_fallback=local_fallback,
    )

    assert result == "remote"
    local_fallback.assert_not_awaited()
    # 2 probes + the failing first poll attempt + the successful poll attempt:
    # every request in the window names the llama variant, including the poll.
    assert len(seen) == 4
    assert [path for path, _body in seen] == ["/ensure"] * 4
    assert [body["model"] for _path, body in seen] == [f"{MODEL}@llama"] * 4


async def test_rebind_poll_keeps_the_bare_id_for_a_catalogue_resolved_engine(
    monkeypatch,
) -> None:
    """(#238, #208 contract) A catalogue-resolved engine keeps the bare id on the poll.

    The suffix is only for an engine the CLIENT asked for with ``@engine``. A
    bare request whose catalogue entry resolved llama (no explicit suffix) must
    keep sending the bare id, so caretaker resolves the same default on its
    side. The re-bind poll must not over-apply the suffix to every engine.
    """
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    client, seen = _restart_window_client(
        success_body={"ok": True, "loaded_model": MODEL}
    )
    monkeypatch.setattr(crt, "_ever_reached_caretaker", True)
    crt.init(model_manager=_rebind_poll_manager(), caretaker_client=client)
    local_fallback = AsyncMock()

    result = await crt.ensure_backend(
        model=MODEL,
        engine="llama",
        local_fallback=local_fallback,
    )

    assert result == "remote"
    local_fallback.assert_not_awaited()
    assert len(seen) == 4
    assert [path for path, _body in seen] == ["/ensure"] * 4
    assert [body["model"] for _path, body in seen] == [MODEL] * 4
