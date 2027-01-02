#!/usr/bin/env python3
"""Loopback-only editable routing settings UI for Media Scout.

Pure Python 3.10+ stdlib HTTP server letting users view detected coding agents
(Antigravity, Hermes Agent, Claude Code, Codex), edit default/per-platform
routing rules, save them to a gitignored mode-0600 JSON file, and run offline
routing simulations.

Security properties:
- Refuses any non-loopback bind address (127.0.0.1, localhost, ::1 only).
- Requires a per-run random X-Media-Scout-Token header on every /api/* call.
- Enforces same-origin Origin / Sec-Fetch-Site checks and JSON Content-Type.
- Refuses any secret/token/cookie field inside saved routing JSON.
- Keeps automatic routing locked OFF until open gates #21, #23, and #24 pass.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import secrets
import sys
from typing import Any

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_BODY_BYTES = 32 * 1024

_HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Media Scout Routing Settings</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f6f7f9;
      --card: #ffffff;
      --fg: #181c24;
      --muted: #5a6475;
      --line: #dde2ea;
      --accent: #2563eb;
      --accent-fg: #ffffff;
      --warn-bg: #fff8e6;
      --warn-fg: #7a4f01;
      --ok-bg: #e9f9ef;
      --ok-fg: #14532d;
      --err-bg: #fef2f2;
      --err-fg: #991b1b;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0f131a;
        --card: #171c26;
        --fg: #e8ecf4;
        --muted: #98a2b3;
        --line: #283041;
        --accent: #3b82f6;
        --accent-fg: #ffffff;
        --warn-bg: #2e2410;
        --warn-fg: #f8d27a;
        --ok-bg: #102a1d;
        --ok-fg: #86efac;
        --err-bg: #2f1416;
        --err-fg: #fca5a5;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 24px 16px 48px;
      font: 14px/1.5 system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--fg);
    }
    .wrap { max-width: 960px; margin: 0 auto; display: grid; gap: 16px; }
    .card {
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 18px 20px;
    }
    h1 { margin: 0 0 6px; font-size: 20px; }
    h2 { margin: 0 0 12px; font-size: 15px; }
    p { margin: 0 0 8px; color: var(--muted); }
    .banner {
      padding: 10px 12px;
      border-radius: 8px;
      background: var(--warn-bg);
      color: var(--warn-fg);
      font-size: 13px;
    }
    .status { padding: 8px 12px; border-radius: 8px; font-size: 13px; margin-top: 10px; display: none; }
    .status.ok { display: block; background: var(--ok-bg); color: var(--ok-fg); }
    .status.err { display: block; background: var(--err-bg); color: var(--err-fg); }
    .chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
    .chip {
      padding: 4px 10px;
      border-radius: 999px;
      border: 1px solid var(--line);
      font-size: 12px;
    }
    .grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); }
    label { display: grid; gap: 4px; font-size: 12px; color: var(--muted); }
    input, select, textarea {
      width: 100%;
      padding: 8px 10px;
      border-radius: 8px;
      border: 1px solid var(--line);
      background: var(--bg);
      color: var(--fg);
      font: inherit;
    }
    button {
      padding: 9px 14px;
      border-radius: 8px;
      border: 1px solid transparent;
      background: var(--accent);
      color: var(--accent-fg);
      font: inherit;
      font-weight: 600;
      cursor: pointer;
    }
    button.secondary {
      background: transparent;
      color: var(--fg);
      border-color: var(--line);
    }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--line); vertical-align: top; }
    th { font-size: 12px; color: var(--muted); font-weight: 600; }
    pre {
      margin: 10px 0 0;
      padding: 12px;
      border-radius: 8px;
      background: var(--bg);
      border: 1px solid var(--line);
      overflow-x: auto;
      font-size: 12px;
    }
    .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 12px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1>Media Scout Routing Settings</h1>
      <p>Choose which coding agent receives links from each chat platform. Bot tokens stay in environment variables only, never in this config file.</p>
      <div class="banner">Automatic routing, review dispatch, and publication are locked OFF until gates #21, #23, and #24 pass.</div>
      <div id="env-chips" class="chips"></div>
    </div>

    <div class="card">
      <h2>Default Agent</h2>
      <div class="grid">
        <label>Default target agent
          <select id="default-agent"></select>
        </label>
        <label>Default model (leave blank for harness default)
          <input id="default-model" type="text" placeholder="gemini-helium-low">
        </label>
        <label>Generic CLI argv (JSON array, optional)
          <input id="generic-argv" type="text" placeholder='["my-agent", "--stdin"]'>
        </label>
      </div>
      <div class="row">
        <button id="save-btn" type="button">Save Routing Settings</button>
        <button id="reload-btn" type="button" class="secondary">Reload</button>
      </div>
      <div id="save-status" class="status"></div>
    </div>

    <div class="card">
      <h2>Per-Platform Routing</h2>
      <div style="overflow-x:auto">
        <table>
          <thead>
            <tr>
              <th>Platform</th>
              <th>Enabled</th>
              <th>Target agent</th>
              <th>Owner IDs (comma)</th>
              <th>Channel / Chat IDs (comma)</th>
              <th>Thread ID</th>
              <th>Reply</th>
            </tr>
          </thead>
          <tbody id="platforms-body"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h2>Offline Routing Simulator</h2>
      <div class="grid">
        <label>Platform
          <select id="sim-platform"></select>
        </label>
        <label>Sender ID
          <input id="sim-sender" type="text" placeholder="12345">
        </label>
        <label>Channel / Chat ID
          <input id="sim-channel" type="text" placeholder="34567">
        </label>
        <label>Message text or link
          <input id="sim-text" type="text" value="https://www.instagram.com/reel/AbCdEf12345/">
        </label>
      </div>
      <div class="row">
        <button id="sim-btn" type="button" class="secondary">Test Route Offline</button>
      </div>
      <pre id="sim-output">Run a simulation to preview admission and target agent.</pre>
    </div>

    <div class="card">
      <h2>Launch Env Placeholders</h2>
      <p>Export secrets only in your shell before starting a listener. Config path: <code id="config-path"></code></p>
      <pre id="launch-snippet"></pre>
    </div>
  </div>

  <script>
    const TOKEN = "__CSRF_TOKEN__";
    const AGENTS = ["agy_cli", "conversation_service", "hermes_cli", "claude_cli", "codex_cli", "generic_cli", "dry_run"];
    const PLATFORMS = ["discord", "telegram", "slack", "teams", "google_chat", "whatsapp", "webhook"];
    let stateConfig = null;

    function splitCsv(value) {
      return value.split(",").map(s => s.trim()).filter(Boolean);
    }

    function showStatus(msg, ok) {
      const el = document.getElementById("save-status");
      el.textContent = msg;
      el.className = "status " + (ok ? "ok" : "err");
    }

    function renderChips(env) {
      const box = document.getElementById("env-chips");
      box.replaceChildren();
      Object.entries(env.agents || {}).forEach(([k, v]) => {
        const chip = document.createElement("span");
        chip.className = "chip";
        chip.textContent = k + ": " + (v ? "installed" : "not found");
        box.appendChild(chip);
      });
    }

    function renderForm(data) {
      stateConfig = data.config;
      document.getElementById("config-path").textContent = data.config_path;
      renderChips(data.environment);

      const defSel = document.getElementById("default-agent");
      defSel.replaceChildren();
      AGENTS.forEach(a => {
        const opt = document.createElement("option");
        opt.value = a;
        opt.textContent = a;
        opt.selected = (a === stateConfig.default_agent);
        defSel.appendChild(opt);
      });
      const defModel = (stateConfig.agents[stateConfig.default_agent] || {}).model || "";
      document.getElementById("default-model").value = defModel;
      document.getElementById("generic-argv").value = JSON.stringify((stateConfig.agents.generic_cli || {}).argv || []);

      const simSel = document.getElementById("sim-platform");
      simSel.replaceChildren();
      PLATFORMS.forEach(p => {
        const opt = document.createElement("option");
        opt.value = p;
        opt.textContent = p;
        simSel.appendChild(opt);
      });

      const tbody = document.getElementById("platforms-body");
      tbody.replaceChildren();
      PLATFORMS.forEach(p => {
        const cfg = stateConfig.platforms[p];
        const tr = document.createElement("tr");
        tr.dataset.platform = p;

        const nameTd = document.createElement("td");
        nameTd.textContent = p;
        tr.appendChild(nameTd);

        const enTd = document.createElement("td");
        const enCb = document.createElement("input");
        enCb.type = "checkbox";
        enCb.checked = !!cfg.enabled;
        enCb.dataset.field = "enabled";
        enTd.appendChild(enCb);
        tr.appendChild(enTd);

        const agTd = document.createElement("td");
        const agSel = document.createElement("select");
        agSel.dataset.field = "target_agent";
        const blankOpt = document.createElement("option");
        blankOpt.value = "";
        blankOpt.textContent = "(default)";
        agSel.appendChild(blankOpt);
        AGENTS.forEach(a => {
          const opt = document.createElement("option");
          opt.value = a;
          opt.textContent = a;
          opt.selected = (a === cfg.target_agent);
          agSel.appendChild(opt);
        });
        agTd.appendChild(agSel);
        tr.appendChild(agTd);

        const ownTd = document.createElement("td");
        const ownIn = document.createElement("input");
        ownIn.type = "text";
        ownIn.dataset.field = "owner_ids";
        ownIn.value = (cfg.owner_ids || []).join(", ");
        ownTd.appendChild(ownIn);
        tr.appendChild(ownTd);

        const chTd = document.createElement("td");
        const chIn = document.createElement("input");
        chIn.type = "text";
        chIn.dataset.field = "channel_ids";
        chIn.value = (cfg.channel_ids || []).join(", ");
        chTd.appendChild(chIn);
        tr.appendChild(chTd);

        const thTd = document.createElement("td");
        const thIn = document.createElement("input");
        thIn.type = "text";
        thIn.dataset.field = "thread_id";
        thIn.value = cfg.thread_id || "";
        thTd.appendChild(thIn);
        tr.appendChild(thTd);

        const repTd = document.createElement("td");
        const repCb = document.createElement("input");
        repCb.type = "checkbox";
        repCb.checked = !!cfg.reply_in_chat;
        repCb.dataset.field = "reply_in_chat";
        repTd.appendChild(repCb);
        tr.appendChild(repTd);

        tbody.appendChild(tr);
      });

      document.getElementById("launch-snippet").textContent = [
        "export MEDIA_SCOUT_ROUTING_CONFIG=\"" + data.config_path + "\"",
        "# Discord:",
        "export MEDIA_SCOUT_DISCORD_BOT_TOKEN=\"<your-discord-bot-token>\"",
        "# Telegram:",
        "export MEDIA_SCOUT_TELEGRAM_BOT_TOKEN=\"<your-telegram-bot-token>\"",
        "# Slack / Webhook:",
        "export MEDIA_SCOUT_SLACK_SIGNING_SECRET=\"<your-slack-signing-secret>\"",
        "export MEDIA_SCOUT_WEBHOOK_SECRET=\"<your-webhook-secret>\"",
      ].join("\n");
    }

    function collectConfig() {
      const next = structuredClone(stateConfig);
      const defAgent = document.getElementById("default-agent").value;
      next.default_agent = defAgent;
      if (next.agents[defAgent] && "model" in next.agents[defAgent]) {
        next.agents[defAgent].model = document.getElementById("default-model").value.trim();
      }
      const rawArgv = document.getElementById("generic-argv").value.trim();
      if (rawArgv) {
        next.agents.generic_cli.argv = JSON.parse(rawArgv);
      } else {
        next.agents.generic_cli.argv = [];
      }
      document.querySelectorAll("#platforms-body tr").forEach(tr => {
        const p = tr.dataset.platform;
        next.platforms[p].enabled = tr.querySelector("[data-field=enabled]").checked;
        next.platforms[p].target_agent = tr.querySelector("[data-field=target_agent]").value;
        next.platforms[p].owner_ids = splitCsv(tr.querySelector("[data-field=owner_ids]").value);
        next.platforms[p].channel_ids = splitCsv(tr.querySelector("[data-field=channel_ids]").value);
        next.platforms[p].thread_id = tr.querySelector("[data-field=thread_id]").value.trim();
        next.platforms[p].reply_in_chat = tr.querySelector("[data-field=reply_in_chat]").checked;
      });
      return next;
    }

    async function loadState() {
      const res = await fetch("/api/state", { headers: { "X-Media-Scout-Token": TOKEN } });
      if (!res.ok) {
        showStatus("Failed to load settings (" + res.status + ")", false);
        return;
      }
      renderForm(await res.json());
    }

    document.getElementById("save-btn").addEventListener("click", async () => {
      let payload;
      try {
        payload = collectConfig();
      } catch (err) {
        showStatus("Invalid Generic CLI argv JSON", false);
        return;
      }
      const res = await fetch("/api/config", {
        method: "PUT",
        headers: {
          "Content-Type": "application/json",
          "X-Media-Scout-Token": TOKEN
        },
        body: JSON.stringify(payload)
      });
      const body = await res.json();
      if (!res.ok) {
        showStatus("Save blocked: " + (body.reason || res.status), false);
        return;
      }
      renderForm(body);
      showStatus("Saved routing settings (mode 0600, auto-routing still off).", true);
    });

    document.getElementById("reload-btn").addEventListener("click", loadState);

    document.getElementById("sim-btn").addEventListener("click", async () => {
      const res = await fetch("/api/simulate", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Media-Scout-Token": TOKEN
        },
        body: JSON.stringify({
          platform: document.getElementById("sim-platform").value,
          sender_id: document.getElementById("sim-sender").value.trim(),
          channel_id: document.getElementById("sim-channel").value.trim(),
          text: document.getElementById("sim-text").value
        })
      });
      const body = await res.json();
      document.getElementById("sim-output").textContent = JSON.stringify(body, null, 2);
    });

    loadState();
  </script>
</body>
</html>
"""


