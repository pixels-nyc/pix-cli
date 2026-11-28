#!/usr/bin/env python3
"""Unit tests for the modular tree engine (cli/src/tree).

Hermetic: all fixtures live under tempfile; git tests skip cleanly when
the git binary is unavailable. No HOME reads, no network, no tmux.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

import tree
from tree import (
    branch_list,
    find_git_root,
    git_file_status,
    list_dir,
    log_list,
    read_preview,
    worktree_list,
)
from tree.workdir import WorkdirState, WorkdirTabs
from tree import yazi_keys

GIT = shutil.which("git")


def make_fixture(root: Path) -> Path:
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "README.md").write_text("hello\nworld\n", encoding="utf-8")
    (root / ".hidden").write_text("x", encoding="utf-8")
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    (root / "blob.bin").write_bytes(b"\x00\x01\x02binary")
    return root


class TestListDir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tree-test-"))
        make_fixture(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dirs_first_sorted(self):
        names = [e.name for e in list_dir(str(self.tmp))]
        self.assertEqual(names[:2], ["docs", "src"])
        self.assertIn("README.md", names)
        self.assertNotIn(".hidden", names)

    def test_show_hidden(self):
        names = [e.name for e in list_dir(str(self.tmp), show_hidden=True)]
        self.assertIn(".hidden", names)

    def test_unreadable_root_yields_empty(self):
        self.assertEqual(list_dir(str(self.tmp / "nope")), [])

    def test_entry_metadata(self):
        by_name = {e.name: e for e in list_dir(str(self.tmp))}
        self.assertTrue(by_name["docs"].is_dir)
        self.assertFalse(by_name["README.md"].is_dir)
        self.assertGreater(by_name["README.md"].size, 0)


class TestReadPreview(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tree-test-"))
        make_fixture(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_text_lines(self):
        pv = read_preview(str(self.tmp / "README.md"))
        self.assertEqual(pv["lines"], ["hello", "world"])
        self.assertFalse(pv["binary"])
        self.assertFalse(pv["truncated"])

    def test_binary_flag(self):
        pv = read_preview(str(self.tmp / "blob.bin"))
        self.assertTrue(pv["binary"])

    def test_missing_file_error(self):
        pv = read_preview(str(self.tmp / "nope.txt"))
        self.assertIn("error", pv)

    def test_line_cap_truncates(self):
        big = self.tmp / "big.txt"
        big.write_text("\n".join(f"l{i}" for i in range(100)), encoding="utf-8")
        pv = read_preview(str(big), max_lines=10)
        self.assertTrue(pv["truncated"])
        self.assertEqual(len(pv["lines"]), 10)


@unittest.skipIf(GIT is None, "git binary unavailable")
class TestGitPrimitives(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tree-git-"))
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        self.env = env
        subprocess.run([GIT, "init", "-q", str(self.tmp)], check=True, env=env)
        (self.tmp / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run([GIT, "-C", str(self.tmp), "add", "a.txt"], check=True, env=env)
        subprocess.run([GIT, "-C", str(self.tmp), "commit", "-qm", "first"], check=True, env=env)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_find_git_root(self):
        sub = self.tmp / "sub"
        sub.mkdir()
        self.assertEqual(find_git_root(str(sub)), str(self.tmp))

    def test_find_git_root_none_outside(self):
        outside = Path(tempfile.mkdtemp(prefix="tree-nogit-"))
        self.addCleanup(shutil.rmtree, outside, True)
        self.assertIsNone(find_git_root(str(outside)))

    def test_status_clean_then_modified(self):
        self.assertEqual(git_file_status(str(self.tmp)), {})
        (self.tmp / "a.txt").write_text("two\n", encoding="utf-8")
        st = git_file_status(str(self.tmp))
        self.assertIn("a.txt", st)
        self.assertIn("M", st["a.txt"])

    def test_log_list(self):
        logs = log_list(str(self.tmp))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["subject"], "first")
        self.assertEqual(len(logs[0]["hash"]), 40)

    def test_branch_list(self):
        branches = branch_list(str(self.tmp))
        self.assertEqual(len(branches), 1)
        self.assertTrue(branches[0]["name"])

    def test_worktree_list_main_only(self):
        wts = worktree_list(str(self.tmp))
        self.assertEqual(len(wts), 1)
        self.assertEqual(wts[0]["worktree"], str(self.tmp))

    def test_git_fns_degrade_outside_repo(self):
        outside = Path(tempfile.mkdtemp(prefix="tree-nogit-"))
        self.addCleanup(shutil.rmtree, outside, True)
        self.assertEqual(git_file_status(str(outside)), {})
        self.assertEqual(worktree_list(str(outside)), [])
        self.assertEqual(branch_list(str(outside)), [])
        self.assertEqual(log_list(str(outside)), [])


class TestWorkdirState(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tree-wd-"))
        make_fixture(self.tmp)
        self.wd = WorkdirState(root=str(self.tmp))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_enter_leave_roundtrip(self):
        names = [e.name for e in self.wd.entries()]
        self.wd.cursor = names.index("src")
        self.assertTrue(self.wd.enter())
        self.assertEqual(self.wd.cwd, str(self.tmp / "src"))
        self.assertTrue(self.wd.leave())
        self.assertEqual(self.wd.cwd, str(self.tmp))

    def test_enter_file_is_noop(self):
        names = [e.name for e in self.wd.entries()]
        self.wd.cursor = names.index("README.md")
        self.assertFalse(self.wd.enter())
        self.assertEqual(self.wd.cwd, str(self.tmp))

    def test_back_forward(self):
        self.wd.cursor = [e.name for e in self.wd.entries()].index("docs")
        self.wd.enter()
        self.assertTrue(self.wd.back())
        self.assertEqual(self.wd.cwd, str(self.tmp))
        self.assertTrue(self.wd.forward())
        self.assertTrue(self.wd.cwd.endswith("docs"))

    def test_toggle_select_and_targets(self):
        self.wd.toggle_select()
        self.assertEqual(len(self.wd.selected), 1)
        self.assertEqual(self.wd.effective_targets(), self.wd.selected)
        self.wd.move(-1)
        self.wd.toggle_select()  # deselect same entry
        self.assertEqual(self.wd.selected, [])

    def test_hovered_clamps_cursor(self):
        self.wd.cursor = 9999
        hov = self.wd.hovered()
        self.assertIsNotNone(hov)
        self.assertLess(self.wd.cursor, len(self.wd.entries()))


class TestWorkdirTabs(unittest.TestCase):
    def test_open_switch_close(self):
        tabs = WorkdirTabs()
        self.assertIsNone(tabs.current())
        tabs.open("/tmp/a")
        tabs.open("/tmp/b")
        self.assertEqual(tabs.current().cwd, "/tmp/b")
        self.assertTrue(tabs.switch(0))
        self.assertEqual(tabs.current().cwd, "/tmp/a")
        self.assertFalse(tabs.switch(9))
        self.assertTrue(tabs.close_current())
        self.assertEqual(tabs.current().cwd, "/tmp/b")


class TestYaziKeys(unittest.TestCase):
    def test_core_actions_present(self):
        actions = {a for a, _, _ in yazi_keys.YAZI_ACTIONS}
        for want in ("enter", "leave", "yank", "paste", "toggle",
                     "copy path", "tab_create", "quit", "help"):
            self.assertIn(want, actions)

    def test_help_lines_render(self):
        lines = yazi_keys.help_lines()
        self.assertGreater(len(lines), 10)
        self.assertTrue(lines[0].startswith("trix files mode"))


class TestProjectsBridge(unittest.TestCase):
    def test_functions_exist_and_degrade(self):
        from tree import projects

        for fn in ("project_roots", "docked_roots", "scoped_worktrees",
                   "worktrees_for", "repo_context"):
            self.assertTrue(callable(getattr(projects, fn)), fn)
        # worktrees_for on a non-repo must not raise
        with tempfile.TemporaryDirectory(prefix="tree-proj-") as td:
            self.assertEqual(projects.worktrees_for(td), [])


if __name__ == "__main__":
    unittest.main()
