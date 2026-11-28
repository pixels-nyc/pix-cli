"""trix_mux_menus — interactive popover & card context menus for trix mux.

Provides state management, keyboard/mouse dispatch, titlebar action buttons,
and an ANSI-safe rounded-box overlay compositor built on ``magic.termcells``.
All coordinates are 1-based terminal cells matching ``magic.trix_mux``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from magic.termcells import (
    _csi_end,
    get_visible_width,
    strip_osc,
    truncate_ansi,
)

DEFAULT_MUX_LAYOUTS: Tuple[str, ...] = (
    "tile",
    "center",
    "columns",
    "tile-top",
    "fair",
    "fleet",
    "max",
    "list",
)

AWM_LAYOUTS: Tuple[str, ...] = (
    "tile-left",
    "tile-center",
    "tile-right",
    "tile-top",
    "fair",
    "grid",
    "columns",
    "max",
)

MWFACT_PRESETS: Tuple[Tuple[str, int], ...] = (
    ("a", 45),
    ("b", 55),
    ("c", 65),
    ("d", 75),
)

_KEYS_UP = frozenset(("k", "\x1b[A", "\x1bOA", "Up", "UP", "KEY_UP"))
_KEYS_DOWN = frozenset(("j", "\x1b[B", "\x1bOB", "Down", "DOWN", "KEY_DOWN"))
_KEYS_ENTER = frozenset(("\r", "\n", "Enter", "ENTER", "KEY_ENTER"))
_KEYS_ESC = frozenset(("\x1b", "Esc", "ESC", "Escape", "\x03"))

_TITLEBAR_BTNS: Tuple[Tuple[str, str, str], ...] = (
    ("master", "[★]", "\x1b[1;33m[★]\x1b[0m"),
    ("peek", "[⤢]", "\x1b[1;36m[⤢]\x1b[0m"),
    ("menu", "[⋮]", "\x1b[2;37m[⋮]\x1b[0m"),
)


def is_menu_open(st: Optional[Dict[str, Any]]) -> bool:
    """Return True if a mux popover or context menu is currently open."""
    return bool(st and isinstance(st.get("_menu"), dict) and st["_menu"].get("items"))


def close_menu(st: Optional[Dict[str, Any]]) -> None:
    """Close any open mux popover or context menu."""
    if isinstance(st, dict):
        st.pop("_menu", None)


def _selectable_indices(items: List[Dict[str, Any]]) -> List[int]:
    return [i for i, it in enumerate(items) if not it.get("sep")]


def _first_selected(items: List[Dict[str, Any]]) -> int:
    for i, it in enumerate(items):
        if not it.get("sep") and it.get("checked"):
            return i
    sel = _selectable_indices(items)
    return sel[0] if sel else 0


def _mnemonic_for_index(idx: int) -> str:
    if 0 <= idx < 9:
        return str(idx + 1)
    letters = "abcdefghilmnopqrstuvwxyz"
    off = idx - 9
    return letters[off] if 0 <= off < len(letters) else ""


def open_header_popover(
    st: Dict[str, Any],
    pill_id: str,
    anchor_x: int,
    *,
    layouts: Sequence[str] = DEFAULT_MUX_LAYOUTS,
    cur_layout: str = "tile",
    all_view: bool = True,
    sort_label: str = "Newest",
    awm_layout: str = "tile-left",
    mwfact: int = 60,
    nmaster: int = 1,
    lock_master: bool = False,
    compact_mode: bool = False,
) -> Dict[str, Any]:
    """Open an anchored header popover menu for ``pill_id`` at ``(anchor_x, 2)``."""
    if pill_id not in ("view", "scope", "sort", "awm"):
        close_menu(st)
        return {}

    items: List[Dict[str, Any]] = []
    title = pill_id.upper() if pill_id == "awm" else pill_id.capitalize()

    if pill_id == "view":
        title = "View"
        for i, lay in enumerate(layouts):
            items.append({
                "key": _mnemonic_for_index(i),
                "label": lay,
                "action": ("set_layout", lay),
                "checked": (lay == cur_layout),
                "sep": False,
            })
        items.append({"sep": True})
        items.append({
            "key": "d",
            "label": "Compact Tiles",
            "action": ("toggle_compact", None),
            "checked": bool(compact_mode),
            "sep": False,
        })
    elif pill_id == "scope":
        title = "Scope"
        items.extend([
            {
                "key": "1",
                "label": "All Fleet",
                "action": ("toggle_scope", "all"),
                "checked": bool(all_view),
                "sep": False,
            },
            {
                "key": "2",
                "label": "Cursor Scope",
                "action": ("toggle_scope", "cur"),
                "checked": not bool(all_view),
                "sep": False,
            },
        ])
    elif pill_id == "sort":
        title = "Sort"
        items.append({
            "key": "1",
            "label": f"Cycle Sort ({sort_label})",
            "action": ("cycle_sort", None),
            "checked": True,
            "sep": False,
        })
    elif pill_id == "awm":
        title = "AWM"
        for i, awm in enumerate(AWM_LAYOUTS):
            items.append({
                "key": _mnemonic_for_index(i),
                "label": awm,
                "action": ("set_awm_layout", awm),
                "checked": (awm == awm_layout),
                "sep": False,
            })
        items.append({"sep": True})
        for key_ch, pct in MWFACT_PRESETS:
            items.append({
                "key": key_ch,
                "label": f"Master {pct}%",
                "action": ("set_mwfact", pct),
                "checked": (int(mwfact) == pct),
                "sep": False,
            })
        items.append({"sep": True})
        items.append({
            "key": "n",
            "label": f"Master Slots: {nmaster}",
            "action": ("toggle_nmaster", None),
            "checked": (int(nmaster) == 2),
            "sep": False,
        })
        items.append({
            "key": "l",
            "label": "Lock Master",
            "action": ("toggle_lock_master", None),
            "checked": bool(lock_master),
            "sep": False,
        })
        items.append({
            "key": "d",
            "label": "Compact Tiles",
            "action": ("toggle_compact", None),
            "checked": bool(compact_mode),
            "sep": False,
        })

    menu: Dict[str, Any] = {
        "kind": "popover",
        "pill_id": pill_id,
        "title": title,
        "anchor_x": max(1, int(anchor_x)),
        "anchor_y": 2,
        "items": items,
        "selected": _first_selected(items),
        "show_keys": True,
    }
    st["_menu"] = menu
    term_w, term_h = st.get("_last_term_size") or (120, 40)
    _compute_menu_rect(menu, int(term_w), int(term_h))
    return menu


def open_card_context_menu(
    st: Dict[str, Any],
    row: Optional[Dict[str, Any]],
    row_idx: int,
    x: int,
    y: int,
) -> Dict[str, Any]:
    """Open the right-click / [⋮] card context menu anchored at ``(x, y)``."""
    pane_id = (row or {}).get("pane_id", "")
    title = f"Pane {pane_id}".strip() if pane_id else "Pane"
    items: List[Dict[str, Any]] = [
        {"key": "i", "label": "Passthrough (i)", "action": ("passthrough", row_idx), "checked": False, "sep": False},
        {"key": "a", "label": "Attach Full (Enter)", "action": ("attach", row_idx), "checked": False, "sep": False},
        {"key": "m", "label": "Full Peek (m)", "action": ("peek", row_idx), "checked": False, "sep": False},
        {"key": "s", "label": "Promote Master (s)", "action": ("promote", row_idx), "checked": False, "sep": False},
        {"key": "p", "label": "Pin (p)", "action": ("pin", row_idx), "checked": False, "sep": False},
        {"key": " ", "label": "Mark (Space)", "action": ("mark", row_idx), "checked": False, "sep": False},
        {"sep": True},
        {"key": "|", "label": "Split Vert (|)", "action": ("split_v", row_idx), "checked": False, "sep": False},
        {"key": "-", "label": "Split Horiz (-)", "action": ("split_h", row_idx), "checked": False, "sep": False},
        {"key": "B", "label": "Broadcast (B)", "action": ("broadcast", row_idx), "checked": False, "sep": False},
        {"key": "W", "label": "Materialize Marked (W)", "action": ("materialize", row_idx), "checked": False, "sep": False},
        {"sep": True},
        {"key": "x", "label": "Kill (x)", "action": ("kill", row_idx), "checked": False, "sep": False},
    ]
    menu: Dict[str, Any] = {
        "kind": "context",
        "pill_id": "card",
        "title": title,
        "anchor_x": max(1, int(x)),
        "anchor_y": max(1, int(y)),
        "items": items,
        "selected": 0,
        "row": row,
        "row_idx": row_idx,
        "show_keys": False,
    }
    st["_menu"] = menu
    term_w, term_h = st.get("_last_term_size") or (120, 40)
    _compute_menu_rect(menu, int(term_w), int(term_h))
    return menu


def _format_item_text(item: Dict[str, Any], show_keys: bool) -> str:
    if item.get("sep"):
        return ""
    chk = "✓" if item.get("checked") else " "
    label = str(item.get("label") or "")
    if show_keys and item.get("key"):
        return f" {chk} {item['key']} {label} "
    return f" {chk} {label} "


def _compute_menu_rect(
    menu: Dict[str, Any],
    width: int,
    height: int,
) -> Tuple[int, int, int, int, int]:
    """Compute clamped 1-based ``(mx0, my0, mx1, my1, vis_start)`` for ``menu``."""
    width = max(4, int(width))
    height = max(3, int(height))
    items: List[Dict[str, Any]] = menu.get("items") or []
    show_keys = bool(menu.get("show_keys", True))
    title = str(menu.get("title") or "")

    max_content_w = max(
        [get_visible_width(_format_item_text(it, show_keys)) for it in items if not it.get("sep")]
        + [get_visible_width(title) + 4, 14]
    )
    mw = min(width, max_content_w + 2)
    mh = min(height, len(items) + 2)

    mx0 = max(1, min(int(menu.get("anchor_x", 1)), max(1, width - mw + 1)))
    my0 = max(1, min(int(menu.get("anchor_y", 1)), max(1, height - mh + 1)))
    mx1 = mx0 + mw - 1
    my1 = my0 + mh - 1

    body_cap = max(1, mh - 2)
    vis_start = 0
    if len(items) > body_cap:
        sel = int(menu.get("selected", 0) or 0)
        vis_start = max(0, min(sel - body_cap // 2, len(items) - body_cap))

    menu["_rect"] = (mx0, my0, mx1, my1)
    menu["_vis_start"] = vis_start
    return mx0, my0, mx1, my1, vis_start


def handle_menu_key(
    st: Dict[str, Any],
    key: str,
) -> Tuple[bool, Optional[Tuple[str, Any]]]:
    """Handle a key press when a menu is open. Returns ``(consumed, action)``."""
    if not is_menu_open(st):
        return False, None

    menu = st["_menu"]
    items: List[Dict[str, Any]] = menu["items"]
    selectable = _selectable_indices(items)

    if key in _KEYS_ESC:
        close_menu(st)
        return True, None

    if key in _KEYS_DOWN:
        if selectable:
            cur = menu.get("selected", selectable[0])
            pos = selectable.index(cur) if cur in selectable else -1
            menu["selected"] = selectable[(pos + 1) % len(selectable)]
        return True, None

    if key in _KEYS_UP:
        if selectable:
            cur = menu.get("selected", selectable[0])
            pos = selectable.index(cur) if cur in selectable else 0
            menu["selected"] = selectable[(pos - 1) % len(selectable)]
        return True, None

    if key in _KEYS_ENTER:
        cur = menu.get("selected", 0)
        if 0 <= cur < len(items) and not items[cur].get("sep"):
            action = items[cur].get("action")
            close_menu(st)
            return True, action
        close_menu(st)
        return True, None

    for it in items:
        if not it.get("sep") and it.get("key") == key:
            action = it.get("action")
            close_menu(st)
            return True, action

    return True, None


def handle_menu_mouse(
    st: Dict[str, Any],
    btn: int,
    x: int,
    y: int,
    is_press: bool,
) -> Tuple[bool, Optional[Tuple[str, Any]]]:
    """Handle a mouse event when a menu is open. Returns ``(consumed, action)``."""
    if not is_menu_open(st):
        return False, None
    if not is_press or (btn & 32):
        return True, None

    menu = st["_menu"]
    rect = menu.get("_rect")
    if rect is None:
        term_w, term_h = st.get("_last_term_size") or (120, 40)
        mx0, my0, mx1, my1, vis_start = _compute_menu_rect(menu, int(term_w), int(term_h))
    else:
        mx0, my0, mx1, my1 = rect
        vis_start = int(menu.get("_vis_start", 0) or 0)

    if not (mx0 <= x <= mx1 and my0 <= y <= my1):
        close_menu(st)
        return True, None

    items: List[Dict[str, Any]] = menu["items"]
    body_h = max(0, (my1 - my0 + 1) - 2)
    rel_y = y - (my0 + 1)
    if 0 <= rel_y < body_h:
        idx = vis_start + rel_y
        if 0 <= idx < len(items) and not items[idx].get("sep"):
            action = items[idx].get("action")
            close_menu(st)
            return True, action

    return True, None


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
            # Wide glyph straddles start_col: pad its remaining right half.
            lead_pad = " " * (visible + cw - start_col)
            i += 1
            break
        visible += cw
        i += 1

    rest = "".join(active_sgr) + lead_pad + s[i:]
    return truncate_ansi(rest, max_w, pad=True)


def render_menu_overlay(
    lines: List[str],
    st: Dict[str, Any],
    width: int,
    height: int,
) -> List[str]:
    """Composite the open menu's rounded box onto ``lines`` without ANSI bleed."""
    if isinstance(st, dict):
        st["_last_term_size"] = (int(width), int(height))
    if not is_menu_open(st) or not lines or width <= 0 or height <= 0:
        return lines

    menu = st["_menu"]
    mx0, my0, mx1, my1, vis_start = _compute_menu_rect(menu, width, height)
    mw = mx1 - mx0 + 1
    mh = my1 - my0 + 1
    inner_w = max(1, mw - 2)
    body_h = max(0, mh - 2)

    items: List[Dict[str, Any]] = menu["items"]
    selected = int(menu.get("selected", 0) or 0)
    show_keys = bool(menu.get("show_keys", True))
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
        if it.get("sep"):
            box_rows.append(f"{b_col}├{'─' * inner_w}┤\x1b[0m")
            continue
        text = truncate_ansi(_format_item_text(it, show_keys), inner_w, pad=True)
        if idx == selected:
            row_s = f"{b_col}│\x1b[0m\x1b[1;30;46m{text}\x1b[0m{b_col}│\x1b[0m"
        elif it.get("checked"):
            row_s = f"{b_col}│\x1b[0m\x1b[1;32m{text}\x1b[0m{b_col}│\x1b[0m"
        else:
            row_s = f"{b_col}│\x1b[0m{text}\x1b[0m{b_col}│\x1b[0m"
        box_rows.append(row_s)

    bot_bar = f"{b_col}╰{'─' * inner_w}╯\x1b[0m"
    box_rows.append(truncate_ansi(bot_bar, mw, pad=True))

    out = list(lines)
    left_w = max(0, mx0 - 1)
    right_start = left_w + mw
    right_w = max(0, width - right_start)

    for bi, box_line in enumerate(box_rows):
        row_0 = (my0 - 1) + bi
        if not (0 <= row_0 < len(out)):
            continue
        bg = out[row_0]
        left_part = truncate_ansi(bg, left_w, pad=True) if left_w > 0 else ""
        right_part = _slice_ansi_from(bg, right_start, right_w) if right_w > 0 else ""
        out[row_0] = f"{left_part}{box_line}{right_part}"

    return out


