#!/usr/bin/env python3
"""Unit tests for the modular workflow registry (workflow_registry.py).

Covers TOML pack discovery, per-workflow harness pins, and pack
validation, including the `magic workflow import` contract surface.
"""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from workflow_registry import WorkflowRegistry


TOML_PACK = """\
pack_id = "toml-tools"
name = "TOML Tools"
version = "1.0.0"

[[workflows]]
id = "deep-review"
title = "Deep Review"
icon = "R"
directive = "/deep-review"
hat = "reviewer"
harness = "muse"
description = "Slow careful review on the Muse harness"
target_types = ["task", "note"]
context = ["entity", "notes", "profile"]
"""


class TomlPackLoadingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wf-reg-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _reg(self, system_files=None, user_files=None):
        sys_dir = os.path.join(self.tmp, "system")
        user_dir = os.path.join(self.tmp, "user")
        os.makedirs(sys_dir, exist_ok=True)
        os.makedirs(user_dir, exist_ok=True)
        for name, content in (system_files or {}).items():
            with open(os.path.join(sys_dir, name), "w",
                      encoding="utf-8") as fh:
                fh.write(content)
        for name, content in (user_files or {}).items():
            with open(os.path.join(user_dir, name), "w",
                      encoding="utf-8") as fh:
                fh.write(content)
        return WorkflowRegistry(system_dir=sys_dir, user_dir=user_dir)

    def test_loads_toml_pack_from_user_dir(self):
        reg = self._reg(user_files={"toml-tools.toml": TOML_PACK})
        wf = reg.get_workflow("deep-review")
        self.assertIsNotNone(wf)
        self.assertEqual(wf["title"], "Deep Review")
        self.assertEqual(wf["directive"], "/deep-review")
        self.assertEqual(wf["hat"], "reviewer")

    def test_toml_workflow_keeps_harness_pin(self):
        reg = self._reg(user_files={"toml-tools.toml": TOML_PACK})
        wf = reg.get_workflow("deep-review")
        self.assertEqual(wf.get("harness"), "muse")

    def test_toml_pack_appears_in_list_packs(self):
        reg = self._reg(user_files={"toml-tools.toml": TOML_PACK})
        packs = {p["pack_id"]: p for p in reg.list_packs()}
        self.assertIn("toml-tools", packs)
        self.assertEqual(packs["toml-tools"]["workflow_count"], 1)
        self.assertEqual(packs["toml-tools"]["scope"], "user")

    def test_user_toml_overrides_system_json(self):
        sys_pack = ('{"pack_id": "sys", "workflows": [{"id": "solve", '
                    '"title": "System Solve"}]}')
        user_pack = ('pack_id = "usr"\n[[workflows]]\n'
                     'id = "solve"\ntitle = "User Solve"\n')
        reg = self._reg(system_files={"sys.json": sys_pack},
                        user_files={"usr.toml": user_pack})
        self.assertEqual(reg.get_workflow("solve")["title"], "User Solve")

    def test_broken_toml_does_not_break_other_packs(self):
        reg = self._reg(user_files={
            "broken.toml": "[[workflows\nid = =\n",
            "good.toml": TOML_PACK,
        })
        self.assertIsNotNone(reg.get_workflow("deep-review"))


class HarnessValidationTests(unittest.TestCase):
    def _pack(self, **wf_overrides):
        wf = {"id": "w1", "title": "W1",
              "target_types": ["task"], "context": ["entity"]}
        wf.update(wf_overrides)
        return {"pack_id": "p", "workflows": [wf]}

    def test_missing_harness_is_valid(self):
        self.assertEqual(
            WorkflowRegistry.validate_pack_data(self._pack()), [])

    def test_known_harness_is_valid(self):
        for harness in ("agy", "pi", "claude", "muse",
                        "opencode", "codex", "crush", "grok"):
            with self.subTest(harness=harness):
                self.assertEqual(
                    WorkflowRegistry.validate_pack_data(
                        self._pack(harness=harness)),
                    [])

    def test_unknown_harness_is_rejected(self):
        errors = WorkflowRegistry.validate_pack_data(
            self._pack(harness="bogus-bin"))
        self.assertTrue(any("harness" in e for e in errors), errors)

    def test_non_string_harness_is_rejected(self):
        errors = WorkflowRegistry.validate_pack_data(
            self._pack(harness=["muse"]))
        self.assertTrue(any("harness" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
