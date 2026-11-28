"""Fast, cache-only startup /usage warning helper for PiX OS agent harnesses.

Reads local cache files only (never blocks on network calls):
  1. ~/.cache/harness-usage.json (written by `harness-usage` systemd timer)
  2. Provider-specific local caches (pixos/quota.py for agy, quota_monitor for muse)

Opt out by setting PIX_USAGE_CHECK=0.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

WARN_USED_PCT = 80.0
EXHAUSTED_USED_PCT = 95.0


def _real_home(home: Optional[str] = None) -> Path:
    if home:
        return Path(home)
    raw = os.environ.get("REAL_HOME") or os.environ.get("HOME")
    return Path(raw) if raw else Path.home()


def _format_warning(harness: str, state: str, detail: str = "") -> str:
    color = "\033[1;31m" if state == "exhausted" else "\033[1;33m"
    reset = "\033[0m"
    suffix = f" ({detail})" if detail else ""
    return f"{color}[/usage {harness}] Quota {state}{suffix}. Run `pix usage` or switch account.{reset}"


def _evaluate_entry(harness: str, entry: Any) -> Optional[str]:
    """Evaluate a single harness section from ~/.cache/harness-usage.json."""
    if not isinstance(entry, dict):
        return None

    if entry.get("exhausted") is True:
        return _format_warning(harness, "exhausted", entry.get("detail", ""))

    status = str(entry.get("status") or "").strip().lower()
    if status in ("exhausted", "quota_exhausted", "depleted"):
        return _format_warning(harness, "exhausted", entry.get("detail", ""))
    if status in ("low", "warning", "degraded"):
        return _format_warning(harness, "running low", entry.get("detail", ""))

    # Numeric percent checks (used_percent / weekly_used_percent / window_used_percent)
    for key in ("used_percent", "weekly_used_percent", "window_used_percent"):
        val = entry.get(key)
        if isinstance(val, (int, float)):
            if val >= EXHAUSTED_USED_PCT:
                return _format_warning(harness, "exhausted", f"{val:.0f}% used")
            if val >= WARN_USED_PCT:
                return _format_warning(harness, "running low", f"{val:.0f}% used")

    # Numeric headroom checks (remaining_percent / headroom / min_headroom)
    for key in ("remaining_percent", "headroom"):
        val = entry.get(key)
        if isinstance(val, (int, float)):
            if val <= (100.0 - EXHAUSTED_USED_PCT):
                return _format_warning(harness, "exhausted", f"{val:.0f}% remaining")
            if val <= (100.0 - WARN_USED_PCT):
                return _format_warning(harness, "running low", f"{val:.0f}% remaining")

    return None


def _check_provider_cache(harness: str, account: Optional[str] = None) -> Optional[str]:
    """Optional fast local-only fallback to provider-specific quota caches."""
    if harness == "muse":
        try:
            from agent.proxy import quota_monitor as muse_quota
            prof = account or muse_quota.get_active_profile() if hasattr(muse_quota, "get_active_profile") else account
            if not prof:
                active_file = _real_home() / ".config" / "muse" / "active_profile"
                if active_file.is_file():
                    prof = active_file.read_text(encoding="utf-8").strip() or None
            if prof:
                is_exh, wk_pct, win_pct = muse_quota.check_quota_exhausted(prof, refresh=False)
                if is_exh:
                    return _format_warning("muse", "exhausted", f"profile={prof}, {wk_pct}% wk / {win_pct}% win")
                max_pct = max(
                    float(wk_pct) if isinstance(wk_pct, (int, float)) else 0.0,
                    float(win_pct) if isinstance(win_pct, (int, float)) else 0.0,
                )
                if max_pct >= WARN_USED_PCT:
                    return _format_warning("muse", "running low", f"profile={prof}, {wk_pct}% wk / {win_pct}% win")
        except Exception:
            pass
    elif harness == "agy":
        try:
            from pixos import quota as agy_quota
            if hasattr(agy_quota, "read_all_agy_quotas"):
                quotas = agy_quota.read_all_agy_quotas()
                if quotas and account and account in quotas:
                    rem = quotas[account].get("min_remaining")
                    if isinstance(rem, (int, float)):
                        if rem <= (100.0 - EXHAUSTED_USED_PCT):
                            return _format_warning("agy", "exhausted", f"{account}: {rem:.0f}% left")
                        if rem <= (100.0 - WARN_USED_PCT):
                            return _format_warning("agy", "running low", f"{account}: {rem:.0f}% left")
        except Exception:
            pass
    return None


def get_startup_usage_warning(
    harness: str,
    *,
    account: Optional[str] = None,
    home: Optional[str] = None,
) -> Optional[str]:
    """Return a concise ANSI warning string if cached quota is low/exhausted, else None."""
    if os.environ.get("PIX_USAGE_CHECK") == "0":
        return None

    cache_path = _real_home(home) / ".cache" / "harness-usage.json"
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                entry = data.get(harness)
                if entry is None and isinstance(data.get("harnesses"), dict):
                    entry = data["harnesses"].get(harness)
                warn = _evaluate_entry(harness, entry)
                if warn:
                    return warn
        except Exception:
            pass

    return _check_provider_cache(harness, account=account)
