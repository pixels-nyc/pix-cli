#!/usr/bin/env python3
"""dispatch_preflight.py — Shared Preflight & Quota Health Foundation for PiX OS.

Provides fast, deterministic dispatch preflight checks, smart account failover,
compact quota health header strips, and multi-step swarm headroom warnings for
`spawn`, `tasks`, `plan`, `work`, and `followup`.

All probes are fast, never raise on missing subsystems, and accept injectable
`probe_hooks` for deterministic unit testing.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

CLI_SRC = Path(__file__).resolve().parent.parent
REPO_ROOT = CLI_SRC.parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

HARNESS_ALIASES: Dict[str, str] = {
    "antigravity": "agy",
    "claude-code": "claude",
    "muse-code": "muse",
    "opencode-tui": "opencode",
}

DEFAULT_STRIP_HARNESSES: Tuple[str, ...] = ("agy", "claude", "muse", "pi")

DEFAULT_MAX_CONCURRENCY = 6
DEFAULT_PCT_PER_STEP = 5.0

_EXHAUSTION_PHRASES: Tuple[str, ...] = (
    "exhaust",
    "0% ",
    "0.0%",
    "out of credit",
    "out of credits",
    "insufficient credits",
    "depleted",
    "quota exceeded",
)

_RATE_LIMIT_PHRASES: Tuple[str, ...] = (
    "rate limit",
    "rate-limit",
    "ratelimit",
    "429",
    "cooldown",
    "throttl",
)


@dataclass
class PreflightResult:
    """Structured outcome of `run_dispatch_preflight`."""

    ok: bool
    action: str  # "proceed" | "failover" | "park"
    resolved_harness: str
    resolved_account: Optional[str] = None
    warnings: List[str] = field(default_factory=list)
    block_reason: str = ""
    checks: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "action": self.action,
            "resolved_harness": self.resolved_harness,
            "resolved_account": self.resolved_account,
            "warnings": list(self.warnings),
            "block_reason": self.block_reason,
            "checks": dict(self.checks),
        }


# ---------------------------------------------------------------------------
# Normalization Helpers
# ---------------------------------------------------------------------------


def _normalize_harness(harness: Optional[str]) -> str:
    raw = (harness or "").strip().lower()
    if not raw:
        try:
            from common.defaults import managed_default_harness
            raw = (managed_default_harness() or "agy").strip().lower()
        except Exception:
            raw = "agy"
    return HARNESS_ALIASES.get(raw, raw)


def _normalize_node(target_node: Optional[str]) -> str:
    node = (target_node or "local").strip().lower()
    if not node or node in ("local", "localhost", "auto", "127.0.0.1"):
        return "local"
    try:
        local_host = socket.gethostname().split(".")[0].lower()
        if node == local_host:
            return "local"
    except Exception:
        pass
    return node


def _resolve_git_dir(repo_dir: Optional[str]) -> Optional[Path]:
    """Resolve the .git directory for a repo or linked worktree (read-only)."""
    base = Path(repo_dir) if repo_dir else REPO_ROOT
    git_entry = base / ".git"
    if git_entry.is_dir():
        return git_entry
    if git_entry.is_file():
        try:
            content = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if content.startswith("gitdir:"):
                target = content.split(":", 1)[1].strip()
                resolved = Path(target) if target.startswith("/") else (base / target).resolve()
                return resolved if resolved.is_dir() else None
        except OSError:
            return None
    return None


# ---------------------------------------------------------------------------
# Default Probes (Fast, Best-Effort, Read-Only)
# ---------------------------------------------------------------------------


def _default_check_binary(harness: str) -> Tuple[bool, Optional[str], str]:
    """Locate the executable for `harness` via registry + PATH."""
    bin_name = harness
    try:
        from agent.harnesses.registry import get_harness
        h_obj = get_harness(harness)
        if h_obj is not None:
            cand = getattr(h_obj, "binary", None)
            if isinstance(cand, str) and cand.strip():
                bin_name = cand.strip()
    except Exception:
        pass

    if os.path.isabs(bin_name):
        if os.path.isfile(bin_name) and os.access(bin_name, os.X_OK):
            return True, bin_name, f"found at {bin_name}"
        return False, None, f"binary '{bin_name}' not executable"

    found = shutil.which(bin_name)
    if found:
        return True, found, f"found at {found}"

    # Fallback: check in-tree cli/bin/<bin_name>
    local_bin = CLI_SRC.parent / "bin" / bin_name
    if local_bin.is_file() and os.access(str(local_bin), os.X_OK):
        return True, str(local_bin), f"found at {local_bin}"

    return False, None, f"binary '{bin_name}' not found in PATH"


def _default_check_remote(target_node: str) -> Tuple[bool, str]:
    """Fast reachability probe for a remote fleet node."""
    node_ip = ""
    try:
        from spawn.context import get_fleet_nodes
        nodes = get_fleet_nodes(refresh_cache=False)
        for n in nodes:
            if (getattr(n, "hostname", "") or "").strip().lower() == target_node:
                if getattr(n, "is_self", False):
                    return True, "local host"
                if getattr(n, "is_online", False):
                    return True, f"online ({getattr(n, 'ip', '') or target_node})"
                return False, f"fleet reports '{target_node}' offline"
            if getattr(n, "ip", "") == target_node:
                node_ip = target_node
    except Exception:
        pass

    # Fallback: fast TCP connect to SSH port (1.5s timeout)
    host = node_ip or target_node
    try:
        with socket.create_connection((host, 22), timeout=1.5):
            return True, f"ssh reachable at {host}:22"
    except OSError as exc:
        return False, f"unreachable ({exc.__class__.__name__})"


def _find_lock_holders(lock_path: Path) -> Tuple[List[int], List[int]]:
    """Inspect /proc for live processes holding open fds or flocks on `lock_path`."""
    fd_pids: List[int] = []
    flock_pids: List[int] = []
    try:
        target_real = os.path.realpath(str(lock_path))
        st = lock_path.stat()
        target_ino = st.st_ino
    except OSError:
        return fd_pids, flock_pids

    my_pid = os.getpid()
    seen_fd = set()
    for fd_entry in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            if os.path.realpath(fd_entry) == target_real:
                pid = int(fd_entry.split("/")[2])
                if pid != my_pid and pid not in seen_fd:
                    seen_fd.add(pid)
                    fd_pids.append(pid)
        except (OSError, ValueError, IndexError):
            continue

    # Check /proc/locks for flock/posix locks matching the inode
    try:
        locks_file = Path("/proc/locks")
        if locks_file.is_file():
            seen_fl = set()
            for line in locks_file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) < 6:
                    continue
                # Format: idx: TYPE ADVISORY/MANDATORY MODE PID DEV:DEV:INO START END
                try:
                    pid = int(parts[4])
                    dev_ino = parts[5].split(":")
                    ino = int(dev_ino[-1])
                except (ValueError, IndexError):
                    continue
                if ino == target_ino and pid != my_pid and pid not in seen_fl:
                    seen_fl.add(pid)
                    flock_pids.append(pid)
    except OSError:
        pass

    return fd_pids, flock_pids


def _default_check_locks(repo_dir: Optional[str]) -> Dict[str, Any]:
    """Check for active (non-holderless) repo locks (.git/index.lock, .git/pixos-vcs.lock)."""
    git_dir = _resolve_git_dir(repo_dir)
    if git_dir is None:
        return {
            "locked": False,
            "holderless": False,
            "lock_file": "",
            "pids": [],
            "detail": "no .git directory found",
        }

    for lock_name in ("index.lock", "pixos-vcs.lock"):
        lock_path = git_dir / lock_name
        if not lock_path.exists():
            continue
        fd_pids, flock_pids = _find_lock_holders(lock_path)
        holders = sorted(set(fd_pids) | set(flock_pids))
        if holders:
            pid_str = ", ".join(str(p) for p in holders[:4])
            return {
                "locked": True,
                "holderless": False,
                "lock_file": str(lock_path),
                "pids": holders,
                "detail": f"active lock {lock_name} held by PID {pid_str}",
            }
        # Lock file exists but has no live holders (orphaned/holderless)
        if lock_name == "index.lock":
            return {
                "locked": False,
                "holderless": True,
                "lock_file": str(lock_path),
                "pids": [],
                "detail": f"stale holderless {lock_name} (safe to reap with `git+ lock-trace --reap`)",
            }

    return {
        "locked": False,
        "holderless": False,
        "lock_file": "",
        "pids": [],
        "detail": "unlocked",
    }


def _load_quota_scores(harness: str, account_ids: Sequence[str]) -> Dict[str, Tuple[Optional[float], Optional[float]]]:
    """Return {account_id: (score, remaining_pct)} from quota_cycle (best-effort)."""
    if not account_ids:
        return {}
    qc = None
    try:
        import importlib
        qc = importlib.import_module("common.quota_cycle")
    except Exception:
        try:
            scripts_dir = str(REPO_ROOT / "system" / "configuration" / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import quota_cycle as qc  # type: ignore[no-redef]
        except Exception:
            qc = None

    if qc is None:
        return {}

    out: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
    try:
        windows_map: Dict[str, List[Dict[str, Any]]] = {}
        if harness == "agy" and hasattr(qc, "agy_windows"):
            windows_map = qc.agy_windows() or {}
        elif harness == "muse" and hasattr(qc, "muse_windows"):
            windows_map = qc.muse_windows() or {}

        for acc in account_ids:
            wins = windows_map.get(acc) or []
            rems = [float(w["remaining"]) for w in wins if isinstance(w.get("remaining"), (int, float))]
            rem_pct = min(rems) if rems else None
            out[acc] = (rem_pct, rem_pct)

        if hasattr(qc, "rank_holders"):
            for holder, score, _detail in qc.rank_holders(list(account_ids)):
                prev_score, prev_rem = out.get(holder, (None, None))
                sc = float(score) if isinstance(score, (int, float)) else prev_score
                rem = prev_rem if prev_rem is not None else sc
                out[holder] = (sc, rem)
    except Exception:
        pass
    return out


def _default_get_accounts(harness: str) -> List[Dict[str, Any]]:
    """Fetch prioritized accounts + quota health for `harness`."""
    try:
        from spawn.context import get_prioritized_accounts
        opts = get_prioritized_accounts(harness)
    except Exception:
        return []

    real_opts = [
        o for o in opts
        if getattr(o, "account_id", "") not in ("", "auto", "(auto-resolve / default)")
    ]
    if not real_opts:
        return []

    acct_ids = [o.account_id for o in real_opts]
    scores = _load_quota_scores(harness, acct_ids)

    entries: List[Dict[str, Any]] = []
    for o in real_opts:
        aid = o.account_id
        note = getattr(o, "annotation", "") or ""
        note_low = note.lower()
        score, rem_pct = scores.get(aid, (None, None))

        exhausted = any(p in note_low for p in _EXHAUSTION_PHRASES)
        rate_limited = any(p in note_low for p in _RATE_LIMIT_PHRASES)
        if rem_pct is not None and rem_pct <= 0.0:
            exhausted = True
        elif score is not None and score <= 0.0:
            exhausted = True

        is_active = "active" in [part.strip().lower() for part in note.split("·")]

        entries.append({
            "account_id": aid,
            "provider": getattr(o, "provider", ""),
            "remaining_pct": rem_pct,
            "score": score,
            "exhausted": exhausted,
            "rate_limited": rate_limited,
            "active": is_active,
            "recommended": bool(getattr(o, "is_recommended", False)),
            "annotation": note,
        })
    return entries


def _default_get_active_sessions() -> Dict[str, int]:
    """Query active session counts per harness from `common.run_ledger` (never raises)."""
    counts: Dict[str, int] = {}
    try:
        from common.run_ledger import group_runs
        grouped = group_runs("harness", include_dead=False)
        for h_name, stats in (grouped or {}).items():
            if not h_name or h_name == "unassigned":
                continue
            norm = HARNESS_ALIASES.get(h_name.strip().lower(), h_name.strip().lower())
            live = int(stats.get("live", 0) or 0)
            if live > 0:
                counts[norm] = counts.get(norm, 0) + live
    except Exception:
        pass
    return counts


# ---------------------------------------------------------------------------
# Account Health Evaluation
# ---------------------------------------------------------------------------


def _normalize_account_entry(raw: Any) -> Dict[str, Any]:
    """Accept dicts or dataclass/AccountOption objects and normalize fields."""
    if isinstance(raw, dict):
        d = dict(raw)
    else:
        d = {
            "account_id": getattr(raw, "account_id", str(raw)),
            "remaining_pct": getattr(raw, "remaining_pct", None),
            "score": getattr(raw, "score", None),
            "exhausted": getattr(raw, "exhausted", False),
            "rate_limited": getattr(raw, "rate_limited", False),
            "active": getattr(raw, "active", False),
            "recommended": getattr(raw, "is_recommended", False),
            "annotation": getattr(raw, "annotation", ""),
        }
    aid = str(d.get("account_id") or d.get("account") or "").strip()
    d["account_id"] = aid
    note_low = str(d.get("annotation") or "").lower()
    rem = d.get("remaining_pct")
    if rem is not None:
        try:
            rem = float(rem)
        except (TypeError, ValueError):
            rem = None
    d["remaining_pct"] = rem

    exhausted = bool(d.get("exhausted", False))
    rate_limited = bool(d.get("rate_limited", False))
    if not exhausted and any(p in note_low for p in _EXHAUSTION_PHRASES):
        exhausted = True
    if not rate_limited and any(p in note_low for p in _RATE_LIMIT_PHRASES):
        rate_limited = True
    if rem is not None and rem <= 0.0:
        exhausted = True

    d["exhausted"] = exhausted
    d["rate_limited"] = rate_limited
    d["healthy"] = not (exhausted or rate_limited)
    return d


def _fetch_accounts(harness: str, probe_hooks: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    hooks = probe_hooks or {}
    if callable(hooks.get("get_accounts")):
        raw_list = hooks["get_accounts"](harness) or []
    else:
        raw_list = _default_get_accounts(harness)

    normalized = [_normalize_account_entry(item) for item in raw_list]
    normalized = [a for a in normalized if a["account_id"] not in ("", "auto", "(auto-resolve / default)")]

    # Allow optional per-account quota override hook
    get_quota = hooks.get("get_quota")
    if callable(get_quota):
        for entry in normalized:
            q = get_quota(harness, entry["account_id"])
            if isinstance(q, dict):
                if "remaining_pct" in q and q["remaining_pct"] is not None:
                    entry["remaining_pct"] = float(q["remaining_pct"])
                if "exhausted" in q:
                    entry["exhausted"] = bool(q["exhausted"])
                if "rate_limited" in q:
                    entry["rate_limited"] = bool(q["rate_limited"])
                if entry["remaining_pct"] is not None and entry["remaining_pct"] <= 0.0:
                    entry["exhausted"] = True
                entry["healthy"] = not (entry["exhausted"] or entry["rate_limited"])
    return normalized


def _unhealthy_reason(entry: Dict[str, Any]) -> str:
    if entry.get("rate_limited") and entry.get("exhausted"):
        return "exhausted and rate-limited"
    if entry.get("rate_limited"):
        return "rate-limited"
    return "quota-exhausted"


# ---------------------------------------------------------------------------
# 1. Dispatch Preflight
# ---------------------------------------------------------------------------


def run_dispatch_preflight(
    harness: str,
    account: Optional[str] = None,
    target_node: str = "local",
    repo_dir: Optional[str] = None,
    check_remote: bool = True,
    check_locks: bool = True,
    probe_hooks: Optional[Dict[str, Any]] = None,
) -> PreflightResult:
    """Run fast pre-dispatch checks with smart account failover and hard-blocker parking.

    Args:
        harness: Requested harness name or alias (e.g. "agy", "claude", "muse").
        account: Requested pix account (or None / "auto" for active/prioritized).
        target_node: Target fleet node ("local" or remote hostname).
        repo_dir: Repository or worktree path for lock inspection.
        check_remote: Whether to probe remote node reachability when target_node != "local".
        check_locks: Whether to check for active git/VCS repo locks.
        probe_hooks: Optional dict of callables overriding probes for deterministic testing:
            - check_binary(harness) -> bool | (bool, path) | (bool, path, detail)
            - check_remote(node) -> bool | (bool, detail)
            - check_locks(repo_dir) -> dict(locked, holderless, lock_file, pids, detail)
            - get_accounts(harness) -> list[dict]
            - get_quota(harness, account) -> dict

    Returns:
        PreflightResult with ok, action ("proceed" | "failover" | "park"),
        resolved_harness, resolved_account, warnings, block_reason, and checks.
    """
    hooks = probe_hooks or {}
    resolved_harness = _normalize_harness(harness)
    norm_node = _normalize_node(target_node)
    req_account = (account or "").strip() or None
    if req_account == "auto":
        req_account = None

    warnings: List[str] = []
    blockers: List[str] = []
    checks: Dict[str, Any] = {}
    failover_used = False
    resolved_account: Optional[str] = req_account

    # 1. Binary check (hard blocker -> park)
    if callable(hooks.get("check_binary")):
        bin_res = hooks["check_binary"](resolved_harness)
        if isinstance(bin_res, tuple):
            if len(bin_res) >= 3:
                bin_ok, bin_path, bin_detail = bool(bin_res[0]), bin_res[1], str(bin_res[2])
            else:
                bin_ok, bin_path = bool(bin_res[0]), bin_res[1]
                bin_detail = f"found at {bin_path}" if bin_ok else f"binary for '{resolved_harness}' missing"
        else:
            bin_ok = bool(bin_res)
            bin_path = resolved_harness if bin_ok else None
            bin_detail = "ok" if bin_ok else f"binary for '{resolved_harness}' not found in PATH"
    else:
        bin_ok, bin_path, bin_detail = _default_check_binary(resolved_harness)

    checks["binary"] = {
        "ok": bin_ok,
        "harness": resolved_harness,
        "path": bin_path,
        "detail": bin_detail,
    }
    if not bin_ok:
        blockers.append(
            f"Harness '{resolved_harness}' binary missing ({bin_detail}); install or switch harness."
        )

    # 2. Remote node reachability check (hard blocker -> park)
    if check_remote and norm_node != "local":
        if callable(hooks.get("check_remote")):
            rem_res = hooks["check_remote"](norm_node)
            if isinstance(rem_res, tuple):
                rem_ok, rem_detail = bool(rem_res[0]), str(rem_res[1])
            else:
                rem_ok = bool(rem_res)
                rem_detail = "online" if rem_ok else f"node '{norm_node}' unreachable"
        else:
            rem_ok, rem_detail = _default_check_remote(norm_node)

        checks["remote"] = {
            "ok": rem_ok,
            "node": norm_node,
            "detail": rem_detail,
        }
        if not rem_ok:
            blockers.append(
                f"Remote node '{norm_node}' unreachable ({rem_detail}); check Tailscale/SSH or run locally."
            )
    else:
        checks["remote"] = {
            "ok": True,
            "node": norm_node,
            "skipped": norm_node == "local" or not check_remote,
            "detail": "local execution" if norm_node == "local" else "skipped",
        }

    # 3. Repo lock check (active non-holderless lock -> park; holderless -> warning)
    if check_locks:
        if callable(hooks.get("check_locks")):
            lock_info = hooks["check_locks"](repo_dir) or {}
        else:
            lock_info = _default_check_locks(repo_dir)

        is_locked = bool(lock_info.get("locked", False))
        is_holderless = bool(lock_info.get("holderless", False))
        lock_detail = str(lock_info.get("detail") or ("locked" if is_locked else "unlocked"))
        checks["locks"] = {
            "ok": not is_locked,
            "locked": is_locked,
            "holderless": is_holderless,
            "lock_file": str(lock_info.get("lock_file") or ""),
            "pids": list(lock_info.get("pids") or []),
            "detail": lock_detail,
        }
        if is_locked:
            blockers.append(
                f"Active repository lock ({lock_detail}); wait for holder or inspect with `git+ lock-trace`."
            )
        elif is_holderless:
            warnings.append(
                f"Stale holderless repo lock detected ({lock_detail})."
            )
    else:
        checks["locks"] = {"ok": True, "skipped": True, "detail": "skipped"}

    # 4. Account & quota health (smart failover or all-exhausted park)
    accounts = _fetch_accounts(resolved_harness, hooks)
    if not accounts:
        checks["quota"] = {
            "ok": True,
            "accounts_total": 0,
            "accounts_healthy": 0,
            "resolved_account": resolved_account,
            "failover": False,
            "detail": "no explicit pix accounts configured (auto-resolve)",
        }
    else:
        by_id = {a["account_id"]: a for a in accounts}
        healthy_accounts = [a for a in accounts if a["healthy"]]
        # Sort healthy candidates: known higher remaining_pct first, preserve priority order on ties
        healthy_ranked = sorted(
            healthy_accounts,
            key=lambda a: (a["remaining_pct"] is None, -(a["remaining_pct"] or 0.0)),
        )

        # Determine initial target account
        if req_account is not None:
            initial = by_id.get(req_account)
            initial_id = req_account
        else:
            active_entries = [a for a in accounts if a.get("active")]
            initial = active_entries[0] if active_entries else accounts[0]
            initial_id = initial["account_id"]

        if initial is not None and not initial["healthy"]:
            reason = _unhealthy_reason(initial)
            if healthy_ranked:
                chosen = healthy_ranked[0]
                resolved_account = chosen["account_id"]
                failover_used = True
                rem_val = chosen.get("remaining_pct")
                rem_str = f"{rem_val:.0f}% remaining" if rem_val is not None else "healthy"
                warnings.append(
                    f"Account '{initial_id}' for {resolved_harness} is {reason}; "
                    f"auto-switched to '{resolved_account}' ({rem_str})."
                )
                checks["quota"] = {
                    "ok": True,
                    "accounts_total": len(accounts),
                    "accounts_healthy": len(healthy_accounts),
                    "requested_account": initial_id,
                    "resolved_account": resolved_account,
                    "failover": True,
                    "detail": f"failover {initial_id} -> {resolved_account}",
                }
            else:
                all_names = ", ".join(a["account_id"] for a in accounts)
                blockers.append(
                    f"All accounts for '{resolved_harness}' are exhausted/rate-limited ({all_names}); "
                    f"wait for quota refresh or switch harness."
                )
                checks["quota"] = {
                    "ok": False,
                    "accounts_total": len(accounts),
                    "accounts_healthy": 0,
                    "requested_account": initial_id,
                    "resolved_account": None,
                    "failover": False,
                    "detail": f"all {len(accounts)} accounts exhausted",
                }
                resolved_account = None
        elif initial is not None and initial["healthy"]:
            resolved_account = initial["account_id"]
            rem_val = initial.get("remaining_pct")
            if rem_val is not None and rem_val < 15.0:
                warnings.append(
                    f"Account '{resolved_account}' for {resolved_harness} is low on quota ({rem_val:.0f}% remaining)."
                )
            checks["quota"] = {
                "ok": True,
                "accounts_total": len(accounts),
                "accounts_healthy": len(healthy_accounts),
                "requested_account": initial_id,
                "resolved_account": resolved_account,
                "failover": False,
                "detail": (
                    f"{resolved_account} ({rem_val:.0f}% remaining)"
                    if rem_val is not None
                    else f"{resolved_account} (ok)"
                ),
            }
        else:
            # Explicit account not in pix store; if all known accounts are healthy or unknown, proceed
            resolved_account = req_account
            checks["quota"] = {
                "ok": True,
                "accounts_total": len(accounts),
                "accounts_healthy": len(healthy_accounts),
                "requested_account": req_account,
                "resolved_account": resolved_account,
                "failover": False,
                "detail": f"custom account '{req_account}' (not in pix store)",
            }

    if blockers:
        return PreflightResult(
            ok=False,
            action="park",
            resolved_harness=resolved_harness,
            resolved_account=resolved_account,
            warnings=warnings,
            block_reason="; ".join(blockers),
            checks=checks,
        )

    return PreflightResult(
        ok=True,
        action="failover" if failover_used else "proceed",
        resolved_harness=resolved_harness,
        resolved_account=resolved_account,
        warnings=warnings,
        block_reason="",
        checks=checks,
    )


# ---------------------------------------------------------------------------
# 2. Quota Health Header Strip
# ---------------------------------------------------------------------------


def _status_and_icon(
    remaining_pct: Optional[float],
    all_exhausted: bool,
) -> Tuple[str, str]:
    if all_exhausted or (remaining_pct is not None and remaining_pct <= 0.0):
        return "exhausted", "○"
    if remaining_pct is None:
        return "ok", "●"
    if remaining_pct < 20.0:
        return "low", "◔"
    if remaining_pct < 60.0:
        return "warn", "◐"
    return "ok", "●"


def get_quota_health_strip(
    harnesses: Optional[Sequence[str]] = None,
    probe_hooks: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Collect compact quota health & active session telemetry per harness.

    Best-effort: never raises even if pix, quota caches, or run_ledger are absent.
    """
    hooks = probe_hooks or {}
    target_harnesses = list(harnesses) if harnesses is not None else list(DEFAULT_STRIP_HARNESSES)

    try:
        if callable(hooks.get("get_active_sessions")):
            session_counts = hooks["get_active_sessions"]() or {}
        else:
            session_counts = _default_get_active_sessions()
    except Exception:
        session_counts = {}

    entries: List[Dict[str, Any]] = []
    for raw_h in target_harnesses:
        h = _normalize_harness(raw_h)
        try:
            accounts = _fetch_accounts(h, hooks)
        except Exception:
            accounts = []

        total = len(accounts)
        healthy = [a for a in accounts if a["healthy"]]
        all_exhausted = total > 0 and len(healthy) == 0

        # Pick representative account: best healthy account, else active/first
        rep: Optional[Dict[str, Any]] = None
        if healthy:
            healthy_sorted = sorted(
                healthy,
                key=lambda a: (a["remaining_pct"] is None, -(a["remaining_pct"] or 0.0)),
            )
            rep = healthy_sorted[0]
        elif accounts:
            rep = accounts[0]

        rem_pct = rep.get("remaining_pct") if rep else None
        if all_exhausted and rem_pct is None:
            rem_pct = 0.0

        status, icon = _status_and_icon(rem_pct, all_exhausted)
        active_sessions = int(session_counts.get(h, 0) or 0)

        pct_text = f"{int(round(rem_pct))}%" if rem_pct is not None else "ok"
        sess_suffix = f"({active_sessions})" if active_sessions > 0 else ""
        label = f"{h}:{icon}{pct_text}{sess_suffix}"

        entries.append({
            "harness": h,
            "status": status,
            "icon": icon,
            "remaining_pct": rem_pct,
            "active_sessions": active_sessions,
            "account": rep.get("account_id") if rep else None,
            "accounts_healthy": len(healthy),
            "accounts_total": total,
            "label": label,
        })

    return entries


