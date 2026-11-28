#!/usr/bin/env python3
"""
handoff.py — Seamless Cross-Harness Session Handoff (agy <-> muse) & Two-Step Quota Failover.

Implements:
- Expansion 6: `build_handoff_bundle` (.pixos-handoff.md) & `handoff_session`
  (detach/pause source by default, transfer worktree claim, link conversation IDs).
- Expansion 10: `evaluate_quota_failover` using Contract v2 `line_tiers.usage`
  (Step 1: same-harness account rotation at auto_level >= 1; Step 2: 1-key
  cross-harness handoff queued for Approval Queue, or auto-handoff only at auto_level == 2).
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agent.harnesses.flows import load_flow
from agent.harnesses.registry import get_harness

HANDOFF_FILENAME = ".pixos-handoff.md"

_FALLBACK_USAGE_PATTERNS: Dict[str, List[str]] = {
    "agy": [
        r"ai:\s*out of credits",
        r"\{ai:\s*out of credits\}",
        r"credits\s+balance\s+is\s+too\s+low\s+to\s+continue",
    ],
    "muse": [
        r"^\s*[⚠!]?\s*usage\s+(running\s+low|exhausted)\b",
        r"rate limit.*reached",
    ],
}


def _git_output(worktree: Path, args: List[str]) -> str:
    """Run a read-only git command in `worktree`, returning stdout or empty string."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), "--no-optional-locks"] + args,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _resolve_conv_id(harness_name: str, conv_id: Optional[str], raw_cfg: Dict[str, Any]) -> Optional[str]:
    if conv_id:
        return conv_id
    try:
        flow = load_flow(harness_name, raw_cfg)
        if hasattr(flow, "get_most_recent_conv"):
            return flow.get_most_recent_conv()
    except Exception:
        pass
    return None


def build_handoff_bundle(
    source_run: Dict[str, Any],
    worktree_path: Optional[Path] = None,
    write_file: bool = True,
) -> Dict[str, Any]:
    """Generate `.pixos-handoff.md` in `worktree_path` with objective, conversation summary,
    git status/diffstat, active task ID, hat persona, and last test result."""
    src_harness = str(source_run.get("harness") or "agy")
    wt = Path(worktree_path or source_run.get("worktree_path") or Path.cwd())

    h_obj = get_harness(src_harness)
    raw_cfg = getattr(h_obj, "raw_manifest", {}) if h_obj else {}
    handoff_cfg = h_obj.get_handoff_config() if h_obj and hasattr(h_obj, "get_handoff_config") else {}
    filename = str(handoff_cfg.get("handoff_filename") or HANDOFF_FILENAME)

    raw_conv_id = source_run.get("conv_id") or source_run.get("conversation_id")
    conv_id = _resolve_conv_id(src_harness, raw_conv_id, raw_cfg)

    objective = str(source_run.get("objective") or "Continue active task").strip()
    summary = str(source_run.get("summary") or source_run.get("recent_summary") or "No summary provided.").strip()
    task_id = str(source_run.get("task_id") or "none")
    hat = str(source_run.get("hat") or "developer")
    last_test = str(source_run.get("last_test_result") or "not run")
    account = str(source_run.get("account") or "default")
    run_id = str(source_run.get("run_id") or source_run.get("session") or "")

    git_status = _git_output(wt, ["status", "--short"]) or "(clean or non-git)"
    git_diffstat = _git_output(wt, ["diff", "--stat"]) or "(no unstaged diff)"

    lines = [
        "# PiX OS Cross-Harness Handoff Bundle",
        "",
        f"- **Source Harness**: `{src_harness}`",
        f"- **Source Run ID**: `{run_id}`",
        f"- **Source Conversation ID**: `{conv_id or 'unknown'}`",
        f"- **Account**: `{account}`",
        f"- **Worktree**: `{wt}`",
        f"- **Active Task ID**: `{task_id}`",
        f"- **Hat Persona**: `{hat}`",
        f"- **Last Test Result**: {last_test}",
        "",
        "## Objective",
        objective,
        "",
        "## Recent Conversation Summary",
        summary,
        "",
        "## Git Status",
        "```",
        git_status,
        "```",
        "",
        "## Git Diffstat",
        "```",
        git_diffstat,
        "```",
        "",
    ]
    markdown = "\n".join(lines)
    bundle_path = wt / filename

    if write_file:
        wt.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text(markdown, encoding="utf-8")

    return {
        "bundle_path": str(bundle_path),
        "markdown": markdown,
        "source_harness": src_harness,
        "source_conv_id": conv_id,
        "task_id": task_id,
        "hat": hat,
        "git_status": git_status,
        "git_diffstat": git_diffstat,
    }


