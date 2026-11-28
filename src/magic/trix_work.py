#!/usr/bin/env python3
"""
trix_work.py — /work & followup integration helpers for trix (tree_navigator.py).

Keeps work-order oversight, followup privilege claims, and harness session/worktree
cross-linking cleanly isolated from tree_navigator.py while keeping trix's render
loop non-blocking.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional


def _norm_path(p: str) -> str:
    if not p:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(p))
    except Exception:
        return str(p)


def fetch_work_and_followup_snapshot(
    orders_dir: Optional[Path] = None,
    repo_dir: Optional[str] = None,
    max_done: int = 8,
) -> Dict[str, Any]:
    """Collect normalized /work oversight + followup privilege claims."""
    oversight: Dict[str, Any] = {}
    try:
        from work.runtime import collect_runtime_oversight  # type: ignore

        oversight = collect_runtime_oversight(orders_dir=orders_dir)
    except Exception:
        oversight = {}

    if not oversight:
        # Subprocess fallback when trix runs in a checkout whose work.runtime
        # predates collect_runtime_oversight.
        cmd = ["work"]
        if orders_dir is not None:
            cmd.extend(["--orders-dir", str(orders_dir)])
        if repo_dir:
            cmd.extend(["--repo-dir", str(repo_dir)])
        cmd.extend(["runtime", "--leases", "--json"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            if proc.returncode == 0 and proc.stdout.strip():
                oversight = json.loads(proc.stdout)
        except Exception:
            oversight = {}

    # Also load full order specs when available so Column 2/3 can show steps & objective
    specs_by_id: Dict[str, Dict[str, Any]] = {}
    try:
        from work.schema import load_work_orders  # type: ignore

        for spec in load_work_orders(orders_dir=orders_dir):
            specs_by_id[spec.id] = spec.to_dict()
    except Exception:
        specs_by_id = {}

    # Merge active_leases, awaiting_human, queued, and recent done into one ordered list
    seen_ids: set[str] = set()
    ordered_rows: List[Dict[str, Any]] = []

    def _push(entry: Dict[str, Any], bucket: str) -> None:
        oid = str(entry.get("id") or "")
        if not oid or oid in seen_ids:
            return
        seen_ids.add(oid)
        spec_d = specs_by_id.get(oid, {})
        rt = spec_d.get("runtime") if isinstance(spec_d.get("runtime"), dict) else {}
        merged = dict(spec_d)
        merged.update(entry)
        merged.setdefault("phase", spec_d.get("phase") or bucket)
        merged.setdefault("priority", spec_d.get("priority") or "normal")
        merged.setdefault("actor", spec_d.get("actor") or "user")
        merged.setdefault("harness", spec_d.get("harness") or "agy")
        merged.setdefault("hat", spec_d.get("hat") or "developer")
        merged.setdefault("workdir", entry.get("workdir") or rt.get("workdir") or "")
        merged.setdefault("spawn_session", entry.get("spawn_session") or spec_d.get("spawn_session") or "")
        prov = merged.get("provenance") if isinstance(merged.get("provenance"), dict) else {}
        meta = merged.get("metadata") if isinstance(merged.get("metadata"), dict) else {}
        merged["isolated"] = bool(
            merged.get("isolated")
            or prov.get("isolated_worktree")
            or meta.get("isolated")
        )
        merged["_bucket"] = bucket
        ordered_rows.append(merged)

    for row in oversight.get("active_leases") or []:
        _push(row, "active")
    for row in oversight.get("awaiting_human") or []:
        _push(row, "awaiting_human")
    for row in oversight.get("queued") or []:
        _push(row, "queued")

    # Include any remaining orders from load_work_orders (e.g. recent completed/failed)
    done_added = 0
    for oid, spec_d in specs_by_id.items():
        if oid in seen_ids:
            continue
        phase = str(spec_d.get("phase") or "")
        if phase in ("queued", "awaiting_human", "running", "claimed"):
            _push({"id": oid, **spec_d}, phase)
        elif done_added < max_done:
            _push({"id": oid, **spec_d}, "done")
            done_added += 1

    by_id: Dict[str, Dict[str, Any]] = {}
    by_workdir: Dict[str, Dict[str, Any]] = {}
    for r in ordered_rows:
        oid = str(r.get("id") or "")
        if oid:
            by_id[oid] = r
        wd = _norm_path(str(r.get("workdir") or ""))
        if wd and wd not in by_workdir:
            by_workdir[wd] = r

    followup_by_path: Dict[str, Dict[str, Any]] = {}
    try:
        from common import workspaces as ws  # type: ignore

        for claim in ws.list_followup_claims(prune=False) or []:
            cpath = _norm_path(str(claim.get("path") or ""))
            if cpath:
                followup_by_path[cpath] = claim
    except Exception:
        followup_by_path = {}

    summary = dict(oversight.get("summary") or {})
    if not summary and ordered_rows:
        summary = {
            "total": len(ordered_rows),
            "active_leases": sum(1 for r in ordered_rows if r.get("_bucket") == "active"),
            "stale_leases": sum(1 for r in ordered_rows if r.get("stale")),
            "queued": sum(1 for r in ordered_rows if r.get("phase") == "queued"),
            "awaiting_human": sum(1 for r in ordered_rows if r.get("phase") == "awaiting_human"),
        }

    return {
        "summary": summary,
        "orders": ordered_rows,
        "by_id": by_id,
        "by_workdir": by_workdir,
        "followup_by_path": followup_by_path,
    }


def build_work_order_col1_items(snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build Column 1 header + selectable work_order rows."""
    orders = snapshot.get("orders") or []
    summary = snapshot.get("summary") or {}
    if not orders:
        return []
    active = int(summary.get("active_leases", 0) or 0)
    stale = int(summary.get("stale_leases", 0) or 0)
    hdr_name = f"Work Orders ({active} active / {len(orders)} total"
    if stale:
        hdr_name += f", {stale} stale"
    hdr_name += ")"
    items: List[Dict[str, Any]] = [
        {
            "type": "work_order_hdr",
            "name": hdr_name,
            "count": len(orders),
            "active": active,
            "stale": stale,
        }
    ]
    for o in orders:
        items.append(
            {
                "type": "work_order",
                "id": o.get("id", ""),
                "name": o.get("title") or o.get("id", ""),
                "phase": o.get("phase", ""),
                "bucket": o.get("_bucket", ""),
                "priority": o.get("priority", "normal"),
                "actor": o.get("actor", "user"),
                "harness": o.get("harness", "agy"),
                "hat": o.get("hat", "developer"),
                "approved": bool(o.get("approved", False)),
                "stale": bool(o.get("stale", False)),
                "isolated": bool(o.get("isolated", False)),
                "workdir": o.get("workdir", ""),
                "spawn_session": o.get("spawn_session", ""),
                "scheduled_for": o.get("scheduled_for"),
                "data": o,
            }
        )
    return items


