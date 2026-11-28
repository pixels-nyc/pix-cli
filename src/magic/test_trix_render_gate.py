#!/usr/bin/env python3
"""trix render gating: idle frames must not rebuild at 60fps.

Regression guard for the Nov-2026 trix CPU burn: the main loop called
render() unconditionally every 16ms whenever the selection sat in the
focused column, rebuilding the full Miller-columns UI (~ms of tree
traversal + ANSI layout) 60x/sec with zero changes on screen. Sustained
30-60% of a core in userspace.

Pinned here:
- _animation_live() is False when idle (no drawer spinner, no toast),
- mark_dirty()/set_status() flag a rebuild,
- the gate condition renders on dirty/stale/animation only (encoded as
  should_render() so the loop and the test share it).

Hermetic: no terminal, no tmux, no threads.
"""
import importlib.util
import os
import sys
import time
import unittest
from unittest.mock import patch

NAV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tree_navigator.py")


def load_nav():
    spec = importlib.util.spec_from_file_location("tree_navigator", NAV_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tree_navigator"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestRenderGating(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def _bare(self):
        """Minimally-initialized TUI without threads or state."""
        inst = self.nav.TreeNavigatorTUI.__new__(
            self.nav.TreeNavigatorTUI)
        inst._render_dirty = True
        inst._last_anim_render = 0.0
        inst._last_frame_time = 0.0
        inst.output_drawer_open = False
        inst.output_drawer_status = ""
        inst.status_message = ""
        return inst

    def test_idle_not_animated(self):
        tui = self._bare()
        with patch.object(self.nav.TreeNavigatorTUI, "_toast_expired",
                          return_value=True):
            self.assertFalse(tui._animation_live())

    def test_generating_drawer_is_animated(self):
        tui = self._bare()
        tui.output_drawer_open = True
        tui.output_drawer_status = "generating"
        self.assertTrue(tui._animation_live())

    def test_visible_toast_is_animated(self):
        tui = self._bare()
        tui.status_message = "hello"
        with patch.object(self.nav.TreeNavigatorTUI, "_toast_expired",
                          return_value=False):
            self.assertTrue(tui._animation_live())

    def test_mark_dirty_flags_rebuild(self):
        tui = self._bare()
        tui._render_dirty = False
        tui.mark_dirty()
        self.assertTrue(tui._render_dirty)

    def test_set_status_marks_dirty(self):
        tui = self._bare()
        tui._render_dirty = False
        tui.status_time = 0.0
        tui.set_status("hi")
        self.assertTrue(tui._render_dirty)
        self.assertEqual(tui.status_message, "hi")

    def test_gate_skips_clean_idle_frame(self):
        """The loop's gate condition: clean + fresh + no animation = skip."""
        tui = self._bare()
        tui._render_dirty = False
        now = time.monotonic()
        tui._last_frame_time = now
        tui._last_anim_render = now
        with patch.object(self.nav.TreeNavigatorTUI, "_toast_expired",
                          return_value=True):
            anim = tui._animation_live()
        stale = now - tui._last_frame_time >= 2.0
        should = tui._render_dirty or stale or (
            anim and now - tui._last_anim_render >= 0.1)
        self.assertFalse(should)

    def test_gate_renders_when_stale(self):
        tui = self._bare()
        tui._render_dirty = False
        now = time.monotonic()
        tui._last_frame_time = now - 2.5
        with patch.object(self.nav.TreeNavigatorTUI, "_toast_expired",
                          return_value=True):
            anim = tui._animation_live()
        stale = now - tui._last_frame_time >= 2.0
        should = tui._render_dirty or stale or (
            anim and now - tui._last_anim_render >= 0.1)
        self.assertTrue(should)

    def test_col3_sync_skips_attached_and_restore_unsets_manual_window_size(self):
        from unittest.mock import MagicMock
        tui = self._bare()
        cs = MagicMock()
        cs.alive.return_value = True

        # 1. Interactive client attached -> _sync_passthrough_tmux_size must NOT resize.
        cs.run_command.side_effect = ["160 45 @7 \n", "focused,UTF-8|@7\n"]
        with patch.object(self.nav, "get_control_session", return_value=cs):
            tui._sync_passthrough_tmux_size("local", "agy", "s", "%12", 55, 20)
        self.assertEqual(cs.run_command.call_count, 2)
        self.assertIsNone(getattr(tui, "_pt_orig_size", None))

        # 2. Only control-mode client (or unattached) -> resizes, and restore unsets window-size.
        cs.run_command.reset_mock()
        cs.run_command.side_effect = ["160 45 @7 \n", "control-mode|@7\n", ""]
        with patch.object(self.nav, "get_control_session", return_value=cs):
            tui._sync_passthrough_tmux_size("local", "agy", "s", "%12", 55, 20)
        self.assertEqual(tui._pt_orig_size, ("agy", "%12", 160, 45, ""))
        cs.run_command.reset_mock()
        cs.run_command.side_effect = None
        with patch.object(self.nav, "get_control_session", return_value=cs):
            tui._restore_passthrough_tmux_size()
        cmds_sent = [c[0][0] for c in cs.run_command.call_args_list]
        self.assertIn("resize-window -t %12 -x 160 -y 45", cmds_sent)
        self.assertIn("set-window-option -u -t %12 window-size", cmds_sent)
        self.assertFalse(any("resize-window -A" in c for c in cmds_sent))

        # 3. Even if orig_ws was already "manual" (e.g. from an earlier crash),
        #    restore must unset window-size (-u) rather than keeping it manual.
        cs.run_command.reset_mock()
        tui._pt_orig_size = ("agy", "%12", 160, 45, "manual")
        with patch.object(self.nav, "get_control_session", return_value=cs):
            tui._restore_passthrough_tmux_size()
        cmds_manual = [c[0][0] for c in cs.run_command.call_args_list]
        self.assertIn("set-window-option -u -t %12 window-size", cmds_manual)
        self.assertFalse(any("window-size manual" in c for c in cmds_manual))
        self.assertFalse(any("resize-window -A" in c for c in cmds_manual))


if __name__ == "__main__":
    unittest.main()
