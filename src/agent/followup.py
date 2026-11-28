#!/usr/bin/env python3
"""
followup.py — Post-Promotion Privilege Governance & Follow-up Engine for PiX OS.

Governs agent permissions and execution context after worktree promotion:
- READ-ONLY: Default post-promotion state. Safe for tests, inspections, and reviews.
- READ-WRITE: Elevated write lease (default 300s TTL). Optimistic concurrency with warnings.
- SPAWN-ONLY: Blocks direct trunk mutation; forces branching via 'agent work start'.

Also provides lifecycle conclusion ('followup done') which cleans up symlink bridges
and claims without terminating the agent's tmux session.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure CLI src is in path
CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common import workspaces as ws
from subject.subject import get_subject_registry

# Terminal styling
USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
CYAN = "\033[96m" if USE_COLOR else ""
GREEN = "\033[92m" if USE_COLOR else ""
YELLOW = "\033[93m" if USE_COLOR else ""
RED = "\033[91m" if USE_COLOR else ""
MAGENTA = "\033[95m" if USE_COLOR else ""
BOLD = "\033[1m" if USE_COLOR else ""
DIM = "\033[2m" if USE_COLOR else ""
RESET = "\033[0m" if USE_COLOR else ""


def followup_status(session: Optional[str] = None, path: Optional[str] = None) -> Dict[str, Any]:
    """Retrieve full status of the current or specified session's followup claim."""
    me = ws.session_identity(session)
    claim = ws.get_followup_claim(session=me, path=path)
    all_followups = ws.list_followup_claims(path=path, prune=False)
    
    co_tenants = [
        f for f in all_followups
        if f.get("session") != me and f.get("state") != "dead"
    ]
    
    return {
        "success": True,
        "session": me,
        "claim": claim,
        "co_tenants": co_tenants,
        "has_claim": claim is not None,
    }


def followup_read(session: Optional[str] = None, path: Optional[str] = None) -> Dict[str, Any]:
    """Demote session back to read-only mode, relinquishing any write lease."""
    me = ws.session_identity(session)
    claim = ws.get_followup_claim(session=me, path=path)
    target = (claim.get("path") if claim else None) or ws.resolve_claim_path(path)
    
    updated = ws.set_followup_claim(
        path=target,
        session=me,
        privilege="read-only",
        lease_sec=None,
        force=True,
    )
    return {
        "success": True,
        "session": me,
        "privilege": "read-only",
        "detail": f"Session '{me}' demoted to READ-ONLY on {target}",
        "claim": updated,
    }


def followup_write(
    subject_or_path: Optional[str] = None,
    session: Optional[str] = None,
    path: Optional[str] = None,
    ttl: float = 300.0,
    force: bool = False,
) -> Dict[str, Any]:
    """Elevate session to read-write mode for specified subject or scope."""
    me = ws.session_identity(session)
    claim = ws.get_followup_claim(session=me, path=path)
    target = (claim.get("path") if claim else None) or ws.resolve_claim_path(path)

    subject_name: Optional[str] = None
    scoped_paths: List[str] = []

    if subject_or_path:
        spec = subject_or_path.strip()
        reg = get_subject_registry(Path(target))
        resolved = reg.resolve(spec, include_pragmas=False)
        if resolved.names:
            subject_name = resolved.names[0]
            scoped_paths = resolved.paths
        elif resolved.paths:
            scoped_paths = resolved.paths
        else:
            # Direct path or token
            scoped_paths = [spec]

    updated = ws.set_followup_claim(
        path=target,
        session=me,
        privilege="read-write",
        subject=subject_name,
        scoped_paths=scoped_paths,
        lease_sec=ttl,
        force=force,
    )

    concurrent_writers = updated.get("concurrent_writers", [])

    return {
        "success": True,
        "session": me,
        "privilege": "read-write",
        "ttl": ttl,
        "subject": subject_name,
        "scoped_paths": scoped_paths,
        "concurrent_writers": concurrent_writers,
        "claim": updated,
    }


def followup_spawn_only(session: Optional[str] = None, path: Optional[str] = None) -> Dict[str, Any]:
    """Set session into spawn-only tier (blocks trunk mutation, forces branching)."""
    me = ws.session_identity(session)
    claim = ws.get_followup_claim(session=me, path=path)
    target = (claim.get("path") if claim else None) or ws.resolve_claim_path(path)

    updated = ws.set_followup_claim(
        path=target,
        session=me,
        privilege="spawn-only",
        lease_sec=None,
        force=True,
    )
    return {
        "success": True,
        "session": me,
        "privilege": "spawn-only",
        "detail": f"Session '{me}' restricted to SPAWN-ONLY on {target}",
        "claim": updated,
    }


def followup_spawn(
    slug: str,
    hat: Optional[str] = None,
    subject: Optional[str] = None,
) -> Dict[str, Any]:
    """Spawn an isolated child worktree from followup context."""
    from agent.agent import work_start
    res = work_start(slug=slug, hat=hat, subject=subject)
    return {
        "success": res.get("success", False),
        "slug": slug,
        "worktree": res.get("path"),
        "branch": res.get("branch"),
        "detail": res.get("detail", ""),
    }