def annotate_worktree_with_work_and_followup(
    wt_item: Dict[str, Any],
    snapshot: Dict[str, Any],
) -> Dict[str, Any]:
    """Attach linked work_order and followup_claim metadata to a Parallel Streams worktree item."""
    wt_path = _norm_path(str(wt_item.get("path") or ""))
    by_workdir = snapshot.get("by_workdir") or {}
    by_id = snapshot.get("by_id") or {}
    followup_by_path = snapshot.get("followup_by_path") or {}

    linked_order = by_workdir.get(wt_path)
    if linked_order is None:
        slug = str(wt_item.get("slug") or "")
        for oid, order in by_id.items():
            if oid and oid in slug:
                linked_order = order
                break
    if linked_order is not None:
        wt_item["work_order"] = {
            "id": linked_order.get("id", ""),
            "phase": linked_order.get("phase", ""),
            "harness": linked_order.get("harness", ""),
            "actor": linked_order.get("actor", ""),
            "stale": bool(linked_order.get("stale", False)),
        }

    claim = followup_by_path.get(wt_path)
    if claim is not None:
        wt_item["followup_claim"] = {
            "privilege": claim.get("privilege", ""),
            "session": claim.get("session", ""),
            "state": claim.get("state", ""),
        }
    return wt_item


