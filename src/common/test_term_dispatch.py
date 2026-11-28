#!/usr/bin/env python3
"""Tests for tmux dispatch in common.term_dispatch (Phase 2).

Pins command construction (no live tmux needed) plus session-exists
probing via a stubbed subprocess. Live session create/kill is owned
by agent.work_tmux tests in cli/src/agent/test_agent.py.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

COMMON_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(COMMON_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from common import term_dispatch as td


class TestBuildTmuxCommand(unittest.TestCase):
    def test_basic_detached_session(self):
        args = td.build_tmux_command("pix-wt-demo", Path("/tmp/x"))
        self.assertEqual(args[:5], ["tmux", "new-session", "-d", "-s",
                                    "pix-wt-demo"])
        self.assertIn("-c", args)
        self.assertIn(str(Path("/tmp/x").resolve()), args)

    def test_harness_session_name(self):
        self.assertEqual(td.work_harness_session("demo"), "pix-wt-demo")
        self.assertEqual(td.work_harness_session("w-t1"), "pix-wt-w-t1")

    def test_cmd_appended(self):
        args = td.build_tmux_command("s", Path("/tmp"),
                                     cmd=["agent spawn muse --dir /tmp/x"])
        self.assertEqual(args[-1], "agent spawn muse --dir /tmp/x")

    def test_bad_name_raises(self):
        with self.assertRaises(ValueError):
            td.build_tmux_command("///", Path("/tmp"))


class TestTmuxSessionExists(unittest.TestCase):
    def test_exists_true(self):
        with patch.object(td.subprocess, "run") as m:
            m.return_value.returncode = 0
            self.assertTrue(td.tmux_session_exists("s"))
            cmd = m.call_args[0][0]
            self.assertEqual(cmd[:3], ["tmux", "has-session", "-t"])

    def test_exists_false(self):
        with patch.object(td.subprocess, "run") as m:
            m.return_value.returncode = 1
            self.assertFalse(td.tmux_session_exists("s"))

    def test_tmux_missing_is_false(self):
        with patch.object(td.subprocess, "run",
                          side_effect=FileNotFoundError("tmux")):
            self.assertFalse(td.tmux_session_exists("s"))


if __name__ == "__main__":
    unittest.main()
