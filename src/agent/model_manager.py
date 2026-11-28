#!/usr/bin/env python3
"""
model_manager.py — Dynamic Model & Hat Management for PiX OS Agents.

Provides:
1. Cross-harness `/model` and `/mode` command translation & tmux delivery
   across `agy`, `muse`, `claude`, `pi`, `codex`, `opencode`, and `crush`,
   supporting both pre-prompt model confirmation and mid-run switching.
2. Diagnosis-to-Execution Step-Down Policy (`ModelStepDownPolicy`) that
   automatically transitions an expensive reasoning model to a faster/cheaper
   execution model on first stop/turn or explicit `diagnosis_complete` signal.
3. Atomic simultaneous Model + Hat switching (`apply_persona_and_model_change` /
   `switch_model_and_hat`), persisting per-session state in an isolated
   state store and emitting structured events (`model_changed`, `hat_changed`,
   `model_and_hat_changed`) to `agent_event_stream.py`.
4. Central `/pixos` swarm helper (`evaluate_swarm_model_stepdown`) to inspect
   live TUI runs and apply mid-run model/hat transitions automatically.
"""

from __future__ import annotations

import datetime
import json
import os
import socket as _socket_mod
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

try:
    from agent import slash_translator as _slash_translator
except ImportError:
    _slash_translator = None  # type: ignore[assignment]

try:
    from agent import agent_event_stream as _event_stream
except ImportError:
    _event_stream = None  # type: ignore[assignment]


SUPPORTED_HARNESSES: Tuple[str, ...] = (
    "agy",
    "muse",
    "claude",
    "pi",
    "codex",
    "opencode",
    "crush",
)

HARNESS_ALIASES: Dict[str, str] = {
    "antigravity": "agy",
    "muse-code": "muse",
    "claude-code": "claude",
    "opencode-tui": "opencode",
}

# Declarative fallback command templates for `/model` and `/mode` per harness.
HARNESS_MODEL_COMMANDS: Dict[str, str] = {
    "agy": "/model {model}",
    "muse": "/model {model}",
    "claude": "/model {model}",
    "pi": "/model {model}",
    "codex": "/model {model}",
    "opencode": "/model {model}",
    "crush": "/model {model}",
}

HARNESS_MODE_COMMANDS: Dict[str, str] = {
    "agy": "/mode {mode}",
    "muse": "/mode {mode}",
    "claude": "/mode {mode}",
    "pi": "/mode {mode}",
    "codex": "/mode {mode}",
    "opencode": "/mode {mode}",
    "crush": "/mode {mode}",
}

DEFAULT_STATE_PATH = Path.home() / ".local" / "state" / "pixos" / "model_manager_state.json"


def normalize_harness_name(harness: str) -> str:
    """Normalize a harness name or alias to its canonical identifier."""
    norm = (harness or "agy").strip().lower()
    return HARNESS_ALIASES.get(norm, norm)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@dataclass
class CommandTranslation:
    """Result of translating a `/model` or `/mode` command for a target harness."""

    intent: str  # "model" or "mode"
    target_harness: str
    value: str
    command: str
    source: str  # "slash_translator" or "declarative"


@dataclass
class ModelStepDownPolicy:
    """Policy governing diagnosis-to-execution model step-down."""

    initial_model: str
    step_down_model: str
    step_down_after_turns: int = 1
    trigger_on_idle: bool = True
    trigger_on_diagnosis_complete: bool = True
    step_down_hat: Optional[str] = None
    step_down_mode: Optional[str] = None
    enabled: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SessionModelState:
    """Persisted per-session/run model, hat, mode, and step-down state."""

    session_id: str
    harness: str = "agy"
    model: Optional[str] = None
    hat: Optional[str] = None
    mode: Optional[str] = None
    initial_model: Optional[str] = None
    stepped_down: bool = False
    step_down_reason: Optional[str] = None
    turn_count: int = 0
    updated_at: str = field(default_factory=_utc_now_iso)
    history: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SessionModelState":
        return cls(
            session_id=str(data.get("session_id", "")),
            harness=str(data.get("harness", "agy")),
            model=data.get("model"),
            hat=data.get("hat"),
            mode=data.get("mode"),
            initial_model=data.get("initial_model"),
            stepped_down=bool(data.get("stepped_down", False)),
            step_down_reason=data.get("step_down_reason"),
            turn_count=int(data.get("turn_count", 0) or 0),
            updated_at=str(data.get("updated_at") or _utc_now_iso()),
            history=list(data.get("history") or []),
        )


