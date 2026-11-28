"""Shared action dispatcher for trix and agent tui."""

from __future__ import annotations

from dataclasses import dataclass, field
import subprocess
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

from agent.tui_core.models import HarnessSessionView

SUPPORTED_ACTIONS = (
    "attach",
    "split",
    "approve",
    "handoff",
    "rotate_account",
    "stop",
    "steer",
)


@dataclass
class ActionResult:
    """Result of dispatching a shared TUI action."""

    ok: bool
    action: str
    command: List[str] = field(default_factory=list)
    dry_run: bool = False
    message: str = ""
    data: Dict[str, Any] = field(default_factory=dict)


def _coerce_view(view: Union[HarnessSessionView, Mapping[str, Any]]) -> HarnessSessionView:
    if isinstance(view, HarnessSessionView):
        return view
    return HarnessSessionView.from_dict(view)


def _tmux_base(socket: str) -> List[str]:
    if socket:
        return ["tmux", "-L", socket]
    return ["tmux"]


def build_action_command(
    action: str,
    view: Union[HarnessSessionView, Mapping[str, Any]],
    **kwargs: Any,
) -> List[str]:
    """Build the CLI/tmux command list for a supported TUI action."""
    if action not in SUPPORTED_ACTIONS:
        raise ValueError(f"Unsupported action: {action!r}")

    v = _coerce_view(view)
    target = v.run_id or v.session

    if action == "attach":
        if not v.session:
            raise ValueError("attach requires a session name")
        return [*_tmux_base(v.socket), "attach-session", "-t", v.session]

    if action == "split":
        partner = str(kwargs.get("partner_session") or v.swarm_parent or v.session)
        if not partner:
            raise ValueError("split requires a target or partner session")
        partner_sock = str(kwargs.get("partner_socket") or v.socket)
        inner = " ".join(_tmux_base(partner_sock) + ["attach-session", "-t", partner])
        return [*_tmux_base(v.socket), "split-window", "-h", inner]

    if action == "approve":
        if not target:
            raise ValueError("approve requires run_id or session")
        decision = str(kwargs.get("decision") or "approve")
        cmd = ["agent", "auto", "approve", target, "--decision", decision]
        reply = kwargs.get("reply")
        if reply:
            cmd.extend(["--reply", str(reply)])
        return cmd

    if action == "handoff":
        if not target:
            raise ValueError("handoff requires run_id or session")
        default_target = "muse" if v.harness == "agy" else "agy"
        target_harness = str(kwargs.get("target_harness") or default_target)
        cmd = ["agent", "handoff", target, "--to", target_harness]
        if kwargs.get("stop_source"):
            cmd.append("--stop-source")
        return cmd

    if action == "rotate_account":
        harness = str(kwargs.get("harness") or v.harness or "agy")
        return ["agent", "auth", "rotate", "--harness", harness]

    if action == "stop":
        if not v.session:
            raise ValueError("stop requires a session name")
        return [*_tmux_base(v.socket), "kill-session", "-t", v.session]

    if action == "steer":
        if not target:
            raise ValueError("steer requires run_id or session")
        text = str(kwargs.get("text") or kwargs.get("slash_command") or "").strip()
        if not text:
            raise ValueError("steer requires non-empty text or slash_command")
        return ["agent", "send", target, text]

    raise ValueError(f"Unsupported action: {action!r}")


def build_paired_split_command(
    primary: Union[HarnessSessionView, Mapping[str, Any]],
    partner: Union[HarnessSessionView, Mapping[str, Any]],
) -> List[str]:
    """Build a side-by-side agy | muse tmux split command for two sessions."""
    p = _coerce_view(primary)
    q = _coerce_view(partner)
    return build_action_command(
        "split",
        p,
        partner_session=q.session,
        partner_socket=q.socket,
    )


def dispatch_action(
    action: str,
    view: Union[HarnessSessionView, Mapping[str, Any]],
    *,
    dry_run: bool = False,
    runner: Optional[Callable[[List[str]], Any]] = None,
    **kwargs: Any,
) -> ActionResult:
    """Dispatch a shared TUI action with optional dry-run mode."""
    v = _coerce_view(view)
    try:
        cmd = build_action_command(action, v, **kwargs)
    except ValueError as exc:
        return ActionResult(
            ok=False,
            action=action,
            dry_run=dry_run,
            message=str(exc),
        )

    if dry_run:
        return ActionResult(
            ok=True,
            action=action,
            command=cmd,
            dry_run=True,
            message=f"[dry-run] {' '.join(cmd)}",
            data={"session": v.session, "harness": v.harness},
        )

    exec_fn = runner or (
        lambda c: subprocess.run(c, capture_output=True, text=True, check=False)
    )
    proc = exec_fn(cmd)
    rc = getattr(proc, "returncode", 0)
    stderr = (getattr(proc, "stderr", "") or "").strip()
    stdout = (getattr(proc, "stdout", "") or "").strip()
    ok = rc == 0
    msg = stdout or stderr or (f"{action} succeeded" if ok else f"{action} failed (rc={rc})")
    return ActionResult(
        ok=ok,
        action=action,
        command=cmd,
        dry_run=False,
        message=msg,
        data={"returncode": rc, "stdout": stdout, "stderr": stderr},
    )
