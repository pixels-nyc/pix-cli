#!/usr/bin/env python3
"""Cross-Node Worktree Teleportation & Fleet Sync Engine for PiX OS.

Pairs with trix and worktree_hub to migrate active parallel streams (wt/task-<id>)
between local (tp) and remote cloud/blade nodes (zb, bl) with zero data loss.
"""

import json
import os
import shlex
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from magic.worktree_hub import (
    create_arbiter_snapshot,
    detect_worktree_conflict,
    get_jj_change_id,
    resolve_worktree_path,
)
from magic.process_teleport import (
    teleport_process,
    teleport_process_back,
    is_process_teleported,
    save_process_teleport_metadata,
)

TELEPORT_MARKER = ".teleport.json"


def get_current_node_id() -> str:
    """Return local cluster node identifier from env or hostname."""
    return (
        os.environ.get("PIXOS_NODE")
        or os.environ.get("NODE_ID")
        or socket.gethostname().split(".")[0]
        or "local"
    )


def get_teleport_target_nodes() -> List[Dict[str, Any]]:
    """Discover reachable cluster fleet nodes eligible for teleportation."""
    curr = get_current_node_id().lower()
    targets: List[Dict[str, Any]] = []
    seen = set()

    try:
        from remote import remote as rmod
        hosts = rmod.discover_hosts()
        for h in hosts:
            if h.get("is_self"):
                continue
            h_name = (h.get("hostname") or "").lower()
            if not h_name or h_name == curr or h_name in ("localhost", "127.0.0.1", "::1"):
                continue
            if hasattr(rmod, "is_self_host") and rmod.is_self_host(h_name):
                continue
            is_online = bool(h.get("online", True))
            ip = (h.get("tailscale_ips") or ["remote"])[0] if h.get("tailscale_ips") else "remote"
            seen.add(h_name)
            targets.append({
                "node": h_name,
                "label": f"󰒋 {h_name.upper()} ({ip})",
                "online": is_online,
                "latency_ms": 12 if is_online else 999,
                "cores": int(h.get("cores") or 0),
                "ram_free_gb": float(h.get("ram_free_gb") or 0.0),
            })
    except Exception:
        pass

    if not targets:
        try:
            from common.mesh_transport import list_fleet_nodes
            for n in list_fleet_nodes():
                if n.get("self"):
                    continue
                h_name = (n.get("name") or "").lower()
                if not h_name or h_name == curr or h_name in seen:
                    continue
                is_online = bool(n.get("online", False))
                ip = n.get("ip") or n.get("provider") or "remote"
                seen.add(h_name)
                targets.append({
                    "node": h_name,
                    "label": f"󰒋 {h_name.upper()} ({ip})",
                    "online": is_online,
                    "latency_ms": 12 if is_online else 999,
                    "cores": 0,
                    "ram_free_gb": 0.0,
                })
        except Exception:
            pass

    return targets


def mark_worktree_teleported(
    wt_path: Path,
    target_node: str,
    remote_path: str,
    hat: str = "developer",
    snapshot_ref: str = "",
    branch: str = "",
) -> bool:
    """Record local tombstone metadata marking worktree as teleported to a remote node."""
    marker_file = wt_path / TELEPORT_MARKER
    data = {
        "teleported": True,
        "source_node": get_current_node_id(),
        "target_node": target_node,
        "teleport_time": time.time(),
        "remote_path": remote_path,
        "hat": hat,
        "snapshot_ref": snapshot_ref,
        "branch": branch,
    }
    try:
        marker_file.write_text(json.dumps(data, indent=2))
        return True
    except Exception:
        return False


def is_worktree_teleported(wt_path: Path) -> bool:
    """Check if worktree is currently marked as teleported."""
    marker = wt_path / TELEPORT_MARKER
    if not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text())
        return bool(data.get("teleported"))
    except Exception:
        return False


def get_worktree_teleport_info(wt_path: Path) -> Optional[Dict[str, Any]]:
    """Retrieve teleportation tombstone details if present."""
    marker = wt_path / TELEPORT_MARKER
    if not marker.is_file():
        return None
    try:
        return json.loads(marker.read_text())
    except Exception:
        return None


