#!/usr/bin/env python3
"""drive tui — Interactive oversight TUI for network mounts, shares, and peers."""

import curses
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

try:
    from drive import drive as drive_mod
except ImportError:
    import drive as drive_mod


def collect_snapshot() -> Dict[str, Any]:
    """Collect current mounts, shares, remotes, and peers for TUI/tests."""
    mounts_raw = drive_mod.load_mounts()
    mounts: List[Dict[str, Any]] = []
    for key, rec in sorted(mounts_raw.items()):
        mnt = rec.get("mountpoint", key)
        mounts.append({
            "host": rec.get("host", ""),
            "remote_path": rec.get("remote_path", ""),
            "mountpoint": mnt,
            "mounted": drive_mod.is_mounted(mnt),
            "ro": bool(rec.get("ro", False)),
            "watch": bool(rec.get("watch", False)),
            "persist": bool(rec.get("persist", False)),
            "unit": rec.get("unit", ""),
        })

    shares_raw = drive_mod.load_shares()
    shares: List[Dict[str, Any]] = []
    for name, rec in sorted(shares_raw.items()):
        pid = int(rec.get("pid", 0) or 0)
        shares.append({
            "name": name,
            "url": rec.get("url", ""),
            "port": rec.get("port", 0),
            "alive": drive_mod.pid_alive(pid) if pid else False,
            "path": rec.get("path", ""),
        })

    peers = drive_mod.tailscale_peers()
    remotes = drive_mod.rclone_remotes()
    return {
        "mounts": mounts,
        "shares": shares,
        "remotes": remotes,
        "peers": peers,
        "ts": time.strftime("%H:%M:%S"),
    }


def _open_path(path: str) -> str:
    opener = shutil.which("xdg-open") or shutil.which("nautilus")
    if not opener:
        return "No file manager (xdg-open/nautilus) found"
    subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"Opened {path}"


