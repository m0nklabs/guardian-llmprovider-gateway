"""G5 realtime WebSocket passthrough: auth, bounds, relay and failure paths.

The app is exercised end-to-end through ``TestClient``. Upstream and the
destination policy are replaced at the module seams; two regression tests make
real loopback WebSocket dials to pin the installed ``websockets`` client's
address override and its oversize-frame close. No test reads the real key store
or spends provider credits.
"""

from __future__ import annotations

import asyncio
import json
import queue
import time
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.frames import Close

from app import config_loader
from app.destination_policy import (
    Destination,
    DestinationDenied,
    DestinationPolicy,
    provider_destination_errors,
)
from app.proxy import admission, auth, realtime, scopes, server
from app.proxy.providers import CloudProvider

CLIENT_TOKEN = "rtclient_00000000000000000000000001"
NOTICES_TOKEN = "rtnotices_0000000000000000000000001"
RESTRICTED_TOKEN = "rtlimited_0000000000000000000000001"
MODEL = "openrouter/google/gemini-4-live"
UPSTREAM_URL = "https://openrouter.ai/api/alpha/realtime"
AUTH = {"Authorization": f"Bearer {CLIENT_TOKEN}"}

KEYS = {
    CLIENT_TOKEN: {
        "name": "realtime-client",
        "created_at": 1,
        "metadata": {"scopes": ["client"]},
    },
    NOTICES_TOKEN: {
        "name": "realtime-monitor",
        "created_at": 2,
        "metadata": {"scopes": ["notices-read"]},
    },
    RESTRICTED_TOKEN: {
        "name": "realtime-restricted",
        "created_at": 3,
        "metadata": {"scopes": ["client"]},
        "allowed_models": [MODEL],
    },
}


@pytest.fixture
def key_store(tmp_path, monkeypatch):
    """Temporary key store with the scope grace window in the past."""
    path = tmp_path / "guardian.keys.yaml"
    path.write_text(yaml.safe_dump(KEYS), encoding="utf-8")
    monkeypatch.setattr(auth, "API_KEYS_FILE", path)
    monkeypatch.setattr(auth, "LEGACY_APIKEYS_FILE", tmp_path / "no-legacy.json")
    auth._API_KEYS_CACHE.clear()
    previous_auth = config_loader.CONFIG.get("auth")
    config_loader.CONFIG["auth"] = {"scopes_enforced_after": "2020-01-01T00:00:00Z"}
    scopes._TIMESTAMP_CACHE.clear()
    yield path
    auth._API_KEYS_CACHE.clear()
    if previous_auth is None:
        config_loader.CONFIG.pop("auth", None)
    else:
        config_loader.CONFIG["auth"] = previous_auth
    scopes._TIMESTAMP_CACHE.clear()


class StubRegistry:
    """Minimal provider registry for the route's resolution calls."""

    def __init__(self, provider: CloudProvider | None):
        self.provider = provider

    def get_provider_for_model(self, model_name: str) -> CloudProvider | None:
        if self.provider is not None and model_name.startswith("openrouter/"):
            return self.provider
        return None

    @staticmethod
    def canonical_model_id(model_name: str) -> str:
        return model_name.removeprefix("openrouter/")


def make_provider(**overrides) -> CloudProvider:
    values = {
        "name": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key": "test-upstream-key",
        "realtime_url": UPSTREAM_URL,
        "enabled": True,
        "extra_headers": {"X-Provider-Test": "yes"},
    }
    values.update(overrides)
    return CloudProvider(**values)


class FakeUpstream:
    """Thread-safe stand-in for a websockets ClientConnection."""

    def __init__(self) -> None:
        self.incoming: queue.Queue[tuple[str, object]] = queue.Queue()
        self.sent: list[str | bytes] = []
        self.closed = False
        self.close_reason = None

    def push_text(self, text: str) -> None:
        self.incoming.put(("text", text))

    def push_bytes(self, data: bytes) -> None:
        self.incoming.put(("bytes", data))

    def push_close(self, code: int = 1000, reason: str = "done") -> None:
        self.incoming.put(("close", (code, reason)))

    async def send(self, payload: str | bytes) -> None:
        if self.closed:
            raise RuntimeError("upstream closed")
        self.sent.append(payload)

    async def recv(self):
        while True:
            try:
                kind, payload = self.incoming.get_nowait()
            except queue.Empty:
                if self.closed:
                    raise ConnectionClosed(Close(1000, "closed by proxy"), None)
                await asyncio.sleep(0.005)
                continue
            if kind == "close":
                code, reason = payload  # type: ignore[misc]
                raise ConnectionClosed(Close(code, reason), None)
            return payload

    async def close(self) -> None:
        self.closed = True
        self.close_reason = "proxy closed"


