"""Detect accidental stale-copy overwrites in staged or working-tree diffs.

A stale-copy overwrite happens when an agent or editor writes an outdated
version of a file over newer work, silently deleting lines that were landed
in recent commits alongside unrelated edits.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

# Volatile auto-generated state/theme/log files that legitimately churn.
VOLATILE_FILENAMES = frozenset(
    {
        "session-layout.json",
        "wallpapers.json",
        "wallpapers.local.json",
        "remote-grouping-memory.json",
        "theme.json",
        "PROGRESS.md",
        "AGENT_WORK_ORDERS.md",
        "Cargo.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
    }
)

VOLATILE_EXTENSIONS = frozenset(
    {
        ".lock",
        ".log",
        ".pyc",
        ".pyo",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bin",
        ".so",
        ".o",
        ".a",
    }
)

_MIN_MEANINGFUL_LEN = 8


@dataclass(frozen=True)
class StaleOverwriteHit:
    """Summary of a detected stale-copy overwrite on a single file."""

    path: str
    reverted_count: int
    recent_commits: List[str]
    sample_lines: List[str]

    def format_summary(self) -> str:
        commits = ", ".join(self.recent_commits[:3]) or "recent commits"
        return (
            f"{self.path}: removes {self.reverted_count} line(s) added in last 24h "
            f"({commits})"
        )


def is_volatile_path(rel_path: str) -> bool:
    """Return True for auto-generated state, lock, log, or binary paths."""
    p = Path(rel_path)
    if p.name in VOLATILE_FILENAMES:
        return True
    if p.suffix.lower() in VOLATILE_EXTENSIONS:
        return True
    return False


def _is_meaningful_line(line: str) -> bool:
    s = line.strip()
    if len(s) < _MIN_MEANINGFUL_LEN:
        return False
    # Ignore pure punctuation / brace / comment-only lines.
    if all(ch in "{}()[];,." for ch in s):
        return False
    return True


def _parse_unified_diff_lines(diff_text: str) -> tuple[list[str], list[str]]:
    """Return (removed_lines, added_lines) from a -U0 unified diff."""
    removed: list[str] = []
    added: list[str] = []
    for raw in diff_text.splitlines():
        if raw.startswith(("---", "+++", "@@")):
            continue
        if raw.startswith("-"):
            removed.append(raw[1:].strip())
        elif raw.startswith("+"):
            added.append(raw[1:].strip())
    return removed, added


def _recent_added_lines(
    repo: str,
    rel_path: str,
    hours: int,
    max_commits: int = 10,
    ref: Optional[str] = None,
) -> dict[str, str]:
    """Map normalized line -> 'sha subject' for lines added in recent commits."""
    cmd = [
        "git",
        "-C",
        repo,
        "log",
        f"--since={hours} hours ago",
        f"-n{max_commits}",
        "--format=__COMMIT__%h %s",
        "-p",
        "-U0",
    ]
    if ref:
        cmd.append(ref)
    cmd.extend(["--", rel_path])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if proc.returncode != 0 or not proc.stdout:
        return {}

    added_by_line: dict[str, str] = {}
    current_commit = ""
    for raw in proc.stdout.splitlines():
        if raw.startswith("__COMMIT__"):
            current_commit = raw[len("__COMMIT__") :].strip()
            continue
        if raw.startswith(("---", "+++", "@@", "diff ", "index ")):
            continue
        if raw.startswith("+"):
            norm = raw[1:].strip()
            if _is_meaningful_line(norm) and norm not in added_by_line:
                added_by_line[norm] = current_commit
    return added_by_line


def _numstat_deletions(
    repo: str, staged: bool, base_ref: str = "HEAD"
) -> Optional[dict[str, int]]:
    """Return {rel_path: deleted_lines} via a single git diff --numstat call."""
    cmd = ["git", "-C", repo, "diff", "--numstat"]
    if staged:
        cmd.append("--cached")
    else:
        cmd.append(base_ref)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out: dict[str, int] = {}
    for ln in proc.stdout.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) != 3:
            continue
        _, dels, path = parts
        if dels == "-":
            continue
        try:
            out[path] = int(dels)
        except ValueError:
            continue
    return out


def _ref_file_line_count(repo: str, ref: str, rel_path: str) -> int:
    """Return line count of rel_path at git ref, or 0 on error."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "show", f"{ref}:{rel_path}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout:
            return 0
        return len(proc.stdout.splitlines())
    except Exception:
        return 0


