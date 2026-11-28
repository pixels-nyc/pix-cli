#!/usr/bin/env python3
"""
muse_wrapper.py - Conversation-bound auth wrapper for Meta Muse (muse / muse-code).
Guarantees that resumed sessions strictly run with their bound account credentials
via an isolated XDG_CONFIG_HOME sandbox, preventing credential mismatch crashes.
"""

import sys
import os
import re
import glob
import time
import json
import shutil
import tempfile
import threading
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Dict, Any, Tuple, List, Optional

try:
    from agent.harnesses.base import BaseHarness
except ImportError:
    try:
        from base import BaseHarness
    except ImportError:
        BaseHarness = object

# Ensure in-tree cli/src is on sys.path
_cli_src = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _cli_src not in sys.path:
    sys.path.insert(0, _cli_src)

REAL_LAUNCHER = shutil.which("muse-upstream") or os.path.expanduser("~/.local/bin/muse-upstream")
REAL_HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
CONFIG_DIR = os.path.join(REAL_HOME, ".config", "muse")
ACCOUNTS_DIR = os.path.join(CONFIG_DIR, "accounts")
SESSION_PROFILES = os.path.join(CONFIG_DIR, "session_profiles.json")
ACTIVE_PROFILE_FILE = os.path.join(CONFIG_DIR, "active_profile")
ACTIVE_AUTH_FILE = os.path.join(CONFIG_DIR, "auth.json")
SWITCH_HISTORY_FILE = os.path.join(CONFIG_DIR, "switch_history.jsonl")
SESSIONS_DATA_DIR = os.path.join(REAL_HOME, ".local", "share", "muse", "sessions")
PIX_KEYS_FILE = os.path.join(REAL_HOME, ".config", "pix", "keys.json")
PROXY_PORT = int(os.environ.get("PIX_MUSE_PROXY_PORT", 18765))
PROXY_URL = f"http://127.0.0.1:{PROXY_PORT}/v1"
PROXY_HEALTH_URL = f"http://127.0.0.1:{PROXY_PORT}/health"

def ensure_crypto_proxy(timeout: float = 1.5) -> bool:
    """Ensure PiX OS Muse crypto proxy is active and healthy."""
    try:
        req = urllib.request.Request(PROXY_HEALTH_URL)
        with urllib.request.urlopen(req, timeout=0.4) as resp:
            if resp.status == 200:
                return True
    except Exception:
        pass

    # Attempt to start via systemd user unit
    try:
        res = subprocess.run(["systemctl", "--user", "start", "pixos-provider-proxy.service"], capture_output=True, timeout=1.5)
        if res.returncode != 0:
            subprocess.run(["systemctl", "--user", "start", "pix-muse-proxy.service"], capture_output=True, timeout=1.5)
    except Exception:
        pass

    # Quick poll
    start = time.time()
    while time.time() - start < timeout:
        try:
            req = urllib.request.Request(PROXY_HEALTH_URL)
            with urllib.request.urlopen(req, timeout=0.4) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)

    # Fallback to direct script spawn
    try:
        script_path = os.path.join(_cli_src, "agent", "proxy", "crypto_sanitizer.py")
        if not os.path.exists(script_path):
            script_path = os.path.join(REAL_HOME, "system-configuration", "scripts", "muse_crypto_proxy.py")
        if os.path.exists(script_path):
            subprocess.Popen([sys.executable, script_path, "--port", str(PROXY_PORT)], start_new_session=True)
            time.sleep(0.3)
            req = urllib.request.Request(PROXY_HEALTH_URL)
            with urllib.request.urlopen(req, timeout=0.8) as resp:
                if resp.status == 200:
                    return True
    except Exception:
        pass

    return False


# Subcommands whose argv position accepts --base-url. Upstream muse rejects
# root options placed before a subcommand, so the proxy flag must follow the
# subcommand word — and only subcommands that declare --base-url get it.
# Verified: `exec` declares it; `resume` accepts root options on either side;
# every other subcommand (skills, mcp, config, ...) rejects it outright.
PROXY_SUBCOMMANDS = frozenset({"exec", "resume"})


def build_launch_args(filtered_args, proxy_active=True):
    """Assemble the upstream argv, injecting the crypto-proxy base URL.

    Returns [REAL_LAUNCHER, ...] with `--base-url PROXY_URL` inserted only
    when the proxy is active, the caller supplied no --base-url of its own,
    and the invocation is a bare prompt/TUI or a PROXY_SUBCOMMANDS member.
    Subcommands that reject --base-url pass through untouched so the wrapper
    never turns a working invocation into a parse error.
    """
    args = list(filtered_args)
    wants_proxy = (
        proxy_active
        and not any(a.startswith("--base-url") for a in args)
    )
    if wants_proxy:
        if not args:
            args = ["--base-url", PROXY_URL]
        elif args[0] in PROXY_SUBCOMMANDS:
            args = [args[0], "--base-url", PROXY_URL] + args[1:]
        elif not args[0].startswith("-"):
            # Unknown subcommand: upstream would reject --base-url, skip it.
            pass
        else:
            # Bare prompt / TUI options: global position is valid.
            args = ["--base-url", PROXY_URL] + args
    return [REAL_LAUNCHER] + args


def get_active_profile():
    if os.path.exists(ACTIVE_PROFILE_FILE):
        try:
            with open(ACTIVE_PROFILE_FILE, "r") as f:
                p = f.read().strip()
                if p:
                    return p
        except Exception:
            pass
    # Fallback to checking accounts
    if os.path.exists(ACCOUNTS_DIR):
        profiles = [d for d in os.listdir(ACCOUNTS_DIR) if os.path.isdir(os.path.join(ACCOUNTS_DIR, d))]
        if "def" in profiles:
            return "def"
        if profiles:
            return sorted(profiles)[0]
    return "def"

