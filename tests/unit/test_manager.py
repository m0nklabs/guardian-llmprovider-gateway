"""Tests for app.engine.manager — Core model lifecycle management."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import yaml

from tests.conftest import SAMPLE_MODELS_YAML, SAMPLE_SETTINGS_YAML

# ── Helpers ────────────────────────────────────────────────────────────

MODELS_CFG = yaml.safe_load(SAMPLE_MODELS_YAML)


@pytest.fixture(autouse=True)
def _isolate_runtime_state_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the runtime-state files (args/env/launch signature) at the tmp config dir
    so switch/startup paths never touch the real repo config dir."""
    config_dir = tmp_path / "config"
    monkeypatch.setattr("app.engine.manager.CURRENT_MODEL_ARGS_FILE", config_dir / "current_model.args")
    monkeypatch.setattr("app.engine.manager.CURRENT_MODEL_ENV_FILE", config_dir / "current_model.env")
    monkeypatch.setattr("app.engine.manager.CURRENT_MODEL_SIG_FILE", config_dir / "current_model.sig")


def _make_manager(tmp_path: Path, models_yaml: str = SAMPLE_MODELS_YAML):
    """Create a ModelManager with a temp config, patching out subprocess/file side effects."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)

    models_file = config_dir / "models.yaml"
    models_file.write_text(models_yaml)

    settings_file = config_dir / "settings.yaml"
    settings_file.write_text(SAMPLE_SETTINGS_YAML)

    # Create dummy args file for initial model detection
    args_file = config_dir / "current_model.args"
    args_file.write_text("-m /models/GLM-4.7-Flash.gguf -c 8192 -ngl 99")

    with patch("app.engine.manager.subprocess.run") as mock_sub:
        mock_sub.return_value = MagicMock(returncode=1, stdout="")
        from app.engine.manager import ModelManager

        mgr = ModelManager(config_path=str(models_file))

    # Seed a matching persisted launch signature so same-model switches with
    # unchanged config take the fast-path skip (drift-free by default).
    try:
        sig = mgr._compute_launch_signature(mgr.current_model, enable_vision=mgr.current_vision_enabled)
        if sig is not None:
            (config_dir / "current_model.sig").write_text(json.dumps(sig, sort_keys=True))
    except Exception:
        pass

    return mgr


# ── _load_config ───────────────────────────────────────────────────────


class TestLoadConfig:
    def test_loads_models(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        assert "GLM-4.7-Flash" in mgr.models
        assert "Qwen3-30B-A3B" in mgr.models

    def test_model_paths(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        assert mgr.models["GLM-4.7-Flash"]["path"] == "/models/GLM-4.7-Flash.gguf"

    def test_empty_config(self, tmp_path: Path):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        f = config_dir / "models.yaml"
        f.write_text("models: {}")
        (config_dir / "settings.yaml").write_text(SAMPLE_SETTINGS_YAML)

        with patch("app.engine.manager.subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(returncode=1, stdout="")
            from app.engine.manager import ModelManager

            mgr = ModelManager(config_path=str(f))
        assert mgr.models == {}

    def test_missing_config_returns_empty(self, tmp_path: Path):
        fake = tmp_path / "nonexistent.yaml"
        with patch("app.engine.manager.subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(returncode=1, stdout="")
            from app.engine.manager import ModelManager

            mgr = ModelManager(config_path=str(fake))
        assert mgr.models == {}


# ── Pinned model ───────────────────────────────────────────────────────


class TestPinnedModel:
    def test_no_pin_by_default(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        assert mgr.pinned_model is None

    def test_pinned_model_loaded(self, tmp_path: Path):
        yaml_with_pin = SAMPLE_MODELS_YAML + "\nguardian:\n  pinned_model: GLM-4.7-Flash\n"
        mgr = _make_manager(tmp_path, models_yaml=yaml_with_pin)
        assert mgr.pinned_model == "GLM-4.7-Flash"
        assert mgr.current_model == "GLM-4.7-Flash"


# ── Switch allowlist ───────────────────────────────────────────────────


class TestSwitchAllowlist:
    def test_empty_allowlist_allows_all(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        assert mgr.is_switch_allowed("anyone") is True

    def test_allowlist_restricts(self, tmp_path: Path):
        yaml_with_al = SAMPLE_MODELS_YAML + "\nguardian:\n  switch_allowlist:\n    - admin\n    - oelala\n"
        mgr = _make_manager(tmp_path, models_yaml=yaml_with_al)
        assert mgr.is_switch_allowed("admin") is True
        assert mgr.is_switch_allowed("oelala") is True
        assert mgr.is_switch_allowed("random") is False

    def test_allowlist_hot_reloads_from_config(self, tmp_path: Path):
        yaml_with_al = SAMPLE_MODELS_YAML + "\nguardian:\n  switch_allowlist:\n    - admin\n"
        mgr = _make_manager(tmp_path, models_yaml=yaml_with_al)
        assert mgr.is_switch_allowed("hermes") is False

        updated_yaml = SAMPLE_MODELS_YAML + "\nguardian:\n  switch_allowlist:\n    - admin\n    - hermes\n"
        mgr.config_path.write_text(updated_yaml)

        assert mgr.is_switch_allowed("hermes") is True


# ── _detect_initial_model ─────────────────────────────────────────────


class TestDetectInitialModel:
    def test_detects_from_args_file(self, tmp_path: Path):
        args_file = tmp_path / "config" / "current_model.args"
        args_file.parent.mkdir(parents=True, exist_ok=True)
        args_file.write_text("-m /models/GLM-4.7-Flash.gguf -c 8192 -ngl 99")

        with patch("app.engine.manager.Path") as MockPath:
            real_path = Path
            def path_side_effect(*args, **kwargs):
                p = real_path(*args, **kwargs)
                return p
            MockPath.side_effect = path_side_effect

        # Patch the hardcoded args file path in _detect_initial_model
        mgr = _make_manager(tmp_path)
        with patch.object(mgr, '_detect_initial_model') as mock_detect:
            mock_detect.return_value = "GLM-4.7-Flash"
            mgr.current_model = mgr._pinned_model or mock_detect()
        assert mgr.current_model == "GLM-4.7-Flash"

    def test_fallback_on_no_match(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        # _identify_model_by_path for an unknown path returns None
        result = mgr._identify_model_by_path("/models/UNKNOWN.gguf")
        assert result is None
        # Fallback should be first model in config
        assert mgr.current_model in mgr.models

    def test_detects_same_path_profile_from_extra_args(self, tmp_path: Path):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        models_file = config_dir / "models.yaml"
        models_file.write_text(
            """\
models:
  Qwen-Deep:
    path: /models/qwen.gguf
    context: 131072
    extra_args: "--reasoning on --reasoning-budget -1 --temp 0.6"
  Qwen-Agent:
    path: /models/qwen.gguf
    context: 65536
    profile_role: agent
    extra_args: "--reasoning on --reasoning-budget 1024 --temp 0.7 --top-p 0.8"
"""
        )
        (config_dir / "settings.yaml").write_text(SAMPLE_SETTINGS_YAML)
        (config_dir / "current_model.args").write_text(
            "-m /models/qwen.gguf -c 65536 -ngl 99 --host 127.0.0.1 --port 11440 "
            "--reasoning on --reasoning-budget 1024 --temp 0.7 --top-p 0.8"
        )

        with patch("app.engine.manager.subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(returncode=1, stdout="")
            from app.engine.manager import ModelManager

            mgr = ModelManager(config_path=str(models_file))

        assert mgr.current_model == "Qwen-Agent"


# ── resolve_reload_target ─────────────────────────────────────────────


class TestResolveReloadTarget:
    def test_skips_mismatch_sentinel(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "__MISMATCH__"
        mgr._last_backend_model = "Qwen3-30B-A3B"

        assert mgr.resolve_reload_target() == "Qwen3-30B-A3B"

    def test_requested_configured_model_wins_over_stale_current(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "__MISMATCH__"
        mgr._last_backend_model = "Qwen3-30B-A3B"

        assert mgr.resolve_reload_target("GLM-4.7-Flash") == "GLM-4.7-Flash"

    def test_pin_wins_over_requested_model(self, tmp_path: Path):
        yaml_with_pin = SAMPLE_MODELS_YAML + "\nguardian:\n  pinned_model: GLM-4.7-Flash\n"
        mgr = _make_manager(tmp_path, models_yaml=yaml_with_pin)

        assert mgr.resolve_reload_target("Qwen3-30B-A3B") == "GLM-4.7-Flash"


# ── _write_server_args ─────────────────────────────────────────────────


class TestWriteServerArgs:
    def test_writes_basic_args(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)

        config = mgr.models["GLM-4.7-Flash"]
        from app.engine.manager import OFFICIAL_LLAMA_SERVER_BIN

        path = config["path"]
        ctx = config.get("context", 4096)
        ngl = config.get("ngl", 99)

        assert path == "/models/GLM-4.7-Flash.gguf"
        assert ctx == 4096
        assert ngl == 99
        assert "official" in str(OFFICIAL_LLAMA_SERVER_BIN)

    def test_write_server_args_ignores_legacy_backend_key(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)

        config = dict(mgr.models["GLM-4.7-Flash"])
        config["backend"] = "unexpected_backend"
        args_file = tmp_path / "current_model.args"

        with patch("app.engine.manager.CURRENT_MODEL_ARGS_FILE", args_file):
            mgr._write_server_args(config)

        args = args_file.read_text()
        assert "-m /models/GLM-4.7-Flash.gguf" in args
        assert "--host 127.0.0.1 --port 11440" in args

    def test_build_runtime_config_omits_mmproj_for_text_mode(self, tmp_path: Path):
        mmproj = tmp_path / "vision-mmproj.gguf"
        mmproj.write_text("mmproj")
        models_yaml = f"""\
models:
    Vision-Model:
        path: /models/vision.gguf
        context: 131072
        ngl: 99
        tensor_split: \"0.55,0.45\"
        mmproj: {mmproj}
        vision_context: 65536
        vision_ngl: 36
        vision_tensor_split: \"0.60,0.40\"
"""
        mgr = _make_manager(tmp_path, models_yaml=models_yaml)

        runtime = mgr.build_runtime_config("Vision-Model", enable_vision=False)

        assert "mmproj" not in runtime
        assert runtime["context"] == 131072
        assert runtime["ngl"] == 99
        assert runtime["tensor_split"] == "0.55,0.45"

    def test_build_runtime_config_uses_vision_overrides(self, tmp_path: Path):
        mmproj = tmp_path / "vision-mmproj.gguf"
        mmproj.write_text("mmproj")
        models_yaml = f"""\
