#!/usr/bin/env python3
"""agent_auto_cue.py — Focused-agent discovery, harness identity, cueing.

Niri focus + tmux pane scanning, argv0/cmdline harness resolution,
tmux-client parsing, kitty-window resolution, and the cue entry
point (with grill-command lookups). Depends on agent_auto_base,
agent_auto_audit, agent_auto_state + agent_auto_capture only.
Re-exported through the agent_auto facade.
"""

import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_audit as audit
import agent_auto_state as state_mod
import agent_auto_capture as capture


def _extract_conv_id_from_text(text: str) -> Optional[str]:
    """Extract standard UUID conversation ID from a title or cmdline string."""
    if not text:
        return None
    # 36-char UUID regex
    match = re.search(r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b", text)
    if match:
        return match.group(1).lower()
    # 8-char short ID regex e.g. 'agy-restored | 9bc3378c |'
    match_short = re.search(r"(?:agy-restored|working|idle|reviewing|agent)\s*\|\s*([0-9a-fA-F]{8})\b", text)
    if match_short:
        return match_short.group(1).lower()
    return None

_CONV_ARG_RE = re.compile(r"--conversation[= ]([0-9a-fA-F-]{8,36})")


def _extract_conv_id_from_cmdline(cmdline: str) -> Optional[str]:
    """Conversation UUID from a harness cmdline (`--conversation=<uuid>`).

    Full UUIDs only: the transcript store keys by them, and short
    prefixes are ambiguous across hundreds of conversations.
    """
    if not cmdline:
        return None
    match = _CONV_ARG_RE.search(cmdline)
    if not match:
        return None
    hit = _extract_conv_id_from_text(match.group(1))
    if hit and len(hit) == 36:
        return hit
    return None


def _extract_conv_id_from_pid_tree(pid: Optional[int]) -> Optional[str]:
    """Conversation UUID from a pane PID subtree (agy `--conversation=`).

    tmux session names and titles rarely carry the UUID, but the live
    harness process was started with it. Mirrors the harness-deep scan:
    pane PID plus recursive children, skipping this process. Never
    raises; doubt means None.
    """
    if not pid:
        return None
    try:
        pids = [int(pid)] + capture.get_process_children(int(pid))
    except (TypeError, ValueError):
        return None
    me = os.getpid()
    for child in pids:
        if child == me:
            continue
        hit = _extract_conv_id_from_cmdline(
            capture._get_process_cmdline(child))
        if hit:
            return hit
    return None

def _niri_socket_candidates() -> List[str]:
    """Niri IPC socket candidates when NIRI_SOCKET is unset.

    Keybind-spawned processes (Alt+A) inherit a bare environment
    without NIRI_SOCKET, so `niri msg` cannot connect and every
    focus query reports no focused window. Probe the well-known
    runtime paths directly.
    """
    cands: List[str] = []
    seen = os.environ.get("NIRI_SOCKET", "").strip()
    if seen:
        cands.append(seen)
    try:
        uid = os.getuid() if hasattr(os, "getuid") else 1000
    except Exception:
        uid = 1000
    rt = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    try:
        names = sorted(os.listdir(rt))
    except Exception:
        names = []
    # Main compositor first: viewer sockets (nori-*) may report a
    # floating utility window as focused while the operator's agent
    # pane sits on the main compositor. Prefer wayland-1 and
    # ipc-head0 before the viewer instances.
    def _sock_rank(n: str) -> tuple:
        if n == "niri.wayland-1.4456.sock":
            return (0, n)
        if n.startswith("niri.wayland-1."):
            return (1, n)
        if n == "ipc-head0.sock":
            return (2, n)
        return (3, n)
    for name in sorted(
            [n for n in names if n.startswith("niri.wayland-")
             and n.endswith(".sock")], key=_sock_rank):
        cands.append(os.path.join(rt, name))
    for name in ("ipc-head0.sock", "ipc-head1.sock", "ipc-head2.sock",
                 "ipc-head3.sock"):
        cands.append(os.path.join(rt, name))
    seen_set = set()
    out = []
    for c in cands:
        if c and c not in seen_set and os.path.exists(c):
            seen_set.add(c)
            out.append(c)
    return out


def get_focused_niri_window() -> Optional[Dict[str, Any]]:
    """Query Niri IPC to find the currently focused window."""
    try:
        env = dict(os.environ)
        sock = env.get("NIRI_SOCKET", "").strip()
        if sock and os.path.exists(sock):
            out = subprocess.check_output(
                ["niri", "msg", "-j", "windows"],
                stderr=subprocess.DEVNULL, timeout=1.5, env=env)
            windows = json.loads(out)
            if isinstance(windows, list):
                for w in windows:
                    if w.get("is_focused"):
                        return w
            return None
    except Exception:
        pass
    # Fallback: keybind-spawned trigger has no NIRI_SOCKET; try
    # each live socket path directly. A viewer socket may report a
    # floating utility window as focused while the operator's agent
    # pane sits on the main compositor — collect every candidate
    # and prefer one whose title/cmdline maps to an agent session.
    hits: List[Dict[str, Any]] = []
    for cand in _niri_socket_candidates():
        try:
            env = dict(os.environ)
            env["NIRI_SOCKET"] = cand
            out = subprocess.check_output(
                ["niri", "msg", "-j", "windows"],
                stderr=subprocess.DEVNULL, timeout=1.5, env=env)
            windows = json.loads(out)
            if isinstance(windows, list):
                for w in windows:
                    if w.get("is_focused"):
                        hits.append(w)
        except Exception:
            continue
    if not hits:
        return None
    if len(hits) == 1:
        return hits[0]
    for w in hits:
        title = str(w.get("title") or "")
        app_id = str(w.get("app_id") or "")
        if app_id == "kitty" or " → " in title or "muse-" in title or "agy-" in title:
            return w
    return hits[0]

def _grouping_lib():
    """Lazily import remote.grouping badge parsing (None when unavailable)."""
    try:
        from remote.grouping import extract_device_tag  # noqa: F401
        from remote import grouping as glib
        return glib
    except ImportError:
        pass
    except Exception:
        return None
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from remote import grouping as glib
        return glib
    except Exception:
        return None


def _local_node_names() -> set:
    """Lowercased names meaning this node (never remote-routed)."""
    names = {"localhost", "local", "home", "here"}
    try:
        import socket as _sock
        full = (_sock.gethostname() or "").strip().lower()
        if full:
            names.add(full)
            names.add(full.split(".")[0])
    except Exception:
        pass
    return names


def _fleet_node_names() -> set:
    """Lowercased fleet node names (presets + cached tailnet discovery)."""
    names = set(h.strip().lower() for h in os.environ.get("PIX_FLEET_HOSTS", "").split(",") if h.strip())
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from common.mesh_transport import KNOWN_FLEET_PRESETS
        names.update(str(p).strip().lower()
                     for p in (KNOWN_FLEET_PRESETS or []) if str(p).strip())
    except Exception:
        pass
    try:
        rmod = base._remote_lib()
        hosts = rmod.discover_hosts(refresh_cache=False) if rmod else []
        for h in hosts or []:
            for key in ("hostname", "dns_name"):
                val = str((h or {}).get(key) or "").strip().lower()
                if val:
                    names.add(val)
                    names.add(val.split(".")[0])
    except Exception:
        pass
    return names


def _window_ssh_cmdline(window_pid) -> str:
    """Interactive ssh/mosh cmdline under a window PID ("" when none).

    First interactive session wins: wrappers (`bash …/ssh super@bl`)
    and real clients (`ssh -t super@bl …`, `mosh …`) qualify;
    one-shot plumbing (`ssh -T …`, tunnels, forwarding) never does —
    the same interactivity rule the Niri workspace router applies.
    Never raises; doubt means "".
    """
    lines = _window_ssh_cmdlines(window_pid)
    return lines[0] if lines else ""


def _window_ssh_cmdlines(window_pid) -> List[str]:
    """All interactive ssh/mosh cmdlines under a window PID (ssh-shaped).

    First interactive session wins for node routing, but the full list
    lets the trigger mine remote tmux session names from wrapper
    remote commands. Never raises; doubt means [].
    """
    try:
        glib = _grouping_lib()
    except Exception:
        return []
    if glib is None:
        return []
    is_session = getattr(glib, "ssh_is_interactive_session", None)
    try:
        pids = capture.get_process_children(int(window_pid)) + [int(window_pid)]
    except (TypeError, ValueError):
        return []
    me = os.getpid()
    out: List[str] = []
    for c in pids:
        if c == me:
            continue
        try:
            cmdline = (capture._get_process_cmdline(c) or "").strip()
        except Exception:
            continue
        if not cmdline:
            continue
        parts = cmdline.split()
        exe = os.path.basename(parts[0]).lower()
        if exe == "ssh":
            if callable(is_session) and not is_session(cmdline):
                continue
            out.append(cmdline)
            continue
        if exe in ("mosh", "mosh-client"):
            out.append(cmdline)
            continue
        # Wrapper shells (`bash …/ssh host …`): the ssh token sits
        # mid-cmdline, so keep the ssh-shaped tail — the device
        # extractor only parses ssh lines from the exe onward.
        if exe in ("bash", "sh", "zsh", "fish", "dash"):
            for i, tok in enumerate(parts[1:], 1):
                if os.path.basename(tok).lower() not in ("ssh", "mosh", "mosh-client"):
                    continue
                tail = " ".join(parts[i:])
                if (os.path.basename(tok).lower() == "ssh"
                        and callable(is_session)
                        and not is_session(tail)):
                    break
                out.append(tail)
                break
    return out


def focused_window_node(win: Optional[Dict[str, Any]] = None) -> str:
    """Tailnet node owning the focused window ("" when local/unknown).

    Reads the fleet device badge (`[bl]` prefix, `name @ bl` suffix,
    `user@host` token) off the Niri focused window title/app-id, then
    falls back to an interactive ssh/mosh session in the window's own
    process subtree (an ssh window's title names the local view, never
    the node). The subtree fallback yields to a live local agent
    view: when the title's first token names an existing local tmux
    session, the operator is looking at that agent and a background
    ssh/tunnel elsewhere under the window PID must not hijack the
    press. Only known fleet/tailnet names route remote, and never
    this node itself — anything else stays on the local Alt+A path.
    """
    try:
        glib = _grouping_lib()
        if glib is None:
            return ""
        if win is None:
            win = get_focused_niri_window()
        if not win:
            return ""
        tag = ""
        for text in (win.get("title") or "", win.get("app_id") or ""):
            tag = glib.extract_device_tag(text) or ""
            if tag:
                break
        if not tag and win.get("pid"):
            if _title_names_local_session(win.get("title") or ""):
                return ""
            cmdline = _window_ssh_cmdline(win.get("pid"))
            if cmdline:
                tag = glib.extract_device_tag(cmdline) or ""
        tag = (tag or "").strip().lower()
        if not tag or tag in _local_node_names():
            return ""
        if tag not in _fleet_node_names():
            return ""
        return tag
    except Exception:
        return ""

def _title_names_local_session(title: str) -> bool:
    """True when a window title opens on a live local tmux session.

    Strips the fleet badge (`[bl] …`) and takes the first token — the
    same position `_remote_session_hint` reads the viewed session
    from for live titles — then checks it against local tmux sockets.
    Never raises; doubt means False (subtree fallback proceeds).
    """
    try:
        import re as _re
        text = (title or "").strip()
        if not text:
            return False
        text = _re.sub(r"^\s*\[[^\]]+\]\s*", "", text)
        tok = (text.split() or [""])[0].strip().rstrip("→:,")
        if not tok or not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,80}",
                                        tok):
            return False
        try:
            return bool(capture._tmux_session_exists_anywhere(
                tok, allow_default=True))
        except Exception:
            return False
    except Exception:
        return False


