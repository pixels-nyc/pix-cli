"""tmux_sockets.py — canonical PiX OS tmux socket allowlist.

One shared table so `pix run`, `restore`, `trix`, and the telemetry
sampler agree on which tmux server sockets may exist:

- Every harness gets a DEDICATED socket (never the main `default`).
- Headless workers must live on these servers, never on main.
- Session/conversation IDs must NEVER become socket names
  (that is how stray `zzsock-*` servers escaped from test runs).

To add a harness: add one entry to HARNESS_SOCKETS below and give the
harness a `pix bin-add` + `pix socket-add` (or builtin) mapping.
"""

from __future__ import annotations

from typing import Dict, List, Optional

# Harness -> dedicated tmux socket name. Aliases share the socket
# (muse-code -> muse, claude-code -> claude). Mirrors pix BUILTIN_SOCKETS.
HARNESS_SOCKETS: Dict[str, str] = {
    "agy": "agy",
    "muse": "muse",
    "muse-code": "muse",
    "claude": "claude",
    "claude-code": "claude",
    "pi": "pi",
    "codex": "codex",
    "opencode": "opencode",
    "crush": "crush",
    "aider": "aider",
    "copilot": "copilot",
    "grok": "grok",
    "openrouter": "openrouter",
    "gh": "gh",
}

# Record values meaning "no dedicated socket recorded" (the main socket
# the user works in — headless runs must never park there silently).
MAIN_SOCKET_NAMES = ("", "default")


def canonical_sockets() -> List[str]:
    """Sorted dedicated socket names (the allowlist)."""
    return sorted(set(HARNESS_SOCKETS.values()))


def dedicated_socket_for(harness_name: Optional[str]) -> str:
    """Dedicated tmux socket for a harness.

    Unknown harnesses fall back to their own lowercased name ONLY when
    it is a plausible harness token (alnum/dash); anything else
    (session ids, conversation ids like 'sock/session', PIDs) falls
    back to 'agy' so it stays dedicated-but-valid instead of
    spawning a stray server.
    """
    key = (harness_name or "").strip().lower()
    if key in HARNESS_SOCKETS:
        return HARNESS_SOCKETS[key]
    if key and "/" not in key and key.replace("-", "").replace("_", "").isalnum():
        return key
    return "agy"


def is_allowed_socket(name: Optional[str]) -> bool:
    """True when a socket name is on the allowlist (or is main)."""
    sock = (name or "").strip()
    if sock in MAIN_SOCKET_NAMES:
        return True
    return sock in canonical_sockets()


def deny_message(rejected: Optional[str], context: str = "socket") -> str:
    """Explicit deny log + how to add the harness properly."""
    name = (rejected or "").strip() or "(empty)"
    allowed = ", ".join(canonical_sockets())
    return (
        f"DENIED {context} '{name}': not on the tmux socket allowlist.\n"
        f"  Allowed sockets: {allowed} (+ 'default' only with an explicit flag).\n"
        f"  To add a harness properly (pick ONE):\n"
        f"    1. Builtin: add '<harness>: <socket>' to HARNESS_SOCKETS in\n"
        f"       cli/src/common/tmux_sockets.py (shared by pix/restore/trix).\n"
        f"    2. Custom map: pix socket-add --program <bin> --socket <socket>\n"
        f"       (socket must already be on the allowlist above).\n"
        f"  Session/conversation IDs are NEVER valid socket names."
    )


def validate_socket_name(name: Optional[str], context: str = "socket") -> str:
    """Return the stripped name, or raise ValueError with the deny log."""
    sock = (name or "").strip()
    if not is_allowed_socket(sock):
        raise ValueError(deny_message(sock, context))
    return sock
