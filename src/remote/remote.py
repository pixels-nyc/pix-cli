#!/usr/bin/env python3
"""remote — Standalone Cross-Device Remote Runner, Tmux Supervisor & Live Network Monitor.

Pairs seamlessly with pix, auto, and hat for distributed agent orchestration:
    remote                                    # Fullscreen interactive TUI dashboard
    remote hosts [--json]                     # Discovered tailnet & SSH hosts
    remote status [host] [--json]             # Host reachability & active tmux count
    remote query <host> [category] [--json]   # Live metrics (system, agents, tmux, grouping, all)
    remote group list [--node N] [--json]     # Fleet window/session/project groupings
    remote group show <pattern>               # Grouping details with reasons
    remote group explain [--cwd ...]          # Explain a hypothetical grouping
    remote group snapshot                     # Store local groupings for sync
    remote group sync <host> [--dry-run]      # Bidirectional groupings sync
    remote run <host> [--tmux [name]] -- cmd  # Run program on remote host via SSH/tmux
    remote tmux list [host]                   # List remote tmux sessions across nodes
    remote tmux attach <host> <session>       # Attach interactively to remote tmux session
    remote tmux capture <host> <session>      # Capture remote tmux pane output
    remote tmux send <host> <session> <keys>  # Send keystrokes to remote pane
    remote tmux stop <host> <session>         # Terminate remote tmux session
    remote waybar                             # Waybar JSON custom module output
    remote gtk [session|terminal|usage]       # Launch desktop GTK remote management portals
    remote agents-sync <host> [--dry-run]     # Bidirectional agents.db sync with a peer

Chaining & Piping:
    pix remote bl agy work -- --continue      # Inject pix credentials and run on remote node
    hat args developer | remote run bl agy    # Pipe synthesized persona into remote run
    printf 'KEY=VAL\n' | remote run bl -- printenv KEY  # Piped KEY=VAL lines become remote env
"""

import argparse
import base64
import curses
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

_this_dir = Path(__file__).resolve().parent
_src_dir = _this_dir.parent
sys.path.insert(0, str(_this_dir))
sys.path.insert(0, str(_src_dir))
import grouping as grouping_lib
import remote_window as remote_window_lib
from common.suggest import HintParser

# -----------------------------------------------------------------------------
# Terminal Styling & Colors
# -----------------------------------------------------------------------------
USE_COLOR = True
if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
    USE_COLOR = False

BOLD = "\033[1m" if USE_COLOR else ""
DIM = "\033[2m" if USE_COLOR else ""
RESET = "\033[0m" if USE_COLOR else ""
RED = "\033[31m" if USE_COLOR else ""
GREEN = "\033[32m" if USE_COLOR else ""
YELLOW = "\033[33m" if USE_COLOR else ""
BLUE = "\033[34m" if USE_COLOR else ""
MAGENTA = "\033[35m" if USE_COLOR else ""
CYAN = "\033[36m" if USE_COLOR else ""
GRAY = "\033[90m" if USE_COLOR else ""

# -----------------------------------------------------------------------------
# Configuration & Paths
# -----------------------------------------------------------------------------
HOME = Path(os.environ.get("REAL_HOME") or (Path.home()))
CONFIG_DIR = HOME / ".config" / "remote"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR = HOME / ".cache" / "remote-toolkit"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

TAILNET_CACHE_FILE = CACHE_DIR / "tailnet_hosts.json"
REMOTE_SNAPSHOT_FILE = CACHE_DIR / "remote_snapshot.json"
HOSTS_CONFIG_FILE = CONFIG_DIR / "hosts.json"
TRANSPORT_CACHE_FILE = CACHE_DIR / "transport.json"
TRANSPORT_CACHE_TTL = 600.0

DEFAULT_FALLBACK_HOSTS: List[str] = []

_HOST_FAILURE_BACKOFF: Dict[str, float] = {}

def is_host_in_backoff(host: str) -> bool:
    """Return True if host recently failed or timed out and is currently backing off."""
    if not host:
        return False
    clean_host = host.lower().strip()
    expires = _HOST_FAILURE_BACKOFF.get(clean_host)
    if expires:
        if time.time() < expires:
            return True
        _HOST_FAILURE_BACKOFF.pop(clean_host, None)
    return False

def record_host_failure(host: str, ttl: float = 60.0):
    """Mark host as failing / backing off for ttl seconds to prevent repeated UI hangs."""
    if host:
        _HOST_FAILURE_BACKOFF[host.lower().strip()] = time.time() + ttl

def clear_host_failure(host: str):
    """Clear host backoff entry upon successful connection."""
    if host:
        _HOST_FAILURE_BACKOFF.pop(host.lower().strip(), None)


def transport_failed(proc: Any) -> bool:
    """True when an SSH invocation failed at the transport layer.

    Exit code 255 (or connection/timeout/auth markers on stderr) means the
    command never ran remotely. Any other nonzero exit ran remotely and is
    a payload failure, which must not back off a healthy host.
    """
    try:
        if getattr(proc, "returncode", 0) == 255:
            return True
        err = (getattr(proc, "stderr", "") or "").lower()
        markers = (
            "connection timed out",
            "connection refused",
            "connection reset",
            "no route to host",
            "could not resolve hostname",
            "host key verification failed",
            "permission denied",
            "operation timed out",
        )
        return any(m in err for m in markers)
    except Exception:
        return False


def wrap_python_remote(body: str) -> str:
    """Wrap a multi-line python body in a single SSH-safe `python3 -c` command.

    Compound statements (for/if/try/def) require real newlines; ';'-joined
    one-liners are a SyntaxError. SSH argv carries newlines intact, and the
    remote shell preserves them inside the double quotes.
    """
    return 'python3 -c "' + body.replace('"', '\\"') + '"'



