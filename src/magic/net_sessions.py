#!/usr/bin/env python3
"""
PiX OS Network Provider for trix.

Thin consumer over the system network stack — trix never generates
network state itself:

- os-net: configured mode (auto/hq/lte), effective profile, tailnet
  pose, remote-desktop fps/quality tiers. Read via `os-net --json`
  subcommands, with direct config-file read as fallback.
- network-broker unix socket (~/.cache/network-broker.sock):
  live profile, rx/tx rates, managed services, approvals, paced
  processes, and the per-program/per-connect `flows` feed.
- D-Bus: waypipe sessions (org.syscontrol.Waypipe ListSessions) and
  VNC sessions (org.syscontrol.VNC ListSessions) for the route rows.

Every entry point degrades to {} / [] with a `probe_error` note
instead of raising: network state is enrichment on top of the fleet
tree, and a missing broker / os-net / D-Bus daemon must never block
trix's first paint.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

OS_NET_BIN = "os-net"
BROKER_SOCK = Path.home() / ".cache" / "network-broker.sock"
NET_MODE_CONFIG = Path.home() / ".config" / "network-data-mode.json"

OS_NET_TIMEOUT = 6.0
BROKER_TIMEOUT = 4.0
DBUS_TIMEOUT = 1.5


# ---------------------------------------------------------------------------
# os-net (mode + tiers)
# ---------------------------------------------------------------------------


def _run_os_net(*argv: str, timeout: float = OS_NET_TIMEOUT) -> Optional[Any]:
    """Parsed JSON from `os-net --json ...`, or None on any failure."""
    if shutil.which(OS_NET_BIN) is None:
        return None
    try:
        proc = subprocess.run(
            [OS_NET_BIN, "--json", *argv],
            capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout.strip())
    except Exception:
        return None


def read_net_mode_config() -> Dict[str, Any]:
    """Configured network mode from disk (fallback when os-net is absent)."""
    try:
        if NET_MODE_CONFIG.exists():
            data = json.loads(NET_MODE_CONFIG.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {"mode": data.get("mode", "auto"),
                        "source": "config"}
    except Exception:
        pass
    return {"mode": "auto", "source": "default"}


def get_os_net_status() -> Dict[str, Any]:
    """os-net status: mode, effective LTE, profile hints, desktop tiers."""
    status = _run_os_net("status")
    if isinstance(status, dict) and status:
        status["source"] = "os-net"
        return status
    cfg = read_net_mode_config()
    return {"configured_mode": cfg.get("mode", "auto"),
            "effective_lte": cfg.get("mode") == "lte",
            "source": cfg.get("source", "default"),
            "probe_error": "os-net unavailable"}


def set_os_net_mode(mode: str) -> Dict[str, Any]:
    """Set os-net mode (auto/hq/lte). Thin call-through; returns the verdict.

    Never raises: returns {"ok": False, "error": ...} when os-net is
    missing or refuses.
    """
    mode = (mode or "").strip().lower()
    if mode not in ("auto", "hq", "lte"):
        return {"ok": False, "error": f"invalid mode: {mode!r}"}
    if shutil.which(OS_NET_BIN) is None:
        return {"ok": False, "error": "os-net not installed"}
    try:
        proc = subprocess.run([OS_NET_BIN, "mode", mode],
                              capture_output=True, text=True,
                              timeout=OS_NET_TIMEOUT)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:200]
        return {"ok": False, "error": err or f"exit {proc.returncode}"}
    return {"ok": True, "mode": mode,
            "output": (proc.stdout or "").strip()[:300]}


# ---------------------------------------------------------------------------
# network-broker socket (live profile + flows)
# ---------------------------------------------------------------------------


def call_broker(cmd: Dict[str, Any],
                timeout: float = BROKER_TIMEOUT) -> Optional[Dict[str, Any]]:
    """One JSON command to network-broker; None when unreachable."""
    try:
        if not BROKER_SOCK.exists():
            return None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(str(BROKER_SOCK))
            s.sendall(json.dumps(cmd).encode())
            data = s.recv(65536).decode()
        finally:
            s.close()
        parsed = json.loads(data)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def get_broker_status() -> Dict[str, Any]:
    """Live broker state: profile, rates, services, approvals, pacing."""
    resp = call_broker({"command": "get_status"})
    if isinstance(resp, dict) and resp.get("status") == "ok":
        resp["source"] = "broker"
        return resp
    return {"profile": "unknown", "source": "unavailable",
            "probe_error": "network-broker unreachable"}


def get_flows(limit: int = 200) -> List[Dict[str, Any]]:
    """Per-program/per-connect rows from the broker's `flows` feed."""
    try:
        limit = max(1, min(500, int(limit)))
    except (TypeError, ValueError):
        limit = 200
    resp = call_broker({"command": "flows", "limit": limit})
    if isinstance(resp, dict) and resp.get("status") == "ok":
        flows = resp.get("flows", [])
        return flows if isinstance(flows, list) else []
    return []


