"""Pytest configuration for PiX OS CLI tests.

Scrub inherited Git environment variables (e.g. GIT_DIR, GIT_WORK_TREE) that
git hooks export into subprocesses. Without this, tests running `git init --bare`
or `git config user.name "PiX OS Tester"` inside a hook can mutate the host
repository's `.git/config` instead of their scratch tmpdir repo.
"""
import os

_INHERITED_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

for _var in _INHERITED_GIT_ENV_VARS:
    os.environ.pop(_var, None)


# Sandbox HOME so theme/hydrate code that resolves the real home
# (Path.home(), expanduser("~"), get_user_home()) can never write into
# the developer's ~/.config (e.g. ~/.config/niri/theme.kdl) during tests.
# Tests that need the real home must opt out explicitly.
import pytest as _pytest

_REAL_HOME = os.environ.get("HOME", "")


@_pytest.fixture(autouse=True)
def _sandbox_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PIXOS_THEME_HOME", str(tmp_path))
    yield
    # Restore a valid theme.kdl symlink in the real home in case a test
    # escaped the sandbox (paranoia repair, never fails the suite).
    try:
        import pathlib as _pl
        if _REAL_HOME:
            _link = _pl.Path(_REAL_HOME) / ".config" / "niri" / "theme.kdl"
            _want = _pl.Path(_REAL_HOME) / ".local" / "state" / "pixos" / "generated" / "niri" / "theme.kdl"
            if _link.is_symlink() and os.readlink(_link) != str(_want) and _want.is_file():
                _link.unlink()
                _link.symlink_to(_want)
    except Exception:
        pass
