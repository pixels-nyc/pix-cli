#!/usr/bin/env python3
"""nlp_bar.py — Unified Sigil Tokenizer, Validation, Completion & Curses Highlighting (#8).

Shared across `spawn`, `tasks`, and `plan` so inline NLP bars speak one
consistent grammar:
  - ``@hat``       — Hat persona (or fleet node when disambiguated against catalogs)
  - ``^harness``   — Agent harness (`agy`, `claude`, `muse`, `pi`, ...)
  - ``%lens``      — Perception lens (`security`, `perf`, ...)
  - ``*subject``   — Codebase subject/scope bookmark
  - ``+file``      — File attachment / path reference
  - ``!tag``       — Magic directive / priority / solve-mode (`!goal`, `!plan`, `!high`)
  - ``~node``      — Fleet node target (always node; `@node` also disambiguated)
  - ``//notes``    — Trailing free-form notes to end of line
"""

from __future__ import annotations

import curses
import difflib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


@dataclass
class NlpToken:
    """Span-preserving sigil token extracted from an NLP input line."""

    raw: str
    kind: str  # hat | harness | lens | subject | file | tag | node | notes
    value: str
    start: int
    end: int


@dataclass
class TokenValidation:
    """Validation result for a single sigil token."""

    raw: str
    kind: str
    value: str
    valid: bool
    suggestion: str = ""
    start: int = 0
    end: int = 0


_TOKEN_RE = re.compile(r"(?<!\S)([@^%*+!~])([^\s]+)")


def _norm_set(items: Optional[Iterable[str]], *, strip_bang: bool = False) -> Dict[str, str]:
    """Build a lowercase -> canonical lookup map from a catalog iterable."""
    out: Dict[str, str] = {}
    if not items:
        return out
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        if strip_bang and s.startswith("!"):
            s = s[1:]
        key = s.lower()
        if key not in out:
            out[key] = s
    return out


def _closest_match(value: str, pool: Dict[str, str]) -> str:
    if not pool:
        return ""
    val_low = value.lower()
    # 1. Exact prefix match
    prefixes = sorted(k for k in pool if k.startswith(val_low))
    if prefixes:
        return pool[prefixes[0]]
    # 2. Fuzzy match
    matches = difflib.get_close_matches(val_low, list(pool.keys()), n=1, cutoff=0.45)
    if matches:
        return pool[matches[0]]
    return ""


def tokenize_nlp_input(
    text: str,
    catalogs: Optional[Dict[str, Any]] = None,
) -> List[NlpToken]:
    """Tokenize all sigil tokens and trailing ``//notes`` with exact character spans."""
    if not text:
        return []

    cats = catalogs or {}
    hats_map = _norm_set(cats.get("hats"))
    nodes_map = _norm_set(cats.get("nodes"))

    notes_idx = text.find("//")
    body = text[:notes_idx] if notes_idx != -1 else text

    tokens: List[NlpToken] = []
    for m in _TOKEN_RE.finditer(body):
        sigil = m.group(1)
        val = m.group(2)
        raw = m.group(0)
        start, end = m.start(), m.end()

        if sigil == "@":
            low = val.lower()
            if low.startswith("node:") or low.startswith("remote:"):
                node_val = val.split(":", 1)[1]
                tokens.append(NlpToken(raw=raw, kind="node", value=node_val, start=start, end=end))
            elif low in hats_map:
                tokens.append(NlpToken(raw=raw, kind="hat", value=val, start=start, end=end))
            elif low in nodes_map:
                tokens.append(NlpToken(raw=raw, kind="node", value=val, start=start, end=end))
            else:
                tokens.append(NlpToken(raw=raw, kind="hat", value=val, start=start, end=end))
        elif sigil == "~":
            tokens.append(NlpToken(raw=raw, kind="node", value=val, start=start, end=end))
        elif sigil == "^":
            tokens.append(NlpToken(raw=raw, kind="harness", value=val, start=start, end=end))
        elif sigil == "%":
            tokens.append(NlpToken(raw=raw, kind="lens", value=val, start=start, end=end))
        elif sigil == "*":
            tokens.append(NlpToken(raw=raw, kind="subject", value=val, start=start, end=end))
        elif sigil == "+":
            tokens.append(NlpToken(raw=raw, kind="file", value=val, start=start, end=end))
        elif sigil == "!":
            tokens.append(NlpToken(raw=raw, kind="tag", value=val, start=start, end=end))

    if notes_idx != -1:
        raw_notes = text[notes_idx:]
        tokens.append(
            NlpToken(
                raw=raw_notes,
                kind="notes",
                value=raw_notes[2:].strip(),
                start=notes_idx,
                end=len(text),
            )
        )

    return tokens


