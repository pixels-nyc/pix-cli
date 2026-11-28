"""Restore & diagnostics UX for trix: snapshot freshness + headful viewer presence.

Small roadmap slice:
- Snapshot freshness: ``mux history --json`` per local socket is probed in the
  background (TTL-cached); Col 1 socket rows and the restore path surface
  "no snapshot" / age instead of failing silently.
- Headful viewer presence: panes with ``alternate_on=1`` (fullscreen TUI
  viewers) are counted per socket; Col 1 rows show a ``◉N`` viewer badge and
  the top bar shows a ``◉N`` summary segment.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

_SNAP_TTL = 60.0
_VIEWER_TTL = 5.0


def _mux_bin() -> str:
    import os

    cand = os.path.expanduser("~/.local/bin/mux")
    if os.path.isfile(cand):
        return cand
    return shutil.which("mux") or "mux"


def _snapshot_cache(nav: Any) -> Dict[str, Any]:
    cache = getattr(nav, "_restore_snap_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        try:
            setattr(nav, "_restore_snap_cache", cache)
        except Exception:
            pass
    return cache


def get_snapshot_info(nav: Any, socket: str) -> Dict[str, Any]:
    """Return cached snapshot info for ``socket``: {has, count, latest_ts, age_s}."""
    cache = _snapshot_cache(nav)
    now = time.monotonic()
    ent = cache.get(socket)
    if isinstance(ent, dict) and (now - ent.get("at", 0)) < _SNAP_TTL:
        return ent.get("info", {})
    info: Dict[str, Any] = {"has": False, "count": 0, "latest_ts": 0, "age_s": -1}
    try:
        r = subprocess.run(
            [_mux_bin(), "history", f"{socket}:", "--json"],
            capture_output=True, text=True, timeout=8.0,
        )
        if r.returncode == 0 and r.stdout.strip():
            data = json.loads(r.stdout)
            snaps = data if isinstance(data, list) else data.get("snapshots", [])
            if snaps:
                info["has"] = True
                info["count"] = len(snaps)
                ts = 0
                for s in snaps:
                    try:
                        ts = max(ts, float(s.get("ts", 0) or s.get("created", 0) or 0))
                    except Exception:
                        pass
                info["latest_ts"] = ts
                if ts > 0:
                    info["age_s"] = max(0.0, time.time() - ts)
    except Exception:
        pass
    cache[socket] = {"at": now, "info": info}
    return info


def format_snapshot_badge(nav: Any, socket: str) -> str:
    """Compact snapshot freshness badge for Col 1 socket rows."""
    info = get_snapshot_info(nav, socket)
    if not info.get("has"):
        return "\x1b[2m[no snap]\x1b[0m"
    age = info.get("age_s", -1)
    if age < 0:
        return f"\x1b[32m[snap×{info.get('count', 0)}]\x1b[0m"
    if age < 300:
        color = "32"
    elif age < 3600:
        color = "33"
    else:
        color = "31"
    if age < 60:
        age_s = f"{int(age)}s"
    elif age < 3600:
        age_s = f"{int(age // 60)}m"
    else:
        age_s = f"{int(age // 3600)}h"
    return f"\x1b[{color}m[snap {age_s}]\x1b[0m"


def refresh_snapshot_cache_async(nav: Any, socket: str) -> None:
    """Refresh one socket's snapshot info off the render thread."""
    import threading

    def _bg() -> None:
        cache = _snapshot_cache(nav)
        cache.pop(socket, None)
        try:
            get_snapshot_info(nav, socket)
        except Exception:
            pass
        try:
            nav.mark_dirty()
        except Exception:
            pass

    threading.Thread(target=_bg, name="trix-snap-probe", daemon=True).start()


def count_headful_viewers(nav: Any) -> Tuple[int, Dict[str, int]]:
    """Count panes with alternate_on=1 (headful TUI viewers) per socket."""
    total = 0
    per_socket: Dict[str, int] = {}
    try:
        state = getattr(nav, "state", None)
        panes = state.get_panes() if state and hasattr(state, "get_panes") else []
    except Exception:
        return 0, {}
    for p in panes or []:
        try:
            if str(p.get("alternate_on", "0")) != "1":
                continue
            sock = str(p.get("socket", "default"))
            per_socket[sock] = per_socket.get(sock, 0) + 1
            total += 1
        except Exception:
            continue
    return total, per_socket


def format_viewer_segment(nav: Any) -> str:
    """Top-bar ``◉N`` summary segment when headful viewers are attached."""
    total, _ = count_headful_viewers(nav)
    if total <= 0:
        return ""
    return f" \x1b[1;35m◉{total}\x1b[0m"


def format_socket_viewer_badge(nav: Any, socket: str) -> str:
    """Per-socket ``◉N`` presence badge for Col 1 rows."""
    _, per = count_headful_viewers(nav)
    n = per.get(socket, 0)
    if n <= 0:
        return ""
    return f" \x1b[35m◉{n}\x1b[0m"


def restore_prereq_status(nav: Any, target: Dict[str, Any]) -> Optional[str]:
    """Return a warn string when restore lacks a snapshot, else None."""
    socket = str(target.get("socket", "default"))
    info = get_snapshot_info(nav, socket)
    if not info.get("has"):
        return f"No mux snapshot for socket {socket!r} — run Ctrl+S first"
    return None
