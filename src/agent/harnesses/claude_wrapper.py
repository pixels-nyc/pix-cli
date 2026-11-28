#!/usr/bin/env python3
"""
claude_wrapper.py - Intelligent Harness Shadowing & Credential Injector for Claude Code.

Provides:
  1. Sovereign Credential Injection from PiX Store (`~/.config/pix/keys.json` -> ANTHROPIC_API_KEY).
  2. Upstream Binary Resolution avoiding recursion (filtering ~/.local/bin and wrapper path).
  3. Missing Harness Discovery & npm auto-install prompt.
  4. Per-Harness Tmux Supervision (`force_tmux` in claude.json, toggleable via `trix` [T]).
  5. Live Process Registration in `agents.db` for instant adoption into tmux (`trix` [A]).
"""

import os
import sys
import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

# Ensure in-tree cli/src is on sys.path
_SRC_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

# ANSI Colors
BOLD = "\033[1m"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
CYAN = "\033[1;36m"
RED = "\033[1;31m"
GRAY = "\033[0;90m"
RESET = "\033[0m"


def get_wrapper_dirs() -> List[str]:
    """Return directories that should be excluded when searching for upstream claude."""
    dirs = []
    # Current script's directory
    real_self = os.path.realpath(__file__)
    dirs.append(os.path.dirname(real_self))
    
    # Common PiX OS wrapper locations
    home = os.path.expanduser("~")
    dirs.append(os.path.join(home, ".local", "bin"))
    
    # In-tree cli/bin
    try:
        repo_root = Path(real_self).resolve().parents[3]
        dirs.append(str(repo_root / "cli" / "bin"))
    except Exception:
        pass
        
    return [os.path.abspath(d) for d in dirs]


def find_upstream_claude() -> Optional[str]:
    """
    Search PATH and known locations for the real upstream Claude Code binary,
    excluding PiX OS wrapper scripts.
    """
    # 1. Environment variable override
    env_override = os.environ.get("CLAUDE_UPSTREAM_BIN")
    if env_override and os.path.isfile(env_override) and os.access(env_override, os.X_OK):
        return env_override

    wrapper_dirs = set(get_wrapper_dirs())
    real_self = os.path.realpath(__file__)

    # 2. Filter PATH
    path_entries = os.environ.get("PATH", "").split(os.path.pathsep)
    candidates = ["claude", "claude-code"]

    for entry in path_entries:
        abs_entry = os.path.abspath(entry)
        if abs_entry in wrapper_dirs:
            continue
        for cand in candidates:
            p = os.path.join(abs_entry, cand)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                try:
                    if os.path.realpath(p) != real_self:
                        return p
                except Exception:
                    pass

    # 3. Known global installation locations
    home = os.path.expanduser("~")
    fallback_locations = [
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
        os.path.join(home, ".npm-global", "bin", "claude"),
        "/usr/bin/claude",
        "/opt/homebrew/bin/claude-code",
        "/usr/local/bin/claude-code",
    ]
    for p in fallback_locations:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            try:
                if os.path.realpath(p) != real_self:
                    return p
            except Exception:
                pass

    return None


