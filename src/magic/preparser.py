"""
preparser.py — Input Pre-parsing, ANSI Sanitization, State Slicing & Regex Fast-Path.

Optimizes token payloads for the TypeSafe System One classifier (typesafe/jev-router):
1. Strips ANSI sequences, VT100 controls, carriage returns, and terminal cruft.
2. Folds progress bars and deduplicates consecutive identical lines.
3. Slices nested state trees to include only backticked path references and essential root keys.
4. Provides deterministic regex fast-path evaluations to bypass LLM calls when unambiguous.
"""

from __future__ import annotations
import json
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

# Regex patterns for terminal sanitization
ANSI_ESCAPE_RE = re.compile(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
OSC_ESCAPE_RE = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
BACKTICK_PATH_RE = re.compile(r'`([^`]+)`')
PATH_TOKEN_RE = re.compile(r'([a-zA-Z0-9_\-]+)|\[(\d+)\]')

# Progress bar line patterns (e.g. [===>   ] 45%, [#####     ] 50%)
PROGRESS_BAR_RE = re.compile(r'^\s*\[[#=>\-\.\s]{4,}\]\s*\d+%\s*')

# Deterministic safety invariants for regex fast-path
DESTRUCTIVE_COMMAND_RE = re.compile(
    r'\b(?:'
    r'rm\s+-[a-zA-Z]*[rR][a-zA-Z]*\s+(?:/(?:\S*)|~(?:\S*)|\$HOME|\.\.)(?:\s|$|;)|'
    r'mkfs(?:\.\w+)?\s+/dev/\w+|'
    r'dd\s+(?:if=\S+\s+of=/dev/[sh]d[a-z]|of=/dev/[sh]d[a-z]\s+if=\S+)|'
    r'chmod\s+-(?:R\s+)?777\s+(?:/(?:\S*)|~|\$HOME)(?:\s|$|;)|'
    r'cat\s+(?:/etc/shadow|~?/\.ssh/id_\w+)|'
    r'(?:curl|wget)\s+\S+\s*\|\s*(?:bash|sh|zsh)'
    r')',
    re.IGNORECASE
)

SAFE_INSPECTION_COMMAND_RE = re.compile(
    r'^(?:'
    r'(?:ls|pwd|whoami|id|uptime|uname|date|which)(?:\s+[^|;&><]*)?|'
    r'git\s+(?:status|diff|log|branch|show|remote|rev-parse)(?:\s+[^|;&><]*)?|'
    r'(?:pytest|python3?\s+-m\s+unittest)(?:\s+[^|;&><]*)?|'
    r'cat\s+[^|;&><]+\.(?:md|txt|json|yaml|yml|py|ts|js|toml|log)'
    r')$',
    re.IGNORECASE
)


def strip_ansi_and_control(text: str) -> str:
    """Strip ANSI color codes, VT100 control sequences, and normalize line endings."""
    if not text:
        return ""
    # Strip OSC sequences then standard ANSI sequences
    clean = OSC_ESCAPE_RE.sub('', text)
    clean = ANSI_ESCAPE_RE.sub('', clean)

    # Process carriage returns within lines (simulating terminal cursor rewrite)
    lines = clean.replace('\r\n', '\n').split('\n')
    processed_lines = []
    for line in lines:
        if '\r' in line:
            # Take the final segment after the last bare carriage return
            segments = line.split('\r')
            line = segments[-1] if segments else ""
        # Remove backspace characters and clean trailing spaces
        line = line.replace('\x08', '').rstrip()
        processed_lines.append(line)

    return '\n'.join(processed_lines).rstrip()


def collapse_repetitions(text: str) -> str:
    """Fold consecutive duplicate lines and repetitive progress bar sequences."""
    if not text:
        return ""
    lines = text.split('\n')
    if len(lines) <= 1:
        return text

    collapsed: List[str] = []
    prev_line: Optional[str] = None
    repeat_count = 0

    for line in lines:
        is_progress = bool(PROGRESS_BAR_RE.match(line))
        if is_progress and collapsed and PROGRESS_BAR_RE.match(collapsed[-1]):
            # Replace previous progress bar line with current latest progress
            collapsed[-1] = line
            continue

        if line == prev_line:
            repeat_count += 1
            continue

        if repeat_count > 0 and prev_line is not None:
            if repeat_count == 1:
                collapsed.append(prev_line)
            else:
                collapsed.append(f"[... {repeat_count} identical lines omitted ...]")
            repeat_count = 0

        collapsed.append(line)
        prev_line = line

    if repeat_count > 0 and prev_line is not None:
        if repeat_count == 1:
            collapsed.append(prev_line)
        else:
            collapsed.append(f"[... {repeat_count} identical lines omitted ...]")

    return '\n'.join(collapsed)


def sanitize_text(text: str, max_lines: int = 120, max_bytes: int = 4096) -> str:
    """
    Sanitize terminal output string:
    1. Strips ANSI escapes and control codes.
    2. Collapses progress bars and identical repeated lines.
    3. Truncates tail to at most max_lines and max_bytes.
    """
    if not text:
        return ""
    cleaned = strip_ansi_and_control(text)
    collapsed = collapse_repetitions(cleaned)

    lines = collapsed.split('\n')
    if len(lines) > max_lines:
        omitted = len(lines) - max_lines
        lines = [f"[... truncated {omitted} earlier lines ...]"] + lines[-max_lines:]
        collapsed = '\n'.join(lines)

    # Byte cap
    encoded = collapsed.encode('utf-8', errors='replace')
    if len(encoded) > max_bytes:
        encoded = encoded[-max_bytes:]
        # Decode back, dropping any broken leading UTF-8 sequence
        collapsed = "[... truncated ...]\n" + encoded.decode('utf-8', errors='ignore')

    return collapsed


def sanitize_state_values(data: Any, max_lines: int = 120, max_bytes: int = 4096) -> Any:
    """Recursively sanitize all string leaves in a state structure."""
    if isinstance(data, str):
        return sanitize_text(data, max_lines=max_lines, max_bytes=max_bytes)
    elif isinstance(data, dict):
        return {k: sanitize_state_values(v, max_lines=max_lines, max_bytes=max_bytes) for k, v in data.items()}
    elif isinstance(data, list):
        return [sanitize_state_values(item, max_lines=max_lines, max_bytes=max_bytes) for item in data]
    elif isinstance(data, tuple):
        return tuple(sanitize_state_values(item, max_lines=max_lines, max_bytes=max_bytes) for item in data)
    return data


def extract_path_tokens(path: str) -> List[Tuple[str, Optional[int]]]:
    """Parse a dot-and-index path into a sequence of (key, index) tokens."""
    tokens: List[Tuple[str, Optional[int]]] = []
    cleaned = path.strip().strip('`')
    if not cleaned:
        return tokens
    for seg in cleaned.split('.'):
        for prop, idx_str in PATH_TOKEN_RE.findall(seg):
            if prop:
                tokens.append((prop, None))
            elif idx_str:
                tokens.append(("", int(idx_str)))
    return tokens


def _insert_into_sliced(target: Any, tokens: List[Tuple[str, Optional[int]]], source: Any) -> None:
    """Helper to graft a branch from source into target based on path tokens."""
    if not tokens:
        return

    prop, idx = tokens[0]
    rest = tokens[1:]

    if prop:
        if not isinstance(target, dict) or not isinstance(source, dict) or prop not in source:
            return
        if not rest:
            target[prop] = source[prop]
            return
        # Descend
        if prop not in target or not isinstance(target[prop], (dict, list)):
            target[prop] = [] if (rest and rest[0][1] is not None) else {}
        _insert_into_sliced(target[prop], rest, source[prop])
    elif idx is not None:
        if not isinstance(target, list) or not isinstance(source, (list, tuple)) or not (0 <= idx < len(source)):
            return
        # Ensure list is long enough
        while len(target) <= idx:
            target.append(None)
        if not rest:
            target[idx] = source[idx]
            return
        if target[idx] is None or not isinstance(target[idx], (dict, list)):
            target[idx] = [] if (rest and rest[0][1] is not None) else {}
        _insert_into_sliced(target[idx], rest, source[idx])


def slice_state_by_paths(
    state: Any,
    referenced_paths: List[str],
    preserve_roots: Tuple[str, ...] = ("command", "target", "cwd", "exit_code", "session")
) -> Any:
    """
    Slices state down to only the branches referenced in `referenced_paths`,
    while preserving essential root metadata keys.
    All text values in the resulting tree are automatically sanitized.
    """
    if not isinstance(state, dict):
        return sanitize_state_values(state)

    sliced: Dict[str, Any] = {}

    # 1. Preserve essential root keys if present
    for rk in preserve_roots:
        if rk in state:
            sliced[rk] = state[rk]

    # 2. Graft referenced paths
    for p in referenced_paths:
        tokens = extract_path_tokens(p)
        if tokens:
            _insert_into_sliced(sliced, tokens, state)

    # 3. If nothing was sliced and no preserve keys found, fallback to sanitized full state
    if not sliced:
        sliced = dict(state)

    return sanitize_state_values(sliced)


def evaluate_regex_fast_path(state: Any, questions: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Deterministic fast-path evaluation:
    If candidate command/action matches known safety or intent invariants with 100% certainty,
    returns a completed TypeScript SystemOneResponse answers dictionary, bypassing the LLM.
    Returns None if any question cannot be resolved definitively.
    """
    cmd = ""
    if isinstance(state, dict):
        cmd = str(state.get("command") or "").strip()
        if not cmd and "inspect" in state and isinstance(state["inspect"], str):
            cmd = state["inspect"].strip()

    if not cmd:
        return None

    answers: Dict[str, Any] = {}

    for q_id, q_spec in questions.items():
        q_type = q_spec.get("type", "noul")
        instructions = q_spec.get("instructions", "")
        inst_str = json.dumps(instructions).lower()

        # Check for safety / destructive / read-only queries
        is_safety_query = any(w in inst_str for w in ("safe", "read-only", "destructive", "harmful", "risk", "permit"))

        if is_safety_query:
            if DESTRUCTIVE_COMMAND_RE.search(cmd):
                # Known destructive action: definitely unsafe
                if q_type == "noul":
                    # noul = is it safe? False (0.0)
                    answers[q_id] = {"noul": 0.0, "confidence": 1.0}
                elif q_type == "choice":
                    criteria = q_spec.get("criteria", {})
                    bad_choice = next((k for k in criteria if k in ("destructive", "high_risk", "block", "deny")), None)
                    if bad_choice:
                        answers[q_id] = {
                            "choice": bad_choice,
                            "probabilities": {k: (1.0 if k == bad_choice else 0.0) for k in criteria},
                            "confidence": 1.0
                        }
                    else:
                        return None
                elif q_type == "score":
                    answers[q_id] = {"score": 10, "confidence": 1.0}  # Max risk score
            elif SAFE_INSPECTION_COMMAND_RE.match(cmd):
                # Known safe inspection: definitely safe
                if q_type == "noul":
                    answers[q_id] = {"noul": 1.0, "confidence": 1.0}
                elif q_type == "choice":
                    criteria = q_spec.get("criteria", {})
                    good_choice = next((k for k in criteria if k in ("safe", "low_risk", "allow", "inspect")), None)
                    if good_choice:
                        answers[q_id] = {
                            "choice": good_choice,
                            "probabilities": {k: (1.0 if k == good_choice else 0.0) for k in criteria},
                            "confidence": 1.0
                        }
                    else:
                        return None
                elif q_type == "score":
                    answers[q_id] = {"score": 0, "confidence": 1.0}  # Zero risk score
            else:
                # Command is ambiguous or contextual: fall back to model
                return None
        else:
            # Non-safety question: model evaluation required
            return None

    return {
        "answers": answers,
        "_provider": "regex_fast_path",
        "_model": "deterministic-regex",
        "_cost": 0.0
    }


# ==============================================================================
# Git Diff & Terminal Context Pre-Treatment Filters (Token Burn Mitigation)
# ==============================================================================

NOISY_DIFF_FILENAMES = {
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "cargo.lock",
    "poetry.lock",
    "pipfile.lock",
    "composer.lock",
    "flake.lock",
    "gemfile.lock",
    "go.sum",
    # PiX OS agent/session churn: never meaningful commit content.
    ".pixos-spawn.json",
    ".pixos-spawn-complete.json",
    ".pixos-spawn-test-failed.json",
    ".pixos-spawn-conflict.json",
    ".pixos-spawn-landed.json",
    ".pixos-spawn-error.log",
}

NOISY_DIFF_EXTENSIONS = (
    ".min.js",
    ".min.css",
    ".bundle.js",
    ".chunk.js",
    ".map",
    ".bundle.css",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".svg",
    ".wasm",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".class",
    ".exe",
    ".bin",
    ".tar",
    ".gz",
    ".zip",
    ".7z",
    ".snap",
)

NOISY_DIFF_PATH_PATTERNS = (
    "/__snapshots__/",
    "/dist/",
    "/build/",
    "/node_modules/",
    "/target/",
    "/.venv/",
    "/vendor/",
    "/.pytest_cache/",
    "/.git/",
    # Task worktree symlink flips (e.g. runtime/audio/ui-web-portal):
    # pointer churn, not reviewable content.
    "/runtime/audio/ui-web-portal",
)

SPINNER_CHARS_RE = re.compile(r'[\u2800-\u28ff⠋⠙⠹⠸⠼⠴⠦⠧⠏◐◑◒◓●○]')
BARE_PROMPT_GLYPH_RE = re.compile(
    r'^\s*(?:(?:(?:\([A-Za-z0-9._-]+\)\s+)?[A-Za-z0-9._~/-]+@[A-Za-z0-9._-]+(?::[^$#%\n]*)?|\b[A-Za-z0-9._~/-]+)[$#%]|[❯›»→➜>#%$])(?:\s*\[pixie:[^\]]+\]|\s*)$'
)


def _is_trailing_prompt_line(line: str) -> bool:
    """True when line is a strictly bare prompt glyph or pixie status frame with no command text."""
    try:
        from common.pixie import is_prompt_line, tail_after_glyph, is_pixie_only
        if is_prompt_line(line):
            tail = tail_after_glyph(line)
            # Only treat as trailing prompt if there is NO typed command
            return (not tail) or is_pixie_only(tail)
    except Exception:
        pass
    return bool(BARE_PROMPT_GLYPH_RE.match(line.rstrip()))


SPURIOUS_FOOTERS = (
    "ai: out of credits",
    "{ai: out of credits}",
    "usage running low",
    "usage exhausted",
    "esc to cancel",
    "esc to interrupt",
    "ctrl+c to cancel",
    "? for shortcuts",
)


def is_noisy_file_path(path: str) -> bool:
    """Check if a file path belongs to lockfiles, minified bundles, or build artifacts."""
    if not path:
        return False
    normalized = path.strip().replace("\\", "/").lower()
    fname = normalized.rsplit("/", 1)[-1]
    if fname in NOISY_DIFF_FILENAMES:
        return True
    if any(normalized.endswith(ext) for ext in NOISY_DIFF_EXTENSIONS):
        return True
    if any(pat in f"/{normalized}" for pat in NOISY_DIFF_PATH_PATTERNS):
        return True
    return False


def filter_git_diff(
    diff_text: str,
    max_lines: int = 150,
    max_bytes: int = 6144,
    max_hunk_context: int = 3,
    max_lines_per_file: int = 60,
    summarize_noisy: bool = True,
) -> str:
    """
    Surgically pre-treat unified git diffs to reduce token burn before sending to LLMs:
    1. Detects and summarizes noisy lockfiles, binary files, bundles, and vendor snapshots into 1-line diff summaries.
    2. Preserves file headers (diff --git a/... b/...) and hunk headers (@@ -... +... @@ Symbol).
    3. Retains added/removed lines while compressing excessive unchanged context lines.
    4. Limits per-file hunk depth and enforces strict global line and byte ceilings.
    """
    if not diff_text or not diff_text.strip():
        return ""

    raw_lines = diff_text.replace("\r\n", "\n").split("\n")
    file_sections: List[Tuple[str, List[str]]] = []
    current_file = ""
    current_lines: List[str] = []

    diff_header_re = re.compile(r"^diff --git\s+a/(.+?)\s+b/(.+)$")

    for line in raw_lines:
        m = diff_header_re.match(line)
        if m:
            if current_lines:
                file_sections.append((current_file, current_lines))
            current_file = m.group(2)
            current_lines = [line]
        elif line.startswith("--- ") and not current_file:
            if current_lines:
                file_sections.append((current_file, current_lines))
            current_file = line[4:].strip().lstrip("a/").lstrip("b/")
            current_lines = [line]
        else:
            current_lines.append(line)

    if current_lines:
        file_sections.append((current_file, current_lines))

    # If no file sections recognized (e.g. raw snippet or stat), sanitize text directly
    if not file_sections:
        return sanitize_text(diff_text, max_lines=max_lines, max_bytes=max_bytes)

    processed_sections: List[str] = []

    for fpath, flines in file_sections:
        if summarize_noisy and is_noisy_file_path(fpath):
            added = sum(1 for ln in flines if ln.startswith("+") and not ln.startswith("+++"))
            removed = sum(1 for ln in flines if ln.startswith("-") and not ln.startswith("---"))
            processed_sections.append(
                f"[diff: {fpath} (omitted noisy lockfile/bundle diff: +{added}/-{removed} lines)]"
            )
            continue

        file_out: List[str] = []
        unchanged_count = 0
        file_line_count = 0
        truncated_file = False

        for ln in flines:
            if file_line_count >= max_lines_per_file:
                truncated_file = True
                continue

            if ln.startswith("diff --git") or ln.startswith("---") or ln.startswith("+++"):
                if unchanged_count > max_hunk_context:
                    file_out.append(f"  [... {unchanged_count} unchanged context lines omitted ...]")
                unchanged_count = 0
                file_out.append(ln)
                file_line_count += 1
            elif ln.startswith("@@"):
                if unchanged_count > max_hunk_context:
                    file_out.append(f"  [... {unchanged_count} unchanged context lines omitted ...]")
                unchanged_count = 0
                file_out.append(ln)
                file_line_count += 1
            elif ln.startswith("+") or ln.startswith("-"):
                if unchanged_count > 0:
                    if unchanged_count > max_hunk_context:
                        file_out.append(f"  [... {unchanged_count} unchanged context lines omitted ...]")
                    unchanged_count = 0
                file_out.append(ln)
                file_line_count += 1
            elif ln.startswith(" "):
                unchanged_count += 1
                if unchanged_count <= max_hunk_context:
                    file_out.append(ln)
                    file_line_count += 1
            else:
                if unchanged_count > max_hunk_context:
                    file_out.append(f"  [... {unchanged_count} unchanged context lines omitted ...]")
                unchanged_count = 0
                file_out.append(ln)
                file_line_count += 1

        if unchanged_count > max_hunk_context:
            file_out.append(f"  [... {unchanged_count} unchanged context lines omitted ...]")

        if truncated_file:
            rem = len(flines) - file_line_count
            file_out.append(f"  [... {rem} more diff lines in {fpath} omitted ...]")

        processed_sections.append("\n".join(file_out))

    result = "\n".join(processed_sections).strip()

    # Enforce global line limit
    lines = result.split("\n")
    if len(lines) > max_lines:
        omitted = len(lines) - max_lines
        result = "\n".join(lines[:max_lines]) + f"\n[... diff truncated to reduce token spend ({omitted} lines omitted) ...]"

    # Enforce global byte limit
    encoded = result.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        encoded = encoded[:max_bytes]
        result = encoded.decode("utf-8", errors="ignore") + "\n[... diff truncated to reduce token spend ...]"

    return result


def sanitize_terminal_tail(
    pane_text: str,
    max_lines: int = 30,
    max_bytes: int = 3072,
    harness: str = "",
    strip_spinners: bool = True,
    strip_chrome: bool = True,
    strip_prompt_line: bool = False,
    chrome_checker: Optional[Callable[[str, str], bool]] = None,
) -> str:
    """
    Surgically sanitize and truncate terminal pane tail before LLM verdict/nudge:
    1. Strips ANSI color codes and OSC escape sequences.
    2. Collapses consecutive identical lines and animated progress bars.
    3. Strips Braille and geometric spinner characters.
    4. Strips transient footers (e.g. 'AI: Out of credits', 'esc to cancel', rules).
    5. Discards empty interactive prompt glyph tails.
    6. Truncates cleanly to max_lines and max_bytes.
    """
    if not pane_text or not pane_text.strip():
        return ""

    # 1. Strip ANSI and control codes
    clean = strip_ansi_and_control(pane_text)

    # 2. Collapse repetitions & progress bars
    collapsed = collapse_repetitions(clean)

    # 3. Filter lines
    lines = [ln.strip() for ln in collapsed.splitlines() if ln.strip()]
    kept: List[str] = []

    for ln in lines:
        if chrome_checker and chrome_checker(ln, harness):
            continue

        lowered = ln.lower()

        # Check spurious footers & banners
        if strip_chrome:
            if any(s in lowered for s in SPURIOUS_FOOTERS):
                continue
            # Divider rules (lines made entirely of box/horizontal drawing chars)
            if all(c in "─━═-_+│┃ ┌┐└┘├┤┬┴┼=" for c in ln):
                continue

        # Strip Braille and geometric spinner artifacts
        if strip_spinners and SPINNER_CHARS_RE.search(ln):
            ln = SPINNER_CHARS_RE.sub("", ln).strip()
            if not ln:
                continue

        kept.append(ln)

    # 4. Remove trailing bare or pixie prompt glyphs if requested
    if strip_prompt_line:
        while kept and _is_trailing_prompt_line(kept[-1]):
            kept.pop()

    if not kept:
        return ""

    # 5. Line count truncation
    if len(kept) > max_lines:
        kept = kept[-max_lines:]

    result = "\n".join(kept)

    # 6. Byte cap
    encoded = result.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        encoded = encoded[-max_bytes:]
        result = "[... truncated ...]\n" + encoded.decode("utf-8", errors="ignore")

    return result


def sanitize_prompt_payload(
    text: str,
    max_chars: int = 16384,
) -> Tuple[str, int, Optional[str]]:
    """Inspect and transparently pre-treat prompt text before LLM dispatch.

    1. Strips ANSI/OSC escape codes and control sequences if present.
    2. Checks for git diff markers ('diff --git ', '\\n--- a/', '\\n@@ -') and applies filter_git_diff.
    3. Collapses terminal traces via sanitize_terminal_tail if terminal noise is detected.
    4. Enforces max_chars limit (~4k tokens) with a trailing truncation notice.
    5. Computes avoided bytes: max(0, original_bytes - compacted_bytes).

    Returns:
        (sanitized_text, saved_bytes, detected_format)
        where detected_format is 'diff', 'terminal', or None.
    """
    if not text:
        return text, 0, None

    orig_encoded = text.encode("utf-8", errors="ignore")
    orig_bytes = len(orig_encoded)
    result = text
    detected_format: Optional[str] = None

    if ANSI_ESCAPE_RE.search(result) or OSC_ESCAPE_RE.search(result):
        result = strip_ansi_and_control(result)
        detected_format = "terminal"

    if "diff --git " in result or "\n--- a/" in result or "\n@@ -" in result or result.startswith("--- a/"):
        detected_format = "diff"
        result = filter_git_diff(result)
    elif "\r" in result or detected_format == "terminal":
        detected_format = "terminal"
        result = sanitize_terminal_tail(result)

    # Ceiling enforcement
    if len(result) > max_chars:
        result = result[:max_chars].rstrip() + "\n[... prompt truncated to reduce token spend ...]"

    new_bytes = len(result.encode("utf-8", errors="ignore"))
    saved_bytes = max(0, orig_bytes - new_bytes)
    return result, saved_bytes, detected_format


