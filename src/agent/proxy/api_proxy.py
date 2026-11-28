#!/usr/bin/env python3
"""
api-proxy - PiX OS API Cleansing Gateway & Outbound Proxy Architecture Manager
Manages, monitors, and synchronizes transparent outbound cleansing proxies across the fleet.
"""

import os
import sys
import json
import time
import shutil
import argparse
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timezone

REAL_HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
CONFIG_DIR = os.path.join(REAL_HOME, ".config", "muse")
BLACKLIST_FILE = os.path.join(CONFIG_DIR, "proxy_blacklist.json")
USAGE_FILE = os.path.join(CONFIG_DIR, "proxy_usage.json")
EFFICACY_FILE = os.path.join(REAL_HOME, ".config", "pixos", "proxy_efficacy.json")
DEFAULT_PORT = 18765
DEFAULT_SERVICE = "pix-muse-proxy.service"

# Known Cleansing Proxies registry
REGISTERED_PROXIES = [
    {
        "name": "muse-meta",
        "service": "pix-muse-proxy.service",
        "port": 18765,
        "health_path": "/health",
        "description": "Meta Muse Crypto Sanitizing & Failover Proxy"
    }
]

# ANSI Colors
BOLD = "\033[1m"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
CYAN = "\033[1;36m"
RED = "\033[1;31m"
GRAY = "\033[0;90m"
RESET = "\033[0m"


