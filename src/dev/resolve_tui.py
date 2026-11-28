#!/usr/bin/env python3
"""resolve_tui.py — Standalone fullscreen TUI for the merge queue.

The `resolve` command: queue list + detail + diff + resolve/abort/
continue/approve, driven by the shared `dev.reports` backend (the same
payloads as `dev merges`, the tasks TUI Sync tab, and merge-panel.py).

Keys: j/k move, Enter detail, d full diff, a AI-arbiter, e editor,
A approve, x abort (main), c continue (main), R refresh, ? help, q quit.

Headless/pipe fallback: when curses is unusable, prints the queue (same
as `dev merges`) and exits 0. `--print` forces the fallback.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) in sys.path:
    sys.path.remove(str(CLI_SRC))
sys.path.insert(0, str(CLI_SRC))

try:
    from dev.reports import (abort_merge, continue_merge, merge_queue,
                             resolve_conflict, station_report)
except ImportError:
    merge_queue = None  # type: ignore

try:
    from dev.approve import approve_station
except ImportError:
    approve_station = None  # type: ignore

HELP_LINES = [
    "resolve — merge queue TUI",
    "",
    "  j/k        move selection",
    "  Enter      station detail / report",
    "  d          full diff of selected station",
    "  a          resolve with AI arbiter",
    "  e          resolve with $EDITOR",
    "  A          approve + merge (test-gated, confirmed)",
    "  x          abort mid-merge (@main)",
    "  c          continue mid-merge (@main)",
    "  R          refresh queue",
    "  ?          this help",
    "  q          quit",
]


def _repo() -> Optional[Path]:
    try:
        from common.workspaces import repo_toplevel
        top = repo_toplevel()
        return Path(top) if top else None
    except Exception:
        return None


def queue_rows(queue: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten a merge_queue payload into selectable rows.

    Row: {"kind": station|worktree|main, "slug", "label",
          "conflicted", "raw"}.
    Pure function — unit-tested without curses.
    """
    rows: List[Dict[str, Any]] = []
    for st in queue.get("stations", []):
        conflict = (st.get("conflict") or {})
        conflicted = bool(conflict.get("has_conflict"))
        badge = " ⚡CONFLICT" if conflicted else ""
        rows.append({
            "kind": "station",
            "slug": st.get("slug", "?"),
            "label": (f"{st.get('slug', '?')} "
                      f"({st.get('branch', '?')}) — "
                      f"{st.get('shortstat', '')}{badge}"),
            "conflicted": conflicted,
            "raw": st,
        })
    for wt in queue.get("worktrees", []):
        conflict = (wt.get("conflict") or {})
        conflicted = bool(conflict.get("has_conflict"))
        badge = " ⚡CONFLICT" if conflicted else ""
        rows.append({
            "kind": "worktree",
            "slug": wt.get("slug", "?"),
            "label": (f"wt/{wt.get('slug', '?')} "
                      f"({wt.get('branch', '?')}) — "
                      f"{wt.get('shortstat', '')}{badge}"),
            "conflicted": conflicted,
            "raw": wt,
        })
    main = queue.get("main", {})
    if main.get("mid_merge") or main.get("has_conflict"):
        files = ", ".join((main.get("conflicting_files") or [])[:3])
        rows.append({
            "kind": "main",
            "slug": "@main",
            "label": f"@main MID-MERGE: {files}",
            "conflicted": True,
            "raw": main,
        })
    return rows


