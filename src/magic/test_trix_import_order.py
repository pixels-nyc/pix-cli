#!/usr/bin/env python3
"""trix import order: cli/magic/ shim must not shadow cli/src/magic/.

Regression guard: the installed `trix` entry point prepends
PIXOS_ROOT/CLI_SRC/CLI_ROOT to sys.path. A partial shim package at
cli/magic/ (spawn_handler only) sorts so it can shadow the real
cli/src/magic/ package, breaking `from magic.trix_columns import ...`
at TreeNavigatorTUI startup with ModuleNotFoundError.

Hermetic: subprocess only, no terminal, no tmux.
"""
import os
import subprocess
import sys
import unittest

MAGIC_DIR = os.path.dirname(os.path.abspath(__file__))
CLI_SRC = os.path.dirname(MAGIC_DIR)
CLI_ROOT = os.path.dirname(CLI_SRC)
NAV_PATH = os.path.join(MAGIC_DIR, "tree_navigator.py")

PROBE = (
    "import importlib.util, sys; "
    "_spec=importlib.util.spec_from_file_location("
    "'tree_navigator_under_test', %r); "
    "_m=importlib.util.module_from_spec(_spec); "
    "sys.modules[_m.__name__]=_m; _spec.loader.exec_module(_m); "
    "import magic, magic.trix_columns; "
    "print('MAGIC:'+magic.__file__); "
    "print('COLUMNS:'+magic.trix_columns.__file__)"
) % (NAV_PATH,)


class TestTrixImportOrder(unittest.TestCase):
    def test_shim_does_not_shadow_src_magic(self):
        # Simulate the shadowing precondition: CLI_ROOT ahead of CLI_SRC,
        # as the old path loop produced (PIXOS_ROOT, CLI_SRC, CLI_ROOT
        # inserted in order leaves CLI_ROOT first).
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [p for p in ("/nonexistent-pixos-root", CLI_ROOT, CLI_SRC)
             if p != "/nonexistent-pixos-root"] + [
                p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
        proc = subprocess.run(
            [sys.executable, "-c", PROBE],
            capture_output=True, text=True, timeout=60, env=env, cwd="/tmp")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-2000:])
        self.assertIn("COLUMNS:" + os.path.join(CLI_SRC, "magic",
                                                "trix_columns.py"),
                      proc.stdout)


if __name__ == "__main__":
    unittest.main()
