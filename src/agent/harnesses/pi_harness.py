#!/usr/bin/env python3
"""
pi_harness.py - Pi CLI (pi) Harness Implementation for PiX OS.
Standardizes lifecycle hooks, auth injection, socket supervision, delivery protocols,
and autonomous 5-point troubleshooting with auto-remediation for Pi.
"""

import os
import json
import shutil
import subprocess
from typing import Dict, Any, Tuple, List, Optional

from agent.harnesses.base import BaseHarness

REAL_HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
PIX_KEYS_FILE = os.path.join(REAL_HOME, ".config", "pix", "keys.json")
TMUX_SOCKET_DIR = os.path.join(REAL_HOME, ".config", "tmux", "sockets")
PI_AUTH_FILE = os.path.join(REAL_HOME, ".pi", "agent", "auth.json")


def _load_pi_auth(auth_path=None):
    try:
        with open(auth_path or PI_AUTH_FILE, "r",
                  encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _find_pi_bin() -> Optional[str]:
    """Locate the pi binary."""
    which_pi = shutil.which("pi")
    if which_pi:
        return which_pi

    candidates = [
        os.path.join(REAL_HOME, ".local", "bin", "pi"),
        "/usr/local/bin/pi",
        "/usr/bin/pi",
    ]
    for c in candidates:
        if os.path.exists(c) and os.access(c, os.X_OK):
            return c
    return None


def _get_tmux_socket_path(socket_name: str = "pi") -> str:
    """Resolve full socket path for tmux."""
    return os.path.join(TMUX_SOCKET_DIR, socket_name)


class PiHarness(BaseHarness):
    name = "pi"
    provider = "google"
    default_socket = "pi"
    interview_command = "/grill-me"

    def probe(self, account: Optional[str] = None) -> Tuple[bool, str]:
        bin_path = _find_pi_bin()
        if not bin_path:
            return False, "Binary 'pi' not found in PATH"

        if account and os.path.exists(PIX_KEYS_FILE):
            try:
                with open(PIX_KEYS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    accts = data.get("accounts", {})
                    if account not in accts:
                        return False, f"Account '{account}' not configured in pix keys.json"
            except Exception as e:
                return False, f"Error reading pix keys.json: {e}"

        return True, f"Pi harness ready ({bin_path})"

    def doctor(self, fix: bool = False) -> Dict[str, Any]:
        fixes_applied = []
        checks = {}

        # 1. Binary & PATH
        bin_path = _find_pi_bin()
        if bin_path:
            checks["binary"] = {"status": "ok", "path": bin_path}
        else:
            checks["binary"] = {"status": "fail", "detail": "Binary 'pi' not found in PATH"}

        # 2. Auth & Quota Headroom
        auth_status = "unknown"
        auth_detail = ""
        resolved_acct = None
        if os.path.exists(PIX_KEYS_FILE):
            try:
                with open(PIX_KEYS_FILE, "r", encoding="utf-8") as f:
                    kdata = json.load(f)
                    accts = kdata.get("accounts", {})
                    google_accts = [
                        k for k, v in accts.items()
                        if v.get("provider") in ("google", "gemini") or "@gmail.com" in k
                    ]
                    if google_accts:
                        resolved_acct = google_accts[0]
                        auth_status = "ok"
                        auth_detail = f"Found {len(google_accts)} Google/Gemini account(s): {', '.join(google_accts)}"
                    else:
                        auth_status = "degraded"
                        auth_detail = "No Google/Gemini accounts found in keys.json"
            except Exception as e:
                auth_status = "fail"
                auth_detail = f"Failed to parse keys.json: {e}"
        else:
            auth_status = "fail"
            auth_detail = "pix keys.json missing"

        checks["auth"] = {
            "status": auth_status,
            "account": resolved_acct,
            "detail": auth_detail
        }

        # 3. Tmux Socket & Live Panes
        sock_path = _get_tmux_socket_path(self.default_socket)
        sock_dir = os.path.dirname(sock_path)
        if not os.path.exists(sock_dir) and fix:
            os.makedirs(sock_dir, exist_ok=True)
            fixes_applied.append(f"Created tmux socket directory {sock_dir}")

        panes_count = 0
        sock_status = "ok"
        sock_detail = "Socket available"
        if os.path.exists(sock_path):
            res = subprocess.run(
                ["tmux", "-S", sock_path, "list-sessions"],
                capture_output=True, text=True
            )
            if res.returncode == 0:
                lines = [l for l in res.stdout.splitlines() if l.strip()]
                panes_count = len(lines)
                sock_detail = f"{panes_count} active tmux session(s)"
            else:
                sock_status = "degraded"
                sock_detail = "Stale socket file detected"
                if fix:
                    try:
                        os.remove(sock_path)
                        fixes_applied.append(f"Removed stale socket file {sock_path}")
                        sock_status = "ok"
                        sock_detail = "Stale socket removed"
                    except Exception as e:
                        sock_detail = f"Failed to clean stale socket: {e}"

        checks["socket"] = {
            "status": sock_status,
            "socket_path": sock_path,
            "active_sessions": panes_count,
            "detail": sock_detail
        }

        # 4. Proxy Pipeline
        checks["proxy"] = {
            "status": "ok",
            "detail": "Pi harness uses direct Google Gemini API endpoints"
        }

        # 5. Delivery Protocol & Slash Command
        checks["delivery"] = {
            "status": "ok",
            "interview_command": self.interview_command,
            "protocol": "split_paste_buffer"
        }

        # Overall Status
        has_fail = any(c.get("status") == "fail" for c in checks.values())
        has_degraded = any(c.get("status") == "degraded" for c in checks.values())
        overall = "failing" if has_fail else ("degraded" if has_degraded else "ok")

        return {
            "harness": self.name,
            "provider": self.provider,
            "overall_status": overall,
            "checks": checks,
            "fixes_applied": fixes_applied,
        }

    def build_launch_cmd(
        self,
        session_name: str,
        prompt: Optional[str] = None,
        account: Optional[str] = None,
        workdir: Optional[str] = None,
        auto: bool = False,
        hat: Optional[str] = None,
        **kwargs
    ) -> List[str]:
        pix_bin = shutil.which("pix") or os.path.join(REAL_HOME, ".local", "bin", "pix")
        cmd = [pix_bin, "run", self.name]
        if account:
            cmd.append(account)
        cmd.extend(["--name", session_name])
        if workdir:
            cmd.extend(["--dir", workdir])
        if auto:
            cmd.append("--auto")
        if hat:
            cmd.extend(["--hat", hat])
        if prompt:
            cmd.append("--")
            cmd.append(prompt)
        return cmd

    def preflight_gate(self, provider=None, auth=None,
                       auth_path=None) -> Tuple[bool, str]:
        """Pre-flight credential gate (mirrors the Muse quota
        gate): refuse launch when the direct-API provider has no
        usable key. Never raises; fails closed."""
        try:
            data = auth if auth is not None else _load_pi_auth(
                auth_path)
            if not provider:
                providers = [p for p, e in data.items()
                             if isinstance(e, dict)
                             and (e.get("key") or "").strip()]
                if providers:
                    return True, "pi ready via %s" % ", ".join(
                        sorted(providers))
                return False, "pi has no credentials for any provider"
            entry = data.get(provider) or {}
            key = (entry.get("key") or "").strip() \
                if isinstance(entry, dict) else ""
            if not key:
                return False, ("pi has no credentials for "
                               "provider '%s'") % provider
            return True, "pi ready via %s (%s)" % (
                provider, entry.get("type", "api_key"))
        except Exception as e:
            return False, "pi preflight failed: %s" % e

    def deliver_keys(
        self,
        session: str,
        text: str,
        socket: Optional[str] = None,
        raw: bool = False
    ) -> bool:
        sock_name = socket or self.default_socket
        sock_path = _get_tmux_socket_path(sock_name)
        if not os.path.exists(sock_path):
            return False

        payload = text if raw else (text + "\n")
        res = subprocess.run(
            ["tmux", "-S", sock_path, "send-keys", "-t", session, payload],
            capture_output=True, text=True
        )
        return res.returncode == 0
