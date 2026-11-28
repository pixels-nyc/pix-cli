"""trix Shared Fleet Snapshot (D6: Cross-Process Sweep Economy).

Maintains a cross-process shared snapshot (~/.cache/trix/fleet_snapshot.json)
guarded by an advisory flock sidecar (~/.cache/trix/fleet_snapshot.lock).

Enables N concurrent trix instances to share one poll tick's SSH fleet sweep
results without duplicating network traffic:
- Elected sweeper claims an in-flight sweep lease under flock.
- Loser instances read the shared snapshot under shared lock.
- Fresh snapshots (<12s TTL) are adopted with zero SSH.
- Back-nav return path probes live, then updates single host entry via Read-Modify-Write.
- Degrades fail-safe to local sweep on corrupted files or lock errors.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import socket
import time
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None

FLEET_SNAPSHOT_VERSION = 1
FLEET_SNAPSHOT_TTL = 12.0  # seconds (tolerates 1 missed 6s tick)
DEFAULT_SWEEP_LEASE_SEC = 10.0


def snapshot_cache_dir() -> Path:
    """Return the trix cache directory."""
    override = os.environ.get("TRIX_CACHE_DIR")
    if override:
        return Path(override)
    home = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
    return Path(home) / ".cache" / "trix"


def snapshot_file_path() -> Path:
    """Path to ~/.cache/trix/fleet_snapshot.json."""
    override = os.environ.get("TRIX_SNAPSHOT_PATH")
    if override:
        return Path(override)
    return snapshot_cache_dir() / "fleet_snapshot.json"


def snapshot_lock_path() -> Path:
    """Path to ~/.cache/trix/fleet_snapshot.lock."""
    path = snapshot_file_path()
    return path.with_suffix(".lock")


def pid_alive(pid: Any, host: Optional[str] = None) -> bool:
    """True when pid is alive on this host (same-host only)."""
    if not pid:
        return False
    local_host = socket.gethostname().split(".")[0].lower()
    if host and host.split(".")[0].lower() != local_host:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


@contextlib.contextmanager
def file_lock(lock_path: Path, exclusive: bool = True, blocking: bool = True) -> Generator[Optional[Any], None, None]:
    """Context manager for advisory flock on a lock file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = None
    try:
        f = open(lock_path, "a+", encoding="utf-8")
        if fcntl is not None:
            flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            if not blocking:
                flags |= fcntl.LOCK_NB
            fcntl.flock(f.fileno(), flags)
        yield f
    except (BlockingIOError, OSError) as e:
        if not blocking and getattr(e, "errno", None) in (errno.EAGAIN, errno.EWOULDBLOCK):
            yield None
        else:
            raise
    finally:
        if f is not None:
            if fcntl is not None:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
            try:
                f.close()
            except Exception:
                pass


def read_snapshot_raw() -> Optional[Dict[str, Any]]:
    """Read snapshot file without lock or validity check (None on error)."""
    path = snapshot_file_path()
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def write_snapshot_raw(data: Dict[str, Any]) -> bool:
    """Write snapshot atomically via tmp file + replace (assumes caller holds LOCK_EX)."""
    path = snapshot_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
        return True
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        return False


def read_snapshot(ttl: float = FLEET_SNAPSHOT_TTL) -> Optional[Dict[str, Any]]:
    """Read snapshot if fresh (<ttl seconds) and valid; returns None if stale/missing/invalid.

    Acquires LOCK_SH on the sidecar lock. If the writer PID is dead, checks whether
    the data is still within TTL; if so, returns it while allowing election on next tick.
    """
    try:
        with file_lock(snapshot_lock_path(), exclusive=False, blocking=False) as lock_f:
            if lock_f is None:
                # Could not acquire shared lock without blocking; skip snapshot
                return None
            data = read_snapshot_raw()
            if not data or not isinstance(data, dict):
                return None
            if data.get("version") != FLEET_SNAPSHOT_VERSION:
                return None
            written_at = data.get("written_at")
            if not isinstance(written_at, (int, float)):
                return None
            now = time.time()
            if now - float(written_at) > ttl:
                return None
            # Return valid snapshot dict
            return data
    except Exception:
        return None


