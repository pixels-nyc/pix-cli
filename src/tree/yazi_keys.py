"""Yazi key/command reference borrowed for trix files mode.

Single-char actions mirror yazi's manager keymap where trix has no
conflicting legacy binding; two-key `g`/`m`/`,`/tab prefixes follow
yazi's chord vocabulary. Chord state and conflicts are resolved by the
TUI layer; this table is the stable action contract + help text.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

# action -> (yazi keys, description). Keys are informational; trix binds
# the subset listed in tree_navigator FILES_MODE help.
YAZI_ACTIONS: List[Tuple[str, str, str]] = [
    ("arrow prev", "k / Up", "Previous file"),
    ("arrow next", "j / Down", "Next file"),
    ("arrow top", "g g", "Go to top"),
    ("arrow bot", "G", "Go to bottom"),
    ("leave", "h / Left", "Back to the parent directory"),
    ("enter", "l / Right", "Enter the child directory"),
    ("back", "H", "Back to previous directory"),
    ("forward", "L", "Forward to next directory"),
    ("toggle", "Space", "Toggle selection of hovered file"),
    ("toggle_all", "Ctrl-a", "Select all files"),
    ("visual_mode", "v", "Enter visual (range select) mode"),
    ("seek up", "K", "Seek up in the preview"),
    ("seek down", "J", "Seek down in the preview"),
    ("spot", "Tab", "Spot (zoom) hovered file preview"),
    ("open", "o / Enter", "Open hovered file"),
    ("yank", "y", "Yank (copy) targets"),
    ("yank --cut", "x", "Yank (cut) targets"),
    ("paste", "p", "Paste yanked files"),
    ("paste --force", "P", "Paste (overwrite)"),
    ("link", "-", "Symlink yanked files (absolute)"),
    ("link --relative", "_", "Symlink yanked files (relative)"),
    ("remove", "d", "Trash hovered / selected"),
    ("remove --permanently", "D", "Delete permanently"),
    ("create", "a", "Create file or directory (trailing / = dir)"),
    ("rename", "r", "Rename hovered"),
    ("copy path", "c c", "Copy file path"),
    ("copy filename", "c f", "Copy filename"),
    ("copy dirpath", "c d", "Copy directory path"),
    ("filter", "f", "Filter files"),
    ("find", "/", "Find next file"),
    ("sort", ", m", "Sort by modified time"),
    ("sort", ", s", "Sort by size"),
    ("sort", ", a", "Sort alphabetically"),
    ("cd ~", "g h", "Go home"),
    ("tab_create", "t t", "Create a new workdir tab"),
    ("tab_switch", "1..9", "Switch to tab N"),
    ("tasks:show", "w", "Show task manager"),
    ("help", "~", "Open help"),
    ("quit", "q", "Quit"),
]

# Compact chord-prefix help rendered by trix files mode.
CHORD_HELP: Dict[str, List[Tuple[str, str]]] = {
    "g": [("g", "go to top"), ("h", "go home")],
    "c": [("c", "copy path"), ("f", "copy filename"), ("d", "copy dirpath")],
    ",": [("m", "sort by mtime"), ("s", "sort by size"), ("a", "sort alpha")],
    "t": [("t", "new tab")],
}


def help_lines() -> List[str]:
    lines = ["trix files mode (yazi-style):"]
    seen = set()
    for action, keys, desc in YAZI_ACTIONS:
        key = (action, keys)
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"  {keys:12s} {desc}")
    lines.append("")
    lines.append("Chords: g/m/,/t prefixes, e.g. 'g g' top, 'c c' copy path.")
    return lines
