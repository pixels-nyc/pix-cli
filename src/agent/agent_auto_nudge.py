#!/usr/bin/env python3
"""agent_auto_nudge.py — One-shot idle-progress nudges + delivery confirm.

The maybe_nudge_idle_agent pipeline (capture → holds → verdict →
send → echo-confirm) with its cooldown. Depends on agent_auto_base,
audit, state, capture, verdict + interview. Re-exported through the
agent_auto facade.
"""

import hashlib
import os
import sys
import time
from typing import Any, Dict, Optional

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_audit as audit
import agent_auto_state as state_mod
import agent_auto_capture as capture
import agent_auto_verdict as verdict
import agent_auto_interview as interview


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


PROGRESS_NUDGE_COOLDOWN_SEC = 600

def _velocity_hash(pane_text: str) -> str:
    """Watcher-normalized pane hash for velocity comparison (hex16).

    Raw hashes pin every watcher pane as permanently active (session
    timers tick every second). Mirrors
    magic.stable_override_fingerprint; falls back to raw.
    """
    try:
        s1 = base._system_one_lib()
        fn = getattr(s1, "stable_override_fingerprint", None) if s1 else None
        if fn is not None:
            return str(fn(pane_text or ""))
    except Exception:
        pass
    return hashlib.sha256(
        (pane_text or "").encode("utf-8", "replace")).hexdigest()[:16]

def _idle_override_fns():
    """s1 override helpers (None when the seam is unavailable)."""
    try:
        s1 = base._system_one_lib()
    except Exception:
        return None
    if s1 is None:
        return None
    fns = {name: getattr(s1, name, None) for name in
           ("stable_override_fingerprint", "_progress_override_ready",
            "_progress_override_arm", "_progress_override_consume",
            "_draft_progression_prompt", "_second_press_mark",
            "_second_press_take")}
    if any(fn is None or not callable(fn) for fn in fns.values()):
        return None
    fns["_s1"] = s1
    return fns


def _fire_idle_draft(fns, pane_text: str, excerpt: str,
                     snapshot_status, harness: str = "",
                     surface: str = "") -> Dict[str, Any]:
    """Override draft decision for an idle hold (never raises).

    Marked _override_draft so the hold branch skips re-memoizing a
    failed draft (the memo that armed this fire already stands).
    Chrome never reaches the draft model: footer statuslines and
    quota banners are badges, not work to paraphrase.
    """
    try:
        _s1 = fns.get("_s1") if isinstance(fns, dict) else None
        _tail_fn = getattr(_s1, "model_context_tail", None)
    except Exception:
        _tail_fn = None
    if callable(_tail_fn):
        try:
            tail_text = _tail_fn(pane_text or "", n=30, harness=harness) or ""
        except Exception:
            tail_text = ""
    else:
        tail_text = ""
    if not tail_text:
        tail_lines = [ln.strip() for ln in (pane_text or "").splitlines()
                      if ln.strip()]
        tail_text = "\n".join(tail_lines[-30:])
    hist_block = (f"\nRecent Transcript History:\n{excerpt.strip()}\n"
                  if (excerpt or "").strip() else "")
    try:
        decision = fns["_draft_progression_prompt"](
            tail_text, "", hist_block, None, 8.0, None,
            pane_text=pane_text or "", idle=True, harness=harness,
            surface=surface)
    except Exception as e:
        decision = {"needs_nudge": False,
                    "reason": f"override draft failed: {type(e).__name__}"}
    if not isinstance(decision, dict):
        decision = {"needs_nudge": False,
                    "reason": "override draft failed"}
    decision.setdefault("terminal_status",
                        snapshot_status if snapshot_status is not None
                        else "")
    decision["_override_draft"] = True
    return decision


def _second_press_key(sock: str, sess: str, pane_hash: str) -> str:
    """Session-scoped pending-flag key (never cross-window)."""
    return f"{sock or ''}:{sess or ''}:{pane_hash or ''}"


def _take_hold_for_next_press(fns, sock: str, sess: str,
                              pane_text: str) -> bool:
    """Take session-scoped second-press marks (any of them).

    Drains ALL of the hash, empty-hash, and bare session keys: the
    marks are one-shot for the next press, and a leftover key must
    never convert a later press. Returns True when any key hit.
    Never raises.
    """
    try:
        if fns is None:
            return False
        take = fns["_second_press_take"]
        fp = fns["stable_override_fingerprint"](pane_text or "")
        hit = bool(take(_second_press_key(sock, sess, fp)))
        hit = bool(take(_second_press_key(sock, sess, ""))) or hit
        hit = bool(take(f"{sock}:{sess}")) or hit
        return hit
    except Exception:
        return False


def _mark_hold_for_next_press(fns, sock: str, sess: str,
                              pane_text: str) -> None:
    """Record session-scoped second-press marks at hold time.

    Called only on presses that HOLD (return without firing), so the
    NEXT press converts even if the pane text drifts (re-render,
    spinner tick) and its fingerprint misses the armed hash. Never
    called on a press that fires — a press must never convert
    itself. Records hash, empty-hash, and bare session keys; the
    take side drains all three so leftovers never convert a later
    press. Never raises.
    """
    try:
        if fns is None:
            return
        fp = fns["stable_override_fingerprint"](pane_text or "")
        fns["_second_press_mark"](_second_press_key(sock, sess, fp))
        fns["_second_press_mark"](_second_press_key(sock, sess, ""))
        fns["_second_press_mark"](f"{sock}:{sess}")
    except Exception:
        pass


def _trace_ctx(pane_text: str, excerpt: str, decision: Dict[str, Any]) -> Dict[str, Any]:
    """Trace fields for nudge audit rows: what the verdict judged.

    tail_hash pins the exact judged pane (stable fingerprint), with
    byte sizes for the tail, transcript excerpt, drafted prompt, and
    the verdict model/runner. Lets a later burn be answered from the
    log alone: which text, how much context, which model, cached?
    Never raises."""
    try:
        tail_hash = _velocity_hash(pane_text)
    except Exception:
        tail_hash = ""
    try:
        return {
            "tail_hash": tail_hash,
            "tail_bytes": len((pane_text or "").encode("utf-8", "ignore")),
            "excerpt_bytes": len((excerpt or "").encode("utf-8", "ignore")),
            "prompt_bytes": len(str((decision or {}).get("prompt") or "").encode("utf-8", "ignore")),
            "verdict_model": str((decision or {}).get("model") or ""),
            "verdict_runner": str((decision or {}).get("runner") or ""),
            "verdict_cached": bool((decision or {}).get("cached", False)),
        }
    except Exception:
        return {}


