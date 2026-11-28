"""
PiX OS shared model/harness defaults (non-secret preferences).

Single source of truth for printable default selections shared by the
`pix default` CLI, the System One classifier resolvers, hat harness
spawns, and the GTK agent menu (via `pix default --json`):

  ~/.config/pixos/defaults.json   ($PIXOS_DEFAULTS_FILE overrides)

Schema (all keys optional; absent file == all built-ins):
  {
    "classifier": "typesafe/jev-router",
    "single_turn_llm": "qwen/qwen3.8-omni-flash",
    "harness_models": {"agy": "flash", "pi": null}
  }

Unlike the pix credential store (0600, values never printed), these
values are printable identifiers and are shown by `pix default`.

Resolution order everywhere (weakest last, mirroring pix E3):
  explicit argument > process env > this file > built-in.
"""

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

BUILTIN_CLASSIFIER = "typesafe/jev-router"
BUILTIN_SINGLE_TURN_LLM = "qwen/qwen3.8-omni-flash"
BUILTIN_APPROVAL_MODE = "auto"

CLASSIFIER_ENV_VAR = "PIXOS_SYSTEM_ONE_MODEL"
SINGLE_TURN_ENV_VAR = "PIXOS_SINGLE_TURN_MODEL"
APPROVAL_MODE_ENV_VAR = "PIXOS_APPROVAL_MODE"

VALID_APPROVAL_MODES = ("auto", "manual")
KNOWN_HARNESSES = ("agy", "pi", "claude", "muse", "opencode", "codex", "crush")
HARNESS_ALIASES = {"antigravity": "agy", "claude-code": "claude"}

MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")


def defaults_file() -> Path:
    override = os.environ.get("PIXOS_DEFAULTS_FILE")
    if override:
        return Path(override)
    return Path.home() / ".config" / "pixos" / "defaults.json"


def load_defaults() -> Dict[str, Any]:
    """Read the prefs file; missing/unparseable file yields {} (never raises)."""
    path = defaults_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_defaults(data: Dict[str, Any]) -> Path:
    """Atomically write the prefs file, creating parent dirs. Returns path."""
    path = defaults_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return path


def normalize_harness(name: str) -> str:
    cleaned = (name or "").strip().lower()
    cleaned = HARNESS_ALIASES.get(cleaned, cleaned)
    if cleaned not in KNOWN_HARNESSES:
        raise ValueError(
            f"unknown harness '{name}' (one of: {', '.join(KNOWN_HARNESSES)})")
    return cleaned


