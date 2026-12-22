"""Contract tests for issue #176 — exception text never reaches the client.

The sites named in the issue put ``str(exc)`` (or the upstream llama-server
response body) straight into an ``HTTPException`` detail, which an
authenticated admin/operator client reads.  Each fixed site now returns a
fixed, non-informative message plus a stable machine-readable code, and logs
the cause with the requesting key and the relevant path.

Every test injects a unique ``marker-...`` cause, asserts the marker is absent
from the client-facing response body, and asserts it is present in the server
log (``caplog``).  The endpoints are exercised through the real FastAPI app;
only authentication and the failing dependency are stubbed.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.gateway import admin_api, model_discovery, sessions
from app.gateway.caretaker_client import CaretakerError, CaretakerUnavailable
from app.proxy import server

CLIENT = "test-key"


@pytest.fixture
def client(monkeypatch):
    """The real app with authentication stubbed out (PR #174's fixture shape)."""
    async def _noop_auth():
        return CLIENT

    monkeypatch.setattr(
        server.app,
        "dependency_overrides",
        {server.verify_api_key: _noop_auth},
    )
    return TestClient(server.app)


# ── Sessions: POST /api/session/save, /api/session/load, GET /list ─────


class _ExplodingGuardedClient:
    """Stands in for ``guarded_async_client`` and raises on ``post``."""

    def __init__(self, marker: str):
        self._marker = marker

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, *args, **kwargs):
        raise OSError(self._marker)


class _UpstreamErrorGuardedClient:
    """Stands in for ``guarded_async_client``; llama-server rejects."""

    def __init__(self, marker: str, status_code: int):
        self._marker = marker
        self._status_code = status_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, *args, **kwargs):
        marker = self._marker
        return SimpleNamespace(
            status_code=self._status_code,
            text=f"llama-server internal body {marker}",
            json=lambda: {"error": marker},
        )


class _ExplodingSlotsPath:
    """A slots directory whose ``exists()`` raises; ``str()`` keeps the path."""

    def __init__(self, path: Path, marker: str):
        self._path = path
        self._marker = marker

    def exists(self):
        raise OSError(self._marker)

    def __str__(self) -> str:
        return str(self._path)


@pytest.fixture
def session_slots(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "_llama_server_url", "http://llama.test")
    monkeypatch.setattr(sessions, "_SESSION_SLOTS_DIR", tmp_path)
    return tmp_path


def test_session_save_exception_is_logged_not_returned(
    client, session_slots, monkeypatch, caplog
):
    marker = "marker-session-save-oserror"
    monkeypatch.setattr(
        sessions,
        "guarded_async_client",
        lambda **kwargs: _ExplodingGuardedClient(marker),
    )

    with caplog.at_level(logging.ERROR):
        response = client.post("/api/session/save", json={"filename": "slot.bin"})

    assert response.status_code == 500
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail["error"] == "session_save_failed"
    assert detail["reason"] == "internal_error"
    assert detail["message"] == "Session save failed; see the server log for the cause"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert "/api/session/save" in caplog.text


def test_session_load_exception_is_logged_not_returned(
    client, session_slots, monkeypatch, caplog
):
    marker = "marker-session-load-oserror"
    monkeypatch.setattr(
        sessions,
        "guarded_async_client",
        lambda **kwargs: _ExplodingGuardedClient(marker),
    )

    with caplog.at_level(logging.ERROR):
        response = client.post("/api/session/load", json={"filename": "slot.bin"})

    assert response.status_code == 500
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail["error"] == "session_load_failed"
    assert detail["reason"] == "internal_error"
    assert detail["message"] == "Session load failed; see the server log for the cause"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert "/api/session/load" in caplog.text


def test_session_list_exception_is_logged_not_returned(
    client, tmp_path, monkeypatch, caplog
):
    marker = "marker-session-list-oserror"
    slots_dir = tmp_path / "slots"
    monkeypatch.setattr(
        sessions,
        "_SESSION_SLOTS_DIR",
        _ExplodingSlotsPath(slots_dir, marker),
    )

    with caplog.at_level(logging.ERROR):
        response = client.get("/api/session/list")

    assert response.status_code == 500
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail["error"] == "session_list_failed"
    assert detail["reason"] == "internal_error"
    assert detail["message"] == "Session list failed; see the server log for the cause"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert str(slots_dir) in caplog.text


