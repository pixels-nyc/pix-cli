#!/usr/bin/env python3
"""test_agents.py — Tier 1 tests for `dev agents` cross-node overview.

Covers local-ledger reads (stubbed reader), remote fetch parsing
(stubbed runner), @node badging, and collect_agents aggregation.
No SSH, no real ledger.
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

DEV_DIR = str(Path(__file__).resolve().parent)
CLI_SRC = str(Path(__file__).resolve().parent.parent)
for _p in (CLI_SRC, DEV_DIR):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, CLI_SRC)
sys.path.append(DEV_DIR)

from dev import agents as agents_mod


def _proc(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class TestLocalRuns(unittest.TestCase):
    def test_reader_rows_pass_through(self):
        rows = [{"run_id": "muse/a", "state": "running",
                 "harness": "muse"}]
        got = agents_mod.local_runs(
            reader=lambda status=None, limit=0: rows)
        self.assertEqual(got, rows)

    def test_reader_exception_yields_empty(self):
        def boom(status=None, limit=0):
            raise OSError("no db")
        self.assertEqual(agents_mod.local_runs(reader=boom), [])

    def test_all_status_passes_none(self):
        seen = {}
        def reader(status=None, limit=0):
            seen["status"] = status
            return []
        agents_mod.local_runs(status="all", reader=reader)
        self.assertIsNone(seen["status"])


class TestFetchRemoteRuns(unittest.TestCase):
    def test_parses_runs_list(self):
        payload = json.dumps([{"run_id": "agy/x", "state": "running"}])
        runner = lambda *a, **k: _proc(payload)
        got = agents_mod.fetch_remote_runs(["bl"], runner=runner)
        self.assertEqual(got["bl"]["runs"][0]["run_id"], "agy/x")
        self.assertIsNone(got["bl"]["error"])

    def test_live_flag_for_running(self):
        seen = {}
        def runner(argv, **kw):
            seen["cmd"] = argv[-1]
            return _proc("[]")
        agents_mod.fetch_remote_runs(["bl"], status="running",
                                     runner=runner)
        self.assertIn("--live", seen["cmd"])
        agents_mod.fetch_remote_runs(["bl"], status="history",
                                     runner=runner)
        self.assertIn("--history", seen["cmd"])

    def test_unreachable(self):
        runner = lambda *a, **k: _proc("", "Connection timed out", 255)
        got = agents_mod.fetch_remote_runs(["ghost"], runner=runner)
        self.assertIsNone(got["ghost"]["runs"])
        self.assertIn("unreachable", got["ghost"]["error"])

    def test_garbage_output(self):
        runner = lambda *a, **k: _proc("hello\n")
        got = agents_mod.fetch_remote_runs(["bl"], runner=runner)
        self.assertIn("unparseable", got["bl"]["error"])

    def test_timeout_never_raises(self):
        def runner(argv, **kw):
            raise subprocess.TimeoutExpired(cmd=argv, timeout=1)
        got = agents_mod.fetch_remote_runs(["bl"], runner=runner)
        self.assertIn("timed out", got["bl"]["error"])


class TestCollectAgents(unittest.TestCase):
    def _reader(self, status=None, limit=0):
        return [{"run_id": "muse/a", "state": "running",
                 "harness": "muse", "hat": "developer", "task_id": "7"}]

    def test_local_badges_unbadged_remote_badged(self):
        payload = json.dumps([{"run_id": "agy/x", "state": "idle",
                               "harness": "agy"}])
        runner = lambda *a, **k: _proc(payload)
        with mock.patch.object(agents_mod, "self_host",
                               return_value="tp"):
            got = agents_mod.collect_agents(
                hosts=["bl"], reader=self._reader, runner=runner)
        badges = [r["badge"] for r in got["agents"]]
        self.assertIn("muse/a", badges)
        self.assertIn("agy/x@bl", badges)
        self.assertEqual(got["errors"], {})

    def test_remote_error_collected(self):
        runner = lambda *a, **k: _proc("", "boom", 255)
        with mock.patch.object(agents_mod, "self_host",
                               return_value="tp"):
            got = agents_mod.collect_agents(
                hosts=["ghost"], reader=self._reader, runner=runner)
        self.assertEqual(len(got["agents"]), 1)
        self.assertIn("ghost", got["errors"])

    def test_empty_everywhere(self):
        with mock.patch.object(agents_mod, "self_host",
                               return_value="tp"):
            got = agents_mod.collect_agents(
                hosts=[], reader=lambda status=None, limit=0: [])
        self.assertEqual(got, {"agents": [], "errors": {}})

    def test_none_fields_coerce_to_empty(self):
        def reader(status=None, limit=0):
            return [{"run_id": "muse/a", "state": None, "harness": None,
                     "hat": None, "task_id": None}]
        with mock.patch.object(agents_mod, "self_host",
                               return_value="tp"):
            got = agents_mod.collect_agents(hosts=[], reader=reader)
        row = got["agents"][0]
        self.assertEqual(row["hat"], "")
        self.assertEqual(row["task"], "")
        self.assertEqual(row["harness"], "")
        # Human render must not raise on coerced rows.
        rendered = (f"{row['badge']:<28} {row['state']:<10} "
                    f"{row['harness']:<10} {row['hat']:<12} {row['task']}")
        self.assertIn("muse/a", rendered)


if __name__ == "__main__":
    unittest.main()