def _pane_tree_harness(pane_pid: Optional[int]) -> Optional[str]:
    """Harness binary running under a tmux pane pid (None when none).

    Authoritative process-tree check: the pane shell plus all
    descendants. Never raises; doubt means None.
    """
    try:
        if not pane_pid:
            return None
        pids = [pane_pid]
        try:
            pids = pids + list(capture.get_process_children(pane_pid) or [])
        except Exception:
            pass
        for pid in pids:
            try:
                hit = capture._cmdline_harness(
                    capture._get_process_cmdline(pid))
            except Exception:
                continue
            if hit:
                return hit
    except Exception:
        pass
    return None


def get_active_tmux_pane() -> Optional[Dict[str, Any]]:
    """Best agent pane across known tmux sockets and default socket.

    Harness-backed panes outrank everything else: a loose cue must
    land on the agent (muse in bl/help), never on a first-listed
    monitor TUI (btop in bl/0). Ties keep socket/session order, and
    with no harness anywhere the first active pane wins (legacy).
    """
    socket_candidates = ["agy", "agents", "muse"]
    sock_dir = os.path.join(base.HOME, ".config", "tmux", "sockets")
    if os.path.isdir(sock_dir):
        for s in os.listdir(sock_dir):
            if s not in socket_candidates:
                socket_candidates.append(s)

    # Check sockets
    all_sockets = [os.path.join(sock_dir, s) for s in socket_candidates if os.path.exists(os.path.join(sock_dir, s))]
    # Also include None for default tmux socket
    all_sockets.append(None)

    ranked = []
    for sock in all_sockets:
        cmd = ["tmux"]
        if sock:
            cmd.extend(["-S", sock])
        cmd.extend(["list-panes", "-a", "-F", "#{session_name} #{pane_id} #{pane_pid} #{pane_active} #{session_attached} #{pane_title} #{pane_current_command}"])
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=1.5)
            for line in out.strip().splitlines():
                parts = line.strip().split(maxsplit=6)
                if len(parts) >= 6:
                    sess_name, pane_id, pane_pid, is_active, is_attached, title = parts[:6]
                    curr_cmd = parts[6] if len(parts) > 6 else ""
                    if is_active == "1":
                        pane_pid_int = int(pane_pid) if pane_pid.isdigit() else None
                        conv_id = (_extract_conv_id_from_text(title)
                                   or _extract_conv_id_from_text(sess_name)
                                   or _extract_conv_id_from_pid_tree(pane_pid_int))
                        ranked.append({
                            "session": sess_name,
                            "pane_id": pane_id,
                            "pid": pane_pid_int,
                            "socket": os.path.basename(sock) if sock else "default",
                            "socket_path": sock or "",
                            "title": title,
                            "command": curr_cmd,
                            "conversation_id": conv_id,
                            "attached": is_attached == "1",
                        })
        except Exception:
            continue
    for cand in ranked:
        if (detect_harness_from_text(cand["title"], cand["command"],
                                     cand["session"])
                or _pane_tree_harness(cand["pid"])):
            return cand
    return ranked[0] if ranked else None

