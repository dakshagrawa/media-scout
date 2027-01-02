#!/usr/bin/env python3
"""Agent-agnostic routing core and safe CLI dispatcher for Media Scout.

Stores non-secret routing settings in a local mode-0600 JSON file so users can
switch which coding agent (Antigravity, Hermes Agent, Claude Code, Codex, or a
custom argv-only CLI) handles incoming Media Scout submissions from Discord,
Telegram, Slack, Microsoft Teams, Google Chat, WhatsApp, or generic webhooks.

Secrets (bot tokens, signing secrets, CSRF tokens, cookies) are strictly
refused inside the routing JSON file; they belong only in environment variables
and are stripped before invoking child agent processes.

Automatic routing stays disabled until open gates #21, #23, and #24 pass.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, Mapping
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlsplit

ROUTER_VERSION = "0.1.0"
CONFIG_VERSION = 1
MAX_CONFIG_BYTES = 64 * 1024
MAX_REPLY_CHARS = 1900
DEFAULT_TIMEOUT_S = 180

ALLOWED_AGENTS = (
    "agy_cli",
    "conversation_service",
    "hermes_cli",
    "claude_cli",
    "codex_cli",
    "generic_cli",
    "dry_run",
)
SUPPORTED_PLATFORMS = (
    "discord",
    "telegram",
    "slack",
    "teams",
    "google_chat",
    "whatsapp",
    "webhook",
)
DEFAULT_MODELS: dict[str, str] = {
    "agy_cli": "gemini-helium-low",
    "conversation_service": "gemini-helium-low",
    "hermes_cli": "",
    "claude_cli": "",
    "codex_cli": "",
    "generic_cli": "",
    "dry_run": "gemini-helium-low",
}
OPEN_GATES = ("#21", "#23", "#24")

_TOP_LEVEL_KEYS = {"version", "default_agent", "policy", "agents", "platforms"}
_POLICY_KEYS = {"auto_routing_enabled", "open_gates"}
_AGENT_KEYS = {"model", "bin", "agent", "project", "workdir", "timeout_s", "argv"}
_PLATFORM_KEYS = {
    "enabled",
    "owner_ids",
    "workspace_ids",
    "channel_ids",
    "thread_id",
    "target_agent",
    "reply_in_chat",
    "allow_web_links",
}
_FORBIDDEN_KEY_SUBSTRINGS = ("token", "secret", "password", "cookie", "api_key", "apikey")
_SECRET_ENV_SUBSTRINGS = (
    "BOT_TOKEN",
    "DISCORD_TOKEN",
    "TELEGRAM_TOKEN",
    "SLACK_TOKEN",
    "SLACK_SIGNING",
    "SIGNING_SECRET",
    "WHATSAPP_TOKEN",
    "WHATSAPP_ACCESS",
    "TEAMS_APP_PASSWORD",
    "WEBHOOK_SECRET",
    "CSRF_TOKEN",
    "API_KEY",
    "AUTH_TOKEN",
    "ACCESS_TOKEN",
    "SECRET_KEY",
    "CLIENT_SECRET",
    "PRIVATE_KEY",
    "SESSION_COOKIE",
    "GITHUB_TOKEN",
    "GH_TOKEN",
)
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_SHELL_BINARIES = {"sh", "bash", "zsh", "dash", "ksh", "fish", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh"}


class RouterError(Exception):
    """Fail-closed routing configuration or dispatch error."""


def default_routing_config() -> dict[str, Any]:
    """Return a clean, secret-free v1 routing config with all platforms off."""
    return {
        "version": CONFIG_VERSION,
        "default_agent": "agy_cli",
        "policy": {
            "auto_routing_enabled": False,
            "open_gates": list(OPEN_GATES),
        },
        "agents": {
            "agy_cli": {
                "model": "gemini-helium-low",
                "bin": "",
                "agent": "media-scout",
                "project": "",
                "workdir": "",
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            "conversation_service": {
                "model": "gemini-helium-low",
                "agent": "media-scout",
                "project": "",
                "timeout_s": 30,
            },
            "hermes_cli": {
                "model": "",
                "bin": "",
                "workdir": "",
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            "claude_cli": {
                "model": "",
                "bin": "",
                "workdir": "",
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            "codex_cli": {
                "model": "",
                "bin": "",
                "workdir": "",
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            "generic_cli": {
                "argv": [],
                "workdir": "",
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            "dry_run": {
                "model": "gemini-helium-low",
                "agent": "media-scout",
            },
        },
        "platforms": {
            name: {
                "enabled": False,
                "owner_ids": [],
                "workspace_ids": [],
                "channel_ids": [],
                "thread_id": "",
                "target_agent": "",
                "reply_in_chat": True,
                "allow_web_links": True,
            }
            for name in SUPPORTED_PLATFORMS
        },
    }


def _check_no_forbidden_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if not isinstance(key, str):
                raise RouterError("non_string_config_key")
            lowered = key.lower()
            if any(bad in lowered for bad in _FORBIDDEN_KEY_SUBSTRINGS):
                raise RouterError(f"secret_field_forbidden:{key}")
            _check_no_forbidden_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            _check_no_forbidden_keys(item)


def _clean_str(value: Any, *, field: str, max_len: int = 512, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise RouterError(f"invalid_string:{field}")
    stripped = value.strip()
    if not stripped and not allow_empty:
        raise RouterError(f"empty_string:{field}")
    if len(stripped) > max_len:
        raise RouterError(f"string_too_long:{field}")
    if stripped and not stripped.isprintable():
        raise RouterError(f"non_printable_string:{field}")
    return stripped


def _clean_str_list(value: Any, *, field: str, max_items: int = 64, max_len: int = 256) -> list[str]:
    if not isinstance(value, list) or len(value) > max_items:
        raise RouterError(f"invalid_list:{field}")
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        cleaned = _clean_str(item, field=field, max_len=max_len, allow_empty=False)
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def validate_routing_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize a v1 Media Scout routing config (fail closed)."""
    if not isinstance(raw, dict):
        raise RouterError("invalid_routing_config")
    _check_no_forbidden_keys(raw)
    if not raw.keys() <= _TOP_LEVEL_KEYS:
        raise RouterError("unknown_top_level_key")

    version = raw.get("version")
    if type(version) is not int or version != CONFIG_VERSION:
        raise RouterError("invalid_config_version")

    default_agent = raw.get("default_agent", "agy_cli")
    if not isinstance(default_agent, str) or default_agent not in ALLOWED_AGENTS:
        raise RouterError("invalid_default_agent")

    policy_raw = raw.get("policy", {})
    if not isinstance(policy_raw, dict) or not policy_raw.keys() <= _POLICY_KEYS:
        raise RouterError("invalid_policy_section")
    auto_routing = policy_raw.get("auto_routing_enabled", False)
    if type(auto_routing) is not bool:
        raise RouterError("invalid_auto_routing_flag")
    if auto_routing:
        raise RouterError("auto_routing_blocked_open_gates")

    agents_raw = raw.get("agents", {})
    if not isinstance(agents_raw, dict) or not agents_raw.keys() <= set(ALLOWED_AGENTS):
        raise RouterError("invalid_agents_section")

    platforms_raw = raw.get("platforms", {})
    if not isinstance(platforms_raw, dict) or not platforms_raw.keys() <= set(SUPPORTED_PLATFORMS):
        raise RouterError("invalid_platforms_section")

    normalized = default_routing_config()
    normalized["default_agent"] = default_agent

    for name, entry in agents_raw.items():
        if not isinstance(entry, dict) or not entry.keys() <= _AGENT_KEYS:
            raise RouterError(f"invalid_agent_config:{name}")
        target = deepcopy(normalized["agents"][name])
        if "model" in entry:
            target["model"] = _clean_str(entry["model"], field=f"agents.{name}.model", max_len=128)
        if "bin" in entry and "bin" in target:
            target["bin"] = _clean_str(entry["bin"], field=f"agents.{name}.bin", max_len=512)
        if "agent" in entry and "agent" in target:
            target["agent"] = _clean_str(entry["agent"], field=f"agents.{name}.agent", max_len=128)
        if "project" in entry and "project" in target:
            target["project"] = _clean_str(entry["project"], field=f"agents.{name}.project", max_len=256)
        if "workdir" in entry and "workdir" in target:
            target["workdir"] = _clean_str(entry["workdir"], field=f"agents.{name}.workdir", max_len=512)
        if "timeout_s" in entry and "timeout_s" in target:
            t_val = entry["timeout_s"]
            if type(t_val) is not int or not 10 <= t_val <= 600:
                raise RouterError(f"invalid_timeout:{name}")
            target["timeout_s"] = t_val
        if "argv" in entry:
            if name != "generic_cli":
                raise RouterError(f"argv_only_for_generic_cli:{name}")
            argv = _clean_str_list(entry["argv"], field="agents.generic_cli.argv", max_items=32, max_len=256)
            if argv:
                exe_name = Path(argv[0]).name.lower()
                if exe_name in _SHELL_BINARIES:
                    raise RouterError("shell_invocation_refused")
            target["argv"] = argv
        normalized["agents"][name] = target

    for name, entry in platforms_raw.items():
        if not isinstance(entry, dict) or not entry.keys() <= _PLATFORM_KEYS:
            raise RouterError(f"invalid_platform_config:{name}")
        target = deepcopy(normalized["platforms"][name])
        for bkey in ("enabled", "reply_in_chat", "allow_web_links"):
            if bkey in entry:
                if type(entry[bkey]) is not bool:
                    raise RouterError(f"invalid_bool:{name}.{bkey}")
                target[bkey] = entry[bkey]
        for lkey in ("owner_ids", "workspace_ids", "channel_ids"):
            if lkey in entry:
                target[lkey] = _clean_str_list(entry[lkey], field=f"platforms.{name}.{lkey}")
        if "thread_id" in entry:
            target["thread_id"] = _clean_str(entry["thread_id"], field=f"platforms.{name}.thread_id", max_len=128)
        if "target_agent" in entry:
            t_agent = _clean_str(entry["target_agent"], field=f"platforms.{name}.target_agent", max_len=64)
            if t_agent and t_agent not in ALLOWED_AGENTS:
                raise RouterError(f"invalid_target_agent:{name}")
            target["target_agent"] = t_agent
        normalized["platforms"][name] = target

    return normalized


