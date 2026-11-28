#!/usr/bin/env python3
"""test_auto_sync.py - WO-AUTO-009 Auto-State Fleet Sync (owner-wins, no-cascade, dry-run)."""

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auto_sync


def _state(enabled=False, nudges=None, last_action="test"):
    return {"enabled": enabled, "pending_nudges": nudges or {},
            "last_action": last_action}


def _nudge(session="sess-1", sock="agy", conv="c1", harness="muse"):
    return {"session": session, "socket": sock, "conv": conv,
            "harness": harness, "armed_at": 1700000000,
            "window_id": None, "explicit": True}


def _gate(gate_id="7", session="sess-1", status="GATE_PENDING"):
    return {"gate_id": gate_id, "session": session, "status": status,
            "summary": "approve deploy?", "ts": 1700000001.0}


def _snap(enabled=False, nudges=None, gates=None, last_action="test"):
    return {"toggle": {"enabled": enabled, "last_action": last_action},
            "nudges": nudges or {}, "gates": gates or []}


class AutoSyncTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="auto-sync-test-")
        self.changelog = os.path.join(self.tmp, "auto_sync_changelog.json")
        self.peers = os.path.join(self.tmp, "auto_sync_peers.json")
        self._old = (os.environ.get("PIXOS_AUTO_SYNC_CHANGELOG"),
                     os.environ.get("PIXOS_AUTO_SYNC_PEERS"))
        os.environ["PIXOS_AUTO_SYNC_CHANGELOG"] = self.changelog
        os.environ["PIXOS_AUTO_SYNC_PEERS"] = self.peers
        self._resolve = patch.object(
            auto_sync, "resolve_host_best_effort", side_effect=lambda h: h)
        self._resolve.start()

    def tearDown(self):
        self._resolve.stop()
        old_c, old_p = self._old
        if old_c is None:
            os.environ.pop("PIXOS_AUTO_SYNC_CHANGELOG", None)
        else:
            os.environ["PIXOS_AUTO_SYNC_CHANGELOG"] = old_c
        if old_p is None:
            os.environ.pop("PIXOS_AUTO_SYNC_PEERS", None)
        else:
            os.environ["PIXOS_AUTO_SYNC_PEERS"] = old_p
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestPlanPush(AutoSyncTestBase):
    def test_first_push_is_full_snapshot(self):
        snap = _snap(True, {"agy:s1": _nudge()}, [_gate()])
        entries = auto_sync.plan_push_entries("bl", snap, None, "tp")
        by_kind = sorted((e["kind"], e["action"]) for e in entries)
        self.assertEqual(by_kind, [("gate", "upsert"), ("nudge", "upsert"),
                                   ("toggle", "upsert")])
        self.assertTrue(all(e["origin"] == "tp" for e in entries))
        nudge = [e for e in entries if e["kind"] == "nudge"][0]
        self.assertEqual(nudge["key"], "tp/agy:s1")

    def test_no_changes_no_entries(self):
        snap = _snap(True, {"agy:s1": _nudge()}, [_gate()])
        self.assertEqual(
            auto_sync.plan_push_entries("bl", snap, snap, "tp"), [])

    def test_toggle_flip_only(self):
        old = _snap(False)
        new = _snap(True)
        entries = auto_sync.plan_push_entries("bl", new, old, "tp")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["kind"], "toggle")
        self.assertTrue(entries[0]["payload"]["enabled"])

    def test_nudge_add_and_remove(self):
        old = _snap(False, {"agy:s1": _nudge()})
        new = _snap(False, {"agy:s2": _nudge(session="s2")})
        entries = auto_sync.plan_push_entries("bl", new, old, "tp")
        kinds = sorted((e["kind"], e["action"], e["key"]) for e in entries)
        self.assertEqual(kinds, [("nudge", "delete", "tp/agy:s1"),
                                 ("nudge", "upsert", "tp/agy:s2")])

    def test_gate_change_and_remove(self):
        old = _snap(False, {}, [_gate("7"), _gate("8")])
        new = _snap(False, {}, [_gate("7", status="GATE_APPROVED")])
        entries = auto_sync.plan_push_entries("bl", new, old, "tp")
        kinds = sorted((e["kind"], e["action"], e["key"]) for e in entries)
        self.assertEqual(kinds, [("gate", "delete", "tp/8"),
                                 ("gate", "upsert", "tp/7")])


