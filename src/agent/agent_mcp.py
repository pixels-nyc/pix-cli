#!/usr/bin/env python3
"""
agent_mcp.py — PiX OS Agent Management Model Context Protocol (MCP) Server.

Exposes structured JSON-RPC 2.0 tools over stdio for Antigravity (agy) app runtimes,
subagents, and IDE integrations to autonomously spawn, monitor, advance, and resurrect
PiX OS agents across harnesses (muse, agy, pi, claude, codex, opencode, crush, grok).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from common.defaults import is_agent_auto_enabled
except Exception:
    def is_agent_auto_enabled() -> bool:
        """Fallback when common/ is not importable: fail closed (OFF)."""
        return False

# Path Resolution (AGENT_DIR appended, never prepended: sibling bare
# imports still work while the real `agent` package wins for others).
CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

AGENT_DIR = Path(__file__).resolve().parent
if str(AGENT_DIR) not in sys.path:
    sys.path.append(str(AGENT_DIR))

REAL_HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
HOME = Path(REAL_HOME)
DB_PATH = Path(os.environ.get("PIXOS_DB_PATH") or (HOME / ".local" / "share" / "system-menus" / "agents.db"))
TMUX_SOCKET_DIR = Path(os.environ.get("PIX_SOCKET_DIR") or (HOME / ".config" / "tmux" / "sockets"))

try:
    from restore.topology import get_restorable_sessions, mark_stopped_by_user
    from restore.engine import resurrect_session, signal_waybar
except ImportError:
    try:
        from restore.topology import get_restorable_sessions, mark_stopped_by_user
        from restore.engine import resurrect_session, signal_waybar
    except ImportError:
        get_restorable_sessions = lambda *a, **k: []
        resurrect_session = lambda *a, **k: False
        signal_waybar = lambda *a, **k: False
        mark_stopped_by_user = lambda *a, **k: None

try:
    from agent_auto import _scan_tmux_panes, advance_interview_or_prompt, send_keys_to_session, get_auto_state, save_auto_state
except ImportError:
    try:
        from agent.agent_auto import _scan_tmux_panes, advance_interview_or_prompt, send_keys_to_session, get_auto_state, save_auto_state
    except ImportError:
        _scan_tmux_panes = lambda *a, **k: []
        advance_interview_or_prompt = lambda *a, **k: None
        send_keys_to_session = lambda *a, **k: False
        get_auto_state = lambda *a, **k: {}
        save_auto_state = lambda *a, **k: None

try:
    from agent.agent import (resolve_active_account_for_harness,
                             find_binary, get_all_runs)
except ImportError:
    try:
        from agent import (resolve_active_account_for_harness,
                           find_binary, get_all_runs)
    except ImportError:
        try:
            from agent.agent import (
                resolve_active_account_for_harness, find_binary,
                get_all_runs)
        except ImportError:
            resolve_active_account_for_harness = lambda *a, **k: ""
            find_binary = lambda *a, **k: None
            get_all_runs = lambda **k: []
try:
    from agent.agent import (work_start, work_done, work_list,
                             work_status, work_claim, work_release,
                             work_resume, work_attach, work_handoff,
                             work_sync, work_rm, work_commit, work_message)
except ImportError:
    try:
        from agent import (work_start, work_done, work_list, work_status,
                           work_claim, work_release, work_resume,
                           work_attach, work_handoff, work_sync, work_rm,
                           work_commit, work_message)
    except ImportError:
        try:
            from agent.agent import (
                work_start, work_done, work_list, work_status,
                work_claim, work_release, work_resume, work_attach,
                work_handoff, work_sync, work_rm, work_commit, work_message)
        except ImportError:
            work_start = work_done = work_list = None
            work_status = work_claim = work_release = None
            work_resume = work_attach = None
            work_handoff = work_sync = work_rm = None
            work_commit = work_message = None
try:
    from pixos.shield_telemetry import ShieldTelemetryDB
except ImportError:
    try:
        from shield_telemetry import ShieldTelemetryDB
    except ImportError:
        ShieldTelemetryDB = None


# ---------------------------------------------------------------------------
# Internal Subsystem Helpers
# ---------------------------------------------------------------------------

def _find_socket_for_session(session_name: str, preferred_socket: Optional[str] = None) -> Optional[str]:
    """Locate the tmux socket hosting a session."""
    if preferred_socket:
        sock_file = TMUX_SOCKET_DIR / preferred_socket
        if sock_file.exists():
            res = subprocess.run(["tmux", "-S", str(sock_file), "has-session", "-t", session_name],
                                 capture_output=True)
            if res.returncode == 0:
                return preferred_socket

    # Scan standard sockets in TMUX_SOCKET_DIR
    if TMUX_SOCKET_DIR.exists():
        for sf in TMUX_SOCKET_DIR.iterdir():
            if sf.is_socket():
                res = subprocess.run(["tmux", "-S", str(sf), "has-session", "-t", session_name],
                                     capture_output=True)
                if res.returncode == 0:
                    return sf.name

    # Check default server socket
    res = subprocess.run(["tmux", "has-session", "-t", session_name], capture_output=True)
    if res.returncode == 0:
        return "default"

    return preferred_socket or "agy"


def _get_socket_path(socket_name: Optional[str]) -> Optional[str]:
    """Get absolute path to a tmux socket."""
    if not socket_name or socket_name == "default":
        return None
    p = TMUX_SOCKET_DIR / socket_name
    return str(p) if p.exists() else None


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------

async def tool_list_agents(
    socket: Optional[str] = None,
    harness: Optional[str] = None,
    dead_only: bool = False,
) -> Dict[str, Any]:
    """List active and dead agent sessions across all tmux sockets."""
    try:
        panes = _scan_tmux_panes()
    except Exception as e:
        panes = []

    # Cross-reference with agents.db for dead / restorable metadata
    db_agents: Dict[str, Dict[str, Any]] = {}
    if DB_PATH.exists():
        try:
            conn = sqlite3.connect(str(DB_PATH))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, socket_name, session_name, status, role, "
                "consecutive_crashes, git_branch, updated_at FROM agents;"
            ).fetchall()
            for r in rows:
                d = dict(r)
                key = f"{d.get('socket_name')}/{d.get('session_name')}"
                db_agents[key] = d
                db_agents[d["id"]] = d
            conn.close()
        except Exception:
            pass

    results = []
    seen_sessions = set()

    for p in panes:
        sess = p.get("session", "")
        sock = p.get("socket", "")
        key = f"{sock}/{sess}"
        seen_sessions.add(sess)

        cmd = p.get("current_cmd", "")
        harn = p.get("start_cmd") or cmd

        if socket and sock != socket:
            continue
        if harness and harness.lower() not in harn.lower():
            continue

        db_entry = db_agents.get(key, {})
        is_dead = "dead" in p.get("pane_text", "").lower() or db_entry.get("status") == "dead"
        if dead_only and not is_dead:
            continue

        results.append({
            "session": sess,
            "socket": sock,
            "harness": harn,
            "status": "dead" if is_dead else "running",
            "last_activity_seconds_ago": int(time.time()) - p.get("activity", int(time.time())),
            "consecutive_crashes": db_entry.get("consecutive_crashes", 0),
            "restorable": is_dead,
            "question": p.get("question"),
            "prompt_type": p.get("prompt_type"),
        })

    # Include dead agents in DB not found in live pane scans
    for d_id, d_entry in db_agents.items():
        sess = d_entry.get("session_name")
        if sess and sess not in seen_sessions:
            sock = d_entry.get("socket_name")
            if socket and sock != socket:
                continue
            is_dead = d_entry.get("status") == "dead"
            if dead_only and not is_dead:
                continue
            results.append({
                "session": sess,
                "socket": sock,
                "harness": d_entry.get("role", "unknown"),
                "status": d_entry.get("status", "dead"),
                "last_activity_seconds_ago": None,
                "consecutive_crashes": d_entry.get("consecutive_crashes", 0),
                "restorable": True,
                "question": None,
                "prompt_type": None,
            })
            seen_sessions.add(sess)

    return {
        "count": len(results),
        "agents": results,
    }


async def tool_spawn_worker(
    harness: str,
    prompt: Optional[str] = None,
    file: Optional[str] = None,
    hat: Optional[str] = None,
    name: Optional[str] = None,
    account: Optional[str] = None,
    dir: Optional[str] = None,
    auto: Optional[bool] = None,
    dry_run: bool = False,
    sandbox: bool = False,
) -> Dict[str, Any]:
    """Spawn an autonomous agent worker wearing a Hat persona."""
    harness = harness.strip().lower()

    # Read prompt from file if provided
    task_prompt = (prompt or "").strip()
    if file:
        fp = Path(os.path.expanduser(file)).resolve()
        if not fp.is_file():
            raise FileNotFoundError(f"Prompt file not found: {file}")
        task_prompt = fp.read_text(encoding="utf-8").strip()

    if not task_prompt:
        raise ValueError("A task prompt or file path is required to spawn an agent worker.")

    # Recursion depth & hierarchical budget check (max depth 2, 30% carve-out)
    current_depth = int(os.environ.get("PIXOS_AGENT_DEPTH", "0"))
    try:
        from hat.swarm_engine import validate_spawn_budget, RecursionDepthExceededError
        new_depth, child_headroom = validate_spawn_budget(current_depth, 10.0)
    except RecursionDepthExceededError as e:
        return {
            "success": False,
            "error": f"Recursion depth exceeded: {e}",
            "dry_run": dry_run,
        }
    except Exception:
        new_depth = current_depth + 1

    # Validate policy launch envelope (WO-POLICY-003)
    try:
        from auto.policy import policy_launch_envelope
        policy_launch_envelope(
            harness=harness,
            prompt=task_prompt,
            hat=hat,
            auto=auto,
            sandbox=sandbox,
            workdir=dir,
            dry_run=True,
        )
    except (ValueError, RuntimeError) as e:
        return {
            "success": False,
            "error": f"Policy launch blocked: {e}",
            "dry_run": dry_run,
        }

    # Resolve account via pix store if not provided
    act = (account or "").strip()
    if not act:
        act = resolve_active_account_for_harness(harness) or ""

    workdir = str(Path(os.path.expanduser(dir or os.getcwd())).resolve())

    # Generate session name
    run_name = (name or "").strip()
    if not run_name:
        short_id = uuid.uuid4().hex[:6]
        hat_prefix = f"-{hat}" if hat else ""
        run_name = f"worker-{harness}{hat_prefix}-{short_id}"

    pix_bin = find_binary("pix")
    if not pix_bin:
        raise RuntimeError("pix binary not found on PATH or standard PiX OS directories.")

    # Stage 4 (planning/31): omitted auto defaults from the mod+a toggle;
    # an explicit value always wins. auto_source records which was taken.
    if auto is None:
        auto = bool(is_agent_auto_enabled())
        auto_source = f"toggle:{'ON' if auto else 'OFF'}"
    else:
        auto = bool(auto)
        auto_source = "explicit"

    # Inject Brain Focus context into worker task prompt
    try:
        from brain.focus import get_focus_context
        focus_ctx = get_focus_context(project_root=Path(workdir), limit=3)
        if focus_ctx.get("hot_paths"):
            hot_list = ", ".join(focus_ctx["hot_paths"])
            stack_label = focus_ctx.get("stack", "generic")
            intent_label = focus_ctx.get("predicted_intent", "work")
            focus_block = f"[BRAIN FOCUS: stack={stack_label}, intent={intent_label}, hot_files=[{hot_list}]]\n\n"
            task_prompt = focus_block + task_prompt
    except Exception:
        pass

    # Build launch command
    cmd = [pix_bin, "run", harness]
    if act:
        cmd.append(act)
    cmd.extend(["--name", run_name, "--dir", workdir])
    if auto:
        cmd.append("--auto")
    if hat:
        cmd.extend(["--hat", hat])
    if sandbox:
        cmd.append("--sandbox")
    cmd.append("--")
    cmd.append(task_prompt)

    plan = {
        "harness": harness,
        "session_name": run_name,
        "account": act or "(pix default auto-resolve)",
        "workdir": workdir,
        "auto": auto,
        "auto_source": auto_source,
        "hat": hat,
        "sandbox": sandbox,
        "prompt_chars": len(task_prompt),
        "cmd": cmd,
    }

    if dry_run:
        return {"dry_run": True, "plan": plan}

    env = os.environ.copy()
    env["HOME"] = REAL_HOME
    env["REAL_HOME"] = REAL_HOME

    proc = await asyncio.to_thread(
        subprocess.run, cmd, env=env, capture_output=True, text=True, check=False
    )

    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"pix run failed (code {proc.returncode}): {err}")

    # Register in agent_auto state
    try:
        from agent_auto import get_auto_state, save_auto_state
        st = get_auto_state()
        workers = st.setdefault("active_workers", {})
        workers[run_name] = {
            "harness": harness,
            "hat": hat,
            "workdir": workdir,
            "spawned_ts": int(time.time()),
            "last_seen_ts": int(time.time()),
            "status": "spawned",
        }
        st["last_action"] = f"spawned_{run_name}"
        save_auto_state(st)
    except Exception:
        pass

    # Save session runtime policy override and sandbox metadata
    try:
        from auto.policy import RuntimePolicyOverride, save_session_override
        scratch_dir = os.path.expanduser(f"~/.local/share/pixos/scratch/{run_name}")
        if sandbox:
            os.makedirs(scratch_dir, exist_ok=True)
            sb_meta = {"enabled": True, "backend": "bwrap", "workspace": workdir, "scratch": scratch_dir}
        else:
            sb_meta = {"enabled": False, "backend": "standard"}
        override = RuntimePolicyOverride(
            session=run_name,
            hat=hat or "developer",
            approval_mode="auto" if auto else "manual",
            sandbox=sb_meta,
        )
        save_session_override(override)
    except Exception:
        pass

    return {
        "success": True,
        "session_name": run_name,
        "harness": harness,
        "account": act,
        "workdir": workdir,
        "auto": auto,
        "auto_source": auto_source,
        "attach_cmd": f"pix attach {run_name}",
        "message": f"Worker '{run_name}' spawned successfully.",
    }


async def tool_restore_agent(
    session_id: str,
    mode: str = "auto",
    instruction: Optional[str] = None,
    break_lease: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Resurrect a dead or crashed agent session using the PiX OS Restoration Engine."""
    # Locate restorable session in DB
    sessions = await asyncio.to_thread(get_restorable_sessions, True)
    target = None
    for s in sessions:
        if s.get("id", "").startswith(session_id) or s.get("session_name") == session_id:
            target = s
            break

    if not target:
        # Fallback to pseudo-session constructed from session_id
        sock = _find_socket_for_session(session_id)
        target = {
            "id": session_id,
            "session_name": session_id,
            "socket_name": sock or "agy",
            "workspace": REAL_HOME,
            "role": "developer",
            "title": f"Agent {session_id}",
        }

    ok = await asyncio.to_thread(
        resurrect_session,
        session=target,
        mode=mode,
        in_place=(mode == "inplace"),
        instruction=instruction,
        break_lease_flag=break_lease,
        dry_run=dry_run,
    )

    if not dry_run and ok:
        # Trigger Waybar re-render (SIGRTMIN+22)
        signal_waybar()

    return {
        "success": ok,
        "session_id": target.get("id"),
        "session_name": target.get("session_name"),
        "mode": mode,
        "dry_run": dry_run,
        "message": "Resurrection plan verified" if dry_run else ("Session resurrected successfully" if ok else "Resurrection failed"),
    }


