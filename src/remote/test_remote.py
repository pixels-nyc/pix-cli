#!/usr/bin/env python3
"""test_remote.py — Unit and integration tests for remote standalone CLI and TUI."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# Ensure remote is on sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import remote

# Vendored stub: upstream test imported runtime/atop/zaxis_manager (monorepo-only).
# It is only used as a patch target for heads tests; provide a local stub.
import sys as _sys, types as _types
_zaxis_stub = _types.ModuleType("zaxis_manager")
def _remote_head_usage(*a, **k):
    return {"ok": False, "error": "stub: zaxis_manager not shipped in open-core export"}
_zaxis_stub.remote_head_usage = _remote_head_usage
_sys.modules.setdefault("zaxis_manager", _zaxis_stub)
import zaxis_manager  # noqa: E402,F401  (patch target for heads tests; local stub)


class TestRemoteHostDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="remote-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_resolve_host_exact_and_prefix(self):
        mock_hosts = [
            {"hostname": "bl", "dns_name": "bl.tailnet.ts.net", "tailscale_ips": ["100.64.0.1"]},
            {"hostname": "inspiron", "dns_name": "inspiron.ts.net", "tailscale_ips": ["100.64.0.2"]},
            {"hostname": "tp", "dns_name": "tp.ts.net", "tailscale_ips": ["100.64.0.3"]},
        ]
        self.assertEqual(remote.resolve_host("bl", mock_hosts), "bl")
        self.assertEqual(remote.resolve_host("inspiron", mock_hosts), "inspiron")
        self.assertEqual(remote.resolve_host("insp", mock_hosts), "inspiron")
        self.assertEqual(remote.resolve_host("100.64.0.1", mock_hosts), "bl")
        self.assertEqual(remote.resolve_host("custom-host", mock_hosts), "custom-host")

    def test_parse_ssh_config(self):
        cfg_content = """
Host inspiron 100.64.0.2
    HostName 100.64.0.2
    User super
    IdentityFile ~/.ssh/id_ed25519

Host bl
    HostName 100.64.0.1
    User super
