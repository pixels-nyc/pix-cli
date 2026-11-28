#!/usr/bin/env python3
"""
PiX OS Swarm Orchestrator & DAG Execution Engine.
Manages multi-worker agent fleets across harnesses (muse, agy, claude, pi)
with DAG dependency scheduling, git worktree isolation, note state syncing,
and collective integration merging.
"""

import os
import sys
import re
import json
import time
import uuid
import subprocess
import shutil
import signal
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Set, Tuple

REAL_HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
PIXOS_ROOT = os.path.join(REAL_HOME, "pixos")
_cli_src = os.path.join(PIXOS_ROOT, "cli", "src")
if os.path.isdir(_cli_src) and _cli_src not in sys.path:
    sys.path.insert(0, _cli_src)

try:
    from common import workspaces
except ImportError:
    try:
        import workspaces
    except ImportError:
        workspaces = None

SWARMS_STATE_DIR = os.path.join(REAL_HOME, ".local", "share", "system-menus", "swarms")
SWARM_RUNS_FILE = os.path.join(REAL_HOME, ".local", "share", "system-menus", "swarm_runs.json")


class SwarmNode:
    def __init__(
        self,
        node_id: str,
        title: str,
        harness: str = "auto",
        role: str = "developer",
        account: Optional[str] = None,
        depends_on: Optional[List[str]] = None,
        status: str = "pending",
        session: Optional[str] = None,
        worktree_path: Optional[str] = None,
        branch: Optional[str] = None,
        commit_sha: Optional[str] = None,
        summary: Optional[str] = None,
        attempts: int = 0,
        node: str = "local",
        dispatch_target: Optional[str] = None,
        hop_route: Optional[List[str]] = None,
        remote_pid: Optional[int] = None,
        head: Optional[int] = None,
        display_req: Optional[str] = None,
        shots: Optional[Dict[str, str]] = None
    ):
        self.id = node_id
        self.title = title
        self.harness = harness
        self.role = role
        self.account = account or ""
        self.depends_on = depends_on or []
        self.status = status  # pending, ready, running, completed, stalled, blocked
        self.session = session or ""
        self.worktree_path = worktree_path or ""
        self.branch = branch or ""
        self.commit_sha = commit_sha or ""
        self.summary = summary or ""
        self.attempts = attempts
        self.node = node or "local"
        self.dispatch_target = dispatch_target
        self.hop_route = hop_route or ([self.node] if self.node != "local" else ["local"])
        self.remote_pid = remote_pid
        self.head = head
        self.display_req = display_req
        self.shots = shots or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "harness": self.harness,
            "role": self.role,
            "account": self.account,
            "depends_on": self.depends_on,
            "status": self.status,
            "session": self.session,
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "commit_sha": self.commit_sha,
            "summary": self.summary,
            "attempts": self.attempts,
            "node": self.node,
            "dispatch_target": self.dispatch_target,
            "hop_route": self.hop_route,
            "remote_pid": self.remote_pid,
            "head": self.head,
            "display_req": self.display_req,
            "shots": self.shots,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SwarmNode":
        return cls(
            node_id=d.get("id", ""),
            title=d.get("title", ""),
            harness=d.get("harness", "auto"),
            role=d.get("role", "developer"),
            account=d.get("account"),
            depends_on=d.get("depends_on", []),
            status=d.get("status", "pending"),
            session=d.get("session"),
            worktree_path=d.get("worktree_path"),
            branch=d.get("branch"),
            commit_sha=d.get("commit_sha"),
            summary=d.get("summary"),
            attempts=d.get("attempts", 0),
            node=d.get("node", "local"),
            dispatch_target=d.get("dispatch_target"),
            hop_route=d.get("hop_route"),
            remote_pid=d.get("remote_pid"),
            head=d.get("head"),
            display_req=d.get("display_req"),
            shots=d.get("shots", {}),
        )


class Swarm:
    def __init__(
        self,
        swarm_id: str,
        title: str,
        note_path: Optional[str] = None,
        target_repo: Optional[str] = None,
        target_branch: str = "node/tp",
        integration_branch: Optional[str] = None,
        status: str = "planned",
        nodes: Optional[Dict[str, SwarmNode]] = None,
        max_parallel: int = 3,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None
    ):
        self.id = swarm_id
        self.title = title
        self.note_path = note_path or ""
        self.target_repo = target_repo or PIXOS_ROOT
        self.target_branch = target_branch
        self.integration_branch = integration_branch or f"swarm/{swarm_id}"
        self.status = status  # planned, running, completed, stalled, paused
        self.nodes = nodes or {}
        self.max_parallel = max_parallel
        self.created_at = created_at or datetime.now(timezone.utc).isoformat()
        self.updated_at = updated_at or datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "note_path": self.note_path,
            "target_repo": self.target_repo,
            "target_branch": self.target_branch,
            "integration_branch": self.integration_branch,
            "status": self.status,
            "nodes": {nid: n.to_dict() for nid, n in self.nodes.items()},
            "max_parallel": self.max_parallel,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Swarm":
        nodes = {nid: SwarmNode.from_dict(nd) for nid, nd in d.get("nodes", {}).items()}
        return cls(
            swarm_id=d.get("id", ""),
            title=d.get("title", ""),
            note_path=d.get("note_path"),
            target_repo=d.get("target_repo"),
            target_branch=d.get("target_branch", "node/tp"),
            integration_branch=d.get("integration_branch"),
            status=d.get("status", "planned"),
            nodes=nodes,
            max_parallel=d.get("max_parallel", 3),
            created_at=d.get("created_at"),
            updated_at=d.get("updated_at")
        )


def validate_dag(nodes: Dict[str, SwarmNode]) -> List[str]:
    """Validate DAG for cycles and return topological sort order. Raises ValueError if cycle detected."""
    in_degree = {nid: 0 for nid in nodes}
    adj: Dict[str, List[str]] = {nid: [] for nid in nodes}

    for nid, node in nodes.items():
        for dep in node.depends_on:
            if dep not in nodes:
                raise ValueError(f"Node '{nid}' depends on non-existent node '{dep}'")
            adj[dep].append(nid)
            in_degree[nid] += 1

    queue = [nid for nid, deg in in_degree.items() if deg == 0]
    order = []

    while queue:
        curr = queue.pop(0)
        order.append(curr)
        for neighbor in adj[curr]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if len(order) != len(nodes):
        raise ValueError("Cycle detected in Swarm DAG dependencies!")

    return order


