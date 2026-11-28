#!/usr/bin/env python3
"""
zero_bloat_runner.py - Lightweight "0-Socket" Tmux Runner for Agent Harnesses (WO-MACOS-DEV-001).

Solves the macOS / container ptrace dilemma:
  1. Spawns harness inside a clean tmux session on socket `0` (~/.config/tmux/sockets/0).
  2. Disables status bars (`status off`) and pane borders (`pane-border-status off`) so the terminal
     remains 100% bloat-free and indistinguishable from a bare terminal.
  3. Enables `destroy-unattached on` so closing the terminal window closes the session naturally.
  4. Enables instant promotion/adoption into managed agent sockets (auto-cue, safety shields,
     background persistence) without requiring `reptyr` (which is broken on macOS/SIP).
"""

import os
import sys
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any

# Ensure in-tree cli/src is on sys.path
_SRC_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)


def get_tmux_bin() -> Optional[str]:
    """Resolve usable tmux executable."""
    # Check system locations first to bypass broken home shims
    for cand in ["/usr/bin/tmux", "/usr/local/bin/tmux", "/opt/homebrew/bin/tmux"]:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("tmux")


def get_zero_socket_path() -> str:
    """Return path to dedicated 0-socket for bloat-free sessions."""
    sock_dir = os.path.expanduser("~/.config/tmux/sockets")
    os.makedirs(sock_dir, exist_ok=True)
    return os.path.join(sock_dir, "0")


def resolve_harness_socket(harness_name: str, socket_name: Optional[str] = None) -> Tuple[str, str]:
    """Resolve (socket_name, socket_path) using canonical HARNESS_SOCKETS."""
    if socket_name:
        sname = socket_name.strip()
    else:
        try:
            from common.tmux_sockets import dedicated_socket_for
            sname = dedicated_socket_for(harness_name)
        except Exception:
            sname = (harness_name or "agy").strip().lower()
    sock_dir = os.path.expanduser("~/.config/tmux/sockets")
    os.makedirs(sock_dir, exist_ok=True)
    return sname, os.path.join(sock_dir, sname)


def is_in_zero_socket() -> bool:
    """Check if current environment is running inside the 0-socket."""
    tmux_env = os.environ.get("TMUX", "")
    return "/sockets/0," in tmux_env or tmux_env.endswith("/sockets/0")


