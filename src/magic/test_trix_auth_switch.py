#!/usr/bin/env python3
"""Unit tests for trix in-place pix auth switch + conversation resume."""

import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

_MAGIC_DIR = os.path.dirname(os.path.abspath(__file__))
_SRC_DIR = os.path.normpath(os.path.join(_MAGIC_DIR, ".."))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from magic import trix_auth_switch as tas
from magic import tree_navigator as tn
from magic.trix_columns import sort_session_groups


class TestTrixAuthSwitchHelpers(unittest.TestCase):
    def test_resolve_harness_from_sources(self):
        self.assertEqual(
            tas.resolve_harness_for_target({"run_meta": {"bin": "claude"}}),
            "claude",
        )
        self.assertEqual(
            tas.resolve_harness_for_target({"socket": "agy", "session": "agy-1"}),
            "agy",
        )
        self.assertEqual(
            tas.resolve_harness_for_target(
                {"socket": "default", "session": "work"},
                tmux_env={"PIX_RUN_BIN": "muse"},
            ),
            "muse",
        )
        self.assertEqual(
            tas.resolve_harness_for_target(
                {"socket": "default", "command": "codex --full-auto"}
            ),
            "codex",
        )

    def test_resolve_provider_and_cycle_accounts(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(
                {
                    "accounts": {
                        "acct-a": {"antigravity": {"key": "k1"}},
                        "acct-b": {"antigravity": {"key": "k2"}},
                        "acct-c": {"antigravity": {"key": "k3"}},
                        "solo": {"anthropic": {"key": "k4"}},
                    },
                    "active": {"antigravity": "acct-a", "anthropic": "solo"},
                },
                tf,
            )
            keys_path = tf.name
        try:
            prov, cur, nxt, code = tas.resolve_provider_and_next_account(
                "agy", current_account="acct-a", keys_file=keys_path
            )
            self.assertEqual((prov, cur, nxt, code), ("antigravity", "acct-a", "acct-b", "ok"))

            # Wrap-around
            prov, cur, nxt, code = tas.resolve_provider_and_next_account(
                "agy", current_account="acct-c", keys_file=keys_path
            )
            self.assertEqual((prov, cur, nxt, code), ("antigravity", "acct-c", "acct-a", "ok"))

            # Single account
            prov, cur, nxt, code = tas.resolve_provider_and_next_account(
                "claude", current_account="solo", keys_file=keys_path
            )
            self.assertEqual((prov, cur, nxt, code), ("anthropic", "solo", None, "single_account"))

            # Verify no accounts
            prov, cur, nxt, code = tas.resolve_provider_and_next_account(
                "grok", keys_file=keys_path
            )
            self.assertEqual((prov, cur, nxt, code), ("xai", "", None, "no_accounts"))
        finally:
            os.unlink(keys_path)

    def test_weighted_quota_and_ranked_accounts_top_most_available(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(
                {
                    "accounts": {
                        "acct-low": {"antigravity": {"key": "k1"}},
                        "acct-best": {"antigravity": {"key": "k2"}},
                        "acct-dead": {"antigravity": {"key": "k3"}},
                    },
                    "active": {"antigravity": "acct-low"},
                },
                tf,
            )
            keys_path = tf.name

        snap = {
            "agy": {
                "acct-low": {
                    "groups": {
                        "GEMINI MODELS": {
                            "five_hour_remaining": 10.0,
                            "weekly_remaining": 80.0,
                            "five_hour_refreshes_in": "1h 10m",
                        }
                    }
                },
                "acct-best": {
                    "groups": {
                        "GEMINI MODELS": {
                            "five_hour_remaining": 90.0,
                            "weekly_remaining": 70.0,
                            "five_hour_refreshes_in": "4h 30m",
                        }
                    }
                },
                "acct-dead": {
                    "groups": {
                        "GEMINI MODELS": {
                            "five_hour_remaining": 0.0,
                            "weekly_remaining": 95.0,
                        }
                    }
                },
            }
        }
        try:
            prov, cur, opts, code = tas.get_ranked_accounts_with_usage(
                "agy", current_account="acct-low", keys_file=keys_path, snapshot=snap
            )
            self.assertEqual(prov, "antigravity")
            self.assertEqual(cur, "acct-low")
            self.assertEqual(code, "ok")
            # Top option must be acct-best (0.65*90 + 0.35*70 = 83.0)
            self.assertEqual([o["account"] for o in opts], ["acct-best", "acct-low", "acct-dead"])
            self.assertAlmostEqual(opts[0]["weighted_score"], 83.0, places=2)
            self.assertTrue(opts[2]["is_exhausted"])
        finally:
            os.unlink(keys_path)

    def test_harness_usage_module_loads(self):
        hu = tas._load_harness_usage_module()
        self.assertIsNotNone(hu)
        self.assertTrue(hasattr(hu, "agy_snapshot"))
        self.assertTrue(hasattr(hu, "muse_snapshot"))

    def test_conversation_exists_agy_rejects_unknown(self):
        self.assertFalse(tas.conversation_exists("agy", __import__("uuid").uuid4().hex))
        self.assertFalse(tas.conversation_exists("agy", None))
        self.assertTrue(tas.conversation_exists("pi", "anything"))  # unverifiable: trust

    def test_central_registry_logs_misses_and_fails_fresh(self):
        import tempfile as _tf
        from agent.harnesses import conversations as conv
        with _tf.TemporaryDirectory() as home, patch.dict(os.environ, {"REAL_HOME": home}):
            self.assertIsNone(conv.resolve("muse", "99999999-0000-0000-0000-000000000000", "t"))
            self.assertIsNone(conv.resolve("agy", None, "t"))
            self.assertEqual(conv.resolve("pi", "abc", "t"), "abc")  # unverifiable: trust
            misses = conv.conversation_misses()
            self.assertEqual([m["reason"] for m in misses], ["not_found", "no_id"])
            self.assertEqual(len(conv.conversation_misses("muse")), 1)
            self.assertEqual(conv.norm("claude-code"), "claude")

    def test_muse_and_claude_resolve_against_their_stores(self):
        import tempfile as _tf
        with _tf.TemporaryDirectory() as home:
            sid = "11111111-2222-3333-4444-555555555555"
            d = os.path.join(home, ".local", "share", "muse", "sessions", "2026", "11", "16", sid)
            os.makedirs(d)
            open(os.path.join(d, "session.jsonl"), "w").close()
            pj = os.path.join(home, ".claude", "projects", "proj")
            os.makedirs(pj)
            open(os.path.join(pj, f"{sid}.jsonl"), "w").close()
            from agent.harnesses.flows import muse as _m
            from pathlib import Path as _P
            with patch.dict(os.environ, {"REAL_HOME": home}), \
                 patch.object(_m, "SESSIONS_DIR", _P(home) / ".local/share/muse/sessions"):
                self.assertEqual(tas.resolve_conversation("muse", sid), sid)
                self.assertIsNone(tas.resolve_conversation("muse", "99999999-0000-0000-0000-000000000000"))
                self.assertEqual(tas.resolve_conversation("claude", sid), sid)
                self.assertIsNone(tas.resolve_conversation("claude", "99999999-0000-0000-0000-000000000000"))

    def test_resolve_agy_conversation_maps_trajectory_id(self):
        import tempfile as _tf
        with _tf.TemporaryDirectory() as home:
            cdir = os.path.join(home, ".gemini", "antigravity-cli", "conversations")
            os.makedirs(cdir)
            with open(os.path.join(cdir, "aaaa1111-0000-0000-0000-000000000000.db"), "wb") as fh:
                fh.write(b"xx trajectory 2be789fc-4a48-4672-8b67-b868c31d587f yy")
            with patch.dict(os.environ, {"REAL_HOME": home}):
                self.assertEqual(
                    tas.resolve_agy_conversation("2be789fc-4a48-4672-8b67-b868c31d587f"),
                    "aaaa1111-0000-0000-0000-000000000000")
                self.assertEqual(
                    tas.resolve_agy_conversation("aaaa1111-0000-0000-0000-000000000000"),
                    "aaaa1111-0000-0000-0000-000000000000")
                self.assertIsNone(tas.resolve_agy_conversation("bbbb2222-0000-0000-0000-000000000000"))

    def test_build_resume_args_per_harness(self):
        self.assertEqual(tas.build_resume_args("agy", "cid-1"), ["--conversation", "cid-1"])
        self.assertEqual(tas.build_resume_args("claude", "cid-2"), ["--resume", "cid-2"])
        self.assertEqual(tas.build_resume_args("codex", "cid-3"), ["resume", "cid-3"])
        self.assertEqual(tas.build_resume_args("muse", "cid-4"), ["--conversation", "cid-4"])
        self.assertEqual(tas.build_resume_args("pi", "cid-5"), ["--session", "cid-5", "--continue"])
        self.assertEqual(tas.build_resume_args("opencode", "cid-6"), ["attach", "cid-6"])
        self.assertEqual(tas.build_resume_args("grok", "cid-7"), ["--resume", "cid-7"])

        # Fallback when conversation ID is unknown
        self.assertEqual(tas.build_resume_args("agy", None), [])
        self.assertEqual(tas.build_resume_args("codex", None), [])

    def test_build_pix_respawn_command(self):
        cmd = tas.build_pix_respawn_command(
            "/usr/local/bin/pix", "agy", "acct-b", "antigravity", ["--conversation", "abc-123"]
        )
        self.assertIn("/usr/local/bin/pix agy acct-b -- --naked --conversation abc-123", cmd)

        pi_cmd = tas.build_pix_respawn_command(
            "pix", "pi", "key2", "openrouter", ["--session", "s1", "--continue"]
        )
        self.assertIn("pix pi key2 -p openrouter -- --naked --session s1 --continue", pi_cmd)

    def test_agy_flow_resolves_hex32_and_discovers_from_log_fd(self):
        import tempfile as _tf
        from agent.harnesses.flows.agy import AgyFlow

        flow = AgyFlow("agy", {})
        self.assertEqual(flow.build_resume_args("cid-99"), ["--conversation", "cid-99"])
        self.assertEqual(flow.extract_conversation_id(["--resume", "cid-r"], {}), "cid-r")
        self.assertEqual(flow.extract_conversation_id(["-r", "cid-short"], {}), "cid-short")

        with _tf.TemporaryDirectory() as home:
            cdir = os.path.join(home, ".gemini", "antigravity-cli", "conversations")
            ldir = os.path.join(home, ".gemini", "antigravity-cli", "log")
            os.makedirs(cdir)
            os.makedirs(ldir)
            cid = "a52e8537-7342-4bda-9b85-1e3ad25ac7ba"
            open(os.path.join(cdir, f"{cid}.db"), "w").close()
            log_path = os.path.join(ldir, "cli-20261126_102607.log")
            with open(log_path, "w", encoding="utf-8") as lf:
                lf.write("I1126 10:26:14.747435 1 common.go:496] Resuming conversation 00000000-0000-0000-0000-000000000000\n")
                lf.write(f"I1126 10:26:15.819902 265 server.go:1287] Starting conversation update stream for {cid}\n")

            with patch.dict(os.environ, {"REAL_HOME": home}):
                # Unhyphenated 32-hex UUID resolves to hyphenated conversation DB
                self.assertEqual(flow.resolve_conversation_id(cid.replace("-", "")), cid)
                # Log-tail extractor picks the latest active conversation UUID
                self.assertEqual(flow._conv_id_from_log(log_path), cid)
                # Stale run_meta candidate is skipped in favor of valid @agy_conversation_id
                found = tas.discover_conversation_id(
                    "agy",
                    {"run_meta": {"conversation": "deadbeef-0000-0000-0000-000000000000"}},
                    pane_pid=0,
                    pane_opts={"@agy_conversation_id": cid},
                )
                self.assertEqual(found, cid)

    def test_per_harness_strategies_are_distinct(self):
        self.assertIsNot(tas.get_harness_strategy("agy"), tas.get_harness_strategy("claude"))
        self.assertIsNot(tas.get_harness_strategy("muse"), tas.get_harness_strategy("codex"))
        self.assertIsNot(tas.get_harness_strategy("pi"), tas.get_harness_strategy("opencode"))
        self.assertEqual(tas.get_harness_strategy("claude").build_resume_args("c1"), ["--resume", "c1"])
        self.assertEqual(tas.get_harness_strategy("agy").build_resume_args("c1"), ["--conversation", "c1"])


class TestTreeNavigatorAuthSwitch(unittest.TestCase):
    def setUp(self):
        tn._PANE_RUNTIME_CACHE.clear()
        tn._PANE_RUNTIME_ANCHOR.clear()

    def test_pane_runtime_preserved_across_pid_change_with_anchor(self):
        old_start = time.time() - 1800.0  # 30m ago
        tn._PANE_RUNTIME_ANCHOR[("agy", "%7")] = old_start
        pane = {
            "socket": "agy",
            "pane_id": "%7",
            "pane_pid": 999999,
            "command": "agy",
        }
        with patch("os.path.exists", return_value=True):
            dur = tn.pane_runtime_duration(pane)
        self.assertIn("30m", dur)

    def test_col2_rank_and_sortby_unaffected_after_auth_switch(self):
        # Two sessions in Col 2: s1 (older) and s2 (newer)
        now = int(time.time())
        rows = [
            {"type": "session", "name": "s-new", "session": "s-new", "socket": "agy",
             "created": now - 100, "run_meta": {"account": "acct-a"}},
            {"type": "pane", "pane_id": "%1", "session": "s-new", "socket": "agy",
             "pane_pid": 1001, "command": "agy"},
            {"type": "session", "name": "s-old", "session": "s-old", "socket": "agy",
             "created": now - 500, "run_meta": {"account": "acct-a"}},
            {"type": "pane", "pane_id": "%2", "session": "s-old", "socket": "agy",
             "pane_pid": 1002, "command": "agy"},
        ]
        before = sort_session_groups(rows, mode="newest")
        before_order = [r["name"] for r in before if r["type"] == "session"]
        self.assertEqual(before_order, ["s-new", "s-old"])

        # Simulate in-place auth switch updating run_meta["account"] without changing created
        rows[0]["run_meta"]["account"] = "acct-b"
        after = sort_session_groups(rows, mode="newest")
        after_order = [r["name"] for r in after if r["type"] == "session"]
        self.assertEqual(after_order, before_order)

    def test_hotkey_equals_triggers_in_place_respawn_and_pix_use(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(
                {
                    "accounts": {
                        "acct-a": {"antigravity": {"key": "k1"}},
                        "acct-b": {"antigravity": {"key": "k2"}},
                    },
                    "active": {"antigravity": "acct-a"},
                },
                tf,
            )
            keys_path = tf.name

        try:
            import magic.trix_auth_switch as _tas_t
            _orig_ce = _tas_t.conversation_exists
            _tas_t.conversation_exists = lambda h, c: True
            self.addCleanup(setattr, _tas_t, "conversation_exists", _orig_ce)
            _orig_rc = _tas_t.resolve_conversation
            _tas_t.resolve_conversation = lambda h, c, source="": c or None
            self.addCleanup(setattr, _tas_t, "resolve_conversation", _orig_rc)
            nav = tn.TreeNavigatorTUI.__new__(tn.TreeNavigatorTUI)
            for f in (
                "move_picker_open", "confirm_open", "dmenu_open",
                "adopt_modal_open", "teleport_modal_open", "swarm_modal_open",
                "harness_modal_open", "triage_hub_open", "arbiter_modal_open",
                "output_drawer_open", "jump_palette_open", "_view_palette_open",
                "task_modal_open", "msg_modal_open", "layout_modal_open",
                "spawn_modal_open", "resurrect_modal_open", "magic_modal_open",
                "files_help_open", "classifier_menu_open", "agent_switcher_open",
                "pane_fullscreen", "fullscreen_preview", "auto_git_modal_open",
                "message_modal_open", "git_chrono_open", "conflict_editor_open",
                "help_open", "rename_mode", "search_mode", "files_mode", "input_mode",
            ):
                setattr(nav, f, False)
            nav.state = MagicMock()
            nav.set_status = MagicMock()
            nav.mark_dirty = MagicMock()
            nav.active_col = 1
            nav.domain = tn.DOMAIN_FLEET
            nav.interact_mode = tn.INTERACT_NORMAL
            nav.instance_guard = None
            nav.selected_targets = {}
            nav.staged_move_targets = {}

            target_pane = {
                "type": "pane",
                "node": "local",
                "socket": "agy",
                "session": "agy-123",
                "pane_id": "%5",
                "pane_pid": 4242,
                "command": "agy",
                "current_path": "/tmp",
                "run_meta": {
                    "bin": "agy",
                    "account": "acct-a",
                    "provider": "antigravity",
                    "conversation": "11111111-2222-3333-4444-555555555555",
                },
            }
            nav.get_selected_target = MagicMock(return_value=target_pane)
            nav._get_col1_items = MagicMock(return_value=[])
            nav._get_col2_items = MagicMock(return_value=[target_pane])

            recorded_cmds = []

            def fake_run(cmd, *args, **kwargs):
                recorded_cmds.append(cmd)
                res = MagicMock()
                res.returncode = 0
                res.stdout = ""
                res.stderr = ""
                return res

            class InlineThread:
                def __init__(self, target=None, name=None, daemon=None):
                    self._target = target

                def start(self):
                    if self._target:
                        self._target()

            with patch.dict(os.environ, {"PIX_KEYS_FILE": keys_path}), \
                 patch("os.path.getmtime", return_value=time.time() - 600.0), \
                 patch("subprocess.run", side_effect=fake_run), \
                 patch("threading.Thread", InlineThread), \
                 patch.object(tas, "_extract_usage_by_account", return_value={
                     "acct-a": {"five_hour_avail": 12.0, "weekly_avail": 40.0, "five_hour_reset": "1h", "weekly_reset": ""},
                     "acct-b": {"five_hour_avail": 95.0, "weekly_avail": 80.0, "five_hour_reset": "4h", "weekly_reset": ""},
                 }):
                # Pressing '=' opens the switch popup with acct-b (most available quota) at top
                nav.handle_key("=")
                self.assertTrue(nav.auth_switch_modal_open)
                self.assertEqual(nav.auth_switch_idx, 0)
                self.assertEqual(nav.auth_switch_ctx["options"][0]["account"], "acct-b")

                # Render modal and verify usage indicators are shown
                rendered = "\n".join(nav._render_auth_switch_modal([" " * 100] * 30, 100, 30))
                self.assertIn("95%", rendered)
                self.assertIn("5-HOUR LEFT", rendered)
                self.assertIn("80%", rendered)
                self.assertIn("BEST", rendered)

                # Pressing Enter selects top option (acct-b) and respawns in-place
                nav.handle_key("\r")
                self.assertFalse(nav.auth_switch_modal_open)

            # Verify pix use was called with next account
            pix_use_cmds = [c for c in recorded_cmds if len(c) >= 4 and c[1:4] == ["use", "acct-b", "antigravity"]]
            self.assertTrue(pix_use_cmds, f"Expected pix use acct-b antigravity in {recorded_cmds}")

            # Verify respawn-pane -k was called in-place with conversation resume
            respawn_cmds = [c for c in recorded_cmds if "respawn-pane" in c]
            self.assertEqual(len(respawn_cmds), 1)
            rcmd = respawn_cmds[0]
            self.assertIn("-k", rcmd)
            self.assertIn("%5", rcmd)
            self.assertIn("--conversation 11111111-2222-3333-4444-555555555555", rcmd[-1])
            self.assertIn("acct-b", rcmd[-1])

            # Verify no kill-session or new-session was invoked
            self.assertFalse(any("kill-session" in c or "new-session" in c for c in recorded_cmds))

            # Verify runtime anchor was saved and run_meta updated in-place
            self.assertIn(("agy", "%5"), tn._PANE_RUNTIME_ANCHOR)
            self.assertEqual(target_pane["run_meta"]["account"], "acct-b")
            nav.state.refresh_local.assert_called()
        finally:
            os.unlink(keys_path)


class TestTrixAuthSwitchPopup(unittest.TestCase):
    def test_tmux_base_cmd_accepts_absolute_socket_path(self):
        cmd = tn.tmux_base_cmd("/tmp/tmux-1000/custom")
        self.assertEqual(cmd[-2:], ["-S", "/tmp/tmux-1000/custom"])

    def test_build_auth_switch_popup_target_parses_display_message(self):
        mock_proc = MagicMock(
            returncode=0,
            stdout="agy-99|%7|4242|agy|~/pixos|agy:task|1700000123.5\n",
            stderr="",
        )
        with patch.object(tn.subprocess, "run", return_value=mock_proc) as mock_run:
            target, err = tn.build_auth_switch_popup_target(
                "/tmp/tmux-1000/agy", "agy-99", "%7"
            )
        self.assertEqual(err, "")
        self.assertIsNotNone(target)
        self.assertEqual(target["type"], "pane")
        self.assertEqual(target["socket_name"], "agy")
        self.assertEqual(target["session"], "agy-99")
        self.assertEqual(target["pane_id"], "%7")
        self.assertEqual(target["pane_pid"], 4242)
        self.assertEqual(target["command"], "agy")
        self.assertEqual(target["cwd"], "~/pixos")
        self.assertEqual(target["runtime_start"], 1700000123.5)
        called_cmd = mock_run.call_args[0][0]
        self.assertIn("display-message", called_cmd)
        self.assertIn("%7", called_cmd)

    def test_minimal_popup_nav_switches_sync_without_state(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(
                {
                    "accounts": {
                        "acct-a": {"antigravity": {"key": "k1"}},
                        "acct-b": {"antigravity": {"key": "k2"}},
                    },
                    "active": {"antigravity": "acct-a"},
                },
                tf,
            )
            keys_path = tf.name

        try:
            nav = tn._new_minimal_auth_nav()
            self.assertIsNone(nav.state)
            self.assertTrue(nav._auth_switch_sync)

            target = {
                "type": "pane",
                "node": "local",
                "socket": "agy",
                "socket_name": "agy",
                "session": "agy-77",
                "pane_id": "%9",
                "pane_pid": 0,
                "command": "agy",
                "cwd": "/tmp",
                "runtime_start": 1700000000.0,
            }
            recorded_cmds = []

            def fake_run(cmd, *args, **kwargs):
                recorded_cmds.append(cmd)
                m = MagicMock(returncode=0, stdout="", stderr="")
                if "show-environment" in cmd:
                    m.stdout = "PIX_RUN_BIN=agy\nPIX_RUN_ACCOUNT=acct-a\n"
                elif "show-options" in cmd:
                    m.stdout = "11111111-2222-3333-4444-555555555555\n"
                return m

            with patch.object(tn.subprocess, "run", side_effect=fake_run), \
                 patch.object(tas, "load_pix_store", return_value=json.load(open(keys_path))), \
                 patch.object(tas, "resolve_conversation", side_effect=lambda h, c, s="": c), \
                 patch.object(tas, "_extract_usage_by_account", return_value={
                     "acct-a": {"five_hour_avail": 15.0, "weekly_avail": 40.0, "five_hour_reset": "1h", "weekly_reset": ""},
                     "acct-b": {"five_hour_avail": 92.0, "weekly_avail": 85.0, "five_hour_reset": "4h", "weekly_reset": ""},
                 }):
                ctx, err = nav._prepare_auth_switch(target)
                self.assertEqual(err, "")
                self.assertIsNotNone(ctx)
                nav.auth_switch_ctx = ctx
                nav.auth_switch_modal_open = True
                nav.handle_auth_switch_modal_key("\r")

            self.assertFalse(nav.auth_switch_modal_open)
            self.assertTrue(nav._auth_switch_last_ok)
            self.assertTrue(any("respawn-pane" in c for c in recorded_cmds))
            self.assertTrue(any(len(c) >= 4 and c[1:4] == ["use", "acct-b", "antigravity"] for c in recorded_cmds))
        finally:
            os.unlink(keys_path)

    def test_build_popup_target_ignores_unexpanded_tmux_format_placeholders(self):
        fake = MagicMock(returncode=0, stdout="agy-1|%3|111|agy|~/pixos|agy:task|1700000000\n", stderr="")
        with patch.dict(os.environ, {"TMUX": "/tmp/tmux-1000/agy,123,0", "TMUX_PANE": "%3"}, clear=False), \
             patch.object(tn.subprocess, "run", return_value=fake) as mock_run:
            target, err = tn.build_auth_switch_popup_target("#{socket_path}", "#{session_name}", "#{pane_id}")
        self.assertEqual(err, "")
        self.assertEqual(target["socket"], "/tmp/tmux-1000/agy")
        self.assertEqual(target["pane_id"], "%3")
        called_cmd = mock_run.call_args[0][0]
        self.assertIn("/tmp/tmux-1000/agy", called_cmd)
        self.assertNotIn("#{socket_path}", called_cmd)

    def test_usage_lookup_matches_short_alias_to_email_key(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(
                {
                    "accounts": {
                        "defnotabotnet": {"antigravity": {"key": "k1"}},
                        "other@gmail.com": {"antigravity": {"key": "k2"}},
                    },
                    "active": {"antigravity": "other@gmail.com"},
                },
                tf,
            )
            keys_path = tf.name
        try:
            snap = {
                "agy": {
                    "defnotabotnet@gmail.com": {
                        "fetched_at": "2026-11-28T00:46:33Z",
                        "groups": {
                            "GEMINI MODELS": {
                                "five_hour_remaining": 28.78,
                                "weekly_remaining": 82.19,
                                "five_hour_refreshes_in": "4h 34m",
                                "weekly_refreshes_in": "6d 23h 34m",
                            }
                        },
                    },
                    "other@gmail.com": {
                        "fetched_at": "2026-11-28T00:45:04Z",
                        "groups": {
                            "GEMINI MODELS": {
                                "five_hour_remaining": 10.0,
                                "weekly_remaining": 5.0,
                            }
                        },
                    },
                }
            }
            prov, cur, opts, code = tas.get_ranked_accounts_with_usage(
                "agy", keys_file=keys_path, snapshot=snap
            )
            self.assertEqual(code, "ok")
            by_acct = {o["account"]: o for o in opts}
            self.assertTrue(by_acct["defnotabotnet"]["has_usage"])
            self.assertAlmostEqual(by_acct["defnotabotnet"]["five_hour_avail"], 28.78)
            self.assertAlmostEqual(by_acct["defnotabotnet"]["weekly_avail"], 82.19)
            self.assertEqual(opts[0]["account"], "defnotabotnet")
        finally:
            os.unlink(keys_path)

    def test_live_agy_snapshot_overrides_stale_harness_usage_cache(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(
                {
                    "agy": {
                        "old@gmail.com": {
                            "fetched_at": "2026-11-26T16:07:08Z",
                            "groups": {"GEMINI MODELS": {"five_hour_remaining": 90.0, "weekly_remaining": 50.0}},
                        }
                    }
                },
                tf,
            )
            stale_cache = tf.name
        fake_hu = MagicMock()
        fake_hu.agy_snapshot.return_value = {
            "old@gmail.com": {
                "fetched_at": "2026-11-28T00:45:04Z",
                "groups": {"GEMINI MODELS": {"five_hour_remaining": 3.78, "weekly_remaining": 0.43}},
            },
            "defnotabotnet@gmail.com": {
                "fetched_at": "2026-11-28T00:46:33Z",
                "groups": {"GEMINI MODELS": {"five_hour_remaining": 28.78, "weekly_remaining": 82.19}},
            },
        }
        try:
            with patch.object(tas.os.path, "expanduser", return_value=stale_cache), \
                 patch.object(tas, "_load_harness_usage_module", return_value=fake_hu):
                usage = tas._extract_usage_by_account("agy", "antigravity")
            self.assertAlmostEqual(usage["old@gmail.com"]["five_hour_avail"], 3.78)
            self.assertAlmostEqual(usage["defnotabotnet@gmail.com"]["five_hour_avail"], 28.78)
        finally:
            os.unlink(stale_cache)


if __name__ == "__main__":
    unittest.main()