def validate_nlp_input(
    text: str,
    catalogs: Optional[Dict[str, Any]] = None,
) -> List[TokenValidation]:
    """Validate sigil tokens in ``text`` against ``catalogs``.

    ``catalogs`` may contain keys: ``hats``, ``harnesses``, ``lenses``,
    ``nodes``, ``modes``, ``files``, and optionally ``subjects``.
    """
    cats = catalogs or {}
    hats_map = _norm_set(cats.get("hats"))
    harnesses_map = _norm_set(cats.get("harnesses"))
    lenses_map = _norm_set(cats.get("lenses"))
    nodes_map = _norm_set(cats.get("nodes"))
    modes_map = _norm_set(cats.get("modes"), strip_bang=True)
    files_map = _norm_set(cats.get("files"))
    subjects_map = _norm_set(cats.get("subjects"))

    tokens = tokenize_nlp_input(text, catalogs=cats)
    results: List[TokenValidation] = []

    for tok in tokens:
        val_low = tok.value.lower()
        valid = True
        suggestion = ""

        if tok.kind == "notes":
            valid = True
        elif tok.kind == "hat":
            if "hats" in cats and cats.get("hats") is not None:
                valid = val_low in hats_map
                if not valid:
                    combined = {**hats_map, **nodes_map}
                    suggestion = _closest_match(tok.value, combined)
        elif tok.kind == "harness":
            if "harnesses" in cats and cats.get("harnesses") is not None:
                valid = val_low in harnesses_map
                if not valid:
                    suggestion = _closest_match(tok.value, harnesses_map)
        elif tok.kind == "lens":
            if "lenses" in cats and cats.get("lenses") is not None:
                valid = val_low in lenses_map
                if not valid:
                    suggestion = _closest_match(tok.value, lenses_map)
        elif tok.kind == "node":
            if "nodes" in cats and cats.get("nodes") is not None:
                valid = val_low in nodes_map
                if not valid:
                    suggestion = _closest_match(tok.value, nodes_map)
        elif tok.kind == "tag":
            if "modes" in cats and cats.get("modes") is not None:
                valid = val_low in modes_map
                if not valid:
                    suggestion = _closest_match(tok.value, modes_map)
        elif tok.kind == "file":
            in_catalog = val_low in files_map or any(k.endswith("/" + val_low) for k in files_map)
            exists_on_disk = Path(os.path.expanduser(tok.value)).exists()
            if "files" in cats and cats.get("files") is not None:
                valid = in_catalog or exists_on_disk
                if not valid:
                    suggestion = _closest_match(tok.value, files_map)
            else:
                valid = exists_on_disk or bool(tok.value)
        elif tok.kind == "subject":
            if "subjects" in cats and cats.get("subjects") is not None:
                valid = val_low in subjects_map
                if not valid:
                    suggestion = _closest_match(tok.value, subjects_map)
            else:
                valid = bool(tok.value)

        results.append(
            TokenValidation(
                raw=tok.raw,
                kind=tok.kind,
                value=tok.value,
                valid=valid,
                suggestion=suggestion,
                start=tok.start,
                end=tok.end,
            )
        )

    return results


def _candidates_for_sigil(sigil: str, catalogs: Dict[str, Any]) -> List[str]:
    if sigil == "@":
        hats = list(_norm_set(catalogs.get("hats")).values())
        nodes = [n for n in _norm_set(catalogs.get("nodes")).values() if n.lower() not in {h.lower() for h in hats}]
        return hats + nodes
    if sigil == "~":
        return list(_norm_set(catalogs.get("nodes")).values())
    if sigil == "^":
        return list(_norm_set(catalogs.get("harnesses")).values())
    if sigil == "%":
        return list(_norm_set(catalogs.get("lenses")).values())
    if sigil == "!":
        return list(_norm_set(catalogs.get("modes"), strip_bang=True).values())
    if sigil == "+":
        return list(_norm_set(catalogs.get("files")).values())
    if sigil == "*":
        return list(_norm_set(catalogs.get("subjects")).values())
    return []


def _token_bounds_at_cursor(text: str, cursor_pos: int) -> Tuple[int, int]:
    n = len(text)
    pos = max(0, min(cursor_pos, n))
    start = pos
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    end = pos
    while end < n and not text[end].isspace():
        end += 1
    return start, end


