#!/usr/bin/env python3
"""test_trix_popup_base_client.py — capsule popup Enter steers the viewer.

Covers TRIX_BASE_CLIENT (set by back_to_trix.sh from the capsule click's
-c <client>): popup Enter must switch that pinned client, falling back to
sibling-guess only when the env is empty, and never switching the popup's
own client. Hermetic: subprocess/env stubbed, no threads run.

Run:  python3 test_trix_popup_base_client.py
"""
import importlib.util
import os
import sys
import unittest
from unittest.mock import patch

NAV_PATH = "trix"


def load_nav():
    import importlib.machinery
    loader = importlib.machinery.SourceFileLoader("trix_capsule", NAV_PATH)
    spec = importlib.util.spec_from_loader("trix_capsule", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["trix_capsule"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _bare(nav):
    inst = nav.TreeNavigatorTUI.__new__(nav.TreeNavigatorTUI)
    inst.state = type("S", (), {"paused": False})()
    inst.status_message = ""
    inst.running = True
    inst.stream_manager = type("SM", (), {"attach": lambda *a, **k: None,
                                          "detach": lambda *a, **k: None})()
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


def _run(nav, inst, target, base_client=None):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd) if isinstance(cmd, list) else cmd)
        if cmd[:3] == ["tmux", "display-message", "-p"]:
            fmt = cmd[-1]
            if "socket_path" in fmt:
                return _Result(0, SOCK_PATH + "\n")
            if "client_name" in fmt:
                return _Result(0, "popup_cli\n")
            if "session_name" in fmt:
                return _Result(0, "trix\n")
        if cmd[:2] == ["tmux", "list-clients"]:
            return _Result(0, "popup_cli __popup\nbase_cli main\n")
        return _Result(0, "")

    def fake_popen(cmd, **kw):
        calls.append(list(cmd) if isinstance(cmd, list) else cmd)
        m = _Result(0, "")
        m.pid = 12345
        return m

    env = {"PATH": "/usr/bin", "TMUX": "/tmp/x,1,2", "TRIX_POPUP": "1"}
    if base_client is not None:
        env["TRIX_BASE_CLIENT"] = base_client
    with patch.object(nav.subprocess, "run", side_effect=fake_run), \
         patch.object(nav.subprocess, "Popen", side_effect=fake_popen), \
         patch.object(nav.subprocess, "call",
                      side_effect=lambda c, **k: calls.append(list(c)) or 0), \
         patch.dict(nav.os.environ, env, clear=True), \
         patch.object(nav.TreeNavigatorTUI, "_term_leave_screen",
                      lambda s: None), \
         patch.object(nav.TreeNavigatorTUI, "_term_enter_screen",
                      lambda s: None), \
         patch.object(nav.TreeNavigatorTUI, "_ensure_local_socket_back_nav",
                      lambda s, x: None), \
         patch.object(nav, "pane_is_own_pane", lambda *a: False), \
         patch.object(nav.TreeNavigatorTUI, "_get_col1_items", lambda s: []), \
         patch.object(nav.TreeNavigatorTUI, "_get_col2_items", lambda s: []):
        inst.action_attach(target)
    return calls


def _flat(calls):
    return [" ".join(c) if isinstance(c, list) else c for c in calls]


class TestCapsulePopupBaseClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nav = load_nav()

    def _tgt(self):
        return {"type": "session", "node": "local",
                "socket": os.path.basename(SOCK_PATH),
                "session": "work", "name": "work"}

    def test_pinned_client_preferred(self):
        inst = _bare(self.nav)
        flat = _flat(_run(self.nav, inst, self._tgt(),
                          base_client="base_cli"))
        self.assertTrue(any("switch-client" in c and "-c base_cli" in c
                            for c in flat),
                        f"expected pinned switch-client -c base_cli, saw: {flat}")
        self.assertFalse(inst.running)

    def test_empty_env_falls_back_to_sibling(self):
        inst = _bare(self.nav)
        flat = _flat(_run(self.nav, inst, self._tgt(), base_client=""))
        self.assertTrue(any("switch-client" in c and "-c base_cli" in c
                            for c in flat),
                        f"expected sibling-guess switch-client, saw: {flat}")
        self.assertFalse(inst.running)

    def test_self_client_never_switched(self):
        inst = _bare(self.nav)
        flat = _flat(_run(self.nav, inst, self._tgt(),
                          base_client="popup_cli"))
        # Own client name must not be used as the -c target.
        self.assertFalse(any("switch-client" in c and "-c popup_cli" in c
                             for c in flat),
                         f"must not switch popup-owned client, saw: {flat}")


if __name__ == "__main__":
    unittest.main()
