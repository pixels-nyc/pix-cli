"""
PiX OS Canonical Path Resolution (WO-HYDRATE-003).

Provides standardized, single-source-of-truth path constants across PiX OS:
  - PIXOS_ROOT: /pixos (with dynamic fallback to git root or checkout)
  - SYSCONF_DIR: PIXOS_ROOT / "system" / "configuration"
  - DESKTOP_DIR: PIXOS_ROOT / "desktop"
  - CLI_DIR: PIXOS_ROOT / "cli"
  - SCRIPTS_DIR: SYSCONF_DIR / "scripts"
  - USER_BIN_DIR: Path.home() / ".local" / "bin"
  - USER_CONFIG_DIR: Path.home() / ".config"
  - PIXOS_USER_DIR: Path.home() / ".pixos"
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def find_pixos_root(start_path: Optional[Path] = None) -> Path:
    """Resolve the canonical PiX OS root directory."""
    # 1. Explicit environment variable override
    env_root = os.environ.get("PIXOS_ROOT")
    if env_root:
        candidate = Path(env_root).resolve()
        if candidate.is_dir():
            return candidate

    # 2. Canonical system path (/pixos)
    sys_pixos = Path("/pixos")
    if sys_pixos.is_dir() and (sys_pixos / "cli").is_dir():
        return sys_pixos.resolve()

    # 3. Upward anchor traversal from calling file
    current = (start_path or Path(__file__)).resolve()
    for parent in [current] + list(current.parents):
        if (parent / "pixos.toml").is_file() or (parent / "cli" / "bin" / "pixos").is_file():
            return parent

    # 4. Standard user checkout
    home = Path.home()
    user_pixos = home / "pixos"
    if user_pixos.is_dir() and (user_pixos / "cli").is_dir():
        return user_pixos.resolve()

    # Safe fallback
    return Path("/pixos")


# Canonical Core Paths
PIXOS_ROOT: Path = find_pixos_root()
SYSCONF_DIR: Path = PIXOS_ROOT / "system" / "configuration"
DESKTOP_DIR: Path = PIXOS_ROOT / "desktop"
CLI_DIR: Path = PIXOS_ROOT / "cli"
SCRIPTS_DIR: Path = SYSCONF_DIR / "scripts"

# Userland Paths
USER_BIN_DIR: Path = Path.home() / ".local" / "bin"
USER_CONFIG_DIR: Path = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).resolve()
USER_DATA_DIR: Path = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")).resolve()
USER_STATE_DIR: Path = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")).resolve()
PIXOS_USER_DIR: Path = Path(os.environ.get("PIXOS_USER_DIR") or (Path.home() / ".pixos")).resolve()


def resolve_desktop_path(relative_path: str | Path) -> Path:
    """Resolve a path relative to PIXOS_ROOT / 'desktop'."""
    return (DESKTOP_DIR / relative_path).resolve()


def resolve_sysconf_path(relative_path: str | Path) -> Path:
    """Resolve a path relative to SYSCONF_DIR."""
    return (SYSCONF_DIR / relative_path).resolve()
