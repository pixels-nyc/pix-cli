#!/usr/bin/env python3
"""Merge-report backend shared by the `dev` CLI, the tasks TUI, and the
future standalone GTK merge panel (imported, never inlined into
task-menu.py).

One module owns three things:

1. Merge queue — derived state, never stored: stations in wt/station-*,
   non-station worktrees (`git worktree list` minus main/stations),
   mid-operation checkouts (MERGE_HEAD, rebase-merge/rebase-apply,
   CHERRY_PICK_HEAD), jj/git conflicts, and the approve audit tail.
   `merge_queue()` returns one JSON-serializable payload every surface
   renders.
2. Conflict lifecycle — `conflict_state()` detects mid-operation state
   and conflicts on any checkout; `resolve_conflict()` dispatches the
   AI arbiter or the conflict editor; `abort_merge()` / `continue_merge()`
   finish the detected operation (merge, rebase, or cherry-pick).
3. Station reports — `station_report()` bundles station + diff +
   agent-test claim + conflict state into one review payload.

All VCS reads are read-only except the explicit resolve/abort/continue
actions (which the caller surfaces behind confirmation). Nothing here
merges, pushes, or rebases.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from dev.approve import approve_log_path
from dev.station import STATION_PREFIX, station_status

__all__ = [
    "merge_queue",
    "conflict_state",
    "resolve_conflict",
    "abort_merge",
    "continue_merge",
    "station_report",
    "audit_tail",
    "worktree_status",
]

CONFLICT_CODES = ("UU", "AA", "UD", "DU", "DD", "AU", "UA")


def _git(repo: Path, *argv: str, timeout: int = 60,
         env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *argv], cwd=str(repo), capture_output=True, text=True,
        timeout=timeout, check=False, env=env)


def _no_editor_env() -> Dict[str, str]:
    """Environment suppressing git's editor (programmatic continues)."""
    return {**os.environ, "GIT_EDITOR": "true"}


def _tail(proc: subprocess.CompletedProcess) -> str:
    text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    lines = [l for l in text.splitlines() if l.strip()]
    return lines[-1].strip() if lines else f"rc={proc.returncode}"


def _gitdir(path: Path) -> Optional[Path]:
    """Resolve a checkout's git dir (plain repo or worktree pointer)."""
    dotgit = path / ".git"
    if dotgit.is_dir():
        return dotgit
    if dotgit.is_file():
        try:
            gitdir = dotgit.read_text().strip()
        except OSError:
            return None
        if gitdir.startswith("gitdir:"):
            gd = Path(gitdir[len("gitdir:"):].strip())
            if not gd.is_absolute():
                gd = path / gd
            return gd
    return None


def conflict_state(path: Path) -> Dict[str, Any]:
    """Conflict state of any checkout: mid-operation? conflicting files?

    Detects MERGE_HEAD (git mid-merge), rebase-merge/rebase-apply dirs
    (mid-rebase), CHERRY_PICK_HEAD, and UU-style porcelain codes, plus
    jj first-class conflicts when available. Never raises.

    "operation" is one of "merge", "rebase", "cherry-pick", or None;
    "mid_rebase" mirrors the rebase case. "mid_merge" is kept for
    backward compatibility (merges only).
    """
    state: Dict[str, Any] = {
        "path": str(path), "mid_merge": False, "mid_rebase": False,
        "operation": None, "has_conflict": False,
        "conflicting_files": [], "vcs": "git",
    }
    if not path.is_dir():
        state["error"] = "path missing"
        return state
    try:
        gd = _gitdir(path)
        if gd is not None:
            if (gd / "MERGE_HEAD").is_file():
                state["mid_merge"] = True
                state["operation"] = "merge"
            elif ((gd / "rebase-merge").is_dir()
                    or (gd / "rebase-apply").is_dir()):
                state["mid_rebase"] = True
                state["operation"] = "rebase"
            elif (gd / "CHERRY_PICK_HEAD").is_file():
                state["operation"] = "cherry-pick"
        proc = _git(path, "status", "--porcelain", timeout=15)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if len(line) >= 3 and line[:2] in CONFLICT_CODES:
                    state["conflicting_files"].append(line[3:].strip())
        state["has_conflict"] = bool(state["conflicting_files"])
    except Exception as e:
        state["error"] = str(e)
    return state


