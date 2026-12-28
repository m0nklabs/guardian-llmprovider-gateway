"""Tests for the gateway's caretaker control-API client (F5 wiring, tranche 1).

Covers the CaretakerClient HTTP contract against the caretaker daemon
(``m0nklabs/caretaker-llamacpp``):
- ensure 200 / 404 / 503(crash) / 503(vram) / 422 + transport failure
- unload 200 (incl. idempotent second call) / 500
- status 200 / non-200
- no Authorization header when api_key is None
- the factory resolves management_url + CARETAKER_KEY correctly
"""

from __future__ import annotations

from collections.abc import Callable

import json
import logging

import httpx
import pytest

from app.gateway.caretaker_client import (
    CaretakerClient,
    CaretakerEngineStartConflict,
    CaretakerInvalidRequest,
    CaretakerModelLoadFailed,
    CaretakerModelNotFound,
    CaretakerReleaseFailed,
    CaretakerStartTimedOut,
    CaretakerUnavailable,
    CaretakerUnloadFailed,
    CaretakerVramExceeded,
    build_caretaker_client,
)


def _make_client(handler: Callable[[httpx.Request], httpx.Response], **kwargs) -> CaretakerClient:
    transport = httpx.MockTransport(handler)
    return CaretakerClient(
        management_url="http://caretaker.test:11441",
        api_key="secret",
        _transport=transport,
        **kwargs,
    )


def _ok(body: dict) -> httpx.Response:
    return httpx.Response(200, json=body)


def _err(status: int, error: str, message: str = "", crash_details=None) -> httpx.Response:
    payload: dict = {"error": error, "message": message}
    if crash_details is not None:
        payload["crash_details"] = crash_details
    return httpx.Response(status, json=payload)


async def test_ensure_success() -> None:
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["headers"] = req.headers
        captured["body"] = req.content
        return _ok({"ok": True, "loaded_model": "minimal", "needs_reload": False})

    client = _make_client(handler)
    result = await client.ensure("minimal", enable_vision=False, context_hint=4096)
    assert result["loaded_model"] == "minimal"
    assert captured["url"].endswith("/ensure")
    assert captured["headers"]["authorization"] == "Bearer secret"
    import json

    assert json.loads(captured["body"]) == {
        "model": "minimal",
        "enable_vision": False,
        "context_hint": 4096,
    }


async def test_ensure_fresh_load_capability_revalidates_every_response() -> None:
    """supports_fresh_load is re-validated on EVERY successful /ensure — the
    daemon may be rolled back/downgraded later, and a stale True would keep
    switches on the remote path while restore stays dormant (silent
    session-context loss).  Absence of the field disables the capability
    again."""
    responses = [
        _ok({"ok": True, "loaded_model": "minimal"}),  # no field yet
        _ok({"ok": True, "loaded_model": "minimal", "fresh_load": False}),
        _ok({"ok": True, "loaded_model": "minimal", "fresh_load": True}),
        _ok({"ok": True, "loaded_model": "minimal"}),  # downgraded again
    ]
    client = _make_client(lambda req: responses.pop(0))

    await client.ensure("minimal")
    assert client.supports_fresh_load is False

    await client.ensure("minimal")
    assert client.supports_fresh_load is True  # field present (even False)

    await client.ensure("minimal")
    assert client.supports_fresh_load is True

    await client.ensure("minimal")
    assert client.supports_fresh_load is False  # field gone -> capability off


async def test_ensure_model_not_found() -> None:
    client = _make_client(lambda req: _err(404, "model_not_found", "unknown"))
    with pytest.raises(CaretakerModelNotFound):
        await client.ensure("unknown")


async def test_ensure_load_failed_with_crash() -> None:
    client = _make_client(
        lambda req: _err(
            503,
            "model_load_failed",
            "failed to load",
            crash_details={"error_message": "boom"},
        )
    )
    with pytest.raises(CaretakerModelLoadFailed) as excinfo:
        await client.ensure("broken")
    assert excinfo.value.crash_details == {"error_message": "boom"}


