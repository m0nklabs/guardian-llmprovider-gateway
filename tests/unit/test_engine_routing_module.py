"""Unit tests for ``app.gateway.engine_routing`` — parsing and selection.

The behavioural contract (discovery, routing, status) is pinned in
``test_engine_suffix_routing.py``; this module tests the small pure helpers and
the provider-document read directly, including the invalid-configuration paths
(fail-open: the suffix feature stays off, nothing else changes).
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

import pytest

import app.gateway.engine_routing as engine_routing

LLAMA_URL = "http://127.0.0.1:11440/v1"
STRATA_URL = "http://127.0.0.1:11460/v1"

#: The logger whose warnings name the refused engine and the reason.
ENGINE_LOGGER = "Guardian.EngineRouting"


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


class TestEngineUrlValidity:
    """A published engine URL must be a usable API base, not a prefix match.

    Discovery advertises ``@<engine>`` *because* the map has an entry and
    inference builds the hop from that entry, so a value that only fails on the
    wire (``http://`` normalized to ``http:``) surfaces as a request-time
    failure on a model that looked available. Every case below is refused at the
    configuration boundary instead: the engine is left unconfigured, which is
    the same state as not declaring it at all.
    """

    @pytest.mark.parametrize(
        ("declared", "reason"),
        [
            ("http://", "has no host"),
            ("http://:11460", "has no host"),
            ("http:///v1", "has no host"),
            ("ftp://127.0.0.1:11460", "not http or https"),
            ("", "is empty"),
            ("   ", "is empty"),
            ("127.0.0.1:11460/v1", "has no scheme"),
            ("http://127.0.0.1:11460/v1?probe=1", "query or fragment"),
            ("http://127.0.0.1:11460/v1#frag", "query or fragment"),
            ("http://user:pw@127.0.0.1:11460/v1", "userinfo"),
            ("http://127.0.0.1:port/v1", "port is not a number"),
            ("http://127.0.0.1 :11460/v1", "whitespace"),
            ("http://[::1/v1", "cannot be parsed"),
        ],
    )
    def test_an_unusable_url_leaves_the_engine_unconfigured(
        self, declared, reason, caplog
    ):
        with caplog.at_level(logging.WARNING, logger=ENGINE_LOGGER):
            urls = engine_routing.parse_engine_urls({"strata": declared})

        assert urls == {}
        assert "strata" in caplog.text
        assert reason in caplog.text

    def test_usable_bases_are_kept(self):
        """The strictness above never rejects a real API base."""
        assert engine_routing.parse_engine_urls(
            {
                "llama": LLAMA_URL,
                "strata": STRATA_URL,
                "secure": "https://engine.internal:11460/v1",
                "ipv6": "http://[::1]:11460/v1",
            }
        ) == {
            "llama": LLAMA_URL,
            "strata": STRATA_URL,
            "secure": "https://engine.internal:11460/v1",
            "ipv6": "http://[::1]:11460/v1",
        }

    def test_one_unusable_entry_does_not_discard_the_others(self):
        """No half map in either direction: valid engines stay, invalid ones go."""
        assert engine_routing.parse_engine_urls(
            {"llama": LLAMA_URL, "strata": "http://"}
        ) == {"llama": LLAMA_URL}

    def test_the_refused_value_is_never_echoed(self, caplog):
        """The reason reaches the log; the value may carry a credential."""
        secret = "http://guardian:sup3r-s3cret@127.0.0.1:11460/v1"
        with caplog.at_level(logging.WARNING, logger=ENGINE_LOGGER):
            assert engine_routing.parse_engine_urls({"strata": secret}) == {}

        assert "strata" in caplog.text
        assert "userinfo" in caplog.text
        assert "sup3r-s3cret" not in caplog.text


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
            # The API suffix lives in the path: a *host* named ``v1`` is a host.
            # ``http://v1`` has no path to strip — a string suffix test would cut
            # the authority and leave ``http:`` (PR-Piet, #190 round 2).
            ("http://v1", "http://v1"),
            ("http://v1/v1", "http://v1"),
            ("http://v1:11460", "http://v1:11460"),
            ("https://engine.internal", "https://engine.internal"),
            ("http://[::1]:11460/v1", "http://[::1]:11460"),
            ("http://host/llama%20cpp/v1", "http://host/llama%20cpp"),
        ],
    )
    def test_api_base_is_normalized_to_the_proxy_target(self, configured, target):
        assert engine_routing.engine_target_url(configured) == target

    @pytest.mark.parametrize(
        "configured",
        [
            STRATA_URL,
            "http://v1",
            "http://v1/v1",
            "http://host:8000/api/v1",
            "http://[::1]:11460/v1",
            "https://engine.internal/v1",
            "http://host/llama%20cpp/v1",
        ],
    )
    def test_the_normalized_target_is_still_a_usable_base(self, configured):
        """A normalization may not turn a valid base into an unusable one."""
        parts = urlsplit(engine_routing.engine_target_url(configured))
        assert parts.scheme in ("http", "https")
        assert bool(parts.hostname)
        _ = parts.port  # must not raise for a target this function returns

    @pytest.mark.parametrize(
        "configured",
        ["", "http:", "http://", "http://:11460", "ftp://127.0.0.1:11460"],
    )
    def test_no_target_is_built_from_an_unusable_base(self, configured, caplog):
        """The other normalization site shares the check: no target, no crash.

        ``engine_target_url`` cannot skip a request the way the map can skip an
        engine, so it refuses to *invent* a destination: the empty base is the
        documented configuration-error shape of the ``/v1`` builder.
        """
        with caplog.at_level(logging.ERROR, logger=ENGINE_LOGGER):
            assert engine_routing.engine_target_url(configured) == ""
        assert "not routable" in caplog.text

    def test_an_unusable_base_keeps_the_established_502(self):
        """The refusal lands on ``invalid_base_url``, not on a silent hop."""
        from fastapi import HTTPException

        from app.upstream_url import backend_v1_url

        with pytest.raises(HTTPException) as excinfo:
            backend_v1_url(
                engine_routing.engine_target_url("http://"), "chat/completions"
            )
        assert excinfo.value.status_code == 502
        assert excinfo.value.detail["path_reason"] == "invalid_base_url"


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


# ── the caretaker control routes ─────────────────────────────────────


class TestCaretakerControlPaths:
    """One route per engine, for BOTH halves of the surface.

    ``ensure`` activates an engine and ``release`` stops it; caretaker #53 gives
    every non-llama engine its own pair, and llama keeps the two routes that
    predate engine surfaces. Losing that symmetry would send a ``release`` to a
    route that cannot stop the engine.
    """

    @pytest.mark.parametrize(
        ("engine", "ensure_path", "release_path"),
        [
            (None, "/ensure", "/unload"),
            ("llama", "/ensure", "/unload"),
            ("strata", "/strata/ensure", "/strata/release"),
            ("vllm", "/vllm/ensure", "/vllm/release"),
        ],
    )
    def test_each_engine_has_its_own_pair(self, engine, ensure_path, release_path):
        assert engine_routing.caretaker_ensure_path(engine) == ensure_path
        assert engine_routing.caretaker_release_path(engine) == release_path

    @pytest.mark.parametrize(
        "engine",
        ["/etc/passwd", "../strata", "strata release", "strata/release", ""],
    )
    def test_an_unusable_engine_name_never_falls_back_to_unload(self, engine):
        """A malformed name must not unload llama on its way to a bad route.

        ``release`` is destructive, so the safe answer is a refusal — the ensure
        path keeps its documented fallback because caretaker then answers a typed
        refusal naming the right route, which a release cannot do.
        """
        if engine == "":
            assert engine_routing.caretaker_release_path(engine) == "/unload"
        else:
            with pytest.raises(ValueError):
                engine_routing.caretaker_release_path(engine)
