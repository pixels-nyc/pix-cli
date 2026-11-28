#!/usr/bin/env python3
"""Fleet repo readiness for the `dev` hub CLI (`dev fleet`).

One-shot, read-only fan-out over the fleet: per node, is ~/pixos
present, which branch, dirty/clean (+count), and where does
`node/<host>` sit vs trunk. Local node runs the same probe
in-process; remotes run it over one SSH call each. Per-host failure
isolation: an unreachable node is a row, never an abort.

No new transports: discovery rides `remote.fleet_nodes`, SSH args
ride `remote.build_ssh_args` (multiplexed sweeps), and the probe
uses git/stdlib only so skewed nodes still answer.
"""

from __future__ import annotations

import getpass
import json
import os
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

PROBE_TIMEOUT = 15
FANOUT_WORKERS = 8

__all__ = [
    "PROBE_TIMEOUT",
    "FANOUT_WORKERS",
    "self_host",
    "fleet_hosts",
    "probe_script",
    "run_probe_local",
    "run_probe_remote",
    "collect_fleet",
    "summarize_row",
]


def self_host() -> str:
    """Short hostname of this machine."""
    try:
        return socket.gethostname().split(".")[0] or "local"
    except Exception:
        return "local"


def _remote_mod():
    from remote import remote as mod
    return mod


def fleet_hosts(hosts: Optional[List[Dict[str, Any]]] = None,
                discover: Optional[Callable[[], List[Dict[str, Any]]]] = None,
                ) -> List[str]:
    """Sorted fleet node aliases, self excluded (plan slice A).

    Prefers `remote.fleet_nodes` (inventory + pinned workstations);
    falls back to raw discovery hostnames when the fleet filter is
    unavailable. `discover` injects the discovery seam for tests.
    """
    if discover is not None:
        found = discover()
    else:
        try:
            found = _remote_mod().fleet_nodes()
        except Exception:
            try:
                found = _remote_mod().discover_hosts(refresh_cache=False)
            except Exception:
                return []
    me = self_host().lower()
    names = []
    for h in found or []:
        name = str((h or {}).get("hostname", "") or "").strip()
        if not name or name.lower() == me:
            continue
        names.append(name)
    return sorted(set(names), key=str.lower)


