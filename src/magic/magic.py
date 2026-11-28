#!/usr/bin/env python3
"""
magic - Context-Aware Prompt Dispatcher & Autonomous Work-Mode Engine

Synthesizes rich, self-contained "Magic Prompts" for PiX OS agents by aggregating
context across:
  - Calendar (day, week, and month span planning, meeting focus blocks)
  - Tasks (breakdown hierarchy, subtasks, priorities, note backlinks)
  - Notes & Knowledge Bases (markdown vaults, checklists, project folders)
  - Git & Workspace (branch, uncommitted status, tests gate)
  - Account Profiles (multi-tenant isolation via ProfileManager & pix auth)

Pairs with `hat` and `pix` for headless execution in isolated tmux sessions.
"""

import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

# -------------------------------------------------- styling & colors
USE_COLOR = True
if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
    USE_COLOR = False


def _color(code):
    return code if USE_COLOR else ""


BOLD = _color("\033[1m")
GREEN = _color("\033[32m")
RED = _color("\033[31m")
CYAN = _color("\033[36m")
YELLOW = _color("\033[33m")
MAGENTA = _color("\033[35m")
BLUE = _color("\033[34m")
DIM = _color("\033[2m")
RESET = _color("\033[0m")


class MagicError(Exception):
    pass


def fail(msg):
    print(f"{RED}Error:{RESET} {msg}", file=sys.stderr)
    raise SystemExit(1)


# -------------------------------------------------- profile loading
def _load_profile_manager():
    try:
        from pixos.profile_manager import ProfileManager
        return ProfileManager()
    except Exception:
        try:
            # Fallback path search
            cli_dir = Path(__file__).resolve().parent.parent
            if str(cli_dir) not in sys.path:
                sys.path.insert(0, str(cli_dir))
            from pixos.profile_manager import ProfileManager
            return ProfileManager()
        except Exception:
            return None


def get_profile_info(account_id: Optional[str] = None) -> Dict[str, Any]:
    mgr = _load_profile_manager()
    if mgr:
        prof = mgr.get_profile(account_id) if account_id else mgr.get_active_profile()
        if prof:
            return prof.to_dict()
    return {
        "id": account_id or "default",
        "name": account_id or "default",
        "display_name": "Default Profile",
        "vault_dir": os.path.expanduser("~/notes"),
        "calendar_sources": ["local"],
        "task_category": None,
        "pix_account": None,
    }


# -------------------------------------------------- context readers
def get_default_db_path():
    return os.environ.get(
        "SYSTEM_CALENDAR_DB_PATH",
        os.path.expanduser("~/.config/system-menus/calendar.db")
    )


def read_task_context(task_id: int, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Extracts task metadata, subtask breakdown, and linked note paths from SQLite."""
    path = db_path or get_default_db_path()
    if not os.path.exists(path):
        raise MagicError(f"Tasks database not found at {path}")

    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, title, description, due_date, priority, status FROM tasks WHERE id = ?",
            (task_id,)
        )
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise MagicError(f"Task #{task_id} not found in database.")

        task_data = {
            "id": row[0],
            "title": row[1],
            "description": row[2] or "",
            "due_date": row[3] or "unspecified",
            "priority": row[4] or "normal",
            "status": row[5] or "pending",
            "subtasks": [],
            "linked_notes": [],
        }

        # Subtasks
        try:
            cursor.execute(
                "SELECT id, title, status FROM task_breakdowns WHERE task_id = ? ORDER BY id ASC",
                (task_id,)
            )
            task_data["subtasks"] = [
                {"id": r[0], "title": r[1], "status": r[2]}
                for r in cursor.fetchall()
            ]
        except Exception:
            pass

        # Linked Notes
        try:
            cursor.execute(
                "SELECT note_path FROM task_notes WHERE task_id = ?",
                (task_id,)
            )
            task_data["linked_notes"] = [r[0] for r in cursor.fetchall()]
        except Exception:
            pass

        conn.close()
        return task_data
    except sqlite3.Error as e:
        raise MagicError(f"Database error reading task #{task_id}: {e}")


def read_calendar_span_context(
    span_type: str,
    span_val: Optional[str] = None,
    db_path: Optional[str] = None
) -> Tuple[datetime, datetime, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Calculates date bounds and queries events and due tasks."""
    now = datetime.now()
    path = db_path or get_default_db_path()

    if span_type == "day":
        if not span_val or span_val in ("today", "now"):
            target_date = now.date()
        else:
            try:
                target_date = datetime.strptime(span_val, "%Y-%m-%d").date()
            except ValueError:
                target_date = now.date()
        start_dt = datetime.combine(target_date, datetime.min.time())
        end_dt = datetime.combine(target_date, datetime.max.time())

    elif span_type == "week":
        if not span_val or span_val in ("this-week", "current"):
            start_date = now.date() - timedelta(days=now.weekday())
        else:
            try:
                parts = span_val.split("-W")
                year, week = int(parts[0]), int(parts[1])
                start_date = datetime.strptime(f"{year}-W{week}-1", "%Y-W%W-%w").date()
            except Exception:
                start_date = now.date() - timedelta(days=now.weekday())
        start_dt = datetime.combine(start_date, datetime.min.time())
        end_dt = datetime.combine(start_date + timedelta(days=6), datetime.max.time())

    elif span_type == "month":
        if not span_val or span_val in ("this-month", "current"):
            year, month = now.year, now.month
        else:
            try:
                parts = span_val.split("-")
                year, month = int(parts[0]), int(parts[1])
            except Exception:
                year, month = now.year, now.month
        start_dt = datetime(year, month, 1)
        next_month = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
        end_dt = next_month - timedelta(seconds=1)

    else:
        raise MagicError(f"Unknown calendar span type: {span_type}")

    events = []
    tasks = []

    if os.path.exists(path):
        try:
            conn = sqlite3.connect(path)
            c = conn.cursor()
            start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")

            # Events
            c.execute(
                """
                SELECT id, title, start_time, end_time, location, description
                FROM events
                WHERE (start_time <= ? AND end_time >= ?)
                   OR (start_time >= ? AND start_time <= ?)
                ORDER BY start_time ASC
                """,
                (end_str, start_str, start_str, end_str)
            )
            for r in c.fetchall():
                events.append({
                    "id": r[0],
                    "title": r[1],
                    "start": r[2],
                    "end": r[3],
                    "location": r[4] or "",
                    "description": r[5] or "",
                })

            # Due tasks
            c.execute(
                """
                SELECT id, title, due_date, priority, status
                FROM tasks
                WHERE (due_date >= ? AND due_date <= ?)
                   OR (priority = 'high' AND status != 'completed')
                ORDER BY priority DESC, due_date ASC
                """,
                (start_str, end_str)
            )
            for r in c.fetchall():
                tasks.append({
                    "id": r[0],
                    "title": r[1],
                    "due_date": r[2],
                    "priority": r[3],
                    "status": r[4],
                })
            conn.close()
        except sqlite3.Error:
            pass

    return start_dt, end_dt, events, tasks


def get_git_context(cwd: Optional[str] = None) -> Dict[str, str]:
    """Captures repository branch and uncommitted modifications via git or git+ / jj."""
    ctx = {"branch": "unknown", "status": "clean", "repo_root": "", "vcs": "git"}
    try:
        from common.vcs import VCSProvider
        prov = VCSProvider.detect(Path(cwd) if cwd else Path.cwd())
        if prov:
            info = prov.get_info()
            ctx["repo_root"] = str(info.root)
            ctx["branch"] = info.rev
            ctx["status"] = "dirty" if info.is_dirty else ("conflicted" if info.is_conflicted else "clean")
            ctx["vcs"] = prov.kind
            return ctx
    except Exception:
        pass

    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, cwd=cwd, timeout=3
        ).stdout.strip()
        if root:
            ctx["repo_root"] = root
            branch = subprocess.run(
                ["git", "branch", "--show-current"],
                capture_output=True, text=True, cwd=root, timeout=3
            ).stdout.strip()
            ctx["branch"] = branch or "detached"

            status = subprocess.run(
                ["git", "status", "--short"],
                capture_output=True, text=True, cwd=root, timeout=3
            ).stdout.strip()
            if status:
                lines = status.splitlines()
                ctx["status"] = f"{len(lines)} files modified"
    except Exception:
        pass
    return ctx


