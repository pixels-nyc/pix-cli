#!/usr/bin/env python3
"""Centralized display slot discovery, Niri IPC, and terminal/GUI open tracking.

Reusable from ``/pixos/cli/src`` (trix) and ``/pixos/desktop`` / ``/pixos/system`` scripts.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))


def resolve_pixos_root() -> Optional[Path]:
    """Resolve the /pixos root dynamically from PIXOS_ROOT, package tree, or /pixos."""
    env_root = (os.environ.get("PIXOS_ROOT") or "").strip()
    if env_root:
        p = Path(env_root)
        if p.is_dir():
            return p
    # CLI_SRC is <root>/cli/src -> parents[1] is <root>
    try:
        pkg_root = CLI_SRC.parent.parent
        if (pkg_root / "system").is_dir() or (pkg_root / "cli").is_dir():
            return pkg_root
    except Exception:
        pass
    if Path("/pixos").is_dir():
        return Path("/pixos")
    return None


def resolve_router_script() -> Optional[str]:
    """Return path to niri-workspace-router.py if installed, else None."""
    root = resolve_pixos_root()
    candidates = []
    if root is not None:
        candidates.append(root / "system" / "configuration" / "scripts" / "niri-workspace-router.py")
    candidates.append(Path("/pixos/system/configuration/scripts/niri-workspace-router.py"))
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def resolve_runtime_dir() -> str:
    """Portable runtime directory across Linux, WSLg, macOS, OpenBSD, Solaris/SmartOS."""
    xdg = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    if xdg and os.path.isdir(xdg):
        return xdg
    if os.path.isdir("/mnt/wslg/runtime-dir"):
        return "/mnt/wslg/runtime-dir"
    uid = getattr(os, "getuid", lambda: 0)()
    run_user = f"/run/user/{uid}"
    if os.path.isdir(run_user):
        return run_user
    user = os.environ.get("USER") or str(uid)
    tmp_rt = f"/tmp/runtime-{user}"
    if os.path.isdir(tmp_rt):
        return tmp_rt
    return tempfile.gettempdir()


TRACKED_OPENS_FILE = os.environ.get("PIXOS_TRACKED_OPENS_FILE", os.path.join(tempfile.gettempdir(), "pixos-tracked-opens.json"))
MINIMIZED_ORIGINS_FILE = os.environ.get("PIXOS_MINIMIZED_ORIGINS_FILE", os.path.join(tempfile.gettempdir(), "pixos-minimized-origins.json"))
LAYOUT_SYNC_STATE_FILE = os.environ.get("PIXOS_LAYOUT_SYNC_FILE", os.path.join(tempfile.gettempdir(), "niri-layout-sync.json"))
ROUTER_SCRIPT = resolve_router_script() or ""
ROUTER_OPTIONS_FILE = os.path.expanduser("~/.config/niri/router-options.json")
MAX_TRACKED_OPENS = 40


_NIRI_IPC_CACHE_LOCK = threading.Lock()
_NIRI_IPC_CACHE: Dict[tuple, tuple] = {}
NIRI_IPC_CACHE_TTL = 0.75


def invalidate_niri_ipc_cache(sock_path: Optional[str] = None) -> None:
    """Drop cached Niri IPC query responses for a socket (or all sockets)."""
    with _NIRI_IPC_CACHE_LOCK:
        if sock_path is None:
            _NIRI_IPC_CACHE.clear()
        else:
            for k in [k for k in _NIRI_IPC_CACHE if k[0] == sock_path]:
                _NIRI_IPC_CACHE.pop(k, None)


def niri_ipc_query(
    sock_path: Optional[str],
    request_str: str,
    *,
    use_cache: bool = True,
    ttl: float = NIRI_IPC_CACHE_TTL,
) -> Any:
    """Query Niri IPC socket synchronously with a short timeout and optional TTL cache."""
    sp = sock_path or os.environ.get("NIRI_SOCKET")
    if sp and os.path.exists(sp):
        ckey = (sp, request_str)
        now = time.monotonic()
        if use_cache and ttl > 0:
            with _NIRI_IPC_CACHE_LOCK:
                entry = _NIRI_IPC_CACHE.get(ckey)
                if entry is not None and (now - entry[0]) <= ttl:
                    return entry[1]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                s.connect(sp)
                s.sendall(f'"{request_str}"\n'.encode())
                with s.makefile("r", encoding="utf-8", errors="replace") as f:
                    line = f.readline()
                    if line:
                        reply = json.loads(line)
                        if isinstance(reply, dict) and "Ok" in reply:
                            val = reply["Ok"].get(request_str)
                            if use_cache and ttl > 0:
                                with _NIRI_IPC_CACHE_LOCK:
                                    _NIRI_IPC_CACHE[ckey] = (now, val)
                            return val
        except Exception:
            pass
    return None


def niri_ipc_action(sock_path: Optional[str], action_dict: Dict[str, Any]) -> bool:
    """Send a Niri Action JSON payload over the given Niri IPC socket."""
    sp = sock_path or os.environ.get("NIRI_SOCKET")
    if sp and os.path.exists(sp):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                s.connect(sp)
                s.sendall((json.dumps({"Action": action_dict}) + "\n").encode())
                with s.makefile("r", encoding="utf-8", errors="replace") as f:
                    line = f.readline()
                    if line:
                        reply = json.loads(line)
                        ok = isinstance(reply, dict) and "Ok" in reply
                        if ok:
                            invalidate_niri_ipc_cache(sp)
                        return ok
        except Exception:
            pass
    return False


def discover_local_display_targets() -> List[Dict[str, Any]]:
    """Return live local Niri display slots ordered with current host first."""
    run_dir = Path(resolve_runtime_dir())
    cur_wd = (os.environ.get("WAYLAND_DISPLAY") or "").strip()
    cur_sock = (os.environ.get("NIRI_SOCKET") or "").strip()
    found: List[Dict[str, Any]] = []
    seen_socks = set()

    def _add_slot(wd: str, sock: str) -> None:
        if not sock or not os.path.exists(sock):
            return
        sock_real = os.path.realpath(sock)
        if sock in seen_socks or sock_real in seen_socks:
            return
        seen_socks.add(sock)
        seen_socks.add(sock_real)
        wss = niri_ipc_query(sock, "Workspaces")
        if not isinstance(wss, list):
            return
        is_cur = (wd == cur_wd) or (sock == cur_sock)
        label = wd or os.path.basename(sock)
        if wd.startswith("wayland-nori-"):
            label = f"slot{wd.removeprefix('wayland-nori-')} ({wd})"
        elif wd == "wayland-1":
            label = f"host ({wd})"
        found.append({
            "wayland_display": wd or os.path.basename(sock),
            "niri_socket": sock,
            "label": label,
            "is_current": is_cur,
            "workspaces": wss,
        })

    if cur_sock:
        _add_slot(cur_wd, cur_sock)
    if run_dir.is_dir():
        for p in sorted(run_dir.glob("niri.*.sock")):
            m = re.match(r"^niri\.([^.]+)\.\d+\.sock$", p.name)
            wd = m.group(1) if m else p.name
            _add_slot(wd, str(p))
    found.sort(key=lambda d: (0 if d.get("is_current") else 1, d.get("wayland_display", "")))
    return found


def foot_server_socket_path(wayland_display: Optional[str]) -> str:
    """Per-display foot --server socket path under portable runtime_dir."""
    runtime_dir = resolve_runtime_dir()
    wd = (wayland_display or os.environ.get("WAYLAND_DISPLAY") or "wayland-1").strip()
    if wd in ("", "wayland-1"):
        return os.path.join(runtime_dir, f"foot-{wd}.sock")
    safe_wd = re.sub(r"[^a-zA-Z0-9_.-]+", "_", wd)
    return os.path.join(runtime_dir, f"foot-{safe_wd}.sock")


def detect_runtime_capabilities(
    profile_override: Optional[str] = None,
    has_remote_nodes: bool = False,
) -> Dict[str, Any]:
    """Detect OS, runtime boundaries, and available layers (core/compositor/mesh)."""
    sys_name = platform.system().lower()
    is_wsl = bool(os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"))
    is_wslg = is_wsl and os.path.isdir("/mnt/wslg/runtime-dir")
    is_container = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
    runtime_dir = resolve_runtime_dir()
    rt_path = Path(runtime_dir)

    has_tmux = bool(shutil.which("tmux"))
    has_foot = bool(shutil.which("footclient") or shutil.which("foot"))
    has_atop = bool(shutil.which("atop"))
    has_waypipe = bool(shutil.which("waypipe"))

    niri_socks: List[Path] = []
    if rt_path.is_dir():
        try:
            niri_socks = list(rt_path.glob("niri.*.sock"))
        except Exception:
            niri_socks = []
    cur_niri = (os.environ.get("NIRI_SOCKET") or "").strip()
    has_niri = bool((cur_niri and os.path.exists(cur_niri)) or niri_socks)
    has_wayland = bool(os.environ.get("WAYLAND_DISPLAY") or is_wslg or has_niri)
    has_nori_slots = any("wayland-nori-" in p.name for p in niri_socks) or (
        (os.environ.get("WAYLAND_DISPLAY") or "").startswith("wayland-nori-")
    )

    override = (profile_override or os.environ.get("PIXOS_PROFILE") or "auto").strip().lower()
    if override in ("core", "compositor", "mesh"):
        profile = override
    elif has_nori_slots or has_atop or has_waypipe or has_remote_nodes:
        profile = "mesh"
    elif has_niri or has_wayland:
        profile = "compositor"
    else:
        profile = "core"

    return {
        "os": sys_name,
        "is_wsl": is_wsl,
        "is_wslg": is_wslg,
        "is_container": is_container,
        "runtime_dir": runtime_dir,
        "has_tmux": has_tmux,
        "has_niri": has_niri if profile != "core" else False,
        "has_wayland": has_wayland if profile != "core" else False,
        "has_foot": has_foot,
        "has_atop": has_atop if profile == "mesh" else False,
        "has_waypipe": has_waypipe if profile == "mesh" else False,
        "has_nori_slots": has_nori_slots if profile == "mesh" else False,
        "has_router": bool(resolve_router_script()),
        "profile": profile,
    }


def read_shared_ws_layout_mode(ws_ref: Optional[str]) -> Optional[str]:
    """Read shared workspace layout mode from ~/.config/niri/router-options.json."""
    if not ws_ref:
        return None
    try:
        with open(ROUTER_OPTIONS_FILE, "r") as f:
            opts = json.load(f)
        layouts = (opts or {}).get("workspace_layouts") or {}
        key = ws_ref.split(" / ", 1)[0].strip() if " / " in ws_ref else ws_ref
        entry = layouts.get(key)
        if entry is None:
            low = key.lower()
            for k, v in layouts.items():
                if str(k).lower() == low:
                    entry = v
                    break
        if isinstance(entry, dict):
            mode = str(entry.get("mode") or "").strip().lower()
            if mode in ("tile", "nest", "stack", "float"):
                return mode
    except Exception:
        pass
    return None


def apply_slot_workspace_layout(
    niri_socket: Optional[str],
    ws_ref: str,
    mode: str,
) -> None:
    """Persist & apply a workspace layout mode on the target slot's NIRI_SOCKET."""
    if not ws_ref or mode not in ("tile", "nest", "stack"):
        return
    router = ROUTER_SCRIPT or resolve_router_script() or ""
    if not router or not os.path.exists(router):
        return
    env = dict(os.environ)
    if niri_socket:
        env["NIRI_SOCKET"] = niri_socket
    try:
        subprocess.run(
            [sys.executable, router, "--set-workspace-layout", ws_ref, mode],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=3,
        )
        subprocess.Popen(
            [sys.executable, router, "--apply-workspace-layout", ws_ref, "--force-explicit"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        )
    except Exception:
        pass


def _read_tracked_raw(path: str = TRACKED_OPENS_FILE) -> List[Dict[str, Any]]:
    try:
        with open(path, "r") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_tracked_raw(entries: List[Dict[str, Any]], path: str = TRACKED_OPENS_FILE) -> None:
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(entries[-MAX_TRACKED_OPENS:], f)
        os.replace(tmp, path)
    except Exception:
        pass


def record_tracked_open(
    kind: str,
    label: str,
    display: str = "",
    ws_ref: str = "",
    window_id: Optional[int] = None,
    pid: Optional[int] = None,
    niri_socket: str = "",
    node: str = "local",
    path: str = TRACKED_OPENS_FILE,
) -> Dict[str, Any]:
    """Record a terminal ('term') or GUI ('gui') open for Column 1 tracking."""
    entries = _read_tracked_raw(path)
    now = time.time()
    k = "gui" if str(kind).lower() == "gui" else "term"
    open_id = f"{k}:{window_id or pid or int(now * 1000)}:{label}"
    entry: Dict[str, Any] = {
        "id": open_id,
        "kind": k,
        "label": str(label or k),
        "display": str(display or os.environ.get("WAYLAND_DISPLAY") or "host"),
        "ws_ref": str(ws_ref or ""),
        "window_id": int(window_id) if window_id is not None else None,
        "pid": int(pid) if pid is not None else None,
        "niri_socket": str(niri_socket or ""),
        "node": str(node or "local"),
        "ts": now,
    }
    filtered = [
        e for e in entries
        if not (
            (entry["window_id"] is not None and e.get("window_id") == entry["window_id"]
             and e.get("niri_socket") == entry["niri_socket"])
            or (entry["pid"] is not None and e.get("pid") == entry["pid"] and e.get("kind") == k)
        )
    ]
    filtered.append(entry)
    _write_tracked_raw(filtered, path)
    return entry


def list_tracked_opens(
    check_alive: bool = True,
    path: str = TRACKED_OPENS_FILE,
) -> List[Dict[str, Any]]:
    """Return tracked terminal/GUI opens (newest first) with live liveness check."""
    entries = _read_tracked_raw(path)
    if not entries:
        return []
    win_cache: Dict[str, Optional[set]] = {}
    out: List[Dict[str, Any]] = []
    for raw in reversed(entries):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        alive = True
        if check_alive:
            wid = item.get("window_id")
            sock = item.get("niri_socket") or os.environ.get("NIRI_SOCKET") or ""
            pid = item.get("pid")
            if wid is not None and sock:
                if sock not in win_cache:
                    wins = niri_ipc_query(sock, "Windows")
                    win_cache[sock] = {w.get("id") for w in wins} if isinstance(wins, list) else None
                wset = win_cache.get(sock)
                if wset is not None:
                    alive = int(wid) in wset
                elif pid is not None:
                    alive = os.path.exists(f"/proc/{int(pid)}")
            elif pid is not None:
                alive = os.path.exists(f"/proc/{int(pid)}")
        item["alive"] = alive
        out.append(item)
    return out


def remove_tracked_open(open_id: str, path: str = TRACKED_OPENS_FILE) -> None:
    entries = [e for e in _read_tracked_raw(path) if e.get("id") != open_id]
    _write_tracked_raw(entries, path)


def clear_dead_tracked_opens(path: str = TRACKED_OPENS_FILE) -> int:
    live = [e for e in list_tracked_opens(check_alive=True, path=path) if e.get("alive")]
    live.reverse()
    before = len(_read_tracked_raw(path))
    _write_tracked_raw(live, path)
    return max(0, before - len(live))


def compute_workspace_weight(
    ws_info: Dict[str, Any],
    windows: Optional[List[Dict[str, Any]]] = None,
    tracked_opens: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Compute priority weight for a workspace (focused > active > windows > opens)."""
    w = 0
    if ws_info.get("is_focused"):
        w += 100
    elif ws_info.get("is_active"):
        w += 30
    if ws_info.get("active_window_id") is not None:
        w += 15
    w += 10 * len(windows or ())
    w += 5 * len(tracked_opens or ())
    return w


def _extract_minimized_window_ids(minimized_origins: Any) -> set:
    """Normalize minimized_origins (dict or iterable of window IDs) into a set of ints."""
    wids: set = set()
    if isinstance(minimized_origins, dict):
        items = minimized_origins.keys()
    elif isinstance(minimized_origins, (set, list, tuple)):
        items = minimized_origins
    else:
        return wids
    for k in items:
        try:
            wids.add(int(k))
        except (TypeError, ValueError):
            pass
    return wids


def _build_ws_name_lookup(disp: Dict[str, Any]) -> tuple[Dict[tuple, str], Dict[Any, str]]:
    """Build (head_id_str, ws_id) -> ws_name and global ws_id -> ws_name maps from disp."""
    by_head: Dict[tuple, str] = {}
    global_map: Dict[Any, str] = {}
    for h in (disp.get("heads") or []):
        if not isinstance(h, dict):
            continue
        hid_s = str(h.get("head"))
        for ws in (h.get("workspaces") or []):
            if isinstance(ws, dict) and ws.get("id") is not None:
                name = str(ws.get("name") or ws.get("idx") or "")
                by_head[(hid_s, ws.get("id"))] = name
                global_map.setdefault(ws.get("id"), name)
    ws_by_head_dict = disp.get("workspaces_by_head") or {}
    if isinstance(ws_by_head_dict, dict):
        for hid_s, wlist in ws_by_head_dict.items():
            for ws in (wlist or []):
                if isinstance(ws, dict) and ws.get("id") is not None:
                    name = str(ws.get("name") or ws.get("idx") or "")
                    by_head[(str(hid_s), ws.get("id"))] = name
                    global_map.setdefault(ws.get("id"), name)
    for ws in (disp.get("workspaces") or []):
        if isinstance(ws, dict) and ws.get("id") is not None:
            global_map.setdefault(ws.get("id"), str(ws.get("name") or ws.get("idx") or ""))
    return by_head, global_map


def classify_socket_attachments(
    node_id: str,
    sockets: List[Dict[str, Any]],
    disp: Dict[str, Any],
    tracked_opens: Optional[List[Dict[str, Any]]] = None,
    minimized_origins: Optional[Any] = None,
) -> Dict[str, Any]:
    """Classify tmux sockets into display-attached vs backgrounded across a node."""
    wins_by_head = disp.get("windows_by_head") or {}
    heads = {str(h.get("head")): h for h in (disp.get("heads") or []) if isinstance(h, dict)}
    ws_by_head, ws_global = _build_ws_name_lookup(disp)
    minimized_wids = _extract_minimized_window_ids(minimized_origins)

    all_wins: List[Dict[str, Any]] = []
    for hid_s, wlist in wins_by_head.items():
        if not isinstance(wlist, list):
            continue
        h_disp = (heads.get(str(hid_s)) or {}).get("display") or f"head{hid_s}"
        for w in wlist:
            if isinstance(w, dict):
                ws_id = w.get("workspace_id")
                ws_ref = str(
                    w.get("ws_ref")
                    or w.get("workspace_name")
                    or ws_by_head.get((str(hid_s), ws_id), "")
                    or ws_global.get(ws_id, "")
                    or ""
                )
                all_wins.append({**w, "_head": hid_s, "_display": h_disp, "_ws_ref": ws_ref})

    node_opens = [
        o for o in (tracked_opens or ())
        if isinstance(o, dict) and o.get("node", "local") == node_id and o.get("alive", True)
    ]
    opens_by_wid: Dict[int, Dict[str, Any]] = {}
    for o in node_opens:
        owid = o.get("window_id")
        if owid is not None:
            try:
                opens_by_wid[int(owid)] = o
            except (TypeError, ValueError):
                pass

    attached_by_socket: Dict[str, List[Dict[str, Any]]] = {}
    attached_by_head: Dict[str, List[Dict[str, Any]]] = {}
    backgrounded: set = set()
    attached_sessions: Dict[tuple, Dict[str, Any]] = {}
    socket_split: Dict[str, Dict[str, int]] = {}

    for s in sockets or ():
        if not isinstance(s, dict):
            continue
        sname = str(s.get("name") or "")
        sess_names = [
            str(ss.get("name") or ss.get("session") or "")
            for ss in (s.get("sessions") or [])
            if isinstance(ss, dict)
        ]
        clean_sess_names = [sn for sn in sess_names if sn]
        matches: List[Dict[str, Any]] = []
        for w in all_wins:
            title = str(w.get("title") or "")
            if any(sn and (f"/{sn}" in title or sn in title) for sn in sess_names):
                matches.append({
                    "socket": sname,
                    "head": w.get("_head"),
                    "display": w.get("_display"),
                    "window_id": w.get("id"),
                    "workspace_id": w.get("workspace_id"),
                })
        for o in node_opens:
            lbl = str(o.get("label") or "")
            if any(sn and (f"/{sn}" in lbl or sn == lbl) for sn in sess_names):
                matches.append({
                    "socket": sname,
                    "display": o.get("display") or "host",
                    "ws_ref": o.get("ws_ref") or "",
                    "window_id": o.get("window_id"),
                })
        if matches:
            attached_by_socket[sname] = matches
            for m in matches:
                hk = str(m.get("head") if m.get("head") is not None else m.get("display") or "")
                if hk:
                    attached_by_head.setdefault(hk, []).append(m)
        else:
            backgrounded.add(sname)

        att_cnt = 0
        min_cnt = 0
        bg_cnt = 0
        for sn in clean_sess_names:
            candidates: List[Dict[str, Any]] = []
            for w in all_wins:
                title = str(w.get("title") or "")
                if f"/{sn}" in title or sn in title:
                    wid = w.get("id")
                    wid_int: Optional[int] = None
                    if wid is not None:
                        try:
                            wid_int = int(wid)
                        except (TypeError, ValueError):
                            wid_int = None
                    linked_open = opens_by_wid.get(wid_int) if wid_int is not None else None
                    ws_ref = w.get("_ws_ref") or (str(linked_open.get("ws_ref") or "") if linked_open else "")
                    is_min = (
                        ws_ref == "+temp_float"
                        or (wid_int is not None and wid_int in minimized_wids)
                        or bool(w.get("minimized"))
                        or bool(linked_open and linked_open.get("minimized"))
                    )
                    candidates.append({
                        "display": str(w.get("_display") or "host"),
                        "ws_ref": str(ws_ref),
                        "window_id": wid_int if wid_int is not None else wid,
                        "minimized": is_min,
                        "_source_rank": 0,
                    })
            for o in node_opens:
                lbl = str(o.get("label") or "")
                if f"/{sn}" in lbl or sn == lbl:
                    wid = o.get("window_id")
                    wid_int = None
                    if wid is not None:
                        try:
                            wid_int = int(wid)
                        except (TypeError, ValueError):
                            wid_int = None
                    ws_ref = str(o.get("ws_ref") or "")
                    is_min = (
                        ws_ref == "+temp_float"
                        or (wid_int is not None and wid_int in minimized_wids)
                        or bool(o.get("minimized"))
                    )
                    candidates.append({
                        "display": str(o.get("display") or "host"),
                        "ws_ref": ws_ref,
                        "window_id": wid_int if wid_int is not None else wid,
                        "minimized": is_min,
                        "_source_rank": 1,
                    })
            if candidates:
                candidates.sort(key=lambda c: (1 if c["minimized"] else 0, c["_source_rank"]))
                best = candidates[0]
                attached_sessions[(sname, sn)] = {
                    "display": best["display"],
                    "ws_ref": best["ws_ref"],
                    "window_id": best["window_id"],
                    "minimized": best["minimized"],
                }
                if best["minimized"]:
                    min_cnt += 1
                else:
                    att_cnt += 1
            else:
                bg_cnt += 1

        socket_split[sname] = {
            "attached": att_cnt,
            "minimized": min_cnt,
            "bg": bg_cnt,
            "total": len(clean_sess_names),
        }

    return {
        "attached_by_socket": attached_by_socket,
        "attached_by_head": attached_by_head,
        "backgrounded_sockets": backgrounded,
        "attached_sessions": attached_sessions,
        "socket_split": socket_split,
    }


def _touch_layout_sync() -> None:
    try:
        tmp = f"{LAYOUT_SYNC_STATE_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({"ts": time.time(), "event": "display_routing"}, f)
        os.replace(tmp, LAYOUT_SYNC_STATE_FILE)
    except Exception:
        pass


def list_minimized_origins(path: str = MINIMIZED_ORIGINS_FILE) -> Dict[int, Dict[str, Any]]:
    """Return {window_id: origin_entry} for minimized/backgrounded windows."""
    try:
        with open(path, "r") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            return {int(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def _save_minimized_origins(data: Dict[int, Dict[str, Any]], path: str = MINIMIZED_ORIGINS_FILE) -> None:
    try:
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({str(k): v for k, v in data.items()}, f)
        os.replace(tmp, path)
    except Exception:
        pass


def minimize_window_to_temp(
    sock_path: Optional[str],
    window_id: int,
    origin_display: str = "",
    origin_ws: str = "",
    origin_layout: str = "",
    label: str = "",
    path: str = MINIMIZED_ORIGINS_FILE,
) -> bool:
    """Move a window to +temp_float while saving its origin for 1-key restore."""
    wid = int(window_id)
    if not origin_ws and sock_path:
        wss = niri_ipc_query(sock_path, "Workspaces") or []
        wins = niri_ipc_query(sock_path, "Windows") or []
        w_obj = next((w for w in wins if w.get("id") == wid), None)
        ws_id = w_obj.get("workspace_id") if w_obj else None
        ws_obj = next((ws for ws in wss if ws.get("id") == ws_id), None)
        if ws_obj:
            origin_ws = str(ws_obj.get("name") or ws_obj.get("idx") or "")
    if not origin_layout and origin_ws:
        origin_layout = read_shared_ws_layout_mode(origin_ws) or ""
    ok = niri_ipc_action(sock_path, {
        "MoveWindowToWorkspace": {
            "window_id": wid,
            "reference": {"Name": "+temp_float"},
            "focus": False,
        }
    })
    if ok:
        origins = list_minimized_origins(path)
        origins[wid] = {
            "window_id": wid,
            "niri_socket": sock_path or os.environ.get("NIRI_SOCKET") or "",
            "origin_display": origin_display or os.environ.get("WAYLAND_DISPLAY") or "host",
            "origin_ws": origin_ws or "Term",
            "origin_layout": origin_layout,
            "label": label,
            "ts": time.time(),
        }
        _save_minimized_origins(origins, path)
        _touch_layout_sync()
    return ok


def restore_minimized_window(
    window_id: int,
    sock_path: Optional[str] = None,
    path: str = MINIMIZED_ORIGINS_FILE,
) -> Optional[Dict[str, Any]]:
    """Restore a minimized window back to its saved origin workspace and layout."""
    wid = int(window_id)
    origins = list_minimized_origins(path)
    entry = origins.get(wid)
    if not entry:
        return None
    sock = sock_path or entry.get("niri_socket") or os.environ.get("NIRI_SOCKET")
    origin_ws = entry.get("origin_ws") or "Term"
    ref_obj = {"Index": int(origin_ws)} if str(origin_ws).isdigit() else {"Name": str(origin_ws)}
    ok = niri_ipc_action(sock, {
        "MoveWindowToWorkspace": {
            "window_id": wid,
            "reference": ref_obj,
            "focus": True,
        }
    })
    if not ok:
        return None
    origin_layout = entry.get("origin_layout") or ""
    if origin_layout in ("tile", "nest", "stack"):
        apply_slot_workspace_layout(sock, origin_ws, origin_layout)
    origins.pop(wid, None)
    _save_minimized_origins(origins, path)
    _touch_layout_sync()
    return entry


def pick_smart_workspace(
    sock_path: Optional[str] = None,
    project_hint: str = "",
    workspaces: Optional[List[Dict[str, Any]]] = None,
    windows: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Smart Auto-Space: project match -> active/focused -> least-crowded non-temp workspace."""
    wss = workspaces if workspaces is not None else (niri_ipc_query(sock_path, "Workspaces") or [])
    eligible = [
        ws for ws in wss
        if isinstance(ws, dict) and (ws.get("name") or str(ws.get("idx") or "")) not in ("", "+temp_float")
    ]
    if not eligible:
        return None
    hint = str(project_hint or "").strip().lower()
    if hint:
        for ws in eligible:
            wname = str(ws.get("name") or "").strip().lower()
            if wname and (wname == hint or hint in wname or wname in hint):
                return str(ws.get("name") or ws.get("idx"))
    foc = next((ws for ws in eligible if ws.get("is_focused")), None) or next(
        (ws for ws in eligible if ws.get("is_active")), None
    )
    if foc:
        return str(foc.get("name") or foc.get("idx"))
    wins = windows if windows is not None else (niri_ipc_query(sock_path, "Windows") or [])
    counts: Dict[Any, int] = {}
    for w in wins:
        if isinstance(w, dict):
            counts[w.get("workspace_id")] = counts.get(w.get("workspace_id"), 0) + 1
    eligible.sort(key=lambda ws: (counts.get(ws.get("id"), 0), ws.get("idx", 0)))
    best = eligible[0]
    return str(best.get("name") or best.get("idx"))


def run_remote_niri_action(node_id: str, niri_args: List[str]) -> bool:
    """Execute a `niri msg action ...` command on a remote node via proxy_to_node or ssh."""
    if not node_id or node_id == "local":
        return False
    try:
        from common.remote_exec import proxy_to_node
        rc = proxy_to_node("niri", node_id, ["msg", "action", *niri_args])
        if rc == 0:
            return True
    except Exception:
        pass
    try:
        r = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", node_id, "niri", "msg", "action", *niri_args],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4,
        )
        return r.returncode == 0
    except Exception:
        return False


def probe_remote_node_displays(node_id: str, timeout: float = 2.5) -> Optional[Dict[str, Any]]:
    """Query remote/VM node workspaces & windows via niri msg -j (returns None if unreachable)."""
    if not node_id or node_id == "local":
        return None
    def _run_json(cmd_args: List[str]) -> Any:
        # Support docker/orb/lima prefixes or direct SSH node IDs cleanly.
        if node_id.startswith("docker:"):
            argv = ["docker", "exec", node_id.removeprefix("docker:"), *cmd_args]
        elif node_id.startswith("orb:"):
            argv = ["orb", "-m", node_id.removeprefix("orb:"), *cmd_args]
        elif node_id.startswith("lima:"):
            argv = ["limactl", "shell", node_id.removeprefix("lima:"), *cmd_args]
        else:
            argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", node_id, *cmd_args]
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout)
        except Exception:
            pass
        return None

    wss = _run_json(["niri", "msg", "-j", "workspaces"])
    if not isinstance(wss, list):
        return None
    wins = _run_json(["niri", "msg", "-j", "windows"])
    return {
        "node": node_id,
        "workspaces": wss,
        "windows": wins if isinstance(wins, list) else [],
        "probed_at": time.time(),
    }


