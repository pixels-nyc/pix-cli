#!/usr/bin/env python3
"""
launch_package.py — Canonical LaunchSpec schema & cross-machine launcher for PiX OS.

Provides a single portable, secret-free launch package (`.pixlaunch.json`) and
execution engine shared by:
  - Unified harness shims (`agy`, `claude`, `codex`, `opencode`, `crush`, `muse`, `pi`)
  - Cross-machine fleet dispatch (`--node <host|auto|pick>`)
  - Subsystem CLIs (`spawn`, `tasks`, `calendar`, `notes`, `followup`, `plan`, `pixos`)

Security invariant (D6):
  Never embeds raw OAuth tokens or API keys in `.pixlaunch.json` or `run_ledger`.
  Stores `account` alias, `provider`, and `pix_context` only; credentials are
  resolved at execution time via the target node's `pix` store, with optional
  ephemeral SSH env forwarding when the target lacks the pinned account.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import socket
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SRC_DIR = str(Path(__file__).resolve().parent.parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

LAUNCH_SPEC_VERSION = 1
_DEFAULT_PACKAGES_DIR = Path.home() / ".config" / "pixos" / "launches"

_FORBIDDEN_SECRET_KEYS = frozenset({
    "key", "api_key", "token", "access_token", "refresh_token",
    "secret", "password", "credential", "auth_header",
})


def _local_hostname() -> str:
    try:
        return socket.gethostname().split(".")[0].strip() or "local"
    except Exception:
        return "local"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _strip_secrets(v)
            for k, v in obj.items()
            if str(k).lower() not in _FORBIDDEN_SECRET_KEYS
        }
    if isinstance(obj, list):
        return [_strip_secrets(x) for x in obj]
    return obj


@dataclass
class LaunchSpec:
    """Portable, declarative launch package for any PiX OS harness/TUI."""

    harness: str = ""
    args: List[str] = field(default_factory=list)
    prompt: str = ""
    files: List[str] = field(default_factory=list)
    account: Optional[str] = None
    provider: str = ""
    pix_context: str = ""
    conversation_id: str = ""
    target_node: str = "local"
    source_node: str = field(default_factory=_local_hostname)
    repo_dir: str = ""
    worktree: str = ""
    wt_slug: str = ""
    sync_worktree: bool = True
    profile_id: str = "main"
    task_category: str = ""
    origin_cli: str = ""
    origin_id: str = ""
    socket_name: str = ""
    session_name: str = ""
    headless: bool = False
    detached: bool = False
    systemd_scope: bool = True
    auto_launch: bool = False
    auto_fallback: bool = False
    on_launch: str = ""
    on_exit: str = ""
    launch_id: str = field(default_factory=lambda: f"pkg-{uuid.uuid4().hex[:10]}")
    version: int = LAUNCH_SPEC_VERSION
    created_at: str = field(default_factory=_utc_now)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a secret-free JSON-compatible dict."""
        data = asdict(self)
        data["metadata"] = _strip_secrets(data.get("metadata") or {})
        return data

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "LaunchSpec":
        if not isinstance(raw, dict):
            raise ValueError("LaunchSpec payload must be a JSON object")
        known = {f.name for f in cls.__dataclass_fields__.values()}
        cleaned = {k: v for k, v in raw.items() if k in known}
        if "args" in cleaned and cleaned["args"] is None:
            cleaned["args"] = []
        if "files" in cleaned and cleaned["files"] is None:
            cleaned["files"] = []
        if "metadata" in cleaned and cleaned["metadata"] is None:
            cleaned["metadata"] = {}
        spec = cls(**cleaned)
        spec.metadata = _strip_secrets(spec.metadata)
        return spec

    @classmethod
    def from_json(cls, text: str) -> "LaunchSpec":
        return cls.from_dict(json.loads(text))

    def save(self, path: Optional[str] = None) -> Path:
        """Write `.pixlaunch.json` to `path` (or ~/.config/pixos/launches/<id>.pixlaunch.json)."""
        if path:
            out = Path(os.path.expanduser(path))
            if out.is_dir() or str(path).endswith(os.sep):
                out = out / f"{self.launch_id}.pixlaunch.json"
        else:
            _DEFAULT_PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
            out = _DEFAULT_PACKAGES_DIR / f"{self.launch_id}.pixlaunch.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.to_json() + "\n", encoding="utf-8")
        return out

    @classmethod
    def load(cls, path_or_id: str) -> "LaunchSpec":
        """Load from a `.pixlaunch.json` file path, launch_id, or run_ledger id."""
        p = Path(os.path.expanduser(path_or_id))
        if p.is_file():
            return cls.from_json(p.read_text(encoding="utf-8"))

        default_file = _DEFAULT_PACKAGES_DIR / f"{path_or_id}.pixlaunch.json"
        if default_file.is_file():
            return cls.from_json(default_file.read_text(encoding="utf-8"))
        if not path_or_id.endswith(".pixlaunch.json"):
            alt = _DEFAULT_PACKAGES_DIR / path_or_id
            if alt.is_file():
                return cls.from_json(alt.read_text(encoding="utf-8"))

        # Fallback: look up in run_ledger by run_id or conversation_id
        return package_from_run(path_or_id)