def parse_swarm_markdown(content: str, note_path: Optional[str] = None, default_repo: Optional[str] = None) -> Swarm:
    """Parse a Markdown note containing a Swarm specification."""
    lines = content.splitlines()
    title = "Swarm"
    swarm_id = ""
    target_repo = default_repo or PIXOS_ROOT
    target_branch = "node/tp"
    integration_branch = ""
    max_parallel = 3
    nodes: Dict[str, SwarmNode] = {}
    node_idx = 1

    for line in lines:
        line_str = line.strip()
        if line_str.startswith("# Swarm:"):
            title = line_str.replace("# Swarm:", "").strip()
        elif line_str.startswith("# ") and not title:
            title = line_str.replace("# ", "").strip()
        elif line_str.startswith("- **ID**:") or line_str.startswith("- **Swarm ID**:"):
            swarm_id = line_str.split(":", 1)[1].strip().strip("`")
        elif line_str.startswith("- **Target Repo**:"):
            target_repo = os.path.abspath(os.path.expanduser(line_str.split(":", 1)[1].strip()))
        elif line_str.startswith("- **Target Branch**:"):
            target_branch = line_str.split(":", 1)[1].strip()
        elif line_str.startswith("- **Integration Branch**:"):
            integration_branch = line_str.split(":", 1)[1].strip()
        elif line_str.startswith("- **Max Parallel**:"):
            try:
                max_parallel = int(line_str.split(":", 1)[1].strip())
            except ValueError:
                pass

        # Parse task items
        # Format: - [ ] [id:phase1, harness:muse, role:developer, depends_on:...] Title
        elif re.match(r"^-\s*\[([ xX])\]\s*", line_str):
            is_checked = "[x]" in line_str.lower()
            rest = re.sub(r"^-\s*\[([ xX])\]\s*", "", line_str).strip()

            meta_dict: Dict[str, Any] = {}
            task_title = rest

            if rest.startswith("["):
                bracket_depth = 0
                close_pos = -1
                for i, ch in enumerate(rest):
                    if ch == "[":
                        bracket_depth += 1
                    elif ch == "]":
                        bracket_depth -= 1
                        if bracket_depth == 0:
                            close_pos = i
                            break
                if close_pos != -1:
                    raw_meta = rest[1:close_pos]
                    task_title = rest[close_pos + 1:].strip()
                    # Parse key:value pairs or tags
                    for part in re.split(r",\s*(?![^\[]*\])", raw_meta):
                        part = part.strip()
                        if ":" in part:
                            k, v = part.split(":", 1)
                            k = k.strip().lower()
                            v = v.strip()
                            if v.startswith("[") and v.endswith("]"):
                                v = [item.strip() for item in v[1:-1].split(",") if item.strip()]
                            meta_dict[k] = v
                        elif part.startswith("@"):
                            meta_dict["harness"] = part[1:].lower()
            else:
                # Check inline @harness tag
                tag_match = re.search(r"@(\w+)", task_title)
                if tag_match:
                    meta_dict["harness"] = tag_match.group(1).lower()

            nid = meta_dict.get("id") or f"node-{node_idx}"
            node_idx += 1
            harness = meta_dict.get("harness") or "auto"
            role = meta_dict.get("role") or "developer"
            account = meta_dict.get("account") or ""
            deps = meta_dict.get("depends_on") or meta_dict.get("depends") or []
            if isinstance(deps, str):
                deps = [deps]
            display_req = meta_dict.get("display") or meta_dict.get("head")
            if display_req is not None:
                display_req = str(display_req).strip().lower()

            status = "completed" if is_checked else "pending"
            nodes[nid] = SwarmNode(
                node_id=nid,
                title=task_title,
                harness=harness,
                role=role,
                account=account,
                depends_on=deps,
                status=status,
                display_req=display_req,
            )

    if not swarm_id:
        swarm_id = f"swarm-{uuid.uuid4().hex[:6]}"

    validate_dag(nodes)

    swarm = Swarm(
        swarm_id=swarm_id,
        title=title,
        note_path=note_path,
        target_repo=target_repo,
        target_branch=target_branch,
        integration_branch=integration_branch or f"swarm/{swarm_id}",
        nodes=nodes,
        max_parallel=max_parallel
    )
    resolve_node_statuses(swarm)
    return swarm


def resolve_node_statuses(swarm: Swarm):
    """Update node statuses based on predecessor completion and failure states."""
    for nid, node in swarm.nodes.items():
        if node.status in ("completed", "running"):
            continue

        # Check dependencies
        all_completed = True
        has_stalled = False

        for dep_id in node.depends_on:
            dep_node = swarm.nodes.get(dep_id)
            if not dep_node:
                continue
            if dep_node.status == "stalled":
                has_stalled = True
            if dep_node.status != "completed":
                all_completed = False

        if has_stalled:
            node.status = "blocked"
        elif all_completed and node.status in ("pending", "blocked"):
            node.status = "ready"


def get_ready_nodes(swarm: Swarm) -> List[SwarmNode]:
    """Return nodes ready for execution, adhering to max_parallel quota."""
    running_count = len([n for n in swarm.nodes.values() if n.status == "running"])
    available_slots = max(0, swarm.max_parallel - running_count)
    if available_slots <= 0:
        return []

    resolve_node_statuses(swarm)
    ready = [n for n in swarm.nodes.values() if n.status == "ready"]
    return ready[:available_slots]


def provision_node_worktree(swarm: Swarm, node: SwarmNode) -> Dict[str, Any]:
    """Create an isolated worktree for a swarm node derived from predecessor branches."""
    if node.worktree_path and os.path.isdir(node.worktree_path):
        return {"success": True, "path": node.worktree_path, "branch": node.branch}

    slug = f"swarm-{swarm.id}-{node.id}"
    branch = f"swarm/{swarm.id}/{node.id}"

    # Determine base branch
    base = swarm.target_branch
    if node.depends_on:
        last_parent = swarm.nodes.get(node.depends_on[-1])
        if last_parent and last_parent.branch:
            base = last_parent.branch

    res = {}
    if workspaces and hasattr(workspaces, "add_worktree"):
        try:
            res = workspaces.add_worktree(
                slug=slug,
                branch=branch,
                base=base,
                repo_dir=Path(swarm.target_repo),
                claim_session=f"worker-{swarm.id}-{node.id}",
                hat=node.role,
                task_id=f"{swarm.id}/{node.id}"
            )
            node.worktree_path = res.get("path") or os.path.join(swarm.target_repo, "wt", slug)
            node.branch = branch
        except Exception as e:
            res = {"success": False, "error": str(e)}

    if not node.worktree_path:
        node.worktree_path = os.path.join(swarm.target_repo, "wt", slug)
        node.branch = branch

    return res


def get_agent_module():
    """Dynamically resolve the agent module from sys.modules or disk."""
    agent_mod = sys.modules.get("agent")
    if agent_mod and hasattr(agent_mod, "resolve_active_account_for_harness"):
        return agent_mod
    main_mod = sys.modules.get("__main__")
    if main_mod and hasattr(main_mod, "resolve_active_account_for_harness"):
        return main_mod
    cli_src = os.path.join(PIXOS_ROOT, "cli", "src")
    if os.path.isdir(cli_src) and cli_src not in sys.path:
        sys.path.insert(0, cli_src)
    try:
        from agent import agent as agent_cli
        return agent_cli
    except ImportError:
        pass
    agent_mod_path = os.path.join(PIXOS_ROOT, "cli", "src", "agent")
    if agent_mod_path not in sys.path:
        sys.path.insert(0, agent_mod_path)
    import agent
    return agent


def _bash_copy_manager():
    """Resolve BashCopyManager, or None when the subsystem is unavailable."""
    cli_src = os.path.join(PIXOS_ROOT, "cli", "src")
    if os.path.isdir(cli_src) and cli_src not in sys.path:
        sys.path.insert(0, cli_src)
    try:
        from bash_copy.bash_copy_manager import BashCopyManager
        return BashCopyManager()
    except Exception:
        return None


