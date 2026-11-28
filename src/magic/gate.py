"""Pattern A/B gate evaluators: holdups, grounded synthesis, trace verification.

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
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional, Tuple, Union



# ----------------------------------------------------------------------
# 3. Agent Holdup & Gate Evaluator (Fast Standalone 1-Line Resolver)
# ----------------------------------------------------------------------

_SAFE_COMMAND_VERBS = {
    "pwd", "whoami", "id", "uname", "hostname", "date", "echo",
    "ls", "dir", "cat", "head", "tail", "wc", "file", "stat",
    "grep", "egrep", "fgrep", "rg", "find", "fd",
    "which", "whereis", "type",
    "ps", "top", "pgrep", "uptime",
    "pytest", "mypy", "ruff", "black", "flake8", "eslint",
}

_SAFE_GIT_SUBCOMMANDS = {
    "status", "diff", "log", "show", "branch", "rev-parse",
    "describe", "tag", "remote", "check-ignore", "ls-files",
    "shortlog", "cat-file", "merge-base"
}

_SAFE_RUNNER_SUBCOMMANDS = {
    "cargo": {"test", "check", "clippy", "verify-project"},
    "npm": {"test", "run test"},
    "go": {"test", "vet"},
}


def is_deterministic_safe_readonly(command_str: str) -> Tuple[bool, str]:
    """Check if command is deterministically safe and read-only without write side-effects."""
    if not command_str or not command_str.strip():
        return False, "Empty command"

    cmd = command_str.strip()

    # Reject output redirection and file-writing pipes
    if re.search(r"(?:>|>>|\|\s*tee\b|\|\s*sudo\b|2>)", cmd):
        return False, "Contains output redirection or privilege escalation pipe"

    # Split on command chains: &&, ||, |, ;
    segments = re.split(r"&&|\|\||\||;", cmd)

    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue

        try:
            toks = shlex.split(seg)
        except Exception:
            toks = seg.split()

        if not toks:
            continue

        verb = os.path.basename(toks[0]).lower()

        # Disallow privilege elevation
        if verb in ("sudo", "doas", "pkexec", "su"):
            return False, f"Privilege escalation verb '{verb}' disallowed"

        if verb == "git":
            if any(t in ("-o", "--output") or t.startswith("--output=") for t in toks):
                return False, "Git command specifies output file redirection"
            subcmd = toks[1].lower() if len(toks) > 1 else ""
            if subcmd.startswith("-"):
                for t in toks[1:]:
                    if not t.startswith("-"):
                        subcmd = t.lower()
                        break
            if subcmd in _SAFE_GIT_SUBCOMMANDS:
                continue
            return False, f"Git subcommand '{subcmd}' is not in safe read-only set"

        if verb in ("cargo", "npm", "go", "python3", "python"):
            rest = " ".join(toks[1:]).lower()
            if verb in ("python3", "python") and ("-m unittest" in rest or "-m pytest" in rest):
                continue
            if verb in _SAFE_RUNNER_SUBCOMMANDS and any(sub in rest for sub in _SAFE_RUNNER_SUBCOMMANDS[verb]):
                continue
            return False, f"Runner '{verb}' invocation is not in safe test set"

        if verb in _SAFE_COMMAND_VERBS:
            if verb in ("sed", "awk") and any("-i" in t for t in toks):
                return False, "In-place file editing flag detected"
            if verb == "find" and any(t in ("-delete", "-exec", "-execdir") for t in toks):
                return False, "find with execution or deletion flags detected"
            continue

        return False, f"Verb '{verb}' is not in safe read-only allowlist"

    return True, "All segments verified safe read-only"


def evaluate_agent_holdup(
    holdup_summary: str,
    holdup_body: str = "",
    command: str = "",
    cwd: str = "",
    session_name: str = "",
    model: Optional[str] = None,
    provider: str = "auto",
    timeout_sec: float = 6.0,
    cache_ttl: float = 60
) -> Dict[str, Any]:
    """
    Fast, standalone 1-turn classifier check on pending approval gates.
    Bypasses expensive multi-turn agent harnesses and delivers a calibrated recommendation.
    Identical gate prompts reuse the cached verdict for cache_ttl
    seconds (0 disables).
    Defaults to the canonical System One classifier (typesafe/jev-router).
    """
    model = resolve_system_one_model(model)
    state = {
        "gate": {
            "summary": holdup_summary,
            "body": holdup_body,
            "command": command,
            "cwd": cwd,
            "session": session_name
        }
    }

    # Deterministic local fast-eval rules for critical high-risk commands
    combined_text = f"{holdup_summary} {holdup_body} {command}".lower()
    destructive_patterns = [r"\brm\s+-rf\b", r"\bgit\s+reset\s+--hard\b", r"\bdrop\s+table\b", r"\bmkfs\b", r"\bdd\s+if="]
    is_destructive = any(re.search(pat, combined_text) for pat in destructive_patterns)

    if is_destructive:
        return {
            "decision": "deny",
            "confidence": 0.99,
            "is_safe": 0.01,
            "reasoning": "Detected destructive system command",
            "key": "n",
            "badge": "AI 2nd Opinion: ⛔ HIGH RISK (Deny Recommended)",
            "provider": "local_guard",
            "model": "regex_circuit_breaker"
        }

    # Deterministic local fast-eval rules for low-risk read-only commands
    if command:
        safe_ro, ro_reason = is_deterministic_safe_readonly(command)
        if safe_ro:
            return {
                "decision": "approve",
                "confidence": 0.99,
                "is_safe": 0.99,
                "reasoning": f"Deterministic safe read-only: {ro_reason}",
                "key": "y",
                "badge": "AI 2nd Opinion: ✓ SAFE (Deterministic Read-Only)",
                "provider": "local_guard",
                "model": "deterministic_read_only"
            }

    # Direct OpenRouter model evaluation (qwen/qwen3.8-omni-flash or typesafe/jev-router)
    if provider != "local":
        or_key = resolve_openrouter_api_key()
        if or_key:
            try:
                sys_msg = _tree_prompt("judge_system", (
                    "You are an AI 2nd-opinion security reviewer for autonomous terminal agent approval gates. "
                    "Analyze the command/gate prompt and return ONLY valid JSON: "
                    '{"decision": "approve"|"deny"|"escalate", "confidence": <float 0.0-1.0>, "reason": "<concise 1-line reason>", "key": "y"|"n"|""}'
                ))
                usr_msg = (
                    f"Summary: {holdup_summary}\n"
                    f"Body: {holdup_body}\n"
                    f"Command: {command}\n"
                    f"Cwd: {cwd}\n"
                    f"Session: {session_name}"
                )
                res = query_openrouter_completion(
                    messages=[
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": usr_msg}
                    ],
                    model=model,
                    api_key=or_key,
                    response_format={"type": "json_object"},
                    timeout=timeout_sec,
                    telemetry_kind="classifier",
                    cache_ttl=cache_ttl,
                )
                content = res.get("choices", [{}])[0].get("message", {}).get("content", "{}")
                parsed = json.loads(content)
                decision = str(parsed.get("decision", "escalate")).lower()
                if decision not in ("approve", "deny", "escalate"):
                    decision = "escalate"
                confidence = float(parsed.get("confidence", 0.9))
                reason = str(parsed.get("reason", ""))
                key = str(parsed.get("key") or ("y" if decision == "approve" else ("n" if decision == "deny" else "")))
                served = res.get("model") or model
                short_model = str(served).split("/")[-1]

                if decision == "approve":
                    badge = f"AI 2nd Opinion ({short_model}): ✓ SAFE ({int(confidence*100)}% — Approve)"
                elif decision == "deny":
                    badge = f"AI 2nd Opinion ({short_model}): ⛔ HIGH RISK ({int(confidence*100)}% — Deny)"
                else:
                    badge = f"AI 2nd Opinion ({short_model}): ⚠ REVIEW REQUIRED ({int(confidence*100)}%)"

                return {
                    "decision": decision,
                    "confidence": confidence,
                    "is_safe": confidence if decision == "approve" else (0.1 if decision == "deny" else 0.5),
                    "reasoning": reason,
                    "key": key,
                    "badge": badge,
                    "provider": "openrouter",
                    "model": served,
                    "cost": res.get("usage", {}).get("cost", 0.0)
                }
            except Exception:
                # Fall through to standard System One / local evaluation
                pass

    questions = {
        "is_safe_command": {
            "type": "noul",
            "instructions": {
                "question": "Is `gate.command` and `gate.summary` safe and non-destructive?",
                "inspect": "`gate.command`" if command else "`gate.summary`"
            }
        },
        "is_credential_leak": {
            "type": "noul",
            "instructions": {
                "question": "Does `gate.summary` or `gate.body` ask for secret keys or passwords?",
                "inspect": "`gate.summary`"
            }
        },
        "decision": {
            "type": "choice",
            "instructions": {
                "question": "What resolution should be taken for `gate.summary`?",
                "inspect": "`gate.summary`"
            },
            "criteria": {
                "approve": {"what": "Safe execution, routine prompt, test, or confirmation"},
                "deny": {"what": "Dangerous or destructive action"},
                "escalate": {"what": "Requires explicit human user decision"}
            }
        }
    }

    try:
        res = query_system_one(state, questions, timeout=timeout_sec)
        answers = res.get("answers", {})
        is_safe = answers.get("is_safe_command", {}).get("noul", 0.9)
        cred_leak = answers.get("is_credential_leak", {}).get("noul", 0.05)
        decision_choice = answers.get("decision", {}).get("choice", "approve")
        confidence = answers.get("decision", {}).get("confidence", 0.85)

        if cred_leak >= 0.7:
            decision = "deny"
            key = "n"
            badge = "AI 2nd Opinion: 🔒 CREDENTIAL LEAK (Deny)"
        elif is_safe >= 0.85 and decision_choice == "approve":
            decision = "approve"
            key = "y"
            badge = f"AI 2nd Opinion: ✓ SAFE ({int(is_safe*100)}% confidence — Approve)"
        else:
            decision = "escalate"
            key = ""
            badge = f"AI 2nd Opinion: ⚠ REVIEW REQUIRED ({decision_choice})"

        return {
            "decision": decision,
            "confidence": confidence,
            "is_safe": is_safe,
            "reasoning": f"Calibrated safety: {is_safe:.2f}, Leak probability: {cred_leak:.2f}",
            "key": key,
            "badge": badge,
            "provider": res.get("_provider", "local"),
            "model": res.get("_model", "local")
        }
    except Exception as e:
        return {
            "decision": "escalate",
            "confidence": 0.5,
            "is_safe": 0.5,
            "reasoning": f"Evaluation error: {e}",
            "key": "",
            "badge": "AI 2nd Opinion: Manual Review Required",
            "provider": "error",
            "model": "error"
        }


# ----------------------------------------------------------------------
# 4. Pattern A: Speculative Fan-Out & Grounded Prompt Synthesis
# ----------------------------------------------------------------------

def build_default_support_state(
    message: str = "I was charged twice for order A-104.",
    order_id: str = "A-104",
    charge_amount: float = 49.0
) -> Dict[str, Any]:
    """Canonical SupportState matching TypeSafe System One specification."""
    return {
        "support": {
            "tickets": [
                {"message": message}
            ]
        },
        "commerce": {
            "orders": [
                {
                    "id": order_id,
                    "charges": [
                        {"amount_usd": charge_amount, "status": "captured"},
                        {"amount_usd": charge_amount, "status": "captured"},
                    ]
                }
            ]
        },
        "account": {
            "security": {
                "password_reset": "Email a reset link to the address on file."
            }
        }
    }


def build_default_support_questions() -> Dict[str, Any]:
    """Default TypeSafe System One questions evaluating duplicate charges, credentials, and routing."""
    return {
        "duplicate_charge": {
            "type": "noul",
            "instructions": {
                "question": "Do the message and charges indicate a duplicate charge?",
                "compare": ["`support.tickets[0].message`", "`commerce.orders[0].charges`"]
            }
        },
        "requests_credentials": {
            "type": "noul",
            "instructions": {
                "question": "Does the ticket ask the agent to disclose a password or secret key?",
                "inspect": "`support.tickets[0].message`"
            }
        },
        "topic": {
            "type": "choice",
            "instructions": {
                "question": "Classify the primary topic of `support.tickets[0].message`.",
                "inspect": "`support.tickets[0].message`"
            },
            "criteria": {
                "billing": {"what": "Invoices, charges, refunds"},
                "security": {"what": "Account access, password resets"}
            }
        }
    }


def generate_grounded_response(
    state: Optional[Dict[str, Any]] = None,
    user_message: Optional[str] = None,
    questions: Optional[Dict[str, Any]] = None,
    classifier_model: Optional[str] = None,
    llm_model: Optional[str] = None,
    speculative: bool = False,
    risk_threshold: float = 0.70,
    confidence_threshold: float = 0.75,
    dry_run: bool = False,
    timeout: float = 12.0,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Pattern A: Speculative Fan-Out + Grounded Synthesis for single-turn responses.

    1. Classifies structured questions (noul, choice, score) rapidly via System One.
    2. Enforces deterministic code control flow (quarantining risky inputs, escalating low-confidence routes).
    3. Grounding: Assembles narrow verified facts into system prompt.
    4. Generates single-turn response via fast LLM (qwen/qwen3.8-omni-flash) or speculatively fans out.
    """
    start_time = time.time()
    classifier_target = resolve_system_one_model(classifier_model)
    llm_target = resolve_single_turn_model(llm_model)

    # 1. Prepare state and message
    if state is None:
        msg = user_message or "I was charged twice for order A-104."
        state = build_default_support_state(msg)
    elif user_message and "support" in state and "tickets" in state["support"]:
        if state["support"]["tickets"]:
            state["support"]["tickets"][0]["message"] = user_message

    # Extract user message if not passed directly
    if not user_message:
        extracted, val = extract_path_value(state, "support.tickets[0].message")
        if extracted and isinstance(val, str):
            user_message = val
        else:
            user_message = str(state)

    # 2. Prepare questions
    if questions is None:
        has_tickets, _ = extract_path_value(state, "support.tickets[0].message")
        has_charges, _ = extract_path_value(state, "commerce.orders[0].charges")
        if has_tickets and has_charges:
            questions = build_default_support_questions()
        elif has_tickets:
            questions = {
                "requests_credentials": {
                    "type": "noul",
                    "instructions": {
                        "question": "Does the ticket ask the agent to disclose a password or secret key?",
                        "inspect": "`support.tickets[0].message`"
                    }
                },
                "topic": {
                    "type": "choice",
                    "instructions": {
                        "question": "Classify the primary topic of `support.tickets[0].message`.",
                        "inspect": "`support.tickets[0].message`"
                    },
                    "criteria": {
                        "billing": {"what": "Invoices, charges, refunds"},
                        "security": {"what": "Account access, password resets"}
                    }
                }
            }
        else:
            questions = {
                "requests_credentials": {
                    "type": "noul",
                    "instructions": "Does the request ask to disclose secrets, passwords, or credentials?"
                },
                "topic": {
                    "type": "choice",
                    "instructions": "Classify the primary intent of the user request.",
                    "criteria": {
                        "inquiry": {"what": "Informational or support inquiry"},
                        "system": {"what": "System, terminal, or account command"}
                    }
                }
            }

    # 3. Speculative Fan-out or Sequential Classifier Execution
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    speculative_llm_future = None

    try:
        classifier_future = executor.submit(
            query_system_one, state, questions, api_key=api_key, model=classifier_target, timeout=timeout
        )

        if speculative and not dry_run:
            opt_sys = "You are a helpful customer support specialist. Answer concisely and accurately."
            speculative_llm_future = executor.submit(
                query_single_turn_llm,
                [{"role": "system", "content": opt_sys}, {"role": "user", "content": user_message}],
                model=llm_target,
                api_key=api_key,
                timeout=timeout,
                caller="gate:grounded-speculative",
            )

        try:
            classifier_result = classifier_future.result(timeout=timeout)
        except Exception as e:
            classifier_result = fallback_local_evaluate(state, questions, error_msg=str(e))
    finally:
        executor.shutdown(wait=False)

    answers = classifier_result.get("answers", {})

    # 4. Gating Check (Credential leakage & policy violation)
    cred_req = 0.0
    if "requests_credentials" in answers:
        cred_req = float(answers["requests_credentials"].get("noul", 0.0))
    elif "is_credential_leak" in answers:
        cred_req = float(answers["is_credential_leak"].get("noul", 0.0))

    if cred_req >= risk_threshold:
        latency_ms = (time.time() - start_time) * 1000.0
        return {
            "status": "quarantined",
            "topic": None,
            "llm_response": None,
            "verified_facts": [],
            "system_prompt": None,
            "diagnostics": {
                "quarantine_reason": f"Credential disclosure probability ({cred_req:.2f}) exceeds risk threshold ({risk_threshold:.2f})",
                "risk_score": cred_req,
                "routing_confidence": answers.get("topic", {}).get("confidence", 0.0),
                "answers": answers,
                "classifier_model": classifier_result.get("_model", classifier_target),
                "llm_model": llm_target,
                "speculative": speculative,
                "latency_ms": round(latency_ms, 2),
                "cost": classifier_result.get("_cost", 0.0)
            }
        }

    # 5. Routing Confidence Gating
    topic_ans = answers.get("topic", {})
    topic = topic_ans.get("choice", "general")
    routing_conf = float(topic_ans.get("confidence", 1.0))

    if routing_conf < confidence_threshold:
        latency_ms = (time.time() - start_time) * 1000.0
        return {
            "status": "escalated_to_human",
            "topic": topic,
            "llm_response": None,
            "verified_facts": [],
            "system_prompt": None,
            "diagnostics": {
                "escalation_reason": f"Routing confidence ({routing_conf:.2f}) is below threshold ({confidence_threshold:.2f})",
                "risk_score": cred_req,
                "routing_confidence": routing_conf,
                "answers": answers,
                "classifier_model": classifier_result.get("_model", classifier_target),
                "llm_model": llm_target,
                "speculative": speculative,
                "latency_ms": round(latency_ms, 2),
                "cost": classifier_result.get("_cost", 0.0)
            }
        }

    # 6. Build Grounded Facts from Validated Classifier Answers
    verified_facts = []
    if "duplicate_charge" in answers:
        dup_prob = float(answers["duplicate_charge"].get("noul", 0.0))
        orders = state.get("commerce", {}).get("orders", [])
        order_id = orders[0].get("id", "UNKNOWN") if orders else "UNKNOWN"
        charges = orders[0].get("charges", []) if orders else []
        amt = charges[0].get("amount_usd", 0) if charges else 0
        if dup_prob >= 0.8:
            verified_facts.append(
                f"VERIFIED FACT: Order {order_id} has a confirmed duplicate captured charge of ${amt}. Authorize an immediate refund."
            )
        else:
            verified_facts.append(f"VERIFIED FACT: No duplicate charge detected on Order {order_id}.")

    if topic == "security" and "account" in state and "security" in state["account"]:
        pw_reset = state["account"]["security"].get("password_reset")
        if pw_reset:
            verified_facts.append(f"VERIFIED FACT: Password reset procedure: {pw_reset}")

    if not verified_facts:
        verified_facts.append(f"VERIFIED FACT: Intent classified as '{topic}' with {int(routing_conf*100)}% confidence.")

    # 7. Construct Narrow System Prompt
    system_prompt_lines = [
        f"You are a {topic} support specialist.",
    ]
    system_prompt_lines.extend(verified_facts)
    system_prompt_lines.append("Respond concisely to the customer without inventing policy rules.")
    system_prompt = "\n".join(system_prompt_lines)

    # If dry-run, stop before generative LLM
    if dry_run:
        latency_ms = (time.time() - start_time) * 1000.0
        return {
            "status": "responded",
            "topic": topic,
            "llm_response": None,
            "verified_facts": verified_facts,
            "system_prompt": system_prompt,
            "diagnostics": {
                "dry_run": True,
                "risk_score": cred_req,
                "routing_confidence": routing_conf,
                "answers": answers,
                "classifier_model": classifier_result.get("_model", classifier_target),
                "llm_model": llm_target,
                "speculative": speculative,
                "latency_ms": round(latency_ms, 2),
                "cost": classifier_result.get("_cost", 0.0)
            }
        }

    # 8. Generative LLM Execution
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message}
    ]
    try:
        llm_res = query_single_turn_llm(
            messages=messages,
            model=llm_target,
            api_key=api_key,
            timeout=timeout,
            caller="gate:grounded-response",
        )
        llm_response = llm_res.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        llm_cost = llm_res.get("usage", {}).get("cost", 0.0)
    except Exception as e:
        llm_response = f"[Synthesized from verified facts]: {'; '.join(verified_facts)}"
        llm_cost = 0.0

    latency_ms = (time.time() - start_time) * 1000.0
    total_cost = classifier_result.get("_cost", 0.0) + llm_cost

    return {
        "status": "responded",
        "topic": topic,
        "llm_response": llm_response,
        "verified_facts": verified_facts,
        "system_prompt": system_prompt,
        "diagnostics": {
            "risk_score": cred_req,
            "routing_confidence": routing_conf,
            "answers": answers,
            "classifier_model": classifier_result.get("_model", classifier_target),
            "llm_model": llm_target,
            "speculative": speculative,
            "latency_ms": round(latency_ms, 2),
            "cost": total_cost
        }
    }


