"""Issue #223 — stale auto-saved slot state must never cancel a task.

A saved sequence state describes the model's layer layout.  Replacing a GGUF
shard invalidates it, and llama-server answers the restore with
``Unable to restore slot: No available slot state`` and cancels the task.
These tests pin the guard in ``ModelManager._save_context`` /
``ModelManager._load_context``:

1. a saved state whose recorded fingerprint predates a changed model shard is
   NOT restored (no ``/slots/0?action=restore`` call, warning logged);
2. a fresh state (fingerprint matches) IS restored as before;
3. the remote-ensure recovery path (``restore_current_context``) is guarded
   the same way;
4. identity requires the sidecar: a sidecar-less state (or one with a
   null/missing fingerprint) is skipped; a missing state file skips the
   restore POST entirely (info log, no exception); configured model files
   that are missing/unstat-able skip the restore even without a sidecar,
   while a model with no configured files keeps the non-blocking path (skip
   only when a sidecar exists); an HTTP restore failure is still tolerated
   by the hotpath callers.
5. unsafe slot names (empty, dot segments, separators, NUL/control chars,
   or a symlink escaping the slots directory) never build a filesystem path,
   never read the sidecar and never POST save/restore.
6. permission/IO errors while checking the state or reading the sidecar skip
   the restore (warning, no POST, no exception).
7. the sidecar records the model fingerprint captured when llama-server was
   activated, not a fresh disk hash at save time; without a captured loaded
   fingerprint no sidecar is written (leaving the state sidecar-less).
8. only an actual launch captures a loaded fingerprint; startup_check and
   startup adoption of an already-running backend leave it unset, and a
   caretaker ensure only captures on fresh_load=true (a non-fresh ensure
   for the same model retains its capture; a different model clears it).
9. a partial model-file identity (any configured shard unstat-able) is
   treated as no identity, never as a hash of the remaining files.
10. a shard total beyond MAX_MODEL_SHARDS is refused (no fingerprint).

Every test uses a tmp slots directory and a fake HTTP client; the live
``/home/flip/llama_slots`` directory is never touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.gateway import caretaker_runtime as crt
from tests.conftest import SAMPLE_MODELS_YAML
from tests.unit.test_manager import _make_manager

BASE_TS = 1_700_000_000
MODEL = "GLM-4.7-Flash"
TARGET = "Qwen3-30B-A3B"


@pytest.fixture(autouse=True)
def _isolate_runtime_state_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep the tmp ModelManager away from the real repo runtime-state files."""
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


@pytest.fixture
def slots_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the manager's slots at a tmp directory, never the live one."""
    slots = tmp_path / "llama_slots"
    slots.mkdir()
    monkeypatch.setattr("app.engine.manager.LLAMA_SLOTS_DIR", slots)
    return slots


class _FakeLlamaClient:
    """Minimal stand-in for ``guarded_async_client`` talking to llama-server."""

    def __init__(
        self,
        slots_dir: Path,
        *,
        create_state_on_save: bool = True,
        restore_status: int = 200,
    ):
        self.slots_dir = slots_dir
        self.create_state_on_save = create_state_on_save
        self.restore_status = restore_status
        self.save_filenames: list[str] = []
        self.restore_filenames: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url: str, json: dict | None = None, timeout: float | None = None):
        filename = (json or {}).get("filename", "")
        if "action=save" in url:
            self.save_filenames.append(filename)
            if self.create_state_on_save:
                (self.slots_dir / filename).write_bytes(b"saved-slot-state")
            return SimpleNamespace(status_code=200)
        if "action=restore" in url:
            self.restore_filenames.append(filename)
            return SimpleNamespace(status_code=self.restore_status)
        raise AssertionError(f"unexpected llama-server POST {url}")


class _StubCaretakerClient:
    supports_fresh_load = True

    def __init__(self, fresh_load: bool, model: str = MODEL):
        self._result = {
            "ok": True,
            "loaded_model": model,
            "vision_enabled": False,
            "fresh_load": fresh_load,
        }

    async def ensure(self, model, **kwargs):
        return self._result