def detect_harness_from_text(*texts: str) -> Optional[str]:
    """Known harness binary named by word tokens, else None.

    Token match, never substring: a title like "pixos" must not detect
    "pi", and "api" must not either. First match in precedence order.
    """
    tokens = set()
    for t in texts:
        tokens.update(re.findall(r"[a-z0-9]+", (t or "").lower()))
    for h in capture.CUE_HARNESS_BINARIES:
        if h in tokens:
            return h
    return None

DEFAULT_GRILL_COMMAND = "/grill-me"

HARNESS_GRILL_COMMANDS = {
    "muse": "/grill",
}

HARNESS_AUTH_SCOPES = {
    "agy": "antigravity",
    "muse": "meta",
}

def _app_manifest(harness: Optional[str]) -> Optional[Dict[str, Any]]:
    """App-registry manifest for a harness (None when unavailable)."""
    if not harness:
        return None
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from app.app_registry import get_app_manifest
        res = get_app_manifest(str(harness).strip().lower())
        return res if isinstance(res, dict) else None
    except Exception:
        return None

def harness_standard(harness: Optional[str]) -> Dict[str, Any]:
    """Full per-harness standard: bin, version, grill_command, auth_scope.

    App-registry manifest wins; built-in map covers the rest; unknown
    harnesses degrade to /grill-me with an empty bin/version/scope.
    Never raises (headless/registry-less safe).
    """
    key = (harness or "").strip().lower()
    manifest = _app_manifest(key) or {}
    try:
        cmd = str(manifest.get("command") or key or "").strip()
        bin_name = cmd.split()[0] if cmd else key
    except Exception:
        bin_name = key
    grill = (manifest.get("grill_command") or
             HARNESS_GRILL_COMMANDS.get(key) or
             DEFAULT_GRILL_COMMAND)
    return {
        "bin": bin_name,
        "version": manifest.get("version") or "",
        "grill_command": grill,
        "auth_scope": (manifest.get("auth_scope") or
                       HARNESS_AUTH_SCOPES.get(key) or ""),
    }

def grill_command_for(harness: Optional[str]) -> str:
    """Interview slash command for a harness (default /grill-me)."""
    try:
        return harness_standard(harness).get("grill_command") or DEFAULT_GRILL_COMMAND
    except Exception:
        return DEFAULT_GRILL_COMMAND

def _pane_harness(current_cmd: Optional[str],
                  start_cmd: Optional[str]) -> Optional[str]:
    """Harness for pane commands, foreground binary first.

    Worker start commands embed every harness name in their prompt
    blob, so the current command must win over precedence order.
    """
    return (detect_harness_from_text(current_cmd or "")
            or detect_harness_from_text(start_cmd or ""))

