#!/usr/bin/env python3
"""pane_drawer.py — Live Agent Pane Peek, Stall Detection & 1-Key Action Drawer (#3).

Provides headless-testable tmux/harness tail capture, stall detection
(interactive y/n prompts, approval gates, idle timeout), 1-key remediation
actions (approve, deny, inject, attach, restore), and a Space-triggered
curses overlay drawer shared across all PiX OS TUIs.
"""

from __future__ import annotations

import curses
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .tui_shell import is_compact_layout, render_responsive_footer

try:
    from .tui import BoxedModal, ScrollableViewer
except Exception:  # pragma: no cover - standalone fallback
    BoxedModal = None  # type: ignore[assignment]
    ScrollableViewer = None  # type: ignore[assignment]


@dataclass
class PanePeekState:
    """Snapshot state of a peeked agent/tmux pane."""

    session_name: str
    socket: Optional[str] = None
    lines: int = 40
    tail_text: str = ""
    live: bool = False
    stalled: bool = False
    stall_reason: str = ""
    idle_secs: float = 0.0
    captured_at: float = 0.0
    error: str = ""
    scroll: int = 0


# Patterns checked against the trailing non-empty lines of pane output.
_YN_PROMPT_RE = re.compile(
    r"(\[y/n\]|\[n/y\]|\(y/n\)|\(yes/no\)|\[yes/no\]|\by/n\s*\??\s*$|\byes/no\s*\??\s*$)",
    re.IGNORECASE,
)
_APPROVAL_GATE_RE = re.compile(
    r"(approve|allow\s+(this|tool|command|execution|once|always)|"
    r"do\s+you\s+want\s+to\s+(proceed|continue|run|allow|apply)|"
    r"proceed\s*\?|continue\s*\?|confirm\s*\?|"
    r"press\s+enter\s+to\s+continue|awaiting\s+human|"
    r"human\s+approval|grant\s+permission|waiting\s+for\s+(approval|input|confirmation))",
    re.IGNORECASE,
)
_AUTH_PROMPT_RE = re.compile(
    r"(\[sudo\]\s*password|enter\s+passphrase|password\s*:\s*$)",
    re.IGNORECASE,
)


def _resolve_tmux_base(socket: Optional[str] = None) -> List[str]:
    if not socket:
        return ["tmux"]
    sock_str = str(socket).strip()
    if not sock_str:
        return ["tmux"]
    if "/" not in sock_str:
        candidate = Path.home() / ".config" / "tmux" / "sockets" / sock_str
        if candidate.exists():
            return ["tmux", "-S", str(candidate)]
    return ["tmux", "-S", sock_str]


def detect_pane_stall(
    tail_text: str,
    idle_secs: float = 0.0,
    *,
    idle_threshold_secs: float = 120.0,
) -> Tuple[bool, str]:
    """Detect whether a pane is stalled on an interactive prompt, approval gate, or idle timeout.

    Returns ``(is_stalled, reason)``.
    """
    non_empty = [ln.strip() for ln in (tail_text or "").splitlines() if ln.strip()]
    tail_window = non_empty[-8:] if non_empty else []

    for line in reversed(tail_window):
        if _YN_PROMPT_RE.search(line):
            return True, "interactive_prompt: y/n confirmation"
        if _AUTH_PROMPT_RE.search(line):
            return True, "auth_prompt: waiting for credentials"
        if _APPROVAL_GATE_RE.search(line):
            return True, f"approval_gate: {line[:60]}"

    if float(idle_secs or 0.0) > float(idle_threshold_secs):
        return True, f"idle>{int(idle_threshold_secs)}s ({int(idle_secs)}s)"

    return False, ""