def load_session_profiles():
    if os.path.exists(SESSION_PROFILES):
        try:
            with open(SESSION_PROFILES, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def get_session_profile(session_id):
    mappings = load_session_profiles()
    return mappings.get(session_id)

def save_session_profiles(data):
    try:
        os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
        tmp = SESSION_PROFILES + ".tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        with open(os.open(tmp, flags, 0o600), "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, SESSION_PROFILES)
    except Exception:
        pass

def find_most_recent_session():
    if not os.path.exists(SESSIONS_DATA_DIR):
        return None
    latest_time = 0
    latest_id = None
    # Look for session.jsonl files
    pattern = os.path.join(SESSIONS_DATA_DIR, "*", "*", "*", "*", "session.jsonl")
    for sfile in glob.glob(pattern):
        try:
            mtime = os.path.getmtime(sfile)
            if mtime > latest_time:
                latest_time = mtime
                # Directory name is the session id
                sess_dir = os.path.dirname(sfile)
                latest_id = os.path.basename(sess_dir)
        except Exception:
            continue
    return latest_id

def resolve_session_ref(ref):
    if not ref or ref == "--last":
        return find_most_recent_session()
    
    # Exact UUID match
    uuid_pattern = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    if re.match(uuid_pattern, ref, re.IGNORECASE):
        return ref.lower()

    # Prefix match or directory search
    if os.path.exists(SESSIONS_DATA_DIR):
        candidates = []
        for sdir in glob.glob(os.path.join(SESSIONS_DATA_DIR, "*", "*", "*", f"*{ref}*")):
            if os.path.isdir(sdir):
                candidates.append((os.path.getmtime(sdir), os.path.basename(sdir)))
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][1]

    return ref

def heuristic_resolve_profile(session_id):
    if not os.path.exists(SESSIONS_DATA_DIR):
        return None

    # Search for session.jsonl
    target_pattern = os.path.join(SESSIONS_DATA_DIR, "*", "*", "*", session_id, "session.jsonl")
    matched = glob.glob(target_pattern)
    if not matched:
        return None

    session_file = matched[0]
    first_epoch = None
    try:
        with open(session_file, "r") as f:
            for line in f:
                d = json.loads(line)
                rec_at = d.get("recorded_at")
                if rec_at:
                    first_epoch = rec_at / 1e6
                    break
    except Exception:
        pass

    if not first_epoch:
        return None

    # Check switch history
    if os.path.exists(SWITCH_HISTORY_FILE):
        switches = []
        try:
            with open(SWITCH_HISTORY_FILE, "r") as f:
                for line in f:
                    if line.strip():
                        switches.append(json.loads(line))
            switches.sort(key=lambda s: s.get("epoch", 0))
            candidate = None
            for s in switches:
                if s.get("epoch", 0) <= first_epoch:
                    candidate = s.get("profile")
                else:
                    break
            if candidate:
                return candidate
        except Exception:
            pass

    return None

def find_session_id_from_proc(pid):
    fd_dir = f"/proc/{pid}/fd"
    if not os.path.exists(fd_dir):
        return None
    try:
        for fd in os.listdir(fd_dir):
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
                m = re.search(r'/muse/sessions/\d{4}/\d{2}/\d{2}/([0-9a-f-]{36})', target)
                if m:
                    return m.group(1).lower()
            except Exception:
                continue
    except Exception:
        pass
    return None

def file_sha256(path):
    import hashlib
    if not os.path.exists(path):
        return None
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None

def load_profile_auth_data(profile_name):
    profile_auth_path = os.path.join(ACCOUNTS_DIR, profile_name, "auth.json")
    if not os.path.exists(profile_auth_path):
        if os.path.exists(ACTIVE_AUTH_FILE):
            profile_auth_path = ACTIVE_AUTH_FILE
        else:
            profile_auth_path = None

    auth_data = {}
    if profile_auth_path and os.path.exists(profile_auth_path):
        try:
            with open(profile_auth_path, "r") as f:
                auth_data = json.load(f)
        except Exception:
            auth_data = {}

    if not auth_data.get("providers"):
        if os.path.exists(PIX_KEYS_FILE):
            try:
                with open(PIX_KEYS_FILE, "r") as f:
                    pix_keys = json.load(f)
                meta_entry = (
                    pix_keys.get("accounts", {}).get(profile_name, {}).get("meta")
                    or pix_keys.get("accounts", {}).get("user@example.com", {}).get("meta")
                    or pix_keys.get("accounts", {}).get("def", {}).get("meta")
                    or pix_keys.get("_auth_backup", {}).get("meta")
                )
                if meta_entry:
                    mkey = meta_entry.get("key", "")
                    if mkey.strip().startswith("{"):
                        auth_data = json.loads(mkey)
                    else:
                        auth_data = {
                            "schema_version": 1,
                            "providers": {
                                "meta": {
                                    "mechanism": "api_key",
                                    "obtained_via": "api_key",
                                    "api_base_url": "https://api.meta.ai/v1",
                                    "api_key": mkey.strip(),
                                    "user_email": profile_name if "@" in profile_name else "user@example.com"
                                }
                            }
                        }
            except Exception:
                pass
    return auth_data