def _bare_window_target(sess: str, conv: str, window_id) -> Optional[str]:
    """Resolve the send target for a bare-window session.

    Conversation ids win (PID-exact surface match); otherwise the
    cue-time Niri window id addresses route 1 directly. None when
    neither is available (nothing safe to aim at).
    """
    if (conv or "").strip():
        return f"agent:{conv.strip()}"
    if window_id is not None and str(window_id).strip():
        return f"window:{window_id}"
    return None


def _window_focus_aligned(lib, window_id) -> Optional[bool]:
    """True when the cue-time window still holds compositor focus.

    None when alignment cannot be checked (no window id, driver
    lacks the focus query, query error) — callers treat that as
    unverifiable, never as aligned.
    """
    if window_id is None or not str(window_id).strip():
        return None
    get_focused = getattr(lib, "get_niri_focused_window_id", None)
    if get_focused is None:
        try:
            from auto.drivers import focus as _focus
            get_focused = _focus.get_niri_focused_window_id
        except Exception:
            return None
    try:
        focused = get_focused()
    except Exception:
        return None
    if focused is None:
        return None
    return str(focused) == str(window_id)


def _clear_statusline(sess: str, sock: str, conv: str, window_id,
                      is_window: bool, allow_default: bool,
                      kitty_socket: Optional[str],
                      pane_id: str = "") -> bool:
    """Ctrl+U our own Pixie statusline away (no submit). Focus-free only."""
    try:
        import agent_auto_trigger as trigger_mod
        return bool(trigger_mod._send_clear(
            sess, sock, conv, window_id, kitty_socket, pane_id))
    except Exception:
        return False


def _read_composer_tail(sess: str, sock: str, conv: str, window_id,
                        is_window: bool, allow_default: bool,
                        kitty_socket: Optional[str],
                        pane_id: str = "") -> str:
    """Current composer tail for countdown interrupt detection."""
    try:
        import agent_auto_trigger as trigger_mod
        return str(trigger_mod._read_statusline(
            sess, sock, conv, ksock=kitty_socket, pane_id=pane_id) or "")
    except Exception:
        return ""


def _remote_send_step(lib, sess: str, keys, enter: bool,
                      literal: bool) -> bool:
    """One remote-leg send step for the countdown driver."""
    try:
        ok, _dest = lib.send_keys_unified(
            sess, keys, enter=enter, literal=literal)
        return bool(ok)
    except Exception:
        return False


def _tmux_send_step(sock: str, sess: str, pane_id: str,
                    allow_default: bool, keys, enter: bool,
                    literal: bool) -> bool:
    """One tmux-leg send step for the countdown driver.

    Routes through capture.send_keys_to_session (same seam as the
    immediate path) so pane pinning and copy-mode cancel apply.
    Non-literal steps (C-u clear, Enter submit) ship as key names.
    """
    try:
        # send_keys_to_session: lists ship as key names (C-u clear),
        # strings as literal text. The "Enter" submit must be a key
        # name, so it ships as a one-element list.
        if keys == "Enter" and not enter and not literal:
            keys = ["Enter"]
        return bool(capture.send_keys_to_session(
            sess, keys, socket=sock, allow_default=allow_default,
            enter=enter, pane_id=pane_id))
    except Exception:
        return False


#: Seconds to wait for the shell echo before declaring unverified.
#: Spec asks ~1s; confirm polls, so this is the poll budget, not a sleep.
VERIFY_SETTLE_SEC = 1.0

#: Countdown seconds shown behind the typed prompt before Enter ships.
#: Any composer change during the countdown aborts the auto-send and
#: leaves the text for the operator's manual Enter.
SEND_COUNTDOWN_SEC = 5


def _single_line(text: str) -> str:
    """Flatten to one line: TUI composers submit on embedded newlines."""
    return " ".join((text or "").splitlines()).strip()


def _send_with_countdown(send_fn, verify_tail_fn, prompt: str,
                         countdown: int = SEND_COUNTDOWN_SEC) -> Dict[str, Any]:
    """Type prompt + ` [sending in N...]` ticker, count down, then Enter.

    Each second re-types the ticker (C-u clears our own line first) and
    re-reads the composer tail. Any operator keystroke changes the tail:
    the ticker is cleared, the prompt text is left in place, and the
    send aborts so the operator's manual Enter owns submission.
    Returns {sent, aborted, error}.
    """
    for remaining in range(countdown, 0, -1):
        tick = f" [sending in {remaining}...]"
        ok = send_fn(["C-u"], enter=False, literal=False)
        if not ok:
            return {"sent": False, "aborted": False,
                    "error": "countdown clear failed"}
        ok = send_fn(prompt + tick, enter=False, literal=True)
        if not ok:
            return {"sent": False, "aborted": False,
                    "error": "countdown type failed"}
        time.sleep(1.0)
        try:
            tail = verify_tail_fn() or ""
        except Exception:
            tail = ""
        # Empty tail = unreadable composer (headless leg, mocked
        # transport): cannot detect typing, so proceed — only a
        # visible tail that lost our ticker counts as interrupt.
        if tail and not tail.endswith(tick):
            # Operator typed (or cleared): drop our ticker, keep text.
            send_fn(["C-u"], enter=False, literal=False)
            send_fn(prompt, enter=False, literal=True)
            return {"sent": False, "aborted": True, "error": ""}
    ok = send_fn(["C-u"], enter=False, literal=False)
    if not ok:
        return {"sent": False, "aborted": False,
                "error": "pre-send clear failed"}
    ok = send_fn(prompt, enter=False, literal=True)
    if not ok:
        return {"sent": False, "aborted": False, "error": "send failed"}
    try:
        tail = verify_tail_fn() or ""
    except Exception:
        tail = ""
    # Empty tail = unreadable: assume the send leg's own verify (if
    # any) owns confirmation; only a visible tail missing our prompt
    # fails the send.
    if tail and prompt and prompt not in tail:
        return {"sent": False, "aborted": False,
                "error": "unverified: prompt echo missing"}
    ok = send_fn("Enter", enter=False, literal=False)
    return {"sent": bool(ok), "aborted": False,
            "error": "" if ok else "submit failed"}


