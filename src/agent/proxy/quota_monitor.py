#!/usr/bin/env python3
"""muse_quota.py - server-side Muse subscription quota probe.

The Muse TUI's /usage screen shows plan quota (weekly % used,
current-window % used, reset times) that never lands in local
session logs: it arrives as a `response.subscription_usage` SSE
event on every Responses API stream. This module fetches that
same event with a minimal truncated probe (~24 tokens, stored
nowhere server-side) and caches one snapshot per profile,
mirroring the agy poll-then-cache architecture:

- panels and waybar read the cache only (never block on the
  network): read_cache() / short_summary()
- refresh paths (systemd timer, quick-agents background
  refresh, `muse-quota --refresh`) probe accounts whose cache
  is missing or older than COOLDOWN_SECONDS.

Credentials come from ~/.config/muse/accounts/<profile>/
auth.json (OAuth access_token preferred, api_key fallback) and
are never printed or logged.
"""
import json
import os
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

def _resolve_home():
    # Explicit REAL_HOME always wins. Under the hermetic guard HOME is a
    if os.environ.get("REAL_HOME"):
        return os.environ["REAL_HOME"]
    if os.environ.get("HERMETIC_GUARD") == "1":
        return os.environ.get("HOME") or os.path.expanduser("~")
    return os.environ.get("HOME") or os.path.expanduser("~")


REAL_HOME = _resolve_home()
CONFIG_DIR = os.path.join(REAL_HOME, ".config", "muse")
ACCOUNTS_DIR = os.path.join(CONFIG_DIR, "accounts")
ACTIVE_PROFILE_FILE = os.path.join(CONFIG_DIR, "active_profile")
CACHE_PATTERN = "/tmp/muse-quota-cache-%s.json"
HISTORY_PATTERN = os.path.join(
    REAL_HOME, ".config", "pix",
    "muse-quota-history-%s.json")
HISTORY_KEEP = 1000

# Minimum seconds between server probes per profile. Quota
# moves slowly; the panel repaints from cache in between.
COOLDOWN_SECONDS = 600
# Truncated probe: 'hi' in, 16 tokens max out.
PROBE_MODEL = "muse-spark-1.3"
PROBE_INPUT = "hi"
PROBE_MAX_TOKENS = 16
PROBE_TIMEOUT = 60


def active_profile():
    try:
        with open(ACTIVE_PROFILE_FILE) as f:
            name = f.read().strip()
        return name or None
    except OSError:
        return None


def list_profiles():
    """Named profiles with an auth.json credential file."""
    try:
        names = sorted(os.listdir(ACCOUNTS_DIR))
    except OSError:
        return []
    out = []
    for name in names:
        if os.path.isfile(os.path.join(
                ACCOUNTS_DIR, name, "auth.json")):
            out.append(name)
    return out


def load_profile_auth(profile):
    """(token, base_url) for one profile, or (None, None).

    Prefers the OAuth access_token; falls back to api_key only
    when no OAuth token exists. The api_key embedded in OAuth
    auth.json blobs is a stale flow artifact, not a provisioned
    key (no account holds one via `pix`), so it must never win.
    """
    try:
        with open(os.path.join(ACCOUNTS_DIR, profile,
                               "auth.json")) as f:
            data = json.load(f)
        meta = data.get("providers", {}).get("meta", {})
    except (OSError, ValueError, AttributeError):
        return None, None
    if not isinstance(meta, dict):
        return None, None
    token = meta.get("access_token") or meta.get("api_key")
    base = (meta.get("api_base_url")
            or "https://api.meta.ai/v1").rstrip("/")
    if not token:
        return None, None
    return token, base


