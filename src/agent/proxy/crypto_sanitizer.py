#!/usr/bin/env python3
"""
PiX OS Muse Crypto Proxy 2.0
- Transparently intercepts requests to api.meta.ai
- In-flight HTTP 429 failover to available quota accounts without connection drop
- Strips foreign reasoning 'encrypted_content' ciphertexts to prevent HTTP 400 signature rejections
- Cooldown blacklist tracking with automatic reset timestamp expiry
- Historical tool output compaction (head 20 + tail 30 lines) to halt multi-turn context inflation
- Proactive 4-minute KV cache keepalive daemon to eliminate 300s cold eviction cliffs
- Non-blocking desktop notifications via notify-send
"""

import os
import re
import sys
import time
import json
import logging
import argparse
import threading
import subprocess
import urllib.request
import urllib.error
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from datetime import datetime, timezone

TARGET_HOST = "https://api.meta.ai"
REAL_HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
CONFIG_DIR = os.path.join(REAL_HOME, ".config", "muse")
ACCOUNTS_DIR = os.path.join(CONFIG_DIR, "accounts")
SESSION_PROFILES = os.path.join(CONFIG_DIR, "session_profiles.json")
ACTIVE_PROFILE_FILE = os.path.join(CONFIG_DIR, "active_profile")
BLACKLIST_FILE = os.path.join(CONFIG_DIR, "proxy_blacklist.json")
USAGE_FILE = os.path.join(CONFIG_DIR, "proxy_usage.json")
EFFICACY_FILE = os.path.join(REAL_HOME, ".config", "pixos", "proxy_efficacy.json")
PRICING_FILE = os.path.join(REAL_HOME, ".config", "pixos", "pricing_tables.json")


def _repo_config(name):
    """Canonical repo config path (symlink source of truth)."""
    here = os.path.dirname(os.path.realpath(__file__))
    cands = [
        os.path.join(here, "..", "..", "..", "system",
                     "configuration", "config", name),
        os.path.join(os.environ.get("PIXOS_ROOT", os.path.expanduser("~/pixos")), "system", "configuration",
                     "config", name),
    ]
    for c in cands:
        if os.path.isfile(c):
            return os.path.realpath(c)
    return None


def _resolve_config(user_path, name):
    """User override wins; else canonical repo file; else user path."""
    if os.path.isfile(user_path):
        return user_path
    repo = _repo_config(name)
    return repo or user_path

# Ensure in-tree cli/src is on sys.path
cli_src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if cli_src not in sys.path:
    sys.path.insert(0, cli_src)

try:
    from agent.proxy import quota_monitor
except ImportError:
    try:
        sys.path.append(os.path.join(REAL_HOME, "system-configuration", "scripts"))
        import muse_quota as quota_monitor
    except Exception:
        quota_monitor = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

# Global Metrics
METRICS = {
    "requests_total": 0,
    "tokens_sanitized": 0,
    "tool_lines_compacted": 0,
    "failovers_executed": 0,
    "keepalives_sent": 0,
    "start_time": time.time(),
}
METRICS_LOCK = threading.Lock()


# =====================================================================
# 1. Cooldown Blacklist Manager
# =====================================================================
class BlacklistManager:
    def __init__(self, filepath=BLACKLIST_FILE):
        self.filepath = filepath
        self.lock = threading.Lock()
        self.entries = {}
        self._load()

    def _load(self):
        try:
            if os.path.exists(self.filepath):
                with open(self.filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    now = time.time()
                    self.entries = {
                        k: v for k, v in data.items()
                        if v.get("resets_at", 0) > now
                    }
        except Exception as e:
            logging.warning(f"Error loading blacklist: {e}")
            self.entries = {}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.filepath), exist_ok=True)
            with open(self.filepath + ".tmp", "w", encoding="utf-8") as f:
                json.dump(self.entries, f, indent=2)
            os.replace(self.filepath + ".tmp", self.filepath)
        except Exception as e:
            logging.warning(f"Error saving blacklist: {e}")

    def blacklist(self, profile: str, resets_at: float, reason: str = "HTTP 429"):
        with self.lock:
            self.entries[profile] = {
                "resets_at": resets_at,
                "blacklisted_at": time.time(),
                "reason": reason
            }
            self._save()
        logging.info(f"[BLACKLIST] Profile '{profile}' blacklisted until {datetime.fromtimestamp(resets_at, tz=timezone.utc).isoformat()} ({reason})")

    def is_blacklisted(self, profile: str) -> bool:
        with self.lock:
            entry = self.entries.get(profile)
            if not entry:
                return False
            now = time.time()
            if entry.get("resets_at", 0) <= now:
                del self.entries[profile]
                self._save()
                return False
            return True

    def get_blacklisted_set(self) -> set:
        with self.lock:
            now = time.time()
            active = set()
            expired = []
            for k, v in self.entries.items():
                if v.get("resets_at", 0) > now:
                    active.add(k)
                else:
                    expired.append(k)
            if expired:
                for exp in expired:
                    del self.entries[exp]
                self._save()
            return active

    def get_status(self) -> dict:
        with self.lock:
            now = time.time()
            res = {}
            for k, v in self.entries.items():
                remaining = max(0, int(v.get("resets_at", 0) - now))
                res[k] = {
                    "resets_at": v.get("resets_at"),
                    "resets_in_secs": remaining,
                    "reason": v.get("reason", "unknown")
                }
            return res

    def clear(self, profile: str = None):
        with self.lock:
            if profile:
                self.entries.pop(profile, None)
            else:
                self.entries.clear()
            self._save()


BLACKLIST = BlacklistManager()