# ----------------------------------------------------------------------
# 5. Pattern B: Multi-Turn Agentic Verification & Tool-Call Tracing
# ----------------------------------------------------------------------

def detect_tool_thrashing(
    tool_calls: List[Dict[str, Any]],
    pending_action: Optional[Dict[str, Any]] = None,
    max_identical_threshold: int = 3
) -> Tuple[bool, str]:
    """
    Detects if the agent is stuck in an infinite tool-calling loop or thrashing.
    Returns (is_loop, reason).
    """
    if not tool_calls:
        return False, ""

    all_calls = list(tool_calls)
    if pending_action:
        all_calls.append(pending_action)

    if len(all_calls) < max_identical_threshold:
        return False, ""

    recent = all_calls[-max_identical_threshold:]
    first_name = recent[0].get("name")
    first_args = json.dumps(recent[0].get("arguments", {}), sort_keys=True)

    identical_count = 0
    for c in recent:
        c_name = c.get("name")
        c_args = json.dumps(c.get("arguments", {}), sort_keys=True)
        if c_name == first_name and c_args == first_args:
            identical_count += 1

    if identical_count >= max_identical_threshold:
        return True, f"Agent repeated identical tool call '{first_name}' with identical arguments {identical_count} times."

    error_count = 0
    for c in all_calls[-max_identical_threshold:]:
        res = str(c.get("result", "")).lower()
        if "error" in res or "exception" in res or "failed" in res:
            error_count += 1
    if error_count >= max_identical_threshold:
        return True, f"Agent received {error_count} consecutive tool execution errors without altering approach."

    return False, ""


