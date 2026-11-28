#!/usr/bin/env python3
"""Monitor HUD must distinguish dead runs from never-existed runs.

Regression guard for the UX bug where `pix attach <typo> --gui` (or
`agent work attach --gui` on a worktree with no live session) opened a
floating "WORKER REVIEW MODE" window whose fallback text claimed the
session was "no longer active in tmux" — even though no such run ever
existed — and showed a meaningless `git status` of the cwd (/tmp).

Expected behavior:
- a run name unknown to both live tmux and `pix runs` history fails
  loud with "no such run" and never opens a window;
- a genuinely exited (historical) run still opens the review window,
  but says the run *ended* and shows the run's own workdir, not the
  caller's cwd.
"""
import os
import sys
import unittest
from unittest.mock import patch

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
CLI_SRC = os.path.dirname(AGENT_DIR)
for _p in (CLI_SRC, AGENT_DIR):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, CLI_SRC)
sys.path.append(AGENT_DIR)

from agent import agent


class TestMonitorHudRunExistence(unittest.TestCase):
    def test_spawn_known_dead_run_says_ended(self):
        with patch.object(agent, "find_binary", return_value="/usr/bin/kitty"), \
             patch.object(agent.subprocess, "Popen") as popen:
            popen.return_value.pid = 4242
            pid = agent.spawn_worker_monitor(
                "worker-muse-dead", workdir="~/pixos",
                run_state="ended")
            self.assertEqual(pid, 4242)
            cmd = popen.call_args[0][0]
            script = cmd[-1]
            self.assertIn("has ended", script)
            self.assertNotIn("no longer active in tmux", script)

    def test_spawn_unknown_run_refuses_window(self):
        with patch.object(agent, "find_binary", return_value="/usr/bin/kitty"), \
             patch.object(agent.subprocess, "Popen") as popen:
            pid = agent.spawn_worker_monitor(
                "worker-muse-typo", workdir="~/pixos",
                run_state="unknown")
            self.assertIsNone(pid)
            popen.assert_not_called()

    def test_attach_unknown_run_fails_without_window(self):
        with patch.object(agent, "get_all_runs", return_value=[]), \
             patch.object(agent, "focus_worker_window") as focus, \
             patch.object(agent, "spawn_worker_monitor") as spawn:
            with self.assertRaises(SystemExit):
                agent.attach_run("worker-muse-typo", gui=True)
            focus.assert_not_called()
            spawn.assert_not_called()

    def test_attach_historical_run_opens_review(self):
        run = {"run_id": "r1", "session": "sess1", "socket": "agy",
               "is_live": False, "cwd": "~/pixos"}

        def _runs(include_history=False):
            return [run] if include_history else []

        with patch.object(agent, "get_all_runs", side_effect=_runs), \
             patch.object(agent, "focus_worker_window",
                          return_value=False), \
             patch.object(agent, "spawn_worker_monitor",
                          return_value=123) as spawn:
            agent.attach_run("sess1", gui=True)
            spawn.assert_called_once()
            _, kwargs = spawn.call_args
            self.assertEqual(kwargs.get("run_state"), "ended",
                             msg=str(spawn.call_args))

    def test_review_fallback_avoids_bare_tmp_workdir(self):
        with patch.object(agent, "find_binary", return_value="/usr/bin/kitty"), \
             patch.object(agent.subprocess, "Popen") as popen:
            popen.return_value.pid = 4242
            agent.spawn_worker_monitor("sess1", workdir="/tmp",
                                       run_state="ended")
            script = popen.call_args[0][0][-1]
            self.assertNotIn("Checking repository status in /tmp", script)


if __name__ == "__main__":
    unittest.main()
