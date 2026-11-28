#!/usr/bin/env python3
"""test_remote_exec.py — Unit tests for the shared remote-proxy helper."""

import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.remote_exec import (
    build_proxy_cmd,
    is_self_host,
    proxy_to_node,
    run_local_or_proxy,
    strip_flag,
)


class TestIsSelfHost(unittest.TestCase):
    def test_self_aliases(self):
        for h in ("localhost", "127.0.0.1", "::1", "self", "local", "LOCALHOST"):
            self.assertTrue(is_self_host(h), h)

    def test_empty_means_self(self):
        self.assertTrue(is_self_host(None))
        self.assertTrue(is_self_host(""))

    def test_own_hostname_is_self(self):
        self.assertTrue(is_self_host(socket.gethostname()))

    def test_remote_hosts(self):
        for h in ("bl", "zb", "inspiron", "tp", "100.64.0.1"):
            if h != socket.gethostname():
                self.assertFalse(is_self_host(h), h)


class TestStripFlag(unittest.TestCase):
    def test_space_form(self):
        val, rest = strip_flag(["list", "--node", "bl", "--json"], "--node")
        self.assertEqual(val, "bl")
        self.assertEqual(rest, ["list", "--json"])

    def test_equals_form(self):
        val, rest = strip_flag(["--node=bl", "list"], "--node")
        self.assertEqual(val, "bl")
        self.assertEqual(rest, ["list"])

    def test_first_occurrence_only(self):
        val, rest = strip_flag(["--node", "a", "--node", "b"], "--node")
        self.assertEqual(val, "a")
        self.assertEqual(rest, ["--node", "b"])

    def test_absent(self):
        val, rest = strip_flag(["list", "--json"], "--node")
        self.assertIsNone(val)
        self.assertEqual(rest, ["list", "--json"])

    def test_dangling_flag_kept(self):
        val, rest = strip_flag(["list", "--node"], "--node")
        self.assertIsNone(val)
        self.assertEqual(rest, ["list", "--node"])


class TestBuildProxyCmd(unittest.TestCase):
    def test_shape_and_opts(self):
        cmd = build_proxy_cmd("display", "bl", ["list", "--json"])
        self.assertEqual(cmd[:2], ["ssh", "-o"])
        self.assertIn("ConnectTimeout=8", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("bl", cmd)
        self.assertTrue(cmd[-1].startswith("if [ -x ~/pixos/cli/bin/display ]"))
        self.assertIn("list --json", cmd[-1])

    def test_dispatcher_fallback(self):
        cmd = build_proxy_cmd("surface", "bl", ["status"])
        self.assertIn("exec ~/pixos/cli/bin/surface status", cmd[-1])
        self.assertIn("exec ~/.local/bin/pixos surface status", cmd[-1])

    def test_bare_cli_no_args(self):
        cmd = build_proxy_cmd("surface", "bl", [])
        self.assertIn("exec ~/pixos/cli/bin/surface ;", cmd[-1])
        self.assertIn("exec ~/.local/bin/pixos surface ;", cmd[-1])

    def test_args_are_shell_quoted(self):
        cmd = build_proxy_cmd("display", "bl", ["status", "odd name"])
        self.assertIn("'odd name'", cmd[-1])

    def test_custom_timeout(self):
        cmd = build_proxy_cmd("display", "bl", [], timeout=3)
        self.assertIn("ConnectTimeout=3", cmd)


class TestProxyToNode(unittest.TestCase):
    def test_returncode_passthrough(self):
        with patch("common.remote_exec.subprocess.run", return_value=Mock(returncode=5)) as run:
            self.assertEqual(proxy_to_node("display", "bl", ["list"]), 5)
            self.assertEqual(run.call_args.args[0][0], "ssh")

    def test_exception_returns_one(self):
        with patch("common.remote_exec.subprocess.run", side_effect=OSError("down")):
            self.assertEqual(proxy_to_node("display", "bl", ["list"]), 1)


class TestRunLocalOrProxy(unittest.TestCase):
    def setUp(self):
        self._argv = list(sys.argv)

    def tearDown(self):
        sys.argv = self._argv

    def test_self_runs_local_with_rewritten_argv(self):
        seen = {}

        def local_main():
            seen["argv"] = list(sys.argv)
            return 0

        rc = run_local_or_proxy("display", local_main, "localhost", ["list"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen["argv"], ["display", "list"])

    def test_self_none_return_means_zero(self):
        self.assertEqual(run_local_or_proxy("display", lambda: None, "self", []), 0)

    def test_self_system_exit_becomes_return_code(self):
        def exiting():
            raise SystemExit(4)

        self.assertEqual(run_local_or_proxy("display", exiting, "local", []), 4)

    def test_remote_proxies(self):
        with patch("common.remote_exec.proxy_to_node", return_value=3) as proxy:
            rc = run_local_or_proxy("display", Mock(), "bl", ["list"], timeout=5)
            self.assertEqual(rc, 3)
            proxy.assert_called_once_with("display", "bl", ["list"], timeout=5)


if __name__ == "__main__":
    unittest.main()
