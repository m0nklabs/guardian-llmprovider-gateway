"""Tests for engine-native vision (Basalt in-pack encoder) in Guardian."""

from __future__ import annotations

import pytest

from app.gateway import normalization


class _FakeManager:
    def __init__(self, capability):
        self.capability = capability
        self.marked = []

    def get_vision_capability(self, model_name):
        return self.capability

    def mark_vision_validation(self, model_name, status, error=None):
        self.capability = {
            **self.capability,
            "status": status,
            "validated": status in {"supported", "unsupported", "loading", "load_failed"},
            "last_error": error,
        }
        self.marked.append((model_name, status, error))


def _native_capability(**updates):
    return {
        "configured": True,
        "mmproj": None,
        "mmproj_exists": False,
        "native": True,
        "engine": "basalt",
        "status": "unverified",
        "validated": False,
        "last_error": None,
        **updates,
    }


def test_desired_runtime_vision_disabled_for_engine_native(monkeypatch):
    manager = _FakeManager(_native_capability())
    monkeypatch.setattr(normalization, "_model_manager", manager)

    assert normalization.desired_runtime_vision_enabled("Nemo", True) is False
    assert normalization.desired_runtime_vision_enabled("Nemo", False) is False


@pytest.mark.asyncio
async def test_preflight_native_vision_probes_engine_without_mmproj(monkeypatch):
    manager = _FakeManager(_native_capability())
    monkeypatch.setattr(normalization, "_model_manager", manager)
    monkeypatch.setattr(normalization, "_queue_headers", lambda *args, **kwargs: {})
    calls = []

    async def fake_probe(model_name, backend_url=None):
        calls.append((model_name, backend_url))
        manager.capability = _native_capability(
            status="supported", validated=True
        )
        return manager.capability

    monkeypatch.setattr(normalization, "probe_multimodal_runtime", fake_probe)

    result = await normalization.preflight_multimodal_request(
        "Nemo", "req-1", 0.0, backend_url="http://127.0.0.1:11470"
    )

    assert result is None
    assert calls == [("Nemo", "http://127.0.0.1:11470")]


@pytest.mark.asyncio
async def test_preflight_mmproj_vision_still_requires_mmproj(monkeypatch):
    manager = _FakeManager(
        {
            "configured": True,
            "mmproj": "/missing.gguf",
            "mmproj_exists": False,
            "native": False,
            "engine": None,
            "status": "misconfigured",
            "validated": True,
        }
    )
    monkeypatch.setattr(normalization, "_model_manager", manager)
    monkeypatch.setattr(normalization, "_queue_headers", lambda *args, **kwargs: {})

    result = await normalization.preflight_multimodal_request("Legacy-Vision", "req-2", 0.0)

    assert result is not None
    assert result.status_code == 400


@pytest.mark.asyncio
async def test_probe_native_vision_posts_to_engine_backend(monkeypatch):
    manager = _FakeManager(_native_capability())
    monkeypatch.setattr(normalization, "_model_manager", manager)
    monkeypatch.setattr(normalization, "_llama_server_url", "http://127.0.0.1:11440")
    seen = {}

    class _FakeResponse:
        status_code = 200
        content = b"{}"

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json):
            seen["url"] = url
            seen["json"] = json
            return _FakeResponse()

    monkeypatch.setattr(
        normalization, "guarded_async_client", lambda **kwargs: _FakeClient()
    )

    capability = await normalization.probe_multimodal_runtime(
        "Nemo", backend_url="http://127.0.0.1:11470/v1/"
    )

    assert seen["url"] == "http://127.0.0.1:11470/v1/chat/completions"
    assert seen["json"]["model"] == "Nemo"
    assert capability["status"] == "supported"
