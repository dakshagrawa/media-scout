"""Schema, isolation, and CLI contract tests for the Antigravity adapter."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "plugins" / "media-scout"
BRIDGE = PLUGIN_DIR / "scripts" / "scout_bridge.py"
AGY_BUNDLE_PATHS = (
    PLUGIN_DIR / "plugin.json",
    PLUGIN_DIR / "agents" / "media-scout.md",
    PLUGIN_DIR / "rules" / "AGENTS.md",
    PLUGIN_DIR / "skills" / "media-scout-antigravity" / "SKILL.md",
    PLUGIN_DIR / "skills" / "media-evidence-library" / "SKILL.md",
    PLUGIN_DIR / "scripts" / "scout_bridge.py",
    PLUGIN_DIR / "scripts" / "discord_antigravity_bridge.py",
)

ALLOWED_PLUGIN_FIELDS = {
    "name",
    "displayName",
    "version",
    "description",
    "logo",
    "suggestedPrompts",
    "author",
    "homepage",
    "repository",
    "disabled",
}


def _parse_frontmatter(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    match = re.fullmatch(r"---\n(.*?)\n---\n(.+)", text, re.S)
    assert match, f"missing YAML frontmatter in {path}"
    return yaml.safe_load(match.group(1)), match.group(2)


def _run_bridge(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(BRIDGE), *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        check=False,
    )


def test_plugin_manifest_uses_only_supported_agy_fields_and_ships_disabled():
    manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert set(manifest.keys()) <= ALLOWED_PLUGIN_FIELDS
    assert manifest["name"] == "media-scout"
    assert manifest["disabled"] is True
    assert len(manifest["suggestedPrompts"]) == 3
    assert manifest["homepage"].startswith("https://")
    assert manifest["repository"]["url"].startswith("https://")
    assert manifest["author"]["url"].startswith("https://")


def test_agent_skill_and_rules_follow_least_privilege_agy_schemas():
    agent_meta, agent_body = _parse_frontmatter(PLUGIN_DIR / "agents" / "media-scout.md")
    assert agent_meta["name"] == "media-scout"
    assert agent_meta["mainAgent"] is True
    assert agent_meta["subagent"] is True
    assert agent_meta["inheritMcp"] is False
    assert agent_meta["tools"] == [
        "read_file",
        "edit_file",
        "write_file",
        "run_command",
        "manage_task",
        "search_web",
        "send_message",
    ]
    assert "scout_bridge.py" in agent_body
    assert "media-evidence-library" in agent_body
    assert "gemini-helium-low" in agent_body
    assert "#21" in agent_body and "#23" in agent_body and "#24" in agent_body

    skill_meta, skill_body = _parse_frontmatter(
        PLUGIN_DIR / "skills" / "media-scout-antigravity" / "SKILL.md"
    )
    assert skill_meta["name"] == "media-scout-antigravity"
    assert isinstance(skill_meta["description"], str) and skill_meta["description"].strip()
    assert "../../scripts/scout_bridge.py" in skill_body

    rules_text = (PLUGIN_DIR / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert not rules_text.startswith("---")
    assert "disabled" in rules_text.lower()
    assert "cookie" in rules_text.lower()


def test_antigravity_bundle_contains_no_personal_paths_tokens_or_active_mcp():
    assert not (PLUGIN_DIR / "mcp_config.json").exists()
    for path in AGY_BUNDLE_PATHS:
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"/home/|/Users/|[A-Za-z]:\\\\Users\\\\", text), path
        assert not re.search(r"\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)[A-Za-z0-9_-]{12,}", text), path
        assert not re.search(r"\b\d{17,20}\b", text), path


def test_bridge_status_reports_isolated_read_only_defaults():
    proc = _run_bridge("status")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert payload["mode"] == "isolated_read_only"
    assert payload["auto_routing_enabled"] is False
    assert payload["local_classifier_qualified"] is False
    assert payload["unqualified_reason"] == "local_classifier_unqualified"
    assert payload["discord_access"] is False
    assert payload["telegram_access"] is False
    assert payload["cookie_access"] is False
    assert payload["network_access"] is False
    assert payload["hermes_config_access"] is False


def test_bridge_parse_url_uses_offline_sources_parser():
    ok = _run_bridge("parse-url", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert ok.returncode == 0, ok.stderr
    data = json.loads(ok.stdout)
    assert data["network_access"] is False
    assert data["source"]["platform"] == "youtube"
    assert data["source"]["post_id"] == "dQw4w9WgXcQ"

    masto = _run_bridge("parse-url", "https://mastodon.social/@example/1234567890/")
    assert masto.returncode == 0, masto.stderr
    assert json.loads(masto.stdout)["source"]["platform"] == "mastodon"

    bad = _run_bridge("parse-url", "https://user@instagram.com/p/AbC123")
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["status"] == "unsupported"


def test_bridge_validate_policy_keeps_auto_routing_disabled_and_fails_closed():
    valid = json.dumps(
        {
            "version": 1,
            "focus_topics": ["local media"],
            "context_scopes": ["skills"],
            "review_mode": "candidate",
            "local_assessment_daily_limit": 0,
        }
    )
    ok = _run_bridge("validate-policy", "-", stdin_text=valid)
    assert ok.returncode == 0, ok.stderr
    payload = json.loads(ok.stdout)
    assert payload["auto_routing_enabled"] is False
    assert payload["executed"] is False
    assert payload["policy"]["free_only"] is True
    assert payload["policy"]["review_mode"] == "candidate"

    bad = _run_bridge("validate-policy", '{"version":1,"auto_dispatch":true}')
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["status"] == "blocked"


def test_bridge_lookup_inventory_enforces_owner_and_rejects_symlinks(tmp_path: Path):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps(
            {
                "version": 1,
                "owner_id": "owner-fixture",
                "captured_at": 1000,
                "entries": [
                    {
                        "scope": "skills",
                        "id": "media-scout:workflow",
                        "label": "Media Scout Workflow",
                        "aliases": ["workflow"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    found = _run_bridge(
        "lookup-inventory",
        "--snapshot",
        str(snapshot),
        "--owner",
        "owner-fixture",
        "--scope",
        "skills",
        "--query",
        "media-scout:workflow",
        "--now",
        "1010",
    )
    assert found.returncode == 0, found.stderr
    assert json.loads(found.stdout)["lookup"]["status"] == "found"

    denied = _run_bridge(
        "lookup-inventory",
        "--snapshot",
        str(snapshot),
        "--owner",
        "other-owner",
        "--scope",
        "skills",
        "--query",
        "media-scout:workflow",
        "--now",
        "1010",
    )
    assert denied.returncode == 1
    assert json.loads(denied.stdout)["lookup"]["status"] == "forbidden"

    link = tmp_path / "link.json"
    link.symlink_to(snapshot)
    refused = _run_bridge(
        "lookup-inventory",
        "--snapshot",
        str(link),
        "--owner",
        "owner-fixture",
        "--scope",
        "skills",
        "--query",
        "media-scout:workflow",
        "--now",
        "1010",
    )
    assert refused.returncode == 1
    assert json.loads(refused.stdout)["reason"] == "symlink_input_refused"


@pytest.mark.parametrize("bad_env", ["/nonexistent/media-scout-path"])
def test_bridge_fails_closed_on_invalid_repo_root_override(bad_env: str):
    proc = subprocess.run(
        [sys.executable, "-I", str(BRIDGE), "status"],
        env={"MEDIA_SCOUT_REPO_ROOT": bad_env},
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["reason"] == "media_scout_repo_root_not_found"