# =====================================================================
# 2. Historical Tool Output Compactor
# =====================================================================
def compact_tool_outputs(data: dict) -> tuple[dict, int]:
    """
    Scans the JSON request payload for prior tool execution outputs.
    Leaves the most recent message intact, but for prior turns, compacts
    tool stdout exceeding 50 lines to first 20 + last 30 lines.
    """
    compacted_lines = 0
    if not isinstance(data, dict):
        return data, 0

    messages = data.get("input") or data.get("messages")
    if not isinstance(messages, list) or len(messages) <= 1:
        return data, 0

    # Compact everything except the very last message in context
    for msg in messages[:-1]:
        if not isinstance(msg, dict):
            continue

        # Pattern 1: Tool role message
        role = msg.get("role") or (msg.get("author") or {}).get("role")
        if role in ("tool", "function"):
            content = msg.get("content")
            if isinstance(content, str):
                lines = content.splitlines()
                if len(lines) > 50:
                    omitted = len(lines) - 50
                    new_content = "\n".join(lines[:20]) + \
                                  f"\n\n... [PiX OS Proxy: Omitted {omitted} lines of intermediate tool stdout to conserve quota] ...\n\n" + \
                                  "\n".join(lines[-30:])
                    msg["content"] = new_content
                    compacted_lines += omitted
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in ("text", "output"):
                        text = part.get("text") or part.get("output")
                        if isinstance(text, str):
                            lines = text.splitlines()
                            if len(lines) > 50:
                                omitted = len(lines) - 50
                                new_text = "\n".join(lines[:20]) + \
                                           f"\n\n... [PiX OS Proxy: Omitted {omitted} lines of intermediate tool stdout to conserve quota] ...\n\n" + \
                                           "\n".join(lines[-30:])
                                if "text" in part:
                                    part["text"] = new_text
                                if "output" in part:
                                    part["output"] = new_text
                                compacted_lines += omitted

        # Pattern 2: Tool call outputs inside tool_result structures
        for key in ("tool_results", "tool_outputs"):
            results = msg.get(key)
            if isinstance(results, list):
                for res in results:
                    if isinstance(res, dict):
                        out = res.get("output") or res.get("content")
                        if isinstance(out, str):
                            lines = out.splitlines()
                            if len(lines) > 50:
                                omitted = len(lines) - 50
                                new_out = "\n".join(lines[:20]) + \
                                          f"\n\n... [PiX OS Proxy: Omitted {omitted} lines of intermediate tool stdout to conserve quota] ...\n\n" + \
                                          "\n".join(lines[-30:])
                                if "output" in res:
                                    res["output"] = new_out
                                if "content" in res:
                                    res["content"] = new_out
                                compacted_lines += omitted

    return data, compacted_lines