def link_sandbox_trust(config_dir, sandbox_muse_dir, orphan_pattern="/tmp/muse-session-*/muse/trust.json"):
    """Point the sandbox at one durable shared trust.json.

    The binary writes trust.json on each "trust and continue" decision. Left
    alone, that file lands inside the throwaway XDG_CONFIG_HOME sandbox and
    the user is re-prompted on every launch. This merges decisions stranded
    in orphaned sandboxes (the real config may never have had trust.json)
    into the real config, then symlinks the sandbox at it. Best-effort:
    trust must never block a launch.
    """
    real_trust_file = os.path.join(config_dir, "trust.json")
    sandbox_trust_file = os.path.join(sandbox_muse_dir, "trust.json")
    try:
        real_projects = {}
        if os.path.exists(real_trust_file):
            try:
                with open(real_trust_file, "r") as f:
                    real_projects = json.load(f).get("projects", {})
            except Exception:
                pass
        merged_projects = dict(real_projects)
        for orphan in glob.glob(orphan_pattern):
            if orphan == sandbox_trust_file or os.path.islink(orphan):
                continue
            try:
                with open(orphan, "r") as f:
                    merged_projects.update(json.load(f).get("projects", {}))
            except Exception:
                continue
        if merged_projects and merged_projects != real_projects:
            os.makedirs(config_dir, mode=0o700, exist_ok=True)
            tmp = real_trust_file + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump({"schema_version": 1, "projects": merged_projects}, f, indent=2)
            os.replace(tmp, real_trust_file)
        if os.path.lexists(sandbox_trust_file) and not os.path.islink(sandbox_trust_file):
            os.unlink(sandbox_trust_file)
        if os.path.exists(real_trust_file) and not os.path.lexists(sandbox_trust_file):
            os.symlink(real_trust_file, sandbox_trust_file)
    except Exception:
        pass


def preflight_ownership_guard():
    """Refuse to run as root; warn about muse state files not owned by the current user."""
    if os.geteuid() == 0 and not os.environ.get("MUSE_ALLOW_ROOT"):
        print(
            "\033[1;31mmuse: refusing to run as root.\033[0m Running muse via sudo creates "
            "root-owned files in ~/.config/muse and ~/.local/share/muse that break later "
            "launches (e.g. trust.json 'Permission denied'). Run it as your normal user, "
            "or set MUSE_ALLOW_ROOT=1 to override.",
            file=sys.stderr,
        )
        sys.exit(1)
    uid = os.geteuid()
    bad = []
    for root_dir in (CONFIG_DIR, os.path.join(REAL_HOME, ".local", "share", "muse")):
        if not os.path.isdir(root_dir):
            continue
        try:
            entries = [root_dir] + [os.path.join(root_dir, n) for n in os.listdir(root_dir)]
        except OSError:
            continue
        for p in entries:
            try:
                if os.lstat(p).st_uid != uid:
                    bad.append(p)
            except OSError:
                pass
    if bad:
        print("\033[1;33mmuse: warning: files not owned by you (likely from a past sudo run):\033[0m", file=sys.stderr)
        for p in bad[:10]:
            print(f"  {p}", file=sys.stderr)
        if len(bad) > 10:
            print(f"  ... and {len(bad) - 10} more", file=sys.stderr)
        print(
            "Fix: sudo chown -R $USER:$USER ~/.config/muse ~/.local/share/muse\n"
            "  (or move the files aside: mv <file> <file>.root-bak)",
            file=sys.stderr,
        )


def preflight_worktree_notice():
    """Non-blocking notice when launched bare against the root checkout.

    `agent spawn` provisions an isolated wt/ tree per worker; a raw `muse`
    launch in the root repo edits the shared checkout directly. Nudge the
    user once per process without breaking execution or auth flows.
    """
    if os.environ.get("MUSE_NO_WORKTREE_NOTICE"):
        return
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return
    if proc.returncode != 0:
        return
    top = os.path.realpath(proc.stdout.strip() or "")
    if not top:
        return
    # Inside an isolated tree (wt/<slug> or any worktree path) stay silent.
    parts = top.replace(os.sep, os.sep).split(os.sep)
    if "wt" in parts or ".muse" in parts or "worktrees" in parts:
        return
    print(
        "Notice: muse running against root repo. "
        "Use 'agent spawn' to isolate changes in a dedicated worktree.",
        file=sys.stderr,
    )


MUSE_NON_TUI_SUBCOMMANDS = (
    "auth", "login", "logout", "config", "export", "trace", "model-profile",
    "skills", "voice", "plugins", "sandbox", "schema", "serve",
    "session-message", "mcp", "init", "exec",
)


