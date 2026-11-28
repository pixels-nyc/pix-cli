#!/usr/bin/env python3
"""agent_auto_trigger.py — Alt+A triggers, fleet fan-out, grill inject.

Explicit prompt generation for the focused agent (local + remote
legs), fleet fan-out orchestration, the focused-toggle entry, and
grill-me injection. Depends on base/audit/state/capture/verdict/
cue/nudge/sync. Re-exported through the agent_auto facade.
"""

import concurrent.futures
import os
import re
import shlex
import sys
import time
from typing import Any, Dict, List, Optional

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_audit as audit
import agent_auto_state as state_mod
import agent_auto_capture as capture
import agent_auto_verdict as verdict
import agent_auto_cue as cue_mod
import agent_auto_nudge as nudge
import agent_auto_sync as sync


def toggle_focused_auto() -> Dict[str, Any]:
    """mod+a: purely toggle Auto mode and bind it to the focused agent.

    Flips the global Auto gate, then — strictly for the agent runtime (if
    any) under the Niri focused window on ANY workspace — cues it,
    matches its tmux session autonomy to the new state, and records
    the level on that surface (window/tmux pane id) so per-agent
    intent sticks across global toggles. Never touches an agent the
    user is not looking at: no tmux-pane or runtime-state fallbacks.
    Always notifies the new ON/OFF state so the toggle is unambiguous.
    One-shot rescue is a separate action
    (`agent auto rescue --focused`, Super+G) — the toggle never injects.
    """
    now = int(time.time())
    state = state_mod.toggle_auto_mode()
    enabled = bool(state.get("enabled"))
    out: Dict[str, Any] = {
        "enabled": enabled,
        "toggled_to": "on" if enabled else "off",
        "focused": None,
        "session_mode": None,
        "rescue": None,
        "notified": False,
        "timestamp": now,
    }

    win = None
    try:
        win = cue_mod.get_focused_niri_window()
    except Exception:
        win = None
    if not win:
        out["message"] = (f"Auto {'ON' if enabled else 'OFF'} "
                           "(no focused window — global state flipped)")
        out["notified"] = audit._notify_summary(
            "Agent Auto", f"Auto {'ON' if enabled else 'OFF'}")
        return out

    try:
        cue = cue_mod.cue_active_agent(source="manual", strict_focus=True)
    except Exception as e:
        cue = {"success": False, "message": f"{type(e).__name__}: {e}"[:120]}
    cued = cue.get("cued_agent") or {} if cue.get("success") else {}
    if not cued.get("session"):
        out["message"] = (f"Auto {'ON' if enabled else 'OFF'} "
                           "— focused window has no agent runtime")
        out["notified"] = audit._notify_summary(
            "Agent Auto",
            f"Auto {'ON' if enabled else 'OFF'} (no agent in focused window)")
        return out

    sess = cued.get("session", "")
    sock = cued.get("socket", "agy")
    harness = cued.get("harness", "") or "agent"
    label = cued.get("title") or sess
    out["focused"] = {
        "session": sess, "socket": sock, "harness": harness,
        "window_id": cued.get("window_id"), "pid": cued.get("pid"),
        "title": label,
    }

    # Match tmux-backed session autonomy to the new global state so gate
    # auto-resolve agrees with the toggle. Bare windows have no stable
    # session key and skip this (global gate + rescue still apply).
    if sock != "window":
        try:
            tmux_backed = capture._tmux_session_exists_anywhere(
                sess, allow_default=True)
        except Exception:
            tmux_backed = False
        if tmux_backed:
            arb = base._arbitration_lib()
            if arb is not None:
                try:
                    mode = "autonomous" if enabled else "supervised"
                    arb.set_session_mode(sess, mode)
                    out["session_mode"] = mode
                except Exception:
                    pass

    # Bind the level to this surface (window/tmux pane id), so mod+a
    # remembers per-agent intent: enabling here opts this surface into
    # full auto, disabling opts it out — sticky until re-toggled here
    # or cleared (`agent auto surface … --value clear`). Global OFF
    # still holds every surface regardless of overrides.
    try:
        rec = state_mod.set_surface_level(
            sock, sess,
            state_mod.AUTO_LEVEL_DEFAULT_ON if enabled
            else state_mod.AUTO_LEVEL_OFF,
            kitty_socket=cued.get("kitty_socket"))
        out["surface_level"] = rec.get("level")
    except Exception:
        pass

    if enabled:
        msg = f"Auto ON — watching {sess} ({harness})"
    else:
        msg = f"Auto OFF — {sess} ({harness}) standing by"
    out["message"] = msg
    out["notified"] = audit._notify_summary("Agent Auto", msg)
    return out

def _normalize_host(host: str) -> str:
    """Fleet host spelling: leading @ stripped (@bl -> bl)."""
    host = (host or "").strip()
    if host.startswith("@"):
        host = host[1:].strip()
    return host


def _display_session(sess: str) -> str:
    """Human-facing session label for notifications.

    Internal session keys for remote legs use the `remote:host/name`
    addressing scheme, which must never leak into popups: the
    no-harness leg already renders the friendly `@host: name` form,
    so every other user-visible message formats remote sessions the
    same way. Local sessions pass through unchanged.
    """
    text = (sess or "").strip()
    if text.startswith("remote:"):
        host, _, name = text[len("remote:"):].partition("/")
        host = host.strip()
        name = name.strip()
        if host and name:
            return f"@{host}: {name}"
        if host:
            return f"@{host}"
    return text


def trigger_prompt_gen(enter: bool = True, goal_wo: str = "",
                       goal_eval_fn=None,
                       strict_focus: bool = True,
                       target: Optional[str] = None,
                       force: bool = False) -> Dict[str, Any]:
    """Alt+A: prompt generation for the focused agent window or explicit target.

    The compositor binding stays a single local spawn: when the
    focused window is badged for a remote tailnet node (@bl), the
    trigger routes there instead — session-targeted direct drive
    when the window names a remote tmux session, else delegation
    to the node's own focused Alt+A with its JSON report parsed
    back. Both legs run the full pipeline (verdict/API draft,
    parse, send), never a dumb key-send.
    When target is provided, bypasses compositor focus and drives the
    specified target directly (supports multi-terminal / multi-agent concurrency).
    Auto ON  -> timed trigger: inject immediately when the agent is
                 genuinely idle; otherwise ARM and inject automatically
                 at the next proper (idle) time via rescue/sweep cycles.
    Auto OFF -> single shot: run the full pipeline once right now,
                 bypassing the auto gate and cooldown. A busy pane
                 holds on the first press; a second press on the same
                 session within the window (Alt+A x2) forces the
                 follow-up in. Buffered drafts and starting panes are
                 never forced.
    enter=False (review mode) types the prompt without submitting so the
    user can review it first; x2 force-types for review, never
    auto-sends.
    strict_focus=False (fleet legs) lets the cue fall back to tmux
    panes / runtime state so headless nodes still resolve.
    goal_wo binds a work order for this trigger (sticky: explicit
    re-binds, else the session's stored binding); its goal_eval
    verdict joins the verdict context and the report.
    force bypasses the x2 no-spend hold (explicit operator override
    for a genuine follow-up); buffered-input holds still apply.
    """
    now = int(time.time())
    try:
        state = state_mod.get_auto_state()
    except Exception:
        state = {}
    enabled = bool((state or {}).get("enabled", False))
    if not target:
        try:
            node = cue_mod.focused_window_node()
        except Exception:
            node = ""
        if node:
            return _run_node_trigger(node, enter, enabled, now, goal_wo,
                                     goal_eval_fn)
    out: Dict[str, Any] = {
        "triggered": False, "armed": False, "enabled": enabled,
        "mode": "timed" if enabled else "single-shot",
        "session": "", "socket": "", "timestamp": now,
        "enter": enter,
    }
    try:
        if target:
            cue = cue_mod.cue_active_agent(target_id=target, source="manual",
                                           strict_focus=False)
        else:
            cue = cue_mod.cue_active_agent(source="manual",
                                           strict_focus=strict_focus)
    except Exception as e:
        cue = {"success": False, "message": f"{type(e).__name__}: {e}"[:120]}
    cued = cue.get("cued_agent") or {} if cue.get("success") else {}
    if not cued.get("session"):
        out["message"] = f"Agent target '{target}' not found" if target else "No agent in focused window"
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        return out

    sess = cued.get("session", "")
    sock = cued.get("socket", "agy")
    conv = cued.get("conversation_id", "") or ""
    ksock = cued.get("kitty_socket") or None
    out.update({"session": sess, "socket": sock,
                "harness": cued.get("harness", "") or "agent"})
    # Stale-pin repair: the kitty RC socket embeds the kitty PID, so
    # every kitty restart silently orphans the surface override — the
    # lookup falls back to global level 1 and explicit Alt+A
    # settlements can never arm the level-2 override. The cue just
    # proved this window live at the current pin, so re-pin the
    # stored override to it (level preserved). Never creates an
    # override, never changes a level, never raises.
    if ksock and (sess or "").startswith("kitty:"):
        try:
            st = state_mod.get_auto_state() or {}
            rec = ((st.get("surface_levels") or {}).get(
                state_mod.surface_key(sock, sess)) or {})
            if (isinstance(rec, dict) and rec.get("kitty_socket")
                    and str(rec.get("kitty_socket")) != str(ksock)):
                old_pin = str(rec.get("kitty_socket"))
                rec["kitty_socket"] = str(ksock)
                rec["repaired_at"] = int(time.time())
                st.setdefault("surface_levels", {})[
                    state_mod.surface_key(sock, sess)] = rec
                state_mod.save_auto_state(st)
                audit._audit_log("surface_repin",
                                 {"socket": sock, "session": sess,
                                  "level": rec.get("level")})
                # Same orphaning hits the no-spend records: move the
                # stale pin's nudge/debounce rows to the live pin so
                # the x2 guard keeps matching after a kitty restart
                # (else double-gen). Only the previously stored pin
                # moves; other pins stay untouched.
                try:
                    state_mod.migrate_surface_pin(
                        sock, sess, str(ksock), old_pin=old_pin)
                except Exception:
                    pass
        except Exception:
            pass
    goal_wo = (goal_wo or "").strip()
    if goal_wo:
        try:
            state_mod.set_session_goal(sock, sess, goal_wo)
        except Exception:
            pass
    else:
        goal_wo = state_mod.get_session_goal(sock, sess)

    return _run_trigger_pipeline(
        sess, sock, conv, ksock, cued.get("window_id"),
        out["harness"], enter, enabled, now, out,
        goal_wo=goal_wo, goal_eval_fn=goal_eval_fn,
        surface_note=cued.get("surface_note", "") or "",
        pane_id=cued.get("pane_id", "") or "",
        force=force)

