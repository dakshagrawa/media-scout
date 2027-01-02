"""Offline unit tests for plugins/media-scout/scripts/kanban_core.py."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import pytest

ROOT = Path(__file__).resolve().parents[2]
KANBAN_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "kanban_core.py"
ROUTER_PATH = ROOT / "plugins" / "media-scout" / "scripts" / "agent_router.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_hermes_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT,
            assignee TEXT,
            status TEXT NOT NULL,
            priority INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            workspace_kind TEXT NOT NULL DEFAULT 'scratch',
            workspace_path TEXT,
            branch_name TEXT,
            tenant TEXT,
            project_id TEXT,
            result TEXT,
            model_override TEXT,
            max_retries INTEGER
        );
        CREATE TABLE task_links (
            parent_id TEXT NOT NULL,
            child_id TEXT NOT NULL,
            PRIMARY KEY (parent_id, child_id)
        );
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            run_id INTEGER,
            kind TEXT NOT NULL,
            payload TEXT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE kanban_notify_subs (
            task_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            thread_id TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );
    """)
    rows = [
        # Allowed media-review tasks
        ("ms-1", "Review YouTube CI clip", "body 1", "default", "ready", 10, 1000, None, None, "scratch", "", "", "media-review", "", "", "gemini-helium-low", 2),
        ("ms-2", "Summarize Mastodon post", "body 2", "media-scout", "todo", 5, 1001, None, None, "scratch", "", "", "media-review", "", "", "", 3),
        ("ms-3", "Archived media clip", "body 3", "", "done", 1, 1002, 1003, 1004, "scratch", "", "", "", "media-review", "ok", "", 3),
        # Wrong assignee or wrong board
        ("other-1", "Wrong assignee task", "skip", "other-agent", "ready", 1, 1005, None, None, "scratch", "", "", "media-review", "", "", "", 3),
        ("other-2", "Other tenant task", "skip", "default", "ready", 1, 1006, None, None, "scratch", "", "", "personal", "", "", "", 3),
        # Denylist rows (must NEVER be imported or printed)
        ("deny-assignee", "Normal looking title 1", "secret1", "snowday", "ready", 1, 1010, None, None, "scratch", "", "", "media-review", "", "", "", 3),
        ("deny-tenant", "Normal looking title 2", "secret2", "default", "ready", 1, 1011, None, None, "scratch", "", "", "snowday", "", "", "", 3),
        ("deny-project", "Normal looking title 3", "secret3", "media-scout", "ready", 1, 1012, None, None, "scratch", "", "", "media-review", "teacher-portal", "", "", 3),
        ("deny-ws", "Normal looking title 4", "secret4", "default", "ready", 1, 1013, None, None, "worktree", "/tmp/Snowday-work", "", "media-review", "", "", "", 3),
        ("deny-title", "Follow up on teacher feedback", "secret5", "default", "ready", 1, 1014, None, None, "scratch", "", "", "media-review", "", "", "", 3),
    ]
    conn.executemany(
        "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    # Valid link between two allowed tasks + invalid link crossing excluded task
    conn.executemany(
        "INSERT INTO task_links VALUES (?, ?)",
        [("ms-1", "ms-2"), ("deny-tenant", "ms-1"), ("ms-1", "deny-title")],
    )
    conn.executemany(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        [("ms-1", "owner", "first note", 1005), ("deny-tenant", "owner", "must not copy", 1006)],
    )
    conn.executemany(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, NULL, ?, ?, ?)",
        [("ms-1", "created", '{"ok": true}', 1000), ("deny-tenant", "created", '{"secret": true}', 1011)],
    )
    conn.execute(
        "INSERT INTO kanban_notify_subs VALUES ('ms-1', 'discord', '100', '', 1000)"
    )
    conn.commit()
    conn.close()


