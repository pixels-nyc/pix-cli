#!/usr/bin/env python3
"""
display.py — PiX OS Display Topology, Virtual Monitor & Overlay Conjunction CLI.

Usage:
    pixos display <command> [options]
    display <command> [options]
    display [--head N] [--node HOST] <command> [options]

Targeting:
    --head N     Local head: 0 = host compositor, 1..N = nori slots
                 (default: ambient session head)
    --node HOST  Run against a remote fleet node over SSH (keeps --head)
    --target NODE[:SLOT]
                 Unified fleet address (bl:1, :2); expands to --node/--head

Commands:
    list [--json]                                 List connected displays, resolutions & attached overlays
    status [display_name] [--json]                Inspect display topology and logical geometry
    virtual <start|stop|status|mirror|isolate>    Manage virtual display streaming & tablets
    mirror [internal|stop]                        Screen clone/mirror internal display to secondary/Virtual-1
    menu / gui                                    Launch interactive GTK display settings menu
    exclusivity                                   Launch display exclusivity and focus switcher
    overlay [list | attach <id> <name> | detach]  Manage overlay surfaces attached to displays
    doctor                                        Diagnose DRM connectors, Wayland & virtual daemons
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) in sys.path:
    sys.path.remove(str(CLI_SRC))
sys.path.insert(0, str(CLI_SRC))

from display.display_manager import DisplayManager
from common.remote_exec import is_self_host, proxy_to_node, strip_flag
from common.suggest import HintParser
from common.target import expand_target_argv


def _nested_session_mod():
    """Import desktop/wm/nested_session.py by path, never by name."""
    import importlib.util
    mod_path = (Path(__file__).resolve().parent.parent.parent.parent
                / "desktop" / "wm" / "nested_session.py")
    spec = importlib.util.spec_from_file_location(
        "pixos_nested_session", str(mod_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cmd_nested(args) -> int:
    """Launch the PiX OS Niri desktop nested in a host compositor window."""
    mod = _nested_session_mod()
    if mod is None:
        print(f"{RED}nested session module not found{RESET}")
        return 1
    width = getattr(args, "width", None) or mod.DEFAULT_WIDTH
    height = getattr(args, "height", None) or mod.DEFAULT_HEIGHT
    spec = mod.build_spec(width=width, height=height)
    if spec.missing:
        print(f"{RED}missing for nested session: {', '.join(spec.missing)}{RESET}")
        print("Install via the distro package mappings "
              "(niri, waybar) or run on the PiX OS host.")
        return 1
    import signal as _signal
    try:
        leader = mod.launch(spec)
    except FileNotFoundError as e:
        print(f"{RED}{e}{RESET}")
        return 1
    comps = mod.launch_components(spec)
    print(f"{GREEN}nested Niri on {spec.socket} "
          f"({spec.width}x{spec.height}, pid {leader.pid}){RESET}")
    print("Close this window or press Ctrl+C to stop the nested session.")

    def _stop(signum=None, frame=None):
        mod.teardown(leader)
        for p in comps:
            try:
                p.wait(timeout=1.0)
            except Exception:
                pass

    for sig in (_signal.SIGINT, _signal.SIGTERM):
        try:
            _signal.signal(sig, _stop)
        except Exception:
            pass
    try:
        leader.wait()
    except KeyboardInterrupt:
        pass
    finally:
        _stop()
    print("nested session stopped.")
    return 0

# ANSI Colors
GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
BLUE = "\033[94m"
MAGENTA = "\033[95m"
CYAN = "\033[96m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"


def print_banner():
    print(f"{BOLD}{CYAN}PiX OS Display — Output Topology & Overlay Conjunction Manager{RESET}")


def cmd_list(args, manager: DisplayManager):
    outputs = manager.get_outputs()
    if args.json:
        print(json.dumps(outputs, indent=2))
        return

    print_banner()
    print(f"\n{BOLD}{'OUTPUT':<14} {'TYPE':<10} {'RESOLUTION':<16} {'SCALE':<8} {'TRANSFORM':<12} {'ATTACHED OVERLAYS'}{RESET}")
    print("=" * 90)

    for out in outputs:
        name = out["name"]
        otype = "Virtual" if out.get("is_virtual") else "Physical"
        res = f"{out.get('resolution', 'Unknown')} @ {out.get('refresh', 60)}Hz"
        scale = f"{out.get('scale', 1.0)}x"
        trans = out.get("transform", "Normal")
        attached = out.get("attached_overlays", [])
        attached_str = ", ".join(attached) if attached else f"{DIM}none{RESET}"

        name_colored = f"{CYAN}{name}{RESET}" if out.get("active") else f"{DIM}{name}{RESET}"
        print(f"{BOLD}{name_colored:<23}{RESET} {otype:<10} {res:<16} {scale:<8} {trans:<12} {GREEN}{attached_str}{RESET}")
    print("")


def cmd_status(args, manager: DisplayManager):
    outputs = manager.get_outputs()
    target_name = args.display_name.strip() if args.display_name else ""

    if not target_name:
        cmd_list(args, manager)
        return

    matched = [o for o in outputs if o["name"].lower() == target_name.lower()]
    if not matched:
        print(f"{RED}Error: Display output '{target_name}' not found.{RESET}", file=sys.stderr)
        sys.exit(1)

    out = matched[0]
    if args.json:
        print(json.dumps(out, indent=2))
        return

    print_banner()
    print(f"\n{BOLD}Display Output:{RESET} {CYAN}{out['name']}{RESET}")
    print(f"  {BOLD}Hardware Model:{RESET}  {out.get('make')} {out.get('model')}")
    print(f"  {BOLD}Virtual Output:{RESET}  {'Yes' if out.get('is_virtual') else 'No (Physical DRM)'}")
    print(f"  {BOLD}Active / Logical:{RESET} {'Yes' if out.get('active') else 'No'}")
    print(f"  {BOLD}Current Mode:{RESET}    {out.get('resolution')} @ {out.get('refresh')} Hz")
    print(f"  {BOLD}Output Scale:{RESET}    {out.get('scale')}x")
    print(f"  {BOLD}Transform:{RESET}       {out.get('transform')}")
    log = out.get("logical", {})
    if log:
        print(f"  {BOLD}Geometry:{RESET}        {log.get('width', 0)}x{log.get('height', 0)} at ({log.get('x', 0)}, {log.get('y', 0)})")
    touch_mapped = f"{GREEN}YES (input.touch.map-to-output){RESET}" if out.get("touch_mapped") else f"{DIM}No{RESET}"
    stylus_mapped = f"{GREEN}YES (active stylus target){RESET}" if out.get("stylus_mapped") else f"{DIM}No{RESET}"
    print(f"  {BOLD}Touch Input:{RESET}       {touch_mapped}")
    print(f"  {BOLD}Stylus Target:{RESET}     {stylus_mapped}")
    attached = out.get("attached_overlays", [])
    print(f"  {BOLD}Attached Overlays:{RESET} {GREEN}{', '.join(attached) if attached else 'none'}{RESET}")
    print("")


def cmd_virtual(args, manager: DisplayManager):
    action = args.virtual_action or "status"
    if action == "status":
        st = manager.virtual_status()
        if args.json:
            print(json.dumps(st, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}Virtual Display Daemon Status:{RESET}")
        running_color = GREEN if st.get("running") else YELLOW
        print(f"  {BOLD}Daemon State:{RESET} {running_color}{'RUNNING' if st.get('running') else 'STOPPED'}{RESET}")
        if st.get("pid"):
            print(f"  {BOLD}Process PID:{RESET}  {st.get('pid')}")
        if st.get("peer"):
            print(f"  {BOLD}Target Peer:{RESET}  {CYAN}{st.get('peer')}{RESET}")
        if st.get("mode"):
            print(f"  {BOLD}Mode:{RESET}         {st.get('mode')}")
        print("")
    else:
        extra_args = []
        if args.peer:
            extra_args.append(args.peer)
        if args.position:
            extra_args.append(args.position)
        if getattr(args, "nested", False):
            extra_args.append("--nested")

        res = manager.virtual_control(action, *extra_args)
        if res.get("status") == "ok":
            print(f"{GREEN}✓ Virtual display action '{action}' completed.{RESET}")
            if res.get("stdout"):
                print(f"  {res['stdout']}")
        else:
            print(f"{RED}✗ Virtual display action '{action}' failed: {res.get('error') or res.get('stderr')}{RESET}", file=sys.stderr)
            sys.exit(1)


def cmd_mirror(args, manager: DisplayManager):
    action = args.mirror_action or "internal"
    if action == "internal":
        res = manager.mirror_internal(secondary_output=args.output or "Virtual-1")
        if res.get("status") == "ok":
            print(f"{GREEN}✓ Mirroring internal display onto {res['target']} (PID: {res['pid']}){RESET}")
        else:
            print(f"{RED}✗ Mirroring failed: {res.get('error')}{RESET}", file=sys.stderr)
            sys.exit(1)
    elif action == "stop":
        res = manager.stop_mirror(secondary_output=args.output or "Virtual-1")
        print(f"{GREEN}✓ Screen mirror stopped.{RESET}")


def cmd_overlay(args, manager: DisplayManager):
    sub = args.overlay_subcommand or "list"
    if sub == "list":
        mapping = manager.get_display_overlays()
        if args.json:
            print(json.dumps(mapping, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}{'DISPLAY OUTPUT':<20} {'ATTACHED OVERLAYS'}{RESET}")
        print("=" * 60)
        for disp, oids in sorted(mapping.items()):
            oids_str = ", ".join(oids) if oids else f"{DIM}none{RESET}"
            print(f"{BOLD}{disp:<20}{RESET} {GREEN}{oids_str}{RESET}")
        print("")
    elif sub == "attach":
        if not args.overlay_id or not args.display_target:
            print(f"{RED}Usage: display overlay attach <overlay_id> <display_name>{RESET}", file=sys.stderr)
            sys.exit(1)
        manager.attach_overlay(args.display_target, args.overlay_id)
        print(f"{GREEN}✓ Attached overlay '{args.overlay_id}' to display output '{args.display_target}'{RESET}")
    elif sub == "detach":
        if not args.overlay_id:
            print(f"{RED}Usage: display overlay detach <overlay_id>{RESET}", file=sys.stderr)
            sys.exit(1)
        manager.detach_overlay(args.overlay_id)
        print(f"{GREEN}✓ Detached overlay '{args.overlay_id}' from custom display mapping (reset to default){RESET}")


def cmd_menu(args, manager: DisplayManager):
    res = manager.launch_gui()
    if res.get("status") == "ok":
        print(f"{GREEN}✓ Launched display configuration GUI (PID: {res['pid']}){RESET}")
    else:
        print(f"{RED}✗ Failed to launch display menu: {res.get('error')}{RESET}", file=sys.stderr)
        sys.exit(1)


def cmd_exclusivity(args, manager: DisplayManager):
    res = manager.launch_exclusivity()
    if res.get("status") == "ok":
        print(f"{GREEN}✓ Launched display exclusivity menu (PID: {res['pid']}){RESET}")
    else:
        print(f"{RED}✗ Failed to launch exclusivity menu: {res.get('error')}{RESET}", file=sys.stderr)
        sys.exit(1)


def cmd_doctor(args, manager: DisplayManager):
    print_banner()
    print(f"\n{BOLD}Probing PiX OS Display Subsystem Health...{RESET}\n")

    # 1. Compositor Output Check
    outputs = manager.get_outputs()
    print(f"  {GREEN}✓{RESET} {BOLD}Detected Outputs:{RESET} {len(outputs)} ({', '.join(o['name'] for o in outputs)})")

    # 2. Virtual Display script probe
    v_script = Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "scripts" / "virtual-display.py"
    if v_script.exists():
        print(f"  {GREEN}✓{RESET} {BOLD}Virtual Display Engine:{RESET} Present at {v_script}")
    else:
        print(f"  {YELLOW}!{RESET} {BOLD}Virtual Display Engine:{RESET} Missing")

    # 3. Mirroring binaries
    wl_mirror = shutil.which("wl-mirror") or shutil.which("glasses-mirror")
    if wl_mirror:
        print(f"  {GREEN}✓{RESET} {BOLD}Screen Mirroring:{RESET} Available ({wl_mirror})")
    else:
        print(f"  {YELLOW}!{RESET} {BOLD}Screen Mirroring:{RESET} wl-mirror / glasses-mirror not in PATH")

    # 4. Display Menu GUI
    d_gui = Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "scripts" / "display-menu.py"
    if d_gui.exists():
        print(f"  {GREEN}✓{RESET} {BOLD}Display GTK Menu:{RESET} Present at {d_gui}")
    else:
        print(f"  {YELLOW}!{RESET} {BOLD}Display GTK Menu:{RESET} Missing")

    # 5. Runtime health probes (compositor builds, subscriber bloat,
    #    orphaned pollers, slot deck units)
    health = manager.subsystem_health()
    print(f"\n{BOLD}Runtime Health:{RESET}")
    builds = health.get("builds", {})
    for h in health.get("heads", []):
        print(f"  {GREEN}✓{RESET} {BOLD}Head {h} Build:{RESET} {builds.get(h, '-')}")
    if health.get("build_skew"):
        print(f"  {YELLOW}!{RESET} {BOLD}Build Skew:{RESET} heads run different "
              f"compositor builds (host restart or slot redeploy pending)")
    subs = health.get("event_stream_subscribers", 0)
    if subs > 10:
        print(f"  {RED}✗{RESET} {BOLD}Event-Stream Subscribers:{RESET} {subs} "
              f"(bloat: each subscriber multiplies compositor fan-out cost)")
    else:
        print(f"  {GREEN}✓{RESET} {BOLD}Event-Stream Subscribers:{RESET} {subs}")
    orphans = health.get("orphaned_helpers", [])
    if orphans:
        print(f"  {RED}✗{RESET} {BOLD}Orphaned Waybar Helpers:{RESET} "
              f"{', '.join(map(str, orphans))} (restart orphans polling niri; "
              f"safe to kill)")
    else:
        print(f"  {GREEN}✓{RESET} {BOLD}Orphaned Waybar Helpers:{RESET} none")
    for slot, state in sorted(health.get("deck_units", {}).items()):
        mark = GREEN if state == "active" else (RED if state == "failed" else YELLOW)
        print(f"  {mark}{'✓' if state == 'active' else '!'}{RESET} "
              f"{BOLD}Deck Unit Slot {slot}:{RESET} {state}")

    print(f"\n{BOLD}Display subsystem operational.{RESET}\n")

def cmd_hotplug(args, manager: DisplayManager):
    res = manager.sync_hotplug()
    if args.json:
        print(json.dumps(res, indent=2))
        return

    print_banner()
    print(f"\n{BOLD}Display Hotplug Reconciliation:{RESET}")
    print(f"  {BOLD}Active Outputs:{RESET} {', '.join(res['active_outputs'])}")
    if res.get("rehomed"):
        print(f"  {YELLOW}Re-homed Overlays (Target Disconnected):{RESET}")
        for oid, orig in res["rehomed"].items():
            print(f"    • {BOLD}{oid:<18}{RESET} {orig} → primary display (eDP-1)")
    if res.get("restored"):
        print(f"  {GREEN}Restored Overlays (Target Reconnected):{RESET}")
        for oid, orig in res["restored"].items():
            print(f"    • {BOLD}{oid:<18}{RESET} restored to {orig}")
    if not res.get("rehomed") and not res.get("restored"):
        print(f"  {DIM}All overlay surfaces are mapped to active, connected displays.{RESET}")
    print("")


def cmd_runvars(args, manager: DisplayManager):
    target = args.display_name.strip() if args.display_name else "default"
    run_vars = manager.get_run_vars(target)
    if args.json:
        print(json.dumps(run_vars, indent=2))
        return

    print_banner()
    print(f"\n{BOLD}Unique Run Variables for Display '{target}':{RESET}")
    print("=" * 64)
    for k, v in run_vars.items():
        print(f"  {CYAN}{k:<24}{RESET} = {BOLD}{v}{RESET}")
    print("")


def cmd_move(args, manager: DisplayManager):
    res = manager.move_overlay(args.overlay_id, args.target_display)
    if res.get("status") == "ok":
        print(f"{GREEN}✓ Moved overlay '{args.overlay_id}' to display '{args.target_display}' (PID: {res.get('pid')}){RESET}")
    else:
        print(f"{RED}✗ Failed to move overlay '{args.overlay_id}': {res.get('error')}{RESET}", file=sys.stderr)
def cmd_orientation(args, manager: DisplayManager):
    target = args.display_name.strip() if getattr(args, "display_name", None) else None
    info = manager.sync_orientation_flags(target)

    if args.json:
        print(json.dumps(info, indent=2))
        return

    print_banner()
    print(f"\n{BOLD}Display Orientation & System Flags:{RESET}")
    print("=" * 64)
    orient_color = CYAN if info["orientation"] == "portrait" else GREEN
    print(f"  {BOLD}Orientation:{RESET}          {orient_color}{info['orientation'].upper()}{RESET}")
    print(f"  {BOLD}Target Display:{RESET}       {CYAN}{info['target_display']}{RESET}")
    print(f"  {BOLD}Portrait Flag:{RESET}        {BOLD}{'1 (ACTIVE)' if info['portrait_mode'] else '0 (INACTIVE)'}{RESET}")
    kb_color = GREEN if info["keyboard_spawn"] else DIM
    print(f"  {BOLD}Keyboard Auto-Spawn:{RESET}  {kb_color}{'1 (ENABLED)' if info['keyboard_spawn'] else '0 (DISABLED)'}{RESET}")
    print(f"  {BOLD}Tablet Mode:{RESET}          {BOLD}{'ON' if info['tablet_mode'] else 'OFF'}{RESET}")
    print(f"\n{BOLD}Output Geometries:{RESET}")
    for d in info.get("displays", []):
        port_mark = f"{YELLOW}[PORTRAIT]{RESET}" if d["is_portrait"] else f"{DIM}[LANDSCAPE]{RESET}"
        print(f"  • {BOLD}{d['name']:<12}{RESET} {d['width']}x{d['height']}  (Transform: {d['transform']})  {port_mark}")
    print("")


def cmd_keyboard(args, manager: DisplayManager):
    action = args.keyboard_action or "status"

    if action == "status":
        st = manager.get_keyboard_status()
        if args.json:
            print(json.dumps(st, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}PiX OS Touch Keyboard Subsystem Status:{RESET}")
        print("=" * 64)
        daemon_str = f"{GREEN}RUNNING (PID {st.get('pid')}){RESET}" if st.get("daemon_running") else f"{YELLOW}STOPPED{RESET}"
        print(f"  {BOLD}Daemon State:{RESET}          {daemon_str}")
        print(f"  {BOLD}Lifecycle State:{RESET}       {CYAN}{st.get('state', 'unknown').upper()}{RESET}")
        backend_color = GREEN if st.get("backend_status") == "visible" else (YELLOW if st.get("backend_status") == "hidden" else DIM)
        print(f"  {BOLD}Virtual Keyboard:{RESET}      {backend_color}{st.get('backend_status', 'unknown').upper()}{RESET}")
        print(f"  {BOLD}Auto-Spawn Flag:{RESET}       {BOLD}{'1 (ACTIVE)' if st.get('keyboard_spawn_flag') else '0 (INACTIVE)'}{RESET}")
        if st.get("warm_idle_remaining_seconds") is not None:
            print(f"  {BOLD}Warm Cache Countdown:{RESET} {YELLOW}{st.get('warm_idle_remaining_seconds')}s remaining before stop{RESET}")
        print("")

    elif action == "daemon":
        print_banner()
        print(f"\n{BOLD}Starting PiX OS Touch Keyboard Daemon...{RESET}")
        timeout = getattr(args, "timeout", 60.0) or 60.0
        from display.touch_keyboard_daemon import TouchKeyboardDaemon
        daemon = TouchKeyboardDaemon(warm_timeout=timeout)
        try:
            daemon.run()
        except KeyboardInterrupt:
            print(f"\n{DIM}Daemon stopped.{RESET}")

    elif action in ("show", "hide", "toggle", "stop", "hidden"):
        res = manager.control_keyboard(action)
        if res.get("status") == "ok":
            print(f"{GREEN}✓ Sent action '{action}' to virtual keyboard.{RESET}")
            if res.get("stdout"):
                print(f"  {res['stdout']}")
        else:
            print(f"{RED}✗ Failed to send action '{action}': {res.get('error')}{RESET}", file=sys.stderr)
            sys.exit(1)


def cmd_tablet(args, manager: DisplayManager):
    action = args.tablet_action or "status"

    if getattr(args, "paging", None) is not None:
        paging_val = args.paging.lower() in ("on", "true", "1")
        manager.set_tablet_paging(paging_val)
        if not args.json and action == "status":
            print(f"{GREEN}✓ Single-column tablet paging set to: {BOLD}{paging_val}{RESET}")

    if action == "status":
        st = manager.get_tablet_status()
        if args.json:
            print(json.dumps(st, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}PiX OS Tablet Mode & Layout Status:{RESET}")
        print("=" * 64)
        tablet_str = f"{GREEN}ACTIVE (TABLET){RESET}" if st.get("tablet_mode") else f"{CYAN}INACTIVE (DESKTOP / CLAMSHELL){RESET}"
        print(f"  {BOLD}Tablet Mode:{RESET}             {tablet_str}")
        print(f"  {BOLD}Orientation:{RESET}             {st.get('orientation', 'landscape').upper()}")
        print(f"  {BOLD}Single-Column Paging:{RESET}    {BOLD}{'ON' if st.get('tablet_column_paging') else 'OFF (passive geometry)'}{RESET}")
        print(f"  {BOLD}Portrait Full-Fit:{RESET}       {BOLD}{'ON' if st.get('portrait_full_fit') else 'OFF'}{RESET}")
        print(f"  {BOLD}Keyboard Auto-Spawn:{RESET}     {BOLD}{'ENABLED' if st.get('keyboard_spawn') else 'DISABLED'}{RESET}")
        print(f"  {BOLD}Hardware Sensor:{RESET}         {st.get('sensor_source', 'none')}")
        print("")

    elif action in ("toggle", "on", "off"):
        res = manager.set_tablet_mode(action)
        if args.json:
            print(json.dumps(res, indent=2))
            return
        if res.get("status") == "ok":
            print(f"{GREEN}✓ Tablet mode set to: {BOLD}{'ON' if res.get('tablet_mode') else 'OFF'}{RESET}")
            if res.get("stdout"):
                print(f"  {res['stdout']}")
        else:
            print(f"{RED}✗ Failed to set tablet mode: {res.get('error')}{RESET}", file=sys.stderr)
            sys.exit(1)


def cmd_stylus(args, manager: DisplayManager):
    action = args.stylus_action or "status"
    if action == "status":
        st = manager.get_stylus_status()
        if getattr(args, "json", False):
            print(json.dumps(st, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}Stylus & Digitizer Subsystem Status:{RESET}")
        print("=" * 64)
        print(f"  {BOLD}Active Mapping Mode:{RESET}   {CYAN}{st.get('mode', 'unknown').upper()}{RESET}")
        print(f"  {BOLD}Primary Device:{RESET}        {BOLD}{st.get('primary_device', 'Unknown')}{RESET}")
        print(f"  {BOLD}Calibration Matrix:{RESET}    {st.get('calibration_matrix', 'Identity')}")
        sync_str = f"{GREEN}RUNNING{RESET}" if st.get("window_sync_running") else f"{DIM}STOPPED{RESET}"
        print(f"  {BOLD}Window Sync Daemon:{RESET}    {sync_str}")
        print(f"  {BOLD}Connected Devices:{RESET}     {st.get('device_count', 0)}")
        print("")
    elif action == "map":
        mode = getattr(args, "mode", None)
        if not mode:
            print(f"{RED}Usage: display stylus map <mode|output>{RESET}", file=sys.stderr)
            sys.exit(1)
        res = manager.map_stylus(mode)
        if res.get("status") == "ok":
            print(f"{GREEN}✓ Stylus mapped to '{mode}'.{RESET}")
            if res.get("stdout"):
                print(f"  {res['stdout']}")
        else:
            print(f"{RED}✗ Failed to map stylus: {res.get('error')}{RESET}", file=sys.stderr)
            sys.exit(1)
    elif action == "cycle":
        res = manager.cycle_stylus()
        if res.get("status") == "ok":
            print(f"{GREEN}✓ Cycled stylus mapping → {CYAN}{res.get('mode')}{RESET}")
            if res.get("stdout"):
                print(f"  {res['stdout']}")
        else:
            print(f"{RED}✗ Failed to cycle stylus: {res.get('error')}{RESET}", file=sys.stderr)
            sys.exit(1)
    elif action == "calibrate":
        reset = getattr(args, "reset", False)
        res = manager.calibrate_stylus(reset=reset)
        if res.get("status") == "ok":
            if reset:
                print(f"{GREEN}✓ Stylus calibration matrix reset to identity.{RESET}")
            else:
                print(f"{GREEN}✓ Launched stylus calibration GUI (PID: {res.get('pid')}){RESET}")
        else:
            print(f"{RED}✗ Calibration failed: {res.get('error')}{RESET}", file=sys.stderr)
            sys.exit(1)


def cmd_touch(args, manager: DisplayManager):
    action = args.touch_action or "status"
    if action == "status":
        st = manager.get_touch_status()
        if getattr(args, "json", False):
            print(json.dumps(st, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}Touchscreen Subsystem Status:{RESET}")
        print("=" * 64)
        print(f"  {BOLD}Mapped Output:{RESET}         {CYAN}{st.get('mapped_output', 'eDP-1')}{RESET}")
        tab_str = f"{GREEN}ON{RESET}" if st.get("tablet_mode") else f"{DIM}OFF{RESET}"
        print(f"  {BOLD}Tablet Mode:{RESET}           {tab_str}")
        print(f"  {BOLD}Palm Rejection:{RESET}        {st.get('palm_rejection', 'inactive')}")
        print(f"  {BOLD}Connected Devices:{RESET}     {st.get('device_count', 0)}")
        print("")
    elif action == "map":
        target = getattr(args, "output_name", None)
        if not target:
            print(f"{RED}Usage: display touch map <output_name>{RESET}", file=sys.stderr)
            sys.exit(1)
        res = manager.map_touch(target)
        if res.get("status") == "ok":
            print(f"{GREEN}✓ Touchscreen mapped to output '{target}'.{RESET}")
        else:
            print(f"{RED}✗ Failed to map touch: {res.get('error')}{RESET}", file=sys.stderr)
            sys.exit(1)
    elif action in ("gestures", "gesture"):
        st = manager.get_touch_status()
        gestures = st.get("gestures", {})
        if getattr(args, "json", False):
            print(json.dumps(gestures, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}Configured Touch Gestures:{RESET}")
        print("=" * 64)
        for g_id, g in gestures.items():
            print(f"  • {BOLD}{g_id.replace('_', ' ').title():<24}{RESET} → {GREEN}{g.get('action')}{RESET}")
            if g.get("description"):
                print(f"    {DIM}{g['description']}{RESET}")
        print("")


def cmd_broker(args, manager: DisplayManager):
    import time
    from overlay.niri_event_broker import NiriEventBrokerClient
    client = NiriEventBrokerClient()
    action = args.broker_action or "status"

    if action == "status":
        st = client.get_status()
        if args.json:
            print(json.dumps(st, indent=2))
            return
        print_banner()
        print(f"\n{BOLD}Niri Event Broker Status:{RESET}")
        print(f"  {BOLD}Socket Path:{RESET}      {st['broker_socket']}")
        print(f"  {BOLD}Status:{RESET}           {GREEN}Connected{RESET}" if st["broker_available"] else f"  {BOLD}Status:{RESET}           {YELLOW}Offline / Missing{RESET}")
        print(f"  {BOLD}Niri Socket:{RESET}      {st['niri_socket'] or 'Inherited'}")
        print(f"  {BOLD}Wayland Output:{RESET}   {st['wayland_display'] or 'default'}\n")

    elif action == "sync":
        sync_res = client.sync_now()
        if args.json:
            print(json.dumps(sync_res, indent=2))
            return
        print_banner()
        print(f"\n{GREEN}✓ Reconciled displays and overlay states via Niri Broker.{RESET}")
        print(f"  Active Outputs: {', '.join(sync_res['hotplug'].get('active_outputs', []))}")

    elif action == "listen":
        print_banner()
        print(f"\n{BOLD}Subscribing to Niri Event Broker stream... (Ctrl+C to stop){RESET}\n")
        count = 0
        max_events = getattr(args, "max_events", None)
        try:
            for raw_line in client.stream_events():
                parsed = client.parse_event_line(raw_line)
                if parsed:
                    dispatch_res = client.dispatch_event(parsed)
                    print(f"[{time.strftime('%H:%M:%S')}] {CYAN}{list(parsed.keys())[0]}{RESET} → {dispatch_res.get('actions_taken')}")
                    count += 1
                    if args.once or (max_events and count >= max_events):
                        break
        except KeyboardInterrupt:
            print(f"\n{DIM}Stopped listening to broker.{RESET}")


def cmd_heads(args, manager: DisplayManager):
    """List display heads: Head 0 (Physical Host) and Virtual Sockets 1..9+."""
    from display.lease import HeadLeaseManager
    hlm = HeadLeaseManager()
    heads = hlm.list_heads(max_head=getattr(args, "max_heads", 9), include_host=True)
    if getattr(args, "json", False):
        print(json.dumps({"heads": heads}, indent=2))
        return 0

    print(f"\n{BOLD}{CYAN}=== PiX OS Display Heads (Host Desktop + Virtual Sockets) ==={RESET}")
    print(f"{'HEAD':<8} {'SOCKET':<15} {'ALIAS':<16} {'KIND':<16} {'STATUS':<12} {'OWNER / ROLE'}")
    print("-" * 88)
    for h in heads:
        head_num = h["head"]
        sock = h["socket"]
        alias = h["alias"]
        kind = h.get("kind", "virtual_slot").upper()
        status = h["status"].upper()
        lease = h.get("lease") or {}
        if head_num == 0:
            owner_str = f"{BOLD}{GREEN}super (Host Sovereign Session){RESET}"
            status_color = f"{BOLD}{MAGENTA}"
            kind_color = f"{BOLD}{CYAN}"
            h_label = "Head 0*"
        else:
            pid = lease.get("pid")
            harness = lease.get("harness")
            task = lease.get("task")
            owner_str = f"PID {pid} ({harness})" if pid else "-"
            if task:
                owner_str += f" [{task}]"
            status_color = GREEN if status == "CLAIMED" else (YELLOW if status == "AVAILABLE" else DIM)
            kind_color = BLUE
            h_label = f"Head {head_num}"

        print(f"{h_label:<8} {sock:<15} {alias:<16} {kind_color}{kind:<16}{RESET} {status_color}{status:<12}{RESET} {owner_str}")
    print(f"{DIM}* Head 0 is the physical host desktop session (DRM/eDP-1) and is protected from agent claims.{RESET}\n")
    return 0


def cmd_claim(args, manager: DisplayManager):
    """Claim a virtual head socket for an agent run."""
    from display.lease import HeadLeaseManager
    hlm = HeadLeaseManager()
    head_arg = getattr(args, "head_num", None)
    res = hlm.claim(
        head=head_arg,
        harness=getattr(args, "harness", None),
        task=getattr(args, "task", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if res.get("ok"):
        print(f"{GREEN}Successfully claimed virtual Head {res['head']} ({res['socket']}){RESET}")
        print(f"Alias:   {res['alias']}")
        print(f"Env:     WAYLAND_DISPLAY={res['socket']}")
    else:
        print(f"{RED}Claim failed: {res.get('error')}{RESET}")
        return 1
    return 0


def cmd_release(args, manager: DisplayManager):
    """Release a claimed virtual head socket."""
    from display.lease import HeadLeaseManager
    hlm = HeadLeaseManager()
    head_num = getattr(args, "head_num", 1)
    ok = hlm.release(head=head_num, force=getattr(args, "force", False))
    if getattr(args, "json", False):
        print(json.dumps({"ok": ok, "head": head_num}, indent=2))
        return 0 if ok else 1

    if ok:
        print(f"{GREEN}Released virtual Head {head_num}{RESET}")
    else:
        print(f"{RED}Failed to release virtual Head {head_num}{RESET}")
        return 1
    return 0


def cmd_shot(args, manager: DisplayManager):
    """Capture a screenshot of a virtual head."""
    from display.lease import HeadLeaseManager
    hlm = HeadLeaseManager()
    head_num = getattr(args, "head_num", 1)
    out_path = Path(args.output) if getattr(args, "output", None) else None
    res = hlm.capture_shot(head=head_num, output_path=out_path)
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if res.get("ok"):
        print(f"{GREEN}Captured screenshot of Head {head_num}: {res['path']}{RESET}")
    else:
        print(f"{RED}Capture failed: {res.get('error')}{RESET}")
        return 1
    return 0


def cmd_exec(args, manager: DisplayManager):
    """Execute a command bound to a virtual head's WAYLAND_DISPLAY."""
    head_num = getattr(args, "head_num", 1)
    cmd = args.run_cmd
    if not cmd:
        print(f"{RED}No command specified to execute{RESET}")
        return 2

    env = dict(os.environ)
    env["WAYLAND_DISPLAY"] = f"wayland-{head_num}"
    try:
        proc = subprocess.run(cmd, env=env)
        return proc.returncode
    except Exception as e:
        print(f"{RED}Execution failed: {e}{RESET}")
        return 1


