#!/usr/bin/env python3
"""test_remote_window.py — Unit tests for the remote-window title announcer."""

import io
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import remote_window


class TestMarker(unittest.TestCase):
    def test_plain_host(self):
        self.assertEqual(remote_window.marker_for("bl"), "ssh: bl")

    def test_user_at_host_preserved(self):
        self.assertEqual(remote_window.marker_for("super@bl"), "ssh: super@bl")

    def test_whitespace_trimmed(self):
        self.assertEqual(remote_window.marker_for("  bl  "), "ssh: bl")

    def test_control_chars_stripped(self):
        self.assertEqual(remote_window.marker_for("bl\x1b]0;pwned\x07\n"), "ssh: bl]0;pwned")

    def test_empty_or_none(self):
        self.assertEqual(remote_window.marker_for(""), "")
        self.assertEqual(remote_window.marker_for("   "), "")
        self.assertEqual(remote_window.marker_for(None), "")

    def test_truncated(self):
        marker = remote_window.marker_for("h" * 100)
        self.assertEqual(marker, "ssh: " + "h" * remote_window.MAX_HOST_LEN)


class TestAnnounce(unittest.TestCase):
    def test_disabled_env_skips(self):
        with patch.dict(os.environ, {"PIXOS_NO_WINDOW_TITLE": "1"}):
            fake = io.StringIO()
            with patch.object(sys, "stdout", fake):
                self.assertFalse(remote_window.announce_remote_host("bl"))
            self.assertEqual(fake.getvalue(), "")

    def test_empty_host_skips(self):
        self.assertFalse(remote_window.announce_remote_host(""))
        self.assertFalse(remote_window.announce_remote_host(None))

    def test_dumb_terminal_skips(self):
        with patch.dict(os.environ, {"TERM": "dumb"}):
            fake = io.StringIO()
            fake.isatty = lambda: True
            with patch.object(sys, "stdout", fake):
                self.assertFalse(remote_window.announce_remote_host("bl"))

    def test_stdout_tty_writes_osc(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PIXOS_NO_WINDOW_TITLE", None)
            os.environ.pop("TERM", None)
            fake = io.StringIO()
            fake.isatty = lambda: True
            with patch.object(sys, "stdout", fake):
                self.assertTrue(remote_window.announce_remote_host("bl"))
            self.assertEqual(fake.getvalue(), "\033]0;ssh: bl\a")

    def test_piped_stdout_uses_dev_tty(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PIXOS_NO_WINDOW_TITLE", None)
            os.environ.pop("TERM", None)
            fake_out = io.StringIO()
            fake_out.isatty = lambda: False

            class FakeTTY(io.StringIO):
                def close(self):
                    pass

            fake_tty = FakeTTY()
            with patch.object(sys, "stdout", fake_out), \
                 patch("builtins.open", return_value=fake_tty), \
                 patch("os.tcgetpgrp", return_value=123), \
                 patch("os.getpgrp", return_value=123):
                self.assertTrue(remote_window.announce_remote_host("bl"))
            self.assertEqual(fake_out.getvalue(), "")
            self.assertEqual(fake_tty.getvalue(), "\033]0;ssh: bl\a")

    def test_piped_stdout_no_tty_available(self):
        fake_out = io.StringIO()
        fake_out.isatty = lambda: False
        with patch.object(sys, "stdout", fake_out), \
             patch("builtins.open", side_effect=OSError("no tty")):
            self.assertFalse(remote_window.announce_remote_host("bl"))
        self.assertEqual(fake_out.getvalue(), "")

    def test_backgrounded_skips_dev_tty(self):
        fake_out = io.StringIO()
        fake_out.isatty = lambda: False
        with patch.object(sys, "stdout", fake_out), \
             patch("builtins.open") as mock_open, \
             patch("os.tcgetpgrp", return_value=999), \
             patch("os.getpgrp", return_value=123):
            self.assertFalse(remote_window.announce_remote_host("bl"))
            mock_open.assert_not_called()

    def test_write_error_never_raises(self):
        fake = io.StringIO()
        fake.isatty = lambda: True
        with patch.object(sys, "stdout", fake), \
             patch("builtins.open", side_effect=OSError("denied")):
            # stdout path writes directly; force failure via closed stream
            fake.close()
            self.assertFalse(remote_window.announce_remote_host("bl"))


class TestRemoteWiring(unittest.TestCase):
    def test_query_stays_silent_background_probe(self):
        # Background probes must not stamp the window title: the
        # router would treat the marker as a live session and route
        # the trix window to Remote with nothing connected.
        import remote as remote_mod
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = '{"system": {}}\n'
        with patch("subprocess.run", return_value=proc), \
             patch.object(remote_mod.remote_window_lib,
                          "announce_remote_host") as mock_announce:
            remote_mod.query_remote_runtime("bl")
            mock_announce.assert_not_called()

    def test_tmux_list_stays_silent_background_probe(self):
        import remote as remote_mod
        proc = MagicMock()
        proc.stdout = ""
        with patch("subprocess.run", return_value=proc), \
             patch.object(remote_mod.remote_window_lib,
                          "announce_remote_host") as mock_announce:
            remote_mod.list_remote_tmux("bl")
            mock_announce.assert_not_called()

    def test_attach_announces_before_exec(self):
        import remote as remote_mod
        with patch("os.execvp", side_effect=RuntimeError("no exec")), \
             patch.object(remote_mod.remote_window_lib,
                          "announce_remote_host") as mock_announce:
            with self.assertRaises(SystemExit):
                remote_mod.attach_remote_tmux("bl", "main")
            mock_announce.assert_called_once_with("bl")


    def test_restore_title_emits_reset(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PIXOS_NO_WINDOW_TITLE", None)
            os.environ.pop("TERM", None)
            fake = io.StringIO()
            fake.isatty = lambda: True
            with patch.object(sys, "stdout", fake):
                self.assertTrue(remote_window.restore_title())
            self.assertEqual(fake.getvalue(), "\033]0;\a")

    def test_restore_title_respects_kill_switch(self):
        with patch.dict(os.environ, {"PIXOS_NO_WINDOW_TITLE": "1"}):
            fake = io.StringIO()
            fake.isatty = lambda: True
            with patch.object(sys, "stdout", fake):
                self.assertFalse(remote_window.restore_title())
            self.assertEqual(fake.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
