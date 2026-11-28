#!/usr/bin/env python3
"""test_tui_nav.py — focused tests for the shared tui_nav library."""

import sys
import unittest
from pathlib import Path

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common.tui_nav import (
    LineEditor,
    delete_word_left,
    delete_word_right,
    kill_to_start,
    resolve_escape,
    word_left,
    word_right,
)


class TestWordBounds(unittest.TestCase):
    def test_word_jump_accuracy(self):
        text = "hello, world! foo-bar_baz"
        pos = len(text)
        pos = word_left(text, pos)
        self.assertEqual(text[pos:], "bar_baz")
        pos = word_left(text, pos)
        self.assertEqual(text[pos:], "foo-bar_baz")
        pos = 0
        pos = word_right(text, pos)
        self.assertEqual(text[:pos], "hello")
        pos = word_right(text, pos)
        self.assertEqual(text[:pos], "hello, world")

    def test_clamps_never_raise(self):
        self.assertEqual(word_left("", 0), 0)
        self.assertEqual(word_right("", 0), 0)
        self.assertEqual(word_left("   ", 3), 0)
        self.assertEqual(word_right("   ", 0), 3)
        self.assertEqual(word_left("x", 0), 0)
        self.assertEqual(word_right("x", 1), 1)
        self.assertEqual(word_left("ab", 99), 0)
        self.assertEqual(word_right("ab", -5), 2)

    def test_deletes(self):
        t, c = delete_word_left("hello world", 11)
        self.assertEqual((t, c), ("hello ", 6))
        t, c = delete_word_left("hello world", 0)
        self.assertEqual((t, c), ("hello world", 0))
        t, c = delete_word_right("hello world", 6)
        self.assertEqual((t, c), ("hello ", 6))
        t, c = kill_to_start("hello world", 6)
        self.assertEqual((t, c), ("world", 0))


class TestResolveEscape(unittest.TestCase):
    def test_post_esc_tails(self):
        # Bytes AFTER the consumed ESC — never with a leading 27.
        self.assertEqual(resolve_escape([91, 49, 59, 53, 68]), "word_left")
        self.assertEqual(resolve_escape([91, 49, 59, 53, 67]), "word_right")
        self.assertEqual(resolve_escape([98]), "word_left")
        self.assertEqual(resolve_escape([102]), "word_right")
        self.assertEqual(resolve_escape([100]), "delete_word_right")
        self.assertEqual(resolve_escape([127]), "delete_word_left")
        self.assertIsNone(resolve_escape([27, 91, 49, 59, 53, 68]))
        self.assertIsNone(resolve_escape([91, 65]))

    def test_line_editor(self):
        ed = LineEditor(text="hello world", cursor=11)
        ed.handle_escape([91, 49, 59, 53, 68])
        self.assertEqual(ed.cursor, 6)
        ed.handle_key(1)
        self.assertEqual(ed.cursor, 0)
        ed.handle_key(5)
        self.assertEqual(ed.cursor, 11)


if __name__ == "__main__":
    unittest.main()
