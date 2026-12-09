"""Shared fixtures for the engine-dispatch tests.

A real ``ModelManager`` over a temporary provider document plus caretaker's own
catalog shape (``default_engine: strata`` with an ``engines.strata`` block and
no ``path``).  Kept in a non-test module so it can be imported from more than
one test module without dragging any test collection along.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

from app.engine.manager import ModelManager

STRATA_MODEL = "qwen4-35b-a3b-loop"
LLAMA_MODEL = "llama-3.2-3b"

#: Provider document shape (identity only, as on the host).
PROVIDER_YAML = """\
engine_urls:
  llama: http://127.0.0.1:11440/v1
  strata: http://127.0.0.1:11460/v1
models:
  llama-3.2-3b:
    brand: llama
  {model}:
    brand: qwen
launch_settings_file: {launch}
"""

#: Caretaker's catalogue shape for a strata entry: launch/engine fields and NO
#: ``path`` (there is nothing for llama-server to launch).
LAUNCH_YAML = """\
models:
  llama-3.2-3b:
    path: /models/llama-3.2-3b.gguf
    context: 4096
    ngl: 99
  {model}:
    default_engine: strata
    engines:
      strata:
        model: {model}
        data_dir: /state/strata
        gpu: 0
        layer_split: 0.5
        exe: /usr/local/bin/strata
        tokenizer: /models/qwen4/tokenizer.json
        cwd: /opt/strata
        model_name: {model}
        args: --ctx 262144
"""


def make_strata_manager(tmp_path: Path, model: str = STRATA_MODEL) -> ModelManager:
    """A real manager over caretaker's catalog shape (strata entry has no path).

    The production crash lived inside this manager's
    ``mark_loaded_by_caretaker``, so the request-hotpath test wires the real
    method in — a stub that mocks it hides the defect.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    launch = config_dir / "models.local.settings.yaml"
    launch.write_text(LAUNCH_YAML.format(model=model))
    models = config_dir / "ai-node-local.settings.yaml"
    models.write_text(PROVIDER_YAML.format(model=model, launch=launch))
    (config_dir / "current_model.args").write_text("-m /models/llama-3.2-3b.gguf -c 4096")
    with patch("app.engine.manager.subprocess.run") as run:
        run.return_value = Mock(returncode=1, stdout="")
        return ModelManager(config_path=str(models))
