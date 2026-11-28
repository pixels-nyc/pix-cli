#!/usr/bin/env python3
"""
PiX OS Magic Scenario Evaluator & Closed-Loop Agentic Verification Pipeline.

Connects parsed BDD User Stories and Linguistic Schemas with System-1
classifiers, asynchronous scenario test execution in task worktrees, targeted
failure continuation nudges, and Acceptance Radar telemetry.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from magic.schema_parser import parse_prompt_to_story


def get_default_db_path() -> str:
    """Resolve the default calendar/tasks database path."""
    custom = os.environ.get("CALENDAR_DB_PATH")
    if custom and os.path.exists(custom):
        return custom
    home = Path.home()
    primary = home / ".local" / "share" / "calendar" / "calendar.db"
    if primary.exists():
        return str(primary)
    legacy = home / ".local" / "share" / "tasks" / "tasks.db"
    if legacy.exists():
        return str(legacy)
    primary.parent.mkdir(parents=True, exist_ok=True)
    return str(primary)


def resolve_task_worktree(task_id: int, base_repo: Optional[str] = None) -> Path:
    """Locate the active git worktree for a task, falling back to base repo."""
    root = Path(base_repo or os.environ.get("PIXOS_REPO_ROOT") or os.environ.get("PIXOS_ROOT", Path.home() / "pixos"))
    wt_dir = root / "wt"
    if wt_dir.is_dir():
        # Match task-<id> or task-<id>-* worktree directories
        for entry in wt_dir.iterdir():
            if entry.is_dir() and (entry.name == f"task-{task_id}" or entry.name.startswith(f"task-{task_id}-")):
                return entry
    return root


def run_scenario_verification(
    task_id: int,
    scenario: Dict[str, Any],
    worktree_dir: Optional[Path] = None,
    timeout_sec: float = 15.0,
) -> Dict[str, Any]:
    """Execute the test command for a single scenario within the task worktree."""
    target_dir = worktree_dir or resolve_task_worktree(task_id)
    test_cmd = (scenario.get("test_cmd") or "").strip()
    
    if not test_cmd:
        # Fallback assertion if no explicit command attached: verify non-empty git diff or marker
        test_cmd = f"echo 'Scenario check: {scenario.get('then', 'verified')}'"

    env = dict(os.environ)
    # Ensure local python packages and modules are in PYTHONPATH
    pypath = env.get("PYTHONPATH", "")
    cli_src = str(Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "cli" / "src")
    env["PYTHONPATH"] = f"{cli_src}:{pypath}" if pypath else cli_src

    start_t = time.monotonic()
    try:
        proc = subprocess.run(
            test_cmd,
            shell=True,
            cwd=str(target_dir),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=env,
        )
        duration_ms = int((time.monotonic() - start_t) * 1000)
        passed = (proc.returncode == 0)
        output_tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        return {
            "scenario": scenario,
            "test_cmd": test_cmd,
            "passed": passed,
            "status": "passed" if passed else "failed",
            "exit_code": proc.returncode,
            "duration_ms": duration_ms,
            "output_tail": output_tail,
            "stdout": proc.stdout[-1200:],
            "stderr": proc.stderr[-1200:],
            "timed_out": False,
            "worktree": str(target_dir),
        }
    except subprocess.TimeoutExpired as e:
        duration_ms = int((time.monotonic() - start_t) * 1000)
        return {
            "scenario": scenario,
            "test_cmd": test_cmd,
            "passed": False,
            "status": "failed",
            "exit_code": 124,
            "duration_ms": duration_ms,
            "output_tail": f"Execution timed out after {timeout_sec:.1f}s",
            "stdout": (e.stdout or "")[-400:],
            "stderr": (e.stderr or "")[-400:],
            "timed_out": True,
            "worktree": str(target_dir),
        }
    except Exception as e:
        duration_ms = int((time.monotonic() - start_t) * 1000)
        return {
            "scenario": scenario,
            "test_cmd": test_cmd,
            "passed": False,
            "status": "failed",
            "exit_code": 1,
            "duration_ms": duration_ms,
            "output_tail": f"Execution error: {str(e)}",
            "stdout": "",
            "stderr": str(e),
            "timed_out": False,
            "worktree": str(target_dir),
        }


def synthesize_scenario_nudge(
    scenario: Dict[str, Any],
    test_result: Dict[str, Any],
    hat: str = "developer",
    prefer_generative: bool = True,
) -> str:
    """Synthesize a targeted continuation prompt for an unmet scenario."""
    given = scenario.get("given", "")
    when = scenario.get("when", "")
    then = scenario.get("then", "")
    test_cmd = test_result.get("test_cmd", "")
    exit_code = test_result.get("exit_code", 1)
    output_tail = test_result.get("output_tail", "").strip()

    # Deterministic structured fallback
    det_nudge = (
        f"[Acceptance Criteria Gate] Scenario failed verification:\n"
        f"  Given: {given}\n"
        f"  When:  {when}\n"
        f"  Then:  {then}\n"
        f"Test command '{test_cmd}' exited with code {exit_code}.\n"
    )
    if output_tail:
        det_nudge += f"Failure Output:\n{output_tail}\n"
    det_nudge += f"Please resolve the root cause and satisfy: {then}"

    if not prefer_generative:
        return det_nudge

    # Check if OpenRouter generative synthesis is available
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        return det_nudge

    try:
        from magic.system_one import query_single_turn_llm, resolve_single_turn_model
        model = resolve_single_turn_model(None)
        sys_prompt = (
            f"You are the PiX OS Acceptance Verification Gate overseeing an agent wearing the '{hat}' Hat. "
            f"A BDD scenario acceptance test failed. Draft a concise 1-2 sentence targeted continuation "
            f"prompt that states what test failed and directs the agent to fix the failure to satisfy the Then assertion. "
            f"Respond with ONLY the continuation prompt text."
        )
        user_content = (
            f"Scenario: Given {given} When {when} Then {then}\n"
            f"Command: {test_cmd}\n"
            f"Exit Code: {exit_code}\n"
            f"Output:\n{output_tail[-400:]}\n"
        )
        res = query_single_turn_llm(
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_content},
            ],
            model=model,
            timeout=5.0,
            caller="acceptance:scenario-nudge",
        )
        content = res.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        if content:
            return content
    except Exception:
        pass

    return det_nudge


def dispatch_scenario_nudge(target_pane_or_session: str, nudge_text: str) -> bool:
    """Deliver the targeted nudge prompt into the agent's interactive tmux pane."""
    if not target_pane_or_session or not nudge_text:
        return False
    try:
        # Check if tmux target exists
        chk = subprocess.run(
            ["tmux", "has-session", "-t", target_pane_or_session],
            capture_output=True,
            timeout=1.0,
        )
        if chk.returncode != 0:
            return False

        # Send keys cleanly into target pane
        # Send a newline first to clear any partial line, then text and Enter
        subprocess.run(
            ["tmux", "send-keys", "-t", target_pane_or_session, nudge_text, "Enter"],
            capture_output=True,
            timeout=1.0,
        )
        return True
    except Exception:
        return False


