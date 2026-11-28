#!/usr/bin/env python3
"""trix spawn on empty/stale sockets: spawn_socket and spawn_agent must not lie.

Regression guard for empty-harness-socket spawns (agy/opencode/lazy-term sit
at zero sessions while their socket files exist; unmapped sockets like grok
have no socket file at all):

- spawn_socket surfaces tmux's real stderr instead of claiming success.
- spawn_socket honours the socket the row was opened from (no modal
  re-pick that can drift to the wrong socket).
- spawn_socket removes a stale (non-socket) file blocking the server.
- spawn_agent omits --hat for the trix-only "raw" persona: pix has no
  such hat and fails the spawn with "Hat 'raw' not found".
- spawn_agent quotes the composed fallback command so multi-word
  objectives survive `bash -l -c`.

Hermetic: tmux/agent/hat binaries stubbed, no threads run to completion.
"""
import importlib.util
import os
import shlex
import stat
import sys
import tempfile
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


class _FakeState:
    def __init__(self):
        self.refreshed = 0

    def refresh_local(self):
        self.refreshed += 1

    def refresh_remote(self):
        self.refreshed += 1


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestSpawnOnEmptySocket(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def _bare(self):
        inst = self.nav.TreeNavigatorTUI.__new__(self.nav.TreeNavigatorTUI)
        inst.state = _FakeState()
        inst.status_message = ""
        inst.spawn_modal_open = False
        inst.spawn_modal_node = "local"
        inst.spawn_is_agent = False
        inst.spawn_step = 0
        inst.spawn_modal_idx = 0
        inst.spawn_harness_idx = 0
        inst.spawn_hat_idx = 0
        inst.spawn_objective = ""
        inst.spawn_session_name = "main"
        inst.spawn_input_active = False
        inst.spawn_auto_mode = True
        inst.spawn_empty_confirm = False
        inst._render_dirty = False
        # _focus_session walks the columns after a dispatch; tests stub it.
        inst._focus_session = lambda *a, **k: None
        return inst

    def test_spawn_socket_reports_tmux_failure(self):
        tui = self._bare()
        tui.action_open_spawn_modal("local")
        tui.spawn_modal_idx = 0  # default socket
        tui.spawn_session_name = "main"  # duplicate -> tmux refuses
        with patch("tree_navigator.subprocess.run",
                   return_value=_Result(1, "", "duplicate session: main")):
            tui.handle_spawn_modal_key("\r")
        self.assertFalse(tui.spawn_modal_open)
        self.assertIn("duplicate session", tui.status_message)
        self.assertNotIn("Spawned", tui.status_message)

    def test_spawn_socket_stays_on_row_socket(self):
        tui = self._bare()
        tui.action_open_spawn_modal("local")
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            return _Result(0, "", "")

        with patch("tree_navigator.subprocess.run", side_effect=fake_run):
            tui.spawn_modal_idx = 3  # muse preset
            tui.spawn_session_name = "trix-1"
            tui.handle_spawn_modal_key("\r")
        argv = seen["cmd"]
        self.assertIn("new-session", argv)
        sock_idx = argv.index("-S") + 1 if "-S" in argv else -1
        self.assertNotEqual(sock_idx, -1)
        self.assertTrue(argv[sock_idx].endswith("/muse"),
                        f"spawn left the row socket: {argv}")
        self.assertIn("trix-1", argv)

    def test_spawn_socket_clears_stale_socket_file(self):
        tmp = tempfile.mkdtemp(prefix="pixos-trix-spawn-")
        stale = os.path.join(tmp, "opencode")
        with open(stale, "w", encoding="utf-8") as f:
            f.write("not a socket")
        self.assertFalse(stat.S_ISSOCK(os.stat(stale).st_mode))
        real_expanduser = os.path.expanduser

        def fake_expanduser(path):
            if path == "~/.config/tmux/sockets/opencode":
                return stale
            return real_expanduser(path)

        with patch("tree_navigator.os.path.expanduser",
                   side_effect=fake_expanduser):
            self.nav._clear_stale_socket_file("opencode")
        self.assertFalse(os.path.exists(stale),
                         "stale non-socket file must be cleared before spawn")
        try:
            os.rmdir(tmp)
        except OSError:
            pass

    def test_spawn_socket_keeps_live_socket_file(self):
        tmp = tempfile.mkdtemp(prefix="pixos-trix-spawn-")
        fake_sock = os.path.join(tmp, "muse")
        with open(fake_sock, "w", encoding="utf-8") as f:
            f.write("x")
        real_expanduser = os.path.expanduser

        def fake_expanduser(path):
            if path == "~/.config/tmux/sockets/muse":
                return fake_sock
            return real_expanduser(path)

        real_stat = os.stat

        def fake_stat(path):
            if path == fake_sock:
                class _S:
                    st_mode = stat.S_IFSOCK | 0o700
                return _S()
            return real_stat(path)

        with patch("tree_navigator.os.path.expanduser",
                   side_effect=fake_expanduser), \
                patch("tree_navigator.os.stat", side_effect=fake_stat):
            self.nav._clear_stale_socket_file("muse")
        self.assertTrue(os.path.exists(fake_sock),
                        "live socket must never be unlinked")
        os.unlink(fake_sock)
        try:
            os.rmdir(tmp)
        except OSError:
            pass

    def _agent_at_step2(self, hat_idx):
        tui = self._bare()
        tui.action_open_spawn_modal("local", is_agent=True)
        tui.spawn_step = 2
        tui.spawn_hat_idx = hat_idx
        try:
            opencode = [i for i, h in
                        enumerate(self.nav.AGENT_HARNESS_PRESETS)
                        if h[0] == "opencode"][0]
        except IndexError:
            opencode = 0
        tui.spawn_harness_idx = opencode
        return tui

    def _raw_hat_idx(self):
        for i, h in enumerate(self.nav.AGENT_HAT_PRESETS):
            if h[0] == "raw":
                return i
        self.fail("no raw hat preset")

    def test_spawn_agent_raw_hat_omits_hat_flag(self):
        tui = self._agent_at_step2(self._raw_hat_idx())
        tui.spawn_objective = "hello world"
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = list(cmd)
            return _Result(0, "", "")

        with patch("tree_navigator.subprocess.run",
                   side_effect=fake_run), \
                patch("tree_navigator.threading.Thread") as mock_thread:
            mock_thread.side_effect = lambda target, daemon: _RunNow(target)
            tui.handle_spawn_modal_key("\r")
        cmd = seen.get("cmd", [])
        self.assertEqual(cmd[:3], ["agent", "spawn", "opencode"])
        self.assertNotIn("--hat", cmd)
        self.assertNotIn("raw", cmd)
        self.assertIn("hello world", cmd)

    def test_spawn_agent_hatted_still_passes_hat_flag(self):
        dev = [i for i, h in enumerate(self.nav.AGENT_HAT_PRESETS)
               if h[0] == "developer"][0]
        tui = self._agent_at_step2(dev)
        tui.spawn_objective = "ship it"
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = list(cmd)
            return _Result(0, "", "")

        with patch("tree_navigator.subprocess.run",
                   side_effect=fake_run), \
                patch("tree_navigator.threading.Thread") as mock_thread:
            mock_thread.side_effect = lambda target, daemon: _RunNow(target)
            tui.handle_spawn_modal_key("\r")
        cmd = seen.get("cmd", [])
        self.assertIn("--hat", cmd)
        self.assertIn("developer", cmd)

    def test_spawn_agent_fallback_shell_quotes_objective(self):
        tui = self._agent_at_step2(self._raw_hat_idx())
        tui.spawn_objective = "say hello; rm -rf /tmp/x"
        seen = {}

        def fake_run(cmd, **kw):
            seen.setdefault("cmds", []).append(list(cmd))
            if cmd[:3] == ["agent", "spawn", "opencode"]:
                raise FileNotFoundError("no agent binary")
            return _Result(0, "", "")

        with patch("tree_navigator.subprocess.run",
                   side_effect=fake_run), \
                patch("tree_navigator.threading.Thread") as mock_thread:
            mock_thread.side_effect = lambda target, daemon: _RunNow(target)
            tui.handle_spawn_modal_key("\r")
        fallback = [c for c in seen.get("cmds", []) if "new-session" in c]
        self.assertTrue(fallback, f"no tmux fallback issued: {seen}")
        argv = fallback[0]
        # argv form: ... new-session -d -s <name> bash -l -c <quoted script>
        self.assertIn("bash", argv)
        script = argv[-1]
        quoted = shlex.quote("say hello; rm -rf /tmp/x")
        self.assertIn(quoted, script,
                      f"fallback must quote the objective: {script}")
        self.assertNotIn("--hat", argv)
        self.assertNotIn("raw", argv)
        self.assertIn("queued", tui.status_message)

    def test_spawn_agent_failed_run_surfaces_error_no_fallback(self):
        tui = self._agent_at_step2(self._raw_hat_idx())
        tui.spawn_objective = "hello"
        seen = {}

        def fake_run(cmd, **kw):
            seen.setdefault("cmds", []).append(list(cmd))
            return _Result(1, "", "Error: Hat 'raw' not found (see: pix hats)")

        with patch("tree_navigator.subprocess.run",
                   side_effect=fake_run), \
                patch("tree_navigator.threading.Thread") as mock_thread:
            mock_thread.side_effect = lambda target, daemon: _RunNow(target)
            tui.handle_spawn_modal_key("\r")
        fallback = [c for c in seen.get("cmds", []) if "new-session" in c]
        self.assertFalse(fallback,
                         f"failed run must not double-spawn: {seen}")
        self.assertIn("Hat 'raw' not found", tui.status_message)


class PaneDisplayTitleTest(unittest.TestCase):
    """pane_display_command prefers pinned pane titles over interpreter names.

    Regression guard for the aaa spawn: TUI panes run under python3, so
    tmux reports pane_current_command='python3'. Pinned titles set at
    spawn (select-pane -T) name the actual tool (tasks/notes/calendar).
    """

    def test_interpreter_command_prefers_pane_title(self):
        nav = load_nav()
        self.assertEqual(
            nav.pane_display_command(
                {"command": "python3", "pane_title": "tasks", "node": "local"}),
            "tasks")

    def test_empty_title_falls_back_to_command(self):
        nav = load_nav()
        self.assertEqual(
            nav.pane_display_command(
                {"command": "python3", "pane_title": "", "node": "local"}),
            "python3")

    def test_real_command_ignores_title(self):
        nav = load_nav()
        self.assertEqual(
            nav.pane_display_command(
                {"command": "nvim", "pane_title": "tasks", "node": "local"}),
            "nvim")


class SpaceGroupSelectTest(unittest.TestCase):
    """Space on a socket/node container selects everything it holds.

    Socket rows expand to their sessions, session rows to their panes,
    node rows to their sockets; headers stay unselectable.
    """

    def _tui(self):
        nav = load_nav()
        tui = nav.TreeNavigatorTUI.__new__(nav.TreeNavigatorTUI)
        tui.selected_targets = {}
        tui.staged_move_targets = []
        tui.set_status = lambda *a, **k: None
        tui.active_col = 1
        tui.col1_idx = 0
        tui.col2_idx = 0
        tui.domain = 0
        tui.get_provider = lambda d: None
        tui._get_col1_items = lambda: []
        tui._get_col2_items = lambda: []
        return tui

    def test_space_on_socket_selects_all_sessions(self):
        tui = self._tui()
        tui.get_selected_target = lambda: {
            "type": "socket", "name": "aaa", "node": "local",
            "sessions": [{"name": "s1"}, {"name": "s2"}]}
        tui.action_toggle_select()
        self.assertEqual(len(tui.selected_targets), 2)
        tui.action_toggle_select()
        self.assertEqual(len(tui.selected_targets), 0)

    def test_space_on_session_selects_all_panes(self):
        tui = self._tui()
        tui.get_selected_target = lambda: {
            "type": "session", "session": "s1", "socket": "aaa",
            "node": "local",
            "panes": [{"pane_id": "%0"}, {"pane_id": "%1"}]}
        tui.action_toggle_select()
        self.assertEqual(len(tui.selected_targets), 2)

    def test_space_on_node_selects_all_sockets(self):
        tui = self._tui()
        tui.get_selected_target = lambda: {
            "type": "node", "id": "local", "node": "local",
            "data": {"sockets": [{"name": "aaa"}, {"name": "agy"}]}}
        tui.action_toggle_select()
        self.assertEqual(len(tui.selected_targets), 2)

    def test_space_on_header_selects_nothing(self):
        tui = self._tui()
        tui.get_selected_target = lambda: {"type": "socket_hdr"}
        tui.action_toggle_select()
        self.assertEqual(len(tui.selected_targets), 0)


class _RunNow:
    """threading.Thread stand-in that runs the target synchronously."""

    def __init__(self, target):
        self._target = target

    def start(self):
        self._target()


if __name__ == "__main__":
    unittest.main()