def open_terminal_fallback(cmd: List[str], cwd: Optional[str] = None, title: str = "") -> bool:
    """Portable terminal open fallback for non-niri/non-foot POSIX hosts (macOS, BSD, Solaris, WSL)."""
    if not cmd:
        return False
    shell_cmd = " ".join(subprocess.list2cmdline([c]) if " " in c else c for c in cmd)
    if os.environ.get("TMUX") and shutil.which("tmux"):
        argv = ["tmux", "new-window", "-d"]
        if title:
            argv.extend(["-n", title[:24]])
        if cwd and os.path.isdir(cwd):
            argv.extend(["-c", cwd])
        argv.append(shell_cmd)
        try:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            pass
    term_env = (os.environ.get("TERMINAL") or "").strip()
    if term_env and shutil.which(term_env):
        try:
            subprocess.Popen([term_env, "-e", *cmd], cwd=cwd or None, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            pass
    if sys.platform == "darwin" and shutil.which("open"):
        try:
            subprocess.Popen(["open", "-a", "Terminal", cwd or os.getcwd()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            pass
    if shutil.which("xterm"):
        try:
            subprocess.Popen(["xterm", "-e", *cmd], cwd=cwd or None, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            pass
    return False


_TERM_APP_IDS = frozenset({
    "foot", "footclient", "kitty", "alacritty", "wezterm", "org.wezfurlong.wezterm", "ghostty",
})

_TERM_DISCOVERY_CACHE_LOCK = threading.Lock()
_TERM_DISCOVERY_CACHE: Dict[str, tuple] = {}
TERM_DISCOVERY_CACHE_TTL = 1.0


def invalidate_terminal_discovery_cache() -> None:
    """Drop cached tmux client and PID children maps used by terminal window discovery."""
    with _TERM_DISCOVERY_CACHE_LOCK:
        _TERM_DISCOVERY_CACHE.clear()


def _list_tmux_clients_map(
    use_cache: bool = True,
    ttl: float = TERM_DISCOVERY_CACHE_TTL,
) -> Dict[int, Dict[str, str]]:
    """Map tmux client PID -> {session, pane_id, socket} across default and named tmux sockets."""
    now = time.monotonic()
    if use_cache and ttl > 0:
        with _TERM_DISCOVERY_CACHE_LOCK:
            entry = _TERM_DISCOVERY_CACHE.get("tmux_clients")
            if entry is not None and (now - entry[0]) <= ttl:
                return dict(entry[1])
    out: Dict[int, Dict[str, str]] = {}
    if not shutil.which("tmux"):
        if use_cache and ttl > 0:
            with _TERM_DISCOVERY_CACHE_LOCK:
                _TERM_DISCOVERY_CACHE["tmux_clients"] = (now, out)
        return out
    sockets: List[Optional[str]] = [None]
    try:
        uid = os.getuid()
        base = os.environ.get("TMUX_TMPDIR") or "/tmp"
        sock_dir = Path(base) / f"tmux-{uid}"
        if sock_dir.is_dir():
            for p in sorted(sock_dir.iterdir()):
                if p.is_socket():
                    sockets.append(str(p))
    except Exception:
        pass
    seen_socks = set()
    for sock in sockets:
        if sock in seen_socks:
            continue
        seen_socks.add(sock)
        cmd = ["tmux"] + (["-S", sock] if sock else []) + [
            "list-clients", "-F", "#{client_pid}\t#{session_name}\t#{pane_id}",
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=1.5)
            if r.returncode != 0:
                continue
            for ln in r.stdout.splitlines():
                parts = ln.split("\t")
                if len(parts) >= 3 and parts[0].strip().isdigit():
                    out[int(parts[0].strip())] = {
                        "session": parts[1].strip(),
                        "pane_id": parts[2].strip(),
                        "socket": sock or "",
                    }
        except Exception:
            pass
    if use_cache and ttl > 0:
        with _TERM_DISCOVERY_CACHE_LOCK:
            _TERM_DISCOVERY_CACHE["tmux_clients"] = (now, out)
    return dict(out)


def _build_pid_children_map(
    use_cache: bool = True,
    ttl: float = TERM_DISCOVERY_CACHE_TTL,
) -> Dict[int, List[int]]:
    """Portable POSIX parent->children PID map using `ps -eo pid=,ppid=`."""
    now = time.monotonic()
    if use_cache and ttl > 0:
        with _TERM_DISCOVERY_CACHE_LOCK:
            entry = _TERM_DISCOVERY_CACHE.get("pid_children")
            if entry is not None and (now - entry[0]) <= ttl:
                return dict(entry[1])
    children: Dict[int, List[int]] = {}
    try:
        r = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, timeout=1.5)
        if r.returncode != 0:
            if use_cache and ttl > 0:
                with _TERM_DISCOVERY_CACHE_LOCK:
                    _TERM_DISCOVERY_CACHE["pid_children"] = (now, children)
            return children
        for ln in r.stdout.splitlines():
            parts = ln.split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                children.setdefault(int(parts[1]), []).append(int(parts[0]))
    except Exception:
        pass
    if use_cache and ttl > 0:
        with _TERM_DISCOVERY_CACHE_LOCK:
            _TERM_DISCOVERY_CACHE["pid_children"] = (now, children)
    return dict(children)


def _find_descendant_tmux_client(
    root_pid: int,
    clients: Dict[int, Dict[str, str]],
    children: Dict[int, List[int]],
) -> Optional[Dict[str, str]]:
    if not root_pid or not clients:
        return None
    seen = set()
    stack = [root_pid]
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if p in clients:
            return clients[p]
        for ch in children.get(p, ()):
            stack.append(ch)
    return None


def discover_live_terminal_windows(
    targets: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Discover live open terminal windows on local Niri slots with tmux/kitty-rpc viewport info."""
    slots = targets if targets is not None else discover_local_display_targets()
    if not slots:
        return []
    rt_dir = Path(resolve_runtime_dir())
    clients = _list_tmux_clients_map()
    children = _build_pid_children_map() if clients else {}
    results: List[Dict[str, Any]] = []
    seen_win_keys: set = set()
    for slot in slots:
        sock = slot.get("niri_socket") or ""
        disp = slot.get("wayland_display") or "wayland-1"
        wss_by_id = {
            ws.get("id"): (ws.get("name") or str(ws.get("idx") or ""))
            for ws in (slot.get("workspaces") or []) if isinstance(ws, dict)
        }
        wins = niri_ipc_query(sock, "Windows") or []
        if not isinstance(wins, list):
            continue
        for w in wins:
            if not isinstance(w, dict):
                continue
            app = str(w.get("app_id") or "").strip()
            if app.lower() not in _TERM_APP_IDS:
                continue
            wid = w.get("id")
            if wid is not None:
                wkey = (disp, str(wid))
                if wkey in seen_win_keys:
                    continue
                seen_win_keys.add(wkey)
            pid = w.get("pid")
            ws_ref = wss_by_id.get(w.get("workspace_id"), "")
            title = str(w.get("title") or app or f"win-{wid}")
            tmux_tgt = _find_descendant_tmux_client(int(pid), clients, children) if pid else None
            # Fallback match by session name prefix in window title (e.g. `agy-3352093 → ...`)
            if not tmux_tgt and clients:
                for cinfo in clients.values():
                    sess = cinfo.get("session") or ""
                    if sess and (title.startswith(sess) or f" {sess} " in title):
                        tmux_tgt = cinfo
                        break
            kitty_sock = ""
            if app.lower() == "kitty" and pid and not tmux_tgt:
                cand = rt_dir / f"kitty.sock-{pid}"
                if cand.exists():
                    kitty_sock = str(cand)
            if tmux_tgt:
                vmode = "tmux"
            elif app.lower() in ("foot", "footclient"):
                vmode = "foot==tmux"
            elif app.lower() == "kitty" and kitty_sock:
                vmode = "kitty_rpc"
            else:
                vmode = "none"
            results.append({
                "id": f"live:{wid}",
                "kind": "term",
                "app_id": app,
                "label": title[:48],
                "display": disp,
                "ws_ref": ws_ref,
                "window_id": wid,
                "pid": pid,
                "niri_socket": sock,
                "node": "local",
                "alive": True,
                "tmux_target": tmux_tgt,
                "kitty_socket": kitty_sock,
                "viewport_mode": vmode,
            })
    return results


def capture_terminal_viewport(item: Dict[str, Any], max_lines: int = 36) -> List[str]:
    """Capture live viewport lines via tmux pane (foot==tmux) or kitty @ get-text RPC."""
    if not isinstance(item, dict):
        return []
    tmux_tgt = item.get("tmux_target")
    if isinstance(tmux_tgt, dict) and tmux_tgt.get("pane_id") and shutil.which("tmux"):
        try:
            tmux_cmd = ["tmux"]
            if tmux_tgt.get("socket"):
                tmux_cmd += ["-S", str(tmux_tgt["socket"])]
            tmux_cmd += ["capture-pane", "-p", "-e", "-t", str(tmux_tgt["pane_id"]), "-S", f"-{max(8, max_lines)}"]
            r = subprocess.run(
                tmux_cmd,
                capture_output=True, text=True, timeout=1.5,
            )
            if r.returncode == 0 and r.stdout:
                lines = r.stdout.rstrip("\n").splitlines()
                return lines[-max_lines:]
        except Exception:
            pass
    kitty_sock = str(item.get("kitty_socket") or "").strip()
    if kitty_sock and os.path.exists(kitty_sock) and shutil.which("kitty"):
        try:
            to_arg = kitty_sock if kitty_sock.startswith("unix:") else f"unix:{kitty_sock}"
            r = subprocess.run(
                ["kitty", "@", "--to", to_arg, "get-text", "--extent=screen"],
                capture_output=True, text=True, timeout=1.5,
            )
            if r.returncode == 0 and r.stdout:
                lines = r.stdout.rstrip("\n").splitlines()
                return lines[-max_lines:]
        except Exception:
            pass
    return []


_UNIX_SOCK_CACHE_LOCK = threading.Lock()
_UNIX_SOCK_CACHE: Dict[str, tuple] = {}


def invalidate_unix_socket_cache(sock_path: Optional[str] = None) -> None:
    """Drop cached AF_UNIX socket liveness probe results for a path (or all paths)."""
    with _UNIX_SOCK_CACHE_LOCK:
        if sock_path is None:
            _UNIX_SOCK_CACHE.clear()
        else:
            _UNIX_SOCK_CACHE.pop(str(sock_path), None)


def probe_unix_socket_alive(sock_path: str, ttl: float = 15.0) -> bool:
    """Fast (<0.2ms) AF_UNIX connect probe with thread-safe TTL cache (zero subprocesses)."""
    sp = str(sock_path or "").strip()
    if not sp:
        return False
    now = time.monotonic()
    if ttl > 0:
        with _UNIX_SOCK_CACHE_LOCK:
            entry = _UNIX_SOCK_CACHE.get(sp)
            if entry is not None and (now - entry[0]) <= ttl:
                return bool(entry[1])
    alive = False
    try:
        st = os.stat(sp)
        if stat.S_ISSOCK(st.st_mode):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.05)
                s.connect(sp)
                alive = True
    except Exception:
        alive = False
    if ttl > 0:
        with _UNIX_SOCK_CACHE_LOCK:
            _UNIX_SOCK_CACHE[sp] = (now, alive)
    return alive


def auto_tile_bulk_windows(sock_path: Optional[str], window_ids: List[int]) -> bool:
    """Auto-tile newly opened bulk windows across columns using Niri IPC."""
    wids = [int(w) for w in (window_ids or []) if w is not None]
    n = len(wids)
    if n < 2:
        return False

    any_ok = False
    if n == 2:
        for wid in wids:
            if niri_ipc_action(sock_path, {"FocusWindow": {"id": wid}}):
                any_ok = True
                if niri_ipc_action(sock_path, {"SetColumnWidth": {"Proportion": 0.5}}):
                    any_ok = True
        return any_ok

    if n == 3:
        for wid in wids:
            if niri_ipc_action(sock_path, {"FocusWindow": {"id": wid}}):
                any_ok = True
                if niri_ipc_action(sock_path, {"SetColumnWidth": {"Proportion": 0.333}}):
                    any_ok = True
        return any_ok

    for wid in wids[:2]:
        if niri_ipc_action(sock_path, {"FocusWindow": {"id": wid}}):
            any_ok = True
            if niri_ipc_action(sock_path, {"SetColumnWidth": {"Proportion": 0.5}}):
                any_ok = True
    for wid in wids[2:]:
        if niri_ipc_action(sock_path, {"FocusWindow": {"id": wid}}):
            any_ok = True
            if niri_ipc_action(sock_path, {"ConsumeOrExpelWindowLeft": {}}):
                any_ok = True
    return any_ok
