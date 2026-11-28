#!/usr/bin/env python3
"""harness_state.py — Structured Harness TUI State Detector & Live Event Bus.

Replaces raw ANSI pane scraping with a deterministic, manifest-driven state
classifier for agy, muse, and peer harnesses. Emits state-transition events
immediately to agent_event_stream.py.
"""

from __future__ import annotations

import ctypes
import datetime
import hashlib
import json
import os
import re
import socket as _socket_mod
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

try:
    from agent.agent_screen_delta import clean_ansi, capture_tmux_pane_readback
except ImportError:
    try:
        from agent_screen_delta import clean_ansi, capture_tmux_pane_readback
    except ImportError:
        _ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

        def clean_ansi(text: str) -> str:
            return _ANSI_RE.sub("", text)

        capture_tmux_pane_readback = None  # type: ignore[assignment]

try:
    from agent.harnesses.registry import get_harness
except ImportError:
    try:
        from harnesses.registry import get_harness
    except ImportError:
        get_harness = None  # type: ignore[assignment]

try:
    from agent import agent_event_stream as _event_stream
except ImportError:
    try:
        import agent_event_stream as _event_stream
    except ImportError:
        _event_stream = None  # type: ignore[assignment]


VALID_STATES: Tuple[str, ...] = (
    "idle_at_prompt",
    "streaming",
    "waiting_approval",
    "waiting_input",
    "quota_low",
    "stalled",
    "crashed",
)

STALL_THRESHOLD_SECONDS = 120.0
TAIL_LINE_LIMIT = 80

SUGGESTED_ACTIONS: Dict[str, str] = {
    "idle_at_prompt": "none",
    "streaming": "wait",
    "waiting_approval": "approve_or_escalate",
    "waiting_input": "reply",
    "quota_low": "rotate_account",
    "stalled": "nudge_or_inspect",
    "crashed": "restart_or_handoff",
}

# Built-in fallback patterns per harness + generic defaults.
# Manifest `tui_state_patterns` (Contract v2) take precedence when present.
BUILTIN_STATE_PATTERNS: Dict[str, Dict[str, List[str]]] = {
    "generic": {
        "crashed": [
            r"Traceback \(most recent call last\):",
            r"\bSegmentation fault\b",
            r"\bcore dumped\b",
            r"\bFATAL ERROR\b",
            r"\bpanic:\s",
            r"\[pane exited\]",
            r"Process exited with (?:code|status) [1-9]\d*",
            r"Session terminated unexpectedly",
        ],
        "quota_low": [
            r"rate limit.*reached",
            r"quota exceeded",
            r"429 Too Many Requests",
            r"credits\s+balance\s+is\s+too\s+low",
            r"out of credits",
            r"usage\s+(?:running\s+low|exhausted)",
        ],
        "waiting_approval": [
            r"\[y/N\]",
            r"\[Y/n\]",
            r"\(y/n\)",
            r"\bapprove\?",
            r"\ballow\?",
            r"\bproceed\?",
            r"Allow this tool",
            r"Approve command",
            r"Press y to approve",
            r"Waiting for approval",
        ],
        "waiting_input": [
            r"\[\d+\.\.\d+\]",
            r"\(Recommended\)",
            r"Enter your choice",
            r"Select an option",
            r"Waiting for user input",
            r"Choose an option",
            r"^\s*\?\s+.+$",
        ],
        "idle_at_prompt": [
            r"^\s*[❯>]\s*$",
            r"^\s*>>>\s*$",
            r"Type a message",
            r"Ask anything",
            r"Enter a prompt",
            r"Ready for input",
        ],
        "streaming": [
            r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]",
            r"\bThinking\.\.\.",
            r"\bStreaming\.\.\.",
            r"\bGenerating\.\.\.",
            r"\bWorking\.\.\.",
            r"Calling tool[:\s]",
            r"Executing tool[:\s]",
        ],
    },
    "agy": {
        "crashed": [
            r"agy: fatal error",
            r"Antigravity session crashed",
            r"UnhandledPromiseRejection",
        ],
        "quota_low": [
            r"ai:\s*out of credits",
            r"\{ai:\s*out of credits\}",
            r"credits\s+balance\s+is\s+too\s+low\s+to\s+continue",
            r"antigravity.*quota.*exhausted",
        ],
        "waiting_approval": [
            r"Approve tool execution\?",
            r"Run command\? \[y/N\]",
            r"Allow agy to (?:run|edit|write)",
        ],
        "waiting_input": [
            r"ask_question",
            r"Select \[1\.\.\d+\]",
            r"\(Recommended\)",
        ],
        "idle_at_prompt": [
            r"^\s*agy>\s*$",
            r"^\s*antigravity>\s*$",
            r"^\s*❯\s*$",
            r"Ask Antigravity anything",
        ],
        "streaming": [
            r"✦\s*(?:Thinking|Working|Running)",
            r"⠋|⠙|⠹|⠸|⠼|⠴|⠦|⠧|⠇|⠏",
            r"Calling tool:\s*\w+",
        ],
    },
    "muse": {
        "crashed": [
            r"muse: panic",
            r"Muse runtime terminated",
        ],
        "quota_low": [
            r"^\s*[⚠!]?\s*usage\s+(?:running\s+low|exhausted)\b",
            r"rate limit.*reached",
            r"META_API_KEY.*quota",
        ],
        "waiting_approval": [
            r"Apply patch\? \[y/N\]",
            r"Execute bash\? \(y/n\)",
            r"Confirm tool call",
        ],
        "waiting_input": [
            r"Choose action \[1-\d+\]",
            r"Reply to continue:",
        ],
        "idle_at_prompt": [
            r"^\s*muse>\s*$",
            r"^\s*>\s+Type your message",
            r"muse\s+\|\s+ready",
        ],
        "streaming": [
            r"muse\s+\|\s+streaming",
            r"●\s+(?:Read|Edit|Write|Bash|Search)\(",
            r"Synthesizing\.\.\.",
        ],
    },
}

