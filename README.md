# pix — open-core CLI

One key store, many harnesses. `pix` keeps every AI provider key behind
named accounts and injects the right one per launch — plus a fleet remote
mesh, tailnet `drive` sync, `dev` offload hub, and the `trix` terminal
navigator. Built for [PiX OS](https://pixos.dev), usable anywhere.

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pix --help
```

Or run without installing, from this directory:

```bash
PYTHONPATH=src python3 -m pix.pix_main --help
```

## Core subcommands

| CLI    | What it does |
| ------ | ------------ |
| `pix`  | Accounts-first API key store + credential launcher (`pix <bin> <account>`, `pix check`, `pix refresh`). |
| `dev`  | Fleet dev hub: agents, sessions, fleet fan-out, env bundles, vcsync. |
| `drive`| Peer file sync over the tailnet (`drive send`, serve/funnel helpers). |
| `remote`| Remote execution mesh: run, sync, notify, grouping, mesh crypto. |
| `trix` | Terminal tree navigator / worktree TUI (`magic.tree_navigator`). |

## Configuration (all optional, all env-driven)

| Variable | Default | Purpose |
| -------- | ------- | ------- |
| `REAL_HOME` / `HOME` | `~` | Base for all pix state. |
| `PIXOS_REPO` | `~/pixos` | Primary checkout path references. |
| `PIX_FLEET_HOSTS` | (empty) | Comma-separated fleet hostnames; replaces internal node presets. |
| `PIX_HATS_DIR` | `~/.config/pix/hats` | Hat/agent profile directory. |
| `PIX_NODES_FILE` | `~/.config/pix/nodes.json` | Fleet capability profiles (see `src/common/routing.py`). |
| `PIX_GTK_SCRIPTS` | `~/.local/share/pix/gtk` | Optional GTK helper scripts dir. |

Keys live under `~/.config/pix/keys.json` (mode `0600`). Never commit
that file — `.gitignore` already excludes it.

## Layout

```
src/
  pix/      key store + launcher (entry: pix.pix_main:main)
  dev/      dev hub (entry: dev.dev:main)
  drive/    peer sync (entry: drive.drive:main)
  remote/   remote mesh (entry: remote.remote:main)
  magic/    trix navigator (entry: magic.tree_navigator:main)
  common/   shared libs (remote_exec, target, suggest, routing, ...)
  mcp/      MCP manager support lib
  agent/    agent work-order support lib
  display/  head-lease/display support lib
  tree/     workdir/projects support lib
```

## License

GNU Affero General Public License v3.0 — see [LICENSE](LICENSE).
