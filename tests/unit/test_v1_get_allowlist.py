"""Per-key model allowlist on the model-less ``GET /v1/*`` passthrough (issue #159).

``GET /v1/{path:path}`` (``proxy_v1_get``) carries no model, so the model-scoped
``allowed_models`` predicate cannot match it against a public ID.  Before this
guard a key whose ``allowed_models`` excluded the local provider still caused
real local backend traffic through the passthrough:

    GET /v1/auth118-passthrough-probe -> 200, stub counter incremented

The decided rule: a key with a non-empty ``allowed_models`` restriction is
denied the model-less passthrough with the established ``403
{"error": "model_not_allowed"}``-style body, before any backend transport is
built.  A key with absent, ``null`` or empty ``allowed_models`` stays
unrestricted and keeps the passthrough behaviour unchanged.  Path validation
(``backend_v1_url``, issue #75) still runs first and unchanged.

Every dependency is an in-memory fake: the backend is a counted stub whose
factory records whether a transport was ever opened, and no network, key store,
configuration file, GPU or live service is touched.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException

from app.proxy import server

LOCAL = "synthetic-local-model"
CLOUD_ONLY = "openrouter/z-ai/glm-5.3-flash"
PROBE_PATH = "auth159-passthrough-probe"

#: Distinguishes "no ``allowed_models`` field on the key" from "empty list".
_ABSENT = object()


# ── fakes and sentinels ────────────────────────────────────────────────


class _StubUpstreamResponse:
    def __init__(self) -> None:
        self.content = b'{"stub": true}'
        self.status_code = 200
        self.headers = {"content-type": "application/json"}


class _CountingBackend:
    """Counted stub backend: records transport opens and every outbound GET."""

    def __init__(self) -> None:
        self.opened = 0
        self.calls: list[tuple[str, httpx.QueryParams | None]] = []

    def guarded_client(self, *args, **kwargs):
        self.opened += 1
        return self

    async def __aenter__(self) -> "_CountingBackend":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def get(self, url, params=None):
        self.calls.append((str(url), params))
        return _StubUpstreamResponse()


class _GetRequest:
    """The request parts ``proxy_v1_get`` touches."""

    def __init__(self, allowed=_ABSENT, *, query: str = "") -> None:
        ctx: dict = {"key_fingerprint": "test-key"}
        if allowed is not _ABSENT:
            ctx["allowed_models"] = allowed
        self.state = SimpleNamespace(auth_context=ctx)
        self.query_params = httpx.QueryParams(query)


def _expected_url(path: str) -> str:
    return f"{server.LLAMA_SERVER_URL.rstrip('/')}/v1/{path}"


def _assert_model_not_allowed(exc: HTTPException) -> None:
    """Pin the established allowlist-denial shape; this route has no model."""
    assert exc.status_code == 403
    assert exc.detail == {
        "error": "model_not_allowed",
        "model": None,
        "message": "this Guardian key is restricted to a fixed model list",
    }


async def _call_get(path: str, request: _GetRequest, backend: _CountingBackend):
    with patch.object(server, "guarded_async_client", backend.guarded_client):
        return await server.proxy_v1_get(path, request, client_id="test")


# ── restricted key: denied, no backend contact ─────────────────────────


class TestRestrictedKeyDenied:
    @pytest.mark.parametrize(
        "allowed",
        [[CLOUD_ONLY], [LOCAL], ["some-other-public-id"]],
        ids=["cloud-only", "local-only", "unrelated-id"],
    )
    async def test_restricted_key_is_denied_and_no_backend_transport_is_opened(
        self, allowed
    ):
        backend = _CountingBackend()
        request = _GetRequest(allowed)
        with pytest.raises(HTTPException) as excinfo:
            await _call_get(PROBE_PATH, request, backend)
        _assert_model_not_allowed(excinfo.value)
        assert backend.opened == 0
        assert backend.calls == []

    async def test_restricted_key_denied_with_query_string_and_no_contact(self):
        backend = _CountingBackend()
        request = _GetRequest([LOCAL], query="limit=5")
        with pytest.raises(HTTPException) as excinfo:
            await _call_get("models", request, backend)
        _assert_model_not_allowed(excinfo.value)
        assert backend.opened == 0
        assert backend.calls == []

    async def test_path_validation_still_runs_before_the_allowlist_decision(self):
        """Issue #75 is unchanged: an invalid path is refused before the guard."""
        backend = _CountingBackend()
        request = _GetRequest([CLOUD_ONLY])
        with pytest.raises(HTTPException) as excinfo:
            await _call_get("%2e%2e/props", request, backend)
        assert excinfo.value.status_code == 400
        assert excinfo.value.detail["path_reason"] == "dot_segment"
        assert excinfo.value.detail["error"] == "invalid_request"
        assert backend.opened == 0
        assert backend.calls == []


# ── unrestricted key: passthrough unchanged ────────────────────────────


class TestUnrestrictedKeyPassthrough:
    @pytest.mark.parametrize("allowed", [None, [], _ABSENT], ids=["null", "empty", "absent"])
    async def test_unrestricted_key_still_reaches_the_backend(self, allowed):
        backend = _CountingBackend()
        request = _GetRequest(allowed)
        response = await _call_get(PROBE_PATH, request, backend)
        assert response.status_code == 200
        assert response.body == b'{"stub": true}'
        assert backend.opened == 1
        assert backend.calls == [(_expected_url(PROBE_PATH), request.query_params)]

    async def test_unrestricted_key_forwards_the_query_string_unchanged(self):
        backend = _CountingBackend()
        request = _GetRequest(_ABSENT, query="limit=5")
        response = await _call_get("models", request, backend)
        assert response.status_code == 200
        assert backend.opened == 1
        assert backend.calls == [(_expected_url("models"), httpx.QueryParams("limit=5"))]
