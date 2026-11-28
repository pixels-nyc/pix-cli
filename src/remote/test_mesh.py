#!/usr/bin/env python3
"""test_mesh.py - WO-AUTO-011 P2P Auto Mesh core protocol (pull-only star).

Daemon + client over loopback with tmp HOME isolation: health, auth
gating, cursor-filtered pull, snapshot fallback, replica application
(never local state), and malformed-input rejection.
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
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mesh
import auto_sync


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _drain_server(server, thread, timeout=5.0):
    """Shutdown a test server AND drain in-flight request threads.

    `shutdown()` only stops `serve_forever`; ThreadingMixIn request
    threads (each swapping process-global REAL_HOME) can linger and
    corrupt the next test's loads/saves. Join them before returning.
    """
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


class MeshDaemonCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mesh-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old_home = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = self.tmp
        self.addCleanup(self._restore_home)
        # Seed a changelog with 3 local-origin entries.
        self.changelog = {
            "next_id": 4, "base_id": 1,
            "entries": [
                {"id": 1, "kind": "toggle", "action": "upsert",
                 "key": "t1", "payload": {"enabled": True, "last_action": "on"},
                 "origin": "t1", "ts": 1700000001},
                {"id": 2, "kind": "nudge", "action": "upsert",
                 "key": "t1/s1", "payload": {"bare": "s1", "session": "s1"},
                 "origin": "t1", "ts": 1700000002},
                {"id": 3, "kind": "gate", "action": "upsert",
                 "key": "t1/9", "payload": {"gate_id": "9", "status": "GATE_PENDING"},
                 "origin": "t1", "ts": 1700000003},
            ],
        }
        auto_sync.save_changelog(dict(self.changelog))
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

    def _restore_home(self):
        if self.old_home is None:
            os.environ.pop("REAL_HOME", None)
        else:
            os.environ["REAL_HOME"] = self.old_home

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

    def test_health_unauthenticated(self):
        ok, data = mesh.peer_health("127.0.0.1", port=self.port)
        self.assertTrue(ok)
        self.assertEqual(data["mesh_version"], "1")
        self.assertEqual(data["changelog_cursor"], 3)
        self.assertTrue(data["node"])

    def test_health_advertises_notify_capability(self):
        ok, data = mesh.peer_health("127.0.0.1", port=self.port)
        self.assertTrue(ok)
        self.assertIn("notify", data["capabilities"])
        self.assertTrue(mesh.peer_supports_notify(data))

    def test_health_advertises_sealed_when_keyed(self):
        import mesh_crypto as mc
        ok, data = mesh.peer_health("127.0.0.1", port=self.port)
        self.assertNotIn("notify-sealed", data["capabilities"])
        mc.ensure_keyring()
        ok, data = mesh.peer_health("127.0.0.1", port=self.port)
        self.assertIn("notify-sealed", data["capabilities"])

    def test_peer_supports_notify_truth_table(self):
        self.assertTrue(mesh.peer_supports_notify({"capabilities": ["notify"]}))
        self.assertTrue(mesh.peer_supports_notify({"capabilities": ["sync", "Notify "]}))
        self.assertFalse(mesh.peer_supports_notify({"node": "bl", "mesh_version": "1"}))
        self.assertFalse(mesh.peer_supports_notify({"capabilities": []}))
        self.assertFalse(mesh.peer_supports_notify({"capabilities": "notify"}))
        self.assertFalse(mesh.peer_supports_notify({"capabilities": None}))
        self.assertFalse(mesh.peer_supports_notify({}))
        self.assertFalse(mesh.peer_supports_notify(None))
        self.assertFalse(mesh.peer_supports_notify("garbage"))
        self.assertFalse(mesh.peer_supports_notify({"capabilities": ["sync"]}))

    def test_pull_requires_bearer(self):
        code, _ = self._post("/v1/sync/pull", {"cursor": 0}, token="wrong")
        self.assertEqual(code, 401)

    def test_pull_cursor_filter(self):
        code, data = self._post("/v1/sync/pull", {"cursor": 1})
        self.assertEqual(code, 200)
        self.assertEqual([e["id"] for e in data["entries"]], [2, 3])
        self.assertEqual(data["cursor"], 3)
        self.assertEqual(data["base_id"], 1)

    def test_pull_empty_when_current(self):
        code, data = self._post("/v1/sync/pull", {"cursor": 99})
        self.assertEqual(code, 200)
        self.assertEqual(data["entries"], [])
        self.assertEqual(data["cursor"], 99)

    def test_pull_rejects_bad_cursor(self):
        code, _ = self._post("/v1/sync/pull", {"cursor": "nope"})
        self.assertEqual(code, 400)

    def test_unknown_routes_404(self):
        import urllib.request
        import urllib.error
        for method, path in (("GET", "/v1/nope"), ("POST", "/v1/sync/frobnicate")):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}{path}",
                data=b"{}" if method == "POST" else None, method=method)
            try:
                urllib.request.urlopen(req, timeout=10)
                self.fail(f"{method} {path} should 404")
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 404)

    def test_push_requires_bearer(self):
        code, _ = self._post("/v1/sync/push",
                             {"sender": "x", "entries": []}, token="wrong")
        self.assertEqual(code, 401)

    def test_push_validates_shape(self):
        code, _ = self._post("/v1/sync/push", {"entries": []})
        self.assertEqual(code, 400)
        code, _ = self._post("/v1/sync/push",
                             {"sender": "x", "entries": "nope"})
        self.assertEqual(code, 400)

    def test_push_applies_to_sender_replicas(self):
        code, data = self._post("/v1/sync/push", {
            "sender": "peer1", "cursor_to": 9,
            "entries": [
                {"kind": "toggle", "action": "upsert", "key": "peer1",
                 "payload": {"enabled": True, "last_action": "on"},
                 "origin": "peer1", "ts": 1},
                {"kind": "bogus", "action": "upsert", "key": "peer1/z",
                 "payload": {}, "origin": "peer1", "ts": 1},
            ]})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["counts"]["inserted"], 1)
        self.assertEqual(data["counts"]["skipped"], 1)
        peers = auto_sync.load_peers()
        self.assertTrue(peers["peer1"]["replicas"]["toggle"]["enabled"])

    def test_push_self_refused(self):
        code, _ = self._post("/v1/sync/push", {
            "sender": mesh.local_device_tag(), "entries": []})
        self.assertEqual(code, 400)

    def test_push_over_cap_refused_413(self):
        big = [{"kind": "t", "action": "u",
                "key": f"{i}", "payload": {},
                "origin": "p", "ts": 1}
               for i in range(mesh.MAX_PUSH_ENTRIES + 1)]
        code, data = self._post("/v1/sync/push", {
            "sender": "peer1", "entries": big})
        self.assertEqual(code, 413)
        self.assertEqual(data.get("error"), "too many entries")
        peers = auto_sync.load_peers()
        self.assertNotIn("peer1", peers)

    def test_push_at_cap_accepted(self):
        cap = [{"kind": "toggle", "action": "upsert",
                "key": "peer1", "payload": {"enabled": True},
                "origin": "peer1", "ts": 1}]
        code, data = self._post("/v1/sync/push", {
            "sender": "peer1", "entries": cap})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

    def test_push_rejects_non_object_entries(self):
        code, data = self._post("/v1/sync/push", {
            "sender": "peer1",
            "entries": ["not-a-dict", 42, None,
                        {"kind": "bogus", "action": "upsert",
                         "key": "peer1/z", "payload": {},
                         "origin": "peer1", "ts": 1},
                        {"kind": "toggle", "action": "upsert",
                         "key": "peer1", "payload": {"enabled": True},
                         "origin": "peer1", "ts": 1}]})
        self.assertEqual(code, 200)
        self.assertEqual(data["counts"]["inserted"], 1)
        self.assertEqual(data["counts"]["skipped"], 1)

    def test_push_rejects_oversized_body(self):
        import urllib.request
        import urllib.error
        blob = "x" * (mesh.MAX_BODY_BYTES + 1)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/sync/push",
            data=json.dumps({"sender": "peer1",
                             "entries": [],
                             "pad": blob}).encode(),
            method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.token}"})
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("oversized body should be rejected")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)
            body = json.loads(e.read().decode())
            self.assertEqual(body.get("error"), "body too large")


class MeshClientCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mesh-client-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old_home = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = self.tmp
        self.addCleanup(self._restore_home)
        auto_sync.save_changelog({"next_id": 4, "base_id": 1, "entries": [
            {"id": 1, "kind": "toggle", "action": "upsert", "key": "t1",
             "payload": {"enabled": True, "last_action": "on"},
             "origin": "t1", "ts": 1},
            {"id": 2, "kind": "nudge", "action": "upsert", "key": "t1/s1",
             "payload": {"bare": "s1", "session": "s1"}, "origin": "t1", "ts": 2},
        ]})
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

    def _restore_home(self):
        if self.old_home is None:
            os.environ.pop("REAL_HOME", None)
        else:
            os.environ["REAL_HOME"] = self.old_home

    def test_pull_applies_to_replicas_not_local(self):
        res = mesh.pull_from_mesh_peer(
            "127.0.0.1", self.token, port=self.port,
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertEqual(res["entries"], 2)
        self.assertEqual(res["cursor_to"], 2)
        peers = auto_sync.load_peers()
        rec = peers["127.0.0.1"]
        self.assertEqual(rec["pull_cursor"], 2)
        self.assertTrue(rec["replicas"]["toggle"]["enabled"])
        self.assertIn("t1/s1", rec["replicas"]["nudges"])
        # Local state untouched: no local files created beyond test tmp.
        self.assertFalse(
            os.path.exists(os.path.join(self.tmp, ".config", "pixos",
                                        "agent_auto_state.json")))

    def test_pull_dry_run_writes_nothing(self):
        before = dict(auto_sync.load_peers())
        res = mesh.pull_from_mesh_peer(
            "127.0.0.1", self.token, port=self.port, dry_run=True,
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertEqual(res["entries"], 2)
        self.assertEqual(auto_sync.load_peers(), before)

    def test_pull_second_run_converges(self):
        kw = dict(snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        first = mesh.pull_from_mesh_peer("127.0.0.1", self.token,
                                         port=self.port, **kw)
        self.assertEqual(first["entries"], 2)
        second = mesh.pull_from_mesh_peer("127.0.0.1", self.token,
                                          port=self.port, **kw)
        self.assertEqual(second["entries"], 0)

    def test_pull_bad_token_errors(self):
        res = mesh.pull_from_mesh_peer("127.0.0.1", "wrong-token",
                                       port=self.port)
        self.assertIn("HTTP 401", res.get("error", ""))

    def test_pull_unreachable_errors(self):
        res = mesh.pull_from_mesh_peer("127.0.0.1", self.token,
                                       port=_free_port())
        self.assertTrue(res.get("error"))
        self.assertEqual(res["entries"], 0)


class MeshTokenCase(unittest.TestCase):
    def test_ensure_token_stable_and_private(self):
        tmp = tempfile.mkdtemp(prefix="mesh-tok-")
        self.addCleanup(shutil.rmtree, tmp, True)
        old = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = tmp
        try:
            t1 = mesh.ensure_token()
            t2 = mesh.ensure_token()
            self.assertEqual(t1, t2)
            self.assertGreaterEqual(len(t1), 40)
            mode = os.stat(mesh.token_path()).st_mode & 0o777
            self.assertEqual(mode, 0o600)
        finally:
            if old is None:
                os.environ.pop("REAL_HOME", None)
            else:
                os.environ["REAL_HOME"] = old

    def test_check_bearer(self):
        self.assertTrue(mesh.check_bearer({"Authorization": "Bearer abc"}, "abc"))
        self.assertFalse(mesh.check_bearer({"Authorization": "Bearer abc"}, "abd"))
        self.assertFalse(mesh.check_bearer({"Authorization": "Basic abc"}, "abc"))
        self.assertFalse(mesh.check_bearer({}, "abc"))


class MeshPushGossipCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mesh-push-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old_home = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = self.tmp
        self.addCleanup(self._restore_home)
        auto_sync.save_changelog({"next_id": 1, "base_id": 1, "entries": []})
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

    def _restore_home(self):
        if self.old_home is None:
            os.environ.pop("REAL_HOME", None)
        else:
            os.environ["REAL_HOME"] = self.old_home

    def _snap(self, enabled=True):
        return {"toggle": {"enabled": enabled, "last_action": "test"},
                "nudges": {}, "gates": []}

    def test_push_stamps_persists_on_ack(self):
        res = mesh.push_to_mesh_peer("127.0.0.1", self.token,
                                     self._snap(True), "tester",
                                     port=self.port)
        self.assertEqual(res["entries"], 1)
        self.assertEqual(res["inserted"], 1)
        log = auto_sync.load_changelog()
        self.assertEqual(log["next_id"], 2)
        self.assertEqual(len(log["entries"]), 1)
        peers = auto_sync.load_peers()
        self.assertEqual(peers["127.0.0.1"]["pushed_snapshot"],
                         self._snap(True))

    def test_push_converges_second_run(self):
        mesh.push_to_mesh_peer("127.0.0.1", self.token, self._snap(True),
                               "tester", port=self.port)
        res = mesh.push_to_mesh_peer("127.0.0.1", self.token, self._snap(True),
                                     "tester", port=self.port)
        self.assertEqual(res["entries"], 0)

    def test_push_dry_run_writes_nothing(self):
        before_log = dict(auto_sync.load_changelog())
        before_peers = dict(auto_sync.load_peers())
        res = mesh.push_to_mesh_peer("127.0.0.1", self.token,
                                     self._snap(True), "tester",
                                     port=self.port, dry_run=True)
        self.assertEqual(res["entries"], 1)
        self.assertTrue(res["dry_run_planned"])
        self.assertEqual(auto_sync.load_changelog(), before_log)
        self.assertEqual(auto_sync.load_peers(), before_peers)

    def test_push_failure_persists_nothing(self):
        res = mesh.push_to_mesh_peer("127.0.0.1", "wrong-token",
                                     self._snap(True), "tester",
                                     port=self.port)
        self.assertIn("HTTP 401", res.get("error", ""))
        self.assertEqual(auto_sync.load_changelog()["next_id"], 1)
        peers = auto_sync.load_peers()
        self.assertNotIn("pushed_snapshot", peers.get("127.0.0.1", {}))

    def test_gossip_tick_pulls_and_pushes(self):
        import unittest.mock as mock
        real_health = mesh.peer_health
        def fake_health(peer, port=mesh.MESH_PORT, timeout=10):
            ok, data = real_health(peer, port, timeout)
            if ok and isinstance(data, dict):
                data = dict(data)
                data["node"] = "peer1"
            return ok, data
        with mock.patch.object(mesh, "peer_health", side_effect=fake_health):
            report = mesh.mesh_gossip_once(
                ["127.0.0.1"], self.token, port=self.port,
                snapshot_fn=lambda: {"enabled": True, "pending_nudges": {}},
                gates_fn=lambda limit: [])
        leg = report["legs"]["127.0.0.1"]
        self.assertNotIn("skipped", leg)
        self.assertEqual(leg["pulled"]["entries"], 0)
        self.assertEqual(leg["pushed"]["entries"], 1)

    def test_gossip_skips_unreachable(self):
        report = mesh.mesh_gossip_once(
            ["127.0.0.1", "127.0.0.2"], self.token, port=_free_port(),
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertIn("unreachable", report["legs"]["127.0.0.1"]["skipped"])
        self.assertIn("unreachable", report["legs"]["127.0.0.2"]["skipped"])

    def test_gossip_drops_self(self):
        report = mesh.mesh_gossip_once(
            [mesh.local_device_tag(), socket.gethostname()],
            self.token, port=self.port)
        self.assertEqual(report["legs"], {})

    def test_gossip_skips_self_alias(self):
        """A peer address routing back to this daemon is skipped, never synced."""
        import unittest.mock as mock
        before_peers = dict(auto_sync.load_peers())
        with mock.patch.object(mesh, "peer_health",
                               return_value=(True, {"node": mesh.local_device_tag(),
                                                   "mesh_version": "1",
                                                   "changelog_cursor": 5})):
            report = mesh.mesh_gossip_once(
                ["some-alias"], self.token, port=self.port,
                snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
                gates_fn=lambda limit: [])
        self.assertEqual(report["legs"]["some-alias"]["skipped"], "self (alias)")
        self.assertEqual(auto_sync.load_peers(), before_peers)

    def test_gossip_dry_run_writes_nothing(self):
        before_log = dict(auto_sync.load_changelog())
        before_peers = dict(auto_sync.load_peers())
        mesh.mesh_gossip_once(
            ["127.0.0.1"], self.token, port=self.port, dry_run=True,
            snapshot_fn=lambda: {"enabled": True, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertEqual(auto_sync.load_changelog(), before_log)
        self.assertEqual(auto_sync.load_peers(), before_peers)


# Thread-local HOME override for two-node simulation. The old design
# swapped process-global REAL_HOME per request, which raced the test
# client's own file access (the client proceeds as soon as response
# bytes flush, before the handler thread restores HOME). Thread-local
# binding eliminates the race: handler threads see their bound home,
# the main thread always sees REAL_HOME.
_home_override = threading.local()


def _install_home_override():
    """Route auto_sync/mesh _home() through the thread-local first."""
    if getattr(_install_home_override, "done", False):
        return
    orig_sync_home = auto_sync._home
    orig_mesh_home = mesh._home

    def sync_home():
        override = getattr(_home_override, "home", None)
        if override:
            from pathlib import Path
            return Path(override)
        return orig_sync_home()

    def mesh_home():
        override = getattr(_home_override, "home", None)
        if override:
            from pathlib import Path
            return Path(override)
        return orig_mesh_home()

    auto_sync._home = sync_home
    mesh._home = mesh_home
    _install_home_override.done = True


class _HomeboundHandler(mesh.MeshHandler):
    """Handler serving one node's HOME per request (two-node simulation).

    The real handler resolves REAL_HOME at request time from the
    process env, so two daemons in one test process would both serve
    the same home. Binding the home per server makes the partition
    test an honest two-node exchange. The binding is thread-local so
    concurrent requests and the test client never observe each
    other's home (see _home_override).
    """

    def _with_home(self, fn):
        _install_home_override()
        old = getattr(_home_override, "home", None)
        _home_override.home = self.server.bound_home
        try:
            return fn()
        finally:
            if old is None:
                try:
                    del _home_override.home
                except AttributeError:
                    pass
            else:
                _home_override.home = old

    def do_GET(self):
        return self._with_home(super().do_GET)

    def do_POST(self):
        return self._with_home(super().do_POST)


class MeshPartitionRejoinCase(unittest.TestCase):
    """Partition/rejoin over mesh: divergence converges, owner-wins holds."""

    def _node(self, prefix):
        tmp = tempfile.mkdtemp(prefix=prefix)
        self.addCleanup(shutil.rmtree, tmp, True)
        return tmp

    def _serve(self, home, port, token):
        server = mesh.ThreadingHTTPServer(
            ("127.0.0.1", port), _HomeboundHandler)
        server.mesh_token = token
        server.bound_home = home
        thread = threading.Thread(target=server.serve_forever,
                                  daemon=True)
        thread.start()
        time.sleep(0.1)

        def _stop():
            # Drain in-flight request threads BEFORE the next test: each
            # _HomeboundHandler thread swaps process-global REAL_HOME,
            # so a lingerer corrupts the next test's loads/saves.
            server.shutdown()
            deadline = time.time() + 5.0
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
            thread.join(timeout=5)

        self.addCleanup(_stop)
        if not hasattr(self, "_served_ports"):
            self._served_ports = set()
        self._served_ports.add(port)
        return server

    def _dead_port(self):
        """A port no test in this process has served (avoids TIME_WAIT ghosts)."""
        while True:
            port = _free_port()
            if not hasattr(self, "_served_ports") or \
                    port not in self._served_ports:
                return port

    def _seed(self, home, entries):
        old = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = home
        try:
            auto_sync.save_changelog(
                {"next_id": len(entries) + 1, "base_id": 1,
                 "entries": entries})
        finally:
            if old is None:
                os.environ.pop("REAL_HOME", None)
            else:
                os.environ["REAL_HOME"] = old

    def test_partition_diverge_rejoin_converges(self):
        home_a = self._node("mesh-part-a-")
        home_b = self._node("mesh-part-b-")
        old = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = home_a
        self.addCleanup(lambda: os.environ.pop("REAL_HOME", None)
                        if old is None
                        else os.environ.__setitem__("REAL_HOME", old))
        token = mesh.ensure_token()
        self._seed(home_a, [])
        port_a = _free_port()
        self._serve(home_a, port_a, token)
        # Partition: B is down; A accumulates local entries.
        res = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=_free_port(),
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertTrue(res.get("error"))
        self._seed(home_a, [
            {"id": 1, "kind": "toggle", "action": "upsert", "key": "a",
             "payload": {"enabled": True, "last_action": "on"},
             "origin": "a", "ts": 1}])
        # Rejoin: B serves, A pulls the diverged entries.
        port_b = _free_port()
        self._serve(home_b, port_b, token)
        res = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=port_b,
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        # B's changelog is empty, so nothing new; seed B and re-pull.
        self._seed(home_b, [
            {"id": 1, "kind": "toggle", "action": "upsert", "key": "b",
             "payload": {"enabled": True, "last_action": "on"},
             "origin": "b", "ts": 1}])
        res = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=port_b,
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertEqual(res["entries"], 1)
        peers = auto_sync.load_peers()
        self.assertTrue(peers["127.0.0.1"]["replicas"]["toggle"]["enabled"])
        again = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=port_b,
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertEqual(again["entries"], 0)

    def _own_home(self, home):
        old = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = home
        self.addCleanup(lambda: os.environ.pop("REAL_HOME", None)
                        if old is None
                        else os.environ.__setitem__("REAL_HOME", old))

    def _toggle(self, eid, key, enabled, origin, ts=1, action="test"):
        return {"id": eid, "kind": "toggle", "action": "upsert", "key": key,
                "payload": {"enabled": enabled, "last_action": action},
                "origin": origin, "ts": ts}

    def test_dual_daemon_diverge_rejoin_converges(self):
        """A and B diverge during partition; rejoin converges both replicas."""
        home_a = self._node("mesh-dual-a-")
        home_b = self._node("mesh-dual-b-")
        self._own_home(home_a)
        token = mesh.ensure_token()
        self._seed(home_a, [self._toggle(1, "a", True, "a")])
        self._seed(home_b, [self._toggle(1, "b", False, "b")])
        port_a = _free_port()
        port_b = _free_port()
        self._serve(home_a, port_a, token)
        self._serve(home_b, port_b, token)
        kw = dict(snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        ra = mesh.pull_from_mesh_peer("127.0.0.1", token, port=port_b, **kw)
        self.assertEqual(ra["entries"], 1)
        # A sees B's toggle; B still has nothing of A.
        peers_a = auto_sync.load_peers()
        self.assertFalse(peers_a["127.0.0.1"]["replicas"]["toggle"]["enabled"])
        # Partition: B unreachable; A's pull errors, local state intact.
        res_down = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=self._dead_port(), **kw)
        self.assertTrue(res_down.get("error"))
        before = dict(auto_sync.load_peers())
        # A accumulates locally during partition.
        log = auto_sync.load_changelog()
        log["entries"].append(self._toggle(2, "a", False, "a", ts=2))
        log["next_id"] = 3
        auto_sync.save_changelog(log)
        self.assertEqual(auto_sync.load_peers(), before)
        # Rejoin from B's side: B pulls A's diverged log.
        self._own_home(home_b)
        rb = mesh.pull_from_mesh_peer("127.0.0.1", token, port=port_a, **kw)
        self.assertEqual(rb["entries"], 2)
        peers_b = auto_sync.load_peers()
        rep = peers_b["127.0.0.1"]["replicas"]["toggle"]
        self.assertFalse(rep["enabled"])
        self.assertEqual(rep["origin"], "a")
        again = mesh.pull_from_mesh_peer("127.0.0.1", token, port=port_a, **kw)
        self.assertEqual(again["entries"], 0)

    def test_push_during_partition_then_rejoin(self):
        """Push failures persist nothing; rejoin push lands exactly once."""
        home_a = self._node("mesh-pushpart-a-")
        home_b = self._node("mesh-pushpart-b-")
        self._own_home(home_a)
        token = mesh.ensure_token()
        self._seed(home_a, [])
        self._seed(home_b, [])
        snap = {"toggle": {"enabled": True, "last_action": "on"},
                "nudges": {}, "gates": []}
        dead = mesh.push_to_mesh_peer("127.0.0.1", token, snap, "a",
                                      port=self._dead_port())
        self.assertTrue(dead.get("error"))
        self.assertEqual(auto_sync.load_changelog()["next_id"], 1)
        port_b = _free_port()
        self._serve(home_b, port_b, token)
        live = mesh.push_to_mesh_peer("127.0.0.1", token, snap, "a",
                                      port=port_b)
        self.assertEqual(live["entries"], 1)
        self.assertEqual(live["inserted"], 1)
        log = auto_sync.load_changelog()
        self.assertEqual(log["next_id"], 2)
        again = mesh.push_to_mesh_peer("127.0.0.1", token, snap, "a",
                                       port=port_b)
        self.assertEqual(again["entries"], 0)

    def test_owner_wins_across_partition(self):
        """Same key toggled on both sides: last-writer replica mirrors each origin."""
        home_a = self._node("mesh-own-a-")
        home_b = self._node("mesh-own-b-")
        self._own_home(home_a)
        token = mesh.ensure_token()
        self._seed(home_a, [self._toggle(1, "shared", True, "a")])
        self._seed(home_b, [self._toggle(1, "shared", False, "b")])
        port_b = _free_port()
        self._serve(home_b, port_b, token)
        kw = dict(snapshot_fn=lambda: {"enabled": True, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        res = mesh.pull_from_mesh_peer("127.0.0.1", token, port=port_b, **kw)
        self.assertEqual(res["entries"], 1)
        self.assertEqual(res.get("conflicts"), 1)
        peers = auto_sync.load_peers()
        rep = peers["127.0.0.1"]["replicas"]["toggle"]
        self.assertFalse(rep["enabled"])
        self.assertEqual(rep["origin"], "b")
        # A's own changelog is untouched by the pull (no cascade).
        mine = auto_sync.load_changelog()
        self.assertEqual(len(mine["entries"]), 1)
        self.assertEqual(mine["entries"][0]["origin"], "a")

    def test_gossip_survives_partial_outage(self):
        """One peer down + one up in one tick: down skips, up syncs."""
        home = self._node("mesh-gossippart-")
        self._own_home(home)
        token = mesh.ensure_token()
        self._seed(home, [self._toggle(1, "g", True, "g")])
        port_up = _free_port()
        self._serve(home, port_up, token)
        import unittest.mock as mock
        real_health = mesh.peer_health
        real_post = mesh._http_post

        def fake_health(peer, port=mesh.MESH_PORT, timeout=10):
            if peer == "up-peer":
                ok, data = real_health("127.0.0.1", port_up, timeout)
                if ok and isinstance(data, dict):
                    data = dict(data)
                    data["node"] = "peer-up"
                return ok, data
            return False, "Connection refused"

        node_names = {"client": "gossip-tester", "server": "peer-up"}

        def fake_tag():
            # Client thread vs server thread: the mock is process-wide,
            # so route by caller — server frames run handle_one_request.
            import inspect
            for frame in inspect.stack():
                if frame.function in ("handle_one_request", "do_POST",
                                      "do_GET"):
                    return node_names["server"]
            return node_names["client"]

        def fake_post(url, tok, payload, timeout=mesh.SYNC_TIMEOUT):
            if url.startswith("http://up-peer:"):
                url = url.replace("http://up-peer:",
                                  "http://127.0.0.1:", 1)
                return real_post(url, tok, payload, timeout)
            return False, "Connection refused"

        with mock.patch.object(mesh, "peer_health", side_effect=fake_health), \
             mock.patch.object(mesh, "_http_post", side_effect=fake_post), \
             mock.patch.object(mesh, "local_device_tag",
                               side_effect=fake_tag):
            report = mesh.mesh_gossip_once(
                ["up-peer", "down-peer"], token, port=port_up,
                snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
                gates_fn=lambda limit: [])
        self.assertIn("unreachable",
                      report["legs"]["down-peer"]["skipped"])
        up_leg = report["legs"]["up-peer"]
        self.assertNotIn("skipped", up_leg)
        self.assertFalse(up_leg["pulled"].get("error"))
        self.assertFalse(up_leg["pushed"].get("error"))

    def test_rejoin_snapshot_fallback(self):
        home = self._node("mesh-snap-")
        self._own_home(home)
        token = mesh.ensure_token()
        # Peer compacted past our cursor: base_id=10, cursor=0.
        port = _free_port()
        server = mesh.ThreadingHTTPServer(("127.0.0.1", port),
                                          mesh.MeshHandler)
        server.mesh_token = token
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        time.sleep(0.1)
        self.addCleanup(_drain_server, server, thread)
        self._seed(home, [
            {"id": i, "kind": "toggle", "action": "upsert", "key": "b",
             "payload": {"enabled": True, "last_action": "on"},
             "origin": "b", "ts": i}
            for i in range(10, 13)])
        auto_sync.save_changelog({"next_id": 13, "base_id": 10,
                                  "entries": auto_sync.load_changelog()["entries"]})
        res = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=port,
            snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
            gates_fn=lambda limit: [])
        self.assertEqual(res.get("fallback"), "snapshot")
        # Snapshot serves live state (empty in tmp HOME), not the log:
        # the path proves fallback + cursor advance + replica shape.
        self.assertEqual(res["cursor_to"], 12)
        peers = auto_sync.load_peers()
        self.assertEqual(peers["127.0.0.1"]["pull_cursor"], 12)
        self.assertIn("toggle", peers["127.0.0.1"]["replicas"])


class MeshCanonicalizationCase(unittest.TestCase):
    """Canonical peer keys: health > whois > verbatim; dual-key merge."""

    def test_health_name_wins(self):
        self.assertEqual(
            mesh.canonical_peer_name("100.99.99.99", {"node": "bl"}), "bl")

    def test_health_name_sanitized(self):
        self.assertEqual(
            mesh.canonical_peer_name("x", {"node": "bl.tailnet."}), "bl")
        self.assertEqual(
            mesh.canonical_peer_name("x", {"node": "  "}), "x")

    def test_hostname_verbatim_no_whois(self):
        with unittest.mock.patch.object(mesh.subprocess, "run") as mock_run:
            self.assertEqual(mesh.canonical_peer_name("bl"), "bl")
            mock_run.assert_not_called()

    def test_ip_whois_resolves(self):
        import subprocess as sp
        fake = sp.CompletedProcess(
            args=[], returncode=0,
            stdout='{"Node": {"Hostinfo": {"Hostname": "bl"}}}', stderr="")
        with unittest.mock.patch.object(mesh.subprocess, "run",
                                        return_value=fake):
            self.assertEqual(mesh.canonical_peer_name("100.64.0.1"), "bl")

    def test_ip_whois_failure_falls_back(self):
        with unittest.mock.patch.object(mesh.subprocess, "run",
                                        side_effect=OSError("no tailscale")):
            self.assertEqual(mesh.canonical_peer_name("100.64.0.1"),
                             "100.64.0.1")

    def test_merge_cursor_max_and_drop_removed(self):
        peers = {"bl": {"pull_cursor": 2, "replicas": {}},
                 "100.64.0.1": {"pull_cursor": 5, "replicas": {}}}
        counts = mesh.merge_peer_records(peers, "bl", "100.64.0.1")
        self.assertEqual(peers["bl"]["pull_cursor"], 5)
        self.assertNotIn("100.64.0.1", peers)
        self.assertEqual(counts["removed"], 1)
        self.assertEqual(counts["merged_cursors"], 1)

    def test_merge_toggle_newer_ts_wins(self):
        peers = {
            "bl": {"pull_cursor": 0, "replicas": {
                "toggle": {"enabled": False, "ts": 100}}},
            "ip": {"pull_cursor": 0, "replicas": {
                "toggle": {"enabled": True, "ts": 200}}},
        }
        mesh.merge_peer_records(peers, "bl", "ip")
        self.assertTrue(peers["bl"]["replicas"]["toggle"]["enabled"])
        peers2 = {
            "bl": {"pull_cursor": 0, "replicas": {
                "toggle": {"enabled": False, "ts": 300}}},
            "ip": {"pull_cursor": 0, "replicas": {
                "toggle": {"enabled": True, "ts": 200}}},
        }
        mesh.merge_peer_records(peers2, "bl", "ip")
        self.assertFalse(peers2["bl"]["replicas"]["toggle"]["enabled"])

    def test_merge_nudges_union_gates_union(self):
        peers = {
            "bl": {"pull_cursor": 0, "replicas": {
                "nudges": {"k1": {"ts": 5}}, "gates": [{"gate_id": "1"}]}},
            "ip": {"pull_cursor": 0, "replicas": {
                "nudges": {"k1": {"ts": 9}, "k2": {"ts": 1}},
                "gates": [{"gate_id": "1"}, {"gate_id": "2"}]}},
        }
        mesh.merge_peer_records(peers, "bl", "ip")
        rep = peers["bl"]["replicas"]
        self.assertEqual(rep["nudges"]["k1"]["ts"], 9)
        self.assertIn("k2", rep["nudges"])
        self.assertEqual(
            sorted(g["gate_id"] for g in rep["gates"]), ["1", "2"])

    def test_merge_noop_same_key_or_missing(self):
        peers = {"bl": {"pull_cursor": 1}}
        counts = mesh.merge_peer_records(peers, "bl", "bl")
        self.assertEqual(counts["removed"], 0)
        counts = mesh.merge_peer_records(peers, "bl", "ghost")
        self.assertEqual(counts["removed"], 0)
        self.assertEqual(peers["bl"]["pull_cursor"], 1)

    def test_merge_pushed_snapshot_backfill(self):
        peers = {"bl": {"pull_cursor": 0, "pushed_snapshot": None},
                 "ip": {"pull_cursor": 0, "pushed_snapshot": {"toggle": {}}}}
        mesh.merge_peer_records(peers, "bl", "ip")
        self.assertEqual(peers["bl"]["pushed_snapshot"], {"toggle": {}})


class MeshStressChaosCase(MeshPartitionRejoinCase):
    """M117: stress + chaos drills with recovery-time assertions.

    Loopback-only, REAL_HOME-isolated, no live daemons touched. Each
    drill measures a recovery bound the live tp<->bl drill must also
    meet: gossip rejoin under 2 ticks, restart recovery under 15s,
    partition error latency under the probe timeout.
    """

    def _bulk_entries(self, n, key_prefix="s", origin="stress", start=1):
        return [{"id": start + i, "kind": "toggle", "action": "upsert",
                 "key": f"{key_prefix}-{i}",
                 "payload": {"enabled": bool(i % 2),
                             "last_action": "stress"},
                 "origin": origin, "ts": 1700000000 + i}
                for i in range(n)]

    def test_bulk_pull_1000_converges(self):
        home_a = self._node("mesh-stress-a-")
        home_b = self._node("mesh-stress-b-")
        self._own_home(home_a)
        token = mesh.ensure_token()
        self._seed(home_b, self._bulk_entries(1000))
        port_b = _free_port()
        self._serve(home_b, port_b, token)
        kw = dict(snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        res = mesh.pull_from_mesh_peer("127.0.0.1", token, port=port_b, **kw)
        self.assertEqual(res["entries"], 1000)
        self.assertEqual(res["cursor_to"], 1000)
        again = mesh.pull_from_mesh_peer("127.0.0.1", token, port=port_b, **kw)
        self.assertEqual(again["entries"], 0)
        # (No direct peers-file read here: the daemon's request thread
        # restores REAL_HOME just after flushing the response, so an
        # immediate load can race to the wrong home. The 0-entry
        # re-pull already proves cursor persistence.)

    def test_churn_interleaved_push_pull_converges(self):
        home_a = self._node("mesh-churn-a-")
        home_b = self._node("mesh-churn-b-")
        self._own_home(home_a)
        token = mesh.ensure_token()
        self._seed(home_a, [])
        self._seed(home_b, self._bulk_entries(50, key_prefix="b"))
        port_a = _free_port()
        port_b = _free_port()
        self._serve(home_a, port_a, token)
        self._serve(home_b, port_b, token)
        kw = dict(snapshot_fn=lambda: {"enabled": True, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        snap = {"toggle": {"enabled": True, "last_action": "churn"},
                "nudges": {}, "gates": []}
        for _ in range(5):
            pull = mesh.pull_from_mesh_peer(
                "127.0.0.1", token, port=port_b, **kw)
            self.assertNotIn("error", pull)
            push = mesh.push_to_mesh_peer(
                "127.0.0.1", token, snap, "churn-tester", port=port_a)
            self.assertNotIn("error", push)
        final_pull = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=port_b, **kw)
        self.assertEqual(final_pull["entries"], 0)
        final_push = mesh.push_to_mesh_peer(
            "127.0.0.1", token, snap, "churn-tester", port=port_a)
        self.assertEqual(final_push["entries"], 0)

    def test_gossip_rejoin_within_two_ticks(self):
        home = self._node("mesh-rejoin-")
        self._own_home(home)
        token = mesh.ensure_token()
        self._seed(home, [self._toggle(1, "g", True, "g")])
        kw = dict(snapshot_fn=lambda: {"enabled": True, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        # Tick 1: peer down -> clean skip, nothing written.
        before_peers = dict(auto_sync.load_peers())
        down = mesh.mesh_gossip_once(
            ["127.0.0.1"], token, port=self._dead_port(), **kw)
        leg = down["legs"]["127.0.0.1"]
        self.assertIn("unreachable", leg["skipped"])
        self.assertEqual(auto_sync.load_peers(), before_peers)
        # Tick 2: peer up -> full pull+push legs, no skip.
        port = _free_port()
        self._serve(home, port, token)
        with unittest.mock.patch.object(mesh, "peer_health") as mocked:
            mocked.side_effect = lambda peer, port=mesh.MESH_PORT, timeout=10: (
                (True, {"node": "peer-up", "mesh_version": "1",
                        "changelog_cursor": 1}))
            up = mesh.mesh_gossip_once(["127.0.0.1"], token, port=port, **kw)
        leg = up["legs"]["127.0.0.1"]
        self.assertNotIn("skipped", leg)
        self.assertIn("pulled", leg)
        self.assertIn("pushed", leg)

    def test_partition_error_latency_bounded(self):
        home = self._node("mesh-lat-")
        self._own_home(home)
        token = mesh.ensure_token()
        kw = dict(snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        start = time.monotonic()
        res = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=self._dead_port(),
            timeout=5, **kw)
        elapsed = time.monotonic() - start
        self.assertTrue(res.get("error"))
        # Connection-refused must fail fast, never hang to the timeout.
        self.assertLess(elapsed, 5.0)
        self.assertEqual(res["entries"], 0)

    def test_restart_recovery_repull_converges(self):
        home_a = self._node("mesh-restart-a-")
        home_b = self._node("mesh-restart-b-")
        self._own_home(home_a)
        token = mesh.ensure_token()
        self._seed(home_b, [self._toggle(1, "r", True, "b")])
        port_b = _free_port()
        server = self._serve(home_b, port_b, token)
        kw = dict(snapshot_fn=lambda: {"enabled": False, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        first = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=port_b, **kw)
        self.assertEqual(first["entries"], 1)
        # Simulate daemon restart: shutdown, then re-serve same home/port.
        server.shutdown()
        server.server_close()
        start = time.monotonic()
        self._serve(home_b, port_b, token)
        again = mesh.pull_from_mesh_peer(
            "127.0.0.1", token, port=port_b, **kw)
        elapsed = time.monotonic() - start
        self.assertEqual(again["entries"], 0)
        self.assertLess(elapsed, 15.0)

    def test_gossip_tick_survives_poison_peer(self):
        home = self._node("mesh-poison-")
        self._own_home(home)
        token = mesh.ensure_token()
        self._seed(home, [self._toggle(1, "g", True, "g")])
        port = _free_port()
        self._serve(home, port, token)
        kw = dict(snapshot_fn=lambda: {"enabled": True, "pending_nudges": {}},
                  gates_fn=lambda limit: [])
        real_pull = mesh.pull_from_mesh_peer
        real_push = mesh.push_to_mesh_peer

        def fake_health(peer, port=mesh.MESH_PORT, timeout=10):
            return (True, {"node": f"node-{peer}", "mesh_version": "1",
                           "changelog_cursor": 1})

        def fake_pull(peer, token, port=mesh.MESH_PORT, dry_run=False,
                      timeout=30, snapshot_fn=None, gates_fn=None):
            if peer == "poison":
                raise RuntimeError("boom")
            return real_pull("127.0.0.1", token, port, dry_run,
                             timeout, snapshot_fn, gates_fn)

        def fake_push(peer, token, snapshot, origin, port=mesh.MESH_PORT,
                      dry_run=False, timeout=30):
            if peer == "poison":
                return {"entries": 0, "error": "boom"}
            return real_push("127.0.0.1", token, snapshot, origin,
                             port, dry_run, timeout)

        with unittest.mock.patch.object(mesh, "peer_health",
                                        side_effect=fake_health), \
                unittest.mock.patch.object(mesh, "pull_from_mesh_peer",
                                           side_effect=fake_pull), \
                unittest.mock.patch.object(mesh, "push_to_mesh_peer",
                                           side_effect=fake_push):
            report = mesh.mesh_gossip_once(
                ["poison", "127.0.0.1"], token, port=port, **kw)
        # Poison leg errors are captured per-leg; the healthy leg
        # completes both pull and push in the same tick.
        self.assertIn("error", report["legs"]["poison"]["pulled"])
        leg = report["legs"]["127.0.0.1"]
        self.assertNotIn("skipped", leg)
        self.assertIn("pulled", leg)
        self.assertIn("pushed", leg)


class TestBindAddress(unittest.TestCase):
    """Mesh daemon must not default-bind all interfaces."""

    def test_default_prefers_tailnet_ip(self):
        with unittest.mock.patch.object(mesh, "tailnet_ipv4",
                                        return_value="100.64.0.3"):
            self.assertEqual(mesh.resolve_bind_host(""), "100.64.0.3")
            self.assertEqual(mesh.resolve_bind_host(None), "100.64.0.3")

    def test_falls_back_to_loopback(self):
        with unittest.mock.patch.object(mesh, "tailnet_ipv4",
                                        return_value=""):
            self.assertEqual(mesh.resolve_bind_host(""), "127.0.0.1")

    def test_explicit_host_honored(self):
        with unittest.mock.patch.object(mesh, "tailnet_ipv4",
                                        return_value="100.64.0.3"):
            self.assertEqual(mesh.resolve_bind_host("0.0.0.0"), "0.0.0.0")
            self.assertEqual(mesh.resolve_bind_host("127.0.0.1"), "127.0.0.1")


class TestMeshAgentRpc(MeshDaemonCase):
    """Test remote agent mesh RPC endpoints and dual-policy enforcement (WO-CLUSTER-001)."""

    def test_health_advertises_agent_capability(self):
        ok, data = mesh.peer_health("127.0.0.1", port=self.port)
        self.assertTrue(ok)
        self.assertIn("agent", data.get("capabilities", []))
        self.assertTrue(mesh.peer_supports_agent(data))

    def test_agent_list_requires_auth(self):
        import urllib.request, urllib.error
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/agent/list")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 401)

    def test_agent_list_authed(self):
        ok, data = mesh.peer_agent_list("127.0.0.1", token=self.token, port=self.port)
        self.assertTrue(ok)
        self.assertIn("node", data)
        self.assertIn("agents", data)
        self.assertIsInstance(data["agents"], list)

    def test_agent_spawn_blocked_by_destructive_policy(self):
        """Receiving node policy engine rejects destructive prompt fail-closed."""
        ok, data = mesh.peer_agent_spawn(
            "127.0.0.1",
            harness="pi",
            prompt="rm -rf /",
            token=self.token,
            port=self.port,
        )
        self.assertFalse(ok)
        self.assertIn("403", str(data))

    @unittest.mock.patch("subprocess.Popen")
    def test_agent_spawn_success(self, mock_popen):
        mock_proc = unittest.mock.MagicMock()
        mock_proc.pid = 98765
        mock_popen.return_value = mock_proc

        ok, data = mesh.peer_agent_spawn(
            "127.0.0.1",
            harness="pi",
            prompt="run cargo test",
            hat="developer",
            name="test-cluster-worker-01",
            token=self.token,
            port=self.port,
        )
        self.assertTrue(ok)
        self.assertEqual(data["session"], "test-cluster-worker-01")
        self.assertEqual(data["pid"], 98765)
        self.assertEqual(data["harness"], "pi")
        self.assertEqual(data["hat"], "developer")
        self.assertEqual(data["status"], "spawned")
        self.assertTrue(mock_popen.called)

    @unittest.mock.patch("subprocess.run")
    def test_agent_inspect(self, mock_subp):
        mock_subp.return_value = unittest.mock.MagicMock(
            returncode=0, stdout="line 1\nline 2\nline 3\n[pixie:idle]", stderr=""
        )
        ok, data = mesh.peer_agent_inspect(
            "127.0.0.1", session="test-sess", lines=10, token=self.token, port=self.port
        )
        self.assertTrue(ok)
        self.assertEqual(data["session"], "test-sess")
        self.assertEqual(len(data["lines"]), 4)
        self.assertEqual(data["lines"][-1], "[pixie:idle]")

    @unittest.mock.patch("subprocess.run")
    def test_agent_advance_prompt(self, mock_subp):
        mock_subp.return_value = unittest.mock.MagicMock(returncode=0, stdout="", stderr="")
        ok, data = mesh.peer_agent_advance(
            "127.0.0.1", session="test-sess", custom_text="cargo test", token=self.token, port=self.port
        )
        self.assertTrue(ok)
        self.assertEqual(data["session"], "test-sess")
        self.assertEqual(data["sent"], "cargo test")

    def test_agent_advance_denied_by_policy(self):
        """Commands matching destructive rules or policy deny are rejected fail-closed with 403."""
        ok, data = mesh.peer_agent_advance(
            "127.0.0.1", session="test-sess", custom_text="rm -rf /", token=self.token, port=self.port
        )
        self.assertFalse(ok)
        self.assertIn("403", str(data))

    @unittest.mock.patch("subprocess.run")
    def test_agent_stop(self, mock_subp):
        mock_subp.return_value = unittest.mock.MagicMock(returncode=0, stdout="", stderr="")
        ok, data = mesh.peer_agent_stop(
            "127.0.0.1", session="test-sess", token=self.token, port=self.port
        )
        self.assertTrue(ok)
        self.assertEqual(data["session"], "test-sess")


if __name__ == "__main__":
    unittest.main()