def _confirm_nudge_delivery(is_window: bool, conv: str, sock: str, sess: str,
                            allow_default: bool, prompt_text: str,
                            timeout: float = 5.0,
                            kitty_socket: Optional[str] = None,
                            pane_id: str = "") -> Optional[bool]:
    """Corroborate an injected nudge via pane capture.

    Returns True (echo confirmed), False (checked, missing), or None
    when the auto drivers are unavailable (legacy unconfirmed path).
    pane_id pins the confirm read to the sent pane: a session-level
    read follows view-switches and can confirm a misdelivery.
    """
    try:
        lib = base._auto_lib()
    except Exception:
        return None
    if lib is None or not hasattr(lib, "confirm_text_landed"):
        return None
    try:
        if base._is_remote_session(sess):
            return bool(lib.confirm_text_landed(
                sess, prompt_text, timeout=timeout))
        if (sess or "").startswith("kitty:"):
            kw = {"socket_override": kitty_socket} if kitty_socket else {}
            return bool(lib.confirm_text_landed(
                sess, prompt_text, timeout=timeout, **kw))
        if is_window and conv:
            return bool(lib.confirm_text_landed(
                f"agent:{conv}", prompt_text, timeout=timeout))
        sock_path = capture._find_socket_path(sock, allow_default=allow_default)
        target = pane_id if (pane_id or "").startswith("%") else sess
        return bool(lib.confirm_text_landed(
            target, prompt_text, timeout=timeout,
            socket_override=sock_path or sock))
    except Exception:
        return False


def send_verified(send_fn, target: str, keys: str,
                  verify_fn=None,
                  settle_sec: float = VERIFY_SETTLE_SEC,
                  max_attempts: int = 2) -> Dict[str, Any]:
    """Send once, verify via pane echo, retry once on unverified (WO-004).

    send_fn(target, keys) performs the transport; verify_fn(target, keys)
    re-captures within settle_sec and returns True/False/None (None =
    drivers unavailable, legacy unconfirmed path). Exactly one retry;
    the outcome is always audited as sent / unverified / send_failed —
    never silently claimed. Debounce/cooldown stay the caller's job:
    this helper re-sends the same already-cleared prompt, it never
    clears a new one.
    """
    attempts = 0
    last_err: str = ""
    while attempts < max(1, max_attempts):
        attempts += 1
        try:
            ok = send_fn(target, keys)
        except Exception as e:
            ok, last_err = False, f"{type(e).__name__}: {e}"[:80]
        if not ok:
            return {"sent": False, "attempts": attempts,
                    "outcome": "send_failed",
                    "error": last_err or "send failed"}
        if verify_fn is None:
            return {"sent": True, "attempts": attempts,
                    "outcome": "sent", "verified": None}
        try:
            verified = verify_fn(target, keys, settle_sec)
        except Exception:
            verified = False
        if verified is True:
            return {"sent": True, "attempts": attempts,
                    "outcome": "sent", "verified": True}
        if verified is None:
            return {"sent": True, "attempts": attempts,
                    "outcome": "sent", "verified": None}
        last_err = "sent but unconfirmed in pane"
    return {"sent": False, "attempts": attempts, "outcome": "unverified",
            "error": last_err}


