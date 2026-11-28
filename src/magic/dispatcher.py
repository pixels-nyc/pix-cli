#!/usr/bin/env python3
"""Unified Modal Dispatcher for PiX OS Agent Cascade.

Fuzzel Prompt -> Hybrid Cascade -> Foot Preview & Editor -> Headless Tmux Spawn.
Centralizes desktop (Super+Shift+Space) and terminal (Ctrl+G) prompt dispatching.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SRC_ROOT = str(Path(__file__).resolve().parent.parent)
_MAGIC_DIR = str(Path(__file__).resolve().parent)
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)
if _MAGIC_DIR not in sys.path:
    sys.path.append(_MAGIC_DIR)

try:
    from magic.system_one import route_hybrid_cascade
    from magic.magic import get_git_context, get_workspace_test_cmd
except ImportError:
    from system_one import route_hybrid_cascade
    from magic import get_git_context, get_workspace_test_cmd

# ANSI Colors
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"
RESET = "\033[0m"

TMUX_SOCKET_DIR = Path(os.path.expanduser("~/.config/tmux/sockets"))


def _ledger_db_path() -> Path:
    try:
        _src = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..")
        if _src not in sys.path:
            sys.path.insert(0, _src)
        from common.run_ledger import ledger_path
        return ledger_path()
    except Exception:
        return Path(os.path.expanduser("~/.config/tmux/agents.db"))


AGENTS_DB_PATH = _ledger_db_path()


def prompt_via_fuzzel(prompt_placeholder: str = "AI Goal or Work Order:") -> Optional[str]:
    """Capture raw user prompt via fuzzel dmenu input box."""
    fuzzel_bin = shutil.which("fuzzel") or shutil.which("wofi")
    if not fuzzel_bin:
        return None
    cmd = [fuzzel_bin, "--dmenu", "-p", f"{prompt_placeholder} ", "--lines=0", "--width=60"]
    try:
        proc = subprocess.run(cmd, input="", capture_output=True, text=True, timeout=60)
        line = (proc.stdout or "").strip()
        return line if line else None
    except Exception:
        return None


def spawn_tmux_worker(
    harness: str,
    prompt: str,
    workspace: Optional[str] = None,
    role: str = "developer",
) -> Dict[str, Any]:
    """Launch background agent on dedicated harness socket in ~/.config/tmux/sockets/."""
    harness = (harness or "muse").lower().strip()
    target_cwd = workspace or os.getcwd()
    if not os.path.exists(target_cwd):
        target_cwd = os.path.expanduser("~")

    worker_id = f"worker-{uuid.uuid4().hex[:6]}"
    session_name = f"{harness}-{worker_id}"
    socket_path = TMUX_SOCKET_DIR / harness
    os.makedirs(TMUX_SOCKET_DIR, exist_ok=True)

    # Prepare command
    escaped_prompt = prompt.replace("'", "'\\''")
    if harness == "agy":
        agy_path = shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
        agent_cmd = f"\"{agy_path}\" --conversation '{worker_id}' --prompt '{escaped_prompt}'"
    elif harness == "muse":
        # Launch muse in autonomous mode with workspace trust and prompt supplied directly
        muse_path = shutil.which("muse") or os.path.expanduser("~/.local/bin/muse")
        if escaped_prompt:
            agent_cmd = f"\"{muse_path}\" --trust-workspace --yolo '{escaped_prompt}'"
        else:
            agent_cmd = f"\"{muse_path}\" --trust-workspace --yolo"
    else:
        harness_bin = shutil.which(harness) or harness
        agent_cmd = f"\"{harness_bin}\""

    sock_args = ["-S", str(socket_path)]
    new_sess_cmd = [
        "tmux"
    ] + sock_args + [
        "new-session", "-d",
        "-c", target_cwd,
        "-s", session_name,
        "-n", f"{harness}-main",
        agent_cmd
    ]

    try:
        subprocess.run(new_sess_cmd, check=True)
    except subprocess.CalledProcessError as e:
        return {"success": False, "error": f"tmux new-session failed: {e}"}

    # For muse and agy, prompt is now directly supplied via CLI flags/positional args.
    # Legacy fallback only for harnesses that require PTY paste:
    if harness not in ("muse", "agy") and prompt:
        time.sleep(0.3)
        try:
            buf_name = f"prompt-{worker_id}"
            subprocess.run(["tmux"] + sock_args + ["set-buffer", "-b", buf_name, prompt + "\n"], check=False)
            subprocess.run(["tmux"] + sock_args + ["paste-buffer", "-b", buf_name, "-t", f"{session_name}:"], check=False)
        except Exception:
            pass

    # Register in agents.db
    try:
        os.makedirs(AGENTS_DB_PATH.parent, exist_ok=True)
        conn = sqlite3.connect(str(AGENTS_DB_PATH))
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO agents 
                (id, name, role, status, loop_mode, session_name, socket_name, host, updated_at)
                VALUES (?, ?, ?, 'running', 'full_auto', ?, ?, 'local', CURRENT_TIMESTAMP)""",
                (worker_id, session_name, role, session_name, harness)
            )
        conn.close()
    except Exception:
        pass

    # Desktop notification with 1-click Attach in Foot
    _dispatch_attach_notification(session_name, str(socket_path), prompt[:80], harness)

    return {
        "success": True,
        "worker_id": worker_id,
        "session_name": session_name,
        "socket": str(socket_path),
        "harness": harness,
        "cwd": target_cwd,
    }