@pytest.fixture
def realtime_env(monkeypatch, key_store):
    """Wire a stub registry, an allowed destination and a fake upstream."""
    provider = make_provider()
    registry = StubRegistry(provider)
    monkeypatch.setattr(server, "provider_registry", registry)
    calls: list[dict] = []
    upstream = FakeUpstream()

    async def connect(url, headers, *, max_size, open_timeout, destination):
        calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "max_size": max_size,
                "open_timeout": open_timeout,
                "destination": destination,
            }
        )
        return upstream

    async def allowed(provider_arg, url):
        return Destination(
            url=UPSTREAM_URL, scheme="https", host="openrouter.ai", port=443
        )

    monkeypatch.setattr(realtime, "connect_upstream", connect)
    monkeypatch.setattr(realtime, "ensure_upstream_allowed", allowed)
    return SimpleNamespace(
        provider=provider,
        registry=registry,
        upstream=upstream,
        calls=calls,
        client=TestClient(server.app),
    )


def wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


def expect_error_and_close(ws, *, code: str, close_code: int):
    event = ws.receive_json()
    assert event["type"] == "error"
    assert event["error"]["code"] == code
    with pytest.raises(WebSocketDisconnect) as excinfo:
        ws.receive_json()
    assert excinfo.value.code == close_code
    return event


@pytest.fixture
def realtime_admission(monkeypatch):
    """Set the shared ``admission`` section for one handshake test."""

    def _apply(section: dict) -> None:
        monkeypatch.setitem(config_loader.CONFIG, "admission", section)
        admission.reset_cache()
        admission.RATE_LIMITER.reset()

    admission.reset_cache()
    admission.RATE_LIMITER.reset()
    yield _apply
    admission.reset_cache()
    admission.RATE_LIMITER.reset()


def test_build_upstream_url_converts_scheme_and_pins_model():
    assert realtime.build_upstream_url(UPSTREAM_URL, "google/gemini-4-live") == (
        "wss://openrouter.ai/api/alpha/realtime?model=google/gemini-4-live"
    )
    assert realtime.build_upstream_url("http://127.0.0.1:9000/rt", "brand/model") == (
        "ws://127.0.0.1:9000/rt?model=brand/model"
    )
    replaced = realtime.build_upstream_url(
        "https://example.test/rt?foo=1&model=old&x=a/b", "new/model"
    )
    assert replaced == "wss://example.test/rt?foo=1&x=a/b&model=new/model"
    assert "model=old" not in replaced


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://example.test/rt",
        "wss://example.test/rt",
        "https://user:secret@example.test/rt",
        "https://example.test/rt#fragment",
        "https:///rt",
    ],
)
def test_build_upstream_url_rejects_invalid_configuration(url):
    with pytest.raises(ValueError):
        realtime.build_upstream_url(url, "brand/model")


def test_build_upstream_url_rejects_empty_model():
    with pytest.raises(ValueError):
        realtime.build_upstream_url(UPSTREAM_URL, "  ")


def test_load_realtime_config_defaults():
    assert config_loader.load_realtime_config({}) == {
        "idle_timeout_seconds": 300.0,
        "max_message_bytes": 4_000_000,
        "connect_timeout_seconds": 10.0,
    }


