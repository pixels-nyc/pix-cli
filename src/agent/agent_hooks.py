"""agent_hooks.py — Agent lifecycle management hooks (Milestone 3).

Lifecycle events fan out to in-process subscribers and to executable
scripts in ~/.config/pixos/agent-hooks/<event>.d/ (JSON context on
stdin). Optional failures warn-and-proceed; required failures
(required=True subscribers, ".required." script names) block the phase
(emit_hooks returns False).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

LIFECYCLE_EVENTS = (
    "pre_spawn",
    "post_spawn",
    "pre_stop",
    "post_stop",
    "on_crash",
    "on_restore",
)

HOOK_SCRIPT_TIMEOUT = 10  # seconds per script; a wedged hook must not stall lifecycle
HOOK_RETRY_BACKOFF = 0.5  # seconds before the single optional-hook retry

_lock = threading.Lock()
_subscribers = {event: [] for event in LIFECYCLE_EVENTS}


class HookRecord:
    """Per-hook execution outcome: name, kind, status, attempts, error."""

    __slots__ = ("name", "kind", "status", "attempts", "duration_s",
                 "error", "required")

    def __init__(self, name, kind, status, attempts, duration_s,
                 error="", required=False):
        self.name = name
        self.kind = kind  # "subscriber" | "script"
        self.status = status  # "ok" | "error" | "skipped"
        self.attempts = attempts
        self.duration_s = duration_s
        self.error = error
        self.required = required

    def as_dict(self):
        return {slot: getattr(self, slot) for slot in self.__slots__}


class PipelineResult:
    """Structured outcome of one emit_pipeline run.

    ok=False exactly when a required hook failed. context is the final
    chained context; records holds one HookRecord per executed hook.
    """

    __slots__ = ("event", "ok", "context", "records")

    def __init__(self, event, ok, context, records):
        self.event = event
        self.ok = ok
        self.context = context
        self.records = records

    def __bool__(self):
        return self.ok

    def blocked_by(self):
        """Name of the first failed required hook, or None."""
        for rec in self.records:
            if rec.required and rec.status == "error":
                return rec.name
        return None

    def as_dict(self):
        return {"event": self.event, "ok": self.ok,
                "context": self.context,
                "records": [r.as_dict() for r in self.records]}


def _hooks_dir(event):
    home = os.path.expanduser("~")
    return os.path.join(home, ".config", "pixos", "agent-hooks",
                        "%s.d" % event)


def _log_hook_warning(message):
    try:
        print("agent-hooks: %s" % message, file=sys.stderr)
    except Exception:
        pass


def _is_required_script(path):
    return ".required." in os.path.basename(path)


def register_hook(event, fn, required=False):
    """Subscribe fn(ctx) to a lifecycle event. Unknown events rejected."""
    if event not in LIFECYCLE_EVENTS:
        raise ValueError("unknown lifecycle event: %r (known: %s)"
                         % (event, ", ".join(LIFECYCLE_EVENTS)))
    with _lock:
        _subscribers[event].append((fn, bool(required)))


def clear_hooks(event=None):
    """Drop subscribers (all events, or one). Scripts on disk untouched."""
    with _lock:
        if event is None:
            for key in _subscribers:
                _subscribers[key] = []
        elif event in _subscribers:
            _subscribers[event] = []


def _merge_mapping(ctx, mapping, event, name):
    """Merge a hook's returned mapping into the chained context."""
    if isinstance(mapping, dict):
        for key, value in mapping.items():
            if key in ctx and ctx[key] != value:
                _log_hook_warning(
                    "%s: hook %s overwrote context key %r"
                    % (event, name, key))
            ctx[key] = value


def _run_subscriber(event, name, fn, required, ctx):
    """Run one subscriber with retry-once-if-optional. Returns HookRecord."""
    attempts = 0
    start = time.monotonic()
    last_error = ""
    max_attempts = 1 if required else 2
    while attempts < max_attempts:
        attempts += 1
        try:
            _merge_mapping(ctx, fn(ctx), event, name)
            return HookRecord(name, "subscriber", "ok", attempts,
                              time.monotonic() - start,
                              required=required)
        except Exception as e:
            last_error = "%s: %s" % (type(e).__name__, e)
            if attempts < max_attempts:
                time.sleep(HOOK_RETRY_BACKOFF)
    _log_hook_warning("%s subscriber %s failed after %d attempt(s): %s"
                      % (event, name, attempts, last_error))
    return HookRecord(name, "subscriber", "error", attempts,
                      time.monotonic() - start, error=last_error,
                      required=required)


def _run_script(event, name, path, required, ctx):
    """Run one script with the chained ctx on stdin. Returns HookRecord."""
    attempts = 0
    start = time.monotonic()
    last_error = ""
    max_attempts = 1 if required else 2
    while attempts < max_attempts:
        attempts += 1
        try:
            payload = (json.dumps(ctx) + "\n").encode("utf-8")
        except (TypeError, ValueError) as e:
            last_error = "context not JSON-serializable: %s" % e
            break
        try:
            res = subprocess.run([path], input=payload,
                                 capture_output=True,
                                 timeout=HOOK_SCRIPT_TIMEOUT)
        except subprocess.TimeoutExpired:
            last_error = "timed out after %ss" % HOOK_SCRIPT_TIMEOUT
            if attempts < max_attempts:
                time.sleep(HOOK_RETRY_BACKOFF)
            continue
        except Exception as e:
            last_error = "failed to run: %s" % e
            if attempts < max_attempts:
                time.sleep(HOOK_RETRY_BACKOFF)
            continue
        if res.returncode != 0:
            detail = ((res.stderr or b"").decode("utf-8", "replace")
                      .strip().splitlines())
            last_error = (detail[-1][:160] if detail
                          else "exit %d" % res.returncode)
            if attempts < max_attempts:
                time.sleep(HOOK_RETRY_BACKOFF)
            continue
        _merge_script_stdout(event, name, res.stdout, ctx)
        return HookRecord(name, "script", "ok", attempts,
                          time.monotonic() - start, required=required)
    _log_hook_warning("%s: script %s failed after %d attempt(s): %s"
                      % (event, name, attempts, last_error))
    return HookRecord(name, "script", "error", attempts,
                      time.monotonic() - start, error=last_error,
                      required=required)


