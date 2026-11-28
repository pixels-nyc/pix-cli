"""Bulk terminal spawner for trix (Ctrl+E foot / Ctrl+O kitty).

Encapsulates multi-socket dead-terminal reaping, fast AF_UNIX foot server
pre-warming, and the off-TUI-thread bulk open pipeline (auto-waking hibernated
sessions, batched niri map-waiting, smart workspace placement, auto-tiling,
and focus management).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from magic.display_routing import (
    niri_ipc_action,
    niri_ipc_query,
    pick_smart_workspace,
    record_tracked_open,
)

# Max windows per shared foot server. One server multiplexes all its clients
# in a single process, so a busy agent scroll stalls every window on it.
FOOT_SERVER_CAP = 5

# Local fallback TTL cache for AF_UNIX probing when display_routing lacks it.
_LOCAL_PROBE_CACHE: Dict[str, Tuple[float, bool]] = {}
_LOCAL_PROBE_LOCK = threading.Lock()


def _local_probe_unix_socket_alive(sock_path: str, ttl: float = 15.0) -> bool:
    """Fast AF_UNIX connect probe with short TTL cache (zero subprocesses)."""
    if not sock_path:
        return False
    now = time.monotonic()
    if ttl > 0:
        with _LOCAL_PROBE_LOCK:
            cached = _LOCAL_PROBE_CACHE.get(sock_path)
            if cached is not None and (now - cached[0]) <= ttl:
                return cached[1]
    alive = False
    try:
        st = os.stat(sock_path)
        if stat.S_ISSOCK(st.st_mode):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.05)
                s.connect(sock_path)
                alive = True
    except Exception:
        alive = False
    if ttl > 0:
        with _LOCAL_PROBE_LOCK:
            _LOCAL_PROBE_CACHE[sock_path] = (now, alive)
    return alive


try:
    from magic.display_routing import probe_unix_socket_alive  # type: ignore[attr-defined]
except ImportError:
    probe_unix_socket_alive = _local_probe_unix_socket_alive

try:
    from magic.display_routing import auto_tile_bulk_windows  # type: ignore[attr-defined]
except ImportError:
    def auto_tile_bulk_windows(sock_path: Optional[str], window_ids: List[int]) -> bool:
        """Fallback no-op when display_routing.auto_tile_bulk_windows is unavailable."""
        return False


def foot_server_socket_path(shard: int = 0, wayland_display: Optional[str] = None) -> str:
    """Rendezvous path for a trix bulk-open foot server shard (per display slot)."""
    rdir = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    base = rdir if rdir and os.path.isdir(rdir) else tempfile.gettempdir()
    disp = (wayland_display or os.environ.get("WAYLAND_DISPLAY") or "").strip()
    cur_disp = (os.environ.get("WAYLAND_DISPLAY") or "").strip()
    if disp and disp != cur_disp:
        safe = re.sub(r"[^a-zA-Z0-9._-]", "_", disp)
        name = f"trix-foot-{safe}.sock" if shard == 0 else f"trix-foot-{safe}-{shard}.sock"
    else:
        name = "trix-foot.sock" if shard == 0 else f"trix-foot-{shard}.sock"
    if base == rdir:
        return os.path.join(base, name)
    return os.path.join(base, f"{name}-{os.getuid()}")


def _default_tmux_base_cmd(sock: str) -> List[str]:
    """Build default tmux base command for a named socket."""
    s = (sock or "default").strip() or "default"
    if s == "default":
        return ["tmux"]
    sock_path = os.path.expanduser(f"~/.config/tmux/sockets/{s}")
    if os.path.exists(sock_path):
        return ["tmux", "-S", sock_path]
    return ["tmux", "-L", s]


def _default_terminal_attach_cmd(
    target: Dict[str, Any],
    tmux_base_cmd_fn: Optional[Callable[[str], List[str]]] = None,
) -> Optional[str]:
    """Build an `exec`-prefixed shell command that attaches one tmux target."""
    import shlex

    node = str(target.get("node") or "local")
    session = target.get("session") or target.get("name")
    if not session:
        return None
    sock = str(target.get("socket") or "default")
    win_idx = (
        target.get("index")
        if target.get("type") == "window"
        else target.get("window_index")
    )
    pane_id = target.get("pane_id")
    q_sess = shlex.quote(str(session))
    if node == "local":
        cmd_fn = tmux_base_cmd_fn or _default_tmux_base_cmd
        base = " ".join(cmd_fn(sock))
        select_cmds = []
        if win_idx is not None and str(win_idx).isdigit():
            select_cmds.append(f"{base} select-window -t {q_sess}:{win_idx} 2>/dev/null || true")
        if pane_id:
            select_cmds.append(f"{base} select-pane -t {shlex.quote(str(pane_id))} 2>/dev/null || true")
        pre_cmd = "; ".join(select_cmds) + "; " if select_cmds else ""
        return f"{pre_cmd}exec {base} attach -t {q_sess} -f single-commands"
    select_cmds = []
    if win_idx is not None and str(win_idx).isdigit():
        select_cmds.append(f"tmux select-window -t {q_sess}:{win_idx} 2>/dev/null || true")
    if pane_id:
        select_cmds.append(f"tmux select-pane -t {shlex.quote(str(pane_id))} 2>/dev/null || true")
    pre_cmd = "; ".join(select_cmds) + "; " if select_cmds else ""
    return f"ssh -t {shlex.quote(node)} '{pre_cmd}tmux -u attach -t {q_sess}'"


def _default_find_duplicate_window(
    niri_socket: Optional[str],
    base_title: str,
    session_name: Optional[str] = None,
    windows: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Find an already-open window matching base_title or session_name on niri_socket."""
    wins = windows if windows is not None else niri_ipc_query(niri_socket, "Windows", use_cache=False)
    if not isinstance(wins, list):
        return None
    needle = (base_title or "").strip()
    sess = (session_name or "").strip()
    for w in wins:
        w_title = (w.get("title") or "").strip()
        if not w_title:
            continue
        if needle and needle in w_title:
            return w
        if sess and f"/{sess}" in w_title and "󰚩" in w_title:
            return w
    return None


