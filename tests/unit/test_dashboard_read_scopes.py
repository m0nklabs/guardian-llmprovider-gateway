"""Least privilege for the dashboard's read-only surfaces (2026-12-09).

The dashboard needs four GET routes to render numbers: ``/api/stats``,
``/api/keys``, ``/api/cloud/catalog`` and ``/api/benchmark``. They required
``admin`` — the same scope that mints keys and reloads runtime configuration —
so the credential the dashboard stores could escalate. They now require
``operator`` (the next scope down); every mutating sibling stays ``admin``.

``GET /api/keys`` was checked before it was lowered: both surfaces return audit
metadata only (``key_fingerprint`` is ``sha256(token)[:12]``, plus name,
timestamps, declared/effective scopes). No raw token, no token prefix usable as
a credential, so a read key cannot authenticate with what it reads. The
privilege boundary is minting (``POST /api/keys``), which remains ``admin``.

This module pins the declaration (``app/proxy/scopes.py:ROUTE_SCOPES``) and
exercises it end to end through both FastAPI apps. Nothing leaves the process:
the key store is a temporary file, the GPU probe and the cloud catalog are
stubbed, and every call goes through Starlette's in-process ``TestClient``.
"""

from __future__ import annotations

import json

import pytest
import yaml
from fastapi.testclient import TestClient

from app import main as dashboard_module
from app.gateway import admin_api
from app.proxy import auth, scopes, server

# ── Key fixtures ───────────────────────────────────────────────────────

CLIENT_TOKEN = "client_0000000000000000000000000000d1"
OPERATOR_TOKEN = "operator_00000000000000000000000000d2"
ADMIN_TOKEN = "admin_00000000000000000000000000000d3"

KEYS: dict[str, dict] = {
    CLIENT_TOKEN: {
        "name": "read-only-client",
        "created_at": 1,
        "metadata": {"scopes": ["client"]},
    },
    OPERATOR_TOKEN: {
        "name": "monitoring",
        "created_at": 2,
        "metadata": {"scopes": ["operator"]},
    },
    ADMIN_TOKEN: {
        "name": "control",
        "created_at": 3,
        "metadata": {"scopes": ["admin"]},
    },
}

#: The four read-only routes the dashboard renders, on every surface that
#: registers them. ``/api/stats`` and ``/api/benchmark`` exist only on the
#: dashboard app; ``/api/keys`` and ``/api/cloud/catalog`` are declared once for
#: both surfaces because the requirement is a property of ``(method, path)``.
READ_ROUTES = [
    ("proxy", "GET", "/api/keys"),
    ("proxy", "GET", "/api/cloud/catalog"),
    ("dashboard", "GET", "/api/stats"),
    ("dashboard", "GET", "/api/benchmark"),
    ("dashboard", "GET", "/api/keys"),
    ("dashboard", "GET", "/api/cloud/catalog"),
]

#: Every mutating route in reach of the same dashboard credential. All of them
#: keep ``admin``: minting a key, refreshing a catalog, reloading runtime
#: configuration and the (disabled) benchmark controls are control-plane acts.
MUTATING_ROUTES = [
    ("proxy", "POST", "/api/keys"),
    ("proxy", "POST", "/api/cloud/catalog/refresh"),
    ("proxy", "POST", "/api/config/reload"),
    ("dashboard", "POST", "/api/keys"),
    ("dashboard", "POST", "/api/cloud/catalog/refresh"),
    ("dashboard", "POST", "/api/benchmark/start"),
    ("dashboard", "POST", "/api/benchmark/stop"),
]


# ── Fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def keys_file(tmp_path, monkeypatch):
    """Point the auth module at a temporary key store and clear its cache."""
    path = tmp_path / "guardian.keys.yaml"
    path.write_text(yaml.safe_dump(KEYS), encoding="utf-8")
    monkeypatch.setattr(auth, "API_KEYS_FILE", path)
    monkeypatch.setattr(auth, "LEGACY_APIKEYS_FILE", tmp_path / "no-legacy.json")
    auth._API_KEYS_CACHE.clear()
    yield path
    auth._API_KEYS_CACHE.clear()


@pytest.fixture
def clients(keys_file, monkeypatch):
    """Both in-process apps with the live parts of the read handlers stubbed."""

    async def fake_list_cloud_catalog(_client_id):
        return {"catalog": []}

    monkeypatch.setattr(
        dashboard_module,
        "get_gpu_metrics",
        lambda: {"used": 0, "free": 0, "total": 0},
    )
    monkeypatch.setattr(dashboard_module, "get_model_size", lambda _model: 0)
    # The same module object backs both surfaces' catalog routes.
    monkeypatch.setattr(admin_api, "list_cloud_catalog", fake_list_cloud_catalog)
    return {
        "proxy": TestClient(server.app),
        "dashboard": TestClient(dashboard_module.app),
    }


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _call(clients, surface: str, method: str, path: str, token: str | None = None):
    headers = _auth(token) if token else {}
    client = clients[surface]
    if method == "GET":
        return client.get(path, headers=headers)
    return client.post(path, headers=headers, json={})


