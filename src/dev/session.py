#!/usr/bin/env python3
"""Session store for the `dev` hub CLI.

One record per dev session, persisted as JSON under
~/.config/pixos/dev/sessions/<name>.json ($DEV_SESSIONS_DIR overrides).
Session names default to <node>-<slot>, e.g. "local-1", "node-a-2".

Schema (all keys optional except name; absent file == no session):
  {
    "name": "local-1",
    "node": null,            # fleet node alias, null = local
    "slot": 1,               # nori slot 1..N (0 = host opt-in)
    "size": "1920x1200",     # canonical slot geometry
    "scale": 1,              # output scale
    "deck": "core",          # surface deck profile
    "vnc": false,            # VNC/RFB streaming attached
    "created": "2026-11-03T..",  # ISO timestamp
    "updated": "2026-11-03T..",
  }
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SESSIONS_DIR_ENV = "DEV_SESSIONS_DIR"

BUILTIN_SIZE = "1920x1200"
BUILTIN_SCALE = 1
BUILTIN_DECK = "core"

__all__ = [
    "SESSIONS_DIR_ENV",
    "BUILTIN_SIZE",
    "BUILTIN_SCALE",
    "BUILTIN_DECK",
    "sessions_dir",
    "default_session_name",
    "session_path",
    "load_session",
    "save_session",
    "delete_session",
    "list_sessions",
    "resolve_session_node",
]


def sessions_dir() -> Path:
    """Directory holding session JSON files (env override wins)."""
    override = os.environ.get(SESSIONS_DIR_ENV)
    if override:
        return Path(override)
    return Path.home() / ".config" / "pixos" / "dev" / "sessions"


def default_session_name(node: Optional[str], slot: int) -> str:
    """Default session name for a node/slot pair: <node>-<slot>."""
    label = (node or "local").strip().lower() or "local"
    return f"{label}-{slot}"


def session_path(name: str) -> Path:
    """File path for a session record (name sanitized to basename)."""
    safe = Path(name).name or "default"
    return sessions_dir() / f"{safe}.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_session(name: str) -> Optional[Dict[str, Any]]:
    """Load a session record by name, or None when missing/unparseable."""
    path = session_path(name)
    try:
        raw = path.read_text()
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return data


def save_session(data: Dict[str, Any]) -> Path:
    """Write a session record (stamps updated, preserves created)."""
    name = str(data.get("name") or "default")
    path = session_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    prev = load_session(name) or {}
    record = dict(data)
    record["name"] = Path(name).name
    record.setdefault("created", prev.get("created") or _now_iso())
    record["updated"] = _now_iso()
    path.write_text(json.dumps(record, indent=2) + "\n")
    return path


def delete_session(name: str) -> bool:
    """Delete a session record; True when a file was removed."""
    try:
        session_path(name).unlink()
        return True
    except OSError:
        return False


def list_sessions() -> List[Dict[str, Any]]:
    """All session records, newest first; unparseable files skipped."""
    out: List[Dict[str, Any]] = []
    try:
        files = sorted(sessions_dir().glob("*.json"))
    except OSError:
        return []
    for path in files:
        rec = load_session(path.stem)
        if rec is not None:
            out.append(rec)
    out.sort(key=lambda r: str(r.get("updated") or ""), reverse=True)
    return out


def resolve_session_node(record: Optional[Dict[str, Any]]) -> Optional[str]:
    """Node alias for a session record (None = local execution)."""
    if not record:
        return None
    node = record.get("node")
    if node is None:
        return None
    text = str(node).strip()
    if not text or text.lower() in ("local", "self", "localhost"):
        return None
    return text
