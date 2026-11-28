#!/usr/bin/env python3
"""Crash-to-hibernated session ledger & reconciler for trix and TUI harnesses.

Ensures that when a tmux server or session dies unexpectedly (tmux crash,
systemd user-manager restart, OOM, etc.), every live TUI harness session
(agy, muse, claude, pi, opencode, codex, crush, grok, ...) is automatically
promoted into ``~/.local/state/pixos/hibernated_sessions.json`` so it remains
visible, searchable, and one-keystroke resumable in ``trix`` instead of being
lost.

Also provides centralized multi-harness ``build_resume_cmd`` and a CLI
``snapshot-and-reconcile`` entrypoint for background daemons
(``workspace_autosave.sh``, ``agent_lifecycle.sh``) so crash protection works
even when ``trix`` is not open.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

HARNESS_SOCKETS: Tuple[str, ...] = (
    "agy",
    "muse",
    "claude",
    "pi",
    "opencode",
    "codex",
    "crush",
    "grok",
)
HARNESS_SET = frozenset(HARNESS_SOCKETS)
PROTECTED_SESSIONS = frozenset({"main"})
MAX_HIBERNATED_ENTRIES = 200

_IO_LOCK = threading.RLock()


def default_ledger_path() -> str:
    return os.path.expanduser("~/.local/state/pixos/live_sessions_ledger.json")


def default_manifest_path() -> str:
    return os.path.expanduser("~/.local/state/pixos/hibernated_sessions.json")


def default_stopped_path() -> str:
    return os.path.expanduser("~/.local/share/pixos/agent-restore-stopped.json")


def default_log_path() -> str:
    return os.path.expanduser("~/.local/state/pixos/hibernated_agy.log")


def _resolve_bin(name: str) -> str:
    local_bin = os.path.expanduser(f"~/.local/bin/{name}")
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin
    return name


def build_resume_cmd(harness: str, conv_id: str = "", fallback_cmd: str = "") -> str:
    """Build the appropriate CLI resume command for any supported TUI harness."""
    h = (harness or "").strip().lower()
    cid = (conv_id or "").strip()
    fb = (fallback_cmd or "").strip()
    if fb:
        return fb
    if not h:
        h = "agy" if cid else ""
    if not h:
        return ""

    bin_q = shlex.quote(_resolve_bin(h))
    if not cid:
        if h == "pi":
            return f"{bin_q} --continue"
        return bin_q

    cid_q = shlex.quote(cid)
    if h == "agy":
        return f"{bin_q} --conversation={cid_q}"
    if h == "muse":
        return f"{bin_q} --conversation {cid_q}"
    if h == "claude":
        return f"{bin_q} --resume {cid_q}"
    if h == "pi":
        return f"{bin_q} --session {cid_q} --continue"
    if h == "codex":
        return f"{bin_q} resume {cid_q}"
    if h == "crush":
        return f"{bin_q} --session {cid_q}"
    if h == "grok":
        return f"{bin_q} --resume {cid_q}"
    if h == "opencode":
        return f"{bin_q} attach {cid_q}"
    return f"{bin_q} --resume {cid_q}"


def _atomic_write_json(path: str, payload: Any) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _read_json_safe(path: str, default: Any) -> Any:
    try:
        if not os.path.isfile(path):
            return default
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read().strip()
        if not raw:
            return default
        return json.loads(raw)
    except Exception:
        return default


def _detect_harness(sock_name: str, sess: Dict[str, Any], rm: Dict[str, Any]) -> str:
    for cand in (
        sess.get("harness"),
        rm.get("harness"),
        rm.get("bin"),
        rm.get("provider"),
    ):
        c = str(cand or "").strip().lower()
        if c in HARNESS_SET:
            return c
    for p in (sess.get("panes") or []):
        if not isinstance(p, dict):
            continue
        for cand in (p.get("harness"), p.get("command"), p.get("current_command")):
            c = os.path.basename(str(cand or "").strip()).lower()
            if c.endswith(".bin"):
                c = c[:-4]
            if c in HARNESS_SET:
                return c
    s_low = (sock_name or "").strip().lower()
    if s_low in HARNESS_SET:
        return s_low
    sess_name = str(sess.get("name") or "").strip().lower()
    for h in HARNESS_SOCKETS:
        if sess_name.startswith(f"{h}-") or sess_name.startswith(f"worker-{h}-"):
            return h
    return ""


def _extract_conv_from_cmdline(cmd: str) -> str:
    if not cmd:
        return ""
    m = re.search(r"--(?:conversation|resume|session-id|session)=([^\s]+)", cmd)
    if m:
        return m.group(1).strip()
    m = re.search(r"--(?:conversation|resume|session-id|session)\s+([^\s-][^\s]*)", cmd)
    if m:
        return m.group(1).strip()
    m = re.search(r"(?:^|\s)(?:codex\s+resume|opencode\s+attach)\s+([^\s-][^\s]*)", cmd)
    if m:
        return m.group(1).strip()
    return ""


def extract_session_record(
    sock_name: str,
    sess: Dict[str, Any],
    runs_map: Optional[Dict[str, Any]] = None,
    now_wall: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Convert a live trix/tmux session dict into a ledger record, or None if untracked."""
    if not isinstance(sess, dict):
        return None
    if sess.get("_optimistic_resume"):
        return None
    s_name = str(sess.get("name") or "").strip()
    if not s_name or s_name in PROTECTED_SESSIONS:
        return None

    sock = str(sock_name or sess.get("socket") or "default").strip() or "default"
    rm = dict(sess.get("run_meta")) if isinstance(sess.get("run_meta"), dict) else {}
    if isinstance(runs_map, dict) and not rm:
        for key in (f"{sock}:{s_name}", s_name):
            cand = runs_map.get(key)
            if isinstance(cand, dict):
                rm = dict(cand)
                break

    harness = _detect_harness(sock, sess, rm)
    conv_id = str(
        sess.get("conversation_id")
        or rm.get("conversation")
        or rm.get("conversation_id")
        or ""
    ).strip()

    # Only track harness sockets or sessions with an identifiable harness / conversation.
    if not harness and not conv_id and sock not in HARNESS_SET:
        return None
    if not harness:
        harness = sock if sock in HARNESS_SET else "agy"

    panes = sess.get("panes") or []
    first_pane = panes[0] if panes and isinstance(panes[0], dict) else {}
    cwd = str(
        sess.get("cwd")
        or rm.get("cwd")
        or first_pane.get("path")
        or first_pane.get("cwd")
        or "~"
    ).strip() or "~"

    git_branch = str(sess.get("git_branch") or rm.get("branch") or "").strip()
    model = str(sess.get("model") or rm.get("model") or "").strip()
    hat = str(sess.get("hat") or rm.get("hat") or first_pane.get("hat") or "").strip()
    auth_account = str(sess.get("auth_account") or rm.get("account") or "").strip()
    prompt_summary = str(sess.get("prompt_summary") or rm.get("prompt_summary") or "").strip()
    tail = sess.get("last_pane_tail")
    pane_tail = [str(x).rstrip()[:160] for x in tail if str(x).strip()][-12:] if isinstance(tail, list) else []

    ts_now = int(now_wall if now_wall is not None else time.time())
    activity = int(sess.get("activity") or ts_now)
    created = int(sess.get("created") or 0)
    win_count = len(sess.get("windows") or []) or int(sess.get("windows_count") or 1)
    pane_count = len(panes) or 1

    resume_cmd = build_resume_cmd(harness, conv_id, str(sess.get("resume_cmd") or ""))

    rec: Dict[str, Any] = {
        "session": s_name,
        "socket": sock,
        "harness": harness,
        "conversation_id": conv_id,
        "cwd": cwd,
        "resume_cmd": resume_cmd,
        "git_branch": git_branch,
        "model": model,
        "hat": hat,
        "auth_account": auth_account,
        "prompt_summary": prompt_summary,
        "last_pane_tail": pane_tail,
        "window_count": win_count,
        "pane_count": pane_count,
        "created": created,
        "activity": activity,
        "last_seen_at": ts_now,
        "run_meta": rm,
    }
    return rec


