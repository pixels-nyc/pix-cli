#!/usr/bin/env python3
"""
flows - Modular per-harness lifecycle & conversation-tracking adapters.

Each upstream TUI/CLI evolves independently (different resume flags, session
storage, OAuth refresh behavior, and slash-command aliases). Isolating those
details into `agent.harnesses.flows.<harness>` (or a manifest-configured
`flow_module`) lets us update a single harness flow without touching `shim.py`
or any other harness.
"""

from __future__ import annotations

import importlib
import os
from typing import Any, Dict, List, Optional, Tuple


class HarnessFlow:
    """Default modular flow adapter for standard env-injected harnesses."""

    def __init__(self, harness_name: str, cfg: Dict[str, Any]):
        self.harness_name = harness_name
        self.cfg = cfg

    def normalize_args(self, args: List[str]) -> List[str]:
        """Normalize upstream-specific CLI flags or slash-command aliases."""
        return list(args)

    def build_resume_args(self, conv_id: str) -> List[str]:
        """Return upstream CLI args to resume `conv_id`."""
        return ["--conversation", conv_id]

    def extract_conversation_id(self, args: List[str], env: Dict[str, str]) -> Optional[str]:
        """Resolve an existing conversation/session ID from env or standard flags."""
        if env.get("PIX_RUN_CONVERSATION"):
            return env["PIX_RUN_CONVERSATION"]
        i = 0
        while i < len(args):
            arg = args[i]
            if arg.startswith("--conversation="):
                return arg.split("=", 1)[1] or None
            if arg == "--conversation" and i + 1 < len(args):
                return args[i + 1] or None
            if arg.startswith("--session="):
                return arg.split("=", 1)[1] or None
            if arg == "--session" and i + 1 < len(args):
                return args[i + 1] or None
            i += 1
        return None

    def resolve_conversation_id(self, conv_id: Optional[str]) -> Optional[str]:
        """Map a possibly stale/alias id to a resumable one, or None if it
        can't be resumed. Default: trust the id (unverifiable harness)."""
        return conv_id or None

    def resolve_mapped_account(self, conv_id: Optional[str]) -> Optional[str]:
        """Optional hook to look up an account bound to `conv_id`."""
        return None

    def bind_conversation_account(self, conv_id: Optional[str], account: Optional[str]) -> None:
        """Optional hook to persist `conv_id -> account` mapping."""
        return None

    def discover_conversation_id(self, pid: int, args: List[str], env: Dict[str, str]) -> Optional[str]:
        """Optional post-launch hook to discover a newly created conversation ID."""
        return None

    def prepare_env_and_isolation(
        self,
        account: Optional[str],
        secret: Optional[str],
        env: Dict[str, str],
        conv_id: Optional[str] = None,
    ) -> Tuple[Dict[str, str], Optional[Any]]:
        """Apply credential injection / isolation and return (updated_env, cleanup_handle)."""
        out = dict(env)
        auth_cfg = self.cfg.get("auth", {})
        env_var = auth_cfg.get("env_var", "")
        isolation = auth_cfg.get("isolation_mode", "env")
        if isolation == "env" and env_var and secret:
            out[env_var] = secret
        if conv_id:
            out["PIX_RUN_CONVERSATION"] = conv_id
        return out, None

    def cleanup_isolation(
        self,
        handle: Optional[Any],
        conv_id: Optional[str] = None,
        account: Optional[str] = None,
    ) -> None:
        """Clean up any temporary isolation state and sync refreshed credentials."""
        return None


def _resolve_flow_class(module_obj: Any, harness_name: str):
    """Find a HarnessFlow subclass in an imported module."""
    preferred = f"{harness_name.capitalize().replace('-', '')}Flow"
    if hasattr(module_obj, preferred):
        cls = getattr(module_obj, preferred)
        if isinstance(cls, type) and issubclass(cls, HarnessFlow):
            return cls
    if hasattr(module_obj, "Flow"):
        cls = getattr(module_obj, "Flow")
        if isinstance(cls, type) and issubclass(cls, HarnessFlow):
            return cls
    for attr_name in dir(module_obj):
        attr = getattr(module_obj, attr_name)
        if isinstance(attr, type) and issubclass(attr, HarnessFlow) and attr is not HarnessFlow:
            return attr
    return None


def load_flow(harness_name: str, cfg: Dict[str, Any]) -> HarnessFlow:
    """Dynamically import a per-harness flow module, falling back to HarnessFlow."""
    candidates: List[str] = []
    explicit = cfg.get("flow_module")
    if explicit:
        candidates.append(explicit)
    norm = harness_name.strip().lower().replace("-", "_")
    candidates.append(f"agent.harnesses.flows.{norm}")

    for mod_path in candidates:
        try:
            mod = importlib.import_module(mod_path)
            cls = _resolve_flow_class(mod, harness_name)
            if cls is not None:
                return cls(harness_name, cfg)
        except ImportError:
            continue
        except Exception:
            continue
    return HarnessFlow(harness_name, cfg)