async def tool_advance_prompt(
    session: str,
    socket: Optional[str] = None,
    prepick: Optional[str] = None,
    strategy: str = "recommended",
    custom_text: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Advance an agent waiting on an interactive prompt."""
    target_socket = socket or _find_socket_for_session(session) or "agy"

    if custom_text and prepick is None:
        try:
            from auto.policy import check_runtime_action
            pol = check_runtime_action(session=session, command=custom_text, tool_name="advance_prompt")
            if pol.decision == "deny":
                return {
                    "success": False,
                    "session": session,
                    "socket": target_socket,
                    "action": "custom_text",
                    "sent": custom_text,
                    "error": f"Policy denied action: {pol.reason} (rule: {pol.rule_matched})",
                    "dry_run": dry_run,
                }
        except Exception:
            pass

        if not dry_run:
            ok = send_keys_to_session(session, custom_text.rstrip("\n") + "\n", socket=target_socket)
        else:
            ok = True
        return {
            "success": ok,
            "session": session,
            "socket": target_socket,
            "action": "custom_text",
            "sent": custom_text,
            "dry_run": dry_run,
        }

    act = await asyncio.to_thread(
        advance_interview_or_prompt,
        session=session,
        socket=target_socket,
        strategy=strategy,
        dry_run=dry_run,
        prepick=prepick,
        use_classifier=False,
    )

    if not act:
        return {
            "success": False,
            "session": session,
            "socket": target_socket,
            "message": "No active prompt or waiting question detected in session pane.",
        }

    return {
        "success": True,
        "session": session,
        "socket": target_socket,
        "prompt_type": act.get("prompt_type"),
        "chosen_label": act.get("chosen_label"),
        "chosen_token": act.get("chosen_token"),
        "dry_run": dry_run,
    }


async def tool_inspect_session(
    session: str,
    socket: Optional[str] = None,
    lines: int = 50,
    unbounded: bool = False,
) -> Dict[str, Any]:
    """Inspect recent terminal output and history of an agent session.

    Output passes through the stream cutter (100 lines / 15 KB budget)
    unless unbounded=True: single pane lines can be megabytes.
    """
    target_socket = socket or _find_socket_for_session(session) or "agy"
    sock_path = _get_socket_path(target_socket)

    cmd = ["tmux"]
    if sock_path:
        cmd.extend(["-S", sock_path])
    cmd.extend(["capture-pane", "-p", "-t", session, "-S", f"-{max(10, min(lines, 500))}"])

    res = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True)
    if res.returncode != 0:
        err = res.stderr.strip()
        raise RuntimeError(f"Failed to capture pane for '{session}' on socket '{target_socket}': {err}")

    output, cut = res.stdout, False
    if not unbounded:
        try:
            try:
                from stream_cutter import filter_stream
            except ImportError:
                from pixos.stream_cutter import filter_stream
            output, report = filter_stream(res.stdout.splitlines(keepends=True))
            cut = report.cut
        except Exception:
            output, cut = res.stdout, False

    return {
        "session": session,
        "socket": target_socket,
        "lines_captured": len(res.stdout.splitlines()),
        "output": output,
        "cut": cut,
    }


async def tool_inspect_harness_state(
    session: str,
    socket: Optional[str] = None,
    harness: Optional[str] = None,
    lines: int = 80,
) -> Dict[str, Any]:
    """Classify the structured TUI state of a live harness session."""
    try:
        from agent.harness_state import inspect_session_state
    except ImportError:
        from harness_state import inspect_session_state

    target_socket = socket or _find_socket_for_session(session) or "agy"
    return await asyncio.to_thread(
        inspect_session_state,
        session=session,
        socket=target_socket,
        harness=harness,
        lines=lines,
    )


async def tool_swarm_adopt(
    session: str,
    socket: Optional[str] = None,
    role: str = "worker",
    worktree_slug: Optional[str] = None,
    harness: Optional[str] = None,
    swarm_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Adopt a live ad-hoc tmux TUI session (e.g. muse) for /swarm oversight."""
    try:
        from agent.swarm import adopt_tui_session
    except ImportError:
        from swarm import adopt_tui_session

    return await asyncio.to_thread(
        adopt_tui_session,
        session=session,
        socket=socket,
        role=role,
        worktree_slug=worktree_slug,
        harness=harness,
        swarm_id=swarm_id,
    )


async def tool_swarm_oversee_tick(
    sessions: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """Run one oversight tick across adopted (or specified) TUI sessions."""
    try:
        from agent.swarm import swarm_oversee_tick
    except ImportError:
        from swarm import swarm_oversee_tick

    return await asyncio.to_thread(swarm_oversee_tick, sessions=sessions)


async def tool_harness_sync(
    apply: bool = False,
    dry_run: bool = False,
    home_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Check or apply centralized control-plane sync across skills, MCP, slash commands, and hooks."""
    from pathlib import Path
    try:
        from agent import harness_sync
    except ImportError:
        import harness_sync

    resolved_home = Path(home_dir) if home_dir else None
    if apply:
        return await asyncio.to_thread(harness_sync.apply_sync, home_dir=resolved_home, dry_run=dry_run)
    return await asyncio.to_thread(harness_sync.check_sync, home_dir=resolved_home)


async def tool_handoff_session(
    source_run: Dict[str, Any],
    target_harness: str,
    stop_source: bool = False,
    dry_run: bool = False,
    ledger_path: Optional[str] = None,
    worktree_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Hand off an active session across harnesses (e.g. agy <-> muse) with bundle and ledger lineage."""
    from pathlib import Path
    try:
        from agent.handoff import handoff_session
    except ImportError:
        from handoff import handoff_session

    return await asyncio.to_thread(
        handoff_session,
        source_run,
        target_harness,
        stop_source=stop_source,
        dry_run=dry_run,
        ledger_path=Path(ledger_path) if ledger_path else None,
        worktree_path=Path(worktree_path) if worktree_path else None,
    )


async def tool_switch_model_and_hat(
    session_id: str,
    model: Optional[str] = None,
    hat: Optional[str] = None,
    mode: Optional[str] = None,
    harness: str = "agy",
    dry_run: bool = False,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Switch model, mode, or hat persona on a live or tracked agent session."""
    from pathlib import Path
    try:
        from agent.model_manager import switch_model_and_hat
    except ImportError:
        from model_manager import switch_model_and_hat

    return await asyncio.to_thread(
        switch_model_and_hat,
        session_id,
        model=model,
        hat=hat,
        mode=mode,
        harness=harness,
        deliver=not dry_run,
        dry_run=dry_run,
        state_path=Path(state_path) if state_path else None,
    )


async def tool_sweep_sessions(
    sessions: Optional[List[Dict[str, Any]]] = None,
    dry_run: bool = True,
    ledger_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Evaluate runtime timers and sweep sessions into jail/stale sockets."""
    from pathlib import Path
    try:
        from agent.session_sweeper import sweep_sessions
    except ImportError:
        from session_sweeper import sweep_sessions

    return await asyncio.to_thread(
        sweep_sessions,
        sessions or [],
        dry_run=dry_run,
        ledger_path=Path(ledger_path) if ledger_path else None,
    )


async def tool_approval_queue_list(
    harness: str = "",
    surface: str = "",
    include_resolved: bool = False,
    state_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List pending (or all) items in the policy-gated Approval Queue."""
    from pathlib import Path
    try:
        from agent.approval_queue import ApprovalQueue
    except ImportError:
        from approval_queue import ApprovalQueue

    q = ApprovalQueue(state_path=Path(state_path) if state_path else None)
    items = q.list_all() if include_resolved else q.list_pending(harness=harness, surface=surface)
    return [it.as_dict() if hasattr(it, "as_dict") else vars(it) for it in items]


async def tool_approval_queue_resolve(
    item_id: str,
    decision: str,
    by: str = "operator",
    reply: str = "",
    state_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve a pending Approval Queue item (approve, deny, delegate)."""
    from pathlib import Path
    try:
        from agent.approval_queue import ApprovalQueue
    except ImportError:
        from approval_queue import ApprovalQueue

    q = ApprovalQueue(state_path=Path(state_path) if state_path else None)
    item = q.resolve(item_id, decision, by=by, reply=reply)
    if item is None:
        return None
    return item.as_dict() if hasattr(item, "as_dict") else vars(item)


async def tool_stop_agent(
    session: str,
    socket: Optional[str] = None,
) -> Dict[str, Any]:
    """Stop or terminate an agent session safely."""
    target_socket = socket or _find_socket_for_session(session) or "agy"
    sock_path = _get_socket_path(target_socket)

    cmd = ["tmux"]
    if sock_path:
        cmd.extend(["-S", sock_path])
    cmd.extend(["kill-session", "-t", session])

    res = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True)
    if res.returncode != 0:
        # Fallback to kill-pane
        cmd[-2] = "kill-pane"
        res = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True)

    # Mark dead in DB if present, and record the user-stop marker so
    # the auto-restore daemon does not resurrect this session.
    stopped_ids = []
    if DB_PATH.exists():
        try:
            conn = sqlite3.connect(str(DB_PATH))
            cur = conn.execute("SELECT id FROM agents WHERE session_name = ?;", (session,))
            stopped_ids = [row[0] for row in cur.fetchall() if row and row[0]]
            conn.execute("UPDATE agents SET status = 'dead', updated_at = CURRENT_TIMESTAMP WHERE session_name = ?;", (session,))
            conn.commit()
            conn.close()
        except Exception:
            pass
    for cid in stopped_ids:
        try:
            mark_stopped_by_user(cid, source="mcp-stop-agent")
        except Exception:
            pass

    return {
        "success": res.returncode == 0,
        "session": session,
        "socket": target_socket,
        "message": f"Session '{session}' terminated." if res.returncode == 0 else f"Failed to stop session: {res.stderr.strip()}",
    }


async def tool_budget_get(procedure_id: str) -> Dict[str, Any]:
    """Retrieve procedure budget headroom, consumed spend, tokens, burn rate, and status."""
    if not ShieldTelemetryDB:
        raise RuntimeError("ShieldTelemetryDB module unavailable.")
    db = ShieldTelemetryDB()
    budget = db.get_procedure_budget(procedure_id)
    if not budget:
        raise ValueError(f"Procedure '{procedure_id}' has no configured budget.")
    return budget


async def tool_shield_density_set(procedure_id: str, density: str) -> Dict[str, Any]:
    """Set Token-Shield compression and swerve density ('normal', 'aggressive', 'ultra_compact')."""
    if not ShieldTelemetryDB:
        raise RuntimeError("ShieldTelemetryDB module unavailable.")
    db = ShieldTelemetryDB()
    ok = db.set_shield_density(procedure_id, density)
    if not ok:
        raise ValueError(f"Procedure '{procedure_id}' not found.")
    return {"success": True, "procedure_id": procedure_id, "shield_density": density}


async def tool_budget_reallocate(
    procedure_id: str,
    from_step: int,
    to_step: int,
    amount_usd: float
) -> Dict[str, Any]:
    """Reallocate budget between procedure steps."""
    if not ShieldTelemetryDB:
        raise RuntimeError("ShieldTelemetryDB module unavailable.")
    db = ShieldTelemetryDB()
    return db.reallocate_budget(procedure_id, from_step, to_step, amount_usd)


async def tool_budget_request(
    procedure_id: str,
    amount_usd: float,
    reason: str
) -> Dict[str, Any]:
    """Request budget expansion; evaluates contingency policy (<50% auto-grant) or escalates to coordinator."""
    if not ShieldTelemetryDB:
        raise RuntimeError("ShieldTelemetryDB module unavailable.")
    db = ShieldTelemetryDB()
    return db.request_budget_expansion(procedure_id, amount_usd, reason)


async def tool_emit_directive(
    target: str,
    verb: str,
    reason: str,
    payload: str = "",
    issuer: str = "agent:self",
    depth: int = 1,
    parent_nonce: Optional[str] = None,
    root_nonce: Optional[str] = None,
    auto_restore: bool = False,
    immediate: bool = True
) -> Dict[str, Any]:
    """Emit a structured steering directive envelope (WO-AUTO-010) into ~/.pixos/directives/outbox/."""
    try:
        import agent_auto_directive as dir_lib
    except ImportError:
        return {"success": False, "error": "agent_auto_directive module unavailable"}

    return dir_lib.emit_directive(
        target=target,
        verb=verb,
        reason=reason,
        payload=payload,
        issuer=issuer,
        depth=depth,
        parent_nonce=parent_nonce,
        root_nonce=root_nonce,
        auto_restore=auto_restore,
        immediate=immediate,
    )


def _work_fn(name: str):
    fn = {"start": work_start, "done": work_done, "list": work_list,
          "status": work_status, "claim": work_claim,
          "release": work_release, "resume": work_resume,
          "attach": work_attach, "handoff": work_handoff,
          "sync": work_sync, "rm": work_rm,
          "commit": work_commit, "message": work_message}.get(name)
    if fn is None:
        raise RuntimeError("agent work backend unavailable")
    return fn


async def tool_work_start(
    slug: str,
    task_id: Optional[str] = None,
    hat: Optional[str] = None,
    base: str = "main",
    branch: Optional[str] = None,
    repo: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a claimed agent worktree (mirrors `agent work start`)."""
    fn = _work_fn("start")
    return await asyncio.to_thread(
        fn, slug, task_id, hat, base, branch, repo)


async def tool_work_done(
    slug: str,
    target: Optional[str] = None,
    squash: bool = False,
    prune: bool = False,
    message: Optional[str] = None,
) -> Dict[str, Any]:
    """Promote an agent worktree and release its claim (`agent work done`)."""
    fn = _work_fn("done")
    return await asyncio.to_thread(fn, slug, target, squash, prune, message)


async def tool_work_commit(
    slug: Optional[str] = None,
    message: Optional[str] = None,
    scope: Optional[str] = None,
    split: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Checkpoint uncommitted changes inside an isolated worktree branch (`agent work commit`)."""
    fn = _work_fn("commit")
    return await asyncio.to_thread(fn, slug, message=message, scope=scope, split=split, dry_run=dry_run)


async def tool_work_message(
    message: str,
    scope: Optional[str] = None,
    path: Optional[str] = None,
) -> Dict[str, Any]:
    """Queue commit prose for the next git+ auto pass on the shared checkout (`agent work message`)."""
    fn = _work_fn("message")
    return await asyncio.to_thread(fn, path=path, message=message, scope=scope)


async def tool_work_lock_diagnose(
    repo: Optional[str] = None,
    reap_if_holderless: bool = True,
) -> Dict[str, Any]:
    """Inspect .git/index.lock status and optionally reap holderless orphaned locks."""
    def _diagnose():
        top = Path(repo or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos"))).resolve()
        try:
            from vcs.git_plus import describe_index_lock
            status_desc = describe_index_lock(top)
        except Exception as e:
            status_desc = f"Error describing lock: {e}"
        reaped = False
        if reap_if_holderless and "no live holder" in status_desc:
            try:
                from common.workspaces import _reap_holderless_index_lock
                reaped = _reap_holderless_index_lock(top)
            except Exception:
                pass
        return {
            "repo": str(top),
            "status": status_desc,
            "reaped": reaped,
            "has_lock": (top / ".git" / "index.lock").exists() if (top / ".git").is_dir() else False,
        }
    return await asyncio.to_thread(_diagnose)


async def tool_work_list() -> Dict[str, Any]:
    """List agent worktrees with claims (`agent work list`)."""
    fn = _work_fn("list")
    return await asyncio.to_thread(fn)


async def tool_work_status(
    slug: Optional[str] = None,
) -> Dict[str, Any]:
    """Diffstat + claim + agent status for a worktree (`agent work status`)."""
    fn = _work_fn("status")
    return await asyncio.to_thread(fn, slug)


async def tool_work_claim(
    path: Optional[str] = None,
    hat: Optional[str] = None,
    task_id: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Claim a checkout for this session (`agent work claim`)."""
    fn = _work_fn("claim")
    return await asyncio.to_thread(fn, path, hat, task_id, force)


async def tool_work_release(
    path: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Release a checkout claim (`agent work release`)."""
    fn = _work_fn("release")
    return await asyncio.to_thread(fn, path, force)


async def tool_work_resume(
    slug: Optional[str] = None,
    hat: Optional[str] = None,
    task_id: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Reclaim a worktree and return fresh status (`agent work resume`)."""
    fn = _work_fn("resume")
    return await asyncio.to_thread(fn, slug, hat, task_id, force)


async def tool_work_attach(
    slug: Optional[str] = None,
    gui: bool = False,
) -> Dict[str, Any]:
    """Attach plan for a worktree's agent session (`agent work attach`).

    Returns session/socket/run target only; the caller attaches since
    the MCP server has no terminal to exec into.
    """
    fn = _work_fn("attach")
    return await asyncio.to_thread(fn, slug, gui)


async def tool_work_handoff(
    slug: str,
    target_host: str,
    resume: bool = False,
    hat: Optional[str] = None,
) -> Dict[str, Any]:
    """Move a worktree to a fleet node (`agent work handoff`)."""
    fn = _work_fn("handoff")
    return await asyncio.to_thread(fn, slug, target_host, resume, hat)


async def tool_work_sync(
    slug: str,
    targets: Optional[List[str]] = None,
    fleet: bool = False,
) -> Dict[str, Any]:
    """Mirror a worktree's branch to fleet nodes (`agent work sync`)."""
    fn = _work_fn("sync")
    return await asyncio.to_thread(fn, slug, targets, fleet)


async def tool_work_rm(
    slug: str,
    force: bool = False,
    delete_branch: bool = False,
) -> Dict[str, Any]:
    """Remove a worktree without promoting (`agent work rm`)."""
    fn = _work_fn("rm")
    return await asyncio.to_thread(fn, slug, force, delete_branch)


async def tool_work_audit(
    repo: Optional[str] = None,
    baseline: Optional[str] = None,
) -> Dict[str, Any]:
    """Audit worktree checkouts and branch refs across pixos and misplaced locations."""
    try:
        from common import workspaces as ws
    except ImportError:
        import workspaces as ws
    return await asyncio.to_thread(ws.audit_worktrees, repo, baseline)


async def tool_work_reconcile(
    action: str,
    target: Optional[str] = None,
    repo: Optional[str] = None,
    dry_run: bool = False,
    remote_node: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute reconciliation operations on audited worktrees and orphaned branches."""
    try:
        from common import workspaces as ws
    except ImportError:
        import workspaces as ws
    return await asyncio.to_thread(ws.reconcile_worktrees, action, target, repo, dry_run, remote_node)


async def tool_vc_snapshot(
    repo: Optional[str] = None,
    message: str = "",
    kind: str = "agent",
) -> Dict[str, Any]:
    """Pin a non-destructive tracked+untracked worktree snapshot under refs/backups/."""
    from vcs.safety import create_worktree_snapshot, resolve_repo_root
    from pathlib import Path

    target_root = resolve_repo_root(Path(repo).expanduser() if repo else Path(os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos"))))
    return await asyncio.to_thread(create_worktree_snapshot, target_root, kind=kind, message=message)


async def tool_vc_safety_audit(
    repo: Optional[str] = None,
    hours: float = 72.0,
) -> Dict[str, Any]:
    """Return unified anti-wipe safety report (backups, jj ops, reflog, worktrees, lanes, guards)."""
    from vcs.safety import collect_safety_report
    from pathlib import Path

    target = Path(repo).expanduser() if repo else Path(os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
    return await asyncio.to_thread(collect_safety_report, target, hours=hours)


async def tool_vc_recover(
    target: str,
    repo: Optional[str] = None,
    apply: bool = False,
    paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Preview or apply undoable recovery from a backup ref, jj op:<id>, or stash."""
    import json as _json
    import subprocess as _sp
    import sys as _sys
    from pathlib import Path

    target_root = Path(repo).expanduser() if repo else Path(os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
    safety_bin = Path(__file__).resolve().parent.parent.parent / "bin" / "safety"
    cmd = [_sys.executable, str(safety_bin), "recover", target]
    if apply:
        cmd.append("--apply")
    else:
        cmd.append("--json")
    for p in paths or []:
        cmd.extend(["--path", p])

    def _run() -> Dict[str, Any]:
        proc = _sp.run(cmd, cwd=str(target_root), capture_output=True, text=True, check=False, timeout=30.0)
        out = proc.stdout.strip()
        if not apply and out.startswith("{"):
            try:
                data = _json.loads(out)
                data["ok"] = proc.returncode == 0
                return data
            except Exception:
                pass
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "target": target,
            "apply": apply,
            "stdout": out,
            "stderr": proc.stderr.strip(),
        }

    return await asyncio.to_thread(_run)


async def tool_smart_open(
    target: str,
    velocity: str = "smart",
    spawn: bool = False,
    line: Optional[int] = None,
) -> Dict[str, Any]:
    """Resolve target, compute ranking and execution plan, and optionally spawn or peek."""
    def _run() -> Dict[str, Any]:
        try:
            from smart.dispatcher import plan_open, execute_plan
            from brain.ranker import FileRanker
            from pathlib import Path
            import os

            ranker = FileRanker()
            target_str = str(target)

            active_hat = (os.environ.get("PIXOS_ACTIVE_HAT") or "").lower()
            spawn_allowed = spawn
            guard_notice = None
            if spawn and active_hat in ("auditor", "researcher"):
                spawn_allowed = False
                guard_notice = f"Headless guard: Hat persona '{active_hat}' is read-only; desktop window spawn suppressed."

            p = Path(os.path.expanduser(target_str)).resolve()
            plan = plan_open(p, velocity=velocity, peek=not spawn_allowed)

            if p.exists() and p.is_file():
                ranker.record_access(p, action="spawn" if spawn_allowed else "peek", tool="mcp_smart_open", actor="agent", success=True)

            res: Dict[str, Any] = {
                "status": "spawned" if spawn_allowed else "plan_ready",
                "target": target_str,
                "tier": plan.get("tier"),
                "tool": plan.get("tool"),
                "predicted_intent": plan.get("predicted_intent"),
                "score": plan.get("score"),
                "command": plan.get("command"),
            }
            if guard_notice:
                res["guard_notice"] = guard_notice

            if spawn_allowed:
                execute_plan(plan, dry_run=False)
            else:
                if p.exists() and p.is_file() and p.stat().st_size < 1_000_000:
                    try:
                        with open(p, "r", encoding="utf-8", errors="replace") as f:
                            lines = [f.readline() for _ in range(60)]
                            res["preview"] = "".join(lines)
                            if line and 1 <= line <= len(lines):
                                res["line_focus"] = lines[line - 1].strip()
                    except Exception as e:
                        res["preview_error"] = str(e)

            return res
        except Exception as e:
            return {"error": str(e), "target": target}

    return await asyncio.to_thread(_run)


async def tool_intuit_inspect(
    target: str,
) -> Dict[str, Any]:
    """Inspect file ranking score, contributing factors, intent, and recommended velocity tier."""
    def _run() -> Dict[str, Any]:
        try:
            from smart.intuit import intuit_single_target
            from brain.ranker import FileRanker
            from pathlib import Path
            import os

            ranker = FileRanker()
            p = Path(os.path.expanduser(target)).resolve()
            if not p.exists():
                return {"error": f"target does not exist: {target}", "target": target}
            return intuit_single_target(p, ranker)
        except Exception as e:
            return {"error": str(e), "target": target}

    return await asyncio.to_thread(_run)


async def tool_intuit_next(
    directory: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 5,
) -> Dict[str, Any]:
    """Surface proactive next work targets in active repo, biased by git churn, diffs, and query."""
    def _run() -> Dict[str, Any]:
        try:
            from smart.intuit import find_top_next_targets
            from brain.ranker import FileRanker
            from pathlib import Path
            import os

            ranker = FileRanker()
            d = Path(os.path.expanduser(directory)).resolve() if directory else Path.cwd()
            targets = find_top_next_targets(d, ranker, limit=limit, query=query)
            return {
                "directory": str(d),
                "query": query,
                "count": len(targets),
                "candidates": targets,
            }
        except Exception as e:
            return {"error": str(e), "directory": directory}

    return await asyncio.to_thread(_run)


async def tool_brain_record(
    path: str,
    action: str = "work",
    success: bool = True,
    note: str = "",
) -> Dict[str, Any]:
    """Explicitly record a milestone or task outcome on a target file in brain.db."""
    def _run() -> Dict[str, Any]:
        try:
            from brain.ranker import FileRanker
            from pathlib import Path
            import os

            p = Path(os.path.expanduser(path)).resolve()
            ranker = FileRanker()
            ranker.record_access(p, action=action, tool="agent_mcp", actor="agent", success=success, note=note)
            return {
                "status": "recorded",
                "path": str(p),
                "action": action,
                "success": success,
                "note": note,
            }
        except Exception as e:
            return {"error": str(e), "path": path}

    return await asyncio.to_thread(_run)


async def tool_brain_focus(
    directory: Optional[str] = None,
    limit: int = 3,
) -> Dict[str, Any]:
    """Return unified active focus context (hot files, tech stack, predicted intent) filtered against secrets."""
    def _run() -> Dict[str, Any]:
        try:
            from brain.focus import get_focus_context
            from pathlib import Path
            import os

            d = Path(os.path.expanduser(directory)).resolve() if directory else None
            return get_focus_context(project_root=d, limit=limit)
        except Exception as e:
            return {"error": str(e), "directory": directory}

    return await asyncio.to_thread(_run)


async def tool_gemini_query(
    prompt: str,
    mode: str = "ask",
    model: str = "gemini-2.5-flash",
    use_web: bool = False,
    profile: str = "artglobal_cc",
    files: Optional[List[str]] = None,
    fallback_to_api: bool = True,
    surface_on_auth: bool = False,
    timeout: int = 60,
) -> Dict[str, Any]:
    """Query Gemini via pix Google API (default) or authenticated chrome-box --web CDP with HITL auth fallback."""
    def _run() -> Dict[str, Any]:
        from gemini.client import query_gemini

        return query_gemini(
            prompt,
            mode=mode,
            model=model,
            use_web=use_web,
            profile=profile,
            files=files,
            fallback_to_api=fallback_to_api,
            surface_on_auth=surface_on_auth,
            timeout=timeout,
        )

    return await asyncio.to_thread(_run)


# ---------------------------------------------------------------------------
# MCP Tool Registry & JSON-RPC Protocol
# ---------------------------------------------------------------------------

TOOLS: Dict[str, Dict[str, Any]] = {
    "smart_open": {
        "description": "Context-aware and velocity-prioritized target opener. Resolves file rank, predicted intent, recommended tier ($FAST foot vs $TERMINAL kitty), and returns text preview. Safe headless by default; only spawns a desktop window if spawn=True.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "File path, URL, port, or man page to open"},
                "velocity": {"type": "string", "enum": ["smart", "fast", "full"], "description": "Velocity tier preference (default: smart)"},
                "spawn": {"type": "boolean", "description": "If true, pop an actual floating $FAST or $TERMINAL window on the user's desktop (blocked for read-only hats)"},
                "line": {"type": "integer", "description": "Optional 1-indexed line number to highlight in preview"},
            },
            "required": ["target"],
        },
        "handler": tool_smart_open,
    },
    "intuit_inspect": {
        "description": "Inspect multi-signal Brain file ranking (0.00-1.00), contributing factors (git churn, uncommitted diffs, centrality, depth penalty), predicted intent, and recommended velocity tier.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "File or path to inspect"},
            },
            "required": ["target"],
        },
        "handler": tool_intuit_inspect,
    },
    "intuit_next": {
        "description": "Proactively surface top candidate files to work on in the active repo, ranked by git uncommitted diffs, recent commit churn, central entrypoints, and optional semantic query hints.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "directory": {"type": "string", "description": "Project directory (default: active cwd)"},
                "query": {"type": "string", "description": "Optional keyword or intent to bias ranking (e.g. 'tests', 'waybar', 'config')"},
                "limit": {"type": "integer", "description": "Max number of candidates (default: 5)"},
            },
        },
        "handler": tool_intuit_next,
    },
    "brain_record": {
        "description": "Record an explicit work outcome or task milestone on a file into PiX OS Brain (brain.db).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path"},
                "action": {"type": "string", "description": "Action executed (e.g. edit, test, refactor, audit, verify)"},
                "success": {"type": "boolean", "description": "Whether the operation succeeded (default: true)"},
                "note": {"type": "string", "description": "Optional note or summary of outcome"},
            },
            "required": ["path"],
        },
        "handler": tool_brain_record,
    },
    "brain_focus": {
        "description": "Fetch the unified active focus context (top hot files, active tech stack, predicted intent) filtered against secrets and credentials for autonomous agent directives and prompt context.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "directory": {"type": "string", "description": "Project directory (default: active workspace)"},
                "limit": {"type": "integer", "description": "Number of focus targets to retrieve (default: 3)"},
            },
        },
        "handler": tool_brain_focus,
    },
    "list_agents": {
        "description": "List active and dead agent sessions across all tmux sockets (agy, muse, pi, claude, codex), showing running status, commands, idle times, and restorable status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "socket": {"type": "string", "description": "Filter by tmux socket name (e.g. agy, muse, pi, default)"},
                "harness": {"type": "string", "description": "Filter by harness binary (e.g. muse, agy, pi, claude)"},
                "dead_only": {"type": "boolean", "description": "If true, return only dead or crashed sessions"},
            },
        },
        "handler": tool_list_agents,
    },
    "spawn_worker": {
        "description": "Spawn an autonomous agent worker wearing a Hat persona with automatic pix credential injection, resilient tmux socket management, and optional auto-facilitation mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "harness": {"type": "string", "description": "Target agent harness (muse, agy, claude, pi, codex, opencode, crush, grok)"},
                "prompt": {"type": "string", "description": "Task prompt or goal instruction"},
                "file": {"type": "string", "description": "Optional path to prompt or blueprint markdown file"},
                "hat": {"type": "string", "description": "Hat persona to wear (e.g. developer, coordinator, researcher, operator)"},
                "name": {"type": "string", "description": "Optional custom session name (default: worker-<harness>-<shortid>)"},
                "account": {"type": "string", "description": "Auth account (auto-resolved from pix keys.json if omitted)"},
                "dir": {"type": "string", "description": "Working directory / worktree path (default: cwd)"},
                "auto": {"type": "boolean", "description": "Enable auto-facilitation / YOLO mode (default: mod+a toggle state)"},
                "dry_run": {"type": "boolean", "description": "Print synthesized launch plan without running"},
            },
            "required": ["harness"],
        },
        "handler": tool_spawn_worker,
    },
    "restore_agent": {
        "description": "Resurrect a dead or crashed agent session using the PiX OS Restoration Engine with adaptive surface routing (in-place tmux pane, floating Kitty terminal, or headless background), cryptographic state integrity verification, and Waybar/desktop signal emission.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Agent session ID or unique prefix"},
                "mode": {"type": "string", "enum": ["auto", "inplace", "floating", "headless"], "description": "Adaptive surface dispatch mode (default: auto)"},
                "instruction": {"type": "string", "description": "Optional custom instruction or task delta to resume with"},
                "break_lease": {"type": "boolean", "description": "Force resume even if presence locked or consecutive crash limit exceeded"},
                "dry_run": {"type": "boolean", "description": "Simulate and return the resurrection plan without launching"},
            },
            "required": ["session_id"],
        },
        "handler": tool_restore_agent,
    },
    "advance_prompt": {
        "description": "Advance an agent session waiting on an interactive terminal prompt (multiple-choice question, confirmation prompt, or text input) with an automated choice, confirmation, or interview command (/grill-me).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session name or ID waiting on prompt"},
                "socket": {"type": "string", "description": "Tmux socket name (default: agy or auto-detected)"},
                "prepick": {"type": "string", "description": "Pre-decided option key (e.g. '1', '2', 'y', 'n', '/grill-me')"},
                "strategy": {"type": "string", "enum": ["recommended", "first", "custom"], "description": "Option selection strategy (default: recommended)"},
                "custom_text": {"type": "string", "description": "Custom text input to send"},
                "dry_run": {"type": "boolean", "description": "Simulate inspection without sending keystrokes"},
            },
            "required": ["session"],
        },
        "handler": tool_advance_prompt,
    },
    "inspect_session": {
        "description": "Inspect recent terminal pane output and execution history of an agent session across any tmux socket to diagnose failures or monitor progress.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session name or ID to inspect"},
                "socket": {"type": "string", "description": "Tmux socket name (default: auto-detected)"},
                "lines": {"type": "integer", "description": "Number of terminal history lines to capture (default: 50)"},
                "unbounded": {"type": "boolean", "description": "Bypass the stream-cutter budget and return raw output (default: false)"},
            },
            "required": ["session"],
        },
        "handler": tool_inspect_session,
    },
    "inspect_harness_state": {
        "description": "Inspect and classify the structured TUI state (idle_at_prompt, streaming, waiting_approval, waiting_input, quota_low, stalled, crashed) of an agent session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session name or ID to inspect"},
                "socket": {"type": "string", "description": "Tmux socket name (default: auto-detected)"},
                "harness": {"type": "string", "description": "Harness name override (e.g. agy, muse, claude)"},
                "lines": {"type": "integer", "description": "Number of terminal history lines to inspect (default: 80)"},
            },
            "required": ["session"],
        },
        "handler": tool_inspect_harness_state,
    },
    "swarm_adopt": {
        "description": "Adopt a live ad-hoc tmux TUI session (such as a muse worker) into /swarm oversight.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Tmux session name to adopt"},
                "socket": {"type": "string", "description": "Tmux socket name (default: auto-detected or muse)"},
                "role": {"type": "string", "description": "Assigned swarm role/hat (default: worker)"},
                "worktree_slug": {"type": "string", "description": "Optional worktree slug owned by this session"},
                "harness": {"type": "string", "description": "Harness name override (e.g. muse, agy)"},
                "swarm_id": {"type": "string", "description": "Optional swarm ID to associate with"},
            },
            "required": ["session"],
        },
        "handler": tool_swarm_adopt,
    },
    "swarm_oversee_tick": {
        "description": "Inspect adopted or specified live TUI sessions, detect stalls/loops/prompts, and return concise structured deltas and escalation summaries for /swarm.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sessions": {
                    "type": "array",
                    "description": "Optional list of session names or {session, socket, harness} objects (defaults to all adopted sessions)",
                    "items": {},
                },
            },
        },
        "handler": tool_swarm_oversee_tick,
    },
    "harness_sync": {
        "description": "Check or apply centralized control-plane sync across skills, MCP servers, slash commands, and hooks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "apply": {"type": "boolean", "description": "Apply reconciliation (default: false, check only)"},
                "dry_run": {"type": "boolean", "description": "Simulate apply without writing"},
                "home_dir": {"type": "string", "description": "Optional home directory override"},
            },
        },
        "handler": tool_harness_sync,
    },
    "handoff_session": {
        "description": "Hand off an active session across harnesses (agy <-> muse) with .pixos-handoff.md bundle and ledger lineage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_run": {"type": "object", "description": "Source run metadata dict"},
                "target_harness": {"type": "string", "description": "Target harness name (e.g. muse, agy)"},
                "stop_source": {"type": "boolean", "description": "Stop source session instead of keeping it detached"},
                "dry_run": {"type": "boolean", "description": "Preview without mutating disk"},
                "ledger_path": {"type": "string", "description": "Optional run ledger path override"},
                "worktree_path": {"type": "string", "description": "Optional worktree path override"},
            },
            "required": ["source_run", "target_harness"],
        },
        "handler": tool_handoff_session,
    },
    "switch_model_and_hat": {
        "description": "Switch model, execution mode, or hat persona on a live or tracked agent session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Run ID or session name"},
                "model": {"type": "string", "description": "Target model name"},
                "hat": {"type": "string", "description": "Simultaneous hat persona override"},
                "mode": {"type": "string", "description": "Execution mode override"},
                "harness": {"type": "string", "description": "Harness name (default: agy)"},
                "dry_run": {"type": "boolean", "description": "Preview without delivering keys"},
                "state_path": {"type": "string", "description": "Optional model state store path override"},
            },
            "required": ["session_id"],
        },
        "handler": tool_switch_model_and_hat,
    },
    "sweep_sessions": {
        "description": "Evaluate runtime timers and sweep sessions into jail/stale tmux sockets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sessions": {"type": "array", "description": "List of session metadata objects", "items": {}},
                "dry_run": {"type": "boolean", "description": "Evaluate without executing tmux moves (default: true)"},
                "ledger_path": {"type": "string", "description": "Optional runtime timer ledger path override"},
            },
        },
        "handler": tool_sweep_sessions,
    },
    "approval_queue_list": {
        "description": "List pending or all items in the policy-gated Approval Queue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "harness": {"type": "string", "description": "Optional harness filter"},
                "surface": {"type": "string", "description": "Optional surface filter"},
                "include_resolved": {"type": "boolean", "description": "Include already-resolved items"},
                "state_path": {"type": "string", "description": "Optional approval queue state path override"},
            },
        },
        "handler": tool_approval_queue_list,
    },
    "approval_queue_resolve": {
        "description": "Resolve a pending Approval Queue item (approve, deny, delegate).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "Approval item ID"},
                "decision": {"type": "string", "description": "approve, deny, or delegate"},
                "by": {"type": "string", "description": "Resolver identity (default: operator)"},
                "reply": {"type": "string", "description": "Optional reply text"},
                "state_path": {"type": "string", "description": "Optional approval queue state path override"},
            },
            "required": ["item_id", "decision"],
        },
        "handler": tool_approval_queue_resolve,
    },
    "stop_agent": {
        "description": "Stop or terminate an agent session and clean up its tmux pane safely.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session name or ID to stop"},
                "socket": {"type": "string", "description": "Tmux socket name (default: auto-detected)"},
            },
            "required": ["session"],
        },
        "handler": tool_stop_agent,
    },
    "budget_get": {
        "description": "Retrieve procedure or work order budget headroom, consumed USD, remaining tokens, status, shield density, and burn rate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "procedure_id": {"type": "string", "description": "Procedure or Work Order ID (e.g. WO-SHIELD-003)"},
            },
            "required": ["procedure_id"],
        },
        "handler": tool_budget_get,
    },
    "shield_density_set": {
        "description": "Set Token-Shield compression and swerve density for an active procedure ('normal', 'aggressive', 'ultra_compact').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "procedure_id": {"type": "string", "description": "Procedure or Work Order ID"},
                "density": {"type": "string", "enum": ["normal", "moderate", "aggressive", "ultra_compact"], "description": "Target shield density level"},
            },
            "required": ["procedure_id", "density"],
        },
        "handler": tool_shield_density_set,
    },
    "budget_reallocate": {
        "description": "Reallocate budget between steps in an active procedure envelope.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "procedure_id": {"type": "string", "description": "Procedure or Work Order ID"},
                "from_step": {"type": "integer", "description": "Source step number"},
                "to_step": {"type": "integer", "description": "Destination step number"},
                "amount_usd": {"type": "number", "description": "USD amount to transfer"},
            },
            "required": ["procedure_id", "from_step", "to_step", "amount_usd"],
        },
        "handler": tool_budget_reallocate,
    },
    "budget_request": {
        "description": "Request budget expansion for an active procedure. Automatically approves if within the 50% contingency pool; otherwise cleanly escalates to coordinator/user.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "procedure_id": {"type": "string", "description": "Procedure or Work Order ID"},
                "amount_usd": {"type": "number", "description": "Requested budget expansion amount in USD"},
                "reason": {"type": "string", "description": "Justification for budget expansion"},
            },
            "required": ["procedure_id", "amount_usd", "reason"],
        },
        "handler": tool_budget_request,
    },
    "work_start": {
        "description": "Create a claimed agent worktree under <repo>/wt/<slug> with task/hat attribution (mirrors `agent work start`). ANTI-QUANTUM RULE: Edits inside wt/<slug> or .muse/worktrees/<id> are strictly isolated and completely INVISIBLE to user CLIs/TUIs until promoted via `work_done`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug (becomes <repo>/wt/<slug>)"},
                "task_id": {"type": "string", "description": "Task ID attribution for the claim"},
                "hat": {"type": "string", "description": "Hat persona attribution for the claim"},
                "base": {"type": "string", "description": "Base branch (default: main)"},
                "branch": {"type": "string", "description": "Explicit topic branch (default: wt/<slug>)"},
                "repo": {"type": "string", "description": "Repo containing the wt/ pool (default: cwd repo)"},
            },
            "required": ["slug"],
        },
        "handler": tool_work_start,
    },
    "work_commit": {
        "description": "Checkpoint uncommitted modifications onto an isolated worktree branch without promoting or pushing (mirrors `agent work commit`). Supports --scope and --split.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug or path (default: cwd worktree)"},
                "message": {"type": "string", "description": "Commit message summary"},
                "scope": {"type": "string", "description": "Optional domain scope filter (e.g. cli, agent, tasks, configuration)"},
                "split": {"type": "string", "enum": ["domain", "topdir"], "description": "Optional split mode"},
                "dry_run": {"type": "boolean", "description": "Dry-run preview (default: false)"},
            },
        },
        "handler": tool_work_commit,
    },
    "work_done": {
        "description": "Promote an agent worktree's topic branch into the primary checkout ($PIXOS_REPO (~/pixos)) and release its claim (mirrors `agent work done`). ANTI-QUANTUM RULE: Code in wt/<slug> or .muse/worktrees/<id> is completely invisible to the user until promoted into $PIXOS_REPO (~/pixos). Always run `work_done` before asking the user to test.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug or absolute path"},
                "target": {"type": "string", "description": "Promote target branch (default: baseline node lane or main)"},
                "squash": {"type": "boolean", "description": "Squash-merge (default: false)"},
                "prune": {"type": "boolean", "description": "Prune worktree + branch (default: false)"},
                "message": {"type": "string", "description": "Commit / promotion message prose"},
            },
            "required": ["slug"],
        },
        "handler": tool_work_done,
    },
    "work_message": {
        "description": "Queue commit prose for the next git+ auto pass on the shared primary checkout ($PIXOS_REPO (~/pixos)) (mirrors `agent work message -m '...'`). CRITICAL: Never run raw `git commit` directly on $PIXOS_REPO (~/pixos); always queue prose with `work_message` so git+ auto checkpoints cleanly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Commit prose to queue for the next git+ auto pass"},
                "scope": {"type": "string", "description": "Optional domain scope (e.g. cli, agent, tasks, configuration)"},
                "path": {"type": "string", "description": "Checkout path (default: $PIXOS_REPO (~/pixos))"},
            },
            "required": ["message"],
        },
        "handler": tool_work_message,
    },
    "work_lock_diagnose": {
        "description": "Inspect .git/index.lock diagnostics and immediately reap holderless orphaned locks (age > 5s, no live process) so git/jj operations never block on phantom locks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository path (default: $PIXOS_REPO (~/pixos))"},
                "reap_if_holderless": {"type": "boolean", "description": "Reap lock immediately if no live process holds it (default: true)"},
            },
        },
        "handler": tool_work_lock_diagnose,
    },
    "work_list": {
        "description": "List agent worktrees with claims and agent status (mirrors `agent work list`).",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
        "handler": tool_work_list,
    },
    "work_status": {
        "description": "Diffstat + claim + agent status for one worktree (mirrors `agent work status`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug or path (default: cwd tree)"},
            },
        },
        "handler": tool_work_status,
    },
    "work_claim": {
        "description": "Claim a checkout for this session so the auto watcher skips it for others (mirrors `agent work claim`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Checkout path (default: cwd)"},
                "hat": {"type": "string", "description": "Hat persona attribution"},
                "task_id": {"type": "string", "description": "Task ID attribution"},
                "force": {"type": "boolean", "description": "Take over a foreign claim (default: false)"},
            },
        },
        "handler": tool_work_claim,
    },
    "work_release": {
        "description": "Release a checkout claim held by this session (mirrors `agent work release`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Checkout path (default: cwd)"},
                "force": {"type": "boolean", "description": "Force release a foreign claim (default: false)"},
            },
        },
        "handler": tool_work_release,
    },
    "work_resume": {
        "description": "Reclaim a worktree for this session and return fresh diffstat + claim + agent status (mirrors `agent work resume`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug or path (default: cwd tree)"},
                "hat": {"type": "string", "description": "Hat persona attribution when claiming"},
                "task_id": {"type": "string", "description": "Task ID attribution when claiming"},
                "force": {"type": "boolean", "description": "Take over a foreign claim (default: false)"},
            },
        },
        "handler": tool_work_resume,
    },
    "work_attach": {
        "description": "Attach plan (session/socket/run target) for a worktree's agent session (mirrors `agent work attach`). Returns the target only; the caller attaches.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug or path (default: cwd tree)"},
                "gui": {"type": "boolean", "description": "Prefer floating monitor HUD (default: false)"},
            },
        },
        "handler": tool_work_attach,
    },
    "work_handoff": {
        "description": "Move an active worktree to a fleet node: commit, push, rsync scratch, provision + claim on target, soft-lock local claim (mirrors `agent work handoff`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug"},
                "target_host": {"type": "string", "description": "Fleet node to receive the worktree"},
                "resume": {"type": "boolean", "description": "Resume the hat on the target (default: false)"},
                "hat": {"type": "string", "description": "Hat persona for the remote claim/resume"},
            },
            "required": ["slug", "target_host"],
        },
        "handler": tool_work_handoff,
    },
    "work_sync": {
        "description": "Mirror a worktree's branch to fleet nodes without moving the lease (mirrors `agent work sync`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug"},
                "targets": {"type": "array", "items": {"type": "string"}, "description": "Fleet nodes (default: auto-discover)"},
                "fleet": {"type": "boolean", "description": "Sync to all online fleet nodes (default: false)"},
            },
            "required": ["slug"],
        },
        "handler": tool_work_sync,
    },
    "work_rm": {
        "description": "Abort path: remove a worktree and release its claim without promoting (mirrors `agent work rm`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Worktree slug or absolute path"},
                "force": {"type": "boolean", "description": "Force removal of dirty trees (default: false)"},
                "delete_branch": {"type": "boolean", "description": "Delete the topic branch (default: false)"},
            },
            "required": ["slug"],
        },
        "handler": tool_work_rm,
    },
    "work_audit": {
        "description": "Comprehensive audit of all on-disk worktrees and orphaned branches across pixos and misplaced locations (mirrors `agent work audit`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository path (default: current/pixos repo)"},
                "baseline": {"type": "string", "description": "Baseline branch to check merge status against (default: node/<host>)"},
            },
        },
        "handler": tool_work_audit,
    },
    "work_reconcile": {
        "description": "Reconcile, prune, archive, restore, or rescue stranded worktrees and orphaned branches (mirrors `agent work reconcile`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["prune_merged", "promote", "archive", "restore", "rescue_misplaced", "rescue_remote"], "description": "Reconciliation action to perform"},
                "target": {"type": "string", "description": "Target slug or branch name (required for promote, archive, restore, rescue_misplaced, rescue_remote)"},
                "remote_node": {"type": "string", "description": "Remote fleet node name (required for rescue_remote)"},
                "repo": {"type": "string", "description": "Repository path (default: pixos repo)"},
                "dry_run": {"type": "boolean", "description": "Preview reconciliation plan without mutating files or branches (default: false)"},
            },
            "required": ["action"],
        },
        "handler": tool_work_reconcile,
    },
    "vc_snapshot": {
        "description": "Pin a non-destructive tracked+untracked worktree snapshot under refs/backups/ without modifying HEAD or the index.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository path (default: $PIXOS_REPO (~/pixos))"},
                "message": {"type": "string", "description": "Reason/label for the snapshot"},
                "kind": {"type": "string", "description": "Snapshot prefix kind (default: agent)"},
            },
        },
        "handler": tool_vc_snapshot,
    },
    "vc_safety_audit": {
        "description": "Unified anti-wipe safety audit: unmerged refs/backups/*, conflict/*, stashes, jj op/reflog, stranded worktrees, node lanes, and shim/timer health.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository path (default: $PIXOS_REPO (~/pixos))"},
                "hours": {"type": "number", "description": "Lookback window in hours (default: 72)"},
            },
        },
        "handler": tool_vc_safety_audit,
    },
    "vc_recover": {
        "description": "Preview (apply=false) or apply (apply=true, auto-snapshotting current tree first) recovery from a backup ref, jj op:<id>, or stash.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Backup ref, commit SHA, stash@{N}, or op:<jj_op_id>"},
                "repo": {"type": "string", "description": "Repository path (default: $PIXOS_REPO (~/pixos))"},
                "apply": {"type": "boolean", "description": "Apply recovery after auto-snapshotting current working tree (default: false)"},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "Optional specific file paths to restore"},
            },
            "required": ["target"],
        },
        "handler": tool_vc_recover,
    },
    "emit_directive": {
        "description": "Emit a structured self-steering directive envelope (cue-peer, yield-turn, handoff, request-approval, escalate) consumed by the PiX OS auto engine ([WO-AUTO-010]).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Target grammar address: 'agent:<conv>', 'tmux:<sock>/<sess>', 'remote:<host>/<sess>', 'kitty:<id>', 'pty:<name>'"},
                "verb": {"type": "string", "enum": ["cue-peer", "yield-turn", "handoff", "request-approval", "escalate", "restore"], "description": "Action verb defining directive intent"},
                "reason": {"type": "string", "description": "Mandatory explanation of why this directive was issued"},
                "payload": {"type": "string", "description": "Prompt text or task payload to deliver"},
                "issuer": {"type": "string", "description": "Issuing agent/session identifier (default: agent:self)"},
                "depth": {"type": "integer", "description": "Hop count depth (1 to 3, default: 1)"},
                "parent_nonce": {"type": "string", "description": "UUID of parent directive envelope for DAG cycle detection"},
                "root_nonce": {"type": "string", "description": "UUID of root directive envelope"},
                "auto_restore": {"type": "boolean", "description": "If true, automatically resurrect target if dead (default: false)"},
                "immediate": {"type": "boolean", "description": "If true, triggers an immediate async drain pass (default: true)"},
            },
            "required": ["target", "verb", "reason"],
        },
        "handler": tool_emit_directive,
    },
    "gemini_query": {
        "description": "Query Gemini for fast lookups, code generation, or second-opinion review using pix Google API by default, or an authenticated chrome-box gemini.google.com CDP session (use_web=true) with strict human-in-the-loop escalation and API fallback on login/robot gates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Prompt text to send to Gemini"},
                "mode": {"type": "string", "enum": ["ask", "lookup", "codegen", "review"], "description": "Preset system instruction mode (default: ask)"},
                "model": {"type": "string", "description": "Gemini API model (default: gemini-2.5-flash)"},
                "use_web": {"type": "boolean", "description": "If true, route through authenticated chrome-box gemini.google.com CDP session"},
                "profile": {"type": "string", "description": "chrome-box profile name for use_web (default: artglobal_cc)"},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Optional file paths to attach as context"},
                "fallback_to_api": {"type": "boolean", "description": "Fall back to pix Google API if web session hits a login/robot gate (default: true)"},
                "surface_on_auth": {"type": "boolean", "description": "Open visible chrome-box window if web session requires human login/verification (default: false)"},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default: 60)"},
            },
            "required": ["prompt"],
        },
        "handler": tool_gemini_query,
    },
}