"""
        cfg_file = Path(self.tmp_dir) / "config"
        cfg_file.write_text(cfg_content, encoding="utf-8")

        with patch("remote.HOME", Path(self.tmp_dir)):
            ssh_dir = Path(self.tmp_dir) / ".ssh"
            ssh_dir.mkdir(parents=True, exist_ok=True)
            (ssh_dir / "config").write_text(cfg_content, encoding="utf-8")

            parsed = remote.parse_ssh_config()
            names = [h["hostname"] for h in parsed]
            self.assertIn("inspiron", names)
            self.assertIn("bl", names)

    def test_tailscale_directness_uses_curaddr_not_relay(self):
        """planning/54 V1: Relay names the fallback region even for direct peers."""
        payload = json.dumps({
            "Self": {"HostName": "tp", "Online": True},
            "Peer": {
                "a": {"HostName": "bl", "Online": True, "Relay": "nyc",
                      "CurAddr": "192.168.40.50:41641"},
                "b": {"HostName": "gcp", "Online": True, "Relay": "nyc",
                      "CurAddr": ""},
            },
        })
        proc = MagicMock(returncode=0, stdout=payload, stderr="")
        with patch("shutil.which", return_value="/usr/bin/tailscale"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run", return_value=proc):
            res = remote.query_tailscale_status()
        by_name = {h["hostname"]: h for h in res}
        self.assertTrue(by_name["bl"]["direct"])
        self.assertFalse(by_name["gcp"]["direct"])
        self.assertEqual(by_name["bl"]["relay"], "nyc")

    def _discover_with_devices(self, ts_hosts, devices):
        pixos_dir = Path(self.tmp_dir) / ".pixos"
        pixos_dir.mkdir(parents=True, exist_ok=True)
        (pixos_dir / "devices.json").write_text(
            json.dumps({"version": 1, "devices": devices}), encoding="utf-8")
        with patch("remote.query_tailscale_status", return_value=ts_hosts), \
             patch("remote.query_netbird_status", return_value=[]), \
             patch("remote.query_wireguard_peers", return_value=[]), \
             patch("remote.parse_ssh_config", return_value=[]), \
             patch("pathlib.Path.home", return_value=Path(self.tmp_dir)):
            return remote.discover_hosts(refresh_cache=False)

    def test_devices_overlay_preserves_tailscale_liveness(self):
        hosts = self._discover_with_devices(
            [{"hostname": "bl", "dns_name": "bl.ts.net",
              "tailscale_ips": ["100.64.0.1"], "os": "linux",
              "online": True, "is_self": False, "source": "tailscale",
              "direct": True, "relay": None}],
            {"bl": {"alias": "bl", "address": "100.64.0.1",
                    "user": "super", "role": "workstation",
                    "tags": ["fleet", "zaxis"]}})
        bl = next(h for h in hosts if h["hostname"] == "bl")
        self.assertTrue(bl["online"])
        self.assertTrue(bl["direct"])
        self.assertTrue(bl["ssh_configured"])
        self.assertEqual(bl["role"], "workstation")
        self.assertEqual(bl["tags"], ["fleet", "zaxis"])
        self.assertIn("pixos_devices", bl["source"])
        self.assertIn("tailscale", bl["source"])

    def test_devices_overlay_registers_unknown_node(self):
        hosts = self._discover_with_devices(
            [], {"zb": {"alias": "zb", "address": "100.93.224.14",
                        "user": "super", "role": "workstation",
                        "tags": ["fleet"]}})
        zb = next(h for h in hosts if h["hostname"] == "zb")
        self.assertFalse(zb["online"])
        self.assertEqual(zb["tailscale_ips"], ["100.93.224.14"])
        # Without hardcoded fallback seeds, devices.json registers zb directly.
        self.assertEqual(zb["source"], "pixos_devices")
        self.assertEqual(zb["role"], "workstation")

    def test_overlay_tags_tailscale_and_lan(self):
        hosts = self._discover_with_devices(
            [{"hostname": "bl", "dns_name": "bl.ts.net",
              "tailscale_ips": ["100.64.0.1"], "os": "linux",
              "online": True, "is_self": False, "source": "tailscale",
              "direct": True, "relay": None,
              "overlays": ["tailscale"]}],
            {"bl": {"alias": "bl", "address": "100.64.0.1",
                    "user": "super", "role": "workstation",
                    "tags": ["fleet"]}})
        bl = next(h for h in hosts if h["hostname"] == "bl")
        self.assertIn("tailscale", bl.get("overlays", []))

    def test_overlay_tags_ssh_config_as_lan(self):
        with patch("remote.query_tailscale_status", return_value=[]), \
             patch("remote.query_netbird_status", return_value=[]), \
             patch("remote.query_wireguard_peers", return_value=[]), \
             patch("remote.parse_ssh_config", return_value=[
                 {"hostname": "lab", "target_ip_or_host": "192.168.1.50",
                  "user": "super"}]), \
             patch("pathlib.Path.home", return_value=Path(self.tmp_dir)):
            hosts = remote.discover_hosts(refresh_cache=False)
        lab = next(h for h in hosts if h["hostname"] == "lab")
        self.assertIn("lan", lab.get("overlays", []))

    def test_overlay_tags_netbird_and_wireguard(self):
        nb = [{"hostname": "peer1", "netbird_ip": "100.99.0.2",
               "os": "linux", "online": True, "is_self": False,
               "source": "netbird", "overlays": ["netbird"],
               "direct": True}]
        with patch("remote.query_tailscale_status", return_value=[]), \
             patch("remote.query_netbird_status", return_value=nb), \
             patch("remote.query_wireguard_peers", return_value=[]), \
             patch("remote.parse_ssh_config", return_value=[]), \
             patch("pathlib.Path.home", return_value=Path(self.tmp_dir)):
            hosts = remote.discover_hosts(refresh_cache=False)
        p1 = next(h for h in hosts if h["hostname"] == "peer1")
        self.assertIn("netbird", p1.get("overlays", []))

    def test_overlay_absent_clis_degrade_cleanly(self):
        self.assertEqual(remote.query_netbird_status(), [])
        with patch("shutil.which", return_value=None), \
             patch("os.path.exists", return_value=False):
            self.assertEqual(remote.query_netbird_status(), [])
            self.assertEqual(remote.query_wireguard_peers(), [])


    def test_wireguard_ipv6_endpoints_match_known_hosts(self):
        dump = ("iface1\tABC=\t0\t(none)\t0\t0\t0\t0\n"
                "iface1\tPUBKEY=\t1699999999\t[2001:db8::1]:51820\t10.0.0.2/32\t0\t0\t0\t0\n")
        proc = MagicMock(returncode=0, stdout=dump, stderr="")
        with patch("shutil.which", return_value="/usr/bin/wg"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run", return_value=proc):
            recs = remote.query_wireguard_peers()
        self.assertEqual(len(recs), 1)
        eps = recs[0].get("wg_endpoints", [])
        self.assertTrue(any(e.startswith("[2001:db8::1]") for e in eps))
        # rsplit keeps the full v6 address for known_ips matching
        self.assertEqual(eps[0].rsplit(":", 1)[0].strip("[]"), "2001:db8::1")
        self.assertNotEqual(eps[0].split(":")[0].strip("[]"), "2001:db8::1")

    def test_netbird_fqdn_merges_by_short_hostname(self):
        nb = [{"hostname": "", "dnsName": "peer1.netbird.cloud",
               "ip": "100.99.0.2", "os": "linux", "online": True,
               "source": "netbird", "direct": True}]
        with patch("remote.query_tailscale_status", return_value=[
                {"hostname": "peer1", "tailscale_ips": [],
                 "os": "linux", "online": True, "is_self": False,
                 "source": "tailscale", "direct": True,
                 "overlays": ["tailscale"]}] ), \
             patch("remote.query_netbird_status", return_value=[
                 dict(nb[0], hostname="peer1") ]), \
             patch("remote.query_wireguard_peers", return_value=[]), \
             patch("remote.parse_ssh_config", return_value=[]), \
             patch("pathlib.Path.home", return_value=Path(self.tmp_dir)):
            hosts = remote.discover_hosts(refresh_cache=False)
        p1 = next(h for h in hosts if h["hostname"] == "peer1")
        self.assertIn("netbird", p1.get("overlays", []))
        self.assertIn("tailscale", p1.get("overlays", []))


class TestRemoteCommandBuilders(unittest.TestCase):
    def test_build_ssh_args(self):
        # Non-PTY batch mode
        args = remote.build_ssh_args("inspiron", "echo hello", pty=False)
        self.assertIn("ssh", args)
        self.assertIn("-T", args)
        self.assertIn("inspiron", args)
        cmd_str = args[-1]
        self.assertIn("echo hello", cmd_str)
        self.assertIn("export PATH=", cmd_str)

        # Interactive PTY mode
        pty_args = remote.build_ssh_args("bl", pty=True)
        self.assertIn("-t", pty_args)
        self.assertIn("bl", pty_args)

        # Environment variable injection
        env = {"AGENT_ID": "dev-001", "SECRET_KEY": "antigravity 999"}
        env_args = remote.build_ssh_args("inspiron", "python3 script.py", env=env)
        env_cmd = env_args[-1]
        self.assertIn("export AGENT_ID=dev-001;", env_cmd)
        self.assertIn("export SECRET_KEY='antigravity 999';", env_cmd)

    def test_build_tmux_wrapper(self):
        wrapper = remote.build_tmux_wrapper("agent-session", "pix agy work --continue")
        self.assertIn("tmux has-session -t agent-session", wrapper)
        self.assertIn("tmux new-session -d -s agent-session", wrapper)

        # With explicit socket
        wrapper_sock = remote.build_tmux_wrapper("agent-session", "auto sweep", socket="/tmp/agents.sock")
        self.assertIn("-S /tmp/agents.sock", wrapper_sock)

    def test_build_tmux_wrapper_stamps_env(self):
        env = {"OPENROUTER_API_KEY": "sk-test-123", "PIX_RUN_BIN": "opencode"}
        wrapper = remote.build_tmux_wrapper("agent-1", "opencode serve", env=env)
        self.assertIn("-e OPENROUTER_API_KEY=sk-test-123", wrapper)
        self.assertIn("-e PIX_RUN_BIN=opencode", wrapper)
        self.assertIn("new-session", wrapper)
        self.assertIn("new-window", wrapper)

    def test_build_tmux_wrapper_wraps_oversized_command(self):
        big_cmd = "pix run agy -- " + ("A" * 10000)
        wrapper = remote.build_tmux_wrapper("big-remote", big_cmd, env={"FOO": "bar"})
        self.assertIn("base64 -d >", wrapper)
        self.assertIn("launch-big-remote.sh", wrapper)
        self.assertIn("chmod 700", wrapper)
        self.assertNotIn("A" * 100, wrapper)  # raw prompt is base64-encoded, not passed to tmux new-session

    def test_spawn_socket_is_quoted(self):
        evil = "x; touch /tmp/pwned #"
        with patch("subprocess.run") as mrun:
            mrun.return_value = MagicMock(returncode=0, stdout="", stderr="")
            # Unsafe socket names refuse without touching ssh.
            self.assertFalse(remote.spawn_remote_tmux(
                "bl", socket=evil, session="sess", cmd="echo hi"))
            mrun.assert_not_called()
            # Safe names still send, quoted.
            self.assertTrue(remote.spawn_remote_tmux(
                "bl", socket="agents", session="sess", cmd="echo hi"))
        sent = mrun.call_args[0][0][-1]
        self.assertIn("-S '~/.config/tmux/sockets/agents'", sent)

    def test_kill_remote_tmux_quoted_and_best_effort(self):
        # D4 rollback primitive: unsafe sockets refuse; missing
        # sessions count as success (|| true); ssh failures False.
        evil = "x; touch /tmp/pwned #"
        with patch("subprocess.run") as mrun:
            mrun.return_value = MagicMock(returncode=0, stdout="",
                                           stderr="")
            self.assertFalse(remote.kill_remote_tmux(
                "bl", socket=evil, session="sess"))
            mrun.assert_not_called()
            self.assertTrue(remote.kill_remote_tmux(
                "bl", socket="agents", session="sess"))
        sent = mrun.call_args[0][0][-1]
        self.assertIn("kill-session", sent)
        self.assertIn("|| true", sent)
        with patch("subprocess.run",
                   side_effect=OSError("ssh down")):
            self.assertFalse(remote.kill_remote_tmux(
                "bl", session="sess"))

    def test_remote_session_alive_membership(self):
        # D4 staleness probe: True iff the session is listed.
        with patch("remote.list_remote_tmux",
                   return_value=[{"session": "a"},
                                 {"session": "b"}]):
            self.assertTrue(remote.remote_session_alive(
                "bl", session="b"))
            self.assertFalse(remote.remote_session_alive(
                "bl", session="gone"))

    def test_new_window_socket_is_quoted(self):
        evil = "x; touch /tmp/pwned #"
        with patch("subprocess.run") as mrun:
            mrun.return_value = MagicMock(returncode=0, stdout="", stderr="")
            self.assertFalse(remote.new_remote_window(
                "bl", socket=evil, session="sess"))
            mrun.assert_not_called()

    def test_env_keys_are_sanitized(self):
        env = {"EVIL; touch /tmp/pwned #": "x", "GOOD": "y"}
        args = remote.build_ssh_args("bl", "echo hi", env=env)
        cmd_str = args[-1]
        self.assertNotIn("EVIL;", cmd_str)
        self.assertNotIn("/tmp/pwned", cmd_str)
        self.assertIn("export GOOD=y;", cmd_str)

    def test_build_tmux_wrapper_quotes_env_values(self):
        env = {"AGY_TOKEN_JSON": '{"token": "abc 123"}'}
        wrapper = remote.build_tmux_wrapper("agent-1", "agy", env=env)
        self.assertIn("-e 'AGY_TOKEN_JSON={\"token\": \"abc 123\"}'", wrapper)

    def test_build_ssh_args_forces_utf8_locale(self):
        # Non-interactive SSH sessions land with LANG/LC_ALL empty (POSIX),
        # so tmux clears CLIENT_UTF8 and renders every status icon as `_`.
        # Every remote command must carry a UTF-8 locale export.
        args = remote.build_ssh_args("inspiron", "echo hello", pty=False)
        cmd_str = args[-1]
        self.assertIn("UTF-8", cmd_str)
        args = remote.build_ssh_args("bl", "tmux -u attach -t x", pty=True)
        self.assertIn("UTF-8", args[-1])

    def test_attach_remote_tmux_forces_utf8_client(self):
        # tmux decides CLIENT_UTF8 from the client process env (locale) or
        # the -u flag; the attach client must not trust the remote default.
        with patch("os.execvp") as mexec:
            remote.attach_remote_tmux("inspiron", "main")
        argv = mexec.call_args[0][1]
        remote_cmd = argv[-1]
        self.assertIn("tmux", remote_cmd)
        self.assertTrue(" -u " in remote_cmd or remote_cmd.startswith("tmux -u") or
                        "tmux -u" in remote_cmd,
                        f"attach client must pass -u: {remote_cmd}")
        self.assertIn("UTF-8", remote_cmd)


class TestRemoteTmuxParsers(unittest.TestCase):
    @patch("subprocess.run")
    def test_list_remote_tmux(self, mock_run):
        mock_stdout = "agent-1|2|1728000000|1|1728000500\nworker-2|1|1728001000|0|1728001200\n"
        mock_proc = MagicMock()
        mock_proc.stdout = mock_stdout
        mock_proc.returncode = 0
        mock_proc.stderr = ""
        mock_run.return_value = mock_proc

        sessions = remote.list_remote_tmux("inspiron")
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["session"], "agent-1")
        self.assertEqual(sessions[0]["windows"], 2)
        self.assertTrue(sessions[0]["attached"])
        self.assertEqual(sessions[1]["session"], "worker-2")
        self.assertFalse(sessions[1]["attached"])

    @patch("subprocess.run")
    def test_capture_remote_tmux(self, mock_run):
        mock_proc = MagicMock()
        mock_proc.stdout = "Task in progress...\nTurn completed with status OK\n"
        mock_run.return_value = mock_proc

        output = remote.capture_remote_tmux("bl", "agent-1", lines=20)
        self.assertIn("Turn completed with status OK", output)

    @patch("subprocess.run")
    def test_capture_targets_named_socket_path(self, mock_run):
        """Non-default sockets resolve to a real -S path, not bare -S name.

        Regression: capture built `-S lte` (no such path) for sockets
        living under /tmp/tmux-UID/ or ~/.config/tmux/sockets/, so
        previews of non-default-socket panes always missed.
        """
        mock_proc = MagicMock()
        mock_proc.stdout = "pane text\n"
        mock_run.return_value = mock_proc

        remote.capture_remote_tmux("inspiron", "main", lines=5, socket="lte")
        sent = mock_run.call_args[0][0][-1]
        self.assertNotIn("-S lte", sent)
        self.assertIn("lte", sent)

    @patch("subprocess.run")
    def test_capture_targets_exact_pane(self, mock_run):
        """capture accepts a pane target instead of session-only.

        Regression: capture always aimed at the session (first pane),
        so multi-pane windows previewed the wrong pane.
        """
        mock_proc = MagicMock()
        mock_proc.stdout = "pane text\n"
        mock_run.return_value = mock_proc

        remote.capture_remote_tmux("bl", "main", lines=5, target="main:1.1")
        sent = mock_run.call_args[0][0][-1]
        self.assertIn("-t main:1.1", sent)

    @patch("subprocess.run")
    def test_capture_preserves_colors(self, mock_run):
        """capture keeps ANSI colors like the local path (-e flag).

        Regression: remote capture omitted -e, so previews lost all
        styling the local preview kept.
        """
        mock_proc = MagicMock()
        mock_proc.stdout = "pane text\n"
        mock_run.return_value = mock_proc

        remote.capture_remote_tmux("bl", "main", lines=5)
        sent = mock_run.call_args[0][0][-1]
        self.assertIn("capture-pane -e", sent)

    @patch("subprocess.run")
    def test_send_remote_tmux_default_shape(self, mock_run):
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_run.return_value = mock_proc

        self.assertTrue(remote.send_keys_remote_tmux("bl", "s1", ["hi"]))
        sent = mock_run.call_args[0][0][-1]
        self.assertNotIn("-l", sent)
        self.assertNotIn("cancel", sent)

    @patch("subprocess.run")
    def test_send_remote_tmux_literal_cancel(self, mock_run):
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_run.return_value = mock_proc

        self.assertTrue(remote.send_keys_remote_tmux("bl", "s1", ["hi"], literal=True, cancel_mode=True))
        sent = mock_run.call_args[0][0][-1]
        self.assertIn("-l hi", sent)
        self.assertIn("-X cancel", sent)

    @patch("subprocess.run")
    def test_cursor_remote_tmux(self, mock_run):
        mock_proc = MagicMock()
        mock_proc.stdout = "2 5 8\n"
        mock_run.return_value = mock_proc

        self.assertEqual(remote.cursor_remote_tmux("bl", "s1"), "2 5 8")
        sent = mock_run.call_args[0][0][-1]
        self.assertIn("cursor_x", sent)
        self.assertIn("cursor_y", sent)
        self.assertIn("pane_height", sent)


class TestRemotePythonPayloads(unittest.TestCase):
    """Every `python3 -c` body shipped over SSH must be valid python.

    Regression guard: ';'-joined one-liners with compound statements
    (for/if/try/def after ':') are a remote SyntaxError that fails
    silently (empty sweep -> node stuck 'Drifted (0)').
    """

    PAYLOAD_ATTRS = (
        "REMOTE_TMUX_SWEEP_BODY",
        "REMOTE_SUBSTRATE_PROBE_BODY",
        "SYSTEMD_PERSISTENCE_CHECK_BODY",
        "REMOTE_LOCK_PURGE_BODY",
    )

    def test_payload_bodies_compile(self):
        for attr in self.PAYLOAD_ATTRS:
            body = getattr(remote, attr)
            try:
                compile(body, attr, "exec")
            except SyntaxError as e:
                self.fail(f"{attr} does not compile: {e}")

    def test_wrap_python_remote_roundtrip_compiles(self):
        body = getattr(remote, "REMOTE_TMUX_SWEEP_BODY")
        wrapped = remote.wrap_python_remote(body)
        self.assertTrue(wrapped.startswith('python3 -c "'))
        inner = wrapped[len('python3 -c "'):-1].replace('\\"', '"')
        self.assertEqual(inner, body)
        compile(inner, "wrapped-sweep", "exec")

    def test_sweep_parses_sessions_and_clears_backoff(self):
        payload = json.dumps({"default": [
            {"session": "main", "windows": 1, "created": 1,
             "attached": False, "activity": 2, "socket": "default"}]})
        proc = MagicMock(returncode=0, stdout=payload + "\n", stderr="")
        with patch("subprocess.run", return_value=proc):
            res = remote.list_remote_tmux_all_sockets("inspiron")
        self.assertIn("default", res)
        self.assertEqual(res["default"][0]["session"], "main")
        self.assertFalse(remote.is_host_in_backoff("inspiron"))

    def test_sweep_payload_failure_falls_back_without_backoff(self):
        fail = MagicMock(returncode=1, stdout="", stderr="Traceback: boom\n")
        fallback = MagicMock(returncode=0, stdout="main|1|1|0|2\n", stderr="")
        remote.clear_host_failure("inspiron")
        with patch("subprocess.run", side_effect=[fail, fallback]) as mock_run:
            res = remote.list_remote_tmux_all_sockets("inspiron")
        self.assertEqual(mock_run.call_count, 2)
        self.assertIn("default", res)
        self.assertFalse(remote.is_host_in_backoff("inspiron"))

    def test_sweep_transport_failure_backs_off(self):
        proc = MagicMock(returncode=255, stdout="",
                         stderr="ssh: Connection timed out\n")
        remote.clear_host_failure("inspiron")
        with patch("subprocess.run", return_value=proc) as mock_run:
            res = remote.list_remote_tmux_all_sockets("inspiron")
        self.assertEqual(res, {})
        self.assertEqual(mock_run.call_count, 1)
        self.assertTrue(remote.is_host_in_backoff("inspiron"))
        remote.clear_host_failure("inspiron")

    def test_substrate_probe_parses_extended_facts(self):
        facts = {"id": "arch", "name": "Arch Linux", "version": "", "kernel": "linux",
                 "sudo": True, "pkg_mgr": "pacman", "pix_head": "abc1234",
                 "pix_branch": "main", "pix_dirty": 3, "pix_present": True,
                 "trix_link": "~/.local/bin/trix", "container": "none",
                 "cros": False, "init": "systemd", "systemd_user": True,
                 "compositor": ""}
        proc = MagicMock(returncode=0, stdout=json.dumps(facts), stderr="")
        with patch("subprocess.run", return_value=proc):
            res = remote.detect_host_substrate("bl")
        self.assertEqual(res["pix_head"], "abc1234")
        self.assertEqual(res["pix_dirty"], 3)
        self.assertEqual(res["init"], "systemd")

    def test_heal_skips_systemd_when_no_systemd_init(self):
        sub = {"id": "arch", "init": "runit", "systemd_user": False,
               "container": "dockerenv"}
        sock_map = {"default": [{"session": "m"}]}
        with patch.object(remote, "detect_host_substrate", return_value=sub), \
             patch.object(remote, "check_remote_systemd_persistence") as mock_chk, \
             patch.object(remote, "probe_remote_tmux", return_value=(True, sock_map)), \
             patch.object(remote, "normalize_remote_environment", return_value=(True, [])), \
             patch.object(remote, "sync_tmux_ecosystem_to_host", return_value=True), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="0\n", stderr="")):
            ok, logs = remote.self_heal_remote_host("cnt")
        self.assertTrue(ok)
        mock_chk.assert_not_called()
        self.assertTrue(any("Skipped" in ln and "runit" in ln for ln in logs))

    def test_heal_fails_fast_when_transport_unreachable(self):
        """Heal must fail (not report success) when SSH transport is dead.

        Regression: the probe result was ignored and the function fell
        through to `return True`, so trix showed "completed" for a node
        with zero sockets, sessions, runs, or worktrees.
        """
        host = "dead-heal-gate"
        remote.clear_host_failure(host)
        try:
            with patch.object(remote, "ping_host", return_value=(False, None)), \
                 patch("subprocess.run") as mock_run:
                ok, logs = remote.self_heal_remote_host(host)
            self.assertFalse(ok)
            mock_run.assert_not_called()
            self.assertTrue(any("unreachable" in ln.lower() for ln in logs))
            self.assertFalse(any("finished successfully" in ln for ln in logs))
            self.assertTrue(remote.is_host_in_backoff(host))
        finally:
            remote.clear_host_failure(host)

    def test_heal_fails_when_revive_unverified(self):
        """A zero-session node whose spawn leaves zero sessions must fail.

        A spawn exit code is not proof the session exists; the post-revive
        sweep is the evidence. Empty-after-spawn means failure.
        """
        host = "heal-revive-unverified"
        remote.clear_host_failure(host)
        try:
            with patch.object(remote, "ping_host", return_value=(True, 12.0)), \
                 patch.object(remote, "probe_remote_tmux", return_value=(True, {})), \
                 patch.object(remote, "spawn_remote_tmux", return_value=True) as mock_spawn, \
                 patch.object(remote, "normalize_remote_environment", return_value=(True, [])), \
                 patch.object(remote, "sync_tmux_ecosystem_to_host", return_value=True), \
                 patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="0\n", stderr="")):
                ok, logs = remote.self_heal_remote_host(host)
            self.assertFalse(ok)
            mock_spawn.assert_called_once()
            self.assertTrue(any("unverified" in ln.lower() for ln in logs))
        finally:
            remote.clear_host_failure(host)

    def test_heal_success_requires_final_readiness_sweep(self):
        """Full-path success logs trix-ready evidence with live sessions."""
        host = "heal-ready-ok"
        sock_map = {"default": [{"session": "main"}]}
        status = {"linger_enabled": True, "tmux_service_active": True,
                  "status_summary": "Active (Linger ON)"}
        remote.clear_host_failure(host)
        try:
            with patch.object(remote, "ping_host", return_value=(True, 12.0)), \
                 patch.object(remote, "probe_remote_tmux", return_value=(True, sock_map)) as mock_probe, \
                 patch.object(remote, "detect_host_substrate", return_value={"init": "systemd"}), \
                 patch.object(remote, "check_remote_systemd_persistence", return_value=status), \
                 patch.object(remote, "normalize_remote_environment", return_value=(True, [])), \
                 patch.object(remote, "sync_tmux_ecosystem_to_host", return_value=True), \
                 patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="0\n", stderr="")):
                ok, logs = remote.self_heal_remote_host(host)
            self.assertTrue(ok)
            self.assertGreaterEqual(mock_probe.call_count, 2)
            self.assertTrue(any("trix-ready" in ln for ln in logs))
        finally:
            remote.clear_host_failure(host)

    def test_provision_fails_on_dead_transport(self):
        """Systemd provisioning must return False when SSH is down.

        Regression: every step result was ignored and the function always
        returned True, logging phantom "active" lines for dead hosts.
        """
        host = "dead-provision-gate"
        dead = MagicMock(returncode=255, stdout="",
                         stderr="ssh: connect to host x port 22: Connection timed out")
        remote.clear_host_failure(host)
        try:
            with patch("subprocess.run", return_value=dead):
                ok, logs = remote.provision_remote_systemd_persistence(host)
            self.assertFalse(ok)
            self.assertFalse(any("persistence active on" in ln for ln in logs))
            self.assertTrue(remote.is_host_in_backoff(host))
        finally:
            remote.clear_host_failure(host)

    def test_fetch_remote_runs_parses_list(self):
        payload = json.dumps([{"socket": "agy", "session": "w1", "hat": "developer"}])
        proc = MagicMock(returncode=0, stdout=payload, stderr="")
        remote.clear_host_failure("bl")
        with patch("subprocess.run", return_value=proc):
            runs = remote.fetch_remote_runs("bl")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["hat"], "developer")

    def test_fetch_remote_runs_tolerates_failure(self):
        remote.clear_host_failure("bl")
        with patch("subprocess.run", side_effect=Exception("ssh down")):
            self.assertEqual(remote.fetch_remote_runs("bl"), [])
        remote.clear_host_failure("bl")
        proc = MagicMock(returncode=0, stdout="not json", stderr="")
        with patch("subprocess.run", return_value=proc):
            self.assertEqual(remote.fetch_remote_runs("bl"), [])
        self.assertFalse(remote.is_host_in_backoff("bl"), "payload failure must not back off")


class TestProbeRemoteTmux(unittest.TestCase):
    """planning/52 D1: sweeps report a verdict, not just a map.

    The merge must distinguish a *failed* sweep (keep cached sockets)
    from a *successful but empty* sweep (drop them — the host genuinely
    has zero sessions). The map-only API delegates so existing callers
    and tests are untouched.
    """

    def test_probe_ok_with_sessions(self):
        payload = json.dumps({"default": [
            {"session": "main", "windows": 1, "created": 1,
             "attached": False, "activity": 2, "socket": "default"}]})
        proc = MagicMock(returncode=0, stdout=payload + "\n", stderr="")
        remote.clear_host_failure("inspiron")
        try:
            with patch("subprocess.run", return_value=proc):
                ok, res = remote.probe_remote_tmux("inspiron")
            self.assertTrue(ok)
            self.assertEqual(res["default"][0]["session"], "main")
            self.assertFalse(remote.is_host_in_backoff("inspiron"))
        finally:
            remote.clear_host_failure("inspiron")

    def test_sweep_script_collects_window_pane_detail(self):
        """The remote sweep queries per-window/pane detail, not sessions alone.

        Regression: the sweep only ran list-sessions, so trix
        synthesized '<sess>.0' pane ids no tmux target could resolve —
        multi-pane windows were invisible and previews aimed blind.
        """
        body = remote.REMOTE_TMUX_SWEEP_BODY
        self.assertIn("list-panes", body)
        self.assertIn("pane_id", body)
        self.assertIn("window_index", body)

    def test_probe_ok_empty_means_zero_sessions(self):
        proc = MagicMock(returncode=0, stdout="{}\n", stderr="")
        remote.clear_host_failure("inspiron")
        try:
            with patch("subprocess.run", return_value=proc):
                ok, res = remote.probe_remote_tmux("inspiron")
            self.assertTrue(ok)
            self.assertEqual(res, {})
            self.assertFalse(remote.is_host_in_backoff("inspiron"))
        finally:
            remote.clear_host_failure("inspiron")

    def test_probe_transport_failure_not_ok(self):
        proc = MagicMock(returncode=255, stdout="",
                         stderr="ssh: Connection timed out\n")
        remote.clear_host_failure("inspiron")
        try:
            with patch("subprocess.run", return_value=proc) as mock_run:
                ok, res = remote.probe_remote_tmux("inspiron")
            self.assertFalse(ok)
            self.assertEqual(res, {})
            self.assertEqual(mock_run.call_count, 1)
            self.assertTrue(remote.is_host_in_backoff("inspiron"))
        finally:
            remote.clear_host_failure("inspiron")

    def test_probe_backoff_short_circuits_not_ok(self):
        remote.record_host_failure("inspiron")
        try:
            with patch("subprocess.run") as mock_run:
                ok, res = remote.probe_remote_tmux("inspiron")
            self.assertFalse(ok)
            self.assertEqual(res, {})
            mock_run.assert_not_called()
        finally:
            remote.clear_host_failure("inspiron")

    def test_probe_payload_fallback_ok(self):
        fail = MagicMock(returncode=1, stdout="", stderr="Traceback: boom\n")
        fallback = MagicMock(returncode=0, stdout="main|1|1|0|2\n", stderr="")
        remote.clear_host_failure("inspiron")
        try:
            with patch("subprocess.run",
                       side_effect=[fail, fallback]) as mock_run:
                ok, res = remote.probe_remote_tmux("inspiron")
            self.assertTrue(ok)
            self.assertEqual(mock_run.call_count, 2)
            self.assertIn("default", res)
            self.assertFalse(remote.is_host_in_backoff("inspiron"))
        finally:
            remote.clear_host_failure("inspiron")

    def test_list_all_sockets_delegates_to_probe(self):
        payload = json.dumps({"default": [{"session": "main"}]})
        proc = MagicMock(returncode=0, stdout=payload + "\n", stderr="")
        remote.clear_host_failure("inspiron")
        try:
            with patch("subprocess.run", return_value=proc):
                res = remote.list_remote_tmux_all_sockets("inspiron")
            self.assertEqual(res, {"default": [{"session": "main"}]})
        finally:
            remote.clear_host_failure("inspiron")


class TestSweepMultiplexing(unittest.TestCase):
    """planning/52 D5: fleet sweep traffic reuses SSH connections.

    Sweep paths (tmux list/probe, substrate, runs, externals, capture,
    cursor, send-keys) opt into ControlMaster multiplexing so N hosts
    x M polls stop paying a handshake per round-trip. One-shot
    mutations and interactive attach stay unmultiplexed; the default
    argv is byte-identical to before.
    """

    def test_default_argv_has_no_multiplexing(self):
        before = remote.build_ssh_args("inspiron", "echo hello", pty=False)
        self.assertNotIn("ControlMaster=auto", " ".join(before))
        self.assertNotIn("ControlPersist", " ".join(before))
        pty_args = remote.build_ssh_args("bl", pty=True)
        self.assertNotIn("ControlMaster=auto", " ".join(pty_args))

    def test_multiplex_flag_adds_control_options(self):
        args = remote.build_ssh_args("inspiron", "echo hello", pty=False,
                                     multiplex=True)
        flat = " ".join(args)
        self.assertIn("ControlMaster=auto", flat)
        self.assertIn("ControlPersist=60s", flat)
        self.assertIn("ControlPath=", flat)
        self.assertIn("trix-ssh-", flat)
        self.assertIn("-T", args)
        self.assertIn("inspiron", args)
        self.assertIn("echo hello", args[-1])

    def test_sweep_paths_are_multiplexed(self):
        payload = json.dumps({"default": [{"session": "main"}]})
        proc = MagicMock(returncode=0, stdout=payload + "\n", stderr="")
        remote.clear_host_failure("inspiron")
        try:
            with patch("subprocess.run", return_value=proc) as mock_run:
                remote.probe_remote_tmux("inspiron")
            flat = " ".join(mock_run.call_args[0][0])
            self.assertIn("ControlMaster=auto", flat)
        finally:
            remote.clear_host_failure("inspiron")

        facts = {"id": "arch", "name": "Arch", "version": "",
                 "kernel": "linux", "sudo": True, "pkg_mgr": "pacman",
                 "pix_head": "", "pix_branch": "", "pix_dirty": 0,
                 "pix_present": True, "trix_link": "",
                 "container": "none", "cros": False, "init": "systemd",
                 "systemd_user": True, "compositor": ""}
        proc = MagicMock(returncode=0, stdout=json.dumps(facts), stderr="")
        remote.clear_host_failure("bl")
        try:
            with patch("subprocess.run", return_value=proc) as mock_run:
                remote.detect_host_substrate("bl")
            flat = " ".join(mock_run.call_args[0][0])
            self.assertIn("ControlMaster=auto", flat)
        finally:
            remote.clear_host_failure("bl")

        proc = MagicMock(returncode=0, stdout="[]", stderr="")
        remote.clear_host_failure("bl")
        try:
            with patch("subprocess.run", return_value=proc) as mock_run:
                remote.fetch_remote_runs("bl")
            flat = " ".join(mock_run.call_args[0][0])
            self.assertIn("ControlMaster=auto", flat)
        finally:
            remote.clear_host_failure("bl")

    def test_mutations_and_attach_not_multiplexed(self):
        with patch("subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="",
                                          stderr="")) as mock_run:
            remote.stop_remote_tmux("bl", "s1")
        flat = " ".join(mock_run.call_args[0][0])
        self.assertNotIn("ControlMaster=auto", flat)

        with patch("subprocess.run",
                   return_value=MagicMock(returncode=0, stdout="",
                                          stderr="")) as mock_run:
            remote.spawn_remote_tmux("bl", session="s9")
        flat = " ".join(mock_run.call_args[0][0])
        self.assertNotIn("ControlMaster=auto", flat)

        with patch("os.execvp") as mexec:
            remote.attach_remote_tmux("inspiron", "main")
        argv = mexec.call_args[0][1]
        self.assertNotIn("ControlMaster=auto", " ".join(argv))


class TestPipedInputParsing(unittest.TestCase):
    def test_parse_piped_env_key_val(self):
        raw_text = "OPENAI_API_KEY=sk-test-123\nANTHROPIC_API_KEY=ant-test-456\n# comment\nexport FOO=bar\n"
        with patch("sys.stdin", io.StringIO(raw_text)):
            with patch("sys.stdin.isatty", return_value=False):
                env, extra_args = remote.parse_piped_input()
                self.assertEqual(env.get("OPENAI_API_KEY"), "sk-test-123")
                self.assertEqual(env.get("ANTHROPIC_API_KEY"), "ant-test-456")
                self.assertEqual(env.get("FOO"), "bar")
                self.assertEqual(len(extra_args), 0)

    def test_parse_piped_json_auth(self):
        payload = json.dumps({
            "token": "tok_xyz789",
            "AGY_TOKEN_JSON": '{"access_token": "valid"}',
            "env": {"CUSTOM_FLAG": "1"}
        })
        with patch("sys.stdin", io.StringIO(payload)):
            with patch("sys.stdin.isatty", return_value=False):
                env, extra_args = remote.parse_piped_input()
                self.assertEqual(env.get("PIX_TOKEN"), "tok_xyz789")
                self.assertEqual(env.get("AGY_TOKEN_JSON"), '{"access_token": "valid"}')
                self.assertEqual(env.get("CUSTOM_FLAG"), "1")

    def test_parse_piped_args_flags(self):
        raw_flags = "--model flash --task 'Refactor auth module' --stream"
        with patch("sys.stdin", io.StringIO(raw_flags)):
            with patch("sys.stdin.isatty", return_value=False):
                env, extra_args = remote.parse_piped_input()
                self.assertEqual(len(env), 0)
                self.assertEqual(extra_args, ["--model", "flash", "--task", "Refactor auth module", "--stream"])


class TestWaybarIntegration(unittest.TestCase):
    @patch("remote.discover_hosts")
    def test_do_waybar_output(self, mock_discover):
        mock_discover.return_value = [
            {"hostname": "bl", "online": True, "tailscale_ips": ["100.64.0.1"], "is_self": False},
            {"hostname": "inspiron", "online": True, "tailscale_ips": ["100.64.0.2"], "is_self": False},
            {"hostname": "tp", "online": True, "is_self": True},
            {"hostname": "offline-box", "online": False, "tailscale_ips": ["100.99.0.1"], "is_self": False},
        ]

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            remote.do_waybar(SimpleNamespace())

        output = buf.getvalue().strip()
        data = json.loads(output)
        self.assertIn("text", data)
        self.assertIn("tooltip", data)
        self.assertIn("percentage", data)
        self.assertIn("class", data)
        self.assertIn("nodes", data["text"])
        self.assertIn("Remote Agent Network", data["tooltip"])


class TestRemoteQuery(unittest.TestCase):
    @patch("subprocess.run")
    def test_query_remote_runtime(self, mock_run):
        sample_json = json.dumps({
            "system": {"uptime_sec": 3600, "load": [1.0, 0.5, 0.2]},
            "agents": [{"pid": 1234, "user": "super", "command": "agy work"}],
            "tmux": [{"name": "dev-1", "windows": 1, "attached": False}],
            "queried_at": 1728000000
        })
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = f"Connecting...\n{sample_json}\n"
        mock_run.return_value = mock_proc

        data = remote.query_remote_runtime("inspiron", category="all")
        self.assertIn("system", data)
        self.assertIn("agents", data)
        self.assertIn("tmux", data)
        self.assertEqual(data["system"]["uptime_sec"], 3600)
        self.assertEqual(len(data["agents"]), 1)

    @patch("subprocess.run")
    def test_query_remote_runtime_category(self, mock_run):
        sample_json = json.dumps({
            "system": {"uptime_sec": 3600},
            "agents": [],
            "tmux": []
        })
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = f"{sample_json}\n"
        mock_run.return_value = mock_proc

        data = remote.query_remote_runtime("bl", category="system")
        self.assertIn("system", data)
        self.assertNotIn("agents", data)

    @patch("subprocess.run")
    def test_query_auto_category(self, mock_run):
        sample_json = json.dumps({
            "system": {"uptime_sec": 10},
            "auto": {"available": True, "enabled": True,
                     "last_action": "steer: abc",
                     "last_steering_type": "steer_prompt",
                     "tracked_sessions": 2, "last_nudge_ts": 1700000000}
        })
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = f"{sample_json}\n"
        mock_run.return_value = mock_proc

        data = remote.query_remote_runtime("bl", category="auto")
        self.assertIn("auto", data)
        self.assertNotIn("system", data)
        self.assertTrue(data["auto"]["enabled"])
        self.assertEqual(data["auto"]["tracked_sessions"], 2)

    @patch("subprocess.run")
    def test_do_query_renders_auto_section(self, mock_run):
        sample_json = json.dumps({
            "system": {"uptime_sec": 3600, "load": [0, 0, 0],
                       "memory": {}, "disk": {}},
            "agents": [], "tmux": [], "grouping": [],
            "auto": {"available": True, "enabled": False,
                     "last_action": "in: 1",
                     "last_steering_type": "input",
                     "tracked_sessions": 1, "last_nudge_ts": 0}
        })
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = f"{sample_json}\n"
        mock_run.return_value = mock_proc

        args = SimpleNamespace(host="bl", category="all", json=False)
        buf = io.StringIO()
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch("sys.stdout", buf):
            remote.do_query(args)
        out = buf.getvalue()
        self.assertIn("Agent Auto", out)
        self.assertIn("OFF", out)
        self.assertIn("sessions: 1", out)
        self.assertIn("never", out)

    @patch("subprocess.run")
    def test_do_query_missing_auto_key(self, mock_run):
        sample_json = json.dumps({"system": {"uptime_sec": 1, "load": [0, 0, 0],
                                              "memory": {}, "disk": {}}})
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = f"{sample_json}\n"
        mock_run.return_value = mock_proc

        args = SimpleNamespace(host="bl", category="all", json=False)
        buf = io.StringIO()
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch("sys.stdout", buf):
            remote.do_query(args)
        self.assertIn("state unavailable", buf.getvalue())

    def test_query_remote_heads_delegates_to_atop(self):
        payload = {"node": "peer",
                   "heads": [{"slot": 1, "pid": 4242, "cpu": 3.2,
                              "rss": 1 << 20}]}
        with patch("zaxis_manager.remote_head_usage",
                   return_value=payload) as usage:
            data = remote.query_remote_heads("peer")
        usage.assert_called_once_with("peer")
        self.assertEqual(data, payload)

    def test_query_remote_heads_never_raises(self):
        with patch("zaxis_manager.remote_head_usage",
                   side_effect=OSError("down")):
            data = remote.query_remote_heads("peer")
        self.assertEqual(data["node"], "peer")
        self.assertIn("error", data)

    def test_do_query_heads_renders_table(self):
        payload = {"node": "bl",
                   "heads": [{"slot": 0, "pid": None, "cpu": None,
                              "rss": None},
                             {"slot": 1, "pid": 4242, "cpu": 3.25,
                              "rss": 140 * (1 << 20)}]}
        args = SimpleNamespace(host="bl", category="heads", json=False)
        buf = io.StringIO()
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "query_remote_heads",
                          return_value=payload), \
             patch("sys.stdout", buf):
            remote.do_query(args)
        out = buf.getvalue()
        self.assertIn("Head Resources on", out)
        self.assertIn("bl", out)
        self.assertIn("head1", out)
        self.assertIn("3.2%", out)
        self.assertIn("140M", out)

    def test_do_query_heads_json(self):
        payload = {"node": "bl", "heads": []}
        args = SimpleNamespace(host="bl", category="heads", json=True)
        buf = io.StringIO()
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "query_remote_heads",
                          return_value=payload), \
             patch("sys.stdout", buf):
            remote.do_query(args)
        self.assertEqual(json.loads(buf.getvalue()), payload)

    def test_do_query_heads_error_to_stderr(self):
        payload = {"node": "bl", "error": "ssh failed: down"}
        args = SimpleNamespace(host="bl", category="heads", json=False)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "query_remote_heads",
                          return_value=payload), \
             patch("sys.stdout", out), patch("sys.stderr", err):
            remote.do_query(args)
        self.assertIn("Query error on bl", err.getvalue())

    def _run_query_script(self, home):
        # Hermetic tmux: the script's bare-tmux discovery must neither
        # touch the live default socket nor flag the audit shim (which
        # exempts only tmp-resolved tmux). A failing stub first on PATH
        # covers both: get_tmux/get_grouping catch the failure and come
        # back empty (tests assert HOME-scoped state only). TMUX_TMPDIR
        # is belt-and-braces for the live surface.
        bindir = os.path.join(home, "bin")
        os.makedirs(bindir, exist_ok=True)
        stub = os.path.join(bindir, "tmux")
        with open(stub, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(stub, 0o755)
        env = dict(os.environ, HOME=home, TMUX_TMPDIR=home,
                   PATH=bindir + os.pathsep + os.environ.get("PATH", ""))
        with patch.dict(os.environ, {"PATH": env["PATH"]}):
            proc = subprocess.run(
                remote.REMOTE_QUERY_SCRIPT, shell=True, capture_output=True,
                text=True, timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        for line in reversed(proc.stdout.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                return json.loads(line)
        self.fail("no JSON line in query script output")

    def test_query_script_auto_section_live(self):
        tmp = tempfile.mkdtemp(prefix="remote-auto-")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, ".config", "pixos")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "agent_auto_state.json"), "w") as f:
            json.dump({"enabled": True, "last_action": "steer: xyz",
                       "last_steering_type": "steer_prompt",
                       "session_progress": {
                           "agy:s1": {"last_progress_nudge": 1700000100},
                           "agy:s2": {"last_progress_nudge": 1700000200}}}, f)
        data = self._run_query_script(tmp)
        auto = data["auto"]
        self.assertTrue(auto["available"])
        self.assertTrue(auto["enabled"])
        self.assertEqual(auto["last_action"], "steer: xyz")
        self.assertEqual(auto["tracked_sessions"], 2)
        self.assertEqual(auto["last_nudge_ts"], 1700000200)

    def test_query_script_auto_missing(self):
        tmp = tempfile.mkdtemp(prefix="remote-auto-")
        self.addCleanup(shutil.rmtree, tmp, True)
        data = self._run_query_script(tmp)
        self.assertFalse(data["auto"]["available"])


class TestPixRemoteIntegration(unittest.TestCase):
    @patch("subprocess.run")
    def test_pix_remote_delegation(self, mock_run):
        # Verify that pix loads and dispatches remote subcommands
        import importlib.machinery
        import importlib.util
        pix_path = Path(__file__).resolve().parent.parent / "pix" / "pix"
        if not pix_path.exists():
            pix_path = Path("~/pix/pix")
        loader = importlib.machinery.SourceFileLoader("pix", str(pix_path))
        spec = importlib.util.spec_from_loader("pix", loader)
        pix = importlib.util.module_from_spec(spec)
        loader.exec_module(pix)

        self.assertIn("remote", pix.SUBCOMMANDS)
        rem = pix._remote()
        self.assertIsNotNone(rem)
        self.assertTrue(hasattr(rem, "do_run"))
        self.assertTrue(hasattr(rem, "do_hosts"))
        self.assertTrue(hasattr(rem, "do_status"))
        self.assertTrue(hasattr(rem, "do_waybar"))


class TestAgentsSync(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="agents-sync-test-")
        self.db = os.path.join(self.tmp_dir, "agents.db")
        self._old_env = os.environ.get("AGENTS_DB_PATH")
        os.environ["AGENTS_DB_PATH"] = self.db

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("AGENTS_DB_PATH", None)
        else:
            os.environ["AGENTS_DB_PATH"] = self._old_env
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_db(self, with_legacy=True):
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, "
                     "name TEXT, role TEXT, status TEXT, "
                     "host TEXT DEFAULT 'local', "
                     "updated_at TEXT)")
        if with_legacy:
            conn.execute("CREATE TABLE sync_changelog (id INTEGER PRIMARY "
                         "KEY AUTOINCREMENT, table_name TEXT, action TEXT, "
                         "row_id TEXT, payload_json TEXT, "
                         "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            conn.execute(
                "CREATE TRIGGER agent_insert_trigger AFTER INSERT ON agents "
                "BEGIN INSERT INTO sync_changelog "
                "(agent_id, action, changed_field, new_value) VALUES "
                "(NEW.id, 'INSERT', 'status', NEW.status); END")
            conn.execute(
                "CREATE TRIGGER agent_status_update_trigger "
                "AFTER UPDATE OF status ON agents BEGIN INSERT INTO "
                "sync_changelog (agent_id, action, changed_field, "
                "new_value) VALUES (NEW.id, 'UPDATE', 'status', "
                "NEW.status); END")
        conn.commit()
        return conn

    def test_ensure_repairs_legacy_triggers(self):
        import sqlite3
        conn = self._make_db()
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("INSERT INTO agents (id, name) "
                         "VALUES ('a1', 'x')")
        conn.rollback()
        report = remote.ensure_agents_sync_schema(conn)
        self.assertEqual(sorted(report["repaired"]),
                         ["agent_insert_trigger",
                          "agent_status_update_trigger"])
        conn.execute("INSERT INTO agents (id, name) "
                     "VALUES ('a1', 'x')")
        conn.commit()
        rows = conn.execute("SELECT table_name, action, row_id "
                            "FROM sync_changelog").fetchall()
        self.assertEqual(rows, [("agents", "INSERT", "a1")])
        conn.close()

    def test_triggers_skip_replicas_and_guarded_writes(self):
        import sqlite3
        conn = self._make_db(with_legacy=False)
        remote.ensure_agents_sync_schema(conn)
        conn.execute("INSERT INTO agents (id, name, host) "
                     "VALUES ('r1', 'rep', 'bl')")
        conn.commit()
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM sync_changelog").fetchone()[0], 0)
        conn.execute("CREATE TEMP TABLE sync_disabled(x)")
        conn.execute("INSERT INTO agents (id, name) "
                     "VALUES ('g1', 'guarded')")
        conn.commit()
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM sync_changelog").fetchone()[0], 0)
        conn.close()

    def test_plan_agent_apply(self):
        entries = [
            {"id": 1, "table_name": "agents",
             "action": "INSERT", "row_id": "new-1"},
            {"id": 2, "table_name": "agents",
             "action": "UPDATE", "row_id": "rep-1"},
            {"id": 3, "table_name": "agents",
             "action": "UPDATE", "row_id": "own-1"},
            {"id": 4, "table_name": "agents",
             "action": "DELETE", "row_id": "rep-2"},
            {"id": 5, "table_name": "agents",
             "action": "DELETE", "row_id": "own-1"},
            {"id": 6, "table_name": "oversight_events",
             "action": "INSERT", "row_id": "9"},
            {"id": 7, "table_name": "agents",
             "action": "INSERT", "row_id": "ghost-1"},
        ]
        rows = {"new-1": {"id": "new-1", "name": "n"},
                "rep-1": {"id": "rep-1", "name": "r"},
                "own-1": {"id": "own-1", "name": "o"}}
        existing = {"rep-1": "bl", "rep-2": "bl", "own-1": "local"}
        ops, counts = remote.plan_agent_apply(
            existing, entries, rows, "bl")
        kinds = [o[0] for o in ops]
        self.assertEqual(kinds, ["insert", "update", "skip", "delete",
                                 "skip", "skip", "skip"])
        self.assertEqual(counts["inserted"], 1)
        self.assertEqual(counts["updated"], 1)
        self.assertEqual(counts["deleted"], 1)
        self.assertEqual(counts["conflicts"], 2)
        self.assertEqual(counts["other_tables"], 1)
        reasons = [o[2] for o in ops if o[0] == "skip"]
        self.assertIn("owner-conflict", reasons)
        self.assertIn("refuse-delete-owned", reasons)
        self.assertIn("row-unavailable", reasons)

    def test_apply_agent_ops_tags_sender_and_stays_quiet(self):
        import sqlite3
        conn = self._make_db(with_legacy=False)
        remote.ensure_agents_sync_schema(conn)
        conn.execute("INSERT INTO agents (id, name, host) "
                     "VALUES ('rep-1', 'old', 'bl')")
        conn.execute("CREATE TEMP TABLE sync_disabled(x)")
        conn.execute("DELETE FROM sync_changelog")
        conn.commit()
        ops = [("insert", {"id": "new-1", "name": "n",
                           "host": "local"}),
               ("update", {"id": "rep-1", "name": "fresh",
                           "host": "local"}),
               ("delete", "rep-gone")]
        conn.execute("INSERT INTO agents (id, name, host) "
                     "VALUES ('rep-gone', 'g', 'bl')")
        conn.execute("DELETE FROM sync_changelog")
        conn.commit()
        remote.apply_agent_ops(conn, ops, "bl")
        got = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT id, name, host FROM agents").fetchall()}
        self.assertEqual(got["new-1"], ("n", "bl"))
        self.assertEqual(got["rep-1"], ("fresh", "bl"))
        self.assertNotIn("rep-gone", got)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM sync_changelog").fetchone()[0], 0)
        conn.close()

    def test_render_push_sql_is_atomic_and_scoped(self):
        sql = remote.render_push_sql(
            [("insert", {"id": "a1", "name": "o'brien"}),
             ("update", {"id": "a2", "name": "u"}),
             ("delete", "a3"),
             ("skip", "a4", "owner-conflict")],
            "tp", 42, ["id", "name", "host", "status"])
        self.assertTrue(sql.startswith("BEGIN IMMEDIATE;"))
        self.assertTrue(sql.rstrip().endswith("COMMIT;"))
        self.assertIn("sync_disabled", sql)
        self.assertIn("DROP TRIGGER IF EXISTS agent_insert_trigger", sql)
        self.assertIn("o''brien", sql)
        self.assertIn("AND host='tp'", sql)
        self.assertIn("last_seen_changelog_id=42", sql)
        self.assertNotIn("a4", sql)

    def test_sql_quote(self):
        self.assertEqual(remote.sql_quote(None), "NULL")
        self.assertEqual(remote.sql_quote(7), "7")
        self.assertEqual(remote.sql_quote("a'b"), "'a''b'")

    def test_sync_refuses_self(self):
        import socket as _socket
        me = _socket.gethostname().split(".")[0]
        with self.assertRaises(SystemExit) as ctx:
            remote.do_agents_sync(SimpleNamespace(host=me))
        self.assertEqual(ctx.exception.code, 2)

    def test_pull_applies_delta_and_advances_cursor(self):
        import sqlite3
        conn = self._make_db(with_legacy=False)
        remote.ensure_agents_sync_schema(conn)
        conn.execute("INSERT INTO agents (id, name, host) "
                     "VALUES ('rep-1', 'old', 'bl')")
        conn.execute("CREATE TEMP TABLE sync_disabled(x)")
        conn.execute("DELETE FROM sync_changelog")
        conn.execute("INSERT OR IGNORE INTO peers(host) VALUES ('bl')")
        conn.commit()

        def fake_json(host, db, sql, timeout=30):
            if "FROM sync_changelog" in sql:
                return [{"id": 11, "table_name": "agents",
                         "action": "INSERT", "row_id": "new-9"},
                        {"id": 12, "table_name": "agents",
                         "action": "UPDATE", "row_id": "rep-1"},
                        {"id": 13, "table_name": "oversight_events",
                         "action": "INSERT", "row_id": "5"}]
            if "SELECT * FROM agents" in sql:
                return [{"id": "new-9", "name": "fresh",
                         "host": "local"},
                        {"id": "rep-1", "name": "new-name",
                         "host": "local"}]
            raise AssertionError(sql)

        with patch.object(remote, "ssh_sqlite_json",
                          side_effect=fake_json):
            report = remote.agents_sync_pull(
                conn, "bl", remote.AGENTS_DB_REMOTE, "tp")
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(report["updated"], 1)
        self.assertEqual(report["other_tables"], 1)
        self.assertEqual(report["cursor_to"], 13)
        got = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT id, name, host FROM agents").fetchall()}
        self.assertEqual(got["new-9"], ("fresh", "bl"))
        self.assertEqual(got["rep-1"], ("new-name", "bl"))
        cur = conn.execute("SELECT last_seen_changelog_id FROM peers "
                           "WHERE host='bl'").fetchone()[0]
        self.assertEqual(cur, 13)
        conn.close()

    def test_push_ships_delta_atomically(self):
        import sqlite3
        conn = self._make_db(with_legacy=False)
        remote.ensure_agents_sync_schema(conn)
        conn.execute("INSERT INTO agents (id, name) "
                     "VALUES ('mine-1', 'm')")
        conn.commit()
        shipped = []

        def fake_json(host, db, sql, timeout=30):
            if "FROM peers" in sql:
                return [{"c": 0}]
            if "SELECT id, host FROM agents" in sql:
                return []
            if "PRAGMA table_info" in sql:
                return [{"name": "id"}, {"name": "name"},
                        {"name": "host"}]
            raise AssertionError(sql)

        def fake_exec(host, db, script, timeout=30):
            shipped.append(script)

        with patch.object(remote, "ssh_sqlite_json",
                          side_effect=fake_json), \
                patch.object(remote, "ssh_exec_sql",
                             side_effect=fake_exec):
            report = remote.agents_sync_push(
                conn, "bl", remote.AGENTS_DB_REMOTE, "tp")
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(report["cursor_to"], 1)
        body = "\n".join(shipped)
        self.assertIn("BEGIN IMMEDIATE;", body)
        self.assertIn("VALUES ('mine-1', 'm', 'tp')", body)
        self.assertIn("last_seen_changelog_id=1", body)
        conn.close()

    def test_dry_run_changes_nothing(self):
        import sqlite3
        conn = self._make_db(with_legacy=False)
        remote.ensure_agents_sync_schema(conn)

        def fake_json(host, db, sql, timeout=30):
            if "FROM sync_changelog" in sql:
                return [{"id": 3, "table_name": "agents",
                         "action": "INSERT", "row_id": "new-1"}]
            if "SELECT * FROM agents" in sql:
                return [{"id": "new-1", "name": "n"}]
            raise AssertionError(sql)

        with patch.object(remote, "ssh_sqlite_json",
                          side_effect=fake_json):
            report = remote.agents_sync_pull(
                conn, "bl", remote.AGENTS_DB_REMOTE, "tp",
                dry_run=True)
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM agents").fetchone()[0], 0)
        self.assertEqual(remote._local_peer_cursor(conn, "bl"), 0)
        conn.close()


class TestGroupingsSync(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.tmp_dir = tempfile.mkdtemp(prefix="groupings-sync-test-")
        self.db = os.path.join(self.tmp_dir, "agents.db")
        self._old_env = os.environ.get("AGENTS_DB_PATH")
        os.environ["AGENTS_DB_PATH"] = self.db
        self.sqlite3 = sqlite3

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("AGENTS_DB_PATH", None)
        else:
            os.environ["AGENTS_DB_PATH"] = self._old_env
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_db(self):
        conn = self.sqlite3.connect(self.db)
        conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, "
                     "name TEXT, host TEXT DEFAULT 'local')")
        conn.commit()
        remote.ensure_agents_sync_schema(conn)
        return conn

    def test_ensure_creates_groupings_schema(self):
        conn = self._make_db()
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertIn("groupings", tables)
        trigs = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='trigger'").fetchall()}
        self.assertTrue({"trg_groupings_insert", "trg_groupings_update",
                         "trg_groupings_delete"} <= trigs)
        conn.close()

    def test_triggers_fire_for_owned_rows_only(self):
        conn = self._make_db()
        conn.execute("INSERT INTO groupings (id, node, label) "
                     "VALUES ('tp/dev/1', 'tp', 'pixos')")
        conn.execute("INSERT INTO groupings (id, node, label, host) "
                     "VALUES ('bl/x/0', 'bl', 'y', 'bl')")
        conn.commit()
        rows = conn.execute("SELECT table_name, action, row_id "
                            "FROM sync_changelog").fetchall()
        self.assertEqual(rows, [("groupings", "INSERT", "tp/dev/1")])
        conn.execute("UPDATE groupings SET label='pixos2' "
                     "WHERE id='tp/dev/1'")
        conn.commit()
        rows = conn.execute("SELECT action, row_id FROM sync_changelog "
                            "ORDER BY id").fetchall()
        self.assertEqual(rows[-1], ("UPDATE", "tp/dev/1"))
        conn.execute("DELETE FROM groupings WHERE id='tp/dev/1'")
        conn.commit()
        rows = conn.execute("SELECT action, row_id FROM sync_changelog "
                            "ORDER BY id").fetchall()
        self.assertEqual(rows[-1], ("DELETE", "tp/dev/1"))
        conn.close()

    def test_plan_table_gate(self):
        entries = [{"table_name": "groupings", "action": "INSERT",
                    "row_id": "tp/dev/1"}]
        rows = {"tp/dev/1": {"id": "tp/dev/1", "node": "tp"}}
        ops, counts = remote.plan_agent_apply({}, entries, rows, "bl",
                                              table="groupings")
        self.assertEqual(counts["inserted"], 1)
        ops, counts = remote.plan_agent_apply({}, entries, rows, "bl")
        self.assertEqual(counts["inserted"], 0)
        self.assertEqual(counts["other_tables"], 1)

    def test_apply_and_render_reject_unknown_table(self):
        conn = self._make_db()
        with self.assertRaises(ValueError):
            remote.apply_agent_ops(conn, [], "bl", table="peers")
        with self.assertRaises(ValueError):
            remote.render_push_sql([], "tp", 0, [], table="peers")
        conn.close()

    def test_pull_groupings(self):
        conn = self._make_db()
        conn.execute("INSERT OR IGNORE INTO peers(host) VALUES ('bl')")
        conn.commit()

        def fake_json(host, db, sql, timeout=30):
            if "FROM sync_changelog" in sql:
                return [{"id": 7, "table_name": "groupings",
                         "action": "INSERT", "row_id": "bl/gpu/0"}]
            if "SELECT * FROM groupings" in sql:
                return [{"id": "bl/gpu/0", "node": "bl",
                         "label": "train @ bl", "host": "local"}]
            raise AssertionError(sql)

        with patch.object(remote, "ssh_sqlite_json",
                          side_effect=fake_json):
            report = remote.agents_sync_pull(
                conn, "bl", remote.AGENTS_DB_REMOTE, "tp",
                tables=("groupings",))
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(report["cursor_to"], 7)
        got = conn.execute("SELECT label, host FROM groupings "
                           "WHERE id='bl/gpu/0'").fetchone()
        self.assertEqual(got, ("train @ bl", "bl"))
        conn.close()

    def test_push_groupings(self):
        conn = self._make_db()
        conn.execute("INSERT INTO groupings (id, node, label) "
                     "VALUES ('tp/dev/1', 'tp', 'pixos')")
        conn.commit()
        shipped = []

        def fake_json(host, db, sql, timeout=30):
            if "FROM peers" in sql:
                return [{"c": 0}]
            if "SELECT id, host FROM groupings" in sql:
                return []
            if "PRAGMA table_info" in sql:
                return [{"name": "id"}, {"name": "node"},
                        {"name": "label"}, {"name": "host"}]
            raise AssertionError(sql)

        def fake_exec(host, db, script, timeout=30):
            shipped.append(script)

        with patch.object(remote, "ssh_sqlite_json",
                          side_effect=fake_json), \
                patch.object(remote, "ssh_exec_sql",
                             side_effect=fake_exec):
            report = remote.agents_sync_push(
                conn, "bl", remote.AGENTS_DB_REMOTE, "tp",
                tables=("groupings",))
        self.assertEqual(report["inserted"], 1)
        body = "\n".join(shipped)
        self.assertIn("INSERT OR REPLACE INTO groupings", body)
        self.assertIn("tp/dev/1", body)
        conn.close()

    def test_default_tables_preserve_agents_only(self):
        conn = self._make_db()
        conn.execute("INSERT OR IGNORE INTO peers(host) VALUES ('bl')")
        conn.commit()

        def fake_json(host, db, sql, timeout=30):
            if "FROM sync_changelog" in sql:
                return [{"id": 7, "table_name": "groupings",
                         "action": "INSERT", "row_id": "bl/gpu/0"}]
            raise AssertionError(sql)

        with patch.object(remote, "ssh_sqlite_json",
                          side_effect=fake_json):
            report = remote.agents_sync_pull(
                conn, "bl", remote.AGENTS_DB_REMOTE, "tp")
        self.assertEqual(report["inserted"], 0)
        self.assertEqual(report["other_tables"], 1)
        self.assertEqual(remote._local_peer_cursor(conn, "bl"), 7)
        conn.close()

    def _rows(self, me):
        return [
            {"node": me, "session": "dev", "window": "1",
             "cwd": "/tmp", "command": "bash", "device": None,
             "project": "pixos", "app": "term", "label": "pixos"},
            {"node": "peer-x", "session": "gpu", "window": "0",
             "label": "train @ peer"},
            {"node": me, "error": "unreachable"},
        ]

    def test_snapshot_stores_prunes_and_skips_churn(self):
        me = remote.local_device_tag()
        rows_in = self._rows(me)
        counts = remote.snapshot_groupings(rows_in, self.db)
        self.assertEqual(counts, {"stored": 1, "updated": 0,
                                 "pruned": 0, "unchanged": 0})
        counts = remote.snapshot_groupings(rows_in, self.db)
        self.assertEqual(counts["unchanged"], 1)
        rows = remote.snapshot_groupings(
            [{"node": me, "session": "dev", "window": "1",
              "cwd": "/tmp", "command": "bash", "device": None,
              "project": "pixos", "app": "term",
              "label": "pixos @ home"}], self.db)
        self.assertEqual(rows["updated"], 1)
        conn = self.sqlite3.connect(self.db)
        log = conn.execute("SELECT action FROM sync_changelog "
                           "ORDER BY id").fetchall()
        conn.close()
        self.assertEqual([a for (a,) in log], ["INSERT", "UPDATE"])
        counts = remote.snapshot_groupings([], self.db)
        self.assertEqual(counts["pruned"], 1)

    def test_read_stored_groupings(self):
        self.assertEqual(remote.read_stored_groupings(
            "peer-q", os.path.join(self.tmp_dir, "missing.db")), [])
        me = remote.local_device_tag()
        rows_in = [
            {"node": me, "session": "dev", "window": "1",
             "cwd": "/tmp", "command": "bash", "device": None,
             "project": "pixos", "app": "term", "label": "pixos"},
            {"node": me, "error": "unreachable"},
        ]
        remote.snapshot_groupings(rows_in, self.db)
        # Simulate a pulled replica row for a neutral peer node.
        conn = self.sqlite3.connect(self.db)
        conn.execute("CREATE TEMP TABLE sync_disabled(x)")
        conn.execute("INSERT INTO groupings (id, node, label, host) "
                     "VALUES ('peer-q/gpu/0', 'peer-q', 'train @ peer', 'peer-q')")
        conn.commit()
        conn.close()
        rows = remote.read_stored_groupings("peer-q", self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["label"], "train @ peer")

    def test_collect_offline_falls_back_to_snapshot(self):
        conn = self._make_db()
        conn.execute("CREATE TEMP TABLE sync_disabled(x)")
        conn.execute("INSERT INTO groupings (id, node, session, label, "
                     "host) VALUES ('bl/gpu/0', 'bl', 'gpu', "
                     "'train @ bl', 'bl')")
        conn.commit()
        conn.close()
        with patch.object(remote, "discover_hosts", return_value=[]), \
             patch.object(remote, "query_remote_runtime",
                          return_value={"error": "timeout"}):
            rows = remote.collect_groupings(nodes=["bl"],
                                            include_local=False)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["offline"])
        self.assertEqual(rows[0]["label"], "train @ bl")

    def test_group_sync_refuses_self(self):
        args = SimpleNamespace(host="localhost")
        with patch.object(remote, "is_self_host", return_value=True):
            with self.assertRaises(SystemExit) as ctx:
                remote.do_group_sync(args)
        self.assertEqual(ctx.exception.code, 2)


class TestTransportSelection(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="remote-transport-")
        self.cache = Path(self.tmp_dir) / "transport.json"

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_build_mosh_args(self):
        argv = remote.build_mosh_args("bl", "tmux attach -t dev",
                                     env={"HAT": "dev"})
        self.assertEqual(argv[0], "mosh")
        self.assertTrue(argv[1].startswith("--ssh=ssh "))
        self.assertEqual(argv[2], "bl")
        self.assertEqual(argv[3:6], ["--", "sh", "-c"])
        self.assertIn("export HAT=dev;", argv[6])
        self.assertIn("tmux attach -t dev", argv[6])

    def test_build_mosh_args_no_command(self):
        self.assertEqual(remote.build_mosh_args("bl")[:3][0], "mosh")
        self.assertNotIn("--", remote.build_mosh_args("bl"))

    def test_mosh_available(self):
        with patch("shutil.which", return_value="/usr/bin/mosh"):
            self.assertTrue(remote.mosh_available())
        with patch("shutil.which", return_value=None):
            self.assertFalse(remote.mosh_available())

    def test_mosh_viable(self):
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(remote, "mosh_available", return_value=True), \
             patch("subprocess.run", return_value=ok) as mrun:
            self.assertTrue(remote.mosh_viable("bl"))
            self.assertEqual(mrun.call_args[0][0][0], "mosh")
        with patch.object(remote, "mosh_available", return_value=False), \
             patch("subprocess.run") as mrun:
            self.assertFalse(remote.mosh_viable("bl"))
            mrun.assert_not_called()
        with patch.object(remote, "mosh_available", return_value=True), \
             patch("subprocess.run", side_effect=subprocess.TimeoutExpired("mosh", 6)):
            self.assertFalse(remote.mosh_viable("bl"))

    def test_transport_for_explicit_and_forwarding(self):
        self.assertEqual(remote.transport_for("bl", "ssh"), "ssh")
        self.assertEqual(remote.transport_for("bl", "mosh"), "mosh")
        with patch.object(remote, "mosh_available", return_value=True):
            self.assertEqual(
                remote.transport_for("bl", "auto", needs_forwarding=True), "ssh")

    def test_transport_for_cache_and_probe(self):
        with patch.object(remote, "TRANSPORT_CACHE_FILE", self.cache):
            with patch.object(remote, "mosh_available", return_value=True), \
                 patch.object(remote, "mosh_viable", return_value=True) as mprobe:
                self.assertEqual(remote.transport_for("bl"), "mosh")
                mprobe.assert_called_once_with("bl")
                # Second call served from cache: no re-probe.
                self.assertEqual(remote.transport_for("bl"), "mosh")
                mprobe.assert_called_once_with("bl")
            stale = {"bl": {"transport": "mosh",
                            "ts": time.time() - 3600}}
            self.cache.write_text(json.dumps(stale), encoding="utf-8")
            with patch.object(remote, "mosh_available", return_value=True), \
                 patch.object(remote, "mosh_viable", return_value=False):
                self.assertEqual(remote.transport_for("bl"), "ssh")

    def test_do_run_foreground_mosh_exec(self):
        args = SimpleNamespace(host="bl", command=["uptime"], env=None,
                               tmux=None, detach=False, transport="mosh",
                               socket=None)
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "parse_piped_input", return_value=({}, [])), \
             patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=True), \
             patch.object(remote.remote_window_lib, "announce_remote_host"), \
             patch("os.execvp") as mexec:
            remote.do_run(args)
        mexec.assert_called_once()
        self.assertEqual(mexec.call_args[0][0], "mosh")
        self.assertIn("uptime", " ".join(mexec.call_args[0][1]))

    def test_do_run_piped_forces_ssh(self):
        args = SimpleNamespace(host="bl", command=["uptime"], env=None,
                               tmux=None, detach=False, transport="mosh",
                               socket=None)
        proc = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "parse_piped_input", return_value=({}, [])), \
             patch.object(sys.stdin, "isatty", return_value=False), \
             patch.object(remote.remote_window_lib, "announce_remote_host"), \
             patch("subprocess.run", return_value=proc) as mrun, \
             self.assertRaises(SystemExit):
            remote.do_run(args)
        self.assertEqual(mrun.call_args[0][0][0], "ssh")

    def test_do_run_detached_stamps_env_into_tmux(self):
        args = SimpleNamespace(host="bl", command=["agy", "--help"],
                               env=["OPENROUTER_API_KEY=sk-test-123"],
                               tmux="agent-1", detach=True,
                               transport="auto", socket=None)
        proc = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "parse_piped_input", return_value=({}, [])), \
             patch.object(remote.remote_window_lib, "announce_remote_host"), \
             patch("subprocess.run", return_value=proc) as mrun:
            remote.do_run(args)
        ssh_cmd = mrun.call_args[0][0]
        self.assertEqual(ssh_cmd[0], "ssh")
        self.assertIn("-e OPENROUTER_API_KEY=sk-test-123", ssh_cmd[-1])

    def test_attach_uses_selected_transport(self):
        with patch.object(remote, "transport_for", return_value="mosh") as msel, \
             patch.object(remote.remote_window_lib, "announce_remote_host"), \
             patch("os.execvp") as mexec:
            remote.attach_remote_tmux("bl", "dev", transport="auto")
        msel.assert_called_once_with("bl", "auto")
        self.assertEqual(mexec.call_args[0][0], "mosh")


class TestRemoteFleetDefaultsSync(unittest.TestCase):
    def test_merge_fleet_defaults_global_broadcast(self):
        local = {
            "classifier": "old-classifier",
            "single_turn_llm": "old-llm",
            "approval_mode": "auto",
        }
        incoming = {
            "classifier": "typesafe/jev-router",
            "single_turn_llm": "qwen/qwen3.8-omni-flash",
            "approval_mode": "manual",
        }
        merged = remote.merge_fleet_defaults(local, incoming)
        self.assertEqual(merged["classifier"], "typesafe/jev-router")
        self.assertEqual(merged["single_turn_llm"], "qwen/qwen3.8-omni-flash")
        self.assertEqual(merged["approval_mode"], "manual")

    def test_merge_fleet_defaults_preserves_node_overrides(self):
        local = {
            "approval_mode": "auto",
            "node_overrides": {
                "inspiron": {"approval_mode": "manual"},
                "zb": {"classifier": "zb-special-model"}
            }
        }
        incoming = {
            "approval_mode": "manual",
            "node_overrides": {
                "bl": {"approval_mode": "auto"}
            }
        }
        merged = remote.merge_fleet_defaults(local, incoming)
        self.assertEqual(merged["approval_mode"], "manual")
        # Local node overrides preserved
        self.assertEqual(merged["node_overrides"]["inspiron"]["approval_mode"], "manual")
        self.assertEqual(merged["node_overrides"]["zb"]["classifier"], "zb-special-model")
        # Incoming node overrides merged
        self.assertEqual(merged["node_overrides"]["bl"]["approval_mode"], "auto")

    def test_merge_fleet_defaults_preserves_scoped_splits(self):
        local = {
            "approval_mode": "auto",
            "headful": {"approval_mode": "manual"},
            "headless": {"approval_mode": "auto", "classifier": "local-headless-model"}
        }
        incoming = {
            "approval_mode": "manual",
            "headless": {"single_turn_llm": "incoming-oneshot", "approval_mode": "manual"}
        }
        merged = remote.merge_fleet_defaults(local, incoming)
        self.assertEqual(merged["approval_mode"], "manual")
        self.assertEqual(merged["headful"]["approval_mode"], "manual")
        # Local override in headless takes precedence for approval_mode, but incoming single_turn_llm backfilled
        self.assertEqual(merged["headless"]["approval_mode"], "auto")
        self.assertEqual(merged["headless"]["classifier"], "local-headless-model")
        self.assertEqual(merged["headless"]["single_turn_llm"], "incoming-oneshot")

    def test_merge_fleet_defaults_harness_models(self):
        local = {
            "harness_models": {"agy": "claude-3-5", "pi": "pi-default"}
        }
        incoming = {
            "harness_models": {"agy": "flash", "codex": "gpt-4"}
        }
        merged = remote.merge_fleet_defaults(local, incoming)
        self.assertEqual(merged["harness_models"]["agy"], "flash")
        self.assertEqual(merged["harness_models"]["pi"], "pi-default")
        self.assertEqual(merged["harness_models"]["codex"], "gpt-4")

    def test_sync_defaults_to_node_dry_run(self):
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "is_self_host", return_value=False), \
             patch.object(remote, "fetch_remote_defaults", return_value={"approval_mode": "auto"}), \
             patch.object(remote, "write_remote_defaults") as mwrite:
            res = remote.sync_defaults_to_node("bl", {"approval_mode": "manual"}, dry_run=True)
            self.assertEqual(res["status"], "updated")
            self.assertTrue(res["dry_run"])
            self.assertIn("approval_mode", res["changes"])
            mwrite.assert_not_called()

    def test_sync_defaults_to_node_write_when_changed(self):
        with patch.object(remote, "resolve_host", return_value="bl"), \
             patch.object(remote, "is_self_host", return_value=False), \
             patch.object(remote, "fetch_remote_defaults", return_value={"approval_mode": "auto"}), \
             patch.object(remote, "write_remote_defaults") as mwrite:
            res = remote.sync_defaults_to_node("bl", {"approval_mode": "manual"}, dry_run=False)
            self.assertEqual(res["status"], "updated")
            self.assertFalse(res["dry_run"])
            mwrite.assert_called_once()
            written_data = mwrite.call_args[0][1]
            self.assertEqual(written_data["approval_mode"], "manual")

    def test_sync_defaults_to_node_skips_self(self):
        with patch.object(remote, "resolve_host", return_value="self"), \
             patch.object(remote, "is_self_host", return_value=True):
            res = remote.sync_defaults_to_node("self", {"approval_mode": "manual"})
            self.assertEqual(res["status"], "skipped")

    def test_do_defaults_sync_json_output(self):
        args = SimpleNamespace(host="bl", dry_run=True, json=True)
        fake_sync_res = {
            "host": "bl",
            "status": "updated",
            "dry_run": True,
            "changes": {"approval_mode": {"before": "auto", "after": "manual"}},
            "defaults": None,
        }
        with patch("common.defaults.load_defaults", return_value={"approval_mode": "manual"}), \
             patch.object(remote, "sync_defaults_to_node", return_value=fake_sync_res), \
             patch("sys.stdout", new_callable=io.StringIO) as fake_out:
            remote.do_defaults_sync(args)
            out_val = fake_out.getvalue()
            parsed = json.loads(out_val)
            self.assertIn("results", parsed)
            self.assertEqual(len(parsed["results"]), 1)
            self.assertEqual(parsed["results"][0]["host"], "bl")


class TestRemoteSubsystemForward(unittest.TestCase):
    def setUp(self):
        self._argv = list(sys.argv)

    def tearDown(self):
        sys.argv = self._argv

    def test_display_dispatch_forwards_args(self):
        with patch.object(remote, "_do_remote_cli") as fwd:
            remote.main(["display", "bl", "list", "--json"])
            fwd.assert_called_once_with("display", "bl", ["list", "--json"])

    def test_display_default_list(self):
        with patch.object(remote, "_do_remote_cli") as fwd:
            remote.main(["display", "bl"])
            fwd.assert_called_once_with("display", "bl", ["list"])

    def test_surface_default_status(self):
        with patch.object(remote, "_do_remote_cli") as fwd:
            remote.main(["surface", "tp"])
            fwd.assert_called_once_with("surface", "tp", ["status"])

    def test_dashdash_stripped(self):
        with patch.object(remote, "_do_remote_cli") as fwd:
            remote.main(["surface", "bl", "--", "deck", "status"])
            fwd.assert_called_once_with("surface", "bl", ["deck", "status"])

    def test_forward_self_dispatches_local_cli(self):
        fake_mod = SimpleNamespace(main=MagicMock(return_value=7))
        with patch.dict(sys.modules, {"display.display": fake_mod}):
            with self.assertRaises(SystemExit) as ctx:
                remote._do_remote_cli("display", "localhost", ["list"])
            self.assertEqual(ctx.exception.code, 7)
            self.assertEqual(sys.argv, ["display", "list"])
            fake_mod.main.assert_called_once_with()

    def test_forward_self_unknown_cli_raises(self):
        with self.assertRaises(ValueError):
            remote._do_remote_cli("nope", "self", [])

    def test_forward_remote_proxies_exit_code(self):
        # Use a host that is never self on any machine (not bl/tp or localhost).
        with patch("common.remote_exec.proxy_to_node", return_value=3) as proxy:
            with self.assertRaises(SystemExit) as ctx:
                remote._do_remote_cli("surface", "peer-zz", ["status"])
            self.assertEqual(ctx.exception.code, 3)
            proxy.assert_called_once_with("surface", "peer-zz", ["status"])


class TestRemoteParserHints(unittest.TestCase):
    def run_main(self, argv):
        buf_err = io.StringIO()
        with patch("sys.stderr", buf_err):
            with self.assertRaises(SystemExit) as ctx:
                remote.main(argv)
        return ctx.exception.code, buf_err.getvalue()

    def test_top_level_typo_guesses(self):
        code, err = self.run_main(["tmxx"])
        self.assertEqual(code, 2)
        self.assertIn("Did you mean tmux?", err)

    def test_nested_tmux_typo_guesses(self):
        code, err = self.run_main(["tmux", "attch", "bl", "s"])
        self.assertEqual(code, 2)
        self.assertIn("Did you mean attach?", err)

    def test_choice_typo_guesses(self):
        code, err = self.run_main(["query", "bl", "agentz"])
        self.assertEqual(code, 2)
        self.assertIn("Did you mean agents?", err)

    def test_far_miss_silent(self):
        code, err = self.run_main(["zzzqqq"])
        self.assertEqual(code, 2)
        self.assertNotIn("Did you mean", err)


class TestRemoteExternalsSweep(unittest.TestCase):
    def test_list_remote_externals_parses_sweep(self):
        """Sweep JSON parses into node-tagged externals rows."""
        payload = json.dumps([{
            "pid": 4242, "comm": "nvim", "cmdline": "nvim a.py",
            "cwd": "/root", "tty": "/dev/pts/2",
        }])
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = payload + "\n"
        mock_proc.stderr = ""
        with patch("remote.is_host_in_backoff", return_value=False), \
             patch("subprocess.run", return_value=mock_proc), \
             patch("remote.remote_window_lib.announce_remote_host"):
            rows = remote.list_remote_externals("bl")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pid"], 4242)
        self.assertEqual(rows[0]["node"], "bl")

    def test_list_remote_externals_backoff_and_failure_empty(self):
        """Backoff, transport failure, and bad payload all yield []."""
        with patch("remote.is_host_in_backoff", return_value=True):
            self.assertEqual(remote.list_remote_externals("bl"), [])
        with patch("remote.is_host_in_backoff", return_value=False), \
             patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 6)), \
             patch("remote.remote_window_lib.announce_remote_host"), \
             patch("remote.record_host_failure"):
            self.assertEqual(remote.list_remote_externals("bl"), [])
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "not json\n"
        mock_proc.stderr = ""
        with patch("remote.is_host_in_backoff", return_value=False), \
             patch("subprocess.run", return_value=mock_proc), \
             patch("remote.remote_window_lib.announce_remote_host"), \
             patch("remote.transport_failed", return_value=False):
            self.assertEqual(remote.list_remote_externals("bl"), [])


class TestLocalTailnetState(unittest.TestCase):
    def _proc(self, stdout, returncode=0):
        mock_proc = MagicMock()
        mock_proc.returncode = returncode
        mock_proc.stdout = stdout
        mock_proc.stderr = ""
        return mock_proc

    def test_prefers_os_net_with_cause(self):
        payload = json.dumps({"self_online": True, "backend": "Running",
                              "cause": "healthy"})
        with patch("shutil.which", return_value="/usr/bin/os-net"), \
             patch("subprocess.run",
                   return_value=self._proc(payload)) as mrun:
            state = remote.local_tailnet_state()
        self.assertEqual(state["source"], "os-net")
        self.assertTrue(state["self_online"])
        self.assertEqual(state["cause"], "healthy")
        self.assertEqual(mrun.call_args[0][0][0], "os-net")

    def test_falls_back_to_tailscale(self):
        payload = json.dumps({"Self": {"Online": False},
                              "BackendState": "Running"})
        def which(argv0):
            return None if argv0 == "os-net" else "/usr/bin/tailscale"
        with patch("shutil.which", side_effect=which), \
             patch("subprocess.run", return_value=self._proc(payload)):
            state = remote.local_tailnet_state()
        self.assertEqual(state["source"], "tailscale")
        self.assertFalse(state["self_online"])
        self.assertEqual(state["cause"], "down")
        self.assertEqual(state["backend"], "Running")

    def test_unavailable_never_raises(self):
        with patch("shutil.which", return_value=None):
            state = remote.local_tailnet_state()
        self.assertIsNone(state["self_online"])
        self.assertEqual(state["source"], "none")
        with patch("shutil.which", return_value="/usr/bin/os-net"), \
             patch("subprocess.run",
                   side_effect=subprocess.TimeoutExpired("os-net", 2)), \
             patch("remote.shutil.which",
                   side_effect=lambda a: None):
            state = remote.local_tailnet_state()
        self.assertIsNone(state["self_online"])

    def test_relay_only_summary_from_passed_hosts(self):
        """planning/54 V1: directness summary rides passed records, no extra read."""
        hosts = [
            {"hostname": "tp", "online": True, "is_self": True, "direct": True},
            {"hostname": "bl", "online": True, "direct": False},
            {"hostname": "zb", "online": True, "direct": False},
            {"hostname": "old", "online": False, "direct": False},
        ]
        payload = json.dumps({"self_online": True, "backend": "Running",
                              "cause": "healthy"})
        with patch("shutil.which", return_value="/usr/bin/os-net"), \
             patch("subprocess.run", return_value=self._proc(payload)), \
             patch.object(remote, "query_tailscale_status") as mock_qts:
            state = remote.local_tailnet_state(hosts=hosts)
        mock_qts.assert_not_called()
        self.assertEqual(state["direct_peers"], 0)
        self.assertEqual(state["total_peers"], 2)
        self.assertTrue(state["relay_only"])

    def test_mixed_directness_not_relay_only(self):
        """planning/54 V1: one direct peer clears relay_only."""
        hosts = [
            {"hostname": "bl", "online": True, "direct": False},
            {"hostname": "zb", "online": True, "direct": True},
        ]
        payload = json.dumps({"self_online": True, "backend": "Running",
                              "cause": "healthy"})
        with patch("shutil.which", return_value="/usr/bin/os-net"), \
             patch("subprocess.run", return_value=self._proc(payload)):
            state = remote.local_tailnet_state(hosts=hosts)
        self.assertEqual(state["direct_peers"], 1)
        self.assertEqual(state["total_peers"], 2)
        self.assertFalse(state["relay_only"])

    def test_no_peers_not_relay_only(self):
        """planning/54 V1: zero online peers is not the relay-only mode."""
        payload = json.dumps({"self_online": True, "backend": "Running",
                              "cause": "healthy"})
        with patch("shutil.which", return_value="/usr/bin/os-net"), \
             patch("subprocess.run", return_value=self._proc(payload)):
            state = remote.local_tailnet_state(hosts=[])
        self.assertEqual(state["direct_peers"], 0)
        self.assertEqual(state["total_peers"], 0)
        self.assertFalse(state["relay_only"])


class TestDoStatusLocalTailnet(unittest.TestCase):
    def _run_status(self, args, mesh, mesh_summary=None):
        buf = io.StringIO()
        with patch.object(remote, "discover_hosts", return_value=[]), \
             patch.object(remote, "local_tailnet_state",
                          return_value=mesh), \
             patch.object(remote, "local_mesh_state",
                          return_value=mesh_summary), \
             patch("sys.stdout", buf):
            remote.do_status(args)
        return buf.getvalue()

    def test_json_carries_local_tailnet_no_target(self):
        mesh = {"self_online": True, "backend": "Running",
                "cause": "healthy", "source": "os-net"}
        out = self._run_status(SimpleNamespace(host=None, json=True), mesh)
        data = json.loads(out)
        self.assertIn("results", data)
        self.assertEqual(data["local_tailnet"], mesh)

    def test_json_target_keeps_router_shape(self):
        mesh = {"self_online": False, "backend": "Running",
                "cause": "down", "source": "os-net"}
        out = self._run_status(
            SimpleNamespace(host="bl", json=True), mesh)
        data = json.loads(out)
        # niri-workspace-router.py reads these keys from the target form.
        self.assertIn("ssh_reachable", data)
        self.assertIn("latency_ms", data)
        self.assertIn("tmux_count", data)
        self.assertEqual(data["local_tailnet"], mesh)
        self.assertNotIn("local_mesh", data)

    def test_text_warns_when_mesh_down(self):
        mesh = {"self_online": False, "backend": "Running",
                "cause": "down", "source": "os-net"}
        out = self._run_status(SimpleNamespace(host=None, json=False), mesh)
        self.assertIn("local tailnet", out)
        self.assertIn("os-net doctor --tailnet", out)

    def test_text_warns_when_relay_only(self):
        """planning/54 V3: mesh-level relay warning with direct counts."""
        mesh = {"self_online": True, "backend": "Running",
                "cause": "healthy", "source": "os-net",
                "direct_peers": 0, "total_peers": 3, "relay_only": True}
        out = self._run_status(SimpleNamespace(host=None, json=False), mesh)
        self.assertIn(remote.RELAY_ONLY_HINT, out)
        self.assertIn("0/3 direct", out)

    def test_target_relay_host_prints_hint(self):
        """planning/54 V3: per-host hint on relay-only target, none on direct."""
        mesh = {"self_online": True, "backend": "Running",
                "cause": "healthy", "source": "os-net",
                "direct_peers": 1, "total_peers": 2, "relay_only": False}
        relay_hosts = [{"hostname": "bl", "online": True, "direct": False,
                        "ssh_configured": True}]
        buf = io.StringIO()
        with patch.object(remote, "discover_hosts", return_value=relay_hosts), \
             patch.object(remote, "local_tailnet_state", return_value=mesh), \
             patch.object(remote, "ping_host", return_value=(False, None)), \
             patch("sys.stdout", buf):
            remote.do_status(SimpleNamespace(host="bl", json=False))
        self.assertIn(remote.RELAY_ONLY_HINT, buf.getvalue())

        direct_hosts = [{"hostname": "zb", "online": True, "direct": True,
                         "ssh_configured": True}]
        buf2 = io.StringIO()
        with patch.object(remote, "discover_hosts", return_value=direct_hosts), \
             patch.object(remote, "local_tailnet_state", return_value=mesh), \
             patch.object(remote, "ping_host", return_value=(False, None)), \
             patch("sys.stdout", buf2):
            remote.do_status(SimpleNamespace(host="zb", json=False))
        self.assertNotIn(remote.RELAY_ONLY_HINT, buf2.getvalue())


class TestLocalMeshState(unittest.TestCase):
    def _proc(self, stdout, returncode=0):
        mock_proc = MagicMock()
        mock_proc.returncode = returncode
        mock_proc.stdout = stdout
        mock_proc.stderr = ""
        return mock_proc

    def test_compacts_overlay_causes(self):
        payload = json.dumps({
            "overlays": {
                "tailscale": {"cause": "healthy"},
                "netbird": {"cause": "netbird-missing"}},
            "cause": "netbird-missing"})
        with patch("shutil.which", return_value="/usr/bin/os-net"), \
             patch("subprocess.run",
                   return_value=self._proc(payload, returncode=3)):
            state = remote.local_mesh_state()
        self.assertEqual(state["cause"], "netbird-missing")
        self.assertEqual(state["overlays"],
                         {"tailscale": "healthy",
                          "netbird": "netbird-missing"})

    def test_unavailable_never_raises(self):
        with patch("shutil.which", return_value=None):
            self.assertEqual(remote.local_mesh_state(),
                             {"cause": "unknown", "overlays": {}})
        with patch("shutil.which", return_value="/usr/bin/os-net"), \
             patch("subprocess.run",
                   side_effect=subprocess.TimeoutExpired("os-net", 2)):
            self.assertEqual(remote.local_mesh_state(),
                             {"cause": "unknown", "overlays": {}})

    def test_status_no_target_carries_local_mesh(self):
        mesh = {"self_online": True, "backend": "Running",
                "cause": "healthy", "source": "os-net"}
        summary = {"cause": "netbird-missing",
                   "overlays": {"tailscale": "healthy",
                                "netbird": "netbird-missing"}}
        buf = io.StringIO()
        with patch.object(remote, "discover_hosts", return_value=[]), \
             patch.object(remote, "local_tailnet_state",
                          return_value=mesh), \
             patch.object(remote, "local_mesh_state",
                          return_value=summary), \
             patch("sys.stdout", buf):
            remote.do_status(SimpleNamespace(host=None, json=True))
        data = json.loads(buf.getvalue())
        self.assertEqual(data["local_mesh"], summary)
        buf = io.StringIO()
        with patch.object(remote, "discover_hosts", return_value=[]), \
             patch.object(remote, "local_tailnet_state",
                          return_value=mesh), \
             patch.object(remote, "local_mesh_state",
                          return_value=summary), \
             patch("sys.stdout", buf):
            remote.do_status(SimpleNamespace(host=None, json=False))
        self.assertIn("local mesh:", buf.getvalue())
        self.assertIn("netbird=netbird-missing", buf.getvalue())


class TestFleetNodes(unittest.TestCase):
    def _hosts(self):
        return [
            {"hostname": "bl", "online": True, "is_self": False,
             "source": "tailscale+pixos_devices"},
            {"hostname": "inspiron", "online": True, "is_self": False,
             "source": "tailscale+pixos_devices"},
            {"hostname": "Attic TV", "online": False, "is_self": False,
             "source": "tailscale"},
            {"hostname": "macmini", "online": False, "is_self": False,
             "source": "ssh_config"},
            {"hostname": "tp", "online": True, "is_self": True,
             "source": "tailscale+pixos_devices"},
        ]

    def test_filters_to_inventory(self):
        fleet = remote.fleet_nodes(self._hosts())
        names = [h["hostname"] for h in fleet]
        self.assertEqual(names, ["bl", "inspiron"])

    def test_excludes_self_even_when_pinned(self):
        hosts = self._hosts() + [
            {"hostname": "zb", "online": False, "is_self": True,
             "source": "pixos_devices"}]
        names = [h["hostname"] for h in remote.fleet_nodes(hosts)]
        self.assertNotIn("zb", names)

    def test_offline_filter(self):
        hosts = self._hosts() + [
            {"hostname": "zb", "online": False, "is_self": False,
             "source": "tailscale+pixos_devices"}]
        all_names = [h["hostname"] for h in remote.fleet_nodes(hosts)]
        self.assertIn("zb", all_names)
        on_names = [h["hostname"]
                    for h in remote.fleet_nodes(hosts, include_offline=False)]
        self.assertNotIn("zb", on_names)

    def test_no_hardcoded_fallback_without_inventory(self):
        hosts = [{"hostname": "Attic TV", "online": False,
                  "is_self": False, "source": "tailscale"}]
        fleet = remote.fleet_nodes(hosts)
        self.assertEqual(fleet, [])

    def test_includes_explicit_workstation_role(self):
        hosts = [{"hostname": "custom-ws", "online": True,
                  "is_self": False, "source": "tailscale",
                  "role": "workstation"}]
        fleet = remote.fleet_nodes(hosts)
        self.assertEqual([h["hostname"] for h in fleet], ["custom-ws"])

    def test_sorted_by_hostname(self):
        hosts = list(reversed(self._hosts()))
        names = [h["hostname"] for h in remote.fleet_nodes(hosts)]
        self.assertEqual(names, ["bl", "inspiron"])


class TestSshDetachesStdin(unittest.TestCase):
    """Background ssh must not inherit the TUI's stdin.

    ssh reads stdin: a sweep/probe child alive while the user
    clicks/types drinks those bytes out of the pty queue and the
    input vanishes (frozen clicks/keys needing repeats). Every
    background spawn passes stdin=DEVNULL; only the interactive
    attach/pager handoffs keep the terminal.
    """

    def test_probe_spawns_detach_stdin(self):
        from unittest.mock import MagicMock, patch
        with patch("subprocess.run") as mrun:
            mrun.return_value = MagicMock(returncode=1, stdout="",
                                           stderr="")
            remote.probe_remote_tmux("bl")
            remote.spawn_remote_tmux("bl", socket="agents",
                                     session="sess", cmd="echo hi")
            remote.kill_remote_tmux("bl", socket="agents",
                                    session="sess")
        self.assertTrue(mrun.called)
        for call in mrun.call_args_list:
            self.assertIs(call.kwargs.get("stdin"),
                          subprocess.DEVNULL,
                          f"spawn must detach stdin: {call}")


class TestPushLocalBinaryCache(unittest.TestCase):
    def test_prefers_cache_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            cached = os.path.join(tmp, "jj")
            with open(cached, "wb") as f:
                f.write(b"fake-jj")
            with patch.object(remote.os.path, "expanduser",
                              return_value=tmp), \
                 patch("subprocess.run",
                       return_value=MagicMock(returncode=0)) as mrun, \
                 patch.object(remote.shutil, "which",
                              return_value=None):
                ok, logs = remote.push_local_binary_cache("h",
                                                          tools=["jj"])
        self.assertTrue(ok)
        self.assertTrue(any("jj" in ln for ln in logs))
        sent = mrun.call_args_list[0].kwargs.get("input")
        self.assertEqual(sent, b"fake-jj")

    def test_falls_back_to_home_local_bin(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_jj = os.path.join(tmp, "jj")
            with open(local_jj, "wb") as f:
                f.write(b"local-jj")

            def fake_expand(path):
                if path == "~/.cache/pixos/bin":
                    return os.path.join(tmp, "empty-cache")
                if path == "~/.local/bin/jj":
                    return local_jj
                return path

            with patch.object(remote.os.path, "expanduser",
                              side_effect=fake_expand), \
                 patch("subprocess.run",
                       return_value=MagicMock(returncode=0)) as mrun, \
                 patch.object(remote.shutil, "which",
                              return_value=None):
                ok, logs = remote.push_local_binary_cache("h",
                                                          tools=["jj"])
        self.assertTrue(ok)
        self.assertTrue(any("jj" in ln for ln in logs))
        sent = mrun.call_args_list[0].kwargs.get("input")
        self.assertEqual(sent, b"local-jj")

    def test_skips_when_nowhere_found(self):
        with patch.object(remote.os.path, "expanduser",
                          return_value="/nonexistent-xyz"), \
             patch("subprocess.run") as mrun, \
             patch.object(remote.shutil, "which", return_value=None):
            ok, logs = remote.push_local_binary_cache("h", tools=["jj"])
        self.assertTrue(ok)
        mrun.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestHostSweepGate(unittest.TestCase):
    def test_gate_serializes_and_cools_down(self):
        remote._HOST_SWEEP_LOCKS.pop("h1", None)
        remote._HOST_LAST_SWEEP.pop("h1", None)
        try:
            self.assertTrue(remote.host_sweep_gate("h1"))
            # In-flight sweep: second contender loses the lock race.
            self.assertFalse(remote.host_sweep_gate("h1"))
            remote.host_sweep_release("h1")
            # Same cooldown window: miss, and the lock is free again.
            self.assertFalse(remote.host_sweep_gate("h1"))
            self.assertTrue(remote._host_sweep_lock("h1").acquire(blocking=False))
            remote._host_sweep_lock("h1").release()
        finally:
            remote.host_sweep_release("h1")
            remote._HOST_SWEEP_LOCKS.pop("h1", None)
            remote._HOST_LAST_SWEEP.pop("h1", None)

    def test_cooldown_expires(self):
        remote._HOST_SWEEP_LOCKS.pop("h2", None)
        remote._HOST_LAST_SWEEP["h2"] = 0.0
        try:
            self.assertTrue(remote.host_sweep_gate("h2", now=100.0))
        finally:
            remote.host_sweep_release("h2")
            remote._HOST_SWEEP_LOCKS.pop("h2", None)
            remote._HOST_LAST_SWEEP.pop("h2", None)

    def test_stale_master_recycled(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, "sock-%r@%h:%p")
            # No socket file -> no-op, no probe.
            remote._RECYCLE_LAST_CHECK.clear()
            remote._recycle_stale_master("bl", sock)
            # Dead socket + failing check -> unlinked.
            dead = os.path.join(td, "dead-%r@%h:%p")
            with patch("getpass.getuser", return_value="u"):
                real = dead.replace("%r", "u").replace("%h", "bl").replace("%p", "22")
                open(real, "w").close()
                os.utime(real, (0, 0))
                with patch("subprocess.run") as mr:
                    mr.return_value = MagicMock(returncode=1, stdout="", stderr="")
                    remote._recycle_stale_master("bl", dead)
                self.assertFalse(os.path.exists(real))

    def test_cleanup_trix_ssh_muxes_skips_when_other_trix_running(self):
        with patch.object(remote, "_other_trix_running", return_value=True), \
             patch("subprocess.run") as mr:
            self.assertEqual(remote.cleanup_trix_ssh_muxes_if_last(), 0)
            mr.assert_not_called()

    def test_cleanup_trix_ssh_muxes_stops_when_last_trix(self):
        import socket
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, "trix-ssh-super@100.64.0.2:22")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(sock_path)
                with patch.dict(os.environ, {"XDG_RUNTIME_DIR": td}), \
                     patch.object(remote, "_other_trix_running", return_value=False), \
                     patch("subprocess.run") as mr:
                    stopped = remote.cleanup_trix_ssh_muxes_if_last()
                self.assertGreaterEqual(stopped, 1)
                mr.assert_any_call(
                    ["ssh", "-S", sock_path, "-O", "stop", "dummy"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.0,
                    check=False,
                )
            finally:
                srv.close()