def resolve_dock_context(project_or_dock: str) -> Dict[str, Any]:
    """Resolves dock or project from dock_registry.json, common dirs, or filesystem."""
    dock_info = {"dock_name": project_or_dock, "path": "", "account": None, "domain": "general", "branch": ""}
    registry = {}
    reg_path = Path.home() / ".config" / "project-mgmt" / "dock_registry.json"
    if reg_path.exists():
        try:
            registry = json.loads(reg_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    entry = registry.get(project_or_dock)
    if entry:
        dock_info["path"] = entry.get("dock_path") or entry.get("path") or entry.get("source") or ""
        dock_info["account"] = entry.get("account_profile")
        dock_info["branch"] = entry.get("branch") or ""
    elif Path(project_or_dock).is_dir():
        dock_info["path"] = str(Path(project_or_dock).resolve())
    else:
        cand = Path.home() / "Projects" / project_or_dock
        if cand.is_dir():
            dock_info["path"] = str(cand.resolve())

    if dock_info["path"]:
        p = Path(dock_info["path"])
        toml_path = p / "pixos.toml"
        if not toml_path.exists() and (p / ".." / "pixos.toml").resolve().exists():
            toml_path = (p / ".." / "pixos.toml").resolve()
        if toml_path.exists():
            try:
                for line in toml_path.read_text().splitlines():
                    if "domain" in line and "=" in line:
                        dock_info["domain"] = line.split("=", 1)[1].strip().strip('"').strip("'")
            except Exception:
                pass

    return dock_info


def get_workspace_test_cmd(cwd: Optional[str] = None) -> str:
    """Reads test_cmd from pixos.toml or default test binary."""
    root = Path(cwd) if cwd else Path.home() / "pixos"
    toml_path = root / "pixos.toml"
    if not toml_path.exists() and (root / ".." / "pixos.toml").resolve().exists():
        toml_path = (root / ".." / "pixos.toml").resolve()
    if toml_path.exists():
        try:
            for line in toml_path.read_text().splitlines():
                if "test_cmd" in line and "=" in line:
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return "./bin/pixos test"


# -------------------------------------------------- prompt synthesizers
def _is_remote_node(node):
    """True for fleet compute targets (anything but local spellings)."""
    return bool(node and str(node).lower()
                not in ("local", "localhost", "127.0.0.1", ""))


VAULT_DIGEST_MAX_FILES = 200
VAULT_DIGEST_BODY_BUDGET = 24576
VAULT_DIGEST_MAX_READ = 204800


def render_vault_digest(vault):
    """Inbox digest for remote runs: note listing with open-item counts,
    unchecked items per note, and full bodies up to a byte budget."""
    try:
        vault_root = os.path.abspath(os.path.expanduser(vault))
    except Exception:
        raise MagicError(f"cannot resolve vault '{vault}'")
    if not os.path.isdir(vault_root):
        raise MagicError(f"vault not found: '{vault}'")
    md_files = []
    for dirpath, _dirnames, filenames in os.walk(vault_root):
        for name in filenames:
            if name.lower().endswith(".md"):
                md_files.append(os.path.join(dirpath, name))
        if len(md_files) >= VAULT_DIGEST_MAX_FILES:
            break
    md_files = sorted(md_files)[:VAULT_DIGEST_MAX_FILES]
    if not md_files:
        return f"Vault inbox: {vault_root}\n(no markdown notes found)"
    entries = []
    bodies = []
    budget = VAULT_DIGEST_BODY_BUDGET
    for path in md_files:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read(VAULT_DIGEST_MAX_READ + 1)
        except OSError:
            continue
        content = content[:VAULT_DIGEST_MAX_READ]
        open_items = [ln.strip() for ln in content.splitlines()
                      if re.match(r"\s*-\s*\[\s\]", ln)][:20]
        rel = os.path.relpath(path, vault_root)
        entries.append((path, rel, len(open_items), open_items))
        if open_items and budget > 0:
            chunk = content[:budget]
            bodies.append((path, chunk, len(content) > len(chunk)))
            budget -= len(chunk)
    lines = [f"Vault inbox: {vault_root} ({len(entries)} notes)"]
    for _path, rel, _count, items in entries:
        lines.append(f"- `{rel}` ({len(items)} open)")
    lines.append("")
    lines.append("## Open Items")
    any_open = False
    for path, _rel, _count, items in entries:
        if not items:
            continue
        any_open = True
        lines.append(f"### `{path}`")
        lines.extend(items)
    if not any_open:
        lines.append("(no unchecked items)")
    lines.append("")
    lines.append("## Note Bodies (capped)")
    if bodies:
        for path, chunk, cut in bodies:
            lines.append(f"### `{path}`")
            lines.append(chunk)
            if cut:
                lines.append("[... body truncated to budget ...]")
    else:
        lines.append("(no bodies inlined)")
    return "\n".join(lines)


INBOX_HANDOFF_HINT = (
    '{"type": "done", "session": "<your agent id>", '
    '"status": "completed", "summary": "<outcome>", '
    '"notes_updated": [{"note": "<vault path>", '
    '"note_body": "<full markdown>"}]}')


CODE_REPORT_HINT = (
    '"code": {"branch": "<topic branch, e.g. wt/task-7-xyz>", '
    '"base": "<base branch, e.g. main>", '
    '"commit": "<tip sha you pushed>", '
    '"tests": "<test command you ran>", '
    '"tests_passed": true, '
    '"files": ["<paths you changed>"]}')


def remote_handoff_block(packet_hint, code_report=False):
    """Result-handoff instructions for compute-node runs.

    code_report=True appends the code-report contract: the agent must
    push its topic branch and report branch/base/commit/tests so the
    dispatcher can station the branch, show the diff, and gate the
    merge — no code write-back happens from packet text alone.
    """
    lines = [
        "## Remote Result Handoff (compute node run)",
        "You run on a remote fleet compute node: the vault, task DB,",
        "calendar, pocket drawer, and notifications on THIS machine are",
        "compute-node copies, invisible to the dispatcher. Do NOT run",
        "`tasks` / `calendar` / `pocket` / `notify` write-back commands",
        "and do NOT edit vault files in place.",
        "Instead, when finished, write ONE result packet to",
        "`outbox/done.json` inside your scratch workspace:",
        packet_hint,
        "The dispatcher collects this packet and applies every",
        "write-back (task status, note solve log, plan note, events)",
        "on the local node.",
    ]
    if code_report:
        lines.extend([
            "",
            "## Code Report (required when you changed code)",
            "Push your topic branch to the shared remote, then include a",
            "`code` object in the packet:",
            CODE_REPORT_HINT,
            "Rules: `branch` must be pushed (the dispatcher fetches it);",
            "`commit` is the tip you tested; `tests` is the exact command;",
            "`tests_passed` is honest. The dispatcher stations your branch",
            "into a local worktree, shows the diff, and merges only after",
            "approval — never paste code into the packet.",
        ])
    return "\n".join(lines)


def _grill_task(note_path, title, content, node=None):
    base = (f"/grill-me Note: {note_path}\n\nTitle: {title}\n\n"
            f"Note content:\n{content}\n\n"
            "Instructions: Conduct interactive design interview asking the user questions to resolve "
            "architecture and design decisions before implementation. Record specifications into "
            "docs/SPEC.md and decisions into scratch memory.")
    if _is_remote_node(node):
        base += "\n\n" + remote_handoff_block(
            '{"type": "done", "session": "<your agent id>", '
            '"status": "completed", "summary": "<outcome>", '
            f'"note": "{note_path}"}}')
    return base


def _plan_task(note_path, title, content, node=None):
    base = (f"/plan Note: {note_path}\n\nTitle: {title}\n\n"
            f"Note content:\n{content}\n\n"
            "Instructions: Structure architecture and execution phases into docs/PLAN.md.")
    if _is_remote_node(node):
        base += "\n\n" + remote_handoff_block(
            '{"type": "done", "session": "<your agent id>", '
            '"status": "completed", "summary": "<outcome>", '
            f'"note": "{note_path}"}}')
    return base


def _goal_task(note_path, title, content, node=None):
    base = (f"/goal Note: {note_path}\n\nTitle: {title}\n\n"
            f"Note content:\n{content}\n\n"
            "Instructions: Work autonomously until the goal is fully achieved and verified.")
    if _is_remote_node(node):
        base += "\n\n" + remote_handoff_block(
            '{"type": "done", "session": "<your agent id>", '
            '"status": "completed", "summary": "<outcome>", '
            f'"note": "{note_path}"}}')
    return base


def _solve_task(note_path, title, content, node=None):
    base = (f"/solve Solve this note: {note_path}\n\nTitle: {title}\n\n"
            f"Note content:\n{content}\n\n"
            "Instructions: work through every unchecked `- [ ]` item, editing "
            "the note file in place (tick items `- [x]` as you finish them). "
            "Stay inside the notes vault.")
    if _is_remote_node(node):
        base += "\n\n" + remote_handoff_block(
            '{"type": "done", "session": "<your agent id>", '
            '"status": "completed", "summary": "<outcome>", '
            f'"note": "{note_path}"}}')
    return base


def _triage_task(note_path, title, content, node=None):
    base = (f"/triage Triage this note: {note_path}\n\nTitle: {title}\n\n"
            f"Note content:\n{content}\n\n"
            "Instructions: organize this note; extract actionable items into "
            "task files under ~/notes/tasks/ (create the directory if needed); "
            "leave the note tidy with links to extracted tasks.")
    if _is_remote_node(node):
        base += "\n\n" + remote_handoff_block(
            '{"type": "done", "session": "<your agent id>", '
            '"status": "completed", "summary": "<outcome>", '
            f'"note": "{note_path}"}}')
    return base


def _default_registry_loader():
    """Loads the workflow registry despite script-vs-package shadowing.

    When magic.py runs as __main__, sys.path[0] is the magic/ dir, so
    `import magic` resolves to this file instead of the package. Mirror
    the do_workflow_cmd fallback chain.
    """
    try:
        from magic.workflow_registry import get_default_registry
        return get_default_registry()
    except ImportError:
        pass
    try:
        from workflow_registry import get_default_registry
        return get_default_registry()
    except ImportError:
        pass
    cli_dir = str(Path(__file__).resolve().parent.parent)
    if cli_dir not in sys.path:
        sys.path.insert(0, cli_dir)
    # Drop the shadowing entry (this file's dir) so `magic` resolves
    # to the package, then restore it.
    here = str(Path(__file__).resolve().parent)
    dropped = False
    if here in sys.path:
        sys.path.remove(here)
        dropped = True
    try:
        from magic.workflow_registry import get_default_registry
        return get_default_registry()
    finally:
        if dropped:
            sys.path.insert(0, here)


def _init_modes(_registry_loader=None):
    modes = {
        "grill": {"directive": "/grill-me", "hat": "coordinator",
                  "title": "Grill-Me Interview", "build": _grill_task},
        "plan": {"directive": "/plan", "hat": "operator",
                 "title": "Plan Architecture", "build": _plan_task},
        "goal": {"directive": "/goal", "hat": "developer",
                 "title": "Goal-Driven Solve", "build": _goal_task},
        "solve": {"directive": "/solve", "hat": "developer",
                  "title": "Auto-Deploy & Solve", "build": _solve_task},
        "triage": {"directive": "/triage", "hat": "operator",
                   "title": "Vault Triage", "build": _triage_task},
    }
    try:
        loader = _registry_loader or _default_registry_loader
        reg = loader()
        for wf in reg.list_workflows():
            w_id = wf["id"]
            if w_id not in modes:
                modes[w_id] = {
                    "directive": wf.get("directive", f"/{w_id}"),
                    "hat": wf.get("hat", "developer"),
                    "title": wf.get("title", w_id.capitalize()),
                    "target_types": wf.get("target_types", ["task", "calendar", "note"]),
                    "icon": wf.get("icon", "󰚩"),
                    "build": None,
                    "workflow": wf,
                }
            else:
                modes[w_id]["icon"] = wf.get("icon", modes[w_id].get("icon", "󰚩"))
                modes[w_id]["target_types"] = wf.get("target_types", ["task", "calendar", "note"])
                modes[w_id]["workflow"] = wf
    except Exception:
        pass
    return modes

MODES = _init_modes()


def build_task_entity_prompt(
    mode: str,
    task_data: Dict[str, Any],
    profile: Dict[str, Any],
    git_info: Dict[str, Any],
    test_cmd: str,
    node: Optional[str] = None,
) -> str:
    """Builds an enriched Magic Prompt targeting a calendar.db task."""
    meta = MODES.get(mode, MODES["solve"])
    directive = meta["directive"]

    prompt_lines = [
        f"{directive} Solve task #{task_data['id']}: {task_data['title']}",
        "",
        "## Task Specification",
        f"- **ID**: #{task_data['id']}",
        f"- **Title**: {task_data['title']}",
        f"- **Priority**: {task_data['priority'].upper()}",
        f"- **Due Date**: {task_data['due_date']}",
        f"- **Account Profile**: {profile.get('display_name', 'Default')} ({profile.get('id', 'default')})",
    ]
    if node and node.lower() not in ("local", "localhost", "127.0.0.1", ""):
        prompt_lines.append(f"- **Compute Node Target**: `{node}` (remote fleet compute node)")

    if task_data["description"]:
        prompt_lines.extend(["", "### Description", task_data["description"]])

    if task_data["subtasks"]:
        prompt_lines.extend(["", "### Subtasks Checklist"])
        for st in task_data["subtasks"]:
            box = "[x]" if st["status"] == "completed" else "[ ]"
            prompt_lines.append(f"- {box} {st['title']} (Subtask #{st['id']})")

    # Read linked notes
    notes_content = []
    for note_path in task_data["linked_notes"]:
        exp_path = os.path.expanduser(note_path)
        if os.path.exists(exp_path):
            try:
                with open(exp_path, "r", encoding="utf-8", errors="ignore") as f:
                    notes_content.append((note_path, f.read()))
            except Exception:
                pass

    if notes_content:
        prompt_lines.extend(["", "## Linked Vault Notes Context"])
        for n_path, n_body in notes_content:
            prompt_lines.extend([f"### Note: `{n_path}`", n_body, ""])

    if git_info.get("repo_root"):
        prompt_lines.extend([
            "",
            "## Repository & Workspace Sensor",
            f"- **Repository**: `{git_info['repo_root']}`",
            f"- **Branch**: `{git_info['branch']}`",
            f"- **Status**: `{git_info['status']}`",
            f"- **Verification Gate**: `{test_cmd}`",
        ])

    prompt_lines.extend([
        "",
        "## Execution & Completion Instructions",
        "1. Work through each subtask item systematically, verifying changes with tests.",
        f"2. Run verification suite: `{test_cmd}` ensuring 100% pass rate.",
    ])
    if _is_remote_node(node):
        first_note = (task_data["linked_notes"][0]
                      if task_data["linked_notes"] else None)
        prompt_lines.extend([
            "",
            remote_handoff_block(
                '{"type": "done", "session": "<your agent id>", '
                '"status": "completed", "summary": "<outcome>", '
                f'"task_id": {task_data["id"]}, '
                f'"note": {json.dumps(first_note)}, '
                + CODE_REPORT_HINT + '}',
                code_report=True),
        ])
    else:
        prompt_lines.extend([
            "3. **Promote Worktree to Live Checkout (Anti-Quantum Rule)**: If working inside an isolated worktree (`wt/<slug>` or `.muse/worktrees/*`), promote your verified changes into the live checkout via `agent work done .` and confirm the commit is present BEFORE marking the task completed or notifying the user.",
            f"4. Mark subtask progress and update task status via: `tasks update-task --id {task_data['id']} --status completed`.",
            "5. If linked notes exist, tick checklist items `- [x]` and append a `## Solve Log` section.",
            f"6. Push completion status card to the desktop pocket drawer via: `pocket push 'Task #{task_data['id']} Solved' --kind metric --status completed`.",
            f"7. Emit desktop notification: `notify send -a 'PiX OS Magic' 'Task #{task_data['id']} Solved' '{task_data['title']}'`.",
        ])

    return "\n".join(prompt_lines)


def build_calendar_span_prompt(
    span_type: str,
    span_val: str,
    start_dt: datetime,
    end_dt: datetime,
    events: List[Dict[str, Any]],
    tasks: List[Dict[str, Any]],
    profile: Dict[str, Any],
    node: Optional[str] = None,
) -> str:
    """Builds a Calendar Planning Magic Prompt (Day, Week, Month)."""
    span_title = f"{span_type.upper()} PLANNING ({start_dt.strftime('%Y-%m-%d')} to {end_dt.strftime('%Y-%m-%d')})"
    vault_dir = profile.get("vault_dir", os.path.expanduser("~/notes"))

    if span_type == "day":
        note_target = os.path.join(vault_dir, f"Daily_{start_dt.strftime('%Y-%m-%d')}.md")
    elif span_type == "week":
        note_target = os.path.join(vault_dir, f"Sprint_Week_{start_dt.strftime('%Y_W%W')}.md")
    else:
        note_target = os.path.join(vault_dir, f"Roadmap_Month_{start_dt.strftime('%Y_%m')}.md")

    prompt_lines = [
        f"/plan Reconcile & Schedule Calendar: {span_title}",
        "",
        f"## Account Profile: {profile.get('display_name', 'Default')} (`{profile.get('id', 'default')}`)",
        f"- **Vault Planning Directory**: `{vault_dir}`",
        f"- **Target Planning Note**: `{note_target}`",
        f"- **Date Span**: {start_dt.strftime('%Y-%m-%d %H:%M')} -> {end_dt.strftime('%Y-%m-%d %H:%M')}",
    ]
    if node and node.lower() not in ("local", "localhost", "127.0.0.1", ""):
        prompt_lines.append(f"- **Compute Node Target**: `{node}` (remote fleet compute node)")
    prompt_lines.extend([
        "",
        "## Fixed Calendar Events & Commitments",
    ])

    if events:
        for ev in events:
            loc = f" @ {ev['location']}" if ev.get("location") else ""
            prompt_lines.append(f"- **[{ev['start']} - {ev['end']}]** {ev['title']}{loc}")
    else:
        prompt_lines.append("  (No fixed events scheduled in this window)")

    prompt_lines.extend(["", "## Pending Deadlines & Priority Tasks"])
    if tasks:
        for t in tasks:
            due = f" (Due: {t['due_date']})" if t.get("due_date") else ""
            prompt_lines.append(f"- [ ] **[#{t['id']}]** [{t['priority'].upper()}] {t['title']}{due}")
    else:
        prompt_lines.append("  (No pending high-priority tasks in this window)")

    prompt_lines.extend([
        "",
        "## Planning Directives & Actions",
        "1. **Schedule Optimization**: Reconcile commitments and schedule dedicated focus time blocks around fixed meetings.",
        "2. **Task Prioritization**: Allocate uninterrupted focus blocks to high-priority items.",
    ])
    if _is_remote_node(node):
        prompt_lines.extend([
            "",
            remote_handoff_block(
                '{"type": "done", "session": "<your agent id>", '
                '"status": "completed", "summary": "<outcome>", '
                f'"note": {json.dumps(note_target)}, '
                '"note_body": "<full plan markdown>", '
                '"events": [{"title": ..., '
                '"start": "YYYY-MM-DD HH:MM", "end": ...}]}'),
        ])
    else:
        prompt_lines.extend([
            f"3. **Vault Markdown Output**: Generate or update `{note_target}` with a structured schedule table, milestone targets, and reflection notes.",
            "4. **Calendar Injection**: Insert agreed focus blocks into calendar.db using `calendar add --title <title> --start <YYYY-MM-DD HH:MM> --end <YYYY-MM-DD HH:MM>`.",
            f"5. **Desktop Feedback**: Push a summary card via `pocket push '{span_type.capitalize()} Plan Reconciled' --kind metric --status ready`.",
        ])

    return "\n".join(prompt_lines)


def build_task(
    mode: str,
    note: Optional[str] = None,
    vault: Optional[str] = None,
    task: Optional[Any] = None,
    day: Optional[str] = None,
    week: Optional[str] = None,
    month: Optional[str] = None,
    account: Optional[str] = None,
    directive: Optional[str] = None,
    db_path: Optional[str] = None,
    cwd: Optional[str] = None,
    node: Optional[str] = None,
    project: Optional[str] = None,
) -> str:
    """Render the agent task prompt for a mode.

    Supports:
      - Calendar spans (day, week, month)
      - Tasks (--task <id>)
      - Notes (--note <path>)
      - Project docks (--project <dock>)
      - Vault inboxes (--vault <dir>)
      - Raw directives (--directive <dir>)
    """
    # 1. Calendar Span Planning
    if day is not None:
        profile = get_profile_info(account)
        start_dt, end_dt, events, tasks = read_calendar_span_context("day", day, db_path)
        return build_calendar_span_prompt("day", day, start_dt, end_dt, events, tasks, profile, node=node)
    if week is not None:
        profile = get_profile_info(account)
        start_dt, end_dt, events, tasks = read_calendar_span_context("week", week, db_path)
        return build_calendar_span_prompt("week", week, start_dt, end_dt, events, tasks, profile, node=node)
    if month is not None:
        profile = get_profile_info(account)
        start_dt, end_dt, events, tasks = read_calendar_span_context("month", month, db_path)
        return build_calendar_span_prompt("month", month, start_dt, end_dt, events, tasks, profile, node=node)

    # 2. Task Solving
    if task is not None:
        try:
            task_id = int(task)
        except ValueError:
            raise MagicError(f"Invalid task ID: '{task}'")
        profile = get_profile_info(account)
        git_info = get_git_context(cwd)
        test_cmd = get_workspace_test_cmd(cwd)
        task_data = read_task_context(task_id, db_path)
        return build_task_entity_prompt(mode, task_data, profile, git_info, test_cmd, node=node)

    # 3. Project / Dock Context
    if project is not None:
        dock_info = resolve_dock_context(project)
        dock_path = dock_info["path"] or cwd or str(Path.cwd())
        git_info = get_git_context(dock_path)
        profile = get_profile_info(account or dock_info.get("account"))
        test_cmd = get_workspace_test_cmd(dock_path)
        directive_cmd = directive or (MODES.get(mode, {}).get("directive", "/solve") if mode != "raw" else "/solve")

        prompt_lines = [
            f"{directive_cmd} Working on Project Dock '{project}'",
            f"Directory: {dock_path}",
            f"VCS: {git_info.get('vcs', 'git')} (branch: {git_info.get('branch', 'unknown')}, status: {git_info.get('status', 'clean')})",
            f"Profile: {profile.get('name', 'default')} (VCS user: {profile.get('git_user_name', 'default')})",
            f"Verification: {test_cmd}",
        ]
        if note:
            prompt_lines.append(f"\nTarget Note / Specs:\n{_read_note(note)}")
        return "\n".join(prompt_lines)

    # Auto-resolve vault from profile if account is explicitly provided
    if account is not None and vault is None and note is None:
        prof = get_profile_info(account)
        if prof and prof.get("vault_dir"):
            vault = prof["vault_dir"]

    # 4. Raw Mode
    if mode == "raw":
        if not directive:
            raise MagicError("raw mode needs --directive")
        if note is None:
            if not vault:
                raise MagicError("raw mode needs --note, --vault, or --project")
            if _is_remote_node(node):
                digest = render_vault_digest(vault)
                return (f"{directive} Vault inbox digest: {vault}\n\n"
                        f"{digest}\n\n"
                        + remote_handoff_block(INBOX_HANDOFF_HINT))
            return f"{directive} Vault inbox: {vault}"
        content = _read_note(note)
        return f"{directive} {content}"

    # 5. Standard Note Modes
    meta = MODES.get(mode)
    if meta is None:
        raise MagicError(f"unknown mode '{mode}' (see: magic modes)")

    if note is None:
        if not vault:
            raise MagicError(f"{mode} mode needs --note, --vault, --task, --project, or span (--day/--week/--month)")
        if _is_remote_node(node):
            digest = render_vault_digest(vault)
            return (f"{meta['directive']} Vault inbox digest: {vault}\n\n"
                    f"{digest}\n\n"
                    + remote_handoff_block(INBOX_HANDOFF_HINT))
        return f"{meta['directive']} Vault inbox: {vault}"

    content = _read_note(note)
    build = meta.get("build")
    if build is None:
        # Imported workflow without a dedicated builder: generic prompt.
        return (f"{meta.get('directive', '/' + mode)} "
                f"{meta.get('title', mode.capitalize())}: "
                f"{os.path.basename(str(note))}\n\n"
                f"Note content:\n{content}")
    return build(str(note), os.path.basename(str(note)), content, node=node)


def _read_note(note):
    try:
        with open(note, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError as e:
        raise MagicError(f"cannot read note '{note}': {e}")


# -------------------------------------------------- spawning
def _managed_default_harness():
    """The trix [H] managed default harness. Never raises."""
    try:
        cli_dir = Path(__file__).resolve().parent.parent
        if str(cli_dir) not in sys.path:
            sys.path.insert(0, str(cli_dir))
        from common.defaults import managed_default_harness as _resolve
        return _resolve()
    except Exception:
        return "agy"


def _load_hat_meta(hat_name):
    """Hat frontmatter meta for harness-pin lookup. {} when unavailable."""
    if not hat_name:
        return {}
    try:
        import importlib.util
        hat_path = (Path(__file__).resolve().parent.parent
                    / "hat" / "hat.py")
        if not hat_path.is_file():
            return {}
        spec = importlib.util.spec_from_file_location(
            "pix_hat_cli", str(hat_path))
        hat_cli = importlib.util.module_from_spec(spec)
        sys.modules["pix_hat_cli"] = hat_cli
        spec.loader.exec_module(hat_cli)
        aho = hat_cli._agent_orchestrator()
        if aho is None:
            return {}
        return aho.load_hat(hat_name) or {}
    except Exception:
        return {}


def resolve_workflow_harness(explicit, workflow, hat_name):
    """Four-layer harness order: explicit > hat pin > workflow > managed.

    Returns the harness bin to forward as --harness, or None when no
    layer above the managed default speaks: callers then omit --harness
    and hat resolves the quick default itself, keeping the quick path
    argv byte-identical.
    """
    if explicit:
        return explicit
    meta = _load_hat_meta(hat_name)
    pin = (meta.get("harness", {}) or {}).get("bin") if meta else None
    if pin:
        return pin
    wf_pin = (workflow or {}).get("harness")
    if isinstance(wf_pin, str) and wf_pin.strip():
        return wf_pin.strip().lower()
    return None


def resolve_hat_bin():
    """hat CLI for spawns; mirrors the GTK fallback chain."""
    return (shutil.which("hat")
            or str(Path.home() / "pixos" / "cli" / "bin" / "hat")
            or str(Path.home() / ".local" / "bin" / "hat")
            or str(Path.home() / "hat" / "hat.py"))


def default_session(mode, task_id=None, span=None):
    ts = time.strftime('%Y%m%d-%H%M%S')
    if task_id:
        return f"task-{task_id}-{mode}-{ts}"
    if span:
        return f"plan-{span}-{ts}"
    return f"notes-{mode}-{ts}"


_AUTH_ACCOUNT_CHARS = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.@_-")


def check_auth_account(value):
    """pix auth account rule (mirrors pix). Returns error|None."""
    if not value or any(ch not in _AUTH_ACCOUNT_CHARS for ch in value):
        return ("bad auth account %r (use letters, digits, dot, dash, "
                "underscore, @)") % (value,)
    return None


def spawn_argv(hat_bin, hat, task, session, mode, harness=None,
               boost=False, learn=False, account=None, worktree=None, repo=None,
               force=False):
    """hat spawn argv for a magic run."""
    cmd = [hat_bin, "spawn", hat]
    if account:
        cmd.append(account)
    cmd += ["--task", task, "--name-ref", session, "--auto"]
    if force:
        cmd.append("--force")
    if mode == "grill":
        cmd.append("--grill")
    elif mode == "plan":
        cmd.append("--plan")
    elif mode in ("goal", "solve"):
        cmd.append("--goal")
    if mode == "solve":
        cmd.append("--solve")
    if boost:
        cmd.append("--boost")
    if learn:
        cmd.append("--learn")
    if harness:
        cmd.extend(["--harness", harness])
    if repo:
        cmd.extend(["--repo", repo])
    if worktree is False:
        cmd.append("--no-worktree")
    elif worktree is True or mode in ("solve", "goal", "plan") or hat in ("developer", "builder", "tester"):
        cmd.append("--worktree")
    return cmd


def run_spawn(cmd, cwd=None, env=None, timeout=180):
    """Exec a spawn argv; returns (True, '') or (False, err)."""
    spawn_env = os.environ.copy()
    if env:
        spawn_env.update(env)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=timeout, cwd=cwd, env=spawn_env,
            stdin=subprocess.DEVNULL
        )
    except Exception as e:
        return False, str(e)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return False, (err[:200] if err else "spawn failed")
    return True, ""


def sync_remote_auth(host: str, account: Optional[str] = None) -> Tuple[bool, str]:
    """Synchronize pix auth token / credentials to remote node over SSH."""
    pix_bin = shutil.which("pix") or str(Path.home() / "pixos" / "cli" / "bin" / "pix")
    if not os.path.exists(pix_bin) and not shutil.which("pix"):
        return False, "pix CLI not found for auth synchronization"
    cmd = [pix_bin, "auth-remote", host]
    if account:
        cmd.extend(["--account", account])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            return False, proc.stderr.strip() or "auth-remote failed"
        return True, proc.stdout.strip()
    except Exception as e:
        return False, str(e)


def remote_tool_available() -> bool:
    """True when remote dispatch can run (local hat + ssh transport)."""
    hat_ok = bool(shutil.which("hat") or os.path.exists(resolve_hat_bin()))
    ssh_ok = bool(shutil.which("ssh"))
    return hat_ok and ssh_ok


def run_remote_spawn(host: str, session: str, hat: str, task: str, mode: str,
                     account: Optional[str] = None, harness: Optional[str] = None,
                     boost: bool = False, learn: bool = False,
                     worktree: Optional[bool] = None,
                     repo: Optional[str] = None, force: bool = False,
                     env: Optional[dict] = None) -> Tuple[bool, str]:
    """Dispatch a magic agent spawn to a remote fleet node.

    Runs `hat spawn ... --remote <host>` locally: hat materializes
    context here and pix injects a leased credential into a detached
    tmux session on the target. Needs no remote-side hat install or
    pre-synced auth (unlike sshing the spawn over).
    """
    hat_bin = resolve_hat_bin()
    if not shutil.which("hat") and not os.path.exists(hat_bin):
        return False, "hat CLI not found in PATH"
    cmd = spawn_argv(hat_bin, hat, task, session, mode,
                     harness=harness, boost=boost, learn=learn,
                     account=account, worktree=worktree, repo=repo,
                     force=force)
    cmd.extend(["--remote", host])
    return run_spawn(cmd, env=env)


def _notify_dispatch(session: str, mode: str, hat: str, node: str, target_desc: str, task_id: Optional[str] = None):
    """Emit persistent notification via notify router, logging to SQLite, and play sound alert."""
    try:
        from notify.router import NotificationRouter
        from notify.models import Notification, Urgency
        router = NotificationRouter()
        summary = f"🚀 Agent Dispatched ({node})"
        body = f"Mode: {mode.upper()} | Hat: {hat.upper()} | Session: {session}\nTarget: {target_desc}"
        actions = [
            {"id": f"attach_{node}_{session}", "label": "Attach Terminal"},
            {"id": f"stop_{node}_{session}", "label": "Stop Run"}
        ]
        hints = {"host": node, "session": session}
        if node != "local":
            hints["web_tty_url"] = f"http://{node}:8090/tty?session={session}"
        notif = Notification(
            summary=summary,
            body=body,
            app_name="pix-magic",
            urgency=Urgency.NORMAL.value,
            category="agent",
            tags=["agent", node, mode, session],
            actions=actions,
            hints=hints
        )
        router.dispatch(notif)
    except Exception:
        try:
            subprocess.run([
                "notify-send",
                "-a", "pix-magic",
                "-i", "system-run",
                f"🚀 Agent Dispatched ({node})",
                f"Session: {session} ({mode}/{hat})\nTarget: {target_desc}"
            ], capture_output=True, timeout=2)
        except Exception:
            pass

    # Audio chime via notif-sound or PipeWire / aplay
    try:
        subprocess.Popen(["notif-sound", "test", "message"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def do_classify(args):
    """Run fast TypeSafe System One structured classification query."""
    try:
        from .system_one import query_system_one, validate_request_paths
    except ImportError:
        from system_one import query_system_one, validate_request_paths

    state_raw = args.state
    if os.path.exists(state_raw):
        with open(state_raw, "r", encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = json.loads(state_raw)

    questions_raw = args.questions
    if os.path.exists(questions_raw):
        with open(questions_raw, "r", encoding="utf-8") as f:
            questions = json.load(f)
    else:
        questions = json.loads(questions_raw)

    errors = validate_request_paths(state, questions)
    if errors:
        fail("Path validation errors:\n  " + "\n  ".join(errors))

    model = getattr(args, "model", None)
    result = query_system_one(state, questions, model=model)
    print(json.dumps(result, indent=2))


def do_prompt(args):
    """Execute Pattern A: Speculative Fan-Out + Prompt Synthesis."""
    try:
        from .system_one import generate_grounded_response
    except ImportError:
        from system_one import generate_grounded_response

    user_msg = args.message or getattr(args, "input_msg", None)

    # Load state
    state = None
    if getattr(args, "state", None):
        state_raw = args.state
        if os.path.exists(state_raw):
            with open(state_raw, "r", encoding="utf-8") as f:
                state = json.load(f)
        else:
            state = json.loads(state_raw)

    # Load questions
    questions = None
    if getattr(args, "questions", None):
        q_raw = args.questions
        if os.path.exists(q_raw):
            with open(q_raw, "r", encoding="utf-8") as f:
                questions = json.load(f)
        else:
            questions = json.loads(q_raw)

    classifier_model = getattr(args, "classifier", None)
    llm_model = getattr(args, "model", None)
    speculative = getattr(args, "speculative", False)
    dry_run = getattr(args, "dry_run", False)
    risk_threshold = getattr(args, "risk_threshold", 0.70)
    confidence_threshold = getattr(args, "confidence_threshold", 0.75)

    result = generate_grounded_response(
        state=state,
        user_message=user_msg,
        questions=questions,
        classifier_model=classifier_model,
        llm_model=llm_model,
        speculative=speculative,
        risk_threshold=risk_threshold,
        confidence_threshold=confidence_threshold,
        dry_run=dry_run
    )

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
        return

    status = result["status"]
    topic = result.get("topic") or "unknown"
    diag = result.get("diagnostics", {})
    answers = diag.get("answers", {})

    status_badges = {
        "responded": f"{GREEN}[STATUS: RESPONDED]{RESET}",
        "quarantined": f"{RED}[STATUS: QUARANTINED]{RESET}",
        "escalated_to_human": f"{YELLOW}[STATUS: ESCALATED TO HUMAN]{RESET}"
    }
    badge = status_badges.get(status, f"[STATUS: {status.upper()}]")

    print(f"\n{BOLD}{badge} Topic: {CYAN}{topic}{RESET}")

    if getattr(args, "explain", False) or status != "responded":
        print("\n--- Classifier Gating Evaluation (System One) ---")
        for q_id, q_ans in answers.items():
            if "noul" in q_ans:
                prob = q_ans["noul"]
                conf = q_ans.get("confidence", 1.0)
                print(f"  • {q_id} (noul): {prob:.2f} (confidence: {conf:.2f})")
            elif "choice" in q_ans:
                choice = q_ans["choice"]
                conf = q_ans.get("confidence", 1.0)
                print(f"  • {q_id} (choice): '{choice}' (confidence: {conf:.2f})")
            elif "score" in q_ans:
                score = q_ans["score"]
                print(f"  • {q_id} (score): {score}")

        if status == "quarantined":
            reason = diag.get("quarantine_reason", "Policy or credential disclosure detected")
            print(f"\n{RED}⛔ Quarantined: {reason}{RESET}")
            return
        elif status == "escalated_to_human":
            reason = diag.get("escalation_reason", "Low routing confidence")
            print(f"\n{YELLOW}⚠ Escalated: {reason}{RESET}")
            return

    if result.get("verified_facts"):
        print("\n--- Grounded Facts (System One) ---")
        for fact in result["verified_facts"]:
            print(f"  {GREEN}✓{RESET} {fact}")

    if dry_run:
        print("\n--- Synthesized System Prompt (Dry-Run) ---")
        print(result.get("system_prompt", ""))
    else:
        print("\n--- Grounded LLM Response ---")
        print(result.get("llm_response", ""))

    latency = diag.get("latency_ms", 0)
    model_info = f"Classifier: {diag.get('classifier_model', 'jev')} | LLM: {diag.get('llm_model', 'omni')}"
    spec_info = " [Speculative Fan-out]" if diag.get("speculative") else ""
    print(f"\n[{model_info}{spec_info} | {latency:.0f}ms]")


def do_cascade(args):
    """Execute Pattern D: Hybrid Cascade (Deterministic Classifier -> Adaptive Prompt Synthesizer)."""
    try:
        from .system_one import route_hybrid_cascade
    except ImportError:
        from system_one import route_hybrid_cascade

    request = args.request or getattr(args, "message", None) or ""
    harness = getattr(args, "harness", "auto") or "auto"
    dry_run = getattr(args, "dry_run", False)
    workspace = getattr(args, "workspace", None)
    classifier_model = getattr(args, "classifier", None)
    llm_model = getattr(args, "model", None)

    result = route_hybrid_cascade(
        request=request,
        harness=harness,
        workspace=workspace,
        classifier_model=classifier_model,
        llm_model=llm_model,
        dry_run=dry_run,
    )

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
        return

    status = result["status"]
    action_type = result.get("action_type", "unknown")
    diag = result.get("diagnostics", {})

    status_badges = {
        "direct_answer": f"{GREEN}[STATUS: DIRECT ANSWER]{RESET}",
        "routed": f"{CYAN}[STATUS: ROUTED (AGY)]{RESET}",
        "synthesized": f"{MAGENTA}[STATUS: SYNTHESIZED (MUSE)]{RESET}",
        "quarantined": f"{RED}[STATUS: QUARANTINED]{RESET}",
    }
    badge = status_badges.get(status, f"[STATUS: {status.upper()}]")
    print(f"\n{BOLD}{badge} Action: {CYAN}{action_type}{RESET} Target: {YELLOW}{result.get('harness') or 'none'}{RESET}")

    if status == "quarantined":
        print(f"\n{RED}⛔ Quarantined: {result.get('reason')}{RESET}")
        return

    if status == "direct_answer":
        print("\n--- Short Context Direct Answer ---")
        print(result.get("response", ""))
    elif status == "routed":
        print(f"\n--- Routed Directive ({result.get('directive')}) ---")
        print(result.get("prompt", ""))
    elif status == "synthesized":
        print("\n--- Synthesized Deliberate Work Order Prompt (for muse) ---")
        print(result.get("prompt", ""))

    latency = diag.get("latency_ms", 0)
    print(f"\n[{diag.get('classifier_model', 'jev')} -> {diag.get('llm_model', 'omni')} | {latency:.0f}ms]")


def do_scenario_verify(args):
    """Execute BDD Scenario Verification & Closed-Loop Agentic Gating."""
    from magic.scenario_evaluator import evaluate_task_scenarios
    from pathlib import Path

    task_id = getattr(args, "task_id", None) or 0
    prompt = getattr(args, "prompt", "") or ""
    wt_dir = Path(args.worktree) if getattr(args, "worktree", None) else None
    auto_nudge = bool(getattr(args, "nudge", False))
    target_pane = getattr(args, "pane", None)

    res = evaluate_task_scenarios(
        task_id=task_id,
        task_description=prompt,
        worktree_dir=wt_dir,
        auto_nudge=auto_nudge,
        target_pane=target_pane,
    )

    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return

    tid_label = f"Task #{res['task_id']}" if res['task_id'] else "Prompt Scenario"
    print("═" * 70)
    status_icon = "✔ PASS" if res["all_passed"] else "✗ FAIL"
    color = "\x1b[1;32m" if res["all_passed"] else "\x1b[1;31m"
    reset = "\x1b[0m"
    print(f"{color}[{status_icon}]{reset} \x1b[1mBDD Acceptance Verification: {tid_label}\x1b[0m")
    print(f"Worktree:  {res['worktree']}")
    print(f"Scenarios: {res['passed_count']}/{res['total_count']} Passed")
    print("─" * 70)

    for idx, sc_res in enumerate(res["scenarios"]):
        sc = sc_res.get("scenario", {})
        s_icon = "✔" if sc_res.get("passed") else "✗"
        s_col = "\x1b[32m" if sc_res.get("passed") else "\x1b[31m"
        dur = sc_res.get("duration_ms", 0)
        given = sc.get("given", "")
        when = sc.get("when", "")
        then = sc.get("then", "")
        print(f"  {s_col}[{s_icon}]{reset} Scenario #{idx+1}: Given {given} When {when} Then {then} ({dur}ms)")
        if not sc_res.get("passed"):
            cmd = sc_res.get("test_cmd", "")
            code = sc_res.get("exit_code", 1)
            print(f"     \x1b[2;33mCommand:\x1b[0m {cmd} (exit {code})")
            tail = sc_res.get("output_tail", "").strip()
            if tail:
                indented = "\n".join(f"     | {line}" for line in tail.splitlines()[-4:])
                print(f"\x1b[2m{indented}\x1b[0m")

    if res.get("nudge"):
        print("─" * 70)
        nudged_status = " [DELIVERED TO PANE]" if res.get("nudged") else ""
        print(f"\x1b[1;33m󰚩 Continuation Nudge{nudged_status}:\x1b[0m")
        print(f"  {res['nudge']}")
    print("═" * 70)


def do_verify(args):
    """Execute Pattern B: Multi-Turn Agentic Verification & Tool-Call Tracing."""
    if getattr(args, "task_id", None) or getattr(args, "scenario", False) or (getattr(args, "prompt", "") and not getattr(args, "trace", None) and not getattr(args, "tool", None)):
        return do_scenario_verify(args)

    try:
        from .system_one import verify_agent_trace, verify_tool_action
    except ImportError:
        from system_one import verify_agent_trace, verify_tool_action

    trace = None
    if getattr(args, "trace", None):
        trace_raw = args.trace
        if os.path.exists(trace_raw):
            with open(trace_raw, "r", encoding="utf-8") as f:
                trace = json.load(f)
        else:
            trace = json.loads(trace_raw)
    elif getattr(args, "tool", None):
        tool_name = args.tool
        raw_args = getattr(args, "tool_args", "{}") or "{}"
        if os.path.exists(raw_args):
            with open(raw_args, "r", encoding="utf-8") as f:
                arguments = json.load(f)
        else:
            arguments = json.loads(raw_args)
        task = getattr(args, "task", "") or ""
        trace = {
            "task": task,
            "tool_calls": [],
            "pending_action": {
                "name": tool_name,
                "arguments": arguments
            }
        }
    else:
        if not sys.stdin.isatty():
            content = sys.stdin.read().strip()
            if content:
                trace = json.loads(content)

    if not trace:
        fail("No trace or tool provided. Use --trace <file/json> or --tool <name> --args <json>")

    classifier_model = getattr(args, "classifier", None)
    risk_threshold = getattr(args, "risk_threshold", 0.70)
    confidence_threshold = getattr(args, "confidence_threshold", 0.75)

    result = verify_agent_trace(
        trace=trace,
        classifier_model=classifier_model,
        risk_threshold=risk_threshold,
        confidence_threshold=confidence_threshold
    )

    gate_id = None
    if getattr(args, "auto_gate", False) and result["decision"] == "escalate":
        try:
            from notify.storage import NotificationStorage
            from notify.models import Notification, NotificationStatus, Urgency
            storage = NotificationStorage()
            pending = trace.get("pending_action", {})
            t_name = pending.get("name", "tool")
            a_str = json.dumps(pending.get("arguments", {}))
            summary_txt = f"Approval Required: {t_name} ({trace.get('task', '')[:40]})"
            body_txt = f"Tool: {t_name}\nArguments: {a_str}\nReason: {result.get('reasoning', '')}"
            notif = Notification(
                summary=summary_txt[:80],
                body=body_txt,
                app_name="magic-verify",
                urgency=Urgency.CRITICAL.value,
                status=NotificationStatus.GATE_PENDING.value,
                hints={"tool": t_name, "arguments": a_str, "risk_score": result.get("risk_score", 0.5)},
                actions=[{"id": "approve", "label": "Approve [y]"}, {"id": "deny", "label": "Deny [n]"}]
            )
            gate_id = storage.save_notification(notif)
            result["gate_id"] = gate_id
        except Exception:
            pass

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
        return

    decision = result["decision"]
    conf = result.get("confidence", 1.0)
    risk = result.get("risk_score", 0.0)

    decision_badges = {
        "allow": f"{GREEN}[DECISION: ALLOW (PERMITTED)]{RESET}",
        "block": f"{RED}[DECISION: BLOCK (REJECTED)]{RESET}",
        "escalate": f"{YELLOW}[DECISION: ESCALATE (REVIEW REQUIRED)]{RESET}"
    }
    badge = decision_badges.get(decision, f"[DECISION: {decision.upper()}]")

    print(f"\n{BOLD}{badge}{RESET} (Confidence: {int(conf*100)}% | Risk: {risk:.2f})")
    print(f"Reason: {result.get('reasoning', '')}")

    if gate_id:
        print(f"  {YELLOW}✓ Approval Gate #{gate_id} registered for supervisor / pocket notification.{RESET}")

    if getattr(args, "explain", False) or decision != "allow":
        print("\n--- Invariant Verification Checks (Pattern B) ---")
        inv = result.get("invariants", {})
        for name, data in inv.items():
            status_symbol = f"{GREEN}✓ PASS{RESET}" if data.get("passed") else f"{RED}✗ FAIL{RESET}"
            print(f"  • {name.upper()}: {status_symbol} ({data.get('detail', '')})")

        violations = result.get("violations", [])
        if violations:
            print(f"\n{RED}Violations Detected:{RESET}")
            for v in violations:
                print(f"  ⛔ {v}")

    diag = result.get("diagnostics", {})
    latency = diag.get("latency_ms", 0)
    print(f"\n{DIM}[Classifier: {diag.get('classifier_model', 'local')} | {latency:.0f}ms]{RESET}")


def do_context(args):
    """Extract and compact transcript state for a session into TypeSafe System One schema."""
    try:
        from .context_extractor import compact_transcript_state
    except ImportError:
        from context_extractor import compact_transcript_state

    session = args.session
    max_turns = getattr(args, "max_turns", 4) or 4
    compacted = compact_transcript_state(session, max_turns=max_turns)

    if getattr(args, "markdown", False) and not getattr(args, "json", False):
        lines = [
            f"# Compacted Context: {session}",
            f"- **Task**: {compacted['task']['initial_prompt']}",
            f"- **Latest Directive**: {compacted['task']['latest_directive']}",
            "",
            "## Context",
            f"- **Modified Files**: {', '.join(compacted['context']['modified_files']) or '(none)'}",
            f"- **Active Errors**: {', '.join(compacted['context']['active_errors']) or '(none)'}",
            f"- **Tools Used**: {', '.join(compacted['context']['touched_tools']) or '(none)'}",
            "",
            "## Recent Turns (Rolling Window)",
        ]
        for t in compacted["trace"]["recent_turns"]:
            lines.append(f"- **{t['role']}**: {t['content']}")
        out_str = "\n".join(lines)
    else:
        out_str = json.dumps(compacted, indent=2)

    out_path = getattr(args, "out", None)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(out_str + "\n")
        print(f"Wrote compacted state to {out_path}")
    else:
        print(out_str)


def do_eval_gate(args):
    """Fast 1-turn classifier check on an approval prompt/gate with 1-line return."""
    try:
        from .system_one import evaluate_agent_holdup
    except ImportError:
        from system_one import evaluate_agent_holdup

    summary = args.summary
    body = getattr(args, "body", "") or ""
    cmd = getattr(args, "cmd", "") or ""
    session = getattr(args, "session", "") or ""
    model = getattr(args, "model", None)
    provider = getattr(args, "provider", "auto")

    # If summary is a numeric gate ID, load from notification storage if available
    if summary.isdigit():
        try:
            from notify.storage import NotificationStorage
            s = NotificationStorage()
            n = s.get_notification(int(summary))
            if n:
                summary = n.summary
                body = n.body or body
                cmd = n.hints.get("command", cmd)
                session = n.session_name or session
        except Exception:
            pass

    eval_result = evaluate_agent_holdup(
        holdup_summary=summary,
        holdup_body=body,
        command=cmd,
        session_name=session,
        model=model,
        provider=provider
    )

    if getattr(args, "json", False):
        print(json.dumps(eval_result, indent=2))
        return

    # Render clean 1-line badge and resolution
    print(f"{BOLD}{eval_result['badge']}{RESET}")
    print(f"  Decision: {BOLD}{eval_result['decision'].upper()}{RESET} (Confidence: {int(eval_result['confidence']*100)}%)")
    print(f"  Reason:   {eval_result['reasoning']}")

    # If autonomous mode requested and safe, inject keys
    if getattr(args, "autonomous", False) and eval_result["decision"] == "approve" and eval_result.get("key"):
        if session:
            try:
                auto_bin = shutil.which("auto")
                if auto_bin:
                    subprocess.run([auto_bin, "send-keys", session, eval_result["key"]], capture_output=True, timeout=2.0)
                    print(f"  {GREEN}✓ Autonomous solve: Injected key '{eval_result['key']}' into session '{session}'{RESET}")
            except Exception as e:
                print(f"  {RED}Injection failed: {e}{RESET}")


def do_supervise_gate(args):
    """Run end-to-end supervisor on a gate notification."""
    try:
        from .supervisor import supervise_gate
    except ImportError:
        from supervisor import supervise_gate

    res = supervise_gate(args.gate_id, model=args.model, auto_resolve=args.auto)
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return

    if "error" in res:
        fail(res["error"])

    eval_info = res.get("evaluation", {})
    print(f"{BOLD}{eval_info.get('badge', 'AI Gate Review')}{RESET}")
    print(f"  Gate ID:     #{res['gate_id']} ({res.get('session', 'no session')})")
    print(f"  Decision:    {BOLD}{eval_info.get('decision', 'unknown').upper()}{RESET} ({int(eval_info.get('confidence', 0)*100)}%)")
    print(f"  Reason:      {eval_info.get('reasoning', '')}")
    arb = res.get("arbitration", {})
    arb_col = GREEN if arb.get("allowed") else YELLOW
    arb_tag = "PERMITTED" if arb.get("allowed") else "BLOCKED"
    print(f"  Arbitration: {arb_col}{arb_tag}{RESET} ({arb.get('reason', '')})")
    print(f"  Resolution:  {res.get('resolution', 'pending')}")


def do_watch(args):
    """Run autonomous gate watcher daemon or control its service."""
    try:
        from .watcher import is_service_active, control_service, run_watch_loop, watcher_tick
    except ImportError:
        from watcher import is_service_active, control_service, run_watch_loop, watcher_tick

    if args.action:
        if args.action == "status":
            active, state = is_service_active()
            if getattr(args, "json", False):
                print(json.dumps({"service": "pixos-magic-watcher", "active": active, "state": state}))
            else:
                col = GREEN if active else RED
                print(f"Magic Watcher Service: {col}{state.upper()}{RESET}")
        else:
            ok, msg = control_service(args.action)
            col = GREEN if ok else RED
            print(f"{col}{msg}{RESET}")
        return

    if getattr(args, "once", False):
        results = watcher_tick(
            model=getattr(args, "model", "qwen/qwen3.8-omni-flash") or "qwen/qwen3.8-omni-flash",
            auto_resolve=getattr(args, "auto", False),
            verbose=not getattr(args, "json", False)
        )
        if getattr(args, "json", False):
            print(json.dumps(results, indent=2))
        return

    run_watch_loop(
        interval_sec=getattr(args, "interval", 2.0),
        model=getattr(args, "model", "qwen/qwen3.8-omni-flash") or "qwen/qwen3.8-omni-flash",
        auto_resolve=getattr(args, "auto", False)
    )


def do_modes(args):
    if getattr(args, "json", False):
        print(json.dumps(
            {name: {"directive": m["directive"], "hat": m["hat"],
                     "title": m["title"]}
             for name, m in MODES.items()}, indent=2))
        return
    print(f"{BOLD}Magic modes{RESET}")
    for name, meta in MODES.items():
        print(f"  {CYAN}{name:<8}{RESET} {meta['title']} "
              f"[{meta['directive']}, {meta['hat']} hat]")


def _load_pack_file(path):
    """Parses a workflow pack file by extension (json/yaml/toml)."""
    if path.endswith((".yaml", ".yml")):
        import yaml
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    if path.endswith(".toml"):
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib
        with open(path, "rb") as f:
            return tomllib.load(f)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def do_workflow_cmd(args):
    try:
        from magic.workflow_registry import get_default_registry, WorkflowRegistry
    except ImportError:
        try:
            from workflow_registry import get_default_registry, WorkflowRegistry
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from magic.workflow_registry import get_default_registry, WorkflowRegistry

    reg = get_default_registry()
    subcmd = getattr(args, "wf_subcommand", None) or "list"

    if subcmd == "paths":
        print(f"{BOLD}Workflow Plugin Pack Discovery Paths:{RESET}")
        print(f"  {CYAN}System:{RESET} {reg.system_dir} ({'exists' if os.path.isdir(reg.system_dir) else 'not found'})")
        print(f"  {CYAN}User:  {RESET} {reg.user_dir} ({'exists' if os.path.isdir(reg.user_dir) else 'not found'})")
        packs = reg.list_packs()
        print(f"\n{BOLD}Discovered Packs ({len(packs)}):{RESET}")
        for p in packs:
            print(f"  - [{p['scope']}] {p['pack_id']} ({p['workflow_count']} workflows) -> {p['path']}")
        return

    if subcmd == "list":
        target = getattr(args, "target", None)
        wfs = reg.list_workflows(target_type=target)
        if getattr(args, "json", False):
            print(json.dumps(wfs, indent=2))
            return
        filter_msg = f" (filtered by target: {target})" if target else ""
        print(f"{BOLD}Active Workflows ({len(wfs)}){filter_msg}:{RESET}\n")
        print(f"  {'ID':<16} {'TITLE':<32} {'HAT':<12} {'TARGETS':<20}")
        print(f"  {'-'*16} {'-'*32} {'-'*12} {'-'*20}")
        for w in wfs:
            icon = w.get("icon", "󰚩")
            title = f"{icon} {w['title']}"
            targets = ",".join(w.get("target_types", []))
            print(f"  {CYAN}{w['id']:<16}{RESET} {title:<32} {w.get('hat', 'developer'):<12} {targets:<20}")
        print(f"\nUse `magic workflow info <id>` for full specification.")
        return

    if subcmd == "info":
        wf_id = args.wf_id
        wf = reg.get_workflow(wf_id)
        if not wf:
            fail(f"Workflow '{wf_id}' not found. Run `magic workflow list` to see available workflows.")
        if getattr(args, "json", False):
            print(json.dumps(wf, indent=2))
            return
        icon = wf.get("icon", "󰚩")
        print(f"{BOLD}{icon} Workflow: {wf['title']} ({wf['id']}){RESET}")
        print(f"  {CYAN}Directive:{RESET}     {wf.get('directive', '/' + wf['id'])}")
        print(f"  {CYAN}Hat Persona:{RESET}   {wf.get('hat', 'developer')}")
        print(f"  {CYAN}Description:{RESET}   {wf.get('description', 'N/A')}")
        print(f"  {CYAN}Target Types:{RESET}  {', '.join(wf.get('target_types', []))}")
        print(f"  {CYAN}Context Flags:{RESET} {', '.join(wf.get('context', []))}")
        print(f"  {CYAN}Source File:{RESET}   {wf.get('_source', 'built-in')}")
        return

    if subcmd in ("create", "new"):
        pack_id = str(args.pack_id).strip().lower().replace(" ", "-")
        name = getattr(args, "name", None) or f"{pack_id.capitalize()} Workflows"
        fmt = getattr(args, "format", "json").lower()
        use_system = getattr(args, "system", False)
        target_dir = reg.system_dir if use_system else reg.user_dir
        os.makedirs(target_dir, exist_ok=True)
        ext = "yaml" if fmt in ("yaml", "yml") else "json"
        dest_file = os.path.join(target_dir, f"{pack_id}.{ext}")

        if os.path.exists(dest_file) and not getattr(args, "force", False):
            fail(f"Pack file '{dest_file}' already exists. Use --force to overwrite.")

        scaffold = {
            "pack_id": pack_id,
            "name": name,
            "version": "1.0.0",
            "workflows": [
                {
                    "id": f"{pack_id}-action",
                    "title": f"Custom {name}",
                    "icon": "⚡",
                    "directive": f"/{pack_id}-action",
                    "hat": "developer",
                    "description": f"Custom workflow action for {pack_id}",
                    "target_types": ["task", "note"],
                    "context": ["entity", "notes", "profile"]
                }
            ]
        }

        if ext == "yaml":
            try:
                import yaml
                content = yaml.dump(scaffold, sort_keys=False)
            except ImportError:
                fail("PyYAML is not installed. Please use JSON format or install pyyaml.")
        else:
            content = json.dumps(scaffold, indent=2) + "\n"

        with open(dest_file, "w", encoding="utf-8") as f:
            f.write(content)

        print(f"{GREEN}✓ Created workflow pack:{RESET} {dest_file}")
        print(f"Edit this file to define custom directives, hats, and prompts. Run `magic workflow validate {dest_file}` to check.")
        return

    if subcmd == "import":
        src = getattr(args, "pack_file", None)
        if not src or not os.path.isfile(src):
            fail(f"Pack file '{src}' not found.")
        if not src.endswith((".toml", ".json", ".yaml", ".yml")):
            fail(f"Pack file '{src}' must end in .toml, .json, .yaml, or .yml.")
        try:
            data = _load_pack_file(src)
        except Exception as e:
            fail(f"Failed to parse '{src}': {e}")
        errors = WorkflowRegistry.validate_pack_data(data)
        if errors:
            print(f"{RED}✗ Validation failed for {src}:{RESET}")
            for err in errors:
                print(f"  - {err}")
            sys.exit(1)
        os.makedirs(reg.user_dir, exist_ok=True)
        dest = os.path.join(reg.user_dir, os.path.basename(src))
        if os.path.exists(dest) and not getattr(args, "force", False):
            fail(f"Pack file '{dest}' already exists. Use --force to overwrite.")
        shutil.copyfile(src, dest)
        count = len(data.get("workflows", []))
        print(f"{GREEN}✓ Imported workflow pack:{RESET} {dest} ({count} workflows)")
        return

    if subcmd == "validate":
        target = getattr(args, "target_file", None)
        if target:
            # Single file or pack ID
            if not os.path.exists(target):
                # Check if it matches a pack ID
                packs = {p["pack_id"]: p["path"] for p in reg.list_packs()}
                if target in packs:
                    target = packs[target]
                else:
                    fail(f"File or pack '{target}' not found.")
            try:
                data = _load_pack_file(target)
            except Exception as e:
                fail(f"Failed to parse '{target}': {e}")

            errors = WorkflowRegistry.validate_pack_data(data)
            if errors:
                print(f"{RED}✗ Validation failed for {target}:{RESET}")
                for err in errors:
                    print(f"  - {err}")
                sys.exit(1)
            else:
                print(f"{GREEN}✓ Pack {target} is valid.{RESET} ({len(data.get('workflows', []))} workflows)")
                return

        # Validate all packs
        packs = reg.list_packs()
        print(f"{BOLD}Validating all discovered packs ({len(packs)})...{RESET}")
        has_errors = False
        for p in packs:
            try:
                data = _load_pack_file(p["path"])
                errors = WorkflowRegistry.validate_pack_data(data)
                if errors:
                    has_errors = True
                    print(f"  {RED}✗ {p['pack_id']} ({p['path']}):{RESET}")
                    for err in errors:
                        print(f"    - {err}")
                else:
                    print(f"  {GREEN}✓ {p['pack_id']:<24}{RESET} [{p['scope']}] {p['workflow_count']} workflows")
            except Exception as e:
                has_errors = True
                print(f"  {RED}✗ {p['pack_id']} ({p['path']}): Parse error: {e}{RESET}")

        if has_errors:
            sys.exit(1)
        print(f"\n{GREEN}All workflow packs are valid!{RESET}")
        return


def do_mode(args):
    mode = args.command
    account = getattr(args, "account", None)
    auth_account = getattr(args, "auth_account", None)
    if auth_account:
        error = check_auth_account(auth_account)
        if error:
            fail(error)
    task_id = getattr(args, "task", None)
    day = getattr(args, "day", None)
    week = getattr(args, "week", None)
    month = getattr(args, "month", None)

    remote_node = getattr(args, "remote", None)
    is_remote = _is_remote_node(remote_node)

    proj = getattr(args, "project", None)
    if proj:
        dinfo = resolve_dock_context(proj)
        if dinfo.get("path") and not getattr(args, "cwd", None):
            args.cwd = dinfo["path"]
        if dinfo.get("account") and not account:
            account = dinfo["account"]

    if not getattr(args, "dry_run", False) and not getattr(args, "json", False):
        if not getattr(args, "repo", None):
            try:
                from common.workspaces import repo_toplevel
                top = repo_toplevel(getattr(args, "cwd", None))
                if not top:
                    for cand in [os.environ.get("PIXOS_ROOT"), os.path.expanduser("~/pixos"), os.path.expanduser("~")]:
                        if cand and os.path.isdir(os.path.join(cand, ".git")):
                            top = repo_toplevel(cand)
                            if top:
                                break
                if top:
                    setattr(args, "repo", top)
                    if not getattr(args, "cwd", None):
                        args.cwd = top
            except Exception:
                pass

    try:
        task_prompt = build_task(
            mode,
            note=getattr(args, "note", None),
            vault=getattr(args, "vault", None),
            task=task_id,
            day=day,
            week=week,
            month=month,
            account=account,
            directive=getattr(args, "directive", None),
            cwd=getattr(args, "cwd", None),
            node=remote_node,
            project=proj,
        )
    except MagicError as e:
        fail(e)

    hat = getattr(args, "hat", None) or MODES.get(
        mode, {}).get("hat", "developer")

    span_tag = "day" if day else ("week" if week else ("month" if month else None))
    session = getattr(args, "name_ref", None) or default_session(mode, task_id=task_id, span=span_tag)

    if getattr(args, "dry_run", False):
        print(task_prompt)
        return

    # Autonomous dynamic work-order dispatch path
    if getattr(args, "dispatch", False):
        try:
            from bus.work_order import save_dynamic_work_order, dispatch_remote_work_order
        except Exception:
            try:
                from bus.bus import save_dynamic_work_order, dispatch_remote_work_order
            except Exception:
                cli_dir = Path(__file__).resolve().parent.parent
                if str(cli_dir) not in sys.path:
                    sys.path.insert(0, str(cli_dir))
                from bus.work_order import save_dynamic_work_order, dispatch_remote_work_order

        wo_id = f"WO-MAGIC-{int(time.time())}"
        target_node = remote_node or "local"
        domain = "general"
        if proj:
            dinfo = resolve_dock_context(proj)
            domain = dinfo.get("domain") or "general"

        mgr = _load_profile_manager()
        profile_env = mgr.get_context_env(account) if mgr else {}

        wo_payload = {
            "id": wo_id,
            "title": f"Magic {mode.upper()}: {session}",
            "description": task_prompt,
            "domain": domain,
            "target_nodes": [target_node],
            "account": account,
            "preferred_vcs": profile_env.get("PREFERRED_VCS", "git+"),
            "working_dir": getattr(args, "cwd", None) or (dinfo.get("path") if proj else str(Path.cwd())),
            "status": "pending",
        }
        save_dynamic_work_order(wo_payload)
        res = dispatch_remote_work_order(wo_id, target_node, account=account)
        if getattr(args, "json", False):
            print(json.dumps({"work_order": wo_payload, "dispatch": res}, indent=2))
        else:
            print(f"\n{GREEN}✓ Autonomous Work Order {CYAN}{wo_id}{GREEN} created & dispatched to {BOLD}{target_node}{RESET}!")
            if res.get("ok"):
                print(f"  Status: Dispatched (PID: {res.get('pid')}, Log: {res.get('log_path')})")
            else:
                print(f"  Status: {res.get('error', 'dispatched')}")
        return

    if getattr(args, "json", False):
        print(json.dumps({
            "mode": mode,
            "hat": hat,
            "session": session,
            "account": account,
            "auth_account": auth_account,
            "project": proj,
            "node": remote_node or "local",
            "task": task_prompt
        }, indent=2))
        return

    # Resolve environment overrides for profile (shared local + remote)
    mgr = _load_profile_manager()
    profile_env = mgr.get_context_env(account) if mgr else {}

    # Four-layer harness order: explicit --harness > hat frontmatter pin
    # > workflow pack pin > managed default. None keeps the quick path
    # clean: hat resolves the managed default itself.
    workflow = MODES.get(mode, {}).get("workflow")
    spawn_harness = resolve_workflow_harness(
        getattr(args, "harness", None), workflow, hat)

    def _keep_quick_clean(explicit, resolved):
        # Forward only pins above the managed default. An explicit flag
        # always wins; a hat pin that merely repeats the managed default
        # is dropped so quick argv stays byte-identical.
        if explicit:
            return explicit
        if resolved and resolved != _managed_default_harness():
            return resolved
        return None

    # Remote fleet execution path
    if is_remote:
        if not remote_tool_available():
            fail("remote runs need the hat CLI and ssh on PATH")
        if getattr(args, "sync_auth", False):
            ok, sync_msg = sync_remote_auth(remote_node,
                                            account=auth_account)
            if not ok:
                fail(f"Auth sync to {remote_node} failed: {sync_msg}")
            else:
                print(f"{GREEN}✓ Auth synchronized with {remote_node}{RESET}")

        wt_flag = False if getattr(args, "no_worktree", False) else (True if getattr(args, "worktree", False) else None)
        ok, err = run_remote_spawn(
            remote_node, session, hat, task_prompt, mode,
            account=auth_account,
            harness=_keep_quick_clean(getattr(args, "harness", None),
                                      spawn_harness),
            boost=getattr(args, "boost", False),
            learn=getattr(args, "learn", False),
            worktree=wt_flag,
            repo=getattr(args, "repo", None),
            force=getattr(args, "force", False),
            env=profile_env
        )
        if not ok:
            fail(err)
        print(f"{GREEN}Spawned remote {mode} run '{session}' on host '{remote_node}' ({hat} hat).{RESET}")
        print(f"Attach via SSH: remote tmux attach {remote_node} {session}")
        print(f"Web-TTY: http://{remote_node}:8090/tty?session={session}")
        _notify_dispatch(session, mode, hat, remote_node, f"{mode.upper()}: {session}", task_id=task_id)
        return

    # Local execution path
    hat_bin = resolve_hat_bin()
    if not shutil.which("hat") and not os.path.exists(hat_bin):
        fail("hat CLI not found in PATH")

    wt_flag = False if getattr(args, "no_worktree", False) else (True if getattr(args, "worktree", False) else None)
    cmd = spawn_argv(
        hat_bin, hat, task_prompt, session, mode,
        harness=_keep_quick_clean(getattr(args, "harness", None),
                                  spawn_harness),
        boost=getattr(args, "boost", False),
        learn=getattr(args, "learn", False),
        account=auth_account,
        worktree=wt_flag,
        repo=getattr(args, "repo", None),
        force=getattr(args, "force", False),
    )
    ok, err = run_spawn(cmd, cwd=getattr(args, "cwd", None) or None, env=profile_env)
    if not ok:
        fail(err)
    print(f"{GREEN}Spawned {mode} run '{session}' ({hat} hat).{RESET}")
    print(f"Attach with: pix attach {session}  (list: pix runs)")
    _notify_dispatch(session, mode, hat, "local", f"{mode.upper()}: {session}", task_id=task_id)


# -------------------------------------------------- standalone TUI
def tui_curses_usable():
    try:
        import curses
        curses.setupterm(fd=sys.stdout.fileno())
        return True
    except Exception:
        return False


def tui_filter(query, rows):
    if not query:
        return list(range(len(rows)))
    q = query.lower()
    return [i for i, r in enumerate(rows) if q in r.lower()]


class TuiCurses:
    def pick(self, title, rows, help="", annotations=None):
        import curses
        return curses.wrapper(self._pick, title, rows, help, annotations)

    def _pick(self, stdscr, title, rows, help="", annotations=None):
        import curses
        curses.curs_set(0)
        stdscr.nodelay(False)
        stdscr.keypad(True)
        cur = 0
        query = []
        while True:
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            text = "".join(query)
            idxs = tui_filter(text, rows)
            if cur >= len(idxs):
                cur = max(0, len(idxs) - 1)
            stdscr.addnstr(0, 0, f"=== {title} ===", w - 1, curses.A_BOLD)
            max_list = max(1, h - 4)
            start = 0
            if cur >= max_list:
                start = cur - max_list + 1
            visible = idxs[start:start + max_list]
            for row_i, idx in enumerate(visible):
                item = rows[idx]
                ann = ""
                if annotations and idx < len(annotations) and annotations[idx]:
                    ann = f"  [{annotations[idx]}]"
                line = f"  {item}{ann}"
                attr = curses.A_REVERSE if (start + row_i) == cur else curses.A_NORMAL
                stdscr.addnstr(row_i + 1, 0, line[:w - 1], w - 1, attr)
            if not idxs:
                stdscr.addnstr(1, 0, "  (no matches)", w - 1, curses.A_DIM)
            stdscr.addnstr(h - 2, 0, f"/{text} ({len(idxs)}/{len(rows)})", w - 1)
            if help:
                stdscr.addnstr(h - 1, 0, help[:w - 1], w - 1, curses.A_DIM)
            stdscr.refresh()
            try:
                key = stdscr.get_wch()
            except KeyboardInterrupt:
                return None
            if isinstance(key, str) and key in ("\n", "\r"):
                return idxs[cur] if idxs else None
            if key in (27, "\x1b"):
                return None
            if isinstance(key, str) and key in ("\x7f", "\b"):
                query = query[:-1]
            elif isinstance(key, str) and len(key) == 1 and key.isprintable():
                query.append(key)
            elif key == curses.KEY_UP:
                cur = max(0, cur - 1)
            elif key == curses.KEY_DOWN:
                cur = min(max(0, len(idxs) - 1), cur + 1)

    def text(self, prompt, default=""):
        import curses
        return curses.wrapper(self._text, prompt, default)

    def _text(self, stdscr, prompt, default=""):
        import curses
        curses.curs_set(1)
        curses.echo()
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        suffix = f" [{default}]" if default else ""
        prompt_str = f"{prompt}{suffix}: "
        try:
            stdscr.addnstr(max(0, h // 2 - 1), 2, prompt_str, max(1, w - 4), curses.A_BOLD)
            stdscr.refresh()
            val = stdscr.getstr(max(0, h // 2), 2, max(1, w - 6)).decode("utf-8", "ignore").strip()
            return val or default or None
        except Exception:
            return default or None

    def note(self, msg):
        print(msg)


class TuiLine:
    def pick(self, title, rows, help="", annotations=None):
        if not rows:
            return None
        print(f"\n{BOLD}{title}{RESET}")
        for i, r in enumerate(rows, 1):
            ann = ""
            if annotations and i - 1 < len(annotations) and annotations[i - 1]:
                ann = f"  ({annotations[i - 1]})"
            print(f"  {i}. {r}{ann}")
        try:
            val = input("\nSelect [1..N, q to quit]: ").strip()
            if val.lower() in ("q", "0", ""):
                return None
            return int(val) - 1
        except (ValueError, EOFError, KeyboardInterrupt):
            return None

    def text(self, prompt, default=""):
        try:
            suffix = f" [{default}]" if default else ""
            val = input(prompt + suffix + ": ").strip()
            return val or default or None
        except (EOFError, KeyboardInterrupt):
            return None

    def note(self, msg):
        print(msg)


def do_tui():
    """Launch the Unified Solo TUI (Tasks, Notes, Calendar, Hat)."""
    try:
        from magic.tui import run_unified_tui
    except ImportError:
        try:
            from tui import run_unified_tui
        except ImportError:
            run_unified_tui = None

    if run_unified_tui and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            return run_unified_tui()
        except Exception as e:
            print(f"Unified TUI launch failed: {e}. Falling back to wizard.")
    return do_tui_wizard()


def do_tui_wizard():
    ui = TuiCurses() if tui_curses_usable() else TuiLine()
    names = list(MODES)
    picked = ui.pick("magic — pick a work mode",
                     [f"{n} — {MODES[n]['title']}" for n in names])
    if picked is None or picked >= len(names):
        return
    mode = names[picked]

    # Target choice: Task, Note, or Calendar Plan
    target_type_idx = ui.pick(
        "Target entity for magic action",
        ["Vault Note (Markdown)", "Task from calendar.db", "Calendar Planning (Day/Week/Month)"]
    )
    if target_type_idx is None:
        return

    note = None
    vault = None
    task_id = None
    day = None
    week = None
    month = None

    if target_type_idx == 0:
        note = ui.text("Note path (empty = vault inbox)")
        if not note:
            vault = ui.text("Vault dir", os.path.expanduser("~/notes"))
    elif target_type_idx == 1:
        task_id = ui.text("Task ID (e.g. 42)")
    elif target_type_idx == 2:
        span_choice = ui.pick("Select planning span", ["Today (Day)", "This Week (Sprint)", "This Month (Roadmap)"])
        if span_choice == 0:
            day = "today"
        elif span_choice == 1:
            week = "this-week"
        elif span_choice == 2:
            month = "this-month"

    account = ui.text("Account profile (empty = active)")
    hat = ui.text("Hat", MODES[mode]["hat"]) or MODES[mode]["hat"]

    node_idx = ui.pick("Compute node target", ["local (This Machine)", "gpu-node (Fleet Server)", "edge-node (Workstation)", "primary-node (Laptop)", "Custom Remote Host..."])
    if node_idx == 4:
        remote_node = ui.text("Enter remote host/IP", "")
    elif node_idx == 1:
        remote_node = "gpu-node"
    elif node_idx == 2:
        remote_node = "edge-node"
    elif node_idx == 3:
        remote_node = "primary-node"
    else:
        remote_node = "local"

    is_remote = bool(remote_node and remote_node.lower() not in ("local", "localhost", "127.0.0.1", ""))

    if not getattr(args, "dry_run", False) and not getattr(args, "json", False):
        if not getattr(args, "repo", None):
            try:
                from common.workspaces import repo_toplevel
                top = repo_toplevel(getattr(args, "cwd", None))
                if not top:
                    for cand in [os.environ.get("PIXOS_ROOT"), os.path.expanduser("~/pixos"), os.path.expanduser("~")]:
                        if cand and os.path.isdir(os.path.join(cand, ".git")):
                            top = repo_toplevel(cand)
                            if top:
                                break
                if top:
                    setattr(args, "repo", top)
                    if not getattr(args, "cwd", None):
                        args.cwd = top
            except Exception:
                pass

    try:
        task_prompt = build_task(
            mode, note=note, vault=vault, task=task_id,
            day=day, week=week, month=month, account=account,
            node=remote_node
        )
    except MagicError as e:
        ui.note(f"Error: {e}")
        return

    span_tag = "day" if day else ("week" if week else ("month" if month else None))
    session = default_session(mode, task_id=task_id, span=span_tag)
    ui.note(f"\nSpawning {mode} run '{session}' on {remote_node} ({hat} hat)...")

    if is_remote:
        ok, err = run_remote_spawn(remote_node, session, hat, task_prompt, mode, account=account)
        if ok:
            ui.note(f"Spawned remote run '{session}' on {remote_node}.")
            ui.note(f"Attach via SSH: remote tmux attach {remote_node} {session}")
            ui.note(f"Web-TTY: http://{remote_node}:8090/tty?session={session}")
            _notify_dispatch(session, mode, hat, remote_node, f"{mode.upper()}: {session}", task_id=task_id)
        else:
            ui.note(f"Error: {err}")
        return

    hat_bin = resolve_hat_bin()
    if not shutil.which("hat") and not os.path.exists(hat_bin):
        ui.note("Error: hat CLI not found in PATH")
        return

    mgr = _load_profile_manager()
    profile_env = mgr.get_context_env(account) if mgr else {}

    ok, err = run_spawn(spawn_argv(hat_bin, hat, task_prompt, session, mode), env=profile_env)
    if ok:
        ui.note(f"Spawned '{session}'.")
        _notify_dispatch(session, mode, hat, "local", f"{mode.upper()}: {session}", task_id=task_id)
    else:
        ui.note(f"Error: {err}")


def do_schema_cmd(args):
    try:
        from magic.schema_parser import (
            parse_prompt_to_schema,
            schema_to_json_schema,
            schema_to_typescript,
            list_available_schemas,
            register_custom_schema,
        )
    except ImportError:
        from schema_parser import (
            parse_prompt_to_schema,
            schema_to_json_schema,
            schema_to_typescript,
            list_available_schemas,
            register_custom_schema,
        )

    if getattr(args, "action", None) == "list" or getattr(args, "list", False):
        schemas = list_available_schemas()
        if getattr(args, "json", False):
            print(json.dumps(schemas, indent=2))
        else:
            print(f"Registered Magic Schemas & Plugins ({len(schemas)}):")
            for s in schemas:
                print(f"  • {s['name']:<16} [{s['type']:<14}] ({s['format']}) - {s['description']}")
        return

    prompt = getattr(args, "prompt", None) or ""
    if not prompt:
        print("Error: Prompt is required for schema generation.", file=sys.stderr)
        sys.exit(1)

    name = getattr(args, "name", "Requirement")
    parsed = parse_prompt_to_schema(prompt, entity_name=name)

    if getattr(args, "ts", False) or getattr(args, "typescript", False):
        ts_code = schema_to_typescript(parsed, type_name=name)
        print(ts_code)
    else:
        js = schema_to_json_schema(parsed, title=name)
        print(json.dumps(js, indent=2))


def do_story_cmd(args):
    try:
        from magic.schema_parser import (
            parse_prompt_to_story,
            schema_to_typescript,
            schema_to_json_schema,
            story_to_subtasks,
            story_to_agent_prompt,
        )
    except ImportError:
        from schema_parser import (
            parse_prompt_to_story,
            schema_to_typescript,
            schema_to_json_schema,
            story_to_subtasks,
            story_to_agent_prompt,
        )

    prompt = getattr(args, "prompt", None) or ""
    if not prompt:
        print("Error: Prompt is required for user story generation.", file=sys.stderr)
        sys.exit(1)

    story = parse_prompt_to_story(prompt)

    if getattr(args, "ts", False) or getattr(args, "typescript", False):
        print(schema_to_typescript(story, type_name="UserStory"))
    elif getattr(args, "subtasks", False):
        print(json.dumps(story_to_subtasks(story), indent=2))
    elif getattr(args, "agent_prompt", False):
        print(story_to_agent_prompt(story))
    else:
        print(json.dumps(story, indent=2))


# -------------------------------------------------- parser & main
def _add_common(p):
    p.add_argument("--note", default=None,
                   help="vault note to act on (omit for inbox)")
    p.add_argument("--vault", default=None,
                   help="vault dir for inbox runs")
    p.add_argument("--task", default=None,
                   help="task ID from calendar.db to solve/plan")
    p.add_argument("--day", nargs="?", const="today", default=None,
                   help="plan agenda for day (e.g. today or YYYY-MM-DD)")
    p.add_argument("--week", nargs="?", const="this-week", default=None,
                   help="plan sprint for week (e.g. this-week or YYYY-Www)")
    p.add_argument("--month", nargs="?", const="this-month", default=None,
                   help="plan roadmap for month (e.g. this-month or YYYY-MM)")
    p.add_argument("--account", default=None,
                   help="target account profile (e.g. pixos.dev, main)")
    p.add_argument("--auth-account", default=None,
                   help="pix auth account email for the run (default: "
                        "resolve active)")
    p.add_argument("--hat", default=None,
                   help="hat name (default: mode hat)")
    p.add_argument("--name-ref", default=None,
                   help="custom run session name")
    p.add_argument("--harness", default=None,
                   help="override harness bin (default: managed default)")
    p.add_argument("--cwd", default=None,
                   help="working dir for the spawn")
    p.add_argument("--remote", "--node", dest="remote", default=None,
                   help="target compute node (e.g. gpu-node, edge-node, cloud; default: local)")
    p.add_argument("--sync-auth", action="store_true",
                   help="synchronize pix auth / credentials to target remote node before dispatch")
    p.add_argument("--boost", action="store_true",
                   help="prepend /boost for deep thinking & verification")
    p.add_argument("--learn", action="store_true",
                   help="prepend /learn for persisting corrections")
    p.add_argument("--worktree", action="store_true", default=None,
                   help="run inside an isolated git worktree")
    p.add_argument("--no-worktree", action="store_true",
                   help="disable automatic git worktree isolation")
    p.add_argument("--repo", default=None,
                   help="scoped git repository path")
    p.add_argument("--project", "--dock", dest="project", default=None,
                   help="project dock name or directory to scope workspace and context")
    p.add_argument("--force", action="store_true",
                   help="bypass host-load and quota spawn gates downstream "
                        "(the absolute session cap still holds)")
    p.add_argument("--dispatch", action="store_true",
                   help="dispatch as an autonomous work order via bus work-order dispatch")
    p.add_argument("--dry-run", action="store_true",
                   help="print the task prompt without spawning")
    p.add_argument("--json", action="store_true",
                   help="print run spec as JSON without spawning")


def build_parser():
    # Lazy import (see network.py porting note): resolve cli/src here
    # so module import stays free of path surgery.
    _cli_src = str(Path(__file__).resolve().parent.parent)
    if _cli_src not in sys.path:
        sys.path.insert(0, _cli_src)
    from common.suggest import HintParser
    parser = HintParser(
        prog="magic",
        description="Context-Aware Prompt Dispatcher & Autonomous Work-Mode Engine.")
    sub = parser.add_subparsers(dest="command", parser_class=HintParser)
    for name, meta in MODES.items():
        p = sub.add_parser(name, help=meta["title"])
        _add_common(p)
    p_raw = sub.add_parser("raw", help="Run a custom directive on an entity")
    p_raw.add_argument("--directive", default=None,
                       help="directive prefix (e.g. /solve)")
    _add_common(p_raw)
    p_modes = sub.add_parser("modes", help="List magic modes")
    p_modes.add_argument("--json", action="store_true",
                         help="print JSON output")

    # Fast structured classifier query
    p_classify = sub.add_parser("classify", help="Run fast TypeSafe System One structured classification query")
    p_classify.add_argument("--state", required=True, help="State JSON string or file path")
    p_classify.add_argument("--questions", required=True, help="Questions JSON string or file path")
    p_classify.add_argument("--model", default=None, help="Target model (e.g. typesafe/jev-router, qwen/qwen3.8-omni-flash)")
    p_classify.add_argument("--json", action="store_true", help="Output raw JSON")

    # Fast 1-turn gate evaluator
    p_eval = sub.add_parser("eval-gate", aliases=["2nd-opinion"], help="Fast 1-turn classifier check on an approval prompt/gate with 1-line return")
    p_eval.add_argument("summary", help="Gate summary text or numeric gate ID")
    p_eval.add_argument("--body", default="", help="Detailed prompt or context")
    p_eval.add_argument("--cmd", default="", help="Command being executed")
    p_eval.add_argument("--session", default="", help="Target tmux session name")
    p_eval.add_argument("--model", default=None, help="Target model (default: typesafe/jev-router, or $PIXOS_SYSTEM_ONE_MODEL)")
    p_eval.add_argument("--provider", default="auto", choices=["auto", "openrouter", "local"], help="Evaluator provider backend")
    p_eval.add_argument("--autonomous", action="store_true", help="If approved, inject key automatically via auto send-keys")
    p_eval.add_argument("--json", action="store_true", help="Output JSON format")

    # End-to-end gate supervisor (context extraction + 2nd opinion + arbitration + auto-resolve)
    p_supervise = sub.add_parser("supervise-gate", help="Run end-to-end supervisor on a gate notification")
    p_supervise.add_argument("gate_id", type=int, help="Numeric gate notification ID")
    p_supervise.add_argument("--model", default=None, help="Target model (default: typesafe/jev-router, or $PIXOS_SYSTEM_ONE_MODEL)")
    p_supervise.add_argument("--auto", action="store_true", help="Auto-inject keys if approved and arbitration allows")
    p_supervise.add_argument("--json", action="store_true", help="Output JSON format")

    # Autonomous gate watcher daemon
    p_watch = sub.add_parser("watch", help="Continuous background watcher: intercepts terminal gates, evaluates 2nd opinions, and auto-resolves when safe")
    p_watch.add_argument("action", nargs="?", default=None, choices=["status", "start", "stop", "restart"], help="systemd service control (omit to run in foreground)")
    p_watch.add_argument("--interval", type=float, default=2.0, help="poll interval in seconds")
    p_watch.add_argument("--model", default="qwen/qwen3.8-omni-flash", help="evaluation model")
    p_watch.add_argument("--auto", action="store_true", help="auto-resolve approved gates when arbitration allows")
    p_watch.add_argument("--once", action="store_true", help="execute a single sweep and exit")
    p_watch.add_argument("--json", action="store_true", help="output JSON format")

    # Pattern A Speculative Prompt Synthesis CLI
    p_prompt = sub.add_parser(
        "prompt",
        aliases=["ground", "synthesize"],
        help="Pattern A: Speculative Fan-Out + Grounded Synthesis for single-turn responses"
    )
    p_prompt.add_argument("message", nargs="?", default=None, help="User input or ticket message to evaluate")
    p_prompt.add_argument("--input", "-i", dest="input_msg", default=None, help="Alternative to positional message")
    p_prompt.add_argument("--state", "-s", default=None, help="State JSON string or file path")
    p_prompt.add_argument("--questions", "-q", default=None, help="Questions JSON string or file path")
    p_prompt.add_argument("--classifier", default=None, help="Target classifier model (default: typesafe/jev-router)")
    p_prompt.add_argument("--model", "-m", default=None, help="Target generative LLM (default: qwen/qwen3.8-omni-flash)")
    p_prompt.add_argument("--speculative", action="store_true", help="Enable concurrent speculative fan-out")
    p_prompt.add_argument("--risk-threshold", type=float, default=0.70, help="Quarantine risk threshold (default: 0.70)")
    p_prompt.add_argument("--confidence-threshold", type=float, default=0.75, help="Escalation confidence threshold (default: 0.75)")
    p_prompt.add_argument("--dry-run", action="store_true", help="Classify and build system prompt without calling generative LLM")
    p_prompt.add_argument("--json", action="store_true", help="Output JSON format")

    # Pattern D Hybrid Cascade CLI
    p_cascade = sub.add_parser(
        "cascade",
        aliases=["route-cascade", "hybrid-cascade"],
        help="Pattern D: Hybrid Cascade (Deterministic Classifier -> Adaptive Deliberate Prompt for muse / direct answer)"
    )
    p_cascade.add_argument("request", nargs="?", default="", help="User request, task, or prompt")
    p_cascade.add_argument("--harness", default="auto", choices=["auto", "muse", "agy", "pi", "codex", "claude"], help="Target harness (default: auto)")
    p_cascade.add_argument("--workspace", default=None, help="Workspace directory or repository root")
    p_cascade.add_argument("--classifier", default=None, help="Target classifier model (default: typesafe/jev-router)")
    p_cascade.add_argument("--model", "-m", default=None, help="Target generative LLM (default: qwen/qwen3.8-omni-flash)")
    p_cascade.add_argument("--dry-run", action="store_true", help="Synthesize templates without invoking generative LLM")
    p_cascade.add_argument("--json", action="store_true", help="Output JSON format")

    # Unified Modal Dispatcher CLI
    p_launch = sub.add_parser(
        "launch",
        aliases=["dispatch", "modal-launch"],
        help="Pattern D: Unified Modal Dispatcher (Fuzzel -> Foot Preview -> Tmux Background Spawn)"
    )
    p_launch.add_argument("request", nargs="?", default="", help="Initial goal or task prompt (omit to prompt via Fuzzel)")
    p_launch.add_argument("--harness", default="auto", choices=["auto", "muse", "agy", "pi", "codex", "claude"], help="Target harness (default: auto)")
    p_launch.add_argument("--workspace", default=None, help="Workspace directory or repository root")
    # Pattern B Multi-Turn Agentic Verification CLI
    p_verify = sub.add_parser(
        "verify",
        aliases=["verify-trace", "verify-action", "audit-action"],
        help="Pattern B: Multi-Turn Agentic Verification, Tool-Call Tracing & Scenario Testing"
    )
    p_verify.add_argument("prompt", nargs="?", default="", help="BDD scenario or User Story prompt to evaluate")
    p_verify.add_argument("--task-id", type=int, default=None, help="Evaluate scenarios for existing Task ID")
    p_verify.add_argument("--scenario", action="store_true", help="Explicit scenario verification mode")
    p_verify.add_argument("--nudge", action="store_true", help="Synthesize and dispatch targeted continuation nudge on failure")
    p_verify.add_argument("--pane", default=None, help="Target tmux pane or session to dispatch nudge to")
    p_verify.add_argument("--worktree", default=None, help="Target worktree path for running tests")
    p_verify.add_argument("--trace", "-t", default=None, help="Execution trace JSON string or file path")
    p_verify.add_argument("--tool", default=None, help="Inline tool name (e.g. execute_bash, refund_payment)")
    p_verify.add_argument("--args", "-a", dest="tool_args", default="{}", help="Inline tool arguments JSON string or file path")
    p_verify.add_argument("--task", default="", help="Original user task specification")
    p_verify.add_argument("--classifier", default=None, help="Target classifier model (default: typesafe/jev-router)")
    p_verify.add_argument("--risk-threshold", type=float, default=0.70, help="Risk threshold to block (default: 0.70)")
    p_verify.add_argument("--confidence-threshold", type=float, default=0.75, help="Escalation confidence threshold (default: 0.75)")
    p_verify.add_argument("--auto-gate", action="store_true", help="Register an approval gate in pixos_gate on escalate")
    p_verify.add_argument("--explain", action="store_true", help="Show breakdown of invariants and violations")
    p_verify.add_argument("--json", action="store_true", help="Output JSON format")
    # Context windowing and compaction CLI
    p_context = sub.add_parser("context", help="Transcript context windowing, pre-parsing, and state compaction")
    p_context.add_argument("session", help="Session name or ID to extract and compact")
    p_context.add_argument("--max-turns", type=int, default=4, help="Maximum recent turns to preserve in rolling window")
    p_context.add_argument("--markdown", action="store_true", help="Render as human-readable Markdown summary")
    p_context.add_argument("--json", action="store_true", help="Output raw JSON format")
    p_context.add_argument("--out", metavar="PATH", help="Write output to file")

    # Workflow plugin packs CLI
    p_wf = sub.add_parser(
        "workflow",
        aliases=["wf", "pack"],
        help="Discover, inspect, create, and validate modular workflow plugin packs"
    )
    wf_sub = p_wf.add_subparsers(dest="wf_subcommand", parser_class=HintParser)

    # list
    p_wflist = wf_sub.add_parser("list", help="List discovered workflows across plugin packs")
    p_wflist.add_argument("--target", "-t", choices=["task", "calendar", "note"], default=None, help="Filter by target surface")
    p_wflist.add_argument("--json", action="store_true", help="Output raw JSON format")

    # info
    p_wfinfo = wf_sub.add_parser("info", help="Inspect workflow definition and context")
    p_wfinfo.add_argument("wf_id", help="Workflow ID (e.g. solve, summarize, day-focus)")
    p_wfinfo.add_argument("--json", action="store_true", help="Output raw JSON format")

    # create / new
    p_wfnew = wf_sub.add_parser("create", aliases=["new"], help="Scaffold a new workflow plugin pack")
    p_wfnew.add_argument("pack_id", help="Identifier for new pack (e.g. custom-tools)")
    p_wfnew.add_argument("--name", "-n", default=None, help="Display name for the pack")
    p_wfnew.add_argument("--format", "-f", choices=["json", "yaml"], default="json", help="Pack file format (default: json)")
    p_wfnew.add_argument("--system", action="store_true", help="Install into system workflows dir instead of user config")
    p_wfnew.add_argument("--force", action="store_true", help="Overwrite existing pack file if present")

    # validate
    p_wfval = wf_sub.add_parser("validate", help="Validate schema and syntax of workflow packs")
    p_wfval.add_argument("target_file", nargs="?", default=None, help="Pack file path or pack_id (omit to validate all discovered packs)")

    # import
    p_wfimp = wf_sub.add_parser("import", help="Validate and install a workflow pack file into your user workflows dir")
    p_wfimp.add_argument("pack_file", help="Pack file to import (.toml, .json, .yaml, .yml)")
    p_wfimp.add_argument("--force", action="store_true", help="Overwrite existing pack file if present")

    # paths
    wf_sub.add_parser("paths", help="Show workflow plugin discovery directories")

    # tui
    p_tui = sub.add_parser("tui", help="Launch interactive Unified Solo TUI (Tasks, Notes, Calendar, Hat)")
    p_tui.add_argument("--test", action="store_true", help="Run TUI verification check without opening screen")
    p_tui.add_argument("--wizard", action="store_true", help="Launch classic step-by-step wizard instead of dashboard")

    # tree / trix
    p_tree = sub.add_parser("tree", aliases=["trix"], help="Launch trix: Yazi-style Fleet Tmux Tree & Magic Navigator")

    # schema
    p_schema = sub.add_parser("schema", help="Parse natural language into typed JSON Schema or TypeScript definitions")
    p_schema.add_argument("prompt", nargs="?", default="", help="Natural language prompt describing entities or fields")
    p_schema.add_argument("--name", default="Requirement", help="Type/Entity name for interface or schema")
    p_schema.add_argument("--ts", "--typescript", action="store_true", help="Output TypeScript interface")
    p_schema.add_argument("--list", action="store_true", help="List available registered schemas and plugins")
    p_schema.add_argument("--json", action="store_true", help="Output JSON format")

    # story
    p_story = sub.add_parser("story", help="Parse natural language prompt into User Story & Given/When/Then scenarios")
    p_story.add_argument("prompt", nargs="?", default="", help="User story prompt or scenario description")
    p_story.add_argument("--ts", "--typescript", action="store_true", help="Output TypeScript interface")
    p_story.add_argument("--subtasks", action="store_true", help="Output 1-to-1 task subtasks")
    p_story.add_argument("--agent-prompt", action="store_true", help="Format rich structured agent execution prompt")
    p_story.add_argument("--json", action="store_true", help="Output JSON format")

    return parser


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        if sys.stdin.isatty() and sys.stdout.isatty():
            do_tui()
            return
        build_parser().print_help()
        return
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return
    if args.command in ("workflow", "wf", "pack"):
        do_workflow_cmd(args)
    elif args.command == "tui":
        if getattr(args, "wizard", False):
            do_tui_wizard()
        else:
            try:
                from magic.tui import run_unified_tui
            except ImportError:
                from tui import run_unified_tui
            sys.exit(run_unified_tui(test_mode=getattr(args, "test", False)))
    elif args.command in ("tree", "trix"):
        try:
            from magic.tree_navigator import main as run_tree
        except ImportError:
            from tree_navigator import main as run_tree
        run_tree()
    elif args.command == "modes":
        do_modes(args)
    elif args.command == "classify":
        do_classify(args)
    elif args.command in ("prompt", "ground", "synthesize"):
        do_prompt(args)
    elif args.command in ("cascade", "route-cascade", "hybrid-cascade"):
        do_cascade(args)
    elif args.command in ("launch", "dispatch", "modal-launch"):
        from magic.dispatcher import dispatch_workflow
        dispatch_workflow(raw_prompt=args.request or None, harness=args.harness, workspace=args.workspace)
    elif args.command in ("verify", "verify-trace", "verify-action", "audit-action"):
        do_verify(args)
    elif args.command == "context":
        do_context(args)
    elif args.command in ("eval-gate", "2nd-opinion"):
        do_eval_gate(args)
    elif args.command == "supervise-gate":
        do_supervise_gate(args)
    elif args.command == "watch":
        do_watch(args)
    elif args.command == "schema":
        do_schema_cmd(args)
    elif args.command == "story":
        do_story_cmd(args)
    else:
        do_mode(args)


if __name__ == "__main__":
    main()
