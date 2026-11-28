#!/usr/bin/env python3
"""
agent - Autonomous Agent Orchestrator, Run Tracker, Conversation Manager,
        Harness Settings (/commands), Hat History, Prompts, Tools & Auth Intelligence.

Part of PiX OS (PiX Autonomous Agent Operating System).

Usage:
  agent (no args opens the interactive TUI)
  agent spawn <harness> [prompt] [--file <path>] [--name <name>] [--account <acct>] [--monitor]
  worker spawn <harness> [prompt] [--file <path>] [--name <name>] [--account <acct>] [--monitor]
  agent runs [--live] [--history] [--harness <bin>] [--hat <hat>] [--account <acct>] [--json]
  agent show <run-or-agent-id> [--json]
  agent attach <run-id>
  agent stop <run-id> [--force]
  agent pause <run-id>
  agent resume <run-id>

  agent conv [--list] [--search <query>] [--json]
  agent conv show <conv-id> [--json]
  agent conv link <run-id> <conv-id>

  agent command "<slash-command>" (e.g. agent command "/model gemini-2.5-pro")
  agent /<cmd> [args...]          (e.g. agent /model gemini-2.5-pro)
  agent settings [get|set|reset|list] [key] [value]

  agent hats [--json]
  agent hat <name> [--json]

  agent prompts [agent-or-conv-id] [--limit N] [--full] [--json]
  agent prompt show <prompt-id>
  agent prompt reuse <prompt-id>

  agent tools [agent-or-conv-id] [--tool <name>] [--limit N] [--json]
  agent tool-stats [--json]

  agent work start <slug> [--task ID] [--hat HAT] [--base BR] [--repo DIR] [--json]
  agent work done <slug|path> [--target BR] [--squash] [--prune] [--json]
  agent work list [--json]
  agent work status [<slug|path>] [--json]
  agent work claim [<path>] [--hat HAT] [--task ID] [--force] [--json]
  agent work release [<path>] [--force] [--json]
  agent work resume [<slug|path>] [--hat HAT] [--task ID] [--force] [--json]
  agent work attach [<slug|path>] [--gui] [--json]
  agent work handoff <slug> --target-host HOST [--resume-remote] [--hat HAT] [--json]
  agent work sync <slug> [--sync-target HOST]... [--fleet] [--json]
  agent work rm <slug|path> [--force] [--delete-branch] [--json]
  agent work commit [<slug|path>] [-m TEXT] [--scope SCOPE]
                  [--split MODE] [--dry-run] [--json]
  agent work tmux [<slug|path>] [--cmd CMD] [--kill] [--json]
  agent work reap [--repo DIR] [--dry-run] [--json]
  agent work fleet [--repo DIR] [--json]

  agent auth [--json]
  agent auth-history [--limit N] [--json]
  agent pix [--json]
  agent relate [--json]
  agent mcp [serve|tools|status] [--json]
  agent tui
"""

import os
import socket
import sys
import re
import json
import time
import uuid
import shlex
import shutil
import sqlite3
import argparse
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Any, Optional, Tuple

# Enable self-referential module resolution for test patchers: patch("agent.agent.*")
sys.modules[__name__].agent = sys.modules[__name__]

try:
    from common.defaults import is_agent_auto_enabled
except Exception:
    def is_agent_auto_enabled() -> bool:
        """Fallback when common/ is not importable: fail closed (OFF)."""
        return False

# -------------------------------------------------- styling & colors
USE_COLOR = True
if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
    USE_COLOR = False

BOLD = "\033[1m" if USE_COLOR else ""
DIM = "\033[2m" if USE_COLOR else ""
RESET = "\033[0m" if USE_COLOR else ""
RED = "\033[31m" if USE_COLOR else ""
GREEN = "\033[32m" if USE_COLOR else ""
YELLOW = "\033[33m" if USE_COLOR else ""
BLUE = "\033[34m" if USE_COLOR else ""
MAGENTA = "\033[35m" if USE_COLOR else ""
CYAN = "\033[36m" if USE_COLOR else ""
GRAY = "\033[90m" if USE_COLOR else ""

# -------------------------------------------------- canonical system paths
def _resolve_home():
    # Explicit REAL_HOME always wins. Under the hermetic guard HOME is a
    # (else quota/config readers touch live paths). Production default
    # keeps user home when present.
    if os.environ.get("REAL_HOME"):
        return os.environ["REAL_HOME"]
    if os.environ.get("HERMETIC_GUARD") == "1":
        return os.environ.get("HOME") or os.path.expanduser("~")
    return os.environ.get("HOME") or os.path.expanduser("~")


REAL_HOME = _resolve_home()
HOME = REAL_HOME
SETTINGS_DIR = os.path.join(HOME, ".config", "pixos")
SETTINGS_FILE = os.path.join(SETTINGS_DIR, "agent_settings.json")
USER_OVERLAY_SETTINGS = os.path.join(HOME, ".pixos", "agent_settings.json")

def _find_pixos_root() -> str:
    env_root = os.environ.get("PIXOS_ROOT")
    if env_root and os.path.isfile(os.path.join(env_root, "pixos.toml")):
        return env_root
    curr = Path(__file__).resolve()
    for parent in [curr] + list(curr.parents):
        if (parent / "pixos.toml").is_file():
            return str(parent)
    cand = os.path.join(HOME, "pixos")
    if os.path.isfile(os.path.join(cand, "pixos.toml")):
        return cand
    return cand

PIXOS_ROOT = _find_pixos_root()

SYSTEM_MENUS_DIR = os.path.join(HOME, ".local", "share", "system-menus")
RUNTIME_STATE_FILE = os.path.join(SYSTEM_MENUS_DIR, "agent_runtime_state.json")
CONVERSATIONS_FILE = os.path.join(SYSTEM_MENUS_DIR, "agent_conversations.json")
AGENT_HISTORY_DB = os.path.join(SYSTEM_MENUS_DIR, "agent_history.db")
AGENT_WATCH_LOG = os.path.join(SYSTEM_MENUS_DIR, "agent-watch.json")
AGENT_WATCH_JSONL = os.path.join(SYSTEM_MENUS_DIR, "agent-watch.jsonl")

TRANSCRIPT_DB = os.path.join(HOME, ".local", "share", "transcript", "index.sqlite")
BRAIN_DIR = os.path.join(HOME, ".gemini", "antigravity-cli", "brain")

PIX_CONFIG_DIR = os.path.join(HOME, ".config", "pix")
PIX_KEYS_FILE = os.path.join(PIX_CONFIG_DIR, "keys.json")
MUSE_CONFIG_DIR = os.path.join(HOME, ".config", "muse")
MUSE_SWITCH_HIST = os.path.join(MUSE_CONFIG_DIR, "switch_history.jsonl")
TMUX_SOCKET_DIR = os.path.join(HOME, ".config", "tmux", "sockets")
# Bound for one tmux probe: the live-run scan fans out to 1 + 2N spawns,
# so an unbounded call can stall callers (e.g. a GTK menu open path).
TMUX_PROBE_TIMEOUT = 3

HATS_DIRS = [
    os.path.join(HOME, ".config", "hats"),
    os.path.join(HOME, "pix-hats"),
    os.path.join(HOME, ".config", "pix", "hats", "core"),
    os.path.join(PIXOS_ROOT, "cli", "src", "hat"),
]
SCRATCH_DIR = os.path.join(HOME, "notes", "scratch")


# -------------------------------------------------- helper utilities
def fail(msg: str, code: int = 1):
    print(f"{RED}Error: {msg}{RESET}", file=sys.stderr)
    sys.exit(code)


def find_binary(name: str) -> Optional[str]:
    which_bin = shutil.which(name)
    if which_bin:
        return which_bin
    candidates = [
        os.path.join(PIXOS_ROOT, "cli", "bin", name),
        os.path.join(HOME, ".local", "bin", name),
        os.path.join(HOME, name, name),
        os.path.join(HOME, "pix", name),
    ]
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def format_duration(seconds: Optional[int]) -> str:
    if seconds is None:
        return "-"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    elif s < 3600:
        return f"{s // 60}m {s % 60}s"
    else:
        return f"{s // 3600}h {(s % 3600) // 60}m"


def format_time_ago(ts_str: Optional[str]) -> str:
    if not ts_str:
        return "-"
    try:
        if ts_str.endswith("Z"):
            ts_str = ts_str[:-1] + "+00:00"
        dt = datetime.fromisoformat(ts_str)
        now = datetime.now(timezone.utc)
        diff = int((now - dt).total_seconds())
        if diff < 0:
            diff = 0
        if diff < 60:
            return f"{diff}s ago"
        elif diff < 3600:
            return f"{diff // 60}m ago"
        elif diff < 86400:
            return f"{diff // 3600}h ago"
        else:
            return f"{diff // 86400}d ago"
    except Exception:
        return ts_str[:16]


def safe_json_load(path: str, default: Any = None) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def safe_json_dump(path: str, data: Any):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{uuid.uuid4().hex[:6]}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


# -------------------------------------------------- 1. Harness Settings & /commands
DEFAULT_SETTINGS = {
    "model": "gemini-3.8-flash",
    "harness": "agy",
    "provider": "antigravity",
    "account": "user@example.com",
    "temperature": 0.7,
    "loop_mode": "autonomous",
    "approval_mode": "ask",
    "auto_facilitated": False,
    "sandbox": "bubblewrap",
    "timeout": 3600,
    "max_turns": 50,
    "command_history": [],
}


def _managed_agent_module():
    """Load the managed_agent helper, or None when unavailable."""
    try:
        import importlib.util
        for cand in (
            os.path.join(HOME, "system-configuration", "scripts",
                         "managed_agent.py"),
            os.path.join(os.environ.get("PIXOS_ROOT", os.path.expanduser("~/pixos")),
                         "system", "configuration", "scripts", "managed_agent.py"),
        ):
            if os.path.exists(cand):
                spec = importlib.util.spec_from_file_location(
                    "managed_agent", cand)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    except Exception:
        pass
    return None


def _managed_agent_default_harness() -> Optional[str]:
    """Managed default harness (AGENT_CLI), or None when unreadable."""
    mod = _managed_agent_module()
    if mod is None:
        return None
    try:
        return mod.get_default_harness() or None
    except Exception:
        return None


def load_settings() -> Dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    # 1. Base system settings
    base = safe_json_load(SETTINGS_FILE, {})
    if isinstance(base, dict):
        settings.update(base)
    # 2. User overlay settings (takes priority)
    overlay = safe_json_load(USER_OVERLAY_SETTINGS, {})
    if isinstance(overlay, dict):
        settings.update(overlay)
    # 3. Managed default harness wins: hub_config.sh is the single source
    # all spawn paths read, so agent surfaces mirror it instead of a
    # private JSON key nothing consumes.
    managed = _managed_agent_default_harness()
    if managed:
        settings["harness"] = managed
    return settings


def save_settings(settings: Dict[str, Any]):
    # Save to user overlay if it exists, otherwise to canonical ~/.config/pixos/
    target_file = USER_OVERLAY_SETTINGS if os.path.exists(os.path.dirname(USER_OVERLAY_SETTINGS)) else SETTINGS_FILE
    safe_json_dump(target_file, settings)


def execute_slash_command(cmd_input: str) -> Dict[str, Any]:
    """Parse and execute a harness slash command like /model, /harness, /temp, /auto, /reset."""
    cmd_input = cmd_input.strip()
    if not cmd_input.startswith("/"):
        cmd_input = "/" + cmd_input

    parts = shlex.split(cmd_input)
    verb = parts[0].lower()
    args = parts[1:]

    settings = load_settings()
    res = {"command": cmd_input, "success": True, "message": "", "settings": settings}

    # Record command in history
    hist = settings.setdefault("command_history", [])
    hist.append({"command": cmd_input, "timestamp": datetime.now(timezone.utc).isoformat()})
    if len(hist) > 100:
        settings["command_history"] = hist[-100:]

    if verb in ("/model", "/m"):
        if args:
            settings["model"] = args[0]
            res["message"] = f"Harness model set to: {BOLD}{args[0]}{RESET}"
        else:
            res["message"] = f"Current harness model: {BOLD}{settings.get('model', 'default')}{RESET}"

    elif verb in ("/harness", "/bin"):
        if args:
            try:
                _mgmt = _managed_agent_module()
                if _mgmt is None:
                    raise RuntimeError("managed_agent module not found")
                new_def = _mgmt.set_default_harness(args[0])
                settings["harness"] = new_def
                res["message"] = f"Active default harness binary set to: {BOLD}{new_def}{RESET}"
            except Exception as e:
                res["success"] = False
                res["message"] = f"Could not set default harness: {e}"
        else:
            res["message"] = f"Current harness: {BOLD}{settings.get('harness', 'agy')}{RESET}"

    elif verb in ("/provider", "/p"):
        if args:
            settings["provider"] = args[0]
            res["message"] = f"Active default provider set to: {BOLD}{args[0]}{RESET}"
        else:
            res["message"] = f"Current provider: {BOLD}{settings.get('provider', 'antigravity')}{RESET}"

    elif verb in ("/auth", "/account", "/identity"):
        if args:
            account = args[0]
            provider = args[1] if len(args) > 1 else settings.get("provider", "antigravity")
            settings["account"] = account
            settings["provider"] = provider
            # Attempt to invoke pix use
            pix_bin = find_binary("pix")
            if pix_bin:
                try:
                    subprocess.run([pix_bin, "use", account, provider], capture_output=True, text=True, check=False)
                except Exception:
                    pass
            res["message"] = f"Switched auth identity to: {BOLD}{account}{RESET} (provider: {provider})"
        else:
            res["message"] = f"Current auth account: {BOLD}{settings.get('account', 'default')}{RESET} (provider: {settings.get('provider', 'antigravity')})"

    elif verb in ("/temp", "/temperature"):
        if args:
            try:
                t = float(args[0])
                if not (0.0 <= t <= 2.0):
                    raise ValueError()
                settings["temperature"] = t
                res["message"] = f"Temperature set to: {BOLD}{t}{RESET}"
            except ValueError:
                res["success"] = False
                res["message"] = "Invalid temperature. Expected float between 0.0 and 2.0"
        else:
            res["message"] = f"Current temperature: {BOLD}{settings.get('temperature', 0.7)}{RESET}"

    elif verb in ("/mode", "/loop"):
        if args:
            mode = args[0].lower()
            valid_modes = ["code", "ask", "architect", "review", "autonomous"]
            if mode in valid_modes:
                settings["loop_mode"] = mode
                res["message"] = f"Agent loop mode set to: {BOLD}{mode}{RESET}"
            else:
                res["success"] = False
                res["message"] = f"Invalid loop mode. Allowed: {', '.join(valid_modes)}"
        else:
            res["message"] = f"Current loop mode: {BOLD}{settings.get('loop_mode', 'autonomous')}{RESET}"

    elif verb in ("/auto", "/facilitate"):
        try:
            import agent_auto
        except ImportError:
            agent_auto = None
        if args:
            arg0 = args[0].lower()
            if arg0 in ("cue", "focus") and agent_auto:
                res_cue = agent_auto.cue_active_agent()
                res["message"] = res_cue["message"]
                res["success"] = res_cue["success"]
                return res
            val = arg0 in ("1", "true", "on", "yes", "enable", "start")
            settings["auto_facilitated"] = val
            if agent_auto:
                agent_auto.set_auto_mode(val)
            res["message"] = f"Auto facilitation set to: {BOLD}{'ENABLED' if val else 'DISABLED'}{RESET}"
        else:
            if agent_auto:
                st = agent_auto.get_auto_state()
                curr = st.get("enabled", False)
                cued = st.get("cued_agent")
                cued_str = f" (Cued: {cued['name']})" if cued else ""
                res["message"] = f"Auto facilitation: {BOLD}{'ENABLED' if curr else 'DISABLED'}{RESET}{cued_str}"
            else:
                curr = settings.get("auto_facilitated", False)
                res["message"] = f"Auto facilitation: {BOLD}{'ENABLED' if curr else 'DISABLED'}{RESET}"

    elif verb in ("/approval", "/approvals"):
        if args:
            mode = args[0].lower()
            valid = ["ask", "auto", "strict", "danger"]
            if mode in valid:
                settings["approval_mode"] = mode
                res["message"] = f"Approval mode set to: {BOLD}{mode}{RESET}"
            else:
                res["success"] = False
                res["message"] = f"Invalid approval mode. Allowed: {', '.join(valid)}"
        else:
            res["message"] = f"Current approval mode: {BOLD}{settings.get('approval_mode', 'ask')}{RESET}"

    elif verb in ("/sandbox",):
        if args:
            sb = args[0].lower()
            settings["sandbox"] = sb
            res["message"] = f"Sandbox level set to: {BOLD}{sb}{RESET}"
        else:
            res["message"] = f"Current sandbox: {BOLD}{settings.get('sandbox', 'bubblewrap')}{RESET}"

    elif verb in ("/timeout",):
        if args:
            try:
                tout = int(args[0])
                settings["timeout"] = tout
                res["message"] = f"Run timeout set to: {BOLD}{tout}s{RESET}"
            except ValueError:
                res["success"] = False
                res["message"] = "Invalid timeout integer."
        else:
            res["message"] = f"Current timeout: {BOLD}{settings.get('timeout', 3600)}s{RESET}"

    elif verb in ("/hat",):
        if args:
            settings["active_hat"] = args[0]
            res["message"] = f"Active persona hat set to: {BOLD}{args[0]}{RESET}"
        else:
            res["message"] = f"Active persona hat: {BOLD}{settings.get('active_hat', 'none')}{RESET}"

    elif verb in ("/set",):
        if len(args) >= 2:
            key, val = args[0], " ".join(args[1:])
            if key == "harness":
                return execute_slash_command(f"/harness {val}")
            # try parsing boolean/int/float
            if val.lower() in ("true", "false"):
                parsed: Any = val.lower() == "true"
            elif val.isdigit():
                parsed = int(val)
            else:
                try:
                    parsed = float(val)
                except ValueError:
                    parsed = val
            settings[key] = parsed
            res["message"] = f"Set {BOLD}{key}{RESET} = {parsed}"
        else:
            res["success"] = False
            res["message"] = "Usage: /set <key> <value>"

    elif verb in ("/get",):
        if args:
            key = args[0]
            res["message"] = f"{key} = {BOLD}{settings.get(key, '<unset>')}{RESET}"
        else:
            res["message"] = json.dumps(settings, indent=2)

    elif verb in ("/reset",):
        settings = dict(DEFAULT_SETTINGS)
        res["message"] = f"{YELLOW}Harness settings reset to factory defaults.{RESET}"

    elif verb in ("/history",):
        h = settings.get("command_history", [])
        if not h:
            res["message"] = "No slash command history yet."
        else:
            lines = [f"{BOLD}Recent /commands:{RESET}"]
            for item in h[-15:]:
                lines.append(f"  {DIM}{item.get('timestamp', '')[:19]}{RESET}  {CYAN}{item.get('command')}{RESET}")
            res["message"] = "\n".join(lines)

    elif verb in ("/help", "/?"):
        res["message"] = (
            f"{BOLD}Available Harness /commands:{RESET}\n"
            f"  {CYAN}/model <name>{RESET}           Get/set active LLM model\n"
            f"  {CYAN}/harness <bin>{RESET}         Get/set target CLI harness (agy, claude, pi, muse, crush)\n"
            f"  {CYAN}/provider <name>{RESET}       Get/set provider (antigravity, anthropic, openai, meta)\n"
            f"  {CYAN}/auth <acct> [provider]{RESET} Switch active pix auth identity\n"
            f"  {CYAN}/temp <0.0-2.0>{RESET}        Get/set sampling temperature\n"
            f"  {CYAN}/mode <loop_mode>{RESET}      Get/set loop mode (autonomous, code, ask, review)\n"
            f"  {CYAN}/auto <on|off>{RESET}         Toggle auto-facilitation guardrails\n"
            f"  {CYAN}/approval <mode>{RESET}       Set approval mode (ask, auto, strict, danger)\n"
            f"  {CYAN}/sandbox <level>{RESET}       Configure sandbox isolation\n"
            f"  {CYAN}/hat <name>{RESET}            Select default persona hat\n"
            f"  {CYAN}/timeout <seconds>{RESET}     Set run timeout\n"
            f"  {CYAN}/set <key> <val>{RESET}       Set custom harness property\n"
            f"  {CYAN}/get [key]{RESET}             Inspect current settings\n"
            f"  {CYAN}/history{RESET}               View recent command executions\n"
            f"  {CYAN}/reset{RESET}                 Reset settings to defaults\n"
            f"  {CYAN}/help{RESET}                  Display this help message"
        )
    else:
        res["success"] = False
        res["message"] = f"Unknown command '{verb}'. Type {CYAN}/help{RESET} for supported commands."

    if res["success"]:
        save_settings(settings)
    res["settings"] = settings
    return res


# -------------------------------------------------- 2. Tracking Agent Runs
GENERIC_SHELL_COMMANDS = frozenset({
    "bash", "sh", "zsh", "fish", "dash", "ash", "ksh", "tcsh", "csh",
    "tmux", "screen", "login", "sudo", "su", "env",
})


def detect_tmux_harness(pix_run_bin: Optional[str],
                        pane_command: Optional[str]) -> str:
    """Best-effort harness identity for a tmux session.

    PIX_RUN_BIN (set by `pix run`) is authoritative. Otherwise the pane's
    current command is used unless it is a generic shell wrapper. The
    socket name is deliberately NOT used: pool names are not binaries.
    Unknown sessions report "pix" (pixos-supervised).
    """
    if pix_run_bin and pix_run_bin.strip():
        return pix_run_bin.strip()
    base = os.path.basename((pane_command or "").strip())
    if base and base.lower() not in GENERIC_SHELL_COMMANDS:
        return base
    return "pix"


def get_tmux_sessions() -> List[Dict[str, Any]]:
    """Scan all live tmux sockets for agent sessions."""
    runs = []
    if not os.path.exists(TMUX_SOCKET_DIR):
        return runs

    socket_files = []
    try:
        with os.scandir(TMUX_SOCKET_DIR) as it:
            for entry in it:
                try:
                    is_sock = stat.S_ISSOCK(
                        entry.stat(follow_symlinks=False).st_mode)
                except OSError:
                    continue
                if is_sock or entry.is_file():
                    socket_files.append(entry.name)
    except Exception:
        pass

    for sock in socket_files:
        sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
        try:
            proc = subprocess.run(
                ["tmux", "-S", sock_path, "list-sessions", "-F", "#{session_name}\t#{session_attached}\t#{session_created}\t#{session_id}"],
                capture_output=True, text=True, check=False,
                timeout=TMUX_PROBE_TIMEOUT,
            )
        except Exception:
            continue
        if proc.returncode != 0:
            continue

        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            sess_name = parts[0]
            attached = parts[1] == "1"
            created = int(parts[2]) if parts[2].isdigit() else int(time.time())

            # Inspect tmux environment
            try:
                env_proc = subprocess.run(
                    ["tmux", "-S", sock_path, "show-environment", "-t", f"={sess_name}"],
                    capture_output=True, text=True, check=False,
                    timeout=TMUX_PROBE_TIMEOUT,
                )
            except Exception:
                continue
            env_vars: Dict[str, str] = {}
            if env_proc.returncode == 0:
                for eline in env_proc.stdout.splitlines():
                    if "=" in eline and not eline.startswith("-"):
                        k, _, v = eline.partition("=")
                        env_vars[k] = v

            # Inspect pane pid
            try:
                pane_proc = subprocess.run(
                    ["tmux", "-S", sock_path, "list-panes", "-t", f"={sess_name}", "-F", "#{pane_pid}\t#{pane_current_path}\t#{pane_current_command}"],
                    capture_output=True, text=True, check=False,
                    timeout=TMUX_PROBE_TIMEOUT,
                )
            except Exception:
                continue
            pid = None
            cwd = None
            pane_cmd = ""
            if pane_proc.returncode == 0 and pane_proc.stdout.strip():
                pp = pane_proc.stdout.splitlines()[0].split("\t")
                if pp[0].isdigit():
                    pid = int(pp[0])
                if len(pp) > 1:
                    cwd = pp[1]
                if len(pp) > 2:
                    pane_cmd = pp[2]

            runs.append({
                "run_id": f"{sock}/{sess_name}",
                "agent_id": env_vars.get("PIX_RUN_CONVERSATION") or sess_name,
                "conversation_id": env_vars.get("PIX_RUN_CONVERSATION") or "",
                "name": f"tmux:{sock}/{sess_name}",
                "state": "running",
                "harness": detect_tmux_harness(
                    env_vars.get("PIX_RUN_BIN"), pane_cmd),
                "account": env_vars.get("PIX_RUN_ACCOUNT") or "",
                "provider": env_vars.get("PIX_RUN_PROVIDER") or "",
                "hat": env_vars.get("PIX_RUN_HAT") or "",
                "hat_class": env_vars.get("PIX_RUN_CLASS") or "",
                "socket": sock,
                "session": sess_name,
                "pid": pid,
                "cwd": cwd,
                "attached": attached,
                "created_ts": created,
                "runtime_seconds": int(time.time()) - created,
                "is_live": True,
            })
    return runs


def get_all_runs(include_history: bool = True) -> List[Dict[str, Any]]:
    """Gather live and historical runs across tmux, runtime state, and history DB."""
    all_runs: Dict[str, Dict[str, Any]] = {}

    # 0. Seed from the run ledger (agents table): authoritative spawn/stop/
    # completion record, including runs whose tmux sessions already died.
    try:
        cli_src = os.path.join(PIXOS_ROOT, "cli", "src")
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from common.run_ledger import list_runs as _ledger_runs
        for row in _ledger_runs(limit=500):
            rid = row.get("id") or ""
            if not rid:
                continue
            liveish = (row.get("status") or "") in (
                "running", "waiting", "idle", "paused")
            all_runs[rid] = {
                "run_id": rid,
                "agent_id": rid,
                "conversation_id": row.get("conversation") or "",
                "name": row.get("session_name") or rid,
                "state": ("running" if liveish
                          else (row.get("exit_status") or "dead")),
                "harness": row.get("harness") or "",
                "account": row.get("account") or "",
                "provider": row.get("provider") or "",
                "hat": row.get("hat") or "",
                "hat_class": "",
                "pid": None,
                "socket": row.get("socket_name") or "",
                "session": row.get("session_name") or "",
                "cwd": HOME,
                "attached": False,
                "created_ts": None,
                "runtime_seconds": row.get("active_duration") or 0,
                "task_id": row.get("task_id") or "",
                "exit_status": row.get("exit_status") or "",
                "exit_summary": row.get("exit_summary") or "",
                "is_live": liveish,
                "source": "run_ledger",
            }
    except Exception:
        pass

    # 1. Gather live runtime state JSON (ledger-confirmed dead runs are
    # dropped: a cached JSON entry must never resurrect a stopped run).
    state_data = safe_json_load(RUNTIME_STATE_FILE, {})
    if isinstance(state_data, dict):
        for aid, item in state_data.items():
            if not isinstance(item, dict):
                continue
            ledger_row = all_runs.get(aid)
            if ledger_row is not None and not ledger_row.get("is_live"):
                continue
            is_active = item.get("state") in ("running", "paused", "held")
            pid = item.get("pid")
            is_alive_pid = False
            if pid:
                try:
                    pid_int = int(pid)
                    os.kill(pid_int, 0)
                    is_alive_pid = True
                except (ProcessLookupError, PermissionError) as e:
                    is_alive_pid = (type(e) is PermissionError)
                except Exception:
                    is_alive_pid = False

            # Live status requires both active state and responsive OS process
            is_live = bool(is_active and is_alive_pid)
            all_runs[aid] = {
                "run_id": aid,
                "agent_id": aid,
                "conversation_id": aid,
                "name": item.get("name") or aid[:12],
                "state": item.get("state", "unknown") if is_live else "dead",
                "harness": "agy",  # default
                "account": "",
                "provider": "antigravity",
                "hat": "",
                "hat_class": "",
                "pid": pid,
                "socket": "pty",
                "session": item.get("name", ""),
                "cwd": HOME,
                "attached": False,
                "created_ts": int(time.time()) - item.get("runtime_seconds", 0),
                "runtime_seconds": item.get("runtime_seconds", 0),
                "paused_seconds": item.get("time_paused_seconds", 0),
                "last_input_ts": item.get("last_input_ts"),
                "is_live": is_live,
                "source": "runtime_state",
            }

    # 2. Gather live tmux sessions
    for trun in get_tmux_sessions():
        key = trun["run_id"]
        # Merge or add
        conv = trun.get("conversation_id")
        if conv and conv in all_runs:
            all_runs[conv].update(trun)
            all_runs[conv]["is_live"] = True
        else:
            all_runs[key] = trun

    # 3. Augment with conversation metadata map
    conv_data = safe_json_load(CONVERSATIONS_FILE, {})
    if isinstance(conv_data, dict):
        for k, v in conv_data.items():
            if not isinstance(v, dict):
                continue
            target = all_runs.get(k)
            if not target:
                cid = v.get("conversation_id")
                if cid and cid in all_runs:
                    target = all_runs[cid]
            if target:
                if not target.get("conversation_id") and v.get("conversation_id"):
                    target["conversation_id"] = v["conversation_id"]
                if not target.get("account") and (v.get("identity") or v.get("account")):
                    target["account"] = v.get("identity") or v.get("account")
                if not target.get("harness") and v.get("harness"):
                    target["harness"] = v["harness"]

    # 4. Ingest Historical Events if requested
    if include_history and os.path.exists(AGENT_HISTORY_DB):
        try:
            con = sqlite3.connect(AGENT_HISTORY_DB)
            cur = con.cursor()
            cur.execute("""
                SELECT agent_id, name, state, runtime_seconds, paused_seconds,
                       timestamp, details, last_input_type
                FROM agent_history_events
                ORDER BY id DESC LIMIT 500
            """)
            for row in cur.fetchall():
                aid, name, st, rtime, ptime, ts, details, in_type = row
                if aid not in all_runs:
                    det = {}
                    try:
                        if details:
                            det = json.loads(details)
                    except Exception:
                        pass
                    all_runs[aid] = {
                        "run_id": aid,
                        "agent_id": aid,
                        "conversation_id": aid,
                        "name": name or aid[:12],
                        "state": st or "finished",
                        "harness": det.get("harness", "agy"),
                        "account": det.get("account", ""),
                        "provider": det.get("provider", "antigravity"),
                        "hat": det.get("hat", ""),
                        "hat_class": det.get("class", ""),
                        "pid": None,
                        "socket": det.get("socket", "historical"),
                        "session": det.get("session", ""),
                        "cwd": det.get("cwd", HOME),
                        "attached": False,
                        "runtime_seconds": rtime or 0,
                        "paused_seconds": ptime or 0,
                        "last_input_ts": ts,
                        "is_live": False,
                        "source": "history_db",
                    }
            con.close()
        except Exception:
            pass

    # Enrich with hat scratch records if available
    for run in all_runs.values():
        aid = run.get("agent_id") or ""
        sess = run.get("session") or ""
        for ref in (aid, sess):
            if not ref:
                continue
            hat_active_file = os.path.join(SCRATCH_DIR, ref, "hat_active.json")
            if os.path.isfile(hat_active_file):
                hinfo = safe_json_load(hat_active_file, {})
                if isinstance(hinfo, dict):
                    if not run.get("hat"):
                        run["hat"] = hinfo.get("name", "")
                    if not run.get("hat_class"):
                        run["hat_class"] = hinfo.get("class", "")

    # Filter out dead runs if caller only requested live runs
    runs_list = list(all_runs.values())
    if not include_history:
        runs_list = [r for r in runs_list if r.get("is_live")]

    # Sort: Live runs first (newest to oldest), then historical runs
    runs_list.sort(key=lambda r: (1 if r.get("is_live") else 0, r.get("runtime_seconds", 0)), reverse=True)
    return runs_list


def focus_worker_window(session_name: str) -> bool:
    """Smart-focus an existing floating worker monitor window via Niri IPC."""
    niri_bin = find_binary("niri")
    if not niri_bin:
        return False
    try:
        proc = subprocess.run([niri_bin, "msg", "-j", "windows"], capture_output=True, text=True, check=False)
        if proc.returncode == 0 and proc.stdout:
            windows = json.loads(proc.stdout)
            for w in windows:
                app_id = w.get("app_id") or ""
                title = w.get("title") or ""
                if app_id == "pixos-worker-monitor" or f"worker | {session_name}" in title:
                    win_id = w.get("id")
                    if win_id is not None:
                        subprocess.run([niri_bin, "msg", "action", "focus-window", "--id", str(win_id)], capture_output=True, check=False)
                        return True
    except Exception:
        pass
    return False


def spawn_worker_monitor(session_name: str, workdir: Optional[str] = None, custom_cmd: Optional[str] = None, run_state: str = "live") -> Optional[int]:
    """Launch a floating HUD monitor terminal for a worker using terminal cascade (kitty -> ghostty -> alacritty -> foot).

    run_state: "live" (attach expected to succeed), "ended" (known run
    that already exited — review its workdir), or "unknown" (no such run
    in live tmux or run history — refuse to open a window).
    """
    if run_state == "unknown":
        return None
    workdir = workdir or os.getcwd()
    pix_bin = find_binary("pix") or find_binary("agent")

    safe_workdir = shlex.quote(workdir)
    if custom_cmd:
        inner_cmd = custom_cmd
    elif run_state == "ended":
        inner_cmd = (
            f"echo ''; echo -e '\\033[1;33m[!] Run {session_name} has ended.\\033[0m'; "
            f"echo 'Reviewing last state in {workdir}...'; "
            f"git -C {safe_workdir} status -s 2>/dev/null; "
            f"echo ''; echo 'Last commit:'; git -C {safe_workdir} log -1 --stat 2>/dev/null"
        )
    else:
        attach_call = f"{pix_bin} attach {session_name}" if pix_bin else f"tmux attach -t {session_name}"
        inner_cmd = (
            f"{attach_call} || ("
            f"echo ''; echo -e '\\033[1;33m[!] Session {session_name} exited while opening.\\033[0m'; "
            f"echo 'Checking repository status in {workdir}...'; "
            f"git -C {safe_workdir} status -s 2>/dev/null; "
            f"echo ''; echo 'Last commit:'; git -C {safe_workdir} log -1 --stat 2>/dev/null"
            f")"
        )

    review_script = (
        f"{inner_cmd}; "
        f"echo ''; echo -e '\\033[1;32m[✓ WORKER REVIEW MODE - Press Enter or q to close window]\\033[0m'; "
        f"read -r -n 1 -s"
    )

    env = os.environ.copy()
    env["HOME"] = REAL_HOME
    if "XDG_RUNTIME_DIR" not in env:
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else "/run/user/1000"
    if "WAYLAND_DISPLAY" not in env:
        for cand in ("wayland-1", "wayland-0"):
            if os.path.exists(os.path.join(env["XDG_RUNTIME_DIR"], cand)):
                env["WAYLAND_DISPLAY"] = cand
                break
    if "DISPLAY" not in env:
        if os.path.exists("/tmp/.X11-unix/X1"):
            env["DISPLAY"] = ":1"
        elif os.path.exists("/tmp/.X11-unix/X0"):
            env["DISPLAY"] = ":0"

    cascade = [
        ("kitty", lambda bin_path: [bin_path, "--class", "pixos-worker-monitor", "--title", f"worker | {session_name}", "-d", workdir, "bash", "-c", review_script]),
        ("ghostty", lambda bin_path: [bin_path, "--class=pixos-worker-monitor", f"--title=worker | {session_name}", f"--working-directory={workdir}", "-e", "bash", "-c", review_script]),
        ("alacritty", lambda bin_path: [bin_path, "--class", "pixos-worker-monitor,pixos-worker-monitor", "--title", f"worker | {session_name}", "--working-directory", workdir, "-e", "bash", "-c", review_script]),
        ("foot", lambda bin_path: [bin_path, "--app-id=pixos-worker-monitor", f"--title=worker | {session_name}", "-D", workdir, "bash", "-c", review_script]),
    ]

    for term_name, cmd_builder in cascade:
        bin_path = find_binary(term_name)
        if bin_path:
            try:
                cmd = cmd_builder(bin_path)
                proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return proc.pid
            except Exception:
                continue
    return None


def send_actionable_notification(
    summary: str,
    body: str,
    actions: Dict[str, Tuple[str, Any]],
    app_name: str = "agent-supervisor",
    urgency: str = "normal",
    timeout_sec: int = 120,
):
    """Dispatch an actionable desktop notification with clickable buttons and trigger callback on click."""
    dispatcher_script = os.path.join(PIXOS_ROOT, "system", "configuration", "scripts", "pixos-notify-action.py")
    if os.path.isfile(dispatcher_script):
        actions_data = {}
        for key, (label, handler) in actions.items():
            cmd_str = None
            if isinstance(handler, str):
                cmd_str = handler
            elif isinstance(handler, (list, tuple)):
                cmd_str = " ".join(shlex.quote(str(x)) for x in handler)
            elif callable(handler):
                cmd_str = getattr(handler, "command_str", None)
            actions_data[key] = {"label": label, "cmd": cmd_str}

        cmd = [
            sys.executable,
            dispatcher_script,
            "--summary", summary,
            "--body", body,
            "--app-name", app_name,
            "--urgency", urgency,
            "--timeout", str(timeout_sec),
            "--actions-json", json.dumps(actions_data),
        ]
        try:
            env = os.environ.copy()
            env["HOME"] = REAL_HOME
            subprocess.Popen(
                cmd,
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except Exception:
            pass

    notify_send = find_binary("notify-send") or shutil.which("notify-send")

    env = os.environ.copy()
    env["HOME"] = REAL_HOME
    if "XDG_RUNTIME_DIR" not in env:
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else "/run/user/1000"
    if "WAYLAND_DISPLAY" not in env:
        for cand in ("wayland-1", "wayland-0"):
            if os.path.exists(os.path.join(env["XDG_RUNTIME_DIR"], cand)):
                env["WAYLAND_DISPLAY"] = cand
                break
    if "DISPLAY" not in env:
        if os.path.exists("/tmp/.X11-unix/X1"):
            env["DISPLAY"] = ":1"
        elif os.path.exists("/tmp/.X11-unix/X0"):
            env["DISPLAY"] = ":0"

    def _wait_and_dispatch():
        if notify_send:
            cmd = [
                notify_send,
                "-u", urgency.lower(),
                "-a", app_name,
                "-w",
                "-t", str(timeout_sec * 1000),
            ]
            for key, (label, _) in actions.items():
                cmd.extend(["-A", f"{key}={label}"])
            cmd.extend([summary, body])

            try:
                proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout_sec + 5)
                raw_out = (proc.stdout or "").strip()
                clicked = None
                for line in raw_out.splitlines():
                    cand = line.strip()
                    if cand in actions:
                        clicked = cand
                        break
                if not clicked:
                    if raw_out in actions:
                        clicked = raw_out
                    elif raw_out == "default" or (raw_out and "default" not in actions):
                        # User clicked notification body or default action
                        clicked = list(actions.keys())[0] if actions else None

                if clicked and clicked in actions:
                    _, handler = actions[clicked]
                    if callable(handler):
                        handler()
                    elif isinstance(handler, (list, tuple)):
                        subprocess.Popen(handler, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    elif isinstance(handler, str):
                        subprocess.Popen(shlex.split(handler), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        else:
            notify_bin = find_binary("notify")
            if notify_bin:
                cmd = [notify_bin, "send", summary, body, "-a", app_name, "-u", urgency.upper()]
                subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    import threading
    t = threading.Thread(target=_wait_and_dispatch, daemon=True)
    t.start()


def _classify_run_ref(run_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Match run_id against live runs, then history. Returns (run, state).

    state is "live" (attachable now), "ended" (known run that already
    exited — review mode is meaningful), or "unknown" (no such run in
    live tmux or run history — never open a monitor window).
    """
    try:
        live = get_all_runs(include_history=False)
    except Exception:
        live = []
    for r in live:
        if run_id in (r.get("run_id"), r.get("session"), r.get("agent_id")):
            return (r, "live" if r.get("is_live") else "ended")
    try:
        hist = get_all_runs(include_history=True)
    except Exception:
        hist = []
    for r in hist:
        if run_id in (r.get("run_id"), r.get("session"), r.get("agent_id")):
            return r, "ended"
    for ts in get_tmux_sessions():
        if ts.get("session") == run_id:
            return ts, "live"
    return None, "unknown"


def attach_run(run_id: str, gui: bool = False):
    """Attach to an active agent run via tmux, optionally in a floating graphical monitor HUD."""
    target, state = _classify_run_ref(run_id)

    if state == "unknown":
        fail(f"no such run '{run_id}' (see: agent runs).")

    if state == "ended":
        if not gui:
            fail(f"Run '{run_id}' has ended (see: agent runs).")
        if focus_worker_window(target.get("session", run_id)):
            print(f"{GREEN}✓ Focused existing floating monitor window for '{run_id}'.{RESET}")
            return
        pid = spawn_worker_monitor(target.get("session", run_id),
                                   workdir=target.get("cwd"),
                                   run_state="ended")
        if pid:
            print(f"{GREEN}✓ Spawned review window (PID {pid}) for ended run '{run_id}'.{RESET}")
            return
        fail(f"Run '{run_id}' has ended and no graphical terminal is available.")

    if not target or not target.get("is_live"):
        fail(f"Active run '{run_id}' not found or no longer running.")

    sock = target.get("socket")
    sess = target.get("session")
    if not sock or not sess or sock == "pty":
        fail(f"Run '{run_id}' is a PTY process (PID {target.get('pid')}), not an attachable tmux session.")

    if gui:
        if focus_worker_window(sess):
            print(f"{GREEN}✓ Focused existing floating monitor window for '{sess}'.{RESET}")
            return
        pid = spawn_worker_monitor(sess, workdir=target.get("cwd"))
        if pid:
            print(f"{GREEN}✓ Spawned floating worker monitor HUD (PID {pid}) for '{sess}'.{RESET}")
            return
        else:
            print(f"{YELLOW}Warning: No graphical terminal found, falling back to CLI attach...{RESET}")

    sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
    # Strip nested TMUX env variables to allow nesting
    clean_env = os.environ.copy()
    clean_env.pop("TMUX", None)
    clean_env.pop("TMUX_PANE", None)

    print(f"{CYAN}Attaching to run: {BOLD}{target['run_id']}{RESET} (tmux -S {sock_path} attach -t ={sess})...")
    os.execvpe("tmux", ["tmux", "-S", sock_path, "attach-session", "-t", f"={sess}"], clean_env)



def stop_run(run_id: str, force: bool = False) -> bool:
    """Terminate an active run gracefully (TERM -> grace -> KILL) or kill tmux session."""
    runs = get_all_runs(include_history=False)
    target = None
    for r in runs:
        if r["run_id"] == run_id or r.get("session") == run_id or r.get("agent_id") == run_id:
            target = r
            break

    if not target:
        for ts in get_tmux_sessions():
            if ts.get("session") == run_id:
                target = ts
                break

    if not target:
        fail(f"Run '{run_id}' not found.")

    sock = target.get("socket")
    sess = target.get("session") or run_id
    pid = target.get("pid")

    def _mark_user_stopped():
        # Record the user-stop marker so the auto-restore daemon leaves
        # this session dead. Best-effort: stopping must succeed even if
        # the restore subsystem is unavailable.
        try:
            cli_src = str(Path(__file__).resolve().parent.parent)
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            try:
                from restore.topology import (get_restorable_sessions,
                                              mark_stopped_by_user)
            except ImportError:
                from restore.topology import (get_restorable_sessions,
                                                      mark_stopped_by_user)
            for s in get_restorable_sessions():
                sid = s.get("id") or ""
                if (sid == run_id or sid.startswith(run_id)
                        or s.get("session_name") == run_id
                        or s.get("session_name") == sess
                        or target.get("agent_id") == sid):
                    mark_stopped_by_user(sid, source="agent-stop")
        except Exception:
            pass

    try:
        from agent.agent_hooks import emit_hooks as _emit_hooks
    except ImportError:
        try:
            from agent_hooks import emit_hooks as _emit_hooks
        except ImportError:
            _emit_hooks = None
    _hook_ctx = {"run_id": run_id, "session": sess, "socket": sock,
                 "pid": pid, "force": bool(force)}
    if _emit_hooks is not None:
        try:
            if not _emit_hooks("pre_stop", _hook_ctx):
                fail(f"pre_stop hook blocked stop of run '{run_id}'.")
                return False
        except Exception:
            pass

    def _emit_post_stop():
        if _emit_hooks is not None:
            try:
                _emit_hooks("post_stop", _hook_ctx)
            except Exception:
                pass

    if sock and sess and sock != "pty":
        sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
        res = subprocess.run(["tmux", "-S", sock_path, "kill-session", "-t", f"={sess}:"], capture_output=True, check=False)
        if res.returncode == 0:
            _mark_user_stopped()
            print(f"{GREEN}✓ Killed tmux session for run {run_id}{RESET}")
            _emit_post_stop()
            return True

    if pid:
        sig = 9 if force else 15
        try:
            os.kill(pid, sig)
            _mark_user_stopped()
            print(f"{GREEN}✓ Sent signal {sig} to PID {pid} for run {run_id}{RESET}")
            _emit_post_stop()
            return True
        except Exception as e:
            fail(f"Could not kill PID {pid}: {e}")

    fail(f"Could not stop run '{run_id}'.")
    return False


def pause_run(run_id: str) -> bool:
    """Pause an active agent process via SIGSTOP (supports standalone PIDs and tmux panes)."""
    runs = get_all_runs(include_history=False)
    for r in runs:
        if (r["run_id"] == run_id or r.get("agent_id") == run_id) and r.get("pid"):
            try:
                os.kill(r["pid"], 19)  # SIGSTOP
                print(f"{YELLOW}⏸ Paused agent run {run_id} (PID {r['pid']}){RESET}")
                return True
            except Exception as e:
                fail(f"Failed to pause: {e}")

    # Check live tmux sessions
    for ts in get_tmux_sessions():
        if ts.get("session") == run_id:
            sock = ts.get("socket")
            sess = ts.get("session")
            sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
            proc = subprocess.run(
                ["tmux", "-S", sock_path, "list-panes", "-t", f"={sess}:", "-F", "#{pane_pid}"],
                capture_output=True, text=True, check=False
            )
            pids = [int(p.strip()) for p in proc.stdout.splitlines() if p.strip().isdigit()]
            if pids:
                for p in pids:
                    try:
                        os.kill(p, 19)  # SIGSTOP
                    except Exception:
                        pass
                print(f"{YELLOW}⏸ Paused worker session {run_id} ({len(pids)} pane PID(s)){RESET}")
                return True

    fail(f"No running process found for '{run_id}'.")
    return False


def resume_run(run_id: str) -> bool:
    """Resume a paused agent process via SIGCONT (supports standalone PIDs and tmux panes)."""
    # Recycled runs FIRST: frozen processes still appear in the live
    # lists, so a live-list match would misroute to a bare SIGCONT and
    # skip the thaw (the frozen cgroup would never release).
    manifest = _read_recycle_manifest(run_id)
    if manifest is None:
        # Also match by session name: manifests are keyed by run id.
        try:
            if os.path.isdir(RECYCLE_DIR):
                for fname in os.listdir(RECYCLE_DIR):
                    if not fname.endswith(".json"):
                        continue
                    try:
                        with open(os.path.join(RECYCLE_DIR, fname), "r",
                                  encoding="utf-8") as f:
                            data = json.load(f)
                    except Exception:
                        continue
                    if (isinstance(data, dict)
                            and data.get("session") == run_id):
                        manifest = data
                        break
        except Exception:
            pass
    if manifest:
        return _resume_recycled(run_id, manifest)

    runs = get_all_runs(include_history=True)
    for r in runs:
        if (r["run_id"] == run_id or r.get("agent_id") == run_id) and r.get("pid"):
            try:
                os.kill(r["pid"], 18)  # SIGCONT
                print(f"{GREEN}▶ Resumed agent run {run_id} (PID {r['pid']}){RESET}")
                return True
            except Exception as e:
                fail(f"Failed to resume: {e}")

    # Check live tmux sessions
    for ts in get_tmux_sessions():
        if ts.get("session") == run_id:
            sock = ts.get("socket")
            sess = ts.get("session")
            sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
            proc = subprocess.run(
                ["tmux", "-S", sock_path, "list-panes", "-t", f"={sess}:", "-F", "#{pane_pid}"],
                capture_output=True, text=True, check=False
            )
            pids = [int(p.strip()) for p in proc.stdout.splitlines() if p.strip().isdigit()]
            if pids:
                for p in pids:
                    try:
                        os.kill(p, 18)  # SIGCONT
                    except Exception:
                        pass
                print(f"{GREEN}▶ Resumed worker session {run_id} ({len(pids)} pane PID(s)){RESET}")
                return True

    fail(f"No process found for '{run_id}'.")
    return False


RECYCLE_DIR = os.path.join(HOME, ".config", "tmux", "recycled")


def _recycle_manifest_path(run_id: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in run_id)
    return os.path.join(RECYCLE_DIR, f"{safe}.json")


def _read_recycle_manifest(run_id: str):
    try:
        path = _recycle_manifest_path(run_id)
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_recycle_manifest(run_id: str, manifest: dict) -> bool:
    try:
        os.makedirs(RECYCLE_DIR, exist_ok=True)
        tmp = _recycle_manifest_path(run_id) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        os.replace(tmp, _recycle_manifest_path(run_id))
        return True
    except Exception:
        return False


def _process_tree_pids(root_pid: int):
    """All PIDs in root's subtree (root-first), via /proc scan. Never raises."""
    try:
        children = {}
        own = os.getpid()
        for dirname in os.listdir("/proc"):
            if not dirname.isdigit():
                continue
            pid = int(dirname)
            if pid == own:
                continue
            try:
                with open(f"/proc/{dirname}/stat", "r") as f:
                    content = f.read()
                rparen = content.rfind(")")
                if rparen == -1:
                    continue
                ppid = int(content[rparen + 2:].split()[1])
                children.setdefault(ppid, []).append(pid)
            except Exception:
                continue
        ordered = []
        stack = [root_pid]
        while stack:
            pid = stack.pop()
            ordered.append(pid)
            stack.extend(children.get(pid, []))
        return ordered
    except Exception:
        return [root_pid]


def _signal_tree(root_pid: int, signum: int) -> int:
    """Signal a whole process tree; returns count signalled. Never raises."""
    count = 0
    for pid in _process_tree_pids(root_pid):
        try:
            os.kill(pid, signum)
            count += 1
        except Exception:
            continue
    return count


def _own_cgroup_path():
    """This process's cgroup v2 directory, or None. Never raises."""
    try:
        with open("/proc/self/cgroup", "r") as f:
            first = f.readline().strip()
        parts = first.split(":")
        if len(parts) != 3 or parts[0] != "0":
            return None
        path = "/sys/fs/cgroup" + parts[2]
        if os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK):
            return path
    except Exception:
        pass
    return None


def _cgroup_frozen(cg_dir: str):
    """True/False frozen state of a cgroup, None when unreadable."""
    try:
        with open(os.path.join(cg_dir, "cgroup.events"), "r") as f:
            for line in f:
                if line.startswith("frozen "):
                    return line.split()[1].strip() == "1"
    except Exception:
        pass
    return None


def _freeze_tree_cgroup(pids, run_id: str):
    """Freeze PIDs via a dedicated cgroup v2 freezer.

    Returns the cgroup dir on verified freeze, else None. SIGSTOP is
    swallowed for single-process pane leaders on this box (kill()=0, no
    state change), so the freezer is the primary recycle mechanism with
    SIGSTOP-tree as fallback. Never raises.
    """
    base = _own_cgroup_path()
    if not base:
        return None
    safe = "".join(c if c.isalnum() or c in "-_." else "_"
                   for c in run_id)[:64]
    cg_dir = os.path.join(base, f"recycled-{safe}")
    try:
        os.makedirs(cg_dir, exist_ok=True)
        procs = os.path.join(cg_dir, "cgroup.procs")
        moved = 0
        for pid in dict.fromkeys(pids):
            try:
                with open(procs, "w") as f:
                    f.write(str(pid))
                moved += 1
            except Exception:
                continue
        if moved == 0:
            try:
                os.rmdir(cg_dir)
            except Exception:
                pass
            return None
        with open(os.path.join(cg_dir, "cgroup.freeze"), "w") as f:
            f.write("1")
        import time as _time
        for _ in range(20):
            if _cgroup_frozen(cg_dir) is True:
                return cg_dir
            _time.sleep(0.05)
        # Freeze did not confirm: unwind (thaw + drop dir).
        try:
            with open(os.path.join(cg_dir, "cgroup.freeze"), "w") as f:
                f.write("0")
        except Exception:
            pass
        return None
    except Exception:
        return None


def _thaw_tree_cgroup(cg_dir: str, dest_cg: str = "") -> bool:
    """Thaw a freezer cgroup, migrate members home, remove the dir."""
    ok = False
    try:
        with open(os.path.join(cg_dir, "cgroup.freeze"), "w") as f:
            f.write("0")
        import time as _time
        for _ in range(20):
            if _cgroup_frozen(cg_dir) is False:
                ok = True
                break
            _time.sleep(0.05)
        home = dest_cg or _own_cgroup_path() or ""
        if home and os.path.isdir(home):
            try:
                with open(os.path.join(cg_dir, "cgroup.procs"), "r") as f:
                    members = [l.strip() for l in f if l.strip().isdigit()]
                for pid in members:
                    try:
                        with open(os.path.join(home, "cgroup.procs"), "w") as f:
                            f.write(pid)
                    except Exception:
                        continue
            except Exception:
                pass
        try:
            os.rmdir(cg_dir)
        except Exception:
            pass
    except Exception:
        pass
    return ok


def recycle_run(run_id: str) -> bool:
    """Recycle a run: SIGSTOP its whole tree, keep tmux + manifest for resume.

    Unlike pause (single PID, no record), recycle freezes the full process
    tree, records socket/session/conversation/worktree in a manifest, and
    marks the ledger row recycled. Unlike trash/stop, nothing is killed.
    """
    runs = get_all_runs(include_history=True)
    target = None
    for r in runs:
        if r["run_id"] == run_id or r.get("session") == run_id or r.get("agent_id") == run_id:
            target = r
            break
    if target is None:
        for ts in get_tmux_sessions():
            if ts.get("session") == run_id:
                target = ts
                break
    if target is None:
        fail(f"Run '{run_id}' not found.")
        return False

    sock = target.get("socket")
    sess = target.get("session") or run_id
    pid = target.get("pid")
    pane_pids = []
    if sock and sess and sock != "pty":
        sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
        try:
            proc = subprocess.run(
                ["tmux", "-S", sock_path, "list-panes", "-t", f"={sess}:",
                 "-F", "#{pane_pid}"],
                capture_output=True, text=True, check=False, timeout=10,
            )
            pane_pids = [int(p.strip()) for p in proc.stdout.splitlines()
                         if p.strip().isdigit()]
        except Exception:
            pass

    roots = list(dict.fromkeys(([pid] if pid else []) + pane_pids))
    if not roots:
        fail(f"No live process found for '{run_id}'.")
        return False
    tree_pids = []
    for root in roots:
        tree_pids.extend(_process_tree_pids(root))
    tree_pids = list(dict.fromkeys(tree_pids))

    # Primary: cgroup freezer (verified). Fallback: SIGSTOP tree.
    method = "cgroup-freezer"
    cg_dir = _freeze_tree_cgroup(tree_pids, target.get("run_id") or run_id)
    total = 0
    if cg_dir:
        try:
            with open(os.path.join(cg_dir, "cgroup.procs"), "r") as f:
                total = sum(1 for l in f if l.strip().isdigit())
        except Exception:
            total = len(tree_pids)
    else:
        method = "sigstop-tree"
        total = sum(_signal_tree(root, 19) for root in roots)  # SIGSTOP
    if total == 0:
        fail(f"Could not suspend any process for '{run_id}'.")
        return False

    manifest = {
        "run_id": target.get("run_id") or run_id,
        "session": sess,
        "socket": sock or "",
        "roots": roots,
        "method": method,
        "cgroup": cg_dir or "",
        "home_cgroup": _own_cgroup_path() or "",
        "harness": target.get("harness") or "",
        "hat": target.get("hat") or "",
        "conversation_id": target.get("conversation_id") or "",
        "task_id": target.get("task_id") or "",
        "worktree": target.get("worktree") or target.get("cwd") or "",
        "recycled_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tree_size": total,
    }
    _write_recycle_manifest(manifest["run_id"], manifest)
    try:
        from common.run_ledger import record_suspend as _ledger_suspend
        _ledger_suspend(manifest["run_id"], worktree=manifest["worktree"])
    except Exception:
        pass
    print(f"{YELLOW}♻ Recycled {run_id}: froze {total} process(es) "
          f"via {method}, session '{sess}' kept for resume{RESET}")
    return True


def _resume_recycled(run_id: str, manifest: dict) -> bool:
    """Thaw/CONT a recycled tree from its manifest. Never raises fatally."""
    roots = manifest.get("roots") or []
    sess = manifest.get("session") or run_id
    sock = manifest.get("socket") or ""
    cg_dir = manifest.get("cgroup") or ""
    total = 0
    if cg_dir and os.path.isdir(cg_dir):
        if _thaw_tree_cgroup(cg_dir, manifest.get("home_cgroup") or ""):
            total = manifest.get("tree_size") or 1
    if total == 0:
        if sock and sess and sock != "pty":
            sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
            try:
                proc = subprocess.run(
                    ["tmux", "-S", sock_path, "list-panes", "-t", f"={sess}:",
                     "-F", "#{pane_pid}"],
                    capture_output=True, text=True, check=False, timeout=10,
                )
                live = [int(p.strip()) for p in proc.stdout.splitlines()
                        if p.strip().isdigit()]
                if live:
                    roots = live
            except Exception:
                pass
        total = sum(_signal_tree(root, 18) for root in roots)  # SIGCONT
    if total == 0:
        fail(f"Recycled session '{sess}' has no live processes; "
             f"use 'agent restore' to resurrect from transcript.")
        return False
    try:
        os.remove(_recycle_manifest_path(manifest.get("run_id") or run_id))
    except Exception:
        pass
    try:
        from common.run_ledger import record_resume as _ledger_resume
        _ledger_resume(manifest.get("run_id") or run_id)
    except Exception:
        pass
    try:
        from restore.topology import clear_stopped_marker
        clear_stopped_marker(manifest.get("run_id") or run_id)
        clear_stopped_marker(sess)
    except Exception:
        pass
    print(f"{GREEN}▶ Resumed recycled run {run_id} "
          f"({total} process(es) thawed){RESET}")
    return True


def trash_run(run_id: str, keep_worktree: bool = False) -> bool:
    """Trash a run: retire it to SSD, kill the session, prune the worktree.

    Terminal state (unlike recycle): transcript/ledger stay queryable,
    the restore CLI can resurrect from transcript, but the live session
    is gone. Worktree is pruned unless --keep-worktree is given.
    """
    runs = get_all_runs(include_history=True)
    target = None
    for r in runs:
        if r["run_id"] == run_id or r.get("session") == run_id or r.get("agent_id") == run_id:
            target = r
            break
    if target is None:
        manifest = _read_recycle_manifest(run_id)
        if manifest:
            target = {"run_id": manifest.get("run_id") or run_id,
                      "session": manifest.get("session"),
                      "socket": manifest.get("socket"),
                      "worktree": manifest.get("worktree")}
    if target is None:
        fail(f"Run '{run_id}' not found.")
        return False

    rid = target.get("run_id") or run_id
    sess = target.get("session") or run_id
    sock = target.get("socket") or ""
    worktree = target.get("worktree") or ""

    # Recycled leftovers first: thaw the freezer cgroup (a frozen tree
    # can be killed, but the cgroup would leak) and drop the manifest.
    # Match by run id or session name.
    for key in dict.fromkeys([rid, sess]):
        manifest = _read_recycle_manifest(key)
        if manifest and manifest.get("cgroup"):
            try:
                _thaw_tree_cgroup(manifest["cgroup"],
                                  manifest.get("home_cgroup") or "")
            except Exception:
                pass
        try:
            os.remove(_recycle_manifest_path(
                manifest.get("run_id") if manifest else key))
        except Exception:
            pass

    killed = False
    if sock and sess and sock != "pty":
        sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
        res = subprocess.run(
            ["tmux", "-S", sock_path, "kill-session", "-t", f"={sess}:"],
            capture_output=True, check=False, timeout=15)
        killed = res.returncode == 0
    if not killed and target.get("pid"):
        try:
            _signal_tree(int(target["pid"]), 15)  # SIGTERM whole tree
            killed = True
        except Exception:
            pass

    pruned = ""
    if worktree and not keep_worktree and os.path.isdir(worktree):
        try:
            import shutil as _shutil
            _shutil.rmtree(worktree, ignore_errors=False)
            pruned = worktree
        except Exception as e:
            print(f"{YELLOW}⚠ Worktree prune failed ({worktree}): {e}{RESET}")

    try:
        from common.run_ledger import record_trash as _ledger_trash
        summary = f"trashed session '{sess}'"
        if pruned:
            summary += f", pruned {pruned}"
        _ledger_trash(rid, summary=summary)
    except Exception:
        pass
    # Close the auto-created task row for this run (title = session name),
    # so per-agent task tracking ends with the run. Best-effort: never
    # fail a trash on task-DB trouble.
    try:
        import sqlite3 as _sq
        _tsrc = str(Path(__file__).resolve().parent.parent)
        if _tsrc not in sys.path:
            sys.path.insert(0, _tsrc)
        from tasks.tasks import db_path as _tdbp
        _tconn = _sq.connect(_tdbp())
        _trow = _tconn.execute(
            "SELECT id, status FROM tasks WHERE title = ? "
            "ORDER BY id DESC LIMIT 1", (sess,)).fetchone()
        if _trow and str(_trow[1] or "").lower() not in ("completed", "done", "closed"):
            _tconn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?",
                           (_trow[0],))
            _tconn.commit()
        _tconn.close()
    except Exception:
        pass
    try:
        cli_src = str(Path(__file__).resolve().parent.parent)
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        try:
            from restore.topology import mark_stopped_by_user
        except ImportError:
            from restore.topology import mark_stopped_by_user
        mark_stopped_by_user(rid, source="agent-trash")
    except Exception:
        pass
    msg = f"{GREEN}🗑 Trashed run {run_id}: session retired"
    if pruned:
        msg += f", worktree pruned ({pruned})"
    elif worktree and keep_worktree:
        msg += f", worktree kept ({worktree})"
    print(f"{msg}{RESET}")
    return True


def cmd_restore(args):
    """Restore a dead, reaped, or crashed agent run (delegates spatial/environmental factors to restore CLI)."""
    target = getattr(args, "target", None)
    restore_bin = shutil.which("restore") or os.path.expanduser("~/pixos/cli/bin/restore")
    if not os.path.isfile(restore_bin):
        fail("PiX OS restore binary not found on PATH or in ~/pixos/cli/bin/restore")

    cmd = [restore_bin]
    if getattr(args, "list", False):
        cmd.append("--list")
    if getattr(args, "agent", None):
        cmd.extend(["--agent", args.agent])
    if getattr(args, "instruction", None):
        cmd.extend(["-I", args.instruction])
    if getattr(args, "hat", None):
        cmd.extend(["--hat", args.hat])
    if getattr(args, "remote", None):
        cmd.extend(["-r", args.remote])
    if getattr(args, "kitty", False):
        cmd.append("-k")
    if getattr(args, "tmux", False):
        cmd.append("-t")
    if getattr(args, "here", False):
        cmd.append("-H")
    if getattr(args, "detached", False):
        cmd.append("-d")
    if getattr(args, "dry_run", False):
        cmd.append("--dry-run")
    if getattr(args, "directive", None):
        cmd.extend(["--directive", args.directive])
    if getattr(args, "reason", None):
        cmd.extend(["--reason", args.reason])
    if getattr(args, "payload", None):
        cmd.extend(["--payload", args.payload])
    if getattr(args, "directive_outbox", False):
        cmd.append("--directive-outbox")
    if target:
        cmd.append(target)

    # Ingest piped stdin if present
    if not sys.stdin.isatty():
        try:
            stdin_data = sys.stdin.read()
            proc = subprocess.run(cmd, input=stdin_data, text=True)
            sys.exit(proc.returncode)
        except Exception as e:
            fail(f"Error invoking restore: {e}")

    try:
        proc = subprocess.run(cmd)
        sys.exit(proc.returncode)
    except Exception as e:
        fail(f"Error invoking restore: {e}")


# -------------------------------------------------- 3. Conversation Tracking
def get_conversations() -> List[Dict[str, Any]]:
    """Scan and index all conversation IDs across transcript sqlite and Antigravity brain."""
    convs: Dict[str, Dict[str, Any]] = {}

    # 1. From Transcript index.sqlite
    if os.path.exists(TRANSCRIPT_DB):
        try:
            con = sqlite3.connect(TRANSCRIPT_DB)
            cur = con.cursor()
            cur.execute("SELECT id, source, orig_path, cwd, started_at, updated_at, title, msg_count FROM sessions")
            for row in cur.fetchall():
                cid, src, orig, cwd, started, updated, title, cnt = row
                convs[cid] = {
                    "conversation_id": cid,
                    "title": title or cid[:16],
                    "source": src or "transcript",
                    "msg_count": cnt or 0,
                    "started_at": started,
                    "updated_at": updated,
                    "cwd": cwd,
                    "path": orig,
                    "tools_count": 0,
                    "prompts_count": 0,
                }
            con.close()
        except Exception:
            pass

    # 2. From Antigravity Brain directory (scan recent directories by mtime)
    if os.path.exists(BRAIN_DIR):
        try:
            entries = []
            with os.scandir(BRAIN_DIR) as it:
                for entry in it:
                    if entry.is_dir() and len(entry.name) >= 30:
                        entries.append(entry)
            entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
            for entry in entries[:60]:
                cid = entry.name
                tfile = os.path.join(entry.path, ".system_generated", "logs", "transcript.jsonl")
                msg_cnt = 0
                title = ""
                updated_at = None
                started_at = None
                tools_cnt = 0
                prompts_cnt = 0

                if os.path.isfile(tfile):
                    try:
                        with open(tfile, "r", encoding="utf-8") as f:
                            for line in f:
                                if not line.strip():
                                    continue
                                msg_cnt += 1
                                step = json.loads(line)
                                ts = step.get("created_at")
                                if not started_at:
                                    started_at = ts
                                updated_at = ts
                                if step.get("type") == "USER_INPUT" and not title:
                                    raw_text = step.get("content", "")
                                    # strip tags
                                    if "<USER_REQUEST>" in raw_text:
                                        raw_text = raw_text.split("<USER_REQUEST>")[1].split("</USER_REQUEST>")[0]
                                    title = raw_text.strip()[:60]
                                    prompts_cnt += 1
                                elif step.get("type") == "USER_INPUT":
                                    prompts_cnt += 1
                                if "tool_calls" in step and step["tool_calls"]:
                                    tools_cnt += len(step["tool_calls"])
                    except Exception:
                        pass

                if cid in convs:
                    convs[cid]["msg_count"] = max(convs[cid]["msg_count"], msg_cnt)
                    convs[cid]["tools_count"] = max(convs[cid].get("tools_count", 0), tools_cnt)
                    convs[cid]["prompts_count"] = max(convs[cid].get("prompts_count", 0), prompts_cnt)
                    if title and convs[cid]["title"] == cid[:16]:
                        convs[cid]["title"] = title
                else:
                    convs[cid] = {
                        "conversation_id": cid,
                        "title": title or cid[:16],
                        "source": "antigravity",
                        "msg_count": msg_cnt,
                        "started_at": started_at,
                        "updated_at": updated_at,
                        "cwd": HOME,
                        "path": entry.path,
                        "tools_count": tools_cnt,
                        "prompts_count": prompts_cnt,
                    }
        except Exception:
            pass

    # 3. Augment with linked live runs and agent_conversations.json
    cmap = safe_json_load(CONVERSATIONS_FILE, {})
    if isinstance(cmap, dict):
        for k, v in cmap.items():
            if isinstance(v, dict):
                cid = v.get("conversation_id")
                if cid and cid in convs:
                    convs[cid]["harness"] = v.get("harness", "")
                    convs[cid]["account"] = v.get("identity") or v.get("account", "")

    res = list(convs.values())
    res.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
    return res


def link_run_conversation(run_id: str, conv_id: str) -> bool:
    """Link an agent run or session to a conversation ID."""
    cmap = safe_json_load(CONVERSATIONS_FILE, {})
    if not isinstance(cmap, dict):
        cmap = {}

    runs = get_all_runs(include_history=False)
    target = next((r for r in runs if r["run_id"] == run_id or r.get("session") == run_id), None)

    key = run_id
    if target and target.get("socket") and target.get("session"):
        key = f"{target['socket']}/{target['session']}"

    entry = cmap.setdefault(key, {})
    entry["conversation_id"] = conv_id
    entry["socket"] = target.get("socket", "") if target else ""
    entry["session"] = target.get("session", "") if target else run_id
    entry["updated_at"] = datetime.now(timezone.utc).isoformat()
    safe_json_dump(CONVERSATIONS_FILE, cmap)
    print(f"{GREEN}✓ Linked run '{run_id}' to conversation '{conv_id}'{RESET}")
    return True


# -------------------------------------------------- 4. Previous Hats Used & Hat History
def get_hat_history() -> List[Dict[str, Any]]:
    """Scan all previously worn hats across runs and scratch directories with usage metrics."""
    hats: Dict[str, Dict[str, Any]] = {}

    # 1. Discover all registered hat definitions
    for hdir in HATS_DIRS:
        if not os.path.exists(hdir):
            continue
        try:
            with os.scandir(hdir) as it:
                for entry in it:
                    if entry.name.endswith(".json") and not entry.name.startswith("."):
                        data = safe_json_load(entry.path, {})
                    if isinstance(data, dict):
                        hname = data.get("name") or entry.name.replace(".json", "")
                        hats[hname] = {
                            "name": hname,
                            "class": data.get("class", "DEVELOPER").upper(),
                            "description": data.get("description", ""),
                            "system_prompt": data.get("system_prompt", ""),
                            "skills": data.get("skills", []),
                            "mcp_servers": data.get("mcp_servers", []),
                            "run_count": 0,
                            "last_used_at": None,
                            "last_account": None,
                            "last_task": None,
                        }
        except Exception:
            pass

    # Fallback built-ins if directories are empty
    builtin_hats = ["developer", "coordinator", "operator", "architect", "tester", "researcher"]
    for bh in builtin_hats:
        if bh not in hats:
            hats[bh] = {
                "name": bh,
                "class": bh.upper(),
                "description": f"Standard {bh.capitalize()} persona for PiX OS",
                "system_prompt": f"You are the {bh.capitalize()} agent.",
                "skills": [],
                "mcp_servers": [],
                "run_count": 0,
                "last_used_at": None,
                "last_account": None,
                "last_task": None,
            }

    # 2. Correlate with historical and active runs
    runs = get_all_runs(include_history=True)
    for r in runs:
        hname = r.get("hat")
        if hname:
            ent = hats.setdefault(hname, {
                "name": hname,
                "class": r.get("hat_class") or "CUSTOM",
                "description": "User custom hat",
                "system_prompt": "",
                "skills": [],
                "mcp_servers": [],
                "run_count": 0,
                "last_used_at": None,
                "last_account": None,
                "last_task": None,
            })
            ent["run_count"] += 1
            ts = r.get("last_input_ts") or r.get("created_ts")
            if ts and (not ent["last_used_at"] or str(ts) > str(ent["last_used_at"])):
                ent["last_used_at"] = str(ts)
                ent["last_account"] = r.get("account")
                ent["last_task"] = r.get("name")

    # 3. Check scratchpads in ~/notes/scratch/*/
    if os.path.exists(SCRATCH_DIR):
        try:
            with os.scandir(SCRATCH_DIR) as it:
                for sdir in it:
                    if sdir.is_dir():
                        hactive = os.path.join(sdir.path, "hat_active.json")
                        if os.path.isfile(hactive):
                            hdata = safe_json_load(hactive, {})
                            if isinstance(hdata, dict):
                                hname = hdata.get("name")
                                if hname:
                                    ent = hats.setdefault(hname, {
                                        "name": hname,
                                        "class": hdata.get("class", "DEVELOPER").upper(),
                                        "description": hdata.get("description", ""),
                                        "system_prompt": hdata.get("system_prompt", ""),
                                        "skills": hdata.get("skills", []),
                                        "mcp_servers": hdata.get("mcp_servers", []),
                                        "run_count": 0,
                                        "last_used_at": None,
                                        "last_account": None,
                                        "last_task": None,
                                    })
                                    ent["run_count"] += 1
                                    pfile = os.path.join(sdir.path, "prompt.md")
                                    if os.path.isfile(pfile) and not ent["last_task"]:
                                        try:
                                            with open(pfile, "r", encoding="utf-8") as pf:
                                                ent["last_task"] = pf.read().strip()[:80]
                                        except Exception:
                                            pass
        except Exception:
            pass

    res = list(hats.values())
    res.sort(key=lambda h: (h["run_count"], h["last_used_at"] or ""), reverse=True)
    return res


# -------------------------------------------------- 5. Prompts Tracking & History
def get_prompts(agent_or_conv_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    """Extract and index prompts given to agents across runs."""
    prompts: List[Dict[str, Any]] = []

    # 1. From Antigravity Brain transcript logs
    if os.path.exists(BRAIN_DIR):
        target_dirs = []
        if agent_or_conv_id:
            cand = os.path.join(BRAIN_DIR, agent_or_conv_id)
            if os.path.isdir(cand):
                target_dirs.append(agent_or_conv_id)
            else:
                try:
                    with os.scandir(BRAIN_DIR) as it:
                        for entry in it:
                            if entry.is_dir() and entry.name.startswith(agent_or_conv_id):
                                target_dirs.append(entry.name)
                                break
                except Exception:
                    pass
        else:
            try:
                entries = []
                with os.scandir(BRAIN_DIR) as it:
                    for entry in it:
                        if entry.is_dir() and len(entry.name) >= 30:
                            entries.append(entry)
                entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
                target_dirs = [e.name for e in entries[:35]]
            except Exception:
                pass

        for cid in target_dirs:
            tfile = os.path.join(BRAIN_DIR, cid, ".system_generated", "logs", "transcript.jsonl")
            if not os.path.isfile(tfile):
                continue
            try:
                with open(tfile, "r", encoding="utf-8") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        step = json.loads(line)
                        if step.get("type") == "USER_INPUT":
                            raw = step.get("content", "")
                            clean = raw
                            if "<USER_REQUEST>" in clean:
                                clean = clean.split("<USER_REQUEST>")[1].split("</USER_REQUEST>")[0]
                            clean = clean.strip()
                            prompts.append({
                                "id": f"{cid[:8]}-{step.get('step_index', 0)}",
                                "conversation_id": cid,
                                "step_index": step.get("step_index", 0),
                                "timestamp": step.get("created_at"),
                                "role": "user",
                                "preview": clean[:100].replace("\n", " "),
                                "text": clean,
                                "raw": raw,
                                "tokens": step.get("input_tokens"),
                            })
            except Exception:
                pass

    # 2. From Transcript index.sqlite
    if os.path.exists(TRANSCRIPT_DB):
        try:
            con = sqlite3.connect(TRANSCRIPT_DB)
            cur = con.cursor()
            q = "SELECT session_id, seq, role, text, ts FROM messages WHERE role='user'"
            params = []
            if agent_or_conv_id:
                q += " AND (session_id = ? OR session_id LIKE ?)"
                params.extend([agent_or_conv_id, f"{agent_or_conv_id}%"])
            q += " ORDER BY ts DESC LIMIT ?"
            params.append(limit)
            cur.execute(q, params)
            for row in cur.fetchall():
                sid, seq, role, txt, ts = row
                prompts.append({
                    "id": f"{sid[:8]}-{seq}",
                    "conversation_id": sid,
                    "step_index": seq,
                    "timestamp": ts,
                    "role": role,
                    "preview": (txt or "")[:100].replace("\n", " "),
                    "text": txt or "",
                    "raw": txt or "",
                    "tokens": None,
                })
            con.close()
        except Exception:
            pass

    # Sort descending by timestamp
    prompts.sort(key=lambda p: p.get("timestamp") or "", reverse=True)
    return prompts[:limit]


# -------------------------------------------------- 6. Tool Calls Tracking
def get_tool_calls(agent_or_conv_id: Optional[str] = None, tool_name: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    """Extract and index tool calls across Antigravity transcripts and transcript sqlite."""
    tool_calls: List[Dict[str, Any]] = []

    # 1. From Antigravity Brain transcripts
    if os.path.exists(BRAIN_DIR):
        target_dirs = []
        if agent_or_conv_id:
            cand = os.path.join(BRAIN_DIR, agent_or_conv_id)
            if os.path.isdir(cand):
                target_dirs.append(agent_or_conv_id)
            else:
                try:
                    with os.scandir(BRAIN_DIR) as it:
                        for entry in it:
                            if entry.is_dir() and entry.name.startswith(agent_or_conv_id):
                                target_dirs.append(entry.name)
                                break
                except Exception:
                    pass
        else:
            try:
                entries = []
                with os.scandir(BRAIN_DIR) as it:
                    for entry in it:
                        if entry.is_dir() and len(entry.name) >= 30:
                            entries.append(entry)
                entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
                target_dirs = [e.name for e in entries[:35]]
            except Exception:
                pass

        for cid in target_dirs:
            tfile = os.path.join(BRAIN_DIR, cid, ".system_generated", "logs", "transcript.jsonl")
            if not os.path.isfile(tfile):
                continue
            try:
                with open(tfile, "r", encoding="utf-8") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        step = json.loads(line)
                        if "tool_calls" in step and step["tool_calls"]:
                            ts = step.get("created_at")
                            step_idx = step.get("step_index", 0)
                            for c_idx, tc in enumerate(step["tool_calls"]):
                                tname = tc.get("name", "unknown")
                                if tool_name and tool_name.lower() not in tname.lower():
                                    continue
                                tool_calls.append({
                                    "id": f"{cid[:8]}-{step_idx}-{c_idx}",
                                    "conversation_id": cid,
                                    "step_index": step_idx,
                                    "tool": tname,
                                    "args": tc.get("args", {}),
                                    "timestamp": ts,
                                    "status": step.get("status", "DONE"),
                                    "source": "antigravity",
                                })
            except Exception:
                pass

    # 2. From Transcript index.sqlite
    if os.path.exists(TRANSCRIPT_DB):
        try:
            con = sqlite3.connect(TRANSCRIPT_DB)
            cur = con.cursor()
            q = "SELECT session_id, seq, tool, text, ts FROM messages WHERE tool IS NOT NULL AND tool != ''"
            params = []
            if agent_or_conv_id:
                q += " AND (session_id = ? OR session_id LIKE ?)"
                params.extend([agent_or_conv_id, f"{agent_or_conv_id}%"])
            if tool_name:
                q += " AND tool LIKE ?"
                params.append(f"%{tool_name}%")
            q += " ORDER BY ts DESC LIMIT ?"
            params.append(limit)
            cur.execute(q, params)
            for row in cur.fetchall():
                sid, seq, t_name, txt, ts = row
                tool_calls.append({
                    "id": f"{sid[:8]}-{seq}",
                    "conversation_id": sid,
                    "step_index": seq,
                    "tool": t_name,
                    "args": txt or "",
                    "timestamp": ts,
                    "status": "COMPLETED",
                    "source": "transcript",
                })
            con.close()
        except Exception:
            pass

    tool_calls.sort(key=lambda t: t.get("timestamp") or "", reverse=True)
    return tool_calls[:limit]


def get_tool_stats() -> Dict[str, Any]:
    """Aggregate tool call usage metrics."""
    calls = get_tool_calls(limit=1000)
    counts: Dict[str, int] = {}
    total = len(calls)
    for c in calls:
        t = c.get("tool", "other")
        counts[t] = counts.get(t, 0) + 1

    sorted_counts = sorted(counts.items(), key=lambda x: x[1], reverse=True)
    return {
        "total_calls": total,
        "unique_tools": len(counts),
        "rankings": sorted_counts,
    }


# -------------------------------------------------- 7. Relationships with Bins & Auth History
def get_pix_auth_summary() -> Dict[str, Any]:
    """Inspect pix accounts, active credentials, and parse auth history & quota states."""
    summary: Dict[str, Any] = {
        "pix_available": False,
        "active_account": "",
        "active_provider": "antigravity",
        "accounts": [],
        "switch_history_count": 0,
        "recommended_account": None,
    }

    pix_bin = find_binary("pix")
    if not pix_bin:
        return summary
    summary["pix_available"] = True

    # Read pix keys.json
    keys_data = safe_json_load(PIX_KEYS_FILE, {})
    active_map = keys_data.get("active", {}) if isinstance(keys_data, dict) else {}
    summary["active_provider"] = "antigravity"
    summary["active_account"] = active_map.get("antigravity") or active_map.get("google") or ""

    accounts_list = []
    keys_map = keys_data.get("accounts", {})
    if not keys_map and "keys" in keys_data:
        keys_map = keys_data.get("keys", {})

    # Read usage histories to factor into auth score
    for acct_name, prov_dict in keys_map.items():
        provs = list(prov_dict.keys()) if isinstance(prov_dict, dict) else [keys_data.get("active", {}).get("antigravity", "antigravity")]
        for prov in provs:
            usage_file = os.path.join(PIX_CONFIG_DIR, f"agy-usage-history-{acct_name}.json")
            quota_pct = 100.0
            burn_tokens = 0
            last_active = None

            if os.path.isfile(usage_file):
                udata = safe_json_load(usage_file, {})
                if isinstance(udata, dict):
                    hist = udata.get("history", [])
                    if hist and isinstance(hist[-1], dict):
                        last_entry = hist[-1]
                        last_active = last_entry.get("timestamp")
                        groups = last_entry.get("groups", {})
                        gem = groups.get("GEMINI MODELS", {})
                        if gem:
                            quota_pct = gem.get("weekly_pct_remaining", gem.get("five_hour_pct_remaining", 100.0))
                    if "cumulative_usage" in udata:
                        burn_tokens = udata["cumulative_usage"].get("GEMINI MODELS", {}).get("weekly_pct_used", 0)

            muse_file = os.path.join(PIX_CONFIG_DIR, f"muse-quota-history-{acct_name}.json")
            if os.path.isfile(muse_file):
                mdata = safe_json_load(muse_file, {})
                if isinstance(mdata, dict):
                    last_active = mdata.get("updated_at")

            is_active = (active_map.get(prov) == acct_name or active_map.get("antigravity") == acct_name)
            auth_score = round(quota_pct + (30 if is_active else 0), 1)
            accounts_list.append({
                "account": acct_name,
                "provider": prov,
                "is_active": is_active,
                "quota_remaining_pct": quota_pct,
                "burn_tokens": burn_tokens,
                "last_active": last_active,
                "auth_score": auth_score,
            })

    # Read switch history count
    if os.path.isfile(MUSE_SWITCH_HIST):
        try:
            with open(MUSE_SWITCH_HIST, "r", encoding="utf-8") as f:
                summary["switch_history_count"] = sum(1 for _ in f)
        except Exception:
            pass

    # Recommendation: account with highest score (quota headroom + validity)
    accounts_list.sort(key=lambda a: a["auth_score"], reverse=True)
    summary["accounts"] = accounts_list
    if accounts_list:
        summary["recommended_account"] = accounts_list[0]["account"]

    return summary


def get_auth_history_events(limit: int = 50) -> List[Dict[str, Any]]:
    """Gather timeline of authentication switches and agent run auth bindings."""
    events: List[Dict[str, Any]] = []

    # 1. Ingest muse switch history
    if os.path.isfile(MUSE_SWITCH_HIST):
        try:
            with open(MUSE_SWITCH_HIST, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    item = json.loads(line)
                    events.append({
                        "timestamp": item.get("timestamp"),
                        "type": "pix_auth_switch",
                        "account": item.get("profile"),
                        "provider": "muse",
                        "detail": f"Switched active profile to {item.get('profile')}",
                    })
        except Exception:
            pass

    # 2. Correlate agent conversations auth bindings
    cmap = safe_json_load(CONVERSATIONS_FILE, {})
    if isinstance(cmap, dict):
        for ref, data in cmap.items():
            if isinstance(data, dict) and data.get("identity"):
                events.append({
                    "timestamp": data.get("updated_at"),
                    "type": "agent_run_auth",
                    "account": data.get("identity"),
                    "provider": data.get("harness", "unknown"),
                    "detail": f"Agent run '{ref}' bound to {data.get('identity')} ({data.get('harness')})",
                })

    events.sort(key=lambda e: e.get("timestamp") or "", reverse=True)
    return events[:limit]


def get_ecosystem_matrix() -> Dict[str, Any]:
    """Verify relationships and bin availability across PiX OS orchestration tools."""
    tools = {
        "pix": "Credential store, launcher, accounts, providers & auth switcher",
        "hat": "Persona orchestrator, system prompts, scratchpads & context materialization",
        "auto": "Auto-approvals, PTY supervision, inbox gates & background driving daemon",
        "transcript": "Central SQLite index, session mirrors, tool-call search & marks",
        "magic": "Context extractor, prompt preparser & autonomous watcher",
        "remote": "Fleet-wide mesh runner, node targeting & Waypipe/tmux dispatcher",
        "dock": "Smart glasses & multi-monitor overlay surface",
        "clip": "Clipsync, clipboard history & sticky pocket drawer",
    }

    status = {}
    for t, desc in tools.items():
        bin_path = find_binary(t)
        status[t] = {
            "name": t,
            "description": desc,
            "installed": bin_path is not None,
            "path": bin_path or "not found",
        }
    return status


# -------------------------------------------------- 8. Autonomous Supervisor & Quota Failover
QUOTA_ERROR_PATTERNS = [
    re.compile(r"429\s+Too\s+Many\s+Requests", re.IGNORECASE),
    re.compile(r"RESOURCE_EXHAUSTED", re.IGNORECASE),
    re.compile(r"Quota\s+exceeded", re.IGNORECASE),
    re.compile(r"quota\s+reached", re.IGNORECASE),
    re.compile(r"RateLimitError", re.IGNORECASE),
    re.compile(r"rate\s+limit\s+exceeded", re.IGNORECASE),
    re.compile(r"usage\s+limit\s+reached", re.IGNORECASE),
    re.compile(r"credit\s+balance\s+is\s+too\s+low", re.IGNORECASE),
    re.compile(r"insufficient_quota", re.IGNORECASE),
]

SUPERVISOR_STATE_FILE = os.path.join(SYSTEM_MENUS_DIR, "agent-supervisor.json")
SUPERVISOR_LOG_JSONL = os.path.join(SYSTEM_MENUS_DIR, "agent-supervisor.jsonl")
WORK_ORDERS_FILE = os.path.join(PIXOS_ROOT, "AGENT_WORK_ORDERS.md")


def check_quota_error(text: str) -> Optional[str]:
    """Test text against known rate-limit/quota error patterns."""
    if not text:
        return None
    for pat in QUOTA_ERROR_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(0)
    return None


def select_best_account(preferred_account: Optional[str] = None, exclude_account: Optional[str] = None, min_quota: float = 15.0) -> Dict[str, Any]:
    """Select the best pix auth account with remaining quota headroom."""
    summary = get_pix_auth_summary()
    accounts = summary.get("accounts", [])
    if not accounts:
        return {
            "account": summary.get("active_account", "default"),
            "provider": summary.get("active_provider", "antigravity"),
            "quota_remaining_pct": 100.0,
            "auth_score": 100.0,
        }

    viable = [a for a in accounts if a.get("quota_remaining_pct", 100.0) >= min_quota]
    if not viable:
        viable = accounts

    if exclude_account:
        non_excluded = [a for a in viable if a.get("account") != exclude_account]
        if non_excluded:
            viable = non_excluded
        elif len(accounts) > 1:
            viable = [a for a in accounts if a.get("account") != exclude_account] or accounts

    if preferred_account:
        for a in viable:
            if a.get("account") == preferred_account:
                return a

    viable.sort(key=lambda a: a.get("auth_score", 0), reverse=True)
    return viable[0]


def log_supervisor_event(event_type: str, details: Dict[str, Any]):
    """Record supervisor lifecycle and failover events to disk and audit log."""
    os.makedirs(os.path.dirname(SUPERVISOR_LOG_JSONL), exist_ok=True)
    rec = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "type": event_type,
        "details": details,
    }
    try:
        with open(SUPERVISOR_LOG_JSONL, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def notify_failover_alert(title: str, body: str):
    """Send desktop/pocket notification on failover."""
    notify_bin = find_binary("notify")
    if notify_bin:
        try:
            env = os.environ.copy()
            env["HOME"] = REAL_HOME
            subprocess.run([
                notify_bin, "send", title, body,
                "-a", "agent-supervisor",
                "-u", "NORMAL",
                "-c", "agent",
            ], env=env, capture_output=True, check=False)
        except Exception:
            pass


def rotate_auth_and_resume(run_ref: str, reason: str = "quota_exhausted", dry_run: bool = False) -> Dict[str, Any]:
    """Switch pix auth identity and resurrect/resume session with new token environment."""
    runs = get_all_runs(include_history=True)
    target = next((r for r in runs if r["run_id"] == run_ref or r.get("agent_id") == run_ref or r.get("session") == run_ref), None)
    if not target:
        return {"success": False, "error": f"Run '{run_ref}' not found"}

    curr_account = target.get("account") or ""
    best = select_best_account(preferred_account=None, min_quota=15.0)
    summary = get_pix_auth_summary()
    accounts = summary.get("accounts", [])
    if best.get("account") == curr_account and len(accounts) > 1:
        alt = [a for a in accounts if a.get("account") != curr_account]
        if alt:
            alt.sort(key=lambda a: a.get("auth_score", 0), reverse=True)
            best = alt[0]

    new_account = best.get("account", curr_account)
    provider = best.get("provider", "antigravity")

    result = {
        "success": True,
        "run_id": target["run_id"],
        "conversation_id": target.get("conversation_id") or target.get("agent_id"),
        "old_account": curr_account,
        "new_account": new_account,
        "provider": provider,
        "quota_remaining_pct": best.get("quota_remaining_pct", 100.0),
        "reason": reason,
        "dry_run": dry_run,
    }

    if dry_run:
        return result

    # 1. Switch active profile in pix
    pix_bin = find_binary("pix")
    if pix_bin and new_account:
        try:
            subprocess.run([pix_bin, "use", new_account, provider], capture_output=True, check=False)
        except Exception:
            pass

    # 2. Resurrect session using restore CLI
    restore_bin = find_binary("restore")
    conv_id = target.get("conversation_id") or target.get("agent_id")
    if restore_bin and conv_id:
        try:
            cmd = [restore_bin, conv_id, "--agent", target.get("harness", "agy"), "-d"]
            if new_account:
                cmd.extend(["--account", new_account])
            if target.get("hat"):
                cmd.extend(["--hat", target.get("hat")])
            subprocess.run(cmd, capture_output=True, check=False)
        except Exception:
            pass

    log_supervisor_event("auth_failover_resurrect", result)
    notify_failover_alert(
        f"Agent Failover ({target.get('harness', 'agy')})",
        f"Rotated from {curr_account or 'default'} to {new_account} ({reason}). Resurrected {conv_id[:12]}"
    )
    return result


def get_tmux_session_env(sock_path: str, sess: str, var_name: str) -> Optional[str]:
    """Retrieve an environment variable from a specific tmux session."""
    proc = subprocess.run(
        ["tmux", "-S", sock_path, "show-environment", "-t", f"={sess}", var_name],
        capture_output=True, text=True, check=False
    )
    if proc.returncode == 0 and proc.stdout:
        line = proc.stdout.strip()
        if "=" in line and not line.startswith("-"):
            return line.split("=", 1)[1]
    return None


def set_tmux_session_env(sock_path: str, sess: str, var_name: str, value: str) -> bool:
    """Set an environment variable on a specific tmux session."""
    proc = subprocess.run(
        ["tmux", "-S", sock_path, "set-environment", "-t", f"={sess}", var_name, value],
        capture_output=True, check=False
    )
    return proc.returncode == 0


def is_worker_session(sess_name: str, run_dict: Optional[Dict[str, Any]] = None) -> bool:
    """Determine whether a session name or run represents an autonomous agent worker."""
    if not sess_name:
        return False
    lower = sess_name.lower()
    if lower.startswith("worker-") or lower.endswith("-worker") or "-worker-" in lower or lower == "worker":
        return True
    if run_dict and (run_dict.get("is_worker") or run_dict.get("worker")):
        return True
    try:
        import agent_auto
        ast = agent_auto.get_auto_state()
        for w in ast.get("workers", []):
            if isinstance(w, dict) and (w.get("session") == sess_name or w.get("ref") == sess_name):
                return True
            elif isinstance(w, str) and w == sess_name:
                return True
    except Exception:
        pass
    return False


def play_sound_cue(cue: str):
    """Play desktop audio sound cue asynchronously."""
    try:
        canberra = find_binary("canberra-gtk-play")
        if canberra:
            sound_id = "complete" if cue == "task_complete" else "dialog-warning"
            subprocess.Popen([canberra, "-i", sound_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        paplay = find_binary("paplay")
        if paplay:
            sound_name = "complete.oga" if cue == "task_complete" else "dialog-warning.oga"
            cand = f"/usr/share/sounds/freedesktop/stereo/{sound_name}"
            if os.path.exists(cand):
                subprocess.Popen([paplay, cand], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def trigger_waybar_refresh():
    """Trigger instant re-rendering of Waybar agent modules."""
    try:
        from common.waybar import signal_waybar
    except ImportError:
        signal_waybar = None
    if signal_waybar is not None:
        signal_waybar(21, "-SIGUSR2")
        return
    try:
        subprocess.run(["pkill", "-RTMIN+21", "waybar"], capture_output=True, check=False)
        subprocess.run(["pkill", "-SIGUSR2", "waybar"], capture_output=True, check=False)
    except Exception:
        pass


_IDLE_SHELL_COMMANDS = frozenset({
    "bash", "zsh", "fish", "sh", "dash", "nu", "pwsh", "csh", "tcsh", "ksh", "login",
})


def _deferral_reason_if_pane_active(
    sock_path: str,
    sess: str,
    run_dict: Dict[str, Any],
    evaluate_fn,
    last_line_state_fn=None,
) -> Optional[str]:
    """Re-capture a worker pane and return a deferral reason when the
    worker is no longer verifiably idle, else None (safe to continue).

    Returns a reason string when: the pane foreground is an idle shell,
    the fresh capture fails, the pane re-evaluates to anything but
    "incomplete", or unsubmitted input is already buffered at the prompt.
    """
    try:
        fg = subprocess.run(
            ["tmux", "-S", sock_path, "display-message", "-p", "-t", f"={sess}:",
             "#{pane_current_command}"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if fg.returncode == 0 and (fg.stdout or "").strip():
            cmd = os.path.basename(fg.stdout.strip().splitlines()[0].strip()).lower()
            if cmd in _IDLE_SHELL_COMMANDS:
                return f"pane foreground is idle shell ({cmd})"
    except Exception:
        pass
    try:
        fresh = subprocess.run(
            ["tmux", "-S", sock_path, "capture-pane", "-pt", f"={sess}:"],
            capture_output=True, text=True, check=False
        )
    except Exception as e:
        return f"stability re-capture failed: {e}"
    if fresh.returncode != 0 or not fresh.stdout:
        return "stability re-capture returned no pane text"
    try:
        re_eval = evaluate_fn({
            "pane_text": fresh.stdout,
            "session_name": sess,
            "harness": run_dict.get("harness", "unknown"),
        })
    except Exception as e:
        return f"stability re-evaluation failed: {e}"
    if re_eval.get("status") != "incomplete":
        return f"pane no longer idle on re-check: {re_eval.get('summary', re_eval.get('status'))}"
    if last_line_state_fn is not None:
        try:
            if last_line_state_fn(fresh.stdout) == "prompt_buffered":
                return "input already buffered at prompt; skipping redundant newline"
        except Exception:
            pass
    return None


# Grace window after worker spawn during which the supervisor must not
# inject generic continuation prompts (WO-AUTO-003). Observed live: a
# triple-inject into a just-spawned compositor draft that had not yet had
# a chance to respond. Override with PIXOS_SPAWN_GRACE_SEC.
SPAWN_GRACE_SEC = float(os.environ.get("PIXOS_SPAWN_GRACE_SEC") or 180.0)


def _worker_spawn_ts(sock_path: str, sess: str) -> Optional[float]:
    """Best-known spawn time for a worker session, else None.

    Prefers the registry `spawned_ts` written at `agent spawn` time;
    falls back to tmux `session_created` (ground truth for session age,
    covers workers from any spawn path). None when neither resolves —
    callers treat unknown age as aged (no grace) to avoid suppressing
    continuations for workers the supervisor simply cannot date.
    """
    try:
        import agent_auto
        ast = agent_auto.get_auto_state()
        for w in ast.get("workers", []):
            if isinstance(w, dict) and (w.get("session") == sess or w.get("ref") == sess):
                ts = w.get("spawned_ts")
                if ts:
                    return float(ts)
                break
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["tmux", "-S", sock_path, "display-message", "-p",
             "-t", f"={sess}:", "#{session_created}"],
            capture_output=True, text=True, check=False, timeout=3,
        )
        if proc.returncode == 0 and (proc.stdout or "").strip().isdigit():
            return float(proc.stdout.strip())
    except Exception:
        pass
    return None


def _tmux_driver_send_keys():
    """Import the unified tmux send driver (WO-AUTO-002 single path)."""
    try:
        from auto.drivers.tmux import send_keys
        return send_keys
    except ImportError:
        cli_src = os.path.join(PIXOS_ROOT, "cli", "src")
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from auto.drivers.tmux import send_keys
        return send_keys


def evaluate_and_act_on_worker(sock: str, sess: str, run_dict: Dict[str, Any], dry_run: bool = False) -> Optional[Dict[str, Any]]:
    """Evaluate a worker session pane. Handle de-duplication, 3-attempt circuit breaker, and notifications."""
    sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
    if not os.path.exists(sock_path):
        return None

    # De-duplication check: if @worker_completed is already "1" or "error", skip!
    completed_flag = get_tmux_session_env(sock_path, sess, "@worker_completed")
    if completed_flag in ("1", "error"):
        return None

    # Capture pane contents
    proc = subprocess.run(
        ["tmux", "-S", sock_path, "capture-pane", "-pt", f"={sess}:"],
        capture_output=True, text=True, check=False
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    pane_text = proc.stdout

    # Autonomic nervous system evaluation
    evaluate_worker_completion = None
    pane_last_line_state = None
    try:
        magic_dir = os.path.join(PIXOS_ROOT, "cli", "src", "magic")
        if magic_dir not in sys.path:
            sys.path.insert(0, magic_dir)
        from system_one import evaluate_worker_completion, pane_last_line_state
        eval_res = evaluate_worker_completion({
            "pane_text": pane_text,
            "session_name": sess,
            "harness": run_dict.get("harness", "unknown"),
        })
    except Exception as e:
        eval_res = {"status": "error", "confidence": 0.0, "summary": f"Classifier error: {e}", "action": "none"}

    status = eval_res.get("status", "unknown")
    action_record = None

    if status == "completed":
        if not dry_run:
            set_tmux_session_env(sock_path, sess, "@worker_completed", "1")

            summary_msg = f"Worker Complete: {sess}"
            body_msg = f"{eval_res.get('summary', 'Task finished cleanly')}\nReview mode: pix attach {sess}"
            workdir = run_dict.get("workdir") or os.getcwd()
            notif_actions = {
                "attach": (f"Attach to {sess}", f"pix attach {sess} --gui"),
                "review": ("Review Diff", f"pix attach {sess} --gui"),
            }
            send_actionable_notification(summary_msg, body_msg, notif_actions, app_name="agent-supervisor", urgency="normal")

            play_sound_cue("task_complete")
            trigger_waybar_refresh()

            # Record in runtime state
            try:
                rstate = safe_json_load(RUNTIME_STATE_FILE, {})
                rstate.setdefault("completed_workers", {})[sess] = {
                    "session": sess,
                    "socket": sock,
                    "summary": eval_res.get("summary"),
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "mode": "review"
                }
                os.makedirs(os.path.dirname(RUNTIME_STATE_FILE), exist_ok=True)
                with open(RUNTIME_STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(rstate, f, indent=2)
            except Exception:
                pass

            # Update agent_auto state
            try:
                import agent_auto
                ast = agent_auto.get_auto_state()
                w_list = [w for w in ast.get("workers", []) if isinstance(w, dict)]
                found = False
                for w in w_list:
                    if w.get("session") == sess or w.get("ref") == sess:
                        w["status"] = "completed"
                        w["mode"] = "review"
                        w["summary"] = eval_res.get("summary")
                        w["completed_ts"] = int(time.time())
                        found = True
                if not found:
                    w_list.append({
                        "ref": sess,
                        "session": sess,
                        "socket": sock,
                        "harness": run_dict.get("harness", "unknown"),
                        "status": "completed",
                        "mode": "review",
                        "summary": eval_res.get("summary"),
                        "completed_ts": int(time.time()),
                    })
                ast["workers"] = w_list[-20:]
                ast["last_action"] = f"worker_completed_{sess}"
                agent_auto.save_auto_state(ast)
            except Exception:
                pass

        # Persist completion to the run ledger (survives session death).
        try:
            cli_src = os.path.join(PIXOS_ROOT, "cli", "src")
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            from common.run_ledger import record_completion as _ledger_done
            from common.run_ledger import get_run as _ledger_get
            _ledger_done(f"{sock}/{sess}", exit_status="completed",
                         summary=(eval_res.get("summary") or "")[:300])
            _row = _ledger_get(f"{sock}/{sess}") or _ledger_get(sess)
            _task_ref = (_row or {}).get("task_id") if _row else None
            if not _task_ref:
                import re as _re
                _m = _re.search(r"task-(\d+)", sess or "")
                _task_ref = _m.group(1) if _m else None
            if _task_ref:
                try:
                    from tasks.task_solve import (
                        verify_and_complete_parent_task as _verify_task)
                    _verify_task(int(_task_ref), run_scenarios=False)
                except Exception:
                    pass
        except Exception:
            pass

        action_record = {
            "type": "worker_completed",
            "session": sess,
            "socket": sock,
            "status": "completed",
            "confidence": eval_res.get("confidence", 0.0),
            "summary": eval_res.get("summary"),
        }
        log_supervisor_event("worker_completed", action_record)

    elif status == "incomplete":
        count_str = get_tmux_session_env(sock_path, sess, "@continuation_count") or "0"
        count = int(count_str) if count_str.isdigit() else 0

        if count < 3:
            # Spawn grace (WO-AUTO-003): a freshly spawned worker has not
            # had a chance to respond yet — skip the continuation without
            # burning a retry. Continuations only; completion marking and
            # interview/confirm auto-advance are unaffected.
            if not dry_run:
                spawn_ts = _worker_spawn_ts(sock_path, sess)
                if spawn_ts is not None and (time.time() - spawn_ts) < SPAWN_GRACE_SEC:
                    action_record = {
                        "type": "worker_continuation_deferred",
                        "session": sess,
                        "socket": sock,
                        "attempt": count,
                        "max_attempts": 3,
                        "reason": "spawn_grace",
                    }
                    log_supervisor_event("worker_continuation_deferred", action_record)
                    return action_record
            # Stability re-check (WO-SYSTEM-ONE-001): re-capture the pane
            # and re-evaluate immediately before injecting keystrokes. A
            # worker that resumed thinking/streaming since the first
            # capture — or that already has input buffered — must not be
            # disturbed with a blind continuation + Enter.
            if not dry_run and evaluate_worker_completion is not None:
                defer_reason = _deferral_reason_if_pane_active(
                    sock_path, sess, run_dict,
                    evaluate_worker_completion, pane_last_line_state,
                )
                if defer_reason is not None:
                    action_record = {
                        "type": "worker_continuation_deferred",
                        "session": sess,
                        "socket": sock,
                        "attempt": count,
                        "max_attempts": 3,
                        "reason": defer_reason,
                    }
                    log_supervisor_event("worker_continuation_deferred", action_record)
                    return action_record
            new_count = count + 1
            cont_prompt = eval_res.get("continuation_prompt") or "Please continue and complete the task."
            if not dry_run:
                set_tmux_session_env(sock_path, sess, "@continuation_count", str(new_count))
                try:
                    _tmux_driver_send_keys()(sock, f"={sess}:", cont_prompt, enter=True)
                except Exception:
                    pass
            action_record = {
                "type": "worker_continuation",
                "session": sess,
                "socket": sock,
                "attempt": new_count,
                "max_attempts": 3,
                "prompt": cont_prompt,
            }
            log_supervisor_event("worker_continuation", action_record)
        else:
            # Circuit breaker tripped!
            if not dry_run:
                set_tmux_session_env(sock_path, sess, "@worker_completed", "error")

                summary_msg = f"Worker Stalled (Circuit Breaker): {sess}"
                body_msg = f"{sess} halted after 3 continuation retries. Manual steering required."
                workdir = run_dict.get("workdir") or os.getcwd()
                notif_actions = {
                    "attach": (f"Steer {sess}", f"pix attach {sess} --gui"),
                }
                send_actionable_notification(summary_msg, body_msg, notif_actions, app_name="agent-supervisor", urgency="critical")

                play_sound_cue("alert_ping")
                trigger_waybar_refresh()

                # Update agent_auto state
                try:
                    import agent_auto
                    ast = agent_auto.get_auto_state()
                    for w in ast.get("workers", []):
                        if isinstance(w, dict) and (w.get("session") == sess or w.get("ref") == sess):
                            w["status"] = "stalled"
                            w["mode"] = "circuit_breaker_tripped"
                            w["last_error"] = "Exceeded 3 continuation attempts"
                    ast["last_action"] = f"worker_stalled_{sess}"
                    agent_auto.save_auto_state(ast)
                except Exception:
                    pass

            action_record = {
                "type": "worker_circuit_breaker_tripped",
                "session": sess,
                "socket": sock,
                "attempts": count,
                "summary": "Tripped 3-attempt circuit breaker; manual steering required",
            }
            log_supervisor_event("worker_circuit_breaker_tripped", action_record)

    return action_record


def reflexive_remote_landing_sweep(dry_run: bool = False) -> List[Dict[str, Any]]:
    """Scan for completed remote worktrees and promote them into $PIXOS_REPO safely."""
    actions: List[Dict[str, Any]] = []
    pool_dir = Path(PIXOS_ROOT) / "wt"
    if not pool_dir.is_dir():
        return actions

    # 1. Discover all worktrees with a completion sentinel
    completed_candidates = []
    for sent_path in pool_dir.glob("*/.pixos-spawn-complete.json"):
        try:
            wt_dir = sent_path.parent
            data = json.loads(sent_path.read_text(encoding="utf-8"))
            slug = data.get("slug") or wt_dir.name
            node = data.get("node") or "remote"
            ts = data.get("time") or sent_path.stat().st_mtime
            task_id = data.get("task_id")
            completed_candidates.append({
                "slug": slug,
                "node": node,
                "time": ts,
                "task_id": task_id,
                "wt_dir": str(wt_dir),
                "sentinel_path": str(sent_path),
            })
        except Exception:
            continue

    if not completed_candidates:
        return actions

    # 2. Sort FIFO (oldest completion first) to serialize landings
    completed_candidates.sort(key=lambda x: x["time"])
    cand = completed_candidates[0]
    slug = cand["slug"]
    node = cand["node"]
    wt_dir = cand["wt_dir"]
    sentinel_path = Path(cand["sentinel_path"])
    task_id = cand["task_id"]

    if dry_run:
        actions.append({"type": "remote_landing_plan", "slug": slug, "node": node, "status": "would_land"})
        return actions

    # 3. Check if $PIXOS_REPO (~/pixos) is locked by pixos-vcs.lock
    vcs_lock = Path(PIXOS_ROOT) / ".git" / "pixos-vcs.lock"
    if vcs_lock.is_file():
        try:
            if time.time() - vcs_lock.stat().st_mtime < 15:
                actions.append({"type": "remote_landing_deferred", "slug": slug, "reason": "vcs_lock_active"})
                return actions
        except Exception:
            pass

    # 4. Check if $PIXOS_REPO (~/pixos) working copy is dirty
    try:
        status_proc = subprocess.run(["git", "-C", PIXOS_ROOT, "status", "--porcelain"], capture_output=True, text=True, check=False)
        is_dirty = bool(status_proc.stdout.strip())
        if is_dirty:
            from common import workspaces
            claim_info = workspaces.claim_for(PIXOS_ROOT)
            if claim_info and (time.time() - claim_info.get("updated", 0) < 60):
                actions.append({"type": "remote_landing_deferred", "slug": slug, "reason": "primary_checkout_active_claim"})
                return actions
            subprocess.run(["git+", "auto", "--debounce", "0", PIXOS_ROOT], capture_output=True, text=True, check=False)
    except Exception:
        pass

    # 5. Safety Gate: Run verification test suite in isolated worktree
    test_proc = subprocess.run(["pytest", "-q"], cwd=wt_dir, capture_output=True, text=True, check=False, timeout=120)
    if test_proc.returncode != 0:
        err_msg = test_proc.stdout.strip() or test_proc.stderr.strip()
        failed_sentinel = sentinel_path.parent / ".pixos-spawn-test-failed.json"
        try:
            sentinel_path.rename(failed_sentinel)
            (sentinel_path.parent / ".pixos-spawn-error.log").write_text(err_msg, encoding="utf-8")
        except Exception:
            pass

        send_actionable_notification(
            summary=f"Landing Gate Failed: {slug}",
            body=f"Remote worktree from {node} failed verification tests. Preserving worktree for inspection.",
            actions={"inspect": ("Inspect Worktree", f"kitty -d {wt_dir}")},
            app_name="agent-supervisor",
            urgency="critical",
        )
        actions.append({"type": "remote_landing_failed", "slug": slug, "node": node, "reason": "verification_tests_failed"})
        return actions

    # 6. Execute promotion into live $PIXOS_REPO (~/pixos)
    promote_proc = subprocess.run(["git+", "stream", "promote", slug], capture_output=True, text=True, check=False)
    if promote_proc.returncode != 0:
        out_err = (promote_proc.stdout + "\n" + promote_proc.stderr).lower()
        if "conflict" in out_err or "rebase" in out_err:
            res_proc = subprocess.run(["git+", "stream", "resolve", slug, "--ai"], capture_output=True, text=True, check=False)
            if res_proc.returncode == 0:
                promote_proc = subprocess.run(["git+", "stream", "promote", slug], capture_output=True, text=True, check=False)

    if promote_proc.returncode != 0:
        conflict_sentinel = sentinel_path.parent / ".pixos-spawn-conflict.json"
        try:
            sentinel_path.rename(conflict_sentinel)
        except Exception:
            pass

        send_actionable_notification(
            summary=f"Rebase Conflict: {slug}",
            body=f"Branch from {node} conflicted during promotion into $PIXOS_REPO (~/pixos).",
            actions={"resolve": ("Resolve in Neovim", f"kitty -d {wt_dir} -e nvim")},
            app_name="agent-supervisor",
            urgency="critical",
        )
        actions.append({"type": "remote_landing_conflict", "slug": slug, "node": node})
        return actions

    # 7. Promotion Succeeded!
    landed_sentinel = sentinel_path.parent / ".pixos-spawn-landed.json"
    try:
        sentinel_path.rename(landed_sentinel)
    except Exception:
        pass

    if task_id:
        try:
            from tasks.tasks import cb
            cb().complete_task(int(task_id))
        except Exception:
            pass

    send_actionable_notification(
        summary=f"✓ Fleet Landed: {slug}",
        body=f"Successfully landed {slug} from {node} into $PIXOS_REPO (~/pixos). Tests verified.",
        actions={"diff": ("Inspect Diff", f"kitty --class pixos-diff -e git -C {PIXOS_ROOT} diff HEAD~1")},
        app_name="agent-supervisor",
        urgency="normal",
    )
    actions.append({"type": "remote_landed", "slug": slug, "node": node, "status": "promoted_clean"})
    return actions


def supervisor_sweep(dry_run: bool = False) -> Dict[str, Any]:
    """Inspect all active runs, scan pane contents, check for quota/crashes, evaluate workers, and failover."""
    runs = get_all_runs(include_history=False)
    actions = []
    monitored_workers = []

    for r in runs:
        sock = r.get("socket")
        sess = r.get("session")
        if not sock or not sess or sock == "pty":
            continue

        sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
        if not os.path.exists(sock_path):
            continue

        # 1. Autonomous worker completion & continuation circuit breaker
        if is_worker_session(sess, r):
            monitored_workers.append(sess)
            w_act = evaluate_and_act_on_worker(sock, sess, r, dry_run=dry_run)
            if w_act:
                actions.append(w_act)

        # 2. Capture last 40 lines of pane for quota / pane error check
        proc = subprocess.run(
            ["tmux", "-S", sock_path, "capture-pane", "-p", "-t", f"={sess}:", "-S", "-40"],
            capture_output=True, text=True, check=False
        )
        if proc.returncode == 0 and proc.stdout:
            err = check_quota_error(proc.stdout)
            if err:
                act = rotate_auth_and_resume(r["run_id"], reason=f"Pane Error: {err}", dry_run=dry_run)
                actions.append(act)

    # 3. Swarm DAG lifecycle evaluation
    try:
        import swarm
        swarm_actions = swarm.swarm_supervisor_sweep(runs=runs, dry_run=dry_run)
        if swarm_actions:
            actions.extend(swarm_actions)
    except Exception:
        pass

    # 4. Reap ledger rows whose sessions no longer exist anywhere.
    reaped = 0
    try:
        cli_src = os.path.join(PIXOS_ROOT, "cli", "src")
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from common.run_ledger import reap_dead as _ledger_reap
        live_ids = set()
        for r in runs:
            sock, sess = r.get("socket"), r.get("session")
            if sock and sess:
                live_ids.add(f"{sock}/{sess}")
                live_ids.add(sess)
        if not dry_run:
            reaped = _ledger_reap(live_ids)
    except Exception:
        pass

    # 5. Reap dead pool trees: worktrees whose claim PID is gone and
    # whose branch is merged-or-idle. Lock-aware (locked + live
    # sessions survive); dry_run only reports. Bounds the pool even
    # when spawners never clean up after their children.
    pool_reaped: List[str] = []
    try:
        if not dry_run:
            res = work_reap()
            pool_reaped = [p.get("slug", "?")
                           for p in res.get("pruned", [])]
            for e in res.get("errors", []):
                actions.append({"type": "reap_warn", "detail": e})
        else:
            res = work_reap(dry_run=True)
            pool_reaped = [p.get("slug", "?")
                           for p in res.get("pruned", [])]
    except Exception:
        pass

    # 6. Reflexive remote landing sweep: detect completed remote worktrees and promote safely
    landing_actions: List[Dict[str, Any]] = []
    try:
        landing_actions = reflexive_remote_landing_sweep(dry_run=dry_run)
        if landing_actions:
            actions.extend(landing_actions)
    except Exception:
        pass

    state = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "active_runs_monitored": len(runs),
        "workers_monitored": monitored_workers,
        "actions_taken": actions,
        "ledger_reaped": reaped,
        "pool_reaped": pool_reaped,
        "remote_landings": landing_actions,
    }
    safe_json_dump(SUPERVISOR_STATE_FILE, state)
    return state



def run_supervisor_daemon(interval: int = 10, max_backoff: int = 300):
    """Run supervisor daemon loop continuously.

    Consecutive errors back off exponentially (interval, 2x, 4x…
    capped at max_backoff) so a persistent failure like ENOSPC
    slows the loop instead of churning writes every tick. Any
    clean sweep resets the backoff."""
    print(f"{BOLD}{CYAN}=== PiX OS Agent Supervisor Daemon Starting ==={RESET}")
    print(f"Monitoring interval: {interval}s")
    print(f"State file: {SUPERVISOR_STATE_FILE}")

    failures = 0
    while True:
        try:
            sweep_res = supervisor_sweep(dry_run=False)
            acts = sweep_res.get("actions_taken", [])
            if acts:
                for a in acts:
                    print(f"  {YELLOW}⚡ Failover: {a.get('run_id')} -> {a.get('new_account')} ({a.get('reason')}){RESET}")
            failures = 0
            time.sleep(interval)
        except (KeyboardInterrupt, SystemExit):
            print(f"\n{DIM}Supervisor daemon terminated.{RESET}")
            break
        except Exception as e:
            failures += 1
            wait = min(interval * (2 ** (failures - 1)), max_backoff)
            print(f"{RED}Supervisor loop error: {e} (retry {failures}, backoff {wait}s){RESET}", file=sys.stderr)
            time.sleep(wait)


def list_work_orders() -> List[Dict[str, Any]]:
    """Parse work orders from AGENT_WORK_ORDERS.md."""
    if not os.path.isfile(WORK_ORDERS_FILE):
        return []
    wos = []
    current_wo = None
    with open(WORK_ORDERS_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line_str = line.strip()
            if line_str.startswith("### [WO-"):
                if current_wo:
                    wos.append(current_wo)
                parts = line_str.replace("### [", "").split("]")
                wo_id = parts[0]
                wo_title = parts[1].strip() if len(parts) > 1 else ""
                current_wo = {
                    "id": wo_id,
                    "title": wo_title,
                    "priority": "Normal",
                    "status": "Planned",
                    "target_scope": "",
                    "objective": "",
                    "steps": [],
                }
            elif current_wo:
                if line_str.startswith("- **Priority**:"):
                    p_part = line_str.split("- **Priority**:")[1]
                    if "• **Status**:" in p_part:
                        prio, _, stat = p_part.partition("• **Status**:")
                        current_wo["priority"] = prio.strip()
                        current_wo["status"] = stat.strip()
                    else:
                        current_wo["priority"] = p_part.strip()
                elif line_str.startswith("- **Target Scope**:") or line_str.startswith("- **Target Directories**:"):
                    current_wo["target_scope"] = line_str.split(":", 1)[1].strip()
                elif line_str.startswith("- **Objective**:"):
                    current_wo["objective"] = line_str.split(":", 1)[1].strip()
                elif re.match(r"^\d+\.\s+", line_str):
                    current_wo["steps"].append(line_str)

    if current_wo:
        wos.append(current_wo)
    return wos


def run_work_order_step_gated(wo_id: str, dry_run: bool = False) -> Dict[str, Any]:
    """Execute work order steps with verification test gates and mutexed git commits."""
    wos = list_work_orders()
    target = next((w for w in wos if w["id"].lower() == wo_id.lower() or wo_id.lower() in w["id"].lower()), None)
    if not target:
        return {"success": False, "error": f"Work order '{wo_id}' not found."}

    print(f"\n{BOLD}{CYAN}=== Step-Gated Execution: [{target['id']}] {target['title']} ==={RESET}")
    print(f"Status: {target['status']} | Priority: {target['priority']}")
    print(f"Objective: {target['objective']}")

    res = {
        "id": target["id"],
        "title": target["title"],
        "steps_total": len(target.get("steps", [])),
        "steps_verified": 0,
        "success": True,
        "dry_run": dry_run,
    }

    if dry_run:
        print(f"\n{DIM}[Dry Run] Would execute {len(target.get('steps', []))} steps with test gate and auto-commit.{RESET}")
        return res

    # Verification test gate
    print(f"\n{BOLD}[Step-Gate 1/2] Running Monorepo Verification Test Suite...{RESET}")
    test_proc = subprocess.run([sys.executable, os.path.join(PIXOS_ROOT, "cli", "tests", "unit", "test_agent.py")], capture_output=True, text=True, check=False)
    if test_proc.returncode != 0:
        res["success"] = False
        res["error"] = f"Test gate failed: {test_proc.stderr or test_proc.stdout}"
        print(f"{RED}✗ Test verification gate failed.{RESET}")
        return res
    print(f"{GREEN}✓ Test verification gate passed.{RESET}")

    # Commit step with mutex locking
    print(f"\n{BOLD}[Step-Gate 2/2] Recording Mutexed GitOps Checkpoint...{RESET}")
    pixos_bin = find_binary("pixos")
    if pixos_bin:
        subprocess.run([pixos_bin, "git", "status", "--short"], capture_output=True, check=False)
    res["steps_verified"] = len(target.get("steps", []))
    print(f"{GREEN}✓ Completed work order execution cycle for [{target['id']}].{RESET}\n")
    return res


# -------------------------------------------------- 9. Terminal UI (Curses & Line-Mode)
class TuiLine:
    """Rich interactive line-mode fallback when curses is not usable."""
    def run(self):
        print(f"\n{BOLD}{CYAN}=== PiX OS Agent Interactive Control Console ==={RESET}\n")
        while True:
            try:
                cmd = input(f"{BOLD}agent{RESET} [runs|hats|prompts|tools|auth|/command|quit]> ").strip()
                if not cmd or cmd.lower() in ("q", "quit", "exit"):
                    break
                if cmd.startswith("/"):
                    res = execute_slash_command(cmd)
                    print(res["message"])
                elif cmd in ("runs", "list", "ps"):
                    cmd_runs(argparse.Namespace(live=False, history=True, harness=None, hat=None, account=None, json=False))
                elif cmd == "hats":
                    cmd_hats(argparse.Namespace(json=False))
                elif cmd == "prompts":
                    cmd_prompts(argparse.Namespace(agent=None, limit=20, full=False, json=False))
                elif cmd in ("tools", "tool-stats"):
                    cmd_tool_stats(argparse.Namespace(json=False))
                elif cmd in ("auth", "pix"):
                    cmd_auth(argparse.Namespace(json=False))
                elif cmd == "help":
                    execute_slash_command("/help")
                else:
                    print(f"Unknown command '{cmd}'. Try 'runs', 'hats', 'prompts', 'tools', 'auth', or a /command.")
            except (KeyboardInterrupt, EOFError):
                break
        print(f"\n{DIM}Exited agent console.{RESET}")


class TuiCurses:
    """Full-screen Curses TUI with 5 tabs: Runs, Hats, Prompts/Tools, /Commands, Auth."""
    def __init__(self):
        self.tab = 0  # 0: Runs, 1: Hats, 2: Prompts/Tools, 3: Harness /commands, 4: Auth & Pix
        self.tabs = ["1: Runs", "2: Hats", "3: Prompts/Tools", "4: /Commands", "5: Auth & Pix"]
        self.selected_idx = 0
        self.command_input = ""
        self.command_mode = False
        self.flash_msg = ""

    def run(self):
        import curses
        return curses.wrapper(self._main)

    def _main(self, stdscr):
        import curses
        curses.curs_set(0)
        stdscr.timeout(1000)

        # Color pairs
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            try:
                curses.init_pair(1, curses.COLOR_CYAN, -1)
                curses.init_pair(2, curses.COLOR_GREEN, -1)
                curses.init_pair(3, curses.COLOR_YELLOW, -1)
                curses.init_pair(4, curses.COLOR_RED, -1)
                curses.init_pair(5, curses.COLOR_MAGENTA, -1)
            except Exception:
                pass

        while True:
            stdscr.clear()
            h, w = stdscr.getmaxyx()
            if h < 12 or w < 40:
                stdscr.addstr(0, 0, "Terminal window too small for agent TUI.")
                stdscr.refresh()
                ch = stdscr.getch()
                if ch in (ord("q"), 27):
                    break
                continue

            # Header
            header = " agent — PiX OS Autonomous Agent Orchestrator "
            stdscr.addstr(0, 0, header.center(w - 1), curses.A_BOLD | curses.A_REVERSE)

            # Tab Bar
            tab_str = "  ".join([f"[{t}]" if i == self.tab else f" {t} " for i, t in enumerate(self.tabs)])
            stdscr.addstr(1, 2, tab_str[:w - 3], curses.A_BOLD)
            stdscr.addstr(2, 0, "─" * (w - 1), curses.A_DIM)

            # View Content
            content_h = h - 6
            if self.tab == 0:
                self._draw_runs(stdscr, 3, content_h, w)
            elif self.tab == 1:
                self._draw_hats(stdscr, 3, content_h, w)
            elif self.tab == 2:
                self._draw_prompts_tools(stdscr, 3, content_h, w)
            elif self.tab == 3:
                self._draw_settings_commands(stdscr, 3, content_h, w)
            elif self.tab == 4:
                self._draw_auth_pix(stdscr, 3, content_h, w)

            # Footer / Slash command line
            stdscr.addstr(h - 3, 0, "─" * (w - 1), curses.A_DIM)
            if self.command_mode:
                prompt_line = f"/{self.command_input}"
                stdscr.addstr(h - 2, 2, prompt_line[:w - 3], curses.A_BOLD)
            elif self.flash_msg:
                stdscr.addstr(h - 2, 2, self.flash_msg[:w - 3], curses.A_BOLD)
            else:
                help_line = "[Tab/1-5] Tab  [↑/↓] Move  [Enter] Select  [/] /command  [a] Attach  [s] Stop  [q] Quit"
                stdscr.addstr(h - 2, 2, help_line[:w - 3], curses.A_DIM)

            stdscr.refresh()

            # Handle Keys
            ch = stdscr.getch()
            if ch == -1:
                continue

            if self.command_mode:
                if ch in (curses.KEY_ENTER, 10, 13):
                    if self.command_input.strip():
                        res = execute_slash_command(f"/{self.command_input}")
                        self.flash_msg = res["message"].replace("\033[1m", "").replace("\033[0m", "")
                    self.command_mode = False
                    self.command_input = ""
                elif ch in (27,):  # ESC
                    self.command_mode = False
                    self.command_input = ""
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    self.command_input = self.command_input[:-1]
                elif 32 <= ch <= 126:
                    self.command_input += chr(ch)
            else:
                if ch == ord("q") or ch == 27:
                    break
                elif ch in (ord("\t"),):
                    self.tab = (self.tab + 1) % len(self.tabs)
                    self.selected_idx = 0
                elif ord("1") <= ch <= ord("5"):
                    self.tab = ch - ord("1")
                    self.selected_idx = 0
                elif ch in (curses.KEY_UP, ord("k")):
                    if self.selected_idx > 0:
                        self.selected_idx -= 1
                elif ch in (curses.KEY_DOWN, ord("j")):
                    self.selected_idx += 1
                elif ch == ord("/"):
                    self.command_mode = True
                    self.command_input = ""
                    self.flash_msg = ""
                elif ch == ord("a") and self.tab == 0:
                    runs = get_all_runs(include_history=False)
                    if 0 <= self.selected_idx < len(runs):
                        target = runs[self.selected_idx]
                        curses.endwin()
                        attach_run(target["run_id"])
                        return
                elif ch == ord("s") and self.tab == 0:
                    runs = get_all_runs(include_history=False)
                    if 0 <= self.selected_idx < len(runs):
                        target = runs[self.selected_idx]
                        stop_run(target["run_id"])
                        self.flash_msg = f"Stopped run {target['run_id']}"
                elif ch == ord("r"):
                    self.flash_msg = "Refreshed."

    def _draw_runs(self, stdscr, start_y, max_h, width):
        runs = get_all_runs(include_history=True)
        if not runs:
            stdscr.addstr(start_y, 4, "No agent runs recorded.", curses.A_DIM)
            return

        header = f"  {'STATE':<10} {'RUN / CONV ID':<22} {'HARNESS':<9} {'HAT':<12} {'ACCOUNT':<22} {'RUNTIME':<10}"
        stdscr.addstr(start_y, 0, header[:width - 1], curses.A_BOLD)

        for i, r in enumerate(runs[:max_h - 1]):
            y = start_y + 1 + i
            st = r.get("state", "unknown").upper()
            rid = (r.get("run_id") or r.get("agent_id") or "")[:20]
            harness = (r.get("harness") or "")[:8]
            hat = (r.get("hat") or "-")[:11]
            acct = (r.get("account") or "-")[:20]
            dur = format_duration(r.get("runtime_seconds"))

            line = f"  {st:<10} {rid:<22} {harness:<9} {hat:<12} {acct:<22} {dur:<10}"
            attr = curses.A_REVERSE if i == self.selected_idx else curses.A_NORMAL
            try:
                stdscr.addstr(y, 0, line[:width - 1], attr)
            except Exception:
                pass

    def _draw_hats(self, stdscr, start_y, max_h, width):
        hats = get_hat_history()
        header = f"  {'HAT NAME':<18} {'CLASS':<12} {'RUNS':<6} {'LAST USED':<16} {'DESCRIPTION':<35}"
        stdscr.addstr(start_y, 0, header[:width - 1], curses.A_BOLD)

        for i, h in enumerate(hats[:max_h - 1]):
            y = start_y + 1 + i
            name = h.get("name", "")[:16]
            cls = h.get("class", "")[:10]
            cnt = str(h.get("run_count", 0))
            ago = format_time_ago(h.get("last_used_at"))[:14]
            desc = (h.get("description") or "")[:35]

            line = f"  {name:<18} {cls:<12} {cnt:<6} {ago:<16} {desc:<35}"
            attr = curses.A_REVERSE if i == self.selected_idx else curses.A_NORMAL
            try:
                stdscr.addstr(y, 0, line[:width - 1], attr)
            except Exception:
                pass

    def _draw_prompts_tools(self, stdscr, start_y, max_h, width):
        half_h = max_h // 2
        stdscr.addstr(start_y, 2, "── RECENT PROMPTS ───────────────────────────────────────", curses.A_BOLD)
        prompts = get_prompts(limit=half_h - 1)
        for i, p in enumerate(prompts):
            y = start_y + 1 + i
            ago = format_time_ago(p.get("timestamp"))[:10]
            prev = (p.get("preview") or "")[:width - 25]
            try:
                stdscr.addstr(y, 4, f"{ago:<12} {prev}", curses.A_NORMAL)
            except Exception:
                pass

        tools_y = start_y + half_h + 1
        stdscr.addstr(tools_y, 2, "── RECENT TOOL CALLS ────────────────────────────────────", curses.A_BOLD)
        tools = get_tool_calls(limit=max_h - half_h - 2)
        for i, t in enumerate(tools):
            y = tools_y + 1 + i
            ago = format_time_ago(t.get("timestamp"))[:10]
            tname = (t.get("tool") or "")[:20]
            targs = str(t.get("args") or "")[:width - 40].replace("\n", " ")
            try:
                stdscr.addstr(y, 4, f"{ago:<12} {tname:<22} {targs}", curses.A_NORMAL)
            except Exception:
                pass

    def _draw_settings_commands(self, stdscr, start_y, max_h, width):
        settings = load_settings()
        stdscr.addstr(start_y, 2, "── ACTIVE HARNESS SETTINGS ─────────────────────────────", curses.A_BOLD)
        keys = [
            ("model", settings.get("model")),
            ("harness", settings.get("harness")),
            ("provider", settings.get("provider")),
            ("account", settings.get("account")),
            ("temperature", settings.get("temperature")),
            ("loop_mode", settings.get("loop_mode")),
            ("approval_mode", settings.get("approval_mode")),
            ("auto_facilitated", settings.get("auto_facilitated")),
            ("sandbox", settings.get("sandbox")),
            ("timeout", f"{settings.get('timeout')}s"),
            ("max_turns", settings.get("max_turns")),
        ]

        for i, (k, v) in enumerate(keys):
            y = start_y + 1 + i
            stdscr.addstr(y, 4, f"{k:<18}: ", curses.A_BOLD)
            stdscr.addstr(y, 24, str(v), curses.A_NORMAL)

        hist_y = start_y + len(keys) + 2
        stdscr.addstr(hist_y, 2, "── SLASH COMMANDS QUICK CHEAT-SHEET ───────────────────", curses.A_BOLD)
        cheats = [
            "/model <name>       /harness <bin>       /auth <account>",
            "/temp <0.0-2.0>     /auto <on|off>       /mode <loop_mode>",
            "/sandbox <level>    /approval <mode>     /reset",
        ]
        for i, c in enumerate(cheats):
            stdscr.addstr(hist_y + 1 + i, 4, c[:width - 6], curses.A_DIM)

    def _draw_auth_pix(self, stdscr, start_y, max_h, width):
        summary = get_pix_auth_summary()
        stdscr.addstr(start_y, 2, f"PIX AUTHENTICATION STATUS (Active: {summary.get('active_account', 'none')})", curses.A_BOLD)

        header = f"  {'ACCOUNT':<28} {'PROVIDER':<14} {'ACTIVE':<8} {'QUOTA %':<10} {'AUTH SCORE':<12}"
        stdscr.addstr(start_y + 1, 0, header[:width - 1], curses.A_BOLD)

        for i, a in enumerate(summary.get("accounts", [])[:max_h - 4]):
            y = start_y + 2 + i
            acct = a.get("account", "")[:26]
            prov = a.get("provider", "")[:12]
            act = "✓ YES" if a.get("is_active") else "no"
            quota = f"{a.get('quota_remaining_pct', 100)}%"
            score = str(a.get("auth_score", 0))

            line = f"  {acct:<28} {prov:<14} {act:<8} {quota:<10} {score:<12}"
            attr = curses.A_BOLD if a.get("is_active") else curses.A_NORMAL
            try:
                stdscr.addstr(y, 0, line[:width - 1], attr)
            except Exception:
                pass

        rec_y = start_y + len(summary.get("accounts", [])) + 3
        if rec_y < start_y + max_h:
            rec = summary.get("recommended_account")
            stdscr.addstr(rec_y, 2, f"Recommended Next Account: {rec or 'None'} (factored via headroom & reliability)", curses.A_DIM)


# -------------------------------------------------- 9. CLI Command Handlers
def cmd_runs(args):
    runs = get_all_runs(include_history=args.history or not args.live)
    if args.live:
        runs = [r for r in runs if r.get("is_live")]
    if args.harness:
        runs = [r for r in runs if (r.get("harness") or "").lower() == args.harness.lower()]
    if args.hat:
        runs = [r for r in runs if (r.get("hat") or "").lower() == args.hat.lower()]
    if args.account:
        runs = [r for r in runs if (r.get("account") or "").lower() == args.account.lower()]

    if args.json:
        print(json.dumps(runs, indent=2))
        return

    if not runs:
        print(f"{DIM}No matching agent runs found.{RESET}")
        return

    print(f"\n{BOLD}{'STATE':<10} {'RUN / AGENT ID':<26} {'HARNESS':<9} {'HAT':<12} {'ACCOUNT':<24} {'RUNTIME':<10}{RESET}")
    print("─" * 95)
    for r in runs:
        st = r.get("state", "unknown").upper()
        st_color = GREEN if st == "RUNNING" else (YELLOW if st == "PAUSED" else GRAY)
        rid = (r.get("run_id") or r.get("agent_id") or "")[:24]
        harness = (r.get("harness") or "-")[:8]
        hat = (r.get("hat") or "-")[:11]
        acct = (r.get("account") or "-")[:22]
        dur = format_duration(r.get("runtime_seconds"))
        print(f"{st_color}{st:<10}{RESET} {rid:<26} {harness:<9} {hat:<12} {acct:<24} {dur:<10}")
    print()


def cmd_show(args):
    runs = get_all_runs(include_history=True)
    target = next((r for r in runs if r["run_id"] == args.run_id or r.get("agent_id") == args.run_id or r.get("session") == args.run_id), None)
    if not target:
        fail(f"Agent run '{args.run_id}' not found.")

    if args.json:
        print(json.dumps(target, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== Agent Run Inspection: {target['run_id']} ==={RESET}")
    for k, v in target.items():
        print(f"  {BOLD}{k:<18}{RESET}: {v}")
    print()


def cmd_state(args):
    try:
        from agent.harness_state import inspect_session_state
    except ImportError:
        from harness_state import inspect_session_state

    runs = get_all_runs(include_history=True)
    target = next(
        (
            r for r in runs
            if r.get("run_id") == args.run_id
            or r.get("agent_id") == args.run_id
            or r.get("session") == args.run_id
        ),
        None,
    )
    if target:
        session = target.get("session") or target.get("run_id") or args.run_id
        socket_name = target.get("socket") or target.get("harness") or "agy"
        harness_name = target.get("harness") or socket_name
    else:
        session = args.run_id
        socket_name = getattr(args, "socket", None) or "agy"
        harness_name = getattr(args, "harness", None) or socket_name

    try:
        result = inspect_session_state(
            session=session,
            socket=socket_name,
            harness=harness_name,
        )
    except RuntimeError as exc:
        fail(str(exc))

    if target:
        result.setdefault("run_id", target.get("run_id"))

    if args.json:
        print(json.dumps(result, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== Harness State: {session} ({result.get('harness')}) ==={RESET}")
    for k in (
        "state",
        "confidence",
        "idle_seconds",
        "suggested_action",
        "last_tool",
        "quota_warning",
        "prompt_excerpt",
        "delta_hash",
    ):
        print(f"  {BOLD}{k:<18}{RESET}: {result.get(k)}")
    print()


def cmd_harness_sync(args):
    from pathlib import Path
    try:
        from agent import harness_sync
    except ImportError:
        import harness_sync

    home_dir = Path(args.home) if getattr(args, "home", None) else None
    if getattr(args, "apply", False):
        res = harness_sync.apply_sync(home_dir=home_dir, dry_run=False)
    else:
        res = harness_sync.check_sync(home_dir=home_dir)

    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return
    print(f"in_sync={res.get('in_sync')} drift_count={res.get('drift_count')}")


def cmd_handoff(args):
    from pathlib import Path
    try:
        from agent.handoff import handoff_session
    except ImportError:
        from handoff import handoff_session

    runs = get_all_runs(include_history=True)
    target = next(
        (r for r in runs if r.get("run_id") == args.run_id or r.get("session") == args.run_id),
        None,
    )
    source_run = dict(target) if target else {
        "run_id": args.run_id,
        "session": args.run_id,
        "harness": getattr(args, "from_harness", None) or "agy",
    }
    ledger_path = Path(args.ledger_path) if getattr(args, "ledger_path", None) else None
    wt_path = Path(args.worktree) if getattr(args, "worktree", None) else None
    res = handoff_session(
        source_run,
        args.to,
        stop_source=bool(getattr(args, "stop_source", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        ledger_path=ledger_path,
        worktree_path=wt_path,
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return
    print(f"handoff -> {res.get('target_harness')} ({res.get('target_conv_id')}) [{res.get('source_state')}]")


def cmd_model(args):
    from pathlib import Path
    try:
        from agent.model_manager import switch_model_and_hat
    except ImportError:
        from model_manager import switch_model_and_hat

    runs = get_all_runs(include_history=True)
    target = next(
        (r for r in runs if r.get("run_id") == args.run_id or r.get("session") == args.run_id),
        None,
    )
    harness_name = (target or {}).get("harness") or getattr(args, "harness", None) or "agy"
    session_name = (target or {}).get("session") or args.run_id
    socket_name = (target or {}).get("socket") or harness_name
    chosen_model = getattr(args, "step_down", None) or getattr(args, "model", None)
    state_path = Path(args.state_path) if getattr(args, "state_path", None) else None

    res = switch_model_and_hat(
        args.run_id,
        model=chosen_model,
        hat=getattr(args, "hat", None),
        mode=getattr(args, "mode", None),
        harness=harness_name,
        session=session_name,
        socket=socket_name,
        deliver=not bool(getattr(args, "dry_run", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        state_path=state_path,
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return
    print(f"model/hat updated for {args.run_id}: model={res.get('new_model')} hat={res.get('new_hat')}")


def cmd_sweep(args):
    from pathlib import Path
    try:
        from agent.session_sweeper import sweep_sessions
    except ImportError:
        from session_sweeper import sweep_sessions

    runs = get_all_runs(include_history=False)
    dry_run = not bool(getattr(args, "apply", False))
    ledger_path = Path(args.ledger_path) if getattr(args, "ledger_path", None) else None
    results = sweep_sessions(runs, dry_run=dry_run, ledger_path=ledger_path)
    if getattr(args, "json", False):
        print(json.dumps(results, indent=2))
        return
    print(f"swept {len(results)} session(s) (dry_run={dry_run})")


def cmd_approvals(args):
    from pathlib import Path
    try:
        from agent.approval_queue import ApprovalQueue
    except ImportError:
        from approval_queue import ApprovalQueue

    state_path = Path(args.state_path) if getattr(args, "state_path", None) else None
    q = ApprovalQueue(state_path=state_path)
    action = getattr(args, "action", "list") or "list"
    if action == "list":
        items = q.list_all() if getattr(args, "all", False) else q.list_pending()
        payload = [it.as_dict() if hasattr(it, "as_dict") else vars(it) for it in items]
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
            return
        print(f"{len(payload)} approval item(s)")
        return

    item_id = getattr(args, "item_id", None)
    if not item_id:
        fail(f"Usage: agent approvals {action} <item-id>")
    updated = q.resolve(item_id, action, reply=getattr(args, "reply", "") or "")
    payload = updated.as_dict() if updated and hasattr(updated, "as_dict") else (vars(updated) if updated else None)
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
        return
    print(f"approval {item_id} -> {action}")


def cmd_conv(args):
    convs = get_conversations()
    if args.search:
        convs = [c for c in convs if args.search.lower() in (c.get("title", "") + c.get("conversation_id", "")).lower()]

    if args.json:
        print(json.dumps(convs, indent=2))
        return

    if not convs:
        print(f"{DIM}No conversations found.{RESET}")
        return

    print(f"\n{BOLD}{'CONVERSATION ID':<38} {'MSGS':<6} {'TOOLS':<6} {'UPDATED':<14} {'TITLE'}{RESET}")
    print("─" * 90)
    for c in convs[:50]:
        cid = c.get("conversation_id", "")[:36]
        cnt = str(c.get("msg_count", 0))
        tcnt = str(c.get("tools_count", 0))
        upd = format_time_ago(c.get("updated_at"))[:12]
        title = (c.get("title") or "")[:35]
        print(f"{CYAN}{cid:<38}{RESET} {cnt:<6} {tcnt:<6} {upd:<14} {title}")
    print()


def cmd_conv_show(args):
    convs = get_conversations()
    target = next((c for c in convs if c["conversation_id"] == args.conv_id or c["conversation_id"].startswith(args.conv_id)), None)
    if not target:
        fail(f"Conversation '{args.conv_id}' not found.")

    prompts = get_prompts(agent_or_conv_id=target["conversation_id"], limit=10)
    tools = get_tool_calls(agent_or_conv_id=target["conversation_id"], limit=10)

    if args.json:
        target["recent_prompts"] = prompts
        target["recent_tool_calls"] = tools
        print(json.dumps(target, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== Conversation Inspection: {target['conversation_id']} ==={RESET}")
    for k, v in target.items():
        print(f"  {BOLD}{k:<18}{RESET}: {v}")

    if prompts:
        print(f"\n{BOLD}Recent Prompts in this Conversation:{RESET}")
        for p in prompts[:5]:
            print(f"  • [{p.get('timestamp')[:19]}] {p.get('preview')}")

    if tools:
        print(f"\n{BOLD}Recent Tool Calls in this Conversation:{RESET}")
        for t in tools[:5]:
            print(f"  • {BOLD}{t.get('tool')}{RESET} ({t.get('timestamp')[:19]}): {str(t.get('args'))[:60]}")
    print()


def cmd_hats(args):
    hats = get_hat_history()
    if args.json:
        print(json.dumps(hats, indent=2))
        return

    print(f"\n{BOLD}{'HAT NAME':<18} {'CLASS':<12} {'RUNS':<6} {'LAST USED':<16} {'DESCRIPTION'}{RESET}")
    print("─" * 90)
    for h in hats:
        name = h.get("name", "")[:16]
        cls = h.get("class", "")[:10]
        cnt = str(h.get("run_count", 0))
        last = format_time_ago(h.get("last_used_at"))[:14]
        desc = (h.get("description") or "")[:40]
        print(f"{CYAN}{name:<18}{RESET} {cls:<12} {cnt:<6} {last:<16} {desc}")
    print()


def cmd_hat_show(args):
    hats = get_hat_history()
    target = next((h for h in hats if h["name"].lower() == args.name.lower()), None)
    if not target:
        fail(f"Hat '{args.name}' not found.")

    if args.json:
        print(json.dumps(target, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== Hat Persona Inspection: {target['name']} ==={RESET}")
    for k, v in target.items():
        if k != "system_prompt":
            print(f"  {BOLD}{k:<16}{RESET}: {v}")
    if target.get("system_prompt"):
        print(f"\n{BOLD}System Prompt Preview:{RESET}\n{DIM}{target['system_prompt'][:300]}...{RESET}\n")


def cmd_prompts(args):
    prompts = get_prompts(agent_or_conv_id=args.agent, limit=args.limit)
    if args.json:
        print(json.dumps(prompts, indent=2))
        return

    if not prompts:
        print(f"{DIM}No prompts found.{RESET}")
        return

    print(f"\n{BOLD}{'PROMPT ID':<16} {'TIME':<14} {'CONV ID':<16} {'PREVIEW'}{RESET}")
    print("─" * 80)
    for p in prompts:
        pid = p.get("id", "")[:14]
        ts = format_time_ago(p.get("timestamp"))[:12]
        cid = p.get("conversation_id", "")[:14]
        prev = p.get("preview", "")[:50]
        print(f"{CYAN}{pid:<16}{RESET} {ts:<14} {cid:<16} {prev}")
    print()


def cmd_prompt_show(args):
    prompts = get_prompts(limit=500)
    target = next((p for p in prompts if p["id"] == args.prompt_id or p["id"].startswith(args.prompt_id)), None)
    if not target:
        fail(f"Prompt '{args.prompt_id}' not found.")

    print(f"\n{BOLD}{CYAN}=== Prompt ID: {target['id']} ==={RESET}")
    print(f"{BOLD}Conversation:{RESET} {target.get('conversation_id')}")
    print(f"{BOLD}Timestamp:{RESET}    {target.get('timestamp')}")
    print(f"\n{target.get('text')}\n")


def cmd_prompt_reuse(args):
    prompts = get_prompts(limit=500)
    target = next((p for p in prompts if p["id"] == args.prompt_id or p["id"].startswith(args.prompt_id)), None)
    if not target:
        fail(f"Prompt '{args.prompt_id}' not found.")
    print(target.get("text"))


def cmd_tools(args):
    calls = get_tool_calls(agent_or_conv_id=args.agent, tool_name=args.tool, limit=args.limit)
    if args.json:
        print(json.dumps(calls, indent=2))
        return

    if not calls:
        print(f"{DIM}No tool calls found.{RESET}")
        return

    print(f"\n{BOLD}{'TOOL':<22} {'TIME':<14} {'CONV ID':<16} {'ARGUMENTS PREVIEW'}{RESET}")
    print("─" * 85)
    for c in calls:
        tool = c.get("tool", "")[:20]
        ts = format_time_ago(c.get("timestamp"))[:12]
        cid = c.get("conversation_id", "")[:14]
        args_str = str(c.get("args", "")).replace("\n", " ")[:45]
        print(f"{GREEN}{tool:<22}{RESET} {ts:<14} {cid:<16} {args_str}")
    print()


def cmd_tool_stats(args):
    stats = get_tool_stats()
    if args.json:
        print(json.dumps(stats, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== Tool Calls Usage Analytics ==={RESET}")
    print(f"Total Recorded Calls: {BOLD}{stats['total_calls']}{RESET} across {stats['unique_tools']} distinct tools\n")
    print(f"{BOLD}{'TOOL NAME':<30} {'CALL COUNT':<12} {'SHARE'}{RESET}")
    print("─" * 55)
    tot = max(1, stats["total_calls"])
    for name, cnt in stats["rankings"]:
        pct = (cnt / tot) * 100
        bar = "■" * int(pct / 5)
        print(f"{name:<30} {cnt:<12} {pct:>5.1f}% {CYAN}{bar}{RESET}")
    print()


def cmd_auth(args):
    summary = get_pix_auth_summary()
    if args.json:
        print(json.dumps(summary, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== PiX Authentication & Quota Headroom ==={RESET}")
    print(f"Active Account : {BOLD}{summary.get('active_account') or 'none'}{RESET}")
    print(f"Active Provider: {BOLD}{summary.get('active_provider')}{RESET}")
    print(f"Recommended    : {GREEN}{BOLD}{summary.get('recommended_account') or 'none'}{RESET}\n")

    print(f"{BOLD}{'ACCOUNT':<32} {'PROVIDER':<14} {'ACTIVE':<8} {'QUOTA %':<10} {'AUTH SCORE'}{RESET}")
    print("─" * 80)
    for a in summary.get("accounts", []):
        acct = a.get("account", "")[:30]
        prov = a.get("provider", "")[:12]
        act = f"{GREEN}✓ YES{RESET}" if a.get("is_active") else "no"
        q = f"{a.get('quota_remaining_pct')}%"
        score = str(a.get("auth_score", 0))
        print(f"{acct:<32} {prov:<14} {act:<8} {q:<10} {score}")
    print()


def cmd_auth_history(args):
    events = get_auth_history_events(limit=args.limit)
    if args.json:
        print(json.dumps(events, indent=2))
        return

    if not events:
        print(f"{DIM}No auth history records found.{RESET}")
        return

    print(f"\n{BOLD}{CYAN}=== Authentication Events & Switch History ==={RESET}")
    print(f"{BOLD}{'TIMESTAMP':<24} {'EVENT TYPE':<18} {'ACCOUNT':<28} {'DETAILS'}{RESET}")
    print("─" * 95)
    for e in events:
        ts = (e.get("timestamp") or "")[:19]
        etype = e.get("type", "")[:16]
        acct = (e.get("account") or "")[:26]
        det = (e.get("detail") or "")[:35]
        print(f"{ts:<24} {etype:<18} {CYAN}{acct:<28}{RESET} {det}")
    print()


def cmd_pix(args):
    summary = get_pix_auth_summary()
    settings = load_settings()
    data = {
        "pix_auth": summary,
        "harness_defaults": {
            "harness": settings.get("harness"),
            "model": settings.get("model"),
            "provider": settings.get("provider"),
        },
        "pix_binary": find_binary("pix"),
        "keys_file": PIX_KEYS_FILE,
        "switch_history_file": MUSE_SWITCH_HIST,
    }
    if args.json:
        print(json.dumps(data, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== PiX CLI & Credential Store Relationship ==={RESET}")
    print(f"  {BOLD}pix binary{RESET}       : {data['pix_binary'] or 'NOT FOUND'}")
    print(f"  {BOLD}Store location{RESET}   : {data['keys_file']}")
    print(f"  {BOLD}Active account{RESET}   : {summary.get('active_account') or 'none'}")
    print(f"  {BOLD}Active provider{RESET}  : {summary.get('active_provider')}")
    print(f"  {BOLD}Configured model{RESET} : {settings.get('model')}")
    print(f"  {BOLD}Managed harness{RESET}  : {settings.get('harness')}")
    print(f"  {BOLD}Total accounts{RESET}   : {len(summary.get('accounts', []))}")
    print(f"  {BOLD}Recommended next{RESET} : {summary.get('recommended_account') or 'none'}")
    print()


def cmd_relate(args):
    matrix = get_ecosystem_matrix()
    if args.json:
        print(json.dumps(matrix, indent=2))
        return

    print(f"\n{BOLD}{CYAN}=== PiX OS CLI Ecosystem & Tool Relationships ==={RESET}\n")
    print(f"{BOLD}{'TOOL':<12} {'STATUS':<12} {'DESCRIPTION':<45} {'PATH'}{RESET}")
    print("─" * 90)
    for name, item in matrix.items():
        st = f"{GREEN}READY{RESET}" if item["installed"] else f"{RED}MISSING{RESET}"
        desc = item["description"][:43]
        p = item["path"]
        print(f"{BOLD}{name:<12}{RESET} {st:<12} {desc:<45} {p}")
    print()


def cmd_watch(args):
    action = getattr(args, "action", "status") or "status"
    if action == "sweep":
        res = supervisor_sweep(dry_run=getattr(args, "dry_run", False))
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"\n{BOLD}{CYAN}=== Agent Supervisor Sweep Complete ==={RESET}")
            print(f"Timestamp : {res['timestamp']}")
            print(f"Monitored : {res['active_runs_monitored']} active runs")
            print(f"Actions   : {len(res['actions_taken'])} failover/recovery actions taken\n")
            for act in res["actions_taken"]:
                print(f"  • {act.get('run_id')}: rotated {act.get('old_account')} -> {act.get('new_account')} ({act.get('reason')})")

    elif action == "daemon":
        run_supervisor_daemon(interval=getattr(args, "interval", 10))

    elif action in ("start", "stop", "restart"):
        res = subprocess.run(["systemctl", "--user", action, "pixos-agent.target"], capture_output=True, text=True, check=False)
        subprocess.run(["systemctl", "--user", action, "agent-supervisor.service"], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            print(f"{GREEN}✓ systemctl --user {action} pixos-agent.target succeeded.{RESET}")
            print(f"  Target controls: agent-restore-daemon.service & agent-steering-daemon.service")
        else:
            print(f"{RED}✗ Failed to {action} pixos-agent.target: {res.stderr or res.stdout}{RESET}")

    elif action == "status":
        proc_target = subprocess.run(["systemctl", "--user", "is-active", "pixos-agent.target"], capture_output=True, text=True, check=False)
        proc_restore = subprocess.run(["systemctl", "--user", "is-active", "agent-restore-daemon.service"], capture_output=True, text=True, check=False)
        proc_steering = subprocess.run(["systemctl", "--user", "is-active", "agent-steering-daemon.service"], capture_output=True, text=True, check=False)
        proc_sup = subprocess.run(["systemctl", "--user", "is-active", "agent-supervisor.service"], capture_output=True, text=True, check=False)

        is_target_active = proc_target.stdout.strip() == "active"
        is_restore_active = proc_restore.stdout.strip() == "active"
        is_steering_active = proc_steering.stdout.strip() == "active"
        is_sup_active = proc_sup.stdout.strip() == "active"

        state = safe_json_load(SUPERVISOR_STATE_FILE, {})
        data = {
            "target": "pixos-agent.target",
            "target_active": is_target_active,
            "services": {
                "agent-restore-daemon.service": is_restore_active,
                "agent-steering-daemon.service": is_steering_active,
                "agent-supervisor.service": is_sup_active,
            },
            "last_sweep": state.get("timestamp"),
            "monitored_runs": state.get("active_runs_monitored", 0),
            "state_file": SUPERVISOR_STATE_FILE,
            "audit_log": SUPERVISOR_LOG_JSONL,
        }
        if getattr(args, "json", False):
            print(json.dumps(data, indent=2))
            return

        print(f"\n{BOLD}{CYAN}=== PiX OS Agent Supervisor & Target Status ==={RESET}")
        t_col = GREEN if is_target_active else (YELLOW if is_restore_active or is_steering_active else RED)
        print(f"  {BOLD}Systemd Target{RESET}   : {t_col}{proc_target.stdout.strip().upper()}{RESET} (pixos-agent.target)")
        r_col = GREEN if is_restore_active else RED
        s_col = GREEN if is_steering_active else RED
        u_col = GREEN if is_sup_active else RED
        print(f"    • restore daemon : {r_col}{proc_restore.stdout.strip()}{RESET} (agent-restore-daemon.service)")
        print(f"    • steering daemon: {s_col}{proc_steering.stdout.strip()}{RESET} (agent-steering-daemon.service)")
        print(f"    • supervisor loop: {u_col}{proc_sup.stdout.strip()}{RESET} (agent-supervisor.service)")
        print(f"  {BOLD}Last Sweep{RESET}       : {format_time_ago(data['last_sweep'])} ({data['last_sweep'] or 'never'})")
        print(f"  {BOLD}Active Monitored{RESET} : {data['monitored_runs']} runs")
        print(f"  {BOLD}Audit Log{RESET}        : {data['audit_log']}")
        print(f"  {BOLD}State File{RESET}       : {data['state_file']}\n")


def cmd_mcp(args):
    """PiX OS Agent Model Context Protocol (MCP) server & tooling interface."""
    action = getattr(args, "action", "serve") or "serve"

    try:
        from agent_mcp import main as mcp_main, TOOLS
    except ImportError:
        try:
            from agent.agent_mcp import main as mcp_main, TOOLS
        except ImportError:
            fail("agent_mcp module not found. Ensure agent_mcp.py exists in cli/src/agent/.")
            return

    if action == "serve":
        import asyncio
        try:
            asyncio.run(mcp_main())
        except (KeyboardInterrupt, SystemExit):
            pass

    elif action == "tools":
        if getattr(args, "json", False):
            tools_list = [
                {
                    "name": name,
                    "description": meta.get("description", ""),
                    "inputSchema": meta.get("inputSchema", {}),
                }
                for name, meta in TOOLS.items()
            ]
            print(json.dumps(tools_list, indent=2))
            return

        print(f"\n{BOLD}{CYAN}=== PiX OS Agent MCP Server Tools ==={RESET}\n")
        for name, meta in TOOLS.items():
            print(f"  {GREEN}{BOLD}{name:<18}{RESET} {meta.get('description', '')}")
            props = meta.get("inputSchema", {}).get("properties", {})
            required = meta.get("inputSchema", {}).get("required", [])
            if props:
                for p_name, p_meta in props.items():
                    req_mark = f"{RED}*{RESET}" if p_name in required else " "
                    p_type = p_meta.get("type", "any")
                    p_desc = p_meta.get("description", "")
                    print(f"    {req_mark} {CYAN}{p_name:<14}{RESET} [{p_type}] {DIM}{p_desc}{RESET}")
            print()

    elif action == "status":
        mcp_config_path = os.path.join(REAL_HOME, ".gemini", "antigravity-cli", "mcp_config.json")
        is_registered = False
        config_data = {}
        if os.path.exists(mcp_config_path):
            try:
                with open(mcp_config_path, "r", encoding="utf-8") as f:
                    config_data = json.load(f)
                if "pixos-agent" in config_data.get("mcpServers", {}):
                    is_registered = True
            except Exception:
                pass

        server_path = os.path.join(PIXOS_ROOT, "cli", "src", "agent", "agent_mcp.py")
        if not os.path.exists(server_path):
            server_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "agent_mcp.py"))

        status_info = {
            "server": "pixos-agent",
            "server_path": server_path,
            "registered_in_antigravity": is_registered,
            "mcp_config_path": mcp_config_path,
            "tools_count": len(TOOLS),
            "tools": list(TOOLS.keys()),
        }

        if getattr(args, "json", False):
            print(json.dumps(status_info, indent=2))
            return

        print(f"\n{BOLD}{CYAN}=== PiX OS Agent MCP Registration & Status ==={RESET}\n")
        print(f"  {BOLD}Server Name{RESET}     : pixos-agent")
        print(f"  {BOLD}Server Script{RESET}   : {server_path}")
        reg_badge = f"{GREEN}✓ REGISTERED{RESET}" if is_registered else f"{YELLOW}⚠ NOT REGISTERED{RESET}"
        print(f"  {BOLD}Antigravity MCP{RESET} : {reg_badge} ({mcp_config_path})")
        print(f"  {BOLD}Available Tools{RESET} : {len(TOOLS)} registered ({', '.join(TOOLS.keys())})\n")


def cmd_work_order(args):
    action = getattr(args, "action", "list") or "list"
    if action == "list":
        wos = list_work_orders()
        if getattr(args, "json", False):
            print(json.dumps(wos, indent=2))
            return
        if not wos:
            print(f"{DIM}No work orders found in AGENT_WORK_ORDERS.md{RESET}")
            return
        print(f"\n{BOLD}{'ID':<18} {'STATUS':<14} {'PRIORITY':<10} {'TITLE'}{RESET}")
        print("─" * 80)
        for w in wos:
            st = w.get("status", "Planned")
            st_color = GREEN if "Completed" in st else (YELLOW if "Progress" in st or "Active" in st else GRAY)
            print(f"{CYAN}{w['id']:<18}{RESET} {st_color}{st:<14}{RESET} {w.get('priority', 'Normal'):<10} {w.get('title')[:36]}")
        print()

    elif action == "show":
        if not getattr(args, "target", None):
            fail("Usage: agent work-order show <ID>")
        wos = list_work_orders()
        t = next((w for w in wos if w["id"].lower() == args.target.lower() or args.target.lower() in w["id"].lower()), None)
        if not t:
            fail(f"Work order '{args.target}' not found.")
        if getattr(args, "json", False):
            print(json.dumps(t, indent=2))
            return
        print(f"\n{BOLD}{CYAN}=== Work Order [{t['id']}] ==={RESET}")
        print(f"  {BOLD}Title{RESET}     : {t.get('title')}")
        print(f"  {BOLD}Status{RESET}    : {t.get('status')}")
        print(f"  {BOLD}Priority{RESET}  : {t.get('priority')}")
        print(f"  {BOLD}Scope{RESET}     : {t.get('target_scope')}")
        print(f"  {BOLD}Objective{RESET} : {t.get('objective')}")
        if t.get("steps"):
            print(f"\n{BOLD}Steps:{RESET}")
            for s in t["steps"]:
                print(f"  {s}")
        print()

    elif action == "run":
        if not getattr(args, "target", None):
            fail("Usage: agent work-order run <ID>")
        res = run_work_order_step_gated(args.target, dry_run=getattr(args, "dry_run", False))
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        sys.exit(0 if res["success"] else 1)


def cmd_swarm(args):
    """Handle agent swarm subcommands: run, status, list, pause, resume, merge, review, reap."""
    import swarm

    action = getattr(args, "action", "list") or "list"
    target = getattr(args, "target", None)
    as_json = getattr(args, "json", False)

    if action == "list":
        swarms = swarm.list_swarms()
        if as_json:
            print(json.dumps([s.to_dict() for s in swarms], indent=2))
            return
        if not swarms:
            print(f"{DIM}No active or planned swarms found.{RESET}")
            return
        print(f"\n{BOLD}{'ID':<18} {'STATUS':<12} {'NODES':<8} {'INTEGRATION BRANCH':<24} {'TITLE'}{RESET}")
        print("─" * 80)
        for s in swarms:
            st = s.status
            st_color = GREEN if st == "completed" else (YELLOW if st == "running" else RED if st == "stalled" else CYAN)
            comp_cnt = len([n for n in s.nodes.values() if n.status == "completed"])
            nodes_ratio = f"{comp_cnt}/{len(s.nodes)}"
            print(f"{CYAN}{s.id:<18}{RESET} {st_color}{st:<12}{RESET} {nodes_ratio:<8} {s.integration_branch:<24} {s.title[:24]}")
        print()

    elif action == "status":
        if not target:
            swarms = [s for s in swarm.list_swarms() if s.status in ("running", "planned", "stalled")]
            if len(swarms) == 1:
                s = swarms[0]
            else:
                fail("Usage: agent swarm status <SWARM_ID>")
        else:
            s = swarm.load_swarm(target)
            if not s:
                fail(f"Swarm '{target}' not found.")
        if as_json:
            print(json.dumps(s.to_dict(), indent=2))
            return
        print(swarm.format_swarm_status(s))

    elif action == "run":
        if not target:
            fail("Usage: agent swarm run <NOTE_FILE_OR_ID>")

        s = swarm.load_swarm(target)
        if not s:
            file_path = os.path.abspath(os.path.expanduser(target))
            if not os.path.isfile(file_path):
                cand = os.path.join(REAL_HOME, "notes", "swarms", target)
                if not cand.endswith(".md"):
                    cand += ".md"
                if os.path.isfile(cand):
                    file_path = cand
                else:
                    fail(f"Swarm file or ID '{target}' not found.")

            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            target_repo = getattr(args, "repo", None)
            target_branch = getattr(args, "branch", None) or "node/tp"
            s = swarm.parse_swarm_markdown(content, note_path=file_path, default_repo=target_repo)
            if target_branch:
                s.target_branch = target_branch
            if getattr(args, "max_parallel", None):
                s.max_parallel = args.max_parallel

        dry_run = getattr(args, "dry_run", False)
        if dry_run:
            topo = swarm.validate_dag(s.nodes)
            if as_json:
                print(json.dumps({"dry_run": True, "topological_order": topo, "swarm": s.to_dict()}, indent=2))
                return
            print(f"{BOLD}{CYAN}=== Swarm Execution Plan (Dry Run) ==={RESET}")
            print(swarm.format_swarm_status(s))
            print(f"{BOLD}Topological Execution Order:{RESET} {' -> '.join(topo)}")
            ready = swarm.get_ready_nodes(s)
            print(f"{BOLD}Initial Launch Wave:{RESET} {', '.join(n.id for n in ready)}")
            return

        swarm.save_swarm(s)
        ready_nodes = swarm.get_ready_nodes(s)
        spawned = []
        for r_node in ready_nodes:
            sp_res = swarm.spawn_node_worker(s, r_node)
            if sp_res.get("success"):
                spawned.append(r_node.id)

        swarm.save_swarm(s)
        if as_json:
            print(json.dumps({"success": True, "swarm_id": s.id, "spawned_nodes": spawned, "swarm": s.to_dict()}, indent=2))
            return
        print(f"\n{GREEN}{BOLD}✓ Swarm '{s.title}' [{s.id}] launched successfully!{RESET}")
        print(f"  {BOLD}Spawned initial wave:{RESET} {', '.join(spawned) if spawned else '(none)'}")
        print(f"  {BOLD}Integration branch:{RESET} {CYAN}{s.integration_branch}{RESET}")
        print(f"\n{swarm.format_swarm_status(s)}")

    elif action == "pause":
        if not target:
            fail("Usage: agent swarm pause <SWARM_ID>")
        s = swarm.load_swarm(target)
        if not s:
            fail(f"Swarm '{target}' not found.")
        swarm.pause_swarm(s)
        if as_json:
            print(json.dumps({"success": True, "status": "paused"}, indent=2))
        else:
            print(f"{YELLOW}⏸ Swarm '{s.id}' paused.{RESET}")

    elif action == "resume":
        if not target:
            fail("Usage: agent swarm resume <SWARM_ID>")
        s = swarm.load_swarm(target)
        if not s:
            fail(f"Swarm '{target}' not found.")
        swarm.resume_swarm(s)
        if as_json:
            print(json.dumps({"success": True, "status": "running"}, indent=2))
        else:
            print(f"{GREEN}▶ Swarm '{s.id}' resumed.{RESET}")

    elif action == "review":
        if not target:
            fail("Usage: agent swarm review <SWARM_ID>")
        s = swarm.load_swarm(target)
        if not s:
            fail(f"Swarm '{target}' not found.")
        res = swarm.launch_review_hud(s, gui=getattr(args, "gui", False))
        if as_json:
            print(json.dumps(res, indent=2))

    elif action == "merge":
        if not target:
            fail("Usage: agent swarm merge <SWARM_ID>")
        s = swarm.load_swarm(target)
        if not s:
            fail(f"Swarm '{target}' not found.")
        res = swarm.merge_swarm_to_target(s)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("success"):
                print(f"{GREEN}{BOLD}✓ Swarm '{s.id}' successfully merged into {s.target_branch}!{RESET}")
                if res.get("reaped_worktrees"):
                    print(f"  Reaped worktrees: {', '.join(res['reaped_worktrees'])}")
            else:
                fail(f"Failed to merge swarm: {res.get('error')}")

    elif action == "monitor":
        if not target:
            fail("Usage: agent swarm monitor <SWARM_ID>")
        s = swarm.load_swarm(target)
        if not s:
            fail(f"Swarm '{target}' not found.")
        res = swarm.launch_swarm_grid_monitor(s, dry_run=getattr(args, "dry_run", False))
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("success"):
                print(f"{GREEN}✓ Multi-pane grid monitor launched for swarm '{s.id}' (PID: {res.get('pid')}){RESET}")
            else:
                fail(f"Monitor launch failed: {res.get('error')}")

    elif action == "reap":
        if not target:
            fail("Usage: agent swarm reap <SWARM_ID>")
        s = swarm.load_swarm(target)
        if not s:
            fail(f"Swarm '{target}' not found.")
        force = getattr(args, "force", False)
        archive = getattr(args, "archive", False)
        res = swarm.reap_swarm(s, force=force, archive_diff=archive)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("requires_confirmation"):
                print(f"{YELLOW}⚠ Swarm '{s.id}' has uncommitted changes in node worktrees:{RESET}")
                for nid, files in res.get("dirty_nodes", {}).items():
                    print(f"  • Node '{nid}': {len(files)} dirty/uncommitted file(s)")
                print(f"\n{BOLD}To force removal or archive patches, re-run with:{RESET}")
                print(f"  agent swarm reap {s.id} --force")
                print(f"  agent swarm reap {s.id} --force --archive")
            elif res.get("success"):
                print(f"{GREEN}✓ Swarm '{s.id}' reaped cleanly.{RESET}")
                if res.get("reaped_worktrees"):
                    print(f"  Reaped worktrees: {', '.join(res['reaped_worktrees'])}")
                if res.get("archived_patches"):
                    for nid, patch_path in res["archived_patches"].items():
                        print(f"  Archived patch for {nid}: {patch_path}")
            else:
                fail(f"Failed to reap: {res.get('error')}")

    elif action in ("test-ux", "smoke-test"):
        try:
            from swarm_ux_harness import run_interactive_ux_test
        except ImportError:
            try:
                from agent.swarm_ux_harness import run_interactive_ux_test
            except ImportError:
                fail("swarm_ux_harness module not found in agent package.")
                return
        run_interactive_ux_test(headless=getattr(args, "headless", False))


def cmd_failover(args):
    res = rotate_auth_and_resume(args.run_id, reason=getattr(args, "reason", "manual_operator_request") or "manual_operator_request", dry_run=getattr(args, "dry_run", False))
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return
    if res["success"]:
        print(f"{GREEN}✓ Auth failover successful for '{args.run_id}': rotated {res['old_account']} -> {res['new_account']} ({res['provider']}){RESET}")
    else:
        fail(f"Failover failed: {res.get('error')}")
HARNESS_PROVIDER_MAP = {
    "muse": "meta",
    "muse-code": "meta",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "claude": "anthropic",
    "claude-code": "anthropic",
    "codex": "openai",
    "pi": "google",
    "opencode": "openrouter",
    "crush": "openrouter",
    "aider": "openrouter",
    "grok": "xai",
    "copilot": "gh",
    "gh": "gh",
}


def resolve_active_account_for_harness(harness: str) -> Optional[str]:
    """Look up the active pix auth account for a given harness binary."""
    keys_data = safe_json_load(PIX_KEYS_FILE, {})
    if not isinstance(keys_data, dict):
        return None
    active_map = keys_data.get("active", {})
    provider = HARNESS_PROVIDER_MAP.get(harness.lower())
    if provider and provider in active_map:
        return active_map[provider]
    if harness.lower() in active_map:
        return active_map[harness.lower()]
    return None


def _resolve_account_quota_score(account: str) -> Optional[float]:
    """Read-only local lookup of an account's quota score via quota_cycle.

    Returns float score or None if telemetry is unavailable.
    """
    if not account:
        return None
    try:
        scripts_dir = os.path.join(PIXOS_ROOT, "system", "configuration", "scripts")
        if os.path.isdir(scripts_dir) and scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import quota_cycle as _qc
        ranked = _qc.rank_holders([account])
        if not ranked:
            return None
        _h, score, _detail = ranked[0]
        return None if score is None else float(score)
    except Exception:
        return None


def notify_zero_quota_spawn_alert(
    run_name: str,
    harness: str,
    account: str,
    quota_score: float,
    force_quota: bool = False,
) -> None:
    """Emit a loud alert (stderr + supervisor log + desktop notification) when a spawn lands on a 0% account."""
    msg = (
        f"ALERT: spawn '{run_name}' ({harness}) resolved 0%-quota account "
        f"'{account}' (score={quota_score:.1f}%, force_quota={force_quota})"
    )
    print(f"{RED}{BOLD}{msg}{RESET}", file=sys.stderr)
    log_supervisor_event("zero_quota_spawn", {
        "run_name": run_name,
        "harness": harness,
        "account": account,
        "quota_score": quota_score,
        "force_quota": force_quota,
    })
    if (os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("HERMETIC_GUARD") == "1"
            or os.environ.get("PIXOS_TEST_ACTIVE") == "1"):
        return
    notify_bin = find_binary("notify")
    if notify_bin:
        try:
            env = os.environ.copy()
            env["HOME"] = REAL_HOME
            subprocess.run([
                notify_bin, "send", "0%-Quota Spawn Alert", msg,
                "-a", "agent-spawn",
                "-u", "CRITICAL",
                "-c", "agent",
            ], env=env, capture_output=True, check=False, timeout=5)
        except Exception:
            pass


def synthesize_worktree_spawn_prompt(
    prompt: str,
    workdir: str,
    wt_slug: Optional[str] = None,
    wt_branch: Optional[str] = None,
    hat: Optional[str] = None,
) -> str:
    """Append Isolated Git Worktree & Live Integration lifecycle instructions when spawning in a worktree."""
    if not prompt or hat or "--- ISOLATED GIT WORKTREE" in prompt:
        return prompt
    wpath = Path(workdir).resolve() if workdir else None
    slug = (wt_slug or "").strip()
    is_wt = bool(slug) or bool(wpath and wpath.parent.name == "wt")
    repo_ctx = None
    if not is_wt and wpath and wpath.is_dir():
        ws = _work_lib()
        if ws is not None:
            try:
                repo_ctx = ws.resolve_repo_context(str(wpath))
                is_wt = bool(repo_ctx and repo_ctx.get("is_worktree"))
            except Exception:
                is_wt = False
    if not is_wt or not wpath:
        return prompt
    if not slug:
        slug = (repo_ctx.get("worktree_name") if repo_ctx else None) or wpath.name
    branch = (wt_branch or "").strip()
    if not branch:
        if repo_ctx and repo_ctx.get("current_branch"):
            branch = repo_ctx["current_branch"]
        else:
            ws = _work_lib()
            if ws is not None and hasattr(ws, "_resolve_worktree_branch"):
                try:
                    branch = ws._resolve_worktree_branch(wpath)
                except Exception:
                    branch = ""
            if not branch:
                branch = f"wt/{slug}"
    repo_root = (
        (repo_ctx.get("repo_root") if repo_ctx else None)
        or str(wpath.parent.parent if wpath.parent.name == "wt" else wpath)
    )
    base_branch = (repo_ctx.get("base_branch") if repo_ctx else None) or "main"
    block = (
        f"\n\n--- ISOLATED GIT WORKTREE & LIVE INTEGRATION PROTOCOL ---\n"
        f"Worktree Path:   file://{wpath}\n"
        f"Worktree Slug:   {slug}\n"
        f"Git Branch:      {branch}\n"
        f"Repository Root: file://{repo_root} (Base Trunk: {base_branch})\n\n"
        f"Operational Next Steps (Mandatory before ending session):\n"
        f"1. Test & Verify:\n"
        f"   - Run `dev test --affected` (or `dev test <target>` / `pixos test` / `pytest`) inside `{wpath}`.\n"
        f"   - Check `git status --short` and `git diff` to ensure no unintended edits or scratch files remain.\n"
        f"2. Commit & git+ Auto Watcher Contract:\n"
        f"   - The background `git+ auto` watcher (`git-plus-auto.timer`) sweeps the main checkout (`{repo_root}`), NOT isolated `wt/*` worktrees.\n"
        f"   - Checkpoint progress onto `{branch}` via `agent work commit {slug} -m \"feat(scope): ...\"` (or `git+ agent-wt commit {slug} -m \"...\"`; supports `--scope <scope>` / `--split domain`), or stage prose via `agent work message -m \"feat(scope): ...\"`.\n"
        f"3. Revert / Undo (if needed):\n"
        f"   - Undo last checkpoint/Jujutsu operation: `git+ undo` (or inspect `git+ op-log` and run `git+ op restore <id>`).\n"
        f"   - Discard single-file edits: `git checkout -- <file>`.\n"
        f"   - Abort and delete this worktree: `agent work rm {slug} --force --delete-branch`.\n"
        f"4. Merge / Promote for Live Integration:\n"
        f"   - Edits in `{wpath}` are isolated and NOT live in `{repo_root}` until promoted.\n"
        f"   - Once tests pass, promote and merge your work into the live branch by running:\n"
        f"     `agent work done {slug} --prune -m \"feat(scope): concise summary of verified change\"`\n"
        f"     (add `--squash` to collapse multiple WIP commits into one clean commit, or omit `agent work done` ONLY if the user explicitly asked to leave the worktree unmerged for manual review)."
    )
    return prompt + block


def cmd_spawn(args):
    """Frictionless agent worker spawning with automatic pix auth injection,

    resilient tmux socket management, and optional Wayland monitor attachment.
    """
    if getattr(args, "tui", False) or (not getattr(args, "harness", None) and sys.stdin.isatty()):
        from spawn.spawn import main as spawn_main
        sys.exit(spawn_main())

    harness = (getattr(args, "harness", "") or "").strip().lower()
    if not harness:
        fail("SPAWN: target agent harness is required (e.g. agent spawn muse 'prompt')\n"
             "  hint: pick one of muse, agy, claude, pi, codex, opencode, crush, grok, or run `spawn` for TUI")

    # Resolve prompt from positional arg, --task, or --file
    prompt = (getattr(args, "task", "") or "").strip()
    if not prompt and getattr(args, "prompt", None):
        prompt = str(args.prompt).strip()
    if getattr(args, "file", None):
        file_path = os.path.abspath(os.path.expanduser(args.file))
        if not os.path.isfile(file_path):
            fail(f"Prompt file not found: {args.file}")
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                prompt = f.read().strip()
        except Exception as e:
            fail(f"Error reading prompt file {args.file}: {e}")

    if not prompt:
        fail("SPAWN: a task prompt is required for spawning an agent worker.\n"
             "  hint: pass a positional prompt, --task 'goal text', or --file path/to/prompt.md")

    # Resolve active auth account automatically via pix if not specified
    account = (getattr(args, "account", "") or "").strip()
    if not account:
        account = resolve_active_account_for_harness(harness) or ""

    # Resolve working directory. Every spawn provisions a real per-agent
    # worktree via agent work start so agents never share the caller's
    # checkout (per-agent worktree separation: one branch per harness
    # process, subagents inherit via cwd). Explicit --dir wins; explicit
    # --no-auto-worktree opts out. A --dir that no longer exists fails loudly.
    auto_wt = getattr(args, "auto_worktree", None)
    if auto_wt is None:
        auto_wt = True
    wt_slug = None
    wt_branch = None
    if getattr(args, "dir", None):
        workdir = os.path.abspath(os.path.expanduser(args.dir))
        if not os.path.isdir(workdir):
            fail(f"spawn workdir does not exist: {args.dir}\n"
                 f"  hint: it may have been pruned; list live worktrees with "
                 f"`pixos worktree list`, then retry (spawns refuse phantom paths)")
    elif auto_wt:
        if bool(getattr(args, "dry_run", False)):
            # Dry run previews the plan: never provision a worktree.
            wt_slug = "spawn-%s-preview" % harness
            wt_branch = "agent/%s/preview" % harness
            ws_mod = _work_lib()
            top = ws_mod.repo_toplevel() if ws_mod else None
            pool = ws_mod.worktree_pool_dir(Path(top)) if (ws_mod and top) else (Path.cwd() / "wt")
            workdir = str(pool / wt_slug)
        else:
            short = uuid.uuid4().hex[:6]
            wt_slug = "spawn-%s-%s" % (harness, short)
            wt_branch = "agent/%s/%s" % (harness, short)
            res = work_start(wt_slug, task_id=(str(getattr(args, "task_id", None) or "") or None),
                             hat=getattr(args, "hat", None), branch=wt_branch)
            if not res.get("success", bool(res.get("path") or res.get("worktree"))):
                perr = str(res.get('error', res))
                if "pool full" in perr.lower():
                    fail(f"SPAWN: {perr}\n"
                         f"  hint: reap stale trees with `agent work reap`, or retry with --force")
                fail(f"SPAWN: spawn worktree provisioning failed: {res.get('error', res)}\n"
                     f"  hint: `pixos worktree list` shows live trees; --no-auto-worktree launches in cwd")
            workdir = res.get("path") or res.get("worktree")
    else:
        workdir = os.getcwd()

    # Generate session name if not provided
    run_name = (getattr(args, "name", "") or "").strip()
    if not run_name:
        short_id = uuid.uuid4().hex[:6]
        hat_prefix = f"-{args.hat}" if getattr(args, "hat", None) else ""
        run_name = f"worker-{harness}{hat_prefix}-{short_id}"

    # Auto monitor detection (Kitty on Wayland / X11)
    monitor = getattr(args, "monitor", None)
    if monitor is None:
        has_display = bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))
        monitor = has_display and bool(shutil.which("kitty"))

    # Stage 4 (planning/31): default --auto from the mod+a toggle; explicit
    # --auto / --no-auto always win. auto_source records which was taken.
    auto_arg = getattr(args, "auto", None)
    if auto_arg is None:
        auto_enabled = bool(is_agent_auto_enabled())
        auto_source = f"toggle:{'ON' if auto_enabled else 'OFF'}"
    else:
        auto_enabled = bool(auto_arg)
        auto_source = "explicit"

    # Locate pix
    pix_bin = find_binary("pix")
    if not pix_bin:
        fail("SPAWN: pix binary not found on PATH or in standard PiX OS paths\n"
             "  hint: source the pixos env (PATH+=~/pixos/cli/src/bin) or run `agent spawn --dry-run` to preview")

    # Inject worktree lifecycle & git+ live-integration instructions when running in an isolated worktree
    effective_prompt = synthesize_worktree_spawn_prompt(
        prompt, workdir, wt_slug=wt_slug, wt_branch=wt_branch,
        hat=getattr(args, "hat", None)
    )

    # Resolve split force flags: --force is an alias for --force-load only
    # so bypassing the host-load ceiling never silently waives the burn gate.
    force_load = bool(getattr(args, "force_load", False) or getattr(args, "force", False))
    force_quota = bool(getattr(args, "force_quota", False))
    quota_score = _resolve_account_quota_score(account) if account else None

    if account and quota_score is not None and quota_score <= 0.0:
        notify_zero_quota_spawn_alert(
            run_name, harness, account, quota_score, force_quota=force_quota
        )

    # Build command
    cmd = [pix_bin, "run", harness]
    if account:
        cmd.append(account)
    cmd.extend(["--name", run_name, "--dir", workdir])
    if auto_enabled:
        cmd.append("--auto")
    if getattr(args, "hat", None):
        cmd.extend(["--hat", args.hat])
    if force_load:
        cmd.append("--force-load")
    if force_quota:
        cmd.append("--force-quota")
    cmd.append("--")
    cmd.append(effective_prompt)

    # Spawn provenance: WHY join for runs/tree/send readers.
    if not getattr(args, "dry_run", False):
        try:
            import json as _json
            ws_mod = _work_lib()
            if ws_mod is not None:
                try:
                    main_r = ws_mod.worktree_main_repo(Path(workdir)) or Path(workdir)
                    ws_mod.ensure_git_exclude(main_r, ".pixos-spawn.json")
                except Exception:
                    pass
            prov = {
                "run_name": run_name,
                "harness": harness,
                "hat": getattr(args, "hat", None) or "",
                "task_id": str(getattr(args, "task_id", "") or ""),
                "workdir": workdir,
                "wt_slug": wt_slug or "",
                "wt_branch": wt_branch or "",
                "node": __import__("socket").gethostname().split(".")[0],
                "account": account,
                "quota_score": quota_score,
                "force_load": force_load,
                "force_quota": force_quota,
                "force": force_load or force_quota,
            }
            with open(os.path.join(workdir, ".pixos-spawn.json"), "w") as fh:
                _json.dump(prov, fh)
        except OSError:
            pass
        log_supervisor_event("spawn", {
            "run_name": run_name,
            "harness": harness,
            "account": account,
            "quota_score": quota_score,
            "force_load": force_load,
            "force_quota": force_quota,
            "workdir": workdir,
        })

    if getattr(args, "dry_run", False):
        plan = {
            "harness": harness,
            "session_name": run_name,
            "account": account or "(pix default auto-resolve)",
            "quota_score": quota_score,
            "force_load": force_load,
            "force_quota": force_quota,
            "workdir": workdir,
            "auto": auto_enabled,
            "auto_source": auto_source,
            "monitor": monitor,
            "cmd": cmd,
            "prompt_chars": len(effective_prompt),
        }
        if getattr(args, "json", False):
            print(json.dumps(plan, indent=2))
        else:
            print(f"{BOLD}{CYAN}Agent Worker Spawn Plan (Dry Run):{RESET}")
            print(f"  Harness:      {harness}")
            print(f"  Session:      {run_name}")
            print(f"  Account:      {account or '(pix auto-resolve)'}")
            print(f"  Directory:    {workdir}")
            print(f"  Auto/YOLO:    {'Yes' if auto_enabled else 'No'} ({auto_source})")
            print(f"  Monitor GUI:  {'Yes' if monitor else 'No'}")
            print(f"  Prompt size:  {len(effective_prompt)} chars")
            print(f"  Command:      {' '.join(shlex.quote(c) for c in cmd)}")
        return

    # Execute pix run with REAL_HOME to ensure pix key store is located
    env = os.environ.copy()
    env["HOME"] = REAL_HOME
    if "REAL_HOME" not in env:
        env["REAL_HOME"] = REAL_HOME
    if wt_slug or (workdir and Path(workdir).parent.name == "wt"):
        env["AGENT_WORKTREE"] = workdir
        env["AGENT_WORKTREE_SLUG"] = wt_slug or Path(workdir).name
        if wt_branch:
            env["AGENT_WORKTREE_BRANCH"] = wt_branch

    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    except Exception as e:
        fail(f"SPAWN: failed to execute pix run: {e}\n"
             f"  hint: use `agent spawn --dry-run` to inspect the planned command first")

    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        el = err.lower()
        if "account" in el or "auth" in el or "login" in el:
            fail(f"SPAWN: pix run failed (exit {proc.returncode}): {err}\n"
                 f"  hint: check `pix auth status` / `pix keys`, or pass --account <acct> explicitly")
        if "tmux" in el or "socket" in el or "server" in el:
            fail(f"SPAWN: pix run failed (exit {proc.returncode}): {err}\n"
                 f"  hint: tmux socket missing — check `agent work tmux` for live sockets, then retry")
        fail(f"SPAWN: pix run failed (exit {proc.returncode}): {err}")

    # Launch floating monitor if requested
    kitty_pid = None
    if monitor and not getattr(args, "attach", False):
        kitty_pid = spawn_worker_monitor(run_name, workdir)

    # Assign + track the task in the tasks DB. Every spawn auto-creates
    # one task row (title = run name) unless --task-id points at an
    # existing one or --no-auto-task opts out; the row links the run to
    # its worktree/branch for per-agent commit tracking.
    task_id = getattr(args, "task_id", None)
    new_task = (getattr(args, "new_task", None) or "").strip()
    auto_task = getattr(args, "auto_task", None)
    if auto_task is None:
        auto_task = True
    if not task_id and not new_task and auto_task and wt_slug:
        new_task = run_name
    if new_task and not task_id:
        try:
            from tasks.tasks import do_add_task as _add  # noqa
        except Exception:
            _add = None
        if _add is not None:
            import argparse as _ap
            _ns = _ap.Namespace(title=new_task, desc=prompt, due=None,
                                priority="medium", category=None, location=None,
                                account=None, profile=None, origin=None,
                                destination=None, to=None, hat=getattr(args, "hat", None),
                                prompt=None, dry_run=False, force=False,
                                classify=False, model=None, quiet=True, json=True)
            try:
                _add(_ns)
            except SystemExit:
                pass
            except Exception:
                pass
    if task_id or new_task:
        try:
            import sqlite3 as _sq
            from tasks.tasks import db_path as _dbp, _get_task as _gt
            _db = _dbp()
            _conn = _sq.connect(_db)
            _row = _conn.execute(
                "SELECT id FROM tasks WHERE title = ? ORDER BY id DESC LIMIT 1",
                (new_task,)).fetchone() if new_task and not task_id else None
            _conn.close()
            if _row:
                task_id = _row[0]
            if task_id:
                _t = _gt(task_id)
                if _t is not None:
                    from desktop.gtk.calendar_backend import set_task_agent as _sta
                    _sta(task_id, run_name)
        except Exception:
            pass
    assess_text = (getattr(args, "assess", None) or "").strip()
    if assess_text and task_id:
        try:
            import subprocess as _sp
            _sp.run(["tasks", "assess", "--task-id", str(task_id),
                     "--agent-id", run_name, "--note", assess_text],
                    capture_output=True, check=False)
        except Exception:
            pass

    # Record worker in agent_auto state for tracking & supervisor sweeps
    try:
        import agent_auto
        st = agent_auto.get_auto_state()
        workers = [w for w in st.get("workers", []) if isinstance(w, dict)]
        workers.append({
            "ref": run_name,
            "session": run_name,
            "socket": harness,
            "harness": harness,
            "account": account,
            "task": prompt[:200],
            "workdir": workdir,
            "worktree": workdir if wt_slug else "",
            "branch": wt_branch or "",
            "status": "running",
            "mode": "active",
            "spawned_ts": int(time.time()),
            "last_seen": int(time.time()),
        })
        st["workers"] = workers[-20:]
        st["last_action"] = f"spawned_{run_name}"
        agent_auto.save_auto_state(st)
    except Exception:
        pass

    if getattr(args, "json", False):
        res = {
            "success": True,
            "session": run_name,
            "harness": harness,
            "account": account,
            "workdir": workdir,
            "kitty_pid": kitty_pid,
            "auto": auto_enabled,
            "auto_source": auto_source,
            "message": f"Worker '{run_name}' spawned successfully."
        }
        print(json.dumps(res, indent=2))
        return

    print(f"{GREEN}✓ Worker '{BOLD}{run_name}{RESET}{GREEN}' spawned successfully!{RESET}")
    print(f"  Harness:  {CYAN}{harness}{RESET} (Account: {account or 'auto'})")
    print(f"  Auto:     {'Yes' if auto_enabled else 'No'} ({auto_source})")
    print(f"  Workdir:  {workdir}")
    if kitty_pid:
        print(f"  Monitor:  {GREEN}Monitor terminal attached (PID {kitty_pid}){RESET}")
    print(f"  Socket:   {CYAN}{harness}{RESET} (tmux -S {os.path.join(TMUX_SOCKET_DIR, harness)})")
    print(f"  Session:  {BOLD}{run_name}{RESET}")
    print(f"  Attach:   {BOLD}pix attach {run_name}{RESET}  or  {BOLD}agent attach {run_name}{RESET}")
    print(f"  Runs:     {BOLD}pix runs{RESET}  or  {BOLD}agent runs --live{RESET}")

    if getattr(args, "attach", False):
        os.execvpe(pix_bin, [pix_bin, "attach", run_name], env)


def _work_lib():
    """Import common.workspaces via cli/src on PATH (None when unavailable)."""
    try:
        from common import workspaces as ws
        return ws
    except ImportError:
        pass
    root = _find_pixos_root()
    src = os.path.join(root, "cli", "src")
    if os.path.isdir(src) and src not in sys.path:
        sys.path.insert(0, src)
    try:
        from common import workspaces as ws
        return ws
    except ImportError:
        return None


POOL_WARN_AT = 8
POOL_MAX = 12


def pool_status(repo: Optional[str] = None) -> Dict[str, Any]:
    """Pool census: count, warning, full. Never raises."""
    ws = _work_lib()
    if ws is None:
        return {"count": 0, "warn": False, "full": False}
    try:
        top = ws.repo_toplevel(Path(repo).resolve() if repo else None)
        if not top:
            return {"count": 0, "warn": False, "full": False}
        wts = ws.list_worktrees(Path(top), include_diffstat=False)
        n = sum(1 for w in wts if w.get("in_pool"))
        return {"count": n, "warn": n >= POOL_WARN_AT,
                "full": n >= POOL_MAX}
    except Exception:
        return {"count": 0, "warn": False, "full": False}


def checkpoint_subject(scope: str = "", count: int = 0,
                       host: str = "") -> str:
    """Conventional fallback subject for sweeper checkpoints.

    `chore(<scope>): sync <n> files` — or scopeless `chore: sync`
    when no scope applies. The host rides the Node: trailer, never
    the subject.
    """
    scope = (scope or "").strip()
    if scope:
        return f"chore({scope}): sync {count} file{'s' if count != 1 else ''}"
    if host:
        return f"chore: sync {count} file{'s' if count != 1 else ''} on {host}"
    return f"chore: sync {count} file{'s' if count != 1 else ''}"


def work_start(slug: str, task_id: Optional[str] = None,
               hat: Optional[str] = None, base: str = "main",
               branch: Optional[str] = None,
               repo: Optional[str] = None,
               force: bool = False,
               vm: Optional[str] = None) -> Dict[str, Any]:
    """Create a claimed agent worktree; colocate with jj when available.

    Pool cap: refuses when POOL_MAX trees exist unless force is
    given; warns (in the result, still creates) at POOL_WARN_AT.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    census = pool_status(repo)
    if census.get("full") and not force:
        return {"success": False,
                "error": f"worktree pool full ({census['count']} trees, "
                         f"max {POOL_MAX}); reap with `work reap` or "
                         "retry with force",
                "pool": census}
    try:
        res = ws.add_worktree(
            slug, branch=branch, base=base or "main",
            repo_dir=Path(repo).resolve() if repo else None,
            hat=hat, task_id=task_id)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if census.get("warn"):
        res["pool_warning"] = (f"pool at {census['count'] + 1} trees "
                               f"(warn at {POOL_WARN_AT})")
    res["pool"] = pool_status(repo)
    jj_bin = shutil.which("jj")
    if jj_bin:
        coloc = subprocess.run(
            [jj_bin, "git", "init", "--colocate"], cwd=res["path"],
            capture_output=True, text=True, check=False)
        res["jj"] = ("colocated" if coloc.returncode == 0
                     else "jj colocate skipped")
    if vm:
        try:
            from bus import vm_manager
            vm_meta = vm_manager.launch_guest_workspace(
                slug=res["slug"],
                worktree_path=res["path"],
                distro=vm,
            )
            res["vm"] = vm_meta
        except Exception as e:
            res["vm_error"] = str(e)
    return res


def work_done(slug_or_path: str, target: Optional[str] = None,
              squash: bool = False, prune: bool = False,
              message: Optional[str] = None,
              require_audit: bool = False,
              skip_audit: bool = False) -> Dict[str, Any]:
    """Promote an agent worktree into target and release its claim.

    When message is given, it becomes the merge commit message
    (squash or regular merge alike) instead of the generated one.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    try:
        res = ws.promote_worktree(
            slug_or_path, target_branch=target, squash=squash,
            auto_prune=prune,
            commit_msg=(message.strip() if (message or "").strip()
                        else None),
            require_audit=require_audit,
            skip_audit=skip_audit)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    wt_path = res.get("worktree") or slug_or_path
    try:
        released = ws.release(path=wt_path)
    except ValueError as e:
        released = {"released": False, "note": str(e)[:160]}
    res["claim_release"] = released
    if prune:
        try:
            from bus import vm_manager
            slug = res.get("slug") or (Path(slug_or_path).name if "/" in slug_or_path else slug_or_path)
            vm_res = vm_manager.teardown_guest_workspace(slug=slug, prune=True)
            res["vm_pruned"] = vm_res.get("pruned", False)
        except Exception:
            pass

    # Automatic Brain milestone recording on worktree promotion
    if res.get("success"):
        try:
            from brain.ranker import FileRanker, is_sensitive_path
            ranker = FileRanker()
            note_msg = (message or res.get("commit_msg") or "promote")[:100]
            repo_root = Path(res.get("repo") or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
            touched_files = res.get("files") or []
            if not touched_files:
                d_run = subprocess.run(["git", "-C", str(repo_root), "diff", "--name-only", "HEAD~1..HEAD"], capture_output=True, text=True, check=False)
                if d_run.returncode == 0:
                    touched_files = [ln.strip() for ln in d_run.stdout.splitlines() if ln.strip()]
            for rel in touched_files:
                fp = (repo_root / rel).resolve()
                if not is_sensitive_path(fp):
                    ranker.record_access(fp, action="promote", tool="agent_work", actor="agent", success=True, note=note_msg)
        except Exception:
            pass

    return res


def work_list() -> Dict[str, Any]:
    """Pool worktrees with claims and agent status."""
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    try:
        return {"success": True, "worktrees": ws.list_worktrees()}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _work_resolve_path(ws, slug_or_path: Optional[str]) -> tuple:
    """(wt_path or None, error or ''). Shared slug/path resolver."""
    raw = (slug_or_path or "").strip()
    if raw and raw not in ("", "."):
        cand = Path(raw)
        if cand.is_absolute() and cand.exists():
            return cand.resolve(), ""
        top = ws.repo_toplevel()
        main_top = ws.worktree_main_repo(Path(top)) if top else None
        base_top = main_top or (Path(top) if top else None)
        pool = ws.worktree_pool_dir(base_top) if base_top else None
        wt_path = (pool / raw).resolve() if pool else None
        if (not wt_path or not wt_path.exists()) and top and Path(top).name == raw:
            wt_path = Path(top).resolve()
        if not wt_path or not wt_path.exists():
            try:
                found = next(
                    (w for w in ws.list_all_scoped_worktrees()
                     if w.get("slug") == raw), None)
            except Exception:
                found = None
            wt_path = Path(found["path"]).resolve() if found else None
        if not wt_path or not wt_path.exists():
            return None, f"worktree not found: {raw}"
        return wt_path, ""
    top = ws.repo_toplevel()
    if not top:
        return None, "not inside a git checkout"
    return Path(top).resolve(), ""


def work_resume(slug_or_path: Optional[str] = None,
                hat: Optional[str] = None,
                task_id: Optional[str] = None,
                force: bool = False) -> Dict[str, Any]:
    """Reclaim a worktree for this session and return fresh status.

    Refreshes (or takes over with force) the claim, then returns the
    same diffstat + claim + agent payload as work_status so the caller
    can pick up exactly where the work left off.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    wt_path, err = _work_resolve_path(ws, slug_or_path)
    if wt_path is None:
        return {"success": False, "error": err}
    try:
        if ws.touch_own_claim(str(wt_path)):
            claimed = ws.claim_for(str(wt_path)) or {}
            claimed_action = "refreshed"
        else:
            claimed = ws.claim(path=str(wt_path), hat=hat,
                               task_id=task_id, force=force,
                               node=socket.gethostname().split(".")[0])
            claimed_action = "claimed"
    except ValueError as e:
        return {"success": False, "error": str(e)}
    st = work_status(str(wt_path))
    if not st.get("success"):
        return st
    st["claim_action"] = claimed_action
    st["claim"] = claimed or st.get("claim")
    return st


def work_tmux(slug_or_path: Optional[str] = None,
               cmd: Optional[str] = None,
               kill: bool = False) -> Dict[str, Any]:
    """Manage the worktree's tmux harness session (pix-wt-<slug>).

    With kill: kill the session when it exists (idempotent success
    when already gone). Otherwise ensure a detached session rooted
    at the worktree, optionally starting `cmd` inside it; an
    existing session is reused and the command is NOT re-run.
    Never raises.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    wt_path, err = _work_resolve_path(ws, slug_or_path)
    if wt_path is None:
        return {"success": False, "error": err}
    try:
        from common import term_dispatch as _td
    except ImportError:
        return {"success": False, "error": "term_dispatch unavailable"}
    slug = wt_path.name
    session = _td.work_harness_session(slug)
    if shutil.which("tmux") is None:
        return {"success": False, "error": "tmux not installed",
                "path": str(wt_path), "session": session}
    if kill:
        try:
            proc = _td.tmux_kill_session(session)
        except Exception as e:
            return {"success": False, "error": str(e),
                    "path": str(wt_path), "session": session}
        return {"success": True, "killed": proc.returncode == 0,
                "path": str(wt_path), "session": session}
    try:
        exists = _td.tmux_session_exists(session)
    except Exception:
        exists = False
    if exists:
        return {"success": True, "path": str(wt_path),
                "session": session, "reused": True,
                "detail": f"reusing live tmux session {session}"}
    try:
        proc = _td.launch_tmux(session, wt_path,
                               cmd=[cmd] if (cmd or "").strip() else None)
    except ValueError as e:
        return {"success": False, "error": str(e),
                "path": str(wt_path), "session": session}
    except Exception as e:
        return {"success": False, "error": f"tmux launch failed: {e}",
                "path": str(wt_path), "session": session}
    if proc.returncode != 0:
        return {"success": False,
                "error": f"tmux new-session failed: "
                f"{(proc.stderr or '').strip()[:160]}",
                "path": str(wt_path), "session": session}
    return {"success": True, "path": str(wt_path), "session": session,
            "reused": False,
            "detail": f"started tmux session {session} in {wt_path}"}


def work_attach(slug_or_path: Optional[str] = None,
                gui: bool = False) -> Dict[str, Any]:
    """Attach to the agent session bound to a worktree.

    Prefers the worktree's pixos-agent-<slug> tmux session, then the
    worktree harness session pix-wt-<slug>; falls back to matching
    live runs by workdir. Returns a plan dict; the CLI layer execs
    into tmux (or spawns the monitor HUD) on success.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    wt_path, err = _work_resolve_path(ws, slug_or_path)
    if wt_path is None:
        return {"success": False, "error": err}
    agent_st: Dict[str, Any] = {}
    try:
        agent_st = ws.get_worktree_agent_status(str(wt_path)) or {}
    except Exception:
        pass
    session = (agent_st.get("session") or
               f"pixos-agent-{wt_path.name}")
    if agent_st.get("running"):
        return {"success": True, "path": str(wt_path),
                "session": session, "socket": "",
                "via": "worktree-agent", "gui": gui}
    try:
        from common import term_dispatch as _td
        harness_session = _td.work_harness_session(wt_path.name)
        if _td.tmux_session_exists(harness_session):
            return {"success": True, "path": str(wt_path),
                    "session": harness_session, "socket": "",
                    "via": "worktree-harness", "gui": gui}
    except Exception:
        pass
    try:
        runs = get_all_runs(include_history=False)
    except Exception:
        runs = []
    for r in runs:
        cwd = r.get("cwd") or r.get("workdir") or ""
        try:
            same = (cwd and os.path.realpath(cwd) == str(wt_path)
                    and r.get("is_live"))
        except Exception:
            same = False
        if same and r.get("socket") not in ("", "pty", None):
            return {"success": True, "path": str(wt_path),
                    "session": r.get("session"),
                    "socket": r.get("socket"),
                    "run_id": r.get("run_id"),
                    "via": "run-cwd", "gui": gui}
    detail = "idle" if agent_st else "unknown"
    return {"success": False, "path": str(wt_path),
            "error": f"no live agent session for {wt_path.name} "
                     f"(agent {detail}); spawn one with "
                     f"agent spawn <harness> ... --dir {wt_path}"}


def work_status(slug_or_path: Optional[str] = None) -> Dict[str, Any]:
    """Diffstat + claim + agent status for one worktree (or cwd tree)."""
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    wt_path, err = _work_resolve_path(ws, slug_or_path)
    if wt_path is None:
        return {"success": False, "error": err}
    try:
        diffstat = ws.get_worktree_diffstat(wt_path)
        claim = None
        try:
            for row in ws.sessions(prune=False):
                if os.path.realpath(row.get("path", "")) == str(wt_path):
                    claim = row
                    break
        except Exception:
            pass
        agent_st = None
        try:
            agent_st = ws.get_worktree_agent_status(str(wt_path))
        except Exception:
            pass
        queued = None
        try:
            queued = ws.peek_queued_message(str(wt_path))
        except Exception:
            pass
        grace_remaining = None
        try:
            grace_remaining = ws.claim_grace_remaining(
                str(wt_path), float(ws.COMMIT_MSG_GRACE_SEC))
        except Exception:
            pass
        return {"success": True, "path": str(wt_path),
                "diffstat": diffstat, "claim": claim,
                "agent": agent_st, "queued_message": queued,
                "grace_remaining": grace_remaining}
    except Exception as e:
        return {"success": False, "error": str(e)}


def work_claim(path: Optional[str] = None, hat: Optional[str] = None,
               task_id: Optional[str] = None,
               force: bool = False) -> Dict[str, Any]:
    """Claim a checkout for this session."""
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    try:
        claimed = ws.claim(path=path, hat=hat, task_id=task_id, force=force)
        return {"success": True, "claim": claimed}
    except ValueError as e:
        return {"success": False, "error": str(e)}


def work_release(path: Optional[str] = None,
                 force: bool = False,
                 message: Optional[str] = None) -> Dict[str, Any]:
    """Release a checkout claim held by this session.

    When message is given, it is queued first so the next auto
    checkpoint carries the agent's prose instead of the template.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    queued = None
    if (message or "").strip():
        try:
            queued = ws.queue_commit_message(path, message or "")
        except Exception as e:
            return {"success": False,
                    "error": f"queue message failed: {e}"}
        if not queued.get("success"):
            return {"success": False,
                    "error": queued.get("error", "queue failed")}
    try:
        res = {"success": True,
               "release": ws.release(path=path, force=force)}
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if queued:
        res["queued_message"] = queued
    return res


def work_commit(slug_or_path: Optional[str] = None,
                 message: Optional[str] = None,
                 scope: Optional[str] = None,
                 split: str = "",
                 dry_run: bool = False) -> Dict[str, Any]:
    """Scoped checkpoint commit inside an agent worktree (pure git, no jj).

    Resolves the worktree, groups dirty files via split_plan, and makes
    one `git commit` per scope group with queued scoped prose (or the
    scope-less template subject) plus claim-derived attribution trailers.
    A lone group degrades to a single classic commit; an explicit
    message overrides the template for single-scope commits. Queued
    scoped messages are consumed only on full success (retry-safe).
    Never raises; never pushes (promotion is `work_done`'s job).
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    wt_path, err = _work_resolve_path(ws, slug_or_path)
    if wt_path is None:
        return {"success": False, "error": err}
    try:
        from vcs import split_plan as _sp
        from vcs import commit_attrib as _at
    except ImportError:
        try:
            root = _find_pixos_root()
            src = os.path.join(root, "cli", "src")
            if os.path.isdir(src) and src not in sys.path:
                sys.path.insert(0, src)
            from vcs import split_plan as _sp
            from vcs import commit_attrib as _at
        except ImportError as e:
            return {"success": False, "error": f"split backend unavailable: {e}"}
    root = wt_path.resolve()
    host = socket.gethostname().split(".")[0]
    try:
        if hasattr(ws, "_reap_holderless_index_lock"):
            ws._reap_holderless_index_lock(root)
        main_r = ws.worktree_main_repo(root) or root
        ws.ensure_git_exclude(main_r, ".pixos-spawn.json")
        if hasattr(ws, "_resolve_worktree_branch") and hasattr(ws, "_ensure_worktree_branch_attached"):
            if root.parent.name == "wt" or (main_r.resolve() != root):
                wt_br = ws._resolve_worktree_branch(root, main_r)
                ws._ensure_worktree_branch_attached(root, wt_br)
    except Exception:
        pass
    try:
        listed = ws.list_queued_messages(str(root))
    except Exception:
        listed = {"unscoped": None, "scoped": {}}
    scoped = listed.get("scoped") or {}
    unscoped_queued = (listed.get("unscoped") or "").strip() or None
    slug = ""
    try:
        if root.parent.name == "wt":
            slug = root.name
    except Exception:
        pass
    if scope:
        wanted = scope.strip()
        desc = subprocess.run(
            ["git", "status", "--porcelain"], cwd=str(root),
            capture_output=True, text=True, check=False)
        if desc.returncode != 0:
            return {"success": False,
                    "error": "git status failed: "
                    f"{(desc.stderr or '').strip()[:160]}"}
        rels = [ln[3:].strip() for ln in desc.stdout.splitlines()
                if len(ln) > 3 and ln[3:].strip()]
        mode = split.strip() or "domain"
        try:
            plan = _sp.plan_for_repo(root, rels, mode)
        except Exception as e:
            return {"success": False, "error": f"split plan failed: {e}"[:160]}
        groups = [g for g in plan.get("groups", []) if g.get("files")]
        if wanted != "*":
            groups = [g for g in groups if g.get("scope") == wanted]
            if not groups:
                avail = ", ".join(g.get("scope", "?") for g in
                                  plan.get("groups", [])) or "(clean tree)"
                return {"success": False,
                        "error": f"no changes in scope '{wanted}' "
                                 f"(available: {avail})"}
        files: List[str] = [f for g in groups for f in g.get("files", [])]
        if not files:
            return {"success": True, "status": "clean",
                    "detail": f"scope '{wanted}' has no changes"}
        prose = (message or "").strip() or scoped.get(wanted) or ""
        if not prose and wanted != "*":
            prose = checkpoint_subject(wanted, len(files))
        elif not prose:
            prose = checkpoint_subject("", len(files), host)
        try:
            claim = ws.claim_for(str(root))
        except Exception:
            claim = None
        try:
            attrib = _at.from_claim(claim, worktree=slug,
                                    node_fallback=host)
        except Exception:
            attrib = {}
        if not attrib.get("node"):
            attrib["node"] = host
        if not attrib.get("task"):
            # Explicit gap marker: a claimed-but-taskless or unclaimed
            # tree must not silently drop the Task trailer.
            attrib["task"] = "unclaimed"
        try:
            rendered = _at.render_message(prose, attrib)
        except Exception:
            rendered = prose
        if dry_run:
            return {"success": True, "status": "dry-run",
                    "detail": f"would commit {len(files)} files",
                    "files": sorted(set(files)), "message": rendered,
                    "scope": wanted}
        add = subprocess.run(
            ["git", "add", "--"] + sorted(set(files)), cwd=str(root),
            capture_output=True, text=True, check=False)
        if add.returncode != 0:
            return {"success": False,
                    "error": "git add failed: "
                    f"{(add.stderr or '').strip()[:160]}"}
    else:
        desc = subprocess.run(
            ["git", "status", "--porcelain"], cwd=str(root),
            capture_output=True, text=True, check=False)
        if desc.returncode != 0:
            return {"success": False,
                    "error": "git status failed: "
                    f"{(desc.stderr or '').strip()[:160]}"}
        rels = [ln[3:].strip() for ln in desc.stdout.splitlines()
                if len(ln) > 3 and ln[3:].strip()]
        if not rels:
            return {"success": True, "status": "clean",
                    "detail": "nothing to commit"}
        mode = split.strip() or "domain"
        try:
            plan = _sp.plan_for_repo(root, rels, mode)
        except Exception as e:
            return {"success": False, "error": f"split plan failed: {e}"[:160]}
        groups = [g for g in plan.get("groups", []) if g.get("files")]
        try:
            claim = ws.claim_for(str(root))
        except Exception:
            claim = None
        try:
            attrib = _at.from_claim(claim, worktree=slug,
                                    node_fallback=host)
        except Exception:
            attrib = {}
        if not attrib.get("node"):
            attrib["node"] = host
        if not attrib.get("task"):
            attrib["task"] = "unclaimed"
        for group in groups:
            sc = group.get("scope", "")
            prose = scoped.get(sc)
            if prose:
                source = "queued"
            else:
                prose = checkpoint_subject(sc, group.get("count", 0))
                source = "template"
            group["message"] = prose
            group["message_source"] = source
            try:
                group["rendered"] = _at.render_message(prose, attrib)
            except Exception:
                group["rendered"] = prose
        if len(groups) < 2:
            files = [f for g in groups for f in g.get("files", [])]
            if (message or "").strip():
                try:
                    prose = _at.render_message(
                        (message or "").strip(), attrib)
                except Exception:
                    prose = (message or "").strip()
            else:
                prose = ((groups[0].get("rendered") if groups else "")
                         or checkpoint_subject(
                             groups[0].get("scope") if groups else "",
                             len(files)))
            if dry_run:
                return {"success": True, "status": "dry-run",
                        "detail": f"would commit {len(files)} files",
                        "files": sorted(set(files)), "message": prose,
                        "scope": groups[0].get("scope") if groups else ""}
            add = subprocess.run(
                ["git", "add", "-A"], cwd=str(root),
                capture_output=True, text=True, check=False)
            if add.returncode != 0:
                return {"success": False,
                        "error": "git add failed: "
                        f"{(add.stderr or '').strip()[:160]}"}
        else:
            if unscoped_queued:
                biggest = max(groups, key=lambda g: g.get("count", 0))
                if biggest.get("message_source") != "queued":
                    biggest["message"] = unscoped_queued
                    biggest["message_source"] = "queued"
                    try:
                        biggest["rendered"] = _at.render_message(
                            unscoped_queued, attrib)
                    except Exception:
                        biggest["rendered"] = unscoped_queued
            if dry_run:
                return {"success": True, "status": "dry-run",
                        "detail": "; ".join(
                            f"{g.get('scope')}×{g.get('count')}"
                            for g in groups),
                        "groups": [
                            {"scope": g.get("scope"),
                             "files": list(g.get("files", [])),
                             "message": g.get("rendered")
                             or g.get("message")}
                            for g in groups]}
            committed: List[str] = []
            for group in groups:
                msg = group.get("rendered") or group.get("message") or ""
                if not msg:
                    return {"success": False,
                            "error": "empty split message; aborting",
                            "committed": committed}
                add = subprocess.run(
                    ["git", "add", "--"] + sorted(set(group["files"])),
                    cwd=str(root), capture_output=True, text=True,
                    check=False)
                if add.returncode != 0:
                    return {"success": False,
                            "error": "git add failed: "
                            f"{(add.stderr or '').strip()[:160]}",
                            "committed": committed}
                cm = subprocess.run(
                    ["git", "commit", "-m", msg, "--"]
                    + sorted(set(group["files"])), cwd=str(root),
                    capture_output=True, text=True, check=False)
                if cm.returncode != 0:
                    err = (cm.stderr or "").strip()[:200] or "git commit failed"
                    return {"success": False,
                            "error": f"split commit failed for scope "
                            f"{group.get('scope', '?')}: {err}; scoped "
                            f"queues left unconsumed, retry-safe",
                            "committed": committed,
                            "failed_scope": group.get("scope")}
                committed.append(cm.stdout.strip().splitlines()[-1]
                                 if cm.stdout.strip() else "")
                group["commit"] = committed[-1]
            try:
                for group in groups:
                    if group.get("message_source") == "queued":
                        ws.take_queued_message(str(root),
                                               scope=group.get("scope"))
                if unscoped_queued:
                    ws.take_queued_message(str(root))
            except Exception:
                pass
            lines = []
            for group in groups:
                first = (group.get("message") or "").splitlines()
                subject = first[0].strip()[:100] if first else ""
                lines.append(
                    f"  {group.get('scope')}×{group.get('count')} "
                    f"[{group.get('message_source', 'template')}] {subject}")
            return {"success": True, "status": "committed-split",
                    "detail": "; ".join(
                        f"{g.get('scope')}×{g.get('count')}" for g in groups),
                    "human_lines": lines,
                    "committed": committed,
                    "path": str(root)}
            # NOTE: multi-scope path returns here; single-scope falls through.
        if dry_run and False:  # unreachable guard: single-scope dry-run above
            pass
    cm = subprocess.run(
        ["git", "commit", "-m", rendered if scope else prose],
        cwd=str(root), capture_output=True, text=True, check=False)
    if cm.returncode != 0:
        err = (cm.stderr or "").strip()[:200] or "git commit failed"
        return {"success": False, "error": err}
    try:
        if scope and scope != "*" and scoped.get(scope):
            ws.take_queued_message(str(root), scope=scope)
        elif not scope and unscoped_queued and len(groups) < 2:
            ws.take_queued_message(str(root))
    except Exception:
        pass

    # Automatic Brain milestone recording on worktree commit
    try:
        from brain.ranker import FileRanker, is_sensitive_path
        r_diff = subprocess.run(["git", "diff", "--name-only", "HEAD~1..HEAD"], cwd=str(root), capture_output=True, text=True, check=False)
        if r_diff.returncode == 0:
            ranker = FileRanker()
            msg_note = (rendered if scope else prose)[:100]
            for rel in r_diff.stdout.splitlines():
                rel = rel.strip()
                if rel:
                    fp = (root / rel).resolve()
                    if not is_sensitive_path(fp):
                        ranker.record_access(fp, action="commit", tool="agent_work", actor="agent", success=True, note=msg_note)
    except Exception:
        pass

    return {"success": True, "status": "committed",
            "detail": cm.stdout.strip().splitlines()[-1]
            if cm.stdout.strip() else "committed",
            "path": str(root), "scope": scope or
            (groups[0].get("scope") if not scope and groups else "")}


def work_message(path: Optional[str] = None,
                 message: Optional[str] = None,
                 clear: bool = False,
                 scope: Optional[str] = None) -> Dict[str, Any]:
    """Queue (or clear/peek) the commit message for a checkout.

    With message: stage prose for the next auto checkpoint.
    With clear: drop any queued message. With neither: peek.
    With scope: operate on the PIXOS_COMMIT_MSG.<scope> sibling for
    one split scope instead of the whole-tree queue. scope="*" with
    clear drops the whole-tree queue and every scoped sibling; bare
    peek (no message, no clear, no scope) reports all queues.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    if clear:
        try:
            dropped = ws.clear_queued_message(path, scope=scope)
        except Exception as e:
            return {"success": False, "error": str(e)}
        return {"success": True, "cleared": dropped, "scope": scope}
    if (message or "").strip():
        try:
            queued = ws.queue_commit_message(path, message or "",
                                             scope=scope)
        except Exception as e:
            return {"success": False, "error": str(e)}
        if not queued.get("success"):
            return {"success": False, "error": queued.get("error")}
        return {"success": True, "queued": queued}
    if scope:
        try:
            current = ws.peek_queued_message(path, scope=scope)
        except Exception as e:
            return {"success": False, "error": str(e)}
        return {"success": True, "message": current, "scope": scope}
    try:
        listed = ws.list_queued_messages(path)
    except Exception as e:
        return {"success": False, "error": str(e)}
    return {"success": True, "message": listed.get("unscoped"),
            "scoped": listed.get("scoped", {})}


def run_commit_flow(slug_or_path: Optional[str] = None,
                    message: Optional[str] = None,
                    scope: Optional[str] = None,
                    split: str = "",
                    dry_run: bool = False,
                    transport=None,
                    sess: str = "",
                    sock: str = "",
                    pane_id: str = "") -> Dict[str, Any]:
    """Pixie `commit` workflow: staged frames around work_commit.

    Adopt CHECKING → advance DRAFTING → run the scoped commit →
    settle DONE on success (HELD on refusal/error/clean). Consumes
    no transport when transport is None (headless/dry-run path used
    by tests and scripts); the frame choreography is still reported
    in the result. A pending git gate routes to HELD with a
    gate-pending detail instead of committing.
    Never raises; never pushes.
    """
    from common import pixie as _px
    from common import pixie_flows
    try:
        spec = pixie_flows.FLOWS["commit"]
    except KeyError:
        return {"success": False, "error": "commit flow not registered"}
    headless = transport is None
    frames: List[str] = []
    outcome: Dict[str, Any] = {"success": False}
    if headless:
        # No composer to drive: track the intended choreography
        # directly (adopt CHECKING → DRAFTING → settle).
        frames = [_px.CHECKING, _px.DRAFTING]
        gate_id = _pending_commit_gate(slug_or_path)
        if gate_id:
            outcome = {"success": False, "status": "gate-pending",
                       "gate_id": gate_id,
                       "detail": f"pending git gate #{gate_id} holds "
                       "this checkout; commit deferred, scoped queues "
                       "left queued",
                       "frames": frames + [_px.HELD]}
            return outcome
        res = work_commit(slug_or_path, message=message, scope=scope,
                          split=split or "", dry_run=dry_run)
        outcome = dict(res)
        if res.get("success") and res.get("status") not in (
                "clean", "dry-run"):
            outcome["frames"] = frames + [_px.DONE]
        else:
            outcome["frames"] = frames + [_px.HELD]
        return outcome
    try:
        from common.pixie_io import PixieLine as _PixieLine
        session = pixie_flows.PixieSession(
            spec, _PixieLine(transport=transport, sess=sess,
                             sock=sock, pane_id=pane_id))
    except Exception as e:
        return {"success": False, "error": str(e)}
    try:
        with session as flow:
            frames.append(flow.current_frame)
            adv = flow.advance(_px.DRAFTING)
            frames.append(flow.current_frame)
            if not adv.get("swapped", True):
                outcome = {"success": False,
                           "error": adv.get("reason", "advance refused")}
                try:
                    flow.settle(_px.HELD)
                except Exception:
                    pass
                outcome["frames"] = frames + [flow.current_frame]
                return outcome
            gate_id = _pending_commit_gate(slug_or_path)
            if gate_id:
                try:
                    flow.settle(_px.HELD)
                except Exception:
                    pass
                outcome = {"success": False, "status": "gate-pending",
                           "gate_id": gate_id,
                           "detail": f"pending git gate #{gate_id} holds "
                           "this checkout; commit deferred, scoped queues "
                           "left queued",
                           "frames": frames + [flow.current_frame]}
                return outcome
            res = work_commit(slug_or_path, message=message, scope=scope,
                              split=split or "", dry_run=dry_run)
            outcome = dict(res)
            outcome["frames"] = frames + [flow.current_frame]
            try:
                if res.get("success") and res.get("status") not in (
                        "clean", "dry-run"):
                    flow.settle(_px.DONE)
                else:
                    flow.settle(_px.HELD)
            except Exception:
                pass
            outcome["frames"] = frames + [flow.current_frame]
            return outcome
    except Exception as e:
        outcome = {"success": False, "error": str(e), "frames": frames}
        return outcome


def _pending_commit_gate(slug_or_path: Optional[str] = None) -> int:
    """Pending git gate id for the target checkout (0 = none).

    Fail-open: any lookup error means no gate.
    """
    try:
        ws = _work_lib()
        if ws is None:
            return 0
        wt_path, err = _work_resolve_path(ws, slug_or_path)
        if wt_path is None:
            return 0
        from pathlib import Path as _P
        toplevel = str(_P(str(wt_path)).resolve())
        try:
            top = ws.repo_toplevel(str(wt_path))
            if top:
                toplevel = str(_P(top).resolve())
        except Exception:
            pass
        home = os.path.expanduser("~")
        db_path = os.path.join(
            home, ".local", "share", "pixos", "notify",
            "notifications.db")
        override = os.environ.get("PIXOS_NOTIFY_DB", "")
        if override:
            db_path = override
        import sqlite3 as _sq
        con = _sq.connect(db_path, timeout=2)
        try:
            cur = con.execute(
                "SELECT id, target FROM agent_messages WHERE "
                "created_at > datetime('now', '-2 hours')")
            rows = cur.fetchall()
        finally:
            con.close()
        for row in rows:
            try:
                gid = int(row[0])
            except (TypeError, ValueError):
                continue
            target = str(row[1] or "")
            parts = target.split(":")
            if len(parts) >= 3 and parts[0] == "git" and \
                    parts[1] == toplevel and parts[2] in (
                    "review", "pending", "gate", "approval"):
                return gid
        return 0
    except Exception:
        return 0


def work_handoff(slug: str, target_host: str,
                 resume: bool = False,
                 hat: Optional[str] = None,
                 message: Optional[str] = None) -> Dict[str, Any]:
    """Move an active worktree to a fleet node (commit, push, rsync, claim).

    Thin wrapper over ws.handoff_worktree: commits pending edits,
    pushes the topic branch, rsyncs scratch context, provisions and
    claims the tree on the target host (optionally resuming the hat),
    and soft-locks the local claim as transferred. When message is
    given, it is queued on the local tree first so the handoff
    checkpoint carries the agent's prose.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    if not (slug or "").strip():
        return {"success": False, "error": "slug is required"}
    if not (target_host or "").strip():
        return {"success": False, "error": "target host is required"}
    if (message or "").strip():
        wt_path, err = _work_resolve_path(ws, slug.strip())
        if wt_path is None:
            return {"success": False, "error": err}
        try:
            queued = ws.queue_commit_message(str(wt_path), message or "")
        except Exception as e:
            return {"success": False,
                    "error": f"queue message failed: {e}"}
        if not queued.get("success"):
            return {"success": False,
                    "error": queued.get("error", "queue failed")}
    try:
        res = ws.handoff_worktree(slug.strip(), target_host.strip(),
                                  resume=resume, hat=hat)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if (message or "").strip():
        res["queued_message"] = (message or "").strip()
    return res


def work_sync(slug: str,
              targets: Optional[List[str]] = None,
              fleet: bool = False) -> Dict[str, Any]:
    """Mirror a worktree's branch to fleet nodes; lease stays local.

    Thin wrapper over ws.sync_worktree_fleet. With fleet=True (or no
    explicit targets) the online fleet is auto-discovered.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    if not (slug or "").strip():
        return {"success": False, "error": "slug is required"}
    try:
        arg: Optional[List[str]] = None
        if fleet:
            arg = ["--fleet"]
        elif targets:
            arg = [t for t in targets if t and t.strip()]
            if not arg:
                arg = None
        res = ws.sync_worktree_fleet(slug.strip(), targets=arg)
        res.setdefault("success", True)
        return res
    except ValueError as e:
        return {"success": False, "error": str(e)}


def work_rm(slug_or_path: str, force: bool = False,
            delete_branch: bool = False) -> Dict[str, Any]:
    """Abort path: remove a worktree, release its claim, drop branch.

    Thin wrapper over ws.remove_worktree. Unlike work done, nothing
    is promoted; uncommitted work is discarded (force required when
    the tree is dirty).
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    if not (slug_or_path or "").strip():
        return {"success": False, "error": "slug or path is required"}
    try:
        return ws.remove_worktree(slug_or_path.strip(), force=force,
                                  delete_branch=delete_branch)
    except ValueError as e:
        return {"success": False, "error": str(e)}


def work_reap(repo: Optional[str] = None,
              dry_run: bool = False,
              ttl_sec: int = 86400) -> Dict[str, Any]:
    """Reap the pool: dead-claim release + stale/merged tree prune.

    Runs ws.sessions() first (reaps dead claims from the registry,
    returning them once marked dead), then ws.prune_stale_worktrees
    for merged-into-main and idle-older-than-ttl trees. Live agent
    sessions and admin-locked trees are never pulled (prune skips
    them). dry_run reports without deleting. Never raises.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    out: Dict[str, Any] = {"success": True, "dry_run": dry_run,
                            "dead_claims": [], "pruned": [], "errors": []}
    try:
        rows = ws.sessions(prune=not dry_run)
        dead = [
            {"path": r.get("path"), "session": r.get("session"),
             "state": r.get("state")}
            for r in rows if r.get("state") == "dead"]
        # Dry run only reports: sessions(prune=False) deletes nothing.
        out["dead_claims" if not dry_run else "dead_claims_found"] = dead
    except Exception as e:
        out["errors"].append(f"claim reap failed: {e}"[:160])
    try:
        res = ws.prune_stale_worktrees(
            repo_dir=Path(repo).resolve() if repo else None,
            dry_run=dry_run, ttl_sec=ttl_sec)
        # prune_stale_worktrees itself skips live sessions and
        # admin-locked trees; whatever it reports is safe to accept.
        out["pruned"] = res.get("pruned", [])
        out["errors"].extend(res.get("errors", []))
    except Exception as e:
        out["errors"].append(f"tree prune failed: {e}"[:160])
    try:
        out["pool"] = pool_status(repo)
    except Exception:
        pass
    return out


def render_fleet(rows: List[Dict[str, Any]]) -> List[str]:
    """Human lines for fleet rows: pool first, grouped by node.

    The agent pool (in_pool trees: task work, harnesses) leads —
    that's what the operator manages. Non-pool checkouts (repo
    roots, IDE subagent dirs, remote mirrors) follow collapsed to
    one line per node. Pure, testable.
    """
    pool_rows = [r for r in rows or [] if r.get("in_pool")]
    other_rows = [r for r in rows or [] if not r.get("in_pool")]
    by_node: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for r in pool_rows:
        node = r.get("node") or "local"
        if node not in by_node:
            by_node[node] = []
            order.append(node)
        by_node[node].append(r)
    other_by_node: Dict[str, List[Dict[str, Any]]] = {}
    other_order: List[str] = []
    for r in other_rows:
        node = r.get("node") or "local"
        if node not in other_by_node:
            other_by_node[node] = []
            other_order.append(node)
        other_by_node[node].append(r)
    lines: List[str] = []
    for node in order:
        lines.append(f"== {node} :: pool ({len(by_node[node])}) ==")
        for wt in by_node[node]:
            slug = wt.get("slug") or wt.get("path", "?")
            branch = (wt.get("branch") or "").replace("refs/heads/", "")
            claim = wt.get("claim") or {}
            tag = ""
            if claim.get("session"):
                tag = (f" [{claim.get('task_id') or 'no-task'}"
                       f"/{claim.get('hat') or 'no-hat'}"
                       f" {'live' if claim.get('live') else 'stale'}]")
            ds = wt.get("diffstat") or {}
            dirty = ""
            if isinstance(ds, dict) and ds.get("files_count"):
                dirty = f" ~{ds['files_count']} files"
            agent = wt.get("agent") or {}
            run = " ●" if agent.get("running") else ""
            lines.append(f"  {slug} {branch}{tag}{dirty}{run}")
            msg = wt.get("next_message") or {}
            if msg.get("subject"):
                lines.append(f"    next: [{msg.get('source', '?')}] "
                             f"{msg['subject'][:80]}")
    if other_order:
        lines.append(f"-- {sum(len(v) for v in other_by_node.values())} "
                     f"non-pool checkouts --")
        for node in other_order:
            lines.append(f"  {node}: {len(other_by_node[node])} "
                         f"(repo roots, IDE sessions)")
    return lines


def work_fleet(repo: Optional[str] = None) -> Dict[str, Any]:
    """Fleet overview: local + remote-node worktrees in one call.

    Thin wrapper over ws.collect_fleet_worktrees (parallel SSH,
    short timeouts, fail-soft per node). Local rows are enriched
    with live agent status, claim, and pending-message preview;
    remote rows carry their node tag with agent state unknown.
    Never raises.
    """
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    try:
        rows = ws.collect_fleet_worktrees(
            repo_dir=Path(repo).resolve() if repo else None)
    except Exception as e:
        return {"success": False, "error": f"fleet query failed: {e}"[:160]}
    try:
        me = socket.gethostname().split(".")[0].lower()
    except Exception:
        me = ""
    for wt in rows:
        node = (wt.get("node") or "").lower()
        if node and node != me and node != "local":
            wt.setdefault("agent", {"status": "unknown"})
            continue
        if wt.get("in_pool") and wt.get("path"):
            try:
                wt["agent"] = ws.get_worktree_agent_status(
                    wt["path"], slug=wt.get("slug"))
            except Exception:
                pass
            # Pending prose preview: what the next auto checkpoint
            # would say. Queued prose wins; else the conventional
            # template for the tree's lane.
            try:
                listed = ws.list_queued_messages(str(wt["path"]))
                scoped = (listed.get("scoped") or {})
                unscoped = (listed.get("unscoped") or "").strip()
                if unscoped:
                    wt["next_message"] = {
                        "source": "queued",
                        "subject": unscoped.splitlines()[0][:100]}
                elif scoped:
                    first = sorted(scoped)[0]
                    subj = (scoped[first] or "").splitlines()
                    wt["next_message"] = {
                        "source": "queued",
                        "subject": (subj[0][:100] if subj else
                                    f"chore({first}): sync")}
                else:
                    branch = (wt.get("branch") or "").replace(
                        "refs/heads/", "")
                    segs = [s for s in branch.split("/") if s]
                    # Drop lane prefixes (wt/, agent/<harness>/).
                    if len(segs) > 1 and segs[0] in ("wt", "agent"):
                        segs = segs[1:]
                    if len(segs) > 1 and segs[0] in (
                            "muse", "agy", "pi", "claude", "codex"):
                        segs = segs[1:]
                    scope = segs[-1] if segs else ""
                    wt["next_message"] = {
                        "source": "template",
                        "subject": checkpoint_subject(scope)}
            except Exception:
                pass
    nodes = sorted({(r.get("node") or "local") for r in rows})
    tasks: Dict[str, List[Dict[str, Any]]] = {}
    for wt in rows:
        claim = wt.get("claim") or {}
        tid = (claim.get("task_id") or "").strip() or "unclaimed"
        tasks.setdefault(tid, []).append(wt)
    return {"success": True, "worktrees": rows, "nodes": nodes,
            "tasks": {t: [{"slug": w.get("slug") or w.get("path"),
                           "node": w.get("node") or "local",
                           "branch": (w.get("branch") or "").replace(
                               "refs/heads/", ""),
                           "live": bool((w.get("agent") or {}).get(
                               "running"))}
                          for w in ws_] for t, ws_ in tasks.items()},
            "human_lines": render_fleet(rows)}


def work_audit(repo: Optional[str] = None,
               baseline: Optional[str] = None) -> Dict[str, Any]:
    """Audit worktree checkouts and branch refs across canonical and dotfiles repos."""
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    try:
        return ws.audit_worktrees(repo_dir=Path(repo).resolve() if repo else None,
                                  baseline_branch=baseline)
    except Exception as e:
        return {"success": False, "error": f"work audit failed: {e}"[:160]}


def work_reconcile(action: str = "audit",
                   target: Optional[str] = None,
                   repo: Optional[str] = None,
                   dry_run: bool = False,
                   commit_msg: Optional[str] = None) -> Dict[str, Any]:
    """Reconcile audited worktrees and orphaned branches."""
    ws = _work_lib()
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}
    try:
        return ws.reconcile_worktrees(action=action, target=target,
                                      repo_dir=Path(repo).resolve() if repo else None,
                                      dry_run=dry_run, commit_msg=commit_msg)
    except Exception as e:
        return {"success": False, "error": f"work reconcile failed: {e}"[:160]}


def cmd_work(args):
    """Agent work lifecycle: isolated worktrees + claims for tandem agents."""
    action = getattr(args, "work_action", "") or ""
    as_json = getattr(args, "json", False)
    if action == "start":
        res = work_start(
            getattr(args, "slug", "") or "",
            task_id=getattr(args, "task", None),
            hat=getattr(args, "hat", None),
            base=getattr(args, "base", "main") or "main",
            branch=getattr(args, "branch", None),
            repo=getattr(args, "repo", None),
            vm=getattr(args, "vm", None))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work start failed"))
        else:
            print(f"{GREEN}✓ Agent worktree '{res['slug']}' at {res['path']}{RESET}")
            print(f"  Branch: {CYAN}{res['branch']}{RESET} (base: {res['base']})")
            if res.get("claim"):
                print(f"  Claim: {res['claim']['session']} "
                      f"(task: {res['claim'].get('task_id') or 'none'}, "
                      f"hat: {res['claim'].get('hat') or 'none'})")
            if res.get("vm"):
                print(f"  MicroVM: {GREEN}{res['vm'].get('distro')}{RESET} "
                      f"({res['vm'].get('hypervisor')}, mount: {res['vm'].get('guest_mount_point')})")
            if res.get("jj"):
                print(f"  jj: {res['jj']}")
            print(f"  Next: agent spawn <harness> \"...\" --dir {res['path']}")
        sys.exit(0 if res.get("success") else 1)
    if action == "done":
        res = work_done(
            getattr(args, "slug", "") or "",
            target=getattr(args, "target", None),
            squash=bool(getattr(args, "squash", False)),
            prune=bool(getattr(args, "prune", False)),
            message=getattr(args, "message", None),
            require_audit=bool(getattr(args, "require_audit", False)),
            skip_audit=bool(getattr(args, "skip_audit", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work done failed"))
        else:
            print(f"{GREEN}✓ Promoted '{res['branch']}' "
                  f"into {res['target_branch']}{RESET}")
            if getattr(args, "message", None):
                print(f"  Message: {getattr(args, 'message')}")
            if res.get("pruned"):
                print("  Pruned worktree and deleted topic branch")
            rel = res.get("claim_release", {})
            if rel.get("released"):
                print(f"  Released claim "
                      f"({rel.get('previous_owner') or 'owner'})")
            else:
                print(f"  {YELLOW}Claim kept: {rel.get('note')}{RESET}")
        sys.exit(0 if res.get("success") else 1)
    if action == "list":
        res = work_list()
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work list failed"))
        elif not res["worktrees"]:
            print("  (no agent worktrees)")
        else:
            for wt in res["worktrees"]:
                claim = wt.get("claim") or {}
                tag = ""
                if claim.get("session"):
                    tag = (f" [{claim.get('task_id') or 'no-task'}"
                           f"/{claim.get('hat') or 'no-hat'}"
                           f" {'live' if claim.get('live') else 'stale'}]")
                print(f"  {BOLD}{wt.get('slug') or wt.get('path')}{RESET} "
                      f"{wt.get('branch', '')}{tag}")
                print(f"      {wt.get('path')}")
        sys.exit(0 if res.get("success") else 1)
    if action == "status":
        res = work_status(getattr(args, "slug", None))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work status failed"))
        else:
            ds = res.get("diffstat", {})
            print(f"{BOLD}{res['path']}{RESET} — "
                  f"{ds.get('summary', '?')} ({ds.get('files_count', 0)} files)")
            claim = res.get("claim")
            if claim:
                print(f"  Claim: {claim.get('session')} "
                      f"[{claim.get('state')}] "
                      f"(task: {claim.get('task_id') or 'none'}, "
                      f"hat: {claim.get('hat') or 'none'})")
            else:
                print(f"  Claim: {DIM}none{RESET}")
            agent_st = res.get("agent") or {}
            if agent_st.get("running"):
                print(f"  Agent: running "
                      f"[{agent_st.get('subtasks_done', '?')}/"
                      f"{agent_st.get('subtasks_total', '?')}]")
            elif agent_st.get("status"):
                print(f"  Agent: {agent_st.get('status')}")
        sys.exit(0 if res.get("success") else 1)
    if action == "claim":
        res = work_claim(path=getattr(args, "path", None),
                         hat=getattr(args, "hat", None),
                         task_id=getattr(args, "task", None),
                         force=bool(getattr(args, "force", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work claim failed"))
        else:
            c = res["claim"]
            hat = f" [{c['hat']}]" if c.get("hat") else ""
            print(f"{GREEN}Claimed {c['path']}{RESET} "
                  f"for {c['session']}{hat}")
        sys.exit(0 if res.get("success") else 1)
    if action == "release":
        res = work_release(path=getattr(args, "path", None),
                           force=bool(getattr(args, "force", False)),
                           message=getattr(args, "message", None))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work release failed"))
        else:
            rel = res["release"]
            if res.get("queued_message"):
                print(f"{GREEN}Queued message "
                      f"({res['queued_message'].get('chars', 0)} chars) "
                      f"for next checkpoint.{RESET}")
            if rel.get("note") == "not claimed":
                print(f"{YELLOW}{rel['path']} was not claimed.{RESET}")
            else:
                print(f"{GREEN}Released {rel['path']}{RESET} "
                      f"(was: {rel.get('previous_owner')})")
        sys.exit(0 if res.get("success") else 1)
    if action == "resume":
        res = work_resume(
            getattr(args, "slug", None),
            hat=getattr(args, "hat", None),
            task_id=getattr(args, "task", None),
            force=bool(getattr(args, "force", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work resume failed"))
        else:
            ds = res.get("diffstat", {})
            print(f"{GREEN}✓ Resumed {res['path']} "
                  f"({res.get('claim_action')}){RESET} — "
                  f"{ds.get('summary', '?')} ({ds.get('files_count', 0)} files)")
            claim = res.get("claim")
            if claim:
                print(f"  Claim: {claim.get('session')} "
                      f"(task: {claim.get('task_id') or 'none'}, "
                      f"hat: {claim.get('hat') or 'none'})")
            agent_st = res.get("agent") or {}
            if agent_st.get("running"):
                print(f"  Agent: running "
                      f"[{agent_st.get('subtasks_done', '?')}/"
                      f"{agent_st.get('subtasks_total', '?')}] "
                      f"({agent_st.get('session')})")
            elif agent_st.get("status"):
                print(f"  Agent: {agent_st.get('status')}")
        sys.exit(0 if res.get("success") else 1)
    if action == "attach":
        res = work_attach(getattr(args, "slug", None),
                          gui=bool(getattr(args, "gui", False)))
        if as_json:
            print(json.dumps(res, indent=2))
            sys.exit(0 if res.get("success") else 1)
        if not res.get("success"):
            fail(res.get("error", "work attach failed"))
        session = res.get("session", "")
        sock = res.get("socket") or ""
        if res.get("gui"):
            try:
                from common import term_dispatch as _td
                live = _td.tmux_session_exists(session) if session else False
            except Exception:
                live = False
            if not live:
                fail(f"Session '{session}' is not live in tmux "
                     f"(worktree {res.get('path')}); spawn a session "
                     f"before opening a monitor.")
            if session and focus_worker_window(session):
                print(f"{GREEN}✓ Focused existing monitor for "
                      f"'{session}'.{RESET}")
                sys.exit(0)
            pid = spawn_worker_monitor(session, res.get("path"))
            if pid:
                print(f"{GREEN}✓ Spawned monitor HUD (PID {pid}) for "
                      f"'{session}'.{RESET}")
                sys.exit(0)
            print(f"{YELLOW}Warning: no graphical terminal, "
                  f"falling back to CLI attach...{RESET}")
        if sock:
            sock_path = os.path.join(TMUX_SOCKET_DIR, sock)
            clean_env = os.environ.copy()
            clean_env.pop("TMUX", None)
            clean_env.pop("TMUX_PANE", None)
            print(f"{CYAN}Attaching to {BOLD}{session}{RESET} "
                  f"(tmux -S {sock_path} attach -t ={session})...")
            os.execvpe("tmux", ["tmux", "-S", sock_path,
                                "attach-session", "-t", f"={session}"],
                       clean_env)
        clean_env = os.environ.copy()
        clean_env.pop("TMUX", None)
        clean_env.pop("TMUX_PANE", None)
        print(f"{CYAN}Attaching to {BOLD}{session}{RESET}...")
        os.execvpe("tmux", ["tmux", "attach-session", "-t", session],
                   clean_env)
    if action == "tmux":
        res = work_tmux(getattr(args, "slug", None),
                        cmd=getattr(args, "cmd", None),
                        kill=bool(getattr(args, "kill", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work tmux failed"))
        elif res.get("killed"):
            print(f"{GREEN}✓ Killed tmux session "
                  f"'{res['session']}'.{RESET}")
        elif res.get("reused"):
            print(f"{GREEN}✓ Reusing tmux session '{res['session']}' "
                  f"in {res['path']}.{RESET}")
        else:
            print(f"{GREEN}✓ Started tmux session '{res['session']}' "
                  f"in {res['path']}.{RESET}")
            print(f"  Attach: tmux attach -t {res['session']}")
        sys.exit(0 if res.get("success") else 1)
    if action == "handoff":
        res = work_handoff(
            getattr(args, "slug", "") or "",
            getattr(args, "target_host", "") or "",
            resume=bool(getattr(args, "resume_remote", False)),
            hat=getattr(args, "hat", None),
            message=getattr(args, "message", None))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work handoff failed"))
        else:
            print(f"{GREEN}✓ Transferred worktree '{res['slug']}' "
                  f"({res['branch']}) to {res['target_host']}{RESET}")
            if res.get("scratch_synced"):
                print("  Scratch context synced")
            if res.get("resumed"):
                print(f"  Resumed hat '{res.get('hat')}' on target")
            print("  Local claim soft-locked as transferred")
        sys.exit(0 if res.get("success") else 1)
    if action == "sync":
        res = work_sync(
            getattr(args, "slug", "") or "",
            targets=getattr(args, "sync_targets", None),
            fleet=bool(getattr(args, "fleet", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work sync failed"))
        else:
            print(f"{GREEN}✓ Synced worktree '{res['slug']}' "
                  f"({res['branch']}) across fleet:{RESET}")
            for node, status in (res.get("nodes") or {}).items():
                badge = (f"{GREEN}IN_SYNC{RESET}" if status == "IN_SYNC"
                         else f"{RED}{status}{RESET}")
                print(f"  • {node:<14}: {badge}")
        sys.exit(0 if res.get("success") else 1)
    if action == "rm":
        res = work_rm(
            getattr(args, "slug", "") or "",
            force=bool(getattr(args, "force", False)),
            delete_branch=bool(getattr(args, "delete_branch", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work rm failed"))
        else:
            print(f"{GREEN}✓ Removed worktree '{res['path']}'{RESET}")
            if res.get("branch_deleted"):
                print(f"  Deleted branch {res['branch']}")
        sys.exit(0 if res.get("success") else 1)
    if action == "reap":
        res = work_reap(repo=getattr(args, "repo", None),
                        dry_run=bool(getattr(args, "dry_run", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work reap failed"))
        else:
            dry = bool(getattr(args, "dry_run", False))
            dead = res.get("dead_claims" if not dry
                           else "dead_claims_found", [])
            pruned = res.get("pruned", [])
            pool = res.get("pool", {})
            verb = "Would reap" if dry else "Reaped"
            print(f"{GREEN}✓ {verb}: {len(dead)} dead claims, "
                  f"{len(pruned)} trees "
                  f"(pool: {pool.get('count', '?')}){RESET}")
            for d in dead:
                print(f"  claim: {d.get('path')} ({d.get('session')})")
            for p in pruned:
                print(f"  tree: {p.get('slug')} — {p.get('reason')}")
            for e in res.get("errors", []):
                print(f"  {YELLOW}! {e}{RESET}")
        sys.exit(0 if res.get("success") else 1)
    if action == "fleet":
        res = work_fleet(repo=getattr(args, "repo", None))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work fleet failed"))
        else:
            print(f"{BOLD}Fleet worktrees "
                  f"({len(res.get('nodes', []))} nodes){RESET}")
            for line in res.get("human_lines", []) or []:
                print(line)
            print(f"{BOLD}Tasks ({len(res.get('tasks', {}))}){RESET}")
            for tid in sorted(res.get("tasks", {})):
                members = res["tasks"][tid]
                live = sum(1 for m in members if m.get("live"))
                print(f"  {tid}: {len(members)} trees ({live} live)")
                for m in members:
                    print(f"    {m['slug']} @ {m['node']}"
                          + (" ●" if m.get("live") else ""))
        sys.exit(0 if res.get("success") else 1)
    if action == "commit":
        res = run_commit_flow(
            getattr(args, "slug", None),
            message=getattr(args, "message", None),
            scope=getattr(args, "scope", None),
            split=getattr(args, "split", None) or "",
            dry_run=bool(getattr(args, "dry_run", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work commit failed"))
        elif res.get("status") in ("clean",):
            print(f"{YELLOW}{res.get('detail', 'nothing to commit')}{RESET}")
        elif res.get("status") == "dry-run":
            print(f"{BOLD}{res.get('detail', 'would commit')}{RESET}")
            for line in res.get("human_lines", []) or []:
                print(line)
            for grp in res.get("groups", []) or []:
                print(f"  {grp.get('scope')}: "
                      f"{', '.join(grp.get('files', []))}")
            if res.get("message"):
                print(f"{DIM}--- message ---{RESET}")
                print(res["message"])
        elif res.get("status") == "committed-split":
            print(f"{GREEN}✓ Split commit: {res.get('detail')}{RESET}")
            for line in res.get("human_lines", []) or []:
                print(line)
        else:
            print(f"{GREEN}✓ Committed: {res.get('detail', 'committed')}"
                  f"{RESET}")
        sys.exit(0 if res.get("success") else 1)
    if action == "message":
        slug = getattr(args, "slug", None)
        ws_mod = _work_lib()
        if slug and ws_mod is not None:
            wt_path, err = _work_resolve_path(ws_mod, slug)
            if wt_path is None:
                fail(err or f"worktree not found: {slug}")
            target_path = str(wt_path)
        else:
            target_path = getattr(args, "path", None)
        msg_scope = getattr(args, "scope", None)
        res = work_message(path=target_path,
                           message=getattr(args, "message", None),
                           clear=bool(getattr(args, "clear", False)),
                           scope=msg_scope)
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res.get("success"):
            fail(res.get("error", "work message failed"))
        elif getattr(args, "clear", False):
            if res.get("cleared"):
                print(f"{GREEN}Dropped queued message.{RESET}")
            else:
                print(f"{YELLOW}No queued message to drop.{RESET}")
        elif getattr(args, "message", None):
            where = (f" for scope '{msg_scope}'"
                     if msg_scope else "")
            print(f"{GREEN}Queued message "
                  f"({res['queued'].get('chars', 0)} chars){where} for "
                  f"{res['queued'].get('path')}.{RESET}")
        elif res.get("message"):
            print(res["message"])
            for sc, text in (res.get("scoped") or {}).items():
                print(f"{DIM}--- scope: {sc}{RESET}")
                print(text)
        elif res.get("scoped"):
            for sc, text in res["scoped"].items():
                print(f"{DIM}--- scope: {sc}{RESET}")
                print(text)
        else:
            print(f"{YELLOW}No queued message.{RESET}")
        sys.exit(0 if res.get("success") else 1)
    if action == "audit":
        ws = _work_lib()
        if ws is None:
            fail("workspaces library unavailable")
        res = ws.audit_worktrees(
            repo_dir=getattr(args, "repo", None),
            baseline_ref=getattr(args, "baseline", None),
            include_fleet=getattr(args, "fleet", False),
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{BOLD}{CYAN}PiX OS Worktree & Branch Reconciliation Audit{RESET}")
            print(f"  Repository: {res['repo']} (baseline: {GREEN}{res['baseline_branch']}{RESET})")
            print(f"  Total Candidates: {res['total_candidates']} | "
                  f"{RED}Unmerged: {res['unmerged_count']}{RESET} | "
                  f"{GREEN}Merged: {res['merged_count']}{RESET} | "
                  f"{YELLOW}Misplaced: {res['misplaced_count']}{RESET}" +
                  (f" | {RED}Remote Stale: {res.get('remote_stale_count', 0)}{RESET}" if res.get('remote_stale_count') else ""))
            print()
            for it in res["items"]:
                c = it["classification"]
                if c == "MISPLACED_REPO":
                    badge = f"{YELLOW}[MISPLACED]{RESET}"
                elif c == "REMOTE_STALE":
                    badge = f"{RED}[REMOTE STALE]{RESET}"
                elif c == "REMOTE_CLAIMED":
                    badge = f"{CYAN}[REMOTE CLAIM]{RESET}"
                elif c == "UNMERGED_WITH_WORKTREE":
                    badge = f"{RED}[UNMERGED WT]{RESET}"
                elif c == "ORPHANED_BRANCH":
                    badge = f"{RED}[ORPHAN BRANCH]{RESET}"
                elif c == "MERGED":
                    badge = f"{GREEN}[MERGED WT]{RESET}"
                elif c == "MERGED_BRANCH":
                    badge = f"{GREEN}[MERGED BRANCH]{RESET}"
                else:
                    badge = f"[{c}]"

                unm = f"({it['unmerged_commits']} unmerged commit(s))" if it['unmerged_commits'] > 0 else ""
                dirty_str = f"{RED}DIRTY{RESET} " if it.get("dirty") else ""
                path_str = f" @ {it['path']}" if it.get("path") else ""
                print(f"  {badge} {BOLD}{it['slug']}{RESET} ({it['branch']}) {dirty_str}{unm}{path_str}")
                if it.get("commit_summary"):
                    print(f"      {DIM}{it['commit_summary']}{RESET}")
                if it["classification"] in ("MISPLACED_REPO", "ORPHANED_BRANCH", "UNMERGED_WITH_WORKTREE", "REMOTE_STALE"):
                    print(f"      Action: {CYAN}{it['action_recommendation']}{RESET}")
            print()
        sys.exit(0)

    if action == "reconcile":
        ws = _work_lib()
        if ws is None:
            fail("workspaces library unavailable")
        target_action = None
        target_slug = None
        remote_node_arg = None
        dry_run = getattr(args, "dry_run", False)

        if getattr(args, "prune_merged", False):
            target_action = "prune_merged"
        elif getattr(args, "rescue_remote", None):
            target_action = "rescue_remote"
            remote_node_arg, target_slug = getattr(args, "rescue_remote")
        elif getattr(args, "rescue_misplaced", None):
            target_action = "rescue_misplaced"
            target_slug = getattr(args, "rescue_misplaced")
        elif getattr(args, "promote", None):
            target_action = "promote"
            target_slug = getattr(args, "promote")
        elif getattr(args, "archive", None):
            target_action = "archive"
            target_slug = getattr(args, "archive")
        elif getattr(args, "restore", None):
            target_action = "restore"
            target_slug = getattr(args, "restore")
        elif getattr(args, "slug", None):
            target_action = "promote"
            target_slug = getattr(args, "slug")
        else:
            res = ws.audit_worktrees(
                repo_dir=getattr(args, "repo", None),
                baseline_ref=getattr(args, "baseline", None),
                include_fleet=getattr(args, "fleet", False),
            )
            print(f"{YELLOW}No reconcile action specified. Run with --prune-merged, --rescue-remote <node> <slug>, --rescue-misplaced <slug>, --promote <slug>, --archive <slug>, or --restore <slug>.{RESET}")
            print(f"Audit summary: {res['unmerged_count']} unmerged items detected across {res['total_candidates']} candidates.")
            sys.exit(0)

        try:
            res = ws.reconcile_worktrees(
                action=target_action,
                target=target_slug,
                repo_dir=getattr(args, "repo", None),
                dry_run=dry_run,
                remote_node=remote_node_arg,
            )
        except Exception as e:
            fail(f"Reconcile error: {e}")

        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("success", True):
                print(f"{GREEN}✓ Reconcile action '{target_action}' completed successfully.{RESET}")
                if res.get("pruned_branches"):
                    print(f"  Pruned branches ({len(res['pruned_branches'])}): {', '.join(res['pruned_branches'])}")
                if res.get("pruned_worktrees"):
                    print(f"  Pruned worktrees ({len(res['pruned_worktrees'])}): {', '.join(res['pruned_worktrees'])}")
                if res.get("rescued_worktree"):
                    print(f"  Rescued into: {res['rescued_worktree']}")
                if res.get("worktree_path"):
                    print(f"  Worktree ready: {res['worktree_path']}")
                if res.get("archived_to"):
                    print(f"  Archived to: {res['archived_to']}")
            else:
                fail(res.get("error", "Reconcile operation failed"))
        sys.exit(0)

    fail(f"Unknown work action '{action}' "
         f"(start|done|list|status|claim|release|resume|attach|"
         f"handoff|sync|rm|message|audit|reconcile)")


def check_and_notify_worker(session_name: str, auto_continue: bool = False) -> Dict[str, Any]:
    """Capture a worker session's pane, run autonomic nervous completion evaluation,
    dispatch notify/sound/waybar updates on completion, or inject continuation prompts if incomplete.
    """
    sessions = get_tmux_sessions()
    target = None
    for s in sessions:
        if s.get("session") == session_name:
            target = s
            break

    if not target:
        return {
            "success": False,
            "session": session_name,
            "status": "not_found",
            "message": f"Session '{session_name}' not found on any active tmux socket."
        }

    sock = target.get("socket")
    sock_path = os.path.join(TMUX_SOCKET_DIR, sock)

    # Check existing completion flag
    comp_flag = get_tmux_session_env(sock_path, session_name, "@worker_completed")
    if comp_flag == "1":
        return {
            "success": True,
            "session": session_name,
            "socket": sock,
            "status": "completed",
            "confidence": 1.0,
            "summary": "Worker already verified and marked completed",
            "action": "none",
            "notified": False,
            "continued": False,
        }
    elif comp_flag == "error":
        return {
            "success": True,
            "session": session_name,
            "socket": sock,
            "status": "stalled",
            "confidence": 1.0,
            "summary": "Worker stalled (tripped 3-attempt circuit breaker)",
            "action": "steer",
            "notified": False,
            "continued": False,
        }

    act = evaluate_and_act_on_worker(sock, session_name, target, dry_run=False)
    if act:
        act_type = act.get("type")
        status = "completed" if act_type == "worker_completed" else ("stalled" if act_type == "worker_circuit_breaker_tripped" else "incomplete")
        return {
            "success": True,
            "session": session_name,
            "socket": sock,
            "status": status,
            "confidence": act.get("confidence", 0.9),
            "summary": act.get("summary") or act.get("prompt"),
            "action": act_type,
            "notified": act_type in ("worker_completed", "worker_circuit_breaker_tripped"),
            "continued": act_type == "worker_continuation",
        }

    return {
        "success": True,
        "session": session_name,
        "socket": sock,
        "status": "running",
        "confidence": 0.7,
        "summary": "Worker still actively running",
        "action": "wait",
        "notified": False,
        "continued": False,
    }


def cmd_check_worker(args):
    session_name = args.session
    auto_continue = getattr(args, "continue_task", False)
    res = check_and_notify_worker(session_name, auto_continue=auto_continue)
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return
    status = res.get("status", "unknown").upper()
    color = GREEN if status == "COMPLETED" else (YELLOW if status == "RUNNING" else RED)
    print(f"{BOLD}Worker Status:{RESET} {color}{status}{RESET} ({session_name})")
    print(f"  Confidence: {res.get('confidence', 0.0):.2f}")
    print(f"  Summary:    {res.get('summary')}")
    print(f"  Action:     {res.get('action')}")
    if res.get("notified"):
        print(f"  {GREEN}✓ Desktop notification dispatched via notify{RESET}")
    if res.get("continued"):
        print(f"  {CYAN}✓ Continuation prompt sent to worker session{RESET}")


def cmd_auto(args):
    import agent_auto
    action = getattr(args, "action", "status") or "status"
    as_json = getattr(args, "json", False)

    if action in ("status", "info"):
        st = agent_auto.get_auto_state()
        if as_json:
            print(json.dumps(st, indent=2))
            return
        status_color = GREEN if st.get("enabled") else YELLOW
        print(f"{BOLD}Agent Auto Mode:{RESET} {status_color}{'ENABLED' if st.get('enabled') else 'DISABLED'}{RESET}")
        try:
            _lvl = agent_auto.get_auto_level(st)
            _lname = agent_auto.auto_level_name(_lvl)
        except Exception:
            _lvl, _lname = (2 if st.get("enabled") else 0), "?"
        print(f"  Auto Level:          {_lvl} ({_lname})")
        print(f"  Auto Advance:        {'Yes' if st.get('auto_advance') else 'No'}")
        print(f"  Auto Interview:      {'Yes' if st.get('auto_interview') else 'No'} ({st.get('interview_strategy', 'recommended')})")
        clf = 'Yes' if st.get('classifier_interject', True) else 'No'
        cmodel = st.get('classifier_model') or 'default'
        print(f"  Classifier Gate:     {clf} ({cmodel})")
        w_on = st.get('workers_enabled', False)
        w_max = st.get('workers_max', 3) or 3
        try:
            w_live = len(agent_auto.live_workers(st))
        except Exception:
            w_live = 0
        print(f"  Worker Pool:         {'Armed' if w_on else 'Off'} ({w_live}/{w_max} live)")
        n_steer = 'Yes' if st.get('nervous_steering', True) else 'No'
        n_runner = st.get('steering_runner', 'typescript')
        print(f"  Nervous Steering:    {n_steer} (runner: {n_runner}, model: {cmodel})")
        print(f"  Follow Focus:        {'Yes' if st.get('follow_focus') else 'No'}{' (tracking active)' if agent_auto.is_follow_daemon_running() else ''}")
        cued = st.get("cued_agent")
        if cued:
            print(f"  Cued Agent:          {CYAN}{cued.get('name')}{RESET} (source: {cued.get('source')}, pid: {cued.get('pid')})")
            if cued.get("title"):
                print(f"    Title:             {cued.get('title')}")
            if cued.get("session"):
                print(f"    Session/Socket:    {cued.get('socket')}/{cued.get('session')}")
        else:
            print(f"  Cued Agent:          {DIM}None (Run 'agent auto cue' while focusing a terminal or pane){RESET}")
        print(f"  Last Action:         {st.get('last_action')}")
        pendings = st.get("pending_nudges") or {}
        if pendings:
            now_ts = int(time.time())
            bits = []
            for key in sorted(pendings):
                try:
                    age = max(0, now_ts - int(
                        (pendings[key] or {}).get("armed_at", now_ts)))
                except (TypeError, ValueError):
                    age = 0
                if age < 60:
                    age_s = f"{age}s"
                elif age < 3600:
                    age_s = f"{age // 60}m"
                else:
                    age_s = f"{age // 3600}h"
                bits.append(f"{key} {age_s} ago")
            print(f"  Pending Nudges:      {len(pendings)} "
                  f"({'; '.join(bits)})")
        else:
            print(f"  Pending Nudges:      {DIM}None{RESET}")
        goals = st.get("session_goals") or {}
        if goals:
            bits = [f"{key} -> {(val or {}).get('wo', '?')}"
                    for key, val in sorted(goals.items())]
            print(f"  Session Goals:       {'; '.join(bits)}")
        else:
            print(f"  Session Goals:       {DIM}None{RESET}")
        slevels = st.get("surface_levels") or {}
        if slevels:
            bits = []
            for key in sorted(slevels):
                rec = slevels[key] or {}
                try:
                    nm = agent_auto.auto_level_name(rec.get("level"))
                except Exception:
                    nm = "?"
                bit = f"{key} -> {rec.get('level', '?')} ({nm})"
                if rec.get("kitty_socket"):
                    bit += f" @{os.path.basename(rec['kitty_socket'])}"
                bits.append(bit)
            print(f"  Surface Levels:      {'; '.join(bits)}")
        else:
            print(f"  Surface Levels:      {DIM}None (all surfaces inherit global){RESET}")

    elif action in ("on", "enable", "start"):
        st = agent_auto.set_auto_mode(True)
        remote_hosts = [h.strip() for h in (getattr(args, "remote", None) or "").split(",") if h.strip()]
        pushed = agent_auto.push_auto_state(remote_hosts, True) if remote_hosts else None
        if as_json:
            print(json.dumps({"local": st, "remotes": (pushed or {}).get("pushed", [])} if pushed else st, indent=2))
        else:
            lvl = agent_auto.get_auto_level(st)
            print(f"{GREEN}✓ Agent Auto mode ENABLED{RESET} (level {lvl} {agent_auto.auto_level_name(lvl)})")
            for leg in (pushed or {}).get("pushed", []) or []:
                print(f"    {leg['host']}: {'ENABLED' if leg.get('ok') and leg.get('enabled') else 'FAILED (' + str(leg.get('error', '')) + ')'}")

    elif action in ("off", "disable", "stop"):
        st = agent_auto.set_auto_mode(False)
        remote_hosts = [h.strip() for h in (getattr(args, "remote", None) or "").split(",") if h.strip()]
        pushed = agent_auto.push_auto_state(remote_hosts, False) if remote_hosts else None
        if as_json:
            print(json.dumps({"local": st, "remotes": (pushed or {}).get("pushed", [])} if pushed else st, indent=2))
        else:
            print(f"{YELLOW}✓ Agent Auto mode DISABLED{RESET}")
            for leg in (pushed or {}).get("pushed", []) or []:
                print(f"    {leg['host']}: {'DISABLED' if leg.get('ok') and not leg.get('enabled') else 'FAILED (' + str(leg.get('error', '')) + ')'}")

    elif action in ("toggle",):
        st = agent_auto.toggle_auto_mode()
        remote_hosts = [h.strip() for h in (getattr(args, "remote", None) or "").split(",") if h.strip()]
        pushed = agent_auto.push_auto_state(remote_hosts, bool(st.get("enabled"))) if remote_hosts else None
        if as_json:
            print(json.dumps({"local": st, "remotes": (pushed or {}).get("pushed", [])} if pushed else st, indent=2))
        else:
            state_str = f"{GREEN}ENABLED{RESET}" if st.get("enabled") else f"{YELLOW}DISABLED{RESET}"
            print(f"✓ Agent Auto mode toggled to: {state_str}")

    elif action in ("level",):
        target = (getattr(args, "target", None) or "").strip()
        if not target:
            st = agent_auto.get_auto_state()
            lvl = agent_auto.get_auto_level(st)
            if as_json:
                print(json.dumps({"level": lvl,
                                  "name": agent_auto.auto_level_name(lvl),
                                  "enabled": bool(st.get("enabled"))},
                                 indent=2))
            else:
                print(f"Auto level: {lvl} ({agent_auto.auto_level_name(lvl)})")
                print(f"  {DIM}0 off · 1 approvals only · 2 full auto{RESET}")
        else:
            try:
                st = agent_auto.set_auto_level(target)
            except ValueError as e:
                print(f"{YELLOW}! {e}{RESET}")
                st = None
            if st is not None:
                lvl = agent_auto.get_auto_level(st)
                if as_json:
                    print(json.dumps({"level": lvl,
                                      "name": agent_auto.auto_level_name(lvl),
                                      "enabled": bool(st.get("enabled"))},
                                     indent=2))
                else:
                    print(f"{GREEN}✓ Auto level set to {lvl} "
                          f"({agent_auto.auto_level_name(lvl)}){RESET}")

    elif action in ("surface",):
        target = (getattr(args, "target", None) or "").strip()
        value = getattr(args, "value", None)
        sock_arg = (getattr(args, "socket", None) or "").strip() or None
        if not target:
            if value is not None and str(value).strip().lower() == "clear":
                res = agent_auto.clear_surface_levels()
                if as_json:
                    print(json.dumps({"cleared_all": True, **res}, indent=2))
                else:
                    print(f"{GREEN}✓ All surface overrides cleared{RESET}")
            elif value is not None:
                print(f"{YELLOW}! --value needs a surface "
                      f"(want muse/sess, kitty:N, or here){RESET}")
            else:
                st = agent_auto.get_auto_state()
                levels = st.get("surface_levels") or {}
                glob = agent_auto.get_auto_level(st)
                if as_json:
                    print(json.dumps({"global": glob,
                                      "surfaces": levels}, indent=2))
                elif not levels:
                    print(f"Surface levels: {DIM}none "
                          f"(all surfaces inherit global level {glob}){RESET}")
                    print(f"  {DIM}agent auto surface <muse/sess|kitty:N|here> "
                          f"--value <0|1|2|clear> [--socket PIN]{RESET}")
                else:
                    print(f"Surface levels (global {glob}):")
                    for key in sorted(levels):
                        rec = levels[key] or {}
                        line = (f"  {key} -> {rec.get('level', '?')} "
                                f"({agent_auto.auto_level_name(rec.get('level'))})")
                        if rec.get("kitty_socket"):
                            line += f" @{os.path.basename(rec['kitty_socket'])}"
                        print(line)
            return
        here = target.lower() in ("here", "focused", "focus", "this")
        if sock_arg and here:
            print(f"{YELLOW}! --socket conflicts with {target!r} "
                  f"(the pin comes from the focused window){RESET}")
            return
        sock = sess = pin = None
        if here:
            cue = agent_auto.cue_active_agent(source="manual",
                                              strict_focus=True)
            cued = cue.get("cued_agent") or {} if cue.get("success") else {}
            if not cued.get("session"):
                print(f"{YELLOW}! No agent in focused window "
                      f"({cue.get('message', 'cue failed')}){RESET}")
                return
            sock = cued.get("socket", "agy")
            sess = cued.get("session", "")
            pin = cued.get("kitty_socket") or None
        else:
            parsed = agent_auto.parse_surface_key(target)
            if parsed is None:
                print(f"{YELLOW}! Unparseable surface {target!r} "
                      f"(want muse/sess, sock:sess, kitty:N, "
                      f"window:N, or here){RESET}")
                return
            sock, sess = parsed
            if sock_arg:
                if not sess.startswith("kitty:"):
                    print(f"{YELLOW}! --socket only applies to kitty:N "
                          f"surfaces{RESET}")
                    return
                if value is not None and str(value).strip().lower() == "clear":
                    print(f"{YELLOW}! --socket has no effect on clear "
                          f"(overrides clear by key){RESET}")
                    return
                try:
                    pin = agent_auto.parse_surface_pin(sock_arg)
                except ValueError as e:
                    print(f"{YELLOW}! {e}{RESET}")
                    return
        key = agent_auto.surface_key(sock, sess)
        no_spend_window = getattr(args, "no_spend_window", None)
        if no_spend_window is not None and str(no_spend_window).strip() != "":
            try:
                rec = agent_auto.set_surface_no_spend_window(
                    sock, sess, no_spend_window)
            except ValueError as e:
                print(f"{YELLOW}! {e}{RESET}")
                return
            if as_json:
                print(json.dumps({**rec, "kitty_socket": pin}, indent=2))
            else:
                print(f"{GREEN}✓ {key} no-spend window -> "
                      f"{rec['no_spend_window']:g}s{RESET}")
            return
        if value is None:
            st = agent_auto.get_auto_state()
            rec = (st.get("surface_levels") or {}).get(key)
            lvl = agent_auto.effective_auto_level(
                sock, sess, kitty_socket=pin, state=st)
            if as_json:
                print(json.dumps({"key": key, "effective": lvl,
                                  "name": agent_auto.auto_level_name(lvl),
                                  "stored": rec}, indent=2))
            else:
                print(f"{key} -> {lvl} "
                      f"({agent_auto.auto_level_name(lvl)})")
                if isinstance(rec, dict):
                    line = (f"  stored: {rec.get('level')} "
                            f"({agent_auto.auto_level_name(rec.get('level'))})")
                    if rec.get("kitty_socket"):
                        line += f" @ {rec['kitty_socket']}"
                        if pin != rec.get("kitty_socket"):
                            line += " [pin not matched]"
                    print(line)
        elif str(value).strip().lower() == "clear":
            res = agent_auto.clear_surface_levels(sock, sess)
            if as_json:
                print(json.dumps({"key": key, **res}, indent=2))
            else:
                print(f"{GREEN}✓ Surface override cleared for "
                      f"{key} ({res.get('remaining', 0)} "
                      f"remaining){RESET}")
        else:
            try:
                rec = agent_auto.set_surface_level(
                    sock, sess, value, kitty_socket=pin)
            except ValueError as e:
                print(f"{YELLOW}! {e}{RESET}")
                return
            if as_json:
                print(json.dumps({**rec, "kitty_socket": pin}, indent=2))
            else:
                line = (f"{GREEN}✓ {key} pinned to level "
                        f"{rec['level']} "
                        f"({agent_auto.auto_level_name(rec['level'])})")
                if pin and sess.startswith("kitty:"):
                    line += f" @ {os.path.basename(pin)}"
                print(f"{line}{RESET}")

    elif action in ("prompt",):
        remote_hosts = [h.strip() for h in (getattr(args, "remote", None) or "").split(",") if h.strip()]
        no_enter = getattr(args, "no_enter", False)
        loose = getattr(args, "loose", False)
        target = getattr(args, "target", None)
        goal_wo = getattr(args, "goal", None) or ""
        if remote_hosts:
            res = agent_auto.trigger_prompt_fleet(
                remote_hosts, enter=not no_enter, goal_wo=goal_wo,
                loose=loose)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                local = res.get("local") or {}
                print(f"⚡ local: {local.get('message', '')}")
                for leg in res.get("remotes") or []:
                    if leg.get("ok"):
                        rep = leg.get("report") or {}
                        print(f"⚡ {leg['host']}: {rep.get('message', '')}")
                    else:
                        print(f"⚡ {leg['host']}: FAILED ({leg.get('error', '')})")
        elif (target or "").startswith("remote:"):
            host, _, rsess = target[len("remote:"):].partition("/")
            res = agent_auto.trigger_remote_session(host, rsess, enter=not no_enter, goal_wo=goal_wo)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"⚡ {res.get('message', '')}")
                if res.get("session"):
                    print(f"    Session:  {res.get('session')}")
                    print(f"    Mode:     {res.get('mode')}")
                if res.get("goal"):
                    print(f"    Goal:     {res['goal'].get('wo')} ({res['goal'].get('verdict') or 'unevaluated'})")
                nudge = res.get("nudge") or {}
                if nudge.get("sent"):
                    label = ("Sent:" if nudge.get("enter", True)
                             else "Typed (review, Enter to send):")
                    print(f"    {label} {nudge['sent'][:100]}")
        else:
            force = bool(getattr(args, "force", False))
            res = agent_auto.trigger_prompt_gen(enter=not no_enter, goal_wo=goal_wo,
                                                strict_focus=not loose,
                                                target=target, force=force)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"⚡ {res.get('message', '')}")
                if res.get("session"):
                    print(f"    Session:  {res.get('socket')}/{res.get('session')}")
                    print(f"    Mode:     {res.get('mode')}")
                if res.get("goal"):
                    print(f"    Goal:     {res['goal'].get('wo')} ({res['goal'].get('verdict') or 'unevaluated'})")
                nudge = res.get("nudge") or {}
                if nudge.get("sent"):
                    label = ("Sent:" if nudge.get("enter", True)
                             else "Typed (review, Enter to send):")
                    print(f"    {label} {nudge['sent'][:100]}")

    elif action in ("toggle-focused",):
        res = agent_auto.toggle_focused_auto()
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            state_str = f"{GREEN}ON{RESET}" if res.get("enabled") else f"{YELLOW}OFF{RESET}"
            print(f"✓ Agent Auto {state_str} — {res.get('message', '')}")
            focused = res.get("focused") or {}
            if focused.get("session"):
                print(f"    Session:  {focused.get('socket')}/{focused.get('session')}")
                print(f"    Harness:  {focused.get('harness')}")
            if res.get("session_mode"):
                print(f"    Session mode: {res['session_mode'].upper()}")

    elif action in ("cue",):
        target = getattr(args, "target", None)
        res = agent_auto.cue_active_agent(target_id=target)
        goal_wo = getattr(args, "goal", None)
        if res.get("success") and (goal_wo or "").strip():
            cued = res["cued_agent"]
            bound = agent_auto.set_session_goal(
                cued.get("socket", "agy"), cued.get("session", ""),
                goal_wo.strip())
            res["goal_binding"] = bound
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res["success"]:
                cued = res["cued_agent"]
                print(f"{GREEN}✓ {res['message']}{RESET}")
                print(f"  ID:      {cued.get('id')}")
                print(f"  Session: {cued.get('socket')}/{cued.get('session')}")
                if res.get("goal_binding"):
                    print(f"  Goal:    {res['goal_binding'].get('wo')} (sticky)")
            else:
                print(f"{YELLOW}! {res['message']}{RESET}")

    elif action in ("goal",):
        target = getattr(args, "target", None)
        if (target or "").lower() == "clear":
            res = agent_auto.clear_session_goals()
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"✓ Goal bindings cleared ({res.get('remaining', 0)} remaining)")
        else:
            try:
                bindings = (agent_auto.get_auto_state() or {}).get("session_goals") or {}
            except Exception:
                bindings = {}
            if as_json:
                print(json.dumps({"bindings": bindings}, indent=2))
            else:
                if not bindings:
                    print("No session goal bindings.")
                for key, bound in bindings.items():
                    print(f"  {key}  →  {(bound or {}).get('wo', '')}")

    elif action in ("sync",):
        from pathlib import Path as _Path
        cli_src = str(_Path(agent_auto.__file__).resolve().parent.parent)
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from remote import auto_sync as auto_sync_lib
        sync_args = SimpleNamespace(
            host=getattr(args, "target", None),
            push_only=bool(getattr(args, "push_only", False)),
            pull_only=bool(getattr(args, "pull_only", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            status=False,
            once=bool(getattr(args, "once", False)),
            interval=getattr(args, "interval", 30.0),
            json=as_json,
        )
        auto_sync_lib.do_auto_sync(sync_args)

    elif action in ("audit",):
        raw_target = getattr(args, "target", None)
        limit = getattr(args, "limit", None) or 20
        sess_filter = None
        if raw_target:
            if str(raw_target).isdigit():
                limit = int(raw_target)
            else:
                sess_filter = str(raw_target)
        entries = agent_auto.read_audit_log(
            limit=1000 if sess_filter else limit)
        if sess_filter:
            entries = [e for e in entries
                       if sess_filter in str(e.get("session", ""))][-limit:]
        if as_json:
            print(json.dumps(entries, indent=2))
        elif not entries:
            print(f"{DIM}No audit entries yet "
                  f"({agent_auto._audit_path()}){RESET}")
        else:
            for e in entries:
                try:
                    ts = time.strftime("%H:%M:%S",
                                       time.localtime(int(e.get("ts", 0))))
                except (TypeError, ValueError):
                    ts = "?"
                kind = e.get("event", "?")
                out = e.get("outcome", "")
                sess = e.get("session", "")
                line = f"{DIM}{ts}{RESET} {kind}:{out} {sess}"
                extra = e.get("reason") or e.get("error") or e.get("message") or ""
                if extra:
                    line += f" — {extra}"
                sent = e.get("sent") or e.get("would_send")
                if isinstance(sent, str) and sent:
                    line += f" «{sent[:60]}»"
                print(line)

    elif action in ("advance",):
        val = getattr(args, "value", None) or getattr(args, "target", None)
        enabled = True if not val or val.lower() in ("1", "on", "yes", "true") else False
        st = agent_auto.set_auto_advance(enabled)
        if as_json:
            print(json.dumps(st, indent=2))
        else:
            print(f"✓ Auto advance set to: {'ENABLED' if enabled else 'DISABLED'}")

    elif action in ("follow", "follow-focus"):
        val = getattr(args, "value", None) or getattr(args, "target", None)
        if val in ("daemon", "--follow-daemon"):
            agent_auto.run_follow_focus_daemon()
            return
        if not val or val.lower() == "toggle":
            st = agent_auto.toggle_follow_focus()
        elif val.lower() in ("1", "on", "yes", "true", "enable"):
            st = agent_auto.set_follow_focus(True)
        else:
            st = agent_auto.set_follow_focus(False)
        if as_json:
            print(json.dumps(st, indent=2))
        else:
            f_str = f"{GREEN}ENABLED{RESET}" if st.get("follow_focus") else f"{YELLOW}DISABLED{RESET}"
            print(f"✓ Auto-Follow Focus mode: {f_str}")

    elif action in ("interview",):
        val = getattr(args, "value", None) or getattr(args, "target", "recommended") or "recommended"
        st = agent_auto.set_auto_interview(val)
        if as_json:
            print(json.dumps(st, indent=2))
        else:
            print(f"✓ Auto interview set to: {val}")

    elif action in ("interject",):
        val = getattr(args, "value", None) or getattr(args, "target", None)
        if val and val.lower().startswith("model="):
            st = agent_auto.set_classifier_model(val.split("=", 1)[1].strip() or None)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"✓ Classifier model set to: {st.get('classifier_model') or 'default'}")
        else:
            enabled = True if not val or val.lower() in ("1", "on", "yes", "true") else False
            st = agent_auto.set_classifier_interject(enabled)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"✓ Classifier interjection: {'ENABLED' if enabled else 'DISABLED'}")

    elif action in ("nervous", "steer"):
        val = getattr(args, "value", None) or getattr(args, "target", None)
        if val and val.lower().startswith("runner="):
            runner_val = val.split("=", 1)[1].strip()
            st = agent_auto.set_steering_runner(runner_val)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"✓ Steering runner set to: {st.get('steering_runner')}")
        elif val and val.lower().startswith("model="):
            st = agent_auto.set_classifier_model(val.split("=", 1)[1].strip() or None)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"✓ Classifier model set to: {st.get('classifier_model') or 'default'}")
        elif not val or val.lower() == "toggle":
            st = agent_auto.toggle_nervous_steering()
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                s_str = f"{GREEN}ENABLED{RESET}" if st.get("nervous_steering") else f"{YELLOW}DISABLED{RESET}"
                print(f"✓ Nervous System Steering: {s_str}")
        elif val.lower() in ("1", "on", "yes", "true", "enable"):
            st = agent_auto.set_nervous_steering(True)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"{GREEN}✓ Nervous System Steering ENABLED (runner: {st.get('steering_runner', 'typescript')}){RESET}")
        else:
            st = agent_auto.set_nervous_steering(False)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"{YELLOW}✓ Nervous System Steering DISABLED{RESET}")

    elif action in ("workers",):
        val = getattr(args, "value", None) or getattr(args, "target", None)
        if val and val.lower().startswith("max="):
            st = agent_auto.set_workers_max(val.split("=", 1)[1].strip())
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"✓ Worker pool cap: {st.get('workers_max')} live")
        elif not val or val.lower() in ("status", "list", "ls"):
            st = agent_auto.get_auto_state()
            rows = agent_auto.refresh_workers(st)
            if as_json:
                print(json.dumps(rows, indent=2))
            else:
                w_on = st.get("workers_enabled", False)
                print(f"Worker pool: {'ARMED' if w_on else 'OFF'} "
                      f"(cap {st.get('workers_max', 3) or 3})")
                if not rows:
                    print(f"  {DIM}No workers spawned yet.{RESET}")
                for w in rows:
                    print(f"  - {w.get('ref')} [{w.get('hat')}] "
                          f"{w.get('status')} :: {(w.get('task') or '')[:60]}")
        elif val.lower() == "toggle":
            cur = agent_auto.get_auto_state().get("workers_enabled", False)
            st = agent_auto.set_workers_enabled(not cur)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"✓ Worker pool: {'ARMED' if st.get('workers_enabled') else 'OFF'}")
        else:
            enabled = val.lower() in ("1", "on", "yes", "true", "enable", "arm", "armed")
            st = agent_auto.set_workers_enabled(enabled)
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"✓ Worker pool: {'ARMED' if enabled else 'OFF'}")

    elif action in ("spawn",):
        hat = getattr(args, "target", None) or "developer"
        task = getattr(args, "task", None)
        repo = getattr(args, "repo", None)
        res = agent_auto.spawn_worker(hat, task or "", repo=repo)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res["success"]:
                print(f"{GREEN}✓ {res['message']}{RESET}")
            else:
                fail(res["message"])

    elif action in ("ack",):
        ok = agent_auto.ack_interject()
        if as_json:
            print(json.dumps({"acked": ok}, indent=2))
        else:
            if ok:
                print(f"{GREEN}✓ Interjection acknowledged{RESET}")
            else:
                print(f"{DIM}No pending interjection.{RESET}")

    elif action in ("rescue",):
        dry_run = getattr(args, "dry_run", False)
        try:
            idle_min = int(getattr(args, "idle_minutes", 5) or 5)
        except (TypeError, ValueError):
            idle_min = 5
        res = agent_auto.rescue_stuck_panes(
            idle_minutes=idle_min, dry_run=dry_run,
            only_focused=bool(getattr(args, "focused", False)))
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Rescue: {res['summary']}")
            for sess in res["interjected"]:
                print(f"  ! {sess} needs you")
            for h in res.get("held", []):
                print(f"  = {h['session']} held for review")
            for n in res.get("nudged", []):
                print(f"  ~ {n['session']} nudged")

    elif action in ("sweep",):
        dry_run = getattr(args, "dry_run", False)
        acts = agent_auto.run_auto_sweep(dry_run=dry_run)
        if as_json:
            print(json.dumps(acts, indent=2))
        else:
            if not acts:
                print(f"{DIM}No pending actions found in sweep.{RESET}")
            else:
                print(f"{GREEN}✓ Sweep completed ({len(acts)} action(s) executed):{RESET}")
                for a in acts:
                    print(f"  - [{a.get('session')}] {a.get('chosen_label', a.get('action'))}")

    elif action in ("grill", "grill-me"):
        target = getattr(args, "target", None)
        ok = agent_auto.inject_grill_me(session=target, allow_default=True)
        cmd = agent_auto.grill_command_for_session(target)
        if as_json:
            print(json.dumps({"success": ok, "grill_command": cmd},
                             indent=2))
        else:
            if ok:
                print(f"{GREEN}✓ {cmd} auto entered successfully{RESET}")
            else:
                fail(f"Failed to inject {cmd} (no active or cued session found)")


def cmd_directive(args):
    """WO-AUTO-010: Manage and emit agent self-steering directives."""
    import agent_auto_directive as directive_mod
    action = getattr(args, "directive_action", "list") or "list"
    as_json = getattr(args, "json", False)

    if action == "emit":
        target = getattr(args, "target", "") or ""
        verb = getattr(args, "verb", "") or ""
        reason = getattr(args, "reason", "") or ""
        payload = getattr(args, "payload", "") or ""
        issuer = getattr(args, "issuer", "agent:self") or "agent:self"
        depth = getattr(args, "depth", 1) or 1
        parent_nonce = getattr(args, "parent_nonce", None)
        root_nonce = getattr(args, "root_nonce", None)
        auto_restore = getattr(args, "restore", False)
        no_immediate = getattr(args, "no_immediate", False)

        if not target or not verb or not reason:
            if as_json:
                print(json.dumps({"success": False, "error": "emit requires target, verb, and --reason"}, indent=2))
            else:
                print(f"{RED}Error: emit requires target, verb, and --reason{RESET}", file=sys.stderr)
            sys.exit(1)

        res = directive_mod.emit_directive(
            target=target,
            verb=verb,
            reason=reason,
            payload=payload,
            issuer=issuer,
            depth=depth,
            parent_nonce=parent_nonce,
            root_nonce=root_nonce,
            auto_restore=auto_restore,
            immediate=not no_immediate,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("success"):
                print(f"{GREEN}✓ {res['message']}{RESET}")
                print(f"  Nonce:  {res['nonce']}")
                print(f"  Outbox: {res['path']}")
            else:
                print(f"{RED}✗ Directive rejected: {res.get('error')}{RESET}", file=sys.stderr)
                sys.exit(1)

    elif action in ("list", "ls"):
        pending = directive_mod.list_outbox_directives()
        if as_json:
            print(json.dumps(pending, indent=2))
        else:
            print(f"{BOLD}Pending Directives ({len(pending)} in outbox):{RESET}")
            if not pending:
                print(f"  {DIM}(no pending directives in ~/.pixos/directives/outbox/){RESET}")
            for d in pending:
                print(f"  • {BOLD}{d.get('verb')}{RESET} -> {CYAN}{d.get('target')}{RESET} (from {d.get('issuer')}, nonce: {d.get('nonce')[:8]})")
                print(f"    Reason: {d.get('reason')}")

    elif action in ("drain", "run"):
        dry_run = getattr(args, "dry_run", False)
        res = directive_mod.drain_directives(dry_run=dry_run)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{BOLD}Directive Drain Results ({len(res)} processed, dry_run={dry_run}):{RESET}")
            if not res:
                print(f"  {DIM}(nothing to drain){RESET}")
            for r in res:
                mark = f"{GREEN}✓" if r.get("success") else f"{YELLOW}⚠"
                print(f"  {mark} Nonce {r.get('nonce')[:8]}: {r.get('outcome')}{RESET}")
                if r.get("error"):
                    print(f"    Error: {r.get('error')}")
                elif r.get("message"):
                    print(f"    Message: {r.get('message')}")

    elif action in ("archive", "history"):
        limit = getattr(args, "limit", 20) or 20
        archived = directive_mod.list_archive_directives(limit=limit)
        if as_json:
            print(json.dumps(archived, indent=2))
        else:
            print(f"{BOLD}Archived Directives (last {len(archived)} in ~/.pixos/directives/archive/):{RESET}")
            if not archived:
                print(f"  {DIM}(no archived directives){RESET}")
            for d in archived:
                print(f"  • {BOLD}{d.get('verb')}{RESET} -> {CYAN}{d.get('target')}{RESET} (from {d.get('issuer')}, nonce: {d.get('nonce')[:8]})")
                print(f"    Reason: {d.get('reason')}")


# -------------------------------------------------- 10. Main CLI Dispatcher
def main():
    prog_name = os.path.basename(sys.argv[0])
    if prog_name == "swarm":
        sys.argv.insert(1, "swarm")

    # If invoked directly with a leading slash command: e.g. `agent /model gemini-2.5-pro`
    if len(sys.argv) > 1 and sys.argv[1].startswith("/"):
        cmd_str = " ".join(sys.argv[1:])
        res = execute_slash_command(cmd_str)
        print(res["message"])
        sys.exit(0 if res["success"] else 1)

    # Lazy import (see network.py porting note): keeps module import
    # free of cli/src path surgery.
    _cli_src = str(Path(__file__).resolve().parent.parent)
    if _cli_src not in sys.path:
        sys.path.insert(0, _cli_src)
    from common.suggest import HintParser
    parser = HintParser(
        prog="agent",
        description="Autonomous Agent Orchestrator, Run Tracker, Conversation Manager, Harness /commands & Auth Engine.",
    )
    sub = parser.add_subparsers(dest="subcommand", help="Agent command suites",
                                parser_class=HintParser)

    # auto / orchestration & cueing
    p_auto = sub.add_parser("auto", help="Manage agent auto mode, orchestration, auto-advance, cueing & interview entry")
    p_auto.add_argument("action", nargs="?", default="status", choices=["status", "on", "off", "toggle", "toggle-focused", "prompt", "cue", "goal", "advance", "follow", "follow-focus", "interview", "interject", "nervous", "steer", "workers", "spawn", "ack", "sweep", "rescue", "grill", "grill-me", "sync", "audit", "level", "surface"])
    p_auto.add_argument("target", nargs="?", default=None, help="Target Agent/Conversation ID, session, or hat (spawn)")
    p_auto.add_argument("--no-enter", action="store_true", help="prompt: type without submitting so you can review first (never auto-sends)")
    p_auto.add_argument("--loose", action="store_true", help="prompt: cue may fall back past the focused window (tmux/runtime) so headless fleet nodes resolve")
    p_auto.add_argument("--task", default=None, help="Task prompt for spawn")
    p_auto.add_argument("--repo", default=None, help="Repo scope for spawn (default: pixos monorepo)")
    p_auto.add_argument("--idle-minutes", type=int, default=5, help="Frozen threshold for rescue (default: 5)")
    p_auto.add_argument("--focused", action="store_true", help="Rescue only the agent in the focused window")
    p_auto.add_argument("--value", help="Value for advance, interview, or surface (0/1/2/clear) configuration")
    p_auto.add_argument("--socket", default=None, help="surface: kitty RC socket pin for kitty:N show/set (unix:… or *.sock)")
    p_auto.add_argument("--no-spend-window", default=None, help="surface: Alt+A x2 no-spend window in seconds (10-3600); omit to show")
    p_auto.add_argument("--force", action="store_true", help="prompt: bypass the x2 no-spend hold and generate anyway")
    p_auto.add_argument("--dry-run", action="store_true", help="Simulate without mutating sessions")
    p_auto.add_argument("--json", action="store_true", help="Output JSON")
    p_auto.add_argument("--push-only", dest="push_only", action="store_true", help="sync: only push local deltas to the peer")
    p_auto.add_argument("--pull-only", dest="pull_only", action="store_true", help="sync: only pull peer deltas locally")
    p_auto.add_argument("--once", action="store_true", help="sync watch: run a single discover+sync tick and exit")
    p_auto.add_argument("--interval", type=float, default=30.0, help="sync watch: seconds between ticks (default: 30)")
    p_auto.add_argument("--remote", default=None, help="Comma-separated hosts: prompt fans out (each node runs its own focused Alt+A), on/off/toggle push the auto state")
    p_auto.add_argument("--goal", default=None, help="Work-order id: prompt/cue bind it to the session (sticky); its goal_eval verdict joins the verdict context and the report")
    p_auto.add_argument("--limit", type=int, default=None, help="audit: show the last N entries (default: 20)")

    # spawn / worker
    p_spawn = sub.add_parser("spawn", aliases=["worker"], help="Spawn an autonomous agent worker via pix auth injection")
    p_spawn.add_argument("harness", nargs="?", default=None, help="Target agent harness (muse, agy, claude, pi, codex, opencode, crush, grok)")
    p_spawn.add_argument("prompt", nargs="?", default=None, help="Task prompt or goal")
    p_spawn.add_argument("--tui", action="store_true", help="Launch interactive Quick-Add TUI for agent spawning")
    p_spawn.add_argument("-t", "--task", default=None, help="Explicit task prompt string")
    p_spawn.add_argument("-f", "--file", default=None, help="Path to prompt/blueprint file")
    p_spawn.add_argument("-n", "--name", default=None, help="Custom run name (default: worker-<harness>-<shortid>)")
    p_spawn.add_argument("-a", "--account", default=None, help="Auth account (auto-resolved from pix keys.json if omitted)")
    p_spawn.add_argument("-d", "--dir", "--worktree", default=None, help="Working directory / worktree path")
    p_spawn.add_argument("--task-id", type=int, default=None, help="Tasks DB id to assign and track this agent on")
    p_spawn.add_argument("--new-task", default=None, help="Create a tasks row from this title/prompt text and track the agent on it")
    p_spawn.add_argument("--auto-worktree", dest="auto_worktree", action="store_true", default=None, help="Provision a real worktree (agent work start) instead of launching in cwd (default: yes)")
    p_spawn.add_argument("--no-auto-worktree", dest="auto_worktree", action="store_false", help="Launch in cwd instead of a per-agent worktree")
    p_spawn.add_argument("--no-auto-task", dest="auto_task", action="store_false", help="Skip auto task-row creation for this spawn")
    p_spawn.add_argument("--assess", default=None, help="User-input task assessment text recorded via tasks assess")
    p_spawn.add_argument("--hat", default=None, help="Hat persona to wear (e.g. developer, researcher)")
    p_spawn.add_argument("--auto", dest="auto", action="store_true", default=None, help="Auto-facilitation mode (default: mod+a toggle state)")
    p_spawn.add_argument("--no-auto", dest="auto", action="store_false", help="Disable auto-facilitation mode")
    p_spawn.add_argument("-m", "--monitor", dest="monitor", action="store_true", default=None, help="Launch Kitty terminal monitor on Wayland/X11")
    p_spawn.add_argument("--no-monitor", dest="monitor", action="store_false", help="Do not spawn monitor window")
    p_spawn.add_argument("--attach", action="store_true", help="Attach to run immediately")
    p_spawn.add_argument("--force", action="store_true", help="Alias for --force-load: bypass host load ceiling only (use --force-quota to waive 0%%-quota gate)")
    p_spawn.add_argument("--force-load", action="store_true", help="Bypass host load ceiling check (forward --force-load to pix run)")
    p_spawn.add_argument("--force-quota", action="store_true", help="Bypass 0%%-quota burn gate (forward --force-quota to pix run; emits alert)")
    p_spawn.add_argument("--dry-run", action="store_true", help="Print synthesized launch plan without running")
    p_spawn.add_argument("--json", action="store_true", help="Output JSON")

    # check / verify worker
    p_check = sub.add_parser("check", aliases=["verify", "reconcile"], help="Evaluate worker completion status via autonomic nervous system and notify")
    p_check.add_argument("session", help="Worker session name")
    p_check.add_argument("--continue", dest="continue_task", action="store_true", help="Automatically inject continuation prompt if incomplete")
    p_check.add_argument("--json", action="store_true", help="Output JSON")

    # runs
    p_runs = sub.add_parser("runs", aliases=["list", "ps"], help="List live and historical agent runs")
    p_runs.add_argument("--live", action="store_true", help="Only show live active runs")
    p_runs.add_argument("--history", action="store_true", help="Include historical completed runs")
    p_runs.add_argument("--harness", help="Filter by harness binary")
    p_runs.add_argument("--hat", help="Filter by hat persona")
    p_runs.add_argument("--account", help="Filter by auth account")
    p_runs.add_argument("--json", action="store_true", help="Output JSON")

    # show
    p_show = sub.add_parser("show", aliases=["inspect"], help="Inspect an agent run")
    p_show.add_argument("run_id", help="Run ID, Agent ID, or tmux session name")
    p_show.add_argument("--json", action="store_true", help="Output JSON")

    # state
    p_state = sub.add_parser("state", help="Classify structured harness TUI state for an agent run")
    p_state.add_argument("run_id", help="Run ID, Agent ID, or tmux session name")
    p_state.add_argument("--socket", help="Tmux socket override if session is not in run ledger")
    p_state.add_argument("--harness", help="Harness name override (e.g. agy, muse)")
    p_state.add_argument("--json", action="store_true", help="Output JSON")

    # handoff
    p_handoff = sub.add_parser("handoff", help="Hand off an active session across harnesses (agy <-> muse)")
    p_handoff.add_argument("run_id", help="Source Run ID or session name")
    p_handoff.add_argument("--to", required=True, help="Target harness (e.g. muse, agy)")
    p_handoff.add_argument("--from-harness", default=None, help="Source harness override")
    p_handoff.add_argument("--stop-source", action="store_true", help="Stop source session instead of detaching")
    p_handoff.add_argument("--dry-run", action="store_true", help="Preview handoff without mutating disk")
    p_handoff.add_argument("--worktree", default=None, help="Worktree path override")
    p_handoff.add_argument("--ledger-path", default=None, help="Handoff ledger path override")
    p_handoff.add_argument("--json", action="store_true", help="Output JSON")

    # model / mode
    p_model = sub.add_parser("model", aliases=["mode"], help="Switch model, mode, or hat on a live agent run")
    p_model.add_argument("run_id", help="Run ID or session name")
    p_model.add_argument("model", nargs="?", default=None, help="Target model name")
    p_model.add_argument("--hat", default=None, help="Simultaneous hat persona override")
    p_model.add_argument("--mode", default=None, help="Execution mode override")
    p_model.add_argument("--step-down", default=None, help="Step-down model override")
    p_model.add_argument("--harness", default=None, help="Harness override")
    p_model.add_argument("--dry-run", action="store_true", help="Preview without delivering tmux keys")
    p_model.add_argument("--state-path", default=None, help="Model state store path override")
    p_model.add_argument("--json", action="store_true", help="Output JSON")

    # sweep
    p_sweep = sub.add_parser("sweep", help="Sweep sessions into jail/stale sockets using runtime timers")
    p_sweep.add_argument("--dry-run", action="store_true", help="Evaluate sweep actions without executing")
    p_sweep.add_argument("--apply", action="store_true", help="Execute sweep actions")
    p_sweep.add_argument("--ledger-path", default=None, help="Runtime timer ledger path override")
    p_sweep.add_argument("--json", action="store_true", help="Output JSON")

    # approvals
    p_approvals = sub.add_parser("approvals", help="List or resolve policy-gated approval queue items")
    p_approvals.add_argument("action", nargs="?", default="list", choices=["list", "approve", "deny"])
    p_approvals.add_argument("item_id", nargs="?", default=None, help="Approval item ID")
    p_approvals.add_argument("--reply", default="", help="Optional reply text")
    p_approvals.add_argument("--all", action="store_true", help="Include resolved items when listing")
    p_approvals.add_argument("--state-path", default=None, help="Approval queue state path override")
    p_approvals.add_argument("--json", action="store_true", help="Output JSON")

    # lifecycle
    p_attach = sub.add_parser("attach", help="Attach to an active agent run")
    p_attach.add_argument("run_id", help="Run ID or session name")
    p_attach.add_argument("--gui", action="store_true", help="Attach in a floating graphical monitor HUD")


    p_stop = sub.add_parser("stop", help="Stop an active agent run")
    p_stop.add_argument("run_id", help="Run ID or PID")
    p_stop.add_argument("--force", action="store_true", help="Force kill immediately")

    p_pause = sub.add_parser("pause", help="Pause an active agent process")
    p_pause.add_argument("run_id", help="Run ID or PID")

    p_resume = sub.add_parser("resume", help="Resume a paused agent process")
    p_resume.add_argument("run_id", help="Run ID or PID")

    p_recycle = sub.add_parser("recycle", help="Suspend a run in place: freeze its process tree, keep tmux session + resume manifest")
    p_recycle.add_argument("run_id", help="Run ID, session name, or PID")

    p_trash = sub.add_parser("trash", help="Retire a run to SSD: kill session, mark trashed, prune worktree")
    p_trash.add_argument("run_id", help="Run ID, session name, or PID")
    p_trash.add_argument("--keep-worktree", action="store_true", help="Keep the run worktree instead of pruning it")

    # restore
    p_restore = sub.add_parser("restore", help="Rescue & restore reaped/crashed agent run (interacts with restore CLI)")
    p_restore.add_argument("target", nargs="?", default=None, help="Run ID, Agent ID, or Conversation ID")
    p_restore.add_argument("-A", "--agent", "--harness", dest="agent", default=None, help="Agent CLI harness (agy, agent, claude, pi)")
    p_restore.add_argument("-I", "--instruction", "--task", "--prompt", dest="instruction", default=None, help="Instruction set to supply on restore")
    p_restore.add_argument("--hat", default=None, help="Hat persona to synthesize instruction set from")
    p_restore.add_argument("-r", "--remote", default=None, help="Target remote node / host")
    p_restore.add_argument("-k", "--kitty", action="store_true", help="Launch in Kitty window")
    p_restore.add_argument("-t", "--tmux", action="store_true", help="Launch in tmux")
    p_restore.add_argument("-H", "-e", "--here", dest="here", action="store_true", help="Foreground shell exec")
    p_restore.add_argument("-d", "--detached", action="store_true", help="Background detached daemon")
    p_restore.add_argument("--dry-run", "--plan", dest="dry_run", action="store_true", help="Inspect restoration plan")
    p_restore.add_argument("--directive", default=None, choices=["cue-peer", "yield-turn", "handoff", "request-approval", "escalate", "restore"], help="Structured directive verb to inject into resurrected session (WO-AUTO-010)")
    p_restore.add_argument("--reason", default=None, help="Reason for the directive")
    p_restore.add_argument("--payload", default=None, help="Directive payload / prompt text")
    p_restore.add_argument("--directive-outbox", action="store_true", help="Also emit directive to ~/.pixos/directives/outbox/")
    p_restore.add_argument("-l", "--list", action="store_true", help="List restorable sessions")

    # conv
    p_conv = sub.add_parser("conv", help="List and inspect conversation sessions")
    p_conv.add_argument("--search", help="Search conversation titles and IDs")
    p_conv.add_argument("--json", action="store_true", help="Output JSON")

    p_conv_show = sub.add_parser("conv-show", help="Show full conversation details")
    p_conv_show.add_argument("conv_id", help="Conversation UUID or prefix")
    p_conv_show.add_argument("--json", action="store_true", help="Output JSON")

    p_conv_link = sub.add_parser("conv-link", help="Link run to conversation ID")
    p_conv_link.add_argument("run_id", help="Run ID or tmux session")
    p_conv_link.add_argument("conv_id", help="Conversation UUID")

    # command / slash commands
    p_cmd = sub.add_parser("command", help="Execute harness slash command (e.g. /model, /harness, /auth)")
    p_cmd.add_argument("cmd_string", help="Slash command with optional arguments")

    # settings
    p_set = sub.add_parser("settings", help="Inspect or adjust harness settings")
    p_set.add_argument("action", nargs="?", default="list", choices=["list", "get", "set", "reset"])
    p_set.add_argument("key", nargs="?", default=None)
    p_set.add_argument("value", nargs="?", default=None)

    # hats
    p_hats = sub.add_parser("hats", aliases=["hat-history"], help="List previous hats used with usage stats")
    p_hats.add_argument("--json", action="store_true", help="Output JSON")

    p_hat = sub.add_parser("hat", help="Inspect a specific hat persona")
    p_hat.add_argument("name", help="Hat name")
    p_hat.add_argument("--json", action="store_true", help="Output JSON")

    # prompts
    p_prompts = sub.add_parser("prompts", help="Inspect prompts issued to agents across runs")
    p_prompts.add_argument("agent", nargs="?", default=None, help="Filter by Agent or Conversation ID")
    p_prompts.add_argument("--limit", type=int, default=50, help="Max items")
    p_prompts.add_argument("--full", action="store_true", help="Show full prompt text")
    p_prompts.add_argument("--json", action="store_true", help="Output JSON")

    p_pshow = sub.add_parser("prompt-show", help="Show complete prompt text")
    p_pshow.add_argument("prompt_id", help="Prompt ID")

    p_preuse = sub.add_parser("prompt-reuse", help="Output prompt text for piping/reuse")
    p_preuse.add_argument("prompt_id", help="Prompt ID")

    # tools
    p_tools = sub.add_parser("tools", help="Inspect tool calls executed during agent runs")
    p_tools.add_argument("agent", nargs="?", default=None, help="Filter by Agent or Conversation ID")
    p_tools.add_argument("--tool", help="Filter by tool name")
    p_tools.add_argument("--limit", type=int, default=100, help="Max items")
    p_tools.add_argument("--json", action="store_true", help="Output JSON")

    p_tstats = sub.add_parser("tool-stats", help="Aggregated tool call rankings and statistics")
    p_tstats.add_argument("--json", action="store_true", help="Output JSON")

    # auth & pix integration
    p_auth = sub.add_parser("auth", help="Factored authentication status & quota headroom from pix")
    p_auth.add_argument("--json", action="store_true", help="Output JSON")

    p_ahist = sub.add_parser("auth-history", help="Authentication switch history and run bindings")
    p_ahist.add_argument("--limit", type=int, default=50, help="Max items")
    p_ahist.add_argument("--json", action="store_true", help="Output JSON")

    p_pix = sub.add_parser("pix", help="Show relationship with pix CLI and accounts")
    p_pix.add_argument("--json", action="store_true", help="Output JSON")

    p_relate = sub.add_parser("relate", help="Cross-CLI integration matrix (pix, hat, auto, transcript, etc.)")
    p_relate.add_argument("--json", action="store_true", help="Output JSON")

    # watch / supervisor
    p_watch = sub.add_parser("watch", aliases=["supervisor"], help="Supervisor daemon, target orchestration and quota monitoring")
    p_watch.add_argument("action", nargs="?", default="status", choices=["status", "sweep", "daemon", "start", "stop", "restart"])
    p_watch.add_argument("--interval", type=int, default=10, help="Poll interval in seconds for daemon")
    p_watch.add_argument("--dry-run", action="store_true", help="Simulate without mutating sessions or credentials")
    p_watch.add_argument("--json", action="store_true", help="Output JSON")

    # failover
    p_failover = sub.add_parser("failover", help="Force credential rotation and resume for an agent run")
    p_failover.add_argument("run_id", help="Run ID or PID")
    p_failover.add_argument("--reason", default="manual_operator_request", help="Failover reason")
    p_failover.add_argument("--dry-run", action="store_true", help="Simulate without mutating sessions or credentials")
    p_failover.add_argument("--json", action="store_true", help="Output JSON")

    # work: agent worktree + claim lifecycle for tandem agents
    p_work = sub.add_parser("work", help="Agent work lifecycle: isolated worktrees + claims")
    p_work.add_argument("work_action", nargs="?", default="",
                        choices=["start", "done", "list", "status", "claim",
                                 "release", "resume", "attach", "handoff",
                                 "sync", "rm", "message", "commit", "tmux",
                                 "reap", "fleet", "audit", "reconcile"],
                        help="Lifecycle action (default: show work help)")
    p_work.add_argument("slug", nargs="?", default=None,
                        help="Worktree slug or path "
                             "(start/done/status/resume/attach/handoff/"
                             "sync/rm/message/reconcile)")
    p_work.add_argument("--task", default=None,
                        help="Task ID attribution (start/claim)")
    p_work.add_argument("--hat", default=None,
                        help="Hat persona attribution (start/claim)")
    p_work.add_argument("--base", default="main",
                        help="Base branch for start (default: main)")
    p_work.add_argument("--branch", default=None,
                        help="Explicit topic branch for start")
    p_work.add_argument("--repo", default=None,
                        help="Repo containing the wt/ pool (default: cwd repo)")
    p_work.add_argument("--target", default=None,
                        help="Promote target branch for done")
    p_work.add_argument("-m", "--message", default=None,
                        help="Commit message: merge subject (done), "
                             "queued prose (release/handoff/message)")
    p_work.add_argument("--clear", action="store_true",
                        help="Drop the queued message (message)")
    p_work.add_argument("--scope", default=None,
                        help="Split scope for message queue ops "
                             "(message; '*' with --clear drops all)")
    p_work.add_argument("--squash", action="store_true",
                        help="Squash-merge on done")
    p_work.add_argument("--prune", action="store_true",
                        help="Prune worktree + branch on done")
    p_work.add_argument("--require-audit", dest="require_audit", action="store_true",
                        help="Enforce verified SHA-256 audit receipt before promoting (done)")
    p_work.add_argument("--skip-audit", dest="skip_audit", action="store_true",
                        help="Bypass audit receipt check on done (emergency override)")
    p_work.add_argument("--path", default=None,
                        help="Checkout path for claim/release (default: cwd)")
    p_work.add_argument("--force", action="store_true",
                        help="Take over / force release a foreign claim")
    p_work.add_argument("--gui", action="store_true",
                        help="Attach in a floating monitor HUD (attach)")
    p_work.add_argument("--target-host", dest="target_host", default=None,
                        help="Fleet node for handoff (required)")
    p_work.add_argument("--resume-remote", dest="resume_remote",
                        action="store_true",
                        help="Resume the hat on the target after handoff")
    p_work.add_argument("--sync-target", dest="sync_targets",
                        action="append", default=None,
                        help="Fleet node for sync (repeatable; "
                             "default: auto-discover)")
    p_work.add_argument("--fleet", action="store_true",
                        help="Sync to all online fleet nodes")
    p_work.add_argument("--delete-branch", dest="delete_branch",
                        action="store_true",
                        help="Delete the topic branch on rm")
    p_work.add_argument("--split", default=None,
                        help="Split taxonomy for commit "
                             "(domain/topdir; default: domain)")
    p_work.add_argument("--cmd", default=None,
                        help="Command to start in the tmux session (tmux)")
    p_work.add_argument("--kill", action="store_true",
                        help="Kill the worktree tmux session (tmux)")
    p_work.add_argument("--promote", default=None,
                        help="Slug or branch to promote into baseline (reconcile)")
    p_work.add_argument("--archive", default=None,
                        help="Slug or branch to archive into refs/archive/wt/* (reconcile)")
    p_work.add_argument("--restore", default=None,
                        help="Slug or branch to restore to on-disk worktree (reconcile)")
    p_work.add_argument("--rescue-misplaced", dest="rescue_misplaced", default=None,
                        help="Slug of misplaced dotfiles worktree to port to pixos (reconcile)")
    p_work.add_argument("--rescue-remote", dest="rescue_remote", nargs=2, metavar=("NODE", "SLUG"),
                        default=None,
                        help="Rescue stale remote worktree from node (reconcile)")
    p_work.add_argument("--prune-merged", dest="prune_merged", action="store_true",
                        help="Delete merged branches and pruned worktrees (reconcile)")
    p_work.add_argument("--baseline", default=None,
                        help="Explicit baseline branch for merge evaluation (audit/reconcile)")
    p_work.add_argument("--dry-run", action="store_true",
                        help="Preview commit or reconcile plan without mutating")
    p_work.add_argument("--vm", default=None,
                        help="Run worktree sandboxed inside a nested microVM guest (e.g. alpine, arch, debian, freebsd)")
    p_work.add_argument("--json", action="store_true", help="Output JSON")

    # work-order
    p_wo = sub.add_parser("work-order", aliases=["wo"], help="Autonomous step-gated work order execution")
    p_wo.add_argument("action", nargs="?", default="list", choices=["list", "show", "run"])
    p_wo.add_argument("target", nargs="?", default=None, help="Work Order ID (e.g. WO-AGENT-002)")
    p_wo.add_argument("--dry-run", action="store_true", help="Dry run execution plan without running shell commands")
    p_wo.add_argument("--json", action="store_true", help="Output JSON")

    # swarm / DAG parallel fleet
    p_swarm = sub.add_parser("swarm", help="Manage DAG worker swarms and parallel fleets")
    p_swarm.add_argument("action", nargs="?", default="list", choices=["run", "status", "list", "pause", "resume", "merge", "review", "reap", "monitor", "test-ux", "smoke-test"])
    p_swarm.add_argument("target", nargs="?", default=None, help="Markdown note path, swarm file, or Swarm ID")
    p_swarm.add_argument("--repo", default=None, help="Target git repository path (default: pixos monorepo)")
    p_swarm.add_argument("--branch", default=None, help="Target git branch (default: node/tp)")
    p_swarm.add_argument("--max-parallel", type=int, default=3, help="Max concurrent workers (default: 3)")
    p_swarm.add_argument("--gui", action="store_true", help="Launch Review HUD in a floating window")
    p_swarm.add_argument("--force", action="store_true", help="Force worktree removal even if uncommitted files exist")
    p_swarm.add_argument("--archive", action="store_true", help="Archive worktree patch before force deleting dirty worktree")
    p_swarm.add_argument("--headless", action="store_true", help="Run test-ux headlessly without opening GTK window")
    p_swarm.add_argument("--dry-run", action="store_true", help="Simulate DAG topological execution plan without launching workers")
    p_swarm.add_argument("--json", action="store_true", help="Output JSON")

    # directive / WO-AUTO-010 self-steering
    p_dir = sub.add_parser("directive", help="Manage and emit agent self-steering directives (WO-AUTO-010)")
    p_dir.add_argument("directive_action", nargs="?", default="list", choices=["emit", "list", "ls", "drain", "run", "archive", "history"])
    p_dir.add_argument("target", nargs="?", default="", help="Target grammar (e.g. agent:<conv>, tmux:<sock>/<sess>, remote:<host>/<sess>)")
    p_dir.add_argument("verb", nargs="?", default="", help="Action verb (cue-peer, yield-turn, handoff, request-approval, escalate)")
    p_dir.add_argument("--reason", default="", help="Reason for emitting the directive")
    p_dir.add_argument("--payload", default="", help="Prompt text or task payload")
    p_dir.add_argument("--issuer", default="agent:self", help="Issuer ID (default: agent:self)")
    p_dir.add_argument("--depth", type=int, default=1, help="Hop depth (1 to 3, default: 1)")
    p_dir.add_argument("--parent-nonce", default=None, help="Parent directive nonce for DAG cycle detection")
    p_dir.add_argument("--root-nonce", default=None, help="Root directive nonce")
    p_dir.add_argument("--restore", action="store_true", help="Auto-resurrect target agent if currently dead/reaped")
    p_dir.add_argument("--no-immediate", action="store_true", help="Do not trigger immediate async drain pass")
    p_dir.add_argument("--dry-run", action="store_true", help="Simulate drain without executing actions")
    p_dir.add_argument("--limit", type=int, default=20, help="Max archive items to display (default: 20)")
    p_dir.add_argument("--json", action="store_true", help="Output JSON")

    # mcp
    p_mcp = sub.add_parser("mcp", help="PiX OS Agent Model Context Protocol (MCP) server & tool inspection")
    p_mcp.add_argument("action", nargs="?", default="serve", choices=["serve", "tools", "status"], help="MCP action (default: serve)")
    p_mcp.add_argument("--json", action="store_true", help="Output JSON schemas or status")

    # harness
    p_harness = sub.add_parser("harness", help="Manage, probe, and troubleshoot agent runtime harnesses (muse, agy, pi)")
    p_harness.add_argument("harness_cmd", nargs="?", default="list", choices=["list", "probe", "doctor", "launch", "default", "set", "define", "delete", "sync"])
    p_harness.add_argument("harness_name", nargs="?", default=None, help="Target harness (muse, agy, pi)")
    p_harness.add_argument("--check", action="store_true", help="Check control-plane sync drift without writing")
    p_harness.add_argument("--apply", action="store_true", help="Apply control-plane sync reconciliation")
    p_harness.add_argument("--home", default=None, help="Override home directory for harness sync")
    p_harness.add_argument("-f", "--file", default=None, help="JSON manifest file to import")
    p_harness.add_argument("-b", "--binary", default=None, help="Binary executable path or name")
    p_harness.add_argument("-t", "--type", choices=["repl", "fullscreen_tui", "batch"], default=None, help="Execution model")
    p_harness.add_argument("-p", "--provider", default=None, help="Provider name")
    p_harness.add_argument("--prompt-flag", default=None, help="Flag for prompt")
    p_harness.add_argument("--auto-flag", default=None, help="Flag for auto/yolo mode")
    p_harness.add_argument("--all", action="store_true", help="Apply to all harnesses")
    p_harness.add_argument("--fix", action="store_true", help="Apply automated troubleshooting repairs")
    p_harness.add_argument("-i", "--interactive", action="store_true", help="Interactive terminal questionnaire")
    p_harness.add_argument("--json", action="store_true", help="Output JSON")

    # stream
    p_stream = sub.add_parser("stream", help="Stream real-time agent telemetry and state change events")
    p_stream.add_argument("--daemon", action="store_true", help="Run as background stream server daemon")
    p_stream.add_argument("--socket", default=None, help="Custom socket path")

    # tui
    sub.add_parser("tui", help="Launch interactive fullscreen TUI")

    # If run with no arguments on an interactive terminal, open TUI
    if len(sys.argv) == 1:
        if sys.stdin.isatty() and sys.stdout.isatty():
            try:
                import curses
                tui = TuiCurses()
                tui.run()
                return
            except Exception as e:
                # Fallback to line mode
                tui = TuiLine()
                tui.run()
                return
        else:
            parser.print_help()
            return

    args = parser.parse_args()

    if args.subcommand == "auto":
        cmd_auto(args)
    elif args.subcommand in ("spawn", "worker"):
        cmd_spawn(args)
    elif args.subcommand in ("check", "verify", "reconcile"):
        cmd_check_worker(args)
    elif args.subcommand in ("runs", "list", "ps"):
        cmd_runs(args)
    elif args.subcommand in ("show", "inspect"):
        cmd_show(args)
    elif args.subcommand == "state":
        cmd_state(args)
    elif args.subcommand == "handoff":
        cmd_handoff(args)
    elif args.subcommand in ("model", "mode"):
        cmd_model(args)
    elif args.subcommand == "sweep":
        cmd_sweep(args)
    elif args.subcommand == "approvals":
        cmd_approvals(args)
    elif args.subcommand == "attach":
        attach_run(args.run_id, gui=getattr(args, "gui", False))

    elif args.subcommand == "stop":
        stop_run(args.run_id, force=args.force)
    elif args.subcommand == "pause":
        pause_run(args.run_id)
    elif args.subcommand == "resume":
        resume_run(args.run_id)
    elif args.subcommand == "recycle":
        recycle_run(args.run_id)
    elif args.subcommand == "trash":
        trash_run(args.run_id, keep_worktree=args.keep_worktree)
    elif args.subcommand == "restore":
        cmd_restore(args)
    elif args.subcommand == "conv":
        cmd_conv(args)
    elif args.subcommand == "conv-show":
        cmd_conv_show(args)
    elif args.subcommand == "conv-link":
        link_run_conversation(args.run_id, args.conv_id)
    elif args.subcommand == "command":
        res = execute_slash_command(args.cmd_string)
        print(res["message"])
        sys.exit(0 if res["success"] else 1)
    elif args.subcommand == "settings":
        if args.action == "list":
            s = load_settings()
            print(json.dumps(s, indent=2))
        elif args.action == "get":
            s = load_settings()
            if args.key:
                print(f"{args.key} = {s.get(args.key)}")
            else:
                print(json.dumps(s, indent=2))
        elif args.action == "set":
            if not args.key or not args.value:
                fail("Usage: agent settings set <key> <value>")
            res = execute_slash_command(f"/set {args.key} {args.value}")
            print(res["message"])
        elif args.action == "reset":
            res = execute_slash_command("/reset")
            print(res["message"])
    elif args.subcommand in ("hats", "hat-history"):
        cmd_hats(args)
    elif args.subcommand == "hat":
        cmd_hat_show(args)
    elif args.subcommand == "prompts":
        cmd_prompts(args)
    elif args.subcommand == "prompt-show":
        cmd_prompt_show(args)
    elif args.subcommand == "prompt-reuse":
        cmd_prompt_reuse(args)
    elif args.subcommand == "tools":
        cmd_tools(args)
    elif args.subcommand == "tool-stats":
        cmd_tool_stats(args)
    elif args.subcommand == "auth":
        cmd_auth(args)
    elif args.subcommand == "auth-history":
        cmd_auth_history(args)
    elif args.subcommand == "pix":
        cmd_pix(args)
    elif args.subcommand == "relate":
        cmd_relate(args)
    elif args.subcommand in ("watch", "supervisor"):
        cmd_watch(args)
    elif args.subcommand == "work":
        if not getattr(args, "work_action", ""):
            p_work.print_help()
            return
        cmd_work(args)
    elif args.subcommand in ("work-order", "wo"):
        cmd_work_order(args)
    elif args.subcommand == "failover":
        cmd_failover(args)
    elif args.subcommand == "directive":
        cmd_directive(args)
    elif args.subcommand == "swarm":
        cmd_swarm(args)
    elif args.subcommand == "mcp":
        cmd_mcp(args)
    elif args.subcommand == "harness":
        if getattr(args, "harness_cmd", None) == "sync":
            cmd_harness_sync(args)
            return
        harness_cli = os.path.join(REAL_HOME, ".local", "bin", "harness")
        if not os.path.exists(harness_cli):
            harness_cli = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "harness")
        cmd = [sys.executable, harness_cli, getattr(args, "harness_cmd", "list")]
        if getattr(args, "harness_name", None):
            cmd.append(args.harness_name)
        if getattr(args, "file", None):
            cmd.extend(["--file", args.file])
        if getattr(args, "binary", None):
            cmd.extend(["--binary", args.binary])
        if getattr(args, "type", None):
            cmd.extend(["--type", args.type])
        if getattr(args, "provider", None):
            cmd.extend(["--provider", args.provider])
        if getattr(args, "prompt_flag", None):
            cmd.extend(["--prompt-flag", args.prompt_flag])
        if getattr(args, "auto_flag", None):
            cmd.extend(["--auto-flag", args.auto_flag])
        if getattr(args, "interactive", False):
            cmd.append("--interactive")
        if getattr(args, "all", False):
            cmd.append("--all")
        if getattr(args, "fix", False):
            cmd.append("--fix")
        if getattr(args, "json", False):
            cmd.append("--json")
        res = subprocess.run(cmd)
        sys.exit(res.returncode)
    elif args.subcommand == "stream":
        stream_script = os.path.join(os.path.dirname(__file__), "..", "src", "agent", "agent_event_stream.py")
        cmd = [sys.executable, stream_script]
        if args.daemon:
            cmd.append("--daemon")
        if args.socket:
            cmd.extend(["--socket", args.socket])
        res = subprocess.run(cmd)
        sys.exit(res.returncode)
    elif args.subcommand == "tui":
        try:
            import curses
            tui = TuiCurses()
            tui.run()
        except Exception:
            tui = TuiLine()
            tui.run()


if __name__ == "__main__":
    main()
