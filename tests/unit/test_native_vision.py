"""Tests for engine-native vision (Basalt in-pack encoder) in Guardian."""

from __future__ import annotations

import json
import os

import pytest

from app.gateway import normalization
from app.local_inference import model_registry
from app.local_inference.model_registry import ModelRegistry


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


def test_desired_runtime_vision_enabled_for_configured_mmproj(monkeypatch):
    manager = _FakeManager(
        {
            "configured": True,
            "mmproj": "/models/vision-mmproj.gguf",
            "mmproj_exists": True,
            "native": False,
            "engine": None,
            "status": "unverified",
            "validated": False,
            "last_error": None,
        }
    )
    monkeypatch.setattr(normalization, "_model_manager", manager)

    assert normalization.desired_runtime_vision_enabled("Legacy-Vision", True) is True
    assert normalization.desired_runtime_vision_enabled("Legacy-Vision", False) is False


class _CountingJson:
    """Proxy for the registry module's ``json`` import that counts loads."""

    def __init__(self, loaded_paths):
        self.loaded_paths = loaded_paths

    def load(self, fh):
        self.loaded_paths.append(fh.name)
        return json.load(fh)

    def __getattr__(self, name):
        return getattr(json, name)


def test_basalt_config_is_cached_until_mtime_changes(tmp_path, monkeypatch):
    basalt_config = tmp_path / "basalt_config.json"
    basalt_config.write_text(
        json.dumps(
            {
                "version": 2,
                "models": [{"alias": "Nemo", "vision": "dynamic"}],
            }
        )
    )
    models_yaml = tmp_path / "models.yaml"
    models_yaml.write_text(
        f"""\
models:
    Nemo:
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
"""
    )

    loads = []
    monkeypatch.setattr(model_registry, "json", _CountingJson(loads))

    registry = ModelRegistry(str(models_yaml))
    assert len(loads) == 1
    assert registry.get_vision_capability("Nemo")["native"] is True

    registry.mark_vision_validation("Nemo", "supported")
    registry.refresh_models()

    # Unchanged mtime: the parsed document is reused, so no second parse
    # happens and the unchanged signature keeps the validation state.
    assert len(loads) == 1
    assert registry.get_vision_capability("Nemo")["status"] == "supported"

    # Edited document with a new mtime: re-read, and the changed mode in the
    # signature invalidates the cached validation state.
    original = basalt_config.stat()
    basalt_config.write_text(
        json.dumps(
            {
                "version": 2,
                "models": [{"alias": "Nemo", "vision": "cpu"}],
            }
        )
    )
    os.utime(
        basalt_config,
        ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000),
    )
    registry.refresh_models()

    assert len(loads) == 2
    capability = registry.get_vision_capability("Nemo")
    assert capability["native"] is True
    assert capability["status"] == "unverified"


@pytest.mark.parametrize(
    ("content", "expected_fragment"),
    [
        (None, "not found"),
        ("{not valid json", "invalid JSON"),
    ],
)
def test_unreadable_basalt_config_is_misconfigured(
    tmp_path, content, expected_fragment
):
    basalt_config = tmp_path / "basalt_config.json"
    if content is not None:
        basalt_config.write_text(content)
    models_yaml = tmp_path / "models.yaml"
    models_yaml.write_text(
        f"""\
models:
    Nemo:
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
"""
    )

    registry = ModelRegistry(str(models_yaml))

    capability = registry.get_vision_capability("Nemo")
    assert capability["configured"] is True
    assert capability["native"] is True
    assert capability["engine"] == "basalt"
    assert capability["status"] == "misconfigured"
    assert capability["validated"] is True
    assert expected_fragment in capability["last_error"]


