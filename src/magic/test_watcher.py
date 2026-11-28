#!/usr/bin/env python3
"""Unit tests for Magic Gate Watcher Daemon (src/magic/watcher.py)."""

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import sys
cli_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, cli_src)

import watcher
import magic
from notify.models import Notification, NotificationStatus, Urgency
from notify.storage import NotificationStorage


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="watch-test-")
        self.db_path = os.path.join(self.tmp_dir, "test_notifications.db")
        self.storage = NotificationStorage(db_path=self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_scan_unnotified_terminal_gates_detects_prompt(self):
        # Legacy default-server path: no auto driver, no kitty windows.
        with patch("shutil.which", return_value="/bin/tmux"), \
             patch("subprocess.run") as mock_subproc, \
             patch("watcher._auto_tmux_lib", return_value=None), \
             patch("watcher.iter_kitty_surfaces", return_value=[]):

            # Return one session "dev-worker"
            mock_subproc.return_value.returncode = 0
            mock_subproc.return_value.stdout = "dev-worker\n"

            # Mock gate capture to return an interactive prompt
            with patch("watcher.capture_gate_buffer", return_value=(True, "Do you want to continue? [y/N] ")):
                new_gates = watcher.scan_unnotified_terminal_gates(self.storage)

            self.assertEqual(len(new_gates), 1)
            gid = new_gates[0]
            notif = self.storage.get_notification(gid)
            self.assertIn("Do you want to continue?", notif.summary)
            self.assertEqual(notif.status, NotificationStatus.GATE_PENDING.value)
            self.assertEqual(notif.hints["session"], "dev-worker")
            self.assertEqual(notif.hints["surface"], "dev-worker")

    def test_scan_ignores_stale_scrollback_marker(self):
        # A [y/n] mention buried in scrollback (docs, transcripts, old
        # output) with a busy tail must NOT mint a gate — the auto
        # watcher would otherwise type 'y' into a live session and
        # re-mint every tick since the stale text never leaves.
        stale = ("\n".join(f"scrollback line {i}" for i in range(12))
                 + "\ndocs about [y/n] handling"
                 + "\n\u276f\n\u2500\u2500\u2500\nmuse-spark-1.3 \u00b7 max \u00b7 ~/pixos \u00b7 YOLO")
        with patch("shutil.which", return_value="/bin/tmux"), \
             patch("subprocess.run") as mock_subproc, \
             patch("watcher._auto_tmux_lib", return_value=None), \
             patch("watcher.iter_kitty_surfaces", return_value=[]):
            mock_subproc.return_value.returncode = 0
            mock_subproc.return_value.stdout = "muse\n"
            with patch("watcher.capture_gate_buffer",
                       return_value=(True, stale)):
                new_gates = watcher.scan_unnotified_terminal_gates(
                    self.storage)
            self.assertEqual(new_gates, [])

    def test_scan_still_catches_live_tail_prompt(self):
        live = ("output line\nAllow this command? [y/n]\n"
                "\u276f _")
        with patch("shutil.which", return_value="/bin/tmux"), \
             patch("subprocess.run") as mock_subproc, \
             patch("watcher._auto_tmux_lib", return_value=None), \
             patch("watcher.iter_kitty_surfaces", return_value=[]):
            mock_subproc.return_value.returncode = 0
            mock_subproc.return_value.stdout = "muse\n"
            with patch("watcher.capture_gate_buffer",
                       return_value=(True, live)):
                new_gates = watcher.scan_unnotified_terminal_gates(
                    self.storage)
            self.assertEqual(len(new_gates), 1)

    def test_scan_registers_muse_inbox_gate(self):
        gate_text = (
            "Message from golden-planetesimal\n"
            "super · 01... · Unverified Linux process\n"
            "1 message waiting · expires in 30m\n"
            "  Allow once\n"
            "  Reject once\n"
            "  Allow for this session\n"
            "  Block for this session\n"
        )
        with patch("shutil.which", return_value="/bin/tmux"), \
             patch("subprocess.run") as mock_subproc, \
             patch("watcher._auto_tmux_lib", return_value=None), \
             patch("watcher.iter_kitty_surfaces", return_value=[]):
            mock_subproc.return_value.returncode = 0
            mock_subproc.return_value.stdout = "muse-1\n"
            with patch("watcher.capture_gate_buffer", return_value=(True, gate_text)):
                new_gates = watcher.scan_unnotified_terminal_gates(self.storage)

        self.assertEqual(len(new_gates), 1)
        notif = self.storage.get_notification(new_gates[0])
        self.assertEqual(notif.status, NotificationStatus.GATE_PENDING.value)
        self.assertEqual(notif.hints.get("gate_kind"), "muse_inbox")
        self.assertEqual(notif.app_name, "muse-inbox")
        self.assertIn("golden-planetesimal", notif.summary)
        self.assertEqual(notif.hints.get("pixos-key-approve"), ["Down", "Enter"])
        self.assertEqual(notif.hints.get("pixos-session"), "muse-1")

    def test_scan_separates_same_name_across_sockets(self):
        # agy:main and muse:main both prompt -> two gates, exact routing.
        with patch("watcher.iter_tmux_surfaces",
                   return_value=[("agy", "main"), ("muse", "main")]), \
             patch("watcher.iter_kitty_surfaces", return_value=[]), \
             patch("watcher.compact_transcript_state", return_value={}), \
             patch("watcher.capture_gate_buffer",
                   return_value=(True, "Proceed? [y/n]")) as mock_cap:
            new_gates = watcher.scan_unnotified_terminal_gates(self.storage)
        self.assertEqual(len(new_gates), 2)
        refs = [c.args[0] for c in mock_cap.call_args_list]
        self.assertEqual(refs, ["agy/main", "muse/main"])
        socks = sorted(
            self.storage.get_notification(gid).hints.get("tmux_socket")
            for gid in new_gates)
        self.assertEqual(socks, ["agy", "muse"])
        for gid in new_gates:
            notif = self.storage.get_notification(gid)
            self.assertEqual(notif.hints["session"], "main")
            self.assertEqual(notif.hints["pixos-session"], "main")

    def test_scan_dedups_per_surface(self):
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "main", "pixos-session": "main",
                   "surface": "agy/main", "tmux_socket": "agy"},
        )
        self.storage.save_notification(pending)
        with patch("watcher.iter_tmux_surfaces",
                   return_value=[("agy", "main"), ("muse", "main")]), \
             patch("watcher.iter_kitty_surfaces", return_value=[]), \
             patch("watcher.compact_transcript_state", return_value={}), \
             patch("watcher.capture_gate_buffer",
                   return_value=(True, "Proceed? [y/n]")):
            new_gates = watcher.scan_unnotified_terminal_gates(self.storage)
        self.assertEqual(len(new_gates), 1)
        notif = self.storage.get_notification(new_gates[0])
        self.assertEqual(notif.hints.get("tmux_socket"), "muse")

    def test_scan_legacy_bare_gate_suppresses_all_sockets(self):
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "main", "pixos-session": "main"},
        )
        self.storage.save_notification(pending)
        with patch("watcher.iter_tmux_surfaces",
                   return_value=[("agy", "main"), ("muse", "main")]), \
             patch("watcher.iter_kitty_surfaces", return_value=[]), \
             patch("watcher.capture_gate_buffer") as mock_cap:
            new_gates = watcher.scan_unnotified_terminal_gates(self.storage)
        self.assertEqual(new_gates, [])
        mock_cap.assert_not_called()

    def test_scan_registers_kitty_gate(self):
        ksock = "unix:/run/user/1000/kitty.sock-1"
        with patch("watcher.iter_tmux_surfaces", return_value=[]), \
             patch("watcher.iter_kitty_surfaces",
                   return_value=[(ksock, 1, "agent")]), \
             patch("watcher.compact_transcript_state", return_value={}), \
             patch("watcher.capture_gate_buffer",
                   return_value=(True, "Allow command? [y/n]")) as mock_cap:
            new_gates = watcher.scan_unnotified_terminal_gates(self.storage)
        self.assertEqual(len(new_gates), 1)
        mock_cap.assert_called_once_with("kitty:1", tail_lines=15,
                                         socket_hint=ksock)
        notif = self.storage.get_notification(new_gates[0])
        self.assertEqual(notif.hints["session"], "kitty:1")
        self.assertEqual(notif.hints["surface"], "kitty.sock-1/kitty:1")
        self.assertEqual(notif.hints["kitty_socket"], ksock)
        self.assertNotIn("tmux_socket", notif.hints)

    def test_scan_separates_kitty_ids_across_instances(self):
        with patch("watcher.iter_tmux_surfaces", return_value=[]), \
             patch("watcher.iter_kitty_surfaces", return_value=[
                 ("unix:/run/user/1000/kitty.sock-1", 1, "a"),
                 ("unix:/run/user/1000/kitty.sock-2", 1, "b")]), \
             patch("watcher.compact_transcript_state", return_value={}), \
             patch("watcher.capture_gate_buffer",
                   return_value=(True, "Allow? [y/n]")):
            new_gates = watcher.scan_unnotified_terminal_gates(self.storage)
        self.assertEqual(len(new_gates), 2)
        surfaces = sorted(
            self.storage.get_notification(gid).hints["surface"]
            for gid in new_gates)
        self.assertEqual(surfaces,
                         ["kitty.sock-1/kitty:1", "kitty.sock-2/kitty:1"])

    def test_iter_tmux_surfaces_lists_all_sockets(self):
        fake = MagicMock()
        fake.list_sockets.return_value = ["agy", "muse"]
        fake.list_sessions.side_effect = lambda sock: (
            [{"session": "main"}, {"session": "dev"}] if sock == "agy"
            else [{"session": "main"}])
        with patch("watcher._auto_tmux_lib", return_value=fake), \
             patch("shutil.which", return_value=None):
            surfaces = list(watcher.iter_tmux_surfaces())
        self.assertEqual(surfaces,
                         [("agy", "main"), ("agy", "dev"), ("muse", "main")])

    def test_iter_tmux_surfaces_skips_failing_socket(self):
        fake = MagicMock()
        fake.list_sockets.return_value = ["agy", "muse"]
        fake.list_sessions.side_effect = lambda sock: (
            (_ for _ in ()).throw(RuntimeError("dead"))
            if sock == "agy" else [{"session": "main"}])
        with patch("watcher._auto_tmux_lib", return_value=fake), \
             patch("shutil.which", return_value=None):
            surfaces = list(watcher.iter_tmux_surfaces())
        self.assertEqual(surfaces, [("muse", "main")])

    def test_iter_kitty_surfaces_empty_without_lib(self):
        with patch("watcher._auto_kitty_lib", return_value=None):
            self.assertEqual(list(watcher.iter_kitty_surfaces()), [])

    def test_iter_kitty_surfaces_filters_malformed(self):
        fake = MagicMock()
        fake.list_kitty_windows.return_value = [
            {"id": 3, "title": "agent", "socket": "unix:/s1"},
            {"title": "no-id", "socket": "unix:/s1"},
            {"id": 4, "title": "no-socket"},
            "junk", None]
        with patch("watcher._auto_kitty_lib", return_value=fake):
            self.assertEqual(list(watcher.iter_kitty_surfaces()),
                             [("unix:/s1", 3, "agent")])

    def test_inbox_prompt_patterns_match(self):
        sample = "1 message waiting · expires in 30m / Allow for this session / Block for this session"
        lowered = sample.lower()
        hits = [p for p in watcher.PROMPT_PATTERNS if re.search(p, lowered)]
        self.assertGreaterEqual(len(hits), 2)

    def test_watcher_tick_supervises_pending_gate(self):
        notif = Notification(
            summary="Allow pacman upgrade?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "pacman -Syu", "session": "worker-1"}
        )
        gid = self.storage.save_notification(notif)

        mock_supervise = {
            "gate_id": gid,
            "session": "worker-1",
            "evaluation": {"decision": "approve", "confidence": 0.95, "badge": "AI: ✓ SAFE"},
            "arbitration": {"allowed": True, "reason": "Permitted"},
            "resolution": "autonomous_injected"
        }

        with patch("watcher.scan_unnotified_terminal_gates", return_value=[]), \
             patch("watcher.supervise_gate", return_value=mock_supervise):

            results = watcher.watcher_tick(storage=self.storage, auto_resolve=True, verbose=False)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["gate_id"], gid)
        self.assertEqual(results[0]["resolution"], "autonomous_injected")

    def test_follow_new_gates_follows_resolved_surface(self):
        from types import SimpleNamespace
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "dev", "pixos-session": "dev",
                   "surface": "muse/dev", "tmux_socket": "muse"},
        )
        gid = self.storage.save_notification(pending)
        mgr = MagicMock()
        mgr.resolve_needs_input.return_value = {"window_id": 11,
                                                "kind": "tmux", "error": ""}
        mgr.maybe_follow.return_value = {"followed": True, "window_id": 11,
                                         "previous_id": 10, "error": ""}
        fake_mod = SimpleNamespace(FocusManager=lambda *a, **k: mgr)
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(len(followed), 1)
        self.assertEqual(followed[0]["window_id"], 11)
        mgr.resolve_needs_input.assert_called_once_with("muse/dev")
        mgr.maybe_follow.assert_called_once()
        self.assertIn(f"gate-{gid}", mgr.maybe_follow.call_args[1]["reason"])

    def test_follow_new_gates_skips_unresolved_surface(self):
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "bg", "pixos-session": "bg",
                   "surface": "muse/bg"},
        )
        gid = self.storage.save_notification(pending)
        mgr = MagicMock()
        mgr.resolve_needs_input.return_value = {"window_id": None,
                                                "kind": "tmux",
                                                "error": "no visible window"}
        fake_mod = type("M", (), {"FocusManager": lambda *a, **k: mgr})
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(followed, [])
        mgr.maybe_follow.assert_not_called()

    def test_follow_new_gates_disarmed_head_stays(self):
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "dev", "surface": "muse/dev"},
        )
        gid = self.storage.save_notification(pending)
        mgr = MagicMock()
        mgr.resolve_needs_input.return_value = {"window_id": 11,
                                                "kind": "tmux", "error": ""}
        mgr.maybe_follow.return_value = {"followed": False,
                                         "window_id": 11, "error": "off"}
        fake_mod = type("M", (), {"FocusManager": lambda *a, **k: mgr})
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(followed, [])

    def test_follow_new_gates_uses_hosting_head(self):
        from types import SimpleNamespace
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "dev", "pixos-session": "dev",
                   "surface": "muse/dev", "tmux_socket": "muse"},
        )
        gid = self.storage.save_notification(pending)
        ambient = MagicMock()
        ambient.resolve_needs_input.return_value = {"window_id": 11,
                                                    "kind": "tmux",
                                                    "error": ""}
        head0 = MagicMock()
        head0.maybe_follow.return_value = {"followed": True,
                                           "window_id": 11,
                                           "previous_id": 10, "error": ""}

        def factory(*a, **k):
            return head0 if k.get("head") == 0 else ambient

        fake_mod = SimpleNamespace(FocusManager=factory,
                                   heads_for_window=lambda wid: [0])
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(len(followed), 1)
        self.assertEqual(followed[0]["head"], 0)
        ambient.maybe_follow.assert_not_called()
        head0.maybe_follow.assert_called_once()

    def test_follow_new_gates_skips_disarmed_host(self):
        from types import SimpleNamespace
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "dev", "surface": "muse/dev"},
        )
        gid = self.storage.save_notification(pending)
        ambient = MagicMock()
        ambient.resolve_needs_input.return_value = {"window_id": 11,
                                                    "kind": "tmux",
                                                    "error": ""}
        head0 = MagicMock()
        head0.maybe_follow.return_value = {"followed": False,
                                           "window_id": 11, "error": "off"}

        def factory(*a, **k):
            return head0 if k.get("head") == 0 else ambient

        fake_mod = SimpleNamespace(FocusManager=factory,
                                   heads_for_window=lambda wid: [0])
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(followed, [])
        ambient.maybe_follow.assert_not_called()

    def test_follow_new_gates_falls_back_to_ambient(self):
        from types import SimpleNamespace
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "dev", "surface": "muse/dev"},
        )
        gid = self.storage.save_notification(pending)
        mgr = MagicMock()
        mgr.resolve_needs_input.return_value = {"window_id": 11,
                                                "kind": "tmux", "error": ""}
        mgr.maybe_follow.return_value = {"followed": True, "window_id": 11,
                                         "previous_id": 10, "error": ""}
        fake_mod = SimpleNamespace(FocusManager=lambda *a, **k: mgr,
                                   heads_for_window=lambda wid: [])
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(len(followed), 1)
        self.assertIsNone(followed[0]["head"])

    def test_follow_new_gates_never_raises(self):
        self.assertEqual(watcher.follow_new_gates(self.storage, [],
                                                  verbose=False), [])
        with patch("watcher._focus_lib", return_value=None):
            self.assertEqual(watcher.follow_new_gates(self.storage, [999],
                                                      verbose=False), [])

    def test_follow_new_gates_skips_muse_inbox(self):
        from types import SimpleNamespace
        pending = Notification(
            summary="Inbox message from x",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "kitty:1", "pixos-session": "kitty:1",
                   "surface": "kitty.sock-1/kitty:1",
                   "gate_kind": "muse_inbox"},
        )
        gid = self.storage.save_notification(pending)
        mgr = MagicMock()
        fake_mod = SimpleNamespace(FocusManager=lambda *a, **k: mgr)
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(followed, [])
        mgr.resolve_needs_input.assert_not_called()
        mgr.maybe_follow.assert_not_called()

    def test_follow_new_gates_scopes_kitty_hint(self):
        from types import SimpleNamespace
        pending = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "kitty:1", "pixos-session": "kitty:1",
                   "kitty_socket": "unix:/run/user/1000/kitty.sock-9"},
        )
        gid = self.storage.save_notification(pending)
        mgr = MagicMock()
        mgr.resolve_needs_input.return_value = {"window_id": 11,
                                                "kind": "kitty", "error": ""}
        mgr.maybe_follow.return_value = {"followed": True, "window_id": 11,
                                         "previous_id": 10, "error": ""}
        fake_mod = SimpleNamespace(FocusManager=lambda *a, **k: mgr)
        with patch("watcher._focus_lib", return_value=fake_mod):
            followed = watcher.follow_new_gates(self.storage, [gid],
                                                verbose=False)
        self.assertEqual(len(followed), 1)
        mgr.resolve_needs_input.assert_called_once_with(
            "kitty.sock-9/kitty:1")

    def test_watcher_tick_follows_new_gates(self):
        notif = Notification(
            summary="Proceed?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"session": "dev", "surface": "muse/dev",
                   "gate_evaluated": True},
        )
        gid = self.storage.save_notification(notif)
        with patch("watcher.scan_unnotified_terminal_gates",
                   return_value=[gid]), \
             patch("watcher.follow_new_gates",
                   return_value=[{"gate_id": gid}]) as follow, \
             patch("watcher.supervise_gate") as sup:
            watcher.watcher_tick(storage=self.storage, verbose=False)
        follow.assert_called_once()
        self.assertEqual(follow.call_args[0][1], [gid])
        sup.assert_not_called()

    def test_cli_watch_once_json(self):
        from contextlib import redirect_stdout
        import io

        mock_supervise = {
            "gate_id": 99,
            "session": "test-sess",
            "evaluation": {"decision": "approve", "confidence": 0.9},
            "arbitration": {"allowed": False, "reason": "User active"},
            "resolution": "pending_human"
        }

        with patch("watcher.watcher_tick", return_value=[mock_supervise]), \
             patch("magic.watcher.watcher_tick", return_value=[mock_supervise], create=True):
            out = io.StringIO()
            with redirect_stdout(out):
                magic.main(["watch", "--once", "--json"])
            data = json.loads(out.getvalue())
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["gate_id"], 99)

    def test_watcher_tick_skips_reevaluation_on_evaluated_gates(self):
        fresh = Notification(
            summary="Fresh prompt?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "ls", "session": "worker-fresh"})
        stale = Notification(
            summary="Stale prompt?",
            status=NotificationStatus.GATE_PENDING.value,
            hints={"command": "ls", "session": "worker-stale",
                   "gate_evaluated": True,
                   "second_opinion": {"decision": "escalate"}})
        gid_fresh = self.storage.save_notification(fresh)
        gid_stale = self.storage.save_notification(stale)
        calls = []

        def fake_supervise(gate_id, **kw):
            calls.append((gate_id, kw.get("reevaluate")))
            return {"gate_id": gate_id, "evaluation": {},
                    "arbitration": {}, "resolution": "pending_human"}

        with patch("watcher.scan_unnotified_terminal_gates",
                   return_value=[]), \
             patch("watcher.supervise_gate", side_effect=fake_supervise):
            watcher.watcher_tick(storage=self.storage, auto_resolve=True,
                                 verbose=False)
        by_gate = dict(calls)
        self.assertTrue(by_gate[gid_fresh])
        self.assertFalse(by_gate[gid_stale])


if __name__ == "__main__":
    unittest.main()
