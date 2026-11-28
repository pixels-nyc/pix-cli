#!/usr/bin/env python3
"""notify_sync.py - Fleet notify-inbox sync (owner-wins notice replicas).

Parallel engine to auto_sync.py for notifications: each node owns its
local notify store; peers keep per-sender replica caches of notice
payloads. Sync proposes (replica store); nothing is ever auto-applied
to the local store. `notify inbox --all-nodes` merges local + replicas.

Sync scope (read-only abroad, never auto-applied locally):
  notice  notification payloads keyed by origin_node/uuid

Storage (all under ~/.config/pixos, REAL_HOME-aware):
  notify_sync_changelog.json  transmitted-delta log, local-origin entries only.
                              Pull NEVER appends (replicas never re-propagate).
  notify_sync_peers.json      per-peer {pull_cursor, pushed_snapshot, replicas}.

Transport: mesh-first (mesh.py peer daemon, /v1/notify/* endpoints) with
non-interactive SSH fallback (stdlib-only remote python, no remote
daemon beyond SSH + pixos CLI).

Stdlib only. No imports from remote/notify at module load (lazy inside
functions) so fleet-skewed peers and unit tests can use this standalone.
"""

import base64
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

NOTIFY_CHANGELOG_REL = ".config/pixos/notify_sync_changelog.json"
NOTIFY_PEERS_REL = ".config/pixos/notify_sync_peers.json"

SYNC_TIMEOUT = 30
NOTICE_SYNC_LIMIT = 200
NOTICE_REPLICA_CAP = 400
CHANGELOG_CAP = 1000

KINDS = ("notice",)
ACTIONS = ("upsert", "delete")


def _home() -> Path:
    real = os.environ.get("REAL_HOME")
    if real:
        return Path(real)
    return Path.home()


def local_device_tag() -> str:
    try:
        return socket.gethostname().split(".")[0] or "local"
    except OSError:
        return "local"


def changelog_path() -> Path:
    return _home() / NOTIFY_CHANGELOG_REL


def peers_path() -> Path:
    return _home() / NOTIFY_PEERS_REL


def load_changelog() -> Dict[str, Any]:
    path = changelog_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("next_id", 1)
            data.setdefault("base_id", 1)
            data.setdefault("entries", [])
            if not isinstance(data["entries"], list):
                data["entries"] = []
            return data
    except (OSError, ValueError):
        pass
    return {"next_id": 1, "base_id": 1, "entries": []}


def save_changelog(data: Dict[str, Any]) -> None:
    path = changelog_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
    if len(entries) > CHANGELOG_CAP:
        entries = entries[-CHANGELOG_CAP:]
        if entries:
            try:
                data["base_id"] = int(entries[0].get("id", 1))
            except (TypeError, ValueError):
                pass
    data["entries"] = entries
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_peers() -> Dict[str, Any]:
    path = peers_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_peers(data: Dict[str, Any]) -> None:
    path = peers_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def peer_record(peers: Dict[str, Any], peer: str) -> Dict[str, Any]:
    rec = peers.get(peer)
    if not isinstance(rec, dict):
        rec = {}
        peers[peer] = rec
    rec.setdefault("pull_cursor", 0)
    rec.setdefault("pushed_snapshot", None)
    rec.setdefault("last_sync_ts", 0)
    replicas = rec.get("replicas")
    if not isinstance(replicas, dict):
        replicas = {}
        rec["replicas"] = replicas
    if not isinstance(replicas.get("notices"), dict):
        replicas["notices"] = {}
    return rec


def _notice_key(origin: str, uuid: str) -> str:
    return f"{origin}/{uuid}"


def read_local_notices(limit: int = NOTICE_SYNC_LIMIT) -> List[Dict[str, Any]]:
    """Recent LOCAL-origin notice dicts for sync. Never raises.

    Only rows whose origin_node is this node (or legacy-unstamped rows
    local to this store) are eligible; replicas are never re-propagated.
    """
    try:
        cli_src = Path(__file__).resolve().parent.parent
        if str(cli_src) not in sys.path:
            sys.path.insert(0, str(cli_src))
        try:
            from notify.storage import NotificationStorage
            from notify.models import default_origin_node
        except ImportError:
            # Inner-dir-first processes (notify CLI/tests): notify.py
            # shadows the notify/ package; import siblings directly.
            notify_dir = str(cli_src / "notify")
            if notify_dir not in sys.path:
                sys.path.insert(0, notify_dir)
            from storage import NotificationStorage
            from models import default_origin_node
        me = default_origin_node()
        store = NotificationStorage()
        rows = store.list_notifications(limit=limit)
        out = []
        for n in rows:
            try:
                node = str(getattr(n, "origin_node", "") or "")
                if node and node != me:
                    continue
                d = n.to_dict()
                d["origin_node"] = node or me
                out.append(d)
            except Exception:
                continue
        return out
    except Exception:
        return []


