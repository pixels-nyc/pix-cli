"""Structured Radar Card renderer for trix Column 3 and agent tui."""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Union

from agent.tui_core.models import HarnessSessionView

_STATE_BADGES = {
    "idle_at_prompt": ("● IDLE", "\x1b[32m● IDLE\x1b[0m"),
    "streaming": ("⚡ STREAM", "\x1b[36m⚡ STREAM\x1b[0m"),
    "waiting_approval": ("⏸ APPROVE", "\x1b[33m⏸ APPROVE\x1b[0m"),
    "waiting_input": ("❓ INPUT", "\x1b[33m❓ INPUT\x1b[0m"),
    "quota_low": ("⚠ QUOTA", "\x1b[31m⚠ QUOTA\x1b[0m"),
    "stalled": ("⏳ STALL", "\x1b[31m⏳ STALL\x1b[0m"),
    "crashed": ("✖ CRASH", "\x1b[31m✖ CRASH\x1b[0m"),
    "offline": ("○ OFFLINE", "\x1b[2m○ OFFLINE\x1b[0m"),
    "unknown": ("? UNKNOWN", "\x1b[2m? UNKNOWN\x1b[0m"),
}


def _coerce_view(view: Union[HarnessSessionView, Mapping[str, Any]]) -> HarnessSessionView:
    if isinstance(view, HarnessSessionView):
        return view
    return HarnessSessionView.from_dict(view)


