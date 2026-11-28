"""Shared Harness UI & State Core for trix and agent tui.

Pure-Python canonical models, keybinding registry, Radar Card renderer,
and dry-run-capable action dispatcher shared across PiX OS TUI surfaces.
"""

from __future__ import annotations

from agent.tui_core.actions import (
    SUPPORTED_ACTIONS,
    ActionResult,
    build_action_command,
    build_paired_split_command,
    dispatch_action,
)
from agent.tui_core.approval_drawer import (
    ApprovalDrawerState,
    handle_approval_drawer_key,
    render_approval_drawer,
    translate_steering_command,
)
from agent.tui_core.cards import (
    format_auto_level_pill,
    format_harness_pill,
    format_model_hat_pill,
    format_quota_bar,
    format_runtime_badge,
    format_socket_pill,
    format_state_badge,
    group_paired_sessions,
    render_radar_card,
    render_radar_summary,
)
from agent.tui_core.keybindings import (
    KEYBINDING_BY_ACTION,
    KEYBINDING_BY_KEY,
    RESERVED_TRIX_KEYS,
    SHARED_KEYBINDINGS,
    Keybinding,
    format_keybinding_hints,
    lookup_keybinding,
    resolve_key_action,
    validate_conflict_free,
)
from agent.tui_core.models import (
    VALID_STATES,
    HarnessSessionView,
)

__all__ = [
    "ActionResult",
    "ApprovalDrawerState",
    "HarnessSessionView",
    "KEYBINDING_BY_ACTION",
    "KEYBINDING_BY_KEY",
    "Keybinding",
    "RESERVED_TRIX_KEYS",
    "SHARED_KEYBINDINGS",
    "SUPPORTED_ACTIONS",
    "VALID_STATES",
    "build_action_command",
    "build_paired_split_command",
    "dispatch_action",
    "format_auto_level_pill",
    "format_harness_pill",
    "format_keybinding_hints",
    "format_model_hat_pill",
    "format_quota_bar",
    "format_runtime_badge",
    "format_socket_pill",
    "format_state_badge",
    "group_paired_sessions",
    "handle_approval_drawer_key",
    "lookup_keybinding",
    "render_approval_drawer",
    "render_radar_card",
    "render_radar_summary",
    "resolve_key_action",
    "translate_steering_command",
    "validate_conflict_free",
]
