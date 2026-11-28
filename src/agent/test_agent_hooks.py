#!/usr/bin/env python3
"""test_agent_hooks.py — Agent lifecycle management hooks (Milestone 3).

Lifecycle events (pre_spawn, post_spawn, pre_stop, post_stop,
on_crash, on_restore) fan out to two consumer kinds:

- In-process subscribers: register_hook(event, fn, required=...) —
  fastest, most testable, Python-only.
- Script hooks: executables in ~/.config/pixos/agent-hooks/<event>.d/
  invoked once per event with the JSON context on stdin; a script
  whose filename contains ".required." blocks its phase on failure.

Failure policy (pinned here):
- Optional hook failures (nonzero exit, timeout, exception) are logged
  and lifecycle proceeds.
- Required hook failures block: emit_hooks returns False and the
  caller must abort the phase.
- Unknown event names raise ValueError at register time; emit of an
  unregistered event with no scripts is a no-op True.

Hermetic: HOME redirected to a temp dir for script discovery; no
agents spawned, no tmux touched.
Run from cli/src/agent/: python3 test_agent_hooks.py
"""
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import agent_hooks as hooks


def _write_script(path, body):
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class TestSubscriberHooks(unittest.TestCase):
    def setUp(self):
        hooks.clear_hooks()

    def tearDown(self):
        hooks.clear_hooks()

    def test_emit_calls_subscribers_in_order(self):
        seen = []
        hooks.register_hook("post_spawn", lambda ctx: seen.append(("a", ctx["ref"])))
        hooks.register_hook("post_spawn", lambda ctx: seen.append(("b", ctx["ref"])))
        self.assertTrue(hooks.emit_hooks("post_spawn", {"ref": "w-1"}))
        self.assertEqual(seen, [("a", "w-1"), ("b", "w-1")])

    def test_unknown_event_rejected_at_register(self):
        with self.assertRaises(ValueError):
            hooks.register_hook("nope", lambda ctx: None)

    def test_emit_unknown_event_without_scripts_is_noop_true(self):
        with mock.patch.dict(os.environ, {"HOME": tempfile.mkdtemp()}):
            self.assertTrue(hooks.emit_hooks("post_spawn", {}))

    def test_optional_subscriber_exception_does_not_block(self):
        def boom(ctx):
            raise RuntimeError("hook bug")

        hooks.register_hook("pre_stop", boom)
        with mock.patch.object(hooks, "_log_hook_warning") as w:
            self.assertTrue(hooks.emit_hooks("pre_stop", {"ref": "w-1"}))
        w.assert_called_once()

    def test_required_subscriber_exception_blocks(self):
        def boom(ctx):
            raise RuntimeError("hook bug")

        hooks.register_hook("pre_spawn", boom, required=True)
        with mock.patch.object(hooks, "_log_hook_warning"):
            self.assertFalse(hooks.emit_hooks("pre_spawn", {"ref": "w-1"}))


