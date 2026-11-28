"""trix Modular Domain Providers & Plugin Ecosystem.

Exports:
- BaseProvider: Abstract protocol for 3-column views & keymaps
- TasksProvider: Tasks, sub-tasks, tiered launch & swarm DAGs (F2)
- NotesProvider: ~/notes vault, checklists, markdown previews & solve (F4)
- CalendarProvider: Agenda, today/upcoming feeds, meeting join & to-task (F5)
- PluginProvider: Modular user plugins from ~/.pixos/plugins (F6)
"""

from .base_provider import (
    BaseProvider,
    get_visible_width,
    launch_breakout_floating,
    launch_breakout_terminal,
    strip_ansi,
    truncate_ansi,
)
from .calendar_provider import CalendarProvider, resolve_calendar_db_path
from .notes_provider import NotesProvider, resolve_notes_vault_path
from .plugin_provider import PluginProvider, resolve_plugin_directories
from .tasks_provider import TasksProvider, resolve_tasks_db_path

__all__ = [
    "BaseProvider",
    "TasksProvider",
    "NotesProvider",
    "CalendarProvider",
    "PluginProvider",
    "strip_ansi",
    "get_visible_width",
    "truncate_ansi",
    "launch_breakout_floating",
    "launch_breakout_terminal",
    "resolve_tasks_db_path",
    "resolve_notes_vault_path",
    "resolve_calendar_db_path",
    "resolve_plugin_directories",
]