def _assert_scope_denial(response, required: str) -> dict:
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["type"] == "insufficient_scope", detail
    assert detail["required_scope"] == required, detail
    assert detail["route"].endswith(response.request.url.path), detail
    return detail


# ── Declaration ────────────────────────────────────────────────────────


def test_read_only_routes_require_operator():
    """The declaration itself: four GETs at ``operator``, nothing else moved."""
    for _surface, method, path in READ_ROUTES:
        assert scopes.ROUTE_SCOPES[(method, path)] is scopes.Scope.OPERATOR, (
            f"{method} {path} must stay read-only ({scopes.Scope.OPERATOR.value})"
        )


def test_operator_is_the_only_read_tier_added():
    """No other route was quietly lowered to ``operator``.

    ``operator`` predates this change for the two lifecycle routes; the exact
    set pins the blast radius of the dashboard change to the four GETs.
    """
    operator_routes = {
        route
        for route, scope in scopes.ROUTE_SCOPES.items()
        if scope is scopes.Scope.OPERATOR
    }
    assert operator_routes == {
        ("POST", "/admin/load"),
        ("POST", "/admin/unload"),
        ("GET", "/api/stats"),
        ("GET", "/api/keys"),
        ("GET", "/api/cloud/catalog"),
        ("GET", "/api/benchmark"),
    }


def test_mutating_routes_stay_admin():
    for method, path in (
        ("POST", "/api/keys"),
        ("POST", "/api/cloud/catalog/refresh"),
        ("POST", "/api/config/reload"),
        ("POST", "/api/benchmark/start"),
        ("POST", "/api/benchmark/stop"),
    ):
        assert scopes.ROUTE_SCOPES[(method, path)] is scopes.Scope.ADMIN, (
            f"{method} {path} mutates and must stay {scopes.Scope.ADMIN.value}"
        )


# ── Enforcement matrix ─────────────────────────────────────────────────


@pytest.mark.parametrize("surface,method,path", READ_ROUTES)
def test_client_key_is_still_denied_on_read_routes(clients, surface, method, path):
    """Lowering ``admin`` to ``operator`` must not open the reads to ``client``."""
    detail = _assert_scope_denial(
        _call(clients, surface, method, path, CLIENT_TOKEN),
        "operator",
    )
    assert detail["granted_scopes"] == ["client"]


@pytest.mark.parametrize("surface,method,path", READ_ROUTES)
def test_operator_key_is_authorized_on_read_routes(clients, surface, method, path):
    """The dashboard's credential tier gets past authorization on every read."""
    response = _call(clients, surface, method, path, OPERATOR_TOKEN)
    assert response.status_code == 200, f"{surface} {method} {path}: {response.text}"


@pytest.mark.parametrize("surface,method,path", READ_ROUTES)
def test_admin_key_still_reaches_read_routes(clients, surface, method, path):
    """``admin`` implies ``operator``: no existing admin tooling breaks."""
    assert _call(clients, surface, method, path, ADMIN_TOKEN).status_code == 200


@pytest.mark.parametrize("surface,method,path", MUTATING_ROUTES)
def test_operator_key_is_still_refused_on_mutating_routes(clients, surface, method, path):
    """Read-only means read-only: every mutating sibling still demands ``admin``."""
    _assert_scope_denial(
        _call(clients, surface, method, path, OPERATOR_TOKEN),
        "admin",
    )


def test_no_key_is_still_401_on_a_read_route(clients):
    response = clients["proxy"].get("/api/keys")
    assert response.status_code == 401
    assert response.json() == {"detail": "API Key required"}


def test_get_keys_payload_carries_no_token(clients):
    """The shape that justified lowering ``GET /api/keys``.

    A read key must not be able to recover a credential from the listing: the
    response exposes a fingerprint (``sha256(token)[:12]``) and audit metadata,
    never the token itself.
    """
    response = _call(clients, "proxy", "GET", "/api/keys", OPERATOR_TOKEN)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["keys"], "the fixture store must be visible to the operator key"

    body = json.dumps(payload)
    for token in KEYS:
        assert token not in body, "the key listing must never echo a token"

    for entry in payload["keys"]:
        assert set(entry) >= {"key_fingerprint", "name", "created_at"}
        # A digest, not a credential prefix: nothing in the listing can be fed
        # back to the API as a Bearer token.
        assert len(entry["key_fingerprint"]) == 12
        assert all(not token.startswith(entry["key_fingerprint"]) for token in KEYS)
