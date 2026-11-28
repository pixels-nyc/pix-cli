#!/usr/bin/env python3
"""test_grouping.py — Unit tests for the fleet grouping matcher."""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grouping


class TestExtractDeviceTag(unittest.TestCase):
    def test_bracket_prefix(self):
        self.assertEqual(grouping.extract_device_tag("[bl] kitty"), "bl")
        self.assertEqual(grouping.extract_device_tag("[super@inspiron] ssh"), "inspiron")

    def test_at_suffix(self):
        self.assertEqual(grouping.extract_device_tag("pixos @ bl"), "bl")
        self.assertEqual(grouping.extract_device_tag("Remote @ zb"), "zb")

    def test_device_first_remote_label(self):
        self.assertEqual(grouping.extract_device_tag("zb @ Remote"), "zb")
        self.assertEqual(grouping.extract_device_tag("bl @ remote"), "bl")

    def test_user_at_host(self):
        self.assertEqual(grouping.extract_device_tag("super@bl: ~/pixos"), "bl")
        self.assertEqual(grouping.extract_device_tag("mosh super@inspiron"), "inspiron")

    def test_bare_ssh_host(self):
        self.assertEqual(grouping.extract_device_tag("ssh bl"), "bl")
        self.assertEqual(grouping.extract_device_tag("mosh zb -- tmux attach"), "zb")
        self.assertEqual(grouping.extract_device_tag("/usr/bin/ssh super@tp uptime"), "tp")

    def test_ssh_flags_skipped(self):
        self.assertEqual(grouping.extract_device_tag("ssh -p 2222 bl"), "bl")
        self.assertEqual(grouping.extract_device_tag("ssh -t -t bl"), "bl")
        self.assertIsNone(grouping.extract_device_tag("ssh -p 2222"))

    def test_double_dash_host_follows(self):
        # `mosh -- <host>` / `ssh -- <host>`: the separator ends local
        # options, the destination follows (never "stop parsing").
        self.assertEqual(grouping.extract_device_tag("mosh -- bl"), "bl")
        self.assertEqual(grouping.extract_device_tag("ssh -- super@zb"), "zb")

    def test_known_devices_gate(self):
        known = ["bl", "tp"]
        self.assertEqual(grouping.extract_device_tag("[bl] x", known), "bl")
        self.assertIsNone(grouping.extract_device_tag("[zb] x", known))
        self.assertIsNone(grouping.extract_device_tag("ssh zb", known))

    def test_rejects_junk(self):
        for text in ("", "kitty", "[not a host!]", "user@localhost",
                     "Local", "compiling @home"):
            self.assertIsNone(grouping.extract_device_tag(text), text)


class TestSshInteractiveSession(unittest.TestCase):
    def test_interactive_shapes(self):
        is_session = grouping.ssh_is_interactive_session
        self.assertTrue(is_session("ssh super@bl"))
        self.assertTrue(is_session("/usr/bin/ssh -t super@bl sh -c 'exec tmux -u new-session -A -s main'"))
        self.assertTrue(is_session("ssh bl tmux"))
        self.assertTrue(is_session("ssh -- bl"))
        # Remote-command tokens are never flags: -T after the host stays.
        self.assertTrue(is_session("ssh bl ls -T"))

    def test_plumbing_excluded(self):
        is_session = grouping.ssh_is_interactive_session
        for cmd in ("ssh -T bl 'agent auto prompt --json'",
                    "ssh -t -T bl uptime",
                    "ssh -N -L 8080:localhost:80 bl",
                    "ssh -W host:22 bl",
                    "ssh -O check bl",
                    "ssh -G bl",
                    "ssh -Q cipher bl"):
            self.assertFalse(is_session(cmd), cmd)

    def test_non_ssh_rejects(self):
        is_session = grouping.ssh_is_interactive_session
        self.assertFalse(is_session("mosh bl"))
        self.assertFalse(is_session("kitty"))
        self.assertFalse(is_session(""))
        self.assertFalse(is_session("ssh"))


