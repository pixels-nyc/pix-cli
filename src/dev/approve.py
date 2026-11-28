#!/usr/bin/env python3
"""Approval gate for the `dev` hub CLI: test gate + promote + audit.

`dev approve` is the second half of the stage-then-approve merge
policy: it re-runs the test gate inside a station worktree, merges the
stationed branch into the base via the shared `promote_worktree`
primitive, prunes the station, and appends an audit record. Every step
is explicit — this module never runs as a side effect of collect.

Audit records append to ~/.config/pixos/dev/approve.log.jsonl
($DEV_APPROVE_LOG overrides) as one JSON object per line.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

APPROVE_LOG_ENV = "DEV_APPROVE_LOG"

__all__ = [
    "APPROVE_LOG_ENV",
    "approve_log_path",
    "run_test_gate",
    "promote_station",
    "prune_station",
    "approve_station",
    "audit",
]


def approve_log_path() -> Path:
    """Append-only audit log for approvals (env override wins)."""
    override = os.environ.get(APPROVE_LOG_ENV)
    if override:
        return Path(override)
    return Path.home() / ".config" / "pixos" / "dev" / "approve.log.jsonl"


def audit(record: Dict[str, Any]) -> Path:
    """Append one audit record (stamps ts). Returns the log path."""
    path = approve_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = dict(record)
    entry.setdefault("ts", datetime.now(timezone.utc).isoformat(
        timespec="seconds"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return path


def run_test_gate(worktree: Path, tests: Optional[str] = None,
                  timeout: int = 600) -> Dict[str, Any]:
    """Run the reported test command (or the unit tier) in a worktree."""
    cmd = (tests or "").strip()
    if cmd:
        argv: List[str] = ["bash", "-lc", cmd]
    else:
        argv = ["test", "--unit", "--compact"]
    try:
        proc = subprocess.run(argv, cwd=str(worktree), capture_output=True,
                              text=True, timeout=max(1, int(timeout)),
                              check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "cmd": cmd or "test --unit",
                "detail": "test gate timed out"}
    except FileNotFoundError:
        return {"ok": False, "cmd": cmd or "test --unit",
                "detail": "test runner not found"}
    tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    lines = [l for l in tail.splitlines() if l.strip()]
    return {"ok": proc.returncode == 0, "cmd": cmd or "test --unit",
            "rc": proc.returncode,
            "detail": lines[-1].strip() if lines
            else ("passed" if proc.returncode == 0 else "failed")}


def promote_station(repo: Path, slug: str, target: Optional[str] = None,
                    message: Optional[str] = None,
                    squash: bool = False) -> Dict[str, Any]:
    """Merge a station worktree's branch into target via promote_worktree."""
    try:
        from common.workspaces import promote_worktree
    except ImportError as e:
        return {"ok": False, "detail": f"workspaces unavailable: {e}"}
    try:
        res = promote_worktree(slug, target_branch=target, squash=squash,
                               auto_prune=False, commit_msg=message,
                               repo_dir=repo)
    except ValueError as e:
        return {"ok": False, "detail": str(e)}
    except Exception as e:
        return {"ok": False, "detail": f"promote failed: {e}"}
    if isinstance(res, dict):
        return {"ok": True, "detail": str(res.get("branch") or slug),
                "result": res}
    return {"ok": True, "detail": str(res or slug)}


def prune_station(repo: Path, slug: str) -> Dict[str, Any]:
    """Remove a station worktree from the pool (branch kept)."""
    proc = subprocess.run(
        ["git", "worktree", "remove", "--force", f"wt/{slug}"],
        cwd=str(repo), capture_output=True, text=True, timeout=60,
        check=False)
    if proc.returncode != 0:
        tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        return {"ok": False, "detail": tail.splitlines()[-1]
                if tail else "prune failed"}
    subprocess.run(["git", "worktree", "prune"], cwd=str(repo),
                   capture_output=True, timeout=30, check=False)
    return {"ok": True, "detail": f"pruned wt/{slug}"}


def approve_station(repo: Path, slug: str,
                    target: Optional[str] = None,
                    message: Optional[str] = None,
                    tests: Optional[str] = None,
                    squash: bool = False,
                    skip_gate: bool = False,
                    keep: bool = False) -> Dict[str, Any]:
    """Full approval: test gate → promote → prune → audit.

    Returns {"ok", "steps", "record"}. The audit record is written only
    on success; failures return the failed step without merging.
    """
    wt_path = repo / "wt" / slug
    if not wt_path.is_dir():
        return {"ok": False, "step": "locate",
                "detail": f"wt/{slug} not found"}
    steps: List[Dict[str, Any]] = []

    if not skip_gate:
        gate = run_test_gate(wt_path, tests)
        steps.append({"step": "test gate", "ok": gate["ok"],
                      "detail": f"{gate['cmd']}: {gate['detail']}",
                      "required": True})
        if not gate["ok"]:
            return {"ok": False, "steps": steps, "step": "test gate",
                    "detail": gate["detail"]}
    else:
        steps.append({"step": "test gate", "ok": True,
                      "detail": "skipped (--no-gate)", "required": False})

    promo = promote_station(repo, slug, target=target, message=message,
                            squash=squash)
    steps.append({"step": "promote", "ok": promo["ok"],
                  "detail": promo["detail"], "required": True})
    if not promo["ok"]:
        return {"ok": False, "steps": steps, "step": "promote",
                "detail": promo["detail"]}

    if not keep:
        pruned = prune_station(repo, slug)
        steps.append({"step": "prune", "ok": pruned["ok"],
                      "detail": pruned["detail"], "required": False})
    else:
        steps.append({"step": "prune", "ok": True,
                      "detail": "kept (--keep)", "required": False})

    record = {"action": "approve", "slug": slug,
              "target": target or "default",
              "message": message, "tests": tests, "squash": squash,
              "gate": None if skip_gate else steps[0]["detail"]}
    audit(record)
    return {"ok": True, "steps": steps, "record": record}
