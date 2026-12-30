"""Engine-suffixed local model ids — ``<model-id>@<engine>``.

Contract (operator decision, 2026-12-08):

* the separator is ``@`` at the END of the id, and only the **last** ``@`` can
  start a suffix (``a@b@strata`` → model ``a@b``, engine ``strata``);
* a tail is a suffix only when it names an engine configured in the local
  provider's ``engine_urls:`` map — an unknown tail keeps the whole string as
  the model id, so ``naam@vllm`` keeps the pre-existing
  ``404 model_not_served`` path instead of silently falling back to
  ``base_url``;
* without ``engine_urls`` nothing changes: the model list carries no suffix
  ids and every request is routed exactly as before;
* with a suffix, the upstream hop goes to that engine's URL and the backend
  body carries the bare model name — engines do not know the suffix.

Every dependency is an in-memory fake and the local transport is a recorder, so
these tests open no socket and touch no live service or configuration file.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

import app.gateway.model_discovery as model_discovery
from app import config_loader
from app.gateway import routing as gw_routing
from app.paths import local_models_file
from app.proxy import server

#: Name of the provider document that owns the local model registry — derived
#: exactly like production, never a second literal.
LOCAL_PROVIDER = local_models_file().name.removesuffix(".settings.yaml")

DEFAULT_URL = server.LLAMA_SERVER_URL
LLAMA_URL = "http://127.0.0.1:11440/v1"
STRATA_URL = "http://127.0.0.1:11460/v1"

MODEL = "qwen4-35b-a3b"
OTHER = "llama-3.2-3b"
NESTED = "a@b"


# ── configuration fixture ─────────────────────────────────────────────


def _install_engine_urls(monkeypatch, engine_urls, *, provider=LOCAL_PROVIDER):
    """Publish an ``engine_urls`` block in the live CONFIG provider section."""
    providers = dict(config_loader.CONFIG.get("providers") or {})
    document: dict = {}
    if engine_urls is not None:
        document["engine_urls"] = engine_urls
    providers[provider] = document
    monkeypatch.setitem(config_loader.CONFIG, "providers", providers)


def _without_engine_urls(monkeypatch):
    """A configuration written before this feature: no engine_urls at all."""
    monkeypatch.setitem(config_loader.CONFIG, "providers", {})


# ── discovery: the advertised id list ────────────────────────────────


class _FakeDiscoveryManager:
    def __init__(self, public_map, models=None):
        self._public_map = public_map
        self.models = models if models is not None else {}

    def get_public_model_map(self):
        return self._public_map


async def _fake_entry(public_name, canonical, client_id, *, engine=None):
    return {"id": public_name, "object": "model"}


async def _list_ids(monkeypatch, public_map, models, namespaced=None):
    monkeypatch.setattr(
        model_discovery, "_model_manager", _FakeDiscoveryManager(public_map, models)
    )
    monkeypatch.setattr(
        model_discovery, "_local_namespaced_addresses", lambda: dict(namespaced or {})
    )
    monkeypatch.setattr(model_discovery, "build_model_metadata_entry", _fake_entry)
    monkeypatch.setattr(
        model_discovery, "_key_can_access_cloud", lambda request, client_id: False
    )
    monkeypatch.setattr(
        model_discovery, "_failover_registry", SimpleNamespace(_groups={})
    )
    payload = await model_discovery.list_models(
        request=SimpleNamespace(headers={}, state=SimpleNamespace()),
        client_id="engine-test",
    )
    return payload["data"]


async def test_a_without_engine_urls_the_id_list_is_unchanged(monkeypatch):
    """(a) An installation without the field sees exactly today's list."""
    _without_engine_urls(monkeypatch)
    data = await _list_ids(
        monkeypatch,
        {MODEL: MODEL, OTHER: OTHER},
        {MODEL: {"engines": {"strata": {}}}, OTHER: {}},
    )

    assert [entry["id"] for entry in data] == [MODEL, OTHER]


