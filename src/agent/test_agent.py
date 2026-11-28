#!/usr/bin/env python3
"""
Unit tests for the 'agent' CLI and TUI orchestrator.
"""

import io
import os
import subprocess
import sys
import json
import shutil
import tempfile
import unittest
from unittest.mock import patch

# Import the agent CLI module via the package so `agent.agent.*`
# patch targets resolve identically standalone and under pytest.
# Deterministic precedence: the gate pre-populates sys.path via PYTHONPATH
# (and script-dir is sys.path[0]), so conditional guards silently keep the
# wrong order and `import agent` binds agent.py instead of the package.
# CLI_SRC first forces package-style binding; AGENT_DIR stays on path
# (after CLI_SRC) for agent.py's bare sibling imports.
AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
CLI_SRC = os.path.dirname(AGENT_DIR)
for _p in (CLI_SRC, AGENT_DIR):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, CLI_SRC)
sys.path.append(AGENT_DIR)

from agent import agent
assert agent.__name__ == "agent.agent", (
    f"package-style binding broken: got {agent.__name__}")


class TestAgent(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="agent_test_")
        self.orig_settings_file = agent.SETTINGS_FILE
        self.orig_overlay = agent.USER_OVERLAY_SETTINGS
        agent.SETTINGS_FILE = os.path.join(self.tmp_dir, "agent_settings.json")
        agent.USER_OVERLAY_SETTINGS = os.path.join(self.tmp_dir, "overlay_settings.json")
        # Hat-history scans ~/notes/scratch/*/hat_active.json: keep it off live.
        self.orig_scratch = agent.SCRATCH_DIR
        agent.SCRATCH_DIR = os.path.join(self.tmp_dir, "scratch")
        # /auto slash commands flip the real auto gate: keep it off live.
        import agent_auto_base
        self._auto_base = agent_auto_base
        self._orig_state = agent_auto_base.STATE_FILE
        self._orig_fb = agent_auto_base.FALLBACK_STATE_FILE
        agent_auto_base.STATE_FILE = os.path.join(self.tmp_dir,
                                                  "auto_state.json")
        agent_auto_base.FALLBACK_STATE_FILE = os.path.join(self.tmp_dir,
                                                           "auto_state_fb.json")

    def tearDown(self):
        agent.SETTINGS_FILE = self.orig_settings_file
        agent.USER_OVERLAY_SETTINGS = self.orig_overlay
        agent.SCRATCH_DIR = self.orig_scratch
        self._auto_base.STATE_FILE = self._orig_state
        self._auto_base.FALLBACK_STATE_FILE = self._orig_fb
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_load_and_save_settings(self):
        settings = agent.load_settings()
        self.assertIn("model", settings)
        self.assertIn("harness", settings)
        self.assertIn("temperature", settings)

        settings["model"] = "gemini-test-model"
        agent.save_settings(settings)

        loaded = agent.load_settings()
        self.assertEqual(loaded["model"], "gemini-test-model")

    def test_slash_commands(self):
        # /model
        res = agent.execute_slash_command("/model claude-3-5-sonnet")
        self.assertTrue(res["success"])
        self.assertEqual(agent.load_settings()["model"], "claude-3-5-sonnet")

        # /harness writes the managed default, never live hub_config here
        from types import SimpleNamespace
        fake_mgmt = SimpleNamespace(
            get_default_harness=lambda: "muse",
            set_default_harness=lambda name: name,
        )
        with patch.object(agent, "_managed_agent_module",
                          return_value=fake_mgmt):
            res = agent.execute_slash_command("/harness muse")
            self.assertTrue(res["success"])
            self.assertEqual(agent.load_settings()["harness"], "muse")

        # /temp
        res = agent.execute_slash_command("/temp 0.2")
        self.assertTrue(res["success"])
        self.assertEqual(agent.load_settings()["temperature"], 0.2)

        # /temp invalid
        res = agent.execute_slash_command("/temp invalid")
        self.assertFalse(res["success"])

        # /mode
        res = agent.execute_slash_command("/mode architect")
        self.assertTrue(res["success"])
        self.assertEqual(agent.load_settings()["loop_mode"], "architect")

        # /auto
        res = agent.execute_slash_command("/auto on")
        self.assertTrue(res["success"])
        self.assertTrue(agent.load_settings()["auto_facilitated"])

        res = agent.execute_slash_command("/auto off")
        self.assertTrue(res["success"])
        self.assertFalse(agent.load_settings()["auto_facilitated"])

        # /set and /get
        res = agent.execute_slash_command("/set custom_timeout 420")
        self.assertTrue(res["success"])
        self.assertEqual(agent.load_settings()["custom_timeout"], 420)

        res = agent.execute_slash_command("/get custom_timeout")
        self.assertIn("420", res["message"])

        # /history
        res = agent.execute_slash_command("/history")
        self.assertTrue(res["success"])
        self.assertIn("/model claude-3-5-sonnet", res["message"])

        # /reset
        res = agent.execute_slash_command("/reset")
        self.assertTrue(res["success"])
        self.assertEqual(agent.load_settings()["model"], agent.DEFAULT_SETTINGS["model"])

    def test_format_helpers(self):
        self.assertEqual(agent.format_duration(45), "45s")
        self.assertEqual(agent.format_duration(130), "2m 10s")
        self.assertEqual(agent.format_duration(3665), "1h 1m")
        self.assertEqual(agent.format_duration(None), "-")

        self.assertEqual(agent.format_time_ago(None), "-")

    def test_hats_history(self):
        with patch("agent.agent.get_all_runs", return_value=[]):
            hats = agent.get_hat_history()
        self.assertIsInstance(hats, list)
        self.assertGreater(len(hats), 0)
        names = [h["name"] for h in hats]
        self.assertIn("developer", names)
        dev = next(h for h in hats if h["name"] == "developer")
        self.assertIn("class", dev)
        self.assertIn("run_count", dev)

    def test_tool_stats(self):
        with patch("agent.agent.get_tool_calls", return_value=[]):
            stats = agent.get_tool_stats()
        self.assertIn("total_calls", stats)
        self.assertIn("unique_tools", stats)
        self.assertIn("rankings", stats)

    def test_pix_auth_summary(self):
        with patch("agent.agent.find_binary", return_value=None):
            summary = agent.get_pix_auth_summary()
        self.assertIn("active_account", summary)
        self.assertIn("accounts", summary)
        self.assertIn("recommended_account", summary)

    def test_ecosystem_matrix(self):
        matrix = agent.get_ecosystem_matrix()
        self.assertIn("pix", matrix)
        self.assertIn("hat", matrix)
        self.assertIn("auto", matrix)
        self.assertIn("transcript", matrix)
        self.assertTrue(matrix["pix"]["installed"])

    def test_link_run_conversation(self):
        conv_file = os.path.join(self.tmp_dir, "test_convs.json")
        orig_conv = agent.CONVERSATIONS_FILE
        agent.CONVERSATIONS_FILE = conv_file
        try:
            with patch("agent.agent.get_all_runs", return_value=[]):
                ok = agent.link_run_conversation("test-run-123", "conv-uuid-456")
            self.assertTrue(ok)
            data = agent.safe_json_load(conv_file)
            self.assertIn("test-run-123", data)
            self.assertEqual(data["test-run-123"]["conversation_id"], "conv-uuid-456")
        finally:
            agent.CONVERSATIONS_FILE = orig_conv

    def test_check_quota_error(self):
        self.assertTrue(agent.check_quota_error("Error: 429 RESOURCE_EXHAUSTED: quota exceeded"))
        self.assertTrue(agent.check_quota_error("GoogleGenerativeAI: RateLimitError: quota reached"))
        self.assertTrue(agent.check_quota_error("anthropic.RateLimitError: 429 Too Many Requests"))
        self.assertFalse(agent.check_quota_error("Compilation successful. All 42 tests passed."))
        self.assertFalse(agent.check_quota_error(""))

    def test_select_best_account(self):
        with patch("agent.agent.find_binary", return_value=None):
            best = agent.select_best_account()
            if best:
                self.assertIn("account", best)
                self.assertIn("provider", best)
                # Test exclusion of chosen account
                alt = agent.select_best_account(exclude_account=best["account"])
                if alt:
                    self.assertIn("account", alt)

    def test_supervisor_sweep_dry_run(self):
        orig_sup = agent.SUPERVISOR_STATE_FILE
        agent.SUPERVISOR_STATE_FILE = os.path.join(self.tmp_dir, "supervisor.json")
        try:
            with patch("agent.agent.get_all_runs", return_value=[]), \
                 patch("swarm.swarm_supervisor_sweep", return_value=[]):
                res = agent.supervisor_sweep(dry_run=True)
        finally:
            agent.SUPERVISOR_STATE_FILE = orig_sup
        self.assertIn("timestamp", res)
        self.assertIn("active_runs_monitored", res)
        self.assertIn("actions_taken", res)
        self.assertIsInstance(res["actions_taken"], list)

    def test_list_work_orders(self):
        wos = agent.list_work_orders()
        self.assertIsInstance(wos, list)
        self.assertGreater(len(wos), 0)
        first = wos[0]
        self.assertIn("id", first)
        self.assertIn("title", first)
        self.assertIn("status", first)
        self.assertIn("priority", first)

    def test_work_order_dry_run(self):
        wos = agent.list_work_orders()
        if wos:
            wo_id = wos[0]["id"]
            res = agent.run_work_order_step_gated(wo_id, dry_run=True)
            self.assertIn("success", res)
            self.assertTrue(res["dry_run"])
            self.assertIn("steps_total", res)

    def test_detect_tmux_harness(self):
        # PIX_RUN_BIN authoritative.
        self.assertEqual(agent.detect_tmux_harness("pi", "bash"), "pi")
        self.assertEqual(agent.detect_tmux_harness("agy", ""), "agy")
        # Pane command when no env.
        self.assertEqual(agent.detect_tmux_harness("", "muse"), "muse")
        self.assertEqual(agent.detect_tmux_harness(None, "/usr/bin/codex"), "codex")
        # Generic shells fall through to pix (never the socket name).
        self.assertEqual(agent.detect_tmux_harness("", "bash"), "pix")
        self.assertEqual(agent.detect_tmux_harness(None, ""), "pix")
        self.assertEqual(agent.detect_tmux_harness("  ", "sh"), "pix")

    def test_cmd_mcp_tools(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace

        f = io.StringIO()
        args = SimpleNamespace(action="tools", json=True)
        with redirect_stdout(f):
            agent.cmd_mcp(args)

        output = f.getvalue()
        tools_data = json.loads(output)
        self.assertIsInstance(tools_data, list)
        tool_names = [t["name"] for t in tools_data]
        self.assertIn("list_agents", tool_names)
        self.assertIn("spawn_worker", tool_names)
        self.assertIn("restore_agent", tool_names)

    def test_cmd_mcp_status(self):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from unittest.mock import patch

        # Hermetic fixture: stage a registered MCP config under a temp
        # home instead of depending on live ~/.gemini state (absent
        # under the scrubbed guard env, present-but-arbitrary live).
        fake_home = tempfile.mkdtemp(prefix="agent_mcp_")
        cfg_dir = os.path.join(fake_home, ".gemini", "antigravity-cli")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "mcp_config.json"), "w") as fh:
            json.dump({"mcpServers": {"pixos-agent": {"command": "agent"}}},
                      fh)

        f = io.StringIO()
        args = SimpleNamespace(action="status", json=True)
        with patch.object(agent, "REAL_HOME", fake_home):
            with redirect_stdout(f):
                agent.cmd_mcp(args)

        output = f.getvalue()
        status_data = json.loads(output)
        self.assertEqual(status_data["server"], "pixos-agent")
        self.assertEqual(status_data["tools_count"], len(status_data.get("tools", [])))
        self.assertTrue(status_data["tools_count"] >= 22)
        self.assertIn("work_start", status_data.get("tools", []))
        self.assertIn("work_resume", status_data.get("tools", []))
        self.assertIn("work_attach", status_data.get("tools", []))
        self.assertIn("work_handoff", status_data.get("tools", []))
        self.assertIn("work_sync", status_data.get("tools", []))
        self.assertIn("work_rm", status_data.get("tools", []))
        self.assertTrue(status_data["registered_in_antigravity"])


