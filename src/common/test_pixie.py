#!/usr/bin/env python3
"""Regression tests for the centralized Pixie module (common.pixie).

Pins the pure core every consumer shares (trigger adopt/swap,
nudge heal/clear, verdict stillness, cascade carve-out): staged
frames, the Pixie-only rule, adopt/swap decisions, and the heal
rewrite. I/O behavior (typing, clearing) stays tested at the
trigger/nudge level; this suite proves the rules those paths share
cannot drift apart again.
"""

import os
import sys
import unittest

COMMON_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(COMMON_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from common import pixie


class TestPixieFrames(unittest.TestCase):
    def test_staged_working_frames_ordered(self):
        self.assertEqual(pixie.CHECKING, "[pixie:checking…]")
        self.assertEqual(pixie.DRAFTING, "[pixie:drafting…]")
        self.assertIn(pixie.CHECKING, pixie.WORKING_FRAMES)
        self.assertIn(pixie.DRAFTING, pixie.WORKING_FRAMES)

    def test_terminal_frames_recognized(self):
        for frame in ("[pixie:busy — Alt+A again to force]",
                      "[pixie:starting — Alt+A again to retry]",
                      "[pixie:armed — Alt+A again to force now]",
                      "[pixie:held — Alt+A again to retry]",
                      "[pixie:done — Alt+A again to progress]",
                      "[pixie:in-flight — Alt+A again to queue]"):
            self.assertIn(frame, pixie.TERMINAL_FRAMES)
            self.assertTrue(pixie.is_pixie_only(frame))

    def test_settle_frame_routes_completed(self):
        self.assertEqual(pixie.settle_frame("completed"), pixie.DONE)
        self.assertEqual(pixie.settle_frame("idle"), pixie.HELD)
        self.assertEqual(pixie.settle_frame(""), pixie.HELD)


class TestPixieOnly(unittest.TestCase):
    def test_single_and_stacked_frames_match(self):
        self.assertTrue(pixie.is_pixie_only("[pixie:checking…]"))
        self.assertTrue(pixie.is_pixie_only("[pixie:drafting…]"))
        self.assertTrue(pixie.is_pixie_only(
            "[pixie:drafting…][pixie:drafting…]"))
        self.assertTrue(pixie.is_pixie_only(
            "[pixie:checking…] [pixie:busy — Alt+A again to force]"))

    def test_operator_text_never_matches(self):
        self.assertFalse(pixie.is_pixie_only(""))
        self.assertFalse(pixie.is_pixie_only("[pixie:drafting…] hello"))
        self.assertFalse(pixie.is_pixie_only("hello [pixie:drafting…]"))
        self.assertFalse(pixie.is_pixie_only("pixie:drafting"))
        self.assertFalse(pixie.is_pixie_only("[pixie:drafting"))
        self.assertFalse(pixie.is_pixie_only("[pixie]"))
        self.assertFalse(pixie.is_pixie_only("[other:tag]"))

    def test_tail_after_glyph(self):
        self.assertEqual(pixie.tail_after_glyph("❯ [pixie:checking…]"),
                         "[pixie:checking…]")
        self.assertEqual(pixie.tail_after_glyph("$ [pixie:done — x]"),
                         "[pixie:done — x]")
        self.assertEqual(pixie.tail_after_glyph("> [pixie:checking…]"),
                         "[pixie:checking…]")
        self.assertEqual(pixie.tail_after_glyph("super@tp:~$ git status"),
                         "git status")
        self.assertEqual(pixie.tail_after_glyph("no glyph here"), "")
        self.assertEqual(pixie.tail_after_glyph("❯"), "")
        self.assertEqual(pixie.tail_after_glyph("❯ "), "")
        self.assertEqual(pixie.tail_after_glyph("> "), "")
        self.assertEqual(pixie.tail_after_glyph(">"), "")

        # Starship / Pure arrow glyphs
        self.assertEqual(pixie.tail_after_glyph("› [pixie:drafting…]"), "[pixie:drafting…]")
        self.assertEqual(pixie.tail_after_glyph("› git status"), "git status")
        self.assertEqual(pixie.tail_after_glyph("» [pixie:done — x]"), "[pixie:done — x]")
        self.assertEqual(pixie.tail_after_glyph("→ cargo build"), "cargo build")
        self.assertEqual(pixie.tail_after_glyph("➜ echo hi"), "echo hi")

        # Zsh prompts (% and host/path variations)
        self.assertEqual(pixie.tail_after_glyph("user@host % ls -la"), "ls -la")
        self.assertEqual(pixie.tail_after_glyph("user@host % "), "")
        self.assertEqual(pixie.tail_after_glyph("archlinux% uname -a"), "uname -a")
        self.assertEqual(pixie.tail_after_glyph("% ls"), "ls")
        self.assertEqual(pixie.tail_after_glyph("% "), "")
        self.assertEqual(pixie.tail_after_glyph("%"), "")

        # PowerShell and Windows CMD
        self.assertEqual(pixie.tail_after_glyph("PS C:\\Users\\super> Get-Process"), "Get-Process")
        self.assertEqual(pixie.tail_after_glyph("PS C:\\Users\\super> "), "")
        self.assertEqual(pixie.tail_after_glyph("PS C:\\Users\\super>"), "")
        self.assertEqual(pixie.tail_after_glyph("PS> Get-Process"), "Get-Process")
        self.assertEqual(pixie.tail_after_glyph("C:\\Windows\\System32> dir"), "dir")
        self.assertEqual(pixie.tail_after_glyph("C:\\Windows\\System32> "), "")

        # Python REPL & IPython
        self.assertEqual(pixie.tail_after_glyph(">>> print(42)"), "print(42)")
        self.assertEqual(pixie.tail_after_glyph(">>> "), "")
        self.assertEqual(pixie.tail_after_glyph(">>>"), "")
        self.assertEqual(pixie.tail_after_glyph("... print(43)"), "print(43)")
        self.assertEqual(pixie.tail_after_glyph("... "), "")
        self.assertEqual(pixie.tail_after_glyph("In [1]: x = 1"), "x = 1")
        self.assertEqual(pixie.tail_after_glyph("In [1]: "), "")
        self.assertEqual(pixie.tail_after_glyph("In [123]: x = 2"), "x = 2")
        self.assertEqual(pixie.tail_after_glyph("In [123]:"), "")

        # Path-prefixed prompts
        self.assertEqual(pixie.tail_after_glyph("~/pixos ❯ git status"), "git status")
        self.assertEqual(pixie.tail_after_glyph("~/pixos ❯ "), "")
        self.assertEqual(pixie.tail_after_glyph("~/pixos git:(main) ➜ pytest"), "pytest")
        self.assertEqual(pixie.tail_after_glyph("(venv) super@tp:~$ python main.py"), "python main.py")
        self.assertEqual(pixie.tail_after_glyph("[super@tp ~]$ git status"), "git status")
        self.assertEqual(pixie.tail_after_glyph("[super@tp ~]$ [pixie:checking…]"), "[pixie:checking…]")
        self.assertEqual(pixie.tail_after_glyph("[super@tp ~]$ "), "")
        self.assertEqual(pixie.tail_after_glyph("claude-code > git commit -m foo"), "git commit -m foo")
        self.assertEqual(pixie.tail_after_glyph("claude-code > [pixie:checking…]"), "[pixie:checking…]")
        self.assertEqual(pixie.tail_after_glyph("claude-code > "), "")

        # Prevents false-positive prompt triggers
        self.assertEqual(pixie.tail_after_glyph("• $0.00013 • today $0.0047"), "")
        self.assertEqual(pixie.tail_after_glyph("Total cost: $1.50"), "")
        self.assertEqual(pixie.tail_after_glyph("Disk usage: 45%"), "")
        self.assertEqual(pixie.tail_after_glyph("100% completed"), "")
        self.assertEqual(pixie.tail_after_glyph("echo \"a > b\""), "")
        self.assertEqual(pixie.tail_after_glyph("Normal text output"), "")
        self.assertEqual(pixie.tail_after_glyph("─────"), "")
        self.assertEqual(pixie.tail_after_glyph(""), "")
        self.assertEqual(pixie.tail_after_glyph("   "), "")

    def test_is_prompt_line(self):
        self.assertTrue(pixie.is_prompt_line("❯ "))
        self.assertTrue(pixie.is_prompt_line("> [pixie:drafting…]"))
        self.assertTrue(pixie.is_prompt_line("super@tp:~$ echo hi"))
        self.assertTrue(pixie.is_prompt_line("[super@tp ~]$ ls"))
        self.assertTrue(pixie.is_prompt_line("claude-code > "))
        self.assertTrue(pixie.is_prompt_line("root@vps:# systemctl restart agy"))
        self.assertTrue(pixie.is_prompt_line("user@host % ls"))
        self.assertTrue(pixie.is_prompt_line("PS C:\\Users> "))
        self.assertTrue(pixie.is_prompt_line(">>> "))
        self.assertTrue(pixie.is_prompt_line("In [42]: "))
        self.assertFalse(pixie.is_prompt_line("• $0.00013 • today $0.0047"))
        self.assertFalse(pixie.is_prompt_line("Disk usage: 45%"))
        self.assertFalse(pixie.is_prompt_line("Normal text output"))
        self.assertFalse(pixie.is_prompt_line(""))
        self.assertFalse(pixie.is_prompt_line("   "))

    def test_bare_glyph_line(self):
        self.assertEqual(
            pixie.bare_glyph_line("❯ [pixie:drafting…][pixie:drafting…]"),
            "❯")
        self.assertEqual(pixie.bare_glyph_line("❯ [pixie:checking…]"), "❯")
        self.assertEqual(pixie.bare_glyph_line("> [pixie:checking…]"), ">")
        self.assertEqual(pixie.bare_glyph_line("PS C:\\Users> [pixie:checking…]"), "PS C:\\Users>")
        self.assertEqual(pixie.bare_glyph_line(">>> [pixie:checking…]"), ">>>")
        self.assertEqual(pixie.bare_glyph_line("In [1]: [pixie:checking…]"), "In [1]:")
        self.assertEqual(pixie.bare_glyph_line("super@tp:~$ [pixie:checking…]"), "super@tp:~$")
        self.assertEqual(pixie.bare_glyph_line("[super@tp ~]$ [pixie:checking…]"), "[super@tp ~]$")
        self.assertEqual(pixie.bare_glyph_line("claude-code > [pixie:checking…]"), "claude-code >")
        self.assertEqual(pixie.bare_glyph_line("~/pixos ❯ [pixie:checking…]"), "~/pixos ❯")
        self.assertEqual(pixie.bare_glyph_line("❯ hello"), "❯ hello")
        self.assertEqual(pixie.bare_glyph_line("no glyph"), "no glyph")


class TestPixieDecisions(unittest.TestCase):
    def test_adopt_exact_and_terminal(self):
        self.assertEqual(
            pixie.adopt("[pixie:checking…]")["action"], "adopted")
        self.assertEqual(
            pixie.adopt("[pixie:done — Alt+A again to progress]")["action"],
            "adopted")

    def test_adopt_any_working_frame_without_typing(self):
        # Contested x2 force bypass adopts the sibling's live line:
        # CHECKING and DRAFTING are working frames, not stacks — a
        # fresh press wanting CHECKING reuses a live DRAFTING (live:
        # press 2 collapse-cleared press 1's drafting line, then both
        # frames re-landed and fused into the sent prompt).
        res = pixie.adopt("[pixie:drafting…]", "[pixie:checking…]")
        self.assertEqual(res["action"], "adopted")
        self.assertEqual(res["line"], "[pixie:drafting…]")
        res = pixie.adopt("[pixie:checking…]", "[pixie:drafting…]")
        self.assertEqual(res["action"], "adopted")

    def test_adopt_collapse_type_skipped(self):
        self.assertEqual(
            pixie.adopt("[pixie:a][pixie:b]")["action"], "collapse")
        self.assertEqual(pixie.adopt("")["action"], "type")
        skipped = pixie.adopt("[pixie:checking…] hello")
        self.assertEqual(skipped["action"], "skipped")
        self.assertIn("reason", skipped)

    def test_swap_guard(self):
        self.assertIsNone(pixie.swap_guard("[pixie:checking…]",
                                           "[pixie:checking…]"))
        self.assertEqual(pixie.swap_guard("", "[pixie:checking…]"),
                         "line already gone")
        self.assertEqual(pixie.swap_guard("[pixie:checking…] hi",
                                          "[pixie:checking…]"),
                         "composer changed")
        self.assertEqual(pixie.swap_guard("[pixie:checking…]", ""),
                         "empty frame")

    def test_heal_snapshot_lines(self):
        lines = ["work", "❯ [pixie:held — Alt+A again to retry]"]
        healed = pixie.heal_snapshot_lines(
            lines, "❯ [pixie:held — Alt+A again to retry]")
        self.assertEqual(healed, ["work", "❯"])
        # Operator text untouched; input list never mutated.
        draft = ["work", "❯ hello"]
        self.assertEqual(pixie.heal_snapshot_lines(draft, "❯ hello"), draft)
        self.assertEqual(lines[1], "❯ [pixie:held — Alt+A again to retry]")


class RecordingStubTransport:
    """In-memory stub transport for unit tests (no tmux/pty required)."""

    def __init__(self, initial_tail: str = ""):
        self.tail = initial_tail
        self.sends: list = []
        self.read_tail_calls: list = []
        self.read_tail_side_effect: list = []

    def send(self, target: str, keys, enter: bool = False,
             literal: bool = True, allow_focus: bool = False, **kw):
        self.sends.append((target, keys, enter, literal, allow_focus, kw))
        if keys == ["C-u"]:
            self.tail = ""
        else:
            self.tail = str(keys)
        return True, f"dest:{target}"

    def read_tail(self, sess: str, sock: str, conv: str = "",
                  ksock=None, pane_id: str = "") -> str:
        self.read_tail_calls.append((sess, sock, conv, ksock, pane_id))
        if self.read_tail_side_effect:
            return self.read_tail_side_effect.pop(0)
        return self.tail


class TestPixieLineIO(unittest.TestCase):
    """Pins PixieLine I/O over stub transport (WO-PIXIE-001)."""

    def test_target_for_routing(self):
        from common.pixie_io import PixieLine
        self.assertEqual(PixieLine.target_for("s", "agy"), "tmux:agy/s")
        self.assertEqual(PixieLine.target_for("s", "agy", pane_id="%4"), "tmux:agy/%4")
        self.assertEqual(PixieLine.target_for("kitty:2", "window"), "kitty:2")
        self.assertEqual(PixieLine.target_for("remote:bl/s1", "remote"), "remote:bl/s1")
        self.assertEqual(PixieLine.target_for("w", "window", conv="c123"), "agent:c123")
        self.assertIsNone(PixieLine.target_for("w", "window"))
        self.assertIsNone(PixieLine.target_for("", "agy"))
        self.assertIsNone(PixieLine.target_for("", ""))

    def test_adopt_types_checking_on_empty(self):
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail="")
        line = PixieLine(transport=stub, sess="worker", sock="agy")
        res = line.adopt(pixie.CHECKING)
        self.assertTrue(res["typed"])
        self.assertEqual(res["mode"], "typed")
        self.assertEqual(res["line"], pixie.CHECKING)
        self.assertEqual(stub.tail, pixie.CHECKING)

    def test_adopt_reuses_terminal_hold_directly(self):
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail=pixie.BUSY)
        line = PixieLine(transport=stub, sess="worker", sock="agy")
        res = line.adopt(pixie.CHECKING)
        self.assertTrue(res["typed"])
        self.assertEqual(res["mode"], "adopted")
        self.assertEqual(res["line"], pixie.BUSY)
        # Reused as-is: no typing, no clearing
        self.assertEqual(len(stub.sends), 0)

    def test_adopt_collapse_heals_stack(self):
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail="[pixie:checking…][pixie:checking…]")
        line = PixieLine(transport=stub, sess="worker", sock="agy")
        res = line.adopt(pixie.CHECKING)
        self.assertTrue(res["typed"])
        self.assertEqual(res["mode"], "collapsed")
        # Cleared with C-u, then typed
        self.assertEqual(stub.sends[0][1], ["C-u"])
        self.assertEqual(stub.sends[1][1], pixie.CHECKING)

    def test_adopt_skipped_on_operator_text(self):
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail="operator draft")
        line = PixieLine(transport=stub, sess="worker", sock="agy")
        res = line.adopt(pixie.CHECKING)
        self.assertFalse(res["typed"])
        self.assertEqual(res["mode"], "skipped")
        self.assertEqual(len(stub.sends), 0)

    def test_swap_success_and_guard(self):
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail=pixie.CHECKING)
        line = PixieLine(transport=stub, sess="worker", sock="agy")
        res = line.swap(pixie.CHECKING, pixie.DRAFTING)
        self.assertTrue(res["swapped"])
        self.assertEqual(res["line"], pixie.DRAFTING)
        self.assertEqual(stub.tail, pixie.DRAFTING)

        # Abort swap when operator changed the line
        stub.tail = f"{pixie.DRAFTING} operator text"
        res_abort = line.swap(pixie.DRAFTING, pixie.HELD)
        self.assertFalse(res_abort["swapped"])
        self.assertEqual(res_abort["reason"], "composer changed")

    def test_abandon_clears_on_match_only(self):
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail=pixie.DRAFTING)
        line = PixieLine(transport=stub, sess="worker", sock="agy")
        self.assertTrue(line.abandon(pixie.DRAFTING))
        self.assertEqual(stub.tail, "")

        # Operator text: abandon returns True without clearing operator text
        stub.tail = "my query"
        sends_before = len(stub.sends)
        self.assertTrue(line.abandon(pixie.DRAFTING))
        self.assertEqual(len(stub.sends), sends_before)
        self.assertEqual(stub.tail, "my query")

    def test_post_type_verify_and_collapse_heal(self):
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail="")
        # First read empty, post-type read returns stack, third read returns healed line
        stub.read_tail_side_effect = [
            "",
            "[pixie:checking…][pixie:checking…]",
            pixie.CHECKING,
        ]
        line = PixieLine(transport=stub, sess="worker", sock="agy")
        res = line.adopt(pixie.CHECKING)
        self.assertTrue(res["typed"])
        self.assertEqual(res["mode"], "typed+healed")

    def test_second_workflow_sweep_hold_direct_construction(self):
        # A second workflow (sweep hold path) adopts a line through PixieLine
        # with no trigger import (Acceptance criterion 2 of WO-PIXIE-001).
        from common.pixie_io import PixieLine
        stub = RecordingStubTransport(initial_tail="")
        sweep_line = PixieLine(transport=stub, sess="sweep-agent", sock="agy")
        adopted = sweep_line.adopt(pixie.CHECKING)
        self.assertTrue(adopted["typed"])
        swapped = sweep_line.swap(pixie.CHECKING, pixie.HELD)
        self.assertTrue(swapped["swapped"])
        self.assertEqual(stub.tail, pixie.HELD)
        sweep_line.abandon(pixie.HELD)
        self.assertEqual(stub.tail, "")