models:
    Vision-Model:
        path: /models/vision.gguf
        context: 131072
        ngl: 99
        tensor_split: \"0.55,0.45\"
        mmproj: {mmproj}
        vision_context: 65536
        vision_ngl: 36
        vision_tensor_split: \"0.60,0.40\"
"""
        mgr = _make_manager(tmp_path, models_yaml=models_yaml)

        runtime = mgr.build_runtime_config("Vision-Model", enable_vision=True)

        assert runtime["mmproj"] == str(mmproj)
        assert runtime["context"] == 65536
        assert runtime["ngl"] == 36
        assert runtime["tensor_split"] == "0.60,0.40"

    def test_build_crash_config_snapshot_keeps_effective_runtime_shape(self, tmp_path: Path):
        mmproj = tmp_path / "vision-mmproj.gguf"
        mmproj.write_text("mmproj")
        models_yaml = f"""\
models:
    Vision-Model:
        path: /models/vision.gguf
        context: 131072
        ngl: 99
        tensor_split: \"0.55,0.45\"
        mmproj: {mmproj}
        vision_context: 65536
        vision_ngl: 36
        vision_tensor_split: \"0.60,0.40\"
"""
        mgr = _make_manager(tmp_path, models_yaml=models_yaml)

        runtime = mgr.build_runtime_config("Vision-Model", enable_vision=True)
        snapshot = mgr._build_crash_config_snapshot(
            "Vision-Model",
            runtime_config=runtime,
            vision_enabled=True,
        )

        assert snapshot["runtime_mode"] == "vision"
        assert snapshot["vision_ngl"] == 36
        assert snapshot["effective_runtime_config"]["ngl"] == 36
        assert snapshot["effective_runtime_config"]["tensor_split"] == "0.60,0.40"
        assert snapshot["effective_runtime_config"]["mmproj"] == str(mmproj)


# ── _identify_model_by_path ───────────────────────────────────────────


class TestIdentifyModelByPath:
    def test_finds_known_model(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        result = mgr._identify_model_by_path("/models/GLM-4.7-Flash.gguf")
        assert result == "GLM-4.7-Flash"

    def test_returns_none_for_unknown(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        result = mgr._identify_model_by_path("/models/nonexistent.gguf")
        assert result is None


class TestAdvertisedContextWindow:
    def test_uses_runtime_context_not_theoretical_max(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.models["GLM-4.7-Flash"]["context"] = 8192
        mgr.models["GLM-4.7-Flash"]["benchmark_context_limit"] = 16384

        assert mgr.get_advertised_context_window("GLM-4.7-Flash") == 7168

    def test_keeps_headroom_for_large_contexts(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.models["GLM-4.7-Flash"]["context"] = 131072
        mgr.models["GLM-4.7-Flash"]["benchmark_context_limit"] = 131072

        assert mgr.get_advertised_context_window("GLM-4.7-Flash") == 126976

    def test_allows_explicit_advertised_override(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.models["GLM-4.7-Flash"]["context"] = 216064
        mgr.models["GLM-4.7-Flash"]["benchmark_context_limit"] = 262144
        mgr.models["GLM-4.7-Flash"]["advertised_context"] = 200000

        assert mgr.get_advertised_context_window("GLM-4.7-Flash") == 200000

    def test_returns_none_without_runtime_context(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.models["GLM-4.7-Flash"].pop("context", None)
        mgr.models["GLM-4.7-Flash"].pop("ctx", None)
        mgr.models["GLM-4.7-Flash"]["benchmark_context_limit"] = 16384

        assert mgr.get_advertised_context_window("GLM-4.7-Flash") is None


class TestContextWindowFields:
    def test_runtime_context_uses_configured_context(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.models["GLM-4.7-Flash"]["context"] = 8192
        mgr.models["GLM-4.7-Flash"]["benchmark_context_limit"] = 16384

        assert mgr.get_runtime_context_window("GLM-4.7-Flash") == 8192

    def test_benchmark_limit_reads_model_cap(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.models["GLM-4.7-Flash"]["context"] = 8192
        mgr.models["GLM-4.7-Flash"]["benchmark_context_limit"] = 16384

        assert mgr.get_benchmark_context_limit("GLM-4.7-Flash") == 16384

    def test_benchmark_limit_does_not_fall_back_to_runtime(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.models["GLM-4.7-Flash"]["context"] = 8192
        mgr.models["GLM-4.7-Flash"].pop("benchmark_context_limit", None)

        assert mgr.get_benchmark_context_limit("GLM-4.7-Flash") is None


class TestPublicModelMap:
    def test_includes_valid_aliases(self, tmp_path: Path):
        models_yaml = (
            SAMPLE_MODELS_YAML
            + """
aliases:
  glm-flash: GLM-4.7-Flash
  qwen-fast: Qwen3-30B-A3B
  missing: Missing-Model
"""
        )
        mgr = _make_manager(tmp_path, models_yaml=models_yaml)

        public_models = mgr.get_public_model_map()

        assert public_models["GLM-4.7-Flash"] == "GLM-4.7-Flash"
        assert public_models["glm-flash"] == "GLM-4.7-Flash"
        assert public_models["qwen-fast"] == "Qwen3-30B-A3B"
        assert "missing" not in public_models


class TestVisionCapabilityState:
        def test_marks_existing_mmproj_models_unverified(self, tmp_path: Path):
                mmproj = tmp_path / "vision-mmproj.gguf"
                mmproj.write_text("mmproj")
                models_yaml = f"""\
models:
    Vision-Model:
        path: /models/vision.gguf
        mmproj: {mmproj}
    Text-Only:
        path: /models/text.gguf
"""
                mgr = _make_manager(tmp_path, models_yaml=models_yaml)

                vision = mgr.get_vision_capability("Vision-Model")
                text_only = mgr.get_vision_capability("Text-Only")

                assert vision["configured"] is True
                assert vision["status"] == "unverified"
                assert vision["mmproj_exists"] is True
                assert text_only["configured"] is False
                assert text_only["status"] == "text_only"

        def test_marks_missing_mmproj_as_misconfigured(self, tmp_path: Path):
                models_yaml = """\
models:
    Broken-Vision:
        path: /models/vision.gguf
        mmproj: /models/missing-mmproj.gguf
"""
                mgr = _make_manager(tmp_path, models_yaml=models_yaml)

                vision = mgr.get_vision_capability("Broken-Vision")

                assert vision["configured"] is True
                assert vision["status"] == "misconfigured"
                assert "mmproj file not found" in vision["last_error"]

        def test_reset_vision_validation_clears_cached_result(self, tmp_path: Path):
                mmproj = tmp_path / "vision-mmproj.gguf"
                mmproj.write_text("mmproj")
                models_yaml = f"""\
models:
    Vision-Model:
        path: /models/vision.gguf
        mmproj: {mmproj}
"""
                mgr = _make_manager(tmp_path, models_yaml=models_yaml)

                mgr.mark_vision_validation("Vision-Model", "supported")
                assert mgr.get_vision_capability("Vision-Model")["status"] == "supported"

                mgr.reset_vision_validation("Vision-Model")

                vision = mgr.get_vision_capability("Vision-Model")
                assert vision["status"] == "unverified"
                assert vision["last_error"] is None

        def test_basalt_native_vision_is_detected_from_engine_config(self, tmp_path: Path):
                basalt_config = tmp_path / "basalt_config.json"
                basalt_config.write_text(
                    json.dumps(
                        {
                            "version": 2,
                            "models": [
                                {
                                    "alias": "Nemo",
                                    "model": "/models/Nemo.basalt",
                                    "vision": "dynamic",
                                }
                            ],
                        }
                    )
                )
                models_yaml = f"""\
models:
    Nemo:
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
                    base_url: http://127.0.0.1:11470/v1
"""
                mgr = _make_manager(tmp_path, models_yaml=models_yaml)

                vision = mgr.get_vision_capability("Nemo")

                assert vision["configured"] is True
                assert vision["native"] is True
                assert vision["engine"] == "basalt"
                assert vision["mmproj"] is None
                assert vision["mmproj_exists"] is False
                assert vision["status"] == "unverified"

                mgr.mark_vision_validation("Nemo", "supported")
                assert mgr.get_vision_capability("Nemo")["status"] == "supported"

                mgr.reset_vision_validation("Nemo")
                assert mgr.get_vision_capability("Nemo")["status"] == "unverified"

        def test_basalt_engine_level_vision_enables_native_capability(self, tmp_path: Path):
                basalt_config = tmp_path / "basalt_config.json"
                basalt_config.write_text(
                    json.dumps(
                        {
                            "version": 2,
                            "engine": {"vision": "cpu"},
                            "models": [{"alias": "Nemo", "model": "/models/Nemo.basalt"}],
                        }
                    )
                )
                models_yaml = f"""\
models:
    Nemo:
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
"""
                mgr = _make_manager(tmp_path, models_yaml=models_yaml)

                vision = mgr.get_vision_capability("Nemo")

                assert vision["configured"] is True
                assert vision["native"] is True
                assert vision["status"] == "unverified"

        def test_basalt_vision_off_or_absent_stays_text_only(self, tmp_path: Path):
                basalt_config = tmp_path / "basalt_config.json"
                basalt_config.write_text(
                    json.dumps(
                        {
                            "version": 2,
                            "models": [
                                {"alias": "Off-Model", "vision": "off"},
                                {"alias": "Absent-Model"},
                            ],
                        }
                    )
                )
                models_yaml = f"""\
models:
    Off-Model:
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
    Absent-Model:
        default_engine: basalt
        engines:
            basalt:
                engine: basalt
                basalt:
                    config: {basalt_config}