@pytest.mark.parametrize(
    "code,message",
    [
        ("strata_wake_timeout", "strata did not become ready within 120s"),
        ("model_wake_timeout", "llama did not become ready within 120s"),
    ],
)
async def test_ensure_wake_timeout_is_a_typed_start_timeout(
    code: str, message: str
) -> None:
    """Caretaker's own wake budget expiry is a START TIMEOUT, not a failed load.

    Both flat codes — the Strata surface's ``strata_wake_timeout`` and the llama
    readiness timeout ``model_wake_timeout`` — carry the new type so the runtime
    can retry once and the client never reads "failed to load model" for a start
    that merely stopped waiting (guardian#226).
    """
    client = _make_client(lambda req: _err(503, code, message))

    with pytest.raises(CaretakerStartTimedOut) as excinfo:
        await client.ensure("qwen4-35b-a3b", engine="strata")

    error = excinfo.value
    assert error.model == "qwen4-35b-a3b"
    assert error.code == code
    assert error.detail == message
    assert "start timed out" in str(error)
    assert code in str(error)
    assert message in str(error)
    assert "failed to load model" not in str(error)
    assert not isinstance(error, CaretakerModelLoadFailed)


async def test_ensure_model_load_failed_stays_a_load_failure() -> None:
    """A real load failure keeps its type: the wake-timeout branch must not
    swallow ``model_load_failed``."""
    client = _make_client(
        lambda req: _err(503, "model_load_failed", "llama-server exited")
    )

    with pytest.raises(CaretakerModelLoadFailed) as excinfo:
        await client.ensure("llama-3.2-3b")

    assert not isinstance(excinfo.value, CaretakerStartTimedOut)
    assert "failed to load model" in str(excinfo.value)


async def test_ensure_wake_timeout_detail_is_bounded_to_300_chars() -> None:
    """The daemon message carried in the typed timeout is capped at 300 chars."""
    client = _make_client(lambda req: _err(503, "strata_wake_timeout", "x" * 500))

    with pytest.raises(CaretakerStartTimedOut) as excinfo:
        await client.ensure("qwen4-35b-a3b", engine="strata")

    assert len(excinfo.value.detail) == 300


async def test_ensure_vram_exceeded() -> None:
    client = _make_client(lambda req: _err(503, "vram_limit_exceeded", "too big"))
    with pytest.raises(CaretakerVramExceeded):
        await client.ensure("big")


async def test_ensure_invalid_request() -> None:
    client = _make_client(lambda req: _err(422, "invalid_request"))
    with pytest.raises(CaretakerInvalidRequest):
        await client.ensure("bad")


async def test_ensure_transport_error_unavailable() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("conn refused")

    client = _make_client(handler)
    with pytest.raises(CaretakerUnavailable):
        await client.ensure("minimal")


async def test_ensure_transport_error_logs_warning_not_error(caplog) -> None:
    """Cosmetic-but-pinned (2026-09-02): the /ensure transport error includes the
    per-request client timeout, which fires routinely while the caretaker is in
    a ~30s reload cycle — the gateway recovers via the adopt-poll, so this is
    expected self-healing behavior and must log at WARNING, not ERROR."""

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("conn refused")

    client = _make_client(handler)
    with caplog.at_level("WARNING", logger="Guardian"):
        with pytest.raises(CaretakerUnavailable):
            await client.ensure("minimal")

    warnings = [r for r in caplog.records if "transport error" in r.getMessage()]
    assert warnings, "the transport error must still be logged"
    assert all(r.levelno == logging.WARNING for r in warnings)


async def test_ensure_unexpected_status_unavailable() -> None:
    client = _make_client(lambda req: httpx.Response(418, json={}))
    with pytest.raises(CaretakerUnavailable):
        await client.ensure("minimal")