def send_response(req_id: Any, result: Dict[str, Any]):
    resp = {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": result,
    }
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()


def send_error(req_id: Any, code: int, message: str):
    resp = {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": code,
            "message": message,
        },
    }
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()


async def handle_request(req: Dict[str, Any]):
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
        return

    method = req.get("method")
    req_id = req.get("id")

    # Notifications do not expect a response
    if req_id is None:
        return

    try:
        if method == "initialize":
            res = {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "tools": {},
                },
                "serverInfo": {
                    "name": "pixos-agent",
                    "version": "1.0",
                },
            }
            send_response(req_id, res)

        elif method == "tools/list":
            active_hat = os.environ.get("PIXOS_ACTIVE_HAT", "").lower()
            if not active_hat:
                try:
                    from hat.swarm_engine import get_active_swarm_persona
                    active_hat = (get_active_swarm_persona() or "").lower()
                except Exception:
                    pass

            tools_list = []
            for name, info in TOOLS.items():
                if active_hat == "auditor" and name in ("work_done", "work_start", "work_rm", "work_reconcile"):
                    continue
                if active_hat == "developer" and name in ("work_done", "work_reconcile"):
                    continue

                tools_list.append({
                    "name": name,
                    "description": info["description"],
                    "inputSchema": info["inputSchema"],
                })
            send_response(req_id, {"tools": tools_list})

        elif method == "tools/call":
            params = req.get("params", {})
            name = params.get("name")
            arguments = params.get("arguments", {})

            if name not in TOOLS:
                send_error(req_id, -32601, f"Tool not found: {name}")
                return

            active_hat = os.environ.get("PIXOS_ACTIVE_HAT", "").lower()
            if not active_hat:
                try:
                    from hat.swarm_engine import get_active_swarm_persona
                    active_hat = (get_active_swarm_persona() or "").lower()
                except Exception:
                    pass

            if active_hat == "auditor" and name in ("work_done", "work_start", "work_rm", "work_reconcile"):
                send_error(req_id, -32001, f"Capability violation: Auditor hat is strictly read-only and cannot execute mutation tool '{name}'.")
                return
            if active_hat == "developer" and name in ("work_done", "work_reconcile"):
                send_error(req_id, -32001, f"Capability violation: Developer hat cannot directly promote worktrees to canonical repo. Call work_handoff for Auditor verification.")
                return

            handler = TOOLS[name]["handler"]
            try:
                res = await handler(**arguments)
                text_content = json.dumps(res, indent=2) if isinstance(res, (dict, list)) else str(res)
                send_response(req_id, {
                    "content": [
                        {
                            "type": "text",
                            "text": text_content,
                        }
                    ],
                })
            except Exception as e:
                send_response(req_id, {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Error executing tool '{name}': {e}",
                        }
                    ],
                    "isError": True,
                })

        elif method == "ping":
            send_response(req_id, {})

        else:
            send_error(req_id, -32601, f"Method not found: {method}")

    except Exception as e:
        send_error(req_id, -32603, f"Internal server error: {e}")


async def main():
    """Run stdio JSON-RPC loop."""
    loop = asyncio.get_event_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        line_bytes = await reader.readline()
        if not line_bytes:
            break
        line = line_bytes.decode("utf-8", errors="ignore").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            asyncio.create_task(handle_request(req))
        except Exception as e:
            sys.stderr.write(f"Agent MCP error parsing JSON: {e}\n")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
