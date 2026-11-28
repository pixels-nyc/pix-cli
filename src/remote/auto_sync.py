#!/usr/bin/env python3
"""auto_sync.py - WO-AUTO-009 Auto-State Fleet Sync (owner-wins toggles/nudges/gates).

Replicates auto state across fleet nodes with the same safety as
`remote agents-sync`: owner-wins, no cascades, dry-run first. Sync
proposes (replica store), the local mod+a gate disposes (planning/31).

Sync scope (all read-only abroad, never auto-applied locally):
  toggle  enabled (mod+a) per node + last_action
  nudge   pending_nudges (armed Alt+A: session/socket/conv/harness)
  gate    approval-gate records (pending/approved/denied) for visibility

Precedence (explicit local > synced, always):
  1. Explicit local toggle (`agent auto on/off`) - never overwritten by sync.
  2. Synced replica toggle - visibility only (`auto-sync status`).
  3. Default OFF when no state exists (fail closed).

Storage (all under ~/.config/pixos, REAL_HOME-aware):
  auto_sync_changelog.json  transmitted-delta log, local-origin entries only.
                            Pull NEVER appends (replicas never re-propagate).
  auto_sync_peers.json      per-peer {pull_cursor, pushed_snapshot, replicas}.

Transport: mesh-first (WO-AUTO-011 `mesh.py` peer daemon over HTTPS on
the tailnet) with non-interactive SSH fallback (stdlib-only remote
python, no remote daemon beyond SSH + pixos CLI). Peers predating
WO-AUTO-009 sync via snapshot fallback (no changelog file required on
the far side).

Milestone 31 (WO-AUTO-012) adds fleet peer discovery (`discover`) and a
health-check + sync loop (`watch`) over this engine. Discovery probes
reachability + auto-sync capability per peer in one SSH round trip;
`watch --once` runs a single tick (discover, then pull+push every healthy
peer with per-host failure isolation).

Stdlib only. No imports from remote/agent/notify at module load (lazy inside
functions) so fleet-skewed peers and unit tests can use this standalone.
"""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CHANGELOG_REL = ".config/pixos/auto_sync_changelog.json"
PEERS_REL = ".config/pixos/auto_sync_peers.json"
AUTO_STATE_REL = ".config/pixos/agent_auto_state.json"
AUTO_STATE_FALLBACK_REL = ".local/share/system-menus/agent_auto_state.json"
NOTIFY_DB_REL = ".local/share/pixos/notify/notifications.db"

SYNC_TIMEOUT = 30
HEALTH_TIMEOUT = 10
DISCOVER_PING_TIMEOUT = 2.0
DISCOVER_WORKERS = 12
WATCH_DEFAULT_INTERVAL = 30.0
GATE_SYNC_LIMIT = 20
CHANGELOG_CAP = 1000
FALLBACK_HOSTS = tuple(h for h in os.environ.get("PIX_FLEET_HOSTS", "").split(",") if h.strip()) or ("<node1>", "<node2>")

KINDS = ("toggle", "nudge", "gate")
ACTIONS = ("upsert", "delete")


def _home() -> Path:
    real = os.environ.get("REAL_HOME")
    if real:
        return Path(real)
    return Path(os.environ.get("HOME") or Path.home())


def changelog_path() -> Path:
    override = os.environ.get("PIXOS_AUTO_SYNC_CHANGELOG")
    if override:
        return Path(override)
    return _home() / CHANGELOG_REL


def peers_path() -> Path:
    override = os.environ.get("PIXOS_AUTO_SYNC_PEERS")
    if override:
        return Path(override)
    return _home() / PEERS_REL


def local_device_tag() -> str:
    try:
        return socket.gethostname().split(".")[0] or "local"
    except OSError:
        return "local"


def is_self_host(target: str) -> bool:
    if not target:
        return False
    clean = target.split("@")[-1].strip().lower()
    names = {"localhost", "127.0.0.1"}
    try:
        full = socket.gethostname() or ""
    except OSError:
        full = ""
    if full:
        names.add(full.lower())
        names.add(full.split(".")[0].lower())
    return clean in names


_REMOTE_MOD = None


def _remote_mod():
    """The real remote.py module, loaded by file path (cached).

    Plain `from remote import remote` breaks when remote.py itself runs as
    __main__: its own directory sits first on sys.path, so `import remote`
    resolves to the running file as a top-level module and the submodule
    lookup fails. Path loading is immune to sys.path order; it raises only
    when remote.py is genuinely absent (standalone copies).
    """
    global _REMOTE_MOD
    if _REMOTE_MOD is not None:
        return _REMOTE_MOD
    import importlib.util
    path = Path(__file__).resolve().parent / "remote.py"
    spec = importlib.util.spec_from_file_location("pixos_remote_mod",
                                                  str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load remote.py from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pixos_remote_mod"] = mod
    spec.loader.exec_module(mod)
    _REMOTE_MOD = mod
    return mod


def resolve_host_best_effort(raw: str) -> str:
    """remote.resolve_host when loadable, else the raw name."""
    try:
        return _remote_mod().resolve_host(raw)
    except Exception:
        return raw


def discover_hosts_best_effort() -> List[Dict[str, Any]]:
    """remote.discover_hosts when loadable, else the fleet fallback list."""
    try:
        hosts = _remote_mod().discover_hosts(refresh_cache=False)
        if isinstance(hosts, list) and hosts:
            return hosts
    except Exception:
        pass
    return [{"hostname": h, "source": "fallback"} for h in FALLBACK_HOSTS]


def ping_best_effort(host: str, timeout: float = HEALTH_TIMEOUT
                     ) -> Tuple[bool, Optional[float]]:
    """remote.ping_host when loadable, else a minimal SSH echo probe."""
    try:
        return _remote_mod().ping_host(host, timeout=timeout)
    except Exception:
        pass
    t0 = time.time()
    try:
        proc = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes",
             "-o", f"ConnectTimeout={int(max(1, timeout))}",
             "-o", "StrictHostKeyChecking=accept-new",
             "-q", host, "echo ping"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout + 5.0)
        dt = round((time.time() - t0) * 1000.0, 1)
        if proc.returncode == 0:
            return True, dt
        return False, None
    except Exception:
        return False, None


def sync_ssh_args(host: str) -> List[str]:
    return ["ssh", "-T",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            host]


def b64_py_cmd(script: str) -> str:
    """Wrap a multi-line python script for safe SSH transport.

    Remote sh does not interpret backslash escapes inside double quotes,
    so json/newline quoting arrives literally and breaks `python3 -c`.
    Base64 is shell-safe (no quotes, no newlines, no backslashes); the
    remote side only needs stdlib python3 (no `base64` binary).
    """
    import base64
    blob = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return ("python3 -c \"import base64;"
            f"exec(base64.b64decode('{blob}').decode('utf-8'))\"")