def parse_subscription_event(payload):
    """Snapshot dict from one SSE data payload, or None.

    Accepts the decoded `response.subscription_usage` event
    object (or its JSON text); returns {tier, weekly, window}
    with numeric fields coerced, or None when the payload is
    anything else."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, dict):
        return None
    if payload.get("type") != "response.subscription_usage":
        return None
    sub = payload.get("subscription")
    if not isinstance(sub, dict):
        return None

    def num(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    weekly = sub.get("weekly", {}) \
        if isinstance(sub.get("weekly"), dict) else {}
    window = sub.get("window", {}) \
        if isinstance(sub.get("window"), dict) else {}
    return {
        "tier": sub.get("tier"),
        "weekly": {"used_percent": num(
            weekly.get("used_percent")),
            "resets_at": num(weekly.get("resets_at"))},
        "window": {"used_percent": num(
            window.get("used_percent")),
            "resets_at": num(window.get("resets_at")),
            "window_duration_mins": num(
                window.get("window_duration_mins"))},
    }


def profile_tokens(profile):
    """(access_token_or_None, api_key_or_None, base_url) for one profile.

    Both credentials, separately: callers that can retry (probes)
    fail over from OAuth to the provisioned key on 401 instead of
    reporting a live account as dead.
    """
    try:
        with open(os.path.join(ACCOUNTS_DIR, profile,
                               "auth.json")) as f:
            data = json.load(f)
        meta = data.get("providers", {}).get("meta", {})
    except (OSError, ValueError, AttributeError):
        return None, None, None
    if not isinstance(meta, dict):
        return None, None, None
    base = (meta.get("api_base_url")
            or "https://api.meta.ai/v1").rstrip("/")
    return (meta.get("access_token") or None,
            meta.get("api_key") or None, base)


def probe_subscription(profile, timeout=PROBE_TIMEOUT):
    """Fetch a live snapshot for one profile.

    Returns (snapshot, error, tokens_burned). The probe is one
    truncated Responses call (input 'hi', 16 output tokens,
    stream, store=false): ~24 tokens, invisible server-side.
    OAuth access_token first; on HTTP 401 retries once with the
    embedded api_key before reporting failure.
    Never raises; failures return (None, reason, 0)."""
    access_token, api_key, base = profile_tokens(profile)
    token = access_token or api_key
    if not token:
        return None, "no credentials for '%s'" % profile, 0
    body = json.dumps(
        {"model": PROBE_MODEL, "input": PROBE_INPUT,
         "max_output_tokens": PROBE_MAX_TOKENS,
         "stream": True, "store": False}).encode("utf-8")

    def _attempt(bearer):
        req = urllib.request.Request(
            base + "/responses", data=body,
            headers={"Authorization": "Bearer " + bearer,
                     "Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout)

    burned = 0
    try:
        resp = _attempt(token)
    except urllib.error.HTTPError as err:
        if err.code == 401 and access_token and api_key \
                and token == access_token:
            # OAuth token rejected but a provisioned key exists:
            # fail over once rather than crying dead.
            try:
                resp = _attempt(api_key)
            except urllib.error.HTTPError as err2:
                err = err2
            except Exception as err2:
                return None, "%s: %s" % (
                    type(err2).__name__, str(err2)[:160]), 0
            else:
                err = None
        if err is not None:
            detail = ""
            raw = ""
            try:
                raw = err.read().decode("utf-8", "replace")
                detail = ": " + raw[:200]
            except Exception:
                pass
            if err.code == 429 or "rate_limit_exceeded" in raw:
                resets_at = None
                try:
                    err_json = json.loads(raw)
                    resets_at = err_json.get("error", {}).get("resets_at") or err_json.get("resets_at")
                except Exception:
                    pass
                snapshot = {
                    "tier": "exhausted",
                    "weekly": {"used_percent": 100, "resets_at": resets_at},
                    "window": {"used_percent": 100, "resets_at": resets_at, "window_duration_mins": 300},
                }
                return snapshot, "HTTP %s%s" % (err.code, detail), 0
            return None, "HTTP %s%s" % (err.code, detail), 0
    except Exception as err:
        return None, "%s: %s" % (
            type(err).__name__, str(err)[:160]), 0
    found = None
    try:
        for raw in resp:
            try:
                line = raw.decode("utf-8", "replace").strip()
            except (ValueError, AttributeError):
                continue
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            if found is None:
                found = parse_subscription_event(payload)
            if '"response.completed"' in payload or \
                    '"response.incomplete"' in payload:
                try:
                    usage = json.loads(payload).get(
                        "response", {}).get("usage", {})
                    burned = int(usage.get("total_tokens", 0)
                                 or 0)
                except (ValueError, TypeError, AttributeError):
                    pass
            if found is not None and burned:
                break
    except Exception as err:
        return None, "%s: %s" % (
            type(err).__name__, str(err)[:160]), burned
    finally:
        try:
            resp.close()
        except Exception:
            pass
    if found is None:
        return None, "no subscription event in stream", burned
    return found, None, burned


def cache_path(profile):
    return CACHE_PATTERN % profile


def read_cache(profile):
    """Cached snapshot record, or None when missing/broken."""
    try:
        with open(cache_path(profile)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    sub = data.get("subscription") or {}
    w_res = (sub.get("weekly") or {}).get("resets_at")
    win_res = (sub.get("window") or {}).get("resets_at")
    now = time.time()
    if (sub.get("tier") == "exhausted" or data.get("error")) and ((w_res and now >= w_res) or (win_res and now >= win_res)):
        return None
    return data


def history_path(profile):
    return HISTORY_PATTERN % profile


def read_history(profile, limit=None):
    """Probe history points (oldest first), [] when none."""
    try:
        with open(history_path(profile)) as f:
            data = json.load(f)
        points = data.get("history", [])
        if not isinstance(points, list):
            return []
        if limit is not None:
            points = points[-limit:]
        return [p for p in points if isinstance(p, dict)]
    except (OSError, ValueError):
        return []


def append_history(profile, record):
    """Append one probe record to the durable history (best
    effort; never raises; keeps the newest HISTORY_KEEP)."""
    try:
        sub = (record.get("subscription") or {}) \
            if isinstance(record, dict) else {}
        weekly = sub.get("weekly", {}) or {}
        window = sub.get("window", {}) or {}
        point = {
            "fetched_at": record.get("fetched_at"),
            "weekly_used": weekly.get("used_percent"),
            "window_used": window.get("used_percent"),
            "weekly_resets_at": weekly.get("resets_at"),
            "window_resets_at": window.get("resets_at"),
            "tokens_burned": record.get("tokens_burned", 0),
        }
        try:
            with open(history_path(profile)) as f:
                data = json.load(f)
            history = data.get("history", [])
            if not isinstance(history, list):
                history = []
        except (OSError, ValueError):
            history = []
        history.append(point)
        history = history[-HISTORY_KEEP:]
        parent = os.path.dirname(history_path(profile))
        os.makedirs(parent, exist_ok=True)
        tmp = history_path(profile) + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"history": history}, f)
        os.replace(tmp, history_path(profile))
    except Exception:
        pass


def write_cache(profile, snapshot, tokens_burned=0, error=None):
    """Atomically store a probe result. Returns the record."""
    record = {
        "fetched_at": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "profile": profile,
        "tokens_burned": tokens_burned,
        "subscription": snapshot,
        "error": error,
    }
    try:
        tmp = cache_path(profile) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(record, f, indent=2)
        os.replace(tmp, cache_path(profile))
    except OSError:
        pass
    append_history(profile, record)
    return record


def cache_age_seconds(record):
    """Seconds since a cache record's fetched_at, or None."""
    if not isinstance(record, dict):
        return None
    stamp = record.get("fetched_at")
    if not stamp or not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(
            stamp.strip().replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc)
                         - moment).total_seconds())
    except (ValueError, TypeError):
        return None