async def test_unload_non_json_200_is_unavailable() -> None:
    """Review fix 1: a 200 whose body is NOT a JSON dict (empty body or an
    HTML error page from an intermediary) must raise CaretakerUnavailable —
    never a raw ValueError leaking as HTTP 500."""
    import httpx

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>502 Bad Gateway</html>")

    client = _make_client(handler)
    with pytest.raises(CaretakerUnavailable):
        await client.unload()


async def test_status_empty_body_200_is_unavailable() -> None:
    """Review fix 1: same defensive parsing on GET /status."""
    import httpx

    client = _make_client(lambda req: httpx.Response(200, content=b""))
    with pytest.raises(CaretakerUnavailable):
        await client.status()


async def test_unload_success_and_idempotent() -> None:
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return _ok({"ok": True, "is_unloaded": True})

    client = _make_client(handler)
    r1 = await client.unload()
    r2 = await client.unload()  # idempotent second call is still 200
    assert r1["is_unloaded"] is True
    assert r2["is_unloaded"] is True
    assert len(calls) == 2


async def test_unload_failure_500() -> None:
    client = _make_client(lambda req: _err(500, "unload_failed", "boom"))
    with pytest.raises(CaretakerUnloadFailed):
        await client.unload()


async def test_unload_401_is_availability_not_refusal() -> None:
    """Review fix (possible bug): a 401 (missing/mismatched CARETAKER_KEY —
    the daemon rejected and did NOT process the unload) must classify as
    availability so callers fall back to the idempotent local unload, instead
    of a definitive refusal that silently disables VRAM freeing."""
    import httpx

    client = _make_client(lambda req: httpx.Response(401, json={"error": "unauthorized"}))
    with pytest.raises(CaretakerUnavailable):
        await client.unload()


async def test_unload_403_is_availability_not_refusal() -> None:
    """Same as 401: 403 forbidden also means the unload was not processed."""
    import httpx

    client = _make_client(lambda req: httpx.Response(403, json={"error": "forbidden"}))
    with pytest.raises(CaretakerUnavailable):
        await client.unload()


async def test_unload_404_is_availability_not_refusal() -> None:
    """Review fix (possible bug): a 404 (endpoint missing — older daemon /
    wrong management_url path, more likely a deploy/config mismatch than a
    genuine refusal) must classify as availability so callers fall back to the
    idempotent local unload — otherwise VRAM freeing silently stops during a
    partial F5 deployment."""
    import httpx

    client = _make_client(lambda req: httpx.Response(404, json={"detail": "Not Found"}))
    with pytest.raises(CaretakerUnavailable):
        await client.unload()


async def test_status_success() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return _ok(
            {
                "loaded_model": "minimal",
                "vision_enabled": False,
                "is_unloaded": False,
                "needs_reload": False,
                "loaded_at": 1234.5,
                "idle_since": 1234.5,
            }
        )

    client = _make_client(handler)
    status = await client.status()
    assert status["loaded_model"] == "minimal"
    assert status["is_unloaded"] is False


async def test_status_accepts_an_explicit_observation_timeout(monkeypatch) -> None:
    """#34: the death observation reads /status with a shorter, bounded window.

    Everything else keeps the live ``caretaker.client_timeout_seconds`` budget,
    so the override must be per-call, not per-client.
    """
    client = _make_client(
        lambda req: _ok({"loaded_model": "minimal", "is_unloaded": False})
    )
    captured: dict = {}
    real_get = client._client.get

    async def _spy(url, **kwargs):
        captured.update(kwargs)
        return await real_get(url, **kwargs)

    monkeypatch.setattr(client._client, "get", _spy)
    await client.status(timeout=1.5)
    assert captured["timeout"].connect == 1.5
    assert captured["timeout"].read == 1.5

    captured.clear()
    await client.status()
    assert captured["timeout"].connect > 0  # configured budget, not the override
    await client.close()


async def test_status_non_200_unavailable() -> None:
    client = _make_client(lambda req: httpx.Response(503, json={}))
    with pytest.raises(CaretakerUnavailable):
        await client.status()


