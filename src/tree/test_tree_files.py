#!/usr/bin/env python3
"""Headless tests for trix files-mode key handling + submit paths.

Loads tree_navigator with FleetTreeState stubbed (no tmux/remote), then
drives every files-mode key and input submit on a tmp fixture. Hermetic:
tmp dirs only, opener/clipboard/paste side effects mocked or tmp-scoped.
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

NAV_PATH = CLI_SRC / "magic" / "tree_navigator.py"
spec = importlib.util.spec_from_file_location("tree_navigator_files_test", str(NAV_PATH))
tn = importlib.util.module_from_spec(spec)
sys.modules["tree_navigator_files_test"] = tn
spec.loader.exec_module(tn)

from tree.workdir import WorkdirState  # noqa: E402


class _StubState:
    def stop(self):
        pass


class _StubStream:
    def __init__(self, *a, **k):
        pass


def make_nav(root: str):
    with patch.object(tn, "FleetTreeState", lambda include_remote=True: _StubState()), \
         patch.object(tn, "PaneStreamManager", _StubStream):
        nav = tn.TreeNavigatorTUI(include_remote=False, files_root=root)
    assert nav.files_mode, "files_root did not enable files mode"
    assert nav.files_wd is not None and nav.files_wd.cwd == root
    return nav


class FilesKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tree-files-"))
        (self.tmp / "docs").mkdir()
        (self.tmp / "src").mkdir()
        (self.tmp / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (self.tmp / "README.md").write_text("hi\n", encoding="utf-8")
        self.nav = make_nav(str(self.tmp))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def entries(self):
        return [e.name for e in self.nav._files_entries()]

    def test_toggle_roundtrip(self):
        self.nav.files_toggle()
        self.assertFalse(self.nav.files_mode)
        self.nav.files_toggle()
        self.assertTrue(self.nav.files_mode)

    def test_hjkl_enter_leave(self):
        self.nav.files_handle_key("j")
        self.assertEqual(self.nav.files_wd.cursor, 1)
        self.nav.files_handle_key("k")
        self.assertEqual(self.nav.files_wd.cursor, 0)
        self.nav.files_handle_key("j")  # src
        self.nav.files_handle_key("l")
        self.assertTrue(self.nav.files_wd.cwd.endswith("src"))
        self.nav.files_handle_key("h")
        self.assertEqual(self.nav.files_wd.cwd, str(self.tmp))

    def test_G_gg_history(self):
        self.nav.files_handle_key("G")
        self.assertEqual(self.nav.files_wd.cursor, len(self.entries()) - 1)
        self.nav.files_handle_key("g")
        self.assertEqual(self.nav.files_chord, "g")
        self.nav.files_handle_key("g")
        self.assertEqual(self.nav.files_wd.cursor, 0)
        self.nav.files_wd.cursor = 1
        self.nav.files_handle_key("l")
        self.nav.files_handle_key("H")
        self.assertEqual(self.nav.files_wd.cwd, str(self.tmp))
        self.nav.files_handle_key("L")
        self.assertTrue(self.nav.files_wd.cwd.endswith("src"))

    def test_space_yank_paste(self):
        self.nav.files_handle_key(" ")
        self.assertEqual(len(self.nav.files_wd.selected), 1)
        self.nav.files_handle_key("y")
        self.assertFalse(self.nav.files_wd.yank_cut)
        self.assertEqual(len(self.nav.files_wd.yank_paths), 1)
        self.nav.files_handle_key("x")
        self.assertTrue(self.nav.files_wd.yank_cut)
        self.nav.files_handle_key("y")
        self.nav.files_wd.cursor = 0  # docs
        self.nav.files_handle_key("l")
        with patch.dict(os.environ, {"PIXOS_FILE_OPENER": "true"}):
            self.nav.files_handle_key("p")
        pasted = list((self.tmp / "docs").iterdir())
        self.assertEqual(len(pasted), 1)
        self.nav.files_handle_key("h")

    def test_dot_hidden(self):
        (self.tmp / ".h").write_text("x", encoding="utf-8")
        self.assertNotIn(".h", self.entries())
        self.nav.files_handle_key(".")
        self.assertIn(".h", self.entries())
        self.nav.files_handle_key(".")
        self.assertNotIn(".h", self.entries())

    def test_tab_spot_and_scroll(self):
        self.assertFalse(self.nav.fullscreen_preview)
        self.nav.files_handle_key("\t")
        self.assertTrue(self.nav.fullscreen_preview)
        self.nav.files_handle_key("J")
        self.assertEqual(self.nav.preview_scroll, 0)
        self.nav.files_handle_key("K")
        self.assertEqual(self.nav.preview_scroll, 5)
        self.nav.files_handle_key("J")
        self.assertEqual(self.nav.preview_scroll, 0)
        self.nav.files_handle_key("\t")
        self.assertFalse(self.nav.fullscreen_preview)

    def test_esc_ladder(self):
        self.nav.files_chord = "g"
        self.nav.files_handle_key("\x1b")
        self.assertEqual(self.nav.files_chord, "")
        self.nav.files_filter = "x"
        self.nav.files_handle_key("\x1b")
        self.assertEqual(self.nav.files_filter, "")
        self.nav.files_handle_key("\x1b")
        self.assertFalse(self.nav.files_mode)

    def test_help_and_q(self):
        self.nav.files_handle_key("?")
        self.assertTrue(self.nav.files_help_open)
        self.nav.files_handle_key("?")  # repeat keeps help open (no flicker)
        self.assertTrue(self.nav.files_help_open)
        self.nav.files_handle_key("a")
        self.assertFalse(self.nav.files_help_open)
        self.nav.files_handle_key("q")
        self.assertFalse(self.nav.files_mode)

    def test_burst_multichar(self):
        self.nav.files_wd.cursor = 0
        self.nav.handle_key("jj")
        self.assertEqual(self.nav.files_wd.cursor, 2)
        self.nav.handle_key("kk")
        self.assertEqual(self.nav.files_wd.cursor, 0)

    def test_filter_submit_and_clear(self):
        self.nav.input_buf = "filter:READ"
        self.assertTrue(self.nav._files_submit_input())
        self.assertEqual(self.nav.files_filter, "READ")
        self.assertEqual(self.entries(), ["README.md"])
        self.nav.input_buf = "filter:"
        self.assertTrue(self.nav._files_submit_input())
        self.assertEqual(self.nav.files_filter, "")

    def test_new_and_rename_submit(self):
        self.nav.input_buf = "new:made.txt"
        self.assertTrue(self.nav._files_submit_input())
        self.assertTrue((self.tmp / "made.txt").exists())
        self.nav.input_buf = "new:sub/dir/"
        self.assertTrue(self.nav._files_submit_input())
        self.assertTrue((self.tmp / "sub" / "dir").is_dir())
        self.nav.files_filter = "made.txt"
        self.nav.files_wd.cursor = 0
        hov = self.nav._files_hovered()
        self.assertIsNotNone(hov)
        self.assertEqual(hov.name, "made.txt")
        self.nav.input_buf = "rename:renamed.txt"
        self.assertTrue(self.nav._files_submit_input())
        self.assertTrue((self.tmp / "renamed.txt").exists())
        self.assertFalse((self.tmp / "made.txt").exists())
        self.nav.files_filter = ""

    def test_files_jump_submit(self):
        sub = self.tmp / "src"
        self.nav.input_buf = f":files {sub}"
        self.assertTrue(self.nav._files_submit_input())
        self.assertEqual(self.nav.files_wd.cwd, str(sub))
        self.nav.input_buf = ":files /nonexistent-xyz"
        self.assertTrue(self.nav._files_submit_input())
        self.assertEqual(self.nav.files_wd.cwd, str(sub))

    def test_unhandled_submit_passthrough(self):
        self.nav.input_buf = "echo hi"
        self.assertFalse(self.nav._files_submit_input())

    def test_open_uses_opener(self):
        with patch.dict(os.environ, {"PIXOS_FILE_OPENER": "true"}):
            with patch("subprocess.Popen") as pop:
                self.nav.files_handle_key("o")
                pop.assert_called_once()
                self.assertIn("Opened", self.nav.status_message)

    def test_filtered_hover_matches_listing(self):
        self.nav.files_filter = "README"
        self.nav.files_wd.cursor = 0
        hov = self.nav._files_hovered()
        self.assertIsNotNone(hov)
        self.assertEqual(hov.name, "README.md")
        self.assertEqual([e.name for e in self.nav._files_entries()], ["README.md"])
        self.nav.files_filter = ""

    def test_trash_and_delete(self):
        trash_home = Path(tempfile.mkdtemp(prefix="tree-trash-home-"))
        self.addCleanup(shutil.rmtree, trash_home, True)
        target = self.tmp / "README.md"
        self.nav.files_filter = "README"
        self.nav.files_wd.cursor = 0
        with patch.dict(os.environ, {"HOME": str(trash_home)}):
            with patch("pathlib.Path.home", return_value=trash_home):
                self.nav.files_handle_key("d")
        self.assertFalse(target.exists())
        self.assertTrue((trash_home / ".local" / "share" / "Trash" / "files" / "README.md").exists())
        self.nav.files_filter = ""
        victim = self.tmp / "gone.txt"
        victim.write_text("x", encoding="utf-8")
        self.nav.files_filter = "gone"
        self.nav.files_wd.cursor = 0
        self.nav.files_handle_key("D")
        self.assertFalse(victim.exists())
        self.nav.files_filter = ""

    def test_render_files_view_smoke(self):
        lines = []
        self.nav._render_files_view(lines, 120, 36, 32)
        text = "\n".join(tn.strip_ansi(line) for line in lines)
        self.assertIn("trix files", text)
        self.assertIn("README.md", text)
        self.assertIn("src", text)

    def test_render_spot_smoke(self):
        self.nav.fullscreen_preview = True
        lines = []
        self.nav._render_files_spot(lines, 120, 36, 32)
        text = "\n".join(tn.strip_ansi(line) for line in lines)
        self.assertIn("SPOT", text)


if __name__ == "__main__":
    unittest.main()
