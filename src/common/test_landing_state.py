"""Unit tests for cli/src/common/landing_state.py (#7)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_CLI_SRC = str(Path(__file__).resolve().parent.parent)
if _CLI_SRC not in sys.path:
    sys.path.insert(0, _CLI_SRC)

from common.landing_state import (
    LandingReport,
    LandingState,
    compute_landing_state,
    format_landing_pill,
    verify_and_promote_worktree,
)


class TestLandingStateEnum:
    def test_all_required_states_exist(self):
        expected = {
            "WIP_WT",
            "WT_DIRTY",
            "TESTED",
            "PROMOTED",
            "LIVE",
            "BLOCKED_LOCK",
            "BLOCKED_GATE",
            "UNKNOWN",
        }
        assert expected.issubset({m.name for m in LandingState})

    def test_from_str_roundtrip(self):
        assert LandingState.from_str("wip-wt") is LandingState.WIP_WT
        assert LandingState.from_str("BLOCKED_LOCK") is LandingState.BLOCKED_LOCK
        assert LandingState.from_str("nonexistent") is LandingState.UNKNOWN


class TestComputeLandingState:
    def test_no_slug_completed_is_live(self, tmp_path: Path):
        rep = compute_landing_state(
            wt_slug="",
            repo_dir=tmp_path,
            task_status="completed",
            probe_hooks={"index_lock": False, "gate_failed": False},
        )
        assert rep.state is LandingState.LIVE
        assert rep.can_promote is False

    def test_no_slug_pending_is_unknown(self, tmp_path: Path):
        rep = compute_landing_state(
            wt_slug="",
            repo_dir=tmp_path,
            task_status="in_progress",
            probe_hooks={"index_lock": False, "gate_failed": False},
        )
        assert rep.state is LandingState.UNKNOWN
        assert rep.can_promote is False

    def test_wt_dirty_in_progress(self, tmp_path: Path):
        rep = compute_landing_state(
            wt_slug="wt/fix-ui",
            repo_dir=tmp_path,
            task_status="in_progress",
            probe_hooks={
                "wt_exists": True,
                "index_lock": False,
                "gate_failed": False,
                "dirty_files": 3,
                "unpromoted_commits": 1,
                "is_tested": False,
            },
        )
        assert rep.wt_slug == "fix-ui"
        assert rep.state is LandingState.WT_DIRTY
        assert rep.dirty_files == 3
        assert rep.has_unpromoted_commits is True
        assert rep.can_promote is True
        assert "WT-DIRTY" in rep.badge

    def test_completed_task_with_unpromoted_wt_flags_anti_quantum_warning(self, tmp_path: Path):
        rep = compute_landing_state(
            wt_slug="feat-alpha",
            repo_dir=tmp_path,
            task_status="completed",
            probe_hooks={
                "wt_exists": True,
                "index_lock": False,
                "gate_failed": False,
                "dirty_files": 0,
                "unpromoted_commits": 2,
                "is_tested": False,
            },
        )
        assert rep.state is LandingState.WIP_WT
        assert rep.has_unpromoted_commits is True
        assert rep.can_promote is True
        assert rep.badge == "⚠ WT-UNPROMOTED"

    def test_completed_task_with_dirty_wt_flags_anti_quantum_warning(self, tmp_path: Path):
        rep = compute_landing_state(
            wt_slug="feat-dirty",
            repo_dir=tmp_path,
            task_status="completed",
            probe_hooks={
                "wt_exists": True,
                "index_lock": False,
                "gate_failed": False,
                "dirty_files": 2,
                "unpromoted_commits": 0,
            },
        )
        assert rep.state is LandingState.WT_DIRTY
        assert rep.can_promote is True
        assert rep.badge == "⚠ WT-UNPROMOTED"

    def test_tested_wt_with_unpromoted_commits(self, tmp_path: Path):
        rep = compute_landing_state(
            wt_slug="feat-tested",
            repo_dir=tmp_path,
            task_status="in_progress",
            probe_hooks={
                "wt_exists": True,
                "index_lock": False,
                "gate_failed": False,
                "dirty_files": 0,
                "unpromoted_commits": 1,
                "is_tested": True,
            },
        )
        assert rep.state is LandingState.TESTED
        assert rep.can_promote is True
        assert rep.has_unpromoted_commits is True

    def test_pruned_promoted_wt_states(self, tmp_path: Path):
        rep_prom = compute_landing_state(
            wt_slug="done-slug",
            repo_dir=tmp_path,
            task_status="in_progress",
            probe_hooks={
                "wt_exists": False,
                "index_lock": False,
                "gate_failed": False,
                "is_promoted": True,
            },
        )
        assert rep_prom.state is LandingState.PROMOTED
        assert rep_prom.can_promote is False

        rep_live = compute_landing_state(
            wt_slug="done-slug",
            repo_dir=tmp_path,
            task_status="completed",
            probe_hooks={
                "wt_exists": False,
                "index_lock": False,
                "gate_failed": False,
                "is_promoted": True,
            },
        )
        assert rep_live.state is LandingState.LIVE
        assert rep_live.can_promote is False

    def test_blocked_lock_detected_on_disk(self, tmp_path: Path):
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "index.lock").write_text("", encoding="utf-8")

        rep = compute_landing_state(wt_slug="any-slug", repo_dir=tmp_path)
        assert rep.state is LandingState.BLOCKED_LOCK
        assert rep.can_promote is False
        assert "index.lock" in rep.lock_warning

    def test_blocked_gate_detected_from_status_json(self, tmp_path: Path):
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "git-plus-auto-status.json").write_text(
            json.dumps({"status": "gate-failed", "detail": "smoke test failed"}),
            encoding="utf-8",
        )

        rep = compute_landing_state(wt_slug="any-slug", repo_dir=tmp_path)
        assert rep.state is LandingState.BLOCKED_GATE
        assert rep.can_promote is False
        assert "smoke test failed" in rep.gate_warning

    def test_default_git_probes_always_pass_no_optional_locks(self, tmp_path: Path, monkeypatch):
        wt_dir = tmp_path / "wt" / "probe-slug"
        wt_dir.mkdir(parents=True)
        seen_cmds = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            if "status" in cmd:
                return SimpleNamespace(returncode=0, stdout=" M foo.py\n", stderr="")
            if "rev-parse" in cmd:
                return SimpleNamespace(returncode=0, stdout="deadbeef\n", stderr="")
            if "rev-list" in cmd:
                return SimpleNamespace(returncode=0, stdout="2\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        rep = compute_landing_state(wt_slug="probe-slug", repo_dir=tmp_path, task_status="in_progress")

        assert rep.state is LandingState.WT_DIRTY
        assert rep.dirty_files == 1
        assert rep.has_unpromoted_commits is True
        assert seen_cmds, "Expected git commands to be invoked"
        for cmd in seen_cmds:
            assert cmd[0] == "git"
            assert "--no-optional-locks" in cmd


class TestVerifyAndPromoteWorktree:
    def test_preflight_missing_worktree(self, tmp_path: Path):
        res = verify_and_promote_worktree("missing-wt", repo_dir=tmp_path)
        assert res["ok"] is False
        assert res["stage"] == "preflight"
        assert res["promoted"] is False

    def test_preflight_blocked_by_index_lock(self, tmp_path: Path):
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "index.lock").write_text("", encoding="utf-8")
        (tmp_path / "wt" / "locked-wt").mkdir(parents=True)

        res = verify_and_promote_worktree("locked-wt", repo_dir=tmp_path)
        assert res["ok"] is False
        assert res["stage"] == "preflight"
        assert "lock" in res["message"].lower()

    def test_dry_run_skips_tests_and_promote(self, tmp_path: Path):
        (tmp_path / "wt" / "dry-wt").mkdir(parents=True)
        calls = []

        def fake_cmd(cmd, cwd):
            calls.append((cmd, cwd))
            return (0, " 1 file changed, 5 insertions(+)", "")

        res = verify_and_promote_worktree("dry-wt", repo_dir=tmp_path, dry_run=True, run_cmd=fake_cmd)
        assert res["ok"] is True
        assert res["stage"] == "dry_run"
        assert res["promoted"] is False
        assert "1 file changed" in res["diffstat"]
        assert len(calls) == 1
        assert "--no-optional-locks" in calls[0][0]

    def test_happy_path_dev_test_and_promote(self, tmp_path: Path):
        (tmp_path / "wt" / "good-wt").mkdir(parents=True)
        calls = []

        def fake_cmd(cmd, cwd):
            calls.append((cmd, cwd))
            if cmd[:2] == ["git", "--no-optional-locks"]:
                return (0, " cli/a.py | 4 ++++", "")
            if cmd == ["dev", "test", "--affected"]:
                return (0, "4 passed in 0.12s", "")
            if cmd == ["agent", "work", "done", "good-wt", "--prune"]:
                return (0, "Promoted good-wt", "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        res = verify_and_promote_worktree("good-wt", repo_dir=tmp_path, run_cmd=fake_cmd)
        assert res["ok"] is True
        assert res["stage"] == "promoted"
        assert res["promoted"] is True
        assert "4 passed" in res["test_output"]
        assert len(calls) == 3

    def test_pytest_fallback_when_dev_missing(self, tmp_path: Path):
        (tmp_path / "wt" / "fb-wt").mkdir(parents=True)
        seen = []

        def fake_cmd(cmd, cwd):
            seen.append(cmd)
            if cmd[0] == "git":
                return (0, "1 file changed", "")
            if cmd[0] == "dev":
                return (127, "", "dev: command not found")
            if cmd[0] == "pytest":
                return (0, "2 passed", "")
            if cmd[:3] == ["agent", "work", "done"]:
                return (0, "ok", "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        res = verify_and_promote_worktree("fb-wt", repo_dir=tmp_path, run_cmd=fake_cmd)
        assert res["ok"] is True
        assert res["promoted"] is True
        assert ["pytest", "-q"] in seen

    def test_test_failure_aborts_promotion(self, tmp_path: Path):
        (tmp_path / "wt" / "bad-wt").mkdir(parents=True)
        seen = []

        def fake_cmd(cmd, cwd):
            seen.append(cmd)
            if cmd[0] == "git":
                return (0, "1 file changed", "")
            if cmd[0] == "dev":
                return (1, "FAILED test_foo.py", "")
            raise AssertionError(f"Should not promote after test failure: {cmd}")

        res = verify_and_promote_worktree("bad-wt", repo_dir=tmp_path, run_cmd=fake_cmd)
        assert res["ok"] is False
        assert res["stage"] == "test"
        assert res["promoted"] is False
        assert "FAILED" in res["test_output"]
        assert not any(c[0] == "agent" for c in seen)

    def test_promote_failure_reported(self, tmp_path: Path):
        (tmp_path / "wt" / "merge-fail").mkdir(parents=True)

        def fake_cmd(cmd, cwd):
            if cmd[0] == "git":
                return (0, "1 file changed", "")
            if cmd[0] == "dev":
                return (0, "1 passed", "")
            if cmd[0] == "agent":
                return (1, "", "merge conflict in foo.py")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        res = verify_and_promote_worktree("merge-fail", repo_dir=tmp_path, run_cmd=fake_cmd)
        assert res["ok"] is False
        assert res["stage"] == "promote"
        assert res["promoted"] is False
        assert "merge conflict" in res["message"]


class TestFormatLandingPill:
    def test_compact_and_full_pills(self):
        rep_warn = LandingReport(
            wt_slug="fix-x",
            state=LandingState.WIP_WT,
            badge="⚠ WT-UNPROMOTED",
            detail="unpromoted",
            has_unpromoted_commits=True,
            can_promote=True,
        )
        assert format_landing_pill(rep_warn, compact=True) == "[⚠ WT-UNPROMOTED]"
        full = format_landing_pill(rep_warn, compact=False)
        assert "⚠ WT-UNPROMOTED" in full
        assert "wt/fix-x" in full

        rep_dirty = LandingReport(
            wt_slug="dirty-x",
            state=LandingState.WT_DIRTY,
            badge="● WT-DIRTY (4)",
            detail="4 dirty",
            dirty_files=4,
            can_promote=True,
        )
        assert format_landing_pill(rep_dirty, compact=True) == "[WT-DIRTY:4]"
        assert "4 dirty" in format_landing_pill(rep_dirty, compact=False)

        rep_live = LandingReport(
            wt_slug="done-x",
            state=LandingState.LIVE,
            badge="✓ LIVE",
            detail="live",
        )
        assert format_landing_pill(rep_live, compact=True) == "[LIVE]"
