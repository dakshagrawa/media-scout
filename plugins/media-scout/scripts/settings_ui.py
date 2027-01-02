#!/usr/bin/env python3
"""Loopback-only editable routing settings & Kanban Board UI for Media Scout.

Pure Python 3.10+ stdlib HTTP server letting users view detected coding agents
(Antigravity, Hermes Agent, Claude Code, Codex), edit default/per-platform
routing rules, save them to a gitignored mode-0600 JSON file, run offline
routing simulations, and (when ``--kanban-db`` is supplied) inspect/manage the
isolated Media Scout SQLite Kanban board.

Security properties:
- Refuses any non-loopback bind address (127.0.0.1, localhost, ::1 only).
- Requires a per-run random X-Media-Scout-Token header on every /api/* call.
- Enforces same-origin Origin / Sec-Fetch-Site checks and JSON Content-Type.
- Strict CSP, X-Frame-Options: DENY, nosniff, no-store, Referrer-Policy: no-referrer.
- Zero innerHTML injection (DOM built solely with createElement/textContent).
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
import socket
import sys
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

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
      padding: 20px 14px 48px;
      font: 14px/1.5 system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--fg);
      overflow-x: hidden;
    }
    .wrap {
      max-width: 1080px;
      width: 100%;
      margin: 0 auto;
      display: grid;
      gap: 16px;
      min-width: 0;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 18px 20px;
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .table-wrap {
      width: 100%;
      max-width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
    }
    .panel { display: grid; gap: 16px; min-width: 0; }
    .panel[hidden] { display: none; }
    .tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
    .tab-btn {
      padding: 8px 14px;
      border-radius: 8px;
      border: 1px solid var(--line);
      background: transparent;
      color: var(--fg);
      font: inherit;
      font-weight: 600;
      cursor: pointer;
    }
    .tab-btn[aria-selected="true"] {
      background: var(--accent);
      border-color: var(--accent);
      color: var(--accent-fg);
    }
    h1 { margin: 0 0 6px; font-size: 20px; }
    h2 { margin: 0 0 12px; font-size: 15px; }
    h3 { margin: 14px 0 6px; font-size: 13px; color: var(--muted); }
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
    .grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); min-width: 0; }
    .grid > * { min-width: 0; }
    label { display: grid; gap: 4px; font-size: 12px; color: var(--muted); min-width: 0; }
    input, select, textarea {
      width: 100%;
      max-width: 100%;
      padding: 8px 10px;
      border-radius: 8px;
      border: 1px solid var(--line);
      background: var(--bg);
      color: var(--fg);
      font: inherit;
    }
    input[type="checkbox"] { width: auto; }
    button {
      padding: 8px 12px;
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
    button.small { padding: 5px 9px; font-size: 12px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--line); vertical-align: top; }
    th { font-size: 12px; color: var(--muted); font-weight: 600; white-space: nowrap; }
    .nowrap { white-space: nowrap; }
    .col-title { min-width: 190px; }
    .col-status { min-width: 118px; }
    .col-harness { min-width: 156px; }
    .col-model { min-width: 136px; }
    .col-id-input { min-width: 128px; }
    .col-actions { min-width: 170px; white-space: nowrap; }
    pre {
      margin: 10px 0 0;
      padding: 12px;
      border-radius: 8px;
      background: var(--bg);
      border: 1px solid var(--line);
      overflow-x: auto;
      font-size: 12px;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 12px; }
    .actions { display: flex; flex-wrap: wrap; gap: 6px; }
    .meta { font-size: 12px; color: var(--muted); }
    .list-item {
      padding: 8px 10px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--bg);
      margin-top: 6px;
      font-size: 12px;
    }
    code { word-break: break-all; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1>Media Scout Routing Settings</h1>
      <p>Choose which coding agent receives links from each chat platform. Bot tokens stay in environment variables only, never in this config file.</p>
      <div class="banner">Automatic routing, review dispatch, and publication are locked OFF until gates #21, #23, and #24 pass.</div>
      <div id="env-chips" class="chips"></div>
      <div class="tabs" role="tablist" aria-label="Media Scout Views">
        <button id="tab-routing" class="tab-btn" type="button" role="tab" aria-selected="true" aria-controls="panel-routing">Routing Settings</button>
        <button id="tab-kanban" class="tab-btn" type="button" role="tab" aria-selected="false" aria-controls="panel-kanban">Kanban Board</button>
      </div>
    </div>

    <div id="panel-routing" class="panel" role="tabpanel" aria-labelledby="tab-routing">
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
        <div class="table-wrap">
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
          <label>Workspace / Guild ID (optional)
            <input id="sim-workspace" type="text" placeholder="T123">
          </label>
          <label>Channel / Chat ID
            <input id="sim-channel" type="text" placeholder="34567">
          </label>
          <label>Thread ID (optional)
            <input id="sim-thread" type="text" placeholder="45678">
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

    <div id="panel-kanban" class="panel" role="tabpanel" aria-labelledby="tab-kanban" hidden>
      <div class="card">
        <h2>Kanban Board</h2>
        <p id="kanban-db-label">Pass <code>--kanban-db PATH</code> when launching <code>settings_ui.py</code> to enable the isolated Media Scout board.</p>
        <div id="kanban-stats" class="chips"></div>
        <div class="grid" style="margin-top: 12px;">
          <label>Status filter
            <select id="kb-filter-status">
              <option value="">All statuses</option>
              <option value="todo">todo</option>
              <option value="ready">ready</option>
              <option value="in_progress">in_progress</option>
              <option value="blocked">blocked</option>
              <option value="review">review</option>
              <option value="done">done</option>
              <option value="archived">archived</option>
            </select>
          </label>
          <label>Bucket filter
            <select id="kb-filter-bucket">
              <option value="">All buckets</option>
              <option value="A">A</option>
              <option value="B">B</option>
              <option value="C">C</option>
              <option value="D">D</option>
            </select>
          </label>
          <label>Target repo filter (exact match)
            <input id="kb-filter-repo" type="text" placeholder="Exact repo (e.g. media-scout)">
          </label>
        </div>
        <div class="row">
          <button id="kb-refresh-btn" type="button" class="secondary">Refresh Board</button>
        </div>
        <div id="kb-status" class="status"></div>
      </div>

      <div class="card">
        <h2>Tasks</h2>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>ID</th>
                <th>Title &amp; Meta</th>
                <th>Status</th>
                <th>Target Harness</th>
                <th>Model Override</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="kb-tasks-body"></tbody>
          </table>
        </div>
      </div>

      <div id="kb-detail-card" class="card" hidden>
        <h2 id="kb-detail-title">Task Detail</h2>
        <p id="kb-detail-meta" class="meta"></p>
        <pre id="kb-detail-body"></pre>
        <h3>Comments</h3>
        <div id="kb-comments"></div>
        <div class="row">
          <input id="kb-comment-input" type="text" placeholder="Add an audit comment..." style="flex: 1; min-width: 180px;">
          <button id="kb-comment-btn" type="button" class="secondary small">Add Comment</button>
        </div>
        <h3>Events</h3>
        <div id="kb-events"></div>
        <h3>Runs</h3>
        <div id="kb-runs"></div>
      </div>

      <div id="kb-dryrun-card" class="card" hidden>
        <h2>Single-Task Dry-Run Preview</h2>
        <p class="meta">Preview only — task status stays unchanged and automatic routing stays OFF.</p>
        <pre id="kb-dryrun-output"></pre>
      </div>
    </div>
  </div>

  <script>
    const TOKEN = "__CSRF_TOKEN__";
    const AGENTS = ["agy_cli", "conversation_service", "hermes_cli", "claude_cli", "codex_cli", "generic_cli", "dry_run"];
    const HARNESS_OPTIONS = ["", ...AGENTS];
    const KB_STATUSES = ["todo", "ready", "in_progress", "blocked", "review", "done", "archived"];
    const PLATFORMS = ["discord", "telegram", "slack", "teams", "google_chat", "whatsapp", "webhook"];
    let stateConfig = null;
    let currentAgentName = "agy_cli";
    let kanbanEnabled = false;
    let activeTaskId = "";

    function splitCsv(value) {
      return value.split(",").map(s => s.trim()).filter(Boolean);
    }

    function showBanner(elId, msg, ok) {
      const el = document.getElementById(elId);
      el.textContent = msg;
      el.className = "status " + (ok ? "ok" : "err");
    }

    function showStatus(msg, ok) {
      showBanner("save-status", msg, ok);
    }

    function showKbStatus(msg, ok) {
      showBanner("kb-status", msg, ok);
    }

    function switchTab(name) {
      const isKanban = name === "kanban";
      document.getElementById("tab-routing").setAttribute("aria-selected", String(!isKanban));
      document.getElementById("tab-kanban").setAttribute("aria-selected", String(isKanban));
      document.getElementById("panel-routing").hidden = isKanban;
      document.getElementById("panel-kanban").hidden = !isKanban;
      if (isKanban && kanbanEnabled) {
        loadKanbanTasks();
      }
    }

    document.getElementById("tab-routing").addEventListener("click", () => switchTab("routing"));
    document.getElementById("tab-kanban").addEventListener("click", () => switchTab("kanban"));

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

    function syncModelInputForAgent(agentName) {
      const modelInput = document.getElementById("default-model");
      const entry = (stateConfig && stateConfig.agents && stateConfig.agents[agentName]) || null;
      if (entry && "model" in entry) {
        modelInput.disabled = false;
        modelInput.value = entry.model || "";
        modelInput.placeholder = agentName === "agy_cli" ? "gemini-helium-low" : "harness default";
      } else {
        modelInput.disabled = true;
        modelInput.value = "";
        modelInput.placeholder = "(not used for " + agentName + ")";
      }
    }

    document.getElementById("default-agent").addEventListener("change", (ev) => {
      if (stateConfig && stateConfig.agents && stateConfig.agents[currentAgentName] && "model" in stateConfig.agents[currentAgentName]) {
        stateConfig.agents[currentAgentName].model = document.getElementById("default-model").value.trim();
      }
      currentAgentName = ev.target.value;
      syncModelInputForAgent(currentAgentName);
    });

    function renderForm(data) {
      stateConfig = data.config;
      currentAgentName = stateConfig.default_agent;
      kanbanEnabled = !!data.kanban_enabled;
      document.getElementById("config-path").textContent = data.config_path;
      const kbLabel = document.getElementById("kanban-db-label");
      kbLabel.textContent = kanbanEnabled
        ? "Connected DB: " + data.kanban_db + " (loopback only, auto-dispatch OFF)"
        : "Pass --kanban-db PATH when launching settings_ui.py to enable the isolated Media Scout board.";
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
      syncModelInputForAgent(currentAgentName);
      document.getElementById("generic-argv").value = JSON.stringify((stateConfig.agents.generic_cli || {}).argv || []);

      const simSel = document.getElementById("sim-platform");
      const prevSim = simSel.value;
      simSel.replaceChildren();
      PLATFORMS.forEach(p => {
        const opt = document.createElement("option");
        opt.value = p;
        opt.textContent = p;
        opt.selected = (p === prevSim);
        simSel.appendChild(opt);
      });

      const tbody = document.getElementById("platforms-body");
      tbody.replaceChildren();
      PLATFORMS.forEach(p => {
        const cfg = stateConfig.platforms[p];
        const tr = document.createElement("tr");
        tr.dataset.platform = p;

        const nameTd = document.createElement("td");
        nameTd.className = "nowrap";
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
        agTd.className = "col-harness";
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
        ownTd.className = "col-id-input";
        const ownIn = document.createElement("input");
        ownIn.type = "text";
        ownIn.dataset.field = "owner_ids";
        ownIn.value = (cfg.owner_ids || []).join(", ");
        ownTd.appendChild(ownIn);
        tr.appendChild(ownTd);

        const chTd = document.createElement("td");
        chTd.className = "col-id-input";
        const chIn = document.createElement("input");
        chIn.type = "text";
        chIn.dataset.field = "channel_ids";
        chIn.value = (cfg.channel_ids || []).join(", ");
        chTd.appendChild(chIn);
        tr.appendChild(chTd);

        const thTd = document.createElement("td");
        thTd.className = "col-id-input";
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
      next.agents.generic_cli.argv = rawArgv ? JSON.parse(rawArgv) : [];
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
          workspace_id: document.getElementById("sim-workspace").value.trim(),
          channel_id: document.getElementById("sim-channel").value.trim(),
          thread_id: document.getElementById("sim-thread").value.trim(),
          text: document.getElementById("sim-text").value
        })
      });
      const body = await res.json();
      document.getElementById("sim-output").textContent = JSON.stringify(body, null, 2);
    });

    function renderKanbanStats(st) {
      const box = document.getElementById("kanban-stats");
      box.replaceChildren();
      const totalChip = document.createElement("span");
      totalChip.className = "chip";
      totalChip.textContent = "total: " + (st.total || 0);
      box.appendChild(totalChip);
      Object.entries(st.by_status || {}).forEach(([k, v]) => {
        if (v > 0) {
          const chip = document.createElement("span");
          chip.className = "chip";
          chip.textContent = k + ": " + v;
          box.appendChild(chip);
        }
      });
    }

    function renderKanbanRows(tasks) {
      const tbody = document.getElementById("kb-tasks-body");
      tbody.replaceChildren();
      if (!tasks.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 6;
        td.className = "meta";
        td.textContent = kanbanEnabled ? "No matching tasks." : "Kanban DB not configured.";
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }
      tasks.forEach(t => {
        const tr = document.createElement("tr");

        const idTd = document.createElement("td");
        idTd.className = "nowrap";
        const idCode = document.createElement("code");
        idCode.style.wordBreak = "normal";
        idCode.textContent = t.id;
        idTd.appendChild(idCode);
        tr.appendChild(idTd);

        const titleTd = document.createElement("td");
        titleTd.className = "col-title";
        const titleDiv = document.createElement("div");
        titleDiv.textContent = t.title;
        titleTd.appendChild(titleDiv);
        const metaDiv = document.createElement("div");
        metaDiv.className = "meta";
        const metaParts = [];
        if (t.bucket) metaParts.push("bucket " + t.bucket);
        if (t.target_repo) metaParts.push(t.target_repo);
        if (t.open_dependencies > 0) metaParts.push(t.open_dependencies + " open dep(s)");
        if (t.canonical_url) metaParts.push(t.canonical_url);
        metaDiv.textContent = metaParts.join(" · ");
        titleTd.appendChild(metaDiv);
        tr.appendChild(titleTd);

        const stTd = document.createElement("td");
        stTd.className = "col-status";
        const stSel = document.createElement("select");
        KB_STATUSES.forEach(s => {
          const opt = document.createElement("option");
          opt.value = s;
          opt.textContent = s;
          opt.selected = (s === t.status);
          stSel.appendChild(opt);
        });
        stTd.appendChild(stSel);
        tr.appendChild(stTd);

        const hTd = document.createElement("td");
        hTd.className = "col-harness";
        const hSel = document.createElement("select");
        HARNESS_OPTIONS.forEach(h => {
          const opt = document.createElement("option");
          opt.value = h;
          opt.textContent = h || "(inherit default)";
          opt.selected = (h === (t.target_harness || ""));
          hSel.appendChild(opt);
        });
        hTd.appendChild(hSel);
        tr.appendChild(hTd);

        const mTd = document.createElement("td");
        mTd.className = "col-model";
        const mIn = document.createElement("input");
        mIn.type = "text";
        mIn.value = t.model_override || "";
        mIn.placeholder = "(default)";
        mTd.appendChild(mIn);
        tr.appendChild(mTd);

        const actTd = document.createElement("td");
        actTd.className = "col-actions";
        const actBox = document.createElement("div");
        actBox.className = "actions";

        const saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "small";
        saveBtn.textContent = "Save";
        saveBtn.addEventListener("click", async () => {
          const res = await fetch("/api/kanban/tasks/" + encodeURIComponent(t.id), {
            method: "PATCH",
            headers: {
              "Content-Type": "application/json",
              "X-Media-Scout-Token": TOKEN
            },
            body: JSON.stringify({
              status: stSel.value,
              target_harness: hSel.value,
              model_override: mIn.value.trim()
            })
          });
          const body = await res.json();
          if (!res.ok) {
            showKbStatus("Update blocked: " + (body.reason || res.status), false);
            return;
          }
          showKbStatus("Updated task " + t.id + ".", true);
          loadKanbanTasks();
          if (activeTaskId === t.id) loadKanbanDetail(t.id);
        });

        const inspBtn = document.createElement("button");
        inspBtn.type = "button";
        inspBtn.className = "secondary small";
        inspBtn.textContent = "Inspect";
        inspBtn.addEventListener("click", () => loadKanbanDetail(t.id));

        const dryBtn = document.createElement("button");
        dryBtn.type = "button";
        dryBtn.className = "secondary small";
        dryBtn.textContent = "Dry-Run";
        dryBtn.addEventListener("click", () => runKanbanDryRun(t.id));

        actBox.appendChild(saveBtn);
        actBox.appendChild(inspBtn);
        actBox.appendChild(dryBtn);
        actTd.appendChild(actBox);
        tr.appendChild(actTd);

        tbody.appendChild(tr);
      });
    }

    async function loadKanbanTasks() {
      if (!kanbanEnabled) {
        renderKanbanRows([]);
        return;
      }
      const params = new URLSearchParams();
      const st = document.getElementById("kb-filter-status").value;
      const bk = document.getElementById("kb-filter-bucket").value;
      const rp = document.getElementById("kb-filter-repo").value.trim();
      if (st) params.set("status", st);
      if (bk) params.set("bucket", bk);
      if (rp) params.set("repo", rp);
      const qs = params.toString();
      const res = await fetch("/api/kanban/tasks" + (qs ? "?" + qs : ""), {
        headers: { "X-Media-Scout-Token": TOKEN }
      });
      const body = await res.json();
      if (!res.ok) {
        showKbStatus("Failed to load tasks: " + (body.reason || res.status), false);
        return;
      }
      renderKanbanStats(body.stats || {});
      renderKanbanRows(body.tasks || []);
    }

    async function loadKanbanDetail(taskId) {
      activeTaskId = taskId;
      const res = await fetch("/api/kanban/tasks/" + encodeURIComponent(taskId), {
        headers: { "X-Media-Scout-Token": TOKEN }
      });
      const body = await res.json();
      if (!res.ok) {
        showKbStatus("Failed to inspect task: " + (body.reason || res.status), false);
        return;
      }
      const t = body.task;
      document.getElementById("kb-detail-card").hidden = false;
      document.getElementById("kb-detail-title").textContent = t.id + " — " + t.title;
      document.getElementById("kb-detail-meta").textContent =
        "status=" + t.status + " · harness=" + (t.target_harness || "(inherit)") +
        " · model=" + (t.model_override || "(default)") +
        " · failures=" + t.consecutive_failures + "/" + t.max_retries +
        " · open_deps=" + (body.open_dependencies || []).join(",");
      document.getElementById("kb-detail-body").textContent = t.body || "(no body)";

      const cBox = document.getElementById("kb-comments");
      cBox.replaceChildren();
      (body.comments || []).forEach(c => {
        const div = document.createElement("div");
        div.className = "list-item";
        div.textContent = "[" + c.author + "] " + c.body;
        cBox.appendChild(div);
      });

      const eBox = document.getElementById("kb-events");
      eBox.replaceChildren();
      (body.events || []).forEach(ev => {
        const div = document.createElement("div");
        div.className = "list-item";
        div.textContent = ev.kind + " · " + ev.payload_json;
        eBox.appendChild(div);
      });

      const rBox = document.getElementById("kb-runs");
      rBox.replaceChildren();
      (body.runs || []).forEach(r => {
        const div = document.createElement("div");
        div.className = "list-item";
        div.textContent = "#" + r.id + " " + r.status + " (" + r.harness + (r.model ? "/" + r.model : "") + ") " + (r.summary || r.error || "");
        rBox.appendChild(div);
      });
    }

    async function runKanbanDryRun(taskId) {
      const res = await fetch("/api/kanban/tasks/" + encodeURIComponent(taskId) + "/dry-run", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Media-Scout-Token": TOKEN
        },
        body: JSON.stringify({})
      });
      const body = await res.json();
      if (!res.ok) {
        showKbStatus("Dry-run failed: " + (body.reason || res.status), false);
        return;
      }
      document.getElementById("kb-dryrun-card").hidden = false;
      document.getElementById("kb-dryrun-output").textContent = JSON.stringify(body, null, 2);
      if (activeTaskId === taskId) loadKanbanDetail(taskId);
    }

    let kbRepoTimer = null;
    document.getElementById("kb-refresh-btn").addEventListener("click", loadKanbanTasks);
    document.getElementById("kb-filter-status").addEventListener("change", loadKanbanTasks);
    document.getElementById("kb-filter-bucket").addEventListener("change", loadKanbanTasks);
    document.getElementById("kb-filter-repo").addEventListener("change", loadKanbanTasks);
    document.getElementById("kb-filter-repo").addEventListener("input", () => {
      if (kbRepoTimer) clearTimeout(kbRepoTimer);
      kbRepoTimer = setTimeout(loadKanbanTasks, 250);
    });

    document.getElementById("kb-comment-btn").addEventListener("click", async () => {
      if (!activeTaskId) return;
      const input = document.getElementById("kb-comment-input");
      const text = input.value.trim();
      if (!text) return;
      const res = await fetch("/api/kanban/tasks/" + encodeURIComponent(activeTaskId) + "/comment", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Media-Scout-Token": TOKEN
        },
        body: JSON.stringify({ author: "owner", body: text })
      });
      const body = await res.json();
      if (!res.ok) {
        showKbStatus("Comment blocked: " + (body.reason || res.status), false);
        return;
      }
      input.value = "";
      loadKanbanDetail(activeTaskId);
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


class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def create_server(
    config_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
    kanban_db: str | Path | None = None,
) -> tuple[ThreadingHTTPServer, str]:
    clean_host = host.strip().lower()
    if clean_host not in _LOOPBACK_HOSTS:
        raise ValueError("non_loopback_settings_host_refused")
    csrf = token or secrets.token_hex(32)
    router = _load_sibling_module("_ms_ui_router", "agent_router.py")
    adapters = _load_sibling_module("_ms_ui_adapters", "chat_adapters.py")
    kanban = _load_sibling_module("_ms_ui_kanban", "kanban_core.py") if kanban_db is not None else None
    cfg_file = Path(config_path)
    kb_file = Path(kanban_db).expanduser() if kanban_db is not None else None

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
            self.send_header("Referrer-Policy", "no-referrer")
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
            if length <= 0:
                self._send_json(400, {"status": "blocked", "reason": "invalid_content_length"})
                return None
            if length > MAX_BODY_BYTES:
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

        def _require_kanban(self) -> bool:
            if kanban is None or kb_file is None:
                self._send_json(404, {"status": "blocked", "reason": "kanban_db_not_configured"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/":
                html = _HTML_TEMPLATE.replace('"__CSRF_TOKEN__"', json.dumps(csrf)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self._security_headers()
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if path == "/api/state":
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
                        "kanban_enabled": kb_file is not None,
                        "kanban_db": str(kb_file) if kb_file is not None else "",
                    },
                )
                return
            if path == "/api/kanban/tasks":
                if not self._check_auth(writing=False) or not self._require_kanban():
                    return
                qs = parse_qs(parsed.query, keep_blank_values=False)
                try:
                    tasks = kanban.list_tasks(
                        kb_file,
                        board_slug=qs.get("board", [None])[0],
                        status=qs.get("status", [None])[0],
                        bucket=qs.get("bucket", [None])[0],
                        target_repo=qs.get("repo", [None])[0],
                    )
                    st = kanban.stats(kb_file, board_slug=qs.get("board", [None])[0])
                except kanban.KanbanError as exc:
                    self._send_json(422, {"status": "blocked", "reason": str(exc)})
                    return
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "kanban_db": str(kb_file),
                        "tasks": tasks,
                        "stats": st,
                        "auto_routing_enabled": False,
                    },
                )
                return
            if path.startswith("/api/kanban/tasks/"):
                if not self._check_auth(writing=False) or not self._require_kanban():
                    return
                task_id = unquote(path.removeprefix("/api/kanban/tasks/")).strip()
                if not task_id or "/" in task_id:
                    self._send_json(404, {"status": "not_found"})
                    return
                try:
                    detail = kanban.get_task_detail(kb_file, task_id)
                except kanban.KanbanError as exc:
                    self._send_json(404, {"status": "blocked", "reason": str(exc)})
                    return
                self._send_json(200, {"status": "ok", **detail, "auto_routing_enabled": False})
                return
            self._send_json(404, {"status": "not_found"})

        def do_PUT(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path != "/api/config":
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
                    "kanban_enabled": kb_file is not None,
                    "kanban_db": str(kb_file) if kb_file is not None else "",
                },
            )

        def do_PATCH(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if not path.startswith("/api/kanban/tasks/"):
                self._send_json(404, {"status": "not_found"})
                return
            if not self._check_auth(writing=True) or not self._require_kanban():
                return
            task_id = unquote(path.removeprefix("/api/kanban/tasks/")).strip()
            if not task_id or "/" in task_id:
                self._send_json(404, {"status": "not_found"})
                return
            body = self._read_json()
            if body is None:
                return
            allowed_fields = {"target_harness", "model_override", "status", "priority", "bucket", "target_repo"}
            if not set(body.keys()) <= allowed_fields:
                self._send_json(422, {"status": "blocked", "reason": "unknown_kanban_field"})
                return
            try:
                updated = kanban.update_task(
                    kb_file,
                    task_id,
                    target_harness=body["target_harness"] if "target_harness" in body else None,
                    model_override=body["model_override"] if "model_override" in body else None,
                    status=body["status"] if "status" in body else None,
                    priority=body["priority"] if "priority" in body else None,
                    bucket=body["bucket"] if "bucket" in body else None,
                    target_repo=body["target_repo"] if "target_repo" in body else None,
                )
            except (kanban.KanbanError, ValueError, TypeError) as exc:
                self._send_json(422, {"status": "blocked", "reason": str(exc)})
                return
            self._send_json(200, {"status": "ok", "task": updated, "auto_routing_enabled": False})

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/api/simulate":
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
                    workspace_id=str(body.get("workspace_id") or "").strip(),
                    channel_id=str(body.get("channel_id") or "").strip(),
                    thread_id=str(body.get("thread_id") or "").strip(),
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
                return

            if path.startswith("/api/kanban/tasks/") and path.endswith("/comment"):
                if not self._check_auth(writing=True) or not self._require_kanban():
                    return
                task_id = unquote(path.removeprefix("/api/kanban/tasks/").removesuffix("/comment")).strip()
                if not task_id or "/" in task_id:
                    self._send_json(404, {"status": "not_found"})
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    comment = kanban.add_comment(
                        kb_file,
                        task_id,
                        str(body.get("author") or "owner"),
                        str(body.get("body") or ""),
                    )
                except kanban.KanbanError as exc:
                    self._send_json(422, {"status": "blocked", "reason": str(exc)})
                    return
                self._send_json(200, {"status": "ok", "comment": comment})
                return

            if path.startswith("/api/kanban/tasks/") and path.endswith("/dry-run"):
                if not self._check_auth(writing=True) or not self._require_kanban():
                    return
                task_id = unquote(path.removeprefix("/api/kanban/tasks/").removesuffix("/dry-run")).strip()
                if not task_id or "/" in task_id:
                    self._send_json(404, {"status": "not_found"})
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = kanban.dispatch_one(
                        kb_file,
                        task_id=task_id,
                        routing_config_path=cfg_file if cfg_file.exists() else None,
                        dry_run=True,
                    )
                except kanban.KanbanError as exc:
                    self._send_json(422, {"status": "blocked", "reason": str(exc)})
                    return
                self._send_json(200, result)
                return

            self._send_json(404, {"status": "not_found"})

    server_cls = _IPv6ThreadingHTTPServer if ":" in clean_host else ThreadingHTTPServer
    return server_cls((clean_host, port), Handler), csrf


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="settings_ui.py",
        description="Start the loopback-only Media Scout routing settings and Kanban Board UI.",
    )
    parser.add_argument("--config", required=True, help="Path to local gitignored routing_config.json.")
    parser.add_argument("--kanban-db", default="", help="Optional path to isolated media_scout_kanban.db.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    try:
        server, _token = create_server(
            args.config,
            host=args.host,
            port=args.port,
            kanban_db=args.kanban_db or None,
        )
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
