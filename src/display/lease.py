"""
PiX OS Head Lease & Ownership Manager.
Coordinates dynamic virtual heads 1..9+, atomic leases, dead PID auto-reaping,
and socket aliasing (wayland-N <-> wayland-nori-N).
Part of WO-NORI-ZAXIS-001.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import socket

DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "pixos" / "heads"


def _publish_broker_event(event_type: str, payload: Dict[str, Any]) -> None:
    """Best-effort publish of head-lease lifecycle events to niri-event-broker."""
    sock_path = os.environ.get("NIRI_EVENT_BROKER_SOCKET")
    if not sock_path:
        rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        sock_path = os.path.join(rt, "niri-event-broker.sock")
    if not os.path.exists(sock_path):
        return
    try:
        msg = json.dumps({"publish": {event_type: payload}}) + "\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.15)
            s.connect(sock_path)
            s.sendall(msg.encode("utf-8"))
    except Exception:
        pass


def is_pid_alive(pid: int) -> bool:
    """Check if a process with the given PID is currently alive."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but owned by another user
        return True


def resolve_tmux_socket_path(socket_name: Optional[str]) -> Optional[str]:
    """Resolve full path to tmux socket if named."""
    if not socket_name:
        return None
    if socket_name.startswith("/"):
        return socket_name
    real_home = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
    sock_path = os.path.join(real_home, ".config", "tmux", "sockets", socket_name)
    if os.path.exists(sock_path):
        return sock_path
    return None


def get_tmux_pane_pid(session_name: str, socket_name: Optional[str] = None) -> Optional[int]:
    """Query tmux for the worker pane PID running inside a session."""
    if not session_name:
        return None
    cmd = ["tmux"]
    sock_path = resolve_tmux_socket_path(socket_name)
    if sock_path:
        cmd.extend(["-S", sock_path])
    cmd.extend(["list-panes", "-t", f"={session_name}:", "-F", "#{pane_pid}"])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                line = line.strip()
                if line.isdigit():
                    return int(line)
    except Exception:
        pass
    return None


def send_tmux_keys(session_name: str, keys: str, socket_name: Optional[str] = None) -> bool:
    """Send keystrokes or command text to a worker tmux pane."""
    if not session_name:
        return False
    cmd = ["tmux"]
    sock_path = resolve_tmux_socket_path(socket_name)
    if sock_path:
        cmd.extend(["-S", sock_path])
    cmd.extend(["send-keys", "-t", f"={session_name}:", keys, "Enter"])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return res.returncode == 0
    except Exception:
        return False


def capture_milestone_screenshot(head: int, worktree_path: Optional[str] = None) -> Optional[str]:
    """Capture a visual milestone screenshot for the specified virtual head."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    if worktree_path and os.path.isdir(worktree_path):
        shots_dir = Path(worktree_path) / "shots"
    else:
        shots_dir = Path("/tmp/pixos/shots")
    try:
        shots_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        shots_dir = Path("/tmp/pixos/shots")
        shots_dir.mkdir(parents=True, exist_ok=True)

    out_file = shots_dir / f"yield-{ts}.png"
    symlink_file = shots_dir / "yield-latest.png"

    # Try grim capture on virtual display
    env = dict(os.environ)
    env["WAYLAND_DISPLAY"] = f"wayland-nori-{head}"
    captured = False

    try:
        res = subprocess.run(
            ["grim", "-o", f"headless-1", str(out_file)],
            env=env,
            capture_output=True,
            check=False,
            timeout=3,
        )
        if res.returncode == 0 and out_file.exists():
            captured = True
    except Exception:
        pass

    if not captured:
        try:
            res = subprocess.run(
                ["grim", str(out_file)],
                env=env,
                capture_output=True,
                check=False,
                timeout=3,
            )
            if res.returncode == 0 and out_file.exists():
                captured = True
        except Exception:
            pass

    # Fallback to marker file if compositor is inactive or grim not present
    if not captured:
        try:
            out_file.write_text(f"PIXOS_MILESTONE_HEAD_{head}_{ts}\n", encoding="utf-8")
            captured = True
        except Exception:
            return None

    try:
        symlink_file.unlink(missing_ok=True)
        symlink_file.symlink_to(out_file.name)
    except Exception:
        pass

    return str(out_file)


def handle_viewer_disconnect(
    head: int,
    tmux_session: Optional[str] = None,
    wayvnc_pid: Optional[int] = None,
    worktree_path: Optional[str] = None,
    node: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute zero-leak disconnect lifecycle when a viewer detaches from a virtual head.

    Actions:
      1. Terminates wayvnc process (SIGTERM with SIGKILL fallback) to destroy spinning encoders.
      2. Drops head frame clock immediately to 0Hz Standby.
      3. Re-locks Wayland seat: input_locked=True, steer_state="busy", lock_holder="agent".
      4. Captures visual milestone screenshot (shots/yield-latest.png).
      5. Injects '[HUMAN INTERVENTION COMPLETED: Resume autonomous execution.]' + Enter into tmux.
    """
    results: Dict[str, Any] = {
        "ok": True,
        "head": head,
        "clock_state": "0Hz Standby",
        "steer_state": "busy",
        "input_locked": True,
        "terminated_wayvnc": False,
        "screenshot": None,
        "tmux_resumed": False,
    }

    # 1. Terminate wayvnc process to destroy spinning encoder threads
    if wayvnc_pid and is_pid_alive(wayvnc_pid):
        try:
            os.kill(wayvnc_pid, signal.SIGTERM)
            for _ in range(15):
                if not is_pid_alive(wayvnc_pid):
                    break
                time.sleep(0.1)
            if is_pid_alive(wayvnc_pid):
                os.kill(wayvnc_pid, signal.SIGKILL)
            results["terminated_wayvnc"] = True
        except Exception:
            pass

    # 2 & 3. Update lease state to 0Hz Standby and re-lock seat
    hlm = HeadLeaseManager()
    lease = hlm.get_lease(head)
    effective_wt = worktree_path or (lease.get("worktree_path") if lease else None)
    effective_tmux = tmux_session or (lease.get("tmux_session") if lease else None)
    tmux_sock = lease.get("tmux_socket") if lease else None

    hlm.set_steer_state(head, "busy", lock_holder="agent", input_locked=True)
    hlm.update_lease_clock(head, clock_state="0Hz Standby", refresh_rate_hz=0)

    # 4. Capture visual milestone screenshot
    shot = capture_milestone_screenshot(head, worktree_path=effective_wt)
    results["screenshot"] = shot

    # 5. Injects resume notification into autonomous agent tmux console
    if effective_tmux:
        resume_notice = "[HUMAN INTERVENTION COMPLETED: Resume autonomous execution.]"
        sent = send_tmux_keys(effective_tmux, resume_notice, socket_name=tmux_sock)
        results["tmux_resumed"] = sent

    return results


