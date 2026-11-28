#!/usr/bin/env python3
"""Unit tests for Agent Holdup Supervisor (src/magic/supervisor.py)."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import sys
cli_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, cli_src)
import supervisor
from notify.models import Notification, NotificationStatus
from notify.storage import NotificationStorage


def setUpModule():
    # Hermetic pin (M41): classifier-failover checks read an empty
    # tmp dir (failover inactive, deterministic) instead of the live
    # operator store.
    global _steer_tmp, _steer_env_had, _steer_env_prev
    _steer_tmp = tempfile.TemporaryDirectory(prefix="sup-steer-")
    _steer_env_had = "PIXOS_STEERING_LOG_DIR" in os.environ
    _steer_env_prev = os.environ.get("PIXOS_STEERING_LOG_DIR")
    os.environ["PIXOS_STEERING_LOG_DIR"] = _steer_tmp.name


def tearDownModule():
    if _steer_env_had:
        os.environ["PIXOS_STEERING_LOG_DIR"] = _steer_env_prev
    else:
        os.environ.pop("PIXOS_STEERING_LOG_DIR", None)
    _steer_tmp.cleanup()


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="sup-test-")
        self.db_path = os.path.join(self.tmp_dir, "test_notifications.db")
        self.storage = NotificationStorage(db_path=self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_log_transcript_audit(self):
        with tempfile.TemporaryDirectory() as td:
            with patch("pathlib.Path.home", return_value=Path(td)):
                supervisor.log_transcript_audit("test-sess", "TEST_EVENT", {"foo": "bar"})
                t_file = Path(td) / ".local" / "share" / "transcript" / "mirrors" / "test-sess.jsonl"
                self.assertTrue(t_file.exists())
                with open(t_file, "r") as f:
                    entry = json.loads(f.readline())
                self.assertEqual(entry["type"], "TEST_EVENT")
                self.assertEqual(entry["details"]["foo"], "bar")

    def test_supervise_gate_evaluates_and_attaches_badge(self):
        # Insert a pending gate notification
        notif = Notification(
            summary="Confirm deployment to staging",
            body="Run deploy script",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "npm run deploy:staging", "session": "worker-1"},
            actions=[{"id": "approve", "label": "Approve"}]
        )
        gid = self.storage.save_notification(notif)

        # Mock evaluate_agent_holdup to return approve decision
        mock_eval = {
            "decision": "approve",
            "confidence": 0.95,
            "reasoning": "Deploying to staging is standard",
            "badge": "AI 2nd Opinion: ✓ SAFE (95% — Approve)",
            "key": "y",
            "provider": "mock",
            "model": "mock-qwen"
        }

        with patch("supervisor.evaluate_agent_holdup", return_value=mock_eval), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(False, "test hold")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="supervised"):
            res = supervisor.supervise_gate(gid, model="mock-qwen", storage=self.storage)

        self.assertEqual(res["gate_id"], gid)
        self.assertEqual(res["evaluation"]["decision"], "approve")

        # Verify hints updated in storage
        updated = self.storage.get_notification(gid)
        self.assertIn("second_opinion", updated.hints)
        self.assertEqual(updated.hints["second_opinion"]["decision"], "approve")
        self.assertEqual(updated.hints["second_opinion"]["model"], "mock-qwen")
        self.assertTrue(updated.hints.get("gate_evaluated"))

    def test_supervise_gate_inbox_never_injects(self):
        notif = Notification(
            summary="Inbox message from foggy-lacerta",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"gate_kind": "muse_inbox", "session": "muse-1", "pixos-key-approve": ["Down", "Enter"]},
            actions=[{"id": "approve", "label": "Allow (Down+Enter)"}],
        )
        gid = self.storage.save_notification(notif)

        with patch("supervisor.evaluate_agent_holdup") as mock_eval, \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True, storage=self.storage)

        mock_eval.assert_not_called()
        mock_subproc.assert_not_called()
        self.assertEqual(res["resolution"], "pending_human")
        self.assertFalse(res["arbitration"]["allowed"])
        updated = self.storage.get_notification(gid)
        self.assertTrue(updated.hints.get("gate_evaluated"))
        self.assertEqual(updated.status, NotificationStatus.GATE_PENDING.value)

    def test_supervise_gate_auto_resolve_injection(self):
        notif = Notification(
            summary="Run unit tests",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "pytest", "session": "worker-auto"},
            actions=[{"id": "approve", "label": "Approve"}]
        )
        gid = self.storage.save_notification(notif)

        mock_eval = {
            "decision": "approve",
            "confidence": 0.98,
            "reasoning": "Safe command",
            "badge": "AI: ✓ SAFE",
            "key": "y",
            "provider": "mock",
            "model": "mock-qwen"
        }

        with patch("supervisor.evaluate_agent_holdup", return_value=mock_eval), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("auto.arbitration.can_auto_inject", return_value=(True, "Permitted")), \
             patch("auto.arbitration.get_session_mode", return_value="autonomous"), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:

            res = supervisor.supervise_gate(gid, auto_resolve=True, storage=self.storage)

        self.assertEqual(res["resolution"], "autonomous_injected")
        mock_subproc.assert_called_with(["/bin/auto", "send-keys", "worker-auto", "y"], check=True, timeout=2.0)

        # Notification should now be closed as autonomous_approved
        closed_notif = self.storage.get_notification(gid)
        self.assertEqual(closed_notif.status, NotificationStatus.CLOSED.value)
        self.assertEqual(closed_notif.close_reason, "autonomous_approved")

    def _approve_eval(self):
        return {"decision": "approve", "confidence": 0.9,
                "reasoning": "Safe", "badge": "AI: OK", "key": "y",
                "provider": "mock", "model": "mock-qwen"}

    def _gate_notif(self, session="worker-auto", command="pytest"):
        notif = Notification(
            summary="Run unit tests",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": command, "session": session},
            actions=[{"id": "approve", "label": "Approve"}]
        )
        return self.storage.save_notification(notif)

    def test_supervise_gate_off_means_zero_injections(self):
        # Planning/34 decision 1: toggle OFF → no injection even when
        # evaluation approves and arbitration would permit.
        gid = self._gate_notif()
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=False), \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(True, "Permitted")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="autonomous"), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True,
                                            storage=self.storage)
        mock_subproc.assert_not_called()
        self.assertEqual(res["resolution"], "pending_human")
        self.assertFalse(res["arbitration"]["allowed"])
        self.assertIn("Global gate OFF", res["arbitration"]["reason"])
        # Gate stays pending, evaluation still recorded.
        updated = self.storage.get_notification(gid)
        self.assertEqual(updated.status, NotificationStatus.GATE_PENDING.value)
        self.assertTrue(updated.hints.get("gate_evaluated"))

    def test_supervise_gate_on_resumes_approvals(self):
        # Toggle ON → approved gate injects again (resume proof).
        gid = self._gate_notif()
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(True, "Permitted")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="autonomous"), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True,
                                            storage=self.storage)
        self.assertEqual(res["resolution"], "autonomous_injected")
        mock_subproc.assert_called_with(
            ["/bin/auto", "send-keys", "worker-auto", "y"],
            check=True, timeout=2.0)

    def test_supervise_gate_routes_socket_pinned_target(self):
        notif = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "x", "session": "main", "pixos-session": "main",
                   "surface": "agy/main", "tmux_socket": "agy"},
            actions=[{"id": "approve", "label": "Approve"}]
        )
        gid = self.storage.save_notification(notif)
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(True, "Permitted")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="autonomous"), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True,
                                            storage=self.storage)
        self.assertEqual(res["resolution"], "autonomous_injected")
        mock_subproc.assert_called_with(
            ["/bin/auto", "send-keys", "agy/main", "y"],
            check=True, timeout=2.0)

    def test_supervise_gate_kitty_target_pins_socket(self):
        notif = Notification(
            summary="Allow?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "x", "session": "kitty:1",
                   "pixos-session": "kitty:1",
                   "surface": "kitty.sock-1/kitty:1",
                   "kitty_socket": "unix:/run/user/1000/kitty.sock-1"},
            actions=[{"id": "approve", "label": "Approve"}]
        )
        gid = self.storage.save_notification(notif)
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}) as mock_ctx, \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(True, "Permitted")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="autonomous"), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True,
                                            storage=self.storage)
        self.assertEqual(res["resolution"], "autonomous_injected")
        mock_subproc.assert_called_with(
            ["/bin/auto", "send-keys", "kitty:1", "y",
             "--socket", "unix:/run/user/1000/kitty.sock-1"],
            check=True, timeout=2.0)
        self.assertEqual(
            mock_ctx.call_args[1]["socket_hint"],
            "unix:/run/user/1000/kitty.sock-1")


class GlobalGateTests(unittest.TestCase):
    """Planning/34 decision 1: no magic-watcher injection with the Mod+A
    toggle OFF; approvals resume when ON. Gate state is pinned per
    test — never inherited from the live operator toggle."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="supervisor-gate-test-")
        self.storage = NotificationStorage(db_path=f"{self.temp_dir}/test.db")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _pending(self, **hints):
        base = {"command": "x", "session": "gate-sess",
                "pixos-session": "gate-sess"}
        base.update(hints)
        notif = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints=base,
            actions=[{"id": "approve", "label": "Approve"}])
        return self.storage.save_notification(notif)

    def _approve_eval(self):
        return {"decision": "approve", "confidence": 0.9,
                "reasoning": "Safe", "badge": "AI: OK", "key": "y",
                "provider": "mock", "model": "mock-qwen"}

    def test_gate_off_blocks_injection(self):
        gid = self._pending()
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=False), \
             patch("auto.arbitration.can_auto_inject",
                   side_effect=AssertionError("must not arbitrate")), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True,
                                            storage=self.storage)
        self.assertEqual(res["resolution"], "pending_human")
        self.assertFalse(res["arbitration"]["allowed"])
        self.assertEqual(res["arbitration"]["reason"],
                         "Global gate OFF (mod+a toggle)")
        mock_subproc.assert_not_called()
        pending = self.storage.get_notification(gid)
        self.assertEqual(pending.status,
                         NotificationStatus.GATE_PENDING.value)

    def test_gate_off_blocks_socket_pinned_target(self):
        gid = self._pending(surface="agy/main", tmux_socket="agy")
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=False), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True,
                                            storage=self.storage)
        self.assertEqual(res["resolution"], "pending_human")
        mock_subproc.assert_not_called()

    def test_gate_on_resumes_injection(self):
        gid = self._pending()
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(True, "Permitted")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="autonomous"), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=True,
                                            storage=self.storage)
        self.assertEqual(res["resolution"], "autonomous_injected")
        mock_subproc.assert_called_once()

    def test_gate_read_failure_fails_closed(self):
        with patch.dict("sys.modules", {"common.defaults": None,
                                        "src.common.defaults": None}):
            self.assertFalse(supervisor._global_gate_open())

    def test_evaluate_only_tick_never_injects(self):
        # auto_resolve=False must be side-effect free even when the
        # global gate is ON, the session is autonomous, arbitration
        # permits, and the verdict approves. Regression: the pre-guard
        # tick injected a live 'y' into agy/main under these conditions.
        gid = self._pending()
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=self._approve_eval()), \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("auto.arbitration.can_auto_inject",
                   side_effect=AssertionError("must not arbitrate")), \
             patch("shutil.which", return_value="/bin/auto"), \
             patch("subprocess.run") as mock_subproc:
            res = supervisor.supervise_gate(gid, auto_resolve=False,
                                            storage=self.storage)
        self.assertEqual(res["resolution"], "pending_human")
        self.assertFalse(res["arbitration"]["allowed"])
        self.assertEqual(res["arbitration"]["reason"],
                         "Evaluate-only (auto_resolve not requested)")
        self.assertEqual(res["evaluation"]["decision"], "approve")
        mock_subproc.assert_not_called()
        pending = self.storage.get_notification(gid)
        self.assertEqual(pending.status,
                         NotificationStatus.GATE_PENDING.value)

    def test_repeat_tick_reuses_stored_verdict_without_model_call(self):
        # Repeat supervision (reevaluate=False) on an evaluated gate
        # must not call the model: the prompt text cannot change
        # between ticks, only arbitration can flip.
        notif = Notification(
            summary="Confirm deployment to staging",
            body="Run deploy script",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "npm run deploy:staging", "session": "worker-1",
                   "gate_evaluated": True,
                   "second_opinion": {
                       "decision": "approve", "confidence": 0.95,
                       "reasoning": "stored", "badge": "stored-badge",
                       "model": "stored-model", "provider": "openrouter",
                       "key": "y"}},
        )
        gid = self.storage.save_notification(notif)
        with patch("supervisor.evaluate_agent_holdup",
                   side_effect=AssertionError("must not evaluate")) as mock_eval, \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(False, "test hold")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="supervised"):
            res = supervisor.supervise_gate(
                gid, model="mock-qwen", auto_resolve=True,
                storage=self.storage, reevaluate=False)
        mock_eval.assert_not_called()
        self.assertEqual(res["evaluation"]["decision"], "approve")
        self.assertEqual(res["evaluation"]["badge"], "stored-badge")
        self.assertEqual(res["resolution"], "pending_human")

    def test_repeat_tick_without_stored_verdict_evaluates_fresh(self):
        # reevaluate=False with no stored verdict falls back to a
        # fresh model evaluation instead of failing closed.
        notif = Notification(
            summary="Confirm deployment to staging",
            body="Run deploy script",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "npm run deploy:staging", "session": "worker-1",
                   "gate_evaluated": True},
        )
        gid = self.storage.save_notification(notif)
        mock_eval = {
            "decision": "escalate", "confidence": 0.5,
            "reasoning": "fresh", "badge": "fresh-badge",
            "key": "", "provider": "mock", "model": "mock-qwen",
        }
        with patch("supervisor.evaluate_agent_holdup",
                   return_value=mock_eval) as mock_fn, \
             patch("supervisor.extract_gate_context",
                   return_value={"terminal": {"line_count": 0},
                                 "history": {"action_count": 0}}), \
             patch("supervisor._global_gate_open", return_value=True), \
             patch("auto.arbitration.can_auto_inject",
                   return_value=(False, "test hold")), \
             patch("auto.arbitration.get_session_mode",
                   return_value="supervised"):
            res = supervisor.supervise_gate(
                gid, model="mock-qwen", auto_resolve=True,
                storage=self.storage, reevaluate=False)
        mock_fn.assert_called_once()
        self.assertEqual(res["evaluation"]["decision"], "escalate")

    def test_is_deterministic_safe_readonly_allowlist_and_blocks(self):
        from magic.gate import is_deterministic_safe_readonly

        # Positive tests (Safe Read-Only)
        safe_cmds = [
            "git status",
            "git diff HEAD~1",
            "git log -n 5 --oneline",
            "ls -la /tmp",
            "cat /tmp/test.log | grep ERROR | wc -l",
            "pytest src/magic/",
            "cargo test --quiet",
            "cargo check",
            "python3 -m unittest discover",
            "pwd && whoami",
            "which python3",
            "find . -name '*.py'",
        ]
        for cmd in safe_cmds:
            safe, reason = is_deterministic_safe_readonly(cmd)
            self.assertTrue(safe, f"Expected safe for '{cmd}': {reason}")

        # Negative tests (Write / Escalation / Redirection / Destructive)
        unsafe_cmds = [
            "git status > /dev/sda",
            "git log >> output.txt",
            "cat file.txt | sudo tee /etc/passwd",
            "git push origin main",
            "git commit -m 'feat: test'",
            "rm -rf /",
            "find . -name '*.py' -delete",
            "sed -i 's/foo/bar/g' file.txt",
            "sudo systemctl restart foo",
            "npm install express",
            "pip install requests",
        ]
        for cmd in unsafe_cmds:
            safe, reason = is_deterministic_safe_readonly(cmd)
            self.assertFalse(safe, f"Expected unsafe for '{cmd}'")

    def test_evaluate_agent_holdup_fast_approves_safe_command(self):
        from magic.system_one import evaluate_agent_holdup

        with patch("magic.system_one.query_openrouter_completion") as mock_openrouter:
            res = evaluate_agent_holdup(
                holdup_summary="Execute status inspection",
                command="git status && git diff",
                session_name="worker-test"
            )
            # Should NOT touch OpenRouter API at all
            mock_openrouter.assert_not_called()
            self.assertEqual(res["decision"], "approve")
            self.assertEqual(res["key"], "y")
            self.assertEqual(res["model"], "deterministic_read_only")
            self.assertIn("Deterministic Read-Only", res["badge"])


if __name__ == "__main__":
    unittest.main()
