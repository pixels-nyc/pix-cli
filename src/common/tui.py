#!/usr/bin/env python3
"""Shared Curses TUI Toolkit & Architecture Framework for PiX OS.

Provides zero-dependency reusable terminal UI building blocks:
- ThemePalette: ANSI 16-color setup and theme.json synchronization.
- GlyphEngine: Universal Unicode glyphs with Nerd Font opt-in (PIXOS_NERD_FONTS=1).
- DualPaneLayout: Responsive 45/55 geometry and active glowing border divider.
- BoxedModal: Centered modal alerts, forms, and dialogs.
- ScrollableViewer: Virtual scroll canvas with scrollbars and bound clamping.
- KeymapHud: Floating cheatsheet modal overlay.
- BaseBoard: Lifecycle management, resize guards, and heartbeat loop.
- TuiCurses & TuiLine: Drop-in enhanced superset for PiX OS CLI tools.
"""

from __future__ import annotations

import curses
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple, Union


class ThemePalette:
    """Manages curses color pairs with ANSI 16-color palette and custom theme overrides."""

    DEFAULT_THEME_PATH = Path.home() / ".config" / "system-menus" / "theme.json"
    _CUBE_LEVELS = (0, 95, 135, 175, 215, 255)

    @classmethod
    def load_theme_state(cls, theme_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
        """Load active theme state from theme.json with safe defaults."""
        path = Path(theme_path) if theme_path is not None else cls.DEFAULT_THEME_PATH
        data: Dict[str, Any] = {}
        try:
            if path.is_file():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
        except Exception:
            data = {}

        theme_name = str(data.get("theme") or "Flexoki Dark")
        accent_color = str(data.get("accent_color") or "#4385be")
        icon_style = data.get("icon_style")
        if "is_dark" in data and isinstance(data["is_dark"], bool):
            is_dark = data["is_dark"]
        else:
            lowered = theme_name.lower()
            is_dark = not any(tok in lowered for tok in ("light", "latte", "dawn", "day", "paper", "snow"))

        return {
            "theme": theme_name,
            "accent_color": accent_color,
            "icon_style": icon_style,
            "is_dark": is_dark,
        }

    @classmethod
    def hex_to_xterm256(cls, hex_color: str) -> int:
        """Map a #RGB or #RRGGBB hex color to the nearest xterm-256 color index."""
        s = (hex_color or "").strip().lstrip("#")
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) != 6:
            return curses.COLOR_CYAN
        try:
            r = int(s[0:2], 16)
            g = int(s[2:4], 16)
            b = int(s[4:6], 16)
        except ValueError:
            return curses.COLOR_CYAN

        def _nearest_cube(val: int) -> Tuple[int, int]:
            best_i = min(range(6), key=lambda i: abs(cls._CUBE_LEVELS[i] - val))
            return best_i, cls._CUBE_LEVELS[best_i]

        ri, cr = _nearest_cube(r)
        gi, cg = _nearest_cube(g)
        bi, cb = _nearest_cube(b)
        cube_idx = 16 + 36 * ri + 6 * gi + bi
        cube_dist = (r - cr) ** 2 + (g - cg) ** 2 + (b - cb) ** 2

        avg = (r + g + b) / 3.0
        gray_i = max(0, min(23, round((avg - 8.0) / 10.0)))
        gray_val = 8 + 10 * gray_i
        gray_idx = 232 + gray_i
        gray_dist = (r - gray_val) ** 2 + (g - gray_val) ** 2 + (b - gray_val) ** 2

        return gray_idx if gray_dist < cube_dist else cube_idx

    @classmethod
    def setup_colors(cls, theme_path: Optional[Union[str, Path]] = None) -> bool:
        if not curses.has_colors():
            return False
        try:
            curses.start_color()
            curses.use_default_colors()
            # 1: Active accent (xterm-256 when supported, else Cyan)
            fg_primary = curses.COLOR_CYAN
            if getattr(curses, "COLORS", 0) >= 256:
                state = cls.load_theme_state(theme_path=theme_path)
                fg_primary = cls.hex_to_xterm256(state.get("accent_color", "#4385be"))
            curses.init_pair(1, fg_primary, -1)
            # 2: Green (success / completed / live)
            curses.init_pair(2, curses.COLOR_GREEN, -1)
            # 3: Yellow (warning / medium prio / grabbed)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            # 4: Red (error / high prio / dead)
            curses.init_pair(4, curses.COLOR_RED, -1)
            # 5: Magenta (active badge / visual selection)
            curses.init_pair(5, curses.COLOR_MAGENTA, -1)
            # 6: Blue / Dim (subtle metadata / inactive)
            curses.init_pair(6, curses.COLOR_BLUE, -1)
            return True
        except Exception:
            return False


