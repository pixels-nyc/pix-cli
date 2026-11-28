#!/usr/bin/env python3
"""tui_shell.py — Shared Curses TUI Shell, Resilience & Cross-Surface Switcher.

Reusable UX & resilience primitives adopted across all 6 PiX OS TUIs
(`spawn`, `queue`, `tasks`, `plan`, `work`, `followup`):
- `configure_curses_escdelay`: eliminate the 1s ncurses ESC lag.
- `DoubleEscGuard`: prevent accidental quit when an unsaved draft exists.
- `AsyncProbeCache`: non-blocking stale-while-revalidate background cache.
- `is_compact_layout` & `render_responsive_footer`: compact/narrow terminal ergonomics.
- `SurfaceFocus`, `SURFACES`, `build_surface_jump_cmd`, `run_surface_switcher_modal`:
  cross-TUI focus handoff and Ctrl+G surface switcher modal.
"""

from __future__ import annotations

import curses
import json
import os
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from .tui import BoxedModal
except Exception:  # pragma: no cover - fallback when imported standalone
    BoxedModal = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# 1. Curses ESC Delay & Double-ESC Quit Guard (#9)
# ---------------------------------------------------------------------------

def configure_curses_escdelay(ms: int = 25) -> int:
    """Configure ncurses ESCDELAY safely before or during curses initialization.

    Sets both ``os.environ["ESCDELAY"]`` and ``curses.set_escdelay(ms)`` when
    available. Returns the clamped millisecond value.
    """
    clamped = max(0, int(ms))
    os.environ["ESCDELAY"] = str(clamped)
    if hasattr(curses, "set_escdelay"):
        try:
            curses.set_escdelay(clamped)
        except Exception:
            pass
    return clamped


