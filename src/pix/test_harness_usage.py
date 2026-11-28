#!/usr/bin/env python3
"""Focused tests for harness-usage (usage snapshotter).

Builds fake agy caches/history, pi sessions, and an opencode DB
in tmp and asserts snapshot numbers, graceful degradation, and
the no-key-bytes rule. Run directly:
python3 test_harness_usage.py
"""
import contextlib
import datetime
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
loader = importlib.machinery.SourceFileLoader(
    "harness_usage", os.path.join(HERE, "harness-usage"))
spec = importlib.util.spec_from_loader("harness_usage", loader)
hu = importlib.util.module_from_spec(spec)
loader.exec_module(hu)

FAILURES = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + ("" if cond else f" :: {detail}"))
    if not cond:
        FAILURES.append(name)


def make_env(tmp):
    cache = os.path.join(tmp, "agy-usage-cache.json")
    return (
        patch.object(hu, "AGY_CACHE", cache),
        patch.object(hu, "AGY_HISTORY_PREFIX",
                     os.path.join(tmp, "agy-usage-history-")),
        patch.object(hu, "PI_SESSIONS_DIR",
                     os.path.join(tmp, "pi")),
        patch.object(hu, "OPENCODE_DB",
                     os.path.join(tmp, "opencode.db")),
        patch.object(hu, "CODEX_DIR",
                     os.path.join(tmp, "codex")),
    )


def test_agy_section():
    today = datetime.date.today()
    old = (today - datetime.timedelta(days=10)).isoformat()
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in make_env(tmp):
                stack.enter_context(p)
            with open(os.path.join(
                    tmp, "agy-usage-cache-a@x.com.json"),
                    "w") as f:
                json.dump({"account": "a@x.com",
                           "fetched_at": "2026-10-11T00:00:00",
                           "groups": [{
                               "group": "g1",
                               "weekly": {"pct_remaining": 80,
                                          "refreshes_in": "1d"},
                               "five_hour": {
                                   "pct_remaining": 50}}]},
                          f)
            with open(os.path.join(
                    tmp, "agy-usage-history-a@x.com.json"),
                    "w") as f:
                json.dump({"daily_aggregates": {
                    today.isoformat(): {"g1": {
                        "weekly_pct_used": 5.0,
                        "five_hour_pct_used": 10.0}},
                    old: {"g1": {"weekly_pct_used": 99.0,
                                 "five_hour_pct_used": 1.0}}}},
                    f)
            snap = hu.agy_snapshot()
            check("agy groups and remaining parsed",
                  snap["a@x.com"]["groups"]["g1"][
                      "weekly_remaining"] == 80
                  and snap["a@x.com"]["groups"]["g1"][
                      "five_hour_remaining"] == 50, snap)
            check("agy 7d window excludes old days",
                  snap["a@x.com"]["used_7d"]["g1"] == {
                      "weekly_pct_used": 5.0,
                      "five_hour_pct_used": 10.0}, snap)


def test_pi_section():
    today = datetime.date.today().isoformat()
    old = (datetime.date.today()
           - datetime.timedelta(days=40)).isoformat()
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in make_env(tmp):
                stack.enter_context(p)
            proj = os.path.join(tmp, "pi", "proj")
            os.makedirs(proj)
            with open(os.path.join(proj, "s1.jsonl"),
                      "w") as f:
                for entry in (
                        {"type": "compaction",
                         "timestamp": f"{today}T10:00:00",
                         "usage": {"totalTokens": 100,
                                   "cost": {"total": 0.01}}},
                        {"type": "compaction",
                         "timestamp": f"{old}T10:00:00",
                         "usage": {"totalTokens": 50,
                                   "cost": {"total": 0.005}}}):
                    f.write(json.dumps(entry) + "\n")
            snap = hu.pi_snapshot()
            check("pi windows counted",
                  snap["sessions_7d"] == 1
                  and snap["tokens_7d"] == 100
                  and abs(snap["cost_7d"] - 0.01) < 1e-9
                  and snap["tokens_30d"] == 100
                  and snap["sessions_30d"] == 1, snap)


