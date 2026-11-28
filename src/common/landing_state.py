"""Anti-Quantum Landing State & 1-Key Verify+Promote for PiX OS worktrees.

Prevents the "Quantum Issue" where an agent marks a task completed while its
commits or edits still live only inside an isolated worktree (`wt/<slug>`) and
have not been promoted into the live primary checkout (`$PIXOS_REPO` (defaults to `~/pixos`)

All read-only git probes pass `--no-optional-locks` so they never contend on
`.git/index.lock`, and every probe is injectable via `probe_hooks` for fast,
deterministic unit tests.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union


class LandingState(str, Enum):
    """Lifecycle state of a task's worktree relative to the live checkout."""

    WIP_WT = "wip_wt"
    WT_DIRTY = "wt_dirty"
    TESTED = "tested"
    PROMOTED = "promoted"
    LIVE = "live"
    BLOCKED_LOCK = "blocked_lock"
    BLOCKED_GATE = "blocked_gate"
    UNKNOWN = "unknown"

    @classmethod
    def from_str(cls, val: Optional[str]) -> "LandingState":
        s = (val or "").strip().lower().replace("-", "_")
        for member in cls:
            if member.value == s:
                return member
        return cls.UNKNOWN


@dataclass
class LandingReport:
    """Structured landing-state assessment for a worktree/task pair."""

    wt_slug: str
    state: LandingState
    badge: str
    detail: str
    has_unpromoted_commits: bool = False
    dirty_files: int = 0
    lock_warning: str = ""
    gate_warning: str = ""
    can_promote: bool = False

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["state"] = self.state.value
        return data


def _normalize_slug(wt_slug: str) -> str:
    raw = (wt_slug or "").strip()
    if raw.startswith("wt/"):
        raw = raw[3:].strip("/")
    return raw