def test_load_realtime_config_clamps_and_falls_back():
    clamped = config_loader.load_realtime_config(
        {
            "realtime": {
                "idle_timeout_seconds": 0,
                "max_message_bytes": 10**12,
                "connect_timeout_seconds": 999,
            }
        }
    )
    assert clamped == {
        "idle_timeout_seconds": 1.0,
        "max_message_bytes": 20_000_000,
        "connect_timeout_seconds": 60.0,
    }
    invalid = config_loader.load_realtime_config(
        {
            "realtime": {
                "idle_timeout_seconds": "soon",
                "max_message_bytes": None,
                "connect_timeout_seconds": float("nan"),
            }
        }
    )
    assert invalid == {
        "idle_timeout_seconds": 300.0,
        "max_message_bytes": 4_000_000,
        "connect_timeout_seconds": 10.0,
    }


def test_realtime_url_is_validated_as_a_provider_destination():
    policy = DestinationPolicy.from_config({})
    assert provider_destination_errors("openrouter", {"realtime_url": UPSTREAM_URL}, policy) == []
    errors = provider_destination_errors(
        "rogue", {"realtime_url": "https://not-approved.example/rt"}, policy
    )
    assert [field for field, _ in errors] == ["realtime_url"]


def test_ensure_upstream_allowed_uses_dns_aware_policy_with_credential(monkeypatch):
    calls = []
    destination = Destination(
        url=UPSTREAM_URL, scheme="https", host="openrouter.ai", port=443
    )

    class FakePolicy:
        async def check(self, url, *, purpose="", owner=None, has_credential=False):
            calls.append((url, purpose, owner, has_credential))
            return destination

    monkeypatch.setattr(realtime, "current_policy", lambda: FakePolicy())
    provider = make_provider()
    resolved = asyncio.run(realtime.ensure_upstream_allowed(provider, UPSTREAM_URL))
    assert calls == [
        (UPSTREAM_URL, "provider:openrouter:realtime_url", "openrouter", True)
    ]
    assert resolved is destination


def test_connect_upstream_pins_validated_addresses_with_fallback(monkeypatch):
    seen: list[dict] = []

    async def fake_ws_connect(url, **kwargs):
        seen.append({"url": url, **kwargs})
        if len(seen) == 1:
            raise OSError("first address refused")
        return "connection"

    monkeypatch.setattr(realtime, "ws_connect", fake_ws_connect)
    destination = Destination(
        url=UPSTREAM_URL,
        scheme="https",
        host="openrouter.ai",
        port=443,
        addresses=("203.0.113.10", "203.0.113.11"),
    )
    result = asyncio.run(
        realtime.connect_upstream(
            "wss://openrouter.ai/api/alpha/realtime?model=google/gemini-4-live",
            {"Authorization": "Bearer test"},
            max_size=4_000_000,
            open_timeout=10.0,
            destination=destination,
        )
    )
    assert result == "connection"
    assert [call["host"] for call in seen] == ["203.0.113.10", "203.0.113.11"]
    assert all(call["proxy"] is None for call in seen)
    assert all(call["max_size"] == 4_000_000 for call in seen)
    assert all(call["open_timeout"] == 10.0 for call in seen)
    assert all(call["additional_headers"] == {"Authorization": "Bearer test"} for call in seen)
    assert all("server_hostname" not in call for call in seen)


def test_connect_upstream_without_resolved_addresses_keeps_uri_host(monkeypatch):
    seen: list[dict] = []

    async def fake_ws_connect(url, **kwargs):
        seen.append({"url": url, **kwargs})
        return "connection"

    monkeypatch.setattr(realtime, "ws_connect", fake_ws_connect)
    destination = Destination(
        url=UPSTREAM_URL, scheme="https", host="openrouter.ai", port=443
    )
    result = asyncio.run(
        realtime.connect_upstream(
            "wss://openrouter.ai/api/alpha/realtime?model=google/gemini-4-live",
            {},
            max_size=1000,
            open_timeout=5.0,
            destination=destination,
        )
    )
    assert result == "connection"
    assert len(seen) == 1
    assert "host" not in seen[0]
    assert seen[0]["proxy"] is None


