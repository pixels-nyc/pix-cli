#!/usr/bin/env python3
"""trix_auth_switch.py — In-place pix auth switch + conversation resume helpers.

Resolves a target pane/session's harness, pix provider, next auth account,
and active conversation ID, then builds the respawn-pane command so the
harness immediately resumes its conversation under the new auth without
creating a new tmux session or changing Col 2 rank / sortby / runtime.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shlex
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

HARNESS_DEFAULT_PROVIDER: Dict[str, str] = {
    "agy": "antigravity",
    "antigravity": "antigravity",
    "muse": "meta",
    "muse-code": "meta",
    "claude": "anthropic",
    "claude-code": "anthropic",
    "codex": "openai",
    "pi": "google",
    "opencode": "openrouter",
    "crush": "openrouter",
    "grok": "xai",
    "agent": "xai",
    "aider": "openrouter",
    "copilot": "gh",
}

WRITER_PROVIDERS = frozenset({
    "google", "openrouter", "antigravity", "meta",
    "gh", "git", "proton", "gcp",
})

PI_PROVIDER_PREF = (
    "google", "openrouter", "anthropic", "openai", "openai-codex",
    "xai", "deepseek", "groq", "mistral", "github-copilot",
)

KNOWN_HARNESSES = tuple(HARNESS_DEFAULT_PROVIDER.keys())


def _normalize_harness(name: str) -> str:
    h = (name or "").strip().lower()
    if "/" in h:
        h = os.path.basename(h)
    if h == "antigravity":
        return "agy"
    return h


def _match_harness_in_text(text: str) -> str:
    if not text:
        return ""
    low = text.lower()
    # Check longer names before shorter prefixes (e.g. claude-code before claude)
    for cand in sorted(KNOWN_HARNESSES, key=len, reverse=True):
        if cand == "agent":
            # Avoid matching generic word "agent" unless exact token
            tokens = [os.path.basename(t) for t in low.split()]
            if "agent" in tokens:
                return "agent"
            continue
        for tok in low.replace(":", " ").replace("/", " ").split():
            if tok == cand or tok.startswith(cand + "-"):
                return _normalize_harness(cand)
    return ""


def resolve_harness_for_target(
    target: Dict[str, Any],
    tmux_env: Optional[Dict[str, str]] = None,
    proc_cmdline: str = "",
) -> str:
    """Resolve the harness binary name (e.g. 'agy', 'claude', 'muse', 'pi')."""
    if not target:
        return ""
    rm = target.get("run_meta") or {}
    for cand in (
        rm.get("bin"),
        target.get("harness"),
        (tmux_env or {}).get("PIX_RUN_BIN"),
    ):
        if cand:
            norm = _normalize_harness(str(cand))
            if norm in HARNESS_DEFAULT_PROVIDER:
                return norm

    sock = str(target.get("socket") or "").strip().lower()
    if sock in HARNESS_DEFAULT_PROVIDER:
        return _normalize_harness(sock)

    for text in (
        str(target.get("command") or ""),
        str(target.get("display_command") or ""),
        str(target.get("pane_title") or ""),
        str(proc_cmdline or ""),
    ):
        matched = _match_harness_in_text(text)
        if matched:
            return matched

    return ""


def load_pix_store(keys_file: Optional[str] = None) -> Dict[str, Any]:
    """Load ~/.config/pix/keys.json (respecting PIX_KEYS_FILE)."""
    path = keys_file or os.environ.get("PIX_KEYS_FILE") or os.path.expanduser("~/.config/pix/keys.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"accounts": {}, "active": {}}


def resolve_provider_and_next_account(
    harness: str,
    current_account: str = "",
    explicit_provider: str = "",
    keys_file: Optional[str] = None,
) -> Tuple[str, str, Optional[str], str]:
    """Determine (provider, current_account, next_account, status_code).

    status_code is one of: 'ok', 'no_provider', 'no_accounts', 'single_account'.
    """
    h = _normalize_harness(harness)
    provider = (explicit_provider or HARNESS_DEFAULT_PROVIDER.get(h, "")).strip().lower()
    if not provider:
        return ("", current_account, None, "no_provider")

    store = load_pix_store(keys_file=keys_file)
    accounts_map = store.get("accounts") or {}
    active_map = store.get("active") or {}

    def _accts_for(prov: str) -> List[str]:
        return sorted(
            acct for acct, keys in accounts_map.items()
            if isinstance(keys, dict) and prov in keys
        )

    accts = _accts_for(provider)
    if h == "pi" and len(accts) < 2 and not explicit_provider:
        for alt in PI_PROVIDER_PREF:
            alt_accts = _accts_for(alt)
            if len(alt_accts) > len(accts):
                provider = alt
                accts = alt_accts
                if len(accts) >= 2:
                    break
    elif h == "codex" and len(accts) < 2 and not explicit_provider:
        alt_accts = _accts_for("openai-codex")
        if len(alt_accts) > len(accts):
            provider = "openai-codex"
            accts = alt_accts

    cur = current_account or str(active_map.get(provider) or "")
    if not accts:
        return (provider, cur, None, "no_accounts")
    if len(accts) == 1:
        return (provider, cur or accts[0], None, "single_account")

    if cur in accts:
        nxt = accts[(accts.index(cur) + 1) % len(accts)]
    else:
        nxt = accts[0]
    return (provider, cur, nxt, "ok")


def _load_harness_flow(harness: str):
    """Best-effort load of agent.harnesses.flows.load_flow."""
    h = _normalize_harness(harness)
    if h == "claude-code":
        h = "claude"
    elif h == "muse-code":
        h = "muse"
    src_root = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    try:
        from agent.harnesses.flows import load_flow
        return load_flow(h, {})
    except Exception:
        return None


class HarnessAuthStrategy:
    """Per-harness auth-switch, conversation discovery, and respawn strategy."""

    name: str = ""

    def __init__(self, name: str):
        self.name = name

    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        if not conv_id:
            return []
        flow = _load_harness_flow(self.name)
        if flow is not None:
            try:
                args = flow.build_resume_args(conv_id)
                if args:
                    return list(args)
            except Exception:
                pass
        return ["--conversation", conv_id]

    def build_respawn_command(
        self,
        pix_bin: str,
        next_account: str,
        provider: str,
        resume_args: List[str],
    ) -> str:
        cmd_parts: List[str] = [pix_bin, self.name, next_account, "--", "--naked"]
        cmd_parts.extend(resume_args)
        return " ".join(shlex.quote(p) for p in cmd_parts)

    def discover_from_process(
        self,
        cpid: int,
        argv: List[str],
        env: Dict[str, str],
        flow: Any,
    ) -> Optional[str]:
        if env.get("PIX_RUN_CONVERSATION"):
            return env["PIX_RUN_CONVERSATION"].strip()
        if flow is not None:
            try:
                cid = flow.extract_conversation_id(argv[1:] if len(argv) > 1 else [], env)
                if cid:
                    return cid
                cid = flow.discover_conversation_id(cpid, argv[1:] if len(argv) > 1 else [], env)
                if cid:
                    return cid
            except Exception:
                pass
        return None


class AgyAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["--conversation", conv_id] if conv_id else []

    def discover_from_process(
        self,
        cpid: int,
        argv: List[str],
        env: Dict[str, str],
        flow: Any,
    ) -> Optional[str]:
        if flow is not None:
            try:
                cid = flow.discover_conversation_id(cpid, argv[1:] if len(argv) > 1 else [], env)
                if cid:
                    return cid
            except Exception:
                pass
        if env.get("PIX_RUN_CONVERSATION"):
            return env["PIX_RUN_CONVERSATION"].strip()
        return None


class MuseAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["--conversation", conv_id] if conv_id else []


class ClaudeAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["--resume", conv_id] if conv_id else []


class CodexAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["resume", conv_id] if conv_id else []


class PiAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["--session", conv_id, "--continue"] if conv_id else []

    def build_respawn_command(
        self,
        pix_bin: str,
        next_account: str,
        provider: str,
        resume_args: List[str],
    ) -> str:
        cmd_parts: List[str] = [pix_bin, "pi", next_account]
        if provider:
            cmd_parts.extend(["-p", provider])
        cmd_parts.extend(["--", "--naked"])
        cmd_parts.extend(resume_args)
        return " ".join(shlex.quote(p) for p in cmd_parts)


class OpenCodeAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["attach", conv_id] if conv_id else []


class CrushAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["--session", conv_id] if conv_id else []


class GrokAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["--resume", conv_id] if conv_id else []


class AgentAuthStrategy(HarnessAuthStrategy):
    def build_resume_args(self, conv_id: Optional[str]) -> List[str]:
        return ["--resume", conv_id] if conv_id else []


_HARNESS_STRATEGIES: Dict[str, HarnessAuthStrategy] = {
    "agy": AgyAuthStrategy("agy"),
    "muse": MuseAuthStrategy("muse"),
    "muse-code": MuseAuthStrategy("muse-code"),
    "claude": ClaudeAuthStrategy("claude"),
    "claude-code": ClaudeAuthStrategy("claude-code"),
    "codex": CodexAuthStrategy("codex"),
    "pi": PiAuthStrategy("pi"),
    "opencode": OpenCodeAuthStrategy("opencode"),
    "crush": CrushAuthStrategy("crush"),
    "grok": GrokAuthStrategy("grok"),
    "agent": AgentAuthStrategy("agent"),
    "aider": HarnessAuthStrategy("aider"),
    "copilot": HarnessAuthStrategy("copilot"),
}


def get_harness_strategy(harness: str) -> HarnessAuthStrategy:
    """Return the dedicated auth/resume/respawn strategy for `harness`."""
    h = _normalize_harness(harness)
    return _HARNESS_STRATEGIES.get(h) or HarnessAuthStrategy(h or "agy")


def build_resume_args(harness: str, conv_id: Optional[str] = None) -> List[str]:
    """Build upstream CLI args to resume a conversation for `harness`."""
    if not conv_id:
        return []  # no verified conversation: start fresh (silent-fail), never guess
    return get_harness_strategy(harness).build_resume_args(conv_id)


def _descendant_pids(root_pid: int, max_depth: int = 3) -> List[int]:
    """Collect descendant PIDs of `root_pid` from /proc without shelling out."""
    if not root_pid or root_pid <= 0:
        return []
    out: List[int] = []
    frontier = [root_pid]
    seen = {root_pid}
    for _ in range(max_depth):
        nxt: List[int] = []
        for pid in frontier:
            task_dir = f"/proc/{pid}/task"
            try:
                tids = os.listdir(task_dir)
            except OSError:
                continue
            for tid in tids:
                cfile = f"{task_dir}/{tid}/children"
                try:
                    with open(cfile, "r", encoding="utf-8") as f:
                        for tok in f.read().split():
                            if tok.isdigit():
                                cpid = int(tok)
                                if cpid not in seen:
                                    seen.add(cpid)
                                    out.append(cpid)
                                    nxt.append(cpid)
                except OSError:
                    continue
        if not nxt:
            break
        frontier = nxt
    return out


def _read_proc_cmdline(pid: int) -> List[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
        return [p.decode("utf-8", errors="ignore") for p in raw.split(b"\0") if p]
    except OSError:
        return []


def _read_proc_environ(pid: int) -> Dict[str, str]:
    env: Dict[str, str] = {}
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            raw = f.read()
        for item in raw.split(b"\0"):
            if b"=" in item:
                k, v = item.split(b"=", 1)
                env[k.decode("utf-8", errors="ignore")] = v.decode("utf-8", errors="ignore")
    except OSError:
        pass
    return env


def resolve_agy_conversation(conv_id: Optional[str]) -> Optional[str]:
    """Back-compat wrapper; logic lives in flows/agy.py (central: agent.harnesses.conversations)."""
    flow = _load_harness_flow("agy")
    return flow.resolve_conversation_id(conv_id) if flow is not None and conv_id else None


def _central():
    src_root = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    from agent.harnesses import conversations
    return conversations


def resolve_conversation(harness: str, conv_id: Optional[str], source: str = "trix-auth-switch") -> Optional[str]:
    """Harness-agnostic lookup via the central registry; None => start fresh (miss logged)."""
    try:
        return _central().resolve(harness, conv_id, source)
    except Exception:
        return conv_id or None


def conversation_exists(harness: str, conv_id: Optional[str]) -> bool:
    """True if conv_id is resumable. Only agy is verifiable on disk; others pass."""
    if not conv_id:
        return False
    return resolve_conversation(harness, conv_id) is not None


def _collect_conversation_candidates(
    harness: str,
    target: Dict[str, Any],
    pane_pid: int = 0,
    tmux_env: Optional[Dict[str, str]] = None,
    pane_opts: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Collect candidate conversation IDs in priority order without discarding
    later fallbacks if an earlier candidate turns out to be stale/unresolvable."""
    cands: List[str] = []
    seen = set()

    def _add(val: Optional[str]) -> None:
        s = str(val or "").strip()
        if s and s not in seen:
            seen.add(s)
            cands.append(s)

    strategy = get_harness_strategy(harness)
    flow = _load_harness_flow(harness)

    # 1. Live process tree (most authoritative for running harnesses)
    if pane_pid and pane_pid > 0:
        for cpid in [pane_pid] + _descendant_pids(pane_pid, max_depth=6):
            env = _read_proc_environ(cpid)
            argv = _read_proc_cmdline(cpid)
            _add(strategy.discover_from_process(cpid, argv, env, flow))

    # 2. Tmux pane options & session environment
    _add((pane_opts or {}).get("@agy_conversation_id"))
    _add((tmux_env or {}).get("PIX_RUN_CONVERSATION"))

    # 3. Target / run_meta metadata
    rm = target.get("run_meta") or {}
    _add(rm.get("conversation"))
    _add(target.get("conversation"))
    _add(target.get("conversation_id"))
    _add((pane_opts or {}).get("@agent_id"))

    return cands


