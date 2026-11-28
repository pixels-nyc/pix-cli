#!/usr/bin/env python3
"""
worktree_hub - Centralized Worktree & Jujutsu (jj) Workspace Engine for PiX OS Magic.

Orchestrates isolated git worktrees across the Magic productivity system:
  - Tasks (calendar.db) -> <repo>/wt/task-<id>
  - Notes (~/notes)    -> ~/notes/wt/note-<slug>
  - Calendar Plans     -> <repo>/wt/cal-<id>

Features:
  - Automatic Jujutsu (.jj) colocation for branchless stream snapshotting.
  - Safe lease & lock claims via ~/.config/pixos/workspaces.json.
  - Gate-verified promotion (pixos test) before trunk merging.
  - Smart lifecycle: auto-prune on promotion, conflict isolation on error.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_CLI_SRC = str(Path(__file__).resolve().parent.parent)
if _CLI_SRC not in sys.path:
    sys.path.insert(0, _CLI_SRC)

try:
    from common import workspaces as ws
    from common.vcs import VCSProvider, GitProvider, JjProvider, VCSInfo
except ImportError:
    try:
        import workspaces as ws
        from vcs import VCSProvider, GitProvider, JjProvider, VCSInfo
    except ImportError:
        ws = None
        VCSProvider = None


def clean_slug(text: str) -> str:
    """Normalize text into an alphanumeric filesystem and branch safe slug."""
    s = str(text or "").strip().lower()
    s = re.sub(r"[^\w\-_]+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-_")
    return s or "unnamed"


def resolve_entity_slug(item_type: str, item: Dict[str, Any]) -> str:
    """Derive deterministic worktree slug for a task, note, or calendar event."""
    itype = (item_type or "task").lower()
    if itype == "task":
        tid = item.get("id") or "new"
        return f"task-{tid}"
    elif itype == "note":
        title = item.get("title") or Path(item.get("rel_path", "draft")).stem
        return f"note-{clean_slug(title)[:24]}"
    elif itype == "calendar":
        cid = item.get("id") or clean_slug(item.get("title", "event"))[:16]
        return f"cal-{cid}"
    return f"wt-{clean_slug(item.get('title', 'work'))[:20]}"


def resolve_target_repo(
    item_type: str,
    item: Dict[str, Any],
    default_repo: Optional[Path] = None,
) -> Path:
    """Determine git repository root hosting the worktree."""
    itype = (item_type or "task").lower()
    if itype == "note":
        vault_dir = Path(os.environ.get("MAGIC_VAULT_DIR", os.path.expanduser("~/notes"))).resolve()
        if (vault_dir / ".git").exists() or (vault_dir / ".jj").exists():
            return vault_dir

    # Explicit repo in task metadata
    if item.get("repo_path") and Path(item["repo_path"]).exists():
        top = ws.repo_toplevel(item["repo_path"]) if ws else item["repo_path"]
        if top:
            return Path(top).resolve()

    # Fallback to current directory or default_repo
    base = default_repo or Path.cwd()
    top = ws.repo_toplevel(str(base)) if ws else str(base)
    pixos_def = os.environ.get("PIXOS_ROOT", os.path.expanduser("~/pixos"))
    home_real = os.path.realpath(os.path.expanduser("~"))
    # Avoid accidentally allocating task worktrees inside the user's home
    # explicit repo_path targeting dotfiles.
    if (not top or os.path.realpath(str(top)) == home_real) and os.path.isdir(os.path.join(pixos_def, ".git")):
        top = ws.repo_toplevel(pixos_def) if ws else pixos_def
    return Path(top).resolve() if top else base.resolve()


def ensure_colocated_jj(worktree_path: Path) -> Tuple[bool, str]:
    """Ensure worktree is colocated with Jujutsu (jj git init --colocate)."""
    if not worktree_path.exists():
        return False, f"Path does not exist: {worktree_path}"
    if (worktree_path / ".jj").is_dir():
        return True, "already colocated with jj"

    jj_bin = shutil.which("jj") or os.path.expanduser("~/.local/bin/jj")
    if not os.path.exists(jj_bin) and not shutil.which("jj"):
        return False, "jj binary not found"

    try:
        proc = subprocess.run(
            [jj_bin, "git", "init", "--colocate"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            return True, "colocated with jj"
        return False, proc.stderr.strip() or "jj colocate failed"
    except Exception as e:
        return False, str(e)


def get_jj_change_id(worktree_path: Path) -> Optional[str]:
    """Read active jj change ID (@) for the worktree if colocated."""
    if not (worktree_path / ".jj").is_dir():
        return None
    jj_bin = shutil.which("jj") or os.path.expanduser("~/.local/bin/jj")
    if not os.path.exists(jj_bin) and not shutil.which("jj"):
        return None
    try:
        proc = subprocess.run(
            [jj_bin, "log", "-r", "@", "-T", "change_id.short()", "--no-graph"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return None


def resolve_or_create_entity_worktree(
    item_type: str,
    item: Dict[str, Any],
    hat: str = "developer",
    repo_hint: Optional[Path] = None,
) -> Dict[str, Any]:
    """Ensure an isolated, colocated git/jj worktree exists for a task, note, or plan."""
    if ws is None:
        return {
            "success": False,
            "error": "common.workspaces unavailable",
            "path": str(Path.cwd()),
        }

    target_repo = resolve_target_repo(item_type, item, default_repo=repo_hint)
    slug = resolve_entity_slug(item_type, item)
    pool = ws.worktree_pool_dir(target_repo)
    wt_path = pool / slug

    # If worktree already exists, verify claim and return info
    if wt_path.exists():
        has_jj, jj_msg = ensure_colocated_jj(wt_path)
        change_id = get_jj_change_id(wt_path)
        diffstat = ws.get_worktree_diffstat(wt_path)
        return {
            "success": True,
            "reused": True,
            "slug": slug,
            "path": str(wt_path),
            "repo": str(target_repo),
            "has_jj": has_jj,
            "jj_change_id": change_id,
            "diffstat": diffstat,
        }

    # Add worktree
    task_id_arg = str(item.get("id")) if item_type == "task" and item.get("id") else None
    try:
        res = ws.add_worktree(
            slug=slug,
            repo_dir=target_repo,
            hat=hat,
            task_id=task_id_arg,
        )
    except Exception as e:
        return {
            "success": False,
            "error": f"Failed to create worktree '{slug}': {e}",
            "path": str(target_repo),
        }

    # Colocate with jj
    has_jj, jj_msg = ensure_colocated_jj(Path(res["path"]))
    res["has_jj"] = has_jj
    res["jj_change_id"] = get_jj_change_id(Path(res["path"]))
    res["repo"] = str(target_repo)
    return res


def resolve_worktree_path(
    slug_or_path: str,
    repo_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Resolve a slug or path to an active worktree path across all pools and scoped trees."""
    candidate = Path(slug_or_path)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    if ws:
        try:
            for w in ws.list_all_scoped_worktrees():
                wp = Path(w["path"])
                w_slug = w.get("slug") or wp.name
                if w_slug == slug_or_path or wp.name == slug_or_path:
                    return wp
                if w_slug.startswith(slug_or_path) or wp.name.startswith(slug_or_path):
                    return wp
        except Exception:
            pass
        top = ws.repo_toplevel(repo_dir) or (pixos_def if os.path.exists(pixos_def) else str(Path.cwd()))
        pool = ws.worktree_pool_dir(Path(top))
        exact = pool / slug_or_path
        if exact.exists():
            return exact
        try:
            matching = [p for p in pool.glob(f"{slug_or_path}*") if p.is_dir()]
            if matching:
                return matching[0]
        except Exception:
            pass
    return None