def probe_script(repo: str = "~/pixos", node: str = "",
                 trunk: str = "main") -> str:
    """Stdlib-only python probe: repo state as one JSON line.

    Prints {"ok", "branch", "dirty_count", "lane_ahead", "lane_behind",
    "lane", "trunk", "jj_binary", "jj_colocated", "sweeper",
    "merge_conflicts", "trunk_tip", "trunk_age_days", "conflicts"};
    ok=False carries "error". Git-only, no pixos imports, so any
    checkout vintage answers. The jj leg mirrors find_jj semantics
    (PATH or ~/.local/bin/jj) plus .jj colocation of the repo. The
    sweeper leg reports the git-plus-auto.timer user unit
    (active/enabled). The merge leg counts `git merge-tree`
    conflict markers for lane-vs-trunk (-1 when uncomputable); it
    never touches the worktree. The conflicts leg lists local
    `conflict/*` rescue branches with committer age; unreviewed
    parked work stays visible instead of rotting silently.
    """
    return (
        "import json,os,shutil,subprocess,time\n"
        f"REPO=os.path.expanduser({repo!r})\n"
        f"NODE={node!r}\n"
        f"TRUNK={trunk!r}\n"
        "out={'ok':False,'branch':'','dirty_count':0,'lane_ahead':0,"
        "'lane_behind':0,'lane':'','trunk':TRUNK,"
        "'jj_binary':False,'jj_colocated':False,"
        "'sweeper':{'active':False,'enabled':False},"
        "'merge_conflicts':-1,'trunk_tip':'','trunk_age_days':-1,"
        "'conflicts':[],'conflicts_total':0,'conflicts_oldest':-1}\n"
        "def git(*a):\n"
        " p=subprocess.run(['git','-C',REPO]+list(a),capture_output=True,"
        "text=True,timeout=10)\n"
        " return p.returncode,p.stdout.strip()\n"
        "try:\n"
        " rc,_=git('rev-parse','--is-inside-work-tree')\n"
        " if rc!=0:\n"
        "  out['error']='not a git checkout: '+REPO\n"
        "  print(json.dumps(out));raise SystemExit\n"
        " _,out['branch']=git('branch','--show-current')\n"
        " if not out['branch']:\n"
        "  _,sha=git('rev-parse','--short','HEAD')\n"
        "  out['branch']='detached@'+sha if sha else 'detached'\n"
        " rc,porc=git('status','--porcelain=v1')\n"
        " out['dirty_count']=len([l for l in porc.splitlines() if l.strip()]) if rc==0 else -1\n"
        " lane='node/'+NODE\n"
        " out['lane']=lane\n"
        " rc,tip=git('rev-parse','--verify','--quiet','refs/heads/'+lane)\n"
        " rc2,base=git('rev-parse','--verify','--quiet','refs/heads/'+TRUNK)\n"
        " if tip and base:\n"
        "  _,ab=git('rev-list','--left-right','--count',tip+'...'+base)\n"
        "  parts=ab.split()\n"
        "  if len(parts)==2:\n"
        "   out['lane_ahead']=int(parts[0]);out['lane_behind']=int(parts[1])\n"
        " try:\n"
        "  out['jj_binary']=bool(shutil.which('jj')) or os.path.isfile(os.path.expanduser('~/.local/bin/jj'))\n"
        " except Exception:\n"
        "  out['jj_binary']=False\n"
        " try:\n"
        "  out['jj_colocated']=os.path.isdir(os.path.join(REPO,'.jj'))\n"
        " except Exception:\n"
        "  out['jj_colocated']=False\n"
        " try:\n"
        "  a=subprocess.run(['systemctl','--user','is-active','git-plus-auto.timer'],capture_output=True,text=True,timeout=10)\n"
        "  e=subprocess.run(['systemctl','--user','is-enabled','git-plus-auto.timer'],capture_output=True,text=True,timeout=10)\n"
        "  out['sweeper']={'active':a.stdout.strip()=='active','enabled':e.stdout.strip()=='enabled'}\n"
        " except Exception:\n"
        "  out['sweeper']={'active':False,'enabled':False}\n"
        " try:\n"
        "  _,_ts=git('log','-1','--format=%ct','refs/heads/'+TRUNK)\n"
        "  _,_sh=git('rev-parse','--short','refs/heads/'+TRUNK)\n"
        "  out['trunk_tip']=_sh\n"
        "  out['trunk_age_days']=max(0,int((time.time()-int(_ts))/86400)) if _ts.strip().isdigit() else -1\n"
        " except Exception:\n"
        "  pass\n"
        " try:\n"
        "  _ah=int(out.get('lane_ahead',0))\n"
        " except Exception:\n"
        "  _ah=0\n"
        " if _ah>0 and tip and base:\n"
        "  try:\n"
        "   _,_mb=git('merge-base',tip,base)\n"
        "   _mp=subprocess.run(['git','-C',REPO,'merge-tree',_mb,tip,base],capture_output=True,text=True,timeout=30)\n"
        "   out['merge_conflicts']=sum(1 for _l in (_mp.stdout or '').splitlines() if _l.lstrip('+ ').startswith('<<<<<<< ')) if _mp.returncode==0 and _mb else -1\n"
        "  except Exception:\n"
        "   out['merge_conflicts']=-1\n"
        " else:\n"
        "  out['merge_conflicts']=0\n"
        " try:\n"
        "  _,_cf=git('for-each-ref','--format=%(refname:short) %(committerdate:unix)','refs/heads/conflict/')\n"
        "  _now=int(time.time())\n"
        "  _rows=[]\n"
        "  for _ln in (_cf or '').splitlines():\n"
        "   _p=_ln.split()\n"
        "   if len(_p)!=2 or not _p[1].isdigit():continue\n"
        "   _rows.append({'branch':_p[0],'age_days':max(0,int((_now-int(_p[1]))/86400))})\n"
        "  _rows.sort(key=lambda _r:_r['age_days'])\n"
        "  out['conflicts_total']=len(_rows)\n"
        "  out['conflicts_oldest']=max([_r['age_days'] for _r in _rows],default=-1)\n"
        "  out['conflicts']=_rows[:10]\n"
        " except Exception:\n"
        "  out['conflicts_total']=0\n"
        "  out['conflicts_oldest']=-1\n"
        "  out['conflicts']=[]\n"
        " out['ok']=True\n"
        "except SystemExit:\n"
        " raise\n"
        "except Exception as e:\n"
        " out['error']=str(e)[:160]\n"
        "print(json.dumps(out))\n"
    )


