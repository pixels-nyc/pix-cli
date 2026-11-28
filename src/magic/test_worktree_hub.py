#!/usr/bin/env python3
"""Unit tests for Magic Worktree Hub and Jujutsu (jj) integration."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

_CLI_SRC = str(Path(__file__).resolve().parent.parent)
if _CLI_SRC not in sys.path:
    sys.path.insert(0, _CLI_SRC)

try:
    from magic import worktree_hub as wth
except ImportError:
    import worktree_hub as wth
sys.modules["worktree_hub"] = wth


class TestWorktreeHub(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.repo_dir = Path(self.tmp_dir) / "test_repo"
        self.repo_dir.mkdir(parents=True)
        # Initialize test git repo
        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.repo_dir), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.repo_dir), check=True)
        # Create initial commit
        readme = self.repo_dir / "README.md"
        readme.write_text("# Test Repo\n")
        subprocess.run(["git", "add", "README.md"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(self.repo_dir), check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_clean_slug(self):
        self.assertEqual(wth.clean_slug("Fix Task #86: Modal TUI!"), "fix-task-86-modal-tui")
        self.assertEqual(wth.clean_slug("  Architecture Overview  "), "architecture-overview")
        self.assertEqual(wth.clean_slug(""), "unnamed")

    def test_resolve_entity_slug(self):
        self.assertEqual(wth.resolve_entity_slug("task", {"id": 86}), "task-86")
        self.assertEqual(wth.resolve_entity_slug("note", {"title": "Release Notes"}), "note-release-notes")
        self.assertEqual(wth.resolve_entity_slug("calendar", {"id": "agenda-1031"}), "cal-agenda-1031")

    def test_resolve_target_repo(self):
        # Explicit repo
        res = wth.resolve_target_repo("task", {"repo_path": str(self.repo_dir)})
        self.assertEqual(res, self.repo_dir)

        # Default fallback
        res_default = wth.resolve_target_repo("task", {}, default_repo=self.repo_dir)
        self.assertEqual(res_default, self.repo_dir)

    def test_resolve_or_create_entity_worktree(self):
        item = {"id": 101, "title": "Parallel Worker Stream"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "mock colocated")), \
             patch("worktree_hub.get_jj_change_id", return_value="mzvw"):
            res = wth.resolve_or_create_entity_worktree("task", item, hat="developer", repo_hint=self.repo_dir)
            self.assertTrue(res["success"])
            self.assertEqual(res["slug"], "task-101")
            wt_path = Path(res["path"])
            self.assertTrue(wt_path.exists())
            self.assertTrue(res["has_jj"])
            self.assertEqual(res["jj_change_id"], "mzvw")

            # Subsequent call reuses the existing worktree
            res2 = wth.resolve_or_create_entity_worktree("task", item, hat="developer", repo_hint=self.repo_dir)
            self.assertTrue(res2["success"])
            self.assertTrue(res2.get("reused"))
            self.assertEqual(res2["path"], res["path"])

    def test_get_entity_worktree_status(self):
        item = {"id": 102, "title": "Inspection Task"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)
            self.assertTrue(res["success"])

        status = wth.get_entity_worktree_status("task", item, repo_hint=self.repo_dir)
        self.assertIsNotNone(status)
        self.assertEqual(status["slug"], "task-102")
        self.assertEqual(status["status"], "clean")

    def test_promote_entity_worktree(self):
        item = {"id": 103, "title": "Promote Me"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)
            wt_path = Path(res["path"])

        # Create a file change in the worktree
        new_file = wt_path / "stream.txt"
        new_file.write_text("parallel stream output\n")

        with patch("worktree_hub.ws.promote_worktree", return_value={"promoted": True, "target": "main"}), \
             patch("worktree_hub.rebase_entity_worktree", return_value={"success": True, "rebased": True, "has_conflict": False}):
            prom_res = wth.promote_entity_worktree(res["slug"], repo_dir=self.repo_dir, run_tests=False)
            self.assertTrue(prom_res["success"])

    def test_discover_test_gate_cmd(self):
        # 1. Config override via .gate-tests
        gate_file = self.repo_dir / ".gate-tests"
        gate_file.write_text("pixos test cli/tests/unit/test_magic.py\n")
        cmd = wth.discover_test_gate_cmd(self.repo_dir)
        self.assertEqual(cmd, ["pixos", "test", "cli/tests/unit/test_magic.py"])
        gate_file.unlink()

        # 2. Rust Cargo.toml
        cargo_file = self.repo_dir / "Cargo.toml"
        cargo_file.write_text("[package]\nname = 'test'\n")
        with patch("shutil.which", return_value="/bin/cargo"):
            cmd = wth.discover_test_gate_cmd(self.repo_dir)
            self.assertEqual(cmd, ["cargo", "test"])
        cargo_file.unlink()

    def test_detect_worktree_conflict(self):
        cinfo = wth.detect_worktree_conflict(self.repo_dir)
        self.assertFalse(cinfo["has_conflict"])
        self.assertEqual(cinfo["summary"], "clean")

        # Mock conflict in git
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="UU file1.py\nAA file2.py\n")
            cinfo_conflict = wth.detect_worktree_conflict(self.repo_dir)
            self.assertTrue(cinfo_conflict["has_conflict"])
            self.assertIn("file1.py", cinfo_conflict["conflicting_files"])
            self.assertIn("file2.py", cinfo_conflict["conflicting_files"])

    def test_rebase_entity_worktree_and_conflict_handling(self):
        item = {"id": 104, "title": "Rebase Test"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)

        wt_dir = Path(res["path"])
        (wt_dir / ".jj").mkdir(exist_ok=True)

        # Clean Jujutsu rebase
        with patch("shutil.which", return_value="/bin/jj"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("worktree_hub.detect_worktree_conflict", return_value={"has_conflict": False, "conflicting_files": []}):
            mock_run.return_value = MagicMock(returncode=0, stdout="")
            reb_res = wth.rebase_entity_worktree(res["path"], repo_dir=self.repo_dir)
            self.assertTrue(reb_res["success"])
            self.assertFalse(reb_res["has_conflict"])

        # Conflict Jujutsu rebase (First-class conflict graph)
        with patch("shutil.which", return_value="/bin/jj"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run") as mock_run, \
             patch("worktree_hub.detect_worktree_conflict", return_value={"has_conflict": True, "conflicting_files": ["app.py"]}):
            mock_run.return_value = MagicMock(returncode=0, stdout="")
            reb_res = wth.rebase_entity_worktree(res["path"], repo_dir=self.repo_dir)
            self.assertTrue(reb_res["success"])
            self.assertTrue(reb_res["has_conflict"])
            self.assertEqual(reb_res["status"], "conflict")

    def test_spawn_ai_arbiter(self):
        item = {"id": 105, "title": "Arbiter Test"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            arb_res = wth.spawn_ai_arbiter(res["path"], repo_dir=self.repo_dir, harness="agy")
            self.assertTrue(arb_res["success"])
            self.assertEqual(arb_res["status"], "arbiter_spawned")
            self.assertIn("arbiter-task-105", arb_res["session"])

    def test_handoff_worktree_persona(self):
        item = {"id": 106, "title": "Handoff Test"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)

        handoff = wth.handoff_worktree_persona(res["slug"], new_hat="tester", prompt="Run verification suites", repo_dir=self.repo_dir)
        self.assertTrue(handoff["success"])
        self.assertEqual(handoff["hat"], "tester")
        self.assertEqual(handoff["slug"], "task-106")

    def test_record_worktree_tombstone(self):
        with tempfile.TemporaryDirectory() as tmp_home:
            with patch("pathlib.Path.home", return_value=Path(tmp_home)):
                wth.record_worktree_tombstone("task-107", "/tmp/wt/task-107", "reaped", {"tests": "passed"})
                tomb_file = Path(tmp_home) / ".config" / "pixos" / "worktree_tombstones.json"
                self.assertTrue(tomb_file.exists())
                import json
                entries = json.loads(tomb_file.read_text())
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["slug"], "task-107")

    def test_create_arbiter_snapshot(self):
        snapshot = wth.create_arbiter_snapshot(self.repo_dir)
        self.assertTrue(snapshot.startswith("refs/pixos/arbiter-backup/"))
        # Verify git ref was actually updated
        res = subprocess.run(["git", "rev-parse", snapshot], cwd=str(self.repo_dir), capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)

    def test_accept_worktree_branch(self):
        item = {"id": 108, "title": "Conflict Branch Test"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)
            wt_path = Path(res["path"])

        # Create a mock conflict file
        test_file = wt_path / "conflict.py"
        test_file.write_text("<<<<<<< ours\nprint('ours')\n=======\nprint('theirs')\n>>>>>>> theirs\n")

        with patch("worktree_hub.detect_worktree_conflict") as mock_dc, \
             patch("subprocess.run") as mock_subrun:
            # First call has conflict, second call is clean
            mock_dc.side_effect = [
                {"has_conflict": True, "conflicting_files": ["conflict.py"]},
                {"has_conflict": False, "conflicting_files": []},
            ]
            mock_subrun.return_value = MagicMock(returncode=0, stdout="", stderr="")
            res_ours = wth.accept_worktree_branch(str(wt_path), side="ours", repo_dir=self.repo_dir)
            self.assertTrue(res_ours["success"])
            self.assertEqual(res_ours["side"], "ours")
            self.assertFalse(res_ours["has_conflict"])
            self.assertTrue(res_ours["snapshot_ref"].startswith("refs/pixos/arbiter-backup/"))

    def test_run_worktree_tests(self):
        item = {"id": 109, "title": "Test Gate Runner"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)
            wt_path = Path(res["path"])

        with patch("worktree_hub.discover_test_gate_cmd", return_value=["pytest", "-q"]), \
             patch("subprocess.run") as mock_subrun:
            mock_subrun.return_value = MagicMock(returncode=0, stdout="3 passed in 0.12s", stderr="")
            passed, out = wth.run_worktree_tests(str(wt_path), repo_dir=self.repo_dir)
            self.assertTrue(passed)
            self.assertIn("3 passed", out)

            # Failure case
            mock_subrun.return_value = MagicMock(returncode=1, stdout="", stderr="1 failed")
            passed_f, out_f = wth.run_worktree_tests(str(wt_path), repo_dir=self.repo_dir)
            self.assertFalse(passed_f)
            self.assertIn("1 failed", out_f)

    def test_open_conflict_editor(self):
        item = {"id": 110, "title": "Editor Launch Test"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)
            wt_path = Path(res["path"])

        with patch("shutil.which", return_value="/usr/bin/foot"), \
             patch("subprocess.Popen") as mock_popen:
            mock_popen.return_value = MagicMock()
            ok = wth.open_conflict_editor(str(wt_path), repo_dir=self.repo_dir)
            self.assertTrue(ok)
            self.assertTrue(mock_popen.called)

    def test_open_conflict_editor_exports_trix_back_nav(self):
        item = {"id": 111, "title": "Back Nav Env Test"}
        with patch("worktree_hub.ensure_colocated_jj", return_value=(True, "colocated")):
            res = wth.resolve_or_create_entity_worktree("task", item, repo_hint=self.repo_dir)
            wt_path = Path(res["path"])

        with patch("shutil.which", return_value="/usr/bin/foot"), \
             patch("subprocess.Popen") as mock_popen, \
             patch.dict(os.environ, {"EDITOR": "nvim"}, clear=False):
            mock_popen.return_value = MagicMock()
            ok = wth.open_conflict_editor(str(wt_path), repo_dir=self.repo_dir)
            self.assertTrue(ok)
            child_env = mock_popen.call_args[1].get("env", {})
            self.assertEqual(child_env.get("TRIX_BACK_NAV"), "1")
            self.assertEqual(child_env.get("TRIX_WORKTREE"), str(wt_path))
            self.assertTrue(child_env.get("TRIX_VERDICT_FILE", "").endswith(".trix-verdict.json"))

    def test_read_nvim_verdict_consumes_sidecar(self):
        verdict = self.repo_dir / ".trix-verdict.json"
        verdict.write_text('{"event": "swarm_arbitrate_verdict", "choice": "nvim_resolved", "files": ["a.py"]}')
        with patch("worktree_hub.resolve_worktree_path", return_value=self.repo_dir):
            data = wth.read_nvim_verdict("task-x")
        self.assertEqual(data.get("choice"), "nvim_resolved")
        self.assertEqual(data.get("files"), ["a.py"])
        self.assertFalse(verdict.exists(), "verdict must be consumed, never double-applied")

    def test_read_nvim_verdict_missing_returns_empty(self):
        with patch("worktree_hub.resolve_worktree_path", return_value=self.repo_dir):
            self.assertEqual(wth.read_nvim_verdict("task-x"), {})

    def test_dispatch_remote_worktree_agent(self):
        # 1. Local node dispatch
        with patch("worktree_hub.resolve_or_create_entity_worktree") as mock_rw, \
             patch("subprocess.run") as mock_run:
            mock_rw.return_value = {"success": True, "path": str(self.repo_dir)}
            mock_run.return_value = MagicMock(returncode=0)
            res_local = wth.dispatch_remote_worktree_agent(
                node="local",
                slug="task-201-local",
                hat="coordinator",
                objective="Coordinate DAG",
                repo_dir=self.repo_dir,
            )
            self.assertTrue(res_local["success"])
            self.assertEqual(res_local["node"], "local")
            self.assertIn("pixos-swarm-task-201-local", res_local["session"])

        # 2. Remote node dispatch over SSH
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            res_remote = wth.dispatch_remote_worktree_agent(
                node="bl",
                slug="task-201-bl",
                hat="developer",
                objective="Develop feature on bl",
                repo_dir=self.repo_dir,
            )
            self.assertTrue(res_remote["success"])
            self.assertEqual(res_remote["node"], "bl")
            self.assertEqual(res_remote["hat"], "developer")

    def test_fetch_and_integrate_remote_worker(self):
        with patch("worktree_hub.resolve_worktree_path", return_value=self.repo_dir), \
             patch("worktree_hub.detect_worktree_conflict") as mock_dc, \
             patch("subprocess.run") as mock_run:
            mock_dc.return_value = {"has_conflict": False, "conflicting_files": []}
            mock_run.return_value = MagicMock(returncode=0, stdout="Merge made by the 'ort' strategy.", stderr="")
            int_res = wth.fetch_and_integrate_remote_worker(
                node="bl",
                slug="task-202-bl",
                staging_slug="task-202-staging",
                repo_dir=self.repo_dir,
            )
            self.assertTrue(int_res["success"])
            self.assertFalse(int_res["has_conflict"])
            self.assertEqual(int_res["node"], "bl")


if __name__ == "__main__":
    unittest.main()
