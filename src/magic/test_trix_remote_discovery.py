"""Tests for dynamic remote host discovery and self-exclusion in trix."""

import os
import socket
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SRC_DIR = str(Path(__file__).resolve().parent.parent)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from magic import teleport, tree_navigator as tn  # noqa: E402


class TestTrixDynamicRemoteDiscovery(unittest.TestCase):
    def test_is_self_node_does_not_hardcode_tp(self):
        self.assertFalse(tn._is_self_node("tp", local_host="other-box"))
        self.assertTrue(tn._is_self_node("other-box", local_host="other-box"))
        self.assertTrue(tn._is_self_node("other-box", local_host="other-box.lan"))
        self.assertTrue(tn._is_self_node("localhost", local_host="other-box"))
        self.assertTrue(tn._is_self_node("127.0.0.1", local_host="other-box"))
        self.assertTrue(tn._is_self_node("::1", local_host="other-box"))

    def test_resolve_host_role_uses_metadata(self):
        self.assertEqual(tn._resolve_host_role({"role": "workstation"}), "workstation")
        self.assertEqual(tn._resolve_host_role({"source": "tailscale+pixos_devices"}), "workstation")
        self.assertEqual(tn._resolve_host_role({"source": "tailscale"}), "fleet")

    def test_seed_pending_remotes_includes_tp_on_other_host(self):
        fake_rmod = SimpleNamespace(
            discover_hosts=lambda refresh_cache=False: [
                {"hostname": "tp", "online": True, "is_self": False, "source": "tailscale+pixos_devices"},
                {"hostname": "other-box", "online": True, "is_self": True, "source": "tailscale"},
                {"hostname": "custom-node", "online": True, "is_self": False, "source": "tailscale"},
            ]
        )
        store = tn.FleetTreeState.__new__(tn.FleetTreeState)
        store.lock = __import__("threading").RLock()
        store.remote_nodes = []
        store._phase = {}
        with patch.object(tn, "get_remote_mod", return_value=fake_rmod), \
             patch.object(socket, "gethostname", return_value="other-box"):
            store._seed_pending_remotes()
        ids = {n["id"] for n in store.remote_nodes}
        self.assertIn("tp", ids)
        self.assertIn("custom-node", ids)
        self.assertNotIn("other-box", ids)

    def test_fetch_host_data_accepts_tp_on_other_host(self):
        store = tn.FleetTreeState.__new__(tn.FleetTreeState)
        store.lock = __import__("threading").RLock()
        store.running = True
        store._probe_host_tmux = lambda rmod, host: (True, {"default": []})
        store._get_display_snapshot_cached = lambda host: []
        store._get_net_snapshot_cached = lambda host: {}
        h = {"hostname": "tp", "online": True, "is_self": False, "source": "tailscale+pixos_devices"}
        res = store._fetch_host_data(SimpleNamespace(), h, local_host="other-box", enrich=False)
        self.assertIsNotNone(res)
        self.assertEqual(res["id"], "tp")

    def test_teleport_uses_dynamic_hostname_and_no_hardcoded_fallback(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(socket, "gethostname", return_value="alpha.local"):
            self.assertEqual(teleport.get_current_node_id(), "alpha")

        fake_rmod = SimpleNamespace(discover_hosts=lambda: [])
        with patch.dict(sys.modules, {"remote": SimpleNamespace(remote=fake_rmod), "remote.remote": fake_rmod}), \
             patch("common.mesh_transport.list_fleet_nodes", return_value=[]):
            self.assertEqual(teleport.get_teleport_target_nodes(), [])


if __name__ == "__main__":
    unittest.main()
