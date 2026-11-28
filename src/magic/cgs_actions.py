#!/usr/bin/env python3
"""cgs_actions.py — trix per-run cgroup controls (WO-CGS-UX-001).

Pure helpers behind trix's throttle / freeze-thaw actions. The TUI owns
keybindings and status display; this module owns target resolution and
the `dev cgs` delegate seam (one stub point for tests).

Only local targets are actionable: remote rows refuse with a reason
(their node owns governance; `dev --node` is the fleet path).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BIN_DIR = Path(__file__).resolve().parent.parent.parent / "bin"

__all__ = [
    "BIN_DIR",
    "resolve_scope_unit",
    "proc_cgroup_unit",
    "ensure_cgs_adopt",
    "cgs_cgroup_dir",
    "run_dev_cgs",
    "throttle_run",
    "freeze_thaw_run",
]

EXCLUDED_CGROUP_LEAVES = {
    "user@1000.service", "system.slice", "user.slice",
    "user-1000.slice", "init.scope"
}


def cgs_cgroup_dir(unit: str) -> Optional[Path]:
    """Find cgroup v2 directory for a unit or direct adopt leaf."""
    if not unit:
        return None
    base_dirs = [
        Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/agy.slice"),
        Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice"),
        Path("/sys/fs/cgroup/user@1000.service/agy.slice"),
        Path("/sys/fs/cgroup"),
    ]
    for b in base_dirs:
        cand = b / unit
        if cand.is_dir():
            return cand
    return None


def proc_cgroup_unit(pid: int) -> str:
    """Innermost systemd unit (.scope, .service, .slice) or cgroup leaf hosting a PID."""
    if not pid or not isinstance(pid, int) or pid <= 0:
        return ""
    try:
        with open(f"/proc/{pid}/cgroup", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split(":")
                if len(parts) != 3:
                    continue
                leaf = parts[2].rstrip("/").rsplit("/", 1)[-1]
                if (leaf.endswith((".scope", ".service", ".slice")) or
                        leaf.startswith(("cgs-adopt-", "cgs-agy-", "cgs-"))) and leaf not in EXCLUDED_CGROUP_LEAVES:
                    return leaf
    except Exception:
        pass
    return ""


def ensure_cgs_adopt(pid: int) -> str:
    """Ensure a PID is assigned to an isolated cgroup v2 leaf under agy.slice."""
    if not pid or not isinstance(pid, int) or pid <= 0:
        return ""
    u = proc_cgroup_unit(pid)
    if u and (u.startswith(("cgs-adopt-", "cgs-agy-", "cgs-")) or u.endswith(".scope")):
        return u
    base_dirs = [
        Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/agy.slice"),
        Path("/sys/fs/cgroup/user@1000.service/agy.slice"),
        Path("/sys/fs/cgroup/agy.slice"),
    ]
    for b in base_dirs:
        if b.is_dir():
            cg_dir = b / f"cgs-adopt-{pid}"
            try:
                cg_dir.mkdir(parents=True, exist_ok=True)
                (cg_dir / "cgroup.procs").write_text(f"{pid}\n")
                try:
                    from adopt.adopt_audit import record_adopt_event
                    record_adopt_event(
                        "cgs-isolate", pid, caller="cgs_actions.py",
                        unit=f"cgs-adopt-{pid}", ok=True,
                        message=f"isolated into {cg_dir}",
                    )
                except Exception:
                    pass
                return f"cgs-adopt-{pid}"
            except Exception:
                pass
    return ""


def resolve_scope_unit(target: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """(scope_unit, refusal) for a trix row target across all topologies:
    session, window, pane, external_runtime (bare terminal), or grouped run.

    Returns ("", reason) when the row cannot be governed: no target,
    non-local node, loose/untracked run, or missing scope_unit.
    """
    if not target:
        return "", "no target selected"
    node = target.get("node", "local")
    if node != "local":
        return "", f"remote runs govern on their node ({node})"

    run_meta = target.get("run_meta") or {}
    unit = (run_meta.get("scope_unit") or target.get("scope_unit") or "").strip()
    if unit:
        return unit, ""

    # Inspect candidate process IDs for pane, external terminal, or window
    candidate_pids: List[int] = []
    pane_pid = target.get("pane_pid")
    if isinstance(pane_pid, int) and pane_pid > 0:
        candidate_pids.append(pane_pid)
    pid = target.get("pid") or (target.get("data") or {}).get("pid")
    if isinstance(pid, int) and pid > 0:
        candidate_pids.append(pid)
    for p in (target.get("panes") or []):
        if isinstance(p, dict):
            p_pid = p.get("pane_pid")
            if isinstance(p_pid, int) and p_pid > 0:
                candidate_pids.append(p_pid)

    # 1. Direct candidate PID cgroup inspection
    for p in candidate_pids:
        u = proc_cgroup_unit(p)
        if u and u not in EXCLUDED_CGROUP_LEAVES:
            return u, ""

    # 2. Inspect child processes of candidate PIDs (e.g. bash shell spawning agent binary)
    for p in candidate_pids:
        try:
            with open(f"/proc/{p}/task/{p}/children", "r") as cfh:
                for c_str in cfh.read().split():
                    if c_str.isdigit():
                        u = proc_cgroup_unit(int(c_str))
                        if u and u not in EXCLUDED_CGROUP_LEAVES:
                            return u, ""
        except Exception:
            pass

    # 3. If target has hat, agent ID, or pane PID, adopt into cgs-adopt leaf
    is_agent = bool(target.get("hat") or target.get("agent_id") or run_meta.get("hat") or run_meta.get("agent_id"))
    for p in candidate_pids:
        if is_agent or target.get("type") == "pane":
            u = ensure_cgs_adopt(p)
            if u:
                return u, ""

    # Query tmux session scope if available
    sess_name = target.get("session") or target.get("name")
    sock = target.get("socket") or "default"
    if sess_name and sock:
        try:
            from pix import session_scope_unit
            u = session_scope_unit(sock, sess_name)
            if u and u not in EXCLUDED_CGROUP_LEAVES:
                return u, ""
        except Exception:
            pass

    t_type = target.get("type", "run")
    if t_type == "external_runtime":
        # Adopt bare process into cgs-adopt leaf
        for p in candidate_pids:
            u = ensure_cgs_adopt(p)
            if u:
                return u, ""
        return "", f"bare process [pid {pid or '?'}] has no active cgroup scope"

    if not run_meta or not any(
            run_meta.get(k) for k in ("bin", "account", "provider",
                                      "hat", "conversation")):
        return "", "loose run: no tracked scope to govern"
    return "", "run has no scope unit yet (rescan?)"


def run_dev_cgs(argv: List[str], timeout: int = 60) -> Tuple[int, str, str]:
    """Run `dev cgs ...`, capturing output. Never raises."""
    direct = BIN_DIR / "dev"
    cmd = [str(direct) if direct.is_file() else "dev", "cgs", *argv]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=max(1, int(timeout)), check=False)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) \
            else (e.stdout or "")
        return 124, out, "dev cgs timed out"
    except FileNotFoundError:
        return 127, "", "dev CLI not found"
    except OSError as e:
        return 1, "", str(e)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def throttle_run(target: Optional[Dict[str, Any]],
                 quota: int,
                 force: bool = False) -> Dict[str, Any]:
    """Set CPUQuota on a row's scope. Returns {"ok", "message"}."""
    if quota < 1 or quota > 400:
        return {"ok": False,
                "message": f"bad quota '{quota}' (want 1..400 percent)"}

    # Boundary check against resource policy unless force=True
    clamped_msg = ""
    effective_quota = quota
    if not force:
        try:
            try:
                from auto.policy import get_resource_policy
            except ImportError:
                from policy import get_resource_policy
            pol = get_resource_policy()
            floor_pct = max(10, pol.get("floor_pct", 15))
            roof_pct = pol.get("roof_pct", 85)
            if effective_quota < floor_pct:
                effective_quota = floor_pct
                clamped_msg = f" (clamped to policy floor {floor_pct}%)"
            elif effective_quota > roof_pct:
                effective_quota = roof_pct
                clamped_msg = f" (clamped to policy roof {roof_pct}%)"
        except Exception:
            if effective_quota < 10:
                effective_quota = 10
                clamped_msg = " (clamped to safety floor 10%)"

    unit, refusal = resolve_scope_unit(target)
    if not unit:
        return {"ok": False, "message": refusal}

    # Direct cpu.max control for cgs-adopt-* or custom cgroups
    if unit.startswith(("cgs-adopt-", "cgs-agy-", "cgs-")):
        cg_dir = cgs_cgroup_dir(unit)
        if cg_dir:
            cpu_max_file = cg_dir / "cpu.max"
            if cpu_max_file.exists():
                try:
                    val_str = "max 100000" if effective_quota == 100 else f"{effective_quota * 1000} 100000"
                    cpu_max_file.write_text(f"{val_str}\n")
                    return {"ok": True, "message": f"throttled {unit} to {effective_quota}%{clamped_msg}",
                            "unit": unit, "quota": effective_quota, "requested_quota": quota}
                except Exception:
                    pass

    rc, out, err = run_dev_cgs(["set-quota", unit, str(effective_quota)])
    if rc != 0:
        detail = (err or out or f"rc={rc}").strip().splitlines()
        return {"ok": False,
                "message": detail[-1][:160] if detail else "set-quota failed"}
    return {"ok": True, "message": f"throttled {unit} to {effective_quota}%{clamped_msg}",
            "unit": unit, "quota": effective_quota, "requested_quota": quota}


