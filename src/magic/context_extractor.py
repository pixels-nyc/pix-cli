#!/usr/bin/env python3
"""Unified Context Extractor for Agent Holdup Supervision.

Extracts terminal pane screen buffer and recent session transcript events
to feed rich, structured context into fast 2nd-opinion classifiers (TypeSafe System One / OpenRouter).
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Shared tmux choke point: capture must read the session the injector
# would write. The resolver lives in auto/ (sibling package); ensure the
# CLI src root is importable, mirroring system_one. Absence degrades to
# the legacy default-socket path below, never to an import crash.
_SRC_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)
try:
    from auto.drivers.tmux import resolve_tmux_target, tmux_cmd
except ImportError:
    resolve_tmux_target = None
    tmux_cmd = None

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from terminal output."""
    return ANSI_ESCAPE_RE.sub("", text)


def capture_tmux_pane(session_name: str, tail_lines: int = 30) -> Tuple[bool, str]:
    """
    Captures recent visible text from a tmux session's active pane.
    Returns (is_alive, buffer_text).

    Socket resolution goes through auto's shared choke point so capture
    reads the session the injector would write; sessions unknown to the
    agent sockets (e.g. default-socket scratch sessions) fall back to
    the legacy bare-tmux path.
    """
    if not session_name or not shutil.which("tmux"):
        return False, ""

    if resolve_tmux_target is not None and tmux_cmd is not None:
        try:
            resolved = resolve_tmux_target(session_name, strict=True)
        except Exception:
            resolved = None
        if resolved is not None:
            sock, sess = resolved
            try:
                if tmux_cmd(sock, ["has-session", "-t", sess]).returncode != 0:
                    return False, ""
                res = tmux_cmd(sock, ["capture-pane", "-p", "-t", sess,
                                      "-S", f"-{tail_lines}"])
                if res.returncode == 0:
                    return True, strip_ansi(res.stdout).strip()
            except Exception:
                pass
            return False, ""

    try:
        # Liveness probe first (fails fast if session is missing), then
        # capture pane text.
        probe = subprocess.run(
            ["tmux", "has-session", "-t", session_name],
            capture_output=True,
            text=True,
            timeout=2.0
        )
        if probe.returncode != 0:
            return False, ""
        res = subprocess.run(
            ["tmux", "capture-pane", "-p", "-t", session_name, "-S", f"-{tail_lines}"],
            capture_output=True,
            text=True,
            timeout=2.0
        )
        if res.returncode == 0:
            cleaned = strip_ansi(res.stdout).strip()
            return True, cleaned
    except Exception:
        pass

    return False, ""


def capture_gate_buffer(ref: str, tail_lines: int = 25,
                        socket_hint: Optional[str] = None) -> Tuple[bool, str]:
    """(is_alive, buffer) for one watcher surface ref.

    `kitty:<id>` reads via the unified surface capture (kitty window ids
    repeat per instance, so the RC socket hint is required for exact
    routing); tmux refs (`sock/session` verbatim or bare legacy names,
    optionally qualified by a socket hint) via the tmux choke point.
    Never raises; doubt means (False, "").
    """
    if not ref:
        return False, ""
    if ref.startswith("kitty:"):
        try:
            from auto.surface import capture_pane_unified
        except ImportError:
            try:
                from src.auto.surface import capture_pane_unified
            except ImportError:
                return False, ""
        try:
            buf = (capture_pane_unified(ref, lines=tail_lines,
                                        socket_override=socket_hint) or "").strip()
        except Exception:
            return False, ""
        return (True, buf) if buf else (False, "")
    if socket_hint and "/" not in ref:
        ref = f"{socket_hint}/{ref}"
    try:
        return capture_tmux_pane(ref, tail_lines=tail_lines)
    except Exception:
        return False, ""


def find_session_transcript(session_name: str) -> Optional[Path]:
    """Finds the transcript JSONL or text file for a given session name."""
    if not session_name:
        return None

    # Search known transcript locations
    home = Path.home()
    candidates = [
        home / ".local" / "share" / "transcript" / "mirrors" / f"{session_name}.jsonl",
        home / ".auto" / "transcripts" / f"{session_name}.jsonl",
        home / ".local" / "share" / "muse" / "sessions" / f"{session_name}.jsonl",
    ]

    for p in candidates:
        if p.exists() and p.is_file():
            return p

    # Fuzzy match in transcript mirrors
    mirrors_dir = home / ".local" / "share" / "transcript" / "mirrors"
    if mirrors_dir.exists():
        matches = list(mirrors_dir.glob(f"*{session_name}*.jsonl"))
        if matches:
            return matches[0]

    return None