class TestPixieFlows(unittest.TestCase):
    """Pins workflow registry and activation context managers (WO-PIXIE-002)."""

    def test_unknown_flow_raises(self):
        from common.pixie_flows import activate
        with self.assertRaises(ValueError):
            activate("non_existent_flow")

    def test_flow_advance_valid_and_invalid(self):
        from common.pixie_flows import activate
        stub = RecordingStubTransport(initial_tail="")
        with activate("trigger", transport=stub, sess="s", sock="agy") as session:
            self.assertEqual(session.current_frame, pixie.CHECKING)
            res = session.advance(pixie.DRAFTING)
            self.assertTrue(res["swapped"])
            self.assertEqual(session.current_frame, pixie.DRAFTING)

            # Advance to invalid stage
            bad_res = session.advance("[pixie:invalid]")
            self.assertFalse(bad_res["swapped"])
            self.assertIn("not allowed in flow", bad_res["reason"])
            session.clear()

    def test_illegal_settle_refused(self):
        from common.pixie_flows import activate
        stub = RecordingStubTransport(initial_tail="")
        # Flow 'sweep' only permits settling HELD, never DONE
        with activate("sweep", transport=stub, sess="s", sock="agy") as session:
            refused = session.settle(pixie.DONE)
            self.assertFalse(refused["swapped"])
            self.assertIn("refused: not allowed", refused["reason"])
            # Legal settle to HELD works
            legal = session.settle(pixie.HELD)
            self.assertTrue(legal["swapped"])
            self.assertEqual(stub.tail, pixie.HELD)

    def test_context_manager_abandons_on_exception(self):
        from common.pixie_flows import activate
        stub = RecordingStubTransport(initial_tail="")
        try:
            with activate("trigger", transport=stub, sess="s", sock="agy") as session:
                self.assertEqual(stub.tail, pixie.CHECKING)
                raise RuntimeError("Simulated workflow failure")
        except RuntimeError:
            pass
        # Must have been abandoned on exception: tail cleared back to empty
        self.assertEqual(stub.tail, "")