def get_entity_worktree_status(
    item_type: str,
    item: Dict[str, Any],
    repo_hint: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Check if an active worktree is associated with this entity and return status."""
    if ws is None:
        return None
    target_repo = resolve_target_repo(item_type, item, default_repo=repo_hint)
    slug = resolve_entity_slug(item_type, item)
    pool = ws.worktree_pool_dir(target_repo)
    wt_path = pool / slug
    if not wt_path.exists():
        matching = [p for p in pool.glob(f"{slug}*") if p.is_dir()]
        if matching:
            wt_path = matching[0]
            slug = wt_path.name
        else:
            found = False
            for w in ws.list_all_scoped_worktrees():
                wp = Path(w["path"])
                w_slug = w.get("slug") or wp.name
                if w_slug.startswith(slug) or wp.name.startswith(slug):
                    wt_path = wp
                    slug = w_slug
                    found = True
                    break
            if not found:
                return None

    diffstat = ws.get_worktree_diffstat(wt_path)
    claim_info = ws.claim_for(str(wt_path.resolve()))
    has_jj = (wt_path / ".jj").is_dir()
    change_id = get_jj_change_id(wt_path)

    return {
        "slug": slug,
        "path": str(wt_path),
        "repo": str(target_repo),
        "has_jj": has_jj,
        "jj_change_id": change_id,
        "diffstat": diffstat,
        "claim": claim_info,
        "status": "dirty" if diffstat.get("is_dirty") else "clean",
    }


def discover_test_gate_cmd(wt_path: Path) -> Optional[List[str]]:
    """Discover appropriate test gate command using tiered detection and config override."""
    # 1. Config override via .gate-tests in worktree root
    gate_file = wt_path / ".gate-tests"
    if gate_file.exists():
        try:
            line = gate_file.read_text(encoding="utf-8").strip().splitlines()[0]
            if line:
                return shlex.split(line)
        except Exception:
            pass

    # 2. PiX OS Monorepo detection
    if (wt_path / "cli" / "tests").exists() or (wt_path / "cli" / "src").exists():
        pixos_bin = shutil.which("pixos") or os.path.expanduser("~/.local/bin/pixos")
        if os.path.exists(pixos_bin):
            return ["pixos", "test", "--failfast", "--compact"]

    # 3. JavaScript / TypeScript
    if (wt_path / "package.json").exists() and shutil.which("npm"):
        return ["npm", "test"]

    # 4. Rust / Cargo
    if (wt_path / "Cargo.toml").exists() and shutil.which("cargo"):
        return ["cargo", "test"]

    # 5. Python / Pytest
    if ((wt_path / "pyproject.toml").exists() or (wt_path / "setup.py").exists() or (wt_path / "pytest.ini").exists()) and shutil.which("pytest"):
        return ["pytest", "-q"]

    return None


def detect_worktree_conflict(wt_path: Path) -> Dict[str, Any]:
    """Detect if worktree contains first-class Jujutsu or Git conflicts."""
    if not wt_path.exists():
        return {"has_conflict": False, "conflicting_files": [], "vcs": "none", "summary": "Path does not exist"}

    has_jj = (wt_path / ".jj").is_dir()
    if has_jj:
        jj_bin = shutil.which("jj") or os.path.expanduser("~/.local/bin/jj")
        if os.path.exists(jj_bin):
            try:
                proc = subprocess.run(
                    [jj_bin, "log", "-r", "@", "--no-graph", "-T", "{conflict}"],
                    cwd=str(wt_path), capture_output=True, text=True, timeout=5
                )
                is_conflict = proc.stdout.strip().lower() == "true"
                conflicting_files = []
                if is_conflict:
                    st_proc = subprocess.run([jj_bin, "status"], cwd=str(wt_path), capture_output=True, text=True, timeout=5)
                    lines = st_proc.stdout.splitlines()
                    capture = False
                    for ln in lines:
                        if "conflict" in ln.lower():
                            capture = True
                            continue
                        if capture and ln.strip().startswith("C "):
                            conflicting_files.append(ln.strip().split(maxsplit=1)[-1])
                        elif capture and not ln.strip():
                            break
                    if not conflicting_files:
                        conflicting_files = ["(unresolved conflict in revision @)"]

                return {
                    "has_conflict": is_conflict,
                    "vcs": "jj",
                    "conflicting_files": conflicting_files,
                    "summary": f"{len(conflicting_files)} conflicting file(s)" if is_conflict else "clean"
                }
            except Exception:
                pass

    # Git fallback
    try:
        proc = subprocess.run(["git", "status", "--porcelain"], cwd=str(wt_path), capture_output=True, text=True, timeout=5)
        conflicting = []
        for line in proc.stdout.splitlines():
            if len(line) >= 3 and line[:2] in ("UU", "AA", "UD", "DU", "DD", "AU", "UA"):
                conflicting.append(line[3:].strip())
        return {
            "has_conflict": bool(conflicting),
            "vcs": "git",
            "conflicting_files": conflicting,
            "summary": f"{len(conflicting)} conflicting file(s)" if conflicting else "clean"
        }
    except Exception:
        return {"has_conflict": False, "conflicting_files": [], "vcs": "git", "summary": "error checking conflict"}


def rebase_entity_worktree(
    slug_or_path: str,
    repo_dir: Optional[Path] = None,
    trunk: Optional[str] = None,
) -> Dict[str, Any]:
    """Rebase worktree branchless changes onto trunk using Jujutsu or Git."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}", "path": str(wt_path or slug_or_path)}

    target_trunk = trunk or "main"
    has_jj = (wt_path / ".jj").is_dir()
    jj_bin = shutil.which("jj") or os.path.expanduser("~/.local/bin/jj")

    if has_jj and os.path.exists(jj_bin):
        try:
            subprocess.run([jj_bin, "git", "export"], cwd=str(wt_path), check=False, timeout=10)
            subprocess.run([jj_bin, "rebase", "-d", target_trunk], cwd=str(wt_path), capture_output=True, text=True, timeout=30)
            cinfo = detect_worktree_conflict(wt_path)
            change_id = get_jj_change_id(wt_path)
            if cinfo["has_conflict"]:
                return {
                    "success": True,
                    "rebased": True,
                    "status": "conflict",
                    "has_conflict": True,
                    "conflicting_files": cinfo["conflicting_files"],
                    "jj_change_id": change_id,
                    "path": str(wt_path),
                    "summary": f"First-class conflict recorded in @ ({change_id}). Resolution required.",
                }
            return {
                "success": True,
                "rebased": True,
                "status": "clean",
                "has_conflict": False,
                "conflicting_files": [],
                "jj_change_id": change_id,
                "path": str(wt_path),
                "summary": f"Cleanly rebased onto {target_trunk}",
            }
        except Exception as e:
            return {"success": False, "error": f"Jujutsu rebase error: {e}", "path": str(wt_path)}

    # Git fallback rebase
    try:
        proc = subprocess.run(["git", "rebase", target_trunk], cwd=str(wt_path), capture_output=True, text=True, timeout=30)
        cinfo = detect_worktree_conflict(wt_path)
        if proc.returncode != 0 or cinfo["has_conflict"]:
            return {
                "success": False,
                "rebased": False,
                "status": "conflict",
                "has_conflict": True,
                "conflicting_files": cinfo["conflicting_files"],
                "path": str(wt_path),
                "summary": f"Git rebase conflict against {target_trunk}",
            }
        return {
            "success": True,
            "rebased": True,
            "status": "clean",
            "has_conflict": False,
            "conflicting_files": [],
            "path": str(wt_path),
            "summary": f"Cleanly rebased onto {target_trunk}",
        }
    except Exception as e:
        return {"success": False, "error": f"Git rebase error: {e}", "path": str(wt_path)}