_SESSION_HINT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

REMOTE_SESSION_VERIFY_TIMEOUT_SEC = 15.0


_WRAPPER_TMUX_SESSION_RE = re.compile(
    r"""tmux\b[^;|]*?\b(?:new-session|new|attach-session|attach)\b"""
    r"""[^;|]*?-[A-Za-z]*[st]\s*=?\s*"?([^"\s;|]+)""",
    re.IGNORECASE)


_LIVE_VIEW_TITLE_RE = re.compile(
    r"^\s*(.+?)\s+→\s")


def _remote_session_hint(title: str, device: str,
                         cmdlines: Optional[List[str]] = None) -> str:
    """Remote tmux session named by a badged window or ssh surface.

    Precedence is liveness-first. A tmux `set-titles` view title
    (`pix → …`, emitted by the remote tmux over the ssh wire)
    names the session the window views RIGHT NOW, so its session
    segment wins — spaces included (`box-tui work → …` names
    `box-tui work`, which the single-token matchers below can never
    express). The ssh cmdlines' attach-time name (`tmux …
    new-session -A -s "main"`) is only a fallback for titles with no
    live view (plain shells, stale titles): the user may have
    switched sessions since attach, and the title tracks the switch
    while the cmdline cannot. Last, badged titles without either
    (`[bl] muse4`) fall back to the badge-stripped first token.
    The verify step rejects non-sessions at every leg.
    """
    try:
        live = _LIVE_VIEW_TITLE_RE.match(title or "")
        if live:
            cand = (live.group(1) or "").strip()
            cand = re.sub(r"^\s*\[[^\]]+\]\s*", "", cand).strip()
            if cand and len(cand) <= 256:
                return cand
            return ""
        for line in cmdlines or []:
            hit = _WRAPPER_TMUX_SESSION_RE.search(line or "")
            if hit:
                cand = (hit.group(1) or "").strip().rstrip("\"'")
                if _SESSION_HINT_RE.fullmatch(cand or ""):
                    return cand
        text = title or ""
        text = re.sub(r"^\s*\[[^\]]+\]\s*", "", text)
        if (device or "").strip():
            text = re.sub(r"\s+@\s*" + re.escape(device.strip())
                          + r"\b.*$", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\S+@\S+", "", text)
        toks = (text or "").strip().split()
        tok = (toks[0] if toks else "").strip().rstrip("→:,")
        m = _SESSION_HINT_RE.fullmatch(tok or "")
        return m.group(0) if m else ""
    except Exception:
        return ""


def _remote_session_exists(host: str, sess: str) -> bool:
    """True when a tmux session exists on the remote node (any socket)."""
    if not (host or "").strip() or not (sess or "").strip():
        return False
    try:
        want = shlex.quote(f"={sess.strip()}")
        cmd = ("for s in agy muse claude pi agents default; do "
               "if [ \"$s\" = default ]; then p=\"\"; "
               "else p=\"$HOME/.config/tmux/sockets/$s\"; "
               "[ -e \"$p\" ] || continue; p=\"-S $p\"; fi; "
               f"tmux $p has-session -t {want} 2>/dev/null && exit 0; "
               "done; exit 1")
        res = sync._run_remote_cmd(host, cmd,
                                   timeout=REMOTE_SESSION_VERIFY_TIMEOUT_SEC)
        return bool(res.get("ok"))
    except Exception:
        return False


_REMOTE_HARNESS_NAMES = ("agy", "pi", "muse", "claude", "codex", "crush",
                         "opencode", "grok", "aider", "copilot", "jules",
                         "gemini")


def _remote_session_harness(host: str, sess: str) -> str:
    """Harness binary in a remote tmux session ("" when none/unknown).

    Current-command fast path per pane, else an argv0 scan of each
    pane PID subtree (agents nested under shells or pix wrappers
    still resolve; at most two SSH round-trips). Mirrors the local
    `_pane_harness_deep` rule — later arguments never match, so
    `grep muse x` stays a mere mention. Never raises; doubt means "".
    """
    if not (host or "").strip() or not (sess or "").strip():
        return ""
    try:
        want = shlex.quote(f"={sess.strip()}")
        cmd = (
            "for s in agy muse claude pi agents default; do "
            "if [ \"$s\" = default ]; then p=\"\"; "
            "else p=\"$HOME/.config/tmux/sockets/$s\"; "
            "[ -e \"$p\" ] || continue; p=\"-S $p\"; fi; "
            f"tmux $p has-session -t {want} 2>/dev/null || continue; "
            f"tmux $p list-panes -t {want} -F "
            "'#{pane_current_command} #{pane_pid}' 2>/dev/null; "
            "done")
        res = sync._run_remote_cmd(host, cmd,
                                   timeout=REMOTE_SESSION_VERIFY_TIMEOUT_SEC)
        if not res.get("ok"):
            return ""
        pids = []
        for line in (res.get("stdout") or "").splitlines():
            parts = line.strip().split(None, 1)
            if not parts:
                continue
            hit = _normalize_remote_harness(os.path.basename(parts[0]))
            if hit:
                return hit
            if len(parts) > 1 and parts[1].strip().isdigit():
                pids.append(parts[1].strip())
        if not pids:
            return ""
        pid_list = " ".join(pids)
        # Emit argv0 + argv1 per process; normalization stays in Python
        # (shared with the fast path): exact, .bin-strip, -bin- head,
        # and interpreter (`python3 …/muse`) argv1 shapes.
        cmd = (
            f"for root in {pid_list}; do "
            "queue=\"$root\"; seen=\" \"; "
            "while [ -n \"$queue\" ]; do "
            "c=${queue%% *}; "
            "case \"$queue\" in *\" \"*) queue=${queue#* };; *) queue=\"\";; esac; "
            "case \"$seen\" in *\" $c \"*) continue;; esac; "
            "seen=\"$seen$c \"; "
            "case \"$c\" in ''|*[!0-9]*) continue;; esac; "
            "[ -r \"/proc/$c/cmdline\" ] || continue; "
            "tr '\\0' ' ' < \"/proc/$c/cmdline\" 2>/dev/null | "
            "awk '{print $1\" \"$2}'; "
            "for kid in $(ps -o pid= --ppid \"$c\" 2>/dev/null); do "
            "queue=\"$queue $kid\"; done; "
            "done; done")
        res = sync._run_remote_cmd(host, cmd,
                                   timeout=REMOTE_SESSION_VERIFY_TIMEOUT_SEC)
        if not res.get("ok"):
            return ""
        for line in (res.get("stdout") or "").splitlines():
            parts = line.strip().split()
            if not parts:
                continue
            hit = _normalize_remote_harness(os.path.basename(parts[0]))
            if hit:
                return hit
            if (os.path.basename(parts[0]).lower()
                    in ("python3", "python", "node", "deno", "bun")
                    and len(parts) > 1
                    and not parts[1].startswith("-")):
                hit = _normalize_remote_harness(
                    os.path.basename(parts[1]))
                if hit:
                    return hit
        return ""
    except Exception:
        return ""


def _normalize_remote_harness(base: str) -> str:
    """Map an argv0 basename to a harness ("" when none)."""
    base = (base or "").lower()
    if base in _REMOTE_HARNESS_NAMES:
        return base
    if base.endswith(".bin") and base[:-4] in _REMOTE_HARNESS_NAMES:
        return base[:-4]
    head, sep, _ = base.partition("-bin-")
    if sep and head in _REMOTE_HARNESS_NAMES:
        return head
    return ""


def _run_node_trigger(host: str, enter: bool, enabled: bool, now: int,
                      goal_wo: str = "",
                      goal_eval_fn=None) -> Dict[str, Any]:
    """Badge-routed Alt+A for a remote tailnet node (smart route).

    Session-targeted direct drive when the focused window names a
    remote tmux session (verified over SSH first); else delegation —
    the node runs its own focused Alt+A and its JSON report parses
    back here. Both legs run the full pipeline, never a dumb send.
    """
    host = _normalize_host(host)
    out: Dict[str, Any] = {
        "triggered": False, "armed": False, "enabled": enabled,
        "mode": "node-routed", "session": f"remote:{host}/",
        "socket": "remote", "remote_host": host, "harness": "remote",
        "timestamp": now, "enter": enter,
    }
    title = ""
    cmdlines: List[str] = []
    try:
        win = cue_mod.get_focused_niri_window()
        title = (win or {}).get("title") or ""
        pid = (win or {}).get("pid")
    except Exception:
        title, pid = "", None
    if pid:
        try:
            lines = cue_mod._window_ssh_cmdlines(pid) or []
        except Exception:
            lines = []
        # This device's cmdlines only: a window with sessions to two
        # nodes must never mine the other node's session name.
        for line in lines:
            try:
                glib = cue_mod._grouping_lib()
                tag = (glib.extract_device_tag(line)
                       if glib else None) or ""
            except Exception:
                tag = ""
            if tag.strip().lower() == host.strip().lower():
                cmdlines.append(line)
    hint = _remote_session_hint(title, host, cmdlines)
    if hint and _remote_session_exists(host, hint):
        harness = _remote_session_harness(host, hint)
        if not harness:
            out["session"] = f"remote:{host}/{hint}"
            out["message"] = (f"@{host}: {hint} runs no agent runtime — "
                              "nothing injected")
            out["notified"] = audit._notify_summary(
                "Prompt Trigger", out["message"])
            audit._audit_log("trigger", {"session": out["session"],
                                         "socket": "remote",
                                         "outcome": "no_remote_harness",
                                         "message": out["message"]})
            return out
        audit._audit_log("node_route", {"host": host, "hint": hint,
                                        "harness": harness,
                                        "leg": "session_drive"})
        return trigger_remote_session(host, hint, enter=enter,
                                      goal_wo=goal_wo,
                                      goal_eval_fn=goal_eval_fn)
    audit._audit_log("node_route", {"host": host, "hint": hint,
                                    "leg": "delegate"})

    # 1. Attempt Zenoh P2P mesh trigger (<10ms RTT)
    try:
        from pixie import mesh_client
        m_eval = mesh_client.evaluate_remote_trigger(
            node=host,
            target=hint or "",
            surface=f"tmux:{hint}" if hint else "",
            mode="manual" if not enabled else "timed",
            timeout=1.5,
        )
        if m_eval.get("ok") and m_eval.get("transport") == "zenoh":
            rep = m_eval.get("reply") or {}
            out["triggered"] = bool(rep.get("status") == "injected")
            out["session"] = f"remote:{host}/{hint or rep.get('session', '')}"
            out["transport"] = "zenoh"
            out["message"] = f"@{host} [zenoh]: {rep.get('verdict', 'PROCEED')}"
            out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
            audit._audit_log("trigger", {"session": out["session"], "socket": "remote", "outcome": "mesh_eval", "message": out["message"]})
            return out
    except Exception:
        pass

    leg = sync.run_remote_trigger(host, enter=enter, goal_wo=goal_wo)
    if not leg.get("ok"):
        out["message"] = f"@{host}: {leg.get('error', 'remote trigger failed')}"
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        audit._audit_log("trigger", {"session": out["session"],
                                     "socket": "remote",
                                     "outcome": "node_delegate_failed",
                                     "message": out["message"]})
        return out
    rep = leg.get("report") or {}
    out["triggered"] = bool(rep.get("triggered"))
    out["armed"] = bool(rep.get("armed"))
    out["session"] = f"remote:{host}/{rep.get('session', '')}"
    if rep.get("goal") is not None:
        out["goal"] = rep["goal"]
    if rep.get("nudge") is not None:
        out["nudge"] = rep["nudge"]
    out["message"] = f"@{host}: {rep.get('message', '')}"
    out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
    audit._audit_log("trigger", {"session": out["session"],
                                 "socket": "remote",
                                 "outcome": ("delegated"
                                             if out["triggered"] else
                                             "delegate_hold"),
                                 "message": out["message"]})
    return out


#: Pixie frames and rules live in common.pixie (single owner shared
#: with the nudge/verdict/cascade); the STATUSLINE_* / TERMINAL_*
#: names stay as aliases so existing patch-points and the audit
#: surface keep resolving. Frames are staged: the first frame typed
#: on a press is CHECKING (capture + status next), and the line
#: swaps to DRAFTING only when the draft network call actually
#: starts — a label never claims work that has not started.
def _pixie_lib():
    """common.pixie, resolved relative to this file (no cycles).

    The agent package never puts cli/src on sys.path, so resolve
    the sibling directory directly instead of relying on the
    importer's path setup. None only when the tree is broken.
    """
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

def _pixie_io_lib():
    try:
        from common import pixie_io as mod
        return mod
    except ImportError:
        pass
    try:
        _src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _src not in sys.path:
            sys.path.insert(0, _src)
        from common import pixie_io as mod
        return mod
    except ImportError:
        return None

_pixie_io_mod = _pixie_io_lib()

STATUSLINE_CHECKING = (
    _pixie_mod.CHECKING if _pixie_mod is not None else "[pixie:checking…]")
STATUSLINE_DRAFTING = (
    _pixie_mod.DRAFTING if _pixie_mod is not None else "[pixie:drafting…]")
STATUSLINE_BUSY = (
    _pixie_mod.BUSY if _pixie_mod is not None
    else "[pixie:busy — Alt+A again to force]")
STATUSLINE_STARTING = (
    _pixie_mod.STARTING if _pixie_mod is not None
    else "[pixie:starting — Alt+A again to retry]")
STATUSLINE_ARMED = (
    _pixie_mod.ARMED if _pixie_mod is not None
    else "[pixie:armed — Alt+A again to force now]")
STATUSLINE_IN_FLIGHT = (
    _pixie_mod.IN_FLIGHT if _pixie_mod is not None
    else "[pixie:in-flight — Alt+A again to queue]")
STATUSLINE_HELD = (
    _pixie_mod.HELD if _pixie_mod is not None
    else "[pixie:held — Alt+A again to retry]")
STATUSLINE_DONE = (
    _pixie_mod.DONE if _pixie_mod is not None
    else "[pixie:done — Alt+A again to progress]")
TERMINAL_STATUSLINES = (
    _pixie_mod.TERMINAL_FRAMES if _pixie_mod is not None
    else frozenset({STATUSLINE_BUSY, STATUSLINE_STARTING,
                    STATUSLINE_ARMED, STATUSLINE_IN_FLIGHT,
                    STATUSLINE_HELD, STATUSLINE_DONE}))

_PIXIE_ONLY_RE = (
    _pixie_mod.ONLY_RE if _pixie_mod is not None
    else re.compile(r"(?:\[pixie:[^\]]+\]\s*)+$"))


def _statusline_target(sess: str, sock: str, conv: str,
                       window_id, ksock: Optional[str],
                       pane_id: str = "") -> Optional[str]:
    """Focus-free send target for the immediate-confirm statusline.

    Returns the unified-driver target (tmux / kitty:id / agent:conv /
    remote:host/sess), or None when no focus-free path exists (bare
    window: targets, unverifiable focus) — the press then proceeds
    without in-pane confirmation rather than stealing focus.
    When pane_id is present, pins directly to the tmux pane (%id).
    """
    if _pixie_io_mod is not None:
        return _pixie_io_mod.PixieLine.target_for(sess, sock, conv, window_id, ksock, pane_id=pane_id)
    try:
        if (sess or "").startswith("remote:"):
            return sess
        if (sess or "").startswith("kitty:"):
            return sess
        if sock == "window":
            if (conv or "").strip():
                return f"agent:{conv.strip()}"
            return None
        sess_clean = (sess or "").strip()
        pane_clean = (pane_id or "").strip()
        if not sess_clean and not pane_clean:
            return None
        if pane_clean:
            return f"tmux:{sock}/{pane_clean}"
        return f"tmux:{sock}/{sess_clean}"
    except Exception:
        return None


def _trigger_send_keys(target: str, keys: Any, enter: bool = False,
                       literal: bool = True, allow_focus: bool = False,
                       **kw: Any) -> Tuple[bool, str]:
    try:
        lib = base._auto_lib()
    except Exception:
        lib = None
    if lib is None or not hasattr(lib, "send_keys_unified"):
        return False, "auto drivers unavailable"
    try:
        return lib.send_keys_unified(
            target, keys, enter=enter, literal=literal,
            allow_focus=allow_focus, **kw)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:80]