def _session_harness(session: str, socket: str = "agy",
                     allow_default: bool = False) -> Optional[str]:
    """Harness binary in a tmux session's foreground (None when unknown)."""
    if not session:
        return None
    try:
        sock_path = capture._find_socket_path(socket or "agy",
                                      allow_default=allow_default)
        if not sock_path:
            return None
        cmd = ["tmux", "-S", sock_path,
               "list-panes", "-t", f"={session}",
               "-F", "#{pane_current_command}\t#{pane_start_command}"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        if res.returncode != 0 or not (res.stdout or "").strip():
            return None
        cur, _, start = (res.stdout.splitlines()[0] + "\t").partition("\t")
        return _pane_harness(cur.strip(), start.strip())
    except Exception:
        return None

def grill_command_for_session(session: Optional[str] = None,
                              socket: str = "agy",
                              allow_default: bool = False) -> str:
    """Interview slash command for a session: foreground-harness
    detection wins, else the cued agent's harness (when the session
    matches the cue or none was given), else the default."""
    harness = None
    if session:
        harness = _session_harness(session, socket,
                                   allow_default=allow_default)
    if not harness:
        try:
            cued = state_mod.get_auto_state().get("cued_agent") or {}
            if not session or cued.get("session") == session:
                harness = cued.get("harness") or None
        except Exception:
            harness = None
    return grill_command_for(harness)

def cue_active_agent(target_id: Optional[str] = None, source: str = "manual",
                   strict_focus: bool = False) -> Dict[str, Any]:
    """Capture and cue active agent from the focused terminal or active tmux pane.

    If target_id is provided, cues that specific agent ID/conversation ID directly.
    Otherwise inspects Niri focused window and tmux hierarchy.
    When source == "follow_focus", applies sticky latching on non-agent windows
    instead of falling back to unrelated background tmux sessions.
    When strict_focus is True, only the focused window may cue (steps 2-3
    fallbacks to background tmux panes / runtime state are skipped), so a
    mod+a toggle never touches an agent the user is not looking at.
    """
    state = state_mod.get_auto_state()
    agent_info: Optional[Dict[str, Any]] = None
    now = int(time.time())

    # If explicit target_id provided
    if target_id:
        if base._is_remote_session(target_id):
            host, _, rsess = target_id[len("remote:"):].partition("/")
            if host and rsess:
                agent_info = {
                    "id": target_id,
                    "conversation_id": "",
                    "name": f"remote:{host}/{rsess[:12]}",
                    "title": f"Remote Agent ({host}/{rsess})",
                    "session": target_id,
                    "socket": "remote",
                    "remote_host": host,
                    "remote_session": rsess,
                    "pid": None,
                    "source": "explicit_remote",
                    "harness": "remote",
                    "state": "running",
                }
        if not agent_info:
            sess_val = target_id
            sock_val = "agy"
            kwid = None
            ksock = None
            if target_id.startswith("tmux:"):
                part = target_id[len("tmux:"):].partition("/")
                sock_val = part[0] or "agy"
                sess_val = part[2] or part[0]
            elif "/" in target_id and not target_id.startswith(("http:", "https:")):
                part = target_id.partition("/")
                sock_val = part[0]
                sess_val = part[2]
            elif target_id.startswith("kitty:"):
                sess_val = target_id
                sock_val = "window"
                kwid = target_id.split(":", 1)[1]
            agent_info = {
                "id": target_id,
                "conversation_id": target_id,
                "name": f"agent:{target_id[:8]}",
                "title": f"Explicit Agent Cue ({target_id[:8]})",
                "session": sess_val,
                "socket": sock_val,
                "window_id": kwid,
                "kitty_socket": ksock,
                "pid": None,
                "source": "explicit",
                "harness": "agent",
                "state": "running",
            }

    # 1. Inspect focused window in Niri
    if not agent_info:
        win = get_focused_niri_window()
        if win:
            title = win.get("title", "")
            app_id = win.get("app_id", "")
            pid = win.get("pid")
            conv_id = _extract_conv_id_from_text(title)

            # Check if title or app_id indicates agent or terminal
            is_terminal = app_id.lower() in ("kitty", "foot", "alacritty", "wezterm", "org.wezfurlong.wezterm", "gnome-terminal", "xterm", "terminal", "ghostty", "com.mitchellh.ghostty", "ptyxis", "org.gnome.ptyxis", "konsole", "org.kde.konsole")
            is_agent_title = any(k in title for k in ("agy", "agent", "working", "idle", "reviewing", "tool_use", "pi", "muse", "claude"))

            detected_cmd = ""
            detected_harness = ""
            tmux_sock = "agy"
            tmux_sess = ""
            tmux_pane_id = ""
            found_pid = pid

            if pid and (is_terminal or is_agent_title or conv_id):
                # Inspect process tree under terminal
                children = capture.get_process_children(pid)
                all_pids = [pid] + children
                for c_pid in all_pids:
                    cmdline = capture._get_process_cmdline(c_pid)
                    if not conv_id:
                        conv_id = _extract_conv_id_from_text(cmdline)
                    if "tmux" in cmdline and ("attach" in cmdline or "a" in cmdline):
                        m_sess = re.search(r"-t\s+([^\s]+)", cmdline)
                        if m_sess:
                            tmux_sess = m_sess.group(1)
                        m_sock = re.search(r"-S\s+([^\s]+)", cmdline)
                        if m_sock:
                            tmux_sock = os.path.basename(m_sock.group(1))
                    # Executed-harness match first (argv0: the process tree
                    # proves an agy/pi/muse runtime lives here, whatever
                    # the window title says), token fallback for legacy
                    # wrapper shapes the argv0 rule cannot name.
                    exec_hit = capture._cmdline_harness(cmdline)
                    token_hit = (detect_harness_from_text(cmdline)
                                 if not exec_hit else "")
                    if exec_hit or token_hit:
                        detected_cmd = cmdline.split()[0] if cmdline else ""
                        found_pid = c_pid
                        if exec_hit:
                            detected_harness = exec_hit

            is_valid_agent = bool(conv_id or is_agent_title or detected_cmd)
            if is_valid_agent and not conv_id:
                # No conversation identity: only cue when the tmux session
                # reference resolves, so stray terminals (e.g. a bare shell
                # whose child merely mentions a harness) never become cues.
                if not (tmux_sess and capture._tmux_session_exists(
                        tmux_sock, tmux_sess, allow_default=True)):
                    is_valid_agent = False
            strict_harness = ""
            if not is_valid_agent and pid and (is_terminal or is_agent_title or conv_id):
                # Bare tty agent (no tmux, no conversation id): accept only
                # when a real harness binary executes under the window
                # (argv0 match — mere mentions still reject).
                strict_harness = window_harness_argv0(pid)
                if strict_harness:
                    is_valid_agent = True
            if not is_valid_agent and pid:
                # Tmux-pane agent: the harness hangs under the tmux server,
                # not the terminal, so resolve it through tmux pane logic.
                # Scoped to this window's own client (attach/new/switch) —
                # a pane scan never cues another window's session.
                tclient = _window_tmux_client(pid)
                if tclient:
                    _cpid, tcmd = tclient
                    hint_sess, hint_sock = _parse_tmux_target(tcmd)
                    if not hint_sess:
                        # Flag-less client (bare `tmux`): resolve the exact
                        # session via the client's server mapping instead of
                        # guessing across sockets.
                        hint_sess = (_resolve_client_session(hint_sock, _cpid)
                                     or hint_sess)
                    hit = find_tmux_harness_pane(
                        sess_hint=hint_sess or None,
                        sock_hint=hint_sock)
                    if hit:
                        tmux_sess, tmux_sock = hit["session"], hit["socket"]
                        strict_harness = hit["harness"]
                        is_valid_agent = True
                        # Pin the HARNESS pane (hit["pane_id"]), not the
                        # client's viewed pane: a multi-pane session can
                        # view a bare-shell sibling while the agent runs
                        # elsewhere, and the viewed pin would adopt Pixie
                        # frames and type prompts into that shell. The
                        # viewed pane is only a fallback when the
                        # harness pane id is unusable.
                        if (hit.get("pane_id") or "").startswith("%"):
                            tmux_pane_id = hit["pane_id"]
                        else:
                            try:
                                _cue_pane = _resolve_client_pane(
                                    hit["socket"], _cpid)
                            except Exception:
                                _cue_pane = ""
                            if _cue_pane:
                                tmux_pane_id = _cue_pane
            if is_valid_agent and not tmux_pane_id and tmux_sess:
                # Fast path (title/conv-valid, no harness fallback):
                # the pin must land here too — prefer the session's
                # harness pane (a viewed bare-shell sibling must not
                # take Pixie frames), falling back to the viewing
                # client's pane. Without any pin the cue carries
                # session-only and every leg re-resolves to the
                # currently viewed pane.
                try:
                    _hpane = capture._agent_pane_id(tmux_sock, tmux_sess)
                except Exception:
                    _hpane = ""
                if (_hpane or "").startswith("%"):
                    tmux_pane_id = _hpane
                else:
                    try:
                        tclient = _window_tmux_client(pid)
                    except Exception:
                        tclient = None
                    if tclient:
                        try:
                            _cue_pane = _resolve_client_pane(
                                tmux_sock, tclient[0])
                        except Exception:
                            _cue_pane = ""
                        if _cue_pane:
                            tmux_pane_id = _cue_pane
            if not is_valid_agent and not detected_cmd:
                # TUI viewer pane (trix/pix runs): the window runs a
                # viewer, not the harness — but its title carries the
                # viewed session (e.g. "sess → … (muse)"). Cue the
                # viewed session when it exists and holds an agent.
                try:
                    import re as _re
                    tok = ((title or "").strip().split() or [""])[0]
                    tok = tok.strip().rstrip("→:,")
                    if (tok and _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,80}", tok)
                            and _title_names_local_session(title)):
                        hit = find_tmux_harness_pane(sess_hint=tok)
                        if hit:
                            tmux_sess, tmux_sock = hit["session"], hit["socket"]
                            strict_harness = hit["harness"]
                            is_valid_agent = True
                            if (hit.get("pane_id") or "").startswith("%"):
                                tmux_pane_id = hit["pane_id"]
                except Exception:
                    pass
            if is_valid_agent:
                agent_name = conv_id[:12] if conv_id else (tmux_sess or (title[:24] if title else f"win-{win.get('id')}"))
                surface_note = ""
                # Executed harness for this window: the bare-tty strict
                # match wins, else the argv0 hit from the process-tree
                # scan above (a conv-carrying kitty agent has no strict
                # leg — it was already valid — but the runtime is just
                # as provably under this window).
                win_harness = strict_harness or detected_harness
                if ((win.get("app_id") or "").lower() == "kitty"
                        and win_harness and not tmux_sess):
                    try:
                        _kh = _resolve_focused_kitty_window(win, win_harness)
                    except Exception:
                        _kh = None
                    if _kh is not None:
                        # Kitty-addressable agent (conv-carrying or
                        # bare): route Alt+A legs through kitty RC
                        # (focus-free, verifiable) instead of a tmux
                        # session name that only exists in the title.
                        sess_name = f"kitty:{_kh.get('id')}"
                        sock_name = "window"
                        kitty_socket = _kh.get("socket") or ""
                        agent_info = {
                            "id": conv_id or agent_name,
                            "conversation_id": conv_id or "",
                            "name": agent_name,
                            "title": title or "Terminal Agent",
                            "window_id": win.get("id"),
                            "kitty_socket": kitty_socket,
                            "surface_note": surface_note,
                            "session": sess_name,
                            "socket": sock_name,
                            "pid": found_pid,
                            "source": "focus_terminal",
                            "harness": win_harness,
                            "state": "running",
                        }
                        if tmux_pane_id and sock_name != "window":
                            agent_info["pane_id"] = tmux_pane_id
                if not agent_info:
                    if strict_harness and not tmux_sess and not conv_id:
                        khit = (_resolve_focused_kitty_window(win, strict_harness)
                                if (win.get("app_id") or "").lower() == "kitty"
                                else None)
                        kitty_socket = (khit or {}).get("socket") or ""
                        if khit is not None:
                            # Kitty-addressable bare agent: routes Alt+A legs
                            # through kitty RC (focus-free, verifiable).
                            sess_name = f"kitty:{khit.get('id')}"
                        else:
                            # Synthetic window session: routes rescue to the
                            # bare-window path and can never collide with tmux.
                            sess_name = f"window-{win.get('id')}"
                            if (win.get("app_id") or "").lower() == "kitty":
                                try:
                                    _lib = base._auto_lib()
                                    _socks = (_lib.find_all_kitty_sockets()
                                              if _lib and hasattr(
                                                  _lib, "find_all_kitty_sockets")
                                              else [])
                                except Exception:
                                    _lib, _socks = None, []
                                if not _socks:
                                    surface_note = ("kitty remote control unavailable: "
                                                    "no RC socket, relaunch kitty to enable Alt+A")
                                elif (_lib is not None
                                        and not _kitty_instance_rc_reachable(win, _lib)):
                                    surface_note = (
                                        f"this kitty instance (pid {win.get('pid')}) "
                                        "exposes no remote-control socket — "
                                        "relaunch it to enable Alt+A")
                                else:
                                    surface_note = ("kitty window not matched in "
                                                    "remote-control listing (ambiguous or transient)")
                        sock_name = "window"
                    else:
                        sess_name = tmux_sess or agent_name
                        sock_name = tmux_sock
                        kitty_socket = ""
                    agent_info = {
                        "id": conv_id or agent_name,
                        "conversation_id": conv_id or "",
                        "name": agent_name,
                        "title": title or "Terminal Agent",
                        "window_id": win.get("id"),
                        "kitty_socket": kitty_socket,
                        "surface_note": surface_note,
                        "session": sess_name,
                        "socket": sock_name,
                        "pid": found_pid,
                        "source": "focus_terminal",
                        "harness": (detect_harness_from_text(title, detected_cmd)
                                    or win_harness or "agent"),
                        "state": "running",
                    }
                    if tmux_pane_id and sock_name != "window":
                        agent_info["pane_id"] = tmux_pane_id
            elif source == "follow_focus":
                # Focused window is non-agent (e.g. browser, editor, or plain shell).
                # Latch existing cued agent in sticky standby rather than stealing focus
                # or cueing unrelated background tmux panes.
                if state.get("cued_agent"):
                    state["latched"] = True
                    state["latched_at"] = now
                    state["last_action"] = "focus_latched_standby"
                    state_mod.save_auto_state(state)
                    return {
                        "success": True,
                        "cued_agent": state["cued_agent"],
                        "latched": True,
                        "message": f"Sticky latched '{state['cued_agent'].get('name', 'agent')}' during non-agent focus",
                        "state": state,
                    }
                return {
                    "success": False,
                    "cued_agent": None,
                    "latched": False,
                    "message": "Non-agent window focused (follow_focus active)",
                    "state": state,
                }

    # 1b. Trix passthrough: trix runs outside tmux (no client in its
    # subtree), so step 1 can never resolve its col2 selection.
    # Read the published selection; local sessions verify through
    # the session-scoped harness scan (sess_hint pins the session,
    # so it cannot misroute), remote nodes route remote:<host>/<s>.
    if not agent_info and source != "follow_focus":
        try:
            _twin = get_focused_niri_window()
        except Exception:
            _twin = None
        if _twin and _is_trix_window(_twin, _twin.get("pid")):
            _tsel = _read_trix_focus()
            if _tsel:
                _tnode = (_tsel.get("node") or "local").strip().lower()
                _tsock = (_tsel.get("socket") or "").strip()
                _tsess = (_tsel.get("session") or "").strip()
                _tpane = (_tsel.get("pane_id") or "").strip()
                if (_tnode not in ("local", "", "localhost", "home", "here")
                        and _tsess):
                    agent_info = {
                        "id": f"remote:{_tnode}/{_tsess}",
                        "conversation_id": "",
                        "name": _tsess[:12] if len(_tsess) > 12 else _tsess,
                        "title": f"trix:{_tnode}/{_tsess}",
                        "window_id": _twin.get("id"),
                        "session": f"remote:{_tnode}/{_tsess}",
                        "socket": "remote",
                        "remote_host": _tnode,
                        "remote_session": _tsess,
                        "pid": None,
                        "source": "trix_focus",
                        "harness": "remote",
                        "state": "running",
                    }
                elif _tsess:
                    _thit = find_tmux_harness_pane(
                        sess_hint=_tsess,
                        sock_hint=_tsock if _tsock else None)
                    if _thit:
                        agent_info = {
                            "id": _tsess,
                            "conversation_id": "",
                            "name": _tsess,
                            "title": f"trix:{_tsess}",
                            "window_id": _twin.get("id"),
                            "session": _thit["session"],
                            "socket": _thit["socket"],
                            "pane_id": _thit.get("pane_id") or _tpane or None,
                            "pid": None,
                            "source": "trix_focus",
                            "harness": _thit.get("harness") or "agent",
                            "state": "running",
                        }

    # 2. Inspect active tmux pane if no focused agent found (manual cue mode only)
    if not agent_info and source != "follow_focus" and not strict_focus:
        tmux_pane = get_active_tmux_pane()
        if tmux_pane:
            conv_id = tmux_pane.get("conversation_id")
            sess = tmux_pane.get("session", "main")
            agent_name = conv_id[:12] if conv_id else sess
            agent_info = {
                "id": conv_id or sess,
                "conversation_id": conv_id or "",
                "name": agent_name,
                "title": tmux_pane.get("title") or f"tmux:{sess}",
                "session": sess,
                "pane_id": tmux_pane.get("pane_id"),
                "socket": tmux_pane.get("socket", "agy"),
                "socket_path": tmux_pane.get("socket_path", ""),
                "pid": tmux_pane.get("pid"),
                "source": "tmux_pane",
                "harness": "agy",
                "state": "running",
            }

    # 3. Fallback: match from active runtime state (manual cue mode only)
    if not agent_info and source != "follow_focus" and not strict_focus:
        try:
            from agent import get_all_runs
            live_runs = [r for r in get_all_runs(include_history=False) if r.get("is_live")]
            if live_runs:
                # Pick the most recently active
                top = live_runs[0]
                agent_info = {
                    "id": top.get("conversation_id") or top.get("run_id"),
                    "conversation_id": top.get("conversation_id") or "",
                    "name": top.get("name") or top.get("run_id")[:12],
                    "title": top.get("name") or "Live Agent",
                    "session": top.get("session") or top.get("run_id"),
                    "socket": top.get("socket") or "agy",
                    "pid": top.get("pid"),
                    "source": "runtime_state",
                    "harness": top.get("harness") or "agy",
                    "state": top.get("state") or "running",
                }
        except Exception:
            pass

    now = int(time.time())
    if agent_info:
        cur_cued = state.get("cued_agent")
        if cur_cued and cur_cued.get("id") == agent_info.get("id") and cur_cued.get("window_id") == agent_info.get("window_id"):
            return {
                "success": True,
                "cued_agent": agent_info,
                "message": f"Already cued to '{agent_info['name']}'",
                "state": state,
            }
        state["cued_agent"] = agent_info
        state["cued_at"] = now
        state["last_action"] = f"cued_{agent_info['name']}"
        state.setdefault("history", []).append({
            "action": "cue_agent",
            "agent": agent_info["name"],
            "id": agent_info.get("id"),
            "source": agent_info.get("source"),
            "timestamp": now,
        })
        state["history"] = state["history"][-50:]
        state_mod.save_auto_state(state)
        audit._audit_log("cue", {"id": agent_info.get("id"),
                           "session": agent_info.get("session"),
                           "socket": agent_info.get("socket"),
                           "harness": agent_info.get("harness"),
                           "source": agent_info.get("source"),
                           "cue_source": source})
        return {
            "success": True,
            "cued_agent": agent_info,
            "message": f"Cued agent '{agent_info['name']}' from {agent_info['source']}",
            "state": state,
        }
    else:
        msg = ("No agent runtime in the focused window"
               if strict_focus else
               "No active agent found in focused terminal or tmux panes")
        audit._audit_log("cue_miss", {"message": msg, "cue_source": source,
                                "strict_focus": bool(strict_focus)})
        return {
            "success": False,
            "cued_agent": None,
            "message": msg,
            "state": state,
        }