def _discover_conversation_id_raw(
    harness: str,
    target: Dict[str, Any],
    pane_pid: int = 0,
    tmux_env: Optional[Dict[str, str]] = None,
    pane_opts: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Discover the active conversation ID from metadata, tmux, or /proc."""
    cands = _collect_conversation_candidates(
        harness, target, pane_pid=pane_pid, tmux_env=tmux_env, pane_opts=pane_opts
    )
    return cands[0] if cands else None


def bind_conversation_account(harness: str, conv_id: Optional[str], account: str) -> None:
    """Persist conv_id -> account mapping if the harness flow supports it."""
    if not conv_id or not account:
        return
    flow = _load_harness_flow(harness)
    if flow is not None:
        try:
            flow.bind_conversation_account(conv_id, account)
        except Exception:
            pass


def build_pix_respawn_command(
    pix_bin: str,
    harness: str,
    next_account: str,
    provider: str,
    resume_args: List[str],
) -> str:
    """Build the shell command string for `tmux respawn-pane -k`."""
    return get_harness_strategy(harness).build_respawn_command(
        pix_bin, next_account, provider, resume_args
    )


UNKNOWN_QUOTA_SCORE = 25.0
FIVE_HOUR_WEIGHT = 0.65
WEEKLY_WEIGHT = 0.35


def _load_harness_usage_module():
    """Import cli/src/pix/harness-usage in-process (same loader as pix)."""
    mod_name = "pix_harness_usage"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    cli_src = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    scripts_dir = os.path.normpath(os.path.join(cli_src, "..", "..", "system", "configuration", "scripts"))
    if os.path.isdir(scripts_dir) and scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    hu_path = os.path.join(cli_src, "pix", "harness-usage")
    if not os.path.isfile(hu_path):
        return None
    try:
        loader = importlib.machinery.SourceFileLoader(mod_name, hu_path)
        spec = importlib.util.spec_from_loader(mod_name, loader)
        if spec is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        loader.exec_module(mod)
        return mod
    except Exception:
        sys.modules.pop(mod_name, None)
        return None


def _load_quota_cycle_module():
    """Best-effort import of quota_cycle from system/configuration/scripts."""
    if "quota_cycle" in sys.modules:
        return sys.modules["quota_cycle"]
    cli_src = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    scripts_dir = os.path.normpath(os.path.join(cli_src, "..", "..", "system", "configuration", "scripts"))
    if os.path.isdir(scripts_dir) and scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import quota_cycle
        return quota_cycle
    except Exception:
        return None


def _format_reset_seconds(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return ""
    mins = int(seconds // 60)
    if mins < 60:
        return f"{mins}m"
    hrs = mins // 60
    rem_m = mins % 60
    if hrs < 48:
        return f"{hrs}h{rem_m:02d}m" if rem_m else f"{hrs}h"
    days = hrs // 24
    rem_h = hrs % 24
    return f"{days}d{rem_h}h" if rem_h else f"{days}d"


def compute_weighted_quota(
    five_hour_avail: Optional[float],
    weekly_avail: Optional[float],
) -> Tuple[float, bool]:
    """Compute (weighted_score, is_exhausted) from 5h and weekly availability %.

    Weights 5-hour availability higher (0.65) than weekly availability (0.35)
    because the 5h window is the immediate runtime bottleneck. Exhausted
    accounts (<= 0%) always score lowest; unknown accounts score UNKNOWN_QUOTA_SCORE.
    """
    h5 = float(five_hour_avail) if five_hour_avail is not None else None
    wk = float(weekly_avail) if weekly_avail is not None else None

    if h5 is not None and wk is not None:
        if h5 <= 0.0 or wk <= 0.0:
            return (round(max(0.0, min(h5, wk)) * 0.1, 2), True)
        return (round(FIVE_HOUR_WEIGHT * h5 + WEEKLY_WEIGHT * wk, 2), False)
    if h5 is not None:
        if h5 <= 0.0:
            return (0.0, True)
        return (round(h5, 2), False)
    if wk is not None:
        if wk <= 0.0:
            return (0.0, True)
        return (round(wk * 0.8, 2), False)
    return (UNKNOWN_QUOTA_SCORE, False)


def _extract_usage_by_account(
    harness: str,
    provider: str,
    usage_cache_file: Optional[str] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Collect per-account {five_hour_avail, weekly_avail, five_hour_reset, weekly_reset}."""
    h = _normalize_harness(harness)
    now = time.time()
    out: Dict[str, Dict[str, Any]] = {}

    snap = dict(snapshot) if isinstance(snapshot, dict) else {}
    if not snap:
        cache_path = usage_cache_file or os.path.expanduser("~/.cache/harness-usage.json")
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                snap = data
        except Exception:
            pass

    if snapshot is None and not usage_cache_file:
        hu = _load_harness_usage_module()
        if hu is not None:
            try:
                if (h == "agy" or provider == "antigravity") and hasattr(hu, "agy_snapshot"):
                    live_agy = hu.agy_snapshot() or {}
                    if isinstance(live_agy, dict) and live_agy:
                        merged = dict(snap.get("agy") or {})
                        for acct, rec in live_agy.items():
                            if not isinstance(rec, dict):
                                continue
                            prev = merged.get(acct)
                            prev_ts = (prev.get("fetched_at") or "") if isinstance(prev, dict) else ""
                            live_ts = rec.get("fetched_at") or ""
                            if not isinstance(prev, dict) or not prev_ts or (live_ts and live_ts >= prev_ts):
                                merged[acct] = rec
                        snap["agy"] = merged
                elif (h in ("muse", "muse-code") or provider == "meta") and hasattr(hu, "muse_snapshot"):
                    live_muse = hu.muse_snapshot() or {}
                    if isinstance(live_muse, dict) and live_muse:
                        cur_muse = dict(snap.get("muse") or {})
                        merged_q = dict(cur_muse.get("quotas") or {})
                        for acct, q in (live_muse.get("quotas") or {}).items():
                            if not isinstance(q, dict):
                                continue
                            prev = merged_q.get(acct)
                            prev_ts = (prev.get("fetched_at") or "") if isinstance(prev, dict) else ""
                            live_ts = q.get("fetched_at") or ""
                            if not isinstance(prev, dict) or not prev_ts or (live_ts and live_ts >= prev_ts):
                                merged_q[acct] = q
                        cur_muse["quotas"] = merged_q
                        snap["muse"] = cur_muse
            except Exception:
                pass

    # 1. AGY format: snap["agy"][acct]["groups"][group] -> five_hour_remaining, weekly_remaining
    if h == "agy" or provider == "antigravity":
        agy_map = snap.get("agy") or {}
        if isinstance(agy_map, dict):
            for acct, rec in agy_map.items():
                if not isinstance(rec, dict):
                    continue
                groups = rec.get("groups") or {}
                h5_vals = []
                wk_vals = []
                h5_res = ""
                wk_res = ""
                for gdata in groups.values():
                    if not isinstance(gdata, dict):
                        continue
                    v5 = gdata.get("five_hour_remaining")
                    vw = gdata.get("weekly_remaining")
                    if v5 is not None:
                        try:
                            h5_vals.append(float(v5))
                        except (TypeError, ValueError):
                            pass
                    if vw is not None:
                        try:
                            wk_vals.append(float(vw))
                        except (TypeError, ValueError):
                            pass
                    if not h5_res and gdata.get("five_hour_refreshes_in"):
                        h5_res = str(gdata["five_hour_refreshes_in"])
                    if not wk_res and gdata.get("weekly_refreshes_in"):
                        wk_res = str(gdata["weekly_refreshes_in"])
                if h5_vals or wk_vals:
                    out[acct] = {
                        "five_hour_avail": min(h5_vals) if h5_vals else None,
                        "weekly_avail": min(wk_vals) if wk_vals else None,
                        "five_hour_reset": h5_res,
                        "weekly_reset": wk_res,
                    }

    # 2. Muse format: snap["muse"]["quotas"][acct] -> window_remaining, weekly_remaining
    if h in ("muse", "muse-code") or provider == "meta":
        muse_sec = snap.get("muse") or {}
        quotas = (muse_sec.get("quotas") or {}) if isinstance(muse_sec, dict) else {}
        if isinstance(quotas, dict):
            for acct, q in quotas.items():
                if not isinstance(q, dict):
                    continue
                v5 = q.get("window_remaining")
                if v5 is None and q.get("window_used") is not None:
                    v5 = 100.0 - float(q["window_used"])
                vw = q.get("weekly_remaining")
                if vw is None and q.get("weekly_used") is not None:
                    vw = 100.0 - float(q["weekly_used"])
                h5_res = ""
                wk_res = ""
                if q.get("window_resets_at"):
                    try:
                        h5_res = _format_reset_seconds(float(q["window_resets_at"]) - now)
                    except (TypeError, ValueError):
                        pass
                if q.get("weekly_resets_at"):
                    try:
                        wk_res = _format_reset_seconds(float(q["weekly_resets_at"]) - now)
                    except (TypeError, ValueError):
                        pass
                if v5 is not None or vw is not None:
                    out[acct] = {
                        "five_hour_avail": float(v5) if v5 is not None else None,
                        "weekly_avail": float(vw) if vw is not None else None,
                        "five_hour_reset": h5_res,
                        "weekly_reset": wk_res,
                    }

    # 3. Fallback / supplement via quota_cycle windows
    qc = _load_quota_cycle_module()
    if qc is not None and not out:
        try:
            win_map = {}
            if h == "agy" or provider == "antigravity":
                win_map = qc.agy_windows() or {}
            elif h in ("muse", "muse-code") or provider == "meta":
                win_map = qc.muse_windows(now=now) or {}
            for acct, wins in win_map.items():
                h5_vals = [float(w["remaining"]) for w in wins if w.get("scope") == "5h" and w.get("remaining") is not None]
                wk_vals = [float(w["remaining"]) for w in wins if w.get("scope") == "week" and w.get("remaining") is not None]
                h5_res = next((w.get("resets_label") or _format_reset_seconds(w.get("resets_in_s"))
                               for w in wins if w.get("scope") == "5h"), "")
                wk_res = next((w.get("resets_label") or _format_reset_seconds(w.get("resets_in_s"))
                               for w in wins if w.get("scope") == "week"), "")
                if h5_vals or wk_vals:
                    out[acct] = {
                        "five_hour_avail": min(h5_vals) if h5_vals else None,
                        "weekly_avail": min(wk_vals) if wk_vals else None,
                        "five_hour_reset": h5_res,
                        "weekly_reset": wk_res,
                    }
        except Exception:
            pass

    return out


def _lookup_usage_for_account(
    usage_by_acct: Dict[str, Dict[str, Any]],
    acct: str,
) -> Dict[str, Any]:
    """Resolve usage entry for `acct`, supporting short aliases vs full emails
    (e.g. `defnotabotnet` matching `defnotabotnet@gmail.com`)."""
    if not acct or not usage_by_acct:
        return {}
    if acct in usage_by_acct:
        return usage_by_acct[acct] or {}
    acct_low = acct.lower()
    for k, v in usage_by_acct.items():
        if k.lower() == acct_low:
            return v or {}
    acct_local = acct_low.split("@", 1)[0]
    matches = [
        v for k, v in usage_by_acct.items()
        if k.lower().split("@", 1)[0] == acct_local
    ]
    if len(matches) == 1:
        return matches[0] or {}
    return {}


def get_ranked_accounts_with_usage(
    harness: str,
    current_account: str = "",
    explicit_provider: str = "",
    keys_file: Optional[str] = None,
    usage_cache_file: Optional[str] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str, List[Dict[str, Any]], str]:
    """Return (provider, current_account, ranked_options, status_code).

    `ranked_options` is sorted descending by weighted quota availability
    (5h + weekly weighted calc), so index 0 is the most available quota.
    """
    h = _normalize_harness(harness)
    provider = (explicit_provider or HARNESS_DEFAULT_PROVIDER.get(h, "")).strip().lower()
    if not provider:
        return ("", current_account, [], "no_provider")

    store = load_pix_store(keys_file=keys_file)
    accounts_map = store.get("accounts") or {}
    active_map = store.get("active") or {}

    def _accts_for(prov: str) -> List[str]:
        return sorted(
            acct for acct, keys in accounts_map.items()
            if isinstance(keys, dict) and prov in keys
        )

    accts = _accts_for(provider)
    if h == "pi" and len(accts) < 2 and not explicit_provider:
        for alt in PI_PROVIDER_PREF:
            alt_accts = _accts_for(alt)
            if len(alt_accts) > len(accts):
                provider = alt
                accts = alt_accts
                if len(accts) >= 2:
                    break
    elif h == "codex" and len(accts) < 2 and not explicit_provider:
        alt_accts = _accts_for("openai-codex")
        if len(alt_accts) > len(accts):
            provider = "openai-codex"
            accts = alt_accts

    cur = current_account or str(active_map.get(provider) or "")
    if not accts:
        return (provider, cur, [], "no_accounts")

    usage_by_acct = _extract_usage_by_account(
        h, provider, usage_cache_file=usage_cache_file, snapshot=snapshot,
    )

    options: List[Dict[str, Any]] = []
    for acct in accts:
        u = _lookup_usage_for_account(usage_by_acct, acct)
        h5 = u.get("five_hour_avail")
        wk = u.get("weekly_avail")
        weighted, exhausted = compute_weighted_quota(h5, wk)
        options.append({
            "account": acct,
            "provider": provider,
            "is_current": acct == cur,
            "five_hour_avail": h5,
            "weekly_avail": wk,
            "weighted_score": weighted,
            "is_exhausted": exhausted,
            "has_usage": (h5 is not None or wk is not None),
            "five_hour_reset": u.get("five_hour_reset", ""),
            "weekly_reset": u.get("weekly_reset", ""),
        })

    options.sort(key=lambda o: (
        1 if o["is_exhausted"] else 0,
        -float(o["weighted_score"]),
        -(float(o["five_hour_avail"]) if o["five_hour_avail"] is not None else -1.0),
        -(float(o["weekly_avail"]) if o["weekly_avail"] is not None else -1.0),
        1 if o["is_current"] else 0,
        o["account"],
    ))

    code = "single_account" if len(options) == 1 else "ok"
    return (provider, cur, options, code)


def discover_conversation_id(
    harness: str,
    target: Dict[str, Any],
    pane_pid: int = 0,
    tmux_env: Optional[Dict[str, str]] = None,
    pane_opts: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Discover a conversation id that actually exists on disk,
    preferring the live process over possibly-stale metadata."""
    cands = _collect_conversation_candidates(
        harness, target, pane_pid=pane_pid, tmux_env=tmux_env, pane_opts=pane_opts
    )
    for cand in cands:
        resolved = resolve_conversation(harness, cand, "trix-discover")
        if resolved:
            return resolved
    if not cands:
        resolve_conversation(harness, None, "trix-discover")
    return None