@pytest.mark.parametrize(
    ("route", "error_code", "message"),
    [
        (
            "/api/session/save",
            "session_save_failed",
            "Session save failed; see the server log for the cause",
        ),
        (
            "/api/session/load",
            "session_load_failed",
            "Session load failed; see the server log for the cause",
        ),
    ],
)
def test_session_upstream_body_is_logged_not_relayed(
    client, session_slots, monkeypatch, caplog, route, error_code, message
):
    """The llama-server response text stays in the log (issue #176, adjacent)."""
    marker = f"marker-session-backend-{error_code}"
    monkeypatch.setattr(
        sessions,
        "guarded_async_client",
        lambda **kwargs: _UpstreamErrorGuardedClient(marker, 503),
    )

    with caplog.at_level(logging.ERROR):
        response = client.post(route, json={"filename": "slot.bin"})

    assert response.status_code == 503, "the upstream status is preserved"
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail["error"] == error_code
    assert detail["reason"] == "backend_error"
    assert detail["message"] == message
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert route in caplog.text


# ── POST /admin/load (operator) ────────────────────────────────────────


def test_admin_load_exception_is_logged_not_returned(
    client, monkeypatch, caplog
):
    marker = "marker-admin-load-oserror"

    async def _exploding_operation(**kwargs):
        raise OSError(marker)

    monkeypatch.setattr(admin_api, "_run_guardian_operation", _exploding_operation)

    with caplog.at_level(logging.ERROR):
        response = client.post("/admin/load", json={"model": "minimal"})

    assert response.status_code == 503
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail["error"] == "model_load_failed"
    assert detail["reason"] == "load_error"
    assert detail["message"] == "Model load failed; see the server log for the cause"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert "/admin/load" in caplog.text


# ── POST /admin/unload (operator): all four 503 paths ──────────────────


class _FakeManager:
    """The unload-bookkeeping surface ``/admin/unload`` touches."""

    def __init__(
        self,
        *,
        is_unloaded: bool,
        rollback_ok: bool = True,
        unload_error: Exception | None = None,
    ):
        self.is_unloaded = is_unloaded
        self.rollback_ok = rollback_ok
        self.unload_error = unload_error
        self.current_model = "minimal"
        self.active_requests = 0
        self.last_request_time = 0.0
        self.local_unload_calls = 0
        self.mark_unloaded_calls = 0
        self._model_verified = True
        self._last_verification_at = "2026-08-29T00:00:00Z"
        self._last_backend_model = "glm-4.7"

    def mark_unloaded_by_caretaker(self) -> None:
        self.is_unloaded = True
        self._model_verified = False
        self._last_verification_at = None
        self._last_backend_model = None
        self.mark_unloaded_calls += 1

    def snapshot_unload_state(self) -> dict:
        return {
            "is_unloaded": self.is_unloaded,
            "model_verified": self._model_verified,
            "last_verification_at": self._last_verification_at,
            "last_backend_model": self._last_backend_model,
        }

    def rollback_unload_if_unchanged(self, prev_state: dict) -> bool:
        if not self.rollback_ok:
            return False
        self.is_unloaded = prev_state["is_unloaded"]
        self._model_verified = prev_state["model_verified"]
        self._last_verification_at = prev_state["last_verification_at"]
        self._last_backend_model = prev_state["last_backend_model"]
        return True

    async def unload(self) -> None:
        self.local_unload_calls += 1
        if self.unload_error is not None:
            raise self.unload_error
        self.is_unloaded = True


class _UnavailableCaretaker:
    def __init__(self, *, status_unloaded: bool, marker: str = "caretaker-down"):
        self._status_unloaded = status_unloaded
        self._marker = marker

    async def status(self) -> dict:
        return {"is_unloaded": self._status_unloaded, "loaded_model": "minimal"}

    async def unload(self) -> dict:
        raise CaretakerUnavailable(self._marker)


