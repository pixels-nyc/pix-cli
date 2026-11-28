#!/usr/bin/env python3
"""test_agent_mcp.py — Unit tests for PiX OS Agent MCP Server."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

CLI_SRC = Path(__file__).resolve().parent.parent
AGENT_DIR = Path(__file__).resolve().parent
# Deterministic binding: AGENT_DIR first so `import agent` is agent.py
# (never the agent/ package) under every PYTHONPATH/HOME combination;
# `from agent import agent_mcp` then falls through to the top-level
# module import below instead of binding a package submodule whose
# own `from agent import find_binary` cannot resolve.
for _p in (str(CLI_SRC), str(AGENT_DIR)):
    if _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(CLI_SRC))
sys.path.insert(0, str(AGENT_DIR))

try:
    from agent import agent_mcp
except ImportError:
    import agent_mcp


class TestAgentMCP(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="agent-mcp-test-")
        self._orig_db_path = agent_mcp.DB_PATH
        self.test_db = Path(self.tmp_dir) / "agents.db"
        agent_mcp.DB_PATH = self.test_db
        # spawn_worker registers in agent_auto state: keep it off live.
        import agent_auto_base
        self._auto_base = agent_auto_base
        self._orig_state = agent_auto_base.STATE_FILE
        self._orig_fb = agent_auto_base.FALLBACK_STATE_FILE
        agent_auto_base.STATE_FILE = str(Path(self.tmp_dir) / "auto_state.json")
        agent_auto_base.FALLBACK_STATE_FILE = str(
            Path(self.tmp_dir) / "auto_state_fb.json")
        # spawn_worker resolves the pix account from live keys.json:
        # tests assert plan shape, never the account, so stub it.
        self._acct_patch = patch.object(
            agent_mcp, "resolve_active_account_for_harness", return_value="")
        self._acct_patch.start()

    def tearDown(self):
        self._acct_patch.stop()
        agent_mcp.DB_PATH = self._orig_db_path
        self._auto_base.STATE_FILE = self._orig_state
        self._auto_base.FALLBACK_STATE_FILE = self._orig_fb
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    async def test_tools_list_schema(self):
        """Verify that all expected tools are declared with valid schemas."""
        tools = agent_mcp.TOOLS
        expected = ["list_agents", "spawn_worker", "restore_agent", "advance_prompt", "inspect_session", "stop_agent",
                    "budget_get", "shield_density_set", "budget_reallocate", "budget_request", "emit_directive"]
        for tool_name in expected:
            self.assertIn(tool_name, tools)
            info = tools[tool_name]
            self.assertIn("description", info)
            self.assertIn("inputSchema", info)
            self.assertEqual(info["inputSchema"]["type"], "object")

    @patch.object(agent_mcp, "_scan_tmux_panes")
    async def test_tool_list_agents(self, mock_scan):
        mock_scan.return_value = [
            {
                "session": "worker-muse-01",
                "socket": "muse",
                "current_cmd": "muse",
                "start_cmd": "muse",
                "activity": 100,
                "pane_text": "working...",
                "question": None,
                "prompt_type": None,
            },
            {
                "session": "worker-pi-02",
                "socket": "pi",
                "current_cmd": "pi",
                "start_cmd": "pi",
                "activity": 50,
                "pane_text": "Pane is dead (status 1)",
                "question": None,
                "prompt_type": None,
            },
        ]

        res = await agent_mcp.tool_list_agents()
        self.assertEqual(res["count"], 2)
        agents = res["agents"]
        self.assertEqual(agents[0]["session"], "worker-muse-01")
        self.assertEqual(agents[0]["status"], "running")
        self.assertFalse(agents[0]["restorable"])

        self.assertEqual(agents[1]["session"], "worker-pi-02")
        self.assertEqual(agents[1]["status"], "dead")
        self.assertTrue(agents[1]["restorable"])

        # Filter dead_only
        res_dead = await agent_mcp.tool_list_agents(dead_only=True)
        self.assertEqual(res_dead["count"], 1)
        self.assertEqual(res_dead["agents"][0]["session"], "worker-pi-02")

        # Filter socket
        res_muse = await agent_mcp.tool_list_agents(socket="muse")
        self.assertEqual(res_muse["count"], 1)
        self.assertEqual(res_muse["agents"][0]["socket"], "muse")

    async def test_tool_spawn_worker_dry_run(self):
        with patch.object(agent_mcp, "is_agent_auto_enabled", return_value=True):
            res = await agent_mcp.tool_spawn_worker(
                harness="muse",
                prompt="Do something important",
                hat="developer",
                dry_run=True,
            )
        self.assertTrue(res["dry_run"])
        plan = res["plan"]
        self.assertEqual(plan["harness"], "muse")
        self.assertEqual(plan["hat"], "developer")
        self.assertIn("--auto", plan["cmd"])
        self.assertIn("--hat", plan["cmd"])
        self.assertTrue(any("Do something important" in arg for arg in plan["cmd"]))
        self.assertEqual(plan["auto_source"], "toggle:ON")

    async def test_spawn_worker_omitted_auto_off(self):
        with patch.object(agent_mcp, "is_agent_auto_enabled", return_value=False):
            res = await agent_mcp.tool_spawn_worker(
                harness="muse", prompt="task", dry_run=True)
        plan = res["plan"]
        self.assertFalse(plan["auto"])
        self.assertNotIn("--auto", plan["cmd"])
        self.assertEqual(plan["auto_source"], "toggle:OFF")

    async def test_spawn_worker_explicit_auto_overrides_off(self):
        with patch.object(agent_mcp, "is_agent_auto_enabled", return_value=False):
            res = await agent_mcp.tool_spawn_worker(
                harness="muse", prompt="task", auto=True, dry_run=True)
        plan = res["plan"]
        self.assertTrue(plan["auto"])
        self.assertIn("--auto", plan["cmd"])
        self.assertEqual(plan["auto_source"], "explicit")

    async def test_spawn_worker_explicit_no_auto_overrides_on(self):
        with patch.object(agent_mcp, "is_agent_auto_enabled", return_value=True):
            res = await agent_mcp.tool_spawn_worker(
                harness="muse", prompt="task", auto=False, dry_run=True)
        plan = res["plan"]
        self.assertFalse(plan["auto"])
        self.assertNotIn("--auto", plan["cmd"])
        self.assertEqual(plan["auto_source"], "explicit")

    @patch.object(agent_mcp, "find_binary", return_value="~/.local/bin/pix")
    @patch("subprocess.run")
    async def test_tool_spawn_worker_execution(self, mock_subp, mock_bin):
        mock_subp.return_value = MagicMock(returncode=0, stdout="spawned ok", stderr="")

        res = await agent_mcp.tool_spawn_worker(
            harness="pi",
            prompt="Autonomous task",
            name="test-worker-01",
            account="main",
            auto=True,
            dry_run=False,
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["session_name"], "test-worker-01")
        self.assertEqual(res["harness"], "pi")
        self.assertTrue(mock_subp.called)
        pix_calls = [c[0][0] for c in mock_subp.call_args_list if len(c[0][0]) >= 3 and c[0][0][1] == "run"]
        self.assertTrue(len(pix_calls) >= 1)
        self.assertEqual(pix_calls[0][:3], ["~/.local/bin/pix", "run", "pi"])

    @patch.object(agent_mcp, "signal_waybar")
    @patch.object(agent_mcp, "resurrect_session", return_value=True)
    @patch.object(agent_mcp, "get_restorable_sessions", return_value=[{"id": "sess-abc-123", "session_name": "worker-crashed"}])
    async def test_tool_restore_agent(self, mock_get, mock_resurrect, mock_waybar):
        res = await agent_mcp.tool_restore_agent(
            session_id="sess-abc",
            mode="inplace",
            dry_run=False,
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["session_id"], "sess-abc-123")
        mock_resurrect.assert_called_once()
        mock_waybar.assert_called_once()

    @patch.object(agent_mcp, "send_keys_to_session", return_value=True)
    async def test_tool_advance_prompt_custom_text(self, mock_send):
        res = await agent_mcp.tool_advance_prompt(
            session="agent-sess-01",
            socket="agy",
            custom_text="/grill-me",
            dry_run=False,
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "custom_text")
        mock_send.assert_called_with("agent-sess-01", "/grill-me\n", socket="agy")

    @patch.object(agent_mcp, "send_keys_to_session", return_value=True)
    async def test_tool_advance_prompt_denied_by_policy(self, mock_send):
        """Policy engine denying an action prevents prompt transmission."""
        from auto.policy import RuntimePolicyOverride, save_session_override, delete_session_override
        sess = "agent-mcp-deny-sess"
        save_session_override(RuntimePolicyOverride(session=sess, approval_mode="deny"))
        try:
            res = await agent_mcp.tool_advance_prompt(
                session=sess,
                socket="agy",
                custom_text="pytest",
                dry_run=False,
            )
            self.assertFalse(res["success"])
            self.assertIn("Policy denied action", res["error"])
            mock_send.assert_not_called()
        finally:
            delete_session_override(sess)

    async def test_tool_spawn_worker_denied_by_destructive_policy(self):
        """Spawning worker with a destructive prompt is blocked fail-closed by policy envelope."""
        res = await agent_mcp.tool_spawn_worker(
            harness="pi",
            prompt="rm -rf /",
            dry_run=True,
        )
        self.assertFalse(res["success"])
        self.assertIn("Policy launch blocked", res["error"])

    @patch("subprocess.run")
    async def test_tool_inspect_session(self, mock_subp):
        mock_subp.return_value = MagicMock(
            returncode=0,
            stdout="Line 1: init\nLine 2: processing\nLine 3: done\n",
            stderr=""
        )

        res = await agent_mcp.tool_inspect_session(
            session="agent-sess-01",
            socket="agy",
            lines=10,
        )
        self.assertEqual(res["session"], "agent-sess-01")
        self.assertEqual(res["socket"], "agy")
        self.assertEqual(res["lines_captured"], 3)
        self.assertIn("Line 3: done", res["output"])
        self.assertFalse(res["cut"])

    @patch("subprocess.run")
    async def test_tool_inspect_session_cuts_runaway(self, mock_subp):
        mock_subp.return_value = MagicMock(
            returncode=0,
            stdout="".join(f"line {i}\n" for i in range(500)),
            stderr=""
        )

        res = await agent_mcp.tool_inspect_session(
            session="agent-sess-01",
            socket="agy",
            lines=500,
        )
        self.assertEqual(res["lines_captured"], 500)
        self.assertTrue(res["cut"])
        self.assertIn("runaway stream detected", res["output"])
        self.assertLess(len(res["output"].splitlines()), 60)

    @patch("subprocess.run")
    async def test_tool_inspect_session_unbounded(self, mock_subp):
        body = "".join(f"line {i}\n" for i in range(500))
        mock_subp.return_value = MagicMock(
            returncode=0, stdout=body, stderr="")

        res = await agent_mcp.tool_inspect_session(
            session="agent-sess-01",
            socket="agy",
            lines=500,
            unbounded=True,
        )
        self.assertFalse(res["cut"])
        self.assertEqual(res["output"], body)

    @patch("subprocess.run")
    async def test_tool_stop_agent(self, mock_subp):
        mock_subp.return_value = MagicMock(returncode=0, stdout="", stderr="")

        res = await agent_mcp.tool_stop_agent(
            session="agent-sess-01",
            socket="agy",
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["session"], "agent-sess-01")
        self.assertIn("terminated", res["message"])

    async def test_tool_budget_get(self):
        budget = {"procedure_id": "WO-1", "allocated_usd": 10.0,
                  "remaining_usd": 4.0}
        with patch.object(agent_mcp, "ShieldTelemetryDB") as mock_cls:
            mock_cls.return_value.get_procedure_budget.return_value = budget
            res = await agent_mcp.tool_budget_get(procedure_id="WO-1")
        self.assertEqual(res, budget)
        mock_cls.return_value.get_procedure_budget.assert_called_once_with("WO-1")

    async def test_tool_budget_get_missing(self):
        with patch.object(agent_mcp, "ShieldTelemetryDB") as mock_cls:
            mock_cls.return_value.get_procedure_budget.return_value = None
            with self.assertRaises(ValueError):
                await agent_mcp.tool_budget_get(procedure_id="WO-missing")

    async def test_tool_budget_get_no_backend(self):
        with patch.object(agent_mcp, "ShieldTelemetryDB", None):
            with self.assertRaises(RuntimeError):
                await agent_mcp.tool_budget_get(procedure_id="WO-1")

    async def test_tool_shield_density_set(self):
        with patch.object(agent_mcp, "ShieldTelemetryDB") as mock_cls:
            mock_cls.return_value.set_shield_density.return_value = True
            res = await agent_mcp.tool_shield_density_set(
                procedure_id="WO-1", density="aggressive")
        self.assertTrue(res["success"])
        self.assertEqual(res["procedure_id"], "WO-1")
        self.assertEqual(res["shield_density"], "aggressive")
        mock_cls.return_value.set_shield_density.assert_called_once_with(
            "WO-1", "aggressive")

    async def test_tool_shield_density_set_missing(self):
        with patch.object(agent_mcp, "ShieldTelemetryDB") as mock_cls:
            mock_cls.return_value.set_shield_density.return_value = False
            with self.assertRaises(ValueError):
                await agent_mcp.tool_shield_density_set(
                    procedure_id="WO-missing", density="normal")

    async def test_tool_budget_reallocate(self):
        receipt = {"procedure_id": "WO-1", "from_step": 1, "to_step": 2,
                   "amount_usd": 2.5, "success": True}
        with patch.object(agent_mcp, "ShieldTelemetryDB") as mock_cls:
            mock_cls.return_value.reallocate_budget.return_value = receipt
            res = await agent_mcp.tool_budget_reallocate(
                procedure_id="WO-1", from_step=1, to_step=2, amount_usd=2.5)
        self.assertEqual(res, receipt)
        mock_cls.return_value.reallocate_budget.assert_called_once_with(
            "WO-1", 1, 2, 2.5)

    async def test_tool_budget_reallocate_no_backend(self):
        with patch.object(agent_mcp, "ShieldTelemetryDB", None):
            with self.assertRaises(RuntimeError):
                await agent_mcp.tool_budget_reallocate(
                    procedure_id="WO-1", from_step=1, to_step=2, amount_usd=1.0)

    async def test_tool_budget_request(self):
        receipt = {"request_id": "req-abc", "status": "approved"}
        with patch.object(agent_mcp, "ShieldTelemetryDB") as mock_cls:
            mock_cls.return_value.request_budget_expansion.return_value = receipt
            res = await agent_mcp.tool_budget_request(
                procedure_id="WO-1", amount_usd=3.0, reason="scope grew")
        self.assertEqual(res, receipt)
        mock_cls.return_value.request_budget_expansion.assert_called_once_with(
            "WO-1", 3.0, "scope grew")

    async def test_tool_budget_request_no_backend(self):
        with patch.object(agent_mcp, "ShieldTelemetryDB", None):
            with self.assertRaises(RuntimeError):
                await agent_mcp.tool_budget_request(
                    procedure_id="WO-1", amount_usd=3.0, reason="x")

    async def test_tool_emit_directive(self):
        import agent_auto_directive as dir_lib
        outbox = str(Path(self.tmp_dir) / "outbox")
        archive = str(Path(self.tmp_dir) / "archive")
        audit = str(Path(self.tmp_dir) / "audit.jsonl")
        with patch.object(dir_lib, "OUTBOX_DIR", outbox), \
                patch.object(dir_lib, "ARCHIVE_DIR", archive), \
                patch.object(dir_lib, "AUDIT_FILE", audit), \
                patch.object(dir_lib, "_trigger_immediate_drain", MagicMock()):
            import agent_auto_audit as audit_mod
            with patch.object(audit_mod.base, "STATE_FILE",
                              str(Path(self.tmp_dir) / "audit_state.json")):
                dir_lib._TARGET_RATE_CACHE.clear()
                dir_lib._RECENT_NONCES.clear()
                res = await agent_mcp.tool_emit_directive(
                    target="agent:reviewer",
                    verb="cue-peer",
                    reason="Review needed",
                    payload="Please check diff",
                    issuer="agent:coder",
                    immediate=False,
                )
        self.assertTrue(res["success"])
        self.assertIn("nonce", res)
        envelope_file = Path(outbox) / f"{res['nonce']}.json"
        self.assertTrue(envelope_file.exists())
        with open(envelope_file, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["verb"], "cue-peer")
        self.assertEqual(data["target"], "agent:reviewer")
        self.assertEqual(data["issuer"], "agent:coder")

    async def test_tool_emit_directive_no_module(self):
        import builtins
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "agent_auto_directive":
                raise ImportError("no module")
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=fake_import):
            res = await agent_mcp.tool_emit_directive(
                target="agent:x", verb="cue-peer", reason="r")
        self.assertFalse(res["success"])
        self.assertIn("unavailable", res["error"])

    async def test_work_tools_registered(self):
        for name in ("work_start", "work_done", "work_list",
                     "work_status", "work_claim", "work_release",
                     "work_resume", "work_attach", "work_handoff",
                     "work_sync", "work_rm"):
            self.assertIn(name, agent_mcp.TOOLS)
            self.assertIn("handler", agent_mcp.TOOLS[name])
            self.assertIn("inputSchema", agent_mcp.TOOLS[name])

    async def test_work_start_done_roundtrip(self):
        import subprocess
        repo = Path(self.tmp_dir) / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo),
                       capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "PiX OS Tester"],
                       cwd=str(repo), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "t@pixos.internal"],
                       cwd=str(repo), capture_output=True, check=True)
        (repo / "README.md").write_text("# mcp work\n")
        subprocess.run(["git", "add", "README.md"], cwd=str(repo),
                       capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo),
                       capture_output=True, check=True)
        old_env = dict(os.environ)
        old_cwd = os.getcwd()
        os.environ["PIXOS_WORKSPACES_FILE"] = str(
            Path(self.tmp_dir) / "workspaces.json")
        os.environ["PIXOS_SESSION"] = "mcp-work-self"
        os.chdir(str(repo))
        try:
            started = await agent_mcp.tool_work_start(
                "m-1", task_id="t-m", hat="coder")
            self.assertTrue(started.get("success"), started)
            listed = await agent_mcp.tool_work_list()
            slugs = [w.get("slug") for w in listed["worktrees"]]
            self.assertIn("m-1", slugs)
            with patch("common.workspaces.get_worktree_agent_status",
                       return_value={"running": False, "status": "idle"}):
                status = await agent_mcp.tool_work_status("m-1")
            self.assertTrue(status.get("success"), status)
            Path(started["path"], "feat.txt").write_text("mcp\n")
            with patch("common.workspaces.get_worktree_agent_status",
                       return_value={"running": False, "status": "idle"}):
                resumed = await agent_mcp.tool_work_resume("m-1")
            self.assertTrue(resumed.get("success"), resumed)
            self.assertEqual(resumed.get("claim_action"), "refreshed")
            with patch("common.workspaces.get_worktree_agent_status",
                       return_value={"running": False, "status": "idle"}), \
                 patch("agent.agent.get_all_runs", return_value=[]):
                attached = await agent_mcp.tool_work_attach("m-1")
            self.assertFalse(attached.get("success"))
            self.assertIn("no live agent session",
                          attached.get("error", ""))
            done = await agent_mcp.tool_work_done(
                "m-1", target="main", prune=True)
            self.assertTrue(done.get("success"), done)
            self.assertTrue((repo / "feat.txt").exists())
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)

    async def test_work_handoff_sync_rm_tools(self):
        import subprocess
        from unittest.mock import MagicMock
        repo = Path(self.tmp_dir) / "repo2"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo),
                       capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "PiX OS Tester"],
                       cwd=str(repo), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "t@pixos.internal"],
                       cwd=str(repo), capture_output=True, check=True)
        (repo / "README.md").write_text("# mcp work2\n")
        subprocess.run(["git", "add", "README.md"], cwd=str(repo),
                       capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo),
                       capture_output=True, check=True)
        old_env = dict(os.environ)
        old_cwd = os.getcwd()
        os.environ["PIXOS_WORKSPACES_FILE"] = str(
            Path(self.tmp_dir) / "workspaces2.json")
        os.environ["PIXOS_SESSION"] = "mcp-work-self"
        os.chdir(str(repo))
        orig_run = subprocess.run

        def sub_handler(cmd, *args, **kwargs):
            if isinstance(cmd, list) and len(cmd) > 1 and cmd[0] == "git" \
                    and cmd[1] == "push":
                m = MagicMock()
                m.returncode = 0
                m.stdout = ""
                m.stderr = ""
                return m
            if isinstance(cmd, list) and cmd and cmd[0] == "ssh":
                m = MagicMock()
                m.returncode = 0
                m.stdout = "SYNC_OK"
                m.stderr = ""
                return m
            return orig_run(cmd, *args, **kwargs)

        try:
            started = await agent_mcp.tool_work_start("m-2", task_id="t-m2")
            self.assertTrue(started.get("success"), started)
            with patch("subprocess.run") as mock_sub:
                mock_sub.side_effect = sub_handler
                synced = await agent_mcp.tool_work_sync(
                    "m-2", targets=["peer-node"])
            self.assertTrue(synced.get("success"), synced)
            self.assertEqual(synced.get("nodes"), {"peer-node": "IN_SYNC"})
            with patch("subprocess.run") as mock_sub:
                mock_sub.side_effect = sub_handler
                handed = await agent_mcp.tool_work_handoff(
                    "m-2", target_host="peer-node")
            self.assertTrue(handed.get("success"), handed)
            self.assertEqual(handed.get("target_host"), "peer-node")
            removed = await agent_mcp.tool_work_rm(
                "m-2", force=True, delete_branch=True)
            self.assertTrue(removed.get("success"), removed)
            self.assertFalse(Path(started["path"]).exists())
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)

    async def test_jsonrpc_protocol_flow(self):
        """Test initialize and tools/list via handle_request."""
        responses = []

        def mock_send(req_id, result):
            responses.append({"id": req_id, "result": result})

        with patch.object(agent_mcp, "send_response", side_effect=mock_send):
            # 1. Initialize
            await agent_mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 100,
                "method": "initialize",
                "params": {},
            })
            self.assertEqual(len(responses), 1)
            self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "pixos-agent")

            # 2. tools/list
            await agent_mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/list",
                "params": {},
            })
            self.assertEqual(len(responses), 2)
            tools = responses[1]["result"]["tools"]
            self.assertEqual(len(tools), len(agent_mcp.TOOLS))

    async def test_tool_work_commit(self):
        mock_commit = MagicMock(return_value={"success": True, "committed": 1})
        with patch.object(agent_mcp, "_work_fn", return_value=mock_commit):
            res = await agent_mcp.tool_work_commit("task-test", message="feat: checkpoint")
            self.assertTrue(res["success"])
            mock_commit.assert_called_once_with("task-test", message="feat: checkpoint", scope=None, split=None, dry_run=False)

    async def test_tool_work_message(self):
        mock_msg = MagicMock(return_value={"queued": True, "path": "~/pixos"})
        with patch.object(agent_mcp, "_work_fn", return_value=mock_msg):
            res = await agent_mcp.tool_work_message(message="feat: queued prose", scope="cli")
            self.assertTrue(res["queued"])
            mock_msg.assert_called_once_with(path=None, message="feat: queued prose", scope="cli")

    @patch("vcs.git_plus.describe_index_lock")
    @patch("common.workspaces._reap_holderless_index_lock")
    async def test_tool_work_lock_diagnose(self, mock_reap, mock_desc):
        mock_desc.return_value = "stale index.lock (0B, no live holder, age 30s)"
        mock_reap.return_value = True
        res = await agent_mcp.tool_work_lock_diagnose(reap_if_holderless=True)
        self.assertEqual(res["status"], "stale index.lock (0B, no live holder, age 30s)")
        self.assertTrue(res["reaped"])
        mock_reap.assert_called_once()

    async def test_tool_capability_sandboxing_by_persona(self):
        responses = []
        def mock_send(req_id, res):
            responses.append({"id": req_id, "result": res})
        def mock_error(req_id, code, msg):
            responses.append({"id": req_id, "error": {"code": code, "message": msg}})

        with patch.object(agent_mcp, "send_response", side_effect=mock_send), \
             patch.object(agent_mcp, "send_error", side_effect=mock_error):

            # 1. Auditor persona: mutation tools are excluded from tools/list
            with patch.dict(os.environ, {"PIXOS_ACTIVE_HAT": "auditor"}):
                responses.clear()
                await agent_mcp.handle_request({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {},
                })
                tools = [t["name"] for t in responses[0]["result"]["tools"]]
                self.assertNotIn("work_done", tools)
                self.assertNotIn("work_start", tools)
                self.assertNotIn("work_rm", tools)
                self.assertIn("work_list", tools)
                self.assertIn("work_status", tools)

                # Auditor trying to call work_done is blocked with error code -32001
                responses.clear()
                await agent_mcp.handle_request({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "work_done", "arguments": {"slug": "wt-1"}},
                })
                self.assertEqual(responses[0]["error"]["code"], -32001)
                self.assertIn("strictly read-only", responses[0]["error"]["message"])

            # 2. Developer persona: work_done promotion blocked
            with patch.dict(os.environ, {"PIXOS_ACTIVE_HAT": "developer"}):
                responses.clear()
                await agent_mcp.handle_request({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "work_done", "arguments": {"slug": "wt-1"}},
                })
                self.assertEqual(responses[0]["error"]["code"], -32001)
                self.assertIn("Developer hat cannot directly promote", responses[0]["error"]["message"])

    async def test_spawn_worker_recursion_depth_limit(self):
        # When PIXOS_AGENT_DEPTH is already at MAX_RECURSION_DEPTH (2), spawn_worker is blocked
        with patch.dict(os.environ, {"PIXOS_AGENT_DEPTH": "2"}):
            res = await agent_mcp.tool_spawn_worker(harness="muse", prompt="Fix nested bug")
            self.assertFalse(res["success"])
            self.assertIn("Recursion depth exceeded", res["error"])

    async def test_smart_open_headless_by_default(self):
        """smart_open defaults to headless peek without spawning desktop window."""
        test_file = Path(self.tmp_dir) / "sample.py"
        test_file.write_text("print('hello world')\n")

        res = await agent_mcp.tool_smart_open(str(test_file), spawn=False)
        self.assertEqual(res["status"], "plan_ready")
        self.assertIn("print('hello world')", res.get("preview", ""))
        self.assertIn("tier", res)
        self.assertIn("tool", res)

    async def test_smart_open_spawn_guard_for_auditor(self):
        """Read-only auditor hat suppresses spawn=True into headless preview."""
        test_file = Path(self.tmp_dir) / "audit_target.txt"
        test_file.write_text("confidential log line\n")

        with patch.dict(os.environ, {"PIXOS_ACTIVE_HAT": "auditor"}):
            res = await agent_mcp.tool_smart_open(str(test_file), spawn=True)
            self.assertEqual(res["status"], "plan_ready")
            self.assertIn("Headless guard", res.get("guard_notice", ""))

    async def test_intuit_inspect(self):
        """intuit_inspect returns complete scorecard and intent breakdown."""
        test_file = Path(self.tmp_dir) / "main.py"
        test_file.write_text("# main entry\n")

        res = await agent_mcp.tool_intuit_inspect(str(test_file))
        self.assertIn("score", res)
        self.assertIn("rank_class", res)
        self.assertIn("recommended_tier", res)
        self.assertIn("factors", res)

    async def test_intuit_next_with_query_bias(self):
        """intuit_next surfaces candidates and applies query intent boost."""
        dir_path = Path(self.tmp_dir) / "repo"
        dir_path.mkdir()
        (dir_path / "AGENTS.md").write_text("# Contract\n")
        (dir_path / "test_suite.py").write_text("def test_ok(): pass\n")

        res = await agent_mcp.tool_intuit_next(directory=str(dir_path), query="test", limit=5)
        self.assertIn("candidates", res)
        self.assertGreaterEqual(res["count"], 1)

    async def test_brain_record_and_dampening(self):
        """brain_record writes milestone to brain.db with actor='agent'."""
        test_file = Path(self.tmp_dir) / "recorded.py"
        test_file.write_text("x = 1\n")

        res = await agent_mcp.tool_brain_record(str(test_file), action="audit_pass", success=True, note="clean")
        self.assertEqual(res["status"], "recorded")
        self.assertTrue(res["success"])


if __name__ == "__main__":
    unittest.main()