class TestDetectRemoteKind(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(grouping.detect_remote_kind("ssh bl"), "ssh")
        self.assertEqual(grouping.detect_remote_kind("mosh bl"), "mosh")
        self.assertEqual(grouping.detect_remote_kind("mosh-client -| 123"), "mosh")
        self.assertEqual(grouping.detect_remote_kind("waypipe ssh bl kitty"), "waypipe")
        self.assertEqual(grouping.detect_remote_kind("vncviewer bl:1"), "vnc")
        self.assertEqual(grouping.detect_remote_kind("xfreerdp /v:bl"), "rdp")
        self.assertIsNone(grouping.detect_remote_kind("kitty"))
        self.assertIsNone(grouping.detect_remote_kind(""))


class TestProjectForCwd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="grouping-test-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _repo(self, *parts):
        path = os.path.join(self.home, *parts)
        os.makedirs(os.path.join(path, ".git"), exist_ok=True)
        return path

    def test_git_root_wins(self):
        repo = self._repo("pixos")
        sub = os.path.join(repo, "cli", "src")
        os.makedirs(sub)
        self.assertEqual(grouping.project_for_cwd(sub, home=self.home), "pixos")

    def test_nested_repo_wins(self):
        self._repo("pixos")
        nested = self._repo("pixos", "cli")
        self.assertEqual(grouping.project_for_cwd(nested, home=self.home), "cli")

    def test_plain_folder_falls_back(self):
        plain = os.path.join(self.home, "Projects")
        os.makedirs(plain)
        self.assertEqual(grouping.project_for_cwd(plain, home=self.home), "Projects")

    def test_home_and_root_never_match(self):
        self.assertIsNone(grouping.project_for_cwd(self.home, home=self.home))
        self.assertIsNone(grouping.project_for_cwd("/", home=self.home))
        self.assertIsNone(grouping.project_for_cwd(None, home=self.home))


class TestMatchAppWindow(unittest.TestCase):
    def test_app_rules(self):
        cat, why = grouping.match_app_window("kitty", "bash")
        self.assertEqual(cat, "term")
        self.assertTrue(why)
        cat, _ = grouping.match_app_window("firefox", "Example")
        self.assertEqual(cat, "web")

    def test_title_trigger_wins(self):
        trigs = [{"pattern": r"pull request", "target": "dev"}]
        cat, why = grouping.match_app_window("firefox", "feat: pull request #4", None, trigs)
        self.assertEqual(cat, "dev")
        self.assertIn("pull request", why[0])

    def test_invalid_and_empty(self):
        cat, why = grouping.match_app_window(
            "kitty", "x", None, [{"pattern": "([", "target": "web"}, "junk", {}])
        self.assertEqual(cat, "term")
        cat, why = grouping.match_app_window("mystery-app-xyz", "nothing here")
        self.assertIsNone(cat)
        self.assertEqual(why, [])


class TestResolveGrouping(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="grouping-test-")
        self.home = os.path.join(self.tmp, "home")
        repo = os.path.join(self.home, "pixos")
        os.makedirs(os.path.join(repo, ".git"))
        self.repo = repo

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_remote_project(self):
        key, label, why = grouping.resolve_grouping(
            node="tp", cwd=self.repo, app_id="kitty", title="[bl] kitty",
            command="ssh bl", opts={"home": self.home})
        self.assertEqual(key["device"], "bl")
        self.assertEqual(key["project"], "pixos")
        self.assertEqual(label, "pixos @ bl")
        self.assertTrue(any("device tag" in r for r in why))

    def test_remote_device_fallback(self):
        key, label, _ = grouping.resolve_grouping(
            node="tp", app_id="kitty", title="super@zb",
            opts={"home": self.home})
        self.assertEqual(label, "zb @ Remote")
        self.assertIsNone(key["project"])

    def test_local_project(self):
        key, label, _ = grouping.resolve_grouping(
            node="tp", cwd=self.repo, app_id="kitty",
            opts={"home": self.home})
        self.assertEqual(label, "pixos")
        self.assertIsNone(key["device"])

    def test_app_fallback(self):
        _key, label, _ = grouping.resolve_grouping(
            node="tp", app_id="firefox", title="Example",
            opts={"home": self.home})
        self.assertEqual(label, "web")

    def test_explicit_device_wins(self):
        key, label, _ = grouping.resolve_grouping(
            node="tp", device="BL", cwd=self.repo,
            opts={"home": self.home})
        self.assertEqual(key["device"], "bl")
        self.assertEqual(label, "pixos @ bl")

    def test_transport_without_device_noted(self):
        _key, label, why = grouping.resolve_grouping(
            node="tp", app_id="kitty", command="mosh -- bl",
            opts={"home": self.home, "known_devices": ["tp"]})
        self.assertEqual(label, "term")
        self.assertTrue(any("without device" in r for r in why))

    def test_custom_templates(self):
        key, label, _ = grouping.resolve_grouping(
            node="tp", cwd=self.repo,
            opts={"home": self.home,
                  "templates": {"local_project": "{node}/{project}"}})
        self.assertEqual(key["project"], "pixos")
        self.assertEqual(label, "tp/pixos")


if __name__ == "__main__":
    unittest.main()
