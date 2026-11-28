#!/usr/bin/env python3
"""agent_screen_delta.py — Layer 0 Terminal Activity & Work Delta Sensor.

Tracks terminal readback deltas, streaming cadence, settled durations,
and detects interactive input prompts vs streaming work vs stalled loops.
"""

from __future__ import annotations

import collections
import hashlib
import os
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

ANSI_REGEX = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def clean_ansi(text: str) -> str:
    """Remove ANSI escape sequences from terminal capture."""
    return ANSI_REGEX.sub("", text)


class SessionDeltaTracker:
    """In-memory rolling delta tracker for active agent sessions."""

    def __init__(self, history_len: int = 10) -> None:
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._history_len = history_len

    def update(self, session_key: str, raw_text: str) -> Dict[str, Any]:
        """Update tracker with fresh raw pane readback and return activity assessment."""
        now = time.time()
        cleaned = clean_ansi(raw_text).rstrip()
        content_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]

        rec = self._sessions.get(session_key)
        if not rec:
            rec = {
                "first_seen_ts": now,
                "last_change_ts": now,
                "last_hash": content_hash,
                "last_length": len(cleaned),
                "hash_history": collections.deque(maxlen=self._history_len),
                "unchanged_cycles": 0,
            }
            rec["hash_history"].append(content_hash)
            self._sessions[session_key] = rec
            return {
                "state": "STREAMING",
                "settled_ms": 0,
                "is_new": True,
                "delta_lines": len(cleaned.splitlines()),
                "hash": content_hash,
            }

        # Check if text changed
        if content_hash != rec["last_hash"]:
            delta_len = len(cleaned) - rec["last_length"]
            rec["last_change_ts"] = now
            rec["last_hash"] = content_hash
            rec["last_length"] = len(cleaned)
            rec["hash_history"].append(content_hash)
            rec["unchanged_cycles"] = 0
            return {
                "state": "STREAMING",
                "settled_ms": 0,
                "is_new": False,
                "delta_bytes": delta_len,
                "hash": content_hash,
            }

        # Content is unchanged
        rec["unchanged_cycles"] += 1
        settled_sec = now - rec["last_change_ts"]
        settled_ms = int(settled_sec * 1000)

        # Detect loop thrashing (repeating hash patterns)
        history = list(rec["hash_history"])
        is_looping = len(history) >= 4 and len(set(history[-4:])) <= 2

        # Check for error cycles in recent text
        error_indicators = ("error", "traceback", "failed", "exception", "cannot find", "not found")
        recent_lower = cleaned[-2000:].lower()
        has_errors = any(err in recent_lower for err in error_indicators)

        # Check for interactive prompt markers at end of screen
        last_lines = [l.strip() for l in cleaned.splitlines() if l.strip()][-6:]
        tail_text = "\n".join(last_lines)
        prompt_markers = [
            r"\?\s*$",
            r":\s*$",
            r"\[y/n\]",
            r"\[\d+\.\.\d+\]",
            r"\bselect\b",
            r"\bchoose\b",
            r"\bproceed\b",
            r"\(recommended\)",
            r"user-approval",
            r"user input",
            r"/grill-me",
        ]
        has_prompt = any(re.search(pat, tail_text, re.IGNORECASE) for pat in prompt_markers)

        # Classify activity state
        if settled_ms < 150:
            state = "STREAMING"
        elif has_prompt:
            state = "INPUT_SETTLED"
        elif is_looping or (has_errors and settled_sec >= 8.0):
            state = "STALLED"
        elif settled_sec >= 12.0:
            state = "STALLED"
        else:
            state = "WORKING"

        return {
            "state": state,
            "settled_ms": settled_ms,
            "settled_sec": round(settled_sec, 2),
            "has_prompt": has_prompt,
            "has_errors": has_errors,
            "is_looping": is_looping,
            "hash": content_hash,
            "tail_text": tail_text,
        }

    def clear(self, session_key: Optional[str] = None) -> None:
        if session_key:
            self._sessions.pop(session_key, None)
        else:
            self._sessions.clear()


_GLOBAL_TRACKER = SessionDeltaTracker()


def capture_tmux_pane_readback(session: str, socket: str = "agy", lines: int = 60) -> Optional[str]:
    """Capture trailing screen lines from a tmux session pane."""
    cmd = ["tmux"]
    if socket:
        sock_path = socket if os.path.isabs(socket) else None
        if not sock_path:
            cand = os.path.expanduser(f"~/.config/tmux/sockets/{socket}")
            if os.path.exists(cand):
                sock_path = cand
        if sock_path:
            cmd.extend(["-S", sock_path])
    cmd.extend(["capture-pane", "-p", "-t", session, "-S", f"-{lines}"])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0)
        if res.returncode == 0:
            return res.stdout
    except Exception:
        pass
    return None


def analyze_pane_activity(session: str, socket: str = "agy", raw_text: Optional[str] = None) -> Dict[str, Any]:
    """Analyze activity & work delta for a session pane.

    Returns dict with:
      - 'state': 'STREAMING' | 'INPUT_SETTLED' | 'STALLED' | 'WORKING' | 'UNAVAILABLE'
      - 'settled_ms': int
      - 'has_prompt': bool
      - 'raw_readback': str
      - 'cleaned_readback': str
      - 'tail_text': str
    """
    if raw_text is None:
        raw_text = capture_tmux_pane_readback(session, socket=socket)
    if raw_text is None:
        return {"state": "UNAVAILABLE", "settled_ms": 0, "raw_readback": "", "cleaned_readback": ""}

    session_key = f"{socket}/{session}"
    delta = _GLOBAL_TRACKER.update(session_key, raw_text)
    delta["raw_readback"] = raw_text
    delta["cleaned_readback"] = clean_ansi(raw_text).rstrip()
    delta["session"] = session
    delta["socket"] = socket
    return delta
