#!/usr/bin/env python3
"""agent_auto_capture.py — Surface IO + harness-identity primitives.

tmux/kitty/window reads, cursor + ghost-deghosting, tmux send legs,
transcript-excerpt reads, and the harness-identity primitives the
reads depend on (pane/harness resolution over captured surfaces).
Depends on agent_auto_base + agent_auto_verdict only. Re-exported
through the agent_auto facade.
"""

import datetime
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_verdict as verdict


def get_process_children(parent_pid: int) -> List[int]:
    """Return all recursive descendant PIDs for a given process PID."""
    descendants = []
    queue = [parent_pid]
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,ppid"], stderr=subprocess.DEVNULL, text=True, timeout=1.5)
        ppid_map: Dict[int, List[int]] = {}
        for line in out.strip().splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                p, pp = int(parts[0]), int(parts[1])
                ppid_map.setdefault(pp, []).append(p)
        while queue:
            cur = queue.pop(0)
            if cur in ppid_map:
                for c in ppid_map[cur]:
                    descendants.append(c)
                    queue.append(c)
    except Exception:
        pass
    return descendants

def _get_process_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""

CUE_HARNESS_BINARIES = (
    "agy", "pi", "muse", "claude", "codex", "crush", "opencode",
    "grok", "aider", "copilot", "gemini",
)

def _find_socket_path(socket_name: str, allow_default: bool = False) -> Optional[str]:
    """Resolve full socket path for a tmux socket name.

    Returns None for unknown names, and for the main socket
    ("default"/missing) unless allow_default is True. Callers must
    fail closed on None — steering keys or reads must never degrade
    to bare tmux against the socket the user works in. Only explicit
    user-initiated paths (strict cue, mod+a toggle, focused rescue,
    explicit CLI) may pass allow_default=True; background sweeps and
    daemons must leave it False."""
    if not socket_name or socket_name == "default":
        if socket_name == "default" and allow_default:
            return _default_socket_path()
        return None
    if os.path.isabs(socket_name) and os.path.exists(socket_name):
        return socket_name
    cand = os.path.join(base.HOME, ".config", "tmux", "sockets", socket_name)
    if os.path.exists(cand):
        return cand
    host_home = os.environ.get("REAL_HOME")
    if not host_home:
        try:
            import pwd
            host_home = pwd.getpwuid(os.getuid()).pw_dir
        except Exception:
            host_home = None
    if host_home and host_home != base.HOME:
        host_cand = os.path.join(host_home, ".config", "tmux", "sockets", socket_name)
        if os.path.exists(host_cand):
            return host_cand
    return None

def _tmux_session_exists(socket_name: str, session: str,
                         allow_default: bool = False) -> bool:
    """True when a tmux session exists on the named socket (exact match)."""
    if not session:
        return False
    sock_path = _find_socket_path(socket_name, allow_default=allow_default)
    if not sock_path:
        return False
    cmd = ["tmux", "-S", sock_path, "has-session", "-t", f"={session}"]
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, timeout=2)
        return res.returncode == 0
    except Exception:
        return False

def _session_has_harness(socket: str, session: str,
                         pane_id: str = "") -> bool:
    """True when the session's pane runs a known agent harness.

    Background generative legs (idle nudge, readback steering) must
    never type into a bare shell: a live pane with no agent binary
    is a shell the operator owns, not an idle agent. Doubt means
    True — an unlistable pane (probe flop under load) keeps today's
    behavior; only a positively harness-less live pane holds.
    Never raises."""
    try:
        if not session and not pane_id:
            return True
        for pane in _tmux_list_panes(socket):
            if pane_id and (pane_id or "").startswith("%"):
                if pane.get("pane_id") != pane_id:
                    continue
            elif pane.get("session") != session:
                continue
            return bool(_pane_harness_deep(pane))
        return True
    except Exception:
        return True