def _trigger_capture_text(sock: str, sess: str, conv: str = "",
                          allow_default: bool = True,
                          kitty_socket: Optional[str] = None,
                          pane_id: str = "") -> Tuple[str, bool, str]:
    return capture._capture_agent_text(
        sock, sess, conv, allow_default=allow_default,
        kitty_socket=kitty_socket, pane_id=pane_id)


def _make_pixie_line(sess: str, sock: str, conv: str = "",
                     window_id=None, ksock: Optional[str] = None,
                     pane_id: str = "") -> Optional[Any]:
    if _pixie_io_mod is None:
        return None
    transport = _pixie_io_mod.DefaultPixieTransport(
        send_fn=_trigger_send_keys,
        capture_fn=_trigger_capture_text)
    return _pixie_io_mod.PixieLine(
        transport=transport,
        sess=sess, sock=sock, conv=conv, window_id=window_id,
        ksock=ksock, pane_id=pane_id
    )


class _TriggerDelegatingTransport:
    """Delegates line operations back to trigger module functions.

    Preserves unittest mock patch-points against _read_statusline,
    _type_statusline, and _send_clear in existing suites (WO-PIXIE-001).
    """

    def __init__(self, sess: str, sock: str, conv: str = "",
                 window_id=None, ksock: Optional[str] = None,
                 pane_id: str = ""):
        self.sess = sess
        self.sock = sock
        self.conv = conv
        self.window_id = window_id
        self.ksock = ksock
        self.pane_id = pane_id

    def read_tail(self, sess: str, sock: str, conv: str = "",
                  ksock: Optional[str] = None,
                  pane_id: str = "") -> str:
        return _read_statusline(
            sess or self.sess, sock or self.sock,
            conv=conv or self.conv,
            ksock=ksock if ksock is not None else self.ksock,
            pane_id=pane_id or self.pane_id)

    def send(self, target: str, keys: Any, enter: bool = False,
             literal: bool = True, allow_focus: bool = False,
             **kw: Any) -> Tuple[bool, str]:
        if keys == ["C-u"] or keys == "C-u" or (isinstance(keys, (list, tuple)) and list(keys) == ["C-u"]):
            ok = _send_clear(self.sess, self.sock, conv=self.conv,
                             window_id=self.window_id, ksock=self.ksock,
                             pane_id=self.pane_id)
            return bool(ok), "" if ok else "clear failed"
        res = _type_statusline(self.sess, self.sock, self.conv,
                               self.window_id, self.ksock, self.pane_id,
                               str(keys))
        return bool(res.get("typed")), str(res.get("delivery") or res.get("reason") or "")


