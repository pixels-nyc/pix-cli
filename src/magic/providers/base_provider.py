"""BaseProvider — Abstract Protocol for trix Domain Views & Plugins.

Provides standard 3-column data generation, preview rendering, Neovim key
handling, and breakout dispatching (via smart-open and chronic tmux sockets).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SMART_OPEN_BIN = (
    os.environ.get("PIXOS_SMART_OPEN")
    or shutil.which("smart-open")
    or str(Path.home() / "Projects" / "file-open" / "smart-open.py")
)

def _load_termcells():
    """Load magic.termcells by file location (never via the `magic` package)."""
    import importlib.util as _ilu

    _cached = sys.modules.get("magic.termcells")
    if _cached is not None and hasattr(_cached, "truncate_ansi"):
        return _cached
    _here = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    _spec = _ilu.spec_from_file_location(
        "magic.termcells", os.path.join(_here, "termcells.py")
    )
    _mod = _ilu.module_from_spec(_spec)
    sys.modules.setdefault("magic.termcells", _mod)
    _spec.loader.exec_module(_mod)
    return _mod


_termcells = _load_termcells()
ANSI_ESCAPE_RE = _termcells.CSI_ESCAPE
CSI_ESCAPE = _termcells.CSI_ESCAPE
strip_ansi = _termcells.strip_ansi
strip_osc = _termcells.strip_osc
char_cells = _termcells.char_cells
cell_width = _termcells.cell_width
get_visible_width = _termcells.get_visible_width


def truncate_ansi(s: str, max_w: int, pad: bool = False) -> str:
    return _termcells.truncate_ansi(s, max_w, pad=pad)


def launch_breakout_floating(
    target: str,
    mode: str = "edit",
    width: int = 70,
    draw_type: str = "scratchpad",
    extra_args: Optional[List[str]] = None,
) -> bool:
    """Launch target in a floating window via smart-open."""
    if not os.path.exists(SMART_OPEN_BIN) and not shutil.which("smart-open"):
        return False
    bin_cmd = [sys.executable, SMART_OPEN_BIN] if SMART_OPEN_BIN.endswith(".py") else [SMART_OPEN_BIN]
    cmd = bin_cmd + [str(target), "-m", mode, "-w", draw_type, "--width", str(width), "--breakout"]
    if extra_args:
        cmd.extend(extra_args)
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


def launch_breakout_terminal(target: str, mode: str = "term") -> bool:
    """Launch target in dedicated breakout terminal."""
    if not os.path.exists(SMART_OPEN_BIN) and not shutil.which("smart-open"):
        return False
    bin_cmd = [sys.executable, SMART_OPEN_BIN] if SMART_OPEN_BIN.endswith(".py") else [SMART_OPEN_BIN]
    cmd = bin_cmd + [str(target), "-m", mode, "--breakout"]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


class BaseProvider(ABC):
    """Abstract Base Class for trix domain views and plugins."""

    def __init__(self, name: str, shortcut: str, description: str = ""):
        self.name = name
        self.shortcut = shortcut
        self.description = description
        self.last_cache_time: float = 0.0
        self.cache_ttl: float = 3.0

    @abstractmethod
    def get_col1_items(self) -> List[Dict[str, Any]]:
        """Items for Column 1 (Categories, folders, accounts, filters)."""
        pass

    @abstractmethod
    def get_col2_items(self, col1_item: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Items for Column 2 based on selected Column 1 item."""
        pass

    @abstractmethod
    def render_col3(
        self,
        target: Optional[Dict[str, Any]],
        width: int,
        height: int,
    ) -> List[str]:
        """Rendered lines for Column 3 preview or details."""
        pass

    @abstractmethod
    def handle_key(self, key: str, tui: Any, target: Optional[Dict[str, Any]]) -> bool:
        """Handle domain-specific keybinding. Return True if consumed."""
        pass

    @abstractmethod
    def get_footer(self, target: Optional[Dict[str, Any]], width: int) -> str:
        """Formatted footer string for this domain view."""
        pass

    def invalidate_cache(self) -> None:
        """Force cache refresh on next render."""
        self.last_cache_time = 0.0

    def format_box(self, title: str, rows: List[str], width: int) -> List[str]:
        """Box formatting helper adhering strictly to width and ANSI borders."""
        inner_w = max(0, width - 4)
        title_trunc = truncate_ansi(title, max(0, inner_w - 2))
        rem = max(0, width - get_visible_width(title_trunc) - 5)
        top = f"\x1b[1;36m╭─ \x1b[1;37m{title_trunc}\x1b[0m \x1b[1;36m{'─' * rem}╮\x1b[0m"

        res = [top]
        for r in rows:
            r_trunc = truncate_ansi(r, inner_w)
            fill = max(0, inner_w - get_visible_width(r_trunc))
            res.append(f"\x1b[1;36m│\x1b[0m {r_trunc}{' ' * fill} \x1b[1;36m│\x1b[0m")
        res.append(f"\x1b[1;36m╰{'─' * max(0, width - 2)}╯\x1b[0m")
        return res
