#!/usr/bin/env python3
"""
fleet_pick.py — Shared TUI target-node picker for PiX OS CLIs.

One picker behind every "run it elsewhere" TUI action (notes solve,
tasks delegate/solve): Local first, Auto-pick second, then reachable
fleet nodes. Returns None for local, a node name for remote, and the
CANCELLED sentinel when the user backs out. Auto-pick reuses
`dev.pick_offload_node` (least-loaded ready node); discovery reuses
`remote.fleet_nodes`. No SSH here beyond what those helpers do.
"""

from __future__ import annotations

from typing import Any, List, Optional, Tuple

CANCELLED = "cancelled"

__all__ = ["CANCELLED", "pick_node"]


def _fleet_names() -> List[str]:
    """Reachable fleet node aliases, self excluded. Never raises."""
    try:
        from remote.remote import fleet_nodes
        nodes = fleet_nodes(include_offline=False) or []
    except Exception:
        return []
    names = []
    for h in nodes:
        if not isinstance(h, dict):
            continue
        name = str(h.get("hostname", "") or "").strip()
        if name:
            names.append(name)
    return sorted(set(names), key=str.lower)


def _auto_pick() -> Tuple[Optional[str], str]:
    """Least-loaded ready node via dev.pick_offload_node. Never raises."""
    try:
        from dev.dev import pick_offload_node
        return pick_offload_node()
    except Exception as e:
        return None, f"auto-pick unavailable: {e}"


def pick_node(ui: Any, title: str = "Run on") -> Optional[str]:
    """Pick a target node via a TUI ui (pick/note protocol).

    Rows: ["Local (this node)", "Auto-pick (least-loaded)", <nodes...>].
    Returns None (local), a node name, or CANCELLED.
    """
    nodes = _fleet_names()
    rows = ["Local (this node)"]
    if nodes:
        rows.append("Auto-pick (least-loaded)")
    rows.extend(nodes)
    idx = ui.pick(title, rows, "Enter selects, Esc cancels")
    if idx is None or idx < 0 or idx >= len(rows):
        return CANCELLED
    if idx == 0:
        return None
    if nodes and idx == 1:
        node, reason = _auto_pick()
        if not node:
            ui.note(f"Auto-pick found no ready node: {reason}")
            return CANCELLED
        ui.note(f"Auto-picked {node} ({reason})")
        return node
    return rows[idx]
