#!/usr/bin/env python3
"""test_agent_auto_directive.py — Hermetic Unit Tests for WO-AUTO-010 Directive Engine.

Tests:
- Directive envelope schema validation (valid & negative edge cases).
- Cycle detection (DAG parent/root nonce cycle prevention).
- Rate limit enforcement (max 3/60s per target).
- Prompt formatting with provenance header.
- Atomic emission to ~/.pixos/directives/outbox/.
- Gate-closed refusal / hold behavior (mod+a fail-closed invariant).
- Busy pane stillness refusal (no blind injection into busy composers).
- Full drain and execution lifecycle (outbox -> delivery -> archive -> audit).
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock

# Put agent modules on sys.path
AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
CLI_SRC_DIR = os.path.dirname(AGENT_DIR)
for p in (AGENT_DIR, CLI_SRC_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_auto_directive as dmod
import agent_auto_audit as audit


class TestDirectiveEnvelopeValidation(unittest.TestCase):
    """Hermetic schema validation tests."""

    def test_valid_envelope(self):
        env = {
            "nonce": "test-nonce-1234",
            "timestamp": time.time(),
            "issuer": "agent:conv-abc",
            "target": "agent:conv-xyz",
            "verb": "cue-peer",
            "reason": "Requesting code review for module A",
            "payload": "Please review cli/src/agent/agent_auto_directive.py",
            "depth": 1,
        }
        ok, msg = dmod.validate_directive_envelope(env)
        self.assertTrue(ok, f"Expected valid, got: {msg}")

    def test_missing_required_fields(self):
        for field in ["nonce", "timestamp", "issuer", "target", "verb", "reason", "depth"]:
            env = {
                "nonce": "test-nonce",
                "timestamp": time.time(),
                "issuer": "agent:a",
                "target": "agent:b",
                "verb": "yield-turn",
                "reason": "Done",
                "depth": 1,
            }
            del env[field]
            ok, msg = dmod.validate_directive_envelope(env)
            self.assertFalse(ok, f"Expected failure when missing {field}")
            self.assertIn("Missing required field", msg)

    def test_invalid_verb(self):
        env = {
            "nonce": "test-nonce",
            "timestamp": time.time(),
            "issuer": "agent:a",
            "target": "agent:b",
            "verb": "rm-rf-root",
            "reason": "malicious verb",
            "payload": "bad",
            "depth": 1,
        }
        ok, msg = dmod.validate_directive_envelope(env)
        self.assertFalse(ok)
        self.assertIn("Invalid verb", msg)

    def test_depth_bounds(self):
        base_env = {
            "nonce": "test-nonce",
            "timestamp": time.time(),
            "issuer": "agent:a",
            "target": "agent:b",
            "verb": "yield-turn",
            "reason": "Done",
        }
        # depth < 1
        ok, msg = dmod.validate_directive_envelope({**base_env, "depth": 0})
        self.assertFalse(ok)
        self.assertIn("depth", msg)

        # depth > MAX_DIRECTIVE_DEPTH (3)
        ok, msg = dmod.validate_directive_envelope({**base_env, "depth": 4})
        self.assertFalse(ok)
        self.assertIn("depth", msg)

        # depth = 3 (valid boundary)
        ok, _ = dmod.validate_directive_envelope({**base_env, "depth": 3})
        self.assertTrue(ok)

    def test_payload_requirement_per_verb(self):
        base_env = {
            "nonce": "test-nonce",
            "timestamp": time.time(),
            "issuer": "agent:a",
            "target": "agent:b",
            "reason": "Test reason",
            "depth": 1,
            "payload": "",
        }
        # yield-turn does NOT strictly require payload
        ok, _ = dmod.validate_directive_envelope({**base_env, "verb": "yield-turn"})
        self.assertTrue(ok)

        # cue-peer, handoff, request-approval, escalate require payload
        for v in ["cue-peer", "handoff", "request-approval", "escalate"]:
            ok, msg = dmod.validate_directive_envelope({**base_env, "verb": v})
            self.assertFalse(ok, f"Verb {v} should require payload")
            self.assertIn("requires a non-empty 'payload'", msg)


class TestPromptFormatting(unittest.TestCase):
    """Ensures prompt formatting meets Option 1 (Standard Envelope Translation)."""

    def test_format_directive_prompt(self):
        env = {
            "issuer": "agent:node/worker-1",
            "verb": "handoff",
            "reason": "Unit tests passed, handing off to packaging",
            "payload": "Please package wheel and verify SHA256",
        }
        formatted = dmod.format_directive_prompt(env)
        self.assertIn("[PIXOS DIRECTIVE from agent:node/worker-1 (handoff)]", formatted)
        self.assertIn("Reason: Unit tests passed, handing off to packaging", formatted)
        self.assertIn("Please package wheel and verify SHA256", formatted)


class TestCycleAndRateLimit(unittest.TestCase):
    """Cycle detection and rate limiting unit tests."""

    def setUp(self):
        dmod._TARGET_RATE_CACHE.clear()
        dmod._RECENT_NONCES.clear()

    def test_cycle_detection_self_parent(self):
        env = {
            "nonce": "nonce-aaa",
            "parent_nonce": "nonce-aaa",
            "depth": 2,
        }
        ok, msg = dmod._check_cycle_and_dedup(env)
        self.assertFalse(ok)
        self.assertIn("Cycle detected: parent_nonce matches self nonce", msg)

    def test_cycle_detection_root_nonce(self):
        env = {
            "nonce": "nonce-root",
            "root_nonce": "nonce-root",
            "depth": 2,
        }
        ok, msg = dmod._check_cycle_and_dedup(env)
        self.assertFalse(ok)
        self.assertIn("Cycle detected: root_nonce matches self nonce", msg)

    def test_nonce_deduplication(self):
        env = {"nonce": "seen-nonce-1"}
        dmod._RECENT_NONCES["seen-nonce-1"] = time.time()
        ok, msg = dmod._check_cycle_and_dedup(env)
        self.assertFalse(ok)
        self.assertIn("Duplicate directive nonce", msg)

    def test_rate_limiting(self):
        target = "agent:worker-99"
        now = 1000.0

        # Emit 3 directives within 60s
        for _ in range(3):
            ok, _ = dmod._check_rate_limit(target, now)
            self.assertTrue(ok)
            dmod._record_rate_limit(target, now)

        # 4th directive must fail
        ok, msg = dmod._check_rate_limit(target, now + 10.0)
        self.assertFalse(ok)
        self.assertIn("Rate limit exceeded", msg)

        # After window expires (> 60s), passes again
        ok, _ = dmod._check_rate_limit(target, now + 65.0)
        self.assertTrue(ok)


class TestDirectiveExecutionLifecycle(unittest.TestCase):
    """End-to-end tests for outbox emission, gate checking, and draining."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.outbox = os.path.join(self.tmp_dir, "outbox")
        self.archive = os.path.join(self.tmp_dir, "archive")
        self.audit = os.path.join(self.tmp_dir, "audit.jsonl")

        self.patchers = [
            patch.object(dmod, "DIRECTIVES_BASE_DIR", self.tmp_dir),
            patch.object(dmod, "OUTBOX_DIR", self.outbox),
            patch.object(dmod, "ARCHIVE_DIR", self.archive),
            patch.object(dmod, "AUDIT_FILE", self.audit),
            patch.object(dmod, "_trigger_immediate_drain", MagicMock()),  # Disable background fork in tests
            # Hermetic pin: central audit forwards land in tmp, never the
            # live ~/.config/pixos/agent_auto_audit.jsonl.
            patch.object(audit.base, "STATE_FILE",
                         os.path.join(self.tmp_dir, "agent_auto_state.json")),
        ]
        for p in self.patchers:
            p.start()
        os.environ["PIXOS_SWARM_STATE_DIR"] = os.path.join(self.tmp_dir, "swarm")
        dmod._TARGET_RATE_CACHE.clear()
        dmod._RECENT_NONCES.clear()

    def tearDown(self):
        os.environ.pop("PIXOS_SWARM_STATE_DIR", None)
        for p in self.patchers:
            p.stop()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_emit_directive_atomic_write(self):
        res = dmod.emit_directive(
            target="agent:reviewer",
            verb="cue-peer",
            reason="Review needed",
            payload="Please check diff",
            issuer="agent:coder",
            immediate=False,
        )
        self.assertTrue(res["success"])
        nonce = res["nonce"]
        outbox_file = os.path.join(self.outbox, f"{nonce}.json")
        self.assertTrue(os.path.exists(outbox_file))

        with open(outbox_file, "r") as f:
            data = json.load(f)
        self.assertEqual(data["verb"], "cue-peer")
        self.assertEqual(data["target"], "agent:reviewer")

        # Check audit log written
        self.assertTrue(os.path.exists(self.audit))
        with open(self.audit, "r") as f:
            lines = f.readlines()
        self.assertTrue(any("emitted" in l for l in lines))

    @patch.object(dmod, "_is_auto_gate_open", return_value=False)
    def test_gate_closed_holds_in_outbox(self, mock_gate):
        """When mod+a gate is closed, automated cues must hold in outbox without executing."""
        emit_res = dmod.emit_directive(
            target="agent:reviewer",
            verb="cue-peer",
            reason="Review needed",
            payload="Please check diff",
            issuer="agent:coder",
            immediate=False,
        )
        nonce = emit_res["nonce"]
        outbox_file = os.path.join(self.outbox, f"{nonce}.json")
        self.assertTrue(os.path.exists(outbox_file))

        # Drain attempt
        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "gate_closed_hold")

        # Envelope remains in outbox!
        self.assertTrue(os.path.exists(outbox_file))

        # Audit recorded gate closed hold
        with open(self.audit, "r") as f:
            content = f.read()
        self.assertIn("gate_closed_hold", content)

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    @patch.object(dmod, "_is_target_alive", return_value=True)
    @patch.object(dmod, "_check_target_busy", return_value=(True, "Pane active"))
    def test_busy_pane_refusal(self, mock_busy, mock_alive, mock_gate):
        """When target is actively typing or running, reject blind injection and hold."""
        emit_res = dmod.emit_directive(
            target="tmux:agy/busy-session",
            verb="cue-peer",
            reason="Continuation",
            payload="Next command",
            immediate=False,
        )
        nonce = emit_res["nonce"]
        outbox_file = os.path.join(self.outbox, f"{nonce}.json")

        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "busy_refused")
        self.assertTrue(os.path.exists(outbox_file))

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    @patch.object(dmod, "_is_target_alive", return_value=True)
    @patch.object(dmod, "_check_target_busy", return_value=(False, "ok"))
    @patch.object(dmod, "_capture_for_verdict", return_value=("idle ❯ ", ""))
    @patch.object(dmod, "_verdict_for_directive",
                   return_value={"needs_nudge": True, "reason": "idle"})
    @patch.object(dmod, "_deliver_prompt_to_target", return_value=(True, "tmux:agy:idle-session"))
    @patch.object(dmod, "_confirm_directive_delivery", return_value=True)
    def test_successful_drain_and_archive(self, mock_confirm, mock_deliver,
                                          mock_verdict, mock_capture,
                                          mock_busy, mock_alive, mock_gate):
        """When gate is open and target is idle, deliver prompt and move to archive."""
        emit_res = dmod.emit_directive(
            target="tmux:agy/idle-session",
            verb="handoff",
            reason="Handoff test",
            payload="Start step 2",
            immediate=False,
        )
        nonce = emit_res["nonce"]
        outbox_file = os.path.join(self.outbox, f"{nonce}.json")
        archive_file = os.path.join(self.archive, f"{nonce}.json")

        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        self.assertEqual(results[0]["outcome"], "executed")

        # Moved from outbox to archive
        self.assertFalse(os.path.exists(outbox_file))
        self.assertTrue(os.path.exists(archive_file))

        # Mock delivery received prompt with provenance
        mock_deliver.assert_called_once()
        sent_target, sent_prompt = mock_deliver.call_args[0]
        self.assertEqual(sent_target, "tmux:agy/idle-session")
        self.assertIn("[PIXOS DIRECTIVE from agent:self (handoff)]", sent_prompt)

    @patch.object(dmod, "_is_auto_gate_open", return_value=False)
    @patch.object(audit, "_notify_summary", return_value=True)
    def test_request_approval_notifies_even_when_gate_closed(self, mock_notify, mock_gate):
        """request-approval notifies human even when auto mode is off."""
        emit_res = dmod.emit_directive(
            target="human:operator",
            verb="request-approval",
            reason="Need permission to delete staging DB",
            payload="Database deletion requested for test run 45",
            immediate=False,
        )
        nonce = emit_res["nonce"]
        archive_file = os.path.join(self.archive, f"{nonce}.json")

        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "approval_requested")
        self.assertTrue(os.path.exists(archive_file))
        mock_notify.assert_called_once()

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    @patch.object(dmod, "_is_target_alive", return_value=False)
    @patch.object(dmod, "_restore_dead_target", return_value=(True, "resurrected:worker-1"))
    def test_restore_dead_target_success(self, mock_restore, mock_alive, mock_gate):
        """Directive with verb='restore' revives dead target session."""
        emit_res = dmod.emit_directive(
            target="agent:worker-1",
            verb="restore",
            reason="Reviving crashed unit test worker",
            immediate=False,
        )
        nonce = emit_res["nonce"]
        outbox_file = os.path.join(self.outbox, f"{nonce}.json")
        archive_file = os.path.join(self.archive, f"{nonce}.json")

        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        self.assertEqual(results[0]["outcome"], "restored")
        self.assertFalse(os.path.exists(outbox_file))
        self.assertTrue(os.path.exists(archive_file))
        mock_restore.assert_called_once()

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    @patch.object(dmod, "_is_target_alive", return_value=False)
    @patch.object(dmod, "_restore_dead_target", return_value=(False, "Workspace directory missing"))
    @patch.object(audit, "_notify_summary", return_value=True)
    def test_restore_dead_target_failure_escalates(self, mock_notify, mock_restore, mock_alive, mock_gate):
        """Failed resurrection records failure and alerts human operator."""
        emit_res = dmod.emit_directive(
            target="agent:worker-corrupted",
            verb="restore",
            reason="Reviving corrupted worker",
            immediate=False,
        )
        nonce = emit_res["nonce"]
        failed_file = os.path.join(self.archive, f"{nonce}.failed")

        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["success"])
        self.assertEqual(results[0]["outcome"], "restore_failed")
        self.assertTrue(os.path.exists(failed_file))
        mock_notify.assert_called_once()

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    @patch.object(dmod, "_is_target_alive", return_value=True)
    @patch.object(dmod, "_deliver_prompt_to_target", return_value=(True, "tmux:agy:worker-alive"))
    def test_restore_idempotent_when_already_alive(self, mock_deliver, mock_alive, mock_gate):
        """Restoring an already live session skips resurrection idempotently and delivers payload."""
        emit_res = dmod.emit_directive(
            target="agent:worker-alive",
            verb="restore",
            reason="Resume task",
            payload="Continue step 3",
            immediate=False,
        )
        nonce = emit_res["nonce"]
        archive_file = os.path.join(self.archive, f"{nonce}.json")

        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        self.assertEqual(results[0]["outcome"], "already_alive")
        self.assertTrue(os.path.exists(archive_file))
        mock_deliver.assert_called_once()


