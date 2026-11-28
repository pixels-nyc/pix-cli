"""
PiX OS Trix Instance Guard & Lifecycle Management.

Multi-session design: every `trix` TUI launch registers itself in a
per-PID session registry ($XDG_RUNTIME_DIR/trix/sessions/<pid>.json).
Concurrent sessions are always allowed; the registry exists for
`trix --status` visibility and stale-session reaping, not exclusion.

Each session keeps its own in-memory navigation state (column cursors,
files-mode WorkdirState incl. yank buffer, marks); nothing position-like
is shared between sessions. Shared files (layout.json, views.json,
fleet_snapshot.json) hold user preferences, not session positions.

A short-lived advisory flock on instance.lock serialises registry
read-modify-write cycles only — it is never held exclusively.
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import json
import os
import signal
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def get_runtime_dir() -> Path:
    """Return the user-scoped runtime directory for trix sessions."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and os.path.isdir(runtime):
        base = Path(runtime) / "trix"
    else:
        base = Path(tempfile.gettempdir()) / f"trix-{os.getuid()}"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base


def sessions_dir() -> Path:
    """Directory holding one JSON file per live trix session."""
    d = get_runtime_dir() / "sessions"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def instance_file_path() -> Path:
    """Legacy single-file path; kept for stale-cleanup only."""
    return get_runtime_dir() / "instance.json"


def instance_lock_path() -> Path:
    """Path to advisory flock used to serialise registry writes."""
    return get_runtime_dir() / "instance.lock"


def is_process_alive(pid: int) -> bool:
    """Check whether a PID is running on this host without signalling it."""
    try:
        if pid <= 0 or pid > 2 ** 22:
            return False
    except Exception:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError, ValueError):
        return False


@contextlib.contextmanager
def _registry_locked():
    """Best-effort registry flock for a short read-modify-write cycle.

    Never blocks: a legacy single-instance trix may hold an exclusive
    flock on this path indefinitely. Registry entries are per-PID files,
    so an uncontended write is safe; the lock only reduces races.
    """
    lock_path = instance_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except (BlockingIOError, OSError):
            locked = False
        yield
    finally:
        try:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass


def _session_path(pid: int) -> Path:
    return sessions_dir() / f"{pid}.json"


def _reap_stale_locked() -> None:
    for child in sessions_dir().glob("*.json"):
        try:
            pid = int(child.stem)
        except ValueError:
            continue
        if not is_process_alive(pid):
            try:
                child.unlink(missing_ok=True)
            except Exception:
                pass


def list_active_instances() -> List[Dict[str, Any]]:
    """Return metadata for every live trix session, reaping stale entries."""
    with _registry_locked():
        # Migrate a legacy single instance.json into the registry once.
        legacy = instance_file_path()
        if legacy.is_file():
            try:
                data = json.loads(legacy.read_text(encoding="utf-8"))
                pid = int(data.get("pid", 0))
                if is_process_alive(pid) and not _session_path(pid).is_file():
                    _session_path(pid).write_text(
                        json.dumps(data, indent=2), encoding="utf-8")
                legacy.unlink(missing_ok=True)
            except Exception:
                try:
                    legacy.unlink(missing_ok=True)
                except Exception:
                    pass
        _reap_stale_locked()
        out: List[Dict[str, Any]] = []
        now = time.time()
        for child in sorted(sessions_dir().glob("*.json")):
            try:
                data = json.loads(child.read_text(encoding="utf-8"))
            except Exception:
                continue
            started = data.get("started_at", now)
            last_in = data.get("last_input_at", started)
            data["uptime_sec"] = max(0.0, now - started)
            data["last_input_sec_ago"] = max(0.0, now - last_in)
            out.append(data)
        return out


def get_active_instance() -> Optional[Dict[str, Any]]:
    """
    Return the most recently started live session, or None.

    Kept for backwards compatibility; prefer list_active_instances().
    Reaps stale registry entries as a side effect.
    """
    instances = list_active_instances()
    if not instances:
        return None
    return max(instances, key=lambda d: d.get("started_at", 0))


