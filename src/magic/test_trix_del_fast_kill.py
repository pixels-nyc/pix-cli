#!/usr/bin/env python3
"""trix Del fast-kill: physical Delete key kills instantly, no snapshot/recycle.

Regression: fleet-mode handle_key must route '\x1b[3~' (Del) straight to
action_kill_target -- no confirm modal, no trash snapshot, no recycle
menu. 'd' keeps the recycle-vs-trash choice; Del skips it.
"""
import importlib.util
import os
import sys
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


class TestDelFastKill(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def _bare(self, target):
        inst = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        for f in ("move_picker_open", "confirm_open", "dmenu_open",
                  "adopt_modal_open", "teleport_modal_open", "swarm_modal_open",
                  "harness_modal_open", "triage_hub_open", "arbiter_modal_open",
                  "output_drawer_open", "jump_palette_open", "_view_palette_open",
                  "task_modal_open", "msg_modal_open", "layout_modal_open",
                  "spawn_modal_open", "resurrect_modal_open", "magic_modal_open",
                  "files_help_open"):
            setattr(inst, f, False)
        inst.instance_guard = None
        inst.state = None
        inst.mark_dirty = lambda: None
        inst.get_selected_target = lambda: dict(target)
        inst.set_status = lambda msg: setattr(inst, "_status", msg)
        return inst

    def test_del_routes_to_kill(self):
        tui = self._bare({"type": "session", "node": "local",
                          "session": "s1", "socket": "default"})
        with patch.object(self.nav.TreeNavigatorTUI, "action_kill_target") as k, \
             patch.object(self.nav.TreeNavigatorTUI, "action_dmenu") as d, \
             patch.object(self.nav.TreeNavigatorTUI, "action_delete_target") as t, \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[]):
            tui.domain = self.nav.DOMAIN_FLEET
            tui.files_mode = False
            tui.interact_mode = self.nav.INTERACT_NORMAL
            tui.input_mode = False
            tui.handle_key("\x1b[3~")
            k.assert_called_once_with()
            d.assert_not_called()
            t.assert_not_called()

    def test_del_kills_external_runtime_process(self):
        """Del on a muse/external_runtime row kills the PID directly."""
        tui = self._bare({"type": "external_runtime", "node": "local",
                          "pid": 4242, "comm": "muse", "socket": "muse",
                          "session": "worker-muse-1"})
        tui.state = type("S", (), {"refresh_local": lambda s: None})()
        import magic.trash as trash_mod
        with patch("tree_navigator.subprocess.run") as run, \
             patch("tree_navigator.tmux_base_cmd", return_value=["tmux", "-L"]), \
             patch.object(trash_mod, "kill_tree",
                          return_value={"surviving": []}) as kt:
            tui.action_kill_target()
            kt.assert_called_once_with(4242)
            run.assert_not_called()
            self.assertIn("4242", tui._status)

    def test_del_kills_ext_action_row_via_inner_target(self):
        """Del on an ext_action child row unwraps to the process target."""
        inner = {"type": "external_runtime", "node": "local",
                 "pid": 4243, "comm": "muse"}
        tui = self._bare({"type": "ext_action", "action": "adopt",
                          "target": inner, "pid": 4243})
        tui.state = type("S", (), {"refresh_local": lambda s: None})()
        import magic.trash as trash_mod
        with patch.object(trash_mod, "kill_tree",
                          return_value={"surviving": []}) as kt:
            tui.action_kill_target()
            kt.assert_called_once_with(4243)

    def test_kill_skips_snapshot_and_recycle(self):
        tui = self._bare({"type": "session", "node": "local",
                          "session": "s1", "socket": "default"})
        tui.state = type("S", (), {"refresh_local": lambda s: None})()
        with patch("tree_navigator.subprocess.run") as run, \
             patch("tree_navigator.tmux_base_cmd", return_value=["tmux", "-L"]), \
             patch.object(self.nav.TreeNavigatorTUI, "action_recycle_target") as r, \
             patch("tree_navigator.get_worktree_mod", return_value=None):
            run.return_value = type("R", (), {"returncode": 0})()
            tui.action_kill_target()
            r.assert_not_called()
            run.assert_called_once()
            argv = run.call_args[0][0]
            self.assertIn("kill-session", argv)
            self.assertNotIn("snapshot", " ".join(argv).lower())


if __name__ == "__main__":
    unittest.main()
