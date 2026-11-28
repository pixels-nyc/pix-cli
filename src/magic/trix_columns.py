#!/usr/bin/env python3
"""trix_columns.py — Pure col1/col2 transforms for trix.

Stable keys, anchors, view/filter/sort application, session-group
sorting. No TUI state, no curses: every helper takes plain args.
The TUI keeps thin wrappers for call-site compatibility.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

try:
    from magic import trix_views as _views_mod_default
except ImportError:  # pragma: no cover - direct-script fallback
    try:
        import trix_views as _views_mod_default  # type: ignore
    except ImportError:
        _views_mod_default = None  # type: ignore

COL1_HDR_TYPES = frozenset({
    "pins_hdr", "display_hdr", "net_hdr", "remote_externals_hdr",
    "external_runtimes_hdr", "worktree_hdr", "work_order_hdr", "trash_hdr",
    "restores_hdr", "diagnostics_hdr",
})

COL_SORT_CYCLE = ("", "asc", "desc")
COL2_SORT_CYCLE = ("", "oldest", "asc", "desc", "activity", "size", "attention")
COL2_SORT_LABELS = {
    "": "Newest",
    "newest": "Newest",
    "oldest": "Oldest",
    "asc": "A-Z",
    "desc": "Z-A",
    "activity": "Recent",
    "size": "Panes",
    "attention": "Attn",
}


def fuzzy_score(needle: str, haystack: str) -> Optional[int]:
    """fzf-style subsequence score (lower is better), None on no-match.

    Contiguous runs and word-boundary hits score better; case-insensitive.
    Shared by trix filters and spawn/auto/pixie pickers.
    """
    n = (needle or "").strip().lower()
    h = (haystack or "").lower()
    if not n:
        return 0
    idx = 0
    score = 0
    consec = 0
    for ch in n:
        pos = h.find(ch, idx)
        if pos < 0:
            return None
        gap = pos - idx
        boundary = pos == 0 or h[pos - 1] in " _-/.:"
        score += gap * 2 - (3 if boundary else 0) - min(consec, 4)
        consec = consec + 1 if gap == 0 else 0
        idx = pos + 1
    return score


def col1_key(it: Dict[str, Any]) -> str:
    """Stable identity for a col1 row across refreshes."""
    try:
        t = it.get("type", "")
        _np = it.get("net_parent", "")
        _nps = f"{_np}:" if _np else ""
        if t == "node":
            return f"node:{_nps}{it.get('id', '')}"
        if t == "net_group":
            return f"net_group:{it.get('overlay', it.get('name', ''))}"
        if t == "fleet_all":
            return "fleet_all"
        if t == "socket":
            return f"socket:{_nps}{it.get('node', '')}:{it.get('name', '')}"
        if t == "display_hdr":
            return f"display_hdr:{_nps}{it.get('node', '')}"
        if t == "display_head":
            return f"display_head:{_nps}{it.get('node', '')}:{it.get('head', 0)}"
        if t == "waypipe_session":
            return f"waypipe:{_nps}{it.get('node', '')}:{it.get('session_id', '')}"
        if t == "atop_surface":
            return f"atop:{_nps}{it.get('node', '')}:{it.get('surface', '')}"
        if t == "net_hdr":
            return f"net_hdr:{_nps}{it.get('node', '')}"
        if t == "net_flow":
            return (f"net_flow:{_nps}{it.get('node', '')}:{it.get('pid', 0)}:"
                    f"{it.get('peer', '')}")
        if t in ("net_waypipe", "net_vnc"):
            return f"{t}:{_nps}{it.get('node', '')}:{it.get('session_id', '')}"
        if t == "remote_externals_hdr":
            return f"rext_hdr:{_nps}{it.get('node', '')}"
        if t == "remote_external":
            return f"rext:{_nps}{it.get('node', '')}:{it.get('pid', 0)}"
        if t == "external_runtimes_hdr":
            return "ext_hdr"
        if t == "external_runtime":
            return f"ext:{it.get('pid', 0)}"
        if t == "ext_group":
            return f"ext_group:{it.get('group_id', '')}"
        if t == "worktree_hdr":
            return "wt_hdr"
        if t == "worktree":
            return f"wt:{it.get('path', '')}"
        if t == "trash_hdr":
            return "trash_hdr"
        if t == "trash_entry":
            return f"trash:{it.get('id', '')}"
        return f"{t}:{it.get('name', '')}:{it.get('node', '')}"
    except Exception:
        return ""


def col2_key(it: Dict[str, Any]) -> str:
    """Stable identity for a col2 row across refreshes."""
    try:
        t = it.get("type", "")
        if t == "swarm_group":
            return (f"swarm_group:{it.get('node', '')}:"
                    f"{it.get('coordinator_session', '')}")
        if t == "swarm_worker":
            return (f"swarm_worker:{it.get('node', '')}:"
                    f"{it.get('coordinator_session', '')}:"
                    f"{it.get('worker_name', '')}")
        if t == "session":
            return (f"session:{it.get('node', '')}:{it.get('socket', '')}:"
                    f"{it.get('session', '')}")
        if t == "window":
            return (f"window:{it.get('node', '')}:{it.get('socket', '')}:"
                    f"{it.get('session', '')}:{it.get('index', '')}")
        if t == "pane":
            return (f"pane:{it.get('node', '')}:{it.get('socket', '')}:"
                    f"{it.get('session', '')}:{it.get('pane_id', '')}")
        if t in ("display_window",):
            return (f"display_window:{it.get('node', '')}:"
                    f"{it.get('head', '')}:{it.get('window_id', '')}")
        if t in ("disp_info", "disp_action", "net_info", "net_action",
                 "ext_info", "ext_action", "wt_info", "wt_action",
                 "node_info", "node_action"):
            leaf = it.get("target") or {}
            base = col1_key(leaf)
            if not base or base.strip(":") == "":
                base = (f"{it.get('node', it.get('node_id', ''))}:"
                        f"{it.get('socket', '')}:"
                        f"{it.get('session', it.get('name', ''))}")
            return (f"{t}:{it.get('action', it.get('label', ''))}:"
                    f"{base}")
        if t in ("net_flow", "net_waypipe", "net_vnc"):
            return col1_key(it)
        return (f"{t}:{it.get('node', '')}:{it.get('session', '')}:"
                f"{it.get('name', '')}")
    except Exception:
        return ""


def views_mod():
    """The trix_views module (or None when unavailable)."""
    return _views_mod_default


DEFAULT_COL_FRAC = [0.25, 0.38]
COL_LAYOUT_PATH = "~/.config/pixos/trix/layout.json"


def clamp_col_frac(frac) -> list:
    """Clamp [f0, f1] into range; keep col3 >= ~15%."""
    try:
        f0 = min(0.6, max(0.1, float(frac[0])))
        f1 = min(0.7, max(0.15, float(frac[1])))
    except Exception:
        return list(DEFAULT_COL_FRAC)
    if f0 + f1 >= 0.85:
        f1 = 0.85 - f0
    return [f0, f1]


def load_col_frac(path=None):
    """Read persisted [f0, f1] or the default (never raises)."""
    import json as _json
    import os as _os
    try:
        p = _os.path.expanduser(
            path or COL_LAYOUT_PATH)
        with open(p, encoding="utf-8") as fh:
            data = _json.load(fh)
        frac = data.get("col_frac")
        if isinstance(frac, list) and len(frac) == 2 and \
                all(isinstance(f, (int, float)) for f in frac):
            f0 = min(0.6, max(0.1, float(frac[0])))
            f1 = min(0.7, max(0.15, float(frac[1])))
            if f0 + f1 < 0.85:
                return [f0, f1]
    except Exception:
        pass
    return list(DEFAULT_COL_FRAC)


def save_col_frac(frac, path=None) -> bool:
    """Persist [f0, f1]; True on success (never raises)."""
    import json as _json
    import os as _os
    try:
        p = _os.path.expanduser(
            path or COL_LAYOUT_PATH)
        _os.makedirs(_os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            _json.dump({"col_frac": list(frac)}, fh, indent=2)
        _os.replace(tmp, p)
        return True
    except Exception:
        return False


def divider_xs(col1_w: int, col2_w: int):
    """Screen x of the two dividers (1-based), or (-1, -1)."""
    try:
        c1, c2 = int(col1_w), int(col2_w)
        if c1 <= 0 or c2 <= 0:
            return (-1, -1)
        return (c1 + 1, c1 + 1 + c2 + 1)
    except Exception:
        return (-1, -1)


def resize_frac_to_x(frac, layout: dict, which: int, x: int) -> list:
    """Move divider `which` to screen column x (clamped)."""
    try:
        draw_w = max(40, int((layout or {}).get("draw_w", 120)))
        f = list(frac or DEFAULT_COL_FRAC)
        if which == 0:
            c1 = min(draw_w - 40, max(12, x - 1))
            f[0] = c1 / draw_w
        else:
            c1 = max(12, int(draw_w * f[0]))
            c2 = min(draw_w - c1 - 20, max(16, x - 1 - c1 - 1))
            f[1] = c2 / draw_w
        return clamp_col_frac(f)
    except Exception:
        return list(frac or DEFAULT_COL_FRAC)


def cycle_sort_value(cur: str) -> str:
    """Next sort in "", "asc", "desc" cycle."""
    if cur in COL_SORT_CYCLE:
        return COL_SORT_CYCLE[
            (COL_SORT_CYCLE.index(cur) + 1) % 3]
    return "asc"


def cycle_col2_sort_value(cur: str) -> str:
    """Next sort in Col 2 explorer cycle."""
    if cur in COL2_SORT_CYCLE:
        return COL2_SORT_CYCLE[
            (COL2_SORT_CYCLE.index(cur) + 1) % len(COL2_SORT_CYCLE)]
    return COL2_SORT_CYCLE[1]


def col2_sort_label(mode: str) -> str:
    """Human-readable pill label for a Col 2 sort modality."""
    return COL2_SORT_LABELS.get(mode or "", "Newest")


def apply_col1_view(items: List[Dict[str, Any]],
                    view: Optional[Dict[str, Any]],
                    refine: str = "",
                    pins: Optional[set] = None,
                    mod=None) -> List[Dict[str, Any]]:
    """Filter col1 leaves by active view + refine; headers survive."""
    if mod is None:
        mod = _views_mod_default
    if mod is None or (view is None and not refine):
        return items
    if view is not None and not (view.get("rules") or []) \
            and not refine:
        return items
    out = []
    for it in items:
        if it.get("type") in COL1_HDR_TYPES:
            out.append(it)
            continue
        if it.get("type") == "node":
            out.append(it)
            continue
        try:
            probe = dict(it)
            probe["_key"] = col1_key(it)
            if mod.match_scope((view or {}).get("rules") or [],
                               probe, pins):
                if refine and refine.lower() not in \
                        mod.row_text(probe).lower():
                    continue
                out.append(it)
        except Exception:
            out.append(it)
    return out


def apply_col1_filter(items: List[Dict[str, Any]],
                      col1_filter: str = "",
                      mod=None) -> List[Dict[str, Any]]:
    """Filter col1 leaves by the per-column filter text."""
    needle = (col1_filter or "").strip().lower()
    if not needle:
        return items
    if mod is None:
        mod = _views_mod_default
    scored = []
    for it in items:
        if it.get("type") in COL1_HDR_TYPES:
            scored.append((None, it))
            continue
        if it.get("type") == "node":
            scored.append((None, it))
            continue
        try:
            blob = mod.row_text(it) if mod else str(it.get("name", ""))
            s = fuzzy_score(needle, blob)
            if s is not None:
                scored.append((s, it))
        except Exception:
            scored.append((None, it))
    # Headers/nodes keep position; leaves rank by fuzzy score.
    head = [it for s, it in scored if s is None]
    tail = [it for s, it in sorted(
        ((s, it) for s, it in scored if s is not None),
        key=lambda p: p[0])]
    return head + tail


def apply_col2_refine(items: List[Dict[str, Any]],
                      refine: str = "",
                      mod=None) -> List[Dict[str, Any]]:
    """Filter col2 leaves by refine text only (views are col1)."""
    if mod is None:
        mod = _views_mod_default
    if mod is None or not refine:
        return items
    needle = refine.strip().lower()
    out = []
    for it in items:
        t = it.get("type", "")
        if t in ("swarm_group",):
            out.append(it)
            continue
        if t.endswith("_hdr") or t.endswith("_info") \
                or t.endswith("_action"):
            out.append(it)
            continue
        try:
            if needle in mod.row_text(it).lower():
                out.append(it)
        except Exception:
            out.append(it)
    return out


def col_sort_leaf_key(it: Dict[str, Any]) -> str:
    t = it.get("type", "")
    if t in ("socket", "node"):
        return (str(it.get("name", "") or it.get("id", "") or
                    it.get("slug", "") or it.get("label", ""))
                .lower())
    if t in ("session", "window", "pane", "swarm_worker"):
        return (str(it.get("session", "") or it.get("name", "") or
                    it.get("display_command", "") or
                    it.get("command", "") or
                    it.get("pane_id", "")).lower())
    if t == "swarm_group":
        return (str(it.get("coordinator_session", "") or
                    it.get("session", "") or
                    it.get("name", "")).lower())
    return (str(it.get("name", "") or it.get("slug", "") or
                it.get("label", "")).lower())


def _session_group_attention_score(g: List[Dict[str, Any]]) -> int:
    """Priority score for 'attention' sort: dead/error/waiting > attached > active > idle."""
    top = g[0]
    run_meta = top.get("run_meta") or {}
    state = str(run_meta.get("state") or "").lower()
    if top.get("is_dead") or state in ("error", "failed", "crashed", "waiting", "blocked"):
        return 4
    if top.get("attached"):
        return 3
    panes = top.get("panes") or [r for r in g[1:] if r.get("type") == "pane"]
    for p in panes:
        cmd = str(p.get("command") or p.get("cmd") or "").lower()
        if cmd and cmd not in ("bash", "zsh", "sh", "fish", "tmux"):
            return 2
    return 1


def sort_session_groups(rows: List[Dict[str, Any]],
                        rev: bool = False,
                        mode: str = "") -> List[Dict[str, Any]]:
    """Sort col2 session groups by the requested modality, keeping children.

    Modalities: "" / "newest", "oldest", "asc", "desc", "activity",
    "size", "attention". Orphan action rows (no session) pin at the end.
    """
    eff_mode = mode or ("desc" if rev else "")
    groups: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []

    def push():
        if cur:
            groups.append(cur.copy())
            cur.clear()

    for it in rows:
        if it.get("type") in ("session", "swarm_group"):
            push()
            cur.append(it)
        elif cur and it.get("type") in ("window", "pane",
                                        "rescue_action",
                                        "swarm_worker"):
            cur.append(it)
        elif cur and it.get("type") == "node_action" and \
                it.get("session"):
            cur.append(it)
        else:
            push()
            groups.append([it])
    push()
    head = [g for g in groups
            if g and g[0].get("type") not in ("session", "swarm_group")]
    body = [g for g in groups
            if g and g[0].get("type") in ("session", "swarm_group")]
    if eff_mode in ("", "newest"):
        body.sort(key=lambda g: -int(g[0].get("created") or 0))
    elif eff_mode == "oldest":
        body.sort(key=lambda g: int(g[0].get("created") or 0))
    elif eff_mode in ("asc", "desc"):
        body.sort(key=lambda g: col_sort_leaf_key(g[0]),
                  reverse=(eff_mode == "desc"))
    elif eff_mode == "activity":
        body.sort(key=lambda g: (
            -(int(g[0].get("activity") or 0)
              or int((g[0].get("run_meta") or {}).get("updated_at") or 0)
              or int(g[0].get("created") or 0)),
            0 if g[0].get("attached") else 1,
        ))
    elif eff_mode == "size":
        body.sort(key=lambda g: (
            -(int(g[0].get("panes_count") or 0)
              or len(g[0].get("panes") or ())
              or sum(1 for r in g[1:] if r.get("type") == "pane")),
            -int(g[0].get("windows_count") or 0),
        ))
    elif eff_mode == "attention":
        body.sort(key=lambda g: (
            -_session_group_attention_score(g),
            -int(g[0].get("created") or 0),
        ))
    out: List[Dict[str, Any]] = []
    for g in body:
        out.append(g[0])
        kids = [r for r in g[1:] if r.get("type") == "pane"]
        tail = [r for r in g[1:] if r.get("type") != "pane"]
        if eff_mode in ("asc", "desc"):
            kids.sort(key=col_sort_leaf_key, reverse=(eff_mode == "desc"))
        out.extend(kids)
        out.extend(tail)
    for g in head:
        out.extend(g)
    return out


def apply_col_sort(col: int, items: List[Dict[str, Any]],
                   direction: str = "",
                   group_hdr_type: str = "") -> List[Dict[str, Any]]:
    """Sort leaf rows within each header-delimited group.

    Header rows (and col2 info/action/rescue rows) keep position;
    only plain leaf rows reorder. Col2 re-sorts session groups
    (children travel); col1 sorts row-wise.
    """
    if col == 0:
        if direction not in ("asc", "desc"):
            return items
    elif direction not in COL2_SORT_CYCLE and direction != "newest":
        return items
    elif not direction:
        return items
    rev = direction == "desc"

    def is_hdr(it: Dict[str, Any]) -> bool:
        t = it.get("type", "")
        if col == 0:
            return t in COL1_HDR_TYPES or t == "node"
        if t.endswith("_hdr") or t.endswith("_info"):
            return True
        if t == "rescue_action":
            return not bool(it.get("session"))
        if t.endswith("_action"):
            return not bool(it.get("session"))
        return False

    if group_hdr_type and \
            any(i.get("type") == group_hdr_type for i in items):
        out: List[Dict[str, Any]] = []
        chunk: List[Dict[str, Any]] = []

        def flush():
            if chunk:
                out.extend(sort_session_groups(chunk, rev, mode=direction))
                chunk.clear()

        for it in items:
            if it.get("type") == group_hdr_type:
                flush()
                out.append(it)
            elif is_hdr(it):
                if chunk:
                    flush()
                out.append(it)
            else:
                chunk.append(it)
        flush()
        return out
    out = []
    run: List[Dict[str, Any]] = []

    def flush2():
        if run:
            if col == 1:
                out.extend(sort_session_groups(run, rev, mode=direction))
            else:
                out.extend(sorted(run, key=col_sort_leaf_key,
                                  reverse=rev))
            run.clear()

    for it in items:
        if is_hdr(it):
            flush2()
            out.append(it)
        else:
            run.append(it)
    flush2()
    return out


def format_origin_badge(origin: str) -> str:
    """D3 origin badge: `💻 <origin>` (plain, no ANSI)."""
    return f"\U0001F4BB {(origin or 'local:main').strip() or 'local:main'}"


def format_destination_badge(destination: str) -> str:
    """D3 destination badge: `🚀 <destination>` (plain, no ANSI)."""
    return f"\U0001F680 {(destination or 'local').strip() or 'local'}"


def format_od_pair(origin: str, destination: str) -> str:
    """D3 solve pairing: `💻 <origin> → 🚀 <destination>` (plain)."""
    return (f"{format_origin_badge(origin)} \u2192 "
            f"{format_destination_badge(destination)}")


def destination_rollups(tasks: List[Dict[str, Any]]) -> Dict[str, int]:
    """Count non-completed tasks per destination node (D3 node rollups).

    Pure: tasks are plain dicts with optional `destination`/`status`.
    Never raises.
    """
    out: Dict[str, int] = {}
    try:
        for t in tasks or []:
            try:
                if (t or {}).get("status") == "completed":
                    continue
                dest = str((t or {}).get("destination") or "local").strip() \
                    or "local"
                out[dest] = out.get(dest, 0) + 1
            except Exception:
                continue
    except Exception:
        pass
    return out


def attach_destination_rollups(
        node_items: List[Dict[str, Any]],
        tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Stamp `dest_routed` counts onto `type == "node"` items (D3).

    Mutates the node dicts in place and returns them. Never raises.
    """
    try:
        rolls = destination_rollups(tasks)
        for it in node_items or []:
            try:
                if (it or {}).get("type") == "node":
                    nid = str(it.get("id", ""))
                    it["dest_routed"] = rolls.get(nid, 0)
            except Exception:
                continue
    except Exception:
        pass
    return node_items


