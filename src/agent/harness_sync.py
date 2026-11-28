#!/usr/bin/env python3
"""
harness_sync.py — Centralized Control-Plane Sync Engine for PiX OS.

Reconciles skills, MCP servers (via Contract v2 `mcp_sync`), canonical
slash-command tables, and lifecycle hook directories from `$PIXOS_REPO` (defaults to `~/pixos`)
into the target home directory idempotently.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent import mcp_sync
from agent.agent_hooks import LIFECYCLE_EVENTS
from agent.slash_translator import default_slash_commands_path, load_command_matrix


def _resolve_pixos_root(pixos_root: Optional[Path] = None) -> Path:
    if pixos_root is not None:
        return Path(pixos_root)
    candidate = Path(__file__).resolve().parents[3]
    if (candidate / "system" / "configuration" / "harnesses").is_dir():
        return candidate
    return Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos"))


def _resolve_home(home_dir: Optional[Path] = None) -> Path:
    return Path(home_dir) if home_dir is not None else Path.home()


def _reconcile_symlink(src: Path, dst: Path, apply: bool) -> str:
    """Ensure `dst` is a symlink pointing to `src`. Returns 'ok', 'create', or 'update'."""
    if dst.is_symlink():
        try:
            if dst.resolve() == src.resolve():
                return "ok"
        except OSError:
            pass
        if apply:
            dst.unlink()
            dst.symlink_to(src, target_is_directory=src.is_dir())
        return "update"

    if dst.exists():
        # Preserve existing regular files/dirs? Replace only if not a user dir, or report update.
        return "conflict"

    if apply:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src, target_is_directory=src.is_dir())
    return "create"


def _reconcile_skills(root: Path, home: Path, apply: bool) -> Dict[str, Any]:
    src_dir = root / "system" / "configuration" / "skills"
    dst_dir = home / ".agents" / "skills"
    items: List[Dict[str, str]] = []
    drift = 0

    if src_dir.is_dir():
        for entry in sorted(src_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            target = dst_dir / entry.name
            action = _reconcile_symlink(entry, target, apply=apply)
            if action != "ok":
                drift += 1
            items.append({"name": entry.name, "src": str(entry), "dst": str(target), "status": action})

    return {"drift": drift, "items": items, "target_dir": str(dst_dir)}


def _reconcile_mcp(home: Path, apply: bool) -> Dict[str, Any]:
    servers = mcp_sync.get_pixos_mcp_servers()
    discovered = mcp_sync.discover_harness_mcp_configs(home_dir=home)
    items: List[Dict[str, str]] = []
    drift = 0

    for target in discovered:
        cfg_path: Path = target["config_path"]
        root_key: str = target.get("key", "mcpServers")
        backup = bool(target.get("backup_before_write", True))

        current_data: Dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current_data = loaded
            except Exception:
                current_data = {}

        existing_servers = current_data.get(root_key)
        needs_update = not isinstance(existing_servers, dict) or any(
            existing_servers.get(s_name) != s_def for s_name, s_def in servers.items()
        )

        if not needs_update:
            items.append({"harness": target["harness"], "path": str(cfg_path), "status": "ok"})
            continue

        drift += 1
        status = "update" if cfg_path.is_file() else "create"
        if apply:
            if cfg_path.is_file() and backup:
                bak_path = cfg_path.with_suffix(cfg_path.suffix + ".bak")
                try:
                    shutil.copy2(cfg_path, bak_path)
                except Exception:
                    pass
            if not isinstance(current_data.get(root_key), dict):
                current_data[root_key] = {}
            for s_name, s_def in servers.items():
                current_data[root_key][s_name] = s_def
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(current_data, indent=2) + "\n", encoding="utf-8")

        items.append({"harness": target["harness"], "path": str(cfg_path), "status": status})

    return {"drift": drift, "items": items}


def _reconcile_slash_commands(root: Path, home: Path, apply: bool) -> Dict[str, Any]:
    src = root / "system" / "configuration" / "harnesses" / "slash_commands.json"
    if not src.is_file():
        src = default_slash_commands_path()
    dst = home / ".config" / "pixos" / "slash_commands.json"

    matrix = load_command_matrix(src if src.is_file() else None)
    if not src.is_file():
        return {"drift": 0, "status": "fallback", "intents": len(matrix), "path": str(dst)}

    action = _reconcile_symlink(src, dst, apply=apply)
    drift = 0 if action == "ok" else 1
    return {"drift": drift, "status": action, "intents": len(matrix), "src": str(src), "path": str(dst)}


def _reconcile_hooks(root: Path, home: Path, apply: bool) -> Dict[str, Any]:
    hooks_root = home / ".config" / "pixos" / "agent-hooks"
    src_hooks_root = root / "system" / "configuration" / "hooks"
    items: List[Dict[str, str]] = []
    drift = 0

    for event in LIFECYCLE_EVENTS:
        ev_dir = hooks_root / f"{event}.d"
        if not ev_dir.is_dir():
            drift += 1
            if apply:
                ev_dir.mkdir(parents=True, exist_ok=True)
            items.append({"event": event, "path": str(ev_dir), "status": "create"})
        else:
            items.append({"event": event, "path": str(ev_dir), "status": "ok"})

        src_ev_dir = src_hooks_root / f"{event}.d"
        if src_ev_dir.is_dir():
            for script in sorted(src_ev_dir.iterdir()):
                if script.name.startswith("."):
                    continue
                action = _reconcile_symlink(script, ev_dir / script.name, apply=apply)
                if action != "ok":
                    drift += 1
                items.append({"event": event, "script": script.name, "status": action})

    return {"drift": drift, "items": items}


def check_sync(home_dir: Optional[Path] = None, pixos_root: Optional[Path] = None) -> Dict[str, Any]:
    """Inspect control-plane drift across skills, MCP, slash commands, and hooks without mutating disk."""
    root = _resolve_pixos_root(pixos_root)
    home = _resolve_home(home_dir)

    skills = _reconcile_skills(root, home, apply=False)
    mcp = _reconcile_mcp(home, apply=False)
    slash = _reconcile_slash_commands(root, home, apply=False)
    hooks = _reconcile_hooks(root, home, apply=False)

    total_drift = skills["drift"] + mcp["drift"] + slash["drift"] + hooks["drift"]
    return {
        "in_sync": total_drift == 0,
        "drift_count": total_drift,
        "home_dir": str(home),
        "pixos_root": str(root),
        "categories": {
            "skills": skills,
            "mcp": mcp,
            "slash_commands": slash,
            "hooks": hooks,
        },
    }


def apply_sync(
    home_dir: Optional[Path] = None,
    pixos_root: Optional[Path] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Idempotently reconcile skills, MCP, slash commands, and hooks into `home_dir`."""
    if dry_run:
        res = check_sync(home_dir=home_dir, pixos_root=pixos_root)
        res["dry_run"] = True
        return res

    root = _resolve_pixos_root(pixos_root)
    home = _resolve_home(home_dir)

    skills = _reconcile_skills(root, home, apply=True)
    mcp = _reconcile_mcp(home, apply=True)
    slash = _reconcile_slash_commands(root, home, apply=True)
    hooks = _reconcile_hooks(root, home, apply=True)

    changes = skills["drift"] + mcp["drift"] + slash["drift"] + hooks["drift"]
    post_check = check_sync(home_dir=home, pixos_root=root)
    post_check["dry_run"] = False
    post_check["applied_changes"] = changes
    return post_check


def get_drift_summary(home_dir: Optional[Path] = None, pixos_root: Optional[Path] = None) -> Dict[str, Any]:
    """Return compact drift summary suitable for TUI status indicators."""
    report = check_sync(home_dir=home_dir, pixos_root=pixos_root)
    cats = report["categories"]
    return {
        "in_sync": report["in_sync"],
        "drift_count": report["drift_count"],
        "skills_drift": cats["skills"]["drift"],
        "mcp_drift": cats["mcp"]["drift"],
        "slash_drift": cats["slash_commands"]["drift"],
        "hooks_drift": cats["hooks"]["drift"],
    }
