#!/usr/bin/env python3
"""
shim.py - Unified PiX OS Harness Shim (argv[0]-dispatched).

Standardizes the interactive terminal flow pioneered by `agy` across all
harnesses and TUIs (`agy`, `claude`, `codex`, `opencode`, `crush`, `muse`,
`pi`, `grok`, etc.):
  1. Headless / nested / --naked / PIXOS_NO_TMUX=1 bypass check.
  2. Recursion-safe upstream binary resolution.
  3. Account selection + usage polling / quota_cycle failover + pix auth.
  4. Manifest-driven isolation_mode ("env" | "temp_home" | "native").
  5. Dedicated-socket zero-bloat tmux wrap (status off, pane-border-status off,
     destroy-unattached off) + run_ledger + optional systemd-run scope.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SRC_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from agent.harnesses.flows import load_flow


def get_wrapper_dirs() -> List[str]:
    """Return wrapper directories excluded when resolving upstream binaries."""
    dirs = [
        os.path.dirname(os.path.realpath(__file__)),
        os.path.expanduser("~/.local/bin"),
    ]
    try:
        repo_root = Path(__file__).resolve().parents[3]
        dirs.append(str(repo_root / "cli" / "bin"))
    except Exception:
        pass
    return [os.path.abspath(d) for d in dirs]


def find_upstream_binary(harness_name: str, binary_name: Optional[str] = None) -> Optional[str]:
    """Locate the real upstream binary, excluding PiX OS shim directories."""
    env_key = f"{harness_name.upper().replace('-', '_')}_UPSTREAM_BIN"
    override = os.environ.get(env_key)
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override

    cand = binary_name or harness_name
    # Support `<bin>.bin` convention (used by agy.bin)
    local_bin_dot_bin = os.path.join(os.path.expanduser("~/.local/bin"), f"{cand}.bin")
    if os.path.isfile(local_bin_dot_bin) and os.access(local_bin_dot_bin, os.X_OK):
        return local_bin_dot_bin

    excluded = set(get_wrapper_dirs())
    for entry in os.environ.get("PATH", "").split(os.path.pathsep):
        if not entry:
            continue
        abs_entry = os.path.abspath(entry)
        if abs_entry in excluded:
            continue
        candidate_path = os.path.join(abs_entry, cand)
        if os.path.isfile(candidate_path) and os.access(candidate_path, os.X_OK):
            return candidate_path
    return None


def load_harness_config(harness_name: str) -> Dict[str, Any]:
    """Load auth/tmux/binary config from the harness registry with safe defaults."""
    defaults: Dict[str, Any] = {
        "name": harness_name,
        "binary": harness_name,
        "tui_mode": "repl",
        "flow_module": None,
        "auth": {
            "provider": "",
            "env_var": "",
            "isolation_mode": "env",
            "account_select": "auto_quota",
            "min_headroom": 20.0,
            "quota_holders": [],
        },
        "tmux": {
            "socket": harness_name,
            "chrome": "zero_bloat",
            "destroy_unattached": False,
            "headless_flags": ["-p", "--prompt", "-h", "--help", "-v", "--version", "--list-sessions"],
            "systemd_scope": True,
            "systemd_slice": f"{harness_name}.slice",
        },
    }
    try:
        from agent.harnesses.registry import get_harness
        h = get_harness(harness_name)
        if h is not None:
            defaults["name"] = getattr(h, "name", harness_name)
            defaults["binary"] = getattr(h, "binary", harness_name)
            defaults["tui_mode"] = getattr(h, "tui_mode", "repl")
            defaults["flow_module"] = getattr(h, "flow_module", None)
            if isinstance(getattr(h, "auth", None), dict):
                defaults["auth"].update(h.auth)
            if isinstance(getattr(h, "tmux", None), dict):
                defaults["tmux"].update(h.tmux)
    except Exception:
        pass
    return defaults


def parse_shim_args(args: List[str]) -> Tuple[Optional[str], List[str]]:
    """Extract `--account` / `--account=...` and return (account, clean_args)."""
    opts = parse_shim_options(args)
    return opts["account"], opts["clean_args"]


def parse_shim_options(args: List[str]) -> Dict[str, Any]:
    """Extract PiX OS wrapper flags (--account, --node, --package, --launch) cleanly."""
    account: Optional[str] = None
    node: Optional[str] = None
    package_path: Optional[str] = None
    package_requested = False
    package_only = False
    launch_ref: Optional[str] = None
    launch_b64: Optional[str] = None
    detach = False
    clean: List[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--account="):
            account = arg.split("=", 1)[1]
        elif arg == "--account" and i + 1 < len(args):
            account = args[i + 1]
            i += 1
        elif arg.startswith("--node="):
            node = arg.split("=", 1)[1]
        elif arg == "--node" and i + 1 < len(args):
            node = args[i + 1]
            i += 1
        elif arg.startswith("--package="):
            package_requested = True
            package_path = arg.split("=", 1)[1]
        elif arg == "--package":
            package_requested = True
            if i + 1 < len(args) and not args[i + 1].startswith("-"):
                package_path = args[i + 1]
                i += 1
        elif arg == "--package-only":
            package_requested = True
            package_only = True
        elif arg.startswith("--launch="):
            launch_ref = arg.split("=", 1)[1]
        elif arg == "--launch" and i + 1 < len(args):
            launch_ref = args[i + 1]
            i += 1
        elif arg.startswith("--launch-b64="):
            launch_b64 = arg.split("=", 1)[1]
        elif arg == "--detach":
            detach = True
        else:
            clean.append(arg)
        i += 1
    return {
        "account": account,
        "node": node,
        "package_requested": package_requested,
        "package_path": package_path,
        "package_only": package_only,
        "launch_ref": launch_ref,
        "launch_b64": launch_b64,
        "detach": detach,
        "clean_args": clean,
    }


def is_headless_invocation(args: List[str], headless_flags: List[str]) -> bool:
    """True when the invocation is non-interactive or explicitly naked."""
    if os.environ.get("PIXOS_NO_TMUX") or os.environ.get("AGY_NO_TMUX"):
        return True
    if "--naked" in args:
        return True
    flag_set = set(headless_flags)
    return any(a in flag_set or a.startswith("--prompt=") for a in args)


def _read_pix_store() -> Dict[str, Any]:
    keys_path = os.path.expanduser("~/.config/pix/keys.json")
    if not os.path.exists(keys_path):
        return {}
    try:
        with open(keys_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def resolve_account_and_credential(
    harness_name: str,
    cfg: Dict[str, Any],
    requested_account: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Resolve (account_name, secret_value) via pix store + quota_cycle failover.
    Returns (None, None) when isolation_mode == 'native' or no secret is stored.
    """
    auth = cfg.get("auth", {})
    isolation = auth.get("isolation_mode", "env")
    provider = auth.get("provider", "")
    env_var = auth.get("env_var", "")

    if isolation == "native" or not provider:
        return requested_account, None

    if env_var and os.environ.get(env_var):
        return requested_account or os.environ.get("PIX_ACCOUNT"), os.environ.get(env_var)

    store = _read_pix_store()
    accounts = store.get("accounts", {})
    matching = [
        acct for acct, entry in accounts.items()
        if isinstance(entry, dict) and (
            entry.get("provider") == provider
            or provider in (entry.get("keys") or {})
        )
    ]

    chosen = requested_account
    if not chosen:
        active_map = store.get("active", {})
        chosen = active_map.get(provider) or (matching[0] if matching else None)

    # Quota-aware failover when multiple accounts or quota_holders exist
    if auth.get("account_select") == "auto_quota" and len(matching) > 1:
        try:
            scripts_dir = os.path.expanduser("~/system-configuration/scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import quota_cycle as qc
            holders = auth.get("quota_holders") or matching
            ranked = qc.rank_holders(holders)
            min_hr = float(auth.get("min_headroom", 20.0))
            if ranked:
                best, best_score, _ = ranked[0]
                if chosen and any(h == chosen and s <= min_hr for h, s, _ in ranked):
                    if best != chosen and best_score > min_hr:
                        print(
                            f"[\033[33m{harness_name} failover\033[0m] Account '{chosen}' low headroom; routing to '{best}'.",
                            file=sys.stderr,
                        )
                        chosen = best
        except Exception:
            pass

    if not chosen or chosen not in accounts:
        return chosen, None

    entry = accounts[chosen]
    secret = None
    if isinstance(entry, dict):
        secret = entry.get("key") or (entry.get("keys") or {}).get(provider)
    return chosen, secret


def build_systemd_cmd(
    harness_name: str,
    cfg: Dict[str, Any],
    cmd: List[str],
    env: Dict[str, str],
) -> List[str]:
    """Wrap command in `systemd-run --user --scope` when enabled and available."""
    tmux_cfg = cfg.get("tmux", {})
    if os.environ.get("PIXOS_SKIP_SYSTEMD") == "1" or os.environ.get("AGY_SKIP_SYSTEMD") == "1":
        return cmd
    if not tmux_cfg.get("systemd_scope", True):
        return cmd
    if sys.platform != "linux":
        return cmd
    systemd_run = shutil.which("systemd-run")
    if not systemd_run:
        return cmd
    uid = str(os.getuid())
    dbus_sock = f"/run/user/{uid}/bus"
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and not os.path.exists(dbus_sock):
        return cmd

    slice_name = tmux_cfg.get("systemd_slice") or f"{harness_name}.slice"
    fwd_vars = [
        "DBUS_SESSION_BUS_ADDRESS",
        "WAYLAND_DISPLAY",
        "DISPLAY",
        "XDG_RUNTIME_DIR",
        "NIRI_SOCKET",
        "SSH_AUTH_SOCK",
        "PIX_ACCOUNT",
        "PIX_RUN_ACCOUNT",
        "PIX_RUN_BIN",
        "PIX_RUN_PROVIDER",
        "PIX_RUN_CONVERSATION",
        "PIXOS_PROFILE",
        "PIXOS_LAUNCH_ID",
    ]
    setenv_flags: List[str] = []
    for k in fwd_vars:
        val = env.get(k) or os.environ.get(k)
        if val:
            setenv_flags.append(f"--setenv={k}={val}")
    return [systemd_run, "--user", "--scope", f"--slice={slice_name}", "--quiet", "--same-dir"] + setenv_flags + cmd


def _decode_launch_b64(payload_b64: str):
    import base64
    from common.launch_package import LaunchSpec
    raw = base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8")
    return LaunchSpec.from_json(raw)


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv if argv is None else argv)
    opts = parse_shim_options(raw_argv[1:])

    spec = None
    if opts["launch_b64"]:
        spec = _decode_launch_b64(opts["launch_b64"])
    elif opts["launch_ref"]:
        from common.launch_package import LaunchSpec
        spec = LaunchSpec.load(opts["launch_ref"])

    harness_name = (
        (spec.harness if spec and spec.harness else None)
        or os.environ.get("PIXOS_HARNESS")
        or os.path.basename(raw_argv[0])
    )
    cfg = load_harness_config(harness_name)
    flow = load_flow(harness_name, cfg)

    clean_args = list(spec.args) if (spec and spec.args) else []
    clean_args.extend(opts["clean_args"])
    if spec and spec.prompt and spec.prompt not in clean_args:
        clean_args.append(spec.prompt)
    clean_args = flow.normalize_args(clean_args)

    account_arg = opts["account"] or (spec.account if spec else None)
    requested_node = opts["node"] or (spec.target_node if spec else None)

    # Package or remote-node dispatch before local binary resolution
    if requested_node or opts["package_requested"]:
        from common.launch_package import (
            LaunchSpec,
            execute_launch_spec,
            resolve_profile_defaults,
            resolve_target_node,
        )
        conv_hint = (spec.conversation_id if spec else "") or flow.extract_conversation_id(clean_args, os.environ)
        pkg = spec or LaunchSpec(
            harness=harness_name,
            args=clean_args,
            account=account_arg,
            provider=(cfg.get("auth") or {}).get("provider", ""),
            conversation_id=conv_hint,
            target_node=requested_node or "local",
            repo_dir=os.getcwd(),
            profile_id=os.environ.get("PIXOS_PROFILE") or "main",
            origin_cli="shim",
        )
        if account_arg:
            pkg.account = account_arg
        if requested_node:
            pkg.target_node = requested_node
        pkg = resolve_profile_defaults(pkg)

        if opts["package_requested"]:
            saved = pkg.save(opts["package_path"])
            print(f"Packaged launch: {saved}", file=sys.stderr)
            if opts["package_only"]:
                return 0

        resolved_node = resolve_target_node(pkg.target_node)
        if resolved_node != "local":
            pkg.target_node = resolved_node
            return execute_launch_spec(pkg)

    upstream = find_upstream_binary(harness_name, cfg.get("binary"))
    if not upstream:
        print(f"Error: upstream binary for '{harness_name}' not found on PATH.", file=sys.stderr)
        return 127

    headless_flags = cfg.get("tmux", {}).get("headless_flags", [])
    if any(a in ("-h", "--help", "-v", "--version") for a in clean_args):
        return subprocess.run([upstream] + clean_args).returncode

    conv_id = flow.extract_conversation_id(clean_args, os.environ) or (spec.conversation_id if spec else "")
    mapped_acct = account_arg or flow.resolve_mapped_account(conv_id)
    account, secret = resolve_account_and_credential(harness_name, cfg, requested_account=mapped_acct)
    if account and conv_id:
        flow.bind_conversation_account(conv_id, account)

    auth_cfg = cfg.get("auth", {})
    run_env = os.environ.copy()
    if account:
        run_env["PIX_ACCOUNT"] = account
        run_env["PIX_RUN_ACCOUNT"] = account
    if auth_cfg.get("provider"):
        run_env["PIX_RUN_PROVIDER"] = auth_cfg["provider"]
    if conv_id:
        run_env["PIX_RUN_CONVERSATION"] = conv_id

    profile_id = (spec.profile_id if spec else None) or run_env.get("PIXOS_PROFILE") or ""
    if not profile_id:
        try:
            from common.launch_package import LaunchSpec, resolve_profile_defaults
            profile_id = resolve_profile_defaults(LaunchSpec(harness=harness_name)).profile_id
        except Exception:
            profile_id = "main"
    run_env["PIXOS_PROFILE"] = profile_id
    if spec and spec.launch_id:
        run_env.setdefault("PIXOS_LAUNCH_ID", spec.launch_id)

    run_env, iso_handle = flow.prepare_env_and_isolation(account, secret, run_env, conv_id=conv_id)
    launch_cmd = build_systemd_cmd(harness_name, cfg, [upstream] + clean_args, run_env)

    spec_json = spec.to_json(indent=None) if spec else ""
    origin_cli = spec.origin_cli if spec else "shim"
    origin_id = spec.origin_id if spec else ""
    launch_id = spec.launch_id if spec else run_env.get("PIXOS_LAUNCH_ID")

    tmux_cfg = cfg.get("tmux", {})
    detach = bool(opts.get("detach") or (spec and spec.detached) or os.environ.get("PIX_DETACH") == "1")
    try:
        from agent.harnesses.zero_bloat_runner import run_harness_zero_bloat, run_direct_foreground
        if is_headless_invocation(clean_args, headless_flags) or (os.environ.get("TMUX") and not detach):
            return run_direct_foreground(
                harness_name,
                launch_cmd,
                env=run_env,
                provider=auth_cfg.get("provider") or harness_name,
                conversation_id=conv_id,
                profile_id=profile_id,
                launch_spec=spec_json,
                origin_cli=origin_cli,
                origin_id=origin_id,
                run_id_override=launch_id,
            )
        return run_harness_zero_bloat(
            harness_name,
            launch_cmd,
            env=run_env,
            socket_name=(spec.socket_name if spec and spec.socket_name else None) or tmux_cfg.get("socket") or harness_name,
            destroy_unattached=bool(tmux_cfg.get("destroy_unattached", False)),
            provider=auth_cfg.get("provider") or harness_name,
            headless_flags=headless_flags,
            conversation_id=conv_id,
            profile_id=profile_id,
            launch_spec=spec_json,
            origin_cli=origin_cli,
            origin_id=origin_id,
            run_id_override=launch_id,
            detach=detach,
        )
    finally:
        flow.cleanup_isolation(iso_handle, conv_id=conv_id, account=account)


if __name__ == "__main__":
    sys.exit(main())