def _type_statusline(sess: str, sock: str, conv: str = "",
                     window_id=None,
                     ksock: Optional[str] = None,
                     pane_id: str = "",
                     line: str = STATUSLINE_DRAFTING) -> Dict[str, Any]:
    """Type one Pixie statusline (no submit). Best-effort, never raises."""
    pline = _make_pixie_line(sess, sock, conv, window_id, ksock, pane_id)
    if pline is not None:
        return pline.type_statusline(line)
    return {"typed": False, "line": line, "reason": "pixie_io unavailable"}


def _read_statusline(sess: str, sock: str, conv: str = "",
                     ksock: Optional[str] = None,
                     pane_id: str = "") -> str:
    """Current composer tail after our statusline ("" when unreadable)."""
    pline = _make_pixie_line(sess, sock, conv, None, ksock, pane_id)
    if pline is not None:
        return pline.read_tail()
    return ""


def _send_clear(sess: str, sock: str, conv: str = "",
                window_id=None,
                ksock: Optional[str] = None,
                pane_id: str = "") -> bool:
    """One focus-free Ctrl+U (no submit). Never raises."""
    pline = _make_pixie_line(sess, sock, conv, window_id, ksock, pane_id)
    if pline is not None:
        return pline.clear()
    return False


def _adopt_statusline(sess: str, sock: str, conv: str = "",
                      window_id=None,
                      ksock: Optional[str] = None,
                      pane_id: str = "",
                      line: str = "") -> Dict[str, Any]:
    """Adopt a live Pixie line or type a fresh one. Never raises."""
    if _pixie_io_mod is None:
        return {"typed": False, "line": line, "mode": "skipped",
                "reason": "pixie_io unavailable"}
    t = _TriggerDelegatingTransport(sess, sock, conv, window_id, ksock, pane_id)
    pline = _pixie_io_mod.PixieLine(
        transport=t, sess=sess, sock=sock, conv=conv,
        window_id=window_id, ksock=ksock, pane_id=pane_id)
    return pline.adopt(line)


def _swap_statusline(sess: str, sock: str, from_line: str, to_line: str,
                     conv: str = "", window_id=None,
                     ksock: Optional[str] = None,
                     pane_id: str = "") -> Dict[str, Any]:
    """Swap one Pixie frame for another (Ctrl+U + type). Never raises."""
    if _pixie_io_mod is None:
        return {"swapped": False, "line": from_line,
                "reason": "pixie_io unavailable"}
    t = _TriggerDelegatingTransport(sess, sock, conv, window_id, ksock, pane_id)
    pline = _pixie_io_mod.PixieLine(
        transport=t, sess=sess, sock=sock, conv=conv,
        window_id=window_id, ksock=ksock, pane_id=pane_id)
    return pline.swap(from_line, to_line)


def _flash_statusline(sess: str, sock: str, conv: str = "",
                        window_id=None,
                        ksock: Optional[str] = None,
                        pane_id: str = "",
                        line: str = "") -> str:
    """Flash a one-shot statusline frame for a held press (never raises).

    Held/no-spend exits otherwise leave the operator guessing: the
    popup may be missed and the pane looks untouched. Adopt the frame
    so the press lands visibly, then return its text for the report.
    Best-effort — a failed adopt returns "" and the pipeline holds
    exactly as before.
    """
    try:
        adopted = _adopt_statusline(sess, sock, conv, window_id,
                                    ksock, pane_id, line)
        if adopted.get("typed"):
            return str(adopted.get("line") or "")
    except Exception:
        pass
    return ""


#: TTL for a flashed hold frame (seconds): the in-flight notice the
#: held press 2 leaves behind is swept on the next press once the
#: sibling's real prompt has landed or the window lapses — a stale
#: "[pixie:in-flight]" must never strand in the composer (screenshot).
HOLD_FLASH_TTL_SEC = 90.0


