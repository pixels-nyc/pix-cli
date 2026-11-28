#!/usr/bin/env python3
"""
PiX OS Cross-Node Process Runtime Teleportation Engine (Pillar 1).

Extracts running process state from /proc/<pid>/, resolves target node distro
capabilities using distro_dictionary.json, synchronizes working directory state,
freezes local source execution, and instantiates supervised tmux sessions on
remote fleet nodes (zb, bl) with 1-click rollback recovery.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

TELEPORT_CACHE_DIR = Path.home() / ".cache" / "pixos" / "teleport"

DEFAULT_ENV_STRIP_KEYS = [
    "DISPLAY", "WAYLAND_DISPLAY", "TMUX", "TMUX_PANE",
    "SSH_AUTH_SOCK", "WINDOWID", "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR", "XDG_SESSION_ID", "XDG_SESSION_TYPE",
    "XAUTHORITY", "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK",
    "TRIX_ACTIVE", "TRIX_SOCKET", "TRIX_SESSION", "TRIX_NODE",
]


# Env vars whose live presence marks an agent runtime carrying
# credentials (D5: refuses teleport — shipment would cross an
# unapproved trust boundary).
_CREDENTIAL_ENV_MARKERS = (
    "_API_KEY", "_API_TOKEN", "_SECRET", "_TOKEN",
    "AWS_SECRET", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
    "PIX_AGENT_SCOPE", "AGENT_ID",
)

# FD targets marking GPU-bound processes (D5: device state cannot
# migrate, so teleport would fail unconditionally).
_GPU_FD_MARKERS = ("/dev/nvidia", "/dev/dri/", "nvidia-uvm")


def check_teleport_support(pid: int, rt: Dict[str, Any]) -> Tuple[bool, str]:
    """Preflight support boundary (D5): plain CLI/TUI flies.

    Refuses agents carrying live credentials and GPU-bound
    processes, loudly with a reason. Refused teleports never
    spawn, so they never need rollback.
    """
    environ = rt.get("environ", {}) or {}
    for key in environ:
        upper = key.upper()
        if any(m in upper for m in _CREDENTIAL_ENV_MARKERS):
            return False, (f"PID {pid} carries live credentials "
                           f"({key}); agent runtimes refuse teleport "
                           f"(credential shipment needs explicit "
                           f"per-teleport consent)")
    for fd in rt.get("open_fds", []) or []:
        if any(m in fd for m in _GPU_FD_MARKERS):
            return False, (f"PID {pid} holds GPU device state "
                           f"({fd}); GPU-bound processes cannot "
                           f"teleport (no device-state migration)")
    return True, "teleport supported"


def ensure_teleport_cache_dir() -> Path:
    """Ensure ~/.cache/pixos/teleport exists."""
    TELEPORT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return TELEPORT_CACHE_DIR


def inspect_process_runtime(pid: int) -> Dict[str, Any]:
    """Inspect and extract /proc/<pid>/ execution state."""
    proc_dir = Path(f"/proc/{pid}")
    if not proc_dir.exists():
        return {
            "pid": pid,
            "exists": False,
            "cmdline": "",
            "argv": [],
            "comm": "",
            "cwd": str(Path.home()),
            "environ": {},
            "open_fds": [],
        }

    # 1. Read cmdline
    argv: List[str] = []
    cmdline_file = proc_dir / "cmdline"
    if cmdline_file.exists():
        try:
            raw = cmdline_file.read_bytes()
            argv = [arg.decode("utf-8", errors="replace") for arg in raw.split(b"\x00") if arg]
        except Exception:
            pass

    comm = ""
    comm_file = proc_dir / "comm"
    if comm_file.exists():
        try:
            comm = comm_file.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            pass

    cmdline_str = " ".join(shlex.quote(a) for a in argv) if argv else comm

    # 2. Read cwd
    cwd = str(Path.home())
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        pass

    # 3. Read environ
    environ: Dict[str, str] = {}
    env_file = proc_dir / "environ"
    if env_file.exists():
        try:
            raw = env_file.read_bytes()
            for item in raw.split(b"\x00"):
                if b"=" in item:
                    k, v = item.split(b"=", 1)
                    k_str = k.decode("utf-8", errors="replace")
                    v_str = v.decode("utf-8", errors="replace")
                    environ[k_str] = v_str
        except Exception:
            pass

    # 4. Open FDs summary
    open_fds: List[str] = []
    fd_dir = proc_dir / "fd"
    if fd_dir.exists():
        try:
            for fd_entry in fd_dir.iterdir():
                try:
                    open_fds.append(os.readlink(str(fd_entry)))
                except Exception:
                    pass
        except Exception:
            pass

    return {
        "pid": pid,
        "exists": True,
        "comm": comm or (argv[0] if argv else "app"),
        "argv": argv,
        "cmdline": cmdline_str,
        "cwd": cwd,
        "environ": environ,
        "open_fds": open_fds[:15],
    }


def sanitize_environment(
    environ: Dict[str, str],
    target_node: str,
    custom_strip: Optional[List[str]] = None,
) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """Sanitize environment variables for remote node execution and generate audit log."""
    strip_set = set(DEFAULT_ENV_STRIP_KEYS)
    if custom_strip:
        strip_set.update(custom_strip)

    sanitized: Dict[str, str] = {}
    stripped: List[str] = []

    for k, v in environ.items():
        if k in strip_set or any(k.startswith(p) for p in ("DBUS_", "XDG_")):
            stripped.append(k)
        else:
            sanitized[k] = v

    # Re-base remote PATH to search ~/.local/bin and standard bin first
    orig_path = sanitized.get("PATH", "/usr/bin:/bin")
    sanitized["PATH"] = f"$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin:{orig_path}"

    audit = {
        "target_node": target_node,
        "original_count": len(environ),
        "sanitized_count": len(sanitized),
        "stripped_count": len(stripped),
        "stripped_keys": sorted(stripped),
    }

    return sanitized, audit


def load_distro_dictionary() -> Dict[str, Any]:
    """Load distro capability and package dictionary."""
    candidates = [
        Path(__file__).resolve().parent.parent / "common" / "distro_dictionary.json",
        Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "cli" / "src" / "common" / "distro_dictionary.json",
    ]
    for c in candidates:
        if c.is_file():
            try:
                return json.loads(c.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {}


def resolve_remote_capability(binary_name: str, target_distro: str = "ubuntu") -> Dict[str, Any]:
    """Resolve executable name, install package, and tier for target distro.

    Matches the tool by entry key, canonical ``binary_name``, or any
    per-distro ``binary_aliases`` value, and separates the aliased executable
    name (``binary_name``) from the installable package name
    (``install_package``). ``resolved_pkg`` is kept as a deprecated alias of
    the executable name for backward compatibility.
    """
    dictionary = load_distro_dictionary()
    tools = dictionary.get("tools", {})
    clean_bin = os.path.basename(binary_name).lower()
    distro = target_distro.lower()

    matched: Optional[Dict[str, Any]] = None
    if clean_bin in tools and isinstance(tools[clean_bin], dict):
        matched = tools[clean_bin]
    else:
        for t_info in tools.values():
            if not isinstance(t_info, dict):
                continue
            binary = (t_info.get("binary_name") or "").lower()
            aliases = t_info.get("binary_aliases", {}) or {}
            alias_values = {str(a).lower() for a in aliases.values() if a}
            if clean_bin == binary or clean_bin in alias_values:
                matched = t_info
                break

    if matched is not None:
        aliases = matched.get("binary_aliases", {}) or {}
        resolved_bin = aliases.get(distro) or matched.get("binary_name") or clean_bin
        pkg_map = matched.get("packages", {}) or {}
        install_pkg = pkg_map.get(distro) or pkg_map.get("ubuntu") or resolved_bin
        return {
            "binary_name": resolved_bin,
            "target_distro": target_distro,
            "resolved_pkg": resolved_bin,
            "install_package": install_pkg,
            "tier": matched.get("tier", "unknown"),
            "found_in_dict": True,
        }

    return {
        "binary_name": clean_bin,
        "target_distro": target_distro,
        "resolved_pkg": clean_bin,
        "install_package": clean_bin,
        "tier": "unknown",
        "found_in_dict": False,
    }


def probe_remote_binary(target_node: str, bin_name: str, timeout: float = 3.0) -> bool:
    """Verify if binary is executable on target node over SSH."""
    cmd = ["ssh", "-o", f"ConnectTimeout={int(timeout)}", target_node, f"command -v {shlex.quote(bin_name)}"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def save_process_teleport_metadata(metadata: Dict[str, Any]) -> Path:
    """Persist teleportation metadata for rollback recovery."""
    cache_dir = ensure_teleport_cache_dir()
    pid = metadata.get("pid", 0)
    pane = metadata.get("source_pane", "default").replace("%", "p")
    file_path = cache_dir / f"teleport_{pid}_{pane}.json"
    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)
    return file_path


def load_process_teleport_metadata(pid_or_pane: Any) -> Optional[Dict[str, Any]]:
    """Retrieve metadata for an active teleported process."""
    cache_dir = ensure_teleport_cache_dir()
    needle = str(pid_or_pane).replace("%", "p")
    for item in cache_dir.glob("teleport_*.json"):
        if needle in item.name:
            try:
                with open(item, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return None


def clear_process_teleport_metadata(pid_or_pane: Any) -> bool:
    """Remove metadata upon process rollback or completion."""
    cache_dir = ensure_teleport_cache_dir()
    needle = str(pid_or_pane).replace("%", "p")
    cleared = False
    for item in cache_dir.glob("teleport_*.json"):
        if needle in item.name:
            try:
                item.unlink(missing_ok=True)
                cleared = True
            except Exception:
                pass
    return cleared


def teleport_process(
    src_target: Dict[str, Any],
    target_node: str,
    target_socket: str = "default",
    freeze_source: bool = True,
    stream_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Execute complete 6-phase Cross-Node CLI Runtime Teleportation pipeline (Pillar 1)."""
    s_sock = src_target.get("socket", "default")
    s_pane = str(src_target.get("pane_id") or src_target.get("id") or "")
    s_pid = src_target.get("pid", 0)

    def _emit(msg: str):
        if stream_callback:
            try:
                stream_callback(msg)
            except Exception:
                pass

    # 1. Resolve source PID
    if not s_pid and s_pane:
        try:
            from magic.mobility import get_pane_info
            info = get_pane_info(s_sock, s_pane)
            s_pid = info.get("pid", 0)
        except Exception:
            pass

    if not s_pid:
        return {"success": False, "error": f"Could not determine source PID for target {src_target}"}

    _emit(f"Phase 1/5: 🔍 Inspecting /proc/{s_pid} state & active process tree...")
    target_pid = s_pid
    comm = "app"
    cmdline = ""
    cwd = str(Path.home())
    try:
        from magic.mobility import resolve_foreground_tree
        tree = resolve_foreground_tree(s_pid)
        if not tree.get("alive", True):
            return {"success": False, "error": f"Source PID {s_pid} is no longer alive (stale target {src_target})"}
        target_pid = tree.get("target_pid", s_pid)
        comm = tree.get("comm", "app")
        cmdline = tree.get("cmdline") or comm
        cwd = tree.get("cwd") or str(Path.home())
    except Exception:
        rt = inspect_process_runtime(s_pid)
        comm = rt.get("comm", "app")
        cmdline = rt.get("cmdline") or comm
        cwd = rt.get("cwd") or str(Path.home())

    # 2. Extract and sanitize environment
    rt_info = inspect_process_runtime(target_pid)
    # D5 preflight: support boundary before anything spawns or syncs.
    supported, support_msg = check_teleport_support(target_pid, rt_info)
    if not supported:
        return {"success": False, "error": support_msg,
                "refused": True}
    sanitized_env, audit = sanitize_environment(rt_info.get("environ", {}), target_node)
    _emit(f"📝 Sanitized {audit['sanitized_count']} env vars (stripped {audit['stripped_count']} host keys)")

    # 3. Distro capability resolution & remote probe
    base_bin = comm.split()[0] if comm else "bash"
    cap = resolve_remote_capability(base_bin)
    resolved_bin = cap.get("resolved_pkg", base_bin)
    _emit(f"Phase 2/5: 🌐 Probing binary '{resolved_bin}' on {target_node}...")
    bin_ready = probe_remote_binary(target_node, resolved_bin)
    if not bin_ready:
        _emit(f"⚠️ Notice: '{resolved_bin}' not in standard remote PATH; invoking via remote shell")

    # 4. Synchronize directory (git state / rsync)
    _emit(f"Phase 3/5: 📂 Synchronizing directory {cwd} to {target_node}...")
    remote_cwd = cwd
    try:
        from magic.teleport import sync_runtime_directory
        sync_ok, r_cwd = sync_runtime_directory(cwd, target_node, callback=_emit)
        if sync_ok:
            remote_cwd = r_cwd
    except Exception as e:
        _emit(f"⚠️ Warning: Directory sync notice: {e}")

    # 5-6. Freeze local source, then spawn remotely. On success the
    # source STAYS frozen (tombstoned; teleport-back resumes it), so
    # this is not a frozen_tree block — but every failure path must
    # thaw symmetrically (D2). The spawn attempt is wrapped so even
    # an unexpected exception between freeze and spawn thaws.
    from magic.mobility import freeze_process_tree, thaw_process_tree
    frozen = False
    if freeze_source and target_pid:
        _emit(f"Phase 4/5: ❄ Freezing local source process PID {target_pid} (SIGSTOP/cgroups)...")
        try:
            frozen = bool(freeze_process_tree(target_pid))
        except Exception:
            try:
                os.kill(target_pid, signal.SIGSTOP)
                frozen = True
            except Exception:
                pass

    def _thaw_on_failure():
        if frozen and target_pid:
            try:
                thaw_process_tree(target_pid)
            except Exception:
                try:
                    os.kill(target_pid, signal.SIGCONT)
                except Exception:
                    pass

    # 6. Instantiate remote supervised tmux session
    _emit(f"Phase 5/5: 🚀 Instantiating remote tmux session on {target_node}...")
    session_name = f"teleport-{comm}-{int(time.time()) % 10000}"
    try:
        env_prefixes = [
            f"export {k}={shlex.quote(v)}"
            for k, v in sanitized_env.items()
            if k in ("PATH", "TERM", "LANG", "VIRTUAL_ENV", "EDITOR") or "KEY" in k
        ]
        env_str = "; ".join(env_prefixes)
        if env_str:
            env_str += "; "

        remote_exec = f"{env_str}cd {shlex.quote(remote_cwd)} && exec {cmdline}"
        try:
            from remote import remote as rmod
            spawn_ok = rmod.spawn_remote_tmux(
                host=target_node,
                socket=target_socket,
                session=session_name,
                cmd=remote_exec,
            )
        except Exception as e:
            spawn_ok = False
            _emit(f"✗ Remote spawn error: {e}")
    except Exception as e:
        _thaw_on_failure()
        return {"success": False, "error": f"Teleport spawn setup failed: {e}"}

    if not spawn_ok:
        # Rollback freeze on failure (symmetric thaw, D2)
        _thaw_on_failure()
        return {"success": False, "error": f"Failed to instantiate remote tmux session on {target_node}"}

    # 7. Save rollback metadata (before tombstone so [B] can find it).
    # D4: a metadata failure after a successful spawn must roll the
    # remote session back — otherwise it strands with no back-ref.
    meta = {
        "pid": target_pid,
        "source_pid": s_pid,
        "source_pane": s_pane,
        "source_socket": s_sock,
        "target_node": target_node,
        "target_socket": target_socket,
        "session_name": session_name,
        "cmdline": cmdline,
        "comm": comm,
        "cwd": cwd,
        "remote_cwd": remote_cwd,
        "timestamp": time.time(),
        "frozen": freeze_source,
    }
    try:
        meta_path = save_process_teleport_metadata(meta)
    except Exception as e:
        try:
            from remote import remote as _rmod
            _rmod.kill_remote_tmux(host=target_node,
                                   socket=target_socket,
                                   session=session_name)
        except Exception:
            pass
        _thaw_on_failure()
        return {"success": False,
                "error": f"Teleport metadata save failed, remote rolled back: {e}"}

    # 8. Render tombstone banner in local pane
    if s_pane:
        try:
            from magic.teleport import create_teleport_tombstone
            create_teleport_tombstone(
                s_pane, s_sock, target_node, session_name, cmdline,
                teleport_back_ref=str(target_pid),
            )
        except Exception:
            pass

    return {
        "success": True,
        "pid": target_pid,
        "comm": comm,
        "target_node": target_node,
        "target_socket": target_socket,
        "session_name": session_name,
        "metadata_file": str(meta_path),
        "message": f"Teleported PID {target_pid} ({comm}) to {target_node}/{target_socket}:{session_name}",
    }