def _fit_line(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return text[:1]
    return text[: width - 1] + "…"


def format_state_badge(state: str, *, ansi: bool = False) -> str:
    """Format a structured state badge."""
    key = (state or "unknown").strip().lower()
    plain, colored = _STATE_BADGES.get(key, (f"• {key.upper()}", f"• {key.upper()}"))
    return colored if ansi else plain


def format_harness_pill(harness: str, hat: str = "", *, ansi: bool = False) -> str:
    """Format a harness pill (e.g., [AGY] or [MUSE/developer])."""
    h = (harness or "unknown").strip().upper()
    inner = f"{h}/{hat.strip()}" if hat and hat.strip() else h
    pill = f"[{inner}]"
    if ansi:
        return f"\x1b[1;35m{pill}\x1b[0m"
    return pill


def format_auto_level_pill(auto_level: int, *, ansi: bool = False) -> str:
    """Format the auto-advance policy level pill."""
    try:
        lvl = int(auto_level)
    except (TypeError, ValueError):
        lvl = 0
    pill = f"[AUTO L{lvl}]"
    if ansi:
        color = "\x1b[32m" if lvl >= 2 else ("\x1b[33m" if lvl == 1 else "\x1b[2m")
        return f"{color}{pill}\x1b[0m"
    return pill


def format_socket_pill(socket: str, *, ansi: bool = False) -> str:
    """Format tmux socket pill, highlighting jail/stale quarantine sockets."""
    sock = (socket or "").strip()
    if not sock:
        return ""
    low = sock.lower()
    if low == "jail":
        return "\x1b[31m[JAIL]\x1b[0m" if ansi else "[JAIL]"
    if low == "stale":
        return "\x1b[33m[STALE]\x1b[0m" if ansi else "[STALE]"
    pill = f"[sock:{sock}]"
    return f"\x1b[36m{pill}\x1b[0m" if ansi else pill


def format_model_hat_pill(model: str = "", hat: str = "", *, ansi: bool = False) -> str:
    """Format combined model+hat pill (e.g. [sonnet/developer])."""
    m = (model or "").strip()
    h = (hat or "").strip()
    if not m and not h:
        return ""
    inner = f"{m}/{h}" if (m and h) else (m or h)
    pill = f"[{inner}]"
    return f"\x1b[34m{pill}\x1b[0m" if ansi else pill


def format_runtime_badge(runtime_seconds: Optional[float]) -> str:
    """Format cumulative active runtime seconds concisely."""
    if runtime_seconds is None:
        return ""
    try:
        secs = max(0, int(round(float(runtime_seconds))))
    except (TypeError, ValueError):
        return ""
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


def format_quota_bar(
    quota_headroom: Optional[float],
    width: int = 10,
    *,
    ansi: bool = False,
) -> str:
    """Format a compact quota headroom bar."""
    if quota_headroom is None:
        return "Quota: N/A"
    try:
        val = float(quota_headroom)
    except (TypeError, ValueError):
        return "Quota: N/A"
    if val > 1.0:
        val = val / 100.0
    val = max(0.0, min(1.0, val))
    bar_w = max(4, int(width))
    filled = int(round(val * bar_w))
    empty = bar_w - filled
    pct = int(round(val * 100))
    bar = "█" * filled + "░" * empty
    if ansi:
        color = "\x1b[32m" if val >= 0.4 else ("\x1b[33m" if val >= 0.15 else "\x1b[31m")
        return f"Quota: {color}[{bar}]\x1b[0m {pct}%"
    return f"Quota: [{bar}] {pct}%"


def render_radar_card(
    view: Union[HarnessSessionView, Mapping[str, Any]],
    width: int = 60,
    *,
    ansi: bool = False,
) -> List[str]:
    """Render a multi-line structured Radar Card for Column 3 / detail pane."""
    v = _coerce_view(view)
    badge = format_state_badge(v.state, ansi=ansi)
    hpill = format_harness_pill(v.harness, v.hat, ansi=ansi)
    apill = format_auto_level_pill(v.auto_level, ansi=ansi)
    spill = format_socket_pill(v.socket, ansi=ansi)
    mpill = format_model_hat_pill(v.model, v.hat, ansi=ansi)
    rt = format_runtime_badge(v.runtime_seconds)
    qbar = format_quota_bar(v.normalized_quota_headroom(), width=10, ansi=ansi)

    header_parts = [badge, hpill, apill]
    if spill:
        header_parts.append(spill)
    if mpill:
        header_parts.append(mpill)
    lines: List[str] = ["  ".join(header_parts)]
    if v.session or v.socket:
        loc = f"{v.session}" + (f" ({v.socket})" if v.socket else "")
        if rt:
            loc += f" [{rt}]"
        lines.append(f"Session: {loc}")
    if v.worktree_slug or v.diffstat:
        wt = v.worktree_slug or "-"
        ds = f" ({v.diffstat})" if v.diffstat else ""
        lines.append(f"Worktree: {wt}{ds}")
    if v.last_tool:
        lines.append(f"Last Tool: {v.last_tool}")
    lines.append(qbar)
    if v.swarm_parent:
        lines.append(f"Swarm Parent: {v.swarm_parent}")
    if v.prompt_excerpt:
        lines.append(f"Prompt: {v.prompt_excerpt}")

    if ansi:
        return lines
    return [_fit_line(ln, width) for ln in lines]


def render_radar_summary(
    view: Union[HarnessSessionView, Mapping[str, Any]],
    width: int = 60,
) -> str:
    """Render a single-line compact Radar summary."""
    v = _coerce_view(view)
    parts = [
        format_state_badge(v.state),
        format_harness_pill(v.harness, v.hat),
        format_auto_level_pill(v.auto_level),
    ]
    if v.last_tool:
        parts.append(f"tool:{v.last_tool}")
    if v.worktree_slug:
        parts.append(f"wt:{v.worktree_slug}")
    if v.quota_headroom is not None:
        pct = int(round((v.normalized_quota_headroom() or 0.0) * 100))
        parts.append(f"q:{pct}%")
    return _fit_line(" ".join(parts), width)


def group_paired_sessions(rows: List[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Group agy overseer sessions with their paired/adopted muse workers."""
    items = [dict(r) for r in (rows or [])]
    by_session = {str(r.get("session") or ""): r for r in items if r.get("session")}
    children_by_parent: Dict[str, List[Dict[str, Any]]] = {}
    attached_children = set()

    for r in items:
        sess = str(r.get("session") or "")
        parent = str(r.get("swarm_parent") or r.get("coordinator_session") or "")
        if parent and parent != sess and parent in by_session:
            children_by_parent.setdefault(parent, []).append(r)
            attached_children.add(sess)

    out: List[Dict[str, Any]] = []
    for r in items:
        sess = str(r.get("session") or "")
        if sess in attached_children:
            continue
        kids = children_by_parent.get(sess, [])
        if kids:
            r = dict(r)
            r["paired_role"] = "overseer"
            r["paired_children"] = [str(k.get("session") or "") for k in kids]
            out.append(r)
            for k in kids:
                kc = dict(k)
                kc["paired_role"] = "worker"
                kc["paired_parent"] = sess
                out.append(kc)
        else:
            out.append(r)
    return out
