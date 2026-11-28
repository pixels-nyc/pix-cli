"""Trix trash bin: snapshot killed PID/program trees, restore by relaunch.

Every delete through the trix UI lands here first: a JSON record under
~/.local/share/trix/trash.json holding the process-tree snapshot
(pid/ppid/comm/cmdline/cwd per process), the tmux address (node/socket/
session/window/pane) when applicable, and enough relaunch info to
restore the run best-effort (new PIDs — kernel trees are not resumable).
"""
from __future__ import annotations

import json
import os
import signal
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

TRASH_MAX_ENTRIES = 50
TRASH_TTL_DAYS = 7
TRASH_MAX_PROCS_PER_ENTRY = 200


def trash_path() -> Path:
    root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return root / "trix" / "trash.json"


def entry_epoch(entry: Dict[str, Any]) -> float:
    """Epoch of a trash entry (legacy killed_at string falls back to parse)."""
    ep = entry.get("killed_epoch")
    if isinstance(ep, (int, float)) and ep > 0:
        return float(ep)
    try:
        return time.mktime(time.strptime(entry.get("killed_at", ""), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return time.time()  # unknown age: keep rather than drop


def entry_age(entry: Dict[str, Any]) -> str:
    secs = max(0, time.time() - entry_epoch(entry))
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def load_trash(path: Optional[Path] = None, prune: bool = True) -> List[Dict[str, Any]]:
    """Load entries, dropping ones older than TRASH_TTL_DAYS (written back)."""
    p = path or trash_path()
    try:
        data = json.loads(p.read_text())
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    if prune:
        cutoff = time.time() - TRASH_TTL_DAYS * 86400
        kept = [e for e in data if entry_epoch(e) >= cutoff]
        if len(kept) != len(data):
            save_trash(kept, p)
        return kept
    return data


def save_trash(entries: List[Dict[str, Any]], path: Optional[Path] = None) -> None:
    p = path or trash_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries[-TRASH_MAX_ENTRIES:], indent=1))
    tmp.replace(p)


def read_proc(pid: int, field: str) -> str:
    try:
        raw = Path(f"/proc/{pid}/{field}").read_bytes()
    except Exception:
        return ""
    if field == "cmdline":
        return " ".join(x for x in raw.decode("utf-8", "replace").split("\0") if x)
    if field == "comm":
        return raw.decode("utf-8", "replace").strip()
    return raw.decode("utf-8", "replace")


def proc_snapshot(pid: int) -> Dict[str, Any]:
    snap: Dict[str, Any] = {"pid": pid}
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        snap["ppid"] = int(stat[1])
        snap["threads"] = int(stat[17])  # num_threads: multithreaded
        # harnesses (tokio/async) vs single-proc shims restore differently
    except Exception:
        snap["ppid"] = 0
        snap["threads"] = 0
    snap["comm"] = read_proc(pid, "comm")
    snap["cmdline"] = read_proc(pid, "cmdline")
    try:
        snap["cwd"] = os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        snap["cwd"] = ""
    return snap


def child_pids(ppid: int) -> List[int]:
    kids = []
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                if int(stat[1]) == ppid:
                    kids.append(int(entry.name))
            except Exception:
                continue
    except Exception:
        pass
    return kids


def snapshot_tree(root_pid: int, max_procs: int = TRASH_MAX_PROCS_PER_ENTRY) -> List[Dict[str, Any]]:
    """Depth-first snapshot of root + descendants (root first), capped."""
    out: List[Dict[str, Any]] = []
    seen = set()

    def walk(pid: int, depth: int):
        if pid in seen or depth > 32 or len(out) >= max_procs:
            return
        seen.add(pid)
        snap = proc_snapshot(pid)
        snap["depth"] = depth
        out.append(snap)
        for kid in child_pids(pid):
            walk(kid, depth + 1)

    walk(root_pid, 0)
    return out