def extract_recent_transcript_steps(transcript_path: Optional[Path], max_steps: int = 5) -> List[Dict[str, Any]]:
    """Reads the last N steps or tool events from a transcript JSONL."""
    if not transcript_path or not transcript_path.exists():
        return []

    steps: List[Dict[str, Any]] = []
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                # Normalize step item
                step_record = {
                    "step": item.get("step_index", len(steps) + 1),
                    "type": item.get("type", "unknown"),
                    "content": str(item.get("content", ""))[:200],
                }
                if "tool_calls" in item and item["tool_calls"]:
                    tc = item["tool_calls"][0]
                    step_record["tool"] = tc.get("name", "") if isinstance(tc, dict) else str(tc)
                steps.append(step_record)
                if len(steps) >= max_steps:
                    break
            except Exception:
                continue

        steps.reverse()
    except Exception:
        pass

    return steps


def extract_gate_context(
    session_name: str,
    gate_summary: str = "",
    gate_body: str = "",
    command: str = "",
    cwd: str = "",
    tail_lines: int = 25,
    max_steps: int = 5,
    socket_hint: Optional[str] = None
) -> Dict[str, Any]:
    """
    Builds a unified, strongly-typed state object combining the gate prompt,
    the live tmux terminal buffer, and the recent transcript events.
    """
    is_alive, pane_buf = capture_gate_buffer(
        session_name, tail_lines=tail_lines, socket_hint=socket_hint)
    transcript_file = find_session_transcript(session_name)
    recent_steps = extract_recent_transcript_steps(transcript_file, max_steps=max_steps)

    lines = [ln.strip() for ln in pane_buf.splitlines() if ln.strip()]
    last_line = lines[-1] if lines else ""

    state = {
        "gate": {
            "summary": gate_summary or "Approval Gate Prompt",
            "body": gate_body or "",
            "command": command or "",
            "cwd": cwd or os.getcwd(),
            "session": session_name or ""
        },
        "terminal": {
            "is_alive": is_alive,
            "pane_buffer": pane_buf,
            "last_line": last_line,
            "line_count": len(lines)
        },
        "history": {
            "recent_actions": recent_steps,
            "action_count": len(recent_steps),
            "transcript_source": str(transcript_file) if transcript_file else "none"
        }
    }
    return state


# ----------------------------------------------------------------------
# Four-Tier Role Attribution & Regex Pre-Parsing Compactor
# ----------------------------------------------------------------------

FILE_PATH_RE = re.compile(r"(?:[a-zA-Z0-9_\-./]+/[a-zA-Z0-9_\-./]+\.[a-zA-Z0-9]{1,8})")
ERROR_PATTERN_RE = re.compile(
    r"(?:AssertionError|Exception|Error|FAILED|fatal:)\s*:?\s*([^\n]{5,160})",
    re.IGNORECASE
)


def categorize_transcript_role(event: Dict[str, Any]) -> str:
    """
    Normalizes transcript event into one of four distinct roles:
    - user_directive: human prompts, constraints, approvals
    - agent_synthesis: model reasoning, plans, proposed tool calls
    - tool_execution: command stdout, stderr, tool returns
    - auto_facilitation: gates, supervisor decisions, automated approvals
    """
    ev_type = str(event.get("type", "")).lower()
    source = str(event.get("source", "")).lower()
    role = str(event.get("role", "")).lower()

    if ev_type in ("user_input", "user") or role == "user" or "user_explicit" in source:
        return "user_directive"
    elif ev_type in ("tool_output", "tool") or source == "tool" or role == "tool":
        return "tool_execution"
    elif ev_type in ("gate", "approval", "supervisor", "auto_facilitation") or "supervisor" in source:
        return "auto_facilitation"
    elif ev_type in ("planner_response", "assistant", "agent") or role == "assistant":
        return "agent_synthesis"

    # Default fallback
    if "tool_calls" in event and event["tool_calls"]:
        return "agent_synthesis"
    return "agent_synthesis"


def extract_file_references(text: str, tool_args: Optional[Dict[str, Any]] = None) -> List[str]:
    """Extracts unique file paths from text and tool arguments using fast regex pre-parsing."""
    files = set()
    if tool_args and isinstance(tool_args, dict):
        for k in ("TargetFile", "AbsolutePath", "path", "file", "target", "filename"):
            val = tool_args.get(k)
            if isinstance(val, str) and "." in val:
                files.add(val.strip())

    if text:
        matches = FILE_PATH_RE.findall(text)
        for m in matches:
            # Filter obvious non-files
            if not m.startswith("http:") and not m.startswith("https:"):
                files.add(m.strip())

    return sorted(list(files))


def extract_errors_from_text(text: str) -> List[str]:
    """Extracts concise error and exception one-liners using regex pre-parsing."""
    if not text:
        return []
    matches = ERROR_PATTERN_RE.findall(text)
    cleaned = []
    for m in matches:
        s = m.strip()
        if s and s not in cleaned:
            cleaned.append(s[:140])
    return cleaned


