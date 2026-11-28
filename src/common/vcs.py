#!/usr/bin/env python3
"""
vcs.py — Unified Version Control System (VCS) Provider Engine for PiX OS.

Abstracts Git, Jujutsu (jj), and future VCS backends behind a unified provider
interface to power VCS-agnostic desktop surfaces (Waybar, GTK HUD, Git Chrono)
and distributed fleet worktree operations.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import functools
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple


@functools.lru_cache(maxsize=8)
def _resolve_bin_cached(name: str, path: str, fallback: str) -> str:
    return shutil.which(name, path=path) or fallback


def resolve_jj_bin() -> str:
    """Jujutsu binary path, cached per PATH value.

    `shutil.which` walks PATH on every call; VCS flows invoke jj
    dozens of times per operation, so the scan is cached — keyed on
    PATH so tests that install shims keep working.
    """
    path = os.environ.get("PATH", os.defpath)
    return _resolve_bin_cached("jj", path, os.path.expanduser("~/.local/bin/jj"))


def resolve_git_bin() -> str:
    """Git binary path, cached per PATH value (same rationale)."""
    path = os.environ.get("PATH", os.defpath)
    return _resolve_bin_cached("git", path, "/usr/bin/git")


@dataclass
class VCSInfo:
    kind: str  # "git" | "jj"
    root: Path
    rev: str  # Branch name, Bookmark, or Change-ID
    commit_id: str  # Short commit hash
    is_dirty: bool
    is_conflicted: bool
    description: str = ""


class VCSProvider(ABC):
    """Abstract base class for PiX OS version control providers."""

    def __init__(self, root: Path):
        self.root = root.resolve()

    @property
    @abstractmethod
    def kind(self) -> str:
        """Provider identifier ('git' or 'jj')."""
        pass

    @classmethod
    def detect(cls, path: Optional[Path] = None) -> Optional["VCSProvider"]:
        """Auto-detect active VCS provider starting from path up to root."""
        start = (path or Path.cwd()).resolve()
        curr = start
        while True:
            # Prefer colocated jj if present
            if (curr / ".jj").is_dir():
                return JjProvider(curr)
            if (curr / ".git").exists():
                return GitProvider(curr)
            if curr.parent == curr:
                break
            curr = curr.parent
        return None

    @classmethod
    def ensure_colocated(cls, path: Optional[Path] = None) -> Tuple[bool, str]:
        """Ensure the target Git repository is colocated with Jujutsu (.jj).

        If .jj does not exist but a Git repository does, runs `jj git init --colocate`.
        Returns (success, message).
        """
        start = (path or Path.cwd()).resolve()
        curr = start
        git_root = None
        while True:
            if (curr / ".jj").is_dir():
                return True, f"Already colocated at {curr}"
            if (curr / ".git").exists():
                git_root = curr
                break
            if curr.parent == curr:
                break
            curr = curr.parent

        if not git_root:
            return False, "Not inside a Git repository"

        jj_bin = resolve_jj_bin()
        if not os.path.exists(jj_bin):
            return False, f"Jujutsu binary not found at {jj_bin}"

        proc = subprocess.run(
            [jj_bin, "git", "init", "--colocate"],
            cwd=str(git_root), capture_output=True, text=True, check=False
        )
        if proc.returncode == 0:
            return True, f"Successfully colocated {git_root} with Jujutsu"
        return False, proc.stderr.strip() or "Failed to run jj git init --colocate"

    @abstractmethod
    def get_info(self) -> VCSInfo:
        """Inspect current working copy revision, branch/change-id, and conflict status."""
        pass

    @abstractmethod
    def list_workspaces(self) -> List[Dict[str, Any]]:
        """List all isolated worktrees/workspaces for this repository."""
        pass

    @abstractmethod
    def checkpoint(self, message: str) -> Optional[str]:
        """Snapshot or commit active working copy state before handoff or switch."""
        pass

    @abstractmethod
    def safe_rebase(self, upstream: str) -> Tuple[bool, str]:
        """Safely rebase local branch/change onto upstream; abort without data loss on conflict."""
        pass

    @abstractmethod
    def undo(self) -> bool:
        """Undo last VCS mutation if supported by backend."""
        pass

    @abstractmethod
    def new_revision(self, base: Optional[str] = None) -> Tuple[bool, str]:
        """Create a new branchless revision or commit."""
        pass

    @abstractmethod
    def describe(self, message: str) -> Tuple[bool, str]:
        """Update or set the description/message for current revision."""
        pass

    @abstractmethod
    def get_op_log(self, limit: int = 8) -> List[Dict[str, Any]]:
        """Retrieve recent VCS operations or reflog history."""
        pass


class GitProvider(VCSProvider):
    """Standard Git backend provider."""

    @property
    def kind(self) -> str:
        return "git"

    def get_info(self) -> VCSInfo:
        # Resolve branch or detached HEAD
        br_proc = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=str(self.root), capture_output=True, text=True, timeout=3, check=False
        )
        branch = br_proc.stdout.strip()

        # Resolve commit ID
        rev_proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(self.root), capture_output=True, text=True, timeout=3, check=False
        )
        commit_id = rev_proc.stdout.strip() or "unknown"
        rev_name = branch or commit_id

        # Dirty check
        st_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(self.root), capture_output=True, text=True, timeout=3, check=False
        )
        is_dirty = bool(st_proc.stdout.strip())

        # Check for in-progress merge/rebase conflict
        git_dir = self.root / ".git"
        if git_dir.is_file():
            # Worktree pointer file
            try:
                line = git_dir.read_text().strip()
                if line.startswith("gitdir:"):
                    git_dir = Path(line.split(":", 1)[1].strip())
            except Exception:
                pass

        is_conflicted = (
            (git_dir / "MERGE_HEAD").exists()
            or (git_dir / "rebase-merge").exists()
            or (git_dir / "rebase-apply").exists()
        )

        return VCSInfo(
            kind=self.kind,
            root=self.root,
            rev=rev_name,
            commit_id=commit_id,
            is_dirty=is_dirty,
            is_conflicted=is_conflicted,
            description=branch
        )

    def list_workspaces(self) -> List[Dict[str, Any]]:
        res = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(self.root), capture_output=True, text=True, timeout=5, check=False
        )
        if res.returncode != 0:
            return []

        worktrees = []
        current: Dict[str, Any] = {}
        for line in res.stdout.splitlines():
            if line.startswith("worktree "):
                if current and "path" in current:
                    worktrees.append(current)
                current = {"path": line.split(" ", 1)[1].strip()}
            elif line.startswith("HEAD "):
                current["head"] = line.split(" ", 1)[1].strip()
            elif line.startswith("branch "):
                current["branch"] = line.split(" ", 1)[1].strip()
            elif line == "bare":
                current["bare"] = True
            elif line == "detached":
                current["detached"] = True
        if current and "path" in current:
            worktrees.append(current)

        return worktrees

    def checkpoint(self, message: str) -> Optional[str]:
        st = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(self.root), capture_output=True, text=True, timeout=3, check=False
        )
        if not st.stdout.strip():
            return None
        subprocess.run(["git", "add", "-A"], cwd=str(self.root), check=False)
        c = subprocess.run(
            ["git", "commit", "-m", message],
            cwd=str(self.root), capture_output=True, text=True, check=False
        )
        if c.returncode == 0:
            rev_proc = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=str(self.root), capture_output=True, text=True, check=False
            )
            return rev_proc.stdout.strip()
        return None

    def safe_rebase(self, upstream: str) -> Tuple[bool, str]:
        # Stash if dirty
        st_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(self.root), capture_output=True, text=True, timeout=3, check=False
        )
        stashed = False
        if st_proc.stdout.strip():
            stash_res = subprocess.run(
                ["git", "stash", "push", "-m", "pixos-pre-rebase-autostash"],
                cwd=str(self.root), capture_output=True, text=True, check=False
            )
            stashed = stash_res.returncode == 0

        # Attempt rebase
        rebase_proc = subprocess.run(
            ["git", "rebase", upstream],
            cwd=str(self.root), capture_output=True, text=True, check=False
        )
        if rebase_proc.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], cwd=str(self.root), check=False)
            if stashed:
                subprocess.run(["git", "stash", "pop"], cwd=str(self.root), check=False)
            return False, f"Rebase conflict against {upstream} (cleanly aborted)"

        if stashed:
            subprocess.run(["git", "stash", "pop"], cwd=str(self.root), check=False)

        return True, "Rebased cleanly"

    def undo(self) -> bool:
        return False

    def new_revision(self, base: Optional[str] = None) -> Tuple[bool, str]:
        return False, "Branchless revisions require colocated Jujutsu ('git+')"

    def describe(self, message: str) -> Tuple[bool, str]:
        proc = subprocess.run(
            ["git", "commit", "--amend", "-m", message],
            cwd=str(self.root), capture_output=True, text=True, check=False
        )
        return proc.returncode == 0, "Updated commit message" if proc.returncode == 0 else proc.stderr.strip()

    def get_op_log(self, limit: int = 8) -> List[Dict[str, Any]]:
        proc = subprocess.run(
            ["git", "reflog", f"-n{limit}", "--pretty=format:%h\t%cr\t%gs"],
            cwd=str(self.root), capture_output=True, text=True, check=False
        )
        ops = []
        if proc.returncode == 0 and proc.stdout.strip():
            for line in proc.stdout.strip().splitlines():
                if "\t" in line:
                    parts = line.split("\t", 2)
                    ops.append({
                        "id": parts[0],
                        "time": parts[1] if len(parts) > 1 else "",
                        "desc": parts[2] if len(parts) > 2 else ""
                    })
        return ops


class JjProvider(VCSProvider):
    """Jujutsu (jj) VCS provider operating over native or colocated Git repositories."""

    @property
    def kind(self) -> str:
        return "jj"

    def _jj_bin(self) -> str:
        return resolve_jj_bin()

    def get_info(self) -> VCSInfo:
        jj = self._jj_bin()
        # Query current working copy commit info
        tmpl = 'change_id.short() ++ "\t" ++ commit_id.short() ++ "\t" ++ empty ++ "\t" ++ conflict ++ "\t" ++ description.first_line()'
        proc = subprocess.run(
            [jj, "log", "-r", "@", "-T", tmpl, "--no-graph"],
            cwd=str(self.root), capture_output=True, text=True, timeout=4, check=False
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = proc.stdout.strip().split("\t")
            change_id = parts[0] if len(parts) > 0 else "unknown"
            commit_id = parts[1] if len(parts) > 1 else "unknown"
            is_empty = (parts[2].lower() == "true") if len(parts) > 2 else True
            is_conflicted = (parts[3].lower() == "true") if len(parts) > 3 else False
            desc = parts[4] if len(parts) > 4 else ""

            # Check bookmark on current revision
            bm_proc = subprocess.run(
                [jj, "bookmark", "list", "-r", "@"],
                cwd=str(self.root), capture_output=True, text=True, timeout=3, check=False
            )
            bookmark = ""
            if bm_proc.returncode == 0 and bm_proc.stdout.strip():
                first_line = bm_proc.stdout.strip().splitlines()[0]
                bookmark = first_line.split(":", 1)[0].strip()

            rev_name = bookmark or change_id
            return VCSInfo(
                kind=self.kind,
                root=self.root,
                rev=rev_name,
                commit_id=commit_id,
                is_dirty=not is_empty,
                is_conflicted=is_conflicted,
                description=desc
            )

        # Fallback to generic Git inspection if jj command fails
        return GitProvider(self.root).get_info()

    def list_workspaces(self) -> List[Dict[str, Any]]:
        jj = self._jj_bin()
        proc = subprocess.run(
            [jj, "workspace", "list"],
            cwd=str(self.root), capture_output=True, text=True, timeout=4, check=False
        )
        if proc.returncode != 0:
            return GitProvider(self.root).list_workspaces()

        workspaces = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            name, rest = line.split(":", 1)
            name = name.strip()
            parts = rest.strip().split()
            path_str = parts[0] if parts else "."
            ws_path = (self.root / path_str).resolve()
            change_id = parts[1] if len(parts) > 1 else None

            workspaces.append({
                "slug": name,
                "path": str(ws_path),
                "change_id": change_id,
                "in_pool": name != "default" and "wt" in ws_path.parts
            })

        return workspaces

    def checkpoint(self, message: str) -> Optional[str]:
        jj = self._jj_bin()
        # In jj, working copy is always an ongoing revision; we describe it or start a new change
        desc_proc = subprocess.run(
            [jj, "describe", "-m", message],
            cwd=str(self.root), capture_output=True, text=True, check=False
        )
        if desc_proc.returncode == 0:
            rev_proc = subprocess.run(
                [jj, "log", "-r", "@", "-T", "change_id.short()", "--no-graph"],
                cwd=str(self.root), capture_output=True, text=True, check=False
            )
            return rev_proc.stdout.strip()
        return None

    def safe_rebase(self, upstream: str) -> Tuple[bool, str]:
        jj = self._jj_bin()
        # jj allows first-class conflicts, so rebase always preserves state without data loss
        proc = subprocess.run(
            [jj, "rebase", "-d", upstream],
            cwd=str(self.root), capture_output=True, text=True, check=False
        )
        if proc.returncode == 0:
            return True, "Rebased with Jujutsu"
        return False, proc.stderr.strip() or "JJ rebase failed"

    def undo(self) -> bool:
        jj = self._jj_bin()
        proc = subprocess.run([jj, "undo"], cwd=str(self.root), check=False)
        return proc.returncode == 0

    def new_revision(self, base: Optional[str] = None) -> Tuple[bool, str]:
        jj = self._jj_bin()
        cmd = [jj, "new"]
        if base:
            cmd.append(base)
        proc = subprocess.run(cmd, cwd=str(self.root), capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            info = self.get_info()
            return True, info.rev
        return False, proc.stderr.strip() or "Failed to create new revision"

    def describe(self, message: str) -> Tuple[bool, str]:
        jj = self._jj_bin()
        proc = subprocess.run([jj, "describe", "-m", message],
                              cwd=str(self.root), capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return True, "Revision message updated"
        return False, proc.stderr.strip() or "Failed to describe revision"

    def get_op_log(self, limit: int = 8) -> List[Dict[str, Any]]:
        jj = self._jj_bin()
        tmpl = 'id.short() ++ "\t" ++ time.ago() ++ "\t" ++ description.first_line() ++ "\n"'
        proc = subprocess.run([jj, "op", "log", "--no-graph", "--limit", str(limit), "-T", tmpl],
                              cwd=str(self.root), capture_output=True, text=True, check=False)
        ops = []
        if proc.returncode == 0 and proc.stdout.strip():
            for line in proc.stdout.strip().splitlines():
                if "\t" in line:
                    parts = line.split("\t", 2)
                    ops.append({
                        "id": parts[0],
                        "time": parts[1] if len(parts) > 1 else "",
                        "desc": parts[2] if len(parts) > 2 else ""
                    })
        return ops

    def export_git(self) -> bool:
        jj = self._jj_bin()
        proc = subprocess.run([jj, "git", "export"], cwd=str(self.root), check=False)
        return proc.returncode == 0

    def import_git(self) -> bool:
        jj = self._jj_bin()
        proc = subprocess.run([jj, "git", "import"], cwd=str(self.root), check=False)
        return proc.returncode == 0