def _window_agent_binary(window_pid) -> str:
    """Agent binary running under a window PID ("" when unverified)."""
    try:
        # Descendants first: the window's own cmdline can merely mention
        # an agent (e.g. a --title flag), so prefer the real child match.
        pids = capture.get_process_children(int(window_pid)) + [int(window_pid)]
    except (TypeError, ValueError):
        return ""
    me = os.getpid()
    for c in pids:
        if c == me:
            continue
        cmdline = capture._get_process_cmdline(c)
        if not cmdline:
            continue
        h = detect_harness_from_text(cmdline)
        if h:
            argv0 = cmdline.split()[0]
            return argv0 if h in argv0 else f"{h} ({argv0})"
    return ""

def _trix_focus_path() -> str:
    """Path of the trix selection publication ("" when unusable)."""
    try:
        run_dir = os.environ.get("XDG_RUNTIME_DIR") or ""
        if not run_dir:
            try:
                import tempfile as _tf
                run_dir = _tf.gettempdir()
            except Exception:
                return ""
        return os.path.join(run_dir, "trix-focus.json")
    except Exception:
        return ""


def _read_trix_focus(max_age_sec: int = 300) -> Optional[Dict[str, Any]]:
    """Latest trix col2 selection ({node, socket, session, pane_id}) or None.

    Written by trix on every settled selection change (then only on
    change — a resting highlight writes once). Stale (>5min) or
    malformed files mean trix is gone — never cue a ghost. The
    session still verifies live through find_tmux_harness_pane, so
    a stale-but-live entry cannot misroute; only a dead trix's
    orphan file is rejected here.
    """
    try:
        path = _trix_focus_path()
        if not path or not os.path.isfile(path):
            return None
        try:
            age = time.time() - os.path.getmtime(path)
        except Exception:
            return None
        if age < 0 or age > max_age_sec:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        sess = str(data.get("session") or "").strip()
        if not sess:
            return None
        return {
            "node": str(data.get("node") or "local").strip() or "local",
            "socket": str(data.get("socket") or "default").strip() or "default",
            "session": sess,
            "pane_id": str(data.get("pane_id") or "").strip(),
        }
    except Exception:
        return None