class TestScriptHooks(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.hookdir = os.path.join(
            self.home, ".config", "pixos", "agent-hooks", "post_spawn.d")
        os.makedirs(self.hookdir)
        self.env = mock.patch.dict(os.environ, {"HOME": self.home})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        hooks.clear_hooks()

    def test_script_receives_json_context_on_stdin(self):
        _write_script(
            os.path.join(self.hookdir, "10-dump.sh"),
            "#!/bin/sh\ncat > '%s'\n" % os.path.join(self.home, "got.json"))
        self.assertTrue(hooks.emit_hooks("post_spawn", {"ref": "w-9"}))
        with open(os.path.join(self.home, "got.json")) as f:
            self.assertEqual(json.load(f), {"ref": "w-9"})

    def test_scripts_run_in_sorted_order(self):
        order = os.path.join(self.home, "order.txt")
        _write_script(os.path.join(self.hookdir, "20-b.sh"),
                      "#!/bin/sh\necho b >> '%s'\n" % order)
        _write_script(os.path.join(self.hookdir, "10-a.sh"),
                      "#!/bin/sh\necho a >> '%s'\n" % order)
        self.assertTrue(hooks.emit_hooks("post_spawn", {}))
        with open(order) as f:
            self.assertEqual(f.read().split(), ["a", "b"])

    def test_non_executable_files_are_skipped(self):
        p = os.path.join(self.hookdir, "10-note.txt")
        with open(p, "w") as f:
            f.write("not a hook")
        with mock.patch.object(hooks.subprocess, "run",
                               side_effect=AssertionError("spawn!")) as m:
            self.assertTrue(hooks.emit_hooks("post_spawn", {}))
        m.assert_not_called()

    def test_optional_script_failure_does_not_block(self):
        _write_script(os.path.join(self.hookdir, "10-fail.sh"),
                      "#!/bin/sh\nexit 3\n")
        with mock.patch.object(hooks, "_log_hook_warning") as w:
            self.assertTrue(hooks.emit_hooks("post_spawn", {}))
        w.assert_called_once()

    def test_required_script_failure_blocks(self):
        prespawn = os.path.join(
            self.home, ".config", "pixos", "agent-hooks", "pre_spawn.d")
        os.makedirs(prespawn)
        _write_script(os.path.join(prespawn, "10-gate.required.sh"),
                      "#!/bin/sh\nexit 3\n")
        with mock.patch.object(hooks, "_log_hook_warning"):
            self.assertFalse(hooks.emit_hooks("pre_spawn", {}))

    def test_script_timeout_does_not_block_optional(self):
        _write_script(os.path.join(self.hookdir, "10-slow.sh"),
                      "#!/bin/sh\nsleep 30\n")
        with mock.patch.object(hooks, "HOOK_SCRIPT_TIMEOUT", 1):
            with mock.patch.object(hooks, "_log_hook_warning") as w:
                self.assertTrue(hooks.emit_hooks("post_spawn", {}))
        w.assert_called_once()


class TestHookPipeline(unittest.TestCase):
    """Full execution pipeline: shared context chain, retry-once for
    optional hooks, structured per-hook result records."""

    def setUp(self):
        hooks.clear_hooks()
        self.home = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"HOME": self.home})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        hooks.clear_hooks()

    def test_subscriber_context_chains_to_next_hook(self):
        seen = []

        def first(ctx):
            seen.append(dict(ctx))
            return {"stage": 1}

        def second(ctx):
            seen.append(dict(ctx))

        hooks.register_hook("post_spawn", first)
        hooks.register_hook("post_spawn", second)
        res = hooks.emit_pipeline("post_spawn", {"ref": "w-1"})
        self.assertTrue(res.ok)
        self.assertEqual(seen[0], {"ref": "w-1"})
        self.assertEqual(seen[1], {"ref": "w-1", "stage": 1})
        self.assertEqual(res.context, {"ref": "w-1", "stage": 1})

    def test_script_stdout_json_merges_into_chain(self):
        hookdir = os.path.join(
            self.home, ".config", "pixos", "agent-hooks", "post_spawn.d")
        os.makedirs(hookdir)
        _write_script(os.path.join(hookdir, "10-tag.sh"),
                      "#!/bin/sh\necho '{\"tagged\": true}'\n")
        seen = []
        hooks.register_hook("post_spawn", lambda ctx: seen.append(dict(ctx)))
        res = hooks.emit_pipeline("post_spawn", {"ref": "w-2"})
        self.assertTrue(res.ok)
        # Scripts run after subscribers in one chain; the script's merge
        # lands in the final context.
        self.assertEqual(res.context,
                         {"ref": "w-2", "tagged": True})

    def test_optional_subscriber_retried_once_then_warns(self):
        calls = []

        def flaky(ctx):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("first attempt")
            return {"recovered": True}

        hooks.register_hook("post_spawn", flaky)
        with mock.patch.object(hooks, "_log_hook_warning") as w, \
             mock.patch.object(hooks.time, "sleep") as sl:
            res = hooks.emit_pipeline("post_spawn", {})
        self.assertTrue(res.ok)
        self.assertEqual(len(calls), 2)
        sl.assert_called_once()
        w.assert_not_called()
        self.assertEqual(res.context, {"recovered": True})
        self.assertEqual(res.records[0].attempts, 2)
        self.assertEqual(res.records[0].status, "ok")

    def test_optional_subscriber_failing_twice_warns_and_proceeds(self):
        def boom(ctx):
            raise RuntimeError("always")

        hooks.register_hook("post_spawn", boom)
        with mock.patch.object(hooks, "_log_hook_warning") as w, \
             mock.patch.object(hooks.time, "sleep"):
            res = hooks.emit_pipeline("post_spawn", {})
        self.assertTrue(res.ok)
        w.assert_called_once()
        self.assertEqual(res.records[0].status, "error")
        self.assertEqual(res.records[0].attempts, 2)
        self.assertIn("always", res.records[0].error)

    def test_required_subscriber_fails_fast_without_retry(self):
        calls = []

        def boom(ctx):
            calls.append(1)
            raise RuntimeError("gate")

        hooks.register_hook("pre_spawn", boom, required=True)
        with mock.patch.object(hooks, "_log_hook_warning"), \
             mock.patch.object(hooks.time, "sleep") as sl:
            res = hooks.emit_pipeline("pre_spawn", {})
        self.assertFalse(res.ok)
        self.assertEqual(res.blocked_by(), "boom")
        self.assertEqual(len(calls), 1)
        sl.assert_not_called()
        self.assertEqual(res.records[0].status, "error")

    def test_result_records_carry_timing_and_kind(self):
        hooks.register_hook("post_spawn", lambda ctx: {"a": 1})
        res = hooks.emit_pipeline("post_spawn", {})
        self.assertTrue(res.ok)
        self.assertEqual(len(res.records), 1)
        rec = res.records[0]
        self.assertEqual(rec.kind, "subscriber")
        self.assertGreaterEqual(rec.duration_s, 0.0)
        self.assertEqual(rec.name, "<lambda>")

    def test_emit_hooks_bool_stays_compatible(self):
        hooks.register_hook("pre_spawn",
                            lambda ctx: (_ for _ in ()).throw(
                                RuntimeError("x")), required=True)
        with mock.patch.object(hooks, "_log_hook_warning"):
            self.assertFalse(hooks.emit_hooks("pre_spawn", {}))
            self.assertTrue(hooks.emit_hooks("post_stop", {}))


