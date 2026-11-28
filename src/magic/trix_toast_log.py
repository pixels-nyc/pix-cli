#!/usr/bin/env python3
"""trix_toast_log.py — Severity-colored toasts, activity ring buffer, log drawer, and crash pill for trix."""

from __future__ import annotations

import collections
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from magic.termcells import get_visible_width, strip_ansi, truncate_ansi
except Exception:  # pragma: no cover - minimal fallback
    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

    def strip_ansi(text: str) -> str:
        return _ANSI_RE.sub("", text or "")

    def get_visible_width(text: str) -> int:
        return len(strip_ansi(text))

    def truncate_ansi(text: str, width: int) -> str:
        if width <= 0:
            return ""
        clean = strip_ansi(text)
        return clean[:width]


DEFAULT_HISTORY_MAXLEN = 50
DEFAULT_TOAST_TTL = 3.5
ERR_TOAST_TTL = 6.0

_ERR_TOKENS = ("failed", "error", "crash", "denied", "✗", "✖")
_WARN_TOKENS = ("warn", "throttl", "frozen", "cancel", "stale", "⚠")
_OK_TOKENS = ("✔", "✓", "restored", "copied", "saved", "created", "applied")

_LEVEL_ALIASES = {
    "err": "err",
    "error": "err",
    "fatal": "err",
    "crit": "err",
    "critical": "err",
    "warn": "warn",
    "warning": "warn",
    "ok": "ok",
    "success": "ok",
    "info": "info",
}

_LEVEL_STYLE = {
    "err": ("\x1b[1;31m", "✖", "ERR"),
    "warn": ("\x1b[1;33m", "⚠", "WRN"),
    "ok": ("\x1b[1;32m", "✓", "OK "),
    "info": ("\x1b[1;36m", "⚡", "INF"),
}


def infer_severity(msg: str) -> str:
    """Infer toast severity ('err', 'warn', 'ok', or 'info') from message text."""
    text = str(msg or "")
    low = text.lower()
    if any(tok in low for tok in _ERR_TOKENS):
        return "err"
    if any(tok in low for tok in _WARN_TOKENS):
        return "warn"
    if any(tok in low for tok in _OK_TOKENS):
        return "ok"
    return "info"


def normalize_level(level: Optional[str], msg: str = "") -> str:
    """Normalize an explicit severity level or infer it from ``msg``."""
    if level is not None:
        key = str(level).strip().lower()
        if key in _LEVEL_ALIASES:
            return _LEVEL_ALIASES[key]
    return infer_severity(msg)


def _ensure_history(nav: Any, maxlen: int = DEFAULT_HISTORY_MAXLEN) -> collections.deque:
    """Lazily initialize and return ``nav._toast_history`` as a bounded deque."""
    hist = getattr(nav, "_toast_history", None)
    if isinstance(hist, collections.deque):
        return hist
    new_hist: collections.deque = collections.deque(maxlen=max(1, int(maxlen)))
    if hist:
        try:
            for item in hist:
                new_hist.append(item)
        except TypeError:
            pass
    setattr(nav, "_toast_history", new_hist)
    return new_hist


