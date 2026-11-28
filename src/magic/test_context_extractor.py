#!/usr/bin/env python3
"""Unit tests for Unified Context Extractor (src/magic/context_extractor.py)."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from context_extractor import (
    strip_ansi,
    capture_tmux_pane,
    capture_gate_buffer,
    find_session_transcript,
    extract_recent_transcript_steps,
    extract_gate_context,
)


class ContextExtractorTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="ctx-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_strip_ansi(self):
        colored = "\x1B[31mError:\x1B[0m something went wrong \x1B[1mfailed\x1B[0m"
        clean = strip_ansi(colored)
        self.assertEqual(clean, "Error: something went wrong failed")

    def test_capture_tmux_pane_missing(self):
        with patch("context_extractor.resolve_tmux_target", return_value=None), \
             patch("context_extractor.subprocess.run",
                   return_value=MagicMock(returncode=1, stdout="")):
            is_alive, buf = capture_tmux_pane("nonexistent-test-session-xyz")
        self.assertFalse(is_alive)
        self.assertEqual(buf, "")

    def test_extract_recent_transcript_steps(self):
        t_path = Path(self.tmp_dir) / "sample_session.jsonl"
        steps_data = [
            {"step_index": 1, "type": "USER_INPUT", "content": "Fix bug in auth"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
        ]
        with open(t_path, "w", encoding="utf-8") as f:
            for s in steps_data:
                f.write(json.dumps(s) + "\n")

        steps = extract_recent_transcript_steps(t_path, max_steps=2)
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["step"], 2)
        self.assertEqual(steps[1]["step"], 3)
        self.assertEqual(steps[1]["tool"], "run_command")

    def test_extract_gate_context_structure(self):
        with patch("context_extractor.capture_tmux_pane",
                   return_value=(False, "")):
            state = extract_gate_context(
                session_name="dev-agent-1",
                gate_summary="Allow git push?",
                gate_body="Branch main is protected",
                command="git push origin main"
            )
        self.assertIn("gate", state)
        self.assertIn("terminal", state)
        self.assertIn("history", state)
        self.assertEqual(state["gate"]["summary"], "Allow git push?")
        self.assertEqual(state["gate"]["command"], "git push origin main")
        self.assertIsInstance(state["terminal"]["is_alive"], bool)
        self.assertIsInstance(state["history"]["recent_actions"], list)

    def test_regex_preparsing_files_and_errors(self):
        from context_extractor import extract_file_references, extract_errors_from_text
        text = "FAILED tests/unit/test_auth.py:20 AssertionError: token expired\nSaved to src/auth/token.py"
        files = extract_file_references(text, tool_args={"TargetFile": "src/config/keys.json"})
        errors = extract_errors_from_text(text)
        self.assertIn("tests/unit/test_auth.py", files)
        self.assertIn("src/auth/token.py", files)
        self.assertIn("src/config/keys.json", files)
        self.assertTrue(any("AssertionError: token expired" in e for e in errors))

    def test_compact_transcript_state_reduction_and_roles(self):
        from context_extractor import compact_transcript_state
        t_path = Path(self.tmp_dir) / "test_session.jsonl"
        events = [
            {"type": "USER_INPUT", "content": "Deploy billing updates"},
            {"type": "PLANNER_RESPONSE", "content": "Checking status", "tool_calls": [{"name": "read_file", "arguments": {"path": "src/billing.py"}}]},
            {"type": "TOOL_OUTPUT", "content": "Error: connection refused to port 5432"},
            {"type": "PLANNER_RESPONSE", "content": "Opening fallback"},
            {"type": "USER_INPUT", "content": "Retry with port 5433"}
        ]
        with open(t_path, "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")

        with patch("context_extractor.find_session_transcript", return_value=t_path), \
             patch("context_extractor.capture_tmux_pane", return_value=(True, "Terminal buffer")):
            compacted = compact_transcript_state("test_session", max_turns=3)

        self.assertEqual(compacted["task"]["initial_prompt"], "Deploy billing updates")
        self.assertEqual(compacted["task"]["latest_directive"], "Retry with port 5433")
        self.assertIn("src/billing.py", compacted["context"]["modified_files"])
        self.assertTrue(any("connection refused" in err for err in compacted["context"]["active_errors"]))
        self.assertIn("read_file", compacted["context"]["touched_tools"])
        self.assertEqual(len(compacted["trace"]["recent_turns"]), 3)
        self.assertEqual(compacted["trace"]["recent_turns"][-1]["role"], "user_directive")
        self.assertTrue(compacted["provenance"]["token_reduction_ratio"] > 0)


class ResolverRoutingTests(unittest.TestCase):
    """capture_tmux_pane must share auto's socket resolution (single choke
    point), falling back to the legacy default-socket path on misses."""

    def _ok_proc(self, stdout=""):
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = stdout
        return proc

    def test_resolver_hit_uses_resolved_socket(self):
        with patch("context_extractor.resolve_tmux_target",
                   return_value=("muse", "main")) as mock_resolve, \
             patch("context_extractor.tmux_cmd") as mock_cmd, \
             patch("subprocess.run") as mock_run:
            mock_cmd.side_effect = [
                self._ok_proc(), self._ok_proc("\x1b[32mhello\x1b[0m")]
            is_alive, buf = capture_tmux_pane("main", tail_lines=30)
        mock_resolve.assert_called_once_with("main", strict=True)
        self.assertTrue(is_alive)
        self.assertEqual(buf, "hello")
        mock_cmd.assert_any_call("muse", ["has-session", "-t", "main"])
        mock_cmd.assert_any_call(
            "muse", ["capture-pane", "-p", "-t", "main", "-S", "-30"])
        mock_run.assert_not_called()

    def test_resolver_miss_falls_back_to_default_socket(self):
        has_proc = self._ok_proc()
        cap_proc = self._ok_proc("legacy-buffer")
        with patch("context_extractor.resolve_tmux_target",
                   return_value=None), \
             patch("context_extractor.tmux_cmd") as mock_cmd, \
             patch("subprocess.run",
                   side_effect=[has_proc, cap_proc]) as mock_run:
            is_alive, buf = capture_tmux_pane("tmux-crash")
        self.assertTrue(is_alive)
        self.assertEqual(buf, "legacy-buffer")
        mock_cmd.assert_not_called()
        mock_run.assert_any_call(
            ["tmux", "has-session", "-t", "tmux-crash"],
            capture_output=True, text=True, timeout=2.0)

    def test_resolver_unavailable_uses_legacy(self):
        has_proc = self._ok_proc()
        cap_proc = self._ok_proc("legacy-buffer")
        with patch("context_extractor.resolve_tmux_target", None), \
             patch("subprocess.run",
                   side_effect=[has_proc, cap_proc]):
            is_alive, buf = capture_tmux_pane("tmux-crash")
        self.assertTrue(is_alive)
        self.assertEqual(buf, "legacy-buffer")

    def test_missing_session_stays_false(self):
        miss = MagicMock()
        miss.returncode = 1
        miss.stdout = ""
        with patch("context_extractor.resolve_tmux_target",
                   return_value=None), \
             patch("subprocess.run", return_value=miss):
            is_alive, buf = capture_tmux_pane("nope")
        self.assertFalse(is_alive)
        self.assertEqual(buf, "")


class GateBufferRoutingTests(unittest.TestCase):
    """capture_gate_buffer routes kitty:/tmux refs; never raises."""

    def test_tmux_ref_delegates_to_tmux_capture(self):
        with patch("context_extractor.capture_tmux_pane",
                   return_value=(True, "buf")) as mock_cap:
            self.assertEqual(capture_gate_buffer("agy/main"), (True, "buf"))
        mock_cap.assert_called_once_with("agy/main", tail_lines=25)

    def test_kitty_ref_uses_unified_capture(self):
        fake_surface = MagicMock()
        fake_surface.capture_pane_unified.return_value = "Allow? [y/n]"
        with patch.dict(sys.modules, {"auto.surface": fake_surface}):
            is_alive, buf = capture_gate_buffer(
                "kitty:1", tail_lines=15, socket_hint="unix:/s1")
        self.assertTrue(is_alive)
        self.assertEqual(buf, "Allow? [y/n]")
        fake_surface.capture_pane_unified.assert_called_once_with(
            "kitty:1", lines=15, socket_override="unix:/s1")

    def test_tmux_hint_qualifies_bare_ref(self):
        with patch("context_extractor.capture_tmux_pane",
                   return_value=(True, "buf")) as mock_cap:
            self.assertEqual(
                capture_gate_buffer("main", socket_hint="agy"), (True, "buf"))
        mock_cap.assert_called_once_with("agy/main", tail_lines=25)

    def test_kitty_empty_buffer_is_not_alive(self):
        fake_surface = MagicMock()
        fake_surface.capture_pane_unified.return_value = "  \n "
        with patch.dict(sys.modules, {"auto.surface": fake_surface}):
            self.assertEqual(capture_gate_buffer("kitty:2"), (False, ""))

    def test_kitty_without_surface_lib_is_not_alive(self):
        with patch.dict(sys.modules, {"auto.surface": None,
                                      "src.auto.surface": None}):
            self.assertEqual(capture_gate_buffer("kitty:3"), (False, ""))

    def test_empty_ref_is_not_alive(self):
        self.assertEqual(capture_gate_buffer(""), (False, ""))


if __name__ == "__main__":
    unittest.main()
