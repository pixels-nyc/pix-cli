#!/usr/bin/env python3
"""
launch_adapters.py — Thin LaunchSpec adapters for PiX OS subsystem CLIs.

Bridges `spawn`, `tasks`, `calendar`, `notes`, `followup`, and `plan` onto the
unified `common.launch_package` engine and `common.run_ledger` without
duplicating launch or cross-machine logic across CLIs.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Dict, Optional

from common.launch_package import (
    LaunchSpec,
    execute_launch_spec,
    resolve_profile_defaults,
)
from common.run_ledger import (
    find_run_by_conversation,
    get_run,
    query_remote_run,
)


def from_spawn_plan(
    plan: Dict[str, Any],
    task_id: Optional[int] = None,
    session_name: str = "",
) -> LaunchSpec:
    """Compile a `spawn.py` plan dictionary into a canonical LaunchSpec."""
    files = [str(f) for f in (plan.get("files") or []) if f]
    spec = LaunchSpec(
        harness=str(plan.get("harness") or ""),
        prompt=str(plan.get("effective_prompt") or plan.get("raw_prompt") or ""),
        files=files,
        account=plan.get("account"),
        target_node=str(plan.get("target_node") or "local"),
        repo_dir=str(plan.get("repo_dir") or ""),
        worktree=str(plan.get("worktree") or ""),
        wt_slug=str(plan.get("wt_slug") or ""),
        profile_id=str(plan.get("profile_id") or "main"),
        origin_cli="spawn",
        origin_id=str(task_id) if task_id is not None else "",
        session_name=session_name,
        headless=not bool(plan.get("interactive", False)),
        metadata={
            "hat": plan.get("hat") or "developer",
            "workflow": plan.get("workflow") or "auto-solve",
            "magic": plan.get("magic") or "!goal",
            "git_plus_mode": plan.get("git_plus_mode") or "jj_stream",
        },
    )
    return resolve_profile_defaults(spec)


def from_task(
    task: Dict[str, Any],
    harness: Optional[str] = None,
    node: Optional[str] = None,
    account: Optional[str] = None,
) -> LaunchSpec:
    """Build or restore a LaunchSpec from a `tasks` record."""
    raw_spec = task.get("launch_spec")
    if isinstance(raw_spec, str) and raw_spec.strip():
        try:
            spec = LaunchSpec.from_json(raw_spec)
        except Exception:
            spec = LaunchSpec()
    elif isinstance(raw_spec, dict):
        spec = LaunchSpec.from_dict(raw_spec)
    else:
        spec = LaunchSpec()

    if harness:
        spec.harness = harness
    if node:
        spec.target_node = node
    if account:
        spec.account = account
    if not spec.prompt:
        title = str(task.get("title") or "").strip()
        desc = str(task.get("description") or "").strip()
        spec.prompt = f"{title}\n\n{desc}".strip() if desc else title
    spec.conversation_id = spec.conversation_id or str(task.get("conversation_id") or "")
    spec.profile_id = str(task.get("profile_id") or spec.profile_id or "main")
    spec.task_category = str(task.get("category") or spec.task_category or "")
    spec.origin_cli = "tasks"
    spec.origin_id = str(task.get("id") or spec.origin_id or "")
    return resolve_profile_defaults(spec)


def from_calendar_event(
    event: Dict[str, Any],
    node: Optional[str] = None,
    harness: Optional[str] = None,
) -> LaunchSpec:
    """Build or restore a LaunchSpec from a `calendar` event."""
    raw_spec = event.get("launch_spec")
    if isinstance(raw_spec, str) and raw_spec.strip():
        if raw_spec.strip().endswith(".pixlaunch.json") and os.path.isfile(os.path.expanduser(raw_spec.strip())):
            spec = LaunchSpec.load(raw_spec.strip())
        else:
            spec = LaunchSpec.from_json(raw_spec)
    elif isinstance(raw_spec, dict):
        spec = LaunchSpec.from_dict(raw_spec)
    else:
        spec = LaunchSpec()

    if harness:
        spec.harness = harness
    if node:
        spec.target_node = node
    if not spec.prompt:
        title = str(event.get("title") or "").strip()
        desc = str(event.get("description") or "").strip()
        spec.prompt = f"{title}\n\n{desc}".strip() if desc else title
    spec.origin_cli = "calendar"
    spec.origin_id = str(event.get("id") or spec.origin_id or "")
    spec.auto_launch = bool(event.get("auto_launch", spec.auto_launch))
    return resolve_profile_defaults(spec)


def from_note(
    note_path: str,
    title: str = "",
    mode: str = "solve",
    node: Optional[str] = None,
    harness: Optional[str] = None,
    account: Optional[str] = None,
    conversation_id: str = "",
) -> LaunchSpec:
    """Package a `notes` solve/grill/plan/goal invocation into a LaunchSpec."""
    spec = LaunchSpec(
        harness=harness or "",
        prompt=f"/{mode} {title or os.path.basename(note_path)}: {note_path}",
        files=[note_path] if note_path else [],
        account=account,
        conversation_id=conversation_id,
        target_node=node or "local",
        origin_cli="notes",
        origin_id=note_path,
        metadata={"mode": mode, "title": title},
    )
    return resolve_profile_defaults(spec)


def from_plan_step(
    project: str,
    step_title: str,
    prompt: str = "",
    step_id: str = "",
    node: Optional[str] = None,
    harness: Optional[str] = None,
    headless: bool = False,
) -> LaunchSpec:
    """Compile a `plan` step or milestone into a LaunchSpec."""
    spec = LaunchSpec(
        harness=harness or "",
        prompt=prompt or f"/plan [{project}] {step_title}",
        target_node=node or "local",
        origin_cli="plan",
        origin_id=step_id or f"{project}:{step_title[:40]}",
        headless=headless,
        metadata={"project": project, "step_title": step_title},
    )
    return resolve_profile_defaults(spec)


def resolve_followup_run(
    run_or_conv: str,
    node: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve a run row locally first, then query remote node's run_ledger if needed (D9)."""
    row = get_run(run_or_conv) or find_run_by_conversation(run_or_conv)
    if row:
        host = str(row.get("host") or "local")
        if host not in ("local", "localhost", "self", "127.0.0.1") and not row.get("conversation"):
            remote_row = query_remote_run(host, run_id=row.get("id"), conversation_id=run_or_conv)
            if remote_row:
                return remote_row
        return row
    if node and node not in ("local", "localhost", "self", "127.0.0.1"):
        return query_remote_run(node, run_id=run_or_conv, conversation_id=run_or_conv)
    return None