def test_connect_upstream_fails_after_all_validated_addresses(monkeypatch):
    attempts = []

    async def fake_ws_connect(url, **kwargs):
        attempts.append(kwargs.get("host"))
        raise OSError(f"refused {kwargs.get('host')}")

    monkeypatch.setattr(realtime, "ws_connect", fake_ws_connect)
    destination = Destination(
        url=UPSTREAM_URL,
        scheme="https",
        host="openrouter.ai",
        port=443,
        addresses=("203.0.113.10", "203.0.113.11"),
    )
    with pytest.raises(OSError, match="refused 203.0.113.11"):
        asyncio.run(
            realtime.connect_upstream(
                "wss://openrouter.ai/api/alpha/realtime?model=google/gemini-4-live",
                {},
                max_size=1000,
                open_timeout=5.0,
                destination=destination,
            )
        )
    assert attempts == ["203.0.113.10", "203.0.113.11"]


def test_connect_upstream_real_dial_uses_the_validated_address():
    """The pinned websockets client accepts ``host`` and keeps the URI authority."""
    from websockets.asyncio.server import serve as ws_serve

    async def scenario():
        seen = {}

        async def handler(upstream_ws):
            seen["host"] = upstream_ws.request.headers.get("Host")
            seen["path"] = upstream_ws.request.path
            seen["provider_header"] = upstream_ws.request.headers.get("X-Provider-Test")
            await upstream_ws.send("ready")
            await upstream_ws.wait_closed()

        async with ws_serve(handler, "127.0.0.1", 0) as ws_server:
            port = ws_server.sockets[0].getsockname()[1]
            url = f"ws://realtime.test:{port}/v1/realtime?model=google%2Fgemini-4-live"
            destination = Destination(
                url=url,
                scheme="ws",
                host="realtime.test",
                port=port,
                addresses=("127.0.0.1",),
            )
            upstream = await realtime.connect_upstream(
                url,
                {"X-Provider-Test": "yes"},
                max_size=1024,
                open_timeout=5.0,
                destination=destination,
            )
            try:
                assert await asyncio.wait_for(upstream.recv(), timeout=5.0) == "ready"
            finally:
                await upstream.close()

        return seen, port

    seen, port = asyncio.run(asyncio.wait_for(scenario(), timeout=10.0))
    assert seen == {
        "host": f"realtime.test:{port}",
        "path": "/v1/realtime?model=google%2Fgemini-4-live",
        "provider_header": "yes",
    }


def test_websockets_oversize_upstream_frame_closes_with_1009():
    """A real upstream frame over max_size raises a 1009 close."""
    from websockets.asyncio.server import serve as ws_serve

    async def scenario():
        async def handler(upstream_ws):
            await upstream_ws.send("x" * 100)
            await upstream_ws.wait_closed()

        async with ws_serve(handler, "127.0.0.1", 0, max_size=None) as ws_server:
            port = ws_server.sockets[0].getsockname()[1]
            url = f"ws://realtime.test:{port}/v1/realtime"
            destination = Destination(
                url=url,
                scheme="ws",
                host="realtime.test",
                port=port,
                addresses=("127.0.0.1",),
            )
            upstream = await realtime.connect_upstream(
                url,
                {},
                max_size=32,
                open_timeout=5.0,
                destination=destination,
            )
            try:
                with pytest.raises(ConnectionClosed) as excinfo:
                    await asyncio.wait_for(upstream.recv(), timeout=5.0)
            finally:
                await upstream.close()

        frame = excinfo.value.rcvd or excinfo.value.sent
        return frame.code if frame is not None else None

    assert asyncio.run(asyncio.wait_for(scenario(), timeout=10.0)) == 1009


@pytest.mark.parametrize(
    "headers,expected_status",
    [
        ({}, 401),
        ({"Authorization": "Bearer definitely-not-a-key"}, 401),
        ({"Authorization": f"Bearer {NOTICES_TOKEN}"}, 403),
        ({"X-API-Key": "definitely-not-a-key"}, 401),
    ],
)
def test_handshake_is_refused_before_accept(realtime_env, headers, expected_status):
    with pytest.raises(WebSocketDenialResponse) as excinfo:
        with realtime_env.client.websocket_connect(
            f"/v1/realtime?model={MODEL}", headers=headers
        ) as ws:
            ws.receive_json()
    assert excinfo.value.status_code == expected_status
    assert "detail" in excinfo.value.json()
    assert realtime_env.calls == []