# =====================================================================
# 3. Proactive KV-Cache Keepalive Manager
# =====================================================================
class KVCacheKeepaliveManager(threading.Thread):
    """
    Maintains active session prefixes within the 300-second (5-minute)
    Meta KV-cache TTL. If an active session is idle for >= 240 seconds,
    sends a 1-token dummy probe to reset the cache expiry.
    """
    # A ping replays the full prompt prefix: against a live server
    # cache it is a cheap refresh, against an evicted one it is a
    # full-price uncached burn that warms nothing. Ping only while
    # the server cache can still be alive.
    SERVER_TTL_SECS = 300
    # Failed pings (network hole) wait this long before retry.
    PING_RETRY_HOLD_SECS = 60

    def __init__(self, interval: int = 30):
        super().__init__(daemon=True)
        self.interval = interval
        self.sessions = {}  # {session_key: {last_seen, payload, token, base_url, model}}
        self.lock = threading.Lock()
        self.running = True
        self._last_tick_wall = None

    def register(self, session_key: str, payload: dict, token: str, base_url: str):
        if not session_key or not payload or not token:
            return
        with self.lock:
            prev = self.sessions.get(session_key, {})
            prev_ping = prev.get("last_ping", 0)
            # Preserve an unconsumed fresh ping: a new turn arriving
            # after a keepalive probe still counts as kept warm.
            # Stale pings (>300s) carry no credit and are dropped.
            keep_ping = prev_ping if time.time() - prev_ping <= 300 else 0
            # We keep minimal representation of the prompt prefix
            self.sessions[session_key] = {
                "last_seen": time.time(),
                "last_ping": keep_ping,
                "payload": payload,
                "token": token,
                "base_url": base_url,
                "model": payload.get("model", "muse-spark-1.3"),
                "keepalive_count": prev.get("keepalive_count", 0),
            }

    def touch(self, session_key: str):
        with self.lock:
            if session_key in self.sessions:
                self.sessions[session_key]["last_seen"] = time.time()

    def unregister(self, session_key: str):
        with self.lock:
            self.sessions.pop(session_key, None)

    def ping_eligible_sessions(self) -> list:
        """Session keys whose server cache may still be alive: idle
        under the server TTL and not held after a failed ping."""
        with self.lock:
            now = time.time()
            return [
                s_key for s_key, s_data in self.sessions.items()
                if now - s_data["last_seen"] < self.SERVER_TTL_SECS
                and now - s_data.get("ping_hold_until", 0) >= 0
            ]

    def note_tick_gap(self, gap_secs: float):
        """Void ping credits after a suspend-class scheduling gap.

        The server TTL keeps ticking while we sleep, so any cache we
        thought was warm is gone: pre-gap ping credits must not book
        phantom warm hits on resume.
        """
        if gap_secs <= max(120.0, 2.0 * self.interval):
            return
        with self.lock:
            for s_data in self.sessions.values():
                s_data["last_ping"] = 0
                s_data["ping_hold_until"] = 0

    def run(self):
        while self.running:
            time.sleep(self.interval)
            now = time.time()
            # Wall clock, not monotonic: CLOCK_MONOTONIC freezes
            # across suspend on Linux, so only wall time reveals the
            # gap — and it matches how idle_secs is computed.
            if self._last_tick_wall is not None:
                self.note_tick_gap(now - self._last_tick_wall)
            self._last_tick_wall = now
            eligible = set(self.ping_eligible_sessions())
            to_ping = []
            with self.lock:
                expired_keys = []
                for s_key, s_data in self.sessions.items():
                    idle_secs = now - s_data["last_seen"]
                    # If idle >= 240s and still within the server TTL,
                    # schedule a keepalive ping.
                    if s_key in eligible and idle_secs >= 240:
                        if now - s_data.get("last_ping", 0) >= 230:
                            to_ping.append((s_key, s_data))
                    elif idle_secs > 900:
                        expired_keys.append(s_key)

                for exp in expired_keys:
                    del self.sessions[exp]

            for s_key, s_data in to_ping:
                self._send_keepalive(s_key, s_data)

    def _send_keepalive(self, s_key: str, s_data: dict):
        try:
            base = s_data["base_url"].rstrip("/")
            if not base.endswith("/v1"):
                url = f"{base}/v1/responses"
            else:
                url = f"{base}/responses"

            req_payload = {
                "model": s_data.get("model", "muse-spark-1.3"),
                "input": s_data["payload"].get("input") or s_data["payload"].get("messages") or [],
                "max_output_tokens": 16,
                "stream": False,
                "store": False
            }
            body = json.dumps(req_payload).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Authorization": f"Bearer {s_data['token']}",
                    "Content-Type": "application/json"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    logging.info(f"[KEEPALIVE] Proactive KV cache keepalive succeeded for session {s_key[:16]}... (300s cliff prevented)")
                    with METRICS_LOCK:
                        METRICS["keepalives_sent"] += 1
                    with self.lock:
                        if s_key in self.sessions:
                            self.sessions[s_key]["last_ping"] = time.time()
                            self.sessions[s_key]["ping_hold_until"] = 0
                            self.sessions[s_key]["keepalive_count"] = self.sessions[s_key].get("keepalive_count", 0) + 1
                else:
                    raise RuntimeError(f"unexpected status {resp.status}")
        except Exception as e:
            logging.warning(f"[KEEPALIVE] Ping failed for session {s_key[:16]}: {e}")
            # A failed ping proves nothing about the server cache:
            # drop any stale credit so the next turn cannot book a
            # phantom warm hit, and hold retries briefly instead of
            # hammering every tick through the outage.
            with self.lock:
                if s_key in self.sessions:
                    self.sessions[s_key]["last_ping"] = 0
                    self.sessions[s_key]["ping_hold_until"] = (
                        time.time() + self.PING_RETRY_HOLD_SECS)

    def ping_session(self, session_key: str) -> bool:
        if session_key not in self.ping_eligible_sessions():
            return False
        with self.lock:
            s_data = self.sessions.get(session_key)
        if s_data:
            self._send_keepalive(session_key, s_data)
            return True
        return False

    def ping_all(self) -> int:
        eligible = set(self.ping_eligible_sessions())
        with self.lock:
            items = [(k, v) for k, v in self.sessions.items()
                     if k in eligible]
        count = 0
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futures = [ex.submit(self._send_keepalive, s_key, s_data) for s_key, s_data in items]
            for f in concurrent.futures.as_completed(futures):
                try:
                    f.result()
                    count += 1
                except Exception:
                    pass
        return count

    def check_and_consume_keepalive_hit(self, session_key: str) -> bool:
        """
        Returns True if this session was actively kept warm by a keepalive probe
        within the 300-second window, and consumes the flag to avoid double counting.
        """
        if not session_key:
            return False
        with self.lock:
            if session_key in self.sessions:
                s = self.sessions[session_key]
                last_ping = s.get("last_ping", 0)
                if last_ping > 0 and (time.time() - last_ping) <= 300:
                    s["last_ping"] = 0
                    return True
            return False

    def is_kept_warm(self, session_key: str) -> bool:
        if not session_key:
            return False
        with self.lock:
            if session_key in self.sessions:
                s = self.sessions[session_key]
                last_ping = s.get("last_ping", 0)
                return last_ping > 0 and (time.time() - last_ping) <= 300
            return False

    # Sessions idle this long are daemon-kept cache entries, not
    # live agents: report only fresher ones as active.
    ACTIVE_IDLE_SECS = 240

    def get_status(self) -> list:
        with self.lock:
            now = time.time()
            out = []
            for s_key, s_data in self.sessions.items():
                idle_secs = int(now - s_data["last_seen"])
                if idle_secs >= self.ACTIVE_IDLE_SECS:
                    continue
                last_p = s_data.get("last_ping", 0)
                out.append({
                    "session_id": s_key,
                    "idle_secs": idle_secs,
                    "model": s_data.get("model", "muse-spark-1.3"),
                    "keepalives_sent": s_data.get("keepalive_count", 0),
                    "last_ping_ago": int(now - last_p) if last_p > 0 else None,
                    "is_warm": (last_p > 0 and (now - last_p) <= 300)
                })
            return out


# The manager thread must not start at import time: importers such as the
# muse wrapper fork right after importing this module, and fork() in a
# multi-threaded process prints a DeprecationWarning on every launch.
# The proxy server entrypoint starts the thread explicitly via
# ensure_keepalive_started() before serving.
KEEPALIVE = KVCacheKeepaliveManager()


def ensure_keepalive_started():
    """Start the shared KEEPALIVE thread exactly once (idempotent)."""
    if not KEEPALIVE.is_alive():
        try:
            KEEPALIVE.start()
        except RuntimeError:
            # Already started (races a concurrent starter); nothing to do.
            pass
    return KEEPALIVE


