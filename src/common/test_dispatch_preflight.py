#!/usr/bin/env python3
"""Unit tests for cli/src/common/dispatch_preflight.py."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common.dispatch_preflight import (
    PreflightResult,
    check_swarm_headroom,
    format_quota_strip,
    get_quota_health_strip,
    run_dispatch_preflight,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _base_hooks(**overrides):
    """Build deterministic healthy probe_hooks with selective overrides."""
    hooks = {
        "check_binary": lambda h: (True, f"/usr/local/bin/{h}", "found"),
        "check_remote": lambda n: (True, f"{n} online"),
        "check_locks": lambda d: {
            "locked": False,
            "holderless": False,
            "lock_file": "",
            "pids": [],
            "detail": "unlocked",
        },
        "get_accounts": lambda h: [
            {
                "account_id": "main",
                "remaining_pct": 82.0,
                "exhausted": False,
                "rate_limited": False,
                "active": True,
            },
            {
                "account_id": "backup",
                "remaining_pct": 64.0,
                "exhausted": False,
                "rate_limited": False,
                "active": False,
            },
        ],
        "get_active_sessions": lambda: {"agy": 2, "claude": 1},
    }
    hooks.update(overrides)
    return hooks


# ---------------------------------------------------------------------------
# 1. run_dispatch_preflight — Proceed & Alias Normalization
# ---------------------------------------------------------------------------


def test_preflight_proceed_healthy_local():
    res = run_dispatch_preflight(
        harness="agy",
        account="main",
        target_node="local",
        probe_hooks=_base_hooks(),
    )
    assert isinstance(res, PreflightResult)
    assert res.ok is True
    assert res.action == "proceed"
    assert res.resolved_harness == "agy"
    assert res.resolved_account == "main"
    assert res.warnings == []
    assert res.block_reason == ""
    assert res.checks["binary"]["ok"] is True
    assert res.checks["remote"]["ok"] is True
    assert res.checks["locks"]["ok"] is True
    assert res.checks["quota"]["ok"] is True
    assert res.to_dict()["action"] == "proceed"


def test_preflight_harness_alias_and_auto_account():
    res = run_dispatch_preflight(
        harness="antigravity",
        account="auto",
        target_node="localhost",
        probe_hooks=_base_hooks(),
    )
    assert res.ok is True
    assert res.action == "proceed"
    assert res.resolved_harness == "agy"
    assert res.resolved_account == "main"


def test_preflight_no_pix_accounts_proceeds():
    res = run_dispatch_preflight(
        harness="muse",
        account=None,
        probe_hooks=_base_hooks(get_accounts=lambda h: []),
    )
    assert res.ok is True
    assert res.action == "proceed"
    assert res.resolved_harness == "muse"
    assert res.resolved_account is None
    assert res.checks["quota"]["accounts_total"] == 0


# ---------------------------------------------------------------------------
# 2. run_dispatch_preflight — Smart Account Failover & All-Exhausted Park
# ---------------------------------------------------------------------------


def test_preflight_failover_when_requested_account_exhausted():
    hooks = _base_hooks(
        get_accounts=lambda h: [
            {
                "account_id": "main",
                "remaining_pct": 0.0,
                "exhausted": True,
                "rate_limited": False,
                "active": True,
            },
            {
                "account_id": "secondary",
                "remaining_pct": 71.0,
                "exhausted": False,
                "rate_limited": False,
                "active": False,
            },
        ]
    )
    res = run_dispatch_preflight(harness="agy", account="main", probe_hooks=hooks)
    assert res.ok is True
    assert res.action == "failover"
    assert res.resolved_account == "secondary"
    assert res.block_reason == ""
    assert any("main" in w and "secondary" in w for w in res.warnings)
    assert res.checks["quota"]["failover"] is True


def test_preflight_failover_when_active_account_rate_limited():
    hooks = _base_hooks(
        get_accounts=lambda h: [
            {
                "account_id": "acct-a",
                "remaining_pct": 55.0,
                "exhausted": False,
                "rate_limited": True,
                "active": True,
            },
            {
                "account_id": "acct-b",
                "remaining_pct": 40.0,
                "exhausted": False,
                "rate_limited": False,
                "active": False,
            },
            {
                "account_id": "acct-c",
                "remaining_pct": 90.0,
                "exhausted": False,
                "rate_limited": False,
                "active": False,
            },
        ]
    )
    res = run_dispatch_preflight(harness="claude", account=None, probe_hooks=hooks)
    assert res.ok is True
    assert res.action == "failover"
    # Picks the highest-headroom healthy account
    assert res.resolved_account == "acct-c"
    assert any("rate-limited" in w and "acct-c" in w for w in res.warnings)


def test_preflight_park_when_all_accounts_exhausted():
    hooks = _base_hooks(
        get_accounts=lambda h: [
            {
                "account_id": "main",
                "remaining_pct": 0.0,
                "exhausted": True,
                "active": True,
            },
            {
                "account_id": "backup",
                "remaining_pct": 0.0,
                "exhausted": True,
                "active": False,
            },
        ]
    )
    res = run_dispatch_preflight(harness="agy", account="main", probe_hooks=hooks)
    assert res.ok is False
    assert res.action == "park"
    assert res.resolved_account is None
    assert "exhausted" in res.block_reason.lower()
    assert "main" in res.block_reason and "backup" in res.block_reason
    assert res.checks["quota"]["ok"] is False


# ---------------------------------------------------------------------------
# 3. run_dispatch_preflight — Hard Blockers (Binary, Remote, Repo Lock)
# ---------------------------------------------------------------------------


def test_preflight_park_when_binary_missing():
    hooks = _base_hooks(
        check_binary=lambda h: (False, None, f"binary '{h}' not found in PATH")
    )
    res = run_dispatch_preflight(harness="codex", probe_hooks=hooks)
    assert res.ok is False
    assert res.action == "park"
    assert "binary missing" in res.block_reason.lower()
    assert res.checks["binary"]["ok"] is False


def test_preflight_park_when_remote_node_offline():
    hooks = _base_hooks(
        check_remote=lambda node: (False, f"fleet reports '{node}' offline")
    )
    res = run_dispatch_preflight(
        harness="agy",
        target_node="inspiron",
        check_remote=True,
        probe_hooks=hooks,
    )
    assert res.ok is False
    assert res.action == "park"
    assert "inspiron" in res.block_reason
    assert "unreachable" in res.block_reason.lower()
    assert res.checks["remote"]["ok"] is False


def test_preflight_remote_check_can_be_disabled():
    called = []

    def _remote(node):
        called.append(node)
        return (False, "offline")

    res = run_dispatch_preflight(
        harness="agy",
        target_node="inspiron",
        check_remote=False,
        probe_hooks=_base_hooks(check_remote=_remote),
    )
    assert res.ok is True
    assert res.action == "proceed"
    assert called == []
    assert res.checks["remote"]["skipped"] is True


def test_preflight_park_when_active_repo_lock_held():
    hooks = _base_hooks(
        check_locks=lambda repo: {
            "locked": True,
            "holderless": False,
            "lock_file": "~/pixos/.git/index.lock",
            "pids": [4242],
            "detail": "active lock index.lock held by PID 4242",
        }
    )
    res = run_dispatch_preflight(
        harness="agy",
        repo_dir="~/pixos",
        check_locks=True,
        probe_hooks=hooks,
    )
    assert res.ok is False
    assert res.action == "park"
    assert "lock" in res.block_reason.lower()
    assert "4242" in res.block_reason
    assert res.checks["locks"]["ok"] is False
    assert res.checks["locks"]["pids"] == [4242]


def test_preflight_holderless_lock_warns_but_proceeds(tmp_path: Path):
    # Real filesystem check: create a holderless .git/index.lock in a temp repo
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "index.lock").write_bytes(b"")

    hooks = _base_hooks()
    hooks.pop("check_locks")  # Exercise real _default_check_locks
    res = run_dispatch_preflight(
        harness="agy",
        repo_dir=str(tmp_path),
        check_locks=True,
        probe_hooks=hooks,
    )
    assert res.ok is True
    assert res.action == "proceed"
    assert res.checks["locks"]["holderless"] is True
    assert any("holderless" in w.lower() for w in res.warnings)


def test_preflight_hard_blocker_overrides_failover():
    hooks = _base_hooks(
        check_binary=lambda h: (False, None, "missing"),
        get_accounts=lambda h: [
            {"account_id": "main", "remaining_pct": 0.0, "exhausted": True, "active": True},
            {"account_id": "backup", "remaining_pct": 80.0, "exhausted": False, "active": False},
        ],
    )
    res = run_dispatch_preflight(harness="agy", account="main", probe_hooks=hooks)
    assert res.ok is False
    assert res.action == "park"
    assert res.resolved_account == "backup"
    assert any("backup" in w for w in res.warnings)
    assert "binary missing" in res.block_reason.lower()


# ---------------------------------------------------------------------------
# 4. Quota Health Strip & Formatting (Wide + Compact)
# ---------------------------------------------------------------------------


def test_quota_health_strip_and_wide_format():
    def _accounts(h):
        if h == "agy":
            return [{"account_id": "main", "remaining_pct": 82.0, "exhausted": False}]
        if h == "claude":
            return [{"account_id": "work", "remaining_pct": 41.0, "exhausted": False}]
        if h == "muse":
            return []  # unknown/ok
        return []

    hooks = {
        "get_accounts": _accounts,
        "get_active_sessions": lambda: {"agy": 2, "claude": 1},
    }
    entries = get_quota_health_strip(["agy", "claude", "muse"], probe_hooks=hooks)
    assert len(entries) == 3
    assert entries[0]["label"] == "agy:●82%(2)"
    assert entries[1]["label"] == "claude:◐41%(1)"
    assert entries[2]["label"] == "muse:●ok"

    wide = format_quota_strip(entries, max_width=80)
    assert wide == "agy:●82%(2) claude:◐41%(1) muse:●ok"


def test_quota_health_strip_exhausted_and_low_icons():
    def _accounts(h):
        if h == "agy":
            return [{"account_id": "main", "remaining_pct": 12.0, "exhausted": False}]
        if h == "claude":
            return [{"account_id": "work", "remaining_pct": 0.0, "exhausted": True}]
        return []

    entries = get_quota_health_strip(
        ["agy", "claude"],
        probe_hooks={"get_accounts": _accounts, "get_active_sessions": lambda: {}},
    )
    assert entries[0]["status"] == "low"
    assert entries[0]["icon"] == "◔"
    assert entries[1]["status"] == "exhausted"
    assert entries[1]["icon"] == "○"
    assert format_quota_strip(entries) == "agy:◔12% claude:○0%"


def test_quota_health_strip_never_raises_on_broken_hooks():
    def _boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    entries = get_quota_health_strip(
        ["agy", "muse"],
        probe_hooks={"get_accounts": _boom, "get_active_sessions": _boom},
    )
    assert len(entries) == 2
    assert format_quota_strip(entries) == "agy:●ok muse:●ok"


def test_format_quota_strip_compact_truncation():
    entries = [
        {"harness": "agy", "icon": "●", "remaining_pct": 82.0, "active_sessions": 2, "label": "agy:●82%(2)"},
        {"harness": "claude", "icon": "◐", "remaining_pct": 41.0, "active_sessions": 1, "label": "claude:◐41%(1)"},
        {"harness": "muse", "icon": "●", "remaining_pct": None, "active_sessions": 0, "label": "muse:●ok"},
        {"harness": "opencode", "icon": "◔", "remaining_pct": 15.0, "active_sessions": 3, "label": "opencode:◔15%(3)"},
    ]
    # Compact tier fits all entries with shortened names
    mid = format_quota_strip(entries, max_width=40)
    assert len(mid) <= 40
    assert "agy:" in mid
    assert "cla:" in mid

    # Very narrow width packs subset with ellipsis and strictly obeys max_width
    narrow = format_quota_strip(entries, max_width=20)
    assert len(narrow) <= 20
    assert narrow.endswith("…")

    assert format_quota_strip([], max_width=80) == ""
    assert format_quota_strip(entries, max_width=0) == ""


# ---------------------------------------------------------------------------
# 5. check_swarm_headroom — Quota & Concurrency Warnings
# ---------------------------------------------------------------------------


def test_swarm_headroom_ok():
    ok, warn = check_swarm_headroom(
        step_count=3,
        harness="agy",
        account="main",
        probe_hooks=_base_hooks(get_active_sessions=lambda: {"agy": 1}),
    )
    assert ok is True
    assert warn == ""


def test_swarm_headroom_quota_exceeded_warning():
    hooks = _base_hooks(
        get_accounts=lambda h: [
            {"account_id": "main", "remaining_pct": 18.0, "exhausted": False, "active": True}
        ],
        get_active_sessions=lambda: {"agy": 0},
        pct_per_step=5.0,
    )
    ok, warn = check_swarm_headroom(step_count=5, harness="agy", account="main", probe_hooks=hooks)
    assert ok is False
    assert "exceeds remaining quota" in warn.lower()
    assert "18%" in warn


def test_swarm_headroom_concurrency_limit_warning():
    hooks = _base_hooks(
        get_active_sessions=lambda: {"claude": 4},
        max_concurrency=6,
    )
    ok, warn = check_swarm_headroom(step_count=4, harness="claude", probe_hooks=hooks)
    assert ok is False
    assert "concurrency" in warn.lower()
    assert "4 active + 4 planned" in warn


def test_swarm_headroom_exhausted_account_warning():
    hooks = _base_hooks(
        get_accounts=lambda h: [
            {"account_id": "main", "remaining_pct": 0.0, "exhausted": True, "active": True}
        ],
        get_active_sessions=lambda: {},
    )
    ok, warn = check_swarm_headroom(step_count=2, harness="agy", account="main", probe_hooks=hooks)
    assert ok is False
    assert "quota unavailable" in warn.lower()
    assert "exhausted" in warn.lower()


def test_swarm_headroom_zero_steps_is_ok():
    ok, warn = check_swarm_headroom(step_count=0, harness="agy", probe_hooks=_base_hooks())
    assert ok is True
    assert warn == ""
