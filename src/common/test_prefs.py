#!/usr/bin/env python3
"""Layered test-display preferences (user defaults + per-agent overrides).

Single source of truth for headless-test display refinements shared by
the canonical runners (`pixos test`, `run_all_tests.py`) and the
`pixos test-display` CLI:

  ~/.config/pixos/test_display.json   ($PIXOS_TEST_DISPLAY_FILE overrides)

Schema (all keys optional; absent file == all built-ins):
  {
    "head": 2,                 # preferred slot (0/host = ambient opt-in)
    "size": "1920x1200",       # canonical slot geometry
    "scale": 1,                # output scale
    "notify": false,           # desktop pings on failure / no-slot
    "agents": {                # per-agent overrides (same keys, minus agents)
      "worker-muse-woagy002": {"head": 2, "size": "1280x800"}
    }
  }

Resolution order (strongest first):
  explicit argument > process env > agent scope > user scope > built-in.

Agent identity comes from $PIXOS_TEST_AGENT (set by agent spawn wrappers
or `pixos test --as-agent <id>`); unset means user scope.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

PREFS_FILE_ENV = "PIXOS_TEST_DISPLAY_FILE"
AGENT_ENV = "PIXOS_TEST_AGENT"
HEAD_ENV = "PIXOS_TEST_HEAD"
SIZE_ENV = "PIXOS_TEST_SIZE"
SCALE_ENV = "PIXOS_TEST_SCALE"
NOTIFY_ENV = "PIXOS_TEST_NOTIFY"

BUILTIN_HEAD = 1
BUILTIN_SIZE = "1920x1200"
BUILTIN_SCALE = 1
BUILTIN_NOTIFY = False

SIZE_RE = re.compile(r"^(\d{3,5})x(\d{3,5})$")
REFINABLE_KEYS = ("head", "size", "scale", "notify")

__all__ = [
    "PREFS_FILE_ENV",
    "AGENT_ENV",
    "HEAD_ENV",
    "SIZE_ENV",
    "SCALE_ENV",
    "NOTIFY_ENV",
    "BUILTIN_HEAD",
    "BUILTIN_SIZE",
    "BUILTIN_SCALE",
    "BUILTIN_NOTIFY",
    "REFINABLE_KEYS",
    "prefs_file",
    "load_prefs",
    "save_prefs",
    "check_size",
    "check_scale",
    "parse_size",
    "current_agent",
    "get_pref",
    "set_pref",
    "clear_pref",
    "resolve_prefs",
]


def prefs_file() -> Path:
    override = os.environ.get(PREFS_FILE_ENV)
    if override:
        return Path(override)
    return Path.home() / ".config" / "pixos" / "test_display.json"


def load_prefs() -> Dict[str, Any]:
    """Read the prefs file; missing/unparseable yields {} (never raises)."""
    try:
        with open(prefs_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_prefs(data: Dict[str, Any]) -> Path:
    """Atomically write the prefs file, creating parent dirs. Returns path."""
    path = prefs_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return path


def parse_size(value: str) -> Optional[Tuple[int, int]]:
    """Parse WxH into (width, height); None when malformed."""
    m = SIZE_RE.match((value or "").strip().lower())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def check_size(value: str) -> str:
    """Validate WxH; raises ValueError on garbage. Returns normalized."""
    parsed = parse_size(value)
    if not parsed:
        raise ValueError(f"invalid size '{value}' (want WxH, e.g. 1920x1200)")
    return f"{parsed[0]}x{parsed[1]}"


def check_scale(value: Any) -> int:
    """Validate output scale (1-3); raises ValueError outside."""
    try:
        scale = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"invalid scale '{value}' (want 1-3)")
    if scale < 1 or scale > 3:
        raise ValueError(f"invalid scale '{value}' (want 1-3)")
    return scale


def current_agent() -> Optional[str]:
    """Agent scope id from the environment, or None for user scope."""
    ident = (os.environ.get(AGENT_ENV) or "").strip()
    return ident or None


def _scope_dict(data: Dict[str, Any], agent: Optional[str]) -> Dict[str, Any]:
    if agent:
        agents = data.get("agents")
        if isinstance(agents, dict):
            sub = agents.get(agent)
            if isinstance(sub, dict):
                return sub
    return {}


def get_pref(key: str, agent: Optional[str] = None) -> Any:
    """Stored pref: agent scope wins over user scope; None when unset."""
    if key not in REFINABLE_KEYS:
        raise ValueError(f"unknown pref '{key}' (one of: {', '.join(REFINABLE_KEYS)})")
    if agent is None:
        agent = current_agent()
    data = load_prefs()
    scoped = _scope_dict(data, agent).get(key)
    if scoped is not None:
        return scoped
    return data.get(key)


def set_pref(key: str, value: Any, agent: Optional[str] = None) -> Any:
    """Store a pref at user or agent scope. Returns the stored value."""
    if key not in REFINABLE_KEYS:
        raise ValueError(f"unknown pref '{key}' (one of: {', '.join(REFINABLE_KEYS)})")
    if key == "size":
        value = check_size(value)
    elif key == "scale":
        value = check_scale(value)
    elif key == "notify":
        value = bool(value)
    elif key == "head":
        value = str(value).strip()
    data = load_prefs()
    if agent:
        agents = data.get("agents")
        if not isinstance(agents, dict):
            agents = {}
            data["agents"] = agents
        sub = agents.get(agent)
        if not isinstance(sub, dict):
            sub = {}
            agents[agent] = sub
        sub[key] = value
    else:
        data[key] = value
    save_prefs(data)
    return value


def clear_pref(key: str, agent: Optional[str] = None) -> bool:
    """Remove a stored pref. Returns True when something was removed."""
    if key not in REFINABLE_KEYS:
        raise ValueError(f"unknown pref '{key}' (one of: {', '.join(REFINABLE_KEYS)})")
    data = load_prefs()
    if agent:
        agents = data.get("agents")
        if not isinstance(agents, dict):
            return False
        sub = agents.get(agent)
        if not isinstance(sub, dict) or key not in sub:
            return False
        del sub[key]
        if not sub:
            del agents[agent]
        if not agents:
            data.pop("agents", None)
    elif key not in data:
        return False
    else:
        del data[key]
    save_prefs(data)
    return True


def _env_pref(key: str) -> Any:
    if key == "head":
        val = os.environ.get(HEAD_ENV, "").strip()
        return val or None
    if key == "size":
        val = os.environ.get(SIZE_ENV, "").strip()
        return val or None
    if key == "scale":
        val = os.environ.get(SCALE_ENV, "").strip()
        return val or None
    if key == "notify":
        return os.environ.get(NOTIFY_ENV) == "1" or None
    return None


def resolve_prefs(agent: Optional[str] = None,
                  explicit: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Resolve the full pref set: explicit > env > agent > user > builtin."""
    if agent is None:
        agent = current_agent()
    explicit = explicit or {}
    out: Dict[str, Any] = {}
    for key in REFINABLE_KEYS:
        if key in explicit and explicit[key] is not None:
            out[key] = explicit[key]
            continue
        env_val = _env_pref(key)
        if env_val is not None:
            out[key] = env_val
            continue
        stored = get_pref(key, agent)
        if stored is not None:
            out[key] = stored
            continue
        out[key] = {"head": BUILTIN_HEAD, "size": BUILTIN_SIZE,
                    "scale": BUILTIN_SCALE, "notify": BUILTIN_NOTIFY}[key]
    return out