# =====================================================================
# 4. Model Pricing & Token Accounting
# =====================================================================
def get_model_rates(model_name: str) -> tuple[float, float, float]:
    """
    Returns (input_per_m, cache_read_per_m, output_per_m) in USD.
    Reads rates from pricing_tables.json with safe defaults.
    """
    # Standard rates for Meta Muse / Spark: $0.30 input, $0.03 cached read, $1.20 output per 1M tokens
    default_rates = (0.30, 0.03, 1.20)
    if not model_name:
        return default_rates

    try:
        pf = _resolve_config(PRICING_FILE, "pricing_tables.json")
        if os.path.exists(pf):
            with open(pf, "r", encoding="utf-8") as f:
                tables = json.load(f)
            model_lower = model_name.lower()
            best = None
            best_key = None
            for provider, mmap in tables.items():
                if not isinstance(mmap, dict):
                    continue
                for mkey, rates in mmap.items():
                    if not isinstance(rates, dict) or mkey.startswith("_"):
                        continue
                    ml = mkey.lower()
                    if ml == model_lower:
                        best, best_key = rates, ml
                        break
                    if ml in model_lower and (
                            best_key is None or len(ml) > len(best_key)):
                        best, best_key = rates, ml
                else:
                    continue
                break
            if best is not None:
                return (
                    float(best.get("input_per_m", 0.30)),
                    float(best.get("cache_read_per_m", 0.03)),
                    float(best.get("output_per_m", 1.20)),
                )
    except Exception:
        pass
    return default_rates


# =====================================================================
# 5. SSE & Response Stream Usage Extractor
# =====================================================================
def _merge_usage_dict(dest: dict, src: dict):
    inp = src.get("input_tokens") or src.get("prompt_tokens") or 0
    if inp:
        dest["input_tokens"] = max(dest["input_tokens"], int(inp))

    cached = 0
    if "input_tokens_details" in src and isinstance(src["input_tokens_details"], dict):
        cached = src["input_tokens_details"].get("cached_tokens", 0)
    elif "prompt_tokens_details" in src and isinstance(src["prompt_tokens_details"], dict):
        cached = src["prompt_tokens_details"].get("cached_tokens", 0)
    elif "cache_read_input_tokens" in src:
        cached = src.get("cache_read_input_tokens", 0)
    if cached:
        dest["cached_tokens"] = max(dest["cached_tokens"], int(cached))

    out = src.get("output_tokens") or src.get("completion_tokens") or 0
    if out:
        dest["output_tokens"] = max(dest["output_tokens"], int(out))

    tot = src.get("total_tokens") or 0
    if tot:
        dest["total_tokens"] = max(dest["total_tokens"], int(tot))
    else:
        dest["total_tokens"] = dest["input_tokens"] + dest["output_tokens"]


def _merge_subscription_dict(dest: dict, src: dict):
    if "weekly" in src:
        w = src["weekly"]
        dest["weekly_percent"] = float(w.get("used_percent") if isinstance(w, dict) else w)
    if "window" in src:
        win = src["window"]
        dest["window_percent"] = float(win.get("used_percent") if isinstance(win, dict) else win)
    if "resets_at" in src:
        dest["resets_at"] = src["resets_at"]


def extract_session_id(data: dict, headers) -> str | None:
    """Explicit session id from a request, else None.

    Only deliberate signals count: top-level or metadata fields and
    session headers. Content is never scraped — a UUID merely
    mentioned in conversation must not hijack attribution.
    """
    sid = data.pop("session_id", None) or data.get("conversation_id")
    if not sid and isinstance(data.get("metadata"), dict):
        meta = data["metadata"]
        sid = meta.get("session_id") or meta.get("conversation_id")
    if not sid:
        get = headers.get if hasattr(headers, "get") else lambda k: None
        sid = (get("X-Session-ID") or get("X-Conversation-ID")
               or get("Session-ID"))
    return sid or None


def client_pid_for_port(port: int) -> int | None:
    """PID holding the loopback client side of a connection to us.

    Matches our server-side socket's peer port in /proc/net/tcp and
    resolves the owning PID via fd scan. None when unresolvable
    (non-loopback, vanished socket, no /proc access).
    """
    if not port:
        return None
    try:
        want = f"{int(port):04X}"
    except (TypeError, ValueError):
        return None
    inodes = set()
    try:
        with open("/proc/net/tcp", "r") as f:
            lines = f.read().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) < 10:
            continue
        try:
            local_ip, local_port = parts[1].rsplit(":", 1)
            rem_ip, rem_port = parts[2].rsplit(":", 1)
        except ValueError:
            continue
        if local_ip != "0100007F" or rem_ip != "0100007F":
            continue
        if local_port.upper() != want and rem_port.upper() != want:
            continue
        try:
            inodes.add(int(parts[9]))
        except ValueError:
            continue
    if not inodes:
        return None
    try:
        self_pid = str(os.getpid())
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or pid == self_pid:
                continue
            try:
                fds = os.listdir(f"/proc/{pid}/fd")
            except OSError:
                continue
            for fd in fds:
                try:
                    link = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if link.startswith("socket:[") and link.endswith("]"):
                    try:
                        if int(link[8:-1]) in inodes:
                            return int(pid)
                    except ValueError:
                        continue
    except OSError:
        return None
    return None