def _make_reconcile_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE reconcile_items (
            run_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            media_id TEXT NOT NULL DEFAULT '',
            thread_id TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            canonical_url TEXT NOT NULL DEFAULT '',
            duplicate_of TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            summary_status TEXT NOT NULL,
            summary_findings_json TEXT NOT NULL DEFAULT '[]',
            discovery_source TEXT NOT NULL,
            discovery_status TEXT NOT NULL,
            discovery_reason TEXT NOT NULL DEFAULT '',
            opted_out INTEGER NOT NULL DEFAULT 0,
            intake_attempts INTEGER NOT NULL DEFAULT 0,
            intake_status TEXT NOT NULL DEFAULT '',
            intake_detail TEXT NOT NULL DEFAULT '',
            local_state TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (run_id, item_id)
        );
    """)
    rows = [
        ("run-1", "live:m1:t1", "1001", "m1", "t1", "https://youtu.be/abc", "https://www.youtube.com/watch?v=abc", "", "Clip One", "Summary one", "complete", "[]", "local_snapshot", "complete", "", 0, 0, "", "", "reviewed", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        ("run-1", "live:m2:t2", "1001", "m2", "t2", "https://youtu.be/def", "https://www.youtube.com/watch?v=def", "live:m1:t1", "Clip Two", "", "missing", "[]", "local_snapshot", "complete", "", 0, 0, "", "", "retry_queued", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        ("run-1", "hist:h1", "1001", "h1", "", "https://mastodon.social/@a/1", "https://mastodon.social/@a/1", "", "Hist One", "Old summary", "complete", "[]", "historical_import", "complete", "", 0, 0, "", "", "archived_local", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        ("run-1", "live:m3:t3", "1001", "m3", "t3", "https://example.com/a", "https://example.com/a", "", "Open Complete", "Nice summary", "complete", "[]", "local_snapshot", "complete", "", 0, 0, "", "", "open", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
    ]
    conn.executemany(
        "INSERT INTO reconcile_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_init_wal_mode_0600_and_symlink_refused(tmp_path):
    mod = _load("kanban_core_test", KANBAN_PATH)
    db_path = tmp_path / "kanban" / "media_scout_kanban.db"
    res = mod.init_db(db_path, now=1000)
    assert res["status"] == "ok"
    assert res["auto_routing_enabled"] is False
    assert [b["slug"] for b in res["boards"]] == ["media-review"]
    if os.name != "nt":
        assert (db_path.stat().st_mode & 0o777) == 0o600
        assert (db_path.parent.stat().st_mode & 0o777) == 0o700
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    conn.close()

    link = tmp_path / "link.db"
    try:
        link.symlink_to(db_path)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(mod.KanbanError, match="symlink_db_refused"):
        mod.init_db(link)


def test_atomic_concurrent_claims_strictly_one_winner(tmp_path):
    mod = _load("kanban_core_test", KANBAN_PATH)
    db_path = tmp_path / "kanban.db"
    mod.init_db(db_path, now=1000)
    mod.create_task(db_path, "Single task", task_id="t-race", status="ready", now=1000)

    barrier = threading.Barrier(4)
    winners: list[tuple[str, dict]] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(wid: str) -> None:
        try:
            barrier.wait()
            claimed = mod.claim_task(db_path, worker_id=wid, lease_seconds=120, now=1001)
            if claimed is not None:
                with lock:
                    winners.append((wid, claimed))
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"agent-{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert len(winners) == 1
    assert winners[0][1]["id"] == "t-race"
    assert winners[0][1]["status"] == "in_progress"


def test_lease_expiry_reclaim_heartbeat_and_circuit_breaker(tmp_path):
    mod = _load("kanban_core_test", KANBAN_PATH)
    db_path = tmp_path / "kanban.db"
    mod.init_db(db_path, now=1000)
    mod.create_task(db_path, "Flaky task", task_id="t-flaky", status="ready", max_retries=2, now=1000)

    c1 = mod.claim_task(db_path, worker_id="w1", lease_seconds=60, now=1000)
    assert c1 is not None
    # Wrong lock rejected
    with pytest.raises(mod.KanbanError, match="invalid_claim_lock"):
        mod.heartbeat_task(db_path, "t-flaky", claim_lock="bad-lock", lease_seconds=60, now=1010)
    # Valid heartbeat extends lease
    hb = mod.heartbeat_task(db_path, "t-flaky", claim_lock=c1["claim_lock"], lease_seconds=60, now=1030)
    assert hb["claim_expires"] == 1090
    # Active lock blocks unlocked complete/update
    with pytest.raises(mod.KanbanError, match="claim_lock_required_for_active_task"):
        mod.complete_task(db_path, "t-flaky", result="hijack", now=1040)
    with pytest.raises(mod.KanbanError, match="active_lease_blocks_status_change"):
        mod.update_task(db_path, "t-flaky", status="done", now=1040)

    # First expiry reclaims back to ready (consecutive_failures=1 < max_retries=2)
    rec1 = mod.reclaim_expired(db_path, now=1090)
    assert rec1 == {"reclaimed": ["t-flaky"], "blocked": []}
    detail1 = mod.get_task_detail(db_path, "t-flaky")
    assert detail1["task"]["status"] == "ready"
    assert detail1["task"]["consecutive_failures"] == 1
    assert detail1["runs"][0]["status"] == "timed_out"

    # Second claim & expiry trips max_retries circuit breaker -> blocked
    c2 = mod.claim_task(db_path, worker_id="w2", lease_seconds=30, now=1100)
    assert c2 is not None
    rec2 = mod.reclaim_expired(db_path, now=1130)
    assert rec2 == {"reclaimed": [], "blocked": ["t-flaky"]}
    detail2 = mod.get_task_detail(db_path, "t-flaky")
    assert detail2["task"]["status"] == "blocked"
    assert detail2["task"]["consecutive_failures"] == 2
    assert detail2["task"]["last_failure_error"] == "lease_expired_max_retries"


def test_dependency_gating_and_cycle_refusal(tmp_path):
    mod = _load("kanban_core_test", KANBAN_PATH)
    db_path = tmp_path / "kanban.db"
    mod.init_db(db_path, now=1000)
    mod.create_task(db_path, "Parent", task_id="p1", status="ready", priority=1, now=1000)
    mod.create_task(db_path, "Child", task_id="c1", status="ready", priority=100, now=1000)
    mod.link_tasks(db_path, "p1", "c1", now=1000)

    with pytest.raises(mod.KanbanError, match="dependency_cycle_refused"):
        mod.link_tasks(db_path, "c1", "p1", now=1000)

    # Child has higher priority, yet parent must be claimed first.
    claimed_p = mod.claim_task(db_path, worker_id="w1", now=1001)
    assert claimed_p is not None and claimed_p["id"] == "p1"
    assert mod.claim_task(db_path, worker_id="w2", task_id="c1", now=1002) is None
    assert mod.claim_task(db_path, worker_id="w2", now=1002) is None

    mod.complete_task(db_path, "p1", claim_lock=claimed_p["claim_lock"], result="done", status="done", now=1003)
    claimed_c = mod.claim_task(db_path, worker_id="w2", now=1004)
    assert claimed_c is not None and claimed_c["id"] == "c1"


def test_import_hermes_strict_ro_denylist_and_idempotent(tmp_path):
    mod = _load("kanban_core_test", KANBAN_PATH)
    src_db = tmp_path / "hermes_kanban.db"
    _make_hermes_db(src_db)
    src_bytes_before = src_db.read_bytes()
    dst_db = tmp_path / "media_scout_kanban.db"
    backup_dir = tmp_path / "backups"

    dry = mod.import_hermes_kanban(dst_db, src_db, dry_run=True)
    assert dry["status"] == "dry_run"
    assert dry["would_import_tasks"] == 3
    assert dry["would_import_links"] == 1
    assert dry["would_import_comments"] == 1
    assert dry["would_import_events"] == 1
    assert dry["skipped_denylist"] == 5
    assert dry["skipped_scope"] == 2
    assert dry["notify_subs_imported"] == 0
    assert not dst_db.exists()
    # Ensure denylist row titles never appear in returned output.
    serialized_dry = json.dumps(dry).lower()
    assert "snowday" not in serialized_dry
    assert "teacher" not in serialized_dry

    imp1 = mod.import_hermes_kanban(dst_db, src_db, backup_dir=backup_dir, now=2000)
    assert imp1["created_tasks"] == 3
    assert imp1["links_added"] == 1
    assert imp1["comments_added"] == 1
    assert imp1["events_added"] == 1
    assert imp1["skipped_denylist"] == 5
    assert Path(imp1["backup_path"]).is_file()
    if os.name != "nt":
        assert (Path(imp1["backup_path"]).stat().st_mode & 0o777) == 0o600
        assert (Path(imp1["backup_path"]).parent.stat().st_mode & 0o777) == 0o700

    # User customizes harness/model on imported task.
    mod.update_task(dst_db, "ms-1", target_harness="codex_cli", model_override="o4-mini", now=2001)
    # Re-import is strictly idempotent and preserves target_harness/model_override edits.
    imp2 = mod.import_hermes_kanban(dst_db, src_db, now=2002)
    assert imp2["created_tasks"] == 0
    assert imp2["updated_tasks"] == 3
    assert imp2["links_added"] == 0
    assert imp2["comments_added"] == 0
    assert imp2["events_added"] == 0

    d = mod.get_task_detail(dst_db, "ms-1")
    assert d["task"]["target_harness"] == "codex_cli"
    assert d["task"]["model_override"] == "o4-mini"
    assert d["task"]["profile_hint"] == "default"
    d2 = mod.get_task_detail(dst_db, "ms-2")
    assert d2["task"]["target_harness"] == ""
    assert d2["parents"] == ["ms-1"]

    # Source Hermes DB stayed byte-identical.
    assert src_db.read_bytes() == src_bytes_before

    # Open-only excludes done task on a fresh target DB.
    open_db = tmp_path / "open_only.db"
    imp_open = mod.import_hermes_kanban(open_db, src_db, include_closed=False, dry_run=True)
    assert imp_open["would_import_tasks"] == 2
    assert imp_open["skipped_closed"] == 1


def test_import_reconcile_idempotent_and_preserves_metadata(tmp_path):
    mod = _load("kanban_core_test", KANBAN_PATH)
    rec_db = tmp_path / "reconcile.sqlite"
    _make_reconcile_db(rec_db)
    dst_db = tmp_path / "kanban.db"

    dry = mod.import_reconcile_snapshot(dst_db, rec_db, dry_run=True)
    assert dry["would_import_items"] == 4
    assert dry["by_status"] == {"done": 1, "todo": 1, "archived": 1, "ready": 1}
    assert not dst_db.exists()

    r1 = mod.import_reconcile_snapshot(dst_db, rec_db, now=3000)
    assert r1["created_tasks"] == 4
    r2 = mod.import_reconcile_snapshot(dst_db, rec_db, now=3001)
    assert r2["created_tasks"] == 0
    assert r2["updated_tasks"] == 4

    tasks = mod.list_tasks(dst_db)
    assert len(tasks) == 4
    dup_task = next(t for t in tasks if t["media_id"] == "m2")
    assert "duplicate_of: live:m1:t1" in dup_task["body"]
    assert dup_task["target_harness"] == ""


def test_dispatch_one_and_export_json(tmp_path):
    mod = _load("kanban_core_test", KANBAN_PATH)
    router = _load("router_for_kanban", ROUTER_PATH)
    db_path = tmp_path / "kanban.db"
    cfg_path = tmp_path / "routing.json"
    cfg = router.default_routing_config()
    cfg["default_agent"] = "dry_run"
    cfg["agents"]["dry_run"]["model"] = "gemini-helium-low"
    router.save_routing_config(cfg_path, cfg)

    mod.init_db(db_path, now=1000)
    mod.create_task(
        db_path,
        "Check clip",
        task_id="t-disp",
        status="ready",
        bucket="A",
        target_repo="media-scout",
        canonical_url="https://www.instagram.com/reel/AbCdEf12345/",
        now=1000,
    )

    # Default dry_run previews without changing status.
    dry = mod.dispatch_one(db_path, task_id="t-disp", routing_config_path=cfg_path, dry_run=True, now=1001)
    assert dry["status"] == "dry_run"
    assert dry["intended_harness"] == "dry_run"
    assert dry["auto_routing_enabled"] is False
    assert "<untrusted_media_submission>" in dry["prompt"]
    assert mod.get_task_detail(db_path, "t-disp")["task"]["status"] == "ready"

    # Real dispatch refused without explicit approve_manual=True.
    with pytest.raises(mod.KanbanError, match="manual_dispatch_approval_required"):
        mod.dispatch_one(db_path, task_id="t-disp", routing_config_path=cfg_path, dry_run=False, approve_manual=False)

    # Explicitly approved manual dispatch transitions to review (not auto-done).
    real = mod.dispatch_one(db_path, task_id="t-disp", routing_config_path=cfg_path, dry_run=False, approve_manual=True, now=1002)
    assert real["status"] == "ok"
    assert real["next_status"] == "review"
    assert real["auto_routing_enabled"] is False

    out_json = tmp_path / "export.json"
    exported = mod.export_json(db_path, out_path=out_json, now=1003)
    assert exported["auto_routing_enabled"] is False
    assert len(exported["tasks"]) == 1
    assert out_json.is_file()
    if os.name != "nt":
        assert (out_json.stat().st_mode & 0o777) == 0o600


def test_cli_smoke(tmp_path):
    db_path = tmp_path / "cli_kanban.db"
    run = lambda *args: subprocess.run(  # noqa: E731
        [sys.executable, "-I", str(KANBAN_PATH), "--db", str(db_path), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run("init").returncode == 0
    c = run("create", "--id", "c1", "--title", "CLI task", "--bucket", "B", "--target-repo", "media-scout")
    assert c.returncode == 0, c.stderr
    assert json.loads(run("list", "--bucket", "B", "--repo", "media-scout").stdout)["count"] == 1
    assert json.loads(run("stats").stdout)["by_status"]["ready"] == 1
    assert run("comment", "c1", "--author", "owner", "--body", "looks good").returncode == 0
    assert json.loads(run("dispatch-one", "--task-id", "c1", "--dry-run").stdout)["status"] == "dry_run"
    assert json.loads(run("show", "c1").stdout)["comments"][0]["body"] == "looks good"


def test_settings_ui_kanban_board_endpoints_and_security(tmp_path):
    from html.parser import HTMLParser
    import shutil
    from urllib import error as urllib_error
    from urllib import request as urllib_request

    ui_path = ROOT / "plugins" / "media-scout" / "scripts" / "settings_ui.py"
    kanban = _load("kanban_core_ui_test", KANBAN_PATH)
    ui = _load("settings_ui_kanban_test", ui_path)

    cfg_path = tmp_path / "routing.json"
    db_path = tmp_path / "kanban.db"
    kanban.init_db(db_path, now=1000)
    kanban.create_task(
        db_path,
        "Board UI <script>alert(1)</script> task",
        task_id="kb-1",
        status="ready",
        bucket="A",
        target_repo="media-scout",
        now=1000,
    )
    kanban.create_task(
        db_path,
        "Blocked item",
        task_id="kb-2",
        status="blocked",
        bucket="C",
        target_repo="other-repo",
        now=1001,
    )

    server, token = ui.create_server(cfg_path, host="127.0.0.1", port=0, token="kb-csrf-tok", kanban_db=db_path)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # Query string on root works and inline JS has zero innerHTML & valid syntax.
        with urllib_request.urlopen(f"{base}/?tab=kanban", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Referrer-Policy") == "no-referrer"
            assert resp.headers.get("X-Frame-Options") == "DENY"
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            html = resp.read().decode("utf-8")
            assert "innerHTML" not in html
            assert "outerHTML" not in html

            class _ScriptGrabber(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.active = False
                    self.parts: list[str] = []

                def handle_starttag(self, tag, attrs):
                    if tag.lower() == "script":
                        self.active = True

                def handle_endtag(self, tag):
                    if tag.lower() == "script":
                        self.active = False

                def handle_data(self, data):
                    if self.active:
                        self.parts.append(data)

            parser = _ScriptGrabber()
            parser.feed(html)
            script_src = "".join(parser.parts)
            assert script_src.strip()
            if shutil.which("node"):
                js_file = tmp_path / "board_inline.js"
                js_file.write_text(script_src, encoding="utf-8")
                chk = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, check=False)
                assert chk.returncode == 0, chk.stderr

        # Unauthenticated kanban GET fails closed with 401.
        with pytest.raises(urllib_error.HTTPError) as exc_401:
            urllib_request.urlopen(f"{base}/api/kanban/tasks", timeout=5)
        assert exc_401.value.code == 401

        # Empty body PUT returns 400 (not 413).
        empty_req = urllib_request.Request(
            f"{base}/api/config",
            data=b"",
            headers={"X-Media-Scout-Token": token, "Content-Type": "application/json", "Content-Length": "0"},
            method="PUT",
        )
        with pytest.raises(urllib_error.HTTPError) as exc_400:
            urllib_request.urlopen(empty_req, timeout=5)
        assert exc_400.value.code == 400

        # Filter by status/bucket/repo.
        f_req = urllib_request.Request(
            f"{base}/api/kanban/tasks?status=ready&bucket=A&repo=media-scout",
            headers={"X-Media-Scout-Token": token},
        )
        with urllib_request.urlopen(f_req, timeout=5) as resp:
            listed = json.loads(resp.read().decode("utf-8"))
        assert listed["auto_routing_enabled"] is False
        assert [t["id"] for t in listed["tasks"]] == ["kb-1"]
        assert listed["stats"]["total"] == 2

        # Cross-origin PATCH blocked with 403.
        bad_origin = urllib_request.Request(
            f"{base}/api/kanban/tasks/kb-1",
            data=json.dumps({"target_harness": "codex_cli"}).encode("utf-8"),
            headers={
                "X-Media-Scout-Token": token,
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
            method="PATCH",
        )
        with pytest.raises(urllib_error.HTTPError) as exc_403:
            urllib_request.urlopen(bad_origin, timeout=5)
        assert exc_403.value.code == 403

        # Valid PATCH edits harness & model override.
        patch_req = urllib_request.Request(
            f"{base}/api/kanban/tasks/kb-1",
            data=json.dumps({"target_harness": "codex_cli", "model_override": "o4-mini"}).encode("utf-8"),
            headers={"X-Media-Scout-Token": token, "Content-Type": "application/json"},
            method="PATCH",
        )
        with urllib_request.urlopen(patch_req, timeout=5) as resp:
            patched = json.loads(resp.read().decode("utf-8"))
        assert patched["task"]["target_harness"] == "codex_cli"
        assert patched["task"]["model_override"] == "o4-mini"

        # Add comment & inspect detail.
        cmt_req = urllib_request.Request(
            f"{base}/api/kanban/tasks/kb-1/comment",
            data=json.dumps({"author": "owner", "body": "checked in UI"}).encode("utf-8"),
            headers={"X-Media-Scout-Token": token, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(cmt_req, timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["comment"]["body"] == "checked in UI"

        det_req = urllib_request.Request(f"{base}/api/kanban/tasks/kb-1", headers={"X-Media-Scout-Token": token})
        with urllib_request.urlopen(det_req, timeout=5) as resp:
            detail = json.loads(resp.read().decode("utf-8"))
        assert detail["comments"][0]["body"] == "checked in UI"
        assert len(detail["events"]) >= 3

        # Dry-run preview returns framed prompt without mutating task status.
        dry_req = urllib_request.Request(
            f"{base}/api/kanban/tasks/kb-1/dry-run",
            data=json.dumps({}).encode("utf-8"),
            headers={"X-Media-Scout-Token": token, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(dry_req, timeout=5) as resp:
            dry = json.loads(resp.read().decode("utf-8"))
        assert dry["status"] == "dry_run"
        assert dry["intended_harness"] == "codex_cli"
        assert dry["model"] == "o4-mini"
        assert "<untrusted_media_submission>" in dry["prompt"]
        assert kanban.get_task_detail(db_path, "kb-1")["task"]["status"] == "ready"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