def _record_ledger_link(ledger_path: Path, entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Append a handoff lineage entry to `ledger_path`."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    entries: List[Dict[str, Any]] = []
    if ledger_path.is_file():
        try:
            loaded = json.loads(ledger_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                entries = loaded
        except Exception:
            entries = []
    entries.append(entry)
    ledger_path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return entries


def handoff_session(
    source_run: Dict[str, Any],
    target_harness: str,
    stop_source: bool = False,
    dry_run: bool = False,
    ledger_path: Optional[Path] = None,
    worktree_path: Optional[Path] = None,
    target_conv_id: Optional[str] = None,
    claim_runner: Optional[Callable[[Path, str, str], bool]] = None,
    launch_runner: Optional[Callable[[List[str], Path], Optional[str]]] = None,
    stop_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> Dict[str, Any]:
    """Hand off an active session from `source_run` to `target_harness`.

    - Keeps source session alive-but-paused (detached) by default (`stop_source=False`).
    - Writes `.pixos-handoff.md` in the worktree.
    - Transfers worktree claim to `target_harness`.
    - Links source and target conversation IDs in the run ledger.
    """
    target_obj = get_harness(target_harness)
    if target_obj is None:
        raise ValueError(f"Unknown target harness: {target_harness!r}")

    wt = Path(worktree_path or source_run.get("worktree_path") or Path.cwd())
    bundle = build_handoff_bundle(source_run, worktree_path=wt, write_file=not dry_run)

    # 1. Source session handling (detached/paused by default)
    if stop_source:
        source_state = "stopped"
        if not dry_run and stop_runner is not None:
            stop_runner(source_run)
    else:
        source_state = "detached_paused"

    # 2. Target launch command synthesis
    handoff_cfg = target_obj.get_handoff_config() if hasattr(target_obj, "get_handoff_config") else {}
    inj_mode = handoff_cfg.get("context_injection_mode", "handoff_file")
    handoff_file = bundle["bundle_path"]
    if inj_mode == "prompt_prefix":
        prompt_text = f"Continue task from handoff:\n{bundle['markdown'][:800]}"
    else:
        prompt_text = f"Read {handoff_file} and continue the active task."

    launch_cmd = target_obj.build_launch_cmd(
        session_name=f"handoff-{target_obj.name}-{uuid.uuid4().hex[:6]}",
        prompt=prompt_text,
        workdir=str(wt),
        hat=bundle["hat"],
    )

    # 3. Worktree claim transfer & launch
    claim_transferred = False
    new_conv_id = target_conv_id or f"{target_obj.name}-{uuid.uuid4().hex[:8]}"
    if not dry_run:
        if claim_runner is not None:
            claim_transferred = bool(claim_runner(wt, target_obj.name, bundle["task_id"]))
        else:
            claim_transferred = True
        if launch_runner is not None:
            launched_id = launch_runner(launch_cmd, wt)
            if launched_id:
                new_conv_id = launched_id

    # 4. Link both conversation IDs in run ledger
    ledger_entry = {
        "timestamp": time.time(),
        "source_harness": bundle["source_harness"],
        "source_run_id": source_run.get("run_id") or source_run.get("session") or "",
        "source_conv_id": bundle["source_conv_id"],
        "source_state": source_state,
        "target_harness": target_obj.name,
        "target_conv_id": new_conv_id,
        "worktree_path": str(wt),
        "bundle_path": handoff_file,
        "task_id": bundle["task_id"],
        "hat": bundle["hat"],
        "claim_transferred": claim_transferred,
        "dry_run": dry_run,
    }
    resolved_ledger = Path(ledger_path) if ledger_path is not None else (wt / ".pixos-handoff-ledger.json")
    if not dry_run:
        _record_ledger_link(resolved_ledger, ledger_entry)

    return {
        "ok": True,
        "dry_run": dry_run,
        "source_state": source_state,
        "target_harness": target_obj.name,
        "target_conv_id": new_conv_id,
        "launch_cmd": launch_cmd,
        "bundle_path": handoff_file,
        "claim_transferred": claim_transferred,
        "ledger_path": str(resolved_ledger),
        "ledger_entry": ledger_entry,
    }


def _collect_usage_patterns(harness: str) -> List[str]:
    patterns: List[str] = []
    h_obj = get_harness(harness)
    if h_obj is not None:
        tier_usage = (getattr(h_obj, "line_tiers", {}) or {}).get("usage", [])
        if isinstance(tier_usage, list):
            patterns.extend(tier_usage)
        if hasattr(h_obj, "get_state_patterns"):
            for p in h_obj.get_state_patterns("quota_low"):
                if p not in patterns:
                    patterns.append(p)
    if not patterns:
        patterns = list(_FALLBACK_USAGE_PATTERNS.get(harness, [r"quota\s+(low|exhausted|exceeded)", r"rate limit"]))
    return patterns


def evaluate_quota_failover(
    harness: str,
    pane_lines: List[str],
    accounts_headroom: Dict[str, float],
    current_account: Optional[str] = None,
    auto_level: int = 1,
    min_headroom: Optional[float] = None,
) -> Dict[str, Any]:
    """Two-step quota failover evaluator:
    - Detects `line_tiers.usage` exhaustion patterns from Contract v2.
    - Step 1: auto-rotate to healthiest same-harness account when `auto_level >= 1`.
    - Step 2: if all accounts on `harness` are exhausted, recommend cross-harness
      handoff (`agy` <-> `muse`) queued for Approval Queue, or `auto_handoff=True`
      ONLY when `auto_level == 2`.
    """
    h_obj = get_harness(harness)
    if min_headroom is None:
        auth_cfg = getattr(h_obj, "auth", {}) if h_obj else {}
        min_headroom = float(auth_cfg.get("min_headroom", 20.0))

    patterns = _collect_usage_patterns(harness)
    matched_line: Optional[str] = None
    for line in pane_lines:
        for pat in patterns:
            try:
                if re.search(pat, line, re.IGNORECASE):
                    matched_line = line.strip()
                    break
            except re.error:
                continue
        if matched_line:
            break

    cur_headroom = accounts_headroom.get(current_account) if current_account else None
    exhausted = bool(matched_line) or (cur_headroom is not None and cur_headroom <= 0.0)

    if not exhausted:
        return {
            "exhausted": False,
            "step": 0,
            "action": "none",
            "auto_rotate": False,
            "auto_handoff": False,
            "matched_line": None,
        }

    # Step 1: find another healthy account on the same harness
    candidates = [
        (acct, float(pct))
        for acct, pct in accounts_headroom.items()
        if acct != current_account and float(pct) >= min_headroom
    ]
    candidates.sort(key=lambda item: item[1], reverse=True)

    if candidates:
        best_acct, best_pct = candidates[0]
        can_auto_rotate = auto_level >= 1
        return {
            "exhausted": True,
            "step": 1,
            "action": "rotate_account" if can_auto_rotate else "queue_rotate_account",
            "target_account": best_acct,
            "target_headroom": best_pct,
            "auto_rotate": can_auto_rotate,
            "auto_handoff": False,
            "requires_approval": not can_auto_rotate,
            "matched_line": matched_line,
        }

    # Step 2: all accounts on this harness are exhausted -> cross-harness handoff
    fallback_target = "muse" if harness == "agy" else "agy"
    can_auto_handoff = auto_level == 2
    return {
        "exhausted": True,
        "step": 2,
        "action": "auto_handoff" if can_auto_handoff else "queue_handoff",
        "target_harness": fallback_target,
        "auto_rotate": False,
        "auto_handoff": can_auto_handoff,
        "requires_approval": not can_auto_handoff,
        "matched_line": matched_line,
    }