def _merge_record(prev: Optional[Dict[str, Any]], cur: Dict[str, Any]) -> Dict[str, Any]:
    """Keep rich fields from previous ledger snapshot when the newer poll lacks them."""
    if not isinstance(prev, dict):
        return cur
    merged = dict(cur)
    for k in (
        "conversation_id",
        "git_branch",
        "model",
        "hat",
        "auth_account",
        "prompt_summary",
    ):
        if not merged.get(k) and prev.get(k):
            merged[k] = prev[k]
    if (not merged.get("cwd") or merged.get("cwd") == "~") and prev.get("cwd") and prev.get("cwd") != "~":
        merged["cwd"] = prev["cwd"]
    if not merged.get("last_pane_tail") and prev.get("last_pane_tail"):
        merged["last_pane_tail"] = list(prev["last_pane_tail"])
    if isinstance(prev.get("run_meta"), dict):
        rm = dict(prev["run_meta"])
        if isinstance(merged.get("run_meta"), dict):
            rm.update({k: v for k, v in merged["run_meta"].items() if v not in (None, "")})
        merged["run_meta"] = rm
    if not merged.get("resume_cmd") or (
        merged.get("conversation_id") and merged["conversation_id"] not in str(merged.get("resume_cmd") or "")
    ):
        merged["resume_cmd"] = build_resume_cmd(
            str(merged.get("harness") or ""),
            str(merged.get("conversation_id") or ""),
        )
    return merged


