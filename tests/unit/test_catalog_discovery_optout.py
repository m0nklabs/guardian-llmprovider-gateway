"""Pins for issue #202 — catalog discovery opt-out and log-once-per-state-change.

A provider that cannot list models (e.g. a speech-only ``speech_adapter``
provider with no ``/models`` endpoint) can opt out with
``catalog_discovery: false``: the catalog refresh then performs NO HTTP request
and the catalogue stays empty. Independently, a failing refresh warns once per
distinct failure outcome instead of once per poll.
"""

from __future__ import annotations

import json
import logging
import textwrap
from pathlib import Path

import httpx
import pytest

from app.proxy import cloud_catalog as cloud_catalog_mod
from app.proxy.cloud_catalog import CloudModelCatalog
from app.proxy.providers import ProviderRegistry


FISH_OPT_OUT_SETTINGS = """\
providers:
  fish.audio:
    enabled: true
    base_url: https://api.fish.audio
    api_key: sk-fish-test-key
    speech_adapter: fish
    timeout_seconds: 300
    catalog_discovery: false
"""

OPENROUTER_SETTINGS = """\
providers:
  openrouter:
    enabled: true
    base_url: https://openrouter.ai/api/v1
    api_key: sk-or-test-key
    timeout_seconds: 300
"""


def _build(tmp_path: Path, settings_text: str) -> tuple[ProviderRegistry, CloudModelCatalog]:
    settings = tmp_path / "settings.yaml"
    settings.write_text(textwrap.dedent(settings_text))
    registry = ProviderRegistry(settings_path=settings)
    catalog = CloudModelCatalog(
        provider_registry=registry,
        cache_file=tmp_path / "cache.json",
        overrides_file=tmp_path / "overrides.yaml",
    )
    return registry, catalog


def _install_transport(monkeypatch, handler) -> list[str]:
    """Route catalog HTTP through an httpx.MockTransport and count requests."""
    requests: list[str] = []

    def counting_handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return handler(request)

    def fake_guarded_client(*, timeout=None, purpose=None, credential_owner=None, **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(counting_handler))

    monkeypatch.setattr(cloud_catalog_mod, "guarded_async_client", fake_guarded_client)
    return requests


def _catalog_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "Guardian.CloudCatalog" and record.levelno >= logging.WARNING
    ]


class TestCatalogDiscoveryConfig:
    def test_default_is_discovery_enabled(self, tmp_path: Path):
        registry, _ = _build(tmp_path, OPENROUTER_SETTINGS)
        assert registry._providers["openrouter"].catalog_discovery is True

    def test_false_disables_discovery(self, tmp_path: Path):
        registry, _ = _build(tmp_path, FISH_OPT_OUT_SETTINGS)
        provider = registry._providers["fish.audio"]
        assert provider.catalog_discovery is False
        # The opt-out is independent of catalog_url normalisation.
        assert provider.catalog_url is None

    def test_quoted_false_disables_discovery(self, tmp_path: Path):
        registry, _ = _build(
            tmp_path,
            OPENROUTER_SETTINGS.replace(
                "timeout_seconds: 300", 'timeout_seconds: 300\n    catalog_discovery: "false"'
            ),
        )
        assert registry._providers["openrouter"].catalog_discovery is False

    def test_invalid_value_warns_and_keeps_discovery_enabled(self, tmp_path: Path, caplog):
        caplog.set_level(logging.WARNING, logger="app.proxy.providers")
        registry, _ = _build(
            tmp_path,
            OPENROUTER_SETTINGS.replace(
                "timeout_seconds: 300", "timeout_seconds: 300\n    catalog_discovery: maybe"
            ),
        )
        assert registry._providers["openrouter"].catalog_discovery is True
        assert any("invalid catalog_discovery" in record.getMessage() for record in caplog.records)

    def test_repeated_reload_with_same_invalid_value_warns_once(self, tmp_path: Path, caplog):
        caplog.set_level(logging.WARNING, logger="app.proxy.providers")
        settings = tmp_path / "settings.yaml"
        settings.write_text(
            textwrap.dedent(
                OPENROUTER_SETTINGS.replace(
                    "timeout_seconds: 300", "timeout_seconds: 300\n    catalog_discovery: maybe"
                )
            )
        )
        registry = ProviderRegistry(settings_path=settings)
        for _ in range(4):
            registry.reload()

        warnings = [
            record for record in caplog.records if "invalid catalog_discovery" in record.getMessage()
        ]
        assert len(warnings) == 1

    def test_changed_invalid_value_warns_again(self, tmp_path: Path, caplog):
        caplog.set_level(logging.WARNING, logger="app.proxy.providers")
        settings = tmp_path / "settings.yaml"

        def write_invalid(value: str) -> None:
            settings.write_text(
                textwrap.dedent(
                    OPENROUTER_SETTINGS.replace(
                        "timeout_seconds: 300",
                        f"timeout_seconds: 300\n    catalog_discovery: {value}",
                    )
                )
            )

        write_invalid("maybe")
        registry = ProviderRegistry(settings_path=settings)
        registry.reload()
        write_invalid("nope")
        registry.reload()
        registry.reload()

        warnings = [
            record for record in caplog.records if "invalid catalog_discovery" in record.getMessage()
        ]
        assert len(warnings) == 2