def relaunch_or_attach_followup(
    run_or_conv: str,
    node: Optional[str] = None,
    attach_only: bool = False,
    dry_run: bool = False,
) -> int:
    """Attach to an active local/remote tmux session or relaunch from its LaunchSpec."""
    row = resolve_followup_run(run_or_conv, node=node)
    if not row:
        return 1
    host = node or str(row.get("host") or "local")
    sock = str(row.get("socket_name") or row.get("harness") or "agy")
    sess = str(row.get("session_name") or "")

    if attach_only and sess:
        if host in ("local", "localhost", "self", "127.0.0.1"):
            from common.tmux_sockets import dedicated_socket_for
            sock_path = str(dedicated_socket_for(sock))
            return subprocess.run(["tmux", "-S", sock_path, "attach-session", "-t", sess]).returncode
        return subprocess.run(["ssh", "-t", host, f"tmux -S ~/.config/tmux/sockets/{sock} attach-session -t {sess}"]).returncode

    raw_spec = row.get("launch_spec")
    spec = LaunchSpec.from_json(raw_spec) if raw_spec else LaunchSpec(
        harness=row.get("harness") or "",
        account=row.get("account"),
        provider=row.get("provider") or "",
        conversation_id=row.get("conversation") or "",
        target_node=host,
        worktree=row.get("worktree") or "",
        wt_slug=row.get("wt_slug") or "",
        profile_id=row.get("profile_id") or "main",
        origin_cli="followup",
        origin_id=str(row.get("id") or run_or_conv),
    )
    return execute_launch_spec(spec, dry_run=dry_run)
