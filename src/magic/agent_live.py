"""agent_live.py — shared live-agent probing for PiX OS TUIs.

Extracted from magic/tui.py (Nov 2026) so trix and magic share one
implementation instead of each shelling raw tmux subprocesses.

Reads go through the terminal driver layer (`terminal.drivers`):
tmux sessions via TmuxDriver (custom-socket aware), kitty windows via
KittyDriver. Return shapes are unchanged from the tui.py originals.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SRC_ROOT = str(Path(__file__).resolve().parent.parent)
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)

try:
    from terminal.drivers.tmux import TmuxDriver
except ImportError:
    TmuxDriver = None  # type: ignore[assignment]

try:
    from terminal.drivers.kitty import KittyDriver
except ImportError:
    KittyDriver = None  # type: ignore[assignment]


_AGENT_CACHE: Dict[str, Tuple[Dict[str, Any], float]] = {}
_AGENT_CACHE_TTL = 2.0

_BADGE_TMUX_CACHE: Optional[List[str]] = None

SOCKET_DIR = os.path.expanduser("~/.config/tmux/sockets")


def reset_badge_cache() -> None:
    """Drop the per-refresh tmux probe cache (refresh() calls this)."""
    global _BADGE_TMUX_CACHE
    _BADGE_TMUX_CACHE = None


def tmux_sessions() -> List[str]:
    """All tmux session names (default server), probed once per refresh."""
    global _BADGE_TMUX_CACHE
    if _BADGE_TMUX_CACHE is not None:
        return _BADGE_TMUX_CACHE
    names: List[str] = []
    try:
        out = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True, timeout=3).stdout or ""
        names = [line.strip() for line in out.splitlines() if line.strip()]
    except Exception:
        names = []
    _BADGE_TMUX_CACHE = names
    return names


def _ledger_db_path() -> str:
    try:
        from common.run_ledger import ledger_path as _ledger_path
        return str(_ledger_path())
    except Exception:
        return os.path.expanduser("~/.config/tmux/agents.db")


def _agent_row(agent_id: str) -> Optional[sqlite3.Row]:
    db_path = _ledger_db_path()
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path, timeout=1.0)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM agents WHERE id = ? OR session_name = ?",
            (agent_id, agent_id)).fetchone()
        conn.close()
        return row
    except Exception:
        return None


def _find_tmux_session(agent_id: str, row: Optional[sqlite3.Row]):
    """Locate agent session across harness sockets. Returns
    (socket_path, session, harness) or (None, None, None)."""
    if TmuxDriver is None:
        return None, None, None
    if os.path.isdir(SOCKET_DIR):
        for s in os.listdir(SOCKET_DIR):
            sp = os.path.join(SOCKET_DIR, s)
            if TmuxDriver(socket=sp).has_session(agent_id):
                return sp, agent_id, s
    if row is not None:
        sock_name = row["socket_name"] or "default"
        sp = os.path.join(SOCKET_DIR, sock_name)
        target = row["session_name"] or row["id"]
        if os.path.exists(sp) and TmuxDriver(socket=sp).has_session(target):
            return sp, target, sock_name
    return None, None, None


def _tmux_tail(sock: str, session: str, lines: int = 6) -> List[str]:
    if TmuxDriver is None:
        return []
    text = TmuxDriver(socket=sock).get_text(session, lines=lines * 4)
    return [l for l in text.splitlines() if l.strip()][-lines:]


def resolve_agent_info(agent_id: Optional[str]) -> Dict[str, Any]:
    """Inspect agents.db and tmux sockets to determine agent liveness,
    harness, and live output. Cached 2s (matches the UI refresh tick)."""
    if not agent_id:
        return {"liveness": "none", "status": "none"}

    now = time.monotonic()
    cached = _AGENT_CACHE.get(agent_id)
    if cached and (now - cached[1]) < _AGENT_CACHE_TTL:
        return cached[0]

    row = _agent_row(agent_id)
    found_sock, found_session, harness = _find_tmux_session(agent_id, row)

    info: Dict[str, Any] = {"id": agent_id}
    if found_sock and found_session:
        info.update({
            "liveness": "live",
            "session": found_session,
            "socket": found_sock,
            "harness": harness or "unknown",
            "role": row["role"] if row and "role" in row.keys() else "agent",
            "pane_tail": _tmux_tail(found_sock, found_session),
            "status": "running",
        })
    else:
        info.update({
            "liveness": "dead" if row else "missing",
            "status": "dead" if row else "untracked",
            "role": row["role"] if row and "role" in row.keys() else "agent",
            "pane_tail": [],
        })

    _AGENT_CACHE[agent_id] = (info, now)
    return info


def tty_owner_pid(pid: int) -> int:
    """Session leader (window shell) for pid's controlling tty.

    sid first: for an external child it is the login shell, which is
    the kitty window foreground pid. tpgid is the foreground group --
    usually the child itself -- so it is only a fallback.
    Promoted from trix (Nov 2026) so both TUIs share it.
    """
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8",
                  errors="replace") as f:
            after = f.read().rsplit(")", 1)[1].split()
        sid = int(after[3]) if len(after) > 3 else 0
        if sid > 1 and sid != pid:
            return sid
        tpgid = int(after[5]) if len(after) > 5 else 0
        return tpgid if tpgid > 1 and tpgid != pid else 0
    except Exception:
        return 0


def kitty_tail_for_pid(pid: int, lines: int = 6) -> List[str]:
    """Last terminal output for a pid via the kitty driver (2s TTL
    callerside). Externals are usually children of the window shell, so
    on empty readback climb to the tty owner (kitty foreground pid).
    Empty when unavailable -- driver readback for other emulators is
    pending."""
    if KittyDriver is None:
        return []
    try:
        drv = KittyDriver()
        text = drv.get_text_for_pid(pid, lines=lines * 4) or ""
        if not text:
            owner = tty_owner_pid(pid)
            if owner and owner != pid:
                text = drv.get_text_for_pid(owner, lines=lines * 4) or ""
    except Exception:
        return []
    return [l for l in text.splitlines() if l.strip()][-lines:]
