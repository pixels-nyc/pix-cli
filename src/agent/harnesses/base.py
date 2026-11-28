#!/usr/bin/env python3
"""
base.py - BaseHarness Protocol and Abstract Interface for PiX OS Agent Harnesses.
Standardizes lifecycle hooks, auth injection, socket supervision, delivery protocols,
and autonomous 5-point troubleshooting with auto-remediation.
"""

import abc
import os
import shutil
import subprocess
from typing import Dict, Any, Tuple, List, Optional


class BaseHarness(abc.ABC):
    """Abstract Base Class for all PiX OS agent runtime harnesses."""

    name: str = ""
    provider: str = ""
    default_socket: str = ""
    interview_command: str = "/grill-me"
    line_tiers: Dict[str, Any] = {}
    tui_state_patterns: Dict[str, List[str]] = {}
    handoff: Dict[str, Any] = {}
    mcp_sync: Dict[str, Any] = {}
    swarm_capabilities: Dict[str, bool] = {}

    @abc.abstractmethod
    def probe(self, account: Optional[str] = None) -> Tuple[bool, str]:
        """
        Fast binary, path, and minimal auth readiness probe.
        Returns: (is_ready: bool, detail_message: str)
        """
        pass

    @abc.abstractmethod
    def doctor(self, fix: bool = False) -> Dict[str, Any]:
        """
        Executes comprehensive 5-point deep diagnostic:
          1. Binary & PATH
          2. Auth & Quota Headroom
          3. Tmux Socket & Live Panes
          4. Proxy & Interception Pipeline
          5. Prompt Delivery & Slash Commands
        When fix=True, applies automated remediation where feasible.
        """
        pass

    @abc.abstractmethod
    def build_launch_cmd(
        self,
        session_name: str,
        prompt: Optional[str] = None,
        account: Optional[str] = None,
        workdir: Optional[str] = None,
        auto: bool = False,
        hat: Optional[str] = None,
        **kwargs
    ) -> List[str]:
        """Synthesizes launcher argv with correct sandbox, auth, and flags."""
        pass

    @abc.abstractmethod
    def deliver_keys(
        self,
        session: str,
        text: str,
        socket: Optional[str] = None,
        raw: bool = False
    ) -> bool:
        """Transmits prompt or control keys into the live tmux pane."""
        pass

    def is_force_tmux(self) -> bool:
        """Check if harness is configured to force tmux sessionization."""
        return getattr(self, "force_tmux", False)

    def get_tui_state_patterns(self) -> Dict[str, List[str]]:
        """Return Contract v2 TUI state regex patterns keyed by state name."""
        raw = getattr(self, "tui_state_patterns", {}) or {}
        return {k: list(v) for k, v in raw.items() if isinstance(v, list)}

    def get_state_patterns(self, state: str) -> List[str]:
        """Return regex patterns for a specific TUI state."""
        return list((getattr(self, "tui_state_patterns", {}) or {}).get(state, []))

    def get_handoff_config(self) -> Dict[str, Any]:
        """Return Contract v2 cross-harness handoff configuration."""
        return dict(getattr(self, "handoff", {}) or {})

    def get_mcp_sync_config(self) -> Dict[str, Any]:
        """Return Contract v2 MCP sync target and merge configuration."""
        return dict(getattr(self, "mcp_sync", {}) or {})

    def get_swarm_capabilities(self) -> Dict[str, bool]:
        """Return Contract v2 swarm capability flags."""
        raw = getattr(self, "swarm_capabilities", {}) or {}
        return {
            "can_oversee": bool(raw.get("can_oversee", False)),
            "can_be_adopted": bool(raw.get("can_be_adopted", False)),
            "supports_headless_exec": bool(raw.get("supports_headless_exec", False)),
        }

    def can_oversee(self) -> bool:
        """Return True if this harness can act as a /swarm overseer."""
        return self.get_swarm_capabilities()["can_oversee"]

    def can_be_adopted(self) -> bool:
        """Return True if live sessions of this harness can be adopted by /swarm."""
        return self.get_swarm_capabilities()["can_be_adopted"]

    def supports_headless_exec(self) -> bool:
        """Return True if this harness supports non-interactive headless execution."""
        return self.get_swarm_capabilities()["supports_headless_exec"]

    def get_status(self) -> Dict[str, Any]:
        """Returns high-level metadata and operational summary."""
        ready, detail = self.probe()
        return {
            "name": self.name,
            "provider": self.provider,
            "default_socket": self.default_socket,
            "interview_command": self.interview_command,
            "ready": ready,
            "detail": detail,
        }