def _is_trix_window(win: Dict[str, Any], pid: Optional[int]) -> bool:
    """True when the focused window runs trix (title or cmdline)."""
    try:
        for text in (win.get("title") or "", win.get("app_id") or ""):
            toks = set(re.findall(r"[a-z0-9]+", str(text).lower()))
            if "trix" in toks:
                return True
        if pid:
            for c in capture.get_process_children(int(pid)) + [int(pid)]:
                if c == os.getpid():
                    continue
                cmdline = (capture._get_process_cmdline(c) or "").strip()
                if not cmdline:
                    continue
                # trix runs as `python3 …/bin/trix`, so argv0 is the
                # interpreter — match any path part (trix launcher or
                # tree_navigator.py real file), not just argv0.
                for part in cmdline.split():
                    base = os.path.basename(part).lower()
                    if base in ("trix", "tree_navigator.py"):
                        return True
    except Exception:
        pass
    return False


_TMUX_ARGV0 = frozenset({"tmux", "tmux.bin"})

def window_harness_argv0(window_pid) -> str:
    """Harness binary truly EXECUTED under a window PID ("" when none).

    Launcher-shape aware (`agy.bin`, `muse-bin-*`, `python3 …/muse`):
    a cmdline that merely mentions a harness (a --title flag, grep
    arguments, a matched tmux attach line) does NOT qualify. Used to
    scope mod+a cueing to real tty/bash agent runtimes such as agy,
    muse, and pi.
    """
    try:
        pids = capture.get_process_children(int(window_pid)) + [int(window_pid)]
    except (TypeError, ValueError):
        return ""
    me = os.getpid()
    for c in pids:
        if c == me:
            continue
        harness = capture._cmdline_harness(capture._get_process_cmdline(c))
        if harness:
            return harness
    return ""

