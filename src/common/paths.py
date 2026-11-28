"""
PiX OS Canonical Path & User Decoupling Resolver.

Provides dynamic, distro-agnostic resolution of the PiX OS monorepo root,
standard XDG user and system directories, and the personal user layer (~/.pixos),
eliminating hardcoded host paths or username assumptions.
"""

from __future__ import annotations

import os
import pwd
import shutil
from pathlib import Path
from typing import Optional


def real_home() -> Path:
    """Resolve the real user home directory, escaping spawned /tmp/agy-env-home-* sandboxes.

    Resolution order:
      1. Explicit $REAL_HOME if set and existing.
      2. If $HERMETIC_GUARD=1 (test isolation), honor Path.home() as-is.
      3. If $HOME points to a spawned /tmp/agy-env-home-* sandbox, resolve via
         pwd.getpwuid(os.getuid()).pw_dir when it exists.
      4. Fallback to Path.home().
    """
    env_real = os.environ.get("REAL_HOME")
    if env_real:
        cand = Path(env_real).expanduser()
        if cand.is_dir():
            return cand.resolve()

    home_env = os.environ.get("HOME", "")
    if os.environ.get("HERMETIC_GUARD") != "1" and (
        not home_env or Path(home_env).name.startswith("agy-env-home-")
    ):
        try:
            pw_dir = Path(pwd.getpwuid(os.getuid()).pw_dir)
            if pw_dir.is_dir():
                return pw_dir.resolve()
        except (KeyError, OSError):
            pass

    return Path.home().resolve()


def find_pixos_root(start_path: Optional[Path] = None) -> Path:
    """
    Dynamically discover the canonical PiX OS root directory.

    Resolution order:
      1. Explicit environment variable: $PIXOS_ROOT
      2. Upward traversal from current file or start_path looking for 'pixos.toml' or '.git'
      3. Standard system locations: /pixos, /opt/pixos
      4. Standard user locations: $HOME/pixos, $HOME/.local/share/pixos
      5. Safe user fallback: $HOME/pixos
    """
    # 1. Environment variable
    env_root = os.environ.get("PIXOS_ROOT")
    if env_root:
        candidate = Path(env_root).resolve()
        if candidate.is_dir():
            return candidate

    # 2. Upward anchor traversal
    current = (start_path or Path(__file__)).resolve()
    for parent in [current] + list(current.parents):
        if (parent / "pixos.toml").is_file() or (parent / ".git").exists():
            # Verify this is indeed the pixos monorepo by checking for cli/ or desktop/
            if (parent / "cli").is_dir() or (parent / "desktop").is_dir():
                return parent

    # 3. Standard system locations
    for sys_loc in (Path("/pixos"), Path("/opt/pixos")):
        if sys_loc.is_dir() and (sys_loc / "cli").is_dir():
            return sys_loc.resolve()

    # 4. Standard user locations
    home = Path.home()
    for user_loc in (home / "pixos", home / ".local" / "share" / "pixos"):
        if user_loc.is_dir() and (user_loc / "cli").is_dir():
            return user_loc.resolve()

    # 5. Safe user fallback
    fallback = Path.home() / "pixos"
    if fallback.is_dir():
        return fallback.resolve()

    # Fallback to current working directory or upward parent
    return Path(__file__).resolve().parents[3]


# Canonical Monorepo Root
PIXOS_ROOT = find_pixos_root()

# Standard XDG Base Directories
XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).resolve()
XDG_DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")).resolve()
XDG_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")).resolve()
XDG_CACHE_HOME = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")).resolve()

# Dynamic Runtime Directory (/run/user/<uid>)
def get_xdg_runtime_dir() -> Path:
    env_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if env_runtime:
        return Path(env_runtime).resolve()
    try:
        uid = os.getuid()
        run_user = Path(f"/run/user/{uid}")
        if run_user.is_dir():
            return run_user
    except (AttributeError, OSError):
        pass
    fallback = Path.home() / ".local" / "run"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


XDG_RUNTIME_DIR = get_xdg_runtime_dir()

# User Customization & Overlay Directories (~/.pixos)
PIXOS_USER_DIR = Path(os.environ.get("PIXOS_USER_DIR") or (Path.home() / ".pixos")).resolve()
PIXOS_CONFIG_DIR = XDG_CONFIG_HOME / "pixos"
PIXOS_DATA_DIR = XDG_DATA_HOME / "pixos"
PIXOS_STATE_DIR = XDG_STATE_HOME / "pixos"
PIXOS_CACHE_DIR = XDG_CACHE_HOME / "pixos"

# User Binaries Directory
USER_BIN_DIR = Path.home() / ".local" / "bin"


def resolve_pixos_path(relative_path: str | Path) -> Path:
    """Resolve a relative path against the canonical PIXOS_ROOT."""
    return (PIXOS_ROOT / relative_path).resolve()


def ensure_pixos_user_dir(template_dir: Optional[Path] = None) -> Path:
    """
    Ensure ~/.pixos directory exists. If missing, automatically seed from
    the curated in-tree default-user template.
    """
    if not PIXOS_USER_DIR.exists():
        PIXOS_USER_DIR.mkdir(parents=True, exist_ok=True)

        source_template = template_dir or (
            PIXOS_ROOT / "system" / "configuration" / "templates" / "default-user"
        )
        if source_template.is_dir():
            for item in source_template.iterdir():
                dest = PIXOS_USER_DIR / item.name
                if not dest.exists():
                    if item.is_dir():
                        shutil.copytree(item, dest)
                    else:
                        shutil.copy2(item, dest)
        else:
            # Create minimal skeleton if template directory is absent
            (PIXOS_USER_DIR / "commands").mkdir(parents=True, exist_ok=True)
            (PIXOS_USER_DIR / "plugins").mkdir(parents=True, exist_ok=True)
            (PIXOS_USER_DIR / "hats").mkdir(parents=True, exist_ok=True)

    return PIXOS_USER_DIR
