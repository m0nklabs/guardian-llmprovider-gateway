"""Unit tests for ``app.gateway.engine_routing`` — parsing and selection.

The behavioural contract (discovery, routing, status) is pinned in
``test_engine_suffix_routing.py``; this module tests the small pure helpers and
the provider-document read directly, including the invalid-configuration paths
(fail-open: the suffix feature stays off, nothing else changes).
"""

from __future__ import annotations

import pytest

import app.gateway.engine_routing as engine_routing

LLAMA_URL = "http://127.0.0.1:11440/v1"
STRATA_URL = "http://127.0.0.1:11460/v1"


# ── provider-document parsing ────────────────────────────────────────


class TestParseEngineUrls:
    def test_absent_or_unusable_section_is_empty(self):
        assert engine_routing.parse_engine_urls(None) == {}
        assert engine_routing.parse_engine_urls([]) == {}
        assert engine_routing.parse_engine_urls("strata=http://x/v1") == {}

    def test_valid_entries_are_normalized(self):
        assert engine_routing.parse_engine_urls(
            {
                "llama": f" {LLAMA_URL}/ ",
                "strata": STRATA_URL,
            }
        ) == {"llama": LLAMA_URL, "strata": STRATA_URL}

    def test_invalid_engine_names_and_urls_are_skipped(self):
        urls = engine_routing.parse_engine_urls(
            {
                "bad/name": STRATA_URL,
                "bad@name": STRATA_URL,
                "": STRATA_URL,
                "spaced name": STRATA_URL,
                "not-http": "ftp://127.0.0.1:11460/v1",
                "empty": "",
                "number": 42,
                "llama": LLAMA_URL,
            }
        )
        assert urls == {"llama": LLAMA_URL}


class TestConfiguredEngineUrls:
    @pytest.fixture(autouse=True)
    def _owner_is_local(self, monkeypatch):
        monkeypatch.setattr(engine_routing, "_owner_provider_name", lambda: "local")

    def test_reads_the_local_provider_document(self, monkeypatch):
        monkeypatch.setattr(
            engine_routing,
            "_providers_section",
            lambda: {
                "local": {"engine_urls": {"strata": STRATA_URL}},
                "openrouter": {"base_url": "https://openrouter.ai/api/v1"},
            },
        )
        assert engine_routing.configured_engine_urls() == {"strata": STRATA_URL}

    def test_absent_field_changes_nothing(self, monkeypatch):
        monkeypatch.setattr(
            engine_routing,
            "_providers_section",
            lambda: {"local": {"base_url": LLAMA_URL}},
        )
        assert engine_routing.configured_engine_urls() == {}

    def test_a_single_declaring_provider_is_used_when_the_owner_has_no_field(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            engine_routing,
            "_providers_section",
            lambda: {"renamed-local": {"engine_urls": {"strata": STRATA_URL}}},
        )
        assert engine_routing.configured_engine_urls() == {"strata": STRATA_URL}

    def test_ambiguous_declarations_disable_the_feature(self, monkeypatch):
        monkeypatch.setattr(
            engine_routing,
            "_providers_section",
            lambda: {
                "first-local": {"engine_urls": {"strata": STRATA_URL}},
                "second-local": {"engine_urls": {"strata": LLAMA_URL}},
            },
        )
        assert engine_routing.configured_engine_urls() == {}

    def test_an_explicit_owner_field_wins_even_when_empty(self, monkeypatch):
        monkeypatch.setattr(
            engine_routing,
            "_providers_section",
            lambda: {
                "local": {"engine_urls": {}},
                "other-local": {"engine_urls": {"strata": STRATA_URL}},
            },
        )
        assert engine_routing.configured_engine_urls() == {}

    def test_no_provider_documents_is_empty(self, monkeypatch):
        monkeypatch.setattr(engine_routing, "_providers_section", lambda: {})
        assert engine_routing.configured_engine_urls() == {}


# ── model-side declaration ───────────────────────────────────────────


