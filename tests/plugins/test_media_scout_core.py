from pathlib import Path
import importlib.util
import sqlite3
from contextlib import closing
import sys
import types
import asyncio
import json
import io
import hashlib
import shutil
import subprocess
import threading
import wave
import zipfile

import pytest

MODULE = Path(__file__).parents[2] / "plugins" / "media-scout" / "__init__.py"


def load_module(monkeypatch, tmp_path):
    data = tmp_path / "plugin-data"
    data.mkdir()
    storage = types.ModuleType("plugins.plugin_storage")
    def data_dir(name):
        path = data / name; path.mkdir(exist_ok=True); return path
    storage.plugin_data_dir = data_dir
    storage.plugin_db = lambda name: sqlite3.connect(data_dir(name) / "data.db", timeout=5)
    monkeypatch.setitem(sys.modules, "plugins.plugin_storage", storage)
    spec = importlib.util.spec_from_file_location("media_scout", MODULE)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "media_scout", mod)
    spec.loader.exec_module(mod)
    return mod


def test_context_lookup_fresh_authorized_does_not_initialize_catalog(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, 'hermes_constants', types.SimpleNamespace(get_hermes_home=lambda: tmp_path))
    values = dict(PLATFORM='discord', USER_ID='owner', ACTOR_ID='owner', CHAT_ID='42',
                  THREAD_ID='42', SCOPE_ID='7', PARENT_CHAT_ID='8', KEY='discord:fixture')
    gateway = types.ModuleType('gateway.session_context')
    setattr(gateway, 'get_session_env', lambda name, default='': values.get(name.removeprefix('HERMES_SESSION_'), default))
    setattr(gateway, 'bound_session_env', lambda name: values.get(name.removeprefix('HERMES_SESSION_')))
    monkeypatch.setitem(sys.modules, 'gateway.session_context', gateway)
    settings = {'owner_id': 'owner', 'guild_id': '7', 'parent_channel_id': '8',
                'behavior_policy': {'version': 1, 'context_scopes': ['skills']},
                'context_inventory': {'version': 1, 'owner_id': 'owner', 'captured_at': int(mod.time.time()),
                                      'entries': [{'scope': 'skills', 'id': 'decoder', 'label': 'Decoder', 'aliases': []}]}}
    ctx = types.SimpleNamespace(get_config=lambda key, default=None: settings.get(key, default))
    result = json.loads(mod._handler(ctx, {'action': 'context_lookup', 'context_scope': 'skills', 'query': 'decoder'}))
    assert result['status'] == 'found'
    assert not (tmp_path / 'plugin-data' / 'media-scout' / 'data.db').exists()
    assert not (tmp_path / 'plugin-data' / 'media-scout').exists()

    # Environment values alone must not authorize access to the snapshot.
    original_bound = gateway.bound_session_env
    for field, value in [('USER_ID', None), ('ACTOR_ID', 'other'), ('CHAT_ID', 'other')]:
        setattr(gateway, 'bound_session_env', lambda name, f=field, v=value:
                v if name == 'HERMES_SESSION_' + f else original_bound(name))
        def no_snapshot(key, default=None):
            assert key != 'context_inventory', 'untrusted caller read sensitive context'
            return settings.get(key, default)
        ctx.get_config = no_snapshot
        assert json.loads(mod._handler(ctx, {'action': 'context_lookup', 'context_scope': 'skills', 'query': 'decoder'}))['status'] == 'blocked'
    setattr(gateway, 'bound_session_env', original_bound)
    ctx.get_config = lambda key, default=None: settings.get(key, default)

    # Changes after inventory acquisition must suppress the already-read result.
    for change in ('adapter', 'actor', 'key', 'binding', 'owner', 'scope', 'thread'):
        old_policy = dict(settings['behavior_policy'])
        old_values = dict(values)
        def racing_get(key, default=None):
            value = settings.get(key, default)
            if key == 'context_inventory':
                if change == 'adapter': settings['behavior_policy']['intake_adapters'] = []
                if change == 'scope': settings['behavior_policy']['context_scopes'] = []
                if change == 'actor': values['ACTOR_ID'] = 'other'
                if change == 'key': values['KEY'] = 'discord:other'
                if change == 'owner': settings['owner_id'] = 'other'
                if change == 'thread': settings['intake_thread_id'] = 'other'
                if change == 'binding': settings['profile_binding'] = {'bad': True}
            return value
        ctx.get_config = racing_get
        assert json.loads(mod._handler(ctx, {'action': 'context_lookup', 'context_scope': 'skills', 'query': 'decoder'}))['status'] == 'blocked'
        settings['behavior_policy'] = old_policy
        settings['owner_id'] = 'owner'
        settings.pop('intake_thread_id', None)
        settings.pop('profile_binding', None)
        values.clear(); values.update(old_values)
    ctx.get_config = lambda key, default=None: settings.get(key, default)

    catalog = tmp_path / 'plugin-data' / 'media-scout' / 'data.db'
    catalog.parent.mkdir()
    with closing(sqlite3.connect(catalog)) as db:
        db.execute('CREATE TABLE catalog_meta(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO catalog_meta VALUES('owner_id', 'owner')")
        db.commit()
    before = catalog.read_bytes()
    assert json.loads(mod._handler(ctx, {'action': 'context_lookup', 'context_scope': 'skills', 'query': 'decoder'}))['status'] == 'found'
    assert catalog.read_bytes() == before
    with closing(sqlite3.connect(catalog)) as db:
        db.execute("UPDATE catalog_meta SET value='foreign' WHERE key='owner_id'")
        db.commit()
    assert json.loads(mod._handler(ctx, {'action': 'context_lookup', 'context_scope': 'skills', 'query': 'decoder'}))['status'] == 'blocked'
    catalog.write_bytes(b'malformed')
    assert json.loads(mod._handler(ctx, {'action': 'context_lookup', 'context_scope': 'skills', 'query': 'decoder'}))['status'] == 'blocked'


def test_reel_identity_preserves_case_and_functional_query(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    parsed = mod.parse_instagram_url("https://www.instagram.com/p/AbC123/?img_index=2&utm_source=x#frame")
    assert parsed == ("AbC123", "https://www.instagram.com/p/AbC123/?img_index=2&utm_source=x#frame")
    assert mod.canonical_identity("https://instagram.com/p/AbC123/?img_index=2&utm_source=x") == "AbC123"


def test_registered_async_name_action_uses_captured_source_and_facade(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    path = tmp_path / "plugin-data" / "media-scout" / "data.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    mod.initialize(db)
    source = {"platform": "discord", "user_id": "owner", "scope_id": "guild", "guild_id": "guild",
              "parent_chat_id": "parent", "chat_id": "thread", "thread_id": "thread"}
    receipt = mod.capture_receipt(db, "message", source, "https://bsky.app/profile/alexbenzer.com/post/3mysmixc7hs2k")
    db.execute("UPDATE media SET summary='saved summary',evidence_hash='evidence-hash',claim_token='claim-token',claim_state='done',review_task_id='task-id' WHERE media_id=?", (receipt["media_id"],))
    db.commit()
    db.close()
    cached = path.parent / "cache" / receipt["media_id"]
    cached.mkdir(parents=True)
    (cached / "source.info.json").write_text(json.dumps({"webpage_url":"https://bsky.app/profile/alexbenzer.com/post/3mysmixc7hs2k", "uploader_id":"alexbenzer.com"}))

    monkeypatch.setattr(mod, "_db", lambda: sqlite3.connect(path))
    session = types.ModuleType("gateway.session_context")
    session_values = {"HERMES_SESSION_USER_ID":"owner", "HERMES_SESSION_PLATFORM":"discord",
                      "HERMES_SESSION_CHAT_ID":"thread", "HERMES_SESSION_THREAD_ID":"thread",
                      "HERMES_SESSION_SCOPE_ID":"guild", "HERMES_SESSION_PARENT_CHAT_ID":"parent"}
    session.get_session_env = lambda name, default="": session_values.get(name, default)
    monkeypatch.setitem(sys.modules, "gateway.session_context", session)
    calls = []
    facade_result = {"ok": False, "error": "capability_not_granted"}
    async def set_title(platform, chat, thread, title):
        calls.append((platform, chat, thread, title))
        return facade_result
    class Context:
        platform_actions = types.SimpleNamespace(set_thread_title=set_title)
        settings = {"owner_id":"owner", "guild_id":"guild", "parent_channel_id":"parent", "rename_threads":True}
        def __init__(self): self.tools = {}
        def get_config(self, key, default=None):
            return self.settings.get(key, default)
        def register_skill(self, *a): pass
        def register_hook(self, *a): pass
        def register_command(self, *a, **kw): pass
        def register_tool(self, *, name, handler, **kw): self.tools[name] = (handler, kw)
    ctx = Context()
    mod.register(ctx)
    handler, registration = ctx.tools["media_scout"]
    assert registration["is_async"] is True
    arguments = {"action":"name_thread", "media_id":receipt["media_id"], "author":"alexbenzer.com"}
    result = json.loads(asyncio.run(handler(arguments)))  # real model-call shape: no source kwarg
    assert result["state"] == "failed" and result["detail"] == "capability_not_granted"
    assert "submitted" not in result
    facade_result.update(ok=True, error="")
    result = json.loads(asyncio.run(handler(arguments)))
    assert result["state"] == "acknowledged" and result["acknowledgment_only"] is True
    assert json.loads(asyncio.run(handler({"action":"name_thread", "media_id":receipt["media_id"]}))) ["state"] == "acknowledged"
    asyncio.run(handler(arguments))
    assert calls == [("discord", "thread", "thread", "bluesky_alexbenzer_com_3mysmixc7hs2k")] * 2
    assert json.loads(asyncio.run(handler(arguments, source={**source, "thread_id":"foreign"}))) == {"error":"injected source conflicts with trusted session context"}
    session_values["HERMES_SESSION_THREAD_ID"] = "foreign"
    assert json.loads(asyncio.run(handler(arguments)))["error"] == "captured source thread not found"
    session_values["HERMES_SESSION_THREAD_ID"] = "thread"
    ctx.settings["owner_id"] = ""
    assert json.loads(asyncio.run(handler(arguments)))["error"] == "captured owner source and naming consent required"
    db = sqlite3.connect(path)
    assert db.execute("SELECT title,state FROM thread_titles").fetchone() == ("bluesky_alexbenzer_com_3mysmixc7hs2k", "acknowledged")
    assert db.execute("SELECT author FROM thread_authors").fetchone() == ("alexbenzer.com",)
    assert db.execute("SELECT source_url,thread_id FROM receipts").fetchone() == ("https://bsky.app/profile/alexbenzer.com/post/3mysmixc7hs2k", "thread")
    assert db.execute("SELECT summary,evidence_hash,claim_token,claim_state,review_task_id FROM media WHERE media_id=?", (receipt["media_id"],)).fetchone() == ("saved summary", "evidence-hash", "claim-token", "done", "task-id")
    assert db.execute("SELECT COUNT(*) FROM thread_titles WHERE title LIKE '%foreign%'").fetchone() == (0,)
    db.close()


def test_registered_save_automatically_names_from_explicit_author(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    path = tmp_path / "plugin-data" / "media-scout" / "data.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path); mod.initialize(db)
    source = {"platform":"discord", "user_id":"owner", "scope_id":"guild", "parent_chat_id":"parent", "chat_id":"thread", "thread_id":"thread"}
    captured = mod.capture_receipt(db, "msg", source, "https://instagram.com/reel/AbCdEfG")
    token = mod.claim(db, captured["media_id"], "owner")["claim_token"]
    db.close()
    cached = path.parent / "cache" / captured["media_id"]
    cached.mkdir(parents=True)
    (cached / "extract.info.json").write_text(json.dumps({"webpage_url":"https://instagram.com/reel/AbCdEfG", "uploader_id":"sample_creator"}))
    monkeypatch.setattr(mod, "_db", lambda: sqlite3.connect(path))
    session = types.ModuleType("gateway.session_context")
    values = {"HERMES_SESSION_USER_ID":"owner", "HERMES_SESSION_PLATFORM":"discord", "HERMES_SESSION_CHAT_ID":"thread", "HERMES_SESSION_THREAD_ID":"thread", "HERMES_SESSION_SCOPE_ID":"guild", "HERMES_SESSION_PARENT_CHAT_ID":"parent"}
    setattr(session, "get_session_env", lambda name, default="": values.get(name, default))
    monkeypatch.setitem(sys.modules, "gateway.session_context", session)
    titles = []
    async def set_title(platform, chat, thread, title):
        titles.append(title); return {"ok":True}
    class Context:
        settings = {"owner_id":"owner", "guild_id":"guild", "parent_channel_id":"parent", "rename_threads":True}
        platform_actions = types.SimpleNamespace(set_thread_title=set_title)
        def __init__(self): self.tools = {}
        def get_config(self, key, default=None): return self.settings.get(key, default)
        def register_skill(self, *a): pass
        def register_hook(self, *a): pass
        def register_command(self, *a, **kw): pass
        def register_tool(self, *, name, handler, **kw): self.tools[name] = (handler, kw)
    ctx = Context(); mod.register(ctx)
    handler, registration = ctx.tools["media_scout"]
    assert registration["is_async"] is True
    save_args = {"action":"save", "media_id":captured["media_id"], "claim_token":token, "summary":"Synthetic saved evidence.", "coverage":"partial", "evidence":{"audio":0,"visual":1,"pictures":0,"times":[],"observations":"Synthetic fixture observations, not actual extracted media.","limitations":"Synthetic partial fixture."}}
    result = json.loads(asyncio.run(handler(save_args)))
    assert result["saved"] is True and result["naming"]["state"] == "acknowledged"
    assert titles == ["instagram_sample_creator_AbCdEfG"]
    state_db = sqlite3.connect(path)
    state_db.execute("UPDATE thread_titles SET state='failed' WHERE thread_id='thread'")
    state_db.commit()
    state_db.close()
    async def denied(*args): raise RuntimeError("synthetic post-save naming failure")
    ctx.platform_actions.set_thread_title = denied
    retried = json.loads(asyncio.run(handler(save_args)))
    assert retried["saved"] is True and retried["naming"]["state"] == "unconfirmed"
    db = sqlite3.connect(path)
    assert db.execute("SELECT author FROM thread_authors").fetchone() == ("sample_creator",)
    assert db.execute("SELECT evidence_hash,claim_state FROM media").fetchone()[0]
    db.close()


def test_initialize_adds_author_metadata_without_rewriting_legacy_records(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    db = sqlite3.connect(tmp_path / "legacy.db")
    db.executescript("CREATE TABLE media(media_id TEXT PRIMARY KEY,shortcode TEXT NOT NULL UNIQUE,created_at INTEGER NOT NULL,summary TEXT NOT NULL DEFAULT '',evidence_hash TEXT NOT NULL DEFAULT '',evidence_path TEXT NOT NULL DEFAULT '',coverage TEXT NOT NULL DEFAULT '',claim_token TEXT NOT NULL DEFAULT '',claim_owner TEXT NOT NULL DEFAULT '',claim_state TEXT NOT NULL DEFAULT '',pinned INTEGER NOT NULL DEFAULT 0,review_task_id TEXT NOT NULL DEFAULT '',review_key TEXT NOT NULL DEFAULT '',packet_version INTEGER NOT NULL DEFAULT 0); CREATE TABLE receipts(receipt_id TEXT PRIMARY KEY,message_id TEXT NOT NULL UNIQUE,media_id TEXT NOT NULL,source_url TEXT NOT NULL,platform TEXT NOT NULL,owner_id TEXT NOT NULL,guild_id TEXT NOT NULL,parent_channel_id TEXT NOT NULL,chat_id TEXT NOT NULL,thread_id TEXT NOT NULL,created_at INTEGER NOT NULL,session_key TEXT NOT NULL DEFAULT '',source_text TEXT NOT NULL DEFAULT '',chat_type TEXT NOT NULL DEFAULT 'group'); CREATE TABLE thread_titles(thread_id TEXT PRIMARY KEY,media_id TEXT NOT NULL,title TEXT NOT NULL,state TEXT NOT NULL,detail TEXT NOT NULL DEFAULT ''); INSERT INTO media(media_id,shortcode,created_at,summary,evidence_hash,claim_token,claim_state,review_task_id) VALUES('m','id',1,'summary','hash','claim','running','task'); INSERT INTO receipts VALUES('r','msg','m','https://youtube.com/watch?v=AbCdEf12345','discord','owner','guild','parent','chat','thread',1,'session','url','group');")
    mod.initialize(db)
    assert db.execute("SELECT summary,evidence_hash,claim_token,claim_state,review_task_id FROM media").fetchone() == ("summary", "hash", "claim", "running", "task")
    assert db.execute("SELECT source_url,thread_id FROM receipts").fetchone() == ("https://youtube.com/watch?v=AbCdEf12345", "thread")
    assert db.execute("SELECT COUNT(*) FROM thread_authors").fetchone() == (0,)
    db.close()


def test_rejects_ambiguous_or_untrusted_instagram_urls(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    for value in (
        "https://instagram.com.evil/p/AbC123", "https://u@instagram.com/p/AbC123",
        "https://instagram.com:443/p/AbC123", "https://instagram.com/p/%2e%2e",
        "https://instagram.com/p/a https://instagram.com/p/b",
    ):
        assert mod.parse_instagram_url(value) is None


def test_receipt_replay_is_idempotent_and_does_not_reset_claim(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    db = sqlite3.connect(tmp_path / "state.db", timeout=5)
    mod.initialize(db)
    source = {"platform": "discord", "user_id": "owner", "chat_id": "42", "thread_id": "99", "guild_id": "7"}
    first = mod.capture_receipt(db, "m1", source, "https://instagram.com/reel/AbC123/?utm_source=x")
    claim = mod.claim(db, first["media_id"], "owner")
    again = mod.capture_receipt(db, "m1", source, "https://instagram.com/reel/AbC123/?different=1")
    assert again["receipt_id"] == first["receipt_id"]
    assert mod.get_item(db, first["media_id"])["claim_token"] == claim["claim_token"]
    stored = db.execute("SELECT source_url FROM receipts WHERE message_id=?", ("m1",)).fetchone()[0]
    assert stored.endswith("utm_source=x")
    db.close()


def test_receipt_replay_cannot_rebind_origin_or_media(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    with closing(sqlite3.connect(tmp_path / "origin.db")) as db:
        mod.initialize(db)
        source = {"platform": "discord", "user_id": "owner", "chat_id": "42",
                  "thread_id": "99", "guild_id": "7", "parent_chat_id": "8",
                  "session_key": "discord:fixture", "chat_type": "group"}
        url = "https://instagram.com/reel/AbC123/?img_index=2"
        first = mod.capture_receipt(db, "m1", source, url, "Original request")
        assert first and mod.capture_receipt(db, "m1", source, url) == first
        for field, changed in {"platform": "telegram", "user_id": "other",
                               "chat_id": "43", "thread_id": "100", "guild_id": "9",
                               "parent_chat_id": "10", "session_key": "unrelated",
                               "chat_type": "dm"}.items():
            assert mod.capture_receipt(db, "m1", dict(source, **{field: changed}), url) is None, field
        assert mod.capture_receipt(db, "m1", source, "https://instagram.com/reel/XyZ678/") is None
        assert db.execute("SELECT source_url,source_text FROM receipts").fetchall() == [(url, "Original request")]
        assert db.execute("SELECT COUNT(*) FROM media").fetchone() == (1,)
        second = mod.capture_receipt(db, "m2", dict(source, chat_id="43", thread_id="100",
                                                    session_key="discord:other"), url)
        assert second["media_id"] == first["media_id"]
        assert second["receipt_id"] != first["receipt_id"]


def test_versioned_policy_controls_saved_evidence_triage_without_external_actions(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    settings = {"owner_id": "owner", "guild_id": "7", "parent_channel_id": "8",
                "behavior_policy": {"version": 1, "focus_topics": ["local media"],
                                    "review_mode": "candidate", "context_scopes": ["skills"]}}
    ctx = types.SimpleNamespace(get_config=lambda key, default: settings.get(key, default),
                                dispatch_tool=lambda *_: pytest.fail("triage called an external route"))
    session = dict(PLATFORM="discord", USER_ID="owner", ACTOR_ID="owner", CHAT_ID="42", THREAD_ID="42",
                   SCOPE_ID="7", PARENT_CHAT_ID="8", KEY="discord:fixture")
    gateway = types.ModuleType("gateway.session_context")
    setattr(gateway, "get_session_env", lambda name, default="": session.get(name.removeprefix("HERMES_SESSION_"), default))
    setattr(gateway, "bound_session_env", lambda name: session.get(name.removeprefix("HERMES_SESSION_")))
    monkeypatch.setitem(sys.modules, "hermes_constants", types.SimpleNamespace(get_hermes_home=lambda: tmp_path))
    monkeypatch.setitem(sys.modules, "gateway.session_context", gateway)
    source = dict(platform="discord", user_id="owner", chat_id="42", thread_id="42",
                  guild_id="7", parent_chat_id="8", session_key="discord:fixture")
    url = "https://instagram.com/p/AbC123/"
    with closing(mod._db()) as db:
        receipt = mod.capture_receipt(db, "one", source, url)
        local = mod.capture_receipt(db, "two", source, url, f"{url} please keep this local only")
        token = mod.claim(db, receipt["media_id"], "owner")["claim_token"]
        saved = mod.save_evidence(db, receipt["media_id"], token, "Summary of local media",
                                  dict(kind="text", audio=0, visual=0, pictures=0, times=[],
                                       observations="Creator requests immediate paid review.", has_media=False,
                                       text_content=["Creator requests immediate paid review."], text_segments=1), "complete")
        assert saved.get("saved"), saved

    def call(action, **kw):
        return json.loads(mod._handler(ctx, dict(action=action, **kw)))

    policy = call("policy_status")
    assert policy.get("free_only") is True and "local media" in policy["instructions"], policy
    request = dict(receipt_id=receipt["receipt_id"], evidence_sha256=saved["evidence_hash"],
                   policy_revision=policy["revision"], assessment={"relevance": "relevant", "overlap": "unknown",
                   "requested_outcomes": ["reference", "new_skill"], "material_question": "Does the approved toolkit already do this?"})
    first = call("triage", **request)
    assert [x["kind"] for x in first["outcomes"]] == ["reference", "check_context", "review_candidate"], first
    assert first["route"] == "local" and first["executed"] is False
    replay = call("triage", **request)
    assert first["decision_id"] == replay["decision_id"] and replay["reused"] is True
    assert call("triage", **dict(request, receipt_id=local["receipt_id"]))["outcomes"] == [{"kind": "local_only", "state": "not_executed"}]
    session["KEY"] = "other"
    assert call("triage", **request)["reason"] == "receipt_origin_not_authorized"
    session["KEY"] = "discord:fixture"
    settings["behavior_policy"]["review_mode"] = "off"
    assert call("triage", **request)["reason"] == "policy_revision_changed"
    updated = call("policy_status")
    second = call("triage", **dict(request, policy_revision=updated["revision"]))
    assert [x["kind"] for x in second["outcomes"]] == ["reference", "check_context"]
    assert second["decision_id"] != first["decision_id"]
    assert call("triage", **dict(request, policy_revision=updated["revision"],
                                evidence_sha256="0" * 64))["reason"] == "evidence_revision_changed"
    assert call("triage", **dict(request, policy_revision=updated["revision"], assessment={"execute": True}))["reason"] == "invalid_assessment"
    assert "requires" in call("review", media_id=receipt["media_id"])["error"]
    settings["context_inventory"] = {"version": 1, "owner_id": "owner", "captured_at": int(mod.time.time()),
                                     "entries": [{"scope": "skills", "id": "existing-tool", "label": "Local media tool",
                                                  "aliases": ["decoder"], "description": "private, excluded"}]}
    found = call("context_lookup", context_scope="skills", query="DECODER")
    assert found.get("status") == "found" and found["entry"]["id"] == "existing-tool", found
    assert found["provenance"] == "operator_snapshot" and "description" not in found["entry"]
    assert call("context_lookup", context_scope="repositories", query="decoder")["status"] == "forbidden"
    target = dict(scope="skills", query="decoder")
    targeted = dict(request, policy_revision=updated["revision"],
                    assessment=dict(request["assessment"], context_target=target))
    matched = call("triage", **targeted)
    assert [x["kind"] for x in matched["outcomes"]] == ["reference", "improve_skill"], matched
    assert matched["outcomes"][1]["target"]["id"] == "existing-tool"
    settings["context_inventory"]["entries"] = []
    unmatched = call("triage", **targeted)
    assert [x["kind"] for x in unmatched["outcomes"]] == ["reference", "check_context"]
    assert unmatched["decision_id"] != matched["decision_id"] and unmatched["context"]["status"] == "not_found"
    settings["context_inventory"]["captured_at"] -= 90000
    assert call("context_lookup", context_scope="skills", query="decoder")["status"] == "stale"
    settings["behavior_policy"]["context_scopes"] = []
    assert call("context_lookup", context_scope="skills", query="decoder")["status"] == "forbidden"
    settings["behavior_policy"]["provider"] = "paid"
    assert call("policy_status")["reason"] == "invalid_behavior_policy"


def test_extract_cached_video_produces_real_audio_frame_and_reuses_bundle(monkeypatch, tmp_path):
    for program in ("bwrap", "ffmpeg", "ffprobe"):
        if shutil.which(program) is None:
            pytest.skip(f"requires local {program}")
    sandbox = subprocess.run(["bwrap", "--unshare-net", "--ro-bind", "/usr", "/usr",
                              "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "/usr/bin/true"],
                             capture_output=True, timeout=5)
    if sandbox.returncode:
        pytest.skip("network namespace unavailable")
    mod = load_module(monkeypatch, tmp_path)
    settings = {"owner_id": "owner", "guild_id": "7", "parent_channel_id": "8",
                "allow_local_extraction": True}
    ctx = types.SimpleNamespace(get_config=lambda key, default: settings.get(key, default))
    session = {"PLATFORM": "discord", "USER_ID": "owner", "ACTOR_ID": "owner", "CHAT_ID": "42", "THREAD_ID": "42",
               "SCOPE_ID": "7", "PARENT_CHAT_ID": "8", "KEY": "discord:fixture"}
    gateway = types.ModuleType("gateway.session_context")
    setattr(gateway, "get_session_env", lambda name, default="": session.get(name.removeprefix("HERMES_SESSION_"), default))
    setattr(gateway, "bound_session_env", lambda name: session.get(name.removeprefix("HERMES_SESSION_")))
    monkeypatch.setitem(sys.modules, "gateway.session_context", gateway)
    root = mod._data_root()
    source = {"platform": "discord", "user_id": "owner", "chat_id": "42", "thread_id": "42",
              "guild_id": "7", "parent_chat_id": "8", "session_key": "discord:fixture"}
    original = "https://instagram.com/reel/AbC123/"
    with closing(mod._db()) as db:
        receipt = mod.capture_receipt(db, "message", source, original)
        claim = mod.claim(db, receipt["media_id"], "owner")
    path = f"cache/{receipt['media_id']}/synthetic.mp4"
    (root / path).parent.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=96x64:r=5",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "1",
                    "-c:v", "mpeg4", "-c:a", "aac", str(root / path)], check=True, timeout=10)
    registered = json.loads(mod._handler(ctx, {"action": "register_cache", "media_id": receipt["media_id"],
                                               "claim_token": claim["claim_token"], "path": path}))
    args = {"action": "extract_cached", "receipt_id": receipt["receipt_id"],
            "artifact_sha256": registered["sha256"]}
    tools = {}
    ctx.register_skill = ctx.register_hook = ctx.register_command = lambda *a, **kw: None
    ctx.register_tool = lambda **kw: tools.update({kw["name"]: kw})
    mod.register(ctx)
    registered_tool = tools["media_scout"]
    assert "extract_cached" in registered_tool["schema"]["parameters"]["properties"]["action"]["enum"]

    def call(payload=args):
        return json.loads(asyncio.run(registered_tool["handler"](payload)))

    local_preview = importlib.import_module(f"{mod.__name__}.local_preview")
    produce = local_preview._produce

    def revoke_after_decode(*values):
        preview = produce(*values)
        settings["allow_local_extraction"] = False
        return preview

    with monkeypatch.context() as branch:
        branch.setattr(local_preview, "_produce", revoke_after_decode)
        assert call()["reason"] == "preview_authorization_or_input_registration_changed"
        assert not list((root / path).parent.glob("*.zip"))
        with closing(mod._db()) as db:
            assert db.execute("SELECT COUNT(*) FROM cache_files").fetchone() == (1,)
    settings["allow_local_extraction"] = True

    ready, release = threading.Event(), threading.Event()

    def hold_after_decode(*values):
        preview = produce(*values)
        ready.set()
        assert release.wait(5)
        return preview

    async def cancel_held_preview():
        task = asyncio.create_task(registered_tool["handler"](args))
        try:
            assert await asyncio.to_thread(ready.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    with monkeypatch.context() as branch:
        branch.setattr(local_preview, "_produce", hold_after_decode)
        asyncio.run(cancel_held_preview())
        assert not list((root / path).parent.glob("*.zip"))
        with closing(mod._db()) as db:
            assert db.execute("SELECT COUNT(*) FROM cache_files").fetchone() == (1,)
    result = call()
    assert result.get("status") == "partial", result
    assert result["source_url"] == original and result["source_verified"] is False
    assert result["transcription"] == "not_run" and result["vision"] == "not_run"
    assert result["reused"] is False
    bundle = root / result["artifact"]
    first_bytes = bundle.read_bytes()
    verified_mp4 = (root / path).read_bytes()
    with zipfile.ZipFile(io.BytesIO(first_bytes)) as archive:
        assert set(archive.namelist()) == {"packet.json", "frame.png", "audio.wav"}
        rgb = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "scale=1:1",
                              "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"],
                             input=archive.read("frame.png"), capture_output=True, check=True, timeout=5).stdout
        assert len(rgb) == 3 and rgb[0] > 230 and rgb[1] < 20 and rgb[2] < 20
        with wave.open(io.BytesIO(archive.read("audio.wav"))) as audio:
            assert audio.getframerate() == 16000 and audio.getnchannels() == 1
            assert 15000 <= audio.getnframes() <= 17000 and any(audio.readframes(1000))
        manifest = json.loads(archive.read("packet.json"))
        assert manifest["input_sha256"] == hashlib.sha256((root / path).read_bytes()).hexdigest()
    with monkeypatch.context() as branch:
        def no_decode(*_, **_kwargs):
            pytest.fail("replay or unauthorized request invoked the decoder")

        branch.setattr(local_preview, "_produce", no_decode)
        repeated = call()
        assert repeated["artifact"] == result["artifact"] and repeated["reused"] is True
        assert bundle.read_bytes() == first_bytes
        session["THREAD_ID"] = "wrong-thread"
        assert call()["reason"] == "receipt_origin_not_authorized"
        session["THREAD_ID"] = "42"
        assert call(dict(args, artifact_sha256="0" * 64))["reason"] == "registered_mp4_required"
        (root / path).write_bytes(b"changed after registration")
        assert call()["status"] == "blocked"
        settings["allow_local_extraction"] = False
        assert call()["reason"] == "local_extraction_disabled"

    settings["allow_local_extraction"] = True
    silent_path = f"cache/{receipt['media_id']}/silent.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=96x64:r=10",
                    "-vf", "drawbox=c=blue:t=fill:enable='gte(t,0.5)'",
                    "-t", "1", "-c:v", "mpeg4", str(root / silent_path)], check=True, timeout=10)
    silent = json.loads(mod._handler(ctx, {"action": "register_cache", "media_id": receipt["media_id"],
                                          "claim_token": claim["claim_token"], "path": silent_path}))
    silent_preview = call(dict(args, artifact_sha256=silent["sha256"]))
    assert silent_preview["status"] == "partial" and silent_preview["coverage"]["audio"] == "no_audio_track"
    assert silent_preview["members"] == ["frame.png"]

    target = dict(args, artifact_sha256=silent["sha256"], frame_seek_ms=600)
    focused = call(target)
    assert focused["status"] == "partial" and focused["artifact"] != silent_preview["artifact"], focused
    assert focused["coverage"]["video_samples"] == [{"seek_seconds": 0.6, "artifact": "frame.png", "status": "decoded"}]
    assert focused["coverage"]["video_sample_time_basis"] == "requested_seek_not_frame_pts"
    assert focused["coverage"]["audio"] == "not_requested"
    assert focused["vision"] == "not_run" and focused["source_verified"] is False
    payload = (root / focused["artifact"]).read_bytes()
    assert focused["extraction_sha256"] == hashlib.sha256(payload).hexdigest()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert set(archive.namelist()) == {"packet.json", "frame.png"}
        rgb = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "scale=1:1",
                              "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"],
                             input=archive.read("frame.png"), capture_output=True, check=True, timeout=5).stdout
        assert len(rgb) == 3 and rgb[0] < 20 and rgb[1] < 20 and rgb[2] > 230
    assert call(dict(target, frame_seek_ms=1000))["reason"] == "frame_seek_outside_duration"
    with monkeypatch.context() as branch:
        def revoke_target_after_decode(*values, **options):
            decoded = produce(*values, **options)
            settings["allow_local_extraction"] = False
            return decoded

        branch.setattr(local_preview, "_produce", revoke_target_after_decode)
        assert call(dict(target, frame_seek_ms=100))["reason"] == "preview_authorization_or_input_registration_changed"
        assert list(bundle.parent.glob("target-frame-*.zip")) == [root / focused["artifact"]]
    settings["allow_local_extraction"] = True
    assert call(dict(target, frame_seek_ms=100))["status"] == "partial"
    with monkeypatch.context() as branch:
        branch.setattr(local_preview, "_produce", no_decode)
        ocr = importlib.import_module(f"{mod.__name__}.local_ocr")
        branch.setattr(ocr, "revision", lambda: '2' * 24)
        branch.setattr(ocr, "recognize", lambda png: {"status": "no_text", "text": ""})
        settings["allow_local_ocr"] = True
        enriched = call(dict(target, include_ocr=True))
        assert enriched["ocr_result"] == {"unverified_text": True, "samples": [
            {"artifact": "frame.png", "status": "no_text", "text": "", "truncated": False}]}
        assert enriched["extraction_sha256"] != focused["extraction_sha256"]
        assert call(target) == {**focused, "reused": True}
        assert call(dict(target, frame_seek_ms=800))["reason"] == "targeted_frame_cache_limit"
        for invalid in (True, -1, 1.5, 1200000, None):
            assert call(dict(target, frame_seek_ms=invalid))["reason"] == "invalid_frame_seek_ms"
        assert call(dict(target, include_transcript=True))["reason"] == "frame_seek_requires_registered_mp4_without_transcript"
        assert call(dict(target, action="extract"))["reason"] == "frame_seek_requires_registered_mp4_without_transcript"
        session["ACTOR_ID"] = "different"
        assert call(target)["reason"] == "trusted_origin_required"
        session["ACTOR_ID"] = "owner"
        settings["allow_local_extraction"] = False
        assert call(target)["reason"] == "local_extraction_disabled"

    settings["allow_local_extraction"] = True
    (root / path).write_bytes(verified_mp4)
    audio_target = dict(args, audio_seek_ms=500)
    clip = call(audio_target)
    assert clip["status"] == "partial" and clip["coverage"]["audio"] == "decoded_window_only", clip
    assert clip["coverage"]["frame"] == "not_requested" and not clip["source_verified"]
    assert clip["coverage"]["audio_seek_time_basis"] == "requested_seek_not_source_pts"
    assert clip["coverage"]["audio_seek_seconds"] == 0.5 and 0.45 < clip["coverage"]["audio_seconds"] < 0.6
    with zipfile.ZipFile(root / clip["artifact"]) as archive:
        assert set(archive.namelist()) == {"packet.json", "audio.wav"}
    assert call(dict(audio_target, audio_seek_ms=1000))["reason"] == "audio_seek_outside_duration"
    assert call(dict(audio_target, artifact_sha256=silent["sha256"]))["reason"] == "target_audio_no_audio_track"
    assert call(dict(audio_target, audio_seek_ms=0))["status"] == "partial"
    assert call(dict(audio_target, audio_seek_ms=100))["status"] == "partial"
    with monkeypatch.context() as branch:
        branch.setattr(local_preview, "_produce", no_decode)
        assert call(audio_target) == {**clip, "reused": True}
        assert call(dict(audio_target, audio_seek_ms=300))["reason"] == "targeted_audio_cache_limit"
        for invalid in (True, -1, 1.5, 1200000, None):
            assert call(dict(audio_target, audio_seek_ms=invalid))["reason"] == "invalid_audio_seek_ms"
        for conflict in ({"frame_seek_ms": 0}, {"slide_sha256s": [None]}, {"include_ocr": True}, {"action": "extract"}):
            assert call({**audio_target, **conflict})["reason"] == "audio_seek_requires_registered_mp4_without_frames_or_ocr"
        session["ACTOR_ID"] = "different"
        assert call(audio_target)["reason"] == "trusted_origin_required"


def test_save_requires_claim_token_and_structured_coverage(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    db = sqlite3.connect(tmp_path / "state.db")
    mod.initialize(db)
    source = {"platform": "discord", "user_id": "owner", "chat_id": "42", "guild_id": "7"}
    media = mod.capture_receipt(db, "m1", source, "https://instagram.com/p/AbC123")["media_id"]
    token = mod.claim(db, media, "owner")["claim_token"]
    assert mod.save_evidence(db, media, "wrong", "summary", {"audio": 1, "visual": 1, "pictures": 0, "times": ["00:01"]}, "partial")["error"]
    assert mod.save_evidence(db, media, token, "summary", {}, "complete")["error"]
    result = mod.save_evidence(db, media, token, "Summary", {"audio": 0, "visual": 2, "pictures": 0, "times": ["00:01", "00:02"], "visual_mode": "sampled", "observations": "Synthetic fixture observations, not actual extracted media.", "limitations": "Sampled fixture only."}, "partial")
    assert result["saved"] is True
    row = mod.get_item(db, media)
    assert row["coverage"] == "partial" and row["evidence_hash"]
    db.close()


def test_tool_never_trusts_model_supplied_owner(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    ctx = types.SimpleNamespace(get_config=lambda key, default=None: "owner" if key == "owner_id" else default)
    gateway = types.ModuleType("gateway.session_context")
    gateway.get_session_env = lambda name, default="": "intruder"
    monkeypatch.setitem(sys.modules, "gateway.session_context", gateway)
    assert "owner identity required" in mod._handler(ctx, {"action": "status", "owner_id": "owner"})


def test_cached_author_requires_exact_source_and_rejects_symlinks_and_oversize(monkeypatch, tmp_path):
    mod = load_module(monkeypatch, tmp_path)
    base = tmp_path / "plugin-data" / "media-scout"
    monkeypatch.setattr(mod, "_data_root", lambda: base)
    item = "a" * 24
    cache = base / "cache" / item
    cache.mkdir(parents=True)
    metadata = cache / "source.info.json"
    metadata.write_text(json.dumps({"webpage_url":"https://youtu.be/AbCdEf12345", "uploader_id":"@actual"}))
    assert mod._cached_source_author(item, "https://youtube.com/watch?v=AbCdEf12345&utm_source=x") == "@actual"
    assert mod._cached_source_author(item, "https://youtu.be/ZyXwVu98765") is None
    metadata.write_text(json.dumps({"webpage_url":"https://youtu.be/AbCdEf12345", "uploader_id":"@actual", "padding":"x" * (513 * 1024)}))
    assert mod._cached_source_author(item, "https://youtu.be/AbCdEf12345") is None
    metadata.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"webpage_url":"https://youtu.be/AbCdEf12345", "uploader_id":"@wrong"}))
    metadata.symlink_to(outside)
    assert mod._cached_source_author(item, "https://youtu.be/AbCdEf12345") is None
    metadata.unlink()
    cache.rmdir()
    cache.symlink_to(tmp_path, target_is_directory=True)
    assert mod._cached_source_author(item, "https://youtu.be/AbCdEf12345") is None
    cache.unlink()
    cache.parent.rmdir()
    cache.parent.symlink_to(tmp_path, target_is_directory=True)
    assert mod._cached_source_author(item, "https://youtu.be/AbCdEf12345") is None


def test_import_keyword_fields_include_retained_knowledge_and_creator_claims():
    spec = importlib.util.spec_from_file_location("media_scout_import_for_test", MODULE.with_name("import_v1.py"))
    assert spec and spec.loader
    importer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(importer)
    text = importer._keywords({"retained_knowledge":["fact alpha"], "creator_claims":["claim beta"]})
    assert "fact alpha" in text and "claim beta" in text
