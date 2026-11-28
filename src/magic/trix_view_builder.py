#!/usr/bin/env python3
"""trix_view_builder.py — One-key Save Search as View + Guided View Builder for trix.

Provides:
- ``save_current_search_as_view(nav, name=None)``: converts active search
  query and flags (``_search_case``, ``_search_regex``, ``_search_all_fleet``)
  into a ``trix_views`` view, persists it, and activates it.
- Interactive Guided View Builder modal (``open_builder``, ``close_builder``,
  ``is_open``, ``handle_key``, ``handle_mouse``, ``render_overlay``) so users
  can create/save views with text inputs and toggleable rule chips without
  writing raw JSON.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from magic import trix_views as _trix_views
except ImportError:
    import trix_views as _trix_views  # type: ignore


# Toggleable rule chips presented in the Guided View Builder.
# Type chips filter row["type"]; status chips filter row_status_flags(row).
ITEM_TYPE_CHIPS: Tuple[Tuple[str, str, str], ...] = (
    ("agent", "type", "agent*"),
    ("tmux", "type", "tmux*"),
    ("pane", "type", "pane*"),
    ("worktree", "type", "worktree*"),
    ("crashed", "status", "dead"),
)

MODE_CHIPS: Tuple[str, ...] = ("regex", "case", "fleet-wide")

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _vis_len(text: str) -> int:
    return len(_strip_ansi(text))


def _views_mod(nav: Any):
    fn = getattr(nav, "_views_mod", None)
    if callable(fn):
        mod = fn()
        if mod is not None:
            return mod
    return _trix_views


def _views_store(nav: Any, mod: Any, views_path: Optional[Path] = None) -> Dict[str, Any]:
    if views_path is None:
        fn = getattr(nav, "_views_store", None)
        if callable(fn):
            return fn()
    store = getattr(nav, "_view_store", None)
    if store is None:
        store = mod.load_store(views_path)
        nav._view_store = store
    return store


def _resolve_views_path(nav: Any, views_path: Optional[Path] = None) -> Optional[Path]:
    if views_path is not None:
        return Path(views_path)
    p = getattr(nav, "_views_path", None)
    return Path(p) if p else None


def _set_status(nav: Any, msg: str) -> None:
    fn = getattr(nav, "set_status", None)
    if callable(fn):
        fn(msg)


def _mark_dirty(nav: Any) -> None:
    fn = getattr(nav, "mark_dirty", None)
    if callable(fn):
        fn()


def build_rules(
    query: str = "",
    *,
    regex: bool = False,
    case_sensitive: bool = False,
    fleet_wide: bool = True,
    chips: Optional[Dict[str, bool]] = None,
) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """Build a list of ``trix_views``-compatible rule dicts.

    Returns ``(rules, error_msg)``. ``error_msg`` is ``None`` on success.
    """
    rules: List[Dict[str, str]] = []
    q = (query or "").strip()

    if q:
        if regex:
            try:
                re.compile(q)
            except re.error as exc:
                return [], f"Invalid regex: {exc}"
            val = f"(?-i:{q})" if case_sensitive and not q.startswith("(?-i:") else q
            rules.append({"field": "text", "op": "matches", "value": val})
        elif case_sensitive:
            rules.append({"field": "text", "op": "matches", "value": f"(?-i:{re.escape(q)})"})
        else:
            rules.append({"field": "text", "op": "contains", "value": q})

    if not fleet_wide:
        rules.append({"field": "node", "op": "is", "value": "local"})

    active_chips = chips or {}
    selected_types = [
        (key, val) for key, field, val in ITEM_TYPE_CHIPS
        if field == "type" and active_chips.get(key)
    ]
    if len(selected_types) == 1:
        rules.append({"field": "type", "op": "is", "value": selected_types[0][1]})
    elif len(selected_types) > 1:
        alts = "|".join(re.escape(k) for k, _ in selected_types)
        rules.append({"field": "type", "op": "matches", "value": f"^({alts})"})

    for key, field, val in ITEM_TYPE_CHIPS:
        if field == "status" and active_chips.get(key):
            rules.append({"field": "status", "op": "is", "value": val})

    return rules, None


def format_rule_summary(rules: List[Dict[str, str]]) -> str:
    """Human-readable one-line summary of generated rules."""
    if not rules:
        return "(all items — no rules)"
    parts = []
    for r in rules:
        parts.append(f"{r.get('field', '?')} {r.get('op', '?')} '{r.get('value', '')}'")
    return " AND ".join(parts)


def _default_view_name(query: str) -> str:
    q = (query or "").strip()
    if len(q) > 20:
        return f"Search: {q[:19]}…"
    return f"Search: {q}"


def _persist_and_activate_view(
    nav: Any,
    name: str,
    rules: List[Dict[str, str]],
    blurb: str = "",
    views_path: Optional[Path] = None,
) -> Tuple[bool, str]:
    mod = _views_mod(nav)
    if mod is None:
        return False, "views module unavailable"

    clean_name = (name or "").strip()
    if not clean_name:
        return False, "View name is required"

    for r in rules:
        err = mod.validate_rule(r)
        if err:
            return False, err

    path = _resolve_views_path(nav, views_path)
    store = _views_store(nav, mod, path)
    try:
        item = mod.upsert_view(store, clean_name, rules, blurb=blurb)
    except ValueError as exc:
        return False, str(exc)

    if not mod.save_store(store, path):
        return False, "Failed to save views.json"

    nav._view_store = store
    nav._view_id = item["id"]
    for attr in ("col1_idx", "col1_scroll", "col2_idx"):
        if hasattr(nav, attr):
            setattr(nav, attr, 0)

    n_rules = len(rules)
    msg = f"View '{item['name']}' saved ({n_rules} rule{'s' if n_rules != 1 else ''})"
    _set_status(nav, msg)
    _mark_dirty(nav)
    return True, msg


def save_current_search_as_view(
    nav: Any,
    name: Optional[str] = None,
    views_path: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Convert ``nav.search_query`` and search flags into a saved view and activate it."""
    query = (getattr(nav, "search_query", "") or "").strip()
    if not query:
        msg = "Cannot save view: search query is empty"
        _set_status(nav, msg)
        return False, msg

    regex = bool(getattr(nav, "_search_regex", False))
    case_sensitive = bool(getattr(nav, "_search_case", False))
    fleet_wide = bool(getattr(nav, "_search_all_fleet", False))

    rules, err = build_rules(
        query,
        regex=regex,
        case_sensitive=case_sensitive,
        fleet_wide=fleet_wide,
    )
    if err:
        _set_status(nav, err)
        return False, err

    view_name = (name or "").strip() or _default_view_name(query)
    flags = []
    if regex:
        flags.append("regex")
    if case_sensitive:
        flags.append("case")
    flags.append("fleet" if fleet_wide else "local")
    blurb = f"From search ({', '.join(flags)}): {query[:40]}"
    return _persist_and_activate_view(nav, view_name, rules, blurb=blurb, views_path=views_path)


