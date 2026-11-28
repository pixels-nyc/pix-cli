#!/usr/bin/env python3
"""Unit tests for the drive network-drive / P2P share / cloud engine.

Hermetic: state files are redirected into a tmp dir, every subprocess
spawn is mocked, and no live HOME paths are touched.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import drive


def _ok(stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)


def _fail(msg: str = "boom") -> SimpleNamespace:
    return SimpleNamespace(returncode=1, stdout="", stderr=msg)


class DriveCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="drive-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        drive.tailscale_status.cache_clear()
        drive.rclone_remotes.cache_clear()
        drive.CONFIG_DIR = self.root / "config"
        drive.SHARES_FILE = drive.CONFIG_DIR / "drive_shares.json"
        drive.MOUNTS_FILE = drive.CONFIG_DIR / "drive_mounts.json"
        drive.LOG_DIR = self.root / "logs"

    def tearDown(self):
        drive.tailscale_status.cache_clear()
        drive.rclone_remotes.cache_clear()

    # -- names & specs ----------------------------------------------------

    def test_validate_name_ok(self):
        self.assertEqual(drive.validate_name("demo-1.2_x"), "demo-1.2_x")

    def test_validate_name_rejects(self):
        for bad in ["", "a/b", "a b", "../x", "x" * 65, "-lead",
                    ".lead", "_lead"]:
            with self.assertRaises(ValueError, msg=bad):
                drive.validate_name(bad)

    def test_parse_drive_spec(self):
        self.assertEqual(drive.parse_drive_spec("bl:~/Media"),
                         ("bl", "~/Media"))
        self.assertEqual(drive.parse_drive_spec("zb:/srv"), ("zb", "/srv"))
        with self.assertRaises(ValueError):
            drive.parse_drive_spec("nosuchspec")
        with self.assertRaises(ValueError):
            drive.parse_drive_spec(":empty-host")

    def test_split_send_args(self):
        f1 = self.root / "a.zip"
        f2 = self.root / "b.zip"
        f1.write_text("a")
        f2.write_text("b")
        files, hosts = drive.split_send_args([str(f1), str(f2), "node-a", "zb"])
        self.assertEqual(files, [str(f1), str(f2)])
        self.assertEqual(hosts, ["node-a", "zb"])
        files, hosts = drive.split_send_args(["/nonexistent", "node-a"])
        self.assertEqual(files, [])
        self.assertEqual(hosts, ["/nonexistent", "node-a"])

    # -- tailscale parsing ------------------------------------------------

    def test_resolve_peer_exact_and_prefix(self):
        peers = [
            {"name": "node-a", "dns": "bl.ts.net", "ip": "100.0.0.2",
             "online": True, "os": "linux"},
            {"name": "zb", "dns": "zb.ts.net", "ip": "100.0.0.3",
             "online": False, "os": "linux"},
        ]
        with patch.object(drive, "tailscale_peers", return_value=peers):
            self.assertEqual(drive.resolve_peer("node-a")["ip"], "100.0.0.2")
            self.assertEqual(drive.resolve_peer("zb.ts.net")["name"], "zb")
            self.assertEqual(drive.resolve_peer("100.0.0.2")["name"], "node-a")
            self.assertEqual(drive.resolve_peer("z")["name"], "zb")
            self.assertIsNone(drive.resolve_peer("nosuch"))
            self.assertIsNone(drive.resolve_peer(""))

    def test_tailscale_peers_offline_filter(self):
        status = {
            "Peer": {
                "a": {"HostName": "node-a", "DNSName": "bl.ts.net.",
                      "TailscaleIPs": ["100.0.0.2"], "Online": True,
                      "OS": "linux"},
                "b": {"HostName": "zb", "DNSName": "zb.ts.net.",
                      "TailscaleIPs": ["100.0.0.3"], "Online": False,
                      "OS": "linux"},
            }
        }
        with patch.object(drive, "tailscale_status", return_value=status):
            all_peers = drive.tailscale_peers()
            self.assertEqual(len(all_peers), 2)
            online = drive.tailscale_peers(online_only=True)
            self.assertEqual([p["name"] for p in online], ["node-a"])

    def test_serve_handlers_merge(self):
        payload = {"Web": {"h:443": {"Handlers": {
            "/": {"Proxy": "http://127.0.0.1:8088"},
            "/demo": {"Proxy": "http://127.0.0.1:8180"}}}}}
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "run",
                             return_value=_ok(json.dumps(payload))):
            handlers = drive.serve_handlers()
        self.assertIn("/", handlers)
        self.assertIn("/demo", handlers)

    # -- share / shares / unshare -----------------------------------------

    def _share_args(self, path, **kw):
        base = {"path": str(path), "name": "", "funnel": False,
                "public": False, "wan": False, "tailnet": False,
                "port": 0, "code": "", "yes": False, "json": True}
        base.update(kw)
        return SimpleNamespace(**base)

    def test_share_missing_path(self):
        with patch("sys.stdout", io.StringIO()):
            rc = drive.do_share(self._share_args("/nonexistent"))
        self.assertEqual(rc, 1)

    def test_share_and_unshare_roundtrip(self):
        target = self.root / "build"
        target.mkdir()
        (target / "f.txt").write_text("x")
        log_path = self.root / "share-build.log"
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "tailscale_status",
                             return_value={"BackendState": "Running"}), \
                patch.object(drive, "serve_handlers", return_value={}), \
                patch.object(drive, "pick_share_port", return_value=8180), \
                patch.object(drive, "start_share_server",
                             return_value=(4242, log_path)), \
                patch.object(drive, "run", return_value=_ok("bg")), \
                patch.object(drive, "self_dns_name",
                             return_value="tp.ts.net"):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_share(self._share_args(target))
        self.assertEqual(rc, 0)
        rec = json.loads(buf.getvalue())
        self.assertEqual(rec["status"], "shared")
        self.assertEqual(rec["url"], "https://tp.ts.net/build")
        self.assertEqual(rec["port"], 8180)
        saved = json.loads(drive.SHARES_FILE.read_text())
        self.assertIn("build", saved)

        with patch.object(drive, "serve_handlers",
                          return_value={"/build": {}}), \
                patch.object(drive, "funnel_handlers", return_value={}), \
                patch.object(drive, "pid_alive", return_value=True):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_shares(SimpleNamespace(json=True))
        self.assertEqual(rc, 0)
        rows = json.loads(buf.getvalue())["shares"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["server_alive"])
        self.assertTrue(rows[0]["path_live"])

        with patch.object(drive, "pid_alive", return_value=True), \
                patch.object(drive, "stop_pid", return_value=True) as sp, \
                patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "run", return_value=_ok("")) as rn:
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_unshare(
                    SimpleNamespace(name="build", json=True))
        self.assertEqual(rc, 0)
        sp.assert_called_once_with(4242)
        off_cmd = rn.call_args[0][0]
        self.assertEqual(off_cmd[:2], ["tailscale", "serve"])
        self.assertIn("off", off_cmd)
        self.assertIn("/build", off_cmd)
        self.assertNotIn("reset", off_cmd)
        saved = json.loads(drive.SHARES_FILE.read_text())
        self.assertNotIn("build", saved)

    def test_share_rejects_collision(self):
        target = self.root / "d"
        target.mkdir()
        drive.save_shares({"d": {"name": "d"}})
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "tailscale_status",
                             return_value={"BackendState": "Running"}), \
                patch("sys.stdout", io.StringIO()):
            rc = drive.do_share(self._share_args(target))
        self.assertEqual(rc, 1)

    def test_share_wan_no_transport(self):
        target = self.root / "w"
        target.mkdir()
        with patch.object(drive, "have_binary", return_value=False), \
                patch.object(drive, "rclone_remotes", return_value=[]), \
                patch("sys.stdout", io.StringIO()):
            rc = drive.do_share(self._share_args(target, wan=True))
        self.assertEqual(rc, 1)

    # -- send / inbox -----------------------------------------------------

    def test_send_missing_file(self):
        args = SimpleNamespace(files=["/nonexistent", "node-a"], hosts=[],
                               via="", to="", code="", json=True)
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = drive.do_send(args)
        self.assertEqual(rc, 1)

    def test_send_unknown_peer(self):
        f = self.root / "x.zip"
        f.write_text("x")
        args = SimpleNamespace(files=[str(f), "nosuch"], hosts=[],
                               via="", to="", code="", json=True)
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "resolve_peer", return_value=None):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_send(args)
        self.assertEqual(rc, 1)
        res = json.loads(buf.getvalue())["results"][0]
        self.assertFalse(res["ok"])
        self.assertIn("unknown tailnet peer", res["detail"])

    def test_send_taildrop_ok(self):
        f = self.root / "y.zip"
        f.write_text("y")
        args = SimpleNamespace(files=[str(f), "node-a"], hosts=[],
                               via="", to="", code="", json=True)
        peer = {"name": "node-a", "online": True}
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "resolve_peer", return_value=peer), \
                patch.object(drive, "send_via_taildrop",
                             return_value=(True, "")):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_send(args)
        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue())["results"][0]
        self.assertTrue(res["ok"])
        self.assertEqual(res["via"], "taildrop")

    def test_send_scp_forced(self):
        f = self.root / "z.zip"
        f.write_text("z")
        args = SimpleNamespace(files=[str(f), "node-a"], hosts=[],
                               via="scp", to="/tmp", code="", json=True)
        peer = {"name": "node-a", "online": True}
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "resolve_peer", return_value=peer), \
                patch.object(drive, "run", return_value=_ok("")) as rn:
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_send(args)
        self.assertEqual(rc, 0)
        scp_cmd = rn.call_args[0][0]
        self.assertEqual(scp_cmd[0], "scp")
        self.assertEqual(scp_cmd[-1], "node-a:/tmp")
        res = json.loads(buf.getvalue())["results"][0]
        self.assertEqual(res["via"], "scp")

    def test_inbox_no_tailscale(self):
        with patch.object(drive, "have_binary", return_value=False), \
                patch("sys.stdout", io.StringIO()):
            rc = drive.do_inbox(SimpleNamespace(dir="", conflict="skip",
                                                wait=False, json=True))
        self.assertEqual(rc, 1)

    def test_inbox_collects(self):
        dest = self.root / "inbox"
        args = SimpleNamespace(dir=str(dest), conflict="rename",
                               wait=False, json=True)
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "run",
                             return_value=_ok("moved 1 file")) as rn:
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_inbox(args)
        self.assertEqual(rc, 0)
        cmd = rn.call_args[0][0]
        self.assertEqual(cmd[:3], ["tailscale", "file", "get"])
        self.assertIn("--conflict=rename", cmd)
        self.assertEqual(json.loads(buf.getvalue())["dir"], str(dest))

    # -- mount / mounts / umount ------------------------------------------

    def test_mount_bad_spec_and_missing_sshfs(self):
        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(
                drive.do_mount(SimpleNamespace(
                    spec="nospec", mountpoint="/tmp/x", persist=False,
                    allow_other=False, json=True)), 1)
        with patch.object(drive, "have_binary", return_value=False), \
                patch("sys.stdout", io.StringIO()):
            self.assertEqual(
                drive.do_mount(SimpleNamespace(
                    spec="bl:/srv", mountpoint=str(self.root / "m"),
                    persist=False, allow_other=False, json=True)), 1)

    def test_mount_and_umount_roundtrip(self):
        mnt = self.root / "mnt"
        args = SimpleNamespace(spec="bl:~/Media", mountpoint=str(mnt),
                               persist=False, allow_other=False,
                               json=True)
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "is_mounted",
                             side_effect=[False, True]), \
                patch.object(drive, "run", return_value=_ok("")) as rn:
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_mount(args)
        self.assertEqual(rc, 0)
        sshfs_cmd = rn.call_args[0][0]
        self.assertEqual(sshfs_cmd[0], "sshfs")
        self.assertEqual(sshfs_cmd[1], "bl:~/Media")
        rec = json.loads(buf.getvalue())
        self.assertEqual(rec["status"], "mounted")
        saved = json.loads(drive.MOUNTS_FILE.read_text())
        self.assertEqual(len(saved), 1)

        with patch.object(drive, "is_mounted", return_value=False):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_umount(SimpleNamespace(
                    mountpoint=str(mnt), remove=True, json=True))
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["forgotten"])
        saved = json.loads(drive.MOUNTS_FILE.read_text())
        self.assertEqual(saved, {})

    def test_mount_unit_name_and_body(self):
        unit = drive.mount_unit_name(Path("/home/u/mnt/bl media"))
        self.assertTrue(unit.startswith("drive-mnt-"))
        self.assertNotIn(" ", unit)
        with patch.object(drive, "home", return_value=self.root):
            path = drive.write_mount_unit(unit, "bl", "~/Media",
                                          self.root / "mnt", ro=True)
            body = path.read_text()
        self.assertIn("sshfs bl:~/Media", body)
        self.assertIn(",ro,", body)
        self.assertIn("Restart=on-failure", body)

    def test_seed_and_watch_step_and_umount_watched(self):
        fleet_file = self.root / "fleet-peers.json"
        mnt = self.root / "mnt" / "inspiron"
        fleet_file.write_text(json.dumps({
            "nodes": {
                "tp": {
                    "mount_peers": [{
                        "host": "inspiron",
                        "remote_path": "~",
                        "mountpoint": str(mnt),
                        "ro": True,
                    }]
                }
            }
        }))
        with patch.object(drive, "FLEET_PEERS_FILE", fleet_file):
            seeded = drive.seed_watched_mounts(hostname="tp")
        key = str(mnt.resolve())
        self.assertIn(key, seeded)
        self.assertTrue(seeded[key]["watch"])
        self.assertTrue(seeded[key]["ro"])

        # Reachable + unmounted -> mounts with -o ...,ro
        seen_cmds = []

        def fake_run(cmd, timeout=15.0, **kw):
            seen_cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(drive, "peer_ssh_reachable", return_value=True), \
                patch.object(drive, "is_mounted", side_effect=[False, True]), \
                patch.object(drive, "run", side_effect=fake_run):
            res = drive.watch_step(seeded)
        self.assertEqual(res[0]["action"], "mounted")
        self.assertIn("ro", seen_cmds[0][-1])

        # Offline + mounted -> unmounts
        with patch.object(drive, "peer_ssh_reachable", return_value=False), \
                patch.object(drive, "is_mounted", side_effect=[True, True, False]), \
                patch.object(drive, "run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")):
            res = drive.watch_step(seeded)
        self.assertEqual(res[0]["action"], "unmounted")

        # umount --watched
        with patch.object(drive, "unmount_path", return_value=(True, "")) as um:
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_umount(SimpleNamespace(
                    mountpoint="", watched=True, remove=False, json=True))
        self.assertEqual(rc, 0)
        um.assert_called_once()
        self.assertTrue(json.loads(buf.getvalue())["results"][0]["unmounted"])

        # emit_notify=True triggers _notify on mount/unmount transitions
        with patch.object(drive, "peer_ssh_reachable", return_value=True), \
                patch.object(drive, "is_mounted", side_effect=[False, True]), \
                patch.object(drive, "run", side_effect=fake_run), \
                patch.object(drive, "_notify") as n_mock:
            drive.watch_step(seeded, emit_notify=True)
        n_mock.assert_called_once()
        self.assertEqual(n_mock.call_args[0][0], "Peer connected")

    def test_drive_tui_collect_snapshot(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "drive_tui", Path(__file__).resolve().parent / "tui.py"
        )
        drive_tui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drive_tui)
        with patch.object(drive, "is_mounted", return_value=True), \
                patch.object(drive, "tailscale_peers", return_value=[{"name": "inspiron", "online": True}]), \
                patch.object(drive, "rclone_remotes", return_value=["gdrive:"]):
            snap = drive_tui.collect_snapshot()
        self.assertIn("mounts", snap)
        self.assertEqual(snap["remotes"], ["gdrive:"])
        self.assertEqual(snap["peers"][0]["name"], "inspiron")

    # -- up / down / remotes ----------------------------------------------

    def test_up_needs_rclone(self):
        with patch.object(drive, "have_binary", return_value=False), \
                patch("sys.stdout", io.StringIO()):
            rc = drive.do_up(SimpleNamespace(source="/tmp/x",
                                             remote="r:/y",
                                             extra="", json=True))
        self.assertEqual(rc, 1)

    def test_up_file_trailing_slash_keeps_basename(self):
        src = self.root / "up.bin"
        src.write_text("data")
        seen = {}

        def fake_rclone(cmd, stream=False):
            seen["cmd"] = cmd
            return 0

        args = SimpleNamespace(source=str(src), remote="r:/pub/",
                               extra="", json=True)
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "rclone_cmd", side_effect=fake_rclone):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_up(args)
        self.assertEqual(rc, 0)
        self.assertEqual(seen["cmd"][0], "copyto")
        self.assertEqual(seen["cmd"][2], "r:/pub/up.bin")
        self.assertEqual(json.loads(buf.getvalue())["status"], "uploaded")

    def test_up_dir_uses_copy(self):
        src = self.root / "updir"
        src.mkdir()
        seen = {}

        def fake_rclone(cmd, stream=False):
            seen["cmd"] = cmd
            return 0

        args = SimpleNamespace(source=str(src), remote="r:/pub",
                               extra="--bwlimit 5M", json=True)
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "rclone_cmd", side_effect=fake_rclone):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_up(args)
        self.assertEqual(rc, 0)
        self.assertEqual(seen["cmd"][0], "copy")
        self.assertIn("--bwlimit", seen["cmd"])

    def test_down_and_remotes(self):
        args = SimpleNamespace(remote="r:/a/b.zip",
                               dest=str(self.root / "b.zip"),
                               extra="", json=True)
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "rclone_cmd", return_value=0) as rc:
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                self.assertEqual(drive.do_down(args), 0)
        self.assertEqual(rc.call_args[0][0][0], "copyto")
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "rclone_remotes",
                             return_value=["r:", "g:"]):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                self.assertEqual(
                    drive.do_remotes(SimpleNamespace(json=True)), 0)
        self.assertEqual(json.loads(buf.getvalue())["remotes"],
                         ["r:", "g:"])

    # -- peers / doctor / parser ------------------------------------------

    def test_peers_json(self):
        peers = [{"name": "node-a", "dns": "bl.ts.net", "ip": "100.0.0.2",
                  "online": True, "os": "linux"}]
        with patch.object(drive, "have_binary", return_value=True), \
                patch.object(drive, "tailscale_peers",
                             return_value=peers), \
                patch.object(drive, "taildrop_targets",
                             return_value=["node-a"]), \
                patch.object(drive, "self_dns_name",
                             return_value="tp.ts.net"):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_peers(SimpleNamespace(online=False,
                                                    json=True))
        self.assertEqual(rc, 0)
        rows = json.loads(buf.getvalue())["peers"]
        self.assertTrue(rows[0]["taildrop"])

    def test_doctor_report_shape(self):
        with patch.object(drive, "tailscale_status",
                          return_value=None), \
                patch.object(drive, "have_binary",
                             side_effect=lambda b: b == "ssh"), \
                patch.object(drive, "rclone_remotes", return_value=[]):
            report = drive.doctor_report()
        for key in ("tailscale", "taildrop", "serve", "ssh", "sshfs",
                    "croc", "rclone", "mounts", "shares"):
            self.assertIn(key, report)
        self.assertFalse(report["tailscale"]["available"])
        self.assertTrue(report["ssh"]["available"])
        self.assertEqual(report["shares"]["active"], 0)

    def test_doctor_install_dry_run(self):
        with patch.object(drive, "have_binary", return_value=False), \
                patch.object(drive, "detect_distro_family",
                             return_value="arch"):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = drive.do_doctor(SimpleNamespace(install=True,
                                                     dry_run=True,
                                                     json=False))
        self.assertEqual(rc, 0)
        self.assertIn("pacman", buf.getvalue())

    def test_parser_scope_exclusive(self):
        parser = drive.build_parser()
        args = parser.parse_args(["share", "/tmp", "--funnel"])
        self.assertTrue(args.funnel)
        with self.assertRaises(SystemExit):
            parser.parse_args(["share", "/tmp", "--funnel", "--wan"])

    def test_dispatch_covers_subcommands(self):
        parser = drive.build_parser()
        actions = parser._subparsers._group_actions[0]
        for choice in actions.choices:
            self.assertIn(choice, drive.DISPATCH, choice)


if __name__ == "__main__":
    unittest.main()
