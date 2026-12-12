"""The recovery's health probe must speak for the engine that actually failed.

Measured 2026-12-12 05:18:40 (guardian#218): four requests routed to a down strata engine
produced zero `/strata/ensure` calls, because the recovery asked *llama* whether it was
healthy, got 200, and returned before ensuring anything.
"""

from __future__ import annotations

import pytest

from app.local_inference import models as models_mod


class TestWhichEngineTheProbeCovers:
    @pytest.mark.parametrize("engine", [None, "llama"])
    def test_llama_and_the_historical_default_keep_the_probe(self, engine):
        assert models_mod._recovery_probe_covers(engine) is True

    @pytest.mark.parametrize("engine", ["strata", "basalt", "newengine"])
    def test_every_other_engine_is_not_covered(self, engine):
        """A 200 from llama says nothing about an engine on another port."""
        assert models_mod._recovery_probe_covers(engine) is False


class TestTheShortCircuitIsSkippedForAnotherEngine:
    @pytest.fixture(autouse=True)
    def _reset(self):
        # Save and restore rather than resetting to None: other modules initialise this
        # global, and clobbering it silently breaks unrelated tests in a full run.
        original = models_mod._model_manager
        models_mod._model_manager = _FakeManager()
        try:
            yield
        finally:
            models_mod._model_manager = original

    @pytest.mark.anyio
    async def test_a_healthy_llama_does_not_cancel_another_engines_ensure(self, monkeypatch):
        """The exact 05:18:40 sequence: llama up, strata down, request routed to strata."""
        ensured: list[dict] = []

        async def _ensure_backend(**kwargs):
            ensured.append(kwargs)
            return {"ok": True}

        monkeypatch.setattr(
            models_mod._caretaker_runtime, "ensure_backend", _ensure_backend
        )

        await models_mod.reload_backend_after_connect_error(
            "chat/completions", ConnectionError("All connection attempts failed"), engine="strata"
        )

        assert ensured, "the ensure must run even though llama answered 200"
        assert ensured[0]["engine"] == "strata"

    @pytest.mark.anyio
    async def test_a_healthy_llama_still_short_circuits_for_llama(self, monkeypatch):
        ensured: list[dict] = []

        async def _ensure_backend(**kwargs):
            ensured.append(kwargs)
            return {"ok": True}

        monkeypatch.setattr(
            models_mod._caretaker_runtime, "ensure_backend", _ensure_backend
        )

        await models_mod.reload_backend_after_connect_error(
            "chat/completions", ConnectionError("refused"), engine="llama"
        )

        assert ensured == [], "the optimistic path is still an optimisation for llama"


class _FakeManager:
    """Only what the recovery touches before the short-circuit."""

    def __init__(self) -> None:
        self.is_unloaded = False

    async def get_current_model(self):
        return "qwen4-35b-a3b"

    def resolve_reload_target(self, requested_model):
        return requested_model or "qwen4-35b-a3b"

    async def backend_health_ok(self) -> bool:
        return True  # llama-server is up, which is the whole trap

    def load(self, model):
        raise AssertionError("the local fallback must not run when caretaker answers")