def _resolve_focused_kitty_window(win: Dict[str, Any], harness: str) -> Optional[Dict[str, Any]]:
    """Kitty RC window record for a focused kitty window (None unless certain).

    Bridges the Niri window namespace to the kitty RC namespace for Alt+A
    on conv-less kitty agents. Certain means exactly one RC window
    executes the verified harness within this window's process subtree
    (the record's precomputed harness scans every foreground process,
    so agents nested under their shell still match). The record carries
    its RC socket, which travels with the cue, so cross-socket id
    collisions cannot misroute downstream. Same-instance ties (two tabs
    running the harness) prefer the RC-focused window; anything still
    ambiguous fails closed to the legacy window path.
    """
    if (win.get("app_id") or "").lower() != "kitty":
        return None
    if not harness:
        return None
    lib = base._auto_lib()
    if lib is None or not hasattr(lib, "list_all_kitty_windows"):
        return None
    try:
        wins = lib.list_all_kitty_windows() or []
    except Exception:
        return None
    if not wins:
        return None
    try:
        wpid = int(win.get("pid") or 0)
        subtree = set(capture.get_process_children(wpid)) | {wpid}
    except (TypeError, ValueError):
        subtree = set()
    prefer_key = any("harness" in w for w in wins)
    matches = []
    for w in wins:
        if prefer_key:
            wh = w.get("harness") or ""
        else:
            fg = " ".join(w.get("cmdline", []) or [])
            wh = capture._cmdline_harness(fg)
        if wh != harness:
            continue
        wpid = w.get("pid")
        if wpid is not None and subtree:
            try:
                if int(wpid) not in subtree:
                    continue
            except (TypeError, ValueError):
                pass
        matches.append(w)
    if len(matches) == 1:
        return matches[0]
    focused = [w for w in matches if w.get("is_focused")]
    if len(focused) == 1:
        return focused[0]
    return None


def _kitty_instance_rc_reachable(win: Dict[str, Any], lib: Any) -> bool:
    """True when any RC window belongs to the focused kitty's subtree.

    Distinguishes "this kitty instance exposes no remote-control
    socket" (relaunch remedy) from genuine cross-window ambiguity.
    Uncertain (empty/failed listing, unparsable pid) returns True so
    callers keep the legacy ambiguous note instead of a wrong remedy.
    """
    try:
        wins = lib.list_all_kitty_windows() or []
    except Exception:
        return True
    if not wins:
        return True
    try:
        wpid = int(win.get("pid") or 0)
        subtree = set(capture.get_process_children(wpid)) | {wpid}
    except (TypeError, ValueError):
        return True
    for w in wins:
        if w.get("pid") is None:
            continue
        try:
            if int(w.get("pid")) in subtree:
                return True
        except (TypeError, ValueError):
            continue
    return False

_TMUX_CLIENT_VERBS = frozenset({
    "attach", "a", "attach-session", "new", "new-session",
    "switch-client", "switch",
})

_TMUX_GLOBAL_VALUE_FLAGS = frozenset({"-S", "-f", "-L", "-T"})

def _tmux_cmdline_is_client(parts: List[str]) -> bool:
    """True for real tmux client invocations (argv already split).

    Accepts explicit attach/new/switch verbs and verb-less implicit
    clients (bare `tmux [global flags]` attaches or creates). Any other
    subcommand (ls, send-keys, capture-pane, ...) never qualifies.
    """
    rest = parts[1:]
    if not rest:
        return True
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in _TMUX_CLIENT_VERBS:
            return True
        if tok in _TMUX_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        base, eq, _ = tok.partition("=")
        if tok.startswith("-") and eq and base in _TMUX_GLOBAL_VALUE_FLAGS:
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return False
    return True

