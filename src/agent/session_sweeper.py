#!/usr/bin/env python3
"""
session_sweeper.py — Centralized Real TUI Runtime Timers & jail/stale Session Sweeper.

Provides:
1. `RuntimeTimerLedger`: Tracks real active TUI runtime seconds per `run_id`/`session`
   across pauses, restores, crashes, and socket quarantines, excluding paused/dead
   gaps and persisting full restore metadata in an isolated JSON store.
2. `classify_sweep_action`: Evaluates runtime, stall state, usage/quota exhaustion
   across accounts, and `auto/policy.py` / `approval_queue.py` risk flags to decide
   `keep_active`, `pause`, `reap`, `move_to_jail`, or `move_to_stale`.
3. `sweep_sessions` & `restore_quarantined_session`: Unclutters main harness sockets
   (`agy`, `muse`, etc.) by pausing/reaping/quarantining sessions into `jail` or
   `stale` sockets while preserving full restore metadata and cumulative runtime.
"""

from __future__ import annotations

import datetime
import json
import os
import socket as _socket_mod
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union

try:
    from auto import policy as _auto_policy
except ImportError:
    _auto_policy = None  # type: ignore[assignment]

try:
    from agent import approval_queue as _approval_queue
except ImportError:
    _approval_queue = None  # type: ignore[assignment]


JAIL_SOCKET = "jail"
STALE_SOCKET = "stale"
SWEEP_ACTIONS: Tuple[str, ...] = (
    "keep_active",
    "pause",
    "reap",
    "move_to_jail",
    "move_to_stale",
)
DEFAULT_LEDGER_PATH = Path.home() / ".local" / "state" / "pixos" / "runtime_timer_ledger.json"


def _utc_now_iso(now: Optional[float] = None) -> str:
    ts = time.time() if now is None else float(now)
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat()


@dataclass
class SweepPolicyConfig:
    """Thresholds and rules governing `classify_sweep_action`."""

    max_runtime_seconds: float = 4 * 3600.0
    max_idle_seconds: float = 1800.0
    pause_after_idle_seconds: float = 600.0
    reap_after_stale_seconds: float = 24 * 3600.0
    max_risk_score: float = 0.70
    reap_crashed: bool = True
    jail_on_policy_violation: bool = True
    stale_on_quota_exhausted: bool = True
    hard_contain_on_policy_mandate: bool = False


def default_pixd_socket_path() -> Path:
    """Return the default `pixd` Unix socket path (`$XDG_RUNTIME_DIR/pixos/pixd.sock`)."""
    env_override = os.environ.get("PIXOS_PIXD_SOCK", "").strip()
    if env_override:
        return Path(env_override)
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime:
        return Path(runtime) / "pixos" / "pixd.sock"
    return Path("/tmp/pixos-pixd.sock")


