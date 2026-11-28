#!/usr/bin/env python3
"""Process & Runtime Mobility Engine for PiX OS.

Provides tree-respectful local process adoption via reptyr (-T),
atomic synchronization barriers via Cgroups v2 (cgroup.freeze / SIGSTOP),
and cross-socket terminal/mouse state restoration.

Blueprint: planning/42-process-mobility-rich-lookups-reptyr-cgs-shadow-vm.md
"""

import collections
import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from adopt.adopt import inject_cgroup_limits, notify_and_cleanup_source
except Exception:
    try:
        from adopt.adopt import inject_cgroup_limits, notify_and_cleanup_source
    except Exception:
        inject_cgroup_limits = None
        notify_and_cleanup_source = None

TUI_COMM_SET = {
    "vim", "nvim", "yazi", "yiazi", "ranger", "htop", "top",
    "less", "more", "ncdu", "nano", "emacs", "vi", "gdb",
    "tig", "cava", "btop", "trix", "lazygit", "k9s"
}

SHELL_COMM_SET = {"bash", "zsh", "fish", "sh", "dash", "ksh"}


def is_tui_app(comm_or_cmd: str) -> bool:
    """Return True if command or binary basename is a known interactive TUI."""
    if not comm_or_cmd:
        return False
    base = os.path.basename(comm_or_cmd.strip().split()[0]).lower()
    return base in TUI_COMM_SET


def check_ptrace_capability() -> Tuple[bool, str]:
    """Check reptyr binary presence, file capabilities, and Yama ptrace scope.

    Ready when reptyr carries ``cap_sys_ptrace`` or Yama ``ptrace_scope``
    is 0 (classic attach). With ``ptrace_scope >= 2`` attach is blocked
    regardless of caps; scope 1 without caps blocks non-child attach, so
    both report not-ready instead of optimistic readiness.
    """
    reptyr_bin = shutil.which("reptyr")
    if not reptyr_bin:
        return False, ("reptyr is not installed in system PATH "
                       "(fix: pixos hydrate reptyr, or install reptyr "
                       "for your distro)")

    has_cap = False
    getcap_bin = shutil.which("getcap")
    if getcap_bin:
        try:
            real_bin = os.path.realpath(reptyr_bin)
            res = subprocess.run([getcap_bin, real_bin], capture_output=True, text=True, check=False)
            if "cap_sys_ptrace" in res.stdout:
                has_cap = True
        except Exception:
            pass

    ptrace_scope = 0
    scope_path = Path("/proc/sys/kernel/yama/ptrace_scope")
    if scope_path.exists():
        try:
            ptrace_scope = int(scope_path.read_text().strip())
        except Exception:
            ptrace_scope = 1

    if ptrace_scope >= 2:
        return False, (f"ptrace_scope={ptrace_scope} blocks ptrace attach "
                       f"(admin-only; adoption refused on this node)")

    if has_cap or ptrace_scope == 0:
        return True, "ptrace attachment ready"

    return False, (f"ptrace_scope={ptrace_scope} without cap_sys_ptrace: "
                   f"reptyr cannot attach (fix: sudo setcap "
                   f"cap_sys_ptrace+eip {reptyr_bin}, or "
                   f"pixos hydrate reptyr)")


_PGREP_BIN: Optional[str] = None
_PGREP_PROBED = False


def _pgrep_path() -> Optional[str]:
    """Cached ``pgrep`` location (PATH search once, not per PID)."""
    global _PGREP_BIN, _PGREP_PROBED
    if not _PGREP_PROBED:
        _PGREP_PROBED = True
        try:
            _PGREP_BIN = shutil.which("pgrep")
        except Exception:
            _PGREP_BIN = None
    return _PGREP_BIN


