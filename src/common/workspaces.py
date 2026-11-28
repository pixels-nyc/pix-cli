"""
PiX OS per-session git worktree claims (multi-agent collision avoidance).

Parallel agent sessions share one host and often one checkout. Blind
commits then sweep up each other's files. This registry answers "who
is working where" so sessions can coordinate:

  ~/.config/pixos/workspaces.json   ($PIXOS_WORKSPACES_FILE overrides)

Schema:
  {"claims": {"/abs/worktree": {"session": str, "hat": str|None,
             "pid": int, "host": str, "branch": str|None,
             "repo": str, "updated": epoch}}}

Promotion ledger (post-prune attribution, "who landed what"):
  sibling promotions.json next to workspaces.json
  ({"promotions": [{slug, branch, session, hat, task_id,
    target_branch, worktree_sha, target_sha, promoted_at}]})
  newest-first, capped at PROMOTION_LEDGER_MAX.

Consumers: `hat claim|release|sessions|whoami` (also via `pixos hat`),
`pix check` (displays the current checkout's claim).

Identity: explicit --as > $PIXOS_SESSION > $MUSE_SESSION_ID >
`user@host#pid`. Liveness combines same-host pid checks with recency:
a claim is live when its pid is alive or it was touched within
STALE_AFTER_SEC (agents refresh on every claim-aware command, so only
truly abandoned claims go dead and get reaped).
Registry read-modify-write cycles hold an flock.
"""

STALE_AFTER_SEC = 3600

PROMOTION_LEDGER_MAX = 200


import contextlib
import fnmatch
import getpass
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

