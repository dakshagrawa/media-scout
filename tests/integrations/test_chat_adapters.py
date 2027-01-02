"""Offline unit tests for plugins/media-scout/scripts/chat_adapters.py."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
ADAPTERS_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "chat_adapters.py"


def _load_adapters():
    spec = importlib.util.spec_from_file_location("chat_adapters_test", ADAPTERS_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["chat_adapters_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_telegram_normalizer_and_admission():
    mod = _load_adapters()
    ev = mod.normalize_telegram_update(
        {
            "update_id": 10,
            "message": {
                "message_id": 42,
                "from": {"id": 1001, "is_bot": False},
                "chat": {"id": 2002},
                "text": "Check https://www.instagram.com/reel/AbCdEf12345/",
            },
        }
    )
    assert ev is not None
    assert ev.platform == "telegram"
    assert ev.sender_id == "1001"
    cfg = {"enabled": True, "owner_ids": ["1001"], "channel_ids": ["2002"], "allow_web_links": True}
    seen: set[str] = set()
    status, reason, sub = mod.admit_chat_event(ev, cfg, seen_ids=seen)
    assert (status, reason) == ("admitted", "ok")
    assert sub is not None and sub.platform == "instagram"
    seen.add(sub.event_id)
    assert mod.admit_chat_event(ev, cfg, seen_ids=seen)[1] == "duplicate_event_id"

    assert mod.admit_chat_event(ev, {"enabled": True, "owner_ids": []})[1] == "owner_allowlist_required"
    assert mod.admit_chat_event(ev, {"enabled": False, "owner_ids": ["1001"]})[1] == "platform_disabled"
    assert mod.admit_chat_event(ev, {"enabled": True, "owner_ids": ["9999"]})[1] == "unauthorized_author"


def test_slack_signature_and_normalizer():
    mod = _load_adapters()
    body = b'{"event_id":"Ev1","team_id":"T1","type":"event_callback","event":{"type":"message","user":"U1","channel":"C1","ts":"1.2","text":"https://www.youtube.com/watch?v=dQw4w9WgXcQ"}}'
    secret = "test-signing-secret"
    ts = "1700000000"
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    assert mod.verify_slack_signature(body, ts, sig, secret, now=1700000050) is True
    assert mod.verify_slack_signature(body, ts, sig, secret, now=1700001000) is False
    assert mod.verify_slack_signature(body, ts, "v0=bad", secret, now=1700000050) is False

    ev = mod.normalize_slack_event(json.loads(body))
    assert ev is not None
    assert (ev.platform, ev.workspace_id, ev.channel_id, ev.sender_id) == ("slack", "T1", "C1", "U1")

    bot_ev = mod.normalize_slack_event(
        {"type": "event_callback", "event": {"type": "message", "bot_id": "B1", "text": "hi"}}
    )
    assert bot_ev is not None and bot_ev.is_bot is True


def test_teams_google_chat_whatsapp_and_generic_webhook():
    mod = _load_adapters()
    teams_ev = mod.normalize_teams_activity(
        {
            "type": "message",
            "id": "m1",
            "from": {"id": "u1", "role": "user"},
            "conversation": {"id": "conv1"},
            "channelData": {"team": {"id": "team1"}},
            "text": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        }
    )
    assert teams_ev is not None and teams_ev.platform == "teams" and teams_ev.workspace_id == "team1"

    gchat_ev = mod.normalize_google_chat_event(
        {
            "type": "MESSAGE",
            "space": {"name": "spaces/AAA"},
            "message": {
                "name": "spaces/AAA/messages/1",
                "sender": {"name": "users/123", "type": "HUMAN"},
                "thread": {"name": "spaces/AAA/threads/9"},
                "text": "https://www.instagram.com/reel/AbCdEf12345/",
            },
        }
    )
    assert gchat_ev is not None and gchat_ev.platform == "google_chat" and gchat_ev.thread_id == "spaces/AAA/threads/9"

    wa_evs = mod.normalize_whatsapp_webhook(
        {
            "entry": [
                {
                    "id": "waba-1",
                    "changes": [
                        {
                            "value": {
                                "metadata": {"phone_number_id": "pn-1"},
                                "messages": [
                                    {"id": "wamid.1", "from": "15550001111", "type": "text", "text": {"body": "https://example.com/post"}}
                                ],
                            }
                        }
                    ],
                }
            ]
        }
    )
    assert len(wa_evs) == 1 and wa_evs[0].platform == "whatsapp" and wa_evs[0].channel_id == "pn-1"

    wh_body = b'{"platform":"discord","event_id":"e1","sender_id":"1001","text":"hi"}'
    wh_sig = "sha256=" + hmac.new(b"wh-sec", wh_body, hashlib.sha256).hexdigest()
    assert mod.verify_hmac_sha256(wh_body, wh_sig, "wh-sec") is True
    assert mod.verify_hmac_sha256(wh_body, "sha256=wrong", "wh-sec") is False
    wh_ev = mod.normalize_generic_webhook(json.loads(wh_body))
    assert wh_ev is not None and wh_ev.event_id == "e1"

    assert "@everyone" not in mod.neutralize_mentions("ping @everyone <!channel>")
    assert "<!channel>" not in mod.neutralize_mentions("ping @everyone <!channel>")


def test_cli_list_platforms_and_simulate(tmp_path):
    router_path = ROOT / "plugins" / "media-scout" / "scripts" / "agent_router.py"
    cfg_path = tmp_path / "routing.json"
    subprocess.run([sys.executable, "-I", str(router_path), "init-config", "--path", str(cfg_path)], check=True)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["default_agent"] = "dry_run"
    cfg["platforms"]["telegram"]["enabled"] = True
    cfg["platforms"]["telegram"]["owner_ids"] = ["1001"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    lst = subprocess.run(
        [sys.executable, "-I", str(ADAPTERS_PATH), "list-platforms"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert lst.returncode == 0
    assert "whatsapp" in json.loads(lst.stdout)["platforms"]

    payload = json.dumps(
        {
            "update_id": 1,
            "message": {
                "message_id": 2,
                "from": {"id": 1001, "is_bot": False},
                "chat": {"id": 2002},
                "text": "https://www.instagram.com/reel/AbCdEf12345/",
            },
        }
    )
    sim = subprocess.run(
        [sys.executable, "-I", str(ADAPTERS_PATH), "simulate", "--config", str(cfg_path), "--platform", "telegram", "--payload", payload],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sim.returncode == 0, sim.stderr
    data = json.loads(sim.stdout)
    assert data["status"] == "admitted"
    assert data["target_agent"] == "dry_run"
    assert "<untrusted_media_submission>" in data["prompt"]


def test_webhook_server_query_path_and_empty_body(tmp_path, monkeypatch):
    import os
    import socket
    import time
    from urllib import error as urllib_error
    from urllib import request as urllib_request

    router_path = ROOT / "plugins" / "media-scout" / "scripts" / "agent_router.py"
    cfg_path = tmp_path / "routing.json"
    subprocess.run([sys.executable, "-I", str(router_path), "init-config", "--path", str(cfg_path)], check=True)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["default_agent"] = "dry_run"
    cfg["platforms"]["slack"]["enabled"] = True
    cfg["platforms"]["slack"]["owner_ids"] = ["U1"]
    cfg["platforms"]["webhook"]["enabled"] = True
    cfg["platforms"]["webhook"]["owner_ids"] = ["U1"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    env = dict(os.environ)
    env["MEDIA_SCOUT_WEBHOOK_SECRET"] = "wh-test-secret"
    env["MEDIA_SCOUT_SLACK_SIGNING_SECRET"] = "sl-test-secret"
    proc = subprocess.Popen(
        [sys.executable, "-I", str(ADAPTERS_PATH), "run-webhook", "--config", str(cfg_path), "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline()
        assert json.loads(ready_line)["status"] == "listening"

        # Empty body returns 400 (not 413).
        empty_req = urllib_request.Request(
            f"http://127.0.0.1:{port}/webhooks/webhook",
            data=b"",
            headers={"Content-Length": "0"},
            method="POST",
        )
        try:
            urllib_request.urlopen(empty_req, timeout=5)
            raise AssertionError("expected HTTP 400")
        except urllib_error.HTTPError as exc:
            assert exc.code == 400

        # Query string on Slack URL is stripped cleanly.
        now_ts = str(int(time.time()))
        slack_body = json.dumps({"type": "url_verification", "challenge": "ok-chal"}).encode("utf-8")
        slack_sig = "v0=" + hmac.new(b"sl-test-secret", f"v0:{now_ts}:".encode() + slack_body, hashlib.sha256).hexdigest()
        slack_req = urllib_request.Request(
            f"http://127.0.0.1:{port}/webhooks/slack?retry=1",
            data=slack_body,
            headers={"X-Slack-Request-Timestamp": now_ts, "X-Slack-Signature": slack_sig},
            method="POST",
        )
        with urllib_request.urlopen(slack_req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["challenge"] == "ok-chal"

        # Same event_id across webhook and slack does not collide.
        wh_body = json.dumps({"event_id": "shared-1", "sender_id": "U1", "text": "https://www.instagram.com/reel/AbCdEf12345/"}).encode("utf-8")
        wh_sig = "sha256=" + hmac.new(b"wh-test-secret", wh_body, hashlib.sha256).hexdigest()
        wh_req = urllib_request.Request(
            f"http://127.0.0.1:{port}/webhooks/webhook",
            data=wh_body,
            headers={"X-Media-Scout-Signature": wh_sig},
            method="POST",
        )
        with urllib_request.urlopen(wh_req, timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["results"][0]["status"] == "dry_run"

        sl_msg = json.dumps(
            {
                "event_id": "shared-1",
                "team_id": "T1",
                "type": "event_callback",
                "event": {"type": "message", "user": "U1", "channel": "C1", "ts": "1.2", "text": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            }
        ).encode("utf-8")
        sl_msg_sig = "v0=" + hmac.new(b"sl-test-secret", f"v0:{now_ts}:".encode() + sl_msg, hashlib.sha256).hexdigest()
        sl_msg_req = urllib_request.Request(
            f"http://127.0.0.1:{port}/webhooks/slack?v=1",
            data=sl_msg,
            headers={"X-Slack-Request-Timestamp": now_ts, "X-Slack-Signature": sl_msg_sig},
            method="POST",
        )
        with urllib_request.urlopen(sl_msg_req, timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["results"][0]["status"] == "dry_run"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
