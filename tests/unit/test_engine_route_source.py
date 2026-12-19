"""Issue #230 — the route line must name where the engine decision came from.

The routing decision stays untouched: ``None`` and the literal ``llama`` still
converge on the historical ``base_url`` hop. What changes is what is *said*
about it — the route line carries ``engine_source=suffix|catalogue|fallback`` so
the four rows (explicit suffix, catalogue strata, silent fallback, catalogue
llama) are distinguishable in one grep, and a fallback for a model that is not
the historical flat llama model logs a WARNING naming the model and the
expected engines.
"""

from __future__ import annotations

import logging
import re

import pytest

import app.gateway.engine_routing as engine_routing
from tests.unit.test_engine_suffix_routing import (
    DEFAULT_URL,
    LLAMA_URL,
    MODEL,
    STRATA_URL,
    _install_engine_urls,
    _post,
    _single_call,
    _without_engine_urls,
)

GUARDIAN_LOGGER = "Guardian"
BASALT_URL = "http://127.0.0.1:11470/v1"

#: ``via engine '<name>' engine_source=<source>`` on the route line.
_ROUTE_SOURCE = re.compile(r"via engine '([^']*)' engine_source=(\w+)")


def _route_lines(caplog) -> list[str]:
    """The engine route lines captured from the Guardian logger."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == GUARDIAN_LOGGER and "🔀 Engine route" in record.getMessage()
    ]


def _fallback_warnings(caplog) -> list[logging.LogRecord]:
    """The fallback warnings captured from the Guardian logger."""
    return [
        record
        for record in caplog.records
        if record.name == GUARDIAN_LOGGER
        and record.levelno == logging.WARNING
        and "Engine route fallback" in record.getMessage()
    ]


async def test_the_four_route_rows_are_distinguishable(monkeypatch, caplog):
    """Acceptance 1: one grep tells suffix, catalogue, fallback and llama apart."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    cases = [
        (
            "suffix",
            f"{MODEL}@strata",
            {MODEL: {"engines": {"strata": {}}}},
            f"{STRATA_URL}/chat/completions",
            ("strata", "suffix"),
        ),
        (
            "catalogue-strata",
            MODEL,
            {
                MODEL: {
                    "engines": {"strata": {}},
                    "default_engine": "strata",
                }
            },
            f"{STRATA_URL}/chat/completions",
            ("strata", "catalogue"),
        ),
        (
            "fallback",
            MODEL,
            {MODEL: {}},
            f"{DEFAULT_URL}/v1/chat/completions",
            ("llama", "fallback"),
        ),
        (
            "catalogue-llama",
            MODEL,
            {
                MODEL: {
                    "engines": {"llama": {}, "strata": {}},
                    "default_engine": "llama",
                }
            },
            f"{DEFAULT_URL}/v1/chat/completions",
            ("llama", "catalogue"),
        ),
    ]

    rows: list[tuple[str, str]] = []
    for label, model_id, models, expected_url, expected_row in cases:
        caplog.clear()
        response = await _post(monkeypatch, model_id, models=models)
        assert response.status_code == 200, label
        url, _body = _single_call()
        assert url == expected_url, label

        lines = _route_lines(caplog)
        assert len(lines) == 1, (label, lines)
        match = _ROUTE_SOURCE.search(lines[0])
        assert match is not None, (label, lines[0])
        row = (match.group(1), match.group(2))
        assert row == expected_row, (label, lines[0])
        rows.append(row)

    assert len(set(rows)) == 4, rows
    assert set(rows) == {
        ("strata", "suffix"),
        ("strata", "catalogue"),
        ("llama", "fallback"),
        ("llama", "catalogue"),
    }


