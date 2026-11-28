#!/usr/bin/env python3
"""agent_auto_sync.py — Remote execution substrate + state push.

SSH command runner, delegated-JSON parsing, fleet fan-out timeouts,
single-host remote triggers, and the auto-toggle push. Depends on
agent_auto_base only. Re-exported through the agent_auto facade.
"""

import concurrent.futures
import json
import os
import shlex
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base


def _run_remote_cmd(host: str, cmd_str: str, timeout: float = 30.0) -> Dict[str, Any]:
    """Run one shell command on a remote host (programmatic do_run).

    Returns {ok, rc, stdout, stderr}; ok is False (never raises) when
    the engine is missing, the host is unreachable, or SSH fails.
    """
    rmod = base._remote_lib()
    if rmod is None:
        return {"ok": False, "rc": -1, "stdout": "", "stderr": "remote engine unavailable"}
    try:
        host = rmod.resolve_host(host)
        ssh_cmd = rmod.build_ssh_args(host, cmd_str, pty=False)
    except Exception as e:
        return {"ok": False, "rc": -1, "stdout": "", "stderr": f"{type(e).__name__}: {e}"[:120]}
    try:
        proc = subprocess.run(ssh_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "rc": -1, "stdout": "", "stderr": f"ssh timeout after {timeout}s"}
    except Exception as e:
        return {"ok": False, "rc": -1, "stdout": "", "stderr": f"{type(e).__name__}: {e}"[:120]}
    return {"ok": proc.returncode == 0, "rc": proc.returncode,
            "stdout": proc.stdout or "", "stderr": proc.stderr or ""}

FLEET_TRIGGER_TIMEOUT_SEC = 150.0

FLEET_TOGGLE_TIMEOUT_SEC = 20.0

def _parse_delegated_json(stdout: str) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads((stdout or "").strip())
        return data if isinstance(data, dict) else None
    except Exception:
        return None

def run_remote_trigger(host: str, enter: bool = True,
                       goal_wo: str = "", session: str = "") -> Dict[str, Any]:
    """Fan-out leg: the remote node runs its own focused Alt+A.

    Delegation (not direct drive): the remote resolves its own cue,
    spends its own verdict, and reports back. Never raises. Loose
    cueing lets headless nodes resolve via tmux instead of failing
    on the missing compositor focus; nodes predating --loose get
    one strict retry so mixed-version fleets keep working.
    """
    tail = ("" if enter else " --no-enter")
    if (goal_wo or "").strip():
        tail += f" --goal {shlex.quote(goal_wo.strip())}"
    if (session or "").strip():
        tail += f" --session {shlex.quote(session.strip())}"
    res = _run_remote_cmd(host, "agent auto prompt --json --loose" + tail,
                          timeout=FLEET_TRIGGER_TIMEOUT_SEC)
    if (not res.get("ok") and "unrecognized arguments" in (res.get("stderr") or "")
            and ("--loose" in (res.get("stderr") or "") or "--session" in (res.get("stderr") or ""))):
        fallback_tail = ("" if enter else " --no-enter")
        if (goal_wo or "").strip():
            fallback_tail += f" --goal {shlex.quote(goal_wo.strip())}"
        res = _run_remote_cmd(host, "agent auto prompt --json" + fallback_tail,
                              timeout=FLEET_TRIGGER_TIMEOUT_SEC)
    if not res.get("ok"):
        err = res.get("stderr") or f"rc={res.get('rc')}"
        if "unrecognized arguments" in err and "--no-enter" in err:
            err = ("remote predates review mode (--no-enter); sync the "
                   "node or retry without --no-enter")
        return {"host": host, "ok": False, "error": err}
    data = _parse_delegated_json(res.get("stdout", ""))
    if data is None:
        return {"host": host, "ok": False,
                "error": "unparseable remote report",
                "stdout": (res.get("stdout") or "")[:200]}
    return {"host": host, "ok": True, "report": data}

def push_auto_state(hosts: List[str], enabled: bool) -> Dict[str, Any]:
    """Push the auto toggle to remote nodes (local set stays the caller's job).

    Each host reports its own post-set state in parallel; unreachable hosts fail
    per-host without touching the rest. Never raises.
    """
    clean = [h.strip() for h in (hosts or []) if (h or "").strip()]
    cmd = f"agent auto {'on' if enabled else 'off'} --json"

    def _push_one(host: str) -> Dict[str, Any]:
        res = _run_remote_cmd(host, cmd, timeout=FLEET_TOGGLE_TIMEOUT_SEC)
        if not res.get("ok"):
            return {"host": host, "ok": False,
                    "error": res.get("stderr") or f"rc={res.get('rc')}"}
        data = _parse_delegated_json(res.get("stdout", ""))
        if data is None:
            return {"host": host, "ok": False,
                    "error": "unparseable remote state"}
        return {"host": host, "ok": True,
                "enabled": bool(data.get("enabled", enabled))}

    if len(clean) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(clean), 8)) as ex:
            pushed = list(ex.map(_push_one, clean))
    else:
        pushed = [_push_one(h) for h in clean]
    return {"enabled": bool(enabled), "pushed": pushed,
            "timestamp": int(time.time())}
