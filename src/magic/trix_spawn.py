"""Spawn-agent modal helpers for trix: hat registry + nav-socket defaults.

Replaces the legacy hard-coded hat list with hats discovered from the
same directories ``agent`` uses (``HATS_DIRS``), and picks the default
harness from the tmux socket under the trix cursor.
"""
from __future__ import annotations

import os
import re
import time
from typing import Dict, List, Optional, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.dirname(_HERE)

# Preferred ordering; anything else is appended alphabetically.
_HAT_ORDER = ("developer", "coordinator", "planner", "operator",
              "reviewer", "tester", "auditor", "architect", "researcher")

LEGACY_HATS: List[Tuple[str, str]] = [
    ("developer", "Task Execution Developer (code, refactor, tests)"),
    ("operator", "Fleet & Cluster Operator (deployment, triage, repair)"),
    ("coordinator", "Workflow Coordinator (DAG planning, decomposition)"),
    ("auditor", "Security & Quality Auditor (boundaries, diff audit)"),
]
RAW_HAT = ("raw", "Raw Agent Shell (interactive session without Hat prompt)")

_CACHE: Dict[str, object] = {"ts": 0.0, "hats": None}
_TTL = 30.0


def _hat_dirs() -> List[str]:
    home = os.path.expanduser("~")
    dirs = [
        os.path.join(home, ".config", "hats"),
        os.path.join(home, "pix-hats"),
        os.path.join(home, ".config", "pix", "hats", "core"),
        os.path.join(_SRC, "hat", "hats"),
    ]
    return [d for d in dirs if os.path.isdir(d)]


def _frontmatter(text: str) -> Dict[str, str]:
    """Minimal top-level `key: value` frontmatter parse (no yaml dep)."""
    m = re.match(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", text, re.S)
    if not m:
        return {}
    out: Dict[str, str] = {}
    for line in m.group(1).splitlines():
        km = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if km and km.group(2).strip():
            out[km.group(1)] = km.group(2).strip().strip("\"'")
    # nested harness.model
    mm = re.search(r"^harness:\s*\n(?:[ \t]+.*\n?)*", m.group(1), re.M)
    if mm:
        mod = re.search(r"^[ \t]+model:\s*(\S+)", mm.group(0), re.M)
        if mod:
            out["model"] = mod.group(1).strip("\"'")
    return out


def load_hats(force: bool = False) -> List[Dict[str, str]]:
    """Discover hats: [{id, desc, display, klass, model, prompt}]."""
    now = time.monotonic()
    if (not force and _CACHE["hats"] is not None
            and now - float(_CACHE["ts"]) < _TTL):
        return list(_CACHE["hats"])  # type: ignore[arg-type]
    found: Dict[str, Dict[str, str]] = {}
    for d in _hat_dirs():
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for fn in names:
            if fn.startswith(".") or not fn.endswith(".md"):
                continue
            hid = fn[:-3]
            if hid in found or hid.upper() == hid:  # skip README-like
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as fh:
                    fm = _frontmatter(fh.read(16384))
            except OSError:
                continue
            if not fm:
                continue
            hid = fm.get("name") or hid
            found[hid] = {
                "id": hid,
                "desc": fm.get("description", ""),
                "display": fm.get("display_name", hid),
                "klass": fm.get("class", ""),
                "model": fm.get("model", ""),
                "prompt": fm.get("starting_prompt", ""),
            }
    ordered = [h for h in _HAT_ORDER if h in found]
    ordered += sorted(h for h in found if h not in ordered)
    hats = [found[h] for h in ordered]
    _CACHE["ts"] = now
    _CACHE["hats"] = hats
    return list(hats)


def hat_presets() -> List[Tuple[str, str]]:
    """(id, one-line description) for the spawn modal; `raw` always last."""
    hats = load_hats()
    if hats:
        rows = [(h["id"], h["display"] + (f" — {h['desc']}" if h["desc"]
                                          else "")) for h in hats]
    else:
        rows = list(LEGACY_HATS)
    rows.append(RAW_HAT)
    return rows


def hat_detail(hat_id: str) -> Optional[Dict[str, str]]:
    for h in load_hats():
        if h["id"] == hat_id:
            return h
    return None


def harness_index_for_socket(presets: Sequence[Sequence[str]],
                             socket: Optional[str],
                             default: str) -> int:
    """Index of the harness matching the nav socket, else the default."""
    names = [p[0] for p in presets]
    for cand in (socket, default):
        if cand and cand in names:
            return names.index(cand)
    return 0


def wrap_objective(text: str, width: int, max_lines: int = 6) -> List[str]:
    """Wrap a (possibly multi-line) objective; keep the tail visible."""
    out: List[str] = []
    for raw in (text or "").split("\n"):
        while len(raw) > width:
            out.append(raw[:width])
            raw = raw[width:]
        out.append(raw)
    if len(out) > max_lines:
        out = ["…"] + out[-(max_lines - 1):]
    return out


CONTEXT_MAX_BYTES = 20000


def default_hat_index(presets: Sequence[Sequence[str]], harness: str) -> int:
    """Index of the harness's configured default hat (else developer, else 0)."""
    names = [p[0] for p in presets]
    try:
        _d = _defaults()
        want = _d.spawn_default_hat(harness)
    except Exception:
        want = "developer"
    for cand in (want, "developer"):
        if cand in names:
            return names.index(cand)
    return 0


def _defaults():
    import sys
    if _SRC not in sys.path:
        sys.path.insert(0, _SRC)
    from common import defaults
    return defaults


def compose_prompt(objective: str, accept: str = "",
                   context_path: str = "") -> Tuple[str, str]:
    """Build the spawn prompt. Returns (prompt, error); error != "" aborts."""
    parts = [objective.strip()]
    if accept.strip():
        parts.append("## Acceptance criteria\n" + accept.strip())
    cp = (context_path or "").strip()
    if cp:
        full = os.path.abspath(os.path.expanduser(cp))
        try:
            with open(full, "rb") as fh:
                raw = fh.read(CONTEXT_MAX_BYTES + 1)
        except OSError as e:
            return "", f"context file unreadable: {cp} ({e.strerror or e})"
        trunc = len(raw) > CONTEXT_MAX_BYTES
        text = raw[:CONTEXT_MAX_BYTES].decode("utf-8", "replace")
        parts.append(f"## Context: {full}\n" + text
                     + ("\n[…truncated]" if trunc else ""))
    return "\n\n".join(x for x in parts if x), ""
