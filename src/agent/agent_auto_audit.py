#!/usr/bin/env python3
"""agent_auto_audit.py — Durable audit trail + desktop notify.

JSONL audit log next to the state file (O_APPEND-safe) plus the single
desktop-notification helper (every popup also lands an audit row).
Depends only on agent_auto_base. Re-exported through the agent_auto
facade.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

_own_dir = os.path.dirname(os.path.abspath(__file__))
if _own_dir not in sys.path:
    sys.path.append(_own_dir)  # append: never shadow the agent package
import agent_auto_base as base

AUDIT_FILE_NAME = "agent_auto_audit.jsonl"
_AUDIT_TEXT_CAP = 200

# Rotation: the audit trail grows ~200 rows/day of operator traffic, so
# cap the live file at 2MB and keep 4 rotated siblings (.1 newest).
# Rotation happens inside _audit_log (check-then-rename before append),
# O_APPEND-safe: concurrent writers either land before the rename or
# open the fresh file after it — no torn rows, no loss across rotate.
AUDIT_MAX_BYTES = 2 * 1024 * 1024
AUDIT_KEEP_ROTATED = 4


def _audit_path() -> str:
    """Audit log path, next to the active state file (tests redirect it)."""
    try:
        base_dir = os.path.dirname(os.path.abspath(base.STATE_FILE))
    except Exception:
        base_dir = ""
    if not base_dir:
        base_dir = base.PIXOS_CONFIG_DIR
    return os.path.join(base_dir, AUDIT_FILE_NAME)


def _rotated_paths(path: Optional[str] = None) -> List[str]:
    """Rotated siblings, oldest first (.4 ... .1, existing files only)."""
    live = path or _audit_path()
    return [f"{live}.{i}" for i in range(AUDIT_KEEP_ROTATED, 0, -1)
            if os.path.isfile(f"{live}.{i}")]


def _maybe_rotate_audit(path: Optional[str] = None) -> None:
    """Rotate the audit log when it exceeds the cap. Never raises.

    Shift .3→.4 … .1→.2, live→.1, dropping the oldest. Each step is an
    atomic os.replace; siblings shift first so the live rename always
    lands — a crash mid-shift loses at most one older sibling, never
    the live tail.
    """
    try:
        live = path or _audit_path()
        try:
            if os.path.getsize(live) <= AUDIT_MAX_BYTES:
                return
        except OSError:
            return
        for i in range(AUDIT_KEEP_ROTATED, 1, -1):
            src = f"{live}.{i - 1}"
            if os.path.isfile(src):
                try:
                    os.replace(src, f"{live}.{i}")
                except OSError:
                    pass
        try:
            os.replace(live, f"{live}.1")
        except OSError:
            pass
        try:
            excess = f"{live}.{AUDIT_KEEP_ROTATED + 1}"
            if os.path.isfile(excess):
                os.unlink(excess)
        except OSError:
            pass
    except Exception:
        pass


def _audit_log(event: str, data: Optional[Dict[str, Any]] = None) -> None:
    """Append one JSON audit line. Never raises; O_APPEND-safe.

    The durable record behind the desktop notifications: every cue,
    trigger, verdict, injection attempt, confirmation, toggle, and
    notification lands here so a phantom popup is always traceable
    after swaync forgets it. Human-scale volume only — routine
    per-cycle holds (cooldown, debounce) stay out.
    """
    try:
        entry: Dict[str, Any] = {"ts": int(time.time()), "event": str(event)}
        for key, val in (data or {}).items():
            if isinstance(val, str) and len(val) > _AUDIT_TEXT_CAP:
                val = val[:_AUDIT_TEXT_CAP] + "…"
            entry[str(key)] = val
        line = json.dumps(entry, default=str) + "\n"
        path = _audit_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        _maybe_rotate_audit(path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def read_audit_log(limit: int = 30, path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Last `limit` audit entries, oldest first ([] on any failure).

    Reads across rotated siblings (.4 ... .1, then live) so history
    survives rotation; callers see one continuous trail.
    """
    try:
        live = path or _audit_path()
        if path:
            files = [p for p in
                     [f"{live}.{i}" for i in range(AUDIT_KEEP_ROTATED, 0, -1)]
                     if os.path.isfile(p)] + [live]
        else:
            files = _rotated_paths() + [live]
        lines: List[str] = []
        for fp in files:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    lines.extend(f.read().splitlines())
            except Exception:
                continue
    except Exception:
        return []
    out = []
    for line in lines[-max(1, int(limit)):]:
        try:
            row = json.loads(line)
        except Exception:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


