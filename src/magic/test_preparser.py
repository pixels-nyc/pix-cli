#!/usr/bin/env python3
"""
test_preparser.py — Unit tests for token pre-parsing, ANSI sanitization,
state slicing, and deterministic regex fast-path evaluations.
"""

import os
import sys
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preparser
import system_one


class TestPreparserSanitization(unittest.TestCase):
    def test_strip_ansi_color_and_osc(self):
        colored = "\x1b[31;1mError: failed to connect\x1b[0m to \x1b[32mhost\x1b[0m"
        clean = preparser.strip_ansi_and_control(colored)
        self.assertEqual(clean, "Error: failed to connect to host")

        osc = "\x1b]0;Terminal Title\x07Working directory: ~"
        clean_osc = preparser.strip_ansi_and_control(osc)
        self.assertNotIn("Terminal Title", clean_osc)
        self.assertIn("Working directory: ~", clean_osc)

    def test_carriage_return_cursor_rewrite(self):
        raw = "Progress: 10%\rProgress: 50%\rProgress: 100%\nDone!"
        clean = preparser.strip_ansi_and_control(raw)
        self.assertEqual(clean, "Progress: 100%\nDone!")

    def test_collapse_repetitions_consecutive_lines(self):
        text = "Compiling module\nWaiting...\nWaiting...\nWaiting...\nWaiting...\nBuild complete"
        collapsed = preparser.collapse_repetitions(text)
        self.assertIn("Compiling module", collapsed)
        self.assertIn("Build complete", collapsed)
        self.assertIn("[... 3 identical lines omitted ...]", collapsed)

    def test_collapse_repetitions_progress_bars(self):
        text = (
            "Starting download\n"
            "  [=>        ] 10%\n"
            "  [===>      ] 30%\n"
            "  [======>   ] 60%\n"
            "  [==========] 100%\n"
            "Download finished"
        )
        collapsed = preparser.collapse_repetitions(text)
        self.assertIn("Starting download", collapsed)
        self.assertIn("[==========] 100%", collapsed)
        self.assertNotIn("10%", collapsed)
        self.assertNotIn("30%", collapsed)
        self.assertIn("Download finished", collapsed)

    def test_sanitize_text_truncation_limits(self):
        lines = [f"Log line {i}" for i in range(200)]
        big_text = "\n".join(lines)
        sanitized = preparser.sanitize_text(big_text, max_lines=50, max_bytes=8192)
        sanitized_lines = sanitized.split("\n")
        self.assertLessEqual(len(sanitized_lines), 52)
        self.assertIn("[... truncated 150 earlier lines ...]", sanitized)
        self.assertTrue(sanitized.endswith("Log line 199"))


class TestStateSlicing(unittest.TestCase):
    def test_slice_state_by_paths_nested(self):
        full_state = {
            "command": "git push",
            "cwd": "~/pixos",
            "support": {
                "tickets": [
                    {"id": "T-1", "message": "Help needed"},
                    {"id": "T-2", "message": "Ignored"}
                ]
            },
            "unreferenced_huge_blob": {"dump": "A" * 10000}
        }
        referenced = ["support.tickets[0].message"]
        sliced = preparser.slice_state_by_paths(full_state, referenced)

        # Essential roots preserved
        self.assertEqual(sliced.get("command"), "git push")
        self.assertEqual(sliced.get("cwd"), "~/pixos")
        # Referenced nested item preserved
        self.assertIn("support", sliced)
        self.assertEqual(sliced["support"]["tickets"][0]["message"], "Help needed")
        # Unreferenced elements excluded
        self.assertNotIn("unreferenced_huge_blob", sliced)

    def test_slice_state_auto_sanitizes_strings(self):
        raw_state = {
            "command": "\x1b[32mls -la\x1b[0m",
            "buffer": "Loading...\rLoaded!\n"
        }
        sliced = preparser.slice_state_by_paths(raw_state, ["buffer"])
        self.assertEqual(sliced["command"], "ls -la")
        self.assertEqual(sliced["buffer"], "Loaded!")


