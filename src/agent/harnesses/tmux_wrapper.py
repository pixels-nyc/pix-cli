"""Shared modular tmux + /pix usage wrapper for PiX OS agent harnesses.

Provides the canonical Stage-1 bare-terminal launch contract across all TUI
harnesses (`agy`, `muse`, `claude`, `codex`, `pi`, `opencode`, `crush`, `grok`):
  1. Interactive tmux auto-wrapping on ~/.config/tmux/sockets/<harness>
     (honoring PIX_SOCKET_DIR) with persistent zero-bloat chrome:
     `destroy-unattached off`, `status off`, `pane-border-status off`.
  2. Unique session per launch: `<harness>-<conv[:8]>` when resuming a known
     conversation ID, else `<harness>-<pid>`.
  3. Spawn-time `PIX_RUN_*` environment stamping (`-e`) and `agents.db`
     run-ledger registration (`common.run_ledger.record_spawn` / `record_stop`).
  4. Fast, non-blocking cache-only `/usage` warning check (opt-out via
     `PIX_USAGE_CHECK=0`).
  5. Safe upstream binary resolution excluding ~/.local/bin and cli/bin
     to prevent recursive wrapper loops.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

HEADLESS_FLAGS = {
    "-p", "--prompt", "-h", "--help", "-v", "--version", "--list-sessions",
}

BYPASS_FLAGS = {"--no-tmux", "--naked"}

UPSTREAM_FALLBACK_DIRS = (
    "~/.npm-global/bin",
    "~/.local/share/pi",
    "~/.opencode/bin",
    "~/go/bin",
    "~/.grok/bin",
)

DEFAULT_PROVIDERS: Dict[str, str] = {
    "agy": "antigravity",
    "muse": "meta",
    "claude": "anthropic",
    "codex": "openai",
    "pi": "pi",
    "opencode": "opencode",
    "crush": "crush",
    "grok": "xai",
}


def _real_home(home: Optional[str] = None) -> str:
    if home:
        return home
    return os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")


def tmux_socket_path(harness: str, *, socket_name: Optional[str] = None, home: Optional[str] = None) -> str:
    sock_dir = os.environ.get("PIX_SOCKET_DIR") or os.path.join(
        _real_home(home), ".config", "tmux", "sockets"
    )
    return os.path.join(sock_dir, socket_name or harness)


def resolve_provider(harness: str, explicit_provider: Optional[str] = None) -> str:
    if explicit_provider:
        return explicit_provider
    if os.environ.get("PIX_RUN_PROVIDER"):
        return os.environ["PIX_RUN_PROVIDER"]
    try:
        from agent.harnesses.registry import get_harness
        h = get_harness(harness)
        if h is not None:
            auth = getattr(h, "auth", None)
            if isinstance(auth, dict) and auth.get("provider"):
                return str(auth["provider"])
            prov = getattr(h, "provider", None)
            if prov:
                return str(prov)
    except Exception:
        pass
    return DEFAULT_PROVIDERS.get(harness, harness)


def get_pix_usage_harnesses() -> set[str]:
    """Return harnesses with a configured auth/usage provider from registry."""
    try:
        from agent.harnesses.registry import list_harnesses
        names = {
            h.name for h in list_harnesses()
            if getattr(h, "auth_provider", lambda: None)()
        }
        if names:
            return names
    except Exception:
        pass
    return {"agy", "claude", "codex", "muse", "pi", "opencode", "crush", "grok"}


# Harnesses that have a /pix quota or usage provider worth checking on startup.
PIX_USAGE_HARNESSES = get_pix_usage_harnesses()


def _excluded_wrapper_dirs() -> set[str]:
    home = Path(_real_home())
    repo_bin = Path(__file__).resolve().parents[3] / "bin"
    return {
        os.path.abspath(str(home / ".local" / "bin")),
        os.path.abspath(str(repo_bin)),
    }


def find_upstream_binary(
    harness: str,
    extra_fallbacks: Optional[List[str]] = None,
) -> Optional[str]:
    """Locate the real upstream binary for `harness`, avoiding wrapper recursion."""
    excluded = _excluded_wrapper_dirs()

    def _is_valid(path_str: str) -> bool:
        if not path_str or not os.path.isfile(path_str) or not os.access(path_str, os.X_OK):
            return False
        parent = os.path.abspath(os.path.dirname(path_str))
        if parent in excluded:
            return False
        resolved_parent = os.path.abspath(os.path.dirname(os.path.realpath(path_str)))
        if resolved_parent in excluded:
            return False
        return True

    # 1. Explicit <harness>-upstream override (may live in ~/.local/bin)
    upstream_override = shutil.which(f"{harness}-upstream")
    if upstream_override and os.access(upstream_override, os.X_OK):
        return upstream_override

    # 2. Filtered PATH lookup
    path_entries = [
        p for p in os.environ.get("PATH", "").split(os.pathsep)
        if p and os.path.abspath(p) not in excluded
    ]
    for entry in path_entries:
        cand = os.path.join(entry, harness)
        if _is_valid(cand):
            return cand

    # 3. Known upstream installation directories
    for raw_dir in list(UPSTREAM_FALLBACK_DIRS) + list(extra_fallbacks or []):
        cand = os.path.join(os.path.expanduser(raw_dir), harness)
        if _is_valid(cand):
            return cand

    return None


def check_pix_usage_nonblocking(
    harness: str,
    *,
    account: Optional[str] = None,
    home: Optional[str] = None,
) -> Optional[str]:
    """Fast, non-blocking /pix usage check (cache-only); returns warning text or None."""
    if os.environ.get("PIX_USAGE_CHECK") == "0":
        return None
    try:
        from agent.harnesses.usage_helper import get_startup_usage_warning
        return get_startup_usage_warning(harness, account=account, home=home)
    except Exception:
        return None


def _lazy_extract_conv_id(harness: str, args: List[str]) -> Optional[str]:
    """Lazily load the harness flow driver to normalize its conversation ID."""
    if not args and not os.environ.get("PIX_RUN_CONVERSATION"):
        return None
    try:
        from agent.harnesses.flows import load_flow
        flow = load_flow(harness, {})
        return flow.extract_conversation_id(args, os.environ)
    except Exception:
        return os.environ.get("PIX_RUN_CONVERSATION")


def strip_tmux_bypass_flags(args: List[str]) -> Tuple[List[str], bool]:
    """Return (cleaned_args, bypass_requested) stripping --no-tmux and --naked."""
    bypass = False
    clean: List[str] = []
    for a in args:
        if a in BYPASS_FLAGS:
            bypass = True
        else:
            clean.append(a)
    return clean, bypass


def should_wrap_tmux(
    harness: str,
    args: List[str],
    *,
    skip_subcommands: Tuple[str, ...] = (),
    env: Optional[Dict[str, str]] = None,
    stdin_tty: Optional[bool] = None,
    stdout_tty: Optional[bool] = None,
) -> bool:
    """Return True if this invocation should be wrapped in a persistent tmux session."""
    e = os.environ if env is None else env
    clean_args, bypass_flag = strip_tmux_bypass_flags(args)
    env_key = f"{harness.upper().replace('-', '_')}_NO_TMUX"
    if (
        e.get("TMUX")
        or e.get("PIXOS_NO_TMUX") == "1"
        or e.get(env_key) == "1"
        or bypass_flag
    ):
        return False

    in_tty = sys.stdin.isatty() if stdin_tty is None else stdin_tty
    out_tty = sys.stdout.isatty() if stdout_tty is None else stdout_tty
    if not (in_tty and out_tty):
        return False

    if clean_args and clean_args[0] in skip_subcommands:
        return False
    if any(a in HEADLESS_FLAGS or a.startswith("--prompt=") for a in clean_args):
        return False

    return True


def record_harness_spawn(
    harness: str,
    session: str,
    socket_name: str,
    *,
    run_id: Optional[str] = None,
    account: Optional[str] = None,
    provider: Optional[str] = None,
    conv_id: Optional[str] = None,
    origin_cli: str = "terminal",
) -> str:
    """Best-effort spawn registration in agents.db; returns the run_id."""
    rid = run_id or f"{harness}-{os.getpid()}-{int(time.time())}"
    try:
        from common.run_ledger import record_spawn
        record_spawn(
            run_id=rid,
            session=session,
            socket=socket_name,
            harness=harness,
            account=account or os.environ.get("PIX_RUN_ACCOUNT") or os.environ.get("PIX_ACCOUNT") or "",
            provider=resolve_provider(harness, provider),
            conversation=conv_id or os.environ.get("PIX_RUN_CONVERSATION") or "",
            loop_mode="manual",
            host="local",
            origin_cli=origin_cli,
        )
    except Exception:
        pass
    return rid


def record_harness_stop(run_id: Optional[str], returncode: int = 0) -> None:
    """Best-effort completion update in agents.db."""
    if not run_id:
        return
    try:
        from common.run_ledger import record_stop
        record_stop(run_id, exit_status="completed" if returncode == 0 else "failed")
    except Exception:
        pass


def maybe_wrap_tmux(
    harness: str,
    argv0: str,
    args: List[str],
    *,
    socket_name: Optional[str] = None,
    skip_subcommands: Tuple[str, ...] = (),
    conv_id: Optional[str] = None,
    account: Optional[str] = None,
    provider: Optional[str] = None,
    cwd: Optional[str] = None,
    home: Optional[str] = None,
) -> List[str]:
    """Wrap interactive TTY invocations into a persistent zero-bloat tmux session.

    Returns cleaned args (with `--no-tmux` / `--naked` stripped) when continuing
    in-process; otherwise execs into `tmux attach-session` and does not return.
    """
    clean_args, bypass_flag = strip_tmux_bypass_flags(args)

    resolved_conv = conv_id or _lazy_extract_conv_id(harness, clean_args)
    if resolved_conv and not os.environ.get("PIX_RUN_CONVERSATION"):
        os.environ["PIX_RUN_CONVERSATION"] = resolved_conv

    if bypass_flag or not should_wrap_tmux(
        harness, clean_args, skip_subcommands=skip_subcommands
    ):
        return clean_args

    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return clean_args

    sname = socket_name or harness
    sock = tmux_socket_path(harness, socket_name=sname, home=home)
    os.makedirs(os.path.dirname(sock), exist_ok=True)

    sess = f"{harness}-{resolved_conv[:8]}" if resolved_conv else f"{harness}-{os.getpid()}"
    resolved_provider = resolve_provider(harness, provider)
    resolved_account = account or os.environ.get("PIX_RUN_ACCOUNT") or os.environ.get("PIX_ACCOUNT") or ""
    reexec = shlex.join([os.path.abspath(argv0)] + clean_args)

    new_cmd = [
        tmux_bin, "-S", sock, "new-session", "-d",
        "-s", sess, "-c", cwd or os.getcwd(),
        "-e", f"PIX_RUN_BIN={harness}",
        "-e", f"PIX_RUN_PROVIDER={resolved_provider}",
    ]
    if resolved_account:
        new_cmd += ["-e", f"PIX_RUN_ACCOUNT={resolved_account}"]
    if resolved_conv:
        new_cmd += ["-e", f"PIX_RUN_CONVERSATION={resolved_conv}"]
    new_cmd.append(reexec)

    res = subprocess.run(new_cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 and resolved_conv:
        # Handle collision if a session for this conversation prefix already exists
        sess = f"{harness}-{resolved_conv[:8]}-{os.getpid()}"
        new_cmd[new_cmd.index("-s") + 1] = sess
        res = subprocess.run(new_cmd, capture_output=True, text=True, check=False)

    if res.returncode == 0:
        subprocess.run(
            [tmux_bin, "-S", sock, "set-option", "-t", sess, "destroy-unattached", "off"],
            capture_output=True, check=False,
        )
        subprocess.run(
            [tmux_bin, "-S", sock, "set-option", "-t", sess, "status", "off"],
            capture_output=True, check=False,
        )
        subprocess.run(
            [tmux_bin, "-S", sock, "set-option", "-t", sess, "pane-border-status", "off"],
            capture_output=True, check=False,
        )
        record_harness_spawn(
            harness,
            session=sess,
            socket_name=sname,
            account=resolved_account,
            provider=resolved_provider,
            conv_id=resolved_conv,
        )
        os.execvp(tmux_bin, [tmux_bin, "-S", sock, "attach-session", "-t", sess])

    return clean_args


def run_harness_wrapper(
    harness: str,
    argv: Optional[List[str]] = None,
    *,
    preflight_hook: Optional[Callable[[], None]] = None,
    skip_subcommands: Tuple[str, ...] = (),
) -> int:
    """Shared entrypoint for wrapped agent harnesses."""
    args = list(sys.argv[1:] if argv is None else argv)
    clean_args = maybe_wrap_tmux(
        harness, sys.argv[0], args, skip_subcommands=skip_subcommands
    )

    if preflight_hook is not None:
        preflight_hook()

    warning = check_pix_usage_nonblocking(harness)
    if warning:
        print(warning, file=sys.stderr)

    upstream = find_upstream_binary(harness)
    if not upstream:
        print(
            f"Error: could not locate upstream binary for '{harness}' outside wrapper directories.",
            file=sys.stderr,
        )
        return 127

    os.environ.setdefault("PIX_RUN_BIN", harness)
    os.environ.setdefault("PIX_RUN_PROVIDER", resolve_provider(harness))
    exec_cmd = [upstream] + clean_args
    try:
        from cgroup.cgroup_manager import build_scoped_command
        exec_cmd = build_scoped_command(exec_cmd, harness=harness)
    except Exception:
        pass
    os.execvp(exec_cmd[0], exec_cmd)
    return 0
