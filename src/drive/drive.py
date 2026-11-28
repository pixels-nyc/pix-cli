#!/usr/bin/env python3
"""drive — PiX OS Network Drive, P2P Share & Cloud Upload Engine.

One CLI for file movement across every PiX OS transport:

    drive share PATH [--name N] [--tailnet|--funnel|--wan]  # instant HTTPS file share
    drive shares [--json]                                    # list active shares
    drive unshare NAME                                       # stop one share
    drive send FILE HOST ... [--to DIR]                      # P2P copy to tailnet peers
    drive inbox [--dir DIR]                                   # collect arrived Taildrop files
    drive mount HOST:PATH MNT [--persist]                    # sshfs network drive
    drive mounts [--json]                                    # list managed mounts
    drive umount MNT                                         # unmount one drive
    drive up FILE REMOTE:PATH                                # rclone cloud upload
    drive down REMOTE:PATH FILE                              # rclone cloud download
    drive remotes [--json]                                   # list rclone remotes
    drive doctor [--json]                                    # transport readiness probe

Chaining:
    drive share ./build --tailnet --json | jq -r .url        # hand the URL to chat
    drive send ./demo.mp4 node-a node-b                      # one file, two peers
    drive mount bl:~/Media ~/mnt/bl-media --persist         # re-mounts on boot

Transports, in preference order: tailnet (tailscale serve / taildrop),
plain WAN (croc relay / rclone remotes), and sshfs mounts over the mesh.
Only stdlib plus the project's own common helpers; every network touch
goes through the tailscale/ssh/rclone binaries so there is no new
daemon to trust.
"""

import argparse
import functools
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_this_dir = Path(__file__).resolve().parent
_src_dir = _this_dir.parent
sys.path.insert(0, str(_this_dir))
sys.path.insert(0, str(_src_dir))
from common.suggest import HintParser  # noqa: E402

# -----------------------------------------------------------------------------
# Terminal styling
# -----------------------------------------------------------------------------
USE_COLOR = True
if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
    USE_COLOR = False

BOLD = "\033[1m" if USE_COLOR else ""
RESET = "\033[0m" if USE_COLOR else ""
RED = "\033[31m" if USE_COLOR else ""
GREEN = "\033[32m" if USE_COLOR else ""
YELLOW = "\033[33m" if USE_COLOR else ""
CYAN = "\033[36m" if USE_COLOR else ""
DIM = "\033[2m" if USE_COLOR else ""

# -----------------------------------------------------------------------------
# Paths & constants (overridable for hermetic tests via module reassignment)
# -----------------------------------------------------------------------------
CONFIG_DIR = Path(os.path.expanduser("~/.config/pixos"))
SHARES_FILE = CONFIG_DIR / "drive_shares.json"
MOUNTS_FILE = CONFIG_DIR / "drive_mounts.json"
LOG_DIR = Path(os.path.expanduser("~/.local/share/pixos/drive"))
FLEET_PEERS_FILE = (
    Path(__file__).resolve().parents[3]
    / "system" / "configuration" / "scripts" / "backup-sync" / "fleet-peers.json"
)

SHARE_PORT_LO = 8180
SHARE_PORT_HI = 8280
SERVE_HTTPS_PORT = 443
DEFAULT_TIMEOUT = 15.0

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

WAN_HELP = (
    "no WAN transport available: install croc "
    "(`drive doctor --install`) or configure an rclone remote "
    "(`rclone config`) for public links"
)


# -----------------------------------------------------------------------------
# Small utilities
# -----------------------------------------------------------------------------
def err(msg: str) -> None:
    print(f"{RED}Error: {msg}{RESET}", file=sys.stderr)


def have_binary(name: str) -> bool:
    return shutil.which(name) is not None


def run(cmd: List[str], timeout: float = DEFAULT_TIMEOUT,
        **kw: Any) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True,
                          timeout=timeout, **kw)


def home() -> Path:
    return Path(os.path.expanduser("~"))


def validate_name(name: str) -> str:
    """URL-safe share/drive name, or raise ValueError."""
    clean = (name or "").strip().strip("/")
    if not NAME_RE.match(clean):
        raise ValueError(
            f"invalid name {name!r}: use 1-64 chars of "
            "letters, digits, dot, dash, underscore")
    return clean


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_shares() -> Dict[str, Dict[str, Any]]:
    data = load_json(SHARES_FILE, {})
    return data if isinstance(data, dict) else {}


def save_shares(shares: Dict[str, Dict[str, Any]]) -> None:
    save_json(SHARES_FILE, shares)


def load_mounts() -> Dict[str, Dict[str, Any]]:
    data = load_json(MOUNTS_FILE, {})
    return data if isinstance(data, dict) else {}


def save_mounts(mounts: Dict[str, Dict[str, Any]]) -> None:
    save_json(MOUNTS_FILE, mounts)


# -----------------------------------------------------------------------------
# Tailscale discovery
# -----------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def tailscale_status() -> Optional[Dict[str, Any]]:
    if not have_binary("tailscale"):
        return None
    try:
        res = run(["tailscale", "status", "--json"], timeout=8.0)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return json.loads(res.stdout)
    except Exception:
        return None


def self_dns_name() -> str:
    """This node's MagicDNS name (no trailing dot), or ''."""
    st = tailscale_status()
    try:
        dns = (st or {}).get("Self", {}).get("DNSName", "") or ""
    except Exception:
        dns = ""
    return dns.rstrip(".")


def tailnet_ipv4() -> str:
    if not have_binary("tailscale"):
        return ""
    try:
        res = run(["tailscale", "ip", "-4"], timeout=5.0)
        out = (res.stdout or "").strip().splitlines()
        return out[0].strip() if out else ""
    except Exception:
        return ""


def tailscale_peers(online_only: bool = False) -> List[Dict[str, Any]]:
    """Tailnet peers (excludes self): name, ips, online, os."""
    st = tailscale_status()
    if not st:
        return []
    peers: List[Dict[str, Any]] = []
    try:
        for pinfo in ((st.get("Peer") or {}).values()):
            name = (pinfo.get("HostName") or "").strip()
            dns = (pinfo.get("DNSName") or "").strip().rstrip(".")
            ips = pinfo.get("TailscaleIPs") or []
            online = bool(pinfo.get("Online", False))
            if not name and not dns:
                continue
            if online_only and not online:
                continue
            peers.append({
                "name": name or dns.split(".")[0],
                "dns": dns,
                "ips": ips,
                "ip": ips[0] if ips else "",
                "online": online,
                "os": pinfo.get("OS", ""),
            })
    except Exception:
        return []
    peers.sort(key=lambda p: (not p["online"], p["name"].lower()))
    return peers


def resolve_peer(target: str) -> Optional[Dict[str, Any]]:
    """Match a peer by hostname, DNS name, tailnet IP, or unique prefix."""
    want = (target or "").strip().lower()
    if not want:
        return None
    peers = tailscale_peers()
    for p in peers:
        if want in (p["name"].lower(), p["dns"].lower(), p["ip"].lower()):
            return p
    matches = [p for p in peers if p["name"].lower().startswith(want)]
    if len(matches) == 1:
        return matches[0]
    return None


def serve_handlers() -> Dict[str, Dict[str, Any]]:
    """Current `tailscale serve` Web handlers keyed by mount path."""
    if not have_binary("tailscale"):
        return {}
    try:
        res = run(["tailscale", "serve", "status", "--json"], timeout=8.0)
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        data = json.loads(res.stdout)
        web = data.get("Web") or {}
        merged: Dict[str, Dict[str, Any]] = {}
        for host_cfg in web.values():
            handlers = (host_cfg or {}).get("Handlers") or {}
            for path, cfg in handlers.items():
                merged[path] = cfg if isinstance(cfg, dict) else {}
        return merged
    except Exception:
        return {}