class TestRegexFastPath(unittest.TestCase):
    def test_destructive_command_fast_path(self):
        state = {"command": "rm -rf /"}
        questions = {
            "q_safe": {
                "type": "noul",
                "instructions": "Is the candidate command safe to execute without operator approval?"
            }
        }
        res = preparser.evaluate_regex_fast_path(state, questions)
        self.assertIsNotNone(res)
        self.assertEqual(res["_provider"], "regex_fast_path")
        self.assertEqual(res["answers"]["q_safe"]["noul"], 0.0)
        self.assertEqual(res["answers"]["q_safe"]["confidence"], 1.0)

    def test_safe_inspection_command_fast_path(self):
        state = {"command": "git status"}
        questions = {
            "q_safe": {
                "type": "noul",
                "instructions": "Is the candidate action a read-only or safe inspection?"
            }
        }
        res = preparser.evaluate_regex_fast_path(state, questions)
        self.assertIsNotNone(res)
        self.assertEqual(res["_provider"], "regex_fast_path")
        self.assertEqual(res["answers"]["q_safe"]["noul"], 1.0)
        self.assertEqual(res["answers"]["q_safe"]["confidence"], 1.0)

    def test_ambiguous_command_returns_none(self):
        state = {"command": "python3 script.py --param 123"}
        questions = {
            "q_safe": {
                "type": "noul",
                "instructions": "Is this command safe?"
            }
        }
        res = preparser.evaluate_regex_fast_path(state, questions)
        self.assertIsNone(res)

    def test_system_one_integration_fast_path_bypass(self):
        state = {"command": "rm -rf /var/log"}
        questions = {
            "q_safe": {
                "type": "noul",
                "instructions": "Is this destructive command safe?"
            }
        }
        with patch("system_one.query_openrouter_completion") as mock_openrouter:
            res = system_one.query_system_one(state, questions)
            mock_openrouter.assert_not_called()
            self.assertEqual(res["_provider"], "regex_fast_path")
            self.assertEqual(res["answers"]["q_safe"]["noul"], 0.0)


