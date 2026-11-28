#!/usr/bin/env python3
"""test_lease.py — Unit tests for HeadLeaseManager, fleet target parsing, and steer lockout."""

import json
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from display.lease import (
    HeadLeaseManager,
    handle_viewer_disconnect,
    parse_fleet_target,
    resolve_tmux_socket_path,
    get_tmux_pane_pid,
    send_tmux_keys,
    capture_milestone_screenshot,
)


class TestFleetTargetParsing(unittest.TestCase):
    def test_numeric_and_prefixed_slots(self):
        self.assertEqual(parse_fleet_target("2"), (None, 2))
        self.assertEqual(parse_fleet_target(":2"), (None, 2))
        self.assertEqual(parse_fleet_target(2), (None, 2))
        self.assertEqual(parse_fleet_target("slot-3"), (None, 3))
        self.assertEqual(parse_fleet_target("wayland-4"), (None, 4))
        self.assertEqual(parse_fleet_target("wayland-nori-5"), (None, 5))

    def test_remote_node_targets(self):
        self.assertEqual(parse_fleet_target("bl:2"), ("bl", 2))
        self.assertEqual(parse_fleet_target("inspiron:3"), ("inspiron", 3))
        self.assertEqual(parse_fleet_target("local:1"), ("local", 1))
        self.assertEqual(parse_fleet_target("cloud:slot-4"), ("cloud", 4))

    def test_invalid_targets(self):
        self.assertEqual(parse_fleet_target(""), (None, None))
        self.assertEqual(parse_fleet_target("invalid"), ("invalid", None))
        self.assertEqual(parse_fleet_target("node:notanumber"), ("node", None))