class ProcSnapshot:
    """One-pass ``/proc`` snapshot for bulk scans (external discovery).

    A scan that resolves N candidates otherwise re-reads the same
    ``stat``/``comm``/``children`` files 3-5x each through ``pathlib``
    (~180k calls, ~2.5s). The snapshot walks ``/proc`` once with
    ``os.scandir`` + string paths, parses each ``stat`` once, and
    inverts ppids into a children map — per-candidate resolution then
    costs zero I/O for tree/tty/comm and one memoized read each for
    cmdline/cwd/fd0.

    Snapshots are point-in-time: adopt/teleport/deadopt must keep live
    reads (``_snap=None``) so a recycled PID fails instead of acting on
    stale data. Only bulk *listing* passes a snapshot.
    """

    __slots__ = ("pids", "comm", "ppid", "tty_nr", "start_time", "uid",
                 "children", "_cmdline", "_cwd", "_fd0")

    def __init__(self) -> None:
        self.pids: set = set()
        self.comm: Dict[int, str] = {}
        self.ppid: Dict[int, int] = {}
        self.tty_nr: Dict[int, int] = {}
        self.start_time: Dict[int, int] = {}
        self.uid: Dict[int, int] = {}
        self.children: Dict[int, List[int]] = {}
        self._cmdline: Dict[int, str] = {}
        self._cwd: Dict[int, str] = {}
        self._fd0: Dict[int, str] = {}

    @classmethod
    def build(cls, only_uid: Optional[int] = None) -> "ProcSnapshot":
        """Walk ``/proc`` once; optionally keep only one uid's PIDs."""
        snap = cls()
        try:
            entries = list(os.scandir("/proc"))
        except Exception:
            return snap
        for entry in entries:
            name = entry.name
            if not name.isdigit():
                continue
            pid = int(name)
            base = f"/proc/{pid}"
            try:
                st = entry.stat(follow_symlinks=False)
            except Exception:
                continue
            if only_uid is not None and st.st_uid != only_uid:
                continue
            try:
                with open(f"{base}/stat", "r", encoding="utf-8", errors="replace") as f:
                    after = f.read().rsplit(")", 1)[1].split()
                # fields after comm: state ppid pgrp session tty_nr ... starttime(22)
                ppid = int(after[1]) if len(after) > 1 else 0
                tty = int(after[4]) if len(after) > 4 else 0
                start = int(after[19]) if len(after) > 19 else 0
            except Exception:
                continue
            try:
                with open(f"{base}/comm", "r", encoding="utf-8", errors="replace") as f:
                    comm = f.read().strip()
            except Exception:
                continue
            snap.pids.add(pid)
            snap.uid[pid] = st.st_uid
            snap.ppid[pid] = ppid
            snap.tty_nr[pid] = tty
            snap.start_time[pid] = start
            snap.comm[pid] = comm
            snap.children.setdefault(ppid, []).append(pid)
        return snap

    def cmdline(self, pid: int) -> str:
        """Space-joined cmdline, memoized per snapshot."""
        if pid not in self._cmdline:
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    raw = f.read()
                self._cmdline[pid] = " ".join(
                    raw.decode("utf-8", errors="replace").split("\x00")).strip()
            except Exception:
                self._cmdline[pid] = self.comm.get(pid, "")
        return self._cmdline[pid]

    def cwd(self, pid: int) -> str:
        """Cwd of ``pid``, memoized per snapshot ("" when unreadable)."""
        if pid not in self._cwd:
            try:
                self._cwd[pid] = os.readlink(f"/proc/{pid}/cwd")
            except Exception:
                self._cwd[pid] = ""
        return self._cwd[pid]

    def fd0_target(self, pid: int) -> str:
        """stdin link target of ``pid``, memoized ("" when unreadable)."""
        if pid not in self._fd0:
            try:
                self._fd0[pid] = os.readlink(f"/proc/{pid}/fd/0")
            except Exception:
                self._fd0[pid] = ""
        return self._fd0[pid]

    def subtree(self, root_pid: int) -> List[int]:
        """All descendant PIDs of ``root_pid`` (BFS over the ppid map)."""
        out: List[int] = []
        seen = {root_pid}
        queue = collections.deque(self.children.get(root_pid, ()))
        while queue:
            curr = queue.popleft()
            if curr in seen:
                continue
            seen.add(curr)
            out.append(curr)
            queue.extend(self.children.get(curr, ()))
        return out


def resolve_process_children(parent_pid: int,
                             _snap: Optional["ProcSnapshot"] = None) -> List[int]:
    """Return direct and indirect child PIDs descending from parent_pid.

    Returns an empty list (never raises) when the PID is dead or
    unreadable, so adoption of a stale PID fails gracefully downstream.

    Performance: the ``pgrep -P`` fallback (~0.3s spawn) runs ONLY when
    the ``/proc`` task-dir read itself failed — a successfully read but
    empty ``children`` file already proves the PID is a leaf, and must
    never pay for a spawn (that mistake cost ~24s per external scan).

    ``_snap`` serves bulk scans from a point-in-time snapshot (zero
    I/O); live callers (adopt/teleport/deadopt) must leave it None.
    """
    if _snap is not None:
        return _snap.subtree(parent_pid) if parent_pid in _snap.pids else []
    if not Path(f"/proc/{parent_pid}").is_dir():
        return []
    children: List[int] = []
    seen_children = set()
    visited = set()
    queue = collections.deque([parent_pid])

    while queue:
        curr = queue.popleft()
        if curr in visited:
            continue
        visited.add(curr)

        # Check /proc/<pid>/task/*/children
        found_for_curr: List[int] = []
        task_read_ok = False
        try:
            task_dir = Path(f"/proc/{curr}/task")
            if task_dir.is_dir():
                task_read_ok = True
                for entry in task_dir.iterdir():
                    children_file = entry / "children"
                    if children_file.exists():
                        for p in children_file.read_text().split():
                            if p.isdigit():
                                found_for_curr.append(int(p))
        except Exception:
            task_read_ok = False

        pgrep_bin = _pgrep_path()
        if not task_read_ok and pgrep_bin:
            try:
                res = subprocess.run([pgrep_bin, "-P", str(curr)], capture_output=True, text=True, check=False, timeout=3.0)
                if res.returncode == 0:
                    for line in res.stdout.strip().splitlines():
                        if line.isdigit():
                            found_for_curr.append(int(line))
            except Exception:
                pass

        for c in found_for_curr:
            if c != parent_pid and c not in seen_children:
                seen_children.add(c)
                children.append(c)
                queue.append(c)

    return children


def _tty_nr_of(pid: int) -> int:
    """Controlling-terminal device number of ``pid`` (field 7 of /proc stat), else 0."""
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[4])
    except Exception:
        return 0


def proc_start_time(pid: int) -> int:
    """Process start time of ``pid`` (field 22 of /proc stat), else 0.

    Used as a PID-reuse guard: deadopt/teleport checkpoints record this
    at save time and reject the checkpoint when the live value differs,
    so a recycled PID never inherits a stale runtime's metadata.
    """
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except Exception:
        return 0