def format_quota_strip(entries: Sequence[Dict[str, Any]], max_width: int = 80) -> str:
    """Format quota health entries into a compact single-line header strip.

    Example (wide):    `agy:●82%(2) claude:◐41%(1) muse:●ok`
    Example (compact): fits strictly within `max_width` characters.
    """
    if not entries or max_width <= 0:
        return ""

    def _full_token(e: Dict[str, Any]) -> str:
        if e.get("label"):
            return str(e["label"])
        h = str(e.get("harness") or "?")
        rem = e.get("remaining_pct")
        all_ex = e.get("status") == "exhausted"
        icon = str(e.get("icon") or _status_and_icon(rem, all_ex)[1])
        pct = f"{int(round(float(rem)))}%" if isinstance(rem, (int, float)) else "ok"
        sess = int(e.get("active_sessions") or 0)
        return f"{h}:{icon}{pct}" + (f"({sess})" if sess > 0 else "")

    def _compact_token(e: Dict[str, Any]) -> str:
        h = str(e.get("harness") or "?")[:3]
        rem = e.get("remaining_pct")
        all_ex = e.get("status") == "exhausted"
        icon = str(e.get("icon") or _status_and_icon(rem, all_ex)[1])
        pct = f"{int(round(float(rem)))}%" if isinstance(rem, (int, float)) else ""
        sess = int(e.get("active_sessions") or 0)
        return f"{h}:{icon}{pct}" + (f"({sess})" if sess > 0 else "")

    full_line = " ".join(_full_token(e) for e in entries)
    if len(full_line) <= max_width:
        return full_line

    # Tier 2: compact tokens (shortened names, drop redundant 'ok')
    compact_tokens = [_compact_token(e) for e in entries]
    compact_line = " ".join(compact_tokens)
    if len(compact_line) <= max_width:
        return compact_line

    # Tier 3: pack as many compact tokens as fit with trailing ellipsis
    packed: List[str] = []
    for tok in compact_tokens:
        candidate = (" ".join(packed + [tok]) + "…") if len(packed) + 1 < len(compact_tokens) else " ".join(packed + [tok])
        if len(candidate) <= max_width:
            packed.append(tok)
        else:
            break

    if packed:
        out = " ".join(packed)
        if len(packed) < len(compact_tokens) and len(out) + 1 <= max_width:
            out += "…"
        return out[:max_width]

    # Fallback when even the first token exceeds max_width
    first = compact_tokens[0]
    if max_width == 1:
        return first[:1]
    return first[: max_width - 1] + "…"