def _read_regular_json(path: Path, max_bytes: int = MAX_CONFIG_BYTES) -> dict[str, Any]:
    if path.is_symlink():
        raise RouterError("symlink_config_refused")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RouterError("config_file_unavailable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RouterError("non_regular_config_refused")
        if info.st_size > max_bytes:
            raise RouterError("config_file_too_large")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise RouterError("config_file_too_large")
    try:
        decoded = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RouterError("invalid_config_json") from exc
    if not isinstance(decoded, dict):
        raise RouterError("invalid_routing_config")
    return decoded


def load_routing_config(path: str | Path) -> dict[str, Any]:
    """Load and validate a local routing JSON file without following symlinks."""
    return validate_routing_config(_read_regular_json(Path(path)))


def save_routing_config(path: str | Path, config: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically write a local routing JSON file with mode 0600."""
    validated = validate_routing_config(config)
    target = Path(path)
    if target.is_symlink():
        raise RouterError("symlink_config_refused")
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(validated, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")
    if len(payload) > MAX_CONFIG_BYTES:
        raise RouterError("config_file_too_large")
    fd, tmp_name = tempfile.mkstemp(prefix=".routing-", suffix=".tmp", dir=str(target.parent))
    try:
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return validated


def resolve_platform_route(config: dict[str, Any], platform: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Return (target_agent_name, agent_cfg, platform_cfg) for a platform."""
    if platform not in SUPPORTED_PLATFORMS:
        raise RouterError("unsupported_platform")
    plat_cfg = config["platforms"][platform]
    target_agent = plat_cfg.get("target_agent") or config["default_agent"]
    if target_agent not in ALLOWED_AGENTS:
        raise RouterError("invalid_target_agent")
    return target_agent, config["agents"][target_agent], plat_cfg


def sanitized_child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of env with bot tokens, signing secrets, and API keys removed."""
    clean: dict[str, str] = {}
    for key, value in environ.items():
        upper = key.upper()
        if any(token in upper for token in _SECRET_ENV_SUBSTRINGS):
            continue
        clean[key] = value
    return clean


def _validate_loopback_address(address: str) -> str:
    raw = address.strip()
    if not raw or "://" in raw or "/" in raw:
        raise RouterError("invalid_conversation_service_address")
    parsed = urlsplit(f"http://{raw}")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS or parsed.port is None:
        raise RouterError("non_loopback_conversation_service_refused")
    return raw


def _extract_json_text(stdout: str) -> str:
    stripped = (stdout or "").strip()
    if not stripped:
        return ""
    try:
        decoded = json.loads(stripped)
    except ValueError:
        return stripped
    if isinstance(decoded, dict):
        for key in ("response", "result", "text", "output"):
            val = decoded.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return stripped


def detect_environment() -> dict[str, Any]:
    """Report which coding agent CLIs and optional packages are installed locally."""
    return {
        "router_version": ROUTER_VERSION,
        "agents": {
            "agy_cli": bool(shutil.which("agy")),
            "hermes_cli": bool(shutil.which("hermes")),
            "claude_cli": bool(shutil.which("claude")),
            "codex_cli": bool(shutil.which("codex")),
        },
        "optional_packages": {
            "discord_py": importlib.util.find_spec("discord") is not None,
        },
        "default_models": dict(DEFAULT_MODELS),
        "supported_platforms": list(SUPPORTED_PLATFORMS),
        "auto_routing_enabled": False,
        "open_gates": list(OPEN_GATES),
    }


def _run_subprocess(
    argv: list[str],
    *,
    prompt: str | None,
    cwd: str | None,
    env: Mapping[str, str],
    timeout_s: int,
    error_prefix: str,
) -> str:
    try:
        proc = subprocess.run(
            argv,
            input=prompt,
            shell=False,
            cwd=cwd,
            env=sanitized_child_env(env),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RouterError(f"{error_prefix}_timeout") from exc
    if proc.returncode != 0:
        raise RouterError(f"{error_prefix}_failed_exit_{proc.returncode}")
    return (proc.stdout or "").strip()


def _valid_workdir(raw: str) -> str | None:
    if not raw:
        return None
    path = Path(raw)
    return str(path) if path.is_dir() else None


def dispatch_prompt(
    prompt: str,
    *,
    agent: str,
    agent_cfg: Mapping[str, Any] | None = None,
    submission_meta: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Dispatch a prepared prompt to the selected agent backend safely."""
    if agent not in ALLOWED_AGENTS:
        raise RouterError("invalid_agent")
    cfg = dict(agent_cfg or {})
    env = os.environ if environ is None else environ
    model = str(cfg.get("model") or DEFAULT_MODELS.get(agent, "")).strip()
    timeout_raw = cfg.get("timeout_s", DEFAULT_TIMEOUT_S)
    timeout_s = max(10, min(600, timeout_raw if type(timeout_raw) is int else DEFAULT_TIMEOUT_S))
    workdir = _valid_workdir(str(cfg.get("workdir") or "").strip())

    if agent == "dry_run":
        return {
            "status": "dry_run",
            "backend": "dry_run",
            "model": model or "dry-run",
            "agent": str(cfg.get("agent") or "media-scout"),
            "prompt": prompt,
        }

    if agent == "agy_cli":
        agy_bin = str(cfg.get("bin") or "").strip() or shutil.which("agy")
        if not agy_bin:
            raise RouterError("agy_cli_not_found")
        agent_name = str(cfg.get("agent") or "media-scout").strip()
        project = str(cfg.get("project") or "").strip()
        argv = [
            agy_bin,
            "--print",
            prompt,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--model",
            model or "gemini-helium-low",
        ]
        if agent_name:
            argv.extend(["--agent", agent_name])
        if project:
            argv.extend(["--project", project])
        stdout = _run_subprocess(
            argv, prompt=None, cwd=workdir, env=env, timeout_s=timeout_s, error_prefix="agy_cli"
        )
        return {
            "status": "ok",
            "backend": "agy_cli",
            "model": model or "gemini-helium-low",
            "agent": agent_name or "media-scout",
            "summary": _extract_json_text(stdout)[:MAX_REPLY_CHARS],
        }

    if agent == "conversation_service":
        address = _validate_loopback_address(env.get("ANTIGRAVITY_LS_ADDRESS", ""))
        csrf = env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not csrf:
            raise RouterError("missing_antigravity_csrf_token")
        meta = dict(submission_meta or {})
        platform_label = str(meta.get("platform") or "media")
        post_id = str(meta.get("post_id") or "item")
        url = f"http://{address}/product.v1.ConversationService/CreateConversation"
        body_obj: dict[str, Any] = {
            "title": f"Media Scout: {platform_label} {post_id}"[:100],
            "model": model or "gemini-helium-low",
            "tags": ["media-scout", platform_label],
            "prompt": [{"text": prompt}],
        }
        project = str(cfg.get("project") or "").strip()
        if project:
            body_obj["projectId"] = project
        req = urllib_request.Request(
            url,
            data=json.dumps(body_obj).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=min(timeout_s, 30)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib_error.URLError, OSError, ValueError) as exc:
            raise RouterError("conversation_service_request_failed") from exc
        conv_id = ""
        if isinstance(data, dict) and isinstance(data.get("conversation"), dict):
            conv_id = str(data["conversation"].get("id", ""))
        return {
            "status": "ok",
            "backend": "conversation_service",
            "model": model or "gemini-helium-low",
            "agent": str(cfg.get("agent") or "media-scout"),
            "conversation_id": conv_id,
        }

    if agent == "hermes_cli":
        hermes_bin = str(cfg.get("bin") or "").strip() or shutil.which("hermes")
        if not hermes_bin:
            raise RouterError("hermes_cli_not_found")
        argv = [
            hermes_bin,
            "chat",
            "--query-file",
            "-",
            "--oneshot",
            "-Q",
            "--format",
            "text",
        ]
        if model:
            argv.extend(["-m", model])
        if workdir:
            argv.extend(["--in", workdir])
        stdout = _run_subprocess(
            argv, prompt=prompt, cwd=None, env=env, timeout_s=timeout_s, error_prefix="hermes_cli"
        )
        return {
            "status": "ok",
            "backend": "hermes_cli",
            "model": model or "hermes-default",
            "agent": "hermes",
            "summary": stdout[:MAX_REPLY_CHARS],
        }

    if agent == "claude_cli":
        claude_bin = str(cfg.get("bin") or "").strip() or shutil.which("claude")
        if not claude_bin:
            raise RouterError("claude_cli_not_found")
        argv = [claude_bin, "-p", "--output-format", "json"]
        if model:
            argv.extend(["--model", model])
        stdout = _run_subprocess(
            argv, prompt=prompt, cwd=workdir, env=env, timeout_s=timeout_s, error_prefix="claude_cli"
        )
        return {
            "status": "ok",
            "backend": "claude_cli",
            "model": model or "claude-default",
            "agent": "claude",
            "summary": _extract_json_text(stdout)[:MAX_REPLY_CHARS],
        }

    if agent == "codex_cli":
        codex_bin = str(cfg.get("bin") or "").strip() or shutil.which("codex")
        if not codex_bin:
            raise RouterError("codex_cli_not_found")
        argv = [codex_bin, "exec"]
        if model:
            argv.extend(["-m", model])
        if workdir:
            argv.extend(["-C", workdir])
        argv.append("-")
        stdout = _run_subprocess(
            argv, prompt=prompt, cwd=None, env=env, timeout_s=timeout_s, error_prefix="codex_cli"
        )
        return {
            "status": "ok",
            "backend": "codex_cli",
            "model": model or "codex-default",
            "agent": "codex",
            "summary": _extract_json_text(stdout)[:MAX_REPLY_CHARS],
        }

    if agent == "generic_cli":
        raw_argv = cfg.get("argv")
        if not isinstance(raw_argv, list) or not raw_argv or not all(isinstance(a, str) and a for a in raw_argv):
            raise RouterError("generic_cli_argv_required")
        exe_name = Path(raw_argv[0]).name.lower()
        if exe_name in _SHELL_BINARIES:
            raise RouterError("shell_invocation_refused")
        exe_path = raw_argv[0] if os.path.isabs(raw_argv[0]) else shutil.which(raw_argv[0])
        if not exe_path:
            raise RouterError("generic_cli_not_found")
        argv = [exe_path, *raw_argv[1:]]
        stdout = _run_subprocess(
            argv, prompt=prompt, cwd=workdir, env=env, timeout_s=timeout_s, error_prefix="generic_cli"
        )
        return {
            "status": "ok",
            "backend": "generic_cli",
            "model": model or "custom",
            "agent": "generic_cli",
            "summary": _extract_json_text(stdout)[:MAX_REPLY_CHARS],
        }

    raise RouterError("invalid_agent")


def _parse_bool_flag(raw: str) -> bool:
    norm = raw.strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    raise RouterError("invalid_bool_flag")


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True))
    return code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent_router.py",
        description="Agent-agnostic routing config and CLI dispatcher for Media Scout.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("detect", help="List installed coding agent CLIs and packages.")

    p_init = sub.add_parser("init-config", help="Create a default mode-0600 routing JSON file.")
    p_init.add_argument("--path", required=True)
    p_init.add_argument("--force", action="store_true")

    p_show = sub.add_parser("show-config", help="Display a validated routing JSON file.")
    p_show.add_argument("--path", required=True)

    p_val = sub.add_parser("validate-config", help="Validate a routing JSON file.")
    p_val.add_argument("--path", required=True)

    p_set = sub.add_parser("set-route", help="Update default or per-platform routing settings.")
    p_set.add_argument("--path", required=True)
    p_set.add_argument("--default-agent", choices=ALLOWED_AGENTS)
    p_set.add_argument("--platform", choices=SUPPORTED_PLATFORMS)
    p_set.add_argument("--target-agent", choices=("", *ALLOWED_AGENTS))
    p_set.add_argument("--model")
    p_set.add_argument("--enabled", choices=("true", "false"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "detect":
            return _emit({"status": "ok", **detect_environment()})
        if args.command == "init-config":
            target = Path(args.path)
            if target.exists() and not args.force:
                raise RouterError("config_already_exists")
            saved = save_routing_config(target, default_routing_config())
            return _emit({"status": "ok", "path": str(target), "config": saved})
        if args.command == "show-config":
            cfg = load_routing_config(args.path)
            return _emit({"status": "ok", "config": cfg})
        if args.command == "validate-config":
            cfg = load_routing_config(args.path)
            return _emit(
                {
                    "status": "ok",
                    "default_agent": cfg["default_agent"],
                    "auto_routing_enabled": False,
                    "open_gates": list(OPEN_GATES),
                }
            )
        if args.command == "set-route":
            cfg = load_routing_config(args.path)
            if args.default_agent:
                cfg["default_agent"] = args.default_agent
            if args.platform:
                plat = cfg["platforms"][args.platform]
                if args.target_agent is not None:
                    plat["target_agent"] = args.target_agent
                if args.enabled is not None:
                    plat["enabled"] = _parse_bool_flag(args.enabled)
            if args.model is not None:
                target_name = (
                    cfg["platforms"][args.platform]["target_agent"] or cfg["default_agent"]
                    if args.platform
                    else cfg["default_agent"]
                )
                if "model" not in cfg["agents"][target_name]:
                    raise RouterError(f"model_not_supported_for_agent:{target_name}")
                cfg["agents"][target_name]["model"] = args.model.strip()
            saved = save_routing_config(args.path, cfg)
            return _emit({"status": "ok", "config": saved})
        raise RouterError("unknown_command")
    except RouterError as exc:
        return _emit({"status": "blocked", "reason": str(exc)}, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
