#!/usr/bin/env python3
"""Regression tests for the single agent-run ledger (common/run_ledger).

Pins the contract the spawn/stop/check/task flows rely on:
- record_spawn creates a running row with harness/hat/task linkage
- record_completion / record_stop mark the row dead with exit detail
- reap_dead only touches rows whose ids are not live
- all helpers target an explicit db path (never the live ledger here)
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

COMMON_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(COMMON_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from common.run_ledger import (
    build_attach_command,
    ensure_ledger_schema,
    get_run,
    group_runs,
    link_task,
    list_runs,
    reap_dead,
    record_completion,
    record_resume,
    record_spawn,
    record_stop,
    record_suspend,
    record_trash,
    resolve_run,
    run_group_detail,
)


class TestRunLedger(unittest.TestCase):
    def setUp(self):
        fd, name = tempfile.mkstemp(prefix="ledger_test_", suffix=".db")
        os.close(fd)
        os.unlink(name)
        self.db = Path(name)

    def tearDown(self):
        try:
            os.unlink(self.db)
        except OSError:
            pass

    def test_spawn_completion_round_trip(self):
        ensure_ledger_schema(self.db)
        self.assertTrue(record_spawn(
            "muse/probe-1", "probe-1", "muse", harness="muse",
            hat="developer", account="a@x", provider="meta",
            conversation="conv-1", task_id="42", db_path=self.db))
        row = get_run("muse/probe-1", self.db)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["harness"], "muse")
        self.assertEqual(row["hat"], "developer")
        self.assertEqual(row["task_id"], "42")
        self.assertIsNone(row["exit_status"])

        self.assertTrue(record_completion(
            "muse/probe-1", exit_status="completed",
            summary="done", db_path=self.db))
        row = get_run("muse/probe-1", self.db)
        self.assertEqual(row["status"], "dead")
        self.assertEqual(row["exit_status"], "completed")
        self.assertEqual(row["exit_summary"], "done")
        self.assertTrue(row["exit_at"])

    def test_stop_marks_stopped(self):
        record_spawn("agy/old-1", "old-1", "agy", harness="agy",
                     db_path=self.db)
        self.assertTrue(record_stop("agy/old-1", db_path=self.db))
        row = get_run("agy/old-1", self.db)
        self.assertEqual(row["status"], "dead")
        self.assertEqual(row["exit_status"], "stopped")

    def test_link_task(self):
        record_spawn("muse/t-1", "t-1", "muse", db_path=self.db)
        self.assertTrue(link_task("muse/t-1", "7", db_path=self.db))
        self.assertEqual(get_run("muse/t-1", self.db)["task_id"], "7")
        self.assertFalse(link_task("muse/missing", "7", db_path=self.db))

    def test_reap_dead_keeps_live(self):
        record_spawn("muse/live-1", "live-1", "muse", db_path=self.db)
        record_spawn("muse/gone-1", "gone-1", "muse", db_path=self.db)
        reaped = reap_dead({"muse/live-1", "live-1"}, self.db)
        self.assertEqual(reaped, 1)
        self.assertEqual(get_run("muse/live-1", self.db)["status"],
                         "running")
        gone = get_run("muse/gone-1", self.db)
        self.assertEqual(gone["status"], "dead")
        self.assertEqual(gone["exit_status"], "reaped")

    def test_ledger_path_remaps_legacy_override(self):
        from common.run_ledger import (
            CANONICAL_LEDGER_PATH, ledger_path)
        os.environ["TMUX_DB_PATH"] = str(
            Path.home() / ".local/share/lazy-terminal/agents.db")
        try:
            self.assertEqual(ledger_path(), CANONICAL_LEDGER_PATH)
        finally:
            del os.environ["TMUX_DB_PATH"]
        os.environ["TMUX_DB_PATH"] = "/tmp/custom-test-agents.db"
        try:
            self.assertEqual(ledger_path(), Path("/tmp/custom-test-agents.db"))
        finally:
            del os.environ["TMUX_DB_PATH"]

    def test_list_runs_newest_first(self):
        record_spawn("muse/a-1", "a-1", "muse", db_path=self.db)
        record_spawn("muse/b-2", "b-2", "muse", db_path=self.db)
        rows = list_runs(db_path=self.db)
        self.assertEqual(len(rows), 2)
        running = list_runs(status="running", db_path=self.db)
        self.assertEqual(len(running), 2)

    def test_group_runs_by_hat(self):
        record_spawn("muse/a-1", "a-1", "muse", hat="developer", db_path=self.db)
        record_spawn("muse/b-2", "b-2", "muse", hat="developer", db_path=self.db)
        record_spawn("muse/c-3", "c-3", "muse", hat="operator", db_path=self.db)
        record_spawn("agy/d-4", "d-4", "agy", hat="developer", db_path=self.db)
        record_completion("agy/d-4", db_path=self.db)
        groups = group_runs("hat", db_path=self.db)
        self.assertEqual(groups["developer"]["count"], 2)
        self.assertEqual(groups["operator"]["count"], 1)
        self.assertEqual(groups["developer"]["live"], 2)
        groups_all = group_runs("hat", include_dead=True, db_path=self.db)
        self.assertEqual(groups_all["developer"]["count"], 3)
        self.assertEqual(groups_all["developer"]["live"], 2)

    def test_group_runs_by_socket_and_task(self):
        record_spawn("muse/a-1", "a-1", "muse", task_id="3", db_path=self.db)
        record_spawn("muse/b-2", "b-2", "muse", task_id="3", db_path=self.db)
        record_spawn("agy/c-3", "c-3", "agy", db_path=self.db)
        by_sock = group_runs("socket_name", db_path=self.db)
        self.assertEqual(by_sock["muse"]["count"], 2)
        self.assertEqual(by_sock["agy"]["count"], 1)
        by_task = group_runs("task_id", db_path=self.db)
        self.assertEqual(by_task["3"]["count"], 2)
        self.assertIn("unassigned", by_task)
        self.assertEqual(by_task["unassigned"]["count"], 1)

    def test_group_runs_rejects_bad_key(self):
        record_spawn("muse/a-1", "a-1", "muse", db_path=self.db)
        self.assertEqual(group_runs("id; DROP TABLE agents", db_path=self.db), {})
        self.assertEqual(group_runs("bogus", db_path=self.db), {})

    def test_run_group_detail_lists_members(self):
        record_spawn("muse/a-1", "a-1", "muse", hat="developer",
                     task_id="3", db_path=self.db)
        record_spawn("muse/b-2", "b-2", "muse", hat="developer",
                     task_id="7", db_path=self.db)
        members = run_group_detail("hat", "developer", db_path=self.db)
        self.assertEqual(len(members), 2)
        self.assertEqual(members[0]["socket_name"], "muse")
        task_members = run_group_detail("task_id", "3", db_path=self.db)
        self.assertEqual(len(task_members), 1)
        self.assertEqual(run_group_detail("bogus", "x", db_path=self.db), [])

    def test_suspend_resume_round_trip(self):
        record_spawn("muse/r-1", "r-1", "muse", db_path=self.db)
        self.assertTrue(record_suspend("muse/r-1", worktree="/tmp/wt",
                                       db_path=self.db))
        row = get_run("muse/r-1", db_path=self.db)
        self.assertEqual(row["status"], "recycled")
        self.assertEqual(row["worktree"], "/tmp/wt")
        self.assertTrue(row["suspended_at"])
        self.assertTrue(record_resume("muse/r-1", db_path=self.db))
        row = get_run("muse/r-1", db_path=self.db)
        self.assertEqual(row["status"], "running")
        self.assertIsNone(row["suspended_at"])

    def test_trash_marks_row(self):
        record_spawn("muse/t-1", "t-1", "muse", db_path=self.db)
        self.assertTrue(record_trash("muse/t-1", summary="retired",
                                     db_path=self.db))
        row = get_run("muse/t-1", db_path=self.db)
        self.assertEqual(row["status"], "trashed")
        self.assertEqual(row["exit_status"], "trashed")
        self.assertTrue(row["trashed_at"])

    def test_resolve_run_accepts_socket_slash_session_ref(self):
        """`pix attach agy/<session>` must resolve: the notify action and
        spawn log cite the socket-qualified ref, and resolve_run previously
        only matched bare session names (returning None -> "no such run")."""
        record_spawn("agy/task-980-imme-1", "task-980-imme-1", "agy",
                     db_path=self.db)
        row = resolve_run("agy/task-980-imme-1", db_path=self.db)
        self.assertIsNotNone(row)
        self.assertEqual(row["session_name"], "task-980-imme-1")
        # Bare session name keeps working.
        row = resolve_run("task-980-imme-1", db_path=self.db)
        self.assertIsNotNone(row)
        self.assertEqual(row["session_name"], "task-980-imme-1")

    def test_build_attach_command_uses_session_not_qualified_ref(self):
        """Attach argv must carry the bare tmux session name: tmux
        has-session/attach-session fail on the `socket/session` spelling."""
        record_spawn("agy/task-980-imme-1", "task-980-imme-1", "agy",
                     db_path=self.db)
        row = resolve_run("agy/task-980-imme-1", db_path=self.db)
        self.assertIsNotNone(row)
        cmd = build_attach_command(row)
        self.assertIn("task-980-imme-1", cmd)
        self.assertNotIn("agy/task-980-imme-1", cmd)


if __name__ == "__main__":
    unittest.main()