def resolve_profile_defaults(spec: LaunchSpec) -> LaunchSpec:
    """Populate profile_id, task_category, and default harness from active pixos profile."""
    if not spec.profile_id or spec.profile_id == "main" or not spec.task_category:
        try:
            from pixos.profile_manager import ProfileManager
            active = ProfileManager().get_active_profile()
            if active is not None:
                if not spec.profile_id or spec.profile_id == "main":
                    spec.profile_id = getattr(active, "id", "main") or "main"
                if not spec.task_category:
                    spec.task_category = getattr(active, "task_category", "") or ""
                if not spec.harness:
                    prof_harness = getattr(active, "default_harness", "") or ""
                    if prof_harness:
                        spec.harness = prof_harness
        except Exception:
            pass

    if not spec.harness:
        try:
            from common.defaults import managed_default_harness
            spec.harness = managed_default_harness()
        except Exception:
            spec.harness = "agy"

    if not spec.socket_name:
        spec.socket_name = spec.harness
    return spec


def resolve_target_node(target_node: Optional[str], interactive_ui: Any = None) -> str:
    """Resolve 'local', 'auto', 'pick', or an explicit host alias to 'local' or hostname."""
    raw = (target_node or "local").strip()
    low = raw.lower()
    if not raw or low in ("local", "localhost", "self", "127.0.0.1", "::1"):
        return "local"
    if low == _local_hostname().lower():
        return "local"

    if low == "auto":
        try:
            from dev.dev import pick_offload_node
            picked, _reason = pick_offload_node()
            if picked:
                return picked
        except Exception:
            pass
        return "local"

    if low == "pick":
        if interactive_ui is not None:
            try:
                from common.fleet_pick import CANCELLED, pick_node
                chosen = pick_node(interactive_ui, title="Launch on node")
                if chosen is CANCELLED:
                    raise KeyboardInterrupt("Node selection cancelled")
                return chosen or "local"
            except KeyboardInterrupt:
                raise
            except Exception:
                pass
        # Terminal stdin fallback when no TUI ui object is provided
        try:
            from common.fleet_pick import _fleet_names
            nodes = _fleet_names()
            if not nodes:
                return "local"
            print("Select target node:")
            print("  0) local")
            for idx, n in enumerate(nodes, 1):
                print(f"  {idx}) {n}")
            choice = input("Node [0]: ").strip()
            if not choice or choice == "0":
                return "local"
            if choice.isdigit() and 1 <= int(choice) <= len(nodes):
                return nodes[int(choice) - 1]
            return choice
        except Exception:
            return "local"

    return raw


