#!/usr/bin/env python3
"""
agent_event_stream.py — PiX OS Event-Driven Agent Telemetry & State Stream Server.
Binds to ~/.local/state/pixos/agent-events.sock and broadcasts real-time agent lifecycle
and state transitions as line-delimited JSON (NDJSON) to connected desktop surfaces.
"""

import sys
import os
import json
import time
import socket
import select
import signal
import sqlite3
import datetime
import threading
import argparse
import tempfile
from pathlib import Path
from typing import Callable, Dict, Any, List, Set, Optional

_CLI_SRC = str(Path(__file__).resolve().parent.parent)
if _CLI_SRC not in sys.path:
    sys.path.insert(0, _CLI_SRC)

try:
    from common.waybar import signal_waybar as _signal_waybar
except ImportError:
    import subprocess as _sp

    def _signal_waybar(*signals):
        try:
            flags = [f"-RTMIN+{s}" if str(s).isdigit() else str(s) for s in signals]
            _sp.run(["pkill", *flags, "waybar"],
                    stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, check=False)
        except Exception:
            pass

DEFAULT_SOCKET_PATH = f"/run/user/{os.getuid()}/pixos-agent-events.sock"
FALLBACK_SOCKET_PATH = str(Path.home() / ".local" / "state" / "pixos" / "agent-events.sock")
def _ledger_db_path() -> str:
    override = os.environ.get("TMUX_DB_PATH", "")
    if override and "lazy-terminal/agents.db" not in override:
        return override
    return os.path.expanduser("~/.config/tmux/agents.db")


DB_PATH = _ledger_db_path()
RUNTIME_STATE_FILE = Path.home() / ".local" / "share" / "system-menus" / "agent_runtime_state.json"
PIX_BIN_PATH = Path(__file__).resolve().parent.parent.parent / "bin" / "pix"


def default_pix_runs_snapshot_path() -> Path:
    rt_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(rt_dir) / "pix-runs.json"


