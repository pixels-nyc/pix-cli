"""
PiX OS Platform Adapter Layer (WO-MACOS-DEV-001).

Provides cross-platform substrate abstractions across Linux (Arch, Debian,
Ubuntu, Fedora) and macOS (Darwin), decoupling userland tooling (trix, pixos)
from direct /proc or Linux-kernel assumptions.
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Platform Constants
IS_DARWIN: bool = sys.platform == "darwin"
IS_LINUX: bool = sys.platform.startswith("linux")
IS_WINDOWS: bool = sys.platform in ("win32", "cygwin")
PLATFORM_NAME: str = "darwin" if IS_DARWIN else ("linux" if IS_LINUX else ("windows" if IS_WINDOWS else "unknown"))
HAS_PROC: bool = os.path.isdir("/proc")

# Reptyr child comm resolution cache: pid -> (comm, timestamp)
_ADOPTED_COMM_CACHE: Dict[int, Tuple[str, float]] = {}
_ADOPTED_COMM_TTL: float = 2.0


def is_process_alive(pid: Optional[int]) -> bool:
    """Check if a process with the given PID is actively running.

    POSIX compliant: uses os.kill(pid, 0) which succeeds on both Linux and Darwin,
    treating PermissionError (EPERM) as alive (process exists under another user).
    On Linux with /proc available, verifies against /proc/{pid} to avoid zombie false-positives.
    """
    if pid is None or pid <= 0:
        return False

    if HAS_PROC:
        return os.path.isdir(f"/proc/{pid}")

    try:
        os.kill(pid, 0)
        return True
    except OSError as err:
        return err.errno == errno.EPERM


def get_system_uptime() -> float:
    """Return system uptime in seconds as a float.

    Linux: reads /proc/uptime.
    Darwin / POSIX: uses time.clock_gettime(CLOCK_BOOTTIME) or sysctl.
    """
    if HAS_PROC:
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                return float(f.read().split()[0])
        except (OSError, ValueError, IndexError):
            pass

    if hasattr(time, "CLOCK_BOOTTIME"):
        try:
            return float(time.clock_gettime(time.CLOCK_BOOTTIME))
        except (OSError, ValueError):
            pass

    if IS_DARWIN:
        try:
            res = subprocess.run(
                ["sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                check=False,
                timeout=1.0,
            )
            # Format: { sec = 1730870400, usec = 0 }
            if res.stdout and "sec =" in res.stdout:
                sec_part = res.stdout.split("sec =")[1].split(",")[0].strip()
                boot_sec = float(sec_part)
                return max(0.0, time.time() - boot_sec)
        except Exception:
            pass

    return time.monotonic()


def get_process_stats(
    pid: int,
    prev: Optional[Tuple[Dict[str, Any], float]] = None,
) -> Dict[str, Any]:
    """Retrieve CPU %, RSS (KB), thread count, and elapsed time for a given PID.

    Args:
        pid: Target process PID.
        prev: Optional tuple of (previous_stats_dict, previous_monotonic_timestamp)
              used for calculating delta-based CPU percentage.

    Returns:
        Dict containing:
          - rss_kb (int): Resident Set Size in Kilobytes
          - threads (int): Active thread count
          - elapsed_s (float): Seconds since process start
          - cpu_pct (float): CPU utilization percentage (0.0 - 100.0+)
          - _jiffies (int, optional): Raw CPU ticks for delta calculation
    """
    now = time.monotonic()
    out: Dict[str, Any] = {"rss_kb": 0, "threads": 1, "elapsed_s": 0.0, "cpu_pct": 0.0}

    # 1. Linux /proc path (zero subprocess overhead)
    if HAS_PROC:
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            after = raw.rsplit(")", 1)[1].split()
            if len(after) > 23:
                hz = os.sysconf("SC_CLK_TCK") or 100
                page_size = os.sysconf("SC_PAGE_SIZE") or 4096
                total_jiffies = int(after[11]) + int(after[12])  # utime + stime
                rss_kb = int(after[21]) * page_size // 1024
                threads = int(after[17])
                uptime_s = get_system_uptime()
                starttime_ticks = int(after[19])
                elapsed_s = max(0.0, uptime_s - (starttime_ticks / hz))

                out = {
                    "rss_kb": rss_kb,
                    "threads": threads,
                    "elapsed_s": elapsed_s,
                    "cpu_pct": 0.0,
                    "_jiffies": total_jiffies,
                }

                if prev and elapsed_s > 0:
                    pdata, ptime = prev
                    dt = now - ptime
                    dj = total_jiffies - pdata.get("_jiffies", total_jiffies)
                    if dt > 0 and dj >= 0:
                        out["cpu_pct"] = round(100.0 * dj / hz / dt, 1)
                return out
        except Exception:
            pass

    # 2. Darwin / POSIX fallback via ps
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "rss=,etimes=,%cpu=,comm="],
            capture_output=True,
            text=True,
            check=False,
            timeout=1.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = res.stdout.strip().split(None, 3)
            if len(parts) >= 3:
                rss_kb = int(parts[0]) if parts[0].isdigit() else 0
                elapsed_s = float(parts[1]) if parts[1].replace(".", "", 1).isdigit() else 0.0
                cpu_pct = float(parts[2]) if parts[2].replace(".", "", 1).isdigit() else 0.0
                out = {
                    "rss_kb": rss_kb,
                    "threads": 1,
                    "elapsed_s": elapsed_s,
                    "cpu_pct": cpu_pct,
                }
                return out
    except Exception:
        pass

    return out


def get_process_comm(pid: int) -> str:
    """Return short executable command name for a PID."""
    if HAS_PROC:
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        except OSError:
            pass

    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            check=False,
            timeout=1.0,
        )
        if res.returncode == 0:
            raw = res.stdout.strip()
            return os.path.basename(raw) if raw else ""
    except Exception:
        pass

    return ""


def get_process_cmdline(pid: int) -> str:
    """Return full command line string for a PID."""
    if HAS_PROC:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            pass

    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            check=False,
            timeout=1.0,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass

    return ""


def resolve_adopted_comm(reptyr_pid: int) -> str:
    """Return the hosted program's comm for a reptyr-adopted pane pid.

    After adopt, tmux reports pane_current_command='reptyr', hiding the
    real runtime. The reptyr child (youngest, non-reptyr) is the adopted
    program. Empty string when unresolvable.
    """
    if not reptyr_pid:
        return ""
    now = time.monotonic()
    cached = _ADOPTED_COMM_CACHE.get(reptyr_pid)
    if cached is not None and (now - cached[1]) < _ADOPTED_COMM_TTL:
        return cached[0]

    comm = ""

    # 1. Linux /proc scan
    if HAS_PROC:
        try:
            kids: List[Tuple[int, int]] = []  # (starttime, pid)
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/stat", "r", encoding="utf-8") as fh:
                        st = fh.read().rsplit(")", 1)[1].split()
                    if int(st[1]) == reptyr_pid:  # ppid match (field 4)
                        kids.append((int(st[19]), int(entry)))  # starttime (field 22)
                except (OSError, ValueError, IndexError):
                    continue
            if kids:
                kids.sort()
                with open(f"/proc/{kids[-1][1]}/comm", "r", encoding="utf-8") as fh:
                    comm = fh.read().strip()
                if comm == "reptyr":
                    comm = ""
        except OSError:
            pass

    # 2. Darwin / generic POSIX fallback via pgrep
    if not comm:
        try:
            res = subprocess.run(
                ["pgrep", "-P", str(reptyr_pid)],
                capture_output=True,
                text=True,
                check=False,
                timeout=1.0,
            )
            if res.returncode == 0 and res.stdout.strip():
                child_pids = [int(p) for p in res.stdout.strip().splitlines() if p.isdigit()]
                if child_pids:
                    latest_child = child_pids[-1]
                    child_comm = get_process_comm(latest_child)
                    if child_comm and child_comm != "reptyr":
                        comm = child_comm
        except Exception:
            pass

    _ADOPTED_COMM_CACHE[reptyr_pid] = (comm, now)
    if len(_ADOPTED_COMM_CACHE) > 128:
        cutoff = now - _ADOPTED_COMM_TTL
        for k in [k for k, v in _ADOPTED_COMM_CACHE.items() if v[1] < cutoff]:
            _ADOPTED_COMM_CACHE.pop(k, None)

    return comm


def get_tmux_socket_dir() -> Path:
    """Return the canonical directory for tmux sockets.

    Linux: $XDG_RUNTIME_DIR or /run/user/<uid>.
    Darwin: $TMPDIR/tmux-sockets or ~/.local/share/tmux.
    """
    if IS_DARWIN:
        base = os.environ.get("TMPDIR")
        if base and os.path.isdir(base):
            target = Path(base) / f"tmux-{os.getuid()}"
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            return target
        fallback = Path.home() / ".local" / "share" / "tmux"
        fallback.mkdir(parents=True, exist_ok=True, mode=0o700)
        return fallback

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime and os.path.isdir(xdg_runtime):
        return Path(xdg_runtime)

    user_run = Path(f"/run/user/{os.getuid()}")
    if user_run.is_dir():
        return user_run

    fallback = Path.home() / ".local" / "share" / "tmux"
    fallback.mkdir(parents=True, exist_ok=True, mode=0o700)
    return fallback


def copy_to_clipboard(text: str) -> bool:
    """Copy text string to system clipboard using platform-native tool."""
    if not text:
        return True

    # 1. macOS pbcopy
    if IS_DARWIN and shutil.which("pbcopy"):
        try:
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=2.0)
            return True
        except Exception:
            return False

    # 2. Wayland wl-copy
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        try:
            subprocess.run(["wl-copy"], input=text.encode("utf-8"), check=True, timeout=2.0)
            return True
        except Exception:
            pass

    # 3. X11 xclip / xsel
    if shutil.which("xclip"):
        try:
            subprocess.run(
                ["xclip", "-selection", "clipboard"],
                input=text.encode("utf-8"),
                check=True,
                timeout=2.0,
            )
            return True
        except Exception:
            pass

    if shutil.which("xsel"):
        try:
            subprocess.run(
                ["xsel", "--clipboard", "--input"],
                input=text.encode("utf-8"),
                check=True,
                timeout=2.0,
            )
            return True
        except Exception:
            pass

    return False


def paste_from_clipboard() -> str:
    """Retrieve text string from system clipboard using platform-native tool."""
    # 1. macOS pbpaste
    if IS_DARWIN and shutil.which("pbpaste"):
        try:
            res = subprocess.run(["pbpaste"], capture_output=True, text=True, check=True, timeout=2.0)
            return res.stdout
        except Exception:
            return ""

    # 2. Wayland wl-paste
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        try:
            res = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, check=True, timeout=2.0)
            return res.stdout
        except Exception:
            pass

    # 3. X11 xclip
    if shutil.which("xclip"):
        try:
            res = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o"],
                capture_output=True,
                text=True,
                check=True,
                timeout=2.0,
            )
            return res.stdout
        except Exception:
            pass

    return ""


def detect_container_engines() -> List[Dict[str, Any]]:
    """Detect available container virtualization engines on the system.

    Supports OrbStack, Colima, Docker Desktop, Podman, and native dockerd.
    """
    engines: List[Dict[str, Any]] = []

    # OrbStack (macOS)
    if shutil.which("orbctl"):
        engines.append({
            "name": "orbstack",
            "type": "native_vm",
            "platform": "darwin",
            "binary": shutil.which("orbctl"),
            "ready": True,
        })

    # Colima (macOS / Linux)
    if shutil.which("colima"):
        engines.append({
            "name": "colima",
            "type": "lima_vm",
            "platform": "darwin" if IS_DARWIN else "linux",
            "binary": shutil.which("colima"),
            "ready": True,
        })

    # Podman
    if shutil.which("podman"):
        engines.append({
            "name": "podman",
            "type": "rootless_oci",
            "platform": PLATFORM_NAME,
            "binary": shutil.which("podman"),
            "ready": True,
        })

    # Docker
    docker_bin = shutil.which("docker")
    docker_sock = Path("/var/run/docker.sock")
    user_sock = Path.home() / ".docker" / "run" / "docker.sock"
    if docker_bin:
        socket_found = docker_sock.exists() or user_sock.exists()
        engines.append({
            "name": "docker",
            "type": "dockerd",
            "platform": PLATFORM_NAME,
            "binary": docker_bin,
            "socket": str(docker_sock if docker_sock.exists() else user_sock),
            "ready": socket_found,
        })

    return engines


def get_container_engine() -> Optional[str]:
    """Return the name of the first ready container engine or None."""
    engines = detect_container_engines()
    for eng in engines:
        if eng.get("ready"):
            return eng["name"]
    return engines[0]["name"] if engines else None


class PlatformFacade:
    """Convenience facade for platform queries."""
    @property
    def name(self) -> str:
        return PLATFORM_NAME

    @property
    def is_darwin(self) -> bool:
        return IS_DARWIN

    @property
    def is_linux(self) -> bool:
        return IS_LINUX

    @property
    def machine(self) -> str:
        import platform
        return platform.machine()

    detect_container_engines = staticmethod(detect_container_engines)
    get_container_engine = staticmethod(get_container_engine)
    is_process_alive = staticmethod(is_process_alive)
    get_system_uptime = staticmethod(get_system_uptime)
    get_process_stats = staticmethod(get_process_stats)
    get_process_comm = staticmethod(get_process_comm)
    get_process_cmdline = staticmethod(get_process_cmdline)
    resolve_adopted_comm = staticmethod(resolve_adopted_comm)
    get_tmux_socket_dir = staticmethod(get_tmux_socket_dir)
    copy_to_clipboard = staticmethod(copy_to_clipboard)
    paste_from_clipboard = staticmethod(paste_from_clipboard)


os_platform = PlatformFacade()