def _resolve_repo_dir(repo_dir: Optional[Union[str, Path]]) -> Path:
    if repo_dir is not None:
        return Path(repo_dir)
    env_repo = os.environ.get("PIXOS_REPO_DIR", "").strip()
    if env_repo:
        return Path(env_repo)
    default_repo = Path(os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
    if default_repo.is_dir():
        return default_repo
    return Path.cwd()


def _resolve_git_dir(checkout_path: Path) -> Optional[Path]:
    dot_git = checkout_path / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8").strip()
            if content.startswith("gitdir:"):
                raw = content.split(":", 1)[1].strip()
                target = Path(raw)
                if not target.is_absolute():
                    target = (checkout_path / target).resolve()
                return target
        except OSError:
            return None
    return None


def _default_run_git(
    args: List[str],
    cwd: Path,
    timeout: float = 5.0,
) -> Tuple[int, str, str]:
    cmd = ["git", "--no-optional-locks", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _eval_hook(hook: Any, *args: Any) -> Any:
    if callable(hook):
        return hook(*args)
    return hook


def _probe_index_lock(repo_path: Path, wt_path: Optional[Path]) -> str:
    candidates: List[Tuple[str, Path]] = []
    repo_git = _resolve_git_dir(repo_path)
    if repo_git is not None:
        candidates.append((str(repo_git / "index.lock"), repo_git / "index.lock"))
    if wt_path is not None and wt_path.is_dir():
        wt_git = _resolve_git_dir(wt_path)
        if wt_git is not None:
            candidates.append((str(wt_git / "index.lock"), wt_git / "index.lock"))
    for label, lock_path in candidates:
        if lock_path.exists():
            return f"index.lock present: {label}"
    return ""


def _probe_gate_failed(repo_path: Path, wt_path: Optional[Path]) -> str:
    check_roots = [repo_path]
    if wt_path is not None and wt_path.is_dir():
        check_roots.append(wt_path)

    for root in check_roots:
        git_dir = _resolve_git_dir(root)
        marker_paths = [root / ".pixos-gate-failed"]
        if git_dir is not None:
            marker_paths.append(git_dir / "pixos-gate-failed")
            status_json = git_dir / "git-plus-auto-status.json"
            if status_json.is_file():
                try:
                    payload = json.loads(status_json.read_text(encoding="utf-8"))
                    if isinstance(payload, dict) and payload.get("status") == "gate-failed":
                        detail = str(payload.get("detail") or "checkpoint gate failed").strip()
                        return f"gate-failed: {detail}"
                except (OSError, ValueError):
                    pass
        for marker in marker_paths:
            if marker.is_file():
                try:
                    detail = marker.read_text(encoding="utf-8").strip()
                except OSError:
                    detail = ""
                return f"gate-failed: {detail or marker.name}"
    return ""


def _probe_dirty_files(
    wt_path: Path,
    run_git: Callable[[List[str], Path], Tuple[int, str, str]],
) -> int:
    rc, out, _ = run_git(["status", "--porcelain=v1"], wt_path)
    if rc != 0 or not out:
        return 0
    return sum(1 for line in out.splitlines() if line.strip())


def _probe_unpromoted_commits(
    repo_path: Path,
    wt_path: Path,
    run_git: Callable[[List[str], Path], Tuple[int, str, str]],
) -> int:
    rc_head, live_head, _ = run_git(["rev-parse", "HEAD"], repo_path)
    base_ref = live_head.strip() if rc_head == 0 and live_head.strip() else "HEAD"
    rc_cnt, cnt_out, _ = run_git(["rev-list", "--count", f"{base_ref}..HEAD"], wt_path)
    if rc_cnt != 0:
        return 0
    try:
        return max(0, int(cnt_out.strip()))
    except ValueError:
        return 0


def _probe_is_tested(wt_path: Path) -> bool:
    if (wt_path / ".pixos-tested").is_file():
        return True
    wt_git = _resolve_git_dir(wt_path)
    if wt_git is not None and (wt_git / "pixos-audit-receipt.json").is_file():
        return True
    return False


def _probe_is_promoted(slug: str) -> bool:
    if not slug:
        return False
    try:
        from common.workspaces import load_promotions

        for entry in load_promotions():
            if isinstance(entry, dict) and str(entry.get("slug") or "") == slug:
                return True
    except Exception:
        pass
    return False


def compute_landing_state(
    wt_slug: str = "",
    repo_dir: Optional[Union[str, Path]] = None,
    task_status: str = "",
    probe_hooks: Optional[Dict[str, Any]] = None,
) -> LandingReport:
    """Compute the Anti-Quantum landing state for a worktree/task.

    Args:
        wt_slug: Worktree slug (e.g. ``"fix-auth"`` or ``"wt/fix-auth"``).
        repo_dir: Primary checkout path (defaults to ``$PIXOS_REPO` (defaults to `~/pixos`)
        task_status: Task status string (e.g. ``"completed"``, ``"in_progress"``).
        probe_hooks: Optional dict of injectable hooks/overrides for tests:
            - ``wt_exists``: bool or ``(wt_path) -> bool``
            - ``index_lock``: bool/str or ``(repo_path, wt_path) -> bool|str``
            - ``gate_failed``: bool/str or ``(repo_path, wt_path) -> bool|str``
            - ``dirty_files``: int or ``(wt_path) -> int``
            - ``unpromoted_commits``: int/bool or ``(repo_path, wt_path) -> int|bool``
            - ``is_tested``: bool or ``(wt_path) -> bool``
            - ``is_promoted``: bool or ``(slug) -> bool``
            - ``run_git``: ``(args, cwd) -> (returncode, stdout, stderr)``
    """
    hooks = probe_hooks or {}
    slug = _normalize_slug(wt_slug)
    repo_path = _resolve_repo_dir(repo_dir)
    wt_path = (repo_path / "wt" / slug) if slug else None
    norm_status = (task_status or "").strip().lower()
    is_completed = norm_status in ("completed", "done")
    run_git = hooks.get("run_git") or _default_run_git

    # 1. Check worktree existence
    if not slug:
        wt_exists = False
    elif "wt_exists" in hooks:
        wt_exists = bool(_eval_hook(hooks["wt_exists"], wt_path))
    else:
        wt_exists = bool(wt_path and wt_path.is_dir())

    # 2. Check .git/index.lock (BLOCKED_LOCK)
    if "index_lock" in hooks:
        raw_lock = _eval_hook(hooks["index_lock"], repo_path, wt_path if wt_exists else None)
        if isinstance(raw_lock, str):
            lock_warning = raw_lock.strip()
        elif raw_lock:
            lock_warning = "index.lock present"
        else:
            lock_warning = ""
    else:
        lock_warning = _probe_index_lock(repo_path, wt_path if wt_exists else None)

    if lock_warning:
        return LandingReport(
            wt_slug=slug,
            state=LandingState.BLOCKED_LOCK,
            badge="🔒 LOCKED",
            detail=lock_warning,
            has_unpromoted_commits=False,
            dirty_files=0,
            lock_warning=lock_warning,
            gate_warning="",
            can_promote=False,
        )

    # 3. Check gate-failed flag (BLOCKED_GATE)
    if "gate_failed" in hooks:
        raw_gate = _eval_hook(hooks["gate_failed"], repo_path, wt_path if wt_exists else None)
        if isinstance(raw_gate, str):
            gate_warning = raw_gate.strip()
        elif raw_gate:
            gate_warning = "gate-failed"
        else:
            gate_warning = ""
    else:
        gate_warning = _probe_gate_failed(repo_path, wt_path if wt_exists else None)

    if gate_warning:
        return LandingReport(
            wt_slug=slug,
            state=LandingState.BLOCKED_GATE,
            badge="⛔ GATE-FAIL",
            detail=gate_warning,
            has_unpromoted_commits=False,
            dirty_files=0,
            lock_warning="",
            gate_warning=gate_warning,
            can_promote=False,
        )

    # 4. No worktree slug specified
    if not slug:
        if is_completed:
            return LandingReport(
                wt_slug="",
                state=LandingState.LIVE,
                badge="✓ LIVE",
                detail="Task completed with no isolated worktree; changes live in checkout",
                can_promote=False,
            )
        return LandingReport(
            wt_slug="",
            state=LandingState.UNKNOWN,
            badge="? UNKNOWN",
            detail="No worktree slug associated with task",
            can_promote=False,
        )

    # 5. Worktree does not exist on disk -> check promotion ledger / live status
    if not wt_exists:
        if "is_promoted" in hooks:
            promoted = bool(_eval_hook(hooks["is_promoted"], slug))
        else:
            promoted = _probe_is_promoted(slug)

        if promoted:
            if is_completed:
                return LandingReport(
                    wt_slug=slug,
                    state=LandingState.LIVE,
                    badge="✓ LIVE",
                    detail=f"wt/{slug} promoted and live in primary checkout",
                    can_promote=False,
                )
            return LandingReport(
                wt_slug=slug,
                state=LandingState.PROMOTED,
                badge="✓ PROMOTED",
                detail=f"wt/{slug} promoted and pruned",
                can_promote=False,
            )

        if is_completed:
            return LandingReport(
                wt_slug=slug,
                state=LandingState.LIVE,
                badge="✓ LIVE",
                detail=f"Task completed; wt/{slug} already pruned",
                can_promote=False,
            )
        return LandingReport(
            wt_slug=slug,
            state=LandingState.UNKNOWN,
            badge="? UNKNOWN",
            detail=f"Worktree wt/{slug} not found",
            can_promote=False,
        )

    # 6. Worktree exists on disk -> inspect dirty files, unpromoted commits, test status
    assert wt_path is not None
    if "dirty_files" in hooks:
        dirty_count = max(0, int(_eval_hook(hooks["dirty_files"], wt_path) or 0))
    else:
        dirty_count = _probe_dirty_files(wt_path, run_git)

    if "unpromoted_commits" in hooks:
        raw_commits = _eval_hook(hooks["unpromoted_commits"], repo_path, wt_path)
        if isinstance(raw_commits, bool):
            unpromoted_count = 1 if raw_commits else 0
        else:
            unpromoted_count = max(0, int(raw_commits or 0))
    else:
        unpromoted_count = _probe_unpromoted_commits(repo_path, wt_path, run_git)

    has_unpromoted = unpromoted_count > 0

    if "is_tested" in hooks:
        tested = bool(_eval_hook(hooks["is_tested"], wt_path))
    else:
        tested = _probe_is_tested(wt_path)

    if dirty_count > 0:
        state = LandingState.WT_DIRTY
        can_promote = True
        if is_completed:
            badge = "⚠ WT-UNPROMOTED"
            detail = (
                f"Task completed while wt/{slug} still has {dirty_count} dirty file(s)"
                + (f" and {unpromoted_count} unpromoted commit(s)" if has_unpromoted else "")
            )
        else:
            badge = f"● WT-DIRTY ({dirty_count})"
            detail = f"wt/{slug} has {dirty_count} uncommitted change(s)"
        return LandingReport(
            wt_slug=slug,
            state=state,
            badge=badge,
            detail=detail,
            has_unpromoted_commits=has_unpromoted,
            dirty_files=dirty_count,
            can_promote=can_promote,
        )

    if has_unpromoted:
        state = LandingState.TESTED if tested else LandingState.WIP_WT
        can_promote = True
        if is_completed:
            badge = "⚠ WT-UNPROMOTED"
            detail = (
                f"Task completed while wt/{slug} has {unpromoted_count} unpromoted commit(s) "
                f"not yet landed in live checkout"
            )
        elif tested:
            badge = "✓ WT-TESTED"
            detail = f"wt/{slug} tested with {unpromoted_count} commit(s) ready to promote"
        else:
            badge = "◐ WIP-WT"
            detail = f"wt/{slug} has {unpromoted_count} unpromoted commit(s)"
        return LandingReport(
            wt_slug=slug,
            state=state,
            badge=badge,
            detail=detail,
            has_unpromoted_commits=True,
            dirty_files=0,
            can_promote=can_promote,
        )

    # Clean worktree with 0 unpromoted commits
    if is_completed:
        return LandingReport(
            wt_slug=slug,
            state=LandingState.TESTED if tested else LandingState.WIP_WT,
            badge="⚠ WT-UNPROMOTED",
            detail=f"Task completed while wt/{slug} is still present (unpruned)",
            has_unpromoted_commits=False,
            dirty_files=0,
            can_promote=True,
        )

    if tested:
        return LandingReport(
            wt_slug=slug,
            state=LandingState.TESTED,
            badge="✓ WT-TESTED",
            detail=f"wt/{slug} clean and verified",
            has_unpromoted_commits=False,
            dirty_files=0,
            can_promote=False,
        )

    return LandingReport(
        wt_slug=slug,
        state=LandingState.WIP_WT,
        badge="◐ WIP-WT",
        detail=f"wt/{slug} active (clean, no unpromoted commits)",
        has_unpromoted_commits=False,
        dirty_files=0,
        can_promote=False,
    )


def _normalize_cmd_result(result: Any) -> Tuple[int, str, str]:
    if isinstance(result, tuple) and len(result) == 3:
        rc, out, err = result
        return int(rc), str(out or ""), str(err or "")
    if hasattr(result, "returncode"):
        return (
            int(getattr(result, "returncode", 1)),
            str(getattr(result, "stdout", "") or ""),
            str(getattr(result, "stderr", "") or ""),
        )
    raise TypeError(f"Unsupported run_cmd return value: {type(result)!r}")


def _default_run_cmd(cmd: List[str], cwd: str) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def verify_and_promote_worktree(
    wt_slug: str,
    repo_dir: Optional[Union[str, Path]] = None,
    dry_run: bool = False,
    run_cmd: Optional[Callable[[List[str], str], Any]] = None,
) -> Dict[str, Any]:
    """1-Key Verify+Promote: run tests in worktree, then promote & prune if passing.

    Runs ``dev test --affected`` (falling back to ``pytest -q`` when ``dev`` is
    unavailable) inside ``<repo_dir>/wt/<wt_slug>``, and on success executes
    ``agent work done <wt_slug> --prune``.

    Returns:
        ``{ok, stage, diffstat, test_output, promoted, message}``
    """
    slug = _normalize_slug(wt_slug)
    if not slug:
        return {
            "ok": False,
            "stage": "preflight",
            "diffstat": "",
            "test_output": "",
            "promoted": False,
            "message": "Missing worktree slug",
        }

    repo_path = _resolve_repo_dir(repo_dir)
    wt_path = repo_path / "wt" / slug
    executor = run_cmd or _default_run_cmd

    if not wt_path.is_dir():
        return {
            "ok": False,
            "stage": "preflight",
            "diffstat": "",
            "test_output": "",
            "promoted": False,
            "message": f"Worktree does not exist: {wt_path}",
        }

    lock_warn = _probe_index_lock(repo_path, wt_path)
    if lock_warn:
        return {
            "ok": False,
            "stage": "preflight",
            "diffstat": "",
            "test_output": "",
            "promoted": False,
            "message": f"Blocked by lock: {lock_warn}",
        }

    gate_warn = _probe_gate_failed(repo_path, wt_path)
    if gate_warn:
        return {
            "ok": False,
            "stage": "preflight",
            "diffstat": "",
            "test_output": "",
            "promoted": False,
            "message": f"Blocked by gate: {gate_warn}",
        }

    # Collect diffstat (read-only, --no-optional-locks)
    rc_diff, diff_out, diff_err = _normalize_cmd_result(
        executor(["git", "--no-optional-locks", "diff", "--stat", "HEAD"], str(wt_path))
    )
    diffstat = (diff_out or diff_err).strip() if rc_diff == 0 else ""

    if dry_run:
        return {
            "ok": True,
            "stage": "dry_run",
            "diffstat": diffstat,
            "test_output": "",
            "promoted": False,
            "message": f"Dry-run: would verify wt/{slug} and run `agent work done {slug} --prune`",
        }

    # Stage 1: Verify tests inside worktree
    use_dev = run_cmd is not None or shutil.which("dev") is not None
    if use_dev:
        rc_test, t_out, t_err = _normalize_cmd_result(
            executor(["dev", "test", "--affected"], str(wt_path))
        )
        if rc_test == 127:
            rc_test, t_out, t_err = _normalize_cmd_result(
                executor(["pytest", "-q"], str(wt_path))
            )
    else:
        rc_test, t_out, t_err = _normalize_cmd_result(
            executor(["pytest", "-q"], str(wt_path))
        )

    test_output = "\n".join(part for part in (t_out.strip(), t_err.strip()) if part)
    if rc_test != 0:
        return {
            "ok": False,
            "stage": "test",
            "diffstat": diffstat,
            "test_output": test_output,
            "promoted": False,
            "message": f"Verification tests failed in wt/{slug} (exit {rc_test}); promotion aborted",
        }

    # Stage 2: Promote & prune into live checkout
    rc_prom, p_out, p_err = _normalize_cmd_result(
        executor(["agent", "work", "done", slug, "--prune"], str(repo_path))
    )
    promote_output = "\n".join(part for part in (p_out.strip(), p_err.strip()) if part)
    if rc_prom != 0:
        return {
            "ok": False,
            "stage": "promote",
            "diffstat": diffstat,
            "test_output": test_output,
            "promoted": False,
            "message": f"Promotion failed for wt/{slug} (exit {rc_prom}): {promote_output}".strip(),
        }

    return {
        "ok": True,
        "stage": "promoted",
        "diffstat": diffstat,
        "test_output": test_output,
        "promoted": True,
        "message": f"Verified and promoted wt/{slug} to live checkout",
    }


def format_landing_pill(report: LandingReport, compact: bool = False) -> str:
    """Format a LandingReport as a TUI column badge or status bar pill."""
    if compact:
        if report.badge == "⚠ WT-UNPROMOTED":
            return "[⚠ WT-UNPROMOTED]"
        mapping = {
            LandingState.LIVE: "[LIVE]",
            LandingState.PROMOTED: "[PROMOTED]",
            LandingState.TESTED: "[TESTED]",
            LandingState.WIP_WT: "[WIP-WT]",
            LandingState.WT_DIRTY: f"[WT-DIRTY:{report.dirty_files}]",
            LandingState.BLOCKED_LOCK: "[LOCKED]",
            LandingState.BLOCKED_GATE: "[GATE-FAIL]",
            LandingState.UNKNOWN: "[?]",
        }
        return mapping.get(report.state, f"[{report.badge}]")

    parts = [report.badge]
    if report.wt_slug:
        parts.append(f"wt/{report.wt_slug}")
    if report.state == LandingState.WT_DIRTY and report.dirty_files > 0:
        parts.append(f"{report.dirty_files} dirty")
    elif report.has_unpromoted_commits and report.state in (LandingState.WIP_WT, LandingState.TESTED):
        parts.append("unpromoted")
    elif report.lock_warning:
        parts.append(report.lock_warning)
    elif report.gate_warning:
        parts.append(report.gate_warning)
    return "[" + " • ".join(parts) + "]"