def _tombstone(root_pid: int) -> Dict[str, Any]:
    return {
        "root_pid": root_pid,
        "target_pid": 0,
        "tree_pids": [],
        "alive": False,
        "is_idle_shell": False,
        "root_comm": "unknown",
        "comm": "unknown",
        "cmdline": "",
        "is_tui": False,
        "cwd": os.path.expanduser("~"),
        "has_children": False,
        "chain": [],
    }


def _ppid_of(pid: int) -> int:
    """Parent PID of ``pid`` (field 4 of /proc stat), else 0."""
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    except Exception:
        return 0


def _comm_of(pid: int) -> str:
    """comm of ``pid`` ("" when unreadable)."""
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except Exception:
        return ""


def _ancestry_chain(root_pid: int, _snap: Optional["ProcSnapshot"] = None,
                    max_depth: int = 4) -> List[Dict[str, Any]]:
    """Oldest-first [{pid, comm}] ancestors of ``root_pid`` (excluded).

    Snapshot path is zero-I/O via the ppid/comm maps; live path reads
    one stat+comm per ancestor, bounded to ``max_depth``. Stops at
    pid 1/0, missing entries, or (live) unreadable /proc rows.
    """
    chain: List[Dict[str, Any]] = []
    seen = {root_pid}
    pid = root_pid
    for _ in range(max_depth):
        if _snap is not None:
            ppid = _snap.ppid.get(pid, 0)
            comm = _snap.comm.get(ppid, "") if ppid else ""
            if not ppid or ppid in seen or ppid not in _snap.pids:
                break
        else:
            ppid = _ppid_of(pid)
            if not ppid or ppid in seen or ppid <= 1:
                if ppid == 1:
                    comm = _comm_of(1)
                    if comm:
                        chain.append({"pid": 1, "comm": comm})
                break
            comm = _comm_of(ppid) or "?"
        chain.append({"pid": ppid, "comm": comm})
        seen.add(ppid)
        pid = ppid
    chain.reverse()
    return chain


def resolve_foreground_tree(root_pid: int,
                            _snap: Optional["ProcSnapshot"] = None) -> Dict[str, Any]:
    """Inspect root PID, detect active child processes, and resolve target for adoption.

    When the root PID is dead, returns a tombstone with ``"alive": False``
    so callers can fail gracefully instead of adopting a recycled PID.

    ``_snap`` serves bulk scans from a point-in-time snapshot (memoized
    reads, zero I/O for tree/tty/comm); live callers (adopt/teleport/
    deadopt) must leave it None.
    """
    if _snap is not None:
        if root_pid not in _snap.pids:
            return _tombstone(root_pid)
        tree_pids = _snap.subtree(root_pid)
        comm = _snap.comm.get(root_pid, "unknown")
        cmdline = _snap.cmdline(root_pid) or comm
        cwd = _snap.cwd(root_pid) or os.path.expanduser("~")
        is_shell = comm.lower() in SHELL_COMM_SET
        is_idle = is_shell and len(tree_pids) == 0
        fore_pid = root_pid
        fore_comm = comm
        fore_cmdline = cmdline
        if tree_pids and is_shell:
            # Prefer the shallowest child attached to the source TTY
            # (same rule as the live path below). Only descend when
            # root_pid is a shell; non-shell apps (e.g. agy.bin) must
            # not be replaced by transient tool/MCP children.
            src_tty_nr = _snap.tty_nr.get(root_pid, 0)
            fore_pid = tree_pids[-1]
            for cand in tree_pids:
                if src_tty_nr and _snap.tty_nr.get(cand, 0) == src_tty_nr:
                    fore_pid = cand
                    break
            fore_comm = _snap.comm.get(fore_pid, comm)
            fore_cmdline = _snap.cmdline(fore_pid) or fore_comm
        return {
            "root_pid": root_pid,
            "target_pid": fore_pid,
            "tree_pids": [root_pid] + tree_pids,
            "alive": True,
            "is_idle_shell": is_idle,
            "root_comm": comm,
            "comm": fore_comm,
            "cmdline": fore_cmdline,
            "is_tui": is_tui_app(fore_comm),
            "cwd": cwd,
            "has_children": len(tree_pids) > 0,
            "chain": _ancestry_chain(root_pid, _snap=_snap),
        }
    if not Path(f"/proc/{root_pid}").is_dir():
        return _tombstone(root_pid)
    tree_pids = resolve_process_children(root_pid)

    comm = ""
    cmdline = ""
    cwd = os.path.expanduser("~")

    try:
        comm = Path(f"/proc/{root_pid}/comm").read_text().strip()
    except Exception:
        comm = "unknown"

    try:
        raw_cmd = Path(f"/proc/{root_pid}/cmdline").read_bytes()
        cmdline = " ".join(raw_cmd.decode("utf-8", errors="replace").split("\x00")).strip()
    except Exception:
        cmdline = comm

    try:
        cwd = os.readlink(f"/proc/{root_pid}/cwd")
    except Exception:
        pass

    is_shell = comm.lower() in SHELL_COMM_SET
    is_idle = is_shell and len(tree_pids) == 0

    fore_pid = root_pid
    fore_comm = comm
    fore_cmdline = cmdline

    if tree_pids and is_shell:
        # Prefer the shallowest child attached to the source TTY: reptyr -T
        # steals the terminal session, so targeting a detached grandchild
        # (nvim --embed, ssh multiplexers, daemonized helpers) fails with
        # "Child is not connected to a pseudo-TTY". Fall back to the
        # deepest child only when no descendant holds the TTY. Only descend
        # when root_pid is a shell; non-shell apps (e.g. agy.bin) stay root.
        src_tty_nr = _tty_nr_of(root_pid)
        fore_pid = tree_pids[-1]
        for cand in tree_pids:
            if src_tty_nr and _tty_nr_of(cand) == src_tty_nr:
                fore_pid = cand
                break
        try:
            fore_comm = Path(f"/proc/{fore_pid}/comm").read_text().strip()
            raw_c = Path(f"/proc/{fore_pid}/cmdline").read_bytes()
            fore_cmdline = " ".join(raw_c.decode("utf-8", errors="replace").split("\x00")).strip()
        except Exception:
            fore_comm = comm
            fore_cmdline = cmdline

    return {
        "root_pid": root_pid,
        "target_pid": fore_pid,
        "tree_pids": [root_pid] + tree_pids,
        "alive": True,
        "is_idle_shell": is_idle,
        "root_comm": comm,
        "comm": fore_comm,
        "cmdline": fore_cmdline,
        "is_tui": is_tui_app(fore_comm),
        "cwd": cwd,
        "has_children": len(tree_pids) > 0,
        "chain": _ancestry_chain(root_pid),
    }