def compact_transcript_state(
    session_name: str,
    gate_info: Optional[Dict[str, Any]] = None,
    max_turns: int = 4,
    max_files: int = 6,
    max_errors: int = 3,
    socket_hint: Optional[str] = None
) -> Dict[str, Any]:
    """
    Builds a strictly token-minimized CompactedTranscriptState payload conforming
    to TypeSafe System One schema and sub-300 token budget.

    Schema:
      task: { initial_prompt, latest_directive }
      context: { modified_files, active_errors, touched_tools }
      trace: { recent_turns, pending_action }
      gate: { summary, command, prompt, session }
    """
    is_alive, pane_buf = capture_gate_buffer(
        session_name, tail_lines=25, socket_hint=socket_hint)
    transcript_file = find_session_transcript(session_name)

    raw_events: List[Dict[str, Any]] = []
    if transcript_file and transcript_file.exists():
        try:
            with open(transcript_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            raw_events.append(json.loads(line))
                        except Exception:
                            pass
        except Exception:
            pass

    # Fallback to central SQLite transcript index
    if not raw_events:
        sqlite_path = Path.home() / ".local" / "share" / "transcript" / "index.sqlite"
        if sqlite_path.exists():
            try:
                import sqlite3
                conn = sqlite3.connect(str(sqlite_path))
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id, title FROM sessions WHERE id=? OR id LIKE ? LIMIT 1",
                    (session_name, f"%{session_name}%")
                )
                row = cursor.fetchone()
                if row:
                    sid, title = row
                    cursor.execute(
                        "SELECT seq, role, text, tool FROM messages WHERE session_id=? ORDER BY seq",
                        (sid,)
                    )
                    for seq, role, text, tool in cursor.fetchall():
                        raw_events.append({
                            "step_index": seq,
                            "type": role or ("tool" if tool else "agent"),
                            "role": role,
                            "content": text or tool or "",
                            "tool_calls": [{"name": tool}] if tool else []
                        })
                conn.close()
            except Exception:
                pass

    # 1. Regex Pre-Parsing Across Entire Event History
    initial_prompt = ""
    latest_directive = ""
    modified_files = set()
    active_errors = set()
    touched_tools = set()
    attributed_turns: List[Dict[str, Any]] = []
    pending_action = None

    for ev in raw_events:
        role = categorize_transcript_role(ev)
        content = str(ev.get("content", ""))

        # Track tools
        if "tool_calls" in ev and ev["tool_calls"]:
            for tc in ev["tool_calls"]:
                if isinstance(tc, dict):
                    t_name = tc.get("name") or tc.get("tool") or ""
                    if t_name:
                        touched_tools.add(t_name)
                    # Extract files from tool arguments
                    t_args = tc.get("arguments") or tc.get("args") or {}
                    for f in extract_file_references("", t_args):
                        modified_files.add(f)
                    pending_action = {"name": t_name, "arguments": t_args}

        # Track user directives
        if role == "user_directive":
            if not initial_prompt:
                initial_prompt = content.strip()
            latest_directive = content.strip()

        # Regex match files and errors
        for f in extract_file_references(content):
            modified_files.add(f)
        for err in extract_errors_from_text(content):
            active_errors.add(err)

        # Condense content strictly to <= 160 characters
        clipped_content = content.strip()
        if len(clipped_content) > 160:
            clipped_content = clipped_content[:157] + "..."

        attributed_turns.append({
            "role": role,
            "content": clipped_content
        })

    # Also parse pane buffer for errors and files
    if pane_buf:
        for f in extract_file_references(pane_buf):
            modified_files.add(f)
        for err in extract_errors_from_text(pane_buf):
            active_errors.add(err)

    # Fallback directives if empty
    if not initial_prompt:
        initial_prompt = latest_directive or (gate_info.get("summary") if gate_info else "Agent task session")
    if not latest_directive:
        latest_directive = initial_prompt

    # Rolling window of recent turns
    recent_turns = attributed_turns[-max_turns:] if attributed_turns else []
    if not recent_turns and pane_buf:
        # Fallback to recent lines of terminal pane
        last_lines = [l.strip() for l in pane_buf.splitlines() if l.strip()][-max_turns:]
        for ln in last_lines:
            recent_turns.append({
                "role": "tool_execution",
                "content": ln[:160]
            })

    gate_payload = None
    if gate_info:
        gate_payload = {
            "summary": gate_info.get("summary", ""),
            "command": gate_info.get("command", ""),
            "prompt": gate_info.get("prompt", "[y/N]"),
            "session": session_name
        }

    raw_count = len(raw_events)
    compact_count = len(recent_turns)
    reduction = round(1.0 - (compact_count / max(raw_count, 1)), 2)

    return {
        "session": session_name,
        "task": {
            "initial_prompt": initial_prompt[:200],
            "latest_directive": latest_directive[:200]
        },
        "context": {
            "modified_files": sorted(list(modified_files))[:max_files],
            "active_errors": sorted(list(active_errors))[:max_errors],
            "touched_tools": sorted(list(touched_tools))[:6]
        },
        "trace": {
            "recent_turns": recent_turns,
            "pending_action": pending_action
        },
        "gate": gate_payload,
        "provenance": {
            "session": session_name,
            "raw_events": raw_count,
            "compacted_turns": compact_count,
            "token_reduction_ratio": reduction
        }
    }

