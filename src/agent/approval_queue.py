"""Policy-gated Approval Queue & Auto-Advance Arbitrator.

Unifies interactive approval handling across agy, muse, trix, agent tui,
and /swarm under one auditable policy engine honoring global `auto_level`
(0|1|2) and per-surface overrides (`surface_levels`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union
import uuid

RISK_TIERS = (
    "safe_readonly_or_test",
    "workspace_edit",
    "destructive_or_promote",
    "ambiguous_question",
)

_DESTRUCTIVE_RE = re.compile(
    r"\b(work[_ ]done|promote|rm\s+-rf|git\s+push|git\s+reset\s+--hard|"
    r"drop\s+table|delete|kill|sudo|chmod|chown|mkfs|dd\s+|"
    r"stalled|stuck\s+loop)\b|--force\b",
    re.IGNORECASE,
)

_EDIT_RE = re.compile(
    r"\b(edit_file|write_file|edit|write|patch|create\s+file|modify|"
    r"refactor|install|apply|commit)\b",
    re.IGNORECASE,
)

_SAFE_RE = re.compile(
    r"\b(pytest|unittest|dev\s+test|cargo\s+test|cargo\s+check|"
    r"git\s+status|git\s+diff|git\s+log|read_file|readonly|read-only|"
    r"inspect|view|ls|cat|rg|grep|find)\b",
    re.IGNORECASE,
)

_QUESTION_RE = re.compile(
    r"(\?\s*$|\b(which|should\s+i|choose|select|clarify|ambiguous|unclear)\b)",
    re.IGNORECASE,
)


def _default_state_path() -> Path:
    cfg = os.environ.get("PIXOS_CONFIG_DIR") or os.path.expanduser("~/.config/system-menus")
    return Path(cfg) / "approval_queue.json"


def _default_audit_path(state_path: Path) -> Path:
    return state_path.parent / "approval_queue_audit.jsonl"


@dataclass
class ApprovalItem:
    """Single queued or auto-resolved approval request."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    run_id: str = ""
    session: str = ""
    socket: str = ""
    harness: str = "unknown"
    surface: str = ""
    prompt_text: str = ""
    action_kind: str = ""
    risk_tier: str = "ambiguous_question"
    status: str = "pending"
    decision_by: str = ""
    reply: str = ""
    created_at: float = field(default_factory=time.time)
    resolved_at: Optional[float] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ApprovalItem":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            run_id=str(data.get("run_id") or ""),
            session=str(data.get("session") or ""),
            socket=str(data.get("socket") or ""),
            harness=str(data.get("harness") or "unknown"),
            surface=str(data.get("surface") or ""),
            prompt_text=str(data.get("prompt_text") or ""),
            action_kind=str(data.get("action_kind") or ""),
            risk_tier=str(data.get("risk_tier") or "ambiguous_question"),
            status=str(data.get("status") or "pending"),
            decision_by=str(data.get("decision_by") or ""),
            reply=str(data.get("reply") or ""),
            created_at=float(data.get("created_at") or time.time()),
            resolved_at=(
                float(data["resolved_at"])
                if data.get("resolved_at") is not None
                else None
            ),
            metadata=dict(data.get("metadata") or {}),
        )


def classify_prompt_risk(
    prompt_text: str,
    action_kind: str = "",
    metadata: Optional[Mapping[str, Any]] = None,
) -> str:
    """Classify a pending prompt into one of the four canonical risk tiers."""
    kind = (action_kind or "").strip().lower()
    text = (prompt_text or "").strip()
    meta = metadata or {}

    if meta.get("stalled") or kind in ("work_done", "promote", "destructive"):
        return "destructive_or_promote"
    if kind in ("question", "clarify"):
        return "ambiguous_question"
    if kind in ("edit", "workspace_edit", "write"):
        if _DESTRUCTIVE_RE.search(text):
            return "destructive_or_promote"
        return "workspace_edit"
    if kind in ("readonly", "read_only", "test"):
        if _DESTRUCTIVE_RE.search(text):
            return "destructive_or_promote"
        return "safe_readonly_or_test"

    if _DESTRUCTIVE_RE.search(text):
        return "destructive_or_promote"
    if _EDIT_RE.search(text):
        return "workspace_edit"
    if _SAFE_RE.search(text) and not _QUESTION_RE.search(text):
        return "safe_readonly_or_test"
    if _QUESTION_RE.search(text):
        return "ambiguous_question"
    if _SAFE_RE.search(text):
        return "safe_readonly_or_test"
    return "ambiguous_question"


def effective_auto_level(
    global_level: int = 0,
    surface: str = "",
    surface_levels: Optional[Mapping[str, int]] = None,
) -> int:
    """Resolve effective auto level (0|1|2) honoring per-surface overrides."""
    lvl = global_level
    if surface and surface_levels and surface in surface_levels:
        override = surface_levels[surface]
        if override is not None:
            lvl = override
    try:
        val = int(lvl)
    except (TypeError, ValueError):
        val = 0
    return max(0, min(2, val))