HEAD_HELP = "Local head: 0 = host compositor, 1..N = nori slots (default: ambient)"
NODE_HELP = "Remote fleet node alias (proxies this command over SSH)"
TARGET_HELP = "Unified fleet address <node>:<slot> (e.g. bl:1, :2); expands to --node/--head"


def _add_targeting(sub: argparse.ArgumentParser) -> None:
    # SUPPRESS defaults so a subcommand flag overrides the top-level one
    # instead of its default clobbering it.
    sub.add_argument("--head", type=int, default=argparse.SUPPRESS, help=HEAD_HELP)
    sub.add_argument("--node", default=argparse.SUPPRESS, help=NODE_HELP)


def build_parser() -> argparse.ArgumentParser:
    parser = HintParser(
        prog="display",
        description="PiX OS Display Topology, Virtual Monitor & Overlay Conjunction CLI.",
        epilog="--target <node>:<slot> (e.g. bl:1, :2) expands to --node/--head.",
    )
    parser.add_argument("--head", type=int, default=None, help=HEAD_HELP)
    parser.add_argument("--node", default=None, help=NODE_HELP)
    subparsers = parser.add_subparsers(dest="command", help="Display subcommands",
                                       parser_class=HintParser)

    # list
    p_list = subparsers.add_parser("list", help="List connected displays and attached overlays")
    p_list.add_argument("--json", action="store_true", help="Output in JSON format")

    # status
    p_status = subparsers.add_parser("status", help="Inspect display topology and logical layout")
    p_status.add_argument("display_name", nargs="?", default="", help="Output name (eDP-1, Virtual-1)")
    p_status.add_argument("--json", action="store_true", help="Output in JSON format")

    # virtual
    p_virt = subparsers.add_parser("virtual", help="Manage virtual displays and tablet streaming")
    p_virt.add_argument("virtual_action", nargs="?", default="status", choices=["status", "start", "stop", "relaunch", "isolate", "attach", "weylus", "tablet", "set-position"], help="Virtual action")
    p_virt.add_argument("peer", nargs="?", default="", help="Target peer host or IP")
    p_virt.add_argument("position", nargs="?", default="right", choices=["right", "left", "above", "below", "isolate"], help="Layout positioning")
    p_virt.add_argument("--nested", "-n", action="store_true", help="Force nested compositor")
    p_virt.add_argument("--json", action="store_true", help="Output status in JSON format")

    # mirror
    p_mirror = subparsers.add_parser("mirror", help="Mirror internal display to secondary/virtual output")
    p_mirror.add_argument("mirror_action", nargs="?", default="internal", choices=["internal", "stop"], help="Mirror action")
    p_mirror.add_argument("--output", default="Virtual-1", help="Target output to mirror to (default: Virtual-1)")

    # menu / gui
    subparsers.add_parser("menu", aliases=["gui"], help="Launch GTK display configuration menu")

    # exclusivity
    subparsers.add_parser("exclusivity", help="Launch display exclusivity and focus menu")

    # overlay
    p_overlay = subparsers.add_parser("overlay", help="Manage overlay surfaces attached to displays")
    p_overlay.add_argument("overlay_subcommand", nargs="?", default="list", choices=["list", "attach", "detach"], help="Overlay action")
    p_overlay.add_argument("overlay_id", nargs="?", default="", help="Overlay surface ID")
    p_overlay.add_argument("display_target", nargs="?", default="", help="Target display output name (eDP-1, Virtual-1)")
    p_overlay.add_argument("--json", action="store_true", help="Output in JSON format")

    # move
    p_move = subparsers.add_parser("move", help="Move an overlay surface to target display, preventing duplicate instances")
    p_move.add_argument("overlay_id", help="Overlay surface ID to move")
    p_move.add_argument("target_display", help="Target display output name (eDP-1, Virtual-1)")

    # runvars
    p_runvars = subparsers.add_parser("runvars", help="Inspect unique per-display runtime variables")
    p_runvars.add_argument("display_name", nargs="?", default="", help="Display output name (eDP-1, Virtual-1)")
    p_runvars.add_argument("--json", action="store_true", help="Output in JSON format")

    # hotplug / sync
    p_hotplug = subparsers.add_parser("hotplug", aliases=["sync"], help="Reconcile and re-home overlays on display connect/disconnect")
    p_hotplug.add_argument("--json", action="store_true", help="Output in JSON format")

    # broker
    p_broker = subparsers.add_parser("broker", help="Niri Event Broker integration (status, sync, listen)")
    p_broker.add_argument("broker_action", nargs="?", default="status", choices=["status", "sync", "listen"], help="Broker action")
    p_broker.add_argument("--once", action="store_true", help="Read only one event before exiting")
    p_broker.add_argument("--max-events", type=int, help="Maximum events to receive before exiting")
    p_broker.add_argument("--json", action="store_true", help="Output in JSON format")

    # orientation
    p_orient = subparsers.add_parser("orientation", help="Inspect and synchronize display orientation and keyboard spawn flags")
    p_orient.add_argument("display_name", nargs="?", default="", help="Target display output name (eDP-1, Virtual-1)")
    p_orient.add_argument("--sync", action="store_true", help="Force active re-synchronization of orientation flags")
    p_orient.add_argument("--json", action="store_true", help="Output in JSON format")

    # keyboard
    p_keyboard = subparsers.add_parser("keyboard", help="Manage on-screen touch keyboard and lifecycle daemon")
    p_keyboard.add_argument("keyboard_action", nargs="?", default="status", choices=["status", "show", "hide", "toggle", "stop", "daemon"], help="Keyboard action")
    p_keyboard.add_argument("--timeout", type=float, default=60.0, help="Warm cache idle timeout in seconds (default: 60.0)")
    p_keyboard.add_argument("--json", action="store_true", help="Output status in JSON format")

    # tablet
    p_tablet = subparsers.add_parser("tablet", help="Inspect and control tablet mode state and layout paging")
    p_tablet.add_argument("tablet_action", nargs="?", default="status", choices=["status", "toggle", "on", "off"], help="Tablet action")
    p_tablet.add_argument("--paging", choices=["on", "off", "true", "false"], help="Configure single-column paging in tablet mode")
    p_tablet.add_argument("--json", action="store_true", help="Output status in JSON format")

    # stylus
    p_stylus = subparsers.add_parser("stylus", help="Inspect and control stylus/digitizer output mapping and calibration")
    p_stylus.add_argument("stylus_action", nargs="?", default="status", choices=["status", "map", "cycle", "calibrate"], help="Stylus action")
    p_stylus.add_argument("mode", nargs="?", help="Mapping mode or output (eDP-1, focused, window, span) for 'map'")
    p_stylus.add_argument("--reset", action="store_true", help="Reset calibration matrix to identity")
    p_stylus.add_argument("--json", action="store_true", help="Output status in JSON format")

    # touch
    p_touch = subparsers.add_parser("touch", help="Inspect and control touchscreen output mapping and gestures")
    p_touch.add_argument("touch_action", nargs="?", default="status", choices=["status", "map", "gestures"], help="Touch action")
    p_touch.add_argument("output_name", nargs="?", help="Target output name for 'map' (e.g. eDP-1, DP-2)")
    p_touch.add_argument("--json", action="store_true", help="Output status in JSON format")

    # nested
    p_nested = subparsers.add_parser("nested", help="Preview the PiX OS Niri desktop nested in a host compositor window")
    p_nested.add_argument("--width", type=int, default=1920, help="Nested window width (default: 1920)")
    p_nested.add_argument("--height", type=int, default=1080, help="Nested window height (default: 1080)")

    # heads
    p_heads = subparsers.add_parser("heads", help="List dynamic virtual display heads (1..9+) and active leases")
    p_heads.add_argument("--json", action="store_true", help="Output in JSON format")

    # claim
    p_claim = subparsers.add_parser("claim", help="Claim a virtual display head for an agent run")
    p_claim.add_argument("head_num", nargs="?", type=int, help="Specific head number to claim (1..9+)")
    p_claim.add_argument("--harness", help="Agent harness name (agy, muse, codex, etc.)")
    p_claim.add_argument("--task", help="Task ID or slug")
    p_claim.add_argument("--json", action="store_true", help="Output in JSON format")

    # release
    p_release = subparsers.add_parser("release", help="Release a claimed virtual display head")
    p_release.add_argument("head_num", type=int, help="Head number to release (1..9+)")
    p_release.add_argument("--force", action="store_true", help="Force release regardless of PID owner")
    p_release.add_argument("--json", action="store_true", help="Output in JSON format")

    # shot
    p_shot = subparsers.add_parser("shot", help="Capture a screenshot of a virtual head")
    p_shot.add_argument("--head-target", dest="head_num", type=int, default=1, help="Head number to capture (default: 1)")
    p_shot.add_argument("output", nargs="?", help="Output file path (PNG)")
    p_shot.add_argument("--json", action="store_true", help="Output in JSON format")

    # exec
    p_exec = subparsers.add_parser("exec", help="Execute a command bound to a virtual head's WAYLAND_DISPLAY")
    p_exec.add_argument("--head-target", dest="head_num", type=int, default=1, help="Head number (default: 1)")
    p_exec.add_argument("run_cmd", nargs=argparse.REMAINDER, help="Command to execute")

    # doctor
    subparsers.add_parser("doctor", help="Check display subsystem health")

    # Every subcommand accepts --head/--node (aliases share parser objects).
    seen = set()
    for sub in subparsers.choices.values():
        if id(sub) not in seen:
            seen.add(id(sub))
            _add_targeting(sub)

    return parser


