"""PiX OS Magic Package."""
from __future__ import annotations

from .schema_parser import (
    parse_prompt_to_story,
    parse_prompt_to_schema,
    schema_to_json_schema,
    schema_to_typescript,
    story_to_subtasks,
    story_to_agent_prompt,
    register_custom_schema,
    list_available_schemas,
)
from .scenario_evaluator import (
    run_scenario_verification,
    synthesize_scenario_nudge,
    dispatch_scenario_nudge,
    evaluate_task_scenarios,
    read_worktree_acceptance_cache,
    resolve_task_worktree,
)
from .mobility import (
    adopt_process_into_pane,
    check_ptrace_capability,
    freeze_process_tree,
    thaw_process_tree,
    resolve_foreground_tree,
    resolve_cgroup_unit,
    restore_terminal_geometry_and_mouse,
    is_tui_app,
)
from .process_teleport import (
    inspect_process_runtime,
    sanitize_environment,
    load_distro_dictionary,
    resolve_remote_capability,
    probe_remote_binary,
    save_process_teleport_metadata,
    load_process_teleport_metadata,
    clear_process_teleport_metadata,
    teleport_process,
    teleport_process_back,
    is_process_teleported,
)
from .deadopt import (
    deadopt_process,
    save_deadopt_metadata,
    load_deadopt_metadata,
    clear_deadopt_metadata,
    list_deadopt_metadata,
)
from .external_runtimes import (
    list_external_runtimes,
    adopt_external_runtime,
)
from .teleport import (
    teleport_process_runtime,
    teleport_worktree,
    teleport_worktree_back,
    sanitize_and_log_environ,
    resolve_distro_binary,
    create_teleport_tombstone,
)

def main(*args, **kwargs):
    from .magic import main as _main
    return _main(*args, **kwargs)

__all__ = [
    "main",
    "parse_prompt_to_story",
    "parse_prompt_to_schema",
    "schema_to_json_schema",
    "schema_to_typescript",
    "story_to_subtasks",
    "story_to_agent_prompt",
    "register_custom_schema",
    "list_available_schemas",
    "run_scenario_verification",
    "synthesize_scenario_nudge",
    "dispatch_scenario_nudge",
    "evaluate_task_scenarios",
    "read_worktree_acceptance_cache",
    "resolve_task_worktree",
    "adopt_process_into_pane",
    "check_ptrace_capability",
    "freeze_process_tree",
    "thaw_process_tree",
    "resolve_foreground_tree",
    "resolve_cgroup_unit",
    "restore_terminal_geometry_and_mouse",
    "is_tui_app",
    "inspect_process_runtime",
    "sanitize_environment",
    "load_distro_dictionary",
    "resolve_remote_capability",
    "probe_remote_binary",
    "save_process_teleport_metadata",
    "load_process_teleport_metadata",
    "clear_process_teleport_metadata",
    "teleport_process",
    "teleport_process_back",
    "is_process_teleported",
    "teleport_process_runtime",
    "teleport_worktree",
    "teleport_worktree_back",
    "sanitize_and_log_environ",
    "resolve_distro_binary",
    "deadopt_process",
    "save_deadopt_metadata",
    "load_deadopt_metadata",
    "clear_deadopt_metadata",
    "list_deadopt_metadata",
    "list_external_runtimes",
    "adopt_external_runtime",
    "create_teleport_tombstone",
]