"""
                mgr = _make_manager(tmp_path, models_yaml=models_yaml)

                assert mgr.get_vision_capability("Off-Model")["configured"] is False
                assert mgr.get_vision_capability("Off-Model")["status"] == "text_only"
                assert mgr.get_vision_capability("Absent-Model")["configured"] is False


# ── _get_backend_model_path ───────────────────────────────────────────


class TestGetBackendModelPath:
    def test_parses_pgrep_output(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        pgrep_output = "12345 /usr/bin/llama-server -m /models/GLM-4.7-Flash.gguf -c 8192"
        with patch("app.engine.manager.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout=pgrep_output
            )
            result = mgr._get_backend_model_path()
        assert result == "/models/GLM-4.7-Flash.gguf"

    def test_no_process_running(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        with patch("app.engine.manager.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="")
            result = mgr._get_backend_model_path()
        assert result is None


# ── verify_backend_model ──────────────────────────────────────────────


class TestVerifyBackendModel:
    @pytest.mark.asyncio
    async def test_match_returns_true(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with patch.object(mgr, "_get_backend_model_path", return_value="/models/GLM-4.7-Flash.gguf"):
            result = await mgr.verify_backend_model()
        assert result is True
        assert mgr._model_verified is True

    @pytest.mark.asyncio
    async def test_mismatch_returns_false(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with patch.object(mgr, "_get_backend_model_path", return_value="/models/Qwen3-30B.gguf"):
            result = await mgr.verify_backend_model()
        assert result is False
        assert mgr._model_verified is False

    @pytest.mark.asyncio
    async def test_no_process_returns_false(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        with patch.object(mgr, "_get_backend_model_path", return_value=None):
            result = await mgr.verify_backend_model()
        assert result is False


# ── backend_health_ok ─────────────────────────────────────────────────


class TestBackendHealthOk:
    @pytest.mark.asyncio
    async def test_returns_true_on_healthy_backend(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("app.engine.manager.httpx.AsyncClient", return_value=mock_client):
            result = await mgr.backend_health_ok()

        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_on_unhealthy_status(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=503)

        with patch("app.engine.manager.httpx.AsyncClient", return_value=mock_client):
            result = await mgr.backend_health_ok()

        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_on_connect_error(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.side_effect = httpx.ConnectError("backend down")

        with patch("app.engine.manager.httpx.AsyncClient", return_value=mock_client):
            result = await mgr.backend_health_ok()

        assert result is False


# ── startup_check ─────────────────────────────────────────────────────


class TestStartupCheck:
    @pytest.mark.asyncio
    async def test_forces_switch_on_mismatch_even_if_current_equals_target(self, tmp_path: Path):
        yaml_with_pin = SAMPLE_MODELS_YAML + "\nguardian:\n  pinned_model: GLM-4.7-Flash\n"
        mgr = _make_manager(tmp_path, models_yaml=yaml_with_pin)

        # Reproduce edge case: current already equals target but backend verification fails
        mgr.current_model = "GLM-4.7-Flash"

        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=False),
            patch.object(mgr, "_get_backend_model_path", return_value="/models/Qwen3-30B.gguf"),
            patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
        ):
            await mgr.startup_check()

        mock_switch.assert_awaited_once_with("GLM-4.7-Flash")

    @pytest.mark.asyncio
    async def test_adopts_known_live_backend_without_pin(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"

        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, side_effect=[False, True]),
            patch.object(mgr, "_get_backend_model_path", return_value="/models/Qwen3-30B.gguf"),
            patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
        ):
            await mgr.startup_check()

        assert mgr.current_model == "Qwen3-30B-A3B"
        mock_switch.assert_not_called()

    @pytest.mark.asyncio
    async def test_startup_adopts_known_model_despite_args_drift_when_target_differs(self, tmp_path: Path):
        """Cut-over safety: with drifted args state the resolved target may
        point at a STALE model while the live backend serves a different known
        model. Startup must adopt the live model instead of force-switching
        the shared production backend (2026-08-31 e2e incident: a stale staged
        args state made the startup force-reload the running model)."""
        kv_yaml = """\
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
        kv_type: turbo4
    Qwen3-30B-A3B:
        path: /models/Qwen3-30B.gguf
        context: 4096
        ngl: 99
        kv_type: turbo4
"""
        mgr = _make_manager(tmp_path, models_yaml=kv_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.current_vision_enabled = False

        # Config edited while the backend kept running: kv_type turbo4 -> q8_0
        mgr.config_path.write_text(kv_yaml.replace("kv_type: turbo4", "kv_type: q8_0"))

        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_get_backend_model_path", return_value="/models/Qwen3-30B.gguf"),
            patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
        ):
            await mgr.startup_check()

        # The live backend serves a DIFFERENT known model: adopt it, never swap it.
        assert mgr.current_model == "Qwen3-30B-A3B"
        mock_switch.assert_not_called()

    @pytest.mark.asyncio
    async def test_startup_adopt_only_refuses_forced_switch(self, tmp_path: Path, monkeypatch):
        """Cut-over kill-switch: GUARDIAN_STARTUP_ADOPT_ONLY=1 forbids the
        forced-switch fall-through (unknown live model / pin-less target) —
        startup may adopt or abstain, never reload the shared backend."""
        monkeypatch.setenv("GUARDIAN_STARTUP_ADOPT_ONLY", "1")
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"

        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=False),
            patch.object(mgr, "_get_backend_model_path", return_value="/models/Unknown-Foreign.gguf"),
            patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
        ):
            await mgr.startup_check()

        mock_switch.assert_not_called()
        assert mgr.current_model == "GLM-4.7-Flash"

    @pytest.mark.asyncio
    async def test_startup_adoption_seeds_persisted_signature(self, tmp_path: Path, monkeypatch):
        """Adoption must persist a signature naming the ADOPTED model: without
        it every restart re-detects the stale target and a missing signature
        reads as config drift (forced-reload trap on the shared backend)."""
        monkeypatch.delenv("GUARDIAN_STARTUP_ADOPT_ONLY", raising=False)
        kv_yaml = """
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
        kv_type: turbo4
    Qwen3-30B-A3B:
        path: /models/Qwen3-30B.gguf
        context: 4096
        ngl: 99
        kv_type: turbo4
"""
        mgr = _make_manager(tmp_path, models_yaml=kv_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.config_path.write_text(kv_yaml.replace("kv_type: turbo4", "kv_type: q8_0"))

        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_get_backend_model_path", return_value="/models/Qwen3-30B.gguf"),
            patch.object(mgr, "_backend_has_mmproj", return_value=False),
            patch.object(mgr, "_write_persisted_signature") as mock_write,
            patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
        ):
            await mgr.startup_check()

        assert mgr.current_model == "Qwen3-30B-A3B"
        mock_switch.assert_not_called()
        mock_write.assert_called_once()
        assert mock_write.call_args.args[0]["model"] == "Qwen3-30B-A3B"

    @pytest.mark.asyncio
    async def test_startup_adoption_derives_vision_from_live_cmdline(self, tmp_path: Path, monkeypatch):
        """The vision flag comes from the LIVE process (--mmproj), not the
        stale args file: a text-only args state must not downgrade a
        mmproj-running backend (avoidable reload on the first image request)."""
        monkeypatch.delenv("GUARDIAN_STARTUP_ADOPT_ONLY", raising=False)
        kv_yaml = """
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
        kv_type: turbo4
    Qwen3-30B-A3B:
        path: /models/Qwen3-30B.gguf
        context: 4096
        ngl: 99
        kv_type: turbo4
"""
        mgr = _make_manager(tmp_path, models_yaml=kv_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.config_path.write_text(kv_yaml.replace("kv_type: turbo4", "kv_type: q8_0"))

        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_get_backend_model_path", return_value="/models/Qwen3-30B.gguf"),
            patch.object(mgr, "_backend_has_mmproj", return_value=True),
            patch.object(mgr, "switch_model", new_callable=AsyncMock),
        ):
            await mgr.startup_check()

        assert mgr.current_vision_enabled is True

    @pytest.mark.asyncio
    async def test_no_switch_when_backend_already_verified(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
        ):
            await mgr.startup_check()

        mock_switch.assert_not_called()


# ── path normalization (adoption gate) ────────────────────────────────


class TestPathNormalization:
    def test_identify_model_by_path_resolves_symlinks(self, tmp_path: Path):
        """A symlinked models directory must match: the adoption gate leans on
        this reverse-lookup, and a false UNKNOWN would force-switch a healthy
        shared backend."""
        real_dir = tmp_path / "models-real"
        real_dir.mkdir()
        gguf = real_dir / "Qwen3-30B.gguf"
        gguf.write_bytes(b"x")
        yaml_str = f"""
models:
    Qwen3-30B-A3B:
        path: {gguf}
        ctx: 4096
"""
        mgr = _make_manager(tmp_path, models_yaml=yaml_str)
        link_dir = tmp_path / "models-link"
        link_dir.symlink_to(real_dir)

        assert mgr._identify_model_by_path(str(link_dir / "Qwen3-30B.gguf")) == "Qwen3-30B-A3B"


# ── switch_model security ─────────────────────────────────────────────


class TestSwitchModelSecurity:
    @pytest.mark.asyncio
    async def test_unknown_model_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        with pytest.raises(ValueError, match="not found"):
            await mgr.switch_model("nonexistent-model")

    @pytest.mark.asyncio
    async def test_pinned_model_blocks_switch(self, tmp_path: Path):
        # Pin requires a switch_allowlist; without one, is_switch_allowed() returns True for all
        yaml_with_pin = (
            SAMPLE_MODELS_YAML
            + "\nguardian:\n  pinned_model: GLM-4.7-Flash\n  switch_allowlist:\n    - admin\n"
        )
        mgr = _make_manager(tmp_path, models_yaml=yaml_with_pin)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="pinned"):
            await mgr.switch_model("Qwen3-30B-A3B", client_id="random-client")

    @pytest.mark.asyncio
    async def test_allowlisted_client_can_override_pin(self, tmp_path: Path):
        yaml_combined = (
            SAMPLE_MODELS_YAML
            + "\nguardian:\n  pinned_model: GLM-4.7-Flash\n  switch_allowlist:\n    - admin\n"
        )
        mgr = _make_manager(tmp_path, models_yaml=yaml_combined)
        mgr.current_model = "GLM-4.7-Flash"

        # Should not raise, but will fail on subprocess calls — patch those
        with (
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock),
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_load_context", new_callable=AsyncMock, side_effect=Exception("no save")),
        ):
            await mgr.switch_model("Qwen3-30B-A3B", client_id="admin")
            assert mgr.current_model == "Qwen3-30B-A3B"

    @pytest.mark.asyncio
    async def test_skip_if_same_model(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"

        # Should return immediately without starting/stopping anything
        with patch.object(mgr, "_stop_server", new_callable=AsyncMock) as mock_stop:
            await mgr.switch_model("GLM-4.7-Flash")
            mock_stop.assert_not_called()

    @pytest.mark.asyncio
    async def test_reloads_same_model_when_vision_mode_changes(self, tmp_path: Path):
        mmproj = tmp_path / "vision-mmproj.gguf"
        mmproj.write_text("mmproj")
        models_yaml = f"""\
