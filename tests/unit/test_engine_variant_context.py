"""Engine-variant context resolution for engines-shaped local models (#266).

Caretaker's ``models.local.settings.yaml`` may describe a model only through
``engines:`` (plus ``default_engine``), carrying the context window per engine:
llama ``context``, strata ``--max-context`` in ``strata.args``, and basalt
``max-context`` in the referenced router config JSON.  These tests pin that a
bare and every ``@engine`` id resolves its own variant instead of falling back
to ``DEFAULT_CONTEXT_WINDOW``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

import app.gateway.model_discovery as model_discovery
import app.gateway.model_endpoints as model_endpoints
from app import config_loader
from app.engine.manager import ModelManager
from app.gateway import context_metadata
from app.local_inference import models as local_models
from app.local_inference.model_registry import ModelRegistry
from app.paths import local_models_file

LOCAL_PROVIDER = local_models_file().name.removesuffix(".settings.yaml")
LLAMA_URL = "http://127.0.0.1:11440/v1"
STRATA_URL = "http://127.0.0.1:11460/v1"
BASALT_URL = "http://127.0.0.1:11470/v1"
ENGINE_URLS = {"llama": LLAMA_URL, "strata": STRATA_URL, "basalt": BASALT_URL}


# ── fixtures / helpers ────────────────────────────────────────────────


def _write_registry(
    tmp_path: Path,
    *,
    launch_models: dict,
    provider_models: dict,
    engine_urls: dict | None = None,
) -> tuple[ModelRegistry, Path]:
    launch_path = tmp_path / "models.local.settings.yaml"
    launch_path.write_text(yaml.safe_dump({"models": launch_models}))
    document: dict = {
        "enabled": True,
        "local": True,
        "models": provider_models,
        "launch_settings_file": str(launch_path),
    }
    if engine_urls is not None:
        document["engine_urls"] = engine_urls
    provider_path = tmp_path / f"{LOCAL_PROVIDER}.settings.yaml"
    provider_path.write_text(yaml.safe_dump(document))
    return ModelRegistry(config_path=str(provider_path)), provider_path


def _engine_fixture(
    tmp_path: Path,
    *,
    llama: int = 262144,
    strata: int = 262144,
    basalt: int = 262144,
    equals_form: int | None = None,
) -> ModelRegistry:
    basalt_path = tmp_path / "basalt_config.json"
    basalt_path.write_text(
        json.dumps(
            {
                "models": [
                    {"alias": "qwen4-35b-a3b", "max-context": basalt},
                    {"alias": "qwen4-35b-a3b-abliterated", "max-context": basalt},
                ]
            }
        )
    )
    launch_models: dict = {
        "qwen4-35b-a3b": {
            "default_engine": "strata",
            "engines": {
                "strata": {
                    "engine": "strata",
                    "strata": {
                        "args": [
                            "--pack",
                            "/packs/qwen4",
                            "--max-context",
                            str(strata),
                            "--kv-resident",
                            "16384",
                        ]
                    },
                },
                "basalt": {
                    "engine": "basalt",
                    "basalt": {
                        "config": str(basalt_path),
                        "base_url": BASALT_URL,
                    },
                },
                "llama": {
                    "engine": "llama",
                    "path": "/models/qwen4.gguf",
                    "context": llama,
                },
            },
        },
        "qwen4-35b-a3b-loop": {
            "default_engine": "strata",
            "engines": {
                "strata": {
                    "engine": "strata",
                    "strata": {"args": ["--max-context", str(strata)]},
                }
            },
        },
        "qwen4-35b-a3b-abliterated": {
            "default_engine": "basalt",
            "engines": {
                "basalt": {
                    "engine": "basalt",
                    "basalt": {"config": str(basalt_path)},
                },
                "llama": {"engine": "llama", "context": llama},
            },
        },
        "top-level-wins": {
            "default_engine": "strata",
            "engines": {
                "strata": {
                    "engine": "strata",
                    "strata": {"args": ["--max-context", str(strata)]},
                },
                "llama": {"engine": "llama", "context": llama},
            },
        },
        "llama-default": {
            "default_engine": "llama",
            "engines": {
                "llama": {"engine": "llama", "context": llama},
                "strata": {
                    "engine": "strata",
                    "strata": {"args": ["--max-context", str(strata)]},
                },
            },
        },
    }
    if equals_form is not None:
        launch_models["equals-form"] = {
            "default_engine": "strata",
            "engines": {
                "strata": {
                    "engine": "strata",
                    "strata": {"args": [f"--max-context={equals_form}"]},
                }
            },
        }
    provider_models: dict = {
        "qwen4-35b-a3b": {"brand": "qwen"},
        "qwen4-35b-a3b-loop": {"brand": "qwen"},
        "qwen4-35b-a3b-abliterated": {"brand": "qwen"},
        "top-level-wins": {"brand": "top", "context": 32768},
        "llama-default": {"brand": "llama"},
        "flat-model": {"brand": "flat", "context": 65536},
    }
    if equals_form is not None:
        provider_models["equals-form"] = {"brand": "eq"}
    registry, _ = _write_registry(
        tmp_path,
        launch_models=launch_models,
        provider_models=provider_models,
        engine_urls=ENGINE_URLS,
    )
    return registry


class _RegistryManager:
    """Minimal ModelManager surface backed by a real ModelRegistry."""

    def __init__(self, registry: ModelRegistry, *, current_model: str | None = None):
        self.registry = registry
        self.models = registry.models
        self.current = current_model

    async def get_current_model(self) -> str | None:
        return self.current

    def get_public_model_map(self) -> dict[str, str]:
        return self.registry.get_public_model_map()

    def resolve_model(self, name: str) -> str:
        return self.registry.resolve_model(name)

    def get_runtime_context_window(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        return self.registry.get_runtime_context_window(model_name, engine=engine)

    def get_advertised_context_window(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        return self.registry.get_advertised_context_window(model_name, engine=engine)

    def get_benchmark_context_limit(
        self, model_name: str, engine: str | None = None
    ) -> int | None:
        return self.registry.get_benchmark_context_limit(model_name, engine=engine)

    def get_context_engine(
        self, model_name: str, engine: str | None = None
    ) -> str | None:
        return self.registry.get_context_engine(model_name, engine=engine)

    def get_vision_capability(
        self, model_name: str, engine: str | None = None
    ) -> dict:
        return self.registry.get_vision_capability(model_name, engine=engine)


class _ProviderRegistry:
    def __init__(self) -> None:
        self._providers = {
            LOCAL_PROVIDER: SimpleNamespace(
                name=LOCAL_PROVIDER, managed=True, is_configured=True
            )
        }

    def _provider_from_address(self, model_id: str):
        if isinstance(model_id, str) and model_id.startswith(f"{LOCAL_PROVIDER}/"):
            return self._providers[LOCAL_PROVIDER]
        return None

    def is_cloud_model(self, model_id: str) -> bool:
        return False

    def get_enabled_providers(self):
        return [self._providers[LOCAL_PROVIDER]]

    def get_context_override(self, model_name: str):
        return None

    async def get_cloud_context_window(self, *args, **kwargs):
        return None


class _CloudCatalog:
    def get_models_for_provider(self, provider_name: str) -> dict:
        return {}

    def get_context_window(self, provider_name: str, identity: str):
        return None

    def get_model_metadata(self, provider_name: str, identity: str):
        return None

    def get_model_overrides(self, identity: str, provider_name: str | None = None):
        return None

    def is_auth_error(self, provider_name: str) -> bool:
        return False

    def is_provider_catalog_known(self, provider_name: str) -> bool:
        return False


def _install_context_metadata(monkeypatch, registry: ModelRegistry, *, current=None):
    manager = _RegistryManager(registry, current_model=current)
    provider_registry = _ProviderRegistry()
    monkeypatch.setattr(context_metadata, "_model_manager", manager)
    monkeypatch.setattr(context_metadata, "_provider_registry", provider_registry)
    monkeypatch.setattr(context_metadata, "_failover_registry", SimpleNamespace())
    monkeypatch.setattr(context_metadata, "_cloud_catalog", None)
    monkeypatch.setattr(context_metadata, "_reference_catalog", None)
    monkeypatch.setattr(context_metadata, "LLAMA_SERVER_URL", "http://llama.test")
    monkeypatch.setattr(context_metadata, "_backend_context_cache", {})
    monkeypatch.setattr(context_metadata, "_context_fallback_warnings", set())
    return manager, provider_registry


def _install_engine_urls(monkeypatch) -> None:
    monkeypatch.setitem(
        config_loader.CONFIG, "providers", {LOCAL_PROVIDER: {"engine_urls": ENGINE_URLS}}
    )


def _install_local_namespaced_globals(monkeypatch, manager, provider_registry) -> None:
    monkeypatch.setattr(local_models, "_model_manager", manager)
    monkeypatch.setattr(local_models, "_provider_registry", provider_registry)


# ── registry resolution ───────────────────────────────────────────────


def test_qwen4_shaped_entries_resolve_262144_for_every_declared_engine(tmp_path):
    registry = _engine_fixture(tmp_path)
    cases = {
        "qwen4-35b-a3b": (None, "strata", "llama", "basalt"),
        "qwen4-35b-a3b-loop": (None, "strata"),
        "qwen4-35b-a3b-abliterated": (None, "basalt", "llama"),
    }
    for model_name, engines in cases.items():
        for engine in engines:
            assert registry.get_runtime_context_window(model_name, engine=engine) == 262144
            assert registry.get_advertised_context_window(model_name, engine=engine) == 258048


@pytest.mark.asyncio
async def test_build_model_metadata_entry_advertises_variant_context(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path)
    _install_context_metadata(monkeypatch, registry)

    for engine in (None, "strata", "llama", "basalt"):
        suffix = "" if engine is None else f"@{engine}"
        public_name = f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b{suffix}"
        entry = await context_metadata.build_model_metadata_entry(
            public_name,
            "qwen4-35b-a3b",
            "test-client",
            engine=engine,
        )
        assert entry["context"] == 262144
        assert entry["context_length"] == 262144
        assert entry["max_input_tokens"] == 262144
        assert entry["max_context"] == 262144
        assert entry["benchmark_context_limit"] == 262144
        assert entry["meta"]["n_ctx"] == 262144
        assert entry["advertised_context"] == 258048


@pytest.mark.asyncio
async def test_build_model_metadata_entry_derives_suffix_engine_without_argument(
    tmp_path, monkeypatch
):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_engine_urls(monkeypatch)
    _install_context_metadata(monkeypatch, registry)

    entry = await context_metadata.build_model_metadata_entry(
        f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b@llama",
        "qwen4-35b-a3b",
        "test-client",
    )

    assert entry["context"] == 131072
    assert entry["context_length"] == 131072
    assert entry["max_input_tokens"] == 131072
    assert entry["max_context"] == 131072
    assert entry["benchmark_context_limit"] == 131072
    assert entry["meta"]["n_ctx"] == 131072
    assert entry["advertised_context"] == 126976


@pytest.mark.asyncio
async def test_build_model_metadata_entry_does_not_pass_engine_to_vision(
    tmp_path, monkeypatch
):
    registry = _engine_fixture(tmp_path)
    manager, _ = _install_context_metadata(monkeypatch, registry)
    calls: list[tuple[str, str | None]] = []
    original = manager.get_vision_capability

    def record(name, engine=None):
        calls.append((name, engine))
        return original(name, engine=engine)

    manager.get_vision_capability = record

    await context_metadata.build_model_metadata_entry(
        f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b@strata",
        "qwen4-35b-a3b",
        "test-client",
        engine="strata",
    )

    assert calls
    assert all(engine is None for _name, engine in calls)


def test_distinct_per_engine_contexts_bare_uses_default_engine(tmp_path):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)

    assert registry.get_runtime_context_window("qwen4-35b-a3b") == 262144
    assert registry.get_runtime_context_window("qwen4-35b-a3b", engine="llama") == 131072
    assert registry.get_runtime_context_window("qwen4-35b-a3b", engine="strata") == 262144
    assert registry.get_runtime_context_window("qwen4-35b-a3b", engine="basalt") == 65536
    assert registry.get_advertised_context_window("qwen4-35b-a3b", engine="llama") == 126976
    assert registry.get_advertised_context_window("qwen4-35b-a3b", engine="basalt") == 63488


def test_top_level_override_wins_and_flat_entry_is_unchanged(tmp_path):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)

    assert registry.get_runtime_context_window("top-level-wins") == 32768
    assert registry.get_runtime_context_window("top-level-wins", engine="llama") == 32768
    assert registry.get_runtime_context_window("top-level-wins", engine="strata") == 32768
    assert registry.get_advertised_context_window("top-level-wins", engine="strata") == 31744

    assert registry.get_runtime_context_window("flat-model") == 65536
    assert registry.get_runtime_context_window("flat-model", engine="strata") == 65536


def test_variant_benchmark_and_advertised_overrides(tmp_path):
    basalt_path = tmp_path / "basalt_config.json"
    basalt_path.write_text(
        json.dumps({"models": [{"alias": "with-overrides", "max-context": 262144}]})
    )
    registry, _ = _write_registry(
        tmp_path,
        launch_models={
            "with-overrides": {
                "default_engine": "basalt",
                "engines": {
                    "basalt": {
                        "engine": "basalt",
                        "basalt": {"config": str(basalt_path)},
                        "benchmark_context_limit": 200000,
                        "advertised_context": 190000,
                    }
                },
            },
            "top-benchmark-wins": {
                "default_engine": "basalt",
                "engines": {
                    "basalt": {
                        "engine": "basalt",
                        "basalt": {"config": str(basalt_path)},
                        "benchmark_context_limit": 200000,
                        "advertised_context": 190000,
                    }
                },
            },
        },
        provider_models={
            "with-overrides": {"brand": "qwen"},
            "top-benchmark-wins": {
                "brand": "qwen",
                "benchmark_context_limit": 150000,
                "advertised_context": 140000,
            },
        },
    )

    assert registry.get_benchmark_context_limit("with-overrides", engine="basalt") == 200000
    assert registry.get_benchmark_context_limit("with-overrides") == 200000
    assert registry.get_advertised_context_window("with-overrides", engine="basalt") == 190000
    assert registry.get_benchmark_context_limit("top-benchmark-wins", engine="basalt") == 150000
    assert registry.get_advertised_context_window("top-benchmark-wins", engine="basalt") == 140000


def test_strata_equals_form_and_basalt_single_entry_fallback(tmp_path):
    registry = _engine_fixture(tmp_path, equals_form=98304)
    assert registry.get_runtime_context_window("equals-form", engine="strata") == 98304

    basalt_path = tmp_path / "single_basalt.json"
    basalt_path.write_text(
        json.dumps({"models": [{"alias": "other-name", "max-context": "131072"}]})
    )
    registry, _ = _write_registry(
        tmp_path,
        launch_models={
            "single-basalt": {
                "default_engine": "basalt",
                "engines": {
                    "basalt": {
                        "engine": "basalt",
                        "basalt": {"config": str(basalt_path)},
                    }
                },
            }
        },
        provider_models={"single-basalt": {"brand": "qwen"}},
    )
    assert registry.get_runtime_context_window("single-basalt", engine="basalt") == 131072


def test_basalt_missing_invalid_and_unmatched_config_returns_none(tmp_path):
    invalid_path = tmp_path / "invalid_basalt.json"
    invalid_path.write_text("{not-json")
    unmatched_path = tmp_path / "unmatched_basalt.json"
    unmatched_path.write_text(
        json.dumps(
            {
                "models": [
                    {"alias": "some-other-model", "max-context": 262144},
                    {"alias": "another-model", "max-context": 65536},
                ]
            }
        )
    )
    missing_path = tmp_path / "missing_basalt.json"
    registry, _ = _write_registry(
        tmp_path,
        launch_models={
            "missing-basalt": {
                "default_engine": "basalt",
                "engines": {
                    "basalt": {
                        "engine": "basalt",
                        "basalt": {"config": str(missing_path)},
                    }
                },
            },
            "invalid-basalt": {
                "default_engine": "basalt",
                "engines": {
                    "basalt": {
                        "engine": "basalt",
                        "basalt": {"config": str(invalid_path)},
                    }
                },
            },
            "unmatched-basalt": {
                "default_engine": "basalt",
                "engines": {
                    "basalt": {
                        "engine": "basalt",
                        "basalt": {"config": str(unmatched_path)},
                    }
                },
            },
        },
        provider_models={
            "missing-basalt": {"brand": "qwen"},
            "invalid-basalt": {"brand": "qwen"},
            "unmatched-basalt": {"brand": "qwen"},
        },
    )

    for name in ("missing-basalt", "invalid-basalt", "unmatched-basalt"):
        assert registry.get_runtime_context_window(name, engine="basalt") is None
        assert registry.get_advertised_context_window(name, engine="basalt") is None


def test_undeclared_engine_falls_back_to_default_engine(tmp_path):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    assert registry.get_runtime_context_window("qwen4-35b-a3b-loop", engine="llama") == 262144
    assert registry.get_runtime_context_window("qwen4-35b-a3b-loop", engine="basalt") == 262144


def test_get_context_engine_uses_variant_rule(tmp_path):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)

    assert registry.get_context_engine("qwen4-35b-a3b") == "strata"
    assert registry.get_context_engine("qwen4-35b-a3b", engine="llama") == "llama"
    assert registry.get_context_engine("qwen4-35b-a3b-loop", engine="basalt") == "strata"
    assert registry.get_context_engine("llama-default") == "llama"
    assert registry.get_context_engine("flat-model") is None
    assert registry.get_context_engine("flat-model", engine="llama") is None


# ── ModelManager wrappers ─────────────────────────────────────────────


def test_model_manager_wrappers_forward_engine(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_ARGS_FILE", tmp_path / "current_model.args"
    )
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_ENV_FILE", tmp_path / "current_model.env"
    )
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_SIG_FILE", tmp_path / "current_model.sig"
    )
    with patch("app.engine.manager.subprocess.run") as mock_sub:
        mock_sub.return_value = MagicMock(returncode=1, stdout="")
        manager = ModelManager(config_path=str(registry.config_path))

    assert manager.get_runtime_context_window("qwen4-35b-a3b", engine="llama") == 131072
    assert manager.get_runtime_context_window("qwen4-35b-a3b", engine="strata") == 262144
    assert manager.get_runtime_context_window("qwen4-35b-a3b", engine="basalt") == 65536
    assert manager.get_advertised_context_window("qwen4-35b-a3b", engine="llama") == 126976
    assert manager.get_benchmark_context_limit("qwen4-35b-a3b", engine="strata") is None
    assert manager.get_context_engine("qwen4-35b-a3b") == "strata"
    assert manager.get_context_engine("qwen4-35b-a3b", engine="llama") == "llama"
    assert manager.get_context_engine("flat-model") is None


# ── context_metadata probe behaviour ──────────────────────────────────


class _FakeResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"default_generation_settings": {"n_ctx": 123456}}


class _FakeAsyncClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def get(self, url):
        assert url.endswith("/props")
        return _FakeResponse()


class _ExplodingClient:
    async def __aenter__(self):
        raise AssertionError("llama /props probe must be skipped for a non-llama engine")

    async def __aexit__(self, exc_type, exc, traceback):
        return False


@pytest.mark.asyncio
async def test_resolve_context_skips_llama_props_for_explicit_non_llama_engine(
    tmp_path, monkeypatch
):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_context_metadata(monkeypatch, registry, current="qwen4-35b-a3b")
    monkeypatch.setattr(
        context_metadata,
        "guarded_async_client",
        lambda **kwargs: _ExplodingClient(),
    )

    context = await context_metadata.resolve_context_window(
        "qwen4-35b-a3b@strata", "qwen4-35b-a3b", engine="strata"
    )

    assert context == 262144


@pytest.mark.asyncio
async def test_bare_engines_shaped_default_non_llama_skips_llama_props(
    tmp_path, monkeypatch
):
    """A bare id whose default_engine is strata must not take llama's /props."""
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_context_metadata(monkeypatch, registry, current="qwen4-35b-a3b")
    monkeypatch.setattr(
        context_metadata,
        "guarded_async_client",
        lambda **kwargs: _ExplodingClient(),
    )

    context = await context_metadata.resolve_context_window(
        "qwen4-35b-a3b", "qwen4-35b-a3b"
    )

    assert context == 262144