def _merge_script_stdout(event, name, stdout, ctx):
    """Merge a script's stdout JSON object into the chained context."""
    text = (stdout or b"").decode("utf-8", "replace").strip()
    if not text:
        return
    try:
        data = json.loads(text.splitlines()[-1])
    except ValueError:
        return
    _merge_mapping(ctx, data, event, name)


def emit_pipeline(event, ctx):
    """Run one event's full pipeline; returns a PipelineResult.

    Subscribers run first (registration order), then <event>.d scripts
    (sorted). Each hook sees the chained context including every prior
    hook's merges. Optional hooks retry once after HOOK_RETRY_BACKOFF;
    required hooks fail fast. ok=False exactly when a required hook
    failed. Never raises for hook failures.
    """
    chained = dict(ctx or {})
    records = []
    with _lock:
        entries = list(_subscribers.get(event, []))
    for fn, required in entries:
        name = getattr(fn, "__name__", None) or repr(fn)
        records.append(_run_subscriber(event, name, fn, required, chained))
    try:
        names = sorted(os.listdir(_hooks_dir(event)))
    except OSError:
        names = []
    hookdir = _hooks_dir(event)
    for name in names:
        path = os.path.join(hookdir, name)
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            continue
        records.append(_run_script(event, name, path,
                                   _is_required_script(path), chained))
    ok = not any(r.required and r.status == "error" for r in records)
    if ok:
        _HOOK_EVENT_MAP = {
            "post_spawn": "agent_spawned",
            "post_stop": "agent_exited",
            "on_crash": "agent_crashed",
            "on_restore": "agent_restored",
        }
        bus_event = _HOOK_EVENT_MAP.get(event)
        if bus_event:
            try:
                try:
                    from common.events import emit_agent_event
                except ImportError:
                    from src.common.events import emit_agent_event
                payload = {
                    "agent_id": str(chained.get("agent_id") or chained.get("ref") or chained.get("run_id") or chained.get("session") or ""),
                    "session": str(chained.get("session") or chained.get("session_name") or ""),
                    "harness": str(chained.get("harness") or ""),
                    "hat": str(chained.get("hat") or ""),
                }
                if event == "on_crash":
                    payload["exit_code"] = chained.get("exit_code")
                    payload["crash_kind"] = chained.get("crash_kind")
                    payload["reason"] = chained.get("reason", "crash")
                elif event == "post_stop":
                    payload["exit_status"] = chained.get("exit_status") or chained.get("status", "stopped")
                    payload["reason"] = chained.get("reason", "normal_stop")
                emit_agent_event(bus_event, payload)
            except Exception:
                pass
    return PipelineResult(event, ok, chained, records)


def emit_hooks(event, ctx):
    """Fan out one lifecycle event. False => a required hook failed.

    Boolean-compat wrapper over emit_pipeline: existing callers
    (`if not emit_hooks(...)`) keep working unchanged.
    """
    try:
        return bool(emit_pipeline(event, ctx))
    except Exception as e:
        _log_hook_warning("%s: pipeline failed: %s" % (event, e))
        return True


def validate_agent_worktree_promotion(ctx):
    """Pre-stop lifecycle validator: block agent from stopping if it left unmerged code in a worktree."""
    force = ctx.get("force", False) or os.environ.get("PIXOS_ALLOW_UNMERGED") == "1"
    if force:
        return {"worktree_check": "bypassed"}

    sess = ctx.get("session") or ctx.get("run_id") or ""
    task_id = ctx.get("task_id")
    wt_path = ctx.get("worktree") or ctx.get("cwd")

    if not task_id and sess:
        import re
        m = re.search(r"task-(\d+)", sess)
        if m:
            task_id = int(m.group(1))

    try:
        from common.workspaces import verify_worktree_safe_to_complete
        chk = verify_worktree_safe_to_complete(task_id=task_id, wt_path=wt_path, force=force)
        if not chk.get("safe"):
            reason = chk.get("reason")
            wt = chk.get("slug") or chk.get("worktree") or "worktree"
            raise RuntimeError(
                f"Worktree promotion safeguard blocked agent stop: {reason}. "
                f"Promote into live system first with: agent work done {wt} --prune -m '...' "
                f"or pass force=True to bypass."
            )
    except ImportError:
        pass
    return {"worktree_check": "clean"}


def register_default_lifecycle_hooks():
    """Register core lifecycle hooks (e.g. worktree promotion safeguard). Idempotent."""
    with _lock:
        already = any(fn == validate_agent_worktree_promotion for fn, _ in _subscribers.get("pre_stop", []))
        if not already:
            _subscribers["pre_stop"].append((validate_agent_worktree_promotion, True))


register_default_lifecycle_hooks()

