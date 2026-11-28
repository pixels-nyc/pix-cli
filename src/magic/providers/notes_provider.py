"""notes_provider.py — trix Domain Provider for Notes Vault (~/notes).

Integrates markdown notes, checklists, and frontmatter into trix with:
- Checklists extraction into first-class sub-tasks ([t]).
- Dual breakout: floating Neovim ([f] via smart-open) and full editor attach ([Enter]).
- Autonomous agent Hat persona solve dispatch ([a]).
- Fast in-memory vault caching with mtime watcher.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base_provider import (
    BaseProvider,
    get_visible_width,
    launch_breakout_floating,
    launch_breakout_terminal,
    truncate_ansi,
)

CHECKBOX_RE = re.compile(r"^\s*-\s*\[([ xX])\]\s*(.*)$")


def resolve_notes_vault_dir() -> Path:
    env_dir = os.environ.get("TASKS_NOTES_DIR") or os.environ.get("NOTES_DIR")
    if env_dir and os.path.exists(env_dir):
        return Path(env_dir)
    p_home = Path.home() / "notes"
    if p_home.exists():
        return p_home
    p_config = Path.home() / ".config" / "calendar" / "notes"
    if p_config.exists():
        return p_config
    p_home.mkdir(parents=True, exist_ok=True)
    return p_home


resolve_notes_vault_path = resolve_notes_vault_dir


class NotesProvider(BaseProvider):
    """Provider for Notes Vault view in trix (F4)."""

    def __init__(self, vault_path: Optional[Path] = None):
        super().__init__(
            name="Notes Vault",
            shortcut="F4",
            description="Markdown vault, checklist extraction, and agent prompt ingestion",
        )
        self.vault_dir = Path(vault_path) if vault_path is not None else resolve_notes_vault_dir()
        self._cached_folders: List[Dict[str, Any]] = []
        self._cached_notes: Dict[str, List[Dict[str, Any]]] = {}
        self._cached_mtime: float = 0.0
        self.selected_folder: str = "All"
        self.filter_query: str = ""

    def _refresh_cache_if_needed(self) -> None:
        now = time.monotonic()
        if (now - self.last_cache_time) < 1.0:
            return

        vault = self.vault_dir
        if not vault.exists():
            self._cached_folders = []
            self._cached_notes = {}
            self.last_cache_time = now
            return

        try:
            mtime = os.path.getmtime(vault)
            if mtime == self._cached_mtime and self._cached_notes:
                self.last_cache_time = now
                return

            folders_set = set()
            notes_by_folder: Dict[str, List[Dict[str, Any]]] = {"All": []}

            for root, dirs, files in os.walk(vault):
                rel_dir = os.path.relpath(root, vault)
                f_name = "Root" if rel_dir == "." else os.path.basename(root)
                if not rel_dir.startswith("."):
                    folders_set.add(f_name)

                for f in sorted(files):
                    if f.endswith(".md") and not f.startswith("."):
                        f_path = Path(root) / f
                        try:
                            content = f_path.read_text(encoding="utf-8", errors="replace")
                            lines = content.splitlines()

                            # Extract title
                            title = f[:-3].replace("_", " ").title()
                            for line in lines[:5]:
                                if line.startswith("# "):
                                    title = line[2:].strip()
                                    break

                            # Parse checklists
                            cb_total = 0
                            cb_done = 0
                            checklists = []
                            for line in lines:
                                m = CHECKBOX_RE.match(line)
                                if m:
                                    cb_total += 1
                                    is_done = (m.group(1).lower() == "x")
                                    if is_done:
                                        cb_done += 1
                                    checklists.append({
                                        "title": m.group(2).strip(),
                                        "done": is_done,
                                    })

                            note_item = {
                                "type": "note",
                                "id": str(f_path),
                                "path": str(f_path),
                                "filename": f,
                                "title": title,
                                "folder": f_name,
                                "size": f_path.stat().st_size,
                                "mtime": f_path.stat().st_mtime,
                                "checklists_total": cb_total,
                                "checklists_done": cb_done,
                                "checklists": checklists,
                                "lines_count": len(lines),
                            }
                            notes_by_folder["All"].append(note_item)
                            notes_by_folder.setdefault(f_name, []).append(note_item)
                        except Exception:
                            pass

            self._cached_folders = [
                {"id": "All", "label": "All Notes", "icon": "📚", "count": len(notes_by_folder.get("All", []))}
            ] + [
                {"id": f, "label": f, "icon": "📁", "count": len(notes_by_folder.get(f, []))}
                for f in sorted(folders_set) if f != "Root"
            ]
            self._cached_notes = notes_by_folder
            self._cached_mtime = mtime
            self.last_cache_time = now
        except Exception:
            self.last_cache_time = now

    def get_col1_items(self) -> List[Dict[str, Any]]:
        self._refresh_cache_if_needed()
        return self._cached_folders or [{"id": "All", "label": "Vault Root", "icon": "📚", "count": 0}]

    def get_col2_items(self, col1_item: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        self._refresh_cache_if_needed()
        folder_id = (col1_item.get("id") if col1_item else "All") or "All"
        self.selected_folder = folder_id

        notes = self._cached_notes.get(folder_id, [])
        if self.filter_query:
            q = self.filter_query.lower()
            notes = [n for n in notes if q in n.get("title", "").lower() or q in n.get("filename", "").lower()]

        items: List[Dict[str, Any]] = []
        for n in notes:
            tot = n.get("checklists_total", 0)
            done = n.get("checklists_done", 0)
            cb_badge = f"\x1b[2;33m[{done}/{tot}]\x1b[0m" if tot else ""

            items.append({
                "type": "note",
                "id": n.get("path"),
                "path": n.get("path"),
                "title": n.get("title"),
                "filename": n.get("filename"),
                "folder": n.get("folder"),
                "checklists_total": tot,
                "checklists_done": done,
                "badge": cb_badge,
                "data": n,
            })

        if not items:
            items.append({
                "type": "note_empty",
                "label": "No notes found in folder",
                "action": "create_note",
            })
            items.append({
                "type": "note_action",
                "label": "➕ Create New Note [n]",
                "action": "create_note",
            })
        return items

    def render_col3(
        self,
        target: Optional[Dict[str, Any]],
        width: int,
        height: int,
    ) -> List[str]:
        if not target or target.get("type") in ("note_empty", "note_action"):
            return self.format_box(
                "NOTES VAULT COCKPIT",
                [
                    "Select a Note in Column 2 to inspect markdown preview.",
                    "",
                    "Vault Directory: " + str(self.vault_dir),
                    "",
                    "Key Shortcuts:",
                    "  [t]       Extract checklist items into sub-tasks (calendar.db)",
                    "  [a]       Spawn autonomous agent (Hat wizard) to solve note",
                    "  [f]       Floating Neovim editor breakout (smart-open)",
                    "  [Enter]   Full editor attach in tmux window",
                    "  [n]       Create new note in selected folder",
                    "  [y]       Yank note path or markdown content",
                    "  [/]       Fuzzy filter notes by title / keyword",
                ],
                width,
            )

        n_data = target.get("data", {})
        path_str = target.get("path") or target.get("id") or ""
        p = Path(path_str) if path_str else None

        if not p or not p.exists():
            return self.format_box("NOTE NOT FOUND", [f"File {path_str} does not exist."], width)

        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            content = f"Error reading note: {e}"

        lines = content.splitlines()
        tot = target.get("checklists_total", 0)
        done = target.get("checklists_done", 0)

        rows: List[str] = [
            f"Note:     \x1b[1;37m{target.get('title', p.name)}\x1b[0m",
            f"File:     {p.name}  │  Folder: \x1b[1;36m{target.get('folder', 'Root')}\x1b[0m",
        ]
        if tot:
            pct = int((done / tot) * 100)
            bar = f"[{'█' * (pct // 10)}{'░' * (10 - pct // 10)}] {done}/{tot} ({pct}%)"
            rows.append(f"Checklist: \x1b[1;33m{bar}\x1b[0m  \x1b[1;36m[t] Extract Sub-Tasks\x1b[0m")
        rows.append("")
        rows.append("Quick Actions:  \x1b[1;32m[f]\x1b[0m Float  \x1b[1;36m[Enter]\x1b[0m Attach  \x1b[1;35m[a]\x1b[0m Hat Solve  \x1b[1;33m[t]\x1b[0m Subtasks")
        rows.append("─" * max(0, width - 6))

        # Render styled markdown lines
        avail_lines = max(3, height - len(rows) - 4)
        for line in lines[:avail_lines]:
            if line.startswith("# "):
                rows.append(f"\x1b[1;36m{line}\x1b[0m")
            elif line.startswith("## "):
                rows.append(f"\x1b[1;33m{line}\x1b[0m")
            elif line.startswith("### "):
                rows.append(f"\x1b[1;35m{line}\x1b[0m")
            else:
                m = CHECKBOX_RE.match(line)
                if m:
                    is_done = (m.group(1).lower() == "x")
                    bullet = "\x1b[1;32m[✓]\x1b[0m" if is_done else "\x1b[1;33m[ ]\x1b[0m"
                    rows.append(f"  {bullet} {m.group(2)}")
                else:
                    rows.append(line)

        box_title = f"NOTE: {p.name}"
        res = self.format_box(box_title, rows, width)
        while len(res) < height:
            res.append(" " * width)
        return res[:height]

    def handle_key(self, key: str, tui: Any, target: Optional[Dict[str, Any]]) -> bool:
        if not target and key not in ('n', '+', '/'):
            return False

        path_str = target.get("path") if target else None

        # [t]: Batch extract checklist items into sub-tasks in calendar.db
        if key in ('t',):
            if not target:
                return False
            cnt = self._extract_checklists_to_tasks(target)
            tui.set_status(f"✓ Extracted {cnt} checklist sub-tasks into tasks.db")
            return True

        # [f]: Floating Neovim breakout via smart-open
        elif key in ('f',):
            if path_str:
                launch_breakout_floating(path_str, mode="edit", width=70, draw_type="scratchpad")
                tui.set_status(f"Launched floating editor for {os.path.basename(path_str)}")
                return True

        # [Enter] / [o]: Open full editor attach in tmux
        elif key in ('\r', '\n', 'o'):
            if path_str:
                launch_breakout_terminal(path_str, mode="edit")
                tui.set_status(f"Opened {os.path.basename(path_str)} in editor")
                return True

        # [a]: Spawn autonomous agent to solve note objectives
        elif key in ('a',):
            if target:
                tui.action_open_spawn_modal("local", is_agent=True)
                tui.set_status(f"Configure Hat agent to execute note objectives")
                return True

        # [n] / [+]: Create new note
        elif key in ('n', '+'):
            new_path = self._create_new_note(self.selected_folder)
            self.invalidate_cache()
            launch_breakout_floating(str(new_path), mode="edit", width=70, draw_type="scratchpad")
            tui.set_status(f"Created note {new_path.name}")
            return True

        # [y]: Yank note path
        elif key in ('y',):
            if path_str:
                tui.action_copy_clipboard(path_str, "note path")
                return True

        return False

    def _extract_checklists_to_tasks(self, target: Dict[str, Any]) -> int:
        """Extract all checklist items in note into calendar.db as sub-tasks."""
        checklists = target.get("data", {}).get("checklists", [])
        if not checklists:
            return 0

        from .tasks_provider import resolve_tasks_db_path
        db_path = resolve_tasks_db_path()
        if not db_path.exists():
            return 0

        title = target.get("title") or "Note Tasks"
        try:
            conn = sqlite3.connect(str(db_path), timeout=2.0)
            cur = conn.cursor()

            # Ensure parent task exists for this note
            cur.execute("SELECT id FROM tasks WHERE title = ?", (title,))
            row = cur.fetchone()
            if row:
                parent_id = row[0]
            else:
                try:
                    cur.execute("""
                        INSERT INTO tasks (title, description, status, priority, role, mode, hat)
                        VALUES (?, ?, 'pending', 'medium', 'BUILDER', 'immediate', 'developer')
                    """, (title, f"Extracted from note: {target.get('path')}"))
                except Exception:
                    cur.execute("""
                        INSERT INTO tasks (title, description, status, priority)
                        VALUES (?, ?, 'pending', 'medium')
                    """, (title, f"Extracted from note: {target.get('path')}"))
                parent_id = cur.lastrowid

            # Create subtasks table if not exists
            cur.execute("""
                CREATE TABLE IF NOT EXISTS task_subtasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT DEFAULT 'pending',
                    position INTEGER DEFAULT 0,
                    hat TEXT DEFAULT 'developer',
                    updated_at REAL DEFAULT (strftime('%s', 'now'))
                )
            """)

            added = 0
            for pos, cb in enumerate(checklists):
                c_title = cb.get("title")
                c_done = cb.get("done", False)
                cur.execute("SELECT id FROM task_subtasks WHERE task_id = ? AND title = ?", (parent_id, c_title))
                if not cur.fetchone():
                    st = "completed" if c_done else "pending"
                    cur.execute(
                        "INSERT INTO task_subtasks (task_id, title, status, position, hat) VALUES (?, ?, ?, ?, 'developer')",
                        (parent_id, c_title, st, pos),
                    )
                    added += 1

            conn.commit()
            conn.close()
            return added
        except Exception:
            return 0

    def _create_new_note(self, folder: str) -> Path:
        target_dir = self.vault_dir if folder in ("All", "Root") else (self.vault_dir / folder)
        target_dir.mkdir(parents=True, exist_ok=True)
        ts = int(time.time())
        name = f"note_{ts}.md"
        p = target_dir / name
        p.write_text(f"# Untitled Note\n\nCreated: {time.strftime('%Y-%m-%d %H:%M')}\n\n## Objectives\n- [ ] Task 1\n- [ ] Task 2\n")
        return p

    def get_footer(self, target: Optional[Dict[str, Any]], width: int) -> str:
        fname = target.get("filename") if target else "Notes"
        footer = (
            f"\x1b[1;30;44m -- NOTES (F4) -- \x1b[0m [{fname}] "
            f"\x1b[1;36m[t]\x1b[0m Extract Tasks  \x1b[1;35m[a]\x1b[0m Hat Solve  "
            f"\x1b[1;32m[f]\x1b[0m Float  \x1b[1;36m[Enter]\x1b[0m Edit  "
            f"\x1b[1;33m[n]\x1b[0m New  \x1b[1;36m[y]\x1b[0m Yank  \x1b[1;37m[F1] Fleet\x1b[0m"
        )
        return truncate_ansi(footer, width)