async def test_b_engine_variants_are_advertised_next_to_the_model(monkeypatch):
    """(b) A declared variant whose engine has a URL becomes ``naam@engine``."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    data = await _list_ids(
        monkeypatch,
        {MODEL: MODEL, OTHER: OTHER},
        {
            MODEL: {"engines": {"strata": {"context": 262144}}},
            OTHER: {},
        },
    )

    assert [entry["id"] for entry in data] == [MODEL, f"{MODEL}@strata", OTHER]
    assert data[1]["engine"] == "strata"


async def test_b_declared_variant_without_configured_engine_is_not_advertised(
    monkeypatch,
):
    """Only the intersection is usable: a variant with no engine URL is hidden."""
    _install_engine_urls(monkeypatch, {"llama": LLAMA_URL})
    data = await _list_ids(
        monkeypatch,
        {MODEL: MODEL},
        {MODEL: {"engines": {"strata": {}, "llama": {}}}},
    )

    assert [entry["id"] for entry in data] == [MODEL, f"{MODEL}@llama"]


async def test_b_an_unusable_engine_url_is_not_advertised(monkeypatch):
    """A hostless URL is not an engine: ``http://`` never becomes ``@strata``.

    Pins the finding: the scheme check alone accepted ``http://``, normalized
    it to ``http:`` and published ``@strata`` — an advertised id that failed
    only once a request used it. The usable engine next to it stays.
    """
    _install_engine_urls(monkeypatch, {"strata": "http://", "llama": LLAMA_URL})
    data = await _list_ids(
        monkeypatch,
        {MODEL: MODEL},
        {MODEL: {"engines": {"strata": {}, "llama": {}}}},
    )

    assert [entry["id"] for entry in data] == [MODEL, f"{MODEL}@llama"]


async def test_b_namespaced_address_carries_the_engine_suffix(monkeypatch):
    """The advertised namespaced id gets the suffix at its end."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL})
    address = f"{LOCAL_PROVIDER}/qwen/{MODEL}"
    data = await _list_ids(
        monkeypatch,
        {MODEL: MODEL},
        {MODEL: {"brand": "qwen", "engines": ["strata"]}},
        namespaced={MODEL: address},
    )

    assert [entry["id"] for entry in data] == [address, f"{address}@strata"]


async def test_listed_suffixed_id_also_resolves_metadata(monkeypatch):
    """``/v1/models/<id>`` accepts the id the list just advertised."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL})
    manager = _FakeDiscoveryManager(
        {MODEL: MODEL}, {MODEL: {"engines": {"strata": {}}}}
    )
    manager.resolve_model = lambda name: name
    monkeypatch.setattr(model_discovery, "_model_manager", manager)
    monkeypatch.setattr(model_discovery, "build_model_metadata_entry", _fake_entry)
    monkeypatch.setattr(
        model_discovery, "_get_request_auth_context", lambda request: {}
    )

    entry = await model_discovery.model_metadata(
        f"{MODEL}@strata", SimpleNamespace(), "engine-test"
    )

    assert entry["id"] == f"{MODEL}@strata"


async def test_suffixed_metadata_for_an_undeclared_engine_is_model_not_served(
    monkeypatch,
):
    """The metadata path keeps the same 404 shape as inference."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL})
    manager = _FakeDiscoveryManager({MODEL: MODEL}, {MODEL: {}})
    manager.resolve_model = lambda name: name
    monkeypatch.setattr(model_discovery, "_model_manager", manager)
    monkeypatch.setattr(
        model_discovery, "_get_request_auth_context", lambda request: {}
    )

    with pytest.raises(HTTPException) as excinfo:
        await model_discovery.model_metadata(
            f"{MODEL}@strata", SimpleNamespace(), "engine-test"
        )

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["error"] == "model_not_served"


# ── request routing: URL and body model ──────────────────────────────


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


