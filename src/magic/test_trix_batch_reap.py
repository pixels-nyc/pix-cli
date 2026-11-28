#!/usr/bin/env python3
"""Unit tests for trix Shift+X Batch Reap modal."""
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


class TestBatchReap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def _bare(self):
        inst = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        for f in ("move_picker_open", "confirm_open", "batch_reap_open", "dmenu_open",
                  "adopt_modal_open", "teleport_modal_open", "swarm_modal_open",
                  "harness_modal_open", "triage_hub_open", "arbiter_modal_open",
                  "output_drawer_open", "jump_palette_open", "_view_palette_open",
                  "task_modal_open", "msg_modal_open", "layout_modal_open",
                  "spawn_modal_open", "resurrect_modal_open", "magic_modal_open",
                  "files_help_open"):
            setattr(inst, f, False)
        inst.batch_reap_candidates = []
        inst.batch_reap_idx = 0
        inst.view_mode = "local"
        inst.instance_guard = None
        inst.state = MagicMock()
        inst.mark_dirty = lambda: None
        inst.get_selected_target = lambda: {}
        inst._status = ""
        inst.set_status = lambda msg: setattr(inst, "_status", msg)
        return inst

    def test_shift_x_opens_batch_reap_modal(self):
        tui = self._bare()
        with patch.object(self.nav.TreeNavigatorTUI, "action_open_batch_reap_modal") as m, \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[]):
            tui.domain = self.nav.DOMAIN_FLEET
            tui.files_mode = False
            tui.interact_mode = self.nav.INTERACT_NORMAL
            tui.input_mode = False
            tui.handle_key("\x18")
            m.assert_called_once_with()

    def test_candidate_discovery_filters_autonomous_and_dead_only(self):
        tui = self._bare()
        # Mock tree state with a mix of main, task-*, worker-*, and dead sessions
        mock_node = {
            "id": "local",
            "sockets": [
                {
                    "name": "default",
                    "sessions": [
                        {"name": "main", "created": 1000},  # Excluded!
                        {"name": "task-644-imme", "created": 1000},  # Candidate
                    ]
                },
                {
                    "name": "muse",
                    "sessions": [
                        {"name": "worker-muse-ea0728", "created": 2000},  # Candidate
                        {"name": "dead-job", "is_dead": True, "created": 3000},  # Candidate
                    ]
                },
                {
                    "name": "agy",
                    "sessions": [
                        {"name": "main", "created": 1000},  # Excluded!
                    ]
                }
            ]
        }
        tui.state.get_nodes.return_value = [mock_node]
        fake_reg = {
            "claims": {
                "~/pixos/wt/task-644-imme": {
                    "session": "task-644-imme"
                }
            }
        }
        with patch("common.workspaces.load_registry", return_value=fake_reg):
            tui.action_open_batch_reap_modal()

        self.assertTrue(tui.batch_reap_open)
        self.assertEqual(len(tui.batch_reap_candidates), 3)
        c_names = [c["session"] for c in tui.batch_reap_candidates]
        self.assertIn("task-644-imme", c_names)
        self.assertIn("worker-muse-ea0728", c_names)
        self.assertIn("dead-job", c_names)
        self.assertNotIn("main", c_names)

        # Check claim linkage
        task_c = next(c for c in tui.batch_reap_candidates if c["session"] == "task-644-imme")
        self.assertEqual(task_c["claim_slug"], "task-644-imme")
        self.assertTrue(task_c["checked"])

    def test_batch_reap_key_controls(self):
        tui = self._bare()
        tui.batch_reap_open = True
        tui.batch_reap_candidates = [
            {"session": "s1", "checked": True},
            {"session": "s2", "checked": True},
        ]
        tui.batch_reap_idx = 0

        # Space toggles current
        tui.handle_batch_reap_key(" ")
        self.assertFalse(tui.batch_reap_candidates[0]["checked"])

        # 'j' moves down
        tui.handle_batch_reap_key("j")
        self.assertEqual(tui.batch_reap_idx, 1)

        # 'a' toggles all
        tui.handle_batch_reap_key("a")
        # Since not all were checked, 'a' toggles all to False (or True)
        all_same = (tui.batch_reap_candidates[0]["checked"] == tui.batch_reap_candidates[1]["checked"])
        self.assertTrue(all_same)

        # Esc closes
        tui.handle_batch_reap_key("\x1b")
        self.assertFalse(tui.batch_reap_open)

    def test_action_execute_batch_reap(self):
        tui = self._bare()
        tui.batch_reap_open = True
        tui.batch_reap_candidates = [
            {
                "node": "local",
                "socket": "muse",
                "session": "task-675-imme-12345",
                "claim_path": "~/pixos/wt/task-675-imme-12345",
                "checked": True,
            },
            {
                "node": "local",
                "socket": "default",
                "session": "worker-skip",
                "checked": False,  # Unchecked -> must not be killed!
            }
        ]

        with patch("common.workspaces.release") as mock_release, \
             patch("restore.topology.mark_stopped_by_user") as mock_mark, \
             patch("subprocess.run") as mock_run, \
             patch("tree_navigator.tmux_base_cmd", return_value=["tmux", "-S", "/mock/muse"]):
            mock_run.return_value = MagicMock(returncode=0)
            tui.action_execute_batch_reap()

            self.assertFalse(tui.batch_reap_open)
            mock_release.assert_called_once_with("~/pixos/wt/task-675-imme-12345", force=True)
            mock_mark.assert_called_once_with("task-675-imme-12345", source="trix-batch-reap")
            mock_run.assert_called_once()
            argv = mock_run.call_args[0][0]
            self.assertIn("=task-675-imme-12345:", argv)
            self.assertNotIn("worker-skip", " ".join(argv))
            self.assertIn("✓ Batch reaped 1 sessions", tui._status)


if __name__ == "__main__":
    unittest.main()