def _sweep_stale_hold_flash(sess: str, sock: str, conv: str = "",
                            window_id=None,
                            ksock: Optional[str] = None,
                            pane_id: str = "") -> bool:
    """Clear a stranded in-flight hold flash (never raises).

    Called at pipeline entry before capture: when the sibling's real
    prompt already landed (or the flash aged out), the composer holds
    a Pixie-only frame — exactly what heal_snapshot_lines collapses —
    so abandoning it restores the bare prompt without touching
    operator text. Returns True when a flash was cleared.
    """
    try:
        current = (_read_statusline(
            sess, sock, conv, ksock=ksock, pane_id=pane_id) or "").strip()
    except Exception:
        return False
    if STATUSLINE_IN_FLIGHT not in (current or ""):
        return False
    try:
        cleared = _abandon_statusline(sess, sock, conv, window_id,
                                      ksock, pane_id, current)
    except Exception:
        return False
    if cleared:
        try:
            audit._audit_log("trigger", {"session": sess, "socket": sock,
                                         "outcome": "hold_flash_swept"})
        except Exception:
            pass
    return bool(cleared)


def _abandon_statusline(sess: str, sock: str, conv: str = "",
                        window_id=None,
                        ksock: Optional[str] = None,
                        pane_id: str = "",
                        line: str = "") -> bool:
    """Clear our line on a non-send exit. Best-effort, never raises."""
    if _pixie_io_mod is None:
        return False
    t = _TriggerDelegatingTransport(sess, sock, conv, window_id, ksock, pane_id)
    pline = _pixie_io_mod.PixieLine(
        transport=t, sess=sess, sock=sock, conv=conv,
        window_id=window_id, ksock=ksock, pane_id=pane_id)
    return pline.abandon(line)


def _pipeline_key(sock: str, sess: str, ksock: Optional[str] = None,
                  pane_id: str = "") -> str:
    """Surface-scoped trigger lease key.

    Prevents cross-window collisions between separate Kitty instances
    (which all default to window id 1) and distinct tmux panes in the same session.
    """
    if ksock and (sess or "").startswith("kitty:"):
        return f"{sock}:{sess}@{ksock}"
    if pane_id and not (sess or "").startswith("kitty:"):
        return f"{sock}:{sess}:{pane_id}"
    return f"{sock}:{sess}"


def _run_trigger_pipeline(sess: str, sock: str, conv: str,
                          ksock: Optional[str], window_id,
                          harness: str, enter: bool, enabled: bool,
                          now: int, out: Dict[str, Any],
                          goal_wo: str = "",
                          goal_eval_fn=None,
                          surface_note: str = "",
                          pane_id: str = "",
                          force: bool = False) -> Dict[str, Any]:
    """Shared Alt+A pipeline: single-flight claim, then stages.

    One pipeline per session at a time (cross-process lease, keyed
    sock:session): a press that finds a sibling mid-flight holds
    without capture, verdict, or spend — except a genuine Alt+A x2
    overlap, which forces through. The lease releases on every
    return path (try/finally); a crashed holder's lease expires via
    TTL. force bypasses the x2 no-spend hold (explicit operator
    override); buffered-input holds still apply. Mutates and returns
    out.
    """
    key = _pipeline_key(sock, sess, ksock=ksock, pane_id=pane_id)
    # Sweep a stranded hold flash from a previous held press before
    # capture: our own stale in-flight frame reads as unsubmitted
    # input and would wedge this press behind it. Pixie-only exact
    # match only — operator text is never touched.
    _sweep_stale_hold_flash(sess, sock, conv, window_id, ksock, pane_id)
    claimed = state_mod._claim_trigger_lease(key)
    if not claimed:
        # Operator pressed Alt+A while sibling pipeline is in flight.
        # Mark trigger insistence immediately so the active sibling holder
        # converts to a forced send without dropping this press.
        state_mod._mark_trigger_insistence(key, now)

        # Seamless lease handoff: in live operation, wait briefly (up to 1.5s)
        # for an in-flight sibling trigger to release the lease, converting
        # rapid back-to-back presses into clean serial executions.
        if "PIXOS_LEASE_WAIT_SEC" in os.environ:
            wait_sec = float(os.environ["PIXOS_LEASE_WAIT_SEC"])
        elif hasattr(base, "is_test_environment") and base.is_test_environment():
            wait_sec = 0.0
        else:
            wait_sec = getattr(base, "TRIGGER_LEASE_HANDOFF_SEC", 1.5)
        deadline = time.monotonic() + wait_sec
        while not claimed and time.monotonic() < deadline:
            time.sleep(0.1)
            claimed = state_mod._claim_trigger_lease(key)

    if not claimed:
        return _run_trigger_contested(
            sess, sock, conv, ksock, window_id, harness,
            enter, enabled, now, out, key,
            goal_wo=goal_wo, goal_eval_fn=goal_eval_fn,
            surface_note=surface_note, pane_id=pane_id)
    try:
        # No-spend guard: a prompt already dispatched to this session
        # moments ago means a second press now is a duplicate, not an
        # instruction — the nudge send records last_progress_nudge on
        # the success path, and the sibling's just-typed prompt is
        # still echoing in the pane. Run this BEFORE stages (not only
        # after a lease wait) so a serialized x2 never pays for a
        # second verdict/draft generation. Key by sock:session (the
        # nudge's key), not the bare session: bare names miss the
        # session_progress row the nudge wrote, so the check
        # false-negatives and press 2 re-generates (the double-gen
        # in the screenshot).
        nudge_keys = state_mod._no_spend_candidates(
            sock, sess, ksock or "", pane_id or "")
        window_sec = state_mod.no_spend_window_for(
            sock, sess, ksock or "", pane_id or "")
        if not force and any(
                state_mod._no_spend_recent(k, window_sec)
                for k in nudge_keys):
            out["message"] = (f"{_display_session(sess)}: prompt already "
                                "dispatched moments ago — press again after it lands")
            out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
            audit._audit_log("trigger", {"session": sess, "socket": sock,
                                         "outcome": "handoff_inhibit",
                                         "message": out["message"]})
            out["statusline"] = _flash_statusline(
                sess, sock, conv, window_id, ksock, pane_id,
                STATUSLINE_IN_FLIGHT)
            return out
        return _run_trigger_pipeline_stages(
            sess, sock, conv, ksock, window_id, harness,
            enter, enabled, now, out,
            goal_wo=goal_wo, goal_eval_fn=goal_eval_fn,
            surface_note=surface_note, pane_id=pane_id)
    finally:
        state_mod._release_trigger_lease(key)


