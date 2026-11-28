"""Lazy flow driver for OpenAI Codex (`codex`)."""

from __future__ import annotations

from typing import Dict, List, Optional

from agent.harnesses.flows import HarnessFlow


class CodexFlow(HarnessFlow):
    def extract_conversation_id(self, args: List[str], env: Dict[str, str]) -> Optional[str]:
        conv_id = super().extract_conversation_id(args, env)
        if conv_id:
            return conv_id
        for i, arg in enumerate(args):
            if arg == "resume" and i + 1 < len(args) and not args[i + 1].startswith("-"):
                return args[i + 1] or None
        return None

    def build_resume_args(self, conv_id: str) -> List[str]:
        return ["resume", conv_id]