class _FailingCaretaker:
    def __init__(self, marker: str):
        self._marker = marker

    async def unload(self) -> dict:
        raise CaretakerError(self._marker)


def test_admin_unload_stale_local_state_unavailable_is_logged_not_returned(
    client, monkeypatch, caplog
):
    marker = "marker-unload-stale-unavailable"
    manager = _FakeManager(is_unloaded=True)
    monkeypatch.setattr(server, "model_manager", manager)
    monkeypatch.setattr(
        server,
        "caretaker_client",
        _UnavailableCaretaker(status_unloaded=False, marker=marker),
    )

    with caplog.at_level(logging.ERROR):
        response = client.post("/admin/unload")

    assert response.status_code == 503
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail == "unload_failed: caretaker unreachable and local state says unloaded"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert "/admin/unload" in caplog.text


def test_admin_unload_local_fallback_failure_is_logged_not_returned(
    client, monkeypatch, caplog
):
    marker = "marker-unload-fallback-oserror"
    manager = _FakeManager(
        is_unloaded=False,
        unload_error=OSError(marker),
    )
    monkeypatch.setattr(server, "model_manager", manager)
    monkeypatch.setattr(
        server,
        "caretaker_client",
        _UnavailableCaretaker(status_unloaded=False),
    )

    with caplog.at_level(logging.ERROR):
        response = client.post("/admin/unload")

    assert response.status_code == 503
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail == "unload_failed: local fallback unload failed"
    assert manager.local_unload_calls == 1
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert "/admin/unload" in caplog.text


def test_admin_unload_rollback_refused_is_logged_not_returned(
    client, monkeypatch, caplog
):
    marker = "marker-unload-rollback-refused"
    manager = _FakeManager(is_unloaded=False, rollback_ok=False)
    monkeypatch.setattr(server, "model_manager", manager)
    monkeypatch.setattr(
        server,
        "caretaker_client",
        _UnavailableCaretaker(status_unloaded=False, marker=marker),
    )

    with caplog.at_level(logging.ERROR):
        response = client.post("/admin/unload")

    assert response.status_code == 503
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail == "unload_failed: caretaker unreachable and backend state changed"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert "/admin/unload" in caplog.text


def test_admin_unload_caretaker_refusal_is_logged_not_returned(
    client, monkeypatch, caplog
):
    marker = "marker-unload-caretaker-error"
    manager = _FakeManager(is_unloaded=False)
    monkeypatch.setattr(server, "model_manager", manager)
    monkeypatch.setattr(server, "caretaker_client", _FailingCaretaker(marker))

    with caplog.at_level(logging.ERROR):
        response = client.post("/admin/unload")

    assert response.status_code == 503
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail == "unload_failed: caretaker refused the unload"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert "/admin/unload" in caplog.text
    assert manager.local_unload_calls == 0


@pytest.mark.parametrize(
    "scenario",
    ["stale_true", "fallback_failure", "rollback_refused", "caretaker_refusal"],
)
def test_admin_unload_newline_exception_does_not_forge_log_lines(
    client, monkeypatch, caplog, scenario
):
    """Review 5012543615: every /admin/unload log call sanitises the cause.

    A caretaker body (HTML/pretty JSON) can contain newlines. Interpolating the
    raw exception into a log record would split the entry and let a crafted
    message forge extra log lines, so all five calls wrap ``str(exc)`` with
    ``clean_log_value``. Each branch is exercised with a newline-containing
    cause and every emitted Guardian record must stay on one line.
    """
    marker = f"marker-unload-newline-{scenario}"
    forged = f"FORGED-LOG-LINE-{scenario}"
    message = f"{marker}\n{forged}\r\nsecond"

    if scenario == "stale_true":
        manager = _FakeManager(is_unloaded=True)
        caretaker = _UnavailableCaretaker(status_unloaded=False, marker=message)
    elif scenario == "fallback_failure":
        manager = _FakeManager(is_unloaded=False, unload_error=OSError(message))
        caretaker = _UnavailableCaretaker(status_unloaded=False, marker=message)
    elif scenario == "rollback_refused":
        manager = _FakeManager(is_unloaded=False, rollback_ok=False)
        caretaker = _UnavailableCaretaker(status_unloaded=False, marker=message)
    else:
        manager = _FakeManager(is_unloaded=False)
        caretaker = _FailingCaretaker(message)

    monkeypatch.setattr(server, "model_manager", manager)
    monkeypatch.setattr(server, "caretaker_client", caretaker)

    with caplog.at_level(logging.WARNING, logger="Guardian"):
        response = client.post("/admin/unload")

    assert response.status_code == 503
    assert marker not in response.text
    records = [record for record in caplog.records if record.name.startswith("Guardian")]
    assert records, "the failure must be logged"
    for record in records:
        rendered = record.getMessage()
        assert "\n" not in rendered
        assert "\r" not in rendered
    assert any(marker in record.getMessage() for record in records)
    assert any(forged in record.getMessage() for record in records)


