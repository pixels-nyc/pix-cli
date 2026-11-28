#!/usr/bin/env python3
"""test_display.py — Unit tests for display head targeting and node proxy."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from display.display import build_parser, main
from display.display_manager import DisplayManager


def _stub_registry():
    stub = Mock()
    stub.get_assigned_displays.return_value = {}
    stub.list_all.return_value = []
    return stub


NIRI_OUTPUTS = {
    "eDP-1": {
        "make": "AUO",
        "model": "panel",
        "modes": [{"width": 1920, "height": 1200, "refresh_rate": 60000}],
        "current_mode": 0,
        "logical": {"x": 0, "y": 0, "width": 1280, "height": 800,
                    "scale": 1.5, "transform": "Normal"},
    }
}


class TestHeadSockets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="display-head-")
        self.env = patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.tmp})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _touch(self, name):
        p = Path(self.tmp) / name
        p.touch()
        return p

    def test_ambient_head_resolves_nothing(self):
        mgr = DisplayManager(overlay_registry=_stub_registry(), head=None)
        self.assertEqual(mgr.resolve_head_sockets(), {})

    def test_host_head_prefers_links(self):
        self._touch("ipc-head0.sock")
        self._touch("wayland-head0")
        mgr = DisplayManager(overlay_registry=_stub_registry(), head=0)
        resolved = mgr.resolve_head_sockets()
        self.assertEqual(resolved["NIRI_SOCKET"], str(Path(self.tmp) / "ipc-head0.sock"))
        self.assertEqual(resolved["WAYLAND_DISPLAY"], "wayland-head0")

    def test_host_head_missing_links(self):
        mgr = DisplayManager(overlay_registry=_stub_registry(), head=0)
        self.assertEqual(mgr.resolve_head_sockets(), {})

    def test_slot_head_links(self):
        self._touch("wayland-nori-1")
        self._touch("ipc-head1.sock")
        mgr = DisplayManager(overlay_registry=_stub_registry(), head=1)
        resolved = mgr.resolve_head_sockets()
        self.assertEqual(resolved["WAYLAND_DISPLAY"], "wayland-nori-1")
        self.assertEqual(resolved["NIRI_SOCKET"], str(Path(self.tmp) / "ipc-head1.sock"))

    def test_slot_head_glob_fallback_newest(self):
        old = self._touch("niri.wayland-nori-3.100.sock")
        new = self._touch("niri.wayland-nori-3.200.sock")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))
        mgr = DisplayManager(overlay_registry=_stub_registry(), head=3)
        resolved = mgr.resolve_head_sockets()
        self.assertEqual(resolved["NIRI_SOCKET"], str(new))
        self.assertNotIn("WAYLAND_DISPLAY", resolved)

    def test_head_env_preserves_ambient(self):
        self._touch("ipc-head0.sock")
        with patch.dict(os.environ, {"KEEP_ME": "yes"}):
            env = DisplayManager(overlay_registry=_stub_registry(), head=0).head_env()
            self.assertEqual(env["KEEP_ME"], "yes")
            self.assertIn("NIRI_SOCKET", env)


class TestHeadScopedOutputs(unittest.TestCase):
    def test_get_outputs_uses_head_env(self):
        res = Mock(returncode=0, stdout=json.dumps(NIRI_OUTPUTS))
        with tempfile.TemporaryDirectory(prefix="display-head-") as tmp:
            Path(tmp, "ipc-head1.sock").touch()
            Path(tmp, "wayland-nori-1").touch()
            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}), \
                 patch("display.display_manager.subprocess.run", return_value=res) as run, \
                 patch.dict("sys.modules", {"stylus.stylus_manager": Mock(),
                                            "touch.touch_manager": Mock()}):
                mgr = DisplayManager(overlay_registry=_stub_registry(), head=1)
                outputs = mgr.get_outputs()
        self.assertEqual(run.call_args.args[0][:4], ["niri", "msg", "-j", "outputs"])
        self.assertEqual(run.call_args.kwargs["env"]["NIRI_SOCKET"], str(Path(tmp) / "ipc-head1.sock"))
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0]["name"], "eDP-1")
        self.assertEqual(outputs[0]["resolution"], "1920x1200")
        self.assertEqual(outputs[0]["refresh"], 60.0)
        self.assertEqual(outputs[0]["scale"], 1.5)

    def test_ambient_head_passes_full_env(self):
        res = Mock(returncode=0, stdout=json.dumps(NIRI_OUTPUTS))
        with patch("display.display_manager.subprocess.run", return_value=res) as run, \
             patch.dict("sys.modules", {"stylus.stylus_manager": Mock(),
                                        "touch.touch_manager": Mock()}):
            DisplayManager(overlay_registry=_stub_registry()).get_outputs()
        self.assertIn("PATH", run.call_args.kwargs["env"])


class TestTargetingParser(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()

    def test_top_level_flags(self):
        args = self.parser.parse_args(["--node", "node-a", "--head", "1", "list"])
        self.assertEqual(args.node, "node-a")
        self.assertEqual(args.head, 1)
        self.assertEqual(args.command, "list")

    def test_subcommand_flags(self):
        args = self.parser.parse_args(["status", "eDP-1", "--head", "0"])
        self.assertEqual(args.head, 0)
        self.assertIsNone(args.node)

    def test_subcommand_overrides_top_level(self):
        args = self.parser.parse_args(["--head", "0", "list", "--head", "2"])
        self.assertEqual(args.head, 2)

    def test_defaults_none(self):
        args = self.parser.parse_args(["list"])
        self.assertIsNone(args.head)
        self.assertIsNone(args.node)

    def test_every_subcommand_accepts_targeting(self):
        for cmd in ("list", "status", "virtual", "mirror", "menu", "exclusivity",
                    "overlay", "move", "runvars", "hotplug", "broker", "orientation",
                    "keyboard", "tablet", "stylus", "touch", "doctor"):
            argv = [cmd, "--head", "1", "--node", "node-a"]
            if cmd == "status":
                argv.insert(1, "eDP-1")
            if cmd == "move":
                argv[1:1] = ["dock", "eDP-1"]
            args = self.parser.parse_args(argv)
            self.assertEqual(args.head, 1, cmd)
            self.assertEqual(args.node, "node-a", cmd)


class TestMainNodeProxy(unittest.TestCase):
    def test_remote_node_proxies_without_head_strip(self):
        argv = ["display", "--node", "node-a", "list", "--head", "1", "--json"]
        with patch.object(sys, "argv", argv), \
             patch("display.display.is_self_host", return_value=False), \
             patch("display.display.proxy_to_node", return_value=0) as proxy, \
             patch("display.display.DisplayManager") as mgr_cls:
            self.assertEqual(main(), 0)
            proxy.assert_called_once_with("display", "node-a", ["list", "--head", "1", "--json"])
            mgr_cls.assert_not_called()

    def test_self_node_runs_local(self):
        argv = ["display", "--node", "self", "list"]
        with patch.object(sys, "argv", argv), \
             patch("display.display.is_self_host", return_value=True), \
             patch("display.display.DisplayManager") as mgr_cls:
            mgr_cls.return_value.get_outputs.return_value = []
            self.assertEqual(main(), 0)
            mgr_cls.assert_called_once_with(head=None)

    def test_head_reaches_manager(self):
        argv = ["display", "list", "--head", "2"]
        with patch.object(sys, "argv", argv), \
             patch("display.display.DisplayManager") as mgr_cls:
            mgr_cls.return_value.get_outputs.return_value = []
            self.assertEqual(main(), 0)
            mgr_cls.assert_called_once_with(head=2)

    def test_target_expands_to_proxy(self):
        argv = ["display", "list", "--target", "bl:1"]
        with patch.object(sys, "argv", argv), \
             patch("display.display.is_self_host", return_value=False), \
             patch("display.display.proxy_to_node", return_value=0) as proxy, \
             patch("display.display.DisplayManager") as mgr_cls:
            self.assertEqual(main(), 0)
            proxy.assert_called_once_with("display", "node-a", ["list", "--head", "1"])
            mgr_cls.assert_not_called()

    def test_target_slot_reaches_manager(self):
        argv = ["display", "list", "--target", ":2"]
        with patch.object(sys, "argv", argv), \
             patch("display.display.DisplayManager") as mgr_cls:
            mgr_cls.return_value.get_outputs.return_value = []
            self.assertEqual(main(), 0)
            mgr_cls.assert_called_once_with(head=2)


class TestHealthProbes(unittest.TestCase):
    def test_compositor_build_extracts_hash(self):
        out = "Compositor version: 26.04 (v26.04-199-gf59664a1)\n"
        res = Mock(returncode=0, stdout=out)
        with patch("display.display_manager.subprocess.run",
                   return_value=res):
            mgr = DisplayManager(overlay_registry=_stub_registry())
            self.assertEqual(mgr.compositor_build(0), "gf59664a1")

    def test_compositor_build_unknown_on_failure(self):
        mgr = DisplayManager(overlay_registry=_stub_registry())
        with patch("display.display_manager.subprocess.run",
                   return_value=Mock(returncode=1, stdout="")):
            self.assertEqual(mgr.compositor_build(0), "-")
        with patch("display.display_manager.subprocess.run",
                   side_effect=OSError("gone")):
            self.assertEqual(mgr.compositor_build(0), "-")

    def test_discover_heads(self):
        with tempfile.TemporaryDirectory(prefix="display-heads-") as tmp:
            Path(tmp, "niri.wayland-1.1.sock").touch()
            Path(tmp, "wayland-nori-1").touch()
            Path(tmp, "wayland-nori-2").touch()
            Path(tmp, "wayland-nori-x").touch()  # non-numeric: ignored
            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}):
                mgr = DisplayManager(overlay_registry=_stub_registry())
                self.assertEqual(mgr.discover_heads(), [0, 1, 2])

    def test_event_stream_subscribers_counts(self):
        procs = {1: "niri msg event-stream", 2: "niri msg -j windows",
                 3: "~/.local/bin/niri.real msg -j event-stream"}
        with patch.object(DisplayManager, "_proc_cmdlines",
                          return_value=procs):
            mgr = DisplayManager(overlay_registry=_stub_registry())
            self.assertEqual(mgr.event_stream_subscribers(), 2)

    def test_orphaned_helpers(self):
        procs = {100: "/usr/bin/waybar -c cfg",
                 101: "python3 ~/.local/bin/waybar-active-workspace-icons.py",
                 102: "python3 ~/.local/bin/waybar-active-workspace-icons.py"}
        stats = {101: "101 (python3) S 100 0 0 0 0",
                 102: "102 (python3) S 878 0 0 0 0"}

        def fake_open(path, *a, **k):
            from io import StringIO
            pid = int(str(path).split("/")[2])
            return StringIO(stats[pid])

        with patch.object(DisplayManager, "_proc_cmdlines",
                          return_value=procs), \
             patch("builtins.open", side_effect=fake_open):
            mgr = DisplayManager(overlay_registry=_stub_registry())
            self.assertEqual(mgr.orphaned_waybar_helpers(), [102])

    def test_subsystem_health_skew(self):
        mgr = DisplayManager(overlay_registry=_stub_registry())
        with patch.object(mgr, "discover_heads", return_value=[0, 1]), \
             patch.object(mgr, "compositor_build",
                          side_effect=lambda h: "gold" if h == 0 else "gnew"), \
             patch.object(mgr, "event_stream_subscribers", return_value=3), \
             patch.object(mgr, "orphaned_waybar_helpers", return_value=[]), \
             patch.object(mgr, "deck_unit_states", return_value={1: "active"}):
            h = mgr.subsystem_health()
        self.assertTrue(h["build_skew"])
        self.assertEqual(h["builds"], {0: "gold", 1: "gnew"})
        self.assertEqual(h["orphaned_helpers"], [])


if __name__ == "__main__":
    unittest.main()