def _run_trigger_contested(sess: str, sock: str, conv: str,
                           ksock: Optional[str], window_id,
                           harness: str, enter: bool, enabled: bool,
                           now: int, out: Dict[str, Any], key: str,
                           goal_wo: str = "",
                           goal_eval_fn=None,
                           surface_note: str = "",
                           pane_id: str = "") -> Dict[str, Any]:
    """Contested press: a sibling pipeline holds this session's lease.

    Holds without verdict or spend — except a genuine Alt+A x2
    overlap (busy-force armed AND the pane still busy), which runs
    the stages unleashed so the operator's insistence lands. The arm
    alone never suffices (it may be stale); the pane is re-verified
    by capture + status first. Buffered input holds here exactly as
    in the stages: never mash, not even x2. Mutates and returns out.
    """
    goal_wo = (goal_wo or "").strip()
    if goal_wo:
        out["goal"] = {"wo": goal_wo, "verdict": None}
    out["statusline"] = ""

    def _hold(reason: str, outcome: str,
              observe: bool = False) -> Dict[str, Any]:
        out["message"] = f"{_display_session(sess)}: {reason}"
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        audit._audit_log("trigger", {"session": sess, "socket": sock,
                                     "outcome": outcome,
                                     "message": out["message"]})
        if observe:
            # Observe-only: the sibling owns the composer. Read the
            # live line for the report, but never type — our read
            # and the sibling's send interleave freely, and a type
            # into a just-filled composer stacks a double frame
            # (live: drafting + in-flight side by side). Even an
            # empty read stays empty: the sibling may land between
            # our read and any send we would make. Insistence is
            # still recorded: mark the session-scoped second-press
            # flag so the sibling's hold converts to a force
            # instead of dropping this press — a fast x2 then
            # yields one send. Never raises; a missed mark just
            # means press 2 must come again after the lease frees.
            try:
                current = (_read_statusline(
                    sess, sock, conv, ksock=ksock,
                    pane_id=pane_id) or "").strip()
            except Exception:
                current = ""
            if current:
                out["statusline"] = current
            try:
                state_mod._arm_busy_force(key, now)
                state_mod._mark_trigger_insistence(key, now)
                fns = nudge._idle_override_fns()
                if fns is not None:
                    pane_text, _is_win, cap_err = capture._capture_agent_text(
                        sock, sess, conv, allow_default=True,
                        kitty_socket=ksock, pane_id=pane_id)
                    if not cap_err and (pane_text or "").strip():
                        pane_text = capture._deghost_pane_text(
                            sock, sess, pane_text, kitty_socket=ksock,
                            allow_default=True, pane_id=pane_id, conv=conv)
                        fp = fns["stable_override_fingerprint"](
                            pane_text or "")
                        fns["_second_press_mark"](
                            nudge._second_press_key(sock, sess, fp))
            except Exception:
                pass
        return out

    if state_mod._has_trigger_insistence(key) and not state_mod._busy_force_ready(key, now):
        return _hold("prompt check already in progress — "
                     "press queued for the running check",
                     "single_flight_hold", True)

    if not state_mod._busy_force_ready(key, now):
        return _hold("prompt check already in progress — "
                     "press queued for the running check",
                     "single_flight_hold", True)
    try:
        pane_text, _is_win, cap_err = capture._capture_agent_text(
            sock, sess, conv, allow_default=True, kitty_socket=ksock,
            pane_id=pane_id)
    except Exception:
        pane_text, cap_err = "", "capture failed"
    if cap_err or not (pane_text or "").strip():
        return _hold("prompt check already in progress — "
                     "press queued for the running check",
                     "single_flight_hold", True)
    pane_text = capture._deghost_pane_text(
        sock, sess, pane_text, kitty_socket=ksock, allow_default=True,
        pane_id=pane_id, conv=conv)
    if (not verdict._pane_shows_active_markers(pane_text)
            and verdict._pane_has_buffered_input(pane_text)):
        return _hold("has unsubmitted input in the composer — "
                     "submit or clear it first",
                     "buffered_hold")
    # Fast status (no stillness sleep): the stages re-verify with
    # stillness before forcing. Bypass covers busy force only — the idle leg
    # holds without spend so the in-flight sibling drafts cleanly without double-gen waste.
    if (verdict._terminal_status(pane_text) == "running"
            and not verdict._pane_looks_starting(pane_text)):
        # No-spend guard, same as the uncontested entry: a prompt
        # already dispatched to this session moments ago means this
        # press duplicates the sibling's live draft, not a new
        # instruction — hold instead of paying for a second
        # generation (the Alt+A x2 double-gen).
        nudge_keys = state_mod._no_spend_candidates(
            sock, sess, ksock or "", pane_id or "")
        window_sec = state_mod.no_spend_window_for(
            sock, sess, ksock or "", pane_id or "")
        if any(state_mod._no_spend_recent(k, window_sec)
               for k in nudge_keys):
            state_mod._consume_busy_force(key)
            return _hold(f"prompt already dispatched moments ago — "
                         "press again after it lands",
                         "handoff_inhibit")
        return _run_trigger_pipeline_stages(
            sess, sock, conv, ksock, window_id, harness,
            enter, enabled, now, out,
            goal_wo=goal_wo, goal_eval_fn=goal_eval_fn,
            surface_note=surface_note, pane_id=pane_id)
    return _hold("press queued — the running check will deliver it",
                 "single_flight_hold", True)