class TestSecretGate(unittest.TestCase):
    """WO-AUTO-010 spec 4 (Milestone 105 D2): emit refuses secret-bearing envelopes."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.outbox = os.path.join(self.tmp_dir, "outbox")
        self.archive = os.path.join(self.tmp_dir, "archive")
        self.audit = os.path.join(self.tmp_dir, "audit.jsonl")
        self.patchers = [
            patch.object(dmod, "DIRECTIVES_BASE_DIR", self.tmp_dir),
            patch.object(dmod, "OUTBOX_DIR", self.outbox),
            patch.object(dmod, "ARCHIVE_DIR", self.archive),
            patch.object(dmod, "AUDIT_FILE", self.audit),
            patch.object(dmod, "_trigger_immediate_drain", MagicMock()),
            patch.object(audit.base, "STATE_FILE",
                         os.path.join(self.tmp_dir, "agent_auto_state.json")),
        ]
        for p in self.patchers:
            p.start()
        os.environ["PIXOS_SWARM_STATE_DIR"] = os.path.join(self.tmp_dir, "swarm")
        dmod._TARGET_RATE_CACHE.clear()
        dmod._RECENT_NONCES.clear()

    def tearDown(self):
        os.environ.pop("PIXOS_SWARM_STATE_DIR", None)
        for p in self.patchers:
            p.stop()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_find_secret_hit_names_each_family(self):
        self.assertEqual(dmod.find_secret_hit("use sk-abcdefghijklmnopqrstuvwx now"), "api-key")
        self.assertEqual(dmod.find_secret_hit("tok ghp_abcdefghijklmnopqrstuvwxyz"), "github-token")
        self.assertEqual(dmod.find_secret_hit("hook xoxb-123456789012-abcd"), "slack-token")
        self.assertEqual(dmod.find_secret_hit(
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
            "jwt")
        self.assertEqual(dmod.find_secret_hit("set PASSWORD=hunter2hunter2 first"), "credential-assignment")
        self.assertIsNone(dmod.find_secret_hit("plain reason", "plain payload", "", None))

    def test_emit_refuses_secret_in_payload(self):
        res = dmod.emit_directive(
            target="agent:bob", verb="cue-peer",
            reason="Please rotate this",
            payload="new key sk-abcdefghijklmnopqrstuvwx deploy it",
            immediate=False)
        self.assertFalse(res["success"])
        self.assertIn("api-key", res["error"])
        self.assertEqual(os.listdir(self.outbox) if os.path.isdir(self.outbox) else [], [])
        audit_text = open(self.audit).read()
        self.assertIn("emit_secret_rejected", audit_text)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwx", audit_text)

    def test_emit_refuses_secret_in_reason(self):
        res = dmod.emit_directive(
            target="agent:bob", verb="yield-turn",
            reason="AUTH=supersecretvalue99 done",
            immediate=False)
        self.assertFalse(res["success"])
        self.assertIn("credential-assignment", res["error"])

    def test_emit_allows_clean_envelope(self):
        res = dmod.emit_directive(
            target="agent:bob", verb="cue-peer",
            reason="Status check-in please",
            payload="Report current step and blockers",
            immediate=False)
        self.assertTrue(res["success"])
        self.assertTrue(os.path.exists(os.path.join(self.outbox, f"{res['nonce']}.json")))


class TestLocalLoop(unittest.TestCase):
    """Milestone 105 D3: shipped emit→drain→send-keys→archive path end to end."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.outbox = os.path.join(self.tmp_dir, "outbox")
        self.archive = os.path.join(self.tmp_dir, "archive")
        self.audit = os.path.join(self.tmp_dir, "audit.jsonl")
        self.patchers = [
            patch.object(dmod, "DIRECTIVES_BASE_DIR", self.tmp_dir),
            patch.object(dmod, "OUTBOX_DIR", self.outbox),
            patch.object(dmod, "ARCHIVE_DIR", self.archive),
            patch.object(dmod, "AUDIT_FILE", self.audit),
            patch.object(dmod, "_trigger_immediate_drain", MagicMock()),
            patch.object(audit.base, "STATE_FILE",
                         os.path.join(self.tmp_dir, "agent_auto_state.json")),
        ]
        for p in self.patchers:
            p.start()
        os.environ["PIXOS_SWARM_STATE_DIR"] = os.path.join(self.tmp_dir, "swarm")
        dmod._TARGET_RATE_CACHE.clear()
        dmod._RECENT_NONCES.clear()

    def tearDown(self):
        os.environ.pop("PIXOS_SWARM_STATE_DIR", None)
        for p in self.patchers:
            p.stop()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    @patch.object(dmod, "_is_target_alive", return_value=True)
    @patch.object(dmod, "_check_target_busy", return_value=(False, ""))
    @patch.object(dmod, "_capture_for_verdict", return_value=("idle ❯ ", ""))
    @patch.object(dmod, "_verdict_for_directive",
                   return_value={"needs_nudge": True, "reason": "idle"})
    @patch.object(dmod, "_deliver_prompt_to_target", return_value=(True, "tmux:agy:worker-7"))
    @patch.object(dmod, "_confirm_directive_delivery", return_value=True)
    def test_emit_drain_deliver_archive(self, mock_confirm, mock_deliver,
                                        mock_verdict, mock_capture,
                                        mock_busy, mock_alive, mock_gate):
        """Full local loop: emit lands in outbox, drain delivers, archives, audits."""
        emit_res = dmod.emit_directive(
            target="agent:worker-7", verb="cue-peer",
            reason="Status check-in please",
            payload="Report current step and blockers",
            issuer="agent:reviewer",
            immediate=False)
        self.assertTrue(emit_res["success"])
        nonce = emit_res["nonce"]
        outbox_file = os.path.join(self.outbox, f"{nonce}.json")
        self.assertTrue(os.path.exists(outbox_file))

        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        self.assertEqual(results[0]["outcome"], "executed")
        self.assertEqual(results[0]["delivery"], "tmux:agy:worker-7")
        mock_deliver.assert_called_once()
        _target, prompt = mock_deliver.call_args[0]
        self.assertEqual(_target, "agent:worker-7")
        self.assertIn("Status check-in please", prompt)
        self.assertIn("Report current step and blockers", prompt)

        self.assertFalse(os.path.exists(outbox_file))
        self.assertTrue(os.path.exists(os.path.join(self.archive, f"{nonce}.json")))
        audit_text = open(self.audit).read()
        self.assertIn('"event": "emitted"', audit_text)
        self.assertIn('"event": "executed"', audit_text)
        self.assertIn(nonce, audit_text)