def complete_nlp_token(
    text: str,
    cursor_pos: int,
    catalogs: Optional[Dict[str, Any]] = None,
) -> Tuple[str, int, List[str]]:
    """Tab-complete the sigil token at ``cursor_pos``.

    Returns ``(new_text, new_cursor_pos, matching_candidates)``.
    Each candidate includes its leading sigil (e.g. ``"@developer"``).
    """
    cats = catalogs or {}
    pos = max(0, min(cursor_pos, len(text)))

    # Do not complete inside //notes
    notes_idx = text.find("//")
    if notes_idx != -1 and pos >= notes_idx:
        return text, pos, []

    start, end = _token_bounds_at_cursor(text, pos)
    token = text[start:end]
    if not token or token[0] not in "@^%*+!~":
        return text, pos, []

    sigil = token[0]
    typed = token[1:]
    typed_low = typed.lower()

    pool = _candidates_for_sigil(sigil, cats)
    if not pool:
        return text, pos, []

    matches = [cand for cand in pool if cand.lower().startswith(typed_low)]
    if not matches:
        return text, pos, []

    prefixed = [f"{sigil}{m}" for m in matches]

    if len(matches) == 1:
        replacement = prefixed[0]
        new_text = text[:start] + replacement + text[end:]
        new_cursor = start + len(replacement)
        return new_text, new_cursor, prefixed

    # Multiple matches: extend to longest common prefix (case-insensitive)
    lowered = [m.lower() for m in matches]
    lcp_len = len(os.path.commonprefix(lowered))
    if lcp_len > len(typed):
        common = matches[0][:lcp_len]
        replacement = f"{sigil}{common}"
        new_text = text[:start] + replacement + text[end:]
        new_cursor = start + len(replacement)
        return new_text, new_cursor, prefixed

    return text, pos, prefixed


def get_ghost_hint(
    text: str,
    cursor_pos: int,
    catalogs: Optional[Dict[str, Any]] = None,
) -> str:
    """Return the dimmed completion suffix for the token at ``cursor_pos``."""
    pos = max(0, min(cursor_pos, len(text)))
    start, end = _token_bounds_at_cursor(text, pos)
    if pos != end:
        return ""
    token = text[start:end]
    if not token or token[0] not in "@^%*+!~":
        return ""
    _, _, matches = complete_nlp_token(text, pos, catalogs=catalogs)
    if not matches:
        return ""
    top = matches[0]
    if top.lower().startswith(token.lower()) and len(top) > len(token):
        return top[len(token):]
    return ""


def _safe_pair(pair_id: int, use_color: bool) -> int:
    if not use_color:
        return 0
    try:
        return curses.color_pair(pair_id)
    except Exception:
        return 0


def render_nlp_line(
    win: Any,
    y: int,
    x: int,
    width: int,
    text: str,
    validations: Sequence[TokenValidation],
    ghost_hint: str = "",
    *,
    has_color: Optional[bool] = None,
) -> None:
    """Render an NLP input line with green valid tokens, red invalid tokens, and dimmed ghost hint."""
    if win is None or width <= 0:
        return

    if has_color is None:
        try:
            use_color = bool(curses.has_colors())
        except Exception:
            use_color = False
    else:
        use_color = bool(has_color)

    attr_valid = _safe_pair(2, use_color) | curses.A_BOLD
    attr_invalid = _safe_pair(4, use_color) | curses.A_BOLD
    attr_notes = curses.A_DIM
    attr_normal = curses.A_NORMAL

    # Build sorted non-overlapping spans from validations
    spans: List[Tuple[int, int, int]] = []
    search_cursor = 0
    for v in validations:
        s, e = v.start, v.end
        if s == 0 and e == 0 and v.raw:
            idx = text.find(v.raw, search_cursor)
            if idx == -1:
                continue
            s, e = idx, idx + len(v.raw)
        search_cursor = max(search_cursor, e)
        if v.kind == "notes":
            attr = attr_notes
        elif v.valid:
            attr = attr_valid
        else:
            attr = attr_invalid
        spans.append((s, e, attr))

    spans.sort(key=lambda t: t[0])

    col = 0
    pos = 0
    max_w = int(width)

    def _emit(chunk: str, attr: int) -> None:
        nonlocal col
        if not chunk or col >= max_w:
            return
        remaining = max_w - col
        clipped = chunk[:remaining]
        try:
            win.addnstr(y, x + col, clipped, len(clipped), attr)
        except Exception:
            pass
        col += len(clipped)

    for s, e, attr in spans:
        if s > pos:
            _emit(text[pos:s], attr_normal)
        if e > s:
            _emit(text[max(pos, s):e], attr)
        pos = max(pos, e)

    if pos < len(text):
        _emit(text[pos:], attr_normal)

    if ghost_hint and col < max_w:
        _emit(ghost_hint, curses.A_DIM)