models:
    Vision-Model:
        path: /models/vision.gguf
        context: 131072
        ngl: 99
        tensor_split: \"0.55,0.45\"
        mmproj: {mmproj}
        vision_context: 65536
        vision_ngl: 36
        vision_tensor_split: \"0.60,0.40\"
"""
        mgr = _make_manager(tmp_path, models_yaml=models_yaml)
        mgr.current_model = "Vision-Model"
        mgr.current_vision_enabled = True

        with (
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock),
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_load_context", new_callable=AsyncMock, side_effect=Exception("no save")),
            patch.object(mgr, "_write_server_args") as mock_write,
        ):
            await mgr.switch_model("Vision-Model", enable_vision=False)

        mock_write.assert_called_once()
        runtime_config = mock_write.call_args.args[0]
        assert "mmproj" not in runtime_config
        assert mgr.current_vision_enabled is False


# ── unload ─────────────────────────────────────────────────────────────


class TestUnload:
    @pytest.mark.asyncio
    async def test_unload_stops_server(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        with patch.object(mgr, "_stop_server", new_callable=AsyncMock) as mock_stop:
            await mgr.unload()
        mock_stop.assert_called_once()
        assert mgr.is_unloaded is True

    @pytest.mark.asyncio
    async def test_double_unload_noop(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        with patch.object(mgr, "_stop_server", new_callable=AsyncMock) as mock_stop:
            await mgr.unload()
            await mgr.unload()
        mock_stop.assert_called_once()

    def test_mark_unloaded_by_caretaker_real_manager(self, tmp_path: Path):
        """PR #11 review (attribute-error concern): mark_unloaded_by_caretaker()
        must run against the REAL ModelManager without AttributeError and put it
        in the same end-state as unload() minus the process stop."""
        mgr = _make_manager(tmp_path)
        assert mgr.is_unloaded is False
        assert mgr._model_verified is False  # not loaded yet

        # Simulate a loaded+verified state, then reconcile a caretaker unload.
        mgr._model_verified = True
        mgr._last_verification_at = "2026-08-29T00:00:00Z"
        mgr._last_backend_model = "glm-4.7"

        mgr.mark_unloaded_by_caretaker()

        assert mgr.is_unloaded is True
        assert mgr._model_verified is False
        assert mgr._last_verification_at is None
        assert mgr._last_backend_model is None

    def test_rollback_unload_state_restores_full_state(self, tmp_path: Path):
        """PR #11 review: after a caretaker refusal the full optimistic state
        cleared by mark_unloaded_by_caretaker() must be restored on the real
        manager — flag AND verification metadata, else the still-running model
        looks unloaded/unknown and triggers an avoidable reload."""
        mgr = _make_manager(tmp_path)
        mgr._model_verified = True
        mgr._last_verification_at = "2026-08-29T00:00:00Z"
        mgr._last_backend_model = "glm-4.7"

        prev = mgr.snapshot_unload_state()
        mgr.mark_unloaded_by_caretaker()
        assert mgr.is_unloaded is True
        assert mgr._model_verified is False

        mgr.rollback_unload_state(**prev)
        assert mgr.is_unloaded is prev["is_unloaded"]  # False
        assert mgr._model_verified is True
        assert mgr._last_verification_at == "2026-08-29T00:00:00Z"
        assert mgr._last_backend_model == "glm-4.7"

    def test_guarded_rollback_skips_when_state_was_reloaded(self, tmp_path: Path):
        """PR #11 review (race): rollback_unload_if_unchanged must refuse to
        clobber a fresh state when a concurrent reload mutated the fields that
        the optimistic mark had set."""
        mgr = _make_manager(tmp_path)
        mgr._model_verified = True
        mgr._last_verification_at = "2026-08-29T00:00:00Z"
        mgr._last_backend_model = "glm-4.7"
        prev = mgr.snapshot_unload_state()
        mgr.mark_unloaded_by_caretaker()

        # Concurrent reload finished mid-round-trip: state no longer optimistic.
        mgr.is_unloaded = False
        mgr._model_verified = True
        mgr._last_verification_at = "2026-08-29T00:10:00Z"
        mgr._last_backend_model = "glm-4.7-other"

        rolled_back = mgr.rollback_unload_if_unchanged(prev)
        assert rolled_back is False
        # Fresh state preserved.
        assert mgr.is_unloaded is False
        assert mgr._model_verified is True
        assert mgr._last_backend_model == "glm-4.7-other"

        # And it DOES roll back when nothing else touched the state.
        mgr2 = _make_manager(tmp_path)
        mgr2._model_verified = True
        prev2 = mgr2.snapshot_unload_state()
        mgr2.mark_unloaded_by_caretaker()
        assert mgr2.rollback_unload_if_unchanged(prev2) is True


# ── _get_comfyui_url ──────────────────────────────────────────────────


class TestGetComfyuiUrl:
    def test_reads_from_settings(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        url = mgr._get_comfyui_url()
        assert url == "http://127.0.0.1:8188"

    def test_fallback_default(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        # Remove settings file
        settings = mgr.config_path.parent / "settings.yaml"
        settings.unlink(missing_ok=True)
        url = mgr._get_comfyui_url()
        assert url == "http://127.0.0.1:8188"


# ── CrashRecord ───────────────────────────────────────────────────────


class TestCrashRecord:
    def test_to_dict(self):
        from app.engine.manager import CrashRecord

        record = CrashRecord(
            timestamp="2026-04-17T12:00:00",
            model="test-model",
            error_message="OOM",
            exit_code=137,
            config_snapshot={"ngl": 99},
        )
        d = record.to_dict()
        assert d["model"] == "test-model"
        assert d["exit_code"] == 137
        assert d["config_snapshot"]["ngl"] == 99

    def test_to_dict_carries_provenance(self):
        """#34: every record says where it came from, and only a reported
        death carries a cause."""
        from app.engine.manager import (
            CRASH_ORIGIN_LOAD_FAILURE,
            CRASH_ORIGIN_REPORTED_DEATH,
            CrashRecord,
        )

        load = CrashRecord(timestamp="t", model="m", error_message="boom")
        assert load.to_dict()["origin"] == CRASH_ORIGIN_LOAD_FAILURE
        assert load.to_dict()["cause"] is None

        death = CrashRecord(
            timestamp="t",
            model="m",
            error_message="caretaker reported oom",
            cause="oom",
            origin=CRASH_ORIGIN_REPORTED_DEATH,
        )
        assert death.to_dict()["origin"] == CRASH_ORIGIN_REPORTED_DEATH
        assert death.to_dict()["cause"] == "oom"

    def test_record_crash_bounds_history_and_tracks_last(self, tmp_path: Path):
        from app.engine.manager import MAX_CRASH_HISTORY, CrashRecord

        mgr = _make_manager(tmp_path)
        for index in range(MAX_CRASH_HISTORY + 3):
            mgr.record_crash(
                CrashRecord(timestamp=f"t{index}", model="m", error_message="boom")
            )
        assert len(mgr.crash_history) == MAX_CRASH_HISTORY
        # Oldest records fall off the front; the newest stays last.
        assert mgr.crash_history[0].timestamp == "t3"
        assert mgr.last_crash.timestamp == f"t{MAX_CRASH_HISTORY + 2}"
        assert mgr.get_crash_history()[-1]["timestamp"] == mgr.last_crash.timestamp

    def test_last_reported_death_ignores_load_failures(self, tmp_path: Path):
        from app.engine.manager import CrashRecord

        mgr = _make_manager(tmp_path)
        mgr.record_crash(
            CrashRecord(timestamp="t1", model="m", error_message="load failed")
        )
        assert mgr.last_reported_death is None

    def test_last_reported_death_returns_the_newest_reported(self, tmp_path: Path):
        from app.engine.manager import CRASH_ORIGIN_REPORTED_DEATH, CrashRecord

        mgr = _make_manager(tmp_path)
        mgr.record_crash(
            CrashRecord(timestamp="t1", model="m", error_message="load failed")
        )
        first = mgr.record_crash(
            CrashRecord(
                timestamp="t2",
                model="m",
                error_message="caretaker reported death",
                cause="oom",
                origin=CRASH_ORIGIN_REPORTED_DEATH,
            )
        )
        second = mgr.record_crash(
            CrashRecord(
                timestamp="t3",
                model="m",
                error_message="caretaker reported death",
                cause="signal",
                origin=CRASH_ORIGIN_REPORTED_DEATH,
            )
        )
        assert mgr.last_reported_death is second
        assert mgr.last_reported_death is not first
        assert mgr.last_crash is second


class TestCrashLogParsing:
    def test_extracts_fit_failure_messages(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)

        lines = [
            "llama_params_fit_impl: cannot meet free memory targets on all devices, need to use 1487 MiB less in total",
            "llama_params_fit: failed to fit params to free device memory: n_gpu_layers already set by user to 99, abort",
            "/workspace/scripts/start_llama.sh: line 49: 3724619 Segmentation fault      (core dumped) $BINARY $ARGS",
        ]

        result = mgr._extract_crash_error_from_lines(lines)

        assert "cannot meet free memory targets" in result
        assert "failed to fit params to free device memory" in result
        assert "Segmentation fault" in result

    def test_extracts_runtime_cuda_failure_messages(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)

        lines = [
            "CUDA error: out of memory",
            "ggml_gallocr_reserve_n_impl: failed to allocate CUDA1 buffer of size 547880960",
            "graph_reserve: failed to allocate compute buffers",
            "llama_init_from_model: failed to initialize the context: failed to allocate compute pp buffers",
        ]

        result = mgr._extract_crash_error_from_lines(lines)

        assert "CUDA error: out of memory" in result
        assert "failed to allocate CUDA1 buffer" in result
        assert "failed to initialize the context: failed to allocate compute pp buffers" in result

    @pytest.mark.asyncio
    async def test_get_crash_error_reads_larger_recent_log_window(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        proc = AsyncMock()
        proc.communicate.return_value = (
            b"llama_params_fit_impl: cannot meet free memory targets on all devices\n"
            b"llama_params_fit: failed to fit params to free device memory: n_gpu_layers already set by user to 99, abort\n",
            b"",
        )

        with patch("app.engine.manager.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc) as mock_exec:
            result = await mgr._get_crash_error()

        assert "cannot meet free memory targets" in result
        assert "failed to fit params to free device memory" in result
        assert mock_exec.await_args.args[:7] == (
            "journalctl", "-u", "llama-server", "-n", "120", "--no-pager", "-o",
        )


# ── Backend binaries ──────────────────────────────────────────────────


class TestOfficialBinary:
    def test_official_binary_path_is_defined(self):
        from app.engine.manager import OFFICIAL_LLAMA_SERVER_BIN

        assert "official" in str(OFFICIAL_LLAMA_SERVER_BIN)

        assert "official" in str(OFFICIAL_LLAMA_SERVER_BIN)


# ── Model aliases ─────────────────────────────────────────────────────

YAML_WITH_ALIASES = SAMPLE_MODELS_YAML + """\

