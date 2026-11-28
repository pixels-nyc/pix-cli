"""Token/cost telemetry, context-window share, and reply notifications.

Fragment of magic.system_one: loaded into the system_one
namespace by the system_one.py loader. Do not import directly.
"""
from __future__ import annotations
import concurrent.futures
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional, Tuple, Union



def estimate_tokens_from_messages(messages: Any) -> int:
    """Heuristic input-token estimate (~4 chars/token) when usage is absent."""
    try:
        total = 0
        items = messages if isinstance(messages, list) else []
        for m in items:
            if isinstance(m, dict):
                content = m.get("content", "")
            else:
                content = m
            if isinstance(content, list):
                content = " ".join(
                    str(p.get("text", "")) if isinstance(p, dict) else str(p)
                    for p in content
                )
            total += len(str(content or ""))
        return max(1, total // 4) if total else 0
    except Exception:
        return 0


_TELEMETRY_DB: Any = None
_PRICING_MGR: Any = None


def _telemetry_hermetic() -> bool:
    """True when running under tests — never touch the live DB or bus."""
    return bool(os.environ.get("HERMETIC_GUARD") or os.environ.get("PIXOS_TEST"))


def _get_telemetry_db() -> Any:
    """Lazy ShieldTelemetryDB singleton (None when unavailable).

    Returns None under HERMETIC_GUARD / PIXOS_TEST so unit probes
    never write live turn rows (the stray model='m' 10/5 spend rows).
    """
    if _telemetry_hermetic():
        return None
    global _TELEMETRY_DB
    if _TELEMETRY_DB is None:
        try:
            from pixos.shield_telemetry import ShieldTelemetryDB
            _TELEMETRY_DB = ShieldTelemetryDB()
        except ImportError:
            try:
                from shield_telemetry import ShieldTelemetryDB
                _TELEMETRY_DB = ShieldTelemetryDB()
            except ImportError:
                return None
    return _TELEMETRY_DB


def _get_pricing_mgr() -> Any:
    """Lazy PricingManager singleton (None when unavailable)."""
    global _PRICING_MGR
    if _PRICING_MGR is None:
        try:
            from pixos.pricing_tables import PricingManager
            _PRICING_MGR = PricingManager()
        except ImportError:
            try:
                from pricing_tables import PricingManager
                _PRICING_MGR = PricingManager()
            except ImportError:
                return None
    return _PRICING_MGR


def _context_pct(model: Optional[str], input_tokens: int) -> Optional[float]:
    """Share of the model context window consumed by the prompt (None unknown)."""
    try:
        try:
            from pixos.pricing_tables import get_context_window
        except ImportError:
            from pricing_tables import get_context_window
        window = get_context_window(model, _get_pricing_mgr())
        if window:
            return round(100.0 * input_tokens / window, 2)
    except Exception:
        pass
    return None


def _system_one_spend_today(db: Any) -> Optional[float]:
    """Today's UTC System One spend from shield.db (None when unknown).

    Sums this UTC day's system-one turn costs (telemetry timestamps are
    UTC ISO). Never raises; fakes and dead handles yield None.
    """
    if db is None:
        return None
    try:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        with db._get_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost), 0) FROM turn_records "
                "WHERE conversation_id = 'system-one' "
                "AND substr(timestamp, 1, 10) = ?",
                (day,),
            ).fetchone()
        return float(row[0]) if row else 0.0
    except Exception:
        return None