_TOOL_PATTERNS = (
    re.compile(r"(?:Calling tool|Executing tool|Tool):\s*([A-Za-z0-9_.:-]+)"),
    re.compile(r"[●▶]\s*([A-Za-z0-9_.-]+)\("),
    re.compile(r"\[tool\]\s*([A-Za-z0-9_.:-]+)"),
)

_SESSION_STATE_CACHE: Dict[str, Dict[str, Any]] = {}


def _load_termcells_module() -> Optional[Any]:
    """Load cli/src/magic/termcells.py without being shadowed by cli/magic."""
    try:
        from magic import termcells  # type: ignore[attr-defined]
        return termcells
    except Exception:
        pass
    try:
        import importlib.util
        from pathlib import Path

        tc_path = Path(__file__).resolve().parents[1] / "magic" / "termcells.py"
        if tc_path.is_file():
            spec = importlib.util.spec_from_file_location("pixos_magic_termcells", str(tc_path))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    except Exception:
        pass
    return None


def _get_native_classifier_lib() -> Optional[Any]:
    """Load pix_trix_core via termcells._load_pix_trix_core() if classifier FFI symbols exist."""
    if os.environ.get("PIX_TRIX_CORE_DISABLE") == "1":
        return None
    termcells = _load_termcells_module()
    if termcells is None:
        return None
    try:
        lib = termcells._load_pix_trix_core()
    except Exception:
        return None
    if lib is None:
        return None
    required = ("pix_strip_ansi_and_hash", "pix_classify_pane_json", "pix_free_cstr")
    if not all(hasattr(lib, sym) for sym in required):
        return None
    try:
        lib.pix_strip_ansi_and_hash.argtypes = [ctypes.c_char_p]
        lib.pix_strip_ansi_and_hash.restype = ctypes.c_void_p
        lib.pix_classify_pane_json.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_double,
        ]
        lib.pix_classify_pane_json.restype = ctypes.c_void_p
        lib.pix_free_cstr.argtypes = [ctypes.c_void_p]
        lib.pix_free_cstr.restype = None
    except Exception:
        return None
    return lib


def _read_and_free_cstr(lib: Any, ptr: Any) -> Optional[str]:
    if not ptr:
        return None
    try:
        raw = ctypes.cast(ptr, ctypes.c_char_p).value
        if raw is None:
            return None
        return raw.decode("utf-8", "replace")
    finally:
        try:
            lib.pix_free_cstr(ptr)
        except Exception:
            pass


