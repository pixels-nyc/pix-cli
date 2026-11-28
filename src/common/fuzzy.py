"""Shared fuzzy file/app matcher for PiX OS.

Single source of truth for subsequence + alias + token matching, used by
the `search` CLI (and therefore mod+space) and the spawn TUI @file picker.
Ported from centralized-gtk-search/bool_query.py matcher core so both
frontends share one ranking — no drift between launchers.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

COMMON_ALIASES = {
    "man": {"mgmt", "management", "manager", "manual"},
    "mgmt": {"management", "manager", "man"},
    "management": {"mgmt", "man", "manager"},
    "proj": {"project", "projects"},
    "project": {"proj", "projects"},
    "projects": {"project", "proj"},
    "doc": {"document", "docs", "documentation"},
    "docs": {"doc", "document", "documentation"},
    "cfg": {"config", "configuration"},
    "conf": {"config", "configuration"},
    "config": {"cfg", "conf", "configuration"},
    "dev": {"devel", "development"},
    "dir": {"directory", "folder"},
    "dirs": {"directories", "folders"},
}


def is_subsequence(sub: str, text: str) -> bool:
    if not sub:
        return True
    if len(sub) > len(text):
        return False
    it = iter(text)
    return all(c in it for c in sub)


def match_token_fuzzy(token: str, candidate_text: str) -> bool:
    t = token.lower().strip()
    c = candidate_text.lower().strip()
    if not t or not c:
        return False
    if t in c:
        return True
    c_parts = [p for p in re.split(r"[-_.\s/]+", c) if p]
    if any(p.startswith(t) or (len(p) >= 3 and t.startswith(p)) for p in c_parts):
        return True
    aliases = COMMON_ALIASES.get(t, set())
    for a in aliases:
        if a in c or any(p.startswith(a) or a.startswith(p) for p in c_parts):
            return True
    if len(t) >= 3 and any(is_subsequence(t, p) for p in c_parts):
        return True
    return False


def match_query_fuzzy(query: str, path_str: str) -> bool:
    q = query.lower().strip()
    p = path_str.lower().strip()
    if not q or not p:
        return False
    name = Path(path_str).name.lower()
    if q in name or q in p:
        return True
    q_tokens = [t for t in re.split(r"[-_\s/]+", q) if t]
    name_tokens = [t for t in re.split(r"[-_\s/]+", name) if t]
    path_tokens = [t for t in re.split(r"[-_\s/]+", p) if t]
    for q_tok in q_tokens:
        tok_matched = False
        aliases = COMMON_ALIASES.get(q_tok, set())
        for cand_tok in name_tokens:
            if cand_tok == q_tok:
                tok_matched = True
                break
            if cand_tok.startswith(q_tok) or (len(cand_tok) >= 3 and q_tok.startswith(cand_tok)):
                tok_matched = True
                break
            if cand_tok in aliases:
                tok_matched = True
                break
            for a in aliases:
                if cand_tok.startswith(a) or a.startswith(cand_tok):
                    tok_matched = True
                    break
            if tok_matched:
                break
            if len(q_tok) >= 3 and is_subsequence(q_tok, cand_tok):
                tok_matched = True
                break
            if len(cand_tok) >= 3 and is_subsequence(cand_tok, q_tok):
                tok_matched = True
                break
        if not tok_matched:
            for cand_tok in path_tokens:
                if cand_tok == q_tok or cand_tok.startswith(q_tok):
                    tok_matched = True
                    break
                if cand_tok in aliases:
                    tok_matched = True
                    break
                if len(q_tok) >= 3 and is_subsequence(q_tok, cand_tok):
                    tok_matched = True
                    break
        if not tok_matched:
            return False
    return True


@dataclass(order=True)
class ScoredPath:
    score: float
    path: str = field(compare=False)

    def to_dict(self):
        return {"path": self.path, "score": round(self.score, 3)}


def rank_paths(query: str, candidates, limit: int = 20) -> list:
    """Rank candidate paths against a query. Best first, capped at limit."""
    q = query.lower().strip()
    if not q:
        return []
    scored: list = []
    for cand in candidates:
        s = str(cand)
        name = Path(s).name.lower()
        pl = s.lower()
        if q == name:
            score = 100.0
        elif name.startswith(q):
            score = 80.0
        elif q in name:
            score = 60.0
        elif q in pl:
            score = 40.0
        elif not match_query_fuzzy(q, s):
            continue
        else:
            # Fuzzy tier: name-token hits outrank deep-path hits.
            q_tokens = [t for t in re.split(r"[-_\s/]+", q) if t]
            name_tokens = [t for t in re.split(r"[-_\s/]+", name) if t]
            hits = sum(1 for qt in q_tokens for nt in name_tokens
                       if nt.startswith(qt) or (len(qt) >= 3 and is_subsequence(qt, nt)))
            score = 20.0 + 5.0 * hits - 0.01 * len(s)
        scored.append(ScoredPath(score=score, path=s))
    scored.sort(reverse=True)
    return scored[:max(0, limit)]