def followup_done(session: Optional[str] = None, path: Optional[str] = None) -> Dict[str, Any]:
    """Conclude follow-up phase: unlinks symlink bridge and releases claim without terminating session."""
    me = ws.session_identity(session)
    rel = ws.release_followup_claim(session=me, path=path, unlink_bridge=True)
    return {
        "success": True,
        "session": me,
        "released": rel.get("released", False),
        "symlink_bridge_unlinked": rel.get("symlink_bridge_unlinked", False),
        "detail": f"Follow-up concluded for '{me}'. Claim released and symlink bridge cleaned up.",
    }


def _format_status_view(data: Dict[str, Any]) -> str:
    me = data.get("session")
    claim = data.get("claim")
    co_tenants = data.get("co_tenants", [])

    lines = [
        f"{BOLD}PiX OS Follow-up Status{RESET}",
        f"  Session:         {CYAN}{me}{RESET}",
    ]

    if not claim:
        lines.append(f"  Claim:           {DIM}(no active followup claim){RESET}")
        return "\n".join(lines)

    priv = claim.get("privilege", "read-only")
    if priv == "read-write":
        priv_badge = f"{GREEN}{BOLD}READ-WRITE{RESET}"
    elif priv == "spawn-only":
        priv_badge = f"{MAGENTA}{BOLD}SPAWN-ONLY{RESET}"
    else:
        priv_badge = f"{CYAN}{BOLD}READ-ONLY{RESET}"

    lines.append(f"  Privilege Tier:  {priv_badge}")
    lines.append(f"  Target Path:     {claim.get('path')}")

    exp = claim.get("lease_expires_at")
    if exp:
        rem = int(float(exp) - time.time())
        if rem > 0:
            lines.append(f"  Lease TTL:       {YELLOW}{rem}s remaining{RESET} (expires in {rem // 60}m {rem % 60}s)")
        else:
            lines.append(f"  Lease TTL:       {RED}EXPIRED{RESET} (demoted to read-only)")
    else:
        lines.append(f"  Lease TTL:       {DIM}Persistent (until 'followup done'){RESET}")

    subj = claim.get("subject")
    if subj:
        lines.append(f"  Active Subject:  {BOLD}*{subj}{RESET}")
    hist_subj = claim.get("historical_subject")
    if hist_subj:
        lines.append(f"  Historical Subj: {DIM}*{hist_subj}{RESET}")

    bridge = claim.get("symlink_bridge")
    if bridge:
        bridge_status = f"{GREEN}active{RESET}" if os.path.islink(bridge) else f"{RED}missing/broken{RESET}"
        lines.append(f"  Symlink Bridge:  {bridge} ({bridge_status})")

    scoped = claim.get("scoped_paths", [])
    if scoped:
        lines.append(f"  Scoped Paths:    {', '.join(scoped[:5])}{' ...' if len(scoped) > 5 else ''}")

    if co_tenants:
        lines.append(f"\n{BOLD}Co-Tenants on Live Checkout:{RESET}")
        for ct in co_tenants:
            c_priv = ct.get("privilege", "read-only")
            lines.append(f"  • {BOLD}{ct.get('session')}{RESET} [{c_priv}] (PID: {ct.get('pid')}, Hat: {ct.get('hat') or 'none'})")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        prog="followup",
        description="PiX OS Post-Promotion Privilege Governance & Follow-up CLI",
    )
    sub = parser.add_subparsers(dest="action", help="Followup operations")

    # status
    p_status = sub.add_parser("status", help="Show current followup privilege status and co-tenants")
    p_status.add_argument("session", nargs="?", default=None, help="Optional session identity")
    p_status.add_argument("--json", action="store_true", help="Output JSON")

    # read
    p_read = sub.add_parser("read", help="Demote to read-only mode")
    p_read.add_argument("session", nargs="?", default=None, help="Optional session identity")
    p_read.add_argument("--json", action="store_true", help="Output JSON")

    # write
    p_write = sub.add_parser("write", help="Elevate to read-write mode (default 300s TTL)")
    p_write.add_argument("subject_or_path", nargs="?", default=None, help="Subject name (e.g. 'tui') or scoped path")
    p_write.add_argument("--ttl", type=float, default=300.0, help="Lease TTL in seconds (default: 300)")
    p_write.add_argument("--force", action="store_true", help="Force overwrite lease")
    p_write.add_argument("session", nargs="?", default=None, help="Optional session identity")
    p_write.add_argument("--json", action="store_true", help="Output JSON")

    # spawn-only
    p_spawn_only = sub.add_parser("spawn-only", help="Restrict session to spawn-only tier")
    p_spawn_only.add_argument("session", nargs="?", default=None, help="Optional session identity")
    p_spawn_only.add_argument("--json", action="store_true", help="Output JSON")

    # spawn
    p_spawn = sub.add_parser("spawn", help="Branch out to an isolated child worktree")
    p_spawn.add_argument("slug", help="Worktree slug for new branch")
    p_spawn.add_argument("--hat", default=None, help="Hat persona for worker")
    p_spawn.add_argument("--subject", default=None, help="Initial subject scope")
    p_spawn.add_argument("--json", action="store_true", help="Output JSON")

    # done
    p_done = sub.add_parser("done", help="Conclude follow-up phase, release claim and unlink bridge")
    p_done.add_argument("session", nargs="?", default=None, help="Optional session identity")
    p_done.add_argument("--json", action="store_true", help="Output JSON")

    # restore
    p_restore = sub.add_parser("restore", help="Restore failed/archived work order by subject, title, or ID")
    p_restore.add_argument("target", help="Subject, title, work order ID, or slug")
    p_restore.add_argument("--hat", default="debugger", help="Hat persona for worker (default: debugger)")
    p_restore.add_argument("--no-window", action="store_true", help="Do not launch interactive terminal")
    p_restore.add_argument("--json", action="store_true", help="Output JSON")

    # launch / attach (cross-machine LaunchSpec & remote tmux attach)
    p_launch = sub.add_parser("launch", help="Attach or relaunch a run_id / conversation_id across nodes")
    p_launch.add_argument("target", help="run_id or conversation_id")
    p_launch.add_argument("--node", default=None, help="Target node override")
    p_launch.add_argument("--attach", action="store_true", help="Attach to existing local/remote tmux session")
    p_launch.add_argument("--dry-run", action="store_true", help="Preview resolved LaunchSpec without executing")
    p_launch.add_argument("--json", action="store_true", help="Output resolved ledger row as JSON")

    args = parser.parse_args()
    action = args.action or "status"

    if action == "status":
        res = followup_status(session=getattr(args, "session", None))
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(_format_status_view(res))
    elif action == "read":
        res = followup_read(session=getattr(args, "session", None))
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"{GREEN}✓{RESET} {res['detail']}")
    elif action == "write":
        res = followup_write(
            subject_or_path=getattr(args, "subject_or_path", None),
            session=getattr(args, "session", None),
            ttl=getattr(args, "ttl", 300.0),
            force=getattr(args, "force", False),
        )
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"{GREEN}✓{RESET} Elevated to {GREEN}{BOLD}READ-WRITE{RESET} (TTL: {res['ttl']}s)")
            if res.get("subject"):
                print(f"  Scoped Subject: *{res['subject']}")
            if res.get("concurrent_writers"):
                cw_list = ", ".join(res["concurrent_writers"])
                print(f"{YELLOW}⚠️  Warning: Concurrent read-write session(s) active on checkout: {cw_list}{RESET}")
                print(f"   Proceeding with optimistic concurrency (git+ auto split-commit attributes by scope).")
    elif action == "spawn-only":
        res = followup_spawn_only(session=getattr(args, "session", None))
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"{MAGENTA}✓{RESET} {res['detail']}")
    elif action == "spawn":
        res = followup_spawn(
            slug=args.slug,
            hat=getattr(args, "hat", None),
            subject=getattr(args, "subject", None),
        )
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            if res.get("success"):
                print(f"{GREEN}✓{RESET} Child worktree spawned at {res.get('worktree')}")
            else:
                print(f"{RED}✗{RESET} Spawn failed: {res.get('detail')}", file=sys.stderr)
                sys.exit(1)
    elif action == "done":
        res = followup_done(session=getattr(args, "session", None))
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            bridge_note = " (symlink bridge unlinked)" if res.get("symlink_bridge_unlinked") else ""
            print(f"{GREEN}✓{RESET} Follow-up concluded for session '{res['session']}'{bridge_note}. Tmux session preserved.")
    elif action == "restore":
        try:
            from wo.restore import restore_work_order
        except ImportError:
            from ..wo.restore import restore_work_order
        ok, res = restore_work_order(
            target=args.target,
            hat=getattr(args, "hat", "debugger"),
            interactive=not getattr(args, "no_window", False),
        )
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        elif ok:
            print(f"{GREEN}✓{RESET} Restored work order [{res['wo_id']}] to {res['worktree_path']} (Generation {res['generation']})")
        else:
            print(f"{RED}✗{RESET} Restoration failed: {res.get('error')}", file=sys.stderr)
            sys.exit(1)
    elif action == "launch":
        from common.launch_adapters import relaunch_or_attach_followup, resolve_followup_run
        if getattr(args, "json", False):
            row = resolve_followup_run(args.target, node=getattr(args, "node", None))
            print(json.dumps(row or {}, indent=2))
            sys.exit(0 if row else 1)
        sys.exit(relaunch_or_attach_followup(
            args.target,
            node=getattr(args, "node", None),
            attach_only=getattr(args, "attach", False),
            dry_run=getattr(args, "dry_run", False),
        ))


if __name__ == "__main__":
    main()
