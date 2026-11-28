#!/usr/bin/env python3
"""agent_auto_state.py — Auto state store, toggles, debounce, goals.

Atomic state file (+ fallback mirror), every pure mode toggle, the
prompt/session debounce caches, pending-nudge store ops, and sticky
session-goal bindings. Depends on agent_auto_base + agent_auto_audit
only. Re-exported through the agent_auto facade.
"""

import contextlib
import copy
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_audit as audit

AUTO_LEVEL_OFF = 0
AUTO_LEVEL_APPROVALS = 1
AUTO_LEVEL_AUTO = 2
AUTO_LEVEL_DEFAULT_ON = 2

AUTO_LEVEL_NAMES = {
    AUTO_LEVEL_OFF: "off",
    AUTO_LEVEL_APPROVALS: "approvals",
    AUTO_LEVEL_AUTO: "auto",
}


def auto_level_name(level: Any) -> str:
    """Human name for an auto level (0 off, 1 approvals, 2+ auto)."""
    try:
        n = int(level)
    except (TypeError, ValueError):
        return "off"
    if n <= 0:
        return "off"
    if n == 1:
        return "approvals"
    return "auto"


def surface_key(sock: str, sess: str) -> str:
    """Stable per-surface key (same scheme as session goals/nudges)."""
    return f"{sock or ''}:{sess or ''}"


def parse_surface_pin(text: str) -> str:
    """Validate a kitty RC socket pin for an override (or ValueError).

    RC-shaped pins (`unix:…` or `*.sock`) only — the same shape the
    cue pins travel in. A typo'd pin would never match at lookup
    time, silently stranding the override, so it is rejected here.
    """
    pin = (text or "").strip()
    if pin.startswith("unix:") or pin.endswith(".sock"):
        return pin
    raise ValueError(
        f"invalid kitty socket pin: {text!r} (want unix:… or *.sock)")


def parse_surface_key(text: str) -> Optional[tuple]:
    """Parse a CLI surface reference into (sock, sess).

    Accepts `sock/sess`, `sock:sess`, `kitty:N`, `window:N`,
    `window-N`, `pty:name`, `tmux:sock/sess`, `remote:h/s`.
    Bare names and `agent:` ids are refused (None) — ambiguous or
    unstable. Never raises.
    """
    try:
        t = (text or "").strip()
    except Exception:
        return None
    if not t:
        return None
    if t.startswith("remote:"):
        rest = t[len("remote:"):]
        if "/" in rest and rest.split("/", 1)[0] and rest.split("/", 1)[1]:
            return ("remote", t)
        return None
    if t.startswith("agent:"):
        return None
    if t.startswith("kitty:") and len(t) > len("kitty:"):
        return ("window", t)
    if t.startswith("pty:") and len(t) > len("pty:"):
        return ("pty", t[len("pty:"):])
    if t.startswith("tmux:"):
        rest = t[len("tmux:"):]
        if "/" in rest:
            sock, _, sess = rest.partition("/")
            if sock.strip() and sess.strip():
                return (sock.strip(), sess.strip())
        return None
    if t.startswith("window-") and len(t) > len("window-"):
        return ("window", t)
    if t.startswith("window:") and len(t) > len("window:"):
        return ("window", f"window-{t[len('window:'):].strip()}")
    if t.startswith("niri:") and len(t) > len("niri:"):
        return ("window", f"window-{t[len('niri:'):].strip()}")
    if "/" in t:
        sock, _, sess = t.partition("/")
        if sock.strip() and sess.strip() and ":" not in sock:
            return (sock.strip(), sess.strip())
        return None
    if ":" in t:
        sock, _, sess = t.partition(":")
        if sock.strip() and sess.strip():
            return (sock.strip(), sess.strip())
    return None


DEFAULT_STATE: Dict[str, Any] = {
    "enabled": False,
    "auto_level": AUTO_LEVEL_OFF,
    "last_auto_level": AUTO_LEVEL_DEFAULT_ON,
    "surface_levels": {},
    "auto_advance": True,
    "auto_interview": True,
    "interview_strategy": "recommended",  # "recommended", "first", "prompt"
    "pixie_flows_enabled": True,
    "choice_mode": "impulse",  # "gut", "impulse", "llm", "manual"
    "classifier_interject": True,
    "classifier_model": None,
    "single_turn_model": None,
    "workers_enabled": False,
    "workers_max": 3,
    "workers": [],
    "nervous_steering": True,
    "steering_runner": "typescript",  # "typescript" | "python"
    "last_steering_type": None,  # "input" | "steer_prompt"
    "follow_focus": False,
    "latched": False,
    "latched_at": 0,
    "cued_agent": None,
    "cued_at": 0,
    "last_sweep_ts": 0,
    "last_action": "initialized",
    "last_interject": None,
    "last_follow_error": None,
    "session_progress": {},
    "staged_drafts": {},
    "history": [],
}

# Debounce lock: prevents duplicate key-presses across rapid sweeps while terminal screen repaints
PROMPT_DEBOUNCE_COOLDOWN = 1.5  # seconds

#: Default Alt+A x2 no-spend window (seconds): a second press inside
#: this window after a recorded send holds without a fresh verdict /
#: draft generation. Tunable per surface via set_surface_no_spend_window.
DEFAULT_NO_SPEND_WINDOW_SEC = 60.0
#: Bounds for the per-surface override (10s floor keeps a genuine
#: follow-up reachable; 1h ceiling keeps the record meaningful).
NO_SPEND_WINDOW_MIN_SEC = 10.0
NO_SPEND_WINDOW_MAX_SEC = 3600.0


def _no_spend_candidates(sock: str, sess: str, ksock: str = "",
                         pane_id: str = "") -> list:
    """Ordered no-spend record keys for one press (most specific first).

    Mirrors _pipeline_key: kitty RC pins and tmux pane ids scope the
    surface, so a send recorded for pane A never holds pane B. The
    coarse sock:session key stays last as a fallback for records
    written before scoping existed. Never raises.
    """
    try:
        keys = []
        if ksock and (sess or "").startswith("kitty:"):
            keys.append(f"{sock}:{sess}@{ksock}")
        if pane_id and not (sess or "").startswith("kitty:"):
            keys.append(f"{sock}:{sess}:{pane_id}")
        keys.append(f"{sock}:{sess}")
        seen = []
        for k in keys:
            if k and k not in seen:
                seen.append(k)
        return seen
    except Exception:
        return [f"{sock}:{sess}"]


def _no_spend_recent(key: str, cooldown_sec: float) -> bool:
    """True when key was nudged within cooldown (never raises)."""
    try:
        return bool(_session_nudged_recently(key, cooldown_sec=cooldown_sec))
    except Exception:
        return False