def _strip_and_hash_with_ffi(raw_text: str) -> Optional[Tuple[List[str], str]]:
    """Use native pix_strip_ansi_and_hash if available; return (lines, hash) or None."""
    lib = _get_native_classifier_lib()
    if lib is None:
        return None
    try:
        ptr = lib.pix_strip_ansi_and_hash(raw_text.encode("utf-8", "replace"))
        payload = _read_and_free_cstr(lib, ptr)
        if not payload:
            return None
        data = json.loads(payload)
        if isinstance(data, dict) and isinstance(data.get("lines"), list) and data.get("hash"):
            return ([str(x) for x in data["lines"][-TAIL_LINE_LIMIT:]], str(data["hash"]))
    except Exception:
        return None
    return None


def _classify_with_ffi(
    harness: str,
    tail_text: str,
    patterns: Dict[str, List[str]],
    idle_seconds: float,
) -> Optional[Dict[str, Any]]:
    """Use native pix_classify_pane_json if available; return dict or None."""
    lib = _get_native_classifier_lib()
    if lib is None:
        return None
    try:
        ptr = lib.pix_classify_pane_json(
            (harness or "generic").encode("utf-8"),
            tail_text.encode("utf-8", "replace"),
            json.dumps(patterns).encode("utf-8"),
            ctypes.c_double(idle_seconds),
        )
        payload = _read_and_free_cstr(lib, ptr)
        if not payload:
            return None
        data = json.loads(payload)
        if isinstance(data, dict) and data.get("state") in VALID_STATES:
            return data
    except Exception:
        return None
    return None


def _normalize_lines(lines: Union[str, Sequence[str]]) -> List[str]:
    """Convert raw text or line sequence into ANSI-stripped 80-line tail."""
    if isinstance(lines, str):
        raw_lines = lines.splitlines()
    else:
        raw_lines = [str(l) for l in lines]
    tail = raw_lines[-TAIL_LINE_LIMIT:]
    return [clean_ansi(line).rstrip("\r\n") for line in tail]


def _compute_delta_hash(stripped_lines: List[str]) -> str:
    """Compute stable 16-char SHA-256 hash matching SessionDeltaTracker."""
    cleaned = "\n".join(stripped_lines).rstrip()
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def _load_patterns_for_harness(harness: str) -> Dict[str, List[str]]:
    """Merge manifest tui_state_patterns (if any) with built-in patterns."""
    norm = (harness or "generic").strip().lower()
    merged: Dict[str, List[str]] = {state: [] for state in VALID_STATES if state != "stalled"}

    # 1. Manifest tui_state_patterns + line_tiers.usage + approval_gates.patterns
    if get_harness is not None and norm:
        try:
            h = get_harness(norm)
            if h is not None:
                raw_manifest = getattr(h, "raw_manifest", {}) or {}
                tui_patterns = getattr(h, "tui_state_patterns", None) or raw_manifest.get("tui_state_patterns") or {}
                if isinstance(tui_patterns, dict):
                    for state, pats in tui_patterns.items():
                        if state in merged and isinstance(pats, list):
                            merged[state].extend(str(p) for p in pats if p)

                line_tiers = getattr(h, "line_tiers", None) or raw_manifest.get("line_tiers") or {}
                if isinstance(line_tiers, dict) and isinstance(line_tiers.get("usage"), list):
                    merged["quota_low"].extend(str(p) for p in line_tiers["usage"] if p)

                approval_gates = getattr(h, "approval_gates", None) or raw_manifest.get("approval_gates") or {}
                if isinstance(approval_gates, dict) and isinstance(approval_gates.get("patterns"), list):
                    merged["waiting_approval"].extend(str(p) for p in approval_gates["patterns"] if p)
        except Exception:
            pass

    # 2. Built-in harness-specific patterns
    for state, pats in BUILTIN_STATE_PATTERNS.get(norm, {}).items():
        if state in merged:
            merged[state].extend(pats)

    # 3. Built-in generic fallback patterns
    for state, pats in BUILTIN_STATE_PATTERNS["generic"].items():
        if state in merged:
            merged[state].extend(pats)

    return merged


def _match_any(patterns: List[str], text: str) -> Optional[str]:
    """Return the first matching line/substring if any regex matches."""
    for pat in patterns:
        try:
            m = re.search(pat, text, re.IGNORECASE | re.MULTILINE)
            if m:
                # Return the full line containing the match for context
                start = text.rfind("\n", 0, m.start()) + 1
                end = text.find("\n", m.end())
                if end == -1:
                    end = len(text)
                return text[start:end].strip()
        except re.error:
            continue
    return None


