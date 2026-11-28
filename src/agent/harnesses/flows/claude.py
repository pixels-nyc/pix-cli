#!/usr/bin/env python3
"""Modular flow adapter for Claude Code (`claude`)."""

from __future__ import annotations

import glob
import os
from typing import Dict, List, Optional

from agent.harnesses.flows import HarnessFlow


class ClaudeFlow(HarnessFlow):
    """Claude Code-specific session/conversation ID extraction (`--resume`, `--session-id`)."""

    def build_resume_args(self, conv_id: Optional[str] = None) -> List[str]:
        return ["--resume", conv_id] if conv_id else ["--continue"]

    def resolve_conversation_id(self, conv_id: Optional[str]) -> Optional[str]:
        """Verify against ~/.claude/projects/*/<id>.jsonl when that store exists."""
        if not conv_id:
            return None
        base = os.path.join(os.environ.get("REAL_HOME") or os.path.expanduser("~"), ".claude", "projects")
        if not os.path.isdir(base):
            return conv_id  # store not present: cannot verify, trust
        return conv_id if glob.glob(os.path.join(base, "*", f"{conv_id}.jsonl")) else None

    def extract_conversation_id(self, args: List[str], env: Dict[str, str]) -> Optional[str]:
        conv_id = super().extract_conversation_id(args, env)
        if conv_id:
            return conv_id
        i = 0
        while i < len(args):
            arg = args[i]
            if arg.startswith("--resume="):
                return arg.split("=", 1)[1] or None
            if arg in ("--resume", "-r") and i + 1 < len(args) and not args[i + 1].startswith("-"):
                return args[i + 1] or None
            if arg.startswith("--session-id="):
                return arg.split("=", 1)[1] or None
            if arg == "--session-id" and i + 1 < len(args):
                return args[i + 1] or None
            i += 1
        return None