def teleport_process_back(
    src_target_or_pid: Any,
    stream_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Reverse process teleportation: terminate remote session, thaw local process, and restore pane."""
    def _emit(msg: str):
        if stream_callback:
            try:
                stream_callback(msg)
            except Exception:
                pass

    pid = None
    pane = None
    if isinstance(src_target_or_pid, dict):
        pid = src_target_or_pid.get("pid")
        pane = str(src_target_or_pid.get("pane_id") or src_target_or_pid.get("id") or "")
    elif isinstance(src_target_or_pid, int):
        pid = src_target_or_pid
    elif isinstance(src_target_or_pid, str):
        if src_target_or_pid.isdigit():
            pid = int(src_target_or_pid)
        else:
            pane = src_target_or_pid

    meta = load_process_teleport_metadata(pid or pane)
    if not meta:
        return {"success": False, "error": f"No active process teleportation metadata found for {src_target_or_pid}"}

    target_node = meta.get("target_node", "bl")
    target_socket = meta.get("target_socket", "default")
    session_name = meta.get("session_name", "")
    target_pid = meta.get("pid", 0)
    source_pane = meta.get("source_pane", "")
    source_sock = meta.get("source_socket", "default")

    # D4 staleness probe: if the remote session is already gone the
    # tombstone's "Active & Supervised" claim was stale. Teleport-back
    # still restores locally (thaw + clear) but reports honestly.
    remote_was_alive = None
    if session_name:
        try:
            from remote import remote as rmod
            remote_was_alive = rmod.remote_session_alive(
                host=target_node, socket=target_socket,
                session=session_name)
        except Exception:
            remote_was_alive = None

    if remote_was_alive is False:
        _emit(f"Phase 1/3: ⚠️ Remote session {session_name} on "
              f"{target_node} is already gone (stale tombstone); "
              f"restoring locally.")
    else:
        _emit(f"Phase 1/3: 🛑 Terminating remote session {session_name} on {target_node}...")
    if session_name and remote_was_alive is not False:
        try:
            from remote import remote as rmod
            if hasattr(rmod, "kill_remote_tmux"):
                rmod.kill_remote_tmux(host=target_node,
                                      socket=target_socket,
                                      session=session_name)
            elif hasattr(rmod, "stop_remote_tmux"):
                sock_path = (
                    f"~/.config/tmux/sockets/{target_socket}"
                    if target_socket and target_socket != "default"
                    else None
                )
                rmod.stop_remote_tmux(target_node, session_name, socket=sock_path)
            else:
                sock_path = (
                    f"~/.config/tmux/sockets/{target_socket}"
                    if target_socket and target_socket != "default"
                    else None
                )
                sock_flag = f"-S {shlex.quote(sock_path)} " if sock_path else ""
                subprocess.run(
                    ["ssh", target_node, f"tmux {sock_flag}kill-session -t {shlex.quote(session_name)}"],
                    capture_output=True, timeout=5.0,
                )
        except Exception:
            pass

    _emit(f"Phase 2/3: ☀️ Thawing local source process PID {target_pid} (SIGCONT/cgroups)...")
    if target_pid:
        try:
            from magic.mobility import thaw_process_tree
            thaw_process_tree(target_pid)
        except Exception:
            try:
                os.kill(target_pid, signal.SIGCONT)
            except Exception:
                pass

    _emit(f"Phase 3/3: 🌿 Restoring local terminal pane {source_pane}...")
    if source_pane:
        base = ["tmux"]
        if source_sock and source_sock != "default":
            base.extend(["-S", os.path.expanduser(f"~/.config/tmux/sockets/{source_sock}")])
        try:
            subprocess.run(base + ["send-keys", "-t", source_pane, "C-c", "clear", "Enter"], capture_output=True, timeout=1.0)
        except Exception:
            pass

    clear_process_teleport_metadata(target_pid or source_pane)

    message = f"Restored local process PID {target_pid} from {target_node}"
    if remote_was_alive is False:
        message += " (remote session was already gone; tombstone was stale)"

    return {
        "success": True,
        "pid": target_pid,
        "session_name": session_name,
        "target_node": target_node,
        "stale_tombstone": remote_was_alive is False,
        "message": message,
    }


def is_process_teleported(pid_or_pane: Any) -> bool:
    """Return True if target process has an active teleportation metadata checkpoint."""
    return load_process_teleport_metadata(pid_or_pane) is not None