def arbitrate_approval(
    prompt_text: str,
    *,
    global_level: int = 0,
    surface: str = "",
    surface_levels: Optional[Mapping[str, int]] = None,
    action_kind: str = "",
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Decide whether a prompt can auto-advance or must be queued."""
    tier = classify_prompt_risk(prompt_text, action_kind=action_kind, metadata=metadata)
    level = effective_auto_level(
        global_level=global_level,
        surface=surface,
        surface_levels=surface_levels,
    )

    if level <= 0:
        return {
            "decision": "queue",
            "risk_tier": tier,
            "effective_level": level,
            "reason": "auto_level_0_manual_only",
        }

    if level == 1:
        if tier == "safe_readonly_or_test":
            return {
                "decision": "auto_advance",
                "risk_tier": tier,
                "effective_level": level,
                "reason": "level_1_safe_readonly_or_test",
            }
        return {
            "decision": "queue",
            "risk_tier": tier,
            "effective_level": level,
            "reason": f"level_1_requires_approval_for_{tier}",
        }

    # level >= 2
    if tier in ("safe_readonly_or_test", "workspace_edit"):
        return {
            "decision": "auto_advance",
            "risk_tier": tier,
            "effective_level": level,
            "reason": f"level_2_auto_advance_{tier}",
        }
    return {
        "decision": "queue",
        "risk_tier": tier,
        "effective_level": level,
        "reason": f"level_2_escalates_{tier}",
    }


class ApprovalQueue:
    """Persistent JSON Approval Queue with JSONL audit trail."""

    def __init__(
        self,
        state_path: Optional[Union[str, Path]] = None,
        audit_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.state_path = Path(state_path) if state_path else _default_state_path()
        self.audit_path = Path(audit_path) if audit_path else _default_audit_path(self.state_path)

    def _load(self) -> List[ApprovalItem]:
        if not self.state_path.exists():
            return []
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        return [ApprovalItem.from_dict(r) for r in raw if isinstance(r, Mapping)]

    def _save(self, items: List[ApprovalItem]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        payload = json.dumps([it.to_dict() for it in items], indent=2)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _append_audit(self, event: str, item: ApprovalItem, extra: Optional[Mapping[str, Any]] = None) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        entry: Dict[str, Any] = {
            "ts": time.time(),
            "event": event,
            "id": item.id,
            "run_id": item.run_id,
            "session": item.session,
            "harness": item.harness,
            "surface": item.surface,
            "risk_tier": item.risk_tier,
            "status": item.status,
            "decision_by": item.decision_by,
        }
        if extra:
            entry.update(extra)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")

    def list_all(self) -> List[ApprovalItem]:
        """Return all stored approval items."""
        return self._load()

    def list_pending(self, harness: str = "", surface: str = "") -> List[ApprovalItem]:
        """Return pending approval items, optionally filtered."""
        out = []
        for it in self._load():
            if it.status != "pending":
                continue
            if harness and it.harness != harness:
                continue
            if surface and it.surface != surface:
                continue
            out.append(it)
        return out

    def enqueue_or_arbitrate(
        self,
        prompt_text: str,
        *,
        run_id: str = "",
        session: str = "",
        socket: str = "",
        harness: str = "unknown",
        surface: str = "",
        action_kind: str = "",
        global_level: int = 0,
        surface_levels: Optional[Mapping[str, int]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[ApprovalItem, Dict[str, Any]]:
        """Arbitrate a prompt; auto-advance if policy permits, else queue."""
        verdict = arbitrate_approval(
            prompt_text,
            global_level=global_level,
            surface=surface,
            surface_levels=surface_levels,
            action_kind=action_kind,
            metadata=metadata,
        )
        now = time.time()
        auto = verdict["decision"] == "auto_advance"
        item = ApprovalItem(
            run_id=run_id,
            session=session,
            socket=socket,
            harness=harness,
            surface=surface,
            prompt_text=prompt_text,
            action_kind=action_kind,
            risk_tier=verdict["risk_tier"],
            status="auto_approved" if auto else "pending",
            decision_by=f"policy:level_{verdict['effective_level']}" if auto else "",
            created_at=now,
            resolved_at=now if auto else None,
            metadata=dict(metadata or {}),
        )
        items = self._load()
        items.append(item)
        self._save(items)
        self._append_audit("auto_approved" if auto else "queued", item, {"reason": verdict["reason"]})
        return item, verdict

    def resolve(
        self,
        item_id: str,
        decision: str,
        *,
        by: str = "operator",
        reply: str = "",
    ) -> Optional[ApprovalItem]:
        """Resolve a pending approval item (approve, deny, delegate)."""
        status_map = {
            "approve": "approved",
            "approved": "approved",
            "deny": "denied",
            "denied": "denied",
            "delegate": "delegated",
            "delegated": "delegated",
        }
        new_status = status_map.get((decision or "").strip().lower())
        if not new_status:
            raise ValueError(f"Unsupported decision: {decision!r}")

        items = self._load()
        target: Optional[ApprovalItem] = None
        for it in items:
            if it.id == item_id:
                it.status = new_status
                it.decision_by = by
                it.reply = reply
                it.resolved_at = time.time()
                target = it
                break
        if target is None:
            return None
        self._save(items)
        self._append_audit(f"resolved_{new_status}", target)
        return target

    def read_audit(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Read the most recent audit log entries."""
        if not self.audit_path.exists():
            return []
        try:
            lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries: List[Dict[str, Any]] = []
        for ln in lines[-max(1, limit):]:
            try:
                entries.append(json.loads(ln))
            except ValueError:
                continue
        return entries
