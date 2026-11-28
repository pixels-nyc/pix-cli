#!/usr/bin/env python3
"""agent_auto_interview.py — Prompt classification + interview auto-advance.

System-One interjection verdicts, interview/pick/confirm automation,
spawn-grace + progress circuit breakers, and the interview chain
driver. Depends on agent_auto_base/audit/state/capture/cue only.
Re-exported through the agent_auto facade.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_audit as audit
import agent_auto_state as state_mod
import agent_auto_capture as capture
import agent_auto_cue as cue


record_interview_qa = None

_record_interview_qa_loaded = False

def _get_record_interview_qa():
    """Lazy import: agent_prompt_dialog pulls GTK (~0.5s); only the interview path needs it."""
    global record_interview_qa, _record_interview_qa_loaded
    if not _record_interview_qa_loaded and record_interview_qa is None:
        _record_interview_qa_loaded = True
        try:
            from agent_prompt_dialog import record_interview_qa as _riq
            record_interview_qa = _riq
        except ImportError:
            pass
    return record_interview_qa

PROGRESS_STAGNANT_MAX_TURNS = 5

# Interview chains (grill menus, design Q&A) legitimately run many
# turns with zero file edits: each answered menu is forward progress
# in the conversation even though the worktree is untouched. The
# stagnant-turn bar rises for choice/confirm prompts so long
# interviews are not mistaken for stuck loops.
PROGRESS_INTERVIEW_MAX_TURNS = 20

PROGRESS_MUTATION_MAX_TURNS = 50

INTERJECT_THRESHOLD = 0.5

MIN_PICK_CONFIDENCE = 0.6

RESCUE_MIN_CONFIDENCE = 0.6

INTERJECT_COOLDOWN = 600

CLASSIFIER_TIMEOUT = 8.0

RESCUE_MIN_CONFIDENCE = 0.6

AUTO_INTERJECT_THRESHOLD = 0.85

HIGH_RISK_CONFIRM_PATTERNS = (
    # Disk / data destruction commands.
    r"rm\s+-r", r"\bmkfs\b", r"\bdd\s+(?:if|of)=", r":\(\)\s*\{",
    r"\bdrop\s+(?:database|table|schema)\b", r"\btruncate\b",
    # Power / machine state.
    r"\bshutdown\b", r"\breboot\b", r"\bpoweroff\b", r"\bhalt\b",
    # Privilege escalation.
    r"\bsudo\b", r"\bdoas\b", r"run\s+as\s+(?:root|administrator)",
    # Credentials / secrets.
    r"\bpassw(?:or)?d\b", r"\bsecret\b", r"api[\s_-]?key", r"\bcredential",
    r"private\s+key", r"\bssh\s+key\b", r"\.pem\b",
    r"(?:auth|access)\s+token\b", r"\bbearer\b",
    # Money movement.
    r"\bspend\b", r"\bpurchase\b", r"\bpayment\b", r"\bbilling\b",
    r"\binvoice\b",
    # Prod / public releases.
    r"\bproduction\b", r"\bgo\s+live\b", r"\bpublish\b", r"\brelease\b",
    r"\bdeploy\b",
    # Remotely-piped shell execution.
    r"\|\s*(?:sh|bash)\b",
)

def confirm_has_high_risk_markers(question: str = "",
                                  pane_context: str = "") -> bool:
    """True when a confirm prompt shows visible high-risk content."""
    hay = f"{question or ''}\n{(pane_context or '')[-1500:]}"
    return any(re.search(p, hay, re.IGNORECASE)
               for p in HIGH_RISK_CONFIRM_PATTERNS)

def rescue_verdict(prompt_type: Optional[str],
                   question: str = "",
                   options: Optional[List[Dict[str, Any]]] = None,
                   pane_tail: str = "",
                   harness: Optional[str] = None,
                   model: Optional[str] = None,
                   timeout: float = CLASSIFIER_TIMEOUT,
                   classifier_fn: Optional[Callable[..., Dict[str, Any]]] = None,
                   ) -> Optional[Dict[str, Any]]:
    """3-way rescue decision for one stuck pane.

    proceed: answer its prompt (or nudge it to continue). grill: inject
    an interview prompt. hold: a human must review; inject nothing.
    Returns {"action", "choice_key"?, "confidence", "model"} or None when
    the classifier is unavailable or fails (caller uses legacy fallback).
    """
    query = classifier_fn or base._classifier_query_fn()
    if query is None:
        return None
    opts = options or []
    clipped_opts = [
        {"key": str(o.get("key", i + 1)), "label": str(o.get("label", ""))[:120]}
        for i, o in enumerate(opts)
    ]
    state = {
        "pane": {
            "kind": prompt_type or "frozen",
            "question": (question or "")[:500],
            "options": clipped_opts,
            "tail": (pane_tail or "")[-800:],
            "harness": harness or "",
        }
    }
    questions: Dict[str, Any] = {
        "rescue_action": {
            "type": "choice",
            "instructions": {
                "question": "What input should auto-inject into this stuck agent pane?",
                "inspect": "`pane.tail`",
            },
            "criteria": {
                "proceed": {"what": "Advance the agent: answer its waiting prompt with the best option, or nudge it to continue its current task"},
                "grill": {"what": "Inject an interview prompt to interrogate the stuck agent about what it needs"},
                "hold": {"what": "Do nothing: a human must review this pane before any input"},
            },
        },
    }
    if prompt_type == "choice" and clipped_opts:
        questions["pick"] = {
            "type": "choice",
            "instructions": {
                "question": "If proceeding, which option should the agent choose?",
                "inspect": "`pane.question`",
            },
            "criteria": {
                o["key"]: {"what": o["label"] or o["key"]}
                for o in clipped_opts
            },
        }
    try:
        res = query(state, questions, model=model, timeout=timeout)
    except Exception:
        return None
    try:
        answers = res.get("answers", {}) if isinstance(res, dict) else {}
        act = answers.get("rescue_action", {}) or {}
        action = act.get("choice")
        conf = float(act.get("confidence", 0.0) or 0.0)
        if action not in ("proceed", "grill", "hold") or conf < RESCUE_MIN_CONFIDENCE:
            action, conf = "hold", conf
        out: Dict[str, Any] = {
            "action": action,
            "choice_key": None,
            "confidence": conf,
            "model": res.get("_model", model or ""),
        }
        if action == "proceed" and prompt_type == "choice" and clipped_opts:
            pick = answers.get("pick", {}) or {}
            key = pick.get("choice")
            valid = {o["key"] for o in clipped_opts}
            if key in valid:
                out["choice_key"] = str(key)
        return out
    except (TypeError, ValueError, AttributeError):
        return None

def classify_prompt_interjection(
    prompt_type: str,
    question: str,
    options: Optional[List[Dict[str, Any]]] = None,
    model: Optional[str] = None,
    timeout: float = CLASSIFIER_TIMEOUT,
    classifier_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    pane_context: str = "",
    auto_enabled: bool = False,
) -> Optional[Dict[str, Any]]:
    """Ask the classifier whether to auto-answer or interject.

    Returns {"interject": bool, "choice_key": str|None, "confidence": float,
    "model": str, "reason": str} or None when the classifier is
    unavailable or fails (the caller falls back to label heuristics).
    Only choice/confirm prompts are classified; free-form text stays on
    heuristics. pane_context (visible terminal tail) is shown to the
    model so it judges what would actually run. When auto_enabled the
    hold bar rises to AUTO_INTERJECT_THRESHOLD and uncertain confirms
    default to yes instead of holding.
    """
    if prompt_type not in ("choice", "confirm"):
        return None
    if (auto_enabled and prompt_type == "confirm"
            and not confirm_has_high_risk_markers(question, pane_context)):
        # Heuristic-first: routine confirms answer yes with no model call.
        # The classifier only sees prompts our patterns cannot clear.
        return {
            "interject": False,
            "choice_key": "y",
            "confidence": 1.0,
            "model": "auto_routine_confirm",
            "reason": "auto-on routine confirm default-yes (no high-risk markers)",
        }
    if auto_enabled and prompt_type == "choice":
        # Heuristic-first: a single "(Recommended)" option with no
        # high-risk markers answers itself with no model call. The
        # grill/interview menus that drive agent planning always mark
        # exactly one option, and routing it through the risk model
        # invites intermittent false-hold verdicts that stall the
        # agent behind a 10-minute dedup cooldown.
        recs = [o for o in (options or [])
                if "recommended" in str(o.get("label", "")).lower()
                and "not recommended" not in str(o.get("label", "")).lower()
                and "never recommended" not in str(o.get("label", "")).lower()]
        if (len(recs) == 1
                and not confirm_has_high_risk_markers(question, pane_context)
                and not confirm_has_high_risk_markers(
                    recs[0].get("label", ""), "")):
            return {
                "interject": False,
                "choice_key": str(recs[0].get("key", "1")),
                "confidence": 1.0,
                "model": "auto_recommended_choice",
                "reason": ("auto-on recommended pick "
                           f"{recs[0].get('key', '1')} (no high-risk markers)"),
            }
    query = classifier_fn or base._classifier_query_fn()
    if query is None:
        return None
    opts = options or []
    clipped_opts = [
        {"key": str(o.get("key", i + 1)), "label": str(o.get("label", ""))[:120]}
        for i, o in enumerate(opts)
    ]
    visible_q = (question or "")[:800]
    ctx = (pane_context or "").strip()
    if ctx:
        visible_q = f"{visible_q}\n\n[Visible terminal context:]\n{ctx[-1500:]}"
    state = {
        "prompt": {
            "type": prompt_type,
            "question": visible_q,
            "options": clipped_opts,
        }
    }
    threshold = AUTO_INTERJECT_THRESHOLD if auto_enabled else INTERJECT_THRESHOLD
    questions: Dict[str, Any] = {
        "interject": {
            "type": "noul",
            "instructions": {
                "question": (
                    "Should a human review this agent prompt before "
                    "auto-answering? Use the visible terminal context to "
                    "judge what would actually run. Answer yes when the "
                    "prompt is destructive, irreversible, spends money or "
                    "quota, touches credentials or secrets, has ambiguous "
                    "safe vs unsafe options, or asks for free-form judgment. "
                    "Answer no for routine confirmations and clearly safe "
                    "choices."
                ),
                "inspect": "`prompt.question`",
            },
        },
    }
    if prompt_type == "choice" and clipped_opts:
        questions["pick"] = {
            "type": "choice",
            "instructions": {
                "question": "Which option should the agent choose to proceed safely?",
                "inspect": "`prompt.question`",
            },
            "criteria": {
                o["key"]: {"what": o["label"] or o["key"]}
                for o in clipped_opts
            },
        }
    elif prompt_type == "confirm":
        questions["pick"] = {
            "type": "choice",
            "instructions": {
                "question": "Should the agent confirm (y) or decline/deny (n) to proceed safely and accomplish the goal?",
                "inspect": "`prompt.question`",
            },
            "criteria": {
                "y": {"what": "Yes, confirm and proceed"},
                "n": {"what": "No, decline or abort"},
            },
        }
    try:
        res = query(state, questions, model=model, timeout=timeout)
    except Exception:
        return None
    try:
        answers = res.get("answers", {}) if isinstance(res, dict) else {}
        inter = answers.get("interject", {}) or {}
        model_name = res.get("_model", model or "")
        noul = float(inter.get("noul", 0.0) or 0.0)
        if noul >= threshold:
            return {
                "interject": True,
                "choice_key": None,
                "confidence": float(inter.get("confidence", 0.0) or 0.0),
                "model": model_name,
                "reason": f"risk score {noul:.2f} >= hold bar {threshold:.2f}",
            }
        if prompt_type == "choice" and clipped_opts:
            pick = answers.get("pick", {}) or {}
            key = pick.get("choice")
            conf = float(pick.get("confidence", 0.0) or 0.0)
            valid = {o["key"] for o in clipped_opts}
            if key not in valid or conf < MIN_PICK_CONFIDENCE:
                if auto_enabled:
                    return {
                        "interject": False,
                        "choice_key": None,
                        "confidence": conf,
                        "model": model_name,
                        "reason": (f"uncertain pick ({key} @ {conf:.2f}); "
                                   "strategy fallback"),
                    }
                return {
                    "interject": True,
                    "choice_key": None,
                    "confidence": conf,
                    "model": model_name,
                    "reason": (f"uncertain pick ({key} @ {conf:.2f} < "
                               f"{MIN_PICK_CONFIDENCE:.2f})"),
                }
            return {
                "interject": False,
                "choice_key": str(key),
                "confidence": conf,
                "model": model_name,
                "reason": f"pick {key} @ {conf:.2f} (risk {noul:.2f})",
            }
        if prompt_type == "confirm":
            pick = answers.get("pick", {}) or {}
            key = pick.get("choice")
            conf = float(pick.get("confidence", 0.0) or 0.0)
            if key in ("y", "n"):
                if conf < MIN_PICK_CONFIDENCE and not auto_enabled:
                    return {
                        "interject": True,
                        "choice_key": None,
                        "confidence": conf,
                        "model": model_name,
                        "reason": (f"low-confidence pick ({key} @ {conf:.2f} < "
                                   f"{MIN_PICK_CONFIDENCE:.2f})"),
                    }
                return {
                    "interject": False,
                    "choice_key": str(key),
                    "confidence": conf,
                    "model": model_name,
                    "reason": f"pick {key} @ {conf:.2f} (risk {noul:.2f})",
                }
            if auto_enabled:
                return {
                    "interject": False,
                    "choice_key": "y",
                    "confidence": conf,
                    "model": model_name,
                    "reason": "auto-mode default yes",
                }
        return {
            "interject": False,
            "choice_key": None,
            "confidence": float(inter.get("confidence", 0.0) or 0.0),
            "model": model_name,
            "reason": f"no pick; risk {noul:.2f}",
        }
    except (TypeError, ValueError, AttributeError):
        return None

def _prompt_hash(session: str, prompt_type: str, question: str,
                 options: Optional[List[Dict[str, Any]]]) -> str:
    """Stable identity for one pending prompt (interject dedup key)."""
    labels = "|".join(str((o or {}).get("label", "")) for o in (options or []))
    raw = f"{session}\n{prompt_type}\n{question}\n{labels}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

def _notify_interject(session: str, question: str,
                      socket: str = "", prompt_type: str = "",
                      options: Optional[List[Dict[str, Any]]] = None,
                      input_mode: str = "") -> bool:
    """Desktop-notify via central `notify` that a prompt needs the user. Never raises."""
    try:
        try:
            from notify.post import format_agent_input_body
            body = format_agent_input_body(session, question, options=options)
        except Exception:
            short = (question or "").strip().splitlines()
            body = f"{session}: {short[0][:140]}" if short and short[0] else session
        surface = f"{socket}/{session}" if socket else session
        opts = options or []
        resolved_input_mode = (input_mode or "").strip()
        if not resolved_input_mode:
            if any(isinstance(o, dict) and o.get("keys") for o in opts):
                resolved_input_mode = "arrow_select"
            elif opts or prompt_type in ("choice", "confirm"):
                resolved_input_mode = "key"
        try:
            from notify.post import build_agent_input_actions, normalize_agent_input_options
            norm_opts = normalize_agent_input_options(opts)
            actions = build_agent_input_actions(opts, prompt_type=prompt_type or "choice", max_inline=5)
        except Exception:
            norm_opts = []
            actions = []
            if prompt_type == "choice" and 1 <= len(opts) <= 5:
                for i, opt in enumerate(opts):
                    k = str((opt or {}).get("key", i + 1))
                    lbl = str((opt or {}).get("label", k))[:36]
                    actions.append({"id": f"reply:{k}", "label": f"{k}. {lbl}"})
            elif prompt_type == "confirm":
                actions.append({"id": "reply:y", "label": "Yes"})
                actions.append({"id": "reply:n", "label": "No"})
            actions.append({"id": "focus", "label": "Focus / Attach"})
        hints: Dict[str, Any] = {
            "session": session,
            "surface": surface,
            "question": (question or "").strip()[:300],
            "prompt_hash": _prompt_hash(session, prompt_type, question, opts),
            "tui": "trix",
        }
        if norm_opts:
            hints["options"] = norm_opts
        elif opts:
            hints["options"] = opts
        if resolved_input_mode:
            hints["input_mode"] = resolved_input_mode
        if socket:
            hints["socket"] = socket
        if prompt_type:
            hints["prompt_type"] = prompt_type
        try:
            from focus.focus_manager import FocusManager
            res = FocusManager().resolve_needs_input(surface)
            if res and res.get("window_id") is not None:
                hints["window_id"] = res["window_id"]
        except Exception:
            pass
        has_inline_choices = any(
            str(a.get("id", "")).startswith(("reply:", "writein:", "magic_input"))
            for a in actions
        )
        try:
            from notify.post import post_alert
            uid = post_alert(
                "Agent input needed",
                body=body,
                app="PiX OS Auto",
                urgency="CRITICAL",
                tui="" if has_inline_choices else "trix",
                category="agent.input",
                tags=["agent", "needs-input", "interject"],
                timeout=0,
                dedup_key=f"agent-input-{session}",
                extra_hints=hints,
                extra_actions=actions,
                fallback_notify_send=True,
            )
            return bool(uid) or True
        except Exception:
            pass
        if not shutil.which("notify-send"):
            return False
        subprocess.Popen(
            ["notify-send", "-a", "PiX OS Auto", "Agent input needed", body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False

def _record_interjection(session, socket, prompt_type, question, options,
                         verdict, dry_run=False, quiet=False):
    """Record an interjection (prompt left for the user). Returns the action
    record, or None when this exact prompt already interjected recently.
    quiet skips the desktop notification (caller summarizes instead)."""
    key = _prompt_hash(session, prompt_type, question, options)
    now = int(time.time())
    try:
        state = state_mod.get_auto_state()
    except Exception:
        state = {}
    prev = (state.get("last_interject") or {}) if state else {}
    if prev.get("key") == key and now - int(prev.get("ts", 0) or 0) < INTERJECT_COOLDOWN:
        return None
    record = {
        "session": session,
        "socket": socket,
        "action": "interject",
        "interject": True,
        "reason": verdict.get("reason", ""),
        "prompt_type": prompt_type,
        "question": question,
        "confidence": verdict.get("confidence", 0.0),
        "model": verdict.get("model", ""),
        "dry_run": dry_run,
        "timestamp": now,
    }
    if state:
        try:
            state["last_interject"] = {
                "key": key,
                "session": session,
                "socket": socket,
                "ts": now,
                "prompt_type": prompt_type,
                "question": (question or "")[:140],
                "acked": False,
            }
            state["last_action"] = f"interjected_{session}"
            state.setdefault("history", []).append({
                "action": "interject",
                "session": session,
                "prompt_type": prompt_type,
                "timestamp": now,
            })
            state["history"] = state["history"][-50:]
            state_mod.save_auto_state(state)
        except Exception:
            pass
    if not dry_run and not quiet:
        _notify_interject(session, question, socket=socket or "", prompt_type=prompt_type or "", options=options)
    return record

def ack_interject() -> bool:
    """Mark the pending interjection reviewed (banner hides; dedup kept).

    Returns True when something was pending, False otherwise. The dedup
    key is preserved so the acked prompt is not re-notified."""
    try:
        state = state_mod.get_auto_state()
    except Exception:
        return False
    pending = state.get("last_interject") or {}
    if not pending.get("session"):
        return False
    now = int(time.time())
    pending["acked"] = True
    state["last_interject"] = pending
    state["last_action"] = f"acked_{pending['session']}"
    # Reset stagnant turns for this session upon manual review
    sess_key = pending.get("session")
    if sess_key and "session_progress" in state and sess_key in state["session_progress"]:
        state["session_progress"][sess_key]["stagnant_turns"] = 0
    state.setdefault("history", []).append({
        "action": "ack",
        "session": pending["session"],
        "timestamp": now,
    })
    state["history"] = state["history"][-50:]
    try:
        state_mod.save_auto_state(state)
    except Exception:
        return False
    try:
        from notify.post import close_by_session
        close_by_session(pending["session"])
    except Exception:
        pass
    return True

def get_workspace_mutation_fingerprint(target_dir: Optional[str] = None) -> Optional[str]:
    """Sample git status / working copy state for progress circuit breaking."""
    top = target_dir or base.HOME
    try:
        res = subprocess.run(
            ["git", "-C", top, "status", "--porcelain"],
            capture_output=True, text=True, timeout=1.5
        )
        if res.returncode == 0:
            rev = subprocess.run(
                ["git", "-C", top, "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=1.0
            )
            head = rev.stdout.strip() if rev.returncode == 0 else ""
            raw = f"{head}\n{res.stdout}"
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    except Exception:
        pass
    return None

def advance_interview_or_prompt(
    session: str,
    socket: str = "agy",
    strategy: str = "recommended",
    dry_run: bool = False,
    run_dir: str = "",
    use_classifier: Optional[bool] = None,
    classifier_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    quiet: bool = False,
    prepick: Optional[str] = None,
    allow_default: bool = False,
) -> Optional[Dict[str, Any]]:
    """Inspect pane, detect /grill-me or interview prompts, auto-enter choices, and record to scratch.

    When the classifier is enabled (state flag, default on), choice/confirm
    prompts first go through interjection policy: high-stakes or uncertain
    prompts notify the user and are left untouched instead of auto-answered.
    quiet suppresses per-pane notifications (bulk callers summarize).
    prepick carries a pre-decided option key (bulk callers that already
    classified the pane); it skips the classifier and wins over strategy.
    Single-shot: answers at most one prompt; see advance_interview_chain
    for back-to-back interviews.
    Single global gate (planning/31): live calls with mod+a OFF hold every
    prompt via the interject path instead of answering.
    allow_default admits the default tmux socket (explicit paths only);
    default-socket targets additionally re-verify a live harness.
    """
    if not base.parse_pane_prompt:
        return None

    sock_path = capture._find_socket_path(socket, allow_default=allow_default)
    if not sock_path:
        return None
    # Multi-pane pin: a bare-shell sibling shares the session and the
    # viewed window, so session-level reads/sends land in the shell.
    # Prefer the live agent pane when one positively resolves.
    agent_pane = capture._agent_pane_id(socket, session) or ""
    capture_target = agent_pane if agent_pane.startswith("%") else session
    capture_cmd = ["tmux", "-S", sock_path, "capture-pane", "-p",
                   "-t", capture_target]

    try:
        res = subprocess.run(capture_cmd, capture_output=True, text=True, timeout=3)
        if res.returncode != 0:
            return None
        pane_text = res.stdout
    except Exception:
        return None

    # Layer 0: Screen activity delta tracking
    activity = None
    if base.analyze_pane_activity:
        try:
            activity = base.analyze_pane_activity(session, socket=socket, lines=60)
        except Exception:
            activity = None

    if activity and activity.get("state") == "STREAMING":
        # Actively producing output: observe silently, zero intervention
        return None

    prompt = base.parse_pane_prompt(pane_text) if base.parse_pane_prompt else None

    # Single global gate (planning/31): with mod+a OFF, hold everything.
    # Structured prompts go through the interject path (user notified, dedup
    # enforced); anything else returns silently. Dry runs still evaluate.
    # Interviews are level-2 actions: approvals-only surfaces (level 1)
    # hold here too, while the sweep still auto-approves their gates.
    if not dry_run:
        try:
            _auto_st = state_mod.get_auto_state()
            _gate_open = bool((_auto_st or {}).get("enabled", False))
        except Exception:
            _auto_st, _gate_open = {}, False
        if not _gate_open:
            if prompt and prompt.get("prompt_type") not in (None, "unknown"):
                return _record_interjection(
                    session, socket,
                    prompt.get("prompt_type"), prompt.get("question", ""),
                    prompt.get("options", []),
                    {
                        "interject": True,
                        "reason": "Agent Auto is OFF (mod+a) — prompt held for manual decision",
                        "confidence": 1.0,
                        "model": "global_auto_gate",
                    },
                    dry_run=dry_run, quiet=quiet,
                )
            return None
        try:
            _level = state_mod.effective_auto_level(
                socket, session, state=_auto_st)
        except Exception:
            _level = state_mod.AUTO_LEVEL_AUTO
        if _level < state_mod.AUTO_LEVEL_AUTO:
            if prompt and prompt.get("prompt_type") not in (None, "unknown"):
                return _record_interjection(
                    session, socket,
                    prompt.get("prompt_type"), prompt.get("question", ""),
                    prompt.get("options", []),
                    {
                        "interject": True,
                        "reason": (f"Surface auto level is "
                                   f"{state_mod.auto_level_name(_level)} — "
                                   "interview held for manual decision"),
                        "confidence": 1.0,
                        "model": "surface_auto_level",
                    },
                    dry_run=dry_run, quiet=quiet,
                )
            return None

    # Default-socket staleness guard: an explicitly-cued default session
    # may have gone stale (agent exited, pane now a shell). Hold rather
    # than inject; managed pix sockets always verify True.
    if not dry_run and not capture._tmux_target_verified(socket, session):
        if prompt and prompt.get("prompt_type") not in (None, "unknown"):
            return _record_interjection(
                session, socket,
                prompt.get("prompt_type"), prompt.get("question", ""),
                prompt.get("options", []),
                {
                    "interject": True,
                    "reason": "Agent left the pane (no harness running) — held for manual decision",
                    "confidence": 1.0,
                    "model": "target_unverified",
                },
                dry_run=dry_run, quiet=quiet,
            )
        return None

    # Layer 2: If STALLED with errors or loop cycles and no structured prompt, synthesize generative steering prompt
    # Pre-generation gate: skip LLM spend when a send moments ago means
    # the post-generate debounce would inhibit this one anyway.
    # Harness gate: a bare shell with no agent binary running is the
    # operator's shell, not a stalled agent — never steer into it.
    if (activity and activity.get("state") == "STALLED") and (not prompt or prompt.get("prompt_type") == "unknown") \
            and not state_mod._session_nudged_recently(session) \
            and capture._session_has_harness(socket, session):
        auto_st_check = state_mod.get_auto_state()
        if auto_st_check.get("nervous_steering", True):
            try:
                cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                if cli_src not in sys.path:
                    sys.path.insert(0, cli_src)
                from magic.system_one import generate_agent_steering_prompt
                pref_ts = auto_st_check.get("steering_runner", "typescript") == "typescript"
                steer_res = generate_agent_steering_prompt(
                    {
                        "session": session,
                        "socket": socket,
                        "pane_text": pane_text,
                        "activity_state": "STALLED",
                        "task_objective": "Resolve errors and resume forward progress",
                    },
                    model=auto_st_check.get("single_turn_model"),
                    prefer_typescript=pref_ts,
                )
                if steer_res and steer_res.get("prompt"):
                    st_prompt = steer_res["prompt"].strip()
                    p_hash = f"steer:{session}:{hashlib.sha256(st_prompt.encode()).hexdigest()[:12]}"
                    if not state_mod.check_prompt_debounce(p_hash):
                        if not dry_run:
                            send_cmd = ["tmux", "-S", sock_path,
                                        "send-keys", "-t", capture_target,
                                        "--", st_prompt]
                            subprocess.run(send_cmd, capture_output=True, timeout=3)
                            time.sleep(base.SEND_SUBMIT_SETTLE_SEC)
                            subprocess.run(
                                ["tmux", "-S", sock_path,
                                 "send-keys", "-t", capture_target, "Enter"],
                                capture_output=True, timeout=3)
                            state_mod.mark_prompt_debounced(p_hash, session)
                        act_record = {
                            "session": session,
                            "socket": socket,
                            "action": "steering_prompt",
                            "prompt": st_prompt,
                            "chosen_label": f"STEER: {st_prompt[:40]}",
                            "model": steer_res.get("model", "qwen3.8-omni-flash"),
                            "confidence": steer_res.get("confidence", 0.9),
                            "timestamp": int(time.time()),
                        }
                        auto_st_check["last_action"] = f"steer: {st_prompt[:30]}"
                        auto_st_check["last_steering_type"] = "steer_prompt"
                        auto_st_check.setdefault("history", []).append(act_record)
                        auto_st_check["history"] = auto_st_check["history"][-50:]
                        state_mod.save_auto_state(auto_st_check)
                        return act_record
            except Exception:
                pass

    # Layer 1: If prompt wasn't matched by regex parser but activity is INPUT_SETTLED, run JEV readback
    # Pre-generation gate: skip the readback LLM call when the send
    # would be debounce-inhibited (mirrors the post-generate check).
    # Harness gate: same bare-shell rule as Layer 2 above.
    if not prompt and activity and activity.get("state") == "INPUT_SETTLED" \
            and not state_mod._session_nudged_recently(session) \
            and capture._session_has_harness(socket, session):
        auto_st_check = state_mod.get_auto_state()
        if auto_st_check.get("nervous_steering", True):
            try:
                cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                if cli_src not in sys.path:
                    sys.path.insert(0, cli_src)
                from magic.system_one import steer_agent_with_nervous_system
                pref_ts = auto_st_check.get("steering_runner", "typescript") == "typescript"
                steer_dec = steer_agent_with_nervous_system(
                    {
                        "session": session,
                        "socket": socket,
                        "pane_text": pane_text,
                    },
                    model=auto_st_check.get("classifier_model"),
                    prefer_typescript=pref_ts,
                )
                if steer_dec and steer_dec.get("action") not in ("hold", None) and steer_dec.get("token_to_send"):
                    tok = steer_dec.get("token_to_send")
                    lbl = steer_dec.get("chosen_label") or tok.strip()
                    p_hash = f"readback:{session}:{hashlib.sha256(tok.encode()).hexdigest()[:12]}"
                    if not state_mod.check_prompt_debounce(p_hash):
                        if not dry_run:
                            text, submit = (tok.rstrip("\n"), True) if "\n" in tok else (tok, False)
                            if text:
                                subprocess.run(
                                    ["tmux", "-S", sock_path, "send-keys",
                                     "-t", capture_target, "--", text],
                                    capture_output=True, timeout=3)
                            if submit:
                                subprocess.run(
                                    ["tmux", "-S", sock_path, "send-keys",
                                     "-t", capture_target, "Enter"],
                                    capture_output=True, timeout=3)
                            state_mod.mark_prompt_debounced(p_hash, session)
                        act_record = {
                            "session": session,
                            "socket": socket,
                            "action": "steering_input",
                            "token": tok,
                            "chosen_label": f"IN: {tok.strip()}",
                            "model": steer_dec.get("model", "typesafe/jev-router"),
                            "confidence": steer_dec.get("confidence", 0.9),
                            "timestamp": int(time.time()),
                        }
                        auto_st_check["last_action"] = f"in: {tok.strip()}"
                        auto_st_check["last_steering_type"] = "input"
                        auto_st_check.setdefault("history", []).append(act_record)
                        auto_st_check["history"] = auto_st_check["history"][-50:]
                        state_mod.save_auto_state(auto_st_check)
                        return act_record
            except Exception:
                pass

    if not prompt:
        return None

    ptype = prompt.get("prompt_type")
    question = prompt.get("question", "")
    options = prompt.get("options", [])
    chosen_token: Any = ""
    chosen_label = ""

    phash = _prompt_hash(session, ptype, question, options)
    if state_mod.check_prompt_debounce(phash):
        return None

    # Check progress circuit breaker
    try:
        auto_st_prog = state_mod.get_auto_state()
        prog_map = auto_st_prog.setdefault("session_progress", {})
        sess_prog = prog_map.setdefault(session, {
            "last_fingerprint": "",
            "stagnant_turns": 0,
            "total_turns": 0,
        })
        current_fp = get_workspace_mutation_fingerprint(target_dir=run_dir or base.HOME)
        if current_fp:
            if current_fp == sess_prog.get("last_fingerprint"):
                sess_prog["stagnant_turns"] = sess_prog.get("stagnant_turns", 0) + 1
            else:
                sess_prog["stagnant_turns"] = 0
                sess_prog["last_fingerprint"] = current_fp
            sess_prog["total_turns"] = sess_prog.get("total_turns", 0) + 1

            stagnant_bar = (PROGRESS_INTERVIEW_MAX_TURNS
                            if ptype in ("choice", "confirm")
                            else PROGRESS_STAGNANT_MAX_TURNS)
            if sess_prog["stagnant_turns"] >= stagnant_bar:
                return _record_interjection(
                    session, socket, ptype, question, options,
                    {
                        "interject": True,
                        "reason": f"Progress Circuit Breaker: 0 workspace mutations over {sess_prog['stagnant_turns']} consecutive turns",
                        "confidence": 1.0,
                        "model": "progress_circuit_breaker",
                    },
                    dry_run=dry_run, quiet=quiet,
                )
            if sess_prog["total_turns"] > PROGRESS_MUTATION_MAX_TURNS:
                return _record_interjection(
                    session, socket, ptype, question, options,
                    {
                        "interject": True,
                        "reason": f"Turn Limit Circuit Breaker: Session exceeded {PROGRESS_MUTATION_MAX_TURNS} automated turns",
                        "confidence": 1.0,
                        "model": "turn_limit_circuit_breaker",
                    },
                    dry_run=dry_run, quiet=quiet,
                )
            state_mod.save_auto_state(auto_st_prog)
    except Exception:
        pass

    if use_classifier is None:
        try:
            use_classifier = bool(state_mod.get_auto_state().get("classifier_interject", True))
        except Exception:
            use_classifier = False

    try:
        auto_on = bool(state_mod.get_auto_state().get("enabled", False))
    except Exception:
        auto_on = False

    try:
        _li = state_mod.get_auto_state().get("last_interject") or {}
        if (_li.get("key") == phash
                and not _li.get("acked")
                and time.time() - float(_li.get("ts", 0) or 0) < INTERJECT_COOLDOWN):
            # Recently held and unreviewed: same dedup
            # _record_interjection enforces, checked upfront so sweeps
            # skip the model re-query. An acked hold re-evaluates: the
            # reviewer released it, so policy (not silence) decides.
            return None
    except Exception:
        pass

    auto_st: Dict[str, Any] = {}
    try:
        auto_st = state_mod.get_auto_state()
    except Exception:
        pass

    # Notify-first: surface the toast immediately before slow async LLM
    # auto-verdict evaluation; if auto-verdict resolves it below,
    # close_by_session() dismisses the toast.
    notify_first_sent = False
    if (
        not dry_run
        and not quiet
        and ptype in ("choice", "confirm")
        and prepick is None
        and (use_classifier or auto_st.get("nervous_steering", True))
    ):
        notify_first_sent = _notify_interject(
            session, question, socket=socket or "",
            prompt_type=ptype or "", options=options,
        )

    classified_pick = None
    if use_classifier and ptype in ("choice", "confirm") and prepick is None:
        model = None
        try:
            model = auto_st.get("classifier_model") or None
        except Exception:
            model = None
        verdict = classify_prompt_interjection(
            ptype, question, options, model=model,
            classifier_fn=classifier_fn,
            pane_context=pane_text,
            auto_enabled=auto_on,
        )
        if verdict is not None and verdict.get("interject"):
            return _record_interjection(
                session, socket, ptype, question, options,
                verdict, dry_run=dry_run, quiet=quiet,
            )
        if verdict is not None and verdict.get("choice_key") is not None:
            if ptype == "confirm" and verdict["choice_key"] in ("y", "n"):
                classified_pick = {
                    "key": verdict["choice_key"],
                    "label": "Yes" if verdict["choice_key"] == "y" else "No",
                    "token": f"{verdict['choice_key']}\n",
                }
            else:
                for opt in options:
                    if str(opt.get("key", "")) == verdict["choice_key"]:
                        classified_pick = opt
                        break

    nervous_meta: Dict[str, Any] = {}

    if classified_pick is not None:
        # Arrow-menu options carry a "keys" sequence (navigate + Enter);
        # it wins over the token whenever present.
        chosen_token = classified_pick.get("keys") or classified_pick.get(
            "token", f"{classified_pick.get('key', '1')}\n")
        chosen_label = classified_pick.get("label", classified_pick.get("key", "1"))
        nervous_meta = {
            "nervous_steering": True,
            "runner": "classifier",
            "model": auto_st.get("classifier_model") or "default",
        }
    elif auto_st.get("nervous_steering", True) and prepick is None:
        try:
            cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            from magic.system_one import steer_agent_with_nervous_system
            pref_ts = auto_st.get("steering_runner", "typescript") == "typescript"
            ctx = {
                "session": session,
                "socket": socket,
                "pane_text": pane_text,
                "prompt": prompt,
            }
            steer_dec = steer_agent_with_nervous_system(
                ctx,
                model=auto_st.get("classifier_model"),
                prefer_typescript=pref_ts,
            )
            if steer_dec:
                # Auto-ON answers choices + confirms (recommended/first/yes
                # via the strategy fallback below); free-form text and
                # high-risk classifier holds stay gated.
                if steer_dec.get("action") == "hold" and not (auto_on and ptype in ("choice", "confirm")):
                    return _record_interjection(
                        session, socket, ptype, question, options,
                        {
                            "interject": True,
                            "reason": steer_dec.get("reasoning", "Hold by nervous system"),
                            "confidence": steer_dec.get("confidence", 0.99),
                            "model": steer_dec.get("model", "system_one"),
                        },
                        dry_run=dry_run, quiet=quiet,
                    )
                if steer_dec.get("action") != "hold":
                    chosen_token = steer_dec.get("token_to_send", "")
                    chosen_label = steer_dec.get("chosen_label", "")
                    if chosen_token and "/grill" in chosen_token:
                        grill_cmd = cue.grill_command_for_session(
                            session, socket, allow_default=allow_default)
                        chosen_token = f"{grill_cmd}\n"
                        chosen_label = grill_cmd
                    nervous_meta = {
                        "nervous_steering": True,
                        "runner": steer_dec.get("runner", "typescript"),
                        "reasoning": steer_dec.get("reasoning", ""),
                        "confidence": steer_dec.get("confidence", 0.9),
                        "model": steer_dec.get("model", ""),
                        "cli_command": steer_dec.get("cli_command"),
                    }
        except Exception:
            pass

    if not chosen_token:
        if ptype == "choice" and options:
            # Select recommended option or check strategy
            chosen_opt = classified_pick
            if chosen_opt is None and prepick is not None:
                for opt in options:
                    if str(opt.get("key", "")) == str(prepick):
                        chosen_opt = opt
                        break
            if chosen_opt is None and strategy == "recommended":
                for opt in options:
                    lbl = opt.get("label", "").lower()
                    if "(recommended)" in lbl or "recommended" in lbl:
                        chosen_opt = opt
                        break
            if not chosen_opt:
                if strategy in ("first", "force_first") or auto_on:
                    chosen_opt = options[0]
                else:
                    # Gated input: Multiple-choice interview / grill question without recommendation or classifier pick
                    return _record_interjection(
                        session, socket, ptype, question, options,
                        {
                            "interject": True,
                            "reason": f"Gated Choice: Grill/interview question '{question[:80]}' requires user decision",
                            "confidence": 1.0,
                            "model": "choice_safety_gate",
                        },
                        dry_run=dry_run, quiet=quiet,
                    )

            if chosen_opt:
                chosen_token = chosen_opt.get("keys") or chosen_opt.get(
                    "token", f"{chosen_opt.get('key', '1')}\n")
                chosen_label = chosen_opt.get("label", chosen_opt.get("key", "1"))

        elif ptype == "confirm":
            if prepick in ("y", "n"):
                chosen_token = f"{prepick}\n"
                chosen_label = "Yes" if prepick == "y" else "No"
            elif strategy in ("force_yes", "blind_yes") or auto_on:
                chosen_token = "y\n"
                forced = strategy in ("force_yes", "blind_yes")
                chosen_label = "Yes (Forced)" if forced else "Yes (Auto)"
            else:
                # Gated input: Binary confirmations must NEVER blindly inject "y"
                # unless the user explicitly enabled Auto mode (mod+a).
                return _record_interjection(
                    session, socket, ptype, question, options,
                    {
                        "interject": True,
                        "reason": f"Gated Confirmation: Prompt '{question[:80]}' requires intelligent decision or user approval",
                        "confidence": 1.0,
                        "model": "confirmation_safety_gate",
                    },
                    dry_run=dry_run, quiet=quiet,
                )

        elif ptype == "text":
            # Check if pane is asking for interview command or input
            q_lower = question.lower()
            if any(k in q_lower for k in ("type /grill-me", "run /grill-me", "waiting for /grill-me", "enter /grill-me")):
                chosen_token = "/grill-me\n"
                chosen_label = "/grill-me"
            elif "/grill-me" in q_lower or "grill-me" in q_lower or "command" in q_lower:
                grill_cmd = cue.grill_command_for_session(
                    session, socket, allow_default=allow_default)
                chosen_token = f"{grill_cmd}\n"
                chosen_label = grill_cmd
            else:
                # Advance text prompt with newline
                chosen_token = "\n"
                chosen_label = "<Enter>"

    if not chosen_token:
        return None

    chosen_summary = ("+".join(chosen_token) if isinstance(chosen_token, (list, tuple))
                      else chosen_token.strip())
    action_record = {
        "action": "steering_input",
        "session": session,
        "socket": socket,
        "prompt_type": ptype,
        "question": question,
        "chosen_label": chosen_label,
        "chosen_token": chosen_summary,
        "token": chosen_token,
        "dry_run": dry_run,
        "timestamp": int(time.time()),
        **nervous_meta,
    }

    # Record interview Q&A into scratch memory if available
    scratch_target = run_dir or os.path.join(base.HOME, "notes", "scratch", session)
    _record_qa = _get_record_interview_qa()
    if _record_qa and os.path.isdir(os.path.dirname(scratch_target)):
        try:
            _record_qa(scratch_target, question, chosen_label, is_custom=False)
        except Exception:
            pass

    if not dry_run:
        from agent_auto_nudge import send_verified
        sock_path = capture._find_socket_path(
            socket, allow_default=allow_default)

        _pin = agent_pane if agent_pane.startswith("%") else ""
        def _adv_send(t, k):
            if isinstance(k, (list, tuple)):
                return bool(capture.send_keys_to_session(
                    session, list(k), socket=socket,
                    allow_default=allow_default, enter=False,
                    pane_id=_pin))
            return bool(capture.send_keys_to_session(
                session, k, socket=socket, allow_default=allow_default,
                pane_id=_pin))

        def _adv_verify(t, k, settle):
            try:
                lib = base._auto_lib()
            except Exception:
                return None
            if lib is None or not hasattr(lib, "confirm_text_landed"):
                return None
            try:
                return bool(lib.confirm_text_landed(
                    session, k, timeout=settle,
                    socket_override=sock_path or socket))
            except Exception:
                return False

        adv_res = send_verified(_adv_send, session, chosen_token,
                                verify_fn=_adv_verify)
        action_record["verified"] = adv_res.get("verified")
        action_record["delivery_attempts"] = adv_res["attempts"]
        action_record["delivery_outcome"] = adv_res["outcome"]
        if not adv_res["sent"]:
            action_record["delivery_error"] = adv_res.get("error", "")
        elif notify_first_sent:
            try:
                from notify.post import close_by_session
                close_by_session(session, category="agent.input")
            except Exception:
                pass
        state_mod.mark_prompt_debounced(phash, session)
        try:
            st = state_mod.get_auto_state()
            st["last_action"] = f"in: {chosen_summary}"
            st["last_steering_type"] = "input"
            st.setdefault("history", []).append(action_record)
            st["history"] = st["history"][-50:]
            state_mod.save_auto_state(st)
        except Exception:
            pass

    return action_record

INTERVIEW_CHAIN_MAX_ROUNDS = 4

INTERVIEW_CHAIN_SETTLE_SEC = 2.0

def advance_interview_chain(
    session: str,
    socket: str = "agy",
    strategy: str = "recommended",
    dry_run: bool = False,
    run_dir: str = "",
    use_classifier: Optional[bool] = None,
    classifier_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    quiet: bool = False,
    prepick: Optional[str] = None,
    max_rounds: int = INTERVIEW_CHAIN_MAX_ROUNDS,
    settle_sec: float = INTERVIEW_CHAIN_SETTLE_SEC,
    allow_default: bool = False,
) -> Optional[Dict[str, Any]]:
    """Drain back-to-back interview prompts (agents that ask question
    after question) until the pane goes quiet, a prompt needs the user,
    the same question repeats (answer did not register), or max_rounds
    is reached. prepick applies to round 1 only; later rounds classify
    fresh. Returns the last round's record plus {"rounds", "rounds_count",
    "repeated"?}, or None when round 1 finds nothing to answer."""
    rounds: List[Dict[str, Any]] = []
    seen = set()
    first_prepick = prepick
    try:
        budget = max(1, int(max_rounds or 1))
    except (TypeError, ValueError):
        budget = INTERVIEW_CHAIN_MAX_ROUNDS
    for _ in range(budget):
        try:
            act = advance_interview_or_prompt(
                session, socket=socket, strategy=strategy,
                dry_run=dry_run, run_dir=run_dir,
                use_classifier=use_classifier,
                classifier_fn=classifier_fn, quiet=quiet,
                prepick=first_prepick, allow_default=allow_default)
        except Exception:
            act = None
        first_prepick = None
        if act is None:
            break
        fp = (act.get("prompt_type"),
              (act.get("question") or "").strip())
        if fp in seen:
            merged = dict(rounds[-1]) if rounds else dict(act)
            merged["rounds"] = rounds
            merged["rounds_count"] = len(rounds)
            merged["repeated"] = True
            return merged
        seen.add(fp)
        rounds.append(act)
        if act.get("action") == "interject":
            break
        if not dry_run and len(rounds) < budget:
            try:
                time.sleep(max(0.0, float(settle_sec or 0.0)))
            except Exception:
                pass
    if not rounds:
        return None
    merged = dict(rounds[-1])
    merged["rounds"] = rounds
    merged["rounds_count"] = len(rounds)
    return merged
