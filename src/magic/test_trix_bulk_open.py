#!/usr/bin/env python3
"""trix bulk open: open selected sessions/windows/panes in terminals.

Ctrl+O = Full terminal (kitty), Ctrl+E = Fast terminal (foot).
Uses Space-tagged selection when present, else the focused target.
"""
import importlib.util
import os
import sys
import unittest
from unittest.mock import patch

NAV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tree_navigator.py")


def load_nav():
    spec = importlib.util.spec_from_file_location("tree_navigator", NAV_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tree_navigator"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestBulkOpen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()
        # action_open_terminals probes niri (_wait_window_mapped ->
        # subprocess.run -> Popen) for every non-final bulk target. Stub
        # the probe class-wide so Popen.call_count counts only terminal
        # spawns; no test below asserts on mapped-window bookkeeping.
        # (task #1288; complements live niri_socket=None assert fixes.)
        cls._wwm_patch = patch.object(
            cls.nav.TreeNavigatorTUI, "_wait_window_mapped",
            return_value=None)
        cls._wwm_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._wwm_patch.stop()

    def _bare(self, target, selected=None):
        inst = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        for f in ("move_picker_open", "confirm_open", "dmenu_open",
                  "adopt_modal_open", "teleport_modal_open", "swarm_modal_open",
                  "harness_modal_open", "triage_hub_open", "arbiter_modal_open",
                  "output_drawer_open", "jump_palette_open", "_view_palette_open",
                  "task_modal_open", "msg_modal_open", "layout_modal_open",
                  "spawn_modal_open", "resurrect_modal_open", "magic_modal_open",
                  "files_help_open"):
            setattr(inst, f, False)
        inst.instance_guard = None
        inst.state = None
        inst.mark_dirty = lambda: None
        inst.get_selected_target = lambda: dict(target)
        inst.selected_targets = dict(selected or {})
        inst.staged_move_targets = []
        inst.set_status = lambda msg: setattr(inst, "_status", msg)
        inst.col1_idx = 0
        inst.col2_idx = 0
        inst.active_col = 1
        return inst

    def _t(self, sess, sock="default", node="local"):
        return {"type": "session", "node": node, "session": sess,
                "socket": sock}

    def _key(self, tui, key):
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_get_col1_items", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI,
                          "_get_col2_items", return_value=[]):
            tui.domain = self.nav.DOMAIN_FLEET
            tui.files_mode = False
            tui.interact_mode = self.nav.INTERACT_NORMAL
            tui.input_mode = False
            tui.handle_key(key)

    def test_ctrl_o_routes_to_full_open(self):
        tui = self._bare(self._t("s1"))
        with patch.object(self.nav.TreeNavigatorTUI,
                           "action_open_terminals") as m:
            self._key(tui, "\x0f")
        m.assert_called_once_with("full")

    def test_ctrl_e_routes_to_fast_open(self):
        tui = self._bare(self._t("s1"))
        with patch.object(self.nav.TreeNavigatorTUI,
                           "action_open_terminals") as m:
            self._key(tui, "\x05")
        m.assert_called_once_with("fast")

    def test_bulk_open_uses_selection_and_spawns_kitty(self):
        t1, t2 = self._t("s1"), self._t("s2")
        tui = self._bare(t1, {"k1": t1, "k2": t2})
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("full")
        self.assertEqual(popen.call_count, 2)
        for call in popen.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[0], "kitty")
            self.assertIn("attach", " ".join(argv))

    def test_fast_open_uses_foot(self):
        tui = self._bare(self._t("s1"))
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_ensure_foot_server", return_value=True), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen, \
             patch("shutil.which", return_value="/usr/bin/foot"):
            tui.action_open_terminals("fast")
        self.assertEqual(popen.call_count, 1)
        argv = popen.call_args.args[0]
        self.assertTrue(argv[0].endswith("foot"))

    def test_fast_open_prefers_footclient_server(self):
        tui = self._bare(self._t("s1"))
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_ensure_foot_server", return_value=True), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen, \
             patch("shutil.which",
                   side_effect=lambda n: f"/usr/bin/{n}"):
            tui.action_open_terminals("fast")
        argv = popen.call_args.args[0]
        self.assertTrue(argv[0].endswith("footclient"))
        self.assertIn("-s", argv)

    def test_fast_open_falls_back_without_server(self):
        tui = self._bare(self._t("s1"))
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_ensure_foot_server", return_value=False), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen, \
             patch("shutil.which", return_value="/usr/bin/foot"):
            tui.action_open_terminals("fast")
        argv = popen.call_args.args[0]
        self.assertTrue(argv[0].endswith("foot"))
        self.assertNotIn("footclient", argv[0])

    def test_foot_server_lifecycle_helpers(self):
        T = self.nav.TreeNavigatorTUI
        with patch.dict("os.environ", {}, clear=False):
            sp = T._foot_server_socket_path()
            self.assertTrue(sp)
        with patch("os.stat", side_effect=OSError("gone")):
            self.assertFalse(T._foot_server_alive("/nonexistent.sock"))
        with patch.dict("os.environ", {"WAYLAND_DISPLAY": ""}):
            self.assertFalse(T._ensure_foot_server("/tmp/x.sock"))

    def test_foot_server_alive_probes_hung_server(self):
        T = self.nav.TreeNavigatorTUI
        import stat as _stat
        fake_st = type("S", (), {"st_mode": _stat.S_IFSOCK})()
        with patch("os.stat", return_value=fake_st), \
             patch("shutil.which", return_value="/usr/bin/footclient"), \
             patch("subprocess.run",
                   side_effect=Exception("hang")):
            self.assertFalse(T._foot_server_alive("/dead.sock"))
        with patch("os.stat", return_value=fake_st), \
             patch("shutil.which", return_value="/usr/bin/footclient"), \
             patch("subprocess.run",
                   return_value=type("R", (), {"returncode": 0})()):
            self.assertTrue(T._foot_server_alive("/live.sock"))

    def test_fast_open_shards_across_servers(self):
        tui = self._bare(self._t("s1"))
        socks = [f"/tmp/trix-foot-{i}.sock" for i in range(3)]
        tui.selected_targets = {f"k{i}": self._t(f"s{i}") for i in range(12)}
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_ensure_foot_server", return_value=True) as ens, \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_foot_server_socket_path",
                           side_effect=lambda s=0, wayland_display=None: f"/shard-{s}.sock"), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen, \
             patch("shutil.which",
                   side_effect=lambda n: f"/usr/bin/{n}"):
            tui.action_open_terminals("fast")
        self.assertEqual(ens.call_count, 3)
        self.assertEqual(popen.call_count, 12)
        used = [c.args[0][c.args[0].index("-s") + 1]
                for c in popen.call_args_list]
        self.assertEqual(used.count("/shard-0.sock"), 5)
        self.assertEqual(used.count("/shard-1.sock"), 5)
        self.assertEqual(used.count("/shard-2.sock"), 2)

    def test_reap_kills_orphan_attach_windows(self):
        tui = self._bare(self._t("s1"))
        ps_out = ("  PID ARGS\n"
                  "  111 /usr/bin/footclient -s /x attach -t dead-sess\n"
                  "  222 /usr/bin/footclient -s /x attach -t live-sess\n"
                  "  333 kitty attach -t dead-sess\n")
        with patch("subprocess.run") as run, \
             patch("os.kill") as kill:
            run.side_effect = [
                type("R", (), {"stdout": "live-sess"})(),
                type("R", (), {"stdout": ps_out})(),
            ]
            n = tui._reap_dead_terminals(
                "foot", [self._t("dead-sess"), self._t("live-sess")])
        self.assertEqual(n, 1)
        kill.assert_called_once_with(111, 9)

    def test_reap_skips_when_all_live(self):
        tui = self._bare(self._t("s1"))
        with patch("subprocess.run") as run, \
             patch("os.kill") as kill:
            run.return_value = type("R", (), {"stdout": "s1"})()
            n = tui._reap_dead_terminals("foot", [self._t("s1")])
        self.assertEqual(n, 0)
        kill.assert_not_called()

    def test_ensure_foot_server_clears_stale_socket(self):
        T = self.nav.TreeNavigatorTUI
        with patch.object(T, "_foot_server_alive", return_value=False), \
             patch("os.path.exists", return_value=True), \
             patch("os.unlink") as unlink, \
             patch.dict("os.environ", {"WAYLAND_DISPLAY": ""}):
            self.assertFalse(T._ensure_foot_server("/stale.sock"))
            unlink.assert_called_once_with("/stale.sock")

    def test_open_focuses_first_window(self):
        tui = self._bare(self._t("s1"))
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window",
                           return_value=True) as focus, \
             patch("subprocess.Popen"):
            tui.action_open_terminals("full")
        focus.assert_called_once()
        self.assertIn("s1", focus.call_args.args[0])

    def test_open_reports_unfocused(self):
        tui = self._bare(self._t("s1"))
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=False), \
             patch("subprocess.Popen"):
            tui.action_open_terminals("full")
        self.assertIn("focus manually", tui._status)

    def test_attach_uses_single_commands_flag(self):
        cmd = self.nav.TreeNavigatorTUI._terminal_attach_cmd(
            self._t("s1"))
        self.assertIn("single-commands", cmd)

    def test_open_from_socket_follows_col2_order(self):
        sock = {"type": "socket", "node": "local", "name": "work",
                "data": {"sessions": [dict(self._t("a", sock="work")),
                                      dict(self._t("b", sock="work")),
                                      dict(self._t("c", sock="work"))]}}
        tui = self._bare(sock)
        col2 = [dict(self._t("c", sock="work")),
                dict(self._t("a", sock="work")),
                dict(self._t("b", sock="work"))]
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_get_col2_items", return_value=col2), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("full")
        joined = " ".join(" ".join(c.args[0]) for c in popen.call_args_list)
        self.assertEqual(popen.call_count, 3)
        self.assertLess(joined.index("attach -t c"),
                        joined.index("attach -t a"))
        self.assertLess(joined.index("attach -t a"),
                        joined.index("attach -t b"))

    def test_open_from_socket_follows_every_col2_sort(self):
        from magic import trix_columns as tc
        base = [("zeta", 100, 100), ("alpha", 200, 200), ("mid", 150, 150)]
        for mode in ["", "oldest", "asc", "desc", "newest",
                     "activity", "size", "attention"]:
            sess_dicts = []
            for name, created, activity in base:
                sess_dicts.append({"type": "session", "node": "local",
                                   "session": name, "socket": "work",
                                   "created": created, "activity": activity,
                                   "panes_count": 1, "panes": []})
            col2 = tc.sort_session_groups(list(sess_dicts), mode=mode)
            want = [c.get("session") for c in col2
                    if c.get("type") == "session"]
            sock = {"type": "socket", "node": "local", "name": "work",
                    "data": {"sessions": [dict(s) for s in sess_dicts]}}
            tui = self._bare(sock)
            with patch.object(self.nav.TreeNavigatorTUI,
                               "_reap_dead_terminals", return_value=0), \
                 patch.object(self.nav.TreeNavigatorTUI,
                               "_focus_opened_window", return_value=True), \
                 patch.object(self.nav.TreeNavigatorTUI,
                               "_get_col2_items", return_value=col2), \
                 patch("subprocess.Popen") as popen:
                tui.action_open_terminals("full")
            got = []
            for c in popen.call_args_list:
                argv = " ".join(c.args[0])
                got.append(argv.split("attach -t ")[1].split()[0])
            self.assertEqual(got, want, f"mode={mode!r}")

    def test_open_expands_col1_socket_row(self):
        sock = {"type": "socket", "node": "local", "name": "work",
                "data": {"sessions": [dict(self._t("a", sock="work")),
                                      dict(self._t("b", sock="work"))]}}
        tui = self._bare(sock)
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("full")
        self.assertEqual(popen.call_count, 2)
        joined = " ".join(" ".join(c.args[0]) for c in popen.call_args_list)
        self.assertIn("attach -t a", joined)
        self.assertIn("attach -t b", joined)

    def test_open_expands_col1_node_row(self):
        node = {"type": "node", "id": "local",
                "data": {"sockets": [
                    {"name": "s1", "sessions": [
                        dict(self._t("x", sock="s1"))]},
                    {"name": "s2", "sessions": [
                        dict(self._t("y", sock="s2"))]}]}}
        tui = self._bare(node)
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("fast")
        joined = " ".join(" ".join(c.args[0]) for c in popen.call_args_list)
        self.assertIn("attach -t x", joined)
        self.assertIn("attach -t y", joined)

    def test_open_targets_window_and_pane(self):
        tui = self._bare({"type": "window", "node": "local",
                          "session": "s1", "socket": "default",
                          "index": 2})
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("full")
        argv = popen.call_args.args[0]
        self.assertIn("select-window", " ".join(argv))
        tui2 = self._bare({"type": "pane", "node": "local",
                           "session": "s1", "socket": "default",
                           "pane_id": "%3"})
        with patch.object(self.nav.TreeNavigatorTUI,
                           "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI,
                           "_focus_opened_window", return_value=True), \
             patch("subprocess.Popen") as popen2:
            tui2.action_open_terminals("full")
        self.assertIn("select-pane", " ".join(popen2.call_args.args[0]))

    def test_open_from_socket_respects_swarm_worker_col2_order(self):
        sock = {"type": "socket", "node": "local", "name": "work",
                "data": {"sessions": [dict(self._t("w1", sock="work")),
                                      dict(self._t("w2", sock="work")),
                                      dict(self._t("coord", sock="work"))]}}
        tui = self._bare(sock)
        col2 = [
            {"type": "swarm_group", "coordinator_session": "coord", "node": "local"},
            {"type": "swarm_worker", "session": "w2", "name": "w2", "socket": "work", "node": "local"},
            dict(self._t("coord", sock="work")),
            {"type": "swarm_worker", "session": "w1", "name": "w1", "socket": "work", "node": "local"},
        ]
        with patch.object(self.nav.TreeNavigatorTUI, "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI, "_focus_opened_window", return_value=True), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=col2), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("full")
        got = [" ".join(c.args[0]).split("attach -t ")[1].split()[0]
               for c in popen.call_args_list]
        self.assertEqual(got, ["w2", "coord", "w1"])

    def test_open_non_active_socket_falls_back_to_col2_sort(self):
        sock = {"type": "socket", "node": "local", "name": "other",
                "data": {"sessions": [dict(self._t("zeta", sock="other")),
                                      dict(self._t("alpha", sock="other"))]}}
        tui = self._bare(sock)
        tui._col_sort = {1: "asc"}
        # col2 currently displays a different socket
        other_col2 = [dict(self._t("unrelated", sock="work"))]
        with patch.object(self.nav.TreeNavigatorTUI, "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI, "_focus_opened_window", return_value=True), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=other_col2), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("full")
        got = [" ".join(c.args[0]).split("attach -t ")[1].split()[0]
               for c in popen.call_args_list
               if "attach -t " in " ".join(c.args[0])]
        self.assertEqual(got, ["alpha", "zeta"])

    def test_wait_window_mapped_detects_niri_title(self):
        from unittest.mock import MagicMock
        fake_res = MagicMock(returncode=0, stdout='[{"title": "󰚩 local/s1"}]')
        # Unwrap the class-wide _wait_window_mapped stub for this test only.
        self._wwm_patch.stop()
        try:
            with patch("shutil.which", return_value="/usr/bin/niri"), \
                 patch.object(self.nav.TreeNavigatorTUI, "_niri_ipc_query",
                              return_value=None), \
                 patch("subprocess.run", return_value=fake_res):
                self.assertTrue(
                    self.nav.TreeNavigatorTUI._wait_window_mapped("󰚩 local/s1", timeout=0.05))
                self.assertFalse(
                    self.nav.TreeNavigatorTUI._wait_window_mapped("󰚩 local/missing", timeout=0.02))
        finally:
            self._wwm_patch.start()

    def test_bulk_open_orders_space_tagged_targets_by_col2_rank(self):
        s1 = dict(self._t("s1"), rank=1)
        s2 = dict(self._t("s2"), rank=2)
        s3 = dict(self._t("s3"), rank=3)
        # Tagged out of rank order: #3, #1, #2
        tui = self._bare(s3, {"k3": self._t("s3"), "k1": self._t("s1"), "k2": self._t("s2")})
        with patch.object(self.nav.TreeNavigatorTUI, "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI, "_focus_opened_window", return_value=True) as focus, \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[s1, s2, s3]), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("full")
        got = [" ".join(c.args[0]).split("attach -t ")[1].split()[0]
               for c in popen.call_args_list]
        self.assertEqual(got, ["s1", "s2", "s3"])
        self.assertIn("s1", focus.call_args.args[0])
        self.assertIn("[#1→#3]", tui._status)

    def test_bulk_open_expands_node_in_col2_sort_order(self):
        node = {"type": "node", "id": "local",
                "data": {"sockets": [
                    {"name": "s1", "sessions": [dict(self._t("zeta", sock="s1"))]},
                    {"name": "s2", "sessions": [dict(self._t("alpha", sock="s2"))]}]}}
        tui = self._bare(node)
        tui._col_sort = {1: "asc"}
        with patch.object(self.nav.TreeNavigatorTUI, "_ensure_foot_server", return_value=False), \
             patch.object(self.nav.TreeNavigatorTUI, "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI, "_focus_opened_window", return_value=True), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[]), \
             patch("shutil.which", return_value="/usr/bin/foot"), \
             patch("subprocess.Popen") as popen:
            tui.action_open_terminals("fast")
        got = [" ".join(c.args[0]).split("attach -t ")[1].split()[0]
               for c in popen.call_args_list]
        self.assertEqual(got, ["alpha", "zeta"])

    def test_mux_ctrl_o_and_ctrl_e_bulk_open_marked_cards_in_rank_order(self):
        from unittest.mock import MagicMock
        from magic import trix_mux
        app = MagicMock()
        saved = dict(trix_mux._MUX)
        try:
            trix_mux._MUX.clear()
            trix_mux._MUX.update({
                "rows": [
                    {"node": "local", "socket": "work", "session": "s1", "pane_id": "%1", "_rank": 1},
                    {"node": "local", "socket": "work", "session": "s2", "pane_id": "%2", "_rank": 2},
                    {"node": "local", "socket": "work", "session": "s3", "pane_id": "%3", "_rank": 3},
                ],
                "idx": 1,
                "marked_keys": {("local", "work", "%3"), ("local", "work", "%1")},
            })
            self.assertTrue(trix_mux.handle_key(app, "\x0f"))
            app.action_open_terminals.assert_called_once()
            mode, kwargs = app.action_open_terminals.call_args.args[0], app.action_open_terminals.call_args.kwargs
            self.assertEqual(mode, "full")
            self.assertEqual([t["session"] for t in kwargs["targets"]], ["s1", "s3"])
            self.assertEqual([t["_rank"] for t in kwargs["targets"]], [1, 3])

            app.action_open_terminals.reset_mock()
            trix_mux._MUX["marked_keys"] = set()
            self.assertTrue(trix_mux.handle_key(app, "\x05"))
            mode2, kwargs2 = app.action_open_terminals.call_args.args[0], app.action_open_terminals.call_args.kwargs
            self.assertEqual(mode2, "fast")
            self.assertEqual([t["session"] for t in kwargs2["targets"]], ["s2"])
        finally:
            trix_mux._MUX.clear()
            trix_mux._MUX.update(saved)

    def test_top_n_count_prefix_opens_and_tags_from_rank_1_with_ranked_titles(self):
        s1 = dict(self._t("s1"), rank=1)
        s2 = dict(self._t("s2"), rank=2)
        s3 = dict(self._t("s3"), rank=3)
        # Cursor is on s3 (#3), NOT #1
        tui = self._bare(s3)
        with patch.object(self.nav.TreeNavigatorTUI, "_reap_dead_terminals", return_value=0), \
             patch.object(self.nav.TreeNavigatorTUI, "_focus_opened_window", return_value=True) as focus, \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[s1, s2, s3]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI, "_resolve_target_display",
                          return_value=(None, None, "test")), \
             patch("subprocess.Popen") as popen:
            tui.domain = self.nav.DOMAIN_FLEET
            tui.files_mode = False
            tui.interact_mode = self.nav.INTERACT_NORMAL
            tui.input_mode = False
            tui.handle_key("2")
            self.assertIn("Top 2", tui._status)
            tui.handle_key("\x0f")
        self.assertEqual(popen.call_count, 2)
        titles = [c.args[0][c.args[0].index("-T") + 1] for c in popen.call_args_list]
        self.assertEqual(titles, ["[#1] 󰚩 local/s1", "[#2] 󰚩 local/s2"])
        focus.assert_called_once_with("[#1] 󰚩 local/s1", niri_socket=None)

        # Count + Space tags Top-N from #1; Count + Esc clears buffer
        with patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[s1, s2, s3]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]):
            tui.handle_key("2")
            tui.handle_key(" ")
            self.assertEqual(len(tui.selected_targets), 2)
            tui.handle_key("3")
            tui.handle_key("\x1b")
            self.assertEqual(getattr(tui, "_rank_count_buf", ""), "")
            self.assertIn("cleared", tui._status.lower())

    def test_mux_top_n_count_prefix_opens_and_marks_from_rank_1(self):
        from unittest.mock import MagicMock
        from magic import trix_mux
        app = MagicMock()
        saved = dict(trix_mux._MUX)
        try:
            trix_mux._MUX.clear()
            trix_mux._MUX.update({
                "rows": [
                    {"node": "local", "socket": "work", "session": "s1", "pane_id": "%1", "_rank": 1},
                    {"node": "local", "socket": "work", "session": "s2", "pane_id": "%2", "_rank": 2},
                    {"node": "local", "socket": "work", "session": "s3", "pane_id": "%3", "_rank": 3},
                ],
                "idx": 2,  # focused on #3
                "marked_keys": set(),
            })
            self.assertTrue(trix_mux.handle_key(app, "2"))
            self.assertTrue(trix_mux.handle_key(app, "\x05"))
            mode, kwargs = app.action_open_terminals.call_args.args[0], app.action_open_terminals.call_args.kwargs
            self.assertEqual(mode, "fast")
            self.assertEqual([t["session"] for t in kwargs["targets"]], ["s1", "s2"])

            self.assertTrue(trix_mux.handle_key(app, "2"))
            self.assertTrue(trix_mux.handle_key(app, " "))
            self.assertEqual(trix_mux._MUX["marked_keys"],
                             {("local", "work", "%1"), ("local", "work", "%2")})
        finally:
            trix_mux._MUX.clear()
            trix_mux._MUX.update(saved)

    def test_top_n_clamped_status_backspace_edit_and_tagged_summary(self):
        from unittest.mock import patch
        s1 = dict(self._t("s1"), rank=1)
        s2 = dict(self._t("s2"), rank=2)
        s3 = dict(self._t("s3"), rank=3)
        tui = self._bare(s1)
        tui.domain = self.nav.DOMAIN_FLEET
        tui.files_mode = False
        tui.interact_mode = self.nav.INTERACT_NORMAL
        tui.input_mode = False
        tui.col2_idx = 0
        with patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[s1, s2, s3]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]):
            tui.handle_key("1")
            self.assertIn("Top 1/3", tui._status)
            tui.handle_key("9")
            # 19 clamped to 3/3 in status
            self.assertIn("Top 3/3", tui._status)
            tui.handle_key("\x7f")
            self.assertEqual(tui._rank_count_buf, "1")
            self.assertIn("Top 1/3", tui._status)
            tui.handle_key("\x7f")
            self.assertEqual(tui._rank_count_buf, "")
            self.assertIn("cleared", tui._status.lower())

            # Smart-toggle: partial selection -> tags all #1..#2; full -> untags #1..#2
            tui.selected_targets[tui._get_target_key(s1)] = dict(s1)
            tui.action_tag_top_n(2)
            self.assertEqual(len(tui.selected_targets), 2)
            summary = tui._format_tagged_rank_summary()
            self.assertIn("2 tagged (#1, #2)", summary)
            tui.action_tag_top_n(2)
            self.assertEqual(len(tui.selected_targets), 0)

    def test_col2_and_mux_top_n_preview_highlights(self):
        from unittest.mock import MagicMock
        from magic import trix_mux
        s1 = dict(self._t("s1"), rank=1)
        s2 = dict(self._t("s2"), rank=2)
        s3 = dict(self._t("s3"), rank=3)
        tui = self._bare(s3)
        tui.domain = self.nav.DOMAIN_FLEET
        tui.files_mode = False
        tui.rename_target = None
        tui._rank_count_buf = "2"
        tui.col2_idx = 2
        tui.col2_scroll = 0
        tui.active_col = 1
        tui.selected_targets = {}
        tui.staged_move_targets = []
        rendered = "\n".join(tui._render_col2([s1, s2, s3], 80, 12))
        self.assertIn("\x1b[1;30;43m[#1]\x1b[0m", rendered)
        self.assertIn("\x1b[1;30;43m[#2]\x1b[0m", rendered)
        self.assertIn("\x1b[2;36m[#3]\x1b[0m", rendered)

        app = MagicMock()
        app._col_sort = {1: "newest"}
        saved = dict(trix_mux._MUX)
        try:
            trix_mux._MUX.clear()
            trix_mux._MUX.update({
                "rows": [
                    {"node": "local", "socket": "work", "session": "s1", "pane_id": "%1", "rank": 1},
                    {"node": "local", "socket": "work", "session": "s2", "pane_id": "%2", "rank": 2},
                    {"node": "local", "socket": "work", "session": "s3", "pane_id": "%3", "rank": 3},
                ],
                "idx": 2,
                "marked_keys": {("local", "work", "%1"), ("local", "work", "%3")},
            })
            self.assertTrue(trix_mux.handle_key(app, "1"))
            self.assertIn("Mux Top 1/3", app.set_status.call_args.args[0])
            self.assertTrue(trix_mux.handle_key(app, "9"))
            self.assertIn("Mux Top 3/3", app.set_status.call_args.args[0])
            keybar = trix_mux._render_mux_keybar(app, trix_mux._MUX, trix_mux._MUX["rows"][2], 120)
            self.assertIn("MUX TOP-3/3", keybar)
            header = trix_mux._render_mux_header(
                app, trix_mux._MUX, "local", "work", "s1", trix_mux._MUX["rows"], trix_mux._MUX["rows"][2], "grid", 140)
            self.assertIn("Marked:2 (#1,#3)", header)
            self.assertTrue(trix_mux.handle_key(app, "\x7f"))
            self.assertEqual(trix_mux._MUX["_rank_count_buf"], "1")
            self.assertTrue(trix_mux.handle_key(app, "\x7f"))
            self.assertNotIn("_rank_count_buf", trix_mux._MUX)
            self.assertIn("cleared", app.set_status.call_args.args[0].lower())
        finally:
            trix_mux._MUX.clear()
            trix_mux._MUX.update(saved)

    def test_tree_search_live_readback_confirm_and_select_bulk_open(self):
        from unittest.mock import patch
        s1 = dict(self._t("s1"), rank=1)
        s2 = dict(self._t("s2"), rank=2)
        s3 = dict(self._t("s3"), rank=3)
        tui = self._bare(s1)
        tui.domain = self.nav.DOMAIN_FLEET
        tui.files_mode = False
        tui.interact_mode = self.nav.INTERACT_SEARCH
        tui.search_mode = True
        tui.search_query = "needle"
        tui._search_highlight_terms = ["needle"]
        tui._search_case = False
        tui._search_regex = False
        tui.active_col = 1
        tui.col2_idx = 0
        tui.col2_scroll = 0
        tui.selected_targets = {}
        tui.staged_move_targets = []
        tui.rename_target = None
        tui._search_col_hits = {0: {}, 1: {1: {"label": 0, "readback": 1}, 2: {"label": 0, "readback": 1}}}
        tui.search_matches = [
            {"col": 1, "idx": 2, "source": "readback", "line_idx": 99, "score": 1.0},  # stale line_idx=99
            {"col": 1, "idx": 1, "source": "readback", "line_idx": 0, "score": 1.0},
        ]

        live_map = {
            "s3": ["hdr", "found needle here", "tail"],
            "s2": ["another needle line"],
            "s1": ["nothing here"],
        }

        def _fake_rb(it, use_search_snapshot=False, max_lines=200):
            return list(live_map.get(it["session"], []))

        with patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[s1, s2, s3]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_item_readback_lines", side_effect=_fake_rb):
            # Stepping to match 0 (s3) re-anchors stale line_idx=99 -> live line 1 and marks confirmed
            tui._apply_search_match(tui.search_matches[0])
            self.assertEqual(tui.col2_idx, 2)
            self.assertEqual(tui._search_target_line, 1)
            k3 = tui._get_target_key(s3)
            self.assertTrue(tui._search_confirmed_rb.get(k3))

            col2_rendered = "\n".join(tui._render_col2([s1, s2, s3], 80, 12))
            self.assertIn("[rb:1 ✓]", col2_rendered)

            # Live verification helper confirms pane shows term
            v_ok = tui._verify_live_readback_match(s3, "needle", lines_override=live_map["s3"])
            self.assertTrue(v_ok["confirmed"])
            self.assertEqual(v_ok["first_line_idx"], 1)
            v_no = tui._verify_live_readback_match(s1, "needle", lines_override=live_map["s1"])
            self.assertFalse(v_no["confirmed"])

            # Ctrl+Space toggles current matched item (s3) while staying in search
            tui.handle_search_mode_key("\x00")
            self.assertEqual(set(tui.selected_targets.keys()), {k3})
            self.assertTrue(tui.search_mode)

            # Ctrl+A smart-selects all matched items (s3 and s2) while staying in search
            tui.handle_search_mode_key("\x01")
            self.assertEqual(len(tui.selected_targets), 2)
            self.assertTrue(tui.search_mode)

            # Ctrl+E bulk-opens selected matched items in rank order (#2 s2 before #3 s3)
            with patch.object(self.nav.TreeNavigatorTUI, "_reap_dead_terminals", return_value=0), \
                 patch.object(self.nav.TreeNavigatorTUI, "_focus_opened_window", return_value=True) as focus, \
                 patch.object(self.nav.TreeNavigatorTUI, "_ensure_foot_server", return_value=False), \
                 patch.object(self.nav.TreeNavigatorTUI, "_resolve_target_display",
                              return_value=(None, None, "test")), \
                 patch("subprocess.Popen") as popen:
                tui.handle_search_mode_key("\x05")
            self.assertFalse(tui.search_mode)
            self.assertEqual(popen.call_count, 2)
            titles = [c.args[0][c.args[0].index("-T") + 1] for c in popen.call_args_list]
            self.assertEqual(titles, ["[#2] 󰚩 local/s2", "[#3] 󰚩 local/s3"])
            focus.assert_called_once_with("[#2] 󰚩 local/s2", niri_socket=None)

    def test_mux_search_live_readback_confirm_and_select_bulk_open(self):
        from unittest.mock import MagicMock, patch
        from magic import trix_mux
        app = MagicMock()
        saved = dict(trix_mux._MUX)
        try:
            trix_mux._MUX.clear()
            rows = [
                {"node": "local", "socket": "work", "session": "s1", "pane_id": "%1", "rank": 1},
                {"node": "local", "socket": "work", "session": "s2", "pane_id": "%2", "rank": 2},
                {"node": "local", "socket": "work", "session": "s3", "pane_id": "%3", "rank": 3},
            ]
            trix_mux._MUX.update({
                "rows": rows,
                "idx": 0,
                "filter_active": True,
                "filter_query": "needle",
                "search_hl_terms": ["needle"],
                "search_matched_rows": {1, 2},
                "search_row_counts": {1: 1, 2: 1},
                "marked_keys": set(),
            })
            with patch.object(
                trix_mux, "_mux_row_readback_lines",
                side_effect=lambda st, r: ["hdr", "live needle hit", "end"] if r["session"] in ("s2", "s3") else ["quiet"]
            ):
                trix_mux._mux_apply_search_match(app, trix_mux._MUX, {"row_idx": 2, "line_idx": 99, "total_lines": 100})
                self.assertEqual(trix_mux._MUX["idx"], 2)
                self.assertIn(2, trix_mux._MUX["search_confirmed_rows"])

            # Ctrl+Space marks s3, Ctrl+A marks all matched (s2, s3), Ctrl+O bulk-opens in rank order
            self.assertTrue(trix_mux.handle_key(app, "\x00"))
            self.assertEqual(trix_mux._MUX["marked_keys"], {("local", "work", "%3")})
            self.assertTrue(trix_mux._MUX["filter_active"])

            self.assertTrue(trix_mux.handle_key(app, "\x01"))
            self.assertEqual(trix_mux._MUX["marked_keys"],
                             {("local", "work", "%2"), ("local", "work", "%3")})

            self.assertTrue(trix_mux.handle_key(app, "\x0f"))
            self.assertFalse(trix_mux._MUX["filter_active"])
            mode, kwargs = app.action_open_terminals.call_args.args[0], app.action_open_terminals.call_args.kwargs
            self.assertEqual(mode, "full")
            self.assertEqual([t["session"] for t in kwargs["targets"]], ["s2", "s3"])
        finally:
            trix_mux._MUX.clear()
            trix_mux._MUX.update(saved)

    def test_search_filter_deep_scan_cache_and_incremental_narrowing(self):
        from unittest.mock import MagicMock, patch
        from magic import trix_mux
        s1 = dict(self._t("s1"), rank=1)
        s2 = dict(self._t("s2"), rank=2)
        s3 = dict(self._t("s3"), rank=3)
        tui = self._bare(s1)
        tui.domain = self.nav.DOMAIN_FLEET
        tui.files_mode = False
        tui.interact_mode = self.nav.INTERACT_SEARCH
        tui.search_mode = True
        tui.active_col = 1
        tui.col2_idx = 0
        tui.col2_scroll = 0
        tui.selected_targets = {}
        tui.staged_move_targets = []
        tui.rename_target = None
        tui._search_scope = "all"
        tui._search_case = False
        tui._search_regex = False
        tui._search_deep_scan = False
        tui._search_all_fleet = False
        tui._search_filter_matches = False

        parallel_calls = []

        def _fake_parallel(items, max_lines=500):
            parallel_calls.append(max_lines)
            return [
                ["nothing here"],
                ["\x1b[32mneed\x1b[0m something"],
                ["\x1b[31mneedle\x1b[0m hit"],
            ]

        with patch.object(self.nav.TreeNavigatorTUI, "_get_col2_items", return_value=[s1, s2, s3]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col1_items", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_readback_lines_parallel", side_effect=_fake_parallel), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_col2_item_readback_lines", return_value=[]), \
             patch.object(self.nav.TreeNavigatorTUI, "_get_search_mod", return_value=None):
            # Initial query "need" fetches once with default 500-line budget
            tui._run_column_search("need", jump=True)
            self.assertEqual(parallel_calls, [500])
            self.assertEqual(tui._search_prev_state["matched_indices"], {1, 2})

            # Extending "need" -> "needle" narrows incrementally without re-fetching
            tui._run_column_search("needle", jump=True)
            self.assertEqual(parallel_calls, [500])
            self.assertEqual(tui._search_prev_state["matched_indices"], {2})

            # Ctrl+F filters Col 2 to matching items only (s3)
            tui.handle_search_mode_key("\x06")
            self.assertTrue(tui._search_filter_matches)
            rendered = "\n".join(tui._render_col2([s1, s2, s3], 80, 12))
            self.assertIn("[#3]", rendered)
            self.assertNotIn("[#1]", rendered)
            self.assertNotIn("[#2]", rendered)

            # Alt+D toggles deep 2000-line scan and re-runs
            tui.handle_search_mode_key("\x1bd")
            self.assertTrue(tui._search_deep_scan)
            self.assertEqual(parallel_calls[-1], 2000)

            # Alt+G toggles all-fleet search scope
            tui.handle_search_mode_key("\x1bg")
            self.assertTrue(tui._search_all_fleet)

        # Mux View pre-stripped cache + incremental narrowing
        app = MagicMock()
        saved = dict(trix_mux._MUX)
        rb_calls = []
        try:
            trix_mux._MUX.clear()
            rows = [
                {"node": "local", "socket": "work", "session": "s1", "pane_id": "%1", "rank": 1},
                {"node": "local", "socket": "work", "session": "s2", "pane_id": "%2", "rank": 2},
                {"node": "local", "socket": "work", "session": "s3", "pane_id": "%3", "rank": 3},
            ]
            trix_mux._MUX.update({"rows": rows, "idx": 0, "filter_active": True})
            rb_data = {
                "s1": ["quiet"],
                "s2": ["\x1b[32mneed\x1b[0m only"],
                "s3": ["\x1b[31mneedle\x1b[0m hit"],
            }

            def _mux_rb(st, r):
                rb_calls.append(r["session"])
                return rb_data[r["session"]]

            with patch.object(trix_mux, "_mux_row_readback_lines", side_effect=_mux_rb), \
                 patch.object(trix_mux, "_mux_search_mod", return_value=None):
                trix_mux._mux_run_search(app, trix_mux._MUX, "need", jump=False)
                self.assertEqual(trix_mux._MUX["search_matched_rows"], {1, 2})
                rb_calls.clear()
                trix_mux._mux_run_search(app, trix_mux._MUX, "needle", jump=False)
                # Narrowing skipped s1 completely
                self.assertEqual(rb_calls, ["s2", "s3"])
                self.assertEqual(trix_mux._MUX["search_matched_rows"], {2})
        finally:
            trix_mux._MUX.clear()
            trix_mux._MUX.update(saved)


if __name__ == "__main__":
    unittest.main()