# ---------------------------------------------------------------------------
# Guided View Builder modal
# ---------------------------------------------------------------------------

# Focus order:
#   0: name input
#   1: query input
#   2..6: ITEM_TYPE_CHIPS (agent, tmux, pane, worktree, crashed)
#   7..9: MODE_CHIPS (regex, case, fleet-wide)
#   10: Save button
#   11: Cancel button
_FOCUS_NAME = 0
_FOCUS_QUERY = 1
_FOCUS_CHIPS_START = 2
_ALL_CHIP_KEYS: Tuple[str, ...] = tuple(k for k, _, _ in ITEM_TYPE_CHIPS) + MODE_CHIPS
_FOCUS_SAVE = _FOCUS_CHIPS_START + len(_ALL_CHIP_KEYS)
_FOCUS_CANCEL = _FOCUS_SAVE + 1
_FOCUS_COUNT = _FOCUS_CANCEL + 1


def _get_state(nav: Any) -> Optional[Dict[str, Any]]:
    st = getattr(nav, "_view_builder_state", None)
    return st if isinstance(st, dict) else None


def is_open(nav: Any) -> bool:
    """Return True when the Guided View Builder modal is open."""
    st = _get_state(nav)
    return bool(st and st.get("open", False))


def open_builder(nav: Any, prefill_from_search: bool = False) -> None:
    """Open the Guided View Builder modal, optionally prefilled from search state."""
    query = ""
    name = ""
    regex = False
    case_sensitive = False
    fleet_wide = True

    if prefill_from_search:
        query = (getattr(nav, "search_query", "") or "").strip()
        name = _default_view_name(query) if query else ""
        regex = bool(getattr(nav, "_search_regex", False))
        case_sensitive = bool(getattr(nav, "_search_case", False))
        fleet_wide = bool(getattr(nav, "_search_all_fleet", False))

    chips = {k: False for k, _, _ in ITEM_TYPE_CHIPS}
    chips["regex"] = regex
    chips["case"] = case_sensitive
    chips["fleet-wide"] = fleet_wide

    nav._view_builder_state = {
        "open": True,
        "name": name,
        "query": query,
        "chips": chips,
        "focus": _FOCUS_NAME,
        "error": "",
        "hitboxes": [],
    }
    _mark_dirty(nav)


