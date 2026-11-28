"""
mesh_transport.py — Pluggable Multi-Overlay Network Transport for PiX OS.

Supports:
- NetBird overlay networks (wt0, netbird CLI / daemon status)
- Tailscale mesh networks (tailscale0, tailscale CLI status)
- Standard OpenSSH & host alias configs (~/.ssh/config, ~/.ssh/tailscale_hosts)
- Loopback local optimization when targeting the current host
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

DEFAULT_TIMEOUT = 12.0
KNOWN_FLEET_PRESETS: List[str] = []


def get_local_hostname() -> str:
    """Return local host identifier normalized."""
    return socket.gethostname().strip().lower()


def is_local_node(node: Optional[str]) -> bool:
    """Check if target node corresponds to the local machine."""
    if not node:
        return True
    n = str(node).strip().lower()
    local_names = {
        "localhost",
        "127.0.0.1",
        "::1",
        "local",
        "self",
        get_local_hostname(),
    }
    # Handle domain suffixes (e.g. tp.ts.net)
    if n in local_names:
        return True
    if n.split(".")[0] == get_local_hostname().split(".")[0]:
        return True
    return False


def detect_active_overlay_providers() -> List[str]:
    """Detect available mesh and overlay providers."""
    providers = []
    # 1. NetBird check
    if shutil.which("netbird") or os.path.exists("/var/run/netbird.sock"):
        providers.append("netbird")
    # 2. Tailscale check
    if shutil.which("tailscale") or os.path.exists("/var/run/tailscale/tailscaled.sock"):
        providers.append("tailscale")
    # 3. SSH fallback
    if shutil.which("ssh"):
        providers.append("ssh")
    # 4. Local loopback always available
    providers.append("local")
    return providers


def list_netbird_peers() -> List[Dict[str, Any]]:
    """Parse NetBird peers if available."""
    peers = []
    if not shutil.which("netbird"):
        return peers

    try:
        # Check netbird status json or table
        res = subprocess.run(["netbird", "status", "--detail"], capture_output=True, text=True, timeout=2.5)
        if res.returncode == 0 and res.stdout:
            # Parse output lines
            for line in res.stdout.splitlines():
                line = line.strip()
                if "connected" in line.lower() or "peer" in line.lower():
                    parts = line.split()
                    if len(parts) >= 2:
                        p_name = parts[0].strip().lower()
                        peers.append({
                            "name": p_name,
                            "provider": "netbird",
                            "ip": parts[1] if len(parts) > 1 else "",
                            "online": True,
                            "self": is_local_node(p_name),
                        })
    except Exception:
        pass
    return peers


def list_tailscale_peers() -> List[Dict[str, Any]]:
    """Parse Tailscale peers via JSON status."""
    peers = []
    if not shutil.which("tailscale"):
        return peers

    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=2.5)
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            self_node = data.get("Self", {})
            self_name = (self_node.get("HostName") or get_local_hostname()).lower()
            self_ips = self_node.get("TailscaleIPs", ["127.0.0.1"])

            peers.append({
                "name": self_name,
                "provider": "tailscale",
                "ip": self_ips[0] if self_ips else "127.0.0.1",
                "online": True,
                "self": True,
                "os": self_node.get("OS", "linux"),
            })

            peer_dict = data.get("Peer") or {}
            for _, pinfo in peer_dict.items():
                p_name = (pinfo.get("HostName") or "").strip().lower()
                if not p_name:
                    continue
                ips = pinfo.get("TailscaleIPs") or []
                peers.append({
                    "name": p_name,
                    "provider": "tailscale",
                    "ip": ips[0] if ips else "",
                    "online": bool(pinfo.get("Online", False)),
                    "self": False,
                    "os": pinfo.get("OS", "linux"),
                })
    except Exception:
        pass
    return peers


def list_ssh_config_hosts() -> List[str]:
    """Extract host configurations from user and system ssh configs."""
    hosts = set()
    ssh_files = [
        Path.home() / ".ssh/config",
        Path.home() / ".ssh/tailscale_hosts",
        Path("/etc/ssh/ssh_config"),
    ]
    for sf in ssh_files:
        if sf.exists():
            try:
                for line in sf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if line.startswith("Host ") and not "*" in line and not "?" in line:
                        for h in line[5:].split():
                            hosts.add(h.strip().lower())
            except Exception:
                pass
    return sorted(list(hosts))


def list_fleet_nodes() -> List[Dict[str, Any]]:
    """Return unified list of all discovered and configured fleet nodes."""
    all_nodes: Dict[str, Dict[str, Any]] = {}

    # 1. Local node
    local_name = get_local_hostname()
    all_nodes[local_name] = {
        "name": local_name,
        "provider": "local",
        "ip": "127.0.0.1",
        "online": True,
        "self": True,
        "os": "linux",
    }

    # 2. NetBird nodes
    for np in list_netbird_peers():
        n = np["name"]
        all_nodes[n] = np

    # 3. Tailscale nodes
    for tp in list_tailscale_peers():
        n = tp["name"]
        all_nodes[n] = tp

    # 4. SSH config known hosts & presets
    for host in list_ssh_config_hosts() + KNOWN_FLEET_PRESETS:
        if host not in all_nodes:
            all_nodes[host] = {
                "name": host,
                "provider": "ssh",
                "ip": "",
                "online": is_local_node(host),
                "self": is_local_node(host),
                "os": "unknown",
            }

    return sorted(list(all_nodes.values()), key=lambda x: (not x.get("self", False), x["name"]))


def get_node_ip(node: str) -> Optional[str]:
    """Retrieve the IP address for a given node."""
    if is_local_node(node):
        return "127.0.0.1"
    for n in list_fleet_nodes():
        if n["name"] == node.lower() and n.get("ip"):
            return n["ip"]
    return None


def exec_node_command(
    node: Optional[str],
    cmd: Union[str, List[str]],
    timeout: float = DEFAULT_TIMEOUT,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    """
    Execute command on target node (local or remote).
    Returns (returncode, stdout, stderr).
    """
    if is_local_node(node):
        try:
            if isinstance(cmd, list):
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=env or os.environ.copy(),
                )
            else:
                res = subprocess.run(
                    cmd,
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=env or os.environ.copy(),
                    executable="/bin/bash",
                )
            return res.returncode, res.stdout, res.stderr
        except subprocess.TimeoutExpired:
            return 124, "", f"Local command timed out after {timeout}s"
        except Exception as e:
            return 1, "", str(e)

    # Remote Execution via SSH
    target = str(node).strip()
    cmd_str = " ".join(cmd) if isinstance(cmd, list) else cmd

    ssh_args = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={min(5, int(timeout))}",
        "-o", "StrictHostKeyChecking=no",
    ]

    # Check for tailscale hosts config
    ts_hosts = Path.home() / ".ssh/tailscale_hosts"
    if ts_hosts.exists():
        ssh_args.extend(["-F", str(ts_hosts)])

    ssh_cmd = ssh_args + [target, cmd_str]
    try:
        res = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"SSH execution on '{target}' timed out after {timeout}s"
    except Exception as e:
        return 1, "", f"Failed to execute on '{target}': {e}"


def ping_node(node: str, timeout: float = 3.0) -> Tuple[bool, float]:
    """Test ping connectivity to a node. Returns (is_reachable, rtt_ms)."""
    if is_local_node(node):
        return True, 0.05

    ip = get_node_ip(node) or node
    start = time.time()
    try:
        res = subprocess.run(
            ["ping", "-c", "1", "-W", str(int(timeout)), ip],
            capture_output=True,
            text=True,
            timeout=timeout + 0.5,
        )
        elapsed_ms = (time.time() - start) * 1000.0
        if res.returncode == 0:
            match = re.search(r"time=([\d\.]+)\s*ms", res.stdout)
            if match:
                return True, float(match.group(1))
            return True, elapsed_ms
    except Exception:
        pass

    # Fallback to quick SSH port probe
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s_start = time.time()
            s.connect((ip, 22))
            return True, (time.time() - s_start) * 1000.0
    except Exception:
        return False, -1.0
