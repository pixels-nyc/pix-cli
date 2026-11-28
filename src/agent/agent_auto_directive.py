#!/usr/bin/env python3
"""agent_auto_directive.py — Agent Self-Steering Directives Engine ([WO-AUTO-010]).

Governed by planning/32 §6 (Phase D):
Provides structured intent envelopes ({verb, target, reason, nonce, payload, ...})
emitted by agents to steer peers, yield turns, escalate, or request approval,
WITHOUT granting agents raw send-keys or keystroke injection access.

Safety invariants:
1. Strict envelope validation (JSON schema).
2. Global mod+a auto-gate check (auto_gate_open / is_agent_auto_enabled).
3. Target stillness & busy-pane refusal (no blind injection into busy composers).
4. Hop budget limit (max depth=3).
5. Cycle prevention (DAG parent_nonce / root_nonce tracking).
6. Rate limiting (max 3 auto-directives per target within 60s).
7. Audit-first: every directive is recorded in ~/.pixos/directives/audit.jsonl
   with provenance before and after execution.
"""

import collections
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base
import agent_auto_audit as audit
import agent_auto_capture as capture
import agent_auto_nudge as nudge_mod
import agent_auto_verdict as verdict_mod

# ---------------------------------------------------------------------------
# Constants & Defaults
# ---------------------------------------------------------------------------

DIRECTIVES_BASE_DIR = os.path.join(base.HOME, ".pixos", "directives")
OUTBOX_DIR = os.path.join(DIRECTIVES_BASE_DIR, "outbox")
ARCHIVE_DIR = os.path.join(DIRECTIVES_BASE_DIR, "archive")
AUDIT_FILE = os.path.join(DIRECTIVES_BASE_DIR, "audit.jsonl")

ALLOWED_VERBS = {
    "cue-peer",
    "yield-turn",
    "handoff",
    "request-approval",
    "escalate",
    "restore",
}

# Secret gate (WO-AUTO-010 spec 4, Milestone 105 D2): emit rejects envelopes
# whose reason/payload match these patterns. Same pattern family as
# cgroup.redact_secrets, kept local so agent/ stays import-light.
SECRET_PATTERNS = (
    (r"sk-[A-Za-z0-9_\-]{20,}", "api-key"),
    (r"ghp_[A-Za-z0-9]{20,}", "github-token"),
    (r"xox[baprs]-[A-Za-z0-9\-]{10,}", "slack-token"),
    (r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", "jwt"),
    (r"(?i)(TOKEN|KEY|SECRET|PASSWORD|AUTH)\s*=\s*[^ &\"]{8,}", "credential-assignment"),
)


def find_secret_hit(*texts: str) -> Optional[str]:
    """Name of the first secret pattern matching any text, else None."""
    for text in texts:
        if not text:
            continue
        for pattern, name in SECRET_PATTERNS:
            if re.search(pattern, text):
                return name
    return None

VERBS_REQUIRING_PAYLOAD = {
    "cue-peer",
    "handoff",
    "request-approval",
    "escalate",
}

MAX_DIRECTIVE_DEPTH = 3
DEFAULT_DIRECTIVE_DEPTH = 1

RATE_LIMIT_WINDOW_SEC = 60.0
RATE_LIMIT_MAX_COUNT = 3

# In-memory rate limiting tracker: target -> deque of timestamps
_TARGET_RATE_CACHE: Dict[str, collections.deque] = collections.defaultdict(collections.deque)
# In-memory recent nonces: set of nonces seen in the last 120s
_RECENT_NONCES: Dict[str, float] = {}


def ensure_directive_dirs() -> None:
    """Ensures ~/.pixos/directives outbox and archive exist securely."""
    for d in (OUTBOX_DIR, ARCHIVE_DIR):
        os.makedirs(d, mode=0o700, exist_ok=True)


def _cleanup_memory_caches(now: Optional[float] = None) -> None:
    """Prunes expired rate limit and nonce caches."""
    t = now or time.time()
    cutoff_rate = t - RATE_LIMIT_WINDOW_SEC
    for tgt, dq in list(_TARGET_RATE_CACHE.items()):
        while dq and dq[0] < cutoff_rate:
            dq.popleft()
        if not dq:
            _TARGET_RATE_CACHE.pop(tgt, None)

    cutoff_nonce = t - 120.0
    expired_nonces = [n for n, ts in _RECENT_NONCES.items() if ts < cutoff_nonce]
    for n in expired_nonces:
        _RECENT_NONCES.pop(n, None)


def _directive_audit_log(event: str, data: Optional[Dict[str, Any]] = None) -> None:
    """O_APPEND audit entry to ~/.pixos/directives/audit.jsonl and system audit."""
    now_ts = round(time.time(), 3)
    entry: Dict[str, Any] = {"ts": now_ts, "event": event}
    if data:
        entry.update(data)
    line = json.dumps(entry, default=str) + "\n"

    try:
        os.makedirs(DIRECTIVES_BASE_DIR, mode=0o700, exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass

    # Forward to central agent_auto_audit as well
    audit._audit_log(f"directive_{event}", data)


def validate_directive_envelope(data: Any) -> Tuple[bool, str]:
    """Validates that a dict conforms to the Directive Envelope schema."""
    if not isinstance(data, dict):
        return False, "Envelope must be a JSON object"

    # Required fields
    required = ["nonce", "timestamp", "issuer", "target", "verb", "reason", "depth"]
    for field in required:
        if field not in data:
            return False, f"Missing required field: {field}"

    nonce = data.get("nonce")
    if not isinstance(nonce, str) or not nonce.strip():
        return False, "Field 'nonce' must be a non-empty string"

    ts = data.get("timestamp")
    if not isinstance(ts, (int, float)):
        return False, "Field 'timestamp' must be numeric"

    issuer = data.get("issuer")
    if not isinstance(issuer, str) or not issuer.strip():
        return False, "Field 'issuer' must be a non-empty string"

    target = data.get("target")
    if not isinstance(target, str) or not target.strip():
        return False, "Field 'target' must be a non-empty string"

    verb = data.get("verb")
    if verb not in ALLOWED_VERBS:
        return False, f"Invalid verb '{verb}'. Must be one of: {sorted(ALLOWED_VERBS)}"

    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return False, "Field 'reason' must be a non-empty explanation string"

    depth = data.get("depth")
    if not isinstance(depth, int) or depth < 1 or depth > MAX_DIRECTIVE_DEPTH:
        return False, f"Field 'depth' must be an integer between 1 and {MAX_DIRECTIVE_DEPTH} (got {depth})"

    payload = data.get("payload", "")
    if verb in VERBS_REQUIRING_PAYLOAD:
        if not isinstance(payload, str) or not payload.strip():
            return False, f"Verb '{verb}' requires a non-empty 'payload' string"

    # Parent & root nonces validation
    p_nonce = data.get("parent_nonce")
    if p_nonce is not None and not isinstance(p_nonce, str):
        return False, "Field 'parent_nonce' must be a string or null"

    r_nonce = data.get("root_nonce")
    if r_nonce is not None and not isinstance(r_nonce, str):
        return False, "Field 'root_nonce' must be a string or null"

    return True, "valid"


def _hydrate_caches_from_audit(now: Optional[float] = None) -> None:
    """Hydrate in-memory rate-limit and nonce caches from the tail of audit.jsonl for cross-process consistency."""
    t = now or time.time()
    if not os.path.isfile(AUDIT_FILE):
        return
    cutoff_rate = t - RATE_LIMIT_WINDOW_SEC
    cutoff_nonce = t - 120.0
    try:
        with open(AUDIT_FILE, "rb") as f:
            try:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 16384), os.SEEK_SET)
            except Exception:
                pass
            raw = f.read().decode("utf-8", errors="ignore")
        for line in raw.splitlines():
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("event") != "emitted":
                continue
            ts = float(rec.get("ts") or 0.0)
            nonce = str(rec.get("nonce") or "")
            tgt = str(rec.get("target") or "")
            if nonce and nonce not in _RECENT_NONCES:
                if ts >= cutoff_nonce:
                    _RECENT_NONCES[nonce] = ts
                if tgt and ts >= cutoff_rate:
                    _TARGET_RATE_CACHE[tgt].append(ts)
    except Exception:
        pass


