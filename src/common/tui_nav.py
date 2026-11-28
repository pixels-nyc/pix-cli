#!/usr/bin/env python3
"""tui_nav.py — PiX OS shared TUI text-entry navigation library.

Single source of truth for line-editing behavior across all PiX OS TUIs
(spawn today; tasks, notes, plan, ... next). Import this instead of
hand-rolling cursor/word/escape handling per TUI.

Standard keymap
---------------
- Left/Right: one char (clamped).
- Ctrl+Left / Ctrl+Right, Alt+B / Alt+F: word jumps (alnum+underscore
  are word chars; punctuation/space are delimiters).
- Home / Ctrl+A: line start. End / Ctrl+E: line end.
- Up/Down, Ctrl+P / Ctrl+N: history callback (TUI supplies it).
- Ctrl+U: kill back to line start. Ctrl+W / Alt+Backspace: delete word
  left. Alt+D: delete word right.
- Ctrl+H (8) is Backspace (unix erase), matching existing TUI behavior.

Escape sequences (called with bytes AFTER the leading ESC, which the
caller's getch loop already consumed):
- Alt+key: [ord(key)] — b/f/d, and 127 for Alt+Backspace.
- Ctrl+Left: [91,49,59,53,68]; Ctrl+Right: [91,49,59,53,67].
- SS3 variants: [79,49,59,53,68] / [79,49,59,53,67].

Go/Rust ports: mirror the pure functions (is_word_char, word bounds,
resolve_escape) and the keymap table above; keep numeric codes identical.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

# Keycodes delivered straight to handle_key (not via ESC).
CTRL_LEFT_KEYS = frozenset({545, 544, 559, 526, 541})
CTRL_RIGHT_KEYS = frozenset({560, 554, 558, 531, 556})

# Escape tails (bytes AFTER the consumed ESC).
ALT_B = [98]
ALT_F = [102]
ALT_D = [100]
ALT_BACKSPACE = [127]
CTRL_LEFT_SEQ = [91, 49, 59, 53, 68]    # ESC [ 1 ; 5 D
CTRL_RIGHT_SEQ = [91, 49, 59, 53, 67]   # ESC [ 1 ; 5 C
CTRL_LEFT_SS3 = [79, 49, 59, 53, 68]
CTRL_RIGHT_SS3 = [79, 49, 59, 53, 67]


def is_word_char(ch: str) -> bool:
    """Word chars: alnum + underscore. Everything else delimits."""
    return ch.isalnum() or ch == "_"


def word_left(text: str, pos: int) -> int:
    """Word-jump left, clamped to 0. Never raises."""
    pos = max(0, min(pos, len(text)))
    while pos > 0 and not is_word_char(text[pos - 1]):
        pos -= 1
    while pos > 0 and is_word_char(text[pos - 1]):
        pos -= 1
    return pos


def word_right(text: str, pos: int) -> int:
    """Word-jump right, clamped to len(text). Never raises."""
    pos = max(0, min(pos, len(text)))
    n = len(text)
    while pos < n and not is_word_char(text[pos]):
        pos += 1
    while pos < n and is_word_char(text[pos]):
        pos += 1
    return pos


def delete_word_left(text: str, pos: int) -> Tuple[str, int]:
    """Delete the word left of pos. Returns (new_text, new_pos)."""
    pos = max(0, min(pos, len(text)))
    if pos == 0:
        return text, 0
    start = word_left(text, pos)
    return text[:start] + text[pos:], start


def delete_word_right(text: str, pos: int) -> Tuple[str, int]:
    """Delete the word right of pos. Returns (new_text, pos)."""
    pos = max(0, min(pos, len(text)))
    n = len(text)
    end = pos
    while end < n and not is_word_char(text[end]):
        end += 1
    while end < n and is_word_char(text[end]):
        end += 1
    return text[:pos] + text[end:], pos


def kill_to_start(text: str, pos: int) -> Tuple[str, int]:
    """Ctrl+U: kill back to line start. Returns (new_text, 0)."""
    pos = max(0, min(pos, len(text)))
    return text[pos:], 0


def resolve_escape(seq: List[int]) -> Optional[str]:
    """Map post-ESC bytes to an action name. None = not a nav key."""
    if seq == ALT_B:
        return "word_left"
    if seq == ALT_F:
        return "word_right"
    if seq == ALT_D:
        return "delete_word_right"
    if seq == ALT_BACKSPACE:
        return "delete_word_left"
    if seq in (CTRL_LEFT_SEQ, CTRL_LEFT_SS3):
        return "word_left"
    if seq in (CTRL_RIGHT_SEQ, CTRL_RIGHT_SS3):
        return "word_right"
    return None


@dataclass
class LineEditor:
    """Stateless-plus-callbacks line editor any TUI can embed.

    Holds (text, cursor) and applies the standard keymap. History and
    commit side-effects stay with the host TUI via callbacks.
    """

    text: str = ""
    cursor: int = 0
    on_history: Optional[Callable[[int], None]] = field(default=None, repr=False)
    on_change: Optional[Callable[[str], None]] = field(default=None, repr=False)

    def __post_init__(self):
        self.cursor = max(0, min(self.cursor, len(self.text)))

    def _changed(self):
        if self.on_change is not None:
            self.on_change(self.text)

    def insert(self, ch: str) -> None:
        self.text = self.text[: self.cursor] + ch + self.text[self.cursor :]
        self.cursor += len(ch)
        self._changed()

    def backspace(self) -> None:
        if self.cursor > 0:
            self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
            self.cursor -= 1
            self._changed()

    def delete(self) -> None:
        if self.cursor < len(self.text):
            self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
            self._changed()

    def handle_key(self, ch: int) -> Optional[str]:
        """Apply one direct keycode. Returns history hint, 'history±1', or None."""
        if ch in CTRL_LEFT_KEYS:
            self.cursor = word_left(self.text, self.cursor)
        elif ch in CTRL_RIGHT_KEYS:
            self.cursor = word_right(self.text, self.cursor)
        elif ch in (1,):  # Ctrl+A / Home
            self.cursor = 0
        elif ch in (5,):  # Ctrl+E / End
            self.cursor = len(self.text)
        elif ch == 21:  # Ctrl+U
            self.text, self.cursor = kill_to_start(self.text, self.cursor)
            self._changed()
        elif ch == 23:  # Ctrl+W
            self.text, self.cursor = delete_word_left(self.text, self.cursor)
            self._changed()
        elif ch in (16,):  # Ctrl+P
            return "history-1"
        elif ch in (14,):  # Ctrl+N
            return "history+1"
        return None

    def handle_escape(self, seq: List[int]) -> Optional[str]:
        """Apply one post-ESC sequence. Returns history hint or None."""
        action = resolve_escape(seq)
        if action == "word_left":
            self.cursor = word_left(self.text, self.cursor)
        elif action == "word_right":
            self.cursor = word_right(self.text, self.cursor)
        elif action == "delete_word_left":
            self.text, self.cursor = delete_word_left(self.text, self.cursor)
            self._changed()
        elif action == "delete_word_right":
            self.text, self.cursor = delete_word_right(self.text, self.cursor)
            self._changed()
        return None
