#!/usr/bin/env python3
"""Tests for '/' interactive search mode in trix_mux."""
from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from types import SimpleNamespace

MUX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trix_mux.py")
_spec = importlib.util.spec_from_file_location("trix_mux_slash_test", MUX_PATH)
trix_mux = importlib.util.module_from_spec(_spec)
sys.modules["trix_mux_slash_test"] = trix_mux
_spec.loader.exec_module(trix_mux)


def _make_app(rows, cache=None):
    app = SimpleNamespace(
        active_col=1,
        col1_idx=0,
        col2_idx=0,
        view_mode=0,
        fullscreen_preview=False,
        selected_targets=set(),
        status_message="",
        _dirty=False,
    )
    app.mark_dirty = lambda: setattr(app, "_dirty", True)
    app.set_status = lambda msg: setattr(app, "status_message", msg)
    app._get_col1_items = lambda: [{"type": "socket", "name": "sock-a", "node": "local"}]
    app._get_col2_items = lambda: []
    app.get_selected_target = lambda: {"node": "local", "socket": "sock-a", "session": "s1", "pane_id": "%0"}
    st = trix_mux._mux_state(app)
    st.clear()
    st["on"] = True
    st["rows"] = rows
    st["idx"] = 0
    st["cache"] = cache or {}
    st["scope"] = "local:sock-a"
    st["scope_sock"] = "sock-a"
    st["layout"] = "tile"
    return app, st


