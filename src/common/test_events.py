#!/usr/bin/env python3
"""Unit tests for PiX OS Unified Agent Events IPC client and bus (src/common/events.py)."""

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from common.events import emit_agent_event, subscribe_agent_events, resolve_event_socket_path
from agent.agent_event_stream import AgentEventServer


class TestEventsIPC(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="events-test-")
        self.sock_path = Path(self.tmp_dir.name) / "test-events.sock"

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_emit_fails_cleanly_when_socket_missing(self):
        missing_sock = Path(self.tmp_dir.name) / "nonexistent.sock"
        ok = emit_agent_event("test_event", {"foo": "bar"}, socket_path=missing_sock, timeout=0.05)
        self.assertFalse(ok)

    def test_emit_succeeds_with_server(self):
        received = []
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.sock_path))
        server.listen(1)

        def _srv():
            conn, _ = server.accept()
            data = conn.recv(1024)
            if data:
                received.append(json.loads(data.decode("utf-8").strip()))
            conn.close()

        t = threading.Thread(target=_srv, daemon=True)
        t.start()

        time.sleep(0.05)
        ok = emit_agent_event("prompt_gated", {"agent_id": "a1", "prompt": "[y/n]"}, socket_path=self.sock_path)
        self.assertTrue(ok)
        t.join(timeout=1.0)
        server.close()

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["event"], "prompt_gated")
        self.assertEqual(received[0]["agent_id"], "a1")
        self.assertIn("timestamp", received[0])

    def test_subscribe_agent_events_yields_events_and_timeout(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.sock_path))
        server.listen(1)

        def _srv():
            conn, _ = server.accept()
            time.sleep(0.05)
            # Send an event
            conn.sendall(b'{"event": "agent_crashed", "agent_id": "a2"}\n')
            time.sleep(0.2)
            conn.close()

        t = threading.Thread(target=_srv, daemon=True)
        t.start()

        events = []
        gen = subscribe_agent_events(socket_path=self.sock_path, heartbeat_interval=0.1)
        for ev in gen:
            events.append(ev)
            if len(events) >= 2:
                break

        server.close()
        t.join(timeout=1.0)

        ev_types = [e.get("event") for e in events]
        self.assertIn("agent_crashed", ev_types)

    def test_bidirectional_server_relays_published_events(self):
        # Test AgentEventServer relays published events from one client to another
        srv = AgentEventServer(socket_path=str(self.sock_path))
        t_srv = threading.Thread(target=srv.start, daemon=True)
        t_srv.start()
        time.sleep(0.15)

        # Connect subscriber using generator
        gen = subscribe_agent_events(socket_path=self.sock_path, heartbeat_interval=1.0)
        # First event is initial snapshot
        first_ev = next(gen)
        self.assertIn("event", first_ev)

        # Publish event from another client
        ok = emit_agent_event("custom_test_event", {"agent_id": "worker-99"}, socket_path=self.sock_path)
        self.assertTrue(ok)

        # Verify subscriber receives it
        received_ev = next(gen)
        srv.stop()

        self.assertEqual(received_ev.get("event"), "custom_test_event")
        self.assertEqual(received_ev.get("agent_id"), "worker-99")


if __name__ == "__main__":
    unittest.main()