def detail_text(repo: Path, row: Dict[str, Any]) -> str:
    """Detail pane text for a row. Never raises."""
    if row["kind"] == "main":
        main = row.get("raw", {})
        files = "\n".join((main.get("conflicting_files") or [])
                          or ["(no file list)"])
        return (f"@main — main checkout mid-merge\n"
                f"path: {main.get('path', '?')}\nconflicts:\n{files}")
    if row["kind"] == "worktree":
        wt = row.get("raw", {})
        conflict = wt.get("conflict") or {}
        lines = [f"wt/{row['slug']}",
                 f"branch: {wt.get('branch', '?')}",
                 f"path: {wt.get('path', '?')}",
                 f"diff: {wt.get('shortstat', '-')}"]
        if conflict.get("operation"):
            lines.append(f"operation: {conflict['operation']}")
        if conflict.get("has_conflict"):
            lines.append("conflicts: " + ", ".join(
                conflict.get("conflicting_files", [])))
        return "\n".join(lines)
    try:
        rep = station_report(repo, row["slug"])
    except Exception as e:
        return f"report failed: {e}"
    if not rep.get("ok"):
        return f"report failed: {rep.get('detail')}"
    diff = rep.get("diff") or {}
    lines = [f"{row['slug']}",
             f"branch: {rep.get('branch', '?')} → {rep.get('base', '?')}",
             f"path: {rep.get('path', '?')}",
             f"diff: {diff.get('shortstat', '-')}"]
    conflict = rep.get("conflict") or {}
    if conflict.get("has_conflict"):
        lines.append("conflicts: " + ", ".join(
            conflict.get("conflicting_files", [])))
    if (rep.get("main_conflict") or {}).get("mid_merge"):
        lines.append("NOTE: main checkout mid-merge — resolve it first.")
    if diff.get("stat"):
        lines.append("")
        lines.append(diff["stat"][:2000])
    return "\n".join(lines)


def full_diff_text(repo: Path, row: Dict[str, Any]) -> str:
    """Full diff text for a station/worktree row. Never raises."""
    if row["kind"] == "worktree":
        from dev.station import diff_report
        branch = (row.get("raw") or {}).get("branch", "")
        if not branch or branch == "(detached)":
            return "(no branch to diff)"
        try:
            diff = diff_report(repo, "main", branch, full=True)
        except Exception as e:
            return f"diff failed: {e}"
        return diff.get("diff") or "(no diff output)"
    try:
        rep = station_report(repo, row["slug"], full_diff=True)
    except Exception as e:
        return f"diff failed: {e}"
    diff = (rep.get("diff") or {}).get("diff", "")
    return diff or "(no diff output)"


def _row_target_path(repo: Path, row: Dict[str, Any]) -> Path:
    if row["kind"] == "main":
        return repo
    if row["kind"] == "worktree":
        raw_path = (row.get("raw") or {}).get("path")
        if raw_path:
            return Path(raw_path)
    return repo / "wt" / row["slug"]


def do_resolve(repo: Path, row: Dict[str, Any], mode: str) -> Dict[str, Any]:
    """AI/editor resolve on a row. Returns a result dict. Never raises."""
    try:
        return resolve_conflict(_row_target_path(repo, row), mode)
    except Exception as e:
        return {"ok": False, "detail": str(e)}


def do_abort(repo: Path) -> Dict[str, Any]:
    try:
        return abort_merge(repo)
    except Exception as e:
        return {"ok": False, "detail": str(e)}


def do_continue(repo: Path) -> Dict[str, Any]:
    try:
        return continue_merge(repo)
    except Exception as e:
        return {"ok": False, "detail": str(e)}


def do_approve(repo: Path, row: Dict[str, Any]) -> Dict[str, Any]:
    """Test-gated approve on a station row. Never raises."""
    if approve_station is None:
        return {"ok": False, "detail": "approve backend unavailable"}
    try:
        res = approve_station(repo, row["slug"])
    except Exception as e:
        return {"ok": False, "detail": str(e)}
    if res.get("ok"):
        return {"ok": True, "detail": f"approved {row['slug']}"}
    steps = res.get("steps") or []
    failed = next((s for s in steps if not s.get("ok")), None)
    detail = (failed or {}).get("detail") or res.get("detail") or "failed"
    return {"ok": False, "detail": str(detail)}


# ---------------------------------------------------------------- curses UI


def _curses_usable() -> bool:
    try:
        import curses
        curses.setupterm(fd=sys.stdout.fileno())
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