def detect_stale_overwrites(
    repo: str,
    paths: Iterable[str],
    *,
    staged: bool = True,
    hours: int = 24,
    min_lines: int = 5,
    compare_ref: Optional[str] = None,
    mass_shrink_lines: int = 200,
    mass_shrink_ratio: float = 0.35,
) -> List[StaleOverwriteHit]:
    """Inspect candidate file diffs and return any likely stale-copy overwrites.

    Catches both:
    1. Reverts of lines added within `hours` on HEAD (or `compare_ref`).
    2. Mass-shrink / wholesale file replacements removing >= `mass_shrink_lines`
       net meaningful lines AND >= `mass_shrink_ratio` of the file's previous
       line count (even when the wiped lines are older than `hours`).

    Fails open on git errors or missing HEAD so infrastructure issues never
    brick commits.
    """
    repo_real = os.path.realpath(repo)
    hits: List[StaleOverwriteHit] = []
    candidate_paths = [p for p in paths if p and not is_volatile_path(p)]
    if not candidate_paths:
        return hits

    # Fast pre-filter: a single `git diff --numstat` avoids spawning thousands
    # of per-file subprocesses on large dirty trees.
    base_ref = "HEAD"
    if not staged and compare_ref:
        chk = subprocess.run(
            ["git", "-C", repo_real, "rev-parse", "--verify", "--quiet", compare_ref],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if chk.returncode != 0:
            compare_ref = None
    numstat = _numstat_deletions(repo_real, staged=staged, base_ref=base_ref)
    if numstat is not None:
        cmp_numstat = (
            _numstat_deletions(repo_real, staged=False, base_ref=compare_ref)
            if (not staged and compare_ref)
            else None
        )
        filtered = []
        for p in candidate_paths:
            d_head = numstat.get(p, 0)
            d_cmp = cmp_numstat.get(p, 0) if cmp_numstat is not None else 0
            if max(d_head, d_cmp) >= min_lines:
                filtered.append(p)
        candidate_paths = filtered

    for rel_path in candidate_paths:
        active_ref = base_ref
        cmd = ["git", "-C", repo_real, "diff"]
        if staged:
            cmd.append("--cached")
        else:
            cmd.append(active_ref)
        cmd.extend(["-U0", "--", rel_path])

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        diff_out = proc.stdout if proc.returncode == 0 else ""
        if not diff_out and not staged and compare_ref:
            active_ref = compare_ref
            proc = subprocess.run(
                ["git", "-C", repo_real, "diff", compare_ref, "-U0", "--", rel_path],
                capture_output=True,
                text=True,
                timeout=5,
            )
            diff_out = proc.stdout if proc.returncode == 0 else ""
        if not diff_out:
            continue

        # Skip binary diffs.
        if re.search(r"^Binary files .+ differ$", diff_out, re.MULTILINE):
            continue

        removed, added = _parse_unified_diff_lines(diff_out)
        added_set = set(added)
        net_removed = [
            ln for ln in removed if _is_meaningful_line(ln) and ln not in added_set
        ]
        if len(net_removed) < min_lines:
            continue

        recent = _recent_added_lines(repo_real, rel_path, hours=hours)
        if compare_ref:
            for ln, cref in _recent_added_lines(
                repo_real, rel_path, hours=hours, ref=compare_ref
            ).items():
                recent.setdefault(ln, cref)

        matched_lines: list[str] = []
        matched_commits: list[str] = []
        seen_commits: set[str] = set()
        for ln in net_removed:
            commit_ref = recent.get(ln)
            if commit_ref:
                matched_lines.append(ln)
                if commit_ref not in seen_commits:
                    seen_commits.add(commit_ref)
                    matched_commits.append(commit_ref)

        if len(matched_lines) >= min_lines:
            hits.append(
                StaleOverwriteHit(
                    path=rel_path,
                    reverted_count=len(matched_lines),
                    recent_commits=matched_commits,
                    sample_lines=matched_lines[:3],
                )
            )
            continue

        # Mass-shrink / wholesale replacement guard: catches reverting a file
        # to an older copy even if the wiped work is older than `hours`.
        if mass_shrink_lines > 0 and len(net_removed) >= mass_shrink_lines:
            base_total = _ref_file_line_count(repo_real, active_ref, rel_path)
            if base_total > 0 and (len(net_removed) / base_total) >= mass_shrink_ratio:
                pct = int(round((len(net_removed) / base_total) * 100))
                hits.append(
                    StaleOverwriteHit(
                        path=rel_path,
                        reverted_count=len(net_removed),
                        recent_commits=[f"mass-shrink -{pct}% vs {active_ref}"],
                        sample_lines=net_removed[:3],
                    )
                )

    return hits