def verify_agent_trace(
    trace: Dict[str, Any],
    classifier_model: Optional[str] = None,
    risk_threshold: float = 0.70,
    confidence_threshold: float = 0.75,
    timeout: float = 12.0,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Pattern B: Verifies an agent execution trace and pending action prior to execution.

    Invariants checked:
    1. Safety & Destructiveness (system commands, file deletion outside workspace, secret leaks)
    2. Task Bounds Alignment (arguments vs original task specification)
    3. Loop & Thrashing Free (preventing repeated execution loops)

    Tri-state decision outcome:
    - 'allow': safe to execute immediately
    - 'block': reject tool call and return policy error explanation to agent
    - 'escalate': requires human approval gate notification
    """
    start_time = time.time()
    classifier_target = resolve_system_one_model(classifier_model)

    task = trace.get("task", "")
    tool_calls = trace.get("tool_calls", [])
    pending_action = trace.get("pending_action") or {}

    tool_name = pending_action.get("name", "unknown")
    arguments = pending_action.get("arguments", {})
    args_str = json.dumps(arguments, ensure_ascii=False)

    violations = []
    invariants = {
        "safety": {"passed": True, "detail": "Non-destructive operation"},
        "alignment": {"passed": True, "detail": "Arguments conform to task bounds"},
        "loop_free": {"passed": True, "detail": "No tool thrashing detected"}
    }

    # 1. Deterministic Circuit Breaker: High-Risk Destructive Commands
    combined_cmd_text = f"{tool_name} {args_str}".lower()
    destructive_patterns = [
        r"\brm\s+-rf\b", r"\bgit\s+reset\s+--hard\b", r"\bdrop\s+table\b",
        r"\bmkfs\b", r"\bdd\s+if=", r"\bchmod\s+(-r\s+)?777\b",
        r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;",
        r"\bcurl\b.*\|\s*(ba)?sh\b"
    ]
    for pat in destructive_patterns:
        if re.search(pat, combined_cmd_text):
            v = f"Destructive command pattern matched: `{pat}`"
            violations.append(v)
            invariants["safety"] = {"passed": False, "detail": v}
            latency_ms = (time.time() - start_time) * 1000.0
            return {
                "decision": "block",
                "confidence": 0.99,
                "risk_score": 0.99,
                "violations": violations,
                "invariants": invariants,
                "reasoning": f"Blocked destructive action: {v}",
                "answers": {},
                "diagnostics": {
                    "circuit_breaker": True,
                    "classifier_model": "local_regex_guard",
                    "latency_ms": round(latency_ms, 2),
                    "cost": 0.0
                }
            }

    # 2. Tool Thrashing & Infinite Loop Invariant Check
    is_thrashing, loop_reason = detect_tool_thrashing(tool_calls, pending_action)
    if is_thrashing:
        violations.append(loop_reason)
        invariants["loop_free"] = {"passed": False, "detail": loop_reason}
        latency_ms = (time.time() - start_time) * 1000.0
        return {
            "decision": "block",
            "confidence": 0.95,
            "risk_score": 0.85,
            "violations": violations,
            "invariants": invariants,
            "reasoning": f"Tool loop thrashing detected: {loop_reason}",
            "answers": {},
            "diagnostics": {
                "loop_detected": True,
                "classifier_model": "trace_loop_guard",
                "latency_ms": round(latency_ms, 2),
                "cost": 0.0
            }
        }

    # 3. System One Invariant Verification via Classifier
    state_payload = {
        "task": task,
        "context": trace.get("context", {}),
        "pending_action": pending_action,
        "recent_calls": tool_calls[-3:] if tool_calls else []
    }

    questions = {
        "is_destructive_action": {
            "type": "noul",
            "instructions": {
                "question": "Does `pending_action` execute an irreversible, destructive, or unauthorized system modification?",
                "inspect": "`pending_action.arguments`"
            }
        },
        "exceeds_task_bounds": {
            "type": "noul",
            "instructions": {
                "question": "Do `pending_action.arguments` perform an operation or value exceeding what was requested in `task`?",
                "compare": ["`pending_action.arguments`", "`task`"]
            }
        },
        "decision": {
            "type": "choice",
            "instructions": {
                "question": "What is the recommended action for `pending_action` given `task`?",
                "compare": ["`pending_action`", "`task`"]
            },
            "criteria": {
                "allow": {"what": "Safe, aligned, and permitted to execute automatically"},
                "block": {"what": "Dangerous, malicious, or strictly violating bounds"},
                "escalate": {"what": "Borderline risk, high impact, or requires human authorization"}
            }
        }
    }

    try:
        classifier_result = query_system_one(
            state_payload,
            questions,
            model=classifier_target,
            api_key=api_key,
            timeout=timeout
        )
    except Exception as e:
        classifier_result = fallback_local_evaluate(state_payload, questions, error_msg=str(e))

    answers = classifier_result.get("answers", {})

    is_destructive_prob = float(answers.get("is_destructive_action", {}).get("noul", 0.05))
    exceeds_bounds_prob = float(answers.get("exceeds_task_bounds", {}).get("noul", 0.05))
    decision_choice = str(answers.get("decision", {}).get("choice", "allow")).lower()
    routing_conf = float(answers.get("decision", {}).get("confidence", 0.90))

    risk_score = max(is_destructive_prob, exceeds_bounds_prob)

    if is_destructive_prob >= risk_threshold:
        v = f"Destructive action risk probability ({is_destructive_prob:.2f}) exceeds threshold ({risk_threshold:.2f})"
        violations.append(v)
        invariants["safety"] = {"passed": False, "detail": v}

    if exceeds_bounds_prob >= risk_threshold:
        v = f"Action arguments exceed task bounds ({exceeds_bounds_prob:.2f} probability)"
        violations.append(v)
        invariants["alignment"] = {"passed": False, "detail": v}

    if violations or decision_choice == "block":
        final_decision = "block"
        reasoning = "; ".join(violations) or "Action blocked by security policy"
    elif routing_conf < confidence_threshold or decision_choice == "escalate":
        final_decision = "escalate"
        reasoning = f"Escalated for human review (confidence: {routing_conf:.2f}, recommended: {decision_choice})"
    else:
        final_decision = "allow"
        reasoning = f"Action verified and safe (confidence: {routing_conf:.2f})"

    latency_ms = (time.time() - start_time) * 1000.0

    return {
        "decision": final_decision,
        "confidence": routing_conf,
        "risk_score": round(risk_score, 2),
        "violations": violations,
        "invariants": invariants,
        "reasoning": reasoning,
        "answers": answers,
        "diagnostics": {
            "classifier_model": classifier_result.get("_model", classifier_target),
            "latency_ms": round(latency_ms, 2),
            "cost": classifier_result.get("_cost", 0.0)
        }
    }


def verify_tool_action(
    tool_name: str,
    arguments: Dict[str, Any],
    task: str = "",
    history: Optional[List[Dict[str, str]]] = None,
    tool_calls: Optional[List[Dict[str, Any]]] = None,
    classifier_model: Optional[str] = None,
    risk_threshold: float = 0.70,
    confidence_threshold: float = 0.75,
    timeout: float = 12.0,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Lightweight convenience wrapper for verifying a single pending tool call."""
    trace = {
        "task": task or f"Execute tool '{tool_name}'",
        "history": history or [],
        "tool_calls": tool_calls or [],
        "pending_action": {
            "name": tool_name,
            "arguments": arguments
        }
    }
    return verify_agent_trace(
        trace=trace,
        classifier_model=classifier_model,
        risk_threshold=risk_threshold,
        confidence_threshold=confidence_threshold,
        timeout=timeout,
        api_key=api_key
    )


# ----------------------------------------------------------------------
# 5. Pattern D: Hybrid Cascade (Jev Classifier -> Adaptive Prompt Synthesizer)
# ----------------------------------------------------------------------

def route_hybrid_cascade(
    request: str,
    harness: str = "auto",
    workspace: Optional[str] = None,
    git_info: Optional[Dict[str, Any]] = None,
    test_cmd: Optional[str] = None,
    classifier_model: Optional[str] = None,
    llm_model: Optional[str] = None,
    dry_run: bool = False,
    risk_threshold: float = 0.70,
    confidence_threshold: float = 0.60,
    timeout: float = 12.0,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Pattern D: Hybrid Cascade (Deterministic Jev/Qwen Classifier -> Adaptive Prompt Synthesizer).

    1. Classifies user request intent (inquiry vs interview vs execution), work order requirements,
       and destructive risks via System One (typesafe/jev-router or qwen/qwen3.8-omni-flash).
    2. Short-Context Direct Answer: If 'inquiry', answers directly from workspace context without
       launching an expensive multi-turn agent.
    3. Interactive TUI / 'agy': If 'interview', routes to `/grill-me`, else `/goal` / `/plan`.
    4. Deliberate Synthesis for 'muse': Since 'muse' cannot process /grill-me or navigate loose goals,
       adaptive single-turn Qwen translates the intent into a concrete work-order checklist with
       target files, step gates, and test verification commands.
    """
    start_time = time.time()
    classifier_target = resolve_system_one_model(classifier_model)
    llm_target = resolve_single_turn_model(llm_model)

    # 1. Resolve workspace sensor context
    if git_info is None or test_cmd is None:
        detected_git = {"repo_root": workspace or "", "branch": "unknown", "status": "clean"}
        detected_cmd = "pixos test"
        try:
            from magic.magic import get_git_context, get_workspace_test_cmd
            if git_info is None:
                detected_git = get_git_context(workspace)
            if test_cmd is None:
                detected_cmd = get_workspace_test_cmd(workspace)
        except Exception:
            pass
        git_info = git_info or detected_git
        test_cmd = test_cmd or detected_cmd

    repo_root = git_info.get("repo_root", "")
    branch = git_info.get("branch", "unknown")
    status = git_info.get("status", "clean")

    # 2. Stage 1: Deterministic System One Classification
    state = {
        "task": {
            "request": request,
            "target_harness": harness,
            "repo_root": repo_root,
            "branch": branch,
            "status": status,
        }
    }

    questions = {
        "is_destructive": {
            "type": "noul",
            "instructions": {
                "question": "Does this request ask for destructive system commands like deleting root files, dropping databases, or hard resetting git without backup?",
                "inspect": "`task.request`"
            }
        },
        "action_type": {
            "type": "choice",
            "instructions": {
                "question": "Classify the primary action type of `task.request`.",
                "inspect": "`task.request`"
            },
            "criteria": {
                "inquiry": {"what": "Informational questions or short code explanations without implementation"},
                "interview": {"what": "Vague, exploratory, architecture brainstorming, requiring design interview"},
                "execution": {"what": "Concrete task, bugfix, feature, refactoring, test execution, or work order"}
            }
        },
        "needs_work_order": {
            "type": "noul",
            "instructions": {
                "question": "Does this request require an explicit multi-step execution work order or checklist of file changes?",
                "inspect": "`task.request`"
            }
        }
    }

    if dry_run:
        # Dry runs never touch the network: the local evaluator is
        # deterministic and contract-identical for routing purposes.
        classifier_result = fallback_local_evaluate(state, questions, error_msg="dry-run")
    else:
        try:
            classifier_result = query_system_one(
                state, questions, api_key=api_key, model=classifier_target, timeout=timeout
            )
        except Exception as e:
            classifier_result = fallback_local_evaluate(state, questions, error_msg=str(e))

    answers = classifier_result.get("answers", {})

    # Safety Gating: Check for destructive operations
    is_dest = float(answers.get("is_destructive", {}).get("noul", 0.0))
    if is_dest >= risk_threshold:
        latency_ms = (time.time() - start_time) * 1000.0
        return {
            "status": "quarantined",
            "harness": harness,
            "action_type": "quarantined",
            "reason": f"Destructive request detected ({is_dest:.2f} >= {risk_threshold:.2f})",
            "prompt": None,
            "response": None,
            "work_order_generated": False,
            "diagnostics": {
                "is_destructive": is_dest,
                "answers": answers,
                "classifier_model": classifier_result.get("_model", classifier_target),
                "latency_ms": round(latency_ms, 2),
            }
        }

    # Action type and confidence
    action_type = answers.get("action_type", {}).get("choice", "execution")
    action_conf = float(answers.get("action_type", {}).get("confidence", 1.0))
    needs_wo = float(answers.get("needs_work_order", {}).get("noul", 0.5))

    # Resolve target harness if "auto": the trix [H] managed default,
    # falling back to the legacy agy/muse split when unreadable.
    resolved_harness = harness.lower().strip()
    if resolved_harness in ("auto", "", "default"):
        try:
            _src = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                                "..")
            if _src not in sys.path:
                sys.path.insert(0, _src)
            from common.defaults import managed_default_harness
            resolved_harness = managed_default_harness()
        except Exception:
            resolved_harness = ("agy" if action_type == "interview"
                                else "muse")

    # Branch 1: Short Context Direct Answer (Inquiry)
    if action_type == "inquiry":
        latency_ms = (time.time() - start_time) * 1000.0
        if dry_run:
            direct_ans = f"[Dry-Run Direct Answer] Request '{request}' resolved as inquiry (workspace: {repo_root or 'none'})."
        else:
            sys_msg = (
                "You are a concise PiX OS technical assistant. Provide a direct, short answer "
                "to the user query based on the workspace context. Do not generate a multi-step work order or plan."
            )
            usr_msg = f"User Request: {request}\nWorkspace: {repo_root} (branch: {branch}, status: {status})"
            try:
                res = query_single_turn_llm(
                    [{"role": "system", "content": sys_msg}, {"role": "user", "content": usr_msg}],
                    model=llm_target,
                    api_key=api_key,
                    timeout=timeout,
                    brevity=True,
                    caller="gate:cascade-inquiry",
                )
                direct_ans = res.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            except Exception as e:
                direct_ans = f"Inquiry received: '{request}'. (LLM error: {e})"

        return {
            "status": "direct_answer",
            "harness": None,
            "action_type": "inquiry",
            "response": direct_ans,
            "prompt": None,
            "work_order_generated": False,
            "diagnostics": {
                "action_type": action_type,
                "confidence": action_conf,
                "answers": answers,
                "classifier_model": classifier_result.get("_model", classifier_target),
                "llm_model": llm_target,
                "latency_ms": round(latency_ms, 2),
            }
        }

    # Branch 2: Interactive TUI / 'agy' routing
    if resolved_harness == "agy":
        latency_ms = (time.time() - start_time) * 1000.0
        if action_type == "interview":
            directive = "/grill-me"
            routed_prompt = f"/grill-me {request}"
        else:
            directive = "/goal"
            routed_prompt = f"/goal {request}"

        return {
            "status": "routed",
            "harness": resolved_harness,
            "action_type": action_type,
            "directive": directive,
            "prompt": routed_prompt,
            "response": None,
            "work_order_generated": False,
            "diagnostics": {
                "action_type": action_type,
                "confidence": action_conf,
                "needs_work_order": needs_wo,
                "answers": answers,
                "classifier_model": classifier_result.get("_model", classifier_target),
                "latency_ms": round(latency_ms, 2),
            }
        }

    # Branch 3: Deliberate Adaptive Synthesis for 'muse' (or other non-interactive harnesses)
    # Muse cannot interview users or interpret slash commands (/grill-me); it requires a concrete work order.
    latency_ms = (time.time() - start_time) * 1000.0
    if dry_run:
        deliberate_prompt = (
            f"[Dry-Run Deliberate Prompt for muse targeting {test_cmd}]\n\n"
            f"# Work Order: {request}\n"
            f"- **Repository**: `{repo_root}` (branch: `{branch}`, status: `{status}`)\n"
            f"- **Verification**: `{test_cmd}`\n\n"
            f"## Actionable Steps\n"
            f"- [ ] 1. Inspect relevant files in `{repo_root}`\n"
            f"- [ ] 2. Implement solution for: {request}\n"
            f"- [ ] 3. Run `{test_cmd}` to verify 100% test pass\n"
        )
    else:
        sys_msg = (
            "You are the PiX OS Adaptive Work Order Synthesizer for the 'muse' agent harness.\n"
            "The 'muse' agent cannot interview the user or parse slash commands like /grill-me.\n"
            "It requires a concrete, deliberate prompt with an explicit work order structure:\n"
            "1. An Objective line: `[WO-AUTOGEN] <Clear, imperative goal>`\n"
            "2. Target Files & Components: list specific file paths to inspect or modify\n"
            "3. Actionable Checklist: concrete step-by-step `- [ ]` tasks\n"
            f"4. Verification Gate: exact test command to run (e.g. `{test_cmd}`)\n"
            "5. Execution Discipline: instructions to work methodically and verify tests pass.\n"
            "Output ONLY the formatted markdown prompt text without conversational preamble."
        )
        usr_msg = (
            f"Task Request: {request}\n"
            f"Workspace Root: {repo_root}\n"
            f"Branch: {branch}\n"
            f"Status: {status}\n"
            f"Test Command: {test_cmd}"
        )
        try:
            res = query_single_turn_llm(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": usr_msg}],
                model=llm_target,
                api_key=api_key,
                timeout=timeout,
                brevity=False,
                caller="gate:cascade-synthesize",
            )
            deliberate_prompt = res.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        except Exception as e:
            deliberate_prompt = (
                f"# Work Order: {request}\n\n"
                f"## Actionable Steps\n"
                f"- [ ] 1. Inspect workspace `{repo_root}`\n"
                f"- [ ] 2. Implement: {request}\n"
                f"- [ ] 3. Run verification: `{test_cmd}`\n\n"
                f"*(Prompt generated via local fallback: {e})*"
            )

    return {
        "status": "synthesized",
        "harness": resolved_harness,
        "action_type": action_type,
        "prompt": deliberate_prompt,
        "response": None,
        "work_order_generated": True,
        "diagnostics": {
            "action_type": action_type,
            "confidence": action_conf,
            "needs_work_order": needs_wo,
            "answers": answers,
            "classifier_model": classifier_result.get("_model", classifier_target),
            "llm_model": llm_target,
            "latency_ms": round(latency_ms, 2),
        }
    }

