#!/usr/bin/env python3
"""trix_git_auth.py — Hot management of git/gh keyring identities, commit scopes, and signing for trix [-]."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))


def _pix_bin() -> str:
    return shutil.which("pix") or os.path.join(os.path.expanduser("~"), ".local", "bin", "pix")


def _vc_bin() -> str:
    return shutil.which("vc") or os.path.join(os.path.expanduser("~"), ".local", "bin", "vc")


def _repo_root(cwd: str) -> str:
    if not cwd or not os.path.isdir(cwd):
        return cwd or os.getcwd()
    try:
        r = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return cwd


def _load_recent_commits(repo_root: str, human_email: str, limit: int = 8) -> List[Dict[str, Any]]:
    """Return recent git commits with human_read / unapproved status."""
    out: List[Dict[str, Any]] = []
    try:
        r = subprocess.run(
            ["git", "-C", repo_root, "log", f"-n{limit}", "--format=%H%x1f%h%x1f%an%x1f%ae%x1f%s%x1f%b%x1e"],
            capture_output=True, text=True, timeout=2.5, check=False,
        )
        if r.returncode != 0:
            return out
        for rec in r.stdout.split("\x1e"):
            rec = rec.strip()
            if not rec:
                continue
            parts = rec.split("\x1f", 5)
            if len(parts) < 5:
                continue
            sha, short, an, ae, subj = parts[:5]
            body = parts[5] if len(parts) > 5 else ""
            hr = ("Human-Read: true" in body) or ("Approved-by:" in body) or (
                bool(human_email) and ae.strip().lower() == human_email.strip().lower()
                and not ae.strip().lower().endswith(("@pixos.local", "@antigravity.google"))
            )
            out.append({
                "sha": sha.strip(),
                "short": short.strip(),
                "author_name": an.strip(),
                "git_email": ae.strip(),
                "subject": subj.strip(),
                "human_read": hr,
            })
    except Exception:
        pass
    return out


def load_git_auth_context(
    cwd: str,
    tmux_env: Optional[Dict[str, str]] = None,
    *,
    session_id: str = "",
    hat: str = "",
    harness: str = "",
    pane_text: str = "",
) -> Dict[str, Any]:
    """Load pix keyring identities, hat@harness git identity, model/time telemetry, and unapproved commits."""
    repo_root = _repo_root(cwd)
    env = dict(os.environ)
    if tmux_env:
        for k, v in tmux_env.items():
            if v is not None:
                env[k] = str(v)

    keyring_data: Dict[str, Any] = {}
    resolved: Dict[str, Any] = {}
    try:
        r = subprocess.run(
            [_pix_bin(), "keyring", "list", "--json"],
            capture_output=True, text=True, timeout=3.0, env=env, check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            keyring_data = json.loads(r.stdout)
    except Exception:
        pass

    try:
        r = subprocess.run(
            [_pix_bin(), "keyring", "resolve", "--json", "--path", repo_root],
            capture_output=True, text=True, timeout=3.0, env=env, check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            resolved = json.loads(r.stdout)
    except Exception:
        pass

    identities = dict(keyring_data.get("identities") or {})
    global_active = keyring_data.get("active")
    resolved_acct = resolved.get("account")
    options: List[Dict[str, Any]] = []
    for acct, data in sorted(identities.items()):
        options.append({
            "account": acct,
            "name": data.get("name") or acct,
            "git_email": data.get("email") or "",
            "email": data.get("email") or "",
            "harness_auth_email": data.get("harness_auth_email") or "",
            "ssh_key": data.get("ssh_key") or "",
            "signing_key": data.get("signing_key") or "",
            "gh_account": data.get("gh_account") or "",
            "is_global": acct == global_active,
            "is_resolved": acct == resolved_acct,
        })

    scopes: List[str] = []
    try:
        from common.workspaces import list_queued_messages
        queued = list_queued_messages(repo_root)
        if queued.get("unscoped"):
            scopes.append("default")
        scopes.extend(sorted((queued.get("scoped") or {}).keys()))
    except Exception:
        pass

    eff_hat = (hat or env.get("PIXOS_HAT") or env.get("HAT_NAME") or "developer").strip()
    eff_harness = (harness or env.get("PIXOS_HARNESS") or "agent").strip()
    auth_acct = (env.get("PIXOS_HARNESS_AUTH_ACCOUNT") or env.get("PIX_AUTH_ACCOUNT") or "").strip()
    auth_email = (env.get("PIXOS_HARNESS_AUTH_EMAIL") or resolved.get("harness_auth_email") or "").strip()

    hat_identity: Dict[str, Any] = {}
    detected_model = ""
    session_telem: Dict[str, Any] = {}
    try:
        from common.agent_telemetry import (
            derive_hat_harness_git_identity,
            detect_harness_model,
            get_session_telemetry,
            record_session_heartbeat,
        )
        hat_identity = derive_hat_harness_git_identity(eff_hat, eff_harness)
        detected_model = detect_harness_model(eff_harness, pane_text=pane_text, env=env)
        eff_sess = (session_id or env.get("PIXOS_SESSION") or "").strip()
        if eff_sess:
            session_telem = record_session_heartbeat(
                eff_sess,
                hat=hat_identity.get("hat", eff_hat),
                harness=hat_identity.get("harness", eff_harness),
                model=detected_model,
                git_name=hat_identity.get("git_name", ""),
                git_email=hat_identity.get("git_email", ""),
                harness_auth_account=auth_acct,
                harness_auth_email=auth_email,
                active=True,
                source="trix-modal",
            )
        elif session_id:
            session_telem = get_session_telemetry(session_id) or {}
    except Exception:
        pass

    recent_commits = _load_recent_commits(repo_root, resolved.get("email") or "")

    return {
        "repo_root": repo_root,
        "resolved": resolved,
        "global_active": global_active,
        "options": options,
        "scopes": scopes,
        "hat_identity": hat_identity,
        "detected_model": detected_model,
        "harness_auth_account": auth_acct,
        "harness_auth_email": auth_email,
        "session_telemetry": session_telem,
        "recent_commits": recent_commits,
    }


def apply_git_auth(
    tmux_cmd_base: List[str],
    session: str,
    cwd: str,
    account: str,
    mode: str = "tmux",
) -> Tuple[bool, str]:
    """Apply a pix keyring identity to tmux session env, repo-local git config, or global config."""
    pix = _pix_bin()
    repo_root = _repo_root(cwd)

    if mode == "tmux":
        # Extract env exports from `pix keyring env --account <acct>`
        r = subprocess.run(
            [pix, "keyring", "env", "--account", account, "--path", repo_root],
            capture_output=True, text=True, timeout=3.0, check=False,
        )
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or "pix keyring env failed").strip()
        applied: List[str] = []
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line.startswith("export ") or "=" not in line:
                continue
            k, raw_v = line[7:].split("=", 1)
            if k in ("PIX_GIT_IDENTITY", "GH_TOKEN", "GIT_SSH_COMMAND"):
                try:
                    val = shlex.split(raw_v)[0]
                except Exception:
                    val = raw_v.strip("'\"")
                subprocess.run(
                    list(tmux_cmd_base) + ["set-environment", "-t", session, k, val],
                    capture_output=True, text=True, timeout=2.0, check=False,
                )
                applied.append(k)
        return True, f"Bound '{account}' to tmux session {session} ({', '.join(applied)})"

    if mode == "local":
        r = subprocess.run(
            [pix, "keyring", "use", account, "--local", repo_root],
            capture_output=True, text=True, timeout=3.0, check=False,
        )
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or "pix keyring use --local failed").strip()
        return True, f"Bound '{account}' to repo-local {os.path.basename(repo_root)}"

    if mode == "global":
        r = subprocess.run(
            [pix, "keyring", "use", account],
            capture_output=True, text=True, timeout=3.0, check=False,
        )
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or "pix keyring use failed").strip()
        return True, f"Activated '{account}' globally"

    return False, f"Unknown mode '{mode}'"


def approve_head_commit(cwd: str, account: Optional[str] = None) -> Tuple[bool, str]:
    """Promote and sign HEAD in *cwd* using `vc approve`."""
    repo_root = _repo_root(cwd)
    cmd = [_vc_bin(), "approve"]
    if account:
        cmd.extend(["--account", account])
    r = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, timeout=10.0, check=False)
    msg = (r.stdout or r.stderr or "").strip()
    return r.returncode == 0, msg or ("Approved & signed HEAD" if r.returncode == 0 else "vc approve failed")


def approve_unapproved_commits(
    cwd: str,
    account: Optional[str] = None,
    *,
    squash: bool = False,
) -> Tuple[bool, str]:
    """Approve & sign contiguous unreviewed agent commits in *cwd* via `vc approve --unapproved`."""
    repo_root = _repo_root(cwd)
    cmd = [_vc_bin(), "approve", "--unapproved"]
    if squash:
        cmd.append("--squash")
    if account:
        cmd.extend(["--account", account])
    r = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, timeout=15.0, check=False)
    msg = (r.stdout or r.stderr or "").strip()
    return r.returncode == 0, msg or ("Approved unreviewed commits" if r.returncode == 0 else "vc approve --unapproved failed")


_COL2_GIT_ID_CACHE: Dict[Tuple[str, str, str], Tuple[float, str]] = {}


def get_col2_git_identity_summary(
    cwd: str = "",
    *,
    hat: str = "",
    harness: str = "",
    node: str = "",
) -> str:
    """Fast 5s-cached git identity summary for trix 2nd column (never conflates harness_auth_email)."""
    import time
    cache_key = (cwd or "", hat or "", harness or "")
    now = time.monotonic()
    cached = _COL2_GIT_ID_CACHE.get(cache_key)
    if cached and (now - cached[0]) < 5.0:
        return cached[1]

    parts: List[str] = []
    if cwd and os.path.isdir(cwd):
        try:
            rn = subprocess.run(["git", "-C", cwd, "config", "--get", "user.name"],
                                capture_output=True, text=True, timeout=0.6, check=False)
            re_ = subprocess.run(["git", "-C", cwd, "config", "--get", "user.email"],
                                 capture_output=True, text=True, timeout=0.6, check=False)
            gn = (rn.stdout or "").strip()
            ge = (re_.stdout or "").strip()
            if gn or ge:
                parts.append(f"{gn or '?'} <{ge or '?'}>")
        except Exception:
            pass

    if hat or harness:
        try:
            from common.agent_telemetry import derive_hat_harness_git_identity, detect_harness_model
            ident = derive_hat_harness_git_identity(hat or "developer", harness or "agent", node=node or None)
            mdl = detect_harness_model(harness or "")
            agent_str = f"{ident['git_name']} <{ident['git_email']}>"
            if mdl:
                agent_str += f" [{mdl}]"
            if parts:
                summary = f"{parts[0]} | agent:{ident['git_name']}"
            else:
                summary = agent_str
        except Exception:
            summary = parts[0] if parts else f"{hat or 'developer'}@{harness or 'agent'}"
    else:
        summary = parts[0] if parts else "unconfigured"

    _COL2_GIT_ID_CACHE[cache_key] = (now, summary)
    return summary
