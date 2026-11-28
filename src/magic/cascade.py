"""Worker pane terminal-state classification (live-region cascade).

Fragment of magic.system_one: loaded into the system_one
namespace by the system_one.py loader. Do not import directly.
"""
from __future__ import annotations
import concurrent.futures
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional, Tuple, Union



# ----------------------------------------------------------------------
# Worker pane terminal-state classification (WO-SYSTEM-ONE-001)
# ----------------------------------------------------------------------
# Substrings proving the agent is actively executing. Matched
# case-insensitively against the live region (last few non-empty lines).
# STRONG markers only ever render mid-flight, so they always win — even
# when the harness keeps a bare input box on screen while thinking.
# WEAK markers may linger as stale rows above a bare prompt, so they are
# ignored when the last line is a bare input prompt.
STRONG_EXECUTION_MARKERS = (
    "esc to interrupt",
    "esc to cancel",
)
WEAK_EXECUTION_MARKERS = (
    "Thinking (",
    "ctrl+o",
    "Ran command",
    "Running command",
)
ACTIVE_EXECUTION_MARKERS = STRONG_EXECUTION_MARKERS + WEAK_EXECUTION_MARKERS

# Spinner / progress glyphs rendered while the agent streams or works.
SPINNER_GLYPHS = (
    "\u25c7",  # ◇
    "\u25c6",  # ◆
    "\u273b",  # ✻ (muse thinking indicator, often paired with "Thinking")
    "\u25d0", "\u25d1", "\u25d2", "\u25d3",  # ◐◑◒◓ quadrant spinners
    "\u280b", "\u2819", "\u2839", "\u2838", "\u283c", "\u2834", "\u2826", "\u2827", "\u2807", "\u280f",  # braille frames
)

# Genuine input-prompt glyphs. Only consulted on the last MEANINGFUL line
# (see chrome stripping below — live harnesses render a statusline UNDER
# the input box, so the raw last line is almost never the prompt).
PROMPT_TRAILING_GLYPHS = ("\u276f", "$", "#", ">")

# Pane line tiers: every non-empty line classifies to exactly one
# tier, deciding its fate across prompt detection, stillness, hashes,
# model context, and pixie workflows.
#   ignore  — structural noise (rules, selector headers, cancel hints):
#             skipped everywhere, surfaced nowhere.
#   status  — harness statuslines: skipped for prompt/context, but
#             identifies the harness.
#   runtime — live process rows (watcher timers/queues): skipped for
#             prompt detection, normalized (not dropped) for stillness
#             and hashes, never a busy signal.
#   usage   — quota banners, credit badges, halt sentences: skipped
#             for prompt/context, surfaced as quota signal (pixie
#             workflows, failover) instead of draft fodder.
#   content — everything else (the default): work to judge.
TIER_IGNORE = "ignore"
TIER_STATUS = "status"
TIER_RUNTIME = "runtime"
TIER_USAGE = "usage"
TIER_CONTENT = "content"
LINE_TIERS = (TIER_IGNORE, TIER_STATUS, TIER_RUNTIME, TIER_USAGE,
              TIER_CONTENT)

# Trailing chrome lines to skip when locating the input line. Observed
# live: muse renders `muse-spark-1.3 · max · ~/pixos · YOLO` under `❯`,
# agy renders `? for shortcuts …` under `>`, both framed by rules.
# Each pattern's tier is index-aligned in CHROME_LINE_TIERS; "chrome"
# (skip for prompt detection) is the union of every tier but content.
CHROME_LINE_PATTERNS = (
    re.compile(r"muse-spark"),
    re.compile(r"^\?\s*for shortcuts"),
    re.compile(r"^[-─━═―_]{8,}\s*$"),
    # Watcher/timer rows (`└ ◆ Watch … watching  9h 58m 17s`) render
    # under the composer and tick every second: chrome for last-line
    # purposes, or drafts hide behind the clock and stillness never
    # verifies on parked watcher panes.
    re.compile(r"watching\s+\d+h\s+\d+m\s+\d+s\s*$"),
    # Queued-watcher rows (`└ ◆ Watch … watching · 2 queued`) are the
    # same parked state without a session clock: the count ticks as
    # tasks queue/drain, so chrome too — never a busy signal.
    re.compile(r"watching\b.*\b\d+\s+queued\s*$", re.IGNORECASE),
    # Task-list selector header (`main · ↓ to select`) framing the
    # watcher rows: navigation chrome, never prompt content.
    re.compile(r"↓\s*to select\s*$"),
    # Quota banners (`⚠ Usage running low · week: 24% left · … /usage`)
    # render under the composer when quota drains: chrome, or idle
    # panes misread as no_prompt → running and every Alt+A press pays
    # the stillness sleep. Anchored to the line start (optional ⚠)
    # so user-typed text after a glyph (`❯ /usage`) never matches.
    re.compile(r"^\s*[⚠!]?\s*usage\s+(running\s+low|exhausted)\b",
               re.IGNORECASE),
)
# Literal anchors (lowercased) parallel to CHROME_LINE_PATTERNS. Each is
# a required substring of any line its regex can match ("?" for the
# shortcuts header, "-" plus the rule-char set handled below).
_CHROME_LINE_ANCHORS = (
    "muse-spark",
    "?",
    None,  # rule-of-8: dedicated length/charset pre-check, no literal
    "watching",
    "watching",
    "to select",
    "usage",
)
_RULE_CHARS = frozenset("-─━═―_")

