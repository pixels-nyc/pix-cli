# agent — Autonomous Agent Orchestrator & Run Tracker

`agent` is a standalone CLI, TUI, and orchestration engine for PiX OS. It tracks active and historical agent runs, binds and navigates conversation IDs, manages harness settings dynamically via slash commands (`/commands`), tracks previously used personas/hats, inspects prompts and tool calls, and integrates deeply with `pix` with auth history factored in.

---

## 1. Core Architecture & Features

- **Agent Runs Tracking**:
  - Live discovery across active PTY processes (`agent_runtime_state.json`) and tmux sockets (`~/.config/tmux/sockets/`: `agy`, `agents`, `muse`, etc.).
  - Historical auditing via SQLite (`agent_history.db`) and log sweeps (`agent-watch.jsonl`).
  - Full lifecycle controls: `agent runs`, `agent show <id>`, `agent attach <run>`, `agent stop <run>`, `agent pause <run>`, `agent resume <run>`.

- **Conversation ID Management**:
  - Cross-references Antigravity brain sessions (`~/.gemini/antigravity-cli/brain/`), transcript SQLite (`index.sqlite`), and `agent_conversations.json`.
  - Full-text search and detail extraction (`agent conv`, `agent conv-show <id>`, `agent conv-link <run> <conv>`).

- **Harness Settings via Slash Commands (`/commands`)**:
  - Direct execution via CLI (`agent /model gemini-3.8-flash` or `agent command "/temp 0.8"`) or in interactive TUI.
  - Supported `/commands`:
    - `/model <name>`: Switch active LLM model
    - `/harness <bin>`: Set default CLI harness (`agy`, `claude`, `pi`, `muse`, `codex`, `crush`, `opencode`)
    - `/provider <name>`: Configure default provider
    - `/auth <acct> [provider]`: Switch active pix auth identity
    - `/temp <0.0-2.0>`: Set sampling temperature
    - `/mode <loop_mode>`: Configure loop mode (`autonomous`, `code`, `ask`, `review`)
    - `/auto <on|off>`: Toggle auto-facilitation guardrails
    - `/approval <mode>`: Configure approval policy (`ask`, `auto`, `strict`, `danger`)
    - `/sandbox <level>`: Set sandbox isolation
    - `/hat <name>`: Select default persona hat
    - `/timeout <seconds>`: Set run timeout
    - `/set <key> <val>` & `/get [key]`: Custom harness properties
    - `/history`: View recent command execution logs
    - `/reset`: Revert settings to baseline defaults
    - `/help`: Show command documentation

- **Previous Hats Used**:
  - Ingests persona definitions from `~/.config/hats/`, `~/pix-hats/`, `~/.config/pix/hats/core/`, and scratchpads.
  - Aggregates usage counts, last used timestamps, last associated task, and persona classes.
  - Subcommands: `agent hats`, `agent hat <name>`.

- **Prompts Tracking**:
  - Ingests prompts across Antigravity transcripts, transcript messages, and scratchpads.
  - Subcommands: `agent prompts`, `agent prompt-show <id>`, `agent prompt-reuse <id>`.

- **Tool Calls Tracking & Analytics**:
  - Audits tool executions, arguments, and outcomes across sessions.
  - Analytics and rankings: `agent tools`, `agent tool-stats`.

- **Auth History & `pix` Relationship**:
  - Ingests `pix` stored accounts, active identities, switch history (`switch_history.jsonl`), and quota headroom (`agy-usage-history-*.json`, `muse-quota-history-*.json`).
  - Factored auth evaluation: calculates quota percentages and reliability scores.
  - Recommends the optimal account for upcoming runs based on available headroom.
  - Subcommands: `agent auth`, `agent auth-history`, `agent pix`, `agent relate`.

- **Interactive Fullscreen TUI**:
  - Full curses terminal user interface (with automatic line-mode fallback).
  - 5 Interactive Tabs:
    1. `Runs`: Live and historical agent runs with status pills, runtimes, PIDs, and hotkeys (`a` to attach, `s` to stop, `p` to pause).
    2. `Hats`: Previously used hats, usage statistics, and descriptions.
    3. `Prompts & Tools`: Real-time view of prompts and executed tool calls.
    4. `/Commands`: Live harness settings display and interactive slash command console.
    5. `Auth & Pix`: Factored auth table with quota meters, burn velocity, and recommendations.

- **Autonomous Supervisor & Quota Failover (`agent watch`, `agent failover`)**:
  - Live background monitor daemon scanning active runs, PTYs, and logs.
  - Proactive and reactive quota error detection (`RESOURCE_EXHAUSTED`, `429 Too Many Requests`, `RateLimitError`).
  - Seamless credential rotation and resume via `pix use` and native `restore <conv_id> -d`.
  - Managed via `systemd` user service unit `agent-supervisor.service`.

