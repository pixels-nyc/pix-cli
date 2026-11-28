#!/usr/bin/env python3
"""trix spawn-agent modal: nav-socket default, dynamic hats, multiline intake."""
import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trix_spawn as ts  # noqa: E402
from test_trix_spawn_socket import TestSpawnOnEmptySocket as _B  # noqa: E402


class _Base(unittest.TestCase):
    setUpClass = _B.__dict__["setUpClass"]
    _bare = _B.__dict__["_bare"]


del _B


class TestSpawnHelpers(unittest.TestCase):
    PRESETS = [("agy", ""), ("claude", ""), ("muse", "")]

    def test_socket_beats_default(self):
        self.assertEqual(ts.harness_index_for_socket(self.PRESETS, "muse", "agy"), 2)

    def test_default_when_socket_unknown(self):
        self.assertEqual(ts.harness_index_for_socket(self.PRESETS, "weird", "claude"), 1)
        self.assertEqual(ts.harness_index_for_socket(self.PRESETS, None, "nope"), 0)

    def test_hats_discovered_raw_last(self):
        rows = ts.hat_presets()
        ids = [r[0] for r in rows]
        self.assertEqual(ids[-1], "raw")
        self.assertIn("developer", ids)
        self.assertIn("coordinator", ids)

    def test_wrap_objective_keeps_tail(self):
        out = ts.wrap_objective("\n".join(str(i) for i in range(20)), 10, 4)
        self.assertEqual(out[0], "…")
        self.assertEqual(out[-1], "19")
        self.assertEqual(len(out), 4)


class TestSpawnModal(_Base):
    def test_open_preselects_nav_socket(self):
        tui = self._bare()
        names = [h[0] for h in self.nav.AGENT_HARNESS_PRESETS]
        if "muse" not in names:
            self.skipTest("muse harness not registered")
        tui.action_open_spawn_modal("local", is_agent=True, socket="muse")
        self.assertEqual(names[tui.spawn_harness_idx], "muse")

    def test_alt_enter_and_backslash_make_newlines(self):
        tui = self._bare()
        tui.action_open_spawn_modal("local", is_agent=True)
        tui.spawn_step = 2
        for k in "ab":
            tui.handle_spawn_modal_key(k)
        tui.handle_spawn_modal_key("\x1b\r")
        tui.handle_spawn_modal_key("c")
        tui.handle_spawn_modal_key("\\")
        tui.handle_spawn_modal_key("\r")
        tui.handle_spawn_modal_key("d")
        self.assertEqual(tui.spawn_objective, "ab\nc\nd")

    def _typed(self, tui, text):
        for k in text:
            tui.handle_spawn_modal_key(k)

    def _dispatch(self, tui):
        from unittest.mock import patch
        from test_trix_spawn_socket import _Result, _RunNow
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = list(cmd)
            return _Result(0, "", "")

        with patch("tree_navigator.subprocess.run", side_effect=fake_run), \
                patch("tree_navigator.threading.Thread") as mt:
            mt.side_effect = lambda target, daemon: _RunNow(target)
            tui.handle_spawn_modal_key("\r")
        return seen.get("cmd")

    def _form(self):
        tui = self._bare()
        tui.action_open_spawn_modal("local", is_agent=True)
        tui.spawn_step = 2
        return tui

    def test_tab_cycles_fields_and_types_into_each(self):
        tui = self._form()
        self._typed(tui, "obj")
        tui.handle_spawn_modal_key("\t")
        self._typed(tui, "/tmp")
        tui.handle_spawn_modal_key("\t")
        self._typed(tui, "must pass")
        tui.handle_spawn_modal_key("\t")
        self._typed(tui, "ctx.md")
        tui.handle_spawn_modal_key("\t")
        self.assertEqual(tui.spawn_field, 4)
        tui.handle_spawn_modal_key(" ")
        self.assertFalse(tui.spawn_auto_mode)
        tui.handle_spawn_modal_key("\t")
        self.assertEqual(tui.spawn_field, 0)
        tui.handle_spawn_modal_key("\x1b[Z")
        self.assertEqual(tui.spawn_field, 4)
        self.assertEqual((tui.spawn_objective, tui.spawn_workdir,
                          tui.spawn_accept, tui.spawn_context),
                         ("obj", "/tmp", "must pass", "ctx.md"))

    def test_dispatch_passes_dir_and_composed_prompt(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".md") as cf:
            cf.write("CTXBODY")
            cf.flush()
            tui = self._form()
            tui.spawn_objective = "do it"
            tui.spawn_workdir = "/tmp"
            tui.spawn_accept = "tests green"
            tui.spawn_context = cf.name
            cmd = self._dispatch(tui)
        self.assertIn("--dir", cmd)
        self.assertEqual(cmd[cmd.index("--dir") + 1], "/tmp")
        prompt = cmd[3]
        self.assertTrue(prompt.startswith("do it"))
        self.assertIn("## Acceptance criteria\ntests green", prompt)
        self.assertIn("CTXBODY", prompt)

    def test_bad_workdir_or_context_blocks_dispatch(self):
        tui = self._form()
        tui.spawn_objective = "x"
        tui.spawn_workdir = "/nonexistent/zzz"
        self.assertIsNone(self._dispatch(tui))
        self.assertEqual(tui.spawn_field, 1)
        tui = self._form()
        tui.spawn_objective = "x"
        tui.spawn_context = "/nonexistent/ctx.md"
        self.assertIsNone(self._dispatch(tui))
        self.assertEqual(tui.spawn_field, 3)
        self.assertTrue(tui.spawn_modal_open)

    def test_default_hat_from_config(self):
        import tempfile
        from common import defaults
        with tempfile.NamedTemporaryFile("w", suffix=".sh") as f:
            f.write('SPAWN_DEFAULT_HATS="muse=coordinator agy=developer"\n')
            f.flush()
            self.assertEqual(defaults.spawn_default_hat("muse", f.name), "coordinator")
            self.assertEqual(defaults.spawn_default_hat("pi", f.name), "developer")
        presets = [("developer", ""), ("coordinator", ""), ("raw", "")]
        with unittest.mock.patch.object(
                defaults, "spawn_default_hat", return_value="coordinator"):
            self.assertEqual(ts.default_hat_index(presets, "muse"), 1)
        with unittest.mock.patch.object(
                defaults, "spawn_default_hat", return_value="ghost"):
            self.assertEqual(ts.default_hat_index(presets, "muse"), 0)

    def test_render_hat_and_objective_stages(self):
        tui = self._bare()
        tui.action_open_spawn_modal("local", is_agent=True, socket="muse")
        for step in (0, 1, 2):
            tui.spawn_step = step
            tui.spawn_objective = "line1\nline2"
            out = tui._render_spawn_modal([""] * 40, 100, 40)
            self.assertTrue(any("DISPATCH" in ln for ln in out))
            self.assertFalse(any("\n" in ln for ln in out))
            if step == 1:
                hn = min(9, len(self.nav.AGENT_HAT_PRESETS))
                self.assertTrue(any(f"1-{hn}" in ln for ln in out))
            elif step == 2:
                self.assertTrue(any("line1" in ln and "line2" not in ln for ln in out))
                self.assertTrue(any("line2" in ln and "line1" not in ln for ln in out))


if __name__ == "__main__":
    unittest.main()
