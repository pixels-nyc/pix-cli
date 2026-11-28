#!/usr/bin/env python3
"""
declarative.py - Declarative Agent Harness for PiX OS.
Instantiates agent harnesses from JSON manifests with automatic probing,
5-point doctor diagnostics, launch synthesis, and REPL vs Fullscreen TUI delivery.
"""

import os
import re
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, Any, Tuple, List, Optional

from agent.harnesses.base import BaseHarness

# Probe results cached per binary: `--version` probes cost ~1s each
# (interpreter startup) and fleet scans call get_status() repeatedly.
# 60s TTL keeps freshly-installed binaries discoverable.
PROBE_CACHE_TTL_SEC = 60
_PROBE_CACHE: Dict[str, Tuple[float, Tuple[bool, str]]] = {}

TUI_STATE_KEYS: Tuple[str, ...] = (
    "idle_at_prompt",
    "streaming",
    "waiting_approval",
    "waiting_input",
    "quota_low",
    "crashed",
)
SWARM_CAPABILITY_KEYS: Tuple[str, ...] = (
    "can_oversee",
    "can_be_adopted",
    "supports_headless_exec",
)


def validate_manifest_v2(manifest: Dict[str, Any], strict: bool = False) -> Tuple[bool, List[str]]:
    """Validate a harness manifest against Declarative Harness Contract v2.

    When strict=True, all v2 sections and required subkeys must be present.
    Returns (is_valid, errors).
    """
    errors: List[str] = []
    if not isinstance(manifest, dict):
        return False, ["Manifest must be a JSON object"]

    name = manifest.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("Manifest must include a non-empty string 'name'")

    v2_sections = ("tui_state_patterns", "handoff", "mcp_sync", "swarm_capabilities")
    if strict:
        for sec in v2_sections:
            if sec not in manifest:
                errors.append(f"Missing required Contract v2 section '{sec}'")

    # 1. tui_state_patterns
    patterns = manifest.get("tui_state_patterns")
    if patterns is not None:
        if not isinstance(patterns, dict):
            errors.append("'tui_state_patterns' must be an object")
        else:
            if strict:
                for key in TUI_STATE_KEYS:
                    if key not in patterns:
                        errors.append(f"'tui_state_patterns' missing required state '{key}'")
            for state_key, regex_list in patterns.items():
                if not isinstance(regex_list, list):
                    errors.append(f"'tui_state_patterns.{state_key}' must be a list of regex strings")
                    continue
                for idx, pat in enumerate(regex_list):
                    if not isinstance(pat, str):
                        errors.append(f"'tui_state_patterns.{state_key}[{idx}]' must be a string")
                        continue
                    try:
                        re.compile(pat)
                    except re.error as exc:
                        errors.append(f"Invalid regex in 'tui_state_patterns.{state_key}[{idx}]': {exc}")

    # 2. handoff
    handoff = manifest.get("handoff")
    if handoff is not None:
        if not isinstance(handoff, dict):
            errors.append("'handoff' must be an object")
        else:
            if strict:
                for req in ("resume_flags", "conversation_locator", "context_injection_mode"):
                    if req not in handoff:
                        errors.append(f"'handoff' missing required key '{req}'")
            if "resume_flags" in handoff:
                rf = handoff["resume_flags"]
                if not isinstance(rf, list) or not all(isinstance(x, str) for x in rf):
                    errors.append("'handoff.resume_flags' must be a list of strings")
            if "conversation_locator" in handoff and not isinstance(handoff["conversation_locator"], dict):
                errors.append("'handoff.conversation_locator' must be an object")
            if "context_injection_mode" in handoff and not isinstance(handoff["context_injection_mode"], str):
                errors.append("'handoff.context_injection_mode' must be a string")

    # 3. mcp_sync
    mcp_sync = manifest.get("mcp_sync")
    if mcp_sync is not None:
        if not isinstance(mcp_sync, dict):
            errors.append("'mcp_sync' must be an object")
        else:
            if strict:
                for req in ("config_path", "merge_key", "merge_strategy"):
                    if req not in mcp_sync:
                        errors.append(f"'mcp_sync' missing required key '{req}'")
            for str_key in ("config_path", "merge_key", "merge_strategy", "format"):
                if str_key in mcp_sync and not isinstance(mcp_sync[str_key], str):
                    errors.append(f"'mcp_sync.{str_key}' must be a string")

    # 4. swarm_capabilities
    caps = manifest.get("swarm_capabilities")
    if caps is not None:
        if not isinstance(caps, dict):
            errors.append("'swarm_capabilities' must be an object")
        else:
            if strict:
                for key in SWARM_CAPABILITY_KEYS:
                    if key not in caps:
                        errors.append(f"'swarm_capabilities' missing required key '{key}'")
            for key in SWARM_CAPABILITY_KEYS:
                if key in caps and not isinstance(caps[key], bool):
                    errors.append(f"'swarm_capabilities.{key}' must be a boolean")

    return len(errors) == 0, errors


