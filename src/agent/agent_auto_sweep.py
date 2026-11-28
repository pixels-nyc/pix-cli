#!/usr/bin/env python3
"""agent_auto_sweep.py — Rescue, sweeps, follow daemon, armed-nudge firing.

Stuck-pane rescue, the auto sweep loop, follow-focus daemon lifecycle,
and armed-nudge firing. Top-level consumer: may import every sibling
(nothing imports sweep except the facade). Re-exported through the
agent_auto facade.
"""

import os
import re
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_audit as audit
import agent_auto_state as state_mod
import agent_auto_capture as capture
import agent_auto_verdict as verdict_mod
import agent_auto_cue as cue_mod
import agent_auto_interview as interview
import agent_auto_workers as workers
import agent_auto_nudge as nudge_mod


FOLLOW_DAEMON_PID_FILE = os.path.join(base.PIXOS_CONFIG_DIR, "agent_follow_focus.pid")

def is_follow_daemon_running() -> bool:
    """Check if the follow focus event-stream listener is active."""
    if not os.path.exists(FOLLOW_DAEMON_PID_FILE):
        return False
    try:
        with open(FOLLOW_DAEMON_PID_FILE, "r") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False

def ensure_follow_focus_daemon() -> None:
    """Start the follow focus background listener if not already running."""
    if is_follow_daemon_running():
        return
    # Spawn entry stays the agent_auto facade (it owns the
    # __main__/--follow-daemon CLI), not this module.
    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "agent_auto.py")
    try:
        proc = subprocess.Popen(
            [sys.executable, script_path, "--follow-daemon"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        try:
            state_mod._ensure_state_dir()
            with open(FOLLOW_DAEMON_PID_FILE, "w") as f:
                f.write(str(proc.pid))
        except OSError:
            pass
    except Exception:
        pass

def stop_follow_focus_daemon() -> None:
    """Stop the follow focus background listener."""
    if not os.path.exists(FOLLOW_DAEMON_PID_FILE):
        return
    try:
        with open(FOLLOW_DAEMON_PID_FILE, "r") as f:
            pid = int(f.read().strip())
        os.kill(pid, signal.SIGTERM)
    except Exception:
        pass
    try:
        os.remove(FOLLOW_DAEMON_PID_FILE)
    except OSError:
        pass

def set_follow_focus(enabled: bool) -> Dict[str, Any]:
    """Enable or disable Auto-Follow Focus mode."""
    state = state_mod.get_auto_state()
    state["follow_focus"] = bool(enabled)
    state["last_action"] = f"follow_focus_{'enabled' if enabled else 'disabled'}"
    state_mod.save_auto_state(state)
    if enabled:
        ensure_follow_focus_daemon()
        cue_mod.cue_active_agent()
    else:
        stop_follow_focus_daemon()
    return state

def toggle_follow_focus() -> Dict[str, Any]:
    """Toggle Auto-Follow Focus mode on or off."""
    state = state_mod.get_auto_state()
    return set_follow_focus(not state.get("follow_focus", False))

RESCUE_DEFAULT_IDLE_MIN = 5

def find_stuck_panes(idle_minutes: int = RESCUE_DEFAULT_IDLE_MIN,
                     _scan=None, allow_default: bool = False):
    """Terminals waiting on interviews + frozen agent panes.

    Interview kind: a parsed prompt is showing. Frozen kind: an agent
    binary is in the pane foreground but nothing was emitted for longer
    than idle_minutes (tmux session activity). Plain shells and fresh
    panes are never flagged. _scan injects enumeration for tests.
    allow_default admits the default socket (focused rescue only).
    """
    try:
        idle_min = max(1, int(idle_minutes))
    except (TypeError, ValueError):
        idle_min = RESCUE_DEFAULT_IDLE_MIN
    stuck = []
    now = time.time()
    try:
        panes = _scan() if _scan else capture._scan_tmux_panes(
            allow_default=allow_default)
    except Exception:
        return []
    for p in panes or []:
        if not isinstance(p, dict) or not p.get("session"):
            continue
        text = p.get("pane_text") or ""
        prompt = None
        if base.parse_pane_prompt and text.strip():
            try:
                prompt = base.parse_pane_prompt(text)
            except Exception:
                prompt = None
        if prompt:
            stuck.append({
                "socket": p.get("socket", "agy"),
                "session": p["session"],
                "kind": "interview",
                "prompt": prompt,
                "harness": cue_mod._pane_harness(p.get("current_cmd"),
                                         p.get("start_cmd")),
                "tail": text[-800:],
            })
            continue
        try:
            activity = int(p.get("activity") or 0)
        except (TypeError, ValueError):
            activity = 0
        if activity <= 0 or now - activity < idle_min * 60:
            continue
        harness = cue_mod._pane_harness(p.get("current_cmd"), p.get("start_cmd"))
        if not harness:
            continue
        stuck.append({
            "socket": p.get("socket", "agy"),
            "session": p["session"],
            "kind": "frozen",
            "harness": harness,
            "idle_for": int(now - activity),
            "tail": text[-800:],
        })
    return stuck

WINDOW_PROCEED_TEXT = "proceed"

WINDOW_FOCUS_SETTLE_SEC = 0.4

WINDOW_ERROR_RE = re.compile(
    r"server_error|failed to generate|model failed|overloaded"
    r"|rate[\s_-]*limit|context[\s_-]*length|timed out"
    r"|connection (reset|refused)",
    re.IGNORECASE)

def _delivery_label(dest: str) -> str:
    """Short human label for a unified-driver dest string."""
    d = dest or ""
    if d.startswith("kitty:"):
        return "kitty RC"
    if d.endswith(":focused"):
        return "focused-type"
    if d.startswith("niri:window:"):
        return "focus+type"
    if d.startswith("tmux:"):
        return "tmux"
    return "drivers"

def _window_proceed_send(prompt: Optional[Dict[str, Any]],
                         verdict: Dict[str, Any],
                         harness: Optional[str] = None):
    """Compute the (keys, enter, literal, sent_label) a window proceed
    should deliver for a parsed prompt (or bare-pane retry)."""
    if not prompt:
        return WINDOW_PROCEED_TEXT, True, True, WINDOW_PROCEED_TEXT
    ptype = prompt.get("prompt_type")
    options = prompt.get("options") or []
    if ptype == "choice" and options:
        key = verdict.get("choice_key")
        valid = {str(o.get("key", "")) for o in options}
        if key not in valid:
            key = str(options[0].get("key", "1"))
        return str(key), True, True, str(key)
    if ptype == "confirm":
        key = verdict.get("choice_key")
        key = key if key in ("y", "n") else "y"
        return str(key), True, True, str(key)
    question = prompt.get("question", "") or ""
    if "/grill-me" in question.lower() or "command" in question.lower():
        cmd = cue_mod.grill_command_for(harness)
        return cmd, True, True, cmd
    return ["Enter"], False, False, "<Enter>"

def _type_proceed_into_window(window_id,
                              conv: Optional[str] = None
                              ) -> Tuple[Optional[str], str]:
    """Deliver 'proceed' + Enter to a Niri window via the auto unified
    drivers (kitty RC when available, else focused-window typing).
    Addresses the agent by conversation id when known (PID-exact
    surface match) instead of the Niri window id, which lives in a
    different namespace than kitty window ids. Returns (error,
    delivery_dest); error is None on success. Focus must land on the
    target (niri applies focus asynchronously, especially across
    workspaces, so landing is retried briefly) and then hold through
    the settle — a single check can land between the user's own window
    switches and hit a window that merely flashed through focus."""
    try:
        r = subprocess.run(
            ["niri", "msg", "action", "focus-window",
             "--id", str(window_id)],
            capture_output=True, timeout=3)
        if r.returncode != 0:
            return "focus failed", ""
    except FileNotFoundError:
        return "niri not installed", ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"[:80], ""

    def _focus_holds() -> bool:
        try:
            cur = cue_mod.get_focused_niri_window() or {}
            return str(cur.get("id")) == str(window_id)
        except Exception:
            return False

    landed = False
    for _ in range(10):
        if _focus_holds():
            landed = True
            break
        try:
            time.sleep(0.1)
        except Exception:
            pass
    if not landed:
        return "focus moved away — aborted", ""
    try:
        time.sleep(max(0.0, float(WINDOW_FOCUS_SETTLE_SEC)))
    except Exception:
        pass
    if not _focus_holds():
        return "focus moved away — aborted", ""
    lib = base._auto_lib()
    if lib is None:
        return "auto drivers unavailable", ""
    target = f"agent:{conv}" if (conv or "").strip() else f"window:{window_id}"
    try:
        ok, dest = lib.send_keys_unified(
            target, WINDOW_PROCEED_TEXT,
            enter=True, literal=True, allow_focus=True)
    except Exception as e:
        return f"{type(e).__name__}: {e}"[:80], ""
    if not ok:
        return dest or "send failed", dest or ""
    return None, dest or ""

def _rescue_window_agent(focused: Dict[str, Any], dry_run: bool,
                         out: Dict[str, Any]) -> Dict[str, Any]:
    """Non-tmux agent window (bare kitty etc): read its buffer via kitty
    RC when available and run the classifier verdict (proceed/grill/
    hold) with unified-driver delivery; otherwise blind-proceed after
    verifying an agent binary under the window PID."""
    wid = focused.get("window_id")
    binary = (cue_mod._window_agent_binary(focused.get("pid"))
              if focused.get("pid") else "")
    if not wid or not binary:
        out["summary"] = ("Focused window has no verified agent process "
                          "— nothing sent")
        if not dry_run:
            audit._notify_summary("Agent rescue", out["summary"])
        return out
    conv = focused.get("conversation_id", "") or ""
    harness = focused.get("harness", "") or ""
    sess = focused.get("session", "")
    sock = focused.get("socket", "agy")
    if not dry_run:
        try:
            _level = state_mod.effective_auto_level(
                sock, sess, kitty_socket=focused.get("kitty_socket"))
        except Exception:
            _level = state_mod.AUTO_LEVEL_AUTO
        if _level < state_mod.AUTO_LEVEL_AUTO:
            out["held"].append({"session": sess, "socket": sock,
                                "window_id": wid, "kind": "window",
                                "reason": "surface_auto_level"})
            out["summary"] = (
                f"Window {wid} held — surface auto level is "
                f"{state_mod.auto_level_name(_level)}")
            audit._notify_summary("Agent rescue", out["summary"])
            return out

    def _save(extra: Dict[str, Any]) -> None:
        try:
            state = state_mod.get_auto_state()
            state["last_action"] = "rescue_1_window"
            rec_h = {"action": "rescue_window", "window_id": wid,
                     "agent_binary": binary,
                     "timestamp": out["timestamp"]}
            rec_h.update(extra)
            state.setdefault("history", []).append(rec_h)
            state["history"] = state["history"][-50:]
            state_mod.save_auto_state(state)
        except Exception:
            pass

    def _blind() -> Dict[str, Any]:
        rec = {"session": sess, "socket": sock,
               "window_id": wid, "pid": focused.get("pid"),
               "sent": WINDOW_PROCEED_TEXT, "verdict": "window-proceed",
               "agent_binary": binary, "blind": True, "dry_run": dry_run,
               "timestamp": out["timestamp"]}
        if not dry_run:
            err, dest = _type_proceed_into_window(wid, conv)
            if err:
                rec["error"] = err
                rec["delivery"] = dest
                out["skipped"].append(rec)
                out["summary"] = f"Could not type into window {wid}: {err}"
                audit._notify_summary("Agent rescue", out["summary"])
                return out
            rec["delivery"] = dest
            _save({"sent": WINDOW_PROCEED_TEXT, "blind": True})
        out["nudged"].append(rec)
        if dry_run:
            out["summary"] = (f"[dry-run] would type 'proceed' into window "
                              f"{wid} ({binary})")
        else:
            out["summary"] = (f"1 pane: typed 'proceed' into window {wid} "
                              f"({binary}, via "
                              f"{_delivery_label(rec.get('delivery', ''))}, "
                              "blind — no text access)")
            audit._notify_summary("Agent rescue", out["summary"])
        return out

    text = capture._capture_window_text(conv)
    if not text.strip():
        return _blind()
    prompt = None
    if base.parse_pane_prompt:
        try:
            prompt = base.parse_pane_prompt(text)
        except Exception:
            prompt = None
    if prompt:
        kind = "interview"
        ptype = prompt.get("prompt_type")
        question = prompt.get("question", "") or ""
        options = prompt.get("options")
    else:
        recent = "\n".join(text.strip().splitlines()[-15:])
        kind = "error" if WINDOW_ERROR_RE.search(recent) else "frozen"
        ptype, question, options = kind, "", None
    # Pre-generation gate: skip the verdict LLM call when the send
    # would be debounce-inhibited (mirrors the post-verdict check).
    if not dry_run and state_mod._session_nudged_recently(sess):
        out["skipped"].append({"session": sess, "window_id": wid,
                               "reason": "debounced"})
        out["summary"] = (f"Window {wid} already answered recently — skipped")
        audit._notify_summary("Agent rescue", out["summary"])
        return out
    try:
        verdict = interview.rescue_verdict(
            ptype, question, options, text[-800:], harness or None)
    except Exception:
        verdict = None
    if verdict is None:
        return _blind()
    action = verdict.get("action", "hold")
    try:
        conf = float(verdict.get("confidence") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    if action == "hold":
        out["held"].append({
            "session": sess, "socket": sock, "window_id": wid,
            "kind": kind, "confidence": conf,
            "model": verdict.get("model", ""),
        })
        out["summary"] = (f"1 pane: held window {wid} for review "
                          f"({binary}, {kind}, conf {conf:.2f})")
        if not dry_run:
            audit._notify_summary("Agent rescue", out["summary"])
        return out
    if action == "grill":
        cmd = cue_mod.grill_command_for(harness or None)
        keys, enter, literal, sent = cmd, True, True, cmd
        bucket = "grilled"
    else:
        keys, enter, literal, sent = _window_proceed_send(
            prompt, verdict, harness or None)
        bucket = "nudged"
    sig = question or sent
    phash = interview._prompt_hash(sess, kind, sig, options if prompt else None)
    if not dry_run and state_mod.check_prompt_debounce(phash):
        out["skipped"].append({"session": sess, "window_id": wid,
                               "reason": "debounced"})
        out["summary"] = (f"Window {wid} already answered recently — skipped")
        audit._notify_summary("Agent rescue", out["summary"])
        return out
    rec = {"session": sess, "socket": sock,
           "window_id": wid, "pid": focused.get("pid"),
           "kind": kind, "sent": sent, "verdict": action,
           "confidence": conf, "agent_binary": binary,
           "blind": False, "dry_run": dry_run,
           "timestamp": out["timestamp"]}
    if bucket == "grilled":
        rec["grill_command"] = sent
        rec["harness"] = harness or None
    if not dry_run:
        lib = base._auto_lib()
        err, dest = "", ""
        if lib is None:
            err = "auto drivers unavailable"
        else:
            try:
                ok, dest = lib.send_keys_unified(
                    f"agent:{conv}", keys, enter=enter, literal=literal,
                    allow_focus=True)
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:80]
            if not err and not ok:
                err = dest or "send failed"
        if err:
            rec["error"] = err
            rec["delivery"] = dest
            out["skipped"].append(rec)
            out["summary"] = f"Could not type into window {wid}: {err}"
            audit._notify_summary("Agent rescue", out["summary"])
            return out
        rec["delivery"] = dest
        state_mod.mark_prompt_debounced(phash, sess)
        _save({"sent": sent, "kind": kind, "verdict": action})
    out[bucket].append(rec)
    via = _delivery_label(rec.get("delivery", ""))
    if dry_run:
        out["summary"] = (f"[dry-run] would type '{sent}' into window "
                          f"{wid} ({kind}→{action})")
    else:
        verb = "grilled" if bucket == "grilled" else f"typed '{sent}' into"
        out["summary"] = (f"1 pane: {verb} window {wid} "
                          f"({binary}, {kind}→{action} via {via})")
        audit._notify_summary("Agent rescue", out["summary"])
    return out

def _fire_armed_nudges(dry_run: bool = False) -> List[Dict[str, Any]]:
    """Fire armed prompt triggers whose agent reached a proper idle time.

    Called from the sweep loop (auto-gated like everything else there).
    Never raises; drops expired entries and disarms completed agents.
    """
    fired: List[Dict[str, Any]] = []
    try:
        state = state_mod.get_auto_state()
    except Exception:
        return fired
    pendings = dict(state.get("pending_nudges") or {})
    if not pendings:
        return fired
    now = int(time.time())
    drop_keys = set()
    for key, pend in pendings.items():
        pend = pend or {}
        try:
            age = now - int(pend.get("armed_at", 0))
        except (TypeError, ValueError):
            age = state_mod.PENDING_NUDGE_TTL_SEC + 1
        if age > state_mod.PENDING_NUDGE_TTL_SEC:
            drop_keys.add(key)
            continue
        sess = pend.get("session", "")
        sock = pend.get("socket", "agy")
        conv = pend.get("conv", "") or ""
        ksock = pend.get("kitty_socket") or None
        ppane = pend.get("pane_id", "") or ""
        if not sess:
            drop_keys.add(key)
            continue
        # Explicit provenance survives arming: an Alt+A-armed default
        # session may fire from the sweep loop (still idle-checked and
        # harness re-verified at fire time). The armed pane_id pins the
        # re-capture and re-send to the cue-time pane: without it a
        # view-switch between arm and fire reroutes both to the newly
        # viewed pane.
        allow = bool(pend.get("explicit", False))
        # Multi-pane pin: same bare-shell-sibling rule as the nudge —
        # resolve the live agent pane when the arm did not pin one.
        _ppin = ppane
        if not (_ppin or "").startswith("%"):
            try:
                _ppin = capture._agent_pane_id(sock, sess) or ppane
            except Exception:
                _ppin = ppane
        try:
            pane_text, _is_win, cap_err = capture._capture_agent_text(
                sock, sess, conv, allow_default=allow,
                kitty_socket=ksock, pane_id=_ppin)
        except Exception:
            continue
        if cap_err:
            continue
        status = verdict_mod.normalize_forwardable_status(
            verdict_mod._terminal_status(
                pane_text,
                recapture=lambda: capture._capture_agent_text(
                    sock, sess, conv, allow_default=allow,
                    kitty_socket=ksock, pane_id=_ppin)[0]))
        if status == "completed":
            drop_keys.add(key)
            fired.append({"session": sess, "socket": sock, "disarmed": True,
                          "reason": "task completed"})
            continue
        if status != "idle" and status != "incomplete":
            continue
        try:
            res = nudge_mod.maybe_nudge_idle_agent(
                sess, sock, harness=pend.get("harness"),
                conv=conv, window_id=pend.get("window_id"),
                dry_run=dry_run, allow_default=allow,
                kitty_socket=ksock, pane_id=_ppin)
        except Exception:
            continue
        if res.get("nudged"):
            drop_keys.add(key)
            fired.append({"action": "progress_nudge", **res})
            if not dry_run:
                audit._notify_summary("Prompt Trigger",
                                f"Armed prompt injected → {sess}")
        elif res.get("would_send"):
            fired.append({"action": "progress_nudge", **res})
    if drop_keys and not dry_run:
        try:
            st = state_mod.get_auto_state()
            if isinstance(st.get("pending_nudges"), dict):
                for key in drop_keys:
                    st["pending_nudges"].pop(key, None)
                state_mod.save_auto_state(st)
        except Exception:
            pass
    return fired

def rescue_stuck_panes(idle_minutes: int = RESCUE_DEFAULT_IDLE_MIN,
                       dry_run: bool = False,
                       only_focused: bool = False) -> Dict[str, Any]:
    """Per-pane rescue-all: global Agent Auto gate, then one classifier
    verdict (proceed/grill/hold) per stuck pane. proceed answers the
    pane's prompt via full policy (or nudges a frozen pane), grill
    injects the per-harness interview command, hold injects nothing.
    Classifier unavailable -> legacy fallback (v1 behavior). At most
    one summary notification. only_focused cues the agent in the
    focused window first and evaluates just that session."""
    try:
        state = state_mod.get_auto_state()
    except Exception:
        state = {}
    state = state or {}
    out: Dict[str, Any] = {
        "advanced": [], "grilled": [], "nudged": [], "held": [],
        "interjected": [], "skipped": [],
        "dry_run": dry_run,
        "timestamp": int(time.time()),
    }
    if not state.get("enabled", False):
        out["gated"] = True
        out["summary"] = "Agent Auto is OFF — rescue skipped"
        if not dry_run:
            audit._notify_summary("Agent rescue",
                            "Agent Auto is OFF — toggle Auto on to rescue")
        return out
    strategy = state.get("interview_strategy", "recommended")
    focused = None
    if only_focused:
        try:
            cue = cue_mod.cue_active_agent()
        except Exception:
            cue = {}
        cued = (cue or {}).get("cued_agent") or {}
        if not (cue or {}).get("success") or not cued.get("session"):
            out["summary"] = "No agent in focused window — nothing rescued"
            if not dry_run:
                audit._notify_summary("Agent rescue", out["summary"])
            return out
        focused = {"session": cued.get("session"),
                   "socket": cued.get("socket", "agy"),
                   "window_id": cued.get("window_id"),
                   "kitty_socket": cued.get("kitty_socket") or None,
                   "pid": cued.get("pid"),
                   "title": cued.get("title", ""),
                   "conversation_id": cued.get("conversation_id", ""),
                   "harness": cued.get("harness", "")}
        out["focused"] = focused

    def _inject(sess: str, sock: str, keys: str) -> Optional[str]:
        # Rescue injections are level-2 actions (same class as the
        # interview legs): approvals-only surfaces hold here.
        if not dry_run:
            try:
                _level = state_mod.effective_auto_level(sock, sess)
            except Exception:
                _level = state_mod.AUTO_LEVEL_AUTO
            if _level < state_mod.AUTO_LEVEL_AUTO:
                return (f"surface auto level is "
                        f"{state_mod.auto_level_name(_level)} — held")
        try:
            if not capture.send_keys_to_session(sess, keys, socket=sock,
                                        allow_default=only_focused):
                return "send failed"
        except Exception as e:
            return f"{type(e).__name__}: {e}"[:120]
        return None

    def _legacy(s: Dict[str, Any]) -> None:
        sess, sock = s["session"], s.get("socket", "agy")
        if s["kind"] == "interview":
            try:
                act = interview.advance_interview_or_prompt(
                    sess, socket=sock, strategy=strategy,
                    dry_run=dry_run, quiet=True,
                    allow_default=only_focused)
            except Exception:
                act = None
            if act is None:
                out["skipped"].append({"session": sess, "reason": "quiet"})
            elif act.get("action") == "interject":
                out["interjected"].append(sess)
            else:
                out["advanced"].append(act)
            return
        cmd = cue_mod.grill_command_for(s.get("harness"))
        rec = {"session": sess, "socket": sock, "grill_command": cmd,
               "harness": s.get("harness"), "dry_run": dry_run,
               "verdict": "legacy",
               "timestamp": out["timestamp"]}
        if not dry_run:
            err = _inject(sess, sock, f"{cmd}\n")
            if err:
                rec["error"] = err
                out["skipped"].append(rec)
                return
        out["grilled"].append(rec)

    stuck = find_stuck_panes(idle_minutes, allow_default=only_focused)
    if focused:
        exact = [s for s in stuck
                 if s["session"] == focused["session"]
                 and s.get("socket", "agy") == focused["socket"]]
        sess_only = [s for s in stuck
                     if s["session"] == focused["session"]]
        stuck = exact or sess_only
        if not stuck:
            if (focused.get("window_id")
                    and not capture._tmux_session_exists_anywhere(
                        focused["session"], allow_default=only_focused)):
                return _rescue_window_agent(focused, dry_run, out)
            cleared = False
            if not dry_run:
                try:
                    pending = (state_mod.get_auto_state().get("last_interject")
                               or {})
                    if (pending.get("session") == focused["session"]
                            and not pending.get("acked")):
                        cleared = bool(interview.ack_interject())
                except Exception:
                    cleared = False
            # Not stuck — but an idle agent may still be parked mid-task.
            # Ask the cheap one-shot progress verdict whether a single
            # continuation prompt would further it (cooldown-guarded).
            try:
                nudge = nudge_mod.maybe_nudge_idle_agent(
                    focused["session"], focused.get("socket", "agy"),
                    harness=focused.get("harness"),
                    conv=focused.get("conversation_id", "") or "",
                    window_id=focused.get("window_id"),
                    kitty_socket=focused.get("kitty_socket"),
                    dry_run=dry_run, allow_default=only_focused)
            except Exception as e:
                nudge = {"nudged": False,
                         "reason": f"nudge failed: {type(e).__name__}"[:80]}
            out["progress_nudge"] = {
                k: nudge.get(k) for k in
                ("nudged", "reason", "sent", "would_send", "model",
                 "delivery", "retry_in_sec") if nudge.get(k) is not None
            }
            suffix = "; cleared stale input request" if cleared else ""
            if nudge.get("nudged"):
                out["nudged"].append({
                    "session": focused["session"],
                    "socket": focused.get("socket", "agy"),
                    "sent": nudge.get("sent", ""),
                    "verdict": "progress",
                    "model": nudge.get("model", ""),
                    "delivery": nudge.get("delivery", ""),
                    "timestamp": out["timestamp"],
                })
                suffix += "; progress-nudged"
            elif dry_run and nudge.get("would_send"):
                suffix += "; would progress-nudge"
            elif nudge.get("reason"):
                suffix += f"; no nudge ({nudge['reason']})"
            out["summary"] = (f"Focused agent '{focused['session']}' "
                              "looks fine — nothing stuck" + suffix)
            out["acked_stale"] = cleared
            if not dry_run:
                audit._notify_summary("Agent rescue", out["summary"])
            return out
    for s in stuck:
        sess, sock = s["session"], s.get("socket", "agy")
        kind = s["kind"]
        prompt = s.get("prompt") or {}
        try:
            verdict = interview.rescue_verdict(
                prompt.get("prompt_type") if kind == "interview" else None,
                prompt.get("question", "") if kind == "interview" else "",
                prompt.get("options") if kind == "interview" else None,
                s.get("tail", "") or "",
                s.get("harness"))
        except Exception:
            verdict = None
        if verdict is None:
            _legacy(s)
            continue
        action = verdict.get("action", "hold")
        if dry_run:
            rec = {"session": sess, "socket": sock, "kind": kind,
                   "verdict": action,
                   "confidence": verdict.get("confidence"),
                   "choice_key": verdict.get("choice_key")}
            if action == "hold":
                out["held"].append(rec)
            elif action == "grill":
                rec["grill_command"] = cue_mod.grill_command_for(s.get("harness"))
                out["grilled"].append(rec)
            else:
                out["advanced"].append(rec)
            continue
        if action == "hold":
            out["held"].append({
                "session": sess, "socket": sock, "kind": kind,
                "confidence": verdict.get("confidence"),
                "model": verdict.get("model", ""),
            })
            continue
        if action == "grill":
            cmd = cue_mod.grill_command_for(s.get("harness"))
            rec = {"session": sess, "socket": sock, "grill_command": cmd,
                   "harness": s.get("harness"), "dry_run": dry_run,
                   "verdict": action,
                   "timestamp": out["timestamp"]}
            err = _inject(sess, sock, f"{cmd}\n")
            if err:
                rec["error"] = err
                out["skipped"].append(rec)
                continue
            out["grilled"].append(rec)
            continue
        if kind == "frozen":
            err = _inject(sess, sock, "\n")
            if err:
                out["skipped"].append({"session": sess, "error": err})
                continue
            out["nudged"].append({"session": sess, "socket": sock,
                                 "sent": "\\n", "verdict": action})
            continue
        try:
            act = interview.advance_interview_chain(
                sess, socket=sock, strategy=strategy,
                prepick=verdict.get("choice_key"),
                dry_run=dry_run, quiet=True,
                allow_default=only_focused)
        except Exception:
            act = None
        if act is None:
            out["skipped"].append({"session": sess, "reason": "quiet"})
        elif act.get("action") == "interject":
            out["interjected"].append(sess)
        else:
            out["advanced"].append(act)
    total = (len(out["advanced"]) + len(out["grilled"]) +
             len(out["nudged"]) + len(out["interjected"]) +
             len(out["held"]))
    if not dry_run:
        try:
            state = state_mod.get_auto_state()
            state["last_action"] = f"rescue_{total}_panes"
            state.setdefault("history", []).append({
                "action": "rescue",
                "advanced": len(out["advanced"]),
                "grilled": len(out["grilled"]),
                "nudged": len(out["nudged"]),
                "interjected": len(out["interjected"]),
                "held": len(out["held"]),
                "timestamp": out["timestamp"],
            })
            state["history"] = state["history"][-50:]
            state_mod.save_auto_state(state)
        except Exception:
            pass
    if total and not dry_run:
        parts = []
        if out["advanced"]:
            parts.append(f"{len(out['advanced'])} advanced")
        if out["grilled"]:
            parts.append(f"{len(out['grilled'])} grilled")
        if out["nudged"]:
            parts.append(f"{len(out['nudged'])} nudged")
        if out["interjected"]:
            parts.append(f"{len(out['interjected'])} need you")
        if out["held"]:
            parts.append(f"{len(out['held'])} held")
        audit._notify_summary("Agent rescue", ", ".join(parts))
    noun = "pane" if total == 1 else "panes"
    out["summary"] = (f"{total} {noun}: {len(out['advanced'])} advanced, "
                      f"{len(out['grilled'])} grilled, "
                      f"{len(out['nudged'])} nudged, "
                      f"{len(out['interjected'])} need you, "
                      f"{len(out['held'])} held, "
                      f"{len(out['skipped'])} skipped")
    return out

def run_auto_sweep(dry_run: bool = False) -> List[Dict[str, Any]]:
    """Perform an orchestration auto-advance sweep over cued agent and active sessions.

    Gated on Auto mode like rescue: with Auto OFF only dry runs evaluate.
    """
    state = state_mod.get_auto_state()
    if not dry_run and not state.get("enabled", False):
        state["last_action"] = "sweep_gated_off"
        state_mod.save_auto_state(state)
        return []
    actions = []
    now = int(time.time())

    # 1. Sweep cued agent first if present
    cued = state.get("cued_agent")
    if cued and cued.get("session"):
        sess = cued["session"]
        sock = cued.get("socket", "agy")
        strat = state.get("interview_strategy", "recommended")
        # Cued leg: the session carries explicit user provenance (cued while
        # looking at it), so the default socket is admitted; per-injection
        # harness re-verification still guards stale cues.
        act = interview.advance_interview_or_prompt(sess, socket=sock, strategy=strat,
                                          dry_run=dry_run, allow_default=True)
        if act:
            actions.append(act)

    # 2. Sweep live pool workers (full classifier + nervous policy)
    if state.get("workers_enabled", False):
        runs = workers._live_runs()
        seen_sessions = {cued.get("session")} if cued and cued.get("session") else set()
        for w in workers.live_workers(state, runs=runs):
            sess = w.get("session")
            if not sess or sess in seen_sessions:
                continue
            seen_sessions.add(sess)
            sock = w.get("socket") or ""
            strat = state.get("interview_strategy", "recommended")
            act = interview.advance_interview_or_prompt(
                sess, socket=sock, strategy=strat, dry_run=dry_run)
            if act:
                act["worker"] = w.get("ref")
                actions.append(act)

    # 2. Also run general auto sweep via auto module if auto advance is enabled
    if state.get("auto_advance", True):
        try:
            from auto import run_sweep
            auto_acts = run_sweep(dry_run=dry_run, notify=False)
            actions.extend(auto_acts)
        except Exception:
            pass

    # 3. Fire armed prompt triggers whose agent reached a proper idle time
    try:
        for rec in _fire_armed_nudges(dry_run=dry_run):
            if rec.get("nudged") or rec.get("would_send"):
                actions.append(rec if rec.get("action") else
                               {"action": "progress_nudge", **rec})
    except Exception:
        pass

    # 4. Drain pending agent self-steering directives (WO-AUTO-010)
    try:
        import agent_auto_directive as directive_mod
        dir_res = directive_mod.drain_directives(dry_run=dry_run)
        for d in dir_res:
            if d.get("success") or d.get("outcome") in ("executed", "approval_requested", "escalated"):
                actions.append({"action": "directive", **d})
    except Exception:
        pass

    # 5. Phantom watchdog (WO-AUTO-017): notify rows with no pipeline
    # verdict behind them page as audit warnings (never desktop
    # alerts from the sweep — capped, warn-once, no storm). Dry runs
    # scan without writing.
    try:
        if not dry_run:
            audit.run_phantom_watchdog(alert=False)
    except Exception:
        pass

    state["last_sweep_ts"] = now
    if actions:
        state["last_action"] = f"sweep_{len(actions)}_actions"
        state.setdefault("history", []).append({
            "action": "sweep",
            "actions_count": len(actions),
            "timestamp": now,
        })
        state["history"] = state["history"][-50:]
    state_mod.save_auto_state(state)
    return actions

def _follow_flag_on() -> bool:
    """Follow-focus switch state (False when state unreadable)."""
    try:
        return bool(state_mod.get_auto_state().get("follow_focus", False))
    except Exception:
        return False

def run_follow_focus_daemon() -> None:
    """Listen to Niri event-stream and auto-cue active agent on window focus.

    Resilient: a failing cue is recorded to state (never kills the loop),
    and a dropped event stream reconnects until follow is toggled off.
    """
    state_mod._ensure_state_dir()
    try:
        with open(FOLLOW_DAEMON_PID_FILE, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass

    last_window_id = None
    last_check_ts = 0.0

    def _check_and_cue():
        nonlocal last_window_id, last_check_ts
        now = time.time()
        if now - last_check_ts < 0.15:
            return
        last_check_ts = now
        try:
            win = cue_mod.get_focused_niri_window()
        except Exception:
            return
        if not win:
            return
        win_id = win.get("id")
        if win_id == last_window_id:
            return
        last_window_id = win_id
        try:
            cue_mod.cue_active_agent(source="follow_focus")
        except Exception as e:
            try:
                state = state_mod.get_auto_state()
                state["last_follow_error"] = {
                    "error": f"{type(e).__name__}: {e}"[:160],
                    "timestamp": int(now),
                }
                state_mod.save_auto_state(state)
            except Exception:
                pass

    def _spawn_stream():
        try:
            return subprocess.Popen(
                ["niri", "msg", "-j", "event-stream"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except Exception:
            return None

    def _close_stream(proc):
        try:
            proc.terminate()
            proc.wait(timeout=1)
        except Exception:
            pass

    try:
        while True:
            if not _follow_flag_on():
                break
            proc = _spawn_stream()
            if proc is None:
                time.sleep(2.0)
                continue
            _check_and_cue()
            try:
                for line in proc.stdout:
                    if not _follow_flag_on():
                        break
                    line = (line or "").strip()
                    if not line:
                        continue
                    if any(ev in line for ev in ("WindowFocusChanged", "WorkspaceActiveWindowChanged", "WindowOpenedOrChanged")):
                        _check_and_cue()
            finally:
                _close_stream(proc)
            if not _follow_flag_on():
                break
            time.sleep(1.0)
    finally:
        try:
            if os.path.exists(FOLLOW_DAEMON_PID_FILE):
                os.remove(FOLLOW_DAEMON_PID_FILE)
        except OSError:
            pass