class ModelStateStore:
    """Persistent JSON store for per-session model/hat/step-down state."""

    def __init__(self, state_path: Optional[Union[str, Path]] = None):
        self.state_path = Path(state_path) if state_path is not None else DEFAULT_STATE_PATH

    def _load_all(self) -> Dict[str, Dict[str, Any]]:
        if not self.state_path.exists():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
        return {}

    def _save_all(self, data: Dict[str, Dict[str, Any]]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.state_path.parent),
            prefix=".model_state_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
            os.replace(tmp_name, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get(self, session_id: str) -> Optional[SessionModelState]:
        data = self._load_all()
        entry = data.get(session_id)
        if not isinstance(entry, dict):
            return None
        return SessionModelState.from_dict(entry)

    def get_or_create(self, session_id: str, harness: str = "agy") -> SessionModelState:
        existing = self.get(session_id)
        if existing is not None:
            return existing
        state = SessionModelState(session_id=session_id, harness=normalize_harness_name(harness))
        self.save(state)
        return state

    def save(self, state: SessionModelState) -> SessionModelState:
        data = self._load_all()
        state.updated_at = _utc_now_iso()
        data[state.session_id] = state.to_dict()
        self._save_all(data)
        return state

    def list_sessions(self) -> Dict[str, SessionModelState]:
        data = self._load_all()
        return {
            sid: SessionModelState.from_dict(entry)
            for sid, entry in data.items()
            if isinstance(entry, dict)
        }


# ---------------------------------------------------------------------------
# 1. Cross-Harness /model & /mode Command Builder + Delivery
# ---------------------------------------------------------------------------


def _try_slash_translator(cmd: str, to_harness: str, from_harness: Optional[str]) -> Optional[str]:
    """Use `slash_translator.py` if it recognizes the command intent."""
    if _slash_translator is None:
        return None
    try:
        translated, intent, _ = _slash_translator.translate_command(
            cmd,
            from_harness=from_harness,
            to_harness=to_harness,
        )
        if intent is not None and translated:
            return translated
    except Exception:
        pass
    return None


def build_model_command(
    harness: str,
    model_name: str,
    *,
    from_harness: Optional[str] = None,
) -> CommandTranslation:
    """Build a harness-native `/model <name>` command."""
    target = normalize_harness_name(harness)
    clean_model = (model_name or "").strip()
    if not clean_model:
        raise ValueError("model_name must be a non-empty string")

    raw_cmd = f"/model {clean_model}"
    translated = _try_slash_translator(raw_cmd, target, from_harness)
    if translated:
        return CommandTranslation(
            intent="model",
            target_harness=target,
            value=clean_model,
            command=translated,
            source="slash_translator",
        )

    template = HARNESS_MODEL_COMMANDS.get(target, "/model {model}")
    return CommandTranslation(
        intent="model",
        target_harness=target,
        value=clean_model,
        command=template.format(model=clean_model),
        source="declarative",
    )


def build_mode_command(
    harness: str,
    mode_name: str,
    *,
    from_harness: Optional[str] = None,
) -> CommandTranslation:
    """Build a harness-native `/mode <name>` command."""
    target = normalize_harness_name(harness)
    clean_mode = (mode_name or "").strip()
    if not clean_mode:
        raise ValueError("mode_name must be a non-empty string")

    raw_cmd = f"/mode {clean_mode}"
    translated = _try_slash_translator(raw_cmd, target, from_harness)
    if translated:
        return CommandTranslation(
            intent="mode",
            target_harness=target,
            value=clean_mode,
            command=translated,
            source="slash_translator",
        )

    template = HARNESS_MODE_COMMANDS.get(target, "/mode {mode}")
    return CommandTranslation(
        intent="mode",
        target_harness=target,
        value=clean_mode,
        command=template.format(mode=clean_mode),
        source="declarative",
    )


def translate_model_or_mode_command(
    cmd: str,
    to_harness: str = "agy",
    from_harness: Optional[str] = None,
) -> CommandTranslation:
    """Translate a `/model <arg>` or `/mode <arg>` command to `to_harness`."""
    parts = (cmd or "").strip().split(None, 1)
    if len(parts) < 2:
        raise ValueError(f"Expected '/model <name>' or '/mode <name>', got: {cmd!r}")
    token = parts[0].lower()
    if not token.startswith("/"):
        token = "/" + token
    arg = parts[1].strip()
    if token == "/model":
        return build_model_command(to_harness, arg, from_harness=from_harness)
    if token == "/mode":
        return build_mode_command(to_harness, arg, from_harness=from_harness)
    raise ValueError(f"Unsupported command {token!r}; expected /model or /mode")


def deliver_tmux_command(
    session: str,
    command: str,
    *,
    harness: str = "agy",
    socket: Optional[str] = None,
    pane_id: str = "",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Deliver a command string to a live tmux session (or simulate when `dry_run=True`)."""
    norm_harness = normalize_harness_name(harness)
    resolved_socket = socket or norm_harness
    result: Dict[str, Any] = {
        "ok": False,
        "dry_run": bool(dry_run),
        "session": session,
        "harness": norm_harness,
        "socket": resolved_socket,
        "pane_id": pane_id,
        "command": command,
        "method": "dry_run" if dry_run else "none",
    }
    if dry_run:
        result["ok"] = True
        return result

    if not session:
        result["error"] = "session is required for live tmux delivery"
        return result

    try:
        from agent import agent_auto_capture as _capture

        ok = bool(
            _capture.send_keys_to_session(
                session,
                command,
                socket=resolved_socket,
                allow_default=True,
                enter=True,
                pane_id=pane_id,
            )
        )
        result["ok"] = ok
        result["method"] = "send_keys_to_session"
        if ok:
            return result
    except Exception as exc:
        result["capture_error"] = str(exc)

    # Fallback to harness.deliver_keys if registry is available
    try:
        from agent.harnesses.registry import get_harness

        h = get_harness(norm_harness)
        if h is not None:
            ok = bool(h.deliver_keys(session, f"{command}\n", socket=resolved_socket))
            result["ok"] = ok
            result["method"] = "harness_deliver_keys"
    except Exception as exc:
        result["harness_error"] = str(exc)

    return result


def confirm_pre_prompt_model(
    harness: str,
    target_model: str,
    *,
    current_model: Optional[str] = None,
    session: Optional[str] = None,
    socket: Optional[str] = None,
    pane_id: str = "",
    prompt: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Confirm or switch the active model BEFORE sending a prompt to a TUI session.

    If `current_model` already matches `target_model`, no `/model` command is
    dispatched. Otherwise, builds `/model <target_model>` and (if `session` is
    provided) delivers it before returning readiness for prompt entry.
    """
    norm_harness = normalize_harness_name(harness)
    cur = (current_model or "").strip()
    tgt = (target_model or "").strip()
    if not tgt:
        raise ValueError("target_model must be non-empty")

    already_active = bool(cur and cur.lower() == tgt.lower())
    commands_to_send: List[str] = []
    deliveries: List[Dict[str, Any]] = []

    if not already_active:
        translation = build_model_command(norm_harness, tgt)
        commands_to_send.append(translation.command)
        if session:
            deliveries.append(
                deliver_tmux_command(
                    session,
                    translation.command,
                    harness=norm_harness,
                    socket=socket,
                    pane_id=pane_id,
                    dry_run=dry_run,
                )
            )

    if prompt and session:
        deliveries.append(
            deliver_tmux_command(
                session,
                prompt,
                harness=norm_harness,
                socket=socket,
                pane_id=pane_id,
                dry_run=dry_run,
            )
        )

    ok = all(d.get("ok", False) for d in deliveries) if deliveries else True
    return {
        "ok": ok,
        "confirmed": True,
        "switched": not already_active,
        "harness": norm_harness,
        "previous_model": current_model,
        "model": tgt,
        "commands": commands_to_send,
        "deliveries": deliveries,
        "dry_run": bool(dry_run),
    }


def switch_model_mid_run(
    session: str,
    harness: str,
    target_model: str,
    *,
    socket: Optional[str] = None,
    pane_id: str = "",
    mode: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Issue a mid-run `/model` (and optional `/mode`) switch to a live TUI session."""
    norm_harness = normalize_harness_name(harness)
    commands: List[str] = [build_model_command(norm_harness, target_model).command]
    if mode:
        commands.append(build_mode_command(norm_harness, mode).command)

    deliveries = [
        deliver_tmux_command(
            session,
            cmd,
            harness=norm_harness,
            socket=socket,
            pane_id=pane_id,
            dry_run=dry_run,
        )
        for cmd in commands
    ]
    return {
        "ok": all(d.get("ok", False) for d in deliveries),
        "session": session,
        "harness": norm_harness,
        "model": target_model,
        "mode": mode,
        "commands": commands,
        "deliveries": deliveries,
        "dry_run": bool(dry_run),
    }


# ---------------------------------------------------------------------------
# 2. Event Stream Emission + Simultaneous Model & Hat Switching
# ---------------------------------------------------------------------------


def emit_model_hat_event(
    event_type: str,
    payload: Mapping[str, Any],
    *,
    socket_path: Optional[str] = None,
    event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> bool:
    """Emit a structured model/hat event to `agent_event_stream.py` (and optional sink)."""
    event: Dict[str, Any] = {
        "event": event_type,
        "timestamp": _utc_now_iso(),
        **dict(payload),
    }

    if event_sink is not None:
        try:
            event_sink(dict(event))
        except Exception:
            pass

    candidates: List[str] = []
    if socket_path:
        candidates.append(socket_path)
    elif _event_stream is not None:
        candidates.extend(
            [
                getattr(_event_stream, "DEFAULT_SOCKET_PATH", ""),
                getattr(_event_stream, "FALLBACK_SOCKET_PATH", ""),
            ]
        )
    else:
        candidates.extend(
            [
                f"/run/user/{os.getuid()}/pixos-agent-events.sock",
                os.path.expanduser("~/.local/state/pixos/agent-events.sock"),
            ]
        )

    target = next((p for p in candidates if p and os.path.exists(p)), None)
    if not target:
        return event_sink is not None

    sock = _socket_mod.socket(_socket_mod.AF_UNIX, _socket_mod.SOCK_STREAM)
    try:
        sock.settimeout(0.5)
        sock.connect(target)
        sock.sendall((json.dumps(event) + "\n").encode("utf-8"))
        return True
    except Exception:
        return event_sink is not None
    finally:
        try:
            sock.close()
        except Exception:
            pass


def apply_persona_and_model_change(
    session_id: str,
    *,
    harness: str = "agy",
    model: Optional[str] = None,
    hat: Optional[str] = None,
    mode: Optional[str] = None,
    session: Optional[str] = None,
    socket: Optional[str] = None,
    pane_id: str = "",
    reason: str = "",
    stepped_down: Optional[bool] = None,
    state_store: Optional[ModelStateStore] = None,
    state_path: Optional[Union[str, Path]] = None,
    deliver: bool = True,
    dry_run: bool = False,
    socket_path: Optional[str] = None,
    event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Atomically change `model`, `hat`, `mode`, or multiple simultaneously.

    Persists updated per-session state in `ModelStateStore`, optionally delivers
    tmux `/model` and `/mode` commands, and emits structured `model_changed`,
    `hat_changed`, and (when both change) `model_and_hat_changed` events.
    """
    if model is None and hat is None and mode is None:
        raise ValueError("At least one of model, hat, or mode must be specified")

    store = state_store or ModelStateStore(state_path=state_path)
    norm_harness = normalize_harness_name(harness)
    state = store.get_or_create(session_id, harness=norm_harness)

    old_model = state.model
    old_hat = state.hat
    old_mode = state.mode

    model_changed = model is not None and model != old_model
    hat_changed = hat is not None and hat != old_hat
    mode_changed = mode is not None and mode != old_mode

    if model is not None:
        if state.initial_model is None:
            state.initial_model = old_model or model
        state.model = model
    if hat is not None:
        state.hat = hat
    if mode is not None:
        state.mode = mode
    if stepped_down is not None:
        state.stepped_down = bool(stepped_down)
        if stepped_down and reason:
            state.step_down_reason = reason

    commands: List[str] = []
    deliveries: List[Dict[str, Any]] = []
    target_session = session or session_id

    if model_changed and model is not None:
        commands.append(build_model_command(norm_harness, model).command)
    if mode_changed and mode is not None:
        commands.append(build_mode_command(norm_harness, mode).command)

    if deliver and commands:
        for cmd in commands:
            deliveries.append(
                deliver_tmux_command(
                    target_session,
                    cmd,
                    harness=norm_harness,
                    socket=socket,
                    pane_id=pane_id,
                    dry_run=dry_run,
                )
            )

    history_entry = {
        "timestamp": _utc_now_iso(),
        "old_model": old_model,
        "new_model": state.model,
        "old_hat": old_hat,
        "new_hat": state.hat,
        "old_mode": old_mode,
        "new_mode": state.mode,
        "reason": reason,
        "commands": list(commands),
    }
    state.history.append(history_entry)
    store.save(state)

    emitted_events: List[str] = []
    base_payload = {
        "session_id": session_id,
        "session": target_session,
        "harness": norm_harness,
        "reason": reason,
    }

    if model_changed:
        ev_payload = {
            **base_payload,
            "old_model": old_model,
            "new_model": state.model,
        }
        emit_model_hat_event(
            "model_changed",
            ev_payload,
            socket_path=socket_path,
            event_sink=event_sink,
        )
        emitted_events.append("model_changed")

    if hat_changed:
        ev_payload = {
            **base_payload,
            "old_hat": old_hat,
            "new_hat": state.hat,
        }
        emit_model_hat_event(
            "hat_changed",
            ev_payload,
            socket_path=socket_path,
            event_sink=event_sink,
        )
        emitted_events.append("hat_changed")

    if model_changed and hat_changed:
        ev_payload = {
            **base_payload,
            "old_model": old_model,
            "new_model": state.model,
            "old_hat": old_hat,
            "new_hat": state.hat,
        }
        emit_model_hat_event(
            "model_and_hat_changed",
            ev_payload,
            socket_path=socket_path,
            event_sink=event_sink,
        )
        emitted_events.append("model_and_hat_changed")

    return {
        "ok": all(d.get("ok", False) for d in deliveries) if deliveries else True,
        "session_id": session_id,
        "harness": norm_harness,
        "model_changed": model_changed,
        "hat_changed": hat_changed,
        "mode_changed": mode_changed,
        "old_model": old_model,
        "new_model": state.model,
        "old_hat": old_hat,
        "new_hat": state.hat,
        "old_mode": old_mode,
        "new_mode": state.mode,
        "commands": commands,
        "deliveries": deliveries,
        "emitted_events": emitted_events,
        "state": state.to_dict(),
    }


def switch_model_and_hat(
    session_id: str,
    *,
    model: Optional[str] = None,
    hat: Optional[str] = None,
    mode: Optional[str] = None,
    harness: str = "agy",
    session: Optional[str] = None,
    socket: Optional[str] = None,
    pane_id: str = "",
    reason: str = "",
    state_store: Optional[ModelStateStore] = None,
    state_path: Optional[Union[str, Path]] = None,
    deliver: bool = True,
    dry_run: bool = False,
    socket_path: Optional[str] = None,
    event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Alias for `apply_persona_and_model_change`."""
    return apply_persona_and_model_change(
        session_id,
        harness=harness,
        model=model,
        hat=hat,
        mode=mode,
        session=session,
        socket=socket,
        pane_id=pane_id,
        reason=reason,
        state_store=state_store,
        state_path=state_path,
        deliver=deliver,
        dry_run=dry_run,
        socket_path=socket_path,
        event_sink=event_sink,
    )


# ---------------------------------------------------------------------------
# 3. Diagnosis-to-Execution Step-Down Policy & Swarm Evaluation
# ---------------------------------------------------------------------------


def should_step_down(
    policy: ModelStepDownPolicy,
    run_state: Mapping[str, Any],
    session_state: Optional[SessionModelState] = None,
) -> Tuple[bool, str]:
    """Determine whether a run should step down from diagnosis to execution model.

    Returns `(should_trigger, reason)`.
    """
    if not policy.enabled:
        return False, "policy_disabled"

    if session_state is not None and session_state.stepped_down:
        return False, "already_stepped_down"

    current_model = run_state.get("current_model") or (
        session_state.model if session_state else None
    )
    if current_model and current_model.lower() == policy.step_down_model.lower():
        return False, "already_on_step_down_model"

    if policy.trigger_on_diagnosis_complete and bool(run_state.get("diagnosis_complete")):
        return True, "diagnosis_complete"

    turn_count = int(run_state.get("turn_count", 0) or 0)
    if policy.step_down_after_turns > 0 and turn_count >= policy.step_down_after_turns:
        return True, f"turn_count>={policy.step_down_after_turns}"

    tui_state = str(run_state.get("state", "")).strip().lower()
    if policy.trigger_on_idle and tui_state == "idle_at_prompt":
        return True, "idle_at_prompt"

    return False, "waiting"


def evaluate_step_down(
    run_state: Mapping[str, Any],
    policy: ModelStepDownPolicy,
    *,
    state_store: Optional[ModelStateStore] = None,
    state_path: Optional[Union[str, Path]] = None,
    deliver: bool = True,
    dry_run: bool = False,
    socket_path: Optional[str] = None,
    event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Evaluate a single run against `ModelStepDownPolicy` and apply step-down if triggered."""
    store = state_store or ModelStateStore(state_path=state_path)
    run_id = str(run_state.get("run_id") or run_state.get("session") or "")
    if not run_id:
        raise ValueError("run_state must include 'run_id' or 'session'")

    harness = normalize_harness_name(str(run_state.get("harness", "agy")))
    session_state = store.get(run_id)
    if session_state is None:
        session_state = SessionModelState(
            session_id=run_id,
            harness=harness,
            model=run_state.get("current_model") or policy.initial_model,
            hat=run_state.get("current_hat"),
            initial_model=policy.initial_model,
            turn_count=int(run_state.get("turn_count", 0) or 0),
        )
        store.save(session_state)

    trigger, reason = should_step_down(policy, run_state, session_state)
    if not trigger:
        return {
            "triggered": False,
            "run_id": run_id,
            "reason": reason,
            "model": session_state.model,
            "hat": session_state.hat,
        }

    change = apply_persona_and_model_change(
        run_id,
        harness=harness,
        model=policy.step_down_model,
        hat=policy.step_down_hat,
        mode=policy.step_down_mode,
        session=run_state.get("session") or run_id,
        socket=run_state.get("socket"),
        pane_id=str(run_state.get("pane_id", "")),
        reason=f"step_down:{reason}",
        stepped_down=True,
        state_store=store,
        deliver=deliver,
        dry_run=dry_run,
        socket_path=socket_path,
        event_sink=event_sink,
    )
    return {
        "triggered": True,
        "run_id": run_id,
        "reason": reason,
        **change,
    }


def _resolve_policy_for_run(
    run_state: Mapping[str, Any],
    policies: Union[ModelStepDownPolicy, Mapping[str, ModelStepDownPolicy]],
) -> Optional[ModelStepDownPolicy]:
    if isinstance(policies, ModelStepDownPolicy):
        return policies
    run_id = str(run_state.get("run_id") or "")
    session = str(run_state.get("session") or "")
    harness = normalize_harness_name(str(run_state.get("harness", "agy")))
    for key in (run_id, session, harness, "default"):
        if key and key in policies:
            return policies[key]
    return None


def evaluate_swarm_model_stepdown(
    run_states: Iterable[Mapping[str, Any]],
    policies: Union[ModelStepDownPolicy, Mapping[str, ModelStepDownPolicy]],
    *,
    state_store: Optional[ModelStateStore] = None,
    state_path: Optional[Union[str, Path]] = None,
    deliver: bool = True,
    dry_run: bool = False,
    socket_path: Optional[str] = None,
    event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> List[Dict[str, Any]]:
    """Central `/pixos` swarm helper to inspect live TUI runs and apply step-downs."""
    store = state_store or ModelStateStore(state_path=state_path)
    results: List[Dict[str, Any]] = []
    for run_state in run_states:
        policy = _resolve_policy_for_run(run_state, policies)
        if policy is None:
            results.append(
                {
                    "triggered": False,
                    "run_id": str(run_state.get("run_id") or run_state.get("session") or ""),
                    "reason": "no_matching_policy",
                }
            )
            continue
        results.append(
            evaluate_step_down(
                run_state,
                policy,
                state_store=store,
                deliver=deliver,
                dry_run=dry_run,
                socket_path=socket_path,
                event_sink=event_sink,
            )
        )
    return results