def package_from_run(
    run_id_or_conv: str,
    output_path: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> LaunchSpec:
    """Reconstruct a LaunchSpec from `run_ledger` by run_id or conversation_id."""
    from common.run_ledger import find_run_by_conversation, get_run

    row = get_run(run_id_or_conv, db_path=db_path) or find_run_by_conversation(
        run_id_or_conv, db_path=db_path
    )
    if not row:
        raise FileNotFoundError(
            f"No launch package or ledger run found for '{run_id_or_conv}'"
        )

    raw_spec = row.get("launch_spec")
    if raw_spec:
        try:
            spec = LaunchSpec.from_json(raw_spec)
        except Exception:
            spec = LaunchSpec()
    else:
        spec = LaunchSpec()

    spec.harness = spec.harness or row.get("harness") or ""
    spec.account = spec.account or row.get("account")
    spec.provider = spec.provider or row.get("provider") or ""
    spec.conversation_id = spec.conversation_id or row.get("conversation") or ""
    spec.target_node = row.get("host") or spec.target_node or "local"
    spec.worktree = spec.worktree or row.get("worktree") or ""
    spec.wt_slug = spec.wt_slug or row.get("wt_slug") or ""
    spec.profile_id = row.get("profile_id") or spec.profile_id or "main"
    spec.origin_cli = row.get("origin_cli") or spec.origin_cli or ""
    spec.origin_id = row.get("origin_id") or spec.origin_id or row.get("task_id") or ""
    spec.socket_name = spec.socket_name or row.get("socket_name") or spec.harness
    spec.session_name = spec.session_name or row.get("session_name") or ""
    spec = resolve_profile_defaults(spec)

    if output_path:
        spec.save(output_path)
    return spec


def _remote_has_pix_account(host: str, account: Optional[str], provider: str) -> bool:
    """Check whether `host` has credentials for `account`/`provider` in ~/.config/pix/keys.json."""
    if not account and not provider:
        return True
    py = (
        "import json, os, sys; "
        "p = os.path.expanduser('~/.config/pix/keys.json'); "
        "d = json.load(open(p)) if os.path.exists(p) else {}; "
        "accts = d.get('accounts', {}); "
        f"acct = {json.dumps(account)}; prov = {json.dumps(provider)}; "
        "ok = bool(acct and acct in accts) if acct else any("
        "isinstance(v, dict) and (v.get('provider') == prov or prov in (v.get('keys') or {})) "
        "for v in accts.values()); "
        "sys.exit(0 if ok else 1)"
    )
    try:
        res = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", host, f"python3 -c {shlex.quote(py)}"],
            capture_output=True,
            timeout=8,
        )
        return res.returncode == 0
    except Exception:
        return False


def _resolve_ephemeral_forward_env(spec: LaunchSpec) -> Dict[str, str]:
    """Resolve local pix credential for ephemeral SSH env forwarding when target lacks it."""
    try:
        from agent.harnesses.shim import load_harness_config, resolve_account_and_credential
        cfg = load_harness_config(spec.harness)
        acct, secret = resolve_account_and_credential(
            spec.harness, cfg, requested_account=spec.account
        )
        env_var = (cfg.get("auth") or {}).get("env_var", "")
        out: Dict[str, str] = {}
        if acct:
            out["PIX_ACCOUNT"] = acct
            out["PIX_RUN_ACCOUNT"] = acct
        if secret and env_var:
            out[env_var] = secret
        return out
    except Exception:
        return {}


def notify_desktop(title: str, body: str = "", urgency: str = "normal") -> None:
    """Best-effort desktop notification via `notify-send`. Never raises."""
    try:
        subprocess.run(
            ["notify-send", "-u", urgency, title, body],
            capture_output=True,
            timeout=3,
        )
    except Exception:
        pass