class TestPixieRemoteInbox(unittest.TestCase):
    """Pins SshPixieTransport, InboxPixieTransport, and PixieFanout (WO-PIXIE-003)."""

    def test_ssh_transport_fast_link_full_choreography(self):
        from common.pixie_io import SshPixieTransport, PixieLine
        sent_keys: list = []

        def mock_send(host, sess, keys, socket=None, literal=True):
            sent_keys.append((host, sess, keys, literal))
            return True

        def mock_capture(host, sess, lines=30, socket=None):
            return "work\n❯"

        # RTT 40ms <= 120ms (fast link)
        ssh_t = SshPixieTransport(
            host="bl", session="agent-1",
            probe_fn=lambda h: 40.0,
            send_fn=mock_send,
            capture_fn=mock_capture,
        )
        self.assertFalse(ssh_t.is_slow_link)
        line = PixieLine(transport=ssh_t, sess="remote:bl/agent-1", sock="remote")

        # Adopt CHECKING
        adopted = line.adopt(pixie.CHECKING)
        self.assertTrue(adopted["typed"])
        self.assertEqual(adopted["leg"], "ssh")

        # Fast link performs intermediate DRAFTING swap
        mock_capture_tail = f"work\n❯ {pixie.CHECKING}"
        ssh_t._capture_fn = lambda *a, **k: mock_capture_tail
        swapped = line.swap(pixie.CHECKING, pixie.DRAFTING)
        self.assertTrue(swapped["swapped"])
        self.assertEqual(swapped["leg"], "ssh")
        self.assertIn("dest:remote:bl/agent-1" if "dest" in swapped.get("delivery", "") else "remote:bl/agent-1", swapped.get("delivery", ""))

    def test_ssh_transport_slow_link_skips_intermediate_swap(self):
        from common.pixie_io import SshPixieTransport, PixieLine
        sent_keys: list = []

        def mock_send(host, sess, keys, socket=None, literal=True):
            sent_keys.append((host, sess, keys, literal))
            return True

        # RTT 250ms > 120ms (slow link)
        ssh_t = SshPixieTransport(
            host="zb", session="worker-2",
            probe_fn=lambda h: 250.0,
            send_fn=mock_send,
            capture_fn=lambda *a, **k: f"work\n❯ {pixie.CHECKING}",
        )
        self.assertTrue(ssh_t.is_slow_link)
        line = PixieLine(transport=ssh_t, sess="remote:zb/worker-2", sock="remote")

        # In slow link, sending DRAFTING intermediate swap is skipped
        ok, dest = ssh_t.send("remote:zb/worker-2", pixie.DRAFTING)
        self.assertTrue(ok)
        self.assertIn("skipped: slow link", dest)

    def test_inbox_transport_writes_record(self):
        import tempfile
        from pathlib import Path
        from common.pixie_io import InboxPixieTransport, PixieLine

        with tempfile.TemporaryDirectory() as tmp_dir:
            inbox_path = Path(tmp_dir) / "inbox"
            inbox_t = InboxPixieTransport(inbox_dir=inbox_path)
            line = PixieLine(transport=inbox_t, sess="dead-sess", sock="agy")

            res = line.adopt(pixie.CHECKING)
            self.assertTrue(res["typed"])
            self.assertEqual(res["leg"], "inbox")

            # Record exists on disk
            self.assertEqual(len(inbox_t.records), 1)
            rec = inbox_t.records[0]
            self.assertEqual(rec["frame"], pixie.CHECKING)
            self.assertEqual(rec["target"], "tmux:agy/dead-sess")
            self.assertEqual(rec["source"], "pixie_fallback")
            self.assertIn("timestamp", rec)

    def test_fanout_primary_success_reports_pane_leg(self):
        from common.pixie_io import PixieFanout, PixieLine

        pane_stub = RecordingStubTransport(initial_tail="")
        inbox_stub = RecordingStubTransport(initial_tail="")
        fanout = PixieFanout(pane_stub, inbox_stub, leg_names=["pane", "inbox"])

        line = PixieLine(transport=fanout, sess="agent-s", sock="agy")
        adopted = line.adopt(pixie.CHECKING)

        self.assertTrue(adopted["typed"])
        self.assertEqual(adopted["leg"], "pane")
        self.assertEqual(len(pane_stub.sends), 1)
        self.assertEqual(len(inbox_stub.sends), 0)

    def test_fanout_primary_failure_falls_through_to_inbox(self):
        from common.pixie_io import PixieFanout, PixieLine

        class FailingTransport:
            def send(self, *a, **k):
                return False, "pane unreachable (dead socket)"
            def read_tail(self, *a, **k):
                return ""

        failing_pane = FailingTransport()
        inbox_stub = RecordingStubTransport(initial_tail="")
        fanout = PixieFanout(failing_pane, inbox_stub, leg_names=["pane", "inbox"])

        line = PixieLine(transport=fanout, sess="agent-dead", sock="agy")
        adopted = line.adopt(pixie.CHECKING)

        self.assertTrue(adopted["typed"])
        self.assertEqual(adopted["leg"], "inbox")
        self.assertEqual(len(inbox_stub.sends), 1)
        self.assertEqual(inbox_stub.sends[0][1], pixie.CHECKING)

    def test_fanout_both_failing_reports_error(self):
        from common.pixie_io import PixieFanout, PixieLine

        class FailingTransport:
            def send(self, *a, **k):
                return False, "unreachable"
            def read_tail(self, *a, **k):
                return ""

        fanout = PixieFanout(FailingTransport(), FailingTransport(), leg_names=["pane", "inbox"])
        line = PixieLine(transport=fanout, sess="agent-x", sock="agy")
        adopted = line.adopt(pixie.CHECKING)

        self.assertFalse(adopted["typed"])
        self.assertEqual(adopted["reason"], "unreachable")

    def test_default_transport_read_tail_ignores_historical_prompts(self):
        from common.pixie_io import DefaultPixieTransport

        historical_pane = (
            "user@host:~$ pytest cli/src/agent/test_agent_auto.py\n"
            "35 passed in 12s\n"
            "❯ [pixie:drafting…]\n"
        )
        transport = DefaultPixieTransport(
            capture_fn=lambda *a, **k: (historical_pane, False, "")
        )
        tail = transport.read_tail("sess", "sock")
        self.assertEqual(tail, "[pixie:drafting…]")

        historical_completed_pane = (
            "user@host:~$ pytest cli/src/agent/test_agent_auto.py\n"
            "35 passed in 12s\n"
            "user@host:~$\n"
        )
        transport_empty = DefaultPixieTransport(
            capture_fn=lambda *a, **k: (historical_completed_pane, False, "")
        )
        tail_empty = transport_empty.read_tail("sess", "sock")
        self.assertEqual(tail_empty, "")

    def test_default_transport_read_tail_empty_and_whitespace_panes(self):
        from common.pixie_io import DefaultPixieTransport

        for empty_text in ("", "   ", "\n\n  \t  \n\n"):
            transport = DefaultPixieTransport(
                capture_fn=lambda *a, **k: (empty_text, False, "")
            )
            self.assertEqual(transport.read_tail("sess", "sock"), "")

    def test_default_transport_read_tail_divider_and_chrome_skipping(self):
        from common.pixie_io import DefaultPixieTransport

        # Chrome-only pane (e.g. startup / spinner screen)
        chrome_only = (
            "Agent starting up...\n"
            "───────────────────────────\n"
            "esc to cancel\n"
        )
        t_chrome = DefaultPixieTransport(
            capture_fn=lambda *a, **k: (chrome_only, False, "")
        )
        self.assertEqual(t_chrome.read_tail("sess", "sock"), "")

        # Active prompt with footer chrome and horizontal rule underneath
        tui_composer = (
            "Output from tool: done\n"
            "❯ [pixie:drafting…]\n"
            "───────────────────────────\n"
            "esc to cancel · 45 tokens\n"
        )
        t_tui = DefaultPixieTransport(
            capture_fn=lambda *a, **k: (tui_composer, False, "")
        )
        self.assertEqual(t_tui.read_tail("sess", "sock"), "[pixie:drafting…]")

    def test_default_transport_read_tail_non_standard_prompts(self):
        from common.pixie_io import DefaultPixieTransport

        # Bare IPython prompt
        ipy_bare = "Python 3.12.0 / IPython 8.20.0\nIn [1]: \n"
        t_ipy = DefaultPixieTransport(capture_fn=lambda *a, **k: (ipy_bare, False, ""))
        self.assertEqual(t_ipy.read_tail("sess", "sock"), "")

        # Active IPython draft
        ipy_draft = "In [1]: import numpy as np\n"
        t_ipy_draft = DefaultPixieTransport(capture_fn=lambda *a, **k: (ipy_draft, False, ""))
        self.assertEqual(t_ipy_draft.read_tail("sess", "sock"), "import numpy as np")

        # Bare Python REPL prompt
        py_bare = ">>> \n"
        t_py = DefaultPixieTransport(capture_fn=lambda *a, **k: (py_bare, False, ""))
        self.assertEqual(t_py.read_tail("sess", "sock"), "")

        # Bare PowerShell prompt
        ps_bare = "PowerShell 7.4.1\nPS C:\\Users\\super> \n"
        t_ps = DefaultPixieTransport(capture_fn=lambda *a, **k: (ps_bare, False, ""))
        self.assertEqual(t_ps.read_tail("sess", "sock"), "")

        # Active PowerShell draft
        ps_draft = "PowerShell 7.4.1\nPS C:\\Users\\super> Get-Service sshd\n"
        t_ps_draft = DefaultPixieTransport(capture_fn=lambda *a, **k: (ps_draft, False, ""))
        self.assertEqual(t_ps_draft.read_tail("sess", "sock"), "Get-Service sshd")

        # Bare Zsh prompt
        zsh_bare = "user@macbook % \n"
        t_zsh = DefaultPixieTransport(capture_fn=lambda *a, **k: (zsh_bare, False, ""))
        self.assertEqual(t_zsh.read_tail("sess", "sock"), "")


