#!/usr/bin/env python3
"""
slash_translator.py — PiX OS Cross-Harness Slash Command Translator & Predictor.

Translates and auto-completes slash commands across diverse agent execution
harnesses (Antigravity 'agy', Muse 'muse', Claude 'claude', Pi 'pi', Codex 'codex').
Provides unified lookup, prediction for TUI intermediate buffers, and CLI conversion.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BOLD = "\033[1m"
CYAN = "\033[1;36m"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
MAGENTA = "\033[1;35m"
DIM = "\033[2m"
RESET = "\033[0m"

# Canonical Intent Matrix: built-in fallback when slash_commands.json is absent
_DEFAULT_COMMAND_MATRIX: Dict[str, Dict[str, Any]] = {
    "interview": {
        "description": "Interactive interview resolving design decisions and architecture",
        "harnesses": {
            "agy": "/grill-me",
            "muse": "/grill",
            "claude": "/interview",
            "pi": "/ask",
            "codex": "/discuss",
        },
        "aliases": ["/interview", "/grill", "/grill-me", "/align", "/questions"]
    },
    "goal": {
        "description": "Thorough autonomous long-running execution",
        "harnesses": {
            "agy": "/goal",
            "muse": "/task",
            "claude": "/run",
            "pi": "/goal",
            "codex": "/execute",
        },
        "aliases": ["/goal", "/task", "/autonomous", "/run-goal"]
    },
    "solve": {
        "description": "Investigate, plan, implement code fix, and verify tests",
        "harnesses": {
            "agy": "/solve",
            "muse": "/solve",
            "claude": "/fix",
            "pi": "/solve",
            "codex": "/fix",
        },
        "aliases": ["/solve", "/fix", "/debug", "/remedy"]
    },
    "plan": {
        "description": "Step-by-step architectural planning before code execution",
        "harnesses": {
            "agy": "/plan",
            "muse": "/plan",
            "claude": "/plan",
            "pi": "/plan",
            "codex": "/design",
        },
        "aliases": ["/plan", "/blueprint", "/spec"]
    },
    "compact": {
        "description": "Summarize transcript and compress context window",
        "harnesses": {
            "agy": "/compact",
            "muse": "/compress",
            "claude": "/compact",
            "pi": "/reset",
            "codex": "/compact",
        },
        "aliases": ["/compact", "/compress", "/summarize", "/trim", "/shrink"]
    },
    "steer": {
        "description": "Send targeted corrective steering prompt to active agent",
        "harnesses": {
            "agy": "/steer",
            "muse": "/steer",
            "claude": "/steer",
            "pi": "/prompt",
            "codex": "/guide",
        },
        "aliases": ["/steer", "/redirect", "/guide", "/nudge"]
    },
    "learn": {
        "description": "Persist learned workflow rule or convention for future tasks",
        "harnesses": {
            "agy": "/learn",
            "muse": "/memory",
            "claude": "/remember",
            "pi": "/save-rule",
            "codex": "/teach",
        },
        "aliases": ["/learn", "/memory", "/remember", "/teach"]
    },
    "boost": {
        "description": "Deep thinking, strategic planning, multiple perspectives, rigorous verification",
        "harnesses": {
            "agy": "/boost",
            "muse": "/deep",
            "claude": "/think",
            "pi": "/reason",
            "codex": "/deep",
        },
        "aliases": ["/boost", "/deep", "/think", "/reason"]
    },
    "teamwork": {
        "description": "Spawn autonomous swarm / team of specialized peer agents",
        "harnesses": {
            "agy": "/teamwork",
            "muse": "/swarm",
            "claude": "/agents",
            "pi": "/swarm",
            "codex": "/team",
        },
        "aliases": ["/teamwork", "/swarm", "/team", "/delegate"]
    },
    "browser": {
        "description": "Launch web browser or search engine research agent",
        "harnesses": {
            "agy": "/browser",
            "muse": "/search",
            "claude": "/browse",
            "pi": "/web",
            "codex": "/search",
        },
        "aliases": ["/browser", "/search", "/web", "/browse"]
    },
    "status": {
        "description": "Query live agent state, tokens, cost, and telemetry",
        "harnesses": {
            "agy": "/status",
            "muse": "/status",
            "claude": "/cost",
            "pi": "/tokens",
            "codex": "/status",
        },
        "aliases": ["/status", "/cost", "/tokens", "/info"]
    },
    "clear": {
        "description": "Clear conversation history or terminal buffer",
        "harnesses": {
            "agy": "/clear",
            "muse": "/clear",
            "claude": "/clear",
            "pi": "/reset",
            "codex": "/clear",
        },
        "aliases": ["/clear", "/reset", "/wipe"]
    },
    "pause": {
        "description": "Temporarily pause autonomous loop execution",
        "harnesses": {
            "agy": "/pause",
            "muse": "/pause",
            "claude": "/stop",
            "pi": "/pause",
            "codex": "/pause",
        },
        "aliases": ["/pause", "/hold", "/suspend"]
    },
    "resume": {
        "description": "Resume paused autonomous execution loop",
        "harnesses": {
            "agy": "/resume",
            "muse": "/resume",
            "claude": "/continue",
            "pi": "/resume",
            "codex": "/resume",
        },
        "aliases": ["/resume", "/continue", "/unpause"]
    },
    "approve": {
        "description": "Auto-approve pending execution gate or permission prompt",
        "harnesses": {
            "agy": "/approve",
            "muse": "/approve",
            "claude": "/yes",
            "pi": "/approve",
            "codex": "/allow",
        },
        "aliases": ["/approve", "/allow", "/yes", "/y", "/confirm"]
    },
    "deny": {
        "description": "Deny or reject pending execution gate",
        "harnesses": {
            "agy": "/deny",
            "muse": "/deny",
            "claude": "/no",
            "pi": "/deny",
            "codex": "/reject",
        },
        "aliases": ["/deny", "/reject", "/no", "/n", "/cancel"]
    },
    "auto_git": {
        "description": "Trigger Auto Git+ AI Context Router for current repository",
        "harnesses": {
            "agy": "/auto-git",
            "muse": "/auto-git",
            "claude": "/git",
            "pi": "/git",
            "codex": "/git",
        },
        "aliases": ["/auto-git", "/git", "/context-router"]
    },
}

SUPPORTED_HARNESSES = ["agy", "muse", "claude", "pi", "codex"]


def default_slash_commands_path() -> Path:
    """Return canonical path to system/configuration/harnesses/slash_commands.json."""
    candidate = Path(__file__).resolve().parents[3] / "system" / "configuration" / "harnesses" / "slash_commands.json"
    if candidate.is_file():
        return candidate
    root = Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos"))
    return root / "system" / "configuration" / "harnesses" / "slash_commands.json"


def load_command_matrix(config_path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Load canonical slash-command matrix from JSON config with built-in fallback."""
    path = Path(config_path) if config_path else default_slash_commands_path()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                intents = data.get("intents", data)
                if isinstance(intents, dict) and intents:
                    return intents
    except Exception:
        pass
    return {k: dict(v) for k, v in _DEFAULT_COMMAND_MATRIX.items()}