class TestGetTmuxSessions(unittest.TestCase):
    """tmux scan must stay bounded: every spawn carries a short timeout
    and a hung socket degrades to no runs instead of hanging the caller
    (e.g. a GTK menu's open path). No settings fixture needed."""

    def test_uses_timeouts(self):
        from types import SimpleNamespace
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            if "list-sessions" in cmd:
                return SimpleNamespace(
                    returncode=0,
                    stdout="sess1\t1\t1700000000\tsess-id\n")
            return SimpleNamespace(returncode=0, stdout="")

        with tempfile.TemporaryDirectory(prefix="agent_sock_") as sockdir:
            open(os.path.join(sockdir, "agy"), "w").close()
            with patch.object(agent, "TMUX_SOCKET_DIR", sockdir):
                with patch.object(agent.subprocess, "run",
                                  side_effect=fake_run):
                    runs = agent.get_tmux_sessions()
        self.assertTrue(calls)
        for _cmd, kw in calls:
            self.assertIn("timeout", kw)
            self.assertLessEqual(kw["timeout"], 5)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["session"], "sess1")

    def test_survives_timeout(self):
        import subprocess as _sp
        with tempfile.TemporaryDirectory(prefix="agent_sock_") as sockdir:
            open(os.path.join(sockdir, "agy"), "w").close()

            def slow(cmd, **kw):
                raise _sp.TimeoutExpired(cmd, kw.get("timeout", 0))

            with patch.object(agent, "TMUX_SOCKET_DIR", sockdir):
                with patch.object(agent.subprocess, "run", side_effect=slow):
                    self.assertEqual(agent.get_tmux_sessions(), [])


class TestSpawnAutoDefault(unittest.TestCase):
    """WO Stage 4: omitted --auto defaults from the mod+a toggle."""

    def _spawn_out(self, auto, gate_on):
        from types import SimpleNamespace
        import io
        from contextlib import redirect_stdout
        args = SimpleNamespace(
            harness="muse", task="do it", prompt=None, file=None,
            account="main", dir=None, name="w1", hat=None,
            monitor=False, attach=False, auto=auto,
            dry_run=True, json=False,
        )
        buf = io.StringIO()
        with patch.object(agent, "find_binary", return_value="/bin/pix"), \
             patch.object(agent, "is_agent_auto_enabled",
                          return_value=gate_on), \
             redirect_stdout(buf):
            agent.cmd_spawn(args)
        return buf.getvalue()

    def test_omitted_auto_on(self):
        out = self._spawn_out(None, True)
        self.assertIn("Auto/YOLO:    Yes (toggle:ON)", out)
        self.assertIn("--auto", out)

    def test_omitted_auto_off(self):
        out = self._spawn_out(None, False)
        self.assertIn("Auto/YOLO:    No (toggle:OFF)", out)
        self.assertNotIn("--auto", out)

    def test_explicit_auto_overrides_off(self):
        out = self._spawn_out(True, False)
        self.assertIn("Auto/YOLO:    Yes (explicit)", out)
        self.assertIn("--auto", out)

    def test_explicit_no_auto_overrides_on(self):
        out = self._spawn_out(False, True)
        self.assertIn("Auto/YOLO:    No (explicit)", out)
        self.assertNotIn("--auto", out)

    def test_missing_dir_refuses_spawn(self):
        """agent spawn --dir must fail when the path is gone (deleted
        worktree), not launch in the caller's cwd with a phantom prompt."""
        from types import SimpleNamespace
        args = SimpleNamespace(
            harness="muse", task="do it", prompt=None, file=None,
            account="main", dir="/definitely/not/a/real/worktree",
            name="phantom", hat=None, monitor=False, attach=False,
            auto=False, dry_run=True, json=False,
        )
        with patch.object(agent, "find_binary", return_value="/bin/pix"):
            with self.assertRaises(SystemExit):
                agent.cmd_spawn(args)


