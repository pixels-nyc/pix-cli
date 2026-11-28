#!/usr/bin/env python3
"""trix col2 state badges + queue-forward wiring (auto/static/time-live)."""
import importlib.util
import os
import sys
import unittest
from unittest.mock import patch

NAV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tree_navigator.py")


def load_nav():
    spec = importlib.util.spec_from_file_location("tree_navigator_col2", NAV_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tree_navigator_col2"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestCol2StateBadges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def test_idle_badge_on_finished_tail(self):
        it = {"type": "session", "socket": "muse", "session": "main",
              "created": 0, "panes": [{"capture_tail": "work...\nfinished"}]}
        badge = self.nav.trix_session_badges(it)
        self.assertIn("idle", badge)

    def test_no_idle_badge_when_busy(self):
        it = {"type": "session", "socket": "muse", "session": "main",
              "created": 0, "panes": [{"capture_tail": "streaming tokens..."}]}
        badge = self.nav.trix_session_badges(it)
        self.assertNotIn("idle", badge)

    def test_never_raises_on_empty(self):
        self.assertIsInstance(self.nav.trix_session_badges({}), str)

    def test_col2_session_wraps_badges_to_second_line(self):
        tui = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        tui.active_col = 1
        tui.domain = self.nav.DOMAIN_FLEET
        tui.selected_targets = {}
        tui.staged_move_targets = []
        tui.col2_idx = 0
        tui.col2_scroll = 0
        items = [{"type": "session", "name": "worker-muse-75d704",
                  "socket": "muse", "session": "worker-muse-75d704",
                  "attached": True, "windows_count": 1, "layout": "",
                  "run_meta": {}}]
        with patch.object(self.nav.TreeNavigatorTUI, "_is_fullscreen_tui_target",
                          return_value=False), \
             patch.object(self.nav, "trix_session_badges",
                          return_value=" [RUNNING]"), \
             patch.object(self.nav.TreeNavigatorTUI, "_col2_rename_active",
                          return_value=False):
            lines = tui._render_col2(items, 60, 10)
        text = "\n".join(lines)
        self.assertIn("worker-muse-75d704", text.splitlines()[0])
        # badges land on the continuation line, not clipped off line 1
        cont = [ln for ln in text.splitlines() if "↳" in ln]
        self.assertTrue(cont, "expected a badge continuation line")
        self.assertIn("RUNNING", cont[0])
        # both physical rows map back to the same logical item
        self.assertEqual(tui._col2_row_map[:2], [0, 0])

    def test_col2_dedupes_matching_session_pane_timer(self):
        import time
        tui = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        tui.active_col = 1
        tui.domain = self.nav.DOMAIN_FLEET
        tui.selected_targets = {}
        tui.staged_move_targets = []
        tui.col2_idx = 0
        tui.col2_scroll = 0
        now_ts = time.time()
        items = [
            {"type": "session", "name": "agy-123", "socket": "agy",
             "session": "agy-123", "attached": True, "windows_count": 1,
             "layout": "", "run_meta": {}, "created": now_ts - 720},
            {"type": "pane", "pane_id": "%1", "command": "agy.bin",
             "display_command": "agy.bin", "active": True, "pane_pid": 999999},
            {"type": "pane", "pane_id": "%2", "command": "python3",
             "display_command": "python3", "active": False, "pane_pid": 999998},
            {"type": "pane", "pane_id": "%3", "command": "node",
             "display_command": "node", "active": False, "pane_pid": 999997},
        ]

        def fake_pane_dur(p):
            pid = p.get("pane_id")
            if pid == "%1":
                return " \x1b[38;5;244m(12m 0s)\x1b[0m"
            if pid == "%3":
                return " \x1b[38;5;244m(11m 57s)\x1b[0m"
            return " \x1b[38;5;244m(3m 0s)\x1b[0m"

        self.nav._PANE_RUNTIME_CACHE[999997] = now_ts - 717
        try:
            with patch.object(self.nav.TreeNavigatorTUI, "_is_fullscreen_tui_target", return_value=False), \
                 patch.object(self.nav.TreeNavigatorTUI, "_col2_rename_active", return_value=False), \
                 patch.object(self.nav, "pane_runtime_duration", side_effect=fake_pane_dur):
                lines = tui._render_col2(items, 60, 12)
        finally:
            self.nav._PANE_RUNTIME_CACHE.pop(999997, None)
        plain = "\n".join(self.nav.strip_ansi(ln) for ln in lines)
        self.assertEqual(plain.count("(12m 0s)"), 1)
        self.assertNotIn("(11m 57s)", plain)
        # Inlined on pane's main line (no extra ↳ line for timer-only panes)
        pane1_line = next(ln for ln in plain.splitlines() if "%1 agy.bin" in ln)
        self.assertIn("⏱≡", pane1_line)
        pane3_line = next(ln for ln in plain.splitlines() if "%3 node" in ln)
        self.assertIn("⏱≡", pane3_line)
        self.assertIn("(3m 0s)", plain)

    def test_col2_agent_runtime_rich_lines_and_fit(self):
        import time
        tui = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        tui.active_col = 1
        tui.domain = self.nav.DOMAIN_FLEET
        tui.selected_targets = {}
        tui.staged_move_targets = []
        tui.col2_idx = 0
        tui.col2_scroll = 0
        now_ts = time.time()
        items = [{
            "type": "session",
            "name": "agy-1422706",
            "socket": "agy",
            "session": "agy-1422706",
            "attached": True,
            "windows_count": 1,
            "layout": "",
            "created": now_ts - 2231,
            "run_meta": {
                "bin": "agy",
                "provider": "antigravity",
                "account": "pixelsbyuser@example.com",
                "hat": "reviewer",
                "sandbox_backend": "bwrap",
                "exclusive": True,
                "scope": "auth-fix",
            },
        }]
        with patch.object(self.nav.TreeNavigatorTUI, "_is_fullscreen_tui_target", return_value=True), \
             patch.object(self.nav.TreeNavigatorTUI, "_col2_rename_active", return_value=False), \
             patch.object(self.nav, "_get_telemetry_sessions_cached", return_value={
                 "agy-1422706": {
                     "session_id": "agy-1422706",
                     "current_model": "gemini-2.5-pro",
                     "hat": "reviewer",
                     "branch": "feat/auth-ui",
                 }
             }), \
             patch.object(self.nav, "session_quota_badge", return_value=" 5h1 w26"):
            # Narrow Col 2 (width 46): excl is hidden by default, quota sits on Line 1,
            # and git id / auth wrap onto separate lines without clipping email.
            narrow = tui._render_col2(items, 46, 12)
            narrow_plain_lines = [self.nav.strip_ansi(ln) for ln in narrow if ln.strip()]
            narrow_plain = "\n".join(narrow_plain_lines)
            self.assertNotIn("excl", narrow_plain)
            self.assertIn("5h1 w26", narrow_plain_lines[1])
            self.assertIn("git:reviewer@antigravity", narrow_plain)
            self.assertIn("auth:pixelsbyuser@example.com", narrow_plain)
            self.assertIn("bwrap", narrow_plain)
            self.assertIn("reviewer", narrow_plain)
            self.assertIn("gemini-2.5-pro", narrow_plain)
            self.assertIn("feat/auth-ui", narrow_plain)
            self.assertIn("scope:auth-fix", narrow_plain)
            # All physical rows of the session card map back to logical index 0
            non_blank_rows = len(narrow_plain_lines)
            self.assertGreaterEqual(non_blank_rows, 4)
            self.assertEqual(tui._col2_row_map[:non_blank_rows], [0] * non_blank_rows)

            # Wide Col 2 (width 80): git id and auth fit on the same line
            wide = tui._render_col2(items, 80, 12)
            wide_plain_lines = [self.nav.strip_ansi(ln) for ln in wide if ln.strip()]
            self.assertTrue(
                any("git:reviewer@antigravity" in ln and "auth:pixelsbyuser@example.com" in ln for ln in wide_plain_lines),
                f"Expected git & auth on same line at width 80, got: {wide_plain_lines}"
            )

            # Live shared×2 when two sessions use the same auth account
            items_shared = items + [{
                **items[0],
                "name": "agy-3918194",
                "session": "agy-3918194",
            }]
            shared_out = tui._render_col2(items_shared, 52, 16)
            shared_plain = "\n".join(self.nav.strip_ansi(ln) for ln in shared_out)
            self.assertIn("shared×2", shared_plain)

            # Compact toggle (col2_compact_runtime=True) collapses to 2 lines (header + 1 runtime line)
            tui.col2_compact_runtime = True
            compact_out = tui._render_col2(items, 52, 12)
            compact_lines = [self.nav.strip_ansi(ln) for ln in compact_out if ln.strip()]
            self.assertEqual(len(compact_lines), 2)
            self.assertIn("5h1 w26", compact_lines[1])
            self.assertNotIn("git:reviewer@antigravity", "\n".join(compact_lines))

    def test_col3_radar_identity_line_and_inspector(self):
        it = {
            "type": "session",
            "name": "agy-1422706",
            "session": "agy-1422706",
            "socket": "agy",
            "hat": "developer",
            "harness": "antigravity",
            "git_identity_label": "developer@antigravity",
            "git_email": "developer+antigravity@pixos.local",
            "auth_account": "pixelsbyuser@example.com",
            "session_quota_badge": "5h1 w26",
            "model": "gemini-3.1-pro",
            "branch": "feat/col3-inspector",
            "exclusive": True,
            "run_meta": {
                "isolation": "bwrap",
                "conv_id": "c2d6c175-6d41",
                "scope": "cli",
            },
        }
        radar_line = self.nav.strip_ansi(
            self.nav.format_radar_identity_line(it, 135, unrev_count=2)
        )
        self.assertIn("git:developer@antigravity", radar_line)
        self.assertIn("auth:pixelsbyuser@example.com", radar_line)
        self.assertIn("5h1 w26", radar_line)
        self.assertIn("gemini-3.1-pro", radar_line)
        self.assertIn("feat/col3-inspector (+2 unrev)", radar_line)

        data = {
            "meta": self.nav._extract_target_runtime_meta(it),
            "telemetry": {
                "model": "gemini-3.1-pro",
                "models_used": ["gemini-3.1-flash", "gemini-3.1-pro"],
                "active_seconds": 125,
                "total_tokens": 42000,
                "cost_usd": 0.1234,
            },
            "unreviewed_commits": [
                {
                    "short": "abc1234",
                    "author_name": "developer@antigravity",
                    "subject": "wip: add col3 inspector",
                    "human_read": False,
                }
            ],
            "recent_commits": [{"short": "abc1234", "human_read": False}],
            "dirty_count": 3,
            "repo_branch": "feat/col3-inspector",
            "acct_shared_count": 2,
        }
        insp_lines = self.nav.format_col3_inspector_lines(
            data, it, 90, cgs_unit="agy-1422706.scope", cgs_quota=75, cgs_frozen=False
        )
        plain = "\n".join(self.nav.strip_ansi(ln) for ln in insp_lines)
        self.assertIn("[1] IDENTITY & AUTH", plain)
        self.assertIn("shared×2", plain)
        self.assertIn("[2] MODEL & TELEMETRY", plain)
        self.assertIn("gemini-3.1-flash → gemini-3.1-pro", plain)
        self.assertIn("42000", plain)
        self.assertIn("[3] GIT & UNREVIEWED COMMITS", plain)
        self.assertIn("Dirty: 3", plain)
        self.assertIn("abc1234 [developer@antigravity] wip: add col3 inspector", plain)
        self.assertIn("[4] SPAWN & RUNTIME FLAGS", plain)
        self.assertIn("⛨bwrap", plain)
        self.assertIn("⚡75%", plain)
        self.assertIn("[U] vc approve --unapproved", plain)

    def test_col2_quick_filter_presets(self):
        self.assertEqual(self.nav.cycle_col2_quick_filter(""), "quota_blocked")
        self.assertEqual(self.nav.cycle_col2_quick_filter("quota_blocked"), "shared_auth")
        self.assertEqual(self.nav.cycle_col2_quick_filter("shared_auth"), "agents_only")
        self.assertEqual(self.nav.cycle_col2_quick_filter("agents_only"), "")
        self.assertEqual(self.nav.col2_quick_filter_label("quota_blocked"), "⛔ Quota")

        items = [
            {"type": "session", "name": "agy-1", "socket": "agy",
             "auth_account": "a@gmail.com", "session_quota_badge": "⛔ 5h1 w0",
             "hat": "developer", "harness": "antigravity"},
            {"type": "pane", "pane_id": "%1", "session": "agy-1"},
            {"type": "session", "name": "agy-2", "socket": "agy",
             "auth_account": "a@gmail.com", "session_quota_badge": "5h1 w26",
             "hat": "reviewer", "harness": "antigravity"},
            {"type": "session", "name": "plain-sh", "socket": "default",
             "auth_account": "", "session_quota_badge": ""},
        ]
        qb = self.nav.apply_col2_quick_filter(items, "quota_blocked")
        self.assertEqual([x.get("name") or x.get("pane_id") for x in qb], ["agy-1", "%1"])

        sh = self.nav.apply_col2_quick_filter(items, "shared_auth")
        self.assertEqual([x.get("name") for x in sh if x.get("type") == "session"], ["agy-1", "agy-2"])

        ag = self.nav.apply_col2_quick_filter(items, "agents_only")
        self.assertEqual([x.get("name") for x in ag if x.get("type") == "session"], ["agy-1", "agy-2"])


class TestTrixQueueForward(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def test_queue_passes_wait_static(self):
        with patch("auto.auto.forward_route",
                   return_value={"ok": True}) as fr:
            self.nav.trix_forward_text("local", "muse", "main", "%0",
                                       "hi", queue=True, wait_timeout=5.0)
            _, kwargs = fr.call_args
            self.assertTrue(kwargs.get("wait_static"))
            self.assertEqual(kwargs.get("wait_timeout"), 5.0)


class PaneUiDeadTests(unittest.TestCase):
    def test_detector(self):
        nav = load_nav()
        cls = [c for c in vars(nav).values() if isinstance(c, type) and hasattr(c, "pane_ui_is_dead")][0]
        f = cls.pane_ui_is_dead
        self.assertTrue(f("agy", "0", True))
        self.assertTrue(f("muse", "0", True))   # no alt screen needed
        self.assertFalse(f("agy", "1", False))
        self.assertFalse(f("", "0", True))      # not a harness (plain shell)
        self.assertFalse(f("agy", "0", None))
        self.assertEqual(nav.detect_pane_harness(0, "bash"), "")
        self.assertEqual(nav.detect_pane_harness(0, "agy.bin"), "agy")


class TestCol2AnchorKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def test_action_row_keys_include_session(self):
        from magic.trix_columns import col2_key
        a = col2_key({"type": "node_action", "action": "add_window",
                      "session": "s02", "name": "s02", "socket": "muse",
                      "node_id": "local", "node": "local"})
        b = col2_key({"type": "node_action", "action": "add_window",
                      "session": "s19", "name": "s19", "socket": "muse",
                      "node_id": "local", "node": "local"})
        self.assertNotEqual(a, b)
        self.assertIn("s02", a)
        self.assertIn("s19", b)

    def test_session_add_window_row_repin_after_reshuffle(self):
        from magic.trix_columns import col2_key, repin_index
        rows = [
            {"type": "socket_hdr", "name": "muse", "node": "local",
             "count": 2},
            {"type": "session", "session": "s00", "name": "s00",
             "socket": "muse", "node": "local"},
            {"type": "node_action", "action": "add_window",
             "session": "s00", "name": "s00", "socket": "muse",
             "node_id": "local"},
            {"type": "session", "session": "s01", "name": "s01",
             "socket": "muse", "node": "local"},
            {"type": "node_action", "action": "add_window",
             "session": "s01", "name": "s01", "socket": "muse",
             "node_id": "local"},
        ]
        anchor = col2_key(rows[2])
        fresh = list(reversed(rows))
        self.assertEqual(repin_index(fresh, anchor, 2, col2_key), 2)
        self.assertEqual(fresh[2].get("session"), "s00")

    def test_full_list_nav_reaches_last_session(self):
        from magic.trix_columns import col2_key
        rows = [{"type": "socket_hdr", "name": "muse", "node": "local",
                 "count": 20}]
        for i in range(20):
            rows.append({"type": "session", "session": f"s{i:02d}",
                         "name": f"s{i:02d}", "socket": "muse",
                         "node": "local"})
            rows.append({"type": "node_action", "action": "add_window",
                         "session": f"s{i:02d}", "name": f"s{i:02d}",
                         "socket": "muse", "node_id": "local"})
        seen = set()
        idx = 0
        for _ in range(len(rows) - 1):
            idx = min(len(rows) - 1, idx + 1)
            if rows[idx].get("type") == "socket_hdr" \
                    and idx + 1 < len(rows):
                idx += 1
            seen.add(col2_key(rows[idx]))
        session_keys = {col2_key(r) for r in rows
                        if r.get("type") == "session"}
        self.assertTrue(session_keys.issubset(seen))
        self.assertEqual(len(session_keys), 20)

    def test_tui_nav_and_render_reaches_all_20_sessions(self):
        """Real TreeNavigatorTUI handle_key j/k/PgDn/PgUp + _render_col2 across 20 sessions."""
        from magic.trix_columns import col2_key
        rows = [{"type": "socket_hdr", "name": "muse", "node": "local", "count": 20}]
        for i in range(20):
            rows.append({
                "type": "session",
                "session": f"s{i:02d}",
                "name": f"s{i:02d}",
                "socket": "muse",
                "node": "local",
                "attached": False,
                "windows_count": 1,
                "panes": [{"pane_id": "%0", "capture_tail": "line1\nline2"}],
                "run_meta": {"hat": "developer", "model": "muse", "branch": "main"} if i % 2 == 0 else {},
            })
            rows.append({
                "type": "node_action",
                "action": "add_window",
                "session": f"s{i:02d}",
                "name": f"s{i:02d}",
                "socket": "muse",
                "node_id": "local",
            })

        tui = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        tui.active_col = 1
        tui.domain = self.nav.DOMAIN_FLEET
        tui.view_mode = "all"
        tui.selected_targets = {}
        tui.staged_move_targets = []
        tui.col1_idx = 0
        tui.col2_idx = 1
        tui.col2_scroll = 0
        tui.preview_scroll = 0
        tui.search_mode = False
        tui.search_query = ""
        tui.layout = {"content_h": 16}
        tui.interact_mode = 0
        tui.fullscreen_preview = False
        tui.input_mode = False
        tui.help_mode = False
        tui.arbiter_mode = False
        tui.files_mode = False
        tui.instance_guard = None
        tui.move_picker_open = False
        tui.confirm_open = False
        tui.dmenu_open = False
        tui.adopt_modal_open = False
        tui.teleport_modal_open = False
        tui.swarm_modal_open = False
        tui.harness_modal_open = False
        tui.triage_hub_open = False
        tui.arbiter_modal_open = False
        tui.layout_modal_open = False
        tui.magic_modal_open = False
        tui.spawn_modal_open = False
        tui.resurrect_modal_open = False
        tui.msg_modal_open = False
        tui.task_modal_open = False
        tui.output_drawer_open = False
        tui.jump_palette_open = False
        tui._view_palette_open = False
        tui._view_editor_open = False
        tui.classifier_modal_open = False
        tui.rename_target = None
        tui.state = None
        tui.set_status = lambda msg: None
        tui.mark_dirty = lambda: None
        tui._col2_anchor = col2_key(rows[1])
        tui._col2_idx_last = 1

        seen_sessions = [rows[tui.col2_idx]["session"]]
        with patch.object(tui, "_get_col1_items", return_value=[{"type": "socket", "name": "muse", "node": "local"}]), \
             patch.object(tui, "_get_col2_items", return_value=rows), \
             patch.object(tui, "_is_fullscreen_tui_target", return_value=False), \
             patch.object(tui, "_col2_rename_active", return_value=False), \
             patch.object(tui, "_view_pins", return_value=set()), \
             patch.object(self.nav, "trix_session_badges", return_value="badge1 badge2 badge3"):
            for _ in range(len(rows)):
                tui.handle_key("j")
                tui._render_col2(rows, 46, 16)
                self.assertIn(tui.col2_idx, tui._col2_row_map,
                              f"col2_idx={tui.col2_idx} clipped off-screen (scroll={tui.col2_scroll}, map={tui._col2_row_map})")
                cur = rows[tui.col2_idx]
                if cur.get("type") == "session":
                    seen_sessions.append(cur["session"])
            self.assertEqual(len(set(seen_sessions)), 20)
            self.assertEqual(tui.col2_idx, len(rows) - 1)

            # k back to top (reaches index 0, or 1 if socket_hdr skipped)
            for _ in range(len(rows)):
                tui.handle_key("k")
                tui._render_col2(rows, 46, 16)
                self.assertIn(tui.col2_idx, tui._col2_row_map)
            self.assertEqual(tui.col2_idx, 0)

            # PageDown / PageUp across 20 sessions
            tui.handle_key("\x1b[6~")
            self.assertGreater(tui.col2_idx, 0)
            tui._render_col2(rows, 46, 16)
            self.assertIn(tui.col2_idx, tui._col2_row_map)
            tui.handle_key("\x1b[5~")
            self.assertEqual(tui.col2_idx, 0)


if __name__ == "__main__":
    unittest.main()