def test_mmproj_signature_wins_when_basalt_native_vision_also_configured(tmp_path):
    basalt_config = tmp_path / "basalt_config.json"
    basalt_config.write_text(
        json.dumps(
            {
                "version": 2,
                "models": [{"alias": "Dual", "vision": "dynamic"}],
            }
        )
    )
    mmproj_a = tmp_path / "mmproj-a.gguf"
    mmproj_a.write_text("mmproj")
    mmproj_b = tmp_path / "mmproj-b.gguf"
    mmproj_b.write_text("mmproj")
    models_yaml = tmp_path / "models.yaml"

    def write_models(mmproj):
        models_yaml.write_text(
            f"""\
models:
    Dual:
        path: /models/dual.gguf
        mmproj: {mmproj}
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
"""
        )

    write_models(mmproj_a)
    registry = ModelRegistry(str(models_yaml))
    capability = registry.get_vision_capability("Dual")
    assert capability["native"] is False
    assert capability["mmproj"] == str(mmproj_a)
    assert capability["engine"] is None
    assert capability["status"] == "unverified"

    registry.mark_vision_validation("Dual", "supported")
    registry.refresh_models()
    assert registry.get_vision_capability("Dual")["status"] == "supported"

    original = models_yaml.stat()
    write_models(mmproj_b)
    os.utime(
        models_yaml,
        ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000),
    )
    registry.refresh_models()

    capability = registry.get_vision_capability("Dual")
    assert capability["native"] is False
    assert capability["mmproj"] == str(mmproj_b)
    assert capability["status"] == "unverified"


def test_native_vision_signature_tracks_base_url_and_pack_path(tmp_path):
    basalt_config = tmp_path / "basalt_config.json"

    def write_basalt(pack_path):
        basalt_config.write_text(
            json.dumps(
                {
                    "version": 2,
                    "models": [
                        {
                            "alias": "Nemo",
                            "model": pack_path,
                            "vision": "dynamic",
                        }
                    ],
                }
            )
        )

    write_basalt("/models/Nemo-a.basalt")
    models_yaml = tmp_path / "models.yaml"

    def write_models(base_url, provider_url):
        models_yaml.write_text(
            f"""\
engine_urls:
    basalt: {provider_url}
models:
    Nemo:
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
                    base_url: {base_url}
"""
        )

    write_models("http://127.0.0.1:11470/v1", "http://127.0.0.1:11470/v1")
    registry = ModelRegistry(str(models_yaml))
    registry.mark_vision_validation("Nemo", "supported")

    # Same values: the cached signature preserves the validated status.
    registry.refresh_models()
    assert registry.get_vision_capability("Nemo")["status"] == "supported"

    original = models_yaml.stat()
    write_models("http://127.0.0.1:11471/v1", "http://127.0.0.1:11470/v1")
    os.utime(
        models_yaml,
        ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000),
    )
    registry.refresh_models()
    assert registry.get_vision_capability("Nemo")["status"] == "unverified"

    registry.mark_vision_validation("Nemo", "supported")
    registry.refresh_models()
    assert registry.get_vision_capability("Nemo")["status"] == "supported"

    original = models_yaml.stat()
    write_models("http://127.0.0.1:11471/v1", "http://127.0.0.1:11472/v1")
    os.utime(
        models_yaml,
        ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000),
    )
    registry.refresh_models()
    assert registry.get_vision_capability("Nemo")["status"] == "unverified"

    registry.mark_vision_validation("Nemo", "supported")
    registry.refresh_models()
    assert registry.get_vision_capability("Nemo")["status"] == "supported"

    original = basalt_config.stat()
    write_basalt("/models/Nemo-b.basalt")
    os.utime(
        basalt_config,
        ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000),
    )
    registry.refresh_models()
    assert registry.get_vision_capability("Nemo")["status"] == "unverified"


@pytest.mark.parametrize("default_line", ["", "        default_engine: strata\n"])
def test_multi_engine_model_detects_basalt_variant_without_basalt_default(
    tmp_path, default_line
):
    basalt_config = tmp_path / "basalt_config.json"
    basalt_config.write_text(
        json.dumps(
            {
                "version": 2,
                "models": [{"alias": "Nemo", "vision": "dynamic"}],
            }
        )
    )
    models_yaml = tmp_path / "models.yaml"
    models_yaml.write_text(
        f"""\
models:
    Nemo:
{default_line}        engines:
            strata: {{}}
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
"""
    )

    registry = ModelRegistry(str(models_yaml))

    capability = registry.get_vision_capability("Nemo")
    assert capability["configured"] is True
    assert capability["native"] is True
    assert capability["engine"] == "basalt"
    assert capability["status"] == "unverified"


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
    payload = json.loads(result.body)
    assert payload["error"]["code"] == "mmproj_missing"
    assert payload["error"]["type"] == "invalid_request_error"
    assert "mmproj" in payload["error"]["message"]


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
