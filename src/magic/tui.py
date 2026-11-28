#!/usr/bin/env python3
"""Unified Solo TUI for PiX OS Magic.

Merges Tasks (calendar.db), Notes (~/notes vault), and Calendar events (calendar.db)
into a fast, keyboard-driven terminal dashboard with Hat persona dispatching
(developer, coordinator, operator, tester, researcher) and Hybrid Cascade routing.
"""

from __future__ import annotations

import curses
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_MAGIC_DIR = str(Path(__file__).resolve().parent)
_SRC_ROOT = str(Path(__file__).resolve().parent.parent)
if _MAGIC_DIR not in sys.path:
    sys.path.insert(0, _MAGIC_DIR)
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)

try:
    from magic.dispatcher import spawn_tmux_worker
    from magic.system_one import route_hybrid_cascade
except ImportError:
    try:
        from dispatcher import spawn_tmux_worker
        from system_one import route_hybrid_cascade
    except ImportError:
        spawn_tmux_worker = None
        route_hybrid_cascade = None

try:
    from common.modal_tui import (
        EditorMode,
        FloatingEditor,
        MagicPreloader,
        ModalTaskEditor,
        fetch_task_notes,
        safe_addstr,
        save_task_and_notes,
    )
except ImportError:
    ModalTaskEditor = None
    FloatingEditor = None
    MagicPreloader = None
    fetch_task_notes = None
    save_task_and_notes = None

try:
    from common.tui import (
        ThemePalette,
        GlyphEngine,
        DualPaneLayout,
        BoxedModal,
        ScrollableViewer,
        KeymapHud,
    )
except ImportError:
    try:
        from tui import (
            ThemePalette,
            GlyphEngine,
            DualPaneLayout,
            BoxedModal,
            ScrollableViewer,
            KeymapHud,
        )
    except ImportError:
        ThemePalette = None
        GlyphEngine = None
        DualPaneLayout = None
        BoxedModal = None
        ScrollableViewer = None
        KeymapHud = None

try:
    from magic.worktree_hub import (
        resolve_or_create_entity_worktree,
        get_entity_worktree_status,
        promote_entity_worktree,
        detect_worktree_conflict,
        spawn_ai_arbiter,
        open_conflict_editor,
    )
except ImportError:
    try:
        from worktree_hub import (
            resolve_or_create_entity_worktree,
            get_entity_worktree_status,
            promote_entity_worktree,
            detect_worktree_conflict,
            spawn_ai_arbiter,
            open_conflict_editor,
        )
    except ImportError:
        resolve_or_create_entity_worktree = None
        get_entity_worktree_status = None
        promote_entity_worktree = None
        detect_worktree_conflict = None
        spawn_ai_arbiter = None
        open_conflict_editor = None

try:
    from agent.tui_core import (
        ApprovalDrawerState as _ApprovalDrawerState,
        HarnessSessionView as _HarnessSessionView,
        dispatch_action as _tui_core_dispatch_action,
        format_keybinding_hints as _tui_core_keybinding_hints,
        handle_approval_drawer_key as _handle_approval_drawer_key,
        render_approval_drawer as _render_approval_drawer,
        render_radar_card as _tui_core_render_radar_card,
        resolve_key_action as _tui_core_resolve_key_action,
    )
except ImportError:
    _ApprovalDrawerState = None
    _HarnessSessionView = None
    _tui_core_dispatch_action = None
    _tui_core_keybinding_hints = None
    _handle_approval_drawer_key = None
    _render_approval_drawer = None
    _tui_core_render_radar_card = None
    _tui_core_resolve_key_action = None


def resolve_default_db_path() -> str:
    env_db = os.environ.get("CALENDAR_DB") or os.environ.get("TASKS_DB") or os.environ.get("SYSTEM_CALENDAR_DB_PATH")
    if env_db:
        return env_db
    if os.environ.get("HERMETIC_GUARD") or os.environ.get("PIXOS_TEST"):
        return os.path.join(os.path.expanduser("~/.config/system-menus"), "calendar.db")
    real_home = os.environ.get("REAL_HOME")
    if real_home and (os.path.expanduser("~").startswith("/tmp/") or not os.path.exists(os.path.join(os.path.expanduser("~/.config/system-menus"), "calendar.db"))):
        return os.path.join(real_home, ".config/system-menus", "calendar.db")
    return os.path.join(os.path.expanduser("~/.config/system-menus"), "calendar.db")


def resolve_default_notes_dir() -> str:
    env_notes = os.environ.get("NOTES_DIR") or os.environ.get("TASKS_NOTES_DIR")
    if env_notes:
        return env_notes
    if os.environ.get("HERMETIC_GUARD") or os.environ.get("PIXOS_TEST"):
        return os.path.expanduser("~/notes")
    real_home = os.environ.get("REAL_HOME")
    if real_home and (os.path.expanduser("~").startswith("/tmp/") or not os.path.exists(os.path.expanduser("~/notes"))):
        return os.path.join(real_home, "notes")
    return os.path.expanduser("~/notes")


# Default paths
DEFAULT_DB_PATH = resolve_default_db_path()
DEFAULT_NOTES_DIR = resolve_default_notes_dir()

HATS = [
    ("developer", "Code implementation, bugfixes, test execution"),
    ("coordinator", "Clarifications, requirements, /grill-me, triage"),
    ("operator", "Execution plans, runbooks, work orders, migrations"),
    ("tester", "Test suites, edge cases, regression validation"),
    ("researcher", "Codebase analysis, docs, architecture research"),
]

HARNESSES = ["muse", "agy"]


def safe_addstr(win, y: int, x: int, text: str, attr: int = 0):
    """Safely write string to curses window without raising addwstr ERR on boundaries."""
    try:
        h, w = win.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= w:
            return
        # If on the bottom line, leave at least one empty character at the bottom right
        max_len = w - x - (1 if y == h - 1 else 0)
        if max_len <= 0:
            return
        slice_str = text[:max_len]
        if attr:
            win.addstr(y, x, slice_str, attr)
        else:
            win.addstr(y, x, slice_str)
    except Exception:
        pass


# Live-agent probing lives in magic/agent_live.py (shared with trix);
# these aliases keep existing call sites and tests working unchanged.
try:
    from magic.agent_live import (
        resolve_agent_info,
        tmux_sessions as tui_tmux_sessions,
        reset_badge_cache as tui_reset_badge_cache,
    )
except ImportError:  # pragma: no cover - direct-script fallback
    from agent_live import (
        resolve_agent_info,
        tmux_sessions as tui_tmux_sessions,
        reset_badge_cache as tui_reset_badge_cache,
    )


def parse_note_tree_items(note_path: str) -> List[Dict[str, Any]]:
    """Parse headings and checklist items from a note file for hierarchical tree navigation."""
    items = []
    p = Path(note_path)
    if not p.exists() or not p.is_file():
        return items
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                raw = line.rstrip()
                stripped = raw.strip()
                if stripped.startswith("## "):
                    items.append({
                        "type": "heading",
                        "title": stripped[3:].strip(),
                        "line_num": idx + 1,
                        "raw": raw,
                    })
                elif stripped.startswith("- [ ]") or stripped.startswith("* [ ]"):
                    items.append({
                        "type": "checklist",
                        "title": stripped[5:].strip(),
                        "checked": False,
                        "line_num": idx + 1,
                        "raw": raw,
                    })
                elif stripped.startswith("- [x]") or stripped.startswith("- [X]") or stripped.startswith("* [x]"):
                    items.append({
                        "type": "checklist",
                        "title": stripped[5:].strip(),
                        "checked": True,
                        "line_num": idx + 1,
                        "raw": raw,
                    })
    except Exception:
        pass
    return items


def toggle_note_checklist(note_path: str, line_number: int) -> bool:
    """Toggle a markdown checklist item (- [ ] <-> - [x]) on disk at line_number (1-based)."""
    p = Path(note_path)
    if not p.exists() or not p.is_file():
        return False
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if not (1 <= line_number <= len(lines)):
            return False
        line = lines[line_number - 1]
        if "- [ ]" in line:
            lines[line_number - 1] = line.replace("- [ ]", "- [x]", 1)
        elif "- [x]" in line:
            lines[line_number - 1] = line.replace("- [x]", "- [ ]", 1)
        elif "- [X]" in line:
            lines[line_number - 1] = line.replace("- [X]", "- [ ]", 1)
        elif "* [ ]" in line:
            lines[line_number - 1] = line.replace("* [ ]", "* [x]", 1)
        elif "* [x]" in line:
            lines[line_number - 1] = line.replace("* [x]", "* [ ]", 1)
        else:
            return False
        with open(p, "w", encoding="utf-8") as f:
            f.writelines(lines)
        return True
    except Exception:
        return False


