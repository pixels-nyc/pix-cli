#!/usr/bin/env python3
"""
PiX OS Deadopt Pop-Out Engine (Workstream XXXV Pillar 2).

Pops running processes out of tmux panes into standalone floating Wayland
terminal windows (foot, ghostty, kitty, alacritty) with reptyr (-T vs -s)
TTY hijacking and persistent state tracking in ~/.cache/pixos/runtimes/.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

RUNTIMES_CACHE_DIR = Path.home() / ".cache" / "pixos" / "runtimes"

PREFERRED_TERMINALS = ["foot", "ghostty", "kitty", "alacritty", "wezterm", "xterm"]

#: comm basenames that own a GUI/PTY terminal window (for emulator
#: attribution: walking up from a PTS process, the first ancestor whose
#: comm is in this map names the emulator in Trix preview/rows).
TERMINAL_EMULATOR_COMMS = {
    # Wayland natives (deadopt targets)
    "foot": "foot",
    "footclient": "foot",
    "ghostty": "ghostty",
    "kitty": "kitty",
    "alacritty": "alacritty",
    "wezterm": "wezterm",
    "wezterm-gui": "wezterm",
    # X11 / classic
    "xterm": "xterm",
    "uxterm": "xterm",
    "gnome-terminal": "gnome-terminal",
    "gnome-terminal-": "gnome-terminal",
    "konsole": "konsole",
    "xfce4-terminal": "xfce4-terminal",
    "lxterminal": "lxterminal",
    "mate-terminal": "mate-terminal",
    "tilix": "tilix",
    "terminator": "terminator",
    "urxvt": "urxvt",
    "rxvt-unicode": "urxvt",
    "st": "st",
    "sakura": "sakura",
    "qterminal": "qterminal",
    # GPU / modern
    "rio": "rio",
    "blackbox": "black box",
    "ptyxis": "ptyxis",
    "contour": "contour",
    "tabby": "tabby",
    "hyper": "hyper",
    "warp-terminal": "warp",
    "wave": "wave",
    # Multiplexers / IDE-integrated
    "tmux": "tmux",
    "tmux: server": "tmux",
    "tmux: client": "tmux",
    "screen": "screen",
    "zellij": "zellij",
    # Editors / IDEs embedding a PTY
    "code": "vscode",
    "cursor": "cursor",
    "nvim": "neovim-embed",
    "emacs": "emacs",
}


def _proc_comm(pid: int) -> str:
    try:
        return (Path(f"/proc/{pid}/comm").read_text(
            encoding="utf-8", errors="replace").strip())
    except Exception:
        return ""


def _proc_ppid(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(
            ")", 1)[1].split()[2])
    except Exception:
        return 0


def resolve_owner_terminal(pid: int, max_depth: int = 12,
                           _snap: Any = None) -> str:
    """Name the terminal emulator owning ``pid``'s PTY ("" when unknown).

    Walks up the ancestry chain; the first ancestor whose comm is a
    known emulator wins. Bounded and exception-free for render paths.

    ``_snap`` (a :class:`ProcSnapshot`) serves the walk from cached
    ppid/comm data with zero I/O; live callers leave it None.
    """
    seen = set()
    curr = pid
    for _ in range(max_depth):
        if curr <= 1 or curr in seen:
            break
        seen.add(curr)
        if _snap is not None:
            comm = _snap.comm.get(curr, "")
        else:
            comm = _proc_comm(curr)
        if comm in TERMINAL_EMULATOR_COMMS:
            return TERMINAL_EMULATOR_COMMS[comm]
        if _snap is not None:
            nxt = _snap.ppid.get(curr, 0)
        else:
            nxt = _proc_ppid(curr)
        if not nxt or nxt == curr:
            break
        curr = nxt
    return ""


def ensure_runtimes_cache_dir() -> Path:
    """Ensure ~/.cache/pixos/runtimes exists."""
    RUNTIMES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return RUNTIMES_CACHE_DIR


def detect_terminal_emulator(preferred: Optional[str] = None) -> Optional[str]:
    """Detect available terminal emulator prioritizing preferred, $TERMINAL, and Wayland natives."""
    if preferred and shutil.which(preferred):
        return shutil.which(preferred)

    env_term = os.environ.get("TERMINAL")
    if env_term and shutil.which(env_term):
        return shutil.which(env_term)

    for term in PREFERRED_TERMINALS:
        found = shutil.which(term)
        if found:
            return found

    return None


def select_steal_flag(tree: Dict[str, Any]) -> str:
    """Select the reptyr flag for popping a tmux-resident target out.

    Always ``-s``. Proven live across bare bash, leaf children, and
    fullscreen TUIs: the leaf is stolen onto reptyr's proxy pty and
    stays interactive, surviving source-pane teardown. ``-T`` is
    excluded: it attaches to the terminal *emulator* (here, the tmux
    server itself) scanning its fds for a pty master — hostile and
    useless for steal-out (verified: returns 0, moves nothing).
    """
    _ = tree
    return "-s"


def _proc_fd0(pid: int) -> str:
    """Readlink /proc/<pid>/fd/0; empty string when unreadable/dead."""
    try:
        return os.readlink(f"/proc/{pid}/fd/0")
    except OSError:
        return ""


def verify_steal(target_pid: int, src_fd0: str, timeout: float = 8.0) -> Tuple[bool, str]:
    """Poll until the target's fd0 moves off the source pane's pty.

    Ground truth for the handoff: after a successful steal the target
    lives on reptyr's proxy pty. (TracerPid is NOT a signal — reptyr
    detaches once the steal completes and proxies from then on.)
    Returns (ok, detail).
    """
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not Path(f"/proc/{target_pid}").is_dir():
            return False, f"PID {target_pid} died during the steal"
        cur = _proc_fd0(target_pid)
        if cur and cur != src_fd0 and "(deleted)" not in cur:
            return True, f"fd0 {src_fd0 or '?'} -> {cur}"
        time.sleep(0.15)
    cur = _proc_fd0(target_pid)
    if "(deleted)" in cur:
        return False, f"target fd0 dangles at deleted pty {cur} (proxy died)"
    return False, f"target fd0 never left {src_fd0 or '?'} (still {cur or 'unreadable'})"


def build_deadopt_terminal_cmd(
    term_bin: str,
    pid: int,
    comm: str,
    reptyr_flag: str = "-s",
    rc_path: Optional[str] = None,
    pts_path: Optional[str] = None,
    out_path: Optional[str] = None,
) -> List[str]:
    """Construct terminal emulator invocation with floating Wayland window rules and reptyr execution."""
    title = f"[Deadopt] {comm} ({pid})"
    # NOTE: no `exec` on reptyr. Live finding: reptyr 0.10.0 hangs
    # pre-attach when it IS the session leader (exec'd as the
    # terminal's direct child); as a bash child it attaches fine.
    # After a successful steal, bash holds the window open without
    # touching the PTY (the stolen process owns the foreground) and
    # the window auto-closes when the stolen PID exits. On failure
    # the window stays open showing the error instead of
    # crash-vanishing with no next step.
    rc_path = rc_path or f"/tmp/pixos-deadopt-{pid}.rc"
    pts_path = pts_path or f"/tmp/pixos-deadopt-{pid}.pts"
    out_path = out_path or f"/tmp/pixos-deadopt-{pid}.out"
    inner_exec = (
        f"tty > {pts_path} 2>/dev/null; "
        f"reptyr {reptyr_flag} {pid} > {out_path} 2>&1 "
        f"&& {{ while kill -0 {pid} 2>/dev/null; do sleep 1; done; echo 0 > {rc_path}; }} "
        f"|| {{ echo $? > {rc_path}; echo '[deadopt] reptyr failed for PID {pid} — window kept open'; "
        f"tail -5 {out_path}; echo '[deadopt] press Enter to close'; read _; }}"
    )
    base_name = os.path.basename(term_bin).lower()

    if "foot" in base_name:
        return [
            term_bin,
            "--app-id=pixos-deadopt",
            f"--title={title}",
            "bash",
            "-c",
            inner_exec,
        ]
    elif "ghostty" in base_name:
        return [
            term_bin,
            "--class=pixos-deadopt",
            f"--title={title}",
            "-e",
            "bash",
            "-c",
            inner_exec,
        ]
    elif "kitty" in base_name:
        return [
            term_bin,
            "--class=pixos-deadopt",
            f"--title={title}",
            "bash",
            "-c",
            inner_exec,
        ]
    elif "alacritty" in base_name:
        return [
            term_bin,
            "--class=pixos-deadopt",
            f"--title={title}",
            "-e",
            "bash",
            "-c",
            inner_exec,
        ]
    elif "wezterm" in base_name:
        return [
            term_bin,
            "start",
            "--class",
            "pixos-deadopt",
            "bash",
            "-c",
            inner_exec,
        ]

    # Universal fallback
    return [term_bin, "-e", "bash", "-c", inner_exec]


def save_deadopt_metadata(metadata: Dict[str, Any]) -> Path:
    """Save deadopt runtime metadata to ~/.cache/pixos/runtimes/deadopt_<pid>.json.

    Stamps the live ``/proc`` start time so a recycled PID never
    inherits a stale checkpoint (see :func:`list_deadopt_metadata`).
    """
    cache_dir = ensure_runtimes_cache_dir()
    pid = metadata.get("pid", 0)
    try:
        from magic.mobility import proc_start_time
        metadata.setdefault("start_time", proc_start_time(int(pid)))
    except Exception:
        pass
    file_path = cache_dir / f"deadopt_{pid}.json"
    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)
    return file_path


def load_deadopt_metadata(pid: int) -> Optional[Dict[str, Any]]:
    """Retrieve deadopt runtime metadata if present."""
    cache_dir = ensure_runtimes_cache_dir()
    file_path = cache_dir / f"deadopt_{pid}.json"
    if not file_path.is_file():
        return None
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def clear_deadopt_metadata(pid: int) -> bool:
    """Remove deadopt runtime metadata."""
    cache_dir = ensure_runtimes_cache_dir()
    file_path = cache_dir / f"deadopt_{pid}.json"
    if file_path.exists():
        try:
            file_path.unlink()
            return True
        except Exception:
            return False
    return False


def list_deadopt_metadata() -> List[Dict[str, Any]]:
    """Return persisted deadopt checkpoints whose PID is still the same process.

    Besides ``/proc`` existence, the recorded ``start_time`` must match
    the live process start time, guarding against PID reuse: a recycled
    PID fails the match and its stale checkpoint is cleaned up.
    Checkpoints saved before the stamp existed (no ``start_time`` key)
    are accepted on existence alone for backward compatibility.
    """
    cache_dir = ensure_runtimes_cache_dir()
    results: List[Dict[str, Any]] = []
    for item in cache_dir.glob("deadopt_*.json"):
        try:
            with open(item, "r", encoding="utf-8") as f:
                data = json.load(f)
            pid = data.get("pid", 0)
            # Verify process is still alive
            if not (pid and os.path.exists(f"/proc/{pid}")):
                # Clean up stale file
                item.unlink(missing_ok=True)
                continue
            if "start_time" in data:
                try:
                    from magic.mobility import proc_start_time
                    live_start = proc_start_time(int(pid))
                except Exception:
                    live_start = 0
                if live_start and live_start != data.get("start_time"):
                    # PID recycled: drop the stale checkpoint.
                    item.unlink(missing_ok=True)
                    continue
            results.append(data)
        except Exception:
            pass
    return results


def _steal_failed(proc: Any, target_pid: int, rc_path: str,
                  out_path: str, detail: str) -> Dict[str, Any]:
    """Build the failure verdict for an unverified steal.

    Reads the spawn's rc/log side-channels for the real cause. A
    nonzero rc means reptyr itself failed: the window stays open (it
    shows the error + keeps a prompt). No rc means reptyr is stuck
    mid-steal: the terminal is killed so no dead window lingers.
    The source pane is never touched on any failure path.
    """
    rc = ""
    try:
        with open(rc_path) as fh:
            rc = fh.read().strip()
    except OSError:
        pass
    log_tail = ""
    try:
        with open(out_path) as fh:
            lines = [ln.strip() for ln in fh.readlines() if ln.strip()]
            log_tail = " | ".join(lines[-3:])
    except OSError:
        pass
    if rc and rc != "0":
        err = (f"reptyr exited {rc} for PID {target_pid}: {detail} "
               f"(window kept open; source pane untouched)")
        if log_tail:
            err += f" — reptyr said: {log_tail[:200]}"
        return {"success": False, "error": err}
    try:
        proc.kill()
    except Exception:
        pass
    err = (f"reptyr did not complete the steal of PID {target_pid} "
           f"within 10s: {detail} (stuck spawn killed; source pane untouched)")
    if log_tail:
        err += f" — reptyr said: {log_tail[:200]}"
    return {"success": False, "error": err}


def deadopt_process(
    target: Any,
    terminal: Optional[str] = None,
    close_source: bool = True,
) -> Dict[str, Any]:
    """Pop an active process out of a tmux pane into a floating terminal window."""
    s_sock = "default"
    s_pane = ""
    s_pid = 0

    if isinstance(target, dict):
        s_sock = target.get("socket", "default")
        s_pane = str(target.get("pane_id") or target.get("id") or "")
        s_pid = target.get("pid", 0)
    elif isinstance(target, int):
        s_pid = target
    elif isinstance(target, str):
        if target.isdigit():
            s_pid = int(target)
        else:
            s_pane = target

    # Resolve PID from tmux if missing
    if not s_pid and s_pane:
        try:
            from magic.mobility import get_pane_info
            info = get_pane_info(s_sock, s_pane)
            s_pid = info.get("pid", 0)
        except Exception:
            pass

    if not s_pid:
        return {"success": False, "error": f"Could not determine PID for target {target}"}

    # Inspect foreground process tree
    from magic.mobility import (
        check_ptrace_capability,
        resolve_foreground_tree,
    )

    tree = resolve_foreground_tree(s_pid)
    if not tree.get("alive", True):
        return {"success": False, "error": f"Source PID {s_pid} is no longer alive (stale target {target})"}
    target_pid = tree.get("target_pid", s_pid)
    comm = tree.get("comm", "app")
    cmdline = tree.get("cmdline") or comm
    cwd = tree.get("cwd") or str(Path.home())
    reptyr_flag = select_steal_flag(tree)

    ready, msg = check_ptrace_capability()
    if not ready:
        return {"success": False, "error": f"Ptrace capability check failed: {msg}"}

    term_bin = detect_terminal_emulator(terminal)
    if not term_bin:
        return {
            "success": False,
            "error": "No supported terminal emulator found (installed: foot, ghostty, kitty, alacritty, wezterm)",
        }

    # Side-channel files for the spawn's rc / pts / reptyr log.
    # Cleared first so a recycled PID never reads a stale verdict.
    rc_path = f"/tmp/pixos-deadopt-{target_pid}.rc"
    pts_path = f"/tmp/pixos-deadopt-{target_pid}.pts"
    out_path = f"/tmp/pixos-deadopt-{target_pid}.out"
    for _f in (rc_path, pts_path, out_path):
        try:
            os.unlink(_f)
        except OSError:
            pass
    src_fd0 = _proc_fd0(target_pid)

    # 1-3. Spawn the floating terminal with the target RUNNING.
    # Known finding (WO-MOBILITY-001 r6/r12/r13/r15, mirrored from
    # adopt): reptyr 0.10.0 cannot attach to a SIGSTOP-held target —
    # ptrace seize on a stopped task never completes, so the freeze
    # barrier is intentionally NOT used on the attach path.
    cmd = build_deadopt_terminal_cmd(
        term_bin, target_pid, comm, reptyr_flag=reptyr_flag,
        rc_path=rc_path, pts_path=pts_path, out_path=out_path)

    # 2. Build and launch floating terminal window
    try:
        proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        return {"success": False, "error": f"Failed to spawn terminal {term_bin}: {e}"}

    # 3. Verify the steal (target fd0 off the source pty) BEFORE
    # touching the source pane. Killing the pane first lets SIGHUP win
    # the race and the floating window comes up dead.
    ok, detail = verify_steal(target_pid, src_fd0, timeout=10.0)
    if not ok:
        return _steal_failed(proc, target_pid, rc_path, out_path, detail)

    # 3b. Poke the stolen runtime so fullscreen TUIs repaint on the
    # new pty geometry (mirrors adopt's post-steal restore).
    try:
        from magic.mobility import restore_terminal_geometry_and_mouse
        restore_terminal_geometry_and_mouse(target_pid, None,
                                            is_tui=bool(tree.get("is_tui")))
    except Exception:
        pass

    # 4. Save metadata checkpoint
    meta = {
        "pid": target_pid,
        "source_pid": s_pid,
        "source_pane": s_pane,
        "source_socket": s_sock,
        "comm": comm,
        "cmdline": cmdline,
        "cwd": cwd,
        "terminal": term_bin,
        "term_pid": proc.pid,
        "reptyr_flag": reptyr_flag,
        "steal_detail": detail,
        "timestamp": time.time(),
    }
    meta_path = save_deadopt_metadata(meta)

    # 5. Clean up source pane if requested
    if close_source and s_pane:
        try:
            from magic.mobility import tmux_cmd
            subprocess.run(tmux_cmd(s_sock) + ["kill-pane", "-t", s_pane], check=False)
        except Exception:
            pass

    return {
        "success": True,
        "pid": target_pid,
        "comm": comm,
        "terminal": term_bin,
        "term_pid": proc.pid,
        "metadata_file": str(meta_path),
        "steal_detail": detail,
        "message": f"Deadopted PID {target_pid} ({comm}) into floating {os.path.basename(term_bin)} window ({detail})",
    }