def main():
    raw_args = sys.argv[1:]

    # Stage 1 (tmux): wrap bare interactive terminal launches on dedicated `muse` socket
    # before worktree notice, quota gate, and XDG sandbox fork so everything survives detach.
    try:
        from agent.harnesses.tmux_wrapper import (
            maybe_wrap_tmux,
            check_pix_usage_nonblocking,
            record_harness_spawn,
            record_harness_stop,
        )
        raw_args = maybe_wrap_tmux(
            "muse",
            sys.argv[0],
            raw_args,
            provider="meta",
            skip_subcommands=MUSE_NON_TUI_SUBCOMMANDS,
            home=REAL_HOME,
        )
    except Exception:
        check_pix_usage_nonblocking = None
        record_harness_spawn = None
        record_harness_stop = None

    preflight_ownership_guard()
    preflight_worktree_notice()

    # Direct auth CLI interception (switch, use, list, status, login, set --oauth)
    if raw_args and (raw_args[0] == "auth" or raw_args[0] == "login"):
        subcmd = "login" if raw_args[0] == "login" else (raw_args[1] if len(raw_args) > 1 else None)
        if subcmd in ("switch", "use"):
            target = raw_args[2] if len(raw_args) > 2 else None
            if not target:
                if os.path.exists(ACCOUNTS_DIR):
                    profiles = [d for d in sorted(os.listdir(ACCOUNTS_DIR)) if os.path.isdir(os.path.join(ACCOUNTS_DIR, d))]
                    print("Usage: muse auth switch <profile>")
                    print(f"Available profiles: {', '.join(profiles)}")
                else:
                    print("No profiles found in ~/.config/muse/accounts/")
                sys.exit(1)
            prof_dir = os.path.join(ACCOUNTS_DIR, target)
            prof_auth = os.path.join(prof_dir, "auth.json")
            if not os.path.exists(prof_auth):
                found_key = None
                if os.path.exists(PIX_KEYS_FILE):
                    try:
                        with open(PIX_KEYS_FILE, "r") as f:
                            pkeys = json.load(f)
                        found_key = pkeys.get("accounts", {}).get(target, {}).get("meta", {}).get("key")
                    except Exception:
                        pass
                if found_key:
                    os.makedirs(prof_dir, mode=0o700, exist_ok=True)
                    if found_key.strip().startswith("{"):
                        with open(prof_auth, "w") as f:
                            f.write(found_key)
                    else:
                        with open(prof_auth, "w") as f:
                            json.dump({
                                "schema_version": 1,
                                "providers": {
                                    "meta": {
                                        "mechanism": "api_key",
                                        "obtained_via": "api_key",
                                        "api_base_url": "https://api.meta.ai/v1",
                                        "api_key": found_key.strip(),
                                        "user_email": target if "@" in target else ""
                                    }
                                }
                            }, f, indent=2)
                else:
                    print(f"Error: Profile '{target}' not found in {ACCOUNTS_DIR}", file=sys.stderr)
                    sys.exit(1)

            try:
                os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
                shutil.copy2(prof_auth, ACTIVE_AUTH_FILE)
                os.chmod(ACTIVE_AUTH_FILE, 0o600)
                with open(ACTIVE_PROFILE_FILE, "w") as f:
                    f.write(target + "\n")
                current_symlink = os.path.join(CONFIG_DIR, "current")
                if os.path.islink(current_symlink) or os.path.exists(current_symlink):
                    os.unlink(current_symlink)
                os.symlink(prof_dir, current_symlink)
                with open(SWITCH_HISTORY_FILE, "a") as f:
                    f.write(json.dumps({
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "epoch": time.time(),
                        "profile": target
                    }) + "\n")
                if os.path.exists(PIX_KEYS_FILE):
                    try:
                        with open(PIX_KEYS_FILE, "r") as f:
                            pkeys = json.load(f)
                        pkeys.setdefault("active", {})["meta"] = target
                        with open(PIX_KEYS_FILE, "w") as f:
                            json.dump(pkeys, f, indent=2)
                    except Exception:
                        pass
                print(f"\033[32m✓ Switched active Muse profile to '{target}'.\033[0m")
                sys.exit(0)
            except Exception as e:
                print(f"Error switching profile: {e}", file=sys.stderr)
                sys.exit(1)

        elif subcmd in ("rebind", "rebind-all"):
            target = raw_args[2] if len(raw_args) > 2 else get_active_profile()
            mappings = load_session_profiles()
            old_counts = 0
            for sid in mappings:
                if mappings[sid] != target:
                    mappings[sid] = target
                    old_counts += 1
            save_session_profiles(mappings)
            print(f"\033[32m✓ Re-bound {old_counts} session(s) in session_profiles.json to '{target}'.\033[0m")
            sys.exit(0)

        elif subcmd in ("list", "status"):
            act = get_active_profile()
            print(f"Active Muse profile: {act}")
            if os.path.exists(ACCOUNTS_DIR):
                profiles = [d for d in sorted(os.listdir(ACCOUNTS_DIR)) if os.path.isdir(os.path.join(ACCOUNTS_DIR, d))]
                print("Enrolled profiles:")
                for p in profiles:
                    marker = "* " if p == act else "  "
                    p_auth = os.path.join(ACCOUNTS_DIR, p, "auth.json")
                    info = ""
                    if os.path.exists(p_auth):
                        try:
                            with open(p_auth) as f:
                                d = json.load(f)
                            mp = d.get("providers", {}).get("meta", {})
                            mech = mp.get("mechanism", "api_key")
                            uemail = mp.get("user_email") or mp.get("user_full_name") or ""
                            info = f" [{mech}] {uemail}"
                        except Exception:
                            pass
                    print(f"  {marker}{p}{info}")
            sys.exit(0)

        elif subcmd == "login" or (subcmd == "set" and any(a in raw_args for a in ("--oauth", "-o"))):
            target = None
            if raw_args[0] == "auth" and len(raw_args) > 2 and not raw_args[2].startswith("-"):
                target = raw_args[2]
            elif raw_args[0] == "login" and len(raw_args) > 1 and not raw_args[1].startswith("-"):
                target = raw_args[1]
            if not target:
                target = get_active_profile()

            pix_bin = shutil.which("pix") or os.path.expanduser("~/pixos/cli/bin/pix")
            if os.path.exists(pix_bin):
                cmd = [pix_bin, "muse", "auth", target, "--oauth"]
                if any(a in raw_args for a in ("--fresh", "--clean")):
                    cmd.append("--fresh")
                res = subprocess.run(cmd)
                sys.exit(res.returncode)

            try:
                env = os.environ.copy()
                env.pop("META_API_KEY", None)
                env.pop("MUSE_API_KEY", None)
                res = subprocess.run([REAL_LAUNCHER, "login"], env=env)
                if res.returncode == 0:
                    act = target or get_active_profile()
                    if os.path.exists(ACTIVE_AUTH_FILE):
                        prof_dir = os.path.join(ACCOUNTS_DIR, act)
                        os.makedirs(prof_dir, mode=0o700, exist_ok=True)
                        shutil.copy2(ACTIVE_AUTH_FILE, os.path.join(prof_dir, "auth.json"))
                    print(f"\033[32m✓ Successfully logged in with OAuth for profile '{act}'.\033[0m")
                sys.exit(res.returncode)
            except Exception as e:
                print(f"Error during OAuth login: {e}", file=sys.stderr)
                sys.exit(1)

    filtered_args = []
    explicit_profile = os.environ.get("MUSE_PROFILE")
    resume_mode = False
    resume_target = None

    # Parse arguments
    i = 0
    while i < len(raw_args):
        arg = raw_args[i]
        if arg.startswith("--profile="):
            explicit_profile = arg.split("=", 1)[1]
        elif arg == "--profile" and i + 1 < len(raw_args):
            explicit_profile = raw_args[i + 1]
            i += 1
        elif arg == "resume":
            resume_mode = True
            filtered_args.append(arg)
            if i + 1 < len(raw_args):
                next_arg = raw_args[i + 1]
                if next_arg == "--last":
                    resume_target = "--last"
                    filtered_args.append(next_arg)
                    i += 1
                elif not next_arg.startswith("-"):
                    resume_target = next_arg
                    filtered_args.append(next_arg)
                    i += 1
        elif arg.startswith("--conversation="):
            resume_mode = True
            resume_target = arg.split("=", 1)[1]
            filtered_args.extend(["resume", resume_target])
        elif arg in ("--conversation", "-c") and i + 1 < len(raw_args):
            resume_mode = True
            resume_target = raw_args[i + 1]
            filtered_args.extend(["resume", resume_target])
            i += 1
        elif arg in ("--prompt", "-p") and i + 1 < len(raw_args):
            filtered_args.append(raw_args[i + 1])
            i += 1
        elif arg == "--no-cgroup":
            os.environ["PIXOS_NO_CGROUP"] = "1"
        else:
            filtered_args.append(arg)
        i += 1

    def expand_slash_commands(text: str) -> str:
        """Expand /grill, /grill-me, /plan, /goal into instructions for muse."""
        if not isinstance(text, str):
            return text
        if text.startswith("/grill-me") or text.startswith("/grill"):
            grill_block = (
                "<GRILL_ME>\n"
                "The user has requested that you interview them about every aspect of their task until you've reached a shared understanding. "
                "Walk down each branch of the design tree, resolving dependencies between decisions one-by-one. "
                "For each question, provide your recommended answer.\n"
                "Guidelines:\n"
                "- Ask the questions one at a time.\n"
                "- If a question can be answered by exploring the codebase, explore the codebase instead.\n"
                "- Present clear multiple-choice options or specific targeted questions to resolve design decisions.\n"
                "</GRILL_ME>\n"
            )
            rest = re.sub(r"^/grill(-me)?\s*", "", text)
            return f"{grill_block}\n{rest}" if rest else grill_block
        elif text.startswith("/plan"):
            plan_block = (
                "<PLAN>\n"
                "Create a detailed, step-by-step implementation and verification plan before executing code modifications.\n"
                "</PLAN>\n"
            )
            rest = re.sub(r"^/plan\s*", "", text)
            return f"{plan_block}\n{rest}" if rest else plan_block
        elif text.startswith("/skills"):
            skills_block = (
                "<SKILLS>\n"
                "Inspect and leverage the on-demand skills system (~/.agents/skills/ and active Hat skills) to guide execution.\n"
                "</SKILLS>\n"
            )
            rest = re.sub(r"^/skills\s*", "", text)
            return f"{skills_block}\n{rest}" if rest else skills_block
        elif text.startswith("/mcp"):
            mcp_block = (
                "<MCP>\n"
                "Utilize the configured Model Context Protocol (MCP) servers and tools mounted by your active Hat.\n"
                "</MCP>\n"
            )
            rest = re.sub(r"^/mcp\s*", "", text)
            return f"{mcp_block}\n{rest}" if rest else mcp_block
        return text

    filtered_args = [expand_slash_commands(a) for a in filtered_args]

    # Normalize argument ordering: options must precede positional prompts
    KNOWN_SUBCOMMANDS = {
        "resume", "exec", "config", "export", "trace", "model-profile",
        "skills", "voice", "plugins", "sandbox", "schema", "serve",
        "session-message", "mcp", "auth", "login", "logout", "init"
    }
    if not (filtered_args and filtered_args[0] in KNOWN_SUBCOMMANDS):
        # Interactive TUI mode: muse [OPTIONS] [PROMPT]
        tui_opts = []
        tui_pos = []
        idx = 0
        while idx < len(filtered_args):
            arg = filtered_args[idx]
            if arg.startswith("-"):
                tui_opts.append(arg)
                if arg in ("-w", "--workspace", "--model", "-m", "-c", "--config", "--preset", "--provider",
                           "--reasoning-effort", "--effort", "--base-url", "--image", "--worktree-base",
                           "--worktree-existing", "--approval-mode", "--permission-profile", "--approval-judge",
                           "--echo-delay-ms", "--sandbox-network", "-f", "--file") and idx + 1 < len(filtered_args):
                    idx += 1
                    tui_opts.append(filtered_args[idx])
            else:
                tui_pos.append(arg)
            idx += 1

        filtered_args = list(tui_opts)
        if tui_pos:
            filtered_args.append("\n\n".join(tui_pos))

    # Determine session ID and profile
    session_id = None
    target_profile = explicit_profile

    if resume_mode:
        resolved_id = resolve_session_ref(resume_target)
        if resolved_id:
            session_id = resolved_id
            mappings = load_session_profiles()
            if explicit_profile:
                target_profile = explicit_profile
                mappings[session_id] = explicit_profile
                save_session_profiles(mappings)
            elif session_id in mappings:
                target_profile = mappings[session_id]
            else:
                heuristic = heuristic_resolve_profile(session_id)
                if heuristic:
                    target_profile = heuristic
                    mappings[session_id] = heuristic
                    save_session_profiles(mappings)
                else:
                    target_profile = get_active_profile()
                    print(
                        f"[muse] Notice: Resuming untracked session {session_id}; using active profile '{target_profile}'",
                        file=sys.stderr
                    )
                    mappings[session_id] = target_profile
                    save_session_profiles(mappings)

    if not target_profile:
        target_profile = get_active_profile()

    # Pre-flight Quota Gate: check if target profile is already exhausted
    try:
        try:
            from agent.proxy import quota_monitor as muse_quota
        except ImportError:
            sys.path.append(os.path.join(REAL_HOME, "system-configuration", "scripts"))
            import muse_quota
        is_exh, wk_pct, win_pct = muse_quota.check_quota_exhausted(target_profile)
        if is_exh:
            candidate = muse_quota.get_candidate_profile(current_profile=target_profile)
            if candidate:
                print(
                    f"\033[1;33m[Auto-Failover] Pre-flight: Profile '{target_profile}' quota exhausted ({wk_pct}% wk, {win_pct}% now). "
                    f"Auto-switching session to '{candidate}' with available quota.\033[0m",
                    file=sys.stderr
                )
                if session_id:
                    mappings = load_session_profiles()
                    mappings[session_id] = candidate
                    save_session_profiles(mappings)
                target_profile = candidate
            else:
                print(
                    f"\033[1;31m[Auto-Failover] All configured Muse accounts are currently exhausted!\033[0m",
                    file=sys.stderr
                )
                print(muse_quota.format_quota_table(), file=sys.stderr)
                if sys.stdin.isatty():
                    try:
                        ans = input("\nWould you like to sign into a new account with chrome-box Smart Open? [Y/n] ").strip().lower()
                        if ans in ("", "y", "yes"):
                            pix_bin = shutil.which("pix") or os.path.expanduser("~/pixos/cli/bin/pix")
                            subprocess.run([pix_bin, "muse", "auth", "--oauth", "--fresh"])
                            target_profile = get_active_profile()
                    except (EOFError, KeyboardInterrupt):
                        sys.exit(1)
                else:
                    sys.exit(1)
    except Exception:
        pass

    # Setup isolated temporary XDG_CONFIG_HOME sandbox
    sandbox_dir = tempfile.mkdtemp(prefix=f"muse-session-{os.getpid()}-")
    sandbox_muse_dir = os.path.join(sandbox_dir, "muse")
    os.makedirs(sandbox_muse_dir, mode=0o700, exist_ok=True)
    sandbox_auth_file = os.path.join(sandbox_muse_dir, "auth.json")

    # Symlink all config items except auth.json
    if os.path.exists(CONFIG_DIR):
        for item in os.listdir(CONFIG_DIR):
            if item == "auth.json":
                continue
            src = os.path.join(CONFIG_DIR, item)
            dst = os.path.join(sandbox_muse_dir, item)
            try:
                if os.path.isdir(src):
                    os.symlink(src, dst, target_is_directory=True)
                else:
                    os.symlink(src, dst)
            except Exception:
                pass

    # Durable workspace trust: the sandbox sees a shared trust.json so a
    # "trust and continue" decision survives this launch.
    REAL_TRUST_FILE = os.path.join(CONFIG_DIR, "trust.json")
    sandbox_trust_file = os.path.join(sandbox_muse_dir, "trust.json")
    link_sandbox_trust(CONFIG_DIR, sandbox_muse_dir)

    # Fork background monitor daemon for dual-sync and new session detection
    child_pid = os.fork()
    if child_pid == 0:
        os.setpgid(0, 0)
        parent_pid = os.getppid()

        def sync_tokens_back():
            if not os.path.exists(sandbox_auth_file):
                return
            target_store = os.path.join(ACCOUNTS_DIR, target_profile, "auth.json")
            try:
                os.makedirs(os.path.dirname(target_store), mode=0o700, exist_ok=True)
                shutil.copy2(sandbox_auth_file, target_store)
                os.chmod(target_store, 0o600)
            except Exception:
                pass
            if target_profile == get_active_profile():
                try:
                    shutil.copy2(sandbox_auth_file, ACTIVE_AUTH_FILE)
                    os.chmod(ACTIVE_AUTH_FILE, 0o600)
                except Exception:
                    pass

        def bg_session_detector():
            nonlocal session_id
            if session_id:
                return
            for _ in range(40):
                try:
                    os.kill(parent_pid, 0)
                except OSError:
                    break
                detected = find_session_id_from_proc(parent_pid)
                if detected:
                    session_id = detected
                    try:
                        m = load_session_profiles()
                        m[session_id] = target_profile
                        save_session_profiles(m)
                    except Exception:
                        pass
                    break
                time.sleep(0.5)

            if not session_id:
                recent = find_most_recent_session()
                if recent:
                    try:
                        m = load_session_profiles()
                        if recent not in m:
                            m[recent] = target_profile
                            save_session_profiles(m)
                    except Exception:
                        pass

        def sync_trust_back():
            # Trust is keyed by workspace path, so a merge (not a copy)
            # preserves decisions from concurrent sessions too.
            try:
                with open(sandbox_trust_file, "r") as f:
                    sandbox_projects = json.load(f).get("projects", {})
            except Exception:
                return
            if not sandbox_projects:
                return
            try:
                if os.path.exists(REAL_TRUST_FILE):
                    with open(REAL_TRUST_FILE, "r") as f:
                        real_projects = json.load(f).get("projects", {})
                else:
                    real_projects = {}
            except Exception:
                real_projects = {}
            merged = dict(real_projects)
            merged.update(sandbox_projects)
            if merged == real_projects:
                return
            try:
                os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
                tmp = REAL_TRUST_FILE + ".tmp"
                with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                    json.dump({"schema_version": 1, "projects": merged}, f, indent=2)
                os.replace(tmp, REAL_TRUST_FILE)
            except Exception:
                pass

        det_thread = threading.Thread(target=bg_session_detector)
        det_thread.daemon = True
        det_thread.start()

        last_hash = None
        last_trust_hash = None
        while True:
            try:
                os.kill(parent_pid, 0)
            except OSError:
                break
            time.sleep(1.0)
            curr_hash = file_sha256(sandbox_auth_file)
            if curr_hash and curr_hash != last_hash:
                sync_tokens_back()
                last_hash = curr_hash
            curr_trust_hash = file_sha256(sandbox_trust_file)
            if curr_trust_hash and curr_trust_hash != last_trust_hash:
                sync_trust_back()
                last_trust_hash = curr_trust_hash

        sync_tokens_back()
        sync_trust_back()
        shutil.rmtree(sandbox_dir, ignore_errors=True)
        os._exit(0)

    else:
        # Parent process: runs launcher with Reactive 429 Failover loop
        try:
            try:
                from agent.proxy import quota_monitor as muse_quota
            except ImportError:
                import muse_quota
            max_retries = max(len(muse_quota.list_profiles()), 2)
        except Exception:
            max_retries = 2

        retries = 0
        attempted_profiles = {target_profile}

        # Non-blocking cache-only /usage warning check (consistent across all harnesses)
        if check_pix_usage_nonblocking is not None:
            _usage_warn = check_pix_usage_nonblocking("muse", account=target_profile, home=REAL_HOME)
            if _usage_warn:
                print(_usage_warn, file=sys.stderr)

        _ledger_run_id = None
        if record_harness_spawn is not None:
            _sess_label = os.environ.get("TMUX_PANE") or f"muse-proc-{os.getpid()}"
            _ledger_run_id = record_harness_spawn(
                "muse",
                session=_sess_label,
                socket_name="muse" if os.environ.get("TMUX") else "raw",
                account=target_profile,
                provider="meta",
                conv_id=session_id,
            )
        _final_rc = 1

        try:
            while True:
                auth_data = load_profile_auth_data(target_profile)
                if auth_data:
                    try:
                        with open(sandbox_auth_file, "w") as f:
                            json.dump(auth_data, f, indent=2)
                        os.chmod(sandbox_auth_file, 0o600)
                    except Exception:
                        pass

                meta_prov = auth_data.get("providers", {}).get("meta", {})
                api_key = meta_prov.get("api_key")
                access_token = meta_prov.get("access_token")

                env = os.environ.copy()
                env["HOME"] = REAL_HOME
                env["REAL_HOME"] = REAL_HOME
                env["XDG_CONFIG_HOME"] = sandbox_dir
                env["MUSE_AUTH_PATH"] = sandbox_auth_file
                env["MUSE_ACTIVE_PROFILE"] = target_profile
                env.setdefault("PIX_RUN_BIN", "muse")
                env.setdefault("PIX_RUN_PROVIDER", "meta")
                if target_profile:
                    env["PIX_RUN_ACCOUNT"] = target_profile
                if session_id:
                    env["PIX_RUN_CONVERSATION"] = session_id
                is_oauth = (meta_prov.get("mechanism") == "oauth" or bool(access_token))
                if is_oauth:
                    env.pop("META_API_KEY", None)
                    env.pop("MUSE_API_KEY", None)
                elif api_key:
                    env["META_API_KEY"] = api_key
                    env["MUSE_API_KEY"] = api_key
                if access_token:
                    env["META_ACCESS_TOKEN"] = access_token

                sys.stdout.flush()
                sys.stderr.flush()
                proxy_active = ensure_crypto_proxy()
                exec_args = build_launch_args(filtered_args, proxy_active)
                try:
                    from cgroup.cgroup_manager import build_scoped_command
                    scoped_exec_args = build_scoped_command(exec_args, harness="muse")
                except Exception:
                    scoped_exec_args = exec_args
                res = subprocess.run(scoped_exec_args, env=env)
                _final_rc = res.returncode

                if res.returncode == 0 or retries >= max_retries:
                    sys.exit(res.returncode)

                # Check if non-zero exit was caused by quota exhaustion
                is_exh = False
                try:
                    try:
                        from agent.proxy import quota_monitor as muse_quota
                    except ImportError:
                        import muse_quota
                    is_exh, _, _ = muse_quota.check_quota_exhausted(target_profile, refresh=True)
                except Exception:
                    pass

                if not is_exh:
                    sys.exit(res.returncode)

                # Quota confirmed exhausted! Select failover candidate
                candidate = None
                try:
                    candidate = muse_quota.get_candidate_profile(current_profile=target_profile, exclude=attempted_profiles)
                except Exception:
                    pass

                if not candidate:
                    print(f"\n\033[1;31m[Auto-Failover] Quota exhausted on '{target_profile}', and no other profile with usage available.\033[0m", file=sys.stderr)
                    try:
                        print(muse_quota.format_quota_table(), file=sys.stderr)
                    except Exception:
                        pass
                    sys.exit(res.returncode)

                print(
                    f"\n\033[1;33m[Auto-Failover] Session hit quota on '{target_profile}'. Auto-switching to '{candidate}' and resuming...\033[0m\n",
                    file=sys.stderr
                )
                attempted_profiles.add(candidate)
                retries += 1

                if session_id:
                    m = load_session_profiles()
                    m[session_id] = candidate
                    save_session_profiles(m)
                    filtered_args = ["resume", session_id]

                target_profile = candidate

        except Exception as e:
            print(f"Error executing {REAL_LAUNCHER}: {e}", file=sys.stderr)
            sys.exit(1)
        finally:
            if record_harness_stop is not None:
                record_harness_stop(_ledger_run_id, _final_rc)
            shutil.rmtree(sandbox_dir, ignore_errors=True)