async def test_no_auth_header_when_key_none() -> None:
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["headers"] = req.headers
        return _ok({"ok": True})

    transport = httpx.MockTransport(handler)
    client = CaretakerClient(
        management_url="http://caretaker.test:11441",
        api_key=None,
        _transport=transport,
    )
    await client.unload()
    assert "authorization" not in captured["headers"]


async def test_close_aclose() -> None:
    client = _make_client(lambda req: _ok({"ok": True}))
    await client.unload()  # works before close
    await client.close()
    # client is closed: further use raises (httpx's closed-client guard)
    with pytest.raises(RuntimeError):
        await client.unload()


def test_build_from_local_provider_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """management_url comes from the local provider doc; key from env."""
    monkeypatch.setenv("CARETAKER_KEY", "env-secret")
    config = {
        "providers": {
            "ai-kvm2-local": {
                "local": True,
                "management_url": "http://127.0.0.1:11441",
            }
        }
    }
    client = build_caretaker_client(config)
    assert client.management_url == "http://127.0.0.1:11441"
    assert client._api_key == "env-secret"
    import asyncio

    asyncio.run(client.close())


def test_build_env_expansion(monkeypatch: pytest.MonkeyPatch) -> None:
    """${VAR} expansion in management_url mirrors the repo pattern."""
    monkeypatch.setenv("CARETAKER_MGMT", "http://127.0.0.1:11441")
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    config = {
        "providers": {
            "ai-kvm2-local": {
                "local": True,
                "management_url": "${CARETAKER_MGMT}",
            }
        }
    }
    client = build_caretaker_client(config)
    assert client.management_url == "http://127.0.0.1:11441"
    assert client._api_key is None  # no key configured
    import asyncio

    asyncio.run(client.close())


def test_build_missing_management_url_raises() -> None:
    config = {"providers": {"openrouter": {"local": False, "base_url": "x"}}}
    with pytest.raises(ValueError):
        build_caretaker_client(config)


def test_error_classes_have_default_messages() -> None:
    """Review fix (error reporting gap): CaretakerInvalidRequest and
    CaretakerUnloadFailed carry a default message so str(e) is never empty
    (the /admin/unload detail and watcher log would otherwise be blank)."""
    assert str(CaretakerInvalidRequest()) == "Caretaker rejected the request (422 invalid_request)"
    assert str(CaretakerUnloadFailed()) == "Caretaker failed to unload (500 unload_failed)"


def test_build_prefers_loopback_local_over_other_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review fix 2: with multi-host locals present, the factory must pick the
    loopback (this-host) caretaker for lifecycle execution, not the first via
    dict ordering."""
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    config = {
        "providers": {
            # Intentionally ordered so the non-loopback one comes first.
            "windows-gpu-local": {"local": True, "management_url": "http://192.168.1.K:11441"},
            "ai-kvm2-local": {"local": True, "management_url": "http://127.0.0.1:11441"},
        }
    }
    client = build_caretaker_client(config)
    assert client.management_url == "http://127.0.0.1:11441"
    import asyncio

    asyncio.run(client.close())


def test_build_prefers_own_host_lan_ip_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review fix (possible issue): F5 reaches this host's caretaker via its
    LAN IP (192.168.1.G), which is NOT loopback.  With a second local provider
    present, the factory must still pick THIS host's caretaker via hostname/IP
    resolution — not dict order."""
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    monkeypatch.setattr("socket.gethostname", lambda: "ai-node")
    monkeypatch.setattr(
        "socket.gethostbyname_ex",
        lambda *a: ("ai-node", ["ai-node"], ["192.168.1.G", "127.0.0.1"]),
    )
    config = {
        "providers": {
            # Intentionally ordered so the non-this-host one comes first.
            "windows-gpu-local": {"local": True, "management_url": "http://192.168.1.K:11441"},
            "ai-kvm2-local": {"local": True, "management_url": "http://192.168.1.G:11441"},
        }
    }
    client = build_caretaker_client(config)
    assert client.management_url == "http://192.168.1.G:11441"
    import asyncio

    asyncio.run(client.close())


