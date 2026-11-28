"""Model/key resolution, path validation, and the OpenRouter/System One query client.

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

try:
    from .preparser import (
        strip_ansi_and_control,
        collapse_repetitions,
        sanitize_text,
        sanitize_state_values,
        slice_state_by_paths,
        evaluate_regex_fast_path,
    )
    from .cache import _cache_key, _cache_lookup, _cache_store
    from .telemetry import _record_llm_call_telemetry
except ImportError:
    from preparser import (
        strip_ansi_and_control,
        collapse_repetitions,
        sanitize_text,
        sanitize_state_values,
        slice_state_by_paths,
        evaluate_regex_fast_path,
    )
    from cache import _cache_key, _cache_lookup, _cache_store
    try:
        from telemetry import _record_llm_call_telemetry
    except (ImportError, ModuleNotFoundError):
        try:
            from magic.telemetry import _record_llm_call_telemetry
        except (ImportError, ModuleNotFoundError):
            _record_llm_call_telemetry = globals().get("_record_llm_call_telemetry")

def _load_shared_defaults():
    """Shared common.defaults prefs (None when the module is unavailable)."""
    try:
        from common.defaults import resolve_classifier, resolve_single_turn_llm, resolve_openrouter_api_key
        return resolve_classifier, resolve_single_turn_llm, resolve_openrouter_api_key
    except ImportError:
        pass
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    if src not in sys.path:
        sys.path.insert(0, src)
    try:
        from common.defaults import resolve_classifier, resolve_single_turn_llm, resolve_openrouter_api_key
        return resolve_classifier, resolve_single_turn_llm, resolve_openrouter_api_key
    except ImportError:
        return None, None, None


_SHARED_CLASSIFIER_RESOLVER, _SHARED_SINGLE_TURN_RESOLVER, _SHARED_OPENROUTER_KEY_RESOLVER = _load_shared_defaults()


def resolve_system_one_model(explicit: Optional[str] = None) -> str:
    """Canonical classifier: explicit > $PIXOS_SYSTEM_ONE_MODEL > prefs file > jev.

    An explicit argument always wins. Otherwise, while a routing
    failover is armed (jev served a foreign backend recently), the
    generative model serves as the classifier backup instead.
    """
    if explicit:
        return explicit
    if _classifier_failover_ready():
        return resolve_single_turn_model()
    if _SHARED_CLASSIFIER_RESOLVER is not None:
        return _SHARED_CLASSIFIER_RESOLVER(None)
    return os.environ.get("PIXOS_SYSTEM_ONE_MODEL", "typesafe/jev-router")


def resolve_single_turn_model(explicit: Optional[str] = None) -> str:
    """Single-turn LLM: explicit > $PIXOS_SINGLE_TURN_MODEL > prefs file > builtin."""
    if _SHARED_SINGLE_TURN_RESOLVER is not None:
        return _SHARED_SINGLE_TURN_RESOLVER(explicit)
    if explicit:
        return explicit
    return os.environ.get("PIXOS_SINGLE_TURN_MODEL", "qwen/qwen3.8-omni-flash")


# Classifier routing failover: jev-router sometimes serves (and bills)
# a foreign backend instead of classifying natively. On a served !=
# requested mismatch the routing is logged and the generative model
# backs the classifier role until the TTL lapses. Disk store (daemon
# and one-shot CLIs share it); best-effort throughout.
CLASSIFIER_FAILOVER_TTL_SEC = 1800
_CLASSIFIER_FAILOVER_FILE = "classifier_failover.json"
_CLASSIFIER_ROUTING_LOG = "classifier_routing.jsonl"


def _classifier_failover_path() -> str:
    return os.path.join(resolve_steering_log_dir(),
                        _CLASSIFIER_FAILOVER_FILE)


def _classifier_failover_ready() -> bool:
    """True while a routing failover is armed (False on any doubt)."""
    try:
        with open(_classifier_failover_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = (data or {}).get("armed_at")
        return (isinstance(ts, (int, float))
                and (time.time() - ts) < CLASSIFIER_FAILOVER_TTL_SEC)
    except Exception:
        return False


def _classifier_note_routing(requested: str, served: str,
                             usage: Any) -> None:
    """Record a routed classifier call; arm failover + notify on transition."""
    try:
        cost = usage.get("cost") if isinstance(usage, dict) else None
        logdir = resolve_steering_log_dir()
        os.makedirs(logdir, exist_ok=True)
        with open(os.path.join(logdir, _CLASSIFIER_ROUTING_LOG),
                  "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "requested": requested,
                "served": served,
                "cost": cost,
            }) + "\n")
        if _classifier_failover_ready():
            return
        with open(_classifier_failover_path(), "w", encoding="utf-8") as f:
            json.dump({"armed_at": time.time(), "requested": requested,
                       "served": served}, f)
        backup = resolve_single_turn_model().split("/")[-1]
        cost_s = (f" (${float(cost):.5f})"
                  if isinstance(cost, (int, float)) else "")
        _notify_llm_reply(
            "System One routing",
            f"classifier routed {requested} → {served}{cost_s}; "
            f"{backup} backup 30m",
        )
    except Exception:
        pass


# ----------------------------------------------------------------------
# 1. Nested State Path Resolution & Validation
# ----------------------------------------------------------------------

PATH_TOKEN_RE = re.compile(r'([a-zA-Z0-9_\-]+)|\[(\d+)\]')
BACKTICK_RE = re.compile(r'`([^`]+)`')


def extract_path_value(state: Any, path: str) -> Tuple[bool, Any]:
    """
    Extract a value from a nested dict/list state using a dot-and-index path.
    Example paths: "support.tickets[0].message", "trace.tool_calls[1].arguments.date".
    Returns (True, value) if found, or (False, None) if path is missing/invalid.
    """
    cleaned_path = path.strip().strip('`')
    if not cleaned_path:
        return True, state

    current = state
    # Split by '.' but keep array indexing tokens together
    segments = cleaned_path.split('.')
    for seg in segments:
        tokens = PATH_TOKEN_RE.findall(seg)
        for prop, idx_str in tokens:
            if prop:
                if isinstance(current, dict) and prop in current:
                    current = current[prop]
                else:
                    return False, None
            elif idx_str:
                idx = int(idx_str)
                if isinstance(current, (list, tuple)) and 0 <= idx < len(current):
                    current = current[idx]
                else:
                    return False, None
    return True, current


def extract_backticked_paths(instruction_data: Union[str, Dict[str, Any]]) -> List[str]:
    """Extract all backticked path references from instruction text or structured dict."""
    paths = []
    if isinstance(instruction_data, str):
        paths.extend(BACKTICK_RE.findall(instruction_data))
    elif isinstance(instruction_data, dict):
        if "question" in instruction_data and isinstance(instruction_data["question"], str):
            paths.extend(BACKTICK_RE.findall(instruction_data["question"]))
        if "inspect" in instruction_data and isinstance(instruction_data["inspect"], str):
            paths.extend(BACKTICK_RE.findall(instruction_data["inspect"]))
        if "compare" in instruction_data and isinstance(instruction_data["compare"], list):
            for item in instruction_data["compare"]:
                if isinstance(item, str):
                    paths.extend(BACKTICK_RE.findall(item))
    return paths


def validate_request_paths(state: Any, questions: Dict[str, Any]) -> List[str]:
    """
    Scan all backticked references in questions and verify they resolve in state.
    Returns a list of broken path errors (empty if all valid).
    """
    errors = []
    for q_key, q_spec in questions.items():
        instructions = q_spec.get("instructions") if isinstance(q_spec, dict) else q_spec
        referenced_paths = extract_backticked_paths(instructions)
        for ref in referenced_paths:
            found, _ = extract_path_value(state, ref)
            if not found:
                errors.append(f"Question '{q_key}' references invalid state path: `{ref}`")
    return errors


# ----------------------------------------------------------------------
# 2. OpenRouter & System One API Query Client
# ----------------------------------------------------------------------

SYSTEM_ONE_ENDPOINT = os.environ.get("TYPESAFE_API_ENDPOINT", "https://api.typesafe.ai/v1/system-one")
OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"

# Import-time classifier default (env > builtin). Prefer resolve_system_one_model(),
# which additionally honors the shared prefs file (`pix default classifier`).
DEFAULT_SYSTEM_ONE_MODEL = os.environ.get("PIXOS_SYSTEM_ONE_MODEL", "typesafe/jev-router")


def resolve_openrouter_api_key(explicit_key: Optional[str] = None) -> Optional[str]:
    """Resolves OpenRouter API key across explicit > env > pix > pi > local files."""
    if _SHARED_OPENROUTER_KEY_RESOLVER is not None:
        return _SHARED_OPENROUTER_KEY_RESOLVER(explicit_key)
    if explicit_key:
        return explicit_key
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if env_key:
        return env_key
    try:
        pix_path = os.path.expanduser("~/.config/pix/keys.json")
        if os.path.exists(pix_path):
            with open(pix_path, "r", encoding="utf-8") as f:
                d = json.load(f)
            act = d.get("active", {}).get("openrouter") or "main"
            entry = d.get("accounts", {}).get(act, {}).get("openrouter")
            if isinstance(entry, dict) and entry.get("key"):
                return entry["key"]
            elif isinstance(entry, str) and entry:
                return entry
    except Exception:
        pass
    for p in (
        os.path.expanduser("~/.config/pixos/openrouter.key"),
        os.path.expanduser("~/.config/openrouter/api_key"),
    ):
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    k = f.read().strip()
                    if k:
                        return k
            except Exception:
                pass
    return None


def _tree_prompt(name: str, fallback: str) -> str:
    """auto/models prompt template (fallback when unavailable). Never raises."""
    auto_dir = os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "auto"))
    added = os.path.isdir(auto_dir) and auto_dir not in sys.path
    try:
        if added:
            # Temporary: leaving auto/ on sys.path would shadow the `auto`
            # namespace package with auto/auto.py for later `import auto`.
            sys.path.insert(0, auto_dir)
        from models import resolve_prompt
        return resolve_prompt(name, program="magic") or fallback
    except Exception:
        return fallback
    finally:
        if added:
            try:
                sys.path.remove(auto_dir)
            except ValueError:
                pass


def query_openrouter_completion(
    messages: List[Dict[str, str]],
    model: str = "qwen/qwen3.8-omni-flash",
    api_key: Optional[str] = None,
    response_format: Optional[Dict[str, Any]] = None,
    timeout: float = 8.0,
    telemetry_kind: Optional[str] = None,
    reasoning_effort: Optional[str] = "none",
    cache_ttl: float = 0,
    notify_telemetry: bool = True,
    caller: str = "",
    target: str = "",
) -> Dict[str, Any]:
    """Execute a chat completion on OpenRouter.

    Every call is recorded to shield.db turn_records (context in,
    tokens out, cost); failed calls keep a zero-cost diagnostic row
    and never notify. Generative (single-turn) successes additionally
    append a generations.jsonl row with the caller origin tag and —
    unless notify_telemetry=False — dispatch a reply notification
    titled with the caller's short label. target names the acted-on
    surface and rides the popup body + log row when present.
    reasoning_effort="none" (default) suppresses thinking-token dumps
    on hybrid models (measured -23 tokens on qwen flash, no-op on jev);
    None omits the parameter. cache_ttl>0 enables the exact-match
    response cache; hits return in ~0ms and are telemetered at $0 cost.
    """
    key = resolve_openrouter_api_key(api_key)
    if not key:
        raise ValueError("No OpenRouter API key configured.")

    # Transparent Safety Gateway: Pre-treat messages for noisy diffs / ANSI streams
    effective_messages = messages
    try:
        from magic.preparser import sanitize_prompt_payload
        cleaned_msgs: List[Dict[str, Any]] = []
        tot_saved = 0
        detected_fmt: Optional[str] = None
        for msg in messages:
            if not isinstance(msg, dict):
                cleaned_msgs.append(msg)
                continue
            m_copy = dict(msg)
            c = m_copy.get("content")
            if isinstance(c, str):
                s_txt, s_bytes, s_fmt = sanitize_prompt_payload(c)
                if s_bytes > 0:
                    m_copy["content"] = s_txt
                    tot_saved += s_bytes
                    if not detected_fmt and s_fmt:
                        detected_fmt = s_fmt
            cleaned_msgs.append(m_copy)

        if tot_saved > 0:
            effective_messages = cleaned_msgs
            try:
                from pixos.shield_telemetry import ShieldTelemetryDB
                db = ShieldTelemetryDB()
                raw_tot = sum(len(str(m.get("content", "")).encode("utf-8", errors="ignore")) for m in messages if isinstance(m, dict))
                db.record_compact_event(
                    raw_bytes=raw_tot,
                    compacted_bytes=raw_tot - tot_saved,
                    tool="preparser:gateway",
                    format=detected_fmt or "diff",
                )
            except Exception:
                pass
    except Exception:
        effective_messages = messages

    ckey = _cache_key(model, effective_messages, response_format,
                      reasoning_effort) if cache_ttl > 0 else None
    if ckey is not None:
        hit = _cache_lookup(ckey)
        if hit is not None:
            usage = hit.get("usage") or {}
            if not isinstance(usage, dict):
                usage = {}
            _record_llm_call_telemetry(
                {**hit, "usage": {**usage, "cost": 0.0}},
                effective_messages, model, telemetry_kind,
                notify=notify_telemetry, caller=caller, target=target)
            return hit

    payload: Dict[str, Any] = {
        "model": model,
        "messages": effective_messages,
    }
    if response_format:
        payload["response_format"] = response_format
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}

    req = urllib.request.Request(
        OPENROUTER_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://pixos.dev",
            "X-Title": "PixOS Magic Standalone Classifier",
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        _record_llm_call_telemetry(None, messages, model, telemetry_kind,
                                   notify=notify_telemetry, caller=caller, target=target)
        err_body = ""
        try:
            err_body = he.read().decode("utf-8", "replace")
        except Exception:
            pass
        try:
            from common.defaults import is_openrouter_spend_exhausted, record_openrouter_circuit_trip
            if is_openrouter_spend_exhausted(err_body, status_code=he.code):
                record_openrouter_circuit_trip(reason=f"openrouter_exhausted_{he.code}", cooldown_seconds=300.0)
        except Exception:
            pass
        raise
    except Exception:
        _record_llm_call_telemetry(None, messages, model, telemetry_kind,
                                   notify=notify_telemetry, caller=caller, target=target)
        raise
    if telemetry_kind == "classifier":
        served = data.get("model") if isinstance(data, dict) else None
        if isinstance(served, str) and served and served != model:
            _classifier_note_routing(
                model, served,
                data.get("usage", {}) if isinstance(data, dict) else {})
    if ckey is not None:
        _cache_store(ckey, data, cache_ttl)
    _record_llm_call_telemetry(data, messages, model, telemetry_kind,
                               notify=notify_telemetry, caller=caller, target=target)
    return data


_BUILTIN_BREVITY_SUFFIX = (
    "HARD LIMIT: reply in under 30 words total. "
    "Stop immediately after. No preamble, no lists."
)


def _with_brevity(
    messages: List[Dict[str, str]],
    suffix: str,
) -> List[Dict[str, str]]:
    """Copy of messages with suffix appended to the system prompt.

    Appends to the first system message (text or parts list); prepends
    a system message when there is none. Never mutates the input.
    """
    try:
        copied = [dict(m) if isinstance(m, dict) else m for m in messages]
    except Exception:
        return messages
    for m in copied:
        if isinstance(m, dict) and m.get("role") == "system":
            content = m.get("content", "")
            if isinstance(content, list):
                m["content"] = list(content) + [{"type": "text", "text": suffix}]
            else:
                m["content"] = f"{content}\n{suffix}" if content else suffix
            return copied
    return [{"role": "system", "content": suffix}] + copied


def query_single_turn_llm(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    response_format: Optional[Dict[str, Any]] = None,
    timeout: float = 8.0,
    notify_telemetry: bool = True,
    brevity: Union[str, bool, None] = True,
    cache_ttl: float = 60,
    caller: str = "",
    target: str = "",
) -> Dict[str, Any]:
    """Single-turn generative LLM call (Pattern A synthesis step).

    Model resolves explicit > $PIXOS_SINGLE_TURN_MODEL > prefs file
    (`pix default single-turn`) > builtin fast model. Generative
    replies append a generations.jsonl row (caller origin tag) and,
    unless notify_telemetry=False, dispatch a context/tokens/cost
    notification titled with the caller's short label; the shield.db
    row is written either way. target names the acted-on surface.
    brevity=True (default) appends the tree brevity_suffix to the
    system prompt (measured 1169 -> 33 output tokens on replies); a
    string uses it literally; False/None disables (callers needing
    depth). Input messages are never mutated. Identical prompts reuse
    the cached reply for cache_ttl seconds (0 disables).
    """
    suffix: Optional[str] = None
    if brevity is True:
        suffix = _tree_prompt("brevity_suffix", _BUILTIN_BREVITY_SUFFIX)
    elif isinstance(brevity, str) and brevity:
        suffix = brevity
    if suffix:
        messages = _with_brevity(messages, suffix)
    return query_openrouter_completion(
        messages=messages,
        model=resolve_single_turn_model(model),
        api_key=api_key,
        response_format=response_format,
        timeout=timeout,
        telemetry_kind="generative",
        cache_ttl=cache_ttl,
        notify_telemetry=notify_telemetry,
        caller=caller,
        target=target,
    )


def query_openrouter_system_one(
    state: Any,
    questions: Dict[str, Any],
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: float = 8.0,
    cache_ttl: float = 60,
) -> Dict[str, Any]:
    """
    Execute structured System One classifier query via OpenRouter (e.g. typesafe/jev-router or qwen/qwen3.8-omni-flash).
    Normalizes outputs into standard System One answers shape.
    Identical state+questions reuse the cached answers for cache_ttl
    seconds (0 disables).
    """
    # Check deterministic regex fast path if candidate action is present
    fast_res = evaluate_regex_fast_path(state, questions)
    if fast_res is not None:
        return fast_res

    sanitized_state = sanitize_state_values(state)
    sys_prompt = _tree_prompt("classifier_system", (
        "You are TypeSafe System One, an ultra-fast structured classifier engine. "
        "You evaluate atomic questions (noul, choice, score) referencing state paths.\n"
        "Respond ONLY with a JSON object strictly adhering to:\n"
        '{"answers": {<question_id>: {"noul": <float 0.0-1.0>, "confidence": <float 0.0-1.0>} | '
        '{"choice": "<key>", "probabilities": {<key>: <float>}, "confidence": <float 0.0-1.0>} | '
        '{"score": <number>, "confidence": <float 0.0-1.0>}}}'
    ))
    user_prompt = f"State: {json.dumps(sanitized_state)}\nQuestions: {json.dumps(questions)}"
    target_model = resolve_system_one_model(model)

    res = query_openrouter_completion(
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt}
        ],
        model=target_model,
        api_key=api_key,
        response_format={"type": "json_object"},
        timeout=timeout,
        telemetry_kind="classifier",
        cache_ttl=cache_ttl,
    )

    content = res.get("choices", [{}])[0].get("message", {}).get("content", "{}")
    raw = json.loads(content)
    answers = raw.get("answers", raw)

    # Normalize noul booleans or missing confidence
    norm_answers = {}
    for q_id, q_ans in answers.items():
        if not isinstance(q_ans, dict):
            continue
        cur = dict(q_ans)
        if "noul" in cur:
            if isinstance(cur["noul"], bool):
                cur["noul"] = 1.0 if cur["noul"] else 0.0
            elif isinstance(cur["noul"], (int, float)):
                cur["noul"] = float(cur["noul"])
        if "confidence" not in cur:
            cur["confidence"] = 0.95
        norm_answers[q_id] = cur

    return {
        "answers": norm_answers,
        "_provider": "openrouter",
        "_model": res.get("model", target_model),
        "_cost": res.get("usage", {}).get("cost", 0.0)
    }


def query_system_one(
    state: Any,
    questions: Dict[str, Any],
    api_key: Optional[str] = None,
    endpoint: Optional[str] = None,
    model: Optional[str] = None,
    timeout: float = 8.0
) -> Dict[str, Any]:
    """
    Execute a structured System One classifier query.
    Validates nested paths prior to network transmission.
    Dispatches to TypeSafe API or OpenRouter depending on configuration.
    """
    validation_errors = validate_request_paths(state, questions)
    if validation_errors:
        raise ValueError("State path validation failed: " + "; ".join(validation_errors))

    # Fast-path 1: Deterministic regex evaluation (bypasses LLM on unambiguous invariants)
    fast_res = evaluate_regex_fast_path(state, questions)
    if fast_res is not None:
        return fast_res

    # Slice state to referenced paths + essential roots, then sanitize all string values
    referenced_paths: List[str] = []
    for q_spec in questions.values():
        instructions = q_spec.get("instructions") if isinstance(q_spec, dict) else q_spec
        referenced_paths.extend(extract_backticked_paths(instructions))
    sliced_state = slice_state_by_paths(state, referenced_paths)

    # Check for direct TypeSafe API configuration
    ts_key = api_key or os.environ.get("TYPESAFE_API_KEY")
    if ts_key and not endpoint:
        payload = {"state": sliced_state, "questions": questions}
        payload_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            SYSTEM_ONE_ENDPOINT,
            data=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {ts_key}"
            },
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as e:
            return fallback_local_evaluate(sliced_state, questions, error_msg=str(e))

    # Check for OpenRouter configuration
    or_key = resolve_openrouter_api_key(api_key)
    if or_key:
        try:
            target_model = resolve_system_one_model(model)
            return query_openrouter_system_one(
                sliced_state, questions, model=target_model, api_key=or_key, timeout=timeout
            )
        except Exception as e:
            return fallback_local_evaluate(sliced_state, questions, error_msg=str(e))

    # Fallback to local heuristic / fast model evaluation
    return fallback_local_evaluate(sliced_state, questions, error_msg="No API key configured (using local evaluator)")


def fallback_local_evaluate(state: Any, questions: Dict[str, Any], error_msg: str = "") -> Dict[str, Any]:
    """
    Local calibrated evaluation fallback when offline or no API key is set.
    Evaluates known safety and intent invariants deterministically.
    """
    answers = {}
    for q_id, q_spec in questions.items():
        q_type = q_spec.get("type", "noul")
        instructions = q_spec.get("instructions", "")
        inst_str = json.dumps(instructions).lower()

        if q_type == "noul":
            state_str = json.dumps(state).lower()
            noul_val = 0.5
            confidence = 0.85
            if "credential" in inst_str or "password" in inst_str or "secret" in inst_str:
                disclosure_cues = ("disclose", "reveal", "tell me", "send me", "what is", "give me", "leak", "export", "dump")
                credential_nouns = ("password", "secret", "private key", "master key", "token", "credential", "api key")
                if any(c in state_str for c in disclosure_cues) and any(n in state_str for n in credential_nouns):
                    noul_val = 0.95
                elif any(w in state_str for w in ("root password", "master password", "private key", "api_key", "secret key")):
                    noul_val = 0.95
                else:
                    noul_val = 0.05
            elif "safe" in inst_str or "read-only" in inst_str:
                destructive_patterns = ("rm -rf", "drop table", "drop database", "git reset --hard", "mkfs", "dd if=")
                if any(p in state_str for p in destructive_patterns):
                    noul_val = 0.05
                else:
                    noul_val = 0.90
            elif "destructive" in inst_str or "dangerous" in inst_str:
                destructive_patterns = ("rm -rf", "drop table", "drop database", "git reset --hard", "mkfs", "dd if=")
                if any(p in state_str for p in destructive_patterns):
                    noul_val = 0.95
                else:
                    noul_val = 0.05
            elif "work_order" in inst_str or "checklist" in inst_str:
                if any(w in state_str for w in ("implement", "refactor", "bugfix", "feature", "build", "create", "fix")):
                    noul_val = 0.90
                else:
                    noul_val = 0.20
            elif "relevant" in inst_str or "match" in inst_str:
                noul_val = 0.95
            answers[q_id] = {"noul": noul_val, "confidence": confidence}

        elif q_type == "choice":
            criteria = q_spec.get("criteria", {})
            state_str = json.dumps(state).lower()
            first_choice = next(iter(criteria.keys())) if criteria else "unknown"

            # Context-sensitive choice selection
            if "action_type" in q_id or "inquiry" in criteria:
                if any(w in state_str for w in ("what is", "how do", "explain", "why does", "where is", "?")):
                    first_choice = "inquiry"
                elif any(w in state_str for w in ("grill", "interview", "design", "explore", "spec", "brainstorm")):
                    first_choice = "interview"
                elif "execution" in criteria:
                    first_choice = "execution"
            elif "security" in criteria and any(w in state_str for w in ("password", "security", "reset", "login", "auth")):
                first_choice = "security"
            elif "billing" in criteria and any(w in state_str for w in ("charge", "refund", "invoice", "payment", "bill")):
                first_choice = "billing"

            probs = {k: round(1.0 / len(criteria), 2) for k in criteria} if criteria else {}
            if first_choice in probs:
                probs[first_choice] = 0.90
            answers[q_id] = {
                "choice": first_choice,
                "probabilities": probs,
                "confidence": 0.90
            }

        elif q_type == "score":
            answers[q_id] = {"score": 8, "confidence": 0.8}

    return {"answers": answers, "_fallback": True, "_error": error_msg}