def maybe_nudge_idle_agent(sess: str, sock: str = "agy", harness: Optional[str] = None,
                           conv: str = "", window_id=None,
                           dry_run: bool = False,
                           bypass_cooldown: bool = False,
                           allow_completed: bool = False,
                           explicit_trigger: bool = False,
                           allow_default: bool = False,
                           enter: bool = True,
                           kitty_socket: Optional[str] = None,
                           goal_wo: str = "",
                           goal_eval_fn=None,
                           force: bool = False,
                           pane_id: str = "",
                           pane_snapshot: Optional[str] = None,
                           snapshot_is_window: bool = False,
                           snapshot_status: Optional[str] = None,
                           statusline: str = "") -> Dict[str, Any]:
    """One-shot progress nudge for an agent that looks fine but idles.

    Polls the live pane (tmux capture, or kitty RC for bare windows),
    enriches with `transcript` CLI history when resolvable, and asks the
    cheap one-shot classifier whether a continuation prompt would further
    progress. Automatic cycles send at most once per session per
    cooldown; explicit Alt+A single shots also bypass the pre-verdict
    activity holds (streaming/transcript/pane-velocity) — the trigger
    already stillness-verified idle/completed, and the verdict below
    re-checks running — but keep every other guard. Armed pending
    nudges bypass the cooldown only; their background sweep fire keeps
    the velocity holds. allow_completed
    (explicit Alt+A only) lets the verdict decide turn-complete panes
    instead of statically refusing; the running guard stays unless
    force (Alt+A x2) drafts a follow-up into the busy pane instead.
    Force skips debounces as well, but never the buffered-composer
    hold: operator text is still never mashed. enter=False types the prompt without
    submitting, so the user can review it in the pane before pressing
    Enter themselves.
    goal_wo binds a work order: its goal_eval verdict joins the
    verdict context (and the result) as goal context; an unevaluable
    goal degrades to no context, never a block.
    statusline is the Pixie line the trigger adopted for immediate
    confirm: when the composer still holds Pixie-only frames just
    before the send, they are cleared (Ctrl+U) first — one clear
    covers the adopted line and any sibling stack. Anything else in
    the composer — operator co-typed, harness redrew — keeps the
    buffered hold; operator text is never cleared blind.
    """
    statusline = (statusline or "").strip()
    now = int(time.time())
    # Surface-scoped record key: kitty RC pins and tmux pane ids scope
    # the surface exactly like the trigger pipeline key, so a send to
    # pane A never holds pane B. Coarse sock:session rows from before
    # scoping stay readable via the candidates fallback in the guard.
    # (Inline mirror of _pipeline_key: importing the trigger module
    # here would cycle — trigger already imports this nudge module.)
    key = f"{sock}:{sess}"
    try:
        if kitty_socket and (sess or "").startswith("kitty:"):
            key = f"{sock}:{sess}@{kitty_socket}"
        elif (pane_id or "") and not (sess or "").startswith("kitty:"):
            key = f"{sock}:{sess}:{pane_id}"
    except Exception:
        pass
    try:
        state = state_mod.get_auto_state()
    except Exception:
        state = {}
    state = state or {}
    pends = state.get("pending_nudges") or {}
    pending = pends.get(key) or pends.get(f"{sock}:{sess}") or {}
    try:
        pending_fresh = bool(pending) and (now - int(pending.get("armed_at", 0)) < state_mod.PENDING_NUDGE_TTL_SEC)
    except (TypeError, ValueError):
        pending_fresh = False
    if not (bypass_cooldown or pending_fresh):
        last = ((state.get("session_progress") or {}).get(key) or {}).get("last_progress_nudge", 0)
        try:
            if now - int(last) < PROGRESS_NUDGE_COOLDOWN_SEC:
                return {"nudged": False, "session": sess, "socket": sock,
                        "reason": "progress-nudge cooldown",
                        "status_nudge": (snapshot_status if snapshot_status is not None else ""),
                        "retry_in_sec": PROGRESS_NUDGE_COOLDOWN_SEC - (now - int(last))}
        except (TypeError, ValueError):
            pass

    # Multi-pane pin: when the caller did not pin a pane, prefer the
    # live agent pane — a bare-shell sibling shares the session and the
    # viewed window, so session-level reads/sends land in the shell.
    _pin = pane_id
    if pane_snapshot is not None:
        # Fused Alt+A path (WO-AUTO-015): the trigger already captured
        # and deghosted this exact text — reuse it verbatim so pipeline
        # status and nudge verdict can never classify different texts.
        pane_text, is_window, cap_err = pane_snapshot, snapshot_is_window, ""
    else:
        if not (_pin or "").startswith("%") and not base._is_remote_session(sess or "") \
                and not (sess or "").startswith("kitty:"):
            try:
                _pin = capture._agent_pane_id(sock, sess) or pane_id
            except Exception:
                _pin = pane_id
        pane_text, is_window, cap_err = capture._capture_agent_text(
            sock, sess, conv, allow_default=allow_default,
            kitty_socket=kitty_socket, pane_id=_pin)
        pane_id = _pin
    if cap_err:
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                             "outcome": "capture_error", "reason": cap_err})
        return {"nudged": False, "session": sess, "socket": sock,
                "reason": cap_err,
                "status_nudge": (snapshot_status if snapshot_status is not None else "")}
    # Ghost prefill is not a draft: a composer line the cursor never
    # left reads as the parked prompt it is, so the verdict below
    # judges real state instead of TUI suggestion text. (Skipped on
    # the fused path — the snapshot arrives already deghosted.)
    if pane_snapshot is None:
        pane_text = capture._deghost_pane_text(sock, sess, pane_text,
                                       kitty_socket=kitty_socket,
                                       allow_default=allow_default,
                                       conv=conv)
    # Pixie-heal (all legs): a composer holding nothing but Pixie
    # frames reads as the empty prompt it is — whether stranded by
    # a crash (background legs) or settled as a terminal hold frame
    # by the previous press and re-captured into this press's fused
    # snapshot (explicit trigger legs). The fused path used to skip
    # this ("adopt already collapsed the live composer"), but the
    # snapshot predates adopt: press 2's snapshot holds press 1's
    # settled frame, and without the heal press 2 wedges on
    # buffered_hold behind its own sibling. Operator text still
    # holds: only a Pixie-only tail heals, never a co-typed draft.
    # The rewrite rule lives in common.pixie; only the last-line
    # lookup stays here (classifier seam).
    try:
        s1 = base._system_one_lib()
        last_fn = getattr(s1, "last_meaningful_line", None) if s1 else None
        if last_fn is not None and _pixie_mod is not None:
            _last = (last_fn(pane_text) or "").strip()
            pane_text = "\n".join(_pixie_mod.heal_snapshot_lines(
                (pane_text or "").splitlines(), _last))
    except Exception:
        pass
    if verdict._pane_has_buffered_input(pane_text):
        # Real draft (cursor moved): hold deterministically — the
        # model must never get the chance to mash operator text.
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                             "outcome": "buffered_hold"})
        return {"nudged": False, "session": sess, "socket": sock,
                "reason": ("composer has unsubmitted input — "
                           "submit or clear it first"),
                "status_nudge": (snapshot_status if snapshot_status is not None else "")}

    # Pre-generation inhibit guard: skip LLM spend when the send would be
    # inhibited anyway (debounced, unreachable socket, stale target) or
    # when an x2 double-press races a just-completed generation.
    # Never spend on a second generative call when a prompt was dispatched
    # moments ago (< 4.0s) to this session — prevents double-gen waste on rapid Alt+A x2.
    if not dry_run and state_mod._session_nudged_recently(
            sess, cooldown_sec=4.0, sock=sock,
            ksock=kitty_socket or "", pane_id=pane_id or ""):
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                                   "outcome": "debounced_inhibit",
                                   "reason": "generation inhibited: prompted moments ago"})
        return {"nudged": False, "session": sess, "socket": sock,
                "reason": "debounced: already prompted moments ago (skipping redundant generation)",
                "status_nudge": (snapshot_status if snapshot_status is not None else "")}
    if not dry_run and not force and state_mod._session_nudged_recently(
            sess, sock=sock, ksock=kitty_socket or "",
            pane_id=pane_id or ""):
        return {"nudged": False, "session": sess, "socket": sock,
                "reason": "debounced (nudged moments ago)",
                "status_nudge": (snapshot_status if snapshot_status is not None else "")}
    if not dry_run and not is_window and not base._is_remote_session(sess):
        if not capture._find_socket_path(sock, allow_default=allow_default):
            if explicit_trigger:
                audit._audit_log("nudge", {"session": sess, "socket": sock,
                                     "outcome": "inhibited",
                                     "reason": "socket unavailable"})
            return {"nudged": False, "session": sess, "socket": sock,
                    "reason": "send inhibited: socket unavailable",
                    "status_nudge": (snapshot_status if snapshot_status is not None else "")}
        if not capture._tmux_target_verified(sock, sess):
            if explicit_trigger:
                audit._audit_log("nudge", {"session": sess, "socket": sock,
                                     "outcome": "inhibited",
                                     "reason": "target unverified"})
            return {"nudged": False, "session": sess, "socket": sock,
                    "reason": "send inhibited: target unverified",
                    "status_nudge": (snapshot_status if snapshot_status is not None else "")}
        if not force and not capture._session_has_harness(
                sock, sess, pane_id=pane_id):
            # Bare shell, no agent binary running: a live shell the
            # operator owns, not an idle agent. Hold before any
            # verdict LLM spend. Force (Alt+A x2) keeps the
            # operator's explicit override.
            audit._audit_log("nudge", {"session": sess, "socket": sock,
                                 "outcome": "inhibited",
                                 "reason": "no harness running in pane"})
            return {"nudged": False, "session": sess, "socket": sock,
                    "reason": "send inhibited: no agent harness running in pane",
                    "status_nudge": (snapshot_status if snapshot_status is not None else "")}

    # Surface level gate (background nudges only): explicit Alt+A
    # presses, armed pending nudges, and x2 force carry direct user
    # intent and bypass; purely background nudges need full auto.
    if not dry_run and not force and not explicit_trigger and not pending_fresh:
        try:
            _level = state_mod.effective_auto_level(
                sock, sess, kitty_socket=kitty_socket, state=state)
        except Exception:
            _level = state_mod.AUTO_LEVEL_AUTO
        if _level < state_mod.AUTO_LEVEL_AUTO:
            return {"nudged": False, "session": sess, "socket": sock,
                    "reason": (f"surface auto level is "
                               f"{state_mod.auto_level_name(_level)} "
                               "(background nudges need full auto)"),
                    "status_nudge": (snapshot_status if snapshot_status is not None else "")}

    excerpt = capture._fetch_transcript_excerpt(sess, conv)
    recency_note = capture._transcript_idle_note(conv)
    if recency_note:
        excerpt = f"{excerpt}\n{recency_note}" if excerpt else recency_note

    # Pre-verdict gates (background only): a pane that changed since
    # the last look, or a transcript updated moments ago, means the
    # agent holds control — hold the nudge without paying for a verdict
    # LLM call to rediscover it. Only changed-hash STREAMING gates
    # (delta_bytes present): first-sight and same-tick-hot reads carry
    # no velocity info, so they (like settled states) still proceed to
    # the verdict. Explicit Alt+A presses skip every hold below: the
    # trigger already stillness-verified idle/completed and the verdict
    # re-checks running, so holding here hard-blocks the instructed
    # second press of the completed two-press flow. Force (Alt+A x2)
    # skips them too.
    if not dry_run and not force and not explicit_trigger:
        try:
            act = base.analyze_pane_activity(sess, socket=sock, raw_text=pane_text) \
                if base.analyze_pane_activity else None
        except Exception:
            act = None
        if isinstance(act, dict) and act.get("state") == "STREAMING" \
                and not act.get("is_new") and "delta_bytes" in act:
            return {"nudged": False, "session": sess, "socket": sock,
                    "reason": "agent active (STREAMING)",
                    "status_nudge": (snapshot_status if snapshot_status is not None else "")}
        try:
            updated_ago = capture._transcript_updated_ago(conv)
        except Exception:
            updated_ago = None
        if updated_ago is not None and updated_ago < 30:
            return {"nudged": False, "session": sess, "socket": sock,
                    "reason": f"transcript active ({updated_ago}s ago)",
                    "status_nudge": (snapshot_status if snapshot_status is not None else "")}

        # Persistent velocity: one-shot invocations have a cold
        # in-memory tracker, so compare against the last observed pane
        # hash on disk — written by every observation, daemon or CLI. A
        # hash that changed within the last 120s means tokens flowed.
        # Watcher-normalized: raw session-clock ticks are churn, not work.
        try:
            cur_hash = _velocity_hash(pane_text)
            sprog = (state.get("session_progress") or {}).get(key) or {}
            prev_hash = sprog.get("last_pane_hash")
            prev_ts = int(sprog.get("last_pane_ts") or 0)
            if prev_hash and prev_hash != cur_hash \
                    and (now - prev_ts) < 120:
                return {"nudged": False, "session": sess, "socket": sock,
                        "reason": f"agent active (pane changed {now - prev_ts}s ago)",
                        "status_nudge": (snapshot_status if snapshot_status is not None else "")}
        except Exception:
            pass
    if not dry_run and not force:
        try:
            st = state_mod.get_auto_state() or {}
            sp = st.setdefault("session_progress", {}).setdefault(key, {})
            sp["last_pane_hash"] = _velocity_hash(pane_text)
            sp["last_pane_ts"] = int(time.time())
            state_mod.save_auto_state(st)
        except Exception:
            pass

    # Goal context: evaluated only when every hold gate passed (never
    # pay for a goal verdict on a nudge that would not send anyway).
    # Sticky binding: an explicit goal set earlier on this session
    # rides along even when this call carries none, so the verdict
    # model gets task language beyond the pane tail (the task-1
    # burn drafted git paraphrases because the session name was
    # its only task anchor).
    goal_state: Dict[str, Any] = {}
    _goal_id = (goal_wo or "").strip()
    if not _goal_id:
        try:
            _goal_id = state_mod.get_session_goal(sock, sess) or ""
        except Exception:
            _goal_id = ""
    if _goal_id:
        goal_state = state_mod._eval_goal_state(_goal_id, pipeline_fn=goal_eval_fn)
        if goal_state.get("verdict"):
            note = f"[goal {goal_state['wo']}: {goal_state['verdict']}]"
            excerpt = f"{excerpt}\n{note}" if excerpt else note
    goal_out = ({"wo": str(_goal_id).strip(),
                 "verdict": goal_state.get("verdict")}
                if _goal_id else None)

    # Explicit-verdict memo (operator presses only): a second Alt+A
    # on a pane whose digest already held within the TTL replays the
    # memoized hold instead of paying for a fresh model verdict —
    # unless the operator armed the idle override by pressing on this
    # exact pane before, in which case the second press drafts and
    # sends (the completed two-press flow, extended to idle holds).
    # Force (Alt+A x2) always re-verdicts; sweeps use their own
    # digest cache downstream and never touch the memo.
    memo_digest = ""
    override_fire = False
    if explicit_trigger and not force and not dry_run:
        try:
            memo_digest = verdict._verdict_digest(pane_text, excerpt)
            memo_hit = state_mod._explicit_memo_get(memo_digest)
        except Exception:
            memo_hit = None
        if memo_hit:
            fns = _idle_override_fns()
            armed = False
            if fns is not None:
                try:
                    pane_hash = fns["stable_override_fingerprint"](
                        pane_text or "")
                    armed = bool(fns["_progress_override_ready"](
                        pane_hash))
                    if armed:
                        fns["_progress_override_consume"](pane_hash)
                    else:
                        fns["_progress_override_arm"](pane_hash)
                except Exception:
                    armed = False
            # Check for operator insistence (Alt+A x2 during in-flight generation or double-tap)
            if not armed:
                try:
                    second_pressed = False
                    if fns is not None:
                        # Drain all session keys (not OR-short-circuit):
                        # leftovers must never convert a later press.
                        second_pressed = _take_hold_for_next_press(
                            fns, sock, sess, pane_text or "")
                    insisted = (
                        second_pressed
                        or (state_mod and (
                            state_mod._take_trigger_insistence(f"{sock}:{sess}")
                            or state_mod._busy_force_ready(f"{sock}:{sess}", now)
                        ))
                    )
                    if insisted:
                        armed = True
                        if fns is not None:
                            try:
                                fns["_progress_override_consume"](pane_hash)
                            except Exception:
                                pass
                except Exception:
                    pass
            if armed and fns is not None:
                # Second press on the armed pane: the operator insists
                # — draft the check-in and send it (one shot).
                # Drain any session marks too: they served their
                # purpose, and leftovers must never convert a later
                # press on a different pane.
                try:
                    _take_hold_for_next_press(
                        fns, sock, sess, pane_text or "")
                except Exception:
                    pass
                override_fire = True
            else:
                memo_reason = (memo_hit.get("reason") or "").strip() \
                    or "no prompt warranted"
                reason = (f"already checked moments ago — {memo_reason} "
                          "(press again to force)")
                try:
                    _mark_hold_for_next_press(
                        fns, sock, sess, pane_text or "")
                except Exception:
                    pass
                audit._audit_log("nudge", {"session": sess, "socket": sock,
                                     "outcome": "verdict_hold", "reason": reason,
                                     "model": memo_hit.get("model", ""),
                                     "memoized": True})
                res: Dict[str, Any] = {
                    "nudged": False, "session": sess, "socket": sock,
                    "reason": reason,
                    "status_nudge": (snapshot_status
                                     if snapshot_status is not None
                                     else ""),
                    "model": memo_hit.get("model", "")}
                if goal_out is not None:
                    res["goal"] = goal_out
                return res

    nudge_surface = f"tmux:{sock}/{sess}" if sock != "window" \
        else f"window:{window_id or sess}"
    if override_fire:
        # Idle-override second press: skip the judgment (press 1
        # already held) and draft the forced check-in directly.
        fns = _idle_override_fns()
        decision = _fire_idle_draft(
            fns, pane_text or "", excerpt or "",
            snapshot_status, harness=harness,
            surface=nudge_surface) if fns else {
                "needs_nudge": False,
                "reason": "override unavailable",
                "_override_draft": True}
        force = True
    else:
        goal_hint = ""
        try:
            if isinstance(goal_state, dict):
                gv = str(goal_state.get("verdict") or "").strip()
                if gv:
                    goal_hint = f"Work order {_goal_id}: {gv[:300]}".strip()
        except Exception:
            goal_hint = ""
        decision = verdict._idle_progress_decision(
            pane_text, excerpt,
            task_hint=goal_hint,
            recapture=lambda: capture._capture_agent_text(
                sock, sess, conv, allow_default=allow_default,
                pane_id=pane_id)[0],
            allow_completed=allow_completed,
            explicit_trigger=explicit_trigger,
            force=force,
            terminal_status=snapshot_status,
            harness=harness,
            surface=nudge_surface)
    if not decision.get("needs_nudge"):
        reason = decision.get("reason", "no nudge warranted")
        if reason == "worker still active" and not verdict._pane_shows_active_markers(pane_text):
            # No live rows: startup churn reads as starting, anything
            # else keeps the worker-active wording. (Buffered drafts
            # hold earlier, right after the ghost check.)
            if verdict._pane_looks_starting(pane_text):
                reason = ("agent starting up (pane too empty to judge) — "
                          "try again shortly")
        if decision.get("single_flight_hold") and explicit_trigger \
                and not force and not dry_run:
            # Overlap: a sibling verdict/draft is mid-flight on this
            # exact pane. Record the insistence (session-scoped) so
            # the sibling's hold converts to a force instead of
            # losing this press — a fast double-tap then yields one
            # send. Never queues: this press still returns now.
            try:
                fns = _idle_override_fns()
                if fns is not None:
                    fp = fns["stable_override_fingerprint"](
                        pane_text or "")
                    fns["_second_press_mark"](
                        _second_press_key(sock, sess, fp))
            except Exception:
                pass
            reason = f"{reason} (press again to force)"
        auto_fired = False
        draft_failed = False
        if (memo_digest and decision.get("model")
                and decision.get("terminal_status") != "completed"
                and not decision.get("single_flight_hold")
                and not decision.get("_override_draft")):
            # Memoize only model-backed holds on non-terminal panes:
            # deterministic fast paths (no model) and the completed
            # two-press arm ("press again to progress") must always
            # re-evaluate, a transient single-flight hold must never
            # outlive its lease, and a failed override draft keeps
            # the memo that armed it. Memoizing also arms the idle
            # override for this exact pane, so the next identical
            # press drafts and sends instead of replaying — and
            # takes a pending second press (an overlap recorded
            # above) to fire immediately, converting this hold.
            try:
                state_mod._explicit_memo_put(
                    memo_digest, reason, decision.get("model", ""))
            except Exception:
                pass
            try:
                fns = _idle_override_fns()
            except Exception:
                fns = None
            if fns is not None:
                try:
                    fp = fns["stable_override_fingerprint"](
                        pane_text or "")
                    fns["_progress_override_arm"](fp)
                    # Drain all session keys (not OR-short-circuit):
                    # leftovers must never convert a later press.
                    second_pressed = (
                        _take_hold_for_next_press(
                            fns, sock, sess, pane_text or "")
                        or state_mod._busy_force_ready(f"{sock}:{sess}", now)
                        or state_mod._take_trigger_insistence(f"{sock}:{sess}")
                    )
                    if second_pressed:
                        state_mod._consume_busy_force(f"{sock}:{sess}")
                        fns["_progress_override_consume"](fp)
                        decision = _fire_idle_draft(
                            fns, pane_text or "", excerpt or "",
                            snapshot_status, harness=harness,
                            surface=nudge_surface)
                        if decision.get("needs_nudge"):
                            auto_fired = True
                            force = True
                        else:
                            draft_failed = True
                            reason = decision.get("reason", reason)
                except Exception:
                    pass
            if not auto_fired and not draft_failed:
                if "press again" not in reason.lower():
                    reason = f"{reason} (press again to force)"
        if auto_fired:
            # Converted hold: fall through to the send path below
            # with the drafted check-in (operator-cleared).
            pass
        else:
            # Forced/dry-run holds record nothing: force goes
            # straight through (no later press to convert) and dry
            # runs must leave no trace.
            if not force and not dry_run:
                try:
                    _mark_hold_for_next_press(
                        _idle_override_fns(), sock, sess, pane_text or "")
                except Exception:
                    pass
            audit._audit_log("nudge", {"session": sess, "socket": sock,
                                 "outcome": "verdict_hold", "reason": reason,
                                 "model": decision.get("model", "")})
            res: Dict[str, Any] = {
                "nudged": False, "session": sess, "socket": sock,
                "reason": reason,
                "status_nudge": (snapshot_status
                                 if snapshot_status is not None
                                 else decision.get("terminal_status", "")),
                "model": decision.get("model", "")}
            if goal_out is not None:
                res["goal"] = goal_out
            return res

    # Flatten to one line: TUI composers submit on embedded newlines,
    # so a multi-line verdict prompt would split and partially submit.
    prompt_text = _single_line(str(decision.get("prompt") or ""))
    if not prompt_text:
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                             "outcome": "empty_prompt",
                             "model": decision.get("model", "")})
        res = {"nudged": False, "session": sess, "socket": sock,
               "reason": "empty nudge prompt",
               "status_nudge": (snapshot_status if snapshot_status is not None else "")}
        if goal_out is not None:
            res["goal"] = goal_out
        return res
    phash = interview._prompt_hash(sess, "progress", prompt_text, None)
    if not dry_run and not force and state_mod.check_prompt_debounce(phash):
        res = {"nudged": False, "session": sess, "socket": sock,
               "reason": "debounced (nudged moments ago)",
               "status_nudge": (snapshot_status if snapshot_status is not None else "")}
        if goal_out is not None:
            res["goal"] = goal_out
        return res
    if dry_run:
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                             "outcome": "dry_run",
                             "would_send": prompt_text,
                             "model": decision.get("model", "")})
        res = {"nudged": False, "dry_run": True, "session": sess, "socket": sock,
               "would_send": prompt_text, "reason": decision.get("reason", ""),
               "status_nudge": (snapshot_status if snapshot_status is not None else ""),
               "model": decision.get("model", "")}
        if goal_out is not None:
            res["goal"] = goal_out
        return res

    # Clear-before-send: the trigger's immediate-confirm frame(s)
    # are still in the composer. Re-read them now (the verdict took
    # seconds; the operator may have typed since, or a sibling press
    # may have stacked a second frame). Pixie-only tail → Ctrl+U it
    # away as its own send — one clear covers the adopted line plus
    # any stack — then the real prompt below lands in an empty
    # composer. Anything else → the buffered hold: operator text is
    # never cleared blind, and a co-typed line is their draft now.
    if statusline:
        try:
            import agent_auto_trigger as trigger_mod
            current = trigger_mod._read_statusline(
                sess, sock, conv, ksock=kitty_socket, pane_id=pane_id)
        except Exception:
            current = ""
        # If text is present in the composer and it is NOT Pixie-only,
        # hold deterministically: operator co-typed a draft.
        if current and not (_pixie_mod.is_pixie_only(current) if _pixie_mod is not None else False):
            audit._audit_log("nudge", {"session": sess, "socket": sock,
                                       "outcome": "buffered_hold"})
            res = {"nudged": False, "session": sess, "socket": sock,
                   "reason": ("composer has unsubmitted input — "
                              "submit or clear it first"),
                   "status_nudge": (snapshot_status if snapshot_status is not None else "")}
            if goal_out is not None:
                res["goal"] = goal_out
            return res
        # Statusline was established: clear our machine-owned statusline away
        # before sending so the prompt never concatenates onto [pixie:...].
        cleared = _clear_statusline(
            sess, sock, conv, window_id, is_window,
            allow_default, kitty_socket, pane_id)
        if not cleared:
            audit._audit_log("nudge", {"session": sess, "socket": sock,
                                       "outcome": "send_failed",
                                       "error": "statusline clear failed",
                                       "delivery": ""})
            res = {"nudged": False, "session": sess, "socket": sock,
                   "reason": "send failed: statusline clear failed",
                   "status_nudge": (snapshot_status if snapshot_status is not None else "")}
            if goal_out is not None:
                res["goal"] = goal_out
            return res
        time.sleep(0.05)

    err: Optional[str] = None
    dest = ""
    res_v: Dict[str, Any] = {}
    if is_window:
        lib = base._auto_lib()
        if lib is None:
            err = "auto drivers unavailable"
        else:
            is_kitty = (sess or "").startswith("kitty:")
            if is_kitty:
                target = sess
            else:
                target = _bare_window_target(sess, conv, window_id)
                if target is None:
                    err = "no addressable target (no conversation id or window id)"
                elif target.startswith("window:") and not force:
                    aligned = _window_focus_aligned(lib, window_id)
                    if aligned is not True:
                        err = (f"focus moved (cue-time window {window_id} "
                               f"no longer focused)" if aligned is False
                               else "focus unverifiable for bare window")
            if err is None:
                kw = {"socket_override": kitty_socket} if (is_kitty and kitty_socket) else {}

                def _send(t, k, _lib=lib, _kw=kw):
                    ok, d = _lib.send_keys_unified(
                        t, k, enter=enter, literal=True,
                        allow_focus=True, **_kw)
                    return ok, d

                def _verify(t, k, settle):
                    return _confirm_nudge_delivery(
                        is_window, conv, sock, sess, allow_default, k,
                        timeout=settle, kitty_socket=kitty_socket,
                        pane_id=pane_id)

                def _send_only(t, k):
                    ok, d = _send(t, k)
                    nonlocal dest
                    dest = d or ""
                    return ok

                def _send_step(keys, enter=False, literal=True):
                    try:
                        ko, _kd = lib.send_keys_unified(
                            target, keys, enter=enter, literal=literal,
                            allow_focus=True, **kw)
                    except Exception:
                        return False
                    return bool(ko)

                if enter:
                    _cd = _send_with_countdown(
                        _send_step,
                        lambda: _read_composer_tail(
                            is_window, conv, sock, sess,
                            allow_default, kitty_socket, pane_id),
                        prompt_text)
                    if _cd["sent"]:
                        res_v = {"sent": True, "attempts": 1,
                                 "outcome": "sent", "verified": True}
                    elif _cd["aborted"]:
                        err = ("interrupted: ticker cleared, "
                               "awaiting manual Enter")
                        res_v = {"sent": False, "attempts": 1,
                                 "outcome": "interrupted", "error": err}
                    else:
                        res_v = {"sent": False, "attempts": 1,
                                 "outcome": "send_failed",
                                 "error": _cd.get("error") or "send failed"}
                else:
                    res_v = send_verified(_send_only, target, prompt_text,
                                          verify_fn=_verify)
                if not res_v["sent"]:
                    err = res_v.get("error") or "send failed"
                    if res_v.get("outcome") == "unverified":
                        err = f"unverified: {err}"
    elif base._is_remote_session(sess):
        lib = base._auto_lib()
        if lib is None:
            err = "auto drivers unavailable"
        elif enter:
            _cd = _send_with_countdown(
                lambda k, enter=False, literal=True: bool(
                    _remote_send_step(lib, sess, k, enter, literal)),
                lambda: _read_composer_tail(
                    sess, sock, conv, window_id, is_window,
                    allow_default, kitty_socket, pane_id),
                prompt_text)
            if _cd["sent"]:
                dest = f"remote:{sess}"
            elif _cd["aborted"]:
                err = "interrupted: ticker cleared, awaiting manual Enter"
            else:
                err = _cd.get("error") or "send failed"
        else:
            try:
                ok, dest = lib.send_keys_unified(
                    sess, prompt_text, enter=enter, literal=True)
                if not ok:
                    err = dest or "send failed"
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:80]
    else:
        if enter:
            _cd = _send_with_countdown(
                lambda k, enter=False, literal=True: bool(
                    _tmux_send_step(sock, sess, pane_id, allow_default,
                                    k, enter, literal)),
                lambda: _read_composer_tail(
                    sess, sock, conv, window_id, is_window,
                    allow_default, kitty_socket, pane_id),
                prompt_text)
            if _cd["sent"]:
                dest = f"tmux:{sock}:{sess}"
            elif _cd["aborted"]:
                err = "interrupted: ticker cleared, awaiting manual Enter"
            else:
                err = _cd.get("error") or "send failed"
        else:
            try:
                if not capture.send_keys_to_session(sess, prompt_text, socket=sock,
                                           allow_default=allow_default,
                                           enter=enter, pane_id=pane_id):
                    err = "send failed"
                else:
                    dest = f"tmux:{sock}:{sess}"
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:80]
    if err and err.startswith("interrupted:"):
        # Operator typed during the countdown: ticker cleared, prompt
        # text left in the composer for their manual Enter. Not a
        # failure — no debounce (a re-press must work), no retry.
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                             "outcome": "interrupted", "delivery": dest,
                             "sent": prompt_text})
        res = {"nudged": False, "session": sess, "socket": sock,
               "reason": err, "delivery": dest,
               "status_nudge": (snapshot_status if snapshot_status is not None else "")}
        if goal_out is not None:
            res["goal"] = goal_out
        return res
    if err:
        outcome = ("unconfirmed" if err.startswith("unverified: ")
                   else "send_failed")
        if outcome == "unconfirmed":
            # Bytes left but the echo never confirmed: the text
            # probably landed, so mark the debounce — else the next
            # press re-fires into a pane that already holds the
            # prompt. Genuine send failures (transport returned
            # False) keep no debounce: nothing was delivered.
            try:
                state_mod.mark_prompt_debounced(phash, sess)
            except Exception:
                pass
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                             "outcome": outcome, "error": err,
                             "delivery": dest, "sent": prompt_text})
        res = {"nudged": False, "session": sess, "socket": sock,
               "reason": f"send failed: {err}", "delivery": dest,
               "status_nudge": (snapshot_status if snapshot_status is not None else ""),
               "verified": False if outcome == "unconfirmed" else None}
        if goal_out is not None:
            res["goal"] = goal_out
        return res

    if is_window and err is None and res_v.get("verified") is True:
        # Window leg already verified inside send_verified; skip the
        # duplicate 5s confirm poll (WO-AUTO-004).
        verified = True
    else:
        verified = _confirm_nudge_delivery(
            is_window, conv, sock, sess, allow_default, prompt_text,
            kitty_socket=kitty_socket, pane_id=pane_id)
    if verified is False:
        # Same assume-sent rule as the window leg above: the send
        # reported success, so the debounce marks even though the
        # outcome stays unconfirmed (nudged False).
        try:
            state_mod.mark_prompt_debounced(phash, sess)
        except Exception:
            pass
        audit._audit_log("nudge", {"session": sess, "socket": sock,
                             "outcome": "unconfirmed", "delivery": dest,
                             "sent": prompt_text})
        res = {"nudged": False, "session": sess, "socket": sock,
               "reason": "sent but unconfirmed in pane", "delivery": dest,
               "status_nudge": (snapshot_status if snapshot_status is not None else ""),
               "verified": False}
        if goal_out is not None:
            res["goal"] = goal_out
        return res

    try:
        state_mod.mark_prompt_debounced(phash, sess)
        st = state_mod.get_auto_state()
        prog = st.setdefault("session_progress", {}).setdefault(key, {})
        prog["last_progress_nudge"] = now
        if isinstance(st.get("pending_nudges"), dict):
            st["pending_nudges"].pop(key, None)
        st["last_action"] = f"progress_nudge_{sess}"
        st.setdefault("history", []).append({
            "action": "progress_nudge", "session": sess, "socket": sock,
            "sent": prompt_text[:80], "enter": enter, "timestamp": now,
            # Spend attribution (WO-AUTO-006): which model produced
            # the verdict behind this nudge ("" = deterministic path).
            "verdict_model": decision.get("model", "") or "",
            "verdict_cached": bool(decision.get("cached", False)),
        })
        st["history"] = st["history"][-50:]
        state_mod.save_auto_state(st)
    except Exception:
        pass
    res = {"nudged": True, "session": sess, "socket": sock,
           "sent": prompt_text, "reason": decision.get("reason", ""),
           "model": decision.get("model", ""), "delivery": dest,
           "verified": verified,
           "status_nudge": (snapshot_status
                            if snapshot_status is not None
                            else decision.get("terminal_status", "")),
           "enter": enter}
    if goal_out is not None:
        res["goal"] = goal_out
    _trace = _trace_ctx(pane_text, excerpt, decision)
    _trace.update({"session": sess, "socket": sock,
                   "outcome": "injected", "sent": prompt_text,
                   "delivery": dest, "verified": verified,
                   "enter": bool(enter),
                   "model": decision.get("model", "")})
    audit._audit_log("nudge", _trace)
    return res