class DriveTUI:
    def __init__(self) -> None:
        self.cursor = 0
        self.message = ""
        self.message_until = 0.0
        self.snap: Dict[str, Any] = collect_snapshot()

    def set_msg(self, text: str, ttl: float = 3.5) -> None:
        self.message = text
        self.message_until = time.time() + ttl

    def refresh(self) -> None:
        drive_mod.clear_caches()
        self.snap = collect_snapshot()
        n = len(self.snap["mounts"])
        if n == 0:
            self.cursor = 0
        elif self.cursor >= n:
            self.cursor = n - 1

    def _selected_mount(self) -> Dict[str, Any]:
        mounts = self.snap["mounts"]
        if not mounts or self.cursor >= len(mounts):
            return {}
        return mounts[self.cursor]

    def _toggle_selected(self) -> None:
        m = self._selected_mount()
        if not m:
            return
        mnt = m["mountpoint"]
        if m["mounted"]:
            ok, detail = drive_mod.unmount_path(mnt, lazy_fallback=True)
            self.set_msg(f"Unmounted {mnt}" if ok else detail)
        else:
            Path(mnt).mkdir(parents=True, exist_ok=True)
            opts = drive_mod.sshfs_options(ro=m["ro"])
            res = drive_mod.run(
                ["sshfs", drive_mod.sshfs_source(m["host"], m["remote_path"]), mnt, "-o", opts],
                timeout=30.0,
            )
            if res.returncode == 0 and drive_mod.is_mounted(mnt):
                self.set_msg(f"Mounted {m['host']} -> {mnt}")
            else:
                err_txt = (res.stderr or "mount failed").strip().splitlines()[0]
                self.set_msg(f"Mount failed: {err_txt}")
        self.refresh()

    def _reconcile_watched(self) -> None:
        res = drive_mod.watch_step(drive_mod.load_mounts(), emit_notify=True)
        summary = ", ".join(f"{r['host']}:{r['action']}" for r in res) or "no watched mounts"
        self.set_msg(f"Reconcile: {summary}")
        self.refresh()

    def _draw(self, stdscr: Any) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        row = 0

        def put(y: int, x: int, text: str, attr: int = 0) -> None:
            if 0 <= y < h - 1 and x < w:
                try:
                    stdscr.addnstr(y, x, text, max(0, w - x - 1), attr)
                except curses.error:
                    pass

        title = f" PiX OS Drive Oversight   [{self.snap['ts']}] "
        put(row, 0, title.ljust(max(1, w - 1)), curses.color_pair(3) | curses.A_BOLD | curses.A_REVERSE)
        row += 2

        # Mounts section
        put(row, 1, "MANAGED & WATCHED NETWORK MOUNTS", curses.color_pair(3) | curses.A_BOLD)
        row += 1
        mounts = self.snap["mounts"]
        if not mounts:
            put(row, 3, "(no managed mounts — use `drive mount HOST:PATH MNT`)", curses.A_DIM)
            row += 1
        else:
            for idx, m in enumerate(mounts):
                if row >= h - 6:
                    break
                selected = idx == self.cursor
                state_str = "MOUNTED" if m["mounted"] else "DOWN   "
                state_col = curses.color_pair(1) if m["mounted"] else curses.color_pair(4)
                tags = [t for t, v in (("ro", m["ro"]), ("watch", m["watch"]), ("persist", m["persist"])) if v]
                tag_str = f"[{','.join(tags)}]" if tags else ""
                prefix = "> " if selected else "  "
                base_attr = curses.A_REVERSE if selected else 0
                put(row, 1, f"{prefix}{m['mountpoint']:<28} ", base_attr)
                put(row, 32, state_str, state_col | (curses.A_BOLD if m["mounted"] else 0))
                put(row, 41, f"{m['host']}:{m['remote_path']} {tag_str}", base_attr)
                row += 1

        row += 1
        # Shares section
        put(row, 1, f"TAILNET SHARES ({len(self.snap['shares'])})   |   RCLONE REMOTES: {', '.join(self.snap['remotes']) or 'none'}",
            curses.color_pair(3) | curses.A_BOLD)
        row += 1
        for sh in self.snap["shares"][:4]:
            if row >= h - 4:
                break
            st = "UP" if sh["alive"] else "DEAD"
            put(row, 3, f"{sh['name']:<18} {st:<5} {sh['url']}")
            row += 1

        row += 1
        online_peers = [p.get("name", "") for p in self.snap["peers"] if p.get("online")]
        put(row, 1, f"TAILNET ONLINE ({len(online_peers)}/{len(self.snap['peers'])}): {', '.join(online_peers) or 'none'}",
            curses.A_DIM)

        # Status / footer
        if time.time() < self.message_until and self.message:
            put(h - 2, 1, self.message, curses.color_pair(4) | curses.A_BOLD)
        footer = " [j/k] Select  [m] Mount/Unmount  [w] Reconcile Watched  [o] Open  [r] Refresh  [q] Quit "
        if h >= 2:
            try:
                stdscr.addnstr(h - 1, 0, footer.ljust(max(1, w - 1)), max(1, w - 1), curses.A_REVERSE)
            except curses.error:
                pass
        stdscr.refresh()

    def run(self, stdscr: Any) -> int:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_CYAN, -1)
        curses.init_pair(4, curses.COLOR_YELLOW, -1)
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.keypad(True)

        last_refresh = time.time()
        while True:
            if time.time() - last_refresh >= 5.0:
                self.refresh()
                last_refresh = time.time()
            self._draw(stdscr)
            ch = stdscr.getch()
            if ch == -1:
                time.sleep(0.1)
                continue
            if ch in (ord("q"), ord("Q"), 27):
                return 0
            elif ch in (ord("j"), curses.KEY_DOWN):
                if self.snap["mounts"]:
                    self.cursor = (self.cursor + 1) % len(self.snap["mounts"])
            elif ch in (ord("k"), curses.KEY_UP):
                if self.snap["mounts"]:
                    self.cursor = (self.cursor - 1) % len(self.snap["mounts"])
            elif ch in (ord("m"), ord("\n"), curses.KEY_ENTER):
                self._toggle_selected()
            elif ch == ord("w"):
                self._reconcile_watched()
            elif ch == ord("o"):
                m = self._selected_mount()
                if m:
                    self.set_msg(_open_path(m["mountpoint"]))
            elif ch == ord("r"):
                self.refresh()
                self.set_msg("Refreshed")


def run_tui() -> int:
    return curses.wrapper(lambda stdscr: DriveTUI().run(stdscr))