class TestAgentAutoStatusView(unittest.TestCase):
    def _status_out(self, state):
        import time
        from types import SimpleNamespace
        import io
        from contextlib import redirect_stdout
        args = SimpleNamespace(action="status", json=False)
        buf = io.StringIO()
        with patch("agent_auto.get_auto_state",
                   return_value=state), \
             patch("agent_auto.is_follow_daemon_running",
                   return_value=False), \
             patch("agent.agent.get_all_runs", return_value=[]), \
             redirect_stdout(buf):
            agent.cmd_auto(args)
        return buf.getvalue(), time.time()

    def test_status_shows_pending_nudges_and_goals(self):
        import time
        now = time.time()
        out, _ = self._status_out({
            "enabled": True,
            "pending_nudges": {
                "agy:s1": {"armed_at": int(now) - 90,
                           "session": "s1", "socket": "agy"}},
            "session_goals": {"agy:s1": {"wo": "WO-1"}},
        })
        self.assertIn("Pending Nudges:", out)
        self.assertIn("agy:s1 1m ago", out)
        self.assertIn("Session Goals:", out)
        self.assertIn("agy:s1 -> WO-1", out)

    def test_status_empty_state(self):
        out, _ = self._status_out({"enabled": False})
        self.assertIn("Pending Nudges:", out)
        self.assertIn("Session Goals:", out)
        self.assertIn("None", out)


class TestAgentAutoSyncWiring(unittest.TestCase):
    def test_auto_sync_parses_and_dispatches(self):
        argv = ["agent", "auto", "sync", "bl", "--dry-run", "--json",
               "--push-only"]
        with patch.object(sys, "argv", argv), \
             patch.object(agent, "cmd_auto") as mock_cmd:
            agent.main()
        mock_cmd.assert_called_once()
        args = mock_cmd.call_args[0][0]
        self.assertEqual(args.action, "sync")
        self.assertEqual(args.target, "bl")
        self.assertTrue(args.dry_run)
        self.assertTrue(args.json)
        self.assertTrue(args.push_only)
        self.assertFalse(args.pull_only)

    def test_auto_sync_branch_delegates(self):
        import sys as _sys
        from types import SimpleNamespace
        cli_src = os.path.join(AGENT_DIR, "..")
        cli_src = os.path.normpath(os.path.abspath(cli_src))
        if cli_src not in _sys.path:
            _sys.path.insert(0, cli_src)
        import remote.auto_sync as auto_sync_lib
        args = SimpleNamespace(action="sync", target="zb", push_only=False,
                               pull_only=True, dry_run=True, json=True,
                               once=True, interval=5.0)
        with patch.object(auto_sync_lib, "do_auto_sync") as mock_sync:
            agent.cmd_auto(args)
        mock_sync.assert_called_once()
        sync_args = mock_sync.call_args[0][0]
        self.assertEqual(sync_args.host, "zb")
        self.assertTrue(sync_args.pull_only)
        self.assertTrue(sync_args.dry_run)
        self.assertTrue(sync_args.json)
        self.assertTrue(sync_args.once)
        self.assertEqual(sync_args.interval, 5.0)


class TestInspectAlias(unittest.TestCase):
    def test_inspect_dispatches_to_cmd_show(self):
        argv = ["agent", "inspect", "agy/muse"]
        with patch.object(sys, "argv", argv), \
             patch.object(agent, "cmd_show") as mock_cmd:
            agent.main()
        mock_cmd.assert_called_once()
        self.assertEqual(mock_cmd.call_args[0][0].run_id, "agy/muse")

    def test_show_dispatches_to_cmd_show(self):
        argv = ["agent", "show", "agy/muse"]
        with patch.object(sys, "argv", argv), \
             patch.object(agent, "cmd_show") as mock_cmd:
            agent.main()
        mock_cmd.assert_called_once()
        self.assertEqual(mock_cmd.call_args[0][0].run_id, "agy/muse")


class TestAutoLevelSurfaceCLI(unittest.TestCase):
    """cmd_auto level/surface dispatch against the verified store logic.

    Hermetic: tmp state files redirect both the store and its audit
    log, so the live toggle is never touched.
    """

    def setUp(self):
        import agent_auto_base
        self._base = agent_auto_base
        self.tmp_dir = tempfile.mkdtemp(prefix="agent-cli-lvl-")
        self._orig_state = agent_auto_base.STATE_FILE
        self._orig_fb = agent_auto_base.FALLBACK_STATE_FILE
        agent_auto_base.STATE_FILE = os.path.join(self.tmp_dir,
                                                  "auto_state.json")
        agent_auto_base.FALLBACK_STATE_FILE = os.path.join(self.tmp_dir,
                                                           "auto_state_fb.json")

    def tearDown(self):
        self._base.STATE_FILE = self._orig_state
        self._base.FALLBACK_STATE_FILE = self._orig_fb
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _run(self, **kw):
        from types import SimpleNamespace
        import io
        from contextlib import redirect_stdout
        params = {"json": False, "target": None, "value": None,
                  "socket": None}
        params.update(kw)
        args = SimpleNamespace(**params)
        buf = io.StringIO()
        with redirect_stdout(buf):
            agent.cmd_auto(args)
        return buf.getvalue()

    def test_level_show_and_set_json(self):
        out = json.loads(self._run(action="level", json=True))
        self.assertEqual(out["level"], 0)
        self.assertFalse(out["enabled"])
        out = json.loads(self._run(action="level", target="1", json=True))
        self.assertEqual(out["level"], 1)
        self.assertEqual(out["name"], "approvals")
        self.assertTrue(out["enabled"])
        self.assertIn("invalid auto level",
                      self._run(action="level", target="banana"))

    def test_surface_tmux_roundtrip(self):
        self._run(action="level", target="2")
        out = self._run(action="surface", target="muse/devsess", value="0")
        self.assertIn("pinned to level 0", out)
        shown = json.loads(self._run(action="surface", target="muse/devsess",
                                     json=True))
        self.assertEqual(shown["key"], "muse:devsess")
        self.assertEqual(shown["effective"], 0)
        self.assertEqual(shown["stored"]["level"], 0)
        out = self._run(action="surface", target="muse/devsess",
                        value="clear")
        self.assertIn("cleared", out)
        shown = json.loads(self._run(action="surface", target="muse/devsess",
                                     json=True))
        self.assertEqual(shown["effective"], 2)
        self.assertIsNone(shown["stored"])

    def test_surface_kitty_pin_strictness(self):
        self._run(action="level", target="2")
        out = self._run(action="surface", target="kitty:1", value="0",
                        socket="unix:/tmp/ka.sock")
        self.assertIn("pinned to level 0", out)
        self.assertIn("ka.sock", out)
        unpinned = json.loads(self._run(action="surface", target="kitty:1",
                                        json=True))
        self.assertEqual(unpinned["effective"], 2)
        self.assertEqual(unpinned["stored"]["level"], 0)
        pinned = json.loads(self._run(action="surface", target="kitty:1",
                                      socket="unix:/tmp/ka.sock", json=True))
        self.assertEqual(pinned["effective"], 0)
        self.assertIn("pin not matched",
                      self._run(action="surface", target="kitty:1"))
        self.assertIn("invalid kitty socket pin",
                      self._run(action="surface", target="kitty:1", value="0",
                               socket="muse"))
        self.assertIn("--socket only applies to kitty:N",
                      self._run(action="surface", target="muse/x",
                               socket="unix:/tmp/ka.sock"))
        self.assertIn("no effect on clear",
                      self._run(action="surface", target="kitty:1",
                               value="clear", socket="unix:/tmp/ka.sock"))

    def test_surface_here_uses_cue_pin(self):
        # Facade patch is effective here: cmd_auto is an external
        # consumer of agent_auto, not a package-internal caller.
        self._run(action="level", target="2")
        cued = {"success": True,
                "cued_agent": {"session": "kitty:1", "socket": "window",
                               "kitty_socket": "unix:/tmp/kh.sock"}}
        with patch("agent_auto.cue_active_agent", return_value=cued):
            out = self._run(action="surface", target="here", value="0")
        self.assertIn("pinned to level 0", out)
        self.assertIn("kh.sock", out)
        with patch("agent_auto.cue_active_agent", return_value=cued):
            shown = json.loads(self._run(action="surface", target="here",
                                         socket=None, json=True))
        self.assertEqual(shown["effective"], 0)
        with patch("agent_auto.cue_active_agent", return_value=cued):
            self.assertIn("conflicts",
                          self._run(action="surface", target="here",
                                   socket="unix:/tmp/kh.sock"))
        with patch("agent_auto.cue_active_agent",
                   return_value={"success": False, "message": "nope"}):
            self.assertIn("No agent in focused window",
                          self._run(action="surface", target="here"))

    def test_surface_list_and_clear_all(self):
        self._run(action="level", target="2")
        self._run(action="surface", target="muse/a", value="0")
        self._run(action="surface", target="muse/b", value="1")
        listed = json.loads(self._run(action="surface", json=True))
        self.assertEqual(listed["global"], 2)
        self.assertEqual(set(listed["surfaces"]), {"muse:a", "muse:b"})
        out = self._run(action="surface", value="clear")
        self.assertIn("All surface overrides cleared", out)
        listed = json.loads(self._run(action="surface", json=True))
        self.assertEqual(listed["surfaces"], {})
        self.assertIn("--value needs a surface",
                      self._run(action="surface", value="2"))

    def test_surface_unparseable(self):
        self.assertIn("Unparseable surface",
                      self._run(action="surface", target="bare"))