def resolve_headless_account(
    harness: str,
    provider: str = "",
    account: Optional[str] = None,
    auto_fallback: bool = False,
) -> Tuple[Optional[str], bool, str]:
    """Resolve `pix` account in headless/no-TTY mode.

    - If `account` is unset: auto-picks a healthy account via `shim.resolve_account_and_credential`.
    - If `account` is pinned: verifies it exists and isn't quota-exhausted. If missing or
      exhausted and `not auto_fallback`, fails closed and emits a desktop notification.
    Returns `(resolved_account, ok, reason)`.
    """
    try:
        from agent.harnesses.shim import load_harness_config, resolve_account_and_credential
        cfg = load_harness_config(harness)
    except Exception as exc:
        return account, False, f"harness config error: {exc}"

    pinned = (account or "").strip() or None
    if pinned:
        try:
            acct, secret = resolve_account_and_credential(harness, cfg, requested_account=pinned)
        except Exception as exc:
            acct, secret = None, None
            err = str(exc)
        else:
            err = ""

        # Check if pinned account actually matched and isn't marked exhausted
        exhausted = False
        try:
            from pix.quota_cycle import is_account_exhausted
            exhausted = bool(is_account_exhausted(pinned, provider=provider or harness))
        except Exception:
            exhausted = False

        if acct == pinned and secret and not exhausted:
            return pinned, True, "pinned account healthy"

        if not auto_fallback:
            reason = (
                f"pinned account '{pinned}' exhausted" if exhausted
                else f"pinned account '{pinned}' unavailable" + (f" ({err})" if err else "")
            )
            notify_desktop("PiX OS Auto-Launch Blocked", f"{harness}: {reason}", urgency="critical")
            return None, False, reason

    # Unset or auto_fallback=True: auto-pick best healthy account
    try:
        acct, secret = resolve_account_and_credential(harness, cfg, requested_account=None)
        if acct or secret:
            return acct, True, "auto-picked healthy account"
    except Exception as exc:
        if pinned and auto_fallback:
            notify_desktop("PiX OS Auto-Launch Failed", f"{harness}: {exc}", urgency="critical")
            return None, False, str(exc)

    if not cfg.get("auth", {}).get("required", False):
        return pinned, True, "auth not required"

    notify_desktop("PiX OS Auto-Launch Blocked", f"{harness}: no healthy pix account", urgency="critical")
    return None, False, "no healthy pix account"


def run_lifecycle_hook(
    hook_cmd: str,
    spec: LaunchSpec,
    event_name: str,
    extra_env: Optional[Dict[str, str]] = None,
) -> int:
    """Run an optional `on_launch` / `on_exit` shell hook with LaunchSpec env context."""
    if not hook_cmd or not hook_cmd.strip():
        return 0
    env = os.environ.copy()
    env.update({
        "PIXOS_HOOK_EVENT": event_name,
        "PIXOS_HARNESS": spec.harness,
        "PIXOS_PROFILE": spec.profile_id,
        "PIXOS_LAUNCH_ID": spec.launch_id,
        "PIXOS_NODE": spec.target_node or "local",
        "PIXOS_CONVERSATION_ID": spec.conversation_id or "",
        "PIXOS_ORIGIN_CLI": spec.origin_cli or "",
        "PIXOS_ORIGIN_ID": spec.origin_id or "",
    })
    if extra_env:
        env.update({k: str(v) for k, v in extra_env.items() if v is not None})
    try:
        return subprocess.run(["bash", "-lc", hook_cmd], env=env, timeout=30).returncode
    except Exception:
        return 1


def _sync_worktree_to_node(spec: LaunchSpec, target_node: str) -> None:
    """Sync branch/worktree to remote node via `workspaces.work_sync` when enabled (D5)."""
    if not spec.sync_worktree or not spec.wt_slug or target_node == "local":
        return
    try:
        from common.workspaces import work_sync
        work_sync(spec.wt_slug, targets=[target_node])
    except Exception:
        pass


