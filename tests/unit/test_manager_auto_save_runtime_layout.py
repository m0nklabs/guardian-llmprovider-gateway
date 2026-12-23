"""Issue #250 — auto-save context fingerprint must cover the runtime layout.

The saved llama-server sequence state depends not only on the GGUF files but
also on the effective runtime launch identity: the launch args string the
manager builds (``-c`` context, ``-ctk``/``-ctv`` KV quant, ``-ngl``, tensor
split, mmproj, draft model settings, ``extra_args``) plus the llama-server
binary itself (path, size, mtime).  Changing any of those while the GGUF files
stay untouched must invalidate the sidecar and skip the restore POST.

These tests pin:

1. a changed context size or ``kv_type`` in the model config → restore
   skipped, reason mentions the runtime layout;
2. a changed llama-server binary identity → skipped;
3. an old sidecar (version 1 / missing layout component) → skipped even when
   the model-file fingerprint still matches;
4. a matching layout → restore still works;
5. launch capture records the layout in memory and in the version 2 sidecar
   (local ``load``/``switch_model`` and a caretaker fresh load);
6. a context hint is part of the effective layout: the same hint matches, a
   different hint skips.

Every test uses tmp slots / fake binaries and a fake HTTP client; the live
``/home/flip/llama_slots`` directory and the real llama-server binary are
never touched.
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

from app.engine.manager import ModelConfigError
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


@pytest.fixture
def fake_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A hermetic fake llama-server binary under the test's tmp dir."""
    binary = tmp_path / "bin" / "llama-server"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"fake-llama-server-v1")
    os.utime(binary, (BASE_TS, BASE_TS))
    monkeypatch.setattr("app.engine.manager.OFFICIAL_LLAMA_SERVER_BIN", binary)
    return binary


class _FakeLlamaClient:
    """Minimal stand-in for ``guarded_async_client`` talking to llama-server."""

    def __init__(self, slots_dir: Path, *, restore_status: int = 200):
        self.slots_dir = slots_dir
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
    """Give a model two fake GGUF shards and (optionally) capture them."""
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


def _save_and_meta(mgr, slots_dir: Path, model: str = MODEL) -> dict:
    asyncio.run(mgr._save_context(f"auto_save_{model}"))
    meta_path = slots_dir / f"auto_save_{model}.meta.json"
    assert meta_path.exists()
    return json.loads(meta_path.read_text(encoding="utf-8"))


# ── (a) effective launch args change → stale ────────────────────────────