def no_spend_window_for(sock: str, sess: str, ksock: str = "",
                        pane_id: str = "") -> float:
    """No-spend window (seconds) in force for one surface.

    The surface override wins when present and in bounds; otherwise
    the default. ksock/pane_id scope the lookup exactly like the
    pipeline key so kitty windows and tmux panes tune independently.
    Never raises; doubt means the default.
    """
    try:
        st = get_auto_state() or {}
        levels = st.get("surface_levels") or {}
        for key in _no_spend_candidates(sock, sess, ksock, pane_id):
            rec = levels.get(key) or levels.get(surface_key(sock or "", sess or ""))
            if not isinstance(rec, dict):
                continue
            val = float(rec.get("no_spend_window", DEFAULT_NO_SPEND_WINDOW_SEC))
            if NO_SPEND_WINDOW_MIN_SEC <= val <= NO_SPEND_WINDOW_MAX_SEC:
                return val
    except Exception:
        pass
    return float(DEFAULT_NO_SPEND_WINDOW_SEC)


def set_surface_no_spend_window(sock: str, sess: str, seconds: Any) -> Dict[str, Any]:
    """Pin a per-surface Alt+A x2 no-spend window (seconds).

    Raises ValueError on an empty socket/session or an out-of-bounds
    value. Merges into the existing surface record (level preserved).
    """
    sock = (sock or "").strip()
    sess = (sess or "").strip()
    if not sock or not sess:
        raise ValueError("surface needs a socket and a session (e.g. muse/devsess or kitty:1)")
    try:
        val = float(str(seconds).strip())
    except (TypeError, ValueError, AttributeError):
        raise ValueError(f"invalid no-spend window: {seconds!r} (want {NO_SPEND_WINDOW_MIN_SEC:g}-{NO_SPEND_WINDOW_MAX_SEC:g} seconds)")
    if not (NO_SPEND_WINDOW_MIN_SEC <= val <= NO_SPEND_WINDOW_MAX_SEC):
        raise ValueError(f"invalid no-spend window: {seconds!r} (want {NO_SPEND_WINDOW_MIN_SEC:g}-{NO_SPEND_WINDOW_MAX_SEC:g} seconds)")
    state = get_auto_state() or {}
    levels = state.setdefault("surface_levels", {})
    rec = dict(levels.get(surface_key(sock, sess)) or {})
    rec["no_spend_window"] = val
    rec["no_spend_window_set_at"] = int(time.time())
    levels[surface_key(sock, sess)] = rec
    state["last_action"] = f"no_spend_window_{sess}_{val:g}"
    save_auto_state(state)
    audit._audit_log("no_spend_window", {"socket": sock, "session": sess,
                                         "window_sec": val})
    return {"socket": sock, "session": sess, "no_spend_window": val,
            "key": surface_key(sock, sess)}
class _PromptDebounceDict(dict):
    """In-memory prompt debounce cache that cascades .clear() to persisted state."""
    def clear(self):
        super().clear()
        try:
            st = get_auto_state()
            if st and "prompt_debounces" in st:
                st["prompt_debounces"].clear()
                save_auto_state(st)
        except Exception:
            pass

_PROMPT_DEBOUNCE_CACHE: Dict[str, float] = _PromptDebounceDict()
# Sentinel prefix for per-session nudge timestamps, stored in the same
# cache so existing hygiene (clear/prune) covers both. Real hashes are
# hex or steer:/readback: prefixed, so "\x00sess:" can never collide.
_SESSION_DEBOUNCE_PREFIX = "\x00sess:"

PENDING_NUDGE_TTL_SEC = 1800

# Alt+A x2 busy-force window: a first press on a busy pane arms the
# session key; a second press within the TTL forces the prompt in.
# 10 minutes mirrors the completed-pane progression override.
BUSY_FORCE_TTL_SEC = 600

# Explicit-verdict memo window: an Alt+A press whose model verdict
# held (needs_nudge=false) records the digest + reason, so a second
# press on the same pane within the TTL holds with the memoized
# verdict instead of paying for a fresh model call. Short on
# purpose: any real pane or transcript change misses the digest and
# re-verdicts fresh, so staleness is bounded by the TTL. This is NOT
# the sweep verdict cache (WO-AUTO-006 rule 3 keeps explicit
# triggers out of that cache): memos only ever repeat a verdict the
# operator's own press already paid for, never a sweep's.
EXPLICIT_MEMO_TTL_SEC = 120
EXPLICIT_MEMO_MAX_ENTRIES = 32
_EXPLICIT_MEMO_SECTION = "explicit_verdict_memos"


def _ensure_state_dir():
    os.makedirs(base.PIXOS_CONFIG_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(base.FALLBACK_STATE_FILE), exist_ok=True)


_LOCK_TLS = threading.local()
_LAST_WAYBAR_SIGNAL_TS: float = 0.0


def _state_lock_path() -> str:
    state_file = base.STATE_FILE or os.path.join(base.PIXOS_CONFIG_DIR, "agent_auto_state.json")
    return f"{state_file}.lock"


@contextlib.contextmanager
def locked_auto_state(notify_waybar: bool = True) -> Iterator[Dict[str, Any]]:
    """Acquire an exclusive POSIX flock across a read-modify-write state cycle.

    Re-entrant within the same thread so nested state helpers never self-deadlock.
    """
    _ensure_state_dir()
    depth = getattr(_LOCK_TLS, "depth", 0)
    if depth > 0:
        st = getattr(_LOCK_TLS, "state", None)
        if st is None:
            st = get_auto_state()
            _LOCK_TLS.state = st
        yield st
        if notify_waybar:
            _LOCK_TLS.notify_waybar = True
        return

    lock_path = _state_lock_path()
    lock_fd = None
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    except Exception:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except Exception:
                pass
            lock_fd = None

    _LOCK_TLS.depth = 1
    _LOCK_TLS.notify_waybar = bool(notify_waybar)
    try:
        st = get_auto_state()
        _LOCK_TLS.state = st
        yield st
        save_auto_state(st, notify_waybar=bool(getattr(_LOCK_TLS, "notify_waybar", notify_waybar)))
    finally:
        _LOCK_TLS.depth = 0
        _LOCK_TLS.state = None
        _LOCK_TLS.notify_waybar = False
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                os.close(lock_fd)
            except Exception:
                pass


_STATE_CACHE_LOCK = threading.Lock()
_STATE_CACHE: Dict[str, tuple] = {}


def get_auto_state() -> Dict[str, Any]:
    """Load the current agent auto and orchestration state."""
    _ensure_state_dir()
    for path in (base.STATE_FILE, base.FALLBACK_STATE_FILE):
        if not path:
            continue
        try:
            st = os.stat(path)
        except OSError:
            with _STATE_CACHE_LOCK:
                _STATE_CACHE.pop(path, None)
            continue
        if not os.path.isfile(path):
            continue
        cache_key = (path, st.st_ino, st.st_mtime_ns, st.st_size)
        with _STATE_CACHE_LOCK:
            cached = _STATE_CACHE.get(path)
            if cached is not None and cached[0] == cache_key:
                return copy.deepcopy(cached[1])
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            merged = copy.deepcopy(DEFAULT_STATE)
            merged.update(data)
            if "auto_level" not in data:
                # Pre-level states: ON means full auto, OFF means off.
                merged["auto_level"] = (
                    AUTO_LEVEL_DEFAULT_ON if merged.get("enabled")
                    else AUTO_LEVEL_OFF)
            with _STATE_CACHE_LOCK:
                _STATE_CACHE[path] = (cache_key, copy.deepcopy(merged))
            return merged
        except Exception:
            pass
    return copy.deepcopy(DEFAULT_STATE)


