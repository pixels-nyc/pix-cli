#!/usr/bin/env python3
"""
remote_exec.py — Shared remote-command proxy for PiX OS subsystem CLIs.

Gives every subsystem CLI (display, surface, ...) the same `--node` semantics:
local execution when the target is this host, otherwise a single SSH hop that
re-runs the same CLI with the same arguments on the remote node (fleet sync
keeps `cli/bin/*` identical across nodes).

SSH options mirror `remote.py` (BatchMode so a missing key fails fast instead
of hanging on a password prompt, plus a bounded ConnectTimeout).

The remote CLI is addressed by explicit repo path (`~/pixos/cli/bin/<cli>`),
never by bare name: non-interactive SSH PATHs omit ~/.local/bin, and bare
names can collide (e.g. ImageMagick's `display`). When the direct entry
point is missing (older checkout), it falls back to the `pixos` dispatcher
(`~/.local/bin/pixos <cli>`).
"""

from __future__ import annotations

import shlex
import socket
import subprocess
import sys
from typing import Callable, List, Optional, Tuple

SSH_CONNECT_TIMEOUT = 8
SSH_OPTIONS = ("-o", "BatchMode=yes")


def is_self_host(host: Optional[str]) -> bool:
    """True when `host` names this machine (explicit self aliases or hostname)."""
    if not host:
        return True
    h = host.strip().lower()
    if h in ("localhost", "127.0.0.1", "::1", "self", "local"):
        return True
    try:
        if h == socket.gethostname().strip().lower():
            return True
    except Exception:
        pass
    return False


def strip_flag(argv: List[str], flag: str) -> Tuple[Optional[str], List[str]]:
    """Remove `--flag value` / `--flag=value` from argv.

    Returns (value_or_None, remaining_argv). Only the first occurrence is
    stripped; later ones are left untouched.
    """
    out: List[str] = []
    value: Optional[str] = None
    stripped = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if not stripped and tok == flag and i + 1 < len(argv):
            value = argv[i + 1]
            stripped = True
            i += 2
            continue
        if not stripped and tok.startswith(flag + "="):
            value = tok[len(flag) + 1:]
            stripped = True
            i += 1
            continue
        out.append(tok)
        i += 1
    return value, out


def build_proxy_cmd(
    cli_name: str,
    host: str,
    argv: List[str],
    timeout: int = SSH_CONNECT_TIMEOUT,
) -> List[str]:
    """Build the SSH argv that re-runs `cli_name` with `argv` on `host`."""
    direct = f"~/pixos/cli/bin/{cli_name}"
    via_dispatcher = f"~/.local/bin/pixos {cli_name}"
    args = f" {shlex.join(argv)}" if argv else ""
    # Paths stay unquoted (trusted constants; quoting would suppress the
    # remote ~ expansion); forwarded args are quoted exactly.
    remote_cmd = (f"if [ -x {direct} ]; then exec {direct}{args} ; "
                  f"else exec {via_dispatcher}{args} ; fi")
    return [
        "ssh",
        "-o",
        f"ConnectTimeout={int(max(1, timeout))}",
        *SSH_OPTIONS,
        host,
        remote_cmd,
    ]


def proxy_to_node(
    cli_name: str,
    node: str,
    argv: List[str],
    timeout: int = SSH_CONNECT_TIMEOUT,
) -> int:
    """Run this CLI on a remote node over SSH, streaming stdio. Returns rc."""
    cmd = build_proxy_cmd(cli_name, node, argv, timeout=timeout)
    try:
        res = subprocess.run(cmd)
        return res.returncode
    except Exception as e:
        print(f"Error executing {cli_name} on {node}: {e}", file=sys.stderr)
        return 1


def run_local_or_proxy(
    cli_name: str,
    local_main: Callable[[], object],
    host: str,
    argv: List[str],
    timeout: int = SSH_CONNECT_TIMEOUT,
) -> int:
    """Run `local_main` with rewritten sys.argv for self, else proxy via SSH."""
    if is_self_host(host):
        sys.argv = [cli_name] + list(argv)
        try:
            return int(local_main() or 0)  # type: ignore[arg-type]
        except SystemExit as e:
            code = e.code
            return int(code) if isinstance(code, int) else (0 if code is None else 1)
    return proxy_to_node(cli_name, host, argv, timeout=timeout)