class TestRemoteLiveness(unittest.TestCase):
    """Milestone 105: remote liveness without a dedicated engine probe."""

    def test_capture_fallback_accepts_pane_text(self):
        fake_remote = MagicMock(spec=["capture_remote_tmux"])
        fake_remote.capture_remote_tmux.return_value = "[host ~]$ \n"
        with patch.object(dmod.base, "_remote_lib", return_value=fake_remote):
            self.assertTrue(dmod._is_target_alive("remote", None, "sess", "h"))
            fake_remote.capture_remote_tmux.assert_called_once_with("h", "sess", lines=5)

    def test_capture_fallback_rejects_sentinels(self):
        fake_remote = MagicMock(spec=["capture_remote_tmux"])
        with patch.object(dmod.base, "_remote_lib", return_value=fake_remote):
            for sentinel in ("", "  \n", "No pane content\n",
                             "Error capturing remote pane: timeout"):
                fake_remote.capture_remote_tmux.return_value = sentinel
                self.assertFalse(
                    dmod._is_target_alive("remote", None, "sess", "h"),
                    f"sentinel {sentinel!r} must read as dead")

    def test_prefers_dedicated_probe_when_present(self):
        fake_remote = MagicMock()
        fake_remote.remote_session_exists.return_value = True
        with patch.object(dmod.base, "_remote_lib", return_value=fake_remote):
            self.assertTrue(dmod._is_target_alive("remote", None, "sess", "h"))
            fake_remote.remote_session_exists.assert_called_once_with("h", "sess")
            fake_remote.capture_remote_tmux.assert_not_called()

    def test_no_remote_lib_reads_dead(self):
        with patch.object(dmod.base, "_remote_lib", return_value=None):
            self.assertFalse(dmod._is_target_alive("remote", None, "sess", "h"))