class TestAgentWorktreeSafeguardHook(unittest.TestCase):
    def setUp(self):
        hooks.clear_hooks()
        hooks.register_default_lifecycle_hooks()

    def tearDown(self):
        hooks.clear_hooks()

    def test_pre_stop_blocks_when_worktree_unmerged(self):
        with mock.patch("common.workspaces.verify_worktree_safe_to_complete",
                        return_value={"safe": False, "reason": "unmerged commits", "slug": "wt/task-1"}), \
             mock.patch.object(hooks, "_log_hook_warning"):
            res = hooks.emit_hooks("pre_stop", {"session": "task-1", "force": False})
            self.assertFalse(res)

    def test_pre_stop_allows_when_forced(self):
        with mock.patch("common.workspaces.verify_worktree_safe_to_complete") as mock_verify:
            res = hooks.emit_hooks("pre_stop", {"session": "task-1", "force": True})
            self.assertTrue(res)
            mock_verify.assert_not_called()

    def test_pre_stop_allows_when_clean(self):
        with mock.patch("common.workspaces.verify_worktree_safe_to_complete",
                        return_value={"safe": True, "worktree": "/tmp/wt"}):
            res = hooks.emit_hooks("pre_stop", {"session": "task-1", "force": False})
            self.assertTrue(res)


if __name__ == "__main__":
    unittest.main()