def extract_stream_usage(raw_bytes: bytes) -> tuple[dict, dict]:
    """
    Parses raw response bytes (SSE stream or raw JSON) and extracts usage metrics
    and subscription usage without interrupting stream relay.
    """
    usage = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    sub_usage = {}

    if not raw_bytes:
        return usage, sub_usage

    try:
        text = raw_bytes.decode("utf-8", "replace")
    except Exception:
        return usage, sub_usage

    text_stripped = text.strip()
    if text_stripped.startswith("{") and text_stripped.endswith("}"):
        try:
            data = json.loads(text_stripped)
            u = data.get("usage") or (data.get("response") or {}).get("usage")
            if u and isinstance(u, dict):
                _merge_usage_dict(usage, u)
            su = data.get("subscription_usage") or (data.get("response") or {}).get("subscription_usage")
            if su and isinstance(su, dict):
                _merge_subscription_dict(sub_usage, su)
        except Exception:
            pass

    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            item = json.loads(payload)
            if not isinstance(item, dict):
                continue

            # Standard / Meta format
            u = item.get("usage")
            if not u and isinstance(item.get("response"), dict):
                u = item["response"].get("usage")
            if u and isinstance(u, dict):
                _merge_usage_dict(usage, u)

            # Anthropic message_start / message_delta format
            if isinstance(item.get("message"), dict):
                mu = item["message"].get("usage")
                if mu and isinstance(mu, dict):
                    _merge_usage_dict(usage, mu)

            # Subscription usage
            su = item.get("subscription_usage")
            if not su and isinstance(item.get("response"), dict):
                su = item["response"].get("subscription_usage")
            if su and isinstance(su, dict):
                _merge_subscription_dict(sub_usage, su)
        except Exception:
            continue

    return usage, sub_usage


