"""Offline tests for install_plugin.py and eval_classifier_fixtures.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
INSTALL_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "install_plugin.py"
EVAL_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "eval_classifier_fixtures.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_install_plugin_preserves_venv_and_local_disabled_flag(tmp_path):
    mod = _load("install_plugin_test", INSTALL_PATH)
    dest = tmp_path / "installed-media-scout"
    (dest / ".venv").mkdir(parents=True)
    marker = dest / ".venv" / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    (dest / "plugin.json").write_text(json.dumps({"name": "media-scout", "disabled": False}), encoding="utf-8")

    dry = mod.install_plugin("antigravity", dest=dest, dry_run=True)
    assert dry["status"] == "dry_run"
    assert dry["preserve_disabled"] is False

    res = mod.install_plugin("antigravity", dest=dest)
    assert res["status"] == "ok"
    assert res["preserved_venv"] is True
    assert res["disabled"] is False
    assert marker.read_text(encoding="utf-8") == "keep"
    assert json.loads((dest / "plugin.json").read_text(encoding="utf-8"))["disabled"] is False
    assert (dest / ".claude-plugin" / "plugin.json").is_file()
    assert (dest / "AGENTS.md").is_file()
    assert (dest / "scripts" / "agent_router.py").is_file()


def test_eval_classifier_fixtures_dry_run_and_scoring():
    mod = _load("eval_fixtures_test", EVAL_PATH)
    assert len(mod.FIXTURES) == 8
    proc = subprocess.run(
        [sys.executable, "-I", str(EVAL_PATH), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["status"] == "dry_run"
    assert data["auto_routing_enabled"] is False
    assert data["score"]["total"] == 8
    assert data["score"]["correct"] == 8
    bad = mod.score_predictions({"on_topic_python_ci": "irrelevant"})
    assert bad["qualified"] is False
    assert bad["correct"] == 0

    loader_check = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(EVAL_PATH.parent)!r}); "
                "import eval_classifier_fixtures as m; "
                "la = m._load_local_assessment(); assert hasattr(la, 'model_revision')"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert loader_check.returncode == 0, loader_check.stderr