class TestPipelineStages(unittest.TestCase):
    """WO-AUTO-021: capture/verdict/confirm stages + failure semantics."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.outbox = os.path.join(self.tmp_dir, "outbox")
        self.archive = os.path.join(self.tmp_dir, "archive")
        self.audit = os.path.join(self.tmp_dir, "audit.jsonl")
        self.patchers = [
            patch.object(dmod, "DIRECTIVES_BASE_DIR", self.tmp_dir),
            patch.object(dmod, "OUTBOX_DIR", self.outbox),
            patch.object(dmod, "ARCHIVE_DIR", self.archive),
            patch.object(dmod, "AUDIT_FILE", self.audit),
            patch.object(dmod, "_trigger_immediate_drain", MagicMock()),
            patch.object(audit.base, "STATE_FILE",
                         os.path.join(self.tmp_dir, "agent_auto_state.json")),
        ]
        for p in self.patchers:
            p.start()
        os.environ["PIXOS_SWARM_STATE_DIR"] = os.path.join(self.tmp_dir, "swarm")
        dmod._TARGET_RATE_CACHE.clear()
        dmod._RECENT_NONCES.clear()

    def tearDown(self):
        os.environ.pop("PIXOS_SWARM_STATE_DIR", None)
        for p in self.patchers:
            p.stop()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _emit(self, **kw):
        base = dict(target="agent:w1", verb="cue-peer",
                    reason="Probe", payload="Do the thing",
                    immediate=False)
        base.update(kw)
        res = dmod.emit_directive(**base)
        self.assertTrue(res["success"], res)
        return res["nonce"]

    def _base_pins(self):
        return [
            patch.object(dmod, "_is_auto_gate_open", return_value=True),
            patch.object(dmod, "_is_target_alive", return_value=True),
            patch.object(dmod, "_check_target_busy", return_value=(False, "")),
        ]

    def test_capture_failed_stays_queued(self):
        nonce = self._emit()
        pins = self._base_pins() + [
            patch.object(dmod, "_capture_for_verdict",
                         return_value=("", "no pane text captured")),
        ]
        with pins[0], pins[1], pins[2], pins[3]:
            results = dmod.drain_directives()
        self.assertEqual(results[0]["outcome"], "capture_failed")
        self.assertFalse(results[0]["success"])
        self.assertTrue(os.path.exists(os.path.join(self.outbox, f"{nonce}.json")))
        self.assertIn("capture_failed", open(self.audit).read())

    def test_verdict_refused_archives_with_reason(self):
        nonce = self._emit()
        pins = self._base_pins() + [
            patch.object(dmod, "_capture_for_verdict",
                         return_value=("worker busy…", "")),
            patch.object(dmod, "_verdict_for_directive",
                         return_value={"needs_nudge": False,
                                       "reason": "worker still active",
                                       "terminal_status": "running"}),
        ]
        with pins[0], pins[1], pins[2], pins[3], pins[4]:
            results = dmod.drain_directives()
        self.assertEqual(results[0]["outcome"], "verdict_refused")
        self.assertFalse(os.path.exists(os.path.join(self.outbox, f"{nonce}.json")))
        self.assertTrue(os.path.exists(os.path.join(self.archive, f"{nonce}.json")))
        audit_text = open(self.audit).read()
        self.assertIn("verdict_refused", audit_text)
        self.assertIn("worker still active", audit_text)

    def test_completed_pane_refuses_statically(self):
        """Option A: turn-complete panes refuse without a model call."""
        from unittest.mock import MagicMock
        fake_s1 = MagicMock()
        fake_s1.evaluate_worker_completion.return_value = {"status": "completed"}
        fake_s1.evaluate_idle_progress.side_effect = AssertionError(
            "model must not be consulted for completed panes")
        with patch.object(dmod.verdict_mod.base, "_system_one_lib",
                          return_value=fake_s1):
            res = dmod._verdict_for_directive("anything here")
        self.assertFalse(res.get("needs_nudge"))
        self.assertIn("completed", (res.get("reason") or "").lower())
        self.assertEqual(res.get("terminal_status"), "completed")

    def test_restore_verb_resurrects_dead_target(self):
        """Resurrection requires verb 'restore' (or auto_restore extra)."""
        with patch.object(dmod, "_is_auto_gate_open", return_value=True), \
             patch.object(dmod, "_is_target_alive", return_value=False), \
             patch.object(dmod, "_restore_dead_target",
                          return_value=(True, "resurrected:w1")):
            self._emit(verb="restore", payload="")
            results = dmod.drain_directives()
        self.assertEqual(results[0]["outcome"], "restored")
        self.assertTrue(results[0]["success"])

    def test_non_restore_verb_never_resurrects(self):
        with patch.object(dmod, "_is_auto_gate_open", return_value=True), \
             patch.object(dmod, "_is_target_alive", return_value=False), \
             patch.object(dmod, "_restore_dead_target",
                          return_value=(True, "resurrected:w1")) as mock_r:
            self._emit(verb="cue-peer")
            results = dmod.drain_directives()
        self.assertEqual(results[0]["outcome"], "target_dead")
        mock_r.assert_not_called()

    def test_delivery_unconfirmed_archives_never_silent(self):
        nonce = self._emit()
        pins = self._base_pins() + [
            patch.object(dmod, "_capture_for_verdict",
                         return_value=("idle ❯ ", "")),
            patch.object(dmod, "_verdict_for_directive",
                         return_value={"needs_nudge": True}),
            patch.object(dmod, "_deliver_prompt_to_target",
                         return_value=(True, "tmux:agy:w1")),
            patch.object(dmod, "_confirm_directive_delivery",
                         return_value=False),
        ]
        with pins[0], pins[1], pins[2], pins[3], pins[4], pins[5], pins[6]:
            results = dmod.drain_directives()
        self.assertEqual(results[0]["outcome"], "delivery_unconfirmed")
        self.assertFalse(results[0]["success"])
        self.assertTrue(os.path.exists(os.path.join(self.archive, f"{nonce}.json")))
        self.assertIn("delivery_unconfirmed", open(self.audit).read())

    def test_executed_unconfirmed_when_drivers_missing(self):
        nonce = self._emit()
        pins = self._base_pins() + [
            patch.object(dmod, "_capture_for_verdict",
                         return_value=("idle ❯ ", "")),
            patch.object(dmod, "_verdict_for_directive",
                         return_value={"needs_nudge": True}),
            patch.object(dmod, "_deliver_prompt_to_target",
                         return_value=(True, "tmux:agy:w1")),
            patch.object(dmod, "_confirm_directive_delivery",
                         return_value=None),
        ]
        with pins[0], pins[1], pins[2], pins[3], pins[4], pins[5], pins[6]:
            results = dmod.drain_directives()
        self.assertEqual(results[0]["outcome"], "executed_unconfirmed")
        self.assertTrue(results[0]["success"])
        self.assertIsNone(results[0]["confirmed"])
        self.assertTrue(os.path.exists(os.path.join(self.archive, f"{nonce}.json")))

    def test_verdict_uses_explicit_press_no_completed(self):
        """Helper contract: explicit_trigger=True, allow_completed=False."""
        with patch.object(dmod.verdict_mod, "_idle_progress_decision",
                          return_value={"needs_nudge": True}) as mock_v:
            dmod._verdict_for_directive("idle ❯ ")
        _, kw = mock_v.call_args
        self.assertTrue(kw.get("explicit_trigger"))
        self.assertFalse(kw.get("allow_completed"))

    def test_single_flight_hold_stays_queued(self):
        """Transient sibling-verdict contention defers; it is not a refusal."""
        nonce = self._emit()
        pins = self._base_pins() + [
            patch.object(dmod, "_capture_for_verdict",
                         return_value=("idle ❯ ", "")),
            patch.object(dmod, "_verdict_for_directive",
                         return_value={"needs_nudge": False,
                                       "reason": "prompt check in flight",
                                       "single_flight_hold": True}),
        ]
        with pins[0], pins[1], pins[2], pins[3], pins[4]:
            results = dmod.drain_directives()
        self.assertEqual(results[0]["outcome"], "verdict_deferred")
        self.assertFalse(results[0]["success"])
        self.assertTrue(os.path.exists(os.path.join(self.outbox, f"{nonce}.json")))
        self.assertIn("verdict_deferred", open(self.audit).read())

    def test_confirm_uses_payload_last_line(self):
        """Multi-line cues confirm on the payload line (shell echoes lines separately)."""
        cue = ("[PIXOS DIRECTIVE from agent:a (cue-peer)]\n"
               "Reason: Probe\n---\necho HELLO")
        with patch.object(dmod.nudge_mod, "_confirm_nudge_delivery",
                          return_value=True) as mock_c:
            dmod._confirm_directive_delivery("agent:w1", "agent", "agy", "w1", cue)
        args, _ = mock_c.call_args
        self.assertEqual(args[5], "echo HELLO")

    def test_confirm_keeps_remote_grammar(self):
        with patch.object(dmod.nudge_mod, "_confirm_nudge_delivery",
                          return_value=True) as mock_c:
            dmod._confirm_directive_delivery("remote:bl/s", "remote", None, "s", "echo X")
        args, _ = mock_c.call_args
        self.assertEqual(args[3], "remote:bl/s")

    def test_cross_process_rate_limit_hydration_from_audit(self):
        """Clearing in-memory caches still enforces rate limits and nonce dedup via audit.jsonl hydration."""
        for _ in range(3):
            res = dmod.emit_directive(
                target="agent:worker-hydrate",
                verb="cue-peer",
                reason="Rate limit probe",
                payload="Do step",
                immediate=False,
            )
            self.assertTrue(res["success"])

        # Simulate a fresh CLI subprocess with empty in-memory caches
        dmod._TARGET_RATE_CACHE.clear()
        dmod._RECENT_NONCES.clear()

        res4 = dmod.emit_directive(
            target="agent:worker-hydrate",
            verb="cue-peer",
            reason="4th directive across subprocess",
            payload="Do step 4",
            immediate=False,
        )
        self.assertFalse(res4["success"])
        self.assertIn("Rate limit exceeded", res4["error"])

    def test_stale_inflight_recovery(self):
        """Stale .json.inflight.<pid> files from dead processes are recovered back to .json."""
        os.makedirs(self.outbox, exist_ok=True)
        stale_file = os.path.join(self.outbox, "dir-stale-1.json.inflight.999999")
        with open(stale_file, "w") as f:
            json.dump({"nonce": "dir-stale-1"}, f)

        dmod._recover_stale_inflight_directives(now=time.time() + 120.0)
        self.assertFalse(os.path.exists(stale_file))
        self.assertTrue(os.path.exists(os.path.join(self.outbox, "dir-stale-1.json")))

    def test_resolve_target_session_hat(self):
        """hat:<persona> grammar resolves to kind 'hat' with persona as session identifier."""
        kind, sock, sess, host = dmod._resolve_target_session("hat:auditor")
        self.assertEqual(kind, "hat")
        self.assertEqual(sess, "auditor")
        self.assertIsNone(host)

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    def test_drain_directives_swarm_handoff_gated_refusal(self, _mock_gate):
        """Developer -> Auditor handoff without test pass receipt is rejected."""
        dmod.emit_directive(
            target="hat:auditor",
            verb="cue-peer",
            reason="Review code changes",
            payload="Please audit changes",
            issuer="developer",
            immediate=False,
            extra={"from_hat": "developer"},
        )
        results = dmod.drain_directives()
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["success"])
        self.assertEqual(results[0]["outcome"], "swarm_rejected")

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    def test_drain_directives_swarm_handoff_success_with_receipt(self, _mock_gate):
        """Developer -> Auditor handoff with test_pass_receipt succeeds."""
        from pathlib import Path
        sess = "test-sess-dir"
        scratch = Path.home() / "notes" / "scratch" / sess / "receipts"
        scratch.mkdir(parents=True, exist_ok=True)
        receipt_file = scratch / "test_pass_receipt.json"
        receipt_file.write_text(json.dumps({
            "exit_code": 0,
            "tests_passed": 12,
            "summary": "12/12 passed",
        }))

        try:
            dmod.emit_directive(
                target="hat:auditor",
                verb="cue-peer",
                reason="Review code changes with verified receipt",
                payload="Tests passed, please audit",
                issuer="developer",
                immediate=False,
                extra={"from_hat": "developer", "session_id": sess},
            )
            results = dmod.drain_directives()
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["success"])
            self.assertEqual(results[0]["outcome"], "swarm_transitioned")
            self.assertEqual(results[0]["new_hat"], "auditor")
        finally:
            shutil.rmtree(Path.home() / "notes" / "scratch" / sess, ignore_errors=True)

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    def test_drain_directives_swarm_rejection_and_escalation(self, _mock_gate):
        """Auditor rejection returns to Developer (up to 2 retries), then escalates to Operator."""
        task_id = "test-swarm-esc-task"

        # Attempt 1: Rejection 1/2
        dmod.emit_directive(
            target="hat:developer",
            verb="cue-peer",
            reason="Tests failed on edge case",
            payload=json.dumps({"rejection": {"issue": "null pointer in parser"}}),
            issuer="auditor",
            immediate=False,
            extra={"from_hat": "auditor", "task_id": task_id},
        )
        r1 = dmod.drain_directives()
        self.assertEqual(len(r1), 1)
        self.assertTrue(r1[0]["success"])
        self.assertEqual(r1[0]["outcome"], "swarm_transitioned")
        self.assertEqual(r1[0]["new_hat"], "developer")

        # Attempt 2: Rejection 2/2
        dmod.emit_directive(
            target="hat:developer",
            verb="cue-peer",
            reason="Tests failed on race condition",
            payload=json.dumps({"rejection": {"issue": "race in file lock"}}),
            issuer="auditor",
            immediate=False,
            extra={"from_hat": "auditor", "task_id": task_id},
        )
        r2 = dmod.drain_directives()
        self.assertEqual(len(r2), 1)
        self.assertTrue(r2[0]["success"])
        self.assertEqual(r2[0]["outcome"], "swarm_transitioned")
        self.assertEqual(r2[0]["new_hat"], "developer")

        # Attempt 3: 3rd Rejection -> Escalates to Operator
        dmod.emit_directive(
            target="hat:developer",
            verb="cue-peer",
            reason="Unresolved failure after multiple iterations",
            payload=json.dumps({"rejection": {"issue": "persistent deadlock"}}),
            issuer="auditor",
            immediate=False,
            extra={"from_hat": "auditor", "task_id": task_id},
        )
        r3 = dmod.drain_directives()
        self.assertEqual(len(r3), 1)
        self.assertFalse(r3[0]["success"])
        self.assertEqual(r3[0]["outcome"], "swarm_escalated")

    @patch.object(dmod, "_is_auto_gate_open", return_value=True)
    def test_drain_directives_cross_node_remote_mesh_dispatch(self, _mock_gate):
        """Cross-node directives to remote:inspiron/s1 drain via Zenoh mesh."""
        dmod.emit_directive(
            target="remote:inspiron/s1",
            verb="cue-peer",
            reason="Remote peer cue",
            payload="Run remote check",
            issuer="agent:tp-1",
            immediate=False,
        )
        with patch("pixie.mesh_client.dispatch_mesh_directive", return_value={"ok": True, "transport": "zenoh"}) as mock_dispatch:
            results = dmod.drain_directives()
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["success"])
            self.assertEqual(results[0]["outcome"], "relayed_remote")
            self.assertEqual(results[0]["transport"], "zenoh")
            self.assertEqual(results[0]["target_node"], "inspiron")
            mock_dispatch.assert_called_once()
            args, _ = mock_dispatch.call_args
            self.assertEqual(args[0], "inspiron")

    def test_drain_directives_request_approval_publishes_to_mesh(self):
        """request-approval directive broadcasts to the Zenoh pending approval bus."""
        dmod.emit_directive(
            target="agent:reviewer",
            verb="request-approval",
            reason="Review destructive script",
            payload="rm -rf /tmp/test",
            issuer="agent:worker-1",
            immediate=False,
        )
        with patch("pixie.mesh_client.publish_pending_approval", return_value={"ok": True}) as mock_pub:
            results = dmod.drain_directives()
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["success"])
            self.assertEqual(results[0]["outcome"], "approval_requested")
            mock_pub.assert_called_once()
            args, _ = mock_pub.call_args
            self.assertEqual(args[0]["reason"], "Review destructive script")
            self.assertEqual(args[0]["staged_cmd"], "rm -rf /tmp/test")


if __name__ == "__main__":
    unittest.main()