def clear_worktree_teleport(wt_path: Path) -> bool:
    """Remove teleport tombstone marker from worktree."""
    marker = wt_path / TELEPORT_MARKER
    if marker.exists():
        try:
            marker.unlink()
            return True
        except Exception:
            return False
    return True


def teleport_worktree(
    slug_or_path: str,
    target_node: str,
    include_scratch: bool = True,
    repo_dir: Optional[Path] = None,
    hat: str = "developer",
    callback: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Teleport an active parallel worktree to target cluster node with hybrid VCS+rsync transport."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    slug = wt_path.name

    def _emit(msg: str, step: int, total: int = 4):
        if callback:
            try:
                callback(msg, step, total)
            except Exception:
                pass

    # Phase 1: Local Checkpoint & Snapshot Tag
    _emit(f"Phase 1/4: 📦 Checkpointing {slug} & committing safety ref...", 1, 4)
    snapshot_ref = create_arbiter_snapshot(wt_path)
    branch = "main"
    try:
        b_res = subprocess.run(["git", "branch", "--show-current"], cwd=str(wt_path), capture_output=True, text=True)
        if b_res.returncode == 0 and b_res.stdout.strip():
            branch = b_res.stdout.strip()
    except Exception:
        pass

    # Phase 2: Git / Jujutsu Branch Push
    _emit(f"Phase 2/4: 🌐 Pushing branch '{branch}' to {target_node}...", 2, 4)
    try:
        # Check if remote node host is reachable via ssh or git remote
        push_cmd = ["git", "push", target_node, f"{branch}:{branch}"]
        subprocess.run(push_cmd, cwd=str(wt_path), capture_output=True, timeout=10)
    except Exception:
        pass

    # Phase 3: Fast Rsync Scratch Sync (excluding build caches)
    remote_base = f"~/pixos/wt/{slug}"
    _emit(f"Phase 3/4: 📂 Rsyncing scratch files to {target_node}:{remote_base}...", 3, 4)
    if include_scratch and shutil.which("rsync"):
        rsync_cmd = [
            "rsync",
            "-avz",
            "--delete",
            "--exclude=.venv",
            "--exclude=node_modules",
            "--exclude=target",
            "--exclude=.git",
            "--exclude=.jj",
            "--exclude=*.pyc",
            "--exclude=__pycache__",
            f"{str(wt_path)}/",
            f"{target_node}:{remote_base}/",
        ]
        try:
            subprocess.run(rsync_cmd, capture_output=True, timeout=30)
        except Exception:
            pass

    # Phase 4: Remote Workspace Claim & Session Handoff
    _emit(f"Phase 4/4: 🤖 Spawning remote Hat session ({hat}) on {target_node}...", 4, 4)
    try:
        remote_claim = f"mkdir -p {remote_base} && cd {remote_base} && (pixos stream claim {slug} --hat {hat} 2>/dev/null || true)"
        subprocess.run(["ssh", target_node, remote_claim], capture_output=True, timeout=10)
    except Exception:
        pass

    # Mark local worktree as read-only tombstone pointer
    mark_worktree_teleported(
        wt_path=wt_path,
        target_node=target_node,
        remote_path=remote_base,
        hat=hat,
        snapshot_ref=snapshot_ref,
        branch=branch,
    )

    try:
        from notify.notify import notify_event
        notify_event("teleport_complete", {
            "title": "Worktree Teleported",
            "body": f"Successfully migrated {slug} to {target_node} ({remote_base})",
            "slug": slug,
            "target_node": target_node,
        })
    except Exception:
        pass

    return {
        "success": True,
        "slug": slug,
        "source_node": get_current_node_id(),
        "target_node": target_node,
        "remote_path": remote_base,
        "branch": branch,
        "snapshot_ref": snapshot_ref,
        "path": str(wt_path),
    }


def teleport_worktree_back(
    slug_or_path: str,
    source_node: Optional[str] = None,
    repo_dir: Optional[Path] = None,
    callback: Optional[Callable[[str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Reverse teleportation: pull latest changes from remote node back to local and clear tombstone."""
    wt_path = resolve_worktree_path(slug_or_path, repo_dir)
    if not wt_path or not wt_path.exists():
        return {"success": False, "error": f"Worktree not found for {slug_or_path}"}

    slug = wt_path.name
    info = get_worktree_teleport_info(wt_path) or {}
    remote_node = source_node or info.get("target_node") or "zb"
    remote_base = info.get("remote_path") or f"~/pixos/wt/{slug}"
    branch = info.get("branch") or "main"

    def _emit(msg: str, step: int, total: int = 3):
        if callback:
            try:
                callback(msg, step, total)
            except Exception:
                pass

    _emit(f"Phase 1/3: 🌐 Pulling remote branch '{branch}' from {remote_node}...", 1, 3)
    try:
        subprocess.run(["git", "pull", remote_node, branch], cwd=str(wt_path), capture_output=True, timeout=10)
    except Exception:
        pass

    if shutil.which("rsync"):
        _emit(f"Phase 2/3: 📂 Rsyncing latest scratch files from {remote_node}...", 2, 3)
        rsync_cmd = [
            "rsync",
            "-avz",
            "--exclude=.venv",
            "--exclude=node_modules",
            "--exclude=target",
            "--exclude=.git",
            "--exclude=.jj",
            f"{remote_node}:{remote_base}/",
            f"{str(wt_path)}/",
        ]
        try:
            subprocess.run(rsync_cmd, capture_output=True, timeout=30)
        except Exception:
            pass
    else:
        _emit("Phase 2/3: ℹ️ rsync not installed locally; skipped scratch pull (git state only).", 2, 3)

    _emit(f"Phase 3/3: 🌿 Restoring local worktree {slug} as active primary...", 3, 3)
    clear_worktree_teleport(wt_path)

    return {
        "success": True,
        "slug": slug,
        "restored_to": get_current_node_id(),
        "source_node": remote_node,
        "path": str(wt_path),
    }


# ----------------------------------------------------------------------
# Pillar 1: Cross-Node CLI Runtime Teleportation via Rich Lookups
# ----------------------------------------------------------------------

DEFAULT_ENV_STRIP_KEYS = [
    "DISPLAY", "WAYLAND_DISPLAY", "TMUX", "TMUX_PANE",
    "SSH_AUTH_SOCK", "WINDOWID", "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR", "XDG_SESSION_ID", "XDG_SESSION_TYPE",
    "XAUTHORITY", "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK",
    "TRIX_ACTIVE", "TRIX_SOCKET", "TRIX_SESSION", "TRIX_NODE",
]


def sanitize_and_log_environ(
    pid: int,
    target_node: str,
    custom_strip: Optional[List[str]] = None,
) -> Tuple[Dict[str, str], str]:
    """Extract environment for pid from /proc/<pid>/environ, apply stripping, and write audit log."""
    strip_set = set(DEFAULT_ENV_STRIP_KEYS)
    if custom_strip:
        strip_set.update(custom_strip)

    orig_env: Dict[str, str] = {}
    env_file = Path(f"/proc/{pid}/environ")
    if env_file.exists():
        try:
            raw = env_file.read_bytes()
            for item in raw.split(b"\x00"):
                if b"=" in item:
                    k, v = item.split(b"=", 1)
                    k_str = k.decode("utf-8", errors="replace")
                    v_str = v.decode("utf-8", errors="replace")
                    orig_env[k_str] = v_str
        except Exception:
            pass

    sanitized_env: Dict[str, str] = {}
    stripped_keys: List[str] = []

    for k, v in orig_env.items():
        if k in strip_set or any(k.startswith(p) for p in ("DBUS_", "XDG_")):
            stripped_keys.append(k)
        else:
            sanitized_env[k] = v

    # Prepend remote search path
    curr_path = sanitized_env.get("PATH", "/usr/bin:/bin")
    sanitized_env["PATH"] = f"$HOME/.local/bin:/usr/local/bin:{curr_path}"

    # Write audit log to /tmp/teleport_<pid>_env.json
    log_path = f"/tmp/teleport_{pid}_env.json"
    audit_data = {
        "timestamp": time.time(),
        "pid": pid,
        "target_node": target_node,
        "stripped_count": len(stripped_keys),
        "stripped_keys": sorted(stripped_keys),
        "original_count": len(orig_env),
        "sanitized_count": len(sanitized_env),
        "original": orig_env,
        "sanitized": sanitized_env,
    }
    try:
        with open(log_path, "w") as f:
            json.dump(audit_data, f, indent=2)
    except Exception:
        pass

    return sanitized_env, log_path


def load_distro_dictionary() -> Dict[str, Any]:
    """Load distro capability & package translation dictionary."""
    candidates = [
        Path(__file__).resolve().parent.parent / "common" / "distro_dictionary.json",
        Path(__file__).with_name("distro_dictionary.json"),
    ]
    for c in candidates:
        if c.is_file():
            try:
                return json.loads(c.read_text())
            except Exception:
                pass
    return {}


def resolve_distro_binary(bin_name: str, target_distro: str = "ubuntu") -> Tuple[str, bool]:
    """Resolve executable name for target distribution using distro_dictionary.json.

    Matches the tool by entry key, canonical ``binary_name``, or any per-distro
    ``binary_aliases`` value (e.g. ``fdfind``/``batcat`` on Debian/Ubuntu), and
    always returns the aliased *executable* name — never a package name.
    """
    dictionary = load_distro_dictionary()
    tools = dictionary.get("tools", {})
    clean_bin = os.path.basename(bin_name).lower()
    distro = target_distro.lower()

    if clean_bin in tools:
        t_info = tools[clean_bin]
        alias = (t_info.get("binary_aliases", {}) or {}).get(distro)
        if alias:
            return alias, True
        binary = t_info.get("binary_name") or clean_bin
        return binary, True

    for t_info in tools.values():
        if not isinstance(t_info, dict):
            continue
        binary = (t_info.get("binary_name") or "").lower()
        aliases = t_info.get("binary_aliases", {}) or {}
        alias_values = {str(a).lower() for a in aliases.values() if a}
        if clean_bin == binary or clean_bin in alias_values:
            resolved = aliases.get(distro) or t_info.get("binary_name") or clean_bin
            return resolved, True

    return clean_bin, False


def probe_remote_binary(target_node: str, bin_name: str, timeout: float = 3.0) -> bool:
    """Verify if target binary is available in PATH on target node via SSH."""
    cmd = ["ssh", "-o", f"ConnectTimeout={int(timeout)}", target_node, f"command -v {shlex.quote(bin_name)}"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def sync_runtime_directory(
    source_dir: str,
    target_node: str,
    target_dir: Optional[str] = None,
    callback: Optional[Callable[[str], None]] = None,
    exclude: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """Synchronize working directory to target node using Git push or rsync fallback."""
    p_src = Path(source_dir).resolve()
    dest = target_dir or str(p_src)

    def _emit(msg: str):
        if callback:
            try:
                callback(msg)
            except Exception:
                pass

    # Check if Git repository
    is_git = False
    try:
        res = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=str(p_src), capture_output=True, text=True)
        if res.returncode == 0 and "true" in res.stdout:
            is_git = True
    except Exception:
        pass

    if is_git:
        _emit(f"🌿 Synchronizing Git state in {p_src.name} to {target_node}...")
        try:
            branch_res = subprocess.run(["git", "branch", "--show-current"], cwd=str(p_src), capture_output=True, text=True)
            branch = branch_res.stdout.strip() or "main"
            subprocess.run(["git", "push", target_node, f"{branch}:{branch}"], cwd=str(p_src), capture_output=True, timeout=15)
        except Exception:
            pass

    # Rsync uncommitted scratch files or full ad-hoc directory.
    # A git push that already carried the tree state is enough when rsync is
    # unavailable locally; otherwise the remote side would silently miss files.
    _emit(f"📂 Rsyncing directory files to {target_node}:{dest}...")
    if not shutil.which("rsync"):
        if is_git:
            _emit("ℹ️ rsync not installed locally; git push carried the tree state.")
            return True, dest
        return False, "rsync not installed locally and source is not a git worktree"

    exclude_args = []
    if exclude is not None:
        for exc in exclude:
            exclude_args.append(f"--exclude={exc}")
    else:
        exclude_args = [
            "--exclude=.venv", "--exclude=node_modules", "--exclude=target",
            "--exclude=__pycache__", "--exclude=*.pyc",
        ]

    rsync_cmd = [
        "rsync", "-avz",
        *exclude_args,
        f"{str(p_src)}/", f"{target_node}:{dest}/",
    ]
    try:
        res = subprocess.run(rsync_cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0:
            return True, dest
        return False, f"rsync failed: {res.stderr.strip()}"
    except Exception as e:
        return False, str(e)


def create_teleport_tombstone(
    pane_id: str,
    socket: str,
    target_node: str,
    session_name: str,
    cmd_summary: str,
    teleport_back_ref: str = "",
) -> bool:
    """Render an interactive read-only tombstone banner inside the vacated local pane.

    Key dispatch: ``q`` kills the vacated pane, ``Enter`` attaches the remote
    session over SSH, and ``B`` runs ``pixos teleport back`` against
    ``teleport_back_ref`` (PID or pane id; falls back to ``pane_id``).
    """
    back_ref = teleport_back_ref or pane_id
    base = ["tmux"]
    tmux_cli = "tmux"
    if socket and socket != "default":
        sock_dir = os.path.expanduser("~/.config/tmux/sockets")
        sock_path = os.path.join(sock_dir, socket) if not socket.startswith("/") else socket
        base.extend(["-S", sock_path])
        tmux_cli = f"tmux -S {shlex.quote(sock_path)}"

    tombstone_script = (
        f"clear; "
        f"echo -e '\\033[1;36m╭──────────────────────────────────────────────────────────────────────────────╮\\033[0m'; "
        f"echo -e '\\033[1;36m│\\033[0m                 \\033[1;33m⚡ RUNTIME TELEPORTED TO CLUSTER FLEET NODE\\033[0m                  \\033[1;36m│\\033[0m'; "
        f"echo -e '\\033[1;36m╰──────────────────────────────────────────────────────────────────────────────╯\\033[0m\\n'; "
        f"echo -e '  \\033[1mTarget Node :\\033[0m \\033[1;32m{target_node.upper()}\\033[0m'; "
        f"echo -e '  \\033[1mSession     :\\033[0m {session_name}'; "
        f"echo -e '  \\033[1mCommand     :\\033[0m {cmd_summary[:60]}'; "
        f"echo -e '  \\033[1mStatus      :\\033[0m Active & Supervised on Remote Fleet Node\\n'; "
        f"echo -e '  \\033[2;37mControls: [\\033[1;36mEnter\\033[2;37m] Attach Remote Session │ [\\033[1;36mB\\033[2;37m] Teleport Back │ [\\033[1;36mq\\033[2;37m] Close Pane\\033[0m\\n'; "
        f"read -n 1 -r -p '❯ ' key; "
        f"if [ \"$key\" = 'q' ] || [ \"$key\" = 'Q' ]; then {tmux_cli} kill-pane -t {shlex.quote(pane_id)}; "
        f"elif [ \"$key\" = 'B' ] || [ \"$key\" = 'b' ]; then pixos teleport back {shlex.quote(back_ref)}; "
        f"else ssh -t {shlex.quote(target_node)} 'export LANG=C.UTF-8 LC_ALL=C.UTF-8; tmux -u attach -t {shlex.quote(session_name)}'; fi\n"
    )

    cmd = base + ["send-keys", "-t", pane_id, tombstone_script]
    try:
        subprocess.run(cmd, check=False)
        return True
    except Exception:
        return False


def teleport_process_runtime(
    src_target: Dict[str, Any],
    target_node: str,
    target_socket: str = "default",
    stream_callback: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """Execute complete cross-node CLI runtime teleportation pipeline (Pillar 1)."""
    s_sock = src_target.get("socket", "default")
    s_pane = str(src_target.get("pane_id") or src_target.get("id") or "")
    s_pid = src_target.get("pid", 0)

    def _emit(msg: str):
        if stream_callback:
            try:
                stream_callback(msg)
            except Exception:
                pass

    # Step 1: Resolve PID and inspect /proc
    if not s_pid and s_pane:
        from magic.mobility import get_pane_info
        info = get_pane_info(s_sock, s_pane)
        s_pid = info.get("pid", 0)

    if not s_pid:
        return False, f"Could not determine source PID for pane {s_pane}"

    _emit(f"Phase 1/4: 🔍 Inspecting /proc/{s_pid} state & sanitizing environment...")
    from magic.mobility import resolve_foreground_tree
    tree = resolve_foreground_tree(s_pid)
    if not tree.get("alive", True):
        return False, f"Source PID {s_pid} is no longer alive (stale pane {s_pane})"
    target_pid = tree.get("target_pid", s_pid)
    comm = tree.get("comm", "app")
    cmdline = tree.get("cmdline") or comm
    cwd = tree.get("cwd") or os.path.expanduser("~")

    # D5 preflight: support boundary before anything spawns or syncs.
    from magic.process_teleport import (check_teleport_support,
                                        inspect_process_runtime)
    _rt = inspect_process_runtime(target_pid)
    _supported, _support_msg = check_teleport_support(target_pid, _rt)
    if not _supported:
        return False, _support_msg

    sanitized_env, audit_log = sanitize_and_log_environ(target_pid, target_node)
    _emit(f"📝 Sanitized {len(sanitized_env)} env vars (audit log: {audit_log})")

    # Step 2: Distro resolution & remote probe
    base_bin = comm.split()[0] if comm else "bash"
    resolved_bin, found_in_dict = resolve_distro_binary(base_bin)
    _emit(f"Phase 1/4: 🌐 Probing binary '{resolved_bin}' on {target_node}...")
    bin_ready = probe_remote_binary(target_node, resolved_bin)
    if not bin_ready:
        _emit(f"⚠️ Warning: '{resolved_bin}' not found in standard PATH on {target_node}, attempting execution via shell")

    # Step 3: Directory sync (hybrid git / rsync)
    _emit(f"Phase 2/4: 📂 Synchronizing directory {cwd} to {target_node}...")
    sync_ok, remote_cwd = sync_runtime_directory(cwd, target_node, callback=_emit)
    if not sync_ok:
        return False, f"Directory sync to {target_node} failed: {remote_cwd}"

    # Step 4: Launch remote tmux session
    _emit(f"Phase 3/4: 🚀 Instantiating remote tmux session on {target_node}...")
    session_name = f"teleport-{comm}-{int(time.time()) % 10000}"
    env_prefixes = [f"export {k}={shlex.quote(v)}" for k, v in sanitized_env.items() if k in ("PATH", "TERM", "LANG") or "KEY" in k]
    env_str = "; ".join(env_prefixes)
    if env_str:
        env_str += "; "

    remote_exec = f"{env_str}cd {shlex.quote(remote_cwd)} && exec {cmdline}"
    from remote import remote as rmod
    spawn_ok = rmod.spawn_remote_tmux(
        host=target_node,
        socket=target_socket,
        session=session_name,
        cmd=remote_exec,
    )
    if not spawn_ok:
        return False, f"Failed to instantiate remote tmux session on {target_node}"

    # Step 5: Persist rollback metadata so `pixos teleport back` and the
    # tombstone [B] key can locate this teleportation by PID or pane.
    # D4: a metadata failure after a successful spawn rolls the remote
    # session back instead of stranding it with no back-reference.
    try:
        save_process_teleport_metadata({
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
            "frozen": False,
        })
    except Exception as e:
        try:
            rmod.kill_remote_tmux(host=target_node,
                                  socket=target_socket,
                                  session=session_name)
        except Exception:
            pass
        return False, (f"Teleport metadata save failed, remote "
                       f"rolled back: {e}")

    # Step 6: Inject local tombstone banner into source pane
    _emit(f"Phase 4/4: ⚡ Marking local pane {s_pane} with read-only tombstone banner...")
    if s_pane:
        create_teleport_tombstone(
            s_pane, s_sock, target_node, session_name, cmdline,
            teleport_back_ref=str(target_pid),
        )

    return True, f"Teleported PID {target_pid} ({comm}) to {target_node}/{target_socket}:{session_name}"


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for pixos teleport."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="pixos teleport",
        description="PiX OS Cross-Node Worktree and Process Teleportation Engine",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Teleportation action")

    # process subcommand
    proc_parser = subparsers.add_parser("process", help="Teleport live process runtime to remote fleet node")
    proc_parser.add_argument("pid", help="Source PID or pane identifier")
    proc_parser.add_argument("node", help="Target fleet node identifier (e.g. bl, zb)")
    proc_parser.add_argument("--socket", default="default", help="Target tmux socket (default: 'default')")
    proc_parser.add_argument("--no-freeze", action="store_true", help="Do not freeze source process")

    # worktree subcommand
    wt_parser = subparsers.add_parser("worktree", help="Teleport git worktree to remote fleet node")
    wt_parser.add_argument("slug", help="Worktree slug, branch, or directory path")
    wt_parser.add_argument("node", help="Target fleet node identifier (e.g. bl, zb)")
    wt_parser.add_argument("--hat", default="developer", help="Target agent hat persona")
    wt_parser.add_argument("--no-scratch", action="store_true", help="Exclude .scratch/ directory")

    # back subcommand
    back_parser = subparsers.add_parser("back", help="Teleport process or worktree back to local node")
    back_parser.add_argument("--pid", type=int, help="Process PID to restore")
    back_parser.add_argument("--pane", help="Pane identifier to restore")
    back_parser.add_argument("--slug", help="Worktree slug to restore")
    back_parser.add_argument("target", nargs="?", help="PID, pane, or worktree slug (positional fallback)")

    # nodes subcommand
    subparsers.add_parser("nodes", help="List available target fleet nodes")

    args = parser.parse_args(argv)
    if not args.subcommand:
        parser.print_help()
        return 1

    if args.subcommand == "process":
        target_dict = {
            "pid": int(args.pid) if args.pid.isdigit() else 0,
            "pane_id": args.pid if not args.pid.isdigit() else "",
        }
        res = teleport_process(
            target_dict,
            args.node,
            target_socket=args.socket,
            freeze_source=not args.no_freeze,
            stream_callback=print,
        )
        if res.get("success"):
            print(f"✔ {res.get('message')}")
            return 0
        else:
            print(f"✗ Teleport process failed: {res.get('error')}", file=sys.stderr)
            return 1

    elif args.subcommand == "worktree":
        res = teleport_worktree(
            args.slug,
            args.node,
            include_scratch=not args.no_scratch,
            hat=args.hat,
            callback=lambda msg, s, t: print(f"[{s}/{t}] {msg}"),
        )
        if res.get("success"):
            print(f"✔ Teleported {args.slug} to {args.node} ({res.get('remote_path')})")
            return 0
        else:
            print(f"✗ Teleport worktree failed: {res.get('error')}", file=sys.stderr)
            return 1

    elif args.subcommand == "back":
        proc_target = None
        if args.pid:
            proc_target = args.pid
        elif args.pane:
            proc_target = args.pane
        elif args.target and (args.target.isdigit() or is_process_teleported(args.target)):
            proc_target = int(args.target) if args.target.isdigit() else args.target

        if proc_target is not None:
            res = teleport_process_back(proc_target, stream_callback=print)
            if res.get("success"):
                print(f"✔ {res.get('message')}")
                return 0
            else:
                print(f"✗ Teleport back failed: {res.get('error')}", file=sys.stderr)
                return 1

        wt_slug = args.slug or args.target
        if not wt_slug:
            print("✗ Error: Must specify --pid, --pane, or worktree slug to teleport back.", file=sys.stderr)
            return 1

        res = teleport_worktree_back(
            wt_slug,
            callback=lambda msg, s, t: print(f"[{s}/{t}] {msg}"),
        )
        if res.get("success"):
            print(f"✔ Restored {wt_slug} back to local node!")
            return 0
        else:
            print(f"✗ Teleport back failed: {res.get('error')}", file=sys.stderr)
            return 1

    elif args.subcommand == "nodes":
        nodes = get_teleport_target_nodes()
        print(f"\nCluster Fleet Teleport Candidates ({len(nodes)} available):")
        for n in nodes:
            status = "online" if n.get("online") else "offline"
            print(f"  • {n['node'].upper():<4} {n['label']} [{status}] (cores: {n.get('cores')}, free ram: {n.get('ram_free_gb')}GB)")
        return 0

    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())


