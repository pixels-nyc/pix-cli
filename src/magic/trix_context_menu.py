"""trix_context_menu — Right-click context menu for trix Tri-View Col 1 / Col 2 rows.

Provides item-type-aware menu building, lazy state management on TreeNavigator,
keyboard/mouse interaction, and an ANSI-safe rounded-box overlay renderer.
All coordinates are 1-based terminal cells matching ``tree_navigator.py``.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from magic.termcells import (
    _csi_end,
    get_visible_width,
    strip_osc,
    truncate_ansi,
)

_STATE_ATTR = "_context_menu"

_KEYS_UP = frozenset(("k", "\x1b[A", "\x1bOA", "Up", "UP", "KEY_UP"))
_KEYS_DOWN = frozenset(("j", "\x1b[B", "\x1bOB", "Down", "DOWN", "KEY_DOWN"))
_KEYS_ENTER = frozenset(("\r", "\n", "Enter", "ENTER", "KEY_ENTER", " ", "Space"))
_KEYS_ESC = frozenset(("\x1b", "Esc", "ESC", "Escape", "\x03", "q"))

_RESTORABLE_TYPES = frozenset((
    "restore_item",
    "restorable",
    "crashed",
    "dead_agent",
    "hibernated_session",
    "trash_entry",
))

_HEADER_TYPES = frozenset((
    "socket",
    "node",
    "socket_hdr",
    "sock_group_hdr",
    "net_group",
    "display_head",
    "opens_hdr",
    "restores_hdr",
    "diagnostics_hdr",
    "worktree_hdr",
    "trash_hdr",
    "pins_hdr",
    "fleet_all",
    "external_runtimes_hdr",
    "ext_group",
    "display_hdr",
    "net_hdr",
    "remote_externals_hdr",
    "swarm_group",
))


def _copy_to_clipboard(nav: Any, text: str, label: str = "ID") -> None:
    """Copy ``text`` to clipboard using tree_navigator's helper when available."""
    ok = False
    try:
        from magic.tree_navigator import copy_text_to_clipboard
        ok = bool(copy_text_to_clipboard(text))
    except Exception:
        ok = False
    if hasattr(nav, "set_status"):
        if ok:
            nav.set_status(f"✔ Copied {label}: {text}")
        else:
            nav.set_status(f"Copied {label}: {text}")


def _mark_dirty(nav: Any) -> None:
    if hasattr(nav, "mark_dirty"):
        try:
            nav.mark_dirty()
        except Exception:
            pass


def _is_crashed_item(item: Dict[str, Any]) -> bool:
    itype = str(item.get("type") or "").lower()
    if itype in _RESTORABLE_TYPES:
        return True
    if item.get("crashed") or item.get("restorable") or item.get("dead"):
        return True
    for field in ("name", "session", "display_name", "status"):
        val = str(item.get(field) or "").lower()
        if "[crashed]" in val or val == "crashed":
            return True
    return False


def _is_header_or_node_item(col: int, item: Dict[str, Any]) -> bool:
    itype = str(item.get("type") or "").lower()
    if itype in _HEADER_TYPES:
        return True
    if itype.endswith("_hdr") or itype.endswith("_group"):
        return True
    if col == 0 and itype not in ("pane", "session", "window", "agent", "worktree"):
        return True
    return False


def _extract_target_id(item: Dict[str, Any]) -> str:
    for key in ("pane_id", "session_id", "id", "session", "socket", "node", "path", "name", "overlay", "label"):
        val = item.get(key)
        if val:
            return str(val)
    return ""


def _has_crashed_sessions(nav: Any, item: Dict[str, Any]) -> bool:
    if int(item.get("crashed_count") or 0) > 0 or int(item.get("restorable_count") or 0) > 0:
        return True
    if str(item.get("type") or "").lower() == "restores_hdr":
        return True
    node_id = str(item.get("node") or item.get("id") or "local")
    if hasattr(nav, "_get_restorable_sessions_cached"):
        try:
            cached = nav._get_restorable_sessions_cached(node_id)
            if cached:
                return True
        except Exception:
            pass
    if hasattr(nav, "_get_col2_items"):
        try:
            for c2 in nav._get_col2_items() or []:
                if isinstance(c2, dict) and _is_crashed_item(c2):
                    return True
        except Exception:
            pass
    return False