#: Tier per CHROME_LINE_PATTERNS index: muse-spark status, shortcuts
#: status, divider rule, watcher timer, queued watcher, selector
#: header, quota banner. Index-aligned with _CHROME_LINE_ANCHORS.
CHROME_LINE_TIERS = (
    TIER_STATUS,
    TIER_STATUS,
    TIER_IGNORE,
    TIER_RUNTIME,
    TIER_RUNTIME,
    TIER_IGNORE,
    TIER_USAGE,
)

# Lines of the live region inspected for active execution markers.
_LIVE_REGION_LINES = 8

# Completion-summary lines that reuse spinner glyphs / execution words for
# finished work. Observed live: muse renders `◆ Worked for 33m 50s · …`
# after each turn and `◆ Ran command · … ✓ · 0.4s` for finished tools.
# Completion evidence dominates, so these lines never count as active
# execution (otherwise every completed turn false-busy-pins as running).
_COMPLETED_LINE_RES = (
    re.compile(r"worked\s+for\s+\d", re.IGNORECASE),
    re.compile(r"\u2713"),  # ✓ check-marked tool rows are done
)
# Literal anchors (lowercased) that must appear before each completed-line
# regex runs. Parallel to _COMPLETED_LINE_RES; cheap `in` pre-filter so
# plain scrollback lines never pay for a Pattern.search.
_COMPLETED_LINE_ANCHORS = ("worked", "\u2713")

# Dual-use bullet glyphs: ◆/◇ prefix both live status rows AND stale
# summary bullets (◆ Worked for, ◆ Recap:, ◆ Next:). They count as active
# spinners ONLY when their line also carries live-execution evidence;
# a bare bullet on a static pane is finished text. Pure animation
# frames (braille, quadrants, ✻) always count — they are never bullets.
DUAL_USE_BULLET_GLYPHS = ("\u25c7", "\u25c6")  # ◇ ◆
_LIVE_EVIDENCE_RES = (
    re.compile(r"\(\d+\s*s\b"),  # second timer: (3s, (4m 44s
    re.compile(r"…|\.\.\."),  # in-progress ellipsis
    re.compile(r"esc to (interrupt|cancel)", re.IGNORECASE),
    re.compile(r"thinking\s*\(", re.IGNORECASE),
    re.compile(r"\brunning\s", re.IGNORECASE),  # present tense only
    re.compile(r"ctrl\+o", re.IGNORECASE),
)
# Literal anchors (lowercased) parallel to _LIVE_EVIDENCE_RES. Each is a
# required substring of any window its regex can match: "(" for the
# timer, "…" for the ellipsis (the "..." alternative also needs no
# anchor — checked explicitly below), "esc to ", "thinking", "running",
# "ctrl".
_LIVE_EVIDENCE_ANCHORS = ("(", "…", "esc to ", "thinking", "running", "ctrl")