def check_model(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or not MODEL_RE.match(cleaned):
        raise ValueError(f"invalid model identifier '{value}'")
    return cleaned


def get_classifier() -> Optional[str]:
    val = load_defaults().get("classifier")
    return val if isinstance(val, str) and val else None


def set_classifier(model: str) -> str:
    data = load_defaults()
    data["classifier"] = check_model(model)
    save_defaults(data)
    return data["classifier"]


def get_single_turn_llm() -> Optional[str]:
    val = load_defaults().get("single_turn_llm")
    return val if isinstance(val, str) and val else None


def set_single_turn_llm(model: str) -> str:
    data = load_defaults()
    data["single_turn_llm"] = check_model(model)
    save_defaults(data)
    return data["single_turn_llm"]


def get_harness_model(harness: str) -> Optional[str]:
    """Stored per-harness model, or None when unset (harness builtin applies)."""
    name = normalize_harness(harness)
    section = load_defaults().get("harness_models", {})
    if not isinstance(section, dict):
        return None
    val = section.get(name)
    return val if isinstance(val, str) and val else None


def set_harness_model(harness: str, model: Optional[str]) -> Optional[str]:
    """Store (or, with None, clear) the per-harness model. Returns stored value."""
    name = normalize_harness(harness)
    data = load_defaults()
    section = data.get("harness_models")
    if not isinstance(section, dict):
        section = {}
        data["harness_models"] = section
    if model is None:
        section.pop(name, None)
        save_defaults(data)
        return None
    section[name] = check_model(model)
    save_defaults(data)
    return section[name]


HUB_CONFIG_ENV_VAR = "PIXOS_HUB_CONFIG"
BUILTIN_MANAGED_HARNESS = "agy"


def _hub_config_candidates() -> list:
    """hub_config.sh locations, most authoritative first."""
    cands = []
    env = os.environ.get(HUB_CONFIG_ENV_VAR)
    if env:
        cands.append(env)
    home = os.path.expanduser("~")
    cands.append(os.path.join(
        home, ".config", "tmux", "scripts", "hub_config.sh"))
    try:
        root = os.environ.get("PIXOS_ROOT") or ""
        if not root:
            here = os.path.realpath(__file__)
            for _ in range(6):
                here = os.path.dirname(here)
                if os.path.basename(here) == "pixos":
                    root = here
                    break
        if root:
            cands.append(os.path.join(
                root, "system", "configuration", "config",
                "tmux", "scripts", "hub_config.sh"))
    except Exception:
        pass
    return cands


def managed_default_harness(path: Optional[str] = None) -> str:
    """The trix [H] managed default harness (AGENT_CLI).

    Reads hub_config.sh (explicit path > $PIXOS_HUB_CONFIG > live user
    config > repo copy) and validates against SUPPORTED_AGENTS. Never
    raises: unreadable/missing/unknown values fall back to "agy".
    """
    candidates = [path] if path else _hub_config_candidates()
    for cand in candidates:
        try:
            if not cand or not os.path.isfile(cand):
                continue
            cli = supported = None
            with open(cand, "r", encoding="utf-8",
                      errors="replace") as fh:
                for line in fh:
                    m = re.match(
                        r'\s*(?:export\s+)?AGENT_CLI\s*=\s*["\']?([^"\'\s#;]+)',
                        line)
                    if m:
                        cli = m.group(1).strip().lower()
                        continue
                    m = re.match(
                        r'\s*(?:export\s+)?SUPPORTED_AGENTS\s*=\s*["\']([^"\']+)["\']',
                        line)
                    if m:
                        supported = m.group(1).split()
            if cli and (not supported or cli in supported):
                return cli
        except Exception:
            continue
    return BUILTIN_MANAGED_HARNESS


def set_managed_default_harness(name: str, path: Optional[str] = None) -> str:
    """Set the managed default harness (AGENT_CLI) in hub_config.sh.

    Single shared writer for trix/spawn/plan: validates against
    SUPPORTED_AGENTS, preserves every other line, writes atomically.
    Raises ValueError for unsupported names or missing AGENT_CLI line.
    """
    cleaned = (name or "").strip().lower()
    cleaned = HARNESS_ALIASES.get(cleaned, cleaned)
    cands = [path] if path else _hub_config_candidates()
    target = next((c for c in cands if c and os.path.isfile(c)), None)
    if target is None:
        raise ValueError("no hub_config.sh found to update")
    supported = None
    try:
        with open(target, "r", encoding="utf-8",
                  errors="replace") as fh:
            text = fh.read()
        m = re.search(
            r'(?:export\s+)?SUPPORTED_AGENTS\s*=\s*["\']([^"\']+)["\']',
            text)
        if m:
            supported = m.group(1).split()
    except OSError as e:
        raise ValueError(f"cannot read {target}: {e}")
    if supported is not None and cleaned not in supported:
        raise ValueError(
            f"unsupported harness '{name}' (one of: {' '.join(supported)})")
    lines = text.splitlines(keepends=True)
    out = []
    replaced = False
    for line in lines:
        nl = "\n" if line.endswith("\n") else ""
        body = line.rstrip("\n")
        m = re.match(
            r'(\s*(?:export\s+)?AGENT_CLI\s*=\s*["\']?)([^"\'\s#;]+)(.*)',
            body)
        if m and not replaced:
            out.append(f"{m.group(1)}{cleaned}{m.group(3)}{nl}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        raise ValueError(f"no AGENT_CLI export found in {target}")
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(out)
    os.replace(tmp, target)
    return cleaned


def check_approval_mode(value: str) -> str:
    cleaned = (value or "").strip().lower()
    if cleaned not in VALID_APPROVAL_MODES:
        raise ValueError(
            f"invalid approval mode '{value}' (must be 'auto' or 'manual')"
        )
    return cleaned


def get_approval_mode(scope: Optional[str] = None) -> Optional[str]:
    data = load_defaults()
    if scope in ("headful", "headless"):
        sub = data.get(scope, {})
        if isinstance(sub, dict) and sub.get("approval_mode"):
            return sub["approval_mode"]
    val = data.get("approval_mode")
    return val if isinstance(val, str) and val else None


def set_approval_mode(mode: str, scope: Optional[str] = None) -> str:
    cleaned = check_approval_mode(mode)
    data = load_defaults()
    if scope in ("headful", "headless"):
        sub = data.setdefault(scope, {})
        if not isinstance(sub, dict):
            sub = {}
            data[scope] = sub
        sub["approval_mode"] = cleaned
    else:
        data["approval_mode"] = cleaned
    save_defaults(data)
    return cleaned


def resolve_approval_mode(
    explicit: Optional[str] = None,
    session_name: Optional[str] = None,
    is_headful: Optional[bool] = None
) -> str:
    """
    Resolves approval mode according to strict hierarchy:
    1. Explicit function argument
    2. Environment variable ($PIXOS_APPROVAL_MODE)
    3. Session-specific override from ~/.config/pixos/session_modes.json (or pocket cards);
       when session_name is given but has no entry, the mod+a global gate
       decides (auto when ON, manual when OFF) instead of steps 4-6.
    4. Headful/headless scoped default (no session_name only)
    5. Global stored default (no session_name only)
    6. Builtin default ('auto') (no session_name only)
    """
    if explicit:
        return check_approval_mode(explicit)
    env_val = os.environ.get(APPROVAL_MODE_ENV_VAR)
    if env_val:
        try:
            return check_approval_mode(env_val)
        except ValueError:
            pass

    if session_name:
        try:
            sess_file = Path.home() / ".config" / "pixos" / "session_modes.json"
            if sess_file.exists():
                with open(sess_file, "r", encoding="utf-8") as f:
                    modes = json.load(f)
                    if session_name in modes:
                        mode_str = str(modes[session_name]).lower()
                        if mode_str in ("manual", "supervised"):
                            return "manual"
                        elif mode_str in ("auto", "autonomous"):
                            return "auto"
        except Exception:
            pass
        # No explicit entry: inherit the mod+a global gate (planning/31)
        # instead of falling through to scoped/global/builtin defaults, so
        # OFF unambiguously holds for unknown sessions.
        return "auto" if is_agent_auto_enabled() else "manual"

    if is_headful is True:
        mode = get_approval_mode(scope="headful")
        if mode:
            return mode
    elif is_headful is False:
        mode = get_approval_mode(scope="headless")
        if mode:
            return mode

    return get_approval_mode() or BUILTIN_APPROVAL_MODE


def _agent_auto_state_files():
    """Candidate mod+a state files, primary first (mirrors agent_auto)."""
    home = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
    return [
        Path(home) / ".config" / "pixos" / "agent_auto_state.json",
        Path(home) / ".local" / "share" / "system-menus" / "agent_auto_state.json",
    ]


def is_agent_auto_enabled() -> bool:
    """Canonical mod+a global gate: True only when the user toggled Auto ON.

    First readable state file wins; missing/unparseable files and any error
    fail closed (False), matching agent_auto.DEFAULT_STATE["enabled"].
    Single global gate per planning/31-approval-engine-gate-unification.md.
    """
    for path in _agent_auto_state_files():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return bool(data.get("enabled", False))
    return False


FALLBACK_ENV_VAR = "PIXOS_HARNESS_FALLBACK"
BUILTIN_FALLBACK_ENABLED = False
BUILTIN_FALLBACK_MIN_PCT = 15.0
BUILTIN_FALLBACK_HARNESS = "muse"


def get_harness_fallback() -> Dict[str, Any]:
    """Preservation fallback config: swap default harness when quota is low.

    Schema inside defaults.json (all keys optional)::
      {"harness_fallback": {"enabled": bool, "min_pct": float,
                            "fallback": "<harness>"}}
    Env PIXOS_HARNESS_FALLBACK="enabled,min_pct,fallback" overrides file.
    Absent file/env yields built-ins (disabled, 15%, muse). Never raises.
    """
    data = load_defaults()
    section = data.get("harness_fallback")
    cfg: Dict[str, Any] = dict(section) if isinstance(section, dict) else {}
    env = os.environ.get(FALLBACK_ENV_VAR)
    if env:
        try:
            parts = [p.strip() for p in env.split(",")]
            cfg["enabled"] = parts[0].lower() in ("1", "true", "yes", "on") if len(parts) > 0 and parts[0] else cfg.get("enabled")
            if len(parts) > 1 and parts[1]:
                cfg["min_pct"] = float(parts[1])
            if len(parts) > 2 and parts[2]:
                cfg["fallback"] = normalize_harness(parts[2])
        except (ValueError, IndexError):
            pass
    try:
        enabled = bool(cfg.get("enabled", BUILTIN_FALLBACK_ENABLED))
    except Exception:
        enabled = BUILTIN_FALLBACK_ENABLED
    try:
        min_pct = float(cfg.get("min_pct", BUILTIN_FALLBACK_MIN_PCT))
    except (TypeError, ValueError):
        min_pct = BUILTIN_FALLBACK_MIN_PCT
    try:
        fallback = normalize_harness(str(cfg.get("fallback", BUILTIN_FALLBACK_HARNESS)))
    except ValueError:
        fallback = BUILTIN_FALLBACK_HARNESS
    return {"enabled": enabled, "min_pct": min_pct, "fallback": fallback}


def set_harness_fallback(enabled: Optional[bool] = None,
                         min_pct: Optional[float] = None,
                         fallback: Optional[str] = None) -> Dict[str, Any]:
    """Store preservation fallback config. Returns the stored config."""
    data = load_defaults()
    section = data.get("harness_fallback")
    if not isinstance(section, dict):
        section = {}
        data["harness_fallback"] = section
    if enabled is not None:
        section["enabled"] = bool(enabled)
    if min_pct is not None:
        value = float(min_pct)
        if not 0 < value <= 100:
            raise ValueError(f"invalid min_pct '{min_pct}' (must be 0-100)")
        section["min_pct"] = value
    if fallback is not None:
        section["fallback"] = normalize_harness(fallback)
    save_defaults(data)
    return get_harness_fallback()


def evaluate_harness_fallback(snapshot: Dict[str, Any],
                              current: Optional[str] = None,
                              fallback_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Decide whether quota pressure should swap the default harness.

    Pure function over a harness-usage snapshot: finds the minimum
    agy pct_remaining (weekly/five_hour across accounts/groups); when
    the fallback is enabled and that minimum is below min_pct, recommends
    the fallback harness. Never raises; unknown shapes yield no swap.
    """
    cfg = fallback_cfg if isinstance(fallback_cfg, dict) else get_harness_fallback()
    result: Dict[str, Any] = {"swap": False, "reason": "fallback disabled",
                              "min_pct_remaining": None,
                              "target": current, "enabled": bool(cfg.get("enabled"))}
    if not cfg.get("enabled"):
        return result
    try:
        threshold = float(cfg.get("min_pct", BUILTIN_FALLBACK_MIN_PCT))
    except (TypeError, ValueError):
        threshold = BUILTIN_FALLBACK_MIN_PCT
    lowest: Optional[float] = None
    try:
        agy = (snapshot or {}).get("agy", {})
        if isinstance(agy, dict):
            for acct in agy.values():
                groups = acct.get("groups", {}) if isinstance(acct, dict) else {}
                if not isinstance(groups, dict):
                    continue
                for grp in groups.values():
                    if not isinstance(grp, dict):
                        continue
                    for key in ("five_hour_remaining", "weekly_remaining"):
                        val = grp.get(key)
                        if isinstance(val, (int, float)):
                            lowest = val if lowest is None else min(lowest, float(val))
    except Exception:
        lowest = None
    result["min_pct_remaining"] = lowest
    if lowest is None:
        result["reason"] = "no agy quota data in snapshot"
        return result
    if lowest < threshold:
        try:
            target = normalize_harness(str(cfg.get("fallback", BUILTIN_FALLBACK_HARNESS)))
        except ValueError:
            target = BUILTIN_FALLBACK_HARNESS
        result.update({"swap": target != (current or "").strip().lower(),
                       "reason": f"agy remaining {lowest:.1f}% below {threshold:.1f}% threshold",
                       "target": target})
        return result
    result["reason"] = f"agy remaining {lowest:.1f}% above {threshold:.1f}% threshold"
    return result


def get_scoped_model(scope: str, kind: str) -> Optional[str]:
    if scope not in ("headful", "headless"):
        return None
    k = "single_turn_llm" if kind in ("single_turn_llm", "oneshot", "oneshot_model") else "classifier"
    sub = load_defaults().get(scope, {})
    if isinstance(sub, dict):
        val = sub.get(k)
        return val if isinstance(val, str) and val else None
    return None


def set_scoped_model(scope: str, kind: str, model: Optional[str]) -> Optional[str]:
    if scope not in ("headful", "headless"):
        raise ValueError(f"invalid scope '{scope}', must be 'headful' or 'headless'")
    k = "single_turn_llm" if kind in ("single_turn_llm", "oneshot", "oneshot_model") else "classifier"
    data = load_defaults()
    sub = data.setdefault(scope, {})
    if not isinstance(sub, dict):
        sub = {}
        data[scope] = sub
    if model is None:
        sub.pop(k, None)
    else:
        sub[k] = check_model(model)
    save_defaults(data)
    return sub.get(k)


def _tree_model(
    role: str,
    program: Optional[str] = None,
    func: Optional[str] = None,
    harness: Optional[str] = None,
    hat: Optional[str] = None,
    work_order: Optional[str] = None,
) -> Optional[str]:
    """auto/models filetree lookup (None when unavailable). Never raises."""
    auto_dir = os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "auto"))
    added = os.path.isdir(auto_dir) and auto_dir not in sys.path
    try:
        if added:
            # Temporary: leaving auto/ on sys.path would shadow the `auto`
            # namespace package with auto/auto.py for later `import auto`.
            sys.path.insert(0, auto_dir)
        from models import resolve_model
        return resolve_model(
            role, program,
            func=func, harness=harness, hat=hat, work_order=work_order,
        )
    except Exception:
        return None
    finally:
        if added:
            try:
                sys.path.remove(auto_dir)
            except ValueError:
                pass


# Classifier routing failover read path. The magic layer arms this
# store when jev serves a foreign backend; honoring it here keeps
# configured surfaces (pix default, GTK menu) on the effective model.
# Mirrors magic/classify.py arming; keep TTL/file/dir in sync.
CLASSIFIER_FAILOVER_TTL_SEC = 1800
_CLASSIFIER_FAILOVER_FILE = "classifier_failover.json"


def _failover_log_dir() -> Path:
    override = os.environ.get("PIXOS_STEERING_LOG_DIR")
    if override:
        return Path(override)
    if os.environ.get("HERMETIC_GUARD") == "1" or os.environ.get("PIXOS_TEST"):
        home = os.environ.get("HOME") or os.path.expanduser("~")
        return Path(home) / ".config" / "pixos" / "steering"
    home = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
    return Path(home) / ".config" / "pixos" / "steering"


def classifier_failover_active() -> bool:
    """True while a routing failover is armed (False on any doubt)."""
    try:
        with open(_failover_log_dir() / _CLASSIFIER_FAILOVER_FILE,
                  "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = (data or {}).get("armed_at")
        return (isinstance(ts, (int, float))
                and (time.time() - ts) < CLASSIFIER_FAILOVER_TTL_SEC)
    except Exception:
        return False


def resolve_classifier(
    explicit: Optional[str] = None,
    session_name: Optional[str] = None,
    is_headful: Optional[bool] = None,
    program: Optional[str] = None,
    func: Optional[str] = None,
    harness: Optional[str] = None,
    hat: Optional[str] = None,
    work_order: Optional[str] = None
) -> str:
    if explicit:
        return explicit
    if classifier_failover_active():
        return resolve_single_turn_llm()
    env_val = os.environ.get(CLASSIFIER_ENV_VAR)
    if env_val:
        return env_val

    data = load_defaults()
    if is_headful is True and isinstance(data.get("headful"), dict) and data["headful"].get("classifier"):
        return data["headful"]["classifier"]
    elif is_headful is False and isinstance(data.get("headless"), dict) and data["headless"].get("classifier"):
        return data["headless"]["classifier"]

    stored = get_classifier()
    if stored:
        return stored
    return _tree_model(
        "classifier", program,
        func=func, harness=harness, hat=hat, work_order=work_order,
    ) or BUILTIN_CLASSIFIER


def resolve_single_turn_llm(
    explicit: Optional[str] = None,
    session_name: Optional[str] = None,
    is_headful: Optional[bool] = None,
    program: Optional[str] = None,
    func: Optional[str] = None,
    harness: Optional[str] = None,
    hat: Optional[str] = None,
    work_order: Optional[str] = None
) -> str:
    if explicit:
        return explicit
    env_val = os.environ.get(SINGLE_TURN_ENV_VAR)
    if env_val:
        return env_val

    data = load_defaults()
    if is_headful is True and isinstance(data.get("headful"), dict) and data["headful"].get("single_turn_llm"):
        return data["headful"]["single_turn_llm"]
    elif is_headful is False and isinstance(data.get("headless"), dict) and data["headless"].get("single_turn_llm"):
        return data["headless"]["single_turn_llm"]

    stored = get_single_turn_llm()
    if stored:
        return stored
    return _tree_model(
        "generative", program,
        func=func, harness=harness, hat=hat, work_order=work_order,
    ) or BUILTIN_SINGLE_TURN_LLM


def resolve_pix_openrouter_api_key() -> Optional[str]:
    """Reads the active (or fallback) openrouter API key from pix credentials store ~/.config/pix/keys.json."""
    keys_file = Path.home() / ".config" / "pix" / "keys.json"
    if not keys_file.exists():
        return None
    try:
        with open(keys_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        accounts = data.get("accounts", {})
        active = data.get("active", {})

        # 1. Check explicitly active account for openrouter
        act_acct = active.get("openrouter")
        if act_acct and act_acct in accounts:
            entry = accounts[act_acct].get("openrouter")
            if isinstance(entry, dict) and entry.get("key"):
                return entry["key"]
            elif isinstance(entry, str) and entry:
                return entry

        # 2. Check active google account (often 'main')
        main_acct = active.get("google") or "main"
        if main_acct in accounts and "openrouter" in accounts[main_acct]:
            entry = accounts[main_acct]["openrouter"]
            if isinstance(entry, dict) and entry.get("key"):
                return entry["key"]
            elif isinstance(entry, str) and entry:
                return entry

        # 3. Check any account holding an openrouter key
        for acct_name, provs in accounts.items():
            if "openrouter" in provs:
                entry = provs["openrouter"]
                if isinstance(entry, dict) and entry.get("key"):
                    return entry["key"]
                elif isinstance(entry, str) and entry:
                    return entry
    except Exception:
        pass
    return None


def resolve_pi_openrouter_api_key() -> Optional[str]:
    """Reads openrouter key from ~/.pi/agent/auth.json if configured."""
    auth_file = Path.home() / ".pi" / "agent" / "auth.json"
    if not auth_file.exists():
        return None
    try:
        with open(auth_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        val = data.get("openrouter")
        if isinstance(val, str) and val:
            return val
        if isinstance(val, dict) and val.get("key"):
            return val["key"]
    except Exception:
        pass
    return None


def resolve_openrouter_api_key(explicit_key: Optional[str] = None) -> Optional[str]:
    """
    Resolves OpenRouter API key across the entire PiX OS hierarchy:
    1. Explicit function argument
    2. OPENROUTER_API_KEY environment variable
    3. pix credentials store (~/.config/pix/keys.json via active account)
    4. pi agent auth store (~/.pi/agent/auth.json)
    5. Local file fallback (~/.config/pixos/openrouter.key, ~/.config/openrouter/api_key)
    """
    if explicit_key:
        return explicit_key

    # 1. Environment
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if env_key:
        return env_key

    # 2. pix credentials store
    pix_key = resolve_pix_openrouter_api_key()
    if pix_key:
        return pix_key

    # 3. pi auth store
    pi_key = resolve_pi_openrouter_api_key()
    if pi_key:
        return pi_key

    # 4. File-based fallback
    for p in (
        os.path.expanduser("~/.config/pixos/openrouter.key"),
        os.path.expanduser("~/.config/openrouter/api_key"),
    ):
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    k = f.read().strip()
                    if k:
                        return k
            except Exception:
                pass
    return None


DEFAULT_OPENROUTER_MODEL = "qwen/qwen-2.5-coder-32b-instruct"
DEFAULT_OPENROUTER_FALLBACK_MODELS = [
    "qwen/qwen-2.5-coder-32b-instruct",
    "deepseek/deepseek-chat",
    "anthropic/claude-3.5-haiku",
    "meta-llama/llama-3.3-70b-instruct",
]

OPENROUTER_SPEND_ERROR_PHRASES = [
    "insufficient credits",
    "credits exhausted",
    "exceeded your current quota",
    "payment required",
    "out of credits",
    "account deactivated",
    "key limit exceeded",
    "usage limit",
    "spend limit exceeded",
    "credit limit exceeded",
    "key_limit",
]


def resolve_openrouter_model(explicit_model: Optional[str] = None) -> str:
    """Resolve OpenRouter model from explicit arg, env, or defaults.json."""
    if explicit_model:
        return explicit_model
    env_m = os.environ.get("OPENROUTER_MODEL")
    if env_m:
        return env_m.strip()
    data = load_defaults()
    if isinstance(data.get("openrouter"), dict) and data["openrouter"].get("model"):
        return str(data["openrouter"]["model"]).strip()
    return DEFAULT_OPENROUTER_MODEL


def is_openrouter_spend_exhausted(error_msg: str = "", status_code: Optional[int] = None) -> bool:
    """Detect if an error represents OpenRouter spend exhaustion / billing limit."""
    if status_code == 402:
        return True
    if not error_msg:
        return False
    msg_low = str(error_msg).lower()
    if "rate limit" in msg_low:
        return False
    return any(phrase in msg_low for phrase in OPENROUTER_SPEND_ERROR_PHRASES)


def _openrouter_circuit_file() -> Path:
    override = os.environ.get("PIXOS_CIRCUITS_DIR")
    if override:
        return Path(override) / "openrouter.json"
    if os.environ.get("HERMETIC_GUARD") == "1" or os.environ.get("PIXOS_TEST"):
        home = os.environ.get("HOME") or os.path.expanduser("~")
        return Path(home) / ".config" / "pixos" / "circuits" / "openrouter.json"
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime and os.path.isdir(xdg_runtime):
        return Path(xdg_runtime) / "pixos" / "openrouter_circuit.json"
    home = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
    return Path(home) / ".config" / "pixos" / "circuits" / "openrouter.json"


def get_openrouter_circuit_state() -> Dict[str, Any]:
    """Retrieve persistent circuit breaker state for OpenRouter (CLOSED, OPEN, HALF_OPEN)."""
    fpath = _openrouter_circuit_file()
    if not fpath.exists():
        return {"state": "CLOSED", "tripped": False}
    try:
        data = json.loads(fpath.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"state": "CLOSED", "tripped": False}
        tripped_at = data.get("tripped_at", 0.0)
        cooldown = data.get("cooldown_seconds", 300.0)
        now = time.time()
        elapsed = now - float(tripped_at)
        if elapsed < cooldown:
            return {
                "state": "OPEN",
                "tripped": True,
                "reason": data.get("reason", "unknown"),
                "remaining_cooldown_sec": max(0.0, round(cooldown - elapsed, 1)),
            }
        elif elapsed < cooldown + 30.0:
            return {"state": "HALF_OPEN", "tripped": True, "reason": data.get("reason", "unknown")}
        return {"state": "CLOSED", "tripped": False}
    except Exception:
        return {"state": "CLOSED", "tripped": False}


def is_openrouter_circuit_open() -> bool:
    """True when OpenRouter circuit is tripped OPEN."""
    return get_openrouter_circuit_state().get("state") == "OPEN"


def record_openrouter_circuit_trip(reason: str = "spend_exhausted", cooldown_seconds: float = 300.0) -> bool:
    """Trip the OpenRouter circuit breaker persist across processes."""
    fpath = _openrouter_circuit_file()
    try:
        fpath.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "tripped_at": time.time(),
            "cooldown_seconds": float(cooldown_seconds),
            "reason": str(reason),
        }
        fpath.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return True
    except Exception:
        return False


def record_openrouter_circuit_reset() -> bool:
    """Reset persistent OpenRouter circuit breaker."""
    fpath = _openrouter_circuit_file()
    if fpath.exists():
        try:
            fpath.unlink()
            return True
        except Exception:
            return False
    return False


def snapshot() -> Dict[str, Any]:
    """Resolved view for `pix default --json` and GTK menu consumers."""
    data = load_defaults()
    headful_sec = data.get("headful", {}) if isinstance(data.get("headful"), dict) else {}
    headless_sec = data.get("headless", {}) if isinstance(data.get("headless"), dict) else {}

    return {
        "classifier": resolve_classifier(),
        "classifier_failover": classifier_failover_active(),
        "single_turn_llm": resolve_single_turn_llm(),
        "oneshot_model": resolve_single_turn_llm(),
        "approval_mode": resolve_approval_mode(),
        "auto_enabled": is_agent_auto_enabled(),
        "headful": {
            "approval_mode": headful_sec.get("approval_mode"),
            "classifier": headful_sec.get("classifier"),
            "single_turn_llm": headful_sec.get("single_turn_llm"),
        },
        "headless": {
            "approval_mode": headless_sec.get("approval_mode"),
            "classifier": headless_sec.get("classifier"),
            "single_turn_llm": headless_sec.get("single_turn_llm"),
        },
        "harness_models": {h: get_harness_model(h) for h in KNOWN_HARNESSES},
        "harness_fallback": get_harness_fallback(),
        "openrouter_key_configured": bool(resolve_openrouter_api_key()),
        "openrouter_model": resolve_openrouter_model(),
        "openrouter_circuit": get_openrouter_circuit_state(),
        "defaults_file": str(defaults_file()),
    }


def spawn_default_hat(harness: str, path: Optional[str] = None) -> str:
    """Default hat for a harness in the trix spawn-agent modal.

    Reads SPAWN_DEFAULT_HATS="muse=coordinator agy=developer" from
    hub_config.sh (same file as AGENT_CLI). Never raises; unset or
    unreadable falls back to "developer".
    """
    want = (harness or "").strip().lower()
    candidates = [path] if path else _hub_config_candidates()
    for cand in candidates:
        try:
            if not cand or not os.path.isfile(cand):
                continue
            with open(cand, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    m = re.match(
                        r'\s*(?:export\s+)?SPAWN_DEFAULT_HATS\s*=\s*["\']([^"\']*)["\']',
                        line)
                    if not m:
                        continue
                    for pair in m.group(1).split():
                        k, _, v = pair.partition("=")
                        if k.strip().lower() == want and v.strip():
                            return v.strip()
        except OSError:
            continue
    return "developer"