async def test_explicit_llama_suffix_keeps_its_engine_url_hop(monkeypatch, caplog):
    """Acceptance 3: an explicit ``@llama`` suffix still hops to llama's URL.

    The suffix is reported as ``suffix``, while the hop stays the explicit
    engine-map URL it used before this issue — not the default ``base_url``.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    response = await _post(
        monkeypatch,
        f"{MODEL}@llama",
        models={
            MODEL: {
                "engines": {"llama": {}, "strata": {}},
                "default_engine": "strata",
            }
        },
    )

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{LLAMA_URL}/chat/completions"
    lines = _route_lines(caplog)
    assert len(lines) == 1, lines
    assert _ROUTE_SOURCE.search(lines[0]).groups() == ("llama", "suffix")


@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"engines": {"strata": {}}, "default_engine": "strata"},
        {"default_engine": "strata"},
    ],
    ids=["flat", "declared-strata", "partial-default-engine"],
)
async def test_without_engine_urls_routing_is_unchanged_and_quiet(
    monkeypatch, caplog, entry
):
    """No ``engine_urls``: same ``base_url`` hop, no route line and no warning."""
    _without_engine_urls(monkeypatch)
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    response = await _post(monkeypatch, MODEL, models={MODEL: entry})

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert _route_lines(caplog) == []
    assert _fallback_warnings(caplog) == []


async def test_fallback_with_declared_variants_warns_with_expected_engines(
    monkeypatch, caplog
):
    """Acceptance 2: a model with declared variants never falls back silently.

    Two declared variants without ``default_engine`` resolve to no engine and
    fall back to llama; the warning names the model and both expected engines,
    and never echoes an engine URL.
    """
    _install_engine_urls(
        monkeypatch,
        {"strata": STRATA_URL, "llama": LLAMA_URL, "basalt": BASALT_URL},
    )
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    response = await _post(
        monkeypatch,
        MODEL,
        models={MODEL: {"engines": {"strata": {}, "basalt": {}}}},
    )

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    route = _ROUTE_SOURCE.search(_route_lines(caplog)[0])
    assert route is not None
    assert route.groups() == ("llama", "fallback")

    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    message = warnings[0].getMessage()
    assert MODEL in message
    assert "strata" in message
    assert "basalt" in message
    assert "expected engines" in message
    assert "http" not in message
    assert STRATA_URL not in message
    assert BASALT_URL not in message


@pytest.mark.parametrize(
    ("first_model_id", "first_models"),
    [
        (f"{MODEL}@strata", {MODEL: {"engines": {"strata": {}}}}),
        (
            MODEL,
            {MODEL: {"engines": {"strata": {}}, "default_engine": "strata"}},
        ),
    ],
    ids=["previously-suffix", "previously-catalogue"],
)
async def test_fallback_after_routing_elsewhere_warns_with_that_engine(
    monkeypatch, caplog, first_model_id, first_models
):
    """Acceptance 2: a model that routed elsewhere earlier is not flat llama.

    Once the process has routed the model to strata (by suffix or catalogue), a
    later bare request that falls back to llama warns and names strata as the
    expected engine, even if the catalogue entry now declares nothing.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    first = await _post(monkeypatch, first_model_id, models=first_models)
    assert first.status_code == 200
    first_url, _body = _single_call()
    assert first_url == f"{STRATA_URL}/chat/completions"

    caplog.clear()
    second = await _post(monkeypatch, MODEL, models={MODEL: {}})

    assert second.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert _ROUTE_SOURCE.search(_route_lines(caplog)[0]).groups() == (
        "llama",
        "fallback",
    )

    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    message = warnings[0].getMessage()
    assert MODEL in message
    assert "strata" in message
    assert "expected engines" in message


@pytest.mark.parametrize("entry", [{}, {"brand": "qwen"}], ids=["bare", "flat-metadata"])
async def test_historical_flat_llama_fallback_is_quiet(monkeypatch, caplog, entry):
    """Acceptance 2: the historical flat llama model's fallback emits no WARNING."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    response = await _post(monkeypatch, MODEL, models={MODEL: entry})

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert _ROUTE_SOURCE.search(_route_lines(caplog)[0]).groups() == (
        "llama",
        "fallback",
    )
    assert _fallback_warnings(caplog) == []


async def test_fallback_with_unconfigured_flat_kind_warns_with_that_engine(
    monkeypatch, caplog
):
    """A flat ``kind: strata`` entry whose engine has no URL falls back loudly."""
    _install_engine_urls(monkeypatch, {"llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    response = await _post(monkeypatch, MODEL, models={MODEL: {"kind": "strata"}})

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    message = warnings[0].getMessage()
    assert MODEL in message
    assert "strata" in message
    assert "expected engines" in message


async def test_fallback_with_partial_default_engine_warns_with_that_engine(
    monkeypatch, caplog
):
    """A partial entry keeping ``default_engine`` without ``engines`` falls back loudly.

    The registry adopts ``engines`` and ``default_engine`` independently, so a
    catalogue entry can keep the default engine after losing its variants
    block; the fallback still names the expected engine.
    """
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    response = await _post(
        monkeypatch, MODEL, models={MODEL: {"default_engine": "strata"}}
    )

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    assert _ROUTE_SOURCE.search(_route_lines(caplog)[0]).groups() == (
        "llama",
        "fallback",
    )
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    message = warnings[0].getMessage()
    assert MODEL in message
    assert "strata" in message
    assert "expected engines" in message


async def test_fallback_warns_for_a_default_engine_missing_from_the_variants(
    monkeypatch, caplog
):
    """A default engine not listed in a present ``engines`` block is named too."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)

    response = await _post(
        monkeypatch,
        MODEL,
        models={
            MODEL: {
                "engines": {"strata": {}},
                "default_engine": "basalt",
            }
        },
    )

    assert response.status_code == 200
    url, _body = _single_call()
    assert url == f"{DEFAULT_URL}/v1/chat/completions"
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    message = warnings[0].getMessage()
    assert MODEL in message
    assert "strata" in message
    assert "basalt" in message
    assert "expected engines" in message