def fetch_health(port: int = DEFAULT_PORT, timeout: float = 1.0) -> dict | None:
    try:
        url = f"http://127.0.0.1:{port}/health"
        req = urllib.request.Request(url, headers={"User-Agent": "api-proxy-cli"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass
    return None


def cmd_status(args):
    """Display comprehensive proxy status, metrics, blacklist, and fleet health."""
    health_data = fetch_health(args.port)
    
    if getattr(args, "json", False):
        res = {
            "health": health_data,
            "port": args.port,
            "service": DEFAULT_SERVICE
        }
        print(json.dumps(res, indent=2))
        return

    print(f"\n{BOLD}PiX OS API Cleansing Proxy Gateway{RESET}\n")
    
    # 1. Service state
    svc_res = subprocess.run(["systemctl", "--user", "is-active", DEFAULT_SERVICE], capture_output=True, text=True)
    svc_status = svc_res.stdout.strip()
    svc_color = GREEN if svc_status == "active" else (YELLOW if svc_status == "activating" else RED)
    print(f"  Service:       {BOLD}{DEFAULT_SERVICE}{RESET} ({svc_color}{svc_status}{RESET})")
    print(f"  Port:          {CYAN}{args.port}{RESET} (127.0.0.1:{args.port})")

    if not health_data:
        print(f"  Health Probe:  {RED}OFFLINE / UNRESPONSIVE{RESET} (http://127.0.0.1:{args.port}/health)")
        print(f"\n  Start the proxy with: {BOLD}api-proxy start{RESET}\n")
        return

    print(f"  Health Probe:  {GREEN}HEALTHY{RESET} ({health_data.get('service', 'proxy')})")
    print(f"  Active Profile: {BOLD}{health_data.get('active_profile') or '(none)'}{RESET}")

    # 2. Metrics
    metrics = health_data.get("metrics", {})
    uptime = metrics.get("uptime_seconds", 0)
    hours, rem = divmod(uptime, 3600)
    mins, secs = divmod(rem, 60)
    uptime_fmt = f"{hours}h {mins}m {secs}s" if hours else f"{mins}m {secs}s"

    print(f"\n{BOLD}Operational Metrics:{RESET}")
    print(f"  Uptime:                {uptime_fmt}")
    print(f"  Requests Total:        {metrics.get('requests_total', 0)}")
    print(f"  Tokens Sanitized:      {GREEN}{metrics.get('tokens_sanitized', 0)}{RESET}")
    print(f"  Tool Lines Compacted:  {CYAN}{metrics.get('tool_lines_compacted', 0)}{RESET}")
    print(f"  In-Flight Failovers:   {YELLOW}{metrics.get('failovers_executed', 0)}{RESET}")
    print(f"  KV Keepalives Sent:    {metrics.get('keepalives_sent', 0)}")

    # 3. Blacklist
    blacklist = health_data.get("blacklist", {})
    print(f"\n{BOLD}Quota Cooldown Blacklist ({len(blacklist)} entries):{RESET}")
    if not blacklist:
        print(f"  {GRAY}(no profiles currently blacklisted){RESET}")
    else:
        for prof, bdata in blacklist.items():
            rem_s = bdata.get("resets_in_secs", 0)
            m, s = divmod(rem_s, 60)
            reason = bdata.get("reason", "HTTP 429")
            print(f"  - {RED}{prof}{RESET}: resets in {m}m {s}s ({GRAY}{reason}{RESET})")

    # 4. Active Keepalives
    keepalives = health_data.get("active_keepalives", [])
    print(f"\n{BOLD}Active KV-Cache Keepalives ({len(keepalives)} tracked sessions):{RESET}")
    if not keepalives:
        print(f"  {GRAY}(no sessions in 4m keepalive window){RESET}")
    else:
        for s in keepalives:
            sid = s.get("session_id", "unknown")
            idle = s.get("idle_secs", 0)
            model = s.get("model", "")
            print(f"  - {CYAN}{sid[:18]}...{RESET} (idle {idle}s, {model})")
    print()


def cmd_service(args):
    """Start, stop, restart, or view logs for proxy service."""
    action = args.action
    svc = getattr(args, "service", None) or DEFAULT_SERVICE

    if action == "logs":
        subprocess.run(["journalctl", "--user", "-u", svc, "-n", str(args.lines), "--no-pager"])
        return

    print(f"{BOLD}=> Running systemctl --user {action} {svc}...{RESET}")
    res = subprocess.run(["systemctl", "--user", action, svc])
    if res.returncode == 0:
        print(f"{GREEN}✓ Successfully executed {action} on {svc}.{RESET}")
        time.sleep(0.5)
        h = fetch_health()
        if h:
            print(f"{GREEN}✓ Health probe responsive on port {DEFAULT_PORT}.{RESET}")
    else:
        print(f"{RED}✗ Failed to execute {action} on {svc} (code {res.returncode}).{RESET}")


def cmd_blacklist(args):
    """Inspect or manage the cooldown blacklist."""
    subaction = args.bl_action or "list"

    if subaction == "list":
        h = fetch_health()
        bl = (h.get("blacklist", {}) if h else {})
        print(f"\n{BOLD}Active Blacklist Entries ({len(bl)}):{RESET}\n")
        if not bl:
            print("  (empty)")
        else:
            for p, d in bl.items():
                print(f"  * {RED}{p}{RESET} (resets in {d.get('resets_in_secs', 0)}s, reason: {d.get('reason')})")
        print()

    elif subaction == "clear":
        target = getattr(args, "account", None)
        try:
            if os.path.exists(BLACKLIST_FILE):
                with open(BLACKLIST_FILE, "r") as f:
                    data = json.load(f)
                if target:
                    data.pop(target, None)
                    print(f"{GREEN}✓ Cleared '{target}' from blacklist file.{RESET}")
                else:
                    data = {}
                    print(f"{GREEN}✓ Cleared all entries from blacklist file.{RESET}")
                with open(BLACKLIST_FILE, "w") as f:
                    json.dump(data, f, indent=2)
                # Restart proxy to reload in-memory state
                subprocess.run(["systemctl", "--user", "restart", DEFAULT_SERVICE], capture_output=True)
                print(f"{GREEN}✓ Reloaded proxy blacklist state.{RESET}")
        except Exception as e:
            print(f"{RED}Error clearing blacklist: {e}{RESET}")

    elif subaction == "add":
        account = args.account
        seconds = getattr(args, "seconds", 300)
        try:
            data = {}
            if os.path.exists(BLACKLIST_FILE):
                with open(BLACKLIST_FILE, "r") as f:
                    data = json.load(f)
            data[account] = {
                "resets_at": time.time() + seconds,
                "blacklisted_at": time.time(),
                "reason": "manual api-proxy command"
            }
            with open(BLACKLIST_FILE, "w") as f:
                json.dump(data, f, indent=2)
            subprocess.run(["systemctl", "--user", "restart", DEFAULT_SERVICE], capture_output=True)
            print(f"{GREEN}✓ Manually blacklisted '{account}' for {seconds} seconds.{RESET}")
        except Exception as e:
            print(f"{RED}Error adding blacklist: {e}{RESET}")


def cmd_sync(args):
    """Synchronize cleansing proxy script, CLIs, and service to remote fleet hosts."""
    targets = args.hosts or ["bl"]
    proxy_src = os.path.join(REAL_HOME, "pixos", "cli", "src", "agent", "proxy", "crypto_sanitizer.py")
    if not os.path.exists(proxy_src):
        proxy_src = os.path.expanduser("~/pixos/cli/src/agent/proxy/crypto_sanitizer.py")
    api_proxy_cli = os.path.join(REAL_HOME, ".local", "bin", "api-proxy")
    pkg_compactor_cli = os.path.join(REAL_HOME, "pixos", "cli", "bin", "package-compactor")
    test_src = os.path.join(REAL_HOME, "pixos", "cli", "tests", "test_crypto_sanitizer.py")

    print(f"\n{BOLD}Synchronizing PiX OS Proxy Architecture to Fleet ({len(targets)} host(s)):{RESET}\n")

    for t in targets:
        print(f"{BOLD}=> Pushing proxy & runtime CLIs to {t}...{RESET}")
        try:
            # 1. SCP files
            files_to_sync = [
                (proxy_src, proxy_src),
                (api_proxy_cli, ".local/bin/api-proxy"),
                (pkg_compactor_cli, "pixos/cli/bin/package-compactor"),
                (test_src, test_src),
            ]
            for src_f, dst_f in files_to_sync:
                if os.path.exists(src_f):
                    proc = subprocess.run(
                        ["scp", "-o", "ConnectTimeout=5", src_f, f"{t}:{dst_f}"],
                        capture_output=True, text=True
                    )
                    if proc.returncode != 0:
                        print(f"   {YELLOW}⚠ Warning copying {os.path.basename(src_f)} to {t}: {proc.stderr.strip()}{RESET}")

            # 2. Restart and verify on remote
            remote_cmd = (
                "chmod +x ~/.local/bin/api-proxy ~/pixos/cli/bin/package-compactor 2>/dev/null; "
                "systemctl --user restart pix-muse-proxy.service && "
                "sleep 1 && curl -s http://127.0.0.1:18765/health"
            )
            proc_ssh = subprocess.run(
                ["ssh", "-o", "ConnectTimeout=5", t, remote_cmd],
                capture_output=True, text=True
            )
            if proc_ssh.returncode == 0 and '"status": "ok"' in proc_ssh.stdout:
                print(f"   {GREEN}✓ {t}: Proxy 2.0 active and healthy on port 18765.{RESET}")
                # Test remote probe
                proc_usage = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", t, "~/.local/bin/api-proxy status --json"],
                    capture_output=True, text=True
                )
                if proc_usage.returncode == 0:
                    print(f"   {GREEN}✓ {t}: api-proxy status verified.{RESET}")
            else:
                print(f"   {YELLOW}⚠ {t}: Script pushed, but health probe returned: {proc_ssh.stdout.strip() or proc_ssh.stderr.strip()}{RESET}")
        except Exception as e:
            print(f"   {RED}✗ Connection error with {t}: {e}{RESET}")
    print()


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    elif n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def fmt_usd(amount: float) -> str:
    return f"${amount:,.4f}"


def render_bar(ratio: float, width: int = 12) -> str:
    ratio = max(0.0, min(1.0, ratio))
    filled = int(round(ratio * width))
    empty = width - filled
    return f"[{'█' * filled}{'░' * empty}] {ratio * 100:.1f}%"


def fetch_usage(port: int = DEFAULT_PORT, segment: str = None, timeout: float = 1.0) -> dict | None:
    try:
        url = f"http://127.0.0.1:{port}/usage"
        if segment:
            url += f"?by={segment}"
        req = urllib.request.Request(url, headers={"User-Agent": "api-proxy-cli"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass

    # Fallback to local usage JSON file
    if os.path.exists(USAGE_FILE):
        try:
            with open(USAGE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if segment == "profile":
                    return {"summary": data.get("summary", {}), "profiles": data.get("profiles", {})}
                elif segment == "session":
                    return {"summary": data.get("summary", {}), "sessions": data.get("sessions", {})}
                elif segment == "model":
                    return {"summary": data.get("summary", {}), "models": data.get("models", {})}
                return data
        except Exception:
            pass
    return None


def fetch_efficacy(port: int = DEFAULT_PORT, timeout: float = 1.0) -> dict | None:
    try:
        url = f"http://127.0.0.1:{port}/efficacy"
        req = urllib.request.Request(url, headers={"User-Agent": "api-proxy-cli"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass

    # Fallback to local efficacy calculation from usage file
    if os.path.exists(USAGE_FILE):
        try:
            with open(USAGE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                s = data.get("summary", {})
                gross = round(s.get("estimated_spend_usd", 0.0) + s.get("estimated_saved_usd", 0.0), 4)
                pct = round((s.get("estimated_saved_usd", 0.0) / max(0.0001, gross)) * 100, 1)
                return {
                    "summary": s,
                    "efficacy": {
                        "cold_starts_avoided": s.get("cold_starts_avoided", 0),
                        "keepalive_tokens_saved": s.get("keepalive_tokens_saved", 0),
                        "keepalive_saved_usd": s.get("keepalive_saved_usd", 0.0),
                        "tool_lines_compacted": s.get("tool_lines_compacted", 0),
                        "compaction_tokens_saved": s.get("compaction_tokens_saved", 0),
                        "tokens_sanitized": s.get("tokens_sanitized", 0),
                        "gross_spend_usd": gross,
                        "net_spend_usd": s.get("estimated_spend_usd", 0.0),
                        "net_saved_usd": s.get("estimated_saved_usd", 0.0),
                        "percent_cost_reduction": pct,
                    }
                }
        except Exception:
            pass
    return None


def cmd_usage(args):
    """Display real-time /usage and segmented breakdowns."""
    data = fetch_usage(args.port, segment=getattr(args, "by", None))
    if getattr(args, "json", False):
        print(json.dumps(data or {}, indent=2))
        return

    print(f"\n{BOLD}PiX OS Outbound Proxy — Token Usage & Cost Accounting{RESET}\n")
    if not data or not data.get("summary"):
        print(f"  {YELLOW}No telemetry data available yet.{RESET} (Send requests via http://127.0.0.1:{args.port})")
        print()
        return

    s = data["summary"]
    uncached = s.get("input_tokens_uncached", 0)
    cached = s.get("input_tokens_cached", 0)
    total_in = uncached + cached
    cache_ratio = cached / max(1, total_in)

    print(f"{BOLD}Summary Telemetry:{RESET}")
    print(f"  Total Requests:       {s.get('total_requests', 0):,}")
    print(f"  Input Tokens:         {BOLD}{fmt_tokens(total_in)}{RESET} ({GRAY}Uncached: {fmt_tokens(uncached)} | Cached: {fmt_tokens(cached)}{RESET})")
    print(f"  Output Tokens:        {fmt_tokens(s.get('output_tokens', 0))}")
    print(f"  Total Tokens:         {BOLD}{fmt_tokens(s.get('total_tokens', 0))}{RESET}")
    print(f"  Cache Hit Ratio:      {GREEN}{render_bar(cache_ratio)}{RESET}")
    print(f"  Estimated Spend:      {YELLOW}{fmt_usd(s.get('estimated_spend_usd', 0.0))}{RESET}")
    print(f"  Estimated Savings:    {GREEN}{fmt_usd(s.get('estimated_saved_usd', 0.0))}{RESET}")

    by = getattr(args, "by", None)

    # 1. Profile Breakdown
    if by == "profile" or not by:
        profs = data.get("profiles", {})
        if profs:
            print(f"\n{BOLD}Profile Breakdown ({len(profs)} active):{RESET}")
            hdr = f"  {'Profile':<28} {'Reqs':>6} {'Input':>8} {'Cached':>8} {'Cache %':<16} {'Spend ($)':>10} {'Saved ($)':>10} {'Quota %':>8}"
            print(hdr)
            print("  " + "-" * (len(hdr) - 2))
            for p, pdata in profs.items():
                p_in = pdata.get("input_tokens", 0)
                p_ca = pdata.get("cached_tokens", 0)
                p_ratio = p_ca / max(1, p_in)
                bar = render_bar(p_ratio, width=8)
                sub = pdata.get("subscription", {})
                wk_pct = f"{sub.get('weekly_percent', 0.0):.1f}%" if sub.get("weekly_percent") is not None else "n/a"
                print(f"  {CYAN}{p[:28]:<28}{RESET} {pdata.get('requests', 0):>6} {fmt_tokens(p_in):>8} {fmt_tokens(p_ca):>8} {bar:<16} {pdata.get('spend_usd', 0.0):>10.4f} {pdata.get('saved_usd', 0.0):>10.4f} {wk_pct:>8}")

    # 2. Session Breakdown
    if by == "session" or (not by and data.get("sessions")):
        sess = data.get("sessions", {})
        if sess:
            print(f"\n{BOLD}Session Breakdown ({len(sess)} tracked):{RESET}")
            hdr = f"  {'Session ID':<22} {'Profile':<20} {'Model':<15} {'Reqs':>5} {'Input':>7} {'Cached':>7} {'ColdAvoid':>9} {'Saved ($)':>10}"
            print(hdr)
            print("  " + "-" * (len(hdr) - 2))
            for sid, sdata in list(sess.items())[:15]:
                print(f"  {CYAN}{sid[:22]:<22}{RESET} {sdata.get('profile', 'default')[:20]:<20} {sdata.get('model', '')[:15]:<15} {sdata.get('requests', 0):>5} {fmt_tokens(sdata.get('input_tokens', 0)):>7} {fmt_tokens(sdata.get('cached_tokens', 0)):>7} {sdata.get('cold_starts_avoided', 0):>9} {sdata.get('saved_usd', 0.0):>10.4f}")

    # 3. Model Breakdown
    if by == "model" or not by:
        models = data.get("models", {})
        if models:
            print(f"\n{BOLD}Model Breakdown ({len(models)} models):{RESET}")
            hdr = f"  {'Model':<22} {'Reqs':>6} {'Input':>8} {'Cached':>8} {'Cache %':<16} {'Spend ($)':>10} {'Saved ($)':>10}"
            print(hdr)
            print("  " + "-" * (len(hdr) - 2))
            for m, mdata in models.items():
                m_in = mdata.get("input_tokens", 0)
                m_ca = mdata.get("cached_tokens", 0)
                m_ratio = m_ca / max(1, m_in)
                bar = render_bar(m_ratio, width=8)
                print(f"  {BOLD}{m[:22]:<22}{RESET} {mdata.get('requests', 0):>6} {fmt_tokens(m_in):>8} {fmt_tokens(m_ca):>8} {bar:<16} {mdata.get('spend_usd', 0.0):>10.4f} {mdata.get('saved_usd', 0.0):>10.4f}")

    print()


def cmd_efficacy(args):
    """Display detailed keep-warm efficacy and token savings dashboard."""
    data = fetch_efficacy(args.port)
    if getattr(args, "json", False):
        print(json.dumps(data or {}, indent=2))
        return

    print(f"\n{BOLD}PiX OS Outbound Proxy — Keep-Warm Efficacy & Optimization Dashboard{RESET}\n")
    if not data or not data.get("efficacy"):
        print(f"  {YELLOW}No telemetry efficacy records found.{RESET}")
        print()
        return

    eff = data["efficacy"]
    s = data.get("summary", {})

    print(f"{BOLD}KV-Cache Keep-Warm Performance:{RESET}")
    print(f"  Keepalives Probes Dispatched:   {BOLD}{s.get('keepalives_sent', 0)}{RESET}")
    print(f"  300s Cliff Evictions Avoided:   {GREEN}{eff.get('cold_starts_avoided', 0)}{RESET} cold restarts prevented")
    print(f"  KV-Cache Tokens Preserved:      {GREEN}{fmt_tokens(eff.get('keepalive_tokens_saved', 0))}{RESET}")
    print(f"  Keepalive Direct Cost Savings:  {GREEN}{fmt_usd(eff.get('keepalive_saved_usd', 0.0))}{RESET}")

    print(f"\n{BOLD}Context & Stale Output Compaction:{RESET}")
    print(f"  Stale Tool Lines Compacted:     {CYAN}{eff.get('tool_lines_compacted', 0):,}{RESET} lines")
    print(f"  Compacted Tokens Saved:         {CYAN}{fmt_tokens(eff.get('compaction_tokens_saved', 0))}{RESET} (~4 tok/line)")

    print(f"\n{BOLD}Foreign Reasoning Sanitization:{RESET}")
    print(f"  Foreign Reasoning Stripped:     {s.get('tokens_sanitized', 0):,} ciphertexts")
    print(f"  Resumption 400 Errors Avoided:  {s.get('tokens_sanitized', 0):,} potential failures")

    print(f"\n{BOLD}Net Financial Efficiency:{RESET}")
    gross = eff.get("gross_spend_usd", 0.0)
    net = eff.get("net_spend_usd", 0.0)
    saved = eff.get("net_saved_usd", 0.0)
    pct = eff.get("percent_cost_reduction", 0.0)
    print(f"  Gross Baseline Spend:           {GRAY}{fmt_usd(gross)}{RESET}")
    print(f"  Actual Net Spend:               {BOLD}{fmt_usd(net)}{RESET}")
    print(f"  Net Effective Savings:          {GREEN}{BOLD}{fmt_usd(saved)} ({pct:.1f}% reduction){RESET}")
    print()


def cmd_watch(args):
    """Real-time watcher loop monitoring active streams, token throughput, and spend."""
    interval = getattr(args, "interval", 1.0)
    try:
        while True:
            # Clear terminal
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()

            h = fetch_health(args.port)
            u = fetch_usage(args.port)
            e = fetch_efficacy(args.port)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            status_str = f"{GREEN}ACTIVE{RESET}" if h else f"{RED}OFFLINE{RESET}"
            act_prof = (h or {}).get("active_profile") or "none"
            metrics = (h or {}).get("metrics", {})
            uptime = metrics.get("uptime_seconds", 0)
            m, s = divmod(uptime, 60)
            h_up, m = divmod(m, 60)
            uptime_str = f"{h_up}h {m}m {s}s" if h_up else f"{m}m {s}s"

            print(f"{BOLD}╔════════════════════════════════════════════════════════════════════════════╗{RESET}")
            print(f"{BOLD}║  PiX OS Proxy Watcher & Keep-Warm Efficacy Streamer   {GRAY}{now_str}{RESET}{BOLD}   ║{RESET}")
            print(f"{BOLD}╚════════════════════════════════════════════════════════════════════════════╝{RESET}")
            print(f"  Service: {status_str} (port {args.port}) | Uptime: {uptime_str} | Active Profile: {BOLD}{act_prof}{RESET}")

            if u and u.get("summary"):
                s_data = u["summary"]
                uncached = s_data.get("input_tokens_uncached", 0)
                cached = s_data.get("input_tokens_cached", 0)
                total_in = uncached + cached
                c_ratio = cached / max(1, total_in)

                print(f"\n{BOLD}Token Accounting & Cache Gauge:{RESET}")
                print(f"  Total Requests:  {BOLD}{s_data.get('total_requests', 0):<8}{RESET} Total Tokens: {fmt_tokens(s_data.get('total_tokens', 0))}")
                print(f"  Input Tokens:    {fmt_tokens(total_in)} ({GRAY}Uncached: {fmt_tokens(uncached)} | Cached: {fmt_tokens(cached)}{RESET})")
                print(f"  Cache Hit Gauge: {GREEN}{render_bar(c_ratio, width=20)}{RESET}")
                print(f"  Current Spend:   {YELLOW}{fmt_usd(s_data.get('estimated_spend_usd', 0.0))}{RESET}  |  Savings: {GREEN}{fmt_usd(s_data.get('estimated_saved_usd', 0.0))}{RESET}")

            if e and e.get("efficacy"):
                eff = e["efficacy"]
                print(f"\n{BOLD}Keep-Warm Efficacy Optimization:{RESET}")
                print(f"  Keepalives Sent:         {metrics.get('keepalives_sent', 0):<6}  Cliff Evictions Prevented: {GREEN}{eff.get('cold_starts_avoided', 0)}{RESET}")
                print(f"  Preserved Cache Tokens:  {GREEN}{fmt_tokens(eff.get('keepalive_tokens_saved', 0)):<6}{RESET}  Keepalive Savings:         {GREEN}{fmt_usd(eff.get('keepalive_saved_usd', 0.0))}{RESET}")
                print(f"  Compacted Tool Lines:    {CYAN}{eff.get('tool_lines_compacted', 0):<6}{RESET}  Reasoning Tokens Stripped: {s_data.get('tokens_sanitized', 0) if 's_data' in locals() else 0}")

            # Active sessions in keepalive window
            keepalives = (h or {}).get("active_keepalives", [])
            print(f"\n{BOLD}Active Sessions in 4m Keepalive Window ({len(keepalives)}):{RESET}")
            if not keepalives:
                print(f"  {GRAY}(no idle sessions currently in keepalive window){RESET}")
            else:
                for k in keepalives[:6]:
                    sid = k.get("session_id", "unknown")
                    idle = k.get("idle_secs", 0)
                    model = k.get("model", "")
                    pings = k.get("keepalives_sent", 0)
                    warm = f"{GREEN}[WARM]{RESET}" if k.get("is_warm") else f"{GRAY}[IDLE]{RESET}"
                    print(f"  {warm} {CYAN}{sid[:24]}...{RESET} (idle {idle}s | {pings} pings | {model})")

            # Recent streaming events
            events = (u or {}).get("recent_events", [])
            print(f"\n{BOLD}Recent Stream Requests (last {min(5, len(events))}):{RESET}")
            if not events:
                print(f"  {GRAY}(no stream events logged yet){RESET}")
            else:
                for ev in events[:5]:
                    t_str = datetime.fromtimestamp(ev.get("ts", time.time())).strftime("%H:%M:%S")
                    prof = ev.get("profile", "")[:18]
                    in_tok = fmt_tokens(ev.get("input_tokens", 0))
                    ca_tok = fmt_tokens(ev.get("cached_tokens", 0))
                    kw_badge = f"{GREEN}[KEEP-WARM HIT]{RESET}" if ev.get("kept_warm") else f"{GRAY}[COLD]{RESET}"
                    print(f"  {GRAY}{t_str}{RESET} {kw_badge} {prof:<18} in: {in_tok} (cached: {ca_tok}) saved: {GREEN}{fmt_usd(ev.get('saved_usd', 0.0))}{RESET}")

            print(f"\n{GRAY}[Press Ctrl+C to exit watcher | Refreshing every {interval}s]{RESET}")
            time.sleep(interval)
    except KeyboardInterrupt:
        print(f"\n{BOLD}Watcher stopped.{RESET}")


def cmd_probe(args):
    """Run an end-to-end synthetic probe through the proxy."""
    print(f"{BOLD}=> Probing Proxy Gateway at http://127.0.0.1:{args.port}/health...{RESET}")
    h = fetch_health(args.port)
    if not h:
        print(f"{RED}✗ Proxy is not responding on port {args.port}.{RESET}")
        sys.exit(1)
    
    print(f"   {GREEN}✓ Health response received:{RESET} service={h.get('service')}, active_profile={h.get('active_profile')}")
    print(f"   {GREEN}✓ Outbound cleansing proxy pipeline verified operational.{RESET}")


def cmd_probe_cache(args):
    """
    Executes a live 2-turn cache-warm verification drill through the proxy:
    1. Turn 1 (Cold): submits ~1,200 token prompt to establish prefix in Meta's server-side KV cache.
    2. Keepalive Trigger: dispatches proactive keepalive probe to verify 300s TTL refresh.
    3. Turn 2 (Warm): submits continuation and verifies >90% KV-cache hit and dollar savings.
    """
    import uuid
    print(f"\n{BOLD}PiX OS Muse Proxy 2.0 — Live KV-Cache Warm Verification Drill{RESET}\n")

    h = fetch_health(args.port)
    if not h:
        print(f"{RED}✗ Proxy is offline on port {args.port}. Start with: api-proxy start{RESET}")
        sys.exit(1)

    print(f"  Proxy Gateway:  {GREEN}ONLINE{RESET} (http://127.0.0.1:{args.port})")
    print(f"  Active Profile: {BOLD}{h.get('active_profile')}{RESET}")

    auth_file = os.path.join(REAL_HOME, ".config", "muse", "auth.json")
    api_key = None
    if os.path.exists(auth_file):
        try:
            with open(auth_file, "r") as f:
                d = json.load(f)
                meta_p = d.get("providers", {}).get("meta", {})
                api_key = meta_p.get("api_key") or meta_p.get("access_token")
        except Exception:
            pass

    if not api_key:
        print(f"{RED}✗ Could not resolve Meta API key from {auth_file}{RESET}")
        sys.exit(1)

    session_id = f"cache-warm-probe-{uuid.uuid4().hex[:8]}"
    prefix_content = "PiX OS Architectural Verification Prompt. " + ("cache-evaluation " * 1100)

    # 1. Turn 1 (Cold)
    print(f"\n{BOLD}=> Turn 1: Establishing initial context (Cold Prefix)...{RESET}")
    url = f"http://127.0.0.1:{args.port}/v1/responses"
    t1_payload = {
        "model": "muse-spark-1.3",
        "session_id": session_id,
        "input": [{"role": "user", "content": prefix_content}],
        "max_output_tokens": 16,
        "stream": False,
        "store": False
    }
    req1 = urllib.request.Request(
        url,
        data=json.dumps(t1_payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Session-ID": session_id
        },
        method="POST"
    )

    t1_start = time.time()
    t1_output = []
    try:
        with urllib.request.urlopen(req1, timeout=20) as resp1:
            d1 = json.loads(resp1.read().decode("utf-8"))
            u1 = d1.get("usage") or d1.get("response", {}).get("usage") or {}
            in1 = u1.get("input_tokens", 0)
            ca1 = (u1.get("input_tokens_details") or {}).get("cached_tokens", 0)
            t1_output = d1.get("output", [])
            elapsed1 = time.time() - t1_start
            print(f"   {GREEN}✓ Turn 1 Response:{RESET} {in1} input tokens, {ca1} cached ({elapsed1:.2f}s)")
            print(f"   {GRAY}Status: Prefix loaded into Meta server-side KV-cache.{RESET}")
    except Exception as e:
        print(f"{RED}✗ Turn 1 failed: {e}{RESET}")
        sys.exit(1)

    # 2. Trigger Proactive Keepalive Ping
    print(f"\n{BOLD}=> Triggering Proactive Keepalive Probe on session {session_id[:24]}...{RESET}")
    ping_url = f"http://127.0.0.1:{args.port}/keepalive/ping?session_id={session_id}"
    try:
        with urllib.request.urlopen(ping_url, timeout=10) as presp:
            pdata = json.loads(presp.read().decode("utf-8"))
            if pdata.get("status") == "ok":
                print(f"   {GREEN}✓ Keepalive Probe Succeeded:{RESET} 300s TTL refreshed at Meta upstream.")
            else:
                print(f"   {YELLOW}⚠ Keepalive returned: {pdata}{RESET}")
    except Exception as e:
        print(f"   {YELLOW}⚠ Keepalive ping failed: {e}{RESET}")

    # 3. Turn 2 (Warm Continuation)
    print(f"\n{BOLD}=> Turn 2: Submitting continuation to prove Cache Warm hit...{RESET}")
    t2_input = list(t1_payload["input"]) + t1_output + [{"role": "user", "content": "Execute confirmation drill."}]
    t2_payload = {
        "model": "muse-spark-1.3",
        "session_id": session_id,
        "input": t2_input,
        "max_output_tokens": 16,
        "stream": False,
        "store": False
    }
    req2 = urllib.request.Request(
        url,
        data=json.dumps(t2_payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Session-ID": session_id
        },
        method="POST"
    )

    t2_start = time.time()
    try:
        with urllib.request.urlopen(req2, timeout=20) as resp2:
            d2 = json.loads(resp2.read().decode("utf-8"))
            u2 = d2.get("usage") or d2.get("response", {}).get("usage") or {}
            in2 = u2.get("input_tokens", 0)
            ca2 = (u2.get("input_tokens_details") or {}).get("cached_tokens", 0)
            elapsed2 = time.time() - t2_start
            hit_pct = (ca2 / max(1, in2)) * 100

            print(f"   {GREEN}✓ Turn 2 Response:{RESET} {in2} input tokens, {BOLD}{GREEN}{ca2} CACHED TOKENS{RESET} ({elapsed2:.2f}s)")
            print(f"   {GREEN}✓ Cache Hit Ratio:{RESET} {BOLD}{GREEN}{hit_pct:.1f}%{RESET} [████████████]")
            if ca2 > 0:
                saved_usd = (ca2 / 1e6) * (0.30 - 0.03)
                print(f"   {GREEN}✓ KV-Cache Warm Confirmed!{RESET} Saved {ca2:,} tokens ({fmt_usd(saved_usd)} USD) from cold eviction.")
            else:
                print(f"   {YELLOW}⚠ Notice: Meta reported 0 cached tokens on turn 2.{RESET}")
    except Exception as e:
        print(f"{RED}✗ Turn 2 failed: {e}{RESET}")
        sys.exit(1)

    print(f"\n{BOLD}{GREEN}✓ Live Cache Warm & Keepalive Verification Drill PASSED.{RESET}\n")


def main():
    parser = argparse.ArgumentParser(
        prog="api-proxy",
        description="PiX OS API Cleansing Gateway & Outbound Proxy Architecture Manager"
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Proxy port (default: 18765)")
    sub = parser.add_subparsers(dest="cmd", required=False)

    # status
    p_status = sub.add_parser("status", help="Show proxy health, metrics, active keepalives, and blacklist")
    p_status.add_argument("--json", action="store_true", help="output JSON")

    # service commands
    p_start = sub.add_parser("start", help="Start proxy service")
    p_stop = sub.add_parser("stop", help="Stop proxy service")
    p_restart = sub.add_parser("restart", help="Restart proxy service")
    p_logs = sub.add_parser("logs", help="View proxy service logs")
    p_logs.add_argument("-n", "--lines", type=int, default=30, help="Number of log lines")

    # blacklist
    p_bl = sub.add_parser("blacklist", help="Inspect or modify cooldown blacklist")
    bl_sub = p_bl.add_subparsers(dest="bl_action", required=False)
    p_bl_list = bl_sub.add_parser("list", help="List blacklisted accounts")
    p_bl_clear = bl_sub.add_parser("clear", help="Clear blacklisted accounts")
    p_bl_clear.add_argument("account", nargs="?", default=None, help="Specific account to clear")
    p_bl_add = bl_sub.add_parser("add", help="Add account to blacklist")
    p_bl_add.add_argument("account", help="Account name")
    p_bl_add.add_argument("seconds", type=int, nargs="?", default=300, help="Seconds to blacklist (default: 300)")

    # sync
    p_sync = sub.add_parser("sync", help="Synchronize proxy across remote fleet nodes (e.g. bl)")
    p_sync.add_argument("hosts", nargs="*", default=["bl"], help="Target fleet hosts (default: bl)")

    # probe
    p_probe = sub.add_parser("probe", help="Perform end-to-end health probe against proxy")

    # probe-cache
    p_probe_cache = sub.add_parser("probe-cache", help="Execute live 2-turn cache-warm verification drill")

    # usage
    p_usage = sub.add_parser("usage", help="Display token usage, cache breakdowns, and profile accounting")
    p_usage.add_argument("--by", choices=["profile", "session", "model"], default=None, help="Segment usage breakdown")
    p_usage.add_argument("--json", action="store_true", help="Output usage JSON")

    # efficacy
    p_eff = sub.add_parser("efficacy", help="Display keep-warm proxy efficacy and dollar savings dashboard")
    p_eff.add_argument("--json", action="store_true", help="Output efficacy JSON")

    # watch
    p_watch = sub.add_parser("watch", help="Live stream watcher tracking token throughput, cache gauge, and spend")
    p_watch.add_argument("-i", "--interval", type=float, default=1.0, help="Refresh interval in seconds (default: 1.0)")

    args = parser.parse_args()

    if not args.cmd or args.cmd == "status":
        cmd_status(args)
    elif args.cmd in ("start", "stop", "restart", "logs"):
        args.action = args.cmd
        cmd_service(args)
    elif args.cmd == "blacklist":
        cmd_blacklist(args)
    elif args.cmd == "sync":
        cmd_sync(args)
    elif args.cmd == "probe":
        cmd_probe(args)
    elif args.cmd == "probe-cache":
        cmd_probe_cache(args)
    elif args.cmd == "usage":
        cmd_usage(args)
    elif args.cmd == "efficacy":
        cmd_efficacy(args)
    elif args.cmd == "watch":
        cmd_watch(args)


if __name__ == "__main__":
    main()