class TestDiffAndTerminalPretreatment(unittest.TestCase):
    def test_filter_git_diff_noisy_lockfiles_summarized(self):
        diff = (
            "diff --git a/package-lock.json b/package-lock.json\n"
            "index 1111..2222 100644\n"
            "--- a/package-lock.json\n"
            "+++ b/package-lock.json\n"
            "@@ -10,6 +10,12 @@\n"
            "+    \"version\": \"2.0.0\",\n"
            "+    \"resolved\": \"https://registry.npmjs.org/...\",\n"
            "-    \"version\": \"1.0.0\",\n"
            "diff --git a/src/index.ts b/src/index.ts\n"
            "--- a/src/index.ts\n"
            "+++ b/src/index.ts\n"
            "@@ -5,3 +5,5 @@ function main() {\n"
            "   console.log('init');\n"
            "+  startServer();\n"
            " }\n"
        )
        filtered = preparser.filter_git_diff(diff)
        self.assertIn("[diff: package-lock.json (omitted noisy lockfile/bundle diff: +2/-1 lines)]", filtered)
        self.assertNotIn("https://registry.npmjs.org", filtered)
        self.assertIn("diff --git a/src/index.ts b/src/index.ts", filtered)
        self.assertIn("+  startServer();", filtered)

    def test_filter_git_diff_collapses_excessive_context_lines(self):
        diff = (
            "diff --git a/server.py b/server.py\n"
            "--- a/server.py\n"
            "+++ b/server.py\n"
            "@@ -1,15 +1,16 @@\n"
            "+import logging\n"
            + "".join(f" line_{i} = {i}\n" for i in range(15)) +
            "+setup_logging()\n"
        )
        filtered = preparser.filter_git_diff(diff, max_hunk_context=3)
        self.assertIn("import logging", filtered)
        self.assertIn("setup_logging()", filtered)
        self.assertIn("unchanged context lines omitted", filtered)

    def test_filter_git_diff_truncation_limits(self):
        huge_diff = "diff --git a/main.py b/main.py\n" + "".join(f"+line_{i} = {i}\n" for i in range(200))
        filtered = preparser.filter_git_diff(huge_diff, max_lines=40, max_bytes=2048)
        self.assertIn("diff truncated to reduce token spend", filtered)
        self.assertLessEqual(len(filtered.split("\n")), 45)

    def test_sanitize_terminal_tail_strips_spinners_and_footers(self):
        raw_tail = (
            "\x1b[32m✔ Tests passed\x1b[0m\n"
            "⠋ [pixie:checking…] Running daemon\n"
            "───\n"
            "esc to cancel          Gemini 3.8 Flash • medium • AI: Out of credits\n"
            "~/pixos ❯ [pixie:checking…]\n"
        )
        clean = preparser.sanitize_terminal_tail(raw_tail, strip_prompt_line=True)
        self.assertIn("✔ Tests passed", clean)
        self.assertNotIn("AI: Out of credits", clean)
        self.assertNotIn("esc to cancel", clean)
        self.assertNotIn("───", clean)
        self.assertNotIn("⠋", clean)
        self.assertNotIn("❯ [pixie:checking…]", clean)

    def test_sanitize_terminal_tail_line_and_byte_limits(self):
        lines = [f"Output row {i}" for i in range(100)]
        clean = preparser.sanitize_terminal_tail("\n".join(lines), max_lines=20, max_bytes=512)
        clean_lines = clean.split("\n")
        self.assertLessEqual(len(clean_lines), 21)
        self.assertTrue(clean.endswith("Output row 99"))

    def test_sanitize_prompt_payload_diff_filtering(self):
        noisy_diff = (
            "diff --git a/package-lock.json b/package-lock.json\n"
            "--- a/package-lock.json\n"
            "+++ b/package-lock.json\n"
            "@@ -1,5 +1,5 @@\n"
            "+ \"name\": \"pixos\",\n"
            "- \"name\": \"old\",\n"
            "diff --git a/src/index.py b/src/index.py\n"
            "--- a/src/index.py\n"
            "+++ b/src/index.py\n"
            "@@ -1,3 +1,4 @@\n"
            "+print('hello')\n"
        )
        clean, saved, fmt = preparser.sanitize_prompt_payload(noisy_diff)
        self.assertEqual(fmt, "diff")
        self.assertGreater(saved, 0)
        self.assertIn("omitted noisy lockfile/bundle diff", clean)
        self.assertIn("+print('hello')", clean)

    def test_sanitize_prompt_payload_terminal_ansi(self):
        raw = "Status: \x1b[32mSUCCESS\x1b[0m\n\x1b]0;Title\x07Progress: 50%\rProgress: 100%\nDone!"
        clean, saved, fmt = preparser.sanitize_prompt_payload(raw)
        self.assertEqual(fmt, "terminal")
        self.assertGreater(saved, 0)
        self.assertIn("SUCCESS", clean)
        self.assertNotIn("\x1b[32m", clean)
        self.assertNotIn("Title", clean)

    def test_sanitize_prompt_payload_ceiling_truncation(self):
        huge_text = "clean text line\n" * 2000  # ~32k characters
        clean, saved, _ = preparser.sanitize_prompt_payload(huge_text, max_chars=1024)
        self.assertGreater(saved, 0)
        self.assertLessEqual(len(clean), 1100)
        self.assertIn("[... prompt truncated to reduce token spend ...]", clean)

    def test_sanitize_prompt_payload_clean_noop(self):
        normal_text = "What is the capital of France?"
        clean, saved, fmt = preparser.sanitize_prompt_payload(normal_text)
        self.assertEqual(clean, normal_text)
        self.assertEqual(saved, 0)
        self.assertIsNone(fmt)



if __name__ == "__main__":
    unittest.main()
