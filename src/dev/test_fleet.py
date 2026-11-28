#!/usr/bin/env python3
"""test_fleet.py — Tier 1 tests for `dev fleet` readiness fan-out.

Covers probe-script parsing, row summarization, host filtering, and
collect_fleet aggregation with stubbed runners (no SSH). One live
test runs the real probe script against a scratch git repo.
"""

import json
import os
import subprocess
import sys
import tempfile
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

from dev import fleet as fleet_mod


def _proc(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _probe_json(**kw):
    base = {"ok": True, "branch": "main", "dirty_count": 3,
            "lane_ahead": 2, "lane_behind": 1, "lane": "node/bl",
            "trunk": "main", "jj_binary": True, "jj_colocated": True,
            "sweeper": {"active": True, "enabled": True}}
    base.update(kw)
    return json.dumps(base)


class TestProbeScript(unittest.TestCase):
    def test_script_is_valid_python(self):
        compile(fleet_mod.probe_script(), "<probe>", "exec")

    def test_parse_probe_ok(self):
        parsed = fleet_mod._parse_probe(_probe_json(branch="dev") + "\n")
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["branch"], "dev")

    def test_parse_probe_garbage(self):
        parsed = fleet_mod._parse_probe("not json\n")
        self.assertFalse(parsed["ok"])

    def test_parse_probe_empty(self):
        self.assertFalse(fleet_mod._parse_probe("")["ok"])


class TestSummarizeRow(unittest.TestCase):
    def test_ok_row(self):
        probe = json.loads(_probe_json(
            merge_conflicts=4, trunk_tip="abc123", trunk_age_days=2,
            conflicts=[{"branch": "conflict/bl-1", "age_days": 9}],
            conflicts_total=12, conflicts_oldest=16))
        row = fleet_mod.summarize_row("bl", probe)
        self.assertEqual(row, {"node": "bl", "local": False,
                               "reachable": True, "branch": "main",
                               "dirty": True, "dirty_count": 3,
                               "lane": "node/bl", "lane_ahead": 2,
                               "lane_behind": 1, "trunk": "main",
                               "jj_binary": True, "jj_colocated": True,
                               "sweeper_active": True,
                               "sweeper_enabled": True,
                               "merge_conflicts": 4,
                               "trunk_tip": "abc123",
                               "trunk_age_days": 2,
                               "conflicts": [{"branch": "conflict/bl-1",
                                              "age_days": 9}],
                               "conflicts_total": 12,
                               "conflicts_oldest": 16})

    def test_jj_fields_default_false(self):
        probe = {"ok": True, "branch": "main", "dirty_count": 0}
        row = fleet_mod.summarize_row("old", probe)
        self.assertFalse(row["jj_binary"])
        self.assertFalse(row["jj_colocated"])

    def test_sweeper_status_matrix(self):
        self.assertEqual(
            fleet_mod.sweeper_status({"sweeper_active": True,
                                      "sweeper_enabled": True}), "on")
        self.assertEqual(fleet_mod.sweeper_status({}), "off")
        self.assertEqual(
            fleet_mod.sweeper_status({"sweeper_active": True,
                                      "sweeper_enabled": False}), "on?")
        self.assertEqual(
            fleet_mod.sweeper_status({"sweeper_active": False,
                                      "sweeper_enabled": True}), "on?")

    def test_sweeper_fields_default_false(self):
        probe = {"ok": True, "branch": "main", "dirty_count": 0}
        row = fleet_mod.summarize_row("old", probe)
        self.assertFalse(row["sweeper_active"])
        self.assertFalse(row["sweeper_enabled"])

    def test_merge_status_matrix(self):
        m = fleet_mod.merge_status
        self.assertEqual(m({"lane_ahead": 0, "merge_conflicts": 0}),
                         "merged")
        self.assertEqual(m({"lane_ahead": 3, "merge_conflicts": 0}),
                         "clean")
        self.assertEqual(m({"lane_ahead": 3, "merge_conflicts": 15}),
                         "~15")
        self.assertEqual(m({"lane_ahead": 3, "merge_conflicts": -1}),
                         "?")
        self.assertEqual(m({"lane_ahead": 3}), "?")
        self.assertEqual(m({}), "merged")

    def test_merge_fields_default(self):
        probe = {"ok": True, "branch": "main", "dirty_count": 0}
        row = fleet_mod.summarize_row("old", probe)
        self.assertEqual(row["merge_conflicts"], -1)
        self.assertEqual(row["trunk_tip"], "")
        self.assertEqual(row["trunk_age_days"], -1)

    def test_conflict_status_matrix(self):
        c = fleet_mod.conflict_status
        self.assertEqual(c({}), "-")
        self.assertEqual(c({"conflicts": []}), "-")
        self.assertEqual(c({"conflicts": [
            {"branch": "conflict/tp-1", "age_days": 2}]}), "1")
        self.assertEqual(c({"conflicts": [
            {"branch": "conflict/tp-1", "age_days": 2},
            {"branch": "conflict/tp-2", "age_days": 9}]}), "2!9d")

    def test_conflict_status_uses_totals(self):
        c = fleet_mod.conflict_status
        row = {"conflicts_total": 90, "conflicts_oldest": 16,
               "conflicts": [{"branch": "conflict/x", "age_days": 0}]}
        self.assertEqual(c(row), "90!16d")
        row = {"conflicts_total": 3, "conflicts_oldest": 1,
               "conflicts": [{"branch": "conflict/x", "age_days": 1}]}
        self.assertEqual(c(row), "3")

    def test_conflicts_default_empty(self):
        probe = {"ok": True, "branch": "main", "dirty_count": 0}
        row = fleet_mod.summarize_row("old", probe)
        self.assertEqual(row["conflicts"], [])
        self.assertEqual(row["conflicts_total"], 0)
        self.assertEqual(row["conflicts_oldest"], -1)

    def test_conflicts_sanitize_bad_entries(self):
        probe = {"ok": True, "branch": "main", "dirty_count": 0,
                 "conflicts": [{"branch": "conflict/a", "age_days": "x"},
                               "junk",
                               {"branch": "conflict/b", "age_days": 3}]}
        row = fleet_mod.summarize_row("n", probe)
        self.assertEqual(row["conflicts"],
                         [{"branch": "conflict/a", "age_days": -1},
                          {"branch": "conflict/b", "age_days": 3}])

    def test_jj_status_matrix(self):
        ok = {"jj_binary": True, "jj_colocated": True}
        self.assertEqual(fleet_mod.jj_status(ok), "ok")
        self.assertEqual(
            fleet_mod.jj_status({"jj_binary": True,
                                 "jj_colocated": False}), "no-coloc")
        self.assertEqual(
            fleet_mod.jj_status({"jj_binary": False,
                                 "jj_colocated": True}), "no-bin")
        self.assertEqual(fleet_mod.jj_status({}), "no-bin")

    def test_clean_row(self):
        row = fleet_mod.summarize_row(
            "tp", json.loads(_probe_json(dirty_count=0)), local=True)
        self.assertTrue(row["reachable"])
        self.assertFalse(row["dirty"])
        self.assertTrue(row["local"])

    def test_error_row(self):
        row = fleet_mod.summarize_row("zb", {"ok": False,
                                             "error": "ssh timed out"})
        self.assertEqual(row, {"node": "zb", "local": False,
                               "reachable": False,
                               "error": "ssh timed out"})