def _run_curses(repo: Path) -> int:
    import curses

    state: Dict[str, Any] = {"rows": [], "cur": 0, "status": "",
                             "mode": "list", "detail": [], "scroll": 0,
                             "counts": {}}

    def reload_queue():
        try:
            queue = merge_queue(repo)
        except Exception as e:
            state["rows"] = []
            state["status"] = f"queue failed: {e}"
            return
        state["rows"] = queue_rows(queue)
        state["counts"] = queue.get("counts", {})
        state["cur"] = min(state["cur"], max(0, len(state["rows"]) - 1))
        counts = state["counts"]
        state["status"] = (
            f"{counts.get('stations', 0)} station(s), "
            f"{counts.get('conflicted', 0)} conflicted, "
            f"{counts.get('worktrees', 0)} worktree(s), "
            f"{counts.get('worktrees_conflicted', 0)} wt-conflicted")

    def confirm(stdscr, prompt: str) -> bool:
        h, w = stdscr.getmaxyx()
        stdscr.addnstr(h - 1, 0, f"{prompt} [y/N] ", w - 1,
                       curses.A_BOLD)
        stdscr.refresh()
        try:
            ch = stdscr.getch()
        except Exception:
            return False
        return ch in (ord("y"), ord("Y"))

    def show_text(stdscr, title: str, text: str):
        state["mode"] = "detail"
        state["detail"] = [title, ""] + text.splitlines()
        state["scroll"] = 0

    def main(stdscr):
        curses.curs_set(0)
        stdscr.keypad(True)
        try:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_RED, -1)
            curses.init_pair(2, curses.COLOR_GREEN, -1)
            curses.init_pair(3, curses.COLOR_CYAN, -1)
        except Exception:
            pass
        reload_queue()

        while True:
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            if state["mode"] == "help":
                for i, line in enumerate(HELP_LINES[:h - 2]):
                    stdscr.addnstr(i, 0, line, w - 1)
                stdscr.addnstr(h - 1, 0, "any key: back", w - 1,
                               curses.A_DIM)
                stdscr.refresh()
                stdscr.getch()
                state["mode"] = "list"
                continue
            if state["mode"] == "detail":
                lines = state["detail"]
                off = state["scroll"]
                for i in range(h - 2):
                    if off + i < len(lines):
                        stdscr.addnstr(i, 0, lines[off + i], w - 1)
                stdscr.addnstr(h - 1, 0,
                               "j/k scroll  q/Esc back", w - 1, curses.A_DIM)
                stdscr.refresh()
                ch = stdscr.getch()
                if ch in (ord("q"), 27):
                    state["mode"] = "list"
                elif ch in (ord("j"), curses.KEY_DOWN):
                    state["scroll"] = min(state["scroll"] + 1,
                                          max(0, len(lines) - (h - 2)))
                elif ch in (ord("k"), curses.KEY_UP):
                    state["scroll"] = max(0, state["scroll"] - 1)
                continue

            # list mode
            rows = state["rows"]
            header = ("resolve — merge queue "
                      f"({len(rows)} rows)   ?=help q=quit")
            stdscr.addnstr(0, 0, header, w - 1, curses.A_BOLD)
            if not rows:
                stdscr.addnstr(2, 2, "Queue empty — offboarded branches "
                               "land here via hat collect / dev station.",
                               w - 3)
            for i, row in enumerate(rows[:h - 3]):
                attr = curses.A_REVERSE if i == state["cur"] else 0
                if row["conflicted"]:
                    try:
                        attr |= curses.color_pair(1)
                    except Exception:
                        pass
                stdscr.addnstr(i + 1, 1, row["label"][:w - 3], w - 3, attr)
            stdscr.addnstr(h - 1, 0, state["status"][:w - 1], w - 1,
                           curses.A_DIM)
            stdscr.refresh()

            try:
                ch = stdscr.getch()
            except KeyboardInterrupt:
                return 0
            if ch in (ord("q"),):
                return 0
            if ch in (ord("R"),):
                reload_queue()
            elif ch in (ord("?"),):
                state["mode"] = "help"
            elif ch in (ord("j"), curses.KEY_DOWN):
                state["cur"] = min(state["cur"] + 1, len(rows) - 1)
            elif ch in (ord("k"), curses.KEY_UP):
                state["cur"] = max(0, state["cur"] - 1)
            elif not rows:
                pass
            elif ch in (curses.KEY_ENTER, 10, 13):
                show_text(stdscr, rows[state["cur"]]["slug"],
                          detail_text(repo, rows[state["cur"]]))
            elif ch in (ord("d"),):
                row = rows[state["cur"]]
                if row["kind"] == "main":
                    state["status"] = "@main has no branch diff"
                else:
                    show_text(stdscr, f"diff {row['slug']}",
                              full_diff_text(repo, row))
            elif ch in (ord("a"),):
                row = rows[state["cur"]]
                res = do_resolve(repo, row, "ai")
                state["status"] = str(res.get("detail"))
                reload_queue()
            elif ch in (ord("e"),):
                row = rows[state["cur"]]
                curses.endwin()
                res = do_resolve(repo, row, "editor")
                state["status"] = str(res.get("detail"))
                reload_queue()
            elif ch in (ord("A"),):
                row = rows[state["cur"]]
                if row["kind"] == "main":
                    state["status"] = "cannot approve @main"
                elif row["kind"] == "worktree":
                    state["status"] = ("cannot approve worktree "
                                       "(stations only)")
                elif confirm(stdscr,
                             f"Test-gate + merge {row['slug']}?"):
                    curses.endwin()
                    print(f"approving {row['slug']} (test gate running)…")
                    res = do_approve(repo, row)
                    state["status"] = str(res.get("detail"))
                    reload_queue()
            elif ch in (ord("x"),):
                row = rows[state["cur"]]
                if row["kind"] != "main":
                    state["status"] = "abort applies to @main only"
                elif confirm(stdscr, "Abort the merge on main?"):
                    res = do_abort(repo)
                    state["status"] = str(res.get("detail"))
                    reload_queue()
            elif ch in (ord("c"),):
                row = rows[state["cur"]]
                if row["kind"] != "main":
                    state["status"] = "continue applies to @main only"
                else:
                    res = do_continue(repo)
                    state["status"] = str(res.get("detail"))
                    reload_queue()

    try:
        import curses
        return curses.wrapper(main) or 0
    except KeyboardInterrupt:
        return 0