def resolve_cgroup_unit(pid: int) -> Optional[str]:
    """Find systemd user unit or scope name for pid from /proc/<pid>/cgroup.

    Returns the LAST (deepest) unit in the cgroup path so freezes pin an
    isolated per-pane scope (e.g. ``cgs-adopt-<pid>.scope``) and never a
    shared parent such as ``user@1000.service``. Returns None when the
    path holds no per-pane leaf unit, letting callers fall back to
    ``cgroup.freeze``/``SIGSTOP`` instead of freezing a shared tree.
    """
    cg_path = Path(f"/proc/{pid}/cgroup")
    if not cg_path.exists():
        return None

    try:
        for line in cg_path.read_text().splitlines():
            # e.g. 0::/user.slice/user-1000.slice/user@1000.service/agy.slice/cgs-agy-123.scope
            parts = line.split("::")
            if len(parts) == 2:
                path_str = parts[1]
                matches = re.findall(r"([^/]+\.(?:scope|service))", path_str)
                if matches:
                    return matches[-1]
    except Exception:
        pass
    return None


def _is_freeze_safe_unit(unit: str) -> bool:
    """True only when freezing ``unit`` cannot hit unrelated processes.

    Shared containers (``user@*.service``, ``*.slice``, ``init.scope``,
    ``system.slice``, ``machine.slice``) must never be frozen; only a
    per-pane leaf scope (``cgs-adopt-*.scope``/``cgs-agy-*.scope``/``*-<pid>.scope``)
    or an explicitly adopted app scope is safe.
    """
    if not unit:
        return False
    low = unit.lower()
    if low in ("init.scope", "system.slice", "machine.slice", "user.slice", "app.slice"):
        return False
    if re.fullmatch(r"user@\d+\.service", low):
        return False
    if low.endswith(".slice"):
        return False
    if low.startswith(("cgs-adopt-", "cgs-agy-")) and low.endswith(".scope"):
        return True
    if low.startswith("app-") and low.endswith(".scope"):
        return True
    return False


def _direct_freeze_file(pid: int) -> Optional[Path]:
    """Direct ``cgroup.freeze`` path for pid, inside a freeze-safe leaf only.

    Returns None for shared units (or unreadable cgroup files) so callers
    fall through to SIGSTOP/SIGCONT on the target PID only instead of
    freezing a shared tree such as ``muse-tmux.service``.
    """
    cg_path = Path(f"/proc/{pid}/cgroup")
    if not cg_path.exists():
        return None
    try:
        for line in cg_path.read_text().splitlines():
            parts = line.split("::")
            if len(parts) != 2:
                continue
            rel = parts[1].lstrip("/")
            leaf = rel.rsplit("/", 1)[-1] if rel else ""
            if not _is_freeze_safe_unit(leaf):
                continue
            freeze_file = Path("/sys/fs/cgroup") / rel / "cgroup.freeze"
            if freeze_file.exists():
                return freeze_file
    except Exception:
        pass
    return None


def _is_cgroup_frozen(freeze_file: Path) -> bool:
    """Check if cgroup transition to frozen=1 is confirmed."""
    events_file = freeze_file.parent / "cgroup.events"
    if events_file.exists():
        try:
            return "frozen 1" in events_file.read_text()
        except Exception:
            pass
    try:
        return freeze_file.read_text().strip() == "1"
    except Exception:
        return True


def freeze_process_tree(pid: int, timeout_sec: float = 0.5) -> bool:
    """Freeze process tree atomically using Cgroups v2 or fallback SIGSTOP.

    Enforces strict 100ms transition SLA with an unconditional 500ms
    (timeout_sec) fail-safe deadline. If cgroup freeze does not settle
    within timeout_sec, the operation aborts and automatically thaws
    to guarantee task responsiveness.

    Never freezes a shared systemd unit: only a freeze-safe per-pane
    leaf scope is touched; anything else falls through to
    ``SIGSTOP`` on the target PID only.
    """
    unit = resolve_cgroup_unit(pid)
    frozen_cgroup = False
    start_time = time.time()

    if unit and _is_freeze_safe_unit(unit) and shutil.which("systemctl"):
        try:
            res = subprocess.run(["systemctl", "--user", "freeze", unit], capture_output=True, text=True, check=False)
            if res.returncode == 0:
                frozen_cgroup = True
        except Exception:
            pass

    if not frozen_cgroup:
        freeze_file = _direct_freeze_file(pid)
        if freeze_file is not None:
            try:
                freeze_file.write_text("1")
                # Poll for transition convergence within timeout_sec
                while time.time() - start_time < timeout_sec:
                    if _is_cgroup_frozen(freeze_file):
                        frozen_cgroup = True
                        break
                    time.sleep(0.01)

                if not frozen_cgroup:
                    # Deadline breached: fail-safe thaw immediately
                    try:
                        freeze_file.write_text("0")
                    except Exception:
                        pass
                    return False
            except Exception:
                pass

    if not frozen_cgroup:
        # Fallback to SIGSTOP on target pid
        try:
            os.kill(pid, signal.SIGSTOP)
            return True
        except Exception:
            return False

    return True