def local_snapshot(notices_fn=None) -> Dict[str, Any]:
    """Sync-scope snapshot of LOCAL notices only (replicas never included)."""
    try:
        notices = notices_fn() if notices_fn is not None else read_local_notices()
    except Exception:
        notices = []
    if not isinstance(notices, list):
        notices = []
    clean = [n for n in notices if isinstance(n, dict)]
    return {"notices": clean[:NOTICE_SYNC_LIMIT]}


def plan_push_entries(peer: str, snapshot: Dict[str, Any],
                      pushed: Optional[Dict[str, Any]],
                      origin: str) -> List[Dict[str, Any]]:
    """Diff local snapshot vs last pushed snapshot for peer (local only)."""
    entries: List[Dict[str, Any]] = []
    now = int(time.time())
    old = pushed if isinstance(pushed, dict) else {}
    old_list = old.get("notices") or []
    new_list = snapshot.get("notices") or []
    if not isinstance(old_list, list):
        old_list = []
    if not isinstance(new_list, list):
        new_list = []

    def _uuid(n):
        return str((n or {}).get("uuid", "") or "") if isinstance(n, dict) else ""

    old_map = {u: n for n in old_list if (u := _uuid(n))}
    new_map = {u: n for n in new_list if (u := _uuid(n))}
    for u in sorted(set(old_map) | set(new_map)):
        if u not in new_map:
            entries.append({"kind": "notice", "action": "delete",
                            "key": _notice_key(origin, u),
                            "payload": {"uuid": u}, "origin": origin, "ts": now})
        elif old_map.get(u) != new_map[u]:
            entries.append({"kind": "notice", "action": "upsert",
                            "key": _notice_key(origin, u),
                            "payload": dict(new_map[u]), "origin": origin, "ts": now})
    return entries


def apply_entries_to_replicas(replicas: Dict[str, Any],
                              entries: List[Dict[str, Any]]
                              ) -> Dict[str, int]:
    """Apply delta entries to one peer's replica store. Never touches local state."""
    counts = {"inserted": 0, "updated": 0, "deleted": 0, "skipped": 0}
    notices = replicas.get("notices")
    if not isinstance(notices, dict):
        notices = {}
        replicas["notices"] = notices
    for e in entries:
        if not isinstance(e, dict):
            counts["skipped"] += 1
            continue
        kind = e.get("kind")
        action = e.get("action")
        key = str(e.get("key", "") or "")
        payload = e.get("payload") if isinstance(e.get("payload"), dict) else {}
        if kind not in KINDS or action not in ACTIONS or not key:
            counts["skipped"] += 1
            continue
        uuid = str(payload.get("uuid", "") or "")
        if not uuid and "/" in key:
            uuid = key.split("/", 1)[1]
        if not uuid:
            counts["skipped"] += 1
            continue
        rkey = _notice_key(str(e.get("origin", "") or "").strip()[:60] or "peer", uuid)
        if action == "delete":
            if rkey in notices or key in notices:
                notices.pop(rkey, None)
                notices.pop(key, None)
                counts["deleted"] += 1
            else:
                counts["skipped"] += 1
            continue
        row = dict(payload)
        row["uuid"] = uuid
        existed = rkey in notices or key in notices
        notices.pop(key, None)
        notices[rkey] = row
        counts["updated" if existed else "inserted"] += 1
    # Cap: keep newest by timestamp.
    if len(notices) > NOTICE_REPLICA_CAP:
        ordered = sorted(notices.items(),
                         key=lambda kv: float((kv[1] or {}).get("timestamp", 0) or 0))
        for k, _ in ordered[:len(notices) - NOTICE_REPLICA_CAP]:
            notices.pop(k, None)
    return counts


