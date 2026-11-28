#!/usr/bin/env python3
"""aaa - persistent placeholder spawn for tmux/trix tasks, notes & calendar testing.

Auto-spawns (idempotent) a tmux session holding all 3 productivity TUIs so
users always have tasks / notes / calendar open:

    aaa                        ensure local spawn, print status
    aaa --attach               ensure + attach to the session
    aaa --respawn              kill and recreate (fresh panes)
    aaa --node <host>          also ensure the spawn on a fleet node via SSH
    aaa --status               JSON status (for trix column-3 view)
    aaa --check                exit 0 when spawn healthy, 1 otherwise

Layout (socket ``aaa``, session ``aaa``):
  window ``aaa-main`` with 3 panes side-by-side:
    pane 0: tasks   TUI  (``tasks`` fullscreen)
    pane 1: notes   TUI  (``notes`` fullscreen)
    pane 2: calendar TUI (``calendar`` fullscreen)

The name sorts first alphabetically (``aaa`` < everything), so the socket
always sits at the top of the trix tree on local and remote nodes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

SOCKET = "aaa"
SESSION = "aaa"
WINDOW = "aaa-main"
PANES = (
    ("tasks", "tasks"),
    ("notes", "notes"),
    ("calendar", "calendar"),
)

SOCK_DIR = os.path.expanduser("~/.config/tmux/sockets")
SOCK_PATH = os.path.join(SOCK_DIR, SOCKET)


def tmux_base() -> list[str]:
    if os.path.exists(SOCK_PATH):
        return ["tmux", "-S", SOCK_PATH]
    return ["tmux", "-L", SOCKET]


def run_tmux(*args: str, timeout: float = 10.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*tmux_base(), *args],
        capture_output=True, text=True, timeout=timeout,
    )


def tmux_ok(*args: str) -> bool:
    try:
        return run_tmux(*args).returncode == 0
    except Exception:
        return False


def session_alive() -> bool:
    try:
        # Target the session (not session:window): tmux auto-renames the
        # window to the running command, so a pinned window name 404s.
        p = run_tmux("has-session", "-t", SESSION)
        return p.returncode == 0
    except Exception:
        return False


def pane_commands() -> list[str]:
    """Live pane command strings (index -> command tail)."""
    try:
        p = run_tmux(
            "list-panes", "-t", SESSION,
            "-F", "#{pane_index}|#{pane_current_command}|#{pane_start_command}",
        )
        if p.returncode != 0:
            return []
        return [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
    except Exception:
        return []


def spawn(cmds: dict[str, str] | None = None) -> dict:
    """Create socket/session/window with the 3 TUI panes (idempotent)."""
    if shutil.which("tmux") is None:
        return {"ok": False, "reason": "tmux not installed"}
    os.makedirs(SOCK_DIR, exist_ok=True)
    cmds = cmds or {}
    task_cmd = cmds.get("tasks", "tasks")
    note_cmd = cmds.get("notes", "notes")
    cal_cmd = cmds.get("calendar", "calendar")
    if session_alive():
        return {"ok": True, "action": "already-running",
                "socket": SOCKET, "session": SESSION, "window": WINDOW}
    # Clean a dead session residue on the same socket, if any.
    try:
        run_tmux("kill-session", "-t", SESSION)
    except Exception:
        pass
    try:
        # Named pane titles: tmux derives pane_current_command from the
        # interpreter (python3), so pin human titles at spawn and lock
        # them against auto-rename. Window keeps its pinned name; panes
        # carry tasks/notes/calendar titles visible in trix + tmux UI.
        titles = (("tasks", task_cmd), ("notes", note_cmd),
                  ("calendar", cal_cmd))
        # Pane 0: tasks (creates session+window).
        p = run_tmux("new-session", "-d", "-s", SESSION, "-n", WINDOW,
                     "-x", "240", "-y", "60", task_cmd)
        if p.returncode != 0:
            return {"ok": False, "reason": f"new-session failed: {(p.stderr or '').strip()}"}
        # Pane 1: notes (right split), pane 2: calendar (right split of notes).
        # split-window leaves the NEW pane active, so title it directly.
        for title, cmd in titles[1:]:
            p = run_tmux("split-window", "-h", "-t", SESSION, cmd)
            if p.returncode != 0:
                return {"ok": False, "reason": f"split-window failed: {(p.stderr or '').strip()}"}
            run_tmux("select-pane", "-T", title)
        # Re-pin all titles explicitly by pane order: indexes are
        # server-base-index dependent, so enumerate rather than assume.
        try:
            lp = run_tmux("list-panes", "-t", SESSION,
                          "-F", "#{pane_id}")
            ids = [ln.strip() for ln in (lp.stdout or "").splitlines()
                   if ln.strip()]
            for pid, (title, _cmd) in zip(ids, titles):
                run_tmux("select-pane", "-t", pid, "-T", title)
        except Exception:
            pass
        run_tmux("select-layout", "-t", SESSION, "even-horizontal")
        run_tmux("set-option", "-t", SESSION, "remain-on-exit", "on")
        run_tmux("set-option", "-t", SESSION, "allow-rename", "off")
        # Pin by stable window name, not "{SESSION}:1": the target index
        # depends on base-index and on pre-existing windows, so ":1" 404s
        # (or renames the wrong window) whenever the session already holds
        # a window. "={SESSION}:{WINDOW}" is unambiguous either way.
        run_tmux("rename-window", "-t", f"={SESSION}:{WINDOW}", WINDOW)
        return {"ok": True, "action": "spawned",
                "socket": SOCKET, "session": SESSION, "window": WINDOW,
                "panes": ["tasks", "notes", "calendar"]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "tmux timed out"}
    except Exception as e:
        return {"ok": False, "reason": str(e)}


def respawn() -> dict:
    try:
        run_tmux("kill-session", "-t", SESSION)
    except Exception:
        pass
    return spawn()


def status() -> dict:
    alive = session_alive()
    panes = pane_commands() if alive else []
    return {"ok": alive, "socket": SOCKET, "session": SESSION,
            "window": WINDOW, "alive": alive,
            "panes": panes, "expected": ["tasks", "notes", "calendar"],
            "sock_path": SOCK_PATH}


def ensure_remote(host: str) -> dict:
    """Run this same spawn on a fleet node over SSH (best-effort)."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        from remote import remote as rmod
        ssh_cmd = rmod.build_ssh_args(host, "aaa --status 2>/dev/null || true", pty=False)
        probe = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=10.0)
        if '"alive": true' in (probe.stdout or ""):
            return {"ok": True, "node": host, "action": "already-running"}
        repo = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        spawn_py = os.path.join(repo, "cli", "src", "magic", "aaa_spawn.py")
        with open(spawn_py, "r", encoding="utf-8") as f:
            payload = f.read()
        b64 = payload.encode("utf-8").hex()
        wrapped = (f"python3 -c \"import binascii,sys;"
                   f"src=binascii.unhexlify({b64!r}).decode();"
                   f"open('/tmp/aaa_spawn.py','w').write(src)\" "
                   f"&& python3 /tmp/aaa_spawn.py --respawn >/dev/null 2>&1;"
                   f" python3 /tmp/aaa_spawn.py --status")
        ssh_cmd = rmod.build_ssh_args(host, wrapped, pty=False)
        p = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=30.0)
        try:
            data = json.loads((p.stdout or "").strip().splitlines()[-1])
            data["node"] = host
            return data
        except Exception:
            return {"ok": p.returncode == 0, "node": host,
                    "raw": (p.stdout or "")[-300:]}
    except Exception as e:
        return {"ok": False, "node": host, "reason": str(e)}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--status" in argv:
        print(json.dumps(status(), indent=1))
        return 0
    if "--check" in argv:
        return 0 if session_alive() else 1
    if "--respawn" in argv:
        res = respawn()
        print(json.dumps(res, indent=1))
        return 0 if res.get("ok") else 1
    if "--node" in argv:
        try:
            host = argv[argv.index("--node") + 1]
        except IndexError:
            print("usage: aaa --node <host>", file=sys.stderr)
            return 2
        local = spawn()
        remote_res = ensure_remote(host)
        print(json.dumps({"local": local, "remote": remote_res}, indent=1))
        return 0 if (local.get("ok") and remote_res.get("ok")) else 1
    res = spawn()
    if "--attach" in argv and res.get("ok"):
        os.execvp(tmux_base()[0], [*tmux_base(), "attach-session", "-t", SESSION])
    print(json.dumps(res, indent=1))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