# Completion-stage patterns, compiled once (previously recompiled via
# re.search on every evaluate call) and guarded by literal pre-filters.
_WORKED_FOR_RE = re.compile(r"Worked for \d+")
_TESTS_PASSED_RE = re.compile(r"(\d+ tests? passed|ALL \d+ TESTS PASSED)", re.IGNORECASE)
_GOAL_100_RE = re.compile(r"Goal\s*\([^)]*\)\s*100\s*%", re.IGNORECASE)
# Failure-stage patterns with literal anchors: each anchor is a required
# substring of any pane_text its pattern can match.
_FAILURE_RES = (
    (re.compile(r"Traceback \(most recent call last\):"), "Traceback (most recent call last):"),
    (re.compile(r"FAILED \(failures=\d+"), "FAILED (failures="),
    (re.compile(r"error: failed to"), "error: failed to"),
    (re.compile(r"npm ERR!"), "npm ERR!"),
    (re.compile(r"Command '['\"].*?['\"] returned non-zero exit status"),
     "returned non-zero exit status"),
)


def detect_active_execution(
    pane_text: str,
    live_lines: int = _LIVE_REGION_LINES,
    strong_only: bool = False,
) -> Optional[str]:
    """Return a human-readable reason when the pane's live region shows
    active agent execution, else None.

    NOTE: A persistent harness statusline such as
    "muse-spark-1.3 · max · ~/pixos · YOLO" is NOT an idle indicator and
    must never be treated as one — it renders at all times, including
    while the model is thinking.
    """
    if not pane_text:
        return None
    lines = [line.strip() for line in pane_text.splitlines() if line.strip()]
    region = lines[-live_lines:]
    # Fast path: no line carries a completed-summary anchor, so no line
    # can match — skip the per-line regex loop entirely.
    if not any("worked" in l.lower() or "\u2713" in l for l in region):
        live = region
    else:
        live = [line for line in region if not _completed_line_hit(line)]
    live_text = "\n".join(live)
    if not live_text:
        return None
    lowered = live_text.lower()
    markers = STRONG_EXECUTION_MARKERS if strong_only else ACTIVE_EXECUTION_MARKERS
    for marker in markers:
        if marker.lower() in lowered:
            return f"active execution marker: {marker.strip()}"
    for idx, line in enumerate(live):
        for glyph in SPINNER_GLYPHS:
            if glyph not in line:
                continue
            if glyph in DUAL_USE_BULLET_GLYPHS:
                # Bullet or live row? Evidence may wrap onto the next
                # captured line, so judge the two-line window.
                window = line + "\n" + (live[idx + 1] if idx + 1 < len(live) else "")
                if not _live_evidence_hit(window):
                    continue
            return f"active spinner: {glyph}"
    return None


def _completed_line_hit(line: str) -> bool:
    """Completed-summary line test with literal pre-filters (regex only on anchor hit)."""
    lowered = line.lower()
    for anchor, pat in zip(_COMPLETED_LINE_ANCHORS, _COMPLETED_LINE_RES):
        if anchor in lowered and pat.search(line):
            return True
    return False


def _live_evidence_hit(window: str) -> bool:
    """Live-evidence test with literal pre-filters (regex only on anchor hit)."""
    lowered = window.lower()
    for idx, (anchor, rx) in enumerate(zip(_LIVE_EVIDENCE_ANCHORS, _LIVE_EVIDENCE_RES)):
        if idx == 1:
            # Ellipsis alternative: "…" anchor or literal "...".
            if "…" not in window and "..." not in window:
                continue
        elif anchor not in lowered:
            continue
        if rx.search(window):
            return True
    return False


def _chrome_line_hit(line: str, harness: str = "") -> bool:
    """Chrome-line test with literal pre-filters (regex only on anchor hit)."""
    return classify_line_tier(line, harness=harness) != TIER_CONTENT


def _global_line_tier(line: str) -> str:
    """Tier from the global pattern table (TIER_CONTENT default)."""
    lowered = line.lower()
    for idx, (anchor, pat) in enumerate(
            zip(_CHROME_LINE_ANCHORS, CHROME_LINE_PATTERNS)):
        if idx == 2:
            # Rule-of-8 line: needs 8+ chars from the rule charset.
            if len(line) < 8 or any(c not in _RULE_CHARS and not c.isspace() for c in line):
                continue
        elif anchor not in lowered:
            continue
        if pat.search(line):
            return CHROME_LINE_TIERS[idx]
    return TIER_CONTENT


#: Per-harness tier override cache: harness -> compiled [(regex, tier)].
#: Populated from harness manifests (`line_tiers` section); entries
#: are checked before the global table so a harness can re-tier or
#: extend any pattern. Compiled lazily, never raises.
_HARNESS_TIER_CACHE: Dict[str, List[Tuple[Any, str]]] = {}