class TestCatalogDiscoveryOptOut:
    @pytest.mark.asyncio
    async def test_disabled_provider_makes_no_http_request(self, tmp_path: Path, monkeypatch, caplog):
        caplog.set_level(logging.WARNING, logger="Guardian.CloudCatalog")
        registry, catalog = _build(tmp_path, FISH_OPT_OUT_SETTINGS)
        requests = _install_transport(
            monkeypatch,
            lambda request: httpx.Response(404, json={"error": "not found"}),
        )
        provider = registry._providers["fish.audio"]

        for _ in range(5):
            await catalog.ensure_all_fresh()
            await catalog.refresh_all()
            await catalog.refresh_provider(provider)

        assert requests == [], "catalog_discovery: false must perform no HTTP request"
        assert catalog.get_models_for_provider("fish.audio") == {}
        assert catalog.is_auth_error("fish.audio") is False
        assert _catalog_warnings(caplog) == []

    @pytest.mark.asyncio
    async def test_disabled_provider_ignores_persisted_cache(self, tmp_path: Path, monkeypatch):
        (tmp_path / "cache.json").write_text(
            json.dumps(
                {
                    "fish.audio": {
                        "fetched_at": 1.0,
                        "models": {"fish/s1": "s1"},
                        "source": "https://api.fish.audio|/models",
                    }
                }
            ),
            encoding="utf-8",
        )
        _, catalog = _build(tmp_path, FISH_OPT_OUT_SETTINGS)
        requests = _install_transport(
            monkeypatch,
            lambda request: httpx.Response(404, json={"error": "not found"}),
        )

        await catalog.ensure_all_fresh()

        assert requests == []
        assert catalog.get_models_for_provider("fish.audio") == {}
        assert catalog.is_provider_catalog_known("fish.audio") is False

    @pytest.mark.asyncio
    async def test_hot_reload_drops_cached_catalog_when_discovery_turns_off(
        self, tmp_path: Path, monkeypatch
    ):
        registry, catalog = _build(tmp_path, OPENROUTER_SETTINGS)
        _install_transport(
            monkeypatch,
            lambda request: httpx.Response(200, json={"data": [{"id": "openai/gpt-4o"}]}),
        )
        provider = registry._providers["openrouter"]
        await catalog.refresh_provider(provider)
        assert catalog.get_models_for_provider("openrouter")

        (tmp_path / "settings.yaml").write_text(
            textwrap.dedent(
                OPENROUTER_SETTINGS.replace(
                    "timeout_seconds: 300",
                    "timeout_seconds: 300\n    catalog_discovery: false",
                )
            )
        )
        registry.reload()
        catalog.reload()

        assert registry._providers["openrouter"].catalog_discovery is False
        assert catalog.get_models_for_provider("openrouter") == {}


