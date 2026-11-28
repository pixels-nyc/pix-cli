#!/usr/bin/env python3
"""event_bus.py — Unified Dual-Socket NDJSON Client for niri-event-broker & pixd.

Standardized NDJSON envelope:
    {"v": 1, "source": "...", "topic": "...", "ts_ms": 123456789, "payload": {...}}

Supports connecting to both `niri-broker.sock` and `pixd.sock` concurrently,
topic-prefix subscription filtering, non-blocking publish/poll, and an
in-memory/temp-file fallback for offline or unit-test environments.
"""

from __future__ import annotations

import collections
import json
import os
import select
import socket
import time
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Tuple, Union


def default_niri_socket() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    cand = os.path.join(runtime, "niri-broker.sock")
    if os.path.exists(cand):
        return cand
    return os.path.join(runtime, "niri", "niri-broker.sock")


def default_pixd_socket() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "pixos", "pixd.sock")


def matches_topic_prefix(topics: Optional[Sequence[str]], topic: str) -> bool:
    """Return True if `topic` matches any prefix in `topics` (or if `topics` is empty/None)."""
    if not topics:
        return True
    for prefix in topics:
        clean = prefix[:-1] if prefix.endswith("*") else prefix
        if topic == clean or topic.startswith(clean):
            return True
    return False


def make_envelope(
    topic: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    source: str = "python",
    ts_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Construct a v1 NDJSON event envelope."""
    return {
        "v": 1,
        "source": source,
        "topic": topic,
        "ts_ms": int(ts_ms if ts_ms is not None else time.time() * 1000),
        "payload": payload if payload is not None else {},
    }


class EventBusClient:
    """Non-blocking dual-socket NDJSON pub/sub client with in-memory fallback."""

    def __init__(
        self,
        sockets: Optional[Sequence[Union[str, Path]]] = None,
        *,
        niri_socket: Optional[Union[str, Path]] = None,
        pixd_socket: Optional[Union[str, Path]] = None,
        topics: Optional[Sequence[str]] = None,
        memory_fallback: bool = True,
        fallback_log_path: Optional[Union[str, Path]] = None,
    ) -> None:
        if sockets is not None:
            self.socket_paths: List[str] = [str(s) for s in sockets]
        else:
            self.socket_paths = [
                str(niri_socket) if niri_socket is not None else default_niri_socket(),
                str(pixd_socket) if pixd_socket is not None else default_pixd_socket(),
            ]
        self.topics: Optional[List[str]] = list(topics) if topics is not None else None
        self.memory_fallback = memory_fallback
        self.fallback_log_path = Path(fallback_log_path) if fallback_log_path else None
        self._conns: Dict[str, socket.socket] = {}
        self._buffers: Dict[str, str] = {}
        self._memory_queue: Deque[Dict[str, Any]] = collections.deque(maxlen=1024)

    def connect(self) -> List[str]:
        """Connect to all currently reachable Unix sockets (non-blocking)."""
        connected: List[str] = []
        for path in self.socket_paths:
            if path in self._conns:
                connected.append(path)
                continue
            if not path or not os.path.exists(path):
                continue
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(0.5)
                sock.connect(path)
                sock.setblocking(False)
                self._conns[path] = sock
                self._buffers[path] = ""
                connected.append(path)
                if self.topics is not None:
                    self._send_subscribe(sock, path, self.topics)
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
        return connected

    def _send_subscribe(self, sock: socket.socket, path: str, topics: Sequence[str]) -> None:
        if "niri" in os.path.basename(path):
            cmd = {"subscribe": {"slots": [0], "ndjson": True, "topics": list(topics)}}
        else:
            cmd = {"subscribe": {"topics": list(topics)}}
        line = (json.dumps(cmd) + "\n").encode("utf-8")
        try:
            sock.setblocking(True)
            sock.settimeout(0.5)
            sock.sendall(line)
        except OSError:
            pass
        finally:
            try:
                sock.setblocking(False)
            except OSError:
                pass

    def subscribe(self, topics: Optional[Sequence[str]] = None) -> List[str]:
        """Update topic-prefix subscription across connected sockets."""
        self.topics = list(topics) if topics is not None else None
        connected = self.connect()
        if self.topics is not None:
            for path, sock in list(self._conns.items()):
                self._send_subscribe(sock, path, self.topics)
        return connected

    def publish(
        self,
        topic: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        source: str = "python",
    ) -> int:
        """Publish an NDJSON envelope to connected sockets (or fallback queue)."""
        env = make_envelope(topic, payload, source=source)
        if not self._conns:
            self.connect()

        sent = 0
        for path, sock in list(self._conns.items()):
            if "niri" in os.path.basename(path):
                wire_obj: Dict[str, Any] = {"publish": {topic: env["payload"]}}
            else:
                wire_obj = env
            data = (json.dumps(wire_obj) + "\n").encode("utf-8")
            try:
                sock.setblocking(True)
                sock.settimeout(0.5)
                sock.sendall(data)
                sent += 1
            except OSError:
                self._drop_conn(path)
            finally:
                if path in self._conns:
                    try:
                        sock.setblocking(False)
                    except OSError:
                        pass

        if sent == 0 and self.memory_fallback:
            if matches_topic_prefix(self.topics, topic):
                self._memory_queue.append(env)
            if self.fallback_log_path is not None:
                self.fallback_log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.fallback_log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(env) + "\n")
            return 1

        return sent

    def poll(self, timeout: float = 0.0, max_events: int = 128) -> List[Dict[str, Any]]:
        """Non-blocking read of available NDJSON envelopes from all sockets + fallback."""
        events: List[Dict[str, Any]] = []
        while self._memory_queue and len(events) < max_events:
            events.append(self._memory_queue.popleft())

        if not self._conns:
            self.connect()
        if not self._conns or len(events) >= max_events:
            return events

        socks = list(self._conns.values())
        sock_to_path = {s: p for p, s in self._conns.items()}
        try:
            readable, _, _ = select.select(socks, [], [], max(0.0, timeout))
        except Exception:
            return events

        for sock in readable:
            path = sock_to_path.get(sock, "")
            try:
                chunk = sock.recv(8192)
            except BlockingIOError:
                continue
            except OSError:
                self._drop_conn(path)
                continue
            if not chunk:
                self._drop_conn(path)
                continue

            buf = self._buffers.get(path, "") + chunk.decode("utf-8", "replace")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    topic = str(obj.get("topic") or "")
                    if topic and not matches_topic_prefix(self.topics, topic):
                        continue
                    events.append(obj)
                    if len(events) >= max_events:
                        break
            self._buffers[path] = buf
            if len(events) >= max_events:
                break

        return events

    def _drop_conn(self, path: str) -> None:
        sock = self._conns.pop(path, None)
        self._buffers.pop(path, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def close(self) -> None:
        """Close all open socket connections."""
        for path in list(self._conns.keys()):
            self._drop_conn(path)

    def __enter__(self) -> "EventBusClient":
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