def broker_set_profile(profile: str) -> Dict[str, Any]:
    """Apply a firewall profile via the broker. Thin call-through."""
    profile = (profile or "").strip().lower()
    if profile not in ("open", "metered", "strict", "local"):
        return {"ok": False, "error": f"invalid profile: {profile!r}"}
    resp = call_broker({"command": "set_profile", "profile": profile})
    if resp is None:
        return {"ok": False, "error": "network-broker unreachable"}
    if resp.get("status") == "ok":
        return {"ok": True, "profile": profile,
                "message": resp.get("message", "")}
    return {"ok": False, "error": resp.get("message", "broker refused")}


def broker_toggle_service(service: str, enable: bool) -> Dict[str, Any]:
    """Toggle one broker-managed service. Thin call-through."""
    resp = call_broker({"command": "toggle_service", "service": service,
                        "enable": bool(enable)})
    if resp is None:
        return {"ok": False, "error": "network-broker unreachable"}
    if resp.get("status") == "ok":
        return {"ok": True, "service": service, "enable": bool(enable),
                "message": resp.get("message", "")}
    return {"ok": False, "error": resp.get("message", "broker refused")}


def broker_approve_class(class_id: str) -> Dict[str, Any]:
    """Approve one LTE-gated app class for this session. Thin call-through."""
    resp = call_broker({"command": "approve",
                        "class": (class_id or "").lower()})
    if resp is None:
        return {"ok": False, "error": "network-broker unreachable"}
    if resp.get("status") == "ok":
        return {"ok": True, "class": class_id,
                "message": resp.get("message", "")}
    return {"ok": False, "error": resp.get("message", "broker refused")}


def broker_deny_class(class_id: str) -> Dict[str, Any]:
    """Deny one LTE-gated app class for this session. Thin call-through."""
    resp = call_broker({"command": "deny",
                        "class": (class_id or "").lower()})
    if resp is None:
        return {"ok": False, "error": "network-broker unreachable"}
    if resp.get("status") == "ok":
        return {"ok": True, "class": class_id,
                "message": resp.get("message", "")}
    return {"ok": False, "error": resp.get("message", "broker refused")}


# ---------------------------------------------------------------------------
# D-Bus session routes (waypipe + VNC)
# ---------------------------------------------------------------------------


def _dbus_list(bus_name: str, path: str, iface: str,
               method: str) -> List[Dict[str, Any]]:
    """Parse one D-Bus List* method's JSON payload; [] on any failure."""
    try:
        import dbus
        bus = dbus.SessionBus()
        obj = bus.get_object(bus_name, path)
        ifc = dbus.Interface(obj, iface)
        res = getattr(ifc, method)(timeout=DBUS_TIMEOUT)
        data = json.loads(str(res))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def list_waypipe_routes() -> List[Dict[str, Any]]:
    """Live waypipe sessions as route rows (host/app/status)."""
    return _dbus_list("org.syscontrol.Waypipe", "/org/syscontrol/Waypipe",
                      "org.syscontrol.Waypipe1", "ListSessions")


def list_vnc_routes() -> List[Dict[str, Any]]:
    """Live VNC sessions as route rows (host/display/viewer)."""
    try:
        import dbus
        bus = dbus.SessionBus()
        obj = bus.get_object("org.syscontrol.VNC", "/org/syscontrol/VNC")
        ifc = dbus.Interface(obj, "org.syscontrol.VNC1")
        res = ifc.ListSessions("", timeout=DBUS_TIMEOUT)
        data = json.loads(str(res))
        return data if isinstance(data, list) else []
    except Exception:
        return []


# ---------------------------------------------------------------------------
# merged snapshot
# ---------------------------------------------------------------------------


def build_local_net_snapshot(flows_limit: int = 200) -> Dict[str, Any]:
    """Merged local network snapshot for one trix node row.

    Keys: mode, effective_lte, profile, rx/tx rates, tailnet pose,
    services, approvals, paced, flows, waypipe_routes, vnc_routes.
    Never raises; missing sources degrade to probe_error notes.
    """
    snap: Dict[str, Any] = {"node": "local", "flows": [],
                            "waypipe_routes": [], "vnc_routes": []}
    try:
        os_status = get_os_net_status()
    except Exception as e:
        os_status = {"probe_error": str(e)}
    snap["os_net"] = os_status
    snap["mode"] = os_status.get("configured_mode",
                                 os_status.get("mode", "auto"))
    snap["effective_lte"] = bool(os_status.get("effective_lte", False))
    try:
        broker = get_broker_status()
    except Exception as e:
        broker = {"probe_error": str(e)}
    snap["broker"] = broker
    snap["profile"] = broker.get("profile", "unknown")
    snap["rx_mbps"] = broker.get("rx_rate_mbps", 0.0)
    snap["tx_mbps"] = broker.get("tx_rate_mbps", 0.0)
    snap["services"] = broker.get("services", {})
    snap["approvals"] = broker.get("approvals", {})
    snap["paced"] = broker.get("paced_processes", {})
    snap["tailnet"] = broker.get("tailnet", {})
    try:
        snap["flows"] = get_flows(limit=flows_limit)
    except Exception:
        snap["flows"] = []
    try:
        snap["waypipe_routes"] = list_waypipe_routes()
    except Exception:
        snap["waypipe_routes"] = []
    try:
        snap["vnc_routes"] = list_vnc_routes()
    except Exception:
        snap["vnc_routes"] = []
    return snap
