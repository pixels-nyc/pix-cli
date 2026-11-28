#!/usr/bin/env python3
"""
target.py — Unified `--target <node>:<slot>` addressing for PiX OS CLIs.

One syntax, one parser, same semantics everywhere a head/slot is addressed
(planning 27 `<node>:<N>` fleet matrix, planning 28 unified `--target`):

    bl:1        node bl, slot 1
    tp:2        node tp, slot 2
    bl          node bl, slot left to the command default
    :1          local node, slot 1
    1           local node, slot 1 (bare digits are never a node name)

Missing parts return None so each command keeps its own default (rpa stays
headless-first on head 1, info keeps ambient detection, slot commands keep
requiring an explicit slot). Node spellings follow `remote_exec.is_self_host`
(`local`, `self`, `localhost`, own hostname all mean this machine).

CLIs consume this in one of two ways:

- Flag CLIs (display, surface, rpa, head): rewrite `sys.argv` with
  `expand_target_argv` before `parse_args`, turning `--target bl:1` into the
  CLI's native `--node bl --head 1` (or `--slot 1`, `--thead 1`) in place.
  Explicit flags always win; existing parse/proxy/dispatch code is untouched.
- Positional CLIs (atop slot): call `parse_target` on the `--target` value
  after parsing and fill the positional from it.
"""

from __future__ import annotations

from typing import List, Optional, Tuple


def parse_target(spec: str) -> Tuple[Optional[str], Optional[int]]:
    """Parse `<node>:<slot>` into (node, slot); missing parts are None.

    Raises ValueError on empty specs, extra colons, non-integer or
    negative slots.
    """
    text = (spec or "").strip()
    if not text:
        raise ValueError("empty --target (want <node>:<slot>, e.g. bl:1)")
    if ":" in text:
        node_part, _, slot_part = text.partition(":")
        if ":" in slot_part:
            raise ValueError(f"bad --target {spec!r} (at most one colon)")
        node = node_part.strip() or None
        slot_text = slot_part.strip()
        if not slot_text:
            if node is None:
                raise ValueError(f"bad --target {spec!r} (node or slot required)")
            return node, None
        try:
            slot = int(slot_text)
        except ValueError:
            raise ValueError(f"bad --target {spec!r} (slot must be an integer)")
        if slot < 0:
            raise ValueError(f"bad --target {spec!r} (slot must be >= 0)")
        return node, slot
    if text.isdigit():
        return None, int(text)
    return text, None


def format_target(node: Optional[str], slot: Optional[int]) -> str:
    """Render (node, slot) back into `<node>:<slot>` form for messages."""
    if node and slot is not None:
        return f"{node}:{slot}"
    if node:
        return node
    if slot is not None:
        return f":{slot}"
    return ":"


def _flag_present(argv: List[str], flag: str) -> bool:
    return any(tok == flag or tok.startswith(flag + "=") for tok in argv)


def expand_target_argv(
    argv: List[str],
    slot_flag: str = "--head",
    node_flag: str = "--node",
) -> List[str]:
    """Rewrite `--target <spec>` into native `--node`/`--head` tokens.

    The replacement is spliced in place so subcommand parsing (including
    REMAINDER positionals after it) is unaffected. Parts already given
    explicitly are never duplicated: explicit flags win over the target.
    Returns argv unchanged when no --target is present. Raises ValueError
    from `parse_target` (or on a missing value) for the caller to report.
    """
    out: List[str] = []
    i = 0
    expanded = False
    while i < len(argv):
        tok = argv[i]
        if not expanded and (tok == "--target" or tok.startswith("--target=")):
            if tok == "--target":
                if i + 1 >= len(argv):
                    raise ValueError("missing value for --target (want <node>:<slot>)")
                spec = argv[i + 1]
                i += 2
            else:
                spec = tok.split("=", 1)[1]
                i += 1
            node, slot = parse_target(spec)
            if node is not None and not _flag_present(argv, node_flag):
                out += [node_flag, node]
            if slot is not None and not _flag_present(argv, slot_flag):
                out += [slot_flag, str(slot)]
            expanded = True
            continue
        out.append(tok)
        i += 1
    return out
