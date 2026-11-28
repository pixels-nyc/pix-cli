"""tasks_provider.py — trix Domain Provider for Tasks, Sub-Tasks & DAG Swarms.

Integrates calendar.db / tasks.py into trix with:
- Sub-tasks as first-class child items with progress bar rollup.
- Tiered Launch ([l]) vs. Concurrent Swarm ([S]) execution binary.
- Procedural subtask decomposition ([g]).
- Dual breakout: floating task editor ([f] via smart-open) and chronic daemon ([w]).
- Live tmux worker streaming in Column 3.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base_provider import (
    BaseProvider,
    get_visible_width,
    launch_breakout_floating,
    launch_breakout_terminal,
    truncate_ansi,
)

# Safe imports from tasks subsystem
_TASKS_MOD = None
_SOLVE_MOD = None


def get_tasks_mod():
    global _TASKS_MOD
    if _TASKS_MOD is None:
        try:
            import tasks.tasks as tmod
            _TASKS_MOD = tmod
        except Exception:
            try:
                from ..tasks import tasks as tmod
                _TASKS_MOD = tmod
            except Exception:
                pass
    return _TASKS_MOD


def get_bus_mod():
    try:
        import bus.work_order as bmod
        return bmod
    except Exception:
        try:
            from ..bus import work_order as bmod
            return bmod
        except Exception:
            pass
    return None


def resolve_solve_destination(target: Optional[Dict[str, Any]]) -> str:
    """Destination node for a single-node `tasks solve --destination` dispatch.

    Precedence: explicit task destination → task data destination →
    selected node → "local". Never raises; planning/62 D4 wiring only,
    spawn authority stays with `pix run` downstream.
    """
    try:
        if isinstance(target, dict):
            data = target.get("data") or {}
            dest = (target.get("destination") or data.get("destination")
                    or target.get("node") or data.get("node"))
            if dest:
                return str(dest)
    except Exception:
        pass
    return "local"


def build_solve_dispatch_argv(task_ids: List[int],
                              destination: Optional[str] = None,
                              mode: str = "immediate") -> List[str]:
    """argv for `tasks solve <ids> --destination <node>` (planning/62 D4)."""
    argv = ["solve"] + [str(t) for t in (task_ids or [])]
    if mode:
        argv += ["--mode", str(mode)]
    if destination:
        argv += ["--destination", str(destination)]
    return argv


def build_bus_fanout_request(task_id: Any,
                             nodes: List[str],
                             destination: Optional[str] = None) -> Dict[str, Any]:
    """Work-order bus fan-out plan for a task solve (planning/62 D4).

    Returns a plain dict (wo_id, nodes, cmd); the caller hands it to
    `bus.work_order.dispatch_fanout_work_orders`. Pure: no spawning here.
    """
    seen: List[str] = []
    for n in (nodes or []):
        s = str(n or "").strip()
        if s and s not in seen:
            seen.append(s)
    if destination and str(destination) not in seen:
        seen.append(str(destination))
    if not seen:
        seen = ["local"]
    tid = str(task_id) if task_id is not None else "0"
    return {
        "wo_id": f"TASK-{tid}-SOLVE",
        "nodes": seen,
        "cmd": ["tasks", "solve", tid],
    }


def get_solve_mod():
    global _SOLVE_MOD
    if _SOLVE_MOD is None:
        try:
            import tasks.task_solve as smod
            _SOLVE_MOD = smod
        except Exception:
            try:
                from ..tasks import task_solve as smod
                _SOLVE_MOD = smod
            except Exception:
                pass
    return _SOLVE_MOD


def resolve_tasks_db_path() -> Path:
    env_db = os.environ.get("TASKS_DB") or os.environ.get("SYSTEM_CALENDAR_DB_PATH")
    if env_db and os.path.exists(env_db):
        return Path(env_db)
    p_menus = Path.home() / ".config" / "system-menus" / "calendar.db"
    if p_menus.exists():
        return p_menus
    p = Path.home() / ".config" / "calendar" / "calendar.db"
    if p.exists():
        return p
    p_local = Path.home() / ".local" / "share" / "pixos" / "calendar.db"
    if p_local.exists():
        return p_local
    return p_menus


class TasksProvider(BaseProvider):
    """Provider for Tasks & DAG view in trix (F2)."""

    def __init__(self):
        super().__init__(
            name="Tasks & DAG",
            shortcut="F2",
            description="Autonomous tasks, tiered sub-task launches, and swarm worktrees",
        )
        self.db_path = resolve_tasks_db_path()
        self._cached_tasks: List[Dict[str, Any]] = []
        self._cached_subtasks: Dict[int, List[Dict[str, Any]]] = {}
        self._cached_mtime: float = 0.0
        self.selected_filter: str = "active"
        self.tail_worker_index: int = 0
        self.col3_mode: str = "detail"

    def _refresh_cache_if_needed(self) -> None:
        now = time.monotonic()
        if (now - self.last_cache_time) < 1.0:
            return

        db_file = self.db_path
        if not db_file.exists():
            self._cached_tasks = []
            self._cached_subtasks = {}
            self.last_cache_time = now
            return

        try:
            mtime = os.path.getmtime(db_file)
            if mtime == self._cached_mtime and self._cached_tasks:
                self.last_cache_time = now
                return

            conn = sqlite3.connect(str(db_file), timeout=1.0)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()

            # Query top-level tasks
            try:
                cur.execute("""
                    SELECT id, title, description, status, priority, due_date,
                           tags, role, mode, hat, agent_id, updated_at,
                           origin, destination
                    FROM tasks
                    ORDER BY CASE priority
                        WHEN 'urgent' THEN 1
                        WHEN 'high' THEN 2
                        WHEN 'medium' THEN 3
                        ELSE 4 END, id DESC
                """)
            except Exception:
                cur.execute("""
                    SELECT id, title, description, status, priority, due_date
                    FROM tasks
                    ORDER BY CASE priority
                        WHEN 'urgent' THEN 1
                        WHEN 'high' THEN 2
                        WHEN 'medium' THEN 3
                        ELSE 4 END, id DESC
                """)
            tasks = [dict(r) for r in cur.fetchall()]

            # Query subtasks
            subtasks_by_parent: Dict[int, List[Dict[str, Any]]] = {}
            try:
                cur.execute("""
                    SELECT id, task_id, title, status, position, hat, updated_at
                    FROM task_subtasks
                    ORDER BY task_id, position ASC, id ASC
                """)
                for r in cur.fetchall():
                    s = dict(r)
                    pid = s.get("task_id")
                    if pid:
                        subtasks_by_parent.setdefault(pid, []).append(s)
            except Exception:
                # If subtasks table not yet migrated, fall back gracefully
                pass

            conn.close()
            self._cached_tasks = tasks
            self._cached_subtasks = subtasks_by_parent
            self._cached_mtime = mtime
            self.last_cache_time = now
        except Exception:
            self.last_cache_time = now

    def get_col1_items(self) -> List[Dict[str, Any]]:
        self._refresh_cache_if_needed()
        all_t = self._cached_tasks
        active_cnt = sum(1 for t in all_t if t.get("status") != "completed")
        completed_cnt = sum(1 for t in all_t if t.get("status") == "completed")
        urgent_cnt = sum(1 for t in all_t if t.get("priority") in ("urgent", "high") and t.get("status") != "completed")

        items = [
            {
                "type": "task_filter",
                "id": "active",
                "label": "Active & Pending",
                "icon": "⚡",
                "count": active_cnt,
            },
            {
                "type": "task_filter",
                "id": "urgent",
                "label": "High & Urgent",
                "icon": "🔥",
                "count": urgent_cnt,
            },
            {
                "type": "task_filter",
                "id": "all",
                "label": "All Tasks",
                "icon": "📋",
                "count": len(all_t),
            },
            {
                "type": "task_filter",
                "id": "completed",
                "label": "Completed Archive",
                "icon": "✓",
                "count": completed_cnt,
            },
        ]
        return items

    def get_col2_items(self, col1_item: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        self._refresh_cache_if_needed()
        filter_id = (col1_item.get("id") if col1_item else "active") or "active"
        self.selected_filter = filter_id

        filtered: List[Dict[str, Any]] = []
        for t in self._cached_tasks:
            st = t.get("status", "pending")
            prio = t.get("priority", "medium")
            if filter_id == "active" and st == "completed":
                continue
            elif filter_id == "urgent" and (prio not in ("urgent", "high") or st == "completed"):
                continue
            elif filter_id == "completed" and st != "completed":
                continue
            filtered.append(t)

        items: List[Dict[str, Any]] = []
        wt_root = Path(os.environ.get("PIXOS_DIR") or os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "wt"

        for t in filtered:
            tid = t.get("id", 0)
            subs = self._cached_subtasks.get(tid, [])
            total_subs = len(subs)
            done_subs = sum(1 for s in subs if s.get("status") == "completed")
            pct = int((done_subs / total_subs) * 100) if total_subs else 0

            # Parent Task Header Row
            raw_title = t.get("title", "")
            prog_badge = f" \x1b[38;5;142m[{done_subs}/{total_subs}]\x1b[0m" if total_subs else ""
            items.append({
                "type": "task",
                "id": tid,
                "task_id": tid,
                "title": f"{raw_title}{prog_badge}",
                "raw_title": raw_title,
                "status": t.get("status", "pending"),
                "priority": t.get("priority", "medium"),
                "due_date": t.get("due_date"),
                "hat": t.get("hat") or "developer",
                "subtasks_count": total_subs,
                "subtasks_done": done_subs,
                "subtasks_pct": pct,
                "data": t,
            })

            # Check if active conflict worktree exists for this task
            arb_path = wt_root / f"task-{tid}-arbiter"
            has_conflict = arb_path.exists()

            # Hierarchical Sub-Tasks indented under parent
            for s in subs:
                s_title = s.get("title", "")
                s_status = s.get("status", "pending")
                sid = s.get("id", 0)
                sess_name = f"task-{tid}-subtask-{sid}"
                wt_sub = wt_root / sess_name
                is_running = wt_sub.exists()

                if s_status == "completed":
                    s_icon = "\x1b[38;5;108m✓\x1b[0m"
                    badge = " \x1b[38;5;108m[merged]\x1b[0m"
                elif s_status == "waiting_approval":
                    s_icon = "\x1b[38;5;196m💀\x1b[0m"
                    badge = " \x1b[38;5;196m[STALLED]\x1b[0m"
                elif is_running:
                    s_icon = "\x1b[38;5;214m⠋\x1b[0m"
                    badge = f" \x1b[38;5;214m[wt/{sess_name}]\x1b[0m"
                else:
                    s_icon = "\x1b[38;5;244m○\x1b[0m"
                    badge = " \x1b[38;5;244m[pending]\x1b[0m"

                if s_title.lower().startswith("scenario:") or s.get("scenario_id"):
                    badge += " \x1b[38;5;178m[󰄬 scenario]\x1b[0m"

                items.append({
                    "type": "subtask",
                    "id": sid,
                    "subtask_id": sid,
                    "parent_id": tid,
                    "task_id": tid,
                    "title": f"   ├─ [{s_icon}] {sid}: {s_title}{badge}",
                    "raw_title": s_title,
                    "status": s_status,
                    "hat": s.get("hat") or t.get("hat") or "developer",
                    "session_name": sess_name,
                    "is_running": is_running,
                    "data": s,
                    "parent_task": t,
                })

            if has_conflict:
                items.append({
                    "type": "conflict_hub",
                    "id": f"conflict-{tid}",
                    "task_id": tid,
                    "parent_id": tid,
                    "title": f"   └─ \x1b[1;31m⚡ CONFLICT:\x1b[0m wt/task-{tid}-arbiter (Press \x1b[1;36m[m]\x1b[0m Arbiter / \x1b[1;33m[e]\x1b[0m Neovim)",
                    "arbiter_path": str(arb_path),
                    "data": t,
                })

        if not items:
            items.append({
                "type": "task_empty",
                "label": f"No tasks in '{filter_id}' filter",
                "action": "quick_add",
            })
            items.append({
                "type": "task_action",
                "label": "➕ Quick-Add New Task [n / +]",
                "action": "quick_add",
            })
        return items

    def render_col3(
        self,
        target: Optional[Dict[str, Any]],
        width: int,
        height: int,
    ) -> List[str]:
        if not target or target.get("type") in ("task_empty", "task_filter"):
            return self.format_box(
                "TASKS COCKPIT",
                [
                    "Select a Task or Sub-Task in Column 2 to inspect details.",
                    "",
                    "Quick Shortcuts:",
                    "  [Space] / [x] Toggle Status (pending ↔ done)",
                    "  [p]           Cycle Priority",
                    "  [l]           Tiered Launch (sequential worker)",
                    "  [S]           Concurrent Swarm (parallel worktrees)",
                    "  [g]           Procedural Sub-Task Decomposition",
                    "  [f]           Floating Task Editor (smart-open)",
                    "  [w]           Chronic Socket Daemon Solve",
                    "  [n]           Quick-Add Task or Subtask",
                ],
                width,
            )

        t_data = target.get("data", {})
        is_sub = (target.get("type") == "subtask")
        is_conflict_target = (target.get("type") == "conflict_hub")
        tid = target.get("task_id") or target.get("id") or 0
        title = target.get("title", "")
        status = target.get("status", "pending")
        hat = target.get("hat", "developer")

        if getattr(self, "col3_mode", "detail") == "runs":
            return self._render_run_group(tid, width, height)

        # Check if this task has subtasks or active swarm worktrees
        subs = self._cached_subtasks.get(tid, [])
        wt_root = Path(os.environ.get("PIXOS_DIR") or os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "wt"
        arb_wt = wt_root / f"task-{tid}-arbiter"
        has_conflict = arb_wt.exists() or is_conflict_target

        if subs or has_conflict or is_sub:
            # Render Swarm Radar Cockpit
            workers_list = []
            active_cnt = 0
            for idx, s in enumerate(subs, 1):
                sid = s.get("id", idx)
                s_hat = s.get("hat", "developer")
                s_st = s.get("status", "pending")
                s_sess = f"task-{tid}-subtask-{sid}"
                s_wt = f"wt/{s_sess}"
                is_run = (wt_root / s_sess).exists()
                if is_run and s_st != "completed":
                    st_label = "\x1b[1;32m● Running\x1b[0m"
                    active_cnt += 1
                elif s_st == "completed":
                    st_label = "\x1b[1;36m✓ Merged\x1b[0m"
                elif s_st == "waiting_approval":
                    st_label = "\x1b[1;31m💀 Stalled\x1b[0m"
                else:
                    st_label = "\x1b[2m○ Pending\x1b[0m"
                s_orig = s.get("origin") or t_data.get("origin") or "local:main"
                s_dest = s.get("destination") or t_data.get("destination") or "local"
                workers_list.append({
                    "idx": idx,
                    "session": s_sess,
                    "hat": s_hat,
                    "worktree": s_wt,
                    "status": st_label,
                    "origin": s_orig,
                    "destination": s_dest,
                })

            if has_conflict:
                workers_list.append({
                    "idx": len(workers_list) + 1,
                    "session": f"task-{tid}-arbiter",
                    "hat": "coordinator",
                    "worktree": f"wt/task-{tid}-arbiter",
                    "status": "\x1b[1;31m⚡ Conflict\x1b[0m",
                })

            total_subs = len(subs)
            done_subs = sum(1 for s in subs if s.get("status") == "completed")
            pct = int((done_subs / total_subs) * 100) if total_subs else 0
            bar = f"[{'█' * (pct // 10)}{'░' * (10 - pct // 10)}] {done_subs}/{total_subs} ({pct}%)"

            rows = [
                f"Active Workers: \x1b[1;32m{active_cnt} running\x1b[0m │ Staging: \x1b[1;36mtask-{tid}-staging\x1b[0m │ Mode: \x1b[1;35mConcurrent\x1b[0m",
                f"Progress:       \x1b[1;36m{bar}\x1b[0m",
                "",
                " Worker Pane             Hat        Worktree               Status",
                " --------------------------------------------------------------------",
            ]
            sel_idx = (self.tail_worker_index % len(workers_list)) if workers_list else 0
            for w in workers_list:
                sel_mark = "▶" if (w["idx"] - 1 == sel_idx) else " "
                w_pane = f"[{w['idx']}] {w['session']}"[:24].ljust(24)
                w_hat = f"{w['hat']}"[:10].ljust(10)
                w_wt = f"{w['worktree']}"[:22].ljust(22)
                w_od = (f" \x1b[2m💻 {w.get('origin', 'local:main')} → "
                        f"🚀 {w.get('destination', 'local')}\x1b[0m")
                rows.append(f"{sel_mark}{w_pane} {w_hat} {w_wt} {w['status']}{w_od}")

            rows.append("")
            rows.append(" \x1b[1;36m[Tab/1-9]\x1b[0m Switch Tail │ \x1b[1;33m[m]\x1b[0m AI Arbiter │ \x1b[1;32m[e]\x1b[0m 3-Way Neovim │ \x1b[1;35m[a]\x1b[0m Accept")

            # Selected stream live tail
            selected_w = workers_list[sel_idx] if workers_list else None
            tail_sess = selected_w["session"] if selected_w else f"task-{tid}-worker"
            stream_hdr = f"── LIVE TERMINAL STREAM ── ● tail: {tail_sess} "
            rows.append(stream_hdr + "─" * max(2, width - len(stream_hdr) - 1))

            stream_lines = []
            try:
                p_cap = subprocess.run(["tmux", "-L", "tasks", "capture-pane", "-p", "-t", tail_sess], capture_output=True, text=True, timeout=1)
                if p_cap.returncode != 0:
                    p_cap = subprocess.run(["tmux", "capture-pane", "-p", "-t", tail_sess], capture_output=True, text=True, timeout=1)
                if p_cap.returncode == 0:
                    stream_lines = [ln for ln in p_cap.stdout.splitlines() if ln.strip()]
            except Exception:
                pass

            avail_tail_lines = max(2, height - len(rows) - 2)
            if stream_lines:
                rows.extend(stream_lines[-avail_tail_lines:])
            else:
                rows.append(f" [super@tp ~]$ # worker stream waiting for execution")

            box_title = f"󰚩 SWARM RADAR COCKPIT: Task #{tid}"
            lines = self.format_box(box_title, rows, width)
            while len(lines) < height:
                lines.append(" " * width)
            return lines[:height]

        st_badge = "\x1b[1;32m● COMPLETED\x1b[0m" if status == "completed" else "\x1b[1;33m● PENDING\x1b[0m"
        rows: List[str] = [
            f"Type:     {'Sub-Task (Child)' if is_sub else 'Parent Task'} [#{tid}]",
            f"Title:    \x1b[1;37m{title}\x1b[0m",
            f"Status:   {st_badge}  │  Hat: \x1b[1;36m👒 {hat}\x1b[0m",
        ]

        if not is_sub:
            prio = target.get("priority", "medium")
            p_color = "\x1b[1;31m" if prio in ("urgent", "high") else "\x1b[1;32m"
            t_orig = target.get("origin") or (target.get("data") or {}).get("origin") or "local:main"
            t_dest = target.get("destination") or (target.get("data") or {}).get("destination") or "local"
            rows.append(f"Priority: {p_color}{prio.upper()}\x1b[0m  │  Due: {target.get('due_date') or 'None'}")
            rows.append(f"Origin:   \x1b[1;34m💻 {t_orig}\x1b[0m  │  Destination: \x1b[1;35m🚀 {t_dest}\x1b[0m")
            rows.append("")
            rows.append("\x1b[1;37mExecution Binary:\x1b[0m")
            rows.append("  \x1b[1;36m[l]\x1b[0m Tiered Launch (1 sequential worker walking sub-tasks)")
            rows.append("  \x1b[1;35m[S]\x1b[0m Concurrent Swarm (parallel workers in wt/ branches)")
            rows.append("  \x1b[1;33m[g]\x1b[0m Procedural Subtask Decomposition  │  \x1b[1;33m[u]\x1b[0m Story Radar")
            rows.append("  \x1b[1;36m[f]\x1b[0m Floating Editor  │  \x1b[1;32m[w]\x1b[0m Chronic Daemon")

            raw_d = target.get("description", "") or (target.get("data") or {}).get("description", "") or ""
            if any(k in raw_d.lower() for k in ("given", "when", "then", "as a", "i want")):
                try:
                    from magic.schema_parser import parse_prompt_to_story
                    st = parse_prompt_to_story(raw_d)
                    if st and st.get("scenarios"):
                        rows.append("")
                        rows.append(f"\x1b[1;35m── 󰚩 ACCEPTANCE RADAR ──\x1b[0m")
                        rows.append(f"\x1b[1;37mAs a:\x1b[0m {st.get('role', 'user')} \x1b[1;37mGoal:\x1b[0m {st.get('desire', '')[:35]}")

                        # Check worktree cache for live execution chips
                        cached_scenarios = {}
                        try:
                            from magic.scenario_evaluator import read_worktree_acceptance_cache, resolve_task_worktree
                            wt_path = resolve_task_worktree(tid)
                            c_data = read_worktree_acceptance_cache(wt_path)
                            if c_data:
                                for cs in c_data.get("scenarios", []):
                                    cached_scenarios[cs.get("index", 0)] = cs
                        except Exception:
                            pass

                        for s_idx, sc in enumerate(st.get("scenarios", [])[:4]):
                            c_item = cached_scenarios.get(s_idx)
                            if c_item:
                                if c_item.get("passed"):
                                    dur = c_item.get("duration_ms", 0)
                                    v_badge = f"\x1b[1;32m[󰄬 PASS]\x1b[0m \x1b[2m({dur}ms)\x1b[0m"
                                else:
                                    code = c_item.get("exit_code", 1)
                                    v_badge = f"\x1b[1;31m[󰅚 FAIL]\x1b[0m \x1b[2m(exit {code})\x1b[0m"
                            elif sc.get("verified"):
                                v_badge = "\x1b[1;32m[󰄬 PASS]\x1b[0m"
                            elif sc.get("test_cmd"):
                                v_badge = "\x1b[1;33m[󰌪 PENDING]\x1b[0m"
                            else:
                                v_badge = "\x1b[2m[○ SPEC]\x1b[0m"

                            rows.append(f"  {v_badge} \x1b[1;33m{sc.get('title', '')[:30]}\x1b[0m \x1b[2m({sc.get('hat', 'developer')})\x1b[0m")
                            rows.append(f"    \x1b[36mG:\x1b[0m {sc.get('given', '')[:38]}")
                            rows.append(f"    \x1b[33mW:\x1b[0m {sc.get('when', '')[:38]}")
                            rows.append(f"    \x1b[32mT:\x1b[0m {sc.get('then', '')[:38]}")
                except Exception:
                    pass
        else:
            parent = target.get("parent_task", {})
            rows.append(f"Parent:   #{target.get('parent_id')} \x1b[2m{parent.get('title', '')}\x1b[0m")
            rows.append("")
            rows.append("Sub-Task Actions:")
            rows.append("  \x1b[1;36m[Space]\x1b[0m Toggle Done  │  \x1b[1;36m[a]\x1b[0m Solve Sub-Task")
            rows.append("  \x1b[1;36m[f]\x1b[0m Floating Nvim  │  \x1b[1;32m[w]\x1b[0m Chronic Solve")

        # Check if active tmux worker session is running for this task
        worker_sess = f"task-{tid}-worker"
        p_check = subprocess.run(["tmux", "-L", "tasks", "has-session", "-t", worker_sess], capture_output=True)
        if p_check.returncode == 0:
            rows.append("")
            rows.append(f"\x1b[1;32m● LIVE CHRONIC WORKER: tasks:{worker_sess}\x1b[0m [Enter to Attach]")

        # Ledger-backed linked runs for this task (all harnesses/sockets).
        rows.append("")
        rows.append("\x1b[1;35m── LINKED RUNS ──\x1b[0m  \x1b[2m[r] run-group view\x1b[0m")
        for run_line in self._linked_run_rows(tid, width):
            rows.append(run_line)

        box_title = f"SUBTASK #{target.get('subtask_id')}" if is_sub else f"TASK #{tid}"
        lines = self.format_box(box_title, rows, width)
        while len(lines) < height:
            lines.append(" " * width)
        return lines[:height]

    def _linked_runs(self, tid: Any) -> List[Dict[str, Any]]:
        """Ledger rows linked to this task id. Never raises."""
        try:
            from common.run_ledger import run_group_detail
            return run_group_detail("task_id", str(tid))
        except Exception:
            return []

    def _linked_run_rows(self, tid: Any, width: int) -> List[str]:
        runs = self._linked_runs(tid)
        if not runs:
            return [" \x1b[2mNo linked runs — spawn with task #{} to link.\x1b[0m".format(tid)]
        status_dot = {
            "running": "\x1b[1;32m●\x1b[0m",
            "waiting": "\x1b[1;33m●\x1b[0m",
            "paused": "\x1b[1;36m●\x1b[0m",
            "idle": "\x1b[2m○\x1b[0m",
        }
        rows = []
        for r in runs[:8]:
            dot = status_dot.get(r.get("status", ""), "\x1b[2m○\x1b[0m")
            sess = (r.get("session_name") or r.get("name") or "?")[:20]
            sock = (r.get("socket_name") or "?")[:10]
            hat = (r.get("hat") or "—")[:10]
            rows.append(f" {dot} \x1b[1;37m{sess}\x1b[0m \x1b[2m{sock} · {hat}\x1b[0m")
        if len(runs) > 8:
            rows.append(f" \x1b[2m… +{len(runs) - 8} more ([r] for full group)\x1b[0m")
        return rows

    def _render_run_group(self, tid: Any, width: int,
                          height: int) -> List[str]:
        """Full run-group view for one task, hat-grouped. Never raises."""
        try:
            from common.run_ledger import group_runs
            groups = group_runs("hat")
        except Exception:
            groups = {}
        runs = self._linked_runs(tid)
        live = sum(1 for r in runs
                   if r.get("status") in ("running", "waiting",
                                           "idle", "paused"))
        rows = [
            f"Task \x1b[1;37m#{tid}\x1b[0m │ "
            f"Runs: \x1b[1;32m{live} live / {len(runs)} total\x1b[0m  "
            f"\x1b[2m[r] back to detail\x1b[0m",
            "",
        ]
        if not runs:
            rows.append(" \x1b[2mNo linked runs for this task.\x1b[0m")
            rows.append(" \x1b[2mSpawn with task #{} to link a worker.\x1b[0m".format(tid))
        else:
            by_hat: Dict[str, List[Dict[str, Any]]] = {}
            for r in runs:
                by_hat.setdefault(r.get("hat") or "unassigned", []).append(r)
            for hat, members in sorted(by_hat.items()):
                rows.append(f" \x1b[1;36m👒 {hat}\x1b[0m "
                            f"\x1b[2m({len(members)})\x1b[0m")
                for r in members[:12]:
                    st = r.get("status", "?")
                    st_c = ("\x1b[1;32m" if st == "running"
                            else "\x1b[1;33m" if st == "waiting"
                            else "\x1b[2m")
                    sess = (r.get("session_name") or r.get("name") or "?")[:24]
                    sock = (r.get("socket_name") or "?")[:10]
                    rows.append(f"   {st_c}{st[:8].ljust(8)}\x1b[0m "
                                f"\x1b[1;37m{sess}\x1b[0m \x1b[2m{sock}\x1b[0m")
                if len(members) > 12:
                    rows.append(f"   \x1b[2m… +{len(members) - 12} more\x1b[0m")
        if groups:
            rows.append("")
            chips = "  ".join(f"{h}:{g['live']}/{g['count']}"
                              for h, g in list(groups.items())[:6])
            rows.append(f" \x1b[2mFleet hats — {chips}\x1b[0m")
        lines = self.format_box(f"RUN GROUP: Task #{tid}", rows, width)
        while len(lines) < height:
            lines.append(" " * width)
        return lines[:height]

    def handle_key(self, key: str, tui: Any, target: Optional[Dict[str, Any]]) -> bool:
        if not target:
            if key in ('n', '+'):
                tui.action_open_task_modal()
                return True
            return False

        t_type = target.get("type")
        tid = target.get("task_id") or target.get("id") or 0

        # [Space] / [x]: Toggle status
        if key in (' ', 'x'):
            self._toggle_status(target)
            self.invalidate_cache()
            tui.set_status(f"Toggled status for task #{tid}")
            return True

        # [p]: Cycle priority
        elif key in ('p',):
            if t_type == "task":
                self._cycle_priority(target)
                self.invalidate_cache()
                tui.set_status(f"Updated priority for task #{tid}")
                return True

        # [h]: Cycle Hat for subtask
        elif key in ('h',):
            if t_type == "subtask":
                self._cycle_subtask_hat(target)
                self.invalidate_cache()
                tui.set_status(f"Updated Hat for subtask #{target.get('id')} to {target.get('hat')}")
                return True

        # [l]: Tiered Launch (single sequential worker) OR Focused subtask worker
        elif key in ('l',):
            if t_type == "subtask":
                smod = get_solve_mod()
                if smod and hasattr(smod, "dispatch_subtask_worker"):
                    res = smod.dispatch_subtask_worker(
                        target.get("task_id"),
                        target.get("subtask_id") or target.get("id"),
                        db_path=self.db_path,
                    )
                    tui.set_status(f"🚀 Dispatched worker for Subtask #{target.get('id')} ({res.get('hat')})")
                else:
                    tui.set_status(f"Failed to dispatch worker for Subtask #{target.get('id')}")
                self.invalidate_cache()
                return True
            else:
                self._dispatch_solve(target, mode="single_step", auto=True)
                tui.set_status(f"🚀 Dispatched Tiered Launch for task #{tid}")
                return True

        # [S]: Concurrent Swarm (parallel multi-worktree fan-out)
        elif key in ('S',):
            self._dispatch_solve(target, mode="simultaneous", auto=True)
            tui.set_status(f"⚡ Dispatched Concurrent Swarm for task #{tid}")
            return True

        # [g]: Procedural subtask decomposition
        elif key in ('g',):
            self._procedural_decompose(target)
            self.invalidate_cache()
            tui.set_status(f"Generated procedural sub-tasks for task #{tid}")
            return True

        # [v]: Execute scenario verification tests & update radar chips
        elif key in ('v',):
            def _async_eval():
                try:
                    from magic.scenario_evaluator import evaluate_task_scenarios
                    res = evaluate_task_scenarios(task_id=tid, auto_nudge=False, db_path=self.db_path)
                    p_cnt = res.get("passed_count", 0)
                    t_cnt = res.get("total_count", 0)
                    tui.set_status(f"Acceptance Radar: {p_cnt}/{t_cnt} scenarios passed for task #{tid}")
                    self.invalidate_cache()
                except Exception as e:
                    tui.set_status(f"Scenario verify error: {e}")

            import threading
            threading.Thread(target=_async_eval, daemon=True).start()
            tui.set_status(f"Running scenario verification for task #{tid}...")
            return True

        # [V]: Verification gate and automated completion
        elif key in ('V',):
            smod = get_solve_mod()
            if smod and hasattr(smod, "verify_and_complete_parent_task"):
                res = smod.verify_and_complete_parent_task(tid, db_path=self.db_path)
                if res.get("completed"):
                    tui.set_status(f"✓ Task #{tid} verified and completed!")
                else:
                    tui.set_status(f"Verification gate: {res.get('pending_count', 0)} subtasks still pending")
                self.invalidate_cache()
                return True

        # [u]: Parse or inspect User Story & Given/When/Then Acceptance Criteria
        elif key in ('u', 'U'):
            try:
                from magic.schema_parser import parse_prompt_to_story
                raw_d = target.get("description", "") or (target.get("data") or {}).get("description", "") or target.get("title", "")
                st = parse_prompt_to_story(raw_d)
                sc_count = len(st.get("scenarios", []))
                tui.set_status(f"User Story: {st.get('role')} wants '{st.get('desire')[:30]}' ({sc_count} scenarios)")
            except Exception as e:
                tui.set_status(f"Story parse: {e}")
            return True

        # [f]: Floating Task Editor via smart-open
        elif key in ('f',):
            note_path = Path.home() / ".config" / "calendar" / "notes" / f"task_{tid}.md"
            if not note_path.exists():
                note_path.parent.mkdir(parents=True, exist_ok=True)
                note_path.write_text(f"# Task #{tid}: {target.get('title')}\n\n## Checklists\n- [ ] Initial design\n- [ ] Implementation\n")
            launch_breakout_floating(str(note_path), mode="edit", width=70, draw_type="scratchpad")
            tui.set_status(f"Opened floating task editor for #{tid}")
            return True

        # [m]: Dispatch AI Coordinator Arbiter
        elif key in ('m',):
            try:
                from magic.worktree_hub import spawn_ai_arbiter
                res = spawn_ai_arbiter(f"task-{tid}-arbiter")
                if res.get("success"):
                    tui.set_status(f"󰚩 Spawned AI Arbiter for task #{tid} ({res.get('session')})")
                else:
                    tui.set_status(f"Arbiter: {res.get('error', 'failed to spawn')}")
            except Exception as e:
                tui.set_status(f"Arbiter error: {e}")
            return True

        # [e]: 3-way Neovim Conflict Editor breakout via smart-open
        elif key in ('e',):
            try:
                from magic.worktree_hub import open_conflict_editor
                ok = open_conflict_editor(f"task-{tid}-arbiter")
                if ok:
                    tui.set_status(f"Opened 3-way Neovim Conflict Editor for task #{tid}")
                else:
                    tui.set_status("Failed to open conflict editor (no terminal/smart-open)")
            except Exception as e:
                tui.set_status(f"Conflict editor error: {e}")
            return True

        # [a]: Accept Branch Side (ours)
        elif key in ('a',):
            try:
                from magic.worktree_hub import accept_worktree_branch
                res = accept_worktree_branch(f"task-{tid}-arbiter", side="ours")
                if res.get("success"):
                    tui.set_status(f"Accepted branch changes for task #{tid}")
                    self.invalidate_cache()
                else:
                    tui.set_status(f"Accept branch: {res.get('error', 'failed')}")
            except Exception as e:
                tui.set_status(f"Accept error: {e}")
            return True

        # [Tab]: Cycle focused worker stream
        elif key in ('\t',):
            self.tail_worker_index += 1
            tui.set_status(f"Switched PTY tail stream index {self.tail_worker_index + 1}")
            return True

        # [1-9]: Direct stream index selection
        elif key in ('1', '2', '3', '4', '5', '6', '7', '8', '9'):
            self.tail_worker_index = int(key) - 1
            tui.set_status(f"Focused worker stream [{key}]")
            return True

        # [R]: Resurrect stalled subtask worker
        elif key in ('R',):
            if t_type == "subtask":
                try:
                    from tasks.task_solve import resurrect_subtask_worker
                    sid = target.get("subtask_id") or target.get("id")
                    res = resurrect_subtask_worker(tid, sid)
                    self.invalidate_cache()
                    tui.set_status(f"Resurrected subtask worker #{sid}")
                except Exception as e:
                    tui.set_status(f"Resurrect error: {e}")
                return True

        # [s]: Skip stalled subtask worker
        elif key in ('s',):
            if t_type == "subtask":
                try:
                    from tasks.task_solve import skip_subtask_worker
                    sid = target.get("subtask_id") or target.get("id")
                    res = skip_subtask_worker(tid, sid)
                    self.invalidate_cache()
                    tui.set_status(f"Skipped subtask worker #{sid} from swarm")
                except Exception as e:
                    tui.set_status(f"Skip error: {e}")
                return True

        # [w] / [b]: Chronic daemon solve
        elif key in ('w', 'b'):
            self._dispatch_solve(target, mode="immediate", auto=True)
            tui.set_status(f"Dispatched chronic solve for task #{tid}")
            return True

        # [n] / [+]: Quick-add
        elif key in ('n', '+'):
            tui.action_open_task_modal()
            return True

        # [D]: Single-node solve dispatch (tasks solve --destination <node>)
        elif key in ('D',):
            if t_type in ("task", "subtask"):
                dest = resolve_solve_destination(target)
                try:
                    nodes = self._fleet_nodes(getattr(tui, "_get_col1_items", lambda: [])())
                except Exception:
                    nodes = []
                if dest == "local" and len(nodes) == 1 and nodes[0] != "local":
                    dest = nodes[0]
                t_dict = target.get("data") or {"id": tid, "title": target.get("title", "")}
                smod = get_solve_mod()
                if smod and hasattr(smod, "dispatch_task_solve"):
                    smod.dispatch_task_solve(
                        t_dict,
                        solve_mode="immediate",
                        hat=target.get("hat", "developer"),
                        dry_run=False,
                        destination=dest,
                    )
                    tui.set_status(f"🚀 Dispatched task #{tid} solve → {dest}")
                else:
                    argv = build_solve_dispatch_argv([tid], destination=dest)
                    tui.set_status(f"Solve dispatch ready: tasks {' '.join(argv[1:])}")
                self.invalidate_cache()
                return True

        # [B]: Multi-node bus fan-out via work-order bus
        elif key in ('B',):
            if t_type in ("task", "subtask"):
                dest = resolve_solve_destination(target)
                try:
                    nodes = self._fleet_nodes(getattr(tui, "_get_col1_items", lambda: [])())
                except Exception:
                    nodes = []
                req = build_bus_fanout_request(tid, nodes, destination=dest)
                bmod = get_bus_mod()
                if bmod and hasattr(bmod, "dispatch_fanout_work_orders"):
                    try:
                        bmod.dispatch_fanout_work_orders(
                            req["wo_id"], req["nodes"], req["cmd"])
                        tui.set_status(
                            f"📡 Fan-out {req['wo_id']} → {', '.join(req['nodes'])}")
                    except Exception as e:
                        tui.set_status(f"Fan-out ready, dispatch failed: {e}")
                else:
                    tui.set_status(
                        f"Fan-out ready: {req['wo_id']} → {', '.join(req['nodes'])}")
                self.invalidate_cache()
                return True

        # [r]: Toggle col3 run-group view
        elif key in ('r',):
            cur = getattr(self, "col3_mode", "detail")
            self.col3_mode = "detail" if cur == "runs" else "runs"
            label = ("run-group" if self.col3_mode == "runs"
                     else "detail")
            tui.set_status(f"Column 3: {label} view for task #{tid}")
            return True

        # [Enter] / [o]: Attach to worker or open task detail
        elif key in ('\r', '\n', 'o'):
            worker_sess = f"task-{tid}-worker"
            p_check = subprocess.run(["tmux", "-L", "tasks", "has-session", "-t", worker_sess], capture_output=True)
            if p_check.returncode == 0:
                tui.action_attach_target("local", "tasks", worker_sess)
            else:
                tui.action_open_task_modal()
            return True

        return False

    def _fleet_nodes(self, col1_items: Any) -> List[str]:
        """Fleet node ids from col1 items (planning/62 D4 fan-out targets)."""
        nodes: List[str] = []
        try:
            for it in (col1_items or []):
                if isinstance(it, dict) and it.get("type") == "node":
                    nid = it.get("id") or it.get("node")
                    if nid and str(nid) not in nodes:
                        nodes.append(str(nid))
        except Exception:
            pass
        return nodes or ["local"]

    def _toggle_status(self, target: Dict[str, Any]) -> None:
        db_file = self.db_path
        if not db_file.exists():
            return
        try:
            conn = sqlite3.connect(str(db_file), timeout=1.0)
            cur = conn.cursor()
            curr = target.get("status", "pending")
            new_st = "completed" if curr != "completed" else "pending"
            if target.get("type") == "subtask":
                sid = target.get("subtask_id") or target.get("id")
                cur.execute("UPDATE task_subtasks SET status = ?, updated_at = strftime('%s', 'now') WHERE id = ?", (new_st, sid))
                try:
                    cur.execute("UPDATE task_breakdowns SET status = ? WHERE id = ?", (new_st, sid))
                except Exception:
                    pass
                conn.commit()
                conn.close()
                try:
                    from tasks.task_solve import sync_subtask_to_markdown
                    sync_subtask_to_markdown(sid, new_st, db_path=db_file)
                except Exception:
                    pass
                return
            else:
                tid = target.get("task_id") or target.get("id")
                cur.execute("UPDATE tasks SET status = ?, updated_at = strftime('%s', 'now') WHERE id = ?", (new_st, tid))
            conn.commit()
            conn.close()
        except Exception:
            pass

    def _cycle_subtask_hat(self, target: Dict[str, Any]) -> None:
        db_file = self.db_path
        if not db_file.exists():
            return
        order = ["developer", "auditor", "tester", "coordinator", "operator"]
        curr = target.get("hat", "developer")
        nxt = order[(order.index(curr) + 1) % len(order)] if curr in order else "developer"
        sid = target.get("subtask_id") or target.get("id")
        try:
            conn = sqlite3.connect(str(db_file), timeout=1.0)
            cur = conn.cursor()
            cur.execute("UPDATE task_subtasks SET hat = ?, updated_at = strftime('%s', 'now') WHERE id = ?", (nxt, sid))
            conn.commit()
            conn.close()
            target["hat"] = nxt
        except Exception:
            pass

    def _cycle_priority(self, target: Dict[str, Any]) -> None:
        db_file = self.db_path
        if not db_file.exists():
            return
        order = ["low", "medium", "high", "urgent"]
        curr = target.get("priority", "medium")
        nxt = order[(order.index(curr) + 1) % len(order)] if curr in order else "medium"
        try:
            conn = sqlite3.connect(str(db_file), timeout=1.0)
            cur = conn.cursor()
            tid = target.get("task_id") or target.get("id")
            cur.execute("UPDATE tasks SET priority = ? WHERE id = ?", (nxt, tid))
            conn.commit()
            conn.close()
        except Exception:
            pass

    def _dispatch_solve(self, target: Dict[str, Any], mode: str = "immediate", auto: bool = True) -> None:
        smod = get_solve_mod()
        if smod and hasattr(smod, "dispatch_task_solve"):
            tid = target.get("task_id") or target.get("id")
            t_dict = target.get("data") or {"id": tid, "title": target.get("title", "")}
            smod.dispatch_task_solve(
                t_dict,
                solve_mode=mode,
                hat=target.get("hat", "developer"),
                dry_run=False,
            )

    def _procedural_decompose(self, target: Dict[str, Any]) -> None:
        """Decompose a parent task into structured sub-tasks using procedural gen."""
        tid = target.get("task_id") or target.get("id")
        if not tid or not self.db_path.exists():
            return
        try:
            smod = get_solve_mod()
            if smod and hasattr(smod, "procedural_generate_subtasks"):
                t_dict = target.get("data") or {"id": tid, "title": target.get("title", "")}
                smod.procedural_generate_subtasks(t_dict, offline=False, db_path=self.db_path)
            else:
                conn = sqlite3.connect(str(self.db_path), timeout=1.0)
                cur = conn.cursor()
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS task_subtasks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        status TEXT DEFAULT 'pending',
                        position INTEGER DEFAULT 0,
                        hat TEXT DEFAULT 'developer',
                        updated_at REAL DEFAULT (strftime('%s', 'now'))
                    )
                """)
                sub_templates = [
                    ("1. Requirements & Interface Design", "coordinator"),
                    ("2. Core Implementation & Unit Tests", "developer"),
                    ("3. Verification Gate & Audit Verification", "auditor"),
                ]
                for pos, (stitle, shat) in enumerate(sub_templates):
                    cur.execute(
                        "INSERT INTO task_subtasks (task_id, title, status, position, hat) VALUES (?, ?, 'pending', ?, ?)",
                        (tid, stitle, pos, shat),
                    )
                conn.commit()
                conn.close()
        except Exception:
            pass

    def get_footer(self, target: Optional[Dict[str, Any]], width: int) -> str:
        tid = f"#{target.get('id')}" if target else "Tasks"
        if target and target.get("type") == "subtask":
            footer = (
                f"\x1b[1;30;45m -- SUBTASK -- \x1b[0m [#{target.get('id')}] "
                f"\x1b[1;36m[Space]\x1b[0m Done  \x1b[1;33m[h]\x1b[0m Hat  "
                f"\x1b[1;32m[l]\x1b[0m Focus Worker  \x1b[1;35m[Esc/h]\x1b[0m Back"
            )
            return truncate_ansi(footer, width)

        is_swarm_or_conflict = (target and (target.get("type") in ("conflict_hub", "subtask") or target.get("subtasks_count", 0) > 0))
        if is_swarm_or_conflict:
            footer = (
                f"\x1b[1;30;45m -- SWARM RADAR (F2) -- \x1b[0m [{tid}] "
                f"\x1b[1;36m[Tab/1-9]\x1b[0m Tail  \x1b[1;33m[m]\x1b[0m Arbiter  "
                f"\x1b[1;32m[e]\x1b[0m Diff  \x1b[1;35m[a]\x1b[0m Accept  "
                f"\x1b[1;36m[Space]\x1b[0m Done  \x1b[1;35m[V]\x1b[0m Gate  \x1b[1;32m[f]\x1b[0m Float  \x1b[1;37m[F1] Fleet\x1b[0m"
            )
        else:
            footer = (
                f"\x1b[1;30;45m -- TASKS (F2) -- \x1b[0m [{tid}] "
                f"\x1b[1;36m[Space]\x1b[0m Done  \x1b[1;33m[p]\x1b[0m Prio  "
                f"\x1b[1;36m[l]\x1b[0m Launch  \x1b[1;35m[S]\x1b[0m Swarm  "
                f"\x1b[1;33m[g]\x1b[0m Gen  \x1b[1;33m[u]\x1b[0m Story  \x1b[1;32m[v]\x1b[0m Verify  \x1b[1;35m[V]\x1b[0m Gate  \x1b[1;32m[f]\x1b[0m Float  "
                f"\x1b[1;36m[w]\x1b[0m Daemon  \x1b[1;32m[n]\x1b[0m Add  \x1b[1;35m[r]\x1b[0m Runs  \x1b[1;36m[D]\x1b[0m Dest  \x1b[1;35m[B]\x1b[0m Fan-out  \x1b[1;37m[F1] Fleet\x1b[0m"
            )
        return truncate_ansi(footer, width)
