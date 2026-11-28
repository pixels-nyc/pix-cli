# magic — Note-Action Dispatcher

`magic` is the engine behind the notes-menu Magic Button: it builds a mode
task prompt (solve, grill, plan, goal, triage) from a vault note and spawns
a detached, hatted agent run via `hat spawn`. One source of truth for the
mode prompts, usable from the terminal, scripts, and GTK.

---

## 1. CLI Usage

```sh
magic solve --note ~/notes/inbox.md
magic grill --note ~/notes/spec.md --hat coordinator --dry-run
magic triage --vault ~/notes --name-ref notes-triage-1
magic raw --directive /solve --note ~/notes/todo.md --json
magic solve --task 12 --auth-account you@example.com
magic solve --task 12 --remote bl --sync-auth --auth-account you@example.com
magic modes
```

- `--auth-account` routes the pix auth identity (local hat positional
  plus remote spawn and token sync); omit to resolve active.
- `--remote` dispatches to a fleet node over the remote CLI (SSH
  fallback); `--sync-auth` pushes OAuth tokens there first.
- `--dry-run` prints the task prompt without spawning; `--json` prints the
  run spec (mode, hat, session, task).
- `--harness` overrides the harness bin; omitted, the run falls back to the
  managed default (`pix default-harness`).
- Without `--note`, the vault inbox is targeted (`--vault` required then).

## 2. Interactive TUI

Run with no arguments on a terminal: pick a mode, enter a note path (empty
for inbox), confirm the hat, and the run spawns. Full-screen curses picker
with a line-mode fallback, mirroring `hat`.

## 3. Tests

```sh
python3 src/magic/test_magic.py
```
