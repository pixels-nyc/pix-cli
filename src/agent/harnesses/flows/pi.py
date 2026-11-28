"""Lazy flow driver for Pi (`pi`)."""

from __future__ import annotations

from typing import List

from agent.harnesses.flows import HarnessFlow


class PiFlow(HarnessFlow):
    def build_resume_args(self, conv_id: str) -> List[str]:
        return ["--session", conv_id, "--continue"]