# Phantom watchdog: a `notify` row with no matching terminal row for
# the same session inside the window is a phantom completion page.
# Terminal outcomes prove the pipeline reached a send verdict;
# everything else legitimately pairs with a notification and must
# never alert (holds, skips, arms, routed/delegated legs, unreadable
# panes).
PHANTOM_TERMINAL_OUTCOMES = frozenset({
    "injected", "forced", "unconfirmed", "send_failed",
})
PHANTOM_HOLD_OUTCOMES = frozenset({
    "verdict_hold", "nudge_hold", "buffered_hold", "busy_skip",
    "starting_skip", "capture_error", "cannot_read", "armed",
    "delegated", "delegate_hold", "node_delegate_failed",
    "no_classifier", "dry_run", "inhibited", "empty_prompt",
})
PHANTOM_WINDOW_SEC = 120
PHANTOM_MAX_ALERTS_PER_RUN = 3
# Pipeline popup titles the watchdog pairs: trigger/nudge verdicts
# always notify under "Prompt Trigger". Toggle, rescue, restore, and
# directive notices carry no send verdict and never phantom.
PHANTOM_NOTIFY_TITLES = frozenset({"Prompt Trigger"})


def _notify_session(body: str) -> str:
    """Session key from a notification body ("" when none).

    Trigger/nudge bodies lead with the session (`sess: reason`,
    `Prompt injected → sess`, `sess is busy …`) so the watchdog can
    pair notify rows with terminal rows without a schema change.
    Session-less bodies (`No agent in focused window`, bare status
    lines) return "" and never phantom — there is no send verdict
    to expect behind them.
    """
    try:
        text = (body or "").strip()
        if not text:
            return ""
        arrow = text.find("→")
        if arrow != -1:
            first, _, rest = text.partition("→")
            first = first.strip().split()
            # `Prompt injected → sess` / `Prompt typed → sess …`:
            # session follows the arrow. `Cannot read sess: …`:
            # session leads after the verb — take the token after
            # `read`, not the verb itself.
            if first and first[0] == "Cannot":
                toks = rest.strip().split()
                return toks[0].rstrip("→:,") if toks else ""
            cand = rest.strip().split()
            return cand[0].strip("→:,") if cand else ""
        if text.startswith("Cannot read "):
            toks = text[len("Cannot read "):].split()
            return toks[0].rstrip("→:,") if toks else ""
        if text.startswith("@"):
            # `@bl: <report>` — node-routed legs report under the
            # `remote:host/…` session; map the badge to that scheme.
            import re as _re
            m = _re.match(r"@([A-Za-z0-9._-]+)\s*:\s*(.*)$", text)
            if m:
                host, rest = m.group(1), m.group(2).strip()
                sess = _notify_session(rest)
                if sess:
                    return f"remote:{host}/{sess}"
                return f"remote:{host}/"
            return ""
        if ":" in text and text.index(":") < 40:
            # `kitty:1: reason` / `kitty:1 is busy …` — the session
            # itself contains a colon, so take the longest
            # session-shaped run (`kitty:1`), not the first
            # segment (`kitty`).
            import re as _re
            m = _re.match(r"([A-Za-z0-9][A-Za-z0-9._:/-]{0,80})", text)
            if m:
                cand = m.group(1).rstrip("→:,")
                if ":" in cand and _re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,80}", cand):
                    return cand
            # `sess: reason` — but only when the head is one
            # session-shaped token; prose with a late colon
            # (`Auto ON — watching kitty:1 …`) carries no session.
            head = text.split(":", 1)[0].strip()
            if _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,80}", head):
                return head
            return ""
        first = text.split()[0].rstrip("→:,") if text.split() else ""
        # Bare prose (`No agent in focused window`) carries no
        # session: only session-shaped tokens qualify.
        if not first or " " in first:
            return ""
        import re as _re
        if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,80}", first):
            return ""
        if first in ("No", "Auto", "Agent"):
            return ""
        return first
    except Exception:
        return ""


