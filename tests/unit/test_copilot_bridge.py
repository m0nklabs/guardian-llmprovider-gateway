"""Dynamic catalog discovery, protocol selection and boundary tests."""
import json
from unittest.mock import AsyncMock

import time

import httpx
import pytest
from pydantic import BaseModel

from app.copilot_bridge import Catalog, Settings, create_app, normalize_model

SETTINGS = Settings("http://copilot.test/v1", "upstream-secret", "client-secret", refresh_seconds=0.01)


def entry(name="new-opus", vendor="Anthropic", endpoints=None, **extra):
    return {"id": name, "vendor": vendor, "supported_endpoints": endpoints or ["/chat/completions"],
            "model_picker_enabled": True, "capabilities": {"type": "chat", "limits": {
                "max_context_window_tokens": 200000, "max_output_tokens": 32000},
                "supports": {"vision": True, "tool_calls": True}}, **extra}


class Reply(BaseModel):
    model: str = "upstream-model"
    choices: list = []


@pytest.mark.parametrize("vendor,brand", [("Anthropic", "anthropic"), ("OpenAI", "openai"),
    ("Azure OpenAI", "openai"), ("Google", "google"), ("xAI", "x-ai"),
    ("Moonshot AI", "moonshotai"), ("Future Maker", "future-maker")])
def test_brands_come_from_vendor_not_provider(vendor, brand):
    assert normalize_model(entry(vendor=vendor))["id"] == f"{brand}/new-opus"


def test_metadata_and_policy():
    model = normalize_model(entry())
    assert model["context_length"] == 200000
    assert model["architecture"]["input_modalities"] == ["text", "image"]
    assert normalize_model(entry(policy={"state": "disabled"})) is None
    assert normalize_model(entry(model_picker_enabled=False)) is None
    assert normalize_model(entry(endpoints=["ws:/responses"])) is None
    assert normalize_model(entry(vendor="")) is None


@pytest.mark.asyncio
async def test_refresh_adds_and_removes_models_and_preserves_on_failure():
    state = {"data": [entry()]}
    async def handle(request):
        assert request.headers["authorization"] == "Bearer upstream-secret"
        return httpx.Response(200, json=state)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        catalog = Catalog(SETTINGS, client)
        await catalog.refresh()
        assert set(catalog.models) == {"anthropic/new-opus"}
        state["data"] = [entry("brand-new-model", "Future Maker", ["/responses"])]
        await catalog.refresh()
        assert set(catalog.models) == {"future-maker/brand-new-model"}
        state["data"] = None
        await catalog.refresh()
        assert set(catalog.models) == {"future-maker/brand-new-model"}
        assert catalog.last_error == "ValueError"
        state["data"] = [entry(policy={"state": "disabled"})]
        await catalog.refresh()
        assert catalog.models == {}  # Explicitly disabled entries retire immediately.


@pytest.mark.asyncio
async def test_periodic_refresh_without_client_requests():
    import asyncio
    calls = 0
    async def handle(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"data": [entry(str(calls))]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        app = create_app(SETTINGS, client, AsyncMock(), AsyncMock())
        async with app.router.lifespan_context(app):
            for _ in range(30):
                if calls > 1:
                    break
                await asyncio.sleep(0.01)
            assert calls > 1
            assert f"anthropic/{calls}" in app.state.catalog.models


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoints,prefix", [(["/responses"], "openai/responses/"),
    (["/chat/completions"], "openai/"), (["/v1/messages"], "anthropic/")])
async def test_protocol_dispatch_and_untrusted_payload_cannot_override_transport(endpoints, prefix):
    async with httpx.AsyncClient() as upstream:
        completion = AsyncMock(return_value=Reply())
        app = create_app(SETTINGS, upstream, completion, AsyncMock())
        model = normalize_model(entry(endpoints=endpoints))
        app.state.catalog.models = {model["id"]: model}
        app.state.catalog.last_success = time.time()
        app.state.catalog._last_success_monotonic = time.monotonic()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            payload = {"model": model["id"], "messages": [{"role": "user", "content": "Hi"}],
                       "api_base": "http://attacker", "api_key": "bad", "custom_llm_provider": "evil"}
            assert (await client.post("/v1/chat/completions", json=payload)).status_code == 401
            r = await client.post("/v1/chat/completions", json=payload,
                                  headers={"Authorization": "Bearer client-secret"})
            assert r.status_code == 200
            kwargs = completion.call_args.kwargs
            assert kwargs["model"] == prefix + "new-opus"
            assert kwargs["api_key"] == SETTINGS.upstream_key
            assert "attacker" not in kwargs["api_base"]
            assert "custom_llm_provider" not in kwargs
            payload["model"] = "anthropic/nonexistent"
            assert (await client.post("/v1/chat/completions", json=payload,
                    headers={"Authorization": "Bearer client-secret"})).status_code == 404


