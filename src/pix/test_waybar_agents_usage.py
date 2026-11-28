#!/usr/bin/env python3
"""test_waybar_agents_usage.py — Unit tests for the agents capsule
usage sections (Muse + cross-harness snapshot + Meta roster).

Covers the pure render/load functions of waybar-agents.py. Never
touches hardware, waybar IPC, or the live snapshot (tmp files).
Run:  python3 test_waybar_agents_usage.py
"""
import importlib.util
import json
import os
import tempfile
import unittest

SCRIPTS = os.path.dirname(os.path.realpath(__file__))


def load_agents():
    candidates = [
        os.path.join(SCRIPTS, "waybar-agents.py"),
        os.path.expanduser("~/.local/bin/waybar-agents.py"),
        os.path.expanduser("~/system-configuration/scripts/waybar-agents.py"),
        "/usr/local/share/pix/scripts/waybar-agents.py",
    ]
    target = None
    for cand in candidates:
        if os.path.exists(cand):
            target = cand
            break
    if not target:
        raise FileNotFoundError(f"Could not find waybar-agents.py in {candidates}")
    spec = importlib.util.spec_from_file_location(
        "twaa_waybar_agents", target)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


COLORS = {"green": "#00ff00", "yellow": "#ffff00",
          "red": "#ff0000", "blue": "#0000ff",
          "cyan": "#00ffff"}


def fixture_snap():
    return {
        "ts": "2026-10-11T00:00:00+00:00",
        "agy": {"a@x.com": {"groups": {
            "g1": {"weekly_remaining": 80},
            "g2": {"weekly_remaining": 30}}},
               "b@x.com": {"groups": {}}},
        "pi": {"sessions_7d": 2, "tokens_7d": 1500,
               "cost_7d": 0.0123},
        "opencode": {"sessions_7d": 0, "tokens_7d": 0,
                     "cost_7d": 0.0},
        "codex": {"status": "no local sessions"},
        "crush": {"status": "custom parked note"},
        "muse": {"day": {"total": 5}},
        "pix": {"accounts": {
            "alice@x.com": {"meta": {"active": True,
                                    "type": "oauth"}},
            "bob@x.com": {"meta": {"active": False,
                                  "type": "api_key"}},
            "carol@x.com": {"google": {"active": True,
                                       "type": "api_key"}}}},
    }


def fixture_pix_meta():
    """pix section with two Meta accounts (alice active)."""
    return fixture_snap()["pix"]


class TestHarnessSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wa = load_agents()

    def test_load_valid_file(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as f:
            json.dump({"muse": {}, "pi": {}}, f)
            path = f.name
        try:
            snap = self.wa.load_harness_snapshot(path)
            self.assertEqual(snap, {"muse": {}, "pi": {}})
        finally:
            os.unlink(path)

    def test_load_missing_broken_nondict(self):
        self.assertIsNone(self.wa.load_harness_snapshot(
            "/tmp/definitely-missing-hu-xyz.json"))
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as f:
            f.write("{broken")
            path = f.name
        try:
            self.assertIsNone(
                self.wa.load_harness_snapshot(path))
        finally:
            os.unlink(path)
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as f:
            json.dump([1, 2], f)
            path = f.name
        try:
            self.assertIsNone(
                self.wa.load_harness_snapshot(path))
        finally:
            os.unlink(path)

    def test_harness_lines(self):
        lines = self.wa.harness_tooltip_lines(
            COLORS, fixture_snap())
        text = "\n".join(lines)
        self.assertIn("HARNESS USAGE", text)
        self.assertIn("Antigravity (a):", text)
        self.assertIn("30%", text)  # lowest wins, not 80
        self.assertNotIn("80%", text)
        self.assertIn("pi:", text)
        self.assertIn("1.5K", text)  # compact tokens
        self.assertNotIn("opencode:", text)  # zeros skipped
        self.assertNotIn("no local sessions", text)
        self.assertIn("custom parked note", text)
        self.assertNotIn("MUSE USAGE", text)  # not our section

    def test_harness_lines_empty(self):
        self.assertEqual(
            self.wa.harness_tooltip_lines(COLORS, {}), [])
        self.assertEqual(
            self.wa.harness_tooltip_lines(COLORS, None), [])
        self.assertEqual(
            self.wa.harness_tooltip_lines(
                COLORS, {"muse": {"day": {"total": 1}}}), [])

    def test_build_tooltip_legacy_unchanged(self):
        before = self.wa.build_tooltip(COLORS, [], None)
        text = "\n".join(before)
        self.assertNotIn("HARNESS USAGE", text)
        self.assertIn("ACTIVE AGENT DASHBOARD", text)

    def test_build_tooltip_adds_section(self):
        lines = self.wa.build_tooltip(
            COLORS, [], None, fixture_snap())
        text = "\n".join(lines)
        self.assertIn("HARNESS USAGE", text)
        self.assertIn("ACTIVE AGENT DASHBOARD", text)

    def test_build_tooltip_agent_burn(self):
        active_agents = [{
            "name": "agent-one",
            "status": "running",
            "cpu_usage": 12.5,
            "active_duration": 300,
            "conversation_id": "conv-12345678",
            "hat": "solver",
            "class": "DEVELOPER",
        }]
        snap = fixture_snap()
        snap["agents"] = {
            "agent-one": {
                "account": "user@example.com",
                "exclusive": False,
                "burn_per_min": 250.0,
            }
        }
        lines = self.wa.build_tooltip(COLORS, active_agents, None, snap)
        text = "\n".join(lines)
        self.assertIn("user@example.com", text)
        self.assertIn("250.0/min", text)
        self.assertIn("[shared]", text)

    def test_harness_agy_age_shown(self):
        snap = fixture_snap()
        snap["agy"]["a@x.com"]["fetched_at"] = \
            "2001-01-01T00:00:00Z"
        text = "\n".join(self.wa.harness_tooltip_lines(
            COLORS, snap))
        self.assertIn("Antigravity (a):", text)
        self.assertRegex(text, r"· \d+d ago")

    def test_muse_scope_labels(self):
        scoped = dict(fixture_usage(), scope="profile",
                      profile="pixos")
        text = "\n".join(self.wa.usage_tooltip_lines(
            COLORS, scoped))
        self.assertIn("MUSE USAGE (pixos)", text)
        unscoped = dict(fixture_usage(), scope="all",
                        profile="pixos")
        text = "\n".join(self.wa.usage_tooltip_lines(
            COLORS, unscoped))
        self.assertIn("MUSE USAGE (all profiles)", text)


class FakeMq:
    COOLDOWN_SECONDS = 600
    record = {
        "fetched_at": "2026-10-14T15:45:00Z",
        "subscription": {
            "weekly": {"used_percent": 16,
                       "resets_at": 1792368000},
            "window": {"used_percent": 3,
                       "resets_at": 1792008137,
                       "window_duration_mins": 300},
        },
    }

    def read_cache(self, profile):
        return dict(FakeMq.record)

    def cache_age_seconds(self, record):
        return 60.0

    def age_label(self, record):
        return "just now"

    def format_reset(self, resets_at):
        return "RESET"


class TestSubscriptionLines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wa = load_agents()

    def test_sub_lines(self):
        real = self.wa.mq
        try:
            self.wa.mq = FakeMq()
            lines = self.wa.subscription_tooltip_lines(
                COLORS, "pixos")
            text = "\n".join(lines)
            self.assertIn("16%", text)
            self.assertIn("3%", text)
            self.assertIn("Weekly:", text)
            self.assertIn("Current:", text)
            self.assertIn("RESET", text)
        finally:
            self.wa.mq = real

    def test_sub_lines_missing(self):
        real = self.wa.mq
        try:
            self.wa.mq = None
            self.assertEqual(
                self.wa.subscription_tooltip_lines(
                    COLORS, "pixos"), [])
            self.wa.mq = FakeMq()
            self.assertEqual(
                self.wa.subscription_tooltip_lines(
                    COLORS, None), [])
        finally:
            self.wa.mq = real


class FakeTr:
    def resolve(self, provider, account, signals):
        return "muse-high"

    def find_tier(self, tier_id):
        if tier_id != "muse-high":
            return None, None
        return "meta", {"name": "High Usage"}

    def tier_price(self, tier_id):
        return 15.0 if tier_id == "muse-high" else None


class FakeMqTier:
    def read_cache(self, profile):
        return {"subscription": {"tier": "T1"}}


class TestTierLines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wa = load_agents()

    def test_tier_line(self):
        real_tr, real_mq = self.wa.tr, self.wa.mq
        try:
            self.wa.tr = FakeTr()
            self.wa.mq = FakeMqTier()
            text = "\n".join(self.wa.tier_tooltip_lines(
                "pixos"))
            self.assertIn("High Usage", text)
            self.assertIn("$15.00/mo", text)
        finally:
            self.wa.tr, self.wa.mq = real_tr, real_mq

    def test_tier_line_missing(self):
        real_tr, real_mq = self.wa.tr, self.wa.mq
        try:
            self.wa.tr = None
            self.wa.mq = FakeMqTier()
            self.assertEqual(
                self.wa.tier_tooltip_lines("pixos"), [])
            self.wa.tr = FakeTr()
            self.wa.mq = None
            text = "\n".join(self.wa.tier_tooltip_lines(
                "pixos"))
            self.assertIn("High Usage", text)
        finally:
            self.wa.tr, self.wa.mq = real_tr, real_mq


class TestBurnBadge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wa = load_agents()

    def test_pill_marker(self):
        self.assertEqual(
            self.wa.burn_pill_marker(
                {"firing": True, "label": "4.2%/hr"}),
            ("⚡ ", " burn-alert"))
        self.assertEqual(
            self.wa.burn_pill_marker(
                {"firing": False, "label": "0.1%/hr"}),
            ("", ""))
        self.assertEqual(self.wa.burn_pill_marker(None),
                         ("", ""))
        self.assertEqual(self.wa.burn_pill_marker("junk"),
                         ("", ""))

    def test_tooltip_line(self):
        line = self.wa.burn_tooltip_line(
            {"firing": True, "label": "4.2%/hr(wk)",
             "weekly": 19.0, "pool": "poolx2"})
        self.assertIn("Muse burn:", line)
        self.assertIn("4.2%/hr(wk)", line)
        self.assertIn("wk 19%", line)
        self.assertIn("poolx2", line)
        self.assertIn("SPIKE", line)
        line = self.wa.burn_tooltip_line(
            {"firing": False, "label": "0.1%/hr(5h)",
             "weekly": 19.0, "pool": "pixos.dev"})
        self.assertNotIn("SPIKE", line)
        self.assertIn("0.1%/hr(5h)", line)
        self.assertIn("pixos.dev", line)
        self.assertEqual(self.wa.burn_tooltip_line({}), "")
        self.assertEqual(self.wa.burn_tooltip_line(None), "")

    def test_badge_fallback(self):
        real = self.wa.mb
        try:
            self.wa.mb = None
            badge = self.wa.burn_badge()
            self.assertEqual(badge["firing"], False)
            self.assertEqual(badge["label"], "")
        finally:
            self.wa.mb = real


def fixture_pace():
    return {"window_min": 30, "turns": 27, "tool_calls": 22,
            "raw_tokens": 100, "cached_tokens": 80,
            "hit_rate": 0.848, "mean_input": 1.0,
            "sessions": ["s1"], "from_ts_us": 1,
            "to_ts_us": 2, "burn_per_min": 191100.0,
            "quote_limit": 15000000, "exhaust_hours": 1.3}


def fixture_usage():
    return {"day": {"total": 5, "input": 3, "output": 1,
                    "cached": 2},
            "month": {"total": 5}, "allowance": {},
            "pending_bytes": 0}


class TestPaceLines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wa = load_agents()

    def test_pace_lines(self):
        text = "\n".join(self.wa.pace_tooltip_lines(
            COLORS, fixture_pace()))
        self.assertIn("Pace:", text)
        self.assertIn("191.1K/min", text)
        self.assertIn("27 turns", text)
        self.assertIn("22 tool calls", text)
        self.assertIn("84.8%", text)
        self.assertIn("~1.3h to 15M quote (?)", text)

    def test_pace_lines_empty(self):
        self.assertEqual(
            self.wa.pace_tooltip_lines(COLORS, None), [])
        self.assertEqual(
            self.wa.pace_tooltip_lines(COLORS, {}), [])
        idle = fixture_pace()
        idle["turns"] = 0
        self.assertEqual(
            self.wa.pace_tooltip_lines(COLORS, idle), [])

    def test_pace_lines_no_quote(self):
        info = fixture_pace()
        info["quote_limit"] = None
        info["exhaust_hours"] = None
        text = "\n".join(self.wa.pace_tooltip_lines(
            COLORS, info))
        self.assertIn("Pace:", text)
        self.assertNotIn("quote", text)

    def test_build_tooltip_pace(self):
        text = "\n".join(self.wa.build_tooltip(
            COLORS, [], fixture_usage(), None,
            fixture_pace()))
        self.assertIn("MUSE USAGE", text)
        self.assertIn("Pace:", text)
        legacy = "\n".join(self.wa.build_tooltip(
            COLORS, [], fixture_usage()))
        self.assertIn("MUSE USAGE", legacy)
        self.assertNotIn("Pace:", legacy)


class FakeMqRoster:
    """Per-profile quota caches: alice fresh, bob missing."""
    COOLDOWN_SECONDS = 600
    records = {
        "alice@x.com": {
            "fetched_at": "2026-10-14T15:45:00Z",
            "subscription": {
                "weekly": {"used_percent": 16,
                           "resets_at": 1792368000},
                "window": {"used_percent": 3,
                           "resets_at": 1792008137},
            },
        },
    }

    def read_cache(self, profile):
        rec = FakeMqRoster.records.get(profile)
        return dict(rec) if rec else None

    def short_summary(self, record):
        sub = record.get("subscription") or {}
        wk = sub.get("weekly", {}).get("used_percent")
        now = sub.get("window", {}).get("used_percent")
        return "%s%% wk · %s%% now" % (wk, now)

    def cache_age_seconds(self, record):
        return 60.0

    def age_label(self, record):
        return "just now"


class FakeMqRosterStale(FakeMqRoster):
    def cache_age_seconds(self, record):
        return 7200.0

    def age_label(self, record):
        return "2h ago"


class TestMetaRoster(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wa = load_agents()

    def test_roster_rows(self):
        real = self.wa.mq
        try:
            self.wa.mq = FakeMqRoster()
            lines = self.wa.meta_roster_tooltip_lines(
                COLORS, fixture_snap())
            text = "\n".join(lines)
            self.assertIn("META ACCOUNTS", text)
            self.assertIn("alice@x.com", text)
            self.assertIn("bob@x.com", text)
            self.assertNotIn("carol@x.com", text)  # google only
            self.assertIn("oauth", text)
            self.assertIn("key", text)
            self.assertIn("16% wk", text)
            self.assertIn("3% now", text)
            self.assertIn("no quota cache", text)  # bob
        finally:
            self.wa.mq = real

    def test_roster_active_marker(self):
        real = self.wa.mq
        try:
            self.wa.mq = FakeMqRoster()
            lines = self.wa.meta_roster_tooltip_lines(
                COLORS, fixture_snap())
            alice = [ln for ln in lines
                     if "alice@x.com" in ln][0]
            bob = [ln for ln in lines
                   if "bob@x.com" in ln][0]
            self.assertIn("●", alice)
            self.assertIn("○", bob)
        finally:
            self.wa.mq = real

    def test_roster_stale_age_shown(self):
        real = self.wa.mq
        try:
            self.wa.mq = FakeMqRosterStale()
            text = "\n".join(
                self.wa.meta_roster_tooltip_lines(
                    COLORS, fixture_snap()))
            self.assertIn("16% wk", text)
            self.assertIn("2h ago", text)
        finally:
            self.wa.mq = real

    def test_roster_empty(self):
        self.assertEqual(
            self.wa.meta_roster_tooltip_lines(COLORS, {}), [])
        self.assertEqual(
            self.wa.meta_roster_tooltip_lines(COLORS, None), [])
        self.assertEqual(
            self.wa.meta_roster_tooltip_lines(
                COLORS, {"pix": {"status": "pix unreadable"}}),
            [])
        self.assertEqual(
            self.wa.meta_roster_tooltip_lines(
                COLORS, {"pix": {"accounts": {
                    "c@x.com": {"google": {"active": True,
                                          "type": "api_key"}}}}}),
            [])

    def test_roster_without_mq(self):
        real = self.wa.mq
        try:
            self.wa.mq = None
            text = "\n".join(
                self.wa.meta_roster_tooltip_lines(
                    COLORS, fixture_snap()))
            self.assertIn("alice@x.com", text)
            self.assertIn("bob@x.com", text)
            self.assertNotIn("16% wk", text)
        finally:
            self.wa.mq = real

    def test_roster_never_prints_key_bytes(self):
        snap = fixture_snap()
        snap["pix"]["accounts"]["alice@x.com"]["meta"][
            "key"] = "SECRET-xyz"
        real = self.wa.mq
        try:
            self.wa.mq = FakeMqRoster()
            text = "\n".join(
                self.wa.meta_roster_tooltip_lines(
                    COLORS, snap))
            self.assertNotIn("SECRET-xyz", text)
        finally:
            self.wa.mq = real

    def test_build_tooltip_includes_roster(self):
        real = self.wa.mq
        try:
            self.wa.mq = FakeMqRoster()
            text = "\n".join(self.wa.build_tooltip(
                COLORS, [], None, fixture_snap()))
            self.assertIn("META ACCOUNTS", text)
            self.assertIn("HARNESS USAGE", text)
        finally:
            self.wa.mq = real


if __name__ == "__main__":
    unittest.main()
