#!/usr/bin/env python3
"""Neovim Modal Interaction Engine & Magic Pre-Loader for PiX OS.

Provides shared modal state management (-- NORMAL -- vs -- INSERT -- / -- EDIT --),
interactive form fields with safe curses text rendering, floating $EDITOR spawn,
and Magic workspace context pre-loading (Git branch/status, test command, vault notes).
Reused across `tasks`, `magic`, `notes`, and `calendar`.
"""

from __future__ import annotations

import curses
from datetime import datetime
from enum import Enum
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_CALENDAR_DB = os.path.expanduser("~/.config/system-menus/calendar.db")
DEFAULT_NOTES_DIR = os.path.expanduser("~/notes")


class EditorMode(str, Enum):
    NORMAL = "NORMAL"
    INSERT = "INSERT"
    EDIT = "EDIT"
    COMMAND = "COMMAND"


def safe_addstr(win, y: int, x: int, text: str, attr: int = 0):
    """Safely write string to curses window without raising addwstr ERR on boundaries."""
    try:
        h, w = win.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= w:
            return
        # Leave lower-right character untouched on the last row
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


class MagicPreloader:
    """Extracts workspace context (Git branch, status, tests, vault notes) for preloading."""

    @staticmethod
    def get_git_info(repo_dir: Optional[str] = None) -> Dict[str, str]:
        cwd = repo_dir or os.getcwd()
        branch = "unknown"
        status_summary = "clean"
        try:
            b_proc = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=cwd, capture_output=True, text=True, timeout=2.0
            )
            if b_proc.returncode == 0 and b_proc.stdout.strip():
                branch = b_proc.stdout.strip()

            s_proc = subprocess.run(
                ["git", "status", "--short"],
                cwd=cwd, capture_output=True, text=True, timeout=2.0
            )
            if s_proc.returncode == 0:
                lines = [l.strip() for l in s_proc.stdout.splitlines() if l.strip()]
                if lines:
                    status_summary = f"{len(lines)} uncommitted file(s)"
                else:
                    status_summary = "clean"
        except Exception:
            pass
        return {"branch": branch, "status": status_summary}

    @staticmethod
    def detect_test_cmd(repo_dir: Optional[str] = None) -> str:
        cwd = Path(repo_dir or os.getcwd())
        if (cwd / "pytest.ini").exists() or (cwd / "tests").is_dir() or (cwd / "cli/tests").is_dir():
            return "pixos test restore" if (cwd / "cli/bin/pixos").exists() else "pytest"
        if (cwd / "Cargo.toml").exists():
            return "cargo test"
        if (cwd / "package.json").exists():
            return "npm test"
        return "pytest"

    @staticmethod
    def find_recent_notes(vault_dir: Optional[str] = None, limit: int = 3) -> List[Tuple[str, str]]:
        vdir = Path(vault_dir or DEFAULT_NOTES_DIR)
        if not vdir.exists():
            return []
        notes = []
        try:
            for p in vdir.rglob("*.md"):
                if ".git" in p.parts:
                    continue
                try:
                    st = p.stat()
                    notes.append((st.st_mtime, p))
                except Exception:
                    continue
            notes.sort(key=lambda x: x[0], reverse=True)
            results = []
            for _, p in notes[:limit]:
                rel = str(p.relative_to(vdir))
                results.append((p.stem, rel))
            return results
        except Exception:
            return []

    @classmethod
    def generate_preloaded_context(
        cls,
        repo_dir: Optional[str] = None,
        vault_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        git_info = cls.get_git_info(repo_dir)
        test_cmd = cls.detect_test_cmd(repo_dir)
        recent_notes = cls.find_recent_notes(vault_dir, limit=3)

        lines = [
            "",
            "## Preloaded Workspace Context",
            f"- **Git Branch**: `{git_info['branch']}` ({git_info['status']})",
            f"- **Verification Gate**: `{test_cmd}`",
        ]
        if recent_notes:
            lines.append("- **Relevant Notes**:")
            for title, rel in recent_notes:
                lines.append(f"  - [{title}](file://{os.path.expanduser('~/notes')}/{rel})")

        return {
            "snippet": "\n".join(lines),
            "branch": git_info["branch"],
            "status": git_info["status"],
            "test_cmd": test_cmd,
            "suggested_notes": [rel for _, rel in recent_notes],
        }


class FloatingEditor:
    """Spawns $EDITOR on a structured Markdown file with YAML frontmatter."""

    @staticmethod
    def parse_frontmatter(content: str) -> Tuple[Dict[str, Any], str]:
        metadata: Dict[str, Any] = {}
        body = content
        pattern = r"^---\s*\n(.*?)\n---\s*\n(.*)$"
        match = re.match(pattern, content, re.DOTALL)
        if match:
            raw_meta, body = match.group(1), match.group(2)
            for line in raw_meta.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if ":" in line:
                    key, val = line.split(":", 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key == "attachments":
                        metadata["attachments"] = [
                            item.strip().lstrip("-").strip()
                            for item in val.split(",") if item.strip()
                        ]
                    else:
                        metadata[key] = val
        return metadata, body.strip()

    @staticmethod
    def serialize_frontmatter(task: Dict[str, Any], attachments: List[str]) -> str:
        tid = task.get("id", "new")
        title = task.get("title") or ""
        prio = task.get("priority") or "medium"
        cat = task.get("category") or "general"
        due = task.get("due_date") or "none"
        desc = (task.get("description") or "").strip()
        att_str = ", ".join(attachments)

        lines = [
            "---",
            f"id: {tid}",
            f"title: \"{title}\"",
            f"priority: {prio}",
            f"category: {cat}",
            f"due_date: {due}",
            f"attachments: \"{att_str}\"",
            "---",
            "",
            desc if desc else "## Description\n",
        ]
        return "\n".join(lines)

    @staticmethod
    def resolve_blocking_editor() -> str:
        """Real blocking terminal editor, never a detaching dispatcher.

        VISUAL/EDITOR may point at smart-open style dispatchers that spawn
        a separate window and return instantly — under a suspended curses
        session that blanks the terminal and drops the save. Only accept
        known terminal editors; fall back to nvim/vim/nano.
        """
        def _real(name):
            prog = (name or "").strip().split()
            if not prog:
                return None
            if os.path.basename(prog[0]) in ("nvim", "vim", "vi", "nano", "emacs", "micro", "hx", "helix"):
                return prog[0] if shutil.which(prog[0]) else None
            return None

        editor = (_real(os.environ.get("VISUAL"))
                  or _real(os.environ.get("EDITOR"))
                  or "nvim")
        if not shutil.which(editor):
            editor = "vim" if shutil.which("vim") else "nano"
        return editor

    @classmethod
    def spawn_detached_editor(
        cls,
        task: Dict[str, Any],
        attachments: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Snapshot task to a temp file and open it in a held floating terminal.

        Returns a pending-edit handle {pid, temp_path, task, attachments,
        db_path} without blocking: the caller keeps its curses session up
        and reaps via reap_detached_editor() once the editor exits.
        Uses floating-terminal.sh (same held float as Mod+Ctrl+Return)
        when available, else a raw foot/kitty window tagged floating-window.
        """
        if os.environ.get("PIX_TEST") == "1":
            return None
        att_list = attachments or []
        try:
            with tempfile.NamedTemporaryFile("w+", suffix=".md", delete=False) as tf:
                tf.write(cls.serialize_frontmatter(task, att_list))
                temp_path = tf.name
        except Exception:
            return None
        editor = cls.resolve_blocking_editor()
        title = f"Task Editor (#{task.get('id', 'new')})"
        is_gui = bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))
        float_sh = shutil.which("floating-terminal.sh")
        try:
            if is_gui and float_sh:
                proc = subprocess.Popen(
                    [float_sh, "-e", editor, temp_path],
                    start_new_session=True, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                    env={**os.environ, "FLOAT": "1"})
            elif is_gui:
                foot_bin = shutil.which("foot")
                kitty_bin = shutil.which("kitty")
                if foot_bin:
                    cmd = [foot_bin, "--app-id=floating-window",
                           "-T", title, editor, temp_path]
                elif kitty_bin:
                    cmd = [kitty_bin, "--class=floating-window",
                           f"--title={title}", editor, temp_path]
                else:
                    return None
                proc = subprocess.Popen(
                    cmd, start_new_session=True, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            else:
                # No GUI: caller suspends curses and runs blocking instead.
                try:
                    os.unlink(temp_path)
                except Exception:
                    pass
                return None
        except Exception:
            try:
                os.unlink(temp_path)
            except Exception:
                pass
            return None
        return {"pid": proc.pid, "proc": proc, "temp_path": temp_path,
                "task": dict(task), "attachments": list(att_list)}

    @classmethod
    def reap_detached_editor(
        cls, pending: Optional[Dict[str, Any]]
    ) -> tuple:
        """Poll a spawn_detached_editor() handle.

        Returns (done, result): done False while the editor is still open;
        on exit result is the parsed dict (or None when the save is
        unusable) and the temp file is unlinked.
        """
        if not pending:
            return True, None
        proc = pending.get("proc")
        if proc is not None:
            # poll() reaps the zombie too; kill(pid, 0) alone cannot tell
            # a running editor from an exited-but-unwaited child.
            if proc.poll() is None:
                return False, None  # still editing
        else:
            try:
                os.kill(pending["pid"], 0)
                return False, None  # still editing
            except Exception:
                pass
        temp_path = pending.get("temp_path", "")
        task = pending.get("task", {})
        att_list = pending.get("attachments", [])
        try:
            with open(temp_path, "r", encoding="utf-8", errors="replace") as f:
                saved_content = f.read()
        except Exception:
            saved_content = None
        finally:
            try:
                if temp_path and os.path.exists(temp_path):
                    os.unlink(temp_path)
            except Exception:
                pass
        if saved_content is None:
            return True, None
        try:
            meta, desc = cls.parse_frontmatter(saved_content)
        except Exception:
            return True, None
        return True, {
            "id": task.get("id"),
            "title": meta.get("title") or task.get("title", ""),
            "priority": meta.get("priority") or task.get("priority", "medium"),
            "category": meta.get("category") or task.get("category", "general"),
            "due_date": meta.get("due_date") or task.get("due_date"),
            "description": desc,
            "attachments": meta.get("attachments", att_list),
        }

    @classmethod
    def open_external_editor(
        cls,
        task: Dict[str, Any],
        attachments: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        if os.environ.get("PIX_TEST") == "1":
            return None
        att_list = attachments or []
        initial_content = cls.serialize_frontmatter(task, att_list)

        with tempfile.NamedTemporaryFile("w+", suffix=".md", delete=False) as tf:
            tf.write(initial_content)
            temp_path = tf.name

        editor = cls.resolve_blocking_editor()

        try:
            # Check for graphical session (Wayland/X11) to spawn floating window
            is_gui = bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))
            term_bin = shutil.which("foot") or shutil.which("kitty") or shutil.which("alacritty")

            if is_gui and term_bin:
                cmd = [
                    term_bin, "-a", "floating-window",
                    "-T", f"Task Editor (#{task.get('id', 'new')})",
                    editor, temp_path
                ]
                subprocess.run(cmd, check=True)
            else:
                subprocess.run([editor, temp_path], check=True)

            with open(temp_path, "r", encoding="utf-8", errors="replace") as f:
                saved_content = f.read()

            meta, desc = cls.parse_frontmatter(saved_content)
            result = {
                "id": task.get("id"),
                "title": meta.get("title") or task.get("title", ""),
                "priority": meta.get("priority") or task.get("priority", "medium"),
                "category": meta.get("category") or task.get("category", "general"),
                "due_date": meta.get("due_date") or task.get("due_date"),
                "description": desc,
                "attachments": meta.get("attachments", att_list),
            }
            return result
        except Exception:
            return None
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass


def ensure_task_images_table(db_path: Optional[str] = None) -> None:
    """Create task_images table if missing (file attachments per task).

    The table name is historical (started as images-only); it now stores
    any attached file path plus locate redundancy for moved files."""
    target_db = Path(db_path or DEFAULT_CALENDAR_DB)
    try:
        if not target_db.exists():
            return
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        with conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS task_images (
                       task_id INTEGER NOT NULL,
                       image_path TEXT NOT NULL,
                       mime TEXT DEFAULT '',
                       locate TEXT DEFAULT '',
                       added_at CURRENT_TIMESTAMP,
                       PRIMARY KEY (task_id, image_path))"""
            )
            cols = [r[1] for r in conn.execute("PRAGMA table_info(task_images)")]
            if "locate" not in cols:
                conn.execute("ALTER TABLE task_images ADD COLUMN locate TEXT DEFAULT ''")
            if "mime" not in cols:
                conn.execute("ALTER TABLE task_images ADD COLUMN mime TEXT DEFAULT ''")
        conn.close()
    except Exception:
        pass


def fetch_task_images(task_id: int, db_path: Optional[str] = None) -> List[str]:
    """Fetch attachment paths linked to a task in calendar.db."""
    return [p for p, _ in fetch_task_files(task_id, db_path=db_path)]


def fetch_task_files(task_id: int, db_path: Optional[str] = None) -> List[tuple]:
    """Fetch (path, mime) pairs linked to a task, ordered by path."""
    ensure_task_images_table(db_path)
    target_db = Path(db_path or DEFAULT_CALENDAR_DB)
    if not target_db.exists():
        return []
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT image_path, mime FROM task_images WHERE task_id = ? ORDER BY image_path ASC",
            (task_id,)
        ).fetchall()
        files = [(r[0], r[1] or "") for r in rows]
        conn.close()
        return files
    except Exception:
        return []


def split_images_files(files) -> tuple:
    """Split (path, mime) pairs into (images, files) by mime/extension."""
    images, docs = [], []
    for path, mime in files:
        if (mime or "").startswith("image/") or \
                os.path.splitext(path or "")[1].lower() in IMAGE_EXTENSIONS:
            images.append(path)
        else:
            docs.append(path)
    return images, docs


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def add_task_image(task_id: int, image_path: str, mime: str = "",
                   db_path: Optional[str] = None,
                   locate: str = "") -> bool:
    """Link a file path to a task. Returns True on success.

    `locate` is redundancy text (e.g. `pixos locate resolve` output) used
    when the stored path no longer exists."""
    ensure_task_images_table(db_path)
    target_db = Path(db_path or DEFAULT_CALENDAR_DB)
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO task_images (task_id, image_path, mime, locate) VALUES (?, ?, ?, ?)",
                (task_id, image_path.strip(), mime, locate)
            )
            conn.execute(
                "UPDATE task_images SET mime = ?, locate = ? WHERE task_id = ? AND image_path = ?",
                (mime, locate, task_id, image_path.strip())
            )
        conn.close()
        return True
    except Exception:
        return False