def _check_rate_limit(target: str, now: Optional[float] = None) -> Tuple[bool, str]:
    """Ensures no more than RATE_LIMIT_MAX_COUNT directives target the same entity in RATE_LIMIT_WINDOW_SEC."""
    t = now or time.time()
    _hydrate_caches_from_audit(t)
    _cleanup_memory_caches(t)

    dq = _TARGET_RATE_CACHE[target]
    if len(dq) >= RATE_LIMIT_MAX_COUNT:
        return False, f"Rate limit exceeded for target '{target}' ({len(dq)} directives in {int(RATE_LIMIT_WINDOW_SEC)}s)"
    return True, "ok"


def _record_rate_limit(target: str, now: Optional[float] = None) -> None:
    """Records a directive fire for rate limiting."""
    t = now or time.time()
    _TARGET_RATE_CACHE[target].append(t)


def _check_cycle_and_dedup(envelope: Dict[str, Any]) -> Tuple[bool, str]:
    """Detects ping-pong cycles and deduplicates seen nonces."""
    _hydrate_caches_from_audit()
    nonce = envelope["nonce"]
    if nonce in _RECENT_NONCES:
        return False, f"Duplicate directive nonce '{nonce}' detected"

    p_nonce = envelope.get("parent_nonce")
    r_nonce = envelope.get("root_nonce")

    # If parent nonce is identical to self nonce
    if p_nonce and p_nonce == nonce:
        return False, f"Cycle detected: parent_nonce matches self nonce '{nonce}'"

    # If root nonce matches self nonce while depth > 1
    if r_nonce and r_nonce == nonce and envelope.get("depth", 1) > 1:
        return False, f"Cycle detected: root_nonce matches self nonce '{nonce}' at depth {envelope.get('depth')}"

    return True, "ok"


def format_directive_prompt(envelope: Dict[str, Any]) -> str:
    """Formats an approved envelope into a clear Markdown prompt cue for the receiving agent."""
    issuer = envelope.get("issuer", "unknown")
    verb = envelope.get("verb", "directive")
    reason = envelope.get("reason", "").strip()
    payload = envelope.get("payload", "").strip()

    header = f"[PIXOS DIRECTIVE from {issuer} ({verb})]"
    parts = [header]
    if reason:
        parts.append(f"Reason: {reason}")
    if payload:
        parts.append("---")
        parts.append(payload)

    return "\n".join(parts)


