"""Engine dispatch in Guardian's local switch path — the ``KeyError('path')`` 500.

Measured defect (production host, 2026-12-09, deployed ``0294334``): a request
that needed a switch to a Strata-engine model resolved the engine correctly,
caretaker's ``/strata/ensure`` answered **200** — and Guardian then failed
locally with ``KeyError('path')``, surfaced by the request hotpath as an
``HTTP 500 "Model switch failed"``.  The remote activation had already
succeeded; only the llama-only state mirror (launch signature, built from
llama CLI arguments) touched the strata catalogue entry, which carries no
``path``: caretaker owns that engine, and there is nothing for llama-server to
launch.

Contract pinned here:

* a successful ensure on a **non-llama engine** mirrors only the active-model
  identity: no llama args are built, no launch signature is persisted, no
  slot-0 context restore runs, and the local llama lifecycle is never started;
* when the model resolves to a non-llama engine and caretaker cannot activate
  it (no client configured, unreachable, or rejected), the request fails with
  a typed ``ModelLoadError`` naming the control surface — never with a
  ``KeyError`` and never by spawning llama for an engine-owned entry;
* the llama path is unchanged: its launch signature is still computed and
  persisted;
* ``_build_args_string`` (and the lifecycle entry points that lead to it)
  reject a pathless entry with a typed ``ModelConfigError``, so a future caller
  cannot reopen the bare ``KeyError``.

The manager here is a real ``ModelManager`` over a temporary provider document
plus caretaker's own catalog shape (``default_engine: strata`` with an
``engines.strata`` block and no ``path``); the caretaker client is an
in-memory stub.  No socket, no live service, no repository configuration.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.engine.manager import ModelConfigError, ModelLoadError
from app.gateway import caretaker_runtime as crt
from app.gateway.caretaker_client import CaretakerUnavailable
from tests.unit._strata_fixtures import LLAMA_MODEL, STRATA_MODEL, make_strata_manager


class _StubClient:
    """Injected caretaker client: records the activation and answers ``result``."""

    def __init__(self, result: dict | None = None, side_effect=None) -> None:
        self.ensure = AsyncMock(return_value=result, side_effect=side_effect)
        self.supports_fresh_load = False


@pytest.fixture(autouse=True)
def _isolate_runtime(tmp_path, monkeypatch):
    """Keep runtime-state files in the tmp dir and reset the runtime globals."""
    config_dir = tmp_path / "config"
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_ARGS_FILE", config_dir / "current_model.args"
    )
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_ENV_FILE", config_dir / "current_model.env"
    )
    monkeypatch.setattr(
        "app.engine.manager.CURRENT_MODEL_SIG_FILE", config_dir / "current_model.sig"
    )
    crt.init(model_manager=None, caretaker_client=None)
    yield
    crt.init(model_manager=None, caretaker_client=None)


def _sig_path(tmp_path: Path) -> Path:
    return tmp_path / "config" / "current_model.sig"


# ── the invariant: a pathless entry is a typed config error ───────────


def test_build_args_string_rejects_a_pathless_entry_with_a_typed_error(tmp_path):
    """Not ``KeyError('path')``: the caller gets an explanatory config error.

    The measured crash was ``config["path"]`` raising ``KeyError`` after the
    remote activation had already succeeded.  The builder is the last line of
    defence for every caller (launch writer and signature), so the type must
    survive there even if a new caller forgets the engine dispatch.
    """
    manager = make_strata_manager(tmp_path)

    with pytest.raises(ModelConfigError) as excinfo:
        manager._build_args_string({"context": 4096, "ngl": 99})

    assert "path" in str(excinfo.value)
    assert isinstance(excinfo.value, ModelLoadError)
    assert not isinstance(excinfo.value, KeyError)


async def test_local_lifecycle_refuses_a_pathless_entry_before_stopping_llama(tmp_path):
    """``switch_model`` must fail typed BEFORE it stops the running backend."""
    manager = make_strata_manager(tmp_path)
    manager._stop_server = AsyncMock()
    manager._free_gpu_memory = AsyncMock()
    manager._start_server = AsyncMock()

    with pytest.raises(ModelConfigError, match=STRATA_MODEL):
        await manager.switch_model(STRATA_MODEL, client_id="_system", force=True)

    manager._stop_server.assert_not_awaited()
    manager._start_server.assert_not_awaited()


async def test_load_refuses_a_pathless_entry(tmp_path):
    manager = make_strata_manager(tmp_path)
    manager._write_server_args = Mock()

    with pytest.raises(ModelConfigError, match=STRATA_MODEL):
        await manager.load(STRATA_MODEL)

    manager._write_server_args.assert_not_called()


def test_compute_launch_signature_is_not_applicable_without_a_llama_path(tmp_path):
    """The signature caller gates on the engine entry, so it cannot reach the
    builder for an engine-owned model at all."""
    manager = make_strata_manager(tmp_path)
    manager._build_args_string = Mock(wraps=manager._build_args_string)

    assert manager._compute_launch_signature(STRATA_MODEL, enable_vision=False) is None
    manager._build_args_string.assert_not_called()


# ── the mirror: engine dispatch in mark_loaded_by_caretaker ───────────


def test_mark_loaded_without_a_llama_launch_skips_the_launch_signature(tmp_path):
    manager = make_strata_manager(tmp_path)
    built = Mock(wraps=manager._build_args_string)
    manager._build_args_string = built

    manager.mark_loaded_by_caretaker(
        STRATA_MODEL, enable_vision=False, llama_launch=False
    )

    assert manager.current_model == STRATA_MODEL
    assert manager.is_unloaded is False
    built.assert_not_called()
    assert not _sig_path(tmp_path).exists()


def test_mark_loaded_for_llama_still_persists_the_launch_signature(tmp_path):
    """The llama path is unchanged — the signature is the drift contract."""
    manager = make_strata_manager(tmp_path)
    built = Mock(wraps=manager._build_args_string)
    manager._build_args_string = built

    manager.mark_loaded_by_caretaker(LLAMA_MODEL, enable_vision=False)

    built.assert_called_once()
    signature = json.loads(_sig_path(tmp_path).read_text())
    assert signature["model"] == LLAMA_MODEL
    assert "args_sha256" in signature


# ── the runtime: remote success never touches the llama lifecycle ─────


async def test_strata_switch_mirrors_identity_without_building_llama_args(tmp_path):
    """A successful ``/strata/ensure`` must not build llama args or start llama."""
    manager = make_strata_manager(tmp_path)
    built = Mock(wraps=manager._build_args_string)
    manager._build_args_string = built
    local_switch = AsyncMock()
    local_load = AsyncMock()
    manager.switch_model = local_switch
    manager.load = local_load
    client = _StubClient(
        result={
            "engine": "strata",
            "up": True,
            "ok": True,
            "already_running": True,
            "model": STRATA_MODEL,
        }
    )
    crt.init(model_manager=manager, caretaker_client=client)
    local_fallback = AsyncMock()

    result = await crt.ensure_backend(
        model=STRATA_MODEL, engine="strata", local_fallback=local_fallback
    )

    assert result == "remote"
    client.ensure.assert_awaited_once()
    assert client.ensure.await_args.kwargs["engine"] == "strata"
    # The remote activation is the authority; Guardian mints no local launch.
    built.assert_not_called()
    local_switch.assert_not_awaited()
    local_load.assert_not_awaited()
    local_fallback.assert_not_awaited()
    assert not _sig_path(tmp_path).exists()
    assert manager.current_model == STRATA_MODEL


async def test_strata_switch_without_a_caretaker_is_a_typed_refusal(tmp_path):
    """No caretaker → no local lifecycle for another engine: typed, no spawn."""
    manager = make_strata_manager(tmp_path)
    manager.switch_model = AsyncMock()
    manager.load = AsyncMock()
    crt.init(model_manager=manager, caretaker_client=None)
    local_fallback = AsyncMock()

    with pytest.raises(ModelLoadError, match="no local lifecycle") as excinfo:
        await crt.ensure_backend(
            model=STRATA_MODEL, engine="strata", local_fallback=local_fallback
        )

    assert "/strata/ensure" in str(excinfo.value)
    local_fallback.assert_not_awaited()
    manager.switch_model.assert_not_awaited()
    manager.load.assert_not_awaited()


async def test_strata_switch_with_an_unreachable_caretaker_is_a_typed_refusal(tmp_path):
    """Unreachable/rejected caretaker → typed error naming the route, no spawn."""
    for status in (None, 409):
        manager = make_strata_manager(tmp_path)
        manager.switch_model = AsyncMock()
        manager.load = AsyncMock()
        # The transport-failure branch would probe the local llama backend; a
        # real probe must never run for an engine-owned model (nor in a test).
        manager.backend_health_ok = AsyncMock(return_value=False)
        manager.backend_serves_model = AsyncMock(return_value=False)
        manager._config_drifted = Mock(return_value=False)
        client = _StubClient(
            side_effect=CaretakerUnavailable(
                "http://caretaker.test:11441", status_code=status
            )
        )
        crt.init(model_manager=manager, caretaker_client=client)
        local_fallback = AsyncMock()

        with pytest.raises(ModelLoadError) as excinfo:
            await crt.ensure_backend(
                model=STRATA_MODEL, engine="strata", local_fallback=local_fallback
            )

        message = str(excinfo.value)
        assert "/strata/ensure" in message
        if status is not None:
            assert str(status) in message
        assert "no local lifecycle" in message
        local_fallback.assert_not_awaited()
        manager.switch_model.assert_not_awaited()
        manager.load.assert_not_awaited()


async def test_llama_switch_still_builds_args_and_persists_the_signature(tmp_path):
    """The llama path is unchanged: the mirror fingerprints the llama launch."""
    manager = make_strata_manager(tmp_path)
    built = Mock(wraps=manager._build_args_string)
    manager._build_args_string = built
    client = _StubClient(result={"ok": True, "loaded_model": LLAMA_MODEL})
    crt.init(model_manager=manager, caretaker_client=client)
    local_fallback = AsyncMock()

    result = await crt.ensure_backend(
        model=LLAMA_MODEL, engine=None, local_fallback=local_fallback
    )

    assert result == "remote"
    built.assert_called_once()
    signature = json.loads(_sig_path(tmp_path).read_text())
    assert signature["model"] == LLAMA_MODEL
    local_fallback.assert_not_awaited()
