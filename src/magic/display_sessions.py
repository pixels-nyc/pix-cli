#!/usr/bin/env python3
"""
PiX OS Display Session Provider for trix.

One read model for every graphical session trix supervises:

- local heads (0 = host compositor, 1..N = nori slots) via
  ``head.HeadManager.list_heads``
- per-head window lists via ``niri msg --json windows`` on the head's
  IPC socket (best-effort; enrichment, never fatal)
- local Waypipe viewer sessions via ``org.syscontrol.Waypipe``
  ``ListSessions`` (+ ``ListSessionWindows``/``ListSessionWindowsAllHeads``
  window mapping), honorary ``ps`` fallback when D-Bus is absent
- atop supervised/attached test surfaces via the atop registry
  (``~/.local/state/atop/runs.json``), read-only from here

Remote nodes are swept separately by ``remote.list_remote_displays``
(one SSH round-trip, same backoff/transport contract as the tmux
sweep); trix merges both into its per-node display rows.

Every entry point degrades to ``[]``/``{}`` with a ``probe_error``
note instead of raising: display state is enrichment on top of the
fleet tree, and a missing compositor / D-Bus daemon / atop install
must never block trix's first paint.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

# ---------------------------------------------------------------------------
# local heads (host + nori slots)
# ---------------------------------------------------------------------------


def list_local_heads(head_manager: Any = None) -> List[Dict[str, Any]]:
    """Head rows for the local node: [{'head', 'display', 'role',
    'status', 'ipc_socket', 'compositor_pid', 'x11_display', ...}].

    head_manager is injectable for tests; None imports HeadManager.
    Returns [] with head 0 synthesised offline when no compositor
    answers — the tree needs the row to offer "start slot" actions.
    """
    heads: List[Dict[str, Any]] = []
    try:
        if head_manager is None:
            from head.head import HeadManager

            head_manager = HeadManager()
        for h in head_manager.list_heads():
            d = h.to_dict() if hasattr(h, "to_dict") else dict(h)
            heads.append(
                {
                    "head": d.get("head_id", 0),
                    "display": d.get("display", ""),
                    "canonical_display": d.get("canonical_display", ""),
                    "role": d.get("role", "host"),
                    "status": d.get("status", "unknown"),
                    "ipc_socket": d.get("ipc_socket") or "",
                    "compositor_pid": d.get("compositor_pid"),
                    "x11_display": d.get("x11_display", ""),
                    "surfaces": d.get("surfaces", {}),
                }
            )
    except Exception as e:
        heads.append(
            {
                "head": 0,
                "display": os.environ.get("WAYLAND_DISPLAY", "wayland-1"),
                "canonical_display": "wayland-head0",
                "role": "host",
                "status": "unknown",
                "ipc_socket": "",
                "compositor_pid": None,
                "x11_display": "",
                "surfaces": {},
                "probe_error": str(e)[:160],
            }
        )
        return heads
    if not heads:
        heads.append(
            {
                "head": 0,
                "display": os.environ.get("WAYLAND_DISPLAY", "wayland-1"),
                "canonical_display": "wayland-head0",
                "role": "host",
                "status": "offline",
                "ipc_socket": "",
                "compositor_pid": None,
                "x11_display": "",
                "surfaces": {},
            }
        )
    return heads


def list_head_windows(
    ipc_socket: str,
    display: str = "",
    run: Optional[Callable[..., Any]] = None,
    timeout: float = 1.5,
) -> List[Dict[str, Any]]:
    """Window rows for one head via ``niri msg --json windows``.

    ``run`` is injectable (subprocess.run shape) for tests. [] on any
    failure — windows are enrichment, never fatal.
    """
    if not ipc_socket:
        return []
    runner = run or subprocess.run
    try:
        env = dict(os.environ)
        env["NIRI_SOCKET"] = ipc_socket
        if display:
            env["WAYLAND_DISPLAY"] = display
        res = runner(
            ["niri", "msg", "--json", "windows"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if getattr(res, "returncode", 1) != 0:
            return []
        raw = json.loads(getattr(res, "stdout", "") or "[]")
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    out = []
    for w in raw:
        if not isinstance(w, dict):
            continue
        out.append(
            {
                "id": w.get("id"),
                "app_id": w.get("app_id") or "",
                "title": w.get("title") or "",
                "workspace": (w.get("workspace") or {}).get("name", "")
                if isinstance(w.get("workspace"), dict)
                else "",
                "focused": bool(w.get("is_focused")),
                "floating": bool(w.get("is_floating")),
            }
        )
    return out


# ---------------------------------------------------------------------------
# local waypipe sessions (syscontrol D-Bus + ps fallback)
# ---------------------------------------------------------------------------

WAYPIPE_BUS = "org.syscontrol.Waypipe"
WAYPIPE_PATH = "/org/syscontrol/Waypipe"
WAYPIPE_IFACE = "org.syscontrol.Waypipe1"


def _dbus_call(method: str, *args: Any, timeout: float = 1.5) -> Any:
    """One D-Bus call to the Waypipe service, bounded by a short timeout.

    introspect=False skips the blocking Introspect round-trip (a
    wedged owner stalls it too); the per-call timeout keeps a
    non-replying owner from hanging trix's first paint (~31s at the
    stock D-Bus timeout). Raises on any failure — callers degrade.
    """
    import dbus

    bus = dbus.SessionBus()
    try:
        if not bus.name_has_owner(WAYPIPE_BUS):
            raise RuntimeError(f"no owner for {WAYPIPE_BUS}")
    except RuntimeError:
        raise
    except Exception:
        pass
    obj = bus.get_object(WAYPIPE_BUS, WAYPIPE_PATH, introspect=False)
    iface = dbus.Interface(obj, WAYPIPE_IFACE)
    return getattr(iface, method)(*args, timeout=timeout)


def list_waypipe_sessions(dbus_call: Optional[Callable[[], str]] = None) -> List[Dict[str, Any]]:
    """Tracked Waypipe sessions from the syscontrol D-Bus service.

    ``dbus_call`` is injectable (returns the ListSessions JSON) for
    tests. [] when the daemon is absent — callers then fall back to
    :func:`list_waypipe_viewers_ps`.
    """
    try:
        if dbus_call is not None:
            payload = dbus_call()
        else:
            payload = str(_dbus_call("ListSessions"))
        raw = json.loads(payload or "[]")
    except Exception:
        return []
    return [s for s in raw if isinstance(s, dict)] if isinstance(raw, list) else []


def list_waypipe_session_windows(
    dbus_call: Optional[Callable[[], str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """{session_id: [{id, display}]} across every local head.

    Uses ListSessionWindowsAllHeads, falling back to the ambient
    ListSessionWindows shape ({session_id: [ids]}). {} when the
    daemon is absent or the payload is unusable.
    """
    try:
        if dbus_call is not None:
            payload = dbus_call()
        else:
            payload = str(_dbus_call("ListSessionWindowsAllHeads"))
        raw = json.loads(payload or "{}")
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for sess_id, wins in raw.items():
        if not isinstance(wins, list):
            out[str(sess_id)] = []
            continue
        rows = []
        for w in wins:
            if isinstance(w, dict):
                rows.append({"id": w.get("id"), "display": w.get("display", "")})
            else:
                rows.append({"id": w, "display": ""})
        out[str(sess_id)] = rows
    return out


def list_waypipe_viewers_ps(
    ps_output: Optional[str] = None,
    run: Optional[Callable[..., Any]] = None,
) -> List[Dict[str, Any]]:
    """Honorary session rows from ``ps`` when D-Bus is unavailable.

    Same viewer definition as syscontrol's ``list_waypipe_viewers``:
    argv0 is waypipe and the command wraps ssh
    (``waypipe ... ssh ... <host> <cmd>``). ``ps_output`` / ``run``
    are injectable for tests. Rows carry ``untracked: True`` so trix
    renders them dim — they are adopt-survivor candidates, not
    managed sessions.
    """
    if ps_output is None:
        runner = run or subprocess.run
        try:
            res = runner(["ps", "-eo", "pid=,args="], capture_output=True, text=True, timeout=3.0)
            ps_output = getattr(res, "stdout", "") or ""
        except Exception:
            return []
    out = []
    for line in (ps_output or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        args = parts[1]
        toks = args.split()
        if not toks or os.path.basename(toks[0]) != "waypipe" or "ssh" not in toks[1:]:
            continue
        pid = int(parts[0])
        # host = token after ssh-ish flags; remote cmd follows the host.
        host, app = "", ""
        try:
            ssh_idx = toks.index("ssh")
            rest = toks[ssh_idx + 1 :]
            while rest and rest[0].startswith("-"):
                flag = rest.pop(0)
                # options taking a value: consume it too (best-effort).
                if flag in ("-p", "-i", "-o", "-l", "-L", "-R", "-D", "-J", "-W"):
                    if rest:
                        rest.pop(0)
            if rest:
                host = rest[0]
                app = " ".join(rest[1:])
        except ValueError:
            pass
        out.append(
            {
                "session_id": f"wp-ps-{pid}",
                "pid": pid,
                "target_host": host,
                "application": app,
                "status": "running",
                "untracked": True,
            }
        )
    return out


def sleep_badge(session: Dict[str, Any]) -> str:
    """Compact sleep/hold badge for a Waypipe session row.

    Mirrors the syscontrol hold/restore matrix: sleeping entries show
    the resolved strategy when known, reconnecting entries show their
    retry count, tracked running entries show nothing.
    """
    if not isinstance(session, dict):
        return ""
    status = str(session.get("status") or "")
    if session.get("sleeping") or status in ("reconnecting", "detached"):
        strategy = str(session.get("sleep_strategy") or "")
        if strategy:
            return f"zZ[{strategy}]"
        retries = session.get("retry_count")
        if isinstance(retries, int) and retries > 0:
            return f"zZ[retry {retries}]"
        return "zZ"
    if status and status != "running":
        return f"[{status}]"
    return ""


# ---------------------------------------------------------------------------
# atop test surfaces (local registry, read-only)
# ---------------------------------------------------------------------------


def list_atop_surfaces(
    state_dir: Optional[str] = None,
    is_running: Optional[Callable[[int], bool]] = None,
) -> List[Dict[str, Any]]:
    """Supervised/attached atop surfaces from the local runs registry.

    Respects $ATOP_STATE_DIR like atop itself. Liveness-checked via
    /proc when possible; attached surfaces (never killed by atop) are
    flagged so trix's stop action detaches instead of killing.
    """
    root = state_dir or os.environ.get("ATOP_STATE_DIR") or os.path.expanduser("~/.local/state/atop")
    reg_path = Path(root) / "runs.json"
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        runs = data.get("runs", {}) if isinstance(data, dict) else {}
    except Exception:
        return []
    if not isinstance(runs, dict):
        return []
    alive = is_running or _pid_alive
    out = []
    for name, run in runs.items():
        if not isinstance(run, dict):
            continue
        kind = run.get("kind", "supervised")
        niri_pid = run.get("niri_pid")
        live = bool(alive(int(niri_pid))) if isinstance(niri_pid, int) else None
        out.append(
            {
                "name": name,
                "kind": kind,
                "display": run.get("display_kind", run.get("display", "")) or "",
                "wayland_display": run.get("wayland_display", "") or "",
                "niri_socket": run.get("niri_socket", "") or "",
                "backend": run.get("backend", "") or "",
                "attached": kind == "attached",
                "alive": live,
                "created": run.get("created", "") or "",
                "vnc": run.get("vnc") or {},
            }
        )
    return sorted(out, key=lambda r: r["name"])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# merged per-node display snapshot (what trix renders)
# ---------------------------------------------------------------------------


def build_local_display_snapshot(
    heads: Optional[List[Dict[str, Any]]] = None,
    windows_by_head: Optional[Dict[int, List[Dict[str, Any]]]] = None,
    waypipe_sessions: Optional[List[Dict[str, Any]]] = None,
    waypipe_windows: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    atop_surfaces: Optional[List[Dict[str, Any]]] = None,
    head_manager: Any = None,
) -> Dict[str, Any]:
    """Assemble the local display snapshot trix renders per node.

    All inputs optional: omitted pieces are probed live (heads via
    HeadManager, windows per head, D-Bus sessions + ps fallback,
    atop registry). Pure assembly when every input is provided —
    tests drive that path.
    """
    heads = list(heads) if heads is not None else list_local_heads(head_manager)
    if windows_by_head is None:
        windows_by_head = {}
        for h in heads:
            if h.get("ipc_socket"):
                windows_by_head[h["head"]] = list_head_windows(
                    h["ipc_socket"], h.get("display", "")
                )
    if waypipe_sessions is None:
        waypipe_sessions = list_waypipe_sessions()
        if not waypipe_sessions:
            waypipe_sessions = list_waypipe_viewers_ps()
    if waypipe_windows is None:
        waypipe_windows = list_waypipe_session_windows() if waypipe_sessions else {}
    if atop_surfaces is None:
        atop_surfaces = list_atop_surfaces()
    return {
        "node": "local",
        "heads": heads,
        "windows_by_head": {str(k): v for k, v in (windows_by_head or {}).items()},
        "waypipe_sessions": waypipe_sessions,
        "waypipe_windows": waypipe_windows,
        "atop_surfaces": atop_surfaces,
    }