def spawn_wayvnc_disconnect_watcher(
    head: int,
    control_socket: Optional[str] = None,
    wayvnc_pid: Optional[int] = None,
    tmux_session: Optional[str] = None,
    worktree_path: Optional[str] = None,
) -> Optional[subprocess.Popen]:
    """Spawn a background daemon watching wayvnc events for disconnects.

    When all clients disconnect or wayvnc terminates, triggers handle_viewer_disconnect.
    """
    py_code = (
        "import sys, os, time, subprocess, json\n"
        "from display.lease import handle_viewer_disconnect\n"
        "head = int(sys.argv[1])\n"
        "sock = sys.argv[2] if sys.argv[2] != 'none' else None\n"
        "vpid = int(sys.argv[3]) if sys.argv[3] != 'none' else None\n"
        "tmux = sys.argv[4] if sys.argv[4] != 'none' else None\n"
        "wt = sys.argv[5] if sys.argv[5] != 'none' else None\n"
        "\n"
        "saw_client = False\n"
        "while True:\n"
        "    if vpid and not os.path.exists(f'/proc/{vpid}'):\n"
        "        handle_viewer_disconnect(head, tmux, vpid, wt)\n"
        "        break\n"
        "    if sock and os.path.exists(sock):\n"
        "        try:\n"
        "            res = subprocess.run(['wayvncctl', '-S', sock, '-j', 'client-list'], capture_output=True, text=True, timeout=2)\n"
        "            if res.returncode == 0:\n"
        "                clients = json.loads(res.stdout)\n"
        "                if clients:\n"
        "                    saw_client = True\n"
        "                elif saw_client and len(clients) == 0:\n"
        "                    handle_viewer_disconnect(head, tmux, vpid, wt)\n"
        "                    break\n"
        "        except Exception:\n"
        "            pass\n"
        "    time.sleep(1.0)\n"
    )

    cmd = [
        sys.executable,
        "-c",
        py_code,
        str(head),
        str(control_socket or "none"),
        str(wayvnc_pid or "none"),
        str(tmux_session or "none"),
        str(worktree_path or "none"),
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return proc
    except Exception:
        return None


def parse_fleet_target(target: Union[str, int]) -> Tuple[Optional[str], Optional[int]]:
    """Parse unified fleet target string into (node, slot).

    Examples:
      '2'           -> (None, 2)
      ':2'          -> (None, 2)
      'bl:2'        -> ('bl', 2)
      'mynode:3'  -> ('mynode', 3)
      'local:1'     -> ('local', 1)
      'cloud:slot-4'-> ('cloud', 4)
    """
    if isinstance(target, int):
        return None, target
    t_str = str(target).strip()
    if not t_str:
        return None, None

    node = None
    slot_part = t_str

    if ":" in t_str:
        parts = t_str.split(":", 1)
        node = parts[0].strip() or None
        slot_part = parts[1].strip()
    else:
        cleaned = t_str
        for prefix in ("wayland-nori-", "wayland-", "slot-", "head-"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix):]
                break
        if cleaned.isdigit():
            return None, int(cleaned)
        return t_str, None

    # Strip prefixes like slot- or head- or wayland-
    for prefix in ("wayland-nori-", "wayland-", "slot-", "head-"):
        if slot_part.startswith(prefix):
            slot_part = slot_part[len(prefix):]
            break

    try:
        return node, int(slot_part)
    except ValueError:
        return node, None