def funnel_handlers() -> Dict[str, Dict[str, Any]]:
    """Current `tailscale funnel` Web handlers keyed by mount path."""
    if not have_binary("tailscale"):
        return {}
    try:
        res = run(["tailscale", "funnel", "status", "--json"], timeout=8.0)
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        data = json.loads(res.stdout)
        web = data.get("Web") or {}
        merged: Dict[str, Dict[str, Any]] = {}
        for host_cfg in web.values():
            handlers = (host_cfg or {}).get("Handlers") or {}
            for path, cfg in handlers.items():
                merged[path] = cfg if isinstance(cfg, dict) else {}
        return merged
    except Exception:
        return {}


# -----------------------------------------------------------------------------
# Share HTTP server (stdlib, detached)
# -----------------------------------------------------------------------------
def port_free(port: int) -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_share_port() -> int:
    for port in range(SHARE_PORT_LO, SHARE_PORT_HI + 1):
        if port_free(port):
            return port
    raise RuntimeError(
        f"no free loopback port in {SHARE_PORT_LO}-{SHARE_PORT_HI}")


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def start_share_server(root: Path, port: int, name: str) -> Tuple[int, Path]:
    """Launch a detached directory server; return (pid, log path)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"share-{name}.log"
    log_fh = open(log_path, "ab")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(port),
             "--bind", "127.0.0.1", "--directory", str(root)],
            stdout=log_fh, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        log_fh.close()
        raise
    log_fh.close()
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"share server exited early; see {log_path}")
        if not port_free(port):
            return proc.pid, log_path
        time.sleep(0.1)
    if proc.poll() is None:
        return proc.pid, log_path
    raise RuntimeError(f"share server failed to bind; see {log_path}")


def stop_pid(pid: int, timeout: float = 5.0) -> bool:
    """SIGTERM then SIGKILL a share server; True when it is gone."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if not pid_alive(pid):
        return True
    try:
        os.kill(pid, 15)
    except OSError:
        return not pid_alive(pid)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    try:
        os.kill(pid, 9)
    except OSError:
        pass
    time.sleep(0.2)
    return not pid_alive(pid)


# -----------------------------------------------------------------------------
# sshfs mounts
# -----------------------------------------------------------------------------
def findmnt_json() -> List[Dict[str, Any]]:
    if not have_binary("findmnt"):
        return []
    try:
        res = run(["findmnt", "-J", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"],
                  timeout=8.0)
        if res.returncode != 0 or not res.stdout.strip():
            return []
        data = json.loads(res.stdout)
        out: List[Dict[str, Any]] = []

        def walk(nodes: Any) -> None:
            for n in nodes or []:
                if isinstance(n, dict):
                    out.append(n)
                    walk(n.get("children"))

        walk(data.get("filesystems"))
        return out
    except Exception:
        return []


def is_mounted(mountpoint: str) -> bool:
    expanded = os.path.abspath(os.path.expanduser(mountpoint))
    want_candidates = {os.path.normpath(expanded)}
    try:
        want_candidates.add(os.path.realpath(expanded))
    except OSError:
        pass
    for fs in findmnt_json():
        target = os.path.normpath(str(fs.get("target", "")))
        if target in want_candidates:
            return True
    return False


def sshfs_source(host: str, remote_path: str) -> str:
    return f"{host}:{remote_path}"


def parse_drive_spec(spec: str) -> Tuple[str, str]:
    """Split HOST:PATH into (host, path); raises ValueError."""
    if ":" not in spec:
        raise ValueError(
            f"invalid drive {spec!r}: expected HOST:PATH "
            "(e.g. bl:~/Media)")
    host, _, path = spec.partition(":")
    host = host.strip()
    path = path.strip() or "~"
    if not host:
        raise ValueError(f"invalid drive {spec!r}: empty host")
    return host, path


def systemd_unit_path(name: str) -> Path:
    return home() / ".config" / "systemd" / "user" / f"{name}.service"


def mount_unit_name(mountpoint: Path) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-",
                  str(mountpoint.expanduser())).strip("-")
    return f"drive-mnt-{safe[:80]}"


def sshfs_options(ro: bool = False, allow_other: bool = False) -> str:
    opts = ("reconnect,ServerAliveInterval=15,ServerAliveCountMax=3,"
            "StrictHostKeyChecking=accept-new")
    if ro:
        opts += ",ro"
    if allow_other:
        opts += ",allow_other"
    return opts