- **Agent Auto Mode & Orchestration (`agent auto`)**:
  - Live orchestration controller managing auto-advance, prompt bypass, and interview automation.
  - Automatic interview-command injection (per-harness standard, see §4) and automated choice selection for interactive interviews (prioritizing `(Recommended)` and option 1, with persistent recording to scratch `interview.md` and `grill_state.json`).
  - Active Agent "Cue" Discovery: grabs active agent from focused terminal window via Niri IPC or active tmux pane (`agent auto cue`).
  - **Sticky Latch Follow-Focus**: When `follow_focus` is active, non-agent windows (browsers, editors) latch the cued agent in standby, and plain non-agent terminal shells are ignored to prevent rogue background injections.
  - **In-Flight Debounce Lock**: 1.5s prompt fingerprint cooldown lock held per prompt state to prevent duplicate keystrokes while terminal screens repaint.
  - **Progress-Based Circuit Breaker**: Samples workspace git working tree mutations; allows up to 50 automated turns while changes/commits progress, but halts and interjects if 0 mutations occur over 5 consecutive turns.
  - Integrated Waybar module (`waybar-agent-auto.py`) with real-time signal dispatch (`SIGRTMIN+22`).
  - Linked native GTK Quick Settings menu (`quick-agent-auto.py` / `gtk-menu-client quick-agent-auto`) matching PiX OS quick settings panels.

---

## 2. CLI Usage Examples

```bash
# Open interactive TUI
agent

# Run management
agent runs
agent runs --live
agent show 1261ea44-8c7f-4ae5-8b04-18b07b13e778
agent attach agy/sess-1
agent stop c7aed346-ec16-41a9-b96b-4b1918e4a690

# Agent Auto mode & Cue orchestration
agent auto
agent auto on
agent auto off
agent auto toggle
agent auto cue
agent auto interview recommended
agent auto interject on
agent auto interject model=qwen/qwen3.8-omni-flash
agent auto nervous on
agent auto nervous runner=typescript
agent auto sweep
agent auto grill

# Supervisor & Quota Failover
agent watch status
agent watch sweep --dry-run
agent watch start
agent watch stop
agent failover <run_id>

# Autonomous Step-Gated Work Orders
agent work-order list
agent wo show WO-AGENT-002
agent wo run WO-AGENT-002 --dry-run

# Conversation management
agent conv
agent conv-show 1261ea44-8c7f-4ae5-8b04-18b07b13e778
agent conv --search "auth bug"

# Harness settings & /commands
agent /model gemini-3.8-flash
agent /temp 0.8
agent /auto on
agent command "/harness agy"
agent settings list

# Hats history
agent hats
agent hat developer

# Prompts & Tools
agent prompts --limit 10
agent prompt-show 1261ea44-0
agent prompt-reuse 1261ea44-0 | hat developer --auto
agent tools --limit 20
agent tool-stats

# Pix Auth integration
agent auth
agent auth-history
agent pix
agent relate
```

---

## 3. Running Tests

```bash
# Direct unit test
python3 cli/src/agent/test_agent.py

# CLI unified suite
python3 cli/tests/unit/test_agent.py
```

## 4. Harness Standards (Final)

> Status: **Final** — accepted by owner in the grill interview. Implementation
> (engine map, `app` manifests, registration, menu labels) is a deferred
> Stage 2 requiring its own explicit go; this record alone authorizes none
> of it.

### Interview commands

One central per-harness map: `muse → /grill`, every other harness →
`/grill-me`. Consulted by `inject_grill_me`, the auto-advance text branch,
and the quick menu button (label follows the cued session's harness).
Muse sessions get their native command; all other harnesses behave
byte-identically to today.

### Binary lookups via `app`

Each harness is an `app` manifest (binary path, version). At resolve time
the engine queries `app info <harness>`, falling back to PATH lookup plus
built-in defaults when a harness is unregistered or `app` is unavailable
(headless nodes, fresh installs).

### Manifest schema

One registry row per harness carries the full standard: binary path,
version, interview command (`/grill` for `muse`, `/grill-me` default), and
pix auth scope reference (which credential scope in the pix store that
harness runs under). Sweep, injector, and menu resolve all four through
`app info`, with built-in fallbacks when the registry is unreachable.

### Risks and validation

- Muse's `/grill` is owner-asserted (TUI-only command, not verifiable from
  CLI help). Validate with a live inject into a `muse` session after Stage 2.
- The `app`-unreachable fallback (PATH + built-ins) must be exercised on a
  headless node without the registry.