def _extract_last_tool(stripped_lines: List[str]) -> Optional[str]:
    """Extract the most recent tool invocation name from trailing lines."""
    for line in reversed(stripped_lines):
        for pat in _TOOL_PATTERNS:
            m = pat.search(line)
            if m:
                return m.group(1)
    return None


def _build_excerpt(stripped_lines: List[str], matched_line: Optional[str] = None) -> str:
    """Build concise prompt/status excerpt from trailing non-empty lines."""
    non_empty = [l.strip() for l in stripped_lines if l.strip()]
    if matched_line and (not non_empty or matched_line not in non_empty[-3:]):
        excerpt = matched_line
    else:
        excerpt = " | ".join(non_empty[-3:])
    if len(excerpt) > 240:
        return excerpt[-240:]
    return excerpt


def emit_state_change_event(
    *,
    harness: str,
    old_state: str,
    new_state: str,
    result: Dict[str, Any],
    session: Optional[str] = None,
    socket: Optional[str] = None,
    socket_path: Optional[str] = None,
) -> bool:
    """Publish a structured state_change event to agent_event_stream.py socket."""
    payload = {
        "event": "state_change",
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "harness": harness,
        "session": session or "",
        "socket": socket or "",
        "old_state": old_state,
        "new_state": new_state,
        "confidence": result.get("confidence"),
        "idle_seconds": result.get("idle_seconds"),
        "delta_hash": result.get("delta_hash"),
        "suggested_action": result.get("suggested_action"),
        "last_tool": result.get("last_tool"),
        "quota_warning": result.get("quota_warning"),
    }

    candidates: List[str] = []
    if socket_path:
        candidates.append(socket_path)
    elif _event_stream is not None:
        candidates.extend([
            getattr(_event_stream, "DEFAULT_SOCKET_PATH", ""),
            getattr(_event_stream, "FALLBACK_SOCKET_PATH", ""),
        ])
    else:
        candidates.extend([
            f"/run/user/{os.getuid()}/pixos-agent-events.sock",
            os.path.expanduser("~/.local/state/pixos/agent-events.sock"),
        ])

    target = next((p for p in candidates if p and os.path.exists(p)), None)
    if not target:
        return False

    sock = _socket_mod.socket(_socket_mod.AF_UNIX, _socket_mod.SOCK_STREAM)
    try:
        sock.settimeout(0.5)
        sock.connect(target)
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        return True
    except Exception:
        return False
    finally:
        try:
            sock.close()
        except Exception:
            pass