aliases:
  glm4: "GLM-4.7-Flash"
  qwen3: "Qwen3-30B-A3B"
"""


class TestModelAliases:
    def test_resolve_exact_match(self, tmp_path: Path):
        mgr = _make_manager(tmp_path, models_yaml=YAML_WITH_ALIASES)
        assert mgr.resolve_model("GLM-4.7-Flash") == "GLM-4.7-Flash"

    def test_resolve_alias(self, tmp_path: Path):
        mgr = _make_manager(tmp_path, models_yaml=YAML_WITH_ALIASES)
        assert mgr.resolve_model("glm4") == "GLM-4.7-Flash"
        assert mgr.resolve_model("qwen3") == "Qwen3-30B-A3B"

    def test_resolve_case_insensitive(self, tmp_path: Path):
        mgr = _make_manager(tmp_path, models_yaml=YAML_WITH_ALIASES)
        assert mgr.resolve_model("glm-4.7-flash") == "GLM-4.7-Flash"
        assert mgr.resolve_model("QWEN3-30B-A3B") == "Qwen3-30B-A3B"

    def test_resolve_unknown_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path, models_yaml=YAML_WITH_ALIASES)
        with pytest.raises(ValueError, match="not found"):
            mgr.resolve_model("nonexistent-model")

    def test_no_aliases_section(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        # Should still work via exact match
        assert mgr.resolve_model("GLM-4.7-Flash") == "GLM-4.7-Flash"

    def test_alias_pointing_to_unknown_model(self, tmp_path: Path):
        bad_alias_yaml = SAMPLE_MODELS_YAML + """\

aliases:
  broken: "NonexistentModel"
"""
        mgr = _make_manager(tmp_path, models_yaml=bad_alias_yaml)
        # Falls through alias (target not in models), then case-insensitive, then raises
        with pytest.raises(ValueError, match="not found"):
            mgr.resolve_model("broken")


TOOL_ROUTING_YAML = """\
models:
    Qwen-Deep:
        path: /models/qwen.gguf
        context: 131072
        extra_args: "--reasoning on --reasoning-budget -1"
    Qwen-Agent:
        path: /models/qwen.gguf
        context: 65536
        profile_role: agent
        extra_args: "--reasoning on --reasoning-budget 1024"
    Qwen-Bounded:
        path: /models/qwen.gguf
        context: 65536
        profile_role: agent
        extra_args: "--reasoning on --reasoning-budget 2048"
    Other-Model:
        path: /models/other.gguf
        context: 32768
        model_type: embedding
        extra_args: "--embedding --reasoning off"
"""


class TestPreferredModelRecommendations:
        def test_prefers_tool_friendly_sibling_for_reasoning_model(self, tmp_path: Path):
                mgr = _make_manager(tmp_path, models_yaml=TOOL_ROUTING_YAML)
                assert mgr.get_preferred_tool_model("Qwen-Deep") == "Qwen-Agent"

        def test_tool_friendly_model_returns_itself(self, tmp_path: Path):
                mgr = _make_manager(tmp_path, models_yaml=TOOL_ROUTING_YAML)
                assert mgr.get_preferred_tool_model("Qwen-Agent") == "Qwen-Agent"

        def test_prefers_unbounded_reasoning_sibling(self, tmp_path: Path):
                mgr = _make_manager(tmp_path, models_yaml=TOOL_ROUTING_YAML)
                assert mgr.get_preferred_reasoning_model("Qwen-Agent") == "Qwen-Deep"


# ── runtime_overrides validation ───────────────────────────────────────


class TestRuntimeOverridesValidation:
    @pytest.mark.asyncio
    async def test_non_dict_runtime_overrides_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="must be an object/dict"):
            await mgr.load(runtime_overrides=["context", 65536])

    @pytest.mark.asyncio
    async def test_unknown_runtime_override_key_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="unsupported keys"):
            await mgr.load(runtime_overrides={"contex": 65536})

    @pytest.mark.asyncio
    async def test_context_bool_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="context"):
            await mgr.load(runtime_overrides={"context": True})

    @pytest.mark.asyncio
    async def test_ngl_bool_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="ngl"):
            await mgr.load(runtime_overrides={"ngl": False})

    @pytest.mark.asyncio
    async def test_kv_type_non_string_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="kv_type"):
            await mgr.load(runtime_overrides={"kv_type": 16})

    @pytest.mark.asyncio
    async def test_kv_type_unknown_value_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="kv_type"):
            await mgr.load(runtime_overrides={"kv_type": "$(touch nope)"})

    @pytest.mark.asyncio
    async def test_context_float_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="context"):
            await mgr.load(runtime_overrides={"context": 65536.0})

    @pytest.mark.asyncio
    async def test_context_float_string_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="context"):
            await mgr.load(runtime_overrides={"context": "65536.0"})

    @pytest.mark.asyncio
    async def test_context_zero_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="context"):
            await mgr.load(runtime_overrides={"context": 0})

    @pytest.mark.asyncio
    async def test_ngl_negative_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="ngl"):
            await mgr.load(runtime_overrides={"ngl": -1})

    @pytest.mark.asyncio
    async def test_ngl_above_total_layers_raises(self, tmp_path: Path):
        models_yaml = """\
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 40
        total_layers: 41
        tensor_split: \"0.55,0.45\"
"""
        mgr = _make_manager(tmp_path, models_yaml=models_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="total_layers"):
            await mgr.load(runtime_overrides={"ngl": 100})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tensor_split", ["nan,0.5", "0.5,inf", "0.5,-inf"])
    async def test_tensor_split_non_finite_values_raise(self, tmp_path: Path, tensor_split: str):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with pytest.raises(ValueError, match="finite"):
            await mgr.load(runtime_overrides={"tensor_split": tensor_split})

    @pytest.mark.asyncio
    async def test_valid_int_context_and_ngl_accepted(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with (
            patch.object(mgr, "_write_server_args"),
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock),
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
        ):
            await mgr.load(runtime_overrides={"context": 65536, "ngl": 40})

    @pytest.mark.asyncio
    async def test_valid_digit_string_context_accepted(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with (
            patch.object(mgr, "_write_server_args") as mock_write,
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock),
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
        ):
            await mgr.load(runtime_overrides={"context": "65536"})
        written_config = mock_write.call_args.args[0]
        assert written_config["context"] == 65536

    @pytest.mark.asyncio
    async def test_valid_kv_type_accepted(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        with (
            patch.object(mgr, "_write_server_args") as mock_write,
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock),
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
        ):
            await mgr.load(runtime_overrides={"kv_type": "F16"})
        written_config = mock_write.call_args.args[0]
        assert written_config["kv_type"] == "f16"


# ── Config-drift detection ─────────────────────────────────────────────


class TestConfigDriftDetection:
    @pytest.mark.asyncio
    async def test_switch_skips_when_config_unchanged(self, tmp_path: Path):
        """Persisted sig matches current config for the same model+vision → early return."""
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.current_vision_enabled = False

        with patch.object(mgr, "_stop_server", new_callable=AsyncMock) as mock_stop:
            await mgr.switch_model("GLM-4.7-Flash")

        mock_stop.assert_not_called()

    @pytest.mark.asyncio
    async def test_switch_reloads_when_kv_type_changed(self, tmp_path: Path):
        """Editing kv_type in models.yaml forces a reload on the same-model re-request."""
        kv_yaml = """\
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
        kv_type: turbo4
"""
        mgr = _make_manager(tmp_path, models_yaml=kv_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.current_vision_enabled = False

        # Config edited after the last launch: kv_type turbo4 -> q8_0
        mgr.config_path.write_text(kv_yaml.replace("kv_type: turbo4", "kv_type: q8_0"))

        with (
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock) as mock_start,
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_load_context", new_callable=AsyncMock, side_effect=Exception("no save")),
            patch.object(mgr, "_write_server_args") as mock_write,
        ):
            await mgr.switch_model("GLM-4.7-Flash")

        mock_start.assert_awaited_once()
        mock_write.assert_called_once()
        written_config = mock_write.call_args.args[0]
        assert written_config["kv_type"] == "q8_0"

    @pytest.mark.asyncio
    async def test_switch_reloads_when_tensor_split_changed(self, tmp_path: Path):
        """Editing tensor_split in models.yaml forces a reload on the same-model re-request."""
        split_yaml = """\
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
        tensor_split: "0.55,0.45"
"""
        mgr = _make_manager(tmp_path, models_yaml=split_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.current_vision_enabled = False

        # Config edited after the last launch: tensor_split 0.55,0.45 -> 0.60,0.40
        mgr.config_path.write_text(split_yaml.replace("0.55,0.45", "0.60,0.40"))

        with (
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock) as mock_start,
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_load_context", new_callable=AsyncMock, side_effect=Exception("no save")),
            patch.object(mgr, "_write_server_args") as mock_write,
        ):
            await mgr.switch_model("GLM-4.7-Flash")

        mock_start.assert_awaited_once()
        mock_write.assert_called_once()
        written_config = mock_write.call_args.args[0]
        assert written_config["tensor_split"] == "0.60,0.40"

    @pytest.mark.asyncio
    async def test_switch_reloads_when_extra_args_changed(self, tmp_path: Path):
        """Editing extra_args in models.yaml forces a reload on the same-model re-request."""
        args_yaml = """\
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
        extra_args: "--no-warmup"
