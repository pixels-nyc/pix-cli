#!/usr/bin/env python3
"""agent_auto_verdict.py — Pane judgments: terminal state + stillness.

Worker-completion classification, stillness verification, composer
predicates, and the layered idle-progress verdict. Pure judgments
over captured text (recapture arrives as a callback). Depends only
on agent_auto_base. Re-exported through the agent_auto facade.
"""

import os
import re
import sys
import time
from typing import Any, Dict, Optional

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base

PROGRESS_STILLNESS_SEC = 4.0

#: Forward-compatible terminal aliases: interview/haults TUI states and
#: external classifiers may report a settled pane as "static" (idle,
#: forward queued text) or "finished" (turn-complete, disarm the queue).
#: Normalized before the armed-nudge firing decision so queued text is
#: forwarded only at genuinely settled states — never while running.
FORWARDABLE_STATUS_ALIASES = {
    "static": "idle",
    "finished": "completed",
}


def normalize_forwardable_status(status: str) -> str:
    """Map TUI state aliases to canonical firing statuses (never raises).

    "static" -> "idle" (settled: queued text may forward),
    "finished" -> "completed" (turn-complete: armed queue disarms).
    Every other value passes through unchanged, so "running" still
    waits and unknown ("") still holds.
    """
    try:
        s = (status or "").strip().lower()
    except Exception:
        return status
    return FORWARDABLE_STATUS_ALIASES.get(s, s)


