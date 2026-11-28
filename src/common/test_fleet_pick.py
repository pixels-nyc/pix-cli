#!/usr/bin/env python3
"""test_fleet_pick.py — Unit tests for the shared TUI node picker."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common import fleet_pick as fp


class FakeUi:
    def __init__(self, picks=(), texts=()):
        self.picks = list(picks)
        self.texts = list(texts)
        self.notes = []

    def pick(self, title, rows, help="", annotations=None):
        self.last_rows = list(rows)
        if not self.picks:
            return None
        return self.picks.pop(0)

    def text(self, prompt, hidden=False):
        if not self.texts:
            return None
        return self.texts.pop(0)

    def note(self, msg):
        self.notes.append(msg)


def _hosts(*names, online=True):
    return [{"hostname": n, "online": online,
             "source": "tailscale+pixos_devices+ssh", "is_self": False}
            for n in names]


class PickNodeTests(unittest.TestCase):
    def test_local_choice_returns_none(self):
        ui = FakeUi(picks=[0])
        with patch.object(fp, "_fleet_names", return_value=["bl"]):
            self.assertIsNone(fp.pick_node(ui))

    def test_node_choice_returns_name(self):
        ui = FakeUi(picks=[3])
        with patch.object(fp, "_fleet_names", return_value=["bl", "zb"]):
            self.assertEqual(fp.pick_node(ui), "zb")

    def test_cancel_returns_cancelled(self):
        ui = FakeUi(picks=[])
        with patch.object(fp, "_fleet_names", return_value=["bl"]):
            self.assertEqual(fp.pick_node(ui), fp.CANCELLED)

    def test_auto_pick_resolves(self):
        ui = FakeUi(picks=[1])
        with patch.object(fp, "_fleet_names", return_value=["bl"]), \
             patch.object(fp, "_auto_pick",
                          return_value=("inspiron", "least-loaded")) as ap:
            self.assertEqual(fp.pick_node(ui), "inspiron")
            ap.assert_called_once()

    def test_auto_pick_failure_notes_and_cancels(self):
        ui = FakeUi(picks=[1])
        with patch.object(fp, "_fleet_names", return_value=["bl"]), \
             patch.object(fp, "_auto_pick", return_value=(None, "none")):
            self.assertEqual(fp.pick_node(ui), fp.CANCELLED)
        self.assertTrue(ui.notes)

    def test_no_nodes_lists_local_only(self):
        ui = FakeUi(picks=[0])
        with patch.object(fp, "_fleet_names", return_value=[]):
            self.assertIsNone(fp.pick_node(ui))
        self.assertEqual(len(ui.last_rows), 1)


if __name__ == "__main__":
    unittest.main()