class TestApplyReplicas(AutoSyncTestBase):
    def test_toggle_conflict_counts_local_wins(self):
        replicas = {"toggle": None, "nudges": {}, "gates": []}
        counts = auto_sync.apply_entries_to_replicas(
            replicas, [{"kind": "toggle", "action": "upsert", "key": "bl",
                        "payload": {"enabled": True, "last_action": "x"},
                        "origin": "bl", "ts": 1}],
            {}, local_enabled=False)
        self.assertEqual(counts["inserted"], 1)
        self.assertEqual(counts["conflicts"], 1)
        self.assertTrue(replicas["toggle"]["enabled"])
        self.assertEqual(replicas["toggle"]["origin"], "bl")

    def test_toggle_agree_no_conflict(self):
        replicas = {"toggle": None, "nudges": {}, "gates": []}
        counts = auto_sync.apply_entries_to_replicas(
            replicas, [{"kind": "toggle", "action": "upsert", "key": "bl",
                        "payload": {"enabled": False}, "origin": "bl",
                        "ts": 1}],
            {}, local_enabled=False)
        self.assertEqual(counts["conflicts"], 0)

    def test_nudge_namespaced_bare_collision_conflicts(self):
        replicas = {"toggle": None, "nudges": {}, "gates": []}
        counts = auto_sync.apply_entries_to_replicas(
            replicas, [{"kind": "nudge", "action": "upsert",
                        "key": "bl/agy:s1", "payload": _nudge(),
                        "origin": "bl", "ts": 1}],
            {"agy:s1": _nudge()}, local_enabled=False)
        self.assertIn("bl/agy:s1", replicas["nudges"])
        self.assertEqual(counts["conflicts"], 1)

    def test_nudge_delete_missing_skipped(self):
        replicas = {"toggle": None, "nudges": {}, "gates": []}
        counts = auto_sync.apply_entries_to_replicas(
            replicas, [{"kind": "nudge", "action": "delete",
                        "key": "bl/agy:ghost", "payload": {}, "origin": "bl",
                        "ts": 1}])
        self.assertEqual(counts["skipped"], 1)
        self.assertEqual(counts["deleted"], 0)

    def test_nudge_delete_hit(self):
        replicas = {"toggle": None, "nudges": {"bl/agy:s1": _nudge()},
                    "gates": []}
        counts = auto_sync.apply_entries_to_replicas(
            replicas, [{"kind": "nudge", "action": "delete",
                        "key": "bl/agy:s1", "payload": {}, "origin": "bl",
                        "ts": 1}])
        self.assertEqual(counts["deleted"], 1)
        self.assertEqual(replicas["nudges"], {})

    def test_gate_upsert_delete_and_junk_skipped(self):
        replicas = {"toggle": None, "nudges": {}, "gates": []}
        entries = [
            {"kind": "gate", "action": "upsert", "key": "bl/7",
             "payload": _gate("7"), "origin": "bl", "ts": 1},
            {"kind": "gate", "action": "delete", "key": "bl/7",
             "payload": {"gate_id": "7"}, "origin": "bl", "ts": 2},
            {"kind": "toggle", "action": "delete", "key": "bl",
             "payload": {}, "origin": "bl", "ts": 3},
            {"kind": "bogus", "action": "upsert", "key": "bl/x",
             "payload": {}, "origin": "bl", "ts": 4},
            {"kind": "nudge", "action": "upsert", "key": "",
             "payload": {}, "origin": "bl", "ts": 5},
            "not-a-dict",
        ]
        counts = auto_sync.apply_entries_to_replicas(replicas, entries)
        self.assertEqual(counts["inserted"], 1)
        self.assertEqual(counts["deleted"], 1)
        self.assertEqual(counts["skipped"], 4)
        self.assertEqual(replicas["gates"], [])


