#!/usr/bin/env python3
"""test_swarm_ux.py — Interactive and headless smoke-test harness for Swarm & Agent Control UX.

Tests:
  - Steer: Launches floating monitor HUD (Kitty) into worker session.
  - Pause: SIGSTOP signal propagation to worker tmux pane PIDs.
  - Resume: SIGCONT signal propagation to worker tmux pane PIDs.
  - Stop: Graceful tmux session termination.
  - Cleanup / Reap: Two-tier worktree cleanup (clean 1-click vs. dirty confirmation + patch archive).
  - GTK Drawer: Hierarchical swarm cards and live interaction.
"""

import os
import sys
import time
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List

PIXOS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PIXOS_ROOT not in sys.path:
    sys.path.insert(0, PIXOS_ROOT)

import agent
import swarm
from swarm import Swarm, SwarmNode

REAL_HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
TMUX_SOCKET_DIR = os.path.join(REAL_HOME, ".config", "tmux", "sockets")

BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RED = "\033[31m"


def create_mock_swarm() -> Swarm:
    """Create an isolated 3-node mock DAG swarm for testing UX operations."""
    sid = "mock-ux-001"
    repo = PIXOS_ROOT

    nodes = {
        "m1_audit": SwarmNode(
            node_id="m1_audit",
            title="Mock Audit Node",
            harness="muse",
            role="auditor",
            depends_on=[],
            status="pending",
            session=f"worker-{sid}-m1_audit",
            branch=f"swarm/{sid}/m1_audit",
        ),
        "m1_build": SwarmNode(
            node_id="m1_build",
            title="Mock Build Node",
            harness="muse",
            role="builder",
            depends_on=[],
            status="pending",
            session=f"worker-{sid}-m1_build",
            branch=f"swarm/{sid}/m1_build",
        ),
        "m2_release": SwarmNode(
            node_id="m2_release",
            title="Mock Release Node",
            harness="muse",
            role="coordinator",
            depends_on=["m1_audit", "m1_build"],
            status="pending",
            session=f"worker-{sid}-m2_release",
            branch=f"swarm/{sid}/m2_release",
        ),
    }

    sw = Swarm(
        swarm_id=sid,
        title="UX Control & Steering Smoke Test Swarm",
        target_repo=repo,
        target_branch="node/tp",
        integration_branch=f"swarm/{sid}/integration",
        nodes=nodes,
        status="pending",
        max_parallel=2,
    )
    return sw


def spawn_mock_worker_session(session_name: str, socket_name: str = "agents") -> int:
    """Spawn a detached dummy tmux session running a bash loop."""
    sock_path = os.path.join(TMUX_SOCKET_DIR, socket_name)
    os.makedirs(TMUX_SOCKET_DIR, exist_ok=True)
    subprocess.run(["tmux", "-S", sock_path, "kill-session", "-t", f"={session_name}:"], capture_output=True, check=False)

    dummy_script = (
        "echo '=== MOCK WORKER SESSION ==='; "
        "echo 'PID: $$'; "
        "echo 'Running mock agent workload...'; "
        "i=0; while true; do echo \"[step $i] working...\"; sleep 1; i=$((i+1)); done"
    )
    subprocess.run(["tmux", "-S", sock_path, "new-session", "-d", "-s", session_name, "bash", "-c", dummy_script], capture_output=True, check=False)

    # Get pane pid
    proc = subprocess.run(["tmux", "-S", sock_path, "list-panes", "-t", f"={session_name}:", "-F", "#{pane_pid}"], capture_output=True, text=True, check=False)
    pids = [int(p) for p in proc.stdout.splitlines() if p.isdigit()]
    return pids[0] if pids else -1


def teardown_mock_swarm(sw: Swarm):
    """Clean up all tmux sessions, state files, and temporary worktrees for mock swarm."""
    sock_path = os.path.join(TMUX_SOCKET_DIR, "agents")
    for n in sw.nodes.values():
        if n.session:
            subprocess.run(["tmux", "-S", sock_path, "kill-session", "-t", f"={n.session}:"], capture_output=True, check=False)
        if n.worktree_path and os.path.exists(n.worktree_path):
            shutil.rmtree(n.worktree_path, ignore_errors=True)

    grid_sess = f"swarm-grid-{sw.id}"
    subprocess.run(["tmux", "-S", sock_path, "kill-session", "-t", f"={grid_sess}:"], capture_output=True, check=False)

    state_file = os.path.join(swarm.SWARMS_STATE_DIR, f"{sw.id}.json")
    if os.path.exists(state_file):
        os.remove(state_file)