class DoubleEscGuard:
    """Guards against accidental Esc-quit when an unsaved draft is present.

    First Esc with an unsaved draft arms the guard and returns a warning status.
    A second Esc within ``window_secs`` confirms quit.
    """

    PROMPT_MSG = "Unsaved draft — press Esc again to quit"

    def __init__(
        self,
        window_secs: float = 2.0,
        *,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.window_secs = max(0.0, float(window_secs))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._last_esc_ts: Optional[float] = None

    def reset(self) -> None:
        """Disarm any pending confirmation window."""
        self._last_esc_ts = None

    def is_armed(self) -> bool:
        """Return True if a first Esc was pressed within the active window."""
        if self._last_esc_ts is None:
            return False
        return (self._clock() - self._last_esc_ts) <= self.window_secs

    def handle_esc(self, has_unsaved_draft: bool) -> Tuple[bool, str]:
        """Process an Esc keypress.

        Returns ``(should_quit, status_msg)``.
        """
        if not has_unsaved_draft:
            self._last_esc_ts = None
            return True, ""

        now = self._clock()
        if self._last_esc_ts is not None and (now - self._last_esc_ts) <= self.window_secs:
            self._last_esc_ts = None
            return True, ""

        self._last_esc_ts = now
        return False, self.PROMPT_MSG


# ---------------------------------------------------------------------------
# 2. Non-Blocking Stale-While-Revalidate Probe Cache (#9)
# ---------------------------------------------------------------------------

@dataclass
class _CacheEntry:
    value: Any = None
    has_value: bool = False
    fetched_at: float = 0.0
    in_flight: bool = False
    error: Optional[str] = None
    done_event: Optional[threading.Event] = None


class AsyncProbeCache:
    """Thread-safe, non-blocking stale-while-revalidate cache for TUI probes.

    ``get(key, fetch_fn, ttl_secs=10.0, default=None)`` never blocks the UI
    thread on I/O: if a key is missing or stale, it triggers a daemon refresh
    thread and immediately returns the cached value (or ``default``).
    """

    def __init__(self, *, clock: Optional[Callable[[], float]] = None) -> None:
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: Dict[str, _CacheEntry] = {}

    def get(
        self,
        key: str,
        fetch_fn: Callable[[], Any],
        ttl_secs: float = 10.0,
        default: Any = None,
    ) -> Any:
        """Return cached value immediately; refresh asynchronously if stale."""
        now = self._clock()
        should_spawn = False
        result = default

        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _CacheEntry()
                self._entries[key] = entry

            if entry.has_value:
                result = entry.value

            is_stale = (not entry.has_value) or ((now - entry.fetched_at) >= max(0.0, float(ttl_secs)))
            if is_stale and not entry.in_flight:
                entry.in_flight = True
                entry.done_event = threading.Event()
                should_spawn = True

        if should_spawn:
            t = threading.Thread(
                target=self._run_refresh,
                args=(key, fetch_fn),
                name=f"tui-probe-{key}",
                daemon=True,
            )
            t.start()

        return result

    def _run_refresh(self, key: str, fetch_fn: Callable[[], Any]) -> None:
        val: Any = None
        err: Optional[str] = None
        ok = False
        try:
            val = fetch_fn()
            ok = True
        except Exception as exc:
            err = str(exc)

        done_ev: Optional[threading.Event] = None
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if ok:
                    entry.value = val
                    entry.has_value = True
                    entry.fetched_at = self._clock()
                    entry.error = None
                else:
                    entry.error = err
                entry.in_flight = False
                done_ev = entry.done_event
        if done_ev is not None:
            done_ev.set()

    def peek(self, key: str, default: Any = None) -> Any:
        """Read cached value without triggering a refresh."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.has_value:
                return entry.value
            return default

    def last_error(self, key: str) -> Optional[str]:
        """Return the last refresh error for ``key``, if any."""
        with self._lock:
            entry = self._entries.get(key)
            return entry.error if entry is not None else None

    def is_refreshing(self, key: str) -> bool:
        """Return True if a background refresh is currently running for ``key``."""
        with self._lock:
            entry = self._entries.get(key)
            return bool(entry and entry.in_flight)

    def invalidate(self, key: Optional[str] = None) -> None:
        """Mark one key (or all keys) stale so the next ``get`` refreshes."""
        with self._lock:
            if key is None:
                for entry in self._entries.values():
                    entry.fetched_at = 0.0
            else:
                entry = self._entries.get(key)
                if entry is not None:
                    entry.fetched_at = 0.0

    def wait_for(self, key: str, timeout: float = 2.0) -> bool:
        """Wait for an in-flight refresh of ``key`` to finish (useful in tests)."""
        with self._lock:
            entry = self._entries.get(key)
            ev = entry.done_event if entry is not None else None
        if ev is None:
            return True
        return ev.wait(timeout=timeout)


# ---------------------------------------------------------------------------
# 3. Responsive Layout & Footer Rendering (#9)
# ---------------------------------------------------------------------------

def is_compact_layout(max_y: int, max_x: int) -> bool:
    """Return True when terminal dimensions require compact single-pane layout."""
    return max_x < 90 or max_y < 24


def _format_button_token(button: Any, compact: bool) -> str:
    if isinstance(button, str):
        return button.strip()
    if isinstance(button, (tuple, list)):
        if len(button) >= 3:
            key, label, short_label = button[0], button[1], button[2]
            lbl = short_label if compact else label
            return f"[{key}]{lbl}" if compact else f"[{key}] {lbl}"
        if len(button) == 2:
            key, label = button[0], button[1]
            if compact:
                short = str(label).split()[0][:6] if label else ""
                return f"[{key}]{short}" if short else f"[{key}]"
            return f"[{key}] {label}"
        if len(button) == 1:
            return f"[{button[0]}]"
    return str(button)


def render_responsive_footer(
    win: Any,
    y: int,
    buttons: Sequence[Any],
    compact: bool = False,
    *,
    max_x: Optional[int] = None,
    attr: int = 0,
) -> str:
    """Render a keybind footer bar that degrades cleanly on narrow terminals.

    Accepts ``buttons`` as strings (``"[q] Quit"``), 2-tuples ``(key, label)``,
    or 3-tuples ``(key, label, compact_label)``. Returns the rendered string.
    """
    width = max_x
    if width is None and win is not None and hasattr(win, "getmaxyx"):
        try:
            _, width = win.getmaxyx()
        except Exception:
            width = 80
    if width is None or width <= 0:
        width = 80

    avail = max(1, width - 1)
    sep = " " if compact else "  "
    tokens = [_format_button_token(b, compact) for b in buttons]
    tokens = [t for t in tokens if t]

    parts: List[str] = []
    used = 0
    for tok in tokens:
        needed = len(tok) + (len(sep) if parts else 0)
        if used + needed > avail:
            if not parts:
                parts.append(tok[:avail])
            break
        parts.append(tok)
        used += needed

    line = sep.join(parts)
    if win is not None:
        try:
            padded = line.ljust(avail)[:avail]
            win.addnstr(y, 0, padded, avail, attr or curses.A_DIM)
        except Exception:
            pass
    return line


# ---------------------------------------------------------------------------
# 4. Cross-TUI Focus Protocol & Surface Switcher Modal (#2)
# ---------------------------------------------------------------------------

@dataclass
class SurfaceFocus:
    """Structured cross-TUI focus payload passed between PiX OS surfaces."""

    domain: str = ""
    item_id: str = ""
    task_id: Optional[int] = None
    wt_slug: str = ""
    plan_path: str = ""
    session_name: str = ""
    draft: str = ""

    def is_empty(self) -> bool:
        return not any(
            [
                self.domain,
                self.item_id,
                self.task_id is not None,
                self.wt_slug,
                self.plan_path,
                self.session_name,
                self.draft,
            ]
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def format_focus_arg(focus: Optional[SurfaceFocus]) -> str:
    """Serialize a ``SurfaceFocus`` into a compact CLI ``--focus`` argument."""
    if focus is None or focus.is_empty():
        return ""

    head = ""
    if focus.domain or focus.item_id:
        head = f"{focus.domain}:{focus.item_id}"

    extras: List[Tuple[str, str]] = []
    if focus.task_id is not None:
        extras.append(("task_id", str(focus.task_id)))
    if focus.wt_slug:
        extras.append(("wt_slug", focus.wt_slug))
    if focus.plan_path:
        extras.append(("plan_path", focus.plan_path))
    if focus.session_name:
        extras.append(("session_name", focus.session_name))
    if focus.draft:
        extras.append(("draft", focus.draft))

    if not extras:
        return head
    query = urllib.parse.urlencode(extras)
    return f"{head}?{query}" if head else f"?{query}"


def parse_focus_arg(raw: str) -> Optional[SurfaceFocus]:
    """Parse a ``--focus`` CLI argument back into a ``SurfaceFocus``."""
    s = (raw or "").strip()
    if not s:
        return None

    # Support JSON payload format as well
    if s.startswith("{") and s.endswith("}"):
        try:
            data = json.loads(s)
            if isinstance(data, dict):
                tid_raw = data.get("task_id")
                tid = int(tid_raw) if tid_raw is not None and str(tid_raw).lstrip("-").isdigit() else None
                focus = SurfaceFocus(
                    domain=str(data.get("domain") or ""),
                    item_id=str(data.get("item_id") or ""),
                    task_id=tid,
                    wt_slug=str(data.get("wt_slug") or ""),
                    plan_path=str(data.get("plan_path") or ""),
                    session_name=str(data.get("session_name") or ""),
                    draft=str(data.get("draft") or ""),
                )
                return None if focus.is_empty() else focus
        except Exception:
            return None

    head, sep, query = s.partition("?")
    domain = ""
    item_id = ""
    if head:
        if ":" in head:
            domain, item_id = head.split(":", 1)
        else:
            item_id = head

    params = urllib.parse.parse_qs(query, keep_blank_values=False) if sep else {}

    def _first(key: str) -> str:
        vals = params.get(key)
        return vals[0] if vals else ""

    tid_str = _first("task_id")
    task_id: Optional[int] = None
    if tid_str and tid_str.lstrip("-").isdigit():
        task_id = int(tid_str)

    focus = SurfaceFocus(
        domain=domain.strip(),
        item_id=item_id.strip(),
        task_id=task_id,
        wt_slug=_first("wt_slug"),
        plan_path=_first("plan_path"),
        session_name=_first("session_name"),
        draft=_first("draft"),
    )
    return None if focus.is_empty() else focus


SURFACES: Dict[str, Dict[str, Any]] = {
    "spawn": {
        "name": "spawn",
        "label": "Spawn Studio",
        "shortcut": "1",
        "cmd": ["spawn"],
        "description": "Prompt studio & agent launcher",
    },
    "queue": {
        "name": "queue",
        "label": "Spawn Queue",
        "shortcut": "2",
        "cmd": ["spawn", "queue"],
        "description": "Staged & running spawn queue",
    },
    "tasks": {
        "name": "tasks",
        "label": "Tasks Board",
        "shortcut": "3",
        "cmd": ["tasks"],
        "description": "Task backlog & sprint board",
    },
    "plan": {
        "name": "plan",
        "label": "Plan Workbench",
        "shortcut": "4",
        "cmd": ["plan"],
        "description": "Architectural plans & decomposition",
    },
    "work": {
        "name": "work",
        "label": "Work Hub",
        "shortcut": "5",
        "cmd": ["work"],
        "description": "Work orders & automation hub",
    },
    "followup": {
        "name": "followup",
        "label": "Followup Surface",
        "shortcut": "6",
        "cmd": ["followup"],
        "description": "Unified control surface & triage",
    },
}

_SURFACE_ALIASES = {
    "queue_tui": "queue",
    "spawn_queue": "queue",
    "task": "tasks",
}


def _resolve_surface_key(name: str) -> str:
    key = (name or "").strip().lower()
    key = _SURFACE_ALIASES.get(key, key)
    if key not in SURFACES:
        raise ValueError(f"Unknown PiX OS TUI surface: {name!r}")
    return key


def build_surface_jump_cmd(
    target_surface: str,
    focus: Optional[SurfaceFocus] = None,
) -> List[str]:
    """Build argv to jump to ``target_surface``, optionally forwarding ``focus``."""
    key = _resolve_surface_key(target_surface)
    cmd = list(SURFACES[key]["cmd"])
    encoded = format_focus_arg(focus)
    if encoded:
        cmd.extend(["--focus", encoded])
    return cmd


def _safe_color_pair(pair_id: int, has_color: bool) -> int:
    if not has_color:
        return 0
    try:
        return curses.color_pair(pair_id)
    except Exception:
        return 0


def _draw_box_fallback(
    stdscr: Any, y: int, x: int, h: int, w: int, title: str = "", border_attr: int = 0
) -> None:
    if BoxedModal is not None:
        BoxedModal.draw_frame(stdscr, y, x, h, w, title=title, border_attr=border_attr)
        return
    try:
        top_title = f" {title} " if title else ""
        fill = max(0, w - 2 - len(top_title))
        stdscr.addnstr(y, x, ("┌" + top_title + "─" * fill + "┐")[:w], w, border_attr)
        for r in range(1, h - 1):
            stdscr.addnstr(y + r, x, "│" + " " * max(0, w - 2) + "│", w, border_attr)
        stdscr.addnstr(y + h - 1, x, ("└" + "─" * max(0, w - 2) + "┘")[:w], w, border_attr)
    except Exception:
        pass


def run_surface_switcher_modal(
    stdscr: Any,
    current_surface: str,
    focus: Optional[SurfaceFocus] = None,
    *,
    has_color: Optional[bool] = None,
) -> Optional[str]:
    """Ctrl+G cross-TUI surface switcher modal.

    Allows arrow/j/k or number-key selection of target surface.
    Returns chosen surface name (key in ``SURFACES``) or ``None`` if cancelled.
    """
    surface_keys = list(SURFACES.keys())
    if not surface_keys:
        return None

    cur_norm = _SURFACE_ALIASES.get((current_surface or "").strip().lower(), (current_surface or "").strip().lower())
    selected = surface_keys.index(cur_norm) if cur_norm in surface_keys else 0

    if has_color is None:
        try:
            use_color = bool(curses.has_colors())
        except Exception:
            use_color = False
    else:
        use_color = bool(has_color)

    shortcut_map = {
        ord(str(SURFACES[k]["shortcut"])): k
        for k in surface_keys
        if SURFACES[k].get("shortcut")
    }

    while True:
        try:
            h, w = stdscr.getmaxyx()
        except Exception:
            h, w = 24, 80

        has_focus_line = focus is not None and not focus.is_empty()
        box_w = min(64, max(32, w - 4))
        box_h = min(len(surface_keys) + (6 if has_focus_line else 5), max(8, h - 2))
        start_y = max(0, (h - box_h) // 2)
        start_x = max(0, (w - box_w) // 2)

        border_attr = _safe_color_pair(1, use_color) | curses.A_BOLD
        _draw_box_fallback(
            stdscr,
            start_y,
            start_x,
            box_h,
            box_w,
            title="Switch Surface (Ctrl+G)",
            border_attr=border_attr,
        )

        row_y = start_y + 1
        inner_w = max(1, box_w - 4)
        if has_focus_line and focus is not None:
            ctx_parts = []
            if focus.domain or focus.item_id:
                ctx_parts.append(f"{focus.domain}:{focus.item_id}")
            if focus.wt_slug:
                ctx_parts.append(f"wt={focus.wt_slug}")
            if focus.session_name:
                ctx_parts.append(f"sess={focus.session_name}")
            ctx_str = "Focus: " + " · ".join(ctx_parts)
            try:
                stdscr.addnstr(row_y, start_x + 2, ctx_str[:inner_w], inner_w, _safe_color_pair(6, use_color) | curses.A_DIM)
            except Exception:
                pass
            row_y += 1

        for idx, key in enumerate(surface_keys):
            y_pos = row_y + idx
            if y_pos >= start_y + box_h - 2:
                break
            info = SURFACES[key]
            marker = "▸" if idx == selected else " "
            cur_badge = " ★" if key == cur_norm else ""
            line = f"{marker} [{info['shortcut']}] {info['label']:<16} {info['description']}{cur_badge}"
            if idx == selected:
                attr = (_safe_color_pair(1, use_color) | curses.A_REVERSE | curses.A_BOLD)
            elif key == cur_norm:
                attr = (_safe_color_pair(2, use_color) | curses.A_BOLD)
            else:
                attr = curses.A_NORMAL
            try:
                stdscr.addnstr(y_pos, start_x + 2, line[:inner_w].ljust(inner_w), inner_w, attr)
            except Exception:
                pass

        footer_txt = "[↑/↓] Move  [1-6/Enter] Jump  [Esc] Cancel"
        try:
            stdscr.addnstr(
                start_y + box_h - 2,
                start_x + 2,
                footer_txt[:inner_w],
                inner_w,
                curses.A_DIM,
            )
            stdscr.refresh()
        except Exception:
            pass

        try:
            ch = stdscr.getch()
        except Exception:
            return None

        if ch in (-1, 27, ord("q"), 7):  # EOF, Esc, q, Ctrl+G
            return None
        if ch in (curses.KEY_UP, ord("k")):
            selected = (selected - 1) % len(surface_keys)
        elif ch in (curses.KEY_DOWN, ord("j")):
            selected = (selected + 1) % len(surface_keys)
        elif ch in (10, 13, curses.KEY_ENTER):
            return surface_keys[selected]
        elif ch in shortcut_map:
            return shortcut_map[ch]