class TestNvimPixieTransport(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def _mock_client(self, sock_path):
        calls = self.calls

        class MockNvimClient:
            def call(self, method, *args):
                calls.append((method, args))
                if method == "nvim_get_current_buf":
                    return 1
                elif method == "nvim_win_get_cursor":
                    return [5, 12]
                elif method == "nvim_create_namespace":
                    return 42
                elif method == "nvim_buf_get_lines":
                    return ["draft prompt after glyph ❯ user typing"]
                elif method == "nvim_create_buf":
                    return 2
                elif method == "nvim_open_win":
                    return 101
                return None

            def close(self):
                calls.append(("close", ()))

        return MockNvimClient()

    def test_nvim_send_extmark(self):
        from common.pixie_io import NvimPixieTransport

        transport = NvimPixieTransport(
            socket_path="/tmp/fake_nvim.sock", client_fn=self._mock_client
        )
        ok, delivery = transport.send("nvim:auto", "[pixie:drafting…]", mode="extmark")
        self.assertTrue(ok)
        self.assertIn("extmark:5:12", delivery)

        methods = [c[0] for c in self.calls]
        self.assertIn("nvim_get_current_buf", methods)
        self.assertIn("nvim_create_namespace", methods)
        self.assertIn("nvim_buf_set_extmark", methods)
        self.assertIn("close", methods)

    def test_nvim_send_insert(self):
        from common.pixie_io import NvimPixieTransport

        transport = NvimPixieTransport(
            socket_path="/tmp/fake_nvim.sock", client_fn=self._mock_client
        )
        ok, delivery = transport.send("nvim:auto", "echo hello", mode="insert", enter=True)
        self.assertTrue(ok)
        self.assertIn("insert:1 lines", delivery)
        methods = [c[0] for c in self.calls]
        self.assertIn("nvim_put", methods)

    def test_nvim_read_tail(self):
        from common.pixie_io import NvimPixieTransport

        transport = NvimPixieTransport(
            socket_path="/tmp/fake_nvim.sock", client_fn=self._mock_client
        )
        tail = transport.read_tail("nvim:auto")
        # Line up to col 12 is 'draft prompt'
        self.assertEqual(tail, "draft prompt")

    def test_nvim_clear(self):
        from common.pixie_io import NvimPixieTransport

        transport = NvimPixieTransport(
            socket_path="/tmp/fake_nvim.sock", client_fn=self._mock_client
        )
        ok = transport.clear("nvim:auto")
        self.assertTrue(ok)
        methods = [c[0] for c in self.calls]
        self.assertIn("nvim_buf_clear_namespace", methods)

    def test_pixie_fast_binary_detection(self):
        from common.pixie_io import find_pixie_fast_binary

        fast_bin = find_pixie_fast_binary()
        self.assertIsNotNone(fast_bin)
        self.assertTrue(os.path.isfile(fast_bin))
        self.assertTrue(os.access(fast_bin, os.X_OK))

    def test_read_tail_preserves_cotyped_text_and_blocks_ctrl_u(self):
        from common.pixie_io import DefaultPixieTransport, PixieLine

        sends = []
        transport = DefaultPixieTransport(
            send_fn=lambda target, keys, **kw: (sends.append((target, keys)), (True, "ok"))[1],
            capture_fn=lambda *a, **k: ("git status [pixie:intuit-ocr…]\n", False, ""),
        )
        tail = transport.read_tail("sess", "agy")
        self.assertIn("git status", tail)
        self.assertFalse(pixie.is_pixie_only(tail))

        line = PixieLine(transport=transport, sess="sess", sock="agy")
        res = line.adopt("[pixie:done]")
        self.assertFalse(res["typed"])
        self.assertEqual(res["mode"], "skipped")
        self.assertEqual(sends, [])

    def test_adopt_skips_when_capture_errors_and_sanitizes_newlines(self):
        from common.pixie_io import DefaultPixieTransport, PixieLine

        sends = []
        err_transport = DefaultPixieTransport(
            send_fn=lambda target, keys, **kw: (sends.append((target, keys)), (True, "ok"))[1],
            capture_fn=lambda *a, **k: ("", False, "pane capture failed"),
        )
        err_line = PixieLine(transport=err_transport, sess="sess", sock="agy")
        res = err_line.adopt("[pixie:checking…]")
        self.assertFalse(res["typed"])
        self.assertEqual(res["mode"], "skipped")
        self.assertIn("unreadable", res["reason"])
        self.assertEqual(sends, [])

        ok_transport = DefaultPixieTransport(
            send_fn=lambda target, keys, **kw: (sends.append((target, keys)), (True, "ok"))[1],
            capture_fn=lambda *a, **k: ("❯ \n", False, ""),
        )
        ok_line = PixieLine(transport=ok_transport, sess="sess", sock="agy")
        res2 = ok_line.type_statusline("[pixie: line1\nline2]")
        self.assertTrue(res2["typed"])
        self.assertNotIn("\n", sends[-1][1])


if __name__ == "__main__":
    unittest.main()