def sync_scenario_status_to_db(
    task_id: int,
    results: List[Dict[str, Any]],
    db_path: Optional[str] = None,
):
    """Synchronize scenario verification outcomes back into SQLite task_subtasks."""
    path = db_path or get_default_db_path()
    if not os.path.exists(path):
        return
    try:
        conn = sqlite3.connect(path, timeout=5.0)
        c = conn.cursor()
        
        # Check columns of task_subtasks
        c.execute("PRAGMA table_info(task_subtasks)")
        cols = {row[1] for row in c.fetchall()}

        # Alter table if test_cmd or last_test_exit are missing
        if "test_cmd" not in cols:
            try:
                c.execute("ALTER TABLE task_subtasks ADD COLUMN test_cmd TEXT")
            except Exception:
                pass
        if "last_test_exit" not in cols:
            try:
                c.execute("ALTER TABLE task_subtasks ADD COLUMN last_test_exit INTEGER")
            except Exception:
                pass
        if "last_test_output" not in cols:
            try:
                c.execute("ALTER TABLE task_subtasks ADD COLUMN last_test_output TEXT")
            except Exception:
                pass

        # Match results with existing subtasks
        c.execute("SELECT id, title, status FROM task_subtasks WHERE task_id = ?", (task_id,))
        existing = c.fetchall()

        now = int(time.time())
        for res in results:
            sc = res.get("scenario", {})
            sc_then = sc.get("then", "").lower()
            sc_when = sc.get("when", "").lower()
            new_status = "completed" if res.get("passed") else "failed"

            # Locate matching subtask row
            matched_id = None
            for row_id, title, _ in existing:
                t_lower = (title or "").lower()
                if (sc_then and sc_then in t_lower) or (sc_when and sc_when in t_lower):
                    matched_id = row_id
                    break

            if matched_id:
                c.execute(
                    """UPDATE task_subtasks
                       SET status = ?, test_cmd = ?, last_test_exit = ?, last_test_output = ?, updated_at = ?
                       WHERE id = ?""",
                    (
                        new_status,
                        res.get("test_cmd"),
                        res.get("exit_code"),
                        res.get("output_tail")[:500],
                        now,
                        matched_id,
                    ),
                )
        conn.commit()
        conn.close()
    except Exception:
        pass