@pytest.mark.asyncio
async def test_stream_tool_calls_and_close():
    class Stream:
        closed = False
        def __aiter__(self):
            return self.generate()
        async def generate(self):
            yield Reply(choices=[{"delta": {"tool_calls": [{"id": "call_1", "function": {"name": "test"}}]}}])
        async def aclose(self):
            self.closed = True
    stream = Stream()
    async with httpx.AsyncClient() as upstream:
        app = create_app(SETTINGS, upstream, AsyncMock(return_value=stream), AsyncMock())
        model = normalize_model(entry())
        app.state.catalog.models = {model["id"]: model}
        app.state.catalog.last_success = time.time()
        app.state.catalog._last_success_monotonic = time.monotonic()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json={"model": model["id"], "stream": True,
                    "messages": [{"role": "user", "content": "Hi"}]}, headers={"Authorization": "Bearer client-secret"})
            assert '"tool_calls"' in r.text
            assert r.text.endswith("data: [DONE]\n\n")
            assert stream.closed


def test_settings_validate_nondefault_and_invalid(tmp_path, monkeypatch):
    monkeypatch.setenv("UP", "up-secret")
    monkeypatch.setenv("DOWN", "down-secret")
    p = tmp_path / "bridge.yaml"
    p.write_text("upstream_url: http://localhost:9999/v1\nupstream_key_env: UP\nclient_key_env: DOWN\nrefresh_seconds: 17\n")
    assert Settings.load(p).refresh_seconds == 17
    p.write_text(p.read_text() + "timeout_seconds: -1\n")
    with pytest.raises(ValueError):
        Settings.load(p)


# ---------------------------------------------------------------------------
# A rejected parameter must be diagnosable on every carrier, while genuinely
# unavailable models keep their existing error shape.
# ---------------------------------------------------------------------------

TEMPERATURE_MESSAGE = (
    "litellm.UnsupportedParamsError: gpt-6.1-sol doesn't support temperature=0 while "
    "reasoning is active. Only temperature=1 is supported unless reasoning.effort resolves "
    "to 'none'. To drop unsupported params set `litellm.drop_params = True`"
)


class UnsupportedParamsError(Exception):
    """Stand-in for litellm.exceptions.UnsupportedParamsError."""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def mounted_app(completion, endpoints=None, **entry_kwargs):
    upstream = httpx.AsyncClient()
    app = create_app(SETTINGS, upstream, completion, AsyncMock())
    model = normalize_model(entry(endpoints=endpoints, **entry_kwargs))
    app.state.catalog.models = {model["id"]: model}
    app.state.catalog.last_success = time.time()
    app.state.catalog._last_success_monotonic = time.monotonic()
    return app, upstream


def chat_body(**extra):
    return {"model": "anthropic/new-opus", "messages": [{"role": "user", "content": "Hi"}], **extra}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_responses_route_asks_litellm_to_drop_unsupported_sampling_params(stream):
    class Stream:
        def __aiter__(self):
            return self.generate()
        async def generate(self):
            yield Reply(choices=[])
        async def aclose(self):
            pass
    completion = AsyncMock(return_value=Stream() if stream else Reply())
    app, upstream = mounted_app(completion, endpoints=["/responses"], name="gpt-6.1-sol", vendor="OpenAI")
    try:
        model = app.state.catalog.models["openai/gpt-6.1-sol"]
        assert model["protocol"] == "responses"
        body = {"model": model["id"], "messages": [{"role": "user", "content": "hi"}], "temperature": 0}
        if stream:
            body["stream"] = True
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json=body,
                                  headers={"Authorization": "Bearer client-secret"})
        assert r.status_code == 200
        assert r.text.endswith("data: [DONE]\n\n") if stream else r.json() == {"model": "upstream-model", "choices": []}
    finally:
        await upstream.aclose()
    kwargs = completion.call_args.kwargs
    assert kwargs["drop_params"] is True
    # The bridge hands the client value to LiteLLM; LiteLLM drops it if rejected.
    assert kwargs["temperature"] == 0
    assert kwargs["model"] == "openai/responses/gpt-6.1-sol"


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoints,vendor,prefix", [
    (["/chat/completions"], "OpenAI", "openai/"),
    (["/v1/messages"], "Anthropic", "anthropic/"),
])
async def test_non_responses_routes_do_not_request_drop_params(endpoints, vendor, prefix):
    completion = AsyncMock(return_value=Reply())
    app, upstream = mounted_app(completion, endpoints=endpoints, name="gpt-6.1-sol", vendor=vendor)
    try:
        model = next(iter(app.state.catalog.models.values()))
        assert model["protocol"] != "responses"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json=chat_body(model=model["id"], temperature=0),
                                  headers={"Authorization": "Bearer client-secret"})
        assert r.status_code == 200
    finally:
        await upstream.aclose()
    kwargs = completion.call_args.kwargs
    assert "drop_params" not in kwargs
    assert kwargs["temperature"] == 0
    assert kwargs["model"] == prefix + "gpt-6.1-sol"