@pytest.mark.asyncio
async def test_explicit_llama_engine_probes_llama_props(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_context_metadata(monkeypatch, registry, current="qwen4-35b-a3b")
    monkeypatch.setattr(
        context_metadata,
        "guarded_async_client",
        lambda **kwargs: _FakeAsyncClient(),
    )

    context = await context_metadata.resolve_context_window(
        "qwen4-35b-a3b", "qwen4-35b-a3b", engine="llama"
    )

    assert context == 123456


@pytest.mark.asyncio
async def test_flat_entry_without_engines_still_probes_llama_props(
    tmp_path, monkeypatch
):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_context_metadata(monkeypatch, registry, current="flat-model")
    monkeypatch.setattr(
        context_metadata,
        "guarded_async_client",
        lambda **kwargs: _FakeAsyncClient(),
    )

    context = await context_metadata.resolve_context_window("flat-model", "flat-model")

    assert context == 123456


@pytest.mark.asyncio
async def test_bare_engines_shaped_default_llama_probes_llama_props(
    tmp_path, monkeypatch
):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_context_metadata(monkeypatch, registry, current="llama-default")
    monkeypatch.setattr(
        context_metadata,
        "guarded_async_client",
        lambda **kwargs: _FakeAsyncClient(),
    )

    context = await context_metadata.resolve_context_window(
        "llama-default", "llama-default"
    )

    assert context == 123456


# ── discovery / metadata / show / endpoints ───────────────────────────


def _install_discovery(monkeypatch, manager, provider_registry, *, namespaced=None):
    monkeypatch.setattr(model_discovery, "_model_manager", manager)
    monkeypatch.setattr(model_discovery, "_provider_registry", provider_registry)
    monkeypatch.setattr(model_discovery, "_cloud_catalog", None)
    monkeypatch.setattr(model_discovery, "_reference_catalog", None)
    monkeypatch.setattr(model_discovery, "_failover_registry", SimpleNamespace(_groups={}))
    monkeypatch.setattr(
        model_discovery, "_local_namespaced_addresses", lambda: dict(namespaced or {})
    )
    monkeypatch.setattr(
        model_discovery, "_get_request_auth_context", lambda request: {}
    )
    monkeypatch.setattr(
        model_discovery, "build_model_metadata_entry", context_metadata.build_model_metadata_entry
    )
    monkeypatch.setattr(
        model_discovery, "resolve_context_window", context_metadata.resolve_context_window
    )
    monkeypatch.setattr(model_discovery, "_schedule_catalog_self_heal", lambda: None)


@pytest.mark.asyncio
async def test_list_models_variant_entries_use_their_own_context(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_engine_urls(monkeypatch)
    manager, provider_registry = _install_context_metadata(monkeypatch, registry)
    namespaced = {
        "qwen4-35b-a3b": f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b",
        "qwen4-35b-a3b-loop": f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b-loop",
        "qwen4-35b-a3b-abliterated": f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b-abliterated",
        "top-level-wins": f"{LOCAL_PROVIDER}/top/top-level-wins",
        "flat-model": f"{LOCAL_PROVIDER}/flat/flat-model",
    }
    _install_discovery(monkeypatch, manager, provider_registry, namespaced=namespaced)

    payload = await model_discovery.list_models(
        SimpleNamespace(state=SimpleNamespace()), client_id="test"
    )
    entries = {entry["id"]: entry for entry in payload["data"]}

    base = namespaced["qwen4-35b-a3b"]
    assert entries[base]["context_length"] == 262144  # default engine: strata
    assert entries[f"{base}@llama"]["context_length"] == 131072
    assert entries[f"{base}@strata"]["context_length"] == 262144
    assert entries[f"{base}@basalt"]["context_length"] == 65536
    assert entries[f"{base}@llama"]["engine"] == "llama"
    assert entries[f"{base}@llama"]["advertised_context"] == 126976
    assert entries[f"{base}@basalt"]["advertised_context"] == 63488


@pytest.mark.asyncio
async def test_get_model_metadata_resolves_engine_variant(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_engine_urls(monkeypatch)
    manager, provider_registry = _install_context_metadata(monkeypatch, registry)
    _install_local_namespaced_globals(monkeypatch, manager, provider_registry)
    _install_discovery(monkeypatch, manager, provider_registry)

    base = f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b"
    llama_entry = await model_discovery.model_metadata(
        f"{base}@llama", SimpleNamespace(state=SimpleNamespace()), "test"
    )
    basalt_entry = await model_discovery.model_metadata(
        f"{base}@basalt", SimpleNamespace(state=SimpleNamespace()), "test"
    )

    assert llama_entry["context"] == 131072
    assert llama_entry["context_length"] == 131072
    assert llama_entry["meta"]["n_ctx"] == 131072
    assert basalt_entry["context"] == 65536
    assert basalt_entry["context_length"] == 65536


@pytest.mark.asyncio
async def test_show_model_uses_engine_variant_context(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_engine_urls(monkeypatch)
    manager, provider_registry = _install_context_metadata(monkeypatch, registry)
    _install_local_namespaced_globals(monkeypatch, manager, provider_registry)
    _install_discovery(monkeypatch, manager, provider_registry)

    class _Request:
        async def json(self):
            return {"model": "qwen4-35b-a3b@llama"}

    payload = await model_discovery.show_model(_Request(), "test")

    assert payload["context_window"] == 131072
    assert payload["parameters"] == "num_ctx 131072"
    assert payload["model_info"]["general.context_length"] == 131072
    assert payload["model_info"]["guardian.context_length"] == 131072


@pytest.mark.asyncio
async def test_show_model_rejects_undeclared_engine_suffix(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path)
    _install_engine_urls(monkeypatch)
    manager, provider_registry = _install_context_metadata(monkeypatch, registry)
    _install_discovery(monkeypatch, manager, provider_registry)

    class _Request:
        async def json(self):
            return {"model": "qwen4-35b-a3b-loop@basalt"}

    with pytest.raises(model_discovery.HTTPException) as excinfo:
        await model_discovery.show_model(_Request(), "test")

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["error"] == "model_not_served"


def _install_endpoints(monkeypatch, manager, provider_registry):
    monkeypatch.setattr(model_endpoints, "_model_manager", manager)
    monkeypatch.setattr(model_endpoints, "_provider_registry", provider_registry)
    monkeypatch.setattr(model_endpoints, "_cloud_catalog", _CloudCatalog())
    monkeypatch.setattr(model_endpoints, "_reference_catalog", None)
    monkeypatch.setattr(model_endpoints, "_failover_registry", SimpleNamespace(_groups={}))
    monkeypatch.setattr(
        model_endpoints, "_resolve_context_window", context_metadata.resolve_context_window
    )
    monkeypatch.setattr(
        model_endpoints, "_auth_context_reader", lambda request: {"cloud_gateway_access": True}
    )
    monkeypatch.setattr(model_endpoints, "_attached_presentation", None)
    monkeypatch.setattr(model_endpoints, "_presentation_modules", None)


@pytest.mark.asyncio
async def test_model_endpoints_variant_id_uses_engine_context(tmp_path, monkeypatch):
    registry = _engine_fixture(tmp_path, llama=131072, strata=262144, basalt=65536)
    _install_engine_urls(monkeypatch)
    manager, provider_registry = _install_context_metadata(monkeypatch, registry)
    _install_local_namespaced_globals(monkeypatch, manager, provider_registry)
    _install_endpoints(monkeypatch, manager, provider_registry)
    request = SimpleNamespace(state=SimpleNamespace(auth_context={"cloud_gateway_access": True}))

    base = f"{LOCAL_PROVIDER}/qwen/qwen4-35b-a3b"
    strata_payload = await model_endpoints.model_endpoints(
        f"{base}@strata", request, "test"
    )
    llama_payload = await model_endpoints.model_endpoints(
        f"{base}@llama", request, "test"
    )

    assert strata_payload["data"]["endpoints"][0]["context_length"] == 262144
    assert llama_payload["data"]["endpoints"][0]["context_length"] == 131072