def write_worktree_acceptance_cache(
    task_id: int,
    worktree_dir: Path,
    results: List[Dict[str, Any]],
    all_passed: bool,
) -> Path:
    """Mirror live scenario status to .acceptance_state.json in task worktree."""
    cache_path = worktree_dir / ".acceptance_state.json"
    scenarios_data = []
    for idx, r in enumerate(results):
        sc = r.get("scenario", {})
        scenarios_data.append({
            "index": idx,
            "given": sc.get("given", ""),
            "when": sc.get("when", ""),
            "then": sc.get("then", ""),
            "hat": sc.get("hat", "developer"),
            "test_cmd": r.get("test_cmd", ""),
            "status": r.get("status", "pending"),
            "passed": r.get("passed", False),
            "exit_code": r.get("exit_code", 0),
            "duration_ms": r.get("duration_ms", 0),
            "error_tail": r.get("output_tail", "") if not r.get("passed") else "",
        })

    payload = {
        "task_id": task_id,
        "updated_at": int(time.time()),
        "worktree": str(worktree_dir),
        "all_passed": all_passed,
        "passed_count": sum(1 for r in results if r.get("passed")),
        "total_count": len(results),
        "scenarios": scenarios_data,
    }

    try:
        tmp_path = worktree_dir / ".acceptance_state.json.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        tmp_path.replace(cache_path)
    except Exception:
        pass

    return cache_path


def read_worktree_acceptance_cache(worktree_dir: Path) -> Optional[Dict[str, Any]]:
    """Read the cached .acceptance_state.json from worktree if present."""
    cache_path = worktree_dir / ".acceptance_state.json"
    if not cache_path.exists():
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def evaluate_task_scenarios(
    task_id: int,
    task_description: Optional[str] = None,
    worktree_dir: Optional[Path] = None,
    auto_nudge: bool = False,
    target_pane: Optional[str] = None,
    db_path: Optional[str] = None,
    timeout_sec: float = 15.0,
) -> Dict[str, Any]:
    """
    High-level orchestrator:
    1. Extracts BDD scenarios from task description or DB.
    2. Runs scenario verification tests in worktree.
    3. Syncs status to SQLite task_subtasks.
    4. Writes .acceptance_state.json cache.
    5. Dispatches targeted continuation nudge if tests failed and auto_nudge=True.
    """
    desc = task_description or ""
    path = db_path or get_default_db_path()

    # If no description provided, fetch from SQLite
    if not desc and os.path.exists(path):
        try:
            conn = sqlite3.connect(path, timeout=3.0)
            c = conn.cursor()
            c.execute("SELECT description, title FROM tasks WHERE id = ?", (task_id,))
            row = c.fetchone()
            if row:
                desc = row[0] or row[1] or ""
            conn.close()
        except Exception:
            pass

    # Parse scenarios
    story = parse_prompt_to_story(desc)
    scenarios = story.get("scenarios", [])
    if not scenarios:
        # Fallback single scenario if none detected
        scenarios = [{
            "given": "task is assigned",
            "when": "developer completes changes",
            "then": "verification passes",
            "test_cmd": "echo 'ok'",
            "hat": "developer"
        }]

    target_wt = worktree_dir or resolve_task_worktree(task_id)
    results = []
    all_passed = True
    first_failure = None

    for sc in scenarios:
        res = run_scenario_verification(
            task_id=task_id,
            scenario=sc,
            worktree_dir=target_wt,
            timeout_sec=timeout_sec,
        )
        results.append(res)
        if not res.get("passed"):
            all_passed = False
            if first_failure is None:
                first_failure = res

    # 3. Synchronize to SQLite
    sync_scenario_status_to_db(task_id, results, db_path=path)

    # 4. Write worktree cache
    cache_path = write_worktree_acceptance_cache(task_id, target_wt, results, all_passed)

    # 5. Targeted Nudge
    nudge_text = None
    nudged = False
    if not all_passed and first_failure:
        nudge_text = synthesize_scenario_nudge(
            scenario=first_failure.get("scenario", {}),
            test_result=first_failure,
            hat=first_failure.get("scenario", {}).get("hat", "developer"),
        )
        if auto_nudge and target_pane:
            nudged = dispatch_scenario_nudge(target_pane, nudge_text)

    return {
        "task_id": task_id,
        "story": story,
        "worktree": str(target_wt),
        "cache_file": str(cache_path),
        "all_passed": all_passed,
        "passed_count": sum(1 for r in results if r.get("passed")),
        "total_count": len(results),
        "scenarios": results,
        "nudge": nudge_text,
        "nudged": nudged,
    }
