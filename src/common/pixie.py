"""Pixie statuslines: machine-owned transient composer frames.

One module owns every Pixie rule so the trigger (adopt/type/swap),
the nudge (clear-before-send, Pixie-heal), the verdict (stillness
normalization), and the cascade classifier (buffered carve-out, hash
normalization) can never drift apart again. Previously these rules
lived in four files with three hand-synced regex copies; every fix
had to land in all of them or the composer wedged.

A Pixie frame is a bracketed, prefixed tag typed into the agent's
input field for immediate Alt+A feedback: `❯ [pixie:…]`. Frames are
staged — the composer shows what the pipeline is actually doing, so
a label never claims work that has not started:

    checking  — trigger adopted/typed the line; capture + status next
    drafting  — verdict/draft network call in flight (see set_drafting)
    busy / starting / armed / done / held — terminal hold frames

Only machine-owned frames match: any co-typed operator text fails
`is_pixie_only` and keeps the buffered hold, so a mashed draft stays
impossible. Stdlib only (re): cascade imports this with zero new
weight, and the agent side passes its lib/capture seams in so this
module never imports them (no cycles).
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional


#: Staged working frames (in pipeline order).
CHECKING = "[pixie:checking…]"
DRAFTING = "[pixie:drafting…]"

#: Terminal hold frames: the composer keeps one of these (never a
#: working frame) when a press ends without a send.
BUSY = "[pixie:busy — Alt+A again to force]"
STARTING = "[pixie:starting — Alt+A again to retry]"
ARMED = "[pixie:armed — Alt+A again to force now]"
HELD = "[pixie:held — Alt+A again to retry]"
DONE = "[pixie:done — Alt+A again to progress]"
USAGE_WALL = "[pixie:held — usage limit reached]"
#: Retired from active use (contested presses are observe-only) but
#: kept recognized: a stranded copy from an older press adopts
#: instead of wedging.
IN_FLIGHT = "[pixie:in-flight — Alt+A again to queue]"

TERMINAL_FRAMES = frozenset({BUSY, STARTING, ARMED, HELD, DONE, IN_FLIGHT, USAGE_WALL})
WORKING_FRAMES = frozenset({CHECKING, DRAFTING})

#: Composer tails holding nothing but Pixie frames (one or stacked).
#: Stacked frames from overlapping presses read the same as one so
#: the next press heals instead of wedging on buffered_hold.
ONLY_RE = re.compile(r"(?:\[pixie:[^\]]+\]\s*)+$")

#: Prompt glyphs that can lead a composer line (mirrors the
#: classifier's PROMPT_TRAILING_GLYPHS; kept local so this module
#: stays dependency-free).
GLYPHS = ("❯", "›", "»", "→", "➜", "$", "%", "#", ">")

PROMPT_LINE_RE = re.compile(
    r"""^(?:
        # 1. Standalone or path-prefixed arrow glyphs (❯, ›, », →, ➜)
        \s*(?:[A-Za-z0-9._~/-]+(?:\s+git:\([^)]+\))?\s+)?([❯›»→➜])(?:\s*(.*)|$)
        |
        # 2. Python REPL: ">>> " or "... " (before standalone >)
        \s*(>>>|\.\.\.)(?:\s*(.*)|$)
        |
        # 3. IPython: "In [1]: "
        \s*(In\s*\[\d+\]:)(?:\s*(.*)|$)
        |
        # 4. PowerShell or Windows CMD prompt: PS C:\path> or C:\path> or PS>
        \s*(?:PS\s+[^>\n]+|PS|[A-Za-z]:\\[^>\n]*)(>)(?:\s*(.*)|$)
        |
        # 5. Standalone or tool-prefixed composer prompt ">" (e.g. agy, claude-code)
        \s*(?:[A-Za-z0-9._~/-]+\s+)?(>)(?:\s*(.*)|$)
        |
        # 6. POSIX shell prompts with optional [user@host:path] and $, #, or % (zsh, bash, sh)
        \s*(?:\[[^\]\n]+\]|(?:\([A-Za-z0-9._-]+\)\s+)?[A-Za-z0-9._~/-]+@[A-Za-z0-9._-]+(?::[^$#%\n]*|\s+[^$#%\n]*)|\b[A-Za-z][A-Za-z0-9._~/-]*)?([$#%])(?:\s+(.*)|$)
    )$""",
    re.VERBOSE,
)


def is_prompt_line(line: str) -> bool:
    """True when the line matches an interactive shell or composer prompt."""
    return bool(PROMPT_LINE_RE.match((line or "").rstrip()))


def tail_after_glyph(line: str) -> str:
    """Composer text after the interactive prompt glyph ("" when none or not a prompt)."""
    m = PROMPT_LINE_RE.match((line or "").rstrip())
    if not m:
        return ""
    for i in range(1, len(m.groups()) + 1, 2):
        if m.group(i) is not None:
            tail = m.group(i + 1) or ""
            return tail.strip()
    return ""


def is_pixie_only(tail: str) -> bool:
    """True when a composer tail holds only Pixie frame(s).

    `❯ [pixie:drafting…]` is the parked prompt beneath transient
    machine feedback, not a draft — safe to steer. Any co-typed
    operator text fails the match and stays buffered.
    """
    tail = (tail or "").strip()
    return bool(tail) and bool(ONLY_RE.match(tail))


def pixie_or_empty(tail: str) -> bool:
    """True when a composer tail is empty or Pixie-only (adoptable)."""
    return not (tail or "").strip() or is_pixie_only(tail)


def bare_glyph_line(line: str) -> str:
    """Collapse a Pixie-only composer line to its bare glyph.

    `❯ [pixie:drafting…][pixie:drafting…]` → `❯`: our own animation
    frames are not pane motion (stillness) and must not invalidate
    hashes (fingerprint). Lines with operator text, or with no
    prompt glyph, pass through untouched.
    """
    text = (line or "").rstrip()
    m = PROMPT_LINE_RE.match(text)
    if not m:
        return line
    tail = tail_after_glyph(text)
    if is_pixie_only(tail):
        for i in range(1, len(m.groups()) + 1, 2):
            if m.group(i) is not None:
                glyph = m.group(i)
                idx = text.rfind(glyph)
                if idx >= 0:
                    return text[:idx + len(glyph)]
                break
    return line


def heal_snapshot_lines(lines: List[str], last: str) -> List[str]:
    """Rewrite a Pixie-only composer line to its bare glyph.

    The nudge's Pixie-heal: the snapshot's last meaningful line,
    when Pixie-only, reads as the empty prompt it is — whether
    stranded by a crash or settled as a terminal hold frame by the
    previous press. Returns the (possibly rewritten) line list.
    """
    tail = tail_after_glyph(last or "")
    if not (tail and is_pixie_only(tail)):
        return lines
    out = list(lines or [])
    for i in range(len(out) - 1, -1, -1):
        if (out[i] or "").strip() == (last or "").strip():
            out[i] = bare_glyph_line(out[i])
            break
    return out


def adopt(current: str, line: str = CHECKING) -> Dict[str, Any]:
    """Pure adopt-or-type decision for the current composer tail.

    Returns {"action", "line"} where action is one of:
      adopted   — tail is exactly `line` or a terminal frame: reuse.
      collapse  — tail is Pixie-only but otherwise different (a
                  stack): clear once, then type `line`.
      type      — composer empty: type `line`.
      skipped   — operator text present: touch nothing.
    The caller performs the I/O (clear/type) and reports the mode;
    this function only classifies, so it stays unit-testable with
    no seams.
    """
    want = (line or "").strip()
    tail = (current or "").strip()
    if tail == want or tail in TERMINAL_FRAMES or tail in WORKING_FRAMES:
        return {"action": "adopted", "line": tail}
    if tail and not is_pixie_only(tail):
        return {"action": "skipped", "line": want,
                "reason": "composer holds operator text"}
    if tail:
        return {"action": "collapse", "line": want}
    return {"action": "type", "line": want}


def swap_guard(current: str, from_line: str) -> Optional[str]:
    """Exact-match guard for frame swaps (None = may swap).

    Returns the abort reason when the composer no longer holds
    exactly `from_line`: operator co-typed, line vanished, or a
    different frame landed. Callers swap only on None.
    """
    want = (from_line or "").strip()
    tail = (current or "").strip()
    if not want:
        return "empty frame"
    if tail != want:
        return "line already gone" if not tail else "composer changed"
    return None


def settle_frame(status: str) -> str:
    """Terminal frame for a nudge hold on the given pane status.

    Turn-complete panes settle DONE (press 1 armed the progression
    override; press 2 fires it); every other hold settles HELD.
    """
    return DONE if (status or "") == "completed" else HELD
