#!/usr/bin/env python3
"""test_remote_group.py — Tests for remote group list/show/explain."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import remote


def _pane(session="dev", window="1", cwd="~/pixos",
          command="bash", title="bash"):
    return {"session": session, "window": window, "cwd": cwd,
            "command": command, "title": title}


class TestLocalPanes(unittest.TestCase):
    def test_parses_pane_lines(self):
        out = "dev|1|~/pixos|bash|bash\nops|0|/tmp|ssh|ssh bl\nbad-line\n"
        with patch("subprocess.check_output", return_value=out):
            panes = remote.get_local_tmux_panes()
        self.assertEqual(len(panes), 2)
        self.assertEqual(panes[0]["session"], "dev")
        self.assertEqual(panes[1]["title"], "ssh bl")

    def test_missing_tmux_is_empty(self):
        with patch("subprocess.check_output",
                   side_effect=FileNotFoundError("no tmux")):
            self.assertEqual(remote.get_local_tmux_panes(), [])


class TestResolvePane(unittest.TestCase):
    def test_row_shape_and_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "pixos")
            os.makedirs(os.path.join(repo, ".git"))
            row = remote.resolve_pane_grouping(
                "tp", _pane(cwd=repo, command="bash"), ["bl", "tp"])
        self.assertEqual(row["node"], "tp")
        self.assertEqual(row["project"], "pixos")
        self.assertEqual(row["label"], "pixos")
        self.assertTrue(row["reasons"])

    def test_remote_command_labels_device(self):
        home = os.path.expanduser("~")
        row = remote.resolve_pane_grouping(
            "tp", _pane(cwd=home, command="ssh super@bl",
                        title="super@bl"), ["bl"])
        self.assertEqual(row["device"], "bl")
        self.assertIsNone(row["project"])
        self.assertEqual(row["label"], "bl @ Remote")


class TestCollectGroupings(unittest.TestCase):
    def test_local_only(self):
        with patch.object(remote, "discover_hosts", return_value=[]), \
             patch.object(remote, "local_device_tag", return_value="tp"), \
             patch.object(remote, "get_local_tmux_panes",
                          return_value=[_pane(cwd="/tmp/x")]):
            rows = remote.collect_groupings(nodes=[], include_local=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["node"], "tp")

    def test_remote_fanout_and_error_row(self):
        def fake_query(host, category="all"):
            if host == "bl":
                return {"grouping": [_pane(session="gpu")]}
            return {"error": "boom"}
        with patch.object(remote, "discover_hosts", return_value=[]), \
             patch.object(remote, "query_remote_runtime",
                          side_effect=fake_query), \
             patch.object(remote, "read_stored_groupings", return_value=[]):
            rows = remote.collect_groupings(nodes=["bl", "zb"],
                                            include_local=False)
        by_node = {r["node"]: r for r in rows}
        self.assertEqual(by_node["bl"]["session"], "gpu")
        self.assertEqual(by_node["zb"]["error"], "boom")

    def test_malformed_snapshot_is_error_row(self):
        with patch.object(remote, "discover_hosts", return_value=[]), \
             patch.object(remote, "query_remote_runtime",
                          return_value={"grouping": "junk"}):
            rows = remote.collect_groupings(nodes=["bl"], include_local=False)
        self.assertEqual(rows[0]["error"], "malformed grouping snapshot")


class TestDoGroup(unittest.TestCase):
    def _args(self, **kw):
        base = {"group_cmd": "list", "node": None, "json": True,
                "pattern": "", "device": None, "cwd": None, "app": None,
                "title": None, "session": None, "command": None}
        base.update(kw)
        return SimpleNamespace(**base)

    def test_explain_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            remote.do_group(self._args(
                group_cmd="explain", cwd=os.path.expanduser("~"),
                app="kitty", title="[bl] kitty"))
        data = json.loads(buf.getvalue())
        self.assertEqual(data["label"], "bl @ Remote")
        self.assertIn("device", data["key"])

    def test_explain_text(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            remote.do_group(self._args(group_cmd="explain", json=False,
                                       cwd="/tmp/x", app="firefox"))
        self.assertIn("web", buf.getvalue())

    def test_list_local_json(self):
        rows = [{"node": "tp", "session": "dev", "label": "pixos",
                 "project": "pixos"}]
        buf = io.StringIO()
        with patch.object(remote, "collect_groupings",
                          return_value=rows) as mcollect, \
             redirect_stdout(buf):
            remote.do_group(self._args(node="local"))
        mcollect.assert_called_once_with(nodes=[], include_local=True)
        self.assertEqual(json.loads(buf.getvalue()), rows)

    def test_show_filters_pattern(self):
        rows = [{"node": "tp", "session": "dev", "label": "pixos",
                 "project": "pixos", "reasons": []},
                {"node": "tp", "session": "ops", "label": "term",
                 "project": None, "reasons": []}]
        buf = io.StringIO()
        with patch.object(remote, "collect_groupings", return_value=rows), \
             redirect_stdout(buf):
            remote.do_group(self._args(group_cmd="show", pattern="pix",
                                       node="local"))
        data = json.loads(buf.getvalue())
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["label"], "pixos")

    def test_remote_node_resolves_host(self):
        hosts = [{"hostname": "inspiron"}]
        with patch.object(remote, "discover_hosts", return_value=hosts), \
             patch.object(remote, "collect_groupings",
                          return_value=[]) as mcollect, \
             redirect_stdout(io.StringIO()):
            remote.do_group(self._args(node="insp"))
        mcollect.assert_called_once_with(nodes=["inspiron"],
                                         include_local=False)


class TestGroupingQuery(unittest.TestCase):
    def test_category_passthrough(self):
        payload = {"grouping": [_pane()], "queried_at": 1.0}
        proc = subprocess.CompletedProcess([], 0, stdout=json.dumps(payload),
                                           stderr="")
        with patch("subprocess.run", return_value=proc):
            data = remote.query_remote_runtime("bl", category="grouping")
        self.assertEqual(data, {"grouping": [_pane()]})

    def test_query_script_collects_panes(self):
        self.assertIn("list-panes", remote.REMOTE_QUERY_SCRIPT)
        self.assertIn("get_grouping", remote.REMOTE_QUERY_SCRIPT)


if __name__ == "__main__":
    unittest.main()