def card_titlebar_buttons(
    is_master: bool,
    max_zoom: bool,
) -> Tuple[str, List[Tuple[str, int, int]]]:
    """Return ``(styled_buttons_str, [(btn_id, rel_x0, rel_x1), ...])`` for ``[★][⤢][⋮]``."""
    parts: List[str] = []
    ranges: List[Tuple[str, int, int]] = []
    pos = 0
    for btn_id, plain, active_ansi in _TITLEBAR_BTNS:
        w = get_visible_width(plain)
        if btn_id == "master" and is_master:
            parts.append(active_ansi)
        elif btn_id == "peek" and max_zoom:
            parts.append(active_ansi)
        elif btn_id == "menu":
            parts.append(active_ansi)
        else:
            parts.append(f"\x1b[2m{plain}\x1b[0m")
        ranges.append((btn_id, pos, pos + w - 1))
        pos += w
    return "".join(parts), ranges


def hit_card_titlebar_button(
    card_x0: int,
    card_y0: int,
    card_w: int,
    click_x: int,
    click_y: int,
) -> Optional[str]:
    """Hit-test 1-based ``(click_x, click_y)`` against right-aligned ``[★][⤢][⋮]``."""
    if click_y != card_y0:
        return None
    _, ranges = card_titlebar_buttons(False, False)
    btn_w = ranges[-1][2] + 1 if ranges else 0
    if card_w < btn_w + 4:
        return None
    # Right-aligned immediately before the top-right corner '╮' at card_x0 + card_w - 1.
    strip_x0 = card_x0 + card_w - 1 - btn_w
    for btn_id, rel_x0, rel_x1 in ranges:
        if (strip_x0 + rel_x0) <= click_x <= (strip_x0 + rel_x1):
            return btn_id
    return None