def age_label(record):
    """Short cache-age label ('3m ago', '2h ago')."""
    age = cache_age_seconds(record)
    if age is None:
        return "age unknown"
    if age < 90:
        return "just now"
    if age < 3600:
        return "%dm ago" % int(age // 60)
    if age < 86400:
        return "%dh ago" % int(age // 3600)
    return "%dd ago" % int(age // 86400)


def refresh_profile(profile, max_age=COOLDOWN_SECONDS,
                    timeout=PROBE_TIMEOUT):
    """Fresh-enough snapshot record for one profile.

    Returns the cache as-is when younger than max_age (no
    network); otherwise probes once and rewrites the cache.
    On probe failure keeps serving the stale cache (flagged
    via "error") rather than blanking the panel."""
    cached = read_cache(profile)
    age = cache_age_seconds(cached)
    if cached is not None and age is not None \
            and age < max_age:
        # If cached record is marked exhausted, verify its reset epoch hasn't elapsed
        sub = cached.get("subscription") or {}
        w_res = (sub.get("weekly") or {}).get("resets_at")
        win_res = (sub.get("window") or {}).get("resets_at")
        now = time.time()
        if not ((w_res and now >= w_res) or (win_res and now >= win_res)):
            return cached
    snapshot, error, burned = probe_subscription(
        profile, timeout=timeout)
    if snapshot is None:
        if cached is not None:
            cached = dict(cached)
            cached["error"] = error
            return cached
        return write_cache(profile, None,
                           tokens_burned=0, error=error)
    return write_cache(profile, snapshot,
                       tokens_burned=burned, error=error)


def refresh_all(profiles=None, max_age=COOLDOWN_SECONDS,
                timeout=PROBE_TIMEOUT):
    """{profile: record} for every profile (or the given ones)."""
    if profiles is None:
        profiles = list_profiles()
    return {name: refresh_profile(
        name, max_age=max_age, timeout=timeout)
        for name in profiles}


def format_reset(resets_at):
    """'Oct 18, 8:00 PM' in local time, or '?' when unknown."""
    if not resets_at:
        return "?"
    try:
        moment = datetime.fromtimestamp(int(resets_at))
    except (TypeError, ValueError, OSError,
            OverflowError):
        return "?"
    return moment.strftime("%b %-d, %-I:%M %p")


def format_reset_in(resets_at, now=None):
    """'in 3d 4h' / 'in 22m' until a reset epoch, or '?'."""
    if not resets_at:
        return "?"
    try:
        delta = int(resets_at) - int(now if now is not None
                                     else time.time())
    except (TypeError, ValueError):
        return "?"
    if delta <= 0:
        return "now"
    if delta < 3600:
        return "in %dm" % max(1, delta // 60)
    if delta < 86400:
        return "in %dh %dm" % (delta // 3600,
                               (delta % 3600) // 60)
    return "in %dd %dh" % (delta // 86400,
                           (delta % 86400) // 3600)


def short_summary(record):
    """'16% wk · 3% now' for pills and card badges, or None."""
    sub = (record.get("subscription") or {}) \
        if isinstance(record, dict) else {}
    weekly = sub.get("weekly", {}) or {}
    window = sub.get("window", {}) or {}
    wk = weekly.get("used_percent")
    now = window.get("used_percent")
    if wk is None and now is None:
        return None
    parts = []
    if wk is not None:
        parts.append("%s%% wk" % wk)
    if now is not None:
        parts.append("%s%% now" % now)
    return " · ".join(parts)


def detail_lines(record):
    """Human detail lines for cards/tooltips (plain text)."""
    sub = (record.get("subscription") or {}) \
        if isinstance(record, dict) else {}
    if not sub:
        return []
    weekly = sub.get("weekly", {}) or {}
    window = sub.get("window", {}) or {}
    lines = []
    if weekly.get("used_percent") is not None:
        lines.append("Weekly: %s%% used (resets %s)" % (
            weekly["used_percent"],
            format_reset(weekly.get("resets_at"))))
    if window.get("used_percent") is not None:
        lines.append("Current: %s%% used (resets %s)" % (
            window["used_percent"],
            format_reset(window.get("resets_at"))))
    return lines


def check_quota_exhausted(profile, refresh=False):
    """Check if profile is exhausted (weekly >= 99% or window >= 100%).
    Returns (is_exhausted, weekly_pct, window_pct).
    """
    rec = refresh_profile(profile) if refresh else (read_cache(profile) or refresh_profile(profile))
    sub = (rec.get("subscription") or {}) if isinstance(rec, dict) else {}
    error = rec.get("error") if isinstance(rec, dict) else None
    if error and ("429" in error or "rate_limit_exceeded" in error or "quota" in error.lower()):
        return True, 100, 100
    if not sub and error:
        return True, 100, 100
    weekly = (sub.get("weekly") or {}).get("used_percent")
    window = (sub.get("window") or {}).get("used_percent")
    w_pct = weekly if weekly is not None else 0
    win_pct = window if window is not None else 0
    is_exhausted = (w_pct >= 99 or win_pct >= 100 or sub.get("tier") == "exhausted")
    return is_exhausted, w_pct, win_pct


def profile_credentials(profile):
    """Alias for load_profile_auth (token, base_url); kept for the
    proxy failover path that resolves one profile's bearer token."""
    return load_profile_auth(profile)


def get_candidate_profile(current_profile=None, exclude=None):
    """Find the best profile with available quota (lowest max used percentage)."""
    excl = set(exclude or [])
    if current_profile:
        excl.add(current_profile)
    profiles = list_profiles()
    candidates = []
    now = time.time()
    for p in profiles:
        if p in excl:
            continue
        auth_file = os.path.join(ACCOUNTS_DIR, p, "auth.json")
        if not os.path.isfile(auth_file):
            continue
        # A candidate must hold a usable token; an auth.json
        # shell with no credentials can never take a failover.
        token, _ = load_profile_auth(p)
        if not token:
            continue
        rec = read_cache(p)
        if not rec or not rec.get("subscription"):
            rec = refresh_profile(p)
        sub = (rec.get("subscription") or {}) if isinstance(rec, dict) else {}
        error = rec.get("error") if isinstance(rec, dict) else None
        if error and ("429" in error or "rate_limit_exceeded" in error):
            w_res = (sub.get("weekly") or {}).get("resets_at")
            win_res = (sub.get("window") or {}).get("resets_at")
            if (w_res and now < w_res) or (win_res and now < win_res):
                continue
            rec = refresh_profile(p, max_age=0)
            sub = (rec.get("subscription") or {}) if isinstance(rec, dict) else {}
            error = rec.get("error") if isinstance(rec, dict) else None
        if not sub and error:
            continue
        weekly = (sub.get("weekly") or {}).get("used_percent")
        window = (sub.get("window") or {}).get("used_percent")
        w_pct = weekly if weekly is not None else (100 if error else 0)
        win_pct = window if window is not None else (100 if error else 0)
        max_used = max(w_pct, win_pct)
        if max_used < 99 and not (error and "429" in error):
            candidates.append((max_used, w_pct, win_pct, p))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    return candidates[0][3]


def set_active_profile(profile):
    """Manual account swap: (ok, message).

    Refuses unknown profiles and credential-less auth shells.
    Allows exhausted accounts with a warning (user override).
    Writes active_profile atomically; never raises.
    """
    if profile not in list_profiles():
        return False, "unknown account '%s'" % profile
    token, _ = load_profile_auth(profile)
    if not token:
        return False, "account '%s' has no credentials" % profile
    exhausted, w_pct, win_pct = check_quota_exhausted(profile)
    try:
        tmp = ACTIVE_PROFILE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(profile + "\n")
        os.replace(tmp, ACTIVE_PROFILE_FILE)
    except OSError as e:
        return False, "write failed: %s" % e
    if exhausted:
        return True, ("swapped to '%s' (WARNING: quota exhausted "
                      "weekly=%s%% window=%s%%)") % (
                          profile, w_pct, win_pct)
    return True, "swapped to '%s'" % profile


def get_quota_overview(refresh=False):
    """Structured list of all profiles with quota metrics."""
    overview = []
    now = time.time()
    for p in list_profiles():
        rec = refresh_profile(p) if refresh else (read_cache(p) or refresh_profile(p))
        sub = (rec.get("subscription") or {}) if isinstance(rec, dict) else {}
        error = rec.get("error") if isinstance(rec, dict) else None
        weekly = (sub.get("weekly") or {}).get("used_percent")
        window = (sub.get("window") or {}).get("used_percent")
        w_reset = (sub.get("weekly") or {}).get("resets_at")
        win_reset = (sub.get("window") or {}).get("resets_at")
        w_pct = weekly if weekly is not None else (100 if (error and "429" in error) else 0)
        win_pct = window if window is not None else (100 if (error and "429" in error) else 0)
        is_exhausted = (w_pct >= 99 or win_pct >= 100 or sub.get("tier") == "exhausted" or bool(error and "429" in error))
        overview.append({
            "profile": p,
            "weekly_used": w_pct,
            "window_used": win_pct,
            "weekly_resets_at": w_reset,
            "window_resets_at": win_reset,
            "weekly_resets_in": format_reset_in(w_reset, now),
            "window_resets_in": format_reset_in(win_reset, now),
            "is_exhausted": is_exhausted,
            "error": error,
        })
    return overview


def gateway_status():
    """Compact gateway view for /health: active profile, per-account
    quota, blacklist, failover candidate. Cache-only, never probes."""
    try:
        with open(ACTIVE_PROFILE_FILE) as f:
            active = f.read().strip()
    except (OSError, ValueError):
        active = ""
    accounts = []
    for p in list_profiles():
        rec = read_cache(p) or {}
        sub = rec.get("subscription") or {}
        weekly = (sub.get("weekly") or {}).get("used_percent")
        window = (sub.get("window") or {}).get("used_percent")
        token, _ = load_profile_auth(p)
        accounts.append({
            "profile": p,
            "active": p == active,
            "has_credentials": bool(token),
            "weekly_used": weekly if weekly is not None else 0,
            "window_used": window if window is not None else 0,
            "weekly_resets_in": format_reset_in(
                (sub.get("weekly") or {}).get("resets_at")),
            "is_exhausted": (weekly or 0) >= 99 or (window or 0) >= 100 or bool(rec.get("error") and "429" in str(rec.get("error"))),
            "error": rec.get("error"),
        })
    candidate = get_candidate_profile(current_profile=active or None)
    return {"active_profile": active,
            "accounts": accounts,
            "failover_candidate": candidate}


def format_quota_table(overview=None):
    """Return formatted ANSI string representing quota status across profiles."""
    if overview is None:
        overview = get_quota_overview()
    lines = [
        "\033[1mMuse Multi-Account Quota Overview:\033[0m",
        f"{'Profile':<28} | {'Weekly':<8} | {'Window':<8} | {'Status':<11} | {'Window Reset':<14}",
        "-" * 78
    ]
    for row in overview:
        p = row["profile"]
        err = row.get("error")
        has_quota = not (err and row.get("weekly_resets_at") is None and row.get("window_resets_at") is None and row["weekly_used"] == 0 and row["window_used"] == 0)
        w_pct = f"{row['weekly_used']}%" if has_quota else "?"
        win_pct = f"{row['window_used']}%" if has_quota else "?"
        if row["is_exhausted"]:
            status = "\033[31mExhausted\033[0m  "
        elif err and not has_quota:
            err_tag = "BillingErr" if ("402" in str(err) or "billing" in str(err).lower()) else "Error"
            status = f"\033[31m{err_tag:<11}\033[0m"
        elif max(row["weekly_used"], row["window_used"]) >= 80:
            status = "\033[33mWarning\033[0m    "
        else:
            status = "\033[32mHealthy\033[0m    "
        reset_in = row["window_resets_in"]
        lines.append(f"{p:<28} | {w_pct:<8} | {win_pct:<8} | {status} | {reset_in:<14}")
    return "\n".join(lines)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="muse-quota")
    ap.add_argument("--json", action="store_true",
                    help="print records as JSON")
    ap.add_argument("--refresh", action="store_true",
                    help="probe stale profiles (else cache only)")
    ap.add_argument("--profile", metavar="NAME", default=None,
                    help="one profile (default: all profiles)")
    ap.add_argument("--max-age", type=int,
                    default=COOLDOWN_SECONDS, metavar="SEC",
                    help="stale threshold for --refresh")
    ap.add_argument("command", nargs="?", default=None,
                    help="'use' to swap accounts")
    ap.add_argument("account", nargs="?", default=None,
                    help="account for 'use'")
    args = ap.parse_args(argv)
    if args.command == "use":
        if not args.account:
            print("usage: muse-quota use <account>")
            return 2
        ok, msg = set_active_profile(args.account)
        print(msg)
        return 0 if ok else 1
    if args.command is not None:
        print("unknown command '%s'" % args.command)
        return 2
    names = [args.profile] if args.profile \
        else list_profiles()
    if args.refresh:
        records = {n: refresh_profile(
            n, max_age=args.max_age) for n in names}
    else:
        records = {n: read_cache(n) for n in names}
    if args.json:
        print(json.dumps(records, indent=2))
        return 0
    for name in names:
        rec = records.get(name)
        if not rec or not rec.get("subscription"):
            err = (rec or {}).get("error") or "no cache"
            print("%s: %s" % (name, err))
            continue
        print("%s: %s (%s)" % (
            name, short_summary(rec), age_label(rec)))
        for line in detail_lines(rec):
            print("  %s" % line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
