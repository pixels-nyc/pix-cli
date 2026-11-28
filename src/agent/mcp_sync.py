#!/usr/bin/env python3
"""
mcp_sync.py - Universal Zero-Config Model Context Protocol (MCP) Synchronizer.
Part of PiX OS (WO-DISTRO-AGENT-ONBOARD-007).

Discovers installed agent harnesses (Claude Desktop, Claude Code, Antigravity,
Codex, OpenCode) and safely merges native PiX OS MCP servers (pixos-agent)
using a non-destructive deep merge with automatic backups.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SRC_DIR = Path(__file__).resolve().parent.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from common.paths import find_pixos_root, PIXOS_ROOT
except ImportError:
    PIXOS_ROOT = Path(__file__).resolve().parents[3]


def get_pixos_mcp_servers() -> Dict[str, Dict[str, Any]]:
    """Generate standardized PiX OS MCP server configurations.

    Only commands that speak MCP JSON-RPC 2.0 over stdio are registered.
    `pixos desktop mcp` / `pixos notes mcp` do not exist (verified: both
    CLIs reject the `mcp` subcommand), so registering them makes harnesses
    fail at startup.
    """
    python_bin = sys.executable or "python3"
    agent_mcp_py = PIXOS_ROOT / "cli" / "src" / "agent" / "agent_mcp.py"
    box_bin = PIXOS_ROOT / "cli" / "bin" / "box"

    servers = {
        "pixos-agent": {
            "command": python_bin,
            "args": [str(agent_mcp_py)],
            "description": "PiX OS Autonomous Agent Orchestration, Hat Personas & Run Telemetry",
        },
        "pixos-box": {
            "command": python_bin,
            "args": [str(box_bin), "mcp"],
            "description": "PiX OS CDP Browser/Site Automation, API Discovery, Extraction & Gemini Driver",
        },
    }
    return servers


def _expand_for_home(raw_path: str, home: Path) -> Path:
    """Expand leading ~/ against the supplied home directory."""
    if raw_path.startswith("~/"):
        return home / raw_path[2:]
    return Path(raw_path)


def discover_harness_mcp_configs(home_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Scan filesystem for known AI agent harness configuration locations."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    results: List[Dict[str, Any]] = []
    seen_paths: set = set()

    def _add_entry(name: str, harness: str, config_path: Path, key: str = "mcpServers", backup: bool = True) -> None:
        resolved = str(config_path)
        if resolved in seen_paths:
            return
        seen_paths.add(resolved)
        results.append({
            "name": name,
            "harness": harness,
            "config_path": config_path,
            "key": key,
            "backup_before_write": backup,
            "exists": config_path.is_file(),
        })

    # 1. Claude Desktop (macOS & Linux)
    claude_paths = [
        home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        home / ".config" / "claude" / "claude_desktop_config.json",
        home / ".config" / "Claude" / "claude_desktop_config.json",
    ]
    for p in claude_paths:
        if p.exists() or p.parent.exists():
            _add_entry("Claude Desktop", "claude", p, "mcpServers")
            break

    # 2. Claude Code CLI
    claude_cli_path = home / ".claude.json"
    if claude_cli_path.is_file() or (home / ".claude").exists():
        _add_entry("Claude Code CLI", "claude-code", claude_cli_path, "mcpServers")

    # 3. Contract v2 harness manifests (agy, muse, claude, pi, codex, opencode, crush)
    try:
        from agent.harnesses.registry import list_harnesses
        for h in list_harnesses():
            cfg = h.get_mcp_sync_config() if hasattr(h, "get_mcp_sync_config") else {}
            raw_path = cfg.get("config_path")
            if not raw_path:
                continue
            target_p = _expand_for_home(raw_path, home)
            if target_p.exists() or target_p.parent.exists() or h.name in ("agy", "muse"):
                _add_entry(
                    h.name,
                    h.name,
                    target_p,
                    cfg.get("merge_key", "mcpServers"),
                    bool(cfg.get("backup_before_write", True)),
                )
    except Exception:
        pass

    # 4. Antigravity / Gemini CLI (fallback if registry unavailable)
    agy_conf_path = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    if agy_conf_path.exists() or (home / ".gemini" / "antigravity-cli").exists():
        _add_entry("Antigravity CLI", "agy", agy_conf_path, "mcpServers")

    # 5. Codex CLI (fallback)
    codex_conf = home / ".codex" / "config.json"
    if codex_conf.exists() or (home / ".codex").exists():
        _add_entry("Codex CLI", "codex", codex_conf, "mcpServers")

    # 6. OpenCode / Pi (fallback)
    opencode_conf = home / ".config" / "opencode" / "mcp.json"
    if opencode_conf.exists() or (home / ".config" / "opencode").exists():
        _add_entry("OpenCode", "opencode", opencode_conf, "mcpServers")

    # 7. Global PiX OS MCP Registry
    pixos_mcp_conf = home / ".config" / "pixos" / "mcp" / "servers.json"
    _add_entry("PiX OS Global Registry", "pixos", pixos_mcp_conf, "mcpServers")

    return results


def sync_mcp_servers(dry_run: bool = False, home_dir: Optional[Path] = None) -> Dict[str, Any]:
    """
    Safely inject PiX OS MCP servers into all discovered harness configs.
    Non-destructively preserves existing tools, creating a .bak snapshot first.
    """
    servers = get_pixos_mcp_servers()
    discovered = discover_harness_mcp_configs(home_dir=home_dir)
    report: Dict[str, Any] = {
        "updated": [],
        "created": [],
        "skipped": [],
        "errors": [],
    }

    for target in discovered:
        cfg_path: Path = target["config_path"]
        harness_name: str = target["name"]
        root_key: str = target.get("key", "mcpServers")

        try:
            current_data: Dict[str, Any] = {}
            if cfg_path.is_file():
                try:
                    current_data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if not isinstance(current_data, dict):
                        current_data = {}
                except Exception:
                    current_data = {}

            # Create backup if file exists and has content
            if cfg_path.is_file() and not dry_run:
                bak_path = cfg_path.with_suffix(cfg_path.suffix + ".bak")
                try:
                    shutil.copy2(cfg_path, bak_path)
                except Exception:
                    pass

            # Deep merge into root_key (e.g., mcpServers)
            if root_key not in current_data or not isinstance(current_data[root_key], dict):
                current_data[root_key] = {}

            for s_name, s_def in servers.items():
                current_data[root_key][s_name] = s_def

            if not dry_run:
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                cfg_path.write_text(json.dumps(current_data, indent=2) + "\n", encoding="utf-8")

            if target["exists"]:
                report["updated"].append({"name": harness_name, "path": str(cfg_path)})
            else:
                report["created"].append({"name": harness_name, "path": str(cfg_path)})

        except Exception as e:
            report["errors"].append({"name": harness_name, "path": str(cfg_path), "error": str(e)})

    return report


def get_mcp_status(home_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Inspect current MCP registration across all harnesses."""
    discovered = discover_harness_mcp_configs(home_dir=home_dir)
    status_list = []
    for d in discovered:
        p: Path = d["config_path"]
        registered_tools = []
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                mcp = data.get("mcpServers", {})
                if isinstance(mcp, dict):
                    registered_tools = [k for k in mcp.keys() if k.startswith("pixos-")]
            except Exception:
                pass

        status_list.append({
            "name": d["name"],
            "harness": d["harness"],
            "path": str(p),
            "configured": len(registered_tools) > 0,
            "pixos_tools": registered_tools,
        })

    return {"harnesses": status_list, "available_servers": list(get_pixos_mcp_servers().keys())}
