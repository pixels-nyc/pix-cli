#!/usr/bin/env python3
"""
PiX OS Adopt, Deadopt & Runtime CLI Facade (Workstream XXXV Pillar 2).

Provides unified command dispatch for:
- pixos adopt <pid> [cpu] [ram] [--socket <socket>] [--session <session>] [-S]
- pixos deadopt <pid|pane> [--terminal <term>] [--no-close]
- pixos runtimes [list|adopt|deadopt]
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from magic.deadopt import deadopt_process, list_deadopt_metadata
from magic.external_runtimes import adopt_external_runtime, list_external_runtimes


def _is_agy_pid(pid: int) -> bool:
    """Return True when pid's comm or cmdline indicates an agy harness run."""
    try:
        from pathlib import Path
        comm = Path(f"/proc/{pid}/comm").read_text().strip().lower()
        if "agy" in comm:
            return True
        raw = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace").lower()
        return "agy" in raw
    except Exception:
        return False


def main_adopt(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for pixos adopt."""
    parser = argparse.ArgumentParser(
        prog="pixos adopt",
        description="Adopt running process from active terminal into tmux via reptyr & inject cgroup limits.",
    )
    parser.add_argument("pid", type=int, help="Target process PID to adopt")
    parser.add_argument("cpu", nargs="?", default="50", help="CPU quota percentage (e.g., '50', '80%%', 'max')")
    parser.add_argument("ram", nargs="?", default="1G", help="Memory limit (e.g., '1G', '512M', 'max')")
    parser.add_argument("--socket", default=None, help="Target tmux socket (default: 'agy' for agy runs, else 'default')")
    parser.add_argument("--session", default=None, help="Target tmux session name (default: 'adopted' for agy, else 'main')")
    parser.add_argument("--window", default="", help="Target tmux window")
    parser.add_argument("-S", "--split", action="store_true", help="Auto-split active pane in current window")
    parser.add_argument("-C", "--close", action="store_true", default=True, help="Auto-close vacated source terminal (default)")
    parser.add_argument("--keep-source", action="store_true", help="Leave vacated source terminal open with a departure notice")
    parser.add_argument("--resume", action="store_true", help="Fall back to agy --conversation=<id> in tmux if reptyr fails")

    args = parser.parse_args(argv)

    is_agy = _is_agy_pid(args.pid)
    target_socket = args.socket if args.socket is not None else ("agy" if is_agy else "default")
    target_session = args.session if args.session is not None else ("adopted" if target_socket == "agy" else "main")

    # Use adopt_external_runtime
    adopt_kwargs = {
        "pid": args.pid,
        "target_socket": target_socket,
        "target_session": target_session,
        "target_window": args.window,
    }
    if args.keep_source:
        adopt_kwargs["close_source"] = False
    if args.resume:
        adopt_kwargs["resume_fallback"] = True

    success, msg = adopt_external_runtime(**adopt_kwargs)

    if success:
        # Also inject cgroups if adopt engine is present
        try:
            from adopt.adopt import inject_cgroup_limits
            inject_cgroup_limits(args.pid, args.cpu, args.ram)
        except Exception:
            pass
        print(f"✔ {msg}")
        return 0
    else:
        print(f"✗ Adopt failed: {msg}", file=sys.stderr)
        return 1


def main_deadopt(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for pixos deadopt."""
    parser = argparse.ArgumentParser(
        prog="pixos deadopt",
        description="Pop running process out of tmux pane into a floating Wayland window.",
    )
    parser.add_argument("target", help="Target PID or tmux pane identifier (e.g. %%2)")
    parser.add_argument("--terminal", default=None, help="Preferred terminal emulator (foot, ghostty, kitty)")
    parser.add_argument("--no-close", action="store_true", help="Do not kill the source tmux pane")

    args = parser.parse_args(argv)

    res = deadopt_process(
        args.target,
        terminal=args.terminal,
        close_source=not args.no_close,
    )

    if res.get("success"):
        print(f"✔ {res.get('message')}")
        return 0
    else:
        print(f"✗ Deadopt failed: {res.get('error')}", file=sys.stderr)
        return 1


def main_runtimes(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for pixos runtimes."""
    parser = argparse.ArgumentParser(
        prog="pixos runtimes",
        description="Discover, inspect, and manage active terminal and HUD runtimes across PiX OS.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Action to execute")

    # list
    list_p = subparsers.add_parser("list", help="List all external and deadopted runtimes")
    list_p.add_argument("--json", action="store_true", help="Output in JSON format")
    list_p.add_argument("--node", default="local", help="Fleet node to scan (default: local only)")

    # adopt
    adopt_p = subparsers.add_parser("adopt", help="Adopt external runtime into tmux")
    adopt_p.add_argument("pid", type=int, help="Target process PID")
    adopt_p.add_argument("--socket", default="default", help="Destination tmux socket")
    adopt_p.add_argument("--session", default="main", help="Destination session")

    # deadopt
    deadopt_p = subparsers.add_parser("deadopt", help="Pop runtime out into floating window")
    deadopt_p.add_argument("target", help="PID or pane identifier")

    args = parser.parse_args(argv)
    sub = args.subcommand or "list"

    if sub == "list":
        node = getattr(args, "node", "local") or "local"
        if node != "local":
            try:
                from remote.remote import list_remote_externals
                runtimes = list_remote_externals(node)
                for r in runtimes:
                    r.setdefault("is_deadopt", False)
                    r.setdefault("node", node)
            except Exception as e:
                print(f"✗ Remote externals scan on {node} failed: {e}", file=sys.stderr)
                return 1
        else:
            runtimes = list_external_runtimes()
        if getattr(args, "json", False):
            print(json.dumps(runtimes, indent=2))
        else:
            print(f"\nActive External Runtimes on {node} ({len(runtimes)} found):")
            print(f"{'PID':<8} {'Command':<16} {'Emulator':<12} {'TTY / State':<18} {'Directory'}")
            print("-" * 90)
            for r in runtimes:
                state = "deadopt" if r.get("is_deadopt") else r.get("tty", "pts")
                emu = r.get("emulator") or r.get("terminal") or "-"
                print(f"{r['pid']:<8} {r['comm']:<16} {str(emu)[:12]:<12} {state:<18} {r['cwd']}")
        return 0

    elif sub == "adopt":
        return main_adopt([str(args.pid), "--socket", args.socket, "--session", args.session])

    elif sub == "deadopt":
        return main_deadopt([str(args.target)])

    return 0
