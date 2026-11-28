#!/usr/bin/env python3
"""
GUI run tracking for trix (Waypipe sessions as pix-style runs).

Terminal runs live in tmux sockets and are listed by ``pix runs``;
graphical runs live in the syscontrol Waypipe registry (or, when the
daemon is absent, as untracked ``ps`` viewers). This module joins both
into one run list per node so trix badges, col2 rows, and JSON export
treat GUI apps like first-class runs:

- ``list_gui_runs`` — local Waypipe sessions normalized to the
  pix-runs dict shape (socket/session/account/hat/attached/...),
  tagged ``kind: "gui"`` and carrying sleep strategy/status.
- ``fetch_remote_gui_runs`` — one SSH round-trip sweeping remote
  Waypipe viewers + app/host pairs (dependency-free /proc scan,
  same backoff/transport contract as the display sweep).
- ``merge_runs`` — terminal + GUI runs keyed for trix's run-badge
  join: ``(socket, session)`` for terminal, ``("waypipe", app)``
  for GUI.

Spawning stays with the existing launchers
(``app launch`` / ``bus launch --waypipe``); this module only
tracks. Nothing here raises: GUI runs are enrichment.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

GUI_SOCKET = "waypipe"


def gui_run_from_session(session: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize one Waypipe session dict to a pix-runs-shaped entry."""
    app_cmd = str(session.get("application") or "")
    app_base = app_cmd.split()[0].rsplit("/", 1)[-1] if app_cmd.split() else "?"
    status = str(session.get("status") or "running")
    return {
        "socket": GUI_SOCKET,
        "session": session.get("session_id", ""),
        "attached": status == "running" and not session.get("sleeping"),
        "created": session.get("start_time", 0),
        "bin": app_base,
        "account": "",
        "provider": "",
        "conversation": "",
        "hat": "",
        "class": "gui",
        "scope": f"{app_base}@{session.get('target_host', '?')}",
        "kind": "gui",
        "app": app_base,
        "app_cmd": app_cmd,
        "host": session.get("target_host", ""),
        "pid": session.get("pid", 0),
        "status": status,
        "sleeping": bool(session.get("sleeping")),
        "sleep_strategy": session.get("sleep_strategy", "") or "",
        "retry_count": session.get("retry_count", 0),
        "enable_audio": bool(session.get("enable_audio")),
        "target_display": session.get("target_display", "") or "",
        "untracked": bool(session.get("untracked")),
    }


