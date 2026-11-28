#!/usr/bin/env python3
"""
term_dispatch.py — Polymorphic Terminal Dispatcher for PiX OS.

Resolves the user's default terminal from the environment ($TERMINAL)
with robust fallbacks across standard Wayland/Linux terminal emulators,
translating working directory and title flags into terminal-native CLI invocations.
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

TERMINAL_CANDIDATES = [
    "alacritty",
    "kitty",
    "ghostty",
    "foot",
    "wezterm",
    "xterm",
]


def resolve_wayland_display() -> Optional[str]:
    """Auto-detect active Wayland display socket if WAYLAND_DISPLAY is not explicitly exported."""
    cand = os.environ.get("WAYLAND_DISPLAY")
    if cand:
        return cand
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    p = Path(runtime_dir)
    if p.exists():
        for s in sorted(p.glob("wayland-[0-9]*"), key=lambda x: x.name):
            if s.is_socket() and not s.name.endswith(".lock"):
                return s.name
    return "wayland-1"


def resolve_default_terminal() -> Tuple[str, str]:
    """Resolve the default terminal binary and its family identifier.

    Returns:
        (binary_path, terminal_family) e.g. ("/usr/bin/alacritty", "alacritty").
    """
    env_term = os.environ.get("TERMINAL", "").strip()
    if env_term:
        term_bin = shutil.which(env_term)
        if term_bin:
            family = Path(term_bin).name.lower()
            return term_bin, family

    for cand in TERMINAL_CANDIDATES:
        cand_bin = shutil.which(cand)
        if cand_bin:
            return cand_bin, cand

    return "/usr/bin/sh", "sh"


def build_terminal_command(
    cwd: Path,
    title: Optional[str] = None,
    cmd: Optional[List[str]] = None,
    term_override: Optional[str] = None,
) -> List[str]:
    """Construct terminal command line with native working directory and title flags."""
    if term_override:
        term_bin = shutil.which(term_override) or term_override
        family = Path(term_bin).name.lower()
    else:
        term_bin, family = resolve_default_terminal()

    abs_cwd = str(Path(cwd).resolve())

    if family == "alacritty":
        args = [term_bin, "--working-directory", abs_cwd]
        if title:
            args.extend(["--title", title])
        if cmd:
            args.extend(["-e"] + cmd)
        return args

    elif family == "kitty":
        args = [term_bin, "-d", abs_cwd]
        if title:
            args.extend(["--title", title])
        if cmd:
            args.extend(cmd)
        return args

    elif family == "ghostty":
        args = [term_bin, f"--working-directory={abs_cwd}"]
        if title:
            args.extend([f"--title={title}"])
        if cmd:
            args.extend(["-e"] + cmd)
        return args

    elif family == "foot":
        args = [term_bin, "-D", abs_cwd]
        if title:
            args.extend(["-T", title])
        if cmd:
            args.extend(cmd)
        return args

    elif family == "wezterm":
        args = [term_bin, "start", "--cwd", abs_cwd]
        if title:
            args.extend(["--", "sh", "-c", f"printf '\\033]0;%s\\007' '{title}'; exec bash"])
        elif cmd:
            args.extend(["--"] + cmd)
        return args

    elif family == "xterm":
        args = [term_bin]
        if title:
            args.extend(["-title", title])
        if cmd:
            args.extend(["-e"] + cmd)
        return args

    else:
        # Fallback generic invocation
        if cmd:
            cmd_str = " ".join(cmd)
            return [term_bin, "-c", f'cd "{abs_cwd}" && exec {cmd_str}']
        return [term_bin, "-c", f'cd "{abs_cwd}" && exec "${{SHELL:-bash}}"']


def tmux_session_exists(session: str) -> bool:
    """True when the named tmux session exists on the default server."""
    try:
        proc = subprocess.run(
            ["tmux", "has-session", "-t",
             sanitize_tmux_session(session)],
            capture_output=True, timeout=5, check=False)
        return proc.returncode == 0
    except Exception:
        return False


def sanitize_tmux_session(session: str) -> str:
    """Tmux-safe session name (slash-free; tmux maps or rejects '/')."""
    clean = "".join(c for c in session if c.isalnum() or c in ("-", "_"))
    if not clean:
        raise ValueError(f"Invalid tmux session name: '{session}'")
    return clean


def work_harness_session(slug: str) -> str:
    """Canonical harness session name for a worktree slug.

    Slash-free by construction (`pix-wt-<slug>`); sanitized again
    so odd slugs can never break tmux.
    """
    return sanitize_tmux_session(f"pix-wt-{slug}")


def build_tmux_command(
    session: str,
    cwd: Path,
    cmd: Optional[List[str]] = None,
) -> List[str]:
    """Construct a detached tmux new-session command rooted at cwd.

    The session name is sanitized slash-free; the working directory
    is passed via -c so the harness starts in the worktree.
    """
    args = ["tmux", "new-session", "-d", "-s",
            sanitize_tmux_session(session),
            "-c", str(Path(cwd).resolve())]
    if cmd:
        args.append(" ".join(cmd))
    return args


def tmux_kill_session(session: str) -> subprocess.CompletedProcess:
    """Kill the named tmux session (idempotent: missing is rc 0-ish).

    Never raises; callers check returncode.
    """
    return subprocess.run(
        ["tmux", "kill-session", "-t", sanitize_tmux_session(session)],
        capture_output=True, text=True, timeout=10, check=False)


def launch_tmux(
    session: str,
    cwd: Path,
    cmd: Optional[List[str]] = None,
) -> subprocess.CompletedProcess:
    """Create a detached tmux session rooted at cwd (never raises).

    Returns the completed new-session process; callers check
    returncode/stderr. Raises ValueError on a bad session name.
    """
    args = build_tmux_command(session, cwd, cmd)
    return subprocess.run(args, capture_output=True, text=True, timeout=30)


def launch_terminal(
    cwd: Path,
    title: Optional[str] = None,
    cmd: Optional[List[str]] = None,
    term_override: Optional[str] = None,
    detached: bool = True,
) -> subprocess.Popen:
    """Launch the resolved terminal inside the target directory."""
    target_path = Path(cwd).resolve()
    if not target_path.exists():
        raise FileNotFoundError(f"Target directory does not exist: {target_path}")

    args = build_terminal_command(
        cwd=target_path,
        title=title,
        cmd=cmd,
        term_override=term_override,
    )

    env = os.environ.copy()
    env["PWD"] = str(target_path)
    if not env.get("WAYLAND_DISPLAY"):
        env["WAYLAND_DISPLAY"] = resolve_wayland_display()
    if not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"

    kwargs = {
        "cwd": str(target_path),
        "env": env,
    }

    if detached:
        kwargs["start_new_session"] = True
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
        kwargs["stdin"] = subprocess.DEVNULL

    return subprocess.Popen(args, **kwargs)
