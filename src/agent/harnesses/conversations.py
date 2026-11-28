#!/usr/bin/env python3
"""Central conversation-id lookup for every harness (agy, muse, claude, ...).

Single entry point used by trix auth-switch (and anything else that resumes a
conversation). Policy: *fresh is the silent-fail mode*. A miss never raises and
never guesses (`--continue`); callers start fresh, and the miss is appended to
``$REAL_HOME/.local/state/pixos/conversation_misses.jsonl`` for per-harness
diagnosis (`conversation_misses(harness)` summarises).

Per-harness knowledge lives in ``agent.harnesses.flows.<harness>`` via
``HarnessFlow.resolve_conversation_id``; this module only dispatches + logs.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

_ALIASES = {"claude-code": "claude", "muse-code": "muse", "antigravity": "agy"}


def _home() -> str:
    return os.environ.get("REAL_HOME") or os.path.expanduser("~")


def miss_log_path() -> str:
    return os.path.join(_home(), ".local", "state", "pixos", "conversation_misses.jsonl")


def norm(harness: str) -> str:
    h = (harness or "").strip().lower()
    return _ALIASES.get(h, h)


def log_miss(harness: str, conv_id: Optional[str], reason: str, source: str = "") -> None:
    """Best-effort append; never raises."""
    try:
        path = miss_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": round(time.time(), 3), "harness": norm(harness),
               "id": conv_id or "", "reason": reason, "source": source}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def conversation_misses(harness: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        with open(miss_log_path(), encoding="utf-8") as fh:
            for line in fh.readlines()[-limit * 5:]:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if harness is None or rec.get("harness") == norm(harness):
                    out.append(rec)
    except OSError:
        pass
    return out[-limit:]


def _flow(harness: str):
    try:
        from agent.harnesses.flows import load_flow
        return load_flow(norm(harness), {})
    except Exception:
        return None


def resolve(harness: str, conv_id: Optional[str], source: str = "") -> Optional[str]:
    """Return a resumable conversation id, or None (=> start fresh). Logs misses."""
    if not conv_id:
        log_miss(harness, None, "no_id", source)
        return None
    flow = _flow(harness)
    if flow is None or not hasattr(flow, "resolve_conversation_id"):
        return conv_id  # unverifiable harness: trust
    try:
        resolved = flow.resolve_conversation_id(conv_id)
    except Exception as exc:  # flow bug must not break switching
        log_miss(harness, conv_id, f"flow_error:{type(exc).__name__}", source)
        return None
    if not resolved:
        log_miss(harness, conv_id, "not_found", source)
        return None
    return resolved
