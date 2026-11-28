#!/usr/bin/env python3
"""Unit tests for trix Shift+K targeted agent reap with confirmation & claim release."""
import importlib.util
import os
import sys
import unittest
from unittest.mock import patch, MagicMock

NAV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tree_navigator.py")


def load_nav():
    spec = importlib.util.spec_from_file_location("tree_navigator", NAV_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tree_navigator"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestAgentReap(unittest.TestCase):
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
        inst.confirm_title = ""
        inst.confirm_lines = []
        inst.confirm_action = None
        inst.confirm_idx = 1
        inst.instance_guard = None
        inst.state = MagicMock()
        inst.mark_dirty = lambda: None
        inst.get_selected_target = lambda: dict(target)
        inst._status = ""
        inst.set_status = lambda msg: setattr(inst, "_status", msg)
        return inst

    def test_shift_k_routes_to_confirm_kill(self):
        tui = self._bare({"type": "session", "node": "local",
                          "session": "task-675-imme-12345", "socket": "muse",
                          "created": 1700000000})
        with patch.object(self.nav.TreeNavigatorTUI, "action_kill_target") as k, \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[]):
            tui.domain = self.nav.DOMAIN_FLEET
            tui.files_mode = False
            tui.interact_mode = self.nav.INTERACT_NORMAL
            tui.input_mode = False
            tui.handle_key("K")
            k.assert_called_once_with(confirm=True)

    def test_reap_confirmation_modal_content(self):
        tui = self._bare({"type": "session", "node": "local",
                          "session": "task-675-imme-12345", "socket": "muse",
                          "created": 1700000000})
        fake_reg = {
            "claims": {
                "~/pixos/wt/task-675-imme-12345": {
                    "session": "task-675-imme-12345",
                    "hat": "developer"
                }
            }
        }
        with patch("common.workspaces.load_registry", return_value=fake_reg):
            tui.action_kill_target(confirm=True)
            self.assertTrue(tui.confirm_open)
            self.assertIn("task-675-imme-12345", tui.confirm_title)
            # Lines should explain that claim will be released and worktree kept
            combined_lines = " ".join(tui.confirm_lines)
            self.assertIn("holding lease on wt/task-675-imme-12345", combined_lines)
            self.assertIn("preserved on disk", combined_lines)
            self.assertIn("Auto-restore", combined_lines)

    def test_reap_execution_releases_claim_and_calls_tmux(self):
        tui = self._bare({"type": "session", "node": "local",
                          "session": "task-675-imme-12345", "socket": "muse"})
        fake_reg = {
            "claims": {
                "~/pixos/wt/task-675-imme-12345": {
                    "session": "task-675-imme-12345",
                    "hat": "developer"
                }
            }
        }
        with patch("common.workspaces.load_registry", return_value=fake_reg), \
             patch("common.workspaces.release") as mock_release, \
             patch("restore.topology.mark_stopped_by_user") as mock_mark, \
             patch("subprocess.run") as mock_run, \
             patch("tree_navigator.tmux_base_cmd", return_value=["tmux", "-S", "/path/to/muse"]):
            mock_run.return_value = MagicMock(returncode=0)
            tui.action_kill_target(confirm=False)

            # Claim release
            mock_release.assert_called_once_with(
                "~/pixos/wt/task-675-imme-12345", force=True
            )
            # Mark stopped
            mock_mark.assert_called_once_with("task-675-imme-12345", source="trix-reap")
            # Tmux kill-session with -S
            mock_run.assert_called_once()
            argv = mock_run.call_args[0][0]
            self.assertIn("kill-session", argv)
            self.assertIn("=task-675-imme-12345:", argv)
            self.assertIn("/path/to/muse", argv)
            self.assertIn("claim wt/task-675-imme-12345 released", tui._status)


if __name__ == "__main__":
    unittest.main()