def _dispatch_attach_notification(session: str, sock: str, title: str, harness: str):
    """Emit an actionable notification allowing operator to attach immediately in Foot.

    Spawns pixos-notify-action.py detached so it owns the notify-send -w
    wait: the dispatching CLI exits right after spawning, which would kill
    an inline/daemon-thread wait and leave the Attach button dead.
    """
    import json as _json
    import sys as _sys

    if not shutil.which("notify-send"):
        return
    try:
        here = Path(__file__).resolve()
        pixos_root = None
        for parent in [here] + list(here.parents):
            if (parent / "pixos.toml").is_file():
                pixos_root = parent
                break
        if pixos_root is None:
            pixos_root = Path(os.environ.get("PIXOS_ROOT") or os.path.expanduser("~/pixos"))
        dispatcher_script = str(pixos_root / "system" / "configuration" / "scripts" / "pixos-notify-action.py")
        if not os.path.isfile(dispatcher_script):
            return
        import shlex as _shlex
        pix_bin = shutil.which("pix") or "pix"
        inner = f"{pix_bin} attach {_shlex.quote(session)}"
        # The dispatcher daemon has no controlling terminal: wrap the
        # attach in a terminal emulator (Foot first), else `pix attach`
        # refuses with "without a terminal".
        attach_cmd = inner
        for _term in ("foot", "kitty", "alacritty", "ghostty", "wezterm",
                      "gnome-terminal", "konsole", "xterm"):
            _bin = shutil.which(_term)
            if _bin:
                attach_cmd = f"{_bin} -T {_shlex.quote(f'Agent Monitor: {session}')} {inner}" if _term == "foot" else f"{_bin} -e {inner}"
                break
        actions_data = {"attach": {"label": "Attach in Foot", "cmd": attach_cmd}}
        subprocess.Popen(
            [_sys.executable, dispatcher_script,
             "--summary", f"Agent Dispatched: {session} ({harness})",
             "--body", f"{title}\nSocket: {sock}",
             "--app-name", "PiX OS Agent Dispatcher",
             "--urgency", "critical",
             "--timeout", "120",
             "--actions-json", _json.dumps(actions_data)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def interactive_terminal_preview(request: str, cascade_data: Dict[str, Any], workspace: Optional[str] = None) -> Tuple[str, str, str]:
    """
    Renders an interactive confirmation TUI in Foot or active terminal.
    Returns (action, chosen_harness, prompt).
    action in ('execute', 'cancel', 'direct_answer').
    """
    harness = cascade_data.get("harness") or "muse"
    action_type = cascade_data.get("action_type") or "execution"
    status = cascade_data.get("status") or "synthesized"
    prompt = cascade_data.get("prompt") or ""
    direct_ans = cascade_data.get("response") or ""

    if status == "direct_answer":
        print(f"\n{BOLD}{GREEN}[DIRECT ANSWER]{RESET} {DIM}(Inquiry Resolution){RESET}\n")
        print(direct_ans)
        print(f"\n{DIM}Press Enter or Esc to dismiss...{RESET}")
        try:
            input()
        except (KeyboardInterrupt, EOFError):
            pass
        return "direct_answer", harness, prompt

    # Clear screen for preview
    os.system("clear")
    print(f"{BOLD}{CYAN}══════════════════════════════════════════════════════════════════════════{RESET}")
    print(f"{BOLD}  PiX OS Unified Cascade Dispatcher{RESET}  {DIM}•  Harness: {BOLD}{YELLOW}{harness.upper()}{RESET}  {DIM}•  Action: {action_type}{RESET}")
    print(f"{BOLD}{CYAN}══════════════════════════════════════════════════════════════════════════{RESET}\n")
    print(f"{BOLD}User Intent:{RESET} {request}\n")
    print(f"{BOLD}Generated Work Order / Directive:{RESET}")
    print(f"{DIM}──────────────────────────────────────────────────────────────────────────{RESET}")
    print(prompt)
    print(f"{DIM}──────────────────────────────────────────────────────────────────────────{RESET}\n")
    print(f"{BOLD}Actions:{RESET}")
    print(f"  {GREEN}[1] Execute with {harness.upper()}{RESET} (Enter)")
    print(f"  {CYAN}[2] Switch Harness (Tab){RESET} -> Toggle muse <-> agy")
    print(f"  {YELLOW}[3] Edit in $EDITOR (w){RESET}")
    print(f"  {RED}[4] Cancel (q / Esc){RESET}\n")

    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        while True:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            # Enter or 1
            if ch in ("\r", "\n", "1", "e"):
                return "execute", harness, prompt
            # Tab or 2
            elif ch in ("\t", "2", "t"):
                harness = "agy" if harness == "muse" else "muse"
                # Re-synthesize or re-route for swapped harness
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
                new_cascade = route_hybrid_cascade(request, harness=harness, workspace=workspace)
                return interactive_terminal_preview(request, new_cascade, workspace=workspace)
            # w or 3 (Edit in editor)
            elif ch in ("w", "W", "3"):
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
                editor = os.environ.get("EDITOR") or "nvim" if shutil.which("nvim") else "micro"
                with tempfile.NamedTemporaryFile("w+", suffix=".md", delete=False) as f:
                    f.write(prompt)
                    draft_path = f.name
                subprocess.run([editor, draft_path])
                with open(draft_path, "r", encoding="utf-8") as f:
                    prompt = f.read()
                try:
                    os.unlink(draft_path)
                except Exception:
                    pass
                return "execute", harness, prompt
            # q, Esc, or 4
            elif ch in ("q", "Q", "\x1b", "4"):
                return "cancel", harness, prompt
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def dispatch_workflow(
    raw_prompt: Optional[str] = None,
    harness: str = "auto",
    workspace: Optional[str] = None,
) -> None:
    """Main execution flow: prompt -> cascade -> foot preview -> tmux spawn."""
    target_workspace = workspace or os.getcwd()

    # Step 1: Prompt capture if not provided
    prompt_text = raw_prompt
    if not prompt_text:
        prompt_text = prompt_via_fuzzel("AI Goal or Work Order:")
    if not prompt_text:
        return

    # Step 2: Hybrid Cascade
    cascade_res = route_hybrid_cascade(
        request=prompt_text,
        harness=harness,
        workspace=target_workspace
    )

    if cascade_res.get("status") == "quarantined":
        subprocess.run([
            "notify-send", "-u", "critical",
            "-a", "PiX OS Security Gating",
            "⛔ Request Quarantined",
            cascade_res.get("reason", "Destructive operations detected")
        ])
        return

    # Step 3: Interactive Confirmation (spawns Foot if not currently in a TTY)
    if not sys.stdin.isatty():
        # Spawn floating foot window to host the review TUI
        foot_bin = shutil.which("foot") or "kitty"
        with tempfile.NamedTemporaryFile("w+", suffix=".json", delete=False) as f:
            json.dump({
                "request": prompt_text,
                "cascade": cascade_res,
                "workspace": target_workspace
            }, f)
            payload_file = f.name

        cmd = [
            foot_bin,
            "-a", "floating-window",
            "-T", "PiX OS Agent Dispatcher",
            "python3", __file__, "--internal-preview", payload_file
        ]
        subprocess.run(cmd)
        try:
            os.unlink(payload_file)
        except Exception:
            pass
        return

    # Step 4: TTY Preview execution
    action, chosen_harness, final_prompt = interactive_terminal_preview(prompt_text, cascade_res, workspace=target_workspace)
    if action == "execute":
        res = spawn_tmux_worker(chosen_harness, final_prompt, workspace=target_workspace)
        if res.get("success"):
            print(f"\n{BOLD}{GREEN}✓ Agent run dispatched successfully!{RESET}")
            print(f"  Session: {CYAN}{res['session_name']}{RESET}")
            print(f"  Socket:  {DIM}{res['socket']}{RESET}\n")
        else:
            print(f"\n{BOLD}{RED}Error dispatching agent:{RESET} {res.get('error')}\n")


def main():
    if "--internal-preview" in sys.argv:
        idx = sys.argv.index("--internal-preview")
        payload_file = sys.argv[idx + 1]
        with open(payload_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        action, chosen_harness, final_prompt = interactive_terminal_preview(
            data["request"], data["cascade"], workspace=data["workspace"]
        )
        if action == "execute":
            spawn_tmux_worker(chosen_harness, final_prompt, workspace=data["workspace"])
        return

    req = " ".join([a for a in sys.argv[1:] if not a.startswith("--")])
    harness = "auto"
    for arg in sys.argv[1:]:
        if arg.startswith("--harness="):
            harness = arg.split("=", 1)[1]
    dispatch_workflow(raw_prompt=req if req else None, harness=harness)


if __name__ == "__main__":
    main()