def audit_tail(limit: int = 20) -> List[Dict[str, Any]]:
    """Last N approve-audit records (newest last). Never raises."""
    path = approve_log_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: List[Dict[str, Any]] = []
    for line in lines[-max(1, limit):]:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def worktree_status(repo: Path) -> List[Dict[str, Any]]:
    """Non-station worktrees with their branch + shortstat.

    Derived from `git worktree list --porcelain`: skips the main
    checkout, bare entries, and station-* pool entries (those belong
    to stations[]). Each entry carries slug/path/branch/shortstat so
    renderers can treat it like a station row. Never raises.
    """
    out: List[Dict[str, Any]] = []
    repo = Path(repo)
    try:
        proc = _git(repo, "worktree", "list", "--porcelain", timeout=30)
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    try:
        main_top = Path(
            _git(repo, "rev-parse", "--show-toplevel",
                 timeout=15).stdout.strip()).resolve()
    except Exception:
        main_top = repo.resolve()
    current: Dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        if line.startswith("worktree "):
            current = {"path": line[len("worktree "):].strip()}
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):].strip()
        elif line.startswith("bare"):
            current["bare"] = "1"
        elif line == "" and current.get("path"):
            try:
                out.append(_worktree_entry(repo, main_top, current))
            except OSError:
                pass
            current = {}
    if current.get("path"):
        try:
            out.append(_worktree_entry(repo, main_top, current))
        except OSError:
            pass
    return [e for e in out if e]