class TestPullPush(AutoSyncTestBase):
    def _peer_changelog_runner(self, remote_log):
        def runner(host, cmd, stdin_text, timeout):
            if "auto_sync_changelog" in cmd:
                return (0, json.dumps(remote_log), "")
            raise AssertionError(f"unexpected ssh: {cmd[:80]}")
        return runner

    def test_pull_applies_to_replicas_only_owner_wins(self):
        remote_log = {"next_id": 3, "base_id": 1, "entries": [
            {"id": 1, "kind": "toggle", "action": "upsert", "key": "bl",
             "payload": {"enabled": True, "last_action": "mode_enabled"},
             "origin": "bl", "ts": 1700000000},
            {"id": 2, "kind": "nudge", "action": "upsert",
             "key": "bl/agy:s9", "payload": _nudge(session="s9"),
             "origin": "bl", "ts": 1700000001},
        ]}
        res = auto_sync.pull_from_peer(
            "bl", runner=self._peer_changelog_runner(remote_log),
            snapshot_fn=lambda: _state(False),
            gates_fn=lambda: [])
        self.assertEqual(res["entries"], 2)
        self.assertEqual(res["inserted"], 2)
        self.assertEqual(res["conflicts"], 1)
        self.assertEqual(res["cursor_from"], 0)
        self.assertEqual(res["cursor_to"], 2)
        peers = auto_sync.load_peers()
        rep = peers["bl"]["replicas"]
        self.assertTrue(rep["toggle"]["enabled"])
        self.assertIn("bl/agy:s9", rep["nudges"])
        self.assertEqual(peers["bl"]["pull_cursor"], 2)
        self.assertFalse(os.path.exists(self.changelog))

    def test_pull_no_cascade_second_push_clean(self):
        peers = auto_sync.load_peers()
        rec = auto_sync.peer_record(peers, "bl")
        rec["replicas"]["toggle"] = {"enabled": True, "origin": "bl"}
        rec["replicas"]["nudges"] = {"bl/agy:s9": _nudge(session="s9")}
        local = _snap(False)
        rec["pushed_snapshot"] = local
        auto_sync.save_peers(peers)
        planned = auto_sync.plan_push_entries(
            "zb", local, local, "tp")
        self.assertEqual(planned, [])

    def test_pull_dry_run_writes_nothing(self):
        remote_log = {"next_id": 2, "base_id": 1, "entries": [
            {"id": 1, "kind": "toggle", "action": "upsert", "key": "bl",
             "payload": {"enabled": True}, "origin": "bl", "ts": 1}]}
        res = auto_sync.pull_from_peer(
            "bl", dry_run=True,
            runner=self._peer_changelog_runner(remote_log),
            snapshot_fn=lambda: _state(False), gates_fn=lambda: [])
        self.assertEqual(res["entries"], 1)
        self.assertEqual(res["cursor_to"], 1)
        self.assertFalse(os.path.exists(self.peers))
        self.assertFalse(os.path.exists(self.changelog))

    def test_push_dry_run_writes_nothing(self):
        calls = []

        def runner(host, cmd, stdin_text, timeout):
            calls.append(host)
            raise AssertionError("no ssh on dry run")

        res = auto_sync.push_to_peer(
            "bl", _snap(True, {"agy:s1": _nudge()}), "tp",
            dry_run=True, runner=runner)
        self.assertEqual(res["entries"], 2)
        self.assertEqual(len(res["dry_run_planned"]), 2)
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(self.peers))
        self.assertFalse(os.path.exists(self.changelog))

    def test_push_success_appends_and_stores(self):
        seen = {}

        def runner(host, cmd, stdin_text, timeout):
            seen["payload"] = json.loads(stdin_text)
            return (0, json.dumps({"ok": True, "counts": {
                "inserted": 2, "updated": 0, "deleted": 0,
                "skipped": 0}, "cursor_to": 2}), "")

        snap = _snap(True, {"agy:s1": _nudge()})
        res = auto_sync.push_to_peer("bl", snap, "tp", runner=runner)
        self.assertEqual(res["entries"], 2)
        self.assertEqual(res["inserted"], 2)
        self.assertEqual(res["cursor_to"], 2)
        self.assertEqual(seen["payload"]["sender"], "tp")
        self.assertEqual([e["id"] for e in seen["payload"]["entries"]],
                         [1, 2])
        log = auto_sync.load_changelog()
        self.assertEqual(log["next_id"], 3)
        self.assertEqual(len(log["entries"]), 2)
        peers = auto_sync.load_peers()
        self.assertEqual(peers["bl"]["pushed_snapshot"], snap)

    def test_push_failure_appends_nothing(self):
        def runner(host, cmd, stdin_text, timeout):
            return (255, "", "ssh: connect to host bl port 22: timeout")

        res = auto_sync.push_to_peer(
            "bl", _snap(True), "tp", runner=runner)
        self.assertIn("error", res)
        self.assertFalse(os.path.exists(self.changelog))
        self.assertFalse(os.path.exists(self.peers))

    def test_push_nothing_to_send(self):
        snap = _snap(False)
        peers = auto_sync.load_peers()
        auto_sync.peer_record(peers, "bl")["pushed_snapshot"] = snap
        auto_sync.save_peers(peers)
        res = auto_sync.push_to_peer(
            "bl", snap, "tp",
            runner=lambda *a: (_ for _ in ()).throw(
                AssertionError("no ssh when clean")))
        self.assertEqual(res["entries"], 0)

    def test_self_refused_without_ssh(self):
        me = socket.gethostname().split(".")[0]
        calls = []

        def runner(*a):
            calls.append(a)
            raise AssertionError("must not ssh self")

        res = auto_sync.sync_with_peer(me, runner=runner)
        self.assertIn("refusing", res.get("error", ""))
        self.assertEqual(calls, [])

    def test_pull_snapshot_fallback_on_missing_changelog(self):
        def runner(host, cmd, stdin_text, timeout):
            if "auto_sync_changelog" in cmd:
                return (0, "", "")
            assert stdin_text is None, f"snapshot takes no stdin: {cmd[:60]}"
            return (0, json.dumps({
                "toggle": {"enabled": True, "last_action": "mode_on"},
                "nudges": {"agy:s9": _nudge(session="s9")},
                "gates": [_gate("3")]}), "")

        res = auto_sync.pull_from_peer(
            "bl", runner=runner,
            snapshot_fn=lambda: _state(False), gates_fn=lambda: [])
        self.assertEqual(res.get("fallback"), "snapshot")
        self.assertEqual(res["entries"], 3)
        peers = auto_sync.load_peers()
        rep = peers["bl"]["replicas"]
        self.assertTrue(rep["toggle"]["enabled"])
        self.assertIn("bl/agy:s9", rep["nudges"])
        self.assertEqual(len(rep["gates"]), 1)

    def test_pull_pruned_cursor_falls_back_with_cursor(self):
        peers = auto_sync.load_peers()
        auto_sync.peer_record(peers, "bl")["pull_cursor"] = 5
        auto_sync.save_peers(peers)

        def runner(host, cmd, stdin_text, timeout):
            if "auto_sync_changelog" in cmd:
                return (0, json.dumps({
                    "next_id": 15, "base_id": 10,
                    "entries": [{"id": 14, "kind": "toggle",
                                 "action": "upsert", "key": "bl",
                                 "payload": {"enabled": True},
                                 "origin": "bl", "ts": 1}]}), "")
            assert stdin_text is None, f"snapshot takes no stdin: {cmd[:60]}"
            return (0, json.dumps({
                "toggle": {"enabled": True, "last_action": "x"},
                "nudges": {}, "gates": []}), "")

        res = auto_sync.pull_from_peer(
            "bl", runner=runner,
            snapshot_fn=lambda: _state(False), gates_fn=lambda: [])
        self.assertEqual(res.get("fallback"), "snapshot")
        self.assertEqual(res["cursor_to"], 14)
        self.assertEqual(auto_sync.load_peers()["bl"]["pull_cursor"], 14)

    def test_sync_bidirectional_report(self):
        remote_log = {"next_id": 2, "base_id": 1, "entries": [
            {"id": 1, "kind": "toggle", "action": "upsert", "key": "zb",
             "payload": {"enabled": False, "last_action": "mode_off"},
             "origin": "zb", "ts": 1}]}

        def runner(host, cmd, stdin_text, timeout):
            if stdin_text:
                payload = json.loads(stdin_text)
                return (0, json.dumps({
                    "ok": True,
                    "counts": {"inserted": len(payload["entries"]),
                               "updated": 0, "deleted": 0, "skipped": 0},
                    "cursor_to": payload["cursor_to"]}), "")
            assert "auto_sync_changelog" in cmd, f"unexpected ssh: {cmd[:60]}"
            return (0, json.dumps(remote_log), "")

        res = auto_sync.sync_with_peer(
            "zb", runner=runner,
            snapshot_fn=lambda: _state(True), gates_fn=lambda: [])
        self.assertNotIn("error", res)
        self.assertEqual(res["pulled"]["entries"], 1)
        self.assertEqual(res["pushed"]["entries"], 1)
        self.assertEqual(res["pulled"]["conflicts"], 1)


