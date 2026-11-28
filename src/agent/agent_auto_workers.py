#!/usr/bin/env python3
"""agent_auto_workers.py — Autonomous worker pool (spawn/refresh/live).

Hat-worker lifecycle on top of the state store. Depends on
agent_auto_base + agent_auto_state only. Re-exported through the
agent_auto facade.
"""

import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_state as state_mod

try:
    import agent_hooks as hooks
except ImportError:
    hooks = None


WORKER_START_GRACE = 300

WORKER_SPAWN_TIMEOUT = 60

WORKERS_KEEP = 20

def _hat_bin() -> Optional[str]:
    """Resolve the `hat` CLI binary (PATH or repo bin/)."""
    found = shutil.which("hat")
    if found:
        return found
    try:
        cand = Path(__file__).resolve().parents[2] / "bin" / "hat"
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    except Exception:
        pass
    return None

def _default_repo() -> str:
    """Repo scope default: this checkout's monorepo root, else ~/pixos."""
    try:
        root = Path(__file__).resolve().parents[3]
        if (root / ".git").exists():
            return str(root)
    except Exception:
        pass
    return os.path.join(base.HOME, "pixos")

def resolve_worker_repo(repo: Optional[str] = None) -> Optional[str]:
    """Repo top-level for worker scope, or None when not a git checkout."""
    cand = os.path.expanduser(repo) if repo else _default_repo()
    try:
        res = subprocess.run(
            ["git", "-C", cand, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return None

def _live_runs():
    """Live agent runs (lazy agent import; [] when unavailable)."""
    try:
        agent_dir = os.path.dirname(os.path.abspath(__file__))
        if agent_dir not in sys.path:
            sys.path.insert(0, agent_dir)
        from agent import get_all_runs
        return [r for r in get_all_runs(include_history=False)
                if isinstance(r, dict) and r.get("is_live")]
    except Exception:
        return []

def match_worker_run(worker: Dict[str, Any], runs=None):
    """Live run entry for a worker record (by name ref), or None."""
    ref = (worker or {}).get("ref", "")
    if not ref:
        return None
    if runs is None:
        runs = _live_runs()
    for r in runs:
        if not isinstance(r, dict):
            continue
        if ref in (r.get("name"), r.get("session"), r.get("run_id")):
            return r
    return None

def refresh_workers(state: Optional[Dict[str, Any]] = None,
                    runs=None) -> List[Dict[str, Any]]:
    """Recompute worker statuses from live runs. Returns enriched records."""
    if state is None:
        try:
            state = state_mod.get_auto_state()
        except Exception:
            state = {}
    workers = state.get("workers", []) if state else []
    if runs is None:
        runs = _live_runs()
    now = int(time.time())
    enriched = []
    for w in workers:
        if not isinstance(w, dict):
            continue
        w = dict(w)
        run = match_worker_run(w, runs=runs)
        if run:
            w["status"] = "running"
            w["socket"] = run.get("socket") or w.get("socket") or ""
            w["session"] = run.get("session") or w.get("session") or w.get("ref")
            w["last_seen"] = now
        elif w.get("last_seen"):
            w["status"] = "done"
        elif now - int(w.get("spawned_ts", now) or now) > WORKER_START_GRACE:
            w["status"] = "gone"
        else:
            w["status"] = w.get("status") or "starting"
        enriched.append(w)
    return enriched

def live_workers(state: Optional[Dict[str, Any]] = None,
                 runs=None) -> List[Dict[str, Any]]:
    """Worker records currently backed by a live run."""
    return [w for w in refresh_workers(state, runs=runs)
            if w.get("status") == "running"]

def spawn_worker(hat: str, task: str, repo: Optional[str] = None,
                 account: Optional[str] = None,
                 runner=None) -> Dict[str, Any]:
    """Spawn one hatted worker in a repo worktree (pool-gated).

    runner injects subprocess.run for tests. Returns {"success", "message",
    "worker"?}. The worker's prompts are covered by sweeps (classifier +
    nervous policy); use `pix stop` / `agent stop` to end it.
    """
    hat = (hat or "").strip() or "developer"
    task = (task or "").strip()
    if not task:
        return {"success": False, "message": "spawn needs a --task"}
    try:
        state = state_mod.get_auto_state()
    except Exception as e:
        return {"success": False, "message": f"cannot load auto state: {e}"}
    if not state.get("workers_enabled", False):
        return {"success": False,
                "message": "worker pool disarmed (agent auto workers on)"}
    top = resolve_worker_repo(repo)
    if top is None:
        return {"success": False,
                "message": f"not a git checkout: {repo or _default_repo()}"}
    max_n = state.get("workers_max", 3) or 3
    live = live_workers(state)
    if len(live) >= max_n:
        return {"success": False,
                "message": f"pool full ({len(live)}/{max_n} live)"}
    hat_bin = _hat_bin()
    if not hat_bin:
        return {"success": False, "message": "hat binary not found"}
    ref = f"worker-{hat}-{uuid.uuid4().hex[:6]}"
    if hooks is not None:
        try:
            if not hooks.emit_hooks("pre_spawn", {"ref": ref, "hat": hat,
                                                  "task": task[:200],
                                                  "repo": top}):
                return {"success": False,
                        "message": "pre_spawn hook blocked spawn of %s" % ref}
        except Exception:
            pass
    cmd = [hat_bin, "spawn", hat, "--task", task,
           "--repo", top, "--name-ref", ref]
    if account:
        cmd.extend([account])
    run = runner or subprocess.run
    try:
        res = run(cmd, capture_output=True, text=True,
                  timeout=WORKER_SPAWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"success": False, "message": "hat spawn timed out"}
    except Exception as e:
        return {"success": False, "message": f"spawn failed: {e}"}
    if getattr(res, "returncode", 1) != 0:
        err = (getattr(res, "stderr", "") or "").strip().splitlines()
        detail = err[-1][:160] if err else "unknown error"
        return {"success": False, "message": f"hat spawn failed: {detail}"}
    worker = {
        "ref": ref,
        "hat": hat,
        "task": task[:200],
        "repo": top,
        "session": ref,
        "socket": None,
        "status": "starting",
        "spawned_ts": int(time.time()),
        "last_seen": 0,
    }
    try:
        state = state_mod.get_auto_state()
        workers = [w for w in state.get("workers", []) if isinstance(w, dict)]
        workers.append(worker)
        state["workers"] = workers[-WORKERS_KEEP:]
        state["last_action"] = f"spawned_{ref}"
        state_mod.save_auto_state(state)
    except Exception:
        pass
    if hooks is not None:
        try:
            hooks.emit_hooks("post_spawn", {"ref": ref, "hat": hat,
                                            "task": task[:200], "repo": top,
                                            "worker": worker})
        except Exception:
            pass
    return {"success": True, "message": f"spawned {ref}",
            "worker": worker}