def thaw_process_tree(pid: int) -> bool:
    """Resume process tree using Cgroups v2 or fallback SIGCONT.

    Mirrors :func:`freeze_process_tree`: shared units are never thawed
    through systemd or direct ``cgroup.freeze`` writes, keeping
    freeze/thaw symmetric and scoped to the target PID only.
    """
    unit = resolve_cgroup_unit(pid)
    thawed_cgroup = False

    if unit and _is_freeze_safe_unit(unit) and shutil.which("systemctl"):
        try:
            res = subprocess.run(["systemctl", "--user", "thaw", unit], capture_output=True, text=True, check=False)
            if res.returncode == 0:
                thawed_cgroup = True
        except Exception:
            pass

    if not thawed_cgroup:
        freeze_file = _direct_freeze_file(pid)
        if freeze_file is not None:
            try:
                freeze_file.write_text("0")
                thawed_cgroup = True
            except Exception:
                pass

    if not thawed_cgroup:
        try:
            os.kill(pid, signal.SIGCONT)
            return True
        except Exception:
            return False

    return True


@contextlib.contextmanager
def frozen_tree(pid: int, timeout_sec: Optional[float] = None):
    """Freeze a process tree for a guarded block; always thaw on exit.

    Yields True when the freeze landed within timeout_sec, False when
    it timed out or failed. The thaw runs unconditionally on block exit
    — normal return or exception — guaranteeing fail-safe recovery.
    """
    if timeout_sec is not None:
        frozen = freeze_process_tree(pid, timeout_sec=timeout_sec)
    else:
        frozen = freeze_process_tree(pid)
    try:
        yield frozen
    finally:
        thaw_process_tree(pid)


def restore_terminal_geometry_and_mouse(target_pid: int, pane_tty: Optional[str] = None, is_tui: bool = True) -> bool:
    """Send WINCH to target process and restore SGR 1006 mouse tracking for TUIs."""
    try:
        os.kill(target_pid, signal.SIGWINCH)
    except Exception:
        pass

    if pane_tty and is_tui:
        try:
            # Emits SGR 1006 mouse tracking enable sequence
            seq = b"\x1b[?1000h\x1b[?1002h\x1b[?1006h"
            with open(pane_tty, "wb", buffering=0) as f:
                f.write(seq)
        except Exception:
            pass
    return True