def test_context_size_change_skips_restore_with_runtime_layout_reason(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    _save_and_meta(mgr, slots_dir)

    # Same GGUF files, different effective -c in the model config.
    mgr.models[MODEL]["context"] = 2048

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "stale slot state" in caplog.text
    assert "runtime layout" in caplog.text


def test_kv_type_change_skips_restore_with_runtime_layout_reason(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    _save_and_meta(mgr, slots_dir)
    assert "q4_0" in mgr._build_args_string(mgr.build_runtime_config(MODEL))[0]

    # Same GGUF files, different KV-cache quant (-ctk/-ctv).
    mgr.models[MODEL]["kv_type"] = "q8_0"

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "stale slot state" in caplog.text
    assert "runtime layout" in caplog.text


def test_extra_args_and_ngl_changes_skip_restore(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    _save_and_meta(mgr, slots_dir)

    mgr.models[MODEL]["ngl"] = 42
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "runtime layout" in caplog.text

    # Restore the layout captured at launch and save a fresh sidecar, then
    # change another launch arg (extra_args) instead.
    mgr.models[MODEL]["ngl"] = 99
    mgr._capture_loaded_model_fingerprint(MODEL)
    caplog.clear()
    _save_and_meta(mgr, slots_dir)
    mgr.models[MODEL]["extra_args"] = "--no-mmap"
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "runtime layout" in caplog.text


# ── (b) llama-server binary identity change → stale ─────────────────────


def test_binary_identity_change_skips_restore(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    _save_and_meta(mgr, slots_dir)

    # Same GGUFs and config, new llama-server binary identity (size + mtime).
    fake_binary.write_bytes(b"rebuilt-llama-server-v2-longer")
    os.utime(fake_binary, (BASE_TS + 500, BASE_TS + 500))

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "stale slot state" in caplog.text
    assert "runtime layout" in caplog.text


def test_binary_mtime_only_change_skips_restore(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    _save_and_meta(mgr, slots_dir)

    # Same size, new mtime (a rebuilt/copied binary).
    os.utime(fake_binary, (BASE_TS + 999, BASE_TS + 999))

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "runtime layout" in caplog.text


def test_matching_binary_and_config_restores(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    _save_and_meta(mgr, slots_dir)

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == [f"auto_save_{MODEL}"]
    assert "stale slot state" not in caplog.text


# ── (c) old sidecar without layout → skipped ────────────────────────────


def test_old_sidecar_without_layout_is_skipped_even_with_matching_files(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    fp, files = mgr._model_files_fingerprint(MODEL)
    assert fp is not None

    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    # Exactly the shape PR #249 wrote: version 1, matching file fingerprint,
    # no runtime layout component.
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps(
            {
                "version": 1,
                "model": MODEL,
                "fingerprint": fp,
                "files": files,
                "recorded_at": "2026-12-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "stale slot state" in caplog.text
    assert "runtime layout" in caplog.text


def test_sidecar_missing_layout_field_is_skipped(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    fp, files = mgr._model_files_fingerprint(MODEL)

    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps({"version": 2, "model": MODEL, "fingerprint": fp, "files": files}),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "runtime layout" in caplog.text


def test_sidecar_with_null_layout_is_skipped(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    fp, files = mgr._model_files_fingerprint(MODEL)

    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps(
            {
                "version": 2,
                "model": MODEL,
                "fingerprint": fp,
                "files": files,
                "layout": None,
            }
        ),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))

    assert client.restore_filenames == []
    assert "runtime layout" in caplog.text


# ── (d)/(e) capture + sidecar record the layout ─────────────────────────


def test_launch_capture_records_runtime_layout_and_sidecar_version_2(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace(
        "/models/GLM-4.7-Flash.gguf", str(shard1)
    )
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

    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    expected_layout = mgr._runtime_layout_identity(
        MODEL, enable_vision=False, context_hint=None
    )
    assert expected_layout is not None
    assert captured["layout"] == expected_layout
    assert captured["layout"]["fingerprint"]
    assert captured["layout"]["binary"]["path"] == str(fake_binary.resolve())

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    meta = _save_and_meta(mgr, slots_dir)
    assert meta["version"] == 2
    assert meta["layout"] == mgr._sidecar_layout_component(expected_layout)
    assert meta["layout"]["fingerprint"] == expected_layout["fingerprint"]
    # Raw argv/env stay in memory only: the sidecar carries hashes + binary.
    assert "args" not in meta["layout"]
    assert "env" not in meta["layout"]
    assert meta["fingerprint"] == captured["fingerprint"]


def test_switch_model_capture_records_runtime_layout(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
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

    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    assert captured["model"] == TARGET
    expected_layout = mgr._runtime_layout_identity(
        TARGET, enable_vision=False, context_hint=None
    )
    assert expected_layout is not None
    assert captured["layout"]["fingerprint"] == expected_layout["fingerprint"]
    assert captured["layout"]["binary"] == expected_layout["binary"]


def test_caretaker_fresh_load_capture_records_runtime_layout(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace(
        "/models/GLM-4.7-Flash.gguf", str(shard1)
    )
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False

    crt.init(model_manager=mgr, caretaker_client=_StubCaretakerClient(True))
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

    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    expected_layout = mgr._runtime_layout_identity(
        MODEL, enable_vision=False, context_hint=None
    )
    assert expected_layout is not None
    assert captured["layout"]["fingerprint"] == expected_layout["fingerprint"]

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    meta = _save_and_meta(mgr, slots_dir)
    assert meta["version"] == 2
    assert meta["layout"]["fingerprint"] == expected_layout["fingerprint"]


def test_launch_with_changed_config_recaptures_new_layout_and_skips_old_sidecar(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    """End-to-end shape of the gap: launch layout A, save, change launch
    config, relaunch layout B, restore of the A-state must be skipped."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    # Launch A (default kv_type q4_0), capture and save its state.
    mgr.current_model = TARGET
    mgr._capture_loaded_model_fingerprint(TARGET, enable_vision=False)
    _save_and_meta(mgr, slots_dir, TARGET)
    mgr.current_model = MODEL

    # Change the model config (kv quant) without touching the GGUF files.
    mgr.models[TARGET]["kv_type"] = "q8_0"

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
    assert "runtime layout" in caplog.text
    # The relaunch captured the new layout for the next save.
    assert mgr._loaded_model_fingerprint is not None
    assert mgr._loaded_model_fingerprint["layout"]["fingerprint"] == (
        mgr._runtime_layout_identity(TARGET, enable_vision=False)["fingerprint"]
    )


# ── context hint is part of the effective launch args ───────────────────


def test_same_context_hint_matches_and_different_hint_skips(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr, capture=False)
    mgr.models[MODEL]["context"] = 8192
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    # Launch with a client context hint and save.
    mgr._capture_loaded_model_fingerprint(
        MODEL, enable_vision=False, context_hint=4096
    )
    assert "-c 4096" in mgr._loaded_model_fingerprint["layout"]["args"]
    _save_and_meta(mgr, slots_dir)

    # Restore while the same hint is the effective launch layout: works.
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == [f"auto_save_{MODEL}"]
    assert "runtime layout" not in caplog.text

    # A later launch with a different hint changes the effective layout.
    mgr._capture_loaded_model_fingerprint(
        MODEL, enable_vision=False, context_hint=8192
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == [f"auto_save_{MODEL}"]
    assert "runtime layout" in caplog.text


# ── captured launch layout must agree with the rebuilt layout ───────────


def test_overridden_launch_capture_disagrees_with_rebuilt_layout_and_skips_restore(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    """A launch-time override that build_runtime_config cannot reproduce must
    not let a sidecar matching the rebuilt config restore into the overridden
    live process."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = TARGET
    mgr.current_vision_enabled = False
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    # A state saved by a normal (config-rebuilt) launch: its sidecar matches
    # the rebuilt layout.
    mgr._capture_loaded_model_fingerprint(TARGET, enable_vision=False)
    _save_and_meta(mgr, slots_dir, TARGET)
    rebuilt = mgr._current_runtime_layout(TARGET)
    assert rebuilt is not None
    assert mgr._loaded_model_fingerprint["layout"]["fingerprint"] == (
        rebuilt["fingerprint"]
    )

    # The live launch used an override that build_runtime_config would not
    # produce (e.g. load(runtime_overrides=...)).
    override_config = mgr.build_runtime_config(TARGET, enable_vision=False)
    override_config["context"] = 1234
    mgr._capture_loaded_model_fingerprint(
        TARGET, runtime_config=override_config, enable_vision=False
    )
    assert mgr._loaded_model_fingerprint["layout"]["fingerprint"] != (
        rebuilt["fingerprint"]
    )

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{TARGET}"))

    assert client.restore_filenames == []
    assert "runtime layout changed since the state was saved" in caplog.text


def test_capture_missing_layout_with_matching_sidecar_skips_restore(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    """A capture for the model whose layout is missing/not a dict is treated
    as stale before the recorded sidecar layout is compared."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = TARGET
    mgr.current_vision_enabled = False
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    mgr._capture_loaded_model_fingerprint(TARGET, enable_vision=False)
    _save_and_meta(mgr, slots_dir, TARGET)
    # Simulate a capture for the active model with no layout component.
    fp, files = mgr._model_files_fingerprint(TARGET)
    mgr._loaded_model_fingerprint = {
        "model": TARGET,
        "fingerprint": fp,
        "files": files,
    }

    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{TARGET}"))

    assert client.restore_filenames == []
    assert "runtime layout changed since the state was saved" in caplog.text


def test_switch_model_matching_capture_restores_and_agrees(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    """Pins switch_model's capture-before-restore ordering: the fresh launch
    capture agrees with the rebuilt layout and a matching sidecar restores."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, TARGET, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace("/models/Qwen3-30B.gguf", str(shard1))
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)

    mgr.current_model = TARGET
    mgr._capture_loaded_model_fingerprint(TARGET, enable_vision=False)
    _save_and_meta(mgr, slots_dir, TARGET)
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

    assert client.restore_filenames == [f"auto_save_{TARGET}"]
    assert "stale slot state" not in caplog.text
    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    rebuilt = mgr._current_runtime_layout(TARGET)
    assert rebuilt is not None
    assert captured["layout"]["fingerprint"] == rebuilt["fingerprint"]


# ── capture failure is non-fatal and clears the capture ─────────────────


def test_capture_config_error_clears_capture_without_raising(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr, capture=False)
    mgr._loaded_model_fingerprint = {
        "model": MODEL,
        "fingerprint": "old-capture",
        "files": [],
        "layout": {"fingerprint": "old-layout"},
    }

    with patch.object(
        mgr, "build_runtime_config", side_effect=ModelConfigError("no llama path")
    ):
        with caplog.at_level(logging.WARNING, logger="model-manager"):
            mgr._capture_loaded_model_fingerprint(MODEL)

    assert mgr._loaded_model_fingerprint is None
    assert "No loaded runtime layout captured" in caplog.text

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert (slots_dir / f"auto_save_{MODEL}").exists()
    assert not (slots_dir / f"auto_save_{MODEL}.meta.json").exists()
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


def test_capture_layout_error_does_not_break_load(
    tmp_path: Path,
    slots_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
):
    """A layout/stat failure during capture must not fail the load that just
    brought llama-server up; it clears the capture so saves write no sidecar."""
    mgr = _make_manager(tmp_path)
    shard1, _ = _attach_shards(tmp_path, mgr, capture=False)
    custom_yaml = SAMPLE_MODELS_YAML.replace(
        "/models/GLM-4.7-Flash.gguf", str(shard1)
    )
    mgr.config_path.write_text(custom_yaml)
    mgr._refresh_model_registry()
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    mgr._loaded_model_fingerprint = {
        "model": MODEL,
        "fingerprint": "old-capture",
        "files": [],
        "layout": {"fingerprint": "old-layout"},
    }

    with (
        patch.object(mgr, "_stop_server", new_callable=AsyncMock),
        patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
        patch.object(mgr, "_start_server", new_callable=AsyncMock),
        patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
        patch.object(mgr, "_runtime_layout_identity", side_effect=OSError("stat boom")),
    ):
        with caplog.at_level(logging.WARNING, logger="model-manager"):
            asyncio.run(mgr.load(MODEL))

    assert mgr._loaded_model_fingerprint is None
    assert "Loaded fingerprint not captured" in caplog.text

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._save_context(f"auto_save_{MODEL}"))
    assert (slots_dir / f"auto_save_{MODEL}").exists()
    assert not (slots_dir / f"auto_save_{MODEL}.meta.json").exists()
    with caplog.at_level(logging.WARNING, logger="model-manager"):
        asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == []
    assert "no metadata for saved state" in caplog.text


# ── sidecar must not persist raw args/env (secrets) ─────────────────────


def test_sidecar_does_not_persist_raw_launch_args_or_env_secrets(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    secret = "hf_SUPERSECRETTOKEN_9f3a"
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr, capture=False)
    mgr.models[MODEL]["extra_args"] = f"--api-key {secret}"
    mgr.models[MODEL]["cuda_visible_devices"] = "0"
    mgr.current_model = MODEL
    mgr.current_vision_enabled = False
    mgr._capture_loaded_model_fingerprint(MODEL)
    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    # The in-memory capture still carries the effective args/env.
    assert secret in captured["layout"]["args"]
    assert captured["layout"]["env"] == {"CUDA_VISIBLE_DEVICES": "0"}

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    meta = _save_and_meta(mgr, slots_dir)
    raw = (slots_dir / f"auto_save_{MODEL}.meta.json").read_text(encoding="utf-8")

    assert secret not in raw
    assert "api-key" not in raw
    assert "CUDA_VISIBLE_DEVICES" not in raw
    assert "args" not in meta["layout"]
    assert "env" not in meta["layout"]
    assert meta["layout"]["args_sha256"] == captured["layout"]["args_sha256"]
    assert meta["layout"]["env_sha256"] == captured["layout"]["env_sha256"]
    assert meta["layout"]["fingerprint"] == captured["layout"]["fingerprint"]
    assert meta["layout"]["binary"]["path"] == str(fake_binary.resolve())

    # The layout still matches on restore.
    asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == [f"auto_save_{MODEL}"]


def test_sidecar_with_extra_raw_layout_fields_is_ignored_and_restores(
    tmp_path: Path,
    slots_dir: Path,
    fake_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A sidecar written by the previous PR head (raw args/env in layout) is
    still handled: only layout.fingerprint is compared."""
    mgr = _make_manager(tmp_path)
    _attach_shards(tmp_path, mgr)
    captured = mgr._loaded_model_fingerprint
    assert captured is not None
    fp, files = mgr._model_files_fingerprint(MODEL)

    (slots_dir / f"auto_save_{MODEL}").write_bytes(b"saved-slot-state")
    layout = mgr._sidecar_layout_component(captured["layout"])
    layout["args"] = "--api-key leaked-token"
    layout["env"] = {"CUDA_VISIBLE_DEVICES": "0"}
    (slots_dir / f"auto_save_{MODEL}.meta.json").write_text(
        json.dumps(
            {
                "version": 2,
                "model": MODEL,
                "fingerprint": fp,
                "files": files,
                "layout": layout,
            }
        ),
        encoding="utf-8",
    )

    client = _FakeLlamaClient(slots_dir)
    _wire(monkeypatch, client)
    asyncio.run(mgr._load_context(f"auto_save_{MODEL}"))
    assert client.restore_filenames == [f"auto_save_{MODEL}"]
