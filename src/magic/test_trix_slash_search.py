#!/usr/bin/env python3
"""Tests for '/' interactive search mode in trix tree_navigator."""
import importlib.util
import os
import sys
import unittest
from types import SimpleNamespace

NAV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tree_navigator.py")


def load_nav():
    spec = importlib.util.spec_from_file_location("tree_navigator_slash_test", NAV_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tree_navigator_slash_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeStreamManager:
    def is_vt_streaming(self, *args, **kwargs):
        return False

    def is_streaming(self, *args, **kwargs):
        return False

    def get_lines(self):
        return []


class _FakeState:
    def __init__(self, previews=None):
        self._previews = previews or {}
        self.calls = []

    def capture_pane_preview(self, node, socket, session, pane_id, bypass_cache=False):
        self.calls.append((node, socket, session, pane_id))
        return self._previews.get((node, socket, session, pane_id), "")

    def evaluate_magic(self, *args, **kwargs):
        return {}


class TestTrixSlashSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def setUp(self):
        import tempfile
        self._tmp_prefs = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        self._tmp_prefs.close()
        os.unlink(self._tmp_prefs.name)
        self._old_prefs = os.environ.get("TRIX_SEARCH_PREFS_PATH")
        os.environ["TRIX_SEARCH_PREFS_PATH"] = self._tmp_prefs.name

    def tearDown(self):
        if os.path.exists(self._tmp_prefs.name):
            os.unlink(self._tmp_prefs.name)
        if self._old_prefs is None:
            os.environ.pop("TRIX_SEARCH_PREFS_PATH", None)
        else:
            os.environ["TRIX_SEARCH_PREFS_PATH"] = self._old_prefs

    def _make_tui(self, col1_items, col2_items, previews=None):
        TUI = self.nav.TreeNavigatorTUI
        tui = TUI.__new__(TUI)
        tui.domain = self.nav.DOMAIN_FLEET
        tui.files_mode = False
        tui.input_mode = False
        tui.interact_mode = self.nav.INTERACT_NORMAL
        tui.active_col = 0
        tui.col1_idx = 0
        tui.col1_scroll = 0
        tui.col2_idx = 0
        tui.col2_scroll = 0
        tui.preview_scroll = 0
        tui.fullscreen_preview = False
        tui.search_mode = False
        tui.search_query = ""
        tui.search_matches = []
        tui.search_match_idx = -1
        tui._search_target_line = None
        tui._col3_last_lines = []
        tui._col3_last_avail_h = 10
        tui._col3_search_highlighted = False
        tui._preview_xoff = 0
        tui.status_message = ""
        tui.status_time = 0.0
        tui._dirty = False
        tui.rename_target = None
        tui.instance_guard = None
        tui.move_picker_open = False
        tui.confirm_open = False
        tui.dmenu_open = False
        tui.adopt_modal_open = False
        tui.teleport_modal_open = False
        tui.swarm_modal_open = False
        tui.harness_modal_open = False
        tui.triage_hub_open = False
        tui.arbiter_modal_open = False
        tui.layout_modal_open = False
        tui.magic_modal_open = False
        tui.spawn_modal_open = False
        tui.resurrect_modal_open = False
        tui.msg_modal_open = False
        tui.task_modal_open = False
        tui.output_drawer_open = False
        tui.jump_palette_open = False
        tui._view_palette_open = False
        tui._view_editor_open = False
        tui.classifier_modal_open = False
        tui.classifier_mode = "auto"
        tui.classifier_model = ""
        tui.input_buf = ""
        tui.layout = {"col1_w": 30, "col2_w": 35, "col3_w": 60, "content_h": 14}
        tui._drag_anchor = None
        tui._drag_current = None
        tui.teleport_streaming = False
        tui.resurrecting_in_progress = {}
        tui.resurrecting_logs = {}
        tui.healing_in_progress = {}
        tui.healing_logs = {}
        tui.stream_manager = _FakeStreamManager()
        tui.state = _FakeState(previews=previews)
        tui.set_status = lambda msg: setattr(tui, "status_message", msg)
        tui.mark_dirty = lambda: setattr(tui, "_dirty", True)
        tui._get_col1_items = lambda: col1_items
        tui._get_col2_items = lambda: col2_items
        tui.get_selected_target = lambda: (
            col2_items[tui.col2_idx] if col2_items and 0 <= tui.col2_idx < len(col2_items)
            else (col1_items[tui.col1_idx] if col1_items else None)
        )
        tui._sync_passthrough_tmux_size = lambda *a, **kw: None
        tui._restore_passthrough_tmux_size = lambda *a, **kw: None
        return tui

    def test_enter_and_esc_exit_search_mode(self):
        c1 = [{"type": "socket", "name": "alpha"}, {"type": "socket", "name": "beta"}]
        tui = self._make_tui(c1, [])
        tui.handle_key("/")
        self.assertTrue(tui.search_mode)
        self.assertEqual(tui.interact_mode, self.nav.INTERACT_SEARCH)
        tui.handle_key("\x1b")
        self.assertFalse(tui.search_mode)
        self.assertEqual(tui.interact_mode, self.nav.INTERACT_NORMAL)

    def test_col1_search_enter_and_arrows(self):
        c1 = [
            {"type": "socket", "name": "alpha"},
            {"type": "socket", "name": "worker-one"},
            {"type": "socket", "name": "beta"},
            {"type": "socket", "name": "worker-two"},
        ]
        tui = self._make_tui(c1, [])
        tui.active_col = 0
        tui.handle_key("/")
        for ch in "worker":
            tui.handle_key(ch)
        self.assertEqual(len(tui.search_matches), 2)
        self.assertEqual(tui.col1_idx, 1)

        # Enter advances to next match
        tui.handle_key("\r")
        self.assertEqual(tui.col1_idx, 3)

        # Down wraps to first match
        tui.handle_key("\x1b[B")
        self.assertEqual(tui.col1_idx, 1)

        # Up wraps backward to second match
        tui.handle_key("\x1b[A")
        self.assertEqual(tui.col1_idx, 3)

        # Shift+Enter goes backward
        tui.handle_key("\x1b[13;2u")
        self.assertEqual(tui.col1_idx, 1)

    def test_col2_polls_terminal_readback_and_highlights_col3(self):
        c1 = [{"type": "socket", "name": "muse"}]
        c2 = [
            {"type": "session", "node": "local", "socket": "muse", "session": "s1", "pane_id": "%1"},
            {"type": "session", "node": "local", "socket": "muse", "session": "s2", "pane_id": "%2"},
        ]
        previews = {
            ("local", "muse", "s1", "%1"): "booting\nall good\nready",
            ("local", "muse", "s2", "%2"): "line0\nline1\nfatal needle error\nline3\nsecond needle",
        }
        tui = self._make_tui(c1, c2, previews=previews)
        tui.active_col = 1
        tui.handle_key("/")
        for ch in "needle":
            tui.handle_key(ch)

        # Should have polled both panes and found 2 readback matches in s2
        self.assertGreaterEqual(len(tui.state.calls), 2)
        self.assertEqual(len(tui.search_matches), 2)
        self.assertEqual(tui.col2_idx, 1)
        self.assertEqual(tui._search_target_line, 2)

        # Render col3 and verify highlight ANSI is applied on 'needle'
        col3_lines = tui._render_col3(c2[1], 60, 12)
        joined = "\n".join(col3_lines)
        self.assertIn("\x1b[1;30;43m", joined)
        self.assertIn("needle", self.nav.strip_ansi(joined))

        # Enter moves to second needle match in s2
        tui.handle_key("\r")
        self.assertEqual(tui._search_target_line, 4)

    def test_col2_ctrl_arrow_steps_distinct_entries(self):
        c1 = [{"type": "socket", "name": "muse"}]
        c2 = [
            {"type": "session", "node": "local", "socket": "muse", "session": "s1", "pane_id": "%1"},
            {"type": "session", "node": "local", "socket": "muse", "session": "s2", "pane_id": "%2"},
        ]
        previews = {
            ("local", "muse", "s1", "%1"): "hit one\nhit two",
            ("local", "muse", "s2", "%2"): "hit three",
        }
        tui = self._make_tui(c1, c2, previews=previews)
        tui.active_col = 1
        tui.handle_key("/")
        for ch in "hit":
            tui.handle_key(ch)
        self.assertEqual(tui.col2_idx, 0)
        # Ctrl+Down jumps directly to the next distinct col2 entry (s2)
        tui.handle_key("\x1b[1;5B")
        self.assertEqual(tui.col2_idx, 1)
        # Ctrl+Up jumps back to s1
        tui.handle_key("\x1b[1;5A")
        self.assertEqual(tui.col2_idx, 0)

    def test_col3_search_scrolls_and_left_right_switches_col(self):
        c1 = [{"type": "socket", "name": "muse"}]
        c2 = [{"type": "session", "node": "local", "socket": "muse", "session": "s1", "pane_id": "%1"}]
        lines = [f"row {i}" for i in range(40)]
        lines[3] = "row 3 target_token"
        lines[35] = "row 35 target_token"
        previews = {("local", "muse", "s1", "%1"): "\n".join(lines)}
        tui = self._make_tui(c1, c2, previews=previews)
        tui.active_col = 2
        tui._col3_last_lines = lines
        tui._col3_last_avail_h = 10

        tui.handle_key("/")
        for ch in "target_token":
            tui.handle_key(ch)
        self.assertEqual(len(tui.search_matches), 2)
        self.assertEqual(tui._search_target_line, 3)
        self.assertGreater(tui.preview_scroll, 0)

        tui.handle_key("\r")
        self.assertEqual(tui._search_target_line, 35)

        # Left arrow switches to col 1 and re-searches
        tui.handle_key("\x1b[D")
        self.assertEqual(tui.active_col, 1)
        self.assertEqual(len(tui.search_matches), 2)

        # Backspace & Ctrl+U edit query
        tui.handle_key("\x7f")
        self.assertEqual(tui.search_query, "target_toke")
        tui.handle_key("\x15")
        self.assertEqual(tui.search_query, "")
        self.assertEqual(tui.search_matches, [])

    def test_dsl_boolean_query_and_best_first_ranking(self):
        c1 = [{"type": "socket", "name": "muse"}]
        c2 = [
            {"type": "session", "node": "local", "socket": "muse", "session": "logs", "pane_id": "%1"},
            {"type": "session", "node": "local", "socket": "muse", "session": "needle", "pane_id": "%2"},
        ]
        previews = {
            ("local", "muse", "logs", "%1"): "some needle and error here",
            ("local", "muse", "needle", "%2"): "all quiet",
        }
        tui = self._make_tui(c1, c2, previews=previews)
        tui.active_col = 1
        tui.handle_key("/")
        for ch in "needle":
            tui.handle_key(ch)
        # Exact label match ('needle') should rank first ahead of readback-only ('logs')
        self.assertEqual(tui.col2_idx, 1)

        # Boolean DSL in col3 highlights both terms
        tui.active_col = 2
        tui._col3_last_lines = ["some needle and error here", "unrelated line"]
        tui._run_column_search("needle AND error", jump=True)
        self.assertEqual(len(tui.search_matches), 1)
        self.assertIn("needle", tui._search_highlight_terms)
        self.assertIn("error", tui._search_highlight_terms)

    def test_pack_prefix_renders_col3_and_enter_jumps(self):
        from search.flows import Candidate
        c1 = [{"type": "socket", "name": "muse"}]
        c2 = [
            {"type": "session", "node": "local", "socket": "muse", "session": "s1", "pane_id": "%1"},
            {"type": "session", "node": "local", "socket": "muse", "session": "s2", "pane_id": "%2"},
        ]
        tui = self._make_tui(c1, c2)
        tui.active_col = 1
        tui._search_pack_name = "pack:trix"
        tui._search_pack_results = [
            Candidate(path="trix://muse/s1/%1", backend="pack:trix", meta={"socket": "muse", "session": "s1", "pane_id": "%1"}),
            Candidate(path="trix://muse/s2/%2", backend="pack:trix", meta={"socket": "muse", "session": "s2", "pane_id": "%2", "snippet": "hit"}),
        ]
        tui._search_pack_idx = 0
        tui.search_mode = True
        tui.interact_mode = self.nav.INTERACT_SEARCH

        col3_lines = tui._render_col3(c2[0], 60, 10)
        self.assertTrue(any("SEARCH PACK:TRIX" in self.nav.strip_ansi(ln) for ln in col3_lines))

        # Down selects second pack result, Enter jumps to s2 and exits search mode
        tui.handle_key("\x1b[B")
        self.assertEqual(tui._search_pack_idx, 1)
        tui.handle_key("\r")
        self.assertEqual(tui.col2_idx, 1)
        self.assertFalse(tui.search_mode)

    def test_case_regex_toggles_and_history_recall(self):
        c1 = [{"type": "socket", "name": "muse"}]
        c2 = [
            {"type": "session", "node": "local", "socket": "muse", "session": "s1", "pane_id": "%1"},
            {"type": "session", "node": "local", "socket": "muse", "session": "s2", "pane_id": "%2"},
        ]
        previews = {
            ("local", "muse", "s1", "%1"): "alpha lower",
            ("local", "muse", "s2", "%2"): "Alpha Upper 123",
        }
        tui = self._make_tui(c1, c2, previews=previews)
        tui._search_case = False
        tui._search_regex = False
        tui._search_history = []
        tui._search_col_hits = {0: {}, 1: {}}
        tui.active_col = 1
        tui.handle_key("/")
        for ch in "Alpha":
            tui.handle_key(ch)
        # Case-insensitive: matches both s1 and s2
        self.assertEqual(len(tui.search_matches), 2)
        # Alt+C toggles case-sensitive: only s2 matches 'Alpha'
        tui.handle_key("\x1bc")
        self.assertTrue(tui._search_case)
        self.assertEqual(len(tui.search_matches), 1)
        self.assertEqual(tui.col2_idx, 1)
        # Esc saves 'Alpha' in history, re-entering '/' and pressing Up recalls it
        tui.handle_key("\x1b")
        self.assertEqual(tui._search_history, ["Alpha"])
        tui.handle_key("/")
        tui.handle_key("\x1b[A")
        self.assertEqual(tui.search_query, "Alpha")

    def test_direct_handoff_and_prefs_persistence(self):
        import tempfile
        c1 = [{"type": "socket", "name": "muse"}]
        c2 = [{"type": "session", "node": "local", "socket": "muse", "session": "s1", "pane_id": "%1"}]
        previews = {("local", "muse", "s1", "%1"): "hello world"}
        tui = self._make_tui(c1, c2, previews=previews)
        attached = []
        tui.action_attach = lambda: attached.append(tui.col2_idx)
        tui._search_case = False
        tui._search_regex = False
        tui._search_history = []
        tui._search_col_hits = {0: {}, 1: {}}
        tui.active_col = 1

        with tempfile.NamedTemporaryFile(suffix=".json") as tf:
            old_env = os.environ.get("TRIX_SEARCH_PREFS_PATH")
            os.environ["TRIX_SEARCH_PREFS_PATH"] = tf.name
            try:
                tui.handle_key("/")
                for ch in "hello":
                    tui.handle_key(ch)
                # Alt+I exits search & enters passthrough
                tui.handle_key("\x1bi")
                self.assertFalse(tui.search_mode)
                self.assertEqual(tui.interact_mode, self.nav.INTERACT_PASSTHROUGH)

                # Re-enter search, verify persisted history, then Ctrl+Enter attaches
                tui.interact_mode = self.nav.INTERACT_NORMAL
                tui.handle_key("/")
                tui.handle_key("\x1b[A")
                self.assertEqual(tui.search_query, "hello")
                tui.handle_key("\x1b[13;5u")
                self.assertFalse(tui.search_mode)
                self.assertEqual(attached, [0])
            finally:
                if old_env is None:
                    os.environ.pop("TRIX_SEARCH_PREFS_PATH", None)
                else:
                    os.environ["TRIX_SEARCH_PREFS_PATH"] = old_env


    def test_step_selects_pane_live_and_enters_advance(self):
        # 8 panes: under the 10-pane labels-only gate, so readback scans.
        c2 = [
            {"type": "session", "node": "local", "socket": "m", "session": f"s{i}", "pane_id": f"%{i}"}
            for i in range(8)
        ]
        c2[5] = dict(c2[5], session="needle-pane")
        previews = {
            ("local", "m", "s7", "%7"): "\n".join([f"line{k}" for k in range(18)] + ["deep needle here"]),
        }
        tui = self._make_tui([{"type": "socket", "name": "m"}], c2, previews=previews)
        tui.active_col = 1
        tui.handle_key("/")
        for ch in "needle":
            tui.handle_key(ch)
        # First match: label hit selects pane 5 live (8 panes fit content_h=14, no scroll)
        self.assertEqual(tui.col2_idx, 5)
        self.assertEqual(tui.active_col, 1)
        self.assertEqual(tui.get_selected_target()["session"], "needle-pane")
        self.assertEqual(tui.col2_scroll, 0)
        # Enter advances to next match (readback hit, line 18 in pane 7)
        tui.handle_key("\r")
        self.assertEqual(tui.col2_idx, 7)
        self.assertEqual(tui._search_target_line, 18)
        self.assertEqual(tui.get_selected_target()["session"], "s7")
        self.assertEqual(tui.col2_scroll, 0)

    def test_enter_with_no_query_or_no_matches_holds_position(self):
        c2 = [
            {"type": "session", "node": "local", "socket": "m", "session": f"s{i}", "pane_id": f"%{i}"}
            for i in range(3)
        ]
        tui = self._make_tui([{"type": "socket", "name": "m"}], c2)
        tui.active_col = 1
        tui.handle_key("/")
        # Enter on empty query: cursor must not move
        tui.handle_key("\r")
        self.assertEqual(tui.col2_idx, 0)
        self.assertEqual(tui.search_matches, [])
        # Query with no hits anywhere: Enter must not advance panes
        for ch in "zzz-no-hit":
            tui.handle_key(ch)
        self.assertEqual(tui.search_matches, [])
        tui.handle_key("\r")
        self.assertEqual(tui.col2_idx, 0)
        self.assertIn("0 matches", tui.status_message)
        tui.handle_key("\x1b[13;2u")
        self.assertEqual(tui.col2_idx, 0)

    def test_labels_only_falls_back_to_readback(self):
        # 20 panes forces labels-only scope; a scrollback-only hit must
        # still select its pane via the readback fallback pass.
        c2 = [
            {"type": "session", "node": "local", "socket": "m", "session": f"s{i}", "pane_id": f"%{i}"}
            for i in range(20)
        ]
        previews = {
            ("local", "m", "s15", "%15"): "output line\nthis pane has a match here\nmore output",
        }
        tui = self._make_tui([{"type": "socket", "name": "m"}], c2, previews=previews)
        tui.active_col = 1
        tui.handle_key("/")
        self.assertEqual(tui._search_scope, "labels")
        for ch in "match":
            tui.handle_key(ch)
        self.assertEqual(len(tui.search_matches), 1)
        self.assertEqual(tui.search_matches[0]["source"], "readback")
        self.assertEqual(tui.col2_idx, 15)
        self.assertEqual(tui._search_target_line, 1)
        self.assertEqual(tui.get_selected_target()["session"], "s15")


if __name__ == "__main__":
    unittest.main()