def _is_dead(pid: int) -> bool:
    """True when the pid is gone or a zombie (our dead child awaiting wait)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state == "Z"
    except Exception:
        return True


def kill_tree(root_pid: int, sig: int = signal.SIGTERM, escalate_secs: float = 2.0) -> Dict[str, Any]:
    """SIGTERM a tree (children first), SIGKILL survivors after escalate_secs."""
    tree = snapshot_tree(root_pid)
    pids = [p["pid"] for p in tree if p.get("comm")]
    killed, surviving = [], []
    for pid in reversed(pids):  # children before parents
        try:
            os.kill(pid, sig)
            killed.append(pid)
        except ProcessLookupError:
            pass
        except PermissionError:
            surviving.append(pid)
    if escalate_secs > 0:
        deadline = time.time() + escalate_secs
        while time.time() < deadline:
            alive = [pid for pid in killed if not _is_dead(pid)]
            if not alive:
                break
            time.sleep(0.1)
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                surviving.append(pid)
                continue
            if not _is_dead(pid):
                surviving.append(pid)
    return {"killed": killed, "surviving": surviving, "tree": tree}


def prog_of(tree: List[Dict[str, Any]], fallback: str = "") -> str:
    """Program name for grouping: root comm, else argv0 basename, else fallback."""
    for p in tree or []:
        if p.get("depth", 0) == 0:
            comm = (p.get("comm") or "").strip()
            if comm:
                return comm
            cmd = (p.get("cmdline") or "").strip().split()
            if cmd:
                return os.path.basename(cmd[0]) or cmd[0]
    return fallback or "other"


def group_key(entry: Dict[str, Any]) -> str:
    """Grouping key for a trash entry (new `prog` field, backfilled for old)."""
    prog = (entry.get("prog") or "").strip()
    if prog:
        return prog
    return prog_of(entry.get("tree", []) or [], fallback="other")


def trash_entry(kind: str, label: str, tree: List[Dict[str, Any]],
                tmux: Optional[Dict[str, str]] = None,
                restore: Optional[Dict[str, Any]] = None,
                node: str = "local",
                runtime: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "id": f"{int(time.time() * 1000)}",
        "kind": kind,  # tmux_session | tmux_window | tmux_pane | process | remote
        "label": label,
        "node": node,
        "tmux": tmux or {},
        "tree": tree,
        "restore": restore or {},
        # Runtime nesting (pix run meta subset): harness/auth identity the
        # restore path needs to re-inject credentials and reattach the
        # conversation. {} for loose runs (nothing to reattach).
        "runtime": runtime or {},
        "killed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "killed_epoch": time.time(),
        "status": "trashed",
        "prog": prog_of(tree),
    }


RUNTIME_KEEP_KEYS = (
    # Harness + auth nesting: re-inject on restore.
    "bin", "account", "provider", "hat", "conversation",
    # Scope identity: ledger join + conversation_accounts lookup.
    "scope", "cluster_id",
    # Sandbox posture: respawn under the same containment.
    "sandbox_backend", "scope_unit",
)


def runtime_snapshot(run_meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Minimal pix run-meta subset worth persisting in a trash entry.

    Drops volatile fields (attached/created/throttled) and empty values;
    returns {} for loose/untracked runs so restore knows there is
    nothing to reattach.
    """
    if not isinstance(run_meta, dict):
        return {}
    return {k: run_meta[k] for k in RUNTIME_KEEP_KEYS if run_meta.get(k)}


def proc_cgroup_unit(pid: int) -> str:
    """Innermost systemd unit hosting a PID ('' when unknown).

    Same resolution pix uses for scope_unit: leaf of the cgroup path.
    Readable even when /proc/<pid>/environ is not (no ptrace needed).
    """
    try:
        with open(f"/proc/{pid}/cgroup", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split(":")
                if len(parts) != 3:
                    continue
                leaf = parts[2].rstrip("/").rsplit("/", 1)[-1]
                if leaf.endswith((".scope", ".service", ".slice")):
                    return leaf
    except Exception:
        pass
    return ""


def add_trash(entry: Dict[str, Any], path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Append, replacing any older entry for the same kind/label/node (dedup)."""
    entries = load_trash(path)
    key = (entry.get("kind"), entry.get("label"), entry.get("node"))
    entries = [e for e in entries
               if (e.get("kind"), e.get("label"), e.get("node")) != key]
    entries.append(entry)
    save_trash(entries, path)
    return entries


def purge_trash(entry_id: str, path: Optional[Path] = None) -> List[Dict[str, Any]]:
    entries = [e for e in load_trash(path, prune=False) if e.get("id") != entry_id]
    save_trash(entries, path)
    return entries


def purge_all_trash(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    save_trash([], path)
    return []


def mark_restored(entry_id: str, path: Optional[Path] = None) -> List[Dict[str, Any]]:
    entries = load_trash(path, prune=False)
    for e in entries:
        if e.get("id") == entry_id:
            e["status"] = "restored"
            e["restored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_trash(entries, path)
    return entries


def format_tree_lines(tree: List[Dict[str, Any]], max_lines: int = 24) -> List[str]:
    lines = []
    for p in tree[:max_lines]:
        depth = p.get("depth", 0)
        prefix = "  " * depth + ("└─ " if depth else "")
        cmd = p.get("cmdline") or p.get("comm") or "?"
        if len(cmd) > 90:
            cmd = cmd[:87] + "…"
        lines.append(f"{prefix}{p.get('pid')} {cmd}")
    if len(tree) > max_lines:
        lines.append(f"… +{len(tree) - max_lines} more")
    return lines