def _wire(monkeypatch: pytest.MonkeyPatch, client: _FakeLlamaClient) -> None:
    monkeypatch.setattr(
        "app.engine.manager.guarded_async_client", lambda **kwargs: client
    )


def _attach_shards(
    tmp_path: Path, mgr, model_name: str = MODEL, *, capture: bool = True
) -> tuple[Path, Path]:
    """Give a model two fake GGUF shards in llama.cpp's multi-part form.

    By default this simulates the activation-time capture; pass
    ``capture=False`` to model files that exist on disk but were never loaded.
    """
    model_dir = tmp_path / "models"
    model_dir.mkdir(exist_ok=True)
    stem = model_name.replace(".", "_")
    shard1 = model_dir / f"{stem}-00001-of-00002.gguf"
    shard2 = model_dir / f"{stem}-00002-of-00002.gguf"
    shard1.write_bytes(b"shard-one")
    shard2.write_bytes(b"shard-two")
    os.utime(shard1, (BASE_TS, BASE_TS))
    os.utime(shard2, (BASE_TS + 1, BASE_TS + 1))
    mgr.models[model_name]["path"] = str(shard1)
    if capture:
        mgr._capture_loaded_model_fingerprint(model_name)
    return shard1, shard2


def _replace_shard(shard: Path) -> None:
    shard.write_bytes(b"replacement-shard-contents")
    os.utime(shard, (BASE_TS + 500, BASE_TS + 500))