def _get_auto_state_readonly() -> Dict[str, Any]:
    """Read-only state accessor (backed by mtime-cached get_auto_state())."""
    return get_auto_state()


def save_auto_state(state: Dict[str, Any], notify_waybar: bool = True) -> None:
    """Save the agent auto state and optionally signal Waybar to update.

    Writes are atomic (temp file + rename) so concurrent readers — gate
    checks in every engine — never observe torn JSON mid-write.
    """
    _ensure_state_dir()
    payload = json.dumps(state, indent=2)
    for path in (base.STATE_FILE, base.FALLBACK_STATE_FILE):
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
        with _STATE_CACHE_LOCK:
            _STATE_CACHE.pop(path, None)
    if notify_waybar:
        signal_waybar()


def signal_waybar(debounced: bool = False, min_interval_sec: float = 0.25) -> None:
    """Send RTMIN+22 (Signal 22) to waybar to refresh the agent-auto module."""
    global _LAST_WAYBAR_SIGNAL_TS
    now = time.time()
    if debounced and (now - _LAST_WAYBAR_SIGNAL_TS) < min_interval_sec:
        return
    _LAST_WAYBAR_SIGNAL_TS = now
    try:
        from common.waybar import signal_waybar as _signal
    except ImportError:
        try:
            from waybar import signal_waybar as _signal  # top-level identity
        except ImportError:
            _signal = None
    if _signal is not None:
        _signal(22)
        return
    try:
        subprocess.run(["pkill", "-RTMIN+22", "waybar"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def set_auto_mode(enabled: bool) -> Dict[str, Any]:
    """Enable or disable agent auto mode.

    Disabling records the current nonzero level; enabling restores it
    (default full auto) so an approvals-only surface keeps its mode
    across a mod+a toggle cycle instead of widening to level 2.
    """
    state = get_auto_state()
    state["enabled"] = bool(enabled)
    if enabled:
        try:
            restore = int(state.get("last_auto_level",
                                    AUTO_LEVEL_DEFAULT_ON)
                          or AUTO_LEVEL_DEFAULT_ON)
        except (TypeError, ValueError):
            restore = AUTO_LEVEL_DEFAULT_ON
        state["auto_level"] = max(1, restore)
    else:
        try:
            cur = int(state.get("auto_level", AUTO_LEVEL_OFF) or 0)
        except (TypeError, ValueError):
            cur = AUTO_LEVEL_OFF
        if cur > 0:
            state["last_auto_level"] = cur
        state["auto_level"] = AUTO_LEVEL_OFF
    state["last_action"] = f"mode_{'enabled' if enabled else 'disabled'}"
    state.setdefault("history", []).append({
        "action": state["last_action"],
        "timestamp": int(time.time()),
    })
    state["history"] = state["history"][-50:]
    save_auto_state(state)
    audit._audit_log("toggle", {"enabled": bool(enabled)})
    return state


def toggle_auto_mode() -> Dict[str, Any]:
    """Toggle agent auto mode on or off."""
    state = get_auto_state()
    return set_auto_mode(not state.get("enabled", False))


CHOICE_MODE_ORDER = ("gut", "impulse", "llm", "manual")


def is_pixie_flows_enabled(state: Optional[Dict[str, Any]] = None) -> bool:
    """True when Pixie flow automation is enabled in state."""
    st = state if isinstance(state, dict) else get_auto_state()
    return bool((st or {}).get("pixie_flows_enabled", True))


def set_pixie_flows_enabled(enabled: bool) -> Dict[str, Any]:
    """Enable or disable Pixie flow automation."""
    state = get_auto_state()
    state["pixie_flows_enabled"] = bool(enabled)
    state["last_action"] = f"pixie_flows_{'enabled' if enabled else 'disabled'}"
    state.setdefault("history", []).append({
        "action": state["last_action"],
        "timestamp": int(time.time()),
    })
    state["history"] = state["history"][-50:]
    save_auto_state(state)
    audit._audit_log("pixie_flows_toggle", {"enabled": bool(enabled)})
    return state


def toggle_pixie_flows() -> Dict[str, Any]:
    """Toggle Pixie flow automation ON/OFF."""
    state = get_auto_state()
    return set_pixie_flows_enabled(not state.get("pixie_flows_enabled", True))


def get_choice_mode(state: Optional[Dict[str, Any]] = None) -> str:
    """Active choice-tree mode: gut | impulse | llm | manual."""
    st = state if isinstance(state, dict) else get_auto_state()
    mode = str((st or {}).get("choice_mode") or "impulse").strip().lower()
    return mode if mode in CHOICE_MODE_ORDER else "impulse"


def set_choice_mode(mode: str) -> Dict[str, Any]:
    """Set choice-tree evaluation mode (gut, impulse, llm, manual)."""
    clean = str(mode or "").strip().lower()
    if clean not in CHOICE_MODE_ORDER:
        raise ValueError(f"invalid choice_mode {mode!r} (want one of: {', '.join(CHOICE_MODE_ORDER)})")
    state = get_auto_state()
    state["choice_mode"] = clean
    state["last_action"] = f"choice_mode_{clean}"
    state.setdefault("history", []).append({
        "action": state["last_action"],
        "timestamp": int(time.time()),
    })
    state["history"] = state["history"][-50:]
    save_auto_state(state)
    audit._audit_log("choice_mode", {"mode": clean})
    return state


def cycle_choice_mode() -> Dict[str, Any]:
    """Cycle choice-tree mode: gut -> impulse -> llm -> manual -> gut."""
    cur = get_choice_mode()
    idx = CHOICE_MODE_ORDER.index(cur) if cur in CHOICE_MODE_ORDER else 0
    nxt = CHOICE_MODE_ORDER[(idx + 1) % len(CHOICE_MODE_ORDER)]
    return set_choice_mode(nxt)


def _global_level(state: Optional[Dict[str, Any]] = None) -> int:
    """Global auto level from state (missing key migrates from enabled).

    The master `enabled` toggle disposes: a disabled gate reads level 0
    however stale `auto_level` is, so level-gated legs hold exactly like
    toggle-gated legs (split-gate fix 2026-11-02).
    """
    try:
        st = state if isinstance(state, dict) else get_auto_state()
        if not (st or {}).get("enabled", False):
            return AUTO_LEVEL_OFF
        if "auto_level" in (st or {}):
            return max(0, int((st or {}).get("auto_level") or 0))
        return AUTO_LEVEL_DEFAULT_ON
    except (TypeError, ValueError):
        return AUTO_LEVEL_OFF
    except Exception:
        return AUTO_LEVEL_OFF


def get_auto_level(state: Optional[Dict[str, Any]] = None) -> int:
    """Global auto level: 0 off, 1 approvals, 2+ full auto."""
    return _global_level(state)


def set_auto_level(mode: Any) -> Dict[str, Any]:
    """Set the global auto level (0, 1, 2 — on/off aliases accepted).

    Level 0 holds every injection; 1 fires benign gate approvals and
    inbox allows only; 2+ runs full facilitation (approvals plus
    interviews, nudges, and rescue). Values above 2 are stored as
    given and behave as full auto (reserved for future tiers).
    The legacy `enabled` flag mirrors level > 0 so every existing
    gate reader keeps working; per-surface overrides stay untouched.
    """
    raw = mode
    if isinstance(raw, bool):
        n = AUTO_LEVEL_DEFAULT_ON if raw else AUTO_LEVEL_OFF
    elif isinstance(raw, (int, float)):
        n = int(raw)
    else:
        text = str(raw or "").strip().lower()
        if text in ("on", "enable", "enabled", "auto", "true", "yes"):
            n = AUTO_LEVEL_DEFAULT_ON
        elif text in ("off", "disable", "disabled", "false", "no"):
            n = AUTO_LEVEL_OFF
        else:
            try:
                n = int(text)
            except (TypeError, ValueError):
                raise ValueError(f"invalid auto level: {raw!r} (want 0, 1, 2, on, or off)")
    n = max(0, n)
    state = get_auto_state()
    state["auto_level"] = n
    state["enabled"] = n > 0
    if n > 0:
        state["last_auto_level"] = n
    state["last_action"] = f"level_{n}_{auto_level_name(n)}"
    state.setdefault("history", []).append({
        "action": state["last_action"],
        "timestamp": int(time.time()),
    })
    state["history"] = state["history"][-50:]
    save_auto_state(state)
    audit._audit_log("toggle", {"enabled": n > 0, "level": n})
    return state


def effective_auto_level(sock: str, sess: str,
                         kitty_socket: Optional[str] = None,
                         state: Optional[Dict[str, Any]] = None) -> int:
    """Auto level in force for one surface (window/tmux pane id).

    The surface override wins when present; otherwise the global
    level applies. Global 0 forces 0 everywhere (the single global
    gate still disposes). A kitty override pinned to one RC socket
    only applies when the caller's pin matches, so colliding window
    ids across kitty instances never inherit each other's mode.
    Never raises; doubt means the global level (or 0 when unreadable).
    """
    try:
        st = state if isinstance(state, dict) else get_auto_state()
    except Exception:
        return AUTO_LEVEL_OFF
    glob = _global_level(st)
    if glob <= 0:
        return AUTO_LEVEL_OFF
    try:
        rec = ((st or {}).get("surface_levels") or {}).get(
            surface_key(sock or "", sess or ""))
    except Exception:
        rec = None
    if not isinstance(rec, dict):
        return glob
    pin = str(rec.get("kitty_socket") or "")
    if pin and str(kitty_socket or "") != pin:
        return glob
    try:
        return max(0, int(rec.get("level", glob)))
    except (TypeError, ValueError):
        return glob


def set_surface_level(sock: str, sess: str, level: Any,
                      kitty_socket: Optional[str] = None) -> Dict[str, Any]:
    """Pin one surface (window/tmux pane id) to an auto level.

    The pin travels on kitty-shaped sessions so the override sticks
    to its own kitty instance. Raises ValueError on an empty socket
    or session, or an unparseable level. Preserves any existing
    workflow pin on the surface record.
    """
    sock = (sock or "").strip()
    sess = (sess or "").strip()
    if not sock or not sess:
        raise ValueError("surface needs a socket and a session (e.g. muse/devsess or kitty:1)")
    try:
        n = max(0, int(str(level).strip()))
    except (TypeError, ValueError, AttributeError):
        raise ValueError(f"invalid surface level: {level!r} (want 0, 1, or 2)")
    state = get_auto_state()
    prev = (state.get("surface_levels") or {}).get(surface_key(sock, sess))
    rec: Dict[str, Any] = {"level": n, "set_at": int(time.time())}
    if isinstance(prev, dict) and (prev.get("workflow") or "").strip():
        rec["workflow"] = str(prev.get("workflow")).strip()
        rec["workflow_set_at"] = prev.get("workflow_set_at", rec["set_at"])
    if sess.startswith("kitty:") and (kitty_socket or "").strip():
        rec["kitty_socket"] = str(kitty_socket).strip()
    state.setdefault("surface_levels", {})[surface_key(sock, sess)] = rec
    state["last_action"] = f"surface_level_{sess}_{n}"
    save_auto_state(state)
    audit._audit_log("surface_level", {"socket": sock, "session": sess,
                                      "level": n})
    return {"socket": sock, "session": sess, "level": n,
            "key": surface_key(sock, sess)}


def get_surface_workflow(sock: str, sess: str,
                         kitty_socket: Optional[str] = None) -> str:
    """Return the pinned workflow for one surface ("" when none).

    Respects the kitty socket pin: a stale pin never leaks another
    instance's workflow choice onto this surface.
    """
    try:
        st = get_auto_state() or {}
        rec = ((st.get("surface_levels") or {}).get(
            surface_key(sock or "", sess or "")))
    except Exception:
        return ""
    if not isinstance(rec, dict):
        return ""
    pin = str(rec.get("kitty_socket") or "")
    if pin and str(kitty_socket or "") != pin:
        return ""
    return str(rec.get("workflow") or "").strip()


def set_surface_workflow(sock: str, sess: str, workflow: str,
                         kitty_socket: Optional[str] = None) -> Dict[str, Any]:
    """Pin one surface to a workflow ("" clears the pin).

    Preserves the existing auto level on the surface record; creates
    an opt-in level-1 record when none exists so the pin takes effect
    without touching global state.
    """
    sock = (sock or "").strip()
    sess = (sess or "").strip()
    if not sock or not sess:
        raise ValueError("surface needs a socket and a session (e.g. muse/devsess or kitty:1)")
    wf = (workflow or "").strip()
    state = get_auto_state()
    levels = state.setdefault("surface_levels", {})
    key = surface_key(sock, sess)
    rec = levels.get(key)
    if not isinstance(rec, dict):
        rec = {"level": 1, "set_at": int(time.time())}
        levels[key] = rec
    if sess.startswith("kitty:") and (kitty_socket or "").strip():
        rec["kitty_socket"] = str(kitty_socket).strip()
    if wf:
        rec["workflow"] = wf
        rec["workflow_set_at"] = int(time.time())
    else:
        rec.pop("workflow", None)
        rec.pop("workflow_set_at", None)
    state["last_action"] = f"surface_workflow_{sess}_{wf or 'cleared'}"
    save_auto_state(state)
    return {"socket": sock, "session": sess, "workflow": wf,
            "key": key}


def clear_surface_levels(sock: str = "", sess: str = "") -> Dict[str, Any]:
    """Clear one surface override (sock+sess) or all overrides."""
    state = get_auto_state() or {}
    levels = state.get("surface_levels") or {}
    if sock or sess:
        levels.pop(surface_key(sock or "", sess or ""), None)
    else:
        levels.clear()
    state["surface_levels"] = levels
    save_auto_state(state)
    return {"cleared": True, "remaining": len(levels)}


def set_auto_advance(enabled: bool) -> Dict[str, Any]:
    """Toggle auto-advance for confirmations and prompts."""
    state = get_auto_state()
    state["auto_advance"] = bool(enabled)
    state["last_action"] = f"advance_{'enabled' if enabled else 'disabled'}"
    save_auto_state(state)
    return state


def set_auto_interview(mode: str) -> Dict[str, Any]:
    """Configure auto-interview handling ('on', 'off', 'recommended', 'first')."""
    state = get_auto_state()
    m_lower = str(mode).lower().strip()
    if m_lower in ("off", "0", "false", "disable"):
        state["auto_interview"] = False
    else:
        state["auto_interview"] = True
        if m_lower in ("first", "1"):
            state["interview_strategy"] = "first"
        else:
            state["interview_strategy"] = "recommended"
    state["last_action"] = f"interview_mode_{m_lower}"
    save_auto_state(state)
    return state


def set_classifier_interject(enabled: bool) -> Dict[str, Any]:
    """Toggle classifier-driven interjection for interview prompts."""
    state = get_auto_state()
    state["classifier_interject"] = bool(enabled)
    state["last_action"] = f"classifier_interject_{'enabled' if enabled else 'disabled'}"
    save_auto_state(state)
    return state


def set_classifier_model(model: Optional[str]) -> Dict[str, Any]:
    """Pin the interjection classifier model (None restores the default)."""
    state = get_auto_state()
    state["classifier_model"] = model or None
    state["last_action"] = "classifier_model_set"
    save_auto_state(state)
    return state


def set_workers_enabled(enabled: bool) -> Dict[str, Any]:
    """Arm or disarm the auto-worker spawn pool."""
    state = get_auto_state()
    state["workers_enabled"] = bool(enabled)
    state["last_action"] = f"workers_{'enabled' if enabled else 'disabled'}"
    save_auto_state(state)
    return state


def set_workers_max(n: int) -> Dict[str, Any]:
    """Cap concurrent live workers (clamped 1..10)."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 3
    n = max(1, min(10, n))
    state = get_auto_state()
    state["workers_max"] = n
    state["last_action"] = f"workers_max_{n}"
    save_auto_state(state)
    return state


def set_nervous_steering(enabled: bool) -> Dict[str, Any]:
    """Enable or disable Nervous System Classifier Steering and its persistent daemon."""
    state = get_auto_state()
    state["nervous_steering"] = bool(enabled)
    state["last_action"] = f"nervous_steering_{'enabled' if enabled else 'disabled'}"
    save_auto_state(state)

    # Manage user systemd service if available
    action = "start" if enabled else "stop"
    try:
        subprocess.run(
            ["systemctl", "--user", action, "pixos-steering-daemon.service"],
            capture_output=True,
            timeout=2,
        )
    except Exception:
        pass
    return state


def toggle_nervous_steering() -> Dict[str, Any]:
    """Toggle Nervous System Classifier Steering on or off."""
    state = get_auto_state()
    return set_nervous_steering(not state.get("nervous_steering", True))


def set_steering_runner(runner: str) -> Dict[str, Any]:
    """Set steering runner runtime: 'typescript' or 'python'."""
    val = runner.lower().strip()
    if val not in ("typescript", "python"):
        val = "typescript"
    state = get_auto_state()
    state["steering_runner"] = val
    state["last_action"] = f"steering_runner_{val}"
    save_auto_state(state)
    return state


def check_prompt_debounce(phash: str) -> bool:
    """Return True if prompt was advanced within cooldown (should debounce), False if clear."""
    now = time.time()
    # Prune expired debounce entries older than 60 seconds
    expired = [k for k, t in _PROMPT_DEBOUNCE_CACHE.items() if now - t > 60.0]
    for k in expired:
        _PROMPT_DEBOUNCE_CACHE.pop(k, None)

    last_t = _PROMPT_DEBOUNCE_CACHE.get(phash, 0.0)
    if (now - last_t) < PROMPT_DEBOUNCE_COOLDOWN:
        return True
    try:
        st = get_auto_state() or {}
        deb = st.get("prompt_debounces") or {}
        if (now - float(deb.get(phash, 0.0))) < PROMPT_DEBOUNCE_COOLDOWN:
            return True
    except Exception:
        pass
    return False


def mark_prompt_debounced(phash: str, session: Optional[str] = None) -> None:
    """Mark prompt fingerprint as advanced to trigger debounce cooldown."""
    now = time.time()
    _PROMPT_DEBOUNCE_CACHE[phash] = now
    if session:
        _PROMPT_DEBOUNCE_CACHE[f"{_SESSION_DEBOUNCE_PREFIX}{session}"] = now
        for alias in _busy_force_aliases(session):
            _PROMPT_DEBOUNCE_CACHE[f"{_SESSION_DEBOUNCE_PREFIX}{alias}"] = now
    try:
        with locked_auto_state(notify_waybar=False) as st:
            deb = st.setdefault("prompt_debounces", {})
            for k in list(deb.keys()):
                if now - float(deb.get(k, 0.0)) > 60.0:
                    deb.pop(k, None)
            deb[phash] = now
            if session:
                deb[session] = now
                for alias in _busy_force_aliases(session):
                    deb[alias] = now
    except Exception:
        pass


# Trigger single-flight lease: one Alt+A pipeline per session at a
# time. Each press spawns a fresh process with cold memory, so the
# old in-draft lease (claimed after cue/capture/stillness/transcript,
# keyed by pane hash) never saw its sibling: two rapid presses both
# drafted and both injected. This lease is claimed at pipeline
# entry, keyed by sock:session. The claim is an atomic O_CREAT|O_EXCL
# lock file (the old JSON read-modify-write granted 8/8 racing
# claims: two rapid presses both ran stages and stacked double
# checking frames). TTL is a crash backstop (a killed holder's
# lock goes stale by mtime and the next claim steals it); the
# holder releases on every return path. The JSON section mirrors
# the lock for observability only — the lock file is the mutex.
# Force (Alt+A x2) bypasses: the operator insisted twice.
TRIGGER_LEASE_TTL_SEC = 60.0
_TRIGGER_LEASE_SECTION = "trigger_leases"


def _trigger_lease_path(key: str) -> Optional[str]:
    """Lock-file path for a session key (None when unresolvable)."""
    try:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", (key or "").strip())
        if not safe:
            return None
        state_file = base.STATE_FILE or ""
        parent = os.path.dirname(state_file) if state_file else ""
        if not parent:
            parent = os.path.join(base.HOME, ".config", "pixos")
        return os.path.join(parent, "trigger_leases",
                            f"{safe[:120]}.lock")
    except Exception:
        return None


def _claim_trigger_lease(key: str) -> bool:
    """Claim the pipeline lease for a session key (False = held).

    Atomic: exactly one racing claim wins (O_CREAT|O_EXCL). A stale
    lock (mtime older than TTL: crashed holder) is stolen. Never
    raises; doubt favors running (True).
    """
    try:
        if not (key or "").strip():
            return True
        now = time.time()
        path = _trigger_lease_path(key)
        if not path:
            return True
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except Exception:
            pass
        claimed_at = now
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                return True
            if age < TRIGGER_LEASE_TTL_SEC:
                return False
            # Stale holder: steal atomically via temp file + os.replace so
            # concurrent stealers never interleave writes.
            claimed_at = now
            tmp_steal = f"{path}.{os.getpid()}.{threading.get_ident()}.steal"
            try:
                with open(tmp_steal, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"claimed_at": claimed_at,
                                        "pid": os.getpid()}))
                os.utime(tmp_steal, (now, now))
                os.replace(tmp_steal, path)
            except OSError:
                try:
                    os.unlink(tmp_steal)
                except OSError:
                    pass
                return True
        else:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"claimed_at": claimed_at,
                                        "pid": os.getpid()}))
            except OSError:
                pass
        return True
    except Exception:
        return True


def _busy_force_aliases(key: str) -> List[str]:
    """All equivalent surface keys for busy-force matching (e.g. remote, kitty, and pane aliases)."""
    raw = (key or "").strip()
    if not raw:
        return []
    keys = [raw]
    if "@" in raw:
        bare = raw.split("@", 1)[0]
        if bare not in keys:
            keys.append(bare)
    # Strip pane id suffix (e.g. sock:sess:%0 -> sock:sess)
    parts = raw.split(":")
    if len(parts) >= 3:
        bare_pane = ":".join(parts[:2])
        if bare_pane not in keys:
            keys.append(bare_pane)
    if raw.startswith("remote:remote:"):
        keys.append(raw[len("remote:"):])
    elif raw.startswith("remote:") and not raw.startswith("remote:remote:"):
        keys.append(f"remote:{raw}")
    return keys


def _trigger_insistence_path(key: str) -> Optional[str]:
    """Path to the lock insistence marker file (indicates Alt+A x2 in-flight)."""
    try:
        base_path = _trigger_lease_path(key)
        if base_path:
            return f"{base_path}.insist"
        return None
    except Exception:
        return None


def _mark_trigger_insistence(key: str, now: Optional[int] = None) -> None:
    """Record operator insistence (Alt+A x2) on an in-flight trigger lease."""
    try:
        if not (key or "").strip():
            return
        now_ts = time.time()
        for k in _busy_force_aliases(key):
            path = _trigger_insistence_path(k)
            if path:
                try:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(json.dumps({"insisted_at": now_ts, "pid": os.getpid()}))
                except Exception:
                    pass
    except Exception:
        pass


def _has_trigger_insistence(key: str, max_age_sec: float = 60.0) -> bool:
    """True when an in-flight insistence mark is active for this lease key."""
    try:
        now_ts = time.time()
        for k in _busy_force_aliases(key):
            path = _trigger_insistence_path(k)
            if path and os.path.exists(path):
                try:
                    age = now_ts - os.path.getmtime(path)
                    if 0 <= age < max_age_sec:
                        return True
                except OSError:
                    pass
        # Prefix lookup for socket variants (e.g. window:kitty:1 matching window:kitty:1@...)
        base_p = _trigger_lease_path(key)
        if base_p:
            prefix = os.path.basename(base_p)[:-5]
            d = os.path.dirname(base_p)
            if os.path.isdir(d):
                for fn in os.listdir(d):
                    if fn.endswith(".insist") and fn.startswith(prefix):
                        try:
                            age = now_ts - os.path.getmtime(os.path.join(d, fn))
                            if 0 <= age < max_age_sec:
                                return True
                        except OSError:
                            pass
        return False
    except Exception:
        return False


def _take_trigger_insistence(key: str, max_age_sec: float = 60.0) -> bool:
    """Consume any active in-flight insistence mark (one-shot)."""
    try:
        now_ts = time.time()
        found = False
        for k in _busy_force_aliases(key):
            path = _trigger_insistence_path(k)
            if path and os.path.exists(path):
                try:
                    age = now_ts - os.path.getmtime(path)
                    os.unlink(path)
                    if 0 <= age < max_age_sec:
                        found = True
                except OSError:
                    pass
        # Prefix cleanup for socket variants (e.g. window:kitty:1 matching window:kitty:1@...)
        base_p = _trigger_lease_path(key)
        if base_p:
            prefix = os.path.basename(base_p)[:-5]
            d = os.path.dirname(base_p)
            if os.path.isdir(d):
                for fn in os.listdir(d):
                    if fn.endswith(".insist") and fn.startswith(prefix):
                        cand = os.path.join(d, fn)
                        try:
                            age = now_ts - os.path.getmtime(cand)
                            os.unlink(cand)
                            if 0 <= age < max_age_sec:
                                found = True
                        except OSError:
                            pass
        return found
    except Exception:
        return False


def _release_trigger_lease(key: str) -> None:
    """Release a pipeline lease (best-effort, never raises)."""
    try:
        if not (key or "").strip():
            return
        for k in _busy_force_aliases(key):
            path = _trigger_lease_path(k)
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            insist_path = _trigger_insistence_path(k)
            if insist_path:
                try:
                    os.unlink(insist_path)
                except OSError:
                    pass
    except Exception:
        pass


def _sock_scoped_forms(session: str, sock: str = "",
                      ksock: str = "", pane_id: str = "") -> List[str]:
    """Query forms covering bare-vs-scoped key shapes.

    Records are stored under scoped keys (`sock:sess`, `sock:sess@pin`,
    `sock:sess:pane`) but some guards query with the bare session
    (`kitty:1` vs stored `window:kitty:1@...`). Aliases only derive
    from the query string itself, so a bare query can never match a
    scoped record. These forms add the sock-prefixed shape when a
    socket is known, plus the live pin/pane form when the caller
    knows it. Never raises.
    """
    try:
        forms = list(_busy_force_aliases(session))
        sock = (sock or "").strip()
        raw = (session or "").strip()
        if sock and raw and not raw.startswith(f"{sock}:"):
            for alias in _busy_force_aliases(f"{sock}:{raw}"):
                if alias not in forms:
                    forms.append(alias)
        ksock = (ksock or "").strip()
        pane_id = (pane_id or "").strip()
        scoped = None
        if ksock and "kitty:" in raw:
            base = raw if raw.startswith(f"{sock}:") else f"{sock}:{raw}"
            scoped = f"{base}@{ksock}"
        elif pane_id and "kitty:" not in raw:
            base = raw if (not sock or raw.startswith(f"{sock}:")) else f"{sock}:{raw}"
            scoped = f"{base}:{pane_id}"
        if scoped and scoped not in forms:
            forms.append(scoped)
        return forms
    except Exception:
        return [session] if session else []


def _session_nudged_recently(session: str, cooldown_sec: float = PROMPT_DEBOUNCE_COOLDOWN,
                             sock: str = "", ksock: str = "",
                             pane_id: str = "") -> bool:
    """True when this session was nudged within the debounce cooldown.

    Pre-generation gate: mirrors what the exact-hash check would decide
    after generation, so LLM spend is skipped when the send would be
    inhibited anyway. Cross-process persisted across CLI invocations.
    Matches across key shapes: bare vs sock-scoped queries, and the
    live pin/pane form when the caller passes ksock/pane_id (kitty
    RC pins change across restarts; pin migration in
    migrate_surface_pin keeps older records reachable). Never raises.
    """
    try:
        if not session:
            return False
        now = time.time()
        forms = _sock_scoped_forms(session, sock, ksock, pane_id)
        for alias in forms:
            last_t = _PROMPT_DEBOUNCE_CACHE.get(
                f"{_SESSION_DEBOUNCE_PREFIX}{alias}", 0.0)
            if (now - last_t) < cooldown_sec:
                return True
        st = get_auto_state() or {}
        deb = st.get("prompt_debounces") or {}
        prog_all = st.get("session_progress") or {}
        for alias in forms:
            last_p = float(deb.get(alias, 0.0))
            if (now - last_p) < cooldown_sec:
                return True
            last_nudge = float((prog_all.get(alias) or {}).get("last_progress_nudge", 0.0))
            if (now - last_nudge) < cooldown_sec:
                return True
        return False
    except Exception:
        return False


def migrate_surface_pin(sock: str, sess: str, new_pin: str,
                        old_pin: str = "") -> None:
    """Move per-surface records from a stale pin to the current one.

    Kitty restarts change the RC socket, orphaning scoped records
    (`sock:sess@old-pin`): the next press queries under the new pin
    and misses its own recent nudge, re-opening double-gen. The
    trigger's stale-pin repair calls this with the live pin (and the
    previously stored pin) so the no-spend guard keeps matching.
    Only the one stale pin moves; other pins (distinct live windows
    sharing the session) are untouched. Never raises.
    """
    try:
        new_pin = (new_pin or "").strip()
        old_pin = (old_pin or "").strip()
        if not new_pin or not old_pin or new_pin == old_pin:
            return
        if not (sess or "").startswith("kitty:"):
            return
        old_key = f"{sock}:{sess}@{old_pin}"
        new_key = f"{sock}:{sess}@{new_pin}"
        with locked_auto_state(notify_waybar=False) as st:
            prog = st.get("session_progress")
            if isinstance(prog, dict) and isinstance(prog.get(old_key), dict):
                rec = prog.pop(old_key)
                target = prog.setdefault(new_key, {})
                if isinstance(target, dict):
                    for fk in ("last_progress_nudge", "last_pane_hash",
                               "last_pane_ts"):
                        if rec.get(fk) is not None and target.get(fk) is None:
                            target[fk] = rec[fk]
            deb = st.get("prompt_debounces")
            if isinstance(deb, dict) and old_key in deb:
                try:
                    ts = float(deb.pop(old_key, 0.0))
                except (TypeError, ValueError):
                    ts = 0.0
                try:
                    if ts > float(deb.get(new_key, 0.0)):
                        deb[new_key] = ts
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass


def _disarm_pending_nudge(key: str) -> None:
    try:
        with locked_auto_state(notify_waybar=False) as st:
            if isinstance(st.get("pending_nudges"), dict) and key in st["pending_nudges"]:
                st["pending_nudges"].pop(key, None)
    except Exception:
        pass


def _busy_force_ready(key: str, now: Optional[int] = None) -> bool:
    """True when a busy-force arm is live for this session key or aliases."""
    try:
        now = int(now if now is not None else time.time())
        arms = get_auto_state().get("busy_force_arms") or {}
        aliases = set(_busy_force_aliases(key))
        for k, v in arms.items():
            if set(_busy_force_aliases(k)) & aliases:
                armed_at = int((v or {}).get("armed_at", 0))
                if 0 <= now - armed_at < BUSY_FORCE_TTL_SEC:
                    return True
        return False
    except Exception:
        return False


def _arm_busy_force(key: str, now: Optional[int] = None) -> None:
    """Arm Alt+A x2 force for a session key and aliases (prunes expired arms)."""
    try:
        now = int(now if now is not None else time.time())
        with locked_auto_state(notify_waybar=False) as st:
            arms = st.setdefault("busy_force_arms", {})
            for k in [k for k, v in arms.items()
                      if now - int((v or {}).get("armed_at", 0)) >= BUSY_FORCE_TTL_SEC]:
                arms.pop(k, None)
            for k in _busy_force_aliases(key):
                arms[k] = {"armed_at": now}
    except Exception:
        pass


def _consume_busy_force(key: str) -> None:
    """Consume a busy-force arm for a session key and aliases (one shot, win or lose)."""
    try:
        _take_trigger_insistence(key)
        with locked_auto_state(notify_waybar=False) as st:
            if isinstance(st.get("busy_force_arms"), dict):
                aliases = set(_busy_force_aliases(key))
                for k in list(st["busy_force_arms"].keys()):
                    if set(_busy_force_aliases(k)) & aliases:
                        st["busy_force_arms"].pop(k, None)
    except Exception:
        pass


def _explicit_memo_get(digest: str) -> Optional[Dict[str, Any]]:
    """Fresh memoized explicit hold for a verdict digest, or None.

    Cross-process by design (one-shot Alt+A spawns have cold
    memory): reads the state-persisted section, pruning the entry
    when expired. Never raises.
    """
    try:
        if not digest:
            return None
        now = time.time()
        st = get_auto_state() or {}
        section = st.get(_EXPLICIT_MEMO_SECTION) or {}
        entry = section.get(digest) if isinstance(section, dict) else None
        if not isinstance(entry, dict):
            return None
        if float(entry.get("expires", 0) or 0) <= now:
            with locked_auto_state(notify_waybar=False) as locked_st:
                sec = locked_st.get(_EXPLICIT_MEMO_SECTION) or {}
                if isinstance(sec, dict):
                    sec.pop(digest, None)
                    locked_st[_EXPLICIT_MEMO_SECTION] = sec
            return None
        return {"reason": str(entry.get("reason") or ""),
                "model": str(entry.get("model") or "")}
    except Exception:
        return None


def _explicit_memo_put(digest: str, reason: str, model: str) -> None:
    """Memoize an explicit model-backed hold under a verdict digest.

    Prunes expired entries and caps the section; never raises.
    """
    try:
        if not digest:
            return
        now = time.time()
        with locked_auto_state(notify_waybar=False) as st:
            section = dict(st.get(_EXPLICIT_MEMO_SECTION) or {})
            try:
                expired = [k for k, v in section.items()
                           if not isinstance(v, dict)
                           or float((v or {}).get("expires", 0) or 0) <= now]
            except (TypeError, ValueError):
                expired = list(section)
            for k in expired:
                section.pop(k, None)
            while len(section) >= EXPLICIT_MEMO_MAX_ENTRIES:
                section.pop(next(iter(section)), None)
            section[digest] = {"expires": now + EXPLICIT_MEMO_TTL_SEC,
                               "reason": str(reason or "")[:300],
                               "model": str(model or "")[:160]}
            st[_EXPLICIT_MEMO_SECTION] = section
    except Exception:
        pass


STAGED_DRAFT_TTL_SEC = 3600.0


def set_staged_draft(sock: str, sess: str, draft_text: str,
                     ksock: str = "", pane_id: str = "",
                     workflow: str = "") -> Dict[str, Any]:
    """Record an unsubmitted draft (`enter: false`) staged on a surface.

    Allows `pixied` to recognize its own staged review draft (preventing
    false `user_typing` wedging or repeat storms) and lets `Alt+A`
    submit an untouched staged draft with `Enter` immediately.
    """
    draft = (draft_text or "").strip()
    if not draft:
        clear_staged_draft(sock, sess, ksock=ksock, pane_id=pane_id)
        return {}
    cands = _no_spend_candidates(sock, sess, ksock, pane_id)
    primary = cands[0] if cands else surface_key(sock, sess)
    now = time.time()
    rec = {
        "draft": draft,
        "staged_at": now,
        "workflow": str(workflow or ""),
        "sock": str(sock or ""),
        "sess": str(sess or ""),
    }
    try:
        with locked_auto_state(notify_waybar=True) as st:
            drafts = dict(st.get("staged_drafts") or {})
            for k in [k for k, v in drafts.items()
                      if not isinstance(v, dict)
                      or (now - float(v.get("staged_at", 0) or 0)) > STAGED_DRAFT_TTL_SEC]:
                drafts.pop(k, None)
            for alias in cands:
                drafts[alias] = dict(rec)
            st["staged_drafts"] = drafts
    except Exception:
        pass
    return rec


def get_all_staged_drafts() -> Dict[str, Dict[str, Any]]:
    """Return all active, non-expired staged drafts across all surfaces."""
    try:
        now = time.time()
        st = get_auto_state() or {}
        drafts = st.get("staged_drafts") or {}
        if not isinstance(drafts, dict):
            return {}
        active = {}
        for k, v in drafts.items():
            if isinstance(v, dict) and v.get("draft"):
                age = now - float(v.get("staged_at", 0) or 0)
                if 0 <= age <= STAGED_DRAFT_TTL_SEC:
                    active[k] = dict(v)
        return active
    except Exception:
        return {}


def get_staged_draft(sock: str, sess: str,
                     ksock: str = "", pane_id: str = "") -> Optional[Dict[str, Any]]:
    """Return active staged draft record for a surface if present and not expired."""
    try:
        now = time.time()
        st = get_auto_state() or {}
        drafts = st.get("staged_drafts") or {}
        if not isinstance(drafts, dict):
            return None
        for key in _no_spend_candidates(sock, sess, ksock, pane_id) + _sock_scoped_forms(sess, sock, ksock, pane_id):
            rec = drafts.get(key)
            if isinstance(rec, dict) and rec.get("draft"):
                age = now - float(rec.get("staged_at", 0) or 0)
                if 0 <= age <= STAGED_DRAFT_TTL_SEC:
                    return dict(rec)
    except Exception:
        pass
    return None


def clear_staged_draft(sock: str, sess: str,
                       ksock: str = "", pane_id: str = "") -> None:
    """Clear any staged draft record for a surface and its aliases."""
    try:
        keys = set(_no_spend_candidates(sock, sess, ksock, pane_id)
                   + _sock_scoped_forms(sess, sock, ksock, pane_id))
        with locked_auto_state(notify_waybar=True) as st:
            drafts = st.get("staged_drafts")
            if isinstance(drafts, dict):
                for k in list(drafts.keys()):
                    if k in keys:
                        drafts.pop(k, None)
    except Exception:
        pass


def goal_auto_progress(wo_id: str, db_path: Optional[str] = None,
                       pipeline_fn: Optional[Callable[..., Dict[str, Any]]] = None,
                       ) -> Optional[bool]:
    """Evidence-gated auto-progress flag for one work-order goal.

    Runs the goal_eval thinking pipeline: True only when its verdict
    is complete (auto-progress allowed), False when the goal evaluates
    to anything else (hold), None when the pipeline is unavailable or
    fails (the caller keeps legacy behavior). db_path routes the
    collector at a scratch WO store. pipeline_fn(name, script_args)
    injects the runner for tests; default lazily imports it.
    """
    if not wo_id:
        return None
    args = ["--wo", str(wo_id)]
    if db_path:
        args += ["--db", str(db_path)]
    try:
        if pipeline_fn is None:
            cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            from thinking import runner as _runner

            def pipeline_fn(name: str, script_args: List[str]) -> Dict[str, Any]:
                return _runner.run_pipeline(name, script_args=script_args)
        receipt = pipeline_fn("goal_eval", args)
    except Exception:
        return None
    try:
        decision = (receipt or {}).get("decision", {}) or {}
        verdict = decision.get("verdict")
    except AttributeError:
        return None
    if verdict == "complete":
        return True
    if verdict in ("continue", "undecided", "blocked"):
        return False
    return None


def get_session_goal(sock: str, sess: str) -> str:
    """Sticky work-order binding for a session key ("" when unbound)."""
    try:
        state = get_auto_state() or {}
        bound = (state.get("session_goals") or {}).get(f"{sock}:{sess}") or {}
        return str(bound.get("wo") or "")
    except Exception:
        return ""


def set_session_goal(sock: str, sess: str, wo_id: str) -> Dict[str, Any]:
    """Bind a session key to a work order (sticky across triggers)."""
    state = get_auto_state() or {}
    goals = state.setdefault("session_goals", {})
    goals[f"{sock}:{sess}"] = {"wo": str(wo_id), "set_at": int(time.time())}
    state["last_action"] = f"goal_bind_{sess}"
    save_auto_state(state)
    return {"socket": sock, "session": sess, "wo": str(wo_id)}


def clear_session_goals(sock: str = "", sess: str = "") -> Dict[str, Any]:
    """Clear one session binding (sock+sess) or all bindings."""
    state = get_auto_state() or {}
    goals = state.get("session_goals") or {}
    if sock or sess:
        goals.pop(f"{sock}:{sess}", None)
    else:
        goals.clear()
    state["session_goals"] = goals
    save_auto_state(state)
    return {"cleared": True, "remaining": len(goals)}


def _eval_goal_state(wo_id: str, pipeline_fn=None) -> Dict[str, Any]:
    """goal_eval verdict for one work order ({verdict} or {} on failure).

    Never raises: an unevaluable goal degrades to no goal context
    rather than blocking the trigger. pipeline_fn(name, script_args)
    injects the runner for tests; default lazily imports it.
    """
    if not (wo_id or "").strip():
        return {}
    try:
        if pipeline_fn is None:
            cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            from thinking import runner as _runner

            def pipeline_fn(name: str, script_args: List[str]) -> Dict[str, Any]:
                return _runner.run_pipeline(name, script_args=script_args)
        receipt = pipeline_fn("goal_eval", ["--wo", str(wo_id).strip()])
        decision = (receipt or {}).get("decision", {}) or {}
        verdict = decision.get("verdict")
    except Exception:
        return {}
    if not verdict:
        return {}
    return {"wo": str(wo_id).strip(), "verdict": str(verdict)}