COMMAND_MATRIX: Dict[str, Dict[str, Any]] = load_command_matrix()


def reload_command_matrix(config_path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Reload COMMAND_MATRIX in-place from disk (or built-in fallback)."""
    global COMMAND_MATRIX
    COMMAND_MATRIX = load_command_matrix(config_path=config_path)
    return COMMAND_MATRIX


def normalize_token(token: str) -> str:
    """Standardize slash command token with leading slash and lowercase."""
    t = (token or "").strip()
    if not t.startswith("/"):
        t = "/" + t
    return t.lower()


def find_intent(cmd: str, from_harness: Optional[str] = None) -> Optional[str]:
    """Identify the canonical intent for a given command token."""
    norm = normalize_token(cmd.split()[0] if cmd.strip() else "")

    # 1. Exact match in specified harness
    if from_harness:
        h_norm = from_harness.lower()
        for intent, data in COMMAND_MATRIX.items():
            if data["harnesses"].get(h_norm) == norm:
                return intent

    # 2. Check all harness syntax definitions
    for intent, data in COMMAND_MATRIX.items():
        if norm in data["harnesses"].values():
            return intent

    # 3. Check registered aliases
    for intent, data in COMMAND_MATRIX.items():
        if norm in data.get("aliases", []):
            return intent

    return None


def detect_source_harness(cmd: str) -> Optional[str]:
    """Detect which harness naturally uses this syntax."""
    norm = normalize_token(cmd.split()[0] if cmd.strip() else "")
    candidates = []
    for intent, data in COMMAND_MATRIX.items():
        for h, syntax in data["harnesses"].items():
            if syntax == norm:
                candidates.append(h)
    return candidates[0] if len(candidates) == 1 else (candidates[0] if candidates else None)


def translate_command(
    cmd: str,
    from_harness: Optional[str] = None,
    to_harness: str = "agy"
) -> Tuple[str, Optional[str], Optional[str]]:
    """
    Translates a slash command from one harness syntax to another.
    Returns: (translated_command_string, canonical_intent, detected_source_harness)
    Preserves trailing arguments, prompt text, or flags.
    """
    parts = cmd.strip().split(None, 1)
    if not parts:
        return cmd, None, None

    token = parts[0]
    args = parts[1] if len(parts) > 1 else ""

    src_h = from_harness or detect_source_harness(token) or "unknown"
    intent = find_intent(token, from_harness)
    if not intent:
        return cmd, None, src_h

    to_h = to_harness.lower()
    target_token = COMMAND_MATRIX[intent]["harnesses"].get(to_h)
    if not target_token:
        # Fallback to default agy syntax if target harness does not define specific command
        target_token = COMMAND_MATRIX[intent]["harnesses"].get("agy", token)

    translated = f"{target_token} {args}".strip() if args else target_token
    return translated, intent, src_h


def lookup_equivalents(cmd: str) -> Optional[Dict[str, Any]]:
    """Returns mapping of a command across all registered harnesses."""
    token = cmd.strip().split()[0] if cmd.strip() else ""
    intent = find_intent(token)
    if not intent:
        return None

    data = COMMAND_MATRIX[intent]
    return {
        "intent": intent,
        "input_command": token,
        "description": data["description"],
        "harnesses": dict(data["harnesses"]),
        "aliases": list(data.get("aliases", []))
    }


def predict_commands(prefix: str, harness: str = "agy") -> List[Dict[str, str]]:
    """
    Returns auto-complete predictions for an intermediate buffer prefix.
    Useful for interactive TUI dropdowns and fish-style ghost text.
    """
    pref = normalize_token(prefix)
    h_norm = harness.lower()
    matches = []

    for intent, data in COMMAND_MATRIX.items():
        cmd = data["harnesses"].get(h_norm) or data["harnesses"].get("agy")
        desc = data["description"]
        if cmd and cmd.startswith(pref):
            matches.append({
                "command": cmd,
                "intent": intent,
                "description": desc,
                "harness": h_norm
            })

    # Sort matches: shortest command name first
    matches.sort(key=lambda x: len(x["command"]))
    return matches


def format_matrix_table(use_color: bool = True) -> str:
    """Renders a clean CLI matrix table comparing slash commands across harnesses."""
    lines = []
    c_bold = BOLD if use_color else ""
    c_cyan = CYAN if use_color else ""
    c_green = GREEN if use_color else ""
    c_dim = DIM if use_color else ""
    c_reset = RESET if use_color else ""

    lines.append(f"\n{c_bold}PiX OS Cross-Harness Slash Command Matrix{c_reset}\n")
    header = f"  {'Intent':<12} {'Antigravity (agy)':<18} {'Muse (muse)':<16} {'Claude (claude)':<16} {'Description'}"
    lines.append(header)
    lines.append("  " + "─" * (len(header) + 24))

    for intent, data in sorted(COMMAND_MATRIX.items()):
        h = data["harnesses"]
        agy_cmd = h.get("agy", "-")
        muse_cmd = h.get("muse", "-")
        claude_cmd = h.get("claude", "-")
        desc = data["description"]
        lines.append(
            f"  {c_cyan}{intent:<12}{c_reset} "
            f"{c_green}{agy_cmd:<18}{c_reset} "
            f"{c_bold}{muse_cmd:<16}{c_reset} "
            f"{claude_cmd:<16} "
            f"{c_dim}{desc}{c_reset}"
        )
    lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        description="PiX OS Slash Command Translator: cross-harness syntax lookup and translation"
    )
    sub = parser.add_subparsers(dest="subcommand", help="Subcommand to execute")

    # translate
    p_trans = sub.add_parser("translate", help="Translate command between harnesses")
    p_trans.add_argument("command", help="Slash command to translate (e.g., /grill or '/task write tests')")
    p_trans.add_argument("--from", dest="from_harness", default=None, help="Source harness (e.g. muse, agy, claude)")
    p_trans.add_argument("--to", dest="to_harness", default="agy", help="Target harness (default: agy)")
    p_trans.add_argument("--json", action="store_true", help="Output JSON result")

    # lookup
    p_look = sub.add_parser("lookup", help="Lookup cross-harness syntax equivalents")
    p_look.add_argument("command", help="Command or intent to look up")
    p_look.add_argument("--json", action="store_true", help="Output JSON result")

    # predict
    p_pred = sub.add_parser("predict", help="Auto-complete predictions for an input prefix")
    p_pred.add_argument("prefix", help="Prefix to complete (e.g., /gr or /co)")
    p_pred.add_argument("--harness", default="agy", help="Target harness (default: agy)")
    p_pred.add_argument("--json", action="store_true", help="Output JSON result")

    # matrix / list
    p_list = sub.add_parser("matrix", aliases=["list"], help="Print complete cross-harness matrix")
    p_list.add_argument("--json", action="store_true", help="Output JSON matrix")

    # Default invocation with command string
    parser.add_argument("quick_cmd", nargs="?", default="", help="Quick command lookup or translation")
    parser.add_argument("--to", dest="quick_to", default="agy", help="Target harness for quick translation")

    args = parser.parse_args()

    # 1. Subcommand dispatch
    if args.subcommand == "translate":
        res, intent, src_h = translate_command(args.command, args.from_harness, args.to_harness)
        if args.json:
            print(json.dumps({
                "original": args.command,
                "translated": res,
                "intent": intent,
                "from_harness": src_h,
                "to_harness": args.to_harness
            }, indent=2))
        else:
            print(res)
        return

    if args.subcommand == "lookup":
        eq = lookup_equivalents(args.command)
        if not eq:
            print(f"Unknown command or intent: {args.command}", file=sys.stderr)
            sys.exit(1)
        if args.json:
            print(json.dumps(eq, indent=2))
        else:
            print(f"\n{BOLD}Canonical Intent:{RESET} {CYAN}{eq['intent']}{RESET} ({eq['description']})")
            print(f"{BOLD}Equivalent Commands:{RESET}")
            for h, syn in eq["harnesses"].items():
                print(f"  • {BOLD}{h:<10}{RESET} ──▶ {GREEN}{syn}{RESET}")
            print()
        return

    if args.subcommand == "predict":
        preds = predict_commands(args.prefix, args.harness)
        if args.json:
            print(json.dumps(preds, indent=2))
        else:
            for p in preds:
                print(f"{GREEN}{p['command']:<16}{RESET} {DIM}{p['description']}{RESET}")
        return

    if args.subcommand in ("matrix", "list"):
        if args.json:
            print(json.dumps(COMMAND_MATRIX, indent=2))
        else:
            print(format_matrix_table(use_color=sys.stdout.isatty()))
        return

    # 2. Quick command fallback: `slash-translator /grill --to=agy`
    if args.quick_cmd:
        res, intent, src_h = translate_command(args.quick_cmd, to_harness=args.quick_to)
        print(res)
        return

    # Default to matrix display if no args provided
    print(format_matrix_table(use_color=sys.stdout.isatty()))


if __name__ == "__main__":
    main()