def _run_trigger_pipeline_stages(sess: str, sock: str, conv: str,
                                 ksock: Optional[str], window_id,
                                 harness: str, enter: bool, enabled: bool,
                                 now: int, out: Dict[str, Any],
                                 goal_wo: str = "",
                                 goal_eval_fn=None,
                                 surface_note: str = "",
                                 pane_id: str = "") -> Dict[str, Any]:
    """Shared Alt+A pipeline stages: capture → status → arm/nudge.

    Local focused triggers and direct remote drives run the same
    stages; only the cue differs. The caller (the `_run_trigger_pipeline`
    wrapper) holds this session's single-flight lease. Mutates and returns out.
    """
    key = _pipeline_key(sock, sess, ksock=ksock, pane_id=pane_id)
    goal_wo = (goal_wo or "").strip()
    if goal_wo:
        out["goal"] = {"wo": goal_wo, "verdict": None}
    pane_text, is_window, cap_err = capture._capture_agent_text(
        sock, sess, conv, allow_default=True, kitty_socket=ksock,
        pane_id=pane_id)
    if cap_err:
        out["message"] = f"Cannot read {_display_session(sess)}: {cap_err}"
        if (surface_note or "").strip():
            out["message"] += f" — {surface_note.strip()}"
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        audit._audit_log("trigger", {"session": sess, "socket": sock,
                               "outcome": "cannot_read", "error": cap_err,
                               "message": out["message"]})
        return out

    # Deghost before status: the nudge verdict classifies deghosted
    # text, and allow_completed derives from THIS status. Classifying
    # raw text here reads every ghost pane as running→idle, so the
    # nudge's completed verdict statically refuses (bare "task
    # completed" on every press) and the two-press override never
    # arms. Ghost is prefill, not a draft; real drafts survive
    # deghosting (cursor moved) and still hold below.
    pane_text = capture._deghost_pane_text(sock, sess, pane_text,
                                   kitty_socket=ksock, allow_default=True,
                                   pane_id=pane_id, conv=conv)

    # Staged-draft fast submit (`Alt+A` on an untouched Level 1 review draft):
    # If `pixied` or a prior `--no-enter` trigger staged an unsubmitted draft
    # on this surface and the composer still holds that exact draft, pressing
    # `Alt+A` submits it (`Enter`) immediately without LLM spend. If the
    # operator edited or cleared the draft, clear `staged_draft` so normal
    # buffered-input protection (`user_typing`) or fresh drafting applies.
    staged_rec = None
    if hasattr(state_mod, "get_staged_draft"):
        try:
            staged_rec = state_mod.get_staged_draft(
                sock, sess, ksock=ksock or "", pane_id=pane_id or ""
            )
        except Exception:
            staged_rec = None
    if isinstance(staged_rec, dict) and staged_rec.get("draft"):
        staged_text = str(staged_rec.get("draft") or "").strip()
        try:
            live_tail = (_read_statusline(
                sess, sock, conv, ksock=ksock, pane_id=pane_id
            ) or "").strip()
        except Exception:
            live_tail = ""
        norm_live = " ".join(live_tail.split())
        norm_staged = " ".join(staged_text.split())
        if norm_live and norm_staged and (
            norm_live == norm_staged or norm_live in norm_staged or norm_staged in norm_live
        ):
            t_str = _statusline_target(sess, sock, conv, window_id, ksock, pane_id=pane_id)
            sent_ok = False
            delivery = ""
            if t_str:
                kw = {"kitty_socket": ksock} if ksock and t_str.startswith("kitty:") else {}
                sent_ok, delivery = _trigger_send_keys(
                    t_str, "", enter=True, literal=True, allow_focus=False, **kw
                )
            if not sent_ok and sock not in ("window", "remote") and not (sess or "").startswith("kitty:"):
                try:
                    sent_ok = capture.send_keys_to_session(
                        pane_id or sess, "", socket=sock or "agy", allow_default=True, enter=True
                    )
                    delivery = f"tmux:{sock}:{pane_id or sess}"
                except Exception:
                    sent_ok = False
            if sent_ok:
                try:
                    state_mod.clear_staged_draft(sock, sess, ksock=ksock or "", pane_id=pane_id or "")
                except Exception:
                    pass
                out["triggered"] = True
                out["staged_submitted"] = True
                out["nudge"] = {
                    "nudged": True,
                    "sent": staged_text,
                    "enter": True,
                    "delivery": delivery,
                    "reason": "staged draft submitted",
                }
                out["message"] = f"Staged draft submitted → {_display_session(sess)}"
                out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
                audit._audit_log("trigger", {
                    "session": sess,
                    "socket": sock,
                    "outcome": "staged_submitted",
                    "delivery": delivery,
                    "message": out["message"],
                })
                return out
        else:
            try:
                state_mod.clear_staged_draft(sock, sess, ksock=ksock or "", pane_id=pane_id or "")
            except Exception:
                pass

    # Immediate confirm: adopt-or-type the first Pixie frame now —
    # before the stillness sleep, transcript fetches, and any verdict
    # network call — so the press lands visibly even if the operator
    # tabs out or enters overview. The first frame is CHECKING
    # (capture + status next), never DRAFTING: the label swaps to
    # drafting only when the draft call actually starts. Adopt
    # reuses a live line (sibling press typed it, or a previous
    # press left a terminal hold frame); collapse heals a stack to
    # one frame; a composer holding operator text gets nothing and
    # keeps its buffered hold below. The adopted line rides on
    # out["statusline"] so the nudge can clear exactly its own bytes
    # before sending the real prompt. A terminal frame adopted from
    # a previous press swaps back to checking for this run;
    # non-send exits below swap to their own terminal hold frame
    # (never abandon-to-empty) via _settle(frame).
    out["statusline"] = ""
    adopted = _adopt_statusline(sess, sock, conv, window_id,
                                ksock, pane_id)
    if adopted.get("typed"):
        out["statusline"] = str(adopted.get("line") or "")
    if out.get("statusline") in TERMINAL_STATUSLINES:
        swapped = _swap_statusline(sess, sock, out["statusline"],
                                   STATUSLINE_CHECKING, conv, window_id,
                                   ksock, pane_id)
        out["statusline"] = swapped.get("line") or ""

    def _settle(frame: str) -> None:
        if not out.get("statusline"):
            return
        if out["statusline"] == frame:
            return
        swapped = _swap_statusline(sess, sock, out["statusline"],
                                   frame, conv, window_id,
                                   ksock, pane_id)
        out["statusline"] = swapped.get("line") or ""

    def _abandon() -> None:
        if out.get("statusline"):
            _abandon_statusline(sess, sock, conv, window_id,
                                ksock, pane_id,
                                out.get("statusline") or "")
            out["statusline"] = ""

    def _set_drafting() -> None:
        # The draft network call is about to start: swap the adopted
        # CHECKING line to DRAFTING so the label tracks reality.
        # Best-effort — a failed swap keeps the checking frame and
        # the pipeline proceeds; the frame is feedback, not a gate.
        if out.get("statusline") == STATUSLINE_CHECKING:
            swapped = _swap_statusline(sess, sock, out["statusline"],
                                       STATUSLINE_DRAFTING, conv,
                                       window_id, ksock, pane_id)
            if swapped.get("swapped"):
                out["statusline"] = swapped.get("line") or ""

    status = verdict._terminal_status(
        pane_text,
        recapture=lambda: capture._capture_agent_text(
            sock, sess, conv, allow_default=True,
            kitty_socket=ksock, pane_id=pane_id)[0])
    if status == "running":
        # Markers first (rule 1 wins even under a buffered composer),
        # then the draft hold, then startup churn.
        if (not verdict._pane_shows_active_markers(pane_text)
                and verdict._pane_has_buffered_input(pane_text)):
            # Unsubmitted composer text: skip always, never arm — a
            # delayed auto-send would mash the operator's draft. They
            # must submit or clear it first. Not even x2 forces here.
            out["message"] = (f"{_display_session(sess)} has unsubmitted input "
                              "in the composer — submit or clear it first")
            out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
            audit._audit_log("trigger", {"session": sess, "socket": sock,
                                   "outcome": "buffered_hold",
                                   "status_pipeline": status,
                                   "status_nudge": "",
                                   "message": out["message"]})
            _abandon()
            return out
        # NOTE: buffered_hold above is the one skip that keeps
        # abandon-to-empty: the composer holds operator text, and any
        # adopted Pixie frame co-typed with it is operator-owned now.
        # Every other skip below settles to a terminal hold frame.
        starting = verdict._pane_looks_starting(pane_text)
        insisted = state_mod._take_trigger_insistence(key)
        second_pressed = bool(insisted or state_mod._busy_force_ready(key, now))
        if not second_pressed:
            try:
                fns = nudge._idle_override_fns()
                if fns is not None:
                    fp = fns["stable_override_fingerprint"](pane_text or "")
                    second_pressed = fns["_second_press_take"](
                        nudge._second_press_key(sock, sess, fp))
            except Exception:
                second_pressed = False
        if not starting and second_pressed:
            # Alt+A x2 on this busy session: the operator insisted —
            # force the follow-up in now (one shot, win or lose).
            state_mod._consume_busy_force(key)
            _set_drafting()
            res = nudge.maybe_nudge_idle_agent(
                sess, sock, harness=harness, conv=conv,
                window_id=window_id, bypass_cooldown=True,
                allow_completed=True, kitty_socket=ksock,
                explicit_trigger=True, allow_default=True,
                enter=enter, goal_wo=goal_wo,
                goal_eval_fn=goal_eval_fn, force=True,
                pane_id=pane_id, pane_snapshot=pane_text,
                snapshot_is_window=is_window,
                snapshot_status=status,
                statusline=out.get("statusline") or "")
            if res.get("goal") is not None:
                out["goal"] = res["goal"]
            return _finish_trigger_nudge(out, res, sess, sock, enter,
                                         forced=True,
                                         status_pipeline=status,
                                         status_nudge=res.get("status_nudge", ""),
                                         conv=conv, window_id=window_id,
                                         ksock=ksock, pane_id=pane_id,
                                         pane_text=pane_text)
        if not starting:
            # First press on a busy pane: arm x2 so the next press
            # within the window forces. Starting panes never arm —
            # there is no readable composer to aim at yet.
            state_mod._arm_busy_force(key, now)
        if not enabled or not enter:
            if starting:
                out["message"] = (f"{_display_session(sess)} is starting up — "
                                  "try again in a few seconds")
            elif not enter:
                out["message"] = (f"{_display_session(sess)} is busy — skipped "
                                  "(press Alt+A again to force-type for review)")
            else:
                out["message"] = (f"{_display_session(sess)} is busy — skipped "
                                  "(press Alt+A again to force)")
            out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
            audit._audit_log("trigger", {"session": sess, "socket": sock,
                                   "outcome": ("starting_skip" if starting
                                               else "busy_skip"),
                                   "status_pipeline": status,
                                   "status_nudge": "",
                                   "message": out["message"]})
            _settle(STATUSLINE_STARTING if starting else STATUSLINE_BUSY)
            return out
        try:
            nudge_key = f"{sock}:{sess}"
            st = state_mod.get_auto_state()
            st.setdefault("pending_nudges", {})[nudge_key] = {
                "armed_at": now, "session": sess, "socket": sock,
                "harness": harness, "conv": conv,
                "window_id": window_id,
                "kitty_socket": ksock or "",
                "explicit": True,
                "pane_id": pane_id or "",
            }
            st["last_action"] = f"prompt_armed_{sess}"
            state_mod.save_auto_state(st)
        except Exception:
            pass
        out["armed"] = True
        if starting:
            out["message"] = (f"{_display_session(sess)} is starting up — "
                              "prompt trigger armed, will inject when settled")
        else:
            out["message"] = (f"{_display_session(sess)} is busy — prompt trigger "
                              "armed, will inject when idle "
                              "(press Alt+A again to force now)")
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        audit._audit_log("trigger", {"session": sess, "socket": sock,
                               "outcome": "armed",
                               "status_pipeline": status,
                               "status_nudge": "",
                               "message": out["message"]})
        _settle(STATUSLINE_ARMED)
        return out

    if not status:
        out["message"] = f"Classifier unavailable — {sess} left alone"
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        audit._audit_log("trigger", {"session": sess, "socket": sock,
                               "outcome": "no_classifier",
                               "status_pipeline": "",
                               "status_nudge": "",
                               "message": out["message"]})
        _settle(STATUSLINE_HELD)
        return out

    # Idle AND turn-complete panes both reach the pipeline on an explicit
    # press (completed is a proper idle time); the verdict — not a static
    # refusal — decides whether a prompt is warranted.
    _set_drafting()
    res = nudge.maybe_nudge_idle_agent(sess, sock, harness=harness,
                                 conv=conv,
                                 window_id=window_id,
                                 bypass_cooldown=True,
                                 allow_completed=(status == "completed"),
                                 kitty_socket=ksock,
                                 explicit_trigger=True,
                                 allow_default=True,
                                 enter=enter,
                                 goal_wo=goal_wo,
                                 goal_eval_fn=goal_eval_fn,
                                 pane_id=pane_id,
                                 pane_snapshot=pane_text,
                                 snapshot_is_window=is_window,
                                 snapshot_status=status,
                                 statusline=out.get("statusline") or "")
    if res.get("goal") is not None:
        out["goal"] = res["goal"]
    return _finish_trigger_nudge(out, res, sess, sock, enter,
                                 status_pipeline=status,
                                 status_nudge=res.get("status_nudge", ""),
                                 conv=conv, window_id=window_id,
                                 ksock=ksock, pane_id=pane_id,
                                 pane_text=pane_text)


# Completion-marker evidence for the done frame (mirrors the
# cascade's completion rule: no bare "Worked for" — turn timing is
# not task completion). Pre-compiled literals; the pane check is a
# cheap substring scan, not a second classification.
_DONE_MARKERS = ("Recap", "ALL ", " TESTS PASSED", "tests passed",
                 "verified clean", "exit 0", "exit code 0",
                 "Two things to know")


