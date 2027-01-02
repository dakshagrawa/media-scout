"""Safety tests for install_plugin.py symlink and destination guards (#39)."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALL_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "install_plugin.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_plugin_safety_test", INSTALL_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["install_plugin_safety_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_install_plugin_refuses_destination_inside_source(tmp_path):
    mod = _load_installer()
    src = tmp_path / "src_plugin"
    src.mkdir()
    (src / "sources.py").write_text("# stub\n", encoding="utf-8")
    (src / "plugin.json").write_text('{"name":"media-scout","disabled":true}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="destination_inside_source"):
        mod.install_plugin("antigravity", source=src, dest=src / "nested")


def test_install_plugin_refuses_symlink_source_file(tmp_path):
    mod = _load_installer()
    src = tmp_path / "src_plugin"
    src.mkdir()
    (src / "sources.py").write_text("# stub\n", encoding="utf-8")
    (src / "plugin.json").write_text('{"name":"media-scout","disabled":true}\n', encoding="utf-8")
    secret = tmp_path / "outside.txt"
    secret.write_text("not-for-copy\n", encoding="utf-8")
    link = src / "leaked.txt"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(ValueError, match="symlink_source_refused"):
        mod.install_plugin("antigravity", source=src, dest=tmp_path / "dst")