class TestDeclaredEngines:
    def test_mapping_form(self):
        assert engine_routing.declared_engines(
            {"engines": {"strata": {"context": 262144}, "llama": {}}}
        ) == ("strata", "llama")

    def test_list_form(self):
        assert engine_routing.declared_engines({"engines": ["strata", "llama"]}) == (
            "strata",
            "llama",
        )

    def test_absent_or_invalid_block(self):
        assert engine_routing.declared_engines({}) == ()
        assert engine_routing.declared_engines({"engines": None}) == ()
        assert engine_routing.declared_engines({"engines": "strata"}) == ()
        assert engine_routing.declared_engines(None) == ()

    def test_blank_and_duplicate_names_are_dropped(self):
        assert engine_routing.declared_engines(
            {"engines": ["strata", " strata ", "", None, "strata"]}
        ) == ("strata",)

    def test_model_engines_lookup(self):
        models = {"qwen4-35b-a3b": {"engines": {"strata": {}}}}
        assert engine_routing.model_engines(models, "qwen4-35b-a3b") == ("strata",)
        assert engine_routing.model_engines(models, "missing") == ()
        assert engine_routing.model_engines(models, None) == ()
        assert engine_routing.model_engines(None, "qwen4-35b-a3b") == ()


# ── suffix parsing ───────────────────────────────────────────────────


class TestSplitEngineSuffix:
    KNOWN = {"llama", "strata"}

    @pytest.mark.parametrize(
        ("model_id", "expected"),
        [
            ("qwen4-35b-a3b@strata", ("qwen4-35b-a3b", "strata")),
            ("a@b@strata", ("a@b", "strata")),
            ("local/qwen/qwen4-35b-a3b@strata", ("local/qwen/qwen4-35b-a3b", "strata")),
            ("qwen4-35b-a3b", ("qwen4-35b-a3b", None)),
            ("qwen4-35b-a3b@vllm", ("qwen4-35b-a3b@vllm", None)),
            ("a@b", ("a@b", None)),
            ("@strata", ("@strata", None)),
            ("qwen4-35b-a3b@", ("qwen4-35b-a3b@", None)),
            ("qwen4-35b-a3b@Strata", ("qwen4-35b-a3b@Strata", None)),
        ],
    )
    def test_parse_rule(self, model_id, expected):
        assert engine_routing.split_engine_suffix(model_id, self.KNOWN) == expected

    def test_no_configured_engines_is_a_no_op(self):
        assert engine_routing.split_engine_suffix("qwen4-35b-a3b@strata", set()) == (
            "qwen4-35b-a3b@strata",
            None,
        )

    def test_non_string_input_is_unchanged(self):
        assert engine_routing.split_engine_suffix(42, self.KNOWN) == (42, None)


# ── engine URL selection ─────────────────────────────────────────────


class TestEngineTargetUrl:
    @pytest.mark.parametrize(
        ("configured", "target"),
        [
            (STRATA_URL, "http://127.0.0.1:11460"),
            ("http://127.0.0.1:11460", "http://127.0.0.1:11460"),
            ("http://host:8000/api/v1", "http://host:8000/api"),
        ],
    )
    def test_api_base_is_normalized_to_the_proxy_target(self, configured, target):
        assert engine_routing.engine_target_url(configured) == target


class TestServedEngineUrl:
    def test_declared_variant_returns_its_url(self):
        url = engine_routing.served_engine_url(
            "strata",
            "qwen4-35b-a3b",
            {"engines": {"strata": {}}},
            {"strata": STRATA_URL},
        )
        assert url == STRATA_URL

    def test_undeclared_variant_is_not_served(self):
        with pytest.raises(engine_routing.EngineVariantNotServed):
            engine_routing.served_engine_url(
                "strata",
                "qwen4-35b-a3b",
                {"engines": {"llama": {}}},
                {"strata": STRATA_URL},
            )

    def test_unconfigured_engine_is_not_served(self):
        with pytest.raises(engine_routing.EngineVariantNotServed):
            engine_routing.served_engine_url(
                "strata",
                "qwen4-35b-a3b",
                {"engines": {"strata": {}}},
                {},
            )

# ── caretaker catalogue adoption ─────────────────────────────────────


def test_registry_adopts_the_engines_block_from_the_caretaker_file(tmp_path):
    """The ``engines:`` block is a launch-sourced field, adopted at read time."""
    from app.local_inference.model_registry import ModelRegistry

    launch_file = tmp_path / "models.local.settings.yaml"
    launch_file.write_text(
        """\
models:
  qwen4-35b-a3b:
    path: /models/qwen4.gguf
    engines:
      strata: {context: 262144}
"""
    )
    registry_file = tmp_path / "local.settings.yaml"
    registry_file.write_text(
        f"""\
models:
  qwen4-35b-a3b:
    brand: qwen
launch_settings_file: {launch_file}
"""
    )

    registry = ModelRegistry(config_path=str(registry_file))

    assert registry.models["qwen4-35b-a3b"]["engines"] == {
        "strata": {"context": 262144}
    }
    assert engine_routing.model_engines(
        registry.models, "qwen4-35b-a3b"
    ) == ("strata",)