def write_runs_snapshot_atomic(
    runs: List[Dict[str, Any]],
    path: Optional[Path] = None,
    timestamp: Optional[float] = None,
) -> Path:
    """Atomically write pix-runs.json snapshot using temp file + fsync + os.replace."""
    target = Path(path) if path is not None else default_pix_runs_snapshot_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "timestamp": float(timestamp if timestamp is not None else time.time()),
        "runs": list(runs),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".pix-runs-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def collect_live_pix_runs(pix_bin: Optional[Path] = None, timeout: float = 15.0) -> Optional[List[Dict[str, Any]]]:
    """Collect live runs via `pix runs --json --fresh`."""
    import subprocess

    bin_path = pix_bin or PIX_BIN_PATH
    if not bin_path.exists():
        return None
    try:
        out = subprocess.check_output(
            [sys.executable, str(bin_path), "runs", "--json", "--fresh"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        data = json.loads(out)
        return data if isinstance(data, list) else None
    except Exception:
        return None


class AgentEventServer:
    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET_PATH,
        runs_snapshot_path: Optional[Path] = None,
        runs_collector: Optional[Callable[[], Optional[List[Dict[str, Any]]]]] = None,
    ):
        self.socket_path = socket_path
        self.runs_snapshot_path = Path(runs_snapshot_path) if runs_snapshot_path is not None else default_pix_runs_snapshot_path()
        self.runs_collector = runs_collector or collect_live_pix_runs
        self.clients: Set[socket.socket] = set()
        self.lock = threading.Lock()
        self.server_sock: Optional[socket.socket] = None
        self.running = False
        self.cached_agents: Dict[str, Dict[str, Any]] = {}

    def start(self):
        # Clean up stale socket file
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

        # Ensure parent directory exists
        os.makedirs(os.path.dirname(self.socket_path), exist_ok=True)

        self.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server_sock.bind(self.socket_path)
        self.server_sock.listen(32)
        self.server_sock.setblocking(False)
        self.running = True

        # Establish canonical symlink at ~/.local/state/pixos/agent-events.sock
        try:
            sym = Path(FALLBACK_SOCKET_PATH)
            sym.parent.mkdir(parents=True, exist_ok=True)
            if sym.is_symlink() or sym.exists():
                sym.unlink()
            sym.symlink_to(self.socket_path)
        except Exception as e:
            print(f"[agent-stream] Warning: Could not symlink socket: {e}", file=sys.stderr)

        print(f"[agent-stream] Server listening on {self.socket_path}")

        # Start watcher and client connection loops
        t_accept = threading.Thread(target=self._connection_loop, daemon=True)
        t_accept.start()

        self._watch_loop()

    def _get_current_snapshot(self) -> Dict[str, Any]:
        """Load latest agent snapshot from state file or SQLite database."""
        agents = []
        if RUNTIME_STATE_FILE.exists():
            try:
                with open(RUNTIME_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    agents = list(data.values())
            except Exception:
                agents = []

        if not agents and os.path.exists(DB_PATH):
            try:
                conn = sqlite3.connect(DB_PATH, timeout=5.0)
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute("SELECT id as agent_id, name, status as state, pane_id FROM agents WHERE status != 'dead'")
                for r in cur.fetchall():
                    agents.append(dict(r))
                conn.close()
            except Exception:
                pass

        paused = sum(1 for a in agents if a.get("state") == "paused")
        waiting = sum(1 for a in agents if a.get("state") in ("waiting_input", "waiting_approval", "waiting_tool"))
        running = sum(1 for a in agents if a.get("state") == "running")

        return {
            "event": "snapshot",
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "active_count": len(agents),
            "running_count": running,
            "paused_count": paused,
            "waiting_input_count": waiting,
            "agents": agents
        }

    def _connection_loop(self):
        """Accept new client connections, read incoming events from publishers, and broadcast."""
        client_buffers: Dict[socket.socket, str] = {}
        while self.running:
            try:
                with self.lock:
                    watch_read = [self.server_sock] + list(self.clients) if self.server_sock else []
                if not watch_read:
                    time.sleep(0.1)
                    continue
                readable, _, _ = select.select(watch_read, [], [], 0.5)
                for s in readable:
                    if s is self.server_sock:
                        try:
                            client, _ = self.server_sock.accept()
                            client.settimeout(2.0)
                            with self.lock:
                                self.clients.add(client)
                            client_buffers[client] = ""
                            # Send initial snapshot
                            snap = self._get_current_snapshot()
                            data = (json.dumps(snap) + "\n").encode("utf-8")
                            client.sendall(data)
                        except Exception:
                            pass
                    else:
                        # Client socket is readable: incoming published event or disconnect
                        try:
                            chunk = s.recv(4096)
                            if not chunk:
                                with self.lock:
                                    self.clients.discard(s)
                                client_buffers.pop(s, None)
                                try:
                                    s.close()
                                except Exception:
                                    pass
                                continue
                            buf = client_buffers.get(s, "") + chunk.decode("utf-8", "replace")
                            while "\n" in buf:
                                line, buf = buf.split("\n", 1)
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    msg = json.loads(line)
                                    if isinstance(msg, dict):
                                        if "timestamp" not in msg:
                                            msg["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                                        if "event" not in msg and "type" in msg:
                                            msg["event"] = msg["type"]
                                        self.broadcast(msg, exclude_client=s)
                                except Exception:
                                    pass
                            client_buffers[s] = buf
                        except Exception:
                            with self.lock:
                                self.clients.discard(s)
                            client_buffers.pop(s, None)
                            try:
                                s.close()
                            except Exception:
                                pass
            except Exception:
                pass

    def broadcast(self, payload: Dict[str, Any], exclude_client: Optional[socket.socket] = None):
        """Broadcast JSON message to all connected clients."""
        line = (json.dumps(payload) + "\n").encode("utf-8")
        dead = []
        with self.lock:
            for c in list(self.clients):
                if c is exclude_client:
                    continue
                try:
                    c.sendall(line)
                except Exception:
                    dead.append(c)
            for d in dead:
                self.clients.discard(d)
                try:
                    d.close()
                except Exception:
                    pass

    def _refresh_runs_snapshot(self, agents_fallback: Optional[List[Dict[str, Any]]] = None) -> None:
        """Refresh /run/user/$UID/pix-runs.json atomically from live collector or fallback."""
        runs = None
        try:
            runs = self.runs_collector()
        except Exception:
            runs = None
        if runs is None:
            runs = list(agents_fallback or [])
        try:
            write_runs_snapshot_atomic(runs, path=self.runs_snapshot_path)
        except Exception:
            pass

    def _watch_loop(self):
        """Monitor agent states and emit transition events."""
        last_heartbeat = time.time()
        last_snapshot_ts = 0.0
        prev_states: Dict[str, str] = {}

        # Prime previous states
        initial_snap = self._get_current_snapshot()
        for a in initial_snap.get("agents", []):
            aid = a.get("agent_id") or a.get("id")
            if aid:
                prev_states[aid] = a.get("state", "unknown")
        self._refresh_runs_snapshot(initial_snap.get("agents", []))
        last_snapshot_ts = time.time()

        while self.running:
            time.sleep(1.0)
            now = time.time()
            snap = self._get_current_snapshot()
            current_agents = snap.get("agents", [])
            current_ids = set()
            state_changed = False

            for a in current_agents:
                aid = a.get("agent_id") or a.get("id")
                if not aid:
                    continue
                current_ids.add(aid)
                st = a.get("state", "unknown")
                old_st = prev_states.get(aid)

                if old_st is not None and old_st != st:
                    # Transition event!
                    event = {
                        "event": "state_change",
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "agent_id": aid,
                        "name": a.get("name", "Antigravity"),
                        "old_state": old_st,
                        "new_state": st,
                        "runtime_seconds": a.get("runtime_seconds", 0)
                    }
                    self.broadcast(event)
                    prev_states[aid] = st
                    state_changed = True
                    # Signal Waybar to refresh custom/agents instantly
                    _signal_waybar(21)
                elif old_st is None:
                    # New agent spawned
                    event = {
                        "event": "agent_spawned",
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "agent_id": aid,
                        "name": a.get("name", "Antigravity"),
                        "state": st
                    }
                    self.broadcast(event)
                    prev_states[aid] = st
                    state_changed = True
                    _signal_waybar(21)

            # Detect exited/dead agents
            exited = set(prev_states.keys()) - current_ids
            for aid in exited:
                event = {
                    "event": "agent_exited",
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "agent_id": aid,
                    "last_state": prev_states.pop(aid, "unknown")
                }
                self.broadcast(event)
                state_changed = True
                _signal_waybar(21)

            if state_changed or (now - last_snapshot_ts >= 20.0):
                self._refresh_runs_snapshot(current_agents)
                last_snapshot_ts = now

            # Heartbeat every 5 seconds
            if now - last_heartbeat >= 5.0:
                last_heartbeat = now
                hb = {
                    "event": "heartbeat",
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "active_count": snap["active_count"],
                    "running_count": snap["running_count"],
                    "paused_count": snap["paused_count"],
                    "waiting_input_count": snap["waiting_input_count"]
                }
                self.broadcast(hb)

    def stop(self):
        self.running = False
        with self.lock:
            for c in self.clients:
                try:
                    c.close()
                except Exception:
                    pass
            self.clients.clear()
        if self.server_sock:
            try:
                self.server_sock.close()
            except Exception:
                pass
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except Exception:
                pass


def listen_client(socket_path: str = DEFAULT_SOCKET_PATH):
    """Client subscriber mode: connects to socket and streams JSON events to stdout."""
    # Resolve socket path
    target = socket_path if os.path.exists(socket_path) else FALLBACK_SOCKET_PATH
    if not os.path.exists(target):
        print(f"Error: Agent event stream socket not found at {target}. Is pixos-agent-stream service running?", file=sys.stderr)
        sys.exit(1)

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(target)
    except Exception as e:
        print(f"Error connecting to {target}: {e}", file=sys.stderr)
        sys.exit(1)

    is_tty = sys.stdout.isatty()
    buf = ""

    try:
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk.decode("utf-8", "replace")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                if is_tty:
                    try:
                        ev = json.loads(line)
                        ev_type = ev.get("event")
                        ts = ev.get("timestamp", "")[:19].replace("T", " ")
                        if ev_type == "snapshot":
                            print(f"\n📊 [{ts}] SNAPSHOT: {ev.get('active_count')} active ({ev.get('running_count')} running, {ev.get('paused_count')} paused, {ev.get('waiting_input_count')} waiting input)")
                        elif ev_type == "state_change":
                            badge = "⏸️" if ev.get("new_state") == "paused" else ("⏳" if "waiting" in ev.get("new_state", "") else "🟢")
                            print(f"{badge} [{ts}] {ev.get('name')} ({ev.get('agent_id')[:8]}): {ev.get('old_state')} ➔ {ev.get('new_state')}")
                        elif ev_type == "agent_spawned":
                            print(f"✨ [{ts}] Agent Spawned: {ev.get('name')} ({ev.get('agent_id')[:8]}) [{ev.get('state')}]")
                        elif ev_type == "agent_exited":
                            print(f"🛑 [{ts}] Agent Exited: {ev.get('agent_id')[:8]} (last state: {ev.get('last_state')})")
                        elif ev_type == "heartbeat":
                            pass
                    except Exception:
                        print(line)
                else:
                    print(line, flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        s.close()


def main():
    parser = argparse.ArgumentParser(description="PiX OS Agent Event Stream")
    parser.add_argument("--daemon", action="store_true", help="Run as background stream server daemon")
    parser.add_argument("--listen", action="store_true", help="Connect and listen to the event stream")
    parser.add_argument("--socket", default=DEFAULT_SOCKET_PATH, help="Path to Unix domain socket")

    args = parser.parse_args()

    if args.daemon:
        server = AgentEventServer(socket_path=args.socket)
        def handle_sig(sig, frame):
            server.stop()
            sys.exit(0)
        signal.signal(signal.SIGINT, handle_sig)
        signal.signal(signal.SIGTERM, handle_sig)
        server.start()
    else:
        # Default to client listener
        listen_client(socket_path=args.socket)

if __name__ == "__main__":
    main()
