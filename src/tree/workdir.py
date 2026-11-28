"""Workdir / project session model for trix files mode.

Tracks one working root per tab: current directory, selection, history,
yank buffer, and show-hidden flag. Pure data + path logic; rendering and
key handling live in `cli/src/magic/tree_navigator.py`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from tree import list_dir


@dataclass
class WorkdirState:
    root: str
    cwd: str = ""
    cursor: int = 0
    show_hidden: bool = False
    selected: List[str] = field(default_factory=list)
    back_stack: List[str] = field(default_factory=list)
    fwd_stack: List[str] = field(default_factory=list)
    yank_paths: List[str] = field(default_factory=list)
    yank_cut: bool = False

    def __post_init__(self) -> None:
        if not self.cwd:
            self.cwd = self.root

    def entries(self):
        return list_dir(self.cwd, show_hidden=self.show_hidden)

    def hovered(self):
        items = self.entries()
        if not items:
            return None
        self.cursor = max(0, min(self.cursor, len(items) - 1))
        return items[self.cursor]

    def _goto(self, path: str) -> None:
        self.back_stack.append(self.cwd)
        self.fwd_stack.clear()
        self.cwd = path
        self.cursor = 0

    def enter(self) -> bool:
        """Descend into the hovered directory. Returns True on success."""
        hov = self.hovered()
        if hov is None or not hov.is_dir:
            return False
        self._goto(hov.path)
        return True

    def leave(self) -> bool:
        """Ascend to the parent directory. Returns True on success."""
        parent = str(Path(self.cwd).parent)
        if parent == self.cwd:
            return False
        self._goto(parent)
        return True

    def back(self) -> bool:
        if not self.back_stack:
            return False
        self.fwd_stack.append(self.cwd)
        self.cwd = self.back_stack.pop()
        self.cursor = 0
        return True

    def forward(self) -> bool:
        if not self.fwd_stack:
            return False
        self.back_stack.append(self.cwd)
        self.cwd = self.fwd_stack.pop()
        self.cursor = 0
        return True

    def move(self, delta: int, count: int = 1) -> None:
        items = self.entries()
        if not items:
            self.cursor = 0
            return
        self.cursor = max(0, min(self.cursor + delta * count, len(items) - 1))

    def filtered_entries(self, query: str = ""):
        items = self.entries()
        if query:
            q = query.lower()
            items = [e for e in items if q in e.name.lower()]
        return items

    def filtered_hovered(self, query: str = ""):
        items = self.filtered_entries(query)
        if not items:
            return None
        self.cursor = max(0, min(self.cursor, len(items) - 1))
        return items[self.cursor]

    def toggle_select(self) -> Optional[str]:
        hov = self.hovered()
        if hov is None:
            return None
        if hov.path in self.selected:
            self.selected.remove(hov.path)
        else:
            self.selected.append(hov.path)
        return hov.path

    def effective_targets(self) -> List[str]:
        """Yank/clipboard targets: explicit selection wins, else hovered."""
        if self.selected:
            return list(self.selected)
        hov = self.hovered()
        return [hov.path] if hov else []


@dataclass
class WorkdirTabs:
    """Minimal multi-root tab strip (yazi `tab_create` / `tab_switch`)."""

    tabs: List[WorkdirState] = field(default_factory=list)
    active: int = 0

    def current(self) -> Optional[WorkdirState]:
        if not self.tabs:
            return None
        self.active = max(0, min(self.active, len(self.tabs) - 1))
        return self.tabs[self.active]

    def open(self, root: str) -> WorkdirState:
        state = WorkdirState(root=root)
        self.tabs.append(state)
        self.active = len(self.tabs) - 1
        return state

    def switch(self, index: int) -> bool:
        if 0 <= index < len(self.tabs):
            self.active = index
            return True
        return False

    def close_current(self) -> bool:
        if not self.tabs:
            return False
        del self.tabs[self.active]
        self.active = max(0, min(self.active, len(self.tabs) - 1))
        return True