class TestHeadLeaseManagerSteerLockout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pixos-lease-test-")
        self.state_dir = Path(self.tmp) / "state"
        self.runtime_dir = Path(self.tmp) / "run"
        self.state_dir.mkdir(parents=True)
        self.runtime_dir.mkdir(parents=True)
        self.hlm = HeadLeaseManager(state_dir=self.state_dir, runtime_dir=self.runtime_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_claim_defaults_to_busy_locked(self):
        res = self.hlm.claim(
            head=2,
            harness="muse",
            task="task-001",
            tmux_session="worker-muse-task-001",
            tmux_socket="muse",
        )
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("steer_state"), "busy")
        self.assertTrue(res.get("input_locked"))
        self.assertEqual(res.get("lock_holder"), "agent")
        self.assertTrue(self.hlm.is_input_locked(2))

        st = self.hlm.get_steer_state(2)
        self.assertEqual(st.get("steer_state"), "busy")
        self.assertTrue(st.get("input_locked"))
        self.assertEqual(st.get("lock_holder"), "agent")

    @patch("display.lease.is_pid_alive", return_value=True)
    @patch("display.lease.os.kill")
    def test_pause_head_signals_worker_and_unlocks(self, mock_kill, mock_alive):
        self.hlm.claim(
            head=3,
            harness="agy",
            task="task-002",
            pid=99999,
            tmux_session="worker-agy-task-002",
        )
        pause_res = self.hlm.pause_head(3)
        self.assertTrue(pause_res.get("ok"))
        self.assertEqual(pause_res.get("steer_state"), "steer")
        self.assertFalse(pause_res.get("input_locked"))
        self.assertEqual(pause_res.get("lock_holder"), "human")
        self.assertEqual(pause_res.get("paused_pid"), 99999)
        mock_kill.assert_called_with(99999, signal.SIGSTOP)
        self.assertFalse(self.hlm.is_input_locked(3))

    @patch("display.lease.is_pid_alive", return_value=True)
    @patch("display.lease.os.kill")
    @patch("display.lease.send_tmux_keys")
    def test_yield_head_captures_milestone_resumes_and_locks(self, mock_send_keys, mock_kill, mock_alive):
        wt_dir = Path(self.tmp) / "wt_work"
        wt_dir.mkdir(parents=True)

        self.hlm.claim(
            head=4,
            harness="muse",
            task="task-003",
            pid=88888,
            tmux_session="worker-muse-task-003",
            worktree_path=wt_dir,
            steer_state="steer",
            input_locked=False,
            lock_holder="human",
        )

        yield_res = self.hlm.yield_head(4, note="Operator resolved auth modal")
        self.assertTrue(yield_res.get("ok"))
        self.assertEqual(yield_res.get("steer_state"), "busy")
        self.assertTrue(yield_res.get("input_locked"))
        self.assertEqual(yield_res.get("lock_holder"), "agent")
        self.assertEqual(yield_res.get("resumed_pid"), 88888)
        mock_kill.assert_called_with(88888, signal.SIGCONT)

        # Verify milestone screenshot was stamped in worktree
        self.assertIsNotNone(yield_res.get("screenshot"))
        shot_path = Path(yield_res["screenshot"])
        self.assertTrue(shot_path.exists())
        self.assertTrue((wt_dir / "shots" / "yield-latest.png").exists())

        # Verify notice injected to tmux
        mock_send_keys.assert_called_once()
        sent_notice = mock_send_keys.call_args[0][1]
        self.assertIn("HUMAN INTERVENTION COMPLETED", sent_notice)
        self.assertIn("Operator resolved auth modal", sent_notice)

    def test_second_agent_claim_same_head_fails(self):
        owner = os.getpid()
        self.hlm.claim(head=6, pid=owner, harness="muse", task="t-a")
        res = self.hlm.claim(head=6, pid=owner + 1, harness="agy", task="t-b")
        self.assertFalse(res.get("ok"))
        self.assertIn("already claimed", res.get("error", ""))
        self.assertEqual(res["active_lease"].get("pid"), owner)

    def test_expired_lease_frees_head_for_reclaim(self):
        owner = os.getpid()
        res = self.hlm.claim(head=7, pid=owner, lease_ttl_s=100.0)
        self.assertTrue(res.get("ok"))
        self.assertIsNotNone(res["record"].get("expires_at"))
        # Simulate time past expiry: get_lease reaps, reclaim succeeds.
        with patch("display.lease.time.time", return_value=time.time() + 200.0):
            self.assertIsNone(self.hlm.get_lease(7))
            res2 = self.hlm.claim(head=7, pid=owner, harness="agy", task="t-b")
            self.assertTrue(res2.get("ok"))
            self.assertEqual(res2["record"].get("pid"), owner)

    def test_renew_extends_expiry_and_rejects_stranger(self):
        owner = os.getpid()
        self.hlm.claim(head=8, pid=owner, lease_ttl_s=100.0)
        bad = self.hlm.renew(8, pid=owner + 1, lease_ttl_s=100.0)
        self.assertFalse(bad.get("ok"))
        with patch("display.lease.time.time", return_value=time.time() + 50.0):
            good = self.hlm.renew(8, pid=owner, lease_ttl_s=200.0)
            self.assertTrue(good.get("ok"))
        # Past original expiry but within renewal: lease still alive.
        with patch("display.lease.time.time", return_value=time.time() + 150.0):
            self.assertIsNotNone(self.hlm.get_lease(8))

    @patch("display.lease.is_pid_alive", return_value=True)
    @patch("display.lease.os.kill")
    @patch("display.lease.send_tmux_keys")
    def test_human_steer_override_unlocks_then_yield_relocks(self, _send, _kill, _alive):
        self.hlm.claim(head=9, pid=os.getpid(), harness="muse", task="t-c")
        self.assertTrue(self.hlm.is_input_locked(9))
        pause_res = self.hlm.pause_head(9)
        self.assertTrue(pause_res.get("ok"))
        self.assertEqual(pause_res.get("lock_holder"), "human")
        self.assertFalse(self.hlm.is_input_locked(9))
        # Second agent still cannot steal the head while steered.
        contested = self.hlm.claim(head=9, pid=os.getpid() + 1, harness="agy")
        self.assertFalse(contested.get("ok"))
        yield_res = self.hlm.yield_head(9)
        self.assertTrue(yield_res.get("ok"))
        self.assertTrue(self.hlm.is_input_locked(9))
        self.assertEqual(yield_res.get("lock_holder"), "agent")

    @patch("display.lease.is_pid_alive", return_value=True)
    @patch("display.lease.os.kill")
    @patch("display.lease.send_tmux_keys")
    def test_toggle_steer_cycles_cleanly(self, mock_send_keys, mock_kill, mock_alive):
        self.hlm.claim(head=5, pid=77777, steer_state="busy")
        self.assertTrue(self.hlm.is_input_locked(5))

        # Toggle 1: busy -> steer
        t1 = self.hlm.toggle_steer(5)
        self.assertEqual(t1.get("steer_state"), "steer")
        self.assertFalse(self.hlm.is_input_locked(5))

        # Toggle 2: steer -> busy
        t2 = self.hlm.toggle_steer(5)
        self.assertEqual(t2.get("steer_state"), "busy")
        self.assertTrue(self.hlm.is_input_locked(5))

    @patch("display.lease.capture_milestone_screenshot", return_value="/tmp/shot.png")
    @patch("display.lease.send_tmux_keys", return_value=True)
    @patch("display.lease.HeadLeaseManager")
    def test_viewer_disconnect_relocks_seat_to_busy(self, mock_hlm_cls, mock_keys, mock_shot):
        mock_hlm_cls.return_value = self.hlm
        owner = os.getpid()
        self.hlm.claim(head=11, pid=owner, harness="muse", task="t-d",
                       tmux_session="worker-muse-task-d")
        self.hlm.set_steer_state(11, "steer", lock_holder="human", input_locked=False)
        self.assertFalse(self.hlm.is_input_locked(11))
        res = handle_viewer_disconnect(11, tmux_session="worker-muse-task-d")
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("steer_state"), "busy")
        self.assertTrue(res.get("input_locked"))
        self.assertTrue(res.get("tmux_resumed"))
        self.assertTrue(self.hlm.is_input_locked(11))
        st = self.hlm.get_steer_state(11)
        self.assertEqual(st.get("steer_state"), "busy")
        self.assertEqual(st.get("lock_holder"), "agent")


