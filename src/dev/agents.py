#!/usr/bin/env python3
"""Cross-node agent overview for the `dev` hub CLI (`dev agents`).

Local leg reads the run ledger in-process (same store behind
`agent runs --live`); remote legs run `agent runs --live --json`
over one SSH call each. Rows carry `@node` badges matching the
tasks-TUI Agents tab convention. Read-only, per-host isolated.
"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

from dev.fleet import fleet_hosts, self_host

AGENTS_TIMEOUT = 15

__all__ = [
    "AGENTS_TIMEOUT",
    "local_runs",
    "fetch_remote_runs",
    "collect_agents",
]


def local_runs(status: str = "running",
               reader: Optional[Callable[..., List[Dict[str, Any]]]] = None,
               ) -> List[Dict[str, Any]]:
    """Live runs on this host via the run ledger. Never raises."""
    try:
        if reader is None:
            from common.run_ledger import list_runs as reader
        rows = reader(status=status if status != "all" else None,
                      limit=200)
    except Exception:
        return []
    return [dict(r) for r in (rows or []) if isinstance(r, dict)]


def _remote_runs_cmd(status: str) -> str:
    base = "agent runs --json"
    if status == "running":
        return base + " --live"
    if status == "history":
        return base + " --history"
    return base


def fetch_remote_runs(hosts: List[str], status: str = "running",
                      timeout: int = AGENTS_TIMEOUT,
                      runner=None) -> Dict[str, Dict[str, Any]]:
    """Per-host runs over SSH (never raises, never aborts).

    Returns {host: {"runs": [...]|None, "error": str|None}}. Tests
    inject `runner`.
    """
    try:
        from remote import remote as remote_mod
        build = remote_mod.build_ssh_args
    except Exception:
        build = None

    def _one(host: str) -> Dict[str, Any]:
        cmd = _remote_runs_cmd(status)
        argv = None
        if build is not None:
            try:
                argv = build(host, cmd, multiplex=True)
            except Exception:
                argv = None
        if argv is None:
            argv = ["ssh", "-T", "-o", "BatchMode=yes",
                   "-o", "ConnectTimeout=10",
                   "-o", "StrictHostKeyChecking=accept-new", host, cmd]
        run = runner or subprocess.run
        try:
            proc = run(argv, capture_output=True, text=True,
                       timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return {"runs": None, "error": f"ssh to {host} timed out"}
        except OSError as e:
            return {"runs": None, "error": str(e)[:120]}
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            hint = err[-1] if err else f"ssh to {host} failed"
            if "Could not resolve" in hint or \
                    "Connection timed out" in hint:
                hint = f"unreachable: {host}"
            if "Permission denied" in hint:
                hint = f"ssh auth failed: {host}"
            return {"runs": None, "error": hint[:120]}
        try:
            data = json.loads(proc.stdout or "[]")
        except ValueError:
            return {"runs": None, "error": "unparseable runs output"}
        if not isinstance(data, list):
            return {"runs": None, "error": "unparseable runs output"}
        return {"runs": [r for r in data if isinstance(r, dict)],
                "error": None}

    out: Dict[str, Dict[str, Any]] = {}
    if not hosts:
        return out
    if len(hosts) == 1:
        out[hosts[0]] = _one(hosts[0])
        return out
    with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as pool:
        for host, res in zip(hosts, pool.map(_one, hosts)):
            out[host] = res
    return out


def _badge(row: Dict[str, Any], node: str, local: bool) -> Dict[str, Any]:
    """Slim display row with @node badge (tasks-TUI convention)."""
    run_id = (row.get("run_id") or row.get("id") or
              row.get("session_name") or "?")
    return {
        "run": run_id,
        "badge": f"{run_id}@{node}" if not local else str(run_id),
        "node": node,
        "local": local,
        "state": row.get("state") or row.get("status") or "",
        "harness": row.get("harness") or "",
        "hat": row.get("hat") or "",
        "task": row.get("task_id") or "",
    }


def collect_agents(hosts: Optional[List[str]] = None,
                   status: str = "running",
                   timeout: int = AGENTS_TIMEOUT,
                   include_self: bool = True,
                   discover=None,
                   reader=None,
                   runner=None) -> Dict[str, Any]:
    """Local + remote agent rows, self-first. Always {"agents": [...]}."""
    me = self_host()
    targets = list(hosts) if hosts is not None else fleet_hosts(
        discover=discover)
    targets = [t for t in targets if t.lower() != me.lower()]
    rows: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}
    if include_self:
        for row in local_runs(status=status, reader=reader):
            rows.append(_badge(row, me, True))
    if targets:
        fetched = fetch_remote_runs(targets, status=status,
                                    timeout=timeout, runner=runner)
        for host in targets:
            got = fetched.get(host, {})
            if got.get("runs") is None:
                errors[host] = got.get("error") or "unknown error"
                continue
            for row in got["runs"]:
                rows.append(_badge(row, host, False))
    return {"agents": rows, "errors": errors}