def test_handshake_rate_limited_before_accept(realtime_env, realtime_admission):
    realtime_admission({"rate_limit": {"requests_per_minute": 6, "burst": 1}})
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        assert wait_for(lambda: len(realtime_env.calls) == 1)
        realtime_env.upstream.push_close(1000, "done")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()

    with pytest.raises(WebSocketDenialResponse) as excinfo:
        with realtime_env.client.websocket_connect(
            f"/v1/realtime?model={MODEL}", headers=AUTH
        ) as ws:
            ws.receive_json()
    assert excinfo.value.status_code == 429
    assert excinfo.value.headers.get("retry-after") is not None
    detail = excinfo.value.json()["detail"]
    assert detail["error"] == "rate_limited"
    assert detail["limit"] == admission.LIMIT_RATE
    assert len(realtime_env.calls) == 1


def test_handshake_admission_misconfigured_before_accept(realtime_env, realtime_admission):
    realtime_admission({"rate_limit": {"requests_per_minute": "fast", "burst": 300}})
    with pytest.raises(WebSocketDenialResponse) as excinfo:
        with realtime_env.client.websocket_connect(
            f"/v1/realtime?model={MODEL}", headers=AUTH
        ) as ws:
            ws.receive_json()
    assert excinfo.value.status_code == 503
    detail = excinfo.value.json()["detail"]
    assert detail["error"] == "admission_misconfigured"
    assert detail["limit"] == admission.LIMIT_RATE
    assert "not a positive integer" in detail["reason"]
    assert realtime_env.calls == []


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?model=",
        "?model=a&model=b",
        f"?model={MODEL}&extra=1",
        f"?model={MODEL}&model=other",
    ],
)
def test_model_query_is_required_and_bounded(realtime_env, query):
    with realtime_env.client.websocket_connect(
        f"/v1/realtime{query}", headers=AUTH
    ) as ws:
        expect_error_and_close(ws, code="invalid_request", close_code=1008)
    assert realtime_env.calls == []


def test_x_api_key_header_authenticates_handshake(realtime_env):
    with realtime_env.client.websocket_connect(
        "/v1/realtime?model=",
        headers={"X-API-Key": CLIENT_TOKEN},
    ) as ws:
        # Auth passed and the handler ran: the only refusal is the empty model.
        expect_error_and_close(ws, code="invalid_request", close_code=1008)
    assert realtime_env.calls == []


def test_restricted_key_cannot_start_unlisted_model(realtime_env):
    with realtime_env.client.websocket_connect(
        "/v1/realtime?model=openrouter/google/gemini-live-1",
        headers={"Authorization": f"Bearer {RESTRICTED_TOKEN}"},
    ) as ws:
        expect_error_and_close(ws, code="model_not_allowed", close_code=1008)
    assert realtime_env.calls == []


def test_restricted_key_reaches_upstream_for_listed_public_id(realtime_env):
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}",
        headers={"Authorization": f"Bearer {RESTRICTED_TOKEN}"},
    ) as ws:
        assert wait_for(lambda: len(realtime_env.calls) == 1)
        realtime_env.upstream.push_close(1000, "done")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert wait_for(lambda: realtime_env.upstream.closed)
    assert realtime_env.calls[0]["url"].endswith("model=google/gemini-4-live")


def test_provider_without_realtime_url_is_refused(realtime_env, monkeypatch):
    monkeypatch.setattr(
        server, "provider_registry", StubRegistry(make_provider(realtime_url=None))
    )
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        expect_error_and_close(ws, code="realtime_not_supported", close_code=1008)
    assert realtime_env.calls == []


def test_unconfigured_provider_is_refused(realtime_env, monkeypatch):
    monkeypatch.setattr(
        server, "provider_registry", StubRegistry(make_provider(api_key=""))
    )
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        expect_error_and_close(ws, code="provider_not_configured", close_code=1011)
    assert realtime_env.calls == []


def test_unknown_model_is_refused(realtime_env, monkeypatch):
    monkeypatch.setattr(server, "provider_registry", StubRegistry(None))
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        event = expect_error_and_close(ws, code="model_not_found", close_code=1008)
        assert event["error"]["retryable"] is False
    assert realtime_env.calls == []


