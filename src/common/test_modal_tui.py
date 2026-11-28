#!/usr/bin/env python3
"""Unit tests for the Neovim Modal TUI interaction engine (cli/src/common/modal_tui.py)."""

import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.modal_tui import (
    EditorMode,
    FloatingEditor,
    MagicPreloader,
    ModalTaskEditor,
    fetch_task_notes,
    save_task_and_notes,
)


class TestModalTUIEngine(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp_dir, "calendar.db")
        self.vault_dir = os.path.join(self.tmp_dir, "notes")
        os.makedirs(self.vault_dir, exist_ok=True)

        # Setup test SQLite schema
        conn = sqlite3.connect(self.db_path)
        with conn:
            conn.execute("""
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    description TEXT,
                    due_date TEXT,
                    priority TEXT DEFAULT 'medium',
                    status TEXT DEFAULT 'pending',
                    category TEXT,
                    agent_id TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE task_notes (
                    task_id INTEGER NOT NULL,
                    note_path TEXT NOT NULL,
                    PRIMARY KEY (task_id, note_path)
                )
            """)
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_magic_preloader_git_and_notes(self):
        # Create a mock note in vault
        note_p = Path(self.vault_dir) / "arch.md"
        note_p.write_text("# Architecture Overview\n- [ ] Deploy\n")

        res = MagicPreloader.generate_preloaded_context(vault_dir=self.vault_dir)
        self.assertIn("branch", res)
        self.assertIn("status", res)
        self.assertIn("test_cmd", res)
        self.assertIn("Preloaded Workspace Context", res["snippet"])
        self.assertIn("arch.md", res["suggested_notes"])

    def test_floating_editor_frontmatter_roundtrip(self):
        task = {
            "id": 86,
            "title": "Refactor modal navigation",
            "priority": "high",
            "category": "tui",
            "due_date": "2026-11-01",
            "description": "Implement normal vs insert mode with preloader.",
        }
        attachments = ["tasks/task-86.md", "planning/modal.md"]

        # Serialize
        serialized = FloatingEditor.serialize_frontmatter(task, attachments)
        self.assertIn("id: 86", serialized)
        self.assertIn("priority: high", serialized)
        self.assertIn("attachments: \"tasks/task-86.md, planning/modal.md\"", serialized)

        # Parse back
        meta, body = FloatingEditor.parse_frontmatter(serialized)
        self.assertEqual(meta["id"], "86")
        self.assertEqual(meta["title"], "Refactor modal navigation")
        self.assertEqual(meta["priority"], "high")
        self.assertEqual(meta["attachments"], ["tasks/task-86.md", "planning/modal.md"])
        self.assertIn("Implement normal vs insert mode", body)

    def test_external_editor_ignores_detaching_dispatchers(self):
        # Regression: VISUAL/EDITOR=smart-open detaches the editor instead
        # of blocking, so the TUI suspended curses, returned instantly,
        # and the user saw a blank terminal on `e`.
        task = {"id": 1, "title": "t", "priority": "medium",
                "category": "g", "due_date": None, "description": "d"}
        old_v, old_e = os.environ.get("VISUAL"), os.environ.get("EDITOR")
        old_pix = os.environ.get("PIX_TEST")
        try:
            os.environ.pop("PIX_TEST", None)  # suite sets it; editor early-returns under it
            os.environ["VISUAL"] = "smart-open"
            os.environ["EDITOR"] = "smart-open"
            seen = {}

            import subprocess
            real_run = subprocess.run

            def fake_run(cmd, **kw):
                seen["cmd"] = list(cmd) if isinstance(cmd, (list, tuple)) else cmd
                return real_run(["true"], **{k: v for k, v in kw.items()
                                             if k in ("check", "timeout", "capture_output", "text")})

            subprocess.run = fake_run
            try:
                FloatingEditor.open_external_editor(task, attachments=[])
            finally:
                subprocess.run = real_run
            # Must launch a real blocking editor, never the dispatcher
            # (GUI wraps it in foot/kitty; plain terminal runs it directly).
            self.assertTrue(seen.get("cmd"), "editor was never launched")
            progs = [os.path.basename(str(c)) for c in seen["cmd"]]
            self.assertTrue(any(p in ("nvim", "vim", "vi", "nano") for p in progs),
                            f"no real editor in {seen['cmd']}")
            self.assertNotIn("smart-open", " ".join(str(c) for c in seen["cmd"]))
        finally:
            if old_v is None:
                os.environ.pop("VISUAL", None)
            else:
                os.environ["VISUAL"] = old_v
            if old_e is None:
                os.environ.pop("EDITOR", None)
            else:
                os.environ["EDITOR"] = old_e
            if old_pix is not None:
                os.environ["PIX_TEST"] = old_pix

    def test_detached_editor_reaps_exited_child(self):
        # Regression: kill(pid, 0) reports a zombie (exited but unwaited)
        # as alive, so the reap loop never fired. poll() reaps properly.
        import subprocess
        import tempfile as tf_mod
        import time
        with tf_mod.NamedTemporaryFile("w+", suffix=".md", delete=False) as tf:
            tf.write("---\ntitle: t\n---\n\ndesc\n")
            path = tf.name
        proc = subprocess.Popen(["/bin/sh", "-c", "sleep 0.2"])
        pending = {"pid": proc.pid, "proc": proc, "temp_path": path,
                   "task": {"id": 1, "title": "t"}, "attachments": []}
        done, _ = FloatingEditor.reap_detached_editor(pending)
        self.assertFalse(done, "editor still running; reap must wait")
        time.sleep(0.5)
        done, res = FloatingEditor.reap_detached_editor(pending)
        self.assertTrue(done, "exited editor (zombie) must reap")
        self.assertIsNotNone(res)
        self.assertFalse(os.path.exists(path), "temp file must be cleaned")

    def test_save_task_and_notes_persistence(self):
        task_data = {
            "title": "Build Neovim Modal TUI",
            "priority": "urgent",
            "category": "core",
            "description": "Context preloaded task",
        }
        attachments = ["notes/task-1.md", "notes/arch.md"]

        # Insert new task
        tid = save_task_and_notes(task_data, attachments, self.db_path)
        self.assertIsNotNone(tid)

        # Verify task row
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        row = cur.execute("SELECT id, title, priority FROM tasks WHERE id = ?", (tid,)).fetchone()
        conn.close()
        self.assertEqual(row[1], "Build Neovim Modal TUI")
        self.assertEqual(row[2], "urgent")

        # Verify attached notes
        notes = fetch_task_notes(tid, self.db_path)
        self.assertEqual(len(notes), 2)
        self.assertIn("notes/task-1.md", notes)
        self.assertIn("notes/arch.md", notes)

        # Update task with new attachments
        task_data["id"] = tid
        task_data["title"] = "Build Neovim Modal TUI (Updated)"
        save_task_and_notes(task_data, ["notes/arch.md"], self.db_path)

        updated_notes = fetch_task_notes(tid, self.db_path)
        self.assertEqual(len(updated_notes), 1)
        self.assertEqual(updated_notes[0], "notes/arch.md")

    def test_modal_task_editor_state(self):
        editor = ModalTaskEditor(
            task={"id": 42, "title": "Test Task", "priority": "medium"},
            db_path=self.db_path,
            vault_dir=self.vault_dir,
        )
        self.assertEqual(editor.mode, EditorMode.EDIT)
        self.assertEqual(editor.priority, "medium")

        # Test priority cycle
        editor._cycle_priority()
        self.assertEqual(editor.priority, "high")

        # Test magic preload injection
        editor._apply_magic_preload()
        self.assertIn("Preloaded Workspace Context", editor.description)

        # Test commit
        committed = editor._commit_result()
        self.assertEqual(committed["id"], 42)
        self.assertEqual(committed["priority"], "high")
        self.assertIn("Preloaded Workspace Context", committed["description"])


    def test_modal_editor_dirty_tracking(self):
        # Esc cancels when untouched, saves when dirty; empty fields allowed.
        editor = ModalTaskEditor(
            task={"id": 42, "title": "T", "priority": "medium", "category": "",
                  "due_date": None, "description": ""},
            db_path=self.db_path,
            vault_dir=self.vault_dir,
        )
        self.assertFalse(editor._is_dirty())
        editor.title = "T2"
        self.assertTrue(editor._is_dirty())
        editor.title = "T"
        self.assertFalse(editor._is_dirty())
        editor.category = "work"
        self.assertTrue(editor._is_dirty())

    def test_modal_editor_save_failure_retries_then_cancels(self):
        # A failed save must neither crash the TUI nor silently drop the
        # edit: first Esc stays open with an error, second Esc cancels.
        import curses
        real_newwin, real_curs_set = curses.newwin, curses.curs_set

        class FakeWin:
            def box(self):
                pass

            def refresh(self):
                pass

            def move(self, y, x):
                pass

        curses.newwin = lambda h, w, y, x: FakeWin()
        curses.curs_set = lambda *a: None

        class Scr:
            def __init__(self, keys):
                self._k = iter(keys)

            def erase(self):
                pass

            def getmaxyx(self):
                return (12, 70)

            def getch(self):
                try:
                    return next(self._k)
                except StopIteration:
                    return -1

            def keypad(self, *a):
                pass

            def nodelay(self, *a):
                pass

        import common.modal_tui as mt
        real_safe = mt.safe_addstr
        mt.safe_addstr = lambda *a, **k: None
        try:
            editor = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
            editor.title = "t2"
            editor._commit_result = lambda: (_ for _ in ()).throw(OSError("locked"))
            keys = [27] + [-1] * 20 + [27] + [-1] * 20
            res = editor.run(Scr(keys))
            self.assertIsNone(res)
            self.assertIn("retry", editor.status_msg)
        finally:
            mt.safe_addstr = real_safe
            curses.newwin, curses.curs_set = real_newwin, real_curs_set

    def test_modal_editor_commit_surfaces_save_failure(self):
        # save_task_and_notes swallows errors as None; _commit_result must
        # raise instead of returning a phantom save.
        editor = ModalTaskEditor(task={"id": 1, "title": "t"},
                                 db_path="/tmp/modal-no-such-dir/x.db")
        with self.assertRaises(RuntimeError):
            editor._commit_result()

    def test_modal_editor_cursor_and_scroll(self):
        # Long fields must stay editable: cursor moves/inserts/deletes
        # mid-string, and the scroll window keeps the cursor on screen.
        import curses
        editor = ModalTaskEditor(
            task={"id": 1, "title": "hello world, this is long", "description": "d"},
            db_path=self.db_path)
        editor.active_field = 0
        for _ in range(5):
            editor._handle_typing(curses.KEY_LEFT)
        self.assertEqual(editor._cursors["title"], len("hello world, this is long") - 5)
        editor._handle_typing(ord("!"))
        self.assertIn("!", editor.title)
        editor._handle_typing(curses.KEY_BACKSPACE)
        self.assertNotIn("!", editor.title)
        editor._handle_typing(curses.KEY_HOME)
        self.assertEqual(editor._cursors["title"], 0)
        editor._handle_typing(curses.KEY_END)
        self.assertEqual(editor._cursors["title"], len(editor.title))
        # Scroll window pins the cursor inside the visible slice.
        vis, cx = ModalTaskEditor._scroll_window("x" * 60, 60, 20)
        self.assertEqual(len(vis), 20)
        # End-of-text cursor renders at the append position (one past).
        self.assertLessEqual(cx, 20)
        vis, cx = ModalTaskEditor._scroll_window("x" * 60, 0, 20)
        self.assertEqual(cx, 0)
        vis, cx = ModalTaskEditor._scroll_window("short", 2, 20)
        self.assertEqual((vis, cx), ("short", 2))

    def _modal_run(self, editor, keys):
        import curses
        import common.modal_tui as mt
        real_safe, real_newwin, real_curs = (mt.safe_addstr, curses.newwin, curses.curs_set)
        mt.safe_addstr = lambda *a, **k: None

        class FakeWin:
            def box(self):
                pass

            def refresh(self):
                pass

            def move(self, y, x):
                pass

            def keypad(self, *a):
                pass

        class Scr:
            def __init__(self, ks):
                self._k = iter(ks)

            def erase(self):
                pass

            def getmaxyx(self):
                return (24, 80)

            def getch(self):
                try:
                    return next(self._k)
                except StopIteration:
                    raise AssertionError("run loop asked for more keys than scripted")

            def keypad(self, *a):
                pass

            def nodelay(self, *a):
                pass

        curses.newwin = lambda h, w, y, x: FakeWin()
        curses.curs_set = lambda *a: None
        try:
            return editor.run(Scr(keys))
        finally:
            mt.safe_addstr = real_safe
            curses.newwin, curses.curs_set = real_newwin, real_curs

    def test_modal_editor_enter_confirm_dialog(self):
        # Enter on a text field: dialog save commits, advance moves on,
        # stay keeps the form open.
        ed = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        ed._confirm_save = lambda stdscr: "advance"
        self._modal_run(ed, [13, 27, -1])
        self.assertEqual(ed.active_field, 1)

        ed2 = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        ed2.title = "t2"
        ed2._confirm_save = lambda stdscr: "save"
        res2 = self._modal_run(ed2, [13])
        self.assertEqual(res2["title"], "t2")

        ed3 = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        ed3._confirm_save = lambda stdscr: "stay"
        res3 = self._modal_run(ed3, [13, 27, -1])
        self.assertIsNone(res3)

    def test_modal_editor_esc_shapes(self):
        # Lone Esc saves/cancels; sequences (Home) are ignored; fast
        # double-Esc forces exit even when the save keeps failing.
        ed = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        self.assertIsNone(self._modal_run(ed, [27, 27]))

        ed2 = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        ed2.title = "t2"
        res2 = self._modal_run(ed2, [27, 27])
        self.assertEqual(res2["title"], "t2")

        ed3 = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        self.assertIsNone(self._modal_run(ed3, [27, 91, 49, 126, 27, -1]))

        ed4 = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        ed4.title = "t2"
        ed4._commit_result = lambda: (_ for _ in ()).throw(OSError("locked"))
        self.assertIsNone(self._modal_run(ed4, [27, 27]))

    def test_modal_editor_ctrl_enter_force_saves(self):
        import curses
        ed = ModalTaskEditor(task={"id": 1, "title": "t"}, db_path=self.db_path)
        ed.title = "forced"
        res = self._modal_run(ed, [getattr(curses, "KEY_ENTER", 343)])
        self.assertEqual(res["title"], "forced")

    def test_modal_editor_cursor_is_single_cell(self):
        # The active value must render plain with exactly one reverse
        # cell under the cursor — never a fully highlighted line.
        import curses
        import common.modal_tui as mt
        calls = []
        real_safe, real_newwin = mt.safe_addstr, curses.newwin
        mt.safe_addstr = lambda win, y, x, text, attr=0: calls.append((y, x, text, attr))

        class FakeWin:
            def box(self):
                pass

            def refresh(self):
                pass

            def move(self, y, x):
                calls.append(("move", y, x))

        class FakeScr:
            def erase(self):
                pass

            def getmaxyx(self):
                return (12, 70)

        curses.newwin = lambda h, w, y, x: FakeWin()
        try:
            editor = ModalTaskEditor(
                task={"id": 9, "title": "Fix waypipe freeze", "description": "d"},
                db_path=self.db_path)
            editor.active_field = 0
            editor._cursors["title"] = 4
            editor.draw(FakeScr())
            row = [c for c in calls if isinstance(c[0], int) and c[0] == 1 and c[1] >= 10]
            rev = [c for c in row if c[3] & curses.A_REVERSE]
            self.assertEqual(len(rev), 1)
            self.assertEqual(rev[0][2], "w")
            moves = [c for c in calls if c[0] == "move"]
            self.assertEqual(moves[-1], ("move", 1, 15))
        finally:
            mt.safe_addstr = real_safe
            curses.newwin = real_newwin

    def test_modal_editor_draw_fits_half_view(self):
        # Trix half-view (~10 rows): draw must not raise and the window
        # must fit inside the screen.
        import curses
        seen = {}

        class FakeWin:
            def box(self):
                pass

            def refresh(self):
                pass

        def fake_newwin(h, w, y, x):
            seen["geom"] = (h, w, y, x)
            return FakeWin()

        class FakeScr:
            def erase(self):
                pass

            def getmaxyx(self):
                return (10, 60)

        editor = ModalTaskEditor(task={"id": 1, "title": "T"}, db_path=self.db_path)
        real_newwin = curses.newwin
        curses.newwin = fake_newwin
        try:
            import common.modal_tui as mt
            real_safe = mt.safe_addstr
            mt.safe_addstr = lambda *a, **k: None
            try:
                editor.draw(FakeScr())
            finally:
                mt.safe_addstr = real_safe
        finally:
            curses.newwin = real_newwin
        h, w, y, x = seen["geom"]
        self.assertLessEqual(h, 10, f"form {h} rows overflows 10-row half view")
        self.assertGreaterEqual(y, 0)

    def test_modal_editor_draw_is_overlay_not_blank(self):
        # Regression: draw() erased the whole screen, so `e` flashed to
        # a blank terminal with a small form. It must overlay instead.
        import curses

        class FakeWin:
            def box(self):
                pass

            def refresh(self):
                pass

        class FakeScr:
            erased = False

            def erase(self):
                FakeScr.erased = True

            def getmaxyx(self):
                return (12, 70)

        editor = ModalTaskEditor(task={"id": 1, "title": "T"}, db_path=self.db_path)
        real_newwin = curses.newwin
        curses.newwin = lambda h, w, y, x: FakeWin()
        try:
            import common.modal_tui as mt
            real_safe = mt.safe_addstr
            mt.safe_addstr = lambda *a, **k: None
            try:
                FakeScr.erased = False
                editor.draw(FakeScr())
            finally:
                mt.safe_addstr = real_safe
        finally:
            curses.newwin = real_newwin
        self.assertFalse(FakeScr.erased, "form must overlay the board, not erase it")

    def test_floating_editor_frontmatter_null_fields(self):
        # Backend rows carry NULL for description/category/due_date (e.g.
        # quick-add without `// note`); serializing must not crash.
        task = {
            "id": 4,
            "title": "verify qa four",
            "priority": "medium",
            "category": None,
            "due_date": None,
            "description": None,
        }
        serialized = FloatingEditor.serialize_frontmatter(task, [])
        self.assertIn("id: 4", serialized)
        self.assertIn("category: general", serialized)
        self.assertIn("due_date: none", serialized)
        self.assertIn("## Description", serialized)


if __name__ == "__main__":
    unittest.main()
