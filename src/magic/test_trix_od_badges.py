#!/usr/bin/env python3
"""planning/62 D3: origin/destination badges in trix columns.

Covers trix_columns pure helpers (badge strings, destination
rollups, session origin→destination pairing) plus the tree_navigator
format_od_badges wrapper. Hermetic: no terminal, no tmux, no DB.
"""
import importlib.util
import os
import sys
import unittest

MAGIC_DIR = os.path.dirname(os.path.abspath(__file__))


def load(name):
    path = os.path.join(MAGIC_DIR, name)
    spec = importlib.util.spec_from_file_location(name.replace("/", "_").replace(".py", ""), path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod.__name__] = mod
    spec.loader.exec_module(mod)
    return mod


trix_columns = load("trix_columns.py")


class TestD3Badges(unittest.TestCase):
    def test_badge_strings(self):
        self.assertEqual(trix_columns.format_origin_badge("zb:main"), "\U0001F4BB zb:main")
        self.assertEqual(trix_columns.format_destination_badge("bl"), "\U0001F680 bl")
        self.assertIn("\u2192", trix_columns.format_od_pair("zb:main", "bl"))

    def test_badge_defaults(self):
        self.assertIn("local:main", trix_columns.format_origin_badge(""))
        self.assertIn("local", trix_columns.format_destination_badge(""))

    def test_destination_rollups_skip_completed(self):
        tasks = [
            {"id": 1, "status": "pending", "destination": "bl"},
            {"id": 2, "status": "pending", "destination": "bl"},
            {"id": 3, "status": "completed", "destination": "bl"},
            {"id": 4, "status": "pending"},
        ]
        self.assertEqual(trix_columns.destination_rollups(tasks), {"bl": 2, "local": 1})

    def test_attach_rollups(self):
        items = [{"type": "node", "id": "bl"}, {"type": "socket", "name": "s"}]
        trix_columns.attach_destination_rollups(items, [{"status": "pending", "destination": "bl"}])
        self.assertEqual(items[0]["dest_routed"], 1)
        self.assertNotIn("dest_routed", items[1])

    def test_solve_od_pair(self):
        by_id = {7: {"origin": "zb:main", "destination": "bl"}}
        pair = trix_columns.solve_od_pair("task-7-subtask-3", by_id)
        self.assertIn("zb:main", pair)
        self.assertIn("bl", pair)
        self.assertEqual(trix_columns.solve_od_pair("weird-name", by_id), "")
        self.assertEqual(trix_columns.solve_od_pair("task-9", by_id), "")


if __name__ == "__main__":
    unittest.main()