class TestTrixMuxSlashSearch(unittest.TestCase):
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
    def test_grid_readback_search_highlight_and_stepping(self):
        rows = [
            {"node": "local", "socket": "sock-a", "session": "s1", "wname": "alpha", "pane_id": "%0", "window_id": "@0", "cmd": "zsh"},
            {"node": "local", "socket": "sock-a", "session": "s2", "wname": "beta", "pane_id": "%1", "window_id": "@1", "cmd": "vim"},
            {"node": "local", "socket": "sock-a", "session": "s3", "wname": "gamma", "pane_id": "%2", "window_id": "@2", "cmd": "python"},
        ]
        cache = {
            ("local", "sock-a", "%0"): (["idle line", "all ok"], 1e12),
            ("local", "sock-a", "%1"): (["line 0", "fatal needle error", "line 2", "second needle"], 1e12),
            ("local", "sock-a", "%2"): (["other output"], 1e12),
        }
        app, st = _make_app(rows, cache=cache)

        self.assertTrue(trix_mux.handle_key(app, "/"))
        self.assertTrue(st.get("filter_active"))
        for ch in "needle":
            self.assertTrue(trix_mux.handle_key(app, ch))

        # Found 2 matches in card %1 (row_idx=1) and focused it
        self.assertEqual(len(st["search_matches"]), 2)
        self.assertEqual(st["idx"], 1)

        # Card renders with highlight ANSI on 'needle'
        card = trix_mux._render_card("sock-a", st, rows[1], 40, 8, 1e12, focused=True)
        joined = "\n".join(card)
        self.assertIn("\x1b[1;30;43m", joined)

        # Enter steps to second match; Esc exits search keeping focus on row 1
        self.assertTrue(trix_mux.handle_key(app, "\r"))
        self.assertEqual(st["search_match_idx"], 1)
        self.assertTrue(trix_mux.handle_key(app, "\x1b"))
        self.assertFalse(st.get("filter_active"))
        self.assertEqual(st["idx"], 1)

    def test_focused_mode_scopes_to_focused_pane(self):
        rows = [
            {"node": "local", "socket": "sock-a", "session": "s1", "wname": "alpha", "pane_id": "%0", "window_id": "@0", "cmd": "zsh"},
            {"node": "local", "socket": "sock-a", "session": "s2", "wname": "beta", "pane_id": "%1", "window_id": "@1", "cmd": "vim"},
        ]
        cache = {
            ("local", "sock-a", "%0"): ([f"line {i}" for i in range(30)] + ["target_hit"], 1e12),
            ("local", "sock-a", "%1"): (["target_hit in other pane"], 1e12),
        }
        app, st = _make_app(rows, cache=cache)
        st["focused_mode"] = True
        st["idx"] = 0

        trix_mux.handle_key(app, "/")
        for ch in "target_hit":
            trix_mux.handle_key(app, ch)

        # Only matched inside focused pane 0, never jumped to pane 1
        self.assertEqual(len(st["search_matches"]), 1)
        self.assertEqual(st["idx"], 0)
        footer = trix_mux._render_mux_keybar(app, st, rows[0], 120)
        self.assertIn("MUX SEARCH (/) [FOCUSED]", trix_mux.strip_ansi(footer))

    def test_ctrl_arrow_steps_distinct_cards(self):
        rows = [
            {"node": "local", "socket": "sock-a", "session": "s1", "wname": "alpha", "pane_id": "%0", "window_id": "@0", "cmd": "zsh"},
            {"node": "local", "socket": "sock-a", "session": "s2", "wname": "beta", "pane_id": "%1", "window_id": "@1", "cmd": "vim"},
        ]
        cache = {
            ("local", "sock-a", "%0"): (["hit one", "hit two"], 1e12),
            ("local", "sock-a", "%1"): (["hit three"], 1e12),
        }
        app, st = _make_app(rows, cache=cache)

        trix_mux.handle_key(app, "/")
        for ch in "hit":
            trix_mux.handle_key(app, ch)
        self.assertEqual(st["idx"], 0)
        trix_mux.handle_key(app, "\x1b[1;5B")  # Ctrl+Down -> next card
        self.assertEqual(st["idx"], 1)
        trix_mux.handle_key(app, "\x1b[1;5A")  # Ctrl+Up -> prev card
        self.assertEqual(st["idx"], 0)

    def test_mux_toggles_hit_badge_and_history(self):
        rows = [
            {"node": "local", "socket": "sock-a", "session": "s1", "wname": "alpha", "pane_id": "%0", "window_id": "@0", "cmd": "zsh"},
            {"node": "local", "socket": "sock-a", "session": "s2", "wname": "beta", "pane_id": "%1", "window_id": "@1", "cmd": "vim"},
        ]
        cache = {
            ("local", "sock-a", "%0"): (["err 101", "err 202"], 1e12),
            ("local", "sock-a", "%1"): (["ERR 999"], 1e12),
        }
        app, st = _make_app(rows, cache=cache)
        trix_mux.handle_key(app, "/")
        for ch in r"err \d+":
            trix_mux.handle_key(app, ch)
        # Toggle regex (Alt+R) -> matches both cards (3 hits total)
        trix_mux.handle_key(app, "\x1br")
        self.assertTrue(st.get("search_regex"))
        self.assertEqual(len(st["search_matches"]), 3)
        # Card 0 header shows [2 hits]
        card = trix_mux._render_card("sock-a", st, rows[0], 50, 8, 1e12, focused=True)
        self.assertIn("[2 hits]", trix_mux.strip_ansi(card[0]))
        # Toggle case-sensitive (Alt+C) -> only lowercase 'err \d+' matches (2 hits in card 0)
        trix_mux.handle_key(app, "\x1bc")
        self.assertTrue(st.get("search_case"))
        self.assertEqual(len(st["search_matches"]), 2)
        # Toggle hide-nonmatch (Ctrl+F)
        trix_mux.handle_key(app, "\x06")
        self.assertTrue(st.get("search_hide_nonmatch"))
        # Esc saves history; '/' + Up recalls it
        trix_mux.handle_key(app, "\x1b")
        trix_mux.handle_key(app, "/")
        trix_mux.handle_key(app, "\x1b[A")
        self.assertEqual(st["filter_query"], r"err \d+")

    def test_mux_alt_i_passthrough_and_ctrl_enter_attach(self):
        import tempfile
        rows = [
            {"node": "local", "socket": "sock-a", "session": "s1", "wname": "alpha", "pane_id": "%0", "window_id": "@0", "cmd": "zsh"},
        ]
        cache = {("local", "sock-a", "%0"): (["needle line"], 1e12)}
        app, st = _make_app(rows, cache=cache)
        with tempfile.NamedTemporaryFile(suffix=".json") as tf:
            old_env = os.environ.get("TRIX_SEARCH_PREFS_PATH")
            os.environ["TRIX_SEARCH_PREFS_PATH"] = tf.name
            try:
                trix_mux.handle_key(app, "/")
                for ch in "needle":
                    trix_mux.handle_key(app, ch)
                trix_mux.handle_key(app, "\x1bi")
                self.assertFalse(st.get("filter_active"))
                self.assertTrue(st.get("pass"))
                self.assertTrue(st.get("focused_mode"))
            finally:
                if old_env is None:
                    os.environ.pop("TRIX_SEARCH_PREFS_PATH", None)
                else:
                    os.environ["TRIX_SEARCH_PREFS_PATH"] = old_env


if __name__ == "__main__":
    unittest.main()
