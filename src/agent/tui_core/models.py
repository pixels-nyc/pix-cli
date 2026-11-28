"""Canonical session view model for trix and agent tui."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, Mapping, Optional

VALID_STATES = (
    "idle_at_prompt",
    "streaming",
    "waiting_approval",
    "waiting_input",
    "quota_low",
    "stalled",
    "crashed",
    "offline",
    "unknown",
)

_LIVE_STATES = frozenset({
    "idle_at_prompt",
    "streaming",
    "waiting_approval",
    "waiting_input",
    "quota_low",
    "stalled",
})


def _coerce_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num > 1.0:
        num = num / 100.0
    return max(0.0, min(1.0, num))


def _coerce_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


@dataclass
class HarnessSessionView:
    """Canonical representation of a harness session across TUIs."""

    run_id: str = ""
    session: str = ""
    socket: str = ""
    harness: str = "unknown"
    state: str = "unknown"
    hat: str = ""
    worktree_slug: str = ""
    diffstat: str = ""
    quota_headroom: Optional[float] = None
    auto_level: int = 0
    swarm_parent: str = ""
    last_tool: str = ""
    prompt_excerpt: str = ""
    model: str = ""
    runtime_seconds: Optional[float] = None

    @property
    def is_live(self) -> bool:
        """True when the session is in an active/live state."""
        return self.state in _LIVE_STATES

    def normalized_quota_headroom(self) -> Optional[float]:
        """Return quota_headroom normalized to [0.0, 1.0], or None."""
        return _coerce_float(self.quota_headroom)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a plain JSON-friendly dict."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HarnessSessionView":
        """Build a HarnessSessionView from a trix row, agent_info, or run dict."""
        if not isinstance(data, Mapping):
            return cls()

        run_meta = data.get("run_meta") if isinstance(data.get("run_meta"), Mapping) else {}
        agent_info = data.get("agent_info") if isinstance(data.get("agent_info"), Mapping) else {}
        wt_info = data.get("worktree_info") if isinstance(data.get("worktree_info"), Mapping) else {}

        run_id = str(
            data.get("run_id")
            or run_meta.get("run_id")
            or agent_info.get("run_id")
            or ""
        )
        session = str(
            data.get("session")
            or agent_info.get("session")
            or data.get("name")
            or ""
        )
        socket = str(
            data.get("socket")
            or agent_info.get("socket")
            or run_meta.get("socket")
            or ""
        )
        harness = str(
            data.get("harness")
            or agent_info.get("harness")
            or run_meta.get("harness")
            or "unknown"
        )

        raw_state = (
            data.get("state")
            or agent_info.get("state")
            or agent_info.get("status")
            or data.get("status")
            or ""
        )
        if not raw_state:
            if data.get("is_dead"):
                raw_state = "offline"
            elif agent_info.get("liveness") == "live":
                raw_state = "idle_at_prompt"
            else:
                raw_state = "unknown"
        state = str(raw_state)

        hat = str(
            data.get("hat")
            or run_meta.get("hat")
            or agent_info.get("hat")
            or ""
        )
        worktree_slug = str(
            data.get("worktree_slug")
            or wt_info.get("slug")
            or run_meta.get("worktree_slug")
            or data.get("slug")
            or ""
        )
        diffstat = str(
            data.get("diffstat")
            or wt_info.get("diffstat")
            or run_meta.get("diffstat")
            or ""
        )

        raw_quota = data.get("quota_headroom")
        if raw_quota is None:
            raw_quota = agent_info.get("quota_headroom")
        if raw_quota is None:
            raw_quota = run_meta.get("quota_headroom")

        raw_auto = data.get("auto_level")
        if raw_auto is None:
            raw_auto = run_meta.get("auto_level")
        if raw_auto is None:
            raw_auto = agent_info.get("auto_level", 0)

        swarm_parent = str(
            data.get("swarm_parent")
            or data.get("coordinator_session")
            or run_meta.get("swarm_parent")
            or ""
        )
        last_tool = str(
            data.get("last_tool")
            or agent_info.get("last_tool")
            or run_meta.get("last_tool")
            or ""
        )
        prompt_excerpt = str(
            data.get("prompt_excerpt")
            or agent_info.get("prompt_excerpt")
            or ""
        )
        model = str(
            data.get("model")
            or run_meta.get("model")
            or agent_info.get("model")
            or ""
        )
        raw_rt = data.get("runtime_seconds")
        if raw_rt is None:
            raw_rt = run_meta.get("runtime_seconds")
        try:
            runtime_seconds = float(raw_rt) if raw_rt is not None else None
        except (TypeError, ValueError):
            runtime_seconds = None

        return cls(
            run_id=run_id,
            session=session,
            socket=socket,
            harness=harness,
            state=state,
            hat=hat,
            worktree_slug=worktree_slug,
            diffstat=diffstat,
            quota_headroom=_coerce_float(raw_quota),
            auto_level=_coerce_int(raw_auto, default=0),
            swarm_parent=swarm_parent,
            last_tool=last_tool,
            prompt_excerpt=prompt_excerpt,
            model=model,
            runtime_seconds=runtime_seconds,
        )