# ── Model discovery 404 paths: GET /v1/models/{id}, POST /api/show ─────


class _RaisingDiscoveryManager:
    """Fake model manager whose local resolution fails with a marker."""

    def __init__(self, exc: Exception):
        self.models: dict = {}
        self._exc = exc

    def get_public_model_map(self) -> dict:
        return {}

    def resolve_model(self, name: str) -> str:
        raise self._exc


class _NoCloudProviders:
    def is_cloud_model(self, name: str) -> bool:
        return False

    def _provider_from_address(self, name: str):
        return None


def _install_discovery_failure(monkeypatch, exc: Exception) -> None:
    monkeypatch.setattr(model_discovery, "_model_manager", _RaisingDiscoveryManager(exc))
    monkeypatch.setattr(model_discovery, "_provider_registry", _NoCloudProviders())
    monkeypatch.setattr(
        model_discovery,
        "_failover_registry",
        SimpleNamespace(get_group=lambda name: None),
    )
    monkeypatch.setattr(model_discovery, "_get_request_auth_context", lambda request: {})
    monkeypatch.setattr(
        model_discovery.engine_routing, "configured_engine_urls", lambda: {}
    )


@pytest.mark.parametrize(
    ("method", "path", "payload", "log_path"),
    [
        ("get", "/v1/models/ghost-model", None, "/v1/models/ghost-model"),
        ("post", "/api/show", {"model": "ghost-model"}, "/api/show"),
    ],
)
def test_discovery_unknown_model_does_not_relay_resolver_text(
    client, monkeypatch, caplog, method, path, payload, log_path
):
    marker = f"marker-discovery-unknown-{log_path}"
    _install_discovery_failure(monkeypatch, ValueError(f"secret-path {marker}"))

    with caplog.at_level(logging.WARNING):
        request = getattr(client, method)
        response = request(path) if payload is None else request(path, json=payload)

    assert response.status_code == 404
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail["error"] == "model_not_served"
    assert detail["reason"] == "requested_model_not_served"
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert log_path in caplog.text


@pytest.mark.parametrize(
    ("method", "path", "payload", "log_path"),
    [
        ("get", "/v1/models/ghost-model", None, "/v1/models/ghost-model"),
        ("post", "/api/show", {"model": "ghost-model"}, "/api/show"),
    ],
)
def test_discovery_internal_lookup_error_does_not_reach_the_client(
    client, monkeypatch, caplog, method, path, payload, log_path
):
    marker = f"marker-discovery-oserror-{log_path}"
    _install_discovery_failure(monkeypatch, OSError(marker))

    with caplog.at_level(logging.ERROR):
        request = getattr(client, method)
        response = request(path) if payload is None else request(path, json=payload)

    assert response.status_code == 500
    assert marker not in response.text
    detail = response.json()["detail"]
    assert detail["error"] == "model_lookup_failed"
    assert detail["message"] == (
        "Model metadata lookup failed; see the server log for the cause"
    )
    assert marker in caplog.text
    assert CLIENT in caplog.text
    assert log_path in caplog.text