def toggle_subtask_status(subtask_id: int, current_status: str, db_path: Optional[str] = None) -> bool:
    """Toggle subtask status between pending and completed."""
    target_db = Path(db_path or DEFAULT_DB_PATH)
    if not target_db.exists():
        return False
    new_status = "pending" if current_status == "completed" else "completed"
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        with conn:
            conn.execute("UPDATE task_breakdowns SET status = ? WHERE id = ?", (new_status, subtask_id))
        conn.close()
        return True
    except Exception:
        return False


def toggle_task_status(task_id: int, current_status: str, db_path: Optional[str] = None) -> bool:
    """Toggle task status between pending and completed."""
    target_db = Path(db_path or DEFAULT_DB_PATH)
    if not target_db.exists():
        return False
    new_status = "pending" if current_status == "completed" else "completed"
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        with conn:
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (new_status, task_id))
        conn.close()
        return True
    except Exception:
        return False


def fetch_task_connections(task_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetch DAG / tree connections for a task from calendar.db."""
    target_db = Path(db_path or DEFAULT_DB_PATH)
    if not target_db.exists():
        return []
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT src_node_id, dst_node_id FROM task_connections WHERE parent_task_id = ?",
            (task_id,)
        ).fetchall()
        conns = [{"src": r["src_node_id"], "dst": r["dst_node_id"]} for r in rows]
        conn.close()
        return conns
    except Exception:
        return []


def fetch_tasks(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetch pending and active tasks from calendar.db with agent binding & stream resolution."""
    target_db = Path(db_path or resolve_default_db_path())
    if not target_db.exists():
        return []
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cols = [c[1] for c in cur.execute("PRAGMA table_info(tasks)").fetchall()]
        has_agent_id = "agent_id" in cols
        agent_sel = ", agent_id" if has_agent_id else ""
        query = f"""
            SELECT id, title, description, due_date, priority, status, category, created_at{agent_sel}
            FROM tasks
            WHERE status != 'completed'
            ORDER BY 
                CASE lower(coalesce(priority, 'medium'))
                    WHEN 'urgent' THEN 1
                    WHEN 'high' THEN 2
                    WHEN 'medium' THEN 3
                    WHEN 'low' THEN 4
                    ELSE 5
                END ASC,
                coalesce(due_date, '9999-99-99') ASC
        """
        rows = cur.execute(query).fetchall()
        sub_counts: Dict[int, List[int]] = {}
        try:
            has_breakdowns = cur.execute(
                "SELECT name FROM sqlite_master WHERE name = 'task_breakdowns'"
            ).fetchone() is not None
            if has_breakdowns:
                for tid, total, done in cur.execute(
                    "SELECT task_id, COUNT(*), "
                    "SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) "
                    "FROM task_breakdowns GROUP BY task_id"
                ).fetchall():
                    sub_counts[int(tid)] = [int(done or 0), int(total)]
        except Exception:
            sub_counts = {}
        try:
            all_sessions = tui_tmux_sessions()
        except Exception:
            all_sessions = []
        tasks = []
        for r in rows:
            aid = r["agent_id"] if has_agent_id and "agent_id" in r.keys() else None
            ainfo = resolve_agent_info(aid) if aid else {"liveness": "none", "status": "none"}
            prefix = f"task-{r['id']}-"
            solve_sessions = [s for s in all_sessions if s.startswith(prefix)]

            # Cross-reference with active worktree streams
            wt_info = None
            if get_entity_worktree_status is not None:
                try:
                    wt_info = get_entity_worktree_status("task", {"id": r["id"], "title": r["title"]})
                except Exception:
                    wt_info = None

            if wt_info:
                effective_status = "in_progress (stream)"
            elif ainfo.get("liveness") == "live":
                effective_status = "in_progress"
            else:
                effective_status = r["status"] or "pending"

            tasks.append({
                "id": r["id"],
                "title": r["title"] or f"Task #{r['id']}",
                "description": r["description"] or "",
                "due_date": r["due_date"] or "None",
                "priority": (r["priority"] or "medium").lower(),
                "status": effective_status,
                "category": r["category"] or "general",
                "created_at": r["created_at"] or "",
                "agent_id": aid,
                "agent_info": ainfo,
                "worktree_info": wt_info,
                "solve_sessions": solve_sessions,
                "subtask_counts": tuple(sub_counts.get(r["id"], [0, 0])),
                "tree_key": f"task-{r['id']}",
                "is_parent": True,
            })
        conn.close()
        return tasks
    except Exception:
        return []


def fetch_subtasks(task_id: int, db_path: Optional[str] = None, vault_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetch task breakdowns / subtasks for a task from DB or linked markdown notes."""
    target_db = Path(db_path or resolve_default_db_path())
    subtasks = []
    if target_db.exists():
        try:
            conn = sqlite3.connect(str(target_db), timeout=5.0)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT id, title, status FROM task_breakdowns WHERE task_id = ? ORDER BY id ASC",
                (task_id,)
            ).fetchall()
            subtasks = [{"id": r["id"], "title": r["title"], "status": r["status"]} for r in rows]
            conn.close()
        except Exception:
            pass

    # Fallback to note file checklists if no DB subtasks
    if not subtasks:
        notes_root = None
        if vault_dir:
            notes_root = Path(vault_dir)
        elif not db_path or os.path.abspath(str(db_path)) == os.path.abspath(str(resolve_default_db_path())):
            notes_root = Path(resolve_default_notes_dir())

        if notes_root:
            vault_note = notes_root / "tasks" / f"task-{task_id}.md"
            if vault_note.exists():
                try:
                    with open(vault_note, "r", encoding="utf-8", errors="replace") as f:
                        for line_idx, line in enumerate(f):
                            raw = line.strip()
                            if raw.startswith("- [ ]") or raw.startswith("* [ ]"):
                                subtasks.append({"id": line_idx + 1, "title": raw[5:].strip(), "status": "pending"})
                            elif raw.startswith("- [x]") or raw.startswith("- [X]") or raw.startswith("* [x]"):
                                subtasks.append({"id": line_idx + 1, "title": raw[5:].strip(), "status": "completed"})
                except Exception:
                    pass
    return subtasks


def add_task(
    title: str,
    priority: str = "medium",
    due_date: Optional[str] = None,
    category: str = "magic",
    description: str = "",
    db_path: Optional[str] = None,
) -> Optional[int]:
    """Insert a new task into calendar.db."""
    target_db = Path(db_path or resolve_default_db_path())
    try:
        os.makedirs(target_db.parent, exist_ok=True)
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        with conn:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO tasks (title, priority, due_date, category, description, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'pending', CURRENT_TIMESTAMP)""",
                (title, priority, due_date, category, description)
            )
            task_id = cur.lastrowid
        conn.close()
        return task_id
    except Exception:
        return None


def fetch_notes(vault_dir: Optional[str] = None, limit: int = 150) -> List[Dict[str, Any]]:
    """Scan vault directory for markdown notes with checklists and preview snippet."""
    target_dir = Path(vault_dir or resolve_default_notes_dir())
    if not target_dir.exists():
        return []

    notes = []
    try:
        for p in target_dir.rglob("*.md"):
            if ".git" in p.parts:
                continue
            try:
                st = p.stat()
                notes.append((st.st_mtime, p))
            except Exception:
                continue
    except Exception:
        return []

    # Sort most recently modified first
    notes.sort(key=lambda item: item[0], reverse=True)
    selected_notes = notes[:limit]

    results = []
    for mtime, p in selected_notes:
        rel_path = str(p.relative_to(target_dir))
        title = p.stem
        todos = 0
        dones = 0
        snippet_lines = []
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f):
                    raw = line.rstrip()
                    if idx == 0 and raw.startswith("#"):
                        title = raw.lstrip("#").strip()
                    if idx < 15:
                        snippet_lines.append(raw)
                    if "- [ ]" in raw or "* [ ]" in raw:
                        todos += 1
                    elif "- [x]" in raw or "- [X]" in raw or "* [x]" in raw:
                        dones += 1
        except Exception:
            pass

        results.append({
            "path": str(p),
            "rel_path": rel_path,
            "title": title,
            "mtime": mtime,
            "mtime_str": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
            "todos": todos,
            "dones": dones,
            "snippet": "\n".join(snippet_lines[:12]),
            "tree_key": f"note-{rel_path}",
            "is_parent": True,
        })
    return results