class TestRemoteScripts(AutoSyncTestBase):
    def test_scripts_compile(self):
        compile(auto_sync._SNAPSHOT_SCRIPT, "snapshot", "exec")
        compile(auto_sync._PUSH_APPLY_SCRIPT, "push_apply", "exec")

    def test_b64_wrapped_snapshot_survives_sh(self):
        home = tempfile.mkdtemp(prefix="auto-sync-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = dict(os.environ, HOME=home)
        proc = subprocess.run(
            ["sh", "-c", auto_sync.b64_py_cmd(auto_sync._SNAPSHOT_SCRIPT)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertFalse(data["toggle"]["enabled"])
        self.assertEqual(data["nudges"], {})
        self.assertEqual(data["gates"], [])

    def test_b64_wrapped_push_apply_survives_sh(self):
        home = tempfile.mkdtemp(prefix="auto-sync-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        payload = json.dumps({"sender": "tp", "cursor_to": 1, "entries": [
            {"kind": "toggle", "action": "upsert", "key": "tp",
             "payload": {"enabled": True, "last_action": "mode_on"},
             "origin": "tp", "ts": 1}]})
        env = dict(os.environ, HOME=home)
        proc = subprocess.run(
            ["sh", "-c", auto_sync.b64_py_cmd(
                auto_sync._PUSH_APPLY_SCRIPT)],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        ack = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(ack["ok"])
        self.assertEqual(ack["counts"]["inserted"], 1)

    def test_snapshot_script_empty_home(self):
        home = tempfile.mkdtemp(prefix="auto-sync-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = dict(os.environ, HOME=home)
        proc = subprocess.run(
            ["/usr/bin/python3", "-c", auto_sync._SNAPSHOT_SCRIPT],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertFalse(data["toggle"]["enabled"])
        self.assertEqual(data["nudges"], {})
        self.assertEqual(data["gates"], [])

    def test_snapshot_script_with_state(self):
        home = tempfile.mkdtemp(prefix="auto-sync-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        cfg = os.path.join(home, ".config", "pixos")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "agent_auto_state.json"), "w") as f:
            json.dump({"enabled": True, "last_action": "mode_on",
                       "pending_nudges": {"agy:s1": _nudge()}}, f)
        env = dict(os.environ, HOME=home)
        proc = subprocess.run(
            ["/usr/bin/python3", "-c", auto_sync._SNAPSHOT_SCRIPT],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(data["toggle"]["enabled"])
        self.assertIn("agy:s1", data["nudges"])
        self.assertEqual(data["gates"], [])

    def test_push_apply_script_roundtrip(self):
        home = tempfile.mkdtemp(prefix="auto-sync-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        payload = json.dumps({
            "sender": "tp",
            "cursor_to": 3,
            "entries": [
                {"kind": "toggle", "action": "upsert", "key": "tp",
                 "payload": {"enabled": True, "last_action": "mode_on"},
                 "origin": "tp", "ts": 1},
                {"kind": "nudge", "action": "upsert", "key": "tp/agy:s1",
                 "payload": _nudge(), "origin": "tp", "ts": 2},
                {"kind": "gate", "action": "upsert", "key": "tp/7",
                 "payload": _gate("7"), "origin": "tp", "ts": 3},
            ]})
        env = dict(os.environ, HOME=home)
        proc = subprocess.run(
            ["/usr/bin/python3", "-c", auto_sync._PUSH_APPLY_SCRIPT],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        ack = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(ack["ok"])
        self.assertEqual(ack["counts"]["inserted"], 3)
        peers_file = os.path.join(
            home, ".config", "pixos", "auto_sync_peers.json")
        with open(peers_file, encoding="utf-8") as f:
            peers = json.load(f)
        rep = peers["tp"]["replicas"]
        self.assertTrue(rep["toggle"]["enabled"])
        self.assertIn("tp/agy:s1", rep["nudges"])
        self.assertEqual(len(rep["gates"]), 1)
        self.assertEqual(peers["tp"]["pull_cursor"], 3)


class TestChangelogStore(AutoSyncTestBase):
    def test_changelog_caps_and_tracks_base(self):
        data = {"next_id": 1006, "base_id": 1,
                "entries": [{"id": i, "kind": "toggle", "action": "upsert",
                             "key": "tp", "payload": {}, "origin": "tp",
                             "ts": i} for i in range(1, 1006)]}
        auto_sync.save_changelog(data)
        back = auto_sync.load_changelog()
        self.assertEqual(len(back["entries"]), auto_sync.CHANGELOG_CAP)
        self.assertEqual(back["entries"][0]["id"], 6)
        self.assertEqual(back["base_id"], 6)

    def test_peers_roundtrip_defaults(self):
        peers = auto_sync.load_peers()
        rec = auto_sync.peer_record(peers, "bl")
        self.assertEqual(rec["pull_cursor"], 0)
        self.assertIsNone(rec["replicas"]["toggle"])
        auto_sync.save_peers(peers)
        back = auto_sync.load_peers()
        self.assertIn("bl", back)


class TestStatusAndCLI(AutoSyncTestBase):
    def test_status_view_shape(self):
        peers = auto_sync.load_peers()
        rec = auto_sync.peer_record(peers, "bl")
        rec["replicas"]["toggle"] = {"enabled": True, "origin": "bl"}
        rec["replicas"]["nudges"] = {"bl/agy:s9": _nudge(session="s9")}
        rec["replicas"]["gates"] = [_gate("3")]
        auto_sync.save_peers(peers)
        view = auto_sync.status_view(
            snapshot_fn=lambda: _state(False, {"agy:s1": _nudge()}),
            gates_fn=lambda: [_gate("7"), _gate("8", status="GATE_APPROVED"),
                              _gate("9", status="GATE_DENIED")])
        self.assertFalse(view["local"]["enabled"])
        self.assertEqual(view["local"]["pending_nudges"], ["agy:s1"])
        self.assertEqual(view["local"]["gates"]["pending"], 1)
        self.assertEqual(view["local"]["gates"]["approved"], 1)
        self.assertEqual(view["local"]["gates"]["denied"], 1)
        self.assertTrue(view["replicas"]["bl"]["toggle"]["enabled"])
        self.assertEqual(view["replicas"]["bl"]["nudge_keys"],
                         ["bl/agy:s9"])
        self.assertEqual(view["precedence"][0], "explicit local toggle")

    def test_do_auto_sync_status_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            with patch.object(auto_sync, "read_local_auto_state",
                              return_value=_state(False)), \
                 patch.object(auto_sync, "read_local_gates",
                              return_value=[]):
                auto_sync.do_auto_sync(SimpleNamespace(
                    host="status", push_only=False, pull_only=False,
                    dry_run=False, status=False, json=True))
        data = json.loads(buf.getvalue())
        self.assertIn("local_device", data)
        self.assertIn("precedence", data)

    def test_do_auto_sync_missing_host_exits_2(self):
        with self.assertRaises(SystemExit) as ctx:
            auto_sync.do_auto_sync(SimpleNamespace(
                host=None, push_only=False, pull_only=False,
                dry_run=False, status=False, json=False))
        self.assertEqual(ctx.exception.code, 2)

    def test_do_auto_sync_self_exits_2(self):
        me = socket.gethostname().split(".")[0]
        with self.assertRaises(SystemExit) as ctx:
            with redirect_stdout(io.StringIO()):
                auto_sync.do_auto_sync(SimpleNamespace(
                    host=me, push_only=False, pull_only=False,
                    dry_run=False, status=False, json=False))
        self.assertEqual(ctx.exception.code, 2)


def _script_kind(cmd):
    import base64
    import re
    m = re.search(r"b64decode\('([^']+)'\)", cmd or "")
    if not m:
        return "plain"
    try:
        src = base64.b64decode(m.group(1)).decode("utf-8")
    except Exception:
        return "unknown"
    if "has_changelog" in src:
        return "health"
    if "pending_nudges" in src:
        return "snapshot"
    return "unknown"


class FleetRunner:
    """Host-aware multi-op SSH stub: health, changelog, snapshot, push."""

    def __init__(self, health=None, changelogs=None, snapshots=None,
                 fail_push=(), fail_cmd=()):
        self.health = health or {}
        self.changelogs = changelogs or {}
        self.snapshots = snapshots or {}
        self.fail_push = set(fail_push)
        self.fail_cmd = set(fail_cmd)
        self.calls = []

    def __call__(self, host, cmd, stdin_text, timeout):
        self.calls.append((host, bool(stdin_text)))
        if stdin_text:
            if host in self.fail_push:
                return (255, "", "simulated push failure")
            payload = json.loads(stdin_text)
            n = len(payload["entries"])
            return (0, json.dumps({
                "ok": True,
                "counts": {"inserted": n, "updated": 0, "deleted": 0,
                           "skipped": 0},
                "cursor_to": payload["cursor_to"]}), "")
        if "auto_sync_changelog" in cmd:
            if host in self.fail_cmd:
                return (255, "", "simulated ssh failure")
            log = self.changelogs.get(host, "")
            return (0, log if isinstance(log, str) else json.dumps(log),
                    "")
        kind = _script_kind(cmd)
        if kind == "health":
            if host in self.fail_cmd:
                return (255, "", "simulated ssh failure")
            return (0, json.dumps(self.health[host]), "")
        if kind == "snapshot":
            return (0, json.dumps(self.snapshots[host]), "")
        raise AssertionError(f"unexpected ssh {host}: {cmd[:80]}")


def _fleet_fakes():
    me = socket.gethostname().split(".")[0]
    discover_fn = lambda: [{"hostname": me}, {"hostname": "peer-a"},
                           {"hostname": "peer-b"}, {"hostname": "peer-c"}]
    pinger = lambda host, timeout: (True, 5.0) if host == "peer-a" else (
        (True, 9.0) if host == "peer-b" else (False, None))
    health = {
        "peer-a": {"has_changelog": True, "has_state": True,
                   "enabled": True, "last_action": "mode_on",
                   "nudge_count": 2, "next_id": 4},
        "peer-b": {"has_changelog": False, "has_state": True,
                   "enabled": False, "last_action": "mode_off",
                   "nudge_count": 0, "next_id": 1},
    }
    return me, discover_fn, pinger, health


class TestDiscoverPeers(AutoSyncTestBase):
    def test_discover_excludes_self_probes_all(self):
        me, discover_fn, pinger, health = _fleet_fakes()
        runner = FleetRunner(health=health)
        results = auto_sync.discover_peers(
            runner=runner, pinger=pinger, discover_fn=discover_fn)
        by_host = {r["host"]: r for r in results}
        self.assertEqual(sorted(by_host), ["peer-a", "peer-b", "peer-c"])
        self.assertTrue(by_host["peer-a"]["auto_capable"])
        self.assertTrue(by_host["peer-a"]["has_changelog"])
        self.assertEqual(by_host["peer-a"]["latency_ms"], 5.0)
        self.assertTrue(by_host["peer-b"]["auto_capable"])
        self.assertFalse(by_host["peer-b"]["has_changelog"])
        self.assertTrue(by_host["peer-b"]["has_state"])
        self.assertFalse(by_host["peer-c"]["ssh_reachable"])
        self.assertFalse(by_host["peer-c"]["auto_capable"])
        peers = auto_sync.load_peers()
        self.assertTrue(peers["peer-a"]["last_health"]["auto_capable"])
        self.assertFalse(peers["peer-c"]["last_health"]["ssh_reachable"])

    def test_discover_unprobed_lists_only(self):
        me, discover_fn, pinger, health = _fleet_fakes()
        calls = []

        def runner(*a):
            calls.append(a)
            raise AssertionError("no ssh when unprobed")

        results = auto_sync.discover_peers(
            probe=False, runner=runner,
            pinger=lambda *a: (_ for _ in ()).throw(
                AssertionError("no ping when unprobed")),
            discover_fn=discover_fn)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r.get("probed") is False for r in results))
        self.assertEqual(calls, [])

    def test_discover_probe_ssh_failure_marks_not_capable(self):
        me, discover_fn, pinger, health = _fleet_fakes()
        runner = FleetRunner(health=health, fail_cmd=("peer-a",))
        results = auto_sync.discover_peers(
            runner=runner, pinger=pinger, discover_fn=discover_fn)
        by_host = {r["host"]: r for r in results}
        self.assertTrue(by_host["peer-a"]["ssh_reachable"])
        self.assertFalse(by_host["peer-a"]["auto_capable"])
        self.assertIn("error", by_host["peer-a"])
        self.assertTrue(by_host["peer-b"]["auto_capable"])

    def test_discover_pinger_exception_is_unreachable(self):
        def pinger(host, timeout):
            raise OSError("no route")

        results = auto_sync.discover_peers(
            runner=FleetRunner(), pinger=pinger,
            discover_fn=lambda: [{"hostname": "peer-a"}])
        self.assertFalse(results[0]["ssh_reachable"])
        self.assertEqual(results[0]["error"], "unreachable")

    def test_remote_mod_loads_real_remote(self):
        mod = auto_sync._remote_mod()
        self.assertTrue(mod.__file__.endswith("/remote/remote.py"))
        for name in ("discover_hosts", "ping_host", "resolve_host"):
            self.assertTrue(callable(getattr(mod, name, None)), name)

    def test_best_effort_helpers_use_real_remote(self):
        self._resolve.stop()
        try:
            mod = auto_sync._remote_mod()
            with patch.object(mod, "discover_hosts",
                              return_value=[{"hostname": "x1"}]):
                self.assertEqual(auto_sync.discover_hosts_best_effort(),
                                 [{"hostname": "x1"}])
            with patch.object(mod, "ping_host",
                              return_value=(True, 3.0)) as mock_ping:
                self.assertEqual(auto_sync.ping_best_effort("x1", 2.0),
                                 (True, 3.0))
                mock_ping.assert_called_once_with("x1", timeout=2.0)
            with patch.object(mod, "resolve_host",
                              return_value="x1-full") as mock_res:
                self.assertEqual(auto_sync.resolve_host_best_effort("x1"),
                                 "x1-full")
                mock_res.assert_called_once_with("x1")
        finally:
            self._resolve.start()

    def test_discover_parallel_keeps_order(self):
        import threading
        seen = []
        lock = threading.Lock()

        def pinger(host, timeout):
            with lock:
                seen.append((host, timeout))
            return (True, 1.0)

        def runner(host, cmd, stdin_text, timeout):
            return (0, json.dumps({"has_changelog": False,
                                   "has_state": False}), "")

        names = [f"peer-{i}" for i in range(8)]
        results = auto_sync.discover_peers(
            runner=runner, pinger=pinger,
            discover_fn=lambda: [{"hostname": n} for n in names])
        self.assertEqual([r["host"] for r in results], names)
        self.assertEqual(len(seen), 8)
        self.assertTrue(all(t == auto_sync.DISCOVER_PING_TIMEOUT
                            for _, t in seen))


class TestWatchOnce(AutoSyncTestBase):
    def _watch_fakes(self, **runner_kw):
        me, discover_fn, pinger, health = _fleet_fakes()
        changelogs = {
            "peer-a": {"next_id": 2, "base_id": 1, "entries": [
                {"id": 1, "kind": "toggle", "action": "upsert",
                 "key": "peer-a",
                 "payload": {"enabled": True, "last_action": "mode_on"},
                 "origin": "peer-a", "ts": 1}]},
            "peer-b": "",
        }
        snapshots = {
            "peer-b": {"toggle": {"enabled": False,
                                  "last_action": "mode_off"},
                       "nudges": {}, "gates": []},
        }
        runner = FleetRunner(health=health, changelogs=changelogs,
                             snapshots=snapshots, **runner_kw)
        kw = dict(runner=runner, pinger=pinger, discover_fn=discover_fn,
                  snapshot_fn=lambda: _state(
                      False, {"agy:s1": _nudge()}),
                  gates_fn=lambda: [_gate("7")])
        return me, kw, runner

    def test_tick_syncs_healthy_skips_unreachable(self):
        me, kw, runner = self._watch_fakes()
        report = auto_sync.watch_once(**kw)
        self.assertEqual(sorted(report["legs"]),
                         ["peer-a", "peer-b", "peer-c"])
        leg_a = report["legs"]["peer-a"]
        self.assertEqual(leg_a["sync"]["pulled"]["entries"], 1)
        self.assertEqual(leg_a["sync"]["pulled"]["inserted"], 1)
        self.assertEqual(leg_a["sync"]["pulled"]["conflicts"], 1)
        self.assertEqual(leg_a["sync"]["pushed"]["entries"], 3)
        self.assertEqual(leg_a["sync"]["pushed"]["inserted"], 3)
        leg_b = report["legs"]["peer-b"]
        self.assertEqual(leg_b["sync"]["pulled"].get("fallback"),
                         "snapshot")
        self.assertEqual(leg_b["sync"]["pushed"]["entries"], 3)
        self.assertEqual(report["legs"]["peer-c"]["skipped"],
                         "unreachable")
        log = auto_sync.load_changelog()
        self.assertEqual(len(log["entries"]), 6)
        self.assertEqual(log["next_id"], 7)
        peers = auto_sync.load_peers()
        self.assertEqual(peers["peer-a"]["pull_cursor"], 1)
        self.assertTrue(peers["peer-a"]["replicas"]["toggle"]["enabled"])
        self.assertFalse(peers["peer-b"]["replicas"]["toggle"]["enabled"])
        self.assertEqual(peers["peer-b"]["replicas"]["nudges"], {})
        self.assertTrue(peers["peer-a"]["last_health"]["auto_capable"])
        self.assertFalse(peers["peer-c"]["last_health"]["ssh_reachable"])

    def test_tick_per_host_isolation(self):
        me, kw, runner = self._watch_fakes(fail_push=("peer-b",))
        report = auto_sync.watch_once(**kw)
        self.assertEqual(report["legs"]["peer-a"]["sync"]["pushed"]
                         ["inserted"], 3)
        self.assertIn("error", report["legs"]["peer-b"]["sync"]["pushed"])
        self.assertEqual(report["legs"]["peer-c"]["skipped"],
                         "unreachable")

    def test_tick_dry_run_writes_nothing(self):
        me, kw, runner = self._watch_fakes()
        report = auto_sync.watch_once(dry_run=True, **kw)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["legs"]["peer-a"]["sync"]["pushed"]
                         ["entries"], 3)
        self.assertFalse(os.path.exists(self.changelog))
        self.assertFalse(os.path.exists(self.peers))

    def test_tick_direction_flags(self):
        me, kw, runner = self._watch_fakes()
        pull_only = auto_sync.watch_once(pull_only=True, **kw)
        self.assertIn("pulled", pull_only["legs"]["peer-a"]["sync"])
        self.assertNotIn("pushed", pull_only["legs"]["peer-a"]["sync"])
        me, kw, runner = self._watch_fakes()
        push_only = auto_sync.watch_once(push_only=True, **kw)
        self.assertIn("pushed", push_only["legs"]["peer-a"]["sync"])
        self.assertNotIn("pulled", push_only["legs"]["peer-a"]["sync"])

    def test_tick_explicit_hosts_drops_self(self):
        me, kw, runner = self._watch_fakes()
        kw.pop("discover_fn")
        report = auto_sync.watch_once(hosts=[me, "peer-a"], **kw)
        self.assertEqual(sorted(report["legs"]), ["peer-a"])
        peers = auto_sync.load_peers()
        self.assertNotIn(me, peers)
        self.assertTrue(peers["peer-a"]["last_health"]["auto_capable"])

    def test_tick_skips_not_capable_without_sync(self):
        me, kw, runner = self._watch_fakes(fail_cmd=("peer-a",))
        report = auto_sync.watch_once(**kw)
        leg = report["legs"]["peer-a"]
        self.assertEqual(leg["skipped"], "not auto-capable")
        self.assertNotIn("sync", leg)
        self.assertTrue(leg["health"]["ssh_reachable"])
        peer_a_calls = [c for c in runner.calls if c[0] == "peer-a"]
        self.assertEqual(len(peer_a_calls), 1)

    def test_second_tick_converges(self):
        me, kw, runner = self._watch_fakes()
        auto_sync.watch_once(**kw)
        me, kw2, runner2 = self._watch_fakes()
        report = auto_sync.watch_once(**kw2)
        self.assertEqual(report["legs"]["peer-a"]["sync"]["pulled"]
                         ["entries"], 0)
        self.assertEqual(report["legs"]["peer-a"]["sync"]["pushed"]
                         ["entries"], 0)
        self.assertEqual(report["legs"]["peer-b"]["sync"]["pushed"]
                         ["entries"], 0)


class TestWatchLoop(AutoSyncTestBase):
    def _loop_kw(self):
        me, discover_fn, pinger, health = _fleet_fakes()
        runner = FleetRunner(
            health=health,
            changelogs={"peer-a": {"next_id": 1, "base_id": 1,
                                   "entries": []},
                        "peer-b": {"next_id": 1, "base_id": 1,
                                   "entries": []}})
        return dict(runner=runner, pinger=pinger, discover_fn=discover_fn,
                    snapshot_fn=lambda: _state(False),
                    gates_fn=lambda: [])

    def test_once_json_shape(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            ticks = auto_sync.watch_loop(as_json=True, once=True,
                                         **self._loop_kw())
        self.assertEqual(ticks, 1)
        report = json.loads(buf.getvalue())
        self.assertEqual(sorted(report["legs"]),
                         ["peer-a", "peer-b", "peer-c"])
        self.assertEqual(report["legs"]["peer-c"]["skipped"],
                         "unreachable")

    def test_once_text_shape(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            ticks = auto_sync.watch_loop(once=True, dry_run=True,
                                         **self._loop_kw())
        self.assertEqual(ticks, 1)
        out = buf.getvalue()
        self.assertIn("peer-a", out)
        self.assertIn("peer-c", out)
        self.assertIn("dry run", out)


class TestDiscoverWatchCLI(AutoSyncTestBase):
    def test_do_auto_sync_discover_json(self):
        sample = [{"host": "peer-a", "ssh_reachable": True,
                   "auto_capable": True}]
        buf = io.StringIO()
        with redirect_stdout(buf), \
             patch.object(auto_sync, "discover_peers",
                          return_value=sample) as mock_disc:
            auto_sync.do_auto_sync(SimpleNamespace(
                host="discover", push_only=False, pull_only=False,
                dry_run=False, status=False, json=True))
        mock_disc.assert_called_once_with()
        data = json.loads(buf.getvalue())
        self.assertEqual(data["peers"], sample)
        self.assertIn("local_device", data)

    def test_do_auto_sync_watch_dispatches(self):
        with patch.object(auto_sync, "watch_loop",
                          return_value=1) as mock_loop:
            auto_sync.do_auto_sync(SimpleNamespace(
                host="watch", push_only=True, pull_only=False,
                dry_run=True, status=False, once=True, interval=5.0,
                json=True))
        mock_loop.assert_called_once_with(None, True, False, True, 5.0,
                                          True, True)

    def test_do_auto_sync_watch_bad_interval_falls_back(self):
        with patch.object(auto_sync, "watch_loop",
                          return_value=1) as mock_loop:
            auto_sync.do_auto_sync(SimpleNamespace(
                host="watch", push_only=False, pull_only=False,
                dry_run=False, status=False, once=True,
                interval="bogus", json=False))
        self.assertEqual(mock_loop.call_args[0][4], 30.0)

    def test_status_view_includes_health(self):
        peers = auto_sync.load_peers()
        rec = auto_sync.peer_record(peers, "peer-a")
        rec["last_health"] = {"host": "peer-a", "ssh_reachable": True,
                              "latency_ms": 5.0}
        auto_sync.save_peers(peers)
        view = auto_sync.status_view(snapshot_fn=lambda: _state(False),
                                     gates_fn=lambda: [])
        self.assertEqual(view["replicas"]["peer-a"]["health"]
                         ["latency_ms"], 5.0)


class TestDiscoverScript(AutoSyncTestBase):
    def test_script_compiles(self):
        compile(auto_sync._DISCOVER_SCRIPT, "discover", "exec")

    def test_script_empty_home(self):
        import shutil
        import subprocess
        import tempfile
        home = tempfile.mkdtemp(prefix="auto-sync-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = dict(os.environ, HOME=home)
        proc = subprocess.run(
            ["sh", "-c", auto_sync.b64_py_cmd(auto_sync._DISCOVER_SCRIPT)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertFalse(data["has_changelog"])
        self.assertFalse(data["has_state"])
        self.assertFalse(data["enabled"])

    def test_script_with_state_and_changelog(self):
        import shutil
        import subprocess
        import tempfile
        home = tempfile.mkdtemp(prefix="auto-sync-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        cfg = os.path.join(home, ".config", "pixos")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "agent_auto_state.json"), "w") as f:
            json.dump({"enabled": True, "last_action": "mode_on",
                       "pending_nudges": {"agy:s1": _nudge(),
                                          "agy:s2": _nudge()}},
                      f)
        with open(os.path.join(cfg, "auto_sync_changelog.json"), "w") as f:
            json.dump({"next_id": 9, "base_id": 1, "entries": []}, f)
        env = dict(os.environ, HOME=home)
        proc = subprocess.run(
            ["sh", "-c", auto_sync.b64_py_cmd(auto_sync._DISCOVER_SCRIPT)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(data["has_changelog"])
        self.assertTrue(data["has_state"])
        self.assertTrue(data["enabled"])
        self.assertEqual(data["nudge_count"], 2)
        self.assertEqual(data["next_id"], 9)


class FakeMesh:
    """Stub mesh lib for transport-selection tests (no sockets)."""
    MESH_PORT = 18770
    MESH_VERSION = "1"

    def __init__(self, healthy=True, node="peer1"):
        self.healthy = healthy
        self.node = node
        self.pulls = []
        self.pushes = []

    def peer_health(self, peer, port=18770, timeout=10):
        if not self.healthy:
            return False, "unreachable"
        return True, {"node": self.node, "mesh_version": "1",
                      "changelog_cursor": 3}

    def ensure_token(self):
        return "tok"

    def pull_from_mesh_peer(self, peer, token, port=18770, dry_run=False,
                            timeout=30, snapshot_fn=None, gates_fn=None):
        self.pulls.append(peer)
        return {"entries": 1, "inserted": 1, "updated": 0, "deleted": 0,
                "skipped": 0, "conflicts": 0, "cursor_from": 0,
                "cursor_to": 1, "transport": "mesh"}

    def push_to_mesh_peer(self, peer, token, snapshot, origin, port=18770,
                          dry_run=False, timeout=30):
        self.pushes.append(peer)
        return {"entries": 1, "inserted": 1, "updated": 0, "deleted": 0,
                "skipped": 0, "transport": "mesh"}


class _FailSSH:
    def run(self, *a, **k):
        raise AssertionError("SSH must not run when mesh is selected")


class TestMeshTransportSelection(AutoSyncTestBase):
    def test_auto_prefers_mesh(self):
        fake = FakeMesh()
        report = auto_sync.sync_with_peer(
            "peer1", snapshot_fn=lambda: _state(True),
            gates_fn=lambda limit: [], transport="auto", mesh=fake,
            runner=_FailSSH())
        self.assertEqual(report.get("transport"), "mesh")
        self.assertEqual(fake.pulls, ["peer1"])
        self.assertEqual(fake.pushes, ["peer1"])

    def _empty_changelog_runner(self):
        def runner(host, cmd, stdin_text, timeout):
            if "auto_sync_changelog" in cmd:
                return (0, json.dumps({"next_id": 1, "base_id": 1,
                                       "entries": []}), "")
            return (0, "", "")
        return runner

    def test_auto_falls_back_to_ssh(self):
        fake = FakeMesh(healthy=False)
        report = auto_sync.sync_with_peer(
            "peer1", snapshot_fn=lambda: _state(False),
            gates_fn=lambda limit: [], transport="auto", mesh=fake,
            runner=self._empty_changelog_runner())
        self.assertEqual(report.get("transport"), "ssh")
        self.assertEqual(fake.pulls, [])
        self.assertEqual(fake.pushes, [])

    def test_mesh_only_errors_when_down(self):
        fake = FakeMesh(healthy=False)
        report = auto_sync.sync_with_peer(
            "peer1", snapshot_fn=lambda: _state(False),
            gates_fn=lambda limit: [], transport="mesh", mesh=fake,
            runner=_FailSSH())
        self.assertEqual(report.get("transport"), "mesh")
        self.assertIn("mesh unavailable", report.get("error", ""))

    def test_ssh_only_never_probes_mesh(self):
        def fail_health(peer, port=18770, timeout=10):
            raise AssertionError("mesh must not be probed on ssh transport")

        fake = FakeMesh()
        fake.peer_health = fail_health
        report = auto_sync.sync_with_peer(
            "peer1", pull_only=True,
            snapshot_fn=lambda: _state(False),
            gates_fn=lambda limit: [], transport="ssh", mesh=fake,
            runner=self._empty_changelog_runner())
        self.assertEqual(report.get("transport"), "ssh")
        self.assertEqual(fake.pulls, [])

    def test_self_alias_health_falls_back(self):
        import socket as _sock
        me = _sock.gethostname().split(".")[0]
        fake = FakeMesh(healthy=True, node=me)
        report = auto_sync.sync_with_peer(
            "some-alias", snapshot_fn=lambda: _state(False),
            gates_fn=lambda limit: [], transport="auto", mesh=fake,
            runner=self._empty_changelog_runner())
        self.assertEqual(report.get("transport"), "ssh")
        self.assertEqual(fake.pulls, [])


class TestFleetView(AutoSyncTestBase):
    def test_view_reads_only(self):
        auto_sync.save_changelog({"next_id": 2, "base_id": 1, "entries": [
            {"id": 1, "kind": "toggle", "action": "upsert", "key": "peer1",
             "payload": {"enabled": True, "last_action": "on"},
             "origin": "peer1", "ts": 1}]})
        peers = auto_sync.load_peers()
        rec = auto_sync.peer_record(peers, "peer1")
        rec["replicas"] = {"toggle": {"enabled": True},
                           "nudges": {}, "gates": []}
        auto_sync.save_peers(peers)
        before_log = dict(auto_sync.load_changelog())
        before_peers = dict(auto_sync.load_peers())
        fake = FakeMesh()
        view = auto_sync.fleet_view(mesh=fake,
                                    snapshot_fn=lambda: _state(True),
                                    gates_fn=lambda limit: [])
        self.assertIn("peer1", view["nodes"])
        self.assertTrue(view["nodes"]["peer1"]["health"]["mesh_reachable"])
        self.assertEqual(view["nodes"]["peer1"]["replica"]["toggle"],
                         {"enabled": True})
        self.assertEqual(auto_sync.load_changelog(), before_log)
        self.assertEqual(auto_sync.load_peers(), before_peers)

    def test_view_marks_down_peers(self):
        fake = FakeMesh(healthy=False)
        view = auto_sync.fleet_view(peers=["ghost"], mesh=fake,
                                    snapshot_fn=lambda: _state(False),
                                    gates_fn=lambda limit: [])
        health = view["nodes"]["ghost"]["health"]
        self.assertFalse(health["mesh_reachable"])

    def test_view_drops_self(self):
        import socket as _sock
        me = _sock.gethostname().split(".")[0]
        view = auto_sync.fleet_view(peers=[me, "peer1"],
                                    mesh=FakeMesh(),
                                    snapshot_fn=lambda: _state(False),
                                    gates_fn=lambda limit: [])
        self.assertNotIn(me, view["nodes"])
        self.assertIn("peer1", view["nodes"])


if __name__ == "__main__":
    unittest.main()
