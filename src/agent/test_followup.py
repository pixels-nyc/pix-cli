"""
Unit tests for the PiX OS Post-Promotion Follow-up & Privilege Governance System.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parent.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from common import workspaces as ws
from agent import followup as fu
from agent.agent import check_context_reset, reconcile_cleared_context, check_pane_mismatch


class TestFollowupPrivilegeGovernance(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="pixos-test-followup-")
        self.repo_dir = os.path.join(self.test_dir, "repo")
        os.makedirs(self.repo_dir, exist_ok=True)
        import subprocess
        subprocess.run(["git", "init"], cwd=self.repo_dir, capture_output=True, check=True)
        self.reg_file = os.path.join(self.test_dir, "workspaces.json")
        self.orig_env = os.environ.get("PIXOS_WORKSPACES_FILE")
        os.environ["PIXOS_WORKSPACES_FILE"] = self.reg_file

    def tearDown(self):
        if self.orig_env is not None:
            os.environ["PIXOS_WORKSPACES_FILE"] = self.orig_env
        else:
            os.environ.pop("PIXOS_WORKSPACES_FILE", None)
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_status_empty(self):
        status = fu.followup_status(session="test_sess", path=self.repo_dir)
        self.assertTrue(status["success"])
        self.assertFalse(status["has_claim"])
        self.assertIsNone(status["claim"])

    def test_write_and_read_transitions(self):
        # Elevate to read-write
        w_res = fu.followup_write(
            subject_or_path="tui",
            session="test_sess",
            path=self.repo_dir,
            ttl=120.0,
        )
        self.assertTrue(w_res["success"])
        self.assertEqual(w_res["privilege"], "read-write")
        self.assertEqual(w_res["ttl"], 120.0)

        # Verify status
        status = fu.followup_status(session="test_sess", path=self.repo_dir)
        self.assertTrue(status["has_claim"])
        self.assertEqual(status["claim"]["privilege"], "read-write")

        # Demote to read-only
        r_res = fu.followup_read(session="test_sess", path=self.repo_dir)
        self.assertTrue(r_res["success"])
        self.assertEqual(r_res["privilege"], "read-only")

        status2 = fu.followup_status(session="test_sess", path=self.repo_dir)
        self.assertEqual(status2["claim"]["privilege"], "read-only")
        self.assertIsNone(status2["claim"]["lease_expires_at"])

    def test_spawn_only_tier(self):
        so_res = fu.followup_spawn_only(session="test_sess", path=self.repo_dir)
        self.assertTrue(so_res["success"])
        self.assertEqual(so_res["privilege"], "spawn-only")

        status = fu.followup_status(session="test_sess", path=self.repo_dir)
        self.assertEqual(status["claim"]["privilege"], "spawn-only")

    def test_ttl_auto_expiration(self):
        # Set a 1-second write lease
        fu.followup_write(
            session="test_sess",
            path=self.repo_dir,
            ttl=0.1,
        )
        time.sleep(0.2)
        # Reading claim should auto-demote to read-only
        claim = ws.get_followup_claim(session="test_sess", path=self.repo_dir)
        self.assertIsNotNone(claim)
        self.assertEqual(claim["privilege"], "read-only")
        self.assertIsNone(claim["lease_expires_at"])

    def test_concurrent_writers_warning(self):
        # Session 1 gets read-write lease
        fu.followup_write(session="sess_alpha", path=self.repo_dir, ttl=300.0)
        # Session 2 requests read-write on the same checkout
        w2 = fu.followup_write(session="sess_beta", path=self.repo_dir, ttl=300.0)
        self.assertTrue(w2["success"])
        self.assertIn("sess_alpha", w2["concurrent_writers"])

    def test_followup_done_unlinks_bridge(self):
        # Create a mock symlink bridge
        wt_dir = os.path.join(self.test_dir, "wt_mock")
        os.symlink(self.repo_dir, wt_dir)
        self.assertTrue(os.path.islink(wt_dir))

        ws.set_followup_claim(
            path=self.repo_dir,
            session="sess_done",
            privilege="read-only",
            symlink_bridge=wt_dir,
        )
        done_res = fu.followup_done(session="sess_done", path=self.repo_dir)
        self.assertTrue(done_res["success"])
        self.assertTrue(done_res["symlink_bridge_unlinked"])
        self.assertFalse(os.path.exists(wt_dir))
        self.assertFalse(os.path.islink(wt_dir))

        # Claim should now be absent
        claim = ws.get_followup_claim(session="sess_done", path=self.repo_dir)
        self.assertIsNone(claim)

    def test_hesitation_gate_auto_elevation(self):
        # Session in read-only with historical path
        ws.set_followup_claim(
            path=self.repo_dir,
            session="sess_gate",
            privilege="read-only",
            historical_paths=["cli/src/agent/agent.py"],
        )

        # Write attempt matching historical path -> auto-elevated
        allowed, detail = ws.auto_elevate_followup_if_matched(
            paths=["cli/src/agent/agent.py"],
            session="sess_gate",
            repo_root=self.repo_dir,
        )
        self.assertTrue(allowed)
        self.assertIn("Auto-elevated", detail)

        # Verify claim is now read-write
        claim = ws.get_followup_claim(session="sess_gate", path=self.repo_dir)
        self.assertEqual(claim["privilege"], "read-write")

    def test_hesitation_gate_unmatched_blocked(self):
        # Session in read-only with historical path
        ws.set_followup_claim(
            path=self.repo_dir,
            session="sess_gate_block",
            privilege="read-only",
            historical_paths=["cli/src/agent/agent.py"],
        )

        # Write attempt to completely unrelated path -> blocked
        allowed, detail = ws.auto_elevate_followup_if_matched(
            paths=["dotfiles/bashrc"],
            session="sess_gate_block",
            repo_root=self.repo_dir,
        )
        self.assertFalse(allowed)
        self.assertIn("Hesitation Gate", detail)

    def test_hesitation_gate_spawn_only_strictly_blocked(self):
        ws.set_followup_claim(
            path=self.repo_dir,
            session="sess_spawn_strict",
            privilege="spawn-only",
            historical_paths=["cli/src/agent/agent.py"],
        )

        allowed, detail = ws.auto_elevate_followup_if_matched(
            paths=["cli/src/agent/agent.py"],
            session="sess_spawn_strict",
            repo_root=self.repo_dir,
        )
        self.assertFalse(allowed)
        self.assertIn("spawn-only", detail)

    def test_check_context_reset_patterns(self):
        self.assertTrue(check_context_reset("user input\n/clear\n"))
        self.assertTrue(check_context_reset("Output\nConversation cleared\nready"))
        self.assertTrue(check_context_reset("Some text\n/reset\n"))
        self.assertTrue(check_context_reset("Session reset by user"))
        self.assertFalse(check_context_reset("Normal work progressing\ngit status\nOK"))

    def test_reconcile_cleared_context(self):
        ws.set_followup_claim(
            path=self.repo_dir,
            session="sess_reset_test",
            privilege="read-write",
            task_id="TASK-999",
            lease_sec=300.0,
        )
        res = reconcile_cleared_context("sess_reset_test")
        self.assertTrue(res["success"])
        self.assertTrue(res["reconciled"])

        claim = ws.get_followup_claim("sess_reset_test", path=self.repo_dir)
        self.assertEqual(claim["privilege"], "read-only")
        self.assertFalse(claim.get("task_id"))

    def test_check_pane_mismatch_unreachable(self):
        res = check_pane_mismatch("/nonexistent/socket.sock", "nonexistent_session")
        self.assertTrue(res["mismatch"])
        self.assertEqual(res["reason"], "pane_unreachable")

    def test_sweep_dead_symlink_bridges(self):
        # Create wt/ pool inside repo
        wt_dir = os.path.join(self.repo_dir, "wt")
        os.makedirs(wt_dir, exist_ok=True)

        bridge1 = os.path.join(wt_dir, "dead_bridge")
        os.symlink(self.repo_dir, bridge1)
        self.assertTrue(os.path.islink(bridge1))

        # Dead followup claim
        data = ws.load_registry()
        data["followups"] = {
            "sess_dead": {
                "path": self.repo_dir,
                "symlink_bridge": bridge1,
                "pid": 999999999,
                "host": "localhost",
                "updated": int(time.time()) - 10000,
            }
        }
        ws.save_registry(data)

        swept = ws.sweep_dead_symlink_bridges(self.repo_dir, dry_run=False)
        self.assertIn(bridge1, swept)
        self.assertFalse(os.path.exists(bridge1))
        self.assertFalse(os.path.islink(bridge1))


if __name__ == "__main__":
    unittest.main()
