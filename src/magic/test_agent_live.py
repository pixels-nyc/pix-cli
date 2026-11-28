#!/usr/bin/env python3
"""agent_live: shared live-agent probing (magic + trix).

Covers the driver-routed resolve_agent_info extracted from magic/tui.py:
same return shapes as the original raw-subprocess implementation.
Hermetic: drivers, ledger, and filesystem are mocked.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from magic import agent_live
from magic.agent_live import (
    resolve_agent_info, tmux_sessions, reset_badge_cache,
    kitty_tail_for_pid, tty_owner_pid,
)


class TestResolveAgentInfo(unittest.TestCase):
    def setUp(self):
        agent_live._AGENT_CACHE.clear()
        reset_badge_cache()

    def tearDown(self):
        agent_live._AGENT_CACHE.clear()
        reset_badge_cache()

    def test_none_id(self):
        self.assertEqual(resolve_agent_info(None),
                         {"liveness": "none", "status": "none"})

    def test_live_agent_via_driver(self):
        row = {"socket_name": "muse", "session_name": "w1",
               "id": "w1", "role": "worker"}
        drv = Mock()
        drv.has_session.return_value = True
        drv.get_text.return_value = "l1\nl2\nl3\n"
        with patch.object(agent_live, "TmuxDriver", return_value=drv), \
             patch.object(agent_live, "_agent_row", return_value=row), \
             patch.object(agent_live.os.path, "isdir", return_value=True), \
             patch.object(agent_live.os, "listdir", return_value=["muse"]):
            info = resolve_agent_info("w1")
        self.assertEqual(info["liveness"], "live")
        self.assertEqual(info["status"], "running")
        self.assertEqual(info["harness"], "muse")
        self.assertEqual(info["pane_tail"], ["l1", "l2", "l3"])
        drv.has_session.assert_called_with("w1")

    def test_missing_agent_no_row(self):
        with patch.object(agent_live, "TmuxDriver") as TD, \
             patch.object(agent_live, "_agent_row", return_value=None), \
             patch.object(agent_live.os.path, "isdir", return_value=False):
            info = resolve_agent_info("ghost")
        self.assertEqual(info["liveness"], "missing")
        self.assertEqual(info["status"], "untracked")
        self.assertEqual(info["pane_tail"], [])
        TD.assert_not_called()

    def test_dead_agent_row_without_session(self):
        row = {"socket_name": "muse", "session_name": "w9",
               "id": "w9", "role": "worker"}
        drv = Mock()
        drv.has_session.return_value = False
        with patch.object(agent_live, "TmuxDriver", return_value=drv), \
             patch.object(agent_live, "_agent_row", return_value=row), \
             patch.object(agent_live.os.path, "isdir", return_value=True), \
             patch.object(agent_live.os, "listdir", return_value=["muse"]), \
             patch.object(agent_live.os.path, "exists", return_value=True):
            info = resolve_agent_info("w9")
        self.assertEqual(info["liveness"], "dead")
        self.assertEqual(info["status"], "dead")

    def test_cache_ttl(self):
        row = {"socket_name": "muse", "session_name": "w1",
               "id": "w1", "role": "worker"}
        drv = Mock()
        drv.has_session.return_value = True
        drv.get_text.return_value = "x\n"
        with patch.object(agent_live, "TmuxDriver", return_value=drv), \
             patch.object(agent_live, "_agent_row", return_value=row), \
             patch.object(agent_live.os.path, "isdir", return_value=True), \
             patch.object(agent_live.os, "listdir", return_value=["muse"]):
            first = resolve_agent_info("w1")
            # Socket vanishes but cache holds inside TTL.
            with patch.object(agent_live.os.path, "isdir",
                              return_value=False):
                second = resolve_agent_info("w1")
        self.assertIs(first, second)


class TestTmuxSessionsCache(unittest.TestCase):
    def tearDown(self):
        reset_badge_cache()

    def test_cached_per_refresh(self):
        res = Mock(stdout="a\nb\n")
        with patch.object(agent_live.subprocess, "run",
                          return_value=res) as run:
            self.assertEqual(tmux_sessions(), ["a", "b"])
            self.assertEqual(tmux_sessions(), ["a", "b"])
            self.assertEqual(run.call_count, 1)
            reset_badge_cache()
            self.assertEqual(tmux_sessions(), ["a", "b"])
            self.assertEqual(run.call_count, 2)


class TestTtyOwnerPid(unittest.TestCase):
    def test_prefers_sid(self):
        # comm(with paren) state ppid pgrp sid tty tpgid ...
        stat = "1234 (bash) S 100 1234 1200 0 1234 0 0"
        with patch("builtins.open", unittest.mock.mock_open(read_data=stat)):
            self.assertEqual(tty_owner_pid(9999), 1200)

    def test_falls_back_to_tpgid(self):
        stat = "1234 (bash) S 100 1234 1 0 1234 0 0"
        with patch("builtins.open", unittest.mock.mock_open(read_data=stat)):
            self.assertEqual(tty_owner_pid(9999), 1234)

    def test_missing_proc_zero(self):
        with patch("builtins.open", side_effect=OSError("gone")):
            self.assertEqual(tty_owner_pid(99999999), 0)


class TestKittyTail(unittest.TestCase):
    def test_unavailable_driver_empty(self):
        with patch.object(agent_live, "KittyDriver", None):
            self.assertEqual(kitty_tail_for_pid(1234), [])

    def test_tail_shapes(self):
        drv = Mock()
        drv.get_text_for_pid.return_value = "a\n\nb\nc\n"
        with patch.object(agent_live, "KittyDriver", return_value=drv):
            self.assertEqual(kitty_tail_for_pid(99, lines=6),
                             ["a", "b", "c"])


if __name__ == "__main__":
    unittest.main()