@pytest.mark.asyncio
async def test_parameter_rejection_names_parameter_and_supported_value():
    completion = AsyncMock(side_effect=UnsupportedParamsError(TEMPERATURE_MESSAGE))
    app, upstream = mounted_app(completion)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json=chat_body(temperature=0),
                                  headers={"Authorization": "Bearer client-secret"})
    finally:
        await upstream.aclose()
    assert r.status_code == 400
    error = r.json()["error"]
    assert error["code"] == "unsupported_parameter"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "temperature"
    assert "temperature=1" in error["message"]
    assert "litellm" not in str(r.text)
    # The client's value reaches the SDK unchanged; nothing is rewritten or dropped.
    assert completion.call_args.kwargs["temperature"] == 0


@pytest.mark.asyncio
async def test_parameter_rejection_is_named_when_streaming_was_requested():
    completion = AsyncMock(side_effect=UnsupportedParamsError(TEMPERATURE_MESSAGE))
    app, upstream = mounted_app(completion)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json=chat_body(temperature=0, stream=True),
                                  headers={"Authorization": "Bearer client-secret"})
    finally:
        await upstream.aclose()
    # The rejection happens before any SSE byte exists; same typed body.
    assert r.status_code == 400
    assert r.json()["error"]["param"] == "temperature"


@pytest.mark.asyncio
async def test_parameter_rejection_is_named_in_a_stream_error_frame():
    class RejectingStream:
        def __aiter__(self):
            return self
        async def __anext__(self):
            raise UnsupportedParamsError(TEMPERATURE_MESSAGE)
        async def aclose(self):
            pass

    app, upstream = mounted_app(AsyncMock(return_value=RejectingStream()))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json=chat_body(temperature=0, stream=True),
                                  headers={"Authorization": "Bearer client-secret"})
    finally:
        await upstream.aclose()
    assert r.status_code == 200
    frames = [line for line in r.text.splitlines() if line.startswith("data: ")]
    errors = [json.loads(line[6:])["error"] for line in frames if '"error"' in line]
    assert errors and errors[0]["code"] == "unsupported_parameter"
    assert errors[0]["param"] == "temperature"
    assert "temperature=1" in errors[0]["message"]


@pytest.mark.asyncio
async def test_unavailable_model_and_upstream_errors_keep_their_shape():
    app, upstream = mounted_app(AsyncMock())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            headers = {"Authorization": "Bearer client-secret"}
            unknown = await client.post("/v1/chat/completions",
                                        json=chat_body(model="anthropic/nonexistent"), headers=headers)
            assert unknown.status_code == 404
            assert unknown.json() == {"detail": "model_not_served"}

    finally:
        await upstream.aclose()

    class UpstreamNotFound(Exception):
        status_code = 404

    app, upstream = mounted_app(AsyncMock(side_effect=UpstreamNotFound("no such model")))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json=chat_body(),
                                  headers={"Authorization": "Bearer client-secret"})
    finally:
        await upstream.aclose()
    assert r.status_code == 404
    assert r.json()["error"] == {"message": "Copilot upstream rejected the request.",
                                 "type": "invalid_request_error", "param": None,
                                 "code": "upstream_request_rejected"}


@pytest.mark.asyncio
async def test_a_normal_request_is_untouched():
    completion = AsyncMock(return_value=Reply())
    app, upstream = mounted_app(completion)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            r = await client.post("/v1/chat/completions", json=chat_body(temperature=1),
                                  headers={"Authorization": "Bearer client-secret"})
    finally:
        await upstream.aclose()
    assert r.status_code == 200
    assert r.json() == {"model": "upstream-model", "choices": []}
    kwargs = completion.call_args.kwargs
    assert kwargs["temperature"] == 1
    assert kwargs["model"] == "openai/new-opus"
    assert kwargs["max_retries"] == 0 and kwargs["num_retries"] == 0


@pytest.mark.asyncio
async def test_allowlisted_field_is_named_and_client_keys_are_bounded():
    app, upstream = mounted_app(AsyncMock(return_value=Reply()))
    long_key = "x" * 200
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bridge") as client:
            headers = {"Authorization": "Bearer client-secret"}
            top_k = await client.post("/v1/chat/completions", json=chat_body(top_k=5), headers=headers)
            assert top_k.status_code == 400
            assert top_k.json()["error"]["code"] == "unsupported_parameter"
            assert top_k.json()["error"]["param"] == "top_k"
            assert "top_k" in top_k.json()["error"]["message"]

            odd = await client.post("/v1/chat/completions", json=chat_body(**{long_key: 1}), headers=headers)
            assert odd.status_code == 400
            assert odd.json()["error"]["param"] is None
            assert long_key not in odd.json()["error"]["message"]
    finally:
        await upstream.aclose()
