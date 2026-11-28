#!/usr/bin/env python3
"""test_trix_mux_list.py — mux list layout previews every pane; passthrough batches.

- list layout renders a short preview under EVERY pane row, not just
  the highlighted one, so all panes read as open.
- passthrough buffers printable keys and flushes ONE send-keys -l per
  burst (subprocess per keystroke = visible lag).

Run:  python3 test_trix_mux_list.py
"""
import os
import sys
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import trix_mux as mux


class _App:
    def __init__(self):
        self.dirty = 0
        self.status = ""

    def mark_dirty(self):
        self.dirty += 1

    def set_status(self, s):
        self.status = s


def _rows(n=2):
    return [{"session": "aaa", "window_id": "@1", "wname": "?",
             "pane_id": f"%{14 + i}", "active": i == 0,
             "cmd": "python3", "socket": "aaa"} for i in range(n)]


class ListPreviewCase(unittest.TestCase):
    def _render(self, rows, w=100, h=40):
        mux._MUX.update({"on": True, "rows": rows,
                         "scope": "local/aaa/aaa/",
                         "built_at": 9999999999.0, "cache": {},
                         "busy": False, "idx": 0, "layout": "list"})
        app = _App()
        with patch.object(mux, "resolve_scope",
                          return_value=("local", "aaa", "aaa", "")), \
             patch.object(mux, "_run",
                          return_value="p1\np2\np3\n"):
            return "\n".join(mux.render_grid(app, w, h))

    def test_every_pane_gets_preview(self):
        text = self._render(_rows(2))
        # Both pane rows present...
        self.assertIn("%14 python3", text)
        self.assertIn("%15 python3", text)
        # ...and preview content appears more than once (per-pane,
        # indented under each row — not a single highlighted block).
        self.assertGreater(text.count("p1"), 1,
                           f"expected per-pane previews, saw:\n{text}")

    def test_many_panes_still_fit(self):
        text = self._render(_rows(6), h=30)
        self.assertLessEqual(len(text.splitlines()), 30)


class EnterRowCase(unittest.TestCase):
    def test_enter_switches_pinned_viewer_and_exits(self):
        mux._MUX.update({"on": True, "rows": _rows(1),
                         "scope": "local/aaa/aaa/",
                         "built_at": 9999999999.0, "cache": {},
                         "busy": False, "idx": 0, "layout": "list"})
        app = _App()
        calls = []
        with patch.object(mux, "resolve_scope",
                          return_value=("local", "aaa", "aaa", "")), \
             patch.object(mux, "_run", return_value="2\n"), \
             patch.object(mux.subprocess, "run",
                          side_effect=lambda c, **k: calls.append(c)), \
             patch.dict(mux.os.environ, {"TRIX_BASE_CLIENT": "/dev/pts/31"}):
            mux.handle_key(app, "\r")
        flat = [" ".join(c) for c in calls]
        self.assertTrue(any("switch-client" in c and "-c /dev/pts/31" in c
                            and "=aaa:2" in c for c in flat),
                        f"expected pinned switch to =aaa:2, saw: {flat}")
        self.assertTrue(any("select-pane" in c and "%14" in c for c in flat),
                        f"expected select-pane %14, saw: {flat}")
        self.assertFalse(mux._MUX.get("on"))
        self.assertNotIn("pass", mux._MUX)

    def test_enter_without_pin_switches_current(self):
        mux._MUX.update({"on": True, "rows": _rows(1),
                         "scope": "local/aaa/aaa/",
                         "built_at": 9999999999.0, "cache": {},
                         "busy": False, "idx": 0, "layout": "list"})
        app = _App()
        calls = []
        with patch.object(mux, "resolve_scope",
                          return_value=("local", "aaa", "aaa", "")), \
             patch.object(mux, "_run", return_value=""), \
             patch.object(mux.subprocess, "run",
                          side_effect=lambda c, **k: calls.append(c)), \
             patch.dict(mux.os.environ, {}, clear=True):
            mux.handle_key(app, "\r")
        flat = [" ".join(c) for c in calls]
        self.assertTrue(any("switch-client" in c and " -c " not in c
                            for c in flat),
                        f"expected unpinned switch-client, saw: {flat}")


class PassthroughBatchCase(unittest.TestCase):
    def _app(self):
        mux._MUX.update({"on": True, "rows": _rows(1), "scope": "s",
                         "built_at": 9999999999.0, "cache": {},
                         "busy": False, "idx": 0, "pass": True,
                         "pt_buf": []})
        return _App()

    def test_burst_is_one_send_keys(self):
        app = self._app()
        calls = []
        # First key sees more input pending (buffered), second ends
        # the burst (flushed as one send-keys -l).
        pending = [[["x"]], [[], [], []]]
        with patch.object(mux, "resolve_scope",
                          return_value=("local", "aaa", "aaa", "")), \
             patch.object(mux.subprocess, "run",
                          side_effect=lambda c, **k: calls.append(c)), \
             patch("select.select", side_effect=lambda *a, **k: pending.pop(0)):
            mux.handle_key(app, "h")
            mux.handle_key(app, "i")
        sends = [c for c in calls if "send-keys" in c]
        self.assertEqual(len(sends), 1, f"saw: {sends}")
        self.assertIn("-l", sends[0])
        self.assertTrue(any("hi" in str(c) for c in sends),
                        f"expected batched 'hi', saw: {sends}")

    def test_esc_flushes_pending_batch(self):
        app = self._app()
        mux._MUX["pt_buf"] = ["a", "b"]
        calls = []
        with patch.object(mux, "resolve_scope",
                          return_value=("local", "aaa", "aaa", "")), \
             patch.object(mux.subprocess, "run",
                          side_effect=lambda c, **k: calls.append(c)):
            mux.handle_key(app, "\x1b")
        sends = [c for c in calls if "send-keys" in c]
        self.assertTrue(any("ab" in str(c) for c in sends),
                        f"expected flushed 'ab' batch, saw: {sends}")
        self.assertNotIn("pass", mux._MUX)


if __name__ == "__main__":
    unittest.main()
