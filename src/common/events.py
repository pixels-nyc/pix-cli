#!/usr/bin/env python3
"""events.py — Unified Agent Event Emitter & Subscription IPC Client for PiX OS.

Provides high-speed, non-blocking fire-and-forget event emission and low-latency
event subscriptions over the Unix domain socket bus (`pixos-agent-events.sock`).
"""

import datetime
import json
import os
import select
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, Generator, Optional, Set

DEFAULT_SOCKET_PATH = Path(f"/run/user/{os.getuid()}/pixos-agent-events.sock")
FALLBACK_SOCKET_PATH = Path.home() / ".local" / "state" / "pixos" / "agent-events.sock"


def resolve_event_socket_path() -> Optional[Path]:
    """Resolve active agent events socket path."""
    if DEFAULT_SOCKET_PATH.exists():
        return DEFAULT_SOCKET_PATH
    if FALLBACK_SOCKET_PATH.exists():
        return FALLBACK_SOCKET_PATH
    return DEFAULT_SOCKET_PATH


def emit_agent_event(
    event_type: str,
    payload: Optional[Dict[str, Any]] = None,
    socket_path: Optional[Path] = None,
    timeout: float = 0.05,
) -> bool:
    """Fire-and-forget event publication to the PiX OS event bus.

    Never raises; returns True on successful delivery or False on failure/timeout.
    Designed for zero-overhead inlined instrumentation inside agent wrappers and loops.
    """
    target = socket_path or resolve_event_socket_path()
    if not target or not target.exists():
        return False

    msg = dict(payload or {})
    msg["event"] = event_type
    if "timestamp" not in msg:
        msg["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

    line = (json.dumps(msg) + "\n").encode("utf-8")

    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(str(target))
        sock.sendall(line)
        sock.close()
        return True
    except Exception:
        return False


def subscribe_agent_events(
    filter_events: Optional[Set[str]] = None,
    socket_path: Optional[Path] = None,
    heartbeat_interval: float = 300.0,
) -> Generator[Dict[str, Any], None, None]:
    """Yield incoming events from the bus with automatic reconnection and fallback timeouts.

    Yields:
        dict: Parsed event payload, or `{"event": "heartbeat_timeout"}` every `heartbeat_interval` seconds.
    """
    target = socket_path or resolve_event_socket_path()
    buf = ""
    sock: Optional[socket.socket] = None

    def _connect() -> Optional[socket.socket]:
        if not target or not target.exists():
            return None
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2.0)
            s.connect(str(target))
            s.setblocking(False)
            return s
        except Exception:
            return None

    while True:
        if sock is None:
            sock = _connect()
            if sock is None:
                # Bus not running: sleep briefly and yield a fallback tick
                time.sleep(min(heartbeat_interval, 5.0))
                yield {"event": "heartbeat_timeout", "connected": False}
                continue

        try:
            readable, _, _ = select.select([sock], [], [], heartbeat_interval)
            if not readable:
                # Heartbeat timeout: wake daemon to perform periodic sweep
                yield {"event": "heartbeat_timeout", "connected": True}
                continue

            chunk = sock.recv(4096)
            if not chunk:
                # Server disconnected
                try:
                    sock.close()
                except Exception:
                    pass
                sock = None
                buf = ""
                time.sleep(1.0)
                continue

            buf += chunk.decode("utf-8", "replace")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    ev_type = msg.get("event") or msg.get("type")
                    if filter_events and ev_type not in filter_events:
                        continue
                    yield msg
                except Exception:
                    pass
        except Exception:
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass
            sock = None
            buf = ""
            time.sleep(1.0)