def close_builder(nav: Any) -> None:
    """Close the Guided View Builder modal without saving."""
    st = _get_state(nav)
    if st is not None:
        st["open"] = False
        st["error"] = ""
    _mark_dirty(nav)


def _current_rules(st: Dict[str, Any]) -> Tuple[List[Dict[str, str]], Optional[str]]:
    chips = st.get("chips") or {}
    return build_rules(
        st.get("query", ""),
        regex=bool(chips.get("regex", False)),
        case_sensitive=bool(chips.get("case", False)),
        fleet_wide=bool(chips.get("fleet-wide", True)),
        chips=chips,
    )


def _save_from_builder(nav: Any, st: Dict[str, Any]) -> bool:
    name = (st.get("name") or "").strip()
    if not name:
        st["error"] = "View name is required"
        _mark_dirty(nav)
        return False

    rules, err = _current_rules(st)
    if err:
        st["error"] = err
        _mark_dirty(nav)
        return False

    blurb = format_rule_summary(rules)[:60]
    ok, msg = _persist_and_activate_view(nav, name, rules, blurb=blurb)
    if not ok:
        st["error"] = msg
        _mark_dirty(nav)
        return False

    st["open"] = False
    st["error"] = ""
    _mark_dirty(nav)
    return True


def handle_key(nav: Any, key: str) -> bool:
    """Handle one keystroke when the Guided View Builder modal is open."""
    st = _get_state(nav)
    if not st or not st.get("open", False):
        return False

    focus = int(st.get("focus", _FOCUS_NAME))

    if key == "\x1b":  # Esc
        close_builder(nav)
        return True

    if key in ("\t", "\x1b[B", "\x1bOB"):  # Tab / Down
        st["focus"] = (focus + 1) % _FOCUS_COUNT
        _mark_dirty(nav)
        return True

    if key in ("\x1b[Z", "\x1b[A", "\x1bOA"):  # Shift+Tab / Up
        st["focus"] = (focus - 1) % _FOCUS_COUNT
        _mark_dirty(nav)
        return True

    if key in ("\x1b[C", "\x1bOC"):  # Right
        if focus >= _FOCUS_CHIPS_START:
            st["focus"] = (focus + 1) % _FOCUS_COUNT
            _mark_dirty(nav)
        return True

    if key in ("\x1b[D", "\x1bOD"):  # Left
        if focus >= _FOCUS_CHIPS_START:
            st["focus"] = (focus - 1) % _FOCUS_COUNT
            _mark_dirty(nav)
        return True

    if key in ("\r", "\n"):  # Enter
        if focus == _FOCUS_CANCEL:
            close_builder(nav)
        else:
            _save_from_builder(nav, st)
        return True

    # Chip toggle on Space
    if key == " " and _FOCUS_CHIPS_START <= focus < _FOCUS_SAVE:
        chip_key = _ALL_CHIP_KEYS[focus - _FOCUS_CHIPS_START]
        chips = st.setdefault("chips", {})
        chips[chip_key] = not bool(chips.get(chip_key, False))
        st["error"] = ""
        _mark_dirty(nav)
        return True

    # Button activation on Space
    if key == " " and focus == _FOCUS_SAVE:
        _save_from_builder(nav, st)
        return True
    if key == " " and focus == _FOCUS_CANCEL:
        close_builder(nav)
        return True

    # Text editing in Name or Query
    if focus in (_FOCUS_NAME, _FOCUS_QUERY):
        field = "name" if focus == _FOCUS_NAME else "query"
        val = str(st.get(field, ""))
        if key in ("\x7f", "\x08"):  # Backspace
            st[field] = val[:-1]
            st["error"] = ""
            _mark_dirty(nav)
            return True
        if key == "\x15":  # Ctrl+U
            st[field] = ""
            st["error"] = ""
            _mark_dirty(nav)
            return True
        if len(key) == 1 and key.isprintable():
            st[field] = val + key
            st["error"] = ""
            _mark_dirty(nav)
            return True

    return True