def swarm_group_rows(coordinator_session: str,
                      workers: List[Dict[str, Any]],
                      node: str = "local",
                      socket: str = "tasks",
                      tasks_by_id: Optional[Dict[Any, Dict[str, Any]]] = None
                      ) -> List[Dict[str, Any]]:
    """D5 coordinator group rows for simultaneous-solve swarm workers.

    One ``swarm_group`` header row (the ``task-<id>-coordinator``
    session) plus one ``swarm_worker`` child row per worker dict, each
    mirroring a ``wt/task-<id>-<name>`` worktree with its hat, subtask,
    and origin/destination badges. Pure: never raises.
    """
    out: List[Dict[str, Any]] = []
    try:
        coord = str(coordinator_session or "")
        wlist = [w for w in (workers or []) if isinstance(w, dict)]
        if not coord or not wlist:
            return out
        mtask = None
        try:
            import re as _re
            m = _re.match(r"^task-(\d+)-coordinator", coord)
            mtask = int(m.group(1)) if m else None
        except Exception:
            mtask = None
        od = ""
        hat_default = "developer"
        try:
            t = None
            if mtask is not None and tasks_by_id:
                t = tasks_by_id.get(mtask) or \
                    tasks_by_id.get(str(mtask))
            if isinstance(t, dict):
                od = format_od_pair(t.get("origin") or "local:main",
                                    t.get("destination") or "local")
                hat_default = str(t.get("hat") or hat_default)
        except Exception:
            pass
        out.append({
            "type": "swarm_group",
            "name": coord,
            "session": coord,
            "coordinator_session": coord,
            "task_id": mtask,
            "node": node,
            "socket": socket,
            "worker_count": len(wlist),
            "od_pair": od,
        })
        for w in wlist:
            try:
                wname = str(w.get("name", "worker"))
                hat = str(w.get("hat") or hat_default)
                sid = w.get("subtask_id")
                title = str(w.get("title") or wname)
                wt_path = str(w.get("path") or
                              f"wt/task-{mtask}-{wname}")
                sub = (f"subtask-{sid}"
                       if sid not in (None, "") else wname)
                wod = od
                if not wod:
                    wod = format_od_pair(
                        str(w.get("origin") or "local:main"),
                        str(w.get("destination") or "local"))
                out.append({
                    "type": "swarm_worker",
                    "name": f"task-{mtask}-{wname}"
                            if mtask is not None else wname,
                    "session": f"task-{mtask}-{wname}"
                               if mtask is not None else wname,
                    "worker_name": wname,
                    "coordinator_session": coord,
                    "task_id": mtask,
                    "subtask_id": sid,
                    "subtask": sub,
                    "title": title,
                    "hat": hat,
                    "branch": str(w.get("branch") or
                                  (f"task-{mtask}-{wname}"
                                   if mtask is not None else wname)),
                    "path": wt_path,
                    "status": str(w.get("status", "")),
                    "role": str(w.get("role", "worker")),
                    "node": node,
                    "socket": socket,
                    "od_pair": wod,
                })
            except Exception:
                continue
    except Exception:
        return out
    return out