def test_build_fails_closed_sending_key_to_foreign_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review fix (sensitive key): CARETAKER_KEY must never go over cleartext
    HTTP to a FOREIGN host's management_url — build fails closed with ValueError."""
    monkeypatch.setenv("CARETAKER_KEY", "supersecret")
    monkeypatch.setattr("socket.gethostname", lambda: "ai-node")
    monkeypatch.setattr(
        "socket.gethostbyname_ex",
        lambda *a: ("ai-node", ["ai-node"], ["127.0.0.1"]),
    )
    config = {
        "providers": {
            "windows-gpu-local": {"local": True, "management_url": "http://192.168.1.K:11441"},
        }
    }
    with pytest.raises(ValueError, match="cleartext http"):
        build_caretaker_client(config)


def test_build_recognizes_tls_loopback_as_this_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review fix (possible issue): https://127.0.0.1 / https://localhost are
    THIS host too — with a TLS loopback caretaker and multiple local providers,
    the factory must pick it (pass 1) instead of failing closed because the
    string '127.0.0.1' is not in gethostbyname_ex's sets."""
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    config = {
        "providers": {
            "remote-local": {"local": True, "management_url": "http://192.168.1.K:11441"},
            "own-tls": {"local": True, "management_url": "https://127.0.0.1:11441"},
        }
    }
    client = build_caretaker_client(config)
    assert client is not None
    assert client.management_url == "https://127.0.0.1:11441"


def test_build_rejects_null_management_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review fix (possible issue): a YAML management_url: null (or empty that
    survives _expand_env) must raise a clear ValueError at build time, not
    normalize to a truthy \"None\" string that only fails at transport time."""
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    config = {"providers": {"ai-kvm2-local": {"local": True, "management_url": None}}}
    with pytest.raises(ValueError, match="management_url is missing"):
        build_caretaker_client(config)


def test_build_allows_key_to_own_host_lan_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review fix (sensitive key): the own host's caretaker via LAN-IP is
    THIS host (not foreign) — CARETAKER_KEY is allowed and used."""
    monkeypatch.setenv("CARETAKER_KEY", "supersecret")
    monkeypatch.setattr("socket.gethostname", lambda: "ai-node")
    monkeypatch.setattr(
        "socket.gethostbyname_ex",
        lambda *a: ("ai-node", ["ai-node"], ["192.168.1.G", "127.0.0.1"]),
    )
    config = {
        "providers": {
            "ai-kvm2-local": {"local": True, "management_url": "http://192.168.1.G:11441"},
        }
    }
    client = build_caretaker_client(config)
    assert client.management_url == "http://192.168.1.G:11441"
    assert client._api_key == "supersecret"
    import asyncio

    asyncio.run(client.close())


def test_build_ignores_caretaker_key_in_yaml(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review fix (sensitive key over cleartext): the Bearer secret must never
    be read from a tracked provider YAML — CARETAKER_KEY is env-only."""
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    config = {
        "providers": {
            "ai-kvm2-local": {
                "local": True,
                "management_url": "http://127.0.0.1:11441",
                "caretaker_key": "would-leak-over-lan",
            }
        }
    }
    client = build_caretaker_client(config)
    # The YAML caretaker_key is deliberately IGNORED; without CARETAKER_KEY the
    # client sends no Authorization header at all.
    assert client._api_key is None
    import asyncio

    asyncio.run(client.close())


