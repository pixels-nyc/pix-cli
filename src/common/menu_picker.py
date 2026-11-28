#!/usr/bin/env python3
"""Shared curses filter picker for PiX OS waybar-menu TUIs.

One idiom for audio/battery/bluetooth (and later menus): a filterable
row list with live status header, arrow navigation, Enter to select,
single-key actions, q/Esc to quit. Extracts the pattern proven in the
remote CLI and stylus radial pickers, plus the CSI-arrow fallback for
terminals whose terminfo does not map cursor sequences.
"""

from __future__ import annotations

import curses
from typing import Callable, List, Optional


def tui_filter(query: str, rows: List[str]) -> List[int]:
    """Filter rows with case-insensitive matching."""
    if not query:
        return list(range(len(rows)))
    q = query.lower()
    return [i for i, r in enumerate(rows) if q in r.lower()]


class MenuPicker:
    """Filterable curses picker with action keys.

    rows_fn() returns (rows, annotations, header_lines) fresh each
    frame so the view stays live. on_select(idx) runs on Enter.
    actions maps single keys to on_action(key, idx_or_None) handlers;
    a handler returning "quit" exits the loop.
    """

    def __init__(self, title: str, rows_fn: Callable[[], tuple],
                 on_select: Optional[Callable[[int], Optional[str]]] = None,
                 actions: Optional[dict] = None,
                 help_text: str = ""):
        self.title = title
        self.rows_fn = rows_fn
        self.on_select = on_select
        self.actions = actions or {}
        self.help_text = help_text or "type to filter, Enter selects, q quits"

    def run(self) -> Optional[int]:
        return curses.wrapper(self._run)

    def _run(self, stdscr) -> Optional[int]:
        stdscr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        query: List[str] = []
        cur, top = 0, 0
        last = None
        while True:
            rows, show, header = self.rows_fn()
            show = show or []
            header = header or []
            text = "".join(query)
            idxs = tui_filter(text, rows)
            if text != last:
                cur, top, last = 0, 0, text
            cur = min(cur, max(0, len(idxs) - 1))
            stdscr.clear()
            h, w = stdscr.getmaxyx()
            stdscr.addnstr(0, 0, f" {self.title}", w - 1, curses.A_BOLD)
            base = 1
            for hl in header[: max(0, h - 5)]:
                stdscr.addnstr(base, 0, f"  {hl}", w - 1)
                base += 1
            per = max(1, h - base - 3)
            if cur < top:
                top = cur
            if cur >= top + per:
                top = cur - per + 1
            for i in range(per):
                at = top + i
                if at >= len(idxs):
                    break
                attr = curses.A_REVERSE if at == cur else curses.A_NORMAL
                marker = "> " if at == cur else "  "
                line = marker + rows[idxs[at]]
                if idxs[at] < len(show) and show[idxs[at]]:
                    line += "  " + show[idxs[at]]
                stdscr.addnstr(base + i, 0, line, w - 1, attr)
            if not idxs:
                stdscr.addnstr(base, 0, "  (nothing to show)", w - 1, curses.A_DIM)
            stdscr.addnstr(h - 2, 0, f"/{text} ({len(idxs)}/{len(rows)})", w - 1)
            stdscr.addnstr(h - 1, 0, self.help_text, w - 1, curses.A_DIM)
            stdscr.refresh()
            ch = stdscr.getch()
            if ch == 27:
                ch = self._resolve_escape(stdscr)
            if ch == curses.KEY_UP:
                cur = (cur - 1) % len(idxs) if idxs else 0
            elif ch == curses.KEY_DOWN:
                cur = (cur + 1) % len(idxs) if idxs else 0
            elif ch in (curses.KEY_ENTER, 10, 13):
                if idxs and self.on_select:
                    if self.on_select(idxs[cur]) == "quit":
                        return idxs[cur]
                elif idxs:
                    return idxs[cur]
            elif ch == 27:
                if query:
                    query = []
                else:
                    return None
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                query = query[:-1]
            elif ch == 21:
                query = []
            elif ch == ord("q") and not query:
                return None
            elif ch in (9, ord("\t")) or (32 <= ch <= 126):
                key = "\t" if ch in (9, ord("\t")) else chr(ch)
                if key in self.actions:
                    result = self.actions[key](idxs[cur] if idxs else None)
                    if result == "quit":
                        return idxs[cur] if idxs else None
                    if (isinstance(result, tuple) and len(result) == 2
                            and result[0] == "suspend"):
                        self._suspend(stdscr, result[1])
                elif key != "\t":
                    query.append(key)

    @staticmethod
    def _suspend(stdscr, cmd):
        """Suspend curses, run an interactive command, then resume.

        Actions return ("suspend", [argv...]) to drill down into
        another fullscreen TUI (e.g. trix) and come back.
        """
        import subprocess
        curses.def_prog_mode()
        curses.endwin()
        try:
            subprocess.run(cmd)
        finally:
            stdscr.refresh()
            curses.reset_prog_mode()
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    @staticmethod
    def _resolve_escape(stdscr):
        """Map a raw ESC byte to an arrow key when CSI bytes follow.

        Returns KEY_UP/KEY_DOWN for ESC [ A/B, KEY_LEFT/KEY_RIGHT for
        ESC [ D/C, else 27 (lone ESC). Never blocks.
        """
        stdscr.nodelay(True)
        try:
            first = stdscr.getch()
            if first != ord("["):
                if first != -1:
                    curses.ungetch(first)
                return 27
            second = stdscr.getch()
            if second == ord("A"):
                return curses.KEY_UP
            if second == ord("B"):
                return curses.KEY_DOWN
            if second == ord("C"):
                return curses.KEY_RIGHT
            if second == ord("D"):
                return curses.KEY_LEFT
            if second != -1:
                curses.ungetch(second)
            curses.ungetch(first)
            return 27
        finally:
            stdscr.nodelay(False)
