#!/usr/bin/env python3
"""
PiX OS External Runtime Discovery & Adoption Engine (Workstream XXXV Pillar 2).

Scans active interactive terminal sessions outside of tmux (GUI terminals,
deadopted windows, ad-hoc PTS sessions) and bridges them seamlessly into
tmux panes via tree-respectful reptyr adoption.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from magic.deadopt import (
    clear_deadopt_metadata,
    list_deadopt_metadata,
    resolve_owner_terminal,
)
from magic.mobility import (
    ProcSnapshot,
    TUI_COMM_SET,
    adopt_process_into_pane,
    is_tui_app,
    resolve_foreground_tree,
)

IGNORED_COMM_SET = {
    "systemd", "(sd-pam)", "tmux", "sshd", "dbus-daemon", "pipewire",
    "wireplumber", "waybar", "swaync", "niri", "nori", "Xwayland",
    "kthreadd", "polkitd", "tailscaled", "wpa_supplicant", "NetworkManager",
    "pulseaudio", "agetty", "login", "cron", "atd",
}


def get_tmux_descendant_pids(_snap: Optional[ProcSnapshot] = None) -> Set[int]:
    """Identify all PIDs that are descendants of tmux server instances.

    ``_snap`` serves bulk scans from a point-in-time snapshot (zero
    I/O); live callers must leave it None.
    """
    if _snap is not None:
        descendants: Set[int] = set()
        for pid, comm in _snap.comm.items():
            if comm in ("tmux: server", "tmux"):
                descendants.add(pid)
                descendants.update(_snap.subtree(pid))
        return descendants

    descendants = set()
    tmux_server_pids: List[int] = []

    # Find tmux server PIDs
    proc_dir = Path("/proc")
    if not proc_dir.exists():
        return descendants

    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        comm_file = entry / "comm"
        if comm_file.exists():
            try:
                comm = comm_file.read_text(encoding="utf-8", errors="replace").strip()
                if comm == "tmux: server" or comm == "tmux":
                    tmux_server_pids.append(pid)
            except Exception:
                pass

    # Recursively find all children of tmux servers
    queue = list(tmux_server_pids)
    while queue:
        curr = queue.pop(0)
        descendants.add(curr)
        # Check /proc/<pid>/task/*/children
        task_dir = Path(f"/proc/{curr}/task")
        if task_dir.exists():
            try:
                for t in task_dir.iterdir():
                    c_file = t / "children"
                    if c_file.exists():
                        try:
                            for c in c_file.read_text().split():
                                c_int = int(c)
                                if c_int not in descendants:
                                    queue.append(c_int)
                        except Exception:
                            pass
            except Exception:
                pass

    return descendants


def list_external_runtimes() -> List[Dict[str, Any]]:
    """Scan and return active interactive processes outside of tmux.

    Built on one :class:`ProcSnapshot` pass: every PID's stat/comm is
    read exactly once and tree/tty/cmdline/cwd resolve from memoized
    snapshot data instead of thousands of repeated ``pathlib`` reads
    (~2.5s -> ~0.15s on a loaded desktop).
    """
    my_uid = os.getuid()
    snap = ProcSnapshot.build()
    tmux_pids = get_tmux_descendant_pids(_snap=snap)
    deadopt_map = {d["pid"]: d for d in list_deadopt_metadata()}
    runtimes: List[Dict[str, Any]] = []
    home = str(Path.home())

    if not snap.pids and not deadopt_map:
        return runtimes

    seen_pids = set()
    self_pid = os.getpid()

    # 1. First include any tracked deadopt checkpoints still alive
    for d_pid, meta in deadopt_map.items():
        if d_pid in snap.pids:
            seen_pids.add(d_pid)
            d_term = meta.get("terminal", "") or resolve_owner_terminal(d_pid)
            runtimes.append({
                "pid": d_pid,
                "comm": meta.get("comm", "app"),
                "cmdline": meta.get("cmdline", ""),
                "cwd": meta.get("cwd", home),
                "tty": "deadopt",
                "is_deadopt": True,
                "origin_pane": meta.get("source_pane", ""),
                "origin_socket": meta.get("source_socket", "default"),
                "terminal": d_term,
                "emulator": os.path.basename(d_term) if d_term else "",
                "type": "external_runtime",
                "label": f"{meta.get('comm', 'app')}",
            })

    # 2. Scan snapshot for other user-owned interactive PTS processes
    for pid in snap.pids:
        if pid in seen_pids or pid in tmux_pids or pid == self_pid:
            continue

        if snap.uid.get(pid) != my_uid:
            continue

        comm = snap.comm.get(pid, "")
        if not comm or comm in IGNORED_COMM_SET:
            continue

        # Check if connected to a PTS terminal (memoized per snapshot)
        tty_name = ""
        fd0_target = snap.fd0_target(pid)
        if "/dev/pts/" in fd0_target:
            tty_name = fd0_target

        if not tty_name:
            continue

        # Check if interactive TUI or shell with foreground activity
        tree = resolve_foreground_tree(pid, _snap=snap)
        if not tree.get("alive", True):
            continue  # PID died between scan and resolve; skip stale entry
        target_pid = tree.get("target_pid", pid)
        target_comm = tree.get("comm", comm)

        if not (tree.get("is_tui") or target_comm in TUI_COMM_SET or is_tui_app(target_comm)):
            # Ignore idle shells with no interactive children
            if tree.get("is_idle_shell"):
                continue

        if target_pid in seen_pids:
            continue

        seen_pids.add(target_pid)
        cmdline = tree.get("cmdline") or target_comm
        cwd = tree.get("cwd") or home
        emulator = resolve_owner_terminal(target_pid, _snap=snap)

        runtimes.append({
            "pid": target_pid,
            "comm": target_comm,
            "cmdline": cmdline,
            "cwd": cwd,
            "tty": tty_name,
            "is_deadopt": False,
            "is_tui": bool(tree.get("is_tui")),
            "has_children": bool(tree.get("has_children")),
            "root_pid": pid,
            "root_comm": tree.get("root_comm", comm),
            "origin_pane": "",
            "origin_socket": "",
            "terminal": emulator,
            "emulator": emulator,
            "type": "external_runtime",
            "label": f"{target_comm}",
        })

    return runtimes


def _resolve_agy_conversation_id(pid: int) -> Optional[str]:
    """Extract an agy conversation UUID from /proc/<pid>/cmdline or /proc/<pid>/fd."""
    uuid_pat = r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    try:
        raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
        m = re.search(rf"--conversation[=\x00]{uuid_pat}", raw_cmd)
        if m:
            return m.group(1)
    except Exception:
        pass
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        if fd_dir.is_dir():
            for entry in fd_dir.iterdir():
                try:
                    target = os.readlink(entry)
                    m = re.search(rf"/brain/{uuid_pat}", target)
                    if m:
                        return m.group(1)
                except OSError:
                    continue
    except Exception:
        pass
    return None


def _resume_agy_in_tmux(
    pid: int,
    target_socket: str,
    target_session: str,
    close_source: bool = True,
) -> Tuple[bool, str]:
    """Hand off an agy conversation into a new tmux window via `agy --conversation=<id>`."""
    import shlex
    import signal
    import time
    from magic.mobility import SHELL_COMM_SET, resolve_process_children, tmux_cmd

    conv_id = _resolve_agy_conversation_id(pid)
    if not conv_id:
        return False, f"reptyr failed and no conversation UUID could be resolved from PID {pid} for --resume"

    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        cwd = os.path.expanduser("~")

    ppid = 0
    try:
        stat_txt = Path(f"/proc/{pid}/stat").read_text()
        ppid = int(stat_txt.rsplit(")", 1)[1].split()[1])
    except Exception:
        pass

    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            if not Path(f"/proc/{pid}").is_dir():
                break
            time.sleep(0.1)
        if Path(f"/proc/{pid}").is_dir():
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception as exc:
        return False, f"Failed to stop PID {pid} before --resume handoff: {exc}"

    if close_source and ppid:
        try:
            pcomm = Path(f"/proc/{ppid}/comm").read_text().strip().lower()
            if pcomm in SHELL_COMM_SET and not resolve_process_children(ppid):
                os.kill(ppid, signal.SIGHUP)
        except Exception:
            pass

    agy_bin = shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
    cmd_str = shlex.join([agy_bin, f"--conversation={conv_id}"])
    res = subprocess.run(
        tmux_cmd(target_socket) + ["new-window", "-d", "-t", f"{target_session}:", "-n", f"agy-{conv_id[:8]}", "-c", cwd, cmd_str],
        capture_output=True, text=True, check=False,
    )
    if res.returncode == 0:
        clear_deadopt_metadata(pid)
        return True, f"Resumed agy conversation {conv_id} in {target_session} on socket {target_socket} (PID {pid} handed off)"
    return False, f"Stopped PID {pid} but failed to spawn resumed agy in tmux: {res.stderr.strip()}"


def adopt_external_runtime(
    pid: int,
    target_socket: str = "default",
    target_session: str = "main",
    target_window: str = "",
    target_pane: str = "",
    close_source: bool = True,
    resume_fallback: bool = False,
) -> Tuple[bool, str]:
    """Adopt an external runtime into a designated tmux socket and window/pane.

    Fails fast with an actionable message when the PID is dead or the
    destination socket/session is not alive, instead of failing deep
    inside split-window with a cryptic tmux error.
    """
    from magic.mobility import resolve_adopt_session, tmux_cmd

    if not Path(f"/proc/{pid}").is_dir():
        return False, f"PID {pid} is no longer alive (stale external-runtime row; rescan to refresh)"
    live_session = resolve_adopt_session(target_socket, target_session)
    if not live_session and target_socket == "agy":
        sess_name = target_session or "adopted"
        res = subprocess.run(
            tmux_cmd(target_socket) + ["new-session", "-d", "-s", sess_name, "-x", "200", "-y", "50"],
            capture_output=True, text=True, check=False,
        )
        if res.returncode == 0:
            live_session = sess_name
    if not live_session:
        return False, (
            f"Socket '{target_socket}' has no live session "
            f"(requested '{target_session}'); spawn one first ([s] on the node)")
    src_target = {
        "pid": pid,
        "node": "local",
        "socket": "external",
        "pane_id": "",
    }
    dst_target = {
        "node": "local",
        "socket": target_socket,
        "session": live_session,
        "window_id": target_window,
        "pane_id": target_pane,
    }

    success, msg = adopt_process_into_pane(
        src_target,
        dst_target,
        close_source=close_source,
        new_window=(not target_window and not target_pane),
    )
    if success:
        clear_deadopt_metadata(pid)
    elif resume_fallback:
        return _resume_agy_in_tmux(pid, target_socket, live_session, close_source=close_source)

    return success, msg
