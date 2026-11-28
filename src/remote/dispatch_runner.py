#!/usr/bin/env python3
"""
dispatch_runner.py — Native Remote Execution Runner for PiX OS Work Orders.
Part of WO-SWARM-DISPATCH-001.

Handles remote-side execution lifecycle:
1. Dynamic 0Hz virtual display head leasing (wayland-N)
2. Isolated git worktree provisioning (wt/wo-<id>)
3. Hat-scoped zero-leakage MCP config generation
4. 5-second telemetry heartbeat loop
5. Verification test gate execution
6. Freeze-on-stall / crash preservation for atop slot steer
7. Outbox packaging and worktree promotion
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure cli/src is importable
CLI_SRC = Path(__file__).resolve().parents[1]
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

try:
    from common.paths import find_pixos_root, PIXOS_ROOT
except ImportError:
    PIXOS_ROOT = Path(__file__).resolve().parents[3]

from display.lease import HeadLeaseManager, capture_milestone_screenshot
from mcp.mcp_manager import MCPManager
from agent.agent import work_start, work_done


class DispatchRunner:
    """Manages isolated remote execution of an autonomous work order."""

    def __init__(
        self,
        wo_id: str,
        harness: str = "muse",
        hat: str = "developer",
        cmd: Optional[List[str]] = None,
        test_cmd: Optional[List[str]] = None,
        slug: Optional[str] = None,
        repo_dir: Optional[Path] = None,
        state_dir: Optional[Path] = None,
    ):
        self.wo_id = wo_id.strip().upper()
        self.harness = harness
        self.hat = hat
        self.cmd = cmd or ["echo", f"Executing work order {self.wo_id}"]
        self.test_cmd = test_cmd
        self.slug = slug or f"wo-{self.wo_id.lower()}"
        self.repo_dir = repo_dir or PIXOS_ROOT

        # State paths
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        default_state_dir = Path(f"/run/user/{uid}/pixos-bus/work_orders/{self.wo_id}")
        self.state_dir = state_dir or default_state_dir
        self.outbox_dir = self.state_dir / "outbox"
        self.state_file = self.state_dir / "state.json"
        self.log_file = self.state_dir / f"{self.wo_id}.log"

        self.head: Optional[int] = None
        self.wt_path: Optional[Path] = None
        self.status = "INITIALIZING"
        self.start_time = time.time()
        self.heartbeat_count = 0
        self._stop_heartbeat = threading.Event()
        self._heartbeat_thread: Optional[threading.Thread] = None

    def _start_heartbeat(self) -> None:
        """Start background 5s heartbeat loop writing state JSON and publishing mesh telemetry."""
        def _loop():
            while not self._stop_heartbeat.wait(5.0):
                self.heartbeat_count += 1
                self._write_state()
                try:
                    from pixie.mesh_client import publish_fleet_event
                    publish_fleet_event(
                        domain="wo",
                        node="",
                        entity_id=self.wo_id,
                        payload={
                            "state": self.status.lower(),
                            "wo_id": self.wo_id,
                            "head": self.head,
                            "heartbeats": self.heartbeat_count,
                            "updated_at": time.time(),
                        },
                        priority="normal",
                    )
                except Exception:
                    pass

        self._heartbeat_thread = threading.Thread(target=_loop, daemon=True)
        self._heartbeat_thread.start()

    def _stop_heartbeat_loop(self) -> None:
        """Signal heartbeat thread to terminate and wait."""
        self._stop_heartbeat.set()
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            self._heartbeat_thread.join(timeout=1.0)

    def _write_state(self, extra: Optional[Dict[str, Any]] = None) -> None:
        """Write atomic state JSON."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "id": self.wo_id,
            "status": self.status,
            "pid": os.getpid(),
            "harness": self.harness,
            "hat": self.hat,
            "head": self.head,
            "worktree": str(self.wt_path) if self.wt_path else None,
            "slug": self.slug,
            "started_at": self.start_time,
            "updated_at": time.time(),
            "heartbeats": self.heartbeat_count,
        }
        if extra:
            payload.update(extra)

        tmp = self.state_dir / f".state_{os.getpid()}.tmp"
        try:
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.state_file)
        except Exception:
            pass

    def run(self) -> int:
        """Execute the full remote dispatch lifecycle."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.status = "RUNNING"
        self._write_state()
        self._start_heartbeat()

        hlm = HeadLeaseManager()
        try:
            # 1. Provision Worktree
            expected_wt = self.repo_dir / "wt" / self.slug
            if expected_wt.is_dir():
                self.wt_path = expected_wt
            else:
                try:
                    res_wt = work_start(
                        slug=self.slug,
                        task_id=self.wo_id,
                        hat=self.hat,
                        repo=str(self.repo_dir),
                    )
                    if res_wt.get("path"):
                        self.wt_path = Path(res_wt["path"])
                    else:
                        self.wt_path = expected_wt
                        self.wt_path.mkdir(parents=True, exist_ok=True)
                except Exception:
                    self.wt_path = expected_wt
                    self.wt_path.mkdir(parents=True, exist_ok=True)

            self._write_state()

            # 2. Remote-Side Virtual Head Leasing (0Hz Standby)
            claim_res = hlm.claim(
                head=None,
                harness=self.harness,
                task=f"wo/{self.wo_id}",
                worktree_slug=self.slug,
                worktree_path=str(self.wt_path),
                steer_state="busy",
                input_locked=True,
            )
            if claim_res.get("ok"):
                self.head = claim_res.get("head")

            self._write_state()

            # Publish running state to fleet event mesh
            try:
                from pixie.mesh_client import publish_fleet_event
                publish_fleet_event(
                    domain="wo",
                    node="",
                    entity_id=self.wo_id,
                    payload={
                        "state": "running",
                        "wo_id": self.wo_id,
                        "head": self.head,
                        "slug": self.slug,
                        "harness": self.harness,
                        "hat": self.hat,
                    },
                    priority="critical",
                )
            except Exception:
                pass

            # 3. Hat-Scoped Ephemeral MCP Config
            mcp_mgr = MCPManager()
            ephem_mcp = self.state_dir / "mcp.json"
            mcp_mgr.generate_ephemeral_config(hat=self.hat, output_path=ephem_mcp)

            # 4. Prepare Environment
            env = dict(os.environ)
            env["PIXOS_MCP_CONFIG"] = str(ephem_mcp)
            env["AGENT_WORKTREE"] = str(self.wt_path)
            env["AGENT_WORKTREE_SLUG"] = self.slug
            env["WORK_ORDER_ID"] = self.wo_id
            if self.head is not None:
                env["WAYLAND_DISPLAY"] = f"wayland-{self.head}"
                env["ATOP_SLOT"] = str(self.head)

            # 5. Execute Command
            with open(self.log_file, "a", encoding="utf-8") as log_f:
                log_f.write(f"=== WORK ORDER {self.wo_id} STARTED ===\n")
                log_f.write(f"Worktree: {self.wt_path}\n")
                log_f.write(f"Head: {self.head}\n")
                log_f.write(f"Hat: {self.hat}\n")
                log_f.write(f"Command: {' '.join(self.cmd)}\n\n")
                log_f.flush()

                proc = subprocess.run(
                    self.cmd,
                    cwd=str(self.wt_path),
                    env=env,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
                work_exit = proc.returncode

            # 6. Verification Test Gate
            test_passed = True
            test_exit = 0
            if work_exit == 0 and self.test_cmd:
                with open(self.log_file, "a", encoding="utf-8") as log_f:
                    log_f.write(f"\n=== VERIFICATION GATE: {' '.join(self.test_cmd)} ===\n")
                    log_f.flush()
                    t_proc = subprocess.run(
                        self.test_cmd,
                        cwd=str(self.wt_path),
                        env=env,
                        stdout=log_f,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
                    test_exit = t_proc.returncode
                    test_passed = (test_exit == 0)

            # 7. Lifecycle Decision: Promotion vs Freeze-on-Stall
            if work_exit == 0 and test_passed:
                self.status = "COMPLETED"
                # Package Outbox
                if self.log_file.exists():
                    shutil.copy2(self.log_file, self.outbox_dir / f"{self.wo_id}.log")

                # Visual Milestone Screenshot
                if self.head is not None:
                    shot_path = self.outbox_dir / "milestone.png"
                    hlm.capture_shot(self.head, output_path=shot_path)

                # Promote Worktree
                try:
                    work_done(
                        slug_or_path=str(self.wt_path),
                        prune=True,
                        message=f"feat(wo): complete {self.wo_id}",
                    )
                except Exception:
                    pass

                # Release Head
                if self.head is not None:
                    hlm.release(self.head)

                self._write_state({"exit_code": 0, "test_exit": test_exit})

                try:
                    from pixie.mesh_client import publish_fleet_event
                    publish_fleet_event(
                        domain="wo",
                        node="",
                        entity_id=self.wo_id,
                        payload={"state": "completed", "wo_id": self.wo_id, "exit_code": 0, "test_exit": test_exit},
                        priority="critical",
                    )
                except Exception:
                    pass

                return 0

            else:
                # Failure / Stall: Freeze for Operator Inspection
                self.status = "STALLED"
                if self.log_file.exists():
                    shutil.copy2(self.log_file, self.outbox_dir / f"{self.wo_id}.log")

                # Freeze Virtual Head at 0Hz Standby
                if self.head is not None:
                    hlm.set_steer_state(self.head, "stalled", lock_holder="agent", input_locked=True)

                fail_meta = {
                    "exit_code": work_exit,
                    "test_exit": test_exit,
                    "reason": "command_failed" if work_exit != 0 else "tests_failed",
                    "stalled_head": self.head,
                    "worktree": str(self.wt_path),
                }
                (self.outbox_dir / "failure.json").write_text(json.dumps(fail_meta, indent=2), encoding="utf-8")
                self._write_state(fail_meta)

                try:
                    from pixie.mesh_client import publish_fleet_event
                    publish_fleet_event(
                        domain="wo",
                        node="",
                        entity_id=self.wo_id,
                        payload={
                            "state": "stalled",
                            "wo_id": self.wo_id,
                            "head": self.head,
                            "exit_code": work_exit,
                            "reason": fail_meta["reason"],
                        },
                        priority="critical",
                    )
                except Exception:
                    pass

                return work_exit if work_exit != 0 else test_exit

        finally:
            self._stop_heartbeat_loop()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dispatch_runner",
        description="PiX OS Native Remote Work Order Dispatch Runner",
    )
    parser.add_argument("wo_id", help="Work Order ID (e.g. WO-ROOT-001)")
    parser.add_argument("--harness", default="muse", help="Agent harness (muse, agy, claude, pi)")
    parser.add_argument("--hat", default="developer", help="Hat persona (developer, auditor, operator)")
    parser.add_argument("--slug", default=None, help="Worktree slug")
    parser.add_argument("--test-cmd", default=None, help="Verification test command")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="Target workload command to execute")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    raw_cmd = args.cmd
    if raw_cmd and raw_cmd[0] == "--":
        raw_cmd = raw_cmd[1:]

    test_cmd_list = None
    if args.test_cmd:
        import shlex
        test_cmd_list = shlex.split(args.test_cmd)

    runner = DispatchRunner(
        wo_id=args.wo_id,
        harness=args.harness,
        hat=args.hat,
        cmd=raw_cmd if raw_cmd else None,
        test_cmd=test_cmd_list,
        slug=args.slug,
    )
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
