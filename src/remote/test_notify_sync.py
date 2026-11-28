#!/usr/bin/env python3
"""test_notify_sync.py - Fleet notify-inbox sync (owner-wins notice replicas).

Engine unit tests (plan/apply/replica caps, never-local-state) plus
loopback mesh-daemon tests for /v1/notify/pull|snapshot|push (auth
gating, cursor filter, caps, self-push refusal) and the mesh client
helpers (pull/push round-trip over loopback).
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mesh
import notify_sync


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _drain_server(server, thread, timeout=5.0):
    server.shutdown()
    deadline = time.time() + timeout
    live = getattr(server, "_threads", None)
    for t in list(live) if isinstance(live, list) else []:
        if t is threading.current_thread():
            continue
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        try:
            t.join(timeout=remaining)
        except Exception:
            pass
    server.server_close()
    thread.join(timeout=timeout)


def _notice(uuid, summary="s", ts=1700000000.0, node="peer1"):
    return {"uuid": uuid, "summary": summary, "body": "", "app_name": "t",
            "urgency": "NORMAL", "status": "DELIVERED", "timestamp": ts,
            "origin_node": node, "origin_head": "0", "origin_session": ""}


class NotifySyncHomeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="notify-sync-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old_home = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = self.tmp
        self.addCleanup(self._restore_home)

    def _restore_home(self):
        if self.old_home is None:
            os.environ.pop("REAL_HOME", None)
        else:
            os.environ["REAL_HOME"] = self.old_home


class TestPlanAndApply(NotifySyncHomeCase):
    def test_plan_push_new_and_delete(self):
        old = {"notices": [_notice("a"), _notice("b")]}
        new = {"notices": [_notice("b"), _notice("c")]}
        entries = notify_sync.plan_push_entries("peer", new, old, "me")
        by_uuid = {e["payload"].get("uuid"): e["action"] for e in entries}
        self.assertEqual(by_uuid, {"a": "delete", "c": "upsert"})

    def test_plan_push_no_changes_empty(self):
        snap = {"notices": [_notice("a")]}
        self.assertEqual(notify_sync.plan_push_entries("peer", snap, {"notices": [_notice("a")]}, "me"), [])

    def test_apply_upsert_update_delete(self):
        replicas = {}
        counts = notify_sync.apply_entries_to_replicas(replicas, [
            {"kind": "notice", "action": "upsert", "key": "p1/x",
             "payload": _notice("x", "one"), "origin": "p1"},
        ])
        self.assertEqual(counts["inserted"], 1)
        counts = notify_sync.apply_entries_to_replicas(replicas, [
            {"kind": "notice", "action": "upsert", "key": "p1/x",
             "payload": _notice("x", "two"), "origin": "p1"},
        ])
        self.assertEqual(counts["updated"], 1)
        self.assertEqual(replicas["notices"]["p1/x"]["summary"], "two")
        counts = notify_sync.apply_entries_to_replicas(replicas, [
            {"kind": "notice", "action": "delete", "key": "p1/x",
             "payload": {"uuid": "x"}, "origin": "p1"},
        ])
        self.assertEqual(counts["deleted"], 1)
        self.assertEqual(replicas["notices"], {})

    def test_apply_rejects_bad_kinds(self):
        replicas = {}
        counts = notify_sync.apply_entries_to_replicas(replicas, [
            {"kind": "toggle", "action": "upsert", "key": "x", "payload": {}},
            {"kind": "notice", "action": "upsert", "key": "", "payload": {"uuid": "y"}},
            {"kind": "notice", "action": "explode", "key": "p/y",
             "payload": {"uuid": "y"}},
            "not-a-dict",
        ])
        self.assertEqual(counts["skipped"], 4)
        self.assertEqual(replicas.get("notices"), {})

    def test_apply_derives_uuid_from_key(self):
        replicas = {}
        counts = notify_sync.apply_entries_to_replicas(replicas, [
            {"kind": "notice", "action": "upsert", "key": "p/y",
             "payload": {}, "origin": "p"},
        ])
        self.assertEqual(counts["inserted"], 1)
        self.assertEqual(replicas["notices"]["p/y"]["uuid"], "y")

    def test_replica_cap_keeps_newest(self):
        replicas = {}
        entries = [{"kind": "notice", "action": "upsert",
                    "key": f"p/{i}", "payload": _notice(str(i), ts=1700000000.0 + i),
                    "origin": "p"}
                   for i in range(notify_sync.NOTICE_REPLICA_CAP + 50)]
        notify_sync.apply_entries_to_replicas(replicas, entries)
        self.assertEqual(len(replicas["notices"]), notify_sync.NOTICE_REPLICA_CAP)
        self.assertNotIn("p/0", replicas["notices"])
        self.assertIn(f"p/{notify_sync.NOTICE_REPLICA_CAP + 49}", replicas["notices"])

    def test_read_local_notices_inner_dir_first(self):
        # Regression: the notify CLI puts cli/src/notify first on sys.path,
        # so `import notify` resolves to notify.py (not the package) and a
        # naive `from notify.storage import ...` raises ImportError, which
        # read_local_notices used to swallow into an empty snapshot —
        # silently planning zero-entry pushes.
        import subprocess
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        notify_dir = os.path.join(cli_src, "notify")
        probe = (
            "import sys, os, tempfile;"
            f"sys.path.insert(0, {notify_dir!r});"
            "import notify;"
            "assert getattr(notify, '__file__', '').endswith('notify.py'), notify;"
            f"sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r});"
            "import notify_sync;"
            "td = tempfile.mkdtemp();"
            "os.environ['PIXOS_NOTIFY_DB'] = os.path.join(td, 'probe.db');"
            "from storage import NotificationStorage;"
            "from models import Notification;"
            "s = NotificationStorage();"
            "s.save_notification(Notification(summary='probe-1'));"
            "rows = notify_sync.read_local_notices();"
            "print('ROWS:', len(rows));"
            "assert len(rows) == 1, rows;"
            "assert rows[0]['summary'] == 'probe-1';"
        )
        env = dict(os.environ)
        env["PIXOS_TEST_RAW"] = "1"
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 0,
                         f"probe failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn("ROWS: 1", proc.stdout)

    def test_replica_notices_flatten_and_stale(self):
        peers = {"p1": {"last_sync_ts": time.time(), "replicas": {"notices": {"p1/a": _notice("a", ts=2.0)}}},
                 "p2": {"last_sync_ts": 1, "replicas": {"notices": {"p2/b": _notice("b", ts=3.0)}}}}
        import notify_sync as ns
        ns.save_peers(peers)
        rows = ns.replica_notices()
        self.assertEqual([r["uuid"] for r in rows], ["b", "a"])
        self.assertTrue(rows[0]["_replica_stale"])
        self.assertFalse(rows[1]["_replica_stale"])
        self.assertEqual(rows[0]["_replica_peer"], "p2")
        self.assertEqual(len(ns.replica_notices("p1")), 1)


class NotifyMeshDaemonCase(NotifySyncHomeCase):
    def setUp(self):
        super().setUp()
        notify_sync.save_changelog({
            "next_id": 3, "base_id": 1,
            "entries": [
                {"id": 1, "kind": "notice", "action": "upsert",
                 "key": "seed/u1", "payload": _notice("u1", "first", 1700000001.0),
                 "origin": "seed", "ts": 1700000001},
                {"id": 2, "kind": "notice", "action": "upsert",
                 "key": "seed/u2", "payload": _notice("u2", "second", 1700000002.0),
                 "origin": "seed", "ts": 1700000002},
            ],
        })
        self.token = mesh.ensure_token()
        self.port = _free_port()
        self.server = mesh.ThreadingHTTPServer(
            ("127.0.0.1", self.port), mesh.MeshHandler)
        self.server.mesh_token = self.token
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        time.sleep(0.1)

    def tearDown(self):
        _drain_server(self.server, self.thread)

    def _post(self, path, payload, token=None):
        import urllib.request
        import urllib.error
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {token or self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode())
            except (ValueError, UnicodeDecodeError):
                return e.code, {}

    def test_notify_pull_requires_bearer(self):
        code, _ = self._post("/v1/notify/pull", {"cursor": 0}, token="wrong")
        self.assertIn(code, (401, 403))

    def test_notify_pull_cursor_filter(self):
        code, data = self._post("/v1/notify/pull", {"cursor": 1})
        self.assertEqual(code, 200)
        self.assertEqual([e["id"] for e in data["entries"]], [2])
        self.assertEqual(data["cursor"], 2)
        code, data = self._post("/v1/notify/pull", {"cursor": 2})
        self.assertEqual(data["entries"], [])
        self.assertEqual(data["cursor"], 2)

    def test_notify_pull_rejects_bad_cursor(self):
        code, _ = self._post("/v1/notify/pull", {"cursor": "xx"})
        self.assertEqual(code, 400)

    def test_notify_push_self_refused(self):
        code, data = self._post("/v1/notify/push", {
            "sender": mesh.local_device_tag(), "entries": [], "cursor_to": 0})
        self.assertEqual(code, 400)
        self.assertIn("self-push", data.get("error", ""))

    def test_notify_push_over_cap_refused(self):
        code, data = self._post("/v1/notify/push", {
            "sender": "p1",
            "entries": [{"kind": "notice"}] * (mesh.MAX_PUSH_ENTRIES + 1),
            "cursor_to": 0})
        self.assertEqual(code, 413)

    def test_notify_push_applies_to_sender_replicas(self):
        code, data = self._post("/v1/notify/push", {
            "sender": "p9", "cursor_to": 5,
            "entries": [{"kind": "notice", "action": "upsert", "key": "p9/z",
                         "payload": _notice("z", "pushed"), "origin": "p9"}]})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["counts"]["inserted"], 1)
        self.assertFalse(data["sealed"])
        peers = notify_sync.load_peers()
        self.assertIn("p9/z", peers["p9"]["replicas"]["notices"])

    def test_notify_push_sealed_round_trip(self):
        import mesh_crypto as mc
        kid, key = mc.active_key()
        env = mc.seal_entries(
            [{"kind": "notice", "action": "upsert", "key": "pz/s",
              "payload": _notice("s", "sealed"), "origin": "pz", "id": 9}],
            key, kid)
        code, data = self._post("/v1/notify/push", {
            "sender": "pz", "cursor_to": 9, "sealed": env})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["sealed"])
        self.assertEqual(data["kid"], kid)
        self.assertEqual(data["counts"]["inserted"], 1)
        peers = notify_sync.load_peers()
        self.assertIn("pz/s", peers["pz"]["replicas"]["notices"])

    def test_notify_push_sealed_unknown_kid_fails_closed(self):
        import mesh_crypto as mc
        mc.ensure_keyring()
        env = mc.seal_entries([{"kind": "notice"}], b"\x99" * 32, "k-foreign")
        code, data = self._post("/v1/notify/push", {
            "sender": "pz", "cursor_to": 1, "sealed": env})
        self.assertEqual(code, 400)
        self.assertIn("unknown key", data.get("error", ""))
        peers = notify_sync.load_peers()
        self.assertNotIn("pz", peers)

    def test_notify_push_sealed_no_keyring_fails_closed(self):
        import mesh_crypto as mc
        env = mc.seal_entries([{"kind": "notice"}], b"\x99" * 32, "k-x")
        code, data = self._post("/v1/notify/push", {
            "sender": "pz", "cursor_to": 1, "sealed": env})
        self.assertEqual(code, 400)
        self.assertIn("no notify keyring", data.get("error", ""))

    def test_notify_pull_sealed_when_keyed(self):
        import mesh_crypto as mc
        kid, _ = mc.active_key()
        code, data = self._post("/v1/notify/pull", {"cursor": 0})
        self.assertEqual(code, 200)
        self.assertTrue(data["is_sealed"])
        self.assertEqual(data["kid"], kid)
        self.assertNotIn("entries", data)
        opened, _ = mc.open_envelope(data["sealed"], mc.all_keys())
        self.assertEqual([e["id"] for e in opened], [1, 2])

    def test_notify_pull_plaintext_when_unkeyed(self):
        code, data = self._post("/v1/notify/pull", {"cursor": 0})
        self.assertEqual(code, 200)
        self.assertFalse(data["is_sealed"])
        self.assertEqual([e["id"] for e in data["entries"]], [1, 2])

    def test_notify_mesh_client_sealed_round_trip(self):
        import mesh_crypto as mc
        mc.ensure_keyring()
        res = mesh.pull_notify_from_mesh_peer("127.0.0.1", self.token, port=self.port)
        self.assertEqual(res["transport"], "mesh")
        self.assertTrue(res["sealed"])
        self.assertEqual(res["entries"], 2)
        self.assertEqual(res["inserted"], 2)
        snap = {"notices": [_notice("w9", "client-sealed")]}
        res = mesh.push_notify_to_mesh_peer("127.0.0.1", self.token, snap,
                                            "pusher", port=self.port)
        self.assertTrue(res["sealed"])
        self.assertEqual(res["entries"], 1)
        self.assertNotIn("error", res)

    def test_notify_mesh_client_round_trip(self):
        # Pull side: fresh entries land in replicas, cursor advances.
        res = mesh.pull_notify_from_mesh_peer("127.0.0.1", self.token, port=self.port)
        self.assertEqual(res.get("transport"), "mesh")
        self.assertEqual(res["entries"], 2)
        self.assertEqual(res["inserted"], 2)
        peers = notify_sync.load_peers()
        recs = [r for name, r in peers.items()
                if isinstance(r, dict) and r.get("replicas", {}).get("notices")]
        self.assertEqual(len(recs), 1)
        # Second pull: nothing fresh.
        res2 = mesh.pull_notify_from_mesh_peer("127.0.0.1", self.token, port=self.port)
        self.assertEqual(res2["entries"], 0)

    def test_notify_mesh_push_round_trip(self):
        snap = {"notices": [_notice("w1", "client-push")]}
        res = mesh.push_notify_to_mesh_peer("127.0.0.1", self.token, snap,
                                            "pusher", port=self.port)
        self.assertEqual(res.get("transport"), "mesh")
        self.assertEqual(res["entries"], 1)
        self.assertNotIn("error", res)
        # No-op second push: plan is empty.
        res2 = mesh.push_notify_to_mesh_peer("127.0.0.1", self.token, snap,
                                             "pusher", port=self.port)
        self.assertEqual(res2["entries"], 0)


if __name__ == "__main__":
    unittest.main()