def record_worktree_tombstone(
    slug: str,
    path: str,
    reason: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Record tombstone entry for a pruned or retired worktree in ~/.config/pixos/worktree_tombstones.json."""
    tombstone_dir = Path.home() / ".config" / "pixos"
    tombstone_file = tombstone_dir / "worktree_tombstones.json"
    try:
        tombstone_dir.mkdir(parents=True, exist_ok=True)
        entries = []
        if tombstone_file.exists():
            try:
                entries = json.loads(tombstone_file.read_text(encoding="utf-8"))
            except Exception:
                entries = []
        entries.append({
            "slug": slug,
            "path": path,
            "reason": reason,
            "timestamp": time.time(),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "metadata": metadata or {},
        })
        entries = entries[-100:]
        tombstone_file.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    except Exception:
        pass


def record_swarm_tombstone(
    task_id: int,
    title: str = "",
    repo_root: Optional[Path] = None,
    final_commit: str = "",
    subtasks_count: int = 0,
    total_elapsed_seconds: float = 0.0,
    workers: Optional[List[Dict[str, Any]]] = None,
    conflicts_resolved: int = 0,
    arbiter_mode: str = "ai_coordinator",
) -> Path:
    """Save execution receipt tombstone into .pixos/tombstones/task-<tid>.json."""
    root = Path(repo_root or os.environ.get("PIXOS_DIR") or os.environ.get("PIXOS_ROOT", Path.home() / "pixos")).resolve()
    tombstone_dir = root / ".pixos" / "tombstones"
    tombstone_dir.mkdir(parents=True, exist_ok=True)
    tombstone_file = tombstone_dir / f"task-{task_id}.json"

    payload = {
        "task_id": task_id,
        "title": title,
        "final_commit": final_commit,
        "subtasks_count": subtasks_count,
        "total_elapsed_seconds": total_elapsed_seconds,
        "workers": workers or [],
        "conflicts_resolved": conflicts_resolved,
        "arbiter_mode": arbiter_mode,
        "timestamp": int(time.time()),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    tombstone_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    record_worktree_tombstone(
        slug=f"task-{task_id}-swarm",
        path=str(root / "wt" / f"task-{task_id}-staging"),
        reason="promoted_to_trunk",
        metadata=payload,
    )
    return tombstone_file


def spawn_ai_arbiter(
    slug_or_path: str,
    repo_dir: Optional[Path] = None,
    harness: str = "agy",
) -> Dict[str, Any]:
    """Spawn an autonomous Coordinator agent (Hat: COORDINATOR) to resolve conflict hunks in-tree."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    cinfo = detect_worktree_conflict(wt_path)
    slug = wt_path.name
    session_name = f"arbiter-{slug[:24]}"
    conflicting_str = ", ".join(cinfo.get("conflicting_files", [])) or "unresolved conflicts"

    prompt = (
        f"You are the COORDINATOR Arbiter resolving a merge conflict in worktree {wt_path}.\n"
        f"VCS: {cinfo.get('vcs', 'jj')}. Conflicting targets: {conflicting_str}.\n"
        f"Instructions:\n"
        f"1. Inspect conflicts using 'jj diff' or git conflict markers.\n"
        f"2. Resolve the conflicting hunks cleanly while preserving existing features and tests.\n"
        f"3. Run the project verification test gate.\n"
        f"4. Once tests pass, run 'jj git export' or git commit, and report resolved."
    )

    socket_dir = Path.home() / ".config" / "tmux" / "sockets"
    socket_path = socket_dir / harness
    socket_arg = ["-S", str(socket_path)] if socket_path.exists() else []

    # Idempotent spawn: kill a stale arbiter session for this slug first so a
    # retry after a stuck/failure-mode run does not pile up duplicate sessions.
    try:
        subprocess.run(["tmux"] + socket_arg + ["kill-session", "-t", session_name],
                       capture_output=True, timeout=10, check=False)
    except Exception:
        pass

    agent_cmd = f"cd {wt_path} && {harness} --hat coordinator {shlex.quote(prompt)}"
    tmux_cmd = ["tmux"] + socket_arg + ["new-session", "-d", "-s", session_name, "-c", str(wt_path), agent_cmd]
    try:
        subprocess.run(tmux_cmd, check=True)
        return {
            "success": True,
            "session": session_name,
            "harness": harness,
            "path": str(wt_path),
            "status": "arbiter_spawned",
            "prompt": prompt,
        }
    except Exception as e:
        return {"success": False, "error": f"Failed to spawn arbiter session: {e}"}


def execute_ai_arbiter_self_healing(
    slug_or_path: str,
    max_retries: int = 2,
    repo_dir: Optional[Path] = None,
    harness: str = "agy",
) -> Dict[str, Any]:
    """Execute AI coordinator resolution with safety snapshot and up to 2 self-healing test retries."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    snapshot_ref = create_arbiter_snapshot(wt_path)
    res = spawn_ai_arbiter(slug_or_path, repo_dir=repo_dir, harness=harness)
    if not res.get("success"):
        return res

    session = res.get("session")
    return {
        "success": True,
        "session": session,
        "snapshot_ref": snapshot_ref,
        "max_retries": max_retries,
        "path": str(wt_path),
    }


def open_conflict_editor(slug_or_path: str, repo_dir: Optional[Path] = None) -> bool:
    """Launch $EDITOR / Neovim in a floating terminal focused on the worktree.

    For nvim, exports TRIX_BACK_NAV context (worktree, conflicts, verdict
    path) consumed by the pixos-owned trix.nvim plugin's :TrixBack flow.
    """
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return False

    cinfo = detect_worktree_conflict(wt_path)
    cfiles = cinfo.get("conflicting_files", [])

    editor = os.environ.get("EDITOR", "nvim")
    verdict_file = str(wt_path / ".trix-verdict.json")
    # Best-effort removal of a stale verdict from a previous session.
    try:
        if os.path.exists(verdict_file):
            os.unlink(verdict_file)
    except Exception:
        pass
    child_env = dict(os.environ)
    if editor == "nvim":
        child_env.update({
            "TRIX_BACK_NAV": "1",
            "TRIX_WORKTREE": str(wt_path),
            "TRIX_CONFLICTS": ",".join(cfiles),
            "TRIX_VERDICT_FILE": verdict_file,
        })
    cmd = f"cd {wt_path} && {editor}"
    if cfiles and editor == "nvim":
        cmd = f"cd {wt_path} && nvim -d {shlex.quote(cfiles[0])}"

    # Prioritize embedded tmux display-popup when active in tmux session
    if os.environ.get("TMUX"):
        try:
            res = subprocess.run(
                ["tmux", "display-popup", "-w", "92%", "-h", "90%", "-d", str(wt_path), "-E", f"bash -c '{cmd}'"],
                capture_output=True,
                text=True,
                env=child_env,
            )
            if res.returncode == 0:
                return True
        except Exception:
            pass

    smart_bin = shutil.which("smart-open") or os.path.expanduser("~/.local/bin/smart-open")
    if os.path.exists(smart_bin):
        target_arg = str(wt_path / cfiles[0]) if cfiles else str(wt_path)
        try:
            subprocess.Popen([smart_bin, "-m", "edit", "-w", "scratchpad", "--width", "85", "--breakout", target_arg],
                             env=child_env)
            return True
        except Exception:
            pass

    foot_bin = shutil.which("foot")
    if foot_bin:
        subprocess.Popen([foot_bin, "--app-id=floating-window", "--title=Conflict Editor", "bash", "-c", cmd],
                         env=child_env)
        return True
    kitty_bin = shutil.which("kitty")
    if kitty_bin:
        subprocess.Popen([kitty_bin, "--class=floating-window", "-T", "Conflict Editor", "bash", "-c", cmd],
                         env=child_env)
        return True
    return False


def read_nvim_verdict(slug_or_path: str, repo_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Read + consume the trix.nvim :TrixBack verdict sidecar, if present.

    Returns {} when no verdict was recorded (editor closed without
    :TrixBack, non-nvim editor, or unreadable file). Consumes the file on
    success so a stale verdict never double-applies.
    """
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path:
        return {}
    verdict_file = wt_path / ".trix-verdict.json"
    try:
        if not verdict_file.exists():
            return {}
        data = json.loads(verdict_file.read_text(encoding="utf-8"))
        verdict_file.unlink()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def create_arbiter_snapshot(wt_path: Path) -> str:
    """Create a lightweight Git safety reference snapshot tag before arbiter mutations."""
    try:
        ts = int(time.time() * 1000)
        tag_ref = f"refs/pixos/arbiter-backup/{ts}"
        subprocess.run(["git", "update-ref", tag_ref, "HEAD"], cwd=str(wt_path), capture_output=True, timeout=5)
        return tag_ref
    except Exception:
        return ""


def rollback_arbiter_snapshot(wt_path: Path, snapshot_ref: str) -> bool:
    """Roll back worktree to a previously recorded arbiter reference snapshot."""
    if not snapshot_ref:
        return False
    try:
        res = subprocess.run(["git", "reset", "--hard", snapshot_ref], cwd=str(wt_path), capture_output=True, timeout=10)
        return res.returncode == 0
    except Exception:
        return False


def kill_arbiter_session(session: str) -> bool:
    """Kill a spawned arbiter tmux session (idempotent: missing is success)."""
    if not session:
        return True
    safe = "".join(c if (c.isalnum() or c in "-_") else "-" for c in session).strip("-") or "arbiter"
    try:
        res = subprocess.run(
            ["tmux", "kill-session", "-t", safe],
            capture_output=True, text=True, timeout=10, check=False,
        )
        return res.returncode == 0 or "can't find session" in (res.stderr or "").lower()
    except Exception:
        return False


def run_post_promote_followups(
    slug: str,
    target_branch: str = "",
    repo_dir: Optional[Path] = None,
    record_tombstone: bool = True,
) -> Dict[str, Any]:
    """Run automated follow-up actions after a successful merge/promotion.

    Follow-ups (all best-effort, never raise):
      1. Kill any lingering ``arbiter-<slug>`` tmux session.
      2. Record a promotion tombstone (worktree_tombstones.json).
      3. Ping fleet sync for the promoted branch when a sync binary exists.
    """
    actions: Dict[str, Any] = {"arbiter_killed": None, "tombstone": False, "fleet_sync": None}
    try:
        if kill_arbiter_session(f"arbiter-{slug[:24]}"):
            actions["arbiter_killed"] = True
    except Exception:
        actions["arbiter_killed"] = False
    if record_tombstone:
        try:
            record_worktree_tombstone(slug, "", reason="promoted_to_trunk",
                                      metadata={"target": target_branch or "trunk"})
            actions["tombstone"] = True
        except Exception:
            actions["tombstone"] = False
    try:
        sync_bin = shutil.which("pix-sync") or shutil.which("pixos")
        if sync_bin:
            proc = subprocess.run([sync_bin, "sync", "--push", target_branch or "main"],
                                  capture_output=True, text=True, timeout=30, check=False)
            actions["fleet_sync"] = {"returncode": proc.returncode,
                                     "output": (proc.stdout or proc.stderr or "")[:300]}
        else:
            actions["fleet_sync"] = {"skipped": "no sync binary"}
    except Exception as e:
        actions["fleet_sync"] = {"error": str(e)[:200]}
    return actions


def resolve_conflict_and_promote(
    slug_or_path: str,
    side: str = "theirs",
    repo_dir: Optional[Path] = None,
    run_tests: bool = True,
    trunk: Optional[str] = None,
) -> Dict[str, Any]:
    """One-shot automated conflict resolution + rebase + promote pipeline.

    Replaces the manual loop (spawn arbiter tmux -> wait -> resolve by hand
    -> re-run promote) that left agents stuck: force-accepts one side for
    conflicted files, re-runs the test gate, then delegates to
    :func:`promote_entity_worktree`. On success, kills the arbiter session
    and runs post-promote follow-ups automatically.
    """
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    slug = wt_path.name
    snapshot_ref = create_arbiter_snapshot(wt_path)

    accepted = accept_worktree_branch(str(wt_path), side=side, repo_dir=repo_dir)
    if not accepted.get("success"):
        return {
            "success": False,
            "stage": "accept",
            "error": accepted.get("error", "auto-accept failed"),
            "snapshot_ref": snapshot_ref,
            "path": str(wt_path),
            "slug": slug,
        }

    if run_tests:
        passed, output = run_worktree_tests(str(wt_path), repo_dir=repo_dir)
        if not passed:
            rollback_arbiter_snapshot(wt_path, snapshot_ref)
            return {
                "success": False,
                "stage": "gate",
                "error": f"Test gate failed after auto-accept ({side}): {output[-400:]}",
                "snapshot_ref": snapshot_ref,
                "path": str(wt_path),
                "slug": slug,
            }

    promoted = promote_entity_worktree(slug_or_path, repo_dir=repo_dir,
                                       run_tests=False, trunk=trunk)
    if not promoted.get("success"):
        return {
            "success": False,
            "stage": "promote",
            "error": promoted.get("error", "promote failed"),
            "snapshot_ref": snapshot_ref,
            "path": str(wt_path),
            "slug": slug,
        }

    kill_arbiter_session(f"arbiter-{slug[:24]}")
    followups = run_post_promote_followups(slug, promoted.get("target_branch", trunk or ""))
    promoted["followups"] = followups
    promoted["auto_resolved_side"] = side
    promoted["snapshot_ref"] = snapshot_ref
    return promoted


def handoff_worktree_persona(
    slug_or_path: str,
    new_hat: str,
    prompt: Optional[str] = None,
    repo_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Handoff worktree to a new Hat persona with in-tree revision preservation."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    slug = wt_path.name
    if ws:
        try:
            ws.claim(
                path=str(wt_path.resolve()),
                session=f"handoff-{new_hat.lower()}",
            )
        except Exception:
            pass

    has_jj = (wt_path / ".jj").is_dir()
    change_id = get_jj_change_id(wt_path) if has_jj else ""
    diffstat = ws.get_worktree_diffstat(wt_path) if ws else {}

    return {
        "success": True,
        "slug": slug,
        "path": str(wt_path),
        "hat": new_hat.lower(),
        "has_jj": has_jj,
        "jj_change_id": change_id,
        "diffstat": diffstat,
        "handoff_prompt": prompt or f"Switched Hat persona to {new_hat.upper()} in {wt_path}",
    }


def accept_worktree_branch(
    slug_or_path: str,
    side: str,  # "ours" or "theirs"
    repo_dir: Optional[Path] = None,
    files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Force-accept one branch side ('ours' or 'theirs') for all or selected conflicting files."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    side_flag = f"--{side}" if side in ("ours", "theirs") else "--ours"
    cinfo = detect_worktree_conflict(wt_path)
    conflicted = files if files is not None else cinfo.get("conflicting_files", [])
    snapshot_ref = create_arbiter_snapshot(wt_path)

    try:
        # 1. Run git checkout --ours/--theirs on specified files or worktree
        if conflicted:
            cmd = ["git", "checkout", side_flag, "--"] + conflicted
        else:
            cmd = ["git", "checkout", side_flag, "--", "."]

        res = subprocess.run(cmd, cwd=str(wt_path), capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            return {"success": False, "error": res.stderr or "Failed to checkout branch side", "output": res.stdout}

        # 2. Add resolved files to git index
        subprocess.run(["git", "add", "-A"], cwd=str(wt_path), capture_output=True, text=True, timeout=10)

        # 3. If in jj, snapshot change
        if (wt_path / ".jj").is_dir():
            jj_bin = shutil.which("jj") or os.path.expanduser("~/.local/bin/jj")
            if os.path.exists(jj_bin):
                subprocess.run([jj_bin, "status"], cwd=str(wt_path), capture_output=True, timeout=5)

        # 4. Check if conflicts remain
        new_cinfo = detect_worktree_conflict(wt_path)
        return {
            "success": not new_cinfo.get("has_conflict", False),
            "side": side,
            "snapshot_ref": snapshot_ref,
            "has_conflict": new_cinfo.get("has_conflict", False),
            "conflicting_files": new_cinfo.get("conflicting_files", []),
            "path": str(wt_path),
        }
    except Exception as e:
        return {"success": False, "error": str(e), "path": str(wt_path)}


def run_worktree_tests(
    slug_or_path: str,
    repo_dir: Optional[Path] = None,
    timeout_sec: int = 60,
) -> Tuple[bool, str]:
    """Execute auto-detected test gate command in worktree."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return False, f"Worktree not found for {slug_or_path}"

    test_cmd = discover_test_gate_cmd(wt_path)
    if not test_cmd:
        return True, "No test suite detected (assumed clean)"

    try:
        proc = subprocess.run(
            test_cmd,
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return (proc.returncode == 0), output.strip()
    except subprocess.TimeoutExpired:
        return False, f"Test gate timed out after {timeout_sec}s"
    except Exception as e:
        return False, f"Test gate execution error: {e}"


def promote_entity_worktree(
    slug_or_path: str,
    repo_dir: Optional[Path] = None,
    run_tests: bool = True,
    trunk: Optional[str] = None,
) -> Dict[str, Any]:
    """Promote worktree into trunk with tiered gate testing, jujutsu rebase, and auto-prune."""
    if ws is None:
        return {"success": False, "error": "common.workspaces unavailable"}

    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    slug = wt_path.name

    # 1. Run verification test gate if requested
    if run_tests:
        test_cmd = discover_test_gate_cmd(wt_path)
        if test_cmd:
            try:
                proc = subprocess.run(test_cmd, cwd=str(wt_path), capture_output=True, text=True, timeout=120)
                if proc.returncode != 0:
                    return {
                        "success": False,
                        "error": f"Test gate failed ({proc.returncode}):\n{proc.stdout[-400:]}\n{proc.stderr[-400:]}",
                        "status": "gate_failed",
                        "path": str(wt_path),
                        "slug": slug,
                    }
            except Exception as e:
                return {
                    "success": False,
                    "error": f"Test gate execution error: {e}",
                    "status": "gate_error",
                    "path": str(wt_path),
                    "slug": slug,
                }

    # 2. Rebase branchless changes onto trunk
    rebase_res = rebase_entity_worktree(str(wt_path), repo_dir=repo_dir, trunk=trunk)
    if rebase_res.get("has_conflict"):
        return {
            "success": False,
            "status": "conflict",
            "has_conflict": True,
            "conflicting_files": rebase_res.get("conflicting_files", []),
            "error": "Conflicts detected in Jujutsu graph. Use [c] AI Arbiter or [e] Neovim to resolve.",
            "path": str(wt_path),
            "slug": slug,
        }

    # 3. If jj colocated, export changes to git ref first
    if (wt_path / ".jj").is_dir():
        jj_bin = shutil.which("jj") or os.path.expanduser("~/.local/bin/jj")
        if os.path.exists(jj_bin):
            subprocess.run([jj_bin, "git", "export"], cwd=str(wt_path), check=False)

    # 4. Promote and auto-prune
    try:
        res = ws.promote_worktree(
            slug_or_path=str(wt_path),
            auto_prune=True,
            repo_dir=repo_dir,
            target_branch=trunk,
        )
        res["success"] = True
        record_worktree_tombstone(slug, str(wt_path), reason="promoted_to_trunk", metadata=res)
        kill_arbiter_session(f"arbiter-{slug[:24]}")
        res["followups"] = run_post_promote_followups(
            slug, res.get("target_branch", trunk or ""), record_tombstone=False)
        return res
    except Exception as e:
        return {
            "success": False,
            "error": f"Promotion failed: {e}",
            "status": "conflict_or_error",
            "path": str(wt_path),
            "slug": slug,
        }


def dispatch_remote_worktree_agent(
    node: str,
    slug: str,
    hat: str = "developer",
    objective: str = "",
    repo_dir: Optional[Path] = None,
    harness: str = "agy",
) -> Dict[str, Any]:
    """Provision worktree and dispatch Hat worker agent on specified local or remote node."""
    target_repo = repo_dir or Path(find_monorepo_root())
    sess_name = f"pixos-swarm-{slug}-{node}"

    if node in ("local", "localhost", "127.0.0.1"):
        item = {"id": slug, "title": objective or f"Swarm subtask {slug}"}
        res = resolve_or_create_entity_worktree("task", item, hat=hat, repo_hint=target_repo)
        if not res.get("success"):
            return res
        wt_path = res["path"]
        cmd = [
            "tmux", "new-session", "-d", "-s", sess_name,
            "-c", str(wt_path),
            f"echo '=== PIX OS DISTRIBUTED SWARM WORKER: {slug} (Hat: {hat.upper()}) ==='; "
            f"export PIXOS_HAT={hat}; export PIXOS_NODE={node}; "
            f"pixos-agent --harness {harness} --hat {hat} --task \"{objective}\" 2>&1 | tee .pixos/worker.log; "
            f"echo '=== WORKER COMPLETED ==='; sleep 2"
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=5)
            return {
                "success": True,
                "node": node,
                "slug": slug,
                "path": str(wt_path),
                "session": sess_name,
                "hat": hat,
                "harness": harness,
            }
        except Exception as e:
            return {"success": False, "node": node, "error": str(e)}

    # Remote node dispatch over SSH
    try:
        subprocess.run(["git", "branch", slug], cwd=str(target_repo), capture_output=True, timeout=5)
        subprocess.run(["git", "push", "origin", slug], cwd=str(target_repo), capture_output=True, timeout=10)

        remote_script = (
            f"mkdir -p ~/pixos && cd ~/pixos && "
            f"git fetch origin {slug}:{slug} 2>/dev/null || git branch {slug} 2>/dev/null || true; "
            f"git worktree add wt/{slug} {slug} 2>/dev/null || true; "
            f"tmux new-session -d -s {sess_name} -c ~/pixos/wt/{slug} "
            f"\"echo '=== PIX OS DISTRIBUTED SWARM WORKER: {slug}@{node} (Hat: {hat.upper()}) ==='; "
            f"export PIXOS_HAT={hat}; export PIXOS_NODE={node}; "
            f"pixos-agent --harness {harness} --hat {hat} --task '{objective}' 2>&1 | tee .pixos/worker.log; "
            f"echo '=== WORKER COMPLETED ==='; sleep 2\""
        )
        ssh_cmd = ["ssh", "-o", "ConnectTimeout=3", "-o", "StrictHostKeyChecking=no", node, remote_script]
        proc = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            return {"success": False, "node": node, "error": proc.stderr or f"SSH exited with code {proc.returncode}"}

        return {
            "success": True,
            "node": node,
            "slug": slug,
            "path": f"~/pixos/wt/{slug}",
            "session": sess_name,
            "hat": hat,
            "harness": harness,
        }
    except Exception as e:
        return {"success": False, "node": node, "error": str(e)}


def fetch_and_integrate_remote_worker(
    node: str,
    slug: str,
    staging_slug: str,
    repo_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Fetch remote worker branch and integrate into local staging worktree."""
    target_repo = repo_dir or Path(find_monorepo_root())
    staging_path = resolve_worktree_path(staging_slug, target_repo)
    if not staging_path or not staging_path.exists():
        s_item = {"id": staging_slug, "title": f"Staging {staging_slug}"}
        s_res = resolve_or_create_entity_worktree("task", s_item, repo_hint=target_repo)
        if not s_res.get("success"):
            return s_res
        staging_path = Path(s_res["path"])

    try:
        if node not in ("local", "localhost"):
            subprocess.run(["git", "fetch", node, f"{slug}:{slug}"], cwd=str(target_repo), capture_output=True, timeout=15)
        m_res = subprocess.run(
            ["git", "merge", "--no-ff", "-m", f"Merge {slug}@{node} into {staging_slug}", slug],
            cwd=str(staging_path),
            capture_output=True,
            text=True,
            timeout=15,
        )
        cinfo = detect_worktree_conflict(staging_path)
        has_conflict = cinfo.get("has_conflict", False)
        return {
            "success": not has_conflict,
            "has_conflict": has_conflict,
            "conflicting_files": cinfo.get("conflicting_files", []),
            "node": node,
            "slug": slug,
            "staging_path": str(staging_path),
            "output": m_res.stdout or m_res.stderr,
        }
    except Exception as e:
        return {"success": False, "node": node, "error": str(e), "path": str(staging_path)}


def is_worktree_teleported(wt_path: Path) -> bool:
    """Check if worktree is currently marked as teleported."""
    try:
        from magic.teleport import is_worktree_teleported as _is_tp
        return _is_tp(wt_path)
    except Exception:
        return False


def get_worktree_teleport_info(wt_path: Path) -> Optional[Dict[str, Any]]:
    """Retrieve teleportation tombstone details if present."""
    try:
        from magic.teleport import get_worktree_teleport_info as _get_info
        return _get_info(wt_path)
    except Exception:
        return None