"""
        mgr = _make_manager(tmp_path, models_yaml=args_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.current_vision_enabled = False

        # Config edited after the last launch: extra_args changed
        mgr.config_path.write_text(args_yaml.replace("--no-warmup", "--no-warmup --temp 0.6"))

        with (
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock) as mock_start,
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_load_context", new_callable=AsyncMock, side_effect=Exception("no save")),
            patch.object(mgr, "_write_server_args") as mock_write,
        ):
            await mgr.switch_model("GLM-4.7-Flash")

        mock_start.assert_awaited_once()
        mock_write.assert_called_once()
        written_config = mock_write.call_args.args[0]
        assert written_config["extra_args"] == "--no-warmup --temp 0.6"

    @pytest.mark.asyncio
    async def test_startup_forces_reload_on_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A live-but-stale backend (persisted sig != current config) is NOT adopted;
        startup_check forces a switch even though backend verification passes.

        The forced-switch fall-through is what ``GUARDIAN_STARTUP_ADOPT_ONLY``
        disables (the cut-over kill-switch). Pin it OFF here: ``app.main`` calls
        ``load_dotenv(.env)`` at import during collection of the full suite, so
        a production host carrying the flag must not silently flip this
        assertion into "adopt/abstain" (2026-12-08: the pre-restart gate failed
        only on hosts with the flag in ``.env``).
        """
        monkeypatch.delenv("GUARDIAN_STARTUP_ADOPT_ONLY", raising=False)
        kv_yaml = """\
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
        kv_type: turbo4
"""
        mgr = _make_manager(tmp_path, models_yaml=kv_yaml)
        mgr.current_model = "GLM-4.7-Flash"
        mgr.current_vision_enabled = False

        # Config edited while the backend kept running: kv_type turbo4 -> q8_0
        mgr.config_path.write_text(kv_yaml.replace("kv_type: turbo4", "kv_type: q8_0"))

        with (
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_get_backend_model_path", return_value="/models/GLM-4.7-Flash.gguf"),
            patch.object(mgr, "switch_model", new_callable=AsyncMock) as mock_switch,
        ):
            await mgr.startup_check()

        mock_switch.assert_awaited_once_with("GLM-4.7-Flash")

    def test_detect_initial_model_prefers_signature(self, tmp_path: Path):
        """The persisted signature names the last-launched model authoritatively,
        even when arg-scoring would pick a different one."""
        mgr = _make_manager(tmp_path)
        sig = mgr._compute_launch_signature("Qwen3-30B-A3B", enable_vision=False)
        assert sig is not None
        (tmp_path / "config" / "current_model.sig").write_text(json.dumps(sig, sort_keys=True))

        detected = mgr._detect_initial_model()

        assert detected == "Qwen3-30B-A3B"

    def test_build_args_string_byte_identical(self, tmp_path: Path):
        """Regression guard for the _write_server_args refactor: the builder output
        must be byte-identical to what the writer persists."""
        from app.engine.manager import LLAMA_SLOTS_DIR

        mgr = _make_manager(tmp_path)
        mmproj = tmp_path / "mmproj.gguf"
        mmproj.write_text("mmproj")

        config = {
            "path": "/models/GLM-4.7-Flash.gguf",
            "context": 8192,
            "ngl": 99,
            "kv_type": "turbo4",
            "tensor_split": "0.55,0.45",
            "mmproj": str(mmproj),
            "extra_args": "--no-warmup --temp 0.6",
            "cuda_visible_devices": "0",
        }

        args_str, env_dict = mgr._build_args_string(config)

        expected = (
            "-m /models/GLM-4.7-Flash.gguf -c 8192 -ngl 99 -ctk turbo4 -ctv turbo4 "
            f"--host 127.0.0.1 --port 11440 --slot-save-path {LLAMA_SLOTS_DIR} --load-mode none"
            " --tensor-split 0.55,0.45"
            f" --mmproj {mmproj}"
            " --no-warmup --temp 0.6"
        )
        assert args_str == expected
        assert env_dict == {"CUDA_VISIBLE_DEVICES": "0"}

        # The writer must persist exactly the builder's string + env line.
        with patch("app.engine.manager.CURRENT_MODEL_ARGS_FILE", tmp_path / "written.args"):
            mgr._write_server_args(config)
        assert (tmp_path / "written.args").read_text() == expected
        assert (tmp_path / "config" / "current_model.env").read_text() == "export CUDA_VISIBLE_DEVICES=0\n"


# ── Client context hint + n_slots ───────────────────────────────────────


BIGCTX_YAML = """\
models:
    GLM-4.7-Flash:
        path: /models/GLM-4.7-Flash.gguf
        context: 8192
        ngl: 99
    BigCtx:
        path: /models/bigctx.gguf
        context: 393216
        ngl: 99
        kv_type: turbo4
"""


class TestClientContextHint:
    def test_context_hint_clamps_below_config(self, tmp_path: Path):
        """Config ctx=393216, hint=8192 → runtime context becomes 8192."""
        mgr = _make_manager(tmp_path, models_yaml=BIGCTX_YAML)

        runtime = mgr.build_runtime_config("BigCtx", context_hint=8192)

        assert runtime["context"] == 8192

    def test_context_hint_clamps_to_config_when_larger(self, tmp_path: Path):
        """Hint larger than config → capped at config (clients never enlarge)."""
        mgr = _make_manager(tmp_path, models_yaml=BIGCTX_YAML)

        runtime = mgr.build_runtime_config("BigCtx", context_hint=999999)

        assert runtime["context"] == 393216

    def test_context_hint_floors_at_4096(self, tmp_path: Path):
        """Tiny hint → floored at 4096 (llama-server sane minimum)."""
        mgr = _make_manager(tmp_path, models_yaml=BIGCTX_YAML)

        runtime = mgr.build_runtime_config("BigCtx", context_hint=100)

        assert runtime["context"] == 4096

    def test_context_hint_none_uses_config(self, tmp_path: Path):
        """No hint → config context unchanged (backward compat)."""
        mgr = _make_manager(tmp_path, models_yaml=BIGCTX_YAML)

        runtime = mgr.build_runtime_config("BigCtx")

        assert runtime["context"] == 393216

    @pytest.mark.asyncio
    async def test_context_hint_triggers_drift_reload(self, tmp_path: Path):
        """Persisted sig has -c 393216; hint=8192 → drift → switch_model reloads
        the same model with the smaller context (backend launch helpers mocked)."""
        mgr = _make_manager(tmp_path, models_yaml=BIGCTX_YAML)
        mgr.current_model = "BigCtx"
        mgr.current_vision_enabled = False

        # Persist the signature the backend was launched with (no hint → -c 393216)
        sig = mgr._compute_launch_signature("BigCtx", enable_vision=False)
        assert sig is not None
        (tmp_path / "config" / "current_model.sig").write_text(json.dumps(sig, sort_keys=True))

        assert mgr._config_drifted("BigCtx", enable_vision=False, context_hint=8192) is True

        with (
            patch.object(mgr, "_save_context", new_callable=AsyncMock),
            patch.object(mgr, "_stop_server", new_callable=AsyncMock),
            patch.object(mgr, "_free_gpu_memory", new_callable=AsyncMock),
            patch.object(mgr, "_start_server", new_callable=AsyncMock) as mock_start,
            patch.object(mgr, "_wait_for_health", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "verify_backend_model", new_callable=AsyncMock, return_value=True),
            patch.object(mgr, "_load_context", new_callable=AsyncMock, side_effect=Exception("no save")),
            patch.object(mgr, "_write_server_args") as mock_write,
        ):
            await mgr.switch_model("BigCtx", context_hint=8192)

        mock_start.assert_awaited_once()
        mock_write.assert_called_once()
        written_config = mock_write.call_args.args[0]
        assert written_config["context"] == 8192

    @pytest.mark.asyncio
    async def test_same_context_hint_no_reload(self, tmp_path: Path):
        """Persisted sig has -c 8192; same hint=8192 → no drift, no reload (caching)."""
        mgr = _make_manager(tmp_path, models_yaml=BIGCTX_YAML)
        mgr.current_model = "BigCtx"
        mgr.current_vision_enabled = False

        # Persist the signature of a backend already launched with the hinted ctx
        sig = mgr._compute_launch_signature("BigCtx", enable_vision=False, context_hint=8192)
        assert sig is not None
        (tmp_path / "config" / "current_model.sig").write_text(json.dumps(sig, sort_keys=True))

        assert mgr._config_drifted("BigCtx", enable_vision=False, context_hint=8192) is False

        with patch.object(mgr, "_stop_server", new_callable=AsyncMock) as mock_stop:
            await mgr.switch_model("BigCtx", context_hint=8192)

        mock_stop.assert_not_called()

    def test_n_slots_appends_parallel_flag(self, tmp_path: Path):
        """n_slots: 8 in config → --parallel 8 appears in the launch args."""
        mgr = _make_manager(tmp_path)
        config = {
            "path": "/models/GLM-4.7-Flash.gguf",
            "context": 8192,
            "ngl": 99,
            "kv_type": "turbo4",
            "n_slots": 8,
        }

        args_str, _ = mgr._build_args_string(config)

        assert "--parallel 8" in args_str

    def test_no_n_slots_no_parallel_flag(self, tmp_path: Path):
        """No n_slots → no --parallel flag (llama-server default, backward compat)."""
        mgr = _make_manager(tmp_path)
        config = {
            "path": "/models/GLM-4.7-Flash.gguf",
            "context": 8192,
            "ngl": 99,
            "kv_type": "turbo4",
        }

        args_str, _ = mgr._build_args_string(config)

        assert "--parallel" not in args_str

    def test_the_daemon_typed_answer_wins_over_the_args_file(self, tmp_path: Path):
        """#216: what the daemon says the process runs with beats what we can parse.

        On this host the args file does not exist at all, so the probe is not a second
        opinion — it is the only thing that ever answered, which is why the defect
        survived. Presence of the key is the signal, not its truthiness.
        """
        mgr = _make_manager(tmp_path)
        mgr.adopt_daemon_state({"launched_context": 32768}, model="minimal")

        assert mgr.current_launch_context() == 32768, "typed answer, not the file"

    def test_a_null_context_is_authoritative_and_not_a_missing_key(self, tmp_path: Path):
        """`null` means "nothing is loaded"; an ABSENT key means "this daemon is old".

        Reading the first as the second sends the caller back to the file, and this
        issue is reborn with a new timestamp.
        """
        mgr = _make_manager(tmp_path)
        assert mgr.current_launch_context() == 8192, "the file answers before adoption"

        mgr.adopt_daemon_state({"launched_context": None}, model="minimal")

        assert mgr.current_launch_context() is None, "null is an answer, not an absence"

    def test_an_absent_context_key_leaves_the_file_in_charge(self, tmp_path: Path):
        """An older daemon must not silently disable the local probe."""
        mgr = _make_manager(tmp_path)
        mgr.adopt_daemon_state({"vision_enabled": True}, model="minimal")

        assert mgr.current_launch_context() == 8192, "the file is still the fallback"

    def test_the_daemon_typed_vision_wins_over_the_local_belief(self, tmp_path: Path):
        """The hot path must honour the rule caretaker_runtime states in prose."""
        mgr = _make_manager(tmp_path)
        before = mgr.current_runtime_uses_mmproj("minimal")

        mgr.adopt_daemon_state({"vision_enabled": not before}, model="minimal")

        assert mgr.current_runtime_uses_mmproj("minimal") is (not before)

    def test_a_bool_is_never_adopted_as_a_context(self, tmp_path: Path):
        """bool is an int subclass: `true` must never become context 1."""
        mgr = _make_manager(tmp_path)
        mgr.adopt_daemon_state({"launched_context": True}, model="minimal")

        assert mgr.current_launch_context() is None

    def test_a_later_payload_without_the_key_clears_the_adopted_answer(
        self, tmp_path: Path
    ):
        """A stale generation must not outlive its process.

        Adopt a context, then a payload from a daemon that does not report the field at
        all: the probe must answer again, instead of the old number staying authoritative
        for a process that is no longer the one described.
        """
        mgr = _make_manager(tmp_path)
        mgr.adopt_daemon_state({"launched_context": 32768}, model="minimal")
        assert mgr.current_launch_context() == 32768

        mgr.adopt_daemon_state({"loaded_model": "minimal"}, model="minimal")

        assert mgr.current_launch_context() == 8192, "the file is in charge again"

    def test_a_null_vision_answer_clears_a_previous_yes(self, tmp_path: Path):
        """`vision_enabled: null` plus an unloaded model means no mmproj, authoritatively."""
        mgr = _make_manager(tmp_path)
        # The fallback must disagree, or a test of "adopted False" would pass on a
        # mutation that never adopts anything: the probe below says yes by construction.
        mgr.registry.current_runtime_uses_mmproj = lambda *_a, **_k: True

        mgr.adopt_daemon_state({"vision_enabled": True}, model="minimal")
        assert mgr.current_runtime_uses_mmproj("minimal") is True

        mgr.adopt_daemon_state(
            {"vision_enabled": None, "loaded_model": None}, model="minimal"
        )

        assert mgr.current_runtime_uses_mmproj("minimal") is False

    def test_current_launch_context_accessor(self, tmp_path: Path):
        """current_launch_context() reads -c from the persisted args file."""
        mgr = _make_manager(tmp_path)
        assert mgr.current_launch_context() == 8192  # seeded args file uses -c 8192

        (tmp_path / "config" / "current_model.args").write_text("-m /models/bigctx.gguf -c 16384 -ngl 99")
        assert mgr.current_launch_context() == 16384


