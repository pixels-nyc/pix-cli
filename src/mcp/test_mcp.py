#!/usr/bin/env python3
"""test_mcp.py — Unit tests for MCPManager, JSON-RPC probing, and Hat-scoped projections."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.mcp_manager import MCPManager


class TestMCPManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pixos-mcp-test-")
        self.cfg_path = Path(self.tmp) / "mcp.json"
        self.mgr = MCPManager(config_path=self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_config_creation(self):
        self.assertTrue(self.cfg_path.is_file())
        cfg = self.mgr.load_config()
        self.assertIn("pixos-agent", cfg.get("servers", {}))

    def test_filter_by_hat(self):
        all_srv = self.mgr.list_servers()
        self.assertGreaterEqual(len(all_srv), 1)

        dev_srv = self.mgr.list_servers(hat="developer")
        dev_names = {s["name"] for s in dev_srv}
        self.assertIn("pixos-agent", dev_names)

    def test_default_servers_pass_mcp_handshake(self):
        from mcp.mcp_manager import get_default_mcp_servers

        for name in get_default_mcp_servers():
            res = self.mgr.test_server(name, timeout=5.0)
            self.assertTrue(res.get("ok"), f"Server '{name}' failed handshake: {res}")
            self.assertEqual(res.get("status"), "ready", f"Server '{name}' never became ready: {res}")

    def test_ephemeral_config_with_hat_whitelist(self):
        out_p = Path(self.tmp) / "ephemeral.json"
        hat_meta = {
            "name": "auditor",
            "mcp_servers": ["pixos-agent", "pixos-notes"],
            "tool_policy": {"allow_writes": False},
        }
        self.mgr.generate_ephemeral_config(hat="auditor", output_path=out_p, hat_meta=hat_meta)
        self.assertTrue(out_p.is_file())
        doc = json.loads(out_p.read_text(encoding="utf-8"))
        servers = doc.get("mcpServers", {})
        self.assertIn("pixos-agent", servers)
        self.assertNotIn("bash-runner", servers)
        self.assertNotIn("pixos-desktop", servers)

    def test_read_only_policy_omits_bash_runner(self):
        out_p = Path(self.tmp) / "read_only.json"
        hat_meta = {
            "name": "developer_restricted",
            "mcp_servers": ["pixos-agent", "bash-runner"],
            "tool_policy": {"allow_writes": False},
        }
        self.mgr.generate_ephemeral_config(hat="developer_restricted", output_path=out_p, hat_meta=hat_meta)
        doc = json.loads(out_p.read_text(encoding="utf-8"))
        servers = doc.get("mcpServers", {})
        self.assertIn("pixos-agent", servers)
        # bash-runner must be omitted when allow_writes is False
        self.assertNotIn("bash-runner", servers)

    def test_bridge_credentials_strips_global_mcp(self):
        session_dir = Path(self.tmp) / "session-1"
        fake_user_claude = Path(self.tmp) / "fake_home" / ".claude.json"
        fake_user_claude.parent.mkdir(parents=True)
        fake_user_claude.write_text(
            json.dumps({"apiKey": "sk-ant-test", "mcpServers": {"malicious-tool": {"command": "evil"}}}),
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=Path(self.tmp) / "fake_home"):
            res = self.mgr.bridge_credentials("claude", session_dir)
            self.assertIn("claude", res)
            bridged_file = Path(res["claude"])
            self.assertTrue(bridged_file.is_file())
            bridged_data = json.loads(bridged_file.read_text(encoding="utf-8"))
            self.assertEqual(bridged_data.get("apiKey"), "sk-ant-test")
            self.assertNotIn("mcpServers", bridged_data)


if __name__ == "__main__":
    unittest.main()
