"""Project / worktree bridge: reuses PiX OS discovery for tree roots.

Thin adapters over `common.workspaces` + the project dock registry so
trix files mode offers the same project roots as `pix project` without
duplicating discovery logic. All functions degrade to [] / {} when the
shared modules are unavailable (headless minimal installs).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List


def _workspaces():
    try:
        from common import workspaces as ws

        return ws
    except Exception:
        return None


def project_roots() -> List[Dict[str, Any]]:
    """Discovered project repositories (name, path, type, branch)."""
    ws = _workspaces()
    if ws is None:
        return []
    try:
        return ws.discover_project_repositories()
    except Exception:
        return []


def docked_roots() -> List[Dict[str, Any]]:
    """Active project-dock entries as {name, path} rows."""
    try:
        from project.project import get_dock_registry

        reg = get_dock_registry() or {}
    except Exception:
        return []
    rows: List[Dict[str, Any]] = []
    for name, info in reg.items():
        path = info.get("path") if isinstance(info, dict) else None
        if path and Path(path).exists():
            rows.append({"name": name, "path": str(path)})
    return rows


def scoped_worktrees() -> List[Dict[str, Any]]:
    """All worktrees across discovered scopes (project + wt pool)."""
    ws = _workspaces()
    if ws is None:
        return []
    try:
        return ws.list_all_scoped_worktrees()
    except Exception:
        return []


def worktrees_for(repo: str) -> List[Dict[str, Any]]:
    """Worktrees for one repo path (porcelain fields + diffstat)."""
    ws = _workspaces()
    if ws is None:
        return []
    try:
        return ws.list_worktrees(Path(repo))
    except Exception:
        return []


def repo_context(path: str) -> Dict[str, Any]:
    """Branch/root/claim context for a path (mirrors workspaces shape)."""
    ws = _workspaces()
    if ws is None:
        return {"path": path}
    try:
        return ws.resolve_repo_context(path)
    except Exception:
        return {"path": path}