class TestAgentWork(unittest.TestCase):
    """agent work lifecycle backend (work_* functions + CLI)."""

    def setUp(self):
        import subprocess
        self.tmp = tempfile.mkdtemp(prefix="agent-work-")
        self._old_env = dict(os.environ)
        os.environ["PIXOS_WORKSPACES_FILE"] = os.path.join(
            self.tmp, "workspaces.json")
        os.environ["PIXOS_SESSION"] = "agent-work-self"
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=self.repo,
                       capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "PiX OS Tester"],
                       cwd=self.repo, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "t@pixos.internal"],
                       cwd=self.repo, capture_output=True, check=True)
        with open(os.path.join(self.repo, "README.md"), "w") as f:
            f.write("# work\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.repo,
                       capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.repo,
                       capture_output=True, check=True)
        self._old_cwd = os.getcwd()
        os.chdir(self.repo)
        self._subprocess = subprocess

    def tearDown(self):
        os.chdir(self._old_cwd)
        os.environ.clear()
        os.environ.update(self._old_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_work_start_claims_tree(self):
        res = agent.work_start("w-1", task_id="t-1", hat="coder")
        self.assertTrue(res.get("success"), res)
        self.assertTrue(os.path.isdir(res["path"]))
        self.assertEqual(res["claim"]["task_id"], "t-1")
        self.assertEqual(res["claim"]["hat"], "coder")

    def test_work_status_reports_diffstat_and_claim(self):
        started = agent.work_start("w-2", task_id="t-2")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("x\n")
        # Stage the new file: untracked entries are excluded from
        # diffstat (they inflate files_count while --shortstat ignores
        # them); staged entries are tracked and counted.
        subprocess.run(["git", "add", "feat.txt"], cwd=started["path"],
                       check=True, capture_output=True)
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": False, "status": "idle"}):
            res = agent.work_status("w-2")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res["diffstat"]["files_count"], 1)
        self.assertIsNotNone(res.get("claim"))
        self.assertEqual(res["claim"].get("task_id"), "t-2")

    def test_work_done_promotes_and_releases(self):
        started = agent.work_start("w-3", task_id="t-3")
        self.assertTrue(started.get("success"), started)
        wt_path = started["path"]
        with open(os.path.join(wt_path, "feat.txt"), "w") as f:
            f.write("done\n")
        res = agent.work_done("w-3", target="main", prune=True)
        self.assertTrue(res.get("success"), res)
        self.assertTrue(os.path.exists(
            os.path.join(self.repo, "feat.txt")))
        self.assertFalse(os.path.exists(wt_path))
        rel = res.get("claim_release", {})
        self.assertTrue(rel.get("released"), rel)

    def test_work_resume_refreshes_own_claim(self):
        started = agent.work_start("w-6", task_id="t-6", hat="coder")
        self.assertTrue(started.get("success"), started)
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": False, "status": "idle"}):
            res = agent.work_resume("w-6")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("claim_action"), "refreshed")
        self.assertEqual(res["claim"].get("task_id"), "t-6")
        self.assertIn("diffstat", res)

    def test_work_resume_reclaims_released_tree(self):
        started = agent.work_start("w-7", task_id="t-7")
        self.assertTrue(started.get("success"), started)
        rel = agent.work_release(path=started["path"])
        self.assertTrue(rel.get("success"), rel)
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": False, "status": "idle"}):
            res = agent.work_resume("w-7", task_id="t-7b", hat="reviewer")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("claim_action"), "claimed")
        self.assertEqual(res["claim"].get("task_id"), "t-7b")

    def test_work_resume_refuses_foreign_claim_without_force(self):
        started = agent.work_start("w-8", task_id="t-8")
        self.assertTrue(started.get("success"), started)
        os.environ["PIXOS_SESSION"] = "agent-work-peer"
        try:
            res = agent.work_resume("w-8")
        finally:
            os.environ["PIXOS_SESSION"] = "agent-work-self"
        self.assertFalse(res.get("success"))
        self.assertIn("claimed by", res.get("error", ""))

    def test_work_message_queue_peek_clear(self):
        started = agent.work_start("w-m1", task_id="t-m1")
        self.assertTrue(started.get("success"), started)
        res = agent.work_message(path=started["path"],
                                 message="feat: queued prose")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res["queued"]["chars"], len("feat: queued prose"))
        peek = agent.work_message(path=started["path"])
        self.assertTrue(peek.get("success"), peek)
        self.assertEqual(peek.get("message"), "feat: queued prose")
        clr = agent.work_message(path=started["path"], clear=True)
        self.assertTrue(clr.get("success"), clr)
        self.assertTrue(clr.get("cleared"))
        peek2 = agent.work_message(path=started["path"])
        self.assertIsNone(peek2.get("message"))

    def test_work_message_blank_rejected(self):
        started = agent.work_start("w-m2", task_id="t-m2")
        self.assertTrue(started.get("success"), started)
        res = agent.work_message(path=started["path"], message="  \n ")
        # Blank is treated as peek (no-op), not an error.
        self.assertTrue(res.get("success"), res)
        self.assertIsNone(res.get("message"))

    def test_work_release_with_message_queues(self):
        started = agent.work_start("w-m3", task_id="t-m3")
        self.assertTrue(started.get("success"), started)
        res = agent.work_release(path=started["path"],
                                 message="fix: release prose")
        self.assertTrue(res.get("success"), res)
        self.assertTrue(res["release"].get("released"))
        self.assertEqual(res["queued_message"]["chars"],
                         len("fix: release prose"))
        peek = agent.work_message(path=started["path"])
        self.assertEqual(peek.get("message"), "fix: release prose")

    def test_work_done_with_message_sets_merge_subject(self):
        started = agent.work_start("w-m4", task_id="t-m4")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("done\n")
        res = agent.work_done("w-m4", target="main", prune=True,
                              message="feat: merge prose")
        self.assertTrue(res.get("success"), res)
        log = self._subprocess.run(
            ["git", "log", "--format=%s", "-n", "2"], cwd=self.repo,
            capture_output=True, text=True, check=True)
        self.assertIn("feat: merge prose", log.stdout)

    def test_work_status_exposes_queue_and_grace(self):
        from unittest.mock import patch as _patch
        # work_status probes `tmux has-session` on the default server
        # (live surface); this test owns queue/grace keys only.
        probe = _patch("common.workspaces.get_worktree_agent_status",
                       return_value={"running": False, "status": "idle"})
        probe.start()
        self.addCleanup(probe.stop)
        started = agent.work_start("w-m5", task_id="t-m5")
        self.assertTrue(started.get("success"), started)
        st0 = agent.work_status("w-m5")
        self.assertTrue(st0.get("success"), st0)
        self.assertIsNone(st0.get("queued_message"))
        self.assertIsNone(st0.get("grace_remaining"))
        q = agent.work_message(path=started["path"],
                               message="feat: status prose")
        self.assertTrue(q.get("success"), q)
        st1 = agent.work_status("w-m5")
        self.assertEqual(st1.get("queued_message"), "feat: status prose")
        # Foreign fresh claim on the tree yields a grace countdown.
        # (Release the own claim from work_start first so the peer can
        # take it.)
        rel = agent.work_release(path=started["path"])
        self.assertTrue(rel.get("success"), rel)
        os.environ["PIXOS_SESSION"] = "agent-work-peer"
        try:
            pc = agent.work_claim(path=started["path"], hat="reviewer",
                                  task_id="t-peer")
            self.assertTrue(pc.get("success"), pc)
        finally:
            os.environ["PIXOS_SESSION"] = "agent-work-self"
        st2 = agent.work_status("w-m5")
        # Grace is moot once queued, but the helper still reports the
        # window; both keys must be present and well-typed.
        self.assertIn("grace_remaining", st2)
        agent.work_message(path=started["path"], clear=True)
        st3 = agent.work_status("w-m5")
        self.assertIsNone(st3.get("queued_message"))
        self.assertIsNotNone(st3.get("grace_remaining"))
        self.assertGreater(st3["grace_remaining"], 0)

    def test_work_commit_single_scope(self):
        started = agent.work_start("w-c1", task_id="t-c1", hat="coder")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("scoped\n")
        res = agent.work_commit("w-c1", message="feat(agent): scoped commit")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "committed")
        log = self._subprocess.run(
            ["git", "log", "--format=%B", "-n", "1"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertIn("feat(agent): scoped commit", log.stdout)
        # Attribution trailers ride the commit (Node + Worktree at least).
        self.assertIn("Node:", log.stdout)
        self.assertIn("Worktree: w-c1", log.stdout)

    def test_work_commit_split_two_scopes(self):
        started = agent.work_start("w-c2", task_id="t-c2", hat="coder")
        self.assertTrue(started.get("success"), started)
        for rel in ("cli/src/agent/a.txt", "desktop/clip/b.txt"):
            p = os.path.join(started["path"], rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("x\n")
        q = agent.work_message(path=started["path"],
                               message="feat(agent): agent prose",
                               scope="cli")
        self.assertTrue(q.get("success"), q)
        res = agent.work_commit("w-c2", split="topdir")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "committed-split")
        log = self._subprocess.run(
            ["git", "log", "--format=%s", "-n", "2"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertIn("feat(agent): agent prose", log.stdout)
        peek = agent.work_message(path=started["path"], scope="cli")
        self.assertIsNone(peek.get("message"))

    def test_work_commit_scope_filter(self):
        started = agent.work_start("w-c3", task_id="t-c3")
        self.assertTrue(started.get("success"), started)
        for rel in ("cli/src/agent/a.txt", "desktop/clip/b.txt"):
            p = os.path.join(started["path"], rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("x\n")
        res = agent.work_commit("w-c3", scope="cli", split="topdir")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "committed")
        self.assertEqual(res.get("scope"), "cli")
        # Only agent files committed; clip files stay dirty.
        st = self._subprocess.run(
            ["git", "status", "--porcelain"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertNotIn("cli/src/agent/a.txt", st.stdout)
        self.assertIn("desktop/", st.stdout)

    def test_work_commit_clean_tree(self):
        started = agent.work_start("w-c4", task_id="t-c4")
        self.assertTrue(started.get("success"), started)
        res = agent.work_commit("w-c4")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "clean")

    def test_work_commit_dry_run_commits_nothing(self):
        started = agent.work_start("w-c5", task_id="t-c5")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("dry\n")
        res = agent.work_commit("w-c5", dry_run=True)
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "dry-run")
        cnt = self._subprocess.run(
            ["git", "rev-list", "--count", "HEAD"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertEqual(cnt.stdout.strip(), "1")

    def test_commit_flow_registers(self):
        from common import pixie_flows
        from common import pixie as _px
        self.assertIn("commit", pixie_flows.FLOWS)
        spec = pixie_flows.FLOWS["commit"]
        self.assertIn(_px.CHECKING, spec.stages)
        self.assertIn(_px.DRAFTING, spec.stages)
        self.assertIn(_px.DONE, spec.allowed_settlements)
        self.assertIn(_px.HELD, spec.allowed_settlements)

    def test_run_commit_flow_dry_run(self):
        started = agent.work_start("w-f1", task_id="t-f1")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("flow\n")
        res = agent.run_commit_flow("w-f1", dry_run=True)
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "dry-run")
        from common import pixie as _px
        self.assertIn(_px.CHECKING, res.get("frames", []))
        self.assertIn(_px.DRAFTING, res.get("frames", []))
        self.assertIn(_px.HELD, res.get("frames", []))
        # Dry run commits nothing.
        cnt = self._subprocess.run(
            ["git", "rev-list", "--count", "HEAD"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertEqual(cnt.stdout.strip(), "1")

    def test_run_commit_flow_commits_and_settles_done(self):
        started = agent.work_start("w-f2", task_id="t-f2")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("flow\n")
        res = agent.run_commit_flow("w-f2", message="feat(flow): via pixie")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "committed")
        from common import pixie as _px
        self.assertIn(_px.DONE, res.get("frames", []))
        log = self._subprocess.run(
            ["git", "log", "--format=%s", "-n", "1"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertIn("feat(flow): via pixie", log.stdout)

    def test_run_commit_flow_clean_settles_held(self):
        started = agent.work_start("w-f3", task_id="t-f3")
        self.assertTrue(started.get("success"), started)
        res = agent.run_commit_flow("w-f3")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "clean")
        from common import pixie as _px
        self.assertIn(_px.HELD, res.get("frames", []))
        self.assertNotIn(_px.DONE, res.get("frames", []))

    def test_run_commit_flow_gate_pending_defers(self):
        import sqlite3
        started = agent.work_start("w-f4", task_id="t-f4")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("gated\n")
        db_path = os.path.join(self.tmp, "notify.db")
        os.environ["PIXOS_NOTIFY_DB"] = db_path
        try:
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE agent_messages "
                        "(id INTEGER PRIMARY KEY, target TEXT, "
                        "created_at TEXT)")
            toplevel = self._subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=started["path"], capture_output=True, text=True,
                check=True).stdout.strip()
            con.execute("INSERT INTO agent_messages (target, created_at) "
                        "VALUES (?, datetime('now'))",
                        (f"git:{toplevel}:review",))
            con.commit()
            con.close()
            res = agent.run_commit_flow("w-f4", message="feat: gated")
        finally:
            os.environ.pop("PIXOS_NOTIFY_DB", None)
        self.assertFalse(res.get("success"))
        self.assertEqual(res.get("status"), "gate-pending")
        # Nothing committed; queue untouched.
        cnt = self._subprocess.run(
            ["git", "rev-list", "--count", "HEAD"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertEqual(cnt.stdout.strip(), "1")

    def test_work_tmux_starts_reuses_kills(self):
        import shutil
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed")
        started = agent.work_start("w-t1", task_id="t-t1")
        self.assertTrue(started.get("success"), started)
        res = agent.work_tmux("w-t1")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("session"), "pix-wt-w-t1")
        self.assertFalse(res.get("reused"))
        # Reuse: existing session is NOT recreated.
        res2 = agent.work_tmux("w-t1", cmd="echo should-not-run")
        self.assertTrue(res2.get("success"), res2)
        self.assertTrue(res2.get("reused"))
        # Attach prefers the harness session.
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": False, "status": "idle",
                                  "session": "pixos-agent-w-t1"}):
            att = agent.work_attach("w-t1")
        self.assertTrue(att.get("success"), att)
        self.assertEqual(att.get("via"), "worktree-harness")
        self.assertEqual(att.get("session"), "pix-wt-w-t1")
        # Kill: idempotent.
        k1 = agent.work_tmux("w-t1", kill=True)
        self.assertTrue(k1.get("success"), k1)
        k2 = agent.work_tmux("w-t1", kill=True)
        self.assertTrue(k2.get("success"), k2)

    def test_checkpoint_subject_shape(self):
        self.assertEqual(agent.checkpoint_subject("agent", 3),
                         "chore(agent): sync 3 files")
        self.assertEqual(agent.checkpoint_subject("agent", 1),
                         "chore(agent): sync 1 file")
        subj = agent.checkpoint_subject("", 2, "tp")
        self.assertTrue(subj.startswith("chore:"))
        self.assertNotIn("auto(", subj)

    def test_commit_template_conventional_with_unclaimed(self):
        started = agent.work_start("w-t1", task_id="t-t1")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("x\n")
        agent.work_release(path=started["path"])
        res = agent.work_commit("w-t1")
        self.assertTrue(res.get("success"), res)
        log = self._subprocess.run(
            ["git", "log", "--format=%B", "-n", "1"], cwd=started["path"],
            capture_output=True, text=True, check=True)
        self.assertIn("chore(", log.stdout)
        self.assertNotIn("auto(", log.stdout)
        self.assertIn("Task: unclaimed", log.stdout)
        self.assertIn("Node:", log.stdout)

    def test_pool_status_counts(self):
        self.assertEqual(agent.POOL_WARN_AT, 8)
        self.assertEqual(agent.POOL_MAX, 12)
        st = agent.pool_status(self.repo)
        self.assertEqual(st["count"], 0)
        self.assertFalse(st["warn"])
        self.assertFalse(st["full"])
        agent.work_start("w-p1")
        st = agent.pool_status(self.repo)
        self.assertEqual(st["count"], 1)

    def test_work_start_pool_cap(self):
        from unittest.mock import patch as _patch
        with _patch.object(agent, "POOL_MAX", 1):
            with _patch.object(agent, "POOL_WARN_AT", 1):
                r1 = agent.work_start("w-cap1")
                self.assertTrue(r1.get("success"), r1)
                r2 = agent.work_start("w-cap2")
                self.assertFalse(r2.get("success"))
                self.assertIn("pool full", r2.get("error", ""))
                r3 = agent.work_start("w-cap3", force=True)
                self.assertTrue(r3.get("success"), r3)

    def test_work_reap_dry_run(self):
        started = agent.work_start("w-r1", task_id="t-r1")
        self.assertTrue(started.get("success"), started)
        res = agent.work_reap(dry_run=True)
        self.assertTrue(res.get("success"), res)
        self.assertIn("pool", res)
        self.assertTrue(os.path.isdir(started["path"]))

    def test_work_reap_never_prunes_locked(self):
        import subprocess as _sp
        from common import workspaces as _ws
        top = _ws.repo_toplevel(self.repo)
        pool = _ws.worktree_pool_dir(__import__("pathlib").Path(top))
        wt = pool / "w-lock"
        _sp.run(["git", "worktree", "add", str(wt), "-b", "wt/w-lock"],
                cwd=top, capture_output=True, check=True)
        _sp.run(["git", "worktree", "lock", str(wt)],
                cwd=top, capture_output=True)
        _sp.run(["git", "merge", "--ff-only", "wt/w-lock"],
                cwd=self.repo, capture_output=True)
        res = agent.work_reap(repo=self.repo)
        self.assertTrue(res.get("success"), res)
        self.assertTrue(wt.is_dir(), "locked tree must survive reap")
        slugs = [p.get("slug") for p in res.get("pruned", [])]
        self.assertNotIn("w-lock", slugs)
        _sp.run(["git", "worktree", "unlock", str(wt)],
                cwd=top, capture_output=True)
        _sp.run(["git", "worktree", "remove", "--force", str(wt)],
                cwd=top, capture_output=True)

    def test_render_fleet_groups_by_node(self):
        from agent import agent as _ag
        rows = [
            {"slug": "a", "branch": "wt/a", "node": "tp",
             "in_pool": True,
             "claim": {"session": "s1", "task_id": "7", "hat": "dev",
                       "live": True},
             "diffstat": {"files_count": 3},
             "agent": {"running": True}},
            {"slug": "b", "branch": "wt/b", "node": "bl"},
        ]
        lines = _ag.render_fleet(rows)
        self.assertIn("== tp :: pool (1) ==", lines)
        # Non-pool rows collapse to a per-node count, not full lines.
        self.assertTrue(any("non-pool checkouts" in ln for ln in lines))
        self.assertTrue(any("bl: 1" in ln for ln in lines))
        self.assertTrue(any("a wt/a [7/dev live] ~3 files" in ln and
                            ln.rstrip().endswith("●") for ln in lines))
        self.assertFalse(any(ln.strip().startswith("b wt/b")
                             for ln in lines))

    def test_work_fleet_local_only(self):
        started = agent.work_start("w-fl1", task_id="t-fl")
        self.assertTrue(started.get("success"), started)
        res = agent.work_fleet(repo=self.repo)
        self.assertTrue(res.get("success"), res)
        slugs = [w.get("slug") for w in res.get("worktrees", [])]
        self.assertIn("w-fl1", slugs)
        self.assertIn("tp", res.get("nodes", []))
        self.assertTrue(any("w-fl1" in ln
                            for ln in res.get("human_lines", [])))

    def test_fleet_tasks_view(self):
        s1 = agent.work_start("w-tk1", task_id="t-shared")
        self.assertTrue(s1.get("success"), s1)
        s2 = agent.work_start("w-tk2", task_id="t-shared")
        self.assertTrue(s2.get("success"), s2)
        res = agent.work_fleet(repo=self.repo)
        self.assertTrue(res.get("success"), res)
        self.assertIn("t-shared", res.get("tasks", {}))
        slugs = [m["slug"] for m in res["tasks"]["t-shared"]]
        self.assertIn("w-tk1", slugs)
        self.assertIn("w-tk2", slugs)

    def test_fleet_shows_next_message(self):
        started = agent.work_start("w-n1", task_id="t-n1")
        self.assertTrue(started.get("success"), started)
        q = agent.work_message(path=started["path"],
                               message="feat(x): queued prose")
        self.assertTrue(q.get("success"), q)
        res = agent.work_fleet(repo=self.repo)
        self.assertTrue(res.get("success"), res)
        row = next((w for w in res.get("worktrees", [])
                    if w.get("slug") == "w-n1"), None)
        self.assertIsNotNone(row)
        self.assertEqual(row.get("next_message", {}).get("source"), "queued")
        self.assertTrue(any("next: [queued]" in ln
                            for ln in res.get("human_lines", [])))

    def test_work_tmux_unknown_worktree(self):
        res = agent.work_tmux("no-such-tree")
        self.assertFalse(res.get("success"))
        self.assertIn("not found", res.get("error", ""))

    def test_work_commit_unknown_scope_errors(self):
        started = agent.work_start("w-c6", task_id="t-c6")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("x\n")
        res = agent.work_commit("w-c6", scope="nope", split="domain")
        self.assertFalse(res.get("success"))
        self.assertIn("no changes in scope", res.get("error", ""))

    def test_work_attach_reports_no_session(self):
        started = agent.work_start("w-9", task_id="t-9")
        self.assertTrue(started.get("success"), started)
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": False, "status": "idle",
                                  "session": "pixos-agent-w-9"}), \
             _patch.object(agent, "get_all_runs", return_value=[]):
            res = agent.work_attach("w-9")
        self.assertFalse(res.get("success"))
        self.assertIn("no live agent session", res.get("error", ""))

    def test_work_attach_prefers_worktree_agent_session(self):
        started = agent.work_start("w-10", task_id="t-10")
        self.assertTrue(started.get("success"), started)
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": True, "status": "running",
                                  "session": "pixos-agent-w-10"}):
            res = agent.work_attach("w-10")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("session"), "pixos-agent-w-10")
        self.assertEqual(res.get("via"), "worktree-agent")

    def test_work_attach_falls_back_to_run_cwd(self):
        started = agent.work_start("w-11", task_id="t-11")
        self.assertTrue(started.get("success"), started)
        run = {"run_id": "r-1", "session": "sess-1", "socket": "muse",
               "cwd": started["path"], "is_live": True}
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": False, "status": "idle",
                                  "session": "pixos-agent-w-11"}), \
             _patch.object(agent, "get_all_runs", return_value=[run]):
            res = agent.work_attach("w-11")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("session"), "sess-1")
        self.assertEqual(res.get("socket"), "muse")
        self.assertEqual(res.get("via"), "run-cwd")

    def test_work_cli_json_resume(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf), patch(
                "sys.argv", ["agent", "work", "start", "w-12",
                             "--task", "t-12", "--json"]):
            with self.assertRaises(SystemExit) as ctx:
                agent.main()
        self.assertEqual(ctx.exception.code, 0)
        buf2 = io.StringIO()
        from unittest.mock import patch as _patch
        with _patch("common.workspaces.get_worktree_agent_status",
                    return_value={"running": False, "status": "idle"}), \
             patch("sys.stdout", buf2), patch(
                "sys.argv", ["agent", "work", "resume", "w-12", "--json"]):
            with self.assertRaises(SystemExit) as ctx2:
                agent.main()
        self.assertEqual(ctx2.exception.code, 0)
        data = json.loads(buf2.getvalue())
        self.assertTrue(data.get("success"), data)
        self.assertEqual(data.get("claim_action"), "refreshed")

    def test_work_rm_removes_tree_and_releases(self):
        started = agent.work_start("w-13", task_id="t-13")
        self.assertTrue(started.get("success"), started)
        wt_path = started["path"]
        res = agent.work_rm("w-13", force=True, delete_branch=True)
        self.assertTrue(res.get("success"), res)
        self.assertFalse(os.path.exists(wt_path))
        self.assertTrue(res.get("branch_deleted"))
        from common import workspaces as ws
        self.assertIsNone(ws.claim_for(wt_path))

    def test_work_rm_requires_slug(self):
        res = agent.work_rm("")
        self.assertFalse(res.get("success"))
        self.assertIn("required", res.get("error", ""))

    def test_work_rm_refuses_dirty_without_force(self):
        started = agent.work_start("w-14", task_id="t-14")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "dirty.txt"), "w") as f:
            f.write("dirty\n")
        res = agent.work_rm("w-14")
        self.assertFalse(res.get("success"))
        self.assertTrue(os.path.exists(started["path"]))

    def test_work_handoff_requires_target(self):
        started = agent.work_start("w-15", task_id="t-15")
        self.assertTrue(started.get("success"), started)
        res = agent.work_handoff("w-15", "")
        self.assertFalse(res.get("success"))
        self.assertIn("target host", res.get("error", ""))

    def test_work_handoff_transfers_with_mocked_remote(self):
        from unittest.mock import MagicMock, patch as _patch
        started = agent.work_start("w-16", task_id="t-16", hat="coder")
        self.assertTrue(started.get("success"), started)
        with open(os.path.join(started["path"], "feat.txt"), "w") as f:
            f.write("handoff me\n")
        orig_run = self._subprocess.run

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
                m.stdout = "OK"
                m.stderr = ""
                return m
            return orig_run(cmd, *args, **kwargs)

        with _patch("subprocess.run") as mock_sub:
            mock_sub.side_effect = sub_handler
            res = agent.work_handoff("w-16", "peer-node", hat="coder")
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("target_host"), "peer-node")
        self.assertEqual(res.get("slug"), "w-16")
        from common import workspaces as ws
        entry = ws.load_registry().get("claims", {}).get(started["path"])
        self.assertIsNotNone(entry)
        self.assertEqual(entry.get("state"), "transferred")

    def test_work_sync_reports_per_node_with_mocked_remote(self):
        from unittest.mock import MagicMock, patch as _patch
        started = agent.work_start("w-17", task_id="t-17")
        self.assertTrue(started.get("success"), started)
        orig_run = self._subprocess.run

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

        with _patch("subprocess.run") as mock_sub:
            mock_sub.side_effect = sub_handler
            res = agent.work_sync("w-17", targets=["peer-node"])
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("nodes"), {"peer-node": "IN_SYNC"})
        # Lease stays local: claim untouched, tree intact.
        from common import workspaces as ws
        entry = ws.claim_for(started["path"])
        self.assertIsNotNone(entry)
        self.assertNotEqual(entry.get("state"), "transferred")
        self.assertTrue(os.path.isdir(started["path"]))

    def test_work_cli_json_handoff_sync_rm(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf), patch(
                "sys.argv", ["agent", "work", "start", "w-18",
                             "--task", "t-18", "--json"]):
            with self.assertRaises(SystemExit) as ctx:
                agent.main()
        self.assertEqual(ctx.exception.code, 0)
        buf2 = io.StringIO()
        with patch("sys.stdout", buf2), patch(
                "sys.argv", ["agent", "work", "rm", "w-18",
                             "--force", "--json"]):
            with self.assertRaises(SystemExit) as ctx2:
                agent.main()
        self.assertEqual(ctx2.exception.code, 0)
        data = json.loads(buf2.getvalue())
        self.assertTrue(data.get("success"), data)

    def test_work_claim_release_roundtrip(self):
        claimed = agent.work_claim(hat="reviewer", task_id="t-4")
        self.assertTrue(claimed.get("success"), claimed)
        released = agent.work_release()
        self.assertTrue(released.get("success"), released)
        self.assertTrue(released["release"].get("released"))

    def test_work_cli_json_start_list(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf), patch(
                "sys.argv", ["agent", "work", "start", "w-5",
                             "--task", "t-5", "--json"]):
            with self.assertRaises(SystemExit) as ctx:
                agent.main()
        self.assertEqual(ctx.exception.code, 0)
        res = json.loads(buf.getvalue())
        self.assertTrue(res.get("success"), res)
        buf2 = io.StringIO()
        with patch("sys.stdout", buf2), patch(
                "sys.argv", ["agent", "work", "list", "--json"]):
            with self.assertRaises(SystemExit) as ctx2:
                agent.main()
        self.assertEqual(ctx2.exception.code, 0)
        data = json.loads(buf2.getvalue())
        slugs = [w.get("slug") for w in data["worktrees"]]
        self.assertIn("w-5", slugs)


