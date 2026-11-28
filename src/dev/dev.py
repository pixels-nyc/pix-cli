#!/usr/bin/env python3
"""
dev.py — PiX OS Development Hub CLI.

One front door for dev-loop work across fleet nodes: bring up a head +
surface deck + VNC as a named session, run builds and tests (locally or
remotely), capture and diff visual screenshots, pin slot geometry, sync
the hats/skills/MCP dev environment, and offload tasks, work orders, and
worktrees to other nodes.

Every subcommand delegates to the existing engine CLIs (head, surface,
vnc, test, tasks, wo, worktree, bus); `dev` owns only the session record
(~/.config/pixos/dev/sessions/) and the glue between steps.

Usage:
    dev [--target NODE[:SLOT]] [--session NAME] <command> [options]
    dev up --target node-a:2 --size 1920x1200 --vnc
    dev test calendar --target node-a:1
    dev shot --baseline deck-login
    dev shot --diff deck-login
    dev offload wt/my-branch --to node-a --resume
    dev env sync --to node-a

Targeting:
    --target NODE[:SLOT]  Fleet address (node-a:1, :2, node-a); expands to --node/--slot
    --node HOST           Remote fleet node (whole command proxies over SSH)
    --slot N              Local nori slot 1..N (0 = host opt-in)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) in sys.path:
    sys.path.remove(str(CLI_SRC))
sys.path.insert(0, str(CLI_SRC))

from common.remote_exec import is_self_host, strip_flag
from common.suggest import HintParser
from common.target import expand_target_argv, format_target
from dev.agents import collect_agents
from dev.delegate import EngineResult, run_cli
from dev.envbundle import (
    bundle_digest,
    bundle_summary,
    collect_bundle,
    compare_digest,
    fetch_remote_digests,
    sync_bundle,
)
from dev.fleet import (
    collect_fleet,
    conflict_status,
    fleet_hosts,
    jj_status,
    merge_status,
    sweeper_status,
)
from dev.session import (
    BUILTIN_DECK,
    BUILTIN_SCALE,
    BUILTIN_SIZE,
    default_session_name,
    delete_session,
    list_sessions,
    load_session,
    resolve_session_node,
    save_session,
)
from dev.shots import (
    baseline_path,
    diff_against_baseline,
    list_baselines,
    save_baseline,
)
from dev.vcsync import (
    checkpoint,
    converge_preview,
    lane_diff,
    lane_matrix,
    parse_lane_states,
    sync_worktree,
    worktree_fleet_status,
)

GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"


def fail(msg: str, code: int = 1) -> "int":
    print(f"{RED}Error: {msg}{RESET}", file=sys.stderr)
    return code


def _sizes_equal(a: Optional[str], b: Optional[str]) -> bool:
    return (a or "").strip().lower() == (b or "").strip().lower()


def _step_report(steps: List[Dict[str, Any]], as_json: bool) -> int:
    """Render sequential step outcomes; rc 0 when every required step passed."""
    failed = [s for s in steps if not s.get("ok") and s.get("required", True)]
    if as_json:
        print(json.dumps({"steps": steps, "ok": not failed}, indent=2))
        return 0 if not failed else 1
    for s in steps:
        mark = f"{GREEN}\u2713{RESET}" if s.get("ok") else f"{RED}\u2717{RESET}"
        extra = f" — {s['detail']}" if s.get("detail") else ""
        print(f"  {mark} {BOLD}{s['step']}{RESET}{extra}")
    if failed:
        names = ", ".join(s["step"] for s in failed)
        print(f"{RED}dev: {len(failed)} step(s) failed: {names}{RESET}",
              file=sys.stderr)
        return 1
    return 0


def _record_step(steps: List[Dict[str, Any]], name: str, res: EngineResult,
                 required: bool = True) -> None:
    steps.append({"step": name, "ok": res.ok, "detail": res.detail,
                  "required": required})


def _render_lane_table(states: Dict[str, Any]) -> None:
    """Dedicated lane table for `dev sync` human output (WO-GIT-003/004 UX).

    One row per lane: badge (◉split / ●mono), lane, state,
    ahead/behind. Pure render over parse_lane_states output; JSON
    payloads are untouched. No lanes → one quiet line.
    """
    repos = states.get("repos", []) if isinstance(states, dict) else []
    rows = []
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        for lane in repo.get("lanes", []) or []:
            if not isinstance(lane, dict):
                continue
            badge = lane.get("badge", "●mono")
            rows.append((str(badge), str(lane.get("lane", "?")),
                         str(lane.get("state", "?")),
                         f"+{lane.get('ahead', 0)}/-{lane.get('behind', 0)}"))
    if not rows:
        print(f"  {DIM}lanes: none tracked{RESET}")
        return
    width = max(len(r[1]) for r in rows)
    print(f"  {BOLD}lanes:{RESET}")
    for badge, name, state, counts in sorted(rows, key=lambda r: r[1]):
        print(f"    {badge} {name.ljust(width)}  {state} {DIM}{counts}{RESET}")


def build_parser() -> argparse.ArgumentParser:
    parser = HintParser(
        prog="dev",
        description="PiX OS Development Hub — sessions, builds, tests, "
                    "screenshots, env sync, and fleet offload",
        epilog="--target <node>:<slot> (e.g. node-a:1, :2) expands to --node/--slot.",
    )
    parser.add_argument("--target",
                        help="Fleet address NODE[:SLOT] (e.g. node-a:1, :2)")
    parser.add_argument("--node", default=None,
                        help="Remote fleet node alias (proxies whole command)")
    parser.add_argument("--slot", type=int, default=None,
                        help="Local nori slot 1..N (0 = host opt-in)")
    parser.add_argument("--session", default=None,
                        help="Session name (default: <node>-<slot>)")
    parser.add_argument("--json", action="store_true",
                        help="Machine-readable output")
    sub = parser.add_subparsers(dest="cmd", required=True,
                                parser_class=HintParser)

    # up — bring up a dev session
    up = sub.add_parser("up", help="Start head + geometry + deck + VNC session")
    up.add_argument("--size", default=None, help="Slot geometry WxH")
    up.add_argument("--scale", type=int, default=None, help="Output scale")
    up.add_argument("--deck", default=None, help="Surface deck profile")
    up.add_argument("--bare", action="store_true",
                    help="Start compositor with zero surfaces")
    up.add_argument("--vnc", action="store_true",
                    help="Attach VNC/RFB streaming to the session")
    up.add_argument("--vnc-surface", default=None,
                    help="Atop surface/run name for VNC (default: slot-N)")
    up.add_argument("--vnc-output", default=None,
                    help="Wayland output name for VNC attach")
    up.add_argument("--no-deck", action="store_true",
                    help="Skip surface deck spawn")

    # down — tear down a dev session
    down = sub.add_parser("down", help="Stop session (deck, VNC, head)")
    down.add_argument("--keep-record", action="store_true",
                      help="Keep the session record")

    # build — remotable build
    build = sub.add_parser("build", help="Run build routines (remotable)")
    build.add_argument("domain", nargs="?", default=None,
                       help="Build domain (default: list plan)")
    build.add_argument("--all", action="store_true",
                       help="Run the full build plan")

    # test — remotable test run
    test = sub.add_parser("test", help="Run tests (remotable, compact)")
    test.add_argument("target", nargs="?", default=None,
                      help="Test target name, module, or file")
    test.add_argument("-a", "--affected", action="store_true")
    test.add_argument("-u", "--unit", action="store_true")
    test.add_argument("--all", action="store_true")
    test.add_argument("--no-failfast", action="store_true")
    test.add_argument("-v", "--verbose", action="store_true")

    # shot — screenshots, baselines, diffs
    shot = sub.add_parser("shot", help="Capture / baseline / diff screenshots")
    shot.add_argument("--out", default=None, help="Output image path")
    shot.add_argument("--baseline", default=None,
                      help="Save capture as baseline NAME")
    shot.add_argument("--diff", default=None,
                      help="Diff capture against baseline NAME")
    shot.add_argument("--list", action="store_true",
                      help="List stored baselines")

    # fit — geometry profiles
    fit = sub.add_parser("fit", help="Show or pin slot geometry")
    fit.add_argument("--size", default=None, help="Pin geometry WxH")
    fit.add_argument("--scale", type=int, default=None, help="Pin output scale")
    fit.add_argument("--agent", default=None, help="Agent scope id")

    # offload — ship work to a node
    off = sub.add_parser("offload", help="Ship task/wo/worktree/note to a node")
    off.add_argument("thing", help="task:<id>, wo:<id>, wt:<slug>, or note:<ref>")
    off.add_argument("--to", default=None, help="Target fleet node")
    off.add_argument("--pick", action="store_true",
                     help="Auto-pick the least-loaded ready node")
    off.add_argument("--resume", action="store_true",
                     help="Resume agent session on the target")
    off.add_argument("--hat", default=None, help="Hat for resumed agent")
    off.add_argument("--env", action="store_true",
                     help="Sync dev env-bundle first")

    # env — dev environment bundle
    env = sub.add_parser("env", help="Hats/skills/MCP dev environment")
    env_sub = env.add_subparsers(dest="env_cmd", required=True)
    env_list = env_sub.add_parser("show", help="Show local env-bundle")
    env_list.add_argument("--manifest", action="store_true",
                          help="Full file manifest (default: summary)")
    env_sub.add_parser("digest", help="Print local bundle digest (JSON)")
    env_status = env_sub.add_parser("status",
                                    help="Env-bundle drift vs fleet nodes")
    env_status.add_argument("--to", default=None,
                            help="One fleet node (default: --fleet)")
    env_status.add_argument("--fleet", action="store_true",
                            help="Check every fleet node")
    env_sync = env_sub.add_parser("sync", help="Sync env-bundle to a node")
    env_sync.add_argument("--to", default=None, help="Target fleet node")
    env_sync.add_argument("--fleet", action="store_true",
                          help="Sync drifted fleet nodes (skips matches)")

    # sync — fleet VCS routine (git+ lanes + worktrees + diffs)
    sync = sub.add_parser("sync", help="Checkpoint, lanes, worktrees, diffs")
    sync.add_argument("-m", "--message", default=None,
                      help="Checkpoint message for this host's lane")
    sync.add_argument("--diff", default=None,
                      help="Diff a fleet lane vs trunk (e.g. node/bl)")
    sync.add_argument("--full", action="store_true",
                      help="Full diff instead of --stat")
    sync.add_argument("--wt", default=None,
                      help="Sync one worktree slug across the fleet")
    sync.add_argument("--to", default=None,
                      help="Sync target node(s), comma-separated")
    sync.add_argument("--fleet", action="store_true",
                      help="Sync worktree / checkpoint across all fleet nodes")
    sync.add_argument("--all", action="store_true",
                      help="Checkpoint every fleet-manifest repo")
    sync.add_argument("--fetch", action="store_true",
                      help="Fetch remotes before the lane matrix")
    sync.add_argument("--dry-run", action="store_true",
                      help="Preview checkpoint without changing anything")
    sync.add_argument("--no-checkpoint", action="store_true",
                      help="Lane matrix + worktrees only, no checkpoint")

    # station — stage an offboarded branch for review
    station = sub.add_parser("station",
                             help="Fetch + stage a remote branch, show diff")
    station.add_argument("branch", nargs="?",
                         help="Topic branch to station (or --packet FILE)")
    station.add_argument("--packet", default=None,
                         help="Done-packet JSON file with a code report")
    station.add_argument("--base", default=None,
                         help="Base branch for the diff (default: main)")
    station.add_argument("--remote", default="origin",
                         help="Remote to fetch from (default: origin)")
    station.add_argument("--full", action="store_true",
                         help="Show the full diff, not just --stat")
    station.add_argument("--list", action="store_true",
                         help="List stationed worktrees")

    # approve — test gate + merge + prune a station
    approve = sub.add_parser("approve",
                             help="Test-gate, merge, and prune a station")
    approve.add_argument("slug", help="Station slug (station-...)")
    approve.add_argument("--into", default=None,
                         help="Target branch (default: repo default)")
    approve.add_argument("-m", "--message", default=None,
                         help="Merge commit message")
    approve.add_argument("--tests", default=None,
                         help="Test command (default: unit tier)")
    approve.add_argument("--squash", action="store_true",
                         help="Squash-merge the station branch")
    approve.add_argument("--no-gate", action="store_true",
                         help="Skip the test gate (not recommended)")
    approve.add_argument("--keep", action="store_true",
                         help="Keep the station worktree after merge")

    # merges — merge queue overview
    merges = sub.add_parser("merges", help="Show merge queue (stations + conflicts + audit)")

    # report — one-station review payload
    report = sub.add_parser("report", help="Review payload for one station")
    report.add_argument("slug", help="Station slug (station-...)")
    report.add_argument("--full", action="store_true",
                        help="Include the full diff")

    # resolve — conflict lifecycle on a checkout
    resolve = sub.add_parser("resolve", help="Resolve/abort/continue a conflicted merge")
    resolve.add_argument("target", nargs="?", default=None,
                         help="Station slug or path (default: main checkout)")
    resolve.add_argument("--ai", action="store_true",
                         help="Spawn Coordinator AI arbiter (default)")
    resolve.add_argument("--editor", action="store_true",
                         help="Open $EDITOR on the conflicts")
    resolve.add_argument("--abort", action="store_true",
                         help="Abort the mid-merge state")
    resolve.add_argument("--continue", dest="cont", action="store_true",
                         help="Commit the merge after manual resolution")
    resolve.add_argument("-m", "--message", default=None,
                         help="Merge commit message for --continue")

    # panel — launch the GTK merge-queue panel
    panel = sub.add_parser("panel", help="Open the GTK merge-queue panel")
    panel.add_argument("--repo", default=None,
                       help="Repo path (default: current checkout)")

    # cgs — cgroup/CPU governance across the fleet (remotable via --node)
    cgs = sub.add_parser("cgs", help="Cgroup status / quotas (remotable)")
    cgs_sub = cgs.add_subparsers(dest="cgs_cmd", required=True)
    cgs_status = cgs_sub.add_parser("status",
                                    help="Cgroup hierarchy + quotas on this node")
    cgs_status.add_argument("--unit", default=None,
                            help="Show one unit/scope only")
    cgs_quota = cgs_sub.add_parser("set-quota",
                                   help="Set CPUQuota on a unit (this node)")
    cgs_quota.add_argument("unit", help="Unit/scope name")
    cgs_quota.add_argument("quota", type=int,
                           help="CPU quota percent (e.g. 85)")
    cgs_freeze = cgs_sub.add_parser("freeze",
                                    help="Freeze a unit (this node)")
    cgs_freeze.add_argument("unit", help="Unit/scope name")
    cgs_thaw = cgs_sub.add_parser("thaw",
                                  help="Thaw a frozen unit (this node)")
    cgs_thaw.add_argument("unit", help="Unit/scope name")

    # status — session overview
    status = sub.add_parser("status", help="Show session overview")
    status.add_argument("--all", action="store_true",
                        help="List all sessions")

    # fleet — repo readiness across fleet nodes
    fleet = sub.add_parser("fleet", help="Repo readiness across fleet nodes")
    fleet.add_argument("--trunk", default="main",
                       help="Trunk branch for lane position (default: main)")
    fleet.add_argument("--timeout", type=int, default=15,
                       help="Per-node SSH timeout seconds (default: 15)")
    fleet.add_argument("--no-self", action="store_true",
                      help="Skip the local node row")

    # agents — cross-node agent overview
    agents = sub.add_parser("agents", help="Agent runs across fleet nodes")
    agents.add_argument("--fleet", action="store_true",
                        help="Include fleet nodes (default: local only)")
    agents.add_argument("--history", action="store_true",
                        help="Include historical completed runs")
    agents.add_argument("--timeout", type=int, default=15,
                        help="Per-node SSH timeout seconds (default: 15)")

    # doctor — hub health
    sub.add_parser("doctor", help="Check dev hub prerequisites")

    return parser


def _session_name(args: argparse.Namespace) -> str:
    if args.session:
        return args.session
    return default_session_name(args.node, args.slot or 0)


# ---------------------------------------------------------------- up / down


def _atop_surfaces(node: Optional[str] = None) -> List[str]:
    """Names of live atop runs (local or on a node). Never raises."""
    argv = ["atop", "list", "--json"]
    if node:
        argv += ["--host", node]
    res = run_cli("vnc", argv, timeout=30)
    if not res.ok:
        return []
    try:
        runs = json.loads(res.stdout or "[]")
    except ValueError:
        return []
    if isinstance(runs, dict):
        runs = runs.get("runs", [])
    return [str(r.get("name")) for r in runs
            if isinstance(r, dict) and r.get("name")]


def _apply_output_scale(slot: int, scale: int) -> str:
    """Apply niri output scale on a slot head. Returns short status."""
    import shutil
    import subprocess
    nori = shutil.which("nori")
    if not nori:
        return "nori not in PATH"
    try:
        from common.test_display import slot_ipc_socket
        sock = slot_ipc_socket(slot)
    except Exception:
        sock = None
    if not sock:
        return "slot IPC socket missing"
    try:
        proc = subprocess.run(
            [nori, "msg", "-j", "outputs"],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, "NIRI_SOCKET": sock}, check=False)
        outputs = json.loads(proc.stdout or "{}")
        names = [n for n in outputs] if isinstance(outputs, dict) else []
    except Exception:
        return "outputs query failed"
    if not names:
        return "no outputs found"
    target = next((n for n in names if "headless" in str(n)), names[0])
    try:
        proc = subprocess.run(
            [nori, "msg", "output", target, "scale", str(scale)],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, "NIRI_SOCKET": sock}, check=False)
    except Exception as e:
        return f"scale call failed: {e}"
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        return err[-1] if err else f"rc={proc.returncode}"
    return f"applied to {target}"


def cmd_up(args: argparse.Namespace) -> int:
    slot = args.slot if args.slot is not None else 1
    if slot is None or slot < 0:
        return fail("slot must be >= 0")
    node = args.node if not is_self_host(args.node) else None
    name = args.session or default_session_name(node, slot)

    # Validate everything before starting the head: a bad size/scale
    # must fail fast, never leave a stray running head behind.
    try:
        from common.test_prefs import check_scale, check_size
        size = check_size(args.size or BUILTIN_SIZE)
        scale = check_scale(args.scale if args.scale is not None
                            else BUILTIN_SCALE)
    except ValueError as e:
        return fail(str(e))
    deck = (args.deck or BUILTIN_DECK).strip() or BUILTIN_DECK
    if args.vnc and not args.vnc_surface and not args.vnc_output:
        pass  # surface defaults to the session slot's atop run (preflighted)
    vnc_surface = (args.vnc_surface or f"slot-{slot}").strip()

    steps: List[Dict[str, Any]] = []

    # 1. head start (remote-aware via head's own --node proxy)
    head_argv = ["start", str(slot)]
    if args.bare:
        head_argv.append("--bare")
    head_node_args = ["--node", node] if node else []
    _record_step(steps, f"head start {format_target(node, slot)}",
                 run_cli("head", head_argv + head_node_args, timeout=90))
    if not steps[-1]["ok"]:
        return _step_report(steps, args.json)

    # 2. geometry (local helper; remote runs through the head proxy path)
    if slot > 0:
        try:
            from common.test_display import ensure_head_geometry
            if node:
                geom = {"resized": False,
                        "detail": f"remote {node}: geometry via slot tooling"}
                ok, detail = True, str(geom["detail"])
            else:
                geom = ensure_head_geometry(slot, size)
                ok = bool(geom.get("resized")) or _sizes_equal(
                    str(geom.get("have") or ""), size)
                detail = str(geom.get("detail"))
                if scale != 1:
                    scale_res = _apply_output_scale(slot, scale)
                    detail += f" (scale {scale}: {scale_res})"
            steps.append({"step": f"fit {size}", "ok": ok, "detail": detail,
                          "required": True})
            if not ok:
                return _step_report(steps, args.json)
        except Exception as e:  # never let geometry fail the session
            steps.append({"step": f"fit {size}", "ok": True,
                          "detail": f"skipped: {e}", "required": False})
    else:
        steps.append({"step": "fit (host)", "ok": True,
                      "detail": "host head: never resized", "required": False})

    # 3. surface deck
    if not args.no_deck and not args.bare:
        deck_argv = ["spawn-deck", "--slot", str(slot)]
        if node:
            deck_argv += ["--node", node]
        deck_res = run_cli("surface", deck_argv, timeout=120)
        deck_res.detail  # noqa: B018 - keep EngineResult shape stable
        _record_step(steps, f"surface deck ({deck})", deck_res)
        if not deck_res.ok:
            return _step_report(steps, args.json)
    else:
        steps.append({"step": "surface deck", "ok": True,
                      "detail": "skipped (--bare/--no-deck)", "required": False})

    # 4. optional VNC attach (preflighted: needs a live atop run)
    vnc_ok = False
    if args.vnc:
        avail = _atop_surfaces(node)
        if vnc_surface not in avail:
            hint = (f"available: {', '.join(avail)}" if avail
                    else "no atop runs (start one with `atop run`)")
            steps.append({"step": "vnc attach", "ok": False,
                          "detail": f"surface '{vnc_surface}' not streaming; "
                                    f"{hint}",
                          "required": False})
        else:
            vnc_argv = ["atop", "attach", vnc_surface]
            if node:
                vnc_argv += ["--host", node]
            if args.vnc_output:
                vnc_argv += ["--output", args.vnc_output]
            vnc_res = run_cli(
                "vnc", vnc_argv + (["--json"] if args.json else []),
                timeout=60)
            _record_step(steps, "vnc attach", vnc_res, required=False)
            vnc_ok = vnc_res.ok

    # 5. persist the session record (vnc only when attached)
    record = {"name": name, "node": node, "slot": slot, "size": size,
              "scale": scale, "deck": deck,
              "vnc": bool(vnc_ok),
              "vnc_surface": vnc_surface if vnc_ok else None,
              "bare": bool(args.bare or args.no_deck)}
    save_session(record)

    rc = _step_report(steps, args.json)
    if rc == 0 and not args.json:
        where = f" on {node}" if node else ""
        print(f"{GREEN}dev session '{name}' up{where} "
              f"(slot {slot}, {size}, deck {deck}).{RESET}")
    return rc


def cmd_down(args: argparse.Namespace) -> int:
    name = _session_name(args)
    record = load_session(name)
    node = resolve_session_node(record)
    slot = int((record or {}).get("slot") or args.slot or 0)
    if record is None and args.slot is None and not args.session:
        return fail("no session selected (pass --session or --slot)")

    steps: List[Dict[str, Any]] = []
    node_args = ["--node", node] if node else []

    if not (record or {}).get("bare"):
        _record_step(steps, "surface kill-deck",
                     run_cli("surface", ["kill-deck", "--slot", str(slot)]
                             + node_args, timeout=90), required=False)
    if (record or {}).get("vnc"):
        surface = (record or {}).get("vnc_surface") or f"slot-{slot}"
        _record_step(steps, "vnc detach",
                     run_cli("vnc", ["atop", "detach", surface]
                             + (["--host", node] if node else []),
                             timeout=60), required=False)
    if slot > 0:
        _record_step(steps, f"head stop {format_target(node, slot)}",
                     run_cli("head", ["stop", str(slot)] + node_args,
                             timeout=90))
    else:
        steps.append({"step": "head stop (host)", "ok": True,
                      "detail": "host head untouched", "required": False})

    if not args.keep_record:
        delete_session(name)

    rc = _step_report(steps, args.json)
    if rc == 0 and not args.json:
        print(f"{GREEN}dev session '{name}' down.{RESET}")
    return rc


# ---------------------------------------------------------------- build/test


def cmd_build(args: argparse.Namespace) -> int:
    # Remote runs never reach here: main() proxies --node wholesale.
    argv = ["build"]
    if args.all:
        argv.append("--all")
    if args.domain:
        argv.append(args.domain)
    if args.json:
        argv.append("--json")
    res = run_cli("pixos", argv, timeout=600)
    sys.stdout.write(res.stdout)
    sys.stderr.write(res.stderr)
    return res.returncode


def cmd_test(args: argparse.Namespace) -> int:
    argv: List[str] = []
    if args.target:
        argv.append(args.target)
    if args.affected:
        argv.append("--affected")
    if args.unit:
        argv.append("--unit")
    if args.all:
        argv.append("--all")
    if args.no_failfast:
        argv.append("--no-failfast")
    if args.verbose:
        argv.append("--verbose")
    slot = args.slot if args.slot is not None else 0
    if slot:
        argv += ["--head", str(slot)]
    # Remote runs never reach here: main() proxies --node wholesale.
    res = run_cli("test", argv, timeout=900)
    sys.stdout.write(res.stdout)
    sys.stderr.write(res.stderr)
    return res.returncode


# ---------------------------------------------------------------- shot


def cmd_shot(args: argparse.Namespace) -> int:
    if args.list:
        baselines = list_baselines()
        if args.json:
            print(json.dumps(baselines, indent=2))
            return 0
        if not baselines:
            print(f"{DIM}No baselines stored.{RESET}")
            return 0
        print(f"{BOLD}{'BASELINE':<28} {'BYTES':>10}  CAPTURED{RESET}")
        for b in baselines:
            print(f"{CYAN}{b['name']:<28}{RESET} {b['bytes']:>10}  "
                  f"{b.get('captured', '-')}")
        return 0

    node = args.node if not is_self_host(args.node) else None
    slot = args.slot if args.slot is not None else 0
    if args.session and not args.slot:
        rec = load_session(args.session)
        if rec is not None and rec.get("slot") is not None:
            try:
                slot = int(rec["slot"])
            except (TypeError, ValueError):
                pass

    out = Path(args.out) if args.out else Path(
        tempfile.mkdtemp(prefix="dev-shot-")) / "capture.png"
    out.parent.mkdir(parents=True, exist_ok=True)

    snap_argv = ["snapshot"]
    if slot:
        snap_argv.append(str(slot))
    snap_argv += ["--out", str(out)]
    if node:
        snap_argv += ["--node", node]
    res = run_cli("head", snap_argv, timeout=90)
    if not res.ok or not out.is_file():
        if not args.json:
            print(f"{RED}Capture failed: {res.detail}{RESET}", file=sys.stderr)
        else:
            print(json.dumps({"ok": False, "detail": res.detail}))
        return 1

    payload: Dict[str, Any] = {"ok": True, "capture": str(out),
                               "slot": slot, "node": node}
    if args.baseline:
        meta = {"slot": slot, "node": node}
        dest = save_baseline(args.baseline, out, meta)
        payload["baseline"] = {"name": args.baseline, "path": str(dest)}
    if args.diff:
        payload["diff"] = diff_against_baseline(args.diff, out)

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    print(f"{GREEN}\u2713 Captured {out}{RESET} "
          f"{DIM}(slot {slot}{f' on {node}' if node else ''}){RESET}")
    if args.baseline:
        print(f"{GREEN}\u2713 Baseline '{args.baseline}' saved.{RESET}")
    if args.diff:
        d = payload["diff"]
        score = d.get("score")
        if score is None:
            print(f"{RED}\u2717 Diff failed: {d.get('error')}{RESET}",
                  file=sys.stderr)
            return 1
        print(f"{BOLD}Diff vs '{args.diff}':{RESET} {score} "
              f"{DIM}({d.get('backend')}){RESET}")
    return 0


# ---------------------------------------------------------------- fit


def cmd_fit(args: argparse.Namespace) -> int:
    slot = args.slot if args.slot is not None else 0
    if args.session and args.slot is None:
        rec = load_session(args.session)
        if rec is not None and rec.get("slot") is not None:
            try:
                slot = int(rec["slot"])
            except (TypeError, ValueError):
                pass

    if args.size is None and args.scale is None:
        argv = ["show"]
        if args.agent:
            argv += ["--agent", args.agent]
        res = run_cli("test-display", argv, timeout=30)
        sys.stdout.write(res.stdout)
        sys.stderr.write(res.stderr)
        return res.returncode

    if not slot:
        return fail("fit --size/--scale needs --slot N or --session NAME")

    argv = ["ensure", "--head", str(slot)]
    if args.size:
        argv += ["--size", args.size.strip().lower()]
    if args.agent:
        argv += ["--agent", args.agent]
    res = run_cli("test-display", argv, timeout=60)
    sys.stdout.write(res.stdout)
    sys.stderr.write(res.stderr)
    if args.scale is not None and res.returncode == 0 and slot > 0:
        status = _apply_output_scale(slot, args.scale)
        if not args.json:
            print(f"{DIM}scale {args.scale}: {status}{RESET}")
    return res.returncode


# ---------------------------------------------------------------- offload


def _parse_offload_thing(thing: str) -> Optional[tuple]:
    text = (thing or "").strip()
    if text.startswith("task:"):
        return ("task", text[len("task:"):].strip())
    if text.startswith("wo:"):
        return ("wo", text[len("wo:"):].strip())
    if text.startswith("wt:"):
        return ("wt", text[len("wt:"):].strip())
    if text.startswith("note:"):
        return ("note", text[len("note:"):].strip())
    return None


def pick_offload_node(hosts: Optional[List[str]] = None,
                      discover=None) -> tuple:
    """Pick the least-loaded ready fleet node for offload.

    Ready = reachable per `dev fleet` probe. Load = live run count per
    `dev agents`. Self is never picked. Returns (node_or_None, reason).
    `hosts`/`discover` inject seams for tests.
    """
    try:
        from dev.fleet import collect_fleet as _collect_fleet
        from dev.agents import collect_agents as _collect_agents
        from dev.fleet import self_host as _self_host
    except Exception as e:
        return None, f"fleet probe unavailable: {e}"
    me = ""
    try:
        me = (_self_host() or "").lower()
    except Exception:
        pass
    try:
        fleet = _collect_fleet(hosts=hosts, include_self=True,
                               discover=discover)
    except Exception as e:
        return None, f"fleet probe failed: {e}"
    ready = [n for n in (fleet.get("nodes") or [])
             if isinstance(n, dict) and n.get("reachable")
             and not n.get("local")
             and str(n.get("node", "")).lower() != me]
    if not ready:
        return None, "no reachable fleet node"
    try:
        agents = _collect_agents(hosts=[str(n.get("node")) for n in ready],
                                 include_self=False, discover=discover)
    except Exception:
        agents = {"agents": [], "errors": {}}
    loads: Dict[str, int] = {str(n.get("node")): 0 for n in ready}
    for row in (agents.get("agents") or []):
        if not isinstance(row, dict):
            continue
        node = str(row.get("node") or "")
        if node in loads:
            loads[node] += 1
    best = sorted(loads.items(), key=lambda kv: (kv[1], kv[0].lower()))[0]
    return best[0], (f"least-loaded ready node {best[0]} "
                     f"({best[1]} live runs)")


def _work_order_id_from_delegate(stdout: str) -> Optional[str]:
    """Extract work_order_id from `tasks delegate --json` output."""
    try:
        payload = json.loads(stdout or "{}")
    except ValueError:
        return None
    wo_id = payload.get("work_order_id") if isinstance(payload, dict) else None
    wo_id = (wo_id or "").strip()
    return wo_id or None


def cmd_offload(args: argparse.Namespace) -> int:
    parsed = _parse_offload_thing(args.thing)
    if not parsed:
        return fail("offload target must be task:<id>, wo:<id>, wt:<slug>, "
                    "or note:<ref>")
    kind, ref = parsed
    if not ref:
        return fail("offload target id/slug is empty")
    use_pick = bool(getattr(args, "pick", False))
    to_val = (getattr(args, "to", None) or "").strip()
    if use_pick and to_val:
        return fail("--to and --pick are mutually exclusive")
    if use_pick:
        picked, reason = pick_offload_node()
        if not picked:
            return fail(f"--pick found no ready node: {reason}")
        node = picked
    else:
        node = to_val
    if not node or is_self_host(node):
        return fail("--to must be a remote fleet node (or use --pick)")

    steps: List[Dict[str, Any]] = []

    if args.env:
        sync_res = sync_bundle(node)
        steps.append({"step": f"env sync → {node}",
                      "ok": bool(sync_res.get("ok")),
                      "detail": "; ".join(
                          f"{k}: {v.get('detail')}"
                          for k, v in sync_res.get("parts", {}).items()),
                      "required": False})

    if kind == "task":
        # Provision-then-dispatch: delegate locally (finds the task's
        # [WO-...] link and provisions the worker), then dispatch the
        # real work-order ID — never the task ID — to the node.
        prov = run_cli("tasks", ["delegate", "--task-id", ref, "--wo",
                                 "--headless", "--json"], timeout=180)
        wo_id = _work_order_id_from_delegate(prov.stdout) if prov.ok else None
        _record_step(steps, f"tasks delegate {ref}",
                     prov if wo_id else EngineResult(
                         cli="tasks", argv=prov.argv,
                         returncode=1,
                         stderr=(f"no work order linked to task {ref} "
                                 f"(title needs [WO-...])") if prov.ok
                         else prov.stderr))
        if wo_id:
            _record_step(steps, f"bus work-order dispatch {wo_id} → {node}",
                         run_cli("bus", ["work-order", "dispatch", wo_id,
                                         "--node", node, "--json"],
                                 timeout=180))
    elif kind == "wo":
        _record_step(steps, f"bus work-order dispatch {ref} → {node}",
                     run_cli("bus", ["work-order", "dispatch", ref,
                                     "--node", node, "--json"], timeout=180))
    elif kind == "note":
        # notes solve owns vault sync-then-proxy: pre-sync the vault via
        # git, then re-run the solve on the node with local auth never
        # crossing the wire (pix leases remotely).
        solve_argv = ["solve", ref, "--node", node, "--json"]
        if getattr(args, "hat", None):
            solve_argv += ["--hat", args.hat]
        _record_step(steps, f"notes solve {ref} → {node}",
                     run_cli("notes", solve_argv, timeout=180))
    else:  # wt:<slug> — handoff via python API for structured errors
        try:
            from common.workspaces import handoff_worktree
            res = handoff_worktree(ref, node, resume=args.resume,
                                   hat=args.hat)
            steps.append({"step": f"worktree handoff {ref} → {node}",
                          "ok": True,
                          "detail": f"branch {res.get('branch')}",
                          "required": True})
        except Exception as e:
            steps.append({"step": f"worktree handoff {ref} → {node}",
                          "ok": False, "detail": str(e), "required": True})

    return _step_report(steps, args.json)


# ---------------------------------------------------------------- env


def cmd_env(args: argparse.Namespace) -> int:
    if args.env_cmd == "show":
        bundle = collect_bundle()
        if args.json:
            print(json.dumps(bundle if args.manifest
                             else bundle_summary(bundle), indent=2))
            return 0
        summary = bundle_summary(bundle)
        print(f"{BOLD}Dev env-bundle (local):{RESET}")
        print(f"  {BOLD}Hats:{RESET}   {summary['hats']} files "
              f"{DIM}({summary['hats_root'] or 'none'}){RESET}")
        print(f"  {BOLD}Skills:{RESET} {summary['skills']} files "
              f"{DIM}({summary['skills_root'] or 'none'}){RESET}")
        mcp_state = summary['mcp_file'] or 'none'
        print(f"  {BOLD}MCP:{RESET}    {'1 config' if summary['mcp'] else 'none'} "
              f"{DIM}({mcp_state}){RESET}")
        if args.manifest:
            for section in ("hats", "skills"):
                root = bundle.get(section, {})
                print(f"\n{BOLD}{section}:{RESET} {root.get('root') or '-'}")
                for f in root.get("files", [])[:40]:
                    print(f"    {f['path']} ({f['bytes']}B)")
        return 0

    if args.env_cmd == "digest":
        print(json.dumps(bundle_digest(), indent=2))
        return 0

    if args.env_cmd == "status":
        targets = _env_status_targets(args)
        if targets is None:
            return fail("--to must be a remote fleet node")
        local = bundle_digest()
        fetched = fetch_remote_digests(targets)
        rows = []
        for host in targets:
            got = fetched.get(host, {})
            verdict = compare_digest(local, got.get("digest"))
            rows.append({"node": host, "state": verdict["state"],
                         "drifted_parts": verdict["drifted_parts"],
                         "error": got.get("error")})
        payload = {"local": local, "nodes": rows}
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        print(f"{BOLD}{'NODE':<12} {'STATE':<12} PARTS{RESET}")
        for row in rows:
            state = row["state"]
            mark = {  # match green, drift/missing yellow, unknown red
                "match": f"{GREEN}●{RESET}",
                "drift": f"{YELLOW}◆{RESET}",
                "missing": f"{YELLOW}○{RESET}",
            }.get(state, f"{RED}✗{RESET}")
            detail = ", ".join(row["drifted_parts"])
            if row["error"]:
                detail = row["error"][:60]
            print(f"{mark} {CYAN}{row['node']:<10}{RESET} "
                  f"{state:<12} {DIM}{detail}{RESET}")
        return 0

    # env sync
    if getattr(args, "fleet", False):
        targets = fleet_hosts()
        if not targets:
            if args.json:
                print(json.dumps({"nodes": []}, indent=2))
                return 0
            print(f"{DIM}No fleet nodes discovered.{RESET}")
            return 0
        local = bundle_digest()
        fetched = fetch_remote_digests(targets)
        results = []
        for host in targets:
            got = fetched.get(host, {})
            verdict = compare_digest(local, got.get("digest"))
            if verdict["state"] == "match":
                results.append({"node": host, "state": "match",
                                "synced": False})
                continue
            if verdict["state"] == "unknown":
                results.append({"node": host, "state": "unknown",
                                "synced": False,
                                "error": got.get("error")})
                continue
            res = sync_bundle(host)
            results.append({"node": host, "state": verdict["state"],
                            "synced": bool(res.get("ok")),
                            "parts": res.get("parts", {})})
        payload = {"nodes": results}
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0 if all(r.get("synced", True) or
                             r["state"] == "match" for r in results) else 1
        for row in results:
            if row["state"] == "match":
                print(f"{GREEN}●{RESET} {CYAN}{row['node']:<10}{RESET} "
                      f"{DIM}already in sync{RESET}")
            elif row["state"] == "unknown":
                err = (row.get("error") or "unreachable")[:60]
                print(f"{RED}✗{RESET} {CYAN}{row['node']:<10}{RESET} "
                      f"{DIM}skipped: {err}{RESET}")
            elif row.get("synced"):
                print(f"{GREEN}✓{RESET} {CYAN}{row['node']:<10}{RESET} "
                      f"synced ({row['state']})")
            else:
                print(f"{RED}✗{RESET} {CYAN}{row['node']:<10}{RESET} "
                      f"sync incomplete ({row['state']})")
        return 0 if all(r.get("synced", True) or
                         r["state"] == "match" for r in results) else 1
    node = (args.to or "").strip()
    if not node or is_self_host(node):
        return fail("--to must be a remote fleet node")
    res = sync_bundle(node)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    for part, info in res.get("parts", {}).items():
        mark = f"{GREEN}\u2713{RESET}" if info.get("ok") else f"{RED}\u2717{RESET}"
        print(f"  {mark} {BOLD}{part}{RESET} — {info.get('detail')}")
    if res.get("ok"):
        print(f"{GREEN}env-bundle synced to {node}.{RESET}")
        return 0
    print(f"{RED}env-bundle sync to {node} incomplete.{RESET}",
          file=sys.stderr)
    return 1


def _env_status_targets(args: argparse.Namespace) -> Optional[List[str]]:
    """Target nodes for `dev env status` (None when --to is invalid)."""
    to = (getattr(args, "to", None) or "").strip()
    if to:
        if is_self_host(to):
            return None
        return [to]
    return fleet_hosts()


# ---------------------------------------------------------------- sync


def cmd_sync(args: argparse.Namespace) -> int:
    # Focused modes first: one-shot diff or one-shot worktree sync.
    if args.diff:
        res = lane_diff(args.diff, stat_only=not args.full)
        if args.json:
            print(json.dumps({"lane": args.diff, "ok": res.ok,
                              "output": res.stdout,
                              "detail": res.detail}, indent=2))
            return 0 if res.ok else 1
        if not res.ok:
            from dev.vcsync import resolve_lane_ref
            detail = res.detail
            if "unknown revision" in (res.stderr or ""):
                detail = (f"lane '{args.diff}' not found "
                          f"(tried {resolve_lane_ref(args.diff)}); "
                          f"check `dev sync --no-checkpoint` for lane names)")
            return fail(f"lane diff failed: {detail}")
        sys.stdout.write(res.stdout or f"{DIM}No differences.{RESET}\n")
        return 0

    if args.wt:
        targets = [t.strip() for t in (args.to or "").split(",") if t.strip()]
        res = sync_worktree(args.wt, targets=targets or None,
                            fleet=args.fleet)
        if args.json:
            print(json.dumps({"slug": args.wt, "ok": res.ok,
                              "output": res.stdout,
                              "detail": res.detail}, indent=2))
            return 0 if res.ok else 1
        if res.ok:
            where = "fleet" if args.fleet else ", ".join(targets) or "fleet"
            print(f"{GREEN}\u2713 Worktree '{args.wt}' synced ({where}).{RESET}")
            if res.stdout.strip():
                sys.stdout.write(res.stdout)
            return 0
        return fail(f"worktree sync failed: {res.detail}")

    # Default routine: checkpoint → lanes → worktrees → converge preview.
    steps: List[Dict[str, Any]] = []
    payload: Dict[str, Any] = {}

    if not args.no_checkpoint:
        _record_step(steps, "checkpoint → lane",
                     checkpoint(message=args.message, fleet_all=args.all,
                              dry_run=args.dry_run), required=False)
        payload["checkpoint"] = steps[-1]

    matrix = lane_matrix(fetch=args.fetch)
    states = parse_lane_states(matrix)
    lane_bits = []
    for repo in states.get("repos", []):
        for lane in repo.get("lanes", []):
            lane_bits.append(
                f"{lane['lane']} {lane['state']} "
                f"(+{lane['ahead']}/-{lane['behind']}) "
                f"[{lane.get('badge', '●mono')}]")
    steps.append({"step": "lane matrix",
                  "ok": matrix.ok and "error" not in states,
                  "detail": "; ".join(lane_bits) if lane_bits
                  else states.get("error", matrix.detail),
                  "required": True,
                  "diverged": states.get("diverged", [])})
    payload["lanes"] = states

    wt = worktree_fleet_status()
    try:
        streams = json.loads(wt.stdout or "[]")
    except ValueError:
        streams = []
    conflicted = [s.get("slug") for s in streams
                  if isinstance(s, dict) and s.get("has_conflict")]
    dirty = [s.get("slug") for s in streams
             if isinstance(s, dict)
             and not (s.get("diffstat") or {}).get("clean", True)]
    wt_detail = f"{len(streams)} worktrees"
    if conflicted:
        wt_detail += f", {len(conflicted)} conflicted"
    if dirty:
        wt_detail += f", {len(dirty)} dirty"
    if not wt.ok:
        wt_detail = wt.detail
    steps.append({"step": "worktrees", "ok": wt.ok, "detail": wt_detail,
                  "required": True, "conflicted": conflicted,
                  "dirty": dirty})
    payload["worktrees"] = {"conflicted": conflicted, "dirty": dirty,
                            "count": len(streams)}

    conv = converge_preview()
    try:
        conv_payload = json.loads(conv.stdout or "{}")
        conv_repos = conv_payload.get("results", [])
    except ValueError:
        conv_repos = []
    conv_bits = []
    for repo in conv_repos:
        pending = [f"{p.get('lane')} ({p.get('reason')})"
                   for p in repo.get("pending", [])]
        merged = [str(m) for m in repo.get("merged", [])]
        if merged:
            conv_bits.append(f"{repo.get('path')}: would merge "
                             + ", ".join(merged))
        if pending:
            conv_bits.append(f"{repo.get('path')}: pending "
                             + "; ".join(pending))
    if not conv_bits:
        conv_bits = (["all lanes settled"] if conv.ok
                     else [conv.detail or "converge preview unavailable"])
    steps.append({"step": "converge preview", "ok": True,
                  "detail": "; ".join(conv_bits), "required": False})
    payload["steps"] = steps
    payload["ok"] = all(s["ok"] for s in steps if s.get("required"))

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0 if payload["ok"] else 1

    rc = _step_report(steps, False)
    _render_lane_table(states)
    if states.get("diverged"):
        print(f"{YELLOW}Diverged lanes (resolve, don't force):{RESET}")
        for lane in states["diverged"]:
            print(f"  • {lane}  {DIM}(dev sync --diff {lane.split()[0]}){RESET}")
    if conflicted:
        print(f"{RED}Conflicted worktrees:{RESET} {', '.join(conflicted)} "
              f"{DIM}(git+ stream resolve <slug> --ai){RESET}")
    if dirty:
        print(f"{YELLOW}Dirty worktrees:{RESET} {', '.join(dirty)}")
    try:
        from common.workspaces import audit_worktrees
        aud = audit_worktrees()
        stranded = aud.get("unmerged_count", 0)
        if stranded:
            print(f"{YELLOW}[!] {stranded} stranded worktree(s)/branch(es) detected {DIM}(run: agent work audit){RESET}")
    except Exception:
        pass
    return rc


# ---------------------------------------------------------------- station/approve


def _dev_repo() -> Optional[Path]:
    """Repo toplevel for station/approve (cwd or $PIXOS_ROOT)."""
    try:
        from common.workspaces import repo_toplevel
        top = repo_toplevel()
        if top:
            return Path(top)
        root = os.environ.get("PIXOS_ROOT", str(Path.home() / "pixos"))
        top = repo_toplevel(root)
        return Path(top) if top else None
    except Exception:
        return None


def cmd_station(args: argparse.Namespace) -> int:
    from dev.station import station_branch, station_status
    repo = _dev_repo()
    if repo is None:
        return fail("not inside a git checkout (station needs a repo)")

    if args.list:
        stations = station_status(repo)
        if args.json:
            print(json.dumps(stations, indent=2))
            return 0
        if not stations:
            print(f"{DIM}No stationed branches. "
                  f"Stage one: dev station <branch>{RESET}")
            return 0
        print(f"{BOLD}{'STATION':<30} {'BRANCH':<30} DIFF{RESET}")
        for s in stations:
            print(f"{CYAN}{s['slug']:<30}{RESET} {s['branch']:<30} "
                  f"{s['shortstat']}")
        return 0

    code: Dict[str, Any] = {}
    if args.packet:
        try:
            packet = json.loads(Path(args.packet).read_text())
        except (OSError, ValueError) as e:
            return fail(f"cannot read packet {args.packet}: {e}")
        if isinstance(packet, dict) and isinstance(packet.get("code"), dict):
            code = dict(packet["code"])
        else:
            return fail(f"packet {args.packet} has no code report")
    elif args.branch:
        code = {"branch": args.branch}
    else:
        return fail("station needs a BRANCH or --packet FILE")
    if args.base:
        code["base"] = args.base

    res = station_branch(repo, code, remote=args.remote,
                         full_diff=args.full)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        return fail(f"station failed ({res.get('step')}): {res.get('detail')}")
    rep = res["report"]
    print(f"{GREEN}\u2713 Stationed {rep['branch']} "
          f"\u2192 {res['station']['path']}{RESET}")
    print(f"  {BOLD}Base:{RESET} {rep['base']}  "
          f"{BOLD}Tip:{RESET} {res['fetch'].get('sha') or '-'}")
    if rep.get("tests"):
        mark = "passed" if rep.get("tests_passed") else "REPORTED FAILED"
        print(f"  {BOLD}Agent tests:{RESET} {rep['tests']} ({mark})")
    if rep.get("commit_drift"):
        drift = rep["commit_drift"]
        print(f"  {YELLOW}Tip drift: reported {drift['reported']}, "
              f"fetched {drift['fetched']}{RESET}")
    diff = res.get("diff") or {}
    print(f"  {BOLD}Diff:{RESET} {diff.get('shortstat', '-')}")
    if diff.get("stat"):
        sys.stdout.write(diff["stat"])
    if args.full and diff.get("diff"):
        sys.stdout.write(diff["diff"])
    print(f"{DIM}Review, then: dev approve {res['station']['slug']}{RESET}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    from dev.approve import approve_station
    repo = _dev_repo()
    if repo is None:
        return fail("not inside a git checkout (approve needs a repo)")
    slug = (args.slug or "").strip()
    if not slug.startswith("station-"):
        return fail(f"refusing to approve '{slug}': "
                    f"approve only handles station-* slugs")
    res = approve_station(repo, slug, target=args.into,
                          message=args.message, tests=args.tests,
                          squash=args.squash, skip_gate=args.no_gate,
                          keep=args.keep)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    steps = res.get("steps") or []
    if steps:
        rc = _step_report(steps, False)
    else:
        print(f"{RED}Error: {res.get('detail')}{RESET}", file=sys.stderr)
        return 1
    if rc == 0:
        print(f"{GREEN}Station '{slug}' approved and merged.{RESET}")
    return rc


# ---------------------------------------------------------------- merges/report/resolve


def _resolve_target_path(repo: Path, target: Optional[str]) -> Optional[Path]:
    """Resolve a resolve/report target: station slug, path, or main checkout."""
    if not target:
        return repo
    text = target.strip()
    if text.startswith("station-") and "/" not in text:
        cand = repo / "wt" / text
        return cand if cand.is_dir() else None
    cand = Path(text)
    if cand.is_dir():
        return cand
    cand = repo / text
    return cand if cand.is_dir() else None


def cmd_merges(args: argparse.Namespace) -> int:
    from dev.reports import merge_queue
    repo = _dev_repo()
    if repo is None:
        return fail("not inside a git checkout (merges needs a repo)")
    queue = merge_queue(repo)
    if args.json:
        print(json.dumps(queue, indent=2))
        return 0
    counts = queue["counts"]
    print(f"{BOLD}Merge queue:{RESET} {counts['stations']} station(s), "
          f"{counts['conflicted']} conflicted, "
          f"{counts.get('worktrees', 0)} worktree(s), "
          f"{counts.get('worktrees_conflicted', 0)} wt-conflicted"
          f"{', MAIN MID-MERGE' if counts['mid_merge'] else ''}")
    for st in queue["stations"]:
        conflict = (st.get("conflict") or {})
        if conflict.get("has_conflict"):
            mark, extra = f"{RED}✗{RESET}", (f"conflicts: "
                + ", ".join(conflict["conflicting_files"][:3]))
        else:
            mark, extra = f"{GREEN}✓{RESET}", st.get("shortstat", "")
        print(f"  {mark} {CYAN}{st['slug']:<28}{RESET} "
              f"{st.get('branch', '?'):<24} {extra}")
    for wt in queue.get("worktrees", []):
        conflict = (wt.get("conflict") or {})
        if conflict.get("has_conflict"):
            mark, extra = f"{RED}✗{RESET}", (f"conflicts: "
                + ", ".join(conflict["conflicting_files"][:3]))
        else:
            mark, extra = f"{GREEN}✓{RESET}", wt.get("shortstat", "")
        print(f"  {mark} {CYAN}wt/{wt['slug']:<25}{RESET} "
              f"{wt.get('branch', '?'):<24} {extra}")
    main = queue.get("main") or {}
    if main.get("mid_merge") or main.get("has_conflict"):
        files = ", ".join((main.get("conflicting_files") or [])[:5])
        print(f"  {RED}✗{RESET} {BOLD}main checkout mid-merge{RESET}"
              f"{f': {files}' if files else ''} "
              f"{DIM}(dev resolve --abort | --continue){RESET}")
    audit = queue.get("audit") or []
    if audit:
        print(f"{BOLD}Recent approvals:{RESET}")
        for rec in audit[-5:]:
            print(f"  {DIM}{rec.get('ts', '?')} {rec.get('slug', '?')} "
                  f"→ {rec.get('target', '?')}{RESET}")
    if (not queue["stations"] and not queue.get("worktrees")
            and not counts["mid_merge"]):
        print(f"{DIM}Queue empty. Offboarded branches land here via "
              f"hat collect / dev station.{RESET}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from dev.reports import station_report
    repo = _dev_repo()
    if repo is None:
        return fail("not inside a git checkout (report needs a repo)")
    slug = (args.slug or "").strip()
    if not slug.startswith("station-"):
        return fail(f"refusing '{slug}': report only handles station-* slugs")
    rep = station_report(repo, slug, full_diff=args.full)
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0 if rep.get("ok") else 1
    if not rep.get("ok"):
        return fail(str(rep.get("detail")))
    print(f"{BOLD}Station:{RESET} {CYAN}{slug}{RESET} "
          f"({rep['branch']} → {rep['base']})")
    print(f"  {BOLD}Path:{RESET} {rep['path']}")
    diff = rep.get("diff") or {}
    print(f"  {BOLD}Diff:{RESET} {diff.get('shortstat', '-')}")
    conflict = rep.get("conflict") or {}
    if conflict.get("has_conflict"):
        print(f"  {RED}Conflicts:{RESET} "
              + ", ".join(conflict["conflicting_files"]))
    main_c = rep.get("main_conflict") or {}
    if main_c.get("mid_merge"):
        print(f"  {YELLOW}Main checkout is mid-merge — resolve it first "
              f"(dev resolve).{RESET}")
    if diff.get("stat"):
        sys.stdout.write(diff["stat"])
    if args.full and diff.get("diff"):
        sys.stdout.write(diff["diff"])
    print(f"{DIM}Merge: dev approve {slug}{RESET}")
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    from dev.reports import (abort_merge, conflict_state, continue_merge,
                             resolve_conflict)
    repo = _dev_repo()
    if repo is None:
        return fail("not inside a git checkout (resolve needs a repo)")
    path = _resolve_target_path(repo, args.target)
    if path is None:
        return fail(f"cannot resolve target '{args.target}' "
                    f"(station slug, path, or blank for main)")

    if args.abort:
        res = abort_merge(path)
    elif args.cont:
        res = continue_merge(path, args.message)
    else:
        state = conflict_state(path)
        if not state.get("has_conflict") and not state.get("mid_merge"):
            if args.json:
                print(json.dumps({"ok": True, "detail": "no conflicts",
                                  "state": state}, indent=2))
                return 0
            print(f"{GREEN}No conflicts at {path}.{RESET}")
            return 0
        mode = "editor" if args.editor else "ai"
        res = resolve_conflict(path, mode)

    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if res.get("ok"):
        print(f"{GREEN}✓ {res.get('detail')}{RESET}")
        if res.get("session"):
            print(f"{DIM}Watch: tmux attach -t {res['session']}{RESET}")
        return 0
    return fail(str(res.get("detail")))


# ---------------------------------------------------------------- panel


def cmd_panel(args: argparse.Namespace) -> int:
    import shutil
    import subprocess
    repo = _dev_repo()
    target_repo = args.repo or (str(repo) if repo else None)
    if target_repo is None:
        return fail("not inside a git checkout (panel needs a repo)")
    panel_py = Path(__file__).resolve().parent.parent.parent.parent / \
        "desktop" / "gtk" / "merge-panel.py"
    if not panel_py.is_file():
        return fail(f"merge panel not found at {panel_py}")
    if not shutil.which("python3"):
        return fail("python3 not found")
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return fail("no display (DISPLAY/WAYLAND_DISPLAY unset); "
                    "use dev merges / dev report instead")
    try:
        proc = subprocess.Popen(
            [sys.executable, str(panel_py), "--repo", target_repo],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except OSError as e:
        return fail(f"cannot launch panel: {e}")
    if not args.json:
        print(f"{GREEN}Merge panel launched (pid {proc.pid}).{RESET}")
    else:
        print(json.dumps({"ok": True, "pid": proc.pid}))
    return 0


# ---------------------------------------------------------------- status


def cmd_status(args: argparse.Namespace) -> int:
    if args.all or (not args.session and args.slot is None):
        sessions = list_sessions()
        if args.json:
            print(json.dumps(sessions, indent=2))
            return 0
        if not sessions:
            print(f"{DIM}No dev sessions. Start one: dev up --slot 1{RESET}")
            return 0
        print(f"{BOLD}{'SESSION':<18} {'TARGET':<10} {'SIZE':<12} "
              f"{'DECK':<8} {'VNC':<4} UPDATED{RESET}")
        for s in sessions:
            tgt = format_target(resolve_session_node(s),
                                int(s.get("slot") or 0))
            vnc = "yes" if s.get("vnc") else "no"
            print(f"{CYAN}{s.get('name', '?'):<18}{RESET} {tgt:<10} "
                  f"{s.get('size', '-'):<12} {s.get('deck', '-'):<8} "
                  f"{vnc:<4} {s.get('updated', '-')}")
        return 0

    name = _session_name(args)
    record = load_session(name)
    if record is None:
        return fail(f"no dev session '{name}'")
    if args.json:
        print(json.dumps(record, indent=2))
        return 0
    tgt = format_target(resolve_session_node(record),
                        int(record.get("slot") or 0))
    print(f"{BOLD}dev session:{RESET} {CYAN}{name}{RESET} ({tgt})")
    print(f"  {BOLD}Geometry:{RESET} {record.get('size', '-')} "
          f"@ {record.get('scale', 1)}x")
    print(f"  {BOLD}Deck:{RESET}     {record.get('deck', '-')}"
          f"{' (bare)' if record.get('bare') else ''}")
    print(f"  {BOLD}VNC:{RESET}      {'yes' if record.get('vnc') else 'no'}")
    print(f"  {BOLD}Updated:{RESET}  {record.get('updated', '-')}")
    return 0


# ---------------------------------------------------------------- fleet


def cmd_fleet(args: argparse.Namespace) -> int:
    """Repo readiness per fleet node (read-only fan-out)."""
    payload = collect_fleet(
        trunk=args.trunk or "main",
        timeout=max(3, int(args.timeout or 15)),
        include_self=not args.no_self)
    nodes = payload.get("nodes", [])
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    if not nodes:
        print(f"{DIM}No fleet nodes discovered.{RESET}")
        return 0
    print(f"{BOLD}{'NODE':<12} {'BRANCH':<14} {'TREE':<12} "
          f"{'LANE':<14} {'VS TRUNK':<9} {'JJ':<8} {'SWEEP':<6} "
          f"{'MERGE':<7} RESCUE{RESET}")
    for row in nodes:
        name = row.get("node", "?")
        if not row.get("reachable"):
            err = (row.get("error") or "unreachable")[:60]
            mark = f"{RED}✗{RESET}"
            print(f"{mark} {CYAN}{name:<10}{RESET} {DIM}{err}{RESET}")
            continue
        branch = row.get("branch") or "-"
        dirty = row.get("dirty_count", 0)
        tree = f"dirty×{dirty}" if row.get("dirty") else "clean"
        lane = row.get("lane") or "-"
        ahead = row.get("lane_ahead", 0)
        behind = row.get("lane_behind", 0)
        pos = f"+{ahead}/-{behind}"
        tag = " (self)" if row.get("local") else ""
        jj = jj_status(row)
        jj_mark = (f"{GREEN}{jj}{RESET}" if jj == "ok"
                   else f"{YELLOW}{jj}{RESET}")
        sw = sweeper_status(row)
        sw_mark = (f"{GREEN}{sw}{RESET}" if sw == "on"
                   else f"{YELLOW}{sw}{RESET}")
        mg = merge_status(row)
        mg_mark = (f"{GREEN}{mg}{RESET}" if mg in ("merged", "clean")
                   else f"{YELLOW}{mg}{RESET}")
        cf = conflict_status(row)
        cf_mark = (f"{GREEN}{cf}{RESET}" if cf == "-"
                   else f"{RED}{cf}{RESET}" if "!" in cf
                   else f"{YELLOW}{cf}{RESET}")
        print(f"{GREEN}●{RESET} {CYAN}{name:<10}{RESET}{DIM}{tag:<7}{RESET} "
              f"{branch:<14} {tree:<12} {lane:<14} {pos:<9} "
              f"{jj_mark:<8} {sw_mark:<6} {mg_mark:<7} {cf_mark}")
    return 0


# ---------------------------------------------------------------- agents


def cmd_agents(args: argparse.Namespace) -> int:
    """Agent runs: local ledger + optional fleet fan-out."""
    status = "history" if args.history else "running"
    payload = collect_agents(
        status=status,
        timeout=max(3, int(args.timeout or 15)),
        include_self=True,
        hosts=[] if not args.fleet else None)
    agents = payload.get("agents", [])
    errors = payload.get("errors", {})
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    if not agents and not errors:
        print(f"{DIM}No agent runs.{RESET}")
        return 0
    print(f"{BOLD}{'RUN':<28} {'STATE':<10} {'HARNESS':<10} "
          f"{'HAT':<12} TASK{RESET}")
    for row in agents:
        print(f"{CYAN}{row['badge']:<28}{RESET} "
              f"{row['state']:<10} {row['harness']:<10} "
              f"{row['hat']:<12} {row['task']}")
    for host, err in errors.items():
        print(f"{RED}✗{RESET} {CYAN}{host:<26}{RESET} "
              f"{DIM}{err[:60]}{RESET}")
    return 0


# ---------------------------------------------------------------- cgs


def cmd_cgs(args: argparse.Namespace) -> int:
    """Cgroup status / quotas on one node (whole-command --node proxy)."""
    # Remote runs never reach here: main() proxies --node wholesale.
    sub = getattr(args, "cgs_cmd", None)
    if sub == "status":
        argv: List[str] = ["status", "--json"]
        res = run_cli("cgs", argv, timeout=60)
        if res.returncode != 0:
            sys.stdout.write(res.stdout)
            sys.stderr.write(res.stderr)
            return res.returncode
        if not args.json:
            sys.stdout.write(res.stdout)
            sys.stderr.write(res.stderr)
            return 0
        try:
            payload = json.loads(res.stdout or "{}")
        except json.JSONDecodeError:
            sys.stdout.write(res.stdout)
            return 0
        unit = getattr(args, "unit", None)
        if unit:
            units = [u for u in payload.get("active_units", [])
                     if isinstance(u, dict) and u.get("id") == unit]
            if not units:
                return fail(f"no such unit '{unit}' on this node")
            payload["active_units"] = units
        print(json.dumps(payload, indent=2))
        return 0
    if sub == "set-quota":
        quota = getattr(args, "quota", None)
        if quota is None or quota < 1 or quota > 400:
            return fail(f"bad quota '{quota}' (want 1..400 percent)")
        res = run_cli("cgs", ["set-quota", args.unit, str(quota)],
                      timeout=60)
        sys.stdout.write(res.stdout)
        sys.stderr.write(res.stderr)
        return res.returncode
    if sub in ("freeze", "thaw"):
        return _cmd_cgs_freeze_thaw(args, sub)
    return fail(f"unknown dev cgs command '{sub}'")


def _cgs_unit_state(unit: str) -> Optional[Dict[str, Any]]:
    """One unit's status entry via `cgs status --json`; None when the
    engine fails or the unit is absent. Never raises."""
    res = run_cli("cgs", ["status", "--json"], timeout=60)
    if res.returncode != 0:
        return None
    try:
        payload = json.loads(res.stdout or "{}")
    except json.JSONDecodeError:
        return None
    for entry in payload.get("active_units", []):
        if isinstance(entry, dict) and entry.get("id") == unit:
            return entry
    return None


def _cmd_cgs_freeze_thaw(args: argparse.Namespace, verb: str) -> int:
    """Freeze/thaw with pre-state validation (idempotent, loud).

    Refuses no-op transitions up front: freezing an already-frozen
    unit, or thawing a running one, exits 1 with the current state
    instead of claiming a transition. Unknown units fail before any
    engine call. Post-state is verified and reported; a mismatch
    exits 1 so callers never read success off a stuck transition.
    """
    unit = getattr(args, "unit", "")
    want_frozen = verb == "freeze"
    before = _cgs_unit_state(unit)
    if before is None:
        return fail(f"no such unit '{unit}' on this node")
    is_frozen = bool(before.get("frozen")) or before.get("state") in (
        "frozen", "paused")
    if want_frozen and is_frozen:
        return fail(f"'{unit}' is already frozen "
                    f"(state={before.get('state')})")
    if not want_frozen and not is_frozen:
        return fail(f"'{unit}' is not frozen "
                    f"(state={before.get('state')})")
    res = run_cli("cgs", [verb, unit], timeout=60)
    sys.stdout.write(res.stdout)
    sys.stderr.write(res.stderr)
    if res.returncode != 0:
        return res.returncode
    after = _cgs_unit_state(unit)
    if after is None:
        return fail(f"'{unit}' vanished during {verb}")
    now_frozen = bool(after.get("frozen")) or after.get("state") in (
        "frozen", "paused")
    if now_frozen != want_frozen:
        return fail(f"'{unit}' {verb} did not take "
                    f"(state={after.get('state')})")
    past = "froze" if verb == "freeze" else "thawed"
    if args.json:
        print(json.dumps({"unit": unit, "action": verb,
                          "before": before.get("state"),
                          "after": after.get("state")}))
    else:
        print(f"{GREEN}{past} '{unit}': {before.get('state')} -> "
              f"{after.get('state')}.{RESET}")
    return 0


# ---------------------------------------------------------------- doctor


def cmd_doctor(args: argparse.Namespace) -> int:
    import shutil

    checks: List[Dict[str, Any]] = []
    for cli in ("head", "surface", "vnc", "test", "tasks", "wo",
                "pixos", "bus", "test-display", "git+", "agent"):
        path = CLI_SRC.parent / "bin" / cli
        checks.append({"check": f"cli/{cli}", "ok": path.is_file(),
                       "detail": str(path) if path.is_file()
                       else "missing from cli/bin"})
    try:
        from PIL import Image  # noqa: F401
        checks.append({"check": "pil", "ok": True, "detail": "Image diff"})
    except ImportError:
        magick = shutil.which("compare") or shutil.which("magick")
        checks.append({"check": "imagemagick", "ok": bool(magick),
                       "detail": magick or "need PIL or ImageMagick"})
    checks.append({"check": "rsync", "ok": bool(shutil.which("rsync")),
                   "detail": shutil.which("rsync") or "needed for env sync"})
    nori = shutil.which("nori")
    checks.append({"check": "nori", "ok": bool(nori),
                   "detail": nori or "needed for slot geometry"})

    if args.json:
        print(json.dumps({"checks": checks,
                          "ok": all(c["ok"] for c in checks)}, indent=2))
        return 0
    print(f"{BOLD}{CYAN}dev hub prerequisites:{RESET}")
    for c in checks:
        mark = f"{GREEN}\u2713{RESET}" if c["ok"] else f"{RED}\u2717{RESET}"
        print(f"  {mark} {BOLD}{c['check']:<14}{RESET} {c['detail']}")
    return 0 if all(c["ok"] for c in checks) else 1


# ---------------------------------------------------------------- main


DISPATCH = {
    "up": cmd_up,
    "down": cmd_down,
    "build": cmd_build,
    "test": cmd_test,
    "shot": cmd_shot,
    "fit": cmd_fit,
    "offload": cmd_offload,
    "sync": cmd_sync,
    "station": cmd_station,
    "approve": cmd_approve,
    "merges": cmd_merges,
    "report": cmd_report,
    "resolve": cmd_resolve,
    "panel": cmd_panel,
    "env": cmd_env,
    "fleet": cmd_fleet,
    "agents": cmd_agents,
    "cgs": cmd_cgs,
    "status": cmd_status,
    "doctor": cmd_doctor,
}


_GLOBAL_VALUE_FLAGS = ("--target", "--node", "--slot", "--session")
_GLOBAL_BOOL_FLAGS = ("--json",)


def hoist_global_flags(argv: List[str]) -> List[str]:
    """Move global flags to the front so both orders parse.

    Accepts `dev --slot 1 up` and `dev up --slot 1` (sibling CLIs like
    `surface` take per-subcommand flags, so users expect the latter).
    Relative order is preserved, so last-wins still holds. Only the
    known globals are hoisted; subcommand positionals keep their order.
    """
    head: List[str] = []
    tail: List[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in _GLOBAL_VALUE_FLAGS and i + 1 < len(argv):
            head += [tok, argv[i + 1]]
            i += 2
            continue
        if any(tok == f or tok.startswith(f + "=")
               for f in _GLOBAL_VALUE_FLAGS):
            head.append(tok)
            i += 1
            continue
        if tok in _GLOBAL_BOOL_FLAGS:
            head.append(tok)
            i += 1
            continue
        tail.append(tok)
        i += 1
    return head + tail


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)

    # Globals parse in either position: `dev --slot 1 up` or `dev up --slot 1`
    raw = hoist_global_flags(raw)

    # --target expands before parsing; sibling CLIs keep --node/--slot native
    try:
        raw = expand_target_argv(raw, slot_flag="--slot")
    except ValueError as e:
        parser.error(str(e))

    # Whole-command proxy: dev --node node-a <sub...> re-runs on the node
    node_val, stripped = strip_flag(raw, "--node")
    if node_val and not is_self_host(node_val):
        from common.remote_exec import proxy_to_node
        return proxy_to_node("dev", node_val, stripped)

    args = parser.parse_args(raw)
    handler = DISPATCH.get(args.cmd)
    if handler is None:
        parser.error(f"unknown dev command '{args.cmd}'")
    return handler(args)


if __name__ == "__main__":
    sys.exit(main() or 0)