def _parse_probe(text: str) -> Dict[str, Any]:
    try:
        data = json.loads((text or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": "unparseable probe output"}
    return data if isinstance(data, dict) else {
        "ok": False, "error": "unparseable probe output"}


def run_probe_local(repo: Optional[str] = None, node: str = "",
                    trunk: str = "main",
                    runner=None) -> Dict[str, Any]:
    """Run the repo probe on this host. Never raises."""
    home = os.path.expanduser("~")
    repo_path = repo or os.path.join(home, "pixos")
    script = probe_script(repo=repo_path, node=node or self_host(),
                          trunk=trunk)
    run = runner or subprocess.run
    try:
        proc = run(["python3", "-c", script], capture_output=True,
                   text=True, timeout=PROBE_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "local probe timed out"}
    except OSError as e:
        return {"ok": False, "error": str(e)[:160]}
    if proc.returncode != 0 and not (proc.stdout or "").strip():
        err = (proc.stderr or "").strip().splitlines()
        return {"ok": False,
                "error": (err[-1] if err else "local probe failed")[:160]}
    return _parse_probe(proc.stdout)


def run_probe_remote(host: str, repo: str = "~/pixos", trunk: str = "main",
                     timeout: int = PROBE_TIMEOUT,
                     runner=None) -> Dict[str, Any]:
    """Run the repo probe on one fleet node over SSH. Never raises."""
    import base64
    script = probe_script(repo=repo, node=host, trunk=trunk)
    blob = base64.b64encode(script.encode("utf-8")).decode("ascii")
    remote_cmd = ("python3 -c \"import base64;"
                  f"exec(base64.b64decode('{blob}').decode('utf-8'))\"")
    try:
        argv = _remote_mod().build_ssh_args(host, remote_cmd,
                                           multiplex=True)
    except Exception:
        argv = ["ssh", "-T", "-o", "BatchMode=yes",
               "-o", "ConnectTimeout=10",
               "-o", "StrictHostKeyChecking=accept-new", host, remote_cmd]
    run = runner or subprocess.run
    try:
        proc = run(argv, capture_output=True, text=True,
                   timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"ssh to {host} timed out"}
    except OSError as e:
        return {"ok": False, "error": str(e)[:160]}
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        hint = err[-1] if err else f"ssh to {host} failed"
        if "Could not resolve" in hint or "Connection timed out" in hint:
            hint = f"unreachable: {host}"
        if "Permission denied" in hint or "password" in hint.lower():
            hint = f"ssh auth failed: {host}"
        return {"ok": False, "error": hint[:160]}
    return _parse_probe(proc.stdout)


def summarize_row(host: str, probe: Dict[str, Any],
                  local: bool = False) -> Dict[str, Any]:
    """One fleet row: reachability, branch, dirt, lane position, jj."""
    row: Dict[str, Any] = {"node": host, "local": local,
                           "reachable": bool(probe.get("ok"))}
    if not probe.get("ok"):
        row["error"] = probe.get("error", "probe failed")
        return row
    dirty = probe.get("dirty_count", 0)
    row["branch"] = probe.get("branch", "")
    row["dirty"] = bool(dirty and dirty > 0)
    row["dirty_count"] = dirty
    row["lane"] = probe.get("lane", "")
    row["lane_ahead"] = probe.get("lane_ahead", 0)
    row["lane_behind"] = probe.get("lane_behind", 0)
    row["trunk"] = probe.get("trunk", "main")
    row["jj_binary"] = bool(probe.get("jj_binary", False))
    row["jj_colocated"] = bool(probe.get("jj_colocated", False))
    sweep = probe.get("sweeper") or {}
    row["sweeper_active"] = bool(sweep.get("active", False))
    row["sweeper_enabled"] = bool(sweep.get("enabled", False))
    try:
        row["merge_conflicts"] = int(probe.get("merge_conflicts", -1))
    except (TypeError, ValueError):
        row["merge_conflicts"] = -1
    row["trunk_tip"] = probe.get("trunk_tip", "") or ""
    try:
        row["trunk_age_days"] = int(probe.get("trunk_age_days", -1))
    except (TypeError, ValueError):
        row["trunk_age_days"] = -1
    conflicts = []
    for entry in probe.get("conflicts") or []:
        if not isinstance(entry, dict):
            continue
        try:
            age = int(entry.get("age_days", -1))
        except (TypeError, ValueError):
            age = -1
        conflicts.append({"branch": str(entry.get("branch", "")),
                          "age_days": age})
    row["conflicts"] = conflicts
    try:
        total = int(probe.get("conflicts_total", len(conflicts)))
    except (TypeError, ValueError):
        total = len(conflicts)
    row["conflicts_total"] = max(total, len(conflicts))
    try:
        oldest = int(probe.get("conflicts_oldest", -1))
    except (TypeError, ValueError):
        oldest = -1
    if oldest < 0 and conflicts:
        oldest = max(c["age_days"] for c in conflicts)
    row["conflicts_oldest"] = oldest
    return row


def jj_status(row: Dict[str, Any]) -> str:
    """Compact jj readiness: ok | no-bin | no-coloc."""
    if not row.get("jj_binary"):
        return "no-bin"
    if not row.get("jj_colocated"):
        return "no-coloc"
    return "ok"


def sweeper_status(row: Dict[str, Any]) -> str:
    """Compact sweeper-timer state: on | off | on?."""
    if row.get("sweeper_active") and row.get("sweeper_enabled"):
        return "on"
    if not row.get("sweeper_active") and not row.get("sweeper_enabled"):
        return "off"
    return "on?"


def conflict_status(row: Dict[str, Any]) -> str:
    """Compact rescue-branch state: - | N | N!Md.

    `-`: no local conflict/* branches. `N`: N parked branches, all
    fresh (<7d). `N!Md`: N parked, oldest is M days — needs review.
    Count/oldest come from the probe totals (the branch list itself
    is capped at 10), with fallback to the visible list.
    """
    total = row.get("conflicts_total")
    if total is None:
        total = len(row.get("conflicts") or [])
    if not total:
        return "-"
    oldest = row.get("conflicts_oldest", -1)
    if oldest is None or oldest < 0:
        visible = row.get("conflicts") or []
        oldest = max([c.get("age_days", 0) or 0 for c in visible],
                     default=0)
    if oldest >= 7:
        return f"{total}!{oldest}d"
    return str(total)


def merge_status(row: Dict[str, Any]) -> str:
    """Compact lane mergeability: clean | ~N | ? | merged.

    merged: lane has nothing unique (ahead=0). clean: fast-forward
    or trivially mergeable (0 conflicts). ~N: N conflict hunks need
    judgment. ?: merge-tree uncomputable (old git, missing refs).
    Lanes behind a stale local trunk still report honestly: the
    count is vs the node's own trunk tip (see trunk_age_days).
    """
    ahead = row.get("lane_ahead", 0) or 0
    conflicts = row.get("merge_conflicts", -1)
    if ahead == 0:
        return "merged"
    if conflicts is None or conflicts < 0:
        return "?"
    if conflicts == 0:
        return "clean"
    return f"~{conflicts}"


def collect_fleet(hosts: Optional[List[str]] = None,
                  trunk: str = "main",
                  timeout: int = PROBE_TIMEOUT,
                  include_self: bool = True,
                  discover=None,
                  local_runner=None,
                  remote_runner=None,
                  max_workers: int = FANOUT_WORKERS,
                  ) -> Dict[str, Any]:
    """Fan-out probe: local row + one row per fleet node.

    `hosts` overrides discovery; runners inject the SSH/local seams
    for tests. Always returns {"nodes": [...]} sorted self-first.
    """
    me = self_host()
    targets = list(hosts) if hosts is not None else fleet_hosts(
        discover=discover)
    targets = [t for t in targets if t.lower() != me.lower()]
    rows: List[Dict[str, Any]] = []
    if include_self:
        rows.append(summarize_row(
            me, run_probe_local(node=me, trunk=trunk,
                                runner=local_runner),
            local=True))
    if not targets:
        return {"nodes": rows}

    def _one(host: str) -> Dict[str, Any]:
        return summarize_row(
            host, run_probe_remote(host, trunk=trunk, timeout=timeout,
                                   runner=remote_runner))

    workers = max(1, min(int(max_workers or 1), len(targets)))
    if workers == 1:
        rows.extend(_one(h) for h in targets)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for row in pool.map(_one, targets):
                rows.append(row)
    return {"nodes": rows}
