#!/usr/bin/env python3
"""test_agent_screen_delta.py — Tests for Layer 0 Activity & Work Delta Sensor."""

import time
import unittest
from unittest.mock import patch, MagicMock

import sys
import os

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
CLI_SRC = os.path.dirname(CURRENT_DIR)
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)
if CLI_SRC not in sys.path:
    sys.path.insert(0, CLI_SRC)

from agent_screen_delta import (
    clean_ansi,
    SessionDeltaTracker,
    analyze_pane_activity,
)


class TestAgentScreenDelta(unittest.TestCase):

    def test_clean_ansi(self):
        raw = "\x1b[32mSuccess\x1b[0m: Done\r\n"
        self.assertEqual(clean_ansi(raw), "Success: Done\r\n")

    def test_activity_state_transitions(self):
        tracker = SessionDeltaTracker()
        sess = "test-sess"

        # 1. First emission -> STREAMING
        text1 = "Compiling project...\nBuilding module 1/5\n"
        res1 = tracker.update(sess, text1)
        self.assertEqual(res1["state"], "STREAMING")

        # 2. Text changes -> STREAMING
        text2 = "Compiling project...\nBuilding module 2/5\n"
        res2 = tracker.update(sess, text2)
        self.assertEqual(res2["state"], "STREAMING")

        # 3. Text settles with interactive prompt marker -> INPUT_SETTLED
        text3 = (
            "Build complete.\n"
            "Do you want to run tests?\n"
            "  1. (Recommended) Run full test suite\n"
            "  2. Skip\n"
            "Select [1..2]: "
        )
        # First update with text3
        tracker.update(sess, text3)
        # Advance time by 200ms
        tracker._sessions[sess]["last_change_ts"] -= 0.25
        res3 = tracker.update(sess, text3)
        self.assertEqual(res3["state"], "INPUT_SETTLED")
        self.assertTrue(res3["has_prompt"])

        # 4. Text settles with errors for >8s -> STALLED
        text4 = (
            "Error: module 'foo' not found\n"
            "Traceback (most recent call last):\n"
            "  File 'main.py', line 12, in <module>\n"
        )
        tracker.update(sess, text4)
        tracker._sessions[sess]["last_change_ts"] -= 9.0
        res4 = tracker.update(sess, text4)
        self.assertEqual(res4["state"], "STALLED")
        self.assertTrue(res4["has_errors"])


if __name__ == "__main__":
    unittest.main()
