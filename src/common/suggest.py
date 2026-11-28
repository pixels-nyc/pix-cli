#!/usr/bin/env python3
"""
suggest.py — Shared did-you-mean / fuzzy-match helper for PiX OS CLIs.

Pure stdlib (difflib). Case-insensitive matching so `edp-1` finds
`eDP-1` and `-h` finds `-H`; original candidate spellings are always
returned. Callers decide cutoffs and how many matches to show.
"""

from __future__ import annotations

import argparse
import difflib
from typing import Iterable, List, Optional, Tuple


def similarity(a: object, b: object) -> float:
    """Case-insensitive SequenceMatcher ratio in [0.0, 1.0]."""
    return difflib.SequenceMatcher(None, str(a).lower(), str(b).lower()).ratio()


def suggest_scored(
    word: object,
    candidates: Iterable[object],
    n: int = 3,
    cutoff: float = 0.6,
) -> List[Tuple[str, float]]:
    """(candidate, score) pairs best-first, scores >= cutoff."""
    w = str(word or "")
    scored: List[Tuple[str, float]] = []
    for cand in candidates or []:
        c = str(cand)
        if not c:
            continue
        score = similarity(w, c)
        if score >= cutoff:
            scored.append((c, score))
    scored.sort(key=lambda t: (-t[1], t[0]))
    return scored[: max(0, n)]


def suggest(
    word: object,
    candidates: Iterable[object],
    n: int = 3,
    cutoff: float = 0.6,
) -> List[str]:
    """Candidate spellings best-first (see suggest_scored)."""
    return [c for c, _ in suggest_scored(word, candidates, n=n, cutoff=cutoff)]


def suggest_one(
    word: object,
    candidates: Iterable[object],
    cutoff: float = 0.6,
) -> Optional[str]:
    """Best candidate spelling, or None below cutoff."""
    matches = suggest(word, candidates, n=1, cutoff=cutoff)
    return matches[0] if matches else None


def _flag_core(token: object) -> str:
    """Flag spelling minus dashes and =value (`--head=x` -> `head`)."""
    core = str(token or "").split("=", 1)[0]
    return core.lstrip("-")


def suggest_flag(
    token: object,
    known: Iterable[object],
    n: int = 2,
    cutoff: float = 0.6,
) -> List[str]:
    """Did-you-mean over flag spellings; returns original spellings."""
    core = _flag_core(token)
    if not core:
        return []
    scored = sorted(
        ((similarity(core, _flag_core(k)), str(k)) for k in known or []),
        key=lambda t: (-t[0], t[1]),
    )
    return [orig for score, orig in scored if score >= cutoff][: max(0, n)]


class HintParser(argparse.ArgumentParser):
    """ArgumentParser that appends did-you-mean to choice/flag errors.

    Drop-in replacement: `parser = HintParser(...)` instead of
    `argparse.ArgumentParser(...)`. Only amends messages argparse
    already emits; exit codes and formatting are unchanged.
    """

    _hint_last_cmd: Optional[str] = None

    def _parse_known_args(self, arg_strings, namespace, intermixed=False):
        # Record the invoked subcommand BEFORE argparse can error: with
        # subparsers, unrecognized-argument errors fire on the parent
        # (argparse bubbles extras up), so error() needs to know which
        # subcommand's flags to suggest from.
        namespace, extras = super()._parse_known_args(
            arg_strings, namespace, intermixed)
        try:
            for action in self._actions:
                if isinstance(action, argparse._SubParsersAction):
                    cmd = getattr(namespace, action.dest, None)
                    if isinstance(cmd, str) and cmd:
                        self._hint_last_cmd = cmd
        except Exception:
            pass
        return namespace, extras

    def error(self, message: str) -> "None":
        import re as _re
        hint = ""
        try:
            m = _re.search(r"invalid choice: '([^']+)'", message)
            if m:
                bad = m.group(1)
                cands = self._hint_choices()
                guesses = suggest(bad, cands, n=2)
                if guesses:
                    hint = f" Did you mean {' / '.join(guesses)}?"
            else:
                m2 = _re.search(
                    r"(?:unrecognized arguments|unexpected argument):?\s*(\S+)",
                    message)
                if m2:
                    guesses = suggest_flag(m2.group(1),
                                           self._hint_flags_scoped(), n=2)
                    if guesses:
                        hint = f" (did you mean {' / '.join(guesses)}?)"
        except Exception:
            hint = ""
        argparse.ArgumentParser.error(
            self, f"{message}.{hint}" if hint else message)

    def _hint_choices(self) -> List[str]:
        out: List[str] = []
        try:
            for action in self._actions:
                if action.choices:
                    try:
                        out.extend(str(c) for c in action.choices
                                   if not str(c).startswith("-"))
                    except TypeError:
                        pass
        except Exception:
            pass
        return sorted(set(out))

    def _hint_flags(self) -> List[str]:
        out: List[str] = []
        try:
            for action in self._actions:
                out.extend(str(o) for o in getattr(action, "option_strings",
                                                  []) or [])
        except Exception:
            pass
        return sorted(set(out))

    def _hint_subparser(self, cmd: str):
        """Subparser instance for cmd, or None."""
        try:
            for action in self._actions:
                if isinstance(action, argparse._SubParsersAction):
                    mapping = getattr(action, "_name_parser_map", None)
                    if mapping and cmd in mapping:
                        return mapping[cmd]
                    choices = getattr(action, "choices", None)
                    if isinstance(choices, dict) and cmd in choices:
                        return choices[cmd]
        except Exception:
            pass
        return None

    def _hint_flags_scoped(self) -> List[str]:
        """Own flags plus the invoked subcommand's flags.

        Unrecognized-argument errors surface on the parent parser, whose
        own flags (usually just -h/--help) can never match a subcommand
        flag typo. Scope candidates to the recorded subcommand when
        known, else all subparsers.
        """
        cands = set(self._hint_flags())
        try:
            cmds = [self._hint_last_cmd] if self._hint_last_cmd else []
            if not cmds:
                for action in self._actions:
                    if isinstance(action, argparse._SubParsersAction):
                        mapping = getattr(action, "_name_parser_map", {})
                        cmds.extend(mapping.keys())
            for cmd in cmds:
                sub = self._hint_subparser(cmd)
                if sub is None:
                    continue
                for action in getattr(sub, "_actions", []):
                    cands.update(str(o) for o in
                                 getattr(action, "option_strings", []) or [])
        except Exception:
            pass
        return sorted(cands)
