"""
PiX OS Subject Engine — Backwards Compatibility Re-export Shim.

The primary implementation has been promoted to the standalone `subject` program:
  cli/src/subject/subject.py
  cli/src/subject/cli.py -> cli/bin/subject

This module re-exports all symbols to ensure seamless backwards compatibility
for existing consumers (wo, plan, spawn, etc.).
"""

from subject.subject import (
    DEFAULT_SUBJECTS,
    ResolvedSubjectScope,
    SubjectBookmark,
    SubjectRegistry,
    find_project_root,
    format_kitty_dnd_drag_out,
    get_subject_registry,
    resolve_subject_scope,
)

__all__ = [
    "DEFAULT_SUBJECTS",
    "ResolvedSubjectScope",
    "SubjectBookmark",
    "SubjectRegistry",
    "find_project_root",
    "format_kitty_dnd_drag_out",
    "get_subject_registry",
    "resolve_subject_scope",
]