def prompt_install_claude() -> Optional[str]:
    """Prompt user to install Claude Code via npm if interactive."""
    if not sys.stdin.isatty():
        print(f"{RED}Error: Claude Code CLI is not installed and cannot be found in PATH.{RESET}", file=sys.stderr)
        print("Install it with: npm install -g @anthropic-ai/claude-code", file=sys.stderr)
        return None

    print(f"\n{BOLD}{CYAN}PiX OS — Claude Code Harness Helper{RESET}")
    print(f"Claude Code was not found on your system.")
    try:
        reply = input(f"Would you like PiX OS to install it via npm now? [Y/n]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return None

    if reply in ("", "y", "yes"):
        npm_bin = shutil.which("npm")
        if not npm_bin:
            print(f"{RED}Error: 'npm' is not installed. Please install Node.js and npm first.{RESET}", file=sys.stderr)
            return None
        print(f"{CYAN}Running: npm install -g @anthropic-ai/claude-code...{RESET}")
        try:
            res = subprocess.run([npm_bin, "install", "-g", "@anthropic-ai/claude-code"])
            if res.returncode == 0:
                print(f"{GREEN}✓ Claude Code installed successfully.{RESET}\n")
                return find_upstream_claude()
            else:
                print(f"{YELLOW}⚠ npm install exited with code {res.returncode}.{RESET}", file=sys.stderr)
        except Exception as e:
            print(f"{RED}Failed to run npm install: {e}{RESET}", file=sys.stderr)
    return None


def resolve_pix_anthropic_key() -> Tuple[Optional[str], Optional[str]]:
    """
    Look up Anthropic API key in ~/.config/pix/keys.json.
    Returns: (api_key, account_name)
    """
    keys_file = Path(os.path.expanduser("~/.config/pix/keys.json"))
    if not keys_file.exists():
        return None, None

    try:
        data = json.loads(keys_file.read_text(encoding="utf-8"))
        accounts = data.get("accounts", {})
        active_account = data.get("active", {}).get("anthropic") or "work"

        # Check active account first
        if active_account in accounts:
            entry = accounts[active_account].get("anthropic")
            if isinstance(entry, dict) and entry.get("value"):
                return entry["value"], active_account
            elif isinstance(entry, str) and entry:
                return entry, active_account

        # Check any account with anthropic key
        for acc_name, acc_keys in accounts.items():
            if isinstance(acc_keys, dict) and "anthropic" in acc_keys:
                entry = acc_keys["anthropic"]
                if isinstance(entry, dict) and entry.get("value"):
                    return entry["value"], acc_name
                elif isinstance(entry, str) and entry:
                    return entry, acc_name
    except Exception:
        pass

    return None, None


def has_native_claude_login() -> bool:
    """Check if Claude Code has native login credentials saved."""
    claude_json = Path(os.path.expanduser("~/.claude.json"))
    if claude_json.exists():
        try:
            data = json.loads(claude_json.read_text(encoding="utf-8"))
            if data.get("oauthAccount") or data.get("primaryApiKey") or data.get("userID"):
                return True
        except Exception:
            pass
    return False


def is_harness_force_tmux() -> bool:
    """Check if claude harness has force_tmux enabled in manifests."""
    try:
        from agent.harnesses import get_harness
        h = get_harness("claude")
        if h:
            return getattr(h, "is_force_tmux", lambda: False)()
    except Exception:
        pass

    # Direct fallback check on manifest
    try:
        home = Path.home()
        for p in [
            home / ".config" / "pixos" / "harnesses" / "claude.json",
            Path(__file__).resolve().parents[4] / "system" / "configuration" / "harnesses" / "claude.json",
        ]:
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                return bool(data.get("force_tmux", False))
    except Exception:
        pass

    return False


def run_in_tmux(upstream_bin: str, argv: List[str]) -> int:
    """Wrap execution into a managed tmux session on socket claude."""
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        print(f"{YELLOW}⚠ tmux not found; falling back to direct foreground execution.{RESET}", file=sys.stderr)
        return run_foreground(upstream_bin, argv)

    # Resolve socket and session
    socket_dir = os.path.expanduser("~/.config/tmux/sockets")
    os.makedirs(socket_dir, exist_ok=True)
    socket_path = os.path.join(socket_dir, "claude")

    workspace = os.path.basename(os.getcwd()) or "root"
    session_name = f"claude:{workspace}"

    # Check if session already exists
    has_session = False
    try:
        check = subprocess.run([tmux_bin, "-S", socket_path, "has-session", "-t", session_name],
                               capture_output=True)
        has_session = (check.returncode == 0)
    except Exception:
        pass

    wrapper_path = os.path.realpath(__file__)

    if not has_session:
        # Create new session with --naked flag
        cmd_args = [wrapper_path, "--naked"] + argv
        create_res = subprocess.run([
            tmux_bin, "-S", socket_path, "new-session", "-d", "-s", session_name,
            "-c", os.getcwd(), " ".join(cmd_args)
        ])
        if create_res.returncode != 0:
            return run_foreground(upstream_bin, argv)

    # Attach to session
    return subprocess.run([tmux_bin, "-S", socket_path, "attach-session", "-t", session_name]).returncode


def run_foreground(upstream_bin: str, argv: List[str]) -> int:
    """Execute upstream Claude Code directly in current terminal with ledger registration."""
    # Filter out --naked flag if present
    filtered_argv = [a for a in argv if a != "--naked"]

    pid = os.getpid()
    run_id = f"claude-{pid}-{int(time.time())}"
    account = os.environ.get("PIX_ACCOUNT", "work")

    # Record spawn in run ledger / agents.db
    try:
        from common.run_ledger import record_spawn, record_stop
        record_spawn(
            run_id=run_id,
            session=f"claude-proc-{pid}",
            socket="claude",
            harness="claude",
            account=account,
            provider="anthropic",
            loop_mode="manual",
            host="local"
        )
    except Exception:
        record_stop = None

    exec_cmd = [upstream_bin] + filtered_argv
    try:
        from cgroup.cgroup_manager import build_scoped_command
        exec_cmd = build_scoped_command(exec_cmd, harness="claude")
    except Exception:
        pass

    try:
        proc = subprocess.run(exec_cmd)
        ret = proc.returncode
    except KeyboardInterrupt:
        ret = 130
    except Exception as e:
        print(f"{RED}Error executing Claude Code: {e}{RESET}", file=sys.stderr)
        ret = 1
    finally:
        if record_stop:
            try:
                record_stop(run_id, exit_status="completed" if ret == 0 else "failed")
            except Exception:
                pass

    return ret


CLAUDE_NON_TUI_SUBCOMMANDS = (
    "login", "logout", "mcp", "config", "doctor", "update", "install", "setup-token",
)


def main() -> int:
    raw_args = sys.argv[1:]

    # Fast bypass for version / help queries
    if raw_args and raw_args[0] in ("-v", "--version", "-h", "--help"):
        up = find_upstream_claude()
        if up:
            return subprocess.run([up] + raw_args).returncode

    # Stage 1 (tmux): standardized persistent zero-bloat wrap on ~/.config/tmux/sockets/claude
    try:
        from agent.harnesses.tmux_wrapper import maybe_wrap_tmux, check_pix_usage_nonblocking
        raw_args = maybe_wrap_tmux(
            "claude",
            sys.argv[0],
            raw_args,
            provider="anthropic",
            skip_subcommands=CLAUDE_NON_TUI_SUBCOMMANDS,
        )
    except Exception:
        check_pix_usage_nonblocking = None

    # Locate upstream binary
    upstream_bin = find_upstream_claude()
    if not upstream_bin:
        upstream_bin = prompt_install_claude()
        if not upstream_bin:
            return 1

    # Stage 2 (/usage): fast cache-only startup warning
    if check_pix_usage_nonblocking is not None:
        warn = check_pix_usage_nonblocking("claude")
        if warn:
            print(warn, file=sys.stderr)

    # Inject sovereign credentials from pix store if ANTHROPIC_API_KEY is unset
    if "ANTHROPIC_API_KEY" not in os.environ:
        pix_key, account = resolve_pix_anthropic_key()
        if pix_key:
            os.environ["ANTHROPIC_API_KEY"] = pix_key
            if account:
                os.environ["PIX_ACCOUNT"] = account
        elif not has_native_claude_login() and sys.stdin.isatty():
            # Prompt user for credentials
            print(f"{BOLD}{CYAN}PiX OS — Anthropic Credential Setup{RESET}")
            print("No Anthropic API key found in PiX store (~/.config/pix/keys.json)")
            print("  1. Enter Anthropic API Key (saved securely to PiX store)")
            print("  2. Run browser login (claude login)")
            print("  3. Continue without injecting credentials")
            try:
                choice = input("Select [1-3, default 3]: ").strip()
                if choice == "1":
                    import getpass
                    key = getpass.getpass("Enter ANTHROPIC_API_KEY: ").strip()
                    if key:
                        pix_bin = shutil.which("pix")
                        if pix_bin:
                            subprocess.run([pix_bin, "key-add", "anthropic", key])
                        os.environ["ANTHROPIC_API_KEY"] = key
                elif choice == "2":
                    return subprocess.run([upstream_bin, "login"]).returncode
            except (EOFError, KeyboardInterrupt):
                print()

    # Stage 1 already wrapped interactive bare terminals into persistent tmux;
    # execute upstream in-pane (or foreground if bypassed) with agents.db ledger tracking.
    return run_foreground(upstream_bin, raw_args)


if __name__ == "__main__":
    sys.exit(main())