def run_harness_zero_bloat(
    harness_name: str,
    argv: List[str],
    env: Optional[Dict[str, str]] = None,
    session_prefix: Optional[str] = None,
    allow_reconnect: bool = True,
    socket_name: Optional[str] = None,
    destroy_unattached: bool = False,
    provider: Optional[str] = None,
    headless_flags: Optional[List[str]] = None,
    conversation_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    launch_spec: Optional[str] = None,
    origin_cli: Optional[str] = None,
    origin_id: Optional[str] = None,
    run_id_override: Optional[str] = None,
    detach: bool = False,
) -> int:
    """
    Run an agent harness inside a clean dedicated-socket tmux session.
    If stdin/stdout is not a TTY (unless detach=True), already in tmux, or headless/naked, executes directly.
    """
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    tmux_bin = get_tmux_bin()
    in_tmux = bool(os.environ.get("TMUX"))
    is_detach = bool(detach or os.environ.get("PIX_DETACH") == "1")
    is_naked = bool(os.environ.get("PIXOS_NO_TMUX")) or ("--naked" in argv)
    _headless = set(headless_flags or ["-p", "--prompt", "-h", "--help", "-v", "--version", "--list-sessions"])
    is_headless = any(a in _headless or a.startswith("--prompt=") for a in argv[1:])

    # Clean argv of internal flags
    clean_argv = [a for a in argv if a != "--naked"]

    # Non-TTY (when not detaching), already inside tmux (when not detaching), headless, or naked requested: run directly
    if not tmux_bin or is_naked or is_headless or (not is_detach and (not is_tty or in_tmux)):
        return run_direct_foreground(
            harness_name,
            clean_argv,
            env=env,
            provider=provider,
            conversation_id=conversation_id,
            profile_id=profile_id,
            launch_spec=launch_spec,
            origin_cli=origin_cli,
            origin_id=origin_id,
            run_id_override=run_id_override,
        )

    sname, sock = resolve_harness_socket(harness_name, socket_name=socket_name)
    workspace = os.path.basename(os.getcwd()) or "root"
    prefix = session_prefix or harness_name
    session_name = f"{prefix}:{workspace}"

    # Check if session already exists
    has_session = False
    if allow_reconnect:
        try:
            check = subprocess.run([tmux_bin, "-S", sock, "has-session", "-t", session_name],
                                   capture_output=True)
            has_session = (check.returncode == 0)
        except Exception:
            pass

    run_env = os.environ.copy()
    if env:
        run_env.update(env)

    account = run_env.get("PIX_RUN_ACCOUNT") or run_env.get("PIX_ACCOUNT") or "work"
    resolved_provider = provider or run_env.get("PIX_RUN_PROVIDER") or ("anthropic" if harness_name == "claude" else harness_name)
    conv_id = conversation_id or run_env.get("PIX_RUN_CONVERSATION") or ""
    prof_id = profile_id or run_env.get("PIXOS_PROFILE") or ""
    run_env.setdefault("PIX_RUN_BIN", harness_name)
    run_env.setdefault("PIX_RUN_ACCOUNT", account)
    run_env.setdefault("PIX_RUN_PROVIDER", resolved_provider)
    if conv_id:
        run_env.setdefault("PIX_RUN_CONVERSATION", conv_id)
    if prof_id:
        run_env.setdefault("PIXOS_PROFILE", prof_id)

    if not has_session:
        # Build command that runs inside tmux
        import shlex
        cmd_str = shlex.join(clean_argv)

        # 1. Create detached session with PIX_RUN_* metadata
        create_cmd = [
            tmux_bin, "-S", sock, "new-session", "-d", "-s", session_name,
            "-c", os.getcwd(),
            "-e", f"PIX_RUN_BIN={harness_name}",
            "-e", f"PIX_RUN_ACCOUNT={account}",
            "-e", f"PIX_RUN_PROVIDER={resolved_provider}",
        ]
        if conv_id:
            create_cmd += ["-e", f"PIX_RUN_CONVERSATION={conv_id}"]
        if prof_id:
            create_cmd += ["-e", f"PIXOS_PROFILE={prof_id}"]
        create_cmd.append(cmd_str)
        create_res = subprocess.run(create_cmd, env=run_env)

        if create_res.returncode != 0:
            return run_direct_foreground(
                harness_name,
                clean_argv,
                env=env,
                provider=resolved_provider,
                conversation_id=conv_id,
                profile_id=prof_id,
                launch_spec=launch_spec,
                origin_cli=origin_cli,
                origin_id=origin_id,
                run_id_override=run_id_override,
            )

        # 2. Configure zero-bloat aesthetics (NO status bar, NO borders)
        subprocess.run([tmux_bin, "-S", sock, "set-option", "-t", session_name, "status", "off"], capture_output=True)
        subprocess.run([tmux_bin, "-S", sock, "set-option", "-t", session_name, "pane-border-status", "off"], capture_output=True)
        effective_destroy = False if is_detach else destroy_unattached
        subprocess.run(
            [tmux_bin, "-S", sock, "set-option", "-t", session_name, "destroy-unattached", "on" if effective_destroy else "off"],
            capture_output=True,
        )

    # 3. Record in agents.db run ledger under dedicated socket
    pid = os.getpid()
    run_id = run_id_override or run_env.get("PIXOS_LAUNCH_ID") or f"{harness_name}-{pid}-{int(time.time())}"
    try:
        from common.run_ledger import record_spawn, record_stop
        record_spawn(
            run_id=run_id,
            session=session_name,
            socket=sname,
            harness=harness_name,
            account=account,
            provider=resolved_provider,
            conversation=conv_id,
            task_id=origin_id if origin_cli == "tasks" else None,
            loop_mode="auto" if is_detach else "manual",
            host="local",
            profile_id=prof_id,
            launch_spec=launch_spec or "",
            origin_cli=origin_cli or "",
            origin_id=origin_id or "",
        )
    except Exception:
        record_stop = None

    if is_detach:
        return 0

    # 4. Attach client
    try:
        ret = subprocess.run([tmux_bin, "-S", sock, "attach-session", "-t", session_name]).returncode
    except KeyboardInterrupt:
        ret = 130
    finally:
        if record_stop:
            try:
                record_stop(run_id, exit_status="completed" if ret == 0 else "failed")
            except Exception:
                pass

    return ret