def test_opencode_section():
    now_ms = int(datetime.datetime.now(
        datetime.timezone.utc).timestamp() * 1000)
    old_s = now_ms // 1000 - 30 * 86400
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in make_env(tmp):
                stack.enter_context(p)
            conn = sqlite3.connect(
                os.path.join(tmp, "opencode.db"))
            conn.execute(
                "CREATE TABLE session (time_updated INTEGER,"
                " tokens_input INTEGER, tokens_output INTEGER,"
                " tokens_reasoning INTEGER, tokens_cache_read"
                " INTEGER, tokens_cache_write INTEGER,"
                " cost REAL)")
            conn.execute(
                "INSERT INTO session VALUES (?, 100, 50, 0, 0,"
                " 0, 0.02)", (now_ms,))
            conn.execute(
                "INSERT INTO session VALUES (?, 10, 5, 0, 0,"
                " 0, 0.001)", (old_s,))
            conn.commit()
            conn.close()
            snap = hu.opencode_snapshot()
            check("opencode sums mix ms/s timestamps",
                  snap["sessions"] == 2
                  and snap["tokens"] == 165
                  and abs(snap["cost"] - 0.021) < 1e-9
                  and snap["sessions_7d"] == 1
                  and snap["tokens_7d"] == 150, snap)


def test_muse_section():
    import types
    fake = {"today": "2026-10-11", "profile": "def",
            "day": {"total": 100, "input": 90, "output": 10},
            "week": {"total": 200}, "month": {"total": 300},
            "allowance": {"limit_tokens": 1000,
                          "period": "calendar_month",
                          "pct_used": 30.0},
            "pending_bytes": 0}
    mod = types.SimpleNamespace(summary=lambda budget=None: fake)
    with patch.object(hu, "muse_usage", mod):
        snap = hu.muse_snapshot()
        check("muse section passes harvester through",
              snap == fake, snap)
        text = hu.human_summary({"muse": fake})
        check("muse human line",
              "muse: 100 tokens today (def)" in text, text)
    with patch.object(hu, "muse_usage", None):
        check("muse module missing degrades",
              hu.muse_snapshot() == {
                  "status": "muse_usage module missing"})
    bad = types.SimpleNamespace(
        summary=lambda budget=None: {"error": "boom"})
    with patch.object(hu, "muse_usage", bad):
        check("muse harvest error degrades",
              hu.muse_snapshot() == {"status": "boom"})


