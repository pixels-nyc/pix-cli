#!/usr/bin/env python3
"""Unit tests for trix pane runtime tracking while PID remains unchanged."""
import os
import time
import unittest
from unittest.mock import patch

try:
    from magic.tree_navigator import (
        pane_runtime_duration,
        session_open_duration,
        format_age_badge,
        is_bare_shell_pane,
        is_bare_shell_session,
        _PANE_RUNTIME_CACHE,
    )
except (ImportError, ModuleNotFoundError):
    from tree_navigator import (
        pane_runtime_duration,
        session_open_duration,
        format_age_badge,
        is_bare_shell_pane,
        is_bare_shell_session,
        _PANE_RUNTIME_CACHE,
    )


class TestPaneRuntime(unittest.TestCase):
    def setUp(self):
        _PANE_RUNTIME_CACHE.clear()

    def test_missing_or_invalid_pid_returns_empty(self):
        self.assertEqual(pane_runtime_duration({}), "")
        self.assertEqual(pane_runtime_duration({"pane_pid": 0}), "")
        self.assertEqual(pane_runtime_duration({"pane_pid": -1}), "")

    def test_running_pid_calculates_runtime(self):
        curr_pid = os.getpid()
        pane = {"pane_pid": curr_pid}
        # First call caches start time from /proc/<pid>
        res = pane_runtime_duration(pane)
        self.assertTrue(isinstance(res, str))
        self.assertIn(curr_pid, _PANE_RUNTIME_CACHE)

    def test_simulated_runtime_duration(self):
        test_pid = 987654321
        _PANE_RUNTIME_CACHE[test_pid] = time.time() - 3665.0  # 1h 1m 5s ago
        with patch("os.path.exists", return_value=True):
            res = pane_runtime_duration({"pane_pid": test_pid})
            self.assertIn("1h 1m", res)
            # > 1h should have warm red/orange ANSI code \x1b[38;5;203m
            self.assertIn("\x1b[38;5;203m", res)

    def test_pid_change_resets_runtime(self):
        old_pid = 11111
        new_pid = 22222
        _PANE_RUNTIME_CACHE[old_pid] = time.time() - 600.0  # 10m ago

        with patch("os.path.exists", side_effect=lambda p: str(new_pid) in p):
            with patch("os.path.getmtime", return_value=time.time() - 10.0):
                res = pane_runtime_duration({"pane_pid": new_pid})
                self.assertIn("10s", res)
                self.assertNotIn("10m", res)

    def test_format_age_badge_color_tiers(self):
        # < 2s returns empty
        self.assertEqual(format_age_badge(1.0), "")
        # < 15m (e.g. 5m = 300s) -> dim gray 244m
        badge_short = format_age_badge(300.0)
        self.assertIn("\x1b[38;5;244m", badge_short)
        self.assertIn("(5m 0s)", badge_short)
        # 15m - 1h (e.g. 25m = 1500s) -> amber 214m
        badge_med = format_age_badge(1500.0)
        self.assertIn("\x1b[38;5;214m", badge_med)
        self.assertIn("(25m 0s)", badge_med)
        # > 1h (e.g. 75m = 4500s) -> warm red/orange 203m
        badge_long = format_age_badge(4500.0)
        self.assertIn("\x1b[38;5;203m", badge_long)
        self.assertIn("(1h 15m)", badge_long)

    def test_session_open_duration(self):
        # Invalid / missing created timestamp
        self.assertEqual(session_open_duration({}), "")
        self.assertEqual(session_open_duration({"created": 0}), "")
        self.assertEqual(session_open_duration({"created": -10}), "")

        # Session created 1200 seconds ago (~20m -> amber 214m)
        sess = {"name": "test-sess", "created": int(time.time() - 1200)}
        res = session_open_duration(sess)
        self.assertIn("20m", res)
        self.assertIn("\x1b[38;5;214m", res)

    def test_bare_shell_pane_suppression(self):
        curr_pid = os.getpid()
        # Bare bash pane without agent workload returns empty
        bash_pane = {"pane_pid": curr_pid, "command": "bash"}
        self.assertTrue(is_bare_shell_pane(bash_pane))
        self.assertEqual(pane_runtime_duration(bash_pane), "")

        # Bare bash pane with prompt title (super@tp:~) is recognized and suppressed
        prompt_pane = {"pane_pid": curr_pid, "command": "bash", "display_command": "super@tp:~"}
        self.assertTrue(is_bare_shell_pane(prompt_pane))
        self.assertEqual(pane_runtime_duration(prompt_pane), "")

        # Bare zsh, sh, fish also suppressed
        for sh in ("zsh", "sh", "fish", "dash"):
            self.assertTrue(is_bare_shell_pane({"pane_pid": curr_pid, "command": sh}))
            self.assertEqual(pane_runtime_duration({"pane_pid": curr_pid, "command": sh}), "")

        # Non-shell commands (e.g. python, cargo, vim) are NOT suppressed
        py_pane = {"pane_pid": curr_pid, "command": "python3"}
        self.assertFalse(is_bare_shell_pane(py_pane))
        _PANE_RUNTIME_CACHE[curr_pid] = time.time() - 300.0
        self.assertNotEqual(pane_runtime_duration(py_pane), "")

        # Bash with agent hat or agent_id is NOT treated as bare bash
        agent_pane = {"pane_pid": curr_pid, "command": "bash", "hat": "developer"}
        self.assertFalse(is_bare_shell_pane(agent_pane))

        # Crashed/dead bash pane is NOT suppressed
        crashed_pane = {"pane_pid": curr_pid, "command": "bash", "dead": True}
        self.assertFalse(is_bare_shell_pane(crashed_pane))

    def test_bare_shell_session_suppression(self):
        past_ts = int(time.time() - 3600)
        # Session 'main' with bash panes has timeframe suppressed
        main_sess = {
            "name": "main",
            "created": past_ts,
            "panes": [{"command": "bash", "pane_pid": 100}],
        }
        self.assertTrue(is_bare_shell_session(main_sess))
        self.assertEqual(session_open_duration(main_sess), "")

        # Session named 'bash' has timeframe suppressed
        bash_sess = {"name": "bash", "created": past_ts}
        self.assertTrue(is_bare_shell_session(bash_sess))
        self.assertEqual(session_open_duration(bash_sess), "")

        # Session 'main' on custom socket (e.g. agy, claude) with prompt pane is suppressed
        agy_main = {
            "name": "main",
            "socket": "agy",
            "created": past_ts,
            "panes": [{"command": "bash", "display_command": "super@tp:~", "pane_pid": 100}],
        }
        self.assertTrue(is_bare_shell_session(agy_main))
        self.assertEqual(session_open_duration(agy_main), "")

        # Session with active non-shell workload (e.g. pytest or python) shows duration
        dev_sess = {
            "name": "dev",
            "created": past_ts,
            "panes": [{"command": "python3 server.py", "pane_pid": 101}],
        }
        self.assertFalse(is_bare_shell_session(dev_sess))
        self.assertNotEqual(session_open_duration(dev_sess), "")

        # Autonomous agent sessions (task-*, worker-*, muse socket) show duration
        agent_sess = {
            "name": "task-683-imme-1794282694",
            "socket": "muse",
            "created": past_ts,
            "panes": [{"command": "bash", "pane_pid": 102}],
        }
        self.assertFalse(is_bare_shell_session(agent_sess))
        self.assertNotEqual(session_open_duration(agent_sess), "")


if __name__ == "__main__":
    unittest.main()