def fetch_events(db_path: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    """Fetch calendar events from calendar.db."""
    target_db = Path(db_path or resolve_default_db_path())
    if not target_db.exists():
        return []
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        query = """
            SELECT id, title, start_time, end_time, description, location
            FROM events
            ORDER BY start_time DESC
            LIMIT ?
        """
        rows = cur.execute(query, (limit,)).fetchall()
        events = []
        for r in rows:
            events.append({
                "id": r["id"],
                "title": r["title"] or f"Event #{r['id']}",
                "start_time": r["start_time"] or "",
                "end_time": r["end_time"] or "",
                "description": r["description"] or "",
                "location": r["location"] or "",
                "tree_key": f"event-{r['id']}",
                "is_parent": True,
            })
        conn.close()
        return events
    except Exception:
        return []


def build_item_prompt(
    item_type: str,
    item: Dict[str, Any],
    hat: str,
    action: str = "solve",
) -> str:
    """Synthesize rich context prompt for agent dispatch."""
    hat_info = dict(HATS).get(hat, "General Agent")

    if item_type == "task":
        prompt = (
            f"[Hat: {hat} ({hat_info})]\n"
            f"Action: {action.upper()}\n"
            f"Target Task #{item['id']}: {item['title']}\n"
            f"Priority: {item.get('priority', 'medium').upper()} | Due: {item.get('due_date', 'None')}\n"
            f"Category: {item.get('category', 'general')}\n\n"
            f"Task Description:\n{item.get('description', '')}\n"
        )
    elif item_type == "note":
        prompt = (
            f"[Hat: {hat} ({hat_info})]\n"
            f"Action: {action.upper()}\n"
            f"Target Vault Note: {item['rel_path']}\n"
            f"Title: {item['title']}\n"
            f"Checklist Status: {item.get('dones', 0)} completed, {item.get('todos', 0)} pending\n\n"
            f"Note Excerpt:\n{item.get('snippet', '')}\n"
        )
    elif item_type == "event":
        prompt = (
            f"[Hat: {hat} ({hat_info})]\n"
            f"Action: {action.upper()}\n"
            f"Target Calendar Event #{item['id']}: {item['title']}\n"
            f"Schedule: {item.get('start_time', '')} -> {item.get('end_time', '')}\n"
            f"Location: {item.get('location', 'None')}\n\n"
            f"Event Description:\n{item.get('description', '')}\n"
        )
    else:
        prompt = f"[Hat: {hat}]\nAction: {action}\n{json.dumps(item)}"

    if action == "grill":
        prompt += (
            "\n[Directive]: Interview the user to clarify ambiguity, dependencies, "
            "acceptance criteria, and next steps before implementing."
        )
    elif action == "plan":
        prompt += (
            "\n[Directive]: Produce a concrete, step-by-step execution roadmap "
            "with subtasks, target files, and test commands."
        )
    elif action == "solve":
        prompt += (
            "\n[Directive]: Execute this item to completion. Verify tests and commit changes."
        )
    elif action == "triage":
        prompt += (
            "\n[Directive]: Triage this item: assess priority, break down scope, and check prerequisites."
        )

    return prompt.strip()


def dispatch_tui_action(
    item_type: str,
    item: Dict[str, Any],
    hat: str,
    harness: str = "muse",
    action: str = "solve",
    workspace: Optional[str] = None,
    dry_run: bool = False,
    attachments: Optional[List[Any]] = None,
    attachment_inputs: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """Route item prompt through Hybrid Cascade and launch background tmux worker.

    attachments: already-resolved Attachment records, appended as an
    "Attached Images" block. attachment_inputs: raw inputs (paths, URLs,
    bytes) resolved via AttachmentResolver. attachments win when both given.
    """
    prompt = build_item_prompt(item_type, item, hat, action=action)

    resolved: List[Any] = []
    if attachments is not None:
        resolved = list(attachments)
    elif attachment_inputs:
        try:
            from magic.attachments import AttachmentResolver
        except ImportError:
            from attachments import AttachmentResolver  # type: ignore
        resolved = AttachmentResolver().resolve(attachment_inputs)
    if resolved:
        try:
            from magic.attachments import format_attachments_block
        except ImportError:
            from attachments import format_attachments_block  # type: ignore
        prompt = prompt + format_attachments_block(resolved)

    if route_hybrid_cascade is not None:
        cascade_res = route_hybrid_cascade(prompt, harness=harness, workspace=workspace, dry_run=dry_run)
    else:
        cascade_res = {"status": "direct", "prompt": prompt, "route": "direct"}

    if cascade_res.get("status") == "quarantined":
        return {
            "success": False,
            "status": "quarantined",
            "reason": cascade_res.get("reason", "Quarantined by safety policy"),
        }

    final_prompt = cascade_res.get("prompt") or prompt

    # Automatically provision isolated worktree with colocated jj if not explicitly supplied
    wt_info = None
    if workspace is None and resolve_or_create_entity_worktree is not None and not dry_run:
        wt_res = resolve_or_create_entity_worktree(item_type, item, hat=hat)
        if wt_res.get("success"):
            workspace = wt_res.get("path")
            wt_info = wt_res

    if dry_run:
        return {
            "success": True,
            "status": "dry_run",
            "prompt": final_prompt,
            "harness": harness,
            "hat": hat,
            "action": action,
            "attachments": [
                {"source": a.source, "mime": a.mime, "name": a.name,
                 "path": a.path} for a in resolved
            ],
        }

    if spawn_tmux_worker is not None:
        spawn_res = spawn_tmux_worker(harness=harness, prompt=final_prompt, workspace=workspace, role=hat)
        return {
            "success": spawn_res.get("success", False),
            "status": "spawned",
            "session_name": spawn_res.get("session_name"),
            "socket": spawn_res.get("socket"),
            "worker_id": spawn_res.get("worker_id"),
            "harness": harness,
            "hat": hat,
            "worktree": wt_info,
        }

    return {
        "success": True,
        "status": "mock_spawned",
        "harness": harness,
        "hat": hat,
        "session_name": f"{harness}-mock-session",
    }


class UnifiedTUIState:
    """Manages active tabs, cached data, selections, filter query, tree expansion, and active hat/harness."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        vault_dir: Optional[str] = None,
    ):
        self.db_path = db_path or resolve_default_db_path()
        self.vault_dir = vault_dir or resolve_default_notes_dir()
        self.active_tab = 0  # 0: Tasks, 1: Notes, 2: Calendar
        self.hat_idx = 0     # default HATS[0] = developer
        self.harness_idx = 0 # default HARNESSES[0] = muse
        self.tasks: List[Dict[str, Any]] = []
        self.notes: List[Dict[str, Any]] = []
        self.events: List[Dict[str, Any]] = []
        self.selected_indices = [0, 0, 0]
        self.expanded_items: set[str] = set()
        self.active_pane: int = 0  # 0: tree list, 1: preview / radar HUD
        self.filter_query = ""
        self.status_message = "Ready. Use [1-3/Tab] switch, [Space] Expand, [x] Toggle, [Enter] Solve, [g] Grill, [p] Plan."
        self.status_kind = "info"
        self.refresh()

    def refresh(self):
        """Reload all data from disk and SQLite."""
        tui_reset_badge_cache()
        self.tasks = fetch_tasks(self.db_path)
        self.notes = fetch_notes(self.vault_dir)
        self.events = fetch_events(self.db_path)
        self._clamp_selections()

    @property
    def active_hat(self) -> str:
        return HATS[self.hat_idx % len(HATS)][0]

    @property
    def active_harness(self) -> str:
        return HARNESSES[self.harness_idx % len(HARNESSES)]

    def cycle_hat(self):
        self.hat_idx = (self.hat_idx + 1) % len(HATS)
        hat_name, hat_desc = HATS[self.hat_idx]
        self.set_status(f"Active Hat: {hat_name} ({hat_desc})", "info")

    def toggle_harness(self):
        self.harness_idx = (self.harness_idx + 1) % len(HARNESSES)
        self.set_status(f"Active Harness: {self.active_harness}", "info")

    def set_harness(self, name: str):
        if name in HARNESSES:
            self.harness_idx = HARNESSES.index(name)
            self.set_status(f"Active Harness set to {name}", "info")

    def set_status(self, msg: str, kind: str = "info"):
        self.status_message = msg
        self.status_kind = kind

    def switch_tab(self, tab_idx: int):
        self.active_tab = max(0, min(2, tab_idx))
        self._clamp_selections()

    def _clamp_selections(self):
        for i in range(3):
            items = self.get_visible_items(i)
            if not items:
                self.selected_indices[i] = 0
            else:
                self.selected_indices[i] = max(0, min(len(items) - 1, self.selected_indices[i]))

    def get_visible_items(self, tab_idx: Optional[int] = None) -> List[Dict[str, Any]]:
        target_tab = self.active_tab if tab_idx is None else tab_idx
        q = self.filter_query.strip().lower()

        flattened: List[Dict[str, Any]] = []

        if target_tab == 0:
            for t in self.tasks:
                if q and not (q in t["title"].lower() or q in t["description"].lower() or q in t["category"].lower()):
                    continue
                flattened.append(t)
                # Expand subtasks if expanded
                if t.get("tree_key") in self.expanded_items:
                    subs = fetch_subtasks(t["id"], db_path=self.db_path, vault_dir=self.vault_dir)
                    for s in subs:
                        flattened.append({
                            "is_child": True,
                            "tree_key": f"subtask-{t['id']}-{s['id']}",
                            "parent_key": t.get("tree_key"),
                            "parent_id": t["id"],
                            "subtask_id": s["id"],
                            "title": s["title"],
                            "status": s["status"],
                        })
        elif target_tab == 1:
            for n in self.notes:
                if q and not (q in n["title"].lower() or q in n["rel_path"].lower() or q in n["snippet"].lower()):
                    continue
                flattened.append(n)
                # Expand headings and checklists if expanded
                if n.get("tree_key") in self.expanded_items:
                    items = parse_note_tree_items(n["path"])
                    for it in items:
                        flattened.append({
                            "is_child": True,
                            "tree_key": f"noteitem-{n['rel_path']}-{it['line_num']}",
                            "parent_key": n.get("tree_key"),
                            "note_path": n["path"],
                            "line_num": it["line_num"],
                            "item_type": it["type"],
                            "checked": it.get("checked"),
                            "title": it["title"],
                        })
        else:
            for e in self.events:
                if q and not (q in e["title"].lower() or q in e["description"].lower() or q in e["location"].lower()):
                    continue
                flattened.append(e)

        return flattened

    def toggle_expand(self):
        """Toggle expand/collapse of the currently highlighted item."""
        item = self.current_item()
        if not item:
            return
        if item.get("is_child"):
            pk = item.get("parent_key")
            if pk and pk in self.expanded_items:
                self.expanded_items.remove(pk)
                self.set_status(f"Collapsed tree section.", "info")
                self._clamp_selections()
            return

        tk = item.get("tree_key")
        if not tk:
            return
        if tk in self.expanded_items:
            self.expanded_items.remove(tk)
            self.set_status(f"Collapsed {item.get('title', '')[:30]}.", "info")
        else:
            self.expanded_items.add(tk)
            self.set_status(f"Expanded {item.get('title', '')[:30]}.", "info")
        self._clamp_selections()

    def toggle_check(self) -> bool:
        """Toggle checkbox of highlighted subtask or markdown checklist item."""
        item = self.current_item()
        if not item:
            return False
        if item.get("is_child"):
            if item.get("subtask_id"):
                ok = toggle_subtask_status(item["subtask_id"], item.get("status", "pending"), db_path=self.db_path)
                if ok:
                    self.refresh()
                    self.set_status(f"Toggled subtask: {item.get('title', '')[:30]}", "success")
                    return True
            elif item.get("note_path") and item.get("line_num"):
                ok = toggle_note_checklist(item["note_path"], item["line_num"])
                if ok:
                    self.refresh()
                    self.set_status(f"Toggled note checklist: {item.get('title', '')[:30]}", "success")
                    return True
        elif self.active_tab == 0 and item.get("id"):
            ok = toggle_task_status(item["id"], item.get("status", "pending"), db_path=self.db_path)
            if ok:
                self.refresh()
                self.set_status(f"Toggled Task #{item['id']} status.", "success")
                return True
        return False

    def promote_note_child_to_task(self) -> Optional[int]:
        """Convert a highlighted note checklist child item directly into a task."""
        item = self.current_item()
        if not item or not item.get("is_child") or not item.get("note_path"):
            return None
        title = item.get("title", "").strip()
        if not title:
            return None
        tid = add_task(
            title=title,
            priority="medium",
            category="notes",
            description=f"Promoted from {Path(item['note_path']).name}:L{item.get('line_num')}",
            db_path=self.db_path,
        )
        if tid:
            self.refresh()
            self.set_status(f"Promoted checklist item to Task #{tid}!", "success")
            return tid
        return None

    def current_item(self) -> Optional[Dict[str, Any]]:
        items = self.get_visible_items()
        idx = self.selected_indices[self.active_tab]
        if 0 <= idx < len(items):
            return items[idx]
        return None

    def move_selection(self, delta: int):
        items = self.get_visible_items()
        if not items:
            return
        cur = self.selected_indices[self.active_tab]
        new_idx = max(0, min(len(items) - 1, cur + delta))
        self.selected_indices[self.active_tab] = new_idx

    def current_item_type(self) -> str:
        if self.active_tab == 0:
            return "task"
        elif self.active_tab == 1:
            return "note"
        return "event"


class UnifiedTUIApp:
    """Curses interface renderer and input loop."""

    def __init__(self, state: UnifiedTUIState):
        self.state = state

    def run(self, stdscr):
        try:
            curses.curs_set(0)
        except Exception:
            pass
        try:
            stdscr.nodelay(False)
            stdscr.keypad(True)
            curses.start_color()
            curses.use_default_colors()
        except Exception:
            pass

        # Initialize color pairs
        try:
            curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLUE)    # Header / Active Tab
            curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_CYAN)    # Selected row
            curses.init_pair(3, curses.COLOR_RED, -1)                     # Urgent / High priority
            curses.init_pair(4, curses.COLOR_YELLOW, -1)                  # Medium priority
            curses.init_pair(5, curses.COLOR_GREEN, -1)                   # Low priority / Success
            curses.init_pair(6, curses.COLOR_CYAN, -1)                    # Checklists / Subheadings
            curses.init_pair(7, curses.COLOR_MAGENTA, -1)                 # Harness badge
            curses.init_pair(8, curses.COLOR_BLACK, curses.COLOR_GREEN)   # Success Toast
            curses.init_pair(9, curses.COLOR_WHITE, curses.COLOR_RED)     # Error Toast
        except Exception:
            pass

        while True:
            self.draw(stdscr)
            try:
                ch = stdscr.getch()
            except KeyboardInterrupt:
                break

            if ch in (ord('q'), 27):  # 'q' or ESC
                break
            elif ch in (ord('1'), ord('2'), ord('3')):
                self.state.switch_tab(ch - ord('1'))
            elif ch in (ord('\t'),):  # Tab key
                self.state.switch_tab((self.state.active_tab + 1) % 3)
            elif ch in (curses.KEY_DOWN, ord('j')):
                self.state.move_selection(1)
            elif ch in (curses.KEY_UP, ord('k')):
                self.state.move_selection(-1)
            elif ch in (curses.KEY_NPAGE,):
                self.state.move_selection(10)
            elif ch in (curses.KEY_PPAGE,):
                self.state.move_selection(-10)
            elif ch == ord('h'):
                self._modal_hat_picker(stdscr)
            elif ch in (ord('m'), ord('a')):
                if ch == ord('m'):
                    self.state.set_harness("muse")
                else:
                    self.state.set_harness("agy")
            elif ch == ord('r'):
                self.state.refresh()
                self.state.set_status("Refreshed tasks, notes, and calendar data.", "info")
            elif ch == ord('/'):
                self._prompt_filter(stdscr)
            elif ch == ord('i') and self.state.active_tab == 0:
                item = self.state.current_item()
                if item and ModalTaskEditor:
                    editor = ModalTaskEditor(task=item, db_path=self.state.db_path, vault_dir=self.state.vault_dir)
                    res = editor.run(stdscr)
                    if res:
                        self.state.refresh()
                        self.state.set_status(f"Updated Task #{res.get('id', item['id'])}.", "success")
                elif ModalTaskEditor:
                    editor = ModalTaskEditor(task=None, db_path=self.state.db_path, vault_dir=self.state.vault_dir)
                    res = editor.run(stdscr)
                    if res:
                        self.state.refresh()
                        self.state.set_status(f"Created Task #{res.get('id', 'new')}.", "success")
            elif ch in (ord('o'), ord('n')) and self.state.active_tab == 0:
                if ModalTaskEditor:
                    editor = ModalTaskEditor(task=None, db_path=self.state.db_path, vault_dir=self.state.vault_dir)
                    res = editor.run(stdscr)
                    if res:
                        self.state.refresh()
                        self.state.set_status(f"Created Task #{res.get('id', 'new')}.", "success")
                else:
                    self._prompt_new_task(stdscr)
            elif ch == ord('e') and self.state.active_tab == 0:
                item = self.state.current_item()
                if item and FloatingEditor and fetch_task_notes and save_task_and_notes:
                    atts = fetch_task_notes(item["id"], db_path=self.state.db_path)
                    res = FloatingEditor.open_external_editor(item, attachments=atts)
                    if res:
                        save_task_and_notes(res, res.get("attachments", atts), db_path=self.state.db_path)
                        self.state.refresh()
                        self.state.set_status(f"Edited Task #{item['id']} with Neovim.", "success")
            elif ch == ord(' '):  # Space key -> toggle expand/collapse
                self.state.toggle_expand()
            elif ch in (ord('\n'), ord('\r'), curses.KEY_ENTER):
                item = self.state.current_item()
                if self.state.active_tab == 0 and item and item.get("agent_info", {}).get("liveness") == "live":
                    self._attach_to_agent(item, stdscr)
                elif item and item.get("is_child"):
                    self.state.toggle_check()
                else:
                    self._execute_action("solve")
            elif ch in (ord('a'), ord('A')) and self.state.active_tab == 0:
                item = self.state.current_item()
                if item and item.get("agent_info", {}).get("liveness") == "live":
                    self._attach_to_agent(item, stdscr)
                else:
                    self.state.set_harness("agy")
            elif ch in (ord('x'), ord('X')):
                item = self.state.current_item()
                if self.state.active_tab == 0 and item and item.get("agent_info", {}).get("liveness") == "live":
                    self._kill_agent(item)
                else:
                    self.state.toggle_check()
            elif ch in (ord('w'), ord('W')):
                item = self.state.current_item()
                if item and get_entity_worktree_status:
                    itype = "task" if self.state.active_tab == 0 else ("note" if self.state.active_tab == 1 else "calendar")
                    wt_info = get_entity_worktree_status(itype, item)
                    if wt_info:
                        self._launch_worktree_terminal(wt_info["path"])
                    else:
                        self.state.set_status("No active worktree provisioned for this item.", "info")
            elif ch == ord('P'):
                item = self.state.current_item()
                if item and get_entity_worktree_status and promote_entity_worktree:
                    itype = "task" if self.state.active_tab == 0 else ("note" if self.state.active_tab == 1 else "calendar")
                    wt_info = get_entity_worktree_status(itype, item)
                    if wt_info:
                        self.state.set_status(f"Promoting {wt_info['slug']} to trunk (verifying tests)...", "info")
                        self.draw(stdscr)
                        res = promote_entity_worktree(wt_info["slug"])
                        if res.get("success"):
                            self.state.refresh()
                            self.state.set_status(f"Promoted {wt_info['slug']} to trunk successfully!", "success")
                        elif res.get("status") == "conflict" or res.get("has_conflict"):
                            self.state.refresh()
                            self.state.set_status(f"⚡ Conflict in {wt_info['slug']}: Press [c] for AI Arbiter, [e] for Neovim", "error")
                        else:
                            self.state.set_status(f"Promotion failed: {res.get('error', 'error')}", "error")
                    else:
                        self.state.set_status("No worktree found to promote.", "error")
            elif ch == ord('g'):
                self._execute_action("grill")
            elif ch == ord('p'):
                self._execute_action("plan")
            elif ch == ord('t'):
                item = self.state.current_item()
                if item and item.get("is_child") and item.get("note_path"):
                    self.state.promote_note_child_to_task()
                else:
                    self._execute_action("triage")
            elif ch == ord('?'):
                self._show_keymap_hud(stdscr)
            elif _tui_core_resolve_key_action and _tui_core_resolve_key_action(ch):
                self._handle_shared_tui_action(_tui_core_resolve_key_action(ch), stdscr)
            elif ch == ord('c'):
                item = self.state.current_item()
                itype = "task" if self.state.active_tab == 0 else ("note" if self.state.active_tab == 1 else "calendar")
                wt_info = get_entity_worktree_status(itype, item) if item and get_entity_worktree_status else None
                cinfo = detect_worktree_conflict(Path(wt_info["path"])) if wt_info and detect_worktree_conflict else {}
                if cinfo.get("has_conflict") and spawn_ai_arbiter:
                    arb_res = spawn_ai_arbiter(wt_info["slug"])
                    if arb_res.get("success"):
                        self.state.set_status(f"⚡ Spawned Coordinator Arbiter in {arb_res.get('session')}", "success")
                    else:
                        self.state.set_status(f"Arbiter spawn failed: {arb_res.get('error')}", "error")
                else:
                    self.state.filter_query = ""
                    self.state.refresh()
                    self.state.set_status("Filter cleared.", "info")

    def _attach_to_agent(self, item, stdscr):
        agent = item.get("agent_info")
        if not agent or agent.get("liveness") != "live":
            self.state.set_status("No live agent to attach to.", "error")
            return
        sock = agent.get("socket")
        sess = agent.get("session")
        if not sock or not sess:
            self.state.set_status("Invalid agent socket or session.", "error")
            return

        if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
            foot_bin = shutil.which("foot") or shutil.which("kitty") or shutil.which("alacritty")
            if foot_bin:
                try:
                    subprocess.Popen([
                        foot_bin, "-a", "floating-window",
                        "-T", f"PiX OS Agent: {sess}",
                        "tmux", "-S", sock, "attach", "-t", sess
                    ])
                    self.state.set_status(f"Launched floating window attached to {sess} ({sock})", "success")
                    return
                except Exception as e:
                    self.state.set_status(f"Failed to launch terminal window: {e}", "error")
                    return

        curses.endwin()
        try:
            subprocess.run(["tmux", "-S", sock, "attach", "-t", sess])
        except Exception:
            pass
        finally:
            stdscr.refresh()
            self.state.refresh()

    def _launch_worktree_terminal(self, path: str):
        if not os.path.exists(path):
            self.state.set_status(f"Worktree path does not exist: {path}", "error")
            return
        foot_bin = shutil.which("foot") or shutil.which("kitty") or shutil.which("alacritty")
        if foot_bin and (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
            try:
                subprocess.Popen([
                    foot_bin, "-a", "floating-window",
                    "-T", f"Worktree: {Path(path).name}",
                    "-D", path,
                ])
                self.state.set_status(f"Launched floating terminal in {path}", "success")
                return
            except Exception as e:
                self.state.set_status(f"Failed to launch terminal: {e}", "error")
                return
        self.state.set_status(f"Worktree at: {path}", "info")

    def _kill_agent(self, item):
        agent = item.get("agent_info")
        if not agent or agent.get("liveness") != "live":
            self.state.set_status("No live agent to stop.", "error")
            return
        sock = agent.get("socket")
        sess = agent.get("session")
        if sock and sess:
            try:
                subprocess.run(["tmux", "-S", sock, "kill-session", "-t", sess], capture_output=True)
                self.state.refresh()
                self.state.set_status(f"Stopped agent session {sess}.", "success")
            except Exception as e:
                self.state.set_status(f"Failed to stop agent: {e}", "error")

    def _execute_action(self, action: str):
        item = self.state.current_item()
        if not item:
            self.state.set_status(f"No item selected to {action}.", "error")
            return

        item_type = self.state.current_item_type()
        hat = self.state.active_hat
        if action == "grill":
            hat = "coordinator"
        elif action == "plan":
            hat = "operator"

        harness = self.state.active_harness
        self.state.set_status(f"Dispatching [{hat}] on {harness} ({action.upper()})...", "info")

        res = dispatch_tui_action(
            item_type=item_type,
            item=item,
            hat=hat,
            harness=harness,
            action=action,
        )

        if res.get("success"):
            sess = res.get("session_name", "unknown")
            sock = res.get("socket", "")
            self.state.set_status(
                f"Spawned [{hat}] on {harness}! Attach: tmux -S {sock} attach -t {sess}",
                "success"
            )
        else:
            reason = res.get("reason", "Unknown failure")
            self.state.set_status(f"Dispatch failed: {reason}", "error")

    def _prompt_filter(self, stdscr):
        curses.echo()
        curses.curs_set(1)
        h, w = stdscr.getmaxyx()
        prompt_win = curses.newwin(3, max(20, w - 4), max(0, h - 4), 2)
        prompt_win.box()
        safe_addstr(prompt_win, 0, 2, " Filter / Search ")
        safe_addstr(prompt_win, 1, 2, "Query: ")
        prompt_win.refresh()
        try:
            val = prompt_win.getstr(1, 9, max(1, w - 16)).decode("utf-8", "ignore").strip()
            self.state.filter_query = val
            self.state._clamp_selections()
            self.state.set_status(f"Filter set to: '{val}'" if val else "Filter cleared.", "info")
        except Exception:
            pass
        curses.noecho()
        curses.curs_set(0)

    def _prompt_new_task(self, stdscr):
        curses.echo()
        curses.curs_set(1)
        h, w = stdscr.getmaxyx()
        prompt_win = curses.newwin(4, max(30, w - 4), max(0, h - 5), 2)
        prompt_win.box()
        safe_addstr(prompt_win, 0, 2, " Quick Add Task (calendar.db) ")
        safe_addstr(prompt_win, 1, 2, "Title: ")
        prompt_win.refresh()
        try:
            title = prompt_win.getstr(1, 9, max(1, w - 16)).decode("utf-8", "ignore").strip()
            if title:
                tid = add_task(title=title, priority="medium", db_path=self.state.db_path)
                self.state.refresh()
                self.state.set_status(f"Task #{tid} added successfully!", "success")
            else:
                self.state.set_status("Task creation cancelled.", "info")
        except Exception:
            pass
        curses.noecho()
        curses.curs_set(0)

    def _modal_hat_picker(self, stdscr):
        h, w = stdscr.getmaxyx()
        modal_h = min(12, max(6, h - 4))
        modal_w = min(60, max(20, w - 4))
        start_y = max(1, (h - modal_h) // 2)
        start_x = max(1, (w - modal_w) // 2)

        win = curses.newwin(modal_h, modal_w, start_y, start_x)
        win.keypad(True)
        cur = self.state.hat_idx

        while True:
            win.erase()
            win.box()
            safe_addstr(win, 0, 2, " Select Active Hat Persona ")
            for idx, (name, desc) in enumerate(HATS):
                line = f"{name.upper():<12} - {desc}"
                line = line[:modal_w - 4]
                attr = curses.color_pair(2) if idx == cur else curses.A_NORMAL
                safe_addstr(win, idx + 2, 2, line, attr)

            safe_addstr(win, modal_h - 2, 2, "[Enter] Select  [Esc/q] Cancel")
            win.refresh()

            ch = win.getch()
            if ch in (ord('q'), 27):
                break
            elif ch in (curses.KEY_UP, ord('k')):
                cur = (cur - 1) % len(HATS)
            elif ch in (curses.KEY_DOWN, ord('j')):
                cur = (cur + 1) % len(HATS)
            elif ch in (ord('\n'), ord('\r'), curses.KEY_ENTER):
                self.state.hat_idx = cur
                name, desc = HATS[cur]
                self.state.set_status(f"Active Hat set to {name} ({desc})", "info")
                break

    def _show_keymap_hud(self, stdscr):
        h, w = stdscr.getmaxyx()
        modal_h = min(20, max(10, h - 4))
        modal_w = min(74, max(30, w - 4))
        start_y = max(1, (h - modal_h) // 2)
        start_x = max(1, (w - modal_w) // 2)

        win = curses.newwin(modal_h, modal_w, start_y, start_x)
        win.keypad(True)
        keymaps = [
            ("Tab / 1-3", "Switch view (Tasks / Notes / Calendar)"),
            ("j / k, Up/Dn", "Move selection cursor"),
            ("Space", "Toggle expand / collapse tree items"),
            ("x", "Toggle checklist checkbox or subtask status"),
            ("t", "Promote note checklist item to Task in calendar.db"),
            ("Enter", "Solve task / Attach to live agent session"),
            ("g / p", "Grill interview / Plan with Hat persona"),
            ("w", "Open terminal in isolated stream worktree"),
            ("P", "Promote stream worktree into trunk (gated by tests)"),
            ("c / e", "AI Arbiter / Neovim conflict editor on ⚡ CONFLICT"),
            ("i / o", "Modal task editor / Quick-add new task"),
            ("h", "Select active Hat persona (Developer, Coordinator, ...)"),
            ("m / a", "Toggle active harness (muse, agy)"),
            ("/, r", "Filter search / Refresh all data"),
            ("q, Esc", "Quit Magic Solo TUI"),
        ]
        if _tui_core_keybinding_hints:
            keymaps.extend(_tui_core_keybinding_hints())

        while True:
            win.erase()
            win.box()
            safe_addstr(win, 0, 2, " Magic Solo TUI Keymap & Navigation ")
            for idx, (keys, desc) in enumerate(keymaps[:modal_h - 4]):
                safe_addstr(win, idx + 2, 2, f"  {keys:<15} : {desc}"[:modal_w - 4])
            safe_addstr(win, modal_h - 2, 2, "Press any key to close...")
            win.refresh()
            win.getch()
            break

    def _handle_shared_tui_action(self, action: Optional[str], stdscr=None) -> None:
        if not action:
            return
        item = self.state.current_item() or {}
        if _HarnessSessionView is not None:
            view = _HarnessSessionView.from_dict({
                **item,
                "harness": (item.get("agent_info") or {}).get("harness") or self.state.active_harness,
                "hat": self.state.active_hat,
            })
        else:
            view = item
        if action == "approval_queue":
            if _ApprovalDrawerState is not None:
                if not hasattr(self, "_approval_drawer") or self._approval_drawer is None:
                    self._approval_drawer = _ApprovalDrawerState()
                self._approval_drawer.open = True
                self._approval_drawer.steer_mode = False
                self._approval_drawer.target_harness = self.state.active_harness
                self._approval_drawer.target_session = getattr(view, "session", "")
                self._approval_drawer.target_socket = getattr(view, "socket", "")
            self.state.set_status("Approval Queue: no pending approvals.", "info")
            return
        if _tui_core_dispatch_action is None:
            self.state.set_status(f"Action '{action}' unavailable (tui_core not loaded).", "error")
            return
        if action == "steer":
            if _ApprovalDrawerState is not None:
                if not hasattr(self, "_approval_drawer") or self._approval_drawer is None:
                    self._approval_drawer = _ApprovalDrawerState()
                self._approval_drawer.open = True
                self._approval_drawer.steer_mode = True
                self._approval_drawer.target_harness = self.state.active_harness
                self._approval_drawer.target_session = getattr(view, "session", "")
                self._approval_drawer.target_socket = getattr(view, "socket", "")
            if not getattr(view, "session", "") and not getattr(view, "run_id", ""):
                self.state.set_status("Select a live agent session to steer with ':'", "info")
                return
            res = _tui_core_dispatch_action("steer", view, dry_run=True, text="/status")
            self.state.set_status(res.message, "info" if res.ok else "error")
            return
        if action in ("split", "handoff") and not (getattr(view, "session", "") or getattr(view, "run_id", "")):
            self.state.set_status(f"Select a live agent session for '{action}'.", "info")
            return
        res = _tui_core_dispatch_action(action, view, dry_run=True)
        self.state.set_status(res.message, "info" if res.ok else "error")

    def draw(self, stdscr):
        try:
            self._do_draw(stdscr)
        except Exception as e:
            # Fallback safe draw on error
            try:
                stdscr.erase()
                safe_addstr(stdscr, 0, 0, f"TUI draw error: {e}")
                stdscr.refresh()
            except Exception:
                pass

    def _do_draw(self, stdscr):
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 8 or w < 30:
            safe_addstr(stdscr, 0, 0, "Terminal window too small.")
            stdscr.refresh()
            return

        # 1. Header Bar (Row 0)
        tabs_text = f" [1] Tasks ({len(self.state.tasks)})  [2] Notes ({len(self.state.notes)})  [3] Calendar ({len(self.state.events)}) "
        title = "◆ PiX OS Magic Solo TUI  [-- NORMAL --] "
        badges = f" Hat: [{self.state.active_hat.upper()}]  Harness: [{self.state.active_harness.upper()}] "
        header_line = f"{title:<26}{tabs_text}"
        if len(header_line) + len(badges) < w:
            header_line = header_line + " " * (w - len(header_line) - len(badges)) + badges

        safe_addstr(stdscr, 0, 0, header_line.ljust(w), curses.color_pair(1) | curses.A_BOLD)

        # 2. Main split view (Rows 1 to h - 3)
        body_h = max(1, h - 4)
        split_x = max(15, min(w - 15, int(w * 0.55)))
        left_w = max(10, split_x - 1)
        right_w = max(10, w - split_x - 2)

        visible_items = self.state.get_visible_items()
        selected_idx = self.state.selected_indices[self.state.active_tab]

        # Draw Left Pane (Item List)
        left_title = [" Tasks (calendar.db) ", " Notes (~/notes) ", " Calendar Events "][self.state.active_tab]
        if self.state.filter_query:
            left_title += f" [Filter: {self.state.filter_query}] "

        for y in range(1, 1 + body_h):
            if y >= h - 2:
                break
            if y == 1:
                safe_addstr(stdscr, y, 1, left_title[:left_w].ljust(left_w, "-"))
                continue
            item_idx = (y - 2)
            if item_idx < len(visible_items):
                item = visible_items[item_idx]
                is_selected = (item_idx == selected_idx)
                row_str = self._format_list_row(item, left_w)

                attr = curses.color_pair(2) | curses.A_BOLD if is_selected else curses.A_NORMAL
                safe_addstr(stdscr, y, 1, row_str[:left_w].ljust(left_w), attr)
            else:
                safe_addstr(stdscr, y, 1, " " * left_w)

        # Draw Vertical Divider
        for y in range(1, 1 + body_h):
            if y >= h - 2:
                break
            if split_x < w - 1:
                try:
                    stdscr.addch(y, split_x, curses.ACS_VLINE)
                except Exception:
                    pass

        # Draw Right Pane (Item Detail & Preview)
        curr_item = self.state.current_item()
        self._draw_detail_pane(stdscr, curr_item, split_x + 1, 1, right_w, body_h)

        # 3. Status Bar (Row h - 2)
        status_attr = curses.A_NORMAL
        if self.state.status_kind == "success":
            status_attr = curses.color_pair(8) | curses.A_BOLD
        elif self.state.status_kind == "error":
            status_attr = curses.color_pair(9) | curses.A_BOLD

        safe_addstr(stdscr, h - 2, 0, f" {self.state.status_message} ".ljust(w), status_attr)

        # 4. Command Bar (Row h - 1)
        curr_item = self.state.current_item()
        if self.state.active_tab == 0 and curr_item and curr_item.get("agent_info", {}).get("liveness") == "live":
            cmds = "[Tab/1-3] Switch  [Enter/a] Attach  [x] Stop Agent  [w] Worktree  [P] Promote  [i] Edit  [e] Nvim  [o] Add  [h] Hat  [m/a] Harness  [/] Search  [q] Quit"
        else:
            cmds = "[Tab/1-3] Switch  [Enter] Solve  [w] Worktree  [P] Promote  [i] Edit  [e] Nvim  [o] Add  [g] Grill  [p] Plan  [h] Hat  [m/a] Harness  [/] Search  [q] Quit"
        safe_addstr(stdscr, h - 1, 0, cmds.ljust(w - 1))

        stdscr.refresh()

    def _format_list_row(self, item: Dict[str, Any], max_len: int) -> str:
        tab = self.state.active_tab
        # Child row rendering (subtask or note checklist)
        if item.get("is_child"):
            if tab == 0:  # Subtask
                st = item.get("status")
                chk = "[x]" if st == "completed" else "[ ]"
                return f"    ├─ {chk} {item.get('title', '')}"
            elif tab == 1:  # Note heading or checklist
                if item.get("item_type") == "heading":
                    return f"    ├─ ## {item.get('title', '')}"
                chk = "[x]" if item.get("checked") else "[ ]"
                return f"    ├─ {chk} {item.get('title', '')}"
            else:
                return f"    ├─ {item.get('title', '')}"

        # Parent row rendering
        tk = item.get("tree_key")
        is_exp = tk and tk in self.state.expanded_items
        arr = "▼ " if is_exp else "▶ "

        if tab == 0:  # Task
            ainfo = item.get("agent_info") or {}
            is_live = ainfo.get("liveness") == "live"
            wt_info = item.get("worktree_info")
            if is_live:
                harn = (ainfo.get("harness") or "agy")[:3].upper()
                prio = f"⚡{harn:<3}"
            elif wt_info:
                prio = "⚡STRM"
            else:
                prio = f"{item.get('priority', 'med')[:4].upper():<4}"
            tid = f"#{item['id']}"
            title = item.get("title", "")
            row = f" {arr}{prio:<4} {tid:<5} {title}"
            sessions = item.get("solve_sessions") or []
            if len(sessions) > 1:
                row += f" ⚡{len(sessions)}"
            elif len(sessions) == 1 or is_live:
                row += " ⚡"
            if wt_info:
                row += " ⑂"
            done, total = item.get("subtask_counts") or (0, 0)
            if total:
                row += f" ☰ {done}/{total}"
            return row
        elif tab == 1:  # Note
            todos = item.get("todos", 0)
            dones = item.get("dones", 0)
            chk = f"[{dones}/{dones+todos}]" if (todos + dones) > 0 else "     "
            rel = item.get("rel_path", "")
            return f" {arr}{chk} {rel}"
        else:  # Calendar Event
            start = item.get("start_time", "")[:16]
            title = item.get("title", "")
            return f" {arr}{start} {title}"

    def _draw_detail_pane(
        self,
        stdscr,
        item: Optional[Dict[str, Any]],
        x: int,
        y_start: int,
        width: int,
        height: int,
    ):
        header = " Item Details & Preview "
        safe_addstr(stdscr, y_start, x, header[:width].ljust(width, "-"))

        if not item:
            safe_addstr(stdscr, y_start + 2, x + 2, "No item selected.")
            return

        h, w = stdscr.getmaxyx()
        tab = self.state.active_tab
        lines: List[Tuple[str, int]] = []

        if item.get("is_child"):
            if tab == 0:  # Subtask
                st = item.get("status", "pending")
                st_color = curses.color_pair(5) if st == "completed" else curses.color_pair(4)
                lines.append((f"Subtask Item (Parent Task #{item.get('parent_id')}):", curses.A_BOLD))
                lines.append((f"Title: {item.get('title', '')}", curses.color_pair(6) | curses.A_BOLD))
                lines.append((f"Status: {st.upper()}", st_color | curses.A_BOLD))
                lines.append(("", curses.A_NORMAL))
                lines.append(("Actions:", curses.A_UNDERLINE))
                lines.append(("  [x] / [Enter] -> Toggle subtask status (pending <-> completed)", curses.color_pair(5)))
                lines.append(("  [Space]       -> Collapse parent task tree", curses.A_NORMAL))
            elif tab == 1:  # Note child
                itype = item.get("item_type", "checklist")
                lines.append((f"Note Tree Item ({Path(item.get('note_path', '')).name}:L{item.get('line_num')}):", curses.A_BOLD))
                lines.append((f"Title: {item.get('title', '')}", curses.color_pair(6) | curses.A_BOLD))
                if itype == "checklist":
                    chk = "COMPLETED" if item.get("checked") else "PENDING"
                    chk_color = curses.color_pair(5) if item.get("checked") else curses.color_pair(4)
                    lines.append((f"Checklist Status: {chk}", chk_color | curses.A_BOLD))
                    lines.append(("", curses.A_NORMAL))
                    lines.append(("Actions:", curses.A_UNDERLINE))
                    lines.append(("  [x] / [Enter] -> Toggle checklist (- [ ] <-> - [x]) in note", curses.color_pair(5)))
                    lines.append(("  [t]           -> Promote checklist item to Task in calendar.db", curses.color_pair(4) | curses.A_BOLD))
                lines.append(("  [Space]       -> Collapse note tree", curses.A_NORMAL))
            else:
                lines.append((f"Calendar Tree Item: {item.get('title', '')}", curses.A_BOLD))
        elif tab == 0:  # Task
            ainfo = item.get("agent_info") or {}
            is_live = ainfo.get("liveness") == "live"
            wt_info = item.get("worktree_info")
            if is_live:
                status_text = "IN PROGRESS (Agent Live)"
            elif wt_info:
                status_text = "IN PROGRESS (Stream Active)"
            else:
                status_text = item.get("status", "pending")
            lines.append((f"Task ID: #{item['id']} ({status_text})", curses.A_BOLD))
            lines.append((f"Title: {item.get('title', '')}", curses.color_pair(6) | curses.A_BOLD))
            lines.append((f"Priority: {item.get('priority', 'medium').upper()} | Category: {item.get('category', 'general')}", curses.A_NORMAL))
            lines.append((f"Due Date: {item.get('due_date', 'None')} | Created: {item.get('created_at', '')}", curses.A_DIM))

            # Agent Binding & Live Pane Output
            if item.get("agent_id"):
                lines.append(("", curses.A_NORMAL))
                lines.append((f"Agent Binding: {item['agent_id']}", curses.color_pair(4) | curses.A_BOLD))
                if _tui_core_render_radar_card is not None:
                    card_lines = _tui_core_render_radar_card(
                        {
                            **item,
                            "harness": ainfo.get("harness") or self.state.active_harness,
                            "hat": self.state.active_hat,
                        },
                        width=max(20, width - 4),
                    )
                    for cl in card_lines:
                        lines.append((f"  {cl}", curses.color_pair(6)))
                if is_live:
                    harn = ainfo.get("harness", "unknown")
                    sock = ainfo.get("socket", "")
                    lines.append((f"  Status: ● LIVE on {harn} ({sock})", curses.color_pair(5) | curses.A_BOLD))
                    tail = ainfo.get("pane_tail") or []
                    if tail:
                        lines.append(("  Live Agent Output (tmux pane tail):", curses.A_UNDERLINE))
                        for tl in tail:
                            lines.append((f"    {tl}", curses.color_pair(6)))
                else:
                    lines.append((f"  Status: ○ {ainfo.get('status', 'offline')}", curses.A_DIM))

            lines.append(("", curses.A_NORMAL))
            desc = item.get("description", "").strip() or "No description provided."
            lines.append(("Description:", curses.A_UNDERLINE))
            for dl in desc.splitlines()[:5]:
                lines.append((f"  {dl}", curses.A_NORMAL))

            # Fetch subtasks if any
            subtasks = fetch_subtasks(item["id"], db_path=self.state.db_path, vault_dir=self.state.vault_dir)
            if subtasks:
                dones = sum(1 for s in subtasks if s.get("status") == "completed")
                lines.append(("", curses.A_NORMAL))
                lines.append((f"Task Hierarchy Tree ({dones}/{len(subtasks)} subtasks):", curses.A_UNDERLINE))
                for idx, st in enumerate(subtasks[:6]):
                    is_last = (idx == len(subtasks) - 1 or idx == 5)
                    branch = "└─" if is_last else "├─"
                    chk = "[x]" if st["status"] == "completed" else "[ ]"
                    lines.append((f"  {branch} {chk} {st['title']}", curses.A_NORMAL))

            # Fetch task connections (DAG dependencies)
            conns = fetch_task_connections(item["id"], db_path=self.state.db_path)
            if conns:
                lines.append(("", curses.A_NORMAL))
                lines.append(("DAG Dependencies (task_connections):", curses.A_UNDERLINE))
                for c in conns[:4]:
                    lines.append((f"  {c['src']} ──> {c['dst']}", curses.A_NORMAL))

            # Context-aware action hints
            lines.append(("", curses.A_NORMAL))
            if is_live:
                lines.append(("Active Agent Controls:", curses.A_BOLD))
                lines.append(("  [Enter] / [a] -> Attach to live agent session in Foot terminal", curses.color_pair(5) | curses.A_BOLD))
                lines.append(("  [x]           -> Stop running agent session", curses.color_pair(3)))
            else:
                lines.append((f"Dispatch Action with Hat [{self.state.active_hat.upper()}]:", curses.A_BOLD))
                lines.append(("  [Enter] -> Solve task & verify tests", curses.color_pair(5)))
                lines.append(("  [g]     -> Grill interview with coordinator", curses.color_pair(4)))
                lines.append(("  [p]     -> Operator plan & work orders", curses.color_pair(6)))

            lines.append(("", curses.A_NORMAL))
            lines.append(("Modal Edit Controls:", curses.A_BOLD))
            lines.append(("  [i]     -> Modal Form Edit (due, attachments, magic preload)", curses.A_NORMAL))
            lines.append(("  [e]     -> Floating Neovim ($EDITOR) Buffer", curses.A_NORMAL))
            lines.append(("  [o]     -> Quick-Add New Task (Insert Mode)", curses.A_NORMAL))

            # Isolated Worktree & Jujutsu (jj) Status
            if get_entity_worktree_status:
                wt_status = get_entity_worktree_status("task", item)
                if wt_status:
                    lines.append(("", curses.A_NORMAL))
                    lines.append(("Parallel Stream Worktree (git+ / jj):", curses.A_BOLD))
                    lines.append((f"  Path: {wt_status['path']}", curses.A_NORMAL))
                    vcs_label = f"jj (@{wt_status['jj_change_id']})" if wt_status.get("has_jj") and wt_status.get("jj_change_id") else ("jj (colocated)" if wt_status.get("has_jj") else "git")
                    diff = wt_status.get("diffstat") or {}
                    diff_str = f"+{diff.get('insertions', 0)}, -{diff.get('deletions', 0)} ({wt_status.get('status', 'clean')})"
                    stat_col = curses.color_pair(5) if wt_status.get("status") == "clean" else curses.color_pair(4)
                    lines.append((f"  VCS:  ● {vcs_label}  │  Diff: {diff_str}", stat_col | curses.A_BOLD))
                    cinfo = detect_worktree_conflict(Path(wt_status["path"])) if detect_worktree_conflict else {}
                    if cinfo.get("has_conflict"):
                        lines.append((f"  STATUS: ⚡ CONFLICT ({len(cinfo.get('conflicting_files', []))} unresolved files)", curses.color_pair(2) | curses.A_BOLD))
                        lines.append(("  [c]   -> Spawn Coordinator AI Arbiter", curses.color_pair(4) | curses.A_BOLD))
                        lines.append(("  [e]   -> Open Neovim conflict editor", curses.color_pair(6) | curses.A_BOLD))
                    lines.append(("  [w]   -> Open terminal in worktree", curses.color_pair(6)))
                    lines.append(("  [P]   -> Promote worktree to trunk (test gate)", curses.color_pair(5)))

        elif tab == 1:  # Note
            lines.append((f"Note: {item.get('title', '')}", curses.color_pair(6) | curses.A_BOLD))
            lines.append((f"Path: {item.get('rel_path', '')}", curses.A_DIM))
            lines.append((f"Modified: {item.get('mtime_str', '')}", curses.A_DIM))
            todos = item.get("todos", 0)
            dones = item.get("dones", 0)
            if todos + dones > 0:
                lines.append((f"Checklists: {dones} done, {todos} pending", curses.color_pair(6)))
            lines.append(("", curses.A_NORMAL))
            lines.append(("Excerpt:", curses.A_UNDERLINE))
            snippet = item.get("snippet", "")
            for sl in snippet.splitlines()[:10]:
                lines.append((f"  {sl}", curses.A_NORMAL))

            lines.append(("", curses.A_NORMAL))
            lines.append((f"Dispatch Action with Hat [{self.state.active_hat.upper()}]:", curses.A_BOLD))
            lines.append(("  [Enter] -> Solve note & verify tests", curses.color_pair(5)))
            lines.append(("  [g]     -> Grill interview with coordinator", curses.color_pair(4)))
            lines.append(("  [p]     -> Operator plan & work orders", curses.color_pair(6)))

        else:  # Calendar Event
            lines.append((f"Event: {item.get('title', '')}", curses.color_pair(6) | curses.A_BOLD))
            lines.append((f"Start: {item.get('start_time', '')}", curses.A_NORMAL))
            lines.append((f"End:   {item.get('end_time', '')}", curses.A_NORMAL))
            if item.get("location"):
                lines.append((f"Location: {item['location']}", curses.A_NORMAL))
            lines.append(("", curses.A_NORMAL))
            desc = item.get("description", "").strip() or "No description."
            lines.append(("Details:", curses.A_UNDERLINE))
            for dl in desc.splitlines()[:8]:
                lines.append((f"  {dl}", curses.A_NORMAL))

            lines.append(("", curses.A_NORMAL))
            lines.append((f"Dispatch Action with Hat [{self.state.active_hat.upper()}]:", curses.A_BOLD))
            lines.append(("  [Enter] -> Prepare for event with agent", curses.color_pair(5)))
            lines.append(("  [g]     -> Grill agenda with coordinator", curses.color_pair(4)))
            lines.append(("  [p]     -> Operator plan for event", curses.color_pair(6)))

        curr_y = y_start + 1
        max_y = h - 3
        for text, attr in lines:
            if curr_y >= max_y:
                break
            safe_addstr(stdscr, curr_y, x + 1, text[:width - 2].ljust(width - 2), attr)
            curr_y += 1


def run_unified_tui(
    db_path: Optional[str] = None,
    vault_dir: Optional[str] = None,
    stdscr=None,
    test_mode: bool = False,
) -> int:
    """Launch interactive curses TUI or run state self-check in test mode."""
    if test_mode:
        # In test mode, verify state initialization and actions without curses
        res = dispatch_tui_action(
            item_type="task",
            item={"id": 1, "title": "Test Task", "priority": "high", "description": "Unit test item"},
            hat="developer",
            harness="muse",
            action="solve",
            dry_run=True,
        )
        return 0 if res.get("success") else 1

    state = UnifiedTUIState(db_path=db_path, vault_dir=vault_dir)

    app = UnifiedTUIApp(state)
    if stdscr:
        app.run(stdscr)
    else:
        curses.wrapper(app.run)
    return 0


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(run_unified_tui(test_mode=True))
    sys.exit(run_unified_tui())