def resolve_task_file(task_id: int, image_path: str, db_path: Optional[str] = None) -> str:
    """Best live path for an attached file: stored path if it exists, else
    the recorded locate redundancy, else a fresh `pixos locate resolve`."""
    if image_path and os.path.exists(image_path):
        return image_path
    target_db = Path(db_path or DEFAULT_CALENDAR_DB)
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        cur = conn.cursor()
        row = cur.execute(
            "SELECT locate FROM task_images WHERE task_id = ? AND image_path = ?",
            (task_id, image_path)).fetchone()
        conn.close()
        if row and row[0]:
            for cand in row[0].splitlines():
                if cand.strip() and os.path.exists(cand.strip()):
                    return cand.strip()
    except Exception:
        pass
    try:
        import shutil
        import subprocess
        pixos_bin = shutil.which("pixos")
        if pixos_bin:
            proc = subprocess.run(
                [pixos_bin, "locate", "resolve", image_path, "--json"],
                capture_output=True, text=True, timeout=8)
            if proc.returncode == 0 and proc.stdout.strip():
                import json
                payload = json.loads(proc.stdout)
                cur_path = payload.get("current") or ""
                if cur_path and os.path.exists(cur_path):
                    return cur_path
                for entry in payload.get("chain") or []:
                    if isinstance(entry, str) and os.path.exists(entry):
                        return entry
    except Exception:
        pass
    return image_path


