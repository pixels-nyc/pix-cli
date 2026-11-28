#!/usr/bin/env python3
"""test_workspaces_audit.py — Unit test suite for Stranded Worktree Recovery & Reconciliation Sweeper."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common import workspaces as ws


class TestWorkspacesAudit(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="test_audit_sweeper_")
        self.tmp_path = Path(self.tmp_dir)

        # Setup mock user home with dotfiles repo and misplaced wt pool
        self.home_dir = self.tmp_path / "home"
        self.home_wt = self.home_dir / "wt"
        self.home_wt.mkdir(parents=True, exist_ok=True)

        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.home_dir), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@pixos.org"], cwd=str(self.home_dir), check=True)
        subprocess.run(["git", "config", "user.name", "Test Pixos"], cwd=str(self.home_dir), check=True)
        (self.home_dir / "README.md").write_text("dotfiles")
        subprocess.run(["git", "add", "-A"], cwd=str(self.home_dir), check=True)
        subprocess.run(["git", "commit", "-m", "initial dotfiles"], cwd=str(self.home_dir), check=True)

        # Setup canonical pixos monorepo
        self.repo_dir = self.home_dir / "pixos"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.repo_dir), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@pixos.org"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "config", "user.name", "Test Pixos"], cwd=str(self.repo_dir), check=True)
        (self.repo_dir / "README.md").write_text("pixos monorepo")
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "initial pixos commit"], cwd=str(self.repo_dir), check=True)

        # Mock workspaces registry
        self.reg_file = self.tmp_path / "workspaces.json"
        os.environ["PIXOS_WORKSPACES_FILE"] = str(self.reg_file)

    def tearDown(self):
        os.environ.pop("PIXOS_WORKSPACES_FILE", None)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_audit_worktrees_full_classification(self):
        """Tests that audit_worktrees correctly categorizes merged, unmerged, orphan, and misplaced assets."""
        # 1. Create a merged branch in pixos
        subprocess.run(["git", "checkout", "-b", "wt/merged-feat"], cwd=str(self.repo_dir), check=True)
        (self.repo_dir / "merged.txt").write_text("done")
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "feat: merged feature"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "checkout", "main"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "merge", "wt/merged-feat"], cwd=str(self.repo_dir), check=True)

        # 2. Create an orphaned unmerged branch in pixos
        subprocess.run(["git", "checkout", "-b", "wt/orphan-feat"], cwd=str(self.repo_dir), check=True)
        (self.repo_dir / "orphan.txt").write_text("unmerged")
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "feat: unmerged orphan feature"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "checkout", "main"], cwd=str(self.repo_dir), check=True)

        # 3. Create a live unmerged worktree in pixos
        ws.add_worktree(slug="active-task", branch="wt/active-task", base="main", repo_dir=self.repo_dir)
        active_wt_path = self.repo_dir / "wt" / "active-task"
        (active_wt_path / "work.txt").write_text("in progress")
        subprocess.run(["git", "add", "-A"], cwd=str(active_wt_path), check=True)
        subprocess.run(["git", "commit", "-m", "work in progress"], cwd=str(active_wt_path), check=True)

        # 4. Create a misplaced worktree in dotfiles repo
        misplaced_wt = self.home_wt / "misplaced-task"
        subprocess.run(
            ["git", "worktree", "add", "-b", "wt/misplaced-task", str(misplaced_wt), "main"],
            cwd=str(self.home_dir), check=True
        )
        (misplaced_wt / "misplaced.txt").write_text("code in wrong repo")
        subprocess.run(["git", "add", "-A"], cwd=str(misplaced_wt), check=True)
        subprocess.run(["git", "commit", "-m", "feat: misplaced commit"], cwd=str(misplaced_wt), check=True)

        # Execute Audit
        audit = ws.audit_worktrees(repo_dir=self.repo_dir, baseline_ref="main")

        self.assertEqual(audit["repo"], str(self.repo_dir))
        self.assertEqual(audit["baseline_branch"], "main")
        self.assertEqual(audit["misplaced_count"], 1)
        self.assertGreaterEqual(audit["unmerged_count"], 3)  # misplaced + orphan + active wt

        class_map = {it["slug"]: it["classification"] for it in audit["items"]}
        self.assertEqual(class_map.get("misplaced-task"), "MISPLACED_REPO")
        self.assertEqual(class_map.get("active-task"), "UNMERGED_WITH_WORKTREE")
        self.assertEqual(class_map.get("orphan-feat"), "ORPHANED_BRANCH")
        self.assertEqual(class_map.get("merged-feat"), "MERGED_BRANCH")

    def test_reconcile_prune_merged(self):
        """prune_merged deletes branches that are fully merged into the baseline."""
        # Create a merged branch
        subprocess.run(["git", "checkout", "-b", "wt/clean-feat"], cwd=str(self.repo_dir), check=True)
        (self.repo_dir / "clean.txt").write_text("clean")
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "clean feat"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "checkout", "main"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "merge", "wt/clean-feat"], cwd=str(self.repo_dir), check=True)

        res = ws.reconcile_worktrees("prune_merged", repo_dir=self.repo_dir)
        self.assertTrue(res["success"])
        self.assertIn("wt/clean-feat", res["pruned_branches"])

        # Verify branch is gone
        br_check = subprocess.run(["git", "branch", "--list", "wt/clean-feat"], cwd=str(self.repo_dir), capture_output=True, text=True)
        self.assertEqual(br_check.stdout.strip(), "")

    def test_reconcile_promote_orphan_branch(self):
        """promote on an orphaned branch merges it directly into baseline."""
        subprocess.run(["git", "checkout", "-b", "wt/orphan-promo"], cwd=str(self.repo_dir), check=True)
        (self.repo_dir / "promo.txt").write_text("valuable code")
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "feat: promo orphan"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "checkout", "main"], cwd=str(self.repo_dir), check=True)

        res = ws.reconcile_worktrees("promote", target="orphan-promo", repo_dir=self.repo_dir)
        self.assertTrue(res["success"])
        self.assertTrue(res.get("merged"))

        # Verify promo.txt now exists in main
        self.assertTrue((self.repo_dir / "promo.txt").exists())

    def test_reconcile_archive(self):
        """archive creates a timestamped ref in refs/archive/wt/ and removes the active branch."""
        subprocess.run(["git", "checkout", "-b", "wt/stale-idea"], cwd=str(self.repo_dir), check=True)
        (self.repo_dir / "idea.txt").write_text("half baked")
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "wip idea"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "checkout", "main"], cwd=str(self.repo_dir), check=True)

        res = ws.reconcile_worktrees("archive", target="stale-idea", repo_dir=self.repo_dir)
        self.assertTrue(res["success"])
        self.assertIn("refs/archive/wt/stale-idea-", res["archived_to"])

        # Active branch should be deleted
        br_check = subprocess.run(["git", "branch", "--list", "wt/stale-idea"], cwd=str(self.repo_dir), capture_output=True, text=True)
        self.assertEqual(br_check.stdout.strip(), "")

        # Archive ref should exist
        ref_check = subprocess.run(["git", "rev-parse", "--verify", res["archived_to"]], cwd=str(self.repo_dir), capture_output=True, text=True)
        self.assertEqual(ref_check.returncode, 0)

    def test_reconcile_restore(self):
        """restore checks out an orphaned branch into a fresh worktree directory."""
        subprocess.run(["git", "checkout", "-b", "wt/revive-task"], cwd=str(self.repo_dir), check=True)
        (self.repo_dir / "revive.txt").write_text("revive me")
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "revive task commit"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "checkout", "main"], cwd=str(self.repo_dir), check=True)

        res = ws.reconcile_worktrees("restore", target="revive-task", repo_dir=self.repo_dir)
        self.assertTrue(res["success"])
        wt_dir = self.repo_dir / "wt" / "revive-task"
        self.assertTrue(wt_dir.is_dir())
        self.assertTrue((wt_dir / "revive.txt").exists())

    def test_reconcile_rescue_misplaced(self):
        """rescue_misplaced exports patches from dotfiles wt and applies to canonical pixos repo."""
        misplaced_wt = self.home_wt / "bugfix-port"
        subprocess.run(
            ["git", "worktree", "add", "-b", "wt/bugfix-port", str(misplaced_wt), "main"],
            cwd=str(self.home_dir), check=True
        )
        (misplaced_wt / "port_me.py").write_text("print('rescued')\n")
        subprocess.run(["git", "add", "-A"], cwd=str(misplaced_wt), check=True)
        subprocess.run(["git", "commit", "-m", "fix: misplaced bugfix commit"], cwd=str(misplaced_wt), check=True)

        res = ws.reconcile_worktrees("rescue_misplaced", target="bugfix-port", repo_dir=self.repo_dir)
        self.assertTrue(res["success"])
        rescued_path = Path(res["rescued_worktree"])
        self.assertTrue(rescued_path.is_dir())
        self.assertTrue((rescued_path / "port_me.py").exists())
        self.assertEqual((rescued_path / "port_me.py").read_text(), "print('rescued')\n")

        # Verify source in home_wt was pruned
        self.assertFalse(misplaced_wt.exists())

    def test_audit_worktrees_with_fleet(self):
        """audit_worktrees with include_fleet=True includes remote Zenoh leases."""
        from unittest.mock import patch
        mock_replies = [
            {
                "slug": "remote-stale-slug",
                "claimed_by_node": "inspiron",
                "status": "claimed",
                "updated_at": 1000.0,  # Old timestamp -> stale
                "active_hat": "auditor",
                "agent_id": "agent-remote-9",
            },
            {
                "slug": "remote-live-slug",
                "claimed_by_node": "bl",
                "status": "claimed",
                "updated_at": 9999999999.0,  # Future timestamp -> claimed
                "active_hat": "developer",
                "agent_id": "agent-remote-10",
            }
        ]
        with patch("pixie.mesh_client.query_fleet_worktrees", return_value={"ok": True, "replies": [mock_replies]}):
            audit = ws.audit_worktrees(repo_dir=self.repo_dir, baseline_ref="main", include_fleet=True)
            class_map = {it["slug"]: it["classification"] for it in audit["items"]}
            self.assertEqual(class_map.get("remote-stale-slug"), "REMOTE_STALE")
            self.assertEqual(class_map.get("remote-live-slug"), "REMOTE_CLAIMED")
            self.assertGreaterEqual(audit["remote_stale_count"], 1)

    def test_reconcile_rescue_remote(self):
        """rescue_remote revokes Zenoh lock, creates local branch & worktree."""
        from unittest.mock import patch
        with patch("pixie.mesh_client.release_mesh_lease", return_value={"ok": True}) as mock_rel, \
             patch("pixie.mesh_client.publish_worktree_lease", return_value={"ok": True}) as mock_pub:
            res = ws.reconcile_worktrees("rescue_remote", target="task-fleet-99", remote_node="inspiron", repo_dir=self.repo_dir)
            self.assertTrue(res["success"])
            self.assertEqual(res["remote_node"], "inspiron")
            self.assertEqual(res["slug"], "task-fleet-99")
            self.assertEqual(res["branch"], "wt/task-fleet-99")
            wt_path = Path(res["worktree_path"])
            self.assertTrue(wt_path.is_dir())
            mock_rel.assert_called_with("worktree:task-fleet-99")
            mock_pub.assert_called()


if __name__ == "__main__":
    unittest.main()
