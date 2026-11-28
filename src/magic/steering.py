"""Pattern C nervous-system steering: daemon, prompts, verdicts, choice consults.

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

# Explicit sibling imports: this file is exec-loaded into the
# system_one namespace in production, but direct imports (tests,
# probes, tooling) used to hit NameError on every helper below.
# Import what exists; the exec-loader globals still win when present.
try:
    from magic.cascade import (
        detect_active_execution,
        evaluate_worker_completion,
        last_meaningful_line,
        model_context_tail,
        pane_hit_credit_wall,
        pane_last_line_state,
        stable_override_fingerprint,
    )
except ImportError:
    try:
        from cascade import (
            detect_active_execution,
            evaluate_worker_completion,
            last_meaningful_line,
            model_context_tail,
            pane_hit_credit_wall,
            pane_last_line_state,
            stable_override_fingerprint,
        )
    except ImportError:
        pass
try:
    query_single_turn_llm = globals()["query_single_turn_llm"]
    resolve_openrouter_api_key = globals()["resolve_openrouter_api_key"]
    resolve_single_turn_model = globals()["resolve_single_turn_model"]
except KeyError:
    try:
        from magic.classify import (
            query_single_turn_llm,
            resolve_openrouter_api_key,
            resolve_single_turn_model,
        )
    except ImportError:
        try:
            from classify import (
                query_single_turn_llm,
                resolve_openrouter_api_key,
                resolve_single_turn_model,
            )
        except ImportError:
            pass
try:
    from common.defaults import is_openrouter_circuit_open
except ImportError:
    pass


# ----------------------------------------------------------------------
# 6. Pattern C: Nervous System Agent Steering & PiX OS CLI Orchestration
# ----------------------------------------------------------------------

DEFAULT_STEERING_SOCKET = os.environ.get(
    "PIXOS_STEERING_SOCKET",
    os.path.expanduser("~/.cache/pixos/steering.sock")
)


def query_steering_daemon(
    method: str,
    params: Dict[str, Any],
    socket_path: Optional[str] = None,
    timeout_sec: float = 2.0,
) -> Optional[Dict[str, Any]]:
    """
    Sub-5ms UNIX domain socket query to persistent TypeScript SteeringDaemon.
    Returns parsed result dict or None if socket is unavailable.
    """
    import socket
    target_socket = socket_path or DEFAULT_STEERING_SOCKET
    if not os.path.exists(target_socket):
        return None

    req = {
        "id": f"py-{int(time.time() * 1000)}",
        "method": method,
        "params": params,
    }
    payload = (json.dumps(req) + "\n").encode("utf-8")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_sec)
    try:
        sock.connect(target_socket)
        sock.sendall(payload)

        # Read line response
        buffer = b""
        while b"\n" not in buffer:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buffer += chunk

        line = buffer.split(b"\n")[0].decode("utf-8").strip()
        if not line:
            return None
        data = json.loads(line)
        if data.get("error"):
            return None
        res = data.get("result")
        if isinstance(res, dict):
            res["runner"] = "daemon_socket"
        return res
    except Exception:
        return None
    finally:
        sock.close()


def generate_agent_steering_prompt(
    context: Dict[str, Any],
    model: Optional[str] = None,
    timeout_sec: float = 6.0,
    prefer_typescript: bool = True,
) -> Dict[str, Any]:
    """
    Layer 2: Synthesizes a focused 1-2 sentence corrective steering prompt
    when an agent is STALLED or looping on errors.
    Queries persistent steering daemon first, falling back to single-turn LLM.
    """
    # 1. Try steering daemon over UNIX socket
    if prefer_typescript:
        daemon_res = query_steering_daemon("steer_prompt", context, timeout_sec=1.5)
        if daemon_res is not None and isinstance(daemon_res, dict) and daemon_res.get("prompt"):
            return daemon_res

    # 2. Try one-shot node if prefer_typescript
    if prefer_typescript and shutil.which("node"):
        ts_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "steering.ts")
        if os.path.exists(ts_script):
            try:
                proc = subprocess.run(
                    ["node", "--experimental-strip-types", ts_script, "--stdin", "--steer-prompt", "--json"],
                    input=json.dumps(context),
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    parsed["runner"] = "typescript"
                    return parsed
            except Exception:
                pass

    # 3. Direct Python single-turn LLM via query_single_turn_llm
    target_model = resolve_single_turn_model(model)
    pane_text = context.get("pane_text", "")
    tail_text = model_context_tail(pane_text or "", n=25)
    objective = context.get("task_objective") or "Resolve errors and complete pending task"

    api_key = os.environ.get("OPENROUTER_API_KEY")
    if _SHARED_OPENROUTER_KEY_RESOLVER:
        api_key = _SHARED_OPENROUTER_KEY_RESOLVER(api_key)

    if api_key:
        try:
            res = query_single_turn_llm(
                messages=[
                    {
                        "role": "system",
                        "content": "You are PiX OS Nervous System (Layer 2 Generative Steering). An autonomous agent is stalled, looping on errors, or drifting. Generate a concise, directive 1-2 sentence corrective steering prompt to guide the agent out of the loop."
                    },
                    {
                        "role": "user",
                        "content": f"Active Objective: {objective}\nRecent Terminal Output:\n{tail_text}\n\nSynthesize a direct 1-2 sentence steering prompt."
                    }
                ],
                model=target_model,
                api_key=api_key,
                timeout=timeout_sec,
                caller="steer:steering-prompt",
                target=str(context.get("session") or
                           context.get("surface") or ""),
                notify_telemetry=False,
            )
            content = res.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            if content:
                return {
                    "prompt": content,
                    "confidence": 0.90,
                    "reasoning": f"Single-turn LLM ({target_model}) generated contextual steering prompt.",
                    "provider": "openrouter",
                    "model": target_model,
                    "runner": "python"
                }
        except Exception:
            pass

    # 4. Local Python fallback heuristic
    tail_lower = tail_text.lower()
    prompt = "Please verify test results and proceed with the current task implementation."
    if any(k in tail_lower for k in ("error", "failed", "traceback")):
        prompt = "A recent command failed with an unhandled error. Please inspect the error traceback and fix the underlying issue before retrying."
    elif any(k in tail_lower for k in ("not found", "cannot find")):
        prompt = "A required file or dependency was not found. Check file paths and environment configuration."
    elif context.get("activity_state") == "STALLED":
        prompt = "Agent activity appears stalled. Review recent changes, verify assertions, and proceed with the next step."

    return {
        "prompt": prompt,
        "confidence": 0.80,
        "reasoning": "Calibrated reflex generated fallback steering prompt based on error indicators.",
        "provider": "local_reflex",
        "model": "reflex_heuristic",
        "runner": "python"
    }


# One-shot override arming a second explicit press to progress past a
# terminal (Goal 100%) pane. Keyed by pane hash (no session identity is
# available here): the same parked pane pressed twice within the TTL is
# an operator-cleared progression; a changed pane re-arms. Automatic
# paths never arm or fire. Best-effort disk store (Alt+A presses are
# separate processes); pane hashes only, never pane content.
# 10-minute arm window: operators read the hold message, check the pane,
# then re-press — 120s expired mid-thought and re-armed forever.
# Safety stays in hash-equality (identical pane required); TTL is only
# a backstop against ancient arms firing on coincidentally same panes.
PROGRESS_OVERRIDE_TTL_SEC = 600
_PROGRESS_OVERRIDE_MAX = 64
_PROGRESS_OVERRIDE_FILE = "progress_overrides.json"


def _progress_override_path() -> str:
    return os.path.join(resolve_steering_log_dir(), _PROGRESS_OVERRIDE_FILE)


def _progress_override_load() -> Dict[str, Any]:
    try:
        with open(_progress_override_path(), "r", encoding="utf-8") as f:
            store = json.load(f)
    except Exception:
        return {}
    if not isinstance(store, dict):
        return {}
    now = time.time()
    return {h: t for h, t in store.items()
            if isinstance(t, (int, float)) and now - t < PROGRESS_OVERRIDE_TTL_SEC}


def _progress_override_save(store: Dict[str, Any]) -> None:
    while len(store) > _PROGRESS_OVERRIDE_MAX:
        store.pop(min(store, key=lambda h: store[h]))
    os.makedirs(os.path.dirname(_progress_override_path()), exist_ok=True)
    with open(_progress_override_path(), "w", encoding="utf-8") as f:
        json.dump(store, f)


def _progress_override_ready(pane_hash: str) -> bool:
    """True when this exact parked pane was held on an earlier explicit press."""
    try:
        return pane_hash in _progress_override_load()
    except Exception:
        return False


def _progress_override_arm(pane_hash: str) -> None:
    try:
        store = _progress_override_load()
        store[pane_hash] = time.time()
        _progress_override_save(store)
    except Exception:
        pass


def _progress_override_consume(pane_hash: str) -> None:
    try:
        store = _progress_override_load()
        if pane_hash in store:
            store.pop(pane_hash)
            _progress_override_save(store)
    except Exception:
        pass


# Second-press-pending flag: a press that held on the single-flight
# lease (a sibling verdict/draft was mid-flight on this exact pane)
# records the operator's insistence instead of losing it. When the
# sibling verdict then holds, it takes the flag and fires the
# override draft itself — a fast double-tap yields one send even
# though the presses overlapped (remote SSH capture + verdict latency
# makes overlap near-certain on remote panes). Keyed by
# session+pane-hash (callers composite the key): a double-tap in one
# window can never auto-fire another window's hold. TTL bounds
# staleness; a take is one-shot. Never set by automatic paths, dry
# runs, or force presses — explicit overlap only.
SECOND_PRESS_TTL_SEC = 60
_SECOND_PRESS_MAX = 64
_SECOND_PRESS_FILE = "second_press_pending.json"


def _second_press_path() -> str:
    return os.path.join(resolve_steering_log_dir(), _SECOND_PRESS_FILE)


def _second_press_load() -> Dict[str, Any]:
    try:
        with open(_second_press_path(), "r", encoding="utf-8") as f:
            store = json.load(f)
    except Exception:
        return {}
    if not isinstance(store, dict):
        return {}
    now = time.time()
    return {k: t for k, t in store.items()
            if isinstance(t, (int, float)) and now - t < SECOND_PRESS_TTL_SEC}


def _second_press_save(store: Dict[str, Any]) -> None:
    while len(store) > _SECOND_PRESS_MAX:
        store.pop(min(store, key=lambda k: store[k]))
    os.makedirs(os.path.dirname(_second_press_path()), exist_ok=True)
    with open(_second_press_path(), "w", encoding="utf-8") as f:
        json.dump(store, f)


def _second_press_mark(key: str) -> None:
    """Record a second press that arrived during a sibling verdict."""
    try:
        if not (key or "").strip():
            return
        store = _second_press_load()
        store[key.strip()] = time.time()
        _second_press_save(store)
    except Exception:
        pass


def _second_press_take(key: str) -> bool:
    """Take a pending second press (one-shot; False when absent)."""
    try:
        if not (key or "").strip():
            return False
        store = _second_press_load()
        if key.strip() not in store:
            return False
        store.pop(key.strip(), None)
        _second_press_save(store)
        return True
    except Exception:
        return False


def _session_fallback_keys(surface: str) -> list:
    """Session-scoped second-press keys derived from a surface label.

    The nudge records empty-hash (`sock:sess:`) and bare session
    (`sock:sess`) keys alongside its arm; the surface label here
    looks like `tmux:sock/sess` or `window:...`. Mirror the take
    chain the nudge already uses so a drifted pane hash still
    converts. Never raises.
    """
    try:
        text = (surface or "").strip()
        if not text:
            return []
        if text.startswith("tmux:"):
            text = text[len("tmux:"):]
        elif text.startswith("window:"):
            text = text[len("window:"):]
        text = text.strip().strip(":")
        if "/" in text:
            sock, _, sess = text.partition("/")
        elif ":" in text:
            sock, _, sess = text.partition(":")
        else:
            return []
        sock, sess = sock.strip(), sess.strip()
        if not sock or not sess:
            return []
        return [f"{sock}:{sess}:", f"{sock}:{sess}"]
    except Exception:
        return []


# Single-flight generation lease: Alt+A spawns one process per press,
# so two presses inside the same verdict window would otherwise each
# pay for a generative call and inject twice. Keyed by pane hash (the
# only identity available here), best-effort disk store beside the
# override file. A live lease means a sibling process is drafting for
# this exact pane right now: hold without spend, never queue, never
# error. TTL is a crash backstop (a killed holder's lease expires);
# the holder releases on every return path. Automatic paths never
# claim: only operator-shaped verdicts (explicit or forced) run here.
# The hold reason is user-facing (it surfaces verbatim in the Prompt
# Trigger popup), so it reads as a deliberate hold, never an error.
GEN_LEASE_TTL_SEC = 45
GEN_IN_FLIGHT_REASON = "prompt check already in progress for this pane"
_GEN_LEASE_FILE = "gen_leases.json"
_GEN_LEASE_MAX = 64


def _gen_lease_path() -> str:
    return os.path.join(resolve_steering_log_dir(), _GEN_LEASE_FILE)


def _gen_lease_load() -> Dict[str, Any]:
    try:
        with open(_gen_lease_path(), "r", encoding="utf-8") as f:
            store = json.load(f)
    except Exception:
        return {}
    if not isinstance(store, dict):
        return {}
    now = time.time()
    return {h: t for h, t in store.items()
            if isinstance(t, (int, float)) and now - t < GEN_LEASE_TTL_SEC}


def _gen_lease_save(store: Dict[str, Any]) -> None:
    while len(store) > _GEN_LEASE_MAX:
        store.pop(min(store, key=lambda h: store[h]))
    os.makedirs(os.path.dirname(_gen_lease_path()), exist_ok=True)
    with open(_gen_lease_path(), "w", encoding="utf-8") as f:
        json.dump(store, f)


def _gen_lease_claim(pane_hash: str) -> bool:
    """Claim the single-flight lease for a pane hash (False = held).

    Atomic via a lock-file sibling (O_CREAT|O_EXCL): the old
    read-modify-write granted every racing claim, so a fast Alt+A
    x2 landed two generative drafts and two prompt injects. The
    JSON store stays as the TTL mirror; the lock file is the mutex.
    """
    try:
        if not (pane_hash or "").strip():
            return True
        lock_path = _gen_lease_path() + ".lock"
        try:
            os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        except Exception:
            pass
        now = time.time()
        lock_key = re.sub(r"[^A-Za-z0-9_.-]+", "_",
                          (pane_hash or "").strip())[:120]
        if not lock_key:
            return True
        per_hash = f"{lock_path}.{lock_key}"
        try:
            fd = os.open(per_hash, os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                         0o644)
        except FileExistsError:
            try:
                age = now - os.path.getmtime(per_hash)
            except OSError:
                return True
            if age < GEN_LEASE_TTL_SEC:
                return False
            try:
                os.utime(per_hash, (now, now))
            except OSError:
                return True
        else:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"claimed_at": now,
                                        "pid": os.getpid()}))
            except OSError:
                pass
        store = _gen_lease_load()
        store[pane_hash] = now
        _gen_lease_save(store)
        return True
    except Exception:
        return True


def _gen_lease_release(pane_hash: str) -> None:
    try:
        if (pane_hash or "").strip():
            lock_key = re.sub(r"[^A-Za-z0-9_.-]+", "_",
                              (pane_hash or "").strip())[:120]
            if lock_key:
                try:
                    os.unlink(f"{_gen_lease_path()}.lock.{lock_key}")
                except OSError:
                    pass
        store = _gen_lease_load()
        if pane_hash in store:
            store.pop(pane_hash)
            _gen_lease_save(store)
    except Exception:
        pass


def _prompt_echoes_shell_tail(prompt: str, tail: str) -> bool:
    """True when the draft merely paraphrases shell transcript lines.

    Token-overlap test: strip the prompt to word tokens (>=4 chars,
    lowercased) and require at least 3 of them to appear in the tail.
    Short generic drafts ("proceed with next milestone") share at
    most 1-2 words; a git-spew echo ("mock answer for git status:
    commit the config") shares its whole vocabulary. Filename parts
    from path-like tokens in the tail (agent_auto_trigger.py →
    agent/auto/trigger) are discounted: a legit commit message naming
    the changed files shares their vocabulary without parroting.
    """
    tail_text = tail or ""
    tail_l = tail_text.lower()
    file_parts = set()
    for tok in re.findall(r"[A-Za-z0-9_./~+-]*[A-Za-z0-9_]/[A-Za-z0-9_./~+-]*|\S+\.\w{1,5}\b", tail_text):
        file_parts.update(re.findall(r"[a-z0-9]{4,}", tok.lower()))
    words = re.findall(r"[a-z0-9]{4,}", (prompt or "").lower())
    if len(words) < 3:
        return False
    hits = sum(1 for w in set(words)
               if w in tail_l and w not in file_parts)
    return hits >= 3


def _is_openrouter_active() -> bool:
    """True when OpenRouter API key is configured AND circuit breaker is not tripped."""
    if resolve_openrouter_api_key() is None:
        return False
    try:
        from common.defaults import is_openrouter_circuit_open
        if is_openrouter_circuit_open():
            return False
    except Exception:
        pass
    return True


def _draft_progression_prompt(tail_text: str, task_block: str,
                              history_block: str, model: Optional[str],
                              timeout_sec: float, query_fn,
                              pane_text: str = "",
                              idle: bool = False,
                              harness: str = "",
                              surface: str = "") -> Dict[str, Any]:
    """Operator-cleared continuation draft for a parked agent.

    The double press already decided to progress; this call only drafts
    WHAT to send. Fail-closed throughout. Single-flight: a sibling
    Alt+A already drafting for this pane wins, and this call holds
    without spend — the operator's override always produces exactly
    one generative path. idle=True frames the draft for an idle
    (non-terminal) hold instead of a parked-at-goal pane.
    """
    target_model = resolve_single_turn_model(model)
    if not _is_openrouter_active():
        try:
            from pixie import workflow_providers
            res = workflow_providers.call_llm_with_routes(
                prompt=f"{task_block}{history_block}Live Pane Tail:\n{tail_text}\n\nProgression prompt only.",
                system="You are PiX OS progress oversight. Propose the next prompt or status check for the agent.",
                primary_route={"provider": "system_one"},
                backup_routes=[{"provider": "local_ollama"}, {"provider": "mock", "mock_response": "Proceed with next task milestone."}],
                default_timeout=timeout_sec,
                caller="steer:progression-draft",
                target=surface,
                notify=False,
            )
            if res.get("ok") and res.get("text"):
                return {"needs_nudge": True, "prompt": res["text"].strip()[:500],
                        "reason": f"progression prompt drafted via {res.get('provider', 'fallback')}",
                        "model": res.get("model", target_model), "runner": "python"}
        except Exception:
            pass
        fallback_prompt = ("Please report status on current step." if idle
                           else "Proceed with next task milestone.")
        return {"needs_nudge": True, "prompt": fallback_prompt,
                "reason": "progression prompt drafted via fallback template",
                "model": "template-heuristic", "runner": "python"}
    lease_hash = stable_override_fingerprint(pane_text or tail_text)
    if not _gen_lease_claim(lease_hash):
        return {"needs_nudge": False, "prompt": "",
                "reason": GEN_IN_FLIGHT_REASON,
                "model": target_model, "runner": "python",
                "single_flight_hold": True}
    if idle:
        sys_prompt = (
            "You are PiX OS progress oversight. An autonomous coding agent "
            "sits idle at its prompt with no task, and the operator has "
            "explicitly pressed the prompt hotkey twice to force a "
            "check-in. Draft the single best 1-2 sentence prompt for the "
            "visible state (a status check-in when on standby, a "
            "continuation when parked mid-task). "
            "Respond with ONLY the prompt text, no JSON, no preamble.")
    else:
        sys_prompt = (
            "You are PiX OS progress oversight. An autonomous coding agent "
            "is parked at a terminal Goal 100% marker and the operator has "
            "explicitly requested progression twice. Draft the single best "
            "1-2 sentence continuation prompt to move the work forward "
            "(next milestone, verification sweep, or status check-in). "
            "Respond with ONLY the prompt text, no JSON, no preamble.")
    try:
        res = (query_fn or query_single_turn_llm)(
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": (
                    f"{task_block}{history_block}"
                    f"Live Pane Tail:\n{tail_text}\n\n"
                    "Continuation prompt only.")},
            ],
            model=target_model,
            timeout=timeout_sec,
            **({} if query_fn is not None else
                {"caller": "steer:progression-draft",
                 "target": surface,
                 "notify_telemetry": False}),
        )
        content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
        prompt_text = str(content or "").strip()[:500]
        if not prompt_text:
            return {"needs_nudge": False, "prompt": "",
                    "reason": "progression draft came back empty",
                    "model": target_model, "runner": "python"}
        return {"needs_nudge": True, "prompt": prompt_text,
                "reason": ("operator-forced check-in past idle hold"
                           if idle else
                           "operator-cleared progression past terminal pane"),
                "model": target_model, "runner": "python"}
    except Exception as e:
        return {"needs_nudge": False, "prompt": "",
                "reason": f"progression draft failed: {type(e).__name__}",
                "model": target_model, "runner": "python"}
    finally:
        _gen_lease_release(lease_hash)


def _draft_forced_followup(tail_text: str, task_block: str,
                           history_block: str, model: Optional[str],
                           timeout_sec: float, query_fn,
                           pane_text: str = "",
                           surface: str = "") -> Dict[str, Any]:
    """Operator-forced follow-up draft for a busy agent.

    The double press already decided to send; this call only drafts
    WHAT to send: a short steer/follow-up that queues cleanly behind
    mid-flight work, never a fresh multi-step task. Fail-closed.
    Single-flight: one force draft per pane at a time, same lease as
    the progression path.
    """
    target_model = resolve_single_turn_model(model)
    if not _is_openrouter_active():
        try:
            from pixie import workflow_providers
            res = workflow_providers.call_llm_with_routes(
                prompt=f"{task_block}{history_block}Live Pane Tail:\n{tail_text}\n\nFollow-up prompt only.",
                system=(
                    "You are PiX OS progress oversight. Draft a concise 1-2 sentence "
                    "status check or single-line follow-up for the active agent."
                ),
                primary_route={"provider": "system_one"},
                backup_routes=[{"provider": "local_ollama"}, {"provider": "mock", "mock_response": "Please report status on current step."}],
                default_timeout=timeout_sec,
                caller="steer:forced-followup",
                target=surface,
                notify=False,
            )
            if res.get("ok") and res.get("text"):
                return {"needs_nudge": True, "prompt": res["text"].strip()[:500],
                        "reason": f"operator-forced follow-up via {res.get('provider', 'fallback')}",
                        "model": res.get("model", target_model), "runner": "python"}
        except Exception:
            pass
        return {"needs_nudge": True, "prompt": "Please report status on current step.",
                "reason": "operator-forced follow-up via fallback template",
                "model": "template-heuristic", "runner": "python"}
    lease_hash = stable_override_fingerprint(pane_text or tail_text)
    if not _gen_lease_claim(lease_hash):
        return {"needs_nudge": False, "prompt": "",
                "reason": GEN_IN_FLIGHT_REASON,
                "model": target_model, "runner": "python",
                "single_flight_hold": True}
    try:
        res = (query_fn or query_single_turn_llm)(
            messages=[
                {"role": "system", "content": (
                    "You are PiX OS progress oversight. An autonomous coding agent "
                    "is active and the operator has explicitly pressed the prompt "
                    "hotkey twice to force a follow-up into it. Draft the single best "
                    "1-2 sentence follow-up: a short steer, redirection, or "
                    "stop-and-report request that queues cleanly behind current work. "
                    "Ground your response strictly in the provided Live Pane Tail, Transcript History, or Assigned Task. "
                    "If the pane is fresh, idle, or at a new prompt with no active work or errors visible, "
                    "do NOT invent imaginary technical constraints or errors; simply draft a concise status check or readiness prompt. "
                    "Never a fresh multi-step task. "
                    "Respond with ONLY the prompt text, no JSON, no preamble.")},
                {"role": "user", "content": (
                    f"{task_block}{history_block}"
                    f"Live Pane Tail:\n{tail_text}\n\n"
                    "Follow-up prompt only.")},
            ],
            model=target_model,
            timeout=timeout_sec,
            **({} if query_fn is not None else
                {"caller": "steer:forced-followup",
                 "target": surface,
                 "notify_telemetry": False}),
        )
        content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
        prompt_text = str(content or "").strip()[:500]
        if not prompt_text:
            return {"needs_nudge": False, "prompt": "",
                    "reason": "forced draft came back empty",
                    "model": target_model, "runner": "python"}
        return {"needs_nudge": True, "prompt": prompt_text,
                "reason": "operator-forced follow-up into busy agent",
                "model": target_model, "runner": "python"}
    except Exception as e:
        return {"needs_nudge": False, "prompt": "",
                "reason": f"forced draft failed: {type(e).__name__}",
                "model": target_model, "runner": "python"}
    finally:
        _gen_lease_release(lease_hash)


def _turn_role_block(explicit_trigger: bool, force: bool,
                       terminal_state: Optional[str],
                       harness: str = "", surface: str = "") -> str:
    """Role/turn/forward framing prepended to the verdict user message.

    The verdict model kept misreading its turn: it described the pane
    ("agent idle at prompt, no work visible") and refused, instead of
    understanding that *it* is the mover — its JSON output is the
    procedural forward step. This block states role (oversight, not
    the worker), turn (you decide now), and forward (what counts as
    progress from this pane state) so a refused turn cannot wedge the
    Alt+A pipeline behind its own self-instructed hold.
    """
    state = (terminal_state or "idle").strip() or "idle"
    if explicit_trigger or force:
        turn = ("YOUR TURN: the operator explicitly commanded a prompt "
                "right now. Your JSON output IS the forward step — "
                "abstaining leaves the agent parked.")
    else:
        turn = ("YOUR TURN: you are the background mover. Your JSON output "
                "is the only forward step available — abstain only when the "
                "pane proves no work remains.")
    forward = ("FORWARD means: parked mid-task → continue directive; "
               "standby/waiting → status check-in; completed work shown → "
               "next milestone or stage-and-commit. Describing the pane "
               "is not forward; drafting the next prompt is.")
    role = ("YOUR ROLE: PiX OS progress oversight. You are NOT the terminal "
            f"agent (harness={harness or 'unknown'}, surface={surface or 'unknown'}). "
            "Never answer the task yourself, never emit shell commands "
            "as your verdict — output only the verdict JSON whose "
            '"prompt" field carries the 1-2 sentence directive the agent '
            "will receive.")
    return (f"{role}\nPANE STATE: {state}.\n{turn}\n{forward}\n")


def evaluate_idle_progress(
    pane_text: str,
    transcript_excerpt: str = "",
    task_hint: str = "",
    model: Optional[str] = None,
    timeout_sec: float = 8.0,
    query_fn=None,
    explicit_trigger: bool = False,
    force: bool = False,
    terminal_status: Optional[str] = None,
    harness: str = "",
    surface: str = "",
) -> Dict[str, Any]:
    """One-shot cheap verdict: does an idle (not-stuck) agent need a nudge?

    The agent sits at its prompt with no question pending and no errors.
    A single cheap OpenRouter call decides whether progress can be
    furthered and, if so, drafts the 1-2 sentence continuation prompt.
    Completed panes refuse statically without model spend; an explicit
    Alt+A arms a one-shot override, and a second press on the same pane
    clears the lock and forwards a drafted continuation to the pipeline.
    Running panes refuse unless force (Alt+A x2) drafts a forced
    follow-up instead. Fail-closed throughout.
    explicit_trigger (manual Alt+A press) tells the model the operator
    explicitly requested a prompt right now, so standby/waiting states
    get a check-in drafted instead of a refusal.
    terminal_status pins the fast-path status (WO-AUTO-015): when the
    caller already stillness-verified this exact text, the verdict
    honors the pin instead of re-classifying — one text, one status,
    no cross-stage drift ("busy" pipeline vs "still active" verdict
    on the same press). None classifies as before.
    """
    tail_text = model_context_tail(pane_text or "", n=30)
    if not tail_text:
        return {"needs_nudge": False, "prompt": "",
                "reason": "no pane text to judge", "runner": "python"}

    history_block = f"\nRecent Transcript History:\n{transcript_excerpt.strip()}\n" if (transcript_excerpt or "").strip() else ""
    task_block = f"\nAssigned Task: {task_hint.strip()}\n" if (task_hint or "").strip() else ""

    # Model-boundary fast path: terminal panes never reach the verdict
    # model — a paid verdict must never re-ask what the deterministic
    # cascade already decided. Running panes always hold; completed
    # panes hold once per explicit press and arm a one-shot override so
    # a second Alt+A on the same pane clears the lock and forwards a
    # drafted continuation to the pipeline. Automatic paths always hold.
    # A genuine credit/quota wall holds before any model spend: the
    # agent is halted, and the error text must never become draft
    # fodder (a paraphrase typed back into a dead pane). Force
    # (Alt+A x2) still drafts — the operator insisted twice, and the
    # chrome-stripped context below keeps the error sentence from
    # becoming a "switch models" hallucination.
    if not force and pane_hit_credit_wall(pane_text or ""):
        return {"needs_nudge": False, "prompt": "",
                "reason": "agent hit a credit/quota wall — resolve quota before nudging",
                "runner": "python"}
    if terminal_status is not None:
        terminal_state = terminal_status
    else:
        terminal_state = evaluate_worker_completion(
            {"pane_text": pane_text}).get("status")
    if terminal_state == "running":
        if force:
            return _draft_forced_followup(
                tail_text, task_block, history_block, model,
                timeout_sec, query_fn, pane_text=pane_text,
                surface=surface)
        return {"needs_nudge": False, "prompt": "",
                "reason": "worker still active", "runner": "python"}
    if terminal_state == "completed":
        if force:
            _progress_override_consume(stable_override_fingerprint(pane_text))
            return _draft_progression_prompt(
                tail_text, task_block, history_block, model,
                timeout_sec, query_fn, pane_text=pane_text,
                surface=surface)
        if not explicit_trigger:
            return {"needs_nudge": False, "prompt": "",
                    "reason": "task completed", "runner": "python"}
        pane_hash = stable_override_fingerprint(pane_text)
        second_pressed = _second_press_take(pane_hash)
        if not second_pressed:
            # Session-scoped fallback: the nudge records hash,
            # empty-hash, and bare session keys alongside its arm,
            # so a pane-text drift between presses (re-render,
            # spinner tick) still converts instead of re-arming
            # forever. Hash equality stays the fast path; this only
            # fires when this surface already holds a pending
            # second press.
            for _key in _session_fallback_keys(surface):
                if _second_press_take(_key):
                    second_pressed = True
                    break
        if _progress_override_ready(pane_hash) or second_pressed:
            _progress_override_consume(pane_hash)
            return _draft_progression_prompt(
                tail_text, task_block, history_block, model,
                timeout_sec, query_fn, pane_text=pane_text,
                surface=surface)
        _progress_override_arm(pane_hash)
        return {"needs_nudge": False, "prompt": "",
                "reason": "task completed (press again to progress)",
                "runner": "python"}

    target_model = resolve_single_turn_model(model)
    if not _is_openrouter_active():
        try:
            from pixie import workflow_providers
            res = workflow_providers.call_llm_with_routes(
                prompt=f"{task_block}{history_block}Live Pane Tail:\n{tail_text}\n\nProgression prompt only.",
                system="You are PiX OS progress oversight. Propose the next prompt or status check for the agent.",
                primary_route={"provider": "system_one"},
                backup_routes=[{"provider": "local_ollama"}, {"provider": "mock", "mock_response": "Proceed with next task milestone."}],
                default_timeout=timeout_sec,
                caller="steer:idle-verdict",
                target=surface,
                notify=False,
            )
            if res.get("ok") and res.get("text"):
                return {"needs_nudge": True, "prompt": res["text"].strip()[:500],
                        "reason": f"progression prompt drafted via {res.get('provider', 'fallback')}",
                        "model": res.get("model", target_model), "runner": "python"}
        except Exception:
            pass
        return {"needs_nudge": False, "prompt": "",
                "reason": "no OpenRouter key for progress verdict",
                "model": target_model, "runner": "python"}

    if explicit_trigger:
        guidance = (
            "EXPLICIT TRIGGER: The human operator explicitly pressed the prompt hotkey "
            "for this agent, commanding a prompt right now. The agent is idle and still at its prompt. "
            "Set needs_nudge=true and draft the single best 1-2 sentence actionable prompt. "
            "If test results, code changes, or findings are displayed or recently completed, direct "
            "the agent to proceed with the next task milestone, summarize findings, or stage and "
            "commit changes if ready. If parked mid-task, direct the agent to continue. "
            "If waiting or on standby, ask for status and next steps.")
    else:
        guidance = (
            "Say needs_nudge=false when the work looks complete, tests pass, "
            "the agent just reported finishing, or the pane shows active "
            "thinking/tool execution. Say true only when the agent looks "
            "parked mid-task with clear next work.")
    lease_hash = ""
    if explicit_trigger or force:
        # Operator-shaped verdicts only: a sibling Alt+A already
        # drafting for this pane wins, and this press holds without
        # spend — one override, one generative path. Automatic sweeps
        # keep today's behavior (they dedupe by cooldown upstream).
        lease_hash = stable_override_fingerprint(pane_text)
        if not _gen_lease_claim(lease_hash):
            return {"needs_nudge": False, "prompt": "",
                    "reason": GEN_IN_FLIGHT_REASON,
                    "model": target_model, "runner": "python",
                    "single_flight_hold": True}
    try:
        res = (query_fn or query_single_turn_llm)(
            messages=[
                {"role": "system", "content": (
                    "You are PiX OS progress oversight. An autonomous coding agent "
                    "sits idle at its prompt: no question pending, no errors, not "
                    "thinking. Decide whether a one-shot nudge would further its task. "
                    "Respond ONLY with a JSON object: "
                    '{"needs_nudge": <bool>, "prompt": "<1-2 sentence directive or empty>", '
                    '"reason": "<one line>"}. '
                    + guidance)},
                {"role": "user", "content": (
                    _turn_role_block(explicit_trigger, force,
                                     terminal_state,
                                     harness=harness, surface=surface)
                    + f"{task_block}{history_block}"
                    f"Live Pane Tail:\n{tail_text}\n\n"
                    "Verdict as JSON only.")},
            ],
            model=target_model,
            timeout=timeout_sec,
            **({} if query_fn is not None else
                {"caller": "steer:idle-verdict",
                 "target": surface,
                 "notify_telemetry": False}),
        )
        content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
        match = re.search(r"\{.*\}", content, re.DOTALL)
        parsed = json.loads(match.group(0)) if match else {}
        needs = bool(parsed.get("needs_nudge"))
        prompt_text = str(parsed.get("prompt") or "").strip()[:500]
        reason = str(parsed.get("reason") or "").strip()[:200]
        if needs and prompt_text and _prompt_echoes_shell_tail(
                prompt_text, tail_text):
            # Shell-spew guard: the pane holds shell transcripts (git
            # spew, error lines) and the model merely paraphrased them
            # back as instructions ("Mock answer for Git Status" →
            # "commit the config"). Observed output is never task
            # language — hold instead of injecting the echo.
            try:
                from pixos import shield_telemetry as _st
                _st.ShieldTelemetryDB().record_compact_event(
                    raw_bytes=len(prompt_text.encode()),
                    compacted_bytes=0, tool="steer:shell-echo-hold",
                    format="terminal")
            except Exception:
                pass
            return {"needs_nudge": False, "prompt": "",
                    "reason": "draft echoes shell transcript, not task language",
                    "model": target_model, "runner": "python"}
        # Resiliency Guard for Explicit Triggers:
        # When an operator explicitly presses Alt+A on an idle pane, honor progression
        # even if the LLM output sets needs_nudge=false due to negative constraint confusion
        # (e.g. confusing displayed test results/code changes with active processing, or
        # declaring the agent idle/standby at prompt without drafting a prompt).
        # An explicit trigger on an idle agent commands a prompt, so fail-forward with
        # either a continuation prompt (if work is completed) or a status check-in.
        if explicit_trigger:
            work_indicators = (
                "test", "pass", "result", "change", "diff", "verif", "finding",
                "report", "done", "complete", "finish", "displaying", "output",
                "code", "actively processing", "suggested plan", "plan",
            )
            checkin_indicators = (
                "check-in", "check in", "explicit trigger", "status check",
            )
            if not needs:
                has_work = (any(w in reason.lower() for w in work_indicators) or
                            any(w in tail_text.lower() for w in work_indicators))
                has_checkin = any(w in reason.lower() for w in checkin_indicators)
                if has_work or has_checkin:
                    needs = True
                    if not prompt_text:
                        if has_work:
                            prompt_text = (
                                "Verification and changes complete. Please proceed with the "
                                "next task milestone, summarize findings, or stage and commit "
                                "changes if ready."
                            )
                        else:
                            prompt_text = "Please report your current status, recent progress, and next planned step."
            elif needs and not prompt_text:
                prompt_text = "Please report your current status, recent progress, and next planned step."

        if needs and not prompt_text:
            return {"needs_nudge": False, "prompt": "",
                    "reason": "verdict asked for a nudge but drafted no prompt",
                    "model": target_model, "runner": "python"}
        return {"needs_nudge": needs,
                "prompt": prompt_text if needs else "",
                "reason": reason or ("nudge warranted" if needs else "no nudge warranted"),
                "model": target_model, "runner": "python"}
    except Exception as e:
        return {"needs_nudge": False, "prompt": "",
                "reason": f"verdict failed: {type(e).__name__}",
                "model": target_model, "runner": "python"}
    finally:
        if lease_hash:
            _gen_lease_release(lease_hash)


# ----------------------------------------------------------------------
# Choice steering: heuristic-first ordering + per-agent consultation log
# ----------------------------------------------------------------------
# Heuristics (recommended label, first option) decide choice prompts. The
# System One classifier is consulted ONLY when pattern matching fails on
# an interview-grade prompt, and may resolve the hold only at high
# confidence with a choice that matches the listed options. Every such
# consultation is logged per-agent with the full ordered choice list so
# pattern coverage and model-output matching can be calibrated over time.
INTERVIEW_CHOICE_CONFIDENCE = 0.85


def resolve_steering_log_dir() -> str:
    """Per-agent steering log directory (spend-style config dir)."""
    override = os.environ.get("PIXOS_STEERING_LOG_DIR")
    if override:
        return override
    if os.environ.get("HERMETIC_GUARD") == "1" or os.environ.get("PIXOS_TEST"):
        home = os.environ.get("HOME") or os.path.expanduser("~")
        return os.path.join(home, ".config", "pixos", "steering")
    home = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".config", "pixos", "steering")


def sanitize_session_for_log(session: Any) -> str:
    """Sanitize an agent session name for use as a log filename."""
    text = re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(session or "unknown")).strip("._")[:80]
    return text or "unknown"


def log_steering_consultation(record: Dict[str, Any]) -> Optional[str]:
    """Append a classifier-consultation record to the agent's steering log.

    Best-effort: never raises. Returns the log path written, or None.
    """
    try:
        log_dir = resolve_steering_log_dir()
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"{sanitize_session_for_log(record.get('session'))}.jsonl")
        entry = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        entry.update(record)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        return log_path
    except Exception:
        return None


def resolve_interview_choice_with_classifier(
    question: str,
    options: List[Dict[str, Any]],
    context: Dict[str, Any],
    model: Optional[str] = None,
    timeout_sec: float = 6.0,
    runner: str = "python",
    query_fn=None,
) -> Dict[str, Any]:
    """Tiebreak an interview-grade choice prompt via the System One classifier.

    Used only when heuristic pattern matching fails (no recommended label
    on an interview-grade prompt). Returns a select_option decision when
    the classifier names a listed option at high confidence, else the
    standard gated hold. The consultation is always logged per-agent.
    """
    session = context.get("session", "unknown")
    choice_list = [{"key": str(o.get("key", "")), "label": str(o.get("label", ""))} for o in options]
    criteria = {c["key"]: c["label"] for c in choice_list}
    state = {
        "context": {
            "question": question,
            "session": session,
            "cwd": context.get("cwd", ""),
            "git_branch": context.get("git_branch", ""),
        }
    }
    questions = {
        "optimal_choice": {
            "type": "choice",
            "instructions": {
                "question": "Select the optimal next action for the agent given the question and context.",
                "inspect": "`context.question`",
            },
            "criteria": criteria,
        }
    }

    verdict: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    used_fallback = False
    try:
        res = (query_fn or query_system_one)(state, questions, model=model, timeout=timeout_sec)
        ans = (res.get("answers") or {}).get("optimal_choice") or {}
        used_fallback = bool(res.get("_fallback"))
        verdict = {
            "choice": str(ans.get("choice", "")),
            "confidence": float(ans.get("confidence", 0.0)),
            "probabilities": ans.get("probabilities", {}),
        }
    except Exception as e:
        error = str(e)

    matched = next((o for o in options if str(o.get("key", "")) == (verdict or {}).get("choice")), None)
    confident = bool(verdict) and not error and not used_fallback and verdict["confidence"] >= INTERVIEW_CHOICE_CONFIDENCE

    if matched is not None and confident:
        decision = {"action": "select_option", "chosen_key": str(matched.get("key", ""))}
        result: Dict[str, Any] = {
            "action": "select_option",
            "token_to_send": f"{matched.get('key', '1')}\n",
            "chosen_key": str(matched.get("key", "1")),
            "chosen_label": matched.get("label", str(matched.get("key", "1"))),
            "confidence": verdict["confidence"],
            "reasoning": (
                f"System One classifier ({model}) chose option {matched.get('key')}: "
                f"{matched.get('label')} at {verdict['confidence']:.0%} confidence"
            ),
            "provider": "system_one",
            "model": model or "",
            "diagnostics": {"probabilities": verdict["probabilities"]},
            "runner": runner,
        }
    else:
        if error:
            reason = f"classifier consultation failed ({error}); holding for operator"
        elif used_fallback:
            reason = "no live classifier available (local fallback cannot resolve interview holds)"
        elif matched is None:
            reason = f"classifier choice {((verdict or {}).get('choice'))!r} matches no listed option; holding for operator"
        else:
            reason = (
                f"classifier confidence ({(verdict or {}).get('confidence', 0.0):.0%}) below "
                f"{INTERVIEW_CHOICE_CONFIDENCE:.0%} interview bar; holding for operator"
            )
        decision = {"action": "hold", "chosen_key": ""}
        result = {
            "action": "hold",
            "token_to_send": "",
            "chosen_label": "Gated Hold (Interview Choice Required)",
            "chosen_key": "",
            "cli_command": 'pixos gate eval "Interview decision required"',
            "confidence": 0.88,
            "reasoning": f"Autonomic nervous gating: {reason}.",
            "provider": "local_reflex",
            "model": "gated_reflex",
            "runner": runner,
        }
    decision["reason"] = result["reasoning"]

    classifier_entry: Any = None
    if error:
        classifier_entry = {"error": error}
    elif verdict is not None:
        classifier_entry = {
            "choice": verdict["choice"],
            "confidence": verdict["confidence"],
            "probabilities": verdict["probabilities"],
            "matched_option": matched is not None,
            "fallback": used_fallback,
            "model": model or "",
        }
    log_steering_consultation({
        "runner": runner,
        "session": session,
        "question": question,
        "choices": choice_list,
        "pattern": {"recommended_found": False, "interview": True},
        "classifier": classifier_entry,
        "decision": decision,
    })
    return result


def steer_agent_with_nervous_system(
    context: Dict[str, Any],
    model: Optional[str] = None,
    timeout_sec: float = 6.0,
    prefer_typescript: bool = True
) -> Dict[str, Any]:
    """
    Intelligent steering of agent holdups, interview questions, and interactive prompts.
    Uses System One fast classifier models and deterministic reflexes in conjunction
    with TypeScript (Node 22 strip-types harness) or native Python fallback.
    """
    model = resolve_system_one_model(model)

    # 0. Try persistent TypeScript daemon socket (sub-5ms)
    if prefer_typescript:
        has_prompt = bool(context.get("prompt") and context.get("prompt", {}).get("question"))
        method = "steer" if has_prompt else "steer_readback"
        daemon_res = query_steering_daemon(method, context, timeout_sec=1.5)
        if daemon_res is not None and isinstance(daemon_res, dict) and daemon_res.get("action"):
            return daemon_res

    # 1. Try TypeScript runner if requested and Node is present
    if prefer_typescript and shutil.which("node"):
        ts_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "steering.ts")
        if os.path.exists(ts_script):
            try:
                proc = subprocess.run(
                    ["node", "--experimental-strip-types", ts_script, "--stdin", "--json", "--model", model],
                    input=json.dumps(context),
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    parsed["runner"] = "typescript"
                    return parsed
            except Exception:
                pass

    # 2. Native Python Nervous Reflex Evaluator (Fallback / Local)
    prompt = context.get("prompt", {})
    ptype = prompt.get("prompt_type", "unknown")
    options = prompt.get("options", [])
    question = prompt.get("question", "")
    pane_text = context.get("pane_text", "")
    combined_text = f"{question} {context.get('pane_title', '')} {prompt.get('raw_text', '')}".lower()

    # Safety circuit breaker
    destructive_patterns = [r"\brm\s+-(?:rf|fr)\b", r"\bgit\s+reset\s+--hard\b", r"\bdrop\s+table\b", r"\bmkfs\b", r"\bdd\s+if="]
    if any(re.search(pat, combined_text) for pat in destructive_patterns) or any(re.search(pat, pane_text.lower()) for pat in destructive_patterns):
        return {
            "action": "hold",
            "token_to_send": "n\n",
            "chosen_label": "Safety Hold (Destructive Action Detected)",
            "chosen_key": "n",
            "cli_command": 'pixos gate eval "Destructive command detected in agent pane"',
            "confidence": 0.99,
            "reasoning": "Autonomic nervous circuit breaker tripped: detected destructive command pattern.",
            "provider": "local_reflex",
            "model": "regex_circuit_breaker",
            "runner": "python",
            "diagnostics": {"risk_level": "critical", "matched_pattern": True}
        }

    # Choice prompt steering (heuristic-first: patterns decide; the
    # classifier is consulted only when pattern matching fails on an
    # interview-grade prompt).
    if ptype == "choice" and options:
        recommended_opt = None
        for opt in options:
            lbl = opt.get("label", "").lower()
            if "(recommended)" in lbl or "recommended" in lbl or "proceed" in lbl:
                recommended_opt = opt
                break
        if recommended_opt:
            chosen = recommended_opt
            return {
                "action": "select_option",
                "token_to_send": f"{chosen.get('key', '1')}\n",
                "chosen_key": str(chosen.get("key", "1")),
                "chosen_label": chosen.get("label", str(chosen.get("key", "1"))),
                "confidence": 0.92,
                "reasoning": f"Nervous reflex selected recommended option: {chosen.get('label')}",
                "provider": "local_reflex",
                "model": model,
                "runner": "python"
            }
        is_interview = any(k in combined_text for k in ("interview", "grill", "choose", "select", "which")) or "?" in question
        if not is_interview:
            chosen = options[0]
            return {
                "action": "select_option",
                "token_to_send": f"{chosen.get('key', '1')}\n",
                "chosen_key": str(chosen.get("key", "1")),
                "chosen_label": chosen.get("label", str(chosen.get("key", "1"))),
                "confidence": 0.75,
                "reasoning": f"Nervous reflex selected first option: {chosen.get('label')}",
                "provider": "local_reflex",
                "model": model,
                "runner": "python"
            }
        return resolve_interview_choice_with_classifier(
            question, options, context, model=model, timeout_sec=timeout_sec, runner="python"
        )

    # Confirmation prompt steering
    if ptype == "confirm":
        is_interview_or_question = any(k in combined_text for k in ("interview", "grill", "proceed", "delete", "remove", "migrate")) or "?" in question
        if is_interview_or_question:
            return {
                "action": "hold",
                "token_to_send": "",
                "chosen_label": "Gated Hold (Confirmation Decision Required)",
                "chosen_key": "",
                "cli_command": 'pixos gate eval "Confirmation required for agent turn"',
                "confidence": 0.88,
                "reasoning": "Autonomic nervous gating: confirmation prompt requires operator review or intelligent decision.",
                "provider": "local_reflex",
                "model": "gated_reflex",
                "runner": "python",
            }
        return {
            "action": "advance",
            "token_to_send": "y\n",
            "chosen_label": "Yes (Confirmed)",
            "chosen_key": "y",
            "confidence": 0.95,
            "reasoning": "Safe confirmation reflex evaluated.",
            "provider": "local_reflex",
            "model": model,
            "runner": "python"
        }

    # Text prompt steering
    if ptype == "text":
        q_lower = question.lower()
        if "grill-me" in q_lower or "/grill-me" in q_lower or "interview" in q_lower:
            return {
                "action": "inject_command",
                "token_to_send": "/grill-me\n",
                "chosen_label": "Inject /grill-me",
                "cli_command": "agent auto grill-me",
                "confidence": 0.96,
                "reasoning": "Nervous system detected interactive interview prompt; steered to /grill-me.",
                "provider": "local_reflex",
                "model": model,
                "runner": "python"
            }
        return {
            "action": "advance",
            "token_to_send": "\n",
            "chosen_label": "<Enter> (Advance text prompt)",
            "confidence": 0.85,
            "reasoning": "Advanced text prompt with newline.",
            "provider": "local_reflex",
            "model": model,
            "runner": "python"
        }

    return {
        "action": "advance",
        "token_to_send": "\n",
        "chosen_label": "<Enter>",
        "confidence": 0.70,
        "reasoning": "Fallback standard pulse.",
        "provider": "local_reflex",
        "model": model,
        "runner": "python"
    }
