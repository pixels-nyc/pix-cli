#!/usr/bin/env python3
"""Agent Holdup Supervisor & Autonomous Resolution Engine.

Coordinates unified context extraction, multi-model 2nd-opinion evaluation,
input arbitration, and automated keystroke injection into agent tmux sessions.
"""

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


def _global_gate_open() -> bool:
    """Mod+A global gate for the magic-watcher path. Fail-closed: any
    error (missing state, unimportable helper) means OFF — never inject
    unless the user explicitly enabled Auto. Same canonical flag as the
    sweep engines (planning/31, planning/34 decision 1)."""
    try:
        from common.defaults import is_agent_auto_enabled
        return bool(is_agent_auto_enabled())
    except ImportError:
        try:
            from src.common.defaults import is_agent_auto_enabled
            return bool(is_agent_auto_enabled())
        except Exception:
            return False
    except Exception:
        return False

try:
    from .system_one import resolve_system_one_model, evaluate_agent_holdup
    from .context_extractor import extract_gate_context
except ImportError:
    from system_one import resolve_system_one_model, evaluate_agent_holdup
    from context_extractor import extract_gate_context


def log_transcript_audit(
    session_name: str,
    event_type: str,
    details: Dict[str, Any]
) -> None:
    """Appends a structured supervision audit event to the agent's transcript."""
    if not session_name:
        return

    home = Path.home()
    target_dir = home / ".local" / "share" / "transcript" / "mirrors"
    target_dir.mkdir(parents=True, exist_ok=True)
    t_file = target_dir / f"{session_name}.jsonl"

    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": "PIXOS_SUPERVISOR",
        "type": event_type,
        "details": details
    }
    try:
        with open(t_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass


def supervise_gate(
    gate_id: int,
    model: Optional[str] = None,
    auto_resolve: bool = False,
    storage: Optional[Any] = None,
    reevaluate: bool = True,
) -> Dict[str, Any]:
    """
    Supervises a pending approval gate notification:
    1. Loads gate details from storage.
    2. Gathers unified context (transcript + terminal buffer).
    3. Runs fast 2nd-opinion classifier.
    4. Evaluates input arbitration (human typing vs autonomous keys).
    5. Optionally injects approved keystrokes and audits provenance.
    reevaluate=False reuses the stored second_opinion (no model
    call) so repeat ticks only retry arbitration/injection; falls
    back to a fresh evaluation when no stored verdict exists.
    """
    model = resolve_system_one_model(model)
    if storage is None:
        try:
            from notify.storage import NotificationStorage
            storage = NotificationStorage()
        except ImportError:
            try:
                from src.notify.storage import NotificationStorage
                storage = NotificationStorage()
            except ImportError:
                return {"error": "NotificationStorage not available"}

    notif = storage.get_notification(gate_id)
    if not notif:
        return {"error": f"Gate notification #{gate_id} not found"}

    if (notif.hints or {}).get("gate_kind") == "muse_inbox":
        # Single-injector policy: the inbox option menu is driven only by
        # auto sweep (`auto approve` / Down+Enter). The supervisor records
        # its verdict but never injects, so a sweep and a watcher tick can
        # never double-send into the same menu.
        if notif.hints is None:
            notif.hints = {}
        verdict = {
            "decision": "escalate",
            "confidence": 1.0,
            "reasoning": "Muse inbox gate: owned by auto sweep, supervisor injection disabled.",
            "badge": "INBOX: auto-sweep owned",
            "model": "policy",
            "provider": "local",
            "key": "",
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        }
        notif.hints["second_opinion"] = verdict
        notif.hints["gate_evaluated"] = True
        storage.save_notification(notif)
        return {
            "gate_id": gate_id,
            "session": notif.session_name or notif.hints.get("session", ""),
            "evaluation": verdict,
            "arbitration": {
                "allowed": False,
                "reason": "muse_inbox single-injector policy",
            },
            "resolution": "pending_human",
            "unified_context": {
                "terminal_lines": 0,
                "recent_actions": 0,
            },
        }

    session = notif.session_name or notif.hints.get("session", "")
    summary = notif.summary
    body = notif.body or ""
    cmd = notif.hints.get("command", "")
    cwd = notif.hints.get("cwd", "")

    # 1. Evaluate gate with model (or reuse the stored verdict on
    # repeat ticks: the prompt text never changes, so re-running the
    # classifier every 5s is pure burn — arbitration below is the only
    # part that can flip between ticks).
    hints = notif.hints or {}
    sock_hint = hints.get("tmux_socket", "") or ""
    ksock_hint = hints.get("kitty_socket", "") or ""
    stored = hints.get("second_opinion") or {}

    if not reevaluate and isinstance(stored, dict) and stored.get("decision"):
        eval_result = {
            "decision": str(stored.get("decision", "escalate")),
            "confidence": stored.get("confidence", 0.0),
            "reasoning": str(stored.get("reasoning", "")),
            "badge": str(stored.get("badge", "")),
            "model": stored.get("model", model),
            "provider": stored.get("provider", "openrouter"),
            "key": str(stored.get("key", "")),
        }
        state = None
    else:
        state = extract_gate_context(
            session_name=session,
            gate_summary=summary,
            gate_body=body,
            command=cmd,
            cwd=cwd,
            socket_hint=ksock_hint if session.startswith("kitty:") else (sock_hint or None)
        )
        eval_result = evaluate_agent_holdup(
            holdup_summary=summary,
            holdup_body=body,
            command=cmd,
            cwd=cwd,
            session_name=session,
            model=model
        )

        # Store 2nd opinion in notification hints only on fresh evaluations
        if notif.hints is None:
            notif.hints = {}

        notif.hints["second_opinion"] = {
            "decision": eval_result.get("decision", "escalate"),
            "confidence": eval_result.get("confidence", 0.0),
            "reasoning": eval_result.get("reasoning", ""),
            "badge": eval_result.get("badge", ""),
            "model": eval_result.get("model", model),
            "provider": eval_result.get("provider", "openrouter"),
            "key": eval_result.get("key", ""),
            "evaluated_at": datetime.now(timezone.utc).isoformat()
        }
        notif.hints["gate_evaluated"] = True
        storage.save_notification(notif)

    # 4. Check the Mod+A global gate, then arbitration & optional
    # auto-resolution. Planning/34 decision 1: no magic-watcher injection
    # when the toggle is OFF — checked first, same as every other engine.
    arbitration_allowed = False
    arbitration_reason = "Auto-resolve not requested"

    if not _global_gate_open():
        arbitration_reason = "Global gate OFF (mod+a toggle)"
    else:
        try:
            from auto.arbitration import can_auto_inject
        except ImportError:
            try:
                from src.auto.arbitration import can_auto_inject
            except ImportError:
                can_auto_inject = None

        if can_auto_inject and session:
            # Injection requires an explicit auto-resolve request:
            # autonomous session mode alone only permits supervision,
            # never keystroke injection. An evaluate-only tick
            # (auto_resolve=False) must be side-effect free.
            if auto_resolve:
                arbitration_allowed, arbitration_reason = can_auto_inject(session)
            else:
                arbitration_reason = "Evaluate-only (auto_resolve not requested)"

    resolution_status = "pending_human"

    if auto_resolve and arbitration_allowed and eval_result.get("decision") == "approve":
        key = eval_result.get("key", "y")
        auto_bin = shutil.which("auto")
        target = session
        cmd = [auto_bin, "send-keys", target, key]
        if sock_hint and "/" not in session and not session.startswith("kitty:"):
            # Socket-pinned gate: route past same-named sessions on
            # sibling sockets (`sock/session` wins verbatim). Legacy
            # bare names pass through unchanged.
            target = f"{sock_hint}/{session}"
            cmd = [auto_bin, "send-keys", target, key]
        elif session.startswith("kitty:") and ksock_hint:
            # Kitty window ids repeat per instance: pin the RC socket.
            cmd = [auto_bin, "send-keys", session, key, "--socket", ksock_hint]
        if auto_bin and target:
            try:
                subprocess.run(cmd, check=True, timeout=2.0)
                resolution_status = "autonomous_injected"

                # Record resolution in hints & close notification
                notif.hints["resolution"] = {
                    "resolved_by": "autonomous",
                    "model": model,
                    "key": key,
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }
                storage.save_notification(notif)
                storage.update_status(gate_id, "CLOSED", close_reason="autonomous_approved")

                # Dual audit: record to session transcript
                log_transcript_audit(
                    session_name=session,
                    event_type="GATE_AUTONOMOUS_RESOLVED",
                    details={
                        "gate_id": gate_id,
                        "command": cmd,
                        "decision": "approve",
                        "model": model,
                        "injected_key": key,
                        "badge": eval_result.get("badge", "")
                    }
                )
            except Exception as e:
                resolution_status = f"injection_failed: {e}"

    return {
        "gate_id": gate_id,
        "session": session,
        "evaluation": eval_result,
        "arbitration": {
            "allowed": arbitration_allowed,
            "reason": arbitration_reason
        },
        "resolution": resolution_status,
        "unified_context": {
            "terminal_lines": state["terminal"]["line_count"] if state else 0,
            "recent_actions": state["history"]["action_count"] if state else 0
        }
    }
