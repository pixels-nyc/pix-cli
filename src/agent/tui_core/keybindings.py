"""Conflict-free shared keybinding registry for trix and agent tui."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

# Existing single-key bindings in trix / Magic Solo TUI that must not be shadowed.
RESERVED_TRIX_KEYS: FrozenSet[str] = frozenset({
    "a", "A", "m", "r", "x", "w", "p", "t", "c",
})


@dataclass(frozen=True)
class Keybinding:
    """Single shared TUI keybinding entry."""

    key: str
    action: str
    label: str
    description: str


SHARED_KEYBINDINGS: Tuple[Keybinding, ...] = (
    Keybinding(
        key="Q",
        action="approval_queue",
        label="Approval Queue",
        description="Open unified Approval Queue drawer",
    ),
    Keybinding(
        key="S",
        action="split",
        label="Pair Split",
        description="Side-by-side agy | muse tmux split",
    ),
    Keybinding(
        key="H",
        action="handoff",
        label="Handoff",
        description="Cross-harness handoff (agy <-> muse)",
    ),
    Keybinding(
        key="F",
        action="rotate_account",
        label="Quota Failover",
        description="Account rotation / Quota failover",
    ),
    Keybinding(
        key=":",
        action="steer",
        label="Slash Steer",
        description="Slash-command steering bar",
    ),
)

KEYBINDING_BY_KEY: Dict[str, Keybinding] = {kb.key: kb for kb in SHARED_KEYBINDINGS}
KEYBINDING_BY_ACTION: Dict[str, Keybinding] = {kb.action: kb for kb in SHARED_KEYBINDINGS}


def _normalize_key(ch: Any) -> Optional[str]:
    if isinstance(ch, int):
        if 0 <= ch <= 0x10FFFF:
            return chr(ch)
        return None
    if isinstance(ch, str) and len(ch) == 1:
        return ch
    return None


def lookup_keybinding(ch: Any) -> Optional[Keybinding]:
    """Look up a shared Keybinding by character or curses key code."""
    key = _normalize_key(ch)
    if key is None:
        return None
    return KEYBINDING_BY_KEY.get(key)


def resolve_key_action(ch: Any) -> Optional[str]:
    """Return the canonical action name for a key, or None if unbound."""
    kb = lookup_keybinding(ch)
    return kb.action if kb else None


def validate_conflict_free(
    bindings: Optional[Iterable[Keybinding]] = None,
    reserved: FrozenSet[str] = RESERVED_TRIX_KEYS,
) -> List[str]:
    """Return any keys in `bindings` that collide with `reserved` or duplicate."""
    seen = set()
    conflicts: List[str] = []
    for kb in (bindings if bindings is not None else SHARED_KEYBINDINGS):
        if kb.key in reserved or kb.key in seen:
            conflicts.append(kb.key)
        seen.add(kb.key)
    return conflicts


def format_keybinding_hints() -> List[Tuple[str, str]]:
    """Return (key, description) pairs for TUI Keymap HUDs."""
    return [(kb.key, kb.description) for kb in SHARED_KEYBINDINGS]