def transfer_backoff_state(source_unit: str, target_unit: str, state_file: Optional[Path] = None) -> bool:
    """Transfer or alias in-flight throttle state from source_unit to target_unit in /tmp/cgroup_backoff_state.json.

    Ensures that when a process scope is migrated across panes or sockets,
    any in-flight backoff level and original unthrottled quota are carried forward
    without resetting backoff history.
    """
    if not source_unit or not target_unit:
        return False
    sf = state_file or Path("/tmp/cgroup_backoff_state.json")
    if not sf.exists():
        return False
    lock_file = sf.with_suffix(".lock")
    try:
        with open(lock_file, "w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                raw = sf.read_text(encoding="utf-8")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    return False
                throttled = data.get("throttled_units")
                if not isinstance(throttled, dict):
                    return False

                # Look up source unit (normalized without .scope and with .scope)
                src_candidates = [
                    source_unit,
                    source_unit.removesuffix(".scope"),
                    f"{source_unit}.scope",
                ]
                val = None
                for cand in src_candidates:
                    if cand in throttled:
                        val = throttled[cand]
                        break

                if val is not None:
                    tgt_clean = target_unit.removesuffix(".scope")
                    throttled[tgt_clean] = val
                    data["throttled_units"] = throttled
                    tmp_path = sf.with_name(f"{sf.stem}_{os.getpid()}_{time.time_ns()}.tmp")
                    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    tmp_path.replace(sf)
                    return True
            finally:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
    except Exception:
        pass
    return False


def snapshot_cgroup_limits(pid: int) -> Dict[str, str]:
    """Snapshot the cgroup v2 CPU/memory ceilings governing ``pid``.

    Returns raw ``cpu.max``/``memory.max`` file contents (e.g.
    ``"50000 100000"`` / ``"1073741824"``) along with ``source_unit``.
    Keys are absent when the controller file is missing or unreadable.
    ``"max ..."`` values are returned verbatim so callers can skip uncapped controllers.
    """
    limits: Dict[str, str] = {}
    unit = resolve_cgroup_unit(pid)
    if unit:
        limits["source_unit"] = unit
    cg_path = Path(f"/proc/{pid}/cgroup")
    if not cg_path.exists():
        return limits
    try:
        for line in cg_path.read_text().splitlines():
            parts = line.split("::")
            if len(parts) != 2:
                continue
            cg_dir = Path("/sys/fs/cgroup") / parts[1].lstrip("/")
            for name in ("cpu.max", "memory.max"):
                try:
                    limits[name] = (cg_dir / name).read_text().strip()
                except Exception:
                    pass
            break
    except Exception:
        pass
    return limits


def restore_cgroup_limits(
    pid: int,
    limits: Dict[str, str],
    source_unit: Optional[str] = None,
    state_file: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Re-apply a snapshot from :func:`snapshot_cgroup_limits` to ``pid``.

    Moves ``pid`` into a fresh ``cgs-adopt-<pid>`` leaf under agy.slice
    carrying the snapshotted ceilings, via ``inject_cgroup_limits``.
    Also bridges any active backoff throttle state from ``source_unit``
    to ``cgs-adopt-<pid>`` in ``/tmp/cgroup_backoff_state.json``.
    Uncapped (``max``) controllers are passed through as ``"max"``.
    Returns ``(True, msg)`` on success; ``(False, reason)`` when nothing
    was applied (no limits, no injector, or injection failure) — the
    caller decides whether that is fatal.
    """
    if not limits:
        return False, "no source limits to carry over"
    if inject_cgroup_limits is None:
        return False, "cgroup injector unavailable"
    cpu_raw = limits.get("cpu.max", "")
    mem_raw = limits.get("memory.max", "")
    cpu_arg = "max"
    if cpu_raw and not cpu_raw.startswith("max"):
        try:
            quota, period = cpu_raw.split()
            cpu_arg = str(max(1, round(int(quota) / int(period) * 100)))
        except Exception:
            cpu_arg = "max"
    mem_arg = "max"
    if mem_raw and mem_raw != "max":
        mem_arg = mem_raw if mem_raw.isdigit() else "max"
    if cpu_arg == "max" and mem_arg == "max":
        return False, "source cgroup uncapped (cpu.max/memory.max are max)"
    applied, msg = inject_cgroup_limits(pid, cpu_arg, mem_arg)
    if applied:
        src = source_unit or limits.get("source_unit")
        tgt = f"cgs-adopt-{pid}"
        if src and src != tgt:
            transferred = transfer_backoff_state(src, tgt, state_file=state_file)
            if transferred:
                msg += f"; backoff state bridged from {src}"
        try:
            from adopt.adopt_audit import record_adopt_event
            record_adopt_event(
                "mobility-restore", pid, caller="mobility.py",
                unit=tgt, cpu_limit=cpu_arg, ram_limit=mem_arg,
                source_unit=str(src or ""), ok=True, message=msg,
            )
        except Exception:
            pass
    return applied, msg


def tmux_cmd(socket: str = "default") -> List[str]:
    """Return base tmux command with socket path if non-default."""
    if not socket or socket == "default":
        return ["tmux"]
    sock_dir = os.path.expanduser("~/.config/tmux/sockets")
    sock_path = os.path.join(sock_dir, socket) if not socket.startswith("/") else socket
    return ["tmux", "-S", sock_path]


def list_socket_sessions(socket: str = "default") -> List[str]:
    """Session names alive on ``socket`` ([] when the socket is dead/missing)."""
    try:
        res = subprocess.run(
            tmux_cmd(socket) + ["list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True, check=False, timeout=3.0)
        if res.returncode != 0:
            return []
        return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    except Exception:
        return []


def resolve_adopt_session(socket: str, preferred: str = "") -> str:
    """Pick a live adopt destination session on ``socket``.

    ``preferred`` wins when alive; otherwise the first live session;
    ``""`` when the socket has none (callers must not invent ``main``,
    which fails downstream in split-window with a cryptic error).
    """
    live = list_socket_sessions(socket)
    if preferred and preferred in live:
        return preferred
    return live[0] if live else ""


def get_pane_info(socket: str, pane_id: str) -> Dict[str, Any]:
    """Query PID, TTY, CWD, and window from a tmux pane."""
    base = tmux_cmd(socket)
    fmt = "#{pane_pid}|#{pane_tty}|#{pane_current_path}|#{session_name}|#{window_index}"
    cmd = base + ["display-message", "-p", "-t", pane_id, fmt]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0 and "|" in res.stdout:
            parts = res.stdout.strip().split("|")
            pid = int(parts[0]) if parts[0].isdigit() else 0
            return {
                "pid": pid,
                "tty": parts[1] if len(parts) > 1 else "",
                "cwd": parts[2] if len(parts) > 2 else os.path.expanduser("~"),
                "session": parts[3] if len(parts) > 3 else "",
                "window": parts[4] if len(parts) > 4 else "0",
            }
    except Exception:
        pass
    return {"pid": 0, "tty": "", "cwd": os.path.expanduser("~"), "session": "", "window": "0"}


def _ensure_tmux_status_bar(dst_base: List[str], d_sess: str) -> None:
    """Ensure the destination socket/session shows the tmux status bar after adopt."""
    try:
        real_home = Path(os.environ.get("REAL_HOME") or os.environ.get("HOME") or Path.home())
        theme_conf = real_home / ".config" / "tmux" / "config" / "theme.tmux"
        chk_left = subprocess.run(
            dst_base + ["show-options", "-gqv", "status-left"],
            capture_output=True, text=True, check=False, timeout=0.8,
        )
        if "trix_back" not in (chk_left.stdout or "") and theme_conf.exists():
            subprocess.run(
                dst_base + ["source-file", str(theme_conf)],
                capture_output=True, check=False, timeout=0.8,
            )
        chk_g = subprocess.run(
            dst_base + ["show-options", "-gqv", "status"],
            capture_output=True, text=True, check=False, timeout=0.8,
        )
        if (chk_g.stdout or "").strip() in ("", "off"):
            subprocess.run(
                dst_base + ["set-option", "-g", "status", "2" if theme_conf.exists() else "on"],
                capture_output=True, check=False, timeout=0.8,
            )
        if d_sess:
            chk_s = subprocess.run(
                dst_base + ["show-options", "-t", d_sess, "-v", "status"],
                capture_output=True, text=True, check=False, timeout=0.8,
            )
            if (chk_s.stdout or "").strip() == "off":
                subprocess.run(
                    dst_base + ["set-option", "-u", "-t", d_sess, "status"],
                    capture_output=True, check=False, timeout=0.8,
                )
    except Exception:
        pass


def adopt_process_into_pane(
    src_target: Dict[str, Any],
    dst_target: Dict[str, Any],
    close_source: bool = True,
    new_window: bool = False,
) -> Tuple[bool, str]:
    """Execute tree-respectful process adoption from src_target to dst_target.

    Handles:
    - Same socket fast-path: native tmux join-pane
    - Cross-socket local adoption: cgroup freeze -> reptyr -T -> cgroup thaw -> WINCH/mouse
    - Idle shell handling: fast-spawn fresh shell at source cwd
    - Source pane teardown on success if close_source=True
    """
    s_node = src_target.get("node", "local")
    d_node = dst_target.get("node", "local")

    if s_node != "local" or d_node != "local":
        return False, f"Cross-node mobility requires Workstream VIII teleportation ({s_node} -> {d_node})"

    s_sock = src_target.get("socket", "default")
    d_sock = dst_target.get("socket", "default")
    s_pane = str(src_target.get("pane_id") or src_target.get("id") or "")
    d_sess = dst_target.get("session") or dst_target.get("name", "main")
    d_win = str(dst_target.get("window_id") or dst_target.get("window_index") or "")
    d_pane = str(dst_target.get("pane_id") or dst_target.get("id") or "")

    # Fast path: Same socket join-pane
    if s_sock == d_sock and s_pane:
        target_arg = d_pane if (d_pane and d_pane != s_pane) else (f"{d_sess}:{d_win}" if d_win else f"{d_sess}:")
        cmd = tmux_cmd(s_sock) + ["join-pane", "-s", s_pane, "-t", target_arg]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return True, f"Moved pane {s_pane} into {target_arg} on socket {s_sock}"
        return False, f"join-pane failed: {res.stderr.strip()}"

    # Cross-socket adoption
    src_info = get_pane_info(s_sock, s_pane)
    s_pid = src_info.get("pid") or src_target.get("pid") or 0
    if not s_pid:
        return False, f"Unable to determine PID for source pane {s_pane} on socket {s_sock}"

    tree = resolve_foreground_tree(s_pid)
    if not tree.get("alive", True):
        return False, f"Source PID {s_pid} is no longer alive (stale pane {s_pane} on socket {s_sock})"
    cwd = tree.get("cwd") or src_info.get("cwd") or os.path.expanduser("~")

    # 1. Idle shell case: Just spawn fresh shell in destination
    if tree.get("is_idle_shell"):
        dst_base = tmux_cmd(d_sock)
        target_win = f"{d_sess}:{d_win}" if d_win else f"{d_sess}:"
        split_cmd = dst_base + ["split-window", "-t", target_win, "-c", cwd]
        res = subprocess.run(split_cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            if close_source and s_pane:
                subprocess.run(tmux_cmd(s_sock) + ["kill-pane", "-t", s_pane], check=False)
            return True, f"Migrated idle shell ({tree['root_comm']}) to {d_sess} on socket {d_sock} (cwd: {cwd})"
        return False, f"Failed to spawn destination shell: {res.stderr.strip()}"

    # 2. Active foreground workload: Tree-respectful reptyr adoption
    target_pid = tree["target_pid"]
    comm = tree["comm"]
    has_sub = tree["has_children"]
    reptyr_flag = "-T" if has_sub else "-s"

    ready, msg = check_ptrace_capability()
    if not ready:
        return False, f"Ptrace capability check failed: {msg}"

    # Step A0: Snapshot source cgroup ceilings for post-adopt carryover.
    quota_snapshot = snapshot_cgroup_limits(target_pid)

    # Step B (moved before freeze): allocate the destination pane FIRST.
    # Live finding (WO-MOBILITY-001 r11): freezing before split-window
    # leaves a job-stopped target the shell cannot fg when allocation
    # fails; the barrier must be the last step before ptrace attach.
    # WO-MOBILITY-005: Serialized via per-socket flock to avoid pane allocation collisions.
    dst_base = tmux_cmd(d_sock)
    if new_window and not d_win:
        cmdline_low = (tree.get("cmdline") or "").lower()
        if "agy" in comm.lower() or "agy" in cmdline_low:
            conv_m = re.search(r"([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", cmdline_low)
            win_label = f"agy-{conv_m.group(1)}" if conv_m else f"agy-{target_pid}"
        else:
            win_label = f"{re.sub(r'[^a-zA-Z0-9._-]', '-', comm)[:16]}-{target_pid}"
        split_cmd = dst_base + [
            "new-window", "-d", "-P", "-F", "#{pane_id}|#{pane_tty}|#{window_id}",
            "-t", f"{d_sess}:", "-n", win_label, "-c", cwd,
        ]
    else:
        target_win = f"{d_sess}:{d_win}" if d_win else f"{d_sess}:"
        split_cmd = dst_base + ["split-window", "-P", "-F", "#{pane_id}|#{pane_tty}", "-t", target_win, "-c", cwd]

    new_pane_id = ""
    new_pane_tty = ""
    lock_sock_clean = re.sub(r'[^a-zA-Z0-9_\-]', '_', d_sock or "default")
    lock_path = Path(f"/tmp/pixos_mobility_{lock_sock_clean}.lock")
    try:
        with open(lock_path, "w") as lock_f:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
                split_res = subprocess.run(split_cmd, capture_output=True, text=True, check=False)
            finally:
                try:
                    fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
    except Exception:
        split_res = subprocess.run(split_cmd, capture_output=True, text=True, check=False)

    new_pane_id = ""
    new_pane_tty = ""
    if split_res.returncode == 0 and "|" in split_res.stdout:
        parts = split_res.stdout.strip().split("|")
        new_pane_id = parts[0]
        new_pane_tty = parts[1] if len(parts) > 1 else ""
        if len(parts) > 2 and parts[2]:
            subprocess.run(
                dst_base + ["set-window-option", "-t", parts[2], "automatic-rename", "off"],
                capture_output=True, check=False,
            )
    else:
        return False, f"Failed to allocate destination pane on socket {d_sock}: {split_res.stderr.strip()}"

    # Step C: Send reptyr command into new pane FIRST, while the target
    # is still running. Live finding (WO-MOBILITY-001 r6/r12/r13/r15):
    # reptyr 0.10.0 -T cannot attach to a SIGSTOP-held target — ptrace
    # seize on a stopped task never completes, and the target dies with
    # "No such process" when thawed mid-attach. Unfrozen steals (r7/r14)
    # succeed reliably, so the freeze barrier is intentionally NOT used
    # on the attach path; freeze/thaw remain available for callers that
    # need a quiesced tree (verified live in r2/r7 barrier probes).
    reptyr_cmd = f"exec reptyr {reptyr_flag} {target_pid}\n"
    send_cmd = dst_base + ["send-keys", "-t", new_pane_id, reptyr_cmd]
    subprocess.run(send_cmd, check=False)

    # Delay for ptrace attach + terminal session steal. Live finding
    # (r10/nano): fullscreen TUIs need >6s for the steal to complete
    # and the first frame to render; too-short waits only affect the
    # post-attach WINCH/mouse timing, not correctness.
    time.sleep(2.0)

    # Step D: Verify the target survived the steal AND the destination pane
    # is still alive (reptyr didn't immediately exit with EPERM/EINVAL).
    if not Path(f"/proc/{target_pid}").is_dir():
        subprocess.run(dst_base + ["kill-pane", "-t", new_pane_id], check=False)
        return False, f"reptyr {reptyr_flag} failed to steal PID {target_pid} ({comm}); destination pane torn down"

    pane_chk = subprocess.run(
        dst_base + ["list-panes", "-t", new_pane_id, "-F", "#{pane_dead}|#{pane_current_command}"],
        capture_output=True, text=True, check=False,
    )
    if pane_chk.returncode != 0 or not pane_chk.stdout.strip() or pane_chk.stdout.strip().startswith("1|"):
        subprocess.run(dst_base + ["kill-pane", "-t", new_pane_id], check=False)
        resume_hint = (
            " (active mid-turn agy.bin cannot always be stolen via reptyr; "
            "retry with --resume once the turn finishes or hand off via agy --resume)"
            if comm.lower().startswith("agy") else ""
        )
        return False, f"reptyr {reptyr_flag} exited on PID {target_pid} ({comm}); destination pane torn down{resume_hint}"

    # Step E: Restore terminal geometry, mouse sequences, and status bar
    _ensure_tmux_status_bar(dst_base, d_sess)
    restore_terminal_geometry_and_mouse(target_pid, new_pane_tty, is_tui=tree["is_tui"])

    # Step E2: Carry source quota ceilings over to the adopted process.
    quota_note = ""
    carried, carry_msg = restore_cgroup_limits(target_pid, quota_snapshot)
    if carried:
        quota_note = f" (quotas carried over: {carry_msg})"
    elif quota_snapshot:
        quota_note = f" (quota carryover skipped: {carry_msg})"

    # Step F: Teardown source pane (or vacated external shell) with departure notice
    if close_source and s_pane:
        if notify_and_cleanup_source:
            try:
                proc_info = {
                    "pid": target_pid,
                    "args": tree.get("cmdline", comm),
                    "bin": comm,
                    "tty": src_info.get("tty", "?"),
                    "tty_dev": src_info.get("tty"),
                    "pane_id": s_pane,
                }
                notify_and_cleanup_source(target_pid, proc_info, "50", "1G", autoclose=True)
            except Exception:
                pass
        subprocess.run(tmux_cmd(s_sock) + ["kill-pane", "-t", s_pane], check=False)
    elif close_source and not s_pane:
        # External terminal (e.g. kitty): close vacated parent shell if it's an idle husk
        try:
            stat_txt = Path(f"/proc/{target_pid}/stat").read_text()
            ppid = int(stat_txt.rsplit(")", 1)[1].split()[1])
            pcomm = Path(f"/proc/{ppid}/comm").read_text().strip().lower()
            if pcomm in SHELL_COMM_SET and not resolve_process_children(ppid):
                os.kill(ppid, signal.SIGHUP)
        except Exception:
            pass

    return True, f"Adopted PID {target_pid} ({comm}) via reptyr {reptyr_flag} into {d_sess} on socket {d_sock}{quota_note}"