def classify_harness_pane(
    harness: str,
    lines: Union[str, Sequence[str]],
    prev_delta: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
    *,
    session: Optional[str] = None,
    socket: Optional[str] = None,
    emit_event: bool = True,
) -> Dict[str, Any]:
    """Classify an 80-line ANSI-stripped harness pane tail into a structured state.

    Returns:
        {
            "state": str,
            "confidence": float,
            "prompt_excerpt": str,
            "last_tool": Optional[str],
            "quota_warning": Optional[str],
            "idle_seconds": float,
            "delta_hash": str,
            "suggested_action": str,
        }
    """
    now_ts = float(now if now is not None else time.time())
    raw_joined = lines if isinstance(lines, str) else "\n".join(str(l) for l in lines)
    ffi_stripped = _strip_and_hash_with_ffi(raw_joined)
    if ffi_stripped is not None:
        stripped_lines, delta_hash = ffi_stripped
    else:
        stripped_lines = _normalize_lines(lines)
        delta_hash = _compute_delta_hash(stripped_lines)

    prev_state: Optional[str] = None
    has_changed = True
    idle_seconds = 0.0
    last_change_ts = now_ts

    if isinstance(prev_delta, dict):
        prev_state = prev_delta.get("state")
        prev_hash = prev_delta.get("delta_hash") or prev_delta.get("hash")
        prev_change_ts = (
            prev_delta.get("last_change_ts")
            or prev_delta.get("last_changed_at")
            or prev_delta.get("timestamp")
        )
        if prev_hash is not None and prev_hash == delta_hash:
            has_changed = False
            if prev_change_ts is not None:
                idle_seconds = max(0.0, now_ts - float(prev_change_ts))
                last_change_ts = float(prev_change_ts)
            else:
                idle_seconds = max(0.0, float(prev_delta.get("idle_seconds", 0.0)))
                last_change_ts = now_ts - idle_seconds

    non_empty = [l for l in stripped_lines if l.strip()]
    full_tail_text = "\n".join(non_empty)
    recent_tail_text = "\n".join(non_empty[-12:])
    last_line_text = "\n".join(non_empty[-3:])

    patterns = _load_patterns_for_harness(harness)

    ffi_res = _classify_with_ffi(harness, full_tail_text, patterns, idle_seconds)
    if ffi_res is not None:
        state = str(ffi_res["state"])
        confidence = float(ffi_res.get("confidence", 0.9))
        matched_line = ffi_res.get("matched_line")
        quota_warning = ffi_res.get("quota_warning")
    else:
        state = "streaming"
        confidence = 0.55
        matched_line = None
        quota_warning = None

        # Precedence: waiting_approval > crashed > quota_low > waiting_input > idle_at_prompt > streaming
        approval_match = _match_any(patterns["waiting_approval"], recent_tail_text)
        if approval_match:
            state = "waiting_approval"
            confidence = 0.92
            matched_line = approval_match
        else:
            crash_match = _match_any(patterns["crashed"], full_tail_text)
            if crash_match:
                state = "crashed"
                confidence = 0.95
                matched_line = crash_match
            else:
                quota_match = _match_any(patterns["quota_low"], full_tail_text)
                if quota_match:
                    state = "quota_low"
                    confidence = 0.95
                    quota_warning = quota_match
                    matched_line = quota_match
                else:
                    input_match = _match_any(patterns["waiting_input"], recent_tail_text)
                    if input_match:
                        state = "waiting_input"
                        confidence = 0.88
                        matched_line = input_match
                    else:
                        idle_match = _match_any(patterns["idle_at_prompt"], last_line_text)
                        if idle_match:
                            state = "idle_at_prompt"
                            confidence = 0.90
                            matched_line = idle_match
                        else:
                            stream_match = _match_any(patterns["streaming"], recent_tail_text)
                            if stream_match:
                                state = "streaming"
                                confidence = 0.85
                                matched_line = stream_match
                            elif has_changed:
                                state = "streaming"
                                confidence = 0.70

    # 7. 120s stall rule: no pane delta for >= 120s while NOT idle_at_prompt (and not terminal/quota)
    if (
        not has_changed
        and idle_seconds >= STALL_THRESHOLD_SECONDS
        and state not in ("idle_at_prompt", "crashed", "quota_low")
    ):
        state = "stalled"
        confidence = max(confidence, 0.88)

    result: Dict[str, Any] = {
        "state": state,
        "confidence": round(confidence, 2),
        "prompt_excerpt": _build_excerpt(stripped_lines, matched_line),
        "last_tool": _extract_last_tool(stripped_lines),
        "quota_warning": quota_warning,
        "idle_seconds": round(idle_seconds, 2),
        "delta_hash": delta_hash,
        "suggested_action": SUGGESTED_ACTIONS.get(state, "none"),
        "last_change_ts": last_change_ts,
    }

    if emit_event and prev_state is not None and prev_state != state:
        emit_state_change_event(
            harness=harness,
            old_state=prev_state,
            new_state=state,
            result=result,
            session=session,
            socket=socket,
        )

    return result


def inspect_session_state(
    session: str,
    socket: Optional[str] = None,
    harness: Optional[str] = None,
    lines: int = TAIL_LINE_LIMIT,
    tracker: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Capture a live tmux pane and classify its structured harness state."""
    if capture_tmux_pane_readback is None:
        raise RuntimeError("capture_tmux_pane_readback is unavailable")

    target_socket = socket or "agy"
    raw_text = capture_tmux_pane_readback(session, socket=target_socket, lines=max(10, min(lines, 500)))
    if raw_text is None:
        raise RuntimeError(f"Failed to capture pane for '{session}' on socket '{target_socket}'")

    inferred_harness = (harness or target_socket or "generic").strip().lower()
    store = tracker if tracker is not None else _SESSION_STATE_CACHE
    cache_key = f"{target_socket}/{session}"
    prev_delta = store.get(cache_key)

    classified = classify_harness_pane(
        inferred_harness,
        raw_text,
        prev_delta=prev_delta,
        session=session,
        socket=target_socket,
    )
    store[cache_key] = classified

    return {
        "session": session,
        "socket": target_socket,
        "harness": inferred_harness,
        **classified,
    }