def _notify_llm_reply(title: str, body: str) -> bool:
    """Single desktop notification. Never raises.

    Suppressed under HERMETIC_GUARD / PIXOS_TEST so unit probes
    never pop live desktop popups.
    """
    try:
        if _telemetry_hermetic():
            return False
        if os.environ.get("PIXOS_STEERING_QUIET") == "1" or os.environ.get("PIXOS_SYSTEM_ONE_QUIET") == "1":
            return False
        if not shutil.which("notify-send"):
            return False
        subprocess.Popen(
            ["notify-send", "-a", "PiX OS Magic", title, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


_GENERATIVE_CALL_LOG = "generations.jsonl"


def _log_generative_call(record: Dict[str, Any]) -> None:
    """Append one generative-call row to generations.jsonl. Never raises.

    Metadata only (timestamps, caller tag, surface target, model, token
    counts, cost, notification state) — prompt and reply text never land
    here. Skipped under HERMETIC_GUARD / PIXOS_TEST so unit probes
    never pollute the live spend log.
    """
    try:
        if _telemetry_hermetic():
            return
        logdir = resolve_steering_log_dir()
        os.makedirs(logdir, exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        entry.update(record)
        with open(os.path.join(logdir, _GENERATIVE_CALL_LOG),
                  "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


#: Token floor for reply popups: sub-scale pings (health checks,
#: tiny classifier probes like the 10 in / 5 out rows) never deserve
#: a notification — they read as spend spam. Real drafts clear this
#: by an order of magnitude. The rows still log; only the popup is cut.
NOTIFY_TOKEN_FLOOR = 50


def _caller_label(caller: str) -> str:
    """Short human label for a caller origin tag (notification title)."""
    tag = (caller or "").strip() or "untagged"
    parts = tag.split(":")
    if parts[0] == "pixie" and len(parts) >= 3:
        return f"pixie {parts[1]} · {parts[2]}"
    if parts[0] == "steer" and len(parts) >= 2:
        return f"steer {parts[1]}"
    if parts[0] == "gate" and len(parts) >= 2:
        return f"gate {parts[1]}"
    if parts[0] == "thinking" and len(parts) >= 2:
        return f"thinking {parts[1]}"
    if parts[0] in ("commit", "tree", "acceptance") and len(parts) >= 2:
        return f"{parts[0]} {parts[1]}"
    return tag[:48]


def _record_llm_call_telemetry(
    response: Optional[Dict[str, Any]],
    messages: List[Dict[str, str]],
    model: str,
    telemetry_kind: Optional[str] = None,
    notify: bool = True,
    caller: str = "",
    target: str = "",
) -> None:
    """Record one System One outbound call to shield.db. Never raises.

    Only completed HTTP replies count as spend. A failed call (None
    response: timeout, URLError, lost connection) keeps a zero-cost
    diagnostic row — no reply arrived, so no provider usage exists to
    price and no reply notice may fire.

    notify=False silences the generative reply popup while the
    shield.db row and generations.jsonl log row are still written.
    caller is a free-form origin tag (e.g. "pixie:review-prompt",
    "steer:idle-verdict") shown in the popup title and log row;
    target names the acted-on surface (e.g. "tmux:agy/main") and is
    shown in the popup body and log row when present.
    """
    try:
        failed = response is None
        usage = (response or {}).get("usage", {}) or {}
        in_tokens = usage.get("prompt_tokens")
        out_tokens = usage.get("completion_tokens")
        if not isinstance(in_tokens, int):
            in_tokens = estimate_tokens_from_messages(messages)
        if not isinstance(out_tokens, int):
            out_tokens = 0
        cost: Any = 0.0
        if not failed:
            cost = usage.get("cost")
            if not isinstance(cost, (int, float)):
                pricing = _get_pricing_mgr()
                cost = pricing.calculate_cost(
                    in_tokens, out_tokens, model=(response or {}).get("model", model),
                    provider="openrouter",
                ) if pricing is not None else 0.0
        db = _get_telemetry_db()
        if db is not None:
            db.record_turn_event(
                conversation_id="system-one",
                step_index=0,
                input_tokens=int(in_tokens),
                output_tokens=int(out_tokens),
                cost=float(cost),
                provider="openrouter",
                model=(response or {}).get("model", model),
            )
        if telemetry_kind == "generative" and not failed:
            sub_floor = (int(in_tokens) + int(out_tokens)) < NOTIFY_TOKEN_FLOOR
            _log_generative_call({
                "caller": caller or "untagged",
                "target": (target or "").strip(),
                "model": (response or {}).get("model", model),
                "in_tokens": int(in_tokens),
                "out_tokens": int(out_tokens),
                "cost": round(float(cost), 6),
                "notified": bool(notify and not sub_floor),
            })
            if not notify or sub_floor:
                return
            pct = _context_pct(model, int(in_tokens))
            ctx = f"ctx {pct}%" if pct is not None else "ctx ?"
            body = (f"{model}: {in_tokens:,} in / {out_tokens:,} out · "
                    f"{ctx} · ${float(cost):.5f}")
            if (target or "").strip():
                body += f" · {(target or '').strip()}"
            today = _system_one_spend_today(db)
            if today is not None:
                body += f" · today ${today:.4f}"
            _notify_llm_reply(
                f"System One · {_caller_label(caller)}", body)
    except Exception:
        pass