def _pane_has_completion_marker(pane_text: str) -> bool:
    """True when the pane carries explicit task-completion language."""
    tail = "\n".join((pane_text or "").splitlines()[-15:])
    return any(m in tail for m in _DONE_MARKERS)


def _finish_trigger_nudge(out: Dict[str, Any], res: Dict[str, Any],
                          sess: str, sock: str, enter: bool,
                          forced: bool = False,
                          status_pipeline: str = "",
                          status_nudge: str = "",
                          conv: str = "",
                          window_id=None,
                          ksock: Optional[str] = None,
                          pane_id: str = "",
                          pane_text: str = "") -> Dict[str, Any]:
    """Fold a nudge result into the trigger report (idle + x2 legs).

    Shared by the idle leg and the Alt+A x2 busy-force leg; only the
    success wording and audit outcome differ. Mutates and returns out.
    Both stage statuses ride the audit row (WO-AUTO-015) so a future
    split shows up in `agent auto audit` instead of bare reasons.
    On a nudge_hold (nothing sent), an adopted statusline settles to
    a terminal frame so the pane shows status + the repeat hint: the
    done frame when the hold rides a completed status AND the pane
    carries explicit completion-marker evidence (press 1 armed the
    progression override; press 2 fires it), the generic held frame
    otherwise — a bare completed label with no marker evidence is a
    suspected false positive and never earns the done frame.
    A sent prompt already cleared it via clear-before-send.
    """
    key = _pipeline_key(sock, sess, ksock=ksock, pane_id=pane_id)
    state_mod._disarm_pending_nudge(key)
    if key != f"{sock}:{sess}":
        state_mod._disarm_pending_nudge(f"{sock}:{sess}")
    if not res.get("nudged") and out.get("statusline"):
        if forced:
            _abandon_statusline(sess, sock, conv, window_id, ksock, pane_id, out.get("statusline") or "")
            out["statusline"] = ""
        else:
            completed_hold = ((status_nudge or status_pipeline) == "completed"
                              and _pane_has_completion_marker(pane_text))
            frame = STATUSLINE_DONE if completed_hold else STATUSLINE_HELD
            if out["statusline"] != frame:
                swapped = _swap_statusline(sess, sock, out["statusline"],
                                           frame, conv, window_id,
                                           ksock, pane_id)
                out["statusline"] = swapped.get("line") or ""
    out["triggered"] = bool(res.get("nudged"))
    if forced:
        out["forced"] = True
    out["nudge"] = {k: res.get(k) for k in
                    ("nudged", "reason", "sent", "model", "delivery",
                     "enter", "verified", "goal")
                    if res.get(k) is not None}
    if status_pipeline or status_nudge:
        out["status_pipeline"] = status_pipeline
        out["status_nudge"] = status_nudge
    if res.get("nudged"):
        if enter:
            if hasattr(state_mod, "clear_staged_draft"):
                try:
                    state_mod.clear_staged_draft(sock, sess, ksock=ksock or "", pane_id=pane_id or "")
                except Exception:
                    pass
            out["message"] = (f"Prompt forced → {_display_session(sess)} (busy override)"
                              if forced else
                              f"Prompt injected → {_display_session(sess)}")
        else:
            draft = str(res.get("sent") or "").replace("\n", " ").strip()
            if draft and hasattr(state_mod, "set_staged_draft"):
                try:
                    state_mod.set_staged_draft(
                        sock, sess, draft, ksock=ksock or "", pane_id=pane_id or "", workflow="trigger"
                    )
                except Exception:
                    pass
            preview = f": {draft[:100]}" if draft else ""
            if len(draft) > 100:
                preview += "…"
            tag = ("(forced review, then Enter to send)"
                   if forced else
                   "(review, then Enter to send)")
            out["message"] = f"Prompt typed → {_display_session(sess)} {tag}{preview}"
    else:
        out["message"] = f"{_display_session(sess)}: {res.get('reason', 'no nudge')}"
    out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
    audit._audit_log("trigger", {"session": sess, "socket": sock,
                           "outcome": ("forced" if forced and res.get("nudged")
                                       else "injected" if res.get("nudged")
                                       else "nudge_hold"),
                           "message": out["message"],
                           "status_pipeline": status_pipeline,
                           "status_nudge": status_nudge,
                           "delivery": (res.get("nudge") or {}).get("delivery"),
                           "verified": (res.get("nudge") or {}).get("verified")})
    return out

def trigger_remote_session(host: str, session: str,
                           enter: bool = True, goal_wo: str = "",
                           goal_eval_fn=None) -> Dict[str, Any]:
    """Direct-drive Alt+A for one remote session over SSH.

    Cues remote:<host>/<session> explicitly (no focus involved — the
    operator names the target), then runs the same capture → status →
    arm/nudge pipeline as a local press. Auto ON arms on busy panes
    (the sweep loop fires them through the remote legs); Auto OFF is
    a single shot. goal_wo binds a work order (sticky per session).
    """
    now = int(time.time())
    try:
        state = state_mod.get_auto_state()
    except Exception:
        state = {}
    enabled = bool((state or {}).get("enabled", False))
    host = _normalize_host(host)
    target = f"remote:{host}/{(session or '').strip()}"
    out: Dict[str, Any] = {
        "triggered": False, "armed": False, "enabled": enabled,
        "mode": "timed" if enabled else "single-shot",
        "session": target, "socket": "remote",
        "remote_host": (host or "").strip(),
        "harness": "remote", "timestamp": now,
        "enter": enter,
    }
    if not (host or "").strip() or not (session or "").strip():
        out["message"] = "Remote trigger needs a host and a session"
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        return out
    try:
        cue = cue_mod.cue_active_agent(target_id=target, source="manual")
    except Exception as e:
        cue = {"success": False, "message": f"{type(e).__name__}: {e}"[:120]}
    cued = cue.get("cued_agent") or {} if cue.get("success") else {}
    if not cued.get("session"):
        out["message"] = (f"Cannot cue {_display_session(target)}: "
                           f"{cue.get('message', 'cue failed')}")
        out["notified"] = audit._notify_summary("Prompt Trigger", out["message"])
        return out
    goal_wo = (goal_wo or "").strip()
    if goal_wo:
        try:
            state_mod.set_session_goal("remote", cued.get("session", target), goal_wo)
        except Exception:
            pass
    else:
        goal_wo = state_mod.get_session_goal("remote", cued.get("session", target))
    return _run_trigger_pipeline(
        cued.get("session", target), "remote", "",
        None, cued.get("window_id"),
        cued.get("harness", "") or "remote",
        enter, enabled, now, out,
        goal_wo=goal_wo, goal_eval_fn=goal_eval_fn,
        surface_note=cued.get("surface_note", "") or "")

def trigger_prompt_fleet(hosts: List[str],
                         enter: bool = True,
                         goal_wo: str = "",
                         loose: bool = False) -> Dict[str, Any]:
    """Alt+A everywhere: local focused trigger plus parallel fan-out legs per host."""
    clean = [_normalize_host(h) for h in (hosts or [])
             if _normalize_host(h)]
    try:
        local = trigger_prompt_gen(enter=enter, goal_wo=goal_wo,
                                   strict_focus=not loose)
    except Exception as e:
        local = {"triggered": False,
                 "message": f"local trigger failed: {type(e).__name__}"}

    def _trigger_one(h: str) -> Dict[str, Any]:
        return sync.run_remote_trigger(h, enter=enter, goal_wo=goal_wo)

    if len(clean) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(clean), 8)) as ex:
            remotes = list(ex.map(_trigger_one, clean))
    else:
        remotes = [_trigger_one(h) for h in clean]
    return {"local": local, "remotes": remotes,
            "timestamp": int(time.time())}

def inject_grill_me(session: Optional[str] = None, socket: str = "agy",
                    allow_default: bool = False) -> bool:
    """Directly auto-enter the per-harness interview command (/grill for
    muse, /grill-me default) into the cued agent or specified session."""
    target_session = session
    target_sock = socket
    if not target_session:
        state = state_mod.get_auto_state()
        cued = state.get("cued_agent")
        if cued and cued.get("session"):
            target_session = cued["session"]
            target_sock = cued.get("socket", "agy")

    if not target_session:
        return False

    cmd = cue_mod.grill_command_for_session(target_session, target_sock,
                                    allow_default=allow_default)
    return capture.send_keys_to_session(target_session, f"{cmd}\n",
                                socket=target_sock,
                                allow_default=allow_default)