def _agent_pane_id(socket: str, session: str) -> str:
    """Pane id (%id) of the session's live agent pane ("" when none).

    Multi-pane sessions (an agent pane plus a bare-shell sibling, as
    `agent run` leaves behind) break session-level reads/sends: tmux
    follows the client's viewed window, so the watcher captures the
    shell it looks at and types into it. Prefer the pane running a
    known harness; an active agent pane wins over an inactive one.
    Doubt means "" — callers keep today's session-level behavior —
    and only a positively resolved agent pane pins. Never raises."""
    try:
        if not session:
            return ""
        best, best_active = "", False
        for pane in _tmux_list_panes(socket):
            if pane.get("session") != session:
                continue
            if not _pane_harness_deep(pane):
                continue
            pid = pane.get("pane_id") or ""
            if not pid.startswith("%"):
                continue
            if pane.get("active") and not best_active:
                best, best_active = pid, True
            elif not best:
                best = pid
        return best
    except Exception:
        return ""


def _tmux_target_verified(socket: str, session: str) -> bool:
    """True when a default-socket target still runs a harness (always True
    for managed pix sockets and absolute pix paths). Guards explicitly-cued
    default sessions against going stale — e.g. the user exited the agent
    and the pane is now a bare shell. Never raises; doubt means False."""
    try:
        if not socket or socket == "default":
            is_default = True
        elif os.path.isabs(socket):
            is_default = (socket == _default_socket_path())
        else:
            return True
        if not is_default:
            return True
        if not session:
            return False
        for pane in _tmux_list_panes("default"):
            if pane.get("session") != session:
                continue
            if _pane_harness_deep(pane):
                return True
        return False
    except Exception:
        return False

def send_keys_to_session(session: str, keys: str, socket: str = "agy",
                         allow_default: bool = False,
                         enter: bool = True,
                         pane_id: str = "") -> bool:
    """Send keystrokes to a tmux session via auto or tmux send-keys.

    enter=False types the text only (no submit), so the user can review
    it in the pane before pressing Enter themselves. pane_id pins the
    exact pane (%id): bare session targets follow the client's viewed
    window, so a view-switch between cue and send reroutes the
    prompt — pinned sends address the pane the cue resolved.
    """
    sock_path = _find_socket_path(socket, allow_default=allow_default)
    if not sock_path:
        return False
    if not _tmux_target_verified(socket, session):
        return False
    target = pane_id if (pane_id or "").startswith("%") else session
    # Single submit path (WO-AUTO-002): direct driver call replaces the
    # auto-CLI subprocess hop and the inline tmux duplicate. The driver
    # owns split text/submit, copy-mode cancel, and honest return codes.
    # A key list (arrow-menu navigation) ships non-literally so tmux key
    # names resolve; plain strings stay literal text.
    is_seq = isinstance(keys, (list, tuple))
    try:
        try:
            from auto.drivers.tmux import send_keys as driver_send_keys
        except ImportError:
            cli_src = os.path.join(base.HOME, "pixos", "cli", "src")
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            from auto.drivers.tmux import send_keys as driver_send_keys
        payload = list(keys) if is_seq else keys.rstrip("\n")
        return bool(driver_send_keys(socket, target, payload,
                                     enter=enter, literal=not is_seq))
    except Exception:
        return False

def _tmux_socket_names():
    """Live tmux socket names under the managed sockets dir."""
    names = []
    try:
        with os.scandir(base.TMUX_SOCKETS_DIR) as it:
            for entry in it:
                try:
                    is_sock = stat.S_ISSOCK(
                        entry.stat(follow_symlinks=False).st_mode)
                except OSError:
                    continue
                if is_sock or entry.is_file():
                    names.append(entry.name)
    except Exception:
        pass
    return names