class HeadLeaseManager:
    """Manages atomic allocation and lifecycle of virtual display heads 1..9+."""

    def __init__(
        self,
        state_dir: Optional[Path] = None,
        runtime_dir: Optional[Path] = None,
    ):
        self.state_dir = state_dir or Path(
            os.environ.get("PIXOS_HEADS_STATE_DIR") or DEFAULT_STATE_DIR
        )
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir = runtime_dir or Path(
            os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        )

    def _lease_file(self, head: int) -> Path:
        return self.state_dir / f"head_{head}.json"

    def get_lease(self, head: int) -> Optional[Dict[str, Any]]:
        """Fetch active lease for head, auto-reaping if lease holder is dead."""
        lf = self._lease_file(head)
        if not lf.exists():
            return None

        try:
            with open(lf, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        if not isinstance(data, dict) or data.get("head") != head:
            return None

        owner_pid = data.get("pid")
        if owner_pid and not data.get("remote_claim") and not is_pid_alive(owner_pid):
            # Dead PID auto-reap (local leases only)
            try:
                lf.unlink(missing_ok=True)
            except OSError:
                pass
            return None

        # Lease-TTL expiry: a claimed slot whose lease has expired is
        # treated as free so it can be reaped/respawned.
        if self._is_lease_expired(data):
            try:
                lf.unlink(missing_ok=True)
            except OSError:
                pass
            return None

        return data

    @staticmethod
    def _is_lease_expired(data: Dict[str, Any], now: Optional[float] = None) -> bool:
        """True when a lease record carries a past expires_at timestamp."""
        exp = data.get("expires_at")
        if exp is None:
            return False
        try:
            exp_f = float(exp)
        except (TypeError, ValueError):
            return False
        ts = now if now is not None else time.time()
        return ts >= exp_f

    def list_heads(self, max_head: int = 9, include_host: bool = True) -> List[Dict[str, Any]]:
        """List status of heads, surfacing Head 0 (Physical Host) and Virtual Slots 1..max_head."""
        heads = []

        if include_host:
            sock_0 = "wayland-head0" if (self.runtime_dir / "wayland-head0").exists() else (
                "wayland-0" if (self.runtime_dir / "wayland-0").exists() else os.environ.get("WAYLAND_DISPLAY", "wayland-0")
            )
            host_active = bool(
                (self.runtime_dir / "wayland-head0").exists()
                or (self.runtime_dir / "wayland-0").exists()
                or (self.runtime_dir / "ipc-head0.sock").exists()
                or list(self.runtime_dir.glob("niri.wayland-*.sock"))
            )
            heads.append({
                "head": 0,
                "socket": sock_0,
                "alias": "wayland-head0",
                "kind": "host_primary",
                "status": "sovereign",
                "claimable": False,
                "socket_active": host_active,
                "description": "Physical Host Desktop Session (Primary DRM/Display Server)",
                "lease": {
                    "owner": "super",
                    "role": "Interactive Host Desktop",
                    "protected": True,
                },
            })

        for h in range(1, max_head + 1):
            lease = self.get_lease(h)
            sock_name = f"wayland-{h}"
            alias_name = f"wayland-nori-{h}"
            sock_exists = (self.runtime_dir / sock_name).exists() or (self.runtime_dir / alias_name).exists()

            heads.append({
                "head": h,
                "socket": sock_name,
                "alias": alias_name,
                "kind": "virtual_slot",
                "status": "claimed" if lease else ("available" if sock_exists else "idle"),
                "claimable": True,
                "socket_active": sock_exists,
                "description": "Virtual Background Slot (Agent Sandbox / 0Hz Standby Clock)",
                "lease": lease,
            })
        return heads

    def _is_remote_node(self, node: Optional[str]) -> bool:
        if not node or node in ("local", "localhost"):
            return False
        local_name = __import__("socket").gethostname().split(".")[0].lower()
        return node.strip().split(".")[0].lower() != local_name

    def _remote_ssh_bin(self) -> str:
        for cand in ("/usr/bin/ssh", "/bin/ssh", "ssh"):
            if "/" in cand and Path(cand).exists():
                return cand
        return "ssh"

    def _remote_lease_exec(self, node: str, script: str, timeout: float = 4.0) -> Optional[Any]:
        import base64
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        remote_cmd = (
            f"PYTHONPATH=$HOME/pixos/cli/src:$PYTHONPATH python3 -c "
            f"\"import base64; exec(base64.b64decode('{b64}').decode())\""
        )
        try:
            res = subprocess.run(
                [self._remote_ssh_bin(), "-o", "ConnectTimeout=2", "-o", "BatchMode=yes", node, remote_cmd],
                capture_output=True, text=True, timeout=timeout,
            )
            if res.returncode == 0 and res.stdout.strip():
                return json.loads(res.stdout.strip())
        except Exception:
            pass
        return None

    def list_fleet_heads(
        self,
        nodes: Optional[List[str]] = None,
        max_head: int = 9,
        include_host: bool = True,
    ) -> List[Dict[str, Any]]:
        """Aggregate head/lease status across local and Tailscale fleet peers."""
        from concurrent.futures import ThreadPoolExecutor
        local_name = __import__("socket").gethostname().split(".")[0]
        results: List[Dict[str, Any]] = []
        for h in self.list_heads(max_head=max_head, include_host=include_host):
            h["node"] = local_name
            h["remote"] = False
            results.append(h)

        if nodes is None:
            try:
                atop_dir = str(Path(__file__).resolve().parents[3] / "runtime" / "atop")
                if atop_dir not in sys.path:
                    sys.path.insert(0, atop_dir)
                import zaxis_manager
                nodes = zaxis_manager.discover_fleet_nodes()
            except Exception:
                nodes = ["mynode", "gpunode", "storagenode"]

        peers = [n for n in nodes if self._is_remote_node(n)]
        if not peers:
            return results

        script = (
            "import json\n"
            "from display.lease import HeadLeaseManager\n"
            f"print(json.dumps(HeadLeaseManager().list_heads(max_head={int(max_head)}, include_host={bool(include_host)})))\n"
        )

        def _fetch(peer: str) -> List[Dict[str, Any]]:
            data = self._remote_lease_exec(peer, script, timeout=4.0)
            if not isinstance(data, list):
                return []
            for item in data:
                item["node"] = peer
                item["remote"] = True
            return data

        with ThreadPoolExecutor(max_workers=min(8, len(peers))) as pool:
            for peer_heads in pool.map(_fetch, peers):
                results.extend(peer_heads)
        return results

    def claim(
        self,
        head: Optional[int] = None,
        harness: Optional[str] = None,
        task: Optional[str] = None,
        pid: Optional[int] = None,
        worktree_slug: Optional[str] = None,
        worktree_path: Optional[Union[str, Path]] = None,
        node: str = "local",
        tmux_session: Optional[str] = None,
        tmux_socket: Optional[str] = None,
        steer_state: str = "busy",
        input_locked: bool = True,
        lock_holder: str = "agent",
        remote_claim: bool = False,
        lease_ttl_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Claim a virtual display head with bi-directional worktree pairing, tmux binding, and busy-state lockout."""
        if head == 0:
            return {
                "ok": False,
                "error": "Head 0 is the physical host desktop session (eDP-1/DRM) and cannot be claimed by agents. Virtual test heads start at 1..9+.",
            }

        if self._is_remote_node(node):
            payload = {
                "head": head,
                "harness": harness,
                "task": task,
                "pid": pid,
                "worktree_slug": worktree_slug,
                "worktree_path": str(worktree_path) if worktree_path else None,
                "node": node,
                "tmux_session": tmux_session,
                "tmux_socket": tmux_socket,
                "steer_state": steer_state,
                "input_locked": input_locked,
                "lock_holder": lock_holder,
                "remote_claim": True,
            }
            res = self._remote_lease_exec(
                node,
                "import json\n"
                "from display.lease import HeadLeaseManager\n"
                f"kw = json.loads({json.dumps(json.dumps(payload))})\n"
                "print(json.dumps(HeadLeaseManager().claim(**kw)))\n",
                timeout=5.0,
            )
            return res if isinstance(res, dict) else {"ok": False, "error": f"Remote claim failed on @{node}"}

        caller_pid = pid or os.getpid()

        # Try 1..9 first, overflowing up to 32 if all lower virtual heads are busy
        candidates = [head] if head is not None else list(range(1, 33))

        for candidate in candidates:
            lease = self.get_lease(candidate)
            if lease is not None:
                if head is not None:
                    # Explicit head requested but already in use
                    return {
                        "ok": False,
                        "error": f"Head {candidate} is already claimed by PID {lease.get('pid')}",
                        "active_lease": lease,
                    }
                continue  # Try next candidate

            # Found free candidate, acquire lease atomically:
            # re-check get_lease (expired/dead leases were reaped above)
            # and create the file exclusively so two agents racing the
            # same head cannot both succeed.
            if self.get_lease(candidate) is not None:
                if head is not None:
                    cur = self.get_lease(candidate)
                    return {
                        "ok": False,
                        "error": f"Head {candidate} is already claimed by PID {(cur or {}).get('pid')}",
                        "active_lease": cur,
                    }
                continue
            now_iso = datetime.now(timezone.utc).isoformat()
            now_ts = time.time()
            ttl = lease_ttl_s
            if ttl is None:
                env_ttl = os.environ.get("PIXOS_HEAD_LEASE_TTL_S")
                try:
                    ttl = float(env_ttl) if env_ttl else None
                except ValueError:
                    ttl = None
            record = {
                "head": candidate,
                "socket": f"wayland-{candidate}",
                "alias": f"wayland-nori-{candidate}",
                "pid": caller_pid,
                "harness": harness or os.environ.get("PIX_HARNESS") or "manual",
                "task": task or os.environ.get("PIX_TASK") or "",
                "worktree_slug": worktree_slug or "",
                "worktree_path": str(worktree_path) if worktree_path else "",
                "node": node,
                "tmux_session": tmux_session or os.environ.get("TMUX_SESSION") or "",
                "tmux_socket": tmux_socket or os.environ.get("TMUX_SOCKET") or "",
                "steer_state": steer_state,
                "input_locked": input_locked,
                "lock_holder": lock_holder,
                "remote_claim": bool(remote_claim),
                "claimed_at": now_iso,
                "expires_at": (now_ts + float(ttl)) if ttl else None,
            }

            tmp_file = self.state_dir / f".tmp_{candidate}_{caller_pid}_{time.time_ns()}"
            target_file = self._lease_file(candidate)

            try:
                with open(tmp_file, "w", encoding="utf-8") as f:
                    json.dump(record, f, indent=2)
                # Exclusive create: a racing claimant wins first; the
                # loser sees FileExistsError and moves on / reports contention.
                fd = os.open(target_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(record, f, indent=2)
                tmp_file.unlink(missing_ok=True)
            except FileExistsError:
                if tmp_file.exists():
                    tmp_file.unlink(missing_ok=True)
                cur = self.get_lease(candidate)
                if head is not None:
                    return {
                        "ok": False,
                        "error": f"Head {candidate} is already claimed by PID {(cur or {}).get('pid')}",
                        "active_lease": cur,
                    }
                continue
            except Exception as e:
                if tmp_file.exists():
                    tmp_file.unlink(missing_ok=True)
                if head is not None:
                    return {"ok": False, "error": f"Failed to write lease for head {candidate}: {e}"}
                continue

            # Write .pixos-head marker inside worktree if directory exists
            if worktree_path:
                try:
                    wt_p = Path(worktree_path)
                    if wt_p.is_dir():
                        marker_file = wt_p / ".pixos-head"
                        marker_data = {
                            "head": candidate,
                            "socket": f"wayland-{candidate}",
                            "alias": f"wayland-nori-{candidate}",
                            "node": node,
                            "worktree_slug": worktree_slug or wt_p.name,
                            "tmux_session": record["tmux_session"],
                            "tmux_socket": record["tmux_socket"],
                            "steer_state": steer_state,
                            "input_locked": input_locked,
                            "claimed_at": now_iso,
                        }
                        marker_file.write_text(json.dumps(marker_data, indent=2), encoding="utf-8")
                except Exception:
                    pass

            # Ensure socket alias symlinks exist if target runtime socket is present
            self._ensure_socket_aliases(candidate)

            # Spawn claimed slot compositor best-effort so agent's claimed slot stays ready
            if (
                not remote_claim
                and self.state_dir == DEFAULT_STATE_DIR
                and "unittest" not in sys.modules
                and os.environ.get("PIXOS_NO_AUTO_SPAWN") != "1"
                and not (self.runtime_dir / f"wayland-nori-{candidate}").exists()
            ):
                try:
                    subprocess.Popen(
                        ["systemctl", "--user", "start", "--no-block", f"nori@{candidate}.service"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass

            # Publish fleet head event
            try:
                from pixie.mesh_client import publish_fleet_event
                publish_fleet_event(
                    domain="head",
                    node=node,
                    entity_id=str(candidate),
                    payload={
                        "state": "claimed",
                        "head": candidate,
                        "socket": f"wayland-{candidate}",
                        "alias": f"wayland-nori-{candidate}",
                        "harness": harness or "manual",
                        "task": task or "",
                        "worktree_slug": worktree_slug or "",
                        "steer_state": steer_state,
                        "input_locked": input_locked,
                    },
                    priority="critical",
                )
            except Exception:
                pass

            _publish_broker_event("HeadClaimed", {
                "head": candidate,
                "node": node,
                "owner": "agent",
                "harness": harness or "manual",
                "task": task or "",
                "worktree_slug": worktree_slug or "",
                "steer_state": steer_state,
                "input_locked": input_locked,
                "pid": caller_pid,
            })

            return {
                "ok": True,
                "head": candidate,
                "socket": f"wayland-{candidate}",
                "alias": f"wayland-nori-{candidate}",
                "steer_state": steer_state,
                "input_locked": input_locked,
                "lock_holder": lock_holder,
                "record": record,
            }

        return {"ok": False, "error": "No available virtual heads in range 1..32"}

    def renew(self, head: int, pid: Optional[int] = None, lease_ttl_s: Optional[float] = None) -> Dict[str, Any]:
        """Renew a lease's expiry. Only the owning PID may renew (unless pid is None)."""
        lease = self.get_lease(head)
        if not lease:
            return {"ok": False, "error": f"No active lease found on Head {head}"}
        if pid is not None and lease.get("pid") != pid:
            return {"ok": False, "error": f"Head {head} is claimed by PID {lease.get('pid')}"}
        ttl = lease_ttl_s
        if ttl is None:
            env_ttl = os.environ.get("PIXOS_HEAD_LEASE_TTL_S")
            try:
                ttl = float(env_ttl) if env_ttl else None
            except ValueError:
                ttl = None
        if ttl:
            lease["expires_at"] = time.time() + float(ttl)
        else:
            lease["expires_at"] = None
        target_file = self._lease_file(head)
        tmp_file = self.state_dir / f".tmp_{head}_{os.getpid()}_{time.time_ns()}"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(lease, f, indent=2)
            tmp_file.replace(target_file)
        except Exception as e:
            if tmp_file.exists():
                tmp_file.unlink(missing_ok=True)
            return {"ok": False, "error": f"Failed to renew lease: {e}"}
        return {"ok": True, "head": head, "expires_at": lease["expires_at"]}

    def release(self, head: int, pid: Optional[int] = None, force: bool = False, node: str = "local") -> bool:
        """Release head lease and unbind worktree marker. Verifies PID ownership unless force is True."""
        if self._is_remote_node(node):
            res = self._remote_lease_exec(
                node,
                "import json\n"
                "from display.lease import HeadLeaseManager\n"
                f"ok = HeadLeaseManager().release({int(head)}, pid={repr(pid)}, force={bool(force)})\n"
                "print(json.dumps({'ok': ok}))\n",
                timeout=4.0,
            )
            return bool(isinstance(res, dict) and res.get("ok"))

        lf = self._lease_file(head)
        if not lf.exists():
            return True

        lease = self.get_lease(head)
        if not force and pid is not None:
            if lease and lease.get("pid") != pid:
                return False

        # Clean up .pixos-head marker in worktree if present
        if lease and lease.get("worktree_path"):
            try:
                marker = Path(lease["worktree_path"]) / ".pixos-head"
                if marker.exists():
                    marker.unlink(missing_ok=True)
            except Exception:
                pass

        try:
            lf.unlink(missing_ok=True)
            try:
                from pixie.mesh_client import publish_fleet_event
                publish_fleet_event(
                    domain="head",
                    node=lease.get("node", "local") if lease else "local",
                    entity_id=str(head),
                    payload={"state": "released", "head": head},
                    priority="critical",
                )
            except Exception:
                pass
            _publish_broker_event("HeadReleased", {
                "head": head,
                "node": lease.get("node", "local") if lease else "local",
                "worktree_slug": lease.get("worktree_slug", "") if lease else "",
            })
            return True
        except OSError:
            return False

    def is_input_locked(self, head: int) -> bool:
        """True if the head has an active agent lease in busy/locked state."""
        if head == 0:
            return False  # Head 0 Sovereign session is never locked
        lease = self.get_lease(head)
        if not lease:
            return False
        return bool(lease.get("input_locked", False))

    def get_steer_state(self, head: int) -> Dict[str, Any]:
        """Fetch current steer and lockout state for virtual head."""
        if head == 0:
            return {
                "head": 0,
                "steer_state": "sovereign",
                "input_locked": False,
                "lock_holder": "human",
                "tmux_session": "",
                "tmux_socket": "",
            }
        lease = self.get_lease(head)
        if not lease:
            return {
                "head": head,
                "steer_state": "idle",
                "input_locked": False,
                "lock_holder": "none",
                "tmux_session": "",
                "tmux_socket": "",
            }
        return {
            "head": head,
            "steer_state": lease.get("steer_state", "idle"),
            "input_locked": bool(lease.get("input_locked", False)),
            "lock_holder": lease.get("lock_holder", "none"),
            "tmux_session": lease.get("tmux_session", ""),
            "tmux_socket": lease.get("tmux_socket", ""),
            "worktree_slug": lease.get("worktree_slug", ""),
            "worktree_path": lease.get("worktree_path", ""),
        }

    def set_steer_state(
        self,
        head: int,
        state: str,
        lock_holder: Optional[str] = None,
        input_locked: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update the steer state and input lockout for a leased head.

        States:
          - 'busy': Agent is running autonomous task. Inputs locked.
          - 'steer': Operator has engaged takeover. Inputs unlocked for human.
          - 'stalled': Agent is paused/stalled on error. Standby.
          - 'idle': Unclaimed or waiting.
        """
        if head == 0:
            return {"ok": False, "error": "Head 0 is sovereign and does not use virtual steer states"}

        lease = self.get_lease(head)
        if not lease:
            return {"ok": False, "error": f"No active lease found on Head {head}"}

        # Resolve defaults based on target state
        if state == "busy":
            resolved_locked = True if input_locked is None else input_locked
            resolved_holder = lock_holder or "agent"
        elif state == "steer":
            resolved_locked = False if input_locked is None else input_locked
            resolved_holder = lock_holder or "human"
        elif state == "stalled":
            resolved_locked = True if input_locked is None else input_locked
            resolved_holder = lock_holder or "none"
        else:
            resolved_locked = False if input_locked is None else input_locked
            resolved_holder = lock_holder or "none"

        lease["steer_state"] = state
        lease["input_locked"] = resolved_locked
        lease["lock_holder"] = resolved_holder

        target_file = self._lease_file(head)
        tmp_file = self.state_dir / f".tmp_{head}_{os.getpid()}_{time.time_ns()}"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(lease, f, indent=2)
            tmp_file.replace(target_file)
        except Exception as e:
            if tmp_file.exists():
                tmp_file.unlink(missing_ok=True)
            return {"ok": False, "error": f"Failed to update steer state: {e}"}

        # Sync .pixos-head marker
        wt_path = lease.get("worktree_path")
        if wt_path and os.path.isdir(wt_path):
            try:
                marker = Path(wt_path) / ".pixos-head"
                if marker.exists():
                    m_data = json.loads(marker.read_text(encoding="utf-8"))
                    m_data["steer_state"] = state
                    m_data["input_locked"] = resolved_locked
                    marker.write_text(json.dumps(m_data, indent=2), encoding="utf-8")
            except Exception:
                pass

        # Publish fleet steer event
        try:
            from pixie.mesh_client import publish_fleet_event
            publish_fleet_event(
                domain="head",
                node=lease.get("node", "local"),
                entity_id=str(head),
                payload={
                    "state": "steer",
                    "head": head,
                    "steer_state": state,
                    "input_locked": resolved_locked,
                    "lock_holder": resolved_holder,
                },
                priority="critical",
            )
        except Exception:
            pass

        _publish_broker_event("HeadSteerChanged", {
            "head": head,
            "node": lease.get("node", "local"),
            "steer_state": state,
            "input_locked": resolved_locked,
            "lock_holder": resolved_holder,
        })

        return {
            "ok": True,
            "head": head,
            "steer_state": state,
            "input_locked": resolved_locked,
            "lock_holder": resolved_holder,
            "record": lease,
        }

    def update_lease_clock(
        self,
        head: int,
        clock_state: str = "0Hz Standby",
        refresh_rate_hz: int = 0,
    ) -> bool:
        """Update clock state and refresh rate on an active lease."""
        lf = self._lease_file(head)
        if not lf.exists():
            return False
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
            data["clock_state"] = clock_state
            data["refresh_rate_hz"] = refresh_rate_hz
            data["updated_at"] = datetime.now(timezone.utc).isoformat()
            lf.write_text(json.dumps(data, indent=2), encoding="utf-8")
            return True
        except Exception:
            return False

    def pause_head(self, head: int) -> Dict[str, Any]:
        """Engage human takeover on a virtual head: pause worker PID (SIGSTOP) and unlock inputs."""
        if head == 0:
            return {"ok": False, "error": "Head 0 is sovereign and cannot be paused"}
        lease = self.get_lease(head)
        if not lease:
            return {"ok": False, "error": f"No active lease found on Head {head}"}

        # 1. Update state to steer
        res = self.set_steer_state(head, "steer", lock_holder="human", input_locked=False)
        if not res.get("ok"):
            return res

        # 2. Find worker PID and suspend
        sess = lease.get("tmux_session")
        sock = lease.get("tmux_socket")
        pane_pid = get_tmux_pane_pid(sess, sock) if sess else None
        target_pid = pane_pid or lease.get("pid")
        pid_paused = None

        if target_pid and target_pid != os.getpid() and is_pid_alive(target_pid):
            try:
                os.kill(target_pid, signal.SIGSTOP)
                pid_paused = target_pid
            except Exception:
                pass

        return {
            "ok": True,
            "head": head,
            "steer_state": "steer",
            "input_locked": False,
            "lock_holder": "human",
            "paused_pid": pid_paused,
            "tmux_session": sess,
            "record": lease,
        }

    def yield_head(self, head: int, note: Optional[str] = None) -> Dict[str, Any]:
        """Yield human control back to the autonomous agent: capture milestone, re-lock seat, unfreeze (SIGCONT), and inject notice."""
        if head == 0:
            return {"ok": False, "error": "Head 0 is sovereign and does not yield"}
        lease = self.get_lease(head)
        if not lease:
            return {"ok": False, "error": f"No active lease found on Head {head}"}

        # 1. Capture visual milestone
        wt_path = lease.get("worktree_path")
        shot_path = capture_milestone_screenshot(head, wt_path)

        # 2. Update state to busy
        res = self.set_steer_state(head, "busy", lock_holder="agent", input_locked=True)
        if not res.get("ok"):
            return res

        # 3. Find worker PID and resume
        sess = lease.get("tmux_session")
        sock = lease.get("tmux_socket")
        pane_pid = get_tmux_pane_pid(sess, sock) if sess else None
        target_pid = pane_pid or lease.get("pid")
        pid_resumed = None

        if target_pid and target_pid != os.getpid() and is_pid_alive(target_pid):
            try:
                os.kill(target_pid, signal.SIGCONT)
                pid_resumed = target_pid
            except Exception:
                pass

        # 4. Context injection into harness console
        if sess:
            shot_rel = Path(shot_path).name if shot_path else "yield-latest.png"
            note_str = f" Note: {note}" if note else ""
            notice = f"[HUMAN INTERVENTION COMPLETED: Milestone at {shot_rel}. Seat re-locked.{note_str} Resume autonomous execution.]"
            send_tmux_keys(sess, notice, sock)

        return {
            "ok": True,
            "head": head,
            "steer_state": "busy",
            "input_locked": True,
            "lock_holder": "agent",
            "resumed_pid": pid_resumed,
            "screenshot": shot_path,
            "tmux_session": sess,
            "record": lease,
        }

    def toggle_steer(self, head: int, note: Optional[str] = None) -> Dict[str, Any]:
        """Toggle between human steer mode and autonomous busy mode."""
        st = self.get_steer_state(head)
        current = st.get("steer_state")
        if current == "steer":
            return self.yield_head(head, note=note)
        else:
            return self.pause_head(head)

    def find_head_by_worktree(self, slug_or_path: Union[str, Path]) -> Optional[Dict[str, Any]]:
        """Resolve assigned virtual head lease for a worktree slug or path."""
        target_str = str(slug_or_path).rstrip("/")
        # Check marker file in directory first
        wt_path = Path(slug_or_path)
        if wt_path.is_dir():
            marker = wt_path / ".pixos-head"
            if marker.exists():
                try:
                    data = json.loads(marker.read_text(encoding="utf-8"))
                    head = data.get("head")
                    if head is not None:
                        active = self.get_lease(head)
                        if active:
                            return active
                except Exception:
                    pass

        # Scan active leases
        for candidate in range(1, 33):
            lease = self.get_lease(candidate)
            if lease:
                l_slug = lease.get("worktree_slug", "")
                l_path = lease.get("worktree_path", "").rstrip("/")
                if target_str in (l_slug, l_path) or target_str.endswith(f"/wt/{l_slug}"):
                    return lease
        return None

    def _ensure_socket_aliases(self, head: int) -> None:
        """Create bidirectional symlink alias between wayland-N and wayland-nori-N."""
        sock = self.runtime_dir / f"wayland-{head}"
        alias = self.runtime_dir / f"wayland-nori-{head}"

        try:
            if sock.exists() and not alias.exists():
                alias.symlink_to(sock.name)
            elif alias.exists() and not sock.exists():
                sock.symlink_to(alias.name)
        except OSError:
            pass

    def reap_idle_slots(self, max_head: int = 32, include_remote_claims: bool = False) -> Dict[str, Any]:
        """Sweep expired/dead leases; NEVER reap a live claimed slot (claim lock).

        Returns {"reaped": [heads], "protected": [heads]} so callers can
        prove live claims survive a reap pass.
        """
        reaped: List[int] = []
        protected: List[int] = []
        for head in range(1, max_head + 1):
            lf = self._lease_file(head)
            if not lf.exists():
                continue
            try:
                with open(lf, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if not isinstance(data, dict) or data.get("head") != head:
                continue
            if not include_remote_claims and data.get("remote_claim"):
                protected.append(head)
                continue
            owner_pid = data.get("pid")
            expired = self._is_lease_expired(data)
            dead = bool(owner_pid) and not data.get("remote_claim") and not is_pid_alive(owner_pid)
            if not expired and not dead:
                # Live claim: claim-lock protection — never reap.
                protected.append(head)
                continue
            if dead or expired:
                lease = self.get_lease(head)  # auto-reaps via dead/expiry path
                if lease is None:
                    reaped.append(head)
                else:
                    protected.append(head)
        return {"ok": True, "reaped": reaped, "protected": protected}

    def touch_lease(self, head: int, pid: Optional[int] = None) -> Dict[str, Any]:
        """Respawn support: refresh an existing live lease (alias for renew).

        Fails closed when no active lease exists so callers cannot
        resurrect a released slot by accident.
        """
        return self.renew(head, pid=pid)

    def oversight_pill(self, head: int) -> Optional[Dict[str, str]]:
        """Single source of truth for the Z-axis oversight pill per head.

        Mirrors the tone logic used by the viewer attach path:
          steer + unlocked  -> "steer"  (human steering)
          locked busy       -> "locked" (agent busy, view-only)
        Returns None when no pill should be shown (idle/unclaimed).
        """
        st = self.get_steer_state(head)
        state = st.get("steer_state")
        if state == "steer" and not st.get("input_locked", True):
            return {
                "text": f"\U0001f7e2 Slot {head} HUMAN STEERING (Super+Ctrl+Shift+Esc to return)",
                "tone": "steer",
            }
        if self.is_input_locked(head):
            return {
                "text": f"\U0001f512 Slot {head} AGENT BUSY \u00b7 VIEW-ONLY (Super+Ctrl+Shift+Esc to unlock)",
                "tone": "locked",
            }
        return None

    def capture_shot(self, head: int, output_path: Optional[Path] = None) -> Dict[str, Any]:
        """Capture instant screenshot of virtual head without headful viewing."""
        out = output_path or Path(f"/tmp/pixos_head_{head}_{int(time.time())}.png")
        sock_name = f"wayland-{head}"

        # 1. Try grim via wayland socket
        grim_bin = shutil.which("grim")
        if grim_bin:
            env = dict(os.environ)
            env["WAYLAND_DISPLAY"] = sock_name
            res = subprocess.run([grim_bin, str(out)], env=env, capture_output=True, timeout=3.0)
            if res.returncode == 0 and out.exists():
                return {"ok": True, "path": str(out), "tool": "grim", "head": head}

        # 2. Try niri IPC action screenshot
        niri_bin = shutil.which("niri")
        if niri_bin:
            # Check for Niri IPC socket
            ipc_cands = list(self.runtime_dir.glob(f"niri.*{sock_name}*.sock")) + \
                        list(self.runtime_dir.glob(f"niri.*wayland-nori-{head}*.sock"))
            if ipc_cands:
                env = dict(os.environ)
                env["NIRI_SOCKET"] = str(ipc_cands[-1])
                res = subprocess.run(
                    [niri_bin, "msg", "action", "screenshot", str(out)],
                    env=env,
                    capture_output=True,
                    timeout=3.0,
                )
                if res.returncode == 0 and out.exists():
                    return {"ok": True, "path": str(out), "tool": "niri-ipc", "head": head}

        return {
            "ok": False,
            "error": f"No active display or screencopy provider found for head {head} ({sock_name})",
        }