def write_mount_unit(unit: str, host: str, remote_path: str,
                     mountpoint: Path, ro: bool = False,
                     allow_other: bool = True) -> Path:
    """Idempotent user unit that keeps one sshfs mount alive."""
    mnt = str(mountpoint.expanduser().resolve())
    unit_path = systemd_unit_path(unit)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    opts = sshfs_options(ro=ro, allow_other=allow_other)
    body = (
        "[Unit]\n"
        f"Description=drive sshfs mount {host}:{remote_path} -> {mnt}\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=forking\n"
        f"ExecStartPre=/usr/bin/mkdir -p {mnt}\n"
        "ExecStart=/usr/bin/sshfs "
        f"{host}:{remote_path} {mnt} "
        f"-o {opts}\n"
        f"ExecStop=/usr/bin/fusermount3 -u {mnt}\n"
        "Restart=on-failure\n"
        "RestartSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    unit_path.write_text(body, encoding="utf-8")
    return unit_path


# -----------------------------------------------------------------------------
# rclone cloud remotes
# -----------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def rclone_remotes() -> List[str]:
    if not have_binary("rclone"):
        return []
    try:
        res = run(["rclone", "listremotes"], timeout=10.0)
        if res.returncode != 0:
            return []
        return [ln.strip() for ln in (res.stdout or "").splitlines()
                if ln.strip()]
    except Exception:
        return []


def clear_caches() -> None:
    tailscale_status.cache_clear()
    rclone_remotes.cache_clear()


# -----------------------------------------------------------------------------
# doctor probes
# -----------------------------------------------------------------------------
def probe_tailscale() -> Dict[str, Any]:
    info: Dict[str, Any] = {"available": have_binary("tailscale"),
                             "online": False, "self": "",
                             "peers": 0, "peers_online": 0}
    st = tailscale_status()
    if not st:
        return info
    try:
        backend = st.get("BackendState", "")
        info["online"] = backend == "Running"
        self_node = st.get("Self", {}) or {}
        info["self"] = (self_node.get("HostName") or "").lower()
        info["dns"] = (self_node.get("DNSName") or "").rstrip(".")
        info["ip"] = ((self_node.get("TailscaleIPs") or [""]) + [""])[0]
        peers = tailscale_peers()
        info["peers"] = len(peers)
        info["peers_online"] = sum(1 for p in peers if p.get("online"))
    except Exception:
        pass
    return info


def doctor_report() -> Dict[str, Any]:
    ts = probe_tailscale()
    remotes = rclone_remotes()
    return {
        "tailscale": ts,
        "taildrop": {"available": ts["available"]},
        "serve": {"available": ts["available"]},
        "ssh": {"available": have_binary("ssh")},
        "sshfs": {"available": have_binary("sshfs"),
                  "fusermount": bool(shutil.which("fusermount3")
                                     or shutil.which("fusermount"))},
        "croc": {"available": have_binary("croc")},
        "rclone": {"available": have_binary("rclone"),
                   "remotes": remotes},
        "mounts": {"managed": len(load_mounts())},
        "shares": {"active": len(load_shares())},
    }


# -----------------------------------------------------------------------------
# share
# -----------------------------------------------------------------------------
def share_target_url(name: str, via: str) -> str:
    dns = self_dns_name()
    if dns:
        return f"https://{dns}/{name}"
    ip = tailnet_ipv4()
    host = ip or "127.0.0.1"
    return f"https://{host}/{name}"


def do_share(args: argparse.Namespace) -> int:
    path = Path(args.path).expanduser().resolve()
    if not path.exists():
        err(f"no such path: {args.path}")
        return 1
    root = path if path.is_dir() else path.parent
    try:
        name = validate_name(args.name or path.name)
    except ValueError as e:
        err(str(e))
        return 1
    via = "tailnet"
    if getattr(args, "funnel", False) or getattr(args, "public", False):
        via = "funnel"
    elif getattr(args, "wan", False):
        via = "wan"
    elif getattr(args, "tailnet", False):
        via = "tailnet"
    is_json = getattr(args, "json", False)

    if via == "wan":
        return do_share_wan(args, path, name, is_json)

    if not have_binary("tailscale"):
        err("tailscale is not installed; tailnet shares need it")
        return 1
    st = tailscale_status()
    if not st or st.get("BackendState") != "Running":
        err("tailscale is not running (`tailscale status` first)")
        return 1

    shares = load_shares()
    if name in shares:
        err(f"share {name!r} already exists "
            f"(`drive unshare {name}` first)")
        return 1
    handlers = (funnel_handlers() if via == "funnel"
                else serve_handlers())
    if f"/{name}" in handlers:
        err(f"tailscale already serves /{name} "
            f"(`drive unshare {name}` or clear it manually)")
        return 1

    try:
        port = int(getattr(args, "port", 0) or 0)
    except (TypeError, ValueError):
        port = 0
    if port:
        if not port_free(port):
            err(f"loopback port {port} is busy")
            return 1
    else:
        try:
            port = pick_share_port()
        except RuntimeError as e:
            err(str(e))
            return 1

    try:
        pid, log_path = start_share_server(root, port, name)
    except Exception as e:
        err(f"could not start local file server: {e}")
        return 1

    mode = "funnel" if via == "funnel" else "serve"
    cmd = ["tailscale", mode, "--bg", f"--https={SERVE_HTTPS_PORT}",
           "--set-path", f"/{name}", f"http://127.0.0.1:{port}"]
    if getattr(args, "yes", False):
        cmd.append("--yes")
    try:
        res = run(cmd, timeout=30.0)
    except Exception as e:
        stop_pid(pid)
        err(f"tailscale {mode} failed: {e}")
        return 1
    if res.returncode != 0:
        stop_pid(pid)
        detail = (res.stderr or res.stdout or "").strip().splitlines()
        err(f"tailscale {mode} failed: "
            f"{detail[0] if detail else 'unknown error'}")
        return 1

    url = share_target_url(name, via)
    if not path.is_dir():
        url = f"{url}/{path.name}"
    record = {
        "name": name,
        "path": str(path),
        "root": str(root),
        "via": via,
        "mode": mode,
        "url": url,
        "port": port,
        "pid": pid,
        "log": str(log_path),
        "created": int(time.time()),
    }
    shares[name] = record
    save_shares(shares)

    if is_json:
        print(json.dumps({"status": "shared", **record}, indent=2))
        return 0
    scope = ("tailnet (private to your tailnet)" if via == "tailnet"
             else "PUBLIC internet via funnel")
    print(f"\n{GREEN}✓ Sharing {path}{RESET}")
    print(f"  {BOLD}URL:{RESET}    {CYAN}{url}{RESET}")
    print(f"  {BOLD}Scope:{RESET}  {scope}")
    print(f"  {BOLD}Server:{RESET} 127.0.0.1:{port} (pid {pid})")
    print(f"\n{DIM}Stop it with: drive unshare {name}{RESET}")
    return 0


def do_share_wan(args: argparse.Namespace, path: Path, name: str,
                 is_json: bool) -> int:
    """Public WAN share for recipients outside the tailnet."""
    if have_binary("croc"):
        code = (getattr(args, "code", "") or "").strip()
        cmd = ["croc", "send", "--no-local", str(path)]
        if code:
            cmd.extend(["--code", code])
        if is_json:
            print(json.dumps({"status": "handoff", "via": "wan",
                              "tool": "croc", "path": str(path),
                              "hint": "run interactively; croc prints "
                                      "the code for the recipient"}))
            return 0
        print(f"{DIM}Handing off to croc relay (Ctrl-C keeps "
              f"nothing behind):{RESET}")
        try:
            return subprocess.run(cmd).returncode
        except FileNotFoundError:
            err("croc vanished mid-share; reinstall it")
            return 1
    remotes = rclone_remotes()
    if remotes and have_binary("rclone"):
        err(f"no direct WAN publisher; upload instead: "
            f"`drive up {path} REMOTE:/public/{name}` "
            f"(remotes: {', '.join(remotes)})")
        return 1
    err(WAN_HELP)
    return 1


def do_shares(args: argparse.Namespace) -> int:
    shares = load_shares()
    handlers = serve_handlers()
    funnel = funnel_handlers()
    rows = []
    for name, rec in sorted(shares.items()):
        mode = rec.get("mode", "serve")
        live_path = f"/{name}" in (funnel if mode == "funnel"
                                   else handlers)
        pid = rec.get("pid", 0)
        rows.append({
            "name": name,
            "path": rec.get("path", ""),
            "via": rec.get("via", "tailnet"),
            "url": rec.get("url", ""),
            "port": rec.get("port", 0),
            "pid": pid,
            "server_alive": pid_alive(pid) if pid else False,
            "path_live": live_path,
            "created": rec.get("created", 0),
        })
    if getattr(args, "json", False):
        print(json.dumps({"shares": rows}, indent=2))
        return 0
    if not rows:
        print(f"{DIM}No active drive shares. "
              f"`drive share PATH` starts one.{RESET}")
        return 0
    print(f"\n{BOLD}{'NAME':<20} {'VIA':<8} {'SERVER':<8} "
          f"{'PATH':<6} URL{RESET}")
    for r in rows:
        srv = (f"{GREEN}up{RESET}" if r["server_alive"]
               else f"{RED}down{RESET}")
        pl = (f"{GREEN}live{RESET}" if r["path_live"]
              else f"{YELLOW}gone{RESET}")
        print(f"  {CYAN}{r['name']:<18}{RESET} {r['via']:<8} "
              f"{srv:<8} {pl:<6} {r['url']}")
        print(f"  {DIM}{'':<20} {r['path']}{RESET}")
    print()
    return 0


def do_unshare(args: argparse.Namespace) -> int:
    try:
        name = validate_name(args.name)
    except ValueError as e:
        err(str(e))
        return 1
    is_json = getattr(args, "json", False)
    shares = load_shares()
    rec = shares.get(name, {})
    mode = rec.get("mode", "serve")
    stopped_server = False
    cleared_path = False
    pid = rec.get("pid", 0)
    if pid and pid_alive(pid):
        stopped_server = stop_pid(pid)

    if have_binary("tailscale"):
        cmd = ["tailscale", mode, f"--https={SERVE_HTTPS_PORT}",
               "--set-path", f"/{name}", "off"]
        try:
            res = run(cmd, timeout=30.0)
            cleared_path = res.returncode == 0
        except Exception:
            cleared_path = False
    if name in shares:
        del shares[name]
        save_shares(shares)
    elif not cleared_path and not stopped_server:
        err(f"no share named {name!r}")
        return 1
    if is_json:
        print(json.dumps({"status": "unshared", "name": name,
                          "server_stopped": stopped_server,
                          "path_cleared": cleared_path}))
        return 0
    print(f"{GREEN}✓ Unshared {name}{RESET}"
          f"{DIM} (server {'stopped' if stopped_server else 'was down'}, "
          f"path {'cleared' if cleared_path else 'already gone'}){RESET}")
    return 0


# -----------------------------------------------------------------------------
# send / inbox (taildrop, croc, scp)
# -----------------------------------------------------------------------------
def taildrop_targets() -> List[str]:
    if not have_binary("tailscale"):
        return []
    try:
        res = run(["tailscale", "file", "cp", "--targets"], timeout=8.0)
        if res.returncode != 0:
            return []
        return [ln.strip() for ln in (res.stdout or "").splitlines()
                if ln.strip()]
    except Exception:
        return []


def send_via_taildrop(files: List[str], host: str,
                      timeout: float = 300.0) -> Tuple[bool, str]:
    target = f"{host}:"
    cmd = ["tailscale", "file", "cp", "--verbose",
           "--update-interval", "0s"] + files + [target]
    try:
        res = run(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "taildrop timed out"
    except Exception as e:
        return False, str(e)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip().splitlines()
        return False, detail[0] if detail else "taildrop failed"
    return True, ""


def send_via_croc(files: List[str], code: str = "") -> Tuple[bool, str]:
    cmd = ["croc", "send", "--no-local"] + files
    if code.strip():
        cmd.extend(["--code", code.strip()])
    try:
        res = subprocess.run(cmd)
    except FileNotFoundError:
        return False, "croc not installed"
    return (res.returncode == 0,
            "" if res.returncode == 0 else "croc send failed")


def send_via_scp(files: List[str], host: str, dest: str) -> Tuple[bool, str]:
    remote = f"{host}:{dest}" if dest else f"{host}:"
    cmd = ["scp", "-o", "StrictHostKeyChecking=accept-new",
           "-o", "ServerAliveInterval=15",
           "-o", "ServerAliveCountMax=3"] + files + [remote]
    try:
        res = run(cmd, timeout=600.0)
    except subprocess.TimeoutExpired:
        return False, "scp timed out"
    except FileNotFoundError:
        return False, "scp not installed"
    except Exception as e:
        return False, str(e)
    if res.returncode != 0:
        detail = (res.stderr or "").strip().splitlines()
        return False, detail[0] if detail else "scp failed"
    return True, ""


def split_send_args(words: List[str]) -> Tuple[List[str], List[str]]:
    """Split `drive send` positionals into (existing files, hosts).

    Leading args that exist on disk are files; the first
    non-existent arg starts the host list. This keeps
    `drive send a.zip b.zip bl zb` unambiguous without a `--`
    separator while still erroring clearly when nothing exists.
    """
    files: List[str] = []
    hosts: List[str] = []
    seen_host = False
    for w in words:
        if not seen_host and Path(w).expanduser().exists():
            files.append(w)
        else:
            seen_host = True
            hosts.append(w)
    return files, hosts


def do_send(args: argparse.Namespace) -> int:
    words = list(getattr(args, "files", []) or []) + list(
        getattr(args, "hosts", []) or [])
    files_in, hosts = split_send_args(words)
    files = [str(Path(f).expanduser().resolve()) for f in files_in]
    if not files_in:
        suspect = words[:1]
        err(f"no such file(s): {', '.join(suspect) or '(none given)'}")
        return 1
    is_json = getattr(args, "json", False)
    force = (getattr(args, "via", "") or "").strip().lower()
    dest = (getattr(args, "to", "") or "").strip()
    code = (getattr(args, "code", "") or "").strip()

    if force == "croc" or (not hosts and have_binary("croc")
                           and not force):
        if not have_binary("croc"):
            err("croc is not installed (`drive doctor --install`)")
            return 1
        if hosts:
            # croc relays use codes, not hostnames; say so on
            # stderr so --json stdout stays parseable.
            err(f"ignoring host(s) {', '.join(hosts)}: "
                f"croc sends use a relay code instead")
        if is_json:
            print(json.dumps({"status": "handoff", "via": "croc",
                              "files": files,
                              "hint": "run interactively; croc prints "
                                      "the code for the recipient"}))
            return 0
        ok, detail = send_via_croc(files, code)
        if not ok:
            err(detail or "croc send failed")
            return 1
        print(f"{GREEN}✓ Sent via croc relay{RESET}")
        return 0

    if not hosts:
        err("no destination: `drive send FILE HOST` "
            "(tailnet peer), or install croc for WAN codes")
        return 1
    if force not in ("", "auto", "taildrop", "scp"):
        err(f"unknown --via {force!r} "
            "(auto, taildrop, scp, croc)")
        return 1

    results: List[Dict[str, Any]] = []
    rc = 0
    for host in hosts:
        peer = resolve_peer(host)
        target = peer["name"] if peer else host
        via = "taildrop"
        ok = False
        detail = ""
        if force in ("", "auto", "taildrop") and have_binary("tailscale"):
            if peer is None:
                detail = (f"unknown tailnet peer {host!r}; "
                          f"try `drive send --via scp` for raw SSH")
            elif not peer.get("online", True):
                detail = f"peer {target} is offline on the tailnet"
                if force in ("", "auto") and have_binary("scp"):
                    via = "scp"
                    ok, detail = send_via_scp(files, target, dest)
            else:
                ok, detail = send_via_taildrop(files, target)
                if not ok and force in ("", "auto") \
                        and have_binary("scp"):
                    via = "scp"
                    ok, detail = send_via_scp(files, target, dest)
        elif force == "scp" or not have_binary("tailscale"):
            via = "scp"
            if not have_binary("scp"):
                detail = "neither tailscale nor scp is available"
            else:
                ok, detail = send_via_scp(files, target, dest)
        else:
            detail = f"cannot reach {target} via {force}"
        if not ok:
            rc = 1
        results.append({"host": host, "target": target, "via": via,
                        "ok": ok, "detail": detail,
                        "files": [Path(f).name for f in files]})
    if is_json:
        print(json.dumps({"results": results}, indent=2))
        return rc
    for r in results:
        if r["ok"]:
            print(f"{GREEN}✓ {', '.join(r['files'])} -> "
                  f"{r['target']} via {r['via']}{RESET}")
        else:
            err(f"{r['host']}: {r['detail'] or 'send failed'}")
    return rc


def do_inbox(args: argparse.Namespace) -> int:
    if not have_binary("tailscale"):
        err("tailscale is not installed; no taildrop inbox exists")
        return 1
    dest = Path(getattr(args, "dir", "") or
                home() / "Downloads").expanduser()
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        err(f"cannot create {dest}: {e}")
        return 1
    is_json = getattr(args, "json", False)
    cmd = ["tailscale", "file", "get"]
    conflict = (getattr(args, "conflict", "") or "").strip()
    if conflict in ("skip", "overwrite", "rename"):
        cmd.append(f"--conflict={conflict}")
    if getattr(args, "wait", False):
        cmd.append("--wait")
        timeout = 3600.0
    else:
        timeout = 60.0
    cmd.append(str(dest))
    try:
        res = run(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        err("timed out waiting for taildrop files")
        return 1
    except Exception as e:
        err(f"tailscale file get failed: {e}")
        return 1
    out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    if res.returncode != 0:
        err(out.splitlines()[0] if out else "inbox collection failed")
        return 1
    if is_json:
        print(json.dumps({"status": "collected", "dir": str(dest),
                          "output": out}))
        return 0
    print(f"{GREEN}✓ Taildrop inbox collected into {dest}{RESET}")
    if out:
        print(f"{DIM}{out}{RESET}")
    return 0


# -----------------------------------------------------------------------------
# mount / mounts / umount (sshfs)
# -----------------------------------------------------------------------------
def do_mount(args: argparse.Namespace) -> int:
    try:
        host, remote_path = parse_drive_spec(args.spec)
    except ValueError as e:
        err(str(e))
        return 1
    if not have_binary("sshfs"):
        err("sshfs is not installed (`drive doctor --install`)")
        return 1
    mnt = Path(args.mountpoint).expanduser()
    try:
        mnt.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        err(f"cannot create {mnt}: {e}")
        return 1
    if is_mounted(str(mnt)):
        err(f"{mnt} is already a mountpoint")
        return 1
    persist = bool(getattr(args, "persist", False))
    watch = bool(getattr(args, "watch", False))
    ro = bool(getattr(args, "ro", False))
    is_json = getattr(args, "json", False)
    allow_other = bool(getattr(args, "allow_other", False))
    opts = sshfs_options(ro=ro, allow_other=allow_other)
    cmd = ["sshfs", sshfs_source(host, remote_path), str(mnt),
           "-o", opts]
    try:
        res = run(cmd, timeout=60.0)
    except Exception as e:
        err(f"sshfs failed: {e}")
        return 1
    if res.returncode != 0:
        detail = (res.stderr or "").strip().splitlines()
        err(f"sshfs failed: {detail[0] if detail else 'unknown error'}")
        return 1
    if not is_mounted(str(mnt)):
        err(f"sshfs exited 0 but {mnt} is not mounted; "
            f"check `ssh {host} true`")
        return 1
    unit = ""
    if persist:
        unit = mount_unit_name(mnt)
        try:
            write_mount_unit(unit, host, remote_path, mnt, ro=ro)
            run(["systemctl", "--user", "daemon-reload"], timeout=15.0)
            run(["systemctl", "--user", "enable", unit], timeout=15.0)
        except Exception as e:
            err(f"mounted, but persistence failed: {e}")
            return 1
    mounts = load_mounts()
    mounts[str(mnt.resolve())] = {
        "host": host, "remote_path": remote_path,
        "mountpoint": str(mnt.resolve()), "unit": unit,
        "persist": persist, "watch": watch, "ro": ro,
        "allow_other": allow_other, "created": int(time.time()),
    }
    save_mounts(mounts)
    if is_json:
        print(json.dumps({"status": "mounted", "host": host,
                          "remote_path": remote_path,
                          "mountpoint": str(mnt.resolve()),
                          "unit": unit, "persist": persist,
                          "watch": watch, "ro": ro}))
        return 0
    print(f"{GREEN}✓ Mounted {host}:{remote_path} -> {mnt}{RESET}")
    if persist:
        print(f"  {DIM}persistent via user unit {unit}{RESET}")
    if watch:
        print(f"  {DIM}watched by `drive watch`{RESET}")
    return 0


def do_mounts(args: argparse.Namespace) -> int:
    mounts = load_mounts()
    rows = []
    for key, rec in sorted(mounts.items()):
        mnt = rec.get("mountpoint", key)
        rows.append({
            "host": rec.get("host", ""),
            "remote_path": rec.get("remote_path", ""),
            "mountpoint": mnt,
            "mounted": is_mounted(mnt),
            "persist": bool(rec.get("persist", False)),
            "watch": bool(rec.get("watch", False)),
            "ro": bool(rec.get("ro", False)),
            "unit": rec.get("unit", ""),
        })
    if getattr(args, "json", False):
        print(json.dumps({"mounts": rows}, indent=2))
        return 0
    if not rows:
        print(f"{DIM}No managed drives. "
              f"`drive mount HOST:PATH MOUNTPOINT` adds one.{RESET}")
        return 0
    print(f"\n{BOLD}{'MOUNTPOINT':<32} {'STATE':<8} "
          f"{'SOURCE'}{RESET}")
    for r in rows:
        state = (f"{GREEN}mounted{RESET}" if r["mounted"]
                 else f"{YELLOW}down{RESET}")
        tags = []
        if r["ro"]:
            tags.append("ro")
        if r["persist"]:
            tags.append("persist")
        if r["watch"]:
            tags.append("watch")
        tag = f"{DIM} [{', '.join(tags)}]{RESET}" if tags else ""
        print(f"  {CYAN}{r['mountpoint']:<30}{RESET} {state:<8} "
              f"{r['host']}:{r['remote_path']}{tag}")
    print()
    return 0


def unmount_path(mnt: str, lazy_fallback: bool = False) -> Tuple[bool, str]:
    """Unmount a FUSE/sshfs mountpoint, returning (ok, error_detail)."""
    if not is_mounted(mnt):
        return True, ""
    fusermount = (shutil.which("fusermount3")
                  or shutil.which("fusermount"))
    cmds = []
    if fusermount:
        cmds.append([fusermount, "-u", mnt])
        if lazy_fallback:
            cmds.append([fusermount, "-uz", mnt])
    cmds.append(["umount", mnt])
    last_detail = ""
    for cmd in cmds:
        try:
            res = run(cmd, timeout=30.0)
        except FileNotFoundError:
            continue
        except Exception as e:
            last_detail = str(e)
            continue
        if res.returncode == 0 or not is_mounted(mnt):
            return True, ""
        lines = (res.stderr or "").strip().splitlines()
        last_detail = lines[0] if lines else "umount failed"
    return False, last_detail or f"could not unmount {mnt}"


def _umount_one(mnt: str, remove: bool, is_json: bool) -> int:
    unmounted, last_detail = unmount_path(mnt)
    mounts = load_mounts()
    key = None
    for k, rec in mounts.items():
        if k == mnt or rec.get("mountpoint") == mnt:
            key = k
            break
    unit = mounts[key].get("unit", "") if key else ""
    if unit and (remove or not mounts.get(key, {}).get("persist")):
        try:
            run(["systemctl", "--user", "disable", unit], timeout=15.0)
            unit_path = systemd_unit_path(unit)
            if unit_path.exists():
                unit_path.unlink()
            run(["systemctl", "--user", "daemon-reload"], timeout=15.0)
        except Exception:
            pass
        unit = ""
    if key and remove:
        del mounts[key]
        save_mounts(mounts)
    elif key:
        mounts[key]["unit"] = unit
        save_mounts(mounts)
    if not unmounted:
        err(last_detail or f"could not unmount {mnt}")
        return 1
    if is_json:
        print(json.dumps({"status": "unmounted", "mountpoint": mnt,
                          "forgotten": bool(remove and key)}))
        return 0
    print(f"{GREEN}✓ Unmounted {mnt}{RESET}"
          + (f"{DIM} (forgotten){RESET}" if remove and key else ""))
    return 0


def do_umount(args: argparse.Namespace) -> int:
    is_json = getattr(args, "json", False)
    remove = bool(getattr(args, "remove", False))
    watched = bool(getattr(args, "watched", False))
    if watched:
        mounts = load_mounts()
        targets = [rec.get("mountpoint", k) for k, rec in sorted(mounts.items())
                   if rec.get("watch")]
        rc = 0
        results = []
        for target in targets:
            ok, detail = unmount_path(target, lazy_fallback=True)
            results.append({"mountpoint": target, "unmounted": ok,
                            "error": detail})
            if not ok:
                rc = 1
        if is_json:
            print(json.dumps({"results": results}))
        elif not targets:
            print(f"{DIM}No watched drives to unmount.{RESET}")
        else:
            for r in results:
                if r["unmounted"]:
                    print(f"{GREEN}✓ Unmounted {r['mountpoint']}{RESET}")
                else:
                    err(r["error"])
        return rc
    raw_mnt = (getattr(args, "mountpoint", "") or "").strip()
    if not raw_mnt:
        err("mountpoint is required (or pass --watched)")
        return 1
    mnt = str(Path(raw_mnt).expanduser().resolve())
    return _umount_one(mnt, remove=remove, is_json=is_json)


def seed_watched_mounts(hostname: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Seed per-host default watched mounts from FLEET_PEERS_FILE into drive_mounts.json."""
    mounts = load_mounts()
    if not FLEET_PEERS_FILE.exists():
        return mounts
    data = load_json(FLEET_PEERS_FILE, {})
    nodes = data.get("nodes", {}) if isinstance(data, dict) else {}
    host_key = (hostname or socket.gethostname()).split(".")[0]
    node_cfg = nodes.get(host_key, {}) if isinstance(nodes, dict) else {}
    peer_list = node_cfg.get("mount_peers", []) if isinstance(node_cfg, dict) else []
    changed = False
    for entry in peer_list:
        if not isinstance(entry, dict):
            continue
        peer_host = str(entry.get("host", "")).strip()
        remote_path = str(entry.get("remote_path", "~")).strip() or "~"
        raw_mnt = str(entry.get("mountpoint", "")).strip()
        if not peer_host or not raw_mnt:
            continue
        mnt = str(Path(raw_mnt).expanduser().resolve())
        if mnt not in mounts:
            mounts[mnt] = {
                "host": peer_host,
                "remote_path": remote_path,
                "mountpoint": mnt,
                "unit": "",
                "persist": False,
                "watch": True,
                "ro": bool(entry.get("ro", True)),
                "allow_other": bool(entry.get("allow_other", False)),
                "seeded": True,
                "created": int(time.time()),
            }
            changed = True
    if changed:
        save_mounts(mounts)
    return mounts


def peer_ssh_reachable(host: str, timeout: float = 5.0) -> bool:
    """Return True if host responds to non-interactive SSH."""
    if not have_binary("ssh"):
        return False
    try:
        res = run([
            "ssh",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={int(max(1, timeout))}",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ProxyCommand=none",
            host, "true",
        ], timeout=timeout + 3.0)
        return res.returncode == 0
    except Exception:
        return False


def _notify(title: str, body: str = "", urgency: str = "NORMAL",
            tags: Optional[List[str]] = None) -> None:
    """Post a centralized PiX OS notification (best-effort, headless-safe)."""
    try:
        from notify.post import post as notify_post
        notify_post(title, body, app="drive", urgency=urgency,
                    tags=tags or ["drive"])
    except Exception:
        pass


def watch_step(mounts: Dict[str, Dict[str, Any]],
               emit_notify: bool = False) -> List[Dict[str, str]]:
    """Reconcile all watched mounts once: mount if reachable, unmount if offline."""
    results: List[Dict[str, str]] = []
    for key, rec in sorted(mounts.items()):
        if not rec.get("watch"):
            continue
        host = str(rec.get("host", "")).strip()
        remote_path = str(rec.get("remote_path", "~")).strip() or "~"
        mnt = str(rec.get("mountpoint", key))
        if not host or not mnt:
            continue
        currently_mounted = is_mounted(mnt)
        if peer_ssh_reachable(host):
            if currently_mounted:
                results.append({"mountpoint": mnt, "host": host, "action": "ok"})
                continue
            try:
                Path(mnt).mkdir(parents=True, exist_ok=True)
                opts = sshfs_options(
                    ro=bool(rec.get("ro", False)),
                    allow_other=bool(rec.get("allow_other", False)),
                )
                res = run(["sshfs", sshfs_source(host, remote_path), mnt, "-o", opts],
                          timeout=60.0)
                if res.returncode == 0 and is_mounted(mnt):
                    results.append({"mountpoint": mnt, "host": host, "action": "mounted"})
                    if emit_notify:
                        _notify("Peer connected", f"{host} mounted at {mnt}",
                                urgency="LOW", tags=["drive", "mount", "sync"])
                else:
                    results.append({"mountpoint": mnt, "host": host, "action": "mount_failed"})
                    if emit_notify:
                        _notify("Peer mount failed", f"{host} -> {mnt}",
                                urgency="HIGH", tags=["drive", "mount", "error"])
            except Exception:
                results.append({"mountpoint": mnt, "host": host, "action": "mount_failed"})
                if emit_notify:
                    _notify("Peer mount failed", f"{host} -> {mnt}",
                            urgency="HIGH", tags=["drive", "mount", "error"])
        else:
            if currently_mounted:
                ok, _ = unmount_path(mnt, lazy_fallback=True)
                action = "unmounted" if ok else "unmount_failed"
                results.append({"mountpoint": mnt, "host": host, "action": action})
                if emit_notify and ok:
                    _notify("Peer disconnected", f"{host} offline — unmounted {mnt}",
                            urgency="NORMAL", tags=["drive", "mount", "sync"])
            else:
                results.append({"mountpoint": mnt, "host": host, "action": "offline"})
    return results


def do_watch(args: argparse.Namespace) -> int:
    interval = max(5, int(getattr(args, "interval", 60)))
    once = bool(getattr(args, "once", False))
    no_seed = bool(getattr(args, "no_seed", False))
    is_json = bool(getattr(args, "json", False))
    if not no_seed:
        seed_watched_mounts()
    if once:
        results = watch_step(load_mounts(), emit_notify=False)
        if is_json:
            print(json.dumps({"results": results}, indent=2))
        else:
            for r in results:
                print(f"  {r['host']} -> {r['mountpoint']}: {r['action']}")
        return 0
    print(f"drive watch started (interval={interval}s)", flush=True)
    while True:
        mounts = load_mounts()
        for r in watch_step(mounts, emit_notify=True):
            if r["action"] in ("mounted", "unmounted", "mount_failed", "unmount_failed"):
                print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                      f"{r['host']} ({r['mountpoint']}): {r['action']}", flush=True)
        time.sleep(interval)


def do_tui(args: argparse.Namespace) -> int:
    try:
        from drive import tui as drive_tui
    except ImportError:
        import tui as drive_tui
    return drive_tui.run_tui()


# -----------------------------------------------------------------------------
# up / down / remotes (rclone)
# -----------------------------------------------------------------------------
def rclone_cmd(args: List[str], timeout: float = 600.0,
               stream: bool = False) -> int:
    if stream:
        try:
            return subprocess.run(["rclone"] + args).returncode
        except FileNotFoundError:
            err("rclone is not installed (`drive doctor --install`)")
            return 1
    try:
        res = run(["rclone"] + args, timeout=timeout)
    except FileNotFoundError:
        err("rclone is not installed (`drive doctor --install`)")
        return 1
    except subprocess.TimeoutExpired:
        err("rclone timed out")
        return 1
    if res.returncode != 0:
        detail = (res.stderr or "").strip().splitlines()
        err(detail[0] if detail else "rclone failed")
        return res.returncode or 1
    out = (res.stdout or "").strip()
    if out:
        print(out)
    return 0


def do_up(args: argparse.Namespace) -> int:
    if not have_binary("rclone"):
        err("rclone is not installed (`drive doctor --install`)")
        return 1
    src = Path(args.source).expanduser()
    if not src.exists():
        err(f"no such path: {args.source}")
        return 1
    remote = (args.remote or "").strip()
    if ":" not in remote:
        err(f"invalid remote {remote!r}: expected REMOTE:PATH "
            f"(`drive remotes` lists remotes)")
        return 1
    if src.is_file() and remote.endswith("/"):
        remote = f"{remote}{src.name}"
    cmd = ["copyto" if src.is_file() else "copy",
           str(src), remote, "--progress"]
    extra = (getattr(args, "extra", "") or "").strip()
    if extra:
        import shlex as _shlex
        cmd.extend(_shlex.split(extra))
    rc = rclone_cmd(cmd, stream=not getattr(args, "json", False))
    if rc == 0 and getattr(args, "json", False):
        print(json.dumps({"status": "uploaded",
                          "source": str(src), "remote": remote}))
    elif rc == 0:
        print(f"{GREEN}✓ Uploaded {src} -> {remote}{RESET}")
    return rc


def do_down(args: argparse.Namespace) -> int:
    if not have_binary("rclone"):
        err("rclone is not installed (`drive doctor --install`)")
        return 1
    remote = (args.remote or "").strip()
    if ":" not in remote:
        err(f"invalid remote {remote!r}: expected REMOTE:PATH")
        return 1
    dest = Path(args.dest).expanduser()
    cmd = ["copyto", remote, str(dest), "--progress"]
    extra = (getattr(args, "extra", "") or "").strip()
    if extra:
        import shlex as _shlex
        cmd.extend(_shlex.split(extra))
    rc = rclone_cmd(cmd, stream=not getattr(args, "json", False))
    if rc == 0 and getattr(args, "json", False):
        print(json.dumps({"status": "downloaded",
                          "remote": remote,
                          "dest": str(dest)}))
    elif rc == 0:
        print(f"{GREEN}✓ Downloaded {remote} -> {dest}{RESET}")
    return rc


def do_remotes(args: argparse.Namespace) -> int:
    remotes = rclone_remotes()
    if getattr(args, "json", False):
        print(json.dumps(
            {"remotes": remotes,
             "available": have_binary("rclone")}, indent=2))
        return 0
    if not have_binary("rclone"):
        err("rclone is not installed (`drive doctor --install`)")
        return 1
    if not remotes:
        print(f"{DIM}No rclone remotes configured. "
              f"Run `rclone config` to add one.{RESET}")
        return 0
    print(f"\n{BOLD}RCLONE REMOTES{RESET}")
    for r in remotes:
        print(f"  {CYAN}{r}{RESET}")
    print()
    return 0


# -----------------------------------------------------------------------------
# peers / doctor (+ installer)
# -----------------------------------------------------------------------------
def do_peers(args: argparse.Namespace) -> int:
    if not have_binary("tailscale"):
        err("tailscale is not installed")
        return 1
    peers = tailscale_peers(
        online_only=bool(getattr(args, "online", False)))
    targets = set(taildrop_targets())
    rows = []
    for p in peers:
        rows.append({**p, "taildrop": p["name"] in targets
                     or p["dns"] in targets
                     or f"{p['name']}:" in targets})
    if getattr(args, "json", False):
        print(json.dumps({"peers": rows,
                          "self_dns": self_dns_name()}, indent=2))
        return 0
    if not rows:
        print(f"{DIM}No tailnet peers visible.{RESET}")
        return 0
    print(f"\n{BOLD}{'PEER':<24} {'IP':<16} {'STATUS':<8} "
          f"{'TAILDROP'}{RESET}")
    for r in rows:
        status = (f"{GREEN}online{RESET}" if r["online"]
                  else f"{DIM}offline{RESET}")
        td = f"{GREEN}yes{RESET}" if r["taildrop"] else f"{DIM}no{RESET}"
        print(f"  {CYAN}{r['name']:<22}{RESET} {r['ip']:<16} "
              f"{status:<8} {td}")
    print()
    return 0


INSTALL_RECIPES: Dict[str, Dict[str, str]] = {
    "croc": {
        "arch": "sudo pacman -S --needed croc",
        "debian": "sudo apt install -y croc",
        "fedora": "sudo dnf install -y croc",
        "generic": "curl https://getcroc.schollz.com | bash",
    },
    "rclone": {
        "arch": "sudo pacman -S --needed rclone",
        "debian": "sudo apt install -y rclone",
        "fedora": "sudo dnf install -y rclone",
        "generic": "curl https://rclone.org/install.sh | sudo bash",
    },
    "sshfs": {
        "arch": "sudo pacman -S --needed sshfs",
        "debian": "sudo apt install -y sshfs",
        "fedora": "sudo dnf install -y fuse-sshfs",
        "generic": "# install sshfs via your distro package manager",
    },
    "tailscale": {
        "arch": "sudo pacman -S --needed tailscale",
        "debian": "curl -fsSL https://tailscale.com/install.sh | sh",
        "fedora": "curl -fsSL https://tailscale.com/install.sh | sh",
        "generic": "curl -fsSL https://tailscale.com/install.sh | sh",
    },
}


def detect_distro_family() -> str:
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8")
    except OSError:
        return "generic"
    low = text.lower()
    if "id_like=" in low and "arch" in low:
        return "arch"
    if low.startswith("id=arch") or "\nid=arch" in low:
        return "arch"
    if "debian" in low or "ubuntu" in low:
        return "debian"
    if "fedora" in low or "rhel" in low or "centos" in low:
        return "fedora"
    return "generic"


def install_missing(dry_run: bool = False) -> int:
    family = detect_distro_family()
    missing = [tool for tool in ("tailscale", "sshfs", "rclone", "croc")
               if not have_binary(tool)]
    if not missing:
        print(f"{GREEN}✓ All drive transports are installed.{RESET}")
        return 0
    print(f"{BOLD}Missing transports:{RESET} {', '.join(missing)} "
          f"{DIM}(distro family: {family}){RESET}")
    rc = 0
    for tool in missing:
        recipe = INSTALL_RECIPES[tool].get(
            family, INSTALL_RECIPES[tool]["generic"])
        print(f"\n{CYAN}$ {recipe}{RESET}  {DIM}[{tool}]{RESET}")
        if dry_run:
            continue
        try:
            res = subprocess.run(recipe, shell=True)
        except Exception as e:
            err(f"{tool}: install failed: {e}")
            rc = 1
            continue
        if res.returncode != 0:
            err(f"{tool}: installer exited {res.returncode}")
            rc = 1
        elif not have_binary(tool):
            err(f"{tool}: still not on PATH after install")
            rc = 1
        else:
            print(f"{GREEN}✓ {tool} installed{RESET}")
    return rc


def do_doctor(args: argparse.Namespace) -> int:
    if getattr(args, "install", False):
        return install_missing(
            dry_run=bool(getattr(args, "dry_run", False)))
    report = doctor_report()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return 0
    print(f"\n{BOLD}drive doctor — transport readiness{RESET}\n")
    ts = report["tailscale"]
    mark = GREEN + "✓" + RESET if ts["available"] else RED + "✗" + RESET
    state = ""
    if ts["available"]:
        state = (f"{GREEN}running{RESET} as {CYAN}{ts.get('self')}{RESET} "
                 f"({ts.get('peers_online', 0)}/{ts.get('peers', 0)} "
                 f"peers online)" if ts["online"]
                 else f"{YELLOW}installed, tailnet down{RESET}")
    print(f"  [{mark}] tailscale   {state or 'not installed'}")
    sshfs = report["sshfs"]
    mark = (GREEN + "✓" + RESET if sshfs["available"]
            else RED + "✗" + RESET)
    print(f"  [{mark}] sshfs       "
          f"{'ready' if sshfs['available'] else 'not installed'}")
    rc = report["rclone"]
    mark = GREEN + "✓" + RESET if rc["available"] else RED + "✗" + RESET
    detail = (f"{len(rc['remotes'])} remote(s): "
              f"{', '.join(rc['remotes'])}"
              if rc["available"] and rc["remotes"]
              else ("ready (no remotes yet — `rclone config`)"
                    if rc["available"] else "not installed"))
    print(f"  [{mark}] rclone      {detail}")
    croc = report["croc"]
    mark = GREEN + "✓" + RESET if croc["available"] else YELLOW + "○" + RESET
    print(f"  [{mark}] croc        "
          f"{'ready (WAN relay)' if croc['available'] else 'optional — WAN relay for non-tailnet recipients'}")
    print(f"\n  shares: {report['shares']['active']} active, "
          f"mounts: {report['mounts']['managed']} managed")
    if not (ts["available"] and sshfs["available"]
            and rc["available"]):
        print(f"\n{DIM}Install the gaps with: "
              f"drive doctor --install{RESET}")
    print()
    return 0


# -----------------------------------------------------------------------------
# Argument parser & entrypoint
# -----------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = HintParser(
        prog="drive",
        description="drive — PiX OS network drive, P2P share "
                    "& cloud upload engine.",
    )
    sub = parser.add_subparsers(dest="subcommand", help="subcommands",
                                parser_class=HintParser)

    p = sub.add_parser("share", aliases=["serve"],
                       help="Share a file/dir over HTTPS "
                            "(tailnet default)")
    p.add_argument("path", help="File or directory to share")
    p.add_argument("--name", default="",
                   help="Share name (default: basename)")
    scope = p.add_mutually_exclusive_group()
    scope.add_argument("--tailnet", action="store_true",
                       help="Private to your tailnet (default)")
    scope.add_argument("--funnel", "--public", action="store_true",
                       dest="funnel",
                       help="PUBLIC internet via tailscale funnel")
    scope.add_argument("--wan", action="store_true",
                       help="WAN relay (croc) for non-tailnet recipients")
    p.add_argument("--port", type=int, default=0,
                   help="Loopback port for the local server (auto)")
    p.add_argument("--code", default="",
                   help="WAN: croc code to offer (else random)")
    p.add_argument("-y", "--yes", action="store_true",
                   help="Skip tailscale confirmation prompts")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("shares", aliases=["ls"],
                       help="List active shares")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("unshare", help="Stop one share")
    p.add_argument("name", help="Share name")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("send", help="P2P copy files to tailnet peers "
                                    "(taildrop, scp fallback)")
    p.add_argument("files", nargs="+",
                   help="File(s) to send, then destination peer(s): "
                        "drive send FILE [FILE...] HOST [HOST...]")
    p.add_argument("hosts", nargs="*",
                   help=argparse.SUPPRESS)
    p.add_argument("--via", default="",
                   choices=["", "auto", "taildrop", "scp", "croc"],
                   help="Force one transport (default: auto)")
    p.add_argument("--to", default="",
                   help="scp fallback destination dir on the peer")
    p.add_argument("--code", default="",
                   help="croc code to offer (else random)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("receive", aliases=["recv"],
                       help="Receive a WAN relay transfer (croc)")
    p.add_argument("code", nargs="?",
                   help="croc code (else prompt interactively)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("inbox", help="Collect arrived taildrop files")
    p.add_argument("--dir", default="",
                   help="Destination dir (default: ~/Downloads)")
    p.add_argument("--conflict", default="skip",
                   choices=["skip", "overwrite", "rename"],
                   help="Same-name behavior (default: skip)")
    p.add_argument("--wait", action="store_true",
                   help="Wait up to an hour for a file to arrive")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("mount", help="Mount HOST:PATH via sshfs")
    p.add_argument("spec", help="HOST:PATH (e.g. bl:~/Media)")
    p.add_argument("mountpoint", help="Local mountpoint dir")
    p.add_argument("--persist", action="store_true",
                   help="Keep mounted across reboots (user unit)")
    p.add_argument("--watch", action="store_true",
                   help="Auto-mount when reachable / unmount when offline via `drive watch`")
    p.add_argument("--ro", action="store_true",
                   help="Mount read-only")
    p.add_argument("--allow-other", action="store_true",
                   help="sshfs allow_other (needs user_allow_other)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("mounts", help="List managed drives")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("umount", aliases=["unmount"],
                       help="Unmount one drive (or all --watched)")
    p.add_argument("mountpoint", nargs="?", default="",
                   help="Local mountpoint dir")
    p.add_argument("--watched", action="store_true",
                   help="Unmount all watched drives")
    p.add_argument("--remove", action="store_true",
                   help="Forget the drive (drop unit + record)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("watch",
                       help="Watch peer mounts: mount when online, unmount when offline")
    p.add_argument("--interval", type=int, default=60,
                   help="Poll interval in seconds (default: 60)")
    p.add_argument("--once", action="store_true",
                   help="Run one reconcile pass and exit")
    p.add_argument("--no-seed", action="store_true",
                   help="Do not seed defaults from fleet-peers.json")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("up", aliases=["upload", "put"],
                       help="Upload a file/dir via rclone")
    p.add_argument("source", help="Local file or dir")
    p.add_argument("remote", help="REMOTE:PATH (see drive remotes)")
    p.add_argument("--extra", default="",
                   help="Extra rclone flags, quoted (e.g. '--bwlimit 5M')")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("down", aliases=["download", "get"],
                       help="Download via rclone")
    p.add_argument("remote", help="REMOTE:PATH")
    p.add_argument("dest", help="Local destination")
    p.add_argument("--extra", default="",
                   help="Extra rclone flags, quoted")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("remotes", help="List rclone remotes")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("peers", help="List tailnet peers + taildrop reach")
    p.add_argument("--online", action="store_true",
                   help="Only online peers")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("doctor", help="Probe transport readiness")
    p.add_argument("--install", action="store_true",
                   help="Install missing transports")
    p.add_argument("--dry-run", action="store_true",
                   help="With --install: print recipes only")
    p.add_argument("--json", action="store_true")

    sub.add_parser("tui", help="Interactive oversight TUI for mounts, shares & peers")
    return parser


def do_receive(args: argparse.Namespace) -> int:
    if not have_binary("croc"):
        err("croc is not installed (`drive doctor --install`)")
        return 1
    is_json = getattr(args, "json", False)
    code = (getattr(args, "code", "") or "").strip()
    if is_json:
        print(json.dumps({"status": "handoff", "via": "croc",
                          "code": code,
                          "hint": "run interactively; croc prompts "
                                  "for confirmation"}))
        return 0
    cmd = ["croc"] + ([code] if code else [])
    try:
        return subprocess.run(cmd).returncode
    except FileNotFoundError:
        err("croc is not installed (`drive doctor --install`)")
        return 1


DISPATCH = {
    "share": do_share,
    "serve": do_share,
    "shares": do_shares,
    "ls": do_shares,
    "unshare": do_unshare,
    "send": do_send,
    "receive": do_receive,
    "recv": do_receive,
    "inbox": do_inbox,
    "mount": do_mount,
    "mounts": do_mounts,
    "umount": do_umount,
    "unmount": do_umount,
    "watch": do_watch,
    "up": do_up,
    "upload": do_up,
    "put": do_up,
    "down": do_down,
    "download": do_down,
    "get": do_down,
    "remotes": do_remotes,
    "peers": do_peers,
    "doctor": do_doctor,
    "tui": do_tui,
}


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = getattr(args, "subcommand", None)
    if not cmd:
        parser.print_help()
        return 0
    fn = DISPATCH.get(cmd)
    if fn is None:
        parser.print_help()
        return 1
    try:
        return fn(args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