def build_work_order_col2_items(
    order_item: Dict[str, Any],
    followup_claim: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Build Column 2 detail + action rows for a selected work_order."""
    o = order_item.get("data") if isinstance(order_item.get("data"), dict) else order_item
    oid = str(o.get("id") or "")
    phase = str(o.get("phase") or "")
    workdir = str(o.get("workdir") or "")
    spawn_sess = str(o.get("spawn_session") or "")
    approved = bool(o.get("approved", False))
    stale = bool(o.get("stale", False))
    bucket = str(o.get("_bucket") or order_item.get("bucket") or "")

    items: List[Dict[str, Any]] = []
    if not approved or phase == "awaiting_human":
        items.append({
            "type": "wo_action",
            "action": "approve",
            "order_id": oid,
            "label": "✓ Approve Work Order [A]",
            "order": o,
        })
    if bucket == "active" or phase in ("running", "claimed"):
        items.append({
            "type": "wo_action",
            "action": "stop",
            "order_id": oid,
            "label": "⏹ Request Cooperative Stop [x]",
            "order": o,
        })
    if stale:
        items.append({
            "type": "wo_action",
            "action": "reclaim",
            "order_id": oid,
            "label": "♻ Reclaim Stale Lease [X]",
            "order": o,
        })
    if spawn_sess:
        items.append({
            "type": "wo_action",
            "action": "attach",
            "order_id": oid,
            "spawn_session": spawn_sess,
            "label": f"⌘ Attach Harness Session ({spawn_sess})",
            "order": o,
        })
    if workdir:
        items.append({
            "type": "wo_action",
            "action": "open_wt",
            "order_id": oid,
            "workdir": workdir,
            "label": "🌿 Open Worktree Terminal",
            "order": o,
        })
        items.append({
            "type": "wo_action",
            "action": "followup_ro",
            "order_id": oid,
            "workdir": workdir,
            "label": "🔒 Followup: Set Read-Only",
            "order": o,
        })
        items.append({
            "type": "wo_action",
            "action": "followup_rw",
            "order_id": oid,
            "workdir": workdir,
            "label": "🔓 Followup: Grant Read-Write (300s)",
            "order": o,
        })
        items.append({
            "type": "wo_action",
            "action": "followup_done",
            "order_id": oid,
            "workdir": workdir,
            "label": "✔ Followup: Done (Release Claim)",
            "order": o,
        })

    items.append({"type": "wo_info", "label": "Order ID", "val": oid, "order": o})
    items.append({"type": "wo_info", "label": "Phase", "val": f"{phase} ({'approved' if approved else 'unapproved'})", "order": o})
    items.append({"type": "wo_info", "label": "Actor / Harness", "val": f"{o.get('actor', '?')} / {o.get('harness', '?')} ({o.get('hat', 'developer')})", "order": o})
    if o.get("scheduled_for"):
        items.append({"type": "wo_info", "label": "Scheduled For", "val": str(o.get("scheduled_for")), "order": o})
    if o.get("worker_id") or o.get("pid"):
        alive_txt = "alive" if o.get("pid_alive") else ("dead" if o.get("pid") else "?")
        ttl = o.get("ttl_remaining_seconds")
        ttl_txt = f"{int(ttl)}s" if isinstance(ttl, (int, float)) else "-"
        items.append({"type": "wo_info", "label": "Lease", "val": f"worker={o.get('worker_id', '?')} ttl={ttl_txt} pid={o.get('pid', '?')}({alive_txt})", "order": o})
    if workdir:
        items.append({"type": "wo_info", "label": "Workdir", "val": workdir, "order": o})
    if followup_claim:
        items.append({
            "type": "wo_info",
            "label": "Followup Claim",
            "val": f"{followup_claim.get('privilege', '?')} ({followup_claim.get('session', '?')})",
            "order": o,
        })
    prov = o.get("provenance") if isinstance(o.get("provenance"), dict) else {}
    if prov:
        p_parts = [f"{k}={prov.get(k)}" for k in ("parent_comm", "tmux_socket", "harness_session_id") if prov.get(k)]
        if p_parts:
            items.append({"type": "wo_info", "label": "Provenance", "val": " ".join(p_parts), "order": o})
    for idx, step in enumerate(o.get("steps") or [], 1):
        if isinstance(step, dict):
            items.append({
                "type": "wo_info",
                "label": f"Step {idx}",
                "val": f"[{step.get('status', 'pending')}] {step.get('title', '')}",
                "order": o,
            })
    return items


def build_work_order_col3_lines(
    order_item: Dict[str, Any],
    followup_claim: Optional[Dict[str, Any]] = None,
    max_pane_lines: int = 24,
) -> List[str]:
    """Build Column 3 preview lines for a work_order (metadata + live tmux pane tail)."""
    o = order_item.get("data") if isinstance(order_item.get("data"), dict) else order_item
    oid = str(o.get("id") or "")
    lines: List[str] = [
        f"\x1b[1;36mWork Order {oid}\x1b[0m — \x1b[1m{o.get('title', '')}\x1b[0m",
        f"Phase: {o.get('phase', '?')} | Actor: {o.get('actor', '?')} | Harness: {o.get('harness', '?')}/{o.get('hat', 'developer')}",
    ]
    if o.get("workdir"):
        lines.append(f"Workdir: {o.get('workdir')}")
    if followup_claim:
        lines.append(f"Followup: {followup_claim.get('privilege', '?')} (session={followup_claim.get('session', '?')})")
    if o.get("objective"):
        lines.append("")
        lines.append("\x1b[1mObjective:\x1b[0m")
        for ln in str(o.get("objective")).splitlines()[:8]:
            lines.append(f"  {ln}")

    rt = o.get("runtime") if isinstance(o.get("runtime"), dict) else {}
    runtime_err = str(rt.get("error") or o.get("error") or "").strip()
    step_issues: List[tuple[str, str, str, str]] = []
    for s in o.get("steps") or []:
        if not isinstance(s, dict):
            continue
        st = str(s.get("status") or "").lower()
        out = str(s.get("output") or "").strip()
        if st in ("failed", "blocked", "error") or (out and st != "completed"):
            step_issues.append((str(s.get("id") or ""), str(s.get("title") or ""), st or "?", out))

    if runtime_err or step_issues:
        lines.append("")
        lines.append("\x1b[1;31mSteps / Errors:\x1b[0m")
        if runtime_err:
            for ln in runtime_err.splitlines()[:4]:
                lines.append(f"  runtime: {ln}")
        for sid, stitle, st, out in step_issues:
            label = f"{sid}: {stitle}" if sid and stitle else (sid or stitle or "step")
            lines.append(f"  [{st}] {label}")
            if out:
                for ln in out.splitlines()[:4]:
                    lines.append(f"    {ln}")

    spawn_sess = str(o.get("spawn_session") or "")
    if spawn_sess:
        lines.append("")
        lines.append(f"\x1b[1;33mLive Harness Session ({spawn_sess}):\x1b[0m")
        pane_lines: List[str] = []
        try:
            from work.aggregator import resolve_tmux_base_cmd  # type: ignore

            tmux_cmd = resolve_tmux_base_cmd(o)
            proc = subprocess.run(
                tmux_cmd + ["capture-pane", "-t", spawn_sess, "-p", "-S", f"-{max_pane_lines}"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode == 0 and proc.stdout:
                pane_lines = proc.stdout.splitlines()[-max_pane_lines:]
        except Exception:
            pane_lines = []
        if pane_lines:
            lines.extend(pane_lines)
        else:
            lines.append("  (tmux pane unavailable or session exited)")
    return lines


def approve_work_order(order_id: str, orders_dir: Optional[Path] = None) -> Dict[str, Any]:
    try:
        from work.cli import _approve_order  # type: ignore

        ok = _approve_order(order_id, orders_dir=orders_dir)
        return {"ok": bool(ok), "order_id": order_id}
    except Exception:
        cmd = ["work"]
        if orders_dir is not None:
            cmd.extend(["--orders-dir", str(orders_dir)])
        cmd.extend(["approve", order_id, "--json"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        return {"ok": proc.returncode == 0, "order_id": order_id, "output": proc.stdout.strip()}


def stop_work_order(order_id: str, orders_dir: Optional[Path] = None) -> Dict[str, Any]:
    try:
        from work.runtime import request_stop_work_order  # type: ignore

        return request_stop_work_order(order_id, orders_dir=orders_dir)
    except Exception:
        cmd = ["work"]
        if orders_dir is not None:
            cmd.extend(["--orders-dir", str(orders_dir)])
        cmd.extend(["stop", order_id, "--json"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        return {"ok": proc.returncode == 0, "order_id": order_id, "output": proc.stdout.strip()}


def reclaim_work_orders(orders_dir: Optional[Path] = None) -> Dict[str, Any]:
    try:
        from work.runtime import reclaim_stale_leases  # type: ignore

        res = reclaim_stale_leases(orders_dir=orders_dir)
        return {"ok": True, **res}
    except Exception:
        cmd = ["work"]
        if orders_dir is not None:
            cmd.extend(["--orders-dir", str(orders_dir)])
        cmd.extend(["reclaim", "--json"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        return {"ok": proc.returncode == 0, "output": proc.stdout.strip()}


def set_followup_privilege(action: str, path: str, session: Optional[str] = None) -> Dict[str, Any]:
    """Invoke followup read/write/done for a worktree path."""
    from agent import followup as agent_followup  # type: ignore

    if action == "read":
        return agent_followup.followup_read(session=session, path=path)
    if action == "write":
        return agent_followup.followup_write(session=session, path=path)
    if action == "done":
        return agent_followup.followup_done(session=session, path=path)
    raise ValueError(f"Unsupported followup action: {action}")