_SRC_DIR = str(Path(__file__).resolve().parent.parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

try:
    import fcntl
except ImportError:  # non-Linux: proceed without file locking
    fcntl = None


def registry_file() -> Path:
    override = os.environ.get("PIXOS_WORKSPACES_FILE")
    if override:
        return Path(override)
    return Path.home() / ".config" / "pixos" / "workspaces.json"


@contextlib.contextmanager
def _locked(path: Path, mode: str, exclusive: bool):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(),
                        fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield f
        finally:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def load_registry() -> Dict[str, Any]:
    """Read the claims registry ({} shape when missing/unparseable)."""
    path = registry_file()
    if not path.exists():
        return {"claims": {}}
    try:
        with _locked(path, "r", exclusive=False) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {"claims": {}}
    if not isinstance(data, dict) or not isinstance(
            data.get("claims"), dict):
        return {"claims": {}}
    return data


def save_registry(data: Dict[str, Any]) -> Path:
    """Atomically write the registry under an exclusive lock."""
    path = registry_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with _locked(lock_path, "w", exclusive=True):
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    return path


def promotions_file() -> Path:
    """Sibling ledger file for post-prune promotion records."""
    return registry_file().with_name("promotions.json")


def load_promotions(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Read promotion ledger entries, newest-first ([] when missing)."""
    path = promotions_file()
    if not path.exists():
        return []
    try:
        with _locked(path, "r", exclusive=False) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    promos = data.get("promotions") if isinstance(data, dict) else None
    if not isinstance(promos, list):
        return []
    rows = [p for p in promos if isinstance(p, dict)]
    if limit is not None:
        rows = rows[: max(0, limit)]
    return rows


def save_promotions(entries: List[Dict[str, Any]]) -> Path:
    """Atomically write the promotion ledger (newest-first, capped)."""
    rows = [e for e in entries if isinstance(e, dict)][:PROMOTION_LEDGER_MAX]
    path = promotions_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with _locked(lock_path, "w", exclusive=True):
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"promotions": rows}, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    return path


def record_promotion(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Prepend one promotion record to the ledger. Returns the record."""
    record = dict(entry)
    record.setdefault("promoted_at", int(time.time()))
    rows = load_promotions()
    rows.insert(0, record)
    save_promotions(rows)
    return record


def session_identity(explicit: Optional[str] = None) -> str:
    """Resolve this session's identity for claims."""
    if explicit and explicit.strip():
        return explicit.strip()
    for var in ("PIXOS_SESSION", "MUSE_SESSION_ID"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    try:
        user = getpass.getuser()
    except Exception:
        user = "agent"
    return f"{user}@{socket.gethostname()}#{os.getpid()}"


def short_session(session: str, width: int = 12) -> str:
    if len(session) <= width:
        return session
    return session[:width - 1] + "…"


_TOPLEVEL_CACHE: Dict[str, str] = {}


def repo_toplevel(path: Optional[str] = None) -> Optional[str]:
    """Absolute git toplevel for path (None when not in a repo).

    Positive hits are cached per resolved path: VCS flows resolve the
    same repo dozens of times per operation. Misses are never cached
    so a directory that gains a repo mid-process resolves on retry.
    """
    try:
        cur = path or os.getcwd()
    except OSError:
        cur = os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos"))
    key = os.path.realpath(cur)
    hit = _TOPLEVEL_CACHE.get(key)
    if hit is not None and os.path.isdir(hit):
        return hit
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cur, capture_output=True, text=True,
            timeout=5)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    top = os.path.realpath(proc.stdout.strip() or "")
    if top:
        _TOPLEVEL_CACHE[key] = top
    return top or None


def clear_toplevel_cache() -> None:
    """Drop cached toplevels (tests that relocate repos mid-process)."""
    _TOPLEVEL_CACHE.clear()


def worktree_main_repo(path: Optional[Union[str, Path]] = None) -> Optional[Path]:
    """Find the root repository path for a worktree or standard repo."""
    target = Path(path) if path else Path.cwd()
    if not target.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(target), capture_output=True, text=True, timeout=5
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw = proc.stdout.strip()
            common = (target / raw).resolve() if not os.path.isabs(raw) else Path(raw).resolve()
            if common.name == ".git":
                return common.parent
            return common
    except Exception:
        pass
    top = repo_toplevel(str(target))
    return Path(top) if top else None


def repo_branch(path: str) -> str:
    """Current branch of a checkout ('' when detached/unknown)."""
    try:
        proc = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=path, capture_output=True, text=True, timeout=5)
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _resolve_worktree_branch(wt_path: Path, top_path: Optional[Path] = None) -> str:
    """Resolve the topic branch of a worktree even when git HEAD is detached (e.g. jj colocate)."""
    cur = repo_branch(str(wt_path))
    if cur:
        return cur
    spawn_meta = wt_path / ".pixos-spawn.json"
    if spawn_meta.is_file():
        try:
            meta = json.loads(spawn_meta.read_text(encoding="utf-8"))
            br = (meta.get("wt_branch") or meta.get("branch") or "").strip()
            if br:
                return br
        except Exception:
            pass
    try:
        entry = load_registry().get("claims", {}).get(str(wt_path.resolve()))
        if isinstance(entry, dict) and (entry.get("branch") or "").strip():
            return entry["branch"].strip()
    except Exception:
        pass
    try:
        refs_proc = subprocess.run(
            ["git", "for-each-ref", "--points-at", "HEAD", "--format=%(refname:short)", "refs/heads/"],
            cwd=str(wt_path), capture_output=True, text=True, timeout=5
        )
        if refs_proc.returncode == 0:
            for ref in (ln.strip() for ln in refs_proc.stdout.splitlines() if ln.strip()):
                if ref not in ("main", "master", "trunk", "live/prod") and not ref.startswith("node/"):
                    return ref
    except Exception:
        pass
    if wt_path.name.startswith("spawn-"):
        parts = wt_path.name.split("-", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            cand_br = f"agent/{parts[1]}/{parts[2]}"
            chk = subprocess.run(
                ["git", "rev-parse", "--verify", f"refs/heads/{cand_br}"],
                cwd=str(wt_path), capture_output=True, text=True, timeout=5
            )
            if chk.returncode == 0:
                return cand_br
    return f"wt/{wt_path.name}"


def _ensure_worktree_branch_attached(wt_path: Path, wt_branch: str) -> None:
    """Attach a detached worktree HEAD back to its topic branch without altering the index."""
    if not wt_branch or repo_branch(str(wt_path)) == wt_branch:
        return
    try:
        subprocess.run(
            ["git", "update-ref", f"refs/heads/{wt_branch}", "HEAD"],
            cwd=str(wt_path), capture_output=True, text=True, timeout=5, check=False
        )
        subprocess.run(
            ["git", "symbolic-ref", "HEAD", f"refs/heads/{wt_branch}"],
            cwd=str(wt_path), capture_output=True, text=True, timeout=5, check=False
        )
    except Exception:
        pass


def resolve_claim_path(explicit: Optional[str] = None) -> str:
    """Enclosing repo toplevel for claim/release (explicit or cwd).

    Claims always key on the toplevel: two sessions in different
    subdirectories of one repo still share one commit surface.
    """
    anchor = (os.path.abspath(explicit) if explicit else os.getcwd())
    top = repo_toplevel(anchor)
    if not top:
        raise ValueError(f"not inside a git checkout: {anchor}")
    return top


def pid_alive(pid: Any, host: str) -> Optional[bool]:
    """True/False for same-host pids; None when host differs (unknown)."""
    if host != socket.gethostname():
        return None
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


def claim_state(entry: Dict[str, Any]) -> str:
    """live/unknown/dead/transferred for one entry (pid + recency, host-aware).

    A confirmed-dead local PID is dead, however fresh the heartbeat:
    recency alone never overrides a failed pid check (otherwise
    recently-touched dead claims read as live and survive every
    reap). Recency only extends liveness when the PID cannot be
    checked (remote host) or is missing.
    """
    if entry.get("state") == "transferred":
        return "transferred"
    alive = pid_alive(entry.get("pid"), entry.get("host", ""))
    if alive is False:
        return "dead"
    if alive is True:
        return "live"
    try:
        age = time.time() - float(entry.get("updated", 0))
    except (TypeError, ValueError):
        age = float("inf")
    if age < STALE_AFTER_SEC:
        return "live"
    return "unknown"


def claim(path: Optional[str] = None, session: Optional[str] = None,
          hat: Optional[str] = None, task_id: Optional[str] = None,
          session_id: Optional[str] = None, node: Optional[str] = None,
          subject: Optional[str] = None, scoped_paths: Optional[List[str]] = None,
          force: bool = False) -> Dict[str, Any]:
    """Claim a worktree for this session (creates/refreshes the entry)."""
    target = resolve_claim_path(path)
    if not os.path.isdir(target):
        raise ValueError(f"worktree path does not exist: {target}")
    me = session_identity(session)
    data = load_registry()
    claims = data.setdefault("claims", {})
    prev = claims.get(target)
    if prev and prev.get("session") != me and not force:
        if claim_state(prev) != "dead":
            raise ValueError(
                f"'{target}' is claimed by session "
                f"'{prev.get('session')}' (use --force to take over)")
    claims[target] = {
        "session": me,
        "hat": hat.strip() if hat and hat.strip() else None,
        "subject": (subject.strip() if subject and subject.strip() else None) if subject is not None else (prev.get("subject") if isinstance(prev, dict) else None),
        "scoped_paths": list(scoped_paths) if scoped_paths is not None else (list(prev.get("scoped_paths") or []) if isinstance(prev, dict) else []),
        "task_id": str(task_id).strip() if task_id else (prev.get("task_id") if isinstance(prev, dict) else None),
        "session_id": str(session_id).strip() if session_id else (prev.get("session_id") if isinstance(prev, dict) else None),
        "node": str(node).strip() if node else (prev.get("node") if isinstance(prev, dict) else socket.gethostname().split(".")[0]),
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "branch": repo_branch(target) or (prev.get("branch") if isinstance(prev, dict) else ""),
        "repo": os.path.basename(target.rstrip(os.sep)),
        "updated": int(time.time()),
    }
    save_registry(data)

    try:
        from pixie import mesh_client
        slug = Path(target).name
        pub_kwargs: Dict[str, Any] = {
            "slug": slug,
            "branch": claims[target].get("branch", ""),
            "hat": claims[target].get("hat") or "developer",
            "agent_id": claims[target].get("session_id") or me,
            "status": "claimed",
        }
        if claims[target].get("scoped_paths"):
            pub_kwargs["path_prefixes"] = list(claims[target]["scoped_paths"])
        mesh_client.publish_worktree_lease(**pub_kwargs)
    except Exception:
        pass

    return {"path": target, **claims[target]}


def release(path: Optional[str] = None, session: Optional[str] = None,
            force: bool = False) -> Dict[str, Any]:
    """Release a worktree claim. Only the owner (or --force) may release.

    When the checkout no longer exists (e.g. pruned by work done), the
    raw absolute path is used as the registry key so the stale claim
    can still be released.
    """
    try:
        target = resolve_claim_path(path)
    except ValueError:
        if path and os.path.isabs(path):
            target = os.path.realpath(path)
        else:
            raise
    me = session_identity(session)
    data = load_registry()
    claims = data.setdefault("claims", {})
    prev = claims.pop(target, None)
    if prev is None:
        return {"path": target, "released": True, "note": "not claimed"}
    owner = prev.get("session")
    if owner != me and not force and claim_state(prev) != "dead":
        claims[target] = prev
        raise ValueError(
            f"'{target}' is claimed by session '{owner}' "
            f"(use --force to release)")
    save_registry(data)
    try:
        from pixie import mesh_client
        slug = Path(target).name
        mesh_client.publish_worktree_lease(
            slug=slug,
            status="released",
        )
    except Exception:
        pass
    return {"path": target, "released": True, "previous_owner": owner}


FOLLOWUP_DEFAULT_TTL = 300.0  # 5 minutes
VALID_PRIVILEGES = ("read-only", "read-write", "spawn-only")


def is_lease_expired(entry: Dict[str, Any]) -> bool:
    """True if entry has an expired read-write privilege lease."""
    if not isinstance(entry, dict):
        return True
    if entry.get("privilege") != "read-write":
        return False
    exp = entry.get("lease_expires_at")
    if exp is None:
        return False
    try:
        return time.time() > float(exp)
    except (TypeError, ValueError):
        return True


def sessions(prune: bool = True) -> List[Dict[str, Any]]:
    """All claims newest-first, each annotated with live/unknown/dead.

    Dead claims are reaped from the file (but still returned once,
    marked dead). The caller's own claims are heartbeat-refreshed.
    With prune=False the registry is untouched (pure read).
    Also includes active follow-up claims on checkouts.
    """
    data = load_registry()
    claims = data.get("claims", {})
    followups = data.get("followups", {})
    me = session_identity() if prune else None
    rows = []
    dirty = False
    for path in sorted(claims, key=lambda p: claims[p].get("updated", 0)
                       if isinstance(claims[p], dict) else 0,
                       reverse=True):
        entry = claims[path]
        if not isinstance(entry, dict):
            continue
        if prune and me is not None and entry.get("session") == me:
            entry["pid"] = os.getpid()
            entry["updated"] = int(time.time())
            dirty = True
        state = claim_state(entry)
        rows.append({"path": path, "state": state,
                     "present": os.path.isdir(path), **entry})
        if state == "dead" and prune:
            del claims[path]
            dirty = True

    # Process followup claims
    if isinstance(followups, dict):
        for sess_id in list(followups.keys()):
            entry = followups[sess_id]
            if not isinstance(entry, dict):
                continue
            p = entry.get("path", "")
            # Auto-demote expired read-write lease to read-only
            if entry.get("privilege") == "read-write" and is_lease_expired(entry):
                entry["privilege"] = "read-only"
                entry["lease_expires_at"] = None
                dirty = True
            if prune and me is not None and sess_id == me:
                entry["pid"] = os.getpid()
                entry["updated"] = int(time.time())
                dirty = True
            state = claim_state(entry)
            rows.append({"path": p, "state": state,
                         "present": os.path.isdir(p) if p else False, **entry})
            if state == "dead" and prune:
                bridge = entry.get("symlink_bridge")
                if bridge and os.path.islink(bridge):
                    try:
                        os.unlink(bridge)
                    except Exception:
                        pass
                del followups[sess_id]
                dirty = True

    if dirty:
        save_registry(data)
    rows.sort(key=lambda r: r.get("updated", 0), reverse=True)
    return rows


def get_followup_claim(session: Optional[str] = None, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Retrieve followup claim for session, auto-demoting expired leases."""
    me = session_identity(session)
    data = load_registry()
    followups = data.get("followups", {})
    entry = followups.get(me)
    if not entry or not isinstance(entry, dict):
        return None
    if path:
        try:
            target = resolve_claim_path(path)
            if os.path.realpath(str(entry.get("path", ""))) != os.path.realpath(str(target)):
                return None
        except Exception:
            pass
    if entry.get("privilege") == "read-write" and is_lease_expired(entry):
        entry["privilege"] = "read-only"
        entry["lease_expires_at"] = None
        save_registry(data)
    return dict(entry)


def resolve_worker_pid(
    session_id: Optional[str] = None,
    worker_pid: Optional[int] = None,
    tmux_session: Optional[str] = None,
    fallback_pid: Optional[int] = None,
) -> Optional[int]:
    """Resolve the live worker PID for a followup entry.

    Preference: explicit worker_pid (when alive) > tmux session pane PID >
    fallback_pid (when alive). Returns None when nothing verifiable is live.
    The spawner CLI's PID must never be recorded: it exits at once and
    sweepers would read the entry as dead.
    """
    def _alive(p: Any) -> Optional[int]:
        try:
            p = int(p)
        except (TypeError, ValueError):
            return None
        try:
            os.kill(p, 0)
        except OSError:
            return None
        return p

    if worker_pid is not None:
        hit = _alive(worker_pid)
        if hit is not None:
            return hit
    if tmux_session:
        try:
            import shutil as _sh
            tmux_bin = _sh.which("tmux")
            if tmux_bin:
                proc = subprocess.run(
                    [tmux_bin, "list-panes", "-t", f"={tmux_session}:",
                     "-F", "#{pane_pid}"],
                    capture_output=True, text=True, timeout=5, check=False)
                if proc.returncode == 0:
                    for line in proc.stdout.splitlines():
                        hit = _alive(line.strip())
                        if hit is not None:
                            return hit
        except Exception:
            pass
    if session_id:
        try:
            from agent.agent import get_all_runs  # type: ignore
            for run in get_all_runs(include_history=False) or []:
                if not isinstance(run, dict):
                    continue
                if run.get("session") == session_id or run.get("run_id") == session_id:
                    hit = _alive(run.get("pid"))
                    if hit is not None:
                        return hit
        except Exception:
            pass
    if fallback_pid is not None:
        return _alive(fallback_pid)
    return None


def bridge_refcount(bridge: str) -> int:
    """Count followup entries still referencing this symlink bridge."""
    try:
        data = load_registry()
    except Exception:
        return 0
    n = 0
    for entry in (data.get("followups") or {}).values():
        if isinstance(entry, dict) and entry.get("symlink_bridge") == bridge:
            n += 1
    return n


def set_followup_claim(
    path: Optional[str] = None,
    session: Optional[str] = None,
    privilege: str = "read-only",
    subject: Optional[str] = None,
    scoped_paths: Optional[List[str]] = None,
    historical_subject: Optional[str] = None,
    historical_paths: Optional[List[str]] = None,
    lease_sec: Optional[float] = None,
    symlink_bridge: Optional[str] = None,
    hat: Optional[str] = None,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
    force: bool = False,
    worker_pid: Optional[int] = None,
    tmux_session: Optional[str] = None,
) -> Dict[str, Any]:
    """Record or update a followup claim for session on checkout."""
    if privilege not in VALID_PRIVILEGES:
        raise ValueError(f"invalid privilege '{privilege}', must be one of {VALID_PRIVILEGES}")
    target = resolve_claim_path(path)
    me = session_identity(session)
    data = load_registry()
    followups = data.setdefault("followups", {})
    prev = followups.get(me) or {}

    now = int(time.time())
    lease_expires = None
    if privilege == "read-write":
        ttl = lease_sec if lease_sec is not None else FOLLOWUP_DEFAULT_TTL
        lease_expires = int(now + ttl)

    # Check for concurrent writers on the same target checkout
    concurrent_writers = []
    if privilege == "read-write":
        for other_sess, other_entry in followups.items():
            if other_sess == me or not isinstance(other_entry, dict):
                continue
            if other_entry.get("path") == target and other_entry.get("privilege") == "read-write":
                if not is_lease_expired(other_entry) and claim_state(other_entry) != "dead":
                    concurrent_writers.append(other_sess)

    entry = {
        "session": me,
        "path": target,
        "privilege": privilege,
        "lease_expires_at": lease_expires,
        "subject": (subject.strip() if subject and subject.strip() else None) if subject is not None else prev.get("subject"),
        "scoped_paths": list(scoped_paths) if scoped_paths is not None else list(prev.get("scoped_paths") or []),
        "historical_subject": historical_subject if historical_subject is not None else prev.get("historical_subject"),
        "historical_paths": list(historical_paths) if historical_paths is not None else list(prev.get("historical_paths") or []),
        "symlink_bridge": symlink_bridge if symlink_bridge is not None else prev.get("symlink_bridge"),
        "hat": hat.strip() if hat and hat.strip() else prev.get("hat"),
        "task_id": (str(task_id).strip() if task_id and str(task_id).strip() else None) if task_id is not None else prev.get("task_id"),
        "session_id": str(session_id).strip() if session_id else prev.get("session_id"),
        "host": socket.gethostname(),
        "updated": now,
    }
    # Liveness PID: prefer a live worker PID over the spawner CLI's PID
    # (which exits at once and makes sweepers read the entry as dead).
    # Never clobber a still-live recorded PID with a dead one.
    resolved = resolve_worker_pid(
        session_id=entry.get("session_id"),
        worker_pid=worker_pid,
        tmux_session=tmux_session,
        fallback_pid=os.getpid(),
    )
    prev_pid = prev.get("pid") if isinstance(prev, dict) else None
    try:
        prev_live = prev_pid is not None and os.kill(int(prev_pid), 0) is None
    except (OSError, TypeError, ValueError):
        prev_live = False
    if resolved is not None:
        entry["pid"] = resolved
    elif prev_live:
        entry["pid"] = int(prev_pid)
    else:
        entry["pid"] = os.getpid()
    followups[me] = entry
    save_registry(data)
    result = dict(entry)
    if concurrent_writers:
        result["concurrent_writers"] = concurrent_writers
    return result


def touch_followup_claim(
    session: Optional[str] = None,
    worker_pid: Optional[int] = None,
) -> bool:
    """Heartbeat-refresh my followup entry (False when none or worker dead).

    Re-validates liveness: refreshes `updated`, adopts a live worker PID
    when one is offered, and never resurrects an entry whose worker is
    confirmed dead (returns False so sweepers can reclaim it).
    """
    me = session_identity(session)
    data = load_registry()
    entry = (data.get("followups") or {}).get(me)
    if not isinstance(entry, dict):
        return False
    pid = entry.get("pid")
    if worker_pid is not None:
        try:
            os.kill(int(worker_pid), 0)
            entry["pid"] = int(worker_pid)
            pid = entry["pid"]
        except (OSError, TypeError, ValueError):
            pass
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    entry["updated"] = int(time.time())
    save_registry(data)
    return True


def list_followup_claims(path: Optional[str] = None, prune: bool = True) -> List[Dict[str, Any]]:
    """List all active followup claims."""
    data = load_registry()
    followups = data.get("followups", {})
    if not isinstance(followups, dict):
        return []
    target = resolve_claim_path(path) if path else None
    results = []
    dirty = False
    for sess_id in list(followups.keys()):
        entry = followups[sess_id]
        if not isinstance(entry, dict):
            continue
        if target and os.path.realpath(str(entry.get("path", ""))) != os.path.realpath(str(target)):
            continue
        if entry.get("privilege") == "read-write" and is_lease_expired(entry):
            entry["privilege"] = "read-only"
            entry["lease_expires_at"] = None
            dirty = True
        state = claim_state(entry)
        if state == "dead" and prune:
            bridge = entry.get("symlink_bridge")
            if bridge and os.path.islink(bridge):
                try:
                    os.unlink(bridge)
                except Exception:
                    pass
            del followups[sess_id]
            dirty = True
            continue
        results.append({"session": sess_id, "state": state, **entry})
    if dirty:
        save_registry(data)
    results.sort(key=lambda r: r.get("updated", 0), reverse=True)
    return results


def release_followup_claim(
    session: Optional[str] = None,
    path: Optional[str] = None,
    unlink_bridge: bool = True,
) -> Dict[str, Any]:
    """Release a followup claim and optionally unlink its symlink bridge."""
    me = session_identity(session)
    data = load_registry()
    followups = data.setdefault("followups", {})
    entry = followups.pop(me, None)

    # Also release from primary claims if this session holds it
    claims = data.setdefault("claims", {})
    try:
        target = resolve_claim_path(path) if path else (entry.get("path") if entry else None)
    except Exception:
        target = path
    if target and claims.get(target, {}).get("session") == me:
        claims.pop(target, None)

    save_registry(data)

    bridge_unlinked = False
    if entry and unlink_bridge:
        bridge = entry.get("symlink_bridge")
        # Refcount: only unlink when no other followup still references it.
        if bridge and os.path.islink(bridge) and bridge_refcount(bridge) == 0:
            try:
                os.unlink(bridge)
                bridge_unlinked = True
            except Exception:
                pass

    return {
        "session": me,
        "released": entry is not None,
        "symlink_bridge_unlinked": bridge_unlinked,
        "path": target,
    }


def auto_elevate_followup_if_matched(
    paths: List[str],
    session: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> Tuple[bool, str]:
    """Check if touched paths fall within session's historical subject scope.
    If matched and session is in 'read-only' mode, auto-elevates to 'read-write' (300s TTL).
    Returns (allowed, reason_or_detail).
    """
    me = session_identity(session)
    claim = get_followup_claim(me)
    if not claim:
        return True, ""

    privilege = claim.get("privilege", "read-only")
    if privilege == "read-write":
        if not is_lease_expired(claim):
            return True, "read-write lease active"
        # Expired lease drops to read-only
        privilege = "read-only"

    if privilege == "spawn-only":
        return False, (
            "Hesitation Gate: Session is in 'spawn-only' tier. Direct trunk mutation is blocked. "
            "Branch out using 'followup spawn <slug>' or 'agent work start <slug>'."
        )

    # Privilege is read-only: evaluate historical matching
    hist_paths = set(claim.get("historical_paths") or [])
    hist_subj = claim.get("historical_subject")

    matched = False
    matched_reason = ""

    # Check direct historical touched paths
    for p in paths:
        clean_p = p.strip()
        if not clean_p:
            continue
        if clean_p in hist_paths:
            matched = True
            matched_reason = f"matched historical path '{clean_p}'"
            break
        # Also check if directory prefix matches
        for hp in hist_paths:
            if clean_p.startswith(hp) or hp.startswith(clean_p):
                matched = True
                matched_reason = f"matched historical path scope '{hp}'"
                break
        if matched:
            break

    # If not matched directly, check historical subject
    if not matched and hist_subj:
        try:
            from subject.subject import get_subject_registry
            from pathlib import Path
            root = Path(repo_root) if repo_root else Path(claim.get("path") or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
            reg = get_subject_registry(root)
            resolved = reg.resolve(hist_subj, include_pragmas=False)
            subj_paths = set(resolved.paths)
            for p in paths:
                clean_p = p.strip()
                if clean_p in subj_paths:
                    matched = True
                    matched_reason = f"matched historical subject '*{hist_subj}'"
                    break
                for sp in subj_paths:
                    if clean_p.startswith(sp) or sp.startswith(clean_p):
                        matched = True
                        matched_reason = f"matched historical subject '*{hist_subj}' scope '{sp}'"
                        break
                if matched:
                    break
        except Exception:
            pass

    if matched:
        # Auto-elevate to read-write for 300 seconds
        set_followup_claim(
            path=claim.get("path"),
            session=me,
            privilege="read-write",
            lease_sec=FOLLOWUP_DEFAULT_TTL,
            force=True,
        )
        return True, (
            f"Auto-elevated followup privilege to read-write (300s TTL) for {matched_reason}."
        )

    # Not matched: trigger Hesitation Gate
    paths_preview = ", ".join(paths[:3]) if paths else "unknown files"
    return False, (
        f"Hesitation Gate: Trunk write attempted while session is in 'read-only' mode for "
        f"paths outside historical scope ({paths_preview}). "
        f"Run 'followup write [subject]' to elevate privilege (5m TTL), "
        f"or 'followup spawn <slug>' to branch out into an isolated worktree."
    )


def claim_for_session(session_id: str) -> Optional[Dict[str, Any]]:
    """Newest live claim carrying this session_id (None when none)."""
    if not session_id:
        return None
    best = None
    for _path, entry in load_registry().get("claims", {}).items():
        if not isinstance(entry, dict):
            continue
        if entry.get("session_id") != session_id:
            continue
        if claim_state(entry) == "dead":
            continue
        if best is None or entry.get("updated", 0) > best.get("updated", 0):
            best = entry
    return best


def claim_for(path: str) -> Optional[Dict[str, Any]]:
    """Usable claim entry for one path (None when unclaimed or dead)."""
    entry = load_registry().get("claims", {}).get(
        os.path.realpath(os.path.abspath(path)))
    if not entry or claim_state(entry) == "dead":
        return None
    return entry


def describe_claim(path: str) -> Optional[str]:
    """One-line claim summary for a path (None when unclaimed)."""
    entry = claim_for(path)
    if not entry:
        return None
    hat = f" wearing {entry['hat']}" if entry.get("hat") else ""
    return (f"claimed by {short_session(entry['session'])}{hat} "
            f"(pid {entry.get('pid')})")


def touch_own_claim(path: Optional[str] = None,
                    session: Optional[str] = None) -> bool:
    """Heartbeat-refresh my claim here (False when I hold none)."""
    try:
        target = resolve_claim_path(path)
    except ValueError:
        return False
    me = session_identity(session)
    data = load_registry()
    entry = data.get("claims", {}).get(target)
    if not entry or entry.get("session") != me:
        return False
    entry["pid"] = os.getpid()
    entry["updated"] = int(time.time())
    entry["branch"] = repo_branch(target) or entry.get("branch") or ""
    save_registry(data)
    return True


PATH_LEASE_DEFAULT_TTL = 1800  # 30 minutes


def _normalize_rel_path(raw: str) -> str:
    """Normalize a repo-relative file path or prefix to forward-slash form."""
    p = (raw or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _normalize_path_prefixes(prefixes: Union[str, List[str]]) -> List[str]:
    """Normalize and deduplicate path prefixes (accepts list or comma-separated str)."""
    items = prefixes.split(",") if isinstance(prefixes, str) else list(prefixes or [])
    out: List[str] = []
    seen = set()
    for raw in items:
        if not isinstance(raw, str):
            continue
        p = _normalize_rel_path(raw)
        if not p or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def _path_matches_prefix(file_path: str, prefix: str) -> bool:
    """True if repo-relative file_path falls under leased prefix/glob."""
    fp = _normalize_rel_path(file_path)
    pref = _normalize_rel_path(prefix)
    if not fp or not pref:
        return False
    if pref in ("*", "**", "."):
        return True

    # Recursive glob suffix e.g. "runtime/waypipe/**" or "runtime/waypipe/*"
    if pref.endswith("/**"):
        base = pref[:-3].rstrip("/")
        if not base:
            return True
        return fp == base or fp.startswith(base + "/")

    if any(ch in pref for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(fp, pref)

    base = pref.rstrip("/")
    return fp == base or fp.startswith(base + "/")


def _make_path_lease_id(repo_name: str, agent_id: str) -> str:
    safe_repo = re.sub(r"[^a-zA-Z0-9_-]+", "-", (repo_name or "repo").strip()).strip("-")[:20] or "repo"
    safe_agent = re.sub(r"[^a-zA-Z0-9_-]+", "-", (agent_id or "agent").strip()).strip("-")[:20] or "agent"
    digest = hashlib.sha1(f"{repo_name}:{agent_id}".encode("utf-8")).hexdigest()[:8]
    return f"{safe_repo}-{safe_agent}-{digest}"


def _resolve_repo_for_lease(path: Optional[str] = None) -> tuple:
    """Return (repo_abs_or_name, repo_name) without failing outside a git repo."""
    if path:
        try:
            target = resolve_claim_path(path)
            return target, os.path.basename(target.rstrip(os.sep)) or target
        except ValueError:
            if os.path.isabs(path) or os.sep in path:
                real = os.path.realpath(os.path.abspath(path))
                return real, os.path.basename(real.rstrip(os.sep)) or real
            clean = path.strip()
            return clean, clean
    try:
        target = resolve_claim_path(None)
        return target, os.path.basename(target.rstrip(os.sep)) or target
    except ValueError:
        cwd = os.path.realpath(os.getcwd())
        return cwd, os.path.basename(cwd.rstrip(os.sep)) or cwd


def _is_path_lease_active(entry: Dict[str, Any], now: Optional[float] = None) -> bool:
    """True when a path lease has non-empty prefixes, is unexpired, and has no dead local PID."""
    if not isinstance(entry, dict):
        return False
    prefixes = entry.get("prefixes")
    if not isinstance(prefixes, list) or not prefixes:
        return False
    ts = time.time() if now is None else now
    exp = entry.get("expires_at")
    if exp is not None:
        try:
            if float(exp) <= ts:
                return False
        except (TypeError, ValueError):
            return False
    host = entry.get("host") or ""
    pid = entry.get("pid")
    if pid is not None and host:
        if pid_alive(pid, host) is False:
            return False
    return True


def claim_paths(
    prefixes: Union[str, List[str]],
    path: Optional[str] = None,
    session: Optional[str] = None,
    ttl_sec: int = PATH_LEASE_DEFAULT_TTL,
    publish_mesh: bool = True,
) -> Dict[str, Any]:
    """Claim path-scoped prefixes locally (workspaces.json) and on the Zenoh mesh."""
    clean_prefixes = _normalize_path_prefixes(prefixes)
    if not clean_prefixes:
        raise ValueError("at least one non-empty path prefix is required")

    target, repo_name = _resolve_repo_for_lease(path)
    me = session_identity(session)
    now = time.time()
    ttl = max(1, int(ttl_sec))
    node = socket.gethostname().split(".")[0].lower()
    lease_id = _make_path_lease_id(repo_name, me)

    entry: Dict[str, Any] = {
        "lease_id": lease_id,
        "repo": target,
        "repo_name": repo_name,
        "prefixes": clean_prefixes,
        "agent_id": me,
        "session": me,
        "node": node,
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "ttl_sec": ttl,
        "created_at": now,
        "updated_at": now,
        "expires_at": now + ttl,
        "source": "local",
    }

    data = load_registry()
    leases = data.setdefault("path_leases", {})
    if not isinstance(leases, dict):
        leases = {}
        data["path_leases"] = leases
    # Prune expired/dead local path leases on write
    for lid in list(leases.keys()):
        if lid != lease_id and not _is_path_lease_active(leases[lid], now=now):
            del leases[lid]
    leases[lease_id] = entry
    save_registry(data)

    mesh_published = False
    if publish_mesh:
        try:
            from pixie import mesh_client
            mres = mesh_client.publish_path_lease(
                repo=target,
                prefixes=clean_prefixes,
                agent_id=me,
                ttl_sec=ttl,
                local_node=node,
            )
            mesh_published = bool(isinstance(mres, dict) and mres.get("ok"))
        except Exception:
            mesh_published = False

    out = dict(entry)
    out["mesh_published"] = mesh_published
    return out


def release_path_lease(
    path: Optional[str] = None,
    session: Optional[str] = None,
    publish_mesh: bool = True,
) -> Dict[str, Any]:
    """Release this session's path lease for repo locally and on the Zenoh mesh."""
    target, repo_name = _resolve_repo_for_lease(path)
    me = session_identity(session)
    lease_id = _make_path_lease_id(repo_name, me)
    node = socket.gethostname().split(".")[0].lower()

    data = load_registry()
    leases = data.get("path_leases")
    removed = None
    if isinstance(leases, dict):
        removed = leases.pop(lease_id, None)
        if removed is not None:
            save_registry(data)

    if publish_mesh:
        try:
            from pixie import mesh_client
            mesh_client.publish_path_lease(
                repo=target,
                prefixes=[],
                agent_id=me,
                ttl_sec=0,
                local_node=node,
            )
        except Exception:
            pass

    return {"lease_id": lease_id, "released": True, "existed": removed is not None}


def list_path_leases(
    path: Optional[str] = None,
    include_mesh: bool = True,
    prune: bool = True,
) -> List[Dict[str, Any]]:
    """Return active path-scoped leases merged from local registry and Zenoh mesh.

    Fails open when the mesh daemon is unreachable (returns local leases only).
    """
    now = time.time()
    repo_filter: Optional[str] = None
    repo_name_filter: Optional[str] = None
    if path:
        repo_filter, repo_name_filter = _resolve_repo_for_lease(path)

    def _matches_repo(rec: Dict[str, Any]) -> bool:
        if not repo_filter:
            return True
        rec_repo = str(rec.get("repo") or "").strip()
        rec_name = str(
            rec.get("repo_name") or os.path.basename(rec_repo.rstrip(os.sep)) or rec_repo
        ).strip()
        if rec_repo and os.path.realpath(rec_repo) == os.path.realpath(repo_filter):
            return True
        return rec_name == repo_name_filter

    by_id: Dict[str, Dict[str, Any]] = {}

    data = load_registry()
    local_leases = data.get("path_leases")
    dirty = False
    if isinstance(local_leases, dict):
        for lid in list(local_leases.keys()):
            entry = local_leases[lid]
            if not _is_path_lease_active(entry, now=now):
                if prune:
                    del local_leases[lid]
                    dirty = True
                continue
            if not _matches_repo(entry):
                continue
            rec = dict(entry)
            rec.setdefault("lease_id", lid)
            rec["source"] = "local"
            by_id[rec["lease_id"]] = rec
        if dirty and prune:
            save_registry(data)

    if include_mesh:
        try:
            from pixie import mesh_client
            mres = mesh_client.query_path_leases(repo=repo_filter or "*")
            if isinstance(mres, dict) and mres.get("ok"):
                for item in mres.get("leases") or []:
                    if not _is_path_lease_active(item, now=now):
                        continue
                    if not _matches_repo(item):
                        continue
                    rec = dict(item)
                    agent = str(rec.get("agent_id") or rec.get("session") or "")
                    rname = str(rec.get("repo_name") or os.path.basename(str(rec.get("repo") or "").rstrip("/")) or "")
                    lid = str(rec.get("lease_id") or _make_path_lease_id(rname, agent))
                    rec["lease_id"] = lid
                    rec.setdefault("session", agent)
                    rec["source"] = "mesh"
                    existing = by_id.get(lid)
                    if existing is None or float(rec.get("updated_at") or 0) > float(existing.get("updated_at") or 0):
                        by_id[lid] = rec
        except Exception:
            # Fail open if mesh is unreachable
            pass

    rows = list(by_id.values())
    rows.sort(key=lambda r: float(r.get("updated_at") or 0), reverse=True)
    return rows


def check_path_lease_conflicts(
    staged_paths: List[str],
    path: Optional[str] = None,
    session: Optional[str] = None,
    include_mesh: bool = True,
) -> List[Dict[str, Any]]:
    """Return list of foreign path leases conflicting with staged_paths."""
    if not staged_paths:
        return []
    me = session_identity(session)
    active = list_path_leases(path=path, include_mesh=include_mesh, prune=False)
    conflicts: List[Dict[str, Any]] = []
    for lease in active:
        owner = str(lease.get("agent_id") or lease.get("session") or "").strip()
        if not owner or owner == me:
            continue
        prefixes = lease.get("prefixes") or []
        matched_paths: List[str] = []
        matched_prefixes: List[str] = []
        for sp in staged_paths:
            for pref in prefixes:
                if _path_matches_prefix(sp, pref):
                    if sp not in matched_paths:
                        matched_paths.append(sp)
                    if pref not in matched_prefixes:
                        matched_prefixes.append(pref)
        if matched_paths:
            conflicts.append({
                "lease_id": lease.get("lease_id", ""),
                "agent_id": owner,
                "session": owner,
                "node": lease.get("node", ""),
                "source": lease.get("source", "local"),
                "prefixes": list(prefixes),
                "matched_paths": matched_paths,
                "matched_prefixes": matched_prefixes,
                "expires_at": lease.get("expires_at"),
            })
    return conflicts


def _detect_staged_paths(target: str) -> List[str]:
    """Best-effort list of staged repo-relative paths (returns [] on error)."""
    try:
        proc = subprocess.run(
            ["git", "-C", target, "diff", "--cached", "--name-only"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    except Exception:
        pass
    return []


def check_commit_allowed(path: Optional[str] = None,
                         session: Optional[str] = None,
                         staged_paths: Optional[List[str]] = None) -> tuple:
    """Gate for commit-creating git writes: (allowed, reason, holders).

    Refuses when another session holds a non-dead claim on this
    checkout, or when staged_paths touch a foreign-leased path prefix
    (local or Zenoh mesh). Unknown-state (cross-host) claims also block —
    use PIXOS_CLAIM_FORCE=1 or --claim-force with a logged reason for
    genuine exceptions. Mesh unreachability fails open for mesh leases.
    """
    try:
        target = resolve_claim_path(path)
    except ValueError as e:
        return False, str(e), []
    me = session_identity(session)
    holders = []
    for row in sessions(prune=False):
        if row["path"] != target:
            continue
        if row.get("session") == me:
            continue
        if row.get("state") == "dead":
            continue
        holders.append(row)
    if holders:
        names = ", ".join(
            f"{h['session']}[{h['state']}]" for h in holders)
        return (False,
                f"'{target}' is claimed by another session: {names} "
                f"(coordinate, wait, or --claim-force with reason)",
                holders)

    effective_staged = list(staged_paths) if staged_paths is not None else _detect_staged_paths(target)
    if effective_staged:
        conflicts = check_path_lease_conflicts(
            effective_staged, path=target, session=me, include_mesh=True
        )
        if conflicts:
            if os.environ.get("PIXOS_CLAIM_FORCE") == "1":
                return True, "path lease conflict bypassed via PIXOS_CLAIM_FORCE=1", []
            parts = []
            for c in conflicts:
                node_suffix = f"@{c['node']}" if c.get("node") else ""
                prefs = ", ".join(c.get("matched_prefixes") or c.get("prefixes") or [])
                paths_str = ", ".join(c.get("matched_paths") or [])
                parts.append(f"{prefs} ({c['agent_id']}{node_suffix}; staged: {paths_str})")
            return (
                False,
                f"staged path(s) conflict with foreign path lease(s): {'; '.join(parts)} "
                f"(coordinate, wait, or set PIXOS_CLAIM_FORCE=1)",
                conflicts,
            )

    return True, "no foreign claims", []


COMMIT_MSG_QUEUE_FILE = "PIXOS_COMMIT_MSG"
COMMIT_META_QUEUE_FILE = "PIXOS_COMMIT_META"

# Scoped queues: PIXOS_COMMIT_MSG.<scope> files alongside the whole-tree
# queue, one per split scope (e.g. `agent work message --scope agent`).
# Qualified scopes (`src/clip`) encode `/` as `+` on disk.
COMMIT_MSG_SCOPE_SEP = "."
_SCOPE_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")


def _scope_file_suffix(scope: str) -> Optional[str]:
    """Validated `.<scope>` suffix for a queue file (None when invalid).

    Segments are lowercase alnum-led `[a-z0-9._-]*`; at most one `/`
    (qualified scope) is allowed and encoded as `+`.
    """
    text = (scope or "").strip()
    if not text or text in (".", ".."):
        return None
    parts = text.split("/")
    if len(parts) > 2 or any(not _SCOPE_SEGMENT_RE.fullmatch(p)
                             for p in parts):
        return None
    return COMMIT_MSG_SCOPE_SEP + "+".join(parts)


def _scope_from_filename(name: str) -> Optional[str]:
    """Inverse of _scope_file_suffix for `PIXOS_COMMIT_MSG.*` names."""
    prefix = COMMIT_MSG_QUEUE_FILE + COMMIT_MSG_SCOPE_SEP
    if not name.startswith(prefix):
        return None
    encoded = name[len(prefix):]
    if not encoded or "/" in encoded:
        return None
    return encoded.replace("+", "/")

# Grace window (seconds) git+ auto waits after a claim's last refresh
# before checkpointing without an agent message. Long enough for a
# worker to finish and queue prose; short enough that abandoned trees
# still checkpoint on the next timer pass.
COMMIT_MSG_GRACE_SEC = 600.0


def _git_dir_for(path: str) -> Optional[Path]:
    """Absolute git dir for a checkout (worktree-aware, None if unknown)."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=path, capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    gd = proc.stdout.strip()
    return Path(gd) if gd else None


def _msg_queue_file(path: str,
                      scope: Optional[str] = None,
                      base_name: str = COMMIT_MSG_QUEUE_FILE) -> Optional[Path]:
    """Queue file for one checkout (per-checkout, never in the tree).

    With scope: the PIXOS_COMMIT_MSG.<scope> sibling for split
    commits. Raises ValueError on an invalid scope.
    """
    try:
        target = resolve_claim_path(path)
    except ValueError:
        return None
    gd = _git_dir_for(target)
    if gd is None:
        return None
    name = base_name
    if scope is not None:
        suffix = _scope_file_suffix(scope)
        if suffix is None:
            raise ValueError(f"invalid queue scope: {scope!r}")
        name += suffix
    return gd / name


def _resolve_queue_attribution(
    target: str,
    *,
    author_name: Optional[str] = None,
    author_email: Optional[str] = None,
    hat: Optional[str] = None,
    harness: Optional[str] = None,
) -> Dict[str, str]:
    """Resolve caller identity for a queued commit message.

    Captures harness, conversation/session id, hat/role, task_id, and
    formatted git author name/email so `git+ auto` attributes queued
    commits to the specific agent instead of a generic global gitconfig.
    """
    host = socket.gethostname().split(".")[0] or "local"
    agy_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    muse_sess = os.environ.get("MUSE_SESSION_ID", "").strip()
    pix_sess = os.environ.get("PIXOS_SESSION", "").strip()
    eff_harness = (harness or os.environ.get("PIXOS_HARNESS", "")).strip().lower()
    if not eff_harness:
        if agy_conv or os.environ.get("ANTIGRAVITY_AGENT"):
            eff_harness = "agy"
        elif muse_sess:
            eff_harness = "muse"

    eff_session = pix_sess or agy_conv or muse_sess
    eff_hat = (hat or os.environ.get("PIXOS_HAT") or os.environ.get("HAT_NAME") or "").strip()
    eff_task = os.environ.get("PIXOS_TASK_ID", "").strip()
    eff_subject = ""

    # Enrich from active workspace claim if available
    try:
        claim = claim_for(target) if target else None
        if not claim and eff_session:
            claim = claim_for_session(eff_session)
        if isinstance(claim, dict):
            eff_hat = eff_hat or str(claim.get("hat", "") or "").strip()
            eff_task = eff_task or str(claim.get("task_id", "") or "").strip()
            eff_session = eff_session or str(claim.get("session", "") or "").strip()
            eff_subject = str(claim.get("subject", "") or "").strip()
    except Exception:
        pass

    short_id = ""
    if agy_conv:
        short_id = agy_conv.split("-")[0][:8]
    elif muse_sess:
        short_id = muse_sess.split("-")[-1][:8]
    elif eff_session:
        # e.g. user@host#pid -> keep compact id if not just pid
        cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", eff_session.split("@")[0])
        short_id = cleaned[:8]

    out: Dict[str, Any] = {"node": host, "human_read": False}
    if eff_harness:
        out["harness"] = eff_harness
    if eff_session:
        out["agent"] = eff_session
    if eff_hat:
        out["hat"] = eff_hat
    if eff_task:
        out["task"] = eff_task
    if eff_subject:
        out["subject"] = eff_subject

    # Separate harness auth metadata (never conflate with git_email)
    auth_acct = (os.environ.get("PIXOS_HARNESS_AUTH_ACCOUNT") or os.environ.get("PIX_AUTH_ACCOUNT") or "").strip()
    auth_email = (os.environ.get("PIXOS_HARNESS_AUTH_EMAIL") or "").strip()
    if auth_acct:
        out["harness_auth_account"] = auth_acct
    if auth_email:
        out["harness_auth_email"] = auth_email

    try:
        from common.agent_telemetry import (
            canonical_harness_name,
            derive_hat_harness_git_identity,
            detect_harness_model,
            record_session_heartbeat,
        )
        eff_model = detect_harness_model(eff_harness)
        if eff_model:
            out["model"] = eff_model
        if eff_harness:
            out["harness"] = canonical_harness_name(eff_harness) or eff_harness
    except Exception:
        eff_model = os.environ.get("PIXOS_MODEL", "").strip()
        if eff_model:
            out["model"] = eff_model

    if author_name and author_email:
        out["author_name"] = author_name.strip()
        out["author_email"] = author_email.strip()
        out["git_name"] = out["author_name"]
        out["git_email"] = out["author_email"]
        return out

    if eff_harness or eff_hat or agy_conv or muse_sess:
        try:
            ident = derive_hat_harness_git_identity(
                eff_hat or "developer",
                eff_harness or ("antigravity" if agy_conv else "agent"),
                node=host,
            )
            g_name = author_name.strip() if author_name else ident["git_name"]
            g_email = author_email.strip() if author_email else ident["git_email"]
        except Exception:
            role_raw = eff_hat or eff_harness or "developer"
            role_slug = re.sub(r"[^a-z0-9_-]+", "-", role_raw.lower()).strip("-") or "developer"
            h_slug = eff_harness or ("antigravity" if agy_conv else "agent")
            g_name = author_name.strip() if author_name else f"{role_slug}@{h_slug}"
            g_email = author_email.strip() if author_email else f"{role_slug}+{h_slug}+{host}@pixos.local"

        out["author_name"] = g_name
        out["author_email"] = g_email
        out["git_name"] = g_name
        out["git_email"] = g_email

        if eff_session:
            try:
                sess_t = record_session_heartbeat(
                    eff_session,
                    hat=eff_hat or "developer",
                    harness=out.get("harness") or eff_harness or "agent",
                    model=out.get("model", ""),
                    git_name=g_name,
                    git_email=g_email,
                    harness_auth_account=auth_acct,
                    harness_auth_email=auth_email,
                    active=True,
                    source="work_message",
                )
                out["time_worked_seconds"] = sess_t.get("active_seconds", 0.0)
            except Exception:
                pass
    return out


def _git_dir_for_queue(path: str) -> Optional[Path]:
    """Git dir for queue listing (None when unresolvable)."""
    try:
        target = resolve_claim_path(path)
    except ValueError:
        return None
    return _git_dir_for(target)


def queue_commit_message(path: Optional[str] = None,
                         message: str = "",
                         scope: Optional[str] = None,
                         author_name: Optional[str] = None,
                         author_email: Optional[str] = None,
                         hat: Optional[str] = None,
                         harness: Optional[str] = None) -> Dict[str, Any]:
    """Stage prose for the next auto checkpoint of this checkout.

    Single-writer, last write wins. Blank messages are rejected.
    With scope: stage prose for one split scope instead of the whole
    tree (sits alongside the unscoped queue). Also records caller
    attribution in a PIXOS_COMMIT_META[.<scope>] sidecar so `git+ auto`
    attributes the commit to the specific agent/hat instead of a generic
    global gitconfig. Returns {"success", "path", "chars", "scope"}
    (or {"success": False, "error"}).
    """
    text = (message or "").strip()
    if not text:
        return {"success": False, "error": "commit message is blank"}
    anchor = os.path.abspath(path) if path else os.getcwd()
    try:
        qf = _msg_queue_file(anchor, scope=scope)
        mf = _msg_queue_file(anchor, scope=scope, base_name=COMMIT_META_QUEUE_FILE)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if qf is None:
        return {"success": False,
                "error": f"not inside a git checkout: {anchor}"}
    try:
        qf.write_text(text + "\n", encoding="utf-8")
    except OSError as e:
        return {"success": False, "error": f"cannot write queue: {e}"}
    try:
        target = resolve_claim_path(anchor)
    except ValueError:
        target = anchor
    attrib = _resolve_queue_attribution(
        target,
        author_name=author_name,
        author_email=author_email,
        hat=hat,
        harness=harness,
    )
    if mf is not None:
        try:
            mf.write_text(json.dumps(attrib, sort_keys=True) + "\n", encoding="utf-8")
        except OSError:
            pass
    res: Dict[str, Any] = {"success": True, "path": target,
                           "chars": len(text),
                           "scope": (scope or "").strip() or None}
    if attrib.get("author_name"):
        res["author"] = attrib["author_name"]
    if res["scope"]:
        if not _scope_matches_taxonomy(anchor, res["scope"]):
            res["warning"] = (
                f"scope {res['scope']!r} matches no taxonomy domain leaf "
                f"or top-level dir; queued prose will sit unconsumed until "
                f"a matching path changes")
    return res


def _scope_matches_taxonomy(anchor: str, scope: str) -> bool:
    """True when a queued scope could match a future split group."""
    if scope == "misc":  # fallback bucket, always a legal target
        return True
    try:
        root = Path(resolve_claim_path(anchor))
    except ValueError:
        root = Path(anchor)
    # Top-level dir match (topdir mode). Dotfile dirs keep their dot:
    # scope "agents" does NOT match top-level ".agents".
    try:
        tops = {p.name for p in root.iterdir() if p.is_dir()}
    except OSError:
        tops = set()
    if scope in tops:
        return True
    # pixos.toml domain leaf match (domain mode).
    try:
        from vcs import split_plan as _sp
        for entry in _sp.load_domain_taxonomy(root):
            if entry.scope == scope:
                return True
    except Exception:
        pass
    return False


def peek_queued_message(path: Optional[str] = None,
                        scope: Optional[str] = None) -> Optional[str]:
    """Queued message for this checkout, or None. Never consumes."""
    anchor = os.path.abspath(path) if path else os.getcwd()
    try:
        qf = _msg_queue_file(anchor, scope=scope)
    except ValueError:
        return None
    if qf is None or not qf.is_file():
        return None
    try:
        text = qf.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def peek_queued_attribution(path: Optional[str] = None,
                            scope: Optional[str] = None) -> Dict[str, Any]:
    """Queued attribution metadata for this checkout, or {}. Never consumes."""
    anchor = os.path.abspath(path) if path else os.getcwd()
    try:
        mf = _msg_queue_file(anchor, scope=scope, base_name=COMMIT_META_QUEUE_FILE)
    except ValueError:
        return {}
    if mf is None or not mf.is_file():
        return {}
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def take_queued_message(path: Optional[str] = None,
                        consume: bool = True,
                        scope: Optional[str] = None) -> Optional[str]:
    """Read the queued message; delete the file when consume=True.
    """
    msg = peek_queued_message(path, scope=scope)
    if msg is None or not consume:
        return msg
    anchor = os.path.abspath(path) if path else os.getcwd()
    try:
        qf = _msg_queue_file(anchor, scope=scope)
        mf = _msg_queue_file(anchor, scope=scope, base_name=COMMIT_META_QUEUE_FILE)
    except ValueError:
        return msg
    for f in (qf, mf):
        if f is not None:
            try:
                f.unlink()
            except OSError:
                pass
    return msg


def clear_queued_message(path: Optional[str] = None,
                         scope: Optional[str] = None) -> bool:
    """Drop the queued message. True when one was removed.

    scope="*" drops the unscoped queue and every scoped sibling.
    """
    anchor = os.path.abspath(path) if path else os.getcwd()
    if scope == "*":
        gd = _git_dir_for_queue(anchor)
        if gd is None:
            return False
        dropped = False
        try:
            names = [p.name for p in gd.iterdir()]
        except OSError:
            return False
        meta_prefix = COMMIT_META_QUEUE_FILE + COMMIT_MSG_SCOPE_SEP
        for name in names:
            if name == COMMIT_MSG_QUEUE_FILE or _scope_from_filename(name):
                try:
                    (gd / name).unlink()
                    dropped = True
                except OSError:
                    continue
            elif name == COMMIT_META_QUEUE_FILE or name.startswith(meta_prefix):
                try:
                    (gd / name).unlink()
                except OSError:
                    continue
        return dropped
    try:
        qf = _msg_queue_file(anchor, scope=scope)
        mf = _msg_queue_file(anchor, scope=scope, base_name=COMMIT_META_QUEUE_FILE)
    except ValueError:
        return False
    if mf is not None and mf.is_file():
        try:
            mf.unlink()
        except OSError:
            pass
    if qf is None or not qf.is_file():
        return False
    try:
        qf.unlink()
    except OSError:
        return False
    return True


def list_queued_messages(path: Optional[str] = None) -> Dict[str, Any]:
    """All queued prose: {"unscoped": str|None, "scoped": {scope: str}}."""
    anchor = os.path.abspath(path) if path else os.getcwd()
    gd = _git_dir_for_queue(anchor)
    if gd is None:
        return {"unscoped": None, "scoped": {}}
    try:
        names = sorted(p.name for p in gd.iterdir())
    except OSError:
        return {"unscoped": None, "scoped": {}}
    out: Dict[str, Any] = {"unscoped": None, "scoped": {}}
    for name in names:
        if name == COMMIT_MSG_QUEUE_FILE:
            key: Optional[str] = None
        else:
            key = _scope_from_filename(name)
            if key is None:
                continue
        try:
            text = (gd / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text:
            continue
        if key is None:
            out["unscoped"] = text
        else:
            out["scoped"][key] = text
    return out


def claim_grace_remaining(path: str, grace_sec: float) -> Optional[float]:
    """Seconds left before auto may checkpoint without a queued message.

    None when no grace applies (no foreign claim, window disabled, or
    claim already expired). Own-session claims never gate.
    """
    if grace_sec <= 0:
        return None
    try:
        target = os.path.realpath(resolve_claim_path(path))
    except ValueError:
        return None
    me = session_identity()
    newest: Optional[float] = None
    try:
        rows = sessions(prune=False)
    except Exception:
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            if os.path.realpath(str(row.get("path", ""))) != target:
                continue
        except Exception:
            continue
        if row.get("session") == me:
            continue
        if row.get("state") == "dead":
            continue
        try:
            updated = float(row.get("updated", 0))
        except (TypeError, ValueError):
            continue
        if newest is None or updated > newest:
            newest = updated
    if newest is None:
        return None
    remaining = grace_sec - (time.time() - newest)
    return remaining if remaining > 0 else None


@contextlib.contextmanager
def repo_lock(repo: str, timeout_sec: float = 30.0):
    """Exclusive per-repo mutex for git writes (index.lock safety)."""
    lock_path = Path(repo) / ".git" / "pixos-git.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "w", encoding="utf-8")
    except OSError as e:
        raise ValueError(f"cannot open repo lock: {e}")
    with fh:
        if fcntl is None:
            yield
            return
        deadline = time.time() + timeout_sec
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= deadline:
                    raise ValueError(
                        f"timed out waiting for repo lock ({repo})")
                time.sleep(0.2)
        try:
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def ensure_worktree(repo: str, name: str, path: Optional[str] = None,
                    branch: Optional[str] = None) -> str:
    """Create a linked git worktree for NAME and return its path."""
    top = repo_toplevel(repo)
    if not top:
        raise ValueError(f"not a git checkout: {repo}")
    clean = "".join(c if c.isalnum() or c in "-_" else "-"
                    for c in name.strip()).strip("-")
    if not clean:
        raise ValueError(f"invalid worktree name '{name}'")
    target = (os.path.realpath(os.path.abspath(path)) if path
              else os.path.join(os.path.dirname(top),
                                f"{os.path.basename(top)}--{clean}"))
    if os.path.exists(target):
        raise ValueError(f"worktree path already exists: {target}")
    branch_name = branch or f"wt/{clean}"
    argv = ["git", "worktree", "add", target]
    if branch is None:
        argv.extend(["-b", branch_name])
    else:
        argv.append(branch_name)
    try:
        proc = subprocess.run(argv, cwd=top, capture_output=True, text=True,
                              timeout=120)
    except Exception as e:
        raise ValueError(f"git worktree add failed: {e}")
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        raise ValueError("git worktree add failed: "
                         + ("; ".join(err[-3:]) if err else "unknown error"))
    real_target = os.path.realpath(target)
    try:
        ensure_workspace_trusted(real_target)
    except Exception:
        pass
    return real_target


GIT_HOOK_MARKER = "pixos-git-gate"

GIT_HOOK_TEMPLATE = """#!/bin/sh
# {name}: pixos-git-gate claim check (generated by `pixos git`).
# Reinstall with: pixos git install-gate
# Emergency bypass: PIXOS_CLAIM_FORCE=1 git {verb}
TOP="$(git rev-parse --show-toplevel 2>/dev/null)" || exit 0
exec python3 "{gate}" "$TOP"
"""


def _count_git_lines(cwd: str, argv: List[str]) -> int:
    """Count output lines of a git listing command (0 on any failure)."""
    try:
        proc = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=5)
    except Exception:
        return 0
    if proc.returncode != 0:
        return 0
    return len([line for line in proc.stdout.splitlines() if line.strip()])


# Staged-diff risk tiers: (max_files, max_lines, score, tier).
# Larger than the last tier, or unscorable, maps to 0.8.
DIFF_RISK_TIERS = (
    (2, 20, 0.2, "trivial"),
    (10, 200, 0.4, "small"),
    (50, 2000, 0.6, "medium"),
)


def score_diff_size(n_files: Optional[int], n_lines: Optional[int]) -> Dict[str, Any]:
    """Map staged-diff size to a risk tier. Unknown sizes stay high."""
    if n_files is None or n_lines is None:
        return {"risk_score": 0.8, "tier": "unknown"}
    for max_files, max_lines, score, tier in DIFF_RISK_TIERS:
        if n_files <= max_files and n_lines <= max_lines:
            return {"risk_score": score, "tier": tier}
    return {"risk_score": 0.8, "tier": "large"}


def get_staged_git_summary(repo_path: Optional[str] = None) -> Dict[str, Any]:
    """Extract compact staged git summary (branch, staged diffstat, files).

    Excludes full file diffs to keep token payload minimal and focused.
    """
    top = repo_toplevel(repo_path)
    cwd = top or (os.path.abspath(repo_path) if repo_path else os.getcwd())
    repo_name = os.path.basename(top) if top else os.path.basename(cwd)
    branch = repo_branch(cwd) or "HEAD"

    files_changed: List[str] = []
    diffstat = ""
    insertions: Optional[int] = None
    deletions: Optional[int] = None

    try:
        proc_files = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=cwd, capture_output=True, text=True, timeout=5
        )
        if proc_files.returncode == 0 and proc_files.stdout.strip():
            files_changed = [line.strip() for line in proc_files.stdout.splitlines() if line.strip()]
    except Exception:
        pass

    try:
        proc_num = subprocess.run(
            ["git", "diff", "--cached", "--numstat"],
            cwd=cwd, capture_output=True, text=True, timeout=5
        )
        if proc_num.returncode == 0:
            ins_total, del_total = 0, 0
            for num_line in proc_num.stdout.splitlines():
                parts = num_line.split("\t")
                if len(parts) < 2:
                    continue
                try:
                    if parts[0] != "-":
                        ins_total += int(parts[0])
                    if parts[1] != "-":
                        del_total += int(parts[1])
                except ValueError:
                    continue
            insertions, deletions = ins_total, del_total
    except Exception:
        pass

    try:
        proc_stat = subprocess.run(
            ["git", "diff", "--cached", "--stat"],
            cwd=cwd, capture_output=True, text=True, timeout=5
        )
        if proc_stat.returncode == 0 and proc_stat.stdout.strip():
            stat_lines = proc_stat.stdout.strip().splitlines()
            diffstat = stat_lines[-1].strip() if stat_lines else ""
    except Exception:
        pass

    if not diffstat and files_changed:
        diffstat = f"{len(files_changed)} file(s) changed"
    elif not diffstat:
        unstaged = _count_git_lines(cwd, ["git", "diff", "--name-only"])
        untracked = _count_git_lines(
            cwd, ["git", "ls-files", "--others", "--exclude-standard"])
        if unstaged or untracked:
            diffstat = (f"no staged changes "
                        f"({unstaged} unstaged, {untracked} untracked)")
        else:
            diffstat = "no staged changes"

    return {
        "repo": top or cwd,
        "repo_name": repo_name,
        "branch": branch,
        "diffstat": diffstat,
        "files_changed": files_changed,
        "insertions": insertions,
        "deletions": deletions,
    }


def install_git_gate_hooks(repo_path: Optional[str] = None,
                           global_install: bool = False) -> Dict[str, Any]:
    """Generate claim-gate hooks for a repository checkout or globally.

    Per-clone: creates .githooks/pre-commit and runs `git config core.hooksPath .githooks`.
    Global: configures `~/.config/pixos/githooks` and runs `git config --global core.hooksPath`.
    """
    cli_root = Path(__file__).resolve().parent.parent.parent
    gate = (cli_root / "scripts" / "pixos-git-gate.py").resolve()
    if not gate.is_file():
        raise ValueError(f"gate script missing: {gate}")

    if global_install:
        hooks_dir = Path.home() / ".config" / "pixos" / "githooks"
        try:
            hooks_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ValueError(f"failed to create global hooks directory: {e}")

        for name, verb in (("pre-commit", "commit"),
                           ("pre-merge-commit", "merge")):
            hook = hooks_dir / name
            try:
                hook.write_text(GIT_HOOK_TEMPLATE.format(
                    name=name, verb=verb, gate=gate), encoding="utf-8")
                hook.chmod(0o755)
            except OSError as e:
                raise ValueError(f"failed writing {hook}: {e}")

        proc = subprocess.run(
            ["git", "config", "--global", "core.hooksPath", str(hooks_dir)],
            capture_output=True, text=True, timeout=5
        )
        if proc.returncode != 0:
            raise ValueError(f"git config --global failed: {proc.stderr.strip()}")

        return {
            "success": True,
            "global": True,
            "hooks_dir": str(hooks_dir),
            "hooks": ["pre-commit", "pre-merge-commit"],
            "message": f"Claim-gate hooks installed globally in {hooks_dir}."
        }
    else:
        top = repo_toplevel(repo_path)
        if not top:
            raise ValueError("not inside a git checkout")
        top_path = Path(top)
        hooks_dir = top_path / ".githooks"
        try:
            hooks_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ValueError(f"failed to create {hooks_dir}: {e}")

        for name, verb in (("pre-commit", "commit"),
                           ("pre-merge-commit", "merge")):
            hook = hooks_dir / name
            if hook.exists():
                try:
                    stamp = hook.read_text(encoding="utf-8")
                except OSError:
                    stamp = ""
                if GIT_HOOK_MARKER not in stamp:
                    raise ValueError(f"{hook} exists and is not ours; remove it first")
            try:
                hook.write_text(GIT_HOOK_TEMPLATE.format(
                    name=name, verb=verb, gate=gate), encoding="utf-8")
                hook.chmod(0o755)
            except OSError as e:
                raise ValueError(f"failed writing {hook}: {e}")

        proc = subprocess.run(
            ["git", "config", "core.hooksPath", ".githooks"],
            cwd=str(top_path), capture_output=True, text=True, timeout=5
        )
        if proc.returncode != 0:
            raise ValueError(f"git config failed: {proc.stderr.strip()}")

        return {
            "success": True,
            "global": False,
            "repo": str(top_path),
            "hooks_dir": str(hooks_dir),
            "hooks": ["pre-commit", "pre-merge-commit"],
            "message": f"Claim-gate hooks installed for {top_path}."
        }


def notify_waybar_worktree() -> None:
    """Send realtime signal (SIGRTMIN+24) to Waybar to refresh the worktree pill."""
    try:
        from common.waybar import signal_waybar
    except ImportError:
        from waybar import signal_waybar
    signal_waybar(24)


def worktree_pool_dir(repo_dir: Optional[Path] = None) -> Path:
    """Return the standardized worktree pool directory (<repo>/wt)."""
    main = worktree_main_repo(repo_dir)
    if main:
        return main / "wt"
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    base = Path(top) if top else Path.cwd()
    return base / "wt"


def get_worktree_diffstat(worktree_path: Union[str, Path]) -> Dict[str, Any]:
    """Lightweight git status & shortstat inspector for a worktree.

    Returns:
        {
            "clean": bool,
            "files_count": int,
            "insertions": int,
            "deletions": int,
            "summary": str,  # e.g., "clean", "+14 -3 • 2 files", "● 2 files"
            "files": [
                {"status": "M", "path": "cli/src/vcs/git_plus.py"}, ...
            ]
        }
    """
    wt_p = Path(worktree_path)
    if not wt_p.exists() or not wt_p.is_dir():
        return {
            "clean": True,
            "files_count": 0,
            "insertions": 0,
            "deletions": 0,
            "summary": "clean",
            "files": []
        }

    files = []
    # 1. Run git status --porcelain=v1, tracked files only: untracked
    # entries inflate files_count while --shortstat below ignores them,
    # producing mismatched "+0 -0 • 4679 files" style summaries.
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=no"],
            cwd=str(wt_p), capture_output=True, text=True, timeout=3, check=False
        )
        if proc.returncode == 0 and proc.stdout:
            for line in proc.stdout.splitlines():
                if len(line) >= 3:
                    raw_status = line[:2].strip()
                    file_p = line[3:].strip()
                    if " -> " in file_p:
                        file_p = file_p.split(" -> ")[1].strip()

                    status_char = "M"
                    if raw_status == "??":
                        status_char = "?"
                    elif "A" in raw_status:
                        status_char = "A"
                    elif "D" in raw_status:
                        status_char = "D"
                    elif "R" in raw_status:
                        status_char = "R"
                    elif "M" in raw_status:
                        status_char = "M"
                    elif raw_status:
                        status_char = raw_status[0]

                    files.append({
                        "status": status_char,
                        "path": file_p
                    })
    except Exception:
        pass

    insertions = 0
    deletions = 0
    # 2. Run git diff HEAD --shortstat (or fallback to git diff --shortstat)
    if files:
        try:
            diff_proc = subprocess.run(
                ["git", "diff", "HEAD", "--shortstat"],
                cwd=str(wt_p), capture_output=True, text=True, timeout=3, check=False
            )
            out = diff_proc.stdout
            if diff_proc.returncode != 0 or not out:
                diff_proc = subprocess.run(
                    ["git", "diff", "--shortstat"],
                    cwd=str(wt_p), capture_output=True, text=True, timeout=3, check=False
                )
                out = diff_proc.stdout

            if out:
                ins_match = re.search(r"(\d+)\s+insertion", out)
                del_match = re.search(r"(\d+)\s+deletion", out)
                if ins_match:
                    insertions = int(ins_match.group(1))
                if del_match:
                    deletions = int(del_match.group(1))
        except Exception:
            pass

    files_count = len(files)
    clean = (files_count == 0)

    if clean:
        summary = "clean"
    else:
        file_label = f"{files_count} files" if files_count != 1 else "1 file"
        if insertions > 0 or deletions > 0:
            summary = f"+{insertions} -{deletions} • {file_label}"
        else:
            summary = f"● {file_label}"

    return {
        "clean": clean,
        "files_count": files_count,
        "insertions": insertions,
        "deletions": deletions,
        "summary": summary,
        "files": files
    }


def list_worktrees(repo_dir: Optional[Path] = None, include_diffstat: bool = True,
                   include_commit_msg: bool = False) -> List[Dict[str, Any]]:
    """List all git worktrees with pool classification, active claim metadata, and diffstat.

    include_commit_msg adds queued_message + grace_remaining per
    worktree (two git spawns each); only trix reads those keys, so
    default off for every other caller (waybar pill, agent, CLI).
    """
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top:
        return []
    res = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=top, capture_output=True, text=True, timeout=5
    )
    if res.returncode != 0:
        return []

    worktrees = []
    current_wt: Dict[str, Any] = {}
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            if current_wt and "path" in current_wt:
                worktrees.append(current_wt)
            current_wt = {"path": line.split(" ", 1)[1].strip()}
        elif line.startswith("HEAD "):
            current_wt["head"] = line.split(" ", 1)[1].strip()
        elif line.startswith("branch "):
            current_wt["branch"] = line.split(" ", 1)[1].strip()
        elif line == "bare":
            current_wt["bare"] = True
        elif line == "detached":
            current_wt["detached"] = True
    if current_wt and "path" in current_wt:
        worktrees.append(current_wt)

    claims = sessions(prune=False)
    claims_by_path = {c.get("path"): c for c in claims if "path" in c}
    pool = worktree_pool_dir(Path(top))

    for wt in worktrees:
        wt_path = Path(wt["path"])
        wt["in_pool"] = wt_path.parent.resolve() == pool.resolve()
        wt["slug"] = wt_path.name if wt["in_pool"] else None
        wt["claim"] = claims_by_path.get(str(wt_path.resolve()))
        if include_diffstat and not wt.get("bare"):
            wt["diffstat"] = get_worktree_diffstat(wt_path)
        # Commit-message state for trix streams rows (two git spawns
        # per worktree via resolve_claim_path + rev-parse; opt-in).
        if include_commit_msg:
            try:
                wt["queued_message"] = peek_queued_message(str(wt_path))
            except Exception:
                wt["queued_message"] = None
            try:
                wt["grace_remaining"] = claim_grace_remaining(
                    str(wt_path), float(COMMIT_MSG_GRACE_SEC))
            except Exception:
                wt["grace_remaining"] = None
        else:
            wt["queued_message"] = None
            wt["grace_remaining"] = None

    return worktrees


def get_user_home() -> Path:
    """Resolve user home path consistently across local and daemon environments."""
    if os.environ.get("HERMETIC_GUARD") == "1" or os.environ.get("PIXOS_TEST"):
        return Path(os.environ.get("HOME") or Path.home())
    for cand in (os.environ.get("REAL_HOME"), os.environ.get("HOME")):
        if cand and Path(cand).is_dir():
            return Path(cand)
    return Path.home()


def discover_project_repositories() -> List[Dict[str, Any]]:
    """Scan and discover all active project repositories, vendored software, and canonical monorepo."""
    home = get_user_home()
    projects: List[Dict[str, Any]] = []
    seen_paths = set()

    # 1. Canonical monorepo
    pixos_path = home / "pixos"
    if (pixos_path / ".git").exists():
        p_str = str(pixos_path.resolve())
        seen_paths.add(p_str)
        pool_dir = pixos_path / "wt"
        has_pool = pool_dir.exists() and pool_dir.is_dir()
        pool_wts = [p.name for p in pool_dir.iterdir() if p.is_dir()] if has_pool else []
        projects.append({
            "name": "pixos",
            "path": p_str,
            "type": "monorepo",
            "branch": repo_branch(pixos_path),
            "has_jj": (pixos_path / ".jj").exists(),
            "has_pool": has_pool,
            "worktrees_count": len(pool_wts),
            "source_info": None,
        })

    # 2. Vendored sources from source_registry.json
    src_reg = home / ".config" / "pixos" / "source_registry.json"
    if src_reg.exists():
        try:
            with open(src_reg, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    for name, v in data.items():
                        vp = v.get("path")
                        if vp and os.path.isdir(vp):
                            vp_resolved = str(Path(vp).resolve())
                            if vp_resolved not in seen_paths:
                                seen_paths.add(vp_resolved)
                                p_path = Path(vp)
                                pool_dir = p_path / "wt"
                                has_pool = pool_dir.exists() and pool_dir.is_dir()
                                pool_wts = [p.name for p in pool_dir.iterdir() if p.is_dir()] if has_pool else []
                                p_type = "fork" if v.get("type") == "fork" else "vendored"
                                projects.append({
                                    "name": name,
                                    "path": vp_resolved,
                                    "type": p_type,
                                    "branch": repo_branch(p_path),
                                    "has_jj": (p_path / ".jj").exists(),
                                    "has_pool": has_pool,
                                    "worktrees_count": len(pool_wts),
                                    "source_info": v,
                                    "fork_version": v.get("fork_version"),
                                })
        except Exception:
            pass

    # 3. Active projects in ~/Projects/*
    proj_dir = home / "Projects"
    if proj_dir.exists():
        for child in sorted(proj_dir.iterdir()):
            if child.is_dir() and (child / ".git").exists():
                c_str = str(child.resolve())
                if c_str not in seen_paths and child.name not in ("vendor", "forks"):
                    seen_paths.add(c_str)
                    pool_dir = child / "wt"
                    has_pool = pool_dir.exists() and pool_dir.is_dir()
                    pool_wts = [p.name for p in pool_dir.iterdir() if p.is_dir()] if has_pool else []
                    projects.append({
                        "name": child.name,
                        "path": c_str,
                        "type": "project",
                        "branch": repo_branch(child),
                        "has_jj": (child / ".jj").exists(),
                        "has_pool": has_pool,
                        "worktrees_count": len(pool_wts),
                        "source_info": None,
                    })

    # 3b. Sovereign forks in ~/Projects/forks/*
    forks_dir = home / "Projects" / "forks"
    if forks_dir.exists():
        for child in sorted(forks_dir.iterdir()):
            if child.is_dir() and (child / ".git").exists():
                c_str = str(child.resolve())
                if c_str not in seen_paths:
                    seen_paths.add(c_str)
                    pool_dir = child / "wt"
                    has_pool = pool_dir.exists() and pool_dir.is_dir()
                    pool_wts = [p.name for p in pool_dir.iterdir() if p.is_dir()] if has_pool else []
                    projects.append({
                        "name": child.name,
                        "path": c_str,
                        "type": "fork",
                        "branch": repo_branch(child),
                        "has_jj": (child / ".jj").exists(),
                        "has_pool": has_pool,
                        "worktrees_count": len(pool_wts),
                        "source_info": None,
                    })

    # 4. System menus repos (~/.config/system-menus/repos.json)
    menu_repos = home / ".config" / "system-menus" / "repos.json"
    if menu_repos.exists():
        try:
            with open(menu_repos, "r", encoding="utf-8") as f:
                r_list = json.load(f)
                if isinstance(r_list, list):
                    for r in r_list:
                        rp = r.get("path")
                        if rp and os.path.isdir(rp) and os.path.exists(os.path.join(rp, ".git")):
                            rp_resolved = str(Path(rp).resolve())
                            if rp_resolved not in seen_paths:
                                seen_paths.add(rp_resolved)
                                r_path = Path(rp)
                                pool_dir = r_path / "wt"
                                has_pool = pool_dir.exists() and pool_dir.is_dir()
                                pool_wts = [p.name for p in pool_dir.iterdir() if p.is_dir()] if has_pool else []
                                projects.append({
                                    "name": r.get("name") or r_path.name,
                                    "path": rp_resolved,
                                    "type": "system",
                                    "branch": repo_branch(r_path),
                                    "has_jj": (r_path / ".jj").exists(),
                                    "has_pool": has_pool,
                                    "worktrees_count": len(pool_wts),
                                    "source_info": None,
                                })
        except Exception:
            pass

    return projects


def list_all_scoped_worktrees(include_commit_msg: bool = False) -> List[Dict[str, Any]]:
    """Scan and list all active worktrees across canonical pixos and all discovered project repositories."""
    all_wts: List[Dict[str, Any]] = []
    seen_paths = set()

    repos = discover_project_repositories()
    for repo in repos:
        repo_path = Path(repo["path"])
        if (repo_path / "wt").exists() or repo["name"] == "pixos":
            try:
                wts = list_worktrees(repo_path,
                                     include_commit_msg=include_commit_msg)
                for w in wts:
                    wp = w.get("path")
                    if wp and wp not in seen_paths:
                        seen_paths.add(wp)
                        w["project_name"] = repo["name"]
                        w["project_type"] = repo["type"]
                        w["source_info"] = repo.get("source_info")
                        all_wts.append(w)
            except Exception:
                pass
    return all_wts


def ensure_git_exclude(repo_path: Path, pattern: str = "wt/") -> bool:
    """Ensure pattern exists in .git/info/exclude without dirtying .gitignore or working tree."""
    try:
        from .git_ops import ensure_git_exclude as _ege
        return _ege(repo_path, pattern)
    except Exception:
        try:
            from git_ops import ensure_git_exclude as _ege
            return _ege(repo_path, pattern)
        except Exception:
            return False


def resolve_repo_context(cwd_or_path: Optional[Any] = None) -> Dict[str, Any]:
    """Resolve full repository, worktree, remotes, and branch context for a directory."""
    try:
        from .git_ops import resolve_repo_context as _rrc
        return _rrc(cwd_or_path)
    except Exception:
        try:
            from git_ops import resolve_repo_context as _rrc
            return _rrc(cwd_or_path)
        except Exception:
            return {"is_git": False, "repo_root": None, "is_worktree": False}


def _log_wt_creation(slug: str, path: str, branch: str, base: str,
                   hat: Any = None, task_id: Any = None,
                   status: str = "created", error: str = "") -> None:
    """Append one JSONL row to the worktree creation log with caller backtrace.

    Every worktree mint funnels through add_worktree, so this log backtraces
    exactly which caller chain (spawn / hat / magic / wo provision / swarm /
    work CLI) minted each wt/<slug> — and which pid/ppid/session triggered a
    duplicate when the daemon retries a saturated spawn.
    """
    import traceback as _tb
    try:
        log_dir = Path.home() / ".local" / "state" / "pixos"
        log_dir.mkdir(parents=True, exist_ok=True)
        stack = []
        for frame in _tb.extract_stack()[:-1][-12:]:
            stack.append(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}")
        try:
            ppid = os.getppid()
            with open(f"/proc/{ppid}/cmdline", "rb") as fh:
                parent_cmd = fh.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except Exception:
            parent_cmd = ""
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "slug": slug, "path": path, "branch": branch, "base": base,
            "hat": hat, "task_id": task_id, "status": status, "error": (error or "")[:300],
            "pid": os.getpid(), "ppid": ppid, "parent_cmd": parent_cmd[:300],
            "stack": stack,
        }
        with open(log_dir / "worktree-creations.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception:
        pass


def add_worktree(
    slug: str,
    branch: Optional[str] = None,
    base: str = "main",
    repo_dir: Optional[Path] = None,
    claim_session: Optional[str] = None,
    hat: Optional[str] = None,
    task_id: Optional[str] = None,
    subject: Optional[str] = None,
    scoped_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Create an isolated worktree in <repo>/wt/<slug> with an automatic claim."""
    main_repo = worktree_main_repo(repo_dir)
    top = str(main_repo) if main_repo else repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top:
        raise ValueError("Not inside a git checkout")
    top_path = Path(top)
    pool = worktree_pool_dir(top_path)
    pool.mkdir(parents=True, exist_ok=True)
    ensure_git_exclude(top_path, "wt/")
    ensure_git_exclude(top_path, ".pixos-spawn.json")

    clean_slug = "".join(c for c in slug.strip() if c.isalnum() or c in ("-", "_"))
    if not clean_slug:
        raise ValueError(f"Invalid worktree slug: '{slug}'")

    # Collision Guard: check if worktree is claimed on another fleet node via Zenoh mesh
    try:
        from pixie import mesh_client
        local_node = socket.gethostname().split(".")[0].lower()
        mesh_res = mesh_client.query_fleet_worktrees(slug_pattern=clean_slug)
        if mesh_res.get("ok") and mesh_res.get("values"):
            for v in mesh_res["values"]:
                if isinstance(v, dict) and v.get("slug") == clean_slug:
                    holder = (v.get("claimed_by_node") or "").lower()
                    status = v.get("status")
                    if holder and holder != local_node and status == "claimed":
                        raise ValueError(
                            f"Worktree '{clean_slug}' is actively claimed by node '{holder}'. "
                            f"Run 'pixos work handoff' or release it before checkout."
                        )
    except ValueError:
        raise
    except Exception:
        pass

    target_path = pool / clean_slug
    if target_path.is_symlink():
        target_path.unlink()
    elif target_path.exists():
        raise ValueError(f"Worktree already exists at {target_path}")

    target_branch = branch or f"wt/{clean_slug}"

    br_check = subprocess.run(
        ["git", "rev-parse", "--verify", target_branch],
        cwd=top, capture_output=True, text=True, timeout=5
    )
    resolved_base = base
    if br_check.returncode == 0:
        cmd = ["git", "worktree", "add", str(target_path), target_branch]
    else:
        # Verify base branch existence or detect repo default
        chk = subprocess.run(["git", "rev-parse", "--verify", resolved_base],
                             cwd=top, capture_output=True, text=True, timeout=5)
        if chk.returncode == 0 and resolved_base == "main":
            # If the checkout's live HEAD / host lane is ahead of local 'main'
            # (e.g. git+ auto advancing node/<host>), branch from the live tip
            # instead of stale 'main' so promotion merges cleanly.
            main_sha = chk.stdout.strip()
            head_chk = subprocess.run(["git", "rev-parse", "--verify", "HEAD"],
                                      cwd=top, capture_output=True, text=True, timeout=5)
            head_sha = head_chk.stdout.strip() if head_chk.returncode == 0 else ""
            if head_sha and main_sha and head_sha != main_sha:
                anc = subprocess.run(
                    ["git", "merge-base", "--is-ancestor", main_sha, head_sha],
                    cwd=top, capture_output=True, timeout=5
                )
                if anc.returncode == 0:
                    host_lane = f"node/{socket.gethostname().split('.')[0]}"
                    lane_chk = subprocess.run(
                        ["git", "rev-parse", "--verify", host_lane],
                        cwd=top, capture_output=True, text=True, timeout=5
                    )
                    if lane_chk.returncode == 0 and lane_chk.stdout.strip() == head_sha:
                        resolved_base = host_lane
                    else:
                        cur_br = repo_branch(top)
                        resolved_base = cur_br if cur_br else "HEAD"
        elif chk.returncode != 0:
            head_chk = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                                      cwd=top, capture_output=True, text=True, timeout=5)
            if head_chk.returncode == 0 and head_chk.stdout.strip() not in ("", "HEAD"):
                resolved_base = head_chk.stdout.strip()
            else:
                for fallback in ("master", "trunk", "HEAD"):
                    fb_chk = subprocess.run(["git", "rev-parse", "--verify", fallback],
                                            cwd=top, capture_output=True, text=True, timeout=5)
                    if fb_chk.returncode == 0:
                        resolved_base = fallback
                        break
        cmd = ["git", "worktree", "add", "-b", target_branch, str(target_path), resolved_base]

    res = subprocess.run(cmd, cwd=top, capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        _log_wt_creation(slug=clean_slug, path=str(target_path), branch=target_branch,
                         base=resolved_base, hat=hat, task_id=task_id, status="failed",
                         error=res.stderr.strip())
        raise ValueError(f"git worktree add failed: {res.stderr.strip()}")
    _log_wt_creation(slug=clean_slug, path=str(target_path), branch=target_branch,
                     base=resolved_base, hat=hat, task_id=task_id, status="created")

    claim_info = None
    try:
        claim_info = claim(
            str(target_path.resolve()),
            session=claim_session or session_identity(),
            hat=hat,
            task_id=task_id,
            subject=subject,
            scoped_paths=scoped_paths,
        )
    except Exception:
        pass

    notify_waybar_worktree()
    return {
        "success": True,
        "slug": clean_slug,
        "path": str(target_path.resolve()),
        "branch": target_branch,
        "base": resolved_base,
        "claim": claim_info,
    }


def remove_worktree(
    slug_or_path: str,
    force: bool = False,
    delete_branch: bool = False,
    repo_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Remove a worktree, release its claim, and optionally delete its branch."""
    raw_arg = (slug_or_path or "").strip()
    top_path = None
    resolved_path = None

    if raw_arg in ("", "."):
        cur_top = repo_toplevel(str(repo_dir) if repo_dir else None)
        if cur_top:
            cur_p = Path(cur_top).resolve()
            main_p = worktree_main_repo(cur_p)
            if main_p and main_p.resolve() != cur_p:
                resolved_path = cur_p
                top_path = main_p.resolve()
    else:
        candidate = Path(raw_arg)
        if candidate.is_absolute() and candidate.exists():
            resolved_path = candidate.resolve()
            top_path = worktree_main_repo(resolved_path)
        else:
            main_p = worktree_main_repo(repo_dir)
            if main_p:
                top_path = main_p.resolve()
                pool = worktree_pool_dir(top_path)
                if (pool / raw_arg).exists():
                    resolved_path = (pool / raw_arg).resolve()

    if not resolved_path and raw_arg not in ("", "."):
        all_wts = list_all_scoped_worktrees()
        found = next((w for w in all_wts if w.get("slug") == raw_arg or Path(w["path"]).name == raw_arg), None)
        if found:
            resolved_path = Path(found["path"]).resolve()
            top_path = worktree_main_repo(resolved_path)

    if not top_path:
        main_p = worktree_main_repo(repo_dir)
        top = str(main_p) if main_p else repo_toplevel(str(repo_dir) if repo_dir else None)
        if not top:
            raise ValueError("Not inside a git checkout")
        top_path = Path(top)
        if not resolved_path:
            resolved_path = (worktree_pool_dir(top_path) / raw_arg).resolve()

    top = str(top_path)
    # Safety guard (2026-11-11): never delete the main checkout itself.
    # A mis-resolved worktree path once pointed here and rmtree'd the monorepo.
    if resolved_path and Path(top_path).resolve() == resolved_path.resolve():
        raise ValueError(f"Refusing to remove main checkout: {resolved_path}")
    # Pool containment: the rmtree fallback below must only fire for paths
    # inside <repo>/wt. Anything else (repo root, home, /tmp escape via
    # symlink) raises instead of silently deleting.
    pool_root = worktree_pool_dir(top_path).resolve()
    if resolved_path and pool_root not in resolved_path.resolve().parents:
        raise ValueError(f"Refusing to remove outside worktree pool: {resolved_path}")
    wts = list_worktrees(top_path)
    wt_info = next((w for w in wts if Path(w["path"]).resolve() == resolved_path), None)

    branch_to_delete = None
    if wt_info and "branch" in wt_info:
        raw_br = wt_info["branch"]
        if raw_br.startswith("refs/heads/"):
            branch_to_delete = raw_br.replace("refs/heads/", "")
        else:
            branch_to_delete = raw_br
    elif resolved_path and resolved_path.exists():
        branch_to_delete = _resolve_worktree_branch(resolved_path, top_path)

    with contextlib.suppress(Exception):
        release(str(resolved_path), force=force)

    if resolved_path.is_symlink():
        resolved_path.unlink()
        subprocess.run(["git", "worktree", "prune"], cwd=top, capture_output=True, timeout=5)
    else:
        cmd = ["git", "worktree", "remove", str(resolved_path)]
        if force:
            cmd.append("--force")
        res = subprocess.run(cmd, cwd=top, capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            subprocess.run(["git", "worktree", "prune"], cwd=top, capture_output=True, timeout=5)
            if (resolved_path.exists() or resolved_path.is_symlink()) and force:
                if resolved_path.is_symlink():
                    resolved_path.unlink()
                else:
                    shutil.rmtree(resolved_path, ignore_errors=True)
                subprocess.run(["git", "worktree", "prune"], cwd=top, capture_output=True, timeout=5)
            else:
                raise ValueError(f"git worktree remove failed: {res.stderr.strip()}")

    branch_deleted = False
    if delete_branch and branch_to_delete and branch_to_delete not in ("main", "master") and not branch_to_delete.startswith("node/"):
        del_flag = "-D" if force else "-d"
        del_res = subprocess.run(
            ["git", "branch", del_flag, branch_to_delete],
            cwd=top, capture_output=True, text=True, timeout=5
        )
        branch_deleted = del_res.returncode == 0

    notify_waybar_worktree()
    return {
        "success": True,
        "path": str(resolved_path),
        "branch_deleted": branch_deleted,
        "branch": branch_to_delete,
    }


def _reap_holderless_git_lock(repo_or_wt: Path, lock_name: str = "index.lock", min_age_sec: float = 5.0) -> bool:
    """Remove an orphaned .git/<lock_name> if no live process holds it open.

    Mirrors ensure_index_unlocked in the git-auto-commit-and-push watcher:
    skip when the lock is fresh or a live process holds it; only unlink a
    stale, holderless lock.
    """
    if lock_name == "index.lock" and not os.environ.get("PIX_VCS_DISABLE"):
        pix_vcs_bin = os.environ.get("PIX_VCS_BIN") or shutil.which("pix-vcs")
        if not pix_vcs_bin:
            for cand in (
                Path("pix-vcs"),
                Path("pix-vcs"),
            ):
                if cand.is_file() and os.access(cand, os.X_OK):
                    pix_vcs_bin = str(cand)
                    break
        if pix_vcs_bin:
            try:
                res = subprocess.run(
                    [pix_vcs_bin, "lock-trace", str(repo_or_wt), "--reap", "--min-age", str(min_age_sec), "--json"],
                    capture_output=True, text=True, timeout=3,
                )
                if res.returncode == 0 and res.stdout.strip():
                    data = json.loads(res.stdout)
                    if isinstance(data, list) and data:
                        for lk in data[0].get("locks", []):
                            if Path(lk.get("path", "")).name == lock_name:
                                return bool(lk.get("reaped"))
            except Exception:
                pass
    try:
        git_dir = Path(repo_or_wt) / ".git"
        if git_dir.is_file():
            content = git_dir.read_text(encoding="utf-8").strip()
            if content.startswith("gitdir:"):
                target = content.split(":", 1)[1].strip()
                git_dir = Path(target) if target.startswith("/") else (Path(repo_or_wt) / target).resolve()
        lock = git_dir / lock_name
        if not lock.exists():
            return False
        st = lock.stat()
        if time.time() - st.st_mtime < min_age_sec:
            return False
        import glob as _glob
        target_real = os.path.realpath(str(lock))
        for fd in _glob.glob("/proc/[0-9]*/fd/*"):
            try:
                if os.path.realpath(fd) == target_real:
                    return False
            except OSError:
                continue
        lock.unlink()
        return True
    except Exception:
        return False


def _reap_holderless_index_lock(repo_or_wt: Path, min_age_sec: float = 5.0) -> bool:
    """Back-compat alias: reap a holderless .git/index.lock."""
    return _reap_holderless_git_lock(repo_or_wt, "index.lock", min_age_sec)


def promote_worktree(
    slug_or_path: str,
    target_branch: Optional[str] = None,
    squash: bool = False,
    auto_prune: bool = False,
    commit_msg: Optional[str] = None,
    repo_dir: Optional[Path] = None,
    require_audit: bool = False,
    skip_audit: bool = False,
    rehome: bool = True,
) -> Dict[str, Any]:
    """Merge a worktree topic branch into the base repository branch.

    When auto_prune removes the worktree the caller may be sitting in,
    the result carries rehome_to (the live checkout) plus
    worktree_removed=True so the caller can cd/claim there instead of
    becoming a husk with no tools.
    """
    raw_arg = (slug_or_path or "").strip()
    wt_path: Optional[Path] = None
    top_path: Optional[Path] = None

    if raw_arg in ("", "."):
        cur_top = repo_toplevel(str(repo_dir) if repo_dir else None)
        if cur_top:
            cur_p = Path(cur_top).resolve()
            main_p = worktree_main_repo(cur_p)
            if main_p and main_p.resolve() != cur_p:
                wt_path = cur_p
                top_path = main_p.resolve()
    else:
        candidate = Path(raw_arg)
        if candidate.is_absolute() and candidate.exists():
            wt_path = candidate.resolve()
            top_path = worktree_main_repo(wt_path)
        else:
            main_p = worktree_main_repo(repo_dir)
            if main_p:
                top_path = main_p.resolve()
                pool = worktree_pool_dir(top_path)
                if (pool / raw_arg).exists():
                    wt_path = (pool / raw_arg).resolve()

    if (not wt_path or not top_path) and raw_arg not in ("", "."):
        all_wts = list_all_scoped_worktrees()
        found = next((w for w in all_wts if w.get("slug") == raw_arg or Path(w["path"]).name == raw_arg), None)
        if found:
            wt_path = Path(found["path"]).resolve()
            top_path = worktree_main_repo(wt_path)

    if not wt_path or not top_path or not wt_path.exists():
        raise ValueError(f"Could not locate worktree for '{slug_or_path}'")

    _reap_holderless_git_lock(wt_path)
    _reap_holderless_git_lock(wt_path, "packed-refs.lock", min_age_sec=60.0)
    _reap_holderless_git_lock(top_path)
    _reap_holderless_git_lock(top_path, "packed-refs.lock", min_age_sec=60.0)
    ensure_git_exclude(top_path, ".pixos-spawn.json")

    # Audit receipt verification gate
    receipt_file = wt_path / ".git" / "pixos-audit-receipt.json"
    if (wt_path / ".git").is_file():
        try:
            content = (wt_path / ".git").read_text().strip()
            if content.startswith("gitdir:"):
                real_gitdir = Path(content.replace("gitdir:", "").strip())
                receipt_file = real_gitdir / "pixos-audit-receipt.json"
        except Exception:
            pass

    if require_audit or receipt_file.is_file():
        if not skip_audit:
            try:
                from hat.swarm_engine import verify_audit_receipt
                valid, reason, _ = verify_audit_receipt(wt_path)
                if not valid:
                    raise ValueError(f"Audit verification gate failed: {reason}")
            except ImportError:
                pass

    # 1. Resolve current worktree branch and ensure HEAD is attached to it
    # (in case jj colocate detached HEAD inside the worktree).
    wt_branch = _resolve_worktree_branch(wt_path, top_path)
    _ensure_worktree_branch_attached(wt_path, wt_branch)

    # Attribution for promote commits (Approach 1): checkpoint + merge
    # messages carry Node/Agent/Hat/Task/WO/Worktree trailers from the
    # worktree's claim row; {} when unclaimed (prose unchanged).
    def _promote_attrib(prose: str) -> str:
        try:
            from vcs.commit_attrib import from_claim as _from_claim
            from vcs.commit_attrib import render_message as _render
            row = claim_for(str(wt_path))
            slug = wt_path.name if wt_path.parent.name == "wt" else ""
            attrib = _from_claim(row, worktree=slug)
            if attrib and not attrib.get("node"):
                attrib["node"] = socket.gethostname().split(".")[0]
            return _render(prose, attrib)
        except Exception:
            return prose

    # 2. Commit any uncommitted changes in worktree. A queued agent
    # message (or the explicit commit_msg) becomes the checkpoint
    # subject so the branch history carries prose, not wip() filler.
    diff_chk = subprocess.run(["git", "status", "--porcelain"], cwd=str(wt_path), capture_output=True, text=True, timeout=5)
    if not os.environ.get("PIXOS_COMMIT_FORCE"):
        host = socket.gethostname().split(".")[0]
        compare_ref = f"refs/heads/node/{host}"
        candidate_paths: set[str] = set()
        for line in diff_chk.stdout.splitlines():
            if len(line) >= 3:
                candidate_paths.add(line[3:].split(" -> ")[-1].strip())
        cmp_chk = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", compare_ref],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if cmp_chk.returncode == 0:
            mb_proc = subprocess.run(
                ["git", "merge-base", compare_ref, "HEAD"],
                cwd=str(wt_path),
                capture_output=True,
                text=True,
                timeout=5,
            )
            if mb_proc.returncode == 0 and mb_proc.stdout.strip():
                br_diff = subprocess.run(
                    ["git", "diff", "--name-only", mb_proc.stdout.strip(), "HEAD"],
                    cwd=str(wt_path),
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if br_diff.returncode == 0:
                    for p in br_diff.stdout.splitlines():
                        if p.strip():
                            candidate_paths.add(p.strip())
        if candidate_paths:
            from common.stale_overwrite import detect_stale_overwrites
            stale_hits = detect_stale_overwrites(
                str(wt_path),
                sorted(candidate_paths),
                staged=False,
                compare_ref=compare_ref,
            )
            if stale_hits:
                summary = "; ".join(h.format_summary() for h in stale_hits[:3])
                raise ValueError(
                    f"Refusing promote_worktree: stale overwrite or mass-shrink detected ({summary}). "
                    "Re-sync worktree with latest changes or set PIXOS_COMMIT_FORCE=1 to override."
                )

    def _git_identity_args(cwd_path: Path) -> List[str]:
        extra: List[str] = []
        for key, fallback in (("user.name", "PiX OS Agent"), ("user.email", "agent@pixos.local")):
            chk = subprocess.run(
                ["git", "config", "--get", key],
                cwd=str(cwd_path), capture_output=True, text=True, timeout=5, check=False,
            )
            if chk.returncode != 0 or not (chk.stdout or "").strip():
                extra.extend(["-c", f"{key}={fallback}"])
        return extra

    if diff_chk.stdout.strip():
        ckpt_msg = (commit_msg.strip() if (commit_msg or "").strip()
                    else peek_queued_message(str(wt_path))
                    or "chore(promote): sync before merge")
        ckpt_msg = _promote_attrib(ckpt_msg)
        add_proc = subprocess.run(["git", "add", "-A"], cwd=str(wt_path), capture_output=True, text=True, check=False)
        if add_proc.returncode != 0:
            raise ValueError(
                f"Failed staging changes in {wt_path}: {(add_proc.stderr or add_proc.stdout or '').strip()[:300]}"
            )
        id_args = _git_identity_args(wt_path)
        c_proc = subprocess.run(
            ["git", *id_args, "commit", "-m", ckpt_msg],
            cwd=str(wt_path), capture_output=True, text=True, check=False,
        )
        if c_proc.returncode != 0:
            raise ValueError(
                f"Failed committing changes in {wt_path} before merge: "
                f"{(c_proc.stderr or c_proc.stdout or '').strip()[:300]}"
            )
        if ckpt_msg != "chore(promote): sync before merge":
            # The prose landed in the branch; drop the queue copy so a
            # later auto pass does not repeat it as a checkpoint.
            clear_queued_message(str(wt_path))
        if (wt_path / ".jj").is_dir():
            jj_bin = shutil.which("jj")
            if jj_bin:
                subprocess.run([jj_bin, "git", "import"], cwd=str(wt_path),
                               capture_output=True, timeout=10, check=False)

    # 3. Determine target branch in top_path
    if not target_branch:
        cur_top_br = repo_branch(str(top_path))
        if cur_top_br and cur_top_br != wt_branch:
            target_branch = cur_top_br
        else:
            host_lane = f"node/{socket.gethostname().split('.')[0]}"
            for fallback in (host_lane, "node/tp", "main", "master"):
                chk = subprocess.run(["git", "rev-parse", "--verify", fallback], cwd=str(top_path), capture_output=True, timeout=5)
                if chk.returncode == 0:
                    target_branch = fallback
                    break
        if not target_branch:
            target_branch = "main"

    # 4. Merge into target_branch (attaching detached HEAD cleanly if colocated with jj)
    autostashed = False
    cur_top_br = repo_branch(str(top_path))
    if cur_top_br != target_branch:
        head_proc = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=str(top_path), capture_output=True, text=True, timeout=5)
        tgt_proc = subprocess.run(["git", "rev-parse", "--verify", f"refs/heads/{target_branch}"], cwd=str(top_path), capture_output=True, text=True, timeout=5)
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
        tgt_sha = tgt_proc.stdout.strip() if tgt_proc.returncode == 0 else ""
        attached = False
        if head_sha and tgt_sha:
            if head_sha == tgt_sha:
                s_proc = subprocess.run(["git", "symbolic-ref", "HEAD", f"refs/heads/{target_branch}"], cwd=str(top_path), capture_output=True, text=True, timeout=5)
                attached = s_proc.returncode == 0
            else:
                anc_proc = subprocess.run(["git", "merge-base", "--is-ancestor", tgt_sha, head_sha], cwd=str(top_path), capture_output=True, timeout=5)
                if anc_proc.returncode == 0:
                    subprocess.run(["git", "update-ref", f"refs/heads/{target_branch}", head_sha], cwd=str(top_path), capture_output=True, timeout=5)
                    s_proc = subprocess.run(["git", "symbolic-ref", "HEAD", f"refs/heads/{target_branch}"], cwd=str(top_path), capture_output=True, text=True, timeout=5)
                    attached = s_proc.returncode == 0
        if not attached:
            co_proc = subprocess.run(["git", "checkout", target_branch], cwd=str(top_path), capture_output=True, text=True, timeout=10)
            if co_proc.returncode != 0 and ("overwritten by checkout" in co_proc.stderr or "local changes" in co_proc.stderr):
                st_proc = subprocess.run(["git", "stash", "push", "-m", "pixos-promote-autostash"], cwd=str(top_path), capture_output=True, text=True, timeout=15)
                if st_proc.returncode == 0 and "No local changes" not in st_proc.stdout:
                    autostashed = True
                    co_proc = subprocess.run(["git", "checkout", target_branch], cwd=str(top_path), capture_output=True, text=True, timeout=10)
            if co_proc.returncode != 0:
                if autostashed:
                    subprocess.run(["git", "stash", "pop"], cwd=str(top_path), capture_output=True, timeout=15, check=False)
                raise ValueError(f"Cannot checkout target branch {target_branch} in {top_path}: {co_proc.stderr.strip()}")

    merge_cmd = ["git", "merge"]
    if squash:
        merge_cmd.append("--squash")
    merge_cmd.append(wt_branch)
    msg = commit_msg or f"merge(worktree): promote {wt_branch} into {target_branch}"
    msg = _promote_attrib(msg)
    if not squash:
        merge_cmd.extend(["-m", msg])

    m_proc = subprocess.run(merge_cmd, cwd=str(top_path), capture_output=True, text=True, timeout=30)
    if m_proc.returncode != 0 and not autostashed and (
        "overwritten by merge" in m_proc.stderr or "stash them before you merge" in m_proc.stderr
    ):
        st_proc = subprocess.run(["git", "stash", "push", "-m", "pixos-promote-autostash"], cwd=str(top_path), capture_output=True, text=True, timeout=15)
        if st_proc.returncode == 0 and "No local changes" not in st_proc.stdout:
            autostashed = True
            m_proc = subprocess.run(merge_cmd, cwd=str(top_path), capture_output=True, text=True, timeout=30)

    if m_proc.returncode != 0:
        if autostashed:
            subprocess.run(["git", "stash", "pop"], cwd=str(top_path), capture_output=True, timeout=15, check=False)
        raise ValueError(f"Merge conflict or failure merging {wt_branch} into {target_branch}: {m_proc.stderr.strip() or m_proc.stdout.strip()}")

    if squash:
        id_args = _git_identity_args(top_path)
        sq_proc = subprocess.run(
            ["git", *id_args, "commit", "-m", msg],
            cwd=str(top_path), capture_output=True, text=True, check=False,
        )
        if sq_proc.returncode != 0:
            raise ValueError(
                f"Failed creating squash commit in {top_path}: "
                f"{(sq_proc.stderr or sq_proc.stdout or '').strip()[:300]}"
            )

    if autostashed:
        pop = subprocess.run(["git", "stash", "pop"], cwd=str(top_path), capture_output=True, text=True, timeout=15, check=False)
        stash_left = subprocess.run(["git", "stash", "list"], cwd=str(top_path), capture_output=True, text=True, timeout=10, check=False)
        if pop.returncode != 0 or "pixos-promote-autostash" in (stash_left.stdout or ""):
            raise ValueError(
                "Promote merged but autostash restore failed; your pre-promote "
                f"changes remain stashed in {top_path}: {(pop.stderr or pop.stdout or '').strip()[:300]}")

    # If target_branch is a host lane (e.g. node/tp) and 'main' is an ancestor of HEAD,
    # fast-forward 'main' so trunk and live checkout remain aligned.
    if target_branch != "main":
        main_chk = subprocess.run(["git", "rev-parse", "--verify", "refs/heads/main"], cwd=str(top_path), capture_output=True, text=True, timeout=5)
        if main_chk.returncode == 0:
            anc = subprocess.run(["git", "merge-base", "--is-ancestor", "refs/heads/main", "HEAD"], cwd=str(top_path), capture_output=True, timeout=5)
            if anc.returncode == 0:
                subprocess.run(["git", "update-ref", "refs/heads/main", "HEAD"], cwd=str(top_path), capture_output=True, timeout=5, check=False)

    # Keep colocated Jujutsu (.jj) in top_path synchronized with the newly
    # merged commit so the next git+ auto pass does not rewind target_branch.
    if (top_path / ".jj").is_dir():
        jj_bin = shutil.which("jj")
        if jj_bin:
            subprocess.run([jj_bin, "git", "import"], cwd=str(top_path),
                           capture_output=True, timeout=10, check=False)

    # Snapshot the claim BEFORE auto_prune/release removes it.
    claim_entry: Optional[Dict[str, Any]] = None
    try:
        reg = load_registry()
        raw_claim = (reg.get("claims") or {}).get(str(wt_path))
        if isinstance(raw_claim, dict):
            claim_entry = dict(raw_claim)
    except Exception:
        claim_entry = None

    pruned = False
    symlink_bridge: Optional[str] = None
    if auto_prune:
        if wt_path.exists():
            post_chk = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(wt_path), capture_output=True, text=True, timeout=5, check=False,
            )
            if post_chk.returncode == 0 and post_chk.stdout.strip():
                raise ValueError(
                    f"Refusing to prune {wt_path}: worktree still has uncommitted changes"
                )
        try:
            remove_worktree(str(wt_path), force=True, delete_branch=True, repo_dir=top_path)
            pruned = True
            if rehome and not (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("PIX_TEST")):
                try:
                    # Install Symlink Bridge: wt_path -> top_path
                    # Preserves toolchain legs for the running agent process so that
                    # tools do not fail with "workspace root is invalid: No such file or directory (os error 2)".
                    # Skipped under pytest: tests assert physical removal, and no
                    # live agent needs its legs preserved.
                    if not wt_path.exists() and not wt_path.is_symlink():
                        wt_path.parent.mkdir(parents=True, exist_ok=True)
                        os.symlink(str(top_path), str(wt_path))
                        symlink_bridge = str(wt_path)
                except Exception:
                    pass
        except Exception:
            pass

    notify_waybar_worktree()
    # Promotion ledger (Approach 3): persist attribution at success time
    # so "who landed what" survives claim release + prune. Written only
    # here, never on merge failure (failures raise above this point).
    promotion: Optional[Dict[str, Any]] = None
    try:
        slug = wt_path.name
        wt_sha = ""
        tgt_sha = ""
        try:
            r = subprocess.run(["git", "rev-parse", "--verify", wt_branch],
                               cwd=str(top_path), capture_output=True,
                               text=True, timeout=5)
            if r.returncode == 0:
                wt_sha = r.stdout.strip()
        except Exception:
            pass
        try:
            r = subprocess.run(["git", "rev-parse", "--verify", "HEAD"],
                               cwd=str(top_path), capture_output=True,
                               text=True, timeout=5)
            if r.returncode == 0:
                tgt_sha = r.stdout.strip()
        except Exception:
            pass
        files_changed: List[str] = []
        try:
            if tgt_sha:
                diff_cmd = ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", tgt_sha]
                dr = subprocess.run(diff_cmd, cwd=str(top_path), capture_output=True, text=True, timeout=5)
                if dr.returncode == 0:
                    files_changed = [line.strip() for line in dr.stdout.splitlines() if line.strip()]
        except Exception:
            pass
        promotion = record_promotion({
            "slug": slug,
            "worktree": str(wt_path),
            "branch": wt_branch,
            "session": (claim_entry or {}).get("session") or session_identity(),
            "hat": (claim_entry or {}).get("hat"),
            "task_id": (claim_entry or {}).get("task_id"),
            "target_branch": target_branch,
            "worktree_sha": wt_sha,
            "target_sha": tgt_sha,
            "files_changed": files_changed,
            "promoted_at": int(time.time()),
        })
    except Exception:
        promotion = None
    try:
        from common.run_ledger import record_worktree_event
        _tgt_sha = (promotion or {}).get("target_sha") or (promotion or {}).get("worktree_sha") or ""
        record_worktree_event(
            worktree=str(wt_path),
            wt_slug=wt_path.name,
            exit_status="promoted",
            exit_summary=f"promoted to {target_branch} ({_tgt_sha[:8]})",
        )
    except Exception:
        pass
    try:
        from pixie.mesh_client import publish_worktree_lease
        publish_worktree_lease(
            slug=wt_path.name,
            branch=wt_branch,
            head_commit=(promotion or {}).get("target_sha") or (promotion or {}).get("worktree_sha") or "",
            hat=(claim_entry or {}).get("hat") or "developer",
            agent_id=(claim_entry or {}).get("session") or "",
            status="released",
        )
    except Exception:
        pass
    result: Dict[str, Any] = {
        "success": True,
        "worktree": str(wt_path),
        "branch": wt_branch,
        "target_branch": target_branch,
        "squash": squash,
        "pruned": pruned,
    }
    if promotion is not None:
        result["promotion"] = promotion
    if pruned and rehome and not (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("PIX_TEST")):
        # The caller's cwd may have just been deleted. Point it at the
        # live checkout and re-establish its claim/hat environment so
        # the session keeps working instead of becoming a husk.
        # Skipped under pytest: the runner's pane is the current tmux
        # pane, so send-keys would dump `cd` into the test terminal.
        live = str(top_path)
        try:
            os.chdir(live)
        except Exception:
            pass
        try:
            prev_claim: Optional[Dict[str, Any]] = None
            try:
                data = load_registry()
                prev_claim = (data.get("claims") or {}).get(str(wt_path))
            except Exception:
                prev_claim = None
            claim(live,
                  hat=(prev_claim or {}).get("hat"),
                  task_id=(prev_claim or {}).get("task_id"),
                  session_id=(prev_claim or {}).get("session_id"),
                  force=True)
            cur_sess = session_identity()
            # Resolve the live worker PID (tmux pane for this session) so
            # the followup entry tracks the worker, not this spawner CLI.
            worker_pid = resolve_worker_pid(
                session_id=(prev_claim or {}).get("session_id"),
                tmux_session=os.environ.get("TMUX_PANE") or cur_sess,
                fallback_pid=os.getpid(),
            )
            set_followup_claim(
                path=live,
                session=cur_sess,
                privilege="read-only",
                historical_subject=(prev_claim or {}).get("subject"),
                historical_paths=files_changed,
                symlink_bridge=symlink_bridge,
                hat=(prev_claim or {}).get("hat"),
                task_id=(prev_claim or {}).get("task_id"),
                session_id=(prev_claim or {}).get("session_id"),
                force=True,
                worker_pid=worker_pid,
                tmux_session=os.environ.get("TMUX_PANE") or cur_sess,
            )
            result["claim_rehomed"] = True
            result["followup_privilege"] = "read-only"
        except Exception as e:
            result["claim_rehomed"] = False
            result["claim_rehome_error"] = str(e)[:160]
        try:
            from hat.projection import project_hat_environment
            hat_name = (prev_claim or {}).get("hat") or "developer"
            sess = session_identity()
            proj = project_hat_environment(live, hat_name=hat_name,
                                           session_name=sess)
            result["hat_reprojected"] = bool(proj.get("ok", True))
        except Exception as e:
            result["hat_reprojected"] = False
            result["hat_reproject_error"] = str(e)[:160]
        # Synchronize Tmux pane options and active interactive shells
        try:
            cur_sess = session_identity()
            tmux_bin = shutil.which("tmux")
            if tmux_bin and (cur_sess or os.environ.get("TMUX_PANE")) \
                    and not (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("PIX_TEST")):
                tmux_env = os.environ.get("TMUX", "")
                sock = tmux_env.split(",")[0] if tmux_env else None
                tmux_cmd = [tmux_bin, "-S", sock] if (sock and os.path.exists(sock)) else [tmux_bin]
                target = os.environ.get("TMUX_PANE") or cur_sess

                subprocess.run(tmux_cmd + ["set-option", "-p", "-t", target, "@worktree", live],
                               capture_output=True, timeout=3, check=False)
                subprocess.run(tmux_cmd + ["set-option", "-p", "-t", target, "@worktree_slug", ""],
                               capture_output=True, timeout=3, check=False)

                # Check foreground command: only send `cd` if it's a bare interactive shell,
                # NEVER if it's an AI harness or running program.
                cmd_proc = subprocess.run(
                    tmux_cmd + ["display-message", "-p", "-t", target, "#{pane_current_command}"],
                    capture_output=True, text=True, timeout=3, check=False
                )
                fg_cmd = (cmd_proc.stdout or "").strip().lower()
                if fg_cmd in ("bash", "zsh", "sh", "fish"):
                    import shlex as _shlex
                    subprocess.run(
                        tmux_cmd + ["send-keys", "-t", target, f"cd {_shlex.quote(live)}", "Enter"],
                        capture_output=True, timeout=3, check=False
                    )
        except Exception:
            pass
        result["rehome_to"] = live
        result["worktree_removed"] = True
        if symlink_bridge:
            result["symlink_bridge"] = symlink_bridge
    return result


def _locked_worktree_paths(top: Optional[str] = None) -> set:
    """Paths flagged `locked` in `git worktree list --porcelain`."""
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=top or ".", capture_output=True, text=True, timeout=10,
            check=False)
    except Exception:
        return set()
    locked: set = set()
    cur = ""
    for ln in proc.stdout.splitlines():
        if ln.startswith("worktree "):
            cur = ln.split(" ", 1)[1].strip()
        elif ln.strip().split(" ", 1)[0] == "locked" and cur:
            # `locked` or `locked <reason>` (e.g. `locked initializing`).
            locked.add(cur)
            cur = ""
    return locked


def prune_stale_worktrees(
    repo_dir: Optional[Path] = None,
    dry_run: bool = False,
    ttl_sec: int = 86400,
) -> Dict[str, Any]:
    """Prune merged or dead worktrees from the <repo>/wt pool."""
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top:
        return {"pruned": [], "errors": ["not a git repo"], "dry_run": dry_run}
    top_path = Path(top)

    if not dry_run:
        subprocess.run(["git", "worktree", "prune"], cwd=top, capture_output=True, timeout=5)

    pool = worktree_pool_dir(top_path)
    if not pool.exists():
        return {"pruned": [], "errors": [], "dry_run": dry_run}

    wts = list_worktrees(top_path)
    now = time.time()
    pruned = []
    errors = []
    locked_paths = _locked_worktree_paths(top)

    baseline = get_baseline_branch(top_path)
    merged_res = subprocess.run(
        ["git", "branch", "--merged", baseline],
        cwd=top, capture_output=True, text=True, timeout=5
    )
    merged_branches = {ln.strip().lstrip("*+ ") for ln in merged_res.stdout.splitlines() if ln.strip()}

    for wt in wts:
        if not wt.get("in_pool"):
            continue
        wt_path = Path(wt["path"])
        slug = wt.get("slug")
        branch = wt.get("branch", "").replace("refs/heads/", "")

        should_prune = False
        reason = ""

        claim = wt.get("claim")
        claim_hold = bool(claim) and claim_state(claim) != "dead"
        agent_busy = False
        try:
            agent_busy = bool(
                get_worktree_agent_status(wt_path, slug=slug).get("running"))
        except Exception:
            agent_busy = False

        if agent_busy:
            # A live agent session is parked in this worktree: never
            # pull the directory out from under it, merged or not.
            continue

        if str(wt_path) in locked_paths or str(wt_path.resolve()) in locked_paths:
            # Admin-locked worktree (e.g. task checkout under review):
            # never reap, even when merged or idle.
            continue

        if branch and branch in merged_branches and branch not in ("main", "master") and not branch.startswith("node/"):
            # Merge into the node/<host> lane baseline is the explicit
            # completion signal: the work landed, so the worktree is
            # collectible even when a (possibly stale-holder) claim row
            # still exists.
            should_prune = True
            reason = f"branch '{branch}' merged into {baseline}"
        elif claim_hold:
            continue
        else:
            try:
                mtime = wt_path.stat().st_mtime
                age = now - mtime
                if age > ttl_sec:
                    should_prune = True
                    reason = f"claim inactive and age {int(age)}s > {ttl_sec}s"
            except (FileNotFoundError, PermissionError):
                pass

        if should_prune:
            is_unmerged = bool(
                branch and branch not in merged_branches
                and branch not in ("main", "master")
                and not branch.startswith("node/")
            )
            rescued_dirty = False
            archived_ref = ""
            if not dry_run:
                try:
                    # Zero-data-loss guard: snapshot any dirty changes and archive
                    # unmerged branch refs to refs/archive/wt/* before deletion.
                    st_chk = subprocess.run(
                        ["git", "--no-optional-locks", "status", "--porcelain"],
                        cwd=str(wt_path), capture_output=True, text=True, timeout=5, check=False,
                    )
                    if st_chk.returncode == 0 and st_chk.stdout.strip():
                        subprocess.run(["git", "add", "-A"], cwd=str(wt_path), capture_output=True, timeout=10, check=False)
                        c_res = subprocess.run(
                            ["git", "commit", "-m", f"chore(rescue): snapshot dirty worktree {slug} before prune"],
                            cwd=str(wt_path), capture_output=True, text=True, timeout=10, check=False,
                        )
                        rescued_dirty = (c_res.returncode == 0)
                    if branch and (is_unmerged or rescued_dirty):
                        cand_ref = f"refs/archive/wt/{slug}-{int(now)}"
                        arc_res = subprocess.run(
                            ["git", "update-ref", cand_ref, f"refs/heads/{branch}"],
                            cwd=top, capture_output=True, text=True, timeout=5, check=False,
                        )
                        if arc_res.returncode == 0:
                            archived_ref = cand_ref
                    remove_worktree(str(wt_path), force=True, delete_branch=True, repo_dir=top_path)
                    entry = {"slug": slug, "path": str(wt_path), "reason": reason}
                    if rescued_dirty:
                        entry["rescued_dirty"] = True
                    if archived_ref:
                        entry["archived_ref"] = archived_ref
                    pruned.append(entry)
                except Exception as e:
                    errors.append(f"Failed pruning {slug}: {e}")
            else:
                entry = {"slug": slug, "path": str(wt_path), "reason": reason}
                if is_unmerged:
                    entry["would_archive"] = f"refs/archive/wt/{slug}-{int(now)}"
                pruned.append(entry)

    if pruned:
        notify_waybar_worktree()

    return {"pruned": pruned, "errors": errors, "dry_run": dry_run}


def get_baseline_branch(top_path: Path) -> str:
    """Determine the host baseline branch (e.g. node/tp, fallback to main)."""
    try:
        host = socket.gethostname().split(".")[0].lower()
        node_br = f"node/{host}"
        r = subprocess.run(["git", "rev-parse", "--verify", f"refs/heads/{node_br}"],
                           cwd=str(top_path), capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            return node_br
    except Exception:
        pass
    try:
        r = subprocess.run(["git", "rev-parse", "--verify", "refs/heads/main"],
                           cwd=str(top_path), capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            return "main"
    except Exception:
        pass
    return "HEAD"


def audit_worktrees(
    repo_dir: Optional[Path] = None,
    baseline_ref: Optional[str] = None,
    include_fleet: bool = False,
) -> Dict[str, Any]:
    """Audit worktree checkouts and branch refs across pixos and misplaced locations."""
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top:
        top = os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos"))
    top_path = Path(top).resolve()

    baseline = baseline_ref or get_baseline_branch(top_path)

    items: List[Dict[str, Any]] = []
    seen_branches = set()
    seen_paths = set()

    user_home = top_path.parent if (top_path.parent / "wt").is_dir() else get_user_home()
    misplaced_pool = user_home / "wt"
    if misplaced_pool.is_dir() and misplaced_pool.resolve() != (top_path / "wt").resolve():
        for d in sorted(misplaced_pool.iterdir()):
            if d.is_dir() and (d / ".git").exists():
                slug = d.name
                path_str = str(d.resolve())
                seen_paths.add(path_str)
                dirty = False
                unmerged_n = 0
                summary = ""
                branch = repo_branch(path_str)
                try:
                    st = subprocess.run(["git", "status", "--porcelain"], cwd=path_str, capture_output=True, text=True, timeout=5)
                    dirty = bool(st.stdout.strip())
                    lg = subprocess.run(["git", "log", "-n", "1", "--oneline"], cwd=path_str, capture_output=True, text=True, timeout=5)
                    summary = lg.stdout.strip()
                    revs = subprocess.run(["git", "rev-list", "--count", "main..HEAD"], cwd=path_str, capture_output=True, text=True, timeout=5)
                    if revs.returncode == 0 and revs.stdout.strip().isdigit():
                        unmerged_n = int(revs.stdout.strip())
                except Exception:
                    pass

                items.append({
                    "slug": slug,
                    "branch": branch,
                    "path": path_str,
                    "classification": "MISPLACED_REPO",
                    "repo": "dotfiles",
                    "unmerged_commits": unmerged_n,
                    "dirty": dirty,
                    "commit_summary": summary,
                    "action_recommendation": f"agent work reconcile --rescue-misplaced {slug}",
                })

    # 2. Scan on-disk worktrees in canonical pixos repo
    wts = list_worktrees(top_path)
    for wt in wts:
        path_str = wt.get("path")
        if not path_str:
            continue
        # Skip the primary repository root itself
        if Path(path_str).resolve() == top_path.resolve():
            continue
        if path_str in seen_paths:
            continue
        seen_paths.add(path_str)
        slug = wt.get("slug") or Path(path_str).name
        branch = wt.get("branch", "").replace("refs/heads/", "")
        if branch:
            seen_branches.add(branch)

        dirty = wt.get("dirty", False)
        unmerged_n = 0
        summary = wt.get("commit_msg") or ""

        # Check merge status against baseline
        is_merged = False
        try:
            r = subprocess.run(["git", "merge-base", "--is-ancestor", branch, baseline],
                               cwd=str(top_path), capture_output=True, timeout=5)
            is_merged = (r.returncode == 0)
            if not is_merged:
                revs = subprocess.run(["git", "rev-list", "--count", f"{baseline}..{branch}"],
                                      cwd=str(top_path), capture_output=True, text=True, timeout=5)
                if revs.returncode == 0 and revs.stdout.strip().isdigit():
                    unmerged_n = int(revs.stdout.strip())
        except Exception:
            pass

        classification = "MERGED" if (is_merged and not dirty) else "UNMERGED_WITH_WORKTREE"
        rec = "agent work reconcile --prune-merged" if classification == "MERGED" else f"agent work done {slug} --prune"

        items.append({
            "slug": slug,
            "branch": branch,
            "path": path_str,
            "classification": classification,
            "repo": "pixos",
            "unmerged_commits": unmerged_n,
            "dirty": dirty,
            "commit_summary": summary,
            "action_recommendation": rec,
        })

    # 3. Scan git branch references for ORPHANED_BRANCH / MERGED_BRANCH
    try:
        refs_proc = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short)|%(objectname)|%(committerdate:raw)",
             "refs/heads/"],
            cwd=str(top_path), capture_output=True, text=True, timeout=5
        )
        for line in refs_proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("|")
            br_name = parts[0]
            if br_name in seen_branches:
                continue
            if br_name in ("main", "master") or br_name.startswith("node/"):
                seen_branches.add(br_name)
                continue
            seen_branches.add(br_name)

            slug = br_name.replace("wt/", "").replace("agent/", "")
            is_merged = False
            unmerged_n = 0
            summary = ""
            try:
                r = subprocess.run(["git", "merge-base", "--is-ancestor", br_name, baseline],
                                   cwd=str(top_path), capture_output=True, timeout=5)
                is_merged = (r.returncode == 0)
                if not is_merged:
                    revs = subprocess.run(["git", "rev-list", "--count", f"{baseline}..{br_name}"],
                                          cwd=str(top_path), capture_output=True, text=True, timeout=5)
                    if revs.returncode == 0 and revs.stdout.strip().isdigit():
                        unmerged_n = int(revs.stdout.strip())
                lg = subprocess.run(["git", "log", "-n", "1", "--oneline", br_name],
                                    cwd=str(top_path), capture_output=True, text=True, timeout=5)
                summary = lg.stdout.strip()
            except Exception:
                pass

            classification = "MERGED_BRANCH" if is_merged else "ORPHANED_BRANCH"
            rec = "agent work reconcile --prune-merged" if is_merged else f"agent work reconcile --promote {slug}"

            items.append({
                "slug": slug,
                "branch": br_name,
                "path": None,
                "classification": classification,
                "repo": "pixos",
                "unmerged_commits": unmerged_n,
                "dirty": False,
                "commit_summary": summary,
                "action_recommendation": rec,
            })
    except Exception:
        pass

    # 4. Include cluster-wide remote fleet worktrees via Zenoh mesh
    if include_fleet:
        try:
            from pixie import mesh_client
            fw = mesh_client.query_fleet_worktrees()
            replies = fw.get("replies") or []
            local_host = socket.gethostname().split(".")[0].lower()
            now_ts = time.time()
            for rep in replies:
                entries = rep if isinstance(rep, list) else [rep]
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    node = (entry.get("claimed_by_node") or entry.get("node") or "").lower()
                    if node and node != local_host:
                        slug = entry.get("slug") or "unknown"
                        up_at = float(entry.get("updated_at") or 0)
                        is_stale = (now_ts - up_at) > 900 if up_at > 0 else True
                        items.append({
                            "slug": slug,
                            "branch": entry.get("branch") or f"wt/{slug}",
                            "path": f"remote:{node}/wt/{slug}",
                            "classification": "REMOTE_STALE" if is_stale else "REMOTE_CLAIMED",
                            "remote_node": node,
                            "active_hat": entry.get("active_hat", "developer"),
                            "agent_id": entry.get("agent_id", ""),
                            "stale_sec": int(now_ts - up_at) if up_at > 0 else -1,
                            "repo": "fleet",
                            "unmerged_commits": 1,
                            "dirty": bool(entry.get("dirty", False)),
                            "commit_summary": f"Remote worktree on {node} ({entry.get('status', 'active')})",
                            "action_recommendation": f"agent work reconcile --rescue-remote {node} {slug}" if is_stale else "active remote agent",
                        })
        except Exception:
            pass

    unmerged_items = [it for it in items if it["classification"] in ("UNMERGED_WITH_WORKTREE", "ORPHANED_BRANCH", "MISPLACED_REPO", "REMOTE_STALE")]
    merged_items = [it for it in items if it["classification"] in ("MERGED", "MERGED_BRANCH")]

    return {
        "repo": str(top_path),
        "baseline_branch": baseline,
        "total_candidates": len(items),
        "unmerged_count": len(unmerged_items),
        "merged_count": len(merged_items),
        "misplaced_count": len([it for it in items if it["classification"] == "MISPLACED_REPO"]),
        "orphaned_count": len([it for it in items if it["classification"] == "ORPHANED_BRANCH"]),
        "remote_stale_count": len([it for it in items if it["classification"] == "REMOTE_STALE"]),
        "items": items,
    }


def sweep_dead_symlink_bridges(repo_dir: Optional[Union[str, Path]] = None, dry_run: bool = False) -> List[str]:
    """Scan wt/ for symlink bridges whose owning session is dead or missing, and safely unlink them."""
    top = repo_toplevel(str(repo_dir) if repo_dir else None) or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos"))
    top_path = Path(top).resolve()
    pool_dir = top_path / "wt"
    if not pool_dir.is_dir():
        return []

    swept: List[str] = []
    data = load_registry()
    claims = data.get("claims") or {}
    followups = data.get("followups") or {}

    for p in pool_dir.iterdir():
        if not p.is_symlink():
            continue
        try:
            resolved = p.resolve()
            if resolved != top_path:
                continue

            # Check if any live claim or followup owns this symlink bridge
            alive = False
            slug = p.name

            # Check followups
            for sess_id, f_entry in followups.items():
                if not isinstance(f_entry, dict):
                    continue
                bridge = f_entry.get("symlink_bridge")
                if bridge and (bridge == str(p) or Path(bridge).name == slug):
                    if claim_state(f_entry) == "live":
                        alive = True
                        break

            # Check primary claims
            if not alive:
                cl = claims.get(str(p))
                if cl and claim_state(cl) == "live":
                    alive = True

            if not alive:
                if not dry_run:
                    p.unlink()
                swept.append(str(p))
        except Exception:
            pass

    return swept


ARCHIVE_REF_TTL_SEC = 30 * 86400


def prune_archive_refs(
    repo_dir: Optional[Path] = None,
    dry_run: bool = False,
    ttl_sec: float = ARCHIVE_REF_TTL_SEC,
) -> Dict[str, Any]:
    """Delete refs/archive/wt/* older than ttl_sec (30d default).

    Returns {"pruned": [...], "kept": [...], "errors": [...]}.
    Age comes from the ref's committer/creator date; unparseable
    refs are kept (never deleted on uncertainty).
    """
    top = repo_toplevel(str(repo_dir) if repo_dir else None) or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos"))
    top_path = Path(top).resolve()
    now = time.time()
    pruned: List[str] = []
    kept: List[str] = []
    errors: List[str] = []
    try:
        proc = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname)%09%(creatordate:unix)",
             "refs/archive/wt/"],
            cwd=str(top_path), capture_output=True, text=True, timeout=15)
    except Exception as e:
        return {"pruned": [], "kept": [], "errors": [f"for-each-ref failed: {e}"],
                "success": False}
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if err:
            return {"pruned": [], "kept": [], "errors": [err], "success": False}
        return {"pruned": [], "kept": [], "errors": [], "success": True}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        ref = parts[0].strip()
        if not ref.startswith("refs/archive/wt/"):
            continue
        age: Optional[float] = None
        if len(parts) > 1 and parts[1].strip().lstrip("-").isdigit():
            try:
                age = now - float(parts[1].strip())
            except ValueError:
                age = None
        if age is None:
            kept.append(ref)
            continue
        if age < ttl_sec:
            kept.append(ref)
            continue
        if dry_run:
            pruned.append(ref)
            continue
        d = subprocess.run(["git", "update-ref", "-d", ref],
                           cwd=str(top_path), capture_output=True, text=True)
        if d.returncode == 0:
            pruned.append(ref)
        else:
            errors.append(f"Failed deleting {ref}: {d.stderr.strip()}")
            kept.append(ref)
    return {"pruned": pruned, "kept": kept, "errors": errors,
            "success": len(errors) == 0}


def reconcile_worktrees(
    action: str,
    target: Optional[str] = None,
    repo_dir: Optional[Path] = None,
    dry_run: bool = False,
    remote_node: Optional[str] = None,
    reap: bool = False,
    ttl_sec: float = ARCHIVE_REF_TTL_SEC,
) -> Dict[str, Any]:
    """Execute reconciliation operations on audited worktrees and orphaned branches."""
    top = repo_toplevel(str(repo_dir) if repo_dir else None) or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos"))
    top_path = Path(top).resolve()
    baseline = get_baseline_branch(top_path)

    # 1. Action: prune_merged
    if action == "prune_merged":
        _reap_holderless_git_lock(top_path)
        _reap_holderless_git_lock(top_path, "packed-refs.lock", min_age_sec=60.0)
        audit = audit_worktrees(top_path, baseline_ref=baseline)
        pruned_branches = []
        pruned_wts = []
        errors = []
        for it in audit["items"]:
            if it["classification"] == "MERGED_BRANCH":
                br = it["branch"]
                if not dry_run:
                    r = subprocess.run(["git", "branch", "-D", br], cwd=str(top_path), capture_output=True, text=True)
                    if r.returncode == 0:
                        pruned_branches.append(br)
                    else:
                        errors.append(f"Failed deleting branch {br}: {r.stderr.strip()}")
                else:
                    pruned_branches.append(br)
            elif it["classification"] == "MERGED" and it.get("path"):
                slug = it["slug"]
                if not dry_run:
                    try:
                        remove_worktree(it["path"], force=True, delete_branch=True, repo_dir=top_path)
                        pruned_wts.append(slug)
                    except Exception as e:
                        errors.append(f"Failed removing worktree {slug}: {e}")
                else:
                    pruned_wts.append(slug)
        # Sweep orphaned symlink bridges in wt/ whose session is dead
        swept = sweep_dead_symlink_bridges(top_path, dry_run=dry_run)
        for s in swept:
            pruned_wts.append(f"{Path(s).name} (symlink bridge)")
        if not dry_run:
            subprocess.run(["git", "worktree", "prune"], cwd=str(top_path), capture_output=True)
            notify_waybar_worktree()
        return {
            "action": "prune_merged",
            "dry_run": dry_run,
            "pruned_branches": pruned_branches,
            "pruned_worktrees": pruned_wts,
            "errors": errors,
            "success": len(errors) == 0,
        }

    # 2. Action: rescue_misplaced
    if action == "rescue_misplaced":
        if not target:
            raise ValueError("rescue_misplaced requires target slug")
        user_home = top_path.parent if (top_path.parent / "wt").is_dir() else get_user_home()
        misplaced_pool = user_home / "wt"
        src_dir = None
        if misplaced_pool.is_dir():
            for cand in misplaced_pool.iterdir():
                if cand.name == target or target in cand.name:
                    src_dir = cand
                    break

        branch_name = target if target.startswith("wt/") else f"wt/{target}"
        has_branch = False
        if not src_dir:
            chk = subprocess.run(["git", "rev-parse", "--verify", branch_name], cwd=str(user_home), capture_output=True, text=True)
            if chk.returncode == 0:
                has_branch = True

        if not src_dir and not has_branch:
            raise ValueError(f"Could not find misplaced worktree or branch for '{target}' in {user_home}")

        if dry_run:
            return {
                "action": "rescue_misplaced",
                "dry_run": True,
                "source": str(src_dir) if src_dir else f"{user_home} ({branch_name})",
                "target_repo": str(top_path),
                "message": f"Would export commits from {src_dir or branch_name} and apply to {top_path}/wt/{target}",
            }

        patch_dir = tempfile.mkdtemp(prefix="pixos_rescue_")
        try:
            if src_dir:
                fp = subprocess.run(["git", "format-patch", "main..HEAD", "-o", patch_dir],
                                    cwd=str(src_dir), capture_output=True, text=True)
            else:
                fp = subprocess.run(["git", "format-patch", f"main..{branch_name}", "-o", patch_dir],
                                    cwd=str(user_home), capture_output=True, text=True)

            patches = sorted(Path(patch_dir).glob("*.patch"))
            if not patches and src_dir:
                st = subprocess.run(["git", "status", "--porcelain"], cwd=str(src_dir), capture_output=True, text=True)
                if st.stdout.strip():
                    diff_file = Path(patch_dir) / "dirty.patch"
                    with open(diff_file, "w") as df:
                        subprocess.run(["git", "diff", "HEAD"], cwd=str(src_dir), stdout=df)
                    if diff_file.stat().st_size > 0:
                        patches = [diff_file]

            if not patches:
                return {
                    "action": "rescue_misplaced",
                    "success": False,
                    "error": f"No commits or changes found ahead of main in {src_dir or branch_name}",
                }

            slug_name = target.replace("wt/", "")
            res_add = add_worktree(slug=slug_name, branch=f"wt/{slug_name}", repo_dir=top_path)
            dest_path = Path(res_add["path"])

            applied_patches = []
            for p in patches:
                am_proc = subprocess.run(["git", "am", "--3way", str(p)], cwd=str(dest_path), capture_output=True, text=True)
                if am_proc.returncode != 0:
                    subprocess.run(["git", "am", "--abort"], cwd=str(dest_path), capture_output=True)
                    apply_proc = subprocess.run(["git", "apply", "--reject", str(p)], cwd=str(dest_path), capture_output=True, text=True)
                    if apply_proc.returncode == 0:
                        subprocess.run(["git", "add", "-A"], cwd=str(dest_path), check=False)
                        subprocess.run(["git", "commit", "-m", f"rescue(misplaced): apply {p.name}"], cwd=str(dest_path), check=False)
                applied_patches.append(p.name)

            if src_dir:
                subprocess.run(["git", "worktree", "remove", "--force", str(src_dir)], cwd=str(user_home), capture_output=True)
            subprocess.run(["git", "branch", "-D", branch_name], cwd=str(user_home), capture_output=True)
            subprocess.run(["git", "worktree", "prune"], cwd=str(user_home), capture_output=True)

            return {
                "action": "rescue_misplaced",
                "success": True,
                "source_pruned": str(src_dir) if src_dir else branch_name,
                "rescued_worktree": str(dest_path),
                "applied_patches": applied_patches,
                "branch": f"wt/{slug_name}",
            }
        finally:
            shutil.rmtree(patch_dir, ignore_errors=True)

    # 3. Action: archive
    if action == "archive":
        if not target:
            raise ValueError("archive requires target slug or branch")
        target_br = target if target.startswith("refs/heads/") or "/" in target else f"wt/{target}"
        target_slug = target.replace("wt/", "").replace("agent/", "")
        ts = int(time.time())
        archive_ref = f"refs/archive/wt/{target_slug}-{ts}"
        if dry_run:
            ttl_res = prune_archive_refs(repo_dir=top_path, dry_run=True, ttl_sec=ttl_sec) if reap else None
            return {"action": "archive", "dry_run": True, "target": target_br, "archive_ref": archive_ref,
                    "reaped": ttl_res["pruned"] if ttl_res else [],
                    "ttl": ttl_res or {"pruned": [], "kept": [], "errors": [], "success": True}}
        r = subprocess.run(["git", "update-ref", archive_ref, f"refs/heads/{target_br}"], cwd=str(top_path), capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"Failed archiving ref {target_br} to {archive_ref}: {r.stderr.strip()}")
        subprocess.run(["git", "branch", "-D", target_br], cwd=str(top_path), capture_output=True)
        pool = worktree_pool_dir(top_path)
        if (pool / target_slug).is_dir():
            remove_worktree(str(pool / target_slug), force=True, delete_branch=False, repo_dir=top_path)
        ttl_res: Optional[Dict[str, Any]] = None
        if reap:
            ttl_res = prune_archive_refs(repo_dir=top_path, dry_run=dry_run, ttl_sec=ttl_sec)
        return {
            "action": "archive",
            "success": True,
            "target": target_br,
            "archived_to": archive_ref,
            "reaped": ttl_res["pruned"] if ttl_res else [],
            "ttl": ttl_res or {"pruned": [], "kept": [], "errors": [], "success": True},
        }

    # 4. Action: restore
    if action == "restore":
        if not target:
            raise ValueError("restore requires target slug, branch, or subject")
        # Check if target maps to a work order in wo.db
        try:
            from wo.restore import resolve_restore_target, restore_work_order
            cand_wo, _ = resolve_restore_target(target, repo_dir=top_path)
            if cand_wo:
                if dry_run:
                    return {"action": "restore", "dry_run": True, "wo_id": cand_wo.id, "subject": cand_wo.subject}
                ok, r_res = restore_work_order(target, repo_dir=top_path, interactive=False)
                return {"action": "restore", "success": ok, **r_res}
        except Exception:
            pass

        target_slug = target.replace("wt/", "").replace("agent/", "")
        target_br = target if target.startswith("refs/heads/") or "/" in target else f"wt/{target_slug}"
        pool = worktree_pool_dir(top_path)
        dest_path = pool / target_slug
        if dry_run:
            return {"action": "restore", "dry_run": True, "slug": target_slug, "branch": target_br, "path": str(dest_path)}
        res = ensure_worktree(repo=str(top_path), name=target_slug, path=str(dest_path), branch=target_br)
        return {
            "action": "restore",
            "success": True,
            "slug": target_slug,
            "branch": target_br,
            "path": res,
        }

    # 5. Action: promote
    if action == "promote":
        if not target:
            raise ValueError("promote requires target slug or branch")
        target_slug = target.replace("wt/", "").replace("agent/", "")
        pool = worktree_pool_dir(top_path)
        if (pool / target_slug).is_dir():
            return promote_worktree(slug_or_path=target_slug, target_branch=baseline, repo_dir=top_path, auto_prune=True)
        target_br = target if "/" in target else f"wt/{target_slug}"
        if dry_run:
            return {"action": "promote", "dry_run": True, "orphan_branch": target_br, "target_branch": baseline}
        m_proc = subprocess.run(["git", "merge", "--no-ff", target_br, "-m", f"chore(promote): merge orphaned {target_br} into {baseline}"],
                                cwd=str(top_path), capture_output=True, text=True)
        if m_proc.returncode != 0:
            subprocess.run(["git", "merge", "--abort"], cwd=str(top_path), capture_output=True)
            raise RuntimeError(f"Merge conflict promoting orphaned branch {target_br}: {m_proc.stderr.strip()}")
        subprocess.run(["git", "branch", "-d", target_br], cwd=str(top_path), capture_output=True)
        return {
            "action": "promote",
            "success": True,
            "orphan_branch": target_br,
            "target_branch": baseline,
            "merged": True,
        }

    # 6. Action: rescue_remote
    if action == "rescue_remote":
        slug = (target or "").strip()
        rnode = (remote_node or "").strip()
        if ":" in slug and not rnode:
            rnode, slug = slug.split(":", 1)
        rnode = rnode.lower()
        slug = slug.replace("wt/", "")
        if not rnode or not slug:
            raise ValueError("rescue_remote requires remote node and worktree slug (e.g. action='rescue_remote', target='task-123', remote_node='<node>')")

        if dry_run:
            return {
                "action": "rescue_remote",
                "dry_run": True,
                "remote_node": rnode,
                "slug": slug,
                "branch": f"wt/{slug}",
                "message": f"Would revoke Zenoh lease worktree:{slug} and fetch wt/{slug} from {rnode}",
            }

        # Step 1: Revoke Zenoh arbitration lock and publish rescued lease
        try:
            from pixie import mesh_client
            local_host = socket.gethostname().split(".")[0].lower()
            mesh_client.release_mesh_lease(f"worktree:{slug}")
            mesh_client.publish_worktree_lease(
                slug=slug,
                status="rescued",
                target_node=local_host,
                local_node=rnode,
            )
        except Exception:
            pass

        # Step 2: Fetch remote branch
        branch_name = f"wt/{slug}"
        fetch_success = False
        fetch_err = ""
        fetch_targets = [
            [rnode, f"refs/heads/{branch_name}:refs/heads/{branch_name}"],
            [f"ssh://{rnode}/" + os.environ.get("PIXOS_REPO", "~/pixos"), f"refs/heads/{branch_name}:refs/heads/{branch_name}"],
            ["origin", f"refs/heads/{branch_name}:refs/heads/{branch_name}"],
            ["vps", f"refs/heads/{branch_name}:refs/heads/{branch_name}"],
        ]
        for remote_url, refspec in fetch_targets:
            res_fetch = subprocess.run(["git", "fetch", remote_url, refspec], cwd=str(top_path), capture_output=True, text=True)
            if res_fetch.returncode == 0:
                fetch_success = True
                break
            else:
                fetch_err = res_fetch.stderr.strip()

        if not fetch_success:
            chk = subprocess.run(["git", "rev-parse", "--verify", f"refs/heads/{branch_name}"], cwd=str(top_path), capture_output=True)
            if chk.returncode != 0:
                cb = subprocess.run(["git", "branch", branch_name, baseline], cwd=str(top_path), capture_output=True, text=True)
                if cb.returncode != 0:
                    raise RuntimeError(f"Failed to fetch or initialize branch {branch_name} from remote {rnode}: {fetch_err or cb.stderr.strip()}")

        # Step 3: Create or attach local worktree
        pool = worktree_pool_dir(top_path)
        dest_path = pool / slug
        res_wt = ensure_worktree(repo=str(top_path), name=slug, path=str(dest_path), branch=branch_name)

        return {
            "action": "rescue_remote",
            "success": True,
            "remote_node": rnode,
            "slug": slug,
            "branch": branch_name,
            "worktree_path": str(res_wt),
        }

    raise ValueError(f"Unknown reconciliation action '{action}'")


def open_worktree_terminal(
    slug_or_path: str,
    repo_dir: Optional[Path] = None,
    title: Optional[str] = None,
) -> Dict[str, Any]:
    """Launch default terminal inside worktree pool directory."""
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top:
        raise ValueError("Not inside a git checkout")
    top_path = Path(top)
    pool = worktree_pool_dir(top_path)

    candidate = Path(slug_or_path)
    if not candidate.is_absolute():
        candidate = pool / slug_or_path
    resolved_path = candidate.resolve()

    if not resolved_path.exists():
        raise ValueError(f"Worktree does not exist at {resolved_path}")

    try:
        from .term_dispatch import launch_terminal
    except ImportError:
        from term_dispatch import launch_terminal

    win_title = title or f"PiX OS: {resolved_path.name}"
    proc = launch_terminal(resolved_path, title=win_title)
    return {
        "success": True,
        "path": str(resolved_path),
        "slug": resolved_path.name,
        "pid": proc.pid,
    }


def mark_worktree_transferred(path: str, target_host: str) -> Dict[str, Any]:
    """Soft-lock a worktree by marking its claim state as 'transferred' to target_host."""
    target = resolve_claim_path(path)
    data = load_registry()
    claims = data.setdefault("claims", {})
    entry = claims.setdefault(target, {
        "session": "transferred",
        "hat": None,
        "pid": 0,
        "host": socket.gethostname(),
        "branch": repo_branch(target),
        "repo": os.path.basename(target.rstrip(os.sep)),
    })
    entry["state"] = "transferred"
    entry["transferred_to"] = target_host
    entry["updated"] = int(time.time())
    save_registry(data)
    notify_waybar_worktree()
    return {"path": target, **entry}


def relative_repo_path(repo_path: Path) -> str:
    """Resolve repo path relative to user's home directory across fleet nodes."""
    try:
        user_home = Path("/home") / getpass.getuser()
        if user_home.exists() and repo_path.resolve().is_relative_to(user_home):
            return str(repo_path.resolve().relative_to(user_home))
        if repo_path.resolve().is_relative_to(Path.home()):
            return str(repo_path.resolve().relative_to(Path.home()))
    except Exception:
        pass
    return repo_path.name


def handoff_worktree(
    slug: str,
    target_host: str,
    repo_dir: Optional[Path] = None,
    resume: bool = False,
    hat: Optional[str] = None,
) -> Dict[str, Any]:
    """Handoff an active worktree to a target fleet node:

    1. Stages & commits any uncommitted changes on wt/<slug>.
    2. Pushes topic branch wt/<slug> to origin.
    3. Rsyncs agent scratch context (~/notes/scratch/<agent_id>/) to target_host.
    4. Over SSH on target_host:
       - Fetches origin and checks out/provisions <remote_repo>/wt/<slug>.
       - Claims worktree on target node.
       - If resume=True, executes hat spawn in remote tmux.
    5. Marks local worktree claim as 'transferred'.
    """
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top:
        raise ValueError("Not inside a git checkout")
    top_path = Path(top)
    pool = worktree_pool_dir(top_path)
    target_wt = pool / slug
    if not target_wt.exists():
        raise ValueError(f"Worktree does not exist at {target_wt}")

    # 1. Commit uncommitted changes. A queued agent message becomes
    # the checkpoint subject so the transferred branch carries prose.
    diff_chk = subprocess.run(["git", "status", "--porcelain"], cwd=str(target_wt), capture_output=True, text=True, check=False)
    if diff_chk.stdout.strip():
        ckpt_msg = (peek_queued_message(str(target_wt))
                    or f"chore(handoff): sync before transfer to {target_host}")
        subprocess.run(["git", "add", "-A"], cwd=str(target_wt), check=False)
        c_proc = subprocess.run(["git", "commit", "-m", ckpt_msg],
                                cwd=str(target_wt), capture_output=True,
                                text=True, check=False)
        if c_proc.returncode == 0 and ckpt_msg != (
                f"chore(handoff): sync before transfer to {target_host}"):
            clear_queued_message(str(target_wt))

    # 2. Resolve branch and push to origin
    br_proc = subprocess.run(["git", "branch", "--show-current"], cwd=str(target_wt), capture_output=True, text=True, check=False)
    branch = br_proc.stdout.strip() or _resolve_worktree_branch(target_wt, top_path)

    rem_proc = subprocess.run(["git", "remote"], cwd=str(top_path), capture_output=True, text=True, check=False)
    rem_names = rem_proc.stdout.split()
    remote_name = next((r for r in ("vps", "pixel", "gitea", "origin") if r in rem_names), rem_names[0] if rem_names else "origin")

    push_proc = subprocess.run(["git", "push", "-u", remote_name, f"{branch}:{branch}"], cwd=str(top_path), capture_output=True, text=True, check=False)
    if push_proc.returncode != 0:
        raise ValueError(f"Failed to push {branch} to {remote_name}: {push_proc.stderr.strip()}")
    try:
        from pixie.mesh_client import publish_worktree_lease
        sha_p = subprocess.run(["git", "rev-parse", "--verify", branch], cwd=str(top_path), capture_output=True, text=True, check=False)
        publish_worktree_lease(
            slug=slug,
            branch=branch,
            head_commit=sha_p.stdout.strip() if sha_p.returncode == 0 else "",
            dirty=False,
            status="claimed",
        )
    except Exception:
        pass

    # 3. Inspect active claim & scratch context
    cl = claim_for(str(target_wt.resolve()))
    session_id = cl.get("session") if cl else None
    agent_hat = hat or (cl.get("hat") if cl else None) or "developer"
    local_host = socket.gethostname().split(".")[0].lower()

    # Phase 1: Publish transferring status to Zenoh mesh
    try:
        from pixie import mesh_client
        mesh_client.publish_worktree_lease(
            slug=slug,
            branch=branch,
            hat=agent_hat,
            agent_id=session_id or "",
            status="transferring",
            target_node=target_host,
            local_node=local_host,
        )
    except Exception:
        pass

    # Divergence Guard: if local branch diverged from origin, preserve commits without force-pushing
    anc_chk = subprocess.run(
        ["git", "merge-base", "--is-ancestor", f"origin/{branch}", branch],
        cwd=str(target_wt), capture_output=True, text=True, check=False
    )
    if anc_chk.returncode != 0:
        div_br = f"wt/{slug}-diverged-{local_host}"
        subprocess.run(["git", "branch", div_br, branch], cwd=str(target_wt), check=False)

    scratch_synced = False
    if session_id:
        scratch_dir = Path.home() / "notes" / "scratch" / session_id
        if not scratch_dir.is_dir():
            scratch_dir = (Path("/home") / getpass.getuser()) / "notes" / "scratch" / session_id
        if scratch_dir.is_dir():
            rsync_cmd = [
                "rsync", "-avz", "--delete",
                f"{scratch_dir}/",
                f"{target_host}:notes/scratch/{session_id}/"
            ]
            rs_proc = subprocess.run(rsync_cmd, capture_output=True, text=True, check=False)
            if rs_proc.returncode == 0:
                scratch_synced = True

    # 4. Setup on target node over SSH
    rel_repo = relative_repo_path(top_path)

    ssh_cmd = ["ssh", "-o", "BatchMode=yes", target_host]
    remote_script = (
        f"REMOTE_REPO=\"$HOME/{rel_repo}\"\n"
        f"if [ ! -d \"$REMOTE_REPO\" ]; then\n"
        f"  echo \"ERROR: Repository $REMOTE_REPO not found on {target_host}\" >&2\n"
        f"  exit 1\n"
        f"fi\n"
        f"cd \"$REMOTE_REPO\"\n"
        f"git fetch origin \"{branch}\":\"{branch}\" 2>/dev/null || git fetch origin\n"
        f"mkdir -p \"$REMOTE_REPO/wt\"\n"
        f"if [ -d \"$REMOTE_REPO/wt/{slug}\" ]; then\n"
        f"  WT=\"$REMOTE_REPO/wt/{slug}\"\n"
        f"  git -C \"$WT\" fetch origin\n"
        f"  HAS_DIRTY=0\n"
        f"  if [ -n \"$(git -C \"$WT\" status --porcelain)\" ]; then\n"
        f"    git -C \"$WT\" stash push -m \"pixos-autostash-$(date +%s)\" 2>/dev/null || true\n"
        f"    HAS_DIRTY=1\n"
        f"  fi\n"
        f"  git -C \"$WT\" checkout \"{branch}\" 2>/dev/null || true\n"
        f"  if ! git -C \"$WT\" rebase \"origin/{branch}\"; then\n"
        f"    git -C \"$WT\" rebase --abort 2>/dev/null || true\n"
        f"    if [ \"$HAS_DIRTY\" -eq 1 ]; then\n"
        f"      git -C \"$WT\" stash pop 2>/dev/null || true\n"
        f"    fi\n"
        f"    echo \"ERROR: Rebase conflict on target node for {branch}\" >&2\n"
        f"    exit 1\n"
        f"  fi\n"
        f"  if [ \"$HAS_DIRTY\" -eq 1 ]; then\n"
        f"    git -C \"$WT\" stash pop 2>/dev/null || true\n"
        f"  fi\n"
        f"else\n"
        f"  git worktree add \"$REMOTE_REPO/wt/{slug}\" \"{branch}\"\n"
        f"fi\n"
        f"if [ -x \"$HOME/.local/bin/pixos\" ]; then\n"
        f"  $HOME/.local/bin/pixos worktree claim \"$REMOTE_REPO/wt/{slug}\" --as \"{session_id or slug}\" --hat \"{agent_hat}\" --force 2>/dev/null || true\n"
        f"fi\n"
    )

    if resume:
        remote_script += (
            f"if [ -x \"$HOME/.local/bin/pixos\" ]; then\n"
            f"  $HOME/.local/bin/pixos hat spawn \"{agent_hat}\" --dir \"$REMOTE_REPO/wt/{slug}\" --name-ref \"{slug}\" --auto 2>/dev/null || true\n"
            f"fi\n"
        )

    rem_proc = subprocess.run(ssh_cmd + [f"bash -c '{remote_script}'"], capture_output=True, text=True, check=False)
    if rem_proc.returncode != 0:
        raise ValueError(f"Remote setup failed on {target_host}: {rem_proc.stderr.strip() or rem_proc.stdout.strip()}")

    # 5. Soft-lock local claim as transferred
    mark_worktree_transferred(str(target_wt.resolve()), target_host)
    notify_waybar_worktree()

    try:
        from pixie import mesh_client
        mesh_client.publish_worktree_lease(
            slug=slug,
            branch=branch,
            status="transferred",
            target_node=target_host,
            local_node=local_host,
        )
    except Exception:
        pass

    return {
        "success": True,
        "slug": slug,
        "branch": branch,
        "source_path": str(target_wt.resolve()),
        "target_host": target_host,
        "scratch_synced": scratch_synced,
        "resumed": resume,
        "hat": agent_hat,
    }


def sync_worktree_fleet(
    slug: str,
    targets: Optional[List[str]] = None,
    repo_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Sync a topic worktree to target fleet nodes without transferring lease ownership."""
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top:
        raise ValueError("Not inside a git checkout")
    top_path = Path(top)
    pool = worktree_pool_dir(top_path)
    target_wt = pool / slug
    if not target_wt.exists():
        raise ValueError(f"Worktree does not exist at {target_wt}")

    diff_chk = subprocess.run(["git", "status", "--porcelain"], cwd=str(target_wt), capture_output=True, text=True, check=False)
    if diff_chk.stdout.strip():
        subprocess.run(["git", "add", "-A"], cwd=str(target_wt), check=False)
        subprocess.run(["git", "commit", "-m", f"chore(sync): sync before fleet sync"], cwd=str(target_wt), check=False)

    br_proc = subprocess.run(["git", "branch", "--show-current"], cwd=str(target_wt), capture_output=True, text=True, check=False)
    branch = br_proc.stdout.strip() or _resolve_worktree_branch(target_wt, top_path)

    rem_proc = subprocess.run(["git", "remote"], cwd=str(top_path), capture_output=True, text=True, check=False)
    rem_names = rem_proc.stdout.split()
    remote_name = next((r for r in ("vps", "pixel", "gitea", "origin") if r in rem_names), rem_names[0] if rem_names else "origin")

    push_proc = subprocess.run(["git", "push", "-u", remote_name, f"{branch}:{branch}"], cwd=str(top_path), capture_output=True, text=True, check=False)
    if push_proc.returncode != 0:
        raise ValueError(f"Failed to push {branch} to {remote_name}: {push_proc.stderr.strip()}")
    try:
        from pixie.mesh_client import publish_worktree_lease
        sha_p = subprocess.run(["git", "rev-parse", "--verify", branch], cwd=str(top_path), capture_output=True, text=True, check=False)
        publish_worktree_lease(
            slug=slug,
            branch=branch,
            head_commit=sha_p.stdout.strip() if sha_p.returncode == 0 else "",
            dirty=False,
            status="claimed",
        )
    except Exception:
        pass

    resolved_targets = []
    if targets and targets != ["--fleet"]:
        resolved_targets = [t for t in targets if t and t != "--fleet"]
    else:
        try:
            from remote.remote import discover_hosts
            hosts = discover_hosts(refresh_cache=False)
            me = socket.gethostname().split(".")[0].lower()
            for h in hosts:
                hname = h.get("hostname", "").lower()
                if hname and hname != me and h.get("online", False) and h.get("ssh_configured", False):
                    if hname not in resolved_targets:
                        resolved_targets.append(hname)
        except Exception:
            resolved_targets = list(dict.fromkeys(h for h in (os.environ.get("PIX_FLEET_HOSTS", "").split(",") if os.environ.get("PIX_FLEET_HOSTS") else []) if h.strip()))

    if False:
        resolved_targets = list(dict.fromkeys(h for h in (os.environ.get("PIX_FLEET_HOSTS", "").split(",") if os.environ.get("PIX_FLEET_HOSTS") else []) if h.strip()))

    rel_repo = relative_repo_path(top_path)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _sync_host(host: str) -> tuple:
        ssh_cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", host]
        sync_script = (
            f"REMOTE_REPO=\"$HOME/{rel_repo}\"\n"
            f"if [ -d \"$REMOTE_REPO\" ]; then\n"
            f"  cd \"$REMOTE_REPO\"\n"
            f"  git fetch origin \"{branch}\":\"{branch}\" 2>/dev/null || git fetch origin\n"
            f"  mkdir -p \"$REMOTE_REPO/wt\"\n"
            f"  if [ -d \"$REMOTE_REPO/wt/{slug}\" ]; then\n"
            f"    WT=\"$REMOTE_REPO/wt/{slug}\"\n"
            f"    git -C \"$WT\" fetch origin\n"
            f"    HAS_DIRTY=0\n"
            f"    if [ -n \"$(git -C \"$WT\" status --porcelain)\" ]; then\n"
            f"      git -C \"$WT\" stash push -m \"pixos-autostash-$(date +%s)\" 2>/dev/null || true\n"
            f"      HAS_DIRTY=1\n"
            f"    fi\n"
            f"    git -C \"$WT\" checkout \"{branch}\" 2>/dev/null || true\n"
            f"    if ! git -C \"$WT\" rebase \"origin/{branch}\"; then\n"
            f"      git -C \"$WT\" rebase --abort 2>/dev/null || true\n"
            f"      if [ \"$HAS_DIRTY\" -eq 1 ]; then\n"
            f"        git -C \"$WT\" stash pop 2>/dev/null || true\n"
            f"      fi\n"
            f"      echo 'REBASE_CONFLICT' >&2\n"
            f"      exit 1\n"
            f"    fi\n"
            f"    if [ \"$HAS_DIRTY\" -eq 1 ]; then\n"
            f"      git -C \"$WT\" stash pop 2>/dev/null || true\n"
            f"    fi\n"
            f"  else\n"
            f"    git worktree add \"$REMOTE_REPO/wt/{slug}\" \"{branch}\" 2>/dev/null || true\n"
            f"  fi\n"
            f"  echo 'SYNC_OK'\n"
            f"else\n"
            f"  echo 'REPO_NOT_FOUND' >&2\n"
            f"  exit 1\n"
            f"fi\n"
        )
        try:
            proc = subprocess.run(ssh_cmd + [f"bash -c '{sync_script}'"], capture_output=True, text=True, timeout=10, check=False)
            status = "IN_SYNC" if proc.returncode == 0 and "SYNC_OK" in proc.stdout else "FAILED"
        except Exception:
            status = "FAILED"
        return host, status

    results = {}
    with ThreadPoolExecutor(max_workers=min(max(len(resolved_targets), 1), 8)) as executor:
        futures = {executor.submit(_sync_host, h): h for h in resolved_targets}
        for fut in as_completed(futures):
            try:
                h, st = fut.result()
                results[h] = st
            except Exception:
                pass

    notify_waybar_worktree()
    return {
        "slug": slug,
        "branch": branch,
        "pushed": True,
        "nodes": results,
    }


def collect_fleet_worktrees(repo_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Query worktrees across local node and online fleet nodes in parallel."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    top_path = Path(top) if top else Path.cwd()
    rel_repo = relative_repo_path(top_path)

    local_host = socket.gethostname().split(".")[0].lower()
    local_wts = list_worktrees(repo_dir)
    for wt in local_wts:
        wt["node"] = local_host

    all_wts = list(local_wts)

    # Fast-path: query cluster-wide worktree leases via Zenoh mesh in <5ms
    try:
        from pixie import mesh_client
        if mesh_client.is_mesh_available():
            mesh_data = mesh_client.query_fleet_worktrees()
            if mesh_data.get("ok") and mesh_data.get("values"):
                seen_slugs = {wt.get("slug") for wt in local_wts if wt.get("slug")}
                mesh_added = 0
                for v in mesh_data["values"]:
                    if isinstance(v, dict):
                        v_slug = v.get("slug")
                        v_node = v.get("claimed_by_node")
                        if v_slug and v_node and v_node != local_host and v_slug not in seen_slugs:
                            all_wts.append({
                                "slug": v_slug,
                                "branch": v.get("branch", f"wt/{v_slug}"),
                                "node": v_node,
                                "status": v.get("status", "claimed"),
                                "hat": v.get("active_hat", "developer"),
                                "dirty": v.get("dirty", False),
                                "head": v.get("head_commit", ""),
                                "mesh_fast_path": True,
                            })
                            seen_slugs.add(v_slug)
                            mesh_added += 1
                if mesh_added > 0:
                    return all_wts
    except Exception:
        pass

    remote_hosts = []
    try:
        from remote.remote import discover_hosts
        hosts = discover_hosts(refresh_cache=False)
        for h in hosts:
            hname = h.get("hostname", "").lower()
            if hname and hname != local_host and h.get("ssh_configured", True) and h.get("online", True):
                if h.get("os", "linux") == "linux" and hname not in ("tp-x", "sus", "instance-20261002-010517"):
                    if hname not in remote_hosts:
                        remote_hosts.append(hname)
    except Exception:
        remote_hosts = [h for h in os.environ.get("PIX_FLEET_HOSTS", "").split(",") if h.strip()]

    if False:
        remote_hosts = [h for h in os.environ.get("PIX_FLEET_HOSTS", "").split(",") if h.strip()]

    def _query_host(host: str) -> List[Dict[str, Any]]:
        ssh_cmd = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=1",
            host,
            f'cd ~/{rel_repo} 2>/dev/null && PATH="$HOME/.local/bin:$PATH" pixos worktree list --json'
        ]
        try:
            proc = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=2, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.strip())
                if isinstance(data, list):
                    for rwt in data:
                        rwt["node"] = host
                    return data
        except Exception:
            pass
        return []

    with ThreadPoolExecutor(max_workers=min(max(len(remote_hosts), 1), 8)) as executor:
        futures = {executor.submit(_query_host, h): h for h in remote_hosts}
        for fut in as_completed(futures):
            try:
                res = fut.result()
                if res:
                    all_wts.extend(res)
            except Exception:
                pass

    return all_wts


def get_worktree_agent_status(worktree_path: Union[str, Path], slug: Optional[str] = None) -> Dict[str, Any]:
    """Retrieve autonomous agent execution and task resolution status for a worktree.

    Inspects:
    1. Active tmux session: pixos-agent-<slug>
    2. .pixos/context.json within the worktree root
    3. SQLite tasks.db status if a task_id is bound

    Returns:
        {
            "running": bool,
            "session": str,
            "role": str,
            "task_id": Optional[int],
            "status": str ("running", "blocked", "completed", "idle"),
            "subtasks_done": int,
            "subtasks_total": int,
            "blocked_reason": Optional[str],
            "dispatched_at": Optional[str],
            "scratchpad": Optional[str],
            "project": str,
            "slug": str
        }
    """
    wt_path = Path(worktree_path).resolve()
    context_file = wt_path / ".pixos" / "context.json"

    ctx_data = {}
    if context_file.is_file():
        try:
            with open(context_file, "r", encoding="utf-8") as f:
                ctx_data = json.load(f)
        except Exception:
            ctx_data = {}

    resolved_slug = slug or ctx_data.get("slug")
    if not resolved_slug:
        resolved_slug = wt_path.name

    project = ctx_data.get("project") or wt_path.parent.name
    role = ctx_data.get("role", "coder")
    task_id = ctx_data.get("task_id")
    dispatched_at = ctx_data.get("dispatched_at")
    scratchpad = ctx_data.get("scratchpad")

    session_name = f"pixos-agent-{resolved_slug}"
    is_running = False
    try:
        proc = subprocess.run(["tmux", "has-session", "-t", session_name],
                              capture_output=True, timeout=1.5, check=False)
        is_running = (proc.returncode == 0)
    except Exception:
        is_running = False

    subtasks = ctx_data.get("subtasks", [])
    subtasks_total = len(subtasks)
    subtasks_done = sum(1 for st in subtasks if st.get("status") in ("completed", "done"))

    # Also check scratchpad markdown if present and context subtasks were empty
    if subtasks_total == 0 and scratchpad and Path(scratchpad).is_file():
        try:
            md_text = Path(scratchpad).read_text(encoding="utf-8")
            unchecked = len(re.findall(r"-\s*\[\s*\]", md_text))
            checked = len(re.findall(r"-\s*\[x\]", md_text, flags=re.IGNORECASE))
            if unchecked + checked > 0:
                subtasks_total = unchecked + checked
                subtasks_done = checked
        except Exception:
            pass

    status = "running" if is_running else "idle"
    blocked_reason = None
    if task_id:
        try:
            db_path = Path(os.environ.get("TASKS_DB", Path.home() / "tasks" / "tasks.db"))
            if db_path.is_file():
                import sqlite3
                conn = sqlite3.connect(str(db_path), timeout=2.0)
                cur = conn.cursor()
                cur.execute("SELECT status, title FROM tasks WHERE id = ?", (task_id,))
                row = cur.fetchone()
                if row:
                    db_status = row[0]
                    if db_status in ("blocked", "completed"):
                        status = db_status
                    elif is_running:
                        status = "running"
                    else:
                        status = db_status or "idle"
                conn.close()
        except Exception:
            pass

    return {
        "running": is_running,
        "session": session_name,
        "role": role,
        "task_id": task_id,
        "status": status,
        "subtasks_done": subtasks_done,
        "subtasks_total": subtasks_total,
        "blocked_reason": blocked_reason,
        "dispatched_at": dispatched_at,
        "scratchpad": scratchpad,
        "project": project,
        "slug": resolved_slug,
    }


def capture_worktree_agent_logs(slug: str, lines: int = 50) -> str:
    """Capture live output from an active agent tmux session."""
    session_name = f"pixos-agent-{slug}"
    try:
        proc = subprocess.run(
            ["tmux", "capture-pane", "-t", session_name, "-p", "-S", f"-{lines}"],
            capture_output=True, text=True, timeout=2.0, check=False
        )
        if proc.returncode == 0:
            return proc.stdout
    except Exception:
        pass
    return ""


def ensure_workspace_trusted(path: str) -> bool:
    """Pre-authorizes workspace path in Antigravity settings.json and trustedFolders.json.

    Prevents the interactive 'Do you trust the contents of this project?' prompt
    when agents are spawned headless in isolated git worktrees.
    """
    if not path:
        return False
    try:
        real_path = os.path.realpath(os.path.abspath(path))
        home = get_user_home()

        # 1. Update ~/.gemini/antigravity-cli/settings.json
        settings_path = os.path.join(home, ".gemini", "antigravity-cli", "settings.json")
        if os.path.isfile(settings_path):
            try:
                with open(settings_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                tw = data.get("trustedWorkspaces", [])
                if real_path not in tw:
                    tw.append(real_path)
                    data["trustedWorkspaces"] = tw
                    tmp_path = settings_path + ".tmp"
                    with open(tmp_path, "w", encoding="utf-8") as f:
                        json.dump(data, f, indent=2)
                    os.replace(tmp_path, settings_path)
            except Exception:
                pass

        # 2. Update ~/.gemini/trustedFolders.json
        tf_path = os.path.join(home, ".gemini", "trustedFolders.json")
        try:
            data = {}
            if os.path.isfile(tf_path):
                with open(tf_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            if real_path not in data:
                data[real_path] = "TRUST_PARENT"
                tmp_path = tf_path + ".tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                os.replace(tmp_path, tf_path)
        except Exception:
            pass

        return True
    except Exception:
        return False


def is_transient_untracked_file(relpath: str) -> bool:
    """Return True if an untracked file is transient test/build/editor artifact."""
    norm = (relpath or "").strip().replace("\\", "/")
    transient_prefixes = (
        "__pycache__/", ".pytest_cache/", ".ruff_cache/", ".mypy_cache/", ".coverage"
    )
    if any(norm.startswith(p) or f"/{p}" in norm for p in transient_prefixes):
        return True
    _, ext = os.path.splitext(norm)
    transient_suffixes = {".log", ".tmp", ".bak", ".swp", ".pyc"}
    if ext.lower() in transient_suffixes:
        return True
    return False


def find_worktree_for_task(task_id: Any, repo_dir: Optional[Path] = None) -> Optional[Path]:
    """Find the worktree path associated with a task_id."""
    if not task_id:
        return None
    tid_str = str(task_id).strip()
    if not tid_str:
        return None

    # 1. Check active claims in registry
    reg = load_registry()
    for path_str, claim_info in (reg.get("claims") or {}).items():
        sess = str(claim_info.get("session") or "")
        slug = str(claim_info.get("slug") or "")
        path_p = Path(path_str)
        if (f"task-{tid_str}" in sess or f"task-{tid_str}" in slug or
            path_p.name == f"task-{tid_str}" or path_p.name.startswith(f"task-{tid_str}-")):
            if path_p.exists():
                return path_p.resolve()

    # 2. Check worktree pool directory
    top = repo_toplevel(str(repo_dir) if repo_dir else None)
    if top:
        top_p = worktree_main_repo(Path(top)) or Path(top)
        pool = worktree_pool_dir(top_p)
        if pool.exists():
            for child in pool.iterdir():
                if child.is_dir() and (child.name == f"task-{tid_str}" or child.name.startswith(f"task-{tid_str}-")):
                    return child.resolve()

    # 3. Check list_all_scoped_worktrees()
    for w in list_all_scoped_worktrees():
        slug = w.get("slug") or ""
        p = Path(w.get("path") or "")
        if (slug == f"task-{tid_str}" or slug.startswith(f"task-{tid_str}-") or
            p.name == f"task-{tid_str}" or p.name.startswith(f"task-{tid_str}-")):
            if p.exists():
                return p.resolve()

    return None


def verify_worktree_safe_to_complete(
    task_id: Optional[Any] = None,
    wt_path: Optional[Union[str, Path]] = None,
    force: bool = False,
    repo_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Verify whether an active or associated worktree has unmerged code or dirty changes.
    Fails closed if dirty files or unmerged commits exist.
    """
    if force or os.environ.get("PIXOS_ALLOW_UNMERGED") == "1":
        return {
            "safe": True,
            "forced": True,
            "worktree": str(wt_path) if wt_path else None,
            "task_id": task_id,
            "reason": "Bypassed via force or PIXOS_ALLOW_UNMERGED",
        }

    resolved_wt: Optional[Path] = None
    if wt_path:
        cand = Path(wt_path).resolve()
        if cand.exists():
            resolved_wt = cand

    if not resolved_wt and task_id is not None:
        resolved_wt = find_worktree_for_task(task_id, repo_dir=repo_dir)

    if not resolved_wt and task_id is None:
        # Check if current working directory is inside a worktree
        cur_top = repo_toplevel(str(repo_dir) if repo_dir else None)
        if cur_top:
            cur_p = Path(cur_top).resolve()
            main_p = worktree_main_repo(cur_p)
            if main_p and main_p.resolve() != cur_p:
                resolved_wt = cur_p

    if not resolved_wt or not resolved_wt.exists():
        return {
            "safe": True,
            "worktree": None,
            "task_id": task_id,
            "unmerged_commits": 0,
            "dirty_files": [],
            "reason": "No worktree associated with task",
        }

    top_path = worktree_main_repo(resolved_wt) or repo_toplevel(str(repo_dir) if repo_dir else None)
    if not top_path:
        top_path = Path(os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
    else:
        top_path = Path(top_path).resolve()

    _reap_holderless_git_lock(resolved_wt)
    _reap_holderless_git_lock(resolved_wt, "packed-refs.lock", min_age_sec=60.0)
    _reap_holderless_git_lock(top_path)
    _reap_holderless_git_lock(top_path, "packed-refs.lock", min_age_sec=60.0)

    # 1. Check for dirty or uncommitted non-transient files in worktree
    try:
        st_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(resolved_wt),
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "safe": False,
            "worktree": str(resolved_wt),
            "slug": resolved_wt.name,
            "task_id": task_id,
            "error": "git status timed out in worktree",
            "reason": "Worktree status check timed out (>5.0s)",
        }

    raw_lines = [l for l in st_proc.stdout.splitlines() if l.strip()]
    dirty_files = []
    for line in raw_lines:
        if len(line) < 3:
            continue
        code = line[:2].strip()
        fpath = line[3:].strip()
        if code == "??" and is_transient_untracked_file(fpath):
            continue
        dirty_files.append(fpath)

    if dirty_files:
        return {
            "safe": False,
            "worktree": str(resolved_wt),
            "slug": resolved_wt.name,
            "task_id": task_id,
            "dirty_files": dirty_files,
            "unmerged_commits": 0,
            "reason": f"Worktree '{resolved_wt.name}' has {len(dirty_files)} uncommitted/dirty file(s)",
        }

    # 2. Check for unmerged commits
    wt_branch = _resolve_worktree_branch(resolved_wt, top_path)
    target_branch = repo_branch(str(top_path))
    if not target_branch or target_branch == wt_branch:
        host_lane = f"node/{socket.gethostname().split('.')[0]}"
        for fallback in (host_lane, "node/tp", "main", "master"):
            chk = subprocess.run(["git", "rev-parse", "--verify", fallback], cwd=str(top_path), capture_output=True, timeout=5, check=False)
            if chk.returncode == 0:
                target_branch = fallback
                break
    if not target_branch:
        target_branch = "main"

    try:
        rev_proc = subprocess.run(
            ["git", "rev-list", "--count", f"{target_branch}..{wt_branch}"],
            cwd=str(top_path),
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if rev_proc.returncode != 0:
            # Try comparing against HEAD in top_path
            rev_proc = subprocess.run(
                ["git", "rev-list", "--count", f"HEAD..{wt_branch}"],
                cwd=str(top_path),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        unmerged_count = int(rev_proc.stdout.strip()) if rev_proc.returncode == 0 and rev_proc.stdout.strip().isdigit() else 0
    except subprocess.TimeoutExpired:
        return {
            "safe": False,
            "worktree": str(resolved_wt),
            "slug": resolved_wt.name,
            "task_id": task_id,
            "error": "git rev-list timed out",
            "reason": "Worktree commit check timed out (>5.0s)",
        }

    if unmerged_count > 0:
        return {
            "safe": False,
            "worktree": str(resolved_wt),
            "slug": resolved_wt.name,
            "task_id": task_id,
            "wt_branch": wt_branch,
            "target_branch": target_branch,
            "unmerged_commits": unmerged_count,
            "dirty_files": [],
            "reason": f"Worktree '{resolved_wt.name}' has {unmerged_count} unmerged commit(s) on branch '{wt_branch}' not promoted into '{target_branch}'",
        }

    return {
        "safe": True,
        "worktree": str(resolved_wt),
        "slug": resolved_wt.name,
        "task_id": task_id,
        "wt_branch": wt_branch,
        "target_branch": target_branch,
        "unmerged_commits": 0,
        "dirty_files": [],
        "reason": "Worktree clean and fully merged",
    }


def promote_worktree_for_task(
    task_id: Any,
    commit_msg: Optional[str] = None,
    auto_prune: bool = True,
    repo_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Smart-promote an associated worktree for a task, auto-squashing if >1 commit."""
    wt_p = find_worktree_for_task(task_id, repo_dir=repo_dir)
    if not wt_p:
        return {"success": False, "error": f"No worktree found for task #{task_id}"}
    top_p = worktree_main_repo(wt_p) or repo_toplevel() or Path(os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
    wt_branch = _resolve_worktree_branch(wt_p, top_p)
    target_br = repo_branch(str(top_p)) or f"node/{socket.gethostname().split('.')[0]}"
    rev_proc = subprocess.run(
        ["git", "rev-list", "--count", f"{target_br}..{wt_branch}"],
        cwd=str(top_p), capture_output=True, text=True, timeout=5, check=False
    )
    unmerged = int(rev_proc.stdout.strip()) if rev_proc.returncode == 0 and rev_proc.stdout.strip().isdigit() else 1
    squash = unmerged > 1  # D7: Auto-squash when >1 intermediate commit
    msg = commit_msg or f"feat(task-{task_id}): solve task #{task_id}"
    return promote_worktree(str(wt_p), squash=squash, auto_prune=auto_prune, commit_msg=msg, repo_dir=top_p)


def acquire_distributed_claim(node: str, task_id: str, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """
    Acquire a two-tier distributed claim for a task across the fleet.
    Pushes a lightweight reservation ref refs/heads/claim/<node>/<task_id> to origin.
    If a claim ref for this task_id already exists from a different node, rejects the claim.
    """
    top = repo_root if repo_root else (worktree_main_repo() or repo_toplevel() or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
    clean_task = str(task_id).strip().upper()
    claim_ref = f"refs/heads/claim/{node}/{clean_task}"

    # 1. Check for remote collision (ls-remote for any claim/*/<clean_task>)
    try:
        chk = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", f"claim/*/{clean_task}"],
            cwd=str(top),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if chk.returncode == 0 and chk.stdout.strip():
            for line in chk.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    ref_name = parts[1]
                    if not ref_name.startswith(f"refs/heads/claim/{node}/"):
                        holder_node = ref_name.split("/")[3] if len(ref_name.split("/")) > 3 else "unknown"
                        return {
                            "ok": False,
                            "error": f"Task {clean_task} is already claimed by remote node '{holder_node}' ({ref_name})",
                            "holder_node": holder_node,
                            "ref": ref_name,
                        }
    except Exception:
        pass

    # 2. Push reservation ref to origin
    try:
        push = subprocess.run(
            ["git", "push", "origin", f"HEAD:{claim_ref}", "--force"],
            cwd=str(top),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if push.returncode != 0:
            return {"ok": False, "error": f"Failed to push claim ref: {push.stderr.strip()}"}
        return {"ok": True, "node": node, "task_id": clean_task, "ref": claim_ref}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def release_distributed_claim(node: str, task_id: str, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """
    Release a distributed claim ref refs/heads/claim/<node>/<task_id> from origin.
    """
    top = repo_root if repo_root else (worktree_main_repo() or repo_toplevel() or os.environ.get("PIXOS_REPO", os.path.expanduser("~/pixos")))
    clean_task = str(task_id).strip().upper()
    claim_ref = f":refs/heads/claim/{node}/{clean_task}"

    try:
        push = subprocess.run(
            ["git", "push", "origin", claim_ref],
            cwd=str(top),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return {"ok": push.returncode == 0, "node": node, "task_id": clean_task}
    except Exception as e:
        return {"ok": False, "error": str(e)}