def _ssh_run(host: str, remote_cmd: str, stdin_text: Optional[str] = None,
             timeout: int = SYNC_TIMEOUT,
             runner=None) -> Tuple[int, str, str]:
    if runner is not None:
        return runner(host, remote_cmd, stdin_text, timeout)
    cmd = sync_ssh_args(host) + [remote_cmd]
    # No window-title announce here: sync probes are background plumbing
    # (stdin/stdout piped), and a marker would stick on the trix window
    # title with no live session behind it, misrouting it to Remote.
    proc = subprocess.run(cmd, input=stdin_text, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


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
    replicas = rec.get("replicas")
    if not isinstance(replicas, dict):
        replicas = {}
        rec["replicas"] = replicas
    replicas.setdefault("toggle", None)
    replicas.setdefault("nudges", {})
    replicas.setdefault("gates", [])
    return rec


def read_local_auto_state() -> Dict[str, Any]:
    """Local agent_auto state (enabled + pending_nudges). Never raises."""
    try:
        agent_dir = Path(__file__).resolve().parent.parent / "agent"
        if str(agent_dir) not in sys.path:
            sys.path.insert(0, str(agent_dir))
        import agent_auto
        st = agent_auto.get_auto_state()
        if isinstance(st, dict):
            return st
    except Exception:
        pass
    home = _home()
    for rel in (AUTO_STATE_REL, AUTO_STATE_FALLBACK_REL):
        try:
            data = json.loads((home / rel).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return {"enabled": False, "pending_nudges": {}}


def read_local_gates(limit: int = GATE_SYNC_LIMIT) -> List[Dict[str, Any]]:
    """Recent approval-gate records for visibility. Never raises."""
    try:
        cli_src = Path(__file__).resolve().parent.parent
        if str(cli_src) not in sys.path:
            sys.path.insert(0, str(cli_src))
        from notify.storage import NotificationStorage
        store = NotificationStorage()
        rows = store.list_notifications(limit=100)
        gates = []
        for n in rows:
            try:
                status = str(getattr(n, "status", "") or "")
            except Exception:
                continue
            if not status.startswith("GATE_"):
                continue
            try:
                hints = getattr(n, "hints", {}) or {}
                gates.append({
                    "gate_id": str(getattr(n, "id", "") or ""),
                    "session": str(hints.get("pixos-session", "") or "")[:80],
                    "status": status,
                    "summary": str(getattr(n, "summary", "") or "")[:120],
                    "ts": float(getattr(n, "timestamp", 0) or 0),
                })
            except Exception:
                continue
            if len(gates) >= limit:
                break
        return gates
    except Exception:
        return []


def local_snapshot(snapshot_fn=None,
                   gates_fn=None) -> Dict[str, Any]:
    """Sync-scope snapshot of LOCAL state only (replicas never included)."""
    try:
        st = snapshot_fn() if snapshot_fn is not None else read_local_auto_state()
    except Exception:
        st = {}
    if not isinstance(st, dict):
        st = {}
    nudges = st.get("pending_nudges") or {}
    if not isinstance(nudges, dict):
        nudges = {}
    clean_nudges = {}
    for key, pend in nudges.items():
        if not isinstance(pend, dict):
            continue
        clean_nudges[str(key)] = {
            "session": str(pend.get("session", "") or "")[:120],
            "socket": str(pend.get("socket", "") or "")[:60],
            "conv": str(pend.get("conv", "") or "")[:120],
            "harness": str(pend.get("harness", "") or "")[:40],
            "armed_at": int(pend.get("armed_at", 0) or 0),
            "window_id": pend.get("window_id"),
            "explicit": bool(pend.get("explicit", False)),
        }
    try:
        gates = gates_fn() if gates_fn is not None else read_local_gates()
    except Exception:
        gates = []
    if not isinstance(gates, list):
        gates = []
    return {
        "toggle": {"enabled": bool(st.get("enabled", False)),
                   "last_action": str(st.get("last_action", "") or "")[:120]},
        "nudges": clean_nudges,
        "gates": gates[:GATE_SYNC_LIMIT],
    }


def _nudge_key(owner: str, bare: str) -> str:
    return f"{owner}/{bare}"


def _gate_key(owner: str, gate_id: str) -> str:
    return f"{owner}/{gate_id}"


def plan_push_entries(peer: str, snapshot: Dict[str, Any],
                      pushed: Optional[Dict[str, Any]],
                      origin: str) -> List[Dict[str, Any]]:
    """Diff local snapshot vs last pushed snapshot for peer (local only)."""
    entries: List[Dict[str, Any]] = []
    now = int(time.time())
    old = pushed if isinstance(pushed, dict) else {}
    old_toggle = (old.get("toggle") or {}) if isinstance(old, dict) else {}
    new_toggle = snapshot.get("toggle") or {}
    if (not isinstance(old, dict) or old_toggle.get("enabled") != new_toggle.get("enabled")
            or old_toggle.get("last_action") != new_toggle.get("last_action")):
        entries.append({"kind": "toggle", "action": "upsert", "key": origin,
                        "payload": dict(new_toggle), "origin": origin, "ts": now})
    old_nudges = old.get("nudges") or {}
    new_nudges = snapshot.get("nudges") or {}
    if not isinstance(old_nudges, dict):
        old_nudges = {}
    if not isinstance(new_nudges, dict):
        new_nudges = {}
    for bare in sorted(set(old_nudges) | set(new_nudges)):
        old_p = old_nudges.get(bare)
        new_p = new_nudges.get(bare)
        if new_p is None:
            entries.append({"kind": "nudge", "action": "delete",
                            "key": _nudge_key(origin, bare),
                            "payload": {"bare": bare}, "origin": origin, "ts": now})
        elif old_p != new_p:
            entries.append({"kind": "nudge", "action": "upsert",
                            "key": _nudge_key(origin, bare),
                            "payload": dict(new_p), "origin": origin, "ts": now})
    old_gates = {str((g or {}).get("gate_id", "")): g for g in (old.get("gates") or [])
                 if isinstance(g, dict) and str((g or {}).get("gate_id", ""))}
    new_gates = {str((g or {}).get("gate_id", "")): g for g in (snapshot.get("gates") or [])
                 if isinstance(g, dict) and str((g or {}).get("gate_id", ""))}
    for gid in sorted(set(old_gates) | set(new_gates)):
        if gid not in new_gates:
            entries.append({"kind": "gate", "action": "delete",
                            "key": _gate_key(origin, gid),
                            "payload": {"gate_id": gid}, "origin": origin, "ts": now})
        elif old_gates.get(gid) != new_gates[gid]:
            entries.append({"kind": "gate", "action": "upsert",
                            "key": _gate_key(origin, gid),
                            "payload": dict(new_gates[gid]), "origin": origin, "ts": now})
    return entries


def apply_entries_to_replicas(replicas: Dict[str, Any],
                              entries: List[Dict[str, Any]],
                              local_bare_nudges: Optional[Dict[str, Any]] = None,
                              local_enabled: Optional[bool] = None
                              ) -> Dict[str, int]:
    """Apply delta entries to one peer's replica store. Never touches local state."""
    counts = {"inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
              "conflicts": 0}
    nudges = replicas.get("nudges")
    if not isinstance(nudges, dict):
        nudges = {}
        replicas["nudges"] = nudges
    gates = replicas.get("gates")
    if not isinstance(gates, list):
        gates = []
        replicas["gates"] = gates
    gate_idx = {str((g or {}).get("gate_id", "")): i for i, g in enumerate(gates)
                if isinstance(g, dict)}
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
        if kind == "toggle":
            if action == "delete":
                counts["skipped"] += 1
                continue
            existed = replicas.get("toggle") is not None
            replicas["toggle"] = {"enabled": bool(payload.get("enabled", False)),
                                  "last_action": str(payload.get("last_action", "") or "")[:120],
                                  "origin": str(e.get("origin", "") or "")[:60],
                                  "ts": int(e.get("ts", 0) or 0)}
            counts["updated" if existed else "inserted"] += 1
            if local_enabled is not None and bool(payload.get("enabled", False)) != bool(local_enabled):
                counts["conflicts"] += 1
        elif kind == "nudge":
            bare = key.split("/", 1)[1] if "/" in key else key
            if action == "delete":
                if key in nudges or bare in nudges:
                    nudges.pop(key, None)
                    nudges.pop(bare, None)
                    counts["deleted"] += 1
                else:
                    counts["skipped"] += 1
                continue
            existed = key in nudges or bare in nudges
            nudges.pop(bare, None)
            nudges[key] = dict(payload)
            counts["updated" if existed else "inserted"] += 1
            if local_bare_nudges is not None and bare in local_bare_nudges:
                counts["conflicts"] += 1
        elif kind == "gate":
            gid = str(payload.get("gate_id", "") or "")
            if not gid and "/" in key:
                gid = key.split("/", 1)[1]
            if not gid:
                counts["skipped"] += 1
                continue
            if action == "delete":
                if gid in gate_idx:
                    gates.pop(gate_idx[gid])
                    gate_idx = {str((g or {}).get("gate_id", "")): i for i, g in enumerate(gates)
                                if isinstance(g, dict)}
                    counts["deleted"] += 1
                else:
                    counts["skipped"] += 1
                continue
            row = dict(payload)
            row["gate_id"] = gid
            if gid in gate_idx:
                gates[gate_idx[gid]] = row
                counts["updated"] += 1
            else:
                gates.append(row)
                gate_idx[gid] = len(gates) - 1
                counts["inserted"] += 1
    replicas["gates"] = gates[-GATE_SYNC_LIMIT * 2:]
    return counts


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
    return True, out


_SNAPSHOT_LINES = [
    "import json,pathlib",
    "h=pathlib.Path.home()",
    "st={}",
    "cands=[h/'.config/pixos/agent_auto_state.json',"
    "h/'.local/share/system-menus/agent_auto_state.json']",
    "for p in cands:",
    " try:",
    "  d=json.loads(p.read_text(encoding='utf-8'))",
    "  st=d if isinstance(d,dict) else {}",
    " except Exception:",
    "  continue",
    " if st: break",
    "raw=st.get('pending_nudges') if isinstance(st,dict) else None",
    "raw={} if not isinstance(raw,dict) else raw",
    "nud={}",
    "for k,v in raw.items():",
    " if not isinstance(v,dict): continue",
    " nud[str(k)]={'session':str(v.get('session','') or '')[:120],"
    "'socket':str(v.get('socket','') or '')[:60],"
    "'conv':str(v.get('conv','') or '')[:120],"
    "'harness':str(v.get('harness','') or '')[:40],"
    "'armed_at':int(v.get('armed_at',0) or 0),"
    "'window_id':v.get('window_id'),"
    "'explicit':bool(v.get('explicit',False))}",
    "gates=[]",
    "try:",
    " import sqlite3",
    " db=h/'.local/share/pixos/notify/notifications.db'",
    " c=sqlite3.connect('file:'+str(db)+'?mode=ro',uri=True)",
    " c.row_factory=sqlite3.Row",
    " rows=c.execute(\"SELECT id,summary,status,timestamp,hints FROM notifications"
    " WHERE status IN ('GATE_PENDING','GATE_APPROVED','GATE_DENIED','GATE_TIMED_OUT')"
    " ORDER BY timestamp DESC,id DESC LIMIT 20\").fetchall()",
    " for r in rows:",
    "  try: hints=json.loads(r['hints'] or '{}') or {}",
    "  except Exception: hints={}",
    "  gates.append({'gate_id':str(r['id']),"
    "'session':str(hints.get('pixos-session','') or '')[:80],"
    "'status':str(r['status']),"
    "'summary':str(r['summary'] or '')[:120],"
    "'ts':float(r['timestamp'] or 0)})",
    " c.close()",
    "except Exception:",
    " pass",
    "print(json.dumps({'toggle':{'enabled':bool((st or {}).get('enabled',False)),"
    "'last_action':str((st or {}).get('last_action','') or '')[:120]},"
    "'nudges':nud,'gates':gates}))",
]
_SNAPSHOT_SCRIPT = "\n".join(_SNAPSHOT_LINES)


def fetch_remote_snapshot(host: str, timeout: int = SYNC_TIMEOUT,
                          runner=None) -> Tuple[bool, Any]:
    """Full sync-scope snapshot from a peer (stdlib-only remote, skew-safe)."""
    cmd = b64_py_cmd(_SNAPSHOT_SCRIPT)
    try:
        rc, out, err = _ssh_run(host, cmd, None, timeout, runner)
    except Exception as e:
        return False, f"ssh failed: {e}"
    if rc != 0:
        return False, (err.strip()[:200] or f"rc={rc}")
    try:
        data = json.loads((out or "").strip() or "{}")
    except ValueError as e:
        return False, f"invalid snapshot JSON: {e}"
    if not isinstance(data, dict):
        return False, "snapshot is not an object"
    return True, data


_PUSH_APPLY_LINES = [
    "import sys,json,os,pathlib",
    "d=json.load(sys.stdin)",
    "sender=str(d.get('sender',''))",
    "entries=d.get('entries') or []",
    "cursor_to=int(d.get('cursor_to',0) or 0)",
    "p=pathlib.Path.home()/'.config/pixos/auto_sync_peers.json'",
    "peers={}",
    "try:",
    " peers=json.loads(p.read_text(encoding='utf-8'))",
    " if not isinstance(peers,dict): peers={}",
    "except Exception:",
    " peers={}",
    "rec=peers.get(sender) if isinstance(peers.get(sender),dict) else {}",
    "rep=rec.get('replicas') if isinstance(rec.get('replicas'),dict) else {}",
    "nud=rep.get('nudges') if isinstance(rep.get('nudges'),dict) else {}",
    "gates=rep.get('gates') if isinstance(rep.get('gates'),list) else []",
    "counts={'inserted':0,'updated':0,'deleted':0,'skipped':0}",
    "kinds=('toggle','nudge','gate')",
    "acts=('upsert','delete')",
    "def bump(k): counts[k]+=1",
    "for e in entries:",
    " e={} if not isinstance(e,dict) else e",
    " k=e.get('kind');a=e.get('action');key=str(e.get('key','') or '')",
    " pay=e.get('payload') if isinstance(e.get('payload'),dict) else {}",
    " o=str(e.get('origin','') or '')[:60]",
    " try: t=int(e.get('ts',0) or 0)",
    " except Exception: t=0",
    " if k not in kinds or a not in acts or not key:",
    "  bump('skipped');continue",
    " if k=='toggle' and a=='upsert':",
    "  bump('updated' if rep.get('toggle') is not None else 'inserted')",
    "  rep['toggle']={'enabled':bool(pay.get('enabled',False)),"
    "'last_action':str(pay.get('last_action','') or '')[:120],'origin':o,'ts':t}",
    " elif k=='nudge' and a=='upsert':",
    "  bump('updated' if key in nud else 'inserted')",
    "  nud[key]=dict(pay)",
    " elif k=='nudge' and a=='delete':",
    "  bare=key.split('/',1)[1] if '/' in key else key",
    "  hit=key in nud or bare in nud",
    "  nud.pop(key,None);nud.pop(bare,None)",
    "  bump('deleted' if hit else 'skipped')",
    " elif k=='gate':",
    "  gid=str(pay.get('gate_id','') or '') or (key.split('/',1)[1] if '/' in key else '')",
    "  gidx={str((g or {}).get('gate_id','')):i for i,g in enumerate(gates) if isinstance(g,dict)}",
    "  if not gid: bump('skipped')",
    "  elif a=='delete':",
    "   bump('deleted' if gid in gidx else 'skipped')",
    "   if gid in gidx: gates.pop(gidx[gid])",
    "  else:",
    "   row=dict(pay);row['gate_id']=gid",
    "   bump('updated' if gid in gidx else 'inserted')",
    "   _=gates.__setitem__(gidx[gid],row) if gid in gidx else gates.append(row)",
    " else: bump('skipped')",
    "rep['nudges']=nud;rep['gates']=gates[-40:];rep.setdefault('toggle',None)",
    "rec['replicas']=rep",
    "try: cur=int(rec.get('pull_cursor',0) or 0)",
    "except Exception: cur=0",
    "rec['pull_cursor']=max(cur,cursor_to)",
    "peers[sender]=rec",
    "p.parent.mkdir(parents=True,exist_ok=True)",
    "tmp=p.with_suffix('.tmp')",
    "tmp.write_text(json.dumps(peers,indent=2),encoding='utf-8')",
    "os.replace(tmp,p)",
    "print(json.dumps({'ok':True,'counts':counts,'cursor_to':cursor_to}))",
]
_PUSH_APPLY_SCRIPT = "\n".join(_PUSH_APPLY_LINES)


_DISCOVER_LINES = [
    "import json,pathlib",
    "h=pathlib.Path.home()",
    "cl=h/'.config/pixos/auto_sync_changelog.json'",
    "st=h/'.config/pixos/agent_auto_state.json'",
    "fb=h/'.local/share/system-menus/agent_auto_state.json'",
    "has_cl=cl.is_file()",
    "sp=st if st.is_file() else (fb if fb.is_file() else None)",
    "enabled=False;last='';nud=0;next_id=1",
    "try:",
    " d=json.loads(sp.read_text(encoding='utf-8')) if sp else {}",
    " enabled=bool((d or {}).get('enabled',False))",
    " last=str((d or {}).get('last_action','') or '')[:120]",
    " pn=(d or {}).get('pending_nudges') or {}",
    " nud=len(pn) if isinstance(pn,dict) else 0",
    "except Exception:",
    " pass",
    "try:",
    " c=json.loads(cl.read_text(encoding='utf-8')) if has_cl else {}",
    " next_id=int((c or {}).get('next_id',1) or 1)",
    "except Exception:",
    " next_id=1",
    "print(json.dumps({'has_changelog':has_cl,'has_state':sp is not None,"
    "'enabled':enabled,'last_action':last,'nudge_count':nud,"
    "'next_id':next_id}))",
]
_DISCOVER_SCRIPT = "\n".join(_DISCOVER_LINES)


def push_to_peer(peer: str, snapshot: Dict[str, Any], origin: str,
                 dry_run: bool = False, timeout: int = SYNC_TIMEOUT,
                 runner=None) -> Dict[str, Any]:
    peers = load_peers()
    rec = peer_record(peers, peer)
    planned = plan_push_entries(peer, snapshot, rec.get("pushed_snapshot"), origin)
    result: Dict[str, Any] = {
        "entries": len(planned),
        "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
        "cursor_to": int(rec.get("pull_cursor", 0) or 0),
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
    changelog["entries"] = (changelog.get("entries") or []) + stamped
    changelog["next_id"] = next_id
    payload = json.dumps({"sender": origin, "entries": stamped,
                          "cursor_to": next_id - 1})
    cmd = b64_py_cmd(_PUSH_APPLY_SCRIPT)
    try:
        rc, out, err = _ssh_run(peer, cmd, payload, timeout, runner)
    except Exception as e:
        return {"entries": len(stamped), "error": f"ssh failed: {e}",
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0}
    if rc != 0:
        return {"entries": len(stamped),
                "error": (err.strip()[:200] or f"rc={rc}"),
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0}
    try:
        ack = json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"entries": len(stamped), "error": "unparseable push ack",
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0}
    if not isinstance(ack, dict) or not ack.get("ok"):
        return {"entries": len(stamped), "error": "peer rejected push",
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0}
    save_changelog(changelog)
    rec["pushed_snapshot"] = snapshot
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
                   snapshot_fn=None, gates_fn=None) -> Dict[str, Any]:
    peers = load_peers()
    rec = peer_record(peers, peer)
    cursor = int(rec.get("pull_cursor", 0) or 0)
    ok, raw = fetch_remote_file(peer, CHANGELOG_REL, timeout, runner)
    if not ok:
        ok_snap, snap_or_err = fetch_remote_snapshot(
            peer, timeout, runner)
        if not ok_snap:
            return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                    "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                    "conflicts": 0, "error": raw, "fallback": "unavailable"}
        return _pull_snapshot_replace(
            peers, rec, peer, cursor, snap_or_err, dry_run,
            snapshot_fn, gates_fn, reason="no changelog on peer")
    if not (raw or "").strip():
        ok_snap, snap_or_err = fetch_remote_snapshot(
            peer, timeout, runner)
        if not ok_snap:
            return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                    "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                    "conflicts": 0, "error": snap_or_err,
                    "fallback": "unavailable"}
        return _pull_snapshot_replace(
            peers, rec, peer, cursor, snap_or_err, dry_run,
            snapshot_fn, gates_fn, reason="empty changelog on peer")
    try:
        remote_log = json.loads(raw)
    except ValueError:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "error": "invalid changelog JSON on peer"}
    if not isinstance(remote_log, dict):
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "error": "changelog is not an object on peer"}
    entries = [e for e in (remote_log.get("entries") or [])
               if isinstance(e, dict)]
    try:
        base_id = int(remote_log.get("base_id", 1) or 1)
        remote_next = int(remote_log.get("next_id", 1) or 1)
    except (TypeError, ValueError):
        base_id, remote_next = 1, 1
    if cursor < base_id - 1 and entries:
        ok_snap, snap_or_err = fetch_remote_snapshot(
            peer, timeout, runner)
        if not ok_snap:
            return {"entries": len(entries), "cursor_from": cursor,
                    "cursor_to": cursor, "inserted": 0, "updated": 0,
                    "deleted": 0, "skipped": 0, "conflicts": 0,
                    "error": f"cursor {cursor} predates peer base {base_id}; snapshot fallback failed: {snap_or_err}"}
        return _pull_snapshot_replace(
            peers, rec, peer, cursor, snap_or_err, dry_run,
            snapshot_fn, gates_fn,
            reason=f"cursor {cursor} predates peer base {base_id}",
            cursor_to=remote_next - 1)
    fresh = [e for e in entries
             if isinstance(e.get("id"), int) and e["id"] > cursor]
    fresh.sort(key=lambda e: e["id"])
    if not fresh:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0}
    local = local_snapshot(snapshot_fn, gates_fn)
    replicas = rec["replicas"]
    if dry_run:
        import copy
        trial = copy.deepcopy(replicas)
        counts = apply_entries_to_replicas(
            trial, fresh, local.get("nudges") or {},
            (local.get("toggle") or {}).get("enabled", False))
        return {"entries": len(fresh), "cursor_from": cursor,
                "cursor_to": fresh[-1]["id"], **counts}
    counts = apply_entries_to_replicas(
        replicas, fresh, local.get("nudges") or {},
        (local.get("toggle") or {}).get("enabled", False))
    rec["pull_cursor"] = fresh[-1]["id"]
    save_peers(peers)
    return {"entries": len(fresh), "cursor_from": cursor,
            "cursor_to": fresh[-1]["id"], **counts}


