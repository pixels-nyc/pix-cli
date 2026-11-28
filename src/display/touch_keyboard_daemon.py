"""
touch_keyboard_daemon.py — On-Screen Touch Keyboard Lifecycle Daemon for PiX OS.

Monitors $XDG_RUNTIME_DIR/pixos/keyboard_spawn (via inotify with polling fallback)
and orchestrates the virtual keyboard lifecycle (wvkbd-mobintl / layer_webview)
with a 60-second warm cache countdown to prevent keyboard thrashing on hinge wobbles.
"""

from __future__ import annotations

import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

STATE_STOPPED = "stopped"
STATE_ACTIVE = "active"
STATE_WARM_IDLE = "warm_idle"

WARM_TIMEOUT_SECONDS = 60.0


def get_runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg)
    return Path(f"/run/user/{os.getuid()}")


def get_spawn_flag_path() -> Path:
    return get_runtime_dir() / "pixos" / "keyboard_spawn"


def get_daemon_state_path() -> Path:
    return get_runtime_dir() / "pixos" / "touch_keyboard_state.json"


def get_toggle_script_path() -> Path:
    # Sovereign PiX OS path first
    primary = Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "scripts" / "toggle-wvkbd.sh"
    if primary.exists() and os.access(str(primary), os.X_OK):
        return primary
    local = Path.home() / ".local/bin/toggle-wvkbd.sh"
    if local.exists():
        return local
    return primary


class InotifyFlagWatcher:
    """Zero-dependency Linux inotify watcher via libc ctypes, with fallback to mtime polling."""

    IN_MODIFY = 0x00000002
    IN_CLOSE_WRITE = 0x00000008
    IN_CREATE = 0x00000100
    IN_DELETE = 0x00000200
    IN_NONBLOCK = 0x00000800

    def __init__(self, target_path: Path):
        self.target_path = target_path
        self.watch_dir = target_path.parent
        self.libc = None
        self.inotify_fd = -1
        self.watch_wd = -1
        self._last_mtime = 0.0

        try:
            self.libc = ctypes.CDLL(None)
            self.inotify_fd = self.libc.inotify_init1(self.IN_NONBLOCK)
            if self.inotify_fd >= 0:
                self.watch_dir.mkdir(parents=True, exist_ok=True)
                mask = (
                    self.IN_MODIFY
                    | self.IN_CLOSE_WRITE
                    | self.IN_CREATE
                    | self.IN_DELETE
                )
                self.watch_wd = self.libc.inotify_add_watch(
                    self.inotify_fd,
                    str(self.watch_dir).encode("utf-8"),
                    mask,
                )
        except Exception:
            self.inotify_fd = -1

    def wait_for_change(self, timeout_sec: float = 1.0) -> bool:
        """Wait for changes to target_path or timeout. Returns True if modified."""
        if self.inotify_fd >= 0:
            r, _, _ = select.select([self.inotify_fd], [], [], timeout_sec)
            if r:
                try:
                    # Flush inotify events
                    os.read(self.inotify_fd, 4096)
                except Exception:
                    pass
                return True
            return False

        # Fallback polling via mtime
        time.sleep(timeout_sec)
        try:
            if self.target_path.exists():
                cur_mtime = self.target_path.stat().st_mtime
                if cur_mtime != self._last_mtime:
                    self._last_mtime = cur_mtime
                    return True
        except Exception:
            pass
        return False

    def close(self):
        if self.inotify_fd >= 0:
            try:
                os.close(self.inotify_fd)
            except Exception:
                pass
            self.inotify_fd = -1