def _tmux_run(sock_path, *args, timeout=10):
    try:
        res = subprocess.run(
            ["tmux", "-S", sock_path, *args],
            capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0:
            return res.stdout
    except Exception:
        pass
    return ""

def _scan_tmux_panes(allow_default: bool = False):
    """One dict per tmux session: socket, session, activity, text, cmds."""
    panes = []
    try:
        targets = [(s, os.path.join(base.TMUX_SOCKETS_DIR, s))
                   for s in _tmux_socket_names()]
    except Exception:
        targets = []
    if allow_default:
        def_path = _default_socket_path()
        if def_path:
            targets.append(("default", def_path))
    for sock, path in targets:
        for line in _tmux_run(path, "list-sessions", "-F",
                              "#{session_name}\t#{session_activity}").splitlines():
            parts = line.split("\t")
            if not parts or not parts[0]:
                continue
            sess = parts[0]
            try:
                activity = int(parts[1]) if len(parts) > 1 else 0
            except ValueError:
                activity = 0
            # NOTE: tmux 3.6 capture-pane rejects bare "=sess" ("can't find
            # pane"); "=sess:" keeps exact-session matching and works.
            text = _tmux_run(path, "capture-pane", "-p", "-t", f"={sess}:", "-S", "-60")
            cmds = _tmux_run(path, "list-panes", "-t", f"={sess}",
                             "-F", "#{pane_current_command}\t#{pane_start_command}")
            cur, _, start = (cmds.splitlines()[0] + "\t").partition("\t") if cmds.strip() else ("", "", "")
            panes.append({
                "socket": sock,
                "session": sess,
                "activity": activity,
                "pane_text": text,
                "current_cmd": cur.strip(),
                "start_cmd": start.strip(),
            })
    return panes

def _capture_window_text(conv: Optional[str], lines: int = 60) -> str:
    """Read a bare window's buffer via unified drivers (kitty RC).

    Returns "" when unavailable (no RC socket, no conv, driver error),
    in which case callers fall back to the blind path.
    """
    if not (conv or "").strip():
        return ""
    lib = base._auto_lib()
    if lib is None:
        return ""
    try:
        return lib.capture_pane_unified(f"agent:{conv}", lines=lines) or ""
    except Exception:
        return ""

def _tmux_session_exists_anywhere(session: str,
                                  allow_default: bool = False) -> bool:
    """True when a tmux session exists on any known socket."""
    if not session:
        return False
    try:
        names = ["agy"] + [s for s in _tmux_socket_names() if s != "agy"]
    except Exception:
        names = ["agy"]
    if allow_default:
        names.append("default")
    for name in names:
        try:
            if _tmux_session_exists(name, session,
                                    allow_default=allow_default):
                return True
        except Exception:
            pass
    return False

_INTERPRETER_ARGV0 = frozenset({"python3", "python", "node", "deno", "bun"})

def _normalize_harness_name(base: str) -> str:
    """Map an argv0 basename to a harness ("" when none).

    Handles real launcher shapes observed live: `muse`, `agy.bin`,
    `muse-bin-1.4.10-R6427.1`. Deliberately tight: `music` or
    `agility` must never resolve.
    """
    if base in CUE_HARNESS_BINARIES:
        return base
    if base.endswith(".bin") and base[:-4] in CUE_HARNESS_BINARIES:
        return base[:-4]
    head, sep, _ = base.partition("-bin-")
    if sep and head in CUE_HARNESS_BINARIES:
        return head
    return ""

def _cmdline_harness(cmdline: str) -> str:
    """Harness EXECUTED by a cmdline ("" when none).

    argv0 match (normalized), or interpreter + harness script as argv[1]
    (live shape: `python3 ~/.local/bin/muse --yolo`). Later
    arguments never match, so `grep muse x` stays a mere mention.
    """
    parts = (cmdline or "").strip().split()
    if not parts:
        return ""
    hit = _normalize_harness_name(os.path.basename(parts[0]))
    if hit:
        return hit
    if (os.path.basename(parts[0]) in _INTERPRETER_ARGV0
            and len(parts) > 1 and not parts[1].startswith("-")):
        return _normalize_harness_name(os.path.basename(parts[1]))
    return ""

def _default_socket_path() -> Optional[str]:
    """Absolute path of the default tmux socket (None when no server)."""
    tmpdir = os.environ.get("TMUX_TMPDIR") or "/tmp"
    try:
        cand = os.path.join(tmpdir, f"tmux-{os.getuid()}", "default")
    except Exception:
        return None
    return cand if os.path.exists(cand) else None

def _tmux_list_panes(sock_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """List panes on a socket NAME (None/"default" = default socket). Never raises."""
    fmt = "#{session_name} #{pane_id} #{pane_pid} #{pane_active} #{session_attached} #{pane_title} #{pane_current_command}"
    if sock_name and sock_name != "default":
        sock_path = _find_socket_path(sock_name)
        if not sock_path:
            return []
        cmd = ["tmux", "-S", sock_path, "list-panes", "-a", "-F", fmt]
    else:
        cmd = ["tmux", "list-panes", "-a", "-F", fmt]
    panes: List[Dict[str, Any]] = []
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=2.0)
    except Exception:
        return []
    for line in out.strip().splitlines():
        parts = line.strip().split(maxsplit=6)
        if len(parts) < 6:
            continue
        sess_name, pane_id, pane_pid, is_active, is_attached, title = parts[:6]
        panes.append({
            "session": sess_name,
            "pane_id": pane_id,
            "pane_pid": int(pane_pid) if pane_pid.isdigit() else None,
            "active": is_active == "1",
            "attached": is_attached == "1",
            "title": title,
            "current_command": parts[6] if len(parts) > 6 else "",
            "socket": sock_name or "default",
        })
    return panes

def _pane_harness_deep(pane: Dict[str, Any]) -> str:
    """Harness binary running in a tmux pane ("" when none).

    Fast path on tmux's own current-command, then a strict argv0 scan of
    the pane PID subtree so agents nested under shells or `pix` wrappers
    (true bash runtimes) still resolve.
    """
    cur = _normalize_harness_name(
        os.path.basename((pane.get("current_command") or "").strip()))
    if cur:
        return cur
    pid = pane.get("pane_pid")
    try:
        pids = [int(pid)] + get_process_children(int(pid))
    except (TypeError, ValueError):
        return ""
    me = os.getpid()
    for c in pids:
        if c == me:
            continue
        harness = _cmdline_harness(_get_process_cmdline(c))
        if harness:
            return harness
    return ""

PROGRESS_NUDGE_MAX_CHARS = 4000

def _capture_tmux_session_text(sock: str, sess: str, lines: int = 60,
                               allow_default: bool = False,
                               pane_id: str = "") -> str:
    """Live tail of one tmux session ("", never raises).

    pane_id pins the exact pane (%id): session targets follow the
    client's viewed window, so a pinned send must read the same pane
    it will write. Empty pane_id keeps the legacy session read.
    """
    try:
        sock_path = _find_socket_path(sock, allow_default=allow_default)
        if not sock_path or not sess:
            return ""
        target = pane_id if (pane_id or "").startswith("%") else f"={sess}:"
        return _tmux_run(sock_path, "capture-pane", "-p", "-t", target,
                         "-S", f"-{int(lines)}") or ""
    except Exception:
        return ""

def _capture_agent_text(sock: str, sess: str, conv: str = "",
                      allow_default: bool = False,
                      kitty_socket: Optional[str] = None,
                      pane_id: str = ""
                      ) -> Tuple[str, bool, str]:
    """Capture an agent's live text, routing by reality.

    Returns (text, is_window, error). tmux-backed sessions use tmux
    capture; bare windows (or tmux-named sessions missing from tmux)
    use kitty RC when a conversation id is available. kitty:{id}
    sessions use kitty RC directly and need no conversation id.
    remote:{host}/{sess} sessions capture over SSH (tmux-backed, so
    is_window is False).
    """
    if base._is_remote_session(sess):
        lib = base._auto_lib()
        if lib is None:
            return "", False, "auto drivers unavailable"
        try:
            text = lib.capture_pane_unified(sess, lines=60) or ""
        except Exception:
            text = ""
        if not text.strip():
            return "", False, "no pane text captured"
        return text, False, ""
    if (sess or "").startswith("kitty:"):
        lib = base._auto_lib()
        if lib is None:
            return "", True, "auto drivers unavailable"
        kw = {"socket_override": kitty_socket} if kitty_socket else {}
        try:
            text = lib.capture_pane_unified(sess, lines=60, **kw) or ""
        except Exception:
            text = ""
        if not text.strip():
            return "", True, "no pane text captured"
        return text, True, ""
    # Capture-first: a live tmux read is ground truth, so try it before
    # the existence probe — under server load has-session can flop
    # while capture succeeds (and vice versa), and either success
    # proves the session. Costs one call in the common case instead
    # of a full socket sweep plus a call.
    if sock != "window":
        try:
            text = _capture_tmux_session_text(
                sock, sess, allow_default=allow_default,
                pane_id=pane_id) or ""
        except Exception:
            text = ""
        if text.strip():
            return text, False, ""
    tmux_backed = False
    if sock != "window":
        try:
            tmux_backed = _tmux_session_exists_anywhere(
                sess, allow_default=allow_default)
        except Exception:
            tmux_backed = False
    is_window = (sock == "window") or not tmux_backed
    if is_window and not (conv or "").strip():
        return "", True, "no text access for bare window (no conversation id)"
    text = (_capture_window_text(conv) if is_window
            else _capture_tmux_session_text(sock, sess,
                                            allow_default=allow_default,
                                            pane_id=pane_id))
    if not (text or "").strip():
        return "", is_window, "no pane text captured"
    return text, is_window, ""

def _fetch_transcript_excerpt(sess: str, conv_id: str = "",
                              max_chars: int = PROGRESS_NUDGE_MAX_CHARS) -> str:
    """Recent conversation history via the `transcript` CLI (best-effort).

    The store keys by harness conversation UUID, so the cue's
    conversation_id is tried first, then the session name. "" on any
    failure — the live pane tail always remains as primary context.
    """
    candidates = []
    for ident in (conv_id, sess):
        ident = (ident or "").strip()
        if ident and ident not in candidates:
            candidates.append(ident)
    if not candidates:
        return ""
    tbin = shutil.which("transcript")
    if not tbin:
        return ""
    for tid in candidates:
        try:
            proc = subprocess.run(
                [tbin, "show", tid, "--json"],
                capture_output=True, text=True, timeout=4)
        except Exception:
            continue
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            continue
        try:
            data = json.loads(proc.stdout)
            msgs = data.get("messages") or []
            text = "\n".join(json.dumps(m)[:600] for m in msgs[-12:])
        except Exception:
            text = proc.stdout
        if text.strip():
            return text[-max_chars:]
    return ""

def _cell_len(text: str) -> int:
    """Terminal cell width (wide CJK 2, zero-width combining 0)."""
    n = 0
    for ch in text or "":
        ea = unicodedata.east_asian_width(ch)
        if ea in ("W", "F"):
            n += 2
        elif unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            pass
        else:
            n += 1
    return n

def _composer_index(lines: List[str]) -> Optional[int]:
    """Bottom-up index of the last meaningful line (None when none).

    Single source of truth stays in the cascade: the wanted text
    comes from last_meaningful_line, this only locates its row.
    """
    try:
        s1 = base._system_one_lib()
        fn = getattr(s1, "last_meaningful_line", None) if s1 else None
        if fn is None:
            return None
        want = fn("\n".join(lines or ""))
        if not want:
            return None
        for i in range(len(lines) - 1, -1, -1):
            if (lines[i] or "").strip() == want:
                return i
    except Exception:
        pass
    return None

_PROMPT_GLYPHS_FALLBACK = ("❯", ">", "$", "#")

def _cursor_at_composer_start(sock: str, sess: str, pane_text: str,
                              kitty_socket: Optional[str] = None,
                              allow_default: bool = False,
                              pane_id: str = "",
                              conv: str = "") -> bool:
    """True when the cursor sits at the composer input start.

    Ghost-hint signature: visible composer text the operator never
    typed leaves the cursor at input column 0. kitty answers in one
    RC call (screen + cursor); tmux correlates a cursor query against
    the capture tail, locally or over SSH for remote sessions.
    Fail-closed False everywhere (query failure, unlocatable
    composer). pane_id pins the cursor query to the cue-time pane:
    a session-level display-message reads the viewed window's
    cursor, corrupting ghost classification after a swap.
    Conv-id bare windows (captured via find_agent_surface, never
    tmux-backed) resolve their RC socket through that same lookup:
    without it the tmux branch below queries a phantom session,
    reads cursor (0,0), and classifies every ghost hint as a real
    draft. Unresolved surfaces stay fail-closed False.
    """
    try:
        s1 = base._system_one_lib()
        glyphs = getattr(s1, "PROMPT_TRAILING_GLYPHS",
                         _PROMPT_GLYPHS_FALLBACK) if s1 else _PROMPT_GLYPHS_FALLBACK
        if (sess or "").startswith("kitty:"):
            lib = base._auto_lib()
            fn = getattr(lib, "kitty_screen_with_cursor", None) if lib else None
            if fn is None:
                return False
            screen, pos = fn(sess.split(":", 1)[1], kitty_socket)
            if not pos or not (screen or "").strip():
                return False
            col, row = pos
            lines = screen.splitlines()
        elif base._is_remote_session(sess or ""):
            lib = base._auto_lib()
            fn = getattr(lib, "remote_cursor_position", None) if lib else None
            if fn is None:
                return False
            host, _, rsess = (sess or "")[len("remote:"):].partition("/")
            pos = fn(host, rsess)
            if not pos:
                return False
            x, y, h = pos
            lines = (pane_text or "").splitlines()
            if h <= 0 or len(lines) < h:
                return False
            lines, col, row = lines[-h:], x, y
        elif sock and sock != "window" and not base._is_remote_session(sess or ""):
            if not _tmux_session_exists_anywhere(sess or "",
                                                 allow_default=allow_default):
                # Conv-id bare window: the tmux query below would hit a
                # phantom session, so route via the kitty surface lookup
                # the capture path used instead.
                if not (conv or "").strip():
                    return False
                lib = base._auto_lib()
                find = getattr(lib, "find_agent_surface", None) if lib else None
                cursor_fn = getattr(lib, "kitty_screen_with_cursor", None) \
                    if lib else None
                if find is None or cursor_fn is None:
                    return False
                try:
                    surf = find(conv.strip())
                except Exception:
                    return False
                if not isinstance(surf, dict):
                    return False
                pin = surf.get("socket") or None
                if not (pin or "").strip():
                    return False
                try:
                    screen, pos = cursor_fn(surf.get("window_id"), pin)
                except Exception:
                    return False
                if not pos or not (screen or "").strip():
                    return False
                col, row = pos
                lines = screen.splitlines()
                idx = _composer_index(lines)
                if idx is None or row != idx:
                    return False
                raw = lines[idx] or ""
                starts = [(raw.find(g), g) for g in glyphs if g in raw]
                if not starts:
                    return False
                at, glyph = min(starts)
                rest = raw[at + len(glyph):]
                input_start = (_cell_len(raw[:at]) + _cell_len(glyph)
                               + (len(rest) - len(rest.lstrip(" "))))
                return col <= input_start
            sock_path = _find_socket_path(sock, allow_default=allow_default)
            if not sock_path or not sess:
                return False
            target = pane_id if (pane_id or "").startswith("%") else f"={sess}:"
            out = _tmux_run(sock_path, "display-message", "-p",
                            "-t", target,
                            "#{cursor_x} #{cursor_y} #{pane_height}")
            try:
                x, y, h = (int(v) for v in out.split())
            except (ValueError, AttributeError):
                return False
            lines = (pane_text or "").splitlines()
            if h <= 0 or len(lines) < h:
                return False
            lines, col, row = lines[-h:], x, y
        else:
            return False
        idx = _composer_index(lines)
        if idx is None or row != idx:
            return False
        raw = lines[idx] or ""
        starts = [(raw.find(g), g) for g in glyphs if g in raw]
        if not starts:
            return False
        at, glyph = min(starts)
        rest = raw[at + len(glyph):]
        input_start = _cell_len(raw[:at]) + _cell_len(glyph) + (len(rest) - len(rest.lstrip(" ")))
        return col <= input_start
    except Exception:
        return False

def _deghost_pane_text(sock: str, sess: str, pane_text: str,
                       kitty_socket: Optional[str] = None,
                       allow_default: bool = False,
                       pane_id: str = "",
                       conv: str = "") -> str:
    """Drop a ghost-hint composer line (operator never typed it).

    When the composer shows text but the cursor never left input
    start, the line is a TUI prefill suggestion, not a draft: replace
    it with the bare glyph so the verdict sees the parked prompt it
    actually is. Anything uncertain (no cursor, real typing, lookup
    failure) returns the pane untouched. Known hole: a real draft
    with the cursor Home'd to column 0 reads as ghost — vanishingly
    rare, and stillness holds the editing case.
    """
    try:
        if not verdict._pane_has_buffered_input(pane_text):
            return pane_text
        if not _cursor_at_composer_start(sock, sess, pane_text,
                                         kitty_socket=kitty_socket,
                                         allow_default=allow_default,
                                         pane_id=pane_id,
                                         conv=conv):
            return pane_text
        s1 = base._system_one_lib()
        glyphs = getattr(s1, "PROMPT_TRAILING_GLYPHS",
                         _PROMPT_GLYPHS_FALLBACK) if s1 else _PROMPT_GLYPHS_FALLBACK
        lines = (pane_text or "").splitlines()
        idx = _composer_index(lines)
        if idx is None:
            return pane_text
        stripped = (lines[idx] or "").strip()
        starts = [(stripped.find(g), g) for g in glyphs if g in stripped]
        if not starts:
            return pane_text
        lines[idx] = min(starts)[1]
        return "\n".join(lines)
    except Exception:
        return pane_text


def _transcript_updated_ago(conv_id: str = "") -> Optional[int]:
    """Seconds since the transcript store updated this conversation.

    None when unknown (unmapped session, missing CLI, parse failure).
    Never raises.
    """
    tid = (conv_id or "").strip()
    if not tid:
        return None
    tbin = shutil.which("transcript")
    if not tbin:
        return None
    try:
        proc = subprocess.run(
            [tbin, "show", tid, "--json"],
            capture_output=True, text=True, timeout=4)
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        updated = (json.loads(proc.stdout).get("session") or {}).get("updated_at", "")
        stamp = datetime.datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=datetime.timezone.utc)
        return max(0, int((now - stamp).total_seconds()))
    except Exception:
        return None

def _transcript_idle_note(conv_id: str = "") -> str:
    """One-line transcript-store recency for verdict context ("" when unknown).

    Corroborating signal only: the store keys by harness conversation
    UUID, so unmapped sessions simply yield no note.
    """
    idle_sec = _transcript_updated_ago(conv_id)
    if idle_sec is None:
        return ""
    if idle_sec < 90:
        return f"[transcript store: updated {idle_sec}s ago]"
    return f"[transcript store: quiet for {idle_sec // 60}m] (stale markers suspect)"
