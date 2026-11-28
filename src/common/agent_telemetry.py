#!/usr/bin/env python3
"""agent_telemetry.py — Rich JSON + SQLite telemetry, hat@harness git identity, and model tracking.

Strictly separates:
  - `git_name` / `git_email`: Version-control commit authoring identity
    (e.g. `developer@antigravity <developer+antigravity@pixos.local>` for unreviewed
    agent commits, or `super <user@example.com>` for human-approved commits).
  - `harness_auth_account` / `harness_auth_email`: LLM/harness authentication
    identity (e.g. `user@example.com`), which MUST NEVER be silently conflated
    with `git_email`.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")

HARNESS_ALIASES: Dict[str, str] = {
    "agy": "antigravity",
    "antigravity": "antigravity",
    "claude": "claude",
    "claude-code": "claude",
    "muse": "muse",
    "pi": "pi",
    "codex": "codex",
    "opencode": "opencode",
    "grok": "grok",
    "gemini": "gemini",
}

_MODEL_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(claude-(?:opus|sonnet|haiku)-[0-9][0-9a-zA-Z._-]*)\b", re.I),
    re.compile(r"\b(gemini-[0-9]+(?:\.[0-9]+)?-[a-z0-9._-]+)\b", re.I),
    re.compile(r"\b(gpt-[45][0-9a-zA-Z._-]*|o[134](?:-mini|-pro|-preview)?)\b", re.I),
    re.compile(r"\b(qwen[0-9.]*-[a-z0-9._-]+|deepseek-[a-z0-9._-]+|grok-[0-9a-zA-Z._-]+)\b", re.I),
    re.compile(r"\bmodel[:=]\s*([A-Za-z0-9._:/-]{3,64})", re.I),
)


def telemetry_root() -> Path:
    env_dir = os.environ.get("PIXOS_TELEMETRY_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".pixos" / "telemetry"


def work_orders_db_path() -> Path:
    env_db = os.environ.get("PIXOS_WORK_ORDERS_DB", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    return Path.home() / ".pixos" / "work_orders.db"


def hats_dir() -> Path:
    env_dir = os.environ.get("PIXOS_HATS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".pixos" / "hats"


def canonical_harness_name(harness: Optional[str]) -> str:
    raw = (harness or "").strip().lower()
    if not raw:
        return ""
    return HARNESS_ALIASES.get(raw, re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-") or raw)


def validate_email_syntax(email: str, label: str = "email") -> str:
    """Validate strict RFC-like email syntax and return normalized email."""
    val = (email or "").strip()
    if not val or not _EMAIL_RE.match(val):
        raise ValueError(f"Invalid {label} syntax: {email!r} (expected user@domain.tld)")
    return val


def validate_identity_separation(
    git_email: Optional[str],
    harness_auth_email: Optional[str],
    *,
    allow_same_for_human_super: bool = False,
    is_human_super: bool = False,
) -> None:
    """Ensure git_email and harness_auth_email are explicitly distinct unless human super."""
    g = (git_email or "").strip().lower()
    h = (harness_auth_email or "").strip().lower()
    if g:
        validate_email_syntax(g, "git_email")
    if h:
        validate_email_syntax(h, "harness_auth_email")
    if g and h and g == h and not (allow_same_for_human_super and is_human_super):
        raise ValueError(
            f"git_email ({g}) must not equal harness_auth_email ({h}) for agent/hat identities; "
            "pass an explicit git_email or mark as human super identity"
        )


def _load_hat_git_override(hat: str, harness: str) -> Optional[Dict[str, str]]:
    h_slug = re.sub(r"[^a-z0-9_-]+", "-", (hat or "").lower()).strip("-")
    if not h_slug:
        return None
    p = hats_dir() / f"{h_slug}.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        # Check harness-specific override first, then hat-level git_identity
        by_harness = data.get("git_identities") or {}
        cand = by_harness.get(harness) or by_harness.get("default") or data.get("git_identity")
        if isinstance(cand, dict) and cand.get("git_email"):
            return {
                "git_name": str(cand.get("git_name") or cand.get("name") or f"{h_slug}@{harness}").strip(),
                "git_email": validate_email_syntax(str(cand["git_email"]), "git_email"),
            }
    except Exception:
        pass
    return None


def derive_hat_harness_git_identity(
    hat: Optional[str],
    harness: Optional[str],
    *,
    node: Optional[str] = None,
    explicit_git_name: Optional[str] = None,
    explicit_git_email: Optional[str] = None,
) -> Dict[str, str]:
    """Derive a `<hat>@<harness>` git identity (clearly distinct from harness_auth_email)."""
    eff_hat = re.sub(r"[^a-z0-9_-]+", "-", (hat or "developer").strip().lower()).strip("-") or "developer"
    eff_harness = canonical_harness_name(harness) or "agent"
    eff_node = (node or socket.gethostname().split(".")[0] or "local").strip().lower()

    if explicit_git_name and explicit_git_email:
        return {
            "hat": eff_hat,
            "harness": eff_harness,
            "git_name": explicit_git_name.strip(),
            "git_email": validate_email_syntax(explicit_git_email, "git_email"),
            "source": "explicit",
        }

    override = _load_hat_git_override(eff_hat, eff_harness)
    if override:
        return {
            "hat": eff_hat,
            "harness": eff_harness,
            "git_name": override["git_name"],
            "git_email": override["git_email"],
            "source": "hat-override",
        }

    git_name = f"{eff_hat}@{eff_harness}"
    git_email = f"{eff_hat}+{eff_harness}+{eff_node}@pixos.local"
    return {
        "hat": eff_hat,
        "harness": eff_harness,
        "git_name": git_name,
        "git_email": git_email,
        "source": "derived",
    }


def detect_harness_model(
    harness: Optional[str] = None,
    *,
    pane_text: str = "",
    env: Optional[Dict[str, str]] = None,
) -> str:
    """Hybrid model detection: PIXOS_MODEL / harness env -> pane status-bar -> harness config."""
    e = env if env is not None else os.environ
    for key in ("PIXOS_MODEL", "ANTHROPIC_MODEL", "OPENAI_MODEL", "PI_MODEL", "CLAUDE_MODEL"):
        val = (e.get(key) or "").strip()
        if val:
            return val

    # Scrape bottom status lines of tmux pane first (most recent status bar)
    if pane_text:
        tail_lines = pane_text.splitlines()[-12:]
        for line in reversed(tail_lines):
            for pat in _MODEL_PATTERNS:
                m = pat.search(line)
                if m:
                    return m.group(1).strip()

    eff_h = canonical_harness_name(harness)
    if eff_h == "claude":
        cfg = Path.home() / ".claude" / "settings.json"
        if cfg.is_file():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                if data.get("model"):
                    return str(data["model"]).strip()
            except Exception:
                pass
    elif eff_h == "pi":
        cfg = Path.home() / ".pi" / "agent" / "settings.json"
        if cfg.is_file():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                if data.get("defaultModel"):
                    return str(data["defaultModel"]).strip()
            except Exception:
                pass
    return ""


def _ensure_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS agent_sessions (
            session_id TEXT PRIMARY KEY,
            hat TEXT NOT NULL,
            harness TEXT NOT NULL,
            current_model TEXT DEFAULT '',
            git_name TEXT DEFAULT '',
            git_email TEXT DEFAULT '',
            harness_auth_account TEXT DEFAULT '',
            harness_auth_email TEXT DEFAULT '',
            node TEXT DEFAULT '',
            started_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            active_seconds REAL DEFAULT 0.0,
            idle_seconds REAL DEFAULT 0.0
        );
        CREATE TABLE IF NOT EXISTS model_switches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            from_model TEXT DEFAULT '',
            to_model TEXT NOT NULL,
            switched_at REAL NOT NULL,
            source TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS commit_telemetry (
            sha TEXT PRIMARY KEY,
            repo_root TEXT DEFAULT '',
            session_id TEXT DEFAULT '',
            hat TEXT DEFAULT '',
            harness TEXT DEFAULT '',
            model TEXT DEFAULT '',
            git_name TEXT DEFAULT '',
            git_email TEXT DEFAULT '',
            harness_auth_account TEXT DEFAULT '',
            harness_auth_email TEXT DEFAULT '',
            time_worked_seconds REAL DEFAULT 0.0,
            human_read INTEGER DEFAULT 0,
            approved_by TEXT DEFAULT '',
            approved_sha TEXT DEFAULT '',
            approved_at REAL DEFAULT 0.0,
            created_at REAL NOT NULL
        );
        """
    )


