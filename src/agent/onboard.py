#!/usr/bin/env python3
"""
onboard.py - Interactive Agent Onboarding Wizard for PiX OS (WO-DISTRO-AGENT-ONBOARD-007).

Provides:
  1. Harness Detection: Auto-discovers installed agent CLIs (Claude, Codex, Agy, OpenCode, Pi).
  2. Credential Harvest & Configuration: Scans existing env/config files, offering 1-click import into `pix`.
  3. Token-Shield Ceiling Calibration: Prompts for daily budget ($1, $5, $25, Uncapped) with dual-threshold gating.
  4. Local Ollama & Zero-Spend Mock Fallback: Validates local Ollama or configures offline testing.
  5. Universal MCP Sync Integration: Registers native PiX OS MCP servers into all discovered harnesses.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SRC_DIR = Path(__file__).resolve().parent.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from common.paths import find_pixos_root, PIXOS_ROOT, PIXOS_USER_DIR
except ImportError:
    PIXOS_ROOT = Path(__file__).resolve().parents[3]
    PIXOS_USER_DIR = Path.home() / ".pixos"

from agent.mcp_sync import sync_mcp_servers, get_mcp_status

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RED = "\033[31m"
GRAY = "\033[90m"
RESET = "\033[0m"

SUPPORTED_HARNESSES = [
    {"id": "claude", "name": "Claude Code / Desktop", "bins": ["claude", "claude-code"], "provider": "anthropic"},
    {"id": "agy", "name": "Antigravity CLI (agy)", "bins": ["agy", "antigravity"], "provider": "gemini"},
    {"id": "codex", "name": "Codex CLI", "bins": ["codex"], "provider": "openai"},
    {"id": "opencode", "name": "OpenCode", "bins": ["opencode"], "provider": "openrouter"},
    {"id": "pi", "name": "Pi CLI", "bins": ["pi"], "provider": "anthropic"},
    {"id": "grok", "name": "Grok CLI", "bins": ["grok"], "provider": "xai"},
]

STANDARD_CEILINGS = {
    "1": {"label": "Conservative", "usd": 1.00, "desc": "Great for testing and light scripting ($1.00 / day)"},
    "2": {"label": "Standard (Recommended)", "usd": 5.00, "desc": "Solid balance for daily pair programming ($5.00 / day)"},
    "3": {"label": "Heavy Power", "usd": 25.00, "desc": "Full-day autonomous refactoring & multi-agent fleets ($25.00 / day)"},
    "4": {"label": "Uncapped", "usd": 0.00, "desc": "No automated budget cutoff (manual monitoring)"},
}


def probe_agent_harnesses() -> List[Dict[str, Any]]:
    """Scan PATH and standard locations for installed agent CLIs."""
    found = []
    for h in SUPPORTED_HARNESSES:
        resolved_bin = None
        for b in h["bins"]:
            w = shutil.which(b)
            if w:
                resolved_bin = w
                break
            # Check user local bin
            local_cand = Path.home() / ".local" / "bin" / b
            if local_cand.is_file() and os.access(local_cand, os.X_OK):
                resolved_bin = str(local_cand)
                break

        found.append({
            "id": h["id"],
            "name": h["name"],
            "installed": resolved_bin is not None,
            "binary": resolved_bin,
            "default_provider": h["provider"],
        })
    return found


def probe_existing_credentials() -> Dict[str, Any]:
    """Inspect environment variables and config files for existing agent keys."""
    creds: Dict[str, Any] = {}

    # 1. Environment variables
    env_map = {
        "anthropic": ["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"],
        "openai": ["OPENAI_API_KEY"],
        "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "openrouter": ["OPENROUTER_API_KEY"],
        "xai": ["XAI_API_KEY"],
    }
    for prov, env_vars in env_map.items():
        for ev in env_vars:
            val = os.environ.get(ev)
            if val and len(val.strip()) > 8:
                creds[prov] = {
                    "source": f"env:${ev}",
                    "key_masked": val[:4] + "..." + val[-4:],
                    "key_raw": val.strip(),
                }
                break

    # 2. Check ~/.claude.json
    claude_json = Path.home() / ".claude.json"
    if "anthropic" not in creds and claude_json.is_file():
        try:
            data = json.loads(claude_json.read_text(encoding="utf-8"))
            k = data.get("apiKey") or data.get("anthropic_api_key")
            if k and len(k) > 8:
                creds["anthropic"] = {
                    "source": "file:~/.claude.json",
                    "key_masked": k[:4] + "..." + k[-4:],
                    "key_raw": k.strip(),
                }
        except Exception:
            pass

    # 3. Check existing pix store
    pix_keys = Path.home() / ".config" / "pix" / "keys.json"
    if pix_keys.is_file():
        try:
            data = json.loads(pix_keys.read_text(encoding="utf-8"))
            accounts = data.get("accounts", {})
            for acct, provs in accounts.items():
                if isinstance(provs, dict):
                    for pr, info in provs.items():
                        if pr not in creds:
                            creds[pr] = {
                                "source": f"pix:{acct}",
                                "key_masked": "(Stored in pix)",
                                "key_raw": None,
                            }
        except Exception:
            pass

    return creds


def probe_ollama(endpoint: str = "http://localhost:11434") -> Dict[str, Any]:
    """Check if local Ollama runtime is reachable and list models."""
    try:
        req = urllib.request.Request(f"{endpoint.rstrip('/')}/api/tags", headers={"User-Agent": "PiX-OS-Onboard"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                models = [m.get("name") for m in data.get("models", []) if m.get("name")]
                return {"running": True, "endpoint": endpoint, "models": models}
    except Exception:
        pass
    return {"running": False, "endpoint": endpoint, "models": []}


def save_token_shield_ceiling(ceiling_usd: float) -> Path:
    """Save calibrated Token-Shield ceiling to user configuration (~/.pixos/config.toml & shield.json)."""
    user_dir = PIXOS_USER_DIR
    user_dir.mkdir(parents=True, exist_ok=True)

    # 1. Update ~/.pixos/config.toml
    cfg_toml = user_dir / "config.toml"
    lines = []
    has_shield_section = False
    if cfg_toml.is_file():
        try:
            content = cfg_toml.read_text(encoding="utf-8")
            for line in content.splitlines():
                if line.strip().startswith("[shield]"):
                    has_shield_section = True
                    lines.append(line)
                    continue
                if has_shield_section and line.strip().startswith("daily_ceiling"):
                    lines.append(f'daily_ceiling_usd = {ceiling_usd:.2f}')
                    continue
                if has_shield_section and line.strip().startswith("["):
                    has_shield_section = False
                lines.append(line)
        except Exception:
            lines = []

    if not lines or "daily_ceiling_usd" not in "\n".join(lines):
        lines.append("")
        lines.append("[shield]")
        lines.append(f"daily_ceiling_usd = {ceiling_usd:.2f}")
        lines.append("risk_gating_threshold = 0.40")
        lines.append("auto_pause_on_breach = true")

    cfg_toml.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")

    # 2. Update ~/.config/pixos/shield.json
    cfg_json_dir = Path.home() / ".config" / "pixos"
    cfg_json_dir.mkdir(parents=True, exist_ok=True)
    shield_json = cfg_json_dir / "shield.json"
    shield_data = {
        "daily_ceiling_usd": ceiling_usd,
        "risk_gating_threshold": 0.40,
        "auto_pause_on_breach": True,
        "updated_at": "2026-11-06T11:00:00Z",
    }
    shield_json.write_text(json.dumps(shield_data, indent=2) + "\n", encoding="utf-8")

    return cfg_toml


def import_key_into_pix(account: str, provider: str, key_str: str) -> bool:
    """Store an API key into pix credential store."""
    pix_bin = shutil.which("pix") or str(PIXOS_ROOT / "cli" / "bin" / "pix")
    if not os.path.exists(pix_bin):
        # Fallback direct file write to ~/.config/pix/keys.json
        pix_dir = Path.home() / ".config" / "pix"
        pix_dir.mkdir(parents=True, exist_ok=True)
        keys_file = pix_dir / "keys.json"
        data: Dict[str, Any] = {"accounts": {}, "current": {}}
        if keys_file.is_file():
            try:
                data = json.loads(keys_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        if "accounts" not in data:
            data["accounts"] = {}
        if account not in data["accounts"]:
            data["accounts"][account] = {}
        data["accounts"][account][provider] = {
            "type": "api_key",
            "key": key_str,
            "created_at": "2026-11-06T11:00:00Z",
        }
        if "current" not in data:
            data["current"] = {}
        data["current"][provider] = account
        keys_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return True

    try:
        proc = subprocess.Popen(
            [pix_bin, "add", account, provider],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        stdout, stderr = proc.communicate(input=key_str + "\n", timeout=5)
        return proc.returncode == 0
    except Exception:
        return False


def run_onboard(
    interactive: bool = True,
    auto_harvest: bool = True,
    spend_ceiling: Optional[str] = None,
    provider: Optional[str] = None,
    key: Optional[str] = None,
) -> int:
    """Execute complete PiX OS Agent Onboarding Wizard."""
    print(f"\n{BOLD}{CYAN}╔═══════════════════════════════════════════════════════════════════╗{RESET}")
    print(f"{BOLD}{CYAN}║            PiX OS Agent Ecosystem Onboarding Wizard              ║{RESET}")
    print(f"{BOLD}{CYAN}╚═══════════════════════════════════════════════════════════════════╝{RESET}\n")

    # --- Phase 1: Harness Discovery ---
    print(f"{BOLD}Step 1: Probing Installed AI Agent Harnesses...{RESET}")
    harnesses = probe_agent_harnesses()
    installed_count = sum(1 for h in harnesses if h["installed"])
    for h in harnesses:
        status_sym = f"{GREEN}✓ Found{RESET}" if h["installed"] else f"{GRAY}• Not installed{RESET}"
        bin_info = f" ({h['binary']})" if h["installed"] else ""
        print(f"  {status_sym:<22} {BOLD}{h['name']:<24}{RESET}{bin_info}")

    print(f"\n  Discovered {BOLD}{installed_count}{RESET} active agent harness(es).\n")

    # --- Phase 2: Credential Harvest & Configuration ---
    print(f"{BOLD}Step 2: Configuring Agent Authentication & Credential Store...{RESET}")
    creds = probe_existing_credentials()
    imported_keys = 0

    if auto_harvest and creds:
        print(f"  {CYAN}Discovered existing credentials on your system:{RESET}")
        for pr, info in creds.items():
            print(f"    • {BOLD}{pr:<12}{RESET}: {info['key_masked']} from {info['source']}")
            if info.get("key_raw"):
                ok = import_key_into_pix("default", pr, info["key_raw"])
                if ok:
                    imported_keys += 1
                    print(f"      {GREEN}✓ Imported into pix store (account: default, provider: {pr}){RESET}")

    if provider and key:
        ok = import_key_into_pix("default", provider, key)
        if ok:
            imported_keys += 1
            print(f"  {GREEN}✓ Saved provided key for {provider} into pix.{RESET}")

    # Check for local Ollama fallback if zero commercial keys found
    ollama = probe_ollama()
    if ollama["running"]:
        print(f"  {GREEN}✓ Local Ollama detected at {ollama['endpoint']}{RESET}")
        if ollama["models"]:
            print(f"    Available models: {', '.join(ollama['models'])}")
        # Save ollama as local provider
        import_key_into_pix("default", "ollama", "ollama-local-token")
    elif not creds and not key:
        print(f"  {YELLOW}Notice: No commercial API keys or Ollama found.{RESET}")
        print(f"  {DIM}PiX OS will configure an offline mock test engine so you can explore tools for free.{RESET}")
        import_key_into_pix("default", "mock", "pixos-mock-zero-spend")

    print()

    # --- Phase 3: Token-Shield Daily Budget Calibration ---
    print(f"{BOLD}Step 3: Calibrating Token-Shield Spend Ceiling...{RESET}")
    selected_ceiling = 5.00  # Default to Standard ($5.00)

    if spend_ceiling:
        if spend_ceiling in STANDARD_CEILINGS:
            selected_ceiling = STANDARD_CEILINGS[spend_ceiling]["usd"]
        else:
            try:
                selected_ceiling = float(spend_ceiling)
            except ValueError:
                selected_ceiling = 5.00
    elif interactive and sys.stdin.isatty():
        print(f"  Configure your daily Token-Shield spend ceiling to prevent runaway agent loops:\n")
        for k, v in STANDARD_CEILINGS.items():
            print(f"    [{BOLD}{k}{RESET}] {v['label']:<24} {DIM}{v['desc']}{RESET}")
        print()
        try:
            choice = input(f"  Select budget ceiling [1-4] (default: 2): ").strip() or "2"
            if choice in STANDARD_CEILINGS:
                selected_ceiling = STANDARD_CEILINGS[choice]["usd"]
            else:
                try:
                    selected_ceiling = float(choice)
                except ValueError:
                    selected_ceiling = 5.00
        except (KeyboardInterrupt, EOFError):
            print("\nUsing standard $5.00 ceiling.")
            selected_ceiling = 5.00

    cfg_path = save_token_shield_ceiling(selected_ceiling)
    ceiling_str = f"${selected_ceiling:.2f} / day" if selected_ceiling > 0 else "Uncapped"
    print(f"  {GREEN}✓ Token-Shield daily ceiling set to {BOLD}{ceiling_str}{RESET} (saved to {cfg_path})")
    print(f"  {DIM}Dual-threshold active: Warn at 90%, Pause autonomous loops at 100%.{RESET}\n")

    # --- Phase 4: Universal MCP Sync ---
    print(f"{BOLD}Step 4: Synchronizing Model Context Protocol (MCP) Tools...{RESET}")
    sync_report = sync_mcp_servers(dry_run=False)
    for u in sync_report["updated"]:
        print(f"  {GREEN}✓ Injected PiX OS MCP servers into {u['name']}{RESET}")
    for c in sync_report["created"]:
        print(f"  {GREEN}✓ Created MCP configuration for {c['name']}{RESET}")
    for err in sync_report["errors"]:
        print(f"  {RED}✗ Failed to update {err['name']}: {err['error']}{RESET}")

    print(f"\n{BOLD}{GREEN}✓ Agent Onboarding Complete!{RESET}")
    print(f"  Run '{CYAN}pixos runs{RESET}' to inspect active sessions, or '{CYAN}pixos spend{RESET}' to track token usage.\n")
    return 0
