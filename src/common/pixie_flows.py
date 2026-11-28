"""Pixie activation registry and workflow context managers (WO-PIXIE-002).

Registers named flows (trigger, solve, sweep, interview, worker) with
their allowed staging progressions and terminal hold frames. Provides
the `activate()` context manager to guarantee clean adopt-on-enter,
stage validation, safe settlement, and automatic abandon on exceptions.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from common import pixie
from common.pixie_io import PixieLine, PixieTransport


@dataclass(frozen=True)
class FlowSpec:
    """Specification of allowed stages and settlements for a named flow."""

    name: str
    stages: Tuple[str, ...]
    allowed_settlements: FrozenSet[str]


FLOWS: Dict[str, FlowSpec] = {
    "trigger": FlowSpec(
        name="trigger",
        stages=(pixie.CHECKING, pixie.DRAFTING),
        allowed_settlements=frozenset({
            pixie.BUSY, pixie.STARTING, pixie.ARMED, pixie.HELD, pixie.DONE, pixie.IN_FLIGHT
        }),
    ),
    "solve": FlowSpec(
        name="solve",
        stages=(pixie.CHECKING, pixie.DRAFTING),
        allowed_settlements=frozenset({
            pixie.BUSY, pixie.STARTING, pixie.ARMED, pixie.HELD, pixie.DONE
        }),
    ),
    "sweep": FlowSpec(
        name="sweep",
        stages=(pixie.CHECKING,),
        allowed_settlements=frozenset({pixie.HELD}),
    ),
    "interview": FlowSpec(
        name="interview",
        stages=(pixie.CHECKING,),
        allowed_settlements=frozenset({pixie.HELD}),
    ),
    "worker": FlowSpec(
        name="worker",
        stages=(pixie.CHECKING, pixie.DRAFTING),
        allowed_settlements=frozenset({pixie.HELD, pixie.DONE}),
    ),
    "commit": FlowSpec(
        name="commit",
        stages=(pixie.CHECKING, pixie.DRAFTING),
        allowed_settlements=frozenset({pixie.HELD, pixie.DONE}),
    ),
    "choice": FlowSpec(
        name="choice",
        stages=(pixie.CHECKING, pixie.DRAFTING),
        allowed_settlements=frozenset({pixie.HELD, pixie.DONE, pixie.ARMED}),
    ),
    "gut": FlowSpec(
        name="gut",
        stages=(pixie.CHECKING,),
        allowed_settlements=frozenset({pixie.HELD, pixie.DONE, pixie.ARMED}),
    ),
    "impulse": FlowSpec(
        name="impulse",
        stages=(pixie.CHECKING, pixie.DRAFTING),
        allowed_settlements=frozenset({pixie.HELD, pixie.DONE, pixie.ARMED, pixie.BUSY}),
    ),
    "triage": FlowSpec(
        name="triage",
        stages=(pixie.CHECKING, pixie.DRAFTING),
        allowed_settlements=frozenset({pixie.HELD, pixie.DONE, pixie.BUSY}),
    ),
    "control": FlowSpec(
        name="control",
        stages=(pixie.CHECKING,),
        allowed_settlements=frozenset({pixie.HELD, pixie.DONE}),
    ),
}


def register_flow(
    name: str,
    stages: Tuple[str, ...] = (pixie.CHECKING, pixie.DRAFTING),
    allowed_settlements: Optional[FrozenSet[str]] = None,
) -> FlowSpec:
    """Register or override a named Pixie flow specification at runtime."""
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("flow name cannot be empty")
    spec = FlowSpec(
        name=key,
        stages=tuple(stages),
        allowed_settlements=allowed_settlements
        if allowed_settlements is not None
        else frozenset({pixie.HELD, pixie.DONE, pixie.ARMED, pixie.BUSY}),
    )
    FLOWS[key] = spec
    return spec


def list_flows() -> List[str]:
    """Return sorted registered flow names."""
    return sorted(FLOWS.keys())


class PixieSession:
    """Thread-safe context manager managing a Pixie line lifecycle for a workflow."""

    def __init__(
        self,
        flow_spec: FlowSpec,
        line: PixieLine,
        initial_frame: str = pixie.CHECKING,
    ):
        self.flow_spec = flow_spec
        self.line = line
        self.initial_frame = initial_frame
        self.current_frame: str = ""
        self.settled: bool = False
        self.cleared: bool = False
        self._lock = threading.Lock()

    def __enter__(self) -> "PixieSession":
        with self._lock:
            res = self.line.adopt(self.initial_frame)
            if res.get("typed"):
                self.current_frame = str(res.get("line") or self.initial_frame)
            return self

    def advance(self, stage: str) -> Dict[str, Any]:
        """Advance to a subsequent stage defined in the flow specification."""
        stage = (stage or "").strip()
        with self._lock:
            if stage not in self.flow_spec.stages:
                return {
                    "swapped": False,
                    "line": self.current_frame,
                    "reason": f"stage '{stage}' not allowed in flow '{self.flow_spec.name}'",
                }
            if not self.current_frame:
                res = self.line.adopt(stage)
                if res.get("typed"):
                    self.current_frame = stage
                return res

            res = self.line.swap(self.current_frame, stage)
            if res.get("swapped"):
                self.current_frame = stage
            return res

    def settle(self, frame: str) -> Dict[str, Any]:
        """Settle to a terminal hold frame. Refuses illegal settlements."""
        frame = (frame or "").strip()
        with self._lock:
            if frame not in self.flow_spec.allowed_settlements:
                return {
                    "swapped": False,
                    "line": self.current_frame,
                    "reason": (
                        f"settlement '{frame}' refused: not allowed in flow "
                        f"'{self.flow_spec.name}'"
                    ),
                }
            if not self.current_frame:
                return {"swapped": False, "line": "", "reason": "no active frame"}

            res = self.line.swap(self.current_frame, frame)
            if res.get("swapped"):
                self.current_frame = frame
                self.settled = True
            return res

    def clear(self) -> bool:
        """Clear the Pixie frame before submitting the actual prompt."""
        with self._lock:
            ok = self.line.clear()
            if ok:
                self.current_frame = ""
                self.cleared = True
            return ok

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Ensure no stranded working frames on exit or exception."""
        with self._lock:
            if exc_type is not None or (not self.settled and not self.cleared):
                if self.current_frame:
                    self.line.abandon(self.current_frame)
                    self.current_frame = ""


def activate(
    flow: str,
    transport: Optional[PixieTransport] = None,
    sess: str = "",
    sock: str = "",
    conv: str = "",
    window_id: Any = None,
    ksock: Optional[str] = None,
    pane_id: str = "",
    initial_frame: str = pixie.CHECKING,
) -> PixieSession:
    """Activate a Pixie session for a named workflow."""
    spec = FLOWS.get(flow.strip().lower())
    if spec is None:
        raise ValueError(
            f"Unknown flow '{flow}'. Available: {sorted(FLOWS.keys())}"
        )
    line = PixieLine(
        transport=transport,
        sess=sess,
        sock=sock,
        conv=conv,
        window_id=window_id,
        ksock=ksock,
        pane_id=pane_id,
    )
    return PixieSession(spec, line, initial_frame=initial_frame)
