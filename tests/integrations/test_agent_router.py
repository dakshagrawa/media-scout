"""Offline unit tests for plugins/media-scout/scripts/agent_router.py."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
ROUTER_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "agent_router.py"


def _load_router():
    spec = importlib.util.spec_from_file_location("agent_router_test", ROUTER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agent_router_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_default_config_is_valid_and_keeps_auto_routing_off():
    mod = _load_router()
    cfg = mod.default_routing_config()
    validated = mod.validate_routing_config(cfg)
    assert validated["version"] == 1
    assert validated["default_agent"] == "agy_cli"
    assert validated["policy"]["auto_routing_enabled"] is False
    assert validated["agents"]["agy_cli"]["model"] == "gemini-helium-low"
    assert all(p["enabled"] is False for p in validated["platforms"].values())


@pytest.mark.parametrize(
    "bad_key",
    ["bot_token", "discord_token", "signing_secret", "password", "browser_cookie", "api_key"],
)
def test_validate_routing_config_refuses_secret_fields(bad_key):
    mod = _load_router()
    cfg = mod.default_routing_config()
    cfg["platforms"]["discord"][bad_key] = "nope"
    with pytest.raises(mod.RouterError, match="secret_field_forbidden"):
        mod.validate_routing_config(cfg)


def test_validate_routing_config_blocks_auto_routing_and_shells():
    mod = _load_router()
    cfg = mod.default_routing_config()
    cfg["policy"]["auto_routing_enabled"] = True
    with pytest.raises(mod.RouterError, match="auto_routing_blocked_open_gates"):
        mod.validate_routing_config(cfg)

    cfg2 = mod.default_routing_config()
    cfg2["agents"]["generic_cli"]["argv"] = ["bash", "-c", "echo hi"]
    with pytest.raises(mod.RouterError, match="shell_invocation_refused"):
        mod.validate_routing_config(cfg2)


def test_save_and_load_routing_config_atomic_and_refuses_symlink(tmp_path):
    mod = _load_router()
    cfg_path = tmp_path / "routing_config.json"
    cfg = mod.default_routing_config()
    cfg["default_agent"] = "claude_cli"
    cfg["platforms"]["slack"]["enabled"] = True
    cfg["platforms"]["slack"]["owner_ids"] = ["U100"]
    mod.save_routing_config(cfg_path, cfg)
    loaded = mod.load_routing_config(cfg_path)
    assert loaded["default_agent"] == "claude_cli"
    assert loaded["platforms"]["slack"]["owner_ids"] == ["U100"]
    if os.name != "nt":
        assert (cfg_path.stat().st_mode & 0o777) == 0o600

    link = tmp_path / "link.json"
    try:
        link.symlink_to(cfg_path)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(mod.RouterError, match="symlink_config_refused"):
        mod.load_routing_config(link)


def test_dispatch_prompt_claude_codex_and_generic_strip_secrets(monkeypatch, tmp_path):
    mod = _load_router()
    captured: list[dict] = []

    class FakeProc:
        returncode = 0
        stdout = json.dumps({"result": "ok summary"})

    def fake_run(argv, **kwargs):
        captured.append({"argv": argv, "kwargs": kwargs})
        return FakeProc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    env = {
        "PATH": "/usr/bin",
        "MEDIA_SCOUT_DISCORD_BOT_TOKEN": "tok-d",
        "MEDIA_SCOUT_TELEGRAM_BOT_TOKEN": "tok-t",
        "MEDIA_SCOUT_SLACK_SIGNING_SECRET": "sec-s",
        "MEDIA_SCOUT_WEBHOOK_SECRET": "sec-w",
        "OPENAI_API_KEY": "key-x",
    }

    r_claude = mod.dispatch_prompt(
        "hello",
        agent="claude_cli",
        agent_cfg={"bin": "claude-fake", "model": "sonnet"},
        environ=env,
    )
    assert r_claude["backend"] == "claude_cli"
    assert r_claude["summary"] == "ok summary"
    assert captured[-1]["argv"] == ["claude-fake", "-p", "--output-format", "json", "--model", "sonnet"]
    assert captured[-1]["kwargs"]["shell"] is False
    assert captured[-1]["kwargs"]["input"] == "hello"
    for secret_key in ("MEDIA_SCOUT_DISCORD_BOT_TOKEN", "MEDIA_SCOUT_TELEGRAM_BOT_TOKEN", "MEDIA_SCOUT_SLACK_SIGNING_SECRET", "MEDIA_SCOUT_WEBHOOK_SECRET", "OPENAI_API_KEY"):
        assert secret_key not in captured[-1]["kwargs"]["env"]

    r_codex = mod.dispatch_prompt(
        "hello codex",
        agent="codex_cli",
        agent_cfg={"bin": "codex-fake", "model": "mini", "workdir": str(tmp_path)},
        environ=env,
    )
    assert r_codex["backend"] == "codex_cli"
    assert captured[-1]["argv"] == ["codex-fake", "exec", "-m", "mini", "-C", str(tmp_path), "-"]
    assert captured[-1]["kwargs"]["input"] == "hello codex"

    fake_exe = tmp_path / "custom-agent"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    r_gen = mod.dispatch_prompt(
        "hello generic",
        agent="generic_cli",
        agent_cfg={"argv": [str(fake_exe), "--stdin"]},
        environ=env,
    )
    assert r_gen["backend"] == "generic_cli"
    assert captured[-1]["argv"] == [str(fake_exe), "--stdin"]


def test_cli_init_set_route_and_detect(tmp_path):
    cfg_path = tmp_path / "routing.json"
    init = subprocess.run(
        [sys.executable, "-I", str(ROUTER_PATH), "init-config", "--path", str(cfg_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert init.returncode == 0, init.stderr
    upd = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROUTER_PATH),
            "set-route",
            "--path",
            str(cfg_path),
            "--platform",
            "telegram",
            "--target-agent",
            "codex_cli",
            "--enabled",
            "true",
            "--model",
            "test-model",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert upd.returncode == 0, upd.stderr
    payload = json.loads(upd.stdout)["config"]
    assert payload["platforms"]["telegram"]["enabled"] is True
    assert payload["platforms"]["telegram"]["target_agent"] == "codex_cli"
    assert payload["agents"]["codex_cli"]["model"] == "test-model"

    det = subprocess.run(
        [sys.executable, "-I", str(ROUTER_PATH), "detect"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert det.returncode == 0, det.stderr
    assert json.loads(det.stdout)["auto_routing_enabled"] is False


def test_bool_timeout_ignored(monkeypatch):
    mod = _load_router()
    captured: dict = {}

    class FakeProc:
        returncode = 0
        stdout = json.dumps({"result": "ok"})

    def fake_run(argv, **kwargs):
        captured["timeout"] = kwargs["timeout"]
        return FakeProc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    mod.dispatch_prompt(
        "hi",
        agent="claude_cli",
        agent_cfg={"bin": "claude-fake", "timeout_s": True},
        environ={"PATH": "/usr/bin"},
    )
    assert captured["timeout"] == mod.DEFAULT_TIMEOUT_S


def test_generic_cli_model_refused(tmp_path):
    cfg_path = tmp_path / "routing.json"
    subprocess.run([sys.executable, "-I", str(ROUTER_PATH), "init-config", "--path", str(cfg_path)], check=True)
    bad = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROUTER_PATH),
            "set-route",
            "--path",
            str(cfg_path),
            "--default-agent",
            "generic_cli",
            "--model",
            "should-fail",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["reason"] == "model_not_supported_for_agent:generic_cli"