class GlyphEngine:
    """Universal Unicode glyph repository with optional Nerd Font enhancements."""

    UNICODE_GLYPHS = {
        "check": "✔",
        "pending": "○",
        "in_progress": "◐",
        "live": "●",
        "dead": "■",
        "idle": "💤",
        "arrow_right": "▸",
        "arrow_down": "▾",
        "calendar": "📅",
        "tag": "🏷",
        "location": "📍",
        "bolt": "⚡",
        "bot": "🤖",
        "profile": "󰀄",
        "tree": "🌳",
        "box_checked": "[✓]",
        "box_empty": "[ ]",
        "warning": "⚠",
        "grabbed": "✊",
    }

    NERD_FONT_GLYPHS = {
        "check": "󰄲",
        "pending": "󰄱",
        "in_progress": "󰚩",
        "live": "󰐥",
        "dead": "󰅖",
        "idle": "󰒲",
        "arrow_right": "󰅂",
        "arrow_down": "󰅌",
        "calendar": "󰃭",
        "tag": "󰈚",
        "location": "󰍎",
        "bolt": "󱐋",
        "bot": "󰚩",
        "profile": "󰀄",
        "tree": "󰔱",
        "box_checked": "󰄲",
        "box_empty": "󰄱",
        "warning": "󰀪",
        "grabbed": "󰍀",
    }

    @classmethod
    def is_nerd_fonts_enabled(cls, theme_path: Optional[Union[str, Path]] = None) -> bool:
        if "PIXOS_NERD_FONTS" in os.environ:
            return os.environ["PIXOS_NERD_FONTS"].lower() in ("1", "true", "yes", "on")
        state = ThemePalette.load_theme_state(theme_path=theme_path)
        return state.get("icon_style") == "nerd"

    @classmethod
    def get(cls, name: str, default: str = "") -> str:
        if cls.is_nerd_fonts_enabled():
            return cls.NERD_FONT_GLYPHS.get(name, cls.UNICODE_GLYPHS.get(name, default or name))
        return cls.UNICODE_GLYPHS.get(name, default or name)


class DualPaneLayout:
    """Computes responsive dual-pane geometry and renders border dividers."""

    @staticmethod
    def calculate(w: int, min_split_w: int = 100, left_ratio: float = 0.45) -> Tuple[bool, int, int, int]:
        """Returns (is_dual_pane, left_w, right_x, right_w)."""
        if w < min_split_w:
            return (False, w - 1, 0, 0)
        left_w = int(w * left_ratio)
        right_x = left_w + 1
        right_w = max(0, (w - 1) - right_x)
        return (True, left_w, right_x, right_w)

    @staticmethod
    def draw_divider(stdscr: Any, left_w: int, start_y: int, end_y: int,
                     is_active: bool = False, has_color: bool = False):
        attr = (curses.color_pair(1) | curses.A_BOLD) if (has_color and is_active) else curses.A_DIM
        for y in range(start_y, end_y):
            try:
                stdscr.addnstr(y, left_w, "│", 1, attr)
            except Exception:
                pass