def _pull_snapshot_replace(peers: Dict[str, Any], rec: Dict[str, Any],
                           peer: str, cursor: int, snap: Any,
                           dry_run: bool, snapshot_fn, gates_fn,
                           reason: str,
                           cursor_to: Optional[int] = None) -> Dict[str, Any]:
    if not isinstance(snap, dict):
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "error": "snapshot is not an object",
                "fallback": "snapshot"}
    entries: List[Dict[str, Any]] = []
    tog = snap.get("toggle") if isinstance(snap.get("toggle"), dict) else {}
    entries.append({"kind": "toggle", "action": "upsert", "key": peer,
                    "payload": {"enabled": bool(tog.get("enabled", False)),
                                "last_action": str(tog.get("last_action", "") or "")[:120]},
                    "origin": peer, "ts": int(time.time())})
    nudges = snap.get("nudges") if isinstance(snap.get("nudges"), dict) else {}
    for bare, pay in nudges.items():
        if not isinstance(pay, dict):
            continue
        entries.append({"kind": "nudge", "action": "upsert",
                        "key": _nudge_key(peer, str(bare)),
                        "payload": pay, "origin": peer, "ts": int(time.time())})
    gates = snap.get("gates") if isinstance(snap.get("gates"), list) else []
    for g in gates:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("gate_id", "") or "")
        if not gid:
            continue
        entries.append({"kind": "gate", "action": "upsert",
                        "key": _gate_key(peer, gid),
                        "payload": g, "origin": peer, "ts": int(time.time())})
    local = local_snapshot(snapshot_fn, gates_fn)
    if dry_run:
        import copy
        trial = copy.deepcopy(rec["replicas"])
        trial["toggle"] = None
        trial["nudges"] = {}
        trial["gates"] = []
        counts = apply_entries_to_replicas(
            trial, entries, local.get("nudges") or {},
            (local.get("toggle") or {}).get("enabled", False))
        return {"entries": len(entries), "cursor_from": cursor,
                "cursor_to": cursor, "fallback": "snapshot",
                "fallback_reason": reason, **counts}
    rec["replicas"] = {"toggle": None, "nudges": {}, "gates": []}
    counts = apply_entries_to_replicas(
        rec["replicas"], entries, local.get("nudges") or {},
        (local.get("toggle") or {}).get("enabled", False))
    if cursor_to is not None:
        rec["pull_cursor"] = int(cursor_to)
    save_peers(peers)
    return {"entries": len(entries), "cursor_from": cursor,
            "cursor_to": rec["pull_cursor"], "fallback": "snapshot",
            "fallback_reason": reason, **counts}