def _harness_tier_overrides(harness: str) -> List[Tuple[Any, str]]:
    """Compiled [(regex, tier)] overrides for a harness ([] when none)."""
    key = (harness or "").strip().lower()
    if not key:
        return []
    if key in _HARNESS_TIER_CACHE:
        return _HARNESS_TIER_CACHE[key]
    compiled: List[Tuple[Any, str]] = []
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from agent.harnesses.registry import get_harness
        harness_obj = get_harness(key)
        tiers = getattr(harness_obj, "line_tiers", None) if harness_obj else None
        if isinstance(tiers, dict):
            for tier, patterns in tiers.items():
                if tier not in LINE_TIERS or tier == TIER_CONTENT:
                    continue
                if isinstance(patterns, str):
                    patterns = [patterns]
                for raw in patterns or []:
                    try:
                        compiled.append(
                            (re.compile(str(raw), re.IGNORECASE), tier))
                    except re.error:
                        continue
    except Exception:
        pass
    _HARNESS_TIER_CACHE[key] = compiled
    return compiled


def classify_line_tier(line: str, harness: str = "") -> str:
    """Tier for one pane line (TIER_CONTENT default, never raises).

    Per-harness manifest overrides (`line_tiers`) win over the global
    table, so a harness can re-tier or extend any pattern without
    touching shared code. First match wins in each table.
    """
    try:
        text = line or ""
        if not text.strip():
            return TIER_CONTENT
        for pat, tier in _harness_tier_overrides(harness):
            try:
                if pat.search(text):
                    return tier
            except Exception:
                continue
        return _global_line_tier(text)
    except Exception:
        return TIER_CONTENT


def pane_usage_signal(pane_text: str, harness: str = "",
                      tail_lines: int = 20) -> Dict[str, Any]:
    """Quota signal for pixie workflows (never raises).

    Returns {"present", "lines", "hit_wall"}: `present` when any tail
    line tiers as usage, `lines` the matched rows (capped at 5, for
    context — never draft fodder), `hit_wall` the strict halt
    detector. Pixie `classify` steps surface this block so workflows
    route (pause, failover, notify) instead of paraphrasing.
    """
    try:
        tail = (pane_text or "").splitlines()[-tail_lines:]
        matched = [ln.strip() for ln in tail
                   if ln.strip()
                   and classify_line_tier(ln.strip(), harness) == TIER_USAGE]
        return {"present": bool(matched),
                "lines": matched[-5:],
                "hit_wall": pane_hit_credit_wall(pane_text or "")}
    except Exception:
        return {"present": False, "lines": [],
                "hit_wall": False}


def stable_override_fingerprint(pane_text: str) -> str:
    """Pane hash that survives session-clock ticks (hex16).

    Watcher rows tick every second and blink their bullet; hashing
    them raw breaks the two-press progression override on every
    watcher pane (each press sees a new hash and re-arms forever).
    Timer stamps, queued counts, and watcher bullets normalize out —
    everything else (composer text included: a fresh draft MUST
    invalidate) hashes byte-exact. Pixie-only composer tails
    normalize to the bare glyph: animation frames from overlapping
    presses must not invalidate the hash a press armed. Mirrors
    agent_auto_verdict._stillness_region; keep in sync.
    """
    lines = []
    for line in (pane_text or "").splitlines():
        if "watching" in line and (
                re.search(r"\d+h\s+\d+m\s+\d+s", line)
                or re.search(r"\d+\s+queued\s*$", line, re.IGNORECASE)):
            line = re.sub(r"\d+h\s+\d+m\s+\d+s", "Hh MMm SSs", line)
            line = re.sub(r"\d+(?=\s+queued)", "N", line,
                           flags=re.IGNORECASE)
            line = re.sub(r"^(\W*)[◇◆]", r"\1•", line)
        elif _pixie_mod is not None:
            line = _pixie_mod.bare_glyph_line(line)
        else:  # pragma: no cover - common always ships with magic
            for _g in PROMPT_TRAILING_GLYPHS:
                _idx = line.find(_g)
                if _idx >= 0:
                    _tail = line[_idx + len(_g):].strip()
                    if _tail and _PIXIE_STATUSLINE_RE.match(_tail):
                        line = line[:_idx + len(_g)]
                    break
        lines.append(line)
    return hashlib.sha256(
        "\n".join(lines).encode("utf-8", "replace")).hexdigest()[:16]