class BoxedModal:
    """Helper for rendering centered boxed modal frames and alert dialogs."""

    @staticmethod
    def draw_frame(stdscr: Any, y: int, x: int, h: int, w: int,
                   title: str = "", border_attr: int = 0) -> None:
        try:
            top_title = f" {title} " if title else ""
            fill_len = max(0, w - 2 - len(top_title))
            top_str = "┌" + top_title + ("─" * fill_len) + "┐"
            stdscr.addnstr(y, x, top_str[:w], w, border_attr)
            for r in range(1, h - 1):
                stdscr.addnstr(y + r, x, "│" + (" " * max(0, w - 2)) + "│", w, border_attr)
            bot_str = "└" + ("─" * max(0, w - 2)) + "┘"
            stdscr.addnstr(y + h - 1, x, bot_str[:w], w, border_attr)
        except Exception:
            pass

    @classmethod
    def alert_small_window(cls, stdscr: Any, w: int, h: int,
                           min_w: int = 60, min_h: int = 14, has_color: bool = False) -> None:
        box_w = min(w - 2, 54)
        box_h = 7
        start_y = max(0, (h - box_h) // 2)
        start_x = max(0, (w - box_w) // 2)
        attr = (curses.color_pair(4) | curses.A_BOLD) if has_color else curses.A_BOLD
        cls.draw_frame(stdscr, start_y, start_x, box_h, box_w, title="⚠ Window Too Small", border_attr=attr)
        try:
            msg1 = f"Current: {w}x{h}  │  Min Required: {min_w}x{min_h}"
            msg2 = "Please resize your terminal window..."
            stdscr.addnstr(start_y + 2, start_x + max(1, (box_w - len(msg1)) // 2), msg1, box_w - 2, curses.A_NORMAL)
            stdscr.addnstr(start_y + 3, start_x + max(1, (box_w - len(msg2)) // 2), msg2, box_w - 2, curses.A_DIM)
        except Exception:
            pass


class ScrollableViewer:
    """Virtual scroll canvas managing viewport bounds and scrollbar indicators."""

    @staticmethod
    def clamp_scroll(scroll: int, total_lines: int, view_height: int) -> int:
        max_scroll = max(0, total_lines - view_height)
        return max(0, min(scroll, max_scroll))

    @staticmethod
    def draw_scrollbar(stdscr: Any, x: int, start_y: int, end_y: int,
                       scroll: int, total_lines: int) -> None:
        height = end_y - start_y
        if height <= 0 or total_lines <= height:
            return
        pct = int((scroll / max(1, total_lines - height)) * 100)
        try:
            stdscr.addnstr(start_y, x, "▲", 1, curses.A_DIM)
            stdscr.addnstr(end_y - 1, x, "▼", 1, curses.A_DIM)
            mid_y = start_y + 1 + int((scroll / max(1, total_lines)) * (height - 2))
            mid_y = max(start_y + 1, min(end_y - 2, mid_y))
            stdscr.addnstr(mid_y, x, "█", 1, curses.A_BOLD)
        except Exception:
            pass


class KeymapHud:
    """Context-aware floating cheatsheet modal overlay."""

    @staticmethod
    def show(stdscr: Any, lines: List[Tuple[str, str]], title: str = "⌨ Keyboard Cheatsheet",
             has_color: bool = True) -> None:
        h, w = stdscr.getmaxyx()
        box_w = min(74, w - 4)
        box_h = max(8, min(len(lines) + 4, h - 4))
        if box_w < 30 or box_h < 6:
            return
        start_y = max(1, (h - box_h) // 2)
        start_x = max(1, (w - box_w) // 2)
        border_attr = (curses.color_pair(1) | curses.A_BOLD) if has_color else curses.A_BOLD
        BoxedModal.draw_frame(stdscr, start_y, start_x, box_h, box_w, title=title, border_attr=border_attr)

        mid_col = start_x + (box_w // 2)
        for idx, (col1, col2) in enumerate(lines):
            y = start_y + 1 + idx
            if y >= start_y + box_h - 2:
                break
            try:
                if col1:
                    stdscr.addnstr(y, start_x + 2, col1[:(box_w // 2 - 3)], box_w // 2 - 3, curses.A_NORMAL)
                if col2:
                    stdscr.addnstr(y, mid_col, col2[:(box_w // 2 - 3)], box_w // 2 - 3, curses.A_NORMAL)
            except Exception:
                pass

        foot = "Press any key to close"
        try:
            stdscr.addnstr(start_y + box_h - 2, start_x + max(2, (box_w - len(foot)) // 2), foot, len(foot), curses.A_DIM)
            stdscr.refresh()
            stdscr.getch()
        except Exception:
            pass


class TuiLine:
    """Non-curses fallback CLI line prompter."""

    def text(self, prompt: str, hidden: bool = False) -> Optional[str]:
        try:
            import getpass
            if hidden:
                return getpass.getpass(prompt + ": ")
            return input(prompt + ": ")
        except (EOFError, KeyboardInterrupt):
            return None

    def note(self, msg: str) -> None:
        print(msg)

    def pick(self, title: str, rows: List[str], help: str = "", annotations: Optional[Dict[int, str]] = None) -> Optional[int]:
        print(f"\n=== {title} ===")
        if help:
            print(help)
        for i, r in enumerate(rows):
            ann = f" ({annotations.get(i)})" if annotations and i in annotations else ""
            print(f"[{i + 1}] {r}{ann}")
        try:
            raw = input("Selection (Enter cancels): ")
            if not raw.strip():
                return None
            idx = int(raw.strip()) - 1
            if 0 <= idx < len(rows):
                return idx
            return None
        except (ValueError, EOFError, KeyboardInterrupt):
            return None


class TuiCurses(TuiLine):
    """Enhanced Curses TUI interface providing drop-in compatibility and modern aesthetics."""

    def __init__(self):
        super().__init__()

    def note(self, msg: str) -> None:
        def run(stdscr):
            ThemePalette.setup_colors()
            h, w = stdscr.getmaxyx()
            stdscr.clear()
            lines = msg.splitlines()
            for i, line in enumerate(lines[:h - 2]):
                try:
                    stdscr.addnstr(i, 0, line, w - 1)
                except curses.error:
                    pass
            try:
                stdscr.addnstr(h - 1, 0, "Press any key to close...", w - 1, curses.A_DIM)
            except curses.error:
                pass
            stdscr.refresh()
            stdscr.getch()
        try:
            curses.wrapper(run)
        except Exception:
            super().note(msg)