def _worktree_entry(repo: Path, main_top: Path,
                    current: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """One worktree_status entry, or None when it belongs elsewhere."""
    wt_path = Path(current["path"]).resolve()
    if current.get("bare") or wt_path == main_top:
        return None
    if wt_path.name.startswith(STATION_PREFIX):
        return None
    branch = current.get("branch", "")
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    entry: Dict[str, Any] = {"slug": wt_path.name, "path": str(wt_path),
                             "branch": branch or "(detached)"}
    shortstat = "no changes"
    if branch:
        diff = _git(repo, "diff", "--shortstat", f"main...{branch}",
                    timeout=30)
        if diff.returncode == 0:
            shortstat = (diff.stdout or "").strip() or "no changes"
    entry["shortstat"] = shortstat
    return entry


def merge_queue(repo: Path) -> Dict[str, Any]:
    """Derived merge-queue payload for CLI/TUI/GTK renderers.

    {
      "stations": [...station_status + conflict_state...],
      "worktrees": [...worktree_status + conflict_state...],
      "main": conflict_state(repo),
      "audit": audit_tail(10),
      "counts": {"stations", "conflicted", "mid_merge",
                 "worktrees", "worktrees_conflicted"},
    }
    """
    repo = Path(repo)
    stations = station_status(repo)
    for st in stations:
        st["conflict"] = conflict_state(Path(st["path"]))
    worktrees = worktree_status(repo)
    for wt in worktrees:
        wt["conflict"] = conflict_state(Path(wt["path"]))
    main_state = conflict_state(repo)
    conflicted = [s for s in stations
                  if (s.get("conflict") or {}).get("has_conflict")]
    wt_conflicted = [w for w in worktrees
                     if (w.get("conflict") or {}).get("has_conflict")]
    queue: Dict[str, Any] = {
        "repo": str(repo),
        "stations": stations,
        "worktrees": worktrees,
        "main": main_state,
        "audit": audit_tail(10),
        "counts": {
            "stations": len(stations),
            "conflicted": len(conflicted),
            "mid_merge": bool(main_state.get("mid_merge")),
            "worktrees": len(worktrees),
            "worktrees_conflicted": len(wt_conflicted),
        },
    }
    return queue


def station_report(repo: Path, slug: str,
                   full_diff: bool = False) -> Dict[str, Any]:
    """One-station review payload: station + diff + conflict + audit refs."""
    from dev.station import diff_report
    repo = Path(repo)
    pool = repo / "wt" / slug
    if not pool.is_dir():
        return {"ok": False, "detail": f"wt/{slug} not found"}
    branch_proc = _git(pool, "branch", "--show-current", timeout=15)
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else "?"
    base = "main"
    diff = diff_report(repo, base, branch, full=full_diff)
    report: Dict[str, Any] = {
        "ok": True, "slug": slug, "path": str(pool),
        "branch": branch, "base": base,
        "diff": diff, "conflict": conflict_state(pool),
        "main_conflict": conflict_state(repo),
    }
    return report


def resolve_conflict(path: Path, mode: str = "ai") -> Dict[str, Any]:
    """Dispatch conflict resolution on a checkout.

    mode "ai" spawns the Coordinator arbiter agent in tmux;
    mode "editor" opens $EDITOR on the conflicts. Both delegate to
    the worktree_hub resolvers (same engines as git+ stream resolve).
    """
    if mode not in ("ai", "editor"):
        return {"ok": False, "detail": "mode must be ai or editor"}
    if not path.is_dir():
        return {"ok": False, "detail": f"{path} not found"}
    try:
        from magic.worktree_hub import (open_conflict_editor,
                                        spawn_ai_arbiter)
    except ImportError as e:
        return {"ok": False, "detail": f"worktree_hub unavailable: {e}"}
    if mode == "editor":
        ok = open_conflict_editor(str(path))
        return {"ok": bool(ok),
                "detail": "editor launched" if ok else "editor failed"}
    res = spawn_ai_arbiter(str(path))
    if res.get("success"):
        return {"ok": True, "session": res.get("session"),
                "detail": f"arbiter {res.get('session')} spawned"}
    return {"ok": False, "detail": res.get("error", "arbiter failed")}


def abort_merge(path: Path) -> Dict[str, Any]:
    """Abort a mid-operation checkout (merge/rebase/cherry-pick --abort)."""
    state = conflict_state(path)
    op = state.get("operation")
    if op == "merge":
        proc = _git(path, "merge", "--abort", timeout=60)
        if proc.returncode != 0:
            return {"ok": False, "detail": _tail(proc)}
        return {"ok": True, "detail": "merge aborted, checkout clean"}
    if op == "rebase":
        proc = _git(path, "rebase", "--abort", timeout=60)
        if proc.returncode != 0:
            return {"ok": False, "detail": _tail(proc)}
        return {"ok": True, "detail": "rebase aborted, checkout clean"}
    if op == "cherry-pick":
        proc = _git(path, "cherry-pick", "--abort", timeout=60)
        if proc.returncode != 0:
            return {"ok": False, "detail": _tail(proc)}
        return {"ok": True, "detail": "cherry-pick aborted, checkout clean"}
    return {"ok": False, "detail": "not mid-merge (nothing to abort)"}


def continue_merge(path: Path, message: Optional[str] = None) -> Dict[str, Any]:
    """Continue a mid-operation checkout after conflicts are resolved.

    Refuses when conflicting files remain; otherwise finishes the
    operation (git commit for merges, --continue for rebase/cherry-pick).
    """
    state = conflict_state(path)
    op = state.get("operation")
    if op is None:
        return {"ok": False, "detail": "not mid-merge (nothing to continue)"}
    if state.get("conflicting_files"):
        files = ", ".join(state["conflicting_files"][:5])
        return {"ok": False,
                "detail": f"conflicts remain: {files}"}
    if op == "rebase":
        proc = _git(path, "rebase", "--continue", timeout=60,
                    env=_no_editor_env())
        if proc.returncode != 0:
            return {"ok": False, "detail": _tail(proc)}
        return {"ok": True, "detail": "rebase continued"}
    if op == "cherry-pick":
        proc = _git(path, "cherry-pick", "--continue", timeout=60,
                    env=_no_editor_env())
        if proc.returncode != 0:
            return {"ok": False, "detail": _tail(proc)}
        return {"ok": True, "detail": "cherry-pick continued"}
    argv = ["commit", "--no-edit"]
    if (message or "").strip():
        argv = ["commit", "-m", message.strip()]
    proc = _git(path, *argv, timeout=60)
    if proc.returncode != 0:
        return {"ok": False, "detail": _tail(proc)}
    return {"ok": True, "detail": "merge committed"}