def test_invalid_provider_realtime_url_is_refused(realtime_env, monkeypatch):
    monkeypatch.setattr(
        server,
        "provider_registry",
        StubRegistry(make_provider(realtime_url="ftp://example.test/rt")),
    )
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        event = expect_error_and_close(
            ws, code="provider_configuration_error", close_code=1011
        )
        assert event["error"]["retryable"] is False
    assert realtime_env.calls == []


def test_destination_policy_denial_is_refused(realtime_env, monkeypatch):
    async def denied(provider, url):
        raise DestinationDenied(reason="host_not_allowed", destination="openrouter.ai")

    monkeypatch.setattr(realtime, "ensure_upstream_allowed", denied)
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        event = expect_error_and_close(
            ws, code="destination_not_allowed", close_code=1008
        )
        assert "host_not_allowed" in event["error"]["message"]
    assert realtime_env.calls == []


def test_destination_policy_failure_is_refused(realtime_env, monkeypatch):
    async def broken(provider, url):
        raise RuntimeError("policy exploded")

    monkeypatch.setattr(realtime, "ensure_upstream_allowed", broken)
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        event = expect_error_and_close(
            ws, code="destination_policy_unavailable", close_code=1011
        )
        assert event["error"]["retryable"] is False
    assert realtime_env.calls == []


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(403, False), (429, True), (503, True)],
)
def test_upstream_handshake_rejection_is_reported(
    realtime_env, monkeypatch, status, retryable
):
    async def rejected(url, headers, *, max_size, open_timeout, destination):
        raise InvalidStatus(
            SimpleNamespace(
                status_code=status,
                body=b"Realtime sessions are not moderated, moderation required (key test-upstream-key)",
            )
        )

    monkeypatch.setattr(realtime, "connect_upstream", rejected)
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        event = expect_error_and_close(
            ws, code="upstream_rejected", close_code=1011
        )
    error = event["error"]
    assert error["status"] == status
    assert error["retryable"] is retryable
    assert f"HTTP {status}" in error["message"]
    assert "moderation required" in error["message"]
    assert "test-upstream-key" not in json.dumps(event)


def test_relay_task_failure_is_reported_as_relay_failed(realtime_env, monkeypatch):
    async def broken(websocket, upstream, *, max_message_bytes, activity):
        raise RuntimeError("relay exploded")

    monkeypatch.setattr(realtime, "_client_to_upstream", broken)
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        event = expect_error_and_close(ws, code="relay_failed", close_code=1011)
        assert event["error"]["retryable"] is False
    assert wait_for(lambda: realtime_env.upstream.closed)


def test_upstream_unavailable_is_retryable(realtime_env, monkeypatch):
    async def unavailable(url, headers, *, max_size, open_timeout, destination):
        raise OSError("dial failed")

    monkeypatch.setattr(realtime, "connect_upstream", unavailable)
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        event = expect_error_and_close(
            ws, code="upstream_unavailable", close_code=1011
        )
    assert event["error"]["retryable"] is True
    assert "dial failed" not in event["error"]["message"]


def test_handshake_relays_text_binary_and_upstream_close(realtime_env):
    upstream = realtime_env.upstream
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        assert wait_for(lambda: len(realtime_env.calls) == 1)
        call = realtime_env.calls[0]
        assert call["url"] == (
            "wss://openrouter.ai/api/alpha/realtime?model=google/gemini-4-live"
        )
        assert call["headers"] == {
            "X-Provider-Test": "yes",
            "Authorization": "Bearer test-upstream-key",
        }
        assert call["max_size"] == 4_000_000
        assert call["open_timeout"] == 10.0

        ws.send_text("client-text")
        assert wait_for(lambda: len(upstream.sent) == 1)
        ws.send_bytes(b"client-bytes")
        assert wait_for(lambda: len(upstream.sent) == 2)
        assert upstream.sent == ["client-text", b"client-bytes"]

        upstream.push_text(json.dumps({"type": "session.created"}))
        assert ws.receive_json() == {"type": "session.created"}
        upstream.push_bytes(b"upstream-bytes")
        assert ws.receive_bytes() == b"upstream-bytes"

        upstream.push_close(1000, "session done")
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_json()
        assert excinfo.value.code == 1000
    assert wait_for(lambda: upstream.closed)


