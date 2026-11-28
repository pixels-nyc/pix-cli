#!/usr/bin/env python3
"""Unit tests for Magic Solo TUI 2-Level Expandable Tree, Streams, and Checklists."""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Add cli/src to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import importlib.util

tui_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tui.py")
spec = importlib.util.spec_from_file_location("magic_tui", tui_path)
magic_tui = importlib.util.module_from_spec(spec)
sys.modules["magic_tui"] = magic_tui
spec.loader.exec_module(magic_tui)

UnifiedTUIState = magic_tui.UnifiedTUIState
UnifiedTUIApp = magic_tui.UnifiedTUIApp
fetch_tasks = magic_tui.fetch_tasks
fetch_subtasks = magic_tui.fetch_subtasks
fetch_notes = magic_tui.fetch_notes
parse_note_tree_items = magic_tui.parse_note_tree_items
toggle_note_checklist = magic_tui.toggle_note_checklist
toggle_subtask_status = magic_tui.toggle_subtask_status
toggle_task_status = magic_tui.toggle_task_status
add_task = magic_tui.add_task


class TestMagicTUIDeep(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="pixos-magic-tui-test-")
        self.db_path = os.path.join(self.tmp_dir, "calendar.db")
        self.vault_dir = os.path.join(self.tmp_dir, "notes")
        os.makedirs(self.vault_dir, exist_ok=True)

        # Initialize schema
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                priority TEXT,
                due_date TEXT,
                category TEXT,
                description TEXT,
                status TEXT DEFAULT 'pending',
                agent_id TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE task_breakdowns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER,
                title TEXT,
                status TEXT DEFAULT 'pending'
            )
        """)
        cur.execute("""
            CREATE TABLE task_connections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_task_id INTEGER,
                src_node_id TEXT,
                dst_node_id TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                start_time TEXT,
                end_time TEXT,
                description TEXT,
                location TEXT
            )
        """)
        # Seed test task #1 with 2 subtasks
        cur.execute("INSERT INTO tasks (id, title, priority, status) VALUES (1, 'Implement Tree TUI', 'high', 'pending')")
        cur.execute("INSERT INTO task_breakdowns (task_id, title, status) VALUES (1, 'Add parse_note_tree_items', 'pending')")
        cur.execute("INSERT INTO task_breakdowns (task_id, title, status) VALUES (1, 'Wire toggle_check', 'completed')")

        conn.commit()
        conn.close()

        # Seed test note with headings and checklists
        self.test_note_path = os.path.join(self.vault_dir, "spec.md")
        with open(self.test_note_path, "w", encoding="utf-8") as f:
            f.write("# Specification\n\n## Section 1\n- [ ] Unchecked item 1\n- [x] Checked item 2\n")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_parse_and_toggle_note_checklist(self):
        items = parse_note_tree_items(self.test_note_path)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["type"], "heading")
        self.assertEqual(items[0]["title"], "Section 1")
        self.assertEqual(items[1]["type"], "checklist")
        self.assertFalse(items[1]["checked"])
        self.assertEqual(items[1]["line_num"], 4)
        self.assertEqual(items[2]["type"], "checklist")
        self.assertTrue(items[2]["checked"])
        self.assertEqual(items[2]["line_num"], 5)

        # Toggle item 1: line 4 -> checked
        ok = toggle_note_checklist(self.test_note_path, 4)
        self.assertTrue(ok)
        updated = parse_note_tree_items(self.test_note_path)
        self.assertTrue(updated[1]["checked"])

        # Toggle item 1 back to unchecked
        ok = toggle_note_checklist(self.test_note_path, 4)
        self.assertTrue(ok)
        updated2 = parse_note_tree_items(self.test_note_path)
        self.assertFalse(updated2[1]["checked"])

    def test_subtask_and_task_toggle(self):
        # Toggle subtask 1 from pending -> completed
        ok = toggle_subtask_status(1, "pending", db_path=self.db_path)
        self.assertTrue(ok)
        subs = fetch_subtasks(1, db_path=self.db_path)
        self.assertEqual(subs[0]["status"], "completed")

        # Toggle task 1 from pending -> completed
        ok = toggle_task_status(1, "pending", db_path=self.db_path)
        self.assertTrue(ok)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT status FROM tasks WHERE id = 1").fetchone()
        conn.close()
        self.assertEqual(row[0], "completed")

    def test_2_level_expandable_tree_navigation(self):
        state = UnifiedTUIState(db_path=self.db_path, vault_dir=self.vault_dir)
        state.switch_tab(0)  # Tasks tab

        # Initially, 1 task visible
        visible = state.get_visible_items()
        self.assertEqual(len(visible), 1)
        self.assertEqual(visible[0]["id"], 1)

        # Press Space / toggle_expand on Task #1
        state.toggle_expand()
        self.assertIn("task-1", state.expanded_items)

        # Now Task #1 is expanded into 1 parent + 2 subtasks
        expanded = state.get_visible_items()
        self.assertEqual(len(expanded), 3)
        self.assertFalse(expanded[0].get("is_child", False))
        self.assertTrue(expanded[1].get("is_child", False))
        self.assertEqual(expanded[1]["title"], "Add parse_note_tree_items")
        self.assertTrue(expanded[2].get("is_child", False))
        self.assertEqual(expanded[2]["status"], "completed")

        # Select subtask 1 and toggle it with toggle_check()
        state.selected_indices[0] = 1
        ok = state.toggle_check()
        self.assertTrue(ok)
        # Verify status toggled
        subs = fetch_subtasks(1, db_path=self.db_path)
        self.assertEqual(subs[0]["status"], "completed")

        # Toggle collapse
        state.toggle_expand()
        self.assertNotIn("task-1", state.expanded_items)
        collapsed = state.get_visible_items()
        self.assertEqual(len(collapsed), 1)

    def test_notes_tab_tree_expansion_and_promote(self):
        state = UnifiedTUIState(db_path=self.db_path, vault_dir=self.vault_dir)
        state.switch_tab(1)  # Notes tab

        visible_notes = state.get_visible_items()
        self.assertEqual(len(visible_notes), 1)

        # Expand spec.md
        state.toggle_expand()
        expanded_notes = state.get_visible_items()
        # 1 parent note + 1 heading + 2 checklist items = 4 visible items
        self.assertEqual(len(expanded_notes), 4)

        # Select the unchecked item (index 2)
        state.selected_indices[1] = 2
        cur = state.current_item()
        self.assertTrue(cur.get("is_child"))
        self.assertEqual(cur["title"], "Unchecked item 1")

        # Promote it to a new task in calendar.db
        tid = state.promote_note_child_to_task()
        self.assertIsNotNone(tid)
        self.assertEqual(tid, 2)

        # Verify task #2 exists in calendar.db
        conn = sqlite3.connect(self.db_path)
        cur_row = conn.execute("SELECT id, title, category FROM tasks WHERE id = ?", (tid,)).fetchone()
        conn.close()
        self.assertIsNotNone(cur_row)
        self.assertEqual(cur_row[1], "Unchecked item 1")
        self.assertEqual(cur_row[2], "notes")


class TestMagicTUIRowBadges(unittest.TestCase):
    """GTK mod+t badge parity in the magic unified TUI task rows."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="pixos-magic-badge-test-")
        self.db_path = os.path.join(self.tmp_dir, "calendar.db")
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL, priority TEXT, due_date TEXT,
                category TEXT, description TEXT,
                status TEXT DEFAULT 'pending', agent_id TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE task_breakdowns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER, title TEXT,
                status TEXT DEFAULT 'pending'
            )
        """)
        cur.execute("INSERT INTO tasks (id, title, priority, status) "
                    "VALUES (1, 'Badge task', 'high', 'pending')")
        cur.execute("INSERT INTO task_breakdowns (task_id, title, status) "
                    "VALUES (1, 'sub one', 'pending')")
        cur.execute("INSERT INTO task_breakdowns (task_id, title, status) "
                    "VALUES (1, 'sub two', 'completed')")
        conn.commit()
        conn.close()
        state = UnifiedTUIState(db_path=self.db_path,
                                vault_dir=self.tmp_dir)
        state.active_tab = 0
        self.app = UnifiedTUIApp.__new__(UnifiedTUIApp)
        self.app.state = state

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _row(self, item):
        return self.app._format_list_row(item, 120)

    def test_fetch_annotates_subtask_counts(self):
        with patch.object(magic_tui, "tui_tmux_sessions",
                          return_value=[]):
            tasks = fetch_tasks(db_path=self.db_path)
        self.assertEqual(tasks[0]["subtask_counts"], (1, 2))

    def test_fetch_annotates_solve_sessions(self):
        with patch.object(magic_tui, "tui_tmux_sessions",
                          return_value=["task-1-imme-x", "other",
                                        "task-1-step-y"]):
            tasks = fetch_tasks(db_path=self.db_path)
        self.assertEqual(sorted(tasks[0]["solve_sessions"]),
                         ["task-1-imme-x", "task-1-step-y"])

    def test_row_shows_solve_count(self):
        item = {"id": 1, "title": "Badge task", "priority": "high",
                "tree_key": "task-1", "agent_info": {"liveness": "none"},
                "worktree_info": None, "solve_sessions": ["a", "b"],
                "subtask_counts": (0, 0)}
        self.assertIn("⚡2", self._row(item))

    def test_row_shows_solve_plain_when_single(self):
        item = {"id": 1, "title": "Badge task", "priority": "high",
                "tree_key": "task-1", "agent_info": {"liveness": "none"},
                "worktree_info": None, "solve_sessions": ["a"],
                "subtask_counts": (0, 0)}
        row = self._row(item)
        self.assertIn("⚡", row)
        self.assertNotIn("⚡1", row)

    def test_row_shows_live_agent_without_sessions(self):
        # Assigned-but-idle falls back to the recorded agent liveness.
        item = {"id": 1, "title": "Badge task", "priority": "high",
                "tree_key": "task-1",
                "agent_info": {"liveness": "live", "harness": "muse"},
                "worktree_info": None, "solve_sessions": [],
                "subtask_counts": (0, 0)}
        self.assertIn("⚡", self._row(item))

    def test_row_shows_worktree_fork(self):
        item = {"id": 1, "title": "Badge task", "priority": "high",
                "tree_key": "task-1", "agent_info": {"liveness": "none"},
                "worktree_info": {"slug": "task-1-x",
                                  "path": "/tmp/wt/task-1-x"},
                "solve_sessions": [], "subtask_counts": (0, 0)}
        self.assertIn("⑂", self._row(item))

    def test_row_shows_subtask_counts(self):
        item = {"id": 1, "title": "Badge task", "priority": "high",
                "tree_key": "task-1", "agent_info": {"liveness": "none"},
                "worktree_info": None, "solve_sessions": [],
                "subtask_counts": (1, 2)}
        self.assertIn("☰ 1/2", self._row(item))

    def test_row_idle_matches_legacy_format(self):
        item = {"id": 1, "title": "Badge task", "priority": "high",
                "tree_key": "task-1", "agent_info": {"liveness": "none"},
                "worktree_info": None, "solve_sessions": [],
                "subtask_counts": (0, 0)}
        self.assertEqual(self._row(item), " ▶ HIGH #1    Badge task")

    def test_tmux_sessions_cached_per_refresh(self):
        magic_tui.tui_reset_badge_cache()
        with patch("subprocess.run") as m:
            m.return_value.stdout = "a\nb\n"
            self.assertEqual(magic_tui.tui_tmux_sessions(), ["a", "b"])
            self.assertEqual(magic_tui.tui_tmux_sessions(), ["a", "b"])
            self.assertEqual(m.call_count, 1)
        magic_tui.tui_reset_badge_cache()


if __name__ == "__main__":
    unittest.main()