def test_stale_shard_fingerprint_is_not_restored(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    mgr = _make_manager(tmp_path)
    _, shard2 = _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    meta_path = slots_dir / f"auto_save_{MODEL}.meta.json"
    assert meta_path.exists()
    assert client.save_filenames == [f"auto_save_{MODEL}"]
    assert (slots_dir / f"auto_save_{MODEL}").exists()

    # The second shard is replaced after the state was saved.
    _replace_shard(shard2)

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "stale slot state" in caplog.text
    assert f"auto_save_{MODEL}" in caplog.text
    assert "model files changed since the state was saved" in caplog.text
    # The stale file is left in place (non-destructive); the next save
    # refreshes both it and its sidecar.
    assert (slots_dir / f"auto_save_{MODEL}").exists()


def test_fresh_state_with_matching_fingerprint_is_restored(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == [f"auto_save_{MODEL}"]


def test_recovery_path_skips_stale_state(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """``restore_current_context`` (remote-ensure recovery, ~1131) is guarded."""
    mgr = _make_manager(tmp_path)
    _, shard2 = _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    _replace_shard(shard2)
    mgr.current_model = MODEL
    mgr.is_unloaded = False

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr.restore_current_context())

    assert client.restore_filenames == []
    assert "stale slot state" in caplog.text


def test_recovery_path_restores_fresh_state(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    mgr.current_model = MODEL
    mgr.is_unloaded = False
    asyncio.run(mgr.restore_current_context())

    assert client.restore_filenames == [f"auto_save_{MODEL}"]


def test_switch_model_skips_restore_of_stale_target_state(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The local ``switch_model`` restore path is guarded the same way."""
    mgr = _make_manager(tmp_path)
    shard1, shard2 = _attach_shards(tmp_path, mgr, TARGET)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    # Save a state for the target model, then replace its second shard.
    mgr.current_model = TARGET
    asyncio.run(mgr._save_context(f"auto_save_{TARGET}"))
    _replace_shard(shard2)
    mgr.current_model = MODEL

    with (
        patch.object(mgr, "_save_context", new_callable=AsyncMock),
        patch.object(mgr, "_stop_server", new_callable=AsyncMock),
        patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
        patch.object(mgr, "_start_server", new_callable=AsyncMock),
        patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
        patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
    ):
        with caplog.at_level(logging.WARNING, logger="model-manager"):
            asyncio.run(mgr.switch_model(TARGET, client_id="admin", force=True))

    assert client.restore_filenames == []
    assert "stale slot state" in caplog.text
    # Loading the target recaptures its loaded fingerprint (the new shard),
    # even though the old sidecar made the restore skip.
    current_fp, _ = mgr._model_files_fingerprint(TARGET)
    assert mgr._loaded_model_fingerprint is not None
    assert mgr._loaded_model_fingerprint["fingerprint"] == current_fp


def test_switch_model_restores_fresh_target_state(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Mirror of the stale-target case: a matching fingerprint IS restored."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, TARGET)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    # Save a fresh state for the target model; no model file changes after.
    mgr.current_model = TARGET
    asyncio.run(mgr._save_context(f"auto_save_{TARGET}"))
    mgr.current_model = MODEL

    with (
        patch.object(mgr, "_save_context", new_callable=AsyncMock),
        patch.object(mgr, "_stop_server", new_callable=AsyncMock),
        patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
        patch.object(mgr, "_start_server", new_callable=AsyncMock),
        patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
        patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
    ):
        asyncio.run(mgr.switch_model(TARGET, client_id="admin", force=True))

    assert client.restore_filenames == [f"auto_save_{TARGET}"]


def test_switch_model_captures_loaded_fingerprint_on_launch(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """A normal launch captures the loaded model fingerprint."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    assert mgr._loaded_model_fingerprint is None
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    with (
        patch.object(mgr, "_save_context", new_callable=AsyncMock),
        patch.object(mgr, "_stop_server", new_callable=AsyncMock),
        patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
        patch.object(mgr, "_start_server", new_callable=AsyncMock),
        patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
        patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
    ):
        asyncio.run(mgr.switch_model(TARGET, client_id="admin", force=True))

    fp, files = mgr._model_files_fingerprint(TARGET)
    assert fp is not None
    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    assert captured["model"] == TARGET
    assert captured["fingerprint"] == fp
    assert captured["files"] == files
    assert captured["layout"]["fingerprint"]


def test_load_captures_loaded_fingerprint_on_launch(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """The local load() launch captures the loaded model fingerprint."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=False)
    assert mgr._loaded_model_fingerprint is None
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/GLM-4.7-Flash.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False

    with (
        patch.object(mgr, "_stop_server", new_callable=AsyncMock),
        patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
        patch.object(mgr, "_start_server", new_callable=AsyncMock),
        patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
    ):
        asyncio.run(mgr.load(MODEL))

    fp, files = mgr._model_files_fingerprint(MODEL)
    assert fp is not None
    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    assert captured["model"] == MODEL
    assert captured["fingerprint"] == fp
    assert captured["files"] == files
    assert captured["layout"]["fingerprint"]


def test_mark_loaded_by_caretaker_fresh_load_true_captures(
    tmp_path: Path, slots_dir: Path
):
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/GLM-4.7-Flash.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False

    mgr.mark_loaded_by_caretaker(
        MODEL, enable_vision=False, llama_launch=True, fresh_load=True
    )

    fp, files = mgr._model_files_fingerprint(MODEL)
    assert fp is not None
    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    assert captured["model"] == MODEL
    assert captured["fingerprint"] == fp
    assert captured["files"] == files
    assert captured["layout"]["fingerprint"]


def test_mark_loaded_by_caretaker_fresh_load_false_retains_same_model_capture(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A repeat/active ensure for the same model keeps its launch capture."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=True)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/GLM-4.7-Flash.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    loaded_before = mgr._loaded_model_fingerprint
    assert mgr._loaded_model_fingerprint is not None
    fp, files = mgr._model_files_fingerprint(MODEL)
    assert loaded_before is not None
    assert loaded_before["model"] == MODEL
    assert loaded_before["fingerprint"] == fp
    assert loaded_before["files"] == files
    assert loaded_before["layout"]["fingerprint"]

    mgr.mark_loaded_by_caretaker(
        MODEL, enable_vision=False, llama_launch=True, fresh_load=False
    )
    assert mgr._loaded_model_fingerprint == loaded_before

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert (slots_dir / f"auto_save_{MODEL}").exists()
    meta_path = slots_dir / f"auto_save_{MODEL}.meta.json"
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["fingerprint"] == fp
    assert meta["files"] == files
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == [f"auto_save_{MODEL}"]
    assert "stale slot state" not in caplog.text


def test_mark_loaded_by_caretaker_default_fresh_load_does_not_capture(
    tmp_path: Path, slots_dir: Path
):
    """The fresh_load default is the safe False: omitting it never captures."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/GLM-4.7-Flash.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    assert mgr._loaded_model_fingerprint is None

    mgr.mark_loaded_by_caretaker(MODEL, enable_vision=False, llama_launch=True)

    assert mgr._loaded_model_fingerprint is None


def test_mark_loaded_by_caretaker_fresh_load_false_clears_other_model_capture(
    tmp_path: Path, slots_dir: Path
):
    """A non-fresh confirmation for a DIFFERENT model clears the old capture."""
    mgr = _make_manager(tmp_path)
    shard_a1, _ = _attach_shards(tmp_path, mgr, MODEL, capture=True)
    shard_b1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace(
        "/models/GLM-4.7-Flash.gguf", str(shard_a1)
    ).replace("/models/Qwen3-30B.gguf", str(shard_b1))
    mgr.config_path.write_text(custom_yaml)
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    assert mgr._loaded_model_fingerprint is not None
    assert mgr._loaded_model_fingerprint["model"] == MODEL

    mgr.mark_loaded_by_caretaker(
        TARGET, enable_vision=False, llama_launch=True, fresh_load=False
    )

    assert mgr._loaded_model_fingerprint is None


def test_mark_loaded_by_caretaker_non_llama_clears_capture(
    tmp_path: Path, slots_dir: Path
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr, capture=True)
    assert mgr._loaded_model_fingerprint is not None

    mgr.mark_loaded_by_caretaker(MODEL, enable_vision=False, llama_launch=False)

    assert mgr._loaded_model_fingerprint is None


@pytest.mark.parametrize("fresh_load", [False, True])
def test_caretaker_ensure_fresh_load_controls_loaded_fingerprint(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    fresh_load: bool,
):
    """The /ensure response's fresh_load flag gates the fingerprint capture."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/GLM-4.7-Flash.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False

    crt.init(model_manager=mgr, caretaker_client=_StubCaretakerClient(fresh_load))
    try:
        result = asyncio.run(
            crt.ensure_backend(
                model=MODEL, local_fallback=AsyncMock(), pre_switch_save=False
            )
        )
    finally:
        crt.init(model_manager=None, caretaker_client=None)
        crt._ever_reached_caretaker = False
    assert result == "remote"

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    meta_path = slots_dir / f"auto_save_{MODEL}.meta.json"
    if fresh_load:
        fp, files = mgr._model_files_fingerprint(MODEL)
        captured = mgr._loaded_model_fingerprint
        assert captured is not None
        assert captured["model"] == MODEL
        assert captured["fingerprint"] == fp
        assert captured["files"] == files
        assert captured["layout"]["fingerprint"]
        assert meta_path.exists()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["fingerprint"] == fp
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
        assert client.restore_filenames == [f"auto_save_{MODEL}"]
    else:
        assert mgr._loaded_model_fingerprint is None
        assert not meta_path.exists()
        with caplog.at_level(logging.WARNING, logger="model-manager"):
            asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
        assert client.restore_filenames == []
        assert "no metadata for saved state" in caplog.text


def test_caretaker_repeat_ensure_same_model_retains_capture_and_restores(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """A repeat /ensure (fresh_load false) for the same model keeps the
    launch capture: save writes the sidecar and restore with matching files
    still works."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=True)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/GLM-4.7-Flash.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    loaded_before = mgr._loaded_model_fingerprint
    assert loaded_before is not None

    crt.init(model_manager=mgr, caretaker_client=_StubCaretakerClient(False))
    try:
        result = asyncio.run(
            crt.ensure_backend(
                model=MODEL, local_fallback=AsyncMock(), pre_switch_save=False
            )
        )
    finally:
        crt.init(model_manager=None, caretaker_client=None)
        crt._ever_reached_caretaker = False
    assert result == "remote"
    assert mgr._loaded_model_fingerprint == loaded_before

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert (slots_dir / f"auto_save_{MODEL}.meta.json").exists()
    asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == [f"auto_save_{MODEL}"]


def test_caretaker_ensure_other_model_clears_capture(
    tmp_path: Path, slots_dir: Path
):
    """A non-fresh ensure for a different model clears the old model's capture."""
    mgr = _make_manager(tmp_path)
    shard_a1, _ = _attach_shards(tmp_path, mgr, MODEL, capture=True)
    shard_b1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace(
        "/models/GLM-4.7-Flash.gguf", str(shard_a1)
    ).replace("/models/Qwen3-30B.gguf", str(shard_b1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    assert mgr._loaded_model_fingerprint is not None
    assert mgr._loaded_model_fingerprint["model"] == MODEL

    crt.init(
        model_manager=mgr,
        caretaker_client=_StubCaretakerClient(False, model=TARGET),
    )
    try:
        result = asyncio.run(
            crt.ensure_backend(
                model=TARGET, local_fallback=AsyncMock(), pre_switch_save=False
            )
        )
    finally:
        crt.init(model_manager=None, caretaker_client=None)
        crt._ever_reached_caretaker = False
    assert result == "remote"
    assert mgr._loaded_model_fingerprint is None


def test_startup_check_does_not_capture_running_backend_fingerprint(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """startup_check observes an already-running server; after a shard was
    replaced on disk it must not capture the new disk hash."""
    mgr = _make_manager(tmp_path)
    shard1, shard2 = _attach_shards(tmp_path, mgr)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/GLM-4.7-Flash.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    mgr._write_persisted_signature(
        mgr._compute_launch_signature(MODEL, enable_vision=False)
    )
    assert mgr._loaded_model_fingerprint is not None
    _replace_shard(shard2)

    with (
        patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
        patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
    ):
        asyncio.run(mgr.startup_check())

    mock_switch.assert_not_called()
    assert mgr._loaded_model_fingerprint is None

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert not (slots_dir / f"auto_save_{MODEL}.meta.json").exists()
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


def test_startup_adopt_does_not_capture_running_backend_fingerprint(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Adopting a live backend is not a launch: do not capture its files."""
    mgr = _make_manager(tmp_path)
    shard1, shard2 = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    mgr._loaded_model_fingerprint = {
        "model": TARGET,
        "fingerprint": "old-capture",
        "files": [],
    }
    _replace_shard(shard2)

    with (
        patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, side_effect=[False, True]),
        patch.object(mgr, "_get_backend_model_path", return_value=str(shard1)),
        patch.object(mgr, "_backend_has_mmproj", return_value=False),
        patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
    ):
        asyncio.run(mgr.startup_check())

    assert mgr.current_model == TARGET
    mock_switch.assert_not_called()
    assert mgr._loaded_model_fingerprint is None

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{TARGET}"))
    assert not (slots_dir / f"auto_save_{TARGET}.meta.json").exists()
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{TARGET}"))
    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses mode bits")
def test_unreadable_slots_dir_skips_restore_with_warning(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps({"version": 1, "model": MODEL, "fingerprint": "x"}),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    os.chmod(slots_dir, 0)
    try:
        with caplog.at_level(logging.WARNING, logger="model-manager"):
            asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    finally:
        os.chmod(slots_dir, 0o700)

    assert client.restore_filenames == []
    assert "Cannot check auto-save slot state" in caplog.text
    assert "skipping restore" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses mode bits")
def test_unreadable_sidecar_skips_restore_with_warning(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    meta_path = slots_dir / f"auto_save_{MODEL}.meta.json"
    assert meta_path.exists()

    os.chmod(meta_path, 0)
    try:
        with caplog.at_level(logging.WARNING, logger="model-manager"):
            asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    finally:
        os.chmod(meta_path, 0o600)

    assert client.restore_filenames == []
    assert "saved state metadata is unreadable" in caplog.text


def test_sidecar_less_state_older_than_model_is_skipped(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A pre-existing auto_save_* file without a sidecar has no identity."""
    mgr = _make_manager(tmp_path)
    _, shard2 = _attach_shards(tmp_path, mgr)
    state_path = slots_dir / f"auto_save_{MODEL}"
    state_path.write_bytes(b"old-slot-state")
    os.utime(state_path, (BASE_TS - 100, BASE_TS - 100))
    assert not (slots_dir / f"auto_save_{MODEL}.meta.json").exists()
    # The model shard is newer than the saved state (the incident's shape).
    assert shard2.stat().st_mtime_ns > state_path.stat().st_mtime_ns

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


def test_sidecar_less_state_newer_than_model_is_still_skipped(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """mtime is not identity: a sidecar-less state is skipped even when its
    mtime is newer than the model files (e.g. a preserved-timestamp rollback)."""
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    state_path = slots_dir / f"auto_save_{MODEL}"
    state_path.write_bytes(b"fresh-slot-state")
    os.utime(state_path, (BASE_TS + 1000, BASE_TS + 1000))

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


def test_null_fingerprint_sidecar_is_not_treated_as_fresh(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A sidecar without a fingerprint carries no identity and must not count
    as fresh, even when the state file exists."""
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    state_path = slots_dir / f"auto_save_{MODEL}"
    state_path.write_bytes(b"saved-slot-state")
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps({"version": 1, "model": MODEL, "fingerprint": None}),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "saved state has no fingerprint" in caplog.text


def test_save_without_stattable_model_files_writes_no_sidecar(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """No fingerprint can be built: no sidecar is written (and a stale one is
    removed); because the config names an absent model file, restore is
    skipped rather than attempted."""
    mgr = _make_manager(tmp_path)
    # _make_manager's GLM path points at /models/... which does not exist.
    assert not Path(mgr.models[MODEL]["path"]).exists()
    meta_path = slots_dir / f"auto_save_{MODEL}.meta.json"
    meta_path.write_text('{"version": 1, "fingerprint": "old"}', encoding="utf-8")

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))

    assert (slots_dir / f"auto_save_{MODEL}").exists()
    assert not meta_path.exists()
    assert "Auto-save state metadata not written" in caplog.text

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "configured model file missing" in caplog.text


def test_sidecar_records_loaded_fingerprint_not_disk_hash_at_save_time(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A shard replaced on disk while the server runs must not make the
    old-layout state look current: the sidecar records the loaded snapshot."""
    mgr = _make_manager(tmp_path)
    _, shard2 = _attach_shards(tmp_path, mgr)
    loaded_fp, loaded_files = mgr._model_files_fingerprint(MODEL)
    assert mgr._loaded_model_fingerprint is not None
    assert mgr._loaded_model_fingerprint["fingerprint"] == loaded_fp
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    _replace_shard(shard2)
    disk_fp_after, _ = mgr._model_files_fingerprint(MODEL)
    assert disk_fp_after != loaded_fp

    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    meta = json.loads(
        (slots_dir / f"auto_save_{MODEL}.meta.json").read_text(encoding="utf-8")
    )
    assert meta["fingerprint"] == loaded_fp
    assert meta["files"] == loaded_files
    assert meta["fingerprint"] != disk_fp_after

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "model files changed since the state was saved" in caplog.text


def test_save_without_captured_loaded_fingerprint_writes_no_sidecar(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Files exist on disk but the model was never activated: do not re-hash
    the disk at save time; leave the state sidecar-less so restore skips it."""
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr, capture=False)
    assert mgr._loaded_model_fingerprint is None
    meta_path = slots_dir / f"auto_save_{MODEL}.meta.json"
    meta_path.write_text(
        json.dumps({"version": 1, "model": MODEL, "fingerprint": "pre-existing"}),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))

    assert (slots_dir / f"auto_save_{MODEL}").exists()
    assert not meta_path.exists()
    assert "no captured loaded fingerprint" in caplog.text

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


def test_partial_model_file_identity_is_none_and_writes_no_sidecar(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """One unstat-able shard makes the whole identity incomplete: never hash
    the remaining subset, and save no sidecar."""
    mgr = _make_manager(tmp_path)
    _, shard2 = _attach_shards(tmp_path, mgr, capture=False)
    shard2.unlink()  # shard 1 is stat-able, shard 2 is not

    assert mgr._model_files_fingerprint(MODEL) == (None, [])
    mgr._capture_loaded_model_fingerprint(MODEL)
    assert mgr._loaded_model_fingerprint is None

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert (slots_dir / f"auto_save_{MODEL}").exists()
    assert not (slots_dir / f"auto_save_{MODEL}.meta.json").exists()

    # With the shard back and no sidecar, restore skips on no metadata.
    shard2.write_bytes(b"shard-two")
    os.utime(shard2, (BASE_TS + 1, BASE_TS + 1))
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


def test_partial_unstatable_shard_with_sidecar_skips_restore(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """If a shard becomes unstat-able after a recorded sidecar, the current
    identity is None and the restore is skipped (never restored past it)."""
    mgr = _make_manager(tmp_path)
    _, shard2 = _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert (slots_dir / f"auto_save_{MODEL}.meta.json").exists()

    shard2.unlink()
    assert mgr._model_files_fingerprint(MODEL) == (None, [])
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "configured model file missing" in caplog.text


def test_huge_shard_total_is_refused(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """An absurd -of- total is refused instead of expanding a huge path list."""
    mgr = _make_manager(tmp_path)
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    huge = model_dir / "Model-00001-of-999999999.gguf"
    huge.write_bytes(b"shard")
    mgr.models[MODEL]["path"] = str(huge)

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        assert mgr._model_files_fingerprint(MODEL) == (None, [])
    assert "Refusing model shard expansion" in caplog.text
    mgr._capture_loaded_model_fingerprint(MODEL)
    assert mgr._loaded_model_fingerprint is None


def test_many_part_shard_total_within_bound_expands(tmp_path: Path, slots_dir: Path):
    """A large-but-real MoE split (160 parts) is within MAX_MODEL_SHARDS (512)."""
    mgr = _make_manager(tmp_path)
    path = tmp_path / "Model-00001-of-00160.gguf"
    expanded = mgr._expand_model_shards(path)
    assert expanded is not None
    assert len(expanded) == 160
    assert expanded[0].name == "Model-00001-of-00160.gguf"
    assert expanded[-1].name == "Model-00160-of-00160.gguf"


def test_sidecar_with_unverifiable_model_files_is_skipped(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A recorded sidecar must still be skipped when the configured model
    files cannot be stat-ed (absent file, mount difference): do not restore
    past a recorded identity."""
    mgr = _make_manager(tmp_path)
    # _make_manager's GLM path points at /models/... which does not exist.
    assert not Path(mgr.models[MODEL]["path"]).exists()
    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps(
            {
                "version": 1,
                "model": MODEL,
                "fingerprint": "recorded-for-a-changed-model-layout",
                "files": [
                    {
                        "path": str(mgr.models[MODEL]["path"]),
                        "size": 1,
                        "mtime_ns": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "configured model file missing" in caplog.text


def test_no_sidecar_with_absent_configured_model_file_skips_restore(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Config names a model file that is absent: skip restore even without a
    sidecar, because the identity cannot be verified."""
    mgr = _make_manager(tmp_path)
    assert not Path(mgr.models[MODEL]["path"]).exists()
    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    assert not (slots_dir / f"auto_save_{MODEL}.meta.json").exists()

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "configured model file missing" in caplog.text


def test_no_configured_model_files_without_sidecar_restores(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """When no model files are configured at all, keep the non-blocking path."""
    mgr = _make_manager(tmp_path)
    mgr.models[MODEL] = {"context": 4096}
    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == [f"auto_save_{MODEL}"]
    assert "configured model file missing" not in caplog.text


def test_no_configured_model_files_with_sidecar_skips_restore(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """No configured files + a recorded sidecar keeps the old skip reason."""
    mgr = _make_manager(tmp_path)
    mgr.models[MODEL] = {"context": 4096}
    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps({"version": 1, "model": MODEL, "fingerprint": "recorded"}),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "model files cannot be verified" in caplog.text


def test_missing_state_file_skips_restore_without_http_call(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """No state file: no restore POST at all, info log, no exception."""
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    assert not (slots_dir / f"auto_save_{MODEL}").exists()
    assert not (slots_dir / f"auto_save_{MODEL}.meta.json").exists()

    client = _FakeLlamaClient(slots_dir, restore_status=400)
    _wire(monkeypatch, client)

    with caplog.at_level(logging.INFO, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "No auto-save slot state found" in caplog.text
    assert "stale slot state" not in caplog.text
    assert "Restore failed" not in caplog.text

    # The recovery path skips identically (no POST, no exception).
    mgr.current_model = MODEL
    mgr.is_unloaded = False
    with caplog.at_level(logging.INFO, logger="model-manager"):
        asyncio.run(mgr.restore_current_context())
    assert client.restore_filenames == []
    assert "Context restore failed" not in caplog.text


def test_restore_http_failure_is_tolerated_by_recovery_path(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A restore failure from llama-server still never blocks the hotpath."""
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    save_client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, save_client)
    asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert (slots_dir / f"auto_save_{MODEL}").exists()

    client = _FakeLlamaClient(slots_dir, restore_status=400)
    _wire(monkeypatch, client)
    with pytest.raises(Exception, match="Restore failed"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == [f"auto_save_{MODEL}"]

    mgr.current_model = MODEL
    mgr.is_unloaded = False
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr.restore_current_context())
    assert client.restore_filenames == [f"auto_save_{MODEL}", f"auto_save_{MODEL}"]
    assert "Context restore failed" in caplog.text


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        ".",
        "..",
        "auto_save_../../etc/passwd",
        "auto_save_/../../etc/passwd",
        "auto_save_a/b",
        "auto_save_a\\b",
        "auto_save_a\x00b",
        "auto_save_a\nb",
        "auto_save_a\x7fb",
    ],
)
def test_unsafe_slot_filename_builds_no_path(tmp_path: Path, slots_dir: Path, bad_name: str):
    mgr = _make_manager(tmp_path)
    assert mgr._auto_save_state_path(bad_name) is None
    assert mgr._auto_save_meta_path(bad_name) is None
    assert mgr._auto_save_meta_tmp_path(bad_name) is None


def test_unsafe_filename_sends_no_http_and_reads_no_sidecar(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    bad_name = "auto_save_/../../etc/passwd"
    # A file the unguarded raw join could have reached from the slots dir.
    escape_target = tmp_path / "etc" / "passwd"
    escape_target.parent.mkdir(parents=True)
    escape_target.write_bytes(b"untouched")

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(bad_name))
        asyncio.run(mgr._save_context(bad_name))
        mgr._write_auto_save_meta(bad_name)
        stale, reason = mgr._auto_save_is_stale(bad_name)

    assert stale is True
    assert reason == "unsafe slot filename"
    assert client.restore_filenames == []
    assert client.save_filenames == []
    assert "Refusing auto-restore for unsafe slot filename" in caplog.text
    assert "Refusing auto-save for unsafe slot filename" in caplog.text
    assert "Refusing auto-save state metadata for unsafe slot filename" in caplog.text
    assert escape_target.read_bytes() == b"untouched"


def test_symlinked_state_escaping_slots_is_rejected(
    tmp_path: Path, slots_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    outside = tmp_path / "outside_state"
    outside.write_bytes(b"outside")
    (slots_dir / f"auto_save_{MODEL}").symlink_to(outside)

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "Refusing auto-restore for unsafe slot filename" in caplog.text
    assert outside.read_bytes() == b"outside"
