#!/usr/bin/env python3
"""test_interview_state_forwarding.py — Auto-forward armed queued text on settled TUI states.

Interview/haults TUI states report settled panes as "static" (idle:
forward the armed prompt) or "finished" (turn-complete: disarm the
queue). This suite pins the forwarding contract through the sweep
firing path:

- "static" normalizes to "idle" and fires the armed nudge exactly once.
- "finished" normalizes to "completed" and disarms without injecting.
- "running" (and unknown) never forwards: the arm survives, no send.
"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_auto
import agent_auto_base


class TestInterviewStateForwarding(unittest.TestCase):
    def setUp(self):
        self._orig_state = agent_auto_base.STATE_FILE
        self._orig_fallback = agent_auto_base.FALLBACK_STATE_FILE
        agent_auto.save_auto_state({})

    def tearDown(self):
        agent_auto_base.STATE_FILE = self._orig_state
        agent_auto_base.FALLBACK_STATE_FILE = self._orig_fallback

    def _arm(self, key="agy:s2"):
        st = agent_auto.get_auto_state()
        st.setdefault("pending_nudges", {})[key] = {
            "armed_at": __import__("time").time(), "session": "s2",
            "socket": "agy", "harness": "muse", "conv": "",
            "window_id": None, "explicit": True, "pane_id": "",
        }
        agent_auto.save_auto_state(st)

    def _fire(self, status):
        with patch("agent_auto_capture._capture_agent_text",
                   return_value=("settled", False, "")), \
             patch("agent_auto_verdict._terminal_status",
                   return_value=status), \
             patch("agent_auto_verdict._idle_progress_decision",
                   return_value={"needs_nudge": True, "prompt": "p",
                                 "reason": "settled", "model": "cheap"}), \
             patch("agent_auto_capture._fetch_transcript_excerpt",
                   return_value=""), \
             patch("agent_auto_capture.send_keys_to_session",
                   return_value=True) as mock_send, \
             patch("agent_auto_audit._notify_summary",
                   return_value=True), \
             patch("agent_auto_base._auto_lib") as mock_lib:
            mock_lib.return_value.confirm_text_landed.return_value = True
            fired = agent_auto._fire_armed_nudges()
        return fired, mock_send

    def test_normalize_aliases(self):
        self.assertEqual(
            agent_auto.normalize_forwardable_status("static"), "idle")
        self.assertEqual(
            agent_auto.normalize_forwardable_status("finished"), "completed")
        self.assertEqual(
            agent_auto.normalize_forwardable_status("running"), "running")
        self.assertEqual(
            agent_auto.normalize_forwardable_status("idle"), "idle")

    def test_static_forwards_armed_text(self):
        self._arm()
        fired, mock_send = self._fire("static")
        self.assertEqual(len(fired), 1)
        self.assertTrue(fired[0].get("nudged"))
        mock_send.assert_called_once()
        self.assertEqual(
            agent_auto.get_auto_state().get("pending_nudges", {}), {})

    def test_finished_disarms_without_inject(self):
        self._arm()
        with patch("agent_auto_capture._capture_agent_text",
                   return_value=("done", False, "")), \
             patch("agent_auto_verdict._terminal_status",
                   return_value="finished"), \
             patch("agent_auto_capture.send_keys_to_session") as mock_send:
            fired = agent_auto._fire_armed_nudges()
        self.assertEqual(len(fired), 1)
        self.assertTrue(fired[0].get("disarmed"))
        mock_send.assert_not_called()
        self.assertEqual(
            agent_auto.get_auto_state().get("pending_nudges", {}), {})

    def test_running_never_forwards(self):
        self._arm()
        fired, mock_send = self._fire("running")
        self.assertEqual(fired, [])
        mock_send.assert_not_called()
        self.assertIn("agy:s2",
                      agent_auto.get_auto_state().get("pending_nudges", {}))


if __name__ == "__main__":
    unittest.main()