class TestFleetHosts(unittest.TestCase):
    def test_excludes_self_case_insensitive(self):
        me = fleet_mod.self_host()
        hosts = fleet_mod.fleet_hosts(discover=lambda: [
            {"hostname": me.upper()}, {"hostname": "bl"},
            {"hostname": "zb"}, {"hostname": ""}, {}])
        self.assertEqual(hosts, ["bl", "zb"])

    def test_sorted_deduped(self):
        hosts = fleet_mod.fleet_hosts(discover=lambda: [
            {"hostname": "zb"}, {"hostname": "bl"}, {"hostname": "bl"}])
        self.assertEqual(hosts, ["bl", "zb"])


class TestCollectFleet(unittest.TestCase):
    def test_self_only_when_no_hosts(self):
        payload = fleet_mod.collect_fleet(
            hosts=[], local_runner=lambda *a, **k: _proc(_probe_json(
                branch="main", dirty_count=0)))
        self.assertEqual(len(payload["nodes"]), 1)
        self.assertTrue(payload["nodes"][0]["local"])

    def test_no_self_skips_local(self):
        payload = fleet_mod.collect_fleet(
            hosts=[], include_self=False,
            local_runner=lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("local must not run")))
        self.assertEqual(payload["nodes"], [])

    def test_remote_rows_with_isolation(self):
        def fake_remote(argv, **kw):
            host = argv[argv.index("ssh") + 1] if "ssh" in argv else argv[0]
            # multiplex argv: ["ssh", ..., host, cmd] — host is second
            # positional after options; tests pass it through.
            if "bl" in argv[-2]:
                return _proc(_probe_json(lane="node/bl"))
            return _proc("", "Connection timed out", 255)

        with mock.patch.object(fleet_mod, "_remote_mod",
                               side_effect=ImportError("no remote")):
            payload = fleet_mod.collect_fleet(
                hosts=["bl", "ghost"], include_self=False,
                remote_runner=fake_remote, max_workers=1)
        by_node = {r["node"]: r for r in payload["nodes"]}
        self.assertTrue(by_node["bl"]["reachable"])
        self.assertFalse(by_node["ghost"]["reachable"])
        self.assertIn("unreachable", by_node["ghost"]["error"])

    def test_auth_failure_hint(self):
        def fake_remote(argv, **kw):
            return _proc("", "Permission denied (publickey)", 255)

        with mock.patch.object(fleet_mod, "_remote_mod",
                               side_effect=ImportError("no remote")):
            res = fleet_mod.run_probe_remote("bl", runner=fake_remote)
        self.assertFalse(res["ok"])
        self.assertIn("auth failed", res["error"])

    def test_timeout_never_raises(self):
        def fake_remote(argv, **kw):
            raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

        res = fleet_mod.run_probe_remote("bl", runner=fake_remote)
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["error"])