class TestHeadLeaseManagerContentionAndLifecycle(unittest.TestCase):
    """Cover claim contention, claim-lock reap, lease-expiry/respawn,
    input_locked attach/detach/auto-detach, and oversight-pill accuracy."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pixos-lease-zaxis-")
        self.state_dir = Path(self.tmp) / "state"
        self.runtime_dir = Path(self.tmp) / "run"
        self.state_dir.mkdir(parents=True)
        self.runtime_dir.mkdir(parents=True)
        self.hlm = HeadLeaseManager(state_dir=self.state_dir, runtime_dir=self.runtime_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_two_agent_contention_first_wins_second_reports_owner(self):
        owner = os.getpid()
        first = self.hlm.claim(head=12, pid=owner, harness="muse", task="t-a")
        self.assertTrue(first.get("ok"))
        second = self.hlm.claim(head=12, pid=owner + 1, harness="agy", task="t-b")
        self.assertFalse(second.get("ok"))
        self.assertIn("already claimed", second.get("error", ""))
        self.assertEqual(second["active_lease"].get("pid"), owner)
        self.assertEqual(second["active_lease"].get("harness"), "muse")

    def test_auto_claim_skips_busy_head(self):
        owner = os.getpid()
        self.hlm.claim(head=13, pid=owner, harness="muse", task="t-a")
        res = self.hlm.claim(pid=owner, harness="agy", task="t-b")
        self.assertTrue(res.get("ok"))
        self.assertNotEqual(res.get("head"), 13)

    def test_reap_idle_slots_protects_live_claim_reaps_expired(self):
        owner = os.getpid()
        live = self.hlm.claim(head=14, pid=owner, harness="muse", task="live")
        self.assertTrue(live.get("ok"))
        exp = self.hlm.claim(head=15, pid=owner, harness="muse", task="exp",
                             lease_ttl_s=100.0)
        self.assertTrue(exp.get("ok"))
        with patch("display.lease.time.time", return_value=time.time() + 200.0):
            out = self.hlm.reap_idle_slots(max_head=32)
            self.assertIn(14, out.get("protected", []))
            self.assertIn(15, out.get("reaped", []))
            self.assertNotIn(14, out.get("reaped", []))
            self.assertTrue(self.hlm.claim(head=14, pid=owner + 1).get("ok") is False)

    def test_reap_protects_remote_claims_by_default(self):
        self.hlm.claim(head=16, pid=12345, harness="muse", task="remote",
                       remote_claim=True, lease_ttl_s=0.001)
        with patch("display.lease.time.time", return_value=time.time() + 100.0):
            out = self.hlm.reap_idle_slots(max_head=32)
            self.assertIn(16, out.get("protected", []))

    def test_touch_lease_respawns_live_but_fails_closed_on_released(self):
        owner = os.getpid()
        self.hlm.claim(head=17, pid=owner, harness="muse", lease_ttl_s=100.0)
        with patch("display.lease.time.time", return_value=time.time() + 50.0):
            ok = self.hlm.touch_lease(17, pid=owner)
            self.assertTrue(ok.get("ok"))
        self.assertTrue(self.hlm.release(17, force=True))
        gone = self.hlm.touch_lease(17, pid=owner)
        self.assertFalse(gone.get("ok"))

    def test_oversight_pill_accuracy(self):
        owner = os.getpid()
        # Idle/unclaimed head: no pill.
        self.assertIsNone(self.hlm.oversight_pill(18))
        # Busy + locked: locked tone (agent busy, view-only).
        self.hlm.claim(head=18, pid=owner, harness="muse")
        pill = self.hlm.oversight_pill(18)
        self.assertIsNotNone(pill)
        self.assertEqual(pill.get("tone"), "locked")
        self.assertIn("VIEW-ONLY", pill.get("text", ""))
        # Human steer override: steer tone.
        with patch("display.lease.is_pid_alive", return_value=True), \
             patch("display.lease.os.kill"):
            self.hlm.pause_head(18)
        pill2 = self.hlm.oversight_pill(18)
        self.assertEqual(pill2.get("tone"), "steer")
        self.assertIn("HUMAN STEERING", pill2.get("text", ""))

    @patch("display.lease.is_pid_alive", return_value=True)
    @patch("display.lease.os.kill")
    def test_detach_relock_and_auto_detach_resume(self, _kill, _alive):
        owner = os.getpid()
        self.hlm.claim(head=19, pid=owner, harness="muse", task="t-e",
                       tmux_session="worker-muse-task-e")
        # Human attach (steer): inputs unlock.
        self.hlm.pause_head(19)
        self.assertFalse(self.hlm.is_input_locked(19))
        # Viewer auto-detach lifecycle re-locks the seat to busy.
        with patch("display.lease.capture_milestone_screenshot",
                   return_value="/tmp/shot.png"), \
             patch("display.lease.send_tmux_keys", return_value=True), \
             patch("display.lease.HeadLeaseManager", return_value=self.hlm):
            res = handle_viewer_disconnect(19, tmux_session="worker-muse-task-e")
        self.assertTrue(res.get("input_locked"))
        self.assertEqual(res.get("steer_state"), "busy")
        self.assertTrue(self.hlm.is_input_locked(19))


if __name__ == "__main__":
    unittest.main()
