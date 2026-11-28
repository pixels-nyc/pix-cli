#!/usr/bin/env python3
"""trix multi-session registry: concurrent guards must all acquire.

Regression test: two InstanceGuard sessions (simulating two terminals)
must both register, both appear in list_active_instances(), and release()
must remove only its own entry. Stale PID entries are reaped.
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

GUARD_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "instance_guard.py")


def load_guard():
    spec = importlib.util.spec_from_file_location("trix_instance_guard",
                                                  GUARD_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["trix_instance_guard"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestMultiSessionRegistry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = load_guard()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env_patch = patch.dict(os.environ,
                                    {"XDG_RUNTIME_DIR": self.tmp.name})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _fake_pid(self, pid):
        return patch.multiple(
            self.g, is_process_alive=lambda p: p in (os.getpid(), pid))

    def test_concurrent_guards_both_acquire(self):
        g1 = self.g.InstanceGuard(mode="tui")
        ok1, info1 = g1.acquire()
        self.assertTrue(ok1)
        self.assertIsNone(info1)

        # Second session while the first is live: must also acquire.
        with patch.object(os, "getpid", return_value=4193141), \
                self._fake_pid(4193141):
            g2 = self.g.InstanceGuard(mode="tui")
            ok2, info2 = g2.acquire()
            self.assertTrue(ok2)
            self.assertIsNone(info2)

        with self._fake_pid(4193141):
            live = self.g.list_active_instances()
        pids = {d["pid"] for d in live}
        self.assertIn(os.getpid(), pids)
        self.assertIn(4193141, pids)

        # Release of one session keeps the other.
        g1.release()
        with self._fake_pid(4193141):
            live = self.g.list_active_instances()
        pids = {d["pid"] for d in live}
        self.assertNotIn(os.getpid(), pids)
        self.assertIn(4193141, pids)
        with patch.object(os, "getpid", return_value=4193141):
            g2b = self.g.InstanceGuard(mode="tui")
            g2b.acquired = True
            g2b._file_path = self.g._session_path(4193141)
            g2b.release()
        self.assertEqual(self.g.list_active_instances(), [])

    def test_stale_entries_reaped(self):
        sess_dir = self.g.sessions_dir()
        (sess_dir / "4199999.json").write_text(
            json.dumps({"pid": 4199999, "started_at": 1.0,
                        "last_input_at": 1.0}), encoding="utf-8")
        self.assertFalse(self.g.is_process_alive(4199999))
        self.assertEqual(self.g.list_active_instances(), [])
        self.assertFalse((sess_dir / "4199999.json").exists())

    def test_status_lists_all_sessions(self):
        g1 = self.g.InstanceGuard(mode="tui")
        g1.acquire()
        with patch.object(os, "getpid", return_value=4193142):
            g2 = self.g.InstanceGuard(mode="popup")
            g2.acquire()
        try:
            with self._fake_pid(4193142):
                out = self.g.format_status()
                js = json.loads(self.g.format_status(as_json=True))
            self.assertIn("2 sessions", out)
            self.assertTrue(js["active"])
            self.assertEqual(js["count"], 2)
        finally:
            g1.release()
            with patch.object(os, "getpid", return_value=4193142):
                g2b = self.g.InstanceGuard(mode="popup")
                g2b.acquired = True
                g2b._file_path = self.g._session_path(4193142)
                g2b.release()


if __name__ == "__main__":
    unittest.main()