def test_build_fails_closed_on_multiple_locals_no_this_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review fix (possible issue): with TWO local providers and none binding
    THIS host, dict order must never decide which GPU host's caretaker receives
    lifecycle commands — fail closed with ValueError."""
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    monkeypatch.setattr("socket.gethostname", lambda: "ai-node")
    monkeypatch.setattr(
        "socket.gethostbyname_ex",
        lambda *a: ("ai-node", ["ai-node"], ["127.0.0.1"]),  # no LAN IP
    )
    config = {
        "providers": {
            "windows-gpu-local": {"local": True, "management_url": "http://192.168.1.K:11441"},
            "ai-kvm2-local": {"local": True, "management_url": "http://192.168.1.G:11441"},
        }
    }
    with pytest.raises(ValueError, match="Multiple local providers"):
        build_caretaker_client(config)


def test_build_falls_back_to_first_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a loopback entry the first local provider still wins."""
    monkeypatch.delenv("CARETAKER_KEY", raising=False)
    config = {
        "providers": {
            "myhost-local": {"local": True, "management_url": "http://10.0.0.5:11441"},
        }
    }
    client = build_caretaker_client(config)
    assert client.management_url == "http://10.0.0.5:11441"
    import asyncio

    asyncio.run(client.close())

async def test_control_timeout_hot_reloadable_from_config(monkeypatch):
    """Per-request CONTROL timeouts come from the live ``caretaker`` section.

    The poll windows and the control budget retune through
    ``POST /api/config/reload`` instead of a restart.  This covers the control
    surface (status/unload/release); the ACTIVATION call has its own budget since
    guardian#192 — see ``tests/unit/test_activation_deadline.py``.
    """
    import httpx

    from app.config_loader import CONFIG, load_caretaker_runtime_config

    monkeypatch.setitem(
        CONFIG,
        "caretaker",
        dict(load_caretaker_runtime_config(), client_timeout_seconds=9.0),
    )
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["timeout"] = req.extensions.get("timeout")
        return _ok({"ok": True})

    # Constructor timeout distinct from every other value in this test, so
    # the constructor-fallback assertion below cannot pass "for the wrong
    # reason" (the config built-in default is 5.0, the patched value 9.0).
    client = _make_client(handler, timeout=3.0)

    result = await client.status()
    assert result["ok"] is True
    assert captured["url"].endswith("/status")
    assert captured["timeout"]["read"] == 9.0
    # Fallback 1: section removed -> the accessor returns the built-in
    # default (5.0), NOT the constructor timeout — proves the config default
    # path works while the section exists but is empty.
    monkeypatch.delitem(CONFIG, "caretaker", raising=False)
    assert client._request_timeout() == httpx.Timeout(5.0)
    # Fallback 2: accessor unavailable (import/load failure) -> the
    # constructor timeout (3.0) applies — the except-branch is exercised for
    # real, not bypassed by a defaults return.
    from app import config_loader

    def _raise() -> dict:
        raise RuntimeError("config unavailable")

    monkeypatch.setattr(config_loader, "load_caretaker_runtime_config", _raise)
    assert client._request_timeout() == httpx.Timeout(3.0)
    await client.close()


# ── engine routes: the start conflict and the release half ────────────


def _conflict_body(running: str = "qwen4-35b-a3b") -> dict:
    return {
        "error": "strata_start_conflict",
        "message": (
            f"this caretaker started the engine for model {running!r}; release it "
            "before starting model 'qwen4-35b-a3b-loop'"
        ),
    }


async def test_ensure_start_conflict_is_typed_on_the_503_carrier() -> None:
    """The one refusal with a documented repair gets its own type.

    Caretaker's strata surface answers every lifecycle failure as a 503 with the
    code in the body, so the start conflict arrives as ``503
    strata_start_conflict`` — and must be distinguishable from a failed load,
    which is what a release would be destructive (and pointless) for.
    """
    client = _make_client(lambda req: _err(503, "strata_start_conflict", "release it"))

    with pytest.raises(CaretakerEngineStartConflict) as excinfo:
        await client.ensure("qwen4-35b-a3b-loop", engine="strata")

    error = excinfo.value
    assert error.code == "strata_start_conflict"
    assert error.status_code == 503
    assert error.engine == "strata"
    assert error.model == "qwen4-35b-a3b-loop"
    assert not isinstance(error, CaretakerModelLoadFailed)