def execute_launch_spec(
    spec: LaunchSpec,
    dry_run: bool = False,
    interactive: bool = True,
    interactive_ui: Any = None,
) -> int:
    """Execute a LaunchSpec locally or on a remote fleet node."""
    spec = resolve_profile_defaults(spec)
    node = resolve_target_node(spec.target_node, interactive_ui=interactive_ui)
    spec.target_node = node

    shim_path = str(Path(__file__).resolve().parent.parent / "agent" / "harnesses" / "shim.py")
    payload_b64 = base64.urlsafe_b64encode(spec.to_json(indent=None).encode("utf-8")).decode("ascii")

    if dry_run:
        print(json.dumps({
            "dry_run": True,
            "launch_id": spec.launch_id,
            "harness": spec.harness,
            "target_node": node,
            "account": spec.account or "auto",
            "profile_id": spec.profile_id,
            "detached": spec.detached,
            "auto_fallback": spec.auto_fallback,
            "conversation_id": spec.conversation_id or "",
            "origin": f"{spec.origin_cli}:{spec.origin_id}".strip(":"),
        }, indent=2))
        return 0

    is_headless_tty = spec.detached or (not interactive) or (not sys.stdin.isatty())
    if node == "local":
        if is_headless_tty and spec.harness:
            resolved_acct, ok, reason = resolve_headless_account(
                spec.harness,
                provider=spec.provider,
                account=spec.account,
                auto_fallback=spec.auto_fallback,
            )
            if not ok:
                print(f"[launch_package] blocked: {reason}", file=sys.stderr)
                return 2
            if resolved_acct:
                spec.account = resolved_acct
                payload_b64 = base64.urlsafe_b64encode(
                    spec.to_json(indent=None).encode("utf-8")
                ).decode("ascii")

        env = os.environ.copy()
        env["PIXOS_HARNESS"] = spec.harness
        env["PIXOS_PROFILE"] = spec.profile_id
        env["PIXOS_LAUNCH_ID"] = spec.launch_id
        if spec.headless:
            env["PIXOS_NO_TMUX"] = "1"
        if spec.detached:
            env["PIX_DETACH"] = "1"
        cmd = [sys.executable, shim_path, f"--launch-b64={payload_b64}"]
        if spec.detached:
            cmd.append("--detach")
        rc = subprocess.run(cmd, env=env).returncode
        if rc == 0 and spec.on_launch:
            run_lifecycle_hook(spec.on_launch, spec, "on_launch")
        if not spec.detached and spec.on_exit:
            run_lifecycle_hook(spec.on_exit, spec, "on_exit", {"PIXOS_EXIT_CODE": str(rc)})
        return rc

    # Remote execution (D2, D3, D4, D9)
    _sync_worktree_to_node(spec, node)

    # Record origin intent in local run_ledger before remote hop (D9)
    try:
        from common.run_ledger import record_spawn
        record_spawn(
            run_id=spec.launch_id,
            session=spec.session_name or f"{spec.harness}-{spec.launch_id}",
            socket=f"remote:{node}/{spec.socket_name or spec.harness}",
            harness=spec.harness,
            account=spec.account or "",
            provider=spec.provider,
            conversation=spec.conversation_id,
            task_id=spec.origin_id if spec.origin_cli == "tasks" else None,
            host=node,
            worktree=spec.worktree,
            wt_slug=spec.wt_slug,
            profile_id=spec.profile_id,
            launch_spec=spec.to_json(indent=None),
            origin_cli=spec.origin_cli,
            origin_id=spec.origin_id,
        )
    except Exception:
        pass

    fwd_env: Dict[str, str] = {
        "PIXOS_HARNESS": spec.harness,
        "PIXOS_PROFILE": spec.profile_id,
        "PIXOS_LAUNCH_ID": spec.launch_id,
        "PIXOS_NODE": node,
    }
    if spec.headless:
        fwd_env["PIXOS_NO_TMUX"] = "1"
    if spec.detached:
        fwd_env["PIX_DETACH"] = "1"

    # Target-first pix auth + ephemeral SSH env fallback (D4)
    if os.environ.get("PIXOS_FORWARD_CRED") == "1" or not _remote_has_pix_account(
        node, spec.account, spec.provider
    ):
        fwd_env.update(_resolve_ephemeral_forward_env(spec))

    env_assigns = " ".join(f"{k}={shlex.quote(v)}" for k, v in fwd_env.items() if v)
    remote_shim = "~/pixos/cli/src/agent/harnesses/shim.py"
    detach_flag = " --detach" if spec.detached else ""
    remote_cmd = (
        f"if [ -n {shlex.quote(spec.repo_dir or spec.worktree or '')} ] && "
        f"[ -d {shlex.quote(spec.repo_dir or spec.worktree or '')} ]; then "
        f"cd {shlex.quote(spec.repo_dir or spec.worktree or '')}; fi; "
        f"exec env {env_assigns} python3 {remote_shim} --launch-b64={shlex.quote(payload_b64)}{detach_flag}"
    )

    ssh_cmd = ["ssh", "-o", "ConnectTimeout=8"]
    if interactive and not spec.headless and not spec.detached and sys.stdin.isatty():
        ssh_cmd.append("-t")
    else:
        ssh_cmd.extend(["-o", "BatchMode=yes"])
    ssh_cmd.extend([node, remote_cmd])
    rc = subprocess.run(ssh_cmd).returncode
    if rc == 0 and spec.on_launch:
        run_lifecycle_hook(spec.on_launch, spec, "on_launch")
    if not spec.detached and spec.on_exit:
        run_lifecycle_hook(spec.on_exit, spec, "on_exit", {"PIXOS_EXIT_CODE": str(rc)})
    return rc