def group_swarm_sessions(
        items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """D5 post-pass: fold coordinator+worker sessions into group rows.

    A ``type == "session"`` row named ``task-<id>-coordinator`` opens a
    group; immediately following sibling session rows named
    ``task-<id>-<worker>`` (same node/socket, excluding the
    staging/arbiter helpers) become ``swarm_worker`` rows under one
    ``swarm_group`` header. All other rows pass through untouched.
    Workers with no live coordinator row are unchanged.
    Pure: never raises.
    """
    CHILD = ("window", "pane", "rescue_action", "node_action")
    try:
        import re as _re
        rows = list(items or [])

        def take_block(k: int) -> tuple:
            blk = [rows[k]]
            k += 1
            sess = blk[0].get("session")
            while k < len(rows) and isinstance(rows[k], dict) \
                    and rows[k].get("type") in CHILD \
                    and rows[k].get("session") == sess:
                blk.append(rows[k])
                k += 1
            return blk, k

        out: List[Dict[str, Any]] = []
        i = 0
        while i < len(rows):
            it = rows[i]
            m = None
            if isinstance(it, dict) and it.get("type") == "session":
                m = _re.match(r"^task-(\d+)-coordinator$",
                              str(it.get("session") or ""))
            if not m:
                out.append(it)
                i += 1
                continue
            tid = m.group(1)
            node, sock = it.get("node", ""), it.get("socket", "")
            coord_block, i = take_block(i)
            workers: List[List[Dict[str, Any]]] = []
            while i < len(rows) and isinstance(rows[i], dict) \
                    and rows[i].get("type") == "session":
                wm = _re.match(r"^task-(\d+)-(.+)$",
                               str(rows[i].get("session") or ""))
                wname = wm.group(2) if wm else ""
                if not wm or wm.group(1) != tid \
                        or rows[i].get("node", "") != node \
                        or rows[i].get("socket", "") != sock \
                        or wname in ("staging", "arbiter") \
                        or wname.startswith("coordinator"):
                    break
                blk, i = take_block(i)
                workers.append(blk)
            if not workers:
                out.extend(coord_block)
                continue
            _rm = coord_block[0].get("run_meta") or {}
            _o = _rm.get("origin") or coord_block[0].get("origin") or ""
            _d = _rm.get("destination") or coord_block[0].get(
                "destination") or ""
            od = ""
            if _o or _d:
                od = format_od_pair(_o or "local:main", _d or "local")
            out.append({
                "type": "swarm_group",
                "name": coord_block[0].get("session"),
                "session": coord_block[0].get("session"),
                "coordinator_session": coord_block[0].get("session"),
                "task_id": int(tid), "node": node, "socket": sock,
                "worker_count": len(workers), "od_pair": od,
                "attached": coord_block[0].get("attached"),
                "is_dead": coord_block[0].get("is_dead"),
            })
            for blk in workers:
                srow = blk[0]
                wn = str(srow.get("session") or "")
                prefix = "task-%s-" % tid
                suffix = wn[len(prefix):] if wn.startswith(prefix) \
                    else wn
                _wrm = srow.get("run_meta") or {}
                _wo = _wrm.get("origin") or srow.get("origin") or ""
                _wd = _wrm.get("destination") or srow.get(
                    "destination") or ""
                wod = od
                if not wod and (_wo or _wd):
                    wod = format_od_pair(_wo or "local:main",
                                         _wd or "local")
                what = _wrm.get("hat") if isinstance(_wrm, dict) else ""
                out.append({
                    "type": "swarm_worker",
                    "name": wn, "session": wn,
                    "worker_name": suffix,
                    "coordinator_session": coord_block[0].get("session"),
                    "task_id": int(tid), "subtask_id": None,
                    "subtask": suffix,
                    "title": str(srow.get("name") or wn),
                    "hat": str(what or srow.get("hat") or "developer"),
                    "branch": wn, "path": "wt/%s" % wn, "status": "",
                    "role": "worker", "node": node, "socket": sock,
                    "od_pair": wod, "attached": srow.get("attached"),
                    "is_dead": srow.get("is_dead"),
                    "panes": srow.get("panes", []),
                    "pane_id": srow.get("pane_id", ""),
                    "panes_count": srow.get("panes_count", 0),
                })
                out.extend(blk[1:])
            out.extend(coord_block[1:])
        return out
    except Exception:
        return items


def solve_od_pair(session_name: str,
                  tasks_by_id: Dict[Any, Dict[str, Any]]) -> str:
    """D3 session pairing from a `task-<id>[-subtask-<sid>]` name.

    Returns "" when the name carries no task id or the task is unknown.
    Never raises.
    """
    try:
        import re as _re
        m = _re.match(r"^task-(\d+)", str(session_name or ""))
        if not m:
            return ""
        t = (tasks_by_id or {}).get(int(m.group(1)))
        if not t:
            t = (tasks_by_id or {}).get(m.group(1))
        if not isinstance(t, dict):
            return ""
        return format_od_pair(t.get("origin") or "local:main",
                              t.get("destination") or "local")
    except Exception:
        return ""


def repin_index(fresh: List[Dict[str, Any]], key: str,
                fallback: int, key_fn) -> int:
    """Index of `key` in `fresh`, else `fallback` clamped."""
    if not fresh:
        return 0
    if key:
        try:
            for i, it in enumerate(fresh):
                if key_fn(it) == key:
                    return i
        except Exception:
            pass
    return min(max(0, fallback), len(fresh) - 1)


try:
    from agent.tui_core import (
        SHARED_KEYBINDINGS as _TUI_CORE_KEYBINDINGS,
        HarnessSessionView as _HarnessSessionView,
        group_paired_sessions as _tui_core_group_paired_sessions,
        render_radar_card as _tui_core_render_radar_card,
        resolve_key_action as _tui_core_resolve_key_action,
    )
except ImportError:  # pragma: no cover - standalone fallback
    _TUI_CORE_KEYBINDINGS = ()
    _HarnessSessionView = None  # type: ignore
    _tui_core_group_paired_sessions = None  # type: ignore
    _tui_core_render_radar_card = None  # type: ignore
    _tui_core_resolve_key_action = None  # type: ignore


def session_row_to_view(row: Dict[str, Any]) -> Any:
    """Convert a trix col2 session/worker row into a HarnessSessionView."""
    if _HarnessSessionView is None:
        return None
    return _HarnessSessionView.from_dict(row or {})


def format_session_radar_card(
    row: Dict[str, Any],
    width: int = 60,
    *,
    ansi: bool = False,
) -> List[str]:
    """Render a Column 3 Radar Card for a trix session/worker row."""
    if _tui_core_render_radar_card is None:
        return []
    return _tui_core_render_radar_card(row or {}, width=width, ansi=ansi)


def trix_shared_keybindings():
    """Return the shared conflict-free keybinding tuple from tui_core."""
    return _TUI_CORE_KEYBINDINGS


def resolve_trix_shared_key(ch: Any) -> Optional[str]:
    """Resolve a shared tui_core keybinding action if bound."""
    if _tui_core_resolve_key_action is None:
        return None
    return _tui_core_resolve_key_action(ch)


def group_paired_harness_sessions(
    rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Group agy overseer sessions with their paired/adopted muse workers."""
    if _tui_core_group_paired_sessions is None:
        return list(rows or [])
    return _tui_core_group_paired_sessions(rows or [])