def emit_directive(
    target: str,
    verb: str,
    reason: str,
    payload: str = "",
    issuer: str = "agent:self",
    depth: int = DEFAULT_DIRECTIVE_DEPTH,
    parent_nonce: Optional[str] = None,
    root_nonce: Optional[str] = None,
    auto_restore: bool = False,
    extra: Optional[Dict[str, Any]] = None,
    immediate: bool = True,
) -> Dict[str, Any]:
    """Constructs, validates, and atomically emits a directive envelope into the outbox.

    Args:
        target: Grammar target (e.g. 'agent:xyz', 'tmux:agy/session', 'remote:host/sess').
        verb: Action verb ('cue-peer', 'yield-turn', 'handoff', 'request-approval', 'escalate').
        reason: Explanation of intent.
        payload: Prompt text or payload.
        issuer: Identifier of issuing agent/session.
        depth: Current hop count (1 to 3).
        parent_nonce: Nonce of the preceding directive if part of a chain.
        root_nonce: Nonce of the initial directive in the chain.
        extra: Additional metadata dict.
        immediate: If True, triggers an asynchronous drain pass for sub-second execution.

    Returns:
        Result dict with status, nonce, and envelope details.
    """
    ensure_directive_dirs()
    now_ts = time.time()
    nonce = str(uuid.uuid4())

    envelope: Dict[str, Any] = {
        "nonce": nonce,
        "timestamp": now_ts,
        "issuer": issuer,
        "target": target,
        "verb": verb,
        "reason": reason,
        "payload": payload,
        "depth": depth,
        "parent_nonce": parent_nonce,
        "root_nonce": root_nonce or (parent_nonce if parent_nonce else nonce),
    }
    if extra or auto_restore:
        envelope["extra"] = dict(extra or {})
        if auto_restore:
            envelope["extra"]["auto_restore"] = True

    # 1. Schema Validation
    valid, msg = validate_directive_envelope(envelope)
    if not valid:
        _directive_audit_log("emit_rejected", {"error": msg, "target": target, "verb": verb, "issuer": issuer})
        return {"success": False, "error": f"Invalid envelope: {msg}", "envelope": envelope}

    # 2. Cycle & Dedup Check
    ok, c_msg = _check_cycle_and_dedup(envelope)
    if not ok:
        _directive_audit_log("emit_cycle_rejected", {"error": c_msg, "nonce": nonce, "target": target})
        return {"success": False, "error": f"Cycle check failed: {c_msg}", "nonce": nonce}

    # 3. Rate Limit Check
    ok, r_msg = _check_rate_limit(target, now_ts)
    if not ok:
        _directive_audit_log("emit_rate_limited", {"error": r_msg, "nonce": nonce, "target": target})
        return {"success": False, "error": f"Rate limit failed: {r_msg}", "nonce": nonce}

    # 3b. Secret Gate (Milestone 105 D2): refuse envelopes carrying secrets.
    # The offending text is never written to the outbox or the audit log —
    # only the pattern name is recorded, so the audit trail stays clean.
    secret_hit = find_secret_hit(reason, payload)
    if secret_hit:
        _directive_audit_log("emit_secret_rejected", {
            "pattern": secret_hit, "nonce": nonce,
            "target": target, "verb": verb, "issuer": issuer,
        })
        return {"success": False,
                "error": f"Refused: {secret_hit} detected in reason/payload; "
                         "re-issue without the secret (see WO-AUTO-010 spec 4)",
                "nonce": nonce}

    # 4. Atomic Write to Outbox
    tmp_path = os.path.join(OUTBOX_DIR, f"{nonce}.tmp")
    final_path = os.path.join(OUTBOX_DIR, f"{nonce}.json")

    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(envelope, f, indent=2)
        os.rename(tmp_path, final_path)
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        err_str = f"Failed to write directive to outbox: {e}"
        _directive_audit_log("emit_io_error", {"error": err_str, "nonce": nonce})
        return {"success": False, "error": err_str, "nonce": nonce}

    # Record in active caches
    _RECENT_NONCES[nonce] = now_ts
    _record_rate_limit(target, now_ts)

    _directive_audit_log("emitted", {
        "nonce": nonce,
        "verb": verb,
        "issuer": issuer,
        "target": target,
        "depth": depth,
        "reason": reason[:100],
    })

    # 5. Immediate async drain trigger if requested
    if immediate:
        _trigger_immediate_drain()

    return {
        "success": True,
        "nonce": nonce,
        "path": final_path,
        "envelope": envelope,
        "message": f"Emitted directive '{verb}' to target '{target}' (nonce: {nonce[:8]})",
    }