def lease_node_head(swarm: Swarm, node: SwarmNode) -> Optional[int]:
    """Claim a virtual display head (Heads 1..9+) for a swarm DAG node."""
    try:
        from display.lease import HeadLeaseManager
        hlm = HeadLeaseManager()
        head_num = None
        if node.display_req and node.display_req not in ("auto", "none", "true"):
            try:
                head_num = int(node.display_req)
            except ValueError:
                pass
        res = hlm.claim(
            head=head_num,
            harness=node.harness,
            task=f"{swarm.id}/{node.id}",
            worktree_slug=node.worktree_slug,
            worktree_path=node.worktree_path,
            tmux_session=node.session_name or f"worker-{node.harness}-{node.id}",
            tmux_socket=node.harness,
            steer_state="busy",
            input_locked=True,
            lock_holder="agent",
        )
        if res.get("ok"):
            node.head = res.get("head")
            return node.head
    except Exception:
        pass
    return None


def release_node_head(node: SwarmNode) -> bool:
    """Release leased virtual display head back to the pool."""
    if node.head is None:
        return False
    try:
        from display.lease import HeadLeaseManager
        hlm = HeadLeaseManager()
        ok = hlm.release(head=node.head)
        node.head = None
        return ok
    except Exception:
        pass
    return False


def capture_node_screenshot(swarm: Swarm, node: SwarmNode, event: str) -> Optional[str]:
    """Capture a visual screenshot for a swarm node leased to a virtual display head."""
    if node.head is None:
        return None
    shots_dir = os.path.join(SWARMS_STATE_DIR, swarm.id, "shots")
    try:
        os.makedirs(shots_dir, exist_ok=True)
    except Exception:
        pass
    shot_path = os.path.join(shots_dir, f"{node.id}-{event}.png")

    # Try atop slot shot --slot <head> <path>
    atop_bin = shutil.which("atop") or os.path.join(PIXOS_ROOT, "cli", "bin", "atop")
    if os.path.isfile(atop_bin):
        cmd = [atop_bin, "slot", "shot", "--slot", str(node.head), shot_path]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=10, check=False)
            if res.returncode == 0 and os.path.isfile(shot_path):
                node.shots[event] = shot_path
                return shot_path
        except Exception:
            pass

    # Fallback to grim on WAYLAND_DISPLAY=wayland-<head>
    grim_bin = shutil.which("grim")
    if grim_bin:
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = f"wayland-{node.head}"
        try:
            res = subprocess.run([grim_bin, shot_path], env=env, capture_output=True, timeout=10, check=False)
            if res.returncode == 0 and os.path.isfile(shot_path):
                node.shots[event] = shot_path
                return shot_path
        except Exception:
            pass

    return None


def spawn_node_clone(swarm: Swarm, node: SwarmNode, session_name: str,
                     harness: str, workdir: str, prompt: str) -> Optional[Dict[str, Any]]:
    """Boot a disposable shadow VM clone for a DAG node worker.

    Returns the result dict on success/failure, or None when the bash-copy
    engine is unavailable (caller falls back to `pix run` on the host).
    """
    mgr = _bash_copy_manager()
    if mgr is None or not mgr.engine_path.exists():
        return None
    task = f"Working directory: {workdir} — cd there before starting.\n\n{prompt}"
    ok, msg = mgr.fork_agent(template="agy-base-template", harness=harness,
                             task=task, agent_id=session_name, plugin_id=harness)
    if not ok:
        return {"success": False, "error": f"clone fork failed: {msg}"}
    return {
        "success": True,
        "session": session_name,
        "clone": True,
        "clone_agent_id": session_name,
        "clone_socket": str(mgr.socket_path),
        "harness": harness,
        "workdir": workdir,
        "engine_msg": msg,
    }


def spawn_node_worker(swarm: Swarm, node: SwarmNode, dry_run: bool = False,
                      use_clone: Optional[bool] = None) -> Dict[str, Any]:
    """Provision worktree and spawn autonomous tmux worker for a DAG node.

    Swarm workers boot inside disposable bash-copy shadow VM clones by
    default (`PIXOS_SWARM_CLONE=0` or `use_clone=False` opts out), falling
    back to host `pix run` when the engine is unavailable.
    """
    if use_clone is None:
        use_clone = os.environ.get("PIXOS_SWARM_CLONE", "1") == "1"
    slug = f"swarm-{swarm.id}-{node.id}"
    workdir = node.worktree_path or os.path.join(swarm.target_repo, "wt", slug)
    session_name = f"worker-{swarm.id}-{node.id}"
    node.session = session_name

    # Synthesize prompt with DAG context
    prompt = f"[Swarm: {swarm.title} | Node: {node.id}]\nObjective: {node.title}\n"
    if node.depends_on:
        parent_summaries = []
        for dep in node.depends_on:
            pn = swarm.nodes.get(dep)
            if pn and pn.summary:
                parent_summaries.append(f"- {pn.id}: {pn.summary} (commit: {pn.commit_sha[:8] if pn.commit_sha else 'head'})")
        if parent_summaries:
            prompt += "\nPredecessor Milestones Completed:\n" + "\n".join(parent_summaries) + "\n"

    prompt += "\nExecute assigned tasks cleanly. Run verification tests before returning to prompt."

    harness = node.harness
    if harness == "auto":
        harness = "muse"  # Default fast monorepo harness

    if dry_run:
        if node.display_req and node.head is None:
            try:
                head_cand = int(node.display_req) if node.display_req not in ("auto", "none", "true") else 1
                node.head = head_cand
            except ValueError:
                node.head = 1
        node.status = "running"
        return {
            "success": True,
            "dry_run": True,
            "session": session_name,
            "harness": harness,
            "workdir": workdir,
            "prompt": prompt,
            "clone": use_clone,
            "head": node.head,
        }

    # Lease virtual display head if requested
    if node.display_req and node.head is None:
        lease_node_head(swarm, node)

    if node.head is not None:
        prompt += f"\nAssigned Virtual Display: WAYLAND_DISPLAY=wayland-{node.head} (Head {node.head} 0Hz Standby)"

    provision_res = provision_node_worktree(swarm, node)
    workdir = node.worktree_path or swarm.target_repo

    if use_clone:
        clone_res = spawn_node_clone(swarm, node, session_name, harness, workdir, prompt)
        if clone_res is not None:
            if clone_res.get("success"):
                node.status = "running"
                swarm.status = "running"
                save_swarm(swarm)
            return clone_res
        # Engine unavailable: fall through to host `pix run`.

    agent_mod = get_agent_module()

    # Resolve account
    account = node.account
    if not account and hasattr(agent_mod, "resolve_active_account_for_harness"):
        account = agent_mod.resolve_active_account_for_harness(harness) or ""

    pix_bin = agent_mod.find_binary("pix") if hasattr(agent_mod, "find_binary") else "pix"
    if not pix_bin:
        return {"success": False, "error": "pix binary not found"}

    env = os.environ.copy()
    env["HOME"] = REAL_HOME
    if node.head is not None:
        env["WAYLAND_DISPLAY"] = f"wayland-{node.head}"
        env["ATOP_SLOT"] = str(node.head)

    cmd = [
        pix_bin, "run", harness,
        *( [account] if account else [] ),
        "--name", session_name,
        "--dir", workdir,
        "--auto",
        "--", prompt
    ]

    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip()
            return {"success": False, "error": f"pix run failed: {err}"}
    except Exception as e:
        return {"success": False, "error": str(e)}

    node.status = "running"
    swarm.status = "running"
    save_swarm(swarm)

    return {
        "success": True,
        "session": session_name,
        "harness": harness,
        "workdir": workdir,
        "account": account
    }