class TestLiveProbe(unittest.TestCase):
    def test_probe_against_scratch_repo(self):
        tmp = Path(tempfile.mkdtemp(prefix="fleet_probe_"))
        try:
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t"],
                           cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "t"],
                           cwd=tmp, check=True, capture_output=True)
            (tmp / "a.txt").write_text("a\n")
            subprocess.run(["git", "add", "a.txt"], cwd=tmp, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "seed"], cwd=tmp,
                           check=True, capture_output=True)
            (tmp / "b.txt").write_text("dirty\n")
            res = fleet_mod.run_probe_local(repo=str(tmp), node="tp")
        finally:
            import shutil
            shutil.rmtree(str(tmp), ignore_errors=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], "main")
        self.assertEqual(res["dirty_count"], 1)
        self.assertEqual(res["lane"], "node/tp")
        self.assertEqual(res["lane_ahead"], 0)
        self.assertIn("jj_binary", res)
        self.assertFalse(res["jj_colocated"])
        # No lane ref: merge leg reports 0 conflicts, trunk tip set.
        self.assertEqual(res["merge_conflicts"], 0)
        self.assertTrue(res["trunk_tip"])
        self.assertGreaterEqual(res["trunk_age_days"], 0)

    def test_probe_counts_merge_conflicts(self):
        tmp = Path(tempfile.mkdtemp(prefix="fleet_merge_"))
        try:
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t"],
                           cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "t"],
                           cwd=tmp, check=True, capture_output=True)
            (tmp / "f.txt").write_text("base\n")
            subprocess.run(["git", "add", "f.txt"], cwd=tmp, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "seed"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-qb", "node/tp"], cwd=tmp,
                           check=True, capture_output=True)
            (tmp / "f.txt").write_text("lane\n")
            subprocess.run(["git", "commit", "-qam", "lane"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=tmp,
                           check=True, capture_output=True)
            (tmp / "f.txt").write_text("trunk\n")
            subprocess.run(["git", "commit", "-qam", "trunk"], cwd=tmp,
                           check=True, capture_output=True)
            res = fleet_mod.run_probe_local(repo=str(tmp), node="tp")
        finally:
            import shutil
            shutil.rmtree(str(tmp), ignore_errors=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["lane_ahead"], 1)
        self.assertEqual(res["merge_conflicts"], 1)

    def test_probe_reports_detached_head(self):
        tmp = Path(tempfile.mkdtemp(prefix="fleet_detach_"))
        try:
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t"],
                           cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "t"],
                           cwd=tmp, check=True, capture_output=True)
            (tmp / "a.txt").write_text("a\n")
            subprocess.run(["git", "add", "a.txt"], cwd=tmp, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "seed"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-q", "--detach", "HEAD"],
                           cwd=tmp, check=True, capture_output=True)
            res = fleet_mod.run_probe_local(repo=str(tmp), node="tp")
        finally:
            import shutil
            shutil.rmtree(str(tmp), ignore_errors=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["branch"].startswith("detached@"),
                        res["branch"])

    def test_probe_lists_conflict_branches(self):
        tmp = Path(tempfile.mkdtemp(prefix="fleet_conflict_"))
        try:
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t"],
                           cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "t"],
                           cwd=tmp, check=True, capture_output=True)
            (tmp / "a.txt").write_text("a\n")
            subprocess.run(["git", "add", "a.txt"], cwd=tmp, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "seed"], cwd=tmp,
                           check=True, capture_output=True)
            subprocess.run(["git", "branch", "conflict/tp-20261104-120000"],
                           cwd=tmp, check=True, capture_output=True)
            res = fleet_mod.run_probe_local(repo=str(tmp), node="tp")
        finally:
            import shutil
            shutil.rmtree(str(tmp), ignore_errors=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertEqual(res["conflicts"][0]["branch"],
                         "conflict/tp-20261104-120000")
        self.assertEqual(res["conflicts"][0]["age_days"], 0)
        self.assertEqual(res["conflicts_total"], 1)
        self.assertEqual(res["conflicts_oldest"], 0)


if __name__ == "__main__":
    unittest.main()