def test_client_oversize_frame_closes_1009_without_forwarding(realtime_env, monkeypatch):
    monkeypatch.setattr(
        realtime,
        "load_limits",
        lambda: realtime.RealtimeLimits(
            idle_timeout_seconds=30.0,
            max_message_bytes=32,
            connect_timeout_seconds=5.0,
        ),
    )
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        ws.send_text("x" * 33)
        expect_error_and_close(ws, code="message_too_large", close_code=1009)
    assert realtime_env.upstream.sent == []


def test_upstream_1009_close_sends_message_too_large_before_forwarding(realtime_env):
    upstream = realtime_env.upstream
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        assert wait_for(lambda: len(realtime_env.calls) == 1)
        upstream.push_close(1009, "frame too long")
        expect_error_and_close(ws, code="message_too_large", close_code=1009)
    assert wait_for(lambda: upstream.closed)


def test_client_send_after_upstream_close_keeps_the_upstream_outcome():
    class OneFrameWebSocket:
        async def receive(self):
            return {"type": "websocket.receive", "text": "hello"}

    class ClosingUpstream:
        async def send(self, payload):
            raise ConnectionClosed(Close(1000, "session limit"), None)

    outcome = asyncio.run(
        realtime._client_to_upstream(
            OneFrameWebSocket(),
            ClosingUpstream(),
            max_message_bytes=1024,
            activity=[time.monotonic()],
        )
    )
    assert outcome == ("upstream_closed", 1000, "session limit")


def test_relay_cancellation_cancels_every_relay_task(monkeypatch):
    created: list[asyncio.Task] = []
    real_create = asyncio.create_task

    def capture(coro, *args, **kwargs):
        task = real_create(coro, *args, **kwargs)
        created.append(task)
        return task

    monkeypatch.setattr(realtime.asyncio, "create_task", capture)

    class IdleWebSocket:
        async def receive(self):
            await asyncio.Event().wait()

    class IdleUpstream:
        async def recv(self):
            await asyncio.Event().wait()

        async def send(self, payload):
            pass

    async def scenario():
        relay = real_create(
            realtime._relay(
                IdleWebSocket(),
                IdleUpstream(),
                limits=realtime.RealtimeLimits(
                    idle_timeout_seconds=1800.0,
                    max_message_bytes=1024,
                    connect_timeout_seconds=5.0,
                ),
            )
        )
        await asyncio.sleep(0.05)
        relay.cancel()
        with pytest.raises(asyncio.CancelledError):
            await relay
        return created

    tasks = asyncio.run(scenario())
    assert len(tasks) == 3
    assert all(task.done() for task in tasks)
    assert all(task.cancelled() for task in tasks)


def test_real_provider_registry_resolves_the_realtime_model():
    from app.proxy.providers import ProviderRegistry

    registry = ProviderRegistry()
    provider = registry.get_provider_for_model(MODEL)
    assert provider is not None
    assert provider.name == "openrouter"
    assert provider.realtime_url == UPSTREAM_URL
    assert registry.canonical_model_id(MODEL) == "google/gemini-4-live"
    other = "openrouter/openai/gpt-realtime-2.1"
    other_provider = registry.get_provider_for_model(other)
    assert other_provider is not None
    assert other_provider.name == "openrouter"
    assert registry.canonical_model_id(other) == "openai/gpt-realtime-2.1"


def test_idle_session_closes_with_normal_closure(realtime_env, monkeypatch):
    monkeypatch.setattr(
        realtime,
        "load_limits",
        lambda: realtime.RealtimeLimits(
            idle_timeout_seconds=0.3,
            max_message_bytes=4_000_000,
            connect_timeout_seconds=5.0,
        ),
    )
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_text()
        assert excinfo.value.code == 1000
    assert wait_for(lambda: realtime_env.upstream.closed)


def test_upstream_close_with_unforwardable_code_maps_to_1011(realtime_env):
    upstream = realtime_env.upstream
    with realtime_env.client.websocket_connect(
        f"/v1/realtime?model={MODEL}", headers=AUTH
    ) as ws:
        assert wait_for(lambda: len(realtime_env.calls) == 1)
        upstream.push_close(1005, "no status")
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_json()
        assert excinfo.value.code == 1011
    assert wait_for(lambda: upstream.closed)