def _ws_reference_obj(ws_ref: str) -> Dict[str, Any]:
    return {"Index": int(ws_ref)} if str(ws_ref).isdigit() else {"Name": str(ws_ref)}


def _focus_opened_window(title: str, niri_socket: Optional[str] = None) -> bool:
    """Focus a newly opened window by title on niri_socket."""
    wins = niri_ipc_query(niri_socket, "Windows", use_cache=False)
    if isinstance(wins, list):
        for w in wins:
            if title in (w.get("title") or "") and w.get("id") is not None:
                if niri_ipc_action(niri_socket, {"FocusWindow": {"id": int(w["id"])}}):
                    return True
    env = dict(os.environ)
    if niri_socket:
        env["NIRI_SOCKET"] = niri_socket
    for flag in ("--title", "--title-matches"):
        try:
            r = subprocess.run(
                ["niri", "msg", "action", "focus-window", flag, title],
                capture_output=True,
                timeout=3,
                env=env,
            )
            if r.returncode == 0:
                return True
        except Exception:
            pass
    return False


def reap_dead_terminals_multi_socket(
    label: str,
    targets: List[Dict[str, Any]],
    tmux_base_cmd_fn: Optional[Callable[[str], List[str]]] = None,
) -> int:
    """Kill orphan terminal windows whose tmux attach client is gone across ALL sockets.

    Groups local ``targets`` by ``socket`` (default ``"default"``), queries
    ``tmux list-clients -F #{client_session}`` per unique socket in parallel,
    collects dead sessions across all tagged sockets, and reaps orphaned
    terminal processes matching ``label``, ``"attach"``, and the dead session.
    """
    if not label or not targets:
        return 0
    cmd_fn = tmux_base_cmd_fn or _default_tmux_base_cmd
    by_socket: Dict[str, set[str]] = {}
    for t in targets:
        if not isinstance(t, dict):
            continue
        if str(t.get("node") or "local") != "local":
            continue
        sess = str(t.get("session") or t.get("name") or "").strip()
        if not sess:
            continue
        sock = str(t.get("socket") or "default").strip() or "default"
        by_socket.setdefault(sock, set()).add(sess)

    if not by_socket:
        return 0

    def _query_socket(sock_name: str) -> Tuple[str, Optional[set[str]]]:
        try:
            r = subprocess.run(
                cmd_fn(sock_name) + ["list-clients", "-F", "#{client_session}"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if r.returncode != 0:
                return sock_name, None
            return sock_name, set((r.stdout or "").split())
        except Exception:
            return sock_name, None

    dead_sessions: set[str] = set()
    if len(by_socket) == 1:
        only_sock = next(iter(by_socket))
        _, live = _query_socket(only_sock)
        if live is not None:
            dead_sessions |= (by_socket[only_sock] - live)
    else:
        with ThreadPoolExecutor(max_workers=min(6, len(by_socket))) as pool:
            for sock_name, live in pool.map(_query_socket, list(by_socket.keys())):
                if live is not None:
                    dead_sessions |= (by_socket[sock_name] - live)

    if not dead_sessions:
        return 0

    try:
        procs = subprocess.run(
            ["ps", "-eo", "pid,args"],
            capture_output=True,
            text=True,
            timeout=3.0,
        ).stdout.splitlines()
    except Exception:
        return 0

    me = str(os.getpid())
    killed = 0
    for line in procs[1:]:
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid, args = parts
        if pid == me or label not in args or "attach" not in args:
            continue
        if any(s in args for s in dead_sessions):
            try:
                os.kill(int(pid), 9)
                killed += 1
            except Exception:
                pass
    return killed


def prewarm_foot_server_async(
    sock_path: str,
    env: Optional[Dict[str, str]] = None,
    probe_fn: Optional[Callable[[str], bool]] = None,
) -> None:
    """Pre-warm a shared foot server socket on a daemon thread without blocking."""
    if not sock_path:
        return
    spawn_env = dict(env if env is not None else os.environ)
    probe = probe_fn or probe_unix_socket_alive

    def _worker() -> None:
        try:
            if probe(sock_path):
                return
            if not spawn_env.get("WAYLAND_DISPLAY"):
                return
            foot = shutil.which("foot")
            if not foot:
                return
            try:
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
            except Exception:
                pass
            subprocess.Popen(
                [foot, f"--server={sock_path}"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=spawn_env,
            )
        except Exception:
            pass

    threading.Thread(
        target=_worker,
        name="trix-foot-prewarm",
        daemon=True,
    ).start()


def ensure_foot_server(
    sock_path: str,
    env: Optional[Dict[str, str]] = None,
    probe_fn: Optional[Callable[[str], bool]] = None,
    wait_timeout: float = 2.0,
) -> bool:
    """Ensure a shared foot server is listening via fast AF_UNIX probe (no footclient true)."""
    if not sock_path:
        return False
    probe = probe_fn or probe_unix_socket_alive
    if probe(sock_path):
        return True
    spawn_env = dict(env if env is not None else os.environ)
    if not spawn_env.get("WAYLAND_DISPLAY"):
        return False
    foot = shutil.which("foot")
    if not foot:
        return False
    try:
        if os.path.exists(sock_path):
            os.unlink(sock_path)
    except Exception:
        pass
    try:
        subprocess.Popen(
            [foot, f"--server={sock_path}"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=spawn_env,
        )
    except Exception:
        return False

    deadline = time.monotonic() + max(0.0, wait_timeout)
    while time.monotonic() < deadline:
        if probe(sock_path):
            return True
        time.sleep(0.05)
    return bool(probe(sock_path))


def run_bulk_open_worker(
    targets: List[Dict[str, Any]],
    *,
    mode: str = "full",
    target_wdisp: Optional[str] = None,
    target_niri_sock: Optional[str] = None,
    disp_label: str = "current",
    target_ws_ref: Optional[str] = None,
    target_layout_mode: Optional[str] = None,
    dup_policy: str = "skip",
    background: bool = False,
    auto_tile: bool = True,
    stagger_s: float = 0.025,
    map_timeout: float = 0.6,
    map_poll_interval: float = 0.04,
    foot_server_cap: int = FOOT_SERVER_CAP,
    env: Optional[Dict[str, str]] = None,
    attach_cmd_fn: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
    tmux_base_cmd_fn: Optional[Callable[[str], List[str]]] = None,
    wake_hibernated_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
    find_dup_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
    apply_layout_fn: Optional[Callable[[Optional[str], str, str], None]] = None,
    probe_fn: Optional[Callable[[str], bool]] = None,
    foot_sock_path_fn: Optional[Callable[..., str]] = None,
    ensure_foot_server_fn: Optional[Callable[..., bool]] = None,
    popen_fn: Optional[Callable[..., Any]] = None,
    niri_query_fn: Optional[Callable[..., Any]] = None,
    niri_action_fn: Optional[Callable[..., bool]] = None,
    wait_mapped_fn: Optional[Callable[..., Any]] = None,
    focus_window_fn: Optional[Callable[..., bool]] = None,
    reap_fn: Optional[Callable[[str, List[Dict[str, Any]]], int]] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    done_cb: Optional[Callable[[Dict[str, Any], str], None]] = None,
    sync: bool = False,
) -> Optional[Dict[str, Any]]:
    """Run the bulk terminal open pipeline off the TUI thread (or synchronously when sync=True)."""

    def _nquery(req: str) -> Any:
        if niri_query_fn is not None:
            try:
                return niri_query_fn(target_niri_sock, req, use_cache=False)
            except TypeError:
                return niri_query_fn(target_niri_sock, req)
        return niri_ipc_query(target_niri_sock, req, use_cache=False)

    def _naction(act: Dict[str, Any]) -> bool:
        if niri_action_fn is not None:
            return bool(niri_action_fn(target_niri_sock, act))
        return bool(niri_ipc_action(target_niri_sock, act))

    popen = popen_fn or subprocess.Popen

    def _execute() -> Dict[str, Any]:
        spawn_env = dict(env if env is not None else os.environ)
        if target_wdisp:
            spawn_env["WAYLAND_DISPLAY"] = target_wdisp
        if target_niri_sock:
            spawn_env["NIRI_SOCKET"] = target_niri_sock

        # Step A: Auto-wake any hibernated_session targets.
        woke = 0
        live_targets: List[Dict[str, Any]] = []
        for t in targets or []:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "hibernated_session":
                if wake_hibernated_fn is None:
                    continue
                try:
                    res = wake_hibernated_fn(t)
                except Exception:
                    res = False
                if not res:
                    continue
                woken = dict(res) if isinstance(res, dict) else dict(t)
                woken["type"] = "session"
                woken.setdefault("node", "local")
                woken["socket"] = str(woken.get("socket") or woken.get("harness") or "agy")
                sess_nm = str(woken.get("session") or woken.get("name") or "")
                if sess_nm:
                    woken["session"] = sess_nm
                live_targets.append(woken)
                woke += 1
            else:
                live_targets.append(dict(t))

        # Step B: Ensure foot server shard(s) using fast AF_UNIX probe.
        if mode == "fast":
            cap = max(1, int(foot_server_cap or FOOT_SERVER_CAP))
            shards: List[str] = []
            ok = True
            for i in range(0, max(1, len(live_targets)), cap):
                shard_idx = i // cap
                if foot_sock_path_fn is not None:
                    try:
                        sock_path = foot_sock_path_fn(shard_idx, wayland_display=target_wdisp)
                    except TypeError:
                        sock_path = foot_sock_path_fn(shard_idx)
                else:
                    sock_path = foot_server_socket_path(shard_idx, wayland_display=target_wdisp)
                if ensure_foot_server_fn is not None:
                    ensured = bool(ensure_foot_server_fn(sock_path, env=spawn_env))
                else:
                    ensured = ensure_foot_server(sock_path, env=spawn_env, probe_fn=probe_fn)
                if not ensured:
                    ok = False
                    break
                shards.append(sock_path)
            if ok and shards:
                footclient = shutil.which("footclient") or "footclient"
                spawn_counter = [0]

                def mk_cmd(title: str, cmd: str) -> List[str]:
                    idx = spawn_counter[0] // cap
                    spawn_counter[0] += 1
                    return [footclient, "-s", shards[idx], "-T", title, "bash", "-c", cmd]
            else:
                foot_bin = shutil.which("foot") or "foot"

                def mk_cmd(title: str, cmd: str) -> List[str]:
                    return [foot_bin, "-T", title, "bash", "-c", cmd]

            label = "foot"
        else:
            def mk_cmd(title: str, cmd: str) -> List[str]:
                return ["kitty", "--class=pixos-floating-hud", "-T", title, "bash", "-c", cmd]

            label = "kitty"

        # Step C: Single uncached Niri Windows query for duplicate detection.
        existing_windows = (
            _nquery("Windows")
            if dup_policy == "skip"
            else None
        )
        target_ws_id = None
        if target_ws_ref and dup_policy == "skip":
            wss = _nquery("Workspaces") or []
            for ws in wss:
                if ws.get("name") == target_ws_ref or str(ws.get("idx")) == str(target_ws_ref):
                    target_ws_id = ws.get("id")
                    break

        dup_finder = find_dup_fn or _default_find_duplicate_window
        cmd_builder = attach_cmd_fn or (lambda tgt: _default_terminal_attach_cmd(tgt, tmux_base_cmd_fn))

        opened = 0
        skipped_dups = 0
        moved_dups = 0
        first_title = ""
        first_dup_id = None
        first_is_dup = False
        dup_ids: List[int] = []
        spawned_entries: List[Dict[str, Any]] = []
        to_spawn: List[Tuple[int, Dict[str, Any], str, str, str]] = []

        temp_float_ws_ids = set()
        if dup_policy == "skip":
            try:
                _wss_all = _nquery("Workspaces") or []
                for _w in _wss_all:
                    if str(_w.get("name") or "") == "+temp_float":
                        temp_float_ws_ids.add(_w.get("id"))
            except Exception:
                pass

        # Partition duplicates vs targets to spawn before reaping/spawning.
        for idx_t, t in enumerate(live_targets):
            attach_cmd = cmd_builder(t)
            if not attach_cmd:
                continue
            sess_name = str(t.get("session") or t.get("name") or "")
            rank_n = t.get("_rank") or t.get("rank")
            base_title = f"󰚩 {t.get('node', 'local')}/{sess_name}"
            dup = (
                dup_finder(
                    target_niri_sock,
                    base_title,
                    session_name=sess_name,
                    windows=existing_windows,
                )
                if dup_policy == "skip"
                else None
            )
            if dup is not None:
                skipped_dups += 1
                dup_id = dup.get("id")
                if dup_id is not None:
                    dup_ids.append(int(dup_id))
                    if first_dup_id is None:
                        first_dup_id = dup_id
                    if idx_t == 0:
                        first_is_dup = True
                is_minimized_dup = dup.get("workspace_id") in temp_float_ws_ids
                pull_ref = target_ws_ref
                if not pull_ref and is_minimized_dup:
                    # Un-minimize from +temp_float to currently focused workspace if known.
                    try:
                        for _w in (_nquery("Workspaces") or []):
                            if _w.get("is_focused") and str(_w.get("name") or "") != "+temp_float":
                                pull_ref = _w.get("name") or str(_w.get("idx"))
                                break
                    except Exception:
                        pass
                if (
                    pull_ref
                    and dup_id is not None
                    and (target_ws_id is None or dup.get("workspace_id") != target_ws_id)
                ):
                    if _naction(
                        {
                            "MoveWindowToWorkspace": {
                                "window_id": int(dup_id),
                                "reference": _ws_reference_obj(pull_ref),
                                "focus": False,
                            }
                        },
                    ):
                        moved_dups += 1
                continue
            title = f"[#{rank_n}] {base_title}" if rank_n else base_title
            to_spawn.append((idx_t, t, sess_name, title, attach_cmd))

        # Step D: Reap dead terminals across all target sockets only if spawning.
        if to_spawn:
            if reap_fn is not None:
                reaped = int(reap_fn(label, [row[1] for row in to_spawn]) or 0)
            else:
                reaped = reap_dead_terminals_multi_socket(
                    label, [row[1] for row in to_spawn], tmux_base_cmd_fn
                )
        else:
            reaped = 0

        # Step E: Spawn each non-dup target in #1..#N order with tiny stagger.
        total_targets = len(live_targets)
        for pos, (_idx_t, t, sess_name, title, attach_cmd) in enumerate(to_spawn):
            if not first_title:
                first_title = title
            if progress_cb is not None:
                try:
                    progress_cb(f"Opening {pos + 1}/{len(to_spawn)} in {label} @ {disp_label}…")
                except Exception:
                    pass
            try:
                proc = popen(
                    mk_cmd(title, attach_cmd),
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=spawn_env,
                )
                opened += 1
                spawned_entries.append(
                    {
                        "title": title,
                        "target": t,
                        "sess_name": sess_name,
                        "pid": getattr(proc, "pid", None),
                    }
                )
                if stagger_s > 0 and pos + 1 < len(to_spawn):
                    time.sleep(stagger_s)
            except Exception:
                pass

        # Step F: Single batched wait loop for all spawned window titles.
        mapped_by_title: Dict[str, Dict[str, Any]] = {}
        if spawned_entries and wait_mapped_fn is not None:
            for entry in spawned_entries:
                try:
                    mw = wait_mapped_fn(entry["title"], niri_socket=target_niri_sock)
                except Exception:
                    mw = None
                if isinstance(mw, dict):
                    mapped_by_title[entry["title"]] = mw
        elif spawned_entries and map_timeout > 0:
            deadline = time.monotonic() + map_timeout
            pending_titles = [e["title"] for e in spawned_entries]
            while time.monotonic() < deadline and len(mapped_by_title) < len(pending_titles):
                wins = _nquery("Windows")
                if wins is None:
                    break
                if isinstance(wins, list):
                    for pt in pending_titles:
                        if pt in mapped_by_title:
                            continue
                        for w in wins:
                            if pt in (w.get("title") or ""):
                                mapped_by_title[pt] = w
                                break
                if len(mapped_by_title) >= len(pending_titles):
                    break
                time.sleep(max(0.005, map_poll_interval))

        # Step G: Move newly mapped windows, auto-tile, record tracked opens, focus #1.
        mapped_ids: List[int] = []
        for entry in spawned_entries:
            mapped_win = mapped_by_title.get(entry["title"])
            win_id = mapped_win.get("id") if isinstance(mapped_win, dict) else None
            eff_ws_ref = target_ws_ref
            if not eff_ws_ref and target_niri_sock:
                eff_ws_ref = pick_smart_workspace(target_niri_sock, project_hint=entry["sess_name"])
            if eff_ws_ref and win_id is not None:
                _naction(
                    {
                        "MoveWindowToWorkspace": {
                            "window_id": int(win_id),
                            "reference": _ws_reference_obj(eff_ws_ref),
                            "focus": False,
                        }
                    },
                )
            if win_id is not None:
                mapped_ids.append(int(win_id))
            try:
                tgt = entry["target"]
                record_tracked_open(
                    "term",
                    label=f"{tgt.get('node', 'local')}/{entry['sess_name']}",
                    display=disp_label,
                    ws_ref=eff_ws_ref or "",
                    window_id=int(win_id) if win_id is not None else None,
                    pid=entry["pid"],
                    niri_socket=target_niri_sock or "",
                    node=str(tgt.get("node") or "local"),
                )
            except Exception:
                pass

        all_tile_ids = list(dict.fromkeys(dup_ids + mapped_ids))
        tiled = False
        if auto_tile and len(all_tile_ids) >= 2 and (mapped_ids or moved_dups):
            try:
                tiled = bool(auto_tile_bulk_windows(target_niri_sock, all_tile_ids))
            except Exception:
                tiled = False

        if opened > 0 and target_layout_mode and target_ws_ref and apply_layout_fn is not None:
            try:
                apply_layout_fn(target_niri_sock, target_ws_ref, target_layout_mode)
            except Exception:
                pass

        focused = False
        if not background:
            if first_is_dup and first_dup_id is not None:
                focused = bool(_naction({"FocusWindow": {"id": int(first_dup_id)}}))
            elif first_title:
                first_win = mapped_by_title.get(first_title)
                if isinstance(first_win, dict) and first_win.get("id") is not None:
                    focused = bool(_naction({"FocusWindow": {"id": int(first_win["id"])}}))
                elif focus_window_fn is not None:
                    focused = bool(focus_window_fn(first_title, niri_socket=target_niri_sock))
                else:
                    focused = _focus_opened_window(first_title, niri_socket=target_niri_sock)
            elif first_dup_id is not None:
                focused = bool(_naction({"FocusWindow": {"id": int(first_dup_id)}}))

        # Step H: Build summary + status message and invoke done_cb.
        ws_suffix = f":{target_ws_ref}" if target_ws_ref else ""
        msg = (
            f"Opened {opened}/{total_targets} in {label} @ {disp_label}{ws_suffix} "
            f"(Ctrl+O full / Ctrl+E fast)"
        )
        if woke:
            msg += f" — woke {woke}"
        if skipped_dups:
            mv_txt = f", moved {moved_dups}" if moved_dups else ""
            msg += f" — skipped {skipped_dups} dup(s){mv_txt}"
        if opened and live_targets and live_targets[0].get("_rank"):
            r_first = live_targets[0]["_rank"]
            r_last = live_targets[-1].get("_rank")
            if total_targets > 1 and r_last and r_last != r_first:
                msg += f" [#{r_first}→#{r_last}]"
            else:
                msg += f" [#{r_first}]"
        if tiled:
            msg += f" — tiled {len(mapped_ids)}"
        if reaped:
            msg += f" — reaped {reaped} dead window(s)"
        if (opened or skipped_dups) and not focused and not background:
            msg += " — focus manually (niri unavailable)"

        summary: Dict[str, Any] = {
            "opened": opened,
            "woke": woke,
            "skipped_dups": skipped_dups,
            "moved_dups": moved_dups,
            "reaped": reaped,
            "tiled": tiled,
            "focused": focused,
            "mapped_ids": mapped_ids,
        }
        if done_cb is not None:
            try:
                done_cb(summary, msg)
            except Exception:
                pass
        return summary

    if sync:
        return _execute()

    threading.Thread(
        target=_execute,
        name="trix-bulk-open",
        daemon=True,
    ).start()
    return None