def run_direct_foreground(
    harness_name: str,
    argv: List[str],
    env: Optional[Dict[str, str]] = None,
    provider: Optional[str] = None,
    conversation_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    launch_spec: Optional[str] = None,
    origin_cli: Optional[str] = None,
    origin_id: Optional[str] = None,
    run_id_override: Optional[str] = None,
) -> int:
    """Run command directly in the current terminal foreground with ledger tracking."""
    pid = os.getpid()
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    run_id = run_id_override or run_env.get("PIXOS_LAUNCH_ID") or f"{harness_name}-{pid}-{int(time.time())}"
    account = run_env.get("PIX_RUN_ACCOUNT") or run_env.get("PIX_ACCOUNT") or "work"
    resolved_provider = provider or run_env.get("PIX_RUN_PROVIDER") or ("anthropic" if harness_name == "claude" else harness_name)
    conv_id = conversation_id or run_env.get("PIX_RUN_CONVERSATION") or ""
    prof_id = profile_id or run_env.get("PIXOS_PROFILE") or ""

    try:
        from common.run_ledger import record_spawn, record_stop
        record_spawn(
            run_id=run_id,
            session=f"{harness_name}-proc-{pid}",
            socket="raw",
            harness=harness_name,
            account=account,
            provider=resolved_provider,
            conversation=conv_id,
            task_id=origin_id if origin_cli == "tasks" else None,
            loop_mode="manual",
            host="local",
            profile_id=prof_id,
            launch_spec=launch_spec or "",
            origin_cli=origin_cli or "",
            origin_id=origin_id or "",
        )
    except Exception:
        record_stop = None

    ret = 1
    try:
        proc = subprocess.run(argv, env=run_env)
        ret = proc.returncode
    except KeyboardInterrupt:
        ret = 130
    except Exception as e:
        print(f"\033[1;31mError executing {harness_name}: {e}\033[0m", file=sys.stderr)
    finally:
        if record_stop:
            try:
                record_stop(run_id, exit_status="completed" if ret == 0 else "failed")
            except Exception:
                pass

    return ret


def promote_session_from_zero_bloat(
    session_name: str,
    target_socket: str = "default",
    enable_status: bool = True
) -> bool:
    """
    Promote a session running on 0-socket into a permanent managed agent session.
    Disables destroy-unattached, enables the status bar, and prevents window-close termination.
    """
    tmux_bin = get_tmux_bin()
    if not tmux_bin:
        return False

    zero_sock = get_zero_socket_path()

    # 1. Disable destroy-unattached
    res1 = subprocess.run([
        tmux_bin, "-S", zero_sock, "set-option", "-t", session_name, "destroy-unattached", "off"
    ], capture_output=True)
    if res1.returncode != 0:
        return False

    # 2. Turn on status bar if requested
    if enable_status:
        subprocess.run([tmux_bin, "-S", zero_sock, "set-option", "-t", session_name, "status", "2"], capture_output=True)
        subprocess.run([tmux_bin, "-S", zero_sock, "set-option", "-t", session_name, "pane-border-status", "bottom"], capture_output=True)

    return True