def remove_task_image(task_id: int, image_path: str, db_path: Optional[str] = None) -> bool:
    """Unlink an image path from a task. Returns True on success."""
    ensure_task_images_table(db_path)
    target_db = Path(db_path or DEFAULT_CALENDAR_DB)
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        with conn:
            conn.execute(
                "DELETE FROM task_images WHERE task_id = ? AND image_path = ?",
                (task_id, image_path)
            )
        conn.close()
        return True
    except Exception:
        return False


def fetch_task_notes(task_id: int, db_path: Optional[str] = None) -> List[str]:
    """Fetch note paths linked to a task in calendar.db."""
    target_db = Path(db_path or DEFAULT_CALENDAR_DB)
    if not target_db.exists():
        return []
    try:
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT note_path FROM task_notes WHERE task_id = ? ORDER BY note_path ASC",
            (task_id,)
        ).fetchall()
        notes = [r[0] for r in rows]
        conn.close()
        return notes
    except Exception:
        return []


def save_task_and_notes(
    task_data: Dict[str, Any],
    attachments: List[str],
    db_path: Optional[str] = None,
) -> Optional[int]:
    """Save task row and synchronize task_notes attachments in calendar.db."""
    target_db = Path(db_path or DEFAULT_CALENDAR_DB)
    try:
        os.makedirs(target_db.parent, exist_ok=True)
        conn = sqlite3.connect(str(target_db), timeout=5.0)
        with conn:
            cur = conn.cursor()
            tid = task_data.get("id")
            title = task_data.get("title", "Untitled Task")
            prio = task_data.get("priority", "medium")
            due = task_data.get("due_date")
            cat = task_data.get("category", "general")
            desc = task_data.get("description", "")

            if tid is not None:
                cur.execute(
                    """UPDATE tasks SET title = ?, priority = ?, due_date = ?, category = ?, description = ?, updated_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (title, prio, due, cat, desc, tid)
                )
            else:
                cur.execute(
                    """INSERT INTO tasks (title, priority, due_date, category, description, status, created_at)
                       VALUES (?, ?, ?, ?, ?, 'pending', CURRENT_TIMESTAMP)""",
                    (title, prio, due, cat, desc)
                )
                tid = cur.lastrowid

            # Sync task_notes
            cur.execute("DELETE FROM task_notes WHERE task_id = ?", (tid,))
            for att in attachments:
                if att and att.strip():
                    cur.execute(
                        "INSERT OR IGNORE INTO task_notes (task_id, note_path) VALUES (?, ?)",
                        (tid, att.strip())
                    )
        conn.close()
        return tid
    except Exception:
        return None


class ModalTaskEditor:
    """Interactive modal form for editing/inserting tasks with Neovim modal hotkeys."""

    def __init__(
        self,
        task: Optional[Dict[str, Any]] = None,
        db_path: Optional[str] = None,
        vault_dir: Optional[str] = None,
    ):
        self.task = dict(task) if task else {}
        self.is_new = self.task.get("id") is None
        self.db_path = db_path or DEFAULT_CALENDAR_DB
        self.vault_dir = vault_dir or DEFAULT_NOTES_DIR

        self.title = self.task.get("title", "")
        self.priority = (self.task.get("priority") or "medium").lower()
        self.category = self.task.get("category", "general") or "general"
        self.due_date = self.task.get("due_date", "") or ""
        self.description = self.task.get("description", "") or ""

        # Load initial attachments from task_notes
        if not self.is_new and "attachments" not in self.task:
            self.attachments = fetch_task_notes(self.task["id"], self.db_path)
        else:
            self.attachments = list(self.task.get("attachments", []))

        self.active_field = 0  # 0: title, 1: priority, 2: category, 3: due, 4: attaches, 5: description
        self.field_count = 6
        self.mode = EditorMode.EDIT if not self.is_new else EditorMode.INSERT
        self.status_msg = "Tab: next field | ←/→: move | Esc: save/done"
        # Cursor offsets per editable field (title/category/due/description),
        # measured in characters from the start of the value.
        self._cursors = {"title": len(self.title), "category": len(self.category),
                         "due_date": len(self.due_date), "description": len(self.description)}
        # Snapshot for Esc-cancel-when-untouched.
        self._initial = {
            "title": self.title, "priority": self.priority,
            "category": self.category, "due_date": self.due_date,
            "description": self.description,
            "attachments": list(self.attachments),
        }

    def _is_dirty(self):
        cur = {
            "title": self.title, "priority": self.priority,
            "category": self.category, "due_date": self.due_date,
            "description": self.description,
            "attachments": list(self.attachments),
        }
        return cur != self._initial

    @staticmethod
    def _classify_esc(stdscr):
        """'lone' | 'sequence' | 'double': what followed an ESC press.

        Terminals/keypads curses doesn't recognize deliver Home/End/arrows
        as a bare 27 plus trailing bytes — those must not cancel the form.
        But a second 27 arriving in the window is a fast double-Esc, which
        forces exit (it is never part of a navigation sequence here).
        """
        import time
        # Grace loop so a sequence split across writes fully arrives
        # (nested tmux/ssh stacks pace bytes tens of ms apart). A lone
        # ESC misread cancels the form and drops the user's edits, so
        # only call it lone after the full quiet window.
        def _poll():
            try:
                return stdscr.getch()
            except Exception:
                return -1

        deadline = time.time() + 0.15
        try:
            stdscr.nodelay(True)
            try:
                nxt = _poll()
                while nxt == -1 and time.time() < deadline:
                    time.sleep(0.01)
                    nxt = _poll()
                if nxt == -1:
                    return "lone"
                # A second ESC in the window is a fast double-Esc: force
                # exit, do NOT swallow it as sequence trailing.
                trailing_is_esc = (nxt == 27)
                # Drain the rest of the sequence so its bytes never land
                # in the field as typed characters.
                while nxt != -1:
                    nxt = _poll()
                    if nxt == 27:
                        trailing_is_esc = True
            finally:
                stdscr.nodelay(False)
        except Exception:
            return "lone"
        return "double" if trailing_is_esc else "sequence"

    @staticmethod
    def _is_lone_esc(stdscr):
        """Back-compat wrapper: True only for a confirmed lone ESC."""
        return ModalTaskEditor._classify_esc(stdscr) == "lone"

    def _save_snap(self):
        return (self.title, self.priority, self.category,
                self.due_date, self.description, tuple(self.attachments))

    def _try_save(self, force=False):
        """(done, result): commit when dirty, else (True, None).

        Never raises and never traps: first failure stays open for a
        retry, a second consecutive attempt on identical content cancels.
        With force=True (double-Esc) a failed save cancels at once —
        force means exit, even at the cost of unsaved edits.
        """
        if not self._is_dirty():
            return True, None
        try:
            return True, self._commit_result()
        except Exception as e:
            if force:
                self._failed_save_snap = None
                return True, None
            snap = self._save_snap()
            if getattr(self, "_failed_save_snap", None) == snap:
                self._failed_save_snap = None
                return True, None
            self._failed_save_snap = snap
            self.status_msg = f"Save failed: {e} (retry, or Esc again: cancel)"
            return False, None

    def _confirm_save(self, stdscr):
        """Small confirm dialog on Enter: 'save' | 'advance' | 'stay'."""
        h, w = stdscr.getmaxyx()
        box_w = min(52, max(30, w - 6))
        box_h = 6
        sy = max(0, (h - box_h) // 2)
        sx = max(0, (w - box_w) // 2)
        try:
            win = curses.newwin(box_h, box_w, sy, sx)
        except Exception:
            return "stay"
        try:
            win.box()
            safe_addstr(win, 0, 2, " Confirm ", curses.A_BOLD)
            safe_addstr(win, 1, 2, "Save this task?", curses.A_NORMAL)
            safe_addstr(win, 2, 2, "[Enter] Save  [Tab] Advance  [Esc] Stay",
                        curses.A_DIM)
            safe_addstr(win, 3, 2, "Ctrl+Enter: save now", curses.A_DIM)
            safe_addstr(win, 4, 2, "2×Esc: force exit", curses.A_DIM)
            win.refresh()
            try:
                win.keypad(True)
                ch = win.getch()
            except KeyboardInterrupt:
                return "stay"
        finally:
            try:
                del win
            except Exception:
                pass
        if ch in (10, 13):
            return "save"
        if ch in (ord("\t"), curses.KEY_DOWN, curses.KEY_RIGHT):
            return "advance"
        # Any Esc (lone or sequence-led) dismisses the dialog: Esc means
        # "no", never "save". Anything else also backs out safely.
        return "stay"

    def run(self, stdscr) -> Optional[Dict[str, Any]]:
        curses.curs_set(1)
        stdscr.keypad(True)

        while True:
            self.draw(stdscr)
            try:
                ch = stdscr.getch()
            except KeyboardInterrupt:
                return None

            if ch in (27,):  # ESC: save when dirty, cancel when clean.
                # Sequences (arrows/Home/End) are ignored; a fast second
                # ESC in the probe window forces exit (force=True).
                kind = self._classify_esc(stdscr)
                if kind == "sequence":
                    continue
                done, res = self._try_save(force=(kind == "double"))
                if done:
                    return res
                continue
            elif ch in (ord("\t"), curses.KEY_DOWN):  # Tab / Down: next field
                self.active_field = (self.active_field + 1) % self.field_count
            elif ch in (curses.KEY_BTAB, curses.KEY_UP):  # Shift+Tab / Up: prev field
                self.active_field = (self.active_field - 1) % self.field_count
            elif ch == getattr(curses, "KEY_ENTER", 343) and ch not in (10, 13):
                # Ctrl+Enter anywhere: force save & exit.
                done, res = self._try_save()
                if done:
                    return res
                continue
            elif ch in (13,):  # Enter
                if self.active_field == 1:
                    self._cycle_priority()
                    continue
                if self.active_field == 4:
                    self._pick_attachment(stdscr)
                    continue
                if self.active_field == 5:
                    # Multiline field: Enter adds a line (Ctrl+Enter saves).
                    self._handle_typing(ch)
                    continue
                # Text field: confirm dialog — Save, Advance, or Stay.
                choice = self._confirm_save(stdscr)
                if choice == "save":
                    done, res = self._try_save()
                    if done:
                        return res
                elif choice == "advance":
                    self.active_field = (self.active_field + 1) % self.field_count
                    continue
                continue
            elif ch in (ord("m") - 96, 109):  # Ctrl+M or 'p': Magic Pre-loader
                self._apply_magic_preload()
            elif ch in (ord("p"),) and self.active_field == 5 and not self.description:
                self._apply_magic_preload()
            elif ch in (ord("a"), ord("A")) and self.active_field == 4:
                self._pick_attachment(stdscr)
            elif ch == ord("e") and self.active_field == 0 and not self.title:
                # Hidden option 'e': open external floating editor
                res = FloatingEditor.open_external_editor(self.task, self.attachments)
                if res:
                    self.title = res["title"]
                    self.priority = res["priority"]
                    self.category = res["category"]
                    self.due_date = res["due_date"] or ""
                    self.description = res["description"]
                    self.attachments = res.get("attachments", self.attachments)
                    return self._commit_result()
            elif self.active_field == 1 and ch in (ord(" "), ord("\n")):
                self._cycle_priority()
            else:
                self._handle_typing(ch)

    def _cycle_priority(self):
        prios = ["low", "medium", "high", "urgent"]
        idx = prios.index(self.priority) if self.priority in prios else 1
        self.priority = prios[(idx + 1) % len(prios)]

    def _apply_magic_preload(self):
        preload = MagicPreloader.generate_preloaded_context(vault_dir=self.vault_dir)
        snippet = preload["snippet"]
        if snippet not in self.description:
            self.description = (self.description.strip() + "\n" + snippet).strip()
        # Auto-suggest attachments
        for att in preload["suggested_notes"]:
            if att not in self.attachments:
                self.attachments.append(att)
        self.status_msg = "Preloaded Git & Vault context into description and attachments!"

    def _pick_attachment(self, stdscr):
        notes = MagicPreloader.find_recent_notes(self.vault_dir, limit=10)
        if not notes:
            self.status_msg = "No vault notes found in ~/notes to attach."
            return

        h, w = stdscr.getmaxyx()
        modal_h = min(14, max(8, h - 6))
        modal_w = min(64, max(30, w - 6))
        sy = max(1, (h - modal_h) // 2)
        sx = max(1, (w - modal_w) // 2)

        win = curses.newwin(modal_h, modal_w, sy, sx)
        win.keypad(True)
        cur = 0

        while True:
            win.erase()
            win.box()
            safe_addstr(win, 0, 2, " Attach Vault Note / File ")
            for idx, (title, rel) in enumerate(notes[:modal_h - 4]):
                is_attached = rel in self.attachments
                chk = "[x]" if is_attached else "[ ]"
                line = f"{chk} {title} ({rel})"[:modal_w - 4]
                attr = curses.A_REVERSE if idx == cur else curses.A_NORMAL
                safe_addstr(win, idx + 2, 2, line, attr)

            safe_addstr(win, modal_h - 2, 2, "[Space/Enter] Toggle  [Esc] Done")
            win.refresh()

            ch = win.getch()
            if ch in (27, ord("q")):
                break
            elif ch in (curses.KEY_UP, ord("k")):
                cur = max(0, cur - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                cur = min(len(notes) - 1, cur + 1)
            elif ch in (ord(" "), 10, 13):
                target_rel = notes[cur][1]
                if target_rel in self.attachments:
                    self.attachments.remove(target_rel)
                else:
                    self.attachments.append(target_rel)
        del win

    @staticmethod
    def _scroll_window(value: str, cursor: int, width: int):
        """(visible_text, cursor_x): slice value so cursor stays on screen.

        Left-anchored while it fits; once longer than width, the window
        slides so the cursor sits at least one cell inside the right edge
        (with a ‹/› overflow hint when clipped on either side).
        """
        width = max(4, int(width))
        if len(value) <= width:
            return value, cursor
        start = min(max(0, cursor - width + 2), len(value) - width)
        end = start + width
        vis = value[start:end]
        if start > 0:
            vis = "‹" + vis[1:]
        if end < len(value):
            vis = vis[:-1] + "›"
        return vis, cursor - start

    def _handle_typing(self, ch: int):
        target = None
        if self.active_field == 0:
            target = "title"
        elif self.active_field == 2:
            target = "category"
        elif self.active_field == 3:
            target = "due_date"
        elif self.active_field == 5:
            target = "description"

        if not target:
            return

        curr_val = getattr(self, target) or ""
        pos = max(0, min(self._cursors.get(target, len(curr_val)), len(curr_val)))
        if ch in (curses.KEY_LEFT,):
            self._cursors[target] = max(0, pos - 1)
        elif ch in (curses.KEY_RIGHT,):
            self._cursors[target] = min(len(curr_val), pos + 1)
        elif ch in (curses.KEY_HOME,):
            self._cursors[target] = 0
        elif ch in (curses.KEY_END,):
            self._cursors[target] = len(curr_val)
        elif ch in (curses.KEY_BACKSPACE, 127, ord("\b")):
            if pos > 0:
                setattr(self, target, curr_val[:pos - 1] + curr_val[pos:])
                self._cursors[target] = pos - 1
        elif ch in (curses.KEY_DC,):
            if pos < len(curr_val):
                setattr(self, target, curr_val[:pos] + curr_val[pos + 1:])
        elif ch in (ord("\n"), 10, 13) and target == "description":
            setattr(self, target, curr_val[:pos] + "\n" + curr_val[pos:])
            self._cursors[target] = pos + 1
        elif 32 <= ch <= 126:
            setattr(self, target, curr_val[:pos] + chr(ch) + curr_val[pos:])
            self._cursors[target] = pos + 1

    def _commit_result(self) -> Dict[str, Any]:
        res = {
            "id": self.task.get("id"),
            "title": self.title.strip() or "Untitled Task",
            "priority": self.priority,
            "category": self.category.strip() or "general",
            "due_date": self.due_date.strip() or None,
            "description": self.description.strip(),
            "attachments": self.attachments,
        }
        # Save to database (save_task_notes swallows errors as None:
        # surface that here so callers never mistake a drop for a save).
        saved_id = save_task_and_notes(res, self.attachments, self.db_path)
        if not saved_id:
            raise RuntimeError("could not persist task to " + str(self.db_path))
        res["id"] = saved_id
        return res

    def draw(self, stdscr):
        # No stdscr.erase(): the form is an overlay — the board stays
        # visible around it instead of flashing to a blank screen.
        h, w = stdscr.getmaxyx()
        # Compact-first: one row per field so the form fits a half-view
        # trix tile (~10 rows). Description excerpt only when room allows.
        compact = h < 20
        row_step = 1 if compact else 2
        # Tall screens: grow to show the multiline description excerpt.
        extra_lines = max(0, len(self.description.splitlines()) - 1)
        want = 6 * row_step + 3 + (min(extra_lines, 6) if not compact else 0)
        modal_h = min(max(want, 9), max(9, h - 1))
        modal_w = min(76, max(40, w - 4))
        sy = max(0, (h - modal_h) // 2)
        sx = max(0, (w - modal_w) // 2)

        win = curses.newwin(modal_h, modal_w, sy, sx)
        win.box()

        mode_badge = f"-- {self.mode.value} Task #{self.task.get('id', 'NEW')} --"
        safe_addstr(win, 0, 2, f" {mode_badge} ", curses.A_BOLD)

        desc_first = (self.description.splitlines() or [""])[0]
        field_vals = {
            0: self.title, 2: self.category, 3: self.due_date, 5: desc_first,
        }
        field_names = {0: "title", 2: "category", 3: "due_date", 5: "description"}
        fields = [
            ("Title", self.title or "(empty)"),
            ("Priority", f"[{self.priority.upper()}] (Space)"),
            ("Category", self.category or "(empty)"),
            ("Due", self.due_date or "none"),
            ("Attach", f"{len(self.attachments)} (a)" if self.attachments else "(a to add)"),
            ("Descr", desc_first or "(empty)"),
        ]
        val_x0 = 11  # value text starts after "▶Label  : " + leading space
        val_width = max(4, modal_w - 10 - 1 - 2)

        for idx, (label, val) in enumerate(fields):
            y = 1 + idx * row_step
            if y >= modal_h - 1:
                break
            is_active = (idx == self.active_field)
            prefix = "▶" if is_active else " "
            attr = curses.A_BOLD if is_active else curses.A_NORMAL
            val_attr = curses.A_REVERSE if is_active else curses.A_NORMAL

            safe_addstr(win, y, 1, f"{prefix}{label:<7}:", attr)
            if idx in field_vals and (field_vals[idx] or is_active):
                raw = field_vals[idx] or ""
                if is_active:
                    cur = max(0, min(self._cursors.get(field_names[idx], len(raw)), len(raw)))
                    vis, cx = self._scroll_window(raw, cur, val_width)
                    # Cursor as one highlighted cell: value in plain text,
                    # reverse only under the cursor so position is obvious.
                    cell = vis[cx] if 0 <= cx < len(vis) else " "
                    before, after = vis[:max(0, cx)], vis[max(0, cx) + 1:]
                    vx = 10
                    safe_addstr(win, y, vx, " ", curses.A_NORMAL)
                    vx += 1
                    if before:
                        safe_addstr(win, y, vx, before, curses.A_NORMAL)
                        vx += len(before)
                    safe_addstr(win, y, vx, cell,
                                curses.A_REVERSE | curses.A_BOLD)
                    if after:
                        safe_addstr(win, y, vx + 1, after, curses.A_NORMAL)
                    try:
                        win.move(y, min(val_x0 + cx, modal_w - 2))
                    except Exception:
                        pass
                else:
                    vis, _ = self._scroll_window(raw, len(raw), val_width)
                    safe_addstr(win, y, 10, f" {vis} "[:max(1, modal_w - 13)],
                                curses.A_NORMAL)
            else:
                safe_addstr(win, y, 10, f" {val} "[:max(1, modal_w - 13)], val_attr)

        # Multiline description excerpt only when there is room.
        extra = self.description.splitlines()[1:]
        if extra and modal_h > 6 * row_step + 3:
            y0 = 1 + 6 * row_step
            for i, line in enumerate(extra[:modal_h - y0 - 2]):
                safe_addstr(win, y0 + i, 12, line[:modal_w - 14], curses.A_DIM)

        # Status and help
        safe_addstr(win, modal_h - 2, 2, self.status_msg[:max(1, modal_w - 4)], curses.A_DIM)
        win.refresh()