# =====================================================================
# 6. Usage & Keep-Warm Efficacy Tracker
# =====================================================================
class UsageTracker:
    def __init__(self, filepath=USAGE_FILE, efficacy_filepath=EFFICACY_FILE):
        self.filepath = filepath
        self.efficacy_filepath = efficacy_filepath
        self.lock = threading.Lock()
        self.data = {
            "summary": {
                "total_requests": 0,
                "input_tokens_uncached": 0,
                "input_tokens_cached": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cache_hit_rate": 0.0,
                "tool_lines_compacted": 0,
                "compaction_tokens_saved": 0,
                "cold_starts_avoided": 0,
                "keepalive_tokens_saved": 0,
                "estimated_spend_usd": 0.0,
                "estimated_saved_usd": 0.0,
                "keepalive_saved_usd": 0.0,
                "tokens_sanitized": 0,
                "failovers_executed": 0,
            },
            "profiles": {},
            "models": {},
            "sessions": {},
            "recent_events": [],
        }
        self._load()

    def _load(self):
        try:
            if os.path.exists(self.filepath):
                with open(self.filepath, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict) and "summary" in loaded:
                        self.data.update(loaded)
        except Exception as e:
            logging.warning(f"Error loading usage data: {e}")

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.filepath), exist_ok=True)
            tmp_f = self.filepath + ".tmp"
            with open(tmp_f, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp_f, self.filepath)

            try:
                os.makedirs(os.path.dirname(self.efficacy_filepath), exist_ok=True)
                if not os.path.islink(self.efficacy_filepath) and not os.path.exists(self.efficacy_filepath):
                    os.symlink(self.filepath, self.efficacy_filepath)
            except Exception:
                pass
        except Exception as e:
            logging.warning(f"Error saving usage data: {e}")

    def record_request(
        self,
        profile: str,
        session_id: str,
        model: str,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        kept_warm: bool = False,
        compacted_lines: int = 0,
        sanitized_tokens: int = 0,
        subscription_usage: dict = None,
    ):
        with self.lock:
            profile = profile or "default"
            session_id = session_id or "unbound"
            model = model or "muse-spark-1.3"

            input_rate, cache_rate, output_rate = get_model_rates(model)
            uncached_tokens = max(0, input_tokens - cached_tokens)
            total_req_tokens = input_tokens + output_tokens

            # Cost math:
            req_spend = (
                (uncached_tokens / 1e6 * input_rate) +
                (cached_tokens / 1e6 * cache_rate) +
                (output_tokens / 1e6 * output_rate)
            )

            # Savings math:
            req_cache_saved = (cached_tokens / 1e6 * max(0.0, input_rate - cache_rate))
            comp_tokens = compacted_lines * 4
            req_comp_saved = (comp_tokens / 1e6 * input_rate)
            req_total_saved = req_cache_saved + req_comp_saved

            req_keepalive_saved = 0.0
            if kept_warm and cached_tokens > 0:
                req_keepalive_saved = req_cache_saved

            # Update summary
            s = self.data["summary"]
            s["total_requests"] += 1
            s["input_tokens_uncached"] += uncached_tokens
            s["input_tokens_cached"] += cached_tokens
            s["output_tokens"] += output_tokens
            s["total_tokens"] += total_req_tokens
            total_input = s["input_tokens_uncached"] + s["input_tokens_cached"]
            s["cache_hit_rate"] = round(s["input_tokens_cached"] / max(1, total_input), 4)

            s["tool_lines_compacted"] += compacted_lines
            s["compaction_tokens_saved"] += comp_tokens
            if kept_warm and cached_tokens > 0:
                s["cold_starts_avoided"] += 1
                s["keepalive_tokens_saved"] += cached_tokens
                s["keepalive_saved_usd"] = round(s["keepalive_saved_usd"] + req_keepalive_saved, 4)

            s["estimated_spend_usd"] = round(s["estimated_spend_usd"] + req_spend, 4)
            s["estimated_saved_usd"] = round(s["estimated_saved_usd"] + req_total_saved, 4)
            s["tokens_sanitized"] += sanitized_tokens

            # Update profile
            if profile not in self.data["profiles"]:
                self.data["profiles"][profile] = {
                    "requests": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "spend_usd": 0.0,
                    "saved_usd": 0.0,
                    "subscription": {}
                }
            p = self.data["profiles"][profile]
            p["requests"] += 1
            p["input_tokens"] += input_tokens
            p["cached_tokens"] += cached_tokens
            p["output_tokens"] += output_tokens
            p["total_tokens"] += total_req_tokens
            p["spend_usd"] = round(p["spend_usd"] + req_spend, 4)
            p["saved_usd"] = round(p["saved_usd"] + req_total_saved, 4)
            if subscription_usage:
                p["subscription"] = {
                    "weekly_percent": subscription_usage.get("weekly_percent"),
                    "window_percent": subscription_usage.get("window_percent"),
                    "resets_at": subscription_usage.get("resets_at"),
                    "last_updated": time.time()
                }

            # Update model
            if model not in self.data["models"]:
                self.data["models"][model] = {
                    "requests": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "output_tokens": 0,
                    "spend_usd": 0.0,
                    "saved_usd": 0.0,
                }
            m = self.data["models"][model]
            m["requests"] += 1
            m["input_tokens"] += input_tokens
            m["cached_tokens"] += cached_tokens
            m["output_tokens"] += output_tokens
            m["spend_usd"] = round(m["spend_usd"] + req_spend, 4)
            m["saved_usd"] = round(m["saved_usd"] + req_total_saved, 4)

            # Update session
            if session_id not in self.data["sessions"]:
                self.data["sessions"][session_id] = {
                    "profile": profile,
                    "model": model,
                    "requests": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "output_tokens": 0,
                    "spend_usd": 0.0,
                    "saved_usd": 0.0,
                    "cold_starts_avoided": 0,
                    "last_seen": time.time(),
                }
            sess = self.data["sessions"][session_id]
            sess["profile"] = profile
            sess["model"] = model
            sess["requests"] += 1
            sess["input_tokens"] += input_tokens
            sess["cached_tokens"] += cached_tokens
            sess["output_tokens"] += output_tokens
            sess["spend_usd"] = round(sess["spend_usd"] + req_spend, 4)
            sess["saved_usd"] = round(sess["saved_usd"] + req_total_saved, 4)
            if kept_warm and cached_tokens > 0:
                sess["cold_starts_avoided"] += 1
            sess["last_seen"] = time.time()

            # Append to recent events (ring buffer max 50)
            self.data["recent_events"].insert(0, {
                "ts": time.time(),
                "profile": profile,
                "session_id": session_id,
                "model": model,
                "input_tokens": input_tokens,
                "cached_tokens": cached_tokens,
                "output_tokens": output_tokens,
                "spent_usd": round(req_spend, 4),
                "saved_usd": round(req_total_saved, 4),
                "kept_warm": kept_warm,
            })
            if len(self.data["recent_events"]) > 50:
                self.data["recent_events"] = self.data["recent_events"][:50]

            self._save()

    def get_summary(self) -> dict:
        with self.lock:
            return dict(self.data["summary"])

    def get_data(self, segment: str = None) -> dict:
        with self.lock:
            if segment == "profile":
                return {
                    "summary": self.data["summary"],
                    "profiles": self.data["profiles"]
                }
            elif segment == "session":
                return {
                    "summary": self.data["summary"],
                    "sessions": self.data["sessions"]
                }
            elif segment == "model":
                return {
                    "summary": self.data["summary"],
                    "models": self.data["models"]
                }
            return dict(self.data)

    def get_efficacy(self) -> dict:
        with self.lock:
            s = self.data["summary"]
            gross_spend = round(s["estimated_spend_usd"] + s["estimated_saved_usd"], 4)
            pct_saved = round((s["estimated_saved_usd"] / max(0.0001, gross_spend)) * 100, 1)
            return {
                "summary": s,
                "efficacy": {
                    "cold_starts_avoided": s["cold_starts_avoided"],
                    "keepalive_tokens_saved": s["keepalive_tokens_saved"],
                    "keepalive_saved_usd": s["keepalive_saved_usd"],
                    "tool_lines_compacted": s["tool_lines_compacted"],
                    "compaction_tokens_saved": s["compaction_tokens_saved"],
                    "tokens_sanitized": s["tokens_sanitized"],
                    "gross_spend_usd": gross_spend,
                    "net_spend_usd": s["estimated_spend_usd"],
                    "net_saved_usd": s["estimated_saved_usd"],
                    "percent_cost_reduction": pct_saved,
                }
            }


USAGE_TRACKER = UsageTracker()


# =====================================================================
# 4. Helper Functions
# =====================================================================
def get_profile_by_token(token: str) -> str:
    """Attempt to resolve which Muse profile holds the given token."""
    if not token or not quota_monitor:
        return ""
    token_clean = token.replace("Bearer ", "").strip()
    try:
        for p in quota_monitor.list_profiles():
            cred, _ = quota_monitor.profile_credentials(p)
            if cred and cred.strip() == token_clean:
                return p
    except Exception:
        pass
    return ""


def parse_reset_time(error_body: str) -> float:
    """Extract reset timestamp from Meta 429 response body, or return now + 300."""
    try:
        # Match 'resets at 2026-10-22T00:02:01Z'
        m = re.search(r"resets at ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z)", error_body)
        if m:
            dt_str = m.group(1).replace("Z", "+00:00")
            dt = datetime.fromisoformat(dt_str)
            return dt.timestamp()
    except Exception:
        pass
    return time.time() + 300.0