class TestRefreshWarningOncePerStateChange:
    @pytest.mark.asyncio
    async def test_repeated_identical_failure_warns_once(self, tmp_path: Path, monkeypatch, caplog):
        caplog.set_level(logging.WARNING, logger="Guardian.CloudCatalog")
        registry, catalog = _build(tmp_path, OPENROUTER_SETTINGS)
        requests = _install_transport(
            monkeypatch,
            lambda request: httpx.Response(404, json={"error": "not found"}),
        )
        provider = registry._providers["openrouter"]

        for _ in range(5):
            await catalog.refresh_provider(provider)

        assert len(requests) == 5, "discovery remains enabled for this provider"
        failures = [w for w in _catalog_warnings(caplog) if "Cloud catalog fetch failed" in w]
        assert len(failures) == 1

    @pytest.mark.asyncio
    async def test_success_resets_state_so_next_failure_warns_again(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        caplog.set_level(logging.WARNING, logger="Guardian.CloudCatalog")
        registry, catalog = _build(tmp_path, OPENROUTER_SETTINGS)
        outcome = {"ok": False}

        def handler(request: httpx.Request) -> httpx.Response:
            if outcome["ok"]:
                return httpx.Response(200, json={"data": [{"id": "openai/gpt-4o"}]})
            return httpx.Response(404, json={"error": "not found"})

        _install_transport(monkeypatch, handler)
        provider = registry._providers["openrouter"]

        for _ in range(3):
            await catalog.refresh_provider(provider)
        failures = lambda: [  # noqa: E731
            w for w in _catalog_warnings(caplog) if "Cloud catalog fetch failed" in w
        ]
        assert len(failures()) == 1

        outcome["ok"] = True
        await catalog.refresh_provider(provider)
        assert len(failures()) == 1

        outcome["ok"] = False
        for _ in range(3):
            await catalog.refresh_provider(provider)
        assert len(failures()) == 2, "a fresh failure after a success must warn again"

    @pytest.mark.asyncio
    async def test_different_failure_warns_again(self, tmp_path: Path, monkeypatch, caplog):
        caplog.set_level(logging.WARNING, logger="Guardian.CloudCatalog")
        registry, catalog = _build(tmp_path, OPENROUTER_SETTINGS)
        status = {"code": 404}

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status["code"], json={"error": "nope"})

        _install_transport(monkeypatch, handler)
        provider = registry._providers["openrouter"]

        await catalog.refresh_provider(provider)
        await catalog.refresh_provider(provider)
        status["code"] = 500
        await catalog.refresh_provider(provider)
        await catalog.refresh_provider(provider)

        failures = [w for w in _catalog_warnings(caplog) if "Cloud catalog fetch failed" in w]
        assert len(failures) == 2

    @pytest.mark.asyncio
    async def test_varying_exception_text_same_type_and_url_warns_once(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        caplog.set_level(logging.WARNING, logger="Guardian.CloudCatalog")
        registry, catalog = _build(tmp_path, OPENROUTER_SETTINGS)
        attempt = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempt["n"] += 1
            # Same exception type and URL, varying message text: this must be
            # the same failure state, not a new warning on every poll.
            raise httpx.ConnectError(
                f"connection reset while reading {attempt['n'] * 100} bytes"
            )

        _install_transport(monkeypatch, handler)
        provider = registry._providers["openrouter"]

        for _ in range(4):
            await catalog.refresh_provider(provider)

        failures = [w for w in _catalog_warnings(caplog) if "Cloud catalog fetch failed" in w]
        assert len(failures) == 1
        assert "connection reset while reading 100 bytes" in failures[0]

    @pytest.mark.asyncio
    async def test_empty_catalog_warns_once_and_resets_on_success(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        caplog.set_level(logging.WARNING, logger="Guardian.CloudCatalog")
        registry, catalog = _build(tmp_path, OPENROUTER_SETTINGS)
        outcome = {"empty": True}

        def handler(request: httpx.Request) -> httpx.Response:
            if outcome["empty"]:
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": [{"id": "openai/gpt-4o"}]})

        _install_transport(monkeypatch, handler)
        provider = registry._providers["openrouter"]

        for _ in range(3):
            await catalog.refresh_provider(provider)
        empty_warnings = lambda: [  # noqa: E731
            w for w in _catalog_warnings(caplog) if "empty catalog" in w
        ]
        assert len(empty_warnings()) == 1

        outcome["empty"] = False
        await catalog.refresh_provider(provider)
        outcome["empty"] = True
        await catalog.refresh_provider(provider)

        assert len(empty_warnings()) == 2