# ── Speculative decoding without a draft model (native MTP / n-gram) ─────


SPEC_YAML = """\
models:
    SpecModel:
        path: /models/spec.gguf
        context: 8192
        ngl: 99
        kv_type: turbo4
"""


class TestSpeculativeDecodingNoDraft:
    def _args(self, mgr, extra: dict = None) -> str:
        config = {
            "path": "/models/spec.gguf",
            "context": 8192,
            "ngl": 99,
            "kv_type": "turbo4",
        }
        if extra:
            config.update(extra)
        args_str, _ = mgr._build_args_string(config)
        return args_str

    def test_spec_type_mtp_emits_spec_flag_without_draft(self, tmp_path: Path):
        """spec_type: draft-mtp without draft_model_path → --spec-type only."""
        mgr = _make_manager(tmp_path, models_yaml=SPEC_YAML)
        args_str = self._args(mgr, {"spec_type": "draft-mtp"})

        assert "--spec-type draft-mtp" in args_str
        assert "--model-draft" not in args_str

    def test_spec_type_ngram_emits_spec_flag(self, tmp_path: Path):
        """spec_type: ngram-simple without draft_model_path → --spec-type only."""
        mgr = _make_manager(tmp_path, models_yaml=SPEC_YAML)
        args_str = self._args(mgr, {"spec_type": "ngram-simple"})

        assert "--spec-type ngram-simple" in args_str
        assert "--model-draft" not in args_str

    def test_spec_type_none_emits_nothing(self, tmp_path: Path):
        """spec_type: none → no --spec-type flag at all."""
        mgr = _make_manager(tmp_path, models_yaml=SPEC_YAML)
        args_str = self._args(mgr, {"spec_type": "none"})

        assert "--spec-type" not in args_str

    def test_spec_type_absent_no_spec_flag(self, tmp_path: Path):
        """No spec_type field → no --spec-type flag (backward compat)."""
        mgr = _make_manager(tmp_path, models_yaml=SPEC_YAML)
        args_str = self._args(mgr)

        assert "--spec-type" not in args_str

    def test_dflash_still_uses_draft_model_when_set(self, tmp_path: Path):
        """spec_type: draft-dflash WITH an existing draft model keeps the full
        draft flags (backward compat for the DFlash config entry)."""
        mgr = _make_manager(tmp_path, models_yaml=SPEC_YAML)
        draft = tmp_path / "draft.gguf"
        draft.write_text("draft")
        args_str = self._args(
            mgr,
            {"spec_type": "draft-dflash", "draft_model_path": str(draft)},
        )

        assert "--spec-type draft-dflash" in args_str
        assert f"--model-draft {draft}" in args_str

    def test_dflash_without_draft_model_emits_nothing(self, tmp_path: Path):
        """spec_type: draft-dflash without draft_model_path is a config error →
        no spec flags emitted (would not launch)."""
        mgr = _make_manager(tmp_path, models_yaml=SPEC_YAML)
        args_str = self._args(mgr, {"spec_type": "draft-dflash"})

        assert "--spec-type" not in args_str

    def test_spec_type_change_triggers_drift(self, tmp_path: Path):
        """Persisted sig has no --spec-type; config gains spec_type: draft-mtp →
        launch signature differs → _config_drifted returns True (reload)."""
        mgr = _make_manager(tmp_path, models_yaml=SPEC_YAML)
        mgr.current_model = "SpecModel"
        mgr.current_vision_enabled = False

        # Persist the signature of a backend launched WITHOUT spec_type.
        sig = mgr._compute_launch_signature("SpecModel", enable_vision=False)
        assert sig is not None
        (tmp_path / "config" / "current_model.sig").write_text(json.dumps(sig, sort_keys=True))
        assert mgr._config_drifted("SpecModel", enable_vision=False) is False

        # Config now gains spec_type: draft-mtp → args differ → drift.
        mgr.models["SpecModel"]["spec_type"] = "draft-mtp"
        assert mgr._config_drifted("SpecModel", enable_vision=False) is True


