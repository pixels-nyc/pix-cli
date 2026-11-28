#!/usr/bin/env python3
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.run_receipts import (
    RunReceipt,
    build_replay_plan,
    classify_failure,
    list_receipts,
    load_receipt,
    receipt_path,
    write_receipt,
)


class TestRunReceipts(unittest.TestCase):
    def test_classify_failure_all_classes(self):
        self.assertEqual(classify_failure(stderr="", pane_tail="", rc=0), "ok")
        self.assertEqual(
            classify_failure(stderr="", pane_tail="pytest: 12 passed in 0.42s", rc=0),
            "ok",
        )
        self.assertEqual(
            classify_failure(stderr="HTTP 429 Too Many Requests: quota exceeded", rc=1),
            "quota",
        )
        self.assertEqual(
            classify_failure(pane_tail="Error: rate_limit reached for account", rc=1),
            "quota",
        )
        self.assertEqual(
            classify_failure(pane_tail="Awaiting approval required before merge", rc=1),
            "human_gate",
        )
        self.assertEqual(
            classify_failure(stderr="Command timed out after 300s", rc=1),
            "timeout",
        )
        self.assertEqual(
            classify_failure(stderr="", pane_tail="", rc=124),
            "timeout",
        )
        self.assertEqual(
            classify_failure(
                pane_tail="FAILED cli/src/test_x.py::test_a - AssertionError: 1 != 2",
                rc=1,
            ),
            "test_gate",
        )
        self.assertEqual(
            classify_failure(
                stderr="Unable to create '.git/index.lock': File exists",
                rc=128,
            ),
            "tool_error",
        )
        self.assertEqual(
            classify_failure(stderr="bash: foo: command not found", rc=127),
            "tool_error",
        )
        self.assertEqual(
            classify_failure(stderr="something completely opaque happened", rc=1),
            "unknown",
        )

    def test_atomic_write_load_and_env_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "receipts"
            with patch.dict(os.environ, {"PIXOS_RECEIPTS_DIR": str(rdir)}):
                rec = write_receipt(
                    source="spawn",
                    task_id=42,
                    job_id=9,
                    session_name="worker-agy-42",
                    harness="agy",
                    account="work-1",
                    hat="developer",
                    target_node="bl",
                    wt_slug="wt-42",
                    base_sha="abc1234",
                    prompt="Implement WAL queue",
                    attachments=["/tmp/spec.md"],
                    diffstat="2 files changed, 50 insertions(+)",
                    pane_tail="All 14 tests passed",
                    rc=0,
                )
                self.assertEqual(rec.status, "ok")
                self.assertEqual(rec.failure_class, "ok")
                p = receipt_path(rec.receipt_id)
                self.assertTrue(p.is_file())
                # Ensure no leftover temp files
                self.assertEqual(list(rdir.glob("*.tmp")), [])

                loaded = load_receipt(rec.receipt_id)
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.to_dict(), rec.to_dict())
                self.assertIsNone(load_receipt("does-not-exist"))

    def test_list_receipts_sorting_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "receipts"
            r1 = write_receipt(
                receipt_id="rcpt-1",
                created_at="2026-11-20T10:00:00Z",
                source="tasks",
                task_id=10,
                prompt="first ok",
                rc=0,
                receipts_dir=rdir,
            )
            r2 = write_receipt(
                receipt_id="rcpt-2",
                created_at="2026-11-21T10:00:00Z",
                source="followup",
                task_id=10,
                prompt="second failed quota",
                stderr="429 rate limit exceeded",
                rc=1,
                receipts_dir=rdir,
            )
            r3 = write_receipt(
                receipt_id="rcpt-3",
                created_at="2026-11-22T10:00:00Z",
                source="work",
                task_id=20,
                prompt="third failed tests",
                pane_tail="2 failed, 10 passed\nAssertionError: bad value",
                rc=1,
                receipts_dir=rdir,
            )

            all_recs = list_receipts(limit=10, receipts_dir=rdir)
            self.assertEqual([r.receipt_id for r in all_recs], [r3.receipt_id, r2.receipt_id, r1.receipt_id])

            limited = list_receipts(limit=2, receipts_dir=rdir)
            self.assertEqual([r.receipt_id for r in limited], [r3.receipt_id, r2.receipt_id])

            task10 = list_receipts(task_id=10, receipts_dir=rdir)
            self.assertEqual([r.receipt_id for r in task10], [r2.receipt_id, r1.receipt_id])

            failed = list_receipts(failed_only=True, receipts_dir=rdir)
            self.assertEqual([r.receipt_id for r in failed], [r3.receipt_id, r2.receipt_id])

            task10_failed = list_receipts(task_id=10, failed_only=True, receipts_dir=rdir)
            self.assertEqual([r.receipt_id for r in task10_failed], [r2.receipt_id])

    def test_build_replay_plan_smart_defaults_and_overrides(self):
        quota_rec = RunReceipt(
            receipt_id="rcpt-quota",
            created_at="2026-11-23T12:00:00Z",
            source="spawn",
            task_id=7,
            harness="agy",
            account="acct-a",
            hat="developer",
            target_node="tp",
            wt_slug="wt-7",
            base_sha="deadbeef",
            prompt="Refactor parser",
            attachments=["notes/a.md"],
            pane_tail="HTTP 429 quota exceeded on acct-a",
            rc=1,
            status="failed",
            failure_class="quota",
            error_summary="HTTP 429 quota exceeded on acct-a",
        )
        plan_q = build_replay_plan(quota_rec)
        self.assertEqual(plan_q["recovery_action"], "failover_account")
        self.assertTrue(plan_q["rotate_account"])
        self.assertEqual(plan_q["account"], "")
        self.assertNotEqual(plan_q["suggested_harness"], "agy")
        self.assertIn("[REPLAY CONTEXT from receipt rcpt-quota]", plan_q["prompt"])
        self.assertIn("failure_class=quota", plan_q["prompt"])

        # Explicit overrides win over smart defaults
        plan_override = build_replay_plan(
            quota_rec,
            override_harness="claude",
            override_hat="auditor",
            override_account="acct-b",
            append_error=False,
        )
        self.assertEqual(plan_override["harness"], "claude")
        self.assertEqual(plan_override["hat"], "auditor")
        self.assertEqual(plan_override["account"], "acct-b")
        self.assertFalse(plan_override["rotate_account"])
        self.assertEqual(plan_override["prompt"], "Refactor parser")

        # Human gate disables auto_mode
        human_rec = RunReceipt(
            receipt_id="rcpt-human",
            created_at="2026-11-23T12:01:00Z",
            source="plan",
            harness="muse",
            hat="architect",
            prompt="Promote release",
            rc=1,
            status="failed",
            failure_class="human_gate",
            error_summary="approval required",
        )
        plan_h = build_replay_plan(human_rec)
        self.assertFalse(plan_h["auto_mode"])
        self.assertEqual(plan_h["recovery_action"], "interactive_review")

        # Timeout doubles timeout multiplier
        timeout_rec = RunReceipt(
            receipt_id="rcpt-to",
            created_at="2026-11-23T12:02:00Z",
            source="work",
            harness="codex",
            hat="developer",
            prompt="Run full suite",
            rc=124,
            status="failed",
            failure_class="timeout",
            error_summary="timed out",
        )
        plan_t = build_replay_plan(timeout_rec)
        self.assertEqual(plan_t["timeout_multiplier"], 2.0)
        self.assertEqual(plan_t["recovery_action"], "extend_timeout")

        # Test gate preserves worktree and appends failure context
        test_rec = RunReceipt(
            receipt_id="rcpt-test",
            created_at="2026-11-23T12:03:00Z",
            source="followup",
            harness="agy",
            hat="developer",
            wt_slug="wt-fix",
            prompt="Fix tests",
            pane_tail="AssertionError: expected 3 got 2",
            rc=1,
            status="failed",
            failure_class="test_gate",
            error_summary="AssertionError: expected 3 got 2",
        )
        plan_tg = build_replay_plan(test_rec)
        self.assertEqual(plan_tg["recovery_action"], "fix_tests")
        self.assertEqual(plan_tg["wt_slug"], "wt-fix")
        self.assertIn("AssertionError: expected 3 got 2", plan_tg["prompt"])


if __name__ == "__main__":
    unittest.main()
