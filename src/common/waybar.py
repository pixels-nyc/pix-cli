#!/usr/bin/env python3
"""waybar.py — Shared Waybar refresh-signal helper.

Every PiX OS subsystem pokes waybar modules via `pkill -RTMIN+N waybar`.
Centralizing the spawn here gives one place for two guards:

- Under test runners (PIX_TEST=1): never signal the live desktop.
- No live waybar: skip the spawn (spawn-free /proc check).

Both guards fail open toward signaling when uncertain (/proc
unreadable), so production behavior never silently stops.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from typing import Any, Iterable, Optional, Union

Signal = Union[int, str]
_RELOAD_COOLDOWN_SECS = 2.0


def _sanitize_slot_component(raw: str) -> str:
    out = []
    for ch in raw.strip():
        if ch.isalnum() or ch in "._-":
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)


def pixelbar_socket_path() -> str:
    """Compute per-slot PixelBar Unix control socket path (matches ipc.rs)."""
    base = (os.environ.get("XDG_RUNTIME_DIR") or "").strip() or "/tmp"
    wd = _sanitize_slot_component(os.environ.get("WAYLAND_DISPLAY") or "")
    slot = _sanitize_slot_component(os.environ.get("NORI_HEADLESS_SLOT") or "")
    if wd and slot and wd != slot:
        suffix = f"{wd}-{slot}"
    elif wd:
        suffix = wd
    elif slot:
        suffix = slot
    else:
        suffix = "wayland-0"
    return os.path.join(base, f"pixelbar-{suffix}.sock")


def send_pixelbar_ipc(
    payload: dict[str, Any],
    timeout: float = 0.5,
    sock_path: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Send a JSON command to the active PixelBar Unix socket. Never raises."""
    if os.environ.get("PIX_TEST") == "1":
        return None
    path = sock_path or pixelbar_socket_path()
    if not os.path.exists(path):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            data = sock.recv(4096)
            if not data:
                return {"ok": True}
            line = data.decode("utf-8", errors="replace").splitlines()[0]
            return json.loads(line)
    except Exception:
        return None


def push_pixelbar_island(
    state: str,
    title: Optional[str] = None,
    detail: Optional[str] = None,
    priority: Optional[int] = None,
    ttl_secs: Optional[int] = None,
) -> bool:
    """Push a live state or toast to PixelBar's Center Dynamic Island."""
    payload: dict[str, Any] = {"cmd": "island", "state": state}
    if title is not None:
        payload["title"] = title
    if detail is not None:
        payload["detail"] = detail
    if priority is not None:
        payload["priority"] = int(priority)
    if ttl_secs is not None:
        payload["ttl_secs"] = int(ttl_secs)
    resp = send_pixelbar_ipc(payload)
    return bool(resp and resp.get("ok"))


def _reload_debounced() -> bool:
    """Rate-limit SIGUSR2 reloads to avoid glibmm DispatchNotifier races under load."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    stamp_path = os.path.join(runtime_dir, "pixos-waybar-sigusr2.stamp")
    try:
        if os.path.exists(stamp_path):
            wall_age = time.time() - os.path.getmtime(stamp_path)
            if 0 <= wall_age < _RELOAD_COOLDOWN_SECS:
                return True
        with open(stamp_path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    return False


def _waybar_running() -> bool:
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/comm", encoding="utf-8") as f:
                    if f.read().strip() == "waybar":
                        return True
            except OSError:
                continue
    except OSError:
        return True
    return False


def signal_waybar(*signals: Signal) -> bool:
    """Send RTMIN refresh signal(s) to waybar. Returns True if sent.

    Each signal is an RTMIN offset (8) or full flag ("-RTMIN+8",
    "RTMIN+8"). Skipped under PIX_TEST=1 or with no live waybar.
    Never raises.
    """
    if os.environ.get("PIX_TEST") == "1":
        return False
    flags = []
    for sig in signals:
        text = str(sig)
        if text.isdigit():
            flags.append(f"-RTMIN+{text}")
        elif text.startswith("-RTMIN+"):
            flags.append(text)
        elif text.startswith("RTMIN+"):
            flags.append(f"-{text}")
        else:
            flags.append(text)
    if not flags:
        return False
    if any("SIGUSR2" in f or "USR2" in f for f in flags):
        if _reload_debounced():
            flags = [f for f in flags if "SIGUSR2" not in f and "USR2" not in f]
            if not flags:
                return True

    signaled = False
    # Zero-fork IPC push to PixelBar (Waybar v2) when its slot socket is active.
    pb_sock = pixelbar_socket_path()
    if os.path.exists(pb_sock):
        for flag in flags:
            clean = flag.lstrip("-")
            if "USR2" in clean.upper():
                resp = send_pixelbar_ipc({"cmd": "reload"}, sock_path=pb_sock)
            else:
                resp = send_pixelbar_ipc({"cmd": "signal", "name": clean}, sock_path=pb_sock)
            if resp and resp.get("ok"):
                signaled = True

    try:
        if _waybar_running():
            subprocess.run(["pkill", *flags, "waybar"],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,
                           timeout=2, check=False)
            signaled = True
    except Exception:
        pass
    return signaled


def signal_waybar_many(signals: Iterable[Signal]) -> bool:
    """Variant taking an iterable of signals."""
    return signal_waybar(*list(signals))