def _load_sibling_module(name: str, filename: str) -> Any:
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot_load_{filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def create_server(
    config_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
) -> tuple[ThreadingHTTPServer, str]:
    if host.strip().lower() not in _LOOPBACK_HOSTS:
        raise ValueError("non_loopback_settings_host_refused")
    csrf = token or secrets.token_hex(32)
    router = _load_sibling_module("_ms_ui_router", "agent_router.py")
    adapters = _load_sibling_module("_ms_ui_adapters", "chat_adapters.py")
    cfg_file = Path(config_path)

    def _current_config() -> dict[str, Any]:
        if cfg_file.exists():
            return router.load_routing_config(cfg_file)
        return router.default_routing_config()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _security_headers(self) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
            )

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self._security_headers()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _check_auth(self, *, writing: bool = False) -> bool:
            provided = self.headers.get("X-Media-Scout-Token", "")
            if not secrets.compare_digest(provided, csrf):
                self._send_json(401, {"status": "blocked", "reason": "missing_or_invalid_token"})
                return False
            if writing:
                origin = self.headers.get("Origin", "")
                host_hdr = self.headers.get("Host", "")
                if origin and origin != f"http://{host_hdr}":
                    self._send_json(403, {"status": "blocked", "reason": "same_origin_required"})
                    return False
                fetch_site = self.headers.get("Sec-Fetch-Site", "")
                if fetch_site and fetch_site not in {"same-origin", "none"}:
                    self._send_json(403, {"status": "blocked", "reason": "same_origin_required"})
                    return False
                ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    self._send_json(415, {"status": "blocked", "reason": "json_content_type_required"})
                    return False
            return True

        def _read_json(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"status": "blocked", "reason": "invalid_content_length"})
                return None
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(413, {"status": "blocked", "reason": "request_too_large"})
                return None
            try:
                decoded = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"status": "blocked", "reason": "invalid_json"})
                return None
            if not isinstance(decoded, dict):
                self._send_json(400, {"status": "blocked", "reason": "invalid_json"})
                return None
            return decoded

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/":
                html = _HTML_TEMPLATE.replace('"__CSRF_TOKEN__"', json.dumps(csrf)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self._security_headers()
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if self.path == "/api/state":
                if not self._check_auth(writing=False):
                    return
                try:
                    cfg = _current_config()
                except router.RouterError as exc:
                    self._send_json(409, {"status": "blocked", "reason": str(exc)})
                    return
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "config_path": str(cfg_file),
                        "config": cfg,
                        "environment": router.detect_environment(),
                    },
                )
                return
            self._send_json(404, {"status": "not_found"})

        def do_PUT(self) -> None:  # noqa: N802
            if self.path != "/api/config":
                self._send_json(404, {"status": "not_found"})
                return
            if not self._check_auth(writing=True):
                return
            body = self._read_json()
            if body is None:
                return
            try:
                saved = router.save_routing_config(cfg_file, body)
            except router.RouterError as exc:
                self._send_json(422, {"status": "blocked", "reason": str(exc)})
                return
            self._send_json(
                200,
                {
                    "status": "ok",
                    "config_path": str(cfg_file),
                    "config": saved,
                    "environment": router.detect_environment(),
                },
            )

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/api/simulate":
                self._send_json(404, {"status": "not_found"})
                return
            if not self._check_auth(writing=True):
                return
            body = self._read_json()
            if body is None:
                return
            platform = str(body.get("platform") or "").strip().lower()
            try:
                cfg = _current_config()
                agent_name, agent_cfg, plat_cfg = router.resolve_platform_route(cfg, platform)
            except router.RouterError as exc:
                self._send_json(422, {"status": "blocked", "reason": str(exc)})
                return
            event = adapters.NormalizedChatEvent(
                platform=platform,
                event_id="sim-1001",
                sender_id=str(body.get("sender_id") or "").strip(),
                is_bot=False,
                is_webhook=False,
                workspace_id="",
                channel_id=str(body.get("channel_id") or "").strip(),
                text=str(body.get("text") or ""),
            )
            status, reason, sub = adapters.admit_chat_event(event, plat_cfg)
            payload: dict[str, Any] = {
                "status": status,
                "reason": reason,
                "platform": platform,
                "target_agent": agent_name,
                "model": agent_cfg.get("model", ""),
                "auto_routing_enabled": False,
            }
            if sub is not None:
                payload["media_platform"] = sub.platform
                payload["canonical_url"] = sub.canonical_url
            self._send_json(200, payload)

    return ThreadingHTTPServer((host, port), Handler), csrf


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="settings_ui.py",
        description="Start the loopback-only Media Scout routing settings UI.",
    )
    parser.add_argument("--config", required=True, help="Path to local gitignored routing_config.json.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    try:
        server, _token = create_server(args.config, host=args.host, port=args.port)
    except ValueError as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}), file=sys.stderr)
        return 1
    actual_host, actual_port = server.server_address[:2]
    print(f"Media Scout settings UI listening on http://{actual_host}:{actual_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