def main():
    parser = build_parser()
    try:
        sys.argv[1:] = expand_target_argv(sys.argv[1:])
    except ValueError as e:
        parser.error(str(e))
    args = parser.parse_args()

    node = getattr(args, "node", None)
    if node and not is_self_host(node):
        # Remote head: re-run this same CLI on the node, keeping --head.
        _, fwd = strip_flag(sys.argv[1:], "--node")
        return proxy_to_node("display", node, fwd)

    manager = DisplayManager(head=getattr(args, "head", None))

    if not args.command:
        cmd_list(args, manager)
        return 0

    cmd = args.command
    if cmd == "list":
        cmd_list(args, manager)
    elif cmd == "status":
        cmd_status(args, manager)
    elif cmd == "virtual":
        cmd_virtual(args, manager)
    elif cmd == "mirror":
        cmd_mirror(args, manager)
    elif cmd in ("menu", "gui"):
        cmd_menu(args, manager)
    elif cmd == "exclusivity":
        cmd_exclusivity(args, manager)
    elif cmd == "overlay":
        cmd_overlay(args, manager)
    elif cmd == "move":
        cmd_move(args, manager)
    elif cmd == "runvars":
        cmd_runvars(args, manager)
    elif cmd in ("hotplug", "sync"):
        cmd_hotplug(args, manager)
    elif cmd == "orientation":
        cmd_orientation(args, manager)
    elif cmd == "keyboard":
        cmd_keyboard(args, manager)
    elif cmd == "tablet":
        cmd_tablet(args, manager)
    elif cmd == "stylus":
        cmd_stylus(args, manager)
    elif cmd == "touch":
        cmd_touch(args, manager)
    elif cmd == "broker":
        cmd_broker(args, manager)
    elif cmd == "nested":
        return cmd_nested(args)
    elif cmd == "heads":
        return cmd_heads(args, manager)
    elif cmd == "claim":
        return cmd_claim(args, manager)
    elif cmd == "release":
        return cmd_release(args, manager)
    elif cmd == "shot":
        return cmd_shot(args, manager)
    elif cmd == "exec":
        return cmd_exec(args, manager)
    elif cmd == "doctor":
        cmd_doctor(args, manager)
    else:
        parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