def try_claim_sweep_lease(lease_sec: float = DEFAULT_SWEEP_LEASE_SEC) -> bool:
    """Attempt to claim the in-flight sweep lease under an exclusive sidecar lock.

    Returns True if lease claimed (this instance is the elected sweeper).
    Returns False if an active, live instance currently holds the sweep lease.
    Reaps dead writer leases immediately.
    """
    try:
        with file_lock(snapshot_lock_path(), exclusive=True, blocking=True) as lock_f:
            if lock_f is None:
                return False
            data = read_snapshot_raw() or {
                "version": FLEET_SNAPSHOT_VERSION,
                "writer_pid": os.getpid(),
                "writer_host": socket.gethostname().split(".")[0].lower(),
                "written_at": 0.0,
                "sweep_in_flight": None,
                "hosts": {}
            }
            now = time.time()
            in_flight = data.get("sweep_in_flight")
            if isinstance(in_flight, dict):
                c_pid = in_flight.get("writer_pid")
                c_host = in_flight.get("writer_host", "")
                expires = in_flight.get("lease_expires_at", 0.0)
                if pid_alive(c_pid, c_host) and now < float(expires):
                    # Active sibling instance is mid-sweep
                    return False
            # Claim lease for this process
            local_host = socket.gethostname().split(".")[0].lower()
            data["sweep_in_flight"] = {
                "writer_pid": os.getpid(),
                "writer_host": local_host,
                "claimed_at": now,
                "lease_expires_at": now + lease_sec,
            }
            write_snapshot_raw(data)
            return True
    except Exception:
        return False


def release_sweep_lease() -> None:
    """Release our in-flight sweep lease if we currently hold it."""
    try:
        with file_lock(snapshot_lock_path(), exclusive=True, blocking=True) as lock_f:
            if lock_f is None:
                return
            data = read_snapshot_raw()
            if data and isinstance(data.get("sweep_in_flight"), dict):
                if data["sweep_in_flight"].get("writer_pid") == os.getpid():
                    data["sweep_in_flight"] = None
                    write_snapshot_raw(data)
    except Exception:
        pass


def write_full_snapshot(nodes: List[Dict[str, Any]]) -> bool:
    """Atomically record a complete fleet sweep result and clear the sweep lease."""
    try:
        with file_lock(snapshot_lock_path(), exclusive=True, blocking=True) as lock_f:
            if lock_f is None:
                return False
            now = time.time()
            local_host = socket.gethostname().split(".")[0].lower()
            hosts_map = {}
            for n in nodes:
                hid = n.get("id") or n.get("name")
                if hid:
                    hosts_map[str(hid).lower()] = {
                        "updated_at": now,
                        "sweep_ok": bool(n.get("sweep_ok", True)),
                        "node": n,
                    }
            data = {
                "version": FLEET_SNAPSHOT_VERSION,
                "writer_pid": os.getpid(),
                "writer_host": local_host,
                "written_at": now,
                "sweep_in_flight": None,
                "hosts": hosts_map,
            }
            return write_snapshot_raw(data)
    except Exception:
        return False


def update_host_entry(node_id: str, node: Dict[str, Any], sweep_ok: bool) -> bool:
    """Read-Modify-Write update for a single host entry (planning/53 D4: return refresh)."""
    if not node_id:
        return False
    try:
        with file_lock(snapshot_lock_path(), exclusive=True, blocking=True) as lock_f:
            if lock_f is None:
                return False
            now = time.time()
            local_host = socket.gethostname().split(".")[0].lower()
            data = read_snapshot_raw()
            if (not data or not isinstance(data.get("hosts"), dict)
                    or data.get("version") != FLEET_SNAPSHOT_VERSION):
                data = {
                    "version": FLEET_SNAPSHOT_VERSION,
                    "writer_pid": os.getpid(),
                    "writer_host": local_host,
                    "written_at": now,
                    "sweep_in_flight": None,
                    "hosts": {},
                }
            hid = str(node_id).lower()
            data["hosts"][hid] = {
                "updated_at": now,
                "sweep_ok": bool(sweep_ok),
                "node": node,
            }
            return write_snapshot_raw(data)
    except Exception:
        return False
