#!/usr/bin/env python3
"""test_workspaces.py — Unit tests for workspace claims and git summaries."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common.workspaces import (
    add_worktree,
    audit_worktrees,
    claim_state,
    clear_toplevel_cache,
    ensure_workspace_trusted,
    find_worktree_for_task,
    get_staged_git_summary,
    get_user_home,
    get_worktree_diffstat,
    is_transient_untracked_file,
    pid_alive,
    promote_worktree,
    promote_worktree_for_task,
    reconcile_worktrees,
    remove_worktree,
    repo_toplevel,
    score_diff_size,
    verify_worktree_safe_to_complete,
    worktree_pool_dir,
)


class TestClaimState(unittest.TestCase):
    def test_dead_pid_beats_fresh_heartbeat(self):
        # A confirmed-dead local PID is dead even with a fresh
        # heartbeat — recency must not resurrect it past reaps.
        import time
        host = __import__("socket").gethostname()
        self.assertEqual(
            claim_state({"pid": 999999999, "host": host,
                         "updated": time.time()}),
            "dead")
        self.assertFalse(pid_alive(999999999, host))

    def test_live_pid_stays_live(self):
        host = __import__("socket").gethostname()
        self.assertEqual(
            claim_state({"pid": os.getpid(), "host": host,
                         "updated": 0}),
            "live")

    def test_remote_fresh_heartbeat_stays_live(self):
        import time
        self.assertEqual(
            claim_state({"pid": 1, "host": "definitely-remote-host",
                         "updated": time.time()}),
            "live")

    def test_remote_stale_is_unknown(self):
        self.assertEqual(
            claim_state({"pid": 1, "host": "definitely-remote-host",
                         "updated": 0}),
            "unknown")


@unittest.skipUnless(shutil.which("git"), "git required")
class TestStagedGitSummary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ws-summary-")
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        Path(self.tmp, "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", "base")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args):
        subprocess.run(
            ["git"] + list(args), cwd=self.tmp, capture_output=True,
            text=True, timeout=30, check=True)

    def test_clean_tree_reports_no_staged_changes(self):
        summary = get_staged_git_summary(self.tmp)
        self.assertEqual(summary["diffstat"], "no staged changes")
        self.assertEqual(summary["files_changed"], [])

    def test_unstaged_and_untracked_counts_shown(self):
        Path(self.tmp, "base.txt").write_text("base\nmodified\n", encoding="utf-8")
        Path(self.tmp, "new.txt").write_text("new\n", encoding="utf-8")
        summary = get_staged_git_summary(self.tmp)
        self.assertEqual(
            summary["diffstat"], "no staged changes (1 unstaged, 1 untracked)")

    def test_staged_diffstat_preferred(self):
        Path(self.tmp, "base.txt").write_text("base\nmodified\n", encoding="utf-8")
        self._git("add", "base.txt")
        summary = get_staged_git_summary(self.tmp)
        self.assertIn("changed", summary["diffstat"])
        self.assertEqual(summary["files_changed"], ["base.txt"])

    def test_numstat_counts_insertions_deletions(self):
        Path(self.tmp, "base.txt").write_text("l1\nl2\nl3\n", encoding="utf-8")
        self._git("add", "base.txt")
        summary = get_staged_git_summary(self.tmp)
        self.assertEqual(summary["insertions"], 3)
        self.assertEqual(summary["deletions"], 1)

    def test_empty_staged_has_zero_counts(self):
        summary = get_staged_git_summary(self.tmp)
        self.assertEqual(summary["insertions"], 0)
        self.assertEqual(summary["deletions"], 0)


class TestScoreDiffSize(unittest.TestCase):
    def test_tier_boundaries(self):
        cases = [
            ((1, 5), (0.2, "trivial")),
            ((2, 20), (0.2, "trivial")),
            ((3, 20), (0.4, "small")),
            ((2, 21), (0.4, "small")),
            ((10, 200), (0.4, "small")),
            ((11, 200), (0.6, "medium")),
            ((10, 201), (0.6, "medium")),
            ((50, 2000), (0.6, "medium")),
            ((51, 0), (0.8, "large")),
            ((1, 2001), (0.8, "large")),
        ]
        for (n_files, n_lines), (score, tier) in cases:
            with self.subTest(n_files=n_files, n_lines=n_lines):
                got = score_diff_size(n_files, n_lines)
                self.assertEqual(got["risk_score"], score)
                self.assertEqual(got["tier"], tier)

    def test_unknown_sizes_stay_high(self):
        for n_files, n_lines in ((None, 5), (5, None), (None, None)):
            with self.subTest(n_files=n_files, n_lines=n_lines):
                got = score_diff_size(n_files, n_lines)
                self.assertEqual(got["risk_score"], 0.8)
                self.assertEqual(got["tier"], "unknown")


class TestGetUserHomeHermetic(unittest.TestCase):
    """get_user_home honors the scrubbed HOME under hermetic guard."""

    def test_hermetic_uses_scrubbed_home(self):
        with tempfile.TemporaryDirectory(prefix="ws-home-") as tmp:
            old_guard = os.environ.get("HERMETIC_GUARD")
            old_home = os.environ.get("HOME")
            os.environ["HERMETIC_GUARD"] = "1"
            os.environ["HOME"] = tmp
            try:
                self.assertEqual(get_user_home(), Path(tmp))
            finally:
                if old_guard is None:
                    os.environ.pop("HERMETIC_GUARD", None)
                else:
                    os.environ["HERMETIC_GUARD"] = old_guard
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home


@unittest.skipUnless(shutil.which("git"), "git required")
class TestWorktreeDiffstatUntracked(unittest.TestCase):
    def test_untracked_files_excluded(self):
        # Untracked files must not inflate files_count while
        # --shortstat ignores them (mismatched "• N files" summaries).
        with tempfile.TemporaryDirectory(prefix="ws-diffstat-") as tmp:
            subprocess.run(["git", "init", "-q", "-b", "main", tmp],
                           check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"],
                           cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@x"],
                           cwd=tmp, check=True, capture_output=True)
            Path(tmp, "tracked.txt").write_text("a\n")
            subprocess.run(["git", "add", "."], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp,
                           check=True, capture_output=True)
            Path(tmp, "tracked.txt").write_text("a\nb\n")
            for i in range(3):
                Path(tmp, f"untracked-{i}.txt").write_text("x\n")
            d = get_worktree_diffstat(tmp)
            self.assertEqual(d["files_count"], 1)
            self.assertEqual(d["insertions"], 1)
            self.assertEqual(d["files"][0]["path"], "tracked.txt")

    def test_clean_tree_reports_clean(self):
        with tempfile.TemporaryDirectory(prefix="ws-diffstat-") as tmp:
            subprocess.run(["git", "init", "-q", "-b", "main", tmp],
                           check=True, capture_output=True)
            d = get_worktree_diffstat(tmp)
            self.assertTrue(d["clean"])
            self.assertEqual(d["summary"], "clean")


@unittest.skipUnless(shutil.which("git"), "git required")
class TestToplevelCache(unittest.TestCase):
    def setUp(self):
        clear_toplevel_cache()

    def tearDown(self):
        clear_toplevel_cache()

    def test_positive_hit_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", "-b", "main", tmp],
                           check=True, capture_output=True)
            with unittest.mock.patch(
                    "common.workspaces.subprocess.run",
                    wraps=subprocess.run) as spy:
                first = repo_toplevel(tmp)
                second = repo_toplevel(tmp)
            self.assertEqual(first, second)
            self.assertIsNotNone(first)
            git_calls = [c for c in spy.call_args_list
                         if "rev-parse" in str(c.args[0])]
            self.assertEqual(len(git_calls), 1)

    def test_miss_never_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = os.path.join(tmp, "plain")
            os.mkdir(plain)
            self.assertIsNone(repo_toplevel(plain))
            # Directory gains a repo: retry must resolve, not replay None.
            subprocess.run(["git", "init", "-q", "-b", "main", plain],
                           check=True, capture_output=True)
            self.assertEqual(repo_toplevel(plain), os.path.realpath(plain))

    def test_stale_hit_revalidated(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.mkdir(repo)
            subprocess.run(["git", "init", "-q", "-b", "main", repo],
                           check=True, capture_output=True)
            self.assertIsNotNone(repo_toplevel(repo))
            shutil.rmtree(repo)
            self.assertIsNone(repo_toplevel(repo))


class TestEnsureWorkspaceTrusted(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ws-trust-")
        self.fake_gemini_cli = Path(self.tmp, ".gemini", "antigravity-cli")
        self.fake_gemini_cli.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.fake_gemini_cli / "settings.json"
        self.settings_file.write_text('{"trustedWorkspaces": ["/existing/path"]}', encoding="utf-8")
        self.tf_file = Path(self.tmp, ".gemini", "trustedFolders.json")
        self.tf_file.write_text('{"/existing/path": "TRUST_PARENT"}', encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pre_authorizes_workspace_headless(self):
        target = os.path.join(self.tmp, "wt", "task-test-123")
        os.makedirs(target, exist_ok=True)
        with unittest.mock.patch("common.workspaces.get_user_home", return_value=self.tmp):
            res = ensure_workspace_trusted(target)
            self.assertTrue(res)

            import json
            with open(self.settings_file, "r", encoding="utf-8") as f:
                s_data = json.load(f)
            self.assertIn(os.path.realpath(target), s_data["trustedWorkspaces"])
            self.assertIn("/existing/path", s_data["trustedWorkspaces"])

            with open(self.tf_file, "r", encoding="utf-8") as f:
                tf_data = json.load(f)
            self.assertEqual(tf_data.get(os.path.realpath(target)), "TRUST_PARENT")

    def test_idempotent_no_duplicates(self):
        target = os.path.join(self.tmp, "wt", "task-test-456")
        os.makedirs(target, exist_ok=True)
        with unittest.mock.patch("common.workspaces.get_user_home", return_value=self.tmp):
            ensure_workspace_trusted(target)
            ensure_workspace_trusted(target)

            import json
            with open(self.settings_file, "r", encoding="utf-8") as f:
                s_data = json.load(f)
            self.assertEqual(s_data["trustedWorkspaces"].count(os.path.realpath(target)), 1)


class TestWorktreePromotionSafeguards(unittest.TestCase):
    def test_is_transient_untracked_file(self):
        self.assertTrue(is_transient_untracked_file("debug.log"))
        self.assertTrue(is_transient_untracked_file("test.tmp"))
        self.assertTrue(is_transient_untracked_file("__pycache__/foo.cpython-314.pyc"))
        self.assertTrue(is_transient_untracked_file(".pytest_cache/v/cache/nodeids"))
        self.assertTrue(is_transient_untracked_file(".ruff_cache/cache.json"))
        self.assertTrue(is_transient_untracked_file(".coverage"))

        self.assertFalse(is_transient_untracked_file("cli/src/main.py"))
        self.assertFalse(is_transient_untracked_file("src/lib.rs"))
        self.assertFalse(is_transient_untracked_file("README.md"))
        self.assertFalse(is_transient_untracked_file("run.sh"))
        self.assertFalse(is_transient_untracked_file("config.kdl"))

    def test_verify_worktree_safe_no_worktree(self):
        with unittest.mock.patch("common.workspaces.find_worktree_for_task", return_value=None):
            with unittest.mock.patch("common.workspaces.repo_toplevel", return_value=None):
                res = verify_worktree_safe_to_complete(task_id=999999)
                self.assertTrue(res["safe"])
                self.assertIsNone(res["worktree"])

    def test_verify_worktree_safe_forced_bypass(self):
        res = verify_worktree_safe_to_complete(task_id=123, force=True)
        self.assertTrue(res["safe"])
        self.assertTrue(res["forced"])

        with unittest.mock.patch.dict(os.environ, {"PIXOS_ALLOW_UNMERGED": "1"}):
            res_env = verify_worktree_safe_to_complete(task_id=123, force=False)
            self.assertTrue(res_env["safe"])
            self.assertTrue(res_env["forced"])

    def test_verify_worktree_blocks_on_dirty_source(self):
        mock_wt = Path("/tmp/mock-wt")
        with unittest.mock.patch("pathlib.Path.exists", return_value=True), \
             unittest.mock.patch("common.workspaces.find_worktree_for_task", return_value=mock_wt), \
             unittest.mock.patch("common.workspaces.worktree_main_repo", return_value=Path("/tmp/main")), \
             unittest.mock.patch("common.workspaces.repo_toplevel", return_value="/tmp/main"), \
             unittest.mock.patch("common.workspaces._reap_holderless_index_lock"), \
             unittest.mock.patch("subprocess.run") as mock_run:

            def fake_run(cmd, *args, **kwargs):
                m = unittest.mock.MagicMock()
                m.returncode = 0
                if "status" in cmd:
                    m.stdout = " M cli/src/tasks/tasks.py\n?? test.log\n"
                elif "rev-list" in cmd:
                    m.stdout = "0\n"
                return m

            mock_run.side_effect = fake_run

            res = verify_worktree_safe_to_complete(task_id=123)
            self.assertFalse(res["safe"])
            self.assertIn("cli/src/tasks/tasks.py", res["dirty_files"])
            self.assertNotIn("test.log", res["dirty_files"])

    def test_verify_worktree_blocks_on_unmerged_commits(self):
        mock_wt = Path("/tmp/mock-wt")
        with unittest.mock.patch("pathlib.Path.exists", return_value=True), \
             unittest.mock.patch("common.workspaces.find_worktree_for_task", return_value=mock_wt), \
             unittest.mock.patch("common.workspaces.worktree_main_repo", return_value=Path("/tmp/main")), \
             unittest.mock.patch("common.workspaces.repo_toplevel", return_value="/tmp/main"), \
             unittest.mock.patch("common.workspaces._reap_holderless_index_lock"), \
             unittest.mock.patch("common.workspaces._resolve_worktree_branch", return_value="wt/task-123"), \
             unittest.mock.patch("common.workspaces.repo_branch", return_value="node/tp"), \
             unittest.mock.patch("subprocess.run") as mock_run:

            def fake_run(cmd, *args, **kwargs):
                m = unittest.mock.MagicMock()
                m.returncode = 0
                if "status" in cmd:
                    m.stdout = ""
                elif "rev-list" in cmd:
                    m.stdout = "2\n"
                return m

            mock_run.side_effect = fake_run

            res = verify_worktree_safe_to_complete(task_id=123)
            self.assertFalse(res["safe"])
            self.assertEqual(res["unmerged_commits"], 2)
            self.assertEqual(res["wt_branch"], "wt/task-123")


class TestWorktreeAuditAndReconcile(unittest.TestCase):
    def test_audit_worktrees_summary_and_counts(self):
        res = audit_worktrees()
        self.assertIn("total_candidates", res)
        self.assertIn("unmerged_count", res)
        self.assertIn("items", res)
        self.assertEqual(res["total_candidates"], len(res["items"]))

    def test_reconcile_archive_dry_run(self):
        res = reconcile_worktrees(action="archive", target="task-test-arch", dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["action"], "archive")

    def test_reconcile_restore_dry_run(self):
        res = reconcile_worktrees(action="restore", target="task-test-rest", dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["action"], "restore")

    def test_reconcile_prune_merged_dry_run(self):
        res = reconcile_worktrees(action="prune_merged", dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["action"], "prune_merged")



class TestFollowupWorkerPid(unittest.TestCase):
    def test_followup_tracks_worker_pid_not_spawner(self):
        # Regression 2026-11-11: set_followup_claim stamped the spawner
        # CLI's PID, which exits at once; sweepers then read the live
        # worker's followup as "dead" and unlinked its symlink bridge.
        # resolve_worker_pid must prefer a live worker PID and the entry
        # must stay live while that worker runs.
        from common.workspaces import (
            claim_state, resolve_worker_pid, set_followup_claim,
            load_registry, save_registry,
        )
        worker = subprocess.Popen(["sleep", "30"])
        try:
            pid = resolve_worker_pid(
                session_id=None, worker_pid=worker.pid,
                tmux_session=None, fallback_pid=999999)
            self.assertEqual(pid, worker.pid)
            e = set_followup_claim(
                path="~/pixos", session="test-worker-pid-probe",
                worker_pid=worker.pid, force=True)
            try:
                self.assertEqual(e.get("pid"), worker.pid)
                self.assertEqual(claim_state(e), "live")
                # resolve_worker_pid never returns a dead PID: dead explicit
                # input falls through to live sources, never recorded.
                self.assertIsNone(resolve_worker_pid(
                    worker_pid=999999, fallback_pid=None))
                e2 = set_followup_claim(
                    path="~/pixos", session="test-worker-pid-probe",
                    worker_pid=999999, force=True)
                # Dead worker_pid input must not clobber the live worker PID.
                self.assertNotEqual(e2.get("pid"), 999999)
                self.assertEqual(claim_state(e2), "live")
            finally:
                data = load_registry()
                data.get("followups", {}).pop("test-worker-pid-probe", None)
                save_registry(data)
        finally:
            worker.terminate()
            worker.wait()

    def test_bridge_refcount_shared(self):
        # Two followups sharing one bridge: releasing one must not unlink
        # the bridge while the other is still live.
        from common.workspaces import (
            bridge_refcount, release_followup_claim, set_followup_claim,
            load_registry, save_registry,
        )
        import tempfile as _tf
        tmp = _tf.mkdtemp(prefix="ws-bridge-ref-")
        bridge = os.path.join(tmp, "wt-slug")
        try:
            os.symlink("~/pixos", bridge)
            set_followup_claim(path="~/pixos", session="test-ref-a",
                               symlink_bridge=bridge, force=True)
            set_followup_claim(path="~/pixos", session="test-ref-b",
                               symlink_bridge=bridge, force=True)
            try:
                self.assertEqual(bridge_refcount(bridge), 2)
                release_followup_claim(session="test-ref-a", unlink_bridge=True)
                self.assertTrue(os.path.islink(bridge))
                self.assertEqual(bridge_refcount(bridge), 1)
                release_followup_claim(session="test-ref-b", unlink_bridge=True)
                self.assertFalse(os.path.exists(bridge) or os.path.islink(bridge))
            finally:
                data = load_registry()
                for s in ("test-ref-a", "test-ref-b"):
                    data.get("followups", {}).pop(s, None)
                save_registry(data)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestFollowupHeartbeat(unittest.TestCase):
    def test_touch_followup_keeps_live_worker(self):
        # A live worker refreshing its own followup must stay "live"
        # even when the recorded PID predates a spawner exit; a dead
        # worker's entry must read dead so sweepers can reclaim it.
        from common.workspaces import (
            claim_state, set_followup_claim, touch_followup_claim,
            load_registry, save_registry,
        )
        worker = subprocess.Popen(["sleep", "30"])
        try:
            set_followup_claim(path="~/pixos",
                               session="test-heartbeat-probe",
                               worker_pid=worker.pid, force=True)
            try:
                ok = touch_followup_claim(session="test-heartbeat-probe")
                self.assertTrue(ok)
                data = load_registry()
                e = data.get("followups", {}).get("test-heartbeat-probe")
                self.assertEqual(claim_state(e), "live")
                self.assertEqual(e.get("pid"), worker.pid)
            finally:
                data = load_registry()
                data.get("followups", {}).pop("test-heartbeat-probe", None)
                save_registry(data)
        finally:
            worker.terminate()
            worker.wait()

    def test_touch_followup_dead_worker(self):
        from common.workspaces import (
            claim_state, set_followup_claim, touch_followup_claim,
            load_registry, save_registry,
        )
        e = set_followup_claim(path="~/pixos",
                               session="test-heartbeat-dead-probe",
                               force=True)
        try:
            # Entry recorded this process's PID (alive); fake its death.
            data = load_registry()
            ent = data.get("followups", {}).get("test-heartbeat-dead-probe")
            ent["pid"] = 999999
            save_registry(data)
            ok = touch_followup_claim(session="test-heartbeat-dead-probe")
            self.assertFalse(ok)
            self.assertEqual(
                claim_state(load_registry()["followups"]["test-heartbeat-dead-probe"]),
                "dead")
        finally:
            data = load_registry()
            data.get("followups", {}).pop("test-heartbeat-dead-probe", None)
            save_registry(data)


class TestRemoveWorktreeMainCheckoutGuard(unittest.TestCase):
    def test_remove_worktree_refuses_main_checkout(self):
        # Regression: 2026-11-11 `agent work done --prune` resolved the
        # worktree path to the main checkout and rmtree'd the monorepo.
        # remove_worktree must refuse when resolved == main checkout.
        tmp = tempfile.mkdtemp(prefix="ws-guard-")
        try:
            def _git(*args, cwd=tmp):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)

            _git("init", "-b", "main", "-q")
            _git("config", "user.email", "test@example.com")
            _git("config", "user.name", "Test")
            Path(tmp, "init.txt").write_text("init\n", encoding="utf-8")
            _git("add", "-A")
            _git("commit", "-qm", "initial")
            clear_toplevel_cache()
            with self.assertRaises(ValueError):
                remove_worktree(tmp, force=True, repo_dir=tmp)
            # Main checkout untouched.
            self.assertTrue(Path(tmp, "init.txt").exists())
            self.assertTrue(Path(tmp, ".git").exists())
            # Pool containment: a path outside <repo>/wt must also refuse,
            # even when it exists (mis-resolution must raise, never rmtree).
            outside = Path(tmp, "not-a-worktree")
            outside.mkdir()
            if hasattr(worktree_pool_dir(tmp), "mkdir"):
                worktree_pool_dir(tmp).mkdir(exist_ok=True)
            with self.assertRaises(ValueError):
                remove_worktree(str(outside), force=True, repo_dir=tmp)
            self.assertTrue(outside.exists())
        finally:
            clear_toplevel_cache()
            shutil.rmtree(tmp, ignore_errors=True)


class TestPromoteRehome(unittest.TestCase):
    def test_promote_prune_returns_rehome_target(self):
        # A caller sitting inside a pruned worktree must be told where
        # to re-home (live checkout) so it does not become a husk.
        import inspect
        sig = inspect.signature(promote_worktree)
        self.assertIn("rehome", sig.parameters)

    def test_promote_prune_rehome_result_keys(self):
        import inspect
        src = inspect.getsource(promote_worktree)
        self.assertIn("rehome_to", src)
        self.assertIn("worktree_removed", src)
        self.assertIn("symlink_bridge", src)

    def test_promote_symlink_bridge_e2e(self):
        orig_cwd = os.getcwd()
        tmp = tempfile.mkdtemp(prefix="ws-bridge-")
        try:
            def _git(*args, cwd=tmp):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)

            _git("init", "-b", "main", "-q")
            _git("config", "user.email", "test@example.com")
            _git("config", "user.name", "Test")
            Path(tmp, "init.txt").write_text("init\n", encoding="utf-8")
            _git("add", "-A")
            _git("commit", "-qm", "initial")

            # Add worktree
            wt_res = add_worktree("bridge-test", repo_dir=Path(tmp))
            wt_path = Path(wt_res["path"])
            self.assertTrue(wt_path.is_dir())

            # Commit a file inside worktree
            Path(wt_path, "feature.txt").write_text("feature\n", encoding="utf-8")
            _git("add", "-A", cwd=str(wt_path))
            _git("commit", "-qm", "feat: bridge test", cwd=str(wt_path))

            # Promote and auto_prune with rehome=True
            prom_res = promote_worktree("bridge-test", auto_prune=True, rehome=True, repo_dir=Path(tmp))
            self.assertTrue(prom_res.get("success"))
            self.assertTrue(prom_res.get("pruned"))
            self.assertEqual(prom_res.get("rehome_to"), str(Path(tmp).resolve()))

            # Verify symlink bridge exists and preserves toolchain legs
            bridge = prom_res.get("symlink_bridge")
            self.assertIsNotNone(bridge)
            self.assertTrue(os.path.islink(bridge))
            self.assertEqual(Path(bridge).resolve(), Path(tmp).resolve())

            # Verification command run inside the symlink bridge succeeds without os error 2
            stat_res = subprocess.run(["git", "status", "--short"], cwd=bridge, capture_output=True, text=True)
            self.assertEqual(stat_res.returncode, 0)

            # Re-creating worktree with same slug cleanly unlinks stale symlink
            wt2 = add_worktree("bridge-test", repo_dir=Path(tmp))
            self.assertTrue(Path(wt2["path"]).is_dir())
            self.assertFalse(Path(wt2["path"]).is_symlink())
        finally:
            os.chdir(orig_cwd)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reconcile_prune_merged_sweeps_dead_symlinks(self):
        orig_cwd = os.getcwd()
        tmp = tempfile.mkdtemp(prefix="ws-sweep-")
        try:
            def _git(*args, cwd=tmp):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)

            _git("init", "-b", "main", "-q")
            _git("config", "user.email", "test@example.com")
            _git("config", "user.name", "Test")
            Path(tmp, "init.txt").write_text("init\n", encoding="utf-8")
            _git("add", "-A")
            _git("commit", "-qm", "initial")

            # Create a dead symlink bridge under wt/
            pool_dir = Path(tmp, "wt")
            pool_dir.mkdir(parents=True, exist_ok=True)
            dead_symlink = pool_dir / "dead-agent-wt"
            os.symlink(tmp, dead_symlink)
            self.assertTrue(dead_symlink.is_symlink())

            # Run reconcile prune_merged
            rec_res = reconcile_worktrees(action="prune_merged", repo_dir=Path(tmp))
            self.assertTrue(rec_res.get("success"))
            self.assertFalse(dead_symlink.exists())
            self.assertFalse(dead_symlink.is_symlink())
        finally:
            os.chdir(orig_cwd)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_promote_tmux_shell_sync_guard(self):
        # Verify that promote_worktree inspects pane_current_command:
        # It sends `cd` only to interactive shells (bash/zsh), never to AI harnesses.
        import inspect
        src = inspect.getsource(promote_worktree)
        self.assertIn("pane_current_command", src)
        self.assertIn("send-keys", src)
        self.assertIn("bash", src)

    def test_verify_worktree_safe_to_complete_ignores_unrelated_cwd_for_task_id(self):
        with patch("common.workspaces.find_worktree_for_task", return_value=None), \
             patch("common.workspaces.repo_toplevel", return_value="/tmp/unrelated-wt"):
            res = verify_worktree_safe_to_complete(task_id=1281)
        self.assertTrue(res["safe"])
        self.assertIsNone(res["worktree"])

    def test_promote_worktree_fails_closed_when_commit_fails(self):
        orig_cwd = os.getcwd()
        tmp = tempfile.mkdtemp(prefix="ws-promote-fail-")
        try:
            def _git(*args, cwd=tmp):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)

            _git("init", "-b", "main", "-q")
            _git("config", "user.email", "test@example.com")
            _git("config", "user.name", "Test")
            Path(tmp, "init.txt").write_text("init\n", encoding="utf-8")
            _git("add", "-A")
            _git("commit", "-qm", "initial")

            wt_dir = Path(tmp) / "wt" / "fail-slug"
            _git("worktree", "add", "-b", "wt/fail-slug", str(wt_dir), "main", "-q")
            (wt_dir / "dirty.txt").write_text("unsaved work\n", encoding="utf-8")

            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and "commit" in cmd and kwargs.get("cwd") == str(wt_dir.resolve()):
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="simulated commit failure")
                return real_run(cmd, *args, **kwargs)

            with patch("common.workspaces.subprocess.run", side_effect=fake_run):
                with self.assertRaises(ValueError) as ctx:
                    promote_worktree(str(wt_dir), target_branch="main", auto_prune=True, rehome=False)
            self.assertIn("Failed committing changes", str(ctx.exception))
            self.assertTrue(wt_dir.exists())
            self.assertTrue((wt_dir / "dirty.txt").exists())
        finally:
            os.chdir(orig_cwd)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