def dispatch_desktop_notification(old_profile: str, new_profile: str):
    """Emit a non-blocking desktop alert using notify-send."""
    try:
        msg = f"Rate limit reached on '{old_profile}'.\nTransparently switched to '{new_profile}' (0% loss)."
        subprocess.Popen(
            [
                "notify-send",
                "-a", "PiX OS Muse Proxy",
                "-i", "dialog-warning",
                "-t", "4000",
                "Muse Quota Auto-Failover",
                msg
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
    except Exception:
        pass


def update_session_binding(session_id: str, new_profile: str):
    """Persist updated session binding to session_profiles.json and active_profile."""
    try:
        if session_id and os.path.exists(SESSION_PROFILES):
            with open(SESSION_PROFILES, "r", encoding="utf-8") as f:
                mappings = json.load(f)
            mappings[session_id] = new_profile
            with open(SESSION_PROFILES + ".tmp", "w", encoding="utf-8") as f:
                json.dump(mappings, f, indent=2)
            os.replace(SESSION_PROFILES + ".tmp", SESSION_PROFILES)
        
        # Also update active profile
        with open(ACTIVE_PROFILE_FILE + ".tmp", "w", encoding="utf-8") as f:
            f.write(new_profile + "\n")
        os.replace(ACTIVE_PROFILE_FILE + ".tmp", ACTIVE_PROFILE_FILE)
    except Exception as e:
        logging.warning(f"Error persisting session binding for {session_id}: {e}")


# =====================================================================
# 5. HTTP Proxy Handler
# =====================================================================
class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class MuseProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/health", "/v1/health"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            active_p = ""
            if os.path.exists(ACTIVE_PROFILE_FILE):
                try:
                    with open(ACTIVE_PROFILE_FILE, "r") as f:
                        active_p = f.read().strip()
                except Exception:
                    pass
            with METRICS_LOCK:
                curr_metrics = dict(METRICS)
                curr_metrics["uptime_seconds"] = int(time.time() - METRICS["start_time"])

            gateway = {}
            if quota_monitor and hasattr(quota_monitor,
                                         "gateway_status"):
                try:
                    gateway = quota_monitor.gateway_status()
                except Exception:
                    gateway = {}
            resp_data = {
                "status": "ok",
                "service": "muse-crypto-proxy-2.0",
                "active_profile": active_p,
                "blacklist": BLACKLIST.get_status(),
                "active_keepalives": KEEPALIVE.get_status(),
                "metrics": curr_metrics,
                "efficacy": USAGE_TRACKER.get_summary(),
                "gateway": gateway,
            }
            self.wfile.write((json.dumps(resp_data, indent=2) + "\n").encode())
            return
        elif path in ("/usage", "/v1/usage"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            by_filter = query.get("by", [None])[0]
            usage_data = USAGE_TRACKER.get_data(segment=by_filter)
            self.wfile.write((json.dumps(usage_data, indent=2) + "\n").encode())
            return
        elif path in ("/efficacy", "/v1/efficacy"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            eff_data = USAGE_TRACKER.get_efficacy()
            self.wfile.write((json.dumps(eff_data, indent=2) + "\n").encode())
            return
        elif path in ("/keepalive/ping", "/v1/keepalive/ping"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            target_sid = query.get("session_id", [None])[0]
            if target_sid:
                ok = KEEPALIVE.ping_session(target_sid)
                res = {"status": "ok" if ok else "not_found", "session_id": target_sid}
            else:
                cnt = KEEPALIVE.ping_all()
                res = {"status": "ok", "pinged_count": cnt}
            self.wfile.write((json.dumps(res, indent=2) + "\n").encode())
            return
        self.proxy_request("GET")

    def do_POST(self):
        self.proxy_request("POST")

    def proxy_request(self, method):
        with METRICS_LOCK:
            METRICS["requests_total"] += 1

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length > 0 else b""
        content_type = self.headers.get("Content-Type", "")

        session_id = None
        model = "muse-spark-1.3"
        was_kept_warm = False
        compacted_lines = 0
        stripped_count = 0
        current_token = self.headers.get("Authorization", "").replace("Bearer ", "").strip()
        current_profile = get_profile_by_token(current_token)
        if not current_profile and os.path.exists(ACTIVE_PROFILE_FILE):
            try:
                with open(ACTIVE_PROFILE_FILE, "r") as f:
                    current_profile = f.read().strip()
            except Exception:
                pass

        if "application/json" in content_type and body:
            try:
                data = json.loads(body.decode("utf-8"))
                model = data.get("model") or "muse-spark-1.3"

                # 1. Strip reasoning / foreign encrypted ciphertexts
                def sanitize(obj):
                    nonlocal stripped_count
                    if isinstance(obj, dict):
                        res = {}
                        for k, v in obj.items():
                            if k == "encrypted_content":
                                stripped_count += 1
                                continue
                            res[k] = sanitize(v)
                        return res
                    elif isinstance(obj, list):
                        new_list = []
                        for item in obj:
                            if isinstance(item, dict):
                                if item.get("type") == "reasoning" or "encrypted_content" in item:
                                    stripped_count += 1
                                    continue
                            new_list.append(sanitize(item))
                        return new_list
                    return obj

                sanitized = sanitize(data)
                if stripped_count > 0:
                    with METRICS_LOCK:
                        METRICS["tokens_sanitized"] += stripped_count
                    logging.info(f"Sanitized {stripped_count} foreign reasoning tokens for {method} {self.path}")

                # 2. Compact prior historical tool stdout
                compacted_data, compacted_lines = compact_tool_outputs(sanitized)
                if compacted_lines > 0:
                    with METRICS_LOCK:
                        METRICS["tool_lines_compacted"] += compacted_lines
                    logging.info(f"Compacted {compacted_lines} lines of stale tool outputs across prior turns.")

                # Extract session identifier if present
                session_id = extract_session_id(compacted_data, self.headers)
                if not session_id:
                    # Id-less client (muse sends no id): bind to one
                    # stable bucket per client process so turns share
                    # attribution without content scraping.
                    client_pid = None
                    try:
                        peer = self.client_address or (None, None)
                        if peer[0] in ("127.0.0.1", "::1", "localhost"):
                            client_pid = client_pid_for_port(peer[1])
                    except Exception:
                        client_pid = None
                    session_id = ("unbound-pid-%d" % client_pid
                                  if client_pid else "unbound")

                body = json.dumps(compacted_data).encode("utf-8")

                # Check if session was kept warm by keepalive
                if session_id:
                    was_kept_warm = KEEPALIVE.check_and_consume_keepalive_hit(session_id)
                    if current_token:
                        KEEPALIVE.register(session_id, compacted_data, current_token, TARGET_HOST)

            except Exception as e:
                logging.warning(f"JSON preprocessing exception: {e}")

        # Assemble upstream headers
        headers = {}
        for k, v in self.headers.items():
            if k.lower() in ("host", "content-length", "x-session-id", "x-conversation-id", "session-id"):
                continue
            headers[k] = v
        headers["Host"] = "api.meta.ai"
        headers["Content-Length"] = str(len(body))

        target_url = f"{TARGET_HOST}{self.path}"

        # In-Flight Failover Execution Loop
        max_failover_attempts = 3
        attempt = 0
        attempted_profiles = set()
        if current_profile:
            attempted_profiles.add(current_profile)

        while attempt <= max_failover_attempts:
            req = urllib.request.Request(
                target_url,
                data=body if method == "POST" else None,
                headers=headers,
                method=method
            )
            try:
                with urllib.request.urlopen(req) as resp:
                    self.send_response(resp.status)
                    for hk, hv in resp.getheaders():
                        if hk.lower() in ("transfer-encoding", "connection"):
                            continue
                        self.send_header(hk, hv)
                    self.end_headers()

                    accumulated_bytes = bytearray()
                    try:
                        while True:
                            chunk = resp.read(8192)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            if len(accumulated_bytes) < 5_000_000:
                                accumulated_bytes.extend(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        logging.info(f"Client disconnected during relay for {self.path}")

                    # Extract usage and track keepalive efficacy
                    if accumulated_bytes:
                        try:
                            stream_usage, sub_usage = extract_stream_usage(accumulated_bytes)
                            inp_tok = stream_usage.get("input_tokens", 0)
                            cached_tok = stream_usage.get("cached_tokens", 0)
                            out_tok = stream_usage.get("output_tokens", 0)

                            if inp_tok == 0 and method == "POST" and body:
                                inp_tok = max(1, len(body) // 4)

                            USAGE_TRACKER.record_request(
                                profile=current_profile,
                                session_id=session_id,
                                model=model,
                                input_tokens=inp_tok,
                                cached_tokens=cached_tok,
                                output_tokens=out_tok,
                                kept_warm=was_kept_warm,
                                compacted_lines=compacted_lines,
                                sanitized_tokens=stripped_count,
                                subscription_usage=sub_usage
                            )
                        except Exception as ex:
                            logging.debug(f"Failed to record usage telemetry: {ex}")
                    return

            except urllib.error.HTTPError as e:
                err_body = e.read()
                err_text = ""
                try:
                    err_text = err_body.decode("utf-8", "replace")
                except Exception:
                    pass

                # Check if this is an HTTP 429 Rate Limit
                if e.code == 429 and quota_monitor:
                    resets_at = parse_reset_time(err_text)
                    prof_to_blacklist = current_profile or "active"
                    BLACKLIST.blacklist(prof_to_blacklist, resets_at, "HTTP 429 Rate Limit")

                    excluded = BLACKLIST.get_blacklisted_set().union(attempted_profiles)
                    candidate = quota_monitor.get_candidate_profile(
                        current_profile=current_profile,
                        exclude=excluded
                    )

                    if candidate:
                        logging.info(f"[FAILOVER] Upstream 429 on '{prof_to_blacklist}'. Swapping to candidate '{candidate}'...")
                        new_token, _ = quota_monitor.profile_credentials(candidate)
                        if new_token:
                            with METRICS_LOCK:
                                METRICS["failovers_executed"] += 1

                            dispatch_desktop_notification(prof_to_blacklist, candidate)
                            update_session_binding(session_id, candidate)

                            # Update headers with new credentials
                            headers["Authorization"] = f"Bearer {new_token}"
                            current_profile = candidate
                            attempted_profiles.add(candidate)

                            # Update keepalive tracking
                            if session_id:
                                KEEPALIVE.register(session_id, data if 'data' in locals() else {}, new_token, TARGET_HOST)

                            attempt += 1
                            continue

                # If not 429, or no candidate could be found, return error to client
                logging.warning(f"Upstream HTTPError {e.code} for {self.path}: {e.reason}")
                self.send_response(e.code)
                for hk, hv in e.headers.items():
                    if hk.lower() in ("transfer-encoding", "connection"):
                        continue
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(err_body)
                self.wfile.flush()
                return

            except Exception as e:
                logging.error(f"Upstream forwarding error for {self.path}: {e}")
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "proxy_forwarding_failed", "detail": str(e)}).encode())
                return


def main():
    parser = argparse.ArgumentParser(description="PiX OS Muse Crypto Proxy 2.0")
    parser.add_argument("--port", type=int, default=18765, help="Port to bind (default: 18765)")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    args, _ = parser.parse_known_args()

    ensure_keepalive_started()
    server = ThreadingHTTPServer((args.host, args.port), MuseProxyHandler)
    logging.info(f"PiX OS Muse Proxy 2.0 active on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Shutting down Muse Crypto Proxy...")
        KEEPALIVE.running = False
        server.shutdown()


if __name__ == "__main__":
    main()
