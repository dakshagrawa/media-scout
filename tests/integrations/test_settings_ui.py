"""Offline tests for plugins/media-scout/scripts/settings_ui.py."""
from __future__ import annotations

from html.parser import HTMLParser
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from urllib import error as urllib_error
from urllib import request as urllib_request

import pytest

ROOT = Path(__file__).resolve().parents[2]
UI_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "settings_ui.py"


def _load_ui():
    spec = importlib.util.spec_from_file_location("settings_ui_test", UI_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["settings_ui_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_settings_ui_refuses_non_loopback_host(tmp_path):
    mod = _load_ui()
    with pytest.raises(ValueError, match="non_loopback_settings_host_refused"):
        mod.create_server(tmp_path / "routing.json", host="0.0.0.0", port=0)


def test_settings_ui_auth_save_and_simulate(tmp_path):
    mod = _load_ui()
    cfg_path = tmp_path / "routing.json"
    server, token = mod.create_server(cfg_path, host="127.0.0.1", port=0, token="fixed-test-token")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # Unauthenticated /api/state fails closed with 401.
        with pytest.raises(urllib_error.HTTPError) as exc_info:
            urllib_request.urlopen(f"{base}/api/state", timeout=5)
        assert exc_info.value.code == 401

        # HTML page loads with security headers and valid inline JS.
        with urllib_request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("X-Frame-Options") == "DENY"
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            html = resp.read().decode("utf-8")
            assert "Media Scout Routing Settings" in html
            assert 'export MEDIA_SCOUT_ROUTING_CONFIG=""' not in html
            assert 'export MEDIA_SCOUT_ROUTING_CONFIG=\\"' in html
            class _ScriptExtractor(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self._in_script = False
                    self.parts: list[str] = []

                def handle_starttag(self, tag, attrs):
                    if tag.lower() == "script":
                        self._in_script = True

                def handle_endtag(self, tag):
                    if tag.lower() == "script":
                        self._in_script = False

                def handle_data(self, data):
                    if self._in_script:
                        self.parts.append(data)

            parser = _ScriptExtractor()
            parser.feed(html)
            script_src = "".join(parser.parts)
            assert script_src.strip()
            assert 'const TOKEN = "fixed-test-token";' in script_src
            if shutil.which("node"):
                js_file = tmp_path / "inline_check.js"
                js_file.write_text(script_src, encoding="utf-8")
                chk = subprocess.run(
                    ["node", "--check", str(js_file)],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                assert chk.returncode == 0, chk.stderr

        # Authenticated GET /api/state returns defaults.
        req = urllib_request.Request(f"{base}/api/state", headers={"X-Media-Scout-Token": token})
        with urllib_request.urlopen(req, timeout=5) as resp:
            state = json.loads(resp.read().decode("utf-8"))
        cfg = state["config"]
        cfg["default_agent"] = "hermes_cli"
        cfg["platforms"]["discord"]["enabled"] = True
        cfg["platforms"]["discord"]["owner_ids"] = ["1001"]
        cfg["platforms"]["discord"]["channel_ids"] = ["3003"]

        # Reject secrets in config.
        bad_cfg = json.loads(json.dumps(cfg))
        bad_cfg["platforms"]["discord"]["bot_token"] = "forbidden"
        bad_req = urllib_request.Request(
            f"{base}/api/config",
            data=json.dumps(bad_cfg).encode("utf-8"),
            headers={"X-Media-Scout-Token": token, "Content-Type": "application/json"},
            method="PUT",
        )
        with pytest.raises(urllib_error.HTTPError) as exc_bad:
            urllib_request.urlopen(bad_req, timeout=5)
        assert exc_bad.value.code == 422

        # Save valid config.
        put_req = urllib_request.Request(
            f"{base}/api/config",
            data=json.dumps(cfg).encode("utf-8"),
            headers={"X-Media-Scout-Token": token, "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib_request.urlopen(put_req, timeout=5) as resp:
            saved = json.loads(resp.read().decode("utf-8"))
        assert saved["config"]["default_agent"] == "hermes_cli"
        assert cfg_path.is_file()

        # Simulate admission against saved config.
        sim_req = urllib_request.Request(
            f"{base}/api/simulate",
            data=json.dumps(
                {
                    "platform": "discord",
                    "sender_id": "1001",
                    "channel_id": "3003",
                    "text": "https://www.instagram.com/reel/AbCdEf12345/",
                }
            ).encode("utf-8"),
            headers={"X-Media-Scout-Token": token, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(sim_req, timeout=5) as resp:
            sim = json.loads(resp.read().decode("utf-8"))
        assert sim["status"] == "admitted"
        assert sim["target_agent"] == "hermes_cli"
        assert sim["auto_routing_enabled"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