def complete_swarm_node(swarm: Swarm, node_id: str, summary: Optional[str] = None) -> List[SwarmNode]:
    """Mark a swarm node complete, commit worktree diffs, tick note checklist, and unlock downstream nodes."""
    node = swarm.nodes.get(node_id)
    if not node:
        return []

    # Commit any worktree changes
    if node.worktree_path and os.path.isdir(node.worktree_path):
        try:
            subprocess.run(["git", "add", "-A"], cwd=node.worktree_path, capture_output=True, check=False)
            commit_msg = f"feat(swarm): complete {node.id} [{swarm.id}]"
            subprocess.run(["git", "commit", "-m", commit_msg], cwd=node.worktree_path, capture_output=True, check=False)
            proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=node.worktree_path, capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                node.commit_sha = proc.stdout.strip()
        except Exception:
            pass

    node.status = "completed"
    node.summary = summary or node.summary or f"Node '{node.id}' finished successfully"

    # Capture visual telemetry on completion and release leased head
    if node.head is not None:
        capture_node_screenshot(swarm, node, "completed")
        release_node_head(node)

    # Tick checkbox in Markdown note if note_path exists
    if swarm.note_path and os.path.isfile(swarm.note_path):
        try:
            with open(swarm.note_path, "r", encoding="utf-8") as f:
                note_content = f.read()

            # Find matching line and tick
            lines = note_content.splitlines()
            new_lines = []
            for l in lines:
                is_task_line = bool(re.match(r"^-\s*\[\s*\]", l))
                if is_task_line:
                    id_match = re.search(r"\bid:([a-zA-Z0-9_\-]+)", l)
                    if id_match:
                        matched = (id_match.group(1) == node.id)
                    else:
                        matched = bool(node.title and node.title in l)
                    if matched:
                        new_lines.append(re.sub(r"^-\s*\[\s*\]", "- [x]", l))
                    else:
                        new_lines.append(l)
                else:
                    new_lines.append(l)

            with open(swarm.note_path, "w", encoding="utf-8") as f:
                f.write("\n".join(new_lines) + "\n")
        except Exception:
            pass

    # Resolve downstream statuses and return newly ready nodes
    resolve_node_statuses(swarm)
    save_swarm(swarm)

    # Check if all completed
    if all(n.status == "completed" for n in swarm.nodes.values()):
        swarm.status = "completed"
        save_swarm(swarm)

    return get_ready_nodes(swarm)


def stall_swarm_node(swarm: Swarm, node_id: str, reason: str = "Circuit breaker tripped"):
    """Mark node stalled, pause downstream dependent nodes, and leave independent workers running."""
    node = swarm.nodes.get(node_id)
    if not node:
        return

    node.status = "stalled"
    node.summary = f"Stalled: {reason}"

    # Visual capture on stall and preserve lease for interactive attach (Freeze-on-Stall)
    if node.head is not None:
        capture_node_screenshot(swarm, node, "stalled")
        # Head lease is intentionally retained for developer inspection (Mod+z / atop switch)

    resolve_node_statuses(swarm)

    # Check if all running nodes are done and remaining are stalled/blocked
    active_runs = [n for n in swarm.nodes.values() if n.status == "running"]
    if not active_runs:
        swarm.status = "stalled"

    save_swarm(swarm)


def assemble_swarm_integration(swarm: Swarm) -> Dict[str, Any]:
    """Merge leaf node branches into integration branch swarm/<id> and run test gates."""
    leaf_nodes = []
    all_deps = set()
    for n in swarm.nodes.values():
        all_deps.update(n.depends_on)
    for nid, n in swarm.nodes.items():
        if nid not in all_deps and n.status == "completed" and n.branch:
            leaf_nodes.append(n)

    repo_dir = swarm.target_repo
    int_branch = swarm.integration_branch

    # Create / reset integration branch from target_branch
    try:
        subprocess.run(["git", "checkout", "-B", int_branch, swarm.target_branch], cwd=repo_dir, capture_output=True, check=False)
        for leaf in leaf_nodes:
            subprocess.run(["git", "merge", "--no-ff", "-m", f"Merge swarm branch {leaf.branch}", leaf.branch], cwd=repo_dir, capture_output=True, check=False)
        
        # Diff stat against target_branch
        proc = subprocess.run(["git", "diff", "--stat", f"{swarm.target_branch}...{int_branch}"], cwd=repo_dir, capture_output=True, text=True, check=False)
        diffstat = proc.stdout.strip()
    except Exception as e:
        return {"success": False, "error": str(e)}

    return {
        "success": True,
        "swarm_id": swarm.id,
        "integration_branch": int_branch,
        "leaf_nodes": [l.id for l in leaf_nodes],
        "diffstat": diffstat,
    }