def handle_mouse(nav: Any, btn: int, x: int, y: int, is_press: bool) -> bool:
    """Handle mouse events when the Guided View Builder modal is open."""
    st = _get_state(nav)
    if not st or not st.get("open", False):
        return False

    if not is_press:
        return True

    # Left click (btn == 0)
    if (btn & 3) != 0 or (btn & 64):
        return True

    for x1, x2, hy, action, payload in st.get("hitboxes") or []:
        if y == hy and x1 <= x <= x2:
            if action == "focus":
                st["focus"] = int(payload)
            elif action == "chip":
                chips = st.setdefault("chips", {})
                chips[payload] = not bool(chips.get(payload, False))
                chip_idx = _ALL_CHIP_KEYS.index(payload)
                st["focus"] = _FOCUS_CHIPS_START + chip_idx
                st["error"] = ""
            elif action == "save":
                _save_from_builder(nav, st)
            elif action == "cancel":
                close_builder(nav)
            _mark_dirty(nav)
            return True

    return True


def render_overlay(
    nav: Any,
    draw_w: int,
    draw_h: int,
    lines: Optional[List[str]] = None,
) -> List[str]:
    """Render the Guided View Builder modal overlay onto ``lines``."""
    base = list(lines) if lines is not None else [" " * max(1, draw_w) for _ in range(max(1, draw_h))]
    st = _get_state(nav)
    if not st or not st.get("open", False):
        return base

    modal_w = min(74, max(54, draw_w - 4))
    inner_w = modal_w - 2
    focus = int(st.get("focus", _FOCUS_NAME))
    chips = st.get("chips") or {}

    def _box_row(content: str) -> str:
        pad = inner_w - _vis_len(content)
        return f"│{content}{' ' * max(0, pad)}│"

    def _chip_str(label: str, active: bool, focused: bool) -> str:
        mark = "✓" if active else " "
        txt = f"[{mark} {label}]"
        if focused:
            return f"\x1b[1;33;48;2;45;75;120m{txt}\x1b[0m"
        if active:
            return f"\x1b[1;32m{txt}\x1b[0m"
        return f"\x1b[2;37m{txt}\x1b[0m"

    name_val = str(st.get("name", ""))
    query_val = str(st.get("query", ""))
    name_cur = "▏" if focus == _FOCUS_NAME else ""
    query_cur = "▏" if focus == _FOCUS_QUERY else ""

    field_w = max(16, inner_w - 14)
    name_disp = (name_val + name_cur)[-field_w:]
    query_disp = (query_val + query_cur)[-field_w:]

    name_lbl = "\x1b[1;36m❯ Name :\x1b[0m" if focus == _FOCUS_NAME else "  Name :"
    query_lbl = "\x1b[1;36m❯ Query:\x1b[0m" if focus == _FOCUS_QUERY else "  Query:"

    rules, err = _current_rules(st)
    err_msg = st.get("error") or err or ""
    preview = format_rule_summary(rules)
    max_prev = max(16, inner_w - 11)
    if len(preview) > max_prev:
        preview = preview[: max_prev - 1] + "…"

    title = " 👁 Guided View Builder "
    fill_l = max(2, (inner_w - len(title)) // 2)
    fill_r = max(2, inner_w - len(title) - fill_l)

    # Build chip rows and record relative hitboxes
    type_parts = []
    type_spans: List[Tuple[int, int, str]] = []
    cx = 10  # "  Types: " prefix length = 9, starts at col 10 inside border
    for i, (ckey, _, _) in enumerate(ITEM_TYPE_CHIPS):
        cidx = _FOCUS_CHIPS_START + i
        rendered = _chip_str(ckey, bool(chips.get(ckey)), focus == cidx)
        w = _vis_len(rendered)
        type_spans.append((cx, cx + w - 1, ckey))
        type_parts.append(rendered)
        cx += w + 1

    mode_parts = []
    mode_spans: List[Tuple[int, int, str]] = []
    mx = 10
    for j, ckey in enumerate(MODE_CHIPS):
        cidx = _FOCUS_CHIPS_START + len(ITEM_TYPE_CHIPS) + j
        rendered = _chip_str(ckey, bool(chips.get(ckey)), focus == cidx)
        w = _vis_len(rendered)
        mode_spans.append((mx, mx + w - 1, ckey))
        mode_parts.append(rendered)
        mx += w + 1

    save_btn = "\x1b[1;32;48;2;35;80;55m[ Save & Activate ]\x1b[0m" if focus == _FOCUS_SAVE else "\x1b[1;32m[ Save & Activate ]\x1b[0m"
    cancel_btn = "\x1b[1;31;48;2;90;35;35m[ Cancel ]\x1b[0m" if focus == _FOCUS_CANCEL else "\x1b[2;37m[ Cancel ]\x1b[0m"
    btn_line = f"  {save_btn}   {cancel_btn}"

    modal_rows = [
        f"╭{'─' * fill_l}{title}{'─' * fill_r}╮",
        _box_row(""),
        _box_row(f" {name_lbl} \x1b[48;2;30;42;64m {name_disp:<{field_w}} \x1b[0m"),
        _box_row(f" {query_lbl} \x1b[48;2;30;42;64m {query_disp:<{field_w}} \x1b[0m"),
        _box_row(""),
        _box_row("  Types: " + " ".join(type_parts)),
        _box_row("  Flags: " + " ".join(mode_parts)),
        _box_row(""),
        _box_row(f"  Rules: \x1b[38;5;222m{preview}\x1b[0m"),
    ]
    if err_msg:
        modal_rows.append(_box_row(f"  \x1b[1;31m⚠ {err_msg[:inner_w - 5]}\x1b[0m"))
    else:
        modal_rows.append(_box_row(""))
    modal_rows.extend([
        _box_row(btn_line),
        _box_row(" \x1b[2m[Tab/↑↓] Field  [Space] Toggle  [Enter] Save  [Esc] Cancel\x1b[0m"),
        f"╰{'─' * inner_w}╯",
    ])

    modal_h = len(modal_rows)
    start_x = max(2, (draw_w - modal_w) // 2)
    start_y = max(2, (draw_h - modal_h) // 2)

    # Record mouse hitboxes in screen coordinates
    hitboxes: List[Tuple[int, int, int, str, Any]] = [
        (start_x + 1, start_x + modal_w - 2, start_y + 2, "focus", _FOCUS_NAME),
        (start_x + 1, start_x + modal_w - 2, start_y + 3, "focus", _FOCUS_QUERY),
    ]
    for rx1, rx2, ckey in type_spans:
        hitboxes.append((start_x + rx1, start_x + rx2, start_y + 5, "chip", ckey))
    for rx1, rx2, ckey in mode_spans:
        hitboxes.append((start_x + rx1, start_x + rx2, start_y + 6, "chip", ckey))
    btn_y = start_y + 10
    save_w = _vis_len(save_btn)
    cancel_w = _vis_len(cancel_btn)
    hitboxes.append((start_x + 3, start_x + 3 + save_w - 1, btn_y, "save", None))
    hitboxes.append((start_x + 3 + save_w + 3, start_x + 3 + save_w + 3 + cancel_w - 1, btn_y, "cancel", None))
    st["hitboxes"] = hitboxes

    while len(base) < start_y + modal_h:
        base.append(" " * max(1, draw_w))

    for i, row in enumerate(modal_rows):
        r_idx = start_y + i
        if 0 <= r_idx < len(base):
            left_pad = " " * start_x
            base[r_idx] = left_pad + f"\x1b[48;2;20;28;44;1;37m{row}\x1b[0m"

    return base
