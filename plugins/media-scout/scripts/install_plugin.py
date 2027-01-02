#!/usr/bin/env python3
"""Cross-harness installer for the unified plugins/media-scout/ directory.

Copies the same plugin directory into Antigravity, Hermes Agent, Claude Code,
or Codex without requiring a second repo. Preserves an existing ``.venv`` and a
local Antigravity ``plugin.json`` enabled flag when updating an installed copy.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

TARGETS = ("antigravity", "hermes", "claude", "codex")
_IGNORE_NAMES = {"__pycache__", ".venv", ".pytest_cache", "runtime"}


def default_destination(target: str, home: Path | None = None) -> Path:
    root = Path.home() if home is None else home
    mapping = {
        "antigravity": root / ".gemini" / "config" / "plugins" / "media-scout",
        "hermes": root / ".hermes" / "plugins" / "media-scout",
        "claude": root / ".claude" / "plugins" / "media-scout",
        "codex": root / ".codex" / "plugins" / "media-scout",
    }
    if target not in mapping:
        raise ValueError(f"unsupported_target:{target}")
    return mapping[target]


def install_plugin(
    target: str,
    *,
    source: Path | None = None,
    dest: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    src = Path(__file__).resolve().parents[1] if source is None else source.resolve()
    dst = default_destination(target) if dest is None else dest.expanduser().resolve()
    if not (src / "sources.py").is_file() or not (src / "plugin.json").is_file():
        raise ValueError("invalid_plugin_source_directory")
    if dst == src or src in dst.parents:
        raise ValueError("destination_inside_source")

    preserve_disabled: bool | None = None
    existing_manifest = dst / "plugin.json"
    if existing_manifest.is_file() and not existing_manifest.is_symlink():
        try:
            old_data = json.loads(existing_manifest.read_text(encoding="utf-8"))
            if isinstance(old_data, dict) and type(old_data.get("disabled")) is bool:
                preserve_disabled = old_data["disabled"]
        except (OSError, ValueError):
            preserve_disabled = None

    files_to_copy: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORE_NAMES]
        base = Path(dirpath)
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")):
                continue
            candidate = base / fname
            if candidate.is_symlink():
                raise ValueError("symlink_source_refused")
            files_to_copy.append(candidate)

    if dry_run:
        return {
            "status": "dry_run",
            "target": target,
            "source": str(src),
            "dest": str(dst),
            "file_count": len(files_to_copy),
            "preserve_disabled": preserve_disabled,
        }

    dst.mkdir(parents=True, exist_ok=True)
    for src_file in files_to_copy:
        rel = src_file.relative_to(src)
        out_file = dst / rel
        out_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, out_file)

    if preserve_disabled is not None:
        manifest_path = dst / "plugin.json"
        new_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if new_data.get("disabled") != preserve_disabled:
            new_data["disabled"] = preserve_disabled
            manifest_path.write_text(json.dumps(new_data, indent=2) + "\n", encoding="utf-8")

    return {
        "status": "ok",
        "target": target,
        "source": str(src),
        "dest": str(dst),
        "file_count": len(files_to_copy),
        "preserved_venv": (dst / ".venv").is_dir(),
        "disabled": preserve_disabled if preserve_disabled is not None else True,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_plugin.py",
        description="Install the unified Media Scout plugin into a coding agent harness.",
    )
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--dest", default="", help="Override default destination directory.")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        dest_path = Path(args.dest) if args.dest else None
        result = install_plugin(args.target, dest=dest_path, dry_run=args.dry_run)
        print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True))
        return 0
    except ValueError as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