def _mark_dirty(nav: Any) -> None:
    fn = getattr(nav, "mark_dirty", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


def record_status(
    nav: Any,
    msg: str,
    level: Optional[str] = None,
    maxlen: int = DEFAULT_HISTORY_MAXLEN,
) -> Dict[str, Any]:
    """Record a status toast in ``nav._toast_history`` and update active toast fields."""
    text = str(msg or "")
    lvl = normalize_level(level, text)
    now_wall = time.time()
    now_mono = time.monotonic()
    entry: Dict[str, Any] = {
        "ts": now_wall,
        "mono": now_mono,
        "wall": time.strftime("%H:%M:%S", time.localtime(now_wall)),
        "level": lvl,
        "msg": text,
    }
    hist = _ensure_history(nav, maxlen=maxlen)
    hist.append(entry)
    nav.status_message = text
    nav.status_time = now_mono
    nav._status_level = lvl
    _mark_dirty(nav)
    return entry


def get_history(nav: Any) -> List[Dict[str, Any]]:
    """Return recorded toast entries oldest-first."""
    hist = getattr(nav, "_toast_history", None)
    if not hist:
        return []
    return list(hist)


def clear_history(nav: Any) -> None:
    """Clear the toast history ring buffer on ``nav``."""
    hist = getattr(nav, "_toast_history", None)
    if isinstance(hist, collections.deque):
        hist.clear()
    elif hist is not None:
        setattr(nav, "_toast_history", collections.deque(maxlen=DEFAULT_HISTORY_MAXLEN))
    nav._toast_log_idx = 0
    nav._toast_log_scroll = 0
    _mark_dirty(nav)


def format_status_badge(nav: Any, ttl: float = DEFAULT_TOAST_TTL) -> str:
    """Render the active footer toast color-coded by severity, or '' if expired."""
    msg = getattr(nav, "status_message", "") or ""
    if not msg:
        return ""
    try:
        status_time = float(getattr(nav, "status_time", 0.0) or 0.0)
    except (TypeError, ValueError):
        status_time = 0.0
    level = normalize_level(getattr(nav, "_status_level", None), msg)
    base_ttl = float(ttl)
    if base_ttl <= 0.0:
        return ""
    effective_ttl = (
        base_ttl * (ERR_TOAST_TTL / DEFAULT_TOAST_TTL)
        if level == "err"
        else base_ttl
    )
    if (time.monotonic() - status_time) >= effective_ttl:
        return ""
    ansi_col, icon, _tag = _LEVEL_STYLE.get(level, _LEVEL_STYLE["info"])
    return f"{ansi_col}{icon} {msg}\x1b[0m  \x1b[2m│\x1b[0m  "


# ---------------------------------------------------------------------------
# Activity Log Drawer Modal
# ---------------------------------------------------------------------------


def open_log(nav: Any) -> None:
    """Open the Activity Log Drawer modal."""
    nav._toast_log_open = True
    nav._toast_log_idx = 0
    nav._toast_log_scroll = 0
    nav._toast_log_notice = ""
    _mark_dirty(nav)


def close_log(nav: Any) -> None:
    """Close the Activity Log Drawer modal."""
    nav._toast_log_open = False
    nav._toast_log_notice = ""
    _mark_dirty(nav)


def is_open(nav: Any) -> bool:
    """Return True when the Activity Log Drawer modal is open."""
    return bool(getattr(nav, "_toast_log_open", False))


def _modal_geometry(draw_w: int, draw_h: int) -> Tuple[int, int, int, int, int]:
    """Compute (start_x, start_y, modal_w, modal_h, body_h) for the drawer."""
    w = max(24, int(draw_w or 80))
    h = max(10, int(draw_h or 24))
    modal_w = min(max(56, w - 6), 96)
    modal_w = min(modal_w, max(24, w - 2))
    body_h = max(3, min(16, h - 8))
    # Rows: top border (1) + body (body_h) + separator (1) + footer (1) + bottom border (1)
    modal_h = body_h + 4
    start_x = max(1, (w - modal_w) // 2)
    start_y = max(1, (h - modal_h) // 2)
    return start_x, start_y, modal_w, modal_h, body_h


def _format_entry_plain(entry: Dict[str, Any]) -> str:
    wall = entry.get("wall") or "--:--:--"
    lvl = str(entry.get("level") or "info").upper()
    msg = str(entry.get("msg") or "")
    return f"[{wall}] [{lvl}] {msg}"


def _copy_text(nav: Any, text: str) -> bool:
    """Copy ``text`` to clipboard via nav hook or system clipboard tools."""
    hook = getattr(nav, "_copy_text_to_clipboard", None)
    if callable(hook):
        try:
            return bool(hook(text))
        except Exception:
            pass
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["pbcopy"]):
        if shutil.which(cmd[0]):
            try:
                proc = subprocess.run(
                    cmd,
                    input=text.encode("utf-8"),
                    capture_output=True,
                    timeout=2.0,
                    check=False,
                )
                if proc.returncode == 0:
                    return True
            except Exception:
                pass
    return False


def _sync_scroll(nav: Any, n_entries: int, body_h: int) -> Tuple[int, int]:
    """Clamp selection index and adjust scroll offset to keep it visible."""
    if n_entries <= 0:
        nav._toast_log_idx = 0
        nav._toast_log_scroll = 0
        return 0, 0
    idx = int(getattr(nav, "_toast_log_idx", 0) or 0)
    idx = max(0, min(idx, n_entries - 1))
    scroll = int(getattr(nav, "_toast_log_scroll", 0) or 0)
    max_scroll = max(0, n_entries - body_h)
    scroll = max(0, min(scroll, max_scroll))
    if idx < scroll:
        scroll = idx
    elif idx >= scroll + body_h:
        scroll = idx - body_h + 1
    nav._toast_log_idx = idx
    nav._toast_log_scroll = scroll
    return idx, scroll


def handle_key(nav: Any, key: str) -> bool:
    """Handle keyboard input when the Activity Log Drawer is open."""
    if not is_open(nav):
        return False

    if key in ("\x1b", "q", "Q", "\x03", "\x04", "\x11"):
        close_log(nav)
        return True

    entries = list(reversed(get_history(nav)))
    n = len(entries)
    layout = getattr(nav, "layout", None) or {}
    _, _, _, _, body_h = _modal_geometry(
        int(layout.get("draw_w", 100) or 100),
        int(layout.get("draw_h", 30) or 30),
    )
    idx, _ = _sync_scroll(nav, n, body_h)

    if key in ("j", "DOWN", "\x1b[B"):
        if n > 0:
            nav._toast_log_idx = min(n - 1, idx + 1)
            _sync_scroll(nav, n, body_h)
        _mark_dirty(nav)
        return True

    if key in ("k", "UP", "\x1b[A"):
        if n > 0:
            nav._toast_log_idx = max(0, idx - 1)
            _sync_scroll(nav, n, body_h)
        _mark_dirty(nav)
        return True

    if key in ("g", "HOME", "\x1b[H"):
        nav._toast_log_idx = 0
        _sync_scroll(nav, n, body_h)
        _mark_dirty(nav)
        return True

    if key in ("G", "END", "\x1b[F"):
        if n > 0:
            nav._toast_log_idx = n - 1
            _sync_scroll(nav, n, body_h)
        _mark_dirty(nav)
        return True

    if key == "c":
        clear_history(nav)
        nav._toast_log_notice = "cleared"
        _mark_dirty(nav)
        return True

    if key in ("y", "Y"):
        if n == 0:
            nav._toast_log_notice = "empty"
            _mark_dirty(nav)
            return True
        if key == "Y":
            payload = "\n".join(_format_entry_plain(e) for e in entries)
            ok = _copy_text(nav, payload)
            nav._toast_log_notice = f"copied {n}" if ok else "copy failed"
        else:
            payload = _format_entry_plain(entries[idx])
            ok = _copy_text(nav, payload)
            nav._toast_log_notice = "copied" if ok else "copy failed"
        _mark_dirty(nav)
        return True

    return True


def handle_mouse(nav: Any, btn: int, x: int, y: int, is_press: bool) -> bool:
    """Handle mouse events (1-based SGR coordinates) when the Activity Log Drawer is open."""
    if not is_open(nav):
        return False

    entries = list(reversed(get_history(nav)))
    n = len(entries)
    layout = getattr(nav, "layout", None) or {}
    draw_w = int(layout.get("draw_w", 100) or 100)
    draw_h = int(layout.get("draw_h", 30) or 30)
    start_x, start_y, modal_w, modal_h, body_h = _modal_geometry(draw_w, draw_h)
    idx, scroll = _sync_scroll(nav, n, body_h)

    is_wheel = bool(btn & 64) or (64 <= btn <= 95)
    if is_wheel:
        wheel_dir = btn & 3
        if n > 0:
            if wheel_dir == 0:
                nav._toast_log_idx = max(0, idx - 1)
            elif wheel_dir == 1:
                nav._toast_log_idx = min(n - 1, idx + 1)
            _sync_scroll(nav, n, body_h)
        _mark_dirty(nav)
        return True

    if not is_press:
        return True

    # SGR coordinates are 1-based; rendered modal starts at (start_x + 1, start_y + 1).
    box_x1 = start_x + 1
    box_x2 = start_x + modal_w
    box_y1 = start_y + 1
    box_y2 = start_y + modal_h

    if x < box_x1 or x > box_x2 or y < box_y1 or y > box_y2:
        close_log(nav)
        return True

    body_y1 = box_y1 + 1
    body_y2 = body_y1 + body_h - 1
    if body_y1 <= y <= body_y2 and n > 0:
        row_off = y - body_y1
        target = scroll + row_off
        if 0 <= target < n:
            nav._toast_log_idx = target
            _sync_scroll(nav, n, body_h)
            _mark_dirty(nav)
        return True

    footer_y = box_y2 - 1
    if y == footer_y:
        rel_x = x - box_x1
        if 15 <= rel_x <= 25:
            handle_key(nav, "c")
        elif 26 <= rel_x <= 36:
            handle_key(nav, "y")
        elif rel_x >= modal_w - 18:
            close_log(nav)
        return True

    return True


def render_overlay(
    nav: Any,
    draw_w: int,
    draw_h: int,
    base_lines: Optional[List[str]] = None,
) -> List[str]:
    """Render the Activity Log Drawer modal overlay matching tree_navigator.py style."""
    w = max(24, int(draw_w or 80))
    h = max(10, int(draw_h or 24))
    out = list(base_lines) if base_lines is not None else [" " * w for _ in range(h)]
    while len(out) < h:
        out.append(" " * w)

    if not is_open(nav):
        return out

    start_x, start_y, modal_w, _modal_h, body_h = _modal_geometry(w, h)
    inner_w = modal_w - 2
    entries = list(reversed(get_history(nav)))
    n = len(entries)
    idx, scroll = _sync_scroll(nav, n, body_h)

    def _box_row(content: str) -> str:
        vis_w = get_visible_width(content)
        if vis_w > inner_w:
            content = truncate_ansi(content, inner_w)
            vis_w = get_visible_width(content)
        pad = max(0, inner_w - vis_w)
        return f"│{content}{' ' * pad}│"

    notice = getattr(nav, "_toast_log_notice", "") or ""
    notice_tag = f" \x1b[32m({notice})\x1b[0m" if notice else ""
    scroll_tag = f" \x1b[2m[{scroll + 1}-{min(n, scroll + body_h)}/{n}]\x1b[0m" if n > body_h else ""
    title_txt = f" 📜 Activity Log ({n}){scroll_tag}{notice_tag} "
    title_vis = get_visible_width(title_txt)
    if title_vis > inner_w - 2:
        title_txt = truncate_ansi(title_txt, max(8, inner_w - 2))
        title_vis = get_visible_width(title_txt)
    fill_l = max(1, (inner_w - title_vis) // 2)
    fill_r = max(1, inner_w - title_vis - fill_l)

    modal_rows: List[str] = [f"╭{'─' * fill_l}{title_txt}{'─' * fill_r}╮"]

    if n == 0:
        modal_rows.append(_box_row("  \x1b[2m(no activity recorded yet)\x1b[0m"))
        for _ in range(body_h - 1):
            modal_rows.append(_box_row(""))
    else:
        for row_i in range(body_h):
            e_idx = scroll + row_i
            if e_idx >= n:
                modal_rows.append(_box_row(""))
                continue
            e = entries[e_idx]
            lvl = normalize_level(e.get("level"), e.get("msg", ""))
            ansi_col, _icon, tag = _LEVEL_STYLE.get(lvl, _LEVEL_STYLE["info"])
            wall = str(e.get("wall") or "--:--:--")[:8]
            msg_clean = str(e.get("msg") or "").replace("\n", " ")
            prefix_vis = 2 + 8 + 1 + 5 + 2  # "❯ HH:MM:SS [TAG] "
            max_msg = max(8, inner_w - prefix_vis - 1)
            if len(msg_clean) > max_msg:
                msg_clean = msg_clean[: max(1, max_msg - 1)] + "…"
            if e_idx == idx:
                line = (
                    f" \x1b[1;33m❯\x1b[0m \x1b[2m{wall}\x1b[0m "
                    f"{ansi_col}[{tag}]\x1b[0m \x1b[1;37m{msg_clean}\x1b[0m"
                )
            else:
                line = (
                    f"   \x1b[2m{wall}\x1b[0m "
                    f"{ansi_col}[{tag}]\x1b[0m \x1b[38;5;250m{msg_clean}\x1b[0m"
                )
            modal_rows.append(_box_row(line))

    modal_rows.extend([
        _box_row(" " + "─" * max(1, inner_w - 2)),
        _box_row(
            " \x1b[1;33m[j/k]\x1b[0m Scroll  "
            "\x1b[1;31m[c]\x1b[0m Clear  "
            "\x1b[1;36m[y/Y]\x1b[0m Copy  "
            "\x1b[2m[q/Esc] Close\x1b[0m"
        ),
        f"╰{'─' * inner_w}╯",
    ])

    for i, row in enumerate(modal_rows):
        r_idx = start_y + i
        if 0 <= r_idx < len(out):
            out[r_idx] = (" " * start_x) + f"\x1b[48;2;20;28;44;1;37m{row}\x1b[0m"
    return out


# ---------------------------------------------------------------------------
# Top-Bar Crash Pill Helper
# ---------------------------------------------------------------------------


def count_crashed_sessions(nav: Any) -> int:
    """Safely count crashed/restorable sessions without blocking."""
    try:
        getter = getattr(nav, "_get_restorable_sessions_cached", None)
        if callable(getter):
            items = getter()
            if isinstance(items, (list, tuple)):
                return len(items)
    except Exception:
        pass

    try:
        cache = getattr(nav, "_restores_cache", None)
        if isinstance(cache, dict):
            items = cache.get("items")
            if isinstance(items, (list, tuple)):
                return len(items)
    except Exception:
        pass

    return 0


def format_crash_pill(nav: Any) -> Tuple[str, int]:
    """Return ``(ansi_pill_str, count)``; silent ``('', 0)`` when 0 crashed."""
    cnt = count_crashed_sessions(nav)
    if cnt <= 0:
        return "", 0
    return f"\x1b[1;37;41m [{cnt} crashed] \x1b[0m ", cnt


def jump_to_crashed(nav: Any) -> bool:
    """Navigate Col 1 to the Restores/Diagnostics header or open the restore modal."""
    try:
        if hasattr(nav, "domain"):
            nav.domain = 0
        if hasattr(nav, "active_col"):
            nav.active_col = 0

        exp = getattr(nav, "_col1_expanded_headers", None)
        if isinstance(exp, set):
            exp.add("restores:local")
        else:
            nav._col1_expanded_headers = {"restores:local"}

        get_c1 = getattr(nav, "_get_col1_items", None)
        if callable(get_c1):
            items = get_c1() or []
            for preferred in (("restores_hdr", "restore_item"), ("diagnostics_hdr",)):
                for i, item in enumerate(items):
                    if isinstance(item, dict) and item.get("type") in preferred:
                        nav.col1_idx = i
                        _mark_dirty(nav)
                        return True

        open_res = getattr(nav, "action_open_resurrect_modal", None)
        if callable(open_res):
            open_res()
            _mark_dirty(nav)
            return True
    except Exception:
        return False

    return False
