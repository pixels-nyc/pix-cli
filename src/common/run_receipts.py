#!/usr/bin/env python3
"""
run_receipts.py — Structured run receipts & smart replay plan builder for PiX OS.

Provides atomic JSON persistence for execution receipts across `spawn`, `tasks`,
`plan`, `work`, and `followup`, automatic failure classification (`quota`,
`tool_error`, `test_gate`, `timeout`, `human_gate`, `ok`, `unknown`), and a
replay builder that constructs recovery-aware spawn plans.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union


DEFAULT_RECEIPTS_DIR = Path.home() / ".local" / "state" / "pixos" / "receipts"
RECEIPTS_ENV_VAR = "PIXOS_RECEIPTS_DIR"

VALID_SOURCES = ("spawn", "tasks", "plan", "work", "followup")
VALID_FAILURE_CLASSES = (
    "quota",
    "tool_error",
    "test_gate",
    "timeout",
    "human_gate",
    "ok",
    "unknown",
)

_HARNESS_FALLBACK_ORDER = ("agy", "claude", "codex", "muse", "pi", "opencode")

_QUOTA_RE = re.compile(
    r"(?i)(?:\b429\b|rate[ _-]?limit|quota[ _-]?exceeded|insufficient[ _-]?quota|"
    r"too many requests|credit balance|usage limit|capacity exhausted|"
    r"overloaded_error|quota exhausted|billing limit|out of quota)"
)
_HUMAN_GATE_RE = re.compile(
    r"(?i)(?:approval required|awaiting approval|human[ _-]?gate|"
    r"manual confirmation|waiting for user|interactive prompt|"
    r"confirm \[y/n\]|press enter to continue|blocked on human|"
    r"permission denied by user|requires human approval)"
)
_TIMEOUT_RE = re.compile(
    r"(?i)(?:timed[ _-]?out|\btimeout\b|deadline exceeded|\betimedout\b|"
    r"sigalrm|max duration exceeded|exit code 124|killed after \d+s)"
)
_TEST_GATE_RE = re.compile(
    r"(?i)(?:assertionerror|short test summary info|\d+ failed|"
    r"tests? failed|failed \(failures=|failed \(errors=|"
    r"gate[-_ ]failed|error collecting|cargo test.*failed|"
    r"lint failed|ruff.*found \d+ error|mypy.*found \d+ error|"
    r"typecheck failed|compilation failed|build failed)"
)
_TOOL_ERROR_RE = re.compile(
    r"(?i)(?:command not found|no such file or directory|"
    r"modulenotfounderror|importerror|permissionerror|filenotfounderror|"
    r"tool[ _-]?error|tool call failed|mcp error|connection refused|"
    r"broken pipe|traceback \(most recent call last\)|syntaxerror|"
    r"index\.lock|unable to create|ssh: connect to host)"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_receipt_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"rcpt-{stamp}-{uuid.uuid4().hex[:8]}"


def _safe_receipt_id(receipt_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", str(receipt_id or "").strip())
    cleaned = cleaned.lstrip(".")
    if not cleaned:
        raise ValueError("receipt_id must be non-empty")
    return cleaned


def resolve_receipts_dir(receipts_dir: Optional[Union[str, Path]] = None) -> Path:
    if receipts_dir is not None:
        return Path(receipts_dir).expanduser()
    env_dir = os.environ.get(RECEIPTS_ENV_VAR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_RECEIPTS_DIR


def receipt_path(
    receipt_id: str,
    receipts_dir: Optional[Union[str, Path]] = None,
) -> Path:
    safe_id = _safe_receipt_id(receipt_id)
    return resolve_receipts_dir(receipts_dir) / f"{safe_id}.json"


@dataclass
class RunReceipt:
    receipt_id: str
    created_at: str
    source: str = "spawn"  # spawn|tasks|plan|work|followup
    task_id: Optional[int] = None
    job_id: Optional[int] = None
    session_name: str = ""
    harness: str = ""
    account: str = ""
    hat: str = ""
    target_node: str = "local"
    wt_slug: str = ""
    base_sha: str = ""
    prompt: str = ""
    attachments: List[str] = field(default_factory=list)
    diffstat: str = ""
    pane_tail: str = ""
    rc: int = 0
    status: str = "ok"
    failure_class: str = "ok"
    error_summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "created_at": self.created_at,
            "source": self.source,
            "task_id": self.task_id,
            "job_id": self.job_id,
            "session_name": self.session_name,
            "harness": self.harness,
            "account": self.account,
            "hat": self.hat,
            "target_node": self.target_node,
            "wt_slug": self.wt_slug,
            "base_sha": self.base_sha,
            "prompt": self.prompt,
            "attachments": list(self.attachments),
            "diffstat": self.diffstat,
            "pane_tail": self.pane_tail,
            "rc": self.rc,
            "status": self.status,
            "failure_class": self.failure_class,
            "error_summary": self.error_summary,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunReceipt":
        raw_task = data.get("task_id")
        raw_job = data.get("job_id")
        raw_rc = data.get("rc", 0)
        return cls(
            receipt_id=str(data.get("receipt_id") or _new_receipt_id()),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            source=str(data.get("source") or "spawn"),
            task_id=int(raw_task) if raw_task is not None and raw_task != "" else None,
            job_id=int(raw_job) if raw_job is not None and raw_job != "" else None,
            session_name=str(data.get("session_name") or ""),
            harness=str(data.get("harness") or ""),
            account=str(data.get("account") or ""),
            hat=str(data.get("hat") or ""),
            target_node=str(data.get("target_node") or "local"),
            wt_slug=str(data.get("wt_slug") or ""),
            base_sha=str(data.get("base_sha") or ""),
            prompt=str(data.get("prompt") or ""),
            attachments=[str(a) for a in (data.get("attachments") or [])],
            diffstat=str(data.get("diffstat") or ""),
            pane_tail=str(data.get("pane_tail") or ""),
            rc=int(raw_rc) if raw_rc is not None else 0,
            status=str(data.get("status") or ("ok" if (raw_rc or 0) == 0 else "failed")),
            failure_class=str(data.get("failure_class") or "ok"),
            error_summary=str(data.get("error_summary") or ""),
        )


def classify_failure(stderr: str = "", pane_tail: str = "", rc: int = 0) -> str:
    """Classify a run outcome into quota|tool_error|test_gate|timeout|human_gate|ok|unknown."""
    combined = "\n".join(part for part in (str(stderr or ""), str(pane_tail or "")) if part)
    code = 0 if rc is None else int(rc)

    if code == 0 and not combined.strip():
        return "ok"

    if combined:
        if _QUOTA_RE.search(combined):
            return "quota"
        if _HUMAN_GATE_RE.search(combined):
            return "human_gate"
        if code == 124 or _TIMEOUT_RE.search(combined):
            return "timeout"
        if _TEST_GATE_RE.search(combined):
            return "test_gate"
        if _TOOL_ERROR_RE.search(combined):
            return "tool_error"

    if code == 124:
        return "timeout"
    if code == 0:
        return "ok"
    return "unknown"


def _derive_error_summary(stderr: str = "", pane_tail: str = "", rc: int = 0) -> str:
    for blob in (stderr, pane_tail):
        lines = [ln.strip() for ln in str(blob or "").splitlines() if ln.strip()]
        if lines:
            return lines[-1][:240]
    return f"exit code {rc}" if rc else ""


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    encoded = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise


def write_receipt(
    receipt: Optional[RunReceipt] = None,
    *,
    receipts_dir: Optional[Union[str, Path]] = None,
    receipt_id: Optional[str] = None,
    created_at: Optional[str] = None,
    source: str = "spawn",
    task_id: Optional[int] = None,
    job_id: Optional[int] = None,
    session_name: str = "",
    harness: str = "",
    account: str = "",
    hat: str = "",
    target_node: str = "local",
    wt_slug: str = "",
    base_sha: str = "",
    prompt: str = "",
    attachments: Optional[List[str]] = None,
    diffstat: str = "",
    pane_tail: str = "",
    stderr: str = "",
    rc: int = 0,
    status: Optional[str] = None,
    failure_class: Optional[str] = None,
    error_summary: Optional[str] = None,
) -> RunReceipt:
    """Persist a RunReceipt atomically (temp + fsync + os.replace) and return it."""
    if receipt is not None:
        rec = receipt
        if not rec.receipt_id:
            rec.receipt_id = _new_receipt_id()
        if not rec.created_at:
            rec.created_at = _utc_now_iso()
        if not rec.failure_class:
            rec.failure_class = classify_failure(stderr=stderr, pane_tail=rec.pane_tail, rc=rec.rc)
        if not rec.status:
            rec.status = "ok" if (rec.rc == 0 and rec.failure_class == "ok") else "failed"
        if rec.status != "ok" and not rec.error_summary:
            rec.error_summary = _derive_error_summary(stderr=stderr, pane_tail=rec.pane_tail, rc=rec.rc)
    else:
        eff_class = failure_class or classify_failure(stderr=stderr, pane_tail=pane_tail, rc=rc)
        eff_status = status or ("ok" if (rc == 0 and eff_class == "ok") else "failed")
        eff_summary = (
            error_summary
            if error_summary is not None
            else ("" if eff_status == "ok" else _derive_error_summary(stderr=stderr, pane_tail=pane_tail, rc=rc))
        )
        rec = RunReceipt(
            receipt_id=_safe_receipt_id(receipt_id) if receipt_id else _new_receipt_id(),
            created_at=created_at or _utc_now_iso(),
            source=source if source in VALID_SOURCES else str(source or "spawn"),
            task_id=task_id,
            job_id=job_id,
            session_name=session_name,
            harness=harness,
            account=account,
            hat=hat,
            target_node=target_node or "local",
            wt_slug=wt_slug,
            base_sha=base_sha,
            prompt=prompt,
            attachments=list(attachments or []),
            diffstat=diffstat,
            pane_tail=pane_tail,
            rc=int(rc),
            status=eff_status,
            failure_class=eff_class,
            error_summary=eff_summary,
        )

    rec.receipt_id = _safe_receipt_id(rec.receipt_id)
    target = receipt_path(rec.receipt_id, receipts_dir=receipts_dir)
    _atomic_write_json(target, rec.to_dict())
    return rec


def load_receipt(
    receipt_id: str,
    receipts_dir: Optional[Union[str, Path]] = None,
) -> Optional[RunReceipt]:
    """Load a RunReceipt by ID from disk; returns None if missing or unreadable."""
    try:
        path = receipt_path(receipt_id, receipts_dir=receipts_dir)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return RunReceipt.from_dict(raw)
    except Exception:
        return None


def _is_failed_receipt(rec: RunReceipt) -> bool:
    return (
        rec.rc != 0
        or rec.status.lower() not in ("ok", "done", "completed", "success")
        or rec.failure_class != "ok"
    )


def list_receipts(
    limit: int = 30,
    task_id: Optional[int] = None,
    failed_only: bool = False,
    receipts_dir: Optional[Union[str, Path]] = None,
) -> List[RunReceipt]:
    """List persisted receipts sorted newest-first, with optional task_id and failed_only filters."""
    root = resolve_receipts_dir(receipts_dir)
    if not root.is_dir():
        return []
    entries: List[tuple[str, float, RunReceipt]] = []
    for p in root.glob("*.json"):
        if p.name.startswith("."):
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                continue
            rec = RunReceipt.from_dict(raw)
        except Exception:
            continue
        if task_id is not None and rec.task_id != int(task_id):
            continue
        if failed_only and not _is_failed_receipt(rec):
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0.0
        entries.append((rec.created_at, mtime, rec))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    cap = max(0, int(limit)) if limit is not None else len(entries)
    return [rec for _, _, rec in entries[:cap]]


def _alternate_harness(current: str) -> str:
    cur = (current or "").strip().lower()
    for cand in _HARNESS_FALLBACK_ORDER:
        if cand != cur:
            return cand
    return "claude"


def build_replay_plan(
    receipt: RunReceipt,
    override_harness: Optional[str] = None,
    override_hat: Optional[str] = None,
    override_account: Optional[str] = None,
    append_error: bool = True,
) -> Dict[str, Any]:
    """Build a replay spawn plan dict from a RunReceipt with failure-aware recovery defaults."""
    fclass = receipt.failure_class or classify_failure(
        stderr=receipt.error_summary,
        pane_tail=receipt.pane_tail,
        rc=receipt.rc,
    )

    harness = receipt.harness or "agy"
    hat = receipt.hat or "developer"
    account = receipt.account or ""
    auto_mode = True
    rotate_account = False
    timeout_multiplier = 1.0
    recovery_action = "retry"
    recovery_suggestion = "Replay run with original parameters."

    if fclass == "quota":
        rotate_account = override_account is None
        if override_account is None:
            account = ""
        alt = _alternate_harness(harness)
        recovery_action = "failover_account"
        recovery_suggestion = (
            f"Quota/rate-limit hit on {harness}"
            + (f" ({receipt.account})" if receipt.account else "")
            + f": rotate account or failover harness to '{alt}'."
        )
    elif fclass == "test_gate":
        recovery_action = "fix_tests"
        recovery_suggestion = (
            "Test/lint gate failed: replay in existing worktree with failure output attached to fix regressions."
        )
    elif fclass == "timeout":
        timeout_multiplier = 2.0
        recovery_action = "extend_timeout"
        recovery_suggestion = (
            "Run timed out: replay with 2x timeout budget or narrower prompt scope."
        )
    elif fclass == "human_gate":
        auto_mode = False
        recovery_action = "interactive_review"
        recovery_suggestion = (
            "Run paused at human gate: replay in interactive mode (auto_mode=False) for manual confirmation."
        )
    elif fclass == "tool_error":
        recovery_action = "check_environment"
        recovery_suggestion = (
            "Tool/environment error detected: verify CLI binaries, locks, and paths before replaying."
        )
    elif fclass == "unknown" and _is_failed_receipt(receipt):
        recovery_action = "inspect_and_retry"
        recovery_suggestion = (
            "Unclassified failure: inspect attached error/pane tail and retry."
        )

    if override_harness is not None:
        harness = override_harness
    if override_hat is not None:
        hat = override_hat
    if override_account is not None:
        account = override_account
        rotate_account = False

    base_prompt = str(receipt.prompt or "")
    prompt = base_prompt
    if append_error and _is_failed_receipt(receipt) and "[REPLAY CONTEXT" not in base_prompt:
        ctx_lines = [
            f"[REPLAY CONTEXT from receipt {receipt.receipt_id}]",
            f"failure_class={fclass} rc={receipt.rc} status={receipt.status}",
        ]
        if receipt.error_summary:
            ctx_lines.append(f"error_summary={receipt.error_summary[:300]}")
        if receipt.pane_tail:
            tail_lines = [ln for ln in receipt.pane_tail.splitlines() if ln.strip()][-8:]
            if tail_lines:
                ctx_lines.append("pane_tail:\n" + "\n".join(tail_lines)[:800])
        ctx_lines.append(f"recovery_hint={recovery_suggestion}")
        ctx_block = "\n".join(ctx_lines)
        prompt = f"{base_prompt}\n\n{ctx_block}" if base_prompt else ctx_block

    plan: Dict[str, Any] = {
        "prompt": prompt,
        "effective_prompt": prompt,
        "harness": harness,
        "hat": hat,
        "account": account,
        "target_node": receipt.target_node or "local",
        "wt_slug": receipt.wt_slug,
        "task_id": receipt.task_id,
        "attachments": list(receipt.attachments),
        "base_sha": receipt.base_sha,
        "auto_mode": auto_mode,
        "source": receipt.source,
        "replay_of": receipt.receipt_id,
        "failure_class": fclass,
        "recovery_action": recovery_action,
        "recovery_suggestion": recovery_suggestion,
        "suggested_harness": _alternate_harness(receipt.harness) if fclass == "quota" else harness,
        "rotate_account": rotate_account,
        "timeout_multiplier": timeout_multiplier,
    }
    return plan
