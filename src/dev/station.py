#!/usr/bin/env python3
"""Station engine for the `dev` hub CLI: stage offboarded branches locally.

When a remote agent finishes, its done packet carries a `code` report
(branch/base/commit/tests). `station_branch` fetches that branch from
the shared remote, stages it into the local `wt/` pool for review, and
renders a diff report against the base — the stage half of the
stage-then-approve merge policy. Nothing here merges, pushes, rebases,
or amends: approval stays an explicit `dev approve` action.

Staged worktrees are named `station-<slug>` so they never collide with
agent-owned `wt/<slug>` checkouts.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = [
    "STATION_PREFIX",
    "station_slug",
    "validate_code_report",
    "fetch_branch",
    "stage_worktree",
    "diff_report",
    "station_branch",
    "station_status",
]

STATION_PREFIX = "station-"

SHA_RE = re.compile(r"^[0-9a-f]{4,40}$", re.IGNORECASE)


def station_slug(branch: str) -> str:
    """Local pool slug for a stationed branch: station-<sanitized>."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", (branch or "").strip())
    safe = re.sub(r"^/+|/+$", "", safe).replace("/", "-")
    return f"{STATION_PREFIX}{safe or 'branch'}"


def validate_code_report(code: Any) -> Dict[str, Any]:
    """Validate a done-packet `code` object.

    Returns {"ok", "report" | "error"}. Required: branch (pushed topic
    branch). Optional with defaults: base (main), commit, tests,
    tests_passed, files.
    """
    if not isinstance(code, dict):
        return {"ok": False, "error": "code report must be an object"}
    branch = str(code.get("branch") or "").strip()
    if not branch:
        return {"ok": False, "error": "code report needs `branch`"}
    if branch.startswith("-") or ".." in branch or " " in branch:
        return {"ok": False, "error": f"refusing unsafe branch {branch!r}"}
    base = str(code.get("base") or "main").strip() or "main"
    commit = str(code.get("commit") or "").strip()
    if commit and not SHA_RE.match(commit):
        return {"ok": False, "error": f"invalid commit sha {commit!r}"}
    files = code.get("files") or []
    if not isinstance(files, list):
        return {"ok": False, "error": "`files` must be a list"}
    return {"ok": True, "report": {
        "branch": branch,
        "base": base,
        "commit": commit or None,
        "tests": str(code.get("tests") or "").strip() or None,
        "tests_passed": code.get("tests_passed"),
        "files": [str(f) for f in files],
    }}


def _git(repo: Path, *argv: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *argv], cwd=str(repo), capture_output=True, text=True,
        timeout=timeout, check=False)


def _last_line(proc: subprocess.CompletedProcess) -> str:
    tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    lines = [l for l in tail.splitlines() if l.strip()]
    return lines[-1].strip() if lines else f"rc={proc.returncode}"


def fetch_branch(repo: Path, branch: str,
                 remote: str = "origin") -> Dict[str, Any]:
    """Fetch a topic branch from the shared remote (read-only)."""
    proc = _git(repo, "fetch", remote, branch, timeout=180)
    if proc.returncode != 0:
        return {"ok": False, "detail": _last_line(proc)}
    rev = _git(repo, "rev-parse", "--short", "FETCH_HEAD", timeout=30)
    sha = rev.stdout.strip() if rev.returncode == 0 else ""
    return {"ok": True, "sha": sha, "detail": f"fetched {branch} ({sha})"}