def _ssh_run(host: str, remote_cmd: str, stdin_text: Optional[str] = None,
             timeout: int = SYNC_TIMEOUT, runner=None):
    if runner is not None:
        return runner(host, remote_cmd, stdin_text, timeout)
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", "StrictHostKeyChecking=accept-new", host, remote_cmd]
    proc = subprocess.run(cmd, input=stdin_text, capture_output=True,
                          text=True, timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def b64_py_cmd(script: str) -> str:
    blob = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return (f"python3 -c \"import base64; exec(base64.b64decode('{blob}')"
            ".decode('utf-8'))\"")


def fetch_remote_file(host: str, relpath: str,
                      timeout: int = SYNC_TIMEOUT,
                      runner=None) -> Tuple[bool, str]:
    cmd = ("python3 -c \"import pathlib; p = pathlib.Path.home() / '"
           + relpath + "'; print(p.read_text(encoding='utf-8') if p.exists() else '')\"")
    try:
        rc, out, err = _ssh_run(host, cmd, None, timeout, runner)
    except Exception as e:
        return False, f"ssh failed: {e}"
    if rc != 0:
        return False, (err.strip()[:200] or f"rc={rc}")
    return True, out or ""


_PUSH_APPLY_LINES = [
    "import json,os,pathlib,sys",
    "raw=sys.stdin.read()",
    "try: req=json.loads(raw)",
    "except Exception: print(json.dumps({'ok':False,'error':'bad json'}));sys.exit(0)",
    "sender=str(req.get('sender','') or '')[:60]",
    "entries=req.get('entries') or []",
    "cursor_to=req.get('cursor_to',0)",
    "counts={'inserted':0,'updated':0,'deleted':0,'skipped':0}",
    "def bump(k): counts[k]+=1",
    "p=pathlib.Path.home()/'.config/pixos/notify_sync_peers.json'",
    "try: peers=json.loads(p.read_text(encoding='utf-8')) if p.is_file() else {}",
    "except Exception: peers={}",
    "if not isinstance(peers,dict): peers={}",
    "if not sender or not isinstance(entries,list):",
    " print(json.dumps({'ok':False,'error':'sender+entries required'}));sys.exit(0)",
    "rec=peers.get(sender) if isinstance(peers.get(sender),dict) else {}",
    "rep=rec.get('replicas') if isinstance(rec.get('replicas'),dict) else {}",
    "nud=rep.get('notices') if isinstance(rep.get('notices'),dict) else {}",
    "import time as _t",
    "for e in entries:",
    " if not isinstance(e,dict): bump('skipped');continue",
    " k=e.get('kind');a=e.get('action');key=str(e.get('key','') or '')",
    " pay=e.get('payload') if isinstance(e.get('payload'),dict) else {}",
    " o=str(e.get('origin','') or '')[:60]",
    " u=str(pay.get('uuid','') or '') or (key.split('/',1)[1] if '/' in key else '')",
    " if k!='notice' or a not in ('upsert','delete') or not u:",
    "  bump('skipped');continue",
    " rk=f\"{o or sender}/{u}\"",
    " if a=='delete':",
    "  hit=rk in nud or key in nud",
    "  nud.pop(rk,None);nud.pop(key,None)",
    "  bump('deleted' if hit else 'skipped')",
    " else:",
    "  row=dict(pay);row['uuid']=u",
    "  bump('updated' if (rk in nud or key in nud) else 'inserted')",
    "  nud.pop(key,None);nud[rk]=row",
    "if len(nud)>400:",
    " ord=sorted(nud.items(),key=lambda kv: float((kv[1] or {}).get('timestamp',0) or 0))",
    " for kk,_ in ord[:len(nud)-400]: nud.pop(kk,None)",
    "rep['notices']=nud;rec['replicas']=rep",
    "try: cur=int(rec.get('pull_cursor',0) or 0)",
    "except Exception: cur=0",
    "try: ct=int(cursor_to or 0)",
    "except Exception: ct=0",
    "rec['pull_cursor']=max(cur,ct)",
    "rec['last_sync_ts']=int(_t.time())",
    "peers[sender]=rec",
    "p.parent.mkdir(parents=True,exist_ok=True)",
    "tmp=p.with_suffix('.tmp')",
    "tmp.write_text(json.dumps(peers,indent=2),encoding='utf-8')",
    "os.replace(tmp,p)",
    "print(json.dumps({'ok':True,'counts':counts,'cursor_to':ct}))",
]
_PUSH_APPLY_SCRIPT = "\n".join(_PUSH_APPLY_LINES)


def push_to_peer(peer: str, snapshot: Dict[str, Any], origin: str,
                 dry_run: bool = False, timeout: int = SYNC_TIMEOUT,
                 runner=None) -> Dict[str, Any]:
    peers = load_peers()
    rec = peer_record(peers, peer)
    planned = plan_push_entries(peer, snapshot, rec.get("pushed_snapshot"), origin)
    result: Dict[str, Any] = {
        "entries": len(planned),
        "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
        "transport": "ssh",
    }
    if not planned:
        result["pushed_snapshot"] = False
        return result
    if dry_run:
        result["dry_run_planned"] = [
            {"kind": e["kind"], "action": e["action"], "key": e["key"]}
            for e in planned]
        return result
    changelog = load_changelog()
    next_id = int(changelog.get("next_id", 1) or 1)
    stamped = []
    for e in planned:
        e = dict(e)
        e["id"] = next_id
        next_id += 1
        stamped.append(e)
    payload = json.dumps({"sender": origin, "entries": stamped,
                          "cursor_to": next_id - 1})
    cmd = b64_py_cmd(_PUSH_APPLY_SCRIPT)
    try:
        rc, out, err = _ssh_run(peer, cmd, payload, timeout, runner)
    except Exception as e:
        return {"entries": len(stamped), "error": f"ssh failed: {e}",
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "ssh"}
    if rc != 0:
        return {"entries": len(stamped),
                "error": (err.strip()[:200] or f"rc={rc}"),
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "ssh"}
    try:
        ack = json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"entries": len(stamped), "error": "unparseable push ack",
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "ssh"}
    if not isinstance(ack, dict) or not ack.get("ok"):
        return {"entries": len(stamped), "error": "peer rejected push",
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "ssh"}
    changelog["entries"] = (changelog.get("entries") or []) + stamped
    changelog["next_id"] = next_id
    save_changelog(changelog)
    rec["pushed_snapshot"] = snapshot
    rec["last_sync_ts"] = int(time.time())
    save_peers(peers)
    counts = ack.get("counts") if isinstance(ack.get("counts"), dict) else {}
    result.update({"inserted": int(counts.get("inserted", 0) or 0),
                   "updated": int(counts.get("updated", 0) or 0),
                   "deleted": int(counts.get("deleted", 0) or 0),
                   "skipped": int(counts.get("skipped", 0) or 0),
                   "cursor_to": next_id - 1})
    return result