async def test_ensure_start_conflict_is_typed_on_a_409_carrier_too() -> None:
    """The code is the discriminator, not the status.

    The reported incident saw a 409; caretaker's strata surface currently uses
    503 for the same typed code. Both carriers must reach the same type, and
    neither may be mistaken for the unrelated 409s below.
    """
    client = _make_client(lambda req: httpx.Response(409, json=_conflict_body()))

    with pytest.raises(CaretakerEngineStartConflict) as excinfo:
        await client.ensure("qwen4-35b-a3b-loop", engine="strata")

    assert excinfo.value.status_code == 409
    assert "release it" in excinfo.value.detail


async def test_ensure_other_refusals_are_not_start_conflicts() -> None:
    """No other code/status pair may be promoted into a swap signal.

    ``model_engine_not_served`` (wrong route), ``strata_start_failed`` (a start
    that genuinely failed) and a bare 503 keep their established types: a release
    on any of them would unload an engine that is not the obstacle.

    A wake timeout is typed as a start timeout — still never a start conflict
    (a release would not repair a slow start), and never a "failed to load"
    either (guardian#226).
    """
    cases = [
        (409, "model_engine_not_served", CaretakerUnavailable),
        (409, "strata_engine_running", CaretakerUnavailable),
        (503, "strata_start_failed", CaretakerModelLoadFailed),
        (503, "strata_wake_timeout", CaretakerStartTimedOut),
        (503, "model_wake_timeout", CaretakerStartTimedOut),
        (503, "vram_limit_exceeded", CaretakerVramExceeded),
    ]
    for status, code, expected in cases:
        client = _make_client(lambda req, s=status, c=code: _err(s, c, "nope"))
        with pytest.raises(expected) as excinfo:
            await client.ensure("qwen4-35b-a3b-loop", engine="strata")
        assert not isinstance(excinfo.value, CaretakerEngineStartConflict), code


async def test_release_posts_the_engine_release_route_with_an_empty_json_body() -> None:
    """``engine="strata"`` → ``POST /strata/release`` with ``{}``."""
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["method"] = req.method
        captured["path"] = req.url.path
        captured["body"] = req.content
        captured["authorization"] = req.headers.get("authorization")
        return _ok({"ok": True, "up": False, "model": "qwen4-35b-a3b"})

    client = _make_client(handler)
    result = await client.release("strata")

    assert captured["method"] == "POST"
    assert captured["path"] == "/strata/release"
    assert json.loads(captured["body"]) == {}
    assert captured["authorization"] == "Bearer secret"
    assert result["model"] == "qwen4-35b-a3b"


async def test_release_without_an_engine_keeps_llamas_unload_route() -> None:
    """``None`` and ``llama`` are the pre-existing unload contract."""
    for engine in (None, "llama"):
        captured: dict = {}

        def handler(req: httpx.Request) -> httpx.Response:
            captured["path"] = req.url.path
            return _ok({"ok": True, "is_unloaded": True})

        await _make_client(handler).release(engine)
        assert captured["path"] == "/unload", engine


async def test_release_typed_503_carries_the_daemons_code() -> None:
    """A failed stop is a typed release failure, not a generic error."""
    client = _make_client(
        lambda req: _err(503, "strata_stop_failed", "process group survived SIGKILL")
    )

    with pytest.raises(CaretakerReleaseFailed) as excinfo:
        await client.release("strata")

    error = excinfo.value
    assert error.code == "strata_stop_failed"
    assert error.status_code == 503
    assert error.engine == "strata"
    assert "strata_stop_failed" in str(error)
    assert "SIGKILL" in str(error)


async def test_release_auth_rejection_is_availability_not_a_stop_failure() -> None:
    """401/403/404 mean the release was NOT processed (key/route mismatch).

    Classified as availability, exactly like ``/unload``: a deployment mismatch
    must not be reported as "the engine refused to stop".
    """
    for status in (401, 403, 404):
        client = _make_client(lambda req, s=status: httpx.Response(s, json={}))
        with pytest.raises(CaretakerUnavailable) as excinfo:
            await client.release("strata")
        assert excinfo.value.status_code == status
        assert not isinstance(excinfo.value, CaretakerReleaseFailed), status