def list_gui_runs(
    sessions: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Local GUI runs from the Waypipe registry (+ ps fallback).

    ``sessions`` injects the registry payload for tests; None probes
    live (D-Bus ListSessions, then ps viewers when the daemon is
    silent). Never raises.
    """
    if sessions is None:
        try:
            from magic.display_sessions import (
                list_waypipe_sessions,
                list_waypipe_viewers_ps,
            )
        except ImportError:
            from display_sessions import (  # type: ignore
                list_waypipe_sessions,
                list_waypipe_viewers_ps,
            )
        try:
            sessions = list_waypipe_sessions()
        except Exception:
            sessions = []
        if not sessions:
            try:
                sessions = list_waypipe_viewers_ps()
            except Exception:
                sessions = []
    return [gui_run_from_session(s) for s in (sessions or []) if isinstance(s, dict)]


REMOTE_GUI_SWEEP_BODY = """import os, json
res = []
for e in sorted(os.listdir('/proc')):
    if not e.isdigit():
        continue
    pid = int(e)
    try:
        with open('/proc/%d/cmdline' % pid, 'rb') as f:
            parts = f.read().decode('utf-8', 'replace').split(chr(0))
        parts = [p for p in parts if p]
        if not parts or os.path.basename(parts[0]) != 'waypipe':
            continue
        if 'ssh' not in parts[1:]:
            continue
        rest = parts[parts.index('ssh') + 1:]
        while rest and rest[0].startswith('-'):
            flag = rest.pop(0)
            if flag in ('-p', '-i', '-o', '-l', '-L', '-R', '-D', '-J', '-W') and rest:
                rest.pop(0)
        host = rest[0] if rest else ''
        app = ' '.join(rest[1:]) if len(rest) > 1 else ''
        res.append({'session_id': 'wp-ps-%d' % pid, 'pid': pid,
                    'target_host': host, 'application': app,
                    'status': 'running', 'untracked': True})
    except Exception:
        pass
print(json.dumps(res))"""


def fetch_remote_gui_runs(
    host: str, timeout: float = 5.0,
    run: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Sweep remote Waypipe viewers: (verdict, gui-runs).

    Same verdict contract as probe_remote_displays: False on
    backoff/transport failure (keep cached rows), True with possibly
    [] when the probe ran. ``run`` injects subprocess for tests.
    """
    try:
        from remote.remote import (
            build_ssh_args,
            clear_host_failure,
            is_host_in_backoff,
            record_host_failure,
            transport_failed,
            wrap_python_remote,
        )
    except ImportError:
        return False, []
    if is_host_in_backoff(host):
        return False, []
    sweep_script = wrap_python_remote(REMOTE_GUI_SWEEP_BODY)
    ssh_cmd = build_ssh_args(host, sweep_script, pty=False, multiplex=True)
    runner = run or subprocess.run
    try:
        import json as _json

        proc = runner(ssh_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      text=True, timeout=timeout)
    except Exception:
        record_host_failure(host)
        return False, []
    if getattr(proc, "returncode", 1) == 0 and (getattr(proc, "stdout", "") or "").strip():
        try:
            import json as _json

            raw = _json.loads(proc.stdout.strip())
        except Exception:
            raw = None
        if isinstance(raw, list):
            clear_host_failure(host)
            return True, [gui_run_from_session(s) for s in raw if isinstance(s, dict)]
    if "Tailscale SSH requires an additional check" in (getattr(proc, "stderr", "") or ""):
        record_host_failure(host)
        return False, []
    if transport_failed(proc):
        record_host_failure(host)
        return False, []
    return True, []


def merge_runs(terminal_runs: Optional[List[Dict[str, Any]]] = None,
               gui_runs: Optional[List[Dict[str, Any]]] = None,
               ) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Join terminal + GUI runs into trix's {(socket, session): meta} map."""
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in terminal_runs or []:
        if isinstance(r, dict) and r.get("session"):
            merged[(str(r.get("socket", "")), str(r.get("session")))] = r
    for r in gui_runs or []:
        if isinstance(r, dict) and r.get("session"):
            merged[(GUI_SOCKET, str(r.get("session")))] = r
    return merged


def spawn_gui_command(app_cmd: str, node: str = "local", slot: Optional[int] = None,
                      waypipe: bool = False, display: str = "") -> List[str]:
    """Build the argv trix shells out to for a cross-node GUI spawn.

    Prefers the app registry (``app launch``/``app waypipe``) and
    degrades to a raw head-spawn. Pure constructor — trix runs it.
    """
    if waypipe or (node != "local" and slot is None):
        argv = ["app", "waypipe", app_cmd, "--node", node]
        if display:
            argv += ["--display", display]
        return argv
    argv = ["app", "launch", app_cmd]
    if node != "local":
        argv += ["--node", node]
    if slot:
        argv += ["--slot", str(slot)]
    return argv


def format_gui_badge(run: Dict[str, Any]) -> str:
    """Compact badge for a GUI run row: ``[gui:app@host]`` + sleep state."""
    if not run or run.get("kind") != "gui":
        return ""
    scope = run.get("scope") or "gui"
    if run.get("sleeping") or run.get("status") in ("reconnecting", "detached"):
        strategy = run.get("sleep_strategy") or "sleep"
        return f" \x1b[2;33m[gui:{scope} zZ[{strategy}]]\x1b[0m"
    if run.get("status") and run.get("status") != "running":
        return f" \x1b[2;31m[gui:{scope} {run['status']}]\x1b[0m"
    if run.get("untracked"):
        return f" \x1b[2m[gui:{scope} untracked]\x1b[0m"
    return f" \x1b[2;36m[gui:{scope}]\x1b[0m"
