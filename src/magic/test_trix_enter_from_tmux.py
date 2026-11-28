#!/usr/bin/env python3
"""trix Enter from inside tmux (full window, not popup): overlay, don't nest.

When trix itself runs inside a tmux window/pane on the base run (TMUX set,
popup_flag != 1) and the selected local target lives on the SAME socket
server, Enter must switch the outer client to the target session/window/pane
and exit trix cleanly — mirroring how trix draws tmux over its own base run.
A blocking `attach-session` here would nest an attach client inside trix's
own pane and wedge the server.

- same-socket session target -> switch-client + running=False, no attach call
- same-socket window target -> switch-client carries :index
- same-socket pane target -> switch-client + select-pane
- cross-socket target -> legacy blocking attach-session (different server)
- popup trix keeps its existing popup path (switch + close popup)

Hermetic: subprocess/env stubbed, no threads run to completion.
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


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeState:
    def __init__(self):
        self.paused = False


class _FakeStream:
    def attach(self, *a, **k):
        pass

    def detach(self):
        pass


def _bare(nav):
    inst = nav.TreeNavigatorTUI.__new__(nav.TreeNavigatorTUI)
    inst.state = _FakeState()
    inst.status_message = ""
    inst.running = True
    inst.stream_manager = _FakeStream()
    inst.interact_mode = 0
    inst.input_mode = False
    inst.magic_modal_open = False
    inst.spawn_modal_open = False
    inst.classifier_menu_open = False
    inst.auto_git_menu_open = False
    inst.layout_preset_menu = False
    inst.active_col = 1
    inst.last_click_idx = -1
    inst.last_click_time = 0.0
    inst.last_col1_idx = -1
    inst.col1_idx = 0
    inst.col2_idx = 0
    inst.col1_scroll = 0
    inst.col2_scroll = 0
    inst.domain = "tmux"
    inst.layout = {"content_h": 20}
    inst.data = {"nodes": []}
    inst._col1_cache = []
    inst._col2_cache = []
    return inst


SOCK_PATH = "/tmp/trix-test-sock"


def _run_with_env(nav, inst, target, tmux_env=True, popup="0", trix_popup=False,
                  list_clients="popup_cli __popup_test\nbase_cli main\n"):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd) if isinstance(cmd, list) else cmd)
        if cmd[:3] == ["tmux", "display-message", "-p"]:
            fmt = cmd[-1]
            if "popup_flag" in fmt:
                return _Result(0, popup + "\n")
            if "socket_path" in fmt:
                return _Result(0, SOCK_PATH + "\n")
            if "client_name" in fmt:
                return _Result(0, "popup_cli\n" if trix_popup else "base_cli\n")
            if "session_name" in fmt:
                return _Result(0, "trix\n")
        if cmd[:2] == ["tmux", "list-clients"]:
            return _Result(0, list_clients)
        return _Result(0, "")

    def fake_popen(cmd, **kw):
        calls.append(list(cmd) if isinstance(cmd, list) else cmd)
        m = _Result(0, "")
        m.pid = 12345
        return m

    env = {"PATH": "/usr/bin", "TMUX": "/tmp/x,1,2"} if tmux_env else {"PATH": "/usr/bin"}
    if trix_popup:
        env["TRIX_POPUP"] = "1"
    with patch.object(nav.subprocess, "run", side_effect=fake_run), \
         patch.object(nav.subprocess, "Popen", side_effect=fake_popen), \
         patch.object(nav.subprocess, "call", side_effect=lambda c, **k: calls.append(list(c)) or 0), \
         patch.dict(nav.os.environ, env, clear=True), \
         patch.object(nav.TreeNavigatorTUI, "_term_leave_screen", lambda s: None), \
         patch.object(nav.TreeNavigatorTUI, "_term_enter_screen", lambda s: None), \
         patch.object(nav.TreeNavigatorTUI, "_ensure_local_socket_back_nav", lambda s, x: None), \
         patch.object(nav, "pane_is_own_pane", lambda *a: False), \
         patch.object(nav.TreeNavigatorTUI, "_get_col1_items", lambda s: []), \
         patch.object(nav.TreeNavigatorTUI, "_get_col2_items", lambda s: []):
        inst.action_attach(target)
    return calls


def _flat_cmds(calls):
    return [" ".join(c) if isinstance(c, list) else c for c in calls]


class TestEnterFromInsideTmux(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def _tgt(self, **kw):
        d = {"type": "session", "node": "local", "socket": "trix-test-sock",
             "session": "work", "name": "work"}
        d.update(kw)
        return d

    def test_same_socket_session_switches_and_exits(self):
        inst = _bare(self.nav)
        calls = _run_with_env(self.nav, inst, self._tgt())
        flat = _flat_cmds(calls)
        self.assertTrue(any("switch-client" in c and "=work" in c for c in flat),
                        f"expected switch-client to =work, saw: {flat}")
        self.assertFalse(any("attach-session" in c for c in flat),
                         f"must not nest attach-session, saw: {flat}")
        self.assertFalse(inst.running)

    def test_same_socket_window_carries_index(self):
        inst = _bare(self.nav)
        calls = _run_with_env(
            self.nav, inst, self._tgt(type="window", index=2, window_index=2))
        flat = _flat_cmds(calls)
        self.assertTrue(any("switch-client" in c and "=work:2" in c for c in flat),
                        f"expected switch-client to =work:2, saw: {flat}")
        self.assertFalse(inst.running)

    def test_same_socket_pane_selects_pane(self):
        inst = _bare(self.nav)
        calls = _run_with_env(self.nav, inst, self._tgt(pane_id="%7"))
        flat = _flat_cmds(calls)
        self.assertTrue(any("select-pane" in c and "%7" in c for c in flat),
                        f"expected select-pane %7, saw: {flat}")
        self.assertFalse(inst.running)

    def test_cross_socket_falls_back_to_attach(self):
        inst = _bare(self.nav)
        calls = _run_with_env(self.nav, inst, self._tgt(socket="other-sock"))
        flat = _flat_cmds(calls)
        self.assertTrue(any("attach-session" in c for c in flat),
                        f"expected legacy attach-session, saw: {flat}")
        self.assertTrue(inst.running)

    def test_popup_same_socket_steers_base_client(self):
        # tmux-hosts-trix: popup trix Enter must switch the BASE client
        # (-c sibling, never the popup-owned client) or defer via
        # run-shell past popup teardown, then exit.
        inst = _bare(self.nav)
        calls = _run_with_env(self.nav, inst, self._tgt(), trix_popup=True)
        flat = _flat_cmds(calls)
        self.assertTrue(
            any("switch-client" in c and "-c base_cli" in c for c in flat)
            or any("run-shell" in c and "switch-client" in c for c in flat),
            f"expected base-client switch-client, saw: {flat}")
        # The popup-owned client must never be switched directly.
        self.assertFalse(any("switch-client" in c and "-t =work" in c
                             and "-c" not in c for c in flat),
                         f"must not switch popup-owned client, saw: {flat}")
        self.assertFalse(any("attach-session" in c for c in flat),
                         f"must not nest attach-session, saw: {flat}")
        self.assertFalse(inst.running)

    def test_popup_no_sibling_defers_via_run_shell(self):
        # No other client visible: defer the switch past popup teardown.
        inst = _bare(self.nav)
        calls = _run_with_env(self.nav, inst, self._tgt(), trix_popup=True,
                              list_clients="popup_cli __popup_test\n")
        flat = _flat_cmds(calls)
        self.assertTrue(any("run-shell" in c and "switch-client" in c for c in flat),
                        f"expected deferred run-shell switch-client, saw: {flat}")
        self.assertFalse(inst.running)


class TestRemoteAttachCarriesFocus(unittest.TestCase):
    """SSH/multifold: remote Enter lands on the exact window/pane."""

    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def _tgt(self, **kw):
        d = {"type": "session", "node": "farhost", "socket": "default",
             "session": "work", "name": "work"}
        d.update(kw)
        return d

    def _ssh_cmd(self, target):
        inst = _bare(self.nav)
        calls = _run_with_env(self.nav, inst, target)
        for c in calls:
            if isinstance(c, list) and c[:2] == ["ssh", "-t"]:
                return c[3]
        self.fail(f"expected ssh -t call, saw: {_flat_cmds(calls)}")

    def test_remote_window_carries_select_window(self):
        cmd = self._ssh_cmd(
            self._tgt(type="window", index=2, window_index=2))
        self.assertIn("select-window -t =work:2", cmd)

    def test_remote_pane_carries_select_pane(self):
        cmd = self._ssh_cmd(self._tgt(pane_id="%7"))
        self.assertIn("select-pane -t %7", cmd)

    def test_remote_session_has_no_focus_selects(self):
        cmd = self._ssh_cmd(self._tgt())
        self.assertNotIn("select-window", cmd)
        self.assertNotIn("select-pane", cmd)


if __name__ == "__main__":
    unittest.main()