async def test_release_transport_error_is_unavailable() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("conn refused")

    client = _make_client(handler)
    with pytest.raises(CaretakerUnavailable) as excinfo:
        await client.release("strata")
    assert excinfo.value.status_code is None


async def test_release_non_json_200_is_unavailable() -> None:
    """Same defensive 200 parsing as every other endpoint."""
    client = _make_client(lambda req: httpx.Response(200, text="<html>oops</html>"))
    with pytest.raises(CaretakerUnavailable):
        await client.release("strata")


@pytest.mark.parametrize(
    "error_value",
    [{"message": "unavailable"}, ["unavailable"], 7, None],
    ids=["object", "array", "number", "null"],
)
async def test_ensure_a_structured_error_value_stays_a_typed_failure(
    error_value: object,
) -> None:
    """An ``error`` that is not a code string must not escape the typed contract.

    Reviewer finding on #194: the start-conflict test was a frozenset membership
    check, so ``{"error": {"message": "unavailable"}}`` (an intermediary's JSON
    error page, or a future caretaker shape) raised ``TypeError: unhashable
    type`` before any status handling. A ``TypeError`` bypasses every typed
    ``CaretakerError`` the runtime handles — including the 503 mapping that keeps
    a failed load from ever being turned into a destructive release — so the
    value is tested for being a string first and everything else keeps the
    status's established mapping.
    """
    client = _make_client(
        lambda req: httpx.Response(503, json={"error": error_value})
    )

    with pytest.raises(CaretakerModelLoadFailed) as excinfo:
        await client.ensure("qwen4-35b-a3b-loop", engine="strata")

    assert not isinstance(excinfo.value, CaretakerEngineStartConflict)
    assert not isinstance(excinfo.value, CaretakerStartTimedOut)


async def test_ensure_a_structured_error_value_on_a_409_stays_typed_too() -> None:
    """The 409 carrier keeps its ``CaretakerUnavailable`` mapping as well."""
    client = _make_client(
        lambda req: httpx.Response(409, json={"error": {"message": "unavailable"}})
    )

    with pytest.raises(CaretakerUnavailable) as excinfo:
        await client.ensure("qwen4-35b-a3b-loop", engine="strata")

    assert excinfo.value.status_code == 409
    assert not isinstance(excinfo.value, CaretakerEngineStartConflict)


# ── the id caretaker receives names the MODEL, and (only when explicit) the engine ──


async def test_an_explicit_engine_travels_as_a_suffix_on_the_model() -> None:
    """`@llama` must reach caretaker as `<model>@llama`, not as a bare name.

    Caretaker resolves the engine from the ID, so a bare name falls back to the entry's
    ``default_engine`` — and an ``engines`` entry whose default is strata then refuses
    `/ensure` even though the client asked for its llama variant (measured 2026-12-10
    13:55Z). The route names the surface; the body has to name the variant.
    """
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.url.path == "/ensure"
        return _ok({"model": "qwen4-35b-a3b"})

    client = _make_client(handler)
    try:
        await client.ensure("qwen4-35b-a3b", engine="llama", engine_is_explicit=True)
    finally:
        await client.close()

    assert seen[0]["model"] == "qwen4-35b-a3b@llama"


async def test_a_resolved_default_engine_does_not_change_the_model_id() -> None:
    """A request that named no engine keeps sending the bare name.

    The engine here was *resolved* from the catalogue, not asked for by the client. Sending
    it as a suffix would change what every existing bare-name caller puts on the wire for
    no gain — caretaker resolves the same default on its own side.
    """
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _ok({"model": "qwen4-35b-a3b"})

    client = _make_client(handler)
    try:
        await client.ensure("qwen4-35b-a3b", engine="strata")
    finally:
        await client.close()

    assert seen[0]["model"] == "qwen4-35b-a3b"
