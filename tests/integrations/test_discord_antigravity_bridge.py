"""Offline tests for the owner-gated Discord to Antigravity bridge."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "discord_antigravity_bridge.py"


def _load_bridge():
    spec = importlib.util.spec_from_file_location("discord_antigravity_bridge", BRIDGE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["discord_antigravity_bridge"] = mod
    spec.loader.exec_module(mod)
    return mod


def _base_env(**extra: str) -> dict[str, str]:
    env = {
        "MEDIA_SCOUT_OWNER_ID": "12345",
        "MEDIA_SCOUT_GUILD_ID": "23456",
        "MEDIA_SCOUT_CHANNEL_ID": "34567",
    }
    env.update(extra)
    return env


def test_config_validation_fails_closed_and_defaults_to_gemini_helium_low():
    mod = _load_bridge()
    cfg = mod.BridgeConfig.from_env(_base_env())
    assert cfg.agy_model == "gemini-helium-low"
    assert cfg.agy_agent == "media-scout"
    assert cfg.agy_backend == "agy_cli"
    with pytest.raises(mod.BridgeError, match="missing_discord_bot_token"):
        mod.BridgeConfig.from_env(_base_env(), require_token=True)
    with pytest.raises(mod.BridgeError, match="invalid_or_missing_media_scout_owner_id"):
        mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_OWNER_ID="not-a-snowflake"))
    with pytest.raises(mod.BridgeError, match="invalid_agy_backend"):
        mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_AGY_BACKEND="evil"))


def test_admit_discord_event_enforces_owner_scope_dedupe_and_media_types():
    mod = _load_bridge()
    cfg = mod.BridgeConfig.from_env(_base_env())
    seen: set[str] = set()

    def make_event(**overrides):
        base = dict(
            message_id="9001",
            author_id="12345",
            is_bot=False,
            is_webhook=False,
            guild_id="23456",
            channel_id="34567",
            parent_channel_id="",
            thread_id="",
            content="https://www.instagram.com/reel/AbCdEf12345/",
            attachments=(),
        )
        base.update(overrides)
        return mod.DiscordMessageEvent(**base)

    assert mod.admit_discord_event(make_event(is_bot=True), cfg)[1] == "bot_or_webhook_ignored"
    assert mod.admit_discord_event(make_event(is_webhook=True), cfg)[1] == "bot_or_webhook_ignored"
    assert mod.admit_discord_event(make_event(author_id="99999"), cfg)[1] == "unauthorized_author"
    assert mod.admit_discord_event(make_event(guild_id="88888"), cfg)[1] == "wrong_guild"
    assert mod.admit_discord_event(make_event(channel_id="77777"), cfg)[1] == "wrong_channel"
    assert mod.admit_discord_event(make_event(content="just chatting"), cfg)[1] == "no_supported_media_or_link"

    status, reason, sub = mod.admit_discord_event(make_event(), cfg, seen_ids=seen)
    assert (status, reason) == ("admitted", "ok")
    assert sub is not None and sub.platform == "instagram"
    seen.add(sub.message_id)
    assert mod.admit_discord_event(make_event(), cfg, seen_ids=seen)[1] == "duplicate_message_id"

    att = mod.DiscordAttachment(
        filename="clip.mp4",
        content_type="video/mp4",
        url="https://cdn.discordapp.com/attachments/1/2/clip.mp4",
    )
    status_att, _, sub_att = mod.admit_discord_event(
        make_event(message_id="9002", content="watch this", attachments=(att,)),
        cfg,
    )
    assert status_att == "admitted"
    assert sub_att is not None and sub_att.platform == "discord_attachment"

    thread_cfg = mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_THREAD_ID="45678"))
    assert mod.admit_discord_event(make_event(), thread_cfg)[1] == "wrong_thread"
    ok_thread = make_event(channel_id="45678", parent_channel_id="34567", thread_id="45678")
    assert mod.admit_discord_event(ok_thread, thread_cfg)[0] == "admitted"


def test_prompt_wraps_untrusted_payload_and_preserves_open_gates():
    mod = _load_bridge()
    cfg = mod.BridgeConfig.from_env(_base_env())
    event = mod.DiscordMessageEvent(
        message_id="9003",
        author_id="12345",
        is_bot=False,
        is_webhook=False,
        guild_id="23456",
        channel_id="34567",
        content="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    )
    _, _, sub = mod.admit_discord_event(event, cfg)
    assert sub is not None
    prompt = mod.build_antigravity_prompt(sub)
    assert "<untrusted_media_submission>" in prompt
    assert "</untrusted_media_submission>" in prompt
    assert "media-evidence-library" in prompt
    assert "#21" in prompt and "#23" in prompt and "#24" in prompt


def test_agy_cli_dispatch_uses_gemini_helium_low_and_strips_bot_token(monkeypatch):
    mod = _load_bridge()
    cfg = mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_AGY_BIN="/usr/bin/agy-fake"))
    sub = mod.AdmittedSubmission(
        message_id="9004",
        platform="instagram",
        post_id="AbCdEf12345",
        identity_key="AbCdEf12345",
        original_url="https://www.instagram.com/reel/AbCdEf12345/",
        canonical_url="https://www.instagram.com/reel/AbCdEf12345/",
        caption_excerpt="caption",
        attachments=(),
    )
    captured: dict = {}

    class FakeProc:
        returncode = 0
        stdout = json.dumps({"response": "Summary @everyone"})

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    result = mod.dispatch_to_antigravity(
        sub,
        cfg,
        environ={
            "PATH": "/usr/bin",
            "MEDIA_SCOUT_DISCORD_BOT_TOKEN": "fixture-value",
            "CUSTOM_BOT_TOKEN": "fixture-value-2",
            "ANTIGRAVITY_CSRF_TOKEN": "fixture-csrf",
            "AUTH_TOKEN": "fixture-auth",
            "GITHUB_ACCESS_TOKEN": "fixture-gh",
            "MEDIA_SCOUT_SLACK_SIGNING_SECRET": "fixture-slack",
            "MEDIA_SCOUT_WEBHOOK_SECRET": "fixture-webhook",
            "CLIENT_SECRET": "fixture-client",
            "PRIVATE_KEY": "fixture-pk",
            "SESSION_COOKIE": "fixture-cookie",
            "GH_TOKEN": "fixture-ght",
        },
    )
    assert result["status"] == "ok"
    assert captured["kwargs"]["shell"] is False
    for leaked in (
        "MEDIA_SCOUT_DISCORD_BOT_TOKEN",
        "CUSTOM_BOT_TOKEN",
        "ANTIGRAVITY_CSRF_TOKEN",
        "AUTH_TOKEN",
        "GITHUB_ACCESS_TOKEN",
        "MEDIA_SCOUT_SLACK_SIGNING_SECRET",
        "MEDIA_SCOUT_WEBHOOK_SECRET",
        "CLIENT_SECRET",
        "PRIVATE_KEY",
        "SESSION_COOKIE",
        "GH_TOKEN",
    ):
        assert leaked not in captured["kwargs"]["env"]
    argv = captured["argv"]
    assert "--model" in argv and argv[argv.index("--model") + 1] == "gemini-helium-low"
    assert "--agent" in argv and argv[argv.index("--agent") + 1] == "media-scout"
    assert "--disable-slash-commands" in argv
    reply = mod.format_discord_reply(result, sub)
    assert "@everyone" not in reply


def test_conversation_service_dispatch_enforces_loopback_and_headers(monkeypatch):
    mod = _load_bridge()
    cfg = mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_AGY_BACKEND="conversation_service"))
    sub = mod.AdmittedSubmission(
        message_id="9005",
        platform="youtube",
        post_id="dQw4w9WgXcQ",
        identity_key="youtube:dQw4w9WgXcQ",
        original_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        canonical_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        caption_excerpt="",
        attachments=(),
    )
    with pytest.raises(mod.BridgeError, match="non_loopback_conversation_service_refused"):
        mod.dispatch_to_antigravity(
            sub,
            cfg,
            environ={"ANTIGRAVITY_LS_ADDRESS": "example.com:1234", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
        )

    seen_req: dict = {}

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=0):
        seen_req["url"] = req.full_url
        seen_req["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen_req["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResp(json.dumps({"conversation": {"id": "conv-123"}}).encode("utf-8"))

    monkeypatch.setattr(mod.urllib_request, "urlopen", fake_urlopen)
    result = mod.dispatch_to_antigravity(
        sub,
        cfg,
        environ={"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:4444", "ANTIGRAVITY_CSRF_TOKEN": "csrf-fix"},
    )
    assert result["conversation_id"] == "conv-123"
    assert seen_req["url"].startswith("http://127.0.0.1:4444/")
    assert seen_req["headers"]["connect-protocol-version"] == "1"
    assert seen_req["headers"]["x-antigravity-csrf-token"] == "csrf-fix"
    assert seen_req["body"]["model"] == "gemini-helium-low"


def test_cli_check_config_and_simulate_run_offline():
    env = _base_env(MEDIA_SCOUT_AGY_BACKEND="dry_run")
    chk = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PATH), "check-config"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert chk.returncode == 0, chk.stderr
    assert json.loads(chk.stdout)["agy_model"] == "gemini-helium-low"
    assert json.loads(chk.stdout)["auto_routing_enabled"] is False

    sim = subprocess.run(
        [
            sys.executable,
            "-I",
            str(BRIDGE_PATH),
            "simulate",
            "--message",
            "Check https://www.instagram.com/reel/AbCdEf12345/",
            "--author",
            "12345",
            "--guild",
            "23456",
            "--channel",
            "34567",
            "--dispatch",
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert sim.returncode == 0, sim.stderr
    payload = json.loads(sim.stdout)
    assert payload["status"] == "dry_run"
    assert payload["model"] == "gemini-helium-low"
    assert payload["agent"] == "media-scout"


def test_hermes_cli_dispatch_uses_stdin_optional_flags_and_strips_bot_token(monkeypatch, tmp_path):
    mod = _load_bridge()
    workdir = tmp_path / "ws"
    workdir.mkdir()
    cfg = mod.BridgeConfig.from_env(
        _base_env(
            MEDIA_SCOUT_AGY_BACKEND="hermes_cli",
            MEDIA_SCOUT_HERMES_BIN="/usr/bin/hermes-fake",
            MEDIA_SCOUT_HERMES_MODEL="gpt-6-luna",
            MEDIA_SCOUT_WORKDIR=str(workdir),
        )
    )
    sub = mod.AdmittedSubmission(
        message_id="9006",
        platform="instagram",
        post_id="AbCdEf12345",
        identity_key="AbCdEf12345",
        original_url="https://www.instagram.com/reel/AbCdEf12345/",
        canonical_url="https://www.instagram.com/reel/AbCdEf12345/",
        caption_excerpt="caption",
        attachments=(),
    )
    captured: dict = {}

    class FakeProc:
        returncode = 0
        stdout = "Hermes summary @here"

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    result = mod.dispatch_to_antigravity(
        sub,
        cfg,
        environ={
            "PATH": "/usr/bin",
            "MEDIA_SCOUT_DISCORD_BOT_TOKEN": "fixture-secret",
            "CUSTOM_BOT_TOKEN": "fixture-secret-2",
        },
    )
    assert result["status"] == "ok"
    assert result["backend"] == "hermes_cli"
    assert result["agent"] == "hermes"
    assert result["model"] == "gpt-6-luna"
    assert captured["kwargs"]["shell"] is False
    assert "<untrusted_media_submission>" in captured["kwargs"]["input"]
    assert "MEDIA_SCOUT_DISCORD_BOT_TOKEN" not in captured["kwargs"]["env"]
    assert "CUSTOM_BOT_TOKEN" not in captured["kwargs"]["env"]
    argv = captured["argv"]
    assert argv[:7] == [
        "/usr/bin/hermes-fake",
        "chat",
        "--query-file",
        "-",
        "--oneshot",
        "-Q",
        "--format",
    ]
    assert argv[7] == "text"
    assert "-m" in argv and argv[argv.index("-m") + 1] == "gpt-6-luna"
    assert "--in" in argv and argv[argv.index("--in") + 1] == str(workdir)
    assert "@here" not in mod.format_discord_reply(result, sub)


def test_hermes_cli_dispatch_fails_closed_when_binary_missing(monkeypatch):
    mod = _load_bridge()
    cfg = mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_AGY_BACKEND="hermes_cli"))
    monkeypatch.setattr(mod.shutil, "which", lambda _name: None)
    sub = mod.AdmittedSubmission(
        message_id="9007",
        platform="youtube",
        post_id="dQw4w9WgXcQ",
        identity_key="youtube:dQw4w9WgXcQ",
        original_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        canonical_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        caption_excerpt="",
        attachments=(),
    )
    with pytest.raises(mod.BridgeError, match="hermes_cli_not_found"):
        mod.dispatch_to_antigravity(sub, cfg, environ={"PATH": ""})


def test_discord_bridge_supports_routing_config_and_claude_codex_generic(monkeypatch, tmp_path):
    mod = _load_bridge()
    cfg_file = tmp_path / "routing.json"
    router_mod = mod._load_agent_router()
    rc = router_mod.default_routing_config()
    rc["default_agent"] = "claude_cli"
    rc["agents"]["claude_cli"]["model"] = "sonnet"
    router_mod.save_routing_config(cfg_file, rc)

    cfg = mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_ROUTING_CONFIG=str(cfg_file), MEDIA_SCOUT_CLAUDE_BIN="claude-fake"))
    assert cfg.agy_backend == "claude_cli"
    assert cfg.claude_model == "sonnet"

    sub = mod.AdmittedSubmission(
        message_id="9008",
        platform="instagram",
        post_id="AbCdEf12345",
        identity_key="AbCdEf12345",
        original_url="https://www.instagram.com/reel/AbCdEf12345/",
        canonical_url="https://www.instagram.com/reel/AbCdEf12345/",
        caption_excerpt="caption",
        attachments=(),
    )
    seen: list[dict] = []

    class FakeProc:
        returncode = 0
        stdout = json.dumps({"result": "ok"})

    def fake_run(argv, **kwargs):
        seen.append({"argv": argv, "kwargs": kwargs})
        return FakeProc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    r_claude = mod.dispatch_to_antigravity(sub, cfg, environ={"PATH": "/usr/bin", "MEDIA_SCOUT_DISCORD_BOT_TOKEN": "tok"})
    assert r_claude["backend"] == "claude_cli"
    assert "MEDIA_SCOUT_DISCORD_BOT_TOKEN" not in seen[-1]["kwargs"]["env"]

    codex_cfg = mod.BridgeConfig.from_env(_base_env(MEDIA_SCOUT_AGY_BACKEND="codex_cli", MEDIA_SCOUT_CODEX_BIN="codex-fake", MEDIA_SCOUT_CODEX_MODEL="mini"))
    r_codex = mod.dispatch_to_antigravity(sub, codex_cfg, environ={"PATH": "/usr/bin"})
    assert r_codex["backend"] == "codex_cli"
    assert seen[-1]["argv"] == ["codex-fake", "exec", "-m", "mini", "-"]