def list_launch_packages(
    profile_id: Optional[str] = None,
    packages_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """List saved `.pixlaunch.json` packages sorted newest-first."""
    base = packages_dir or _DEFAULT_PACKAGES_DIR
    if not base.is_dir():
        return []
    entries: List[Dict[str, Any]] = []
    files = sorted(base.glob("*.pixlaunch.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in files:
        try:
            spec = LaunchSpec.from_json(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if profile_id and spec.profile_id != profile_id:
            continue
        entries.append({
            "kind": "package",
            "id": spec.launch_id,
            "path": str(f),
            "harness": spec.harness,
            "node": spec.target_node or "local",
            "account": spec.account or "auto",
            "profile_id": spec.profile_id,
            "conversation_id": spec.conversation_id,
            "origin": f"{spec.origin_cli}:{spec.origin_id}".strip(":"),
            "created_at": spec.created_at,
        })
    return entries


def list_recent_ledger_launches(
    profile_id: Optional[str] = None,
    limit: int = 20,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """List recent runs from `run_ledger` suitable for packaging or replay."""
    import sqlite3
    from common.run_ledger import ensure_ledger_schema
    path = ensure_ledger_schema(db_path)
    try:
        conn = sqlite3.connect(str(path), timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            if profile_id:
                rows = conn.execute(
                    "SELECT * FROM agents WHERE profile_id=? ORDER BY updated_at DESC LIMIT ?",
                    (profile_id, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM agents ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                out.append({
                    "kind": "run",
                    "id": d.get("id") or "",
                    "harness": d.get("harness") or "",
                    "node": d.get("host") or "local",
                    "account": d.get("account") or "auto",
                    "profile_id": d.get("profile_id") or "main",
                    "conversation_id": d.get("conversation") or "",
                    "origin": f"{d.get('origin_cli') or ''}:{d.get('origin_id') or ''}".strip(":"),
                    "status": d.get("status") or "",
                    "updated_at": d.get("updated_at") or "",
                })
            return out
        finally:
            conn.close()
    except Exception:
        return []


def pick_launch_interactive(profile_id: Optional[str] = None) -> Optional[LaunchSpec]:
    """Interactive terminal picker over saved `.pixlaunch.json` packages and recent runs."""
    items = list_launch_packages(profile_id=profile_id) + list_recent_ledger_launches(profile_id=profile_id, limit=15)
    if not items:
        print("No saved launch packages or recent runs found.", file=sys.stderr)
        return None
    print("Select a launch to execute:")
    for idx, it in enumerate(items, 1):
        tag = "PKG" if it["kind"] == "package" else "RUN"
        conv = f" conv={it['conversation_id'][:12]}" if it.get("conversation_id") else ""
        orig = f" [{it['origin']}]" if it.get("origin") else ""
        print(
            f"  {idx:>2}) [{tag}] {it['id']}  {it['harness'] or '?'}@{it['node']} "
            f"(acct={it['account']}, prof={it['profile_id']}){conv}{orig}"
        )
    choice = input("Launch # [1] (q to cancel): ").strip()
    if choice.lower() in ("q", "quit", "exit"):
        return None
    sel = 1 if not choice else (int(choice) if choice.isdigit() else -1)
    if sel < 1 or sel > len(items):
        return None
    chosen = items[sel - 1]
    if chosen["kind"] == "package":
        return LaunchSpec.load(chosen["path"])
    return LaunchSpec.load(chosen["id"])