def _open_db() -> sqlite3.Connection:
    dbp = work_orders_db_path()
    dbp.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(dbp), timeout=5.0)
    conn.row_factory = sqlite3.Row
    _ensure_db(conn)
    return conn


def _session_json_path(session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_id).strip("_") or "default"
    return telemetry_root() / "sessions" / f"{safe}.json"


def _commit_json_path(sha: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", sha).strip("_") or "unknown"
    return telemetry_root() / "commits" / f"{safe}.json"


def record_session_heartbeat(
    session_id: str,
    *,
    hat: str = "developer",
    harness: str = "agent",
    model: str = "",
    git_name: str = "",
    git_email: str = "",
    harness_auth_account: str = "",
    harness_auth_email: str = "",
    active: bool = True,
    delta_seconds: Optional[float] = None,
    source: str = "poll",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Update rich session JSON + SQLite with model switches and active/idle time worked."""
    if not session_id:
        raise ValueError("session_id is required")
    eff_harness = canonical_harness_name(harness) or "agent"
    eff_hat = (hat or "developer").strip().lower()
    ts = float(now if now is not None else time.time())

    if git_email:
        validate_email_syntax(git_email, "git_email")
    if harness_auth_email:
        validate_email_syntax(harness_auth_email, "harness_auth_email")

    spath = _session_json_path(session_id)
    spath.parent.mkdir(parents=True, exist_ok=True)

    existing: Dict[str, Any] = {}
    if spath.is_file():
        try:
            existing = json.loads(spath.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    prev_updated = float(existing.get("updated_at") or ts)
    dt = float(delta_seconds) if delta_seconds is not None else max(0.0, min(ts - prev_updated, 300.0))
    active_sec = float(existing.get("active_seconds") or 0.0) + (dt if active else 0.0)
    idle_sec = float(existing.get("idle_seconds") or 0.0) + (0.0 if active else dt)

    prev_model = str(existing.get("current_model") or "")
    eff_model = (model or "").strip() or prev_model
    model_history: List[Dict[str, Any]] = list(existing.get("model_history") or [])
    switched = False
    if eff_model and eff_model != prev_model:
        switched = True
        model_history.append({
            "from_model": prev_model,
            "to_model": eff_model,
            "switched_at": ts,
            "source": source,
        })

    node = socket.gethostname().split(".")[0] or "local"
    payload: Dict[str, Any] = {
        "session_id": session_id,
        "hat": eff_hat,
        "harness": eff_harness,
        "current_model": eff_model,
        "git_name": git_name or existing.get("git_name") or f"{eff_hat}@{eff_harness}",
        "git_email": git_email or existing.get("git_email") or f"{eff_hat}+{eff_harness}+{node}@pixos.local",
        "harness_auth_account": harness_auth_account or existing.get("harness_auth_account") or "",
        "harness_auth_email": harness_auth_email or existing.get("harness_auth_email") or "",
        "node": node,
        "started_at": float(existing.get("started_at") or ts),
        "updated_at": ts,
        "active_seconds": round(active_sec, 2),
        "idle_seconds": round(idle_sec, 2),
        "model_history": model_history,
    }
    spath.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    with _open_db() as conn:
        conn.execute(
            """
            INSERT INTO agent_sessions (
                session_id, hat, harness, current_model, git_name, git_email,
                harness_auth_account, harness_auth_email, node, started_at, updated_at,
                active_seconds, idle_seconds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                hat=excluded.hat,
                harness=excluded.harness,
                current_model=excluded.current_model,
                git_name=excluded.git_name,
                git_email=excluded.git_email,
                harness_auth_account=excluded.harness_auth_account,
                harness_auth_email=excluded.harness_auth_email,
                updated_at=excluded.updated_at,
                active_seconds=excluded.active_seconds,
                idle_seconds=excluded.idle_seconds
            """,
            (
                payload["session_id"], payload["hat"], payload["harness"], payload["current_model"],
                payload["git_name"], payload["git_email"], payload["harness_auth_account"],
                payload["harness_auth_email"], payload["node"], payload["started_at"],
                payload["updated_at"], payload["active_seconds"], payload["idle_seconds"],
            ),
        )
        if switched:
            conn.execute(
                "INSERT INTO model_switches (session_id, from_model, to_model, switched_at, source) VALUES (?, ?, ?, ?, ?)",
                (session_id, prev_model, eff_model, ts, source),
            )
    return payload


def record_commit_telemetry(
    sha: str,
    *,
    repo_root: str = "",
    session_id: str = "",
    hat: str = "",
    harness: str = "",
    model: str = "",
    git_name: str = "",
    git_email: str = "",
    harness_auth_account: str = "",
    harness_auth_email: str = "",
    time_worked_seconds: float = 0.0,
    human_read: bool = False,
    approved_by: str = "",
    approved_sha: str = "",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Persist per-commit telemetry JSON + SQLite row."""
    if not sha:
        raise ValueError("sha is required")
    ts = float(now if now is not None else time.time())
    if git_email:
        validate_email_syntax(git_email, "git_email")
    if harness_auth_email:
        validate_email_syntax(harness_auth_email, "harness_auth_email")

    cpath = _commit_json_path(sha)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {
        "sha": sha,
        "repo_root": repo_root,
        "session_id": session_id,
        "hat": hat,
        "harness": canonical_harness_name(harness) or harness,
        "model": model,
        "git_name": git_name,
        "git_email": git_email,
        "harness_auth_account": harness_auth_account,
        "harness_auth_email": harness_auth_email,
        "time_worked_seconds": round(float(time_worked_seconds), 2),
        "human_read": bool(human_read),
        "approved_by": approved_by,
        "approved_sha": approved_sha,
        "approved_at": ts if human_read else 0.0,
        "created_at": ts,
    }
    cpath.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    with _open_db() as conn:
        conn.execute(
            """
            INSERT INTO commit_telemetry (
                sha, repo_root, session_id, hat, harness, model, git_name, git_email,
                harness_auth_account, harness_auth_email, time_worked_seconds,
                human_read, approved_by, approved_sha, approved_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha) DO UPDATE SET
                model=excluded.model,
                git_name=excluded.git_name,
                git_email=excluded.git_email,
                harness_auth_account=excluded.harness_auth_account,
                harness_auth_email=excluded.harness_auth_email,
                time_worked_seconds=excluded.time_worked_seconds,
                human_read=excluded.human_read,
                approved_by=excluded.approved_by,
                approved_sha=excluded.approved_sha,
                approved_at=excluded.approved_at
            """,
            (
                payload["sha"], payload["repo_root"], payload["session_id"], payload["hat"],
                payload["harness"], payload["model"], payload["git_name"], payload["git_email"],
                payload["harness_auth_account"], payload["harness_auth_email"],
                payload["time_worked_seconds"], 1 if payload["human_read"] else 0,
                payload["approved_by"], payload["approved_sha"], payload["approved_at"],
                payload["created_at"],
            ),
        )
    return payload


def mark_commits_human_read(
    shas: List[str],
    *,
    approved_by: str = "super",
    approved_sha: str = "",
    now: Optional[float] = None,
) -> int:
    """Mark one or more commit SHAs as human_read=true in JSON + SQLite."""
    ts = float(now if now is not None else time.time())
    updated = 0
    with _open_db() as conn:
        for sha in shas:
            if not sha:
                continue
            cpath = _commit_json_path(sha)
            if cpath.is_file():
                try:
                    data = json.loads(cpath.read_text(encoding="utf-8"))
                    data["human_read"] = True
                    data["approved_by"] = approved_by
                    if approved_sha:
                        data["approved_sha"] = approved_sha
                    data["approved_at"] = ts
                    cpath.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                except Exception:
                    pass
            cur = conn.execute(
                "UPDATE commit_telemetry SET human_read=1, approved_by=?, approved_sha=?, approved_at=? WHERE sha=?",
                (approved_by, approved_sha, ts, sha),
            )
            updated += cur.rowcount or 0
    return updated


def get_session_telemetry(session_id: str) -> Optional[Dict[str, Any]]:
    p = _session_json_path(session_id)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def list_session_telemetry(limit: int = 20) -> List[Dict[str, Any]]:
    with _open_db() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_sessions ORDER BY updated_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def list_commit_telemetry(repo_root: str = "", limit: int = 20) -> List[Dict[str, Any]]:
    with _open_db() as conn:
        if repo_root:
            rows = conn.execute(
                "SELECT * FROM commit_telemetry WHERE repo_root=? ORDER BY created_at DESC LIMIT ?",
                (repo_root, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM commit_telemetry ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return [dict(r) for r in rows]