def _entry(
    entry_id: str,
    label: str,
    key_hint: str,
    run: Callable[[Any, Dict[str, Any]], None],
    *,
    danger: bool = False,
) -> Dict[str, Any]:
    return {
        "id": entry_id,
        "label": label,
        "key_hint": key_hint,
        "danger": danger,
        "run": run,
    }


def _run_attach(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_attach"):
        nav.action_attach(item)


def _run_zoom(nav: Any, item: Dict[str, Any]) -> None:
    cur = bool(getattr(nav, "fullscreen_preview", False))
    nav.fullscreen_preview = not cur
    if nav.fullscreen_preview:
        nav.active_col = 2
        if hasattr(nav, "set_status"):
            nav.set_status("Fullscreen Pane View (Double-click, 'z', or 'Esc' to restore Tri-View)")
    elif hasattr(nav, "set_status"):
        nav.set_status("Restored Tri-View")
    _mark_dirty(nav)


def _run_rename(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_start_rename"):
        nav.action_start_rename(item)


def _run_freeze_thaw(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_cgs_freeze_thaw"):
        nav.action_cgs_freeze_thaw(item)


def _run_throttle(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_cgs_throttle"):
        nav.action_cgs_throttle(item)


def _run_copy_id(nav: Any, item: Dict[str, Any]) -> None:
    tid = _extract_target_id(item) or "?"
    _copy_to_clipboard(nav, tid, "Target")


def _run_toggle_select(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_toggle_select"):
        nav.action_toggle_select()


def _run_cut_move(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_cut_targets"):
        nav.action_cut_targets()
    elif hasattr(nav, "action_open_move_picker"):
        nav.action_open_move_picker()


def _run_kill(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_kill_target"):
        try:
            nav.action_kill_target(confirm=True)
        except TypeError:
            nav.action_kill_target()


def _run_restore(nav: Any, item: Dict[str, Any]) -> None:
    itype = str(item.get("type") or "").lower()
    if itype == "hibernated_session" and hasattr(nav, "action_resume_hibernated_session"):
        try:
            nav.action_resume_hibernated_session(item, async_spawn=True)
        except TypeError:
            nav.action_resume_hibernated_session(item)
    elif itype == "trash_entry" and hasattr(nav, "action_restore_trash"):
        nav.action_restore_trash(item.get("data") or item)
    elif hasattr(nav, "action_restore_dead_agent") and itype in ("restore_item", "dead_agent", "restorable", "crashed"):
        nav.action_restore_dead_agent(item, headful_kitty=False)
    elif hasattr(nav, "action_mux_restore"):
        nav.action_mux_restore(item)


def _run_inspect(nav: Any, item: Dict[str, Any]) -> None:
    itype = str(item.get("type") or "").lower()
    if itype in ("restore_item", "crashed", "restorable", "dead_agent") and hasattr(nav, "action_open_resurrect_modal"):
        nav.action_open_resurrect_modal(item)
    elif hasattr(nav, "action_open_triage_hub"):
        nav.action_open_triage_hub(item)
    elif hasattr(nav, "action_open_resurrect_modal"):
        nav.action_open_resurrect_modal(item)


def _run_copy_session_id(nav: Any, item: Dict[str, Any]) -> None:
    sid = str(item.get("session_id") or item.get("session") or item.get("id") or item.get("name") or "?")
    _copy_to_clipboard(nav, sid, "Session ID")


def _run_purge(nav: Any, item: Dict[str, Any]) -> None:
    itype = str(item.get("type") or "").lower()
    if itype == "trash_entry" and hasattr(nav, "action_purge_trash"):
        nav.action_purge_trash(item.get("data") or item)
    elif hasattr(nav, "action_delete_target"):
        nav.action_delete_target(item)
    elif hasattr(nav, "action_kill_target"):
        try:
            nav.action_kill_target(confirm=True)
        except TypeError:
            nav.action_kill_target()


def _run_toggle_fold(nav: Any, item: Dict[str, Any]) -> None:
    if str(item.get("type") or "").lower() == "net_group":
        ov = item.get("overlay", item.get("name", ""))
        collapsed = getattr(nav, "_collapsed_nets", None)
        if collapsed is None:
            collapsed = set()
            nav._collapsed_nets = collapsed
        if ov in collapsed:
            collapsed.discard(ov)
        else:
            collapsed.add(ov)
        _mark_dirty(nav)
        return
    if hasattr(nav, "action_toggle_col1_fold"):
        nav.action_toggle_col1_fold(item)


def _run_health_drawer(nav: Any, item: Dict[str, Any]) -> None:
    if hasattr(nav, "action_open_health_drawer"):
        nav.action_open_health_drawer()


def _run_restore_all_crashed(nav: Any, item: Dict[str, Any]) -> None:
    node_id = str(item.get("node") or item.get("id") or "local")
    restored = 0
    if hasattr(nav, "_get_restorable_sessions_cached") and hasattr(nav, "action_restore_dead_agent"):
        try:
            for rs in nav._get_restorable_sessions_cached(node_id) or []:
                nav.action_restore_dead_agent(rs, headful_kitty=False)
                restored += 1
        except Exception:
            pass
    if restored == 0 and hasattr(nav, "action_mux_restore"):
        nav.action_mux_restore(item)
    elif restored > 0 and hasattr(nav, "set_status"):
        nav.set_status(f"✔ Restored {restored} crashed session(s)")


def _run_copy_node_name(nav: Any, item: Dict[str, Any]) -> None:
    name = str(item.get("socket") or item.get("node") or item.get("overlay") or item.get("name") or item.get("label") or "?")
    _copy_to_clipboard(nav, name, "Name")


def build_menu_items(nav: Any, col: int, item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build compact, item-type-aware context menu entries for a Col 1 / Col 2 row."""
    if not isinstance(item, dict) or not item:
        return []

    if _is_crashed_item(item):
        return [
            _entry("restore", "Restore", "Enter", _run_restore),
            _entry("inspect", "Inspect", "I", _run_inspect),
            _entry("copy_session_id", "Copy Session ID", "y", _run_copy_session_id),
            _entry("purge", "Purge/Dismiss", "K", _run_purge, danger=True),
        ]

    if _is_header_or_node_item(col, item):
        entries = [
            _entry("toggle_fold", "Expand/Collapse", "Space", _run_toggle_fold),
            _entry("health_drawer", "Health Drawer", "!", _run_health_drawer),
        ]
        if _has_crashed_sessions(nav, item):
            entries.append(_entry("restore_all_crashed", "Restore All Crashed", "R", _run_restore_all_crashed))
        entries.append(_entry("copy_node_name", "Copy Socket/Node Name", "y", _run_copy_node_name))
        return entries

    # Live pane / session / agent / worktree row
    return [
        _entry("attach", "Attach", "Enter", _run_attach),
        _entry("zoom", "Zoom", "z", _run_zoom),
        _entry("rename", "Rename", "r", _run_rename),
        _entry("freeze_thaw", "Freeze/Thaw", "*", _run_freeze_thaw),
        _entry("throttle", "Throttle", "t", _run_throttle),
        _entry("copy_id", "Copy ID/Target", "y", _run_copy_id),
        _entry("toggle_select", "Toggle Select", "Space", _run_toggle_select),
        _entry("cut_move", "Cut/Move", "x", _run_cut_move),
        _entry("kill", "Kill", "K", _run_kill, danger=True),
    ]


def _get_state(nav: Any) -> Optional[Dict[str, Any]]:
    st = getattr(nav, _STATE_ATTR, None)
    return st if isinstance(st, dict) and st.get("items") else None


def is_open(nav: Any) -> bool:
    """Return True if the right-click context menu is currently open on ``nav``."""
    return _get_state(nav) is not None


def close_menu(nav: Any) -> None:
    """Close any open context menu on ``nav``."""
    if nav is not None and hasattr(nav, _STATE_ATTR):
        try:
            delattr(nav, _STATE_ATTR)
        except Exception:
            setattr(nav, _STATE_ATTR, None)


def _format_entry_text(entry: Dict[str, Any], label_w: int, hint_w: int) -> str:
    label = str(entry.get("label") or "")
    hint = str(entry.get("key_hint") or "")
    pad_mid = " " * max(2, label_w - get_visible_width(label) + 2)
    hint_pad = " " * max(0, hint_w - get_visible_width(hint))
    return f" {label}{pad_mid}{hint_pad}{hint} "


def _compute_rect(
    menu: Dict[str, Any],
    draw_w: int,
    draw_h: int,
) -> Tuple[int, int, int, int, int, int, int]:
    """Compute clamped 1-based ``(mx0, my0, mx1, my1, vis_start, label_w, hint_w)``."""
    draw_w = max(8, int(draw_w))
    draw_h = max(4, int(draw_h))
    items: List[Dict[str, Any]] = menu.get("items") or []
    title = str(menu.get("title") or "")

    label_w = max([get_visible_width(str(it.get("label") or "")) for it in items] + [8])
    hint_w = max([get_visible_width(str(it.get("key_hint") or "")) for it in items] + [1])
    row_w = label_w + hint_w + 4  # leading space + 2 gap + trailing space
    title_w = get_visible_width(title) + 4 if title else 0

    mw = min(draw_w, max(row_w, title_w, 16) + 2)
    mh = min(draw_h, len(items) + 2)

    mx0 = max(1, min(int(menu.get("anchor_x", 1)), max(1, draw_w - mw + 1)))
    my0 = max(1, min(int(menu.get("anchor_y", 1)), max(1, draw_h - mh + 1)))
    mx1 = mx0 + mw - 1
    my1 = my0 + mh - 1

    body_cap = max(1, mh - 2)
    vis_start = int(menu.get("vis_start", 0) or 0)
    if len(items) <= body_cap:
        vis_start = 0
    else:
        sel = max(0, min(int(menu.get("selected", 0) or 0), len(items) - 1))
        if sel < vis_start:
            vis_start = sel
        elif sel >= vis_start + body_cap:
            vis_start = sel - body_cap + 1
        vis_start = max(0, min(vis_start, len(items) - body_cap))

    menu["_rect"] = (mx0, my0, mx1, my1)
    menu["vis_start"] = vis_start
    return mx0, my0, mx1, my1, vis_start, label_w, hint_w


def _menu_title(item: Dict[str, Any]) -> str:
    raw = (
        item.get("display_name")
        or item.get("name")
        or item.get("session")
        or item.get("pane_id")
        or item.get("socket")
        or item.get("node")
        or item.get("type")
        or "Actions"
    )
    return str(raw).strip()[:24]


def open_menu(nav: Any, col: int, item: Dict[str, Any], anchor_x: int, anchor_y: int) -> bool:
    """Open the context menu for ``item`` in ``col`` at 1-based ``(anchor_x, anchor_y)``."""
    items = build_menu_items(nav, col, item)
    if not items:
        close_menu(nav)
        return False

    menu: Dict[str, Any] = {
        "col": int(col),
        "item": item,
        "title": _menu_title(item),
        "anchor_x": max(1, int(anchor_x)),
        "anchor_y": max(1, int(anchor_y)),
        "items": items,
        "selected": 0,
        "vis_start": 0,
    }
    setattr(nav, _STATE_ATTR, menu)

    layout = getattr(nav, "layout", None) or {}
    draw_w = int(layout.get("draw_w", 120) or 120)
    draw_h = int(layout.get("draw_h", 40) or 40)
    _compute_rect(menu, draw_w, draw_h)
    _mark_dirty(nav)
    return True


def _execute_entry(nav: Any, menu: Dict[str, Any], idx: int) -> None:
    items = menu.get("items") or []
    item = menu.get("item") or {}
    if 0 <= idx < len(items):
        entry = items[idx]
        close_menu(nav)
        run_fn = entry.get("run")
        if callable(run_fn):
            run_fn(nav, item)
    else:
        close_menu(nav)
    _mark_dirty(nav)


def handle_key(nav: Any, key: str) -> bool:
    """Handle a key press when the context menu is open. Returns True if consumed."""
    menu = _get_state(nav)
    if menu is None:
        return False

    items: List[Dict[str, Any]] = menu["items"]
    n = len(items)

    if key in _KEYS_ESC:
        close_menu(nav)
        _mark_dirty(nav)
        return True

    if key in _KEYS_DOWN:
        if n > 0:
            menu["selected"] = (int(menu.get("selected", 0)) + 1) % n
            _mark_dirty(nav)
        return True

    if key in _KEYS_UP:
        if n > 0:
            menu["selected"] = (int(menu.get("selected", 0)) - 1) % n
            _mark_dirty(nav)
        return True

    if key in _KEYS_ENTER:
        _execute_entry(nav, menu, int(menu.get("selected", 0)))
        return True

    if len(key) == 1:
        for idx, entry in enumerate(items):
            if entry.get("key_hint") == key:
                _execute_entry(nav, menu, idx)
                return True

    return True


def handle_mouse(nav: Any, btn: int, x: int, y: int, is_press: bool) -> bool:
    """Handle a mouse event when the context menu is open. Returns True if consumed."""
    menu = _get_state(nav)
    if menu is None:
        return False

    is_wheel = bool(btn & 64) or (64 <= btn <= 95)
    items: List[Dict[str, Any]] = menu["items"]
    n = len(items)

    if is_wheel:
        wheel_dir = btn & 3
        if n > 0:
            if wheel_dir == 0:
                menu["selected"] = max(0, int(menu.get("selected", 0)) - 1)
            elif wheel_dir == 1:
                menu["selected"] = min(n - 1, int(menu.get("selected", 0)) + 1)
            _mark_dirty(nav)
        return True

    if not is_press or (btn & 32):
        return True

    rect = menu.get("_rect")
    if rect is None:
        layout = getattr(nav, "layout", None) or {}
        mx0, my0, mx1, my1, vis_start, _, _ = _compute_rect(
            menu,
            int(layout.get("draw_w", 120) or 120),
            int(layout.get("draw_h", 40) or 40),
        )
    else:
        mx0, my0, mx1, my1 = rect
        vis_start = int(menu.get("vis_start", 0) or 0)

    if not (mx0 <= x <= mx1 and my0 <= y <= my1):
        close_menu(nav)
        _mark_dirty(nav)
        return True

    body_h = max(0, (my1 - my0 + 1) - 2)
    rel_y = y - (my0 + 1)
    if 0 <= rel_y < body_h:
        idx = vis_start + rel_y
        if 0 <= idx < n:
            _execute_entry(nav, menu, idx)
            return True

    return True


def _slice_ansi_from(s: str, start_col: int, max_w: int) -> str:
    """Return ``max_w`` cells of ``s`` starting at 0-based visible column ``start_col``."""
    if max_w <= 0:
        return ""
    s = strip_osc(s or "")
    n = len(s)
    i = 0
    visible = 0
    active_sgr: List[str] = []
    lead_pad = ""

    while i < n and visible < start_col:
        ch = s[i]
        if ch == "\x1b":
            if i + 1 < n and s[i + 1] == "[":
                end = _csi_end(s, i, n)
                seq = s[i:end]
                if seq.endswith("m"):
                    if seq in ("\x1b[0m", "\x1b[m"):
                        active_sgr.clear()
                    else:
                        active_sgr.append(seq)
                i = end
                continue
            if i + 1 < n and s[i + 1] in "_PX^":
                term = s.find("\x1b\\", i + 2)
                bel = s.find("\x07", i + 2)
                if bel != -1 and (term == -1 or bel < term):
                    i = bel + 1
                elif term != -1:
                    i = term + 2
                else:
                    i = n
                continue
            i += 1
            continue
        cw = get_visible_width(ch)
        if visible + cw > start_col:
            lead_pad = " " * (visible + cw - start_col)
            i += 1
            break
        visible += cw
        i += 1

    rest = "".join(active_sgr) + lead_pad + s[i:]
    return truncate_ansi(rest, max_w, pad=True)


def render_overlay(
    nav: Any,
    draw_w: int,
    draw_h: int,
    lines: Optional[List[str]] = None,
) -> List[str]:
    """Render the open context menu overlay clamped within ``(draw_w, draw_h)``.

    When ``lines`` is provided, composites the rounded box onto ``lines`` without
    ANSI bleed. When ``lines`` is omitted, composites onto a blank ``draw_w x draw_h``
    canvas so callers receive a full-frame ``List[str]`` matching ``tree_navigator.py``.
    """
    menu = _get_state(nav)
    if menu is None or draw_w <= 0 or draw_h <= 0:
        return list(lines) if lines is not None else []

    mx0, my0, mx1, my1, vis_start, label_w, hint_w = _compute_rect(menu, draw_w, draw_h)
    mw = mx1 - mx0 + 1
    mh = my1 - my0 + 1
    inner_w = max(1, mw - 2)
    body_h = max(0, mh - 2)

    items: List[Dict[str, Any]] = menu["items"]
    selected = int(menu.get("selected", 0) or 0)
    title = str(menu.get("title") or "")

    b_col = "\x1b[1;36m"
    if title and inner_w >= 4:
        t_fit = truncate_ansi(f" {title} ", max(1, inner_w - 1), pad=False)
        dashes = max(0, inner_w - 1 - get_visible_width(t_fit))
        top_bar = f"{b_col}╭─\x1b[0m\x1b[1;37m{t_fit}\x1b[0m{b_col}{'─' * dashes}╮\x1b[0m"
    else:
        top_bar = f"{b_col}╭{'─' * inner_w}╮\x1b[0m"

    box_rows: List[str] = [truncate_ansi(top_bar, mw, pad=True)]
    for ri in range(body_h):
        idx = vis_start + ri
        if idx >= len(items):
            box_rows.append(f"{b_col}│\x1b[0m{' ' * inner_w}{b_col}│\x1b[0m")
            continue
        it = items[idx]
        text = truncate_ansi(_format_entry_text(it, label_w, hint_w), inner_w, pad=True)
        if idx == selected:
            row_s = f"{b_col}│\x1b[0m\x1b[1;30;46m{text}\x1b[0m{b_col}│\x1b[0m"
        elif it.get("danger"):
            row_s = f"{b_col}│\x1b[0m\x1b[1;31m{text}\x1b[0m{b_col}│\x1b[0m"
        else:
            row_s = f"{b_col}│\x1b[0m{text}\x1b[0m{b_col}│\x1b[0m"
        box_rows.append(row_s)

    bot_bar = f"{b_col}╰{'─' * inner_w}╯\x1b[0m"
    box_rows.append(truncate_ansi(bot_bar, mw, pad=True))

    if lines is None:
        out = [" " * draw_w for _ in range(draw_h)]
    else:
        out = list(lines)

    left_w = max(0, mx0 - 1)
    right_start = left_w + mw
    right_w = max(0, draw_w - right_start)

    for bi, box_line in enumerate(box_rows):
        row_0 = (my0 - 1) + bi
        if not (0 <= row_0 < len(out)):
            continue
        bg = out[row_0]
        left_part = truncate_ansi(bg, left_w, pad=True) if left_w > 0 else ""
        right_part = _slice_ansi_from(bg, right_start, right_w) if right_w > 0 else ""
        out[row_0] = f"{left_part}{box_line}{right_part}"

    return out