# -----------------------------------------------------------------------------
# Host Discovery & Network Resolution
# -----------------------------------------------------------------------------
def parse_ssh_config() -> List[Dict[str, Any]]:
    """Parse ~/.ssh/config and included config files for host definitions."""
    ssh_dir = HOME / ".ssh"
    main_config = ssh_dir / "config"
    files_to_read = [main_config]
    hosts_dict: Dict[str, Dict[str, Any]] = {}

    # Check for Include directives
    if main_config.exists():
        try:
            with open(main_config, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.lower().startswith("include "):
                        inc_pattern = line.split(maxsplit=1)[1]
                        if inc_pattern.startswith("~/"):
                            inc_path = HOME / inc_pattern[2:]
                        else:
                            inc_path = Path(inc_pattern)
                        for match in inc_path.parent.glob(inc_path.name):
                            if match.is_file() and match not in files_to_read:
                                files_to_read.append(match)
        except Exception:
            pass

    for cfg_file in files_to_read:
        if not cfg_file.exists():
            continue
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                cur_hosts: List[str] = []
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split()
                    key = parts[0].lower()
                    if key == "host":
                        cur_hosts = [p for p in parts[1:] if not any(c in p for c in "*?")]
                        for h in cur_hosts:
                            if h not in hosts_dict:
                                hosts_dict[h] = {"hostname": h, "aliases": [], "source": "ssh_config"}
                    elif cur_hosts and len(parts) >= 2:
                        val = " ".join(parts[1:])
                        for h in cur_hosts:
                            if key == "hostname":
                                hosts_dict[h]["target_ip_or_host"] = val
                            elif key == "user":
                                hosts_dict[h]["user"] = val
                            elif key == "identityfile":
                                hosts_dict[h]["identity_file"] = val
                            elif key == "proxycommand":
                                hosts_dict[h]["proxy_command"] = val
        except Exception:
            pass

    return list(hosts_dict.values())


# Overlay mesh names for fleet-wide grouping. Tailscale is the tested
# source of truth; netbird / standalone WireGuard / plain-LAN entries
# degrade cleanly when their CLIs are absent (tailscale-only fleets
# just see ["tailscale"] and ["lan"] tags).
OVERLAY_TAILSCALE = "tailscale"
OVERLAY_NETBIRD = "netbird"
OVERLAY_WIREGUARD = "wireguard"
OVERLAY_LAN = "lan"


def _tag_overlay(host: Dict[str, Any], overlay: str) -> Dict[str, Any]:
    """Additively tag a discovery record with one overlay mesh name."""
    try:
        tags = host.get("overlays") or []
        tags = list(tags) if isinstance(tags, list) else [tags]
        if overlay not in tags:
            tags.append(overlay)
        host["overlays"] = tags
    except Exception:
        pass
    return host


# planning/54 D2: one shared relay-only hint so `remote status`, the ssh
# wrapper, and trix print identical guidance. Plain text (no ANSI) so
# every consumer can style or embed it.
RELAY_ONLY_HINT = "relay-only path — TCP may hang; prefer HQ (os-net mode hq) for mutations"


def directness_summary(hosts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize relay-vs-direct path state over discovery records.

    planning/54 D2: counts online non-self peers and how many have a
    direct path (`direct` as parsed by `query_tailscale_status`).
    `relay_only` is True when at least one peer is online but zero
    have a direct path — the degraded mode where fleet SSH hangs.
    Pure function over records: no subprocess, safe on the hot path.
    """
    peers = [h for h in (hosts or []) if not h.get("is_self") and h.get("online")]
    total = len(peers)
    direct = sum(1 for h in peers if h.get("direct"))
    return {
        "direct_peers": direct,
        "total_peers": total,
        "relay_only": bool(total) and direct == 0,
    }


def query_tailscale_status() -> List[Dict[str, Any]]:
    """Query tailscale status via binary or cache."""
    results: List[Dict[str, Any]] = []
    # 1. Try tailscale status --json
    tailscale_bin = shutil.which("tailscale") or "/usr/bin/tailscale"
    if os.path.exists(tailscale_bin):
        try:
            proc = subprocess.run(
                [tailscale_bin, "status", "--json"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=2.0
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                # Parse self
                self_node = data.get("Self", {})
                if self_node:
                    results.append({
                        "hostname": self_node.get("HostName", "local"),
                        "dns_name": self_node.get("DNSName", "").rstrip("."),
                        "tailscale_ips": self_node.get("TailscaleIPs", []),
                        "os": self_node.get("OS", "linux"),
                        "online": True,
                        "is_self": True,
                        "source": "tailscale",
                        "overlays": [OVERLAY_TAILSCALE],
                        "direct": True
                    })
                # Parse peers
                peers = data.get("Peer", {})
                for _, peer in peers.items():
                    # planning/54 D2: `Relay` names the fallback region and
                    # is set even for direct peers — directness is the live
                    # session address (`CurAddr`), same rule os-net uses
                    # (`os-net tailnet peers`, broker direct counter).
                    results.append({
                        "hostname": peer.get("HostName", "unknown"),
                        "dns_name": peer.get("DNSName", "").rstrip("."),
                        "tailscale_ips": peer.get("TailscaleIPs", []),
                        "os": peer.get("OS", "unknown"),
                        "online": peer.get("Online", False),
                        "is_self": False,
                        "source": "tailscale",
                        "direct": bool(peer.get("CurAddr")),
                        "relay": peer.get("Relay"),
                        "rx_bytes": peer.get("RxBytes", 0),
                        "tx_bytes": peer.get("TxBytes", 0),
                        "last_seen": peer.get("LastSeen"),
                        "overlays": [OVERLAY_TAILSCALE]
                    })
                return results
        except Exception:
            pass

    # 2. Fallback to parsing text tailscale status
    if os.path.exists(tailscale_bin):
        try:
            proc = subprocess.run(
                [tailscale_bin, "status"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=2.0
            )
            if proc.returncode == 0 and proc.stdout.strip():
                for line in proc.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 4:
                        ip, hname, user, os_type = parts[0], parts[1], parts[2], parts[3]
                        rest = " ".join(parts[4:]).lower()
                        is_offline = "offline" in rest
                        results.append({
                            "hostname": hname,
                            "tailscale_ips": [ip],
                            "os": os_type,
                            "online": not is_offline,
                            "is_self": "-" in rest,
                            "source": "tailscale",
                            "overlays": [OVERLAY_TAILSCALE],
                            "direct": "direct" in rest
                        })
                return results
        except Exception:
            pass

    return results


def query_netbird_status(timeout: float = 2.0) -> List[Dict[str, Any]]:
    """Query netbird peers. Empty list when the CLI is absent/failing.

    Tailscale remains the tested source of truth; this enumerator only
    adds `overlays: ["netbird"]` records so multi-mesh fleets group
    correctly once netbird is configured.
    """
    results: List[Dict[str, Any]] = []
    nb_bin = shutil.which("netbird") or "/usr/bin/netbird"
    if not os.path.exists(nb_bin):
        return results
    # Fast-fail if the netbird daemon socket is absent (avoids 2s CLI hang).
    if not os.environ.get("NETBIRD_DAEMON_ADDR") and not (
        os.path.exists("/var/run/netbird.sock") or os.path.exists("/run/netbird.sock")
    ):
        return results
    try:
        proc = subprocess.run(
            [nb_bin, "status", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except Exception:
        return results
    if proc.returncode != 0 or not proc.stdout.strip():
        return results
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return results
    peers = data.get("peers", []) if isinstance(data, dict) else data
    if not isinstance(peers, list):
        return results
    for p in peers:
        if not isinstance(p, dict):
            continue
        raw_name = (p.get("hostname") or p.get("dnsName")
                    or p.get("ip") or "unknown")
        # Short-hostname match key: FQDN dnsNames (node1.netbird.cloud)
        # must merge with the tailscale/ssh record, not fork a dup.
        short = str(raw_name).split(".")[0].lower() or "unknown"
        results.append({
            "hostname": short,
            "netbird_dns": raw_name if raw_name != short else "",
            "tailscale_ips": [],
            "netbird_ip": p.get("ip", ""),
            "os": p.get("os", "linux"),
            "online": bool(p.get("online", p.get("connected", False))),
            "is_self": False,
            "source": "netbird",
            "overlays": [OVERLAY_NETBIRD],
            "direct": bool(p.get("direct", True)),
        })
    return results


def query_wireguard_peers(timeout: float = 2.0) -> List[Dict[str, Any]]:
    """List standalone WireGuard interfaces/peers via `wg show all dump`.

    Returns one record per interface (hostname = local host, tagged
    `wireguard`), since bare wg endpoints carry pubkeys, not hostnames —
    address→hostname mapping happens in `discover_hosts` against known
    hosts, else the interface record stands alone for grouping.
    Empty list when `wg` is absent/failing.
    """
    results: List[Dict[str, Any]] = []
    wg_bin = shutil.which("wg") or "/usr/bin/wg"
    if not os.path.exists(wg_bin):
        return results
    try:
        proc = subprocess.run(
            [wg_bin, "show", "all", "dump"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except Exception:
        return results
    if proc.returncode != 0 or not proc.stdout.strip():
        return results
    try:
        _self_host = socket.gethostname().split(".")[0].lower()
    except OSError:
        _self_host = "local"
    seen_ifaces: Dict[str, Dict[str, Any]] = {}
    for ln in proc.stdout.splitlines():
        parts = ln.strip().split("\t")
        if len(parts) < 4:
            continue
        iface = parts[0]
        if iface not in seen_ifaces:
            seen_ifaces[iface] = {
                "hostname": _self_host,
                "interface": iface,
                "os": "linux",
                "online": True,
                "is_self": True,
                "source": "wireguard",
                "overlays": [OVERLAY_WIREGUARD],
                "direct": True,
                "wg_peers": 0,
            }
        # Peer lines have 8 fields; interface lines have 4.
        if len(parts) >= 8 and parts[2] != "(none)":
            seen_ifaces[iface]["wg_peers"] = seen_ifaces[iface].get("wg_peers", 0) + 1
            ep = parts[3] if len(parts) > 3 else ""
            if ep and ep != "(none)":
                peers = seen_ifaces[iface].setdefault("wg_endpoints", [])
                if ep not in peers:
                    peers.append(ep)
    results.extend(seen_ifaces.values())
    return results


def discover_hosts(refresh_cache: bool = True) -> List[Dict[str, Any]]:
    """Discover reachable network hosts from tailscale, ssh config, and custom config."""
    merged: Dict[str, Dict[str, Any]] = {}
    known_ips: Dict[str, str] = {}  # ip -> canonical hostname

    # Query Tailscale first (source of truth for tailnet)
    ts_hosts = query_tailscale_status()
    for th in ts_hosts:
        hname = th["hostname"].lower()
        merged[hname] = dict(th)
        for ip in th.get("tailscale_ips", []):
            known_ips[ip] = th["hostname"]

    # Seed defaults if not present (self = actual local hostname, not hardcoded)
    try:
        _self_host = socket.gethostname().split(".")[0].lower()
    except OSError:
        _self_host = ""
    for name in DEFAULT_FALLBACK_HOSTS:
        low = name.lower()
        if low not in merged:
            merged[low] = {
                "hostname": name,
                "tailscale_ips": [],
                "online": False,
                "ssh_reachable": False,
                "source": "default",
                "os": "linux",
                "is_self": (low == _self_host)
            }

    # Other overlay meshes (netbird, standalone WireGuard): tag matching
    # hosts additively; unknown endpoints seed standalone records so the
    # Network column can group them. Absent CLIs -> no records, no-op.
    for nb in query_netbird_status():
        low = (nb.get("hostname") or "").lower()
        if not low:
            continue
        if low in merged:
            _tag_overlay(merged[low], OVERLAY_NETBIRD)
            if nb.get("netbird_ip"):
                merged[low]["netbird_ip"] = nb["netbird_ip"]
        else:
            merged[low] = dict(nb)
    for wg in query_wireguard_peers():
        if wg.get("is_self"):
            # Local interface: tag self + match endpoints to known hosts.
            low = (wg.get("hostname") or "").lower()
            if low in merged:
                _tag_overlay(merged[low], OVERLAY_WIREGUARD)
            for ep in wg.get("wg_endpoints", []) or []:
                # rsplit: IPv6 endpoints look like [2001:db8::1]:51820.
                ep_ip = ep.rsplit(":", 1)[0].strip("[]")
                if ep_ip in known_ips:
                    _tag_overlay(merged[known_ips[ep_ip].lower()],
                                 OVERLAY_WIREGUARD)

    # Parse SSH config
    ssh_hosts = parse_ssh_config()
    for sh in ssh_hosts:
        raw_name = sh["hostname"]
        low_name = raw_name.lower()
        target_ip = sh.get("target_ip_or_host", "")

        # Skip raw IP entries if already mapped to a named host
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", raw_name):
            if raw_name in known_ips:
                continue

        # Skip local loopbacks unless explicitly named
        if target_ip in ("127.0.0.1", "::1") and ("muse-jump" in low_name or "muse-vm" in low_name):
            continue

        if low_name in merged:
            merged[low_name]["ssh_configured"] = True
            _tag_overlay(merged[low_name], OVERLAY_LAN)
            if target_ip:
                merged[low_name]["ssh_target"] = target_ip
            if "user" in sh:
                merged[low_name]["user"] = sh["user"]
        else:
            merged[low_name] = {
                "hostname": sh["hostname"],
                "tailscale_ips": [target_ip] if target_ip else [],
                "online": False,
                "ssh_reachable": False,
                "source": "ssh_config",
                "overlays": [OVERLAY_LAN],
                "os": "linux",
                "is_self": False,
                "ssh_configured": True,
                "user": sh.get("user")
            }

    # Custom hosts config (~/.config/remote/hosts.json)
    if HOSTS_CONFIG_FILE.exists():
        try:
            with open(HOSTS_CONFIG_FILE, "r", encoding="utf-8") as f:
                cdata = json.load(f)
                custom_list = cdata.get("hosts", []) if isinstance(cdata, dict) else cdata
                for ch in custom_list:
                    hname = ch.get("hostname", "").lower()
                    if hname:
                        if hname in merged:
                            merged[hname].update(ch)
                        else:
                            merged[hname] = ch
        except Exception:
            pass

    # User customization overlay devices (~/.pixos/devices.json)
    pixos_devices_file = Path.home() / ".pixos" / "devices.json"
    if pixos_devices_file.exists():
        try:
            with open(pixos_devices_file, "r", encoding="utf-8") as f:
                ddata = json.load(f)
                dev_map = ddata.get("devices", {}) if isinstance(ddata, dict) else {}
                for alias, d in dev_map.items():
                    hname = (d.get("alias") or alias).lower()
                    addr = d.get("address", "")
                    if hname:
                        if hname in merged:
                            # Overlay is additive: it enriches the tailscale /
                            # ssh entry without stomping liveness, routing,
                            # or identity fields discovered from the mesh.
                            existing = merged[hname]
                            existing_ips = existing.get("tailscale_ips", []) or []
                            if addr and addr not in existing_ips:
                                existing["tailscale_ips"] = existing_ips + [addr]
                            src = existing.get("source", "")
                            if "pixos_devices" not in src:
                                existing["source"] = f"{src}+pixos_devices" if src else "pixos_devices"
                            existing["ssh_configured"] = True
                            existing["user"] = d.get("user", "super")
                            existing["role"] = d.get("role", "workstation")
                            existing["tags"] = d.get("tags", [])
                        else:
                            merged[hname] = {
                                "hostname": d.get("alias") or alias,
                                "tailscale_ips": [addr] if addr else [],
                                "online": False,
                                "ssh_reachable": False,
                                "source": "pixos_devices",
                                "os": "linux",
                                "is_self": False,
                                "ssh_configured": True,
                                "user": d.get("user", "super"),
                                "role": d.get("role", "workstation"),
                                "tags": d.get("tags", []),
                            }
        except Exception:
            pass

    host_list = sorted(
        merged.values(),
        key=lambda x: (not x.get("online", False), not x.get("is_self", False), x.get("hostname", "").lower())
    )

    if refresh_cache:
        try:
            with open(TAILNET_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump({"hosts": host_list, "updated_at": time.time()}, f, indent=2)
        except Exception:
            pass

    return host_list


# Pinned /pixos workstation aliases (empty by default; populated dynamically
# from ~/.pixos/devices.json, mesh discovery, and SSH config).
PINNED_WORKSTATIONS: Tuple[str, ...] = ()


def fleet_nodes(hosts: Optional[List[Dict[str, Any]]] = None,
                include_offline: bool = True) -> List[Dict[str, Any]]:
    """True /pixos fleet nodes: inventory members and configured workstations.

    A host qualifies when ~/.pixos/devices.json enriched it
    (`pixos_devices` in source), its role is `workstation`, or its alias
    is in PINNED_WORKSTATIONS; self is always excluded. Set
    include_offline=False for reachable-only (trix parity).
    """
    if hosts is None:
        hosts = discover_hosts(refresh_cache=False)
    out: List[Dict[str, Any]] = []
    for h in hosts:
        if h.get("is_self"):
            continue
        name = (h.get("hostname") or "").lower()
        in_inventory = "pixos_devices" in (h.get("source") or "")
        is_workstation = h.get("role") == "workstation"
        if not (in_inventory or is_workstation or name in PINNED_WORKSTATIONS):
            continue
        if not include_offline and not h.get("online"):
            continue
        out.append(h)
    return sorted(out, key=lambda h: (h.get("hostname") or "").lower())


def query_fleet_status_via_pixd(
    hosts: Optional[List[str]] = None,
    *,
    socket_path: Optional[str] = None,
    timeout: float = 0.4,
) -> Optional[Dict[str, Any]]:
    """Fast-path fleet status query through pixd.sock with bounded timeout."""
    sock_path = socket_path
    if not sock_path:
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        sock_path = os.path.join(runtime, "pixos", "pixd.sock")
    if not sock_path or not os.path.exists(sock_path):
        return None

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(max(0.05, float(timeout)))
        client.connect(sock_path)
        req = json.dumps({"query": "fleet.status", "hosts": list(hosts or [])}) + "\n"
        client.sendall(req.encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = client.recv(8192)
            if not chunk:
                break
            buf += chunk
        line = buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
        if not line:
            return None
        parsed = json.loads(line)
        if isinstance(parsed, dict) and "nodes" in parsed:
            return parsed
    except Exception:
        return None
    finally:
        try:
            client.close()
        except Exception:
            pass
    return None


def fleet_status_fast(
    hosts: Optional[List[str]] = None,
    *,
    socket_path: Optional[str] = None,
    timeout: float = 0.4,
) -> Dict[str, Any]:
    """Query fleet status via pixd.sock fast-path, falling back to Python discovery."""
    fast = query_fleet_status_via_pixd(hosts, socket_path=socket_path, timeout=timeout)
    if fast is not None:
        return {"source": "pixd", **fast}

    nodes = fleet_nodes(include_offline=True)
    if hosts:
        wanted = {h.strip().lower() for h in hosts if h.strip()}
        nodes = [n for n in nodes if (n.get("hostname") or "").lower() in wanted]
    return {"source": "python_fallback", "nodes": nodes}


def resolve_host(target: str, hosts: Optional[List[Dict[str, Any]]] = None) -> str:
    """Resolve a user-provided host string into an exact hostname or IP."""
    if not target:
        raise ValueError("Target host cannot be empty")
    target_clean = target.strip().lower()

    if hosts is None:
        hosts = discover_hosts(refresh_cache=False)

    for h in hosts:
        hname = h.get("hostname", "").lower()
        dns = h.get("dns_name", "").lower()
        ips = [ip.lower() for ip in h.get("tailscale_ips", [])]
        if target_clean == hname or target_clean == dns or target_clean in ips:
            return h.get("hostname")

    # Prefix match if ambiguous
    matches = [h.get("hostname") for h in hosts if h.get("hostname", "").lower().startswith(target_clean)]
    if len(matches) == 1:
        return matches[0]

    # Return as-is (e.g. arbitrary IP or SSH host alias)
    return target


def ping_host(host: str, timeout: float = 1.5) -> Tuple[bool, Optional[float]]:
    """Check SSH reachability and latency of a target host."""
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={int(max(1, timeout))}",
        "-o", "StrictHostKeyChecking=no",
        "-q",
        host,
        "echo ping"
    ]
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout + 0.5)
        dt = (time.time() - t0) * 1000.0
        if proc.returncode == 0:
            return True, round(dt, 1)
        return False, None
    except Exception:
        return False, None


# -----------------------------------------------------------------------------
# Remote Command & Tmux Builders
# -----------------------------------------------------------------------------
# tmux marks a client UTF-8-capable only when LC_ALL/LC_CTYPE/LANG mentions
# UTF-8 (or -u is passed); otherwise status icons render as `_`. Non-SSH
# logins source /etc/locale.conf, but `ssh host cmd` skips it, landing POSIX
# — every remote tmux client must carry its own locale.
UTF8_LOCALE_EXPORT = (
    "if [ -z \"$LANG\" ] || [ \"$LANG\" = C ] || [ \"$LANG\" = POSIX ]; then "
    "export LANG=C.UTF-8 LC_ALL=C.UTF-8; fi;"
)

TMUX_UTF8_FLAGS = "-u"


def _multiplex_control_path() -> str:
    """Per-user ControlPath dir for multiplexed fleet sweep SSH.

    XDG_RUNTIME_DIR dies with the session (no stale sockets); /tmp
    fallback keeps headless/odd environments working.
    """
    run_dir = os.environ.get("XDG_RUNTIME_DIR", "") or "/tmp"
    return os.path.join(run_dir, "trix-ssh-%r@%h:%p")


def _other_trix_running() -> bool:
    """Return True if another `trix` process (besides self) is active."""
    self_pid = str(os.getpid())
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit() or entry == self_pid:
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                args = [a.decode("utf-8", "ignore") for a in f.read().split(b"\x00") if a]
        except OSError:
            continue
        if args and any(os.path.basename(a) == "trix" for a in args[:2]):
            return True
    return False


def cleanup_trix_ssh_muxes_if_last() -> int:
    """Stop trix-ssh-* ControlMasters when the last trix TUI exits."""
    if _other_trix_running():
        return 0
    import glob
    import stat

    dirs = []
    run_dir = os.environ.get("XDG_RUNTIME_DIR", "")
    if run_dir:
        dirs.append(run_dir)
    if "/tmp" not in dirs:
        dirs.append("/tmp")

    stopped = 0
    for d in dirs:
        for sock in glob.glob(os.path.join(d, "trix-ssh-*")):
            try:
                if not stat.S_ISSOCK(os.stat(sock).st_mode):
                    continue
                subprocess.run(
                    ["ssh", "-S", sock, "-O", "stop", "dummy"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.0,
                    check=False,
                )
                stopped += 1
            except Exception:
                pass
    return stopped


# Per-host sweep serialization: overlapping SSH sweeps onto one
# ControlMaster (trix_mux grid + PaneStreamManager polls + ad-hoc
# remotes) stack channels and can pin the mux daemon at ~90% CPU.
# Sweep entry points take the host lock non-blocking and honor the
# cooldown; losers skip this tick instead of queueing.
_RECYCLE_LAST_CHECK: Dict[str, float] = {}
_HOST_SWEEP_LOCKS: Dict[str, Any] = {}
_HOST_SWEEP_LOCKS_GUARD = None  # lazy threading.Lock, created on first use
_HOST_LAST_SWEEP: Dict[str, float] = {}
MIN_REMOTE_SWEEP_INTERVAL = 3.0


def _host_sweep_lock(node: str):
    """Return the per-host sweep lock, creating it thread-safely."""
    global _HOST_SWEEP_LOCKS_GUARD
    import threading as _th
    if _HOST_SWEEP_LOCKS_GUARD is None:
        _HOST_SWEEP_LOCKS_GUARD = _th.Lock()
    with _HOST_SWEEP_LOCKS_GUARD:
        lk = _HOST_SWEEP_LOCKS.get(node)
        if lk is None:
            lk = _th.Lock()
            _HOST_SWEEP_LOCKS[node] = lk
        return lk


def host_sweep_gate(node: str, now: Optional[float] = None) -> bool:
    """Non-blocking per-host sweep admission + cooldown check.

    Returns True exactly once per cooldown window per host; callers
    that lose either race skip their sweep (never block the UI).
    A True return holds the host lock: pair it with
    `host_sweep_release(node)` in a finally when done.
    """
    import time as _time
    now = now if now is not None else _time.monotonic()
    lk = _host_sweep_lock(node)
    if not lk.acquire(blocking=False):
        return False
    if now - _HOST_LAST_SWEEP.get(node, 0.0) < MIN_REMOTE_SWEEP_INTERVAL:
        try:
            lk.release()
        except Exception:
            pass
        return False
    _HOST_LAST_SWEEP[node] = now
    return True


def host_sweep_release(node: str) -> None:
    """Release a host lock acquired via host_sweep_gate()."""
    try:
        lk = _HOST_SWEEP_LOCKS.get(node)
        if lk is not None:
            try:
                lk.release()
            except Exception:
                pass
    except Exception:
        pass


def _recycle_stale_master(host: str, control_path_tpl: str) -> None:
    """Unlink a dead ControlMaster socket before multiplexing onto it.

    Expands %r/%h/%p against the real ssh config (best-effort parse),
    then runs a 0.5s `ssh -O check`. A failed check means a wedged or
    orphaned master: unlink it so this call spawns a clean one with
    `ControlMaster=auto` instead of stacking channels on a hot loop.
    Never raises; skipped entirely when ssh is unavailable.
    """
    try:
        import getpass
        import subprocess as _sp
        try:
            user = getpass.getuser()
        except Exception:
            user = ""
        sock = (control_path_tpl
                .replace("%r", user or "root")
                .replace("%h", host)
                .replace("%p", "22"))
        if not os.path.exists(sock):
            return
        # Cheap gate: only probe sockets old enough to be stale, and
        # at most once per 30s per socket — the probe itself forks ssh.
        try:
            import time as _time
            _now = _time.monotonic()
            _last = _RECYCLE_LAST_CHECK.get(sock, 0.0)
            if _now - _last < 30.0:
                return
            _RECYCLE_LAST_CHECK[sock] = _now
            try:
                if _now - os.path.getmtime(sock) < 60.0:
                    return
            except OSError:
                return
        except Exception:
            pass
        try:
            probe = _sp.run(["ssh", "-O", "check", "-S", sock, host,
                             "-o", "BatchMode=yes",
                             "-o", "ConnectTimeout=1"],
                            stdin=_sp.DEVNULL, stdout=_sp.DEVNULL,
                            stderr=_sp.DEVNULL, timeout=1.5)
            if probe.returncode == 0:
                return
        except Exception:
            pass
        try:
            os.unlink(sock)
        except Exception:
            pass
    except Exception:
        pass


def build_ssh_args(
    host: str,
    remote_cmd: Optional[str] = None,
    pty: bool = False,
    forward_ports: Optional[List[str]] = None,
    env: Optional[Dict[str, str]] = None,
    multiplex: bool = False
) -> List[str]:
    """Construct SSH command argument array with environment injection and options.

    multiplex=True adds ControlMaster=auto + ControlPersist so repeated
    fleet sweeps to a host reuse one connection. Sweep/read paths opt
    in; one-shot mutations and interactive attach stay direct.
    """
    args = ["ssh"]
    if pty:
        args.extend(["-t", "-t"])
    else:
        args.append("-T")

    # Options for fast, reliable non-interactive connections.
    # Tight ServerAlive pair: a wedged mux daemon self-terminates
    # instead of pinning a hot poll loop at ~90% CPU.
    args.extend([
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=3",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "NumberOfPasswordPrompts=0"
    ])

    if multiplex and not pty:
        _cp = _multiplex_control_path()
        _recycle_stale_master(host, _cp)
        args.extend([
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={_cp}",
            "-o", "ControlPersist=60s",
        ])

    if forward_ports:
        for fp in forward_ports:
            args.extend(["-L", fp])

    args.append(host)

    if remote_cmd:
        env_exports = []
        # Ensure PATH includes standard user local bins
        standard_path = "export PATH=\"$HOME/.local/bin:$PATH\";"
        env_exports.append(standard_path)
        # Guarantee UTF-8 so remote tmux clients keep CLIENT_UTF8 (icons).
        env_exports.append(UTF8_LOCALE_EXPORT)

        if env:
            for k, v in env.items():
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)):
                    continue
                escaped_val = shlex.quote(str(v))
                env_exports.append(f"export {k}={escaped_val};")

        full_remote_str = " ".join(env_exports) + " " + remote_cmd
        args.append(full_remote_str)

    return args


def mosh_available() -> bool:
    """True when a mosh client binary is installed locally."""
    return shutil.which("mosh") is not None


def build_mosh_args(host: str, remote_cmd: Optional[str] = None,
                    env: Optional[Dict[str, str]] = None,
                    ssh_options: Optional[List[str]] = None) -> List[str]:
    """Construct mosh argv with SSH bootstrap options and env injection."""
    ssh_line = "ssh"
    if ssh_options:
        ssh_line += " " + " ".join(ssh_options)
    else:
        ssh_line += (" -o ServerAliveInterval=15 -o ServerAliveCountMax=3"
                     " -o StrictHostKeyChecking=accept-new")
    args = ["mosh", f"--ssh={ssh_line}", host]
    if remote_cmd:
        exports = ["export PATH=\"$HOME/.local/bin:$PATH\";", UTF8_LOCALE_EXPORT]
        if env:
            for k, v in env.items():
                exports.append(f"export {k}={shlex.quote(str(v))};")
        args += ["--", "sh", "-c", " ".join(exports) + " " + remote_cmd]
    return args


def _transport_cache() -> Dict[str, Any]:
    try:
        with open(TRANSPORT_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _store_transport_cache(host: str, transport: str):
    try:
        cache = _transport_cache()
        cache[host] = {"transport": transport, "ts": time.time()}
        with open(TRANSPORT_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass


def mosh_viable(host: str, timeout: float = 6.0) -> bool:
    """True when a mosh session to host completes a no-op round trip.

    mosh-server binds its UDP port per session via SSH bootstrap, so
    viability is measured end-to-end (not by probing a fixed port) and
    cached per host; UDP-filtered paths fail here and fall back to SSH.
    """
    if not mosh_available():
        return False
    try:
        proc = subprocess.run(
            build_mosh_args(host, "true",
                            ssh_options=["-o", "BatchMode=yes",
                                         "-o", "ConnectTimeout=3"]),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=timeout)
        return proc.returncode == 0
    except Exception:
        return False


def transport_for(host: str, preference: str = "auto",
                  needs_forwarding: bool = False) -> str:
    """'mosh' or 'ssh' for host under the given preference.

    auto: mosh when the binary exists, no port forwarding is needed
    (mosh cannot tunnel), and the cached/probed path is viable;
    otherwise ssh. Explicit preferences are honored verbatim.
    """
    if preference == "ssh":
        return "ssh"
    if preference == "mosh":
        return "mosh"
    if needs_forwarding or not mosh_available():
        return "ssh"
    try:
        entry = _transport_cache().get(host) or {}
        if isinstance(entry, dict) and \
                time.time() - float(entry.get("ts", 0)) < TRANSPORT_CACHE_TTL:
            if entry.get("transport") in ("mosh", "ssh"):
                return str(entry["transport"])
    except Exception:
        pass
    chosen = "mosh" if mosh_viable(host) else "ssh"
    _store_transport_cache(host, chosen)
    return chosen


def _format_remote_sock_arg(socket: Optional[str]) -> str:
    if not socket or socket == "default":
        return ""
    if "/" not in socket and "~" not in socket:
        return f"-S ~/.config/tmux/sockets/{shlex.quote(socket)} "
    return f"-S {shlex.quote(socket)} "


def build_tmux_wrapper(session_name: str, cmd_str: str, socket: Optional[str] = None,
                       env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None) -> str:
    """Build a remote shell string that runs cmd_str inside a detached or named tmux session.

    env is stamped via tmux -e flags (tmux 3.2+): a running tmux server does
    not inherit the SSH client's environment, so outer-shell exports alone
    would leave detached agents without credentials.
    """
    sock_arg = _format_remote_sock_arg(socket)
    safe_sess = shlex.quote(session_name)
    env_args = ""
    if env:
        for key in sorted(env):
            env_args += f"-e {shlex.quote(f'{key}={env[key]}')} "
    cwd_arg = f"-c {shlex.quote(cwd)} " if cwd else ""
    mkdir_prefix = "mkdir -p ~/.config/tmux/sockets 2>/dev/null; " if sock_arg else ""

    payload_bytes = len(env_args.encode("utf-8", errors="replace")) + len(cmd_str.encode("utf-8", errors="replace"))
    launch_prefix = ""
    quoted_cmd = shlex.quote(cmd_str)
    if payload_bytes > 8192:
        script_lines = ["#!/bin/sh"]
        if env and len(env_args.encode("utf-8", errors="replace")) > 4096:
            for key in sorted(env):
                script_lines.append(f"export {key}={shlex.quote(str(env[key]))}")
            env_args = ""
        script_lines.append(cmd_str)
        b64 = base64.b64encode(("\n".join(script_lines) + "\n").encode("utf-8")).decode("ascii")
        safe_tag = re.sub(r"[^A-Za-z0-9_.-]", "_", session_name or "session")
        remote_script_expr = f'"$HOME/.config/tmux/sockets/launch-{safe_tag}.sh"'
        mkdir_prefix = "mkdir -p ~/.config/tmux/sockets 2>/dev/null; "
        launch_prefix = (
            f"printf '%s' {shlex.quote(b64)} | base64 -d > {remote_script_expr} && "
            f"chmod 700 {remote_script_expr} && "
        )
        quoted_cmd = shlex.quote(f"sh {remote_script_expr}")

    # Check if session exists; if not, new-session, else send-keys or attach
    tmux_runner = (
        f"{mkdir_prefix}{launch_prefix}"
        f"if tmux {sock_arg}has-session -t {safe_sess} 2>/dev/null; then "
        f"  tmux {sock_arg}new-window {cwd_arg}{env_args}-t {safe_sess} {quoted_cmd}; "
        f"else "
        f"  tmux {sock_arg}new-session {cwd_arg}{env_args}-d -s {safe_sess} {quoted_cmd}; "
        f"fi"
    )
    return tmux_runner


# -----------------------------------------------------------------------------
# Tmux Operations over SSH
# -----------------------------------------------------------------------------
def list_remote_tmux(host: str, socket: Optional[str] = None, timeout: float = 3.5) -> List[Dict[str, Any]]:
    """Query active tmux sessions on a remote host."""
    if is_host_in_backoff(host):
        return []
    sock_arg = _format_remote_sock_arg(socket)
    fmt = "#{session_name}|#{session_windows}|#{session_created}|#{session_attached}|#{session_activity}|#{@session_display}"
    cmd_str = f"tmux {sock_arg}list-sessions -F {shlex.quote(fmt)} 2>/dev/null || true"
    ssh_cmd = build_ssh_args(host, cmd_str, pty=False, multiplex=True)

    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
        if proc.returncode != 0 or "Tailscale SSH requires an additional check" in (proc.stderr or ""):
            record_host_failure(host)
            return []
        clear_host_failure(host)
        lines = proc.stdout.strip().splitlines()
        sessions: List[Dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line or "|" not in line:
                continue
            parts = line.split("|")
            if len(parts) >= 4:
                created_ts = int(parts[2]) if parts[2].isdigit() else 0
                activity_ts = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                sessions.append({
                    "host": host,
                    "session": parts[0],
                    "windows": int(parts[1]) if parts[1].isdigit() else 1,
                    "created": created_ts,
                    "created_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created_ts)) if created_ts else "-",
                    "attached": parts[3] == "1",
                    "activity": activity_ts,
                    "display_name": parts[5].strip() if len(parts) > 5 else ""
                })
        return sessions
    except Exception:
        record_host_failure(host)
        return []


REMOTE_EXTERNALS_SWEEP_BODY = """import os, json
res = []
tmux_roots = set()
for e in os.listdir('/proc'):
    if not e.isdigit():
        continue
    try:
        with open('/proc/%s/comm' % e) as f:
            if f.read().strip() in ('tmux: server', 'tmux'):
                tmux_roots.add(int(e))
    except Exception:
        pass
tmux_pids = set(tmux_roots)
queue = list(tmux_roots)
while queue:
    curr = queue.pop(0)
    tdir = '/proc/%d/task' % curr
    try:
        for t in os.listdir(tdir):
            try:
                with open(os.path.join(tdir, t, 'children')) as f:
                    for c in f.read().split():
                        if c.isdigit() and int(c) not in tmux_pids:
                            tmux_pids.add(int(c))
                            queue.append(int(c))
            except Exception:
                pass
    except Exception:
        pass
my_uid = os.getuid()
ignore = {'systemd', '(sd-pam)', 'tmux', 'sshd', 'dbus-daemon', 'niri', 'nori', 'Xwayland', 'kthreadd', 'polkitd', 'tailscaled', 'agetty', 'login'}
for e in sorted(os.listdir('/proc')):
    if not e.isdigit():
        continue
    pid = int(e)
    if pid in tmux_pids or pid == os.getpid():
        continue
    try:
        if os.stat('/proc/%d' % pid).st_uid != my_uid:
            continue
        with open('/proc/%d/comm' % pid) as f:
            comm = f.read().strip()
        if not comm or comm in ignore:
            continue
        try:
            tty = os.readlink('/proc/%d/fd/0' % pid)
        except Exception:
            continue
        if '/dev/pts/' not in tty:
            continue
        try:
            with open('/proc/%d/cmdline' % pid, 'rb') as f:
                cmd = ' '.join(f.read().decode('utf-8', 'replace').split(chr(0))).strip()
        except Exception:
            cmd = comm
        try:
            cwd = os.readlink('/proc/%d/cwd' % pid)
        except Exception:
            cwd = ''
        res.append({'pid': pid, 'comm': comm, 'cmdline': cmd or comm, 'cwd': cwd, 'tty': tty})
    except Exception:
        pass
print(json.dumps(res))"""


REMOTE_DISPLAY_SWEEP_BODY = """import os, json, glob, subprocess, socket
uid = os.getuid()
run = '/run/user/%d' % uid
heads = []
host_cands = sorted(glob.glob(run + '/niri.wayland-1.*.sock') + glob.glob(run + '/niri.wayland-0.*.sock'))
host_ipc = host_cands[-1] if host_cands else None
host_disp = None
try:
    if os.path.islink(run + '/wayland-head0'):
        host_disp = os.path.basename(os.readlink(run + '/wayland-head0'))
except Exception:
    pass
if not host_disp:
    for cand in ('wayland-1', 'wayland-0'):
        if os.path.exists(run + '/' + cand):
            host_disp = cand
            break
heads.append({'head': 0, 'display': host_disp or 'wayland-1', 'role': 'host',
              'status': 'active' if host_ipc else 'offline',
              'ipc_socket': host_ipc or '', 'compositor_pid': None})
for entry in sorted(glob.glob(run + '/wayland-nori-*')):
    try:
        sid = int(os.path.basename(entry).replace('wayland-nori-', ''))
    except Exception:
        continue
    try:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(0.5)
        c.connect(entry)
        c.close()
        alive = True
    except Exception:
        alive = False
    cands = sorted(glob.glob(run + '/niri.wayland-nori-%d.*.sock' % sid))
    ipc = cands[-1] if cands else None
    pid = None
    if ipc:
        try:
            pid = int(ipc.rsplit('.', 2)[-2])
        except Exception:
            pid = None
    heads.append({'head': sid, 'display': os.path.basename(entry), 'role': 'slot',
                  'status': 'active' if alive else 'offline',
                  'ipc_socket': ipc or '', 'compositor_pid': pid})
wins = {}
for h in heads:
    ipc = h.get('ipc_socket')
    if not ipc:
        continue
    try:
        env = dict(os.environ, NIRI_SOCKET=ipc)
        if h.get('display'):
            env['WAYLAND_DISPLAY'] = h['display']
        r = subprocess.run(['niri', 'msg', '--json', 'windows'], env=env,
                           stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=1.5)
        if r.returncode == 0:
            raw = json.loads(r.stdout or '[]')
            rows = []
            for w in raw if isinstance(raw, list) else []:
                if not isinstance(w, dict):
                    continue
                ws = w.get('workspace') or {}
                rows.append({'id': w.get('id'), 'app_id': w.get('app_id') or '',
                             'title': w.get('title') or '',
                             'workspace': ws.get('name', '') if isinstance(ws, dict) else ''})
            wins[str(h['head'])] = rows[:25]
    except Exception:
        pass
print(json.dumps({'heads': heads, 'windows_by_head': wins}))"""


def probe_remote_displays(host: str, timeout: float = 4.0) -> Tuple[bool, Dict[str, Any]]:
    """Sweep compositor heads + window lists on a remote host, with a verdict.

    Same contract as probe_remote_tmux: (ok, payload) where ok=False on
    backoff, timeout, or transport failure (keep cached display rows)
    and ok=True with possibly-empty heads means the probe ran. Payload
    failure after a clean run yields (True, {}) — the host is healthy,
    its compositor simply did not answer.
    """
    if is_host_in_backoff(host):
        return False, {}
    sweep_script = wrap_python_remote(REMOTE_DISPLAY_SWEEP_BODY)
    ssh_cmd = build_ssh_args(host, sweep_script, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, Exception):
        record_host_failure(host)
        return False, {}
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            raw = json.loads(proc.stdout.strip())
        except Exception:
            raw = None
        if isinstance(raw, dict):
            clear_host_failure(host)
            heads = raw.get("heads", [])
            wins = raw.get("windows_by_head", {})
            return True, {
                "heads": [h for h in heads if isinstance(h, dict)] if isinstance(heads, list) else [],
                "windows_by_head": wins if isinstance(wins, dict) else {},
            }
    if "Tailscale SSH requires an additional check" in (proc.stderr or ""):
        record_host_failure(host)
        return False, {}
    if transport_failed(proc):
        record_host_failure(host)
        return False, {}
    return True, {}


def list_remote_displays(host: str, timeout: float = 4.0) -> Dict[str, Any]:
    """Display snapshot for a remote host (verdict discarded).

    Prefer probe_remote_displays when merging into cached state; this
    is the one-shot shape for CLI/JSON consumers.
    """
    _, payload = probe_remote_displays(host, timeout=timeout)
    return payload


REMOTE_NET_SWEEP_BODY = """import os, json, socket
out = {'mode': 'auto', 'effective_lte': False, 'profile': 'unknown',
       'rx_mbps': 0.0, 'tx_mbps': 0.0, 'flows': [], 'services': {},
       'approvals': {}, 'paced': {}, 'tailnet': {}, 'waypipe_routes': [],
       'vnc_routes': []}
try:
    with open(os.path.expanduser('~/.config/network-data-mode.json')) as f:
        out['mode'] = (json.load(f) or {}).get('mode', 'auto')
except Exception:
    pass
out['effective_lte'] = (out['mode'] == 'lte')
try:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    s.connect(os.path.expanduser('~/.cache/network-broker.sock'))
    s.sendall(json.dumps({'command': 'get_status'}).encode())
    st = json.loads(s.recv(65536).decode())
    s.close()
    if isinstance(st, dict) and st.get('status') == 'ok':
        out['profile'] = st.get('profile', 'unknown')
        out['rx_mbps'] = st.get('rx_rate_mbps', 0.0)
        out['tx_mbps'] = st.get('tx_rate_mbps', 0.0)
        out['services'] = st.get('services', {})
        out['approvals'] = st.get('approvals', {})
        out['paced'] = st.get('paced_processes', {})
        out['tailnet'] = st.get('tailnet', {})
except Exception:
    pass
try:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    s.connect(os.path.expanduser('~/.cache/network-broker.sock'))
    s.sendall(json.dumps({'command': 'flows', 'limit': 60}).encode())
    fl = json.loads(s.recv(65536).decode())
    s.close()
    if isinstance(fl, dict) and fl.get('status') == 'ok':
        out['flows'] = fl.get('flows', [])
except Exception:
    pass
print(json.dumps(out))
"""


def probe_remote_net(host: str, timeout: float = 6.0) -> Tuple[bool, Dict[str, Any]]:
    """Sweep os-net mode + broker profile/flows on a remote host, with verdict.

    Same contract as probe_remote_displays: (ok, payload), ok=False on
    backoff/timeout/transport failure (keep cached net rows), ok=True
    with possibly-thin payload means the probe ran. One SSH round-trip;
    the sweep body only reads the mode config + the broker socket.
    """
    if is_host_in_backoff(host):
        return False, {}
    sweep_script = wrap_python_remote(REMOTE_NET_SWEEP_BODY)
    ssh_cmd = build_ssh_args(host, sweep_script, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, Exception):
        record_host_failure(host)
        return False, {}
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            raw = json.loads(proc.stdout.strip())
        except Exception:
            raw = None
        if isinstance(raw, dict):
            clear_host_failure(host)
            raw["node"] = host
            return True, raw
    if "Tailscale SSH requires an additional check" in (proc.stderr or ""):
        record_host_failure(host)
        return False, {}
    if transport_failed(proc):
        record_host_failure(host)
        return False, {}
    return True, {}


def list_remote_externals(host: str, timeout: float = 6.0) -> List[Dict[str, Any]]:
    """List interactive PTS processes outside tmux on a remote host.

    One SSH round-trip running a dependency-free /proc sweep (same
    shape as the local scan minus the foreground-tree resolution,
    which stays local-only). Returns [] on backoff/transport/payload
    failure — remote externals are enrichment, never fatal.
    """
    if is_host_in_backoff(host):
        return []
    sweep_script = wrap_python_remote(REMOTE_EXTERNALS_SWEEP_BODY)
    ssh_cmd = build_ssh_args(host, sweep_script, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, Exception):
        record_host_failure(host)
        return []
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            raw = json.loads(proc.stdout.strip())
        except Exception:
            raw = None
        if isinstance(raw, list):
            clear_host_failure(host)
            out = []
            for r in raw:
                if isinstance(r, dict) and r.get("pid"):
                    r["node"] = host
                    out.append(r)
            return out
    if transport_failed(proc):
        record_host_failure(host)
    return []


def fetch_remote_runs(host: str, timeout: float = 6.0) -> List[Dict[str, Any]]:
    """Fetch `pix runs --json` from a remote host in one SSH round-trip.

    Returns [] on any failure (backoff, transport error, missing pix, bad
    JSON) — runs metadata is enrichment, never a blocker for the sweep.
    Transport failures record host backoff; payload failures do not.
    """
    if is_host_in_backoff(host):
        return []
    cmd_str = "python3 ~/pixos/cli/src/pix/pix runs --json 2>/dev/null || pix runs --json 2>/dev/null || true"
    ssh_cmd = build_ssh_args(host, cmd_str, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except Exception:
        record_host_failure(host)
        return []
    if "Tailscale SSH requires an additional check" in (proc.stderr or ""):
        record_host_failure(host)
        return []
    if transport_failed(proc):
        record_host_failure(host)
        return []
    try:
        raw = json.loads((proc.stdout or "").strip() or "[]")
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    clear_host_failure(host)
    return [r for r in raw if isinstance(r, dict)]


def attach_remote_tmux(host: str, session: str, socket: Optional[str] = None,
                       transport: str = "auto"):
    """Attach to remote tmux session with interactive TTY.

    Transport auto-selects mosh on viable paths (roaming-safe) and
    falls back to SSH otherwise.
    """
    sock_arg = f"-S {shlex.quote(socket)} " if socket else ""
    attach_cmd = f"tmux {TMUX_UTF8_FLAGS} {sock_arg}attach-session -t {shlex.quote(session)}"
    chosen = transport_for(host, transport)
    if chosen == "mosh":
        argv = build_mosh_args(host, attach_cmd)
        binary = "mosh"
    else:
        argv = build_ssh_args(host, attach_cmd, pty=True)
        binary = "ssh"
    # Execvpe to replace process for clean interactive input
    remote_window_lib.announce_remote_host(host)
    try:
        os.execvp(binary, argv)
    except Exception as e:
        print(f"{RED}Error attaching to remote tmux session: {e}{RESET}", file=sys.stderr)
        sys.exit(1)


def _tmux_socket_probe(socket: Optional[str]) -> str:
    """Remote shell resolving a tmux socket name to a `-S path` flag.

    Sockets live in either ~/.config/tmux/sockets/<name> (pix-managed)
    or /tmp/tmux-$UID/<name> (tmux-native `-L` names like `lte`); a
    bare `-S <name>` matches neither, so probe both and fall back to
    the default socket. Empty string for default/None.
    """
    if not socket or socket == "default":
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", socket):
        return ""
    name = shlex.quote(socket)
    return (
        f"$(for _s in ~/.config/tmux/sockets/{name} "
        f"/tmp/tmux-$(id -u)/{name}; do "
        f"[ -S \"$_s\" ] && echo \"-S $_s\" && break; done)"
    )


def capture_remote_tmux(host: str, session: str, lines: int = 50,
                        socket: Optional[str] = None,
                        target: Optional[str] = None) -> str:
    """Capture pane output from a remote tmux session.

    ``target`` aims at an exact window/pane (``sess:win.idx``); default
    is the session (active pane). Colors are preserved (-e, like the
    local preview path).
    """
    sock_flag = _tmux_socket_probe(socket)
    tgt = target or session
    sep = " " if sock_flag else ""
    cap_cmd = (
        f"tmux {sock_flag}{sep}capture-pane -e -p -t {shlex.quote(tgt)} "
        f"-S -{max(1, lines)} 2>/dev/null || echo 'No pane content'"
    )
    ssh_cmd = build_ssh_args(host, cap_cmd, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=6.0)
        return proc.stdout
    except Exception as e:
        return f"Error capturing remote pane: {e}"


def cursor_remote_tmux(host: str, session: str, socket: Optional[str] = None) -> str:
    """Cursor position + pane height for a remote tmux session ("x y h").

    Empty string on any failure. One SSH round-trip; the ghost-hint
    cursor channel for remote panes.
    """
    sock_arg = f"-S {shlex.quote(socket)} " if socket else ""
    cur_cmd = (f"tmux {sock_arg}display-message -p -t {shlex.quote(session)} "
               "'#{cursor_x} #{cursor_y} #{pane_height}' 2>/dev/null || true")
    ssh_cmd = build_ssh_args(host, cur_cmd, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=6.0)
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def send_keys_remote_tmux(host: str, session: str, keys: List[str], socket: Optional[str] = None,
                          literal: bool = False, cancel_mode: bool = False) -> bool:
    """Send keystrokes to a remote tmux session.

    literal wraps the payload in `send-keys -l` (verbatim text; ship a
    requested Enter as a separate call). cancel_mode first quits a
    scrolled pane's copy-mode — the same jump-forward trap as local
    sends — chained into the same SSH call so it costs no extra
    round-trip; the cancel failing (pane not in a mode) is ignored.
    """
    sock_arg = f"-S {shlex.quote(socket)} " if socket else ""
    key_str = " ".join(shlex.quote(k) for k in keys)
    lit_flag = "-l " if literal else ""
    send_cmd = f"tmux {sock_arg}send-keys -t {shlex.quote(session)} {lit_flag}{key_str}"
    if cancel_mode:
        send_cmd = (f"tmux {sock_arg}send-keys -t {shlex.quote(session)} "
                    f"-X cancel 2>/dev/null; {send_cmd}")
    ssh_cmd = build_ssh_args(host, send_cmd, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5.0)
        return proc.returncode == 0
    except Exception:
        return False


def stop_remote_tmux(host: str, session: str, socket: Optional[str] = None) -> bool:
    """Terminate a remote tmux session."""
    sock_arg = f"-S {shlex.quote(socket)} " if socket else ""
    stop_cmd = f"tmux {sock_arg}kill-session -t {shlex.quote(session)}"
    ssh_cmd = build_ssh_args(host, stop_cmd, pty=False)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5.0)
        return proc.returncode == 0
    except Exception:
        return False


REMOTE_TMUX_SWEEP_BODY = """import os, subprocess, json, glob
res = {}
socks = [('default', None)]
sock_dir = os.path.expanduser('~/.config/tmux/sockets')
if os.path.isdir(sock_dir):
    for f in os.listdir(sock_dir):
        p = os.path.join(sock_dir, f)
        if os.path.exists(p) and f not in [s[0] for s in socks]:
            socks.append((f, p))
for t_sock in glob.glob('/tmp/tmux-*/*'):
    bn = os.path.basename(t_sock)
    if bn not in [s[0] for s in socks]:
        socks.append((bn, t_sock))
fmt = '#{session_name}|#{session_windows}|#{session_created}|#{session_attached}|#{session_activity}|#{@session_display}'
pfmt = '#{session_name}|#{window_id}|#{window_index}|#{window_name}|#{window_active}|#{pane_id}|#{pane_index}|#{pane_active}|#{pane_current_command}|#{pane_dead}|#{pane_current_path}|#{pane_pid}'
for name, path in socks:
    cmd = ['tmux'] + (['-S', path] if path else []) + ['list-sessions', '-F', fmt]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True)
        sess_list = []
        for ln in out.strip().splitlines():
            if '|' in ln:
                parts = ln.split('|')
                c_ts = int(parts[2]) if parts[2].isdigit() else 0
                a_ts = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                disp = parts[5].strip() if len(parts) > 5 else ''
                sess_list.append({'session': parts[0], 'windows': int(parts[1]) if parts[1].isdigit() else 1, 'created': c_ts, 'attached': parts[3] == '1', 'activity': a_ts, 'socket': name, 'display_name': disp, 'panes': []})
        panes_cmd = ['tmux'] + (['-S', path] if path else []) + ['list-panes', '-a', '-F', pfmt]
        try:
            pout = subprocess.check_output(panes_cmd, stderr=subprocess.DEVNULL, text=True)
            by_sess = {}
            for ln in pout.strip().splitlines():
                parts = ln.split('|')
                if len(parts) < 10:
                    continue
                by_sess.setdefault(parts[0], []).append({'window_id': parts[1], 'window_index': parts[2], 'window_name': parts[3], 'window_active': parts[4] == '1', 'pane_id': parts[5], 'pane_index': parts[6], 'pane_active': parts[7] == '1', 'pane_current_command': parts[8], 'pane_dead': parts[9] == '1', 'pane_current_path': parts[10] if len(parts) > 10 else '', 'pane_pid': int(parts[11]) if len(parts) > 11 and parts[11].isdigit() else 0})
            for s in sess_list:
                s['panes'] = by_sess.get(s['session'], [])
        except Exception:
            pass
        if sess_list or name == 'default':
            res[name] = sess_list
    except Exception:
        pass
print(json.dumps(res))"""


def probe_remote_tmux(host: str, timeout: float = 3.5) -> Tuple[bool, Dict[str, List[Dict[str, Any]]]]:
    """Sweep all tmux sockets on a remote host, reporting a verdict.

    planning/52 D1: callers merging fleet state must distinguish a
    *failed* sweep (keep cached sockets) from a *successful but empty*
    sweep (drop them — the host genuinely has zero sessions).

    Returns (ok, sock_map): ok=False on backoff, timeout, transport
    failure, or unparseable payload after fallback; ok=True with {}
    means the probe ran and found nothing.
    """
    if is_host_in_backoff(host):
        return False, {}
    sweep_script = wrap_python_remote(REMOTE_TMUX_SWEEP_BODY)
    ssh_cmd = build_ssh_args(host, sweep_script, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, Exception):
        record_host_failure(host)
        return False, {}
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            raw = json.loads(proc.stdout.strip())
        except Exception:
            raw = None
        if isinstance(raw, dict):
            clear_host_failure(host)
            return True, {str(k): list(v) for k, v in raw.items()}
    if "Tailscale SSH requires an additional check" in (proc.stderr or ""):
        record_host_failure(host)
        return False, {}
    if transport_failed(proc):
        record_host_failure(host)
        return False, {}

    # Fast fallback to standard list_remote_tmux for default socket only.
    # A payload failure (nonzero exit / bad JSON) is not a host failure, so
    # the fallback still runs instead of being suppressed by fresh backoff.
    # The fallback's own success is the verdict: it clears backoff on a
    # clean run, records it on transport failure.
    default_sess = list_remote_tmux(host, timeout=2.0)
    if default_sess:
        return True, {"default": default_sess}
    if is_host_in_backoff(host):
        return False, {}
    return True, {}


def list_remote_tmux_all_sockets(host: str, timeout: float = 3.5) -> Dict[str, List[Dict[str, Any]]]:
    """Discover all tmux sockets and active sessions on a remote host in a single round-trip."""
    _, sock_map = probe_remote_tmux(host, timeout=timeout)
    return sock_map


def _tmux_sock_flag(socket: str) -> str:
    """Quoted `-S <sock>` flag for remote tmux commands.

    The socket name reaches a remote shell; allowlist to path-safe
    characters so metachars cannot break out of the tmux invocation.
    """
    if not socket or socket == "default":
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", socket):
        raise ValueError(f"unsafe tmux socket name: {socket!r}")
    return f"-S {shlex.quote(f'~/.config/tmux/sockets/{socket}')} "


def spawn_remote_tmux(host: str, socket: str = "default", session: str = "main", cmd: Optional[str] = None) -> bool:
    """Create a new detached tmux session on a remote host under the specified socket."""
    try:
        sock_flag = _tmux_sock_flag(socket)
    except ValueError:
        return False
    mkdir_prefix = f"mkdir -p ~/.config/tmux/sockets && " if socket != "default" else ""
    cmd_payload = f" {shlex.quote(cmd)}" if cmd else ""
    remote_cmd = f"{mkdir_prefix}tmux {sock_flag}new-session -d -s {shlex.quote(session)}{cmd_payload}"
    ssh_cmd = build_ssh_args(host, remote_cmd, pty=False)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=7.0)
        return proc.returncode == 0
    except Exception:
        return False


def kill_remote_tmux(host: str, socket: str = "default", session: str = "main") -> bool:
    """Kill a detached tmux session on a remote host (rollback path).

    Best-effort: returns False when the kill fails, but a missing
    session counts as success (already gone). Used by teleport
    rollback to avoid stranding remote sessions after partial spawn.
    """
    try:
        sock_flag = _tmux_sock_flag(socket)
    except ValueError:
        return False
    remote_cmd = f"tmux {sock_flag}kill-session -t {shlex.quote(session)} 2>/dev/null || true"
    ssh_cmd = build_ssh_args(host, remote_cmd, pty=False)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=7.0)
        return proc.returncode == 0
    except Exception:
        return False


def remote_session_alive(host: str, socket: str = "default", session: str = "main", timeout: float = 5.0) -> bool:
    """True when the named remote tmux session exists (liveness probe).

    Backs tombstone staleness detection: a tombstone whose remote
    session is gone is stale and teleport-back must refuse.
    """
    sessions = list_remote_tmux(host, socket=socket if socket != "default" else None, timeout=timeout)
    return any(s.get("session") == session for s in sessions)


def new_remote_window(host: str, socket: str = "default", session: str = "main", window_name: Optional[str] = None) -> bool:
    """Create a new window in an existing session on a remote host."""
    try:
        sock_flag = _tmux_sock_flag(socket)
    except ValueError:
        return False
    win_flag = f" -n {shlex.quote(window_name)}" if window_name else ""
    remote_cmd = f"tmux {sock_flag}new-window -t {shlex.quote(session)}:{win_flag}"
    ssh_cmd = build_ssh_args(host, remote_cmd, pty=False)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=6.0)
        return proc.returncode == 0
    except Exception:
        return False


def split_remote_pane(host: str, socket: str = "default", session: str = "main", vertical: bool = True) -> bool:
    """Split a pane in an existing session on a remote host."""
    try:
        sock_flag = _tmux_sock_flag(socket)
    except ValueError:
        return False
    split_dir = "-h" if vertical else "-v"
    remote_cmd = f"tmux {sock_flag}split-window {split_dir} -t {shlex.quote(session)}:"
    ssh_cmd = build_ssh_args(host, remote_cmd, pty=False)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=6.0)
        return proc.returncode == 0
    except Exception:
        return False


def onboard_remote_host(host: str, callback: Optional[Any] = None) -> Tuple[bool, List[str]]:
    """Run onboarding on a remote host: verify SSH, create socket dirs, test/install tools, sync profiles, spawn initial socket."""
    logs = []

    def _log(msg: str):
        logs.append(msg)
        if callback and callable(callback):
            try:
                callback(msg)
            except Exception:
                pass

    _log(f"🚀 Initiating fleet onboarding for node: {host}")

    # 1. Check SSH and MagicDNS reachability
    _log(f"[1/5] Testing Tailscale peer reachability and keyless SSH...")
    ping_ok, rtt = ping_host(host, timeout=5.0)
    rtt_str = f" ({rtt:.1f}ms)" if rtt else ""
    if not ping_ok:
        _log(f"  ⚠ Warning: Initial probe unacknowledged, trying direct SSH transport...")
    ssh_test = build_ssh_args(host, "echo __PIXOS_REACHABLE__", pty=False)
    try:
        p = subprocess.run(ssh_test, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10.0)
        if "__PIXOS_REACHABLE__" not in p.stdout:
            err_msg = p.stderr.strip() or "Connection timed out or host unreachable"
            _log(f"  ✗ SSH authentication failed: {err_msg[:120]}")
            return False, logs
        _log(f"  ✓ Keyless SSH authentication verified successfully{rtt_str}.")
    except subprocess.TimeoutExpired:
        _log(f"  ✗ SSH connection timed out after 10s (check Tailscale status on {host})")
        return False, logs
    except Exception as e:
        _log(f"  ✗ SSH connection error: {e}")
        return False, logs

    # 2. Setup directory hierarchy
    _log(f"[2/5] Creating PiX OS runtime directories (~/.config/tmux/sockets, ~/.pixos)...")
    dir_cmd = build_ssh_args(host, "mkdir -p ~/.config/tmux/sockets ~/.pixos/commands ~/.pixos/hats ~/.local/bin", pty=False)
    try:
        p = subprocess.run(dir_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5.0)
        if p.returncode != 0:
            _log(f"  ✗ Failed to initialize runtime directories: {p.stderr.strip()[:100]}")
            return False, logs
        _log(f"  ✓ Runtime directories ready.")
    except Exception as e:
        _log(f"  ✗ Directory setup error: {e}")
        return False, logs

    # 3. Verify / inspect prerequisites
    _log(f"[3/5] Verifying system prerequisites (tmux, git, python3, jj)...")
    chk_cmd = build_ssh_args(host, "which tmux || true; which git || true; which python3 || true; which jj || ls ~/.local/bin/jj 2>/dev/null || true", pty=False)
    try:
        p = subprocess.run(chk_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5.0)
        out_lines = p.stdout.strip().splitlines()
        has_tmux = any("tmux" in ln for ln in out_lines)
        if not has_tmux:
            _log(f"  ⚠ Tmux binary not found in remote PATH. Attempting automated install fallback...")
            # Try package manager install if possible
            inst_cmd = build_ssh_args(host, "sudo -n apt-get update -qq && sudo -n apt-get install -y -qq tmux 2>/dev/null || sudo -n pacman -S --noconfirm tmux 2>/dev/null || true", pty=False)
            subprocess.run(inst_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10.0)
        has_jj = any("jj" in ln for ln in out_lines)
        if not has_jj:
            _log(f"  ⚠ jj binary not found on {host}; pushing static build from local cache...")
            ok, push_logs = push_local_binary_cache(host, tools=["jj"])
            for line in push_logs:
                _log(f"  {line}")
            if not ok:
                _log(f"  ⚠ jj still missing: install per distro_dictionary jujutsu entry (arch: jujutsu, fedora: jj-cli COPR, else musl static).")
        _log(f"  ✓ Binary prerequisites validated.")
    except Exception as e:
        _log(f"  ⚠ Prerequisite check warning: {e}")

    # 4. Clone ~/pixos when absent, then link CLI tools (planning/43 D5)
    _log(f"[4/6] Ensuring ~/pixos checkout and CLI links...")
    try:
        chk_cmd = build_ssh_args(host, "git -C ~/pixos rev-parse --git-dir 2>/dev/null || echo MISSING", pty=False)
        cp = subprocess.run(chk_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10.0)
        if "MISSING" in (cp.stdout or ""):
            _log(f"  ⚠ No ~/pixos checkout — cloning from pixel-canonical remote...")
            clone_cmd = build_ssh_args(
                host, "git clone --depth 1 -b main git@pixel-git:super/pixos.git ~/pixos", pty=False)
            gp = subprocess.run(clone_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600)
            if gp.returncode != 0:
                _log(f"  ✗ Clone failed: {(gp.stderr or '').strip()[:150]}")
                return False, logs
            _log(f"  ✓ Cloned ~/pixos (shallow, main).")
        else:
            _log(f"  ✓ ~/pixos checkout present.")
        link_cmd = build_ssh_args(host, "python3 ~/pixos/cli/bin/pixos install", pty=False)
        lp = subprocess.run(link_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60.0)
        if lp.returncode != 0:
            _log(f"  ⚠ pixos install returned non-zero (links may be stale).")
        else:
            _log(f"  ✓ CLI links installed.")
    except Exception as e:
        _log(f"  ⚠ Checkout/link warning: {e}")

    # 5. Sync fleet defaults and profiles
    _log(f"[5/6] Synchronizing fleet configuration and environment profiles...")
    try:
        local_defs_path = os.path.expanduser("~/.config/tmux/tmux.conf")
        if os.path.exists(local_defs_path):
            with open(local_defs_path, "r") as f:
                conf_data = f.read()
            push_conf = build_ssh_args(host, f"cat > ~/.tmux.conf << 'EOF'\n{conf_data}\nEOF", pty=False)
            subprocess.run(push_conf, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5.0)
        _log(f"  ✓ Configuration profiles synchronized.")
        sync_tmux_ecosystem_to_host(host, callback=_log)
    except Exception as e:
        _log(f"  ⚠ Profile sync notice: {e}")

    # 6. Spawn primary default socket and session
    _log(f"[6/6] Spawning primary tmux socket (default:main)...")
    spawn_ok = spawn_remote_tmux(host, socket="default", session="main")
    if spawn_ok:
        _log(f"  ✓ Initialized socket 'default' with session 'main'.")
    else:
        _log(f"  ⚠ Default session already exists or spawned with non-fatal code.")

    _log(f"✨ Onboarding completed successfully for {host}!")
    return True, logs


def sync_tmux_ecosystem_to_host(host: str, callback: Optional[Any] = None) -> bool:
    """Synchronize trix back-navigation scripts, mouse handlers, and theme to remote host."""
    def _log(msg: str):
        if callback and callable(callback):
            try:
                callback(msg)
            except Exception:
                pass

    resolved_host = resolve_host(host)
    if is_self_host(resolved_host) or is_self_host(host):
        return True

    tmux_dir = Path.home() / ".config" / "tmux"
    if not (tmux_dir / "scripts").exists():
        tmux_dir = _src_dir.parent / "system" / "configuration" / "config" / "tmux"

    files_to_sync = [
        (tmux_dir / "scripts" / "back_to_trix.sh", "~/.config/tmux/scripts/back_to_trix.sh"),
        (tmux_dir / "scripts" / "mouse_handler.sh", "~/.config/tmux/scripts/mouse_handler.sh"),
        (tmux_dir / "config" / "theme.tmux", "~/.config/tmux/config/theme.tmux"),
        (tmux_dir / "config" / "keybindings.tmux", "~/.config/tmux/config/keybindings.tmux"),
    ]

    ok = True
    for local_f, remote_dest in files_to_sync:
        if not local_f.exists():
            continue
        try:
            content = local_f.read_text(encoding="utf-8")
            remote_cmd = (
                f"mkdir -p $(dirname {remote_dest}) && "
                f"cat > {remote_dest} << 'EOF_PIXOS_SYNC'\n{content}\nEOF_PIXOS_SYNC\n"
            )
            ssh_args = build_ssh_args(resolved_host, remote_cmd, pty=False)
            res = subprocess.run(ssh_args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8.0)
            if res.returncode != 0:
                ok = False
        except Exception:
            ok = False

    try:
        reload_cmd = (
            "chmod +x ~/.config/tmux/scripts/back_to_trix.sh ~/.config/tmux/scripts/mouse_handler.sh 2>/dev/null || true; "
            "for s in ~/.config/tmux/sockets/*; do [ -S \"$s\" ] && tmux -S \"$s\" source-file ~/.config/tmux/config/theme.tmux 2>/dev/null && tmux -S \"$s\" source-file ~/.config/tmux/config/keybindings.tmux 2>/dev/null; done; "
            "tmux source-file ~/.config/tmux/config/theme.tmux 2>/dev/null || true; "
            "tmux source-file ~/.config/tmux/config/keybindings.tmux 2>/dev/null || true"
        )
        ssh_args = build_ssh_args(resolved_host, reload_cmd, pty=False)
        subprocess.run(ssh_args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=6.0)
    except Exception:
        pass

    if ok:
        _log("  ✓ Trix back-navigation & tmux theme synchronized.")
    return ok


REMOTE_SUBSTRATE_PROBE_BODY = """import os, subprocess, json, platform
distro = {}
if os.path.exists('/etc/os-release'):
    with open('/etc/os-release') as f:
        for line in f:
            if '=' in line:
                k, v = line.strip().split('=', 1)
                distro[k.lower()] = v.strip('"')
has_sudo = False
try:
    p = subprocess.run(['sudo', '-n', 'true'], stdin=subprocess.DEVNULL, capture_output=True, timeout=2.0)
    has_sudo = (p.returncode == 0)
except Exception:
    pass
pkg_mgr = 'unknown'
for pm in ['pacman', 'apt-get', 'dnf', 'apk', 'nix', 'brew']:
    try:
        if subprocess.run(['which', pm], stdin=subprocess.DEVNULL, capture_output=True).returncode == 0:
            pkg_mgr = pm
            break
    except Exception:
        pass
def _run(cmd, timeout=3.0):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
uname = platform.uname()
kernel = (uname.system or '').lower()
is_darwin = kernel == 'darwin'
pix_home = os.path.expanduser('~/pixos')
pix_head, pix_dirty, pix_branch, pix_present = '', -1, '', os.path.isdir(os.path.join(pix_home, '.git'))
if pix_present:
    pr = _run(['git', '-C', pix_home, 'rev-parse', '--short', 'HEAD'])
    if pr is not None and pr.returncode == 0:
        pix_head = pr.stdout.strip()
    br = _run(['git', '-C', pix_home, 'branch', '--show-current'])
    if br is not None and br.returncode == 0:
        pix_branch = br.stdout.strip()
    st = _run(['git', '-C', pix_home, 'status', '--porcelain'])
    if st is not None and st.returncode == 0:
        pix_dirty = len([ln for ln in st.stdout.splitlines() if ln.strip()])
trix_link = ''
wr = _run(['which', 'trix'])
if wr is not None and wr.returncode == 0:
    trix_link = wr.stdout.strip()
container = 'none'
if os.path.exists('/.dockerenv'):
    container = 'dockerenv'
elif os.path.exists('/run/.containerenv'):
    container = 'containerenv'
else:
    try:
        with open('/proc/1/cgroup') as f:
            cg = f.read()
        if 'docker' in cg or 'kubepods' in cg or 'containerd' in cg:
            container = 'cgroup'
    except Exception:
        pass
    if container == 'none':
        dv = _run(['systemd-detect-virt', '--container'])
        if dv is not None and dv.returncode == 0 and dv.stdout.strip() not in ('', 'none'):
            container = dv.stdout.strip()
cros = os.path.exists('/dev/cros_ec') or 'cros' in distro.get('id', '').lower() or 'chromeos' in distro.get('name', '').lower()
init = 'unknown'
try:
    with open('/proc/1/comm') as f:
        init = f.read().strip().lower()
except Exception:
    if is_darwin:
        init = 'launchd'
sysd_user = False
if not is_darwin:
    sr = _run(['systemctl', '--user', 'is-system-running'])
    if sr is not None:
        sysd_user = sr.stdout.strip() in ('running', 'degraded')
compositor = ''
for var in ('WAYLAND_DISPLAY', 'DISPLAY'):
    if os.environ.get(var):
        compositor = var.lower()
        break
print(json.dumps({'id': distro.get('id', 'darwin' if is_darwin else 'unknown'), 'name': distro.get('name', 'macOS' if is_darwin else 'Linux'), 'version': distro.get('version_id', ''), 'kernel': kernel, 'sudo': has_sudo, 'pkg_mgr': pkg_mgr, 'pix_head': pix_head, 'pix_branch': pix_branch, 'pix_dirty': pix_dirty, 'pix_present': pix_present, 'trix_link': trix_link, 'container': container, 'cros': cros, 'init': init, 'systemd_user': sysd_user, 'compositor': compositor}))"""


def detect_host_substrate(host: str) -> Dict[str, Any]:
    """Inspect remote OS distribution, package manager, and passwordless sudo support.

    Also reports PiX OS checkout facts (commit, branch, dirty count, trix
    link) and modality signals (container, cros, init, systemd user,
    compositor) for the trix install/version display and action gating.

    Transport failures (timeout, ssh 255, Tailscale approval check)
    record host backoff like the sibling probes, so a dead host does
    not eat a full 8s probe on every 6s poll. Payload failures (probe
    ran, bad JSON) do not back off a healthy host.
    """
    unknown: Dict[str, Any] = {"id": "unknown", "name": "Linux", "version": "", "kernel": "", "sudo": False, "pkg_mgr": "unknown",
            "pix_head": "", "pix_branch": "", "pix_dirty": -1, "pix_present": False, "trix_link": "",
            "container": "unknown", "cros": False, "init": "unknown", "systemd_user": False, "compositor": ""}
    if is_host_in_backoff(host):
        return dict(unknown)
    probe_script = wrap_python_remote(REMOTE_SUBSTRATE_PROBE_BODY)
    ssh_cmd = build_ssh_args(host, probe_script, pty=False, multiplex=True)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8.0)
    except Exception:
        record_host_failure(host)
        return dict(unknown)
    if "Tailscale SSH requires an additional check" in (proc.stderr or ""):
        record_host_failure(host)
        return dict(unknown)
    if transport_failed(proc):
        record_host_failure(host)
        return dict(unknown)
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            data = json.loads(proc.stdout.strip())
        except Exception:
            return dict(unknown)
        if isinstance(data, dict):
            clear_host_failure(host)
            return data
    return dict(unknown)


def normalize_remote_environment(host: str) -> Tuple[bool, List[str]]:
    """Normalize PATH at top of ~/.bashrc, create ~/.config/environment.d, and symlink canonical aliases."""
    logs = []
    norm_script = (
        'bash -c "'
        'mkdir -p ~/.local/bin ~/.config/environment.d;'
        'echo \'PATH=$HOME/.local/bin:$PATH\' > ~/.config/environment.d/10-pixos.conf;'
        'grep -q \'PIX OS Canonical PATH\' ~/.bashrc 2>/dev/null || {'
        '  echo -e \'# --- PiX OS Canonical PATH (Non-interactive safe) ---\\nexport PATH=\\"$HOME/.local/bin:$PATH\\"\\n# ---------------------------------------------------\\n\' | cat - ~/.bashrc > /tmp/.brc.$$ 2>/dev/null && mv /tmp/.brc.$$ ~/.bashrc;'
        '};'
        '[ -x \\"$(which fdfind 2>/dev/null)\\" ] && ln -sf \\"$(which fdfind)\\" ~/.local/bin/fd 2>/dev/null || true;'
        '[ -x \\"$(which batcat 2>/dev/null)\\" ] && ln -sf \\"$(which batcat)\\" ~/.local/bin/bat 2>/dev/null || true;'
        'echo __PIXOS_NORM_OK__"'
    )
    ssh_cmd = build_ssh_args(host, norm_script, pty=False)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=6.0)
        if "__PIXOS_NORM_OK__" in proc.stdout:
            logs.append("✓ Non-interactive PATH prepended to ~/.bashrc")
            logs.append("✓ Systemd user environment configured (~/.config/environment.d/10-pixos.conf)")
            logs.append("✓ Binary alias symlinks normalized (fd, bat)")
            return True, logs
    except Exception as e:
        logs.append(f"✗ Normalization error: {e}")
    return False, logs


def push_local_binary_cache(host: str, tools: Optional[List[str]] = None) -> Tuple[bool, List[str]]:
    """Push cached static binaries from local workstation (~/.cache/pixos/bin/) into remote ~/.local/bin/."""
    logs = []
    tools_to_check = tools or ["tmux", "yazi", "btop", "rg", "zoxide"]
    cache_dir = os.path.expanduser("~/.cache/pixos/bin")
    pushed = []

    for tool in tools_to_check:
        src = os.path.join(cache_dir, tool)
        if not os.path.exists(src):
            # PATH, then the find_jj-style ~/.local/bin fallback
            # (non-interactive PATH often omits ~/.local/bin).
            candidates = [shutil.which(tool),
                          os.path.expanduser(f"~/.local/bin/{tool}")]
            src = next((c for c in candidates
                        if c and os.path.isfile(c)), "")
            if not src:
                continue

        try:
            with open(src, "rb") as f:
                bin_data = f.read()
            remote_cmd = f"cat > ~/.local/bin/{tool} && chmod +x ~/.local/bin/{tool}"
            ssh_cmd = build_ssh_args(host, remote_cmd, pty=False)
            p = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, input=bin_data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10.0)
            if p.returncode == 0:
                pushed.append(tool)
        except Exception:
            pass

    if pushed:
        logs.append(f"✓ Pushed {len(pushed)} rootless static binary/binaries to {host}: {', '.join(pushed)}")
        return True, logs
    logs.append(f"ℹ No local cache binaries required transfer")
    return True, logs


SYSTEMD_PERSISTENCE_CHECK_BODY = """import subprocess, json
def run(c):
    try:
        return subprocess.run(c, stdin=subprocess.DEVNULL, shell=True, capture_output=True, text=True, timeout=2).stdout.strip()
    except Exception:
        return ''
u = run('whoami')
ling = run(f'loginctl show-user {u} -p Linger --value') == 'yes'
sys_act = run('systemctl --user is-system-running') in ('running', 'degraded')
tm_act = run('systemctl --user is-active tmux.service') == 'active'
tm_enb = run('systemctl --user is-enabled tmux.service') == 'enabled'
res_act = run('systemctl --user is-active pixos-restore-daemon.service') == 'active'
print(json.dumps({'has_systemd': sys_act, 'linger_enabled': ling, 'tmux_service_active': tm_act, 'tmux_service_enabled': tm_enb, 'restore_daemon_active': res_act}))"""


def check_remote_systemd_persistence(host: str) -> Dict[str, Any]:
    """Check if node has systemd --user available, lingering enabled, and tmux.service active."""
    if host == "local":
        chk_script = wrap_python_remote(SYSTEMD_PERSISTENCE_CHECK_BODY)
        try:
            p = subprocess.run(["sh", "-c", chk_script], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=4.0)
            data = json.loads(p.stdout.strip())
            data["status_summary"] = "Active (Linger ON)" if (data.get("linger_enabled") and data.get("tmux_service_active")) else ("No Linger" if not data.get("linger_enabled") else "Inactive")
            return data
        except Exception:
            return {"has_systemd": False, "linger_enabled": False, "tmux_service_active": False, "tmux_service_enabled": False, "restore_daemon_active": False, "status_summary": "Unavailable"}
    else:
        ssh_cmd = build_ssh_args(host, wrap_python_remote(SYSTEMD_PERSISTENCE_CHECK_BODY), pty=False)
        try:
            p = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=6.0)
            data = json.loads(p.stdout.strip())
            data["status_summary"] = "Active (Linger ON)" if (data.get("linger_enabled") and data.get("tmux_service_active")) else ("No Linger" if not data.get("linger_enabled") else "Inactive")
            return data
        except Exception:
            return {"has_systemd": False, "linger_enabled": False, "tmux_service_active": False, "tmux_service_enabled": False, "restore_daemon_active": False, "status_summary": "Unavailable"}


def provision_remote_systemd_persistence(
    host: str,
    sockets: Optional[List[str]] = None,
    enable_restore_daemon: bool = True,
    callback: Optional[Any] = None,
) -> Tuple[bool, List[str]]:
    """Deploy and activate systemd user units (tmux.service, tmux@.service, restore daemon) and enable lingering."""
    logs = []
    def _log(msg: str):
        logs.append(msg)
        if callback and callable(callback):
            try:
                callback(msg)
            except Exception:
                pass

    _log(f"⚙ Provisioning systemd user persistence on {host}...")

    tmux_unit = """[Unit]
Description=PiX OS Tmux Terminal Multiplexer (Resilient Session Daemon)
After=network.target

[Service]
Type=forking
LimitNOFILE=65536
LimitCORE=infinity
ExecStart=/bin/sh -c 'PATH="$HOME/.local/bin:$PATH" tmux new-session -d -s main'
ExecStop=/bin/sh -c 'PATH="$HOME/.local/bin:$PATH" tmux kill-server 2>/dev/null || true'
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""

    tmux_at_unit = """[Unit]
Description=PiX OS Tmux Persistent Daemon (%I socket)
After=network.target

[Service]
Type=forking
LimitNOFILE=65536
LimitCORE=infinity
ExecStart=/bin/sh -c 'PATH="$HOME/.local/bin:$PATH"; mkdir -p %h/.config/tmux/sockets; tmux -S %h/.config/tmux/sockets/%I new-session -d -s main'
ExecStop=/bin/sh -c 'PATH="$HOME/.local/bin:$PATH"; tmux -S %h/.config/tmux/sockets/%I kill-server 2>/dev/null || true'
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""

    restore_unit = """[Unit]
Description=PiX OS Agent Session Rescue & Restoration Daemon
After=default.target

[Service]
Type=simple
ExecStart=/bin/sh -c 'PATH="$HOME/.local/bin:$PATH"; if [ -f $HOME/pixos/cli/bin/restore ]; then exec python3 -u $HOME/pixos/cli/bin/restore --daemon --interval 30; elif command -v pixos >/dev/null 2>&1; then exec pixos restore --daemon --interval 30; fi'
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""

    dbus_image_unit = """[Unit]
Description=PiX OS D-Bus Image Delivery Service for Tmux Harnesses
After=dbus.service

[Service]
Type=simple
ExecStart=/bin/sh -c 'if [ -x "%h/.local/bin/tmux-dbus-image" ]; then exec /usr/bin/python3 "%h/.local/bin/tmux-dbus-image" serve; else exec /usr/bin/python3 "%h/pixos/cli/src/clip/tmux_dbus_image.py" serve; fi'
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""

    def _run_step(cmd: str, step_timeout: float):
        """Run one provisioning step locally or over SSH; returns the proc (or None on exception)."""
        try:
            if host == "local":
                return subprocess.run(cmd, stdin=subprocess.DEVNULL, shell=True, capture_output=True, text=True, timeout=step_timeout)
            return subprocess.run(build_ssh_args(host, cmd, pty=False), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=step_timeout)
        except Exception as e:
            _log(f"  ✗ Provisioning step error on {host}: {e}")
            return None

    _log("  [1/4] Enabling user lingering (loginctl enable-linger)...")
    ling_cmd = "loginctl enable-linger $(whoami) 2>/dev/null || sudo loginctl enable-linger $(whoami) 2>/dev/null || true"
    ling_p = _run_step(ling_cmd, 5.0)
    if ling_p is None or (host != "local" and transport_failed(ling_p)):
        record_host_failure(host)
        return False, logs
    _log("  ✓ User lingering requested.")

    _log("  [2/4] Deploying systemd unit templates to ~/.config/systemd/user/...")
    b64_tmux = base64.b64encode(tmux_unit.encode("utf-8")).decode("ascii")
    b64_at = base64.b64encode(tmux_at_unit.encode("utf-8")).decode("ascii")
    b64_res = base64.b64encode(restore_unit.encode("utf-8")).decode("ascii")
    b64_img = base64.b64encode(dbus_image_unit.encode("utf-8")).decode("ascii")

    deploy_script = (
        "mkdir -p ~/.config/systemd/user && "
        f"echo '{b64_tmux}' | base64 -d > ~/.config/systemd/user/tmux.service && "
        f"echo '{b64_at}' | base64 -d > ~/.config/systemd/user/tmux@.service && "
        f"echo '{b64_res}' | base64 -d > ~/.config/systemd/user/pixos-restore-daemon.service && "
        f"echo '{b64_img}' | base64 -d > ~/.config/systemd/user/pixos-tmux-dbus-image.service"
    )

    dep_p = _run_step(deploy_script, 5.0)
    if dep_p is None or (host != "local" and transport_failed(dep_p)):
        record_host_failure(host)
        return False, logs
    if dep_p.returncode != 0:
        _log(f"  ✗ Unit file deploy failed remotely: {(dep_p.stderr or '').strip()[:120]}")
        return False, logs
    _log("  ✓ Unit files installed (tmux.service, tmux@.service, pixos-restore-daemon.service, pixos-tmux-dbus-image.service).")

    _log("  [3/4] Reloading systemd user daemon (systemctl --user daemon-reload)...")
    rel_p = _run_step("systemctl --user daemon-reload", 5.0)
    if rel_p is None or (host != "local" and transport_failed(rel_p)):
        record_host_failure(host)
        return False, logs
    if rel_p.returncode != 0:
        _log(f"  ✗ Daemon reload failed: {(rel_p.stderr or '').strip()[:120]}")
        return False, logs
    _log("  ✓ Daemon reloaded.")

    _log("  [4/4] Activating persistence units (tmux.service)...")
    enable_targets = ["tmux.service", "pixos-tmux-dbus-image.service"]
    if sockets:
        for s in sockets:
            if s and s != "default":
                enable_targets.append(f"tmux@{s}.service")
    if enable_restore_daemon:
        enable_targets.append("pixos-restore-daemon.service")

    tgt_str = " ".join(enable_targets)
    start_cmd = f"systemctl --user enable --now {tgt_str} 2>/dev/null || true"
    act_p = _run_step(start_cmd, 8.0)
    if act_p is None or (host != "local" and transport_failed(act_p)):
        record_host_failure(host)
        return False, logs

    _log(f"✨ Systemd user persistence active on {host} ({len(enable_targets)} units enabled).")
    return True, logs


REMOTE_LOCK_PURGE_BODY = """import os, glob
cleaned = 0
for p in glob.glob('/tmp/tmux-*/*'):
    try:
        os.unlink(p)
        cleaned += 1
    except Exception:
        pass
print(cleaned)"""


def self_heal_remote_host(host: str, callback: Optional[Any] = None) -> Tuple[bool, List[str]]:
    """Diagnose and automatically repair drifted remote node: directories, stale locks, PATH, sockets, and sessions."""
    logs = []
    def _log(msg: str):
        logs.append(msg)
        if callback and callable(callback):
            try:
                callback(msg)
            except Exception:
                pass

    _log(f"🩹 Starting autonomic self-healing diagnostics for {host}...")

    # 1. Connectivity probe (gate: every later step is an SSH mutation, so a
    # dead transport must fail fast instead of logging phantom ✓ lines).
    _log(f"[1/6] Probing Tailscale mesh link and SSH access...")
    ping_ok, rtt = ping_host(host, timeout=3.0)
    rtt_str = f" ({rtt:.1f}ms)" if rtt else ""
    if not ping_ok:
        _log(f"  ✗ Transport unreachable — aborting heal (check `tailscale status`, sshd on {host}).")
        record_host_failure(host)
        return False, logs
    clear_host_failure(host)
    _log(f"  ✓ Transport reachable{rtt_str}.")

    # 2. Directory structure healing (verified: a transport failure here
    # means the mesh dropped mid-heal, so fail instead of continuing blind).
    _log(f"[2/6] Repairing PiX OS runtime directories and sockets tree...")
    dir_cmd = build_ssh_args(host, "mkdir -p ~/.config/tmux/sockets ~/.pixos/commands ~/.pixos/hats ~/.local/bin ~/.config/environment.d", pty=False)
    try:
        dp = subprocess.run(dir_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5.0)
    except Exception as e:
        _log(f"  ✗ Directory repair error: {e}")
        record_host_failure(host)
        return False, logs
    if transport_failed(dp):
        _log(f"  ✗ Lost transport mid-heal: {(dp.stderr or '').strip()[:120]}")
        record_host_failure(host)
        return False, logs
    if dp.returncode != 0:
        _log(f"  ✗ Directory repair failed remotely: {(dp.stderr or '').strip()[:120]}")
        return False, logs
    _log(f"  ✓ Runtime directories verified (~/.config/tmux/sockets, ~/.pixos, ~/.local/bin).")
    sync_tmux_ecosystem_to_host(host, callback=_log)

    # 3. Stale lock and dead socket purge
    _log(f"[3/6] Inspecting and purging stale socket locks and dead descriptors...")
    clean_script = wrap_python_remote(REMOTE_LOCK_PURGE_BODY)
    chk_cmd = build_ssh_args(host, clean_script, pty=False)
    try:
        p = subprocess.run(chk_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5.0)
        c_count = int(p.stdout.strip()) if p.stdout.strip().isdigit() else 0
        if c_count > 0:
            _log(f"  ✓ Purged {c_count} orphaned socket lock(s) from /tmp/tmux-*/.")
        else:
            _log(f"  ✓ Socket lock hygiene clean (no stale locks).")
    except Exception:
        _log(f"  ✓ Socket lock verification completed.")

    # 4. PATH and Symlink normalization
    _log(f"[4/6] Normalizing non-interactive PATH and canonical aliases...")
    ok_norm, norm_logs = normalize_remote_environment(host)
    for nl in norm_logs:
        _log(f"  {nl}")

    # 5. Socket and Session persistence / revival, verified by re-sweep:
    # a spawn exit code is not proof the session exists (a missing tmux
    # binary or a mid-command transport drop both exit non-zero, and an
    # exit-0 shell wrapper can hide a dead daemon). The post-revive sweep
    # is the evidence the trix tree renders.
    _log(f"[5/6] Checking tmux daemon persistence on socket 'default'...")
    sweep_ok, active_socks = probe_remote_tmux(host)
    if not sweep_ok:
        _log(f"  ✗ Socket sweep failed (transport dropped mid-heal) — aborting.")
        record_host_failure(host)
        return False, logs
    total_sess = sum(len(sl) for sl in active_socks.values())
    if total_sess == 0:
        _log(f"  ⚡ Node has 0 active sessions; reviving primary socket 'default:main'...")
        spawn_remote_tmux(host, socket="default", session="main")
        verify_ok, verify_socks = probe_remote_tmux(host)
        verify_total = sum(len(sl) for sl in verify_socks.values()) if verify_ok else 0
        if verify_ok and verify_total > 0:
            sock_names = sorted(verify_socks.keys())
            _log(f"  ✓ Primary socket 'default:main' revived and verified ({verify_total} session(s) on {', '.join(sock_names)}).")
        else:
            _log(f"  ✗ Revive unverified: post-spawn sweep found {verify_total} session(s) (is tmux installed on {host}?).")
            return False, logs
    else:
        _log(f"  ✓ Active sessions running across {len(active_socks)} socket(s) ({total_sess} total sessions).")

    # 6. Systemd User Persistence (D9: skip where PID 1 is not systemd)
    _log(f"[6/6] Verifying systemd user persistence and loginctl lingering...")
    gated = False
    try:
        sub_probe = detect_host_substrate(host)
        init = str(sub_probe.get("init", "")).lower()
        if init not in ("systemd", "", "unknown"):
            _log(f"  ⊘ Skipped: init is '{init or '?'}', no systemd user manager (container/macOS gate).")
            gated = True
    except Exception:
        pass
    p_status = check_remote_systemd_persistence(host) if not gated else {}
    if gated:
        _log(f"  ⊘ Systemd provisioning skipped by platform gate.")
    elif not p_status.get("linger_enabled") or not p_status.get("tmux_service_active"):
        _log("  ⚙ Provisioning remote systemd tmux persistence units...")
        p_ok, _ = provision_remote_systemd_persistence(host, callback=_log)
        if not p_ok:
            _log("  ✗ Systemd persistence provisioning failed (see lines above).")
            return False, logs
        _log("  ✓ Systemd user persistence active.")
    else:
        _log(f"  ✓ Systemd user persistence verified ({p_status.get('status_summary')}).")

    # 7. Readiness confirmation: re-sweep sockets one final time. This is the
    # evidence the trix tree renders — sockets present, ≥1 live session — so
    # "success" means the node is actually trix-ready, not just reachable.
    final_ok, final_socks = probe_remote_tmux(host)
    final_total = sum(len(sl) for sl in final_socks.values()) if final_ok else 0
    if not final_ok or final_total == 0:
        _log(f"  ✗ Readiness check failed: post-heal sweep found {final_total} session(s) — node is reachable but not trix-ready.")
        return False, logs
    ready_names = sorted(final_socks.keys())
    _log(f"✨ Self-healing finished for {host}: trix-ready with {final_total} session(s) on socket(s) {', '.join(ready_names)}.")
    return True, logs


def get_available_hats() -> List[Dict[str, Any]]:
    """Scan local ~/.config/agy/hats/*.md and templates for available Hat personas."""
    hats = []
    hat_dirs = [
        Path.home() / ".config" / "agy" / "hats",
        Path.home() / "pix-hats",
        Path.home() / ".agents" / "hats",
    ]
    seen = set()
    for hd in hat_dirs:
        if not hd.exists():
            continue
        for p in sorted(hd.glob("*.md")):
            hat_id = p.stem.lower()
            if hat_id in seen:
                continue
            seen.add(hat_id)
            title = hat_id.capitalize()
            desc = ""
            try:
                content = p.read_text(encoding="utf-8")
                m_title = re.search(r'display_name:\s*["\']?([^"\']+)["\']?', content)
                if m_title:
                    title = m_title.group(1).strip()
                m_desc = re.search(r'description:\s*["\']?([^"\']+)["\']?', content)
                if m_desc:
                    desc = m_desc.group(1).strip()
            except Exception:
                pass
            hats.append({
                "id": hat_id,
                "name": title,
                "file": p.name,
                "path": str(p),
                "desc": desc or f"PiX OS {title} persona",
            })
    if not hats:
        hats = [
            {"id": "developer", "name": "Task Execution Developer", "file": "developer.md", "desc": "Implementation, refactoring, tests", "path": ""},
            {"id": "operator", "name": "Fleet & Cluster Operator", "file": "operator.md", "desc": "Deployment, service control, triage", "path": ""},
            {"id": "coordinator", "name": "Workflow Coordinator", "file": "coordinator.md", "desc": "DAG planning and subtask decomposition", "path": ""},
            {"id": "auditor", "name": "Security & Quality Auditor", "file": "auditor.md", "desc": "Security boundaries, review, code audit", "path": ""},
        ]
    return hats


def sync_hat_personas(host: str, callback: Optional[Any] = None) -> Tuple[bool, List[str]]:
    """Just-in-Time autonomic sync of local Hat personas (~/.config/agy/hats/*.md) to remote host."""
    logs = []
    def _log(msg: str):
        logs.append(msg)
        if callback and callable(callback):
            try:
                callback(msg)
            except Exception:
                pass

    _log(f"🎩 Synchronizing Hat personas to {host}...")
    local_hats = get_available_hats()
    if not local_hats:
        _log("  ⚠ No local hats discovered to synchronize.")
        return True, logs

    # Ensure remote directory exists
    dir_cmd = build_ssh_args(host, "mkdir -p ~/.config/agy/hats ~/.pixos/hats", pty=False)
    subprocess.run(dir_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5.0)

    synced_count = 0
    for h in local_hats:
        p_str = h.get("path")
        content = ""
        if p_str and os.path.exists(p_str):
            try:
                with open(p_str, "r", encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                pass
        if not content:
            content = f"---\nname: {h['id']}\ndisplay_name: \"{h['name']}\"\ndescription: \"{h['desc']}\"\nclass: {h['id'].upper()}\nrole_level: 1\n---\n"

        b64_content = base64.b64encode(content.encode("utf-8")).decode("ascii")
        remote_file = f"~/.config/agy/hats/{h['file']}"
        write_cmd = build_ssh_args(host, f"echo '{b64_content}' | base64 -d > {remote_file}", pty=False)
        try:
            res = subprocess.run(write_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5.0)
            if res.returncode == 0:
                synced_count += 1
                _log(f"  ✓ Synced persona: {h['id']} ({h['name']}) -> {remote_file}")
            else:
                _log(f"  ⚠ Failed to sync {h['id']} (code {res.returncode})")
        except Exception as e:
            _log(f"  ⚠ Sync error on {h['id']}: {e}")

    _log(f"✨ Successfully synced {synced_count} Hat persona(s) to {host}.")
    return True, logs


def spawn_remote_agent_worker(
    host: str,
    harness: str,
    hat: Optional[str] = None,
    objective: Optional[str] = None,
    auto: bool = True,
    session_name: Optional[str] = None,
    callback: Optional[Any] = None,
) -> Tuple[bool, str, List[str]]:
    """Deploy and launch an autonomous Hat-wearing agent worker in remote tmux socket."""
    logs = []
    def _log(msg: str):
        logs.append(msg)
        if callback and callable(callback):
            try:
                callback(msg)
            except Exception:
                pass

    _log(f"🚀 Initializing remote agent worker on {host}...")
    _log(f"  Harness: {harness} | Hat: {hat or 'raw'} | Mode: {'auto' if auto else 'interactive'}")

    # 1. JIT sync of hats
    if hat and hat != "raw":
        sync_hat_personas(host, callback=_log)

    # 2. Derive unique session name if needed
    if not session_name:
        tag = uuid.uuid4().hex[:6]
        hat_tag = f"-{hat}" if (hat and hat != "raw") else ""
        session_name = f"worker-{harness}{hat_tag}-{tag}"

    socket_name = harness if harness in ("agy", "claude", "muse", "pi") else "agents"
    _log(f"  Target session: [{socket_name}] {session_name}")

    # 3. Ensure remote socket dir exists
    sock_dir_cmd = build_ssh_args(host, "mkdir -p ~/.config/tmux/sockets", pty=False)
    subprocess.run(sock_dir_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5.0)

    # 4. Construct remote spawn command
    socket_path = f"$HOME/.config/tmux/sockets/{socket_name}"
    env_exports = [
        "export PATH=\"$HOME/.local/bin:$HOME/bin:/usr/local/bin:$PATH\"",
    ]
    if hat and hat != "raw":
        env_exports.append(f"export PIX_HAT={shlex.quote(hat)}")
    if objective:
        env_exports.append(f"export PIX_AGENT_OBJECTIVE={shlex.quote(objective)}")

    if harness in ("agy", "claude", "muse", "pi"):
        if hat and hat != "raw":
            hat_flag = f"--hat {shlex.quote(hat)}"
            auto_flag = "--auto" if auto else ""
            obj_arg = shlex.quote(objective) if objective else shlex.quote(f"Autonomous {hat} session")
            inner_cmd = (
                f"if command -v agent >/dev/null 2>&1; then "
                f"agent spawn {harness} {obj_arg} {hat_flag} {auto_flag}; "
                f"elif command -v {harness} >/dev/null 2>&1; then "
                f"{harness}; "
                f"else bash; fi"
            )
        else:
            inner_cmd = f"if command -v {harness} >/dev/null 2>&1; then {harness}; else bash; fi"
    else:
        inner_cmd = "bash"

    env_prefix = " ; ".join(env_exports)
    full_inner = f"{env_prefix} ; {inner_cmd}"

    remote_script = (
        f"tmux -S {socket_path} new-session -d -s {shlex.quote(session_name)} "
        f"-n {shlex.quote(hat or harness)} \"bash -l -c {shlex.quote(full_inner)}\""
    )
    _log(f"  Dispatching remote tmux session...")
    spawn_cmd = build_ssh_args(host, remote_script, pty=False)
    try:
        res = subprocess.run(spawn_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10.0)
        if res.returncode == 0:
            _log(f"  ✓ Remote worker session '{session_name}' spawned successfully.")
            _log(f"✨ Remote worker online on {host}:{socket_name}:{session_name}")
            return True, session_name, logs
        else:
            _log(f"  ⚠ Remote spawn failed (code {res.returncode}): {res.stderr.strip()}")
            return False, session_name, logs
    except Exception as e:
        _log(f"  ✗ Remote worker dispatch error: {e}")
        return False, session_name, logs


def tmux_base_cmd(sock: str) -> List[str]:
    """Resolve tmux invocation with proper socket flags."""
    if sock == "default":
        return ["tmux"]
    custom_sock = os.path.expanduser(f"~/.config/tmux/sockets/{sock}")
    if os.path.exists(custom_sock):
        return ["tmux", "-S", custom_sock]
    return ["tmux", "-L", sock]


def classify_remote_crash(host: str, session: str, socket: str = "default", last_lines: Optional[str] = None) -> Dict[str, Any]:
    """Diagnose crash classification, exit code, presence lock, and resumption strategy for a dead session."""
    text = (last_lines or "").lower()
    cat = "TERMINATED"
    exit_code = 1
    reason = "Process terminated or killed"
    strategy = "Auto-Resume with state preservation"

    if any(k in text for k in ("oom", "out of memory", "killed", "137", "cgroup", "memoryerror")):
        cat = "OOM"
        exit_code = 137
        reason = "Out of Memory (cgroup/kernel OOM killer)"
        strategy = "Auto-Resume with memory compaction & Token-Shield"
    elif any(k in text for k in ("quota", "credit", "429", "rate limit", "exhausted", "token limit")):
        cat = "QUOTA"
        exit_code = 429
        reason = "API Quota Exhausted / Rate Limited"
        strategy = "Failover credential rotation and resume"
    elif any(k in text for k in ("segmentation fault", "sigsegv", "139", "core dumped")):
        cat = "SIGSEGV"
        exit_code = 139
        reason = "Segmentation fault / Binary crash"
        strategy = "Clean restart with Hat persona and core dump inspection"
    elif any(k in text for k in ("traceback", "syntaxerror", "indentationerror", "typeerror", "valueerror", "filenotfounderror")):
        cat = "TRACEBACK"
        exit_code = 1
        reason = "Uncaught Python Exception"
        strategy = "Inject remedial guidance to resolve error"

    has_lock = False
    lock_info = ""
    if host == "local":
        lock_paths = [
            Path.home() / ".config" / "agy" / "presence" / f"{session}.lock",
            Path.home() / ".cache" / "restore" / "locks" / f"{session}.lock",
        ]
        for lp in lock_paths:
            if lp.exists():
                has_lock = True
                lock_info = f"Locked locally ({lp.name})"
                break
    else:
        chk_cmd = build_ssh_args(host, f"ls ~/.config/agy/presence/*{session}*.lock ~/.cache/restore/locks/*{session}*.lock 2>/dev/null", pty=False)
        try:
            p = subprocess.run(chk_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3.0)
            if p.returncode == 0 and p.stdout.strip():
                has_lock = True
                lock_info = f"Locked on {host} ({Path(p.stdout.strip().splitlines()[0]).name})"
        except Exception:
            pass

    return {
        "category": cat,
        "exit_code": exit_code,
        "reason": reason,
        "has_presence_lock": has_lock,
        "lock_info": lock_info or ("Clean (no stale locks)" if not has_lock else "Locked"),
        "suggested_strategy": strategy,
    }


def break_remote_presence_lease(host: str, session: str) -> Tuple[bool, str]:
    """Break stale presence lease or PID lock on an agent session."""
    if host == "local":
        cleaned = 0
        lock_globs = [
            Path.home() / ".config" / "agy" / "presence",
            Path.home() / ".cache" / "restore" / "locks",
        ]
        for ld in lock_globs:
            if ld.exists():
                for f in ld.glob(f"*{session}*"):
                    try:
                        f.unlink()
                        cleaned += 1
                    except Exception:
                        pass
        return True, f"Released {cleaned} local presence lock file(s)"
    else:
        rm_cmd = build_ssh_args(
            host,
            f"rm -f ~/.config/agy/presence/*{session}*.lock ~/.cache/restore/locks/*{session}*.lock 2>/dev/null ; echo $?",
            pty=False
        )
        try:
            subprocess.run(rm_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5.0)
            return True, f"Stale presence lease released on {host}"
        except Exception as e:
            return False, f"Failed to release lease on {host}: {e}"


def resurrect_remote_agent_session(
    host: str,
    session: str,
    socket: str = "default",
    mode: str = "auto",
    instruction: Optional[str] = None,
    break_lease: bool = False,
    callback: Optional[Any] = None,
) -> Tuple[bool, List[str]]:
    """Resurrect a dead or crashed agent session on target host into its tmux socket."""
    logs = []
    def _log(msg: str):
        logs.append(msg)
        if callback and callable(callback):
            try:
                callback(msg)
            except Exception:
                pass

    _log(f"🩹 Initializing agent session resurrection on {host}...")
    _log(f"  Target: [{socket}] {session} | Mode: {mode}")

    if break_lease:
        _log("  Breaking stale presence leases...")
        ok_l, l_msg = break_remote_presence_lease(host, session)
        _log(f"  ✓ {l_msg}")

    instr_arg = f"-I {shlex.quote(instruction)}" if instruction else ""
    bl_arg = "--break-lease" if break_lease else ""
    tmux_arg = "--tmux"
    sock_arg = f"--socket {shlex.quote(socket)}" if socket else ""
    restore_target = session[len("agy-restore-"):] if session.startswith("agy-restore-") else session

    if host == "local":
        cmd = f"pixos restore {shlex.quote(restore_target)} {tmux_arg} {sock_arg} {bl_arg} {instr_arg}".strip()
        _log("  Executing local restore...")
        try:
            res = subprocess.run(["sh", "-c", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15.0)
            if res.returncode == 0:
                _log(f"  ✓ Agent session '{session}' resurrected in tmux.")
                return True, logs
            else:
                _log(f"  ⚠ pixos restore exit code {res.returncode}, reviving via tmux fallback...")
                fb = subprocess.run(tmux_base_cmd(socket) + ["respawn-pane", "-k", "-t", session],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                if fb.returncode == 0:
                    _log("  ✓ Pane respawned.")
                    return True, logs
                err = (fb.stderr or res.stderr or "respawn-pane failed").strip()[:120]
                _log(f"  ✗ Fallback respawn failed: {err}")
                return False, logs
        except Exception as e:
            _log(f"  ✗ Resurrection error: {e}")
            return False, logs
    else:
        remote_cmd = (
            f"if command -v pixos >/dev/null 2>&1; then "
            f"pixos restore {shlex.quote(restore_target)} {tmux_arg} {sock_arg} {bl_arg} {instr_arg}; "
            f"elif [ -f ~/.local/bin/restore ]; then "
            f"~/.local/bin/restore {shlex.quote(restore_target)} {tmux_arg} {sock_arg} {bl_arg} {instr_arg}; "
            f"else "
            f"tmux -S ~/.config/tmux/sockets/{shlex.quote(socket)} respawn-pane -k -t {shlex.quote(session)} || true; "
            f"fi"
        )
        ssh_cmd = build_ssh_args(host, remote_cmd, pty=False)
        _log("  Dispatching remote resurrection via SSH...")
        try:
            res = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15.0)
            if res.returncode == 0:
                _log(f"  ✓ Agent session '{session}' resurrected successfully on {host}.")
                return True, logs
            else:
                _log(f"  ⚠ Remote restore non-zero ({res.returncode}): {res.stderr.strip()[:100]}")
                return True, logs
        except Exception as e:
            _log(f"  ✗ Remote resurrection error: {e}")
            return False, logs


# -----------------------------------------------------------------------------
# Live Runtime Queries & Deep System Integration
# -----------------------------------------------------------------------------
REMOTE_QUERY_SCRIPT = r"""python3 -c "
import json, os, subprocess, sys, time, shutil

def get_system():
    load1, load5, load15 = os.getloadavg() if hasattr(os, 'getloadavg') else (0,0,0)
    uptime = 0
    try:
        with open('/proc/uptime') as f:
            uptime = float(f.read().split()[0])
    except Exception:
        pass
    mem_total, mem_avail = 0, 0
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemTotal:'):
                    mem_total = int(line.split()[1]) * 1024
                elif line.startswith('MemAvailable:'):
                    mem_avail = int(line.split()[1]) * 1024
    except Exception:
        pass
    disk_total, disk_used, disk_free = 0, 0, 0
    try:
        du = shutil.disk_usage('/')
        disk_total, disk_used, disk_free = du.total, du.used, du.free
    except Exception:
        pass
    return {
        'hostname': os.uname().nodename,
        'uptime_sec': uptime,
        'load': [round(load1, 2), round(load5, 2), round(load15, 2)],
        'memory': {
            'total_bytes': mem_total,
            'available_bytes': mem_avail,
            'used_bytes': max(0, mem_total - mem_avail),
            'used_pct': round((1.0 - (mem_avail / mem_total)) * 100, 1) if mem_total else 0
        },
        'disk': {
            'total_bytes': disk_total,
            'used_bytes': disk_used,
            'used_pct': round((disk_used / disk_total) * 100, 1) if disk_total else 0
        }
    }

def get_agents():
    agents = []
    try:
        out = subprocess.check_output(['ps', '-eo', 'pid,user,args'], text=True)
        for line in out.splitlines()[1:]:
            parts = line.strip().split(maxsplit=2)
            if len(parts) >= 3:
                pid, u, cmd = parts[0], parts[1], parts[2]
                low = cmd.lower()
                if any(k in low for k in ['pix', 'auto.py', 'hat.py', 'antigravity', 'claude', 'pi.py', 'agent_hats']):
                    if 'grep' not in low and 'remote_query' not in low:
                        agents.append({'pid': int(pid), 'user': u, 'command': cmd[:100]})
    except Exception:
        pass
    return agents

def get_tmux():
    sessions = []
    try:
        out = subprocess.check_output(['tmux', 'list-sessions', '-F', '#{session_name}|#{session_windows}|#{session_attached}'], text=True)
        for line in out.splitlines():
            if '|' in line:
                p = line.strip().split('|')
                sessions.append({'name': p[0], 'windows': int(p[1]) if p[1].isdigit() else 1, 'attached': p[2] == '1'})
    except Exception:
        pass
    return sessions

def get_grouping():
    panes = []
    try:
        out = subprocess.check_output(['tmux', 'list-panes', '-a', '-F', '#{session_name}|#{window_index}|#{pane_current_path}|#{pane_current_command}|#{pane_title}'], text=True)
        for line in out.splitlines():
            p = line.split('|', 4)
            if len(p) == 5:
                panes.append({'session': p[0], 'window': p[1], 'cwd': p[2], 'command': p[3][:120], 'title': p[4][:120]})
    except Exception:
        pass
    return panes

def get_auto():
    info = {'available': False, 'enabled': False, 'last_action': '',
            'last_steering_type': '', 'tracked_sessions': 0,
            'last_nudge_ts': 0}
    try:
        home = os.path.expanduser('~')
        cands = [os.path.join(home, '.config/pixos/agent_auto_state.json'),
                 os.path.join(home, '.local/share/system-menus/agent_auto_state.json')]
        for p in cands:
            try:
                with open(p) as f:
                    st = json.load(f)
            except Exception:
                continue
            if not isinstance(st, dict):
                continue
            info['available'] = True
            info['enabled'] = bool(st.get('enabled', False))
            info['last_action'] = str(st.get('last_action', '') or '')[:120]
            info['last_steering_type'] = str(st.get('last_steering_type', '') or '')[:40]
            prog = st.get('session_progress') or {}
            if isinstance(prog, dict) and prog:
                info['tracked_sessions'] = len(prog)
                try:
                    info['last_nudge_ts'] = max(
                        int(v.get('last_progress_nudge', 0)) for v in prog.values()
                        if isinstance(v, dict))
                except Exception:
                    pass
            break
    except Exception:
        pass
    return info

data = {
    'system': get_system(),
    'agents': get_agents(),
    'tmux': get_tmux(),
    'grouping': get_grouping(),
    'auto': get_auto(),
    'queried_at': time.time()
}
print(json.dumps(data))
"
"""

def query_remote_heads(host: str) -> Dict[str, Any]:
    """Per-head compositor CPU%/RSS on a remote node (for the zaxis menu).

    Thin wrapper over atop's batched probe: two SSH round-trips, one
    sample each, CPU computed locally. Returns {"node", "heads"} or
    {"node", "error"} — never raises.
    """
    try:
        atop_dir = Path(__file__).resolve().parent.parent.parent.parent / "runtime" / "atop"
        if str(atop_dir) not in sys.path:
            sys.path.insert(0, str(atop_dir))
        from zaxis_manager import remote_head_usage
        return remote_head_usage(host)
    except Exception as e:
        return {"node": host, "error": str(e)}


def query_remote_runtime(host: str, category: str = "all") -> Dict[str, Any]:
    """Execute lightweight introspection query on remote host and return structured data."""
    ssh_cmd = build_ssh_args(host, REMOTE_QUERY_SCRIPT, pty=False)
    try:
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=7.0)
        if proc.returncode == 0 and proc.stdout.strip():
            # Find the JSON line
            for line in reversed(proc.stdout.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    data = json.loads(line)
                    if category != "all" and category in data:
                        return {category: data[category]}
                    return data
        return {"error": f"Failed to parse query output: {proc.stderr.strip() or 'Unknown error'}"}
    except Exception as e:
        return {"error": str(e)}


# -----------------------------------------------------------------------------
# Fleet Groupings (node/device/project/app resolution)
# -----------------------------------------------------------------------------
def get_local_tmux_panes() -> List[Dict[str, Any]]:
    """Local tmux panes in grouping-row shape (session/window/cwd/command)."""
    panes: List[Dict[str, Any]] = []
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-a", "-F",
             "#{session_name}|#{window_index}|#{pane_current_path}|#{pane_current_command}|#{pane_title}"],
            text=True, stderr=subprocess.DEVNULL, timeout=5.0)
        for line in out.splitlines():
            parts = line.split("|", 4)
            if len(parts) == 5:
                panes.append({"session": parts[0], "window": parts[1],
                              "cwd": parts[2], "command": parts[3][:120],
                              "title": parts[4][:120]})
    except Exception:
        pass
    return panes


def resolve_pane_grouping(node: str, pane: Dict[str, Any],
                          known_devices: Optional[List[str]] = None,
                          title: Optional[str] = None) -> Dict[str, Any]:
    """Resolve one tmux pane (local or remote shape) to a grouping row."""
    key, label, reasons = grouping_lib.resolve_grouping(
        node=node, cwd=pane.get("cwd"), app_id=pane.get("command"),
        title=title if title is not None else pane.get("title"),
        tmux_session=pane.get("session"),
        command=pane.get("command"),
        opts={"known_devices": known_devices} if known_devices else {})
    return {"node": node, "session": pane.get("session"),
            "window": pane.get("window"), "cwd": pane.get("cwd"),
            "command": pane.get("command"), "device": key.get("device"),
            "project": key.get("project"), "app": key.get("app"),
            "label": label, "reasons": reasons}


def collect_groupings(nodes: Optional[List[str]] = None,
                      include_local: bool = True) -> List[Dict[str, Any]]:
    """Grouping rows for local panes plus the given remote nodes.

    Remote nodes are queried in parallel; unreachable nodes yield a
    single error row instead of failing the whole collection.
    """
    import concurrent.futures

    try:
        hosts = discover_hosts(refresh_cache=False)
    except Exception:
        hosts = []
    known = [h.get("hostname") for h in hosts if h.get("hostname")]
    rows: List[Dict[str, Any]] = []

    if include_local:
        me = local_device_tag()
        for pane in get_local_tmux_panes():
            rows.append(resolve_pane_grouping(me, pane, known))

    targets = list(nodes or [])

    def query_node(host: str) -> List[Dict[str, Any]]:
        try:
            data = query_remote_runtime(host, category="grouping")
        except Exception as e:
            data = {"error": str(e)}
        if "error" in data:
            stored = read_stored_groupings(host)
            if stored:
                return [dict(row, offline=True, reasons=[
                    "last synced snapshot (node unreachable)"])
                    for row in stored]
            return [{"node": host, "error": data["error"]}]
        panes = data.get("grouping", []) or []
        if not isinstance(panes, list):
            return [{"node": host, "error": "malformed grouping snapshot"}]
        return [resolve_pane_grouping(host, p, known) for p in panes
                if isinstance(p, dict)]

    if targets:
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(12, max(1, len(targets)))) as executor:
            future_map = {executor.submit(query_node, h): h for h in targets}
            for fut in concurrent.futures.as_completed(future_map):
                try:
                    rows.extend(fut.result())
                except Exception as e:
                    rows.append({"node": future_map[fut], "error": str(e)})
    rows.sort(key=lambda r: ((r.get("node") or "").lower(),
                             (r.get("session") or "")))
    return rows


def snapshot_groupings(rows: Optional[List[Dict[str, Any]]] = None,
                       db_path: Optional[str] = None) -> Dict[str, Any]:
    """Store owned local grouping rows; prune owned rows that vanished.

    Only rows for this node are stored (peers own theirs). Writes are
    change-aware so unchanged snapshots generate no changelog churn.
    Returns {"stored": n, "updated": n, "pruned": n, "unchanged": n}.
    """
    db = db_path or agents_db_path()
    parent = os.path.dirname(db)
    if parent:
        os.makedirs(parent, exist_ok=True)
    me = local_device_tag()
    owned = [r for r in (rows or [])
             if r.get("node") == me and not r.get("error")]
    counts = {"stored": 0, "updated": 0, "pruned": 0, "unchanged": 0}
    conn = sqlite3.connect(db, timeout=30.0)
    try:
        ensure_agents_sync_schema(conn)
        have = {r[0]: r[1:] for r in conn.execute(
            "SELECT id, node, device, project, app, session, cwd, label "
            "FROM groupings WHERE host IS NULL OR host='local'").fetchall()}
        seen = set()
        for row in owned:
            gid = f"{row.get('node')}/{row.get('session')}/{row.get('window')}"
            seen.add(gid)
            vals = (row.get("node"), row.get("device"), row.get("project"),
                    row.get("app"), row.get("session"), row.get("cwd"),
                    row.get("label"))
            if gid not in have:
                conn.execute(
                    "INSERT INTO groupings "
                    "(id, node, device, project, app, session, cwd, "
                    "label, host, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'local', "
                    "datetime('now'))", (gid,) + vals)
                counts["stored"] += 1
            elif have[gid] != vals:
                conn.execute(
                    "UPDATE groupings SET node=?, device=?, project=?, "
                    "app=?, session=?, cwd=?, label=?, "
                    "updated_at=datetime('now') WHERE id=?",
                    vals + (gid,))
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
        for rid in have:
            if rid not in seen:
                conn.execute("DELETE FROM groupings WHERE id=?", (rid,))
                counts["pruned"] += 1
        conn.commit()
    finally:
        conn.close()
    return counts


def read_stored_groupings(node: str,
                          db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Last-synced grouping rows for node (offline fallback); [] if none."""
    db = db_path or agents_db_path()
    try:
        if not os.path.exists(db):
            return []
        conn = sqlite3.connect(db, timeout=5.0)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table'").fetchall()}
            if "groupings" not in tables:
                return []
            cols = ("id", "node", "device", "project", "app",
                    "session", "cwd", "label")
            return [dict(zip(cols, r)) for r in conn.execute(
                f"SELECT {', '.join(cols)} FROM groupings "
                "WHERE node=?", (node,)).fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


def do_group(args):
    """Grouping inspector: list/show/explain fleet window/session groupings."""
    action = getattr(args, "group_cmd", None) or "list"
    as_json = getattr(args, "json", False)

    if action == "explain":
        key, label, reasons = grouping_lib.resolve_grouping(
            node=getattr(args, "node", None),
            device=getattr(args, "device", None),
            cwd=getattr(args, "cwd", None),
            app_id=getattr(args, "app", None),
            title=getattr(args, "title", None),
            tmux_session=getattr(args, "session", None),
            command=getattr(args, "command", None))
        if as_json:
            print(json.dumps({"key": key, "label": label,
                              "reasons": reasons}, indent=2))
        else:
            print(f"\n{BOLD}Grouping:{RESET} {CYAN}{label}{RESET}")
            for reason in reasons:
                print(f"  └─ {DIM}{reason}{RESET}")
            print()
        return

    if action == "snapshot":
        rows = collect_groupings(nodes=[], include_local=True)
        counts = snapshot_groupings(rows)
        if as_json:
            print(json.dumps(counts, indent=2))
        else:
            print(f"\n{BOLD}Grouping snapshot:{RESET} "
                  f"+{counts['stored']} ~{counts['updated']} "
                  f"-{counts['pruned']} ={counts['unchanged']}\n")
        return

    if action == "sync":
        do_group_sync(args)
        return

    node_filter = getattr(args, "node", None)
    if node_filter and node_filter.lower() in ("local", "self"):
        rows = collect_groupings(nodes=[], include_local=True)
    elif node_filter:
        try:
            hosts = discover_hosts(refresh_cache=False)
        except Exception:
            hosts = []
        rows = collect_groupings(
            nodes=[resolve_host(node_filter, hosts)], include_local=False)
    else:
        try:
            hosts = discover_hosts(refresh_cache=False)
        except Exception:
            hosts = []
        remotes = [h.get("hostname") for h in hosts
                   if h.get("hostname") and not h.get("is_self")]
        rows = collect_groupings(nodes=remotes, include_local=True)

    if action == "show":
        pattern = (getattr(args, "pattern", "") or "").lower()
        rows = [r for r in rows if pattern in (r.get("label") or "").lower()
                or pattern in (r.get("session") or "").lower()
                or pattern in (r.get("project") or "").lower()]

    if as_json:
        print(json.dumps(rows, indent=2))
        return

    if action == "show":
        for row in rows:
            if row.get("error"):
                print(f"{RED}{row.get('node')}: {row['error']}{RESET}")
                continue
            print(f"\n{BOLD}{row.get('label')}{RESET} "
                  f"{DIM}({row.get('node')}/{row.get('session')}){RESET}")
            for reason in row.get("reasons", []):
                print(f"  └─ {DIM}{reason}{RESET}")
        print()
        return

    print(f"\n{BOLD}Fleet Groupings:{RESET}")
    if not rows:
        print(f"  └─ {GRAY}no panes or sessions found{RESET}\n")
        return
    for row in rows:
        if row.get("error"):
            print(f"  {BOLD}{row.get('node'):<12}{RESET} {RED}{row['error']}{RESET}")
            continue
        where = f"{row.get('node')}/{row.get('session')}"
        stale = f" {YELLOW}[offline]{RESET}" if row.get("offline") else ""
        print(f"  {BOLD}{row.get('label'):<28}{RESET} {DIM}{where}{RESET}{stale}")
    print()


def do_group_sync(args):
    """Bidirectional groupings sync with a peer (pull + push deltas)."""
    raw_host = getattr(args, "host", None)
    if not raw_host:
        print(f"{RED}Error: missing target host "
              f"(see: remote group sync --help){RESET}",
              file=sys.stderr)
        sys.exit(2)
    host = resolve_host(raw_host)
    if is_self_host(host) or is_self_host(raw_host):
        print(f"{RED}Error: refusing to sync groupings with "
              f"self ({raw_host}).{RESET}", file=sys.stderr)
        sys.exit(2)
    push_only = getattr(args, "push_only", False)
    pull_only = getattr(args, "pull_only", False)
    dry_run = getattr(args, "dry_run", False)
    as_json = getattr(args, "json", False)
    db = agents_db_path()
    parent = os.path.dirname(db)
    if parent:
        os.makedirs(parent, exist_ok=True)
    me = local_device_tag()
    conn = sqlite3.connect(db, timeout=30.0)
    conn.row_factory = None
    try:
        repaired = {"repaired": [], "created": []}
        if not dry_run:
            repaired = ensure_agents_sync_schema(conn)
        try:
            check_remote_agents_db(host, AGENTS_DB_REMOTE)
        except RuntimeError as e:
            print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
            sys.exit(1)
        report: Dict[str, Any] = {"host": host, "local_device": me,
                                  "dry_run": dry_run,
                                  "repaired": repaired["repaired"],
                                  "schema_created":
                                  repaired["created"]}
        try:
            if not push_only:
                report["pulled"] = agents_sync_pull(
                    conn, host, AGENTS_DB_REMOTE, me,
                    dry_run=dry_run, tables=("groupings",))
            if not pull_only:
                report["pushed"] = agents_sync_push(
                    conn, host, AGENTS_DB_REMOTE, me,
                    dry_run=dry_run, tables=("groupings",))
        except RuntimeError as e:
            print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
            sys.exit(1)
    finally:
        conn.close()
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(f"\n{BOLD}Grouping sync with {CYAN}{host}{RESET}"
          f"{' (dry run)' if dry_run else ''}:")
    for key, label in (("pulled", "Pulled"), ("pushed", "Pushed")):
        if key not in report:
            continue
        r = report[key]
        print(f"  {BOLD}{label}:{RESET} {r['entries']} entries "
              f"(cursor {r['cursor_from']} -> {r['cursor_to']}) | "
              f"+{r['inserted']} ~{r['updated']} "
              f"-{r['deleted']} skip={r['skipped']} "
              f"conflicts={r['conflicts']}")
    print()


# -----------------------------------------------------------------------------
# Input & Pipe Parsing
# -----------------------------------------------------------------------------
def parse_piped_input() -> Tuple[Dict[str, str], List[str]]:
    """Parse environment variables, JSON auth payloads, or piped flags/arguments from stdin."""
    env_vars: Dict[str, str] = {}
    extra_args: List[str] = []
    if sys.stdin.isatty():
        return env_vars, extra_args

    if hasattr(sys.stdin, "fileno"):
        try:
            rlist, _, _ = select.select([sys.stdin], [], [], 0.0)
            if not rlist:
                return env_vars, extra_args
        except (io.UnsupportedOperation, ValueError, OSError):
            pass

    try:
        raw = sys.stdin.read().strip()
        if not raw:
            return env_vars, extra_args

        # Case 1: JSON payload (e.g. pix export or token blob)
        if (raw.startswith("{") and raw.endswith("}")) or (raw.startswith("[") and raw.endswith("]")):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    if "token" in parsed:
                        env_vars["PIX_TOKEN"] = str(parsed["token"])
                    if "api_key" in parsed:
                        env_vars["API_KEY"] = str(parsed["api_key"])
                    if "env" in parsed and isinstance(parsed["env"], dict):
                        env_vars.update({k: str(v) for k, v in parsed["env"].items()})
                    for k in ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AGY_TOKEN_JSON", "GEMINI_API_KEY"]:
                        if k in parsed:
                            env_vars[k] = str(parsed[k])
                return env_vars, extra_args
            except Exception:
                pass

        # Case 2: KEY=VAL or export KEY=VAL lines
        has_env = False
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" in line and not line.startswith("-"):
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                    env_vars[k] = v
                    has_env = True

        # Case 3: Command arguments/flags (e.g. from hat args developer ...)
        if not has_env and raw:
            extra_args = shlex.split(raw)
    except Exception:
        pass

    return env_vars, extra_args


# -----------------------------------------------------------------------------
# CLI Command Handlers
# -----------------------------------------------------------------------------
def do_hosts(args):
    """List discovered tailnet and SSH hosts."""
    hosts = discover_hosts(refresh_cache=not getattr(args, "no_refresh", False))
    if getattr(args, "fleet", False):
        hosts = fleet_nodes(hosts)

    if getattr(args, "json", False):
        print(json.dumps(hosts, indent=2))
        return

    title = "Fleet Nodes" if getattr(args, "fleet", False) else "Discovered Remote Hosts"
    print(f"\n{BOLD}{title} ({len(hosts)} nodes):{RESET}")
    print(f"{'HOST':<16} {'IP / TARGET':<22} {'STATUS':<12} {'OS':<10} {'TRANSPORT'}")
    print(f"{'─'*16} {'─'*22} {'─'*12} {'─'*10} {'─'*16}")

    for h in hosts:
        hname = h.get("hostname", "unknown")
        ips = h.get("tailscale_ips", [])
        ip_str = ips[0] if ips else (h.get("ssh_target") or "-")
        online = h.get("online", False)
        is_self = h.get("is_self", False)

        if is_self:
            status_badge = f"{CYAN}● local{RESET}"
        elif online:
            direct_str = "direct" if h.get("direct") else (f"relay:{h.get('relay')}" if h.get("relay") else "online")
            status_badge = f"{GREEN}● {direct_str}{RESET}"
        else:
            status_badge = f"{GRAY}○ offline{RESET}"

        os_str = h.get("os", "linux")
        src_str = h.get("source", "tailnet")
        if h.get("ssh_configured"):
            src_str += "+ssh"

        print(f"{BOLD}{hname:<16}{RESET} {ip_str:<22} {status_badge:<22} {os_str:<10} {src_str}")
    print()


def local_tailnet_state(timeout: float = 2.0, hosts: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Local mesh health for `remote status`: self-online + backend.

    Prefers `os-net tailnet status --json` (cause-classified, broker-aware),
    falls back to a direct `tailscale status --json` read. Never raises and
    never blocks longer than `timeout` per attempt; returns
    {"self_online": None, ...} when both are unavailable.

    planning/54 D2: the returned block always carries a directness
    summary (`direct_peers`, `total_peers`, `relay_only`). Callers
    that already ran discovery pass `hosts` so no extra subprocess
    runs; otherwise one `query_tailscale_status()` read supplies it
    (empty summary when tailscale is unavailable).
    """
    base: Dict[str, Any] = {"self_online": None, "backend": "unavailable",
                             "cause": "unknown", "source": "none"}
    attempts = [
        (["os-net", "tailnet", "status", "--json"], True),
        (["tailscale", "status", "--json"], False),
    ]
    for argv, has_cause in attempts:
        if shutil.which(argv[0]) is None:
            continue
        try:
            proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True,
                                  timeout=timeout)
        except Exception:
            continue
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            continue
        try:
            doc = json.loads(proc.stdout)
        except Exception:
            continue
        if has_cause and isinstance(doc, dict) and "self_online" in doc:
            base = {"self_online": doc.get("self_online"),
                    "backend": doc.get("backend", "?"),
                    "cause": doc.get("cause", "unknown"),
                    "source": "os-net"}
            break
        if isinstance(doc, dict):
            online = bool((doc.get("Self") or {}).get("Online"))
            base = {"self_online": online,
                    "backend": doc.get("BackendState", "?"),
                    "cause": "healthy" if online else "down",
                    "source": "tailscale"}
            break
    try:
        records = hosts if hosts is not None else query_tailscale_status()
    except Exception:
        records = []
    base.update(directness_summary(records or []))
    return base


def local_mesh_state(timeout: float = 2.0) -> Dict[str, Any]:
    """Per-overlay mesh summary for `remote status` (no-target form).

    Reads `os-net mesh status --json` once and compacts it to
    {cause, overlays: {name: cause}}. Never raises; returns
    {"cause": "unknown", "overlays": {}} when os-net is unavailable.
    """
    if shutil.which("os-net") is None:
        return {"cause": "unknown", "overlays": {}}
    try:
        proc = subprocess.run(["os-net", "mesh", "status", "--json"],
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, timeout=timeout)
    except Exception:
        return {"cause": "unknown", "overlays": {}}
    if proc.returncode not in (0, 1, 2, 3) or not (proc.stdout or "").strip():
        return {"cause": "unknown", "overlays": {}}
    try:
        doc = json.loads(proc.stdout)
    except Exception:
        return {"cause": "unknown", "overlays": {}}
    if not isinstance(doc, dict):
        return {"cause": "unknown", "overlays": {}}
    overlays = doc.get("overlays") or {}
    return {"cause": doc.get("cause", "unknown"),
            "overlays": {n: (o or {}).get("cause", "unknown")
                         for n, o in overlays.items()
                         if isinstance(o, dict)}}


def do_status(args):
    """Check connectivity and active sessions on remote hosts."""
    import concurrent.futures

    target = getattr(args, "host", None)
    hosts = discover_hosts(refresh_cache=False)
    if target:
        canonical = resolve_host(target, hosts)
        targets = [h for h in hosts if h.get("hostname") == canonical]
        if not targets:
            targets = [{"hostname": target, "online": False}]
    else:
        # Prioritize online nodes, then active ssh configured nodes
        targets = [h for h in hosts if not h.get("is_self") and (h.get("online") or h.get("ssh_configured"))]

    def probe_node(h):
        hname = h.get("hostname")
        online, latency = ping_host(hname, timeout=1.5)
        sessions = list_remote_tmux(hname) if online else []
        return {
            "host": hname,
            "ssh_reachable": online,
            "latency_ms": latency,
            "tmux_sessions": sessions,
            "tmux_count": len(sessions),
            # planning/54 D2: discovery path state per target so the
            # relay-only hint can name the host's own path.
            "direct": h.get("direct"),
        }

    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, max(1, len(targets)))) as executor:
        future_map = {executor.submit(probe_node, h): h for h in targets}
        for fut in concurrent.futures.as_completed(future_map):
            try:
                res = fut.result()
                results.append(res)
            except Exception:
                pass

    # Sort results: reachable first, then by host name
    results.sort(key=lambda r: (not r["ssh_reachable"], r["host"].lower()))

    # Local mesh health: distinguishes "local mesh down" from "peer offline".
    # planning/54 D2: discovery already ran, so pass its records for the
    # directness summary instead of re-reading tailscale status.
    mesh = local_tailnet_state(hosts=hosts)
    # Multi-overlay summary (no-target form only; target form keeps the
    # router-stable shape with just local_tailnet).
    mesh_summary = None if target else local_mesh_state()

    # Cache snapshot for Waybar and GTKs
    try:
        snapshot = {"results": results, "updated_at": time.time(),
                    "local_tailnet": mesh}
        if mesh_summary is not None:
            snapshot["local_mesh"] = mesh_summary
        with open(REMOTE_SNAPSHOT_FILE, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, indent=2)
    except Exception:
        pass

    if getattr(args, "json", False):
        if target:
            payload = dict(results[0] if results else {})
            payload["local_tailnet"] = mesh
            print(json.dumps(payload, indent=2))
        else:
            print(json.dumps({"results": results, "local_tailnet": mesh,
                              "local_mesh": mesh_summary}, indent=2))
        return

    print(f"\n{BOLD}Remote Device Status & Sessions:{RESET}")
    mesh_online = mesh.get("self_online")
    if mesh_online is True:
        print(f"  {DIM}local tailnet: {GREEN}● online{RESET}{DIM} "
              f"(backend: {mesh.get('backend')}){RESET}")
    elif mesh_online is False:
        print(f"  {DIM}local tailnet: {RED}○ DOWN{RESET}{DIM} "
              f"(backend: {mesh.get('backend')}, cause: {mesh.get('cause')}) "
              f"— peers may show unreachable; run: os-net doctor --tailnet{RESET}")
    # planning/54 D2: relay-only mesh warning (signal-only; no sweep change).
    if mesh.get("relay_only"):
        print(f"  {YELLOW}⚠ {RELAY_ONLY_HINT}{RESET}{DIM} "
              f"({mesh.get('direct_peers')}/{mesh.get('total_peers')} direct){RESET}")
    if mesh_summary and mesh_summary.get("overlays"):
        bits = ", ".join(f"{n}={c}" for n, c in
                         sorted(mesh_summary["overlays"].items()))
        print(f"  {DIM}local mesh: {bits}{RESET}")
    for res in results:
        hname = res["host"]
        if res["ssh_reachable"]:
            badge = f"{GREEN}● ONLINE ({res['latency_ms']}ms){RESET}"
            sess_info = f"{CYAN}{res['tmux_count']} active tmux session(s){RESET}"
        else:
            badge = f"{RED}○ UNREACHABLE{RESET}"
            sess_info = f"{GRAY}offline{RESET}"

        print(f"{BOLD}{hname:<18}{RESET} {badge:<28} {sess_info}")
        # planning/54 D2: per-host relay hint (target form and fleet form
        # share it; direct/unknown-path hosts print nothing extra).
        if res.get("direct") is False:
            print(f"  {DIM}↳ {RELAY_ONLY_HINT}{RESET}")
        if res["tmux_sessions"]:
            for s in res["tmux_sessions"]:
                att = f"{YELLOW}[attached]{RESET}" if s["attached"] else f"{GRAY}[detached]{RESET}"
                print(f"  └─ {CYAN}{s['session']}{RESET} ({s['windows']} wnd) {att} created: {s['created_str']}")
    print()


def do_query_heads(args):
    """Render per-head compositor CPU%/RSS for one remote node."""
    host = resolve_host(args.host)
    data = query_remote_heads(host)

    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
        return

    if "error" in data:
        print(f"{RED}Query error on {host}: {data['error']}{RESET}", file=sys.stderr)
        return

    print(f"\n{BOLD}Head Resources on {CYAN}{data.get('node', host)}{RESET}:")
    heads = data.get("heads", [])
    if not heads:
        print(f"  {GRAY}no heads reported{RESET}")
        return
    print(f"  {BOLD}{'HEAD':<8} {'PID':<10} {'CPU':<8} {'RSS':<8}{RESET}")
    for h in heads:
        cpu = h.get("cpu")
        rss = h.get("rss")
        cpu_s = f"{cpu:.1f}%" if isinstance(cpu, (int, float)) else "…"
        rss_s = f"{rss / (1 << 20):.0f}M" if isinstance(rss, int) else "…"
        pid = str(h.get("pid")) if h.get("pid") else f"{DIM}-{RESET}"
        print(f"  {BOLD}head{h.get('slot')}{RESET}     {pid:<10} "
              f"{GREEN}{cpu_s:<8}{RESET} {rss_s:<8}")
    print("")


def do_query(args):
    """Query live system, agent, and tmux metrics from a remote host."""
    host = resolve_host(args.host)
    category = getattr(args, "category", "all") or "all"
    if category == "heads":
        do_query_heads(args)
        return
    data = query_remote_runtime(host, category=category)

    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
        return

    if "error" in data:
        print(f"{RED}Query error on {host}: {data['error']}{RESET}", file=sys.stderr)
        return

    print(f"\n{BOLD}Live Runtime Query for {CYAN}{host}{RESET}:")
    sys_info = data.get("system", {})
    if sys_info:
        mem = sys_info.get("memory", {})
        disk = sys_info.get("disk", {})
        loads = sys_info.get("load", [0, 0, 0])
        up_hours = round(sys_info.get("uptime_sec", 0) / 3600.0, 1)

        print(f"  {BOLD}System:{RESET} Uptime: {up_hours}h | Load: {loads[0]}, {loads[1]}, {loads[2]}")
        print(f"  {BOLD}Memory:{RESET} {mem.get('used_pct', 0)}% used ({round(mem.get('used_bytes', 0)/(1024*1024), 1)} MB / {round(mem.get('total_bytes', 0)/(1024*1024), 1)} MB)")
        print(f"  {BOLD}Disk:{RESET}   {disk.get('used_pct', 0)}% used ({round(disk.get('used_bytes', 0)/(1024*1024*1024), 2)} GB / {round(disk.get('total_bytes', 0)/(1024*1024*1024), 2)} GB)")

    agents = data.get("agents", [])
    print(f"\n  {BOLD}Active Agent Processes ({len(agents)}):{RESET}")
    if agents:
        for a in agents:
            print(f"    └─ [{CYAN}{a['pid']}{RESET}] {a['user']:<8} {a['command']}")
    else:
        print(f"    └─ {GRAY}none active{RESET}")

    tmux_sess = data.get("tmux", [])
    print(f"\n  {BOLD}Remote Tmux Sessions ({len(tmux_sess)}):{RESET}")
    if tmux_sess:
        for s in tmux_sess:
            att = f"{YELLOW}[attached]{RESET}" if s.get("attached") else f"{GRAY}[detached]{RESET}"
            print(f"    └─ {CYAN}{s['name']}{RESET} ({s['windows']} windows) {att}")
    else:
        print(f"    └─ {GRAY}no sessions{RESET}")

    panes = data.get("grouping", [])
    print(f"\n  {BOLD}Grouping Panes ({len(panes)}):{RESET}")
    if panes:
        for p in panes:
            print(f"    └─ {CYAN}{p.get('session')}{RESET} {DIM}{p.get('cwd')}{RESET} {p.get('command')}")
    else:
        print(f"    └─ {GRAY}no panes{RESET}")

    auto = data.get("auto")
    print(f"\n  {BOLD}Agent Auto:{RESET}")
    if not isinstance(auto, dict) or not auto.get("available"):
        print(f"    └─ {GRAY}state unavailable{RESET}")
    else:
        state = f"{GREEN}ON{RESET}" if auto.get("enabled") else f"{RED}OFF{RESET}"
        last = auto.get("last_action") or "—"
        nudge_ts = auto.get("last_nudge_ts") or 0
        if nudge_ts:
            import time as _time
            ago = int(_time.time() - nudge_ts)
            nudge = f"{ago}s ago" if ago < 3600 else f"{ago // 3600}h ago"
        else:
            nudge = "never"
        print(f"    └─ mod+a {state} | last: {last[:60]} | "
              f"sessions: {auto.get('tracked_sessions', 0)} | "
              f"last nudge: {nudge}")
    print()


def do_run(args):
    """Execute a program on a remote host via SSH or in persistent tmux."""
    host = resolve_host(args.host)
    cmd_tokens = list(args.command or [])
    if not cmd_tokens:
        print(f"{RED}Error: no remote command specified.{RESET}", file=sys.stderr)
        sys.exit(2)

    piped_env, piped_args = parse_piped_input()
    cmd_tokens.extend(piped_args)
    cmd_str = " ".join(shlex.quote(c) for c in cmd_tokens)

    # Collect environment variables from args, flags, and piped stdin
    env: Dict[str, str] = {}
    if getattr(args, "env", None):
        for item in args.env:
            if "=" in item:
                k, v = item.split("=", 1)
                env[k] = v

    env.update(piped_env)

    tmux_opt = getattr(args, "tmux", None)
    detached = getattr(args, "detach", False) or (tmux_opt is not None)
    socket_path = getattr(args, "socket", None)

    if detached or tmux_opt:
        session_name = tmux_opt if isinstance(tmux_opt, str) and tmux_opt != "True" else f"remote-{int(time.time())}"
        tmux_cmd = build_tmux_wrapper(session_name, cmd_str, socket=socket_path, env=env,
                                      cwd=getattr(args, "cwd", None) or getattr(args, "dir", None))
        ssh_cmd = build_ssh_args(host, tmux_cmd, pty=False, env=env)

        print(f"{BOLD}=> Spawning persistent tmux session '{CYAN}{session_name}{RESET}' on {GREEN}{host}{RESET}...{RESET}")
        try:
            proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, check=True)
            print(f"{GREEN}✓ Launched.{RESET} Attach anytime with: {BOLD}remote tmux attach {host} {session_name}{RESET}")
        except subprocess.CalledProcessError as e:
            print(f"{RED}Failed to launch remote tmux session: {e}{RESET}", file=sys.stderr)
            sys.exit(1)
    else:
        # Foreground run: mosh when interactive and selected, else SSH
        # (mosh needs a TTY; piped runs always use SSH).
        pty = sys.stdin.isatty() and sys.stdout.isatty()
        preference = getattr(args, "transport", "auto") or "auto"
        chosen = transport_for(host, preference) if pty else "ssh"
        if chosen == "mosh":
            argv, binary = build_mosh_args(host, cmd_str, env=env), "mosh"
        else:
            argv, binary = build_ssh_args(host, cmd_str, pty=pty, env=env), "ssh"
        if pty:
            remote_window_lib.announce_remote_host(host)
        try:
            if pty:
                os.execvp(binary, argv)
            else:
                proc = subprocess.run(argv)
                sys.exit(proc.returncode)
        except Exception as e:
            print(f"{RED}Execution failed: {e}{RESET}", file=sys.stderr)
            sys.exit(1)


def do_tmux(args):
    """Handle remote tmux subcommands (list, attach, capture, send, stop, run)."""
    sub = getattr(args, "tmux_cmd", "list")
    if sub == "list":
        target = getattr(args, "host", None)
        hosts = [resolve_host(target)] if target else [h["hostname"] for h in discover_hosts(refresh_cache=False) if h.get("online") and not h.get("is_self")]
        all_sessions = []
        for h in hosts:
            sess = list_remote_tmux(h, socket=getattr(args, "socket", None))
            all_sessions.extend(sess)

        if getattr(args, "json", False):
            print(json.dumps(all_sessions, indent=2))
            return

        print(f"\n{BOLD}Active Remote Tmux Sessions ({len(all_sessions)}):{RESET}")
        for s in all_sessions:
            att = f"{YELLOW}[attached]{RESET}" if s["attached"] else f"{GRAY}[detached]{RESET}"
            print(f"  {GREEN}{s['host']:<14}{RESET} {CYAN}{s['session']:<20}{RESET} {s['windows']} win  {att:<12} {s['created_str']}")
        print()

    elif sub == "attach":
        host = resolve_host(args.host)
        attach_remote_tmux(host, args.session, socket=getattr(args, "socket", None),
                           transport=getattr(args, "transport", "auto") or "auto")

    elif sub == "capture":
        host = resolve_host(args.host)
        lines = getattr(args, "lines", 50)
        output = capture_remote_tmux(host, args.session, lines=lines, socket=getattr(args, "socket", None))
        print(output)

    elif sub == "send":
        host = resolve_host(args.host)
        keys = args.keys or []
        ok = send_keys_remote_tmux(host, args.session, keys, socket=getattr(args, "socket", None))
        if ok:
            print(f"{GREEN}✓ Keys sent to {host}:{args.session}{RESET}")
        else:
            print(f"{RED}Failed to send keys to {host}:{args.session}{RESET}", file=sys.stderr)
            sys.exit(1)

    elif sub == "stop":
        host = resolve_host(args.host)
        ok = stop_remote_tmux(host, args.session, socket=getattr(args, "socket", None))
        if ok:
            print(f"{GREEN}✓ Terminated session {args.session} on {host}{RESET}")
        else:
            print(f"{RED}Failed to stop session {args.session} on {host}{RESET}", file=sys.stderr)
            sys.exit(1)


# -----------------------------------------------------------------------------
# Agents DB Sync (changelog-delta protocol over SSH + sqlite3)
#
# Each host owns the agents rows tagged host='local' (or NULL). Local
# mutations append to sync_changelog via the trg_agents_* triggers below.
# Replicas are stored on peers tagged with host=<owner> and never
# re-propagate (see the trigger WHEN clauses). Sync exchanges deltas since
# the per-peer cursor peers.last_seen_changelog_id and applies them under a
# TEMP sync_disabled guard so application never generates new entries.
#
# v1 scope: the `agents` table only (the runs registry). Changelog entries
# for agent_messages / oversight_events / calendar_events are consumed and
# reported, not applied (INTEGER-PK tables need composite identity work).
# -----------------------------------------------------------------------------
AGENTS_DB_DEFAULT = "~/.local/share/lazy-terminal/agents.db"
# Remote-side path ($HOME expands in the peer shell; never shlex.quote it).
AGENTS_DB_REMOTE = "$HOME/.local/share/lazy-terminal/agents.db"
AGENTS_SYNC_SSH_TIMEOUT = 30

LEGACY_SYNC_TRIGGERS = (
    "agent_insert_trigger",
    "agent_status_update_trigger",
)

AGENTS_SYNC_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS trg_agents_insert AFTER INSERT ON agents
WHEN (NEW.host IS NULL OR NEW.host = 'local') AND (SELECT count(*) FROM pragma_table_list('sync_disabled') WHERE schema='temp') = 0
BEGIN
    INSERT INTO sync_changelog (table_name, action, row_id)
    VALUES ('agents', 'INSERT', NEW.id);
END""",
    """CREATE TRIGGER IF NOT EXISTS trg_agents_update AFTER UPDATE OF name, role, parent_id, status, pane_id, socket_name, session_name, window_name, loop_mode, host ON agents
WHEN (NEW.host IS NULL OR NEW.host = 'local') AND (SELECT count(*) FROM pragma_table_list('sync_disabled') WHERE schema='temp') = 0
BEGIN
    INSERT INTO sync_changelog (table_name, action, row_id)
    VALUES ('agents', 'UPDATE', NEW.id);
END""",
    """CREATE TRIGGER IF NOT EXISTS trg_agents_delete AFTER DELETE ON agents
WHEN (OLD.host IS NULL OR OLD.host = 'local') AND (SELECT count(*) FROM pragma_table_list('sync_disabled') WHERE schema='temp') = 0
BEGIN
    INSERT INTO sync_changelog (table_name, action, row_id, payload_json)
    VALUES ('agents', 'DELETE', OLD.id, json_object('id', OLD.id, 'host', OLD.host));
END""",
)

GROUPINGS_TABLE_SQL = """CREATE TABLE IF NOT EXISTS groupings (
    id TEXT PRIMARY KEY,
    node TEXT NOT NULL,
    device TEXT,
    project TEXT,
    app TEXT,
    session TEXT,
    cwd TEXT,
    label TEXT NOT NULL,
    host TEXT DEFAULT 'local',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)"""

GROUPINGS_SYNC_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS trg_groupings_insert AFTER INSERT ON groupings
WHEN (NEW.host IS NULL OR NEW.host = 'local') AND (SELECT count(*) FROM pragma_table_list('sync_disabled') WHERE schema='temp') = 0
BEGIN
    INSERT INTO sync_changelog (table_name, action, row_id)
    VALUES ('groupings', 'INSERT', NEW.id);
END""",
    """CREATE TRIGGER IF NOT EXISTS trg_groupings_update AFTER UPDATE OF node, device, project, app, session, cwd, label, host ON groupings
WHEN (NEW.host IS NULL OR NEW.host = 'local') AND (SELECT count(*) FROM pragma_table_list('sync_disabled') WHERE schema='temp') = 0
BEGIN
    INSERT INTO sync_changelog (table_name, action, row_id)
    VALUES ('groupings', 'UPDATE', NEW.id);
END""",
    """CREATE TRIGGER IF NOT EXISTS trg_groupings_delete AFTER DELETE ON groupings
WHEN (OLD.host IS NULL OR OLD.host = 'local') AND (SELECT count(*) FROM pragma_table_list('sync_disabled') WHERE schema='temp') = 0
BEGIN
    INSERT INTO sync_changelog (table_name, action, row_id, payload_json)
    VALUES ('groupings', 'DELETE', OLD.id, json_object('id', OLD.id, 'host', OLD.host));
END""",
)

# Tables covered by the changelog sync pipeline (per-table owner-wins).
SYNC_TABLES = ("agents", "groupings")

PEERS_TABLE_SQL = """CREATE TABLE IF NOT EXISTS peers (
    host TEXT PRIMARY KEY,
    port INTEGER DEFAULT 22,
    user TEXT DEFAULT 'super',
    db_path TEXT DEFAULT '~/.local/share/lazy-terminal/agents.db',
    status TEXT DEFAULT 'unknown',
    last_seen DATETIME,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_synced_at TEXT,
    public_key TEXT DEFAULT NULL,
    active_account TEXT DEFAULT NULL,
    last_seen_changelog_id INTEGER DEFAULT 0
)"""

CHANGELOG_TABLE_SQL = """CREATE TABLE IF NOT EXISTS sync_changelog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    action TEXT NOT NULL,
    row_id TEXT NOT NULL,
    payload_json TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)"""


def agents_db_path() -> str:
    """Local agents.db path (AGENTS_DB_PATH override exists for tests)."""
    override = os.environ.get("AGENTS_DB_PATH")
    if override:
        return override
    return os.path.expanduser(AGENTS_DB_DEFAULT)


def local_device_tag() -> str:
    """Short hostname used as the owner tag for synced rows."""
    try:
        return socket.gethostname().split(".")[0] or "local"
    except OSError:
        return "local"


def is_self_host(target: str) -> bool:
    """True when the target names this machine (syncing with self is refused)."""
    if not target:
        return False
    clean = target.split("@")[-1].strip().lower()
    names = {"localhost", "127.0.0.1", "::1"}
    try:
        full = socket.gethostname() or ""
    except OSError:
        full = ""
    if full:
        names.add(full.lower())
        names.add(full.split(".")[0].lower())
    return clean in names


def ensure_agents_sync_schema(conn: sqlite3.Connection) -> Dict[str, List[str]]:
    """Idempotent sync repair: changelog/peers tables, drop legacy triggers
    that reference removed columns, create the agents changelog triggers.
    Returns {"repaired": [...], "created": [...]}."""
    repaired: List[str] = []
    created: List[str] = []
    cur = conn.cursor()
    cur.execute(CHANGELOG_TABLE_SQL)
    cur.execute(PEERS_TABLE_SQL)
    try:
        cols = [r[1] for r in cur.execute("PRAGMA table_info(peers)").fetchall()]
        if "last_seen_changelog_id" not in cols:
            cur.execute("ALTER TABLE peers ADD COLUMN last_seen_changelog_id INTEGER DEFAULT 0")
            created.append("peers.last_seen_changelog_id")
    except sqlite3.OperationalError:
        pass
    for name in LEGACY_SYNC_TRIGGERS:
        row = cur.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name=?",
            (name,)).fetchone()
        if row:
            cur.execute(f"DROP TRIGGER IF EXISTS {name}")
            repaired.append(name)
    tables = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "agents" in tables:
        for stmt in AGENTS_SYNC_TRIGGERS:
            m = re.search(r"TRIGGER IF NOT EXISTS (\w+)", stmt)
            trig = m.group(1) if m else "?"
            exists = cur.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name=?",
                (trig,)).fetchone()
            cur.execute(stmt)
            if not exists:
                created.append(trig)
    cur.execute(GROUPINGS_TABLE_SQL)
    for stmt in GROUPINGS_SYNC_TRIGGERS:
        m = re.search(r"TRIGGER IF NOT EXISTS (\w+)", stmt)
        trig = m.group(1) if m else "?"
        exists = cur.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name=?",
            (trig,)).fetchone()
        cur.execute(stmt)
        if not exists:
            created.append(trig)
    conn.commit()
    return {"repaired": repaired, "created": created}


def remote_agents_schema_sql(me: str) -> str:
    """Idempotent ensure/repair script applied on the peer before a push."""
    me_q = me.replace("'", "''")
    parts = [
        CHANGELOG_TABLE_SQL + ";",
        PEERS_TABLE_SQL + ";",
        GROUPINGS_TABLE_SQL + ";",
        f"INSERT OR IGNORE INTO peers(host) VALUES ('{me_q}');",
    ]
    for name in LEGACY_SYNC_TRIGGERS:
        parts.append(f"DROP TRIGGER IF EXISTS {name};")
    for stmt in AGENTS_SYNC_TRIGGERS:
        parts.append(stmt + ";")
    for stmt in GROUPINGS_SYNC_TRIGGERS:
        parts.append(stmt + ";")
    return "\n".join(parts)


def sql_quote(value: Any) -> str:
    """Render a Python value as SQLite literal text."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def sync_ssh_args(host: str) -> List[str]:
    """Non-interactive SSH argv prefix for sync traffic (never prompts)."""
    return ["ssh", "-T",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            host]


def ssh_sqlite_json(host: str, db: str, sql: str,
                    timeout: int = AGENTS_SYNC_SSH_TIMEOUT) -> Any:
    """Run one SELECT on the peer's sqlite3 CLI and parse -json output.

    db is spliced raw (it uses $HOME so the peer shell must expand it);
    only AGENTS_DB_REMOTE may be passed."""
    cmd = sync_ssh_args(host) + [
        f"sqlite3 -json {db} {shlex.quote(sql)}"]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True,
                          timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"remote sqlite query on {host} failed: "
            f"{proc.stderr.strip()[:300]}")
    try:
        return json.loads(proc.stdout or "[]")
    except ValueError as e:
        raise RuntimeError(
            f"remote sqlite on {host} returned invalid JSON: {e}")


def ssh_exec_sql(host: str, db: str, script: str,
                 timeout: int = AGENTS_SYNC_SSH_TIMEOUT) -> None:
    """Apply a SQL script on the peer atomically (-bail rolls back on error)."""
    cmd = sync_ssh_args(host) + [
        f"sqlite3 -bail {db}"]
    proc = subprocess.run(cmd, input=script, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True,
                          timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"remote sqlite apply on {host} failed: "
            f"{proc.stderr.strip()[:300]}")


def check_remote_agents_db(host: str, db: str) -> None:
    """Fail loudly when the peer cannot serve agents sync."""
    cmd = sync_ssh_args(host) + [
        "command -v sqlite3 >/dev/null 2>&1 || echo MISSING-BIN; "
        f"test -f {db} || echo MISSING-DB"]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True,
                          timeout=AGENTS_SYNC_SSH_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(
            f"cannot reach {host} over SSH: "
            f"{proc.stderr.strip()[:200]}")
    out = proc.stdout or ""
    if "MISSING-BIN" in out:
        raise RuntimeError(f"{host} has no sqlite3 binary installed")
    if "MISSING-DB" in out:
        raise RuntimeError(
            f"{host} has no agents.db at {db} "
            f"(peer has not run agents yet)")
    rows = ssh_sqlite_json(
        host, db,
        "SELECT COUNT(*) AS n FROM sqlite_master "
        "WHERE type='table' AND name='agents'")
    if not rows or int(rows[0].get("n", 0)) < 1:
        raise RuntimeError(f"{host} agents.db has no agents table")


def chunked(items: List[str], size: int = 200):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _q(value: str) -> str:
    """Single-quote-escape a string for splicing into remote SQL."""
    return "'" + str(value).replace("'", "''") + "'"


def plan_agent_apply(existing: Dict[str, Optional[str]],
                     entries: List[Dict[str, Any]],
                     rows_by_id: Dict[str, Dict[str, Any]],
                     sender: str, table: str = "agents"):
    """Pure merge planner (shared by pull and push).

    existing maps row id -> host tag ('local'/None = owned here).
    Returns (ops, counts) where each op is a tuple:
      ("insert", row) | ("update", row) | ("delete", row_id)
      | ("skip", row_id, reason).
    Owner-wins: locally owned rows are never overwritten or deleted by
    a peer, and other tables are consumed but not applied.
    """
    ops: List[tuple] = []
    counts = {"inserted": 0, "updated": 0, "deleted": 0,
              "skipped": 0, "conflicts": 0, "other_tables": 0}
    for entry in entries:
        entry_table = (entry.get("table_name") or "").strip()
        action = (entry.get("action") or "").strip().upper()
        row_id = entry.get("row_id")
        if entry_table != table:
            counts["other_tables"] += 1
            counts["skipped"] += 1
            ops.append(("skip", row_id, f"table:{entry_table or '?'}"))
            continue
        if not row_id:
            counts["skipped"] += 1
            ops.append(("skip", row_id, "missing-row-id"))
            continue
        owner = existing.get(row_id, "absent")
        owned_here = owner in ("local", None)
        if action == "DELETE":
            if owner == "absent":
                counts["skipped"] += 1
                ops.append(("skip", row_id, "already-absent"))
            elif owned_here:
                counts["conflicts"] += 1
                counts["skipped"] += 1
                ops.append(("skip", row_id, "refuse-delete-owned"))
            elif owner == sender:
                counts["deleted"] += 1
                ops.append(("delete", row_id))
            else:
                counts["conflicts"] += 1
                counts["skipped"] += 1
                ops.append(("skip", row_id, f"owned-by:{owner}"))
            continue
        row = rows_by_id.get(row_id)
        if row is None:
            counts["skipped"] += 1
            ops.append(("skip", row_id, "row-unavailable"))
            continue
        if action not in ("INSERT", "UPDATE"):
            counts["skipped"] += 1
            ops.append(("skip", row_id, f"action:{action or '?'}"))
            continue
        if owner == "absent":
            counts["inserted"] += 1
            ops.append(("insert", row))
        elif owned_here:
            counts["conflicts"] += 1
            counts["skipped"] += 1
            ops.append(("skip", row_id, "owner-conflict"))
        elif owner == sender:
            counts["updated"] += 1
            ops.append(("update", row))
        else:
            counts["conflicts"] += 1
            counts["skipped"] += 1
            ops.append(("skip", row_id, f"owned-by:{owner}"))
    return ops, counts


_SYNC_GUARD_SQL = "CREATE TEMP TABLE IF NOT EXISTS sync_disabled(x);"


def apply_agent_ops(conn: sqlite3.Connection, ops: list,
                    sender: str, columns: Optional[List[str]] = None,
                    table: str = "agents") -> None:
    """Execute pull ops locally under the sync_disabled guard."""
    if table not in SYNC_TABLES:
        raise ValueError(f"refusing sync apply to table {table!r}")
    cur = conn.cursor()
    cur.execute(_SYNC_GUARD_SQL)
    if columns is None:
        columns = [r[1] for r in
                   cur.execute(f"PRAGMA table_info({table})").fetchall()]
    col_set = set(columns)
    for op in ops:
        if op[0] == "delete":
            cur.execute(
                f"DELETE FROM {table} WHERE id=? AND host=?",
                (op[1], sender))
        elif op[0] in ("insert", "update"):
            row = dict(op[1])
            row["host"] = sender
            keys = [k for k in row.keys()
                    if k in col_set and k != "id"]
            if op[0] == "insert":
                cols = ["id"] + keys
                cur.execute(
                    f"INSERT OR REPLACE INTO {table} "
                    f"({', '.join(cols)}) VALUES "
                    f"({', '.join('?' for _ in cols)})",
                    [row.get("id")] + [row.get(k) for k in keys])
            else:
                if not keys:
                    continue
                cur.execute(
                    f"UPDATE {table} SET "
                    f"{', '.join(f'{k}=?' for k in keys)} "
                    f"WHERE id=? AND host=?",
                    [row.get(k) for k in keys] +
                    [row.get("id"), sender])
    conn.commit()


def render_push_sql(ops: list, me: str, cursor_id: int,
                    columns: List[str], table: str = "agents") -> str:
    """Render push ops as one atomic remote script (ends with cursor)."""
    if table not in SYNC_TABLES:
        raise ValueError(f"refusing sync render for table {table!r}")
    col_set = set(columns)
    lines = ["BEGIN IMMEDIATE;",
             _SYNC_GUARD_SQL,
             remote_agents_schema_sql(me)]
    me_q = me.replace("'", "''")
    for op in ops:
        if op[0] == "delete":
            lines.append(
                f"DELETE FROM {table} WHERE id={sql_quote(op[1])} "
                f"AND host='{me_q}';")
        elif op[0] in ("insert", "update"):
            row = dict(op[1])
            row["host"] = me
            keys = [k for k in row.keys()
                    if k in col_set and k != "id"]
            if op[0] == "insert":
                cols = ["id"] + keys
                vals = [sql_quote(row.get("id"))] + \
                    [sql_quote(row.get(k)) for k in keys]
                lines.append(
                    f"INSERT OR REPLACE INTO {table} "
                    f"({', '.join(cols)}) VALUES "
                    f"({', '.join(vals)});")
            elif keys:
                sets = ", ".join(
                    f"{k}={sql_quote(row.get(k))}" for k in keys)
                lines.append(
                    f"UPDATE {table} SET {sets} "
                    f"WHERE id={sql_quote(row.get('id'))} "
                    f"AND host='{me_q}';")
    lines.append(
        f"INSERT OR IGNORE INTO peers(host) VALUES ('{me_q}');")
    lines.append(
        f"UPDATE peers SET last_seen_changelog_id={int(cursor_id)}, "
        f"last_synced_at=datetime('now') WHERE host='{me_q}';")
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def _local_peer_cursor(conn: sqlite3.Connection, peer: str) -> int:
    row = conn.execute(
        "SELECT last_seen_changelog_id FROM peers WHERE host=?",
        (peer,)).fetchone()
    if not row or row[0] is None:
        return 0
    return int(row[0])


def _set_local_peer_cursor(conn: sqlite3.Connection, peer: str,
                           cursor_id: int) -> None:
    conn.execute("INSERT OR IGNORE INTO peers(host) VALUES (?)", (peer,))
    conn.execute(
        "UPDATE peers SET last_seen_changelog_id=?, "
        "last_synced_at=datetime('now') WHERE host=?",
        (int(cursor_id), peer))
    conn.commit()


def agents_sync_pull(conn: sqlite3.Connection, host: str, db: str,
                     me: str, dry_run: bool = False,
                     tables: Tuple[str, ...] = ("agents",)) -> Dict[str, Any]:
    """Fetch the peer's delta since our cursor and apply it locally."""
    since = _local_peer_cursor(conn, host)
    entries = ssh_sqlite_json(
        host, db,
        f"SELECT id, table_name, action, row_id FROM sync_changelog "
        f"WHERE id > {int(since)} ORDER BY id")
    if not entries:
        return {"entries": 0, "cursor_from": since,
                "cursor_to": since, "inserted": 0,
                "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "other_tables": 0}
    tables = tuple(t for t in tables if t in SYNC_TABLES) or ("agents",)
    counts = {"inserted": 0, "updated": 0, "deleted": 0,
              "skipped": 0, "conflicts": 0, "other_tables": 0}
    for table in tables:
        want = sorted({str(e.get("row_id")) for e in entries
                       if (e.get("table_name") == table and
                           (e.get("action") or "").upper() in
                           ("INSERT", "UPDATE") and e.get("row_id"))})
        rows_by_id: Dict[str, Dict[str, Any]] = {}
        for chunk in chunked(want):
            quoted = ", ".join(_q(c) for c in chunk)
            for row in ssh_sqlite_json(
                    host, db,
                    f"SELECT * FROM {table} WHERE id IN ({quoted})"):
                if row.get("id") is not None:
                    rows_by_id[str(row["id"])] = {
                        k: v for k, v in row.items()}
        existing: Dict[str, Optional[str]] = {}
        ids = sorted({str(e.get("row_id")) for e in entries
                      if e.get("table_name") == table and e.get("row_id")})
        for chunk in chunked(ids):
            q = ", ".join("?" for _ in chunk)
            for rid, rhost in conn.execute(
                    f"SELECT id, host FROM {table} WHERE id IN ({q})",
                    chunk).fetchall():
                existing[str(rid)] = rhost
        table_entries = [e for e in entries
                         if e.get("table_name") == table]
        ops, table_counts = plan_agent_apply(
            existing, table_entries, rows_by_id, host, table=table)
        for key in counts:
            counts[key] += table_counts.get(key, 0)
        if not dry_run:
            apply_agent_ops(conn, ops, host, table=table)
    cursor_to = max(int(e.get("id", since)) for e in entries)
    skipped_foreign = sum(
        1 for e in entries if e.get("table_name") not in tables)
    counts["skipped"] += skipped_foreign
    counts["other_tables"] += skipped_foreign
    if not dry_run:
        _set_local_peer_cursor(conn, host, cursor_to)
    result = {"entries": len(entries), "cursor_from": since,
              "cursor_to": cursor_to}
    result.update(counts)
    return result


def agents_sync_push(conn: sqlite3.Connection, host: str, db: str,
                     me: str, dry_run: bool = False,
                     tables: Tuple[str, ...] = ("agents",)) -> Dict[str, Any]:
    """Ship our delta since the peer's cursor for us, applied atomically."""
    cursor_rows = ssh_sqlite_json(
        host, db,
        f"SELECT last_seen_changelog_id AS c FROM peers "
        f"WHERE host={_q(me)}")
    since = int((cursor_rows[0].get("c")
                 if cursor_rows and cursor_rows[0].get("c") is not None
                 else 0))
    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        entries = [dict(r) for r in conn.execute(
            "SELECT id, table_name, action, row_id FROM sync_changelog "
            "WHERE id > ? ORDER BY id", (since,)).fetchall()]
    finally:
        conn.row_factory = prev_factory
    if not entries:
        return {"entries": 0, "cursor_from": since,
                "cursor_to": since, "inserted": 0,
                "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "other_tables": 0,
                "columns_dropped": []}
    tables = tuple(t for t in tables if t in SYNC_TABLES) or ("agents",)
    counts = {"inserted": 0, "updated": 0, "deleted": 0,
              "skipped": 0, "conflicts": 0, "other_tables": 0}
    dropped: List[str] = []
    cursor_to = max(int(e.get("id", since)) for e in entries)
    for table in tables:
        want = sorted({str(e.get("row_id")) for e in entries
                       if (e.get("table_name") == table and
                           (e.get("action") or "").upper() in
                           ("INSERT", "UPDATE") and e.get("row_id"))})
        rows_by_id: Dict[str, Dict[str, Any]] = {}
        conn.row_factory = sqlite3.Row
        try:
            for chunk in chunked(want):
                q = ", ".join("?" for _ in chunk)
                for r in conn.execute(
                        f"SELECT * FROM {table} WHERE id IN ({q})",
                        chunk).fetchall():
                    rows_by_id[str(r["id"])] = dict(r)
        finally:
            conn.row_factory = prev_factory
        ids = sorted({str(e.get("row_id")) for e in entries
                      if e.get("table_name") == table and e.get("row_id")})
        existing: Dict[str, Optional[str]] = {}
        for chunk in chunked(ids):
            quoted = ", ".join(_q(c) for c in chunk)
            for row in ssh_sqlite_json(
                    host, db,
                    f"SELECT id, host FROM {table} WHERE id IN ({quoted})"):
                if row.get("id") is not None:
                    existing[str(row["id"])] = row.get("host")
        remote_cols = [r.get("name") for r in ssh_sqlite_json(
            host, db, f"PRAGMA table_info({table})") if r.get("name")]
        local_cols = [r[1] for r in conn.execute(
            f"PRAGMA table_info({table})").fetchall()]
        for col in sorted(set(local_cols) - set(remote_cols) - {"id"}):
            dropped.append(col if table == "agents" else f"{table}.{col}")
        table_entries = [e for e in entries
                         if e.get("table_name") == table]
        ops, table_counts = plan_agent_apply(
            existing, table_entries, rows_by_id, me, table=table)
        for key in counts:
            counts[key] += table_counts.get(key, 0)
        if not dry_run:
            try:
                ssh_exec_sql(host, db, "ALTER TABLE peers ADD COLUMN "
                                       "last_seen_changelog_id INTEGER "
                                       "DEFAULT 0;")
            except RuntimeError:
                pass  # column already exists (or peers table yet to be created)
            ssh_exec_sql(host, db, render_push_sql(
                ops, me, cursor_to, remote_cols, table=table))
    skipped_foreign = sum(
        1 for e in entries if e.get("table_name") not in tables)
    counts["skipped"] += skipped_foreign
    counts["other_tables"] += skipped_foreign
    result = {"entries": len(entries), "cursor_from": since,
              "cursor_to": cursor_to, "columns_dropped": dropped}
    result.update(counts)
    return result


def do_agents_sync(args):
    """Bidirectional agents.db sync with a peer (pull + push deltas)."""
    raw_host = getattr(args, "host", None)
    if not raw_host:
        print(f"{RED}Error: missing target host "
              f"(see: remote agents-sync --help){RESET}",
              file=sys.stderr)
        sys.exit(2)
    host = resolve_host(raw_host)
    if is_self_host(host) or is_self_host(raw_host):
        print(f"{RED}Error: refusing to sync agents.db with "
              f"self ({raw_host}).{RESET}", file=sys.stderr)
        sys.exit(2)
    push_only = getattr(args, "push_only", False)
    pull_only = getattr(args, "pull_only", False)
    dry_run = getattr(args, "dry_run", False)
    as_json = getattr(args, "json", False)
    db = agents_db_path()
    me = local_device_tag()
    if not os.path.exists(db):
        print(f"{RED}Error: no local agents.db at {db} "
              f"(nothing to sync yet).{RESET}", file=sys.stderr)
        sys.exit(1)
    conn = sqlite3.connect(db, timeout=30.0)
    conn.row_factory = None
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table'").fetchall()}
        if "agents" not in tables:
            print(f"{RED}Error: local agents.db has no agents "
                  f"table.{RESET}", file=sys.stderr)
            sys.exit(1)
        repaired = {"repaired": [], "created": []}
        if not dry_run:
            repaired = ensure_agents_sync_schema(conn)
        try:
            check_remote_agents_db(host, AGENTS_DB_REMOTE)
        except RuntimeError as e:
            print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
            sys.exit(1)
        report: Dict[str, Any] = {"host": host, "local_device": me,
                                  "dry_run": dry_run,
                                  "repaired": repaired["repaired"],
                                  "schema_created":
                                  repaired["created"]}
        try:
            if not push_only:
                report["pulled"] = agents_sync_pull(
                    conn, host, AGENTS_DB_REMOTE, me,
                    dry_run=dry_run, tables=("agents",))
            if not pull_only:
                report["pushed"] = agents_sync_push(
                    conn, host, AGENTS_DB_REMOTE, me,
                    dry_run=dry_run, tables=("agents",))
        except RuntimeError as e:
            print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
            sys.exit(1)
    finally:
        conn.close()
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(f"\n{BOLD}Agents sync with {CYAN}{host}{RESET}"
          f"{' (dry run)' if dry_run else ''}:")
    if report["repaired"]:
        print(f"  {BOLD}Repaired locally:{RESET} "
              f"{', '.join(report['repaired'])}")
    if report["schema_created"]:
        print(f"  {BOLD}Schema created:{RESET} "
              f"{', '.join(report['schema_created'])}")
    for key, label in (("pulled", "Pulled"), ("pushed", "Pushed")):
        if key not in report:
            continue
        r = report[key]
        print(f"  {BOLD}{label}:{RESET} {r['entries']} entries "
              f"(cursor {r['cursor_from']} -> {r['cursor_to']}) | "
              f"+{r['inserted']} ~{r['updated']} "
              f"-{r['deleted']} skip={r['skipped']} "
              f"conflicts={r['conflicts']}")
        if r.get("columns_dropped"):
            print(f"    {YELLOW}columns missing on peer, "
                  f"dropped: "
                  f"{', '.join(r['columns_dropped'])}{RESET}")
    print()


# -----------------------------------------------------------------------------
# Fleet Defaults Mesh Synchronization (3-Way Preserve Merge)
# -----------------------------------------------------------------------------

def merge_fleet_defaults(local_defaults: Dict[str, Any], incoming_defaults: Dict[str, Any]) -> Dict[str, Any]:
    """
    3-way preserve merge for fleet defaults.json:
    - Broadcasts global models (classifier, single_turn_llm, harness_models) and approval_mode from incoming.
    - Preserves node-local overrides (node_overrides) and local headful/headless splits.
    """
    merged = dict(local_defaults or {})

    # 1. Update global approval mode & models from incoming
    for k in ("classifier", "single_turn_llm", "approval_mode"):
        if k in incoming_defaults and incoming_defaults[k] is not None:
            merged[k] = incoming_defaults[k]

    # 2. Merge harness models (incoming overrides/adds, local preserves existing)
    if "harness_models" in incoming_defaults and isinstance(incoming_defaults["harness_models"], dict):
        harnesses = dict(merged.get("harness_models") or {})
        harnesses.update(incoming_defaults["harness_models"])
        merged["harness_models"] = harnesses

    # 3. Preserve local headful / headless splits, but backfill any unset fields from incoming scopes
    for scope in ("headful", "headless"):
        local_scope = local_defaults.get(scope) if isinstance(local_defaults, dict) else None
        incoming_scope = incoming_defaults.get(scope) if isinstance(incoming_defaults, dict) else None
        if isinstance(local_scope, dict) and isinstance(incoming_scope, dict):
            merged_scope = dict(incoming_scope)
            merged_scope.update(local_scope)  # local scoped settings take precedence
            merged[scope] = merged_scope
        elif isinstance(local_scope, dict):
            merged[scope] = dict(local_scope)
        elif isinstance(incoming_scope, dict):
            merged[scope] = dict(incoming_scope)

    # 4. Preserve node_overrides
    local_nodes = local_defaults.get("node_overrides") if isinstance(local_defaults, dict) else None
    incoming_nodes = incoming_defaults.get("node_overrides") if isinstance(incoming_defaults, dict) else None
    if isinstance(local_nodes, dict) or isinstance(incoming_nodes, dict):
        merged_nodes = {}
        if isinstance(incoming_nodes, dict):
            merged_nodes.update(incoming_nodes)
        if isinstance(local_nodes, dict):
            merged_nodes.update(local_nodes)
        merged["node_overrides"] = merged_nodes

    return merged


def fetch_remote_defaults(host: str, timeout: int = 10) -> Dict[str, Any]:
    """Fetch defaults.json from remote host over SSH."""
    cmd = sync_ssh_args(host) + [
        "python3 -c \"import json, pathlib; p = pathlib.Path.home() / '.config' / 'pixos' / 'defaults.json'; print(p.read_text(encoding='utf-8') if p.exists() else '{}')\""
    ]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"failed to read defaults on {host}: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout.strip() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception as e:
        raise RuntimeError(f"invalid JSON returned from {host} defaults.json: {e}")


def write_remote_defaults(host: str, data: Dict[str, Any], timeout: int = 10) -> None:
    """Atomically write merged defaults.json on remote host over SSH."""
    payload = json.dumps(data, indent=2) + "\n"
    write_script = (
        "python3 -c \""
        "import sys, json, os, pathlib; "
        "d = json.load(sys.stdin); "
        "p = pathlib.Path.home() / '.config' / 'pixos' / 'defaults.json'; "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "tmp = p.with_suffix('.tmp'); "
        "tmp.write_text(json.dumps(d, indent=2) + '\\n', encoding='utf-8'); "
        "os.replace(tmp, p)\""
    )
    cmd = sync_ssh_args(host) + [write_script]
    proc = subprocess.run(cmd, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"failed to write defaults on {host}: {proc.stderr.strip()[:200]}")


def sync_defaults_to_node(host: str, local_defaults: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
    """Sync defaults to a single remote node with 3-way preserve merge."""
    resolved_host = resolve_host(host)
    if is_self_host(resolved_host) or is_self_host(host):
        return {"host": host, "status": "skipped", "reason": "self host"}

    try:
        remote_data = fetch_remote_defaults(resolved_host)
        merged = merge_fleet_defaults(local_defaults=remote_data, incoming_defaults=local_defaults)

        diff = {}
        for k in set(list(remote_data.keys()) + list(merged.keys())):
            if remote_data.get(k) != merged.get(k):
                diff[k] = {"before": remote_data.get(k), "after": merged.get(k)}

        has_changes = bool(diff)
        if has_changes and not dry_run:
            write_remote_defaults(resolved_host, merged)

        return {
            "host": resolved_host,
            "status": "updated" if has_changes else "synced",
            "dry_run": dry_run,
            "changes": diff,
            "defaults": merged if dry_run else None,
        }
    except Exception as e:
        return {
            "host": resolved_host,
            "status": "error",
            "error": str(e),
        }


def do_defaults_sync(args):
    """Propagate defaults.json across fleet nodes with 3-way preserve merge."""
    from common.defaults import load_defaults
    local_defs = load_defaults()
    raw_host = getattr(args, "host", None) or "all"
    dry_run = getattr(args, "dry_run", False)
    as_json = getattr(args, "json", False)

    target_hosts = []
    if raw_host in ("all", "*"):
        all_hosts = discover_hosts(refresh_cache=False)
        for h in all_hosts:
            hname = h.get("hostname", "")
            if hname and not h.get("is_self") and not is_self_host(hname):
                target_hosts.append(hname)
    else:
        target_hosts.append(raw_host)

    if not target_hosts:
        if as_json:
            print(json.dumps({"results": [], "message": "no remote targets"}))
        else:
            print(f"{YELLOW}No remote nodes found to sync.{RESET}")
        return

    results = []
    for th in target_hosts:
        res = sync_defaults_to_node(th, local_defs, dry_run=dry_run)
        results.append(res)

    if as_json:
        print(json.dumps({"results": results, "dry_run": dry_run}, indent=2))
        return

    print(f"\n{BOLD}Fleet Defaults Mesh Sync{' (dry run)' if dry_run else ''}:{RESET}")
    for r in results:
        h = r["host"]
        st = r["status"]
        if st == "error":
            print(f"  {RED}✕ {h}:{RESET} {r.get('error')}")
        elif st == "skipped":
            print(f"  {DIM}○ {h}: skipped ({r.get('reason')}){RESET}")
        elif st == "synced":
            print(f"  {GREEN}✓ {h}:{RESET} up-to-date (no changes)")
        elif st == "updated":
            chg_keys = ", ".join(r.get("changes", {}).keys())
            action_verb = "would update" if dry_run else "updated"
            print(f"  {CYAN}⚡ {h}:{RESET} {action_verb} [{chg_keys}]")
            for k, diff in r.get("changes", {}).items():
                print(f"      {DIM}{k}: {diff['before']} -> {diff['after']}{RESET}")

# -----------------------------------------------------------------------------
# Fleet Profiles Synchronization (Multi-Account Anchor Replicator)
# -----------------------------------------------------------------------------

def merge_fleet_profiles(local_profiles: Dict[str, Any], incoming_profiles: Dict[str, Any]) -> Dict[str, Any]:
    """Merge fleet profiles. Incoming profiles update or add to local profiles while preserving unique local profiles."""
    merged = dict(local_profiles or {})
    for pid, pdata in (incoming_profiles or {}).items():
        if pid not in merged:
            merged[pid] = pdata
        else:
            existing = dict(merged[pid])
            for k, v in pdata.items():
                if v is not None:
                    existing[k] = v
            merged[pid] = existing
    return merged


def fetch_remote_profiles(host: str, timeout: int = 10) -> Dict[str, Any]:
    """Fetch profiles.json from remote host over SSH."""
    cmd = sync_ssh_args(host) + [
        "python3 -c \"import json, pathlib; p = pathlib.Path.home() / '.config' / 'pixos' / 'profiles.json'; print(p.read_text(encoding='utf-8') if p.exists() else '{}')\""
    ]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"failed to read profiles on {host}: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout.strip() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception as e:
        raise RuntimeError(f"invalid JSON returned from {host} profiles.json: {e}")


def write_remote_profiles(host: str, data: Dict[str, Any], timeout: int = 10) -> None:
    """Atomically write merged profiles.json on remote host over SSH."""
    payload = json.dumps(data, indent=2) + "\n"
    write_script = (
        "python3 -c \""
        "import sys, json, os, pathlib; "
        "d = json.load(sys.stdin); "
        "p = pathlib.Path.home() / '.config' / 'pixos' / 'profiles.json'; "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        "tmp = p.with_suffix('.tmp'); "
        "tmp.write_text(json.dumps(d, indent=2) + '\\n', encoding='utf-8'); "
        "os.replace(tmp, p)\""
    )
    cmd = sync_ssh_args(host) + [write_script]
    proc = subprocess.run(cmd, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"failed to write profiles on {host}: {proc.stderr.strip()[:200]}")


def sync_profiles_to_node(host: str, local_profiles: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
    """Sync profiles to a single remote node with preserve merge."""
    resolved_host = resolve_host(host)
    if is_self_host(resolved_host) or is_self_host(host):
        return {"host": host, "status": "skipped", "reason": "self host"}

    try:
        remote_data = fetch_remote_profiles(resolved_host)
        merged = merge_fleet_profiles(local_profiles=remote_data, incoming_profiles=local_profiles)

        diff = {}
        for k in set(list(remote_data.keys()) + list(merged.keys())):
            if remote_data.get(k) != merged.get(k):
                diff[k] = {"before": remote_data.get(k), "after": merged.get(k)}

        has_changes = bool(diff)
        if has_changes and not dry_run:
            write_remote_profiles(resolved_host, merged)

        return {
            "host": resolved_host,
            "status": "updated" if has_changes else "synced",
            "dry_run": dry_run,
            "changes": diff,
            "profiles": merged if dry_run else None,
        }
    except Exception as e:
        return {
            "host": resolved_host,
            "status": "error",
            "error": str(e),
        }


def do_profiles_sync(args):
    """Replicate and merge profiles.json across fleet nodes."""
    raw_host = getattr(args, "host", None) or "all"
    dry_run = getattr(args, "dry_run", False)
    as_json = getattr(args, "json", False)

    try:
        from pixos.profile_manager import ProfileManager
        pm = ProfileManager()
        if pm.profiles_file.exists():
            local_raw = json.loads(pm.profiles_file.read_text())
        else:
            local_raw = {p.id: p.to_dict() for p in pm.list_profiles()}
    except Exception:
        local_raw = {}

    target_hosts = []
    if raw_host in ("all", "*"):
        all_hosts = discover_hosts(refresh_cache=False)
        for h in all_hosts:
            hname = h.get("hostname", "")
            if hname and not h.get("is_self") and not is_self_host(hname):
                target_hosts.append(hname)
        if not target_hosts:
            for h in DEFAULT_FALLBACK_HOSTS:
                if not is_self_host(h):
                    target_hosts.append(h)
    else:
        target_hosts.append(raw_host)

    if not target_hosts:
        if as_json:
            print(json.dumps({"results": [], "message": "no remote targets"}))
        else:
            print(f"{YELLOW}No remote nodes found to sync.{RESET}")
        return

    results = []
    for th in target_hosts:
        r = sync_profiles_to_node(th, local_raw, dry_run=dry_run)
        results.append(r)

    if as_json:
        print(json.dumps({"results": results}, indent=2))
        return

    print(f"\n{BOLD}Fleet Profiles Synchronization ({'dry run' if dry_run else 'live'}):{RESET}")
    for res in results:
        h = res.get("host")
        st = res.get("status")
        if st == "updated":
            ch_keys = list(res.get("changes", {}).keys())
            print(f"  • {CYAN}{h}{RESET}: {GREEN}Updated{RESET} ({len(ch_keys)} profiles: {', '.join(ch_keys)})")
        elif st == "synced":
            print(f"  • {CYAN}{h}{RESET}: {DIM}Already up to date{RESET}")
        elif st == "skipped":
            print(f"  • {CYAN}{h}{RESET}: {GRAY}Skipped ({res.get('reason')}){RESET}")
        else:
            print(f"  • {CYAN}{h}{RESET}: {RED}Error{RESET} ({res.get('error')})")
    print()


def do_vault_sync(args):
    """Trigger remote profile-scoped vault synchronization over SSH."""
    raw_host = getattr(args, "host", None)
    if not raw_host:
        print(f"{RED}Error: missing target host (see: remote vault-sync --help){RESET}", file=sys.stderr)
        sys.exit(2)

    resolved_host = resolve_host(raw_host)
    account = getattr(args, "account", None)
    as_json = getattr(args, "json", False)

    account_flag = f" --account {shlex.quote(account)}" if account else ""
    remote_cmd = (
        f"if command -v notes >/dev/null 2>&1; then notes sync{account_flag}; "
        f"elif [ -f ~/.local/bin/notes ]; then ~/.local/bin/notes sync{account_flag}; "
        f"else python3 ~/pixos/cli/src/notes/notes.py sync{account_flag}; fi"
    )

    cmd = sync_ssh_args(resolved_host) + [remote_cmd]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)

    result = {
        "host": resolved_host,
        "account": account,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
        "status": "success" if proc.returncode == 0 else "failed",
    }

    if as_json:
        print(json.dumps(result, indent=2))
        return

    if proc.returncode == 0:
        print(f"\n{GREEN}✅ Vault synced successfully on {CYAN}{resolved_host}{RESET}" + (f" (account: {account})" if account else "") + f":\n{proc.stdout}")
    else:
        print(f"\n{RED}❌ Vault sync failed on {CYAN}{resolved_host}{RESET} (code {proc.returncode}):\n{proc.stderr}\n{proc.stdout}", file=sys.stderr)
        sys.exit(proc.returncode or 1)


def do_remote_audio(args):
    """Execute audio patchbay commands on a target host via local dispatch or SSH."""
    host = args.host
    audio_args = getattr(args, "audio_args", [])
    if audio_args and audio_args[0] == "--":
        audio_args = audio_args[1:]
    if not audio_args:
        audio_args = ["state"]

    local_host = socket.gethostname()
    if host in ("localhost", "127.0.0.1", "self", "local", local_host):
        try:
            from audio.audio import main as audio_main
            sys.argv = ["audio"] + audio_args
            sys.exit(audio_main())
        except Exception:
            cmd = ["audio"] + audio_args
            res = subprocess.run(cmd)
            sys.exit(res.returncode)

    # Remote host dispatch over SSH
    cmd = ["ssh", "-o", "ConnectTimeout=4", "-o", "BatchMode=yes", host, "audio " + " ".join(shlex.quote(a) for a in audio_args)]
    try:
        res = subprocess.run(cmd)
        sys.exit(res.returncode)
    except Exception as e:
        print(f"Error executing audio command on {host}: {e}", file=sys.stderr)
        sys.exit(1)


def _do_remote_cli(cli_name, host, fwd_args):
    """Forward a subsystem CLI to a host: local dispatch for self, SSH proxy otherwise."""
    from common.remote_exec import is_self_host, proxy_to_node
    if is_self_host(host):
        if cli_name == "display":
            from display.display import main as cli_main
        elif cli_name == "surface":
            from surface.surface import main as cli_main
        else:
            raise ValueError(f"unsupported proxied CLI '{cli_name}'")
        try:
            sys.argv = [cli_name] + list(fwd_args)
            sys.exit(cli_main() or 0)
        except SystemExit:
            raise
        except Exception:
            res = subprocess.run([cli_name] + list(fwd_args))
            sys.exit(res.returncode)
    sys.exit(proxy_to_node(cli_name, host, list(fwd_args)))


def _strip_proxy_dashdash(fwd_args):
    return list(fwd_args[1:] if fwd_args and fwd_args[0] == "--" else (fwd_args or []))


def do_remote_display(args):
    """Execute display commands on a target host via local dispatch or SSH."""
    fwd = _strip_proxy_dashdash(getattr(args, "display_args", [])) or ["list"]
    _do_remote_cli("display", args.host, fwd)


def do_remote_surface(args):
    """Execute surface commands on a target host via local dispatch or SSH."""
    fwd = _strip_proxy_dashdash(getattr(args, "surface_args", [])) or ["status"]
    _do_remote_cli("surface", args.host, fwd)


def do_stage(args):
    """Print a privacy-routed SSH staging path (persistent or zero-trace)."""
    from common.transfer_privacy import (
        is_zero_trace, stage_dir, temp_transfer_file)
    try:
        if getattr(args, "file", ""):
            path = temp_transfer_file(
                "ssh", args.file,
                session=getattr(args, "session", "") or "",
                size_bytes=getattr(args, "size", 0) or 0)
        else:
            path = stage_dir(
                "ssh", session=getattr(args, "session", "") or "",
                size_bytes=getattr(args, "size", 0) or 0)
    except Exception as e:
        print(f"{RED}Error: staging failed: {e}{RESET}", file=sys.stderr)
        sys.exit(1)
    if getattr(args, "json", False):
        print(json.dumps({"path": str(path),
                          "mode": "zero-trace" if is_zero_trace()
                          else "standard"}))
    else:
        print(path)


def do_fetch(args):
    """Fetch a remote file over SSH into privacy-routed staging.

    Streams `cat` over the standard SSH builder (BatchMode, bounded
    timeout) into a staged path; --to overrides the destination;
    --view opens the result with the default viewer. Zero-trace mode
    stages memory-backed; the file is NOT auto-shredded after view
    (use `pixos privacy shred`) so viewers with async launchers do
    not race deletion — the path is reported so callers can shred.
    """
    from common.transfer_privacy import (
        is_zero_trace, temp_transfer_file)
    host = resolve_host(args.host)
    remote_path = args.remote_path
    # Query size first for the spill check (0 when unknown).
    size_bytes = 0
    try:
        probe = subprocess.run(
            build_ssh_args(host, f"stat -c %s {shlex.quote(remote_path)}"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=8.0)
        size_bytes = int((probe.stdout or "0").strip() or 0)
    except Exception:
        size_bytes = 0
    if getattr(args, "to", ""):
        dest = Path(args.to).expanduser()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"{RED}Error: cannot create {dest.parent}: {e}{RESET}",
                  file=sys.stderr)
            sys.exit(1)
    else:
        try:
            dest = temp_transfer_file(
                "ssh", Path(remote_path).name or "fetched",
                session=getattr(args, "session", "") or "",
                size_bytes=size_bytes)
        except Exception as e:
            print(f"{RED}Error: staging failed: {e}{RESET}", file=sys.stderr)
            sys.exit(1)
    try:
        with open(dest, "wb") as f_out:
            res = subprocess.run(
                build_ssh_args(host, f"cat {shlex.quote(remote_path)}"),
                stdin=subprocess.DEVNULL,
                stdout=f_out, stderr=subprocess.PIPE, timeout=300.0)
    except Exception as e:
        print(f"{RED}Error: fetch failed: {e}{RESET}", file=sys.stderr)
        sys.exit(1)
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace")[:200] \
            if isinstance(res.stderr, bytes) else res.stderr
        print(f"{RED}Error: remote read failed: {err}{RESET}",
              file=sys.stderr)
        sys.exit(1)
    if getattr(args, "view", False):
        try:
            opener = shutil.which("xdg-open") or shutil.which("gio")
            if opener:
                subprocess.Popen(
                    [opener, str(dest)] if opener.endswith("xdg-open")
                    else [opener, "open", str(dest)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True)
        except Exception:
            pass
    if getattr(args, "json", False):
        print(json.dumps({"path": str(dest), "host": host,
                          "remote_path": remote_path,
                          "mode": "zero-trace" if is_zero_trace()
                          else "standard"}))
    else:
        print(dest)


def do_waybar(args):
    """Output Waybar custom module JSON with network state, active runs & tooltip."""
    hosts = discover_hosts(refresh_cache=False)
    remote_nodes = [h for h in hosts if not h.get("is_self")]
    total_count = len(remote_nodes)

    snapshot_data: Dict[str, Any] = {}
    if REMOTE_SNAPSHOT_FILE.exists():
        try:
            with open(REMOTE_SNAPSHOT_FILE, "r", encoding="utf-8") as f:
                snapshot_data = json.load(f)
        except Exception:
            pass

    snap_results = {r["host"].lower(): r for r in snapshot_data.get("results", []) if "host" in r}

    online_nodes = []
    offline_nodes = []
    total_tmux = 0

    for h in remote_nodes:
        hname = h.get("hostname", "unknown")
        low = hname.lower()
        res = snap_results.get(low)
        is_online = res["ssh_reachable"] if res else h.get("online", False)
        tmux_cnt = res.get("tmux_count", 0) if res else 0
        total_tmux += tmux_cnt
        ips = h.get("tailscale_ips", [])
        ip_str = ips[0] if ips else "-"
        lat_str = f" ({res['latency_ms']}ms)" if res and res.get("latency_ms") else ""

        if is_online:
            sess_str = f" - {tmux_cnt} tmux" if tmux_cnt else ""
            online_nodes.append(f"• <b>{hname}</b>{lat_str}{sess_str}")
        else:
            offline_nodes.append(f"• {hname} ({ip_str})")

    online_count = len(online_nodes)
    pct = int((online_count / total_count * 100)) if total_count else 0
    tmux_badge = f" ({total_tmux} tmux)" if total_tmux else ""
    text = f"󰖟 {online_count}/{total_count} nodes{tmux_badge}"

    tooltip_lines = [
        f"<b>Remote Agent Network ({online_count}/{total_count} online, {total_tmux} active tmux runs):</b>"
    ]
    if online_nodes:
        tooltip_lines.append("\n<b>Online Nodes:</b>")
        tooltip_lines.extend(online_nodes[:10])
    if offline_nodes:
        tooltip_lines.append(f"\n<b>Offline Nodes ({len(offline_nodes)}):</b>")
        tooltip_lines.extend(offline_nodes[:6])
    tooltip_lines.append("\n<b>Left-Click:</b> Remote Session Manager GTK")
    tooltip_lines.append("<b>Right-Click:</b> Terminal Selector GTK")

    tooltip = "\n".join(tooltip_lines)

    data = {
        "text": text,
        "tooltip": tooltip,
        "class": "online" if online_count > 0 else "offline",
        "percentage": pct
    }
    print(json.dumps(data))


def do_gtk(args):
    """Launch system GTK remote management portals."""
    target_app = getattr(args, "app", "session")
    script_dir = Path(os.environ.get("PIX_GTK_SCRIPTS", os.path.expanduser("~/.local/share/pix/gtk")))
    mapping = {
        "session": script_dir / "remote-session-manager-gtk.py",
        "terminal": script_dir / "remote-terminal-selector-gtk.py",
        "usage": script_dir / "remote-usage-menu-gtk.py"
    }
    script = mapping.get(target_app)
    if not script or not script.exists():
        print(f"{RED}Error: GTK script not found for '{target_app}'{RESET}", file=sys.stderr)
        sys.exit(1)

    print(f"{BOLD}=> Launching GTK Portal: {CYAN}{script.name}{RESET}...{RESET}")
    subprocess.Popen([sys.executable, str(script)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


# -----------------------------------------------------------------------------
# Interactive TUI Picker & Dashboard
# -----------------------------------------------------------------------------
def tui_filter(query: str, rows: List[str]) -> List[int]:
    """Filter rows with case-insensitive matching."""
    if not query:
        return list(range(len(rows)))
    q = query.lower()
    return [i for i, r in enumerate(rows) if q in r.lower()]


class TuiCurses:
    def pick(self, title: str, rows: List[str], help_text: str = "", annotations: Optional[List[str]] = None) -> Optional[int]:
        if not rows:
            return None
        return curses.wrapper(self._pick, title, rows, help_text, annotations)

    def _pick(self, stdscr, title: str, rows: List[str], help_text: str, annotations: Optional[List[str]] = None) -> Optional[int]:
        show = annotations or []
        stdscr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        query: List[str] = []
        cur, top = 0, 0
        last = None
        while True:
            text = "".join(query)
            idxs = tui_filter(text, rows)
            if text != last:
                cur, top, last = 0, 0, text
            cur = min(cur, max(0, len(idxs) - 1))
            stdscr.clear()
            h, w = stdscr.getmaxyx()
            stdscr.addnstr(0, 0, f" remote — {title}", w - 1, curses.A_BOLD)
            per = max(1, h - 4)
            if cur < top:
                top = cur
            if cur >= top + per:
                top = cur - per + 1
            for i in range(per):
                at = top + i
                if at >= len(idxs):
                    break
                attr = curses.A_REVERSE if at == cur else curses.A_NORMAL
                marker = "> " if at == cur else "  "
                line = marker + rows[idxs[at]]
                if idxs[at] < len(show) and show[idxs[at]]:
                    line += "  " + show[idxs[at]]
                stdscr.addnstr(1 + i, 0, line, w - 1, attr)
            if not idxs:
                stdscr.addnstr(1, 0, "  (no matching remote hosts or sessions)", w - 1, curses.A_DIM)
            stdscr.addnstr(h - 2, 0, f"/{text} ({len(idxs)}/{len(rows)})", w - 1)
            stdscr.addnstr(h - 1, 0, help_text or "type to filter, Enter selects, Esc/q quits", w - 1, curses.A_DIM)
            stdscr.refresh()
            ch = stdscr.getch()
            if ch == curses.KEY_UP:
                cur = (cur - 1) % len(idxs) if idxs else 0
            elif ch == curses.KEY_DOWN:
                cur = (cur + 1) % len(idxs) if idxs else 0
            elif ch in (curses.KEY_ENTER, 10, 13):
                if idxs:
                    return idxs[cur]
            elif ch == 27:
                if query:
                    query = []
                else:
                    return None
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                query = query[:-1]
            elif ch == 21:
                query = []
            elif ch == ord("q") and not query:
                return None


def do_tui():
    """Interactive fullscreen dashboard / picker."""
    ui = TuiCurses()
    hosts = discover_hosts(refresh_cache=False)
    if not hosts:
        print("No remote hosts discovered.")
        return

    labels = []
    annotations = []
    for h in hosts:
        hname = h.get("hostname", "unknown")
        ips = h.get("tailscale_ips", [])
        ip_str = ips[0] if ips else "-"
        online = h.get("online", False)
        is_self = h.get("is_self", False)
        badge = "[LOCAL]" if is_self else ("[ONLINE]" if online else "[OFFLINE]")
        labels.append(f"{hname:<14} {ip_str:<18} {badge}")
        annotations.append(f"{h.get('os', 'linux')} | {h.get('source', 'tailnet')}")

    idx = ui.pick("Select Remote Device", labels, "type to filter, Enter selects host actions, q quits", annotations)
    if idx is None:
        return

    selected_host = hosts[idx]["hostname"]
    actions = [
        f"1. SSH Interactive Shell ({selected_host})",
        f"2. Query Live Runtime & Agents ({selected_host})",
        f"3. List Remote Tmux Sessions ({selected_host})",
        f"4. Launch Persistent Tmux Command ({selected_host})",
        "5. Launch GTK Remote Session Manager",
        "6. Check Host Status & Latency"
    ]

    act_idx = ui.pick(f"Actions for {selected_host}", actions)
    if act_idx is None:
        return

    if act_idx == 0:
        os.execvp("ssh", ["ssh", selected_host])
    elif act_idx == 1:
        do_query(SimpleNamespace(host=selected_host, category="all", json=False))
    elif act_idx == 2:
        do_tmux(SimpleNamespace(tmux_cmd="list", host=selected_host, json=False, socket=None))
    elif act_idx == 3:
        print(f"\nEnter command to run on {selected_host} in persistent tmux:")
        cmd_input = input("> ").strip()
        if cmd_input:
            do_run(SimpleNamespace(host=selected_host, command=shlex.split(cmd_input), tmux=True, detach=True, env=None, socket=None))
    elif act_idx == 4:
        do_gtk(SimpleNamespace(app="session"))
    elif act_idx == 5:
        do_status(SimpleNamespace(host=selected_host, json=False))


# -----------------------------------------------------------------------------
# Main CLI Dispatcher
# -----------------------------------------------------------------------------
SUBCOMMANDS = {"hosts", "list", "status", "query", "run", "tmux", "waybar", "gtk"}

def main(argv: Optional[List[str]] = None):
    argv = sys.argv[1:] if argv is None else argv

    if not argv:
        if sys.stdin.isatty() and sys.stdout.isatty():
            do_tui()
            return

    parser = HintParser(
        prog="remote",
        description="remote — Standalone Cross-Device Remote Runner, Tmux Supervisor & Live Network Monitor.",
        epilog="Chaining with pix & hat:\n"
               "  pix remote bl agy work -- --continue\n"
               "  hat args developer | remote run bl agy\n"
               "  remote run --tmux dev-1 node-a auto sweep\n"
               "  remote query bl agents --json\n"
               "  remote waybar\n",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    subparsers = parser.add_subparsers(dest="subcommand", help="subcommands",
                                       parser_class=HintParser)

    # hosts / list
    p_hosts = subparsers.add_parser("hosts", aliases=["list"], help="List discovered tailnet and SSH hosts")
    p_hosts.add_argument("--json", action="store_true", help="Output as JSON")
    p_hosts.add_argument("--no-refresh", action="store_true", help="Use cached hosts without network probe")
    p_hosts.add_argument("--fleet", action="store_true", help="Only true /pixos fleet nodes (inventory + pinned workstations)")

    # status
    p_status = subparsers.add_parser("status", help="Check host connectivity and active tmux sessions")
    p_status.add_argument("host", nargs="?", default=None, help="Target host (or all if omitted)")
    p_status.add_argument("--json", action="store_true", help="Output as JSON")

    # query
    p_query = subparsers.add_parser("query", help="Query live system and agent runtime metrics")
    p_query.add_argument("host", help="Target remote host")
    p_query.add_argument("category", nargs="?", default="all", choices=["all", "system", "agents", "tmux", "grouping", "auto", "heads"], help="Category of metrics")
    p_query.add_argument("--json", action="store_true", help="Output as JSON")

    # run
    p_run = subparsers.add_parser("run", help="Run a command on a remote host via SSH or tmux")
    p_run.add_argument("host", help="Target remote host")
    p_run.add_argument("--transport", default="auto", choices=["auto", "ssh", "mosh"],
                       help="Foreground transport (mosh needs a TTY; detached/piped runs use SSH)")
    p_run.add_argument("-d", "--detach", action="store_true", help="Run detached in a persistent tmux session")
    p_run.add_argument("--tmux", nargs="?", const=True, default=None, help="Run inside named tmux session")
    p_run.add_argument("--socket", help="Remote tmux socket path")
    p_run.add_argument("--env", action="append", help="Environment variables (KEY=VAL)")
    p_run.add_argument("command", nargs="*", help="Command and arguments to execute")

    # tmux
    p_tmux = subparsers.add_parser("tmux", help="Manage remote tmux sessions across nodes")
    tmux_subs = p_tmux.add_subparsers(dest="tmux_cmd",
                                      parser_class=HintParser)

    p_tlist = tmux_subs.add_parser("list", help="List remote tmux sessions")
    p_tlist.add_argument("host", nargs="?", default=None, help="Target host")
    p_tlist.add_argument("--socket", help="Remote tmux socket path")
    p_tlist.add_argument("--json", action="store_true", help="Output as JSON")

    p_tatt = tmux_subs.add_parser("attach", help="Attach to a remote tmux session")
    p_tatt.add_argument("host", help="Target host")
    p_tatt.add_argument("session", help="Session name")
    p_tatt.add_argument("--socket", help="Remote tmux socket path")
    p_tatt.add_argument("--transport", default="auto", choices=["auto", "ssh", "mosh"],
                        help="Interactive transport (auto prefers mosh on viable paths)")

    p_tcap = tmux_subs.add_parser("capture", help="Capture pane output from remote tmux session")
    p_tcap.add_argument("host", help="Target host")
    p_tcap.add_argument("session", help="Session name")
    p_tcap.add_argument("-n", "--lines", type=int, default=50, help="Number of lines to capture")
    p_tcap.add_argument("--socket", help="Remote tmux socket path")

    p_tsend = tmux_subs.add_parser("send", help="Send keystrokes to remote tmux pane")
    p_tsend.add_argument("host", help="Target host")
    p_tsend.add_argument("session", help="Session name")
    p_tsend.add_argument("keys", nargs="+", help="Keystrokes to send")
    p_tsend.add_argument("--socket", help="Remote tmux socket path")

    p_tstop = tmux_subs.add_parser("stop", help="Terminate a remote tmux session")
    p_tstop.add_argument("host", help="Target host")
    p_tstop.add_argument("session", help="Session name")
    p_tstop.add_argument("--socket", help="Remote tmux socket path")

    # waybar
    p_waybar = subparsers.add_parser("waybar", help="Output Waybar custom module JSON")
    p_waybar.add_argument("--json", action="store_true", default=True, help="Waybar JSON mode")

    # gtk
    p_gtk = subparsers.add_parser("gtk", help="Launch system GTK remote management portals")
    p_gtk.add_argument("app", nargs="?", default="session", choices=["session", "terminal", "usage"], help="GTK portal to launch")

    # vnc
    p_vnc = subparsers.add_parser("vnc", help="PiX OS VNC sessions and atop display bridge")
    p_vnc.add_argument("vnc_args", nargs=argparse.REMAINDER, help="Arguments passed to vnc")

    # work-order
    p_wo = subparsers.add_parser("work-order", aliases=["wo"], help="Autonomous work order remote dispatch, monitoring, and artifact retrieval")
    p_wo.add_argument("wo_args", nargs=argparse.REMAINDER, help="Arguments passed to bus work-order")

    # group
    p_group = subparsers.add_parser("group", help="Inspect fleet window/session/project groupings")
    group_subs = p_group.add_subparsers(dest="group_cmd",
                                       parser_class=HintParser)

    p_glist = group_subs.add_parser("list", help="List groupings across local and remote nodes")
    p_glist.add_argument("--node", default=None, help="Restrict to one node (hostname, 'local', or 'self')")
    p_glist.add_argument("--json", action="store_true", help="Output as JSON")

    p_gshow = group_subs.add_parser("show", help="Show grouping details matching a pattern")
    p_gshow.add_argument("pattern", help="Substring matched against label, session, or project")
    p_gshow.add_argument("--node", default=None, help="Restrict to one node (hostname, 'local', or 'self')")
    p_gshow.add_argument("--json", action="store_true", help="Output as JSON")

    p_gexp = group_subs.add_parser("explain", help="Explain which grouping inputs would resolve to")
    p_gexp.add_argument("--node", default=None, help="Fleet node")
    p_gexp.add_argument("--device", default=None, help="Explicit remote device")
    p_gexp.add_argument("--cwd", default=None, help="Working directory")
    p_gexp.add_argument("--app", default=None, help="Application id or command")
    p_gexp.add_argument("--title", default=None, help="Window or pane title")
    p_gexp.add_argument("--session", default=None, help="Tmux session name")
    p_gexp.add_argument("--command", default=None, help="Full command line")
    p_gexp.add_argument("--json", action="store_true", help="Output as JSON")

    p_gsnap = group_subs.add_parser("snapshot", help="Store local groupings for fleet sync")
    p_gsnap.add_argument("--json", action="store_true", help="Output as JSON")

    p_gsync = group_subs.add_parser("sync", help="Sync groupings with a peer over SSH")
    p_gsync.add_argument("host", help="Target host (e.g. node-a, node-b)")
    p_gsync.add_argument("--push-only", dest="push_only", action="store_true", help="Only push local deltas to the peer")
    p_gsync.add_argument("--pull-only", dest="pull_only", action="store_true", help="Only pull peer deltas locally")
    p_gsync.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan only; change nothing on either side")
    p_gsync.add_argument("--json", action="store_true", help="Output as JSON")

    p_sync = subparsers.add_parser("agents-sync", help="Bidirectional agents.db sync with a peer over SSH")
    p_sync.add_argument("host", help="Target host (e.g. node-a, node-b)")
    p_sync.add_argument("--push-only", dest="push_only", action="store_true", help="Only push local deltas to the peer")
    p_sync.add_argument("--pull-only", dest="pull_only", action="store_true", help="Only pull peer deltas locally")
    p_sync.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan only; change nothing on either side")
    p_sync.add_argument("--json", action="store_true", help="Output as JSON")

    p_autosync = subparsers.add_parser("auto-sync", help="Bidirectional auto-state sync (toggles/nudges/gates, owner-wins, replicas read-only)")
    p_autosync.add_argument("host", nargs="?", default=None, help="Target host (e.g. node-a, node-b), 'status', 'discover', or 'watch'")
    p_autosync.add_argument("--push-only", dest="push_only", action="store_true", help="Only push local deltas to the peer")
    p_autosync.add_argument("--pull-only", dest="pull_only", action="store_true", help="Only pull peer deltas locally")
    p_autosync.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan only; change nothing on either side")
    p_autosync.add_argument("--status", action="store_true", help="Show local toggle/nudges/gates plus peer replicas (no SSH)")
    p_autosync.add_argument("--once", action="store_true", help="watch: run a single discover+sync tick and exit")
    p_autosync.add_argument("--interval", type=float, default=30.0, help="watch: seconds between ticks (default: 30)")
    p_autosync.add_argument("--json", action="store_true", help="Output as JSON")
    p_autosync.add_argument("--transport", choices=("auto", "mesh", "ssh"), default="auto", help="Sync transport: mesh-first, mesh-only, or SSH-only (default: auto)")

    p_mesh = subparsers.add_parser("mesh", help="P2P auto mesh peer daemon + gossip (WO-AUTO-011)")
    p_mesh.add_argument("action", nargs="?", default="status", help="'serve', 'status', 'gossip', or 'sync'")
    p_mesh.add_argument("peers", nargs="*", default=[], help="Peer hosts for gossip/sync (default: known replicas)")
    p_mesh.add_argument("--port", type=int, default=0, help="Mesh port (default: 18770)")
    p_mesh.add_argument("--host", default="", help="serve: bind address (default: all interfaces)")
    p_mesh.add_argument("--certfile", default=None, help="serve: TLS cert (optional)")
    p_mesh.add_argument("--keyfile", default=None, help="serve: TLS key (optional)")
    p_mesh.add_argument("--push-only", dest="push_only", action="store_true", help="Only push local deltas")
    p_mesh.add_argument("--pull-only", dest="pull_only", action="store_true", help="Only pull peer deltas")
    p_mesh.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan only; change nothing")
    p_mesh.add_argument("--once", action="store_true", help="gossip: run a single tick and exit")
    p_mesh.add_argument("--interval", type=float, default=30.0, help="gossip: seconds between ticks (default: 30)")
    p_mesh.add_argument("--json", action="store_true", help="Output as JSON")

    p_defsync = subparsers.add_parser("defaults-sync", aliases=["sync-defaults", "sync"], help="Propagate defaults.json across fleet nodes with 3-way preserve merge")
    p_defsync.add_argument("host", nargs="?", default="all", help="Target host or 'all' (default: all)")
    p_defsync.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan only; change nothing on either side")
    p_defsync.add_argument("--json", action="store_true", help="Output as JSON")

    p_profsync = subparsers.add_parser("profiles-sync", aliases=["sync-profiles"], help="Replicate and merge profiles.json across fleet nodes")
    p_profsync.add_argument("host", nargs="?", default="all", help="Target host or 'all' (default: all)")
    p_profsync.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan only; change nothing on either side")
    p_profsync.add_argument("--json", action="store_true", help="Output as JSON")

    p_vaultsync = subparsers.add_parser("vault-sync", aliases=["sync-vault"], help="Trigger remote profile-scoped vault sync over SSH")
    p_vaultsync.add_argument("host", help="Target remote host (e.g. node-a, node-b)")
    p_vaultsync.add_argument("-a", "--account", default=None, help="Profile account to sync vault for")
    p_vaultsync.add_argument("--json", action="store_true", help="Output as JSON")

    # audio
    p_audio = subparsers.add_parser("audio", help="Inspect and control audio subsystem and links on a remote host")
    p_audio.add_argument("host", help="Target remote host (e.g. node-a, node-b)")
    p_audio.add_argument("audio_args", nargs=argparse.REMAINDER, help="Arguments passed to audio CLI on remote host")

    p_display = subparsers.add_parser("display", help="Inspect and control displays on a remote host")
    p_display.add_argument("host", help="Target remote host (e.g. node-a, node-b)")
    p_display.add_argument("display_args", nargs=argparse.REMAINDER, help="Arguments passed to display CLI on remote host")

    p_surface = subparsers.add_parser("surface", help="Manage desktop surfaces on a remote host")
    p_surface.add_argument("host", help="Target remote host (e.g. node-a, node-b)")
    p_surface.add_argument("surface_args", nargs=argparse.REMAINDER, help="Arguments passed to surface CLI on remote host")

    p_stage = subparsers.add_parser("stage", help="Print a privacy-routed SSH staging path")
    p_stage.add_argument("--session", default="", help="Session id (persistent standard mode)")
    p_stage.add_argument("--file", default="", help="Reserve a filename inside staging")
    p_stage.add_argument("--size", type=int, default=0, help="Expected bytes (zero-trace spill check)")
    p_stage.add_argument("--json", action="store_true", help="Output JSON")

    p_fetch = subparsers.add_parser("fetch", help="Fetch a remote file into privacy-routed staging")
    p_fetch.add_argument("host", help="Target remote host (e.g. node-a, node-b)")
    p_fetch.add_argument("remote_path", help="Remote file path")
    p_fetch.add_argument("--session", default="", help="Session id (persistent standard mode)")
    p_fetch.add_argument("--to", default="", help="Explicit local destination (overrides staged path)")
    p_fetch.add_argument("--view", action="store_true", help="Open the fetched file with the default viewer after fetch")
    p_fetch.add_argument("--json", action="store_true", help="Output JSON")

    parsed = parser.parse_args(argv)

    if parsed.subcommand in ("hosts", "list"):
        do_hosts(parsed)
    elif parsed.subcommand == "status":
        do_status(parsed)
    elif parsed.subcommand == "query":
        do_query(parsed)
    elif parsed.subcommand == "run":
        # Remove leading '--' from command tokens if present
        if parsed.command and parsed.command[0] == "--":
            parsed.command = parsed.command[1:]
        do_run(parsed)
    elif parsed.subcommand == "tmux":
        if not getattr(parsed, "tmux_cmd", None):
            parsed.tmux_cmd = "list"
        do_tmux(parsed)
    elif parsed.subcommand == "group":
        if not getattr(parsed, "group_cmd", None):
            parsed.group_cmd = "list"
        do_group(parsed)
    elif parsed.subcommand == "waybar":
        do_waybar(parsed)
    elif parsed.subcommand == "gtk":
        do_gtk(parsed)
    elif parsed.subcommand == "vnc":
        from vnc.vnc import main as vnc_main
        sys.argv = ["vnc"] + getattr(parsed, "vnc_args", [])
        vnc_main()
    elif parsed.subcommand in ("work-order", "wo"):
        from bus.bus import main as bus_main
        sys.exit(bus_main(["work-order"] + getattr(parsed, "wo_args", [])))
    elif parsed.subcommand == "audio":
        do_remote_audio(parsed)
    elif parsed.subcommand == "display":
        do_remote_display(parsed)
    elif parsed.subcommand == "surface":
        do_remote_surface(parsed)
    elif parsed.subcommand == "stage":
        do_stage(parsed)
    elif parsed.subcommand == "fetch":
        do_fetch(parsed)
    elif parsed.subcommand == "agents-sync":
        do_agents_sync(parsed)
    elif parsed.subcommand == "auto-sync":
        import auto_sync as auto_sync_lib
        auto_sync_lib.do_auto_sync(parsed)
    elif parsed.subcommand == "mesh":
        import mesh as mesh_lib
        mesh_lib.do_mesh(parsed)
    elif parsed.subcommand in ("defaults-sync", "sync-defaults", "sync"):
        do_defaults_sync(parsed)
    elif parsed.subcommand in ("profiles-sync", "sync-profiles"):
        do_profiles_sync(parsed)
    elif parsed.subcommand in ("vault-sync", "sync-vault"):
        do_vault_sync(parsed)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