def setup_parent_death_signal(sig: int = signal.SIGTERM) -> bool:
    """
    Ensure this process receives `sig` when its parent process terminates.
    Uses Linux PR_SET_PDEATHSIG. Returns True if successfully configured.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        PR_SET_PDEATHSIG = 1
        res = libc.prctl(PR_SET_PDEATHSIG, sig)
        return res == 0
    except Exception:
        return False


class InstanceGuard:
    """
    Registers one trix TUI session in the shared multi-session registry.

    acquire() always succeeds (returns (True, None)) unless the registry
    itself is unwritable; concurrent sessions are allowed by design.
    `force` is accepted for CLI compatibility and is a no-op.
    """

    def __init__(self, force: bool = False, mode: str = "tui"):
        self.force = force
        self.mode = mode
        self.acquired = False
        self._file_path = _session_path(os.getpid())
        self._last_heartbeat_disk = 0.0
        self.metadata: Dict[str, Any] = {}

    def acquire(self) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Register this session; always allows concurrent sessions."""
        pts = ""
        try:
            if sys.stdin.isatty():
                pts = os.ttyname(sys.stdin.fileno())
        except Exception:
            pass

        now = time.time()
        self.metadata = {
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "pts": pts,
            "started_at": now,
            "last_input_at": now,
            "tmux_socket": os.environ.get("TMUX_SOCKET_PATH", "")
            or os.environ.get("TRIX_SOCKET", ""),
            "tmux_pane": os.environ.get("TMUX_PANE", ""),
            "host": socket.gethostname(),
            "mode": self.mode,
        }

        try:
            self._flush_metadata_to_disk()
        except Exception:
            return False, None
        self.acquired = True

        atexit.register(self.release)
        self._install_signals()
        return True, None

    def _flush_metadata_to_disk(self) -> None:
        """Write this session's metadata atomically to its registry file."""
        with _registry_locked():
            tmp = self._file_path.with_suffix(f".tmp.{os.getpid()}")
            try:
                tmp.write_text(json.dumps(self.metadata, indent=2),
                               encoding="utf-8")
                tmp.replace(self._file_path)
                self._last_heartbeat_disk = time.time()
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
                raise

    def heartbeat_input(self, min_interval_sec: float = 2.0) -> None:
        """
        Update the last_input_at timestamp.
        Throttles disk writes to at most once per `min_interval_sec`.
        """
        now = time.time()
        self.metadata["last_input_at"] = now
        if now - self._last_heartbeat_disk >= min_interval_sec:
            try:
                self._flush_metadata_to_disk()
            except Exception:
                pass

    def release(self) -> None:
        """Remove only this session's registry entry."""
        if not self.acquired:
            return
        self.acquired = False
        try:
            with _registry_locked():
                try:
                    if self._file_path.is_file():
                        data = json.loads(
                            self._file_path.read_text(encoding="utf-8"))
                        if data.get("pid") == os.getpid():
                            self._file_path.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            pass

    def _install_signals(self) -> None:
        """Register signal handlers to guarantee cleanup on termination."""
        def _handler(signum, frame):
            self.release()
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            try:
                prev = signal.getsignal(sig)
                if prev not in (signal.SIG_IGN, _handler):
                    signal.signal(sig, _handler)
            except Exception:
                pass


def format_status(as_json: bool = False) -> str:
    """Format status of all live trix sessions, human-readable or JSON."""
    infos = list_active_instances()
    if as_json:
        if infos:
            return json.dumps({"active": True, "sessions": infos,
                               "count": len(infos)}, indent=2)
        return json.dumps({"active": False, "sessions": [], "count": 0},
                          indent=2)

    if not infos:
        return ("\x1b[1;33m󰚩 trix status: INACTIVE\x1b[0m "
                "(no running instance on this host)")

    lines = ["\x1b[1;32m󰚩 trix status: ACTIVE "
             f"({len(infos)} session{'s' if len(infos) != 1 else ''})\x1b[0m"]
    for info in sorted(infos, key=lambda d: d.get("started_at", 0)):
        pid = info.get("pid")
        pts = info.get("pts") or "unknown"
        up_m = int(info.get("uptime_sec", 0) // 60)
        up_s = int(info.get("uptime_sec", 0) % 60)
        last_in = int(info.get("last_input_sec_ago", 0))
        mode = info.get("mode", "tui")
        lines.append(
            f"  • PID {pid} ({mode}) PTS {pts} "
            f"up {up_m}m {up_s}s, input {last_in}s ago "
            f"@ {info.get('host', 'local')}")
    return "\n".join(lines)
