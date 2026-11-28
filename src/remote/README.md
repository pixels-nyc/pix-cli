# remote — Standalone Cross-Device Remote Runner, Tmux Supervisor & Live Network Monitor

`remote` is a standalone CLI, TUI, and distributed execution supervisor residing in `src/remote` (installed as `remote` via `pip install -e .`). It manages cross-device execution, persistent remote tmux sessions, live fleet metrics introspection, and seamless credential injection across Tailscale and local network SSH nodes.

It forms the 4th pillar of the orchestration suite alongside `pix`, `dev`, and `trix` in this repo.

---

## 1. Core Architecture

- **Host Discovery Engine**: Automatically discovers, merges, and deduplicates network nodes across multiple discovery sources:
  - Tailscale Tailnet (`tailscale status --json`, tracking direct vs relay, RX/TX bytes, OS, IPs)
  - OpenSSH Configuration (`~/.ssh/config` and included files such as `~/.ssh/tailscale_hosts`)
  - SysControl & GTK Cache (`~/.cache/remote-toolkit/tailnet_hosts.json`)
  - Custom Overrides (`~/.config/remote/hosts.json`)
- **Persistent Tmux Orchestration**: Spawns detached or named persistent sessions on remote devices over SSH without needing local tmux servers running. Allows listing, capturing pane output, streaming logs, sending keystrokes, and terminating sessions remotely.
- **Deep System Introspection (`remote query`)**: Executes lightweight zero-dependency introspection scripts on remote devices to query live CPU, memory, load averages, disk usage, active agent processes (`pix`, `auto`, `hat`, `agy`, `claude`, `pi`), and active tmux sessions in real-time.
- **Chaining & Piped Ingestion**:
  - Consumes stdin containing environment variables (`KEY=VAL` / `export KEY=VAL`), tokens, or structured JSON payloads (such as `pix export`) and injects them securely across the SSH network boundary.
  - Consumes CLI flags and prompt material from `hat args` and executes on the target remote node.
- **Waybar Quick Settings & GTK Integration**:
  - `remote waybar`: Outputs formatted Waybar custom module JSON (`text`, `tooltip`, `class`, `percentage`) displaying online node counts, active tmux runs, latency badges, and interactive tooltips.
  - `remote gtk [session|terminal|usage]`: Instantly triggers desktop GTK portals (`remote-session-manager-gtk.py`, `remote-terminal-selector-gtk.py`, `remote-usage-menu-gtk.py`).

---

## 2. CLI Reference & Usage

### Interactive Dashboard (TUI)
Running `remote` without arguments on an interactive terminal opens the fullscreen curses picker and dashboard:
```bash
remote
```

### Host Discovery & Connectivity
```bash
# List all discovered network hosts (tailnet + SSH config)
remote hosts
remote hosts --json

# Concurrent status check (ping latency, reachability, active tmux count)
remote status
remote status inspiron
remote status --json
```

### Live Runtime Queries
Introspect remote machines live:
```bash
# Query all runtime information (system load, memory, disk, agents, tmux)
remote query inspiron

# Query specific subsystem
remote query bl system
remote query bl agents
remote query bl tmux
remote query inspiron --json
```

### Remote Execution (`remote run`)
Execute foreground commands or persistent detached tmux runs:
```bash
# Foreground interactive command over SSH
remote run inspiron -- echo "Hello from inspiron"

# Persistent detached tmux session
remote run inspiron --tmux agent-build -- make -j4

# With environment variable injection
remote run bl --env AGENT_ID=dev-1 --env DEBUG=1 -- python3 worker.py

# Specify custom tmux socket on remote host
remote run inspiron --tmux dev-sess --socket /tmp/agents.sock -- auto sweep
```

### Remote Tmux Management (`remote tmux`)
Manage remote tmux sessions across nodes:
```bash
# List active tmux sessions on remote host (or all reachable hosts)
remote tmux list
remote tmux list inspiron
remote tmux list bl --json

# Attach interactively to remote tmux session via SSH PTY
remote tmux attach inspiron cam

# Capture live pane output buffer
remote tmux capture bl 0 -n 25

# Send keystrokes / input to remote tmux pane (e.g. for agent driving)
remote tmux send inspiron dev-sess "y"
remote tmux send bl 0 "Enter"

# Terminate a remote tmux session
remote tmux stop inspiron test-sess
```

### Agents DB Sync (`remote agents-sync`)
Bidirectional `agents.db` runs-registry sync with a peer over SSH. Each host
owns rows tagged `host='local'`; local mutations append to `sync_changelog`
and replicas land tagged with the owner name (never re-propagated):
```bash
# Preview both directions (changes nothing)
remote agents-sync bl --dry-run

# Full bidirectional sync (also repairs legacy triggers locally)
remote agents-sync bl
remote agents-sync bl --json

# One direction only
remote agents-sync bl --push-only
remote agents-sync inspiron --pull-only

# Same via pix passthrough
pix remote agents-sync bl -- --dry-run
```
Owner-wins on conflict: a peer never overwrites or deletes your local rows.
v1 syncs the `agents` table; other changelog tables are consumed and
reported, not applied.

### Waybar & GTK Integration
```bash
# Waybar custom module JSON
remote waybar

# Launch desktop GTK remote management portals
remote gtk session    # Launches remote-session-manager-gtk.py
remote gtk terminal   # Launches remote-terminal-selector-gtk.py
remote gtk usage      # Launches remote-usage-menu-gtk.py
```

---

## 3. Chaining & Ecosystem Integration

### Chaining with `pix` (`pix remote`)
`pix remote` resolves credentials for the target program and account locally and seamlessly injects them into the remote process via SSH or tmux:

```bash
# Run remote program with injected pix credentials
pix remote bl agy work -- --continue

# Spawn persistent remote tmux session with auth
pix remote inspiron /bin/sh main -p openrouter --tmux dev-agent -- -c "python3 agent.py"

# Subcommands passed directly through pix
pix remote hosts
pix remote status
pix remote query bl system
pix remote tmux list inspiron
pix remote waybar
pix remote agents-sync bl -- --dry-run
```

### `pix run --remote`
`pix run` can spawn persistent detached runs directly onto a remote node:
```bash
pix run agy work --remote bl --name ship-1 -- --continue
```

### Piping with `hat`
Pipe synthesized personas, prompts, and context flags into remote execution:
```bash
# Synthesize Developer Hat flags and execute on remote node
hat args developer --task "Implement unit tests" | remote run bl agy

# Wear a hat on a remote persistent session with pix auth
hat args coordinator --task "Coordinate cluster" | pix remote inspiron agy work --tmux coord-sess
```

### Piping with `auto`
Interoperate keystroke injection and auto approvals across devices:
```bash
# Capture remote pane and inspect
remote tmux capture bl 0 | auto sweep --dry-run

# Run auto approvals sweep on remote machine
remote run inspiron -- auto sweep
```

---

## 4. Waybar Configuration Example

Add `remote` to your `~/.config/waybar/config.jsonc`:
```jsonc
"custom/remote": {
    "format": "{}",
    "return-type": "json",
    "interval": 15,
    "exec": "remote waybar",
    "on-click": "remote gtk session",
    "on-click-right": "remote gtk terminal",
    "tooltip": true
}
```

---

## 5. Testing

Run the test suite:
```bash
PYTHONPATH=src python3 -m pytest src/remote/test_remote.py -q
```