def test_degraded_and_pix():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in make_env(tmp):
                stack.enter_context(p)
            stack.enter_context(patch.object(
                hu, "_load_pix_module", return_value=None))
            stack.enter_context(patch.object(
                hu, "load_pix_store",
                return_value={"accounts": {}}))
            stack.enter_context(patch.object(
                hu, "BASELINES_FILE",
                os.path.join(tmp, "run_baselines.json")))
            check("missing sources degrade",
                  hu.agy_snapshot() == {}
                  and "status" in hu.pi_snapshot()
                  and "status" in hu.opencode_snapshot()
                  and "status" in hu.codex_snapshot())
            fake_store = {
                "accounts": {"main": {
                    "google": {"type": "api_key",
                               "key": "SECRET-g"}}},
                "active": {"google": "main"}}
            with patch.object(
                    hu, "load_pix_store",
                    return_value=fake_store):
                snap = hu.pix_snapshot()
                check("pix names only, no bytes",
                      snap == {"accounts": {"main": {
                          "google": {"active": True,
                                     "type": "api_key"}}}}
                      and "SECRET-g" not in json.dumps(snap),
                      snap)
            with patch.object(
                    hu, "load_pix_store",
                    side_effect=RuntimeError("no pix")):
                check("pix failure degrades",
                      "status" in hu.pix_snapshot())
            out = os.path.join(tmp, "snap.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = hu.main(["--out", out])
            check("main writes file and prints summary",
                  rc == 0 and os.path.exists(out)
                  and "pi:" in buf.getvalue()
                  and json.load(open(out))["ts"], buf)


def test_agy_identity_warnings():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in make_env(tmp):
                stack.enter_context(p)
            stack.enter_context(patch.object(
                hu, "_load_pix_module", return_value=None))
            stack.enter_context(patch.object(
                hu, "load_pix_store",
                return_value={"accounts": {}}))
            stack.enter_context(patch.object(
                hu, "BASELINES_FILE",
                os.path.join(tmp, "run_baselines.json")))
            check("no caches, no warnings",
                  hu.agy_identity_warnings() == [])
            with open(os.path.join(
                    tmp, "agy-usage-cache-a@x.com.json"),
                    "w") as f:
                json.dump({"account": "a@x.com",
                           "groups": []}, f)
            with open(os.path.join(
                    tmp, "agy-usage-cache-c@x.com.json"),
                    "w") as f:
                json.dump({"account": "b@x.com",
                           "groups": []}, f)
            with open(os.path.join(tmp, "agy-usage-cache.json"),
                      "w") as f:
                json.dump({"account": "z@x.com",
                           "groups": []}, f)
            with open(os.path.join(
                    tmp, "agy-usage-cache-broken.json"),
                    "w") as f:
                f.write("{nope")
            check("mismatched cache flagged once",
                  hu.agy_identity_warnings() == [{
                      "account": "c@x.com",
                      "token_account": "b@x.com"}],
                  hu.agy_identity_warnings())
            snap = hu.collect()
            check("collect carries warnings",
                  snap.get("agy_warnings") == [{
                      "account": "c@x.com",
                      "token_account": "b@x.com"}],
                  snap.get("agy_warnings"))
            text = hu.human_summary(snap)
            check("summary prints the mismatch",
                  "c@x.com" in text and "b@x.com" in text
                  and "warning" in text.lower(), text)


def test_agents_burn_section():
    with tempfile.TemporaryDirectory() as tmp:
        base_file = os.path.join(tmp, "baselines.json")
        fake_runs = [
            {
                "session": "sess-alpha",
                "socket": "opencode",
                "scope": "agent-alpha",
                "bin": "pi",
                "account": "user@example.com",
                "provider": "google",
                "exclusive": True,
                "created": 1700000000,
            },
            {
                "session": "sess-beta",
                "socket": "opencode",
                "scope": "sess-beta",
                "bin": "pi",
                "account": "m@x.com",
                "provider": "google",
                "exclusive": False,
                "created": 1700000000,
            }
        ]
        fake_pix = type("FakePix", (), {
            "load_store": staticmethod(lambda: {}),
            "list_all_runs": staticmethod(lambda store: fake_runs),
        })()
        with patch.object(hu, "BASELINES_FILE", base_file), \
             patch.object(hu, "_load_pix_module", return_value=fake_pix):
            agents = hu.agents_burn_snapshot()
            check("agents snapshot populated",
                  "agent-alpha" in agents and "sess-beta" in agents,
                  agents)
            check("agent-alpha carries exclusive True",
                  agents["agent-alpha"]["exclusive"] is True
                  and agents["agent-alpha"]["account"] == "user@example.com",
                  agents["agent-alpha"])
            check("sess-beta carries exclusive False",
                  agents["sess-beta"]["exclusive"] is False,
                  agents["sess-beta"])
            check("baselines file created",
                  os.path.exists(base_file))


def test_clusters_burn_section():
    fake_agents = {
        "op-1": {
            "scope": "op-1",
            "cluster_id": "hatcluster-abc",
            "account": "acct1",
            "exclusive": True,
            "tokens_delta": 50,
            "burn_per_min": 10.0,
        },
        "coord-1": {
            "scope": "coord-1",
            "cluster_id": "hatcluster-abc",
            "account": "acct2",
            "exclusive": True,
            "tokens_delta": 100,
            "burn_per_min": 20.0,
        },
        "dev-1": {
            "scope": "dev-1",
            "cluster_id": "hatcluster-abc",
            "account": "acct3",
            "exclusive": False,
            "tokens_delta": 200,
            "burn_per_min": 40.0,
        },
        "standalone": {
            "scope": "standalone",
            "cluster_id": "",
            "account": "acct4",
            "exclusive": True,
            "tokens_delta": 10,
            "burn_per_min": 1.0,
        }
    }
    clusters = hu.clusters_burn_snapshot(fake_agents)
    check("clusters snapshot groups by cluster_id",
          "hatcluster-abc" in clusters and "standalone" not in clusters,
          clusters)
    c = clusters["hatcluster-abc"]
    check("cluster totals match members",
          c["total_tokens_delta"] == 350
          and c["total_burn_per_min"] == 70.0,
          c)
    check("cluster accounts unique and sorted",
          c["accounts"] == ["acct1", "acct2", "acct3"],
          c)
    check("all_exclusive is False when any member is shared",
          c["all_exclusive"] is False,
          c)
    summary_text = hu.human_summary({"clusters": clusters, "agents": fake_agents})
    check("human_summary displays active clusters",
          "active clusters:" in summary_text
          and "hatcluster-abc (3 members, 70.0/min, accounts: acct1, acct2, acct3 [shared accounts])" in summary_text,
          summary_text)


def test_cluster_supervisory_alerts():
    with tempfile.TemporaryDirectory() as tmp:
        scratch_base = os.path.join(tmp, "notes", "scratch")
        op_scratch = os.path.join(scratch_base, "operator-999")
        os.makedirs(op_scratch, exist_ok=True)
        with open(os.path.join(op_scratch, "hat_active.json"), "w") as f:
            json.dump({
                "agent_id": "operator-999",
                "class": "OPERATOR",
                "cluster_id": "hatcluster-test",
            }, f)

        fake_snap = {
            "clusters": {
                "hatcluster-test": {
                    "cluster_id": "hatcluster-test",
                    "members": ["dev-101"],
                    "accounts": ["exhausted@example.com"],
                }
            },
            "agents": {
                "dev-101": {
                    "scope": "dev-101",
                    "account": "exhausted@example.com",
                    "provider": "antigravity",
                    "cluster_id": "hatcluster-test",
                }
            },
            "agy": {
                "exhausted@example.com": {
                    "groups": {
                        "GEMINI": {"weekly_remaining": 0.0}
                    }
                }
            },
            "agy_warnings": []
        }

        real_scratch = os.path.expanduser("~/notes/scratch")
        with patch("os.path.expanduser", side_effect=lambda p: p.replace(real_scratch, scratch_base) if real_scratch in p else (scratch_base if "~/notes/scratch" in p else p)):
            alerts = hu.check_cluster_supervisory_alerts(fake_snap)
            check("supervisory alert generated for exhausted account",
                  len(alerts) == 1, alerts)
            check("alert directed to operator-999 inbox",
                  alerts[0]["to"] == "operator-999", alerts[0])
            check("alert type is quota_alert",
                  alerts[0]["type"] == "quota_alert", alerts[0])
            inbox_files = os.listdir(os.path.join(op_scratch, "inbox"))
            check("alert packet written to operator inbox",
                  len(inbox_files) == 1 and "alert_quota_exhausted@example.com" in inbox_files[0],
                  inbox_files)

            # Test deduplication: repeated check does not create another file
            alerts_repeat = hu.check_cluster_supervisory_alerts(fake_snap)
            check("deduplication prevents spamming operator inbox",
                  len(alerts_repeat) == 0, alerts_repeat)


if __name__ == "__main__":
    test_agy_section()
    test_pi_section()
    test_opencode_section()
    test_muse_section()
    test_degraded_and_pix()
    test_agy_identity_warnings()
    test_agents_burn_section()
    test_clusters_burn_section()
    test_cluster_supervisory_alerts()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
