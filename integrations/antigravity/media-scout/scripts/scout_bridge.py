#!/usr/bin/env python3
"""Read-only, network-free Antigravity CLI bridge for Media Scout.

Wraps the deterministic stdlib modules under ``plugins/media-scout/``:
- ``sources.py`` (URL identity parsing without fetching)
- ``policy.py`` (v1 behavior-policy validation; auto-routing stays disabled)
- ``context_inventory.py`` (owner-scoped lookup over an explicit snapshot file)

Guarantees: no network access, no subprocesses, no file writes, no Discord or
Telegram access, no cookie/session reads, and no live Hermes config reads.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import time
from typing import Any

BRIDGE_VERSION = "0.1.0"
MAX_POLICY_BYTES = 16 * 1024
MAX_SNAPSHOT_BYTES = 256 * 1024


class BridgeError(Exception):
    """Fail-closed error carrying a structured status reason."""

    def __init__(self, reason: str, status: str = "blocked") -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def _resolve_repo_root() -> Path:
    configured = os.environ.get("MEDIA_SCOUT_REPO_ROOT", "").strip()
    if configured:
        candidate = Path(configured).expanduser().resolve()
    else:
        # Layout inside repo: integrations/antigravity/media-scout/scripts/scout_bridge.py
        candidate = Path(__file__).resolve().parents[4]
    plugin_dir = candidate / "plugins" / "media-scout"
    required = ("sources.py", "policy.py", "context_inventory.py")
    if not all((plugin_dir / name).is_file() for name in required):
        raise BridgeError("media_scout_repo_root_not_found")
    return candidate


def _load_plugin_module(repo_root: Path, filename: str, module_name: str) -> Any:
    path = repo_root / "plugins" / "media-scout" / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise BridgeError(f"cannot_load_{filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _read_regular_file(path_str: str, max_bytes: int) -> bytes:
    path = Path(path_str)
    if path.is_symlink():
        raise BridgeError("symlink_input_refused")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise BridgeError("input_file_unavailable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BridgeError("non_regular_input_refused")
        if info.st_size > max_bytes:
            raise BridgeError("input_file_too_large")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise BridgeError("input_file_too_large")
    return data


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True))
    return code


def cmd_status(repo_root: Path) -> int:
    policy = _load_plugin_module(repo_root, "policy.py", "_ms_agy_policy")
    return _emit(
        {
            "status": "ok",
            "bridge_version": BRIDGE_VERSION,
            "mode": "isolated_read_only",
            "auto_routing_enabled": False,
            "local_classifier_qualified": False,
            "unqualified_reason": policy.UNQUALIFIED_CLASSIFIER,
            "discord_access": False,
            "telegram_access": False,
            "cookie_access": False,
            "network_access": False,
            "hermes_config_access": False,
            "policy_scopes": sorted(policy.SCOPES),
            "policy_outcomes": sorted(policy.OUTCOMES),
            "repo_issue_modes": list(policy.REPO_ISSUE_MODES),
            "max_local_assessments_per_day": policy.MAX_LOCAL_ASSESSMENTS_PER_DAY,
            "open_gates": ["#21", "#23", "#24"],
        }
    )


def cmd_parse_url(repo_root: Path, url: str) -> int:
    sources = _load_plugin_module(repo_root, "sources.py", "_ms_agy_sources")
    parsed = sources.parse_source_url(url) or sources.parse_web_identity(url)
    if parsed is None:
        return _emit(
            {
                "status": "unsupported",
                "reason": "url_not_admitted_by_offline_parser",
                "network_access": False,
            },
            code=1,
        )
    return _emit(
        {
            "status": "ok",
            "network_access": False,
            "source": asdict(parsed),
        }
    )


def cmd_validate_policy(repo_root: Path, raw_arg: str) -> int:
    policy = _load_plugin_module(repo_root, "policy.py", "_ms_agy_policy")
    raw_text = sys.stdin.read(MAX_POLICY_BYTES + 1) if raw_arg == "-" else raw_arg
    if len(raw_text.encode("utf-8")) > MAX_POLICY_BYTES:
        raise BridgeError("policy_input_too_large")
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise BridgeError("invalid_policy_json") from exc
    try:
        compiled = policy.snapshot(parsed)
    except ValueError as exc:
        raise BridgeError(str(exc)) from exc
    return _emit(
        {
            "status": "ok",
            "auto_routing_enabled": False,
            "executed": False,
            "local_classifier_qualified": False,
            "policy": compiled,
        }
    )


def cmd_lookup_inventory(
    repo_root: Path,
    snapshot_path: str,
    owner: str,
    scope: str,
    query: str,
    now: int | None,
) -> int:
    inventory = _load_plugin_module(repo_root, "context_inventory.py", "_ms_agy_inventory")
    raw_bytes = _read_regular_file(snapshot_path, MAX_SNAPSHOT_BYTES)
    try:
        snapshot = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BridgeError("invalid_snapshot_json") from exc
    ts = int(time.time()) if now is None else now
    result = inventory.lookup(
        snapshot,
        owner_id=owner,
        enabled_scopes=[scope],
        scope=scope,
        query=query,
        now=ts,
    )
    ok = result.get("status") in {"found", "not_found"}
    return _emit(
        {
            "network_access": False,
            "hermes_config_access": False,
            "lookup": result,
        },
        code=0 if ok else 1,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scout_bridge.py",
        description="Read-only, network-free Antigravity bridge for Media Scout.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show isolation flags and policy constants.")

    p_url = sub.add_parser("parse-url", help="Parse a URL without fetching it.")
    p_url.add_argument("url", help="Candidate public URL to normalize offline.")

    p_pol = sub.add_parser("validate-policy", help="Validate a v1 behavior_policy JSON.")
    p_pol.add_argument("policy_json", help="Inline JSON string or '-' to read stdin.")

    p_inv = sub.add_parser("lookup-inventory", help="Query an explicit JSON snapshot file.")
    p_inv.add_argument("--snapshot", required=True, help="Path to a non-symlink snapshot JSON.")
    p_inv.add_argument("--owner", required=True, help="Expected owner_id matching the snapshot.")
    p_inv.add_argument("--scope", required=True, help="Single scope to enable for this lookup.")
    p_inv.add_argument("--query", required=True, help="Exact entry id, label, or alias.")
    p_inv.add_argument("--now", type=int, default=None, help="Optional Unix timestamp for deterministic checks.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        repo_root = _resolve_repo_root()
        if args.command == "status":
            return cmd_status(repo_root)
        if args.command == "parse-url":
            return cmd_parse_url(repo_root, args.url)
        if args.command == "validate-policy":
            return cmd_validate_policy(repo_root, args.policy_json)
        if args.command == "lookup-inventory":
            return cmd_lookup_inventory(
                repo_root,
                args.snapshot,
                args.owner,
                args.scope,
                args.query,
                args.now,
            )
        raise BridgeError("unknown_command")
    except BridgeError as exc:
        return _emit({"status": exc.status, "reason": exc.reason}, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
