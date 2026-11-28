"""PiX OS modular file-tree / workdir / git-tree engine (trix backend).

Pure-stdlib navigation and git-status primitives shared by the `trix`
files mode. No curses, no subprocess tmux, no HOME reads: callers pass
explicit roots. Fast unit-testable core; TUI rendering stays in
`cli/src/magic/tree_navigator.py`.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "FileEntry",
    "list_dir",
    "read_preview",
    "find_git_root",
    "git_file_status",
    "worktree_list",
    "branch_list",
    "log_list",
]


@dataclass
class FileEntry:
    """One directory entry with yazi-style metadata."""

    name: str
    path: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0
    is_symlink: bool = False
    is_hidden: bool = False
    is_git_repo: bool = False


def _entry_for(path: Path) -> Optional[FileEntry]:
    try:
        st = path.stat(follow_symlinks=False)
    except OSError:
        return None
    is_link = path.is_symlink()
    is_dir = path.is_dir()
    return FileEntry(
        name=path.name,
        path=str(path),
        is_dir=is_dir,
        size=st.st_size,
        mtime=st.st_mtime,
        is_symlink=is_link,
        is_hidden=path.name.startswith("."),
        is_git_repo=is_dir and (path / ".git").exists(),
    )


def list_dir(
    path: str,
    show_hidden: bool = False,
    dirs_first: bool = True,
) -> List[FileEntry]:
    """List one directory level, sorted dirs-first then natural name order.

    Unreadable entries are skipped; an unreadable root yields [].
    """
    root = Path(path)
    try:
        children = list(root.iterdir())
    except OSError:
        return []
    out: List[FileEntry] = []
    for child in children:
        if child.name.startswith(".") and not show_hidden:
            continue
        ent = _entry_for(child)
        if ent is not None:
            out.append(ent)
    if dirs_first:
        out.sort(key=lambda e: (not e.is_dir, e.name.lower(), e.name))
    else:
        out.sort(key=lambda e: (e.name.lower(), e.name))
    return out


def read_preview(path: str, max_bytes: int = 65536, max_lines: int = 500) -> Dict[str, Any]:
    """Read a small text preview of a file for the right-hand column."""
    result: Dict[str, Any] = {"path": path, "lines": [], "truncated": False, "binary": False}
    try:
        with open(path, "rb") as f:
            raw = f.read(max_bytes + 1)
    except OSError as exc:
        result["error"] = str(exc)
        return result
    if b"\x00" in raw[:8192]:
        result["binary"] = True
        return result
    result["truncated"] = len(raw) > max_bytes
    text = raw[:max_bytes].decode("utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) > max_lines:
        result["truncated"] = True
        lines = lines[:max_lines]
    result["lines"] = lines
    return result


def _run_git(args: List[str], cwd: str, timeout: float = 10.0) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git"] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def find_git_root(path: str) -> Optional[str]:
    """Return the enclosing git toplevel for path, or None."""
    code, out = _run_git(["rev-parse", "--show-toplevel"], cwd=path)
    if code != 0:
        return None
    root = out.strip().splitlines()
    return root[0] if root else None


def git_file_status(repo: str) -> Dict[str, str]:
    """Map relpath -> two-char porcelain status for tracked changes."""
    code, out = _run_git(["--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=normal"], cwd=repo)
    if code != 0:
        return {}
    status: Dict[str, str] = {}
    for line in out.splitlines():
        if len(line) < 4:
            continue
        code2 = line[:2]
        name = line[3:].strip().strip('"')
        if " -> " in name:  # renames: index the target path
            name = name.split(" -> ", 1)[1]
        status[name] = code2
    return status


def _parse_worktree_porcelain(out: str) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():
            if cur:
                items.append(cur)
                cur = {}
            continue
        key, _, val = line.partition(" ")
        cur[key] = val.strip()
    if cur:
        items.append(cur)
    return items


def worktree_list(repo: str) -> List[Dict[str, str]]:
    """List worktrees via `git worktree list --porcelain`."""
    code, out = _run_git(["worktree", "list", "--porcelain"], cwd=repo)
    if code != 0:
        return []
    return _parse_worktree_porcelain(out)


def branch_list(repo: str) -> List[Dict[str, str]]:
    """List local branches with short sha and subject."""
    code, out = _run_git(
        ["branch", "--format=%(refname:short)|%(objectname:short)|%(subject)", "--sort=-committerdate"],
        cwd=repo,
    )
    if code != 0:
        return []
    branches: List[Dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            branches.append({"name": parts[0], "sha": parts[1], "subject": parts[2]})
    return branches


def log_list(repo: str, limit: int = 50) -> List[Dict[str, str]]:
    """List recent commits (hash, short date, subject, author)."""
    code, out = _run_git(
        ["log", f"--max-count={max(1, limit)}", "--format=%H|%h|%ad|%an|%s", "--date=short"],
        cwd=repo,
    )
    if code != 0:
        return []
    commits: List[Dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("|", 4)
        if len(parts) == 5:
            commits.append({
                "hash": parts[0],
                "short": parts[1],
                "date": parts[2],
                "author": parts[3],
                "subject": parts[4],
            })
    return commits