# ---------------------------------------------------------------- entry


def print_queue(repo: Path, as_json: bool = False) -> int:
    """Headless fallback: print the queue like `dev merges`."""
    try:
        queue = merge_queue(repo)
    except Exception as e:
        print(f"resolve: queue failed: {e}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(queue, indent=2))
        return 0
    counts = queue.get("counts", {})
    print(f"Merge queue: {counts.get('stations', 0)} station(s), "
          f"{counts.get('conflicted', 0)} conflicted, "
          f"{counts.get('worktrees', 0)} worktree(s), "
          f"{counts.get('worktrees_conflicted', 0)} wt-conflicted"
          f"{', MAIN MID-MERGE' if counts.get('mid_merge') else ''}")
    for row in queue_rows(queue):
        mark = "CONFLICT" if row["conflicted"] else "ok"
        print(f"  [{mark}] {row['label']}")
    main = queue.get("main", {})
    if main.get("mid_merge") or main.get("has_conflict"):
        print("Hint: run `resolve` on a terminal for abort/continue, or "
              "`dev resolve --abort | --continue`.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolve",
        description="Standalone merge-queue TUI (stations + conflicts + "
                    "approve). Falls back to a printed queue when headless.")
    parser.add_argument("--print", action="store_true",
                        help="Print the queue instead of opening the TUI")
    parser.add_argument("--json", action="store_true",
                        help="JSON output (implies --print)")
    parser.add_argument("--repo", default=None, help="Repo path")
    args = parser.parse_args(argv)

    if merge_queue is None:
        print("resolve: dev.reports backend unavailable",
              file=sys.stderr)
        return 1
    repo = Path(args.repo) if args.repo else _repo()
    if repo is None:
        print("resolve: not inside a git checkout", file=sys.stderr)
        return 1
    if args.json or args.print or not _curses_usable():
        return print_queue(repo, as_json=args.json)
    return _run_curses(repo)


if __name__ == "__main__":
    sys.exit(main())