def freeze_thaw_run(target: Optional[Dict[str, Any]],
                    verb: str) -> Dict[str, Any]:
    """Freeze/thaw a row's scope via direct cgroup.freeze or `dev cgs`. Returns {"ok", "message"}.

    Pre-state comes from the engine (`dev cgs` refuses no-op
    transitions itself); this layer only resolves the unit and
    surfaces the before->after line on success.
    """
    if verb not in ("freeze", "thaw"):
        return {"ok": False, "message": f"unknown action '{verb}'"}
    unit, refusal = resolve_scope_unit(target)
    if not unit:
        return {"ok": False, "message": refusal}

    # Direct cgroup.freeze for cgs-adopt-* or custom cgroups
    if unit.startswith(("cgs-adopt-", "cgs-agy-", "cgs-")):
        cg_dir = cgs_cgroup_dir(unit)
        if cg_dir:
            freeze_file = cg_dir / "cgroup.freeze"
            if freeze_file.exists():
                try:
                    cur_val = freeze_file.read_text().strip()
                    want_val = "1" if verb == "freeze" else "0"
                    if cur_val == want_val:
                        state_lbl = "already frozen" if want_val == "1" else "not frozen"
                        return {"ok": False, "message": f"'{unit}' is {state_lbl}"}
                    freeze_file.write_text(f"{want_val}\n")
                    new_state = "frozen" if want_val == "1" else "running"
                    old_state = "running" if want_val == "1" else "frozen"
                    return {
                        "ok": True,
                        "unit": unit,
                        "action": verb,
                        "before": old_state,
                        "after": new_state,
                        "message": f"{unit}: {old_state} -> {new_state}",
                    }
                except Exception:
                    pass

    rc, out, err = run_dev_cgs([verb, unit, "--json"])
    if rc != 0:
        detail = (err or out or f"rc={rc}").strip().splitlines()
        return {"ok": False,
                "message": detail[-1][:160] if detail else f"{verb} failed"}
    try:
        payload = json.loads((out or "").strip().splitlines()[-1])
        before, after = payload.get("before"), payload.get("after")
    except (IndexError, ValueError, AttributeError):
        before, after = None, None
    if before and after:
        return {"ok": True, "message": f"{unit}: {before} -> {after}",
                "unit": unit, "before": before, "after": after}
    return {"ok": True, "message": f"{verb}d {unit}", "unit": unit}