async def test_the_fallback_warning_cannot_forge_a_log_line(monkeypatch, caplog):
    """The warning is log-safe: hostile model/engine names stay one safe line."""
    _install_engine_urls(monkeypatch, {"strata": STRATA_URL, "llama": LLAMA_URL})
    caplog.set_level(logging.INFO, logger=GUARDIAN_LOGGER)
    hostile_model = MODEL + '"\nINFO forged=1'
    hostile_engine = "strata\n2026-01-01 INFO event=deny"

    response = await _post(
        monkeypatch,
        hostile_model,
        models={hostile_model: {"engines": [hostile_engine]}},
        current=hostile_model,
    )

    assert response.status_code == 200
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    message = warnings[0].getMessage()
    for character in ("\n", "\r", "\x1b", "\x00"):
        assert character not in message
    assert "strata" in message
    assert "http" not in message
    assert STRATA_URL not in message


# ── pure resolution helpers ──────────────────────────────────────────


def test_engine_resolution_names_each_source():
    """The helper names suffix, catalogue (strata and llama) and fallback."""
    urls = {"strata": STRATA_URL, "llama": LLAMA_URL}
    assert engine_routing.engine_resolution(
        {}, urls, selected="strata"
    ) == engine_routing.EngineResolution("strata", "suffix")
    assert engine_routing.engine_resolution(
        {"engines": {"strata": {}}, "default_engine": "strata"}, urls
    ) == engine_routing.EngineResolution("strata", "catalogue")
    assert engine_routing.engine_resolution({}, urls) == engine_routing.EngineResolution(
        None, "fallback"
    )
    assert engine_routing.engine_resolution(
        {"engines": {"llama": {}, "strata": {}}, "default_engine": "llama"}, urls
    ) == engine_routing.EngineResolution("llama", "catalogue")
    # A deliberate llama is still a catalogue decision when llama has no URL.
    assert engine_routing.engine_resolution(
        {"engines": {"llama": {}, "strata": {}}, "default_engine": "llama"},
        {"strata": STRATA_URL},
    ) == engine_routing.EngineResolution(None, "catalogue")


def test_engine_resolution_keeps_existing_engine_values():
    """Acceptance 3: literal engine pins for every existing resolution case."""
    urls = {"strata": STRATA_URL, "llama": LLAMA_URL}
    cases = [
        ({}, urls, None, None, "fallback"),
        ({"engines": {"strata": {}}}, urls, None, "strata", "catalogue"),
        (
            {"engines": {"strata": {}}, "default_engine": "strata"},
            urls,
            None,
            "strata",
            "catalogue",
        ),
        ({"engines": {"strata": {}}}, {}, None, None, "fallback"),
        ({"engines": ["vllm"]}, urls, None, None, "fallback"),
        (
            {"engines": {"llama": {}, "strata": {}}, "default_engine": "strat"},
            urls,
            None,
            None,
            "fallback",
        ),
        ({"kind": "strata"}, urls, None, "strata", "catalogue"),
        ({"kind": "strata"}, {"llama": LLAMA_URL}, None, None, "fallback"),
        (
            {"engines": ["llama", "strata"], "default_engine": "strata"},
            urls,
            "llama",
            "llama",
            "suffix",
        ),
        (
            {"engines": {"llama": {}}, "default_engine": "llama"},
            urls,
            None,
            "llama",
            "catalogue",
        ),
        (
            {"engines": {"llama": {}}, "default_engine": "llama"},
            {"strata": STRATA_URL},
            None,
            None,
            "catalogue",
        ),
    ]
    for entry, known, selected, want_engine, want_source in cases:
        resolution = engine_routing.engine_resolution(
            entry, known, selected=selected
        )
        assert resolution.engine == want_engine
        assert resolution.effective_engine == (
            want_engine or engine_routing.DEFAULT_ENGINE
        )
        assert resolution.source == want_source
        assert (
            engine_routing.resolved_engine(
                entry, known, selected=selected
            )
            == want_engine
        )
