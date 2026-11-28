"""Harness-aware gate detection & 1-key attention triage for trix_mux.

Pure, zero-side-effect helpers for classifying tmux pane tails across
agy, claude, muse, and pi interactive gates, formatting compact activity
pills, sorting attention-mode rows, and building safe quick-approve
send-keys payloads.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

ANSI_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
SPINNER_CHARS = frozenset("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")

_SELECT_TOKENS = (
    "↑/↓ navigate",
    "↑/↓ to navigate",
    "enter select",
    "enter to select",
    "esc skip",
    "ctrl+r review",
)

_APPROVE_TOKENS = (
    "run command?",
    "approve",
    "allow once",
    "allow always",
    "allow this",
    "allow command",
    "allow tool",
    "allow?",
    "[y/n]",
    "(y/n)",
)

_ALLOW_GATE_RE = re.compile(r"(?:^|[\s\[(])allow(?:\s|$|\?|:|\])")

_CONFIRM_TOKENS = (
    "press enter",
    "confirm?",
    "continue?",
    "waiting for",
)

_ERROR_TOKENS = (
    "traceback (most recent",
    "panic:",
    "error:",
    "exception:",
    "failed!",
)

_RUN_TOKENS = (
    "esc to cancel",
    "thinking",
    "working",
    "running",
    "streaming",
)

_TAIL_SCAN_LINES = 8


def _strip_ansi(line: str) -> str:
    """Strip ANSI escape sequences and surrounding whitespace from a line."""
    if "\x1b" in line:
        line = ANSI_RE.sub("", line)
    return line.replace("\r", "").strip()


def _row_key(row: Dict[str, Any]) -> Tuple[str, str, str]:
    """Return the canonical (node, socket, pane_id) key for a mux row."""
    return (
        row.get("node", "local") or "local",
        row.get("socket", "default") or "default",
        row.get("pane_id", "") or "",
    )


def classify_pane_tail(
    tail_lines: Sequence[str],
    *,
    is_dead: bool = False,
) -> Tuple[str, str]:
    """Classify the last ~8 non-empty ANSI-stripped lines of a pane tail.

    Returns ``(state, reason)`` where ``state`` is ``"ERR" | "WAIT" | "RUN" | ""``
    and ``reason`` is a short badge suffix (e.g. ``"select"``, ``"approve"``,
    ``"confirm"``, or ``""``). Dead or empty panes return ``("", "")``.
    Priority order: ``WAIT`` and ``ERR`` take precedence over ``RUN``.
    """
    if is_dead or not tail_lines:
        return ("", "")

    recent: List[str] = []
    for raw in reversed(tail_lines):
        clean = _strip_ansi(raw)
        if clean:
            recent.append(clean)
            if len(recent) >= _TAIL_SCAN_LINES:
                break
    if not recent:
        return ("", "")

    recent.reverse()
    joined_low = "\n".join(recent).lower()
    bottom_4_low = "\n".join(recent[-4:]).lower()
    bottom_3 = recent[-3:]
    bottom_3_low = "\n".join(bottom_3).lower()

    # 1. Interactive gates (WAIT) — highest priority so active prompts
    #    (even if "esc to cancel" or an earlier error is also visible) surface.
    if any(tok in joined_low for tok in _SELECT_TOKENS):
        return ("WAIT", "select")

    if any(tok in bottom_4_low for tok in _APPROVE_TOKENS) or _ALLOW_GATE_RE.search(bottom_4_low):
        return ("WAIT", "approve")

    if any(tok in bottom_4_low for tok in _CONFIRM_TOKENS):
        return ("WAIT", "confirm")

    # 2. Error indicators (ERR) — take precedence over RUN.
    if any(tok in joined_low for tok in _ERROR_TOKENS):
        return ("ERR", "")

    # 3. Running indicators (RUN) — spinners or active status tokens near bottom.
    if any(ch in SPINNER_CHARS for line in bottom_3 for ch in line) or any(
        tok in bottom_3_low for tok in _RUN_TOKENS
    ):
        return ("RUN", "")

    return ("", "")


def format_activity_pill(has_unread: bool, state: str, reason: str = "") -> str:
    """Format a compact ANSI activity badge with optional unread indicator."""
    dot = "\x1b[1;36m●\x1b[0m " if has_unread else ""
    label = f"{state}:{reason}" if (state and reason) else state
    if state == "ERR":
        pill = f"\x1b[1;31m{label}\x1b[0m "
    elif state == "WAIT":
        pill = f"\x1b[1;33m{label}\x1b[0m "
    elif state == "RUN":
        pill = f"\x1b[32m{label}\x1b[0m "
    else:
        pill = ""
    return f"{dot}{pill}"


def sort_attention_rows(
    rows: List[Dict[str, Any]],
    card_states: Dict[Tuple[str, str, str], str],
    unread_keys: set,
    pinned_keys: set,
) -> List[Dict[str, Any]]:
    """Stable priority sort for attention-only (!) mode.

    Order: WAIT (0) > ERR (1) > unread (2) > pinned (3) > other (4).
    """
    if not rows:
        return []

    def _priority(row: Dict[str, Any]) -> int:
        rk = _row_key(row)
        state = card_states.get(rk, "")
        if state == "WAIT":
            return 0
        if state == "ERR":
            return 1
        if rk in unread_keys:
            return 2
        if rk in pinned_keys:
            return 3
        return 4

    return sorted(rows, key=_priority)


def quick_approve_payload(state: str, reason: str) -> Optional[Tuple[str, ...]]:
    """Return a safe tmux send-keys key tuple for WAIT cards, else None.

    - ``select`` / ``confirm`` (or generic WAIT) -> ``("Enter",)``
    - ``approve`` -> ``("y", "Enter")``
    - Any non-``WAIT`` state -> ``None`` (safe no-op)
    """
    if state != "WAIT":
        return None
    if reason == "approve":
        return ("y", "Enter")
    return ("Enter",)