# ---------------------------------------------------------------------------
# 3. Swarm / Multi-Step Headroom Check
# ---------------------------------------------------------------------------


def check_swarm_headroom(
    step_count: int,
    harness: str,
    account: Optional[str] = None,
    probe_hooks: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Check whether a multi-step pipeline or swarm fits within quota & concurrency headroom.

    Returns:
        (True, "") when headroom looks healthy.
        (False, "<soft warning>") when estimated usage exceeds remaining quota
        or concurrency limits. Never raises.
    """
    if step_count <= 0:
        return True, ""

    hooks = probe_hooks or {}
    resolved_harness = _normalize_harness(harness)
    req_account = (account or "").strip() or None
    if req_account == "auto":
        req_account = None

    try:
        pct_per_step = float(hooks.get("pct_per_step", DEFAULT_PCT_PER_STEP))
    except (TypeError, ValueError):
        pct_per_step = DEFAULT_PCT_PER_STEP

    try:
        max_concurrency = int(hooks.get("max_concurrency", DEFAULT_MAX_CONCURRENCY))
    except (TypeError, ValueError):
        max_concurrency = DEFAULT_MAX_CONCURRENCY

    warnings: List[str] = []

    # 1. Quota headroom check
    try:
        accounts = _fetch_accounts(resolved_harness, hooks)
    except Exception:
        accounts = []

    if accounts:
        target_entry: Optional[Dict[str, Any]] = None
        if req_account:
            for a in accounts:
                if a["account_id"] == req_account:
                    target_entry = a
                    break
        if target_entry is None:
            healthy = [a for a in accounts if a["healthy"]]
            if healthy:
                healthy.sort(key=lambda a: (a["remaining_pct"] is None, -(a["remaining_pct"] or 0.0)))
                target_entry = healthy[0]
            else:
                target_entry = accounts[0]

        rem_pct = target_entry.get("remaining_pct")
        estimated_pct = step_count * pct_per_step

        if not target_entry.get("healthy", True):
            warnings.append(
                f"Quota unavailable on {resolved_harness} ({target_entry['account_id']} is "
                f"{_unhealthy_reason(target_entry)}) for {step_count}-step swarm."
            )
        elif rem_pct is not None and estimated_pct > rem_pct:
            warnings.append(
                f"{step_count}-step swarm on {resolved_harness} (~{estimated_pct:.0f}% est.) "
                f"exceeds remaining quota ({rem_pct:.0f}% on '{target_entry['account_id']}')."
            )
        elif rem_pct is not None and rem_pct < 20.0 and step_count >= 2:
            warnings.append(
                f"Low quota on {resolved_harness} ({rem_pct:.0f}% remaining) "
                f"for {step_count}-step swarm."
            )

    # 2. Concurrency headroom check
    try:
        if callable(hooks.get("get_active_sessions")):
            session_counts = hooks["get_active_sessions"]() or {}
        else:
            session_counts = _default_get_active_sessions()
        active_for_harness = int(session_counts.get(resolved_harness, 0) or 0)
    except Exception:
        active_for_harness = 0

    if active_for_harness + step_count > max_concurrency:
        warnings.append(
            f"Concurrency limit exceeded for {resolved_harness}: "
            f"{active_for_harness} active + {step_count} planned > {max_concurrency} max."
        )

    if warnings:
        return False, "; ".join(warnings)
    return True, ""


__all__ = [
    "PreflightResult",
    "run_dispatch_preflight",
    "get_quota_health_strip",
    "format_quota_strip",
    "check_swarm_headroom",
]