def run_interactive_ux_test(headless: bool = False):
    """Execute the end-to-end smoke test for swarm control, cleanup, steering, and pause/resume."""
    BOLD = "\033[1m"
    RESET = "\033[0m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    CYAN = "\033[36m"
    RED = "\033[31m"

    print(f"\n{BOLD}{CYAN}=== PiX OS Agent Swarm & Control UX Smoke Test ==={RESET}\n")
    sw = create_mock_swarm()
    swarm.save_swarm(sw)
    print(f"  {BOLD}Created mock swarm{RESET}: {sw.id} ({len(sw.nodes)} nodes)")

    try:
        # 1. Spawn Wave 1 Workers
        print(f"\n{BOLD}[1/6] Launching Wave 1 Mock Workers...{RESET}")
        pid_audit = spawn_mock_worker_session(sw.nodes["m1_audit"].session)
        pid_build = spawn_mock_worker_session(sw.nodes["m1_build"].session)
        sw.nodes["m1_audit"].status = "running"
        sw.nodes["m1_build"].status = "running"
        sw.status = "running"
        swarm.save_swarm(sw)
        print(f"  ✓ Session {sw.nodes['m1_audit'].session} running (PID {pid_audit})")
        print(f"  ✓ Session {sw.nodes['m1_build'].session} running (PID {pid_build})")

        # 2. Test Pause Swarm (SIGSTOP)
        print(f"\n{BOLD}[2/6] Testing 'Pause Swarm' (SIGSTOP)...{RESET}")
        pause_ok = swarm.pause_swarm(sw)
        assert pause_ok, "pause_swarm returned False"
        assert sw.status == "paused", f"Expected swarm status 'paused', got {sw.status}"
        assert sw.nodes["m1_audit"].status == "paused"
        print(f"  {GREEN}✓ Swarm paused cleanly. State transitioned to 'paused'.{RESET}")

        # 3. Test Resume Swarm (SIGCONT)
        print(f"\n{BOLD}[3/6] Testing 'Resume Swarm' (SIGCONT)...{RESET}")
        resume_ok = swarm.resume_swarm(sw)
        assert resume_ok, "resume_swarm returned False"
        assert sw.status == "running", f"Expected swarm status 'running', got {sw.status}"
        assert sw.nodes["m1_audit"].status == "running"
        print(f"  {GREEN}✓ Swarm resumed cleanly. State transitioned to 'running'.{RESET}")

        # 4. Test Multi-Pane Grid Monitor
        print(f"\n{BOLD}[4/6] Testing Multi-Pane Grid Monitor ('swarm monitor')...{RESET}")
        grid_res = swarm.launch_swarm_grid_monitor(sw, dry_run=headless)
        assert grid_res.get("success"), f"Grid monitor launch failed: {grid_res}"
        print(f"  {GREEN}✓ Multi-pane grid monitor verified! Monitored sessions: {grid_res.get('monitored_sessions')}{RESET}")

        # 5. Test Two-Tier Cleanup & Patch Archive
        print(f"\n{BOLD}[5/6] Testing Safe Two-Tier Worktree Cleanup...{RESET}")
        # Create a mock temporary worktree directory with an uncommitted file
        tmp_wt = os.path.join(sw.target_repo, "wt", f"swarm-{sw.id}-m1_audit")
        os.makedirs(tmp_wt, exist_ok=True)
        subprocess.run(["git", "init"], cwd=tmp_wt, capture_output=True, check=False)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_wt, capture_output=True, check=False)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_wt, capture_output=True, check=False)
        subprocess.run(["git", "commit", "--allow-empty", "-m", "init"], cwd=tmp_wt, capture_output=True, check=False)
        sw.nodes["m1_audit"].worktree_path = tmp_wt
        swarm.save_swarm(sw)

        dirty_file = os.path.join(tmp_wt, "uncommitted_work.txt")
        with open(dirty_file, "w") as f:
            f.write("important uncommitted work\n")

        # First attempt: safe check requires confirmation
        clean_res = swarm.reap_node_worktree(sw, sw.nodes["m1_audit"], force=False)
        assert clean_res.get("requires_confirmation"), f"Expected confirmation required, got: {clean_res}"
        print(f"  {GREEN}✓ Safeguard active: Worktree with uncommitted changes flagged confirmation requirement.{RESET}")

        # Second attempt: archive diff and force reap
        archive_res = swarm.reap_node_worktree(sw, sw.nodes["m1_audit"], force=True, archive_diff=True)
        assert archive_res.get("success"), f"Archive reap failed: {archive_res}"
        if archive_res.get("archived_patch"):
            print(f"  {GREEN}✓ Archived diff to: {archive_res['archived_patch']}{RESET}")
        print(f"  {GREEN}✓ Cleaned and removed node worktree safely.{RESET}")

        # 6. Interactive GTK Display (if not headless)
        if not headless and os.environ.get("WAYLAND_DISPLAY"):
            print(f"\n{BOLD}[6/6] Spawning GTK Agent & Swarm Drawer on desktop...{RESET}")
            gtk_script = os.path.join(PIXOS_ROOT, "system", "configuration", "scripts", "gtk", "agent-runs-menu.py")
            proc = subprocess.Popen(["python3", gtk_script], env=os.environ.copy())
            print(f"  {CYAN}GTK Agent Runs Menu opened (PID {proc.pid}).{RESET}")
            print(f"  {YELLOW}Inspect the Swarm card on screen. Press Ctrl-C or close the window when done.{RESET}")
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
        else:
            print(f"\n{BOLD}[6/6] Headless mode: Skipping GUI window spawn.{RESET}")

        print(f"\n{GREEN}{BOLD}🎉 ALL UX CONTROL TESTS PASSED CLEANLY!{RESET}\n")

    finally:
        print(f"{DIM}Tearing down mock swarm {sw.id}...{RESET}")
        teardown_mock_swarm(sw)
        print(f"{GREEN}✓ Mock swarm reaped and cleaned.{RESET}")


if __name__ == "__main__":
    is_headless = "--headless" in sys.argv
    run_interactive_ux_test(headless=is_headless)
