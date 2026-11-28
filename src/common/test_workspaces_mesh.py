#!/usr/bin/env python3
"""test_workspaces_mesh.py — Unit tests for Zenoh Git Worktree Mesh Synchronization (Branch C)."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common import workspaces


class TestWorkspacesMesh(unittest.TestCase):

    @patch("os.path.isdir", return_value=True)
    @patch("pixie.mesh_client.publish_worktree_lease")
    @patch("common.workspaces.save_registry")
    @patch("common.workspaces.load_registry")
    @patch("common.workspaces.resolve_claim_path")
    @patch("common.workspaces.session_identity")
    @patch("common.workspaces.repo_branch")
    def test_claim_publishes_worktree_mesh_lease(
        self, mock_branch, mock_me, mock_resolve, mock_load, mock_save, mock_publish, mock_isdir
    ):
        mock_resolve.return_value = "~/pixos/wt/wt-auth"
        mock_me.return_value = "agent-1"
        mock_load.return_value = {"claims": {}}
        mock_branch.return_value = "wt/wt-auth"

        res = workspaces.claim("~/pixos/wt/wt-auth", session="agent-1", hat="developer")
        self.assertIn("path", res)
        mock_publish.assert_called_once_with(
            slug="wt-auth",
            branch="wt/wt-auth",
            hat="developer",
            agent_id="agent-1",
            status="claimed",
        )

    @patch("pixie.mesh_client.publish_worktree_lease")
    @patch("common.workspaces.save_registry")
    @patch("common.workspaces.load_registry")
    @patch("common.workspaces.resolve_claim_path")
    @patch("common.workspaces.session_identity")
    def test_release_publishes_worktree_mesh_lease(
        self, mock_me, mock_resolve, mock_load, mock_save, mock_publish
    ):
        mock_resolve.return_value = "~/pixos/wt/wt-auth"
        mock_me.return_value = "agent-1"
        mock_load.return_value = {
            "claims": {
                "~/pixos/wt/wt-auth": {"session": "agent-1", "node": "node-a"}
            }
        }

        res = workspaces.release("~/pixos/wt/wt-auth", session="agent-1")
        self.assertTrue(res.get("released"))
        mock_publish.assert_called_once_with(
            slug="wt-auth",
            status="released",
        )

    @patch("pixie.mesh_client.query_fleet_worktrees")
    @patch("common.workspaces.repo_toplevel")
    @patch("common.workspaces.worktree_main_repo")
    def test_add_worktree_collision_guard_raises(
        self, mock_main_repo, mock_top, mock_query
    ):
        mock_main_repo.return_value = None
        mock_top.return_value = "~/pixos"
        mock_query.return_value = {
            "ok": True,
            "values": [
                {
                    "slug": "wt-auth",
                    "claimed_by_node": "remote-node-b",
                    "status": "claimed",
                }
            ],
        }

        with self.assertRaises(ValueError) as ctx:
            workspaces.add_worktree("wt-auth", repo_dir=Path("~/pixos"))
        self.assertIn("actively claimed by node 'remote-node-b'", str(ctx.exception))

    @patch("pixie.mesh_client.query_fleet_worktrees")
    @patch("pixie.mesh_client.is_mesh_available")
    @patch("common.workspaces.list_worktrees")
    @patch("common.workspaces.repo_toplevel")
    def test_collect_fleet_worktrees_zenoh_fast_path(
        self, mock_top, mock_list_local, mock_mesh_avail, mock_mesh_query
    ):
        mock_top.return_value = "~/pixos"
        mock_list_local.return_value = [{"slug": "wt-local", "branch": "wt/wt-local"}]
        mock_mesh_avail.return_value = True
        mock_mesh_query.return_value = {
            "ok": True,
            "values": [
                {
                    "slug": "wt-remote",
                    "branch": "wt/wt-remote",
                    "claimed_by_node": "inspiron",
                    "status": "claimed",
                    "active_hat": "developer",
                    "dirty": False,
                    "head_commit": "c0ffee",
                }
            ],
        }

        wts = workspaces.collect_fleet_worktrees()
        self.assertEqual(len(wts), 2)
        remote_entry = next((w for w in wts if w["slug"] == "wt-remote"), None)
        self.assertIsNotNone(remote_entry)
        self.assertEqual(remote_entry["node"], "inspiron")
        self.assertTrue(remote_entry.get("mesh_fast_path"))

    @patch("subprocess.run")
    @patch("pixie.mesh_client.publish_worktree_lease")
    @patch("common.workspaces.mark_worktree_transferred")
    @patch("common.workspaces.claim_for")
    @patch("common.workspaces.worktree_pool_dir")
    @patch("common.workspaces.repo_toplevel")
    def test_handoff_worktree_two_phase_and_divergence(
        self, mock_top, mock_pool, mock_claim_for, mock_mark, mock_publish, mock_subproc
    ):
        mock_top.return_value = "~/pixos"
        mock_wt_dir = MagicMock(spec=Path)
        mock_wt_dir.exists.return_value = True
        mock_wt_dir.resolve.return_value = Path("~/pixos/wt/wt-sync")
        mock_pool.return_value = MagicMock(__truediv__=lambda s, k: mock_wt_dir)
        mock_claim_for.return_value = {"session": "sess-1", "hat": "developer"}

        # Simulate git command outcomes:
        # 1: git status -> clean
        # 2: git branch -> wt/wt-sync
        # 3: git push -> ok (returncode 0)
        # 4: git merge-base -> diverged (returncode 1)
        # 5: git branch wt/...-diverged-... -> ok
        # 6: ssh remote setup -> ok
        def mock_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stdout = ""
            m.stderr = ""
            if "status" in cmd:
                m.stdout = ""
            elif "branch" in cmd and "--show-current" in cmd:
                m.stdout = "wt/wt-sync"
            elif "--is-ancestor" in cmd:
                m.returncode = 1  # diverged!
            return m

        mock_subproc.side_effect = mock_run

        res = workspaces.handoff_worktree("wt-sync", target_host="inspiron")
        self.assertTrue(res.get("success"))

        # Verify phase 1 and phase 2 publishes
        publish_statuses = [call.kwargs.get("status") for call in mock_publish.call_args_list]
        self.assertIn("transferring", publish_statuses)
        self.assertIn("transferred", publish_statuses)


if __name__ == "__main__":
    unittest.main()