def query_pixd_sweeper(
    payload: Mapping[str, Any],
    *,
    sock_path: Optional[Union[str, Path]] = None,
    timeout: float = 0.25,
) -> Optional[Dict[str, Any]]:
    """Query `pixd.sock` sweeper/timer fast-path; returns None if unavailable."""
    target = Path(sock_path) if sock_path is not None else default_pixd_socket_path()
    if not target.exists():
        return None
    sock = _socket_mod.socket(_socket_mod.AF_UNIX, _socket_mod.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(str(target))
        sock.sendall((json.dumps({"sweeper": dict(payload)}) + "\n").encode("utf-8"))
        chunks: List[bytes] = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        raw = b"".join(chunks).decode("utf-8", "replace").splitlines()
        if not raw:
            return None
        parsed = json.loads(raw[0])
        return parsed if isinstance(parsed, dict) and parsed.get("ok") else None
    except Exception:
        return None
    finally:
        try:
            sock.close()
        except Exception:
            pass


@dataclass
class RuntimeTimerEntry:
    """Persisted runtime timer + restore metadata for a single agent run/session."""

    run_id: str
    session: str = ""
    harness: str = "agy"
    original_socket: str = "agy"
    current_socket: str = "agy"
    status: str = "active"  # active, paused, crashed, jailed, stale, reaped
    cumulative_seconds: float = 0.0
    active_since: Optional[float] = None
    last_transition_at: float = field(default_factory=time.time)
    pause_count: int = 0
    crash_count: int = 0
    restore_count: int = 0
    quarantine_reason: str = ""
    restore_metadata: Dict[str, Any] = field(default_factory=dict)

    def current_runtime_seconds(self, now: Optional[float] = None) -> float:
        ts = time.time() if now is None else float(now)
        total = float(self.cumulative_seconds)
        if self.status == "active" and self.active_since is not None:
            total += max(0.0, ts - float(self.active_since))
        return round(total, 6)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RuntimeTimerEntry":
        return cls(
            run_id=str(data.get("run_id") or ""),
            session=str(data.get("session") or ""),
            harness=str(data.get("harness") or "agy"),
            original_socket=str(data.get("original_socket") or "agy"),
            current_socket=str(data.get("current_socket") or "agy"),
            status=str(data.get("status") or "active"),
            cumulative_seconds=float(data.get("cumulative_seconds") or 0.0),
            active_since=(
                float(data["active_since"]) if data.get("active_since") is not None else None
            ),
            last_transition_at=float(data.get("last_transition_at") or time.time()),
            pause_count=int(data.get("pause_count") or 0),
            crash_count=int(data.get("crash_count") or 0),
            restore_count=int(data.get("restore_count") or 0),
            quarantine_reason=str(data.get("quarantine_reason") or ""),
            restore_metadata=dict(data.get("restore_metadata") or {}),
        )


class RuntimeTimerLedger:
    """Centralized JSON-backed ledger for real active TUI runtime and restore metadata."""

    def __init__(self, ledger_path: Optional[Union[str, Path]] = None):
        self.ledger_path = Path(ledger_path) if ledger_path is not None else DEFAULT_LEDGER_PATH

    def _load_all(self) -> Dict[str, Dict[str, Any]]:
        if not self.ledger_path.exists():
            return {}
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
        return {}

    def _save_all(self, data: Dict[str, Dict[str, Any]]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.ledger_path.parent),
            prefix=".runtime_ledger_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
            os.replace(tmp_name, self.ledger_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get(self, run_id: str) -> Optional[RuntimeTimerEntry]:
        raw = self._load_all().get(run_id)
        if not isinstance(raw, dict):
            return None
        return RuntimeTimerEntry.from_dict(raw)

    def save(self, entry: RuntimeTimerEntry) -> RuntimeTimerEntry:
        data = self._load_all()
        data[entry.run_id] = entry.to_dict()
        self._save_all(data)
        return entry

    def list_entries(self) -> Dict[str, RuntimeTimerEntry]:
        return {
            rid: RuntimeTimerEntry.from_dict(val)
            for rid, val in self._load_all().items()
            if isinstance(val, dict)
        }

    def start(
        self,
        run_id: str,
        *,
        session: Optional[str] = None,
        harness: str = "agy",
        socket: Optional[str] = None,
        restore_metadata: Optional[Mapping[str, Any]] = None,
        now: Optional[float] = None,
    ) -> RuntimeTimerEntry:
        ts = time.time() if now is None else float(now)
        existing = self.get(run_id)
        if existing is not None:
            if restore_metadata:
                existing.restore_metadata.update(dict(restore_metadata))
            if existing.status != "active":
                existing.status = "active"
                existing.active_since = ts
                existing.last_transition_at = ts
            return self.save(existing)

        sock = socket or harness
        entry = RuntimeTimerEntry(
            run_id=run_id,
            session=session or run_id,
            harness=harness,
            original_socket=sock,
            current_socket=sock,
            status="active",
            cumulative_seconds=0.0,
            active_since=ts,
            last_transition_at=ts,
            restore_metadata=dict(restore_metadata or {}),
        )
        return self.save(entry)

    def _accrue_active(self, entry: RuntimeTimerEntry, ts: float) -> None:
        if entry.status == "active" and entry.active_since is not None:
            entry.cumulative_seconds += max(0.0, ts - float(entry.active_since))
            entry.active_since = None

    def pause(
        self,
        run_id: str,
        *,
        reason: str = "",
        now: Optional[float] = None,
    ) -> RuntimeTimerEntry:
        ts = time.time() if now is None else float(now)
        entry = self.get(run_id) or self.start(run_id, now=ts)
        self._accrue_active(entry, ts)
        entry.status = "paused"
        entry.pause_count += 1
        entry.last_transition_at = ts
        if reason:
            entry.quarantine_reason = reason
        return self.save(entry)

    def resume(
        self,
        run_id: str,
        *,
        socket: Optional[str] = None,
        now: Optional[float] = None,
    ) -> RuntimeTimerEntry:
        ts = time.time() if now is None else float(now)
        entry = self.get(run_id) or self.start(run_id, now=ts)
        if entry.status == "active" and entry.active_since is not None:
            return entry
        entry.status = "active"
        entry.active_since = ts
        entry.restore_count += 1
        entry.last_transition_at = ts
        entry.quarantine_reason = ""
        if socket:
            entry.current_socket = socket
        return self.save(entry)

    def mark_crashed(
        self,
        run_id: str,
        *,
        reason: str = "crashed",
        now: Optional[float] = None,
    ) -> RuntimeTimerEntry:
        ts = time.time() if now is None else float(now)
        entry = self.get(run_id) or self.start(run_id, now=ts)
        self._accrue_active(entry, ts)
        entry.status = "crashed"
        entry.crash_count += 1
        entry.last_transition_at = ts
        entry.quarantine_reason = reason
        return self.save(entry)

    def mark_quarantined(
        self,
        run_id: str,
        *,
        target_socket: str,
        status: str,
        reason: str = "",
        restore_metadata: Optional[Mapping[str, Any]] = None,
        now: Optional[float] = None,
    ) -> RuntimeTimerEntry:
        ts = time.time() if now is None else float(now)
        entry = self.get(run_id) or self.start(run_id, now=ts)
        self._accrue_active(entry, ts)
        entry.status = status
        entry.current_socket = target_socket
        entry.last_transition_at = ts
        entry.quarantine_reason = reason
        if restore_metadata:
            entry.restore_metadata.update(dict(restore_metadata))
        return self.save(entry)

    def mark_reaped(
        self,
        run_id: str,
        *,
        reason: str = "reaped",
        now: Optional[float] = None,
    ) -> RuntimeTimerEntry:
        ts = time.time() if now is None else float(now)
        entry = self.get(run_id) or self.start(run_id, now=ts)
        self._accrue_active(entry, ts)
        entry.status = "reaped"
        entry.last_transition_at = ts
        entry.quarantine_reason = reason
        return self.save(entry)

    def get_runtime_seconds(self, run_id: str, now: Optional[float] = None) -> float:
        entry = self.get(run_id)
        if entry is None:
            return 0.0
        return entry.current_runtime_seconds(now=now)


# ---------------------------------------------------------------------------
# Socket Segregation Policy
# ---------------------------------------------------------------------------


def _check_policy_violation(
    session_info: Mapping[str, Any],
    config: SweepPolicyConfig,
) -> Tuple[bool, str]:
    """Detect policy/risk violations via explicit flags, `auto/policy.py`, or `approval_queue.py`."""
    if not config.jail_on_policy_violation:
        return False, ""

    if bool(session_info.get("policy_violation")) or bool(session_info.get("risk_flag")):
        return True, str(session_info.get("policy_reason") or "explicit_policy_violation")

    risk_score = session_info.get("risk_score")
    if risk_score is not None and float(risk_score) >= config.max_risk_score:
        return True, f"risk_score>={config.max_risk_score}"

    last_cmd = str(session_info.get("last_command") or session_info.get("pending_prompt") or "").strip()
    if last_cmd:
        if _auto_policy is not None:
            try:
                is_destr, rule = _auto_policy.is_destructive_command(last_cmd)
                if is_destr:
                    return True, f"policy_destructive:{rule}"
                is_priv, priv_rule = _auto_policy.is_privilege_escalation(last_cmd)
                if is_priv:
                    return True, f"policy_privilege_escalation:{priv_rule}"
            except Exception:
                pass
        if _approval_queue is not None:
            try:
                tier = _approval_queue.classify_prompt_risk(last_cmd)
                if tier == "destructive_or_promote" and bool(session_info.get("unapproved_destructive", True)):
                    return True, f"approval_tier:{tier}"
            except Exception:
                pass

    return False, ""


def classify_sweep_action(
    session_info: Mapping[str, Any],
    *,
    timer_entry: Optional[RuntimeTimerEntry] = None,
    config: Optional[SweepPolicyConfig] = None,
    now: Optional[float] = None,
) -> Tuple[str, str]:
    """Classify the sweep action for a session.

    Returns `(action, reason)` where `action` is one of:
    `keep_active`, `pause`, `reap`, `move_to_jail`, `move_to_stale`.
    """
    cfg = config or SweepPolicyConfig()
    ts = time.time() if now is None else float(now)

    # 1. Policy / risk violations -> jail socket
    violated, violation_reason = _check_policy_violation(session_info, cfg)
    if violated:
        return "move_to_jail", violation_reason

    state = str(session_info.get("state") or "").strip().lower()
    idle_seconds = float(session_info.get("idle_seconds") or 0.0)
    runtime_seconds = (
        timer_entry.current_runtime_seconds(now=ts)
        if timer_entry is not None
        else float(session_info.get("runtime_seconds") or 0.0)
    )

    # 2. Dead/crashed sessions or long-stale sessions -> reap
    if state in ("crashed", "dead", "exited") and cfg.reap_crashed:
        return "reap", f"session_{state}"
    if (
        timer_entry is not None
        and timer_entry.status in ("stale", "paused", "crashed")
        and (ts - timer_entry.last_transition_at) >= cfg.reap_after_stale_seconds
    ):
        return "reap", "stale_ttl_exceeded"

    # 3. Quota/usage exhausted with NO other accounts available -> stale socket
    quota_exhausted = bool(session_info.get("quota_exhausted")) or state == "quota_low"
    available_accounts = session_info.get("available_accounts")
    other_accounts_available = session_info.get("other_accounts_available")
    no_other_accounts = (
        (available_accounts is not None and int(available_accounts) <= 0)
        or (other_accounts_available is False)
    )
    if cfg.stale_on_quota_exhausted and quota_exhausted and no_other_accounts:
        return "move_to_stale", "quota_exhausted_no_accounts"

    # 4. Time violations or truly stalled runs -> stale socket
    if runtime_seconds >= cfg.max_runtime_seconds:
        return "move_to_stale", "max_runtime_exceeded"
    if bool(session_info.get("stalled")) or idle_seconds >= cfg.max_idle_seconds:
        return "move_to_stale", "stalled_or_max_idle"

    # 5. Resource conservation: pause idle/waiting sessions or quota-low with backup accounts
    if quota_exhausted and not no_other_accounts:
        return "pause", "quota_low_pause_for_failover"
    if state in ("idle_at_prompt", "paused") and idle_seconds >= cfg.pause_after_idle_seconds:
        return "pause", "idle_resource_conservation"
    if bool(session_info.get("resource_pressure")) and state in ("idle_at_prompt", "waiting_input"):
        return "pause", "resource_pressure_conservation"

    return "keep_active", "healthy"


# ---------------------------------------------------------------------------
# Sweeper Execution & Quarantine Restore
# ---------------------------------------------------------------------------


def _default_tmux_exec(args: List[str]) -> bool:
    try:
        proc = subprocess.run(
            ["tmux", *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _extract_restore_metadata(session_info: Mapping[str, Any]) -> Dict[str, Any]:
    keys = (
        "workdir",
        "hat",
        "model",
        "mode",
        "conversation_id",
        "resume_command",
        "task_id",
        "pane_id",
        "account",
    )
    meta = dict(session_info.get("restore_metadata") or {})
    for k in keys:
        if session_info.get(k) is not None and k not in meta:
            meta[k] = session_info[k]
    return meta


def sweep_sessions(
    sessions: Iterable[Mapping[str, Any]],
    *,
    ledger: Optional[RuntimeTimerLedger] = None,
    ledger_path: Optional[Union[str, Path]] = None,
    config: Optional[SweepPolicyConfig] = None,
    dry_run: bool = False,
    now: Optional[float] = None,
    tmux_runner: Optional[Callable[[List[str]], bool]] = None,
    use_pixd: bool = True,
    pixd_sock_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """Inspect active sessions, update `RuntimeTimerLedger`, and execute sweep actions.

    When `use_pixd=True` and `pixd.sock` is reachable, queries the resident `pixd`
    sweeper fast-path first, falling back seamlessly to pure-Python evaluation.
    """
    session_list = list(sessions)
    ts = time.time() if now is None else float(now)
    if use_pixd and session_list:
        pixd_resp = query_pixd_sweeper(
            {
                "op": "sweep",
                "sessions": session_list,
                "dry_run": bool(dry_run),
                "now": ts,
            },
            sock_path=pixd_sock_path,
        )
        if pixd_resp and isinstance(pixd_resp.get("results"), list):
            return list(pixd_resp["results"])

    store = ledger or RuntimeTimerLedger(ledger_path=ledger_path)
    cfg = config or SweepPolicyConfig()
    runner = tmux_runner or _default_tmux_exec
    results: List[Dict[str, Any]] = []

    for info in session_list:
        run_id = str(info.get("run_id") or info.get("session") or "")
        if not run_id:
            continue
        session_name = str(info.get("session") or run_id)
        harness = str(info.get("harness") or "agy")
        source_socket = str(info.get("socket") or harness)
        restore_meta = _extract_restore_metadata(info)

        entry = store.get(run_id)
        if entry is None:
            entry = store.start(
                run_id,
                session=session_name,
                harness=harness,
                socket=source_socket,
                restore_metadata=restore_meta,
                now=ts,
            )
        elif restore_meta:
            entry.restore_metadata.update(restore_meta)
            store.save(entry)

        action, reason = classify_sweep_action(
            info,
            timer_entry=entry,
            config=cfg,
            now=ts,
        )

        target_socket = source_socket
        executed = True

        if action == "move_to_jail":
            target_socket = JAIL_SOCKET
            if not dry_run:
                executed = runner(["-L", source_socket, "kill-session", "-t", session_name])
            entry = store.mark_quarantined(
                run_id,
                target_socket=JAIL_SOCKET,
                status="jailed",
                reason=reason,
                restore_metadata=restore_meta,
                now=ts,
            )
        elif action == "move_to_stale":
            target_socket = STALE_SOCKET
            if not dry_run:
                executed = runner(["-L", source_socket, "kill-session", "-t", session_name])
            entry = store.mark_quarantined(
                run_id,
                target_socket=STALE_SOCKET,
                status="stale",
                reason=reason,
                restore_metadata=restore_meta,
                now=ts,
            )
        elif action == "pause":
            if not dry_run:
                executed = runner(["-L", source_socket, "send-keys", "-t", session_name, "C-c"])
            entry = store.pause(run_id, reason=reason, now=ts)
        elif action == "reap":
            if not dry_run:
                executed = runner(["-L", source_socket, "kill-session", "-t", session_name])
            entry = store.mark_reaped(run_id, reason=reason, now=ts)

        results.append(
            {
                "run_id": run_id,
                "session": session_name,
                "harness": harness,
                "action": action,
                "reason": reason,
                "source_socket": source_socket,
                "target_socket": target_socket,
                "cumulative_seconds": entry.current_runtime_seconds(now=ts),
                "status": entry.status,
                "restore_metadata": dict(entry.restore_metadata),
                "dry_run": bool(dry_run),
                "executed": executed,
                "timestamp": _utc_now_iso(ts),
            }
        )

    return results


def restore_quarantined_session(
    run_id: str,
    *,
    ledger: Optional[RuntimeTimerLedger] = None,
    ledger_path: Optional[Union[str, Path]] = None,
    dry_run: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Restore a paused/crashed/jailed/stale session back to its `original_socket`."""
    store = ledger or RuntimeTimerLedger(ledger_path=ledger_path)
    ts = time.time() if now is None else float(now)
    entry = store.get(run_id)
    if entry is None:
        raise KeyError(f"Unknown run_id in RuntimeTimerLedger: {run_id!r}")

    previous_socket = entry.current_socket
    previous_status = entry.status
    restored = store.resume(run_id, socket=entry.original_socket, now=ts)

    return {
        "ok": True,
        "run_id": run_id,
        "session": restored.session,
        "harness": restored.harness,
        "previous_status": previous_status,
        "previous_socket": previous_socket,
        "restored_socket": restored.original_socket,
        "cumulative_seconds": restored.current_runtime_seconds(now=ts),
        "restore_count": restored.restore_count,
        "restore_metadata": dict(restored.restore_metadata),
        "dry_run": bool(dry_run),
    }