def stage_worktree(repo: Path, branch: str, slug: Optional[str] = None,
                   remote: str = "origin") -> Dict[str, Any]:
    """Stage a fetched branch into wt/station-<slug> for review.

    Idempotent: an existing station worktree on the same branch is
    reused (resynced to the fetched tip); a station on a different
    branch is an error, never clobbered.
    """
    slug = slug or station_slug(branch)
    pool = repo / "wt"
    dest = pool / slug
    try:
        pool.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {"ok": False, "detail": f"pool not writable: {e}"}

    if dest.exists():
        cur = _git(dest, "branch", "--show-current", timeout=30)
        if cur.returncode == 0 and cur.stdout.strip() == branch:
            _git(dest, "fetch", remote, branch, timeout=180)
            _git(dest, "reset", "--hard", "FETCH_HEAD", timeout=60)
            return {"ok": True, "path": str(dest), "slug": slug,
                    "detail": f"resynced existing {slug}"}
        have = cur.stdout.strip() if cur.returncode == 0 else "?"
        return {"ok": False,
                "detail": f"{slug} stations {have}, not {branch} "
                          f"(remove it or pick another slug)"}

    proc = _git(repo, "worktree", "add", "--detach", str(dest),
                f"{remote}/{branch}", timeout=180)
    if proc.returncode != 0:
        # Fallback: plain branch ref (already fetched to FETCH_HEAD).
        proc = _git(repo, "fetch", remote, branch, timeout=180)
        if proc.returncode != 0:
            return {"ok": False, "detail": _last_line(proc)}
        proc = _git(repo, "worktree", "add", "--detach", str(dest),
                    "FETCH_HEAD", timeout=180)
    if proc.returncode != 0:
        return {"ok": False, "detail": _last_line(proc)}
    # Track the topic branch name for readable diffs/promotion.
    _git(dest, "checkout", "-B", branch, "HEAD", timeout=60)
    return {"ok": True, "path": str(dest), "slug": slug,
            "detail": f"staged {branch} at {dest}"}


def diff_report(repo: Path, base: str, branch: str,
                full: bool = False) -> Dict[str, Any]:
    """Diffstat (or full diff) of branch vs base. Read-only."""
    stat = _git(repo, "diff", "--stat", f"{base}...{branch}", timeout=60)
    if stat.returncode != 0:
        return {"ok": False, "detail": _last_line(stat)}
    files = _git(repo, "diff", "--name-only", f"{base}...{branch}",
                 timeout=60)
    short = _git(repo, "diff", "--shortstat", f"{base}...{branch}",
                 timeout=60)
    report: Dict[str, Any] = {
        "ok": True, "base": base, "branch": branch,
        "stat": stat.stdout or "",
        "files": (files.stdout or "").split(),
        "shortstat": (short.stdout or "").strip() or "no changes",
    }
    if full:
        body = _git(repo, "diff", f"{base}...{branch}", timeout=60)
        report["diff"] = body.stdout or ""
    return report


def station_branch(repo: Path, code: Dict[str, Any],
                   remote: str = "origin",
                   full_diff: bool = False) -> Dict[str, Any]:
    """Fetch + stage + diff a code report. Returns the station record."""
    valid = validate_code_report(code)
    if not valid["ok"]:
        return {"ok": False, "step": "validate", "detail": valid["error"]}
    rep = valid["report"]
    branch, base = rep["branch"], rep["base"]

    fetched = fetch_branch(repo, branch, remote=remote)
    if not fetched["ok"]:
        return {"ok": False, "step": "fetch", "detail": fetched["detail"],
                "report": rep}
    if rep["commit"] and fetched.get("sha") and \
            not fetched["sha"].startswith(rep["commit"][:7]) and \
            not rep["commit"].startswith(fetched["sha"]):
        rep = dict(rep, commit_drift={
            "reported": rep["commit"], "fetched": fetched["sha"]})

    staged = stage_worktree(repo, branch, remote=remote)
    if not staged["ok"]:
        return {"ok": False, "step": "stage", "detail": staged["detail"],
                "report": rep, "fetch": fetched}

    diff = diff_report(repo, base, branch, full=full_diff)
    return {"ok": True, "report": rep, "fetch": fetched,
            "station": staged, "diff": diff}


def station_status(repo: Path) -> List[Dict[str, Any]]:
    """Station worktrees in the pool with their branch + diffstat."""
    out: List[Dict[str, Any]] = []
    pool = Path(repo) / "wt"
    try:
        entries = sorted(pool.iterdir())
    except OSError:
        return []
    for dest in entries:
        if not dest.is_dir() or not dest.name.startswith(STATION_PREFIX):
            continue
        cur = _git(dest, "branch", "--show-current", timeout=15)
        branch = cur.stdout.strip() if cur.returncode == 0 else "?"
        entry: Dict[str, Any] = {"slug": dest.name, "path": str(dest),
                                 "branch": branch}
        diff = _git(repo, "diff", "--shortstat", f"main...{branch}",
                    timeout=30)
        entry["shortstat"] = (diff.stdout or "").strip() or "no changes"
        out.append(entry)
    return out