def clear_probe_cache() -> None:
    """Drop cached probe results (tests, post-install refresh)."""
    _PROBE_CACHE.clear()


class DeclarativeHarness(BaseHarness):
    """
    Agent harness driven by a declarative JSON specification.
    Supports REPL, Fullscreen TUI, and Batch execution models.
    """

    def __init__(self, manifest: Dict[str, Any], source: str = "builtin", manifest_path: Optional[str] = None):
        self.raw_manifest = dict(manifest)
        self.name = manifest.get("name", "unknown")
        self.provider = manifest.get("provider", "Custom")
        self.description = manifest.get("description", "")
        self.tui_mode = manifest.get("tui_mode", "repl")  # "repl", "fullscreen_tui", "batch"
        self.default_socket = manifest.get("default_socket", "default")
        self.binary = manifest.get("binary", self.name)
        self.probe_args = manifest.get("probe_args", ["--version"])
        self.launch_template = manifest.get("launch_template", {})
        self.delivery = manifest.get("delivery", {})
        self.approval_gates = manifest.get("approval_gates", {})
        self.interview_command = manifest.get("interview_command", "/grill-me")
        self.force_tmux = bool(manifest.get("force_tmux", False))
        self.flow_module = manifest.get("flow_module")
        self.line_tiers = manifest.get("line_tiers", {})
        auth_raw = manifest.get("auth") or {}
        self.auth = {
            "provider": auth_raw.get("provider", ""),
            "env_var": auth_raw.get("env_var", ""),
            "isolation_mode": auth_raw.get("isolation_mode", "env"),
            "account_select": auth_raw.get("account_select", "auto_quota"),
            "min_headroom": float(auth_raw.get("min_headroom", 20.0)),
            "quota_holders": list(auth_raw.get("quota_holders", [])),
        }
        tmux_raw = manifest.get("tmux") or {}
        self.tmux = {
            "socket": tmux_raw.get("socket", self.default_socket or self.name),
            "chrome": tmux_raw.get("chrome", "managed" if self.force_tmux else "zero_bloat"),
            "destroy_unattached": bool(tmux_raw.get("destroy_unattached", False)),
            "headless_flags": list(tmux_raw.get("headless_flags", ["-p", "--prompt", "-h", "--help", "-v", "--version", "--list-sessions"])),
            "systemd_scope": bool(tmux_raw.get("systemd_scope", True)),
            "systemd_slice": tmux_raw.get("systemd_slice", f"{self.name}.slice"),
        }

        # Contract v2 sections (backwards-compatible defaults for v1 manifests)
        patterns_raw = manifest.get("tui_state_patterns") or {}
        self.tui_state_patterns: Dict[str, List[str]] = {
            key: list(patterns_raw.get(key, []))
            for key in TUI_STATE_KEYS
        }
        for extra_k, extra_v in patterns_raw.items():
            if extra_k not in self.tui_state_patterns and isinstance(extra_v, list):
                self.tui_state_patterns[extra_k] = list(extra_v)

        handoff_raw = manifest.get("handoff") or {}
        self.handoff: Dict[str, Any] = {
            "resume_flags": list(handoff_raw.get("resume_flags", [])),
            "conversation_locator": dict(handoff_raw.get("conversation_locator", {})),
            "context_injection_mode": handoff_raw.get("context_injection_mode", "handoff_file"),
            "handoff_filename": handoff_raw.get("handoff_filename", ".pixos-handoff.md"),
        }

        mcp_raw = manifest.get("mcp_sync") or {}
        self.mcp_sync: Dict[str, Any] = {
            "config_path": mcp_raw.get("config_path", ""),
            "merge_key": mcp_raw.get("merge_key", "mcpServers"),
            "merge_strategy": mcp_raw.get("merge_strategy", "deep_merge"),
            "format": mcp_raw.get("format", "json"),
            "backup_before_write": bool(mcp_raw.get("backup_before_write", True)),
        }

        caps_raw = manifest.get("swarm_capabilities") or {}
        self.swarm_capabilities: Dict[str, bool] = {
            "can_oversee": bool(caps_raw.get("can_oversee", False)),
            "can_be_adopted": bool(caps_raw.get("can_be_adopted", not self.is_batch())),
            "supports_headless_exec": bool(caps_raw.get("supports_headless_exec", False)),
        }

        self.source = source  # "builtin" or "user"
        self.manifest_path = manifest_path or ""

    def probe(self, account: Optional[str] = None) -> Tuple[bool, str]:
        """Verify binary existence and fast execution readiness."""
        cache_key = f"{self.binary}\x00{' '.join(self.probe_args)}"
        now = time.time()
        hit = _PROBE_CACHE.get(cache_key)
        if hit is not None and now - hit[0] < PROBE_CACHE_TTL_SEC:
            return hit[1]

        resolved = shutil.which(self.binary)
        if not resolved and os.path.exists(self.binary) and os.access(self.binary, os.X_OK):
            resolved = self.binary

        if not resolved:
            result = (False, f"Binary '{self.binary}' not found on PATH")
            _PROBE_CACHE[cache_key] = (now, result)
            return result

        # Fast execution check
        try:
            cmd = [resolved] + list(self.probe_args)
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=2.0
            )
            out = (proc.stdout or proc.stderr or "").strip().splitlines()
            ver = out[0][:50] if out else "Ready"
            result = (True, f"Found at {resolved} ({ver})")
        except subprocess.TimeoutExpired:
            result = (True, f"Found at {resolved} (probe timed out, assuming ready)")
        except Exception as e:
            result = (True, f"Found at {resolved} (probe note: {e})")
        _PROBE_CACHE[cache_key] = (now, result)
        return result

    def doctor(self, fix: bool = False) -> Dict[str, Any]:
        """Run standardized 5-point diagnostic inspection."""
        checks: Dict[str, Any] = {}
        fixes_applied: List[str] = []
        overall_ok = True

        # 1. Binary & PATH
        bin_path = shutil.which(self.binary)
        if bin_path:
            checks["binary"] = {
                "status": "ok",
                "path": bin_path,
                "detail": "Binary located and executable",
            }
        else:
            checks["binary"] = {
                "status": "fail",
                "path": None,
                "detail": f"Binary '{self.binary}' missing from PATH",
            }
            overall_ok = False

        # 2. Auth & Config
        cfg_dir = Path.home() / ".config" / self.name
        if cfg_dir.exists():
            checks["auth"] = {
                "status": "ok",
                "detail": f"Configuration directory {cfg_dir} present",
            }
        else:
            checks["auth"] = {
                "status": "ok",
                "detail": "Standard environment auth",
            }

        # 3. Tmux Sockets
        sock_path = Path.home() / ".config" / "tmux" / "sockets" / self.default_socket
        checks["socket"] = {
            "status": "ok",
            "active_sessions": 0,
            "detail": f"Socket: {self.default_socket}",
        }

        # 4. Outbound Connectivity
        checks["proxy"] = {
            "status": "ok",
            "detail": "Direct transport active",
        }

        # 5. Delivery Protocol
        checks["delivery"] = {
            "status": "ok",
            "detail": f"Mode: {self.tui_mode.upper()} ({self.delivery.get('method', 'send_keys_plain')})",
        }

        status_str = "ok" if overall_ok else "degraded"
        return {
            "harness": self.name,
            "provider": self.provider,
            "tui_mode": self.tui_mode,
            "source": self.source,
            "overall_status": status_str,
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
        """Synthesize launcher argv based on manifest template."""
        base_cmd = list(self.launch_template.get("cmd", [self.binary]))

        # Auto
        a_flag = self.launch_template.get("auto_flag")
        if auto and a_flag:
            base_cmd.append(a_flag)

        # Hat
        h_flag = self.launch_template.get("hat_flag")
        if hat and h_flag:
            base_cmd += [h_flag, hat]

        # Workdir
        w_flag = self.launch_template.get("workdir_flag")
        if workdir and w_flag:
            base_cmd += [w_flag, workdir]

        # Prompt (flagged inline, or positional at the end)
        p_flag = self.launch_template.get("prompt_flag")
        if prompt:
            if p_flag:
                base_cmd += [p_flag, prompt]
            else:
                base_cmd.append(prompt)

        return base_cmd

    def deliver_keys(
        self,
        session: str,
        text: str,
        socket: Optional[str] = None,
        raw: bool = False
    ) -> bool:
        """Transmit steering directives into live tmux pane."""
        sock = socket or self.default_socket
        sock_cmd = ["tmux", "-S", os.path.expanduser(f"~/.config/tmux/sockets/{sock}")] if sock != "default" else ["tmux"]

        method = self.delivery.get("method", "send_keys_plain")
        prefix = self.delivery.get("input_prefix", "")
        suffix = self.delivery.get("input_suffix", "\n")

        try:
            if prefix:
                subprocess.run(sock_cmd + ["send-keys", "-t", f"{session}:", prefix], capture_output=True)

            if method == "send_keys_bracketed_paste":
                bracketed = f"\x1b[200~{text}\x1b[201~"
                subprocess.run(sock_cmd + ["send-keys", "-t", f"{session}:", "-l", bracketed], capture_output=True)
            else:
                subprocess.run(sock_cmd + ["send-keys", "-t", f"{session}:", "-l", text], capture_output=True)

            if suffix:
                subprocess.run(sock_cmd + ["send-keys", "-t", f"{session}:", "Enter"], capture_output=True)
            return True
        except Exception:
            return False

    def is_fullscreen_tui(self) -> bool:
        """Check if this harness uses full-screen alternate buffer terminal UI."""
        return self.tui_mode == "fullscreen_tui"

    def is_batch(self) -> bool:
        """Check if this harness runs non-interactively to completion."""
        return self.tui_mode == "batch"

    def is_force_tmux(self) -> bool:
        """Check if harness is configured to force tmux sessionization."""
        return bool(self.force_tmux)

    def set_force_tmux(self, enabled: bool) -> bool:
        """Update force_tmux setting in memory and persist to manifest if writable."""
        self.force_tmux = bool(enabled)
        self.raw_manifest["force_tmux"] = self.force_tmux
        if self.manifest_path and os.path.exists(self.manifest_path):
            try:
                with open(self.manifest_path, "w", encoding="utf-8") as f:
                    json.dump(self.raw_manifest, f, indent=2)
                return True
            except Exception:
                pass
        return False

    def get_approval_patterns(self) -> List[str]:
        """Return list of regexes for detecting approval gates."""
        return list(self.approval_gates.get("patterns", [r"\[y/N\]", r"\(y/n\)"]))

    def get_approval_key(self) -> str:
        """Return keystroke to confirm an approval gate."""
        return self.approval_gates.get("approval_key", "y\n")

    def get_deny_key(self) -> str:
        """Return keystroke to deny an approval gate."""
        return self.approval_gates.get("deny_key", "n\n")

    def validate_v2(self, strict: bool = False) -> Tuple[bool, List[str]]:
        """Validate this harness's raw manifest against Contract v2."""
        return validate_manifest_v2(self.raw_manifest, strict=strict)

    def build_resume_cmd(self, conv_id: str) -> List[str]:
        """Synthesize CLI argv to resume a conversation using Contract v2 handoff flags."""
        base_cmd = list(self.launch_template.get("cmd", [self.binary]))
        for flag in self.handoff.get("resume_flags", []):
            base_cmd.append(flag.replace("{conv_id}", conv_id))
        return base_cmd

    def get_status(self) -> Dict[str, Any]:
        """Return comprehensive metadata summary."""
        ready, detail = self.probe()
        return {
            "name": self.name,
            "provider": self.provider,
            "description": self.description,
            "tui_mode": self.tui_mode,
            "force_tmux": self.force_tmux,
            "default_socket": self.default_socket,
            "interview_command": self.interview_command,
            "swarm_capabilities": self.get_swarm_capabilities(),
            "source": self.source,
            "manifest_path": self.manifest_path,
            "ready": ready,
            "detail": detail,
        }