def capture_pane_tail(
    session_name: str,
    socket: Optional[str] = None,
    lines: int = 40,
    *,
    idle_secs: float = 0.0,
    work_item: Any = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Capture the trailing lines of a live tmux/harness pane gracefully.

    Wraps ``tmux capture-pane`` (or ``work.aggregator.peek_harness_output`` when
    ``work_item`` is supplied without an explicit ``session_name``). Never raises.
    """
    n_lines = max(10, int(lines or 40))
    sess = (session_name or "").strip()

    if not sess and work_item is not None:
        try:
            from work.aggregator import peek_harness_output

            peek = peek_harness_output(work_item, lines=n_lines)
            output = str(peek.get("output") or "")
            live = bool(peek.get("live"))
            stalled, reason = detect_pane_stall(output, idle_secs=idle_secs)
            return {
                "ok": True,
                "session": str(peek.get("session") or ""),
                "socket": socket,
                "live": live,
                "output": output,
                "lines": output.splitlines(),
                "stalled": stalled,
                "stall_reason": reason,
                "error": "",
            }
        except Exception as exc:
            return {
                "ok": False,
                "session": "",
                "socket": socket,
                "live": False,
                "output": "",
                "lines": [],
                "stalled": False,
                "stall_reason": "",
                "error": f"peek_harness_output failed: {exc}",
            }

    if not sess:
        return {
            "ok": False,
            "session": "",
            "socket": socket,
            "live": False,
            "output": "",
            "lines": [],
            "stalled": False,
            "stall_reason": "",
            "error": "No session name provided",
        }

    tmux_base = _resolve_tmux_base(socket)
    cmd = [*tmux_base, "capture-pane", "-p", "-t", sess, "-S", f"-{n_lines}"]
    run = runner or subprocess.run
    try:
        proc = run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if getattr(proc, "returncode", 1) == 0:
            output = (getattr(proc, "stdout", "") or "").rstrip()
            stalled, reason = detect_pane_stall(output, idle_secs=idle_secs)
            return {
                "ok": True,
                "session": sess,
                "socket": socket,
                "live": True,
                "output": output or "(empty tmux pane)",
                "lines": (output or "(empty tmux pane)").splitlines(),
                "stalled": stalled,
                "stall_reason": reason,
                "error": "",
            }
        err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "tmux capture-pane failed").strip()
        return {
            "ok": False,
            "session": sess,
            "socket": socket,
            "live": False,
            "output": "",
            "lines": [],
            "stalled": False,
            "stall_reason": "",
            "error": err,
        }
    except Exception as exc:
        return {
            "ok": False,
            "session": sess,
            "socket": socket,
            "live": False,
            "output": "",
            "lines": [],
            "stalled": False,
            "stall_reason": "",
            "error": str(exc),
        }


_ACTION_ALIASES = {
    "y": "approve",
    "approve": "approve",
    "n": "deny",
    "deny": "deny",
    "i": "inject",
    "inject": "inject",
    "a": "attach",
    "attach": "attach",
    "r": "restore",
    "restore": "restore",
}


def send_pane_action(
    session_name: str,
    action: str,
    text: str = "",
    socket: Optional[str] = None,
    *,
    runner: Optional[Callable[..., Any]] = None,
    work_item: Any = None,
) -> Tuple[bool, str]:
    """Execute a 1-key remediation action on a tmux/harness pane.

    Supported actions:
    - ``approve`` (``y``): send ``y`` + Enter
    - ``deny`` (``n``): send ``n`` + Enter
    - ``inject`` (``i``): send ``text`` + Enter
    - ``attach`` (``a``): switch tmux client (if inside ``$TMUX``) or return attach command
    - ``restore`` (``r``): invoke ``restore <session>`` or ``tmux respawn-pane``
    """
    sess = (session_name or "").strip()
    if not sess:
        return False, "No session name provided"

    norm = _ACTION_ALIASES.get((action or "").strip().lower(), "")
    if not norm:
        return False, f"Unknown pane action: {action!r}"

    tmux_base = _resolve_tmux_base(socket)
    run = runner or subprocess.run

    if norm == "approve":
        cmd = [*tmux_base, "send-keys", "-t", sess, "y", "Enter"]
        ok_msg = f"Approved (sent 'y') to {sess}"
    elif norm == "deny":
        cmd = [*tmux_base, "send-keys", "-t", sess, "n", "Enter"]
        ok_msg = f"Denied (sent 'n') to {sess}"
    elif norm == "inject":
        payload = (text or "").strip()
        if not payload:
            return False, "Empty injection text"
        if work_item is not None and runner is None:
            try:
                from work.aggregator import inject_harness_prompt

                return inject_harness_prompt(work_item, payload)
            except Exception:
                pass
        cmd = [*tmux_base, "send-keys", "-t", sess, payload, "Enter"]
        ok_msg = f"Injected prompt into {sess}"
    elif norm == "attach":
        if os.environ.get("TMUX"):
            cmd = [*tmux_base, "switch-client", "-t", sess]
            ok_msg = f"Switched tmux client to {sess}"
        else:
            attach_cmd = " ".join([*tmux_base, "attach-session", "-t", sess])
            return True, attach_cmd
    elif norm == "restore":
        restore_bin = shutil.which("restore")
        if restore_bin:
            cmd = [restore_bin, sess]
        else:
            cmd = [*tmux_base, "respawn-pane", "-k", "-t", sess]
        ok_msg = f"Restored session {sess}"
    else:  # pragma: no cover - defensive
        return False, f"Unsupported action: {norm}"

    try:
        proc = run(cmd, capture_output=True, text=True, timeout=5)
        if getattr(proc, "returncode", 1) == 0:
            return True, ok_msg
        err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or f"{norm} failed").strip()
        return False, err
    except Exception as exc:
        return False, str(exc)


def _safe_color(pair_id: int, use_color: bool) -> int:
    if not use_color:
        return 0
    try:
        return curses.color_pair(pair_id)
    except Exception:
        return 0


def _draw_drawer_frame(
    stdscr: Any, y: int, x: int, h: int, w: int, title: str, border_attr: int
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


def _inline_inject_prompt(stdscr: Any, y: int, x: int, width: int) -> Optional[str]:
    """Minimal curses inline prompt for [i] Inject when no prompt_fn is provided."""
    buf: List[str] = []
    prefix = "Inject> "
    inner = max(1, width - len(prefix))
    while True:
        try:
            display = (prefix + "".join(buf)[-inner:]).ljust(width)[:width]
            stdscr.addnstr(y, x, display, width, curses.A_REVERSE)
            stdscr.refresh()
            ch = stdscr.getch()
        except Exception:
            return None
        if ch in (-1, 27):
            return None
        if ch in (10, 13, curses.KEY_ENTER):
            return "".join(buf).strip() or None
        if ch in (curses.KEY_BACKSPACE, 127, 8):
            if buf:
                buf.pop()
        elif 32 <= ch <= 126:
            buf.append(chr(ch))


DRAWER_BUTTONS = [
    ("y", "Approve", "Appr"),
    ("n", "Deny", "Deny"),
    ("i", "Inject", "Inj"),
    ("a", "Attach", "Att"),
    ("r", "Restore", "Rest"),
    ("Esc", "Close", "Cls"),
]


def open_pane_drawer(
    stdscr: Any,
    session_name: str,
    title: str = "",
    socket: Optional[str] = None,
    *,
    lines: int = 40,
    idle_secs: float = 0.0,
    capture_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    action_fn: Optional[Callable[..., Tuple[bool, str]]] = None,
    prompt_fn: Optional[Callable[[Any, str], Optional[str]]] = None,
    has_color: Optional[bool] = None,
) -> Optional[str]:
    """Space-triggered curses overlay drawer showing live pane tail, stall badge, and 1-key actions.

    Returns the last action executed (e.g. ``"approve"``, ``"deny"``, ``"inject"``,
    ``"attach"``, ``"restore"``) or ``None`` if closed without acting.
    """
    cap = capture_fn or capture_pane_tail
    act = action_fn or send_pane_action

    if has_color is None:
        try:
            use_color = bool(curses.has_colors())
        except Exception:
            use_color = False
    else:
        use_color = bool(has_color)

    state = PanePeekState(
        session_name=session_name,
        socket=socket,
        lines=lines,
        idle_secs=idle_secs,
    )
    status_msg = ""
    last_action: Optional[str] = None

    def _refresh_tail() -> None:
        res = cap(session_name, socket=socket, lines=lines)
        state.captured_at = time.monotonic()
        state.live = bool(res.get("live"))
        state.error = str(res.get("error") or "")
        state.tail_text = str(res.get("output") or state.error or "(no output)")
        stalled = res.get("stalled")
        reason = str(res.get("stall_reason") or "")
        if stalled is None:
            stalled, reason = detect_pane_stall(state.tail_text, idle_secs=idle_secs)
        state.stalled = bool(stalled)
        state.stall_reason = reason

    _refresh_tail()

    while True:
        try:
            h, w = stdscr.getmaxyx()
        except Exception:
            h, w = 24, 80

        compact = is_compact_layout(h, w)
        box_w = max(24, w - 2)
        box_h = max(8, min(h - 2, max(10, int(h * 0.7))))
        start_y = max(0, h - box_h - 1)
        start_x = max(0, (w - box_w) // 2)
        inner_w = max(1, box_w - 4)

        badge = (
            f"⚠ STALLED: {state.stall_reason}"
            if state.stalled
            else ("● LIVE" if state.live else "■ OFFLINE")
        )
        header_title = f"{title or session_name} │ {badge}"
        border_pair = 3 if state.stalled else (2 if state.live else 4)
        border_attr = _safe_color(border_pair, use_color) | curses.A_BOLD
        _draw_drawer_frame(stdscr, start_y, start_x, box_h, box_w, header_title[: box_w - 4], border_attr)

        # Tail viewport
        view_top = start_y + 1
        view_h = max(1, box_h - 4)
        tail_lines = state.tail_text.splitlines() or ["(empty)"]
        max_scroll = max(0, len(tail_lines) - view_h)
        if state.scroll == 0 and max_scroll > 0:
            # Default to bottom of tail
            view_start = max_scroll
        else:
            state.scroll = max(0, min(state.scroll, max_scroll))
            view_start = max_scroll - state.scroll

        for row_i in range(view_h):
            line_idx = view_start + row_i
            txt = tail_lines[line_idx] if 0 <= line_idx < len(tail_lines) else ""
            try:
                stdscr.addnstr(view_top + row_i, start_x + 2, txt[:inner_w].ljust(inner_w), inner_w, curses.A_NORMAL)
            except Exception:
                pass

        if ScrollableViewer is not None and len(tail_lines) > view_h:
            ScrollableViewer.draw_scrollbar(
                stdscr, start_x + box_w - 2, view_top, view_top + view_h, view_start, len(tail_lines)
            )

        # Status line inside drawer
        status_y = start_y + box_h - 3
        if status_msg:
            try:
                stdscr.addnstr(
                    status_y,
                    start_x + 2,
                    status_msg[:inner_w].ljust(inner_w),
                    inner_w,
                    _safe_color(1, use_color) | curses.A_BOLD,
                )
            except Exception:
                pass

        # Action footer bar
        footer_y = start_y + box_h - 2
        footer_line = render_responsive_footer(
            None, footer_y, DRAWER_BUTTONS, compact=compact, max_x=inner_w + 1
        )
        try:
            stdscr.addnstr(footer_y, start_x + 2, footer_line[:inner_w].ljust(inner_w), inner_w, curses.A_DIM)
            stdscr.refresh()
        except Exception:
            pass

        try:
            ch = stdscr.getch()
        except Exception:
            return last_action

        if ch in (-1, 27, ord("q"), ord(" ")):
            return last_action
        elif ch in (curses.KEY_UP, ord("k")):
            state.scroll = min(max_scroll, state.scroll + 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            state.scroll = max(0, state.scroll - 1)
        elif ch == ord("y"):
            ok, msg = act(session_name, "approve", "", socket=socket)
            status_msg = msg
            if ok:
                last_action = "approve"
            _refresh_tail()
        elif ch == ord("n"):
            ok, msg = act(session_name, "deny", "", socket=socket)
            status_msg = msg
            if ok:
                last_action = "deny"
            _refresh_tail()
        elif ch == ord("i"):
            if prompt_fn is not None:
                injected = prompt_fn(stdscr, "Inject prompt")
            else:
                injected = _inline_inject_prompt(stdscr, status_y, start_x + 2, inner_w)
            if injected:
                ok, msg = act(session_name, "inject", injected, socket=socket)
                status_msg = msg
                if ok:
                    last_action = "inject"
                _refresh_tail()
        elif ch == ord("a"):
            return "attach"
        elif ch == ord("r"):
            ok, msg = act(session_name, "restore", "", socket=socket)
            status_msg = msg
            if ok:
                last_action = "restore"
            _refresh_tail()
        elif ch == ord("R"):
            _refresh_tail()
            status_msg = "Refreshed pane tail"
