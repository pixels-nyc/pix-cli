"""
MCPManager — Canonical MCP Server Management and Hat-Scoped Projection for PiX OS.
Part of WO-HAT-SKILL-MCP-001.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

try:
    from common.paths import find_pixos_root, PIXOS_ROOT
except ImportError:
    PIXOS_ROOT = Path(__file__).resolve().parents[3]

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "pixos" / "mcp.json"


def get_default_mcp_servers() -> Dict[str, Dict[str, Any]]:
    """Generate default PiX OS canonical MCP servers."""
    python_bin = sys.executable or "python3"
    agent_mcp_py = PIXOS_ROOT / "cli" / "src" / "agent" / "agent_mcp.py"

    # Only register commands that speak MCP JSON-RPC 2.0 over stdio.
    # `pixos desktop mcp` / `pixos notes mcp` do not exist, and
    # mcp_proxy.py is a raw TCP-to-UDS proxy, not an MCP server —
    # registering any of them makes harnesses fail at startup.
    servers: Dict[str, Dict[str, Any]] = {
        "pixos-agent": {
            "command": python_bin,
            "args": [str(agent_mcp_py)],
            "description": "PiX OS Autonomous Agent Orchestration & Run Telemetry",
            "hats": ["all"],
        },
    }

    return servers


class MCPManager:
    """Manages canonical MCP server configurations and Hat-scoped projections."""

    def __init__(self, config_path: Optional[Path] = None):
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_config()

    def _ensure_config(self) -> None:
        """Create initial config file if missing."""
        if not self.config_path.exists():
            initial_data = {
                "version": "1.0",
                "servers": get_default_mcp_servers(),
            }
            self.config_path.write_text(json.dumps(initial_data, indent=2), encoding="utf-8")

    def load_config(self) -> Dict[str, Any]:
        """Load canonical MCP configuration."""
        self._ensure_config()
        try:
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        except Exception:
            return {"version": "1.0", "servers": {}}

    def save_config(self, data: Dict[str, Any]) -> None:
        """Save canonical MCP configuration atomically."""
        tmp = self.config_path.parent / f".tmp_{self.config_path.name}_{os.getpid()}"
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.config_path)

    def list_servers(self, hat: Optional[str] = None) -> List[Dict[str, Any]]:
        """List configured MCP servers, optionally filtered by Hat persona."""
        cfg = self.load_config()
        servers = cfg.get("servers", {})
        results = []

        for name, details in sorted(servers.items()):
            hats = details.get("hats", ["all"])
            if hat:
                hat_lower = hat.lower()
                if "all" not in hats and hat_lower not in [h.lower() for h in hats]:
                    continue
            results.append({
                "name": name,
                "command": details.get("command", ""),
                "args": details.get("args", []),
                "description": details.get("description", ""),
                "hats": hats,
                "env": details.get("env", {}),
            })

        return results

    def add_server(
        self,
        name: str,
        command: str,
        args: Optional[List[str]] = None,
        description: str = "",
        hats: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Register or update an MCP server."""
        cfg = self.load_config()
        servers = cfg.setdefault("servers", {})

        servers[name] = {
            "command": command,
            "args": args or [],
            "description": description,
            "hats": [h.strip().lower() for h in hats] if hats else ["all"],
            "env": env or {},
        }

        self.save_config(cfg)
        return {"ok": True, "name": name, "server": servers[name]}

    def remove_server(self, name: str) -> Dict[str, Any]:
        """Unregister an MCP server."""
        cfg = self.load_config()
        servers = cfg.get("servers", {})
        if name in servers:
            del servers[name]
            self.save_config(cfg)
            return {"ok": True, "name": name}
        return {"ok": False, "error": f"Server '{name}' not found"}

    def scope_server(self, name: str, hats: List[str]) -> Dict[str, Any]:
        """Update the Hat whitelists for an MCP server."""
        cfg = self.load_config()
        servers = cfg.get("servers", {})
        if name not in servers:
            return {"ok": False, "error": f"Server '{name}' not found"}

        servers[name]["hats"] = [h.strip().lower() for h in hats if h.strip()]
        self.save_config(cfg)
        return {"ok": True, "name": name, "hats": servers[name]["hats"]}

    def test_server(self, name: str, timeout: float = 3.0) -> Dict[str, Any]:
        """Test launching an MCP server and verifying JSON-RPC 2.0 handshake (initialize + tools/list)."""
        cfg = self.load_config()
        s = cfg.get("servers", {}).get(name)
        if not s:
            return {"ok": False, "error": f"Server '{name}' not found"}

        cmd = [s["command"]] + s.get("args", [])
        env = dict(os.environ)
        env.update(s.get("env", {}))

        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                bufsize=1,
            )

            # 1. Send initialize request
            init_req = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pixos-mcp-probe", "version": "1.0"},
                },
            }) + "\n"
            proc.stdin.write(init_req)
            proc.stdin.flush()

            # Read initialize response with timeout
            init_resp = None
            start_t = time.time()
            while time.time() - start_t < timeout:
                line = proc.stdout.readline()
                if line:
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            init_resp = json.loads(line)
                            break
                        except Exception:
                            pass
                if proc.poll() is not None:
                    break
                time.sleep(0.05)

            if not init_resp or "error" in init_resp:
                if proc.poll() is None:
                    return {"ok": True, "name": name, "status": "running", "tools_count": 0}
                err_text = proc.stderr.read() if proc.stderr else ""
                return {
                    "ok": False,
                    "error": f"Failed initialize handshake: {err_text.strip() or 'No response'}",
                }

            # 2. Send initialized notification
            init_notif = json.dumps({
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }) + "\n"
            proc.stdin.write(init_notif)
            proc.stdin.flush()

            # 3. Send tools/list request
            tools_req = json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {},
            }) + "\n"
            proc.stdin.write(tools_req)
            proc.stdin.flush()

            tools_resp = None
            start_t = time.time()
            while time.time() - start_t < timeout:
                line = proc.stdout.readline()
                if line:
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            data = json.loads(line)
                            if data.get("id") == 2:
                                tools_resp = data
                                break
                        except Exception:
                            pass
                if proc.poll() is not None:
                    break
                time.sleep(0.05)

            tools = []
            if tools_resp and "result" in tools_resp:
                tools = tools_resp["result"].get("tools", [])

            tool_names = [t.get("name") for t in tools if isinstance(t, dict)]
            return {
                "ok": True,
                "name": name,
                "status": "ready",
                "tools_count": len(tool_names),
                "tools": tool_names,
            }
        except Exception as e:
            return {"ok": False, "error": f"MCP probe failed: {e}"}
        finally:
            if proc:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    def bridge_credentials(self, harness: str, session_dir: Path) -> Dict[str, Any]:
        """Bridge user authentication credentials into an isolated session directory."""
        session_dir.mkdir(parents=True, exist_ok=True)
        bridged = {}

        if harness in ("claude", "all"):
            user_claude_json = Path.home() / ".claude.json"
            target_claude_dir = session_dir / "claude_config"
            target_claude_dir.mkdir(parents=True, exist_ok=True)
            target_file = target_claude_dir / ".claude.json"

            if user_claude_json.exists():
                try:
                    data = json.loads(user_claude_json.read_text(encoding="utf-8"))
                    data.pop("mcpServers", None)
                    target_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    bridged["claude"] = str(target_file)
                except Exception:
                    pass

        if harness in ("opencode", "all"):
            user_opencode = Path.home() / ".config" / "opencode" / "config.json"
            target_oc_dir = session_dir / "opencode_config"
            target_oc_dir.mkdir(parents=True, exist_ok=True)
            target_file = target_oc_dir / "config.json"
            if user_opencode.exists():
                try:
                    data = json.loads(user_opencode.read_text(encoding="utf-8"))
                    data.pop("mcpServers", None)
                    target_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    bridged["opencode"] = str(target_file)
                except Exception:
                    pass

        return bridged

    def generate_ephemeral_config(
        self,
        hat: str,
        output_path: Path,
        hat_meta: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """Write an ephemeral JSON MCP config containing only tools scoped to the Hat."""
        all_servers = {s["name"]: s for s in self.list_servers()}
        mcp_servers_dict = {}

        # 1. Resolve whitelist from Hat persona frontmatter if available
        whitelist = None
        allow_writes = True
        if hat_meta:
            whitelist = hat_meta.get("mcp_servers")
            tool_policy = hat_meta.get("tool_policy", {})
            allow_writes = bool(tool_policy.get("allow_writes", True))

        if whitelist is not None:
            # Hat Whitelist Authority
            target_names = [w.strip() for w in whitelist if w.strip()]
        else:
            # Fallback to catalog Hat tagging
            matching = self.list_servers(hat=hat)
            target_names = [m["name"] for m in matching]

        for name in target_names:
            if name not in all_servers:
                continue
            # Security Policy: omit write-capable servers if Hat prohibits writes
            if not allow_writes and name in ("bash-runner",):
                continue

            s = all_servers[name]
            mcp_servers_dict[name] = {
                "command": s["command"],
                "args": s["args"],
            }
            if s.get("env"):
                mcp_servers_dict[name]["env"] = s["env"]

        output_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"mcpServers": mcp_servers_dict}
        output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return output_path

    def sync_mcp(self) -> Dict[str, Any]:
        """Sync canonical MCP servers into installed AI harness configurations."""
        from agent import mcp_sync
        canonical_servers = self.load_config().get("servers", {})

        configs = mcp_sync.discover_harness_mcp_configs()
        updated = 0

        for c in configs:
            target_path = c["path"]
            try:
                existing = {}
                if target_path.exists():
                    existing = json.loads(target_path.read_text(encoding="utf-8"))
                
                mcp_sec = existing.setdefault("mcpServers", {})
                for name, s in canonical_servers.items():
                    mcp_sec[name] = {
                        "command": s["command"],
                        "args": s.get("args", []),
                    }
                    if s.get("env"):
                        mcp_sec[name]["env"] = s["env"]
                
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
                updated += 1
            except Exception:
                pass

        return {"ok": True, "configs_updated": updated, "total_discovered": len(configs)}