class TestAgentHints(unittest.TestCase):
    def _stderr_of(self, argv):
        buf = io.StringIO()
        with patch("sys.stderr", buf), patch("sys.argv", ["agent"] + argv):
            with self.assertRaises(SystemExit) as ctx:
                agent.main()
        self.assertEqual(ctx.exception.code, 2)
        return buf.getvalue()

    def test_subcommand_typo_guesses(self):
        err = self._stderr_of(["swram"])
        self.assertIn("Did you mean", err)
        self.assertIn("swarm", err)

    def test_subcommand_typo_guesses_multi(self):
        err = self._stderr_of(["attch"])
        self.assertIn("Did you mean", err)
        self.assertIn("attach", err)


class TestRecycleTrash(unittest.TestCase):
    """Recycle (suspend) vs trash (retire) lifecycle."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="agent_recycle_test_")
        self.addCleanup(shutil.rmtree, self.tmp_dir, True)
        self.recycle_patcher = patch.object(
            agent, "RECYCLE_DIR", os.path.join(self.tmp_dir, "recycled"))
        self.recycle_patcher.start()
        self.addCleanup(self.recycle_patcher.stop)
        # Hermetic stop markers: trash_run marks user-stopped sessions
        # via restore.topology, whose default file is live state
        # (~/.local/share/pixos/...). Redirect to tmp for the class.
        from restore import topology as _topo
        self._markers_patcher = patch.object(
            _topo, "STOPPED_MARKERS_FILE",
            _topo.Path(self.tmp_dir) / "agent-restore-stopped.json")
        self._markers_patcher.start()
        self.addCleanup(self._markers_patcher.stop)

    def _target(self, **kw):
        base = {"run_id": "run-1", "session": "sess-1", "socket": "muse",
                "pid": None, "harness": "muse", "hat": "developer",
                "conversation_id": "conv-1", "task_id": "",
                "worktree": "", "cwd": ""}
        base.update(kw)
        return base

    def test_process_tree_pids_includes_children(self):
        proc = __import__("subprocess").Popen(
            ["sleep", "30"], stdout=__import__("subprocess").DEVNULL,
            stderr=__import__("subprocess").DEVNULL)
        self.addCleanup(proc.kill)
        try:
            pids = agent._process_tree_pids(os.getpid())
        finally:
            proc.terminate()
        self.assertIn(os.getpid(), pids)
        self.assertIn(proc.pid, pids)

    def test_recycle_freezes_tree_and_writes_manifest(self):
        target = self._target(pid=os.getpid())
        fake_cg = os.path.join(self.tmp_dir, "recycled-run-1")
        os.makedirs(fake_cg)
        with open(os.path.join(fake_cg, "cgroup.procs"), "w") as f:
            f.write("111\n222\n333\n")
        with patch.object(agent, "get_all_runs", return_value=[target]), \
             patch.object(agent, "get_tmux_sessions", return_value=[]), \
             patch.object(agent, "_freeze_tree_cgroup",
                          return_value=fake_cg), \
             patch("common.run_ledger.record_suspend", create=True) as rec, \
             patch("sys.stdout", io.StringIO()):
            with patch.object(agent, "_own_cgroup_path",
                              return_value="/sys/fs/cgroup/home"):
                self.assertTrue(agent.recycle_run("run-1"))
        manifest_path = os.path.join(self.tmp_dir, "recycled", "run-1.json")
        self.assertTrue(os.path.isfile(manifest_path))
        with open(manifest_path) as f:
            manifest = json.load(f)
        self.assertEqual(manifest["session"], "sess-1")
        self.assertEqual(manifest["socket"], "muse")
        self.assertEqual(manifest["method"], "cgroup-freezer")
        self.assertEqual(manifest["tree_size"], 3)
        rec.assert_called_once()

    def test_recycle_falls_back_to_sigstop(self):
        target = self._target(pid=os.getpid())
        with patch.object(agent, "get_all_runs", return_value=[target]), \
             patch.object(agent, "get_tmux_sessions", return_value=[]), \
             patch.object(agent, "_freeze_tree_cgroup", return_value=None), \
             patch.object(agent, "_signal_tree", return_value=2) as sig, \
             patch("common.run_ledger.record_suspend", create=True), \
             patch("sys.stdout", io.StringIO()):
            self.assertTrue(agent.recycle_run("run-1"))
        sig.assert_called_with(os.getpid(), 19)  # SIGSTOP whole tree
        with open(os.path.join(self.tmp_dir, "recycled", "run-1.json")) as f:
            manifest = json.load(f)
        self.assertEqual(manifest["method"], "sigstop-tree")

    def test_recycle_unknown_run_fails(self):
        with patch.object(agent, "get_all_runs", return_value=[]), \
             patch.object(agent, "get_tmux_sessions", return_value=[]), \
             patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit):
                agent.recycle_run("nope")

    def test_resume_recycled_thaws_and_clears(self):
        fake_cg = os.path.join(self.tmp_dir, "recycled-run-1")
        os.makedirs(fake_cg)
        manifest = {"run_id": "run-1", "session": "sess-1", "socket": "",
                    "roots": [123456], "worktree": "", "method": "cgroup-freezer",
                    "cgroup": fake_cg, "home_cgroup": "/sys/fs/cgroup/home",
                    "tree_size": 2}
        agent._write_recycle_manifest("run-1", manifest)
        with patch.object(agent, "_thaw_tree_cgroup",
                          return_value=True) as thaw, \
             patch("common.run_ledger.record_resume", create=True) as rec, \
             patch("sys.stdout", io.StringIO()):
            self.assertTrue(agent._resume_recycled("run-1", manifest))
        thaw.assert_called_once_with(fake_cg, "/sys/fs/cgroup/home")
        self.assertFalse(os.path.isfile(
            os.path.join(self.tmp_dir, "recycled", "run-1.json")))
        rec.assert_called_once_with("run-1")

    def test_resume_recycled_sigcont_fallback(self):
        manifest = {"run_id": "run-1", "session": "sess-1", "socket": "",
                    "roots": [123456], "worktree": "", "method": "sigstop-tree",
                    "cgroup": "", "tree_size": 2}
        agent._write_recycle_manifest("run-1", manifest)
        with patch.object(agent, "_signal_tree", return_value=2) as sig, \
             patch("common.run_ledger.record_resume", create=True), \
             patch("sys.stdout", io.StringIO()):
            self.assertTrue(agent._resume_recycled("run-1", manifest))
        sig.assert_called_with(123456, 18)  # SIGCONT whole tree

    def test_resume_falls_through_to_recycled(self):
        manifest = {"run_id": "run-1", "session": "sess-1", "socket": "",
                    "roots": [424242], "worktree": ""}
        agent._write_recycle_manifest("run-1", manifest)
        with patch.object(agent, "get_all_runs", return_value=[]), \
             patch.object(agent, "get_tmux_sessions", return_value=[]), \
             patch.object(agent, "_signal_tree", return_value=1), \
             patch("common.run_ledger.record_resume", create=True), \
             patch("sys.stdout", io.StringIO()):
            self.assertTrue(agent.resume_run("run-1"))

    def test_trash_kills_prunes_and_marks(self):
        worktree = os.path.join(self.tmp_dir, "wt-run-1")
        os.makedirs(worktree)
        with open(os.path.join(worktree, "f.txt"), "w") as f:
            f.write("x")
        target = self._target(pid=None, socket="pty", worktree=worktree)
        with patch.object(agent, "get_all_runs", return_value=[target]), \
             patch("common.run_ledger.record_trash", create=True) as rec, \
             patch("sys.stdout", io.StringIO()):
            self.assertTrue(agent.trash_run("run-1"))
        self.assertFalse(os.path.isdir(worktree))
        rec.assert_called_once()
        self.assertIn("pruned", rec.call_args.kwargs.get("summary", ""))

    def test_trash_keep_worktree_skips_prune(self):
        worktree = os.path.join(self.tmp_dir, "wt-run-2")
        os.makedirs(worktree)
        target = self._target(run_id="run-2", session="sess-2",
                              pid=None, socket="pty", worktree=worktree)
        with patch.object(agent, "get_all_runs", return_value=[target]), \
             patch("common.run_ledger.record_trash", create=True), \
             patch("sys.stdout", io.StringIO()):
            self.assertTrue(agent.trash_run("run-2", keep_worktree=True))
        self.assertTrue(os.path.isdir(worktree))

    def test_trash_recycled_only_manifest(self):
        manifest = {"run_id": "run-9", "session": "sess-9", "socket": "pty",
                    "roots": [], "worktree": ""}
        agent._write_recycle_manifest("run-9", manifest)
        with patch.object(agent, "get_all_runs", return_value=[]), \
             patch("common.run_ledger.record_trash", create=True), \
             patch("sys.stdout", io.StringIO()):
            self.assertTrue(agent.trash_run("run-9"))
        self.assertFalse(os.path.isfile(
            os.path.join(self.tmp_dir, "recycled", "run-9.json")))


    def test_safe_json_dump_cleans_tmp_on_replace_failure(self):
        path = os.path.join(self.tmp_dir, "state.json")
        with open(path, "w") as f:
            json.dump({"old": True}, f)
        with patch.object(agent.os, "replace",
                          side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                agent.safe_json_dump(path, {"new": True})
        leftovers = [f for f in os.listdir(self.tmp_dir)
                     if f.startswith("state.json.tmp.")]
        self.assertEqual(leftovers, [])
        self.assertEqual(json.load(open(path)), {"old": True})

    def test_supervisor_daemon_backs_off_on_repeated_errors(self):
        sleeps = []
        calls = {"n": 0}

        def sweep(dry_run=False):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise RuntimeError("boom")
            return {"actions_taken": []}

        def fake_sleep(s):
            sleeps.append(s)
            if calls["n"] > 3:
                raise KeyboardInterrupt()

        with patch.object(agent, "supervisor_sweep", side_effect=sweep), \
             patch.object(agent.time, "sleep", side_effect=fake_sleep), \
             patch("sys.stdout", io.StringIO()), \
             patch("sys.stderr", io.StringIO()):
            agent.run_supervisor_daemon(interval=10)
        self.assertEqual(sleeps[:3], [10, 20, 40])
        # Clean sweep after errors resets to base interval
        self.assertEqual(sleeps[3], 10)

    def test_deferral_reason_blocks_idle_shell_and_allows_agent_fallback(self):
        from unittest.mock import MagicMock

        def fake_run_shell(argv, **kwargs):
            if "display-message" in argv:
                return MagicMock(returncode=0, stdout="zsh\n")
            raise AssertionError("capture-pane should not run when foreground is idle shell")

        with patch.object(agent.subprocess, "run", side_effect=fake_run_shell):
            reason = agent._deferral_reason_if_pane_active(
                "/tmp/sock", "s1", {"harness": "agy"},
                lambda d: {"status": "incomplete"},
            )
        self.assertIn("idle shell (zsh)", reason)

        def fake_run_fail_fg(argv, **kwargs):
            if "display-message" in argv:
                return MagicMock(returncode=1, stdout="")
            return MagicMock(returncode=0, stdout="> \n")

        with patch.object(agent.subprocess, "run", side_effect=fake_run_fail_fg):
            reason2 = agent._deferral_reason_if_pane_active(
                "/tmp/sock", "s1", {"harness": "agy"},
                lambda d: {"status": "incomplete"},
            )
        self.assertIsNone(reason2)


if __name__ == "__main__":
    unittest.main()

