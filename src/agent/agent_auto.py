#!/usr/bin/env python3
"""agent_auto.py — Orchestration, Auto-Advance & Cued Agent Management for PiX OS.

Provides:
- Orchestration and Auto-Advance state management.
- Grabbing active agent from focused terminal (Niri) or active tmux pane on 'cue'.
- Auto-entering '/grill-me' and automated interview choices.
- Waybar and GTK quick settings integration.
"""

import copy
import datetime
import os
import sys
import re
import json
import time
import uuid
import shutil
import signal
import stat
import hashlib
import shlex
import subprocess
import unicodedata
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple, Callable

# WO-AUTO-013 strangler facade: definitions live in agent_auto_<domain>
# modules; this file re-exports the full surface (see TestImportSurface).
# Own directory appended (never prepended) so sibling imports work under
# both identities without shadowing the real `agent` package for others.
_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)
import agent_auto_base as _base  # noqa: E402
from agent_auto_base import (  # noqa: E402
    HOME, PIXOS_CONFIG_DIR, STATE_FILE, FALLBACK_STATE_FILE,
    SCRIPTS_DIR, GTK_DIR, TMUX_SOCKETS_DIR, SEND_SUBMIT_SETTLE_SEC,
    parse_pane_prompt, analyze_pane_activity,
    _is_remote_session, _auto_lib, _remote_lib, _arbitration_lib,
    _system_one_lib, _system_one_query, _classifier_query_fn,
)
import agent_auto_audit as _audit  # noqa: E402
from agent_auto_audit import (  # noqa: E402
    AUDIT_FILE_NAME, _AUDIT_TEXT_CAP,
    AUDIT_MAX_BYTES, AUDIT_KEEP_ROTATED,
    PHANTOM_TERMINAL_OUTCOMES, PHANTOM_HOLD_OUTCOMES,
    PHANTOM_WINDOW_SEC, PHANTOM_MAX_ALERTS_PER_RUN,
    PHANTOM_NOTIFY_TITLES,
    _audit_path, _audit_log, read_audit_log, _notify_summary,
    _rotated_paths, _maybe_rotate_audit,
    _notify_session, find_phantom_notifies, run_phantom_watchdog,
)
import agent_auto_state as _state  # noqa: E402
from agent_auto_state import (  # noqa: E402
    DEFAULT_STATE, PROMPT_DEBOUNCE_COOLDOWN, _PROMPT_DEBOUNCE_CACHE,
    _SESSION_DEBOUNCE_PREFIX, PENDING_NUDGE_TTL_SEC, BUSY_FORCE_TTL_SEC,
    AUTO_LEVEL_OFF, AUTO_LEVEL_APPROVALS, AUTO_LEVEL_AUTO,
    AUTO_LEVEL_DEFAULT_ON, AUTO_LEVEL_NAMES,
    auto_level_name, surface_key, parse_surface_key, parse_surface_pin,
    get_auto_level, set_auto_level, effective_auto_level,
    set_surface_level, clear_surface_levels,
    _busy_force_ready, _arm_busy_force, _consume_busy_force,
    _mark_trigger_insistence, _has_trigger_insistence, _take_trigger_insistence,
    _trigger_insistence_path, _busy_force_aliases,
    EXPLICIT_MEMO_TTL_SEC, EXPLICIT_MEMO_MAX_ENTRIES,
    _explicit_memo_get, _explicit_memo_put,
    _ensure_state_dir, locked_auto_state, get_auto_state, save_auto_state, signal_waybar,
    STAGED_DRAFT_TTL_SEC, get_staged_draft, set_staged_draft, clear_staged_draft,
    set_auto_mode, toggle_auto_mode, set_auto_advance, set_auto_interview,
    CHOICE_MODE_ORDER, is_pixie_flows_enabled, set_pixie_flows_enabled,
    toggle_pixie_flows, get_choice_mode, set_choice_mode, cycle_choice_mode,
    set_classifier_interject, set_classifier_model, set_workers_enabled,
    set_workers_max, set_nervous_steering, toggle_nervous_steering,
    set_steering_runner, check_prompt_debounce, mark_prompt_debounced,
    _session_nudged_recently, _disarm_pending_nudge, goal_auto_progress,
    get_session_goal, set_session_goal, clear_session_goals, _eval_goal_state,
)
import agent_auto_verdict as _verdict  # noqa: E402
from agent_auto_verdict import (  # noqa: E402
    PROGRESS_STILLNESS_SEC, _WATCHER_TIMER_RE, _WATCHER_QUEUED_RE,
    _WATCHER_QUEUED_COUNT_RE, _WATCHER_BULLET_RE,
    _SECOND_TIMER_RE, _live_region, _stillness_region,
    _pane_looks_starting, _pane_has_buffered_input,
    _pane_shows_active_markers, _has_second_timer, _terminal_status,
    _idle_progress_decision,
)
import agent_auto_capture as _capture  # noqa: E402
from agent_auto_capture import (  # noqa: E402
    CUE_HARNESS_BINARIES, _INTERPRETER_ARGV0, _PROMPT_GLYPHS_FALLBACK,
    PROGRESS_NUDGE_MAX_CHARS, _find_socket_path, _default_socket_path,
    _tmux_run, _tmux_session_exists, _tmux_target_verified,
    _tmux_socket_names, _tmux_list_panes, _scan_tmux_panes,
    _tmux_session_exists_anywhere, send_keys_to_session,
    _capture_window_text, _capture_tmux_session_text, _capture_agent_text,
    _fetch_transcript_excerpt, _cursor_at_composer_start, _deghost_pane_text,
    _composer_index, _cell_len, _pane_harness_deep, _normalize_harness_name,
    _cmdline_harness, get_process_children, _get_process_cmdline,
    _transcript_updated_ago, _transcript_idle_note,
)
import agent_auto_cue as _cue  # noqa: E402
from agent_auto_cue import (  # noqa: E402
    DEFAULT_GRILL_COMMAND, HARNESS_GRILL_COMMANDS, HARNESS_AUTH_SCOPES,
    _TMUX_CLIENT_VERBS, _TMUX_GLOBAL_VALUE_FLAGS, _TMUX_ARGV0,
    _extract_conv_id_from_text, _extract_conv_id_from_cmdline,
    _extract_conv_id_from_pid_tree, get_focused_niri_window,
    detect_harness_from_text, _app_manifest, harness_standard,
    grill_command_for, _pane_harness, _session_harness,
    grill_command_for_session, get_active_tmux_pane, cue_active_agent,
    focused_window_node,
    _resolve_focused_kitty_window, _tmux_cmdline_is_client,
    _window_tmux_client, _window_tmux_client_cmdline, _parse_tmux_target,
    _resolve_client_session, find_tmux_harness_pane, _window_agent_binary,
    window_harness_argv0,
)
import agent_auto_interview as _interview  # noqa: E402
from agent_auto_interview import (  # noqa: E402
    INTERJECT_THRESHOLD, MIN_PICK_CONFIDENCE, RESCUE_MIN_CONFIDENCE,
    INTERJECT_COOLDOWN, CLASSIFIER_TIMEOUT, AUTO_INTERJECT_THRESHOLD,
    HIGH_RISK_CONFIRM_PATTERNS, PROGRESS_STAGNANT_MAX_TURNS,
    PROGRESS_INTERVIEW_MAX_TURNS,
    PROGRESS_MUTATION_MAX_TURNS, INTERVIEW_CHAIN_MAX_ROUNDS,
    INTERVIEW_CHAIN_SETTLE_SEC, record_interview_qa,
    _record_interview_qa_loaded, _get_record_interview_qa,
    confirm_has_high_risk_markers, classify_prompt_interjection,
    _prompt_hash, _notify_interject, _record_interjection, ack_interject,
    get_workspace_mutation_fingerprint, advance_interview_or_prompt,
    advance_interview_chain, rescue_verdict,
)
import agent_auto_nudge as _nudge  # noqa: E402
from agent_auto_nudge import (  # noqa: E402
    PROGRESS_NUDGE_COOLDOWN_SEC, _confirm_nudge_delivery,
    maybe_nudge_idle_agent,
)
import agent_auto_sync as _sync  # noqa: E402
from agent_auto_sync import (  # noqa: E402
    FLEET_TRIGGER_TIMEOUT_SEC, FLEET_TOGGLE_TIMEOUT_SEC, _run_remote_cmd,
    _parse_delegated_json, push_auto_state, run_remote_trigger,
)
import agent_auto_trigger as _trigger  # noqa: E402
from agent_auto_trigger import (  # noqa: E402
    toggle_focused_auto, trigger_prompt_gen, _run_trigger_pipeline,
    trigger_remote_session, trigger_prompt_fleet, inject_grill_me,
)
import agent_auto_sweep as _sweep  # noqa: E402
from agent_auto_sweep import (  # noqa: E402
    FOLLOW_DAEMON_PID_FILE, RESCUE_DEFAULT_IDLE_MIN, WINDOW_PROCEED_TEXT,
    WINDOW_FOCUS_SETTLE_SEC, WINDOW_ERROR_RE, is_follow_daemon_running,
    ensure_follow_focus_daemon, stop_follow_focus_daemon, set_follow_focus,
    toggle_follow_focus, find_stuck_panes, _delivery_label,
    _window_proceed_send, _type_proceed_into_window, _rescue_window_agent,
    _fire_armed_nudges, rescue_stuck_panes, run_auto_sweep, _follow_flag_on,
    run_follow_focus_daemon,
)
import agent_auto_workers as _workers  # noqa: E402
from agent_auto_workers import (  # noqa: E402
    WORKER_START_GRACE, WORKER_SPAWN_TIMEOUT, WORKERS_KEEP, _hat_bin,
    _default_repo, resolve_worker_repo, _live_runs, match_worker_run,
    refresh_workers, live_workers, spawn_worker,
)
import agent_auto_directive as _directive  # noqa: E402
from agent_auto_directive import (  # noqa: E402
    DIRECTIVES_BASE_DIR, OUTBOX_DIR, ARCHIVE_DIR, AUDIT_FILE as DIRECTIVES_AUDIT_FILE,
    ALLOWED_VERBS, VERBS_REQUIRING_PAYLOAD, MAX_DIRECTIVE_DEPTH, DEFAULT_DIRECTIVE_DEPTH,
    RATE_LIMIT_WINDOW_SEC, RATE_LIMIT_MAX_COUNT,
    ensure_directive_dirs, validate_directive_envelope, format_directive_prompt,
    emit_directive, drain_directives, list_outbox_directives, list_archive_directives,
)


# Progress-based circuit breaker constants

# Classifier interjection policy: a System One query (OpenRouter, pix-auth
# key) decides per prompt whether to auto-answer or interject (notify the
# user and leave the prompt untouched). Any classifier failure degrades to
# the legacy label heuristics so sweeps never break offline.
# Auto-ON (mod+a) policy: the user explicitly accepted automation, so only
# clearly high-stakes prompts hold; everything else answers.
# High-risk markers for the auto-ON routine-confirm heuristic. A confirm
# prompt whose question + visible context matches NONE of these is answered
# yes without consulting the classifier (heuristic-first: the model only
# sees prompts our patterns cannot clear). Matched prompts fall through to
# the model. Deliberately tight: usage/credential-adjacent noise words
# ("token", "quota", "charge") are excluded so routine agent confirms on
# busy panes still auto-answer.


# ---------------------------------------------------------------------------
# Focused Agent Discovery ("Cue" functionality)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Auto Advance, /grill-me & Interview Auto-Entry
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    if "--follow-daemon" in sys.argv:
        _sweep.run_follow_focus_daemon()
    else:
        print(json.dumps(_state.get_auto_state(), indent=2))