def last_meaningful_line(pane_text: str, harness: str = "") -> str:
    """Last non-empty line that is not harness chrome.

    Skips trailing statuslines (`muse-spark … YOLO`, `? for shortcuts …`)
    and divider rules so prompt detection sees the input line itself.
    Returns "" when nothing meaningful remains.
    """
    lines = [line.strip() for line in (pane_text or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if _chrome_line_hit(line, harness=harness):
            continue
        lowered = line.lower()
        if "ai: out of credits" in lowered or "{ai: out of credits}" in lowered:
            continue
        if "esc to cancel" in lowered or "esc to interrupt" in lowered or "ctrl+c to cancel" in lowered:
            continue
        return line
    return ""


def model_context_tail(pane_text: str, n: int = 30, harness: str = "") -> str:
    """Last n non-empty lines with harness chrome stripped, for LLM context.

    Verdict/draft prompts judge work, not badges: footer statuslines
    (`? for shortcuts … AI: Out of credits`, `muse-spark … YOLO`),
    quota banners, divider rules, and watcher rows never reach the
    model. (Live failure: the agy footer rode inside the verdict's
    Live Pane Tail and the Qwen call paraphrased "AI: Out of credits"
    into a bogus "switch to a local model" draft that Alt+A typed
    back into the TUI.) Content lines pass through byte-exact, ANSI/spinner
    sanitized, and repetition-collapsed.
    """
    try:
        from magic.preparser import sanitize_terminal_tail
        sanitized = sanitize_terminal_tail(
            pane_text or "",
            max_lines=n,
            harness=harness,
            chrome_checker=_chrome_line_hit,
        )
        raw_b = len((pane_text or "").encode("utf-8", errors="ignore"))
        san_b = len(sanitized.encode("utf-8", errors="ignore"))
        if raw_b > san_b:
            try:
                from pixos.shield_telemetry import ShieldTelemetryDB
                db = ShieldTelemetryDB()
                db.record_compact_event(
                    raw_bytes=raw_b,
                    compacted_bytes=san_b,
                    tool="preparser:tail",
                    format="terminal",
                )
            except Exception:
                pass
        return sanitized
    except Exception:
        lines = [line.strip() for line in (pane_text or "").splitlines() if line.strip()]
        kept = []
        for line in lines:
            if _chrome_line_hit(line, harness=harness):
                continue
            lowered = line.lower()
            if "ai: out of credits" in lowered or "{ai: out of credits}" in lowered:
                continue
            if "esc to cancel" in lowered or "esc to interrupt" in lowered or "ctrl+c to cancel" in lowered:
                continue
            kept.append(line)
        return "\n".join(kept[-n:])


#: Genuine halt errors: the agent hit a credit/quota wall and stopped.
#: Strict by design — footer badges (`AI: Out of credits` renders while
#: five-hour quota remains) must never match. Mirrors the restore
#: integrity hallmarks (restore/integrity.py) without the import.
_TRUE_CREDIT_WALL_RES = (
    re.compile(
        r"(?:your\s+ai\s+credits\s+balance\s+is\s+too\s+low\s+to\s+continue"
        r"|credits\s+balance\s+is\s+too\s+low\s+to\s+continue)",
        re.IGNORECASE),
    re.compile(
        r"(?:error\s+code\s*[:=]\s*(?:429|resource_exhausted|insufficient_quota)"
        r"|status:\s*resource_exhausted)",
        re.IGNORECASE),
)
#: Anchor tuples parallel to _TRUE_CREDIT_WALL_RES: at least one
#: anchor must appear before its regex runs (every matchable window
#: carries one — `error code` heads the 429/quota shapes, and the
#: status shape carries `resource_exhausted` literally).
_TRUE_CREDIT_WALL_ANCHORS = (
    ("too low to continue",),
    ("error code", "error_code", "resource_exhausted",
     "insufficient_quota"),
)


def pane_hit_credit_wall(pane_text: str) -> bool:
    """True when the live tail shows a genuine credit/quota halt.

    A verdict hold, not a draft prompt: the agent is walled, so no
    model call can further it — and handing the error text to the
    verdict model invites a paraphrase ("switch models or pause")
    typed back into a dead pane. Footer badges never match (they
    lack the halt sentence); the check is tail-scoped so a stale
    wall scrolled far above can't mask fresh recovery.
    """
    tail = "\n".join(
        (pane_text or "").splitlines()[-20:])
    lowered = tail.lower()
    for anchors, pat in zip(_TRUE_CREDIT_WALL_ANCHORS,
                            _TRUE_CREDIT_WALL_RES):
        if any(a in lowered for a in anchors) and pat.search(tail):
            return True
    return False


# Pixie rules live in common.pixie (single owner shared with the
# agent trigger/nudge/verdict); this fragment keeps thin aliases so
# existing patch-points and tracebacks stay exactly as before.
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
    _PIXIE_STATUSLINE_RE = _pixie_mod.ONLY_RE
else:  # pragma: no cover - common always ships with magic
    _PIXIE_STATUSLINE_RE = re.compile(r"(?:\[pixie:[^\]]+\]\s*)+$")


def _pixie_only_tail(text_after_glyph: str) -> bool:
    """True when the composer holds only Pixie statusline frame(s).

    `❯ [pixie:drafting…]` is the parked prompt beneath transient
    machine feedback, not a draft — safe to steer. Stacked frames
    from a press that overlapped its sibling read the same way so
    the next press heals instead of wedging on buffered_hold. Any
    co-typed operator text fails the match and stays buffered.
    """
    if _pixie_mod is not None:
        return _pixie_mod.is_pixie_only(text_after_glyph)
    return bool(_PIXIE_STATUSLINE_RE.match((text_after_glyph or "").strip()))


def pane_last_line_state(pane_text: str) -> str:
    """Classify the pane's last meaningful (chrome-stripped) line.

    Returns "prompt_empty" (bare input prompt, safe to steer),
    "prompt_buffered" (prompt glyph followed by unsubmitted input — must
    not be disturbed), or "no_prompt".

    NOTE: composer ghost-hint text (`❯ /tip …`) is indistinguishable
    from real unsubmitted input, so it conservatively counts as
    buffered — a mashed draft is worse than a missed nudge.
    A lone Pixie statusline (`❯ [pixie:drafting…]`) is the one
    exception: machine-owned transient feedback is transparent, but
    any co-typed operator text keeps the line buffered.
    """
    last = last_meaningful_line(pane_text)
    if not last:
        return "no_prompt"
    if last.endswith(PROMPT_TRAILING_GLYPHS):
        return "prompt_empty"
    for glyph in PROMPT_TRAILING_GLYPHS:
        # NOTE: lines are pre-stripped, so a composer glyph leads at
        # index 0 (❯ /tip …) — idx > 0 would blind the check to every
        # real unsubmitted draft.
        idx = last.find(glyph)
        if idx < 0:
            continue
        tail = last[idx + len(glyph):].strip()
        if not tail:
            continue
        if _pixie_only_tail(tail):
            return "prompt_empty"
        return "prompt_buffered"
    return "no_prompt"


def evaluate_worker_completion(
    context: Dict[str, Any],
    model: Optional[str] = None,
    timeout_sec: float = 6.0,
    prefer_typescript: bool = False
) -> Dict[str, Any]:
    """
    Autonomic nervous system completion & continuation classifier for agent workers.
    Evaluates whether an idle agent worker has successfully fulfilled the assigned task
    or requires continuation prompting.
    """
    pane_text = (context.get("pane_text") or "").strip()
    task_prompt = (context.get("task_prompt") or "").strip()
    session_name = context.get("session_name", "")
    harness = (context.get("harness") or "unknown").lower()

    if not pane_text:
        return {
            "status": "idle",
            "confidence": 0.5,
            "summary": "No terminal text captured",
            "continuation_prompt": None,
            "action": "wait"
        }

    lines = [line.strip() for line in pane_text.splitlines() if line.strip()]
    last_20 = lines[-20:]
    tail_text = "\n".join(last_20)

    # 0. Terminal state: a dead pane can never be "actively executing".
    pane_dead = "Pane is dead" in tail_text
    last_line_state = pane_last_line_state(pane_text)

    # 1. Active execution guard: a thinking/streaming/working agent must
    # never be nudged, even when stale failure text sits in scrollback.
    # Weak markers are ignored under a bare prompt so a stale "Thinking"
    # row can never pin a genuinely idle worker as running.
    if not pane_dead:
        active_reason = detect_active_execution(
            pane_text, strong_only=(last_line_state == "prompt_empty")
        )
        if active_reason:
            return {
                "status": "running",
                "confidence": 0.90,
                "summary": f"Worker still active ({active_reason})",
                "continuation_prompt": None,
                "action": "wait"
            }

    # 1b. Buffered input: a prompt glyph followed by unsubmitted text
    # means the agent (or operator) is mid-composition — never disturb.
    if not pane_dead and last_line_state == "prompt_buffered":
        return {
            "status": "running",
            "confidence": 0.85,
            "summary": "Worker has unsubmitted input buffered at the prompt",
            "continuation_prompt": None,
            "action": "wait"
        }

    # 2. Error / Failure detection (only reached when the pane is NOT
    # actively executing, so a mid-fix agent is left alone).
    # Live-region only: a stale traceback 60 lines up in scrollback
    # is history (the agent may already be re-running the suite),
    # not a cry for help. The task-486 burn drafted "investigate
    # the failed test" prompts off hour-old FAIL rows while the
    # agent worked. tail_text (last 20) is the recency bound.
    for pat, anchor in _FAILURE_RES:
        if anchor in tail_text and pat.search(tail_text):
            return {
                "status": "incomplete",
                "confidence": 0.92,
                "summary": "Worker encountered unhandled test/build failures",
                "continuation_prompt": "Please investigate and fix the encountered failure, then rerun verification tests.",
                "action": "continue"
            }

    # 3. Completion markers: explicit task language only. The
    # harness prints "◆ Worked for …" after EVERY turn — including
    # mid-task turns awaiting the next instruction — so a bare
    # Worked-for line is turn timing, not task completion, and must
    # never complete on its own (it false-positived live working
    # sessions and settled a bogus [pixie:done] frame). Completion
    # needs a Recap/done marker, a tests-passed line,
    # verified-clean phrasing, or a clean exit, with "Two things to
    # know" (first-run orientation) as a legacy alias.
    has_completion_marker = False
    completion_summary = "Task completed"

    if "Recap" in tail_text or "◆ Recap" in pane_text:
        has_completion_marker = True
        for l in tail_text.splitlines():
            if "Recap" in l:
                completion_summary = l.strip()
                break
    if "Two things to know" in pane_text:
        has_completion_marker = True

    test_passed_match = None
    if "pass" in pane_text.lower():
        test_passed_match = _TESTS_PASSED_RE.search(pane_text)
    if test_passed_match:
        has_completion_marker = True
        completion_summary += f" ({test_passed_match.group(0)})"

    if any(phrase in pane_text for phrase in ("verified clean", "tests pass cleanly", "passed cleanly", "Done with task")):
        has_completion_marker = True

    if "Pane is dead" in tail_text:
        if "status 0" in tail_text:
            has_completion_marker = True
            completion_summary = "Worker process exited cleanly (exit 0)"

    # Harness goal trackers render a live status line (e.g. "Goal (1h
    # 56m) 100%") that persists at completion instead of returning to a
    # bare prompt. A 100% goal in the live tail is terminal on its own;
    # anything below 100% is still working. Tail-scoped so a stale
    # banner scrolled far above can't mask fresh activity (active
    # markers already returned above regardless).
    goal_complete = "goal" in tail_text.lower() and bool(
        _GOAL_100_RE.search(tail_text))

    # 4. Decision: only a bare prompt glyph on the last non-empty line
    # (with no active execution above) counts as genuinely idle. The
    # harness statusline ("... YOLO") renders at all times and is NOT a
    # prompt signal.
    is_at_prompt = last_line_state == "prompt_empty" or pane_dead

    if has_completion_marker and is_at_prompt:
        return {
            "status": "completed",
            "confidence": 0.95,
            "summary": completion_summary,
            "continuation_prompt": None,
            "action": "notify_and_review"
        }

    if goal_complete:
        return {
            "status": "completed",
            "confidence": 0.90,
            "summary": "Goal tracker reached 100%",
            "continuation_prompt": None,
            "action": "notify_and_review"
        }

    if is_at_prompt:
        return {
            "status": "incomplete",
            "confidence": 0.80,
            "summary": "Agent returned to idle prompt without explicit test/milestone completion markers",
            "continuation_prompt": "Please continue and ensure all roadmap phases and verification tests are completed.",
            "action": "continue"
        }

    return {
        "status": "running",
        "confidence": 0.70,
        "summary": "Worker still active",
        "continuation_prompt": None,
        "action": "wait"
    }