def _trigger_immediate_drain() -> None:
    """Spawns an asynchronous background drain pass to achieve sub-second execution."""
    try:
        # Launch a detached python one-liner invoking drain_directives
        cmd = [
            sys.executable,
            "-c",
            "import sys, os; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); "
            "import agent_auto_directive; agent_auto_directive.drain_directives()",
        ]
        script_dir = os.path.dirname(os.path.abspath(__file__))
        subprocess.Popen(
            cmd,
            cwd=script_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def _is_auto_gate_open() -> bool:
    """Checks the global mod+a auto gate. Fails closed (False)."""
    try:
        lib = base._auto_lib()
        if lib and hasattr(lib, "auto_gate_open"):
            return bool(lib.auto_gate_open())
    except Exception:
        pass

    try:
        from common.defaults import is_agent_auto_enabled
        return bool(is_agent_auto_enabled())
    except Exception:
        pass

    return False


def _resolve_target_session(target: str) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Resolves target grammar into (type, socket, session, host).

    Returns:
        (kind, sock, sess, host)
        kind: 'remote' | 'agent' | 'tmux' | 'kitty' | 'pty' | None
    """
    target = target.strip()
    if target.startswith("remote:"):
        rest = target[len("remote:"):]
        host, _, sess = rest.partition("/")
        return "remote", "remote", sess, host
    if target.startswith("agent:"):
        conv = target[len("agent:"):]
        return "agent", "agy", conv, None
    if target.startswith("tmux:"):
        rest = target[len("tmux:"):]
        if "/" in rest:
            sock, _, sess = rest.partition("/")
            return "tmux", sock, sess, None
        return "tmux", "agy", rest, None
    if target.startswith("kitty:"):
        kid = target[len("kitty:"):]
        return "kitty", None, kid, None
    if target.startswith("pty:"):
        pname = target[len("pty:"):]
        return "pty", None, pname, None

    if target.startswith("hat:"):
        persona = target[len("hat:"):].strip().lower()
        try:
            ws = base._workspaces()
            if ws:
                for r in ws.sessions():
                    if r.get("hat") == persona:
                        sess = r.get("session")
                        sock = r.get("socket") or "agy"
                        return "tmux", sock, sess, None
        except Exception:
            pass
        return "hat", None, persona, None

    # Fallback: bare name treated as session
    return "tmux", "agy", target, None


def _check_target_busy(kind: str, sock: Optional[str], sess: Optional[str], host: Optional[str]) -> Tuple[bool, str]:
    """Checks if the target pane/session is currently actively running or buffered.

    Returns:
        (is_busy, reason_string)
    """
    if kind == "remote":
        # Check remote stillness if remote lib available
        rmod = base._remote_lib()
        if rmod and hasattr(rmod, "capture_remote_tmux"):
            try:
                pane_text = rmod.capture_remote_tmux(host, sess, lines=100)
                if pane_text:
                    status = verdict_mod._terminal_status(pane_text)
                    if status == "running":
                        return True, "Remote session is actively running a command"
            except Exception:
                pass
        return False, "ok"

    if kind in ("agent", "tmux"):
        try:
            pane_text, _, err = capture._capture_agent_text(sock or "agy", sess or "", allow_default=True)
            if err:
                return False, f"Could not capture pane: {err}"
            pane_text = capture._deghost_pane_text(
                sock or "agy", sess or "", pane_text, allow_default=True,
                conv=(sess or "" if kind == "agent" else ""))
            status = verdict_mod._terminal_status(pane_text)
            if status == "running":
                # Check for buffered composer text
                if (not verdict_mod._pane_shows_active_markers(pane_text) and
                        verdict_mod._pane_has_buffered_input(pane_text)):
                    return True, "Target pane has unsubmitted input in composer"
                return True, "Target pane is actively running a process"
        except Exception:
            pass
        return False, "ok"

    return False, "ok"


def _is_target_alive(kind: str, sock: Optional[str], sess: Optional[str], host: Optional[str]) -> bool:
    """Checks whether the target agent session is actively running/alive."""
    if not sess:
        return False
    if kind == "remote":
        rmod = base._remote_lib()
        if rmod is None:
            return False
        # Preferred: dedicated existence probe when the engine ships one.
        if hasattr(rmod, "remote_session_exists"):
            try:
                return bool(rmod.remote_session_exists(host or "local", sess))
            except Exception:
                return False
        # Fallback: capture over SSH; substantive pane text proves the
        # session exists (Milestone 105 — engine has no exists probe).
        # capture_remote_tmux never returns "" on failure (it emits
        # 'No pane content' / 'Error ...' sentinels), so match those.
        if hasattr(rmod, "capture_remote_tmux"):
            try:
                text = (rmod.capture_remote_tmux(
                    host or "local", sess, lines=5) or "").strip()
                if not text or text in ("No pane content",):
                    return False
                if text.startswith("Error capturing remote pane:"):
                    return False
                return True
            except Exception:
                return False
        return False
    if kind in ("agent", "tmux"):
        try:
            if capture._tmux_session_exists(sock or "agy", sess, allow_default=True):
                return True
            if kind == "agent" and hasattr(capture, "_tmux_session_exists_anywhere"):
                return bool(capture._tmux_session_exists_anywhere(sess))
        except Exception:
            return False
        return False
    if kind in ("kitty", "pty", "hat"):
        return True
    return False


def _restore_dead_target(target: str, envelope: Dict[str, Any]) -> Tuple[bool, str]:
    """Invokes restore.engine.resurrect_session to resurrect a dead agent session."""
    kind, sock, sess, host = _resolve_target_session(target)
    if not sess:
        return False, f"Cannot resolve session from target '{target}'"

    try:
        from restore import topology as r_topo
        from restore import engine as r_eng
    except ImportError as e:
        return False, f"Restore subsystem unavailable: {e}"

    sessions = []
    try:
        sessions = r_topo.get_restorable_sessions(target_host=host)
    except Exception:
        pass

    matched = None
    for s in sessions:
        cid = s.get("id") or ""
        sname = s.get("session_name") or ""
        name = s.get("name") or ""
        if cid == sess or cid.startswith(sess) or sname == sess or name == sess:
            matched = s
            break

    if not matched:
        harness = "agy" if kind == "agent" else "agy"
        matched = {
            "id": sess,
            "session_name": sess,
            "socket_name": sock or "agy",
            "host": host or "local",
            "harness": harness,
            "workspace": str(base.HOME),
        }

    extra = envelope.get("extra") or {}
    surface_mode = extra.get("mode") or ("kitty" if extra.get("kitty") else "detached")
    payload = envelope.get("payload") or None

    try:
        ok = r_eng.resurrect_session(
            session=matched,
            instruction=payload,
            mode=surface_mode,
            target_host=host,
            sync_preflight=False,
            allow_focus=False,
        )
        if ok:
            # Autonomous heal (no operator review): count it toward
            # the crash guardrail like a daemon sweep does.
            try:
                r_topo.bump_crash_counter(matched.get("id", ""))
            except Exception:
                pass
            return True, f"resurrected:{matched.get('id', sess)}"
        return False, "resurrect_session returned False"
    except Exception as e:
        return False, f"resurrect_session exception: {e}"


def _capture_for_verdict(target: str, kind: str, sock: Optional[str],
                       sess: Optional[str]) -> Tuple[str, str]:
    """Capture recipient pane text for the pre-delivery verdict.

    Returns (text, error); error is "" on success. Remote targets
    capture over SSH; local targets use the standard agent-text
    capture with deghosting (ghosts are prefill, never verdict
    input — same rule as the Alt+A pipeline).
    """
    try:
        if kind == "remote":
            lib = base._auto_lib()
            if lib is None or not hasattr(lib, "capture_pane_unified"):
                return "", "auto drivers unavailable"
            text = lib.capture_pane_unified(target, lines=60) or ""
            if not text.strip():
                return "", "no pane text captured"
            return text, ""
        pane_text, _, err = capture._capture_agent_text(
            sock or "agy", sess or "", allow_default=True)
        if err:
            return "", err
        try:
            pane_text = capture._deghost_pane_text(
                sock or "agy", sess or "", pane_text, allow_default=True,
                conv=(sess or "" if kind == "agent" else ""))
        except Exception:
            pass
        if not (pane_text or "").strip():
            return "", "no pane text captured"
        return pane_text, ""
    except Exception as e:
        return "", f"{type(e).__name__}: {e}"[:120]


def _verdict_for_directive(pane_text: str, force: bool = False) -> Dict[str, Any]:
    """Peer-cue verdict: explicit-press semantics, conservative defaults.

    A peer directive is an explicit press (explicit_trigger=True: fresh
    verdict, no cooldown, no cache), but allow_completed=False (Option A):
    turn-complete panes refuse statically without burning a model call —
    resurrection needs verb 'restore'. Fail-closed throughout.

    force=True mirrors Alt+A x2: the model drafts a follow-up into a
    busy/completed pane instead of refusing. The drain never sets it —
    peers cannot force; only a future explicit UX may.
    """
    try:
        return verdict_mod._idle_progress_decision(
            pane_text, explicit_trigger=True, allow_completed=False,
            force=force)
    except Exception as e:
        return {"needs_nudge": False,
                "reason": f"verdict error: {type(e).__name__}: {e}"[:120]}


def _confirm_directive_delivery(target: str, kind: str, sock: Optional[str],
                                sess: Optional[str],
                                prompt_text: str) -> Optional[bool]:
    """Echo-confirm a delivered directive cue. True/False/None (None =
    drivers unavailable, legacy unconfirmed path). Never raises.

    Confirms on the payload's last line, not the whole formatted cue:
    the shell echoes each submitted line separately with its own
    prompt/errors interleaved, so the multi-line cue text never
    appears as one contiguous run. The payload line is the
    lowest-common evidence — present iff the send landed.
    """
    lines = [ln.strip() for ln in (prompt_text or "").splitlines()
             if ln.strip()]
    needle = lines[-1] if lines else (prompt_text or "")
    # Remote legs must keep the full grammar: _confirm_nudge_delivery
    # routes on sess startswith "remote:" for the SSH confirm path.
    confirm_sess = target if kind == "remote" else (sess or "")
    try:
        return nudge_mod._confirm_nudge_delivery(
            False, "", sock or "agy", confirm_sess, True, needle)
    except Exception:
        return False


def _deliver_prompt_to_target(target: str, prompt_text: str) -> Tuple[bool, str]:
    """Delivers the formatted prompt cue to the target using unified delivery."""
    try:
        lib = base._auto_lib()
        if lib and hasattr(lib, "send_keys_unified"):
            ok, dest = lib.send_keys_unified(target, prompt_text, enter=True, literal=True)
            return ok, dest
    except Exception as e:
        return False, f"send_keys_unified exception: {e}"

    # Fallback to local tmux injection if auto lib unavailable
    kind, sock, sess, _ = _resolve_target_session(target)
    if kind in ("agent", "tmux") and sess:
        try:
            ok = capture.send_keys_to_session(sess, prompt_text, socket=sock or "agy", allow_default=True, enter=True)
            return ok, f"tmux:{sock}:{sess}"
        except Exception as e:
            return False, f"send_keys_to_session error: {e}"

    return False, f"No viable delivery mechanism for target '{target}'"


def _recover_stale_inflight_directives(max_age_sec: float = 120.0, now: Optional[float] = None) -> None:
    """Re-queue any `.inflight.<pid>` outbox files stranded by a crashed drainer."""
    t = now if now is not None else time.time()
    for inflight_path in glob.glob(os.path.join(OUTBOX_DIR, "*.json.inflight.*")):
        try:
            if (t - os.path.getmtime(inflight_path)) >= max_age_sec:
                base_json = inflight_path.split(".inflight.", 1)[0]
                if not os.path.exists(base_json):
                    os.replace(inflight_path, base_json)
                else:
                    os.unlink(inflight_path)
        except OSError:
            pass


def _requeue_claimed_directive(claim_path: str, orig_path: str, dry_run: bool) -> None:
    """Return a claimed `.inflight.<pid>` file back to `.json` so the next sweep retries it."""
    if not dry_run and claim_path != orig_path and os.path.exists(claim_path):
        try:
            os.replace(claim_path, orig_path)
        except OSError:
            pass


def drain_directives(dry_run: bool = False, max_batch: int = 20) -> List[Dict[str, Any]]:
    """Scans and drains pending directive envelopes from ~/.pixos/directives/outbox/.

    Processes valid envelopes subject to:
    - JSON envelope schema validation
    - Global mod+a auto gate
    - Target stillness and busy-check
    - Envelope verb routing

    Archiving & Audit:
    - Successfully processed or non-retryable envelopes are moved to ~/.pixos/directives/archive/.
    - Every action and refusal is recorded in ~/.pixos/directives/audit.jsonl.
    """
    ensure_directive_dirs()
    if not dry_run:
        _recover_stale_inflight_directives()
    pattern = os.path.join(OUTBOX_DIR, "*.json")
    files = sorted(glob.glob(pattern), key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0)

    results: List[Dict[str, Any]] = []
    gate_open = _is_auto_gate_open()

    for path in files[:max_batch]:
        if not os.path.exists(path):
            continue

        filename = os.path.basename(path)
        nonce = os.path.splitext(filename)[0]

        claim_path = path
        if not dry_run:
            claim_path = f"{path}.inflight.{os.getpid()}"
            try:
                os.replace(path, claim_path)
            except OSError:
                # Another drainer already claimed or removed this envelope
                continue

        try:
            with open(claim_path, "r", encoding="utf-8") as f:
                envelope = json.load(f)
        except Exception as e:
            # Corrupted / invalid JSON
            _directive_audit_log("rejected_corrupt", {"nonce": nonce, "file": path, "error": str(e)})
            if not dry_run:
                malformed_dest = os.path.join(ARCHIVE_DIR, f"{nonce}.malformed")
                shutil.move(claim_path, malformed_dest)
            results.append({"nonce": nonce, "success": False, "outcome": "malformed_json", "error": str(e)})
            continue

        # Schema Validation
        valid, val_err = validate_directive_envelope(envelope)
        if not valid:
            _directive_audit_log("rejected_schema", {"nonce": nonce, "error": val_err, "envelope": envelope})
            if not dry_run:
                invalid_dest = os.path.join(ARCHIVE_DIR, f"{nonce}.invalid")
                shutil.move(claim_path, invalid_dest)
            results.append({"nonce": nonce, "success": False, "outcome": "schema_invalid", "error": val_err})
            continue

        target = envelope["target"]
        verb = envelope["verb"]
        issuer = envelope["issuer"]
        depth = envelope.get("depth", 1)

        # 1. Handle verbs that do not require mod+a gate:
        # 'request-approval' and 'escalate' notify humans / operators regardless of whether auto-pilot is ON
        if verb == "request-approval":
            title = f"Agent Approval Request ({issuer})"
            body = f"Reason: {envelope['reason']}\n{envelope.get('payload', '')}"
            audit._notify_summary(title, body)
            _directive_audit_log("approval_requested", {
                "nonce": nonce,
                "issuer": issuer,
                "target": target,
                "reason": envelope["reason"],
            })
            try:
                from pixie import mesh_client
                appr_data = {
                    "approval_id": f"appr-{nonce}",
                    "node": socket.gethostname().split(".")[0].lower(),
                    "target": target,
                    "title": title,
                    "reason": envelope["reason"],
                    "staged_cmd": str(envelope.get("payload", "")),
                    "issuer": issuer,
                    "created_at": time.time(),
                }
                mesh_client.publish_pending_approval(appr_data)
            except Exception:
                pass
            if not dry_run:
                shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
            results.append({"nonce": nonce, "success": True, "outcome": "approval_requested", "verb": verb})
            continue

        if verb == "escalate":
            title = f"Agent Escalation Alert ({issuer})"
            body = f"Reason: {envelope['reason']}\n{envelope.get('payload', '')}"
            audit._notify_summary(title, body)
            _directive_audit_log("escalated", {
                "nonce": nonce,
                "issuer": issuer,
                "target": target,
                "reason": envelope["reason"],
            })
            if not dry_run:
                shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
            results.append({"nonce": nonce, "success": True, "outcome": "escalated", "verb": verb})
            continue

        # 2. Gate check for automated injection verbs (cue-peer, yield-turn, handoff, restore)
        if not gate_open:
            _requeue_claimed_directive(claim_path, path, dry_run)
            _directive_audit_log("gate_closed_hold", {
                "nonce": nonce,
                "target": target,
                "verb": verb,
                "issuer": issuer,
                "message": "Global mod+a auto gate is closed; holding directive in outbox",
            })
            results.append({
                "nonce": nonce,
                "success": False,
                "outcome": "gate_closed_hold",
                "message": "mod+a auto gate closed; directive held in outbox",
            })
            continue

        kind, sock, sess, host = _resolve_target_session(target)

        # 2b. Autonomous Hat Swarm Directive Routing
        if kind == "hat":
            try:
                from hat import swarm_engine
            except ImportError:
                import swarm_engine

            task_id = envelope.get("task_id") or envelope.get("extra", {}).get("task_id") or nonce
            from_hat = envelope.get("from_hat") or envelope.get("extra", {}).get("from_hat") or "developer"
            target_hat = sess or "auditor"
            raw_payload = envelope.get("payload")
            if isinstance(raw_payload, str):
                try:
                    payload = json.loads(raw_payload)
                    if not isinstance(payload, dict):
                        payload = {"content": raw_payload}
                except Exception:
                    payload = {"content": raw_payload}
            elif isinstance(raw_payload, dict):
                payload = dict(raw_payload)
            else:
                payload = {}

            if isinstance(envelope.get("extra"), dict):
                for ek, ev in envelope["extra"].items():
                    if ek not in payload:
                        payload[ek] = ev

            session_id = envelope.get("session_id") or envelope.get("extra", {}).get("session_id", "")

            if "worktree_slug" not in payload and envelope.get("worktree_slug"):
                payload["worktree_slug"] = envelope["worktree_slug"]

            swarm_res = swarm_engine.handle_swarm_directive(
                task_id=task_id,
                from_hat=from_hat,
                target_hat=target_hat,
                payload=payload,
                session_id=session_id,
            )

            if swarm_res.get("escalated"):
                title = f"Swarm Escalation: Task {task_id[:8]}"
                reason = swarm_res.get("reason", "Max retries exceeded in audit loop")
                audit._notify_summary(title, f"Task escalated to Operator review: {reason}")
                _directive_audit_log("swarm_escalated", {
                    "nonce": nonce,
                    "task_id": task_id,
                    "target_hat": target_hat,
                    "reason": reason,
                })
                if not dry_run:
                    shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
                results.append({
                    "nonce": nonce,
                    "success": False,
                    "outcome": "swarm_escalated",
                    "reason": reason,
                    "task_id": task_id,
                })
                continue
            elif not swarm_res.get("success"):
                reason = swarm_res.get("reason", "Swarm transition refused")
                _directive_audit_log("swarm_rejected", {
                    "nonce": nonce,
                    "task_id": task_id,
                    "from_hat": from_hat,
                    "target_hat": target_hat,
                    "reason": reason,
                })
                if not dry_run:
                    shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.failed"))
                results.append({
                    "nonce": nonce,
                    "success": False,
                    "outcome": "swarm_rejected",
                    "reason": reason,
                    "task_id": task_id,
                })
                continue
            else:
                new_hat = swarm_res.get("new_hat")
                msg = swarm_res.get("message", "Swarm transition succeeded")
                _directive_audit_log("swarm_transitioned", {
                    "nonce": nonce,
                    "task_id": task_id,
                    "from_hat": from_hat,
                    "new_hat": new_hat,
                    "message": msg,
                })
                if not dry_run:
                    shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
                results.append({
                    "nonce": nonce,
                    "success": True,
                    "outcome": "swarm_transitioned",
                    "new_hat": new_hat,
                    "message": msg,
                    "task_id": task_id,
                })
                continue

        # 3. Cross-node remote directive dispatch over Zenoh mesh (WO-AUTO-011)
        if kind == "remote" and host:
            local_host = socket.gethostname().split(".")[0].lower()
            if host.strip().lower() not in ("localhost", "127.0.0.1", local_host):
                try:
                    from pixie import mesh_client
                    m_res = mesh_client.dispatch_mesh_directive(host, envelope)
                    if m_res.get("ok"):
                        _directive_audit_log("relayed_remote_mesh", {
                            "nonce": nonce,
                            "target_node": host,
                            "transport": m_res.get("transport", "zenoh"),
                            "verb": verb,
                        })
                        if not dry_run:
                            shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
                        results.append({
                            "nonce": nonce,
                            "success": True,
                            "outcome": "relayed_remote",
                            "transport": m_res.get("transport"),
                            "target_node": host,
                            "verb": verb,
                        })
                        continue
                    else:
                        _directive_audit_log("relay_remote_failed", {
                            "nonce": nonce,
                            "target_node": host,
                            "error": m_res.get("error"),
                        })
                except Exception as e:
                    _directive_audit_log("relay_remote_exception", {"nonce": nonce, "error": str(e)})

        # 4. Target Liveness & Auto-Restore Handling
        is_alive = _is_target_alive(kind, sock, sess, host)
        if not is_alive:
            auto_restore_requested = (verb == "restore") or bool(envelope.get("extra", {}).get("auto_restore"))
            if auto_restore_requested:
                r_ok, r_msg = _restore_dead_target(target, envelope)
                if not r_ok:
                    _directive_audit_log("restore_failed", {
                        "nonce": nonce,
                        "target": target,
                        "verb": verb,
                        "error": r_msg,
                    })
                    audit._notify_summary("Agent Restore Failed",
                                          f"Failed to resurrect {target} for directive {nonce[:8]}: {r_msg}")
                    if not dry_run:
                        shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.failed"))
                    results.append({
                        "nonce": nonce,
                        "success": False,
                        "outcome": "restore_failed",
                        "error": r_msg,
                    })
                    continue
                else:
                    _directive_audit_log("restored", {
                        "nonce": nonce,
                        "target": target,
                        "verb": verb,
                        "delivery": r_msg,
                    })
                    if verb == "restore":
                        if not dry_run:
                            shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
                        results.append({
                            "nonce": nonce,
                            "success": True,
                            "outcome": "restored",
                            "verb": verb,
                            "delivery": r_msg,
                        })
                        continue
            else:
                _requeue_claimed_directive(claim_path, path, dry_run)
                _directive_audit_log("target_dead_refusal", {
                    "nonce": nonce,
                    "target": target,
                    "verb": verb,
                    "message": "Target is dead; emit with --restore or verb 'restore' to resurrect",
                })
                results.append({
                    "nonce": nonce,
                    "success": False,
                    "outcome": "target_dead",
                    "message": "Target is dead; emit with --restore or verb 'restore' to resurrect",
                })
                continue
        else:
            # Target is already alive! If verb == 'restore', handle idempotently
            if verb == "restore":
                _directive_audit_log("restore_skipped_already_alive", {
                    "nonce": nonce,
                    "target": target,
                })
                if envelope.get("payload"):
                    prompt_cue = format_directive_prompt(envelope)
                    exec_ok, exec_dest = _deliver_prompt_to_target(target, prompt_cue)
                else:
                    exec_ok = True
                    exec_dest = f"already_alive:{target}"
                if not dry_run:
                    shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
                results.append({
                    "nonce": nonce,
                    "success": True,
                    "outcome": "already_alive",
                    "verb": verb,
                    "delivery": exec_dest,
                })
                continue

        # 4. Target Stillness & Busy Check
        is_busy, busy_reason = _check_target_busy(kind, sock, sess, host)
        if is_busy:
            _requeue_claimed_directive(claim_path, path, dry_run)
            _directive_audit_log("busy_refused", {
                "nonce": nonce,
                "target": target,
                "verb": verb,
                "issuer": issuer,
                "reason": busy_reason,
            })
            results.append({
                "nonce": nonce,
                "success": False,
                "outcome": "busy_refused",
                "message": f"Target busy: {busy_reason}",
            })
            # Kept in outbox for retry on next sweep
            continue

        # 5. Capture recipient text for the pre-delivery verdict
        # (WO-AUTO-021). Capture failure keeps the envelope queued —
        # the target may be mid-churn; retry on the next sweep.
        needs_pipeline = verb in ("cue-peer", "handoff") or (
            verb == "yield-turn" and envelope.get("payload"))
        pane_text = ""
        if needs_pipeline:
            pane_text, cap_err = _capture_for_verdict(target, kind, sock, sess)
            if cap_err:
                _requeue_claimed_directive(claim_path, path, dry_run)
                _directive_audit_log("capture_failed", {
                    "nonce": nonce,
                    "target": target,
                    "verb": verb,
                    "error": cap_err,
                })
                results.append({
                    "nonce": nonce,
                    "success": False,
                    "outcome": "capture_failed",
                    "message": f"Cannot read {target}: {cap_err}",
                })
                continue

        # 6. Verdict: explicit-press semantics, conservative defaults
        # (allow_completed=False — turn-complete panes refuse statically;
        # resurrection needs verb 'restore'). Refusals archive as
        # non-retryable with the reason; never silent. A transient
        # single-flight hold (sibling verdict mid-flight) stays queued
        # for retry instead — it is contention, not a decision.
        if needs_pipeline:
            vres = _verdict_for_directive(pane_text)
            if not vres.get("needs_nudge"):
                if vres.get("single_flight_hold"):
                    _requeue_claimed_directive(claim_path, path, dry_run)
                    _directive_audit_log("verdict_deferred", {
                        "nonce": nonce,
                        "target": target,
                        "verb": verb,
                        "reason": vres.get("reason", "sibling verdict in flight"),
                    })
                    results.append({
                        "nonce": nonce,
                        "success": False,
                        "outcome": "verdict_deferred",
                        "message": "Sibling verdict in flight; held for retry",
                    })
                    continue
                _directive_audit_log("verdict_refused", {
                    "nonce": nonce,
                    "target": target,
                    "verb": verb,
                    "issuer": issuer,
                    "reason": vres.get("reason", "verdict refused"),
                    "terminal_status": vres.get("terminal_status", ""),
                })
                if not dry_run:
                    shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
                results.append({
                    "nonce": nonce,
                    "success": False,
                    "outcome": "verdict_refused",
                    "message": f"Verdict refused: {vres.get('reason', '')}",
                })
                continue

        # 7. Action Execution (delivery transport unchanged)
        exec_ok = False
        exec_dest = ""

        if verb in ("cue-peer", "handoff"):
            prompt_cue = format_directive_prompt(envelope)
            exec_ok, exec_dest = _deliver_prompt_to_target(target, prompt_cue)
        elif verb == "yield-turn":
            # If payload provided, deliver to target; otherwise record yield
            if envelope.get("payload"):
                prompt_cue = format_directive_prompt(envelope)
                exec_ok, exec_dest = _deliver_prompt_to_target(target, prompt_cue)
            else:
                exec_ok = True
                exec_dest = f"yielded:{issuer}"

        # 8. Confirm delivery by pane echo (WO-AUTO-021). True → executed;
        # False → delivery_unconfirmed (archived, never silent success);
        # None → executed_unconfirmed (drivers unavailable, honest label).
        confirmed: Optional[bool] = None
        if exec_ok and needs_pipeline:
            confirmed = _confirm_directive_delivery(
                target, kind, sock, sess, prompt_cue)

        # 9. Archive & Audit Record
        if exec_ok and (not needs_pipeline or confirmed is True):
            _directive_audit_log("executed", {
                "nonce": nonce,
                "target": target,
                "verb": verb,
                "issuer": issuer,
                "depth": depth,
                "delivery": exec_dest,
                "confirmed": True,
            })
            if not dry_run:
                shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
            results.append({
                "nonce": nonce,
                "success": True,
                "outcome": "executed",
                "verb": verb,
                "delivery": exec_dest,
                "confirmed": True,
            })
        elif exec_ok and confirmed is None:
            _directive_audit_log("executed_unconfirmed", {
                "nonce": nonce,
                "target": target,
                "verb": verb,
                "issuer": issuer,
                "delivery": exec_dest,
                "message": "drivers unavailable; echo not checked",
            })
            if not dry_run:
                shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
            results.append({
                "nonce": nonce,
                "success": True,
                "outcome": "executed_unconfirmed",
                "verb": verb,
                "delivery": exec_dest,
                "confirmed": None,
            })
        elif exec_ok:
            _directive_audit_log("delivery_unconfirmed", {
                "nonce": nonce,
                "target": target,
                "verb": verb,
                "error": "echo missing after confirm poll",
            })
            if not dry_run:
                shutil.move(claim_path, os.path.join(ARCHIVE_DIR, f"{nonce}.json"))
            results.append({
                "nonce": nonce,
                "success": False,
                "outcome": "delivery_unconfirmed",
                "error": exec_dest,
            })
        else:
            _requeue_claimed_directive(claim_path, path, dry_run)
            _directive_audit_log("delivery_failed", {
                "nonce": nonce,
                "target": target,
                "verb": verb,
                "error": exec_dest,
            })
            results.append({
                "nonce": nonce,
                "success": False,
                "outcome": "delivery_failed",
                "error": exec_dest,
            })

    return results


def list_outbox_directives() -> List[Dict[str, Any]]:
    """Returns all pending directive envelopes currently in the outbox."""
    ensure_directive_dirs()
    pattern = os.path.join(OUTBOX_DIR, "*.json")
    files = sorted(glob.glob(pattern), key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0)

    out = []
    for p in files:
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["_path"] = p
            out.append(data)
        except Exception:
            continue
    return out


def list_archive_directives(limit: int = 20) -> List[Dict[str, Any]]:
    """Returns recent archived directive envelopes."""
    ensure_directive_dirs()
    pattern = os.path.join(ARCHIVE_DIR, "*.json")
    files = sorted(glob.glob(pattern), key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)

    out = []
    for p in files[:limit]:
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["_path"] = p
            out.append(data)
        except Exception:
            continue
    return out