def _engine_request_stack(monkeypatch, models, *, current=MODEL):
    """Wire the local path to in-memory fakes (no queue, no sockets, no capture)."""
    monkeypatch.setattr(server.model_manager, "models", models)
    monkeypatch.setattr(server.model_manager, "resolve_model", _resolver(models))
    monkeypatch.setattr(
        server.model_manager, "get_current_model", AsyncMock(return_value=current)
    )
    monkeypatch.setattr(server.model_manager, "is_unloaded", False)
    monkeypatch.setattr(
        server.model_manager, "current_runtime_uses_mmproj", lambda *a, **k: False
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


async def _post(monkeypatch, model_id: str, *, models=None, current=MODEL):
    models = models if models is not None else {MODEL: {}}
    _engine_request_stack(monkeypatch, models, current=current)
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


async def test_c_suffix_routes_to_the_engine_and_strips_the_suffix(monkeypatch):
    """(c) ``naam@strata`` → strata URL upstream, ``naam`` in the backend body."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    response = await _post(
        monkeypatch,
        f"{MODEL}@strata",
        models={MODEL: {"engines": {"strata": {}}}},
    )

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{STRATA_URL}/chat/completions"
    assert body["model"] == MODEL


async def test_c_namespaced_suffixed_id_routes_to_the_engine(monkeypatch):
    """The advertised namespaced form works with the suffix as well."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL})
    public_id = f"{LOCAL_PROVIDER}/qwen/{MODEL}"
    response = await _post(
        monkeypatch,
        f"{public_id}@strata",
        models={MODEL: {"brand": "qwen", "engines": {"strata": {}}}},
    )

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{STRATA_URL}/chat/completions"
    assert body["model"] == MODEL


async def test_d_unknown_engine_is_a_404_without_a_call(monkeypatch):
    """(d) ``naam@vllm`` is not a suffix: no silent fallback, no engine call."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})

    with pytest.raises(HTTPException) as excinfo:
        await _post(monkeypatch, f"{MODEL}@vllm")

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["error"] == "model_not_served"
    assert excinfo.value.detail["requested_model"] == f"{MODEL}@vllm"
    assert _RecordingTransport.calls == []


async def test_d_configured_engine_on_a_model_without_the_variant_is_a_404(monkeypatch):
    """A configured engine the model does not declare is still not served."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL})

    with pytest.raises(HTTPException) as excinfo:
        await _post(monkeypatch, f"{MODEL}@strata", models={MODEL: {}})

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["error"] == "model_not_served"
    assert _RecordingTransport.calls == []


async def test_e_last_separator_wins(monkeypatch):
    """(e) ``a@b@strata`` → model ``a@b`` on engine ``strata``."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL})
    response = await _post(
        monkeypatch,
        f"{NESTED}@strata",
        models={NESTED: {"engines": {"strata": {}}}},
        current=NESTED,
    )

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{STRATA_URL}/chat/completions"
    assert body["model"] == NESTED


async def test_e_a_real_at_sign_in_the_model_name_stays_a_model_name(monkeypatch):
    """Without a configured-engine tail, an ``@`` is part of the model id.

    The entry declares llama as its default engine so this pins the PARSER
    (the ``@`` is not a suffix), not the bare-name engine resolution: a
    single-variant strata entry is served by strata, which
    ``test_bare_name_follows_the_single_declared_variant`` covers.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    response = await _post(
        monkeypatch,
        NESTED,
        models={
            NESTED: {"engines": {"llama": {}, "strata": {}}, "default_engine": "llama"}
        },
        current=NESTED,
    )

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert body["model"] == NESTED


async def test_f_a_suffixless_id_routes_exactly_as_before(monkeypatch):
    """(f) A plain id whose default engine is llama keeps the default upstream.

    The entry declares llama explicitly: a model whose catalogue default is
    another engine follows that engine instead (see
    ``test_bare_name_follows_the_declared_default_engine``), which is the
    behaviour this task changed on purpose.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    response = await _post(
        monkeypatch,
        MODEL,
        models={
            MODEL: {"engines": {"llama": {}, "strata": {}}, "default_engine": "llama"}
        },
    )

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert body["model"] == MODEL


async def test_a_without_engine_urls_routing_is_unchanged(monkeypatch):
    """(a) No field → the plain id still uses the default base URL."""
    _without_engine_urls(monkeypatch)
    response = await _post(monkeypatch, MODEL, models={MODEL: {}})

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert body["model"] == MODEL


async def test_a_without_engine_urls_a_suffix_is_an_unserved_model(monkeypatch):
    """(a) No field → ``naam@strata`` is just an unknown model, as today."""
    _without_engine_urls(monkeypatch)
    with pytest.raises(HTTPException) as excinfo:
        await _post(monkeypatch, f"{MODEL}@strata", models={MODEL: {}})

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["error"] == "model_not_served"
    assert _RecordingTransport.calls == []


# ── status visibility ────────────────────────────────────────────────


async def test_status_reports_the_engine_routing_of_the_active_model(monkeypatch):
    """The engine (and its URL) is derivable from ``/api/status``."""
    from app.gateway import admin_api
    from app.gateway.backend_death import CaretakerObservation

    _install_engine_urls(monkeypatch, {"strata": STRATA_URL})
    manager = SimpleNamespace(
        models={MODEL: {"engines": {"strata": {"context": 262144}}}},
        get_current_model=AsyncMock(return_value=MODEL),
        is_unloaded=False,
        crash_history=[],
        last_crash=None,
        pinned_model=None,
        _switch_allowlist=None,
        _model_verified=True,
        _last_verification_at=None,
        _last_successful_verification_at=None,
        _last_verified_model=MODEL,
        _last_backend_model=MODEL,
        idle_unload_minutes=5,
        last_request_time=time.time(),
        get_preferred_tool_model=lambda model: model,
        get_preferred_reasoning_model=lambda model: model,
        _get_backend_model_path=lambda: None,
        _identify_model_by_path=lambda path: None,
    )
    monkeypatch.setattr(admin_api, "_model_manager", manager)
    monkeypatch.setattr(
        admin_api,
        "_get_startup_check_status",
        lambda: {"_state": "idle", "phase": "idle"},
    )
    monkeypatch.setattr(admin_api, "_startup_state_is_in_progress", lambda state: False)
    monkeypatch.setattr(
        admin_api, "_inference_queue", SimpleNamespace(get_status=lambda: {})
    )
    monkeypatch.setattr(admin_api, "_probe_backend_health", AsyncMock(return_value=True))
    monkeypatch.setattr(
        admin_api,
        "_observe_caretaker_death",
        AsyncMock(return_value=CaretakerObservation()),
    )
    monkeypatch.setattr(admin_api, "_caretaker_death_observer", None)
    monkeypatch.setattr(admin_api, "_get_gpu_metrics", lambda: {})
    monkeypatch.setattr(admin_api, "_get_model_size", lambda model: 0)
    monkeypatch.setattr(admin_api, "_get_proxy_listener_info", lambda: {})
    monkeypatch.setattr(admin_api, "_get_pid_file_status", lambda: {})
    monkeypatch.setattr(admin_api, "_proxy_port", 11434)
    monkeypatch.setattr(admin_api, "_llama_server_url", DEFAULT_URL)
    monkeypatch.setattr(
        admin_api, "_state", SimpleNamespace(scaler=SimpleNamespace(config={}))
    )
    monkeypatch.setattr(
        admin_api, "_model_switch_lock", SimpleNamespace(locked=lambda: False)
    )

    payload = await admin_api.get_server_status("engine-test")

    assert payload["engine_routing"] == {
        "configured": {"strata": STRATA_URL},
        "current_model_engines": ["strata"],
    }

# ── a third engine is not a special case ─────────────────────────────
#
# The routing layer knows engine *names*, never a fixed set, so adding an engine
# must stay a configuration act. Basalt is the second engine to use this surface
# after Strata, and it is pinned here so a future change that quietly special-cases
# llama/strata breaks a test instead of dropping an engine that production declares.


BASALT_URL = "http://127.0.0.1:11470/v1"


async def test_third_engine_is_advertised_and_routed_like_any_other(monkeypatch):
    """llama + strata + basalt declared: basalt gets its own id and its own hop."""
    _install_engine_urls(
        monkeypatch,
        {"llama": LLAMA_URL, "strata": STRATA_URL, "basalt": BASALT_URL},
    )
    variants = {MODEL: {"engines": {"strata": {}, "basalt": {}}}}

    data = await _list_ids(monkeypatch, {MODEL: MODEL}, variants)
    assert [entry["id"] for entry in data] == [
        MODEL,
        f"{MODEL}@strata",
        f"{MODEL}@basalt",
    ]

    response = await _post(monkeypatch, f"{MODEL}@basalt", models=variants)

    assert response.status_code == 200
    url, body = _single_call()
    assert url == f"{BASALT_URL}/chat/completions"
    assert body["model"] == MODEL  # the suffix never reaches the engine


async def test_basalt_declared_without_its_url_is_not_advertised(monkeypatch):
    """The variant and the URL must both exist: a half-configured engine is hidden.

    This is the exact production failure mode worth pinning — a caretaker entry
    that declares ``basalt`` while the provider document has no ``engine_urls``
    entry for it must not produce an address that 502s on first use.
    """
    _install_engine_urls(monkeypatch, {"llama": LLAMA_URL, "strata": STRATA_URL})
    data = await _list_ids(
        monkeypatch,
        {MODEL: MODEL},
        {MODEL: {"engines": {"strata": {}, "basalt": {}}}},
    )

    assert [entry["id"] for entry in data] == [MODEL, f"{MODEL}@strata"]


async def test_image_preflight_gets_the_basalt_engine_backend(monkeypatch):
    """A Basalt image request probes the engine that actually serves the model."""
    _install_engine_urls(monkeypatch, {"basalt": BASALT_URL})
    _engine_request_stack(
        monkeypatch,
        {MODEL: {"engines": {"basalt": {}}, "default_engine": "basalt"}},
    )
    captured = {}

    async def fake_preflight(
        model, request_id, queue_wait_ms, backend_url=None, engine=None
    ):
        captured["model"] = model
        captured["backend_url"] = backend_url
        captured["engine"] = engine
        return None

    monkeypatch.setattr(
        gw_routing, "_preflight_multimodal_request", fake_preflight
    )
    request = _FakeRequest(
        "chat/completions",
        {
            "model": MODEL,
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AA=="},
                        }
                    ],
                }
            ],
        },
    )
    _RecordingTransport.calls = []

    with patch.object(gw_routing.httpx, "AsyncClient", _RecordingTransport):
        response = await server.proxy_v1_post(
            "chat/completions", request, client_id="engine-test"
        )

    assert response.status_code == 200
    assert captured == {
        "model": MODEL,
        "backend_url": "http://127.0.0.1:11470",
        "engine": "basalt",
    }


async def test_image_preflight_explicit_suffix_uses_the_suffixed_engine(monkeypatch):
    """An image request to model@basalt probes the Basalt variant, not the default."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "basalt": BASALT_URL})
    _engine_request_stack(
        monkeypatch,
        {
            MODEL: {
                "engines": {"strata": {}, "basalt": {}},
                "default_engine": "strata",
            }
        },
    )
    captured = {}

    async def fake_preflight(
        model, request_id, queue_wait_ms, backend_url=None, engine=None
    ):
        captured["model"] = model
        captured["backend_url"] = backend_url
        captured["engine"] = engine
        return None

    monkeypatch.setattr(
        gw_routing, "_preflight_multimodal_request", fake_preflight
    )
    request = _FakeRequest(
        "chat/completions",
        {
            "model": f"{MODEL}@basalt",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AA=="},
                        }
                    ],
                }
            ],
        },
    )
    _RecordingTransport.calls = []

    with patch.object(gw_routing.httpx, "AsyncClient", _RecordingTransport):
        response = await server.proxy_v1_post(
            "chat/completions", request, client_id="engine-test"
        )

    assert response.status_code == 200
    assert captured == {
        "model": MODEL,
        "backend_url": "http://127.0.0.1:11470",
        "engine": "basalt",
    }