def _load_stopped_set(stopped_path: str) -> Set[str]:
    data = _read_json_safe(stopped_path, {})
    stopped = data.get("stopped") if isinstance(data, dict) else None
    if not isinstance(stopped, dict):
        return set()
    return {str(k).strip() for k in stopped.keys() if str(k).strip()}


def _dedup_manifest(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    deduped: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for d in reversed(entries):
        if not isinstance(d, dict):
            continue
        sock_k = str(d.get("socket") or d.get("harness") or "agy").strip()
        sess_k = str(d.get("session") or "").strip()
        cid_k = str(d.get("conversation_id") or d.get("id") or "").strip()
        if not sess_k and not cid_k:
            continue
        key = (sock_k, cid_k) if cid_k else (sock_k, sess_k)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(d)
    deduped.reverse()
    return deduped[-MAX_HIBERNATED_ENTRIES:]


def forget_live_session(
    socket_name: str,
    session_name: str,
    ledger_path: Optional[str] = None,
) -> bool:
    """Remove an intentionally killed/reaped/hibernated session from the live ledger."""
    sock = str(socket_name or "").strip()
    sess = str(session_name or "").strip()
    if not sock or not sess:
        return False
    lpath = ledger_path or default_ledger_path()
    key = f"{sock}::{sess}"
    with _IO_LOCK:
        data = _read_json_safe(lpath, {})
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if not isinstance(sessions, dict) or key not in sessions:
            return False
        sessions.pop(key, None)
        data["sessions"] = sessions
        data["updated_at"] = int(time.time())
        try:
            _atomic_write_json(lpath, data)
        except Exception:
            return False
        return True


def reconcile_live_sessions(
    live_sockets: Dict[str, List[Dict[str, Any]]],
    runs_map: Optional[Dict[str, Any]] = None,
    ledger_path: Optional[str] = None,
    manifest_path: Optional[str] = None,
    stopped_path: Optional[str] = None,
    log_path: Optional[str] = None,
    partial_sockets: Optional[Iterable[str]] = None,
    stale_sockets: Optional[Iterable[str]] = None,
    now_wall: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Diff live tmux sessions against the ledger; promote vanished ones to hibernated.

    Returns the list of newly promoted hibernated entries.
    """
    lpath = ledger_path or default_ledger_path()
    mpath = manifest_path or default_manifest_path()
    spath = stopped_path or default_stopped_path()
    lgpath = log_path or default_log_path()

    ts_now = int(now_wall if now_wall is not None else time.time())
    iso_now = datetime.fromtimestamp(ts_now).astimezone().isoformat(timespec="seconds")
    stale_set = {str(s) for s in (stale_sockets or ())}
    partial_set = {str(s) for s in partial_sockets} if partial_sockets is not None else None

    with _IO_LOCK:
        ledger_raw = _read_json_safe(lpath, {})
        prev_sessions: Dict[str, Dict[str, Any]] = (
            dict(ledger_raw.get("sessions"))
            if isinstance(ledger_raw, dict) and isinstance(ledger_raw.get("sessions"), dict)
            else {}
        )

        # Build current live map for all probed non-stale sockets
        cur_live_keys: Set[str] = set()
        new_sessions: Dict[str, Dict[str, Any]] = {}
        socket_live_non_main: Dict[str, int] = {}

        for sock_name, sess_list in (live_sockets or {}).items():
            sock = str(sock_name or "default").strip() or "default"
            if sock in stale_set:
                continue
            non_main = 0
            for s in (sess_list or []):
                if not isinstance(s, dict):
                    continue
                sn = str(s.get("name") or "").strip()
                if sn and sn not in PROTECTED_SESSIONS:
                    non_main += 1
                rec = extract_session_record(sock, s, runs_map=runs_map, now_wall=ts_now)
                if rec is None:
                    continue
                k = f"{sock}::{rec['session']}"
                cur_live_keys.add(k)
                new_sessions[k] = _merge_record(prev_sessions.get(k), rec)
            socket_live_non_main[sock] = non_main

        # Preserve ledger entries for sockets that were NOT probed (partial refresh or stale timeout)
        for k, prev_rec in prev_sessions.items():
            if not isinstance(prev_rec, dict):
                continue
            prev_sock = str(prev_rec.get("socket") or "").strip()
            if prev_sock in stale_set or (partial_set is not None and prev_sock not in partial_set):
                if k not in new_sessions:
                    new_sessions[k] = prev_rec

        # Detect vanished sessions on probed, non-stale sockets
        stopped_keys = _load_stopped_set(spath)
        manifest_existing = _read_json_safe(mpath, [])
        if not isinstance(manifest_existing, list):
            manifest_existing = []

        existing_hib_keys: Set[Tuple[str, str]] = set()
        for entry in manifest_existing:
            if not isinstance(entry, dict):
                continue
            esock = str(entry.get("socket") or entry.get("harness") or "").strip()
            esess = str(entry.get("session") or "").strip()
            ecid = str(entry.get("conversation_id") or entry.get("id") or "").strip()
            if esess:
                existing_hib_keys.add((esock, esess))
            if ecid:
                existing_hib_keys.add((esock, ecid))

        promoted: List[Dict[str, Any]] = []
        for k, prev_rec in prev_sessions.items():
            if not isinstance(prev_rec, dict):
                continue
            prev_sock = str(prev_rec.get("socket") or "").strip()
            prev_sess = str(prev_rec.get("session") or "").strip()
            if not prev_sock or not prev_sess or prev_sess in PROTECTED_SESSIONS:
                continue
            if prev_sock in stale_set:
                continue
            if partial_set is not None and prev_sock not in partial_set:
                continue
            if k in cur_live_keys:
                continue

            cid = str(prev_rec.get("conversation_id") or "").strip()
            # Skip intentionally reaped/stopped sessions
            if prev_sess in stopped_keys or (cid and cid in stopped_keys):
                continue
            # Skip if already present in hibernated_sessions.json (e.g. manual Ctrl+Z or idle hibernate)
            if (prev_sock, prev_sess) in existing_hib_keys or (cid and (prev_sock, cid) in existing_hib_keys):
                continue

            harness = str(prev_rec.get("harness") or prev_sock).strip() or prev_sock
            reason = "tmux-server-crash" if socket_live_non_main.get(prev_sock, 0) == 0 else "tmux-crash"
            last_act = int(prev_rec.get("activity") or prev_rec.get("last_seen_at") or ts_now)
            idle_s = max(0, ts_now - last_act)
            resume_cmd = build_resume_cmd(harness, cid, str(prev_rec.get("resume_cmd") or ""))

            hib_entry: Dict[str, Any] = {
                "session": prev_sess,
                "conversation_id": cid,
                "cwd": str(prev_rec.get("cwd") or "~"),
                "hibernated_at": iso_now,
                "idle_s": idle_s,
                "harness": harness,
                "socket": prev_sock,
                "resume_cmd": resume_cmd,
                "reason": reason,
                "window_count": int(prev_rec.get("window_count") or 1),
                "pane_count": int(prev_rec.get("pane_count") or 1),
            }
            for opt_k in ("git_branch", "model", "hat", "auth_account", "prompt_summary"):
                if prev_rec.get(opt_k):
                    hib_entry[opt_k] = prev_rec[opt_k]
            if prev_rec.get("last_pane_tail"):
                hib_entry["last_pane_tail"] = list(prev_rec["last_pane_tail"])[-12:]
            if isinstance(prev_rec.get("run_meta"), dict) and prev_rec["run_meta"]:
                hib_entry["run_meta"] = dict(prev_rec["run_meta"])

            promoted.append(hib_entry)
            existing_hib_keys.add((prev_sock, prev_sess))
            if cid:
                existing_hib_keys.add((prev_sock, cid))

        if promoted:
            combined = _dedup_manifest(manifest_existing + promoted)
            try:
                _atomic_write_json(mpath, combined)
            except Exception:
                pass
            try:
                os.makedirs(os.path.dirname(lgpath), exist_ok=True)
                with open(lgpath, "a", encoding="utf-8") as lf:
                    for e in promoted:
                        lf.write(
                            f"{iso_now} hibernated ({e['reason']}) harness={e['harness']} "
                            f"session={e['session']} conv={e['conversation_id'] or 'unknown'} "
                            f"idle_s={e['idle_s']}\n"
                        )
            except Exception:
                pass

        # Persist updated ledger only if changed or first write
        if new_sessions != prev_sessions or not os.path.isfile(lpath):
            try:
                _atomic_write_json(
                    lpath,
                    {
                        "version": 1,
                        "updated_at": ts_now,
                        "sessions": new_sessions,
                    },
                )
            except Exception:
                pass

        return promoted


def _tmux_base_cmd(sock_name: str) -> List[str]:
    tmux_bin = _resolve_bin("tmux.bin")
    if tmux_bin == "tmux.bin":
        tmux_bin = "tmux"
    sock_path = os.path.expanduser(f"~/.config/tmux/sockets/{sock_name}")
    if sock_name == "default":
        return [tmux_bin, "-L", "default"]
    if os.path.exists(sock_path):
        return [tmux_bin, "-S", sock_path]
    return [tmux_bin, "-L", sock_name]


def _probe_socket_cli(sock_name: str) -> Tuple[List[Dict[str, Any]], bool]:
    """Probe a single local tmux socket via CLI for standalone snapshot-and-reconcile."""
    base = _tmux_base_cmd(sock_name)

    try:
        res = subprocess.run(
            base + ["list-sessions", "-F", "#{session_name}|#{session_windows}|#{session_created}|#{session_activity}|#{session_path}"],
            capture_output=True,
            text=True,
            timeout=4.0,
        )
    except subprocess.TimeoutExpired:
        return [], True
    except Exception:
        return [], False

    if res.returncode != 0 or not res.stdout.strip():
        return [], False

    # Grab pane info in one call
    pane_map: Dict[str, List[Dict[str, Any]]] = {}
    try:
        pres = subprocess.run(
            base + ["list-panes", "-a", "-F", "#{session_name}|#{pane_pid}|#{pane_current_command}|#{pane_current_path}|#{@agent_role}"],
            capture_output=True,
            text=True,
            timeout=4.0,
        )
        if pres.returncode == 0:
            for ln in pres.stdout.splitlines():
                parts = ln.split("|")
                if len(parts) >= 4:
                    pane_map.setdefault(parts[0], []).append({
                        "pane_pid": int(parts[1]) if parts[1].isdigit() else 0,
                        "command": parts[2].strip(),
                        "path": parts[3].strip(),
                        "hat": parts[4].strip() if len(parts) > 4 else "",
                    })
    except Exception:
        pass

    # Build lightweight /proc map once for conversation_id detection
    proc_children: Dict[int, List[Tuple[int, str]]] = {}
    try:
        ps = subprocess.run(["ps", "-eo", "ppid=,pid=,args="], capture_output=True, text=True, timeout=3.0)
        if ps.returncode == 0:
            for ln in ps.stdout.splitlines():
                m = re.match(r"^\s*(\d+)\s+(\d+)\s+(.*)$", ln)
                if m:
                    proc_children.setdefault(int(m.group(1)), []).append((int(m.group(2)), m.group(3)))
    except Exception:
        pass

    def _find_conv(root_pid: int) -> str:
        if root_pid <= 0:
            return ""
        stack = [root_pid]
        seen: Set[int] = set()
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            for cpid, cmd in proc_children.get(p, ()):
                cid = _extract_conv_from_cmdline(cmd)
                if cid:
                    return cid
                stack.append(cpid)
        return ""

    sessions: List[Dict[str, Any]] = []
    for ln in res.stdout.splitlines():
        parts = ln.split("|")
        if len(parts) < 4:
            continue
        sn = parts[0].strip()
        if not sn or sn in PROTECTED_SESSIONS:
            continue
        panes = pane_map.get(sn, [])
        conv_id = ""
        for p in panes:
            conv_id = _find_conv(int(p.get("pane_pid") or 0))
            if conv_id:
                break
        cwd = parts[4].strip() if len(parts) > 4 and parts[4].strip() else (panes[0]["path"] if panes else "~")
        tail: List[str] = []
        try:
            cap = subprocess.run(
                base + ["capture-pane", "-t", sn, "-p", "-S", "-30"],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if cap.returncode == 0:
                tail = [x.rstrip()[:160] for x in cap.stdout.splitlines() if x.strip()][-12:]
        except Exception:
            pass
        sessions.append({
            "name": sn,
            "socket": sock_name,
            "windows_count": int(parts[1]) if parts[1].isdigit() else 1,
            "created": int(parts[2]) if parts[2].isdigit() else 0,
            "activity": int(parts[3]) if parts[3].isdigit() else 0,
            "cwd": cwd,
            "conversation_id": conv_id,
            "panes": panes,
            "last_pane_tail": tail,
        })
    return sessions, False


def snapshot_and_reconcile_cli(sockets: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Standalone snapshot + crash reconciliation across local tmux sockets."""
    sock_list: List[str] = list(sockets) if sockets else list(HARNESS_SOCKETS) + ["default"]
    sock_dir = os.path.expanduser("~/.config/tmux/sockets")
    if not sockets and os.path.isdir(sock_dir):
        for name in sorted(os.listdir(sock_dir)):
            if name not in sock_list:
                sock_list.append(name)
    live_map: Dict[str, List[Dict[str, Any]]] = {}
    stale: Set[str] = set()
    for sock in sock_list:
        sess_list, is_stale = _probe_socket_cli(sock)
        if is_stale:
            stale.add(sock)
        else:
            live_map[sock] = sess_list
    return reconcile_live_sessions(
        live_map,
        partial_sockets=sock_list if sockets else None,
        stale_sockets=stale,
    )


def restore_crashed_sessions(
    manifest_path: Optional[str] = None,
    socket_filter: Optional[str] = None,
    dry_run: bool = False,
    runner: Any = None,
) -> List[Dict[str, Any]]:
    """Bulk-restore hibernated sessions whose reason starts with ``tmux-`` (crash-promoted).

    Leaves manual/idle hibernated sessions untouched. Removes successfully woken entries
    from ``hibernated_sessions.json``.
    """
    mpath = manifest_path or default_manifest_path()
    run_fn = runner or subprocess.run
    results: List[Dict[str, Any]] = []

    with _IO_LOCK:
        entries = _read_json_safe(mpath, [])
        if not isinstance(entries, list):
            return []

        remaining: List[Dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            reason = str(entry.get("reason") or "").strip().lower()
            sock = str(entry.get("socket") or entry.get("harness") or "agy").strip() or "agy"
            if not reason.startswith("tmux-"):
                remaining.append(entry)
                continue
            if socket_filter and sock != socket_filter:
                remaining.append(entry)
                continue

            harness = str(entry.get("harness") or sock).strip() or sock
            conv_id = str(entry.get("conversation_id") or entry.get("id") or "").strip()
            sess_name = str(entry.get("session") or entry.get("name") or "").strip() or (
                f"{sock}-restore-{conv_id[:8]}" if conv_id else f"{sock}-restore"
            )
            launch_cmd = str(entry.get("resume_cmd") or "").strip() or build_resume_cmd(harness, conv_id)
            raw_cwd = str(entry.get("cwd") or "~").strip() or "~"
            cwd = os.path.expanduser(raw_cwd)
            if not os.path.isdir(cwd):
                cwd = os.path.expanduser("~")
            tmux_cmd = _tmux_base_cmd(sock) + ["new-session", "-d", "-s", sess_name, "-c", cwd, launch_cmd]

            if dry_run:
                results.append({
                    "socket": sock,
                    "session": sess_name,
                    "harness": harness,
                    "ok": True,
                    "dry_run": True,
                    "cmd": tmux_cmd,
                    "error": "",
                })
                remaining.append(entry)
                continue

            try:
                res = run_fn(tmux_cmd, capture_output=True, text=True, timeout=6.0)
                ok = getattr(res, "returncode", 1) == 0
                err = "" if ok else (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "tmux failed").strip()
            except Exception as e:
                ok = False
                err = str(e)

            results.append({
                "socket": sock,
                "session": sess_name,
                "harness": harness,
                "ok": ok,
                "dry_run": False,
                "cmd": tmux_cmd,
                "error": err,
            })
            if not ok:
                remaining.append(entry)

        if not dry_run and len(remaining) != len(entries):
            try:
                _atomic_write_json(mpath, remaining)
            except Exception:
                pass
    return results


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "snapshot-and-reconcile"
    if cmd == "snapshot-and-reconcile":
        socks = args[1:] or None
        promoted = snapshot_and_reconcile_cli(socks)
        if promoted:
            print(f"Promoted {len(promoted)} crashed session(s) to hibernated_sessions.json")
        return 0
    if cmd == "forget" and len(args) >= 3:
        forget_live_session(args[1], args[2])
        return 0
    if cmd == "restore-crashed":
        sock_filter = None
        dry_run = False
        i = 1
        while i < len(args):
            if args[i] in ("--socket", "-s") and i + 1 < len(args):
                sock_filter = args[i + 1]
                i += 2
            elif args[i] == "--dry-run":
                dry_run = True
                i += 1
            else:
                i += 1
        results = restore_crashed_sessions(socket_filter=sock_filter, dry_run=dry_run)
        if not results:
            print("No crash-hibernated sessions found.")
            return 0
        ok_cnt = sum(1 for r in results if r["ok"])
        prefix = "[DRY RUN] " if dry_run else ""
        for r in results:
            status = "OK" if r["ok"] else f"FAIL ({r['error']})"
            print(f"{prefix}{r['socket']}/{r['session']} ({r['harness']}): {status}")
        print(f"{prefix}Restored {ok_cnt}/{len(results)} crashed session(s).")
        return 0 if ok_cnt == len(results) else 1
    print(
        "Usage: trix_hibernate_crash.py [snapshot-and-reconcile [socket...]|"
        "restore-crashed [--socket <name>] [--dry-run]|forget <socket> <session>]",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
