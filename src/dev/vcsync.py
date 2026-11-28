#!/usr/bin/env python3
"""Fleet VCS sync routine for the `dev` hub CLI.

Wraps the git+ lane engine (`auto`, `lanes`, `converge`), the worktree
fleet sync (`agent work sync` / `pixos worktree sync`), and cross-lane
diffs into one routine developers run habitually:

  dev sync                 # checkpoint + lane matrix + worktree status
  dev sync --diff node/bl  # what differs between a lane and trunk
  dev sync --wt slug       # sync one worktree across the fleet
  dev sync --all           # checkpoint every fleet-manifest repo

All VCS effects go through the `git+` / `agent work` CLIs; this module
only shapes arguments and renders the combined report. Never pushes
peer lanes, never force-merges — those invariants belong to git+.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from dev.delegate import EngineResult, run_cli

__all__ = [
    "lane_matrix",
    "checkpoint",
    "converge_preview",
    "worktree_fleet_status",
    "sync_worktree",
    "lane_diff",
    "resolve_lane_ref",
]


def lane_matrix(paths: Optional[List[str]] = None,
                fetch: bool = False) -> EngineResult:
    """Read-only lane matrix (trunk + node/* ahead/behind)."""
    argv = ["lanes", "--json"]
    if fetch:
        argv.append("--fetch")
    if paths:
        argv += paths
    return run_cli("git+", argv, timeout=120)


def checkpoint(message: Optional[str] = None,
               paths: Optional[List[str]] = None,
               fleet_all: bool = False,
               dry_run: bool = False) -> EngineResult:
    """Checkpoint working copy to this host's lane and push it."""
    argv = ["auto", "--json"]
    if fleet_all:
        argv.append("--all")
    if message:
        argv += ["--message", message]
    if dry_run:
        argv.append("--dry-run")
    if paths:
        argv += paths
    return run_cli("git+", argv, timeout=300)


def converge_preview(paths: Optional[List[str]] = None) -> EngineResult:
    """Preview fast-forwardable lanes (never applies)."""
    argv = ["converge", "--json"]
    if paths:
        argv += paths
    return run_cli("git+", argv, timeout=120)


def worktree_fleet_status() -> EngineResult:
    """Parallel worktree list with jj change IDs and conflict flags."""
    return run_cli("git+", ["stream", "list", "--json"], timeout=120)


def sync_worktree(slug: str, targets: Optional[List[str]] = None,
                  fleet: bool = False) -> EngineResult:
    """Sync one worktree's topic branch to target nodes (no lease move)."""
    argv = ["work", "sync", slug, "--json"]
    if fleet:
        argv.append("--fleet")
    for tgt in targets or []:
        argv += ["--sync-target", tgt]
    return run_cli("agent", argv, timeout=300)


def resolve_lane_ref(lane: str) -> str:
    """Normalize a lane spelling to a diffable ref.

    Accepts `node/node-a`, `node-a`, `vps/node/node-a`; returns the remote ref
    (`vps/node/bl`) so diffs work without a local lane checkout.
    """
    text = (lane or "").strip()
    if "/" in text and not text.startswith("node/"):
        return text  # already a remote ref (vps/node/node-a)
    short = text[len("node/"):] if text.startswith("node/") else text
    if not short:
        return text
    return f"vps/node/{short}"


def lane_diff(lane: str, trunk: str = "main",
              stat_only: bool = True) -> EngineResult:
    """Diff a fleet lane against trunk via git+ passthrough."""
    ref = resolve_lane_ref(lane)
    argv = ["diff", "--stat", f"{ref}...{trunk}"] if stat_only else \
        ["diff", f"{ref}...{trunk}"]
    return run_cli("git+", argv, timeout=120)


def parse_lane_states(matrix: EngineResult) -> Dict[str, Any]:
    """Summarize a lanes --json payload into {repo, diverged, states}."""
    summary: Dict[str, Any] = {"repos": [], "diverged": []}
    if not matrix.ok:
        summary["error"] = matrix.detail
        return summary
    try:
        payload = json.loads(matrix.stdout or "{}")
    except ValueError:
        summary["error"] = "unparseable lanes output"
        return summary
    for repo in payload.get("results", []):
        entry = {"path": repo.get("path"), "trunk": repo.get("trunk"),
                 "lanes": []}
        for lane in repo.get("lanes", []):
            entry["lanes"].append({
                "lane": lane.get("lane"),
                "ahead": lane.get("ahead", 0),
                "behind": lane.get("behind", 0),
                "state": lane.get("state"),
                "checkpoint_style": lane.get("checkpoint_style", "mono"),
                "badge": ("◉split"
                          if lane.get("checkpoint_style") == "split"
                          else "●mono"),
            })
            if lane.get("state") == "diverged":
                summary["diverged"].append(
                    f"{lane.get('lane')} ({repo.get('path')})")
        summary["repos"].append(entry)
    return summary
