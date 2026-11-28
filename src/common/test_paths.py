"""
Unit tests for common.paths (WO-DISTRO-PATH-001).
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.paths import (
    PIXOS_ROOT,
    PIXOS_USER_DIR,
    XDG_CONFIG_HOME,
    XDG_DATA_HOME,
    XDG_RUNTIME_DIR,
    USER_BIN_DIR,
    ensure_pixos_user_dir,
    find_pixos_root,
    get_xdg_runtime_dir,
    real_home,
    resolve_pixos_path,
)


class TestPathsResolver(unittest.TestCase):
    def test_pixos_root_discovery(self):
        """Verify PIXOS_ROOT discovery locates a valid directory containing cli/."""
        self.assertTrue(PIXOS_ROOT.is_dir(), f"PIXOS_ROOT does not exist: {PIXOS_ROOT}")
        self.assertTrue((PIXOS_ROOT / "cli").is_dir(), f"cli/ missing from PIXOS_ROOT: {PIXOS_ROOT}")

    def test_resolve_pixos_path(self):
        """Verify resolve_pixos_path correctly appends relative paths to PIXOS_ROOT."""
        cli_path = resolve_pixos_path("cli")
        self.assertEqual(cli_path, (PIXOS_ROOT / "cli").resolve())
        self.assertTrue(cli_path.is_dir())

    def test_environment_override_pixos_root(self):
        """Verify PIXOS_ROOT environment variable overrides auto-discovery."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir).resolve()
            with patch.dict(os.environ, {"PIXOS_ROOT": str(tmppath)}):
                discovered = find_pixos_root()
                self.assertEqual(discovered, tmppath)

    def test_xdg_base_directories_valid(self):
        """Verify standard XDG directories resolve to valid absolute Paths."""
        self.assertIsInstance(XDG_CONFIG_HOME, Path)
        self.assertIsInstance(XDG_DATA_HOME, Path)
        self.assertIsInstance(XDG_RUNTIME_DIR, Path)
        self.assertIsInstance(PIXOS_USER_DIR, Path)
        self.assertIsInstance(USER_BIN_DIR, Path)

    def test_get_xdg_runtime_dir(self):
        """Verify get_xdg_runtime_dir returns non-empty path."""
        runtime_dir = get_xdg_runtime_dir()
        self.assertIsInstance(runtime_dir, Path)
        self.assertTrue(str(runtime_dir))

    def test_ensure_pixos_user_dir_creation(self):
        """Verify ensure_pixos_user_dir initializes template directory correctly."""
        with tempfile.TemporaryDirectory() as tmp_user_home:
            user_dir = Path(tmp_user_home) / ".pixos"
            with patch("common.paths.PIXOS_USER_DIR", user_dir):
                result = ensure_pixos_user_dir()
                self.assertEqual(result, user_dir)
                self.assertTrue(user_dir.is_dir())
                # Verify skeleton subdirectories
                self.assertTrue((user_dir / "commands").is_dir())
                self.assertTrue((user_dir / "plugins").is_dir())
                self.assertTrue((user_dir / "hats").is_dir())

    def test_real_home_honors_explicit_real_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"REAL_HOME": tmp, "HOME": "/tmp/agy-env-home-xyz"}, clear=False):
                self.assertEqual(real_home(), Path(tmp).resolve())

    def test_real_home_escapes_agy_env_home_unless_hermetic(self):
        with tempfile.TemporaryDirectory() as tmp_pw, tempfile.TemporaryDirectory() as tmp_agy:
            agy_dir = Path(tmp_agy) / "agy-env-home-test"
            agy_dir.mkdir(parents=True, exist_ok=True)
            fake_pw = type("Pw", (), {"pw_dir": tmp_pw})()
            with patch("common.paths.pwd.getpwuid", return_value=fake_pw):
                with patch.dict(os.environ, {"HOME": str(agy_dir)}, clear=False):
                    os.environ.pop("REAL_HOME", None)
                    os.environ.pop("HERMETIC_GUARD", None)
                    self.assertEqual(real_home(), Path(tmp_pw).resolve())
                with patch.dict(os.environ, {"HOME": str(agy_dir), "HERMETIC_GUARD": "1"}, clear=False):
                    os.environ.pop("REAL_HOME", None)
                    self.assertEqual(real_home(), agy_dir.resolve())


if __name__ == "__main__":
    unittest.main()