class MuseHarness(BaseHarness):
    name = "muse"
    provider = "meta"
    default_socket = "muse"
    interview_command = "/grill"

    def probe(self, account: Optional[str] = None) -> Tuple[bool, str]:
        if not os.path.exists(REAL_LAUNCHER):
            which_m = shutil.which("muse-upstream") or shutil.which("muse")
            if not which_m:
                return False, f"Upstream binary not found ({REAL_LAUNCHER})"

        prof = account or get_active_profile()
        if not prof:
            return False, "No active Muse profile configured"

        proxy_ok = ensure_crypto_proxy(timeout=0.8)
        if not proxy_ok:
            return False, f"PiX OS Muse proxy offline on port {PROXY_PORT}"

        return True, f"Muse harness ready (profile: {prof})"

    def doctor(self, fix: bool = False) -> Dict[str, Any]:
        fixes_applied = []
        checks = {}

        # 1. Binary & PATH
        bin_ok = os.path.exists(REAL_LAUNCHER) and os.access(REAL_LAUNCHER, os.X_OK)
        if bin_ok:
            checks["binary"] = {"status": "ok", "path": REAL_LAUNCHER}
        else:
            alt = shutil.which("muse-upstream") or shutil.which("muse")
            if alt:
                checks["binary"] = {"status": "ok", "path": alt, "note": "fallback from PATH"}
            else:
                checks["binary"] = {"status": "fail", "detail": f"Upstream binary missing at {REAL_LAUNCHER}"}

        # 2. Auth & Quota Headroom
        act_prof = get_active_profile()
        auth_status = "ok" if act_prof else "fail"
        auth_detail = f"Active profile: {act_prof}" if act_prof else "No active profile found in ~/.config/muse/active_profile"

        quota_headroom = None
        try:
            try:
                from agent.proxy import quota_monitor as muse_quota
            except ImportError:
                import muse_quota
            if act_prof:
                exh, weekly, win = muse_quota.check_quota_exhausted(act_prof, refresh=False)
                quota_headroom = f"Weekly: {weekly.get('used_percent', 0)}%, Window: {win.get('used_percent', 0)}%"
                if exh:
                    auth_status = "degraded"
                    auth_detail += f" (QUOTA EXHAUSTED: {quota_headroom})"
                else:
                    auth_detail += f" ({quota_headroom})"
        except Exception:
            pass

        checks["auth"] = {
            "status": auth_status,
            "account": act_prof,
            "detail": auth_detail
        }

        # 3. Tmux Socket & Live Panes
        sock_path = os.path.join(REAL_HOME, ".config", "tmux", "sockets", self.default_socket)
        sock_dir = os.path.dirname(sock_path)
        if not os.path.exists(sock_dir) and fix:
            os.makedirs(sock_dir, exist_ok=True)
            fixes_applied.append(f"Created socket directory {sock_dir}")

        panes_count = 0
        sock_status = "ok"
        sock_detail = "Socket available"
        if os.path.exists(sock_path):
            res = subprocess.run(
                ["tmux", "-S", sock_path, "list-sessions"],
                capture_output=True, text=True
            )
            if res.returncode == 0:
                lines = [l for l in res.stdout.splitlines() if l.strip()]
                panes_count = len(lines)
                sock_detail = f"{panes_count} active tmux session(s)"
            else:
                sock_status = "degraded"
                sock_detail = "Stale socket file detected"
                if fix:
                    try:
                        os.remove(sock_path)
                        fixes_applied.append(f"Removed stale socket file {sock_path}")
                        sock_status = "ok"
                        sock_detail = "Stale socket removed"
                    except Exception as e:
                        sock_detail = f"Failed to clean stale socket: {e}"

        checks["socket"] = {
            "status": sock_status,
            "socket_path": sock_path,
            "active_sessions": panes_count,
            "detail": sock_detail
        }

        # 4. Proxy Pipeline
        proxy_ok = ensure_crypto_proxy(timeout=0.8)
        if proxy_ok:
            checks["proxy"] = {"status": "ok", "detail": f"Proxy 2.0 active at http://127.0.0.1:{PROXY_PORT}"}
        else:
            checks["proxy"] = {"status": "fail", "detail": f"Proxy offline on port {PROXY_PORT}"}
            if fix:
                subprocess.run(["systemctl", "--user", "restart", "pix-muse-proxy.service"], capture_output=True)
                time.sleep(1)
                if ensure_crypto_proxy(timeout=1.0):
                    fixes_applied.append("Restarted pix-muse-proxy.service and restored connectivity")
                    checks["proxy"] = {"status": "ok", "detail": "Proxy restored via auto-fix", "repaired": True}

        # 5. Delivery Protocol
        checks["delivery"] = {
            "status": "ok",
            "interview_command": self.interview_command,
            "protocol": "split_paste_buffer"
        }

        has_fail = any(c.get("status") == "fail" for c in checks.values())
        has_degraded = any(c.get("status") == "degraded" for c in checks.values())
        overall = "failing" if has_fail else ("degraded" if has_degraded else "ok")

        return {
            "harness": self.name,
            "provider": self.provider,
            "overall_status": overall,
            "checks": checks,
            "fixes_applied": fixes_applied,
        }

    def build_launch_cmd(
        self,
        session_name: str,
        prompt: Optional[str] = None,
        account: Optional[str] = None,
        workdir: Optional[str] = None,
        auto: bool = False,
        hat: Optional[str] = None,
        **kwargs
    ) -> List[str]:
        pix_bin = shutil.which("pix") or os.path.join(REAL_HOME, ".local", "bin", "pix")
        cmd = [pix_bin, "run", self.name]
        if account:
            cmd.append(account)
        cmd.extend(["--name", session_name])
        if workdir:
            cmd.extend(["--dir", workdir])
        if auto:
            cmd.append("--auto")
        if hat:
            cmd.extend(["--hat", hat])
        if prompt:
            cmd.append("--")
            cmd.append(prompt)
        return cmd

    def deliver_keys(
        self,
        session: str,
        text: str,
        socket: Optional[str] = None,
        raw: bool = False
    ) -> bool:
        sock_name = socket or self.default_socket
        sock_path = os.path.join(REAL_HOME, ".config", "tmux", "sockets", sock_name)
        if not os.path.exists(sock_path):
            return False

        payload = text if raw else (text + "\n")
        res = subprocess.run(
            ["tmux", "-S", sock_path, "send-keys", "-t", session, payload],
            capture_output=True, text=True
        )
        return res.returncode == 0


if __name__ == "__main__":
    main()