def _mesh_mod():
    """Lazy mesh import (keeps fleet-skew + standalone-test imports safe)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import mesh as mod
        return mod
    finally:
        sys.path.pop(0)


def mesh_peer_available(peer: str, port: int = 0, timeout: int = 10,
                        mesh=None) -> Tuple[bool, Any]:
    """True when the peer answers the mesh health probe. Never raises."""
    try:
        lib = mesh or _mesh_mod()
        return lib.peer_health(peer, port or lib.MESH_PORT, timeout)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:160]


def sync_with_peer(peer: str, push_only: bool = False,
                   pull_only: bool = False, dry_run: bool = False,
                   timeout: int = SYNC_TIMEOUT, runner=None,
                   snapshot_fn=None, gates_fn=None,
                   transport: str = "auto", mesh=None,
                   mesh_port: int = 0) -> Dict[str, Any]:
    """Pull+push with one peer. Mesh-first, SSH fallback.

    `transport`: "auto" (probe mesh, fall back to SSH), "mesh"
    (mesh only, error when unavailable), or "ssh" (legacy path).
    """
    host = resolve_host_best_effort(peer)
    me = local_device_tag()
    report: Dict[str, Any] = {"host": host, "local_device": me,
                              "dry_run": dry_run}
    if is_self_host(host) or is_self_host(peer):
        report["error"] = f"refusing to sync auto state with self ({peer})"
        return report
    use_mesh = False
    mesh_token: Optional[str] = None
    if transport in ("auto", "mesh"):
        try:
            lib = mesh or _mesh_mod()
            port = mesh_port or lib.MESH_PORT
            ok, health = lib.peer_health(host, port, timeout=10)
            if ok and isinstance(health, dict) and \
                    health.get("mesh_version") == lib.MESH_VERSION and \
                    health.get("node") != me:
                use_mesh = True
                report["transport"] = "mesh"
                try:
                    mesh_token = lib.ensure_token()
                except Exception:
                    mesh_token = None
            elif transport == "mesh":
                report["transport"] = "mesh"
        except Exception as e:
            if transport == "mesh":
                report["error"] = f"mesh unavailable: {e}"[:160]
                report["transport"] = "mesh"
                return report
    if transport == "mesh" and not use_mesh:
        report["error"] = f"mesh unavailable on {host} (no daemon, " \
            "version skew, or self-alias)"
        return report
    if transport == "ssh" or not use_mesh:
        report.setdefault("transport", "ssh")
    snap = local_snapshot(snapshot_fn, gates_fn)
    if not push_only:
        if use_mesh and mesh_token:
            try:
                lib = mesh or _mesh_mod()
                report["pulled"] = lib.pull_from_mesh_peer(
                    host, mesh_token, mesh_port or lib.MESH_PORT,
                    dry_run, timeout, snapshot_fn, gates_fn)
            except Exception as e:
                report["pulled"] = {"entries": 0,
                                    "error": f"{type(e).__name__}: {e}"}
        else:
            try:
                report["pulled"] = pull_from_peer(
                    host, dry_run, timeout, runner, snapshot_fn, gates_fn)
            except Exception as e:
                report["pulled"] = {"entries": 0, "error": f"{type(e).__name__}: {e}"}
    if not pull_only:
        if use_mesh and mesh_token:
            try:
                lib = mesh or _mesh_mod()
                report["pushed"] = lib.push_to_mesh_peer(
                    host, mesh_token, snap, me,
                    mesh_port or lib.MESH_PORT, dry_run, timeout)
            except Exception as e:
                report["pushed"] = {"entries": 0,
                                    "error": f"{type(e).__name__}: {e}"}
        else:
            try:
                report["pushed"] = push_to_peer(
                    host, snap, me, dry_run, timeout, runner)
            except Exception as e:
                report["pushed"] = {"entries": 0, "error": f"{type(e).__name__}: {e}"}
    return report


def probe_peer_health(host: str, timeout: int = HEALTH_TIMEOUT,
                      runner=None, pinger=None,
                      ping_timeout: float = DISCOVER_PING_TIMEOUT
                      ) -> Dict[str, Any]:
    """One peer's reachability + auto-sync capability. Never raises.

    Reachable peers are always `auto_capable` (the snapshot fallback covers
    legacy nodes without a changelog); `has_changelog`/`has_state` describe
    how much native sync surface they expose. The ping uses a short timeout
    (fleet sweeps stay fast); the capability probe uses `timeout`.
    """
    ping = pinger or ping_best_effort
    try:
        ok, latency = ping(host, ping_timeout)
    except Exception:
        ok, latency = False, None
    health: Dict[str, Any] = {"host": host, "ssh_reachable": bool(ok),
                              "latency_ms": latency,
                              "checked_at": int(time.time())}
    if not ok:
        health.update({"auto_capable": False, "error": "unreachable"})
        return health
    try:
        rc, out, err = _ssh_run(host, b64_py_cmd(_DISCOVER_SCRIPT),
                                None, timeout, runner)
    except Exception as e:
        health.update({"auto_capable": False,
                       "error": f"ssh failed: {e}"})
        return health
    if rc != 0:
        health.update({"auto_capable": False,
                       "error": (err.strip()[:200] or f"rc={rc}")})
        return health
    try:
        data = json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        health.update({"auto_capable": False,
                       "error": "unparseable health reply"})
        return health
    if not isinstance(data, dict):
        health.update({"auto_capable": False,
                       "error": "health reply is not an object"})
        return health
    try:
        nudge_count = int(data.get("nudge_count", 0) or 0)
    except (TypeError, ValueError):
        nudge_count = 0
    try:
        peer_next_id = int(data.get("next_id", 1) or 1)
    except (TypeError, ValueError):
        peer_next_id = 1
    health.update({
        "auto_capable": True,
        "has_changelog": bool(data.get("has_changelog", False)),
        "has_state": bool(data.get("has_state", False)),
        "enabled": bool(data.get("enabled", False)),
        "last_action": str(data.get("last_action", "") or "")[:120],
        "nudge_count": nudge_count,
        "peer_next_id": peer_next_id,
    })
    return health


def discover_peers(probe: bool = True, timeout: int = HEALTH_TIMEOUT,
                   runner=None, pinger=None, discover_fn=None,
                   persist: bool = True,
                   ping_timeout: float = DISCOVER_PING_TIMEOUT
                   ) -> List[Dict[str, Any]]:
    """Fleet peers minus self, each with a health record.

    Probes run in parallel (fleet candidates include non-fleet tailnet
    devices that fail fast). Health observations persist locally
    (`last_health` per peer, metadata only, never synced) unless `persist`
    is False. Results keep discovery order.
    """
    try:
        hosts = discover_fn() if discover_fn is not None \
            else discover_hosts_best_effort()
    except Exception:
        hosts = []
    ordered: List[str] = []
    for h in hosts or []:
        name = (h or {}).get("hostname", "")
        if name and not is_self_host(name) and name not in ordered:
            ordered.append(name)
    if not probe:
        results = [{"host": name, "probed": False,
                    "checked_at": int(time.time())} for name in ordered]
    elif len(ordered) < 2:
        results = [probe_peer_health(name, timeout, runner, pinger,
                                     ping_timeout) for name in ordered]
    else:
        import concurrent.futures
        results = [None] * len(ordered)

        def _probe_at(index: int) -> None:
            try:
                results[index] = probe_peer_health(
                    ordered[index], timeout, runner, pinger, ping_timeout)
            except Exception as e:
                results[index] = {"host": ordered[index],
                                  "ssh_reachable": False,
                                  "auto_capable": False,
                                  "error": f"{type(e).__name__}: {e}",
                                  "checked_at": int(time.time())}

        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(DISCOVER_WORKERS,
                                max(1, len(ordered)))) as executor:
            list(executor.map(_probe_at, range(len(ordered))))
    if persist:
        peers = load_peers()
        for health in results:
            peer_record(peers, health["host"])["last_health"] = health
        save_peers(peers)
    return results


def watch_once(hosts=None, push_only: bool = False,
               pull_only: bool = False, dry_run: bool = False,
               timeout: int = SYNC_TIMEOUT, runner=None, pinger=None,
               discover_fn=None, snapshot_fn=None,
               gates_fn=None) -> Dict[str, Any]:
    """One health-check + sync tick: every healthy peer, per-host isolation.

    `hosts` names explicit targets (self entries dropped); otherwise all
    discovered peers are probed. Unreachable or non-capable peers are
    skipped with a reason, never fatal (single-host `auto-sync <host>`
    remains the force path). Dry runs write nothing locally (no changelog,
    replicas, cursors, health).
    """
    tick_at = int(time.time())
    if hosts:
        targets = [h for h in hosts if h and not is_self_host(h)]
        healths = {h: probe_peer_health(h, HEALTH_TIMEOUT, runner, pinger)
                   for h in targets}
    else:
        found = discover_peers(True, HEALTH_TIMEOUT, runner, pinger,
                               discover_fn, persist=not dry_run)
        healths = {h["host"]: h for h in found}
        targets = [h["host"] for h in found]
    legs: Dict[str, Any] = {}
    for target in targets:
        health = healths[target]
        if not health.get("ssh_reachable"):
            legs[target] = {"health": health, "skipped": "unreachable"}
            continue
        if not health.get("auto_capable"):
            legs[target] = {"health": health,
                            "skipped": "not auto-capable"}
            continue
        try:
            sync_rep = sync_with_peer(target, push_only, pull_only,
                                      dry_run, timeout, runner,
                                      snapshot_fn, gates_fn)
        except Exception as e:
            sync_rep = {"host": target,
                        "error": f"{type(e).__name__}: {e}"}
        legs[target] = {"health": health, "sync": sync_rep}
    if not dry_run and hosts:
        peers = load_peers()
        for target in targets:
            peer_record(peers, target)["last_health"] = healths[target]
        save_peers(peers)
    return {"tick_at": tick_at, "dry_run": dry_run, "legs": legs}


def _print_watch_report(report: Dict[str, Any]) -> None:
    legs = report.get("legs") or {}
    if not legs:
        print(f"  {DIM}no peers found{RESET}")
        return
    for host in sorted(legs):
        leg = legs[host]
        health = leg.get("health") or {}
        if leg.get("skipped"):
            print(f"  {BOLD}{host:<12}{RESET} {RED}skipped "
                  f"({leg['skipped']}){RESET}")
            continue
        sync = leg.get("sync") or {}
        if sync.get("error"):
            print(f"  {BOLD}{host:<12}{RESET} {RED}error: "
                  f"{sync['error'][:100]}{RESET}")
            continue
        bits = []
        for key, label in (("pulled", "pull"), ("pushed", "push")):
            if key not in sync:
                continue
            r = sync[key]
            if r.get("error"):
                bits.append(f"{label}=ERR")
            else:
                bits.append(f"{label}={r.get('entries', 0)}")
        lat = health.get("latency_ms")
        lat_s = f"{lat}ms" if lat is not None else "?"
        print(f"  {BOLD}{host:<12}{RESET} {GREEN}ok{RESET} "
              f"({lat_s}) {' '.join(bits)}")


def watch_loop(hosts=None, push_only: bool = False,
               pull_only: bool = False, dry_run: bool = False,
               interval: float = WATCH_DEFAULT_INTERVAL,
               once: bool = False, as_json: bool = False,
               timeout: int = SYNC_TIMEOUT, runner=None, pinger=None,
               discover_fn=None, snapshot_fn=None,
               gates_fn=None) -> int:
    """Health-check + sync loop. Returns ticks completed."""
    interval = max(0.5, float(interval or WATCH_DEFAULT_INTERVAL))

    def tick() -> Dict[str, Any]:
        return watch_once(hosts, push_only, pull_only, dry_run, timeout,
                          runner, pinger, discover_fn, snapshot_fn,
                          gates_fn)

    if once:
        report = tick()
        if as_json:
            print(json.dumps(report, indent=2))
        else:
            print(f"{BOLD}Auto-sync watch tick"
                  f"{' (dry run)' if dry_run else ''}:{RESET}")
            _print_watch_report(report)
        return 1

    import signal
    print(f"PiX OS auto-sync watcher active (interval: {interval:g}s, "
          f"Ctrl+C to stop)")
    running = True

    def _sig_handler(sig, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    ticks = 0
    while running:
        try:
            report = tick()
        except Exception as e:
            print(f"[AUTO-SYNC WATCH ERROR] Tick failed: {e}",
                  file=sys.stderr)
            report = None
        ticks += 1
        if report is not None:
            if as_json:
                print(json.dumps(report))
                sys.stdout.flush()
            else:
                ts = time.strftime("%H:%M:%S",
                                   time.localtime(report["tick_at"]))
                print(f"[{ts}] Auto-sync tick #{ticks}: "
                      f"{len(report.get('legs') or {})} peer(s)")
                _print_watch_report(report)
                sys.stdout.flush()
        time.sleep(interval)
    print("Stopping auto-sync watcher...")
    return ticks


def status_view(snapshot_fn=None, gates_fn=None) -> Dict[str, Any]:
    snap = local_snapshot(snapshot_fn, gates_fn)
    peers = load_peers()
    changelog = load_changelog()
    replicas_view = {}
    for peer, rec in peers.items():
        if not isinstance(rec, dict):
            continue
        rep = rec.get("replicas") if isinstance(rec.get("replicas"), dict) else {}
        tog = rep.get("toggle") if isinstance(rep.get("toggle"), dict) else None
        nudges = rep.get("nudges") if isinstance(rep.get("nudges"), dict) else {}
        gates = rep.get("gates") if isinstance(rep.get("gates"), list) else []
        replicas_view[peer] = {
            "toggle": tog,
            "nudge_keys": sorted(nudges),
            "gates": [{"gate_id": (g or {}).get("gate_id"),
                       "session": (g or {}).get("session"),
                       "status": (g or {}).get("status")} for g in gates
                      if isinstance(g, dict)][:GATE_SYNC_LIMIT],
            "pull_cursor": int(rec.get("pull_cursor", 0) or 0),
            "has_pushed_snapshot": rec.get("pushed_snapshot") is not None,
            "health": rec.get("last_health"),
        }
    gates = snap.get("gates") or []
    counts = {"pending": 0, "approved": 0, "denied": 0, "other": 0}
    for g in gates:
        s = str((g or {}).get("status", ""))
        if s == "GATE_PENDING":
            counts["pending"] += 1
        elif s == "GATE_APPROVED":
            counts["approved"] += 1
        elif s == "GATE_DENIED":
            counts["denied"] += 1
        else:
            counts["other"] += 1
    return {
        "local_device": local_device_tag(),
        "local": {"enabled": (snap.get("toggle") or {}).get("enabled", False),
                  "last_action": (snap.get("toggle") or {}).get("last_action", ""),
                  "pending_nudges": sorted((snap.get("nudges") or {})),
                  "gates": counts},
        "replicas": replicas_view,
        "changelog": {"entries": len(changelog.get("entries") or []),
                      "next_id": changelog.get("next_id", 1),
                      "base_id": changelog.get("base_id", 1)},
        "precedence": ["explicit local toggle", "synced replica (visibility only)",
                       "default OFF (fail closed)"],
    }


def fleet_view(peers: Optional[List[str]] = None, port: int = 0,
               timeout: int = 10, mesh=None,
               snapshot_fn=None, gates_fn=None) -> Dict[str, Any]:
    """Read-mostly fleet control view: local status + per-peer mesh health.

    Pure reads (local status_view + unauthenticated /v1/health legs);
    never pushes, pulls, or mutates peer state. Directed actions stay
    explicit (`auto-sync <host>`, never implied by viewing).
    """
    lib = None
    try:
        lib = mesh or _mesh_mod()
    except Exception:
        lib = None
    view = status_view(snapshot_fn, gates_fn)
    targets = [p for p in (peers if peers is not None
                           else list((view.get("replicas") or {})))
               if p and not is_self_host(p)]
    replicas = view.get("replicas") or {}

    def _probe(target: str) -> Dict[str, Any]:
        leg: Dict[str, Any] = {"replica": replicas.get(target)}
        if lib is None:
            leg["health"] = {"mesh_reachable": False,
                             "error": "mesh module unavailable"}
            return leg
        try:
            ok, health = lib.peer_health(target, port or lib.MESH_PORT,
                                         timeout)
        except Exception as e:
            ok, health = False, f"{type(e).__name__}: {e}"[:120]
        if ok and isinstance(health, dict):
            leg["health"] = dict(health)
            leg["health"]["mesh_reachable"] = True
        else:
            leg["health"] = {"mesh_reachable": False, "error": health
                             if isinstance(health, str) else "unreachable"}
        return leg

    nodes: Dict[str, Any] = {}
    if len(targets) < 2:
        for target in targets:
            nodes[target] = _probe(target)
    else:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(DISCOVER_WORKERS,
                                max(1, len(targets)))) as executor:
            for target, leg in zip(targets, executor.map(_probe, targets)):
                nodes[target] = leg
    return {"local_device": view["local_device"], "local": view["local"],
            "changelog": view["changelog"], "nodes": nodes,
            "checked_at": int(time.time())}


def do_auto_sync(args) -> None:
    """CLI entry: `remote auto-sync [host|status|discover|watch] [--dry-run] [--push-only] [--pull-only] [--json] [--status] [--once] [--interval N]`."""
    raw_host = getattr(args, "host", None)
    as_json = getattr(args, "json", False)
    action = (raw_host or "").strip().lower()
    want_status = bool(getattr(args, "status", False)) or action == "status"
    if want_status:
        view = status_view()
        if as_json:
            print(json.dumps(view, indent=2))
            return
        loc = view["local"]
        print(f"\n{BOLD}Auto-state fleet sync:{RESET} local {CYAN}{view['local_device']}{RESET}")
        print(f"  Local toggle:  {'ON' if loc['enabled'] else 'OFF'} ({loc['last_action'] or 'no action'})")
        print(f"  Local nudges:  {len(loc['pending_nudges'])} ({', '.join(loc['pending_nudges'][:5]) or 'none'})")
        g = loc["gates"]
        print(f"  Local gates:   pending={g['pending']} approved={g['approved']} denied={g['denied']}")
        if not view["replicas"]:
            print(f"  Replicas:      {DIM}none yet (sync with a peer first){RESET}")
        for peer, rep in sorted(view["replicas"].items()):
            tog = rep.get("toggle") or {}
            health = rep.get("health") or {}
            if not health:
                health_s = "health=unknown"
            elif not health.get("ssh_reachable"):
                health_s = "health=unreachable"
            else:
                lat = health.get("latency_ms")
                health_s = f"health=ok {lat}ms" if lat is not None else "health=ok"
            print(f"  Replica {CYAN}{peer}{RESET}: toggle={'ON' if tog.get('enabled') else 'OFF'} "
                  f"nudges={len(rep.get('nudge_keys', []))} gates={len(rep.get('gates', []))} "
                  f"cursor={rep.get('pull_cursor', 0)} {health_s}")
        print(f"  {DIM}Precedence: explicit local > synced replica (visibility only) > default OFF{RESET}\n")
        return
    if action == "discover":
        results = discover_peers()
        if as_json:
            print(json.dumps({"peers": results,
                              "local_device": local_device_tag()},
                             indent=2))
            return
        print(f"\n{BOLD}Auto-sync fleet peers:{RESET}")
        if not results:
            print(f"  {DIM}no peers found{RESET}\n")
            return
        for r in sorted(results, key=lambda x: x.get("host", "")):
            if not r.get("ssh_reachable"):
                print(f"  {BOLD}{r['host']:<12}{RESET} {RED}UNREACHABLE{RESET}")
                continue
            caps = []
            caps.append("changelog" if r.get("has_changelog") else "legacy")
            caps.append("state" if r.get("has_state") else "no-state")
            tog = f"toggle={'ON' if r.get('enabled') else 'OFF'}"
            print(f"  {BOLD}{r['host']:<12}{RESET} {GREEN}ONLINE "
                  f"({r.get('latency_ms')}ms){RESET} "
                  f"{'/'.join(caps)} {tog} "
                  f"nudges={r.get('nudge_count', 0)}")
        print()
        return
    if action == "watch":
        push_only = bool(getattr(args, "push_only", False))
        pull_only = bool(getattr(args, "pull_only", False))
        dry_run = bool(getattr(args, "dry_run", False))
        once = bool(getattr(args, "once", False))
        try:
            interval = float(getattr(args, "interval",
                                     WATCH_DEFAULT_INTERVAL)
                             or WATCH_DEFAULT_INTERVAL)
        except (TypeError, ValueError):
            interval = WATCH_DEFAULT_INTERVAL
        watch_loop(None, push_only, pull_only, dry_run, interval, once,
                   as_json)
        return
    if not raw_host:
        print(f"{RED}Error: missing target host (see: remote auto-sync --help){RESET}",
              file=sys.stderr)
        sys.exit(2)
    host = resolve_host_best_effort(raw_host)
    if is_self_host(host) or is_self_host(raw_host):
        print(f"{RED}Error: refusing to sync auto state with self ({raw_host}).{RESET}",
              file=sys.stderr)
        sys.exit(2)
    push_only = bool(getattr(args, "push_only", False))
    pull_only = bool(getattr(args, "pull_only", False))
    dry_run = bool(getattr(args, "dry_run", False))
    transport = str(getattr(args, "transport", None) or "auto").lower()
    if transport not in ("auto", "mesh", "ssh"):
        transport = "auto"
    report = sync_with_peer(host, push_only, pull_only, dry_run,
                            transport=transport)
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(f"\n{BOLD}Auto-state sync with {CYAN}{host}{RESET}"
          f"{' (dry run)' if dry_run else ''} "
          f"[{report.get('transport', 'ssh')}]:")
    if report.get("error"):
        print(f"  {RED}{report['error']}{RESET}\n")
        sys.exit(1)
    for key, label in (("pulled", "Pulled"), ("pushed", "Pushed")):
        if key not in report:
            continue
        r = report[key]
        if r.get("error"):
            print(f"  {BOLD}{label}:{RESET} {RED}{r['error']}{RESET}")
            continue
        extra = ""
        if r.get("fallback"):
            extra = f" [{r['fallback']}: {r.get('fallback_reason', '')}]"
        print(f"  {BOLD}{label}:{RESET} {r.get('entries', 0)} entries "
              f"(cursor {r.get('cursor_from', '?')} -> {r.get('cursor_to', '?')}) | "
              f"+{r.get('inserted', 0)} ~{r.get('updated', 0)} "
              f"-{r.get('deleted', 0)} skip={r.get('skipped', 0)} "
              f"conflicts={r.get('conflicts', 0)}{extra}")
    print(f"  {DIM}Local toggle wins on conflict; replicas are visibility-only.{RESET}\n")


BOLD = "\033[1m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ""
CYAN = "\033[36m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ""
RED = "\033[31m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ""
GREEN = "\033[32m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ""
RESET = "\033[0m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ""
DIM = "\033[2m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ""