def find_phantom_notifies(rows: Optional[List[Dict[str, Any]]] = None,
                          window_sec: int = PHANTOM_WINDOW_SEC,
                          limit: int = 500) -> List[Dict[str, Any]]:
    """Notify rows with no terminal/hold pairing (pure function).

    A notify is paired when a nudge/trigger row for the same session
    lands within ±window_sec with any known outcome (terminal or
    hold). Unpaired notifies are phantoms — the popup fired with no
    pipeline verdict behind it. Unknown outcomes pair conservatively
    (never phantom) so new outcomes cannot false-page. limit caps the
    scan; newest rows win.
    """
    try:
        rows = rows if rows is not None else read_audit_log(limit=limit)
        rows = [r for r in (rows or []) if isinstance(r, dict)]
        if not rows:
            return []
        window = max(1, int(window_sec))
        verdicts: List[tuple] = []
        for r in rows:
            if r.get("event") in ("nudge", "trigger") and r.get("session"):
                try:
                    verdicts.append((str(r["session"]), int(r.get("ts", 0)),
                                     str(r.get("outcome", ""))))
                except (TypeError, ValueError):
                    continue
        phantoms = []
        for r in rows:
            if r.get("event") != "notify" or not r.get("sent"):
                continue
            if str(r.get("title", "")) not in PHANTOM_NOTIFY_TITLES:
                continue
            sess = _notify_session(str(r.get("body", "") or ""))
            if not sess:
                continue
            try:
                nts = int(r.get("ts", 0))
            except (TypeError, ValueError):
                continue
            paired = any(vs == sess and abs(vts - nts) <= window
                         for vs, vts, _ in verdicts)
            if not paired:
                phantoms.append(r)
        return phantoms
    except Exception:
        return []


def _phantom_already_warned(session: str, ts: int,
                            rows: Optional[List[Dict[str, Any]]] = None
                            ) -> bool:
    """True when a phantom_warning already covers this session+ts."""
    try:
        for r in (rows if rows is not None
                  else read_audit_log(limit=500)):
            if not isinstance(r, dict):
                continue
            if r.get("event") != "phantom_warning":
                continue
            if str(r.get("session", "")) != session:
                continue
            try:
                if abs(int(r.get("notify_ts", 0)) - int(ts)) <= PHANTOM_WINDOW_SEC:
                    return True
            except (TypeError, ValueError):
                continue
        return False
    except Exception:
        return True


def run_phantom_watchdog(alert: bool = False,
                         window_sec: int = PHANTOM_WINDOW_SEC,
                         limit: int = 500) -> Dict[str, Any]:
    """Scan for phantom notifies; warn once each. Never raises.

    Each unpaired notify emits one `phantom_warning` audit row (with
    an optional desktop alert); already-warned sessions stay quiet,
    and per-run alerts cap so the watchdog cannot notify-storm.
    Returns {phantoms, warned, alerts}.
    """
    out: Dict[str, Any] = {"phantoms": 0, "warned": 0, "alerts": 0}
    try:
        rows = read_audit_log(limit=limit)
        phantoms = find_phantom_notifies(rows, window_sec=window_sec,
                                         limit=limit)
        out["phantoms"] = len(phantoms)
        for p in phantoms[:max(0, int(PHANTOM_MAX_ALERTS_PER_RUN))]:
            sess = _notify_session(str(p.get("body", "") or ""))
            ts = p.get("ts", 0)
            if _phantom_already_warned(sess, ts, rows):
                continue
            msg = (f"Phantom completion popup for {sess or 'unknown'}: "
                   f"notification with no pipeline verdict behind it")
            _audit_log("phantom_warning", {"session": sess,
                                           "notify_ts": ts,
                                           "title": p.get("title", ""),
                                           "body": p.get("body", "")})
            out["warned"] += 1
            if alert:
                if _notify_summary("Phantom Completion", msg):
                    out["alerts"] += 1
        return out
    except Exception:
        return out


def _notify_summary(title: str, body: str, session: str = "",
                    socket: str = "", target: str = "") -> bool:
    """Single desktop notification. Never raises."""
    try:
        try:
            from notify.post import post_alert
            extra: dict = {}
            if target:
                extra["target"] = target
            elif session:
                extra["session"] = session
                if socket:
                    extra["socket"] = socket
            uuid = post_alert(
                title,
                body=body,
                app="PiX OS Auto",
                urgency="NORMAL",
                tui=("pixie" if title == "Prompt Trigger" else "policy"),
                diag_cmd="agent auto status",
                tags=["agent", "auto-audit"],
                fallback_notify_send=False,
                **extra,
            )
            if uuid:
                _audit_log("notify", {"title": title, "body": body, "sent": True, "uuid": uuid})
                return True
        except Exception:
            pass
        if not shutil.which("notify-send"):
            _audit_log("notify", {"title": title, "body": body, "sent": False,
                                  "error": "notify-send missing"})
            return False
        subprocess.Popen(
            ["notify-send", "-a", "PiX OS Auto", title, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        _audit_log("notify", {"title": title, "body": body, "sent": True})
        return True
    except Exception as e:
        try:
            _audit_log("notify", {"title": title, "body": body, "sent": False,
                                  "error": f"{type(e).__name__}"})
        except Exception:
            pass
        return False