def classify_and_arbitrate_prompt(
    prompt_text: str,
    *,
    global_level: int = 0,
    surface: str = "",
    surface_levels: Optional[Dict[str, int]] = None,
    action_kind: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Delegate prompt risk classification & arbitration to approval_queue."""
    try:
        from agent.approval_queue import arbitrate_approval
    except ImportError:
        from approval_queue import arbitrate_approval  # type: ignore
    return arbitrate_approval(
        prompt_text,
        global_level=global_level,
        surface=surface,
        surface_levels=surface_levels,
        action_kind=action_kind,
        metadata=metadata,
    )

#: Verdict-cache TTL: one model call per pane digest per window.
#: Matches the interject cooldown scale so a held/undecided prompt
#: cannot burn a verdict every sweep (WO-AUTO-006).
VERDICT_CACHE_TTL_SEC = 600.0
VERDICT_CACHE_MAX_ENTRIES = 200

#: In-memory digest -> (expires_ts, verdict dict). State-persisted
#: mirror lives under auto-state "verdict_cache" for cross-process
#: reuse (one-shot CLI invocations have cold memory).
_VERDICT_CACHE: Dict[str, Dict[str, Any]] = {}


def _live_region(pane_text: str, n: int = 8) -> str:
    """Last n non-empty stripped lines joined (stillness comparator)."""
    lines = [line.strip() for line in (pane_text or "").splitlines() if line.strip()]
    return "\n".join(lines[-n:])


_WATCHER_TIMER_RE = re.compile(r"\d+h\s+\d+m\s+\d+s")
_WATCHER_QUEUED_RE = re.compile(r"\d+\s+queued\s*$", re.IGNORECASE)
_WATCHER_QUEUED_COUNT_RE = re.compile(r"\d+(?=\s+queued)", re.IGNORECASE)
_WATCHER_BULLET_RE = re.compile(r"^(\W*)[◇◆]")


#: Pixie rules live in common.pixie (single owner); local names
#: stay as aliases so existing patch-points keep resolving.
def _pixie_lib():
    """common.pixie, resolved relative to this file (no cycles)."""
    try:
        from common import pixie as mod
        return mod
    except ImportError:
        pass
    try:
        _src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _src not in sys.path:
            sys.path.insert(0, _src)
        from common import pixie as mod
        return mod
    except ImportError:
        return None


_pixie_mod = _pixie_lib()
if _pixie_mod is not None:
    _PIXIE_ONLY_RE = _pixie_mod.ONLY_RE
    _PIXIE_GLYPHS = _pixie_mod.GLYPHS
else:  # pragma: no cover - common always ships with agent
    _PIXIE_ONLY_RE = re.compile(r"(?:\[pixie:[^\]]+\]\s*)+$")
    _PIXIE_GLYPHS = ("❯", "$", "#", ">")


def _pixie_bare_glyph(line: str) -> str:
    """Composer line with a Pixie-only tail collapsed to its glyph.

    `❯ [pixie:drafting…][pixie:drafting…]` → `❯`: animation frames
    from overlapping presses must not read as pane motion. Lines
    with operator text (or no prompt glyph) pass through untouched.
    """
    if _pixie_mod is not None:
        return _pixie_mod.bare_glyph_line(line)
    for _g in _PIXIE_GLYPHS:
        _idx = (line or "").find(_g)
        if _idx >= 0:
            _tail = line[_idx + len(_g):].strip()
            if _tail and _PIXIE_ONLY_RE.match(_tail):
                return line[:_idx + len(_g)]
            return line
    return line


def _stillness_region(pane_text: str, n: int = 8) -> str:
    """_live_region with session-clock churn normalized out.

    Watcher rows tick every second (`watching … 9h 58m 17s`,
    `watching · 2 queued`) and blink their bullet (◇/◆); comparing
    them raw pins every parked watcher pane as permanently running.
    Pixie-only composer tails collapse to the bare glyph for the
    same reason: our own animation frames are not pane motion.
    Content still compares byte-exact — only watching rows with a
    session timer or queued count, and Pixie-only tails, rewrite.
    """
    out = []
    for line in _live_region(pane_text, n=n).splitlines():
        if "watching" in line and (_WATCHER_TIMER_RE.search(line)
                                   or _WATCHER_QUEUED_RE.search(line)):
            line = _WATCHER_TIMER_RE.sub("Hh MMm SSs", line)
            line = _WATCHER_QUEUED_COUNT_RE.sub("N", line)
            line = _WATCHER_BULLET_RE.sub(r"\1•", line)
        else:
            line = _pixie_bare_glyph(line)
        out.append(line)
    return "\n".join(out)


def _pane_looks_starting(pane_text: str) -> bool:
    """True when the pane is too empty to judge (init/render churn).

    A settled agent TUI carries dozens of alphanumerics across
    hundreds of characters; a blank or half-painted frame during
    startup carries almost none. Only ever explains a 'running'
    verdict — never permits an injection.
    """
    text = pane_text or ""
    if len(text.strip()) >= 120:
        return False
    return sum(1 for ch in text if ch.isalnum()) < 20


def _pane_has_buffered_input(pane_text: str) -> bool:
    """True when the composer holds unsubmitted text (pure regex).

    A prompt glyph followed by draft text means the agent (or
    operator) is mid-composition: injecting would mash the draft,
    so 'running' here must read as a hold, never as live work.
    False when the classifier is unavailable (legacy message kept).
    """
    try:
        s1 = base._system_one_lib()
        fn = getattr(s1, "pane_last_line_state", None) if s1 else None
        if fn is None:
            return False
        return fn(pane_text or "") == "prompt_buffered"
    except Exception:
        return False


def _pane_shows_active_markers(pane_text: str) -> bool:
    """True when execution markers render in the live region (pure regex).

    Mirrors classifier rule 1: markers always win, even under a
    buffered composer (mid-turn ghost hints and user interjections
    share the pane with genuinely live rows). False when the
    classifier is unavailable.
    """
    try:
        s1 = base._system_one_lib()
        fn = getattr(s1, "detect_active_execution", None) if s1 else None
        if fn is None:
            return False
        return bool(fn(pane_text or ""))
    except Exception:
        return False


_SECOND_TIMER_RE = re.compile(r"\(\d+s\b")


def _has_second_timer(live_region: str) -> bool:
    """True when the region carries a live second-counter (`(8s`, `(4m 44s`)."""
    return bool(_SECOND_TIMER_RE.search(live_region or ""))


_STILLNESS_PROBE_INTERVALS = (0.05, 0.1, 0.25)


def _terminal_status(pane_text: str, recapture=None,
                     stillness_sec: float = PROGRESS_STILLNESS_SEC) -> str:
    """Terminal-state check via the worker classifier ("" when unknown).

    When the snapshot says "running" and a recapture callable is given,
    stillness is verified via progressive probes (0.05s -> 0.1s -> 0.25s)
    up to stillness_sec: returning "running" early as soon as the live
    region changes. A live region byte-identical after the full delay
    is stale chrome on a dead pane, not a working agent, and downgrades
    to "idle" — unless it carries a STRONG execution marker with no
    second-timer (timers must advance on a live UI, so a frozen `(8s`
    proves the renderer is dead; a bare marker with no timer to judge
    stays "running").
    """
    try:
        s1 = base._system_one_lib()
        if s1 is None:
            return ""
        res = s1.evaluate_worker_completion({"pane_text": pane_text})
        status = str((res or {}).get("status", ""))
    except Exception:
        return ""
    if status != "running" or recapture is None:
        return status
    total = max(0.0, float(stillness_sec))
    fresh = ""
    try:
        if total <= 0.0:
            fresh = recapture() or ""
        else:
            elapsed = 0.0
            idx = 0
            while elapsed < total:
                step = _STILLNESS_PROBE_INTERVALS[min(idx, len(_STILLNESS_PROBE_INTERVALS) - 1)]
                dt = min(step, total - elapsed)
                if dt <= 0.0:
                    break
                time.sleep(dt)
                elapsed += dt
                idx += 1
                fresh = recapture() or ""
                if fresh.strip() and _stillness_region(pane_text) != _stillness_region(fresh):
                    return "running"
        if not fresh.strip() and (pane_text or "").strip():
            # Blank re-read of a live pane: RC flake or dying pane.
            # One retry separates transient errors from real blanks;
            # a still-blank pane reads unknown below, never "running".
            if total > 0.0:
                time.sleep(min(1.0, total))
            try:
                fresh = recapture() or ""
            except Exception:
                fresh = ""
    except Exception:
        return "running"
    if not fresh.strip() and (pane_text or "").strip():
        return ""
    if _stillness_region(pane_text) != _stillness_region(fresh):
        return "running"
    try:
        strong = s1.detect_active_execution(fresh, strong_only=True)
    except Exception:
        return "running"
    if not strong:
        return "idle"
    if _has_second_timer(_live_region(fresh)):
        return "idle"
    return "running"


def _verdict_digest(pane_text: str, transcript_excerpt: str = "",
                    task_hint: str = "") -> str:
    """Stable cache key: stillness-normalized live region + context."""
    import hashlib
    live = _stillness_region(pane_text or "", n=30)
    # Normalize transcript recency churn so second-counters do not invalidate the cache:
    cleaned_excerpt = re.sub(r"\[transcript store: updated \d+s ago\]",
                             "[transcript store: updated Xs ago]",
                             transcript_excerpt or "")
    raw = f"{live}\n---\n{cleaned_excerpt}\n---\n{task_hint or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _verdict_cache_get(digest: str):
    """Fresh cached verdict or None (memory first, state mirror next)."""
    now = time.time()
    entry = _VERDICT_CACHE.get(digest)
    if entry and entry.get("expires", 0) > now:
        return dict(entry.get("verdict") or {})
    if entry:
        _VERDICT_CACHE.pop(digest, None)
    try:
        import agent_auto_state as state_mod
        st = state_mod.get_auto_state() or {}
        stored = (st.get("verdict_cache") or {}).get(digest)
        if stored and stored.get("expires", 0) > now:
            verdict = dict(stored.get("verdict") or {})
            _VERDICT_CACHE[digest] = {"expires": stored["expires"],
                                      "verdict": verdict}
            return dict(verdict)
    except Exception:
        pass
    return None


def _verdict_cache_put(digest: str, verdict: Dict[str, Any]) -> None:
    """Store a verdict under digest with TTL (memory + state mirror)."""
    now = time.time()
    expires = now + VERDICT_CACHE_TTL_SEC
    slim = {k: verdict.get(k) for k in
            ("needs_nudge", "prompt", "reason", "model", "runner",
             "terminal_status") if verdict.get(k) is not None}
    if len(_VERDICT_CACHE) >= VERDICT_CACHE_MAX_ENTRIES:
        stale = [k for k, v in _VERDICT_CACHE.items()
                 if v.get("expires", 0) <= now]
        for k in stale:
            _VERDICT_CACHE.pop(k, None)
        while len(_VERDICT_CACHE) >= VERDICT_CACHE_MAX_ENTRIES:
            _VERDICT_CACHE.pop(next(iter(_VERDICT_CACHE)), None)
    entry = {"expires": expires, "verdict": dict(slim)}
    _VERDICT_CACHE[digest] = entry
    try:
        import agent_auto_state as state_mod
        with state_mod.locked_auto_state(notify_waybar=False) as st:
            cache = dict(st.get("verdict_cache") or {})
            cache = {k: v for k, v in cache.items()
                     if v.get("expires", 0) > now}
            while len(cache) >= VERDICT_CACHE_MAX_ENTRIES:
                cache.pop(next(iter(cache)), None)
            cache[digest] = entry
            st["verdict_cache"] = cache
    except Exception:
        pass


def _idle_progress_decision(pane_text: str, transcript_excerpt: str = "",
                            task_hint: str = "",
                            recapture=None,
                            allow_completed: bool = False,
                            explicit_trigger: bool = False,
                            force: bool = False,
                            terminal_status: Optional[str] = None,
                            harness: str = "",
                            surface: str = "") -> Dict[str, Any]:
    """Layered verdict for an idle agent: terminal-state fast path first
    (completed/running panes never reach the model; "running" is
    stillness-verified when a recapture is given), else the one-shot
    cheap classifier. Fail-closed throughout. allow_completed (explicit
    user triggers only) lets the verdict — not a static refusal —
    decide turn-complete panes; the running guard stays unless force
    (Alt+A x2) drafts a follow-up into the busy pane instead.

    terminal_status pins the fast-path status (WO-AUTO-015): when the
    caller already classified this exact text (Alt+A pipeline), the
    verdict reuses it instead of re-classifying — one text, one
    status, no cross-stage drift. None (daemon entries) classifies
    as before."""
    # Forced presses skip the stillness-verified status gate (nothing
    # downstream would refuse on it) and go straight to the model.
    if terminal_status is not None:
        status = terminal_status
    else:
        status = "" if force else _terminal_status(pane_text, recapture=recapture)
    if status == "completed" and not allow_completed and not force:
        return {"needs_nudge": False, "reason": "task completed",
                "terminal_status": status}
    if status == "running" and not force:
        return {"needs_nudge": False, "reason": "worker still active",
                "terminal_status": status}

    s1 = base._system_one_lib()
    if s1 is None:
        return {"needs_nudge": False, "reason": "progress classifier unavailable"}
    # Digest-keyed verdict cache (WO-AUTO-006): automatic sweeps reuse
    # one verdict per pane digest per TTL window instead of burning a
    # model call every cycle. Explicit triggers always go fresh.
    digest = ""
    if not explicit_trigger and not force:
        try:
            digest = _verdict_digest(pane_text, transcript_excerpt)
            hit = _verdict_cache_get(digest)
        except Exception:
            hit = None
        if hit:
            hit = dict(hit)
            hit["terminal_status"] = status
            hit["cached"] = True
            return hit
    try:
        res = s1.evaluate_idle_progress(
            pane_text, transcript_excerpt=transcript_excerpt,
            task_hint=task_hint,
            explicit_trigger=explicit_trigger, force=force,
            terminal_status=status or None,
            harness=harness, surface=surface)
        if isinstance(res, dict):
            res.setdefault("terminal_status", status)
            if digest and res.get("runner") == "python" \
                    and "model" in res:
                # Cache only model-backed verdicts (python-runner rows
                # without a model are deterministic fast paths).
                try:
                    _verdict_cache_put(digest, res)
                except Exception:
                    pass
        return res
    except Exception as e:
        return {"needs_nudge": False, "reason": f"verdict failed: {type(e).__name__}"[:120],
                "terminal_status": status}