def pull_from_peer(peer: str, dry_run: bool = False,
                   timeout: int = SYNC_TIMEOUT, runner=None,
                   notices_fn=None) -> Dict[str, Any]:
    peers = load_peers()
    rec = peer_record(peers, peer)
    cursor = int(rec.get("pull_cursor", 0) or 0)
    ok, raw = fetch_remote_file(peer, NOTIFY_CHANGELOG_REL, timeout, runner)
    if not ok or not (raw or "").strip():
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "error": raw if not ok else "empty changelog on peer",
                "transport": "ssh"}
    try:
        remote_log = json.loads(raw)
    except ValueError:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "error": "invalid changelog JSON on peer", "transport": "ssh"}
    if not isinstance(remote_log, dict):
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "error": "changelog is not an object on peer", "transport": "ssh"}
    entries = [e for e in (remote_log.get("entries") or [])
               if isinstance(e, dict)]
    fresh = [e for e in entries
             if isinstance(e.get("id"), int) and e["id"] > cursor]
    fresh.sort(key=lambda e: e["id"])
    if not fresh:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "ssh"}
    replicas = rec["replicas"]
    if dry_run:
        import copy
        trial = copy.deepcopy(replicas)
        counts = apply_entries_to_replicas(trial, fresh)
        return {"entries": len(fresh), "cursor_from": cursor,
                "cursor_to": fresh[-1]["id"], "transport": "ssh", **counts}
    counts = apply_entries_to_replicas(replicas, fresh)
    rec["pull_cursor"] = fresh[-1]["id"]
    rec["last_sync_ts"] = int(time.time())
    save_peers(peers)
    return {"entries": len(fresh), "cursor_from": cursor,
            "cursor_to": fresh[-1]["id"], "transport": "ssh", **counts}


def replica_notices(peer: Optional[str] = None) -> List[Dict[str, Any]]:
    """Flattened replica notices, newest-first. Optional single-peer filter."""
    peers = load_peers()
    out: List[Dict[str, Any]] = []
    names = [peer] if peer else sorted(peers)
    for name in names:
        rec = peers.get(name)
        if not isinstance(rec, dict):
            continue
        rep = rec.get("replicas")
        if not isinstance(rep, dict):
            continue
        notices = rep.get("notices")
        if not isinstance(notices, dict):
            continue
        stale = False
        try:
            age = time.time() - float(rec.get("last_sync_ts", 0) or 0)
            stale = age > 300
        except (TypeError, ValueError):
            stale = True
        for row in notices.values():
            if not isinstance(row, dict):
                continue
            r = dict(row)
            r["_replica_peer"] = name
            r["_replica_stale"] = stale
            out.append(r)
    out.sort(key=lambda r: float(r.get("timestamp", 0) or 0), reverse=True)
    return out