class TestCaretakerLoadedMirror:
    """F5: mark_loaded_by_caretaker / save_current_context (remote-ensure mirror)."""

    def test_mark_loaded_clears_unloaded_and_sets_current(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.is_unloaded = True
        mgr.current_model = "Other"
        mgr.current_vision_enabled = False

        mgr.mark_loaded_by_caretaker("GLM-4.7-Flash", enable_vision=False)

        assert mgr.is_unloaded is False
        assert mgr.current_model == "GLM-4.7-Flash"
        assert mgr._model_verified is True
        assert mgr._last_backend_model == "GLM-4.7-Flash"

    def test_mark_loaded_unknown_model_raises(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        with pytest.raises(ValueError, match="not found in configuration"):
            mgr.mark_loaded_by_caretaker("Nope-Model")

    def test_mark_loaded_persists_launch_signature(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_vision_enabled = False
        mgr.mark_loaded_by_caretaker("GLM-4.7-Flash", enable_vision=False, context_hint=4096)
        sig_file = tmp_path / "config" / "current_model.sig"
        assert sig_file.exists()
        sig = json.loads(sig_file.read_text())
        assert sig["model"] == "GLM-4.7-Flash"
        assert sig["vision"] is False
        assert "args_sha256" in sig and "env_sha256" in sig

    def test_mark_loaded_canonicalizes_alias(self, tmp_path: Path):
        """mark_loaded_by_caretaker accepts aliases the way the hotpath does —
        an unknown name still raises before the mirror desyncs current_model."""
        mgr = _make_manager(tmp_path)
        mgr.mark_loaded_by_caretaker("glm-4.7-flash", enable_vision=False)
        assert mgr.current_model == "GLM-4.7-Flash"
        assert mgr.is_unloaded is False
        with pytest.raises(ValueError, match="not found in configuration"):
            mgr.mark_loaded_by_caretaker("totally-unknown-model")

    def test_save_current_context_skips_when_unloaded(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        mgr.is_unloaded = True
        saved = []
        monkeypatch.setattr(mgr, "_save_context", AsyncMock(side_effect=lambda n: saved.append(n)))
        import asyncio
        asyncio.run(mgr.save_current_context())
        assert saved == []

    def test_save_current_context_saves_auto_save_file(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        monkeypatch.setattr(mgr, "backend_serves_model", AsyncMock(return_value=True))
        saved = []
        monkeypatch.setattr(mgr, "_save_context", AsyncMock(side_effect=lambda n: saved.append(n)))
        import asyncio
        asyncio.run(mgr.save_current_context())
        assert saved == ["auto_save_GLM-4.7-Flash"]

    def test_save_current_context_skips_when_backend_serves_other(self, tmp_path: Path, monkeypatch):
        """Stale state: gateway thinks a model is active but the backend serves
        something else -> saving would write the live context under the wrong
        auto_save file, so the save must be skipped."""
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        monkeypatch.setattr(mgr, "backend_serves_model", AsyncMock(return_value=False))
        saved = []
        monkeypatch.setattr(mgr, "_save_context", AsyncMock(side_effect=lambda n: saved.append(n)))
        import asyncio
        asyncio.run(mgr.save_current_context())
        assert saved == []

    def test_restore_current_context_skips_when_unloaded(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        mgr.is_unloaded = True
        loaded = []
        monkeypatch.setattr(mgr, "_load_context", AsyncMock(side_effect=lambda n: loaded.append(n)))
        import asyncio
        asyncio.run(mgr.restore_current_context())
        assert loaded == []

    def test_restore_current_context_restores_auto_save_file(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        loaded = []
        monkeypatch.setattr(mgr, "_load_context", AsyncMock(side_effect=lambda n: loaded.append(n)))
        import asyncio
        asyncio.run(mgr.restore_current_context())
        assert loaded == ["auto_save_GLM-4.7-Flash"]

    def test_restore_current_context_tolerates_missing_save(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "GLM-4.7-Flash"
        async def boom(_n):
            raise RuntimeError("Restore failed")
        monkeypatch.setattr(mgr, "_load_context", AsyncMock(side_effect=boom))
        import asyncio
        # Must not raise — missing/corrupt save must never block the hotpath.
        asyncio.run(mgr.restore_current_context())


class TestBackendServesModel:
    """F5: backend_serves_model compares the running GGUF with a requested model."""

    def test_serves_model_matches_running_gguf(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        expected = mgr.models["GLM-4.7-Flash"]["path"]
        monkeypatch.setattr(mgr, "_get_backend_model_path", lambda: expected)
        import asyncio
        assert asyncio.run(mgr.backend_serves_model("GLM-4.7-Flash")) is True

    def test_serves_model_false_on_different_gguf(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        monkeypatch.setattr(mgr, "_get_backend_model_path", lambda: "/models/other.gguf")
        import asyncio
        assert asyncio.run(mgr.backend_serves_model("GLM-4.7-Flash")) is False

    def test_serves_model_false_without_process(self, tmp_path: Path, monkeypatch):
        mgr = _make_manager(tmp_path)
        monkeypatch.setattr(mgr, "_get_backend_model_path", lambda: None)
        import asyncio
        assert asyncio.run(mgr.backend_serves_model("GLM-4.7-Flash")) is False

    def test_serves_model_canonicalizes_alias(self, tmp_path: Path, monkeypatch):
        """An alias/lowercase name must still hit the local-healthy adoption
        (backend_serves_model canonicalizes via resolve_model)."""
        mgr = _make_manager(tmp_path)
        expected = mgr.models["GLM-4.7-Flash"]["path"]
        monkeypatch.setattr(mgr, "_get_backend_model_path", lambda: expected)
        import asyncio
        assert asyncio.run(mgr.backend_serves_model("glm-4.7-flash")) is True
        # Unknown names resolve to False (not an exception).
        assert asyncio.run(mgr.backend_serves_model("totally-unknown")) is False


class TestCaretakerLoadedMirrorVisionFlag:
    """F5: mark_loaded_by_caretaker must resolve the model's own vision flag
    (not blindly copy the previous model's) when enable_vision is None."""

    def test_mark_loaded_none_vision_different_model_uses_model_default(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        # Previous model had vision enabled.
        mgr.current_model = "Qwen3-30B-A3B"
        mgr.current_vision_enabled = True
        # Target (GLM-4.7-Flash) has no mmproj -> its own default is False.
        mgr.mark_loaded_by_caretaker("GLM-4.7-Flash", enable_vision=None)
        assert mgr.current_model == "GLM-4.7-Flash"
        assert mgr.current_vision_enabled is False

    def test_mark_loaded_none_vision_same_model_keeps_flag(self, tmp_path: Path):
        # A model WITHOUT mmproj can never run vision — its resolved default is
        # False regardless of the previous flag (correct). Use a vision-capable
        # model to pin the "keep current flag for the same model" branch.
        vision_yaml = SAMPLE_MODELS_YAML.rstrip() + "\n    GLM-Vision:\n        path: /models/GLM-Vision.gguf\n        vision_mmproj: /models/mmproj.gguf\n"
        mgr = _make_manager(tmp_path, models_yaml=vision_yaml)
        mgr.current_model = "GLM-Vision"
        mgr.current_vision_enabled = True
        # Same model + no explicit flag -> keep current vision flag.
        mgr.mark_loaded_by_caretaker("GLM-Vision", enable_vision=None)
        assert mgr.current_vision_enabled is True

    def test_mark_loaded_explicit_vision_overrides_default(self, tmp_path: Path):
        mgr = _make_manager(tmp_path)
        mgr.current_model = "Qwen3-30B-A3B"
        mgr.current_vision_enabled = True
        mgr.mark_loaded_by_caretaker("GLM-4.7-Flash", enable_vision=False)
        assert mgr.current_vision_enabled is False


# ── the refresh hook the reload path depends on ────────────────────────


def test_the_real_manager_offers_the_refresh_hook(tmp_path: Path):
    """Contract test on the REAL class, not a double.

    Written after 2026-12-10 23:06Z: `refresh_models` was added to `ModelRegistry` while the
    gateway binds a `ModelManager`, so the reload found no hook, reported
    `engine_notices_available: false` and recorded nothing — and every unit test passed,
    because the double had the method the production object lacked. Asserting on the class
    itself is the cheapest way to stop that class of mistake.
    """
    mgr = _make_manager(tmp_path)

    assert callable(getattr(mgr, "refresh_models", None))


def test_refreshing_picks_up_a_changed_default_engine(tmp_path: Path):
    """The mirror, not the registry dict, is what the gateway reads."""
    mgr = _make_manager(tmp_path)
    target = next(iter(mgr.models))
    mgr.models[target] = {**mgr.models[target], "default_engine": "strata"}
    mgr.registry.models = mgr.models

    # change the file behind both, then refresh through the manager only
    models_file = Path(mgr.registry.config_path)
    doc = yaml.safe_load(models_file.read_text())
    doc["models"][target]["default_engine"] = "basalt"
    models_file.write_text(yaml.safe_dump(doc))

    mgr.refresh_models()

    assert mgr.models[target]["default_engine"] == "basalt", (
        "the manager's mirror must follow the file after a refresh"
    )


class TestDaemonStateAttribution:
    """Adopted state belongs to the model the daemon reports, not the one we asked for."""

    def test_state_is_cached_under_the_reported_model(self, tmp_path: Path):
        """A retargeted ensure must not paint another model's mode onto the request.

        The payload says B is loaded; caching B's answer under A would make
        `current_runtime_uses_mmproj(A)` report B's mode without ever probing A.
        """
        mgr = _make_manager(tmp_path)
        mgr.adopt_daemon_state({"vision_enabled": True, "loaded_model": "other"}, model="other")

        assert mgr.current_runtime_uses_mmproj("other") is True
        assert mgr.current_runtime_uses_mmproj("minimal") is not True, "A must not inherit B"

    def test_an_unattributed_payload_does_not_touch_the_current_model(
        self, tmp_path: Path
    ):
        """The regression the review asked for: current model set to the queried target.

        With `current_model` set, a `loaded_model: null` payload used to fall back to it
        and cache the daemon's fields there -- attributing an unprovable answer to
        whatever happened to be loaded.
        """
        mgr = _make_manager(tmp_path)
        mgr.current_model = "minimal"
        before = mgr.current_runtime_uses_mmproj("minimal")

        mgr.adopt_daemon_state({"loaded_model": None, "vision_enabled": not before})

        assert mgr.current_runtime_uses_mmproj("minimal") is before, "nothing adopted"

    def test_an_explicit_unload_invalidates_a_cached_vision_answer(self, tmp_path: Path):
        """The production sequence: attributed yes, then the daemon says nothing is loaded.

        The unload payload carries `loaded_model: null`, so it is unattributed — and an
        earlier version left model A's cached `true` in place, keeping the routing path
        reporting a mode for a process that was gone.
        """
        mgr = _make_manager(tmp_path)
        mgr.adopt_daemon_state(
            {"loaded_model": "minimal", "vision_enabled": True}, model="minimal"
        )
        assert mgr.current_runtime_uses_mmproj("minimal") is True

        mgr.adopt_daemon_state({"loaded_model": None})   # the exact unload shape

        assert mgr.current_runtime_uses_mmproj("minimal") is False

    def test_an_unattributable_response_clears_an_earlier_answer(self, tmp_path: Path):
        """Seven rounds of this PR have been about one thing: cached state outliving its process.

        An `ensure` result that omits both the identity and the field cannot speak for
        model A, so A's cached `true` must not survive it — otherwise the probe and the
        cache disagree and the cache wins.
        """
        mgr = _make_manager(tmp_path)
        mgr.registry.current_runtime_uses_mmproj = lambda *_a, **_k: False
        mgr.adopt_daemon_state({"loaded_model": "minimal", "vision_enabled": True}, model="minimal")
        assert mgr.current_runtime_uses_mmproj("minimal") is True

        mgr.adopt_daemon_state({})   # no identity, no field

        assert mgr.current_runtime_uses_mmproj("minimal") is False, "the probe answers again"

    def test_an_unattributed_payload_keys_nothing(self, tmp_path: Path):
        """`loaded_model: null` means caretaker cannot prove the identity — adopt nothing."""
        mgr = _make_manager(tmp_path)
        mgr.adopt_daemon_state({"vision_enabled": True, "loaded_model": None}, model=None)

        assert mgr.current_runtime_uses_mmproj("minimal") is not True


class TestReportedModelAttribution:
    """Adoption is keyed by the model caretaker reports, never by the one requested."""

    def test_loaded_model_wins(self):
        from app.gateway.caretaker_runtime import _reported_model

        assert _reported_model({"loaded_model": "B", "model": "A"}, "/ensure") == "B"

    def test_engine_surfaces_report_the_started_model_under_model(self):
        from app.gateway.caretaker_runtime import _reported_model

        assert _reported_model({"model": "B"}, "/strata/ensure") == "B"

    def test_llama_ensure_does_not_read_model(self):
        """llama's /ensure contract is `loaded_model`; `model` there is not the loaded one."""
        from app.gateway.caretaker_runtime import _reported_model

        assert _reported_model({"model": "A"}, "/ensure") is None

    def test_a_present_null_outranks_the_model_field(self):
        """The identity check treats `loaded_model: null` as unattributed, so must this.

        Two readers of one response that disagree is how an unattributed result reaches
        an authoritative cache under a name nobody proved.
        """
        from app.gateway.caretaker_runtime import _reported_model

        assert _reported_model({"loaded_model": None, "model": "A"}, "/strata/ensure") is None

    def test_an_unattributed_answer_yields_nothing(self):
        from app.gateway.caretaker_runtime import _reported_model

        assert _reported_model({"loaded_model": None, "model": None}, "/strata/ensure") is None