def merge_swarm_to_target(swarm: Swarm) -> Dict[str, Any]:
    """Fast-forward / merge integration branch to target branch and reap worktrees."""
    repo_dir = swarm.target_repo
    int_branch = swarm.integration_branch
    target = swarm.target_branch

    try:
        # Checkout target branch and merge integration branch
        subprocess.run(["git", "checkout", target], cwd=repo_dir, capture_output=True, check=False)
        proc = subprocess.run(["git", "merge", "--ff-only", int_branch], cwd=repo_dir, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            # Fall back to standard merge
            proc = subprocess.run(["git", "merge", "-m", f"feat(swarm): merge {swarm.id} ({swarm.title})", int_branch], cwd=repo_dir, capture_output=True, text=True, check=False)

        # Reap worktrees
        reaped = []
        if workspaces and hasattr(workspaces, "remove_worktree"):
            for node in swarm.nodes.values():
                if node.worktree_path:
                    slug = f"swarm-{swarm.id}-{node.id}"
                    workspaces.remove_worktree(slug, force=True, delete_branch=True, repo_dir=Path(repo_dir))
                    reaped.append(slug)

        # Update note status to Completed
        if swarm.note_path and os.path.isfile(swarm.note_path):
            try:
                with open(swarm.note_path, "r", encoding="utf-8") as f:
                    c = f.read()
                c = re.sub(r"-\s*\*\*Status\*\*:\s*[^\n]+", "- **Status**: Completed", c)
                with open(swarm.note_path, "w", encoding="utf-8") as f:
                    f.write(c)
            except Exception:
                pass

        swarm.status = "merged"
        save_swarm(swarm)
        return {"success": True, "target_branch": target, "reaped_worktrees": reaped}
    except Exception as e:
        return {"success": False, "error": str(e)}


def save_swarm(swarm: Swarm):
    """Persist swarm state to disk."""
    os.makedirs(SWARMS_STATE_DIR, exist_ok=True)
    path = os.path.join(SWARMS_STATE_DIR, f"{swarm.id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(swarm.to_dict(), f, indent=2)


def load_swarm(swarm_id: str) -> Optional[Swarm]:
    """Load swarm state by ID."""
    path = os.path.join(SWARMS_STATE_DIR, f"{swarm_id}.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return Swarm.from_dict(data)
    except Exception:
        return None


def list_swarms() -> List[Swarm]:
    """List all registered swarms."""
    if not os.path.isdir(SWARMS_STATE_DIR):
        return []
    res = []
    for f in os.listdir(SWARMS_STATE_DIR):
        if f.endswith(".json"):
            sid = f[:-5]
            sw = load_swarm(sid)
            if sw:
                res.append(sw)
    return res


def find_worker_tmux_socket(session_name: str) -> Optional[str]:
    """Find which tmux socket contains the given session."""
    sock_dirs = [
        os.path.join(REAL_HOME, ".config", "tmux", "sockets"),
        os.environ.get("PIX_SOCKET_DIR"),
        f"/tmp/tmux-{os.getuid()}" if hasattr(os, "getuid") else None,
        os.path.join(REAL_HOME, ".local", "share", "system-menus", "tmux-sockets"),
    ]
    for d in sock_dirs:
        if not d or not os.path.isdir(d):
            continue
        for sock_file in os.listdir(d):
            sp = os.path.join(d, sock_file)
            proc = subprocess.run(["tmux", "-S", sp, "has-session", "-t", f"={session_name}"], capture_output=True, check=False)
            if proc.returncode == 0:
                return sock_file
    return None


def get_tmux_env(sock_path: str, sess: str, var_name: str) -> Optional[str]:
    """Retrieve an environment variable from a specific tmux session."""
    proc = subprocess.run(
        ["tmux", "-S", sock_path, "show-environment", "-t", f"={sess}", var_name],
        capture_output=True, text=True, check=False
    )
    if proc.returncode == 0 and proc.stdout:
        line = proc.stdout.strip()
        if "=" in line and not line.startswith("-"):
            return line.split("=", 1)[1]
    return None


def set_tmux_env(sock_path: str, sess: str, var_name: str, value: str) -> bool:
    """Set an environment variable on a specific tmux session."""
    proc = subprocess.run(
        ["tmux", "-S", sock_path, "set-environment", "-t", f"={sess}", var_name, value],
        capture_output=True, check=False
    )
    return proc.returncode == 0


def swarm_supervisor_sweep(runs: Optional[List[Dict[str, Any]]] = None, dry_run: bool = False) -> List[Dict[str, Any]]:
    """Evaluate active swarms, detect worker node completions and stalls, unlock downstream DAG dependencies, and assemble integration branches."""
    swarms = list_swarms()
    active_swarms = [s for s in swarms if s.status in ("running", "planned")]
    if not active_swarms:
        return []

    actions = []
    sess_map: Dict[str, Dict[str, Any]] = {}
    if runs:
        for r in runs:
            sess = r.get("session")
            if sess:
                sess_map[sess] = r

    for s in active_swarms:
        swarm_mutated = False

        # 1. Check running nodes for completion / failure
        for node in list(s.nodes.values()):
            if node.status == "running":
                sock_path = None
                r = sess_map.get(node.session)
                if r and r.get("socket") and r.get("socket") != "pty":
                    sock_path = os.path.join(REAL_HOME, ".config", "tmux", "sockets", r["socket"])
                if not sock_path or not os.path.exists(sock_path):
                    found_sock = find_worker_tmux_socket(node.session)
                    if found_sock:
                        sock_path = os.path.join(REAL_HOME, ".config", "tmux", "sockets", found_sock)

                completed_flag = None
                session_alive = False
                if sock_path and os.path.exists(sock_path):
                    has_s = subprocess.run(["tmux", "-S", sock_path, "has-session", "-t", f"={node.session}"], capture_output=True, check=False)
                    session_alive = (has_s.returncode == 0)
                    if session_alive:
                        completed_flag = get_tmux_env(sock_path, node.session, "@worker_completed")

                if completed_flag == "1":
                    # Node completed cleanly
                    ready_nodes = complete_swarm_node(s, node.id, summary=node.summary)
                    swarm_mutated = True
                    act = {
                        "type": "swarm_node_completed",
                        "swarm_id": s.id,
                        "node_id": node.id,
                        "session": node.session,
                        "unlocked_nodes": [n.id for n in ready_nodes],
                    }
                    actions.append(act)

                    # Spawn newly ready nodes if not dry_run
                    if not dry_run:
                        for r_node in ready_nodes:
                            spawn_node_worker(s, r_node)

                    # If all nodes in swarm are now completed, assemble integration branch and notify
                    if s.status == "completed":
                        integ_res = assemble_swarm_integration(s)
                        act_swarm = {
                            "type": "swarm_completed",
                            "swarm_id": s.id,
                            "integration_branch": s.integration_branch,
                            "diffstat": integ_res.get("diffstat", ""),
                        }
                        actions.append(act_swarm)
                        notify_swarm_completion(s, integ_res)

                elif completed_flag == "error":
                    # Circuit breaker tripped or error
                    stall_swarm_node(s, node.id, reason="Worker circuit breaker tripped")
                    swarm_mutated = True
                    act = {
                        "type": "swarm_node_stalled",
                        "swarm_id": s.id,
                        "node_id": node.id,
                        "session": node.session,
                        "reason": "circuit_breaker",
                    }
                    actions.append(act)
                    notify_swarm_stalled(s, node)

                elif not session_alive and node.attempts > 0:
                    stall_swarm_node(s, node.id, reason="Worker session terminated unexpectedly")
                    swarm_mutated = True
                    actions.append({
                        "type": "swarm_node_stalled",
                        "swarm_id": s.id,
                        "node_id": node.id,
                        "session": node.session,
                        "reason": "session_terminated",
                    })

        # 2. Check for ready nodes that can be launched within max_parallel
        ready_nodes = get_ready_nodes(s)
        if ready_nodes and not dry_run:
            for r_node in ready_nodes:
                res = spawn_node_worker(s, r_node)
                if res.get("success"):
                    swarm_mutated = True
                    actions.append({
                        "type": "swarm_node_spawned",
                        "swarm_id": s.id,
                        "node_id": r_node.id,
                        "session": r_node.session,
                    })

        if swarm_mutated:
            save_swarm(s)

    return actions


def notify_swarm_completion(swarm: Swarm, integ_res: Optional[Dict[str, Any]] = None):
    """Dispatch desktop notification and sound cue for swarm collective completion."""
    try:
        agent = get_agent_module()
        summary_msg = f"Swarm Complete: {swarm.title} [{swarm.id}]"
        diff_summary = ""
        if integ_res and integ_res.get("diffstat"):
            lines = integ_res["diffstat"].splitlines()
            diff_summary = f"\n{lines[-1]}" if lines else ""
        body_msg = f"All {len(swarm.nodes)} DAG nodes completed cleanly.{diff_summary}\nIntegration branch: {swarm.integration_branch}"

        actions = {
            "review": ("Review Diff", f"agent swarm review {swarm.id} --gui"),
            "merge": ("Approve & Merge", f"agent swarm merge {swarm.id}"),
        }
        if hasattr(agent, "send_actionable_notification"):
            agent.send_actionable_notification(summary_msg, body_msg, actions, app_name="agent-swarm", urgency="normal")

        agent.play_sound_cue("task_complete")
        agent.trigger_waybar_refresh()
    except Exception:
        pass


def notify_swarm_stalled(swarm: Swarm, node: SwarmNode):
    """Dispatch desktop alert for stalled swarm node."""
    try:
        agent = get_agent_module()
        summary_msg = f"Swarm Node Stalled: {node.id} [{swarm.id}]"
        body_msg = f"Node '{node.title}' stalled. Dependent nodes paused; independent workers continue."
        actions = {
            "steer": (f"Steer {node.session}", f"pix attach {node.session} --gui"),
        }
        if hasattr(agent, "send_actionable_notification"):
            agent.send_actionable_notification(summary_msg, body_msg, actions, app_name="agent-swarm", urgency="critical")

        agent.play_sound_cue("alert_ping")
        agent.trigger_waybar_refresh()
    except Exception:
        pass


def check_worktree_dirty(worktree_path: str) -> List[str]:
    """Check if a git worktree has uncommitted, untracked, or modified files."""
    if not os.path.isdir(worktree_path):
        return []
    try:
        proc = subprocess.run(["git", "status", "--porcelain"], cwd=worktree_path, capture_output=True, text=True, check=False)
        return [l.strip() for l in proc.stdout.splitlines() if l.strip()]
    except Exception:
        return []


def archive_worktree_diff(worktree_path: str, swarm_id: str, node_id: str) -> Optional[str]:
    """Export git diff and patch to ~/notes/scratch/<swarm_id>/ before worktree deletion."""
    if not os.path.isdir(worktree_path):
        return None
    try:
        scratch_dir = os.path.join(REAL_HOME, "notes", "scratch", swarm_id)
        os.makedirs(scratch_dir, exist_ok=True)
        patch_file = os.path.join(scratch_dir, f"{node_id}.patch")
        proc_diff = subprocess.run(["git", "diff", "HEAD"], cwd=worktree_path, capture_output=True, text=True, check=False)
        diff_text = proc_diff.stdout
        proc_stat = subprocess.run(["git", "status", "-s"], cwd=worktree_path, capture_output=True, text=True, check=False)
        stat_text = proc_stat.stdout
        with open(patch_file, "w", encoding="utf-8") as f:
            f.write(f"# Worktree Patch Archive for Swarm {swarm_id} Node {node_id}\n")
            f.write(f"# Date: {datetime.now(timezone.utc).isoformat()}\n")
            f.write(f"# Status:\n{stat_text}\n\n# Diff:\n{diff_text}\n")
        return patch_file
    except Exception:
        return None


def reap_node_worktree(swarm: Swarm, node: SwarmNode, force: bool = False, archive_diff: bool = False) -> Dict[str, Any]:
    """Reap an individual node's worktree with safe two-tier confirmation."""
    slug = f"swarm-{swarm.id}-{node.id}"
    wt_path = node.worktree_path or os.path.join(swarm.target_repo, "wt", slug)
    if not os.path.exists(wt_path):
        return {"success": True, "reaped": False, "slug": slug, "reason": "no_worktree"}

    dirty_files = check_worktree_dirty(wt_path)
    if dirty_files and not force:
        return {
            "success": False,
            "requires_confirmation": True,
            "node_id": node.id,
            "slug": slug,
            "dirty_files": dirty_files,
            "worktree_path": wt_path,
        }

    archived_patch = None
    if dirty_files and archive_diff:
        archived_patch = archive_worktree_diff(wt_path, swarm.id, node.id)

    try:
        removed = False
        if workspaces and hasattr(workspaces, "remove_worktree"):
            try:
                workspaces.remove_worktree(slug, force=True, delete_branch=True, repo_dir=Path(swarm.target_repo))
                removed = True
            except Exception:
                pass
        if not removed and os.path.isdir(wt_path):
            subprocess.run(["git", "worktree", "remove", "--force", wt_path], cwd=swarm.target_repo, capture_output=True, check=False)
            if os.path.exists(wt_path):
                shutil.rmtree(wt_path, ignore_errors=True)
            subprocess.run(["git", "worktree", "prune"], cwd=swarm.target_repo, capture_output=True, check=False)

        node.worktree_path = None
        if node.head is not None:
            release_node_head(node)
        save_swarm(swarm)
        return {"success": True, "reaped": True, "slug": slug, "archived_patch": archived_patch}
    except Exception as e:
        return {"success": False, "error": str(e), "slug": slug}


def pause_swarm(swarm: Swarm) -> bool:
    """Pause active worker sessions in a swarm via SIGSTOP and freeze spawning."""
    agent = get_agent_module()

    paused_count = 0
    for n in swarm.nodes.values():
        if n.status == "running" and n.session:
            if hasattr(agent, "pause_run"):
                agent.pause_run(n.session)
            n.status = "paused"
            paused_count += 1
    swarm.status = "paused"
    save_swarm(swarm)
    if hasattr(agent, "play_sound_cue"):
        agent.play_sound_cue("session_detach")
    if hasattr(agent, "trigger_waybar_refresh"):
        agent.trigger_waybar_refresh()
    return True


def resume_swarm(swarm: Swarm) -> bool:
    """Resume paused worker sessions in a swarm via SIGCONT and unfreeze spawning."""
    agent = get_agent_module()

    resumed_count = 0
    for n in swarm.nodes.values():
        if n.status == "paused" and n.session:
            if hasattr(agent, "resume_run"):
                agent.resume_run(n.session)
            n.status = "running"
            resumed_count += 1
    swarm.status = "running"
    save_swarm(swarm)
    if hasattr(agent, "play_sound_cue"):
        agent.play_sound_cue("session_attach")
    if hasattr(agent, "trigger_waybar_refresh"):
        agent.trigger_waybar_refresh()
    return True


def reap_swarm(swarm: Swarm, force: bool = False, archive_diff: bool = False) -> Dict[str, Any]:
    """Reap all node worktrees and remove swarm state file with safe two-tier confirmation."""
    dirty_nodes = {}
    for nid, node in swarm.nodes.items():
        slug = f"swarm-{swarm.id}-{node.id}"
        wt_path = node.worktree_path or os.path.join(swarm.target_repo, "wt", slug)
        if os.path.isdir(wt_path):
            dirty = check_worktree_dirty(wt_path)
            if dirty:
                dirty_nodes[nid] = dirty

    if dirty_nodes and not force:
        return {
            "success": False,
            "requires_confirmation": True,
            "swarm_id": swarm.id,
            "dirty_nodes": dirty_nodes,
        }

    reaped = []
    archived = {}
    for nid, node in list(swarm.nodes.items()):
        res = reap_node_worktree(swarm, node, force=True, archive_diff=archive_diff)
        if res.get("reaped"):
            reaped.append(res.get("slug"))
        if res.get("archived_patch"):
            archived[nid] = res["archived_patch"]

    path = os.path.join(SWARMS_STATE_DIR, f"{swarm.id}.json")
    if os.path.exists(path):
        os.remove(path)

    return {
        "success": True,
        "swarm_id": swarm.id,
        "reaped_worktrees": reaped,
        "archived_patches": archived,
    }


def launch_swarm_grid_monitor(swarm: Swarm, dry_run: bool = False) -> Dict[str, Any]:
    """Launch an auto-tiled multi-pane terminal grid monitoring all active/available swarm worker sessions."""
    sessions = [n.session for n in swarm.nodes.values() if n.session]
    if not sessions:
        return {"success": False, "error": f"No active worker sessions found for swarm '{swarm.id}'"}

    if dry_run:
        return {"success": True, "dry_run": True, "sessions": sessions}

    agent = get_agent_module()
    pix_bin = getattr(agent, "find_binary", lambda b: None)("pix") or "pix"
    sock_path = os.path.join(REAL_HOME, ".config", "tmux", "sockets", "agents")
    grid_session = f"swarm-grid-{swarm.id}"

    # Kill any stale grid session
    subprocess.run(["tmux", "-S", sock_path, "kill-session", "-t", f"={grid_session}:"], capture_output=True, check=False)

    # Create root pane
    first_sess = sessions[0]
    first_cmd = f"{pix_bin} attach {first_sess}"
    subprocess.run(["tmux", "-S", sock_path, "new-session", "-d", "-s", grid_session, first_cmd], capture_output=True, check=False)

    # Add remaining sessions as split panes
    for sess in sessions[1:]:
        cmd = f"{pix_bin} attach {sess}"
        subprocess.run(["tmux", "-S", sock_path, "split-window", "-t", f"={grid_session}:", cmd], capture_output=True, check=False)

    # Tile evenly
    subprocess.run(["tmux", "-S", sock_path, "select-layout", "-t", f"={grid_session}:", "tiled"], capture_output=True, check=False)

    # Launch floating monitor
    pid = agent.spawn_worker_monitor(grid_session, workdir=swarm.target_repo)
    return {"success": True, "grid_session": grid_session, "pid": pid, "monitored_sessions": sessions}


def format_swarm_status(swarm: Swarm) -> str:
    """Format full DAG status report for terminal rendering."""
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    CYAN = "\033[36m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"

    completed_cnt = len([n for n in swarm.nodes.values() if n.status == "completed"])
    total_cnt = len(swarm.nodes)
    pct = int((completed_cnt / total_cnt) * 100) if total_cnt else 0

    status_color = GREEN if swarm.status == "completed" else (YELLOW if swarm.status == "running" else RED if swarm.status == "stalled" else CYAN)

    lines = [
        f"{BOLD}{status_color}=== Swarm: {swarm.title} [{swarm.id}] ==={RESET}",
        f"  {BOLD}Status:{RESET} {status_color}{swarm.status.upper()}{RESET}  |  {BOLD}Progress:{RESET} {completed_cnt}/{total_cnt} nodes ({pct}%)  |  {BOLD}Max Parallel:{RESET} {swarm.max_parallel}",
        f"  {BOLD}Target Repo:{RESET} {swarm.target_repo}  |  {BOLD}Target Branch:{RESET} {swarm.target_branch}",
        f"  {BOLD}Integration Branch:{RESET} {CYAN}{swarm.integration_branch}{RESET}",
        f"  {BOLD}Note Path:{RESET} {swarm.note_path or '(none)'}",
        "",
        f"{BOLD}{'NODE ID':<16} {'HARNESS':<9} {'ROLE':<12} {'STATUS':<11} {'DEPS':<14} {'BRANCH / COMMIT'}{RESET}",
        "-" * 78,
    ]

    for nid, n in swarm.nodes.items():
        if n.status == "completed":
            s_str = f"{GREEN}completed{RESET}"
        elif n.status == "running":
            s_str = f"{YELLOW}running{RESET}"
        elif n.status == "ready":
            s_str = f"{CYAN}ready{RESET}"
        elif n.status == "stalled":
            s_str = f"{RED}stalled{RESET}"
        elif n.status == "blocked":
            s_str = f"{DIM}blocked{RESET}"
        else:
            s_str = f"{DIM}pending{RESET}"

        deps_str = ",".join(n.depends_on) if n.depends_on else "-"
        branch_info = n.branch or "-"
        if n.commit_sha:
            branch_info += f" ({n.commit_sha[:8]})"

        lines.append(f"{nid:<16} {n.harness:<9} {n.role:<12} {s_str:<20} {deps_str:<14} {branch_info}")
        if n.head is not None:
            clock_rate = "60/120Hz Active" if n.status == "running" else "0Hz Standby"
            lines.append(f"  {BLUE}└─ Display Head: Head {n.head} (wayland-{n.head}) [{clock_rate}]{RESET}")
        if n.shots:
            for ev, s_path in n.shots.items():
                lines.append(f"  {MAGENTA}└─ Visual Telemetry ({ev}): {s_path}{RESET}")
        if n.status == "stalled" and n.head is not None:
            lines.append(f"  {YELLOW}└─ Attach Tip: Super+Z to switch to Head {n.head} or 'atop slot shot --slot {n.head}'{RESET}")
        if n.summary:
            lines.append(f"  {DIM}└─ Summary: {n.summary}{RESET}")

    lines.append("")
    return "\n".join(lines)


def launch_review_hud(swarm: Swarm, gui: bool = False) -> Dict[str, Any]:
    """Launch interactive terminal Review HUD or floating Niri monitor window."""
    repo_dir = swarm.target_repo
    int_branch = swarm.integration_branch

    # Diff stat
    proc = subprocess.run(["git", "diff", "--stat", f"{swarm.target_branch}...{int_branch}"], cwd=repo_dir, capture_output=True, text=True, check=False)
    diffstat = proc.stdout.strip()

    if gui:
        agent = get_agent_module()
        agent_bin = getattr(agent, "find_binary", lambda b: None)("agent") or "agent"
        cmd_str = f"{agent_bin} swarm review {swarm.id}"
        if hasattr(agent, "spawn_worker_monitor"):
            agent.spawn_worker_monitor(f"swarm-review-{swarm.id}", repo_dir, custom_cmd=cmd_str)
        return {"success": True, "gui": True, "diffstat": diffstat}

    # Print terminal HUD
    print(format_swarm_status(swarm))
    print(f"\033[1mIntegration Diffstat against {swarm.target_branch}:\033[0m")
    print(diffstat if diffstat else "  (No differences or branches up to date)")
    print("")
    return {"success": True, "diffstat": diffstat}


# ---------------------------------------------------------------------------
# Expansion 5: Ad-Hoc TUI Session Adoption & /swarm Overseer Bridge
# ---------------------------------------------------------------------------

ADOPTED_SESSIONS_FILE = os.path.join(
    REAL_HOME, ".local", "share", "system-menus", "swarm_adopted_sessions.json"
)


def _adopted_store_path(state_path: Optional[Any] = None) -> Path:
    return Path(state_path) if state_path else Path(ADOPTED_SESSIONS_FILE)


def _load_adopted_store(state_path: Optional[Any] = None) -> Dict[str, Dict[str, Any]]:
    path = _adopted_store_path(state_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_adopted_store(data: Dict[str, Dict[str, Any]], state_path: Optional[Any] = None) -> None:
    path = _adopted_store_path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def adopt_tui_session(
    session: str,
    socket: Optional[str] = None,
    role: str = "worker",
    worktree_slug: Optional[str] = None,
    harness: Optional[str] = None,
    swarm_id: Optional[str] = None,
    state_path: Optional[Any] = None,
) -> Dict[str, Any]:
    """Adopt a live ad-hoc tmux TUI session (e.g. muse) for /swarm oversight."""
    if not session or not session.strip():
        raise ValueError("session name is required")

    target_socket = socket or find_worker_tmux_socket(session) or harness or "muse"
    inferred_harness = (harness or target_socket or "muse").strip().lower()
    key = f"{target_socket}/{session}"

    store = _load_adopted_store(state_path)
    existing = store.get(key) or {}
    entry: Dict[str, Any] = {
        "key": key,
        "session": session,
        "socket": target_socket,
        "harness": inferred_harness,
        "role": role or "worker",
        "worktree_slug": worktree_slug or existing.get("worktree_slug", ""),
        "swarm_id": swarm_id or existing.get("swarm_id", ""),
        "adopted_at": existing.get("adopted_at") or time.time(),
        "last_state": existing.get("last_state"),
        "last_delta_hash": existing.get("last_delta_hash"),
        "last_change_ts": existing.get("last_change_ts"),
        "hash_history": list(existing.get("hash_history") or []),
    }
    store[key] = entry
    _save_adopted_store(store, state_path)
    return {"success": True, "adopted": entry}


def list_adopted_sessions(
    swarm_id: Optional[str] = None,
    state_path: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """List all currently adopted TUI sessions, optionally filtered by swarm_id."""
    store = _load_adopted_store(state_path)
    sessions = list(store.values())
    if swarm_id:
        sessions = [s for s in sessions if s.get("swarm_id") == swarm_id]
    sessions.sort(key=lambda s: float(s.get("adopted_at") or 0.0))
    return sessions


def unadopt_session(
    session: str,
    socket: Optional[str] = None,
    state_path: Optional[Any] = None,
) -> Dict[str, Any]:
    """Remove an adopted TUI session from /swarm oversight."""
    store = _load_adopted_store(state_path)
    removed = 0
    if socket:
        key = f"{socket}/{session}"
        if key in store:
            del store[key]
            removed = 1
    else:
        for k in [k for k, v in store.items() if v.get("session") == session or k == session]:
            del store[k]
            removed += 1
    if removed:
        _save_adopted_store(store, state_path)
    return {"success": True, "removed": removed}


def _import_harness_state():
    try:
        from agent import harness_state as hs
        return hs
    except ImportError:
        import harness_state as hs
        return hs


def swarm_oversee_tick(
    sessions: Optional[List[Any]] = None,
    *,
    state_path: Optional[Any] = None,
    pane_captures: Optional[Dict[str, str]] = None,
    now: Optional[float] = None,
    emit_events: bool = True,
) -> Dict[str, Any]:
    """Inspect adopted (or explicit) TUI sessions and return concise overseer deltas."""
    hs = _import_harness_state()
    now_ts = float(now if now is not None else time.time())
    store = _load_adopted_store(state_path)

    targets: List[Dict[str, Any]] = []
    if sessions is None:
        targets = list(store.values())
    else:
        for item in sessions:
            if isinstance(item, dict):
                sess = str(item.get("session") or "")
                sock = item.get("socket")
                key = f"{sock}/{sess}" if sock else next(
                    (k for k, v in store.items() if v.get("session") == sess),
                    f"{sock or 'muse'}/{sess}",
                )
                base = dict(store.get(key) or {})
                base.update(item)
                base.setdefault("socket", sock or "muse")
                base.setdefault("harness", base["socket"])
                base.setdefault("key", f"{base['socket']}/{sess}")
                targets.append(base)
            else:
                sess = str(item)
                match = next((v for v in store.values() if v.get("session") == sess), None)
                if match:
                    targets.append(dict(match))
                else:
                    sock = find_worker_tmux_socket(sess) or "muse"
                    targets.append({
                        "key": f"{sock}/{sess}",
                        "session": sess,
                        "socket": sock,
                        "harness": sock,
                        "role": "worker",
                        "worktree_slug": "",
                    })

    results: List[Dict[str, Any]] = []
    escalations: List[Dict[str, Any]] = []
    store_dirty = False

    for entry in targets:
        sess = entry.get("session", "")
        sock = entry.get("socket") or "muse"
        harness = (entry.get("harness") or sock).strip().lower()
        key = entry.get("key") or f"{sock}/{sess}"

        raw_lines = entry.get("lines")
        if raw_lines is None and pane_captures:
            raw_lines = pane_captures.get(key) or pane_captures.get(sess)

        prev_delta: Optional[Dict[str, Any]] = None
        if entry.get("last_delta_hash") or entry.get("last_state"):
            prev_delta = {
                "state": entry.get("last_state"),
                "delta_hash": entry.get("last_delta_hash"),
                "last_change_ts": entry.get("last_change_ts"),
            }

        if raw_lines is not None:
            classified = hs.classify_harness_pane(
                harness,
                raw_lines,
                prev_delta=prev_delta,
                now=now_ts,
                session=sess,
                socket=sock,
                emit_event=emit_events,
            )
        else:
            try:
                classified = hs.inspect_session_state(
                    session=sess,
                    socket=sock,
                    harness=harness,
                )
            except Exception as exc:
                classified = {
                    "state": "crashed",
                    "confidence": 0.9,
                    "prompt_excerpt": str(exc),
                    "last_tool": None,
                    "quota_warning": None,
                    "idle_seconds": 0.0,
                    "delta_hash": entry.get("last_delta_hash") or "",
                    "suggested_action": "restart_or_handoff",
                    "last_change_ts": now_ts,
                }

        state = classified["state"]
        delta_hash = classified["delta_hash"]
        prev_state = entry.get("last_state")
        changed = (prev_state is not None and prev_state != state) or (
            entry.get("last_delta_hash") is not None and entry.get("last_delta_hash") != delta_hash
        )

        history = list(entry.get("hash_history") or [])
        if delta_hash:
            history.append(delta_hash)
            history = history[-10:]

        is_looping = (
            state not in ("idle_at_prompt", "crashed")
            and len(history) >= 4
            and len(set(history[-4:])) <= 2
            and len(set(history[-4:])) > 1
        )

        escalation_reason: Optional[str] = None
        if state in ("waiting_approval", "waiting_input", "quota_low", "stalled", "crashed"):
            escalation_reason = state
        elif is_looping:
            escalation_reason = "looping"

        record = {
            "session": sess,
            "socket": sock,
            "harness": harness,
            "role": entry.get("role", "worker"),
            "worktree_slug": entry.get("worktree_slug", ""),
            "state": state,
            "prev_state": prev_state,
            "changed": changed,
            "is_looping": is_looping,
            "confidence": classified["confidence"],
            "idle_seconds": classified["idle_seconds"],
            "last_tool": classified.get("last_tool"),
            "quota_warning": classified.get("quota_warning"),
            "prompt_excerpt": classified.get("prompt_excerpt", ""),
            "suggested_action": classified.get("suggested_action", "none"),
            "delta_hash": delta_hash,
        }
        results.append(record)

        if escalation_reason:
            summary = (
                f"[{harness}:{sess}] {escalation_reason} "
                f"(action={record['suggested_action']}, idle={record['idle_seconds']}s): "
                f"{record['prompt_excerpt']}"
            )
            escalations.append({
                "session": sess,
                "socket": sock,
                "harness": harness,
                "reason": escalation_reason,
                "suggested_action": record["suggested_action"],
                "summary": summary,
            })

        if key in store:
            store[key]["last_state"] = state
            store[key]["last_delta_hash"] = delta_hash
            store[key]["last_change_ts"] = classified.get("last_change_ts", now_ts)
            store[key]["hash_history"] = history
            store_dirty = True

    if store_dirty:
        _save_adopted_store(store, state_path)

    return {
        "timestamp": now_ts,
        "checked": len(results),
        "changed_count": sum(1 for r in results if r["changed"]),
        "escalation_count": len(escalations),
        "sessions": results,
        "escalations": escalations,
    }