class TouchKeyboardDaemon:
    """
    Automated touch keyboard daemon.
    Transitions:
      - 0 -> 1: Spawns keyboard in hidden mode (with 1-tap restore pill) -> STATE_ACTIVE.
      - 1 -> 0: Hides keyboard immediately -> STATE_WARM_IDLE, starts 60s countdown.
      - If 1 re-occurs within 60s: Cancels countdown -> STATE_ACTIVE (instant recovery).
      - If 60s expires: Clean shutdown -> STATE_STOPPED.
    """

    def __init__(self, warm_timeout: float = WARM_TIMEOUT_SECONDS):
        self.warm_timeout = warm_timeout
        self.state = STATE_STOPPED
        self.warm_idle_start: Optional[float] = None
        self.running = False
        self.flag_path = get_spawn_flag_path()
        self.state_path = get_daemon_state_path()
        self.toggle_script = get_toggle_script_path()

    def read_spawn_flag(self) -> bool:
        """Read $XDG_RUNTIME_DIR/pixos/keyboard_spawn."""
        if not self.flag_path.exists():
            return False
        try:
            val = self.flag_path.read_text(encoding="utf-8").strip()
            return val == "1"
        except Exception:
            return False

    def invoke_toggle(self, action: str) -> Dict[str, Any]:
        """Invoke toggle-wvkbd.sh [show|hide|hidden|stop|status]."""
        cmd = [str(self.toggle_script), action]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0)
            return {
                "status": "ok",
                "returncode": res.returncode,
                "stdout": res.stdout.strip(),
                "stderr": res.stderr.strip(),
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def get_keyboard_backend_status(self) -> str:
        """Query 'toggle-wvkbd.sh status' (returns visible, hidden, or stopped)."""
        res = self.invoke_toggle("status")
        if res.get("status") == "ok":
            return res.get("stdout", "unknown")
        return "unknown"

    def write_state(self):
        """Atomically dump daemon state to JSON."""
        warm_remaining = None
        if self.state == STATE_WARM_IDLE and self.warm_idle_start is not None:
            elapsed = time.time() - self.warm_idle_start
            warm_remaining = max(0.0, round(self.warm_timeout - elapsed, 1))

        data = {
            "state": self.state,
            "keyboard_spawn_flag": self.read_spawn_flag(),
            "backend_status": self.get_keyboard_backend_status(),
            "warm_idle_remaining_seconds": warm_remaining,
            "pid": os.getpid(),
            "timestamp": time.time(),
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def run_step(self):
        """Single tick of the state machine."""
        spawn_active = self.read_spawn_flag()

        if spawn_active:
            # Orientation is portrait / tablet mode active
            if self.state != STATE_ACTIVE:
                # Cancel warm countdown
                self.warm_idle_start = None
                # Spawn in hidden mode with restore pill
                self.invoke_toggle("hidden")
                time.sleep(0.12)
                self.invoke_toggle("hide")
                self.state = STATE_ACTIVE
                self.write_state()
        else:
            # Orientation is landscape desktop mode
            if self.state == STATE_ACTIVE:
                # Immediately hide keyboard, begin warm cache countdown
                self.invoke_toggle("hide")
                self.state = STATE_WARM_IDLE
                self.warm_idle_start = time.time()
                self.write_state()
            elif self.state == STATE_WARM_IDLE:
                elapsed = time.time() - (self.warm_idle_start or 0.0)
                if elapsed >= self.warm_timeout:
                    # 60s idle expired, terminate keyboard stack cleanly
                    self.invoke_toggle("stop")
                    self.state = STATE_STOPPED
                    self.warm_idle_start = None
                    self.write_state()
                else:
                    self.write_state()

    def run(self):
        """Main daemon loop."""
        self.running = True

        def _handle_exit(sig, frame):
            self.running = False

        signal.signal(signal.SIGINT, _handle_exit)
        signal.signal(signal.SIGTERM, _handle_exit)

        watcher = InotifyFlagWatcher(self.flag_path)

        # Initial step and write state
        self.run_step()
        self.write_state()

        try:
            while self.running:
                # If warm_idle, sleep at most 1 second to update countdown
                timeout = 1.0 if self.state == STATE_WARM_IDLE else 2.5
                watcher.wait_for_change(timeout_sec=timeout)
                self.run_step()
        finally:
            watcher.close()
            # Clean up state file on normal termination
            try:
                if self.state_path.exists():
                    self.state_path.unlink()
            except Exception:
                pass


def get_touch_keyboard_status() -> Dict[str, Any]:
    """Inspect daemon status from outside process."""
    st_path = get_daemon_state_path()
    flag_path = get_spawn_flag_path()
    flag_val = False
    if flag_path.exists():
        try:
            flag_val = flag_path.read_text().strip() == "1"
        except Exception:
            pass

    daemon_active = False
    data: Dict[str, Any] = {
        "daemon_running": False,
        "state": STATE_STOPPED,
        "keyboard_spawn_flag": flag_val,
        "backend_status": "unknown",
        "warm_idle_remaining_seconds": None,
        "pid": None,
    }

    if st_path.exists():
        try:
            loaded = json.loads(st_path.read_text(encoding="utf-8"))
            pid = loaded.get("pid")
            if pid:
                # Check if process is alive
                try:
                    os.kill(pid, 0)
                    daemon_active = True
                    data.update(loaded)
                    data["daemon_running"] = True
                except OSError:
                    daemon_active = False
        except Exception:
            pass

    if not daemon_active:
        # Fallback to querying toggle script directly
        script = get_toggle_script_path()
        try:
            res = subprocess.run([str(script), "status"], capture_output=True, text=True, timeout=1.0)
            data["backend_status"] = res.stdout.strip()
        except Exception:
            pass

    return data