def _window_tmux_client(window_pid) -> Optional[Tuple[int, str]]:
    """(pid, cmdline) of a tmux client under a window PID (None when absent).

    Matches real client verbs (attach/new/switch) plus verb-less implicit
    clients (bare `tmux`): housekeeping invocations such as `tmux ls` or
    `tmux send-keys` do not qualify.
    """
    try:
        pids = capture.get_process_children(int(window_pid)) + [int(window_pid)]
    except (TypeError, ValueError):
        return None
    me = os.getpid()
    for c in pids:
        if c == me:
            continue
        cmdline = (capture._get_process_cmdline(c) or "").strip()
        if not cmdline:
            continue
        parts = cmdline.split()
        if os.path.basename(parts[0]) not in _TMUX_ARGV0:
            continue
        if _tmux_cmdline_is_client(parts):
            return c, cmdline
    return None

def _window_tmux_client_cmdline(window_pid) -> Optional[str]:
    """Full cmdline of a tmux client under a window PID (None when absent)."""
    hit = _window_tmux_client(window_pid)
    return hit[1] if hit else None

def _parse_tmux_target(cmdline: str) -> Tuple[str, Optional[str]]:
    """Extract (session_hint, socket_hint) from a tmux client cmdline.

    Understands `-t` (attach/switch target) and `-s` (new-session name),
    with or without `=`, plus `-S` socket paths. Targets are normalized
    (`=sess` / `sess:window` -> `sess`).
    """
    sess_hint = ""
    sock_hint: Optional[str] = None
    if not cmdline:
        return sess_hint, sock_hint
    # Flags must be standalone tokens: the "-s" inside the
    # "attach-session"/"new-session" verbs themselves must never match.
    m_sock = re.search(r"(?:^|\s)-S\s*=?\s*([^\s]+)", cmdline)
    if m_sock:
        sock_hint = os.path.basename(m_sock.group(1))
    for flag in ("-t", "-s"):
        m = re.search(r"(?:^|\s)%s\s*=?\s*([^\s]+)" % re.escape(flag),
                      cmdline)
        if m:
            sess_hint = m.group(1).split(":")[0].lstrip("=")
            if sess_hint:
                break
    return sess_hint, sock_hint

def _resolve_client_pane(sock_hint: Optional[str],
                         client_pid: int) -> str:
    """Pane id a tmux client PID currently views ("" when unknown).

    Mirrors _resolve_client_session but returns #{pane_id}: session
    targets follow the client's viewed window, so Alt+A must pin the
    pane, not the session — a view-switch between cue and send
    otherwise reroutes the prompt to the newly viewed pane.
    """
    try:
        cpid = str(int(client_pid))
    except (TypeError, ValueError):
        return ""
    if sock_hint and sock_hint != "default":
        names: List[Optional[str]] = [sock_hint]
    elif sock_hint == "default":
        names = [None]
    else:
        try:
            names = [None] + [s for s in capture._tmux_socket_names()]
        except Exception:
            names = [None]
    for name in names:
        if name:
            sock_path = capture._find_socket_path(name)
            if not sock_path:
                continue
            cmd = ["tmux", "-S", sock_path, "list-clients",
                   "-F", "#{client_pid} #{session_name}:#{window_index} #{pane_id}"]
        else:
            def_path = capture._default_socket_path()
            if not def_path:
                continue
            cmd = ["tmux", "-S", def_path, "list-clients",
                   "-F", "#{client_pid} #{session_name}:#{window_index} #{pane_id}"]
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL,
                                          text=True, timeout=2.0)
        except Exception:
            continue
        for line in out.strip().splitlines():
            parts = line.strip().split()
            if len(parts) == 3 and parts[0] == cpid and parts[2].startswith("%"):
                return parts[2]
    return ""


def _resolve_client_session(sock_hint: Optional[str],
                            client_pid: int) -> str:
    """Session a tmux client PID is attached to ("" when unknown).

    Matches #{client_pid} via list-clients: exact even for flag-less
    clients (bare `tmux`) that carry no -t hint. A -S hint pins the
    socket; otherwise the default socket is queried first, then every
    managed pix socket (a client PID belongs to exactly one server, so
    the scan cannot mismatch).
    """
    try:
        cpid = str(int(client_pid))
    except (TypeError, ValueError):
        return ""
    if sock_hint and sock_hint != "default":
        names: List[Optional[str]] = [sock_hint]
    elif sock_hint == "default":
        names = [None]
    else:
        try:
            names = [None] + [s for s in capture._tmux_socket_names()]
        except Exception:
            names = [None]
    for name in names:
        if name:
            sock_path = capture._find_socket_path(name)
            if not sock_path:
                continue
            cmd = ["tmux", "-S", sock_path, "list-clients",
                   "-F", "#{client_pid} #{session_name}"]
        else:
            def_path = capture._default_socket_path()
            if not def_path:
                continue
            cmd = ["tmux", "-S", def_path, "list-clients",
                   "-F", "#{client_pid} #{session_name}"]
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL,
                                          text=True, timeout=2.0)
        except Exception:
            continue
        for line in out.strip().splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0] == cpid:
                return parts[1].split(":")[0]
    return ""

def find_tmux_harness_pane(sess_hint: Optional[str] = None,
                           sock_hint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Locate a tmux pane executing a harness binary.

    When sess_hint names a session, ONLY that session may match (a tmux
    window attached to a harness-free session must never cue some other
    session's agent). Otherwise attached sessions win over detached ones.
    Returns {session, socket, pane_id, harness, attached} or None.
    """
    if sock_hint:
        sock_names: List[Optional[str]] = [sock_hint]
    else:
        try:
            sock_names = ["agy"] + [s for s in capture._tmux_socket_names() if s != "agy"] + [None]
        except Exception:
            sock_names = ["agy", None]
    hits: List[Tuple[Dict[str, Any], str]] = []
    for name in sock_names:
        for pane in capture._tmux_list_panes(name):
            harness = capture._pane_harness_deep(pane)
            if harness:
                hits.append((pane, harness))
    if sess_hint:
        for pane, harness in hits:
            if pane["session"] == sess_hint:
                return {"session": pane["session"], "socket": pane["socket"],
                        "pane_id": pane["pane_id"], "harness": harness,
                        "attached": pane["attached"]}
        return None
    for pane, harness in hits:
        if pane.get("attached"):
            return {"session": pane["session"], "socket": pane["socket"],
                    "pane_id": pane["pane_id"], "harness": harness,
                    "attached": True}
    if hits:
        pane, harness = hits[0]
        return {"session": pane["session"], "socket": pane["socket"],
                "pane_id": pane["pane_id"], "harness": harness,
                "attached": pane.get("attached", False)}
    return None
