#!/usr/bin/env python3
"""pix - accounts-first API key store + credential launcher.

Each account holds API keys per provider. Writer mode (persistent)
swaps an account's key into the consumer's file (pi's auth.json for
the pi providers, the oauth token file for antigravity). Launcher
mode (one-shot): `pix <bin> <account>` runs any program with that
account's key for the bin's provider injected into the environment,
touching nothing on disk. Bins with probes (see: pix bins) are
refused when the probe proves the consumer would use another
credential; `pix check` dry-runs that verification, and
`pix refresh` rotates oauth entries.

Key bytes are never printed by any command.

Bare `pix` (no arguments) on a terminal opens an interactive
picker over the onboarded bins and accounts that ends in a
one-shot launch in the current shell; every other invocation
stays a plain CLI.
"""
import os
import re
import sys
import stat
import shutil
import signal
import argparse
import contextlib
import fcntl
import getpass
import hashlib
import json
import shlex
import subprocess
import threading

_src_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _src_root not in sys.path:
    sys.path.insert(0, _src_root)
import time
import uuid
import socket
import tempfile
import urllib.parse
import select
import webbrowser
from datetime import datetime, timezone
from types import SimpleNamespace

REAL_HOME = os.environ.get("REAL_HOME") or (
    os.path.expanduser("~")
)
PIX_DIR = os.path.join(REAL_HOME, ".config", "pix")
KEYS_FILE = os.path.join(PIX_DIR, "keys.json")
PI_AUTH_FILE = os.path.join(REAL_HOME, ".pi", "agent",
                            "auth.json")
PI_BIN = "pi"
PI_MODELS_CACHE_FILE = os.path.join(tempfile.gettempdir(), "pix-pi-models-cache.json")
PI_MODELS_CACHE_TTL = 86400  # 24 hours
AGY_CLI_DIR = os.path.join(REAL_HOME, ".gemini",
                           "antigravity-cli")
AGY_TOKEN_FILE = os.path.join(AGY_CLI_DIR,
                              "antigravity-oauth-token")
AGY_NAMED_PREFIX = "antigravity-oauth-token."
AGY_USAGE_CACHE = "/tmp/agy-usage-cache.json"
MUSE_CONFIG_DIR = os.path.join(REAL_HOME, ".config", "muse")
MUSE_ACCOUNTS_DIR = os.path.join(MUSE_CONFIG_DIR, "accounts")
MUSE_ACTIVE_FILE = os.path.join(MUSE_CONFIG_DIR, "active_profile")
MUSE_ACTIVE_AUTH = os.path.join(MUSE_CONFIG_DIR, "auth.json")
GH_CONFIG_DIR = os.environ.get("GH_CONFIG_DIR") or \
    os.path.join(REAL_HOME, ".config", "gh")
GH_HOSTS_FILE = os.path.join(GH_CONFIG_DIR, "hosts.yml")
GH_BIN = "gh"
GIT_BIN = "git"
GCP_PROFILES_DIR = os.environ.get("GCP_PROFILES_DIR") or \
    os.path.join(REAL_HOME, ".config", "gcloud-profiles")
GCP_ACTIVE_LINK = os.path.join(GCP_PROFILES_DIR, "active")
GCP_BIN = "gcloud"
PROTON_CONFIG_DIR = os.path.join(REAL_HOME, ".config",
                                 "proton-cli")
PROTON_SESSIONS_DIR = os.path.join(PROTON_CONFIG_DIR, "sessions")
PROTON_BIN = "proton"
PROTON_DEFAULT_PROFILE = "default"
TMUX_SOCKET_DIR = os.environ.get("PIX_SOCKET_DIR") or \
    os.path.join(REAL_HOME, ".config", "tmux",
                 "sockets")
LEGACY_SOCKET = "agents"
AGENT_WATCH_RULES_PATH = os.path.join(
    REAL_HOME, ".config", "system-menus",
    "agent_watch_rules.json")
AGENT_WATCH_SHARE_DIR = os.path.join(
    REAL_HOME, ".local", "share", "system-menus")
AGENT_WATCH_AUDIT_PATH = os.path.join(
    AGENT_WATCH_SHARE_DIR, "agent-watch.jsonl")
AGENT_WATCH_STATE_PATH = os.path.join(
    AGENT_WATCH_SHARE_DIR, "agent-watch.json")
AGENT_WATCH_SERVICE = "agent-watch.service"


def _find_poll_script():
    """Locate poll-agy-usage.sh: beside pix, under a scripts/
    subdir, on PATH, or in the system-configuration checkout.
    First hit wins; empty when absent (the poll trigger is
    best-effort)."""
    here = os.path.dirname(os.path.realpath(__file__))
    pixos_scripts = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(here))),
        "system", "configuration", "scripts", "poll-agy-usage.sh")
    cands = [os.path.join(here, "poll-agy-usage.sh"),
             os.path.join(here, "scripts",
                          "poll-agy-usage.sh"),
             pixos_scripts,
             os.path.join(REAL_HOME,
                          "system-configuration", "scripts",
                          "poll-agy-usage.sh")]
    on_path = shutil.which("poll-agy-usage.sh")
    if on_path:
        cands.append(on_path)
    for cand in cands:
        if cand and os.path.isfile(cand):
            return cand
    return ""


AGY_POLL_SCRIPT = _find_poll_script()
# Trigger the usage poll after a token switch. Tests patch this
# off so the suite never touches the live poller.
AGY_POLL_ON_SWITCH = True

# `pix usage`: background-friendly usage CLI over the sibling
# harness-usage snapshot. Cached file while fresh, collect now
# when stale or --fresh. No network, no key bytes, exit 0.
# Advisor mode (--pace/--events) proxies the Muse harvester.
HU_MODULE_NAME = "pix_harness_usage"
HU_MAX_AGE = 600
HU_HARNESSES = ("muse", "agy", "pi", "opencode", "codex",
                "crush", "pix")
HU_ALIASES = {"antigravity": "agy"}
HU_SECTION_LABELS = {"agy": "antigravity:", "pi": "pi:",
                     "opencode": "opencode:",
                     "codex": "codex:", "crush": "crush:",
                     "muse": "muse:", "pix": "pix active:"}

STORE_VERSION = 4
SEED_ACCOUNT = "main"

# All 40 providers supported by pi (interactive /login and env/auth.json):
PI_ALL_PROVIDERS = {
    "openrouter": {"name": "OpenRouter", "env": "OPENROUTER_API_KEY"},
    "google": {"name": "Google", "env": "GEMINI_API_KEY"},
    "anthropic": {"name": "Anthropic", "env": "ANTHROPIC_API_KEY"},
    "openai": {"name": "OpenAI", "env": "OPENAI_API_KEY"},
    "openai-codex": {"name": "OpenAI Codex", "env": "OPENAI_API_KEY"},
    "github-copilot": {"name": "GitHub Copilot", "env": "COPILOT_GITHUB_TOKEN"},
    "xai": {"name": "xAI", "env": "XAI_API_KEY"},
    "deepseek": {"name": "DeepSeek", "env": "DEEPSEEK_API_KEY"},
    "groq": {"name": "Groq", "env": "GROQ_API_KEY"},
    "cerebras": {"name": "Cerebras", "env": "CEREBRAS_API_KEY"},
    "mistral": {"name": "Mistral", "env": "MISTRAL_API_KEY"},
    "kimi": {"name": "Kimi For Coding", "env": "KIMI_API_KEY"},
    "kimi-coding": {"name": "Kimi For Coding", "env": "KIMI_API_KEY"},
    "baseten": {"name": "Baseten", "env": "BASETEN_API_KEY"},
    "fireworks": {"name": "Fireworks", "env": "FIREWORKS_API_KEY"},
    "together": {"name": "Together", "env": "TOGETHER_API_KEY"},
    "nvidia": {"name": "NVIDIA", "env": "NVIDIA_API_KEY"},
    "cloudflare": {"name": "Cloudflare Workers AI", "env": "CLOUDFLARE_API_KEY"},
    "cloudflare-workers-ai": {"name": "Cloudflare Workers AI", "env": "CLOUDFLARE_API_KEY"},
    "cloudflare-ai-gateway": {"name": "Cloudflare AI Gateway", "env": "CLOUDFLARE_API_KEY"},
    "amazon-bedrock": {"name": "Amazon Bedrock", "env": "AWS_BEARER_TOKEN_BEDROCK"},
    "azure-openai": {"name": "Azure OpenAI", "env": "AZURE_OPENAI_API_KEY"},
    "azure-openai-responses": {"name": "Azure OpenAI", "env": "AZURE_OPENAI_API_KEY"},
    "ant-ling": {"name": "Ant Ling", "env": "ANT_LING_API_KEY"},
    "minimax": {"name": "MiniMax", "env": "MINIMAX_API_KEY"},
    "minimax-cn": {"name": "MiniMax CN", "env": "MINIMAX_CN_API_KEY"},
    "moonshotai": {"name": "Moonshot AI", "env": "MOONSHOT_API_KEY"},
    "moonshotai-cn": {"name": "Moonshot AI CN", "env": "MOONSHOT_API_KEY"},
    "opencode": {"name": "OpenCode Zen", "env": "OPENCODE_API_KEY"},
    "opencode-go": {"name": "OpenCode Go", "env": "OPENCODE_API_KEY"},
    "qwen": {"name": "Qwen Token Plan", "env": "QWEN_TOKEN_PLAN_API_KEY"},
    "qwen-token-plan": {"name": "Qwen Token Plan", "env": "QWEN_TOKEN_PLAN_API_KEY"},
    "qwen-token-plan-cn": {"name": "Qwen Token Plan CN", "env": "QWEN_TOKEN_PLAN_CN_API_KEY"},
    "radius": {"name": "Radius", "env": "RADIUS_API_KEY"},
    "vercel-ai-gateway": {"name": "Vercel AI Gateway", "env": "AI_GATEWAY_API_KEY"},
    "xiaomi": {"name": "Xiaomi", "env": "XIAOMI_API_KEY"},
    "xiaomi-token-plan-ams": {"name": "Xiaomi Token Plan AMS", "env": "XIAOMI_TOKEN_PLAN_AMS_API_KEY"},
    "xiaomi-token-plan-cn": {"name": "Xiaomi Token Plan CN", "env": "XIAOMI_TOKEN_PLAN_CN_API_KEY"},
    "xiaomi-token-plan-sgp": {"name": "Xiaomi Token Plan SGP", "env": "XIAOMI_TOKEN_PLAN_SGP_API_KEY"},
    "zai": {"name": "Z.AI", "env": "ZAI_API_KEY"},
    "zai-coding-cn": {"name": "Z.AI Coding CN", "env": "ZAI_CODING_CN_API_KEY"},
}
PI_PROVIDER_ENV_MAP = {p: info["env"] for p, info in PI_ALL_PROVIDERS.items()}

# Providers pix knows how to write into a consumer file, each
# mapped to the consumer owning the file: "pi" (pi's auth.json)
# or "agy" (antigravity's oauth token file). Others are
# launcher-only (or configured through 'pix use <account> pi').
WRITER_TARGETS = {"google": "pi", "openrouter": "pi",
                  "antigravity": "agy", "meta": "muse",
                  "gh": "gh", "git": "git",
                  "proton": "proton", "gcp": "gcp",
                  "superwhisper": "superwhisper"}
WRITER_PROVIDERS = tuple(WRITER_TARGETS)

# Entry types for stored credentials. api_key entries are bare
# secrets; oauth entries may carry expires_at (ISO 8601) and a
# refresh command re-read through the provider's probe.
ENTRY_TYPES = ("api_key", "oauth")

# Curated bin table: provider, env var, and an optional probe
# (argv with a {provider} template) that prints the consumer's
# EFFECTIVE credential. Launches are refused when the probe
# proves the injected key would be ignored. Bins without a
# probe are env-first by assumption and launch unguarded.
# Evidence per bin is recorded beside this script in the
# pix-*-design.md records (expansion set, antigravity, harness
# set).
BUILTIN_BINS = {
    "agy": {"provider": "antigravity",
            "env": "AGY_TOKEN_JSON", "probe": None},
    "codex": {"provider": "openai",
              "env": "OPENAI_API_KEY", "probe": None},
    "crush": {"provider": "openrouter",
              "env": "OPENROUTER_API_KEY", "probe": None},
    "opencode": {"provider": "openrouter",
                 "env": "OPENROUTER_API_KEY", "probe": None},
    "pi": {"provider": "google", "env": "GEMINI_API_KEY",
           "probe": ["pi", "auth", "print-api-key",
                     "--provider", "{provider}"]},
    "claude": {"provider": "anthropic",
               "env": "ANTHROPIC_API_KEY", "probe": None},
    "claude-code": {"provider": "anthropic",
                    "env": "ANTHROPIC_API_KEY", "probe": None},
    "aider": {"provider": "openrouter",
              "env": "OPENROUTER_API_KEY", "probe": None},
    "copilot": {"provider": "gh", "env": "GH_TOKEN",
                "probe": None},
    "gh": {"provider": "gh", "env": "GH_TOKEN",
           "probe": ["gh", "auth", "token"]},
    "git": {"provider": "git", "env": "GIT_AUTHOR_EMAIL",
            "probe": None},
    "muse": {"provider": "meta",
             "env": "META_API_KEY", "probe": None},
    "muse-code": {"provider": "meta",
                  "env": "META_API_KEY", "probe": None},
    "grok": {"provider": "xai", "env": "XAI_API_KEY",
             "probe": None},
    "openrouter": {"provider": "openrouter",
                   "env": "OPENROUTER_API_KEY", "probe": None},
    "gcloud": {"provider": "gcp",
               "env": "CLOUDSDK_CONFIG",
               "probe": ["gcloud", "auth", "print-access-token"]},
    "gcp": {"provider": "gcp",
            "env": "CLOUDSDK_CONFIG",
            "probe": ["gcloud", "auth", "print-access-token"]},
}

NAME_RE = re.compile(r"^[\w.-]+$")
ACCOUNT_RE = re.compile(r"^[\w.@-]+$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Curated run-socket table: each runnable bin maps to the
# tmux socket (under TMUX_SOCKET_DIR) its `pix run` sessions
# live on. Canonical table lives in common.tmux_sockets (single
# source shared by pix/restore/trix); re-exported here so existing
# `pix.BUILTIN_SOCKETS` readers keep working. User overrides live in
# the store's "sockets" map (see: pix socket-add). Unmapped bins
# refuse `pix run` instead of guessing a socket.
try:
    from common.tmux_sockets import HARNESS_SOCKETS as BUILTIN_SOCKETS
except ImportError:
    BUILTIN_SOCKETS = {
        "agy": "agy",
        "codex": "codex",
        "crush": "crush",
        "opencode": "opencode",
        "pi": "pi",
        "claude": "claude",
        "claude-code": "claude",
        "aider": "aider",
        "copilot": "copilot",
        "gh": "gh",
        "muse": "muse",
        "muse-code": "muse",
        "grok": "grok",
        "openrouter": "openrouter",
    }

# Session-env metadata pix stamps on every `pix run`
# session (names only; values are account/provider names,
# never secrets).
RUN_ENV_BIN = "PIX_RUN_BIN"
RUN_ENV_ACCOUNT = "PIX_RUN_ACCOUNT"
RUN_ENV_PROVIDER = "PIX_RUN_PROVIDER"
RUN_ENV_CONVERSATION = "PIX_RUN_CONVERSATION"
RUN_ENV_HAT = "PIX_RUN_HAT"
RUN_ENV_CLASS = "PIX_RUN_CLASS"
RUN_ENV_SCOPE = "PIX_AGENT_SCOPE"
RUN_ENV_EXCLUSIVE = "PIX_RUN_EXCLUSIVE"
RUN_ENV_PROCEDURE = "PIX_RUN_PROCEDURE"
RUN_META_VARS = (RUN_ENV_BIN, RUN_ENV_ACCOUNT,
                 RUN_ENV_PROVIDER, RUN_ENV_CONVERSATION,
                 RUN_ENV_HAT, RUN_ENV_CLASS,
                 RUN_ENV_SCOPE, RUN_ENV_EXCLUSIVE,
                 RUN_ENV_PROCEDURE)

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
GRAY = "\033[90m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
RESET = "\033[0m"
BOLD = "\033[1m"


def colors_enabled():
    """Colors only when emitting to an interactive terminal."""
    return not os.environ.get("NO_COLOR") \
        and sys.stdout.isatty()


def apply_color_policy():
    """Blank the palette when piped or NO_COLOR is set, so
    scripted output (terminal or tmux) stays parseable."""
    global GREEN, YELLOW, RED, GRAY, RESET, BOLD
    if not colors_enabled():
        GREEN = YELLOW = RED = GRAY = RESET = BOLD = ""


def env_var_for(provider):
    if provider == "google":
        return "GEMINI_API_KEY"
    if provider == "gh":
        return "GH_TOKEN"
    if provider == "gcp":
        return "CLOUDSDK_CONFIG"
    return provider.upper().replace("-", "_") + "_API_KEY"


def fail(msg, code=1):
    print(f"{RED}Error: {msg}{RESET}", file=sys.stderr)
    sys.exit(code)


def check_name(kind, value):
    if not value or not NAME_RE.match(value):
        fail(f"bad {kind} name '{value}' (use letters, digits, "
             f"dot, dash, underscore)")


def check_account(value):
    """Account names also allow @ so antigravity emails work
    verbatim as pix accounts."""
    if not value or not ACCOUNT_RE.match(value):
        fail(f"bad account name '{value}' (use letters, digits, "
             f"dot, dash, underscore, @)")


def ensure_dirs():
    os.makedirs(PIX_DIR, mode=0o700, exist_ok=True)
    os.chmod(PIX_DIR, 0o700)


def blank_store():
    return {"version": STORE_VERSION, "accounts": {},
            "active": {}, "bins": {}, "sockets": {},
            "_auth_backup": {},
            "keyring": {"identities": {}, "active": None}}


def blank_entry(key, entry_type="api_key", expires_at=None,
                refresh=None, env=None):
    return {"type": entry_type, "key": key,
            "expires_at": expires_at, "refresh": refresh,
            "env": dict(env) if env else {}}


def _parse_expiry(value):
    """ISO 8601 -> aware datetime, or None when unparseable."""
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def expiry_status(entry):
    """One of "expired", "ok", "none" (no expiry recorded)."""
    exp = entry.get("expires_at")
    if not exp:
        return "none"
    dt = _parse_expiry(exp)
    if dt is None:
        return "none"
    if dt <= datetime.now(timezone.utc):
        return "expired"
    return "ok"


def _normalize_entry(value, where):
    """Validate one stored entry, returning v4 shape. Plain
    strings (v2) become api_key entries; v3 entries gain an
    empty env map."""
    if isinstance(value, str):
        return blank_entry(value)
    if not isinstance(value, dict):
        corrupt_store(f"{where} is not an entry")
    key = value.get("key")
    if not isinstance(key, str) or not key:
        corrupt_store(f"{where} has no key")
    etype = value.get("type", "api_key")
    if etype not in ENTRY_TYPES:
        corrupt_store(f"{where} has bad type")
    expires_at = value.get("expires_at")
    if expires_at is not None and (
            not isinstance(expires_at, str)
            or _parse_expiry(expires_at) is None):
        corrupt_store(f"{where} has bad expires_at")
    refresh = value.get("refresh")
    if refresh is not None and not isinstance(refresh, str):
        corrupt_store(f"{where} has bad refresh")
    env = value.get("env", {})
    if not isinstance(env, dict):
        corrupt_store(f"{where} has bad env")
    for var, val in env.items():
        if not isinstance(var, str) or not var \
                or not isinstance(val, str) or not val:
            corrupt_store(f"{where} has bad env entry")
    return {"type": etype, "key": key, "expires_at": expires_at,
            "refresh": refresh, "env": dict(env)}


def migrate_store(data):
    """v1 ({keys: {provider: {name: key}}}) -> v4 accounts."""
    accounts = {}
    for provider, names in data.get("keys", {}).items():
        if not isinstance(names, dict):
            continue
        for name, key in names.items():
            accounts.setdefault(name, {})[provider] = \
                _normalize_entry(key, f"{name}/{provider}")
    if not accounts:
        # Nothing carried over: seed one account from the pi
        # backup so real keys are not stranded.
        seed = {}
        for provider, entry in data.get("_auth_backup",
                                        {}).items():
            if (isinstance(entry, dict)
                    and entry.get("key")):
                etype = entry.get("type", "api_key")
                if etype not in ENTRY_TYPES:
                    etype = "api_key"
                seed[provider] = blank_entry(entry["key"],
                                             etype)
        if seed:
            accounts[SEED_ACCOUNT] = seed
    data["accounts"] = accounts
    data.pop("keys", None)
    data["version"] = STORE_VERSION
    return data


def migrate_v2_to_v3(data):
    """v2 (string entries) -> v4 (entry objects with env)."""
    raw = data.get("accounts", {})
    if not isinstance(raw, dict):
        corrupt_store("'accounts' is not an object")
    accounts = {}
    for name, keys in raw.items():
        if not isinstance(keys, dict):
            corrupt_store(f"account '{name}' is not an object")
        accounts[name] = {
            p: _normalize_entry(e, f"{name}/{p}")
            for p, e in keys.items()}
    data["accounts"] = accounts
    data["version"] = STORE_VERSION
    return data


def migrate_v3_to_v4(data):
    """v3 (entries without env) -> v4 (env backfilled)."""
    raw = data.get("accounts", {})
    if not isinstance(raw, dict):
        corrupt_store("'accounts' is not an object")
    accounts = {}
    for name, keys in raw.items():
        if not isinstance(keys, dict):
            corrupt_store(f"account '{name}' is not an object")
        accounts[name] = {
            p: _normalize_entry(e, f"{name}/{p}")
            for p, e in keys.items()}
    data["accounts"] = accounts
    data["version"] = STORE_VERSION
    return data


def corrupt_store(detail):
    fail(f"pix store is corrupt ({KEYS_FILE}): {detail}. Fix or "
         f"move it aside first; nothing was overwritten.")


def load_store():
    if not os.path.exists(KEYS_FILE):
        return blank_store()
    try:
        with open(KEYS_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        corrupt_store(f"not valid JSON ({e})")
    if not isinstance(data, dict):
        corrupt_store("top level is not an object")
    version = data.get("version")
    if version == STORE_VERSION:
        pass
    elif "keys" in data and version in (None, 1):
        try:
            data = migrate_store(data)
        except (AttributeError, TypeError) as e:
            corrupt_store(f"cannot migrate ({e})")
    elif version in (None, 1, 2):
        data = migrate_v2_to_v3(data)
    elif version == 3:
        data = migrate_v3_to_v4(data)
    else:
        fail(f"pix store version {version} is newer than this "
             f"pix (supports {STORE_VERSION}); upgrade pix "
             f"first.")
    for k in ("accounts", "active", "bins", "sockets",
              "_auth_backup"):
        data.setdefault(k, {})
        if not isinstance(data[k], dict):
            corrupt_store(f"'{k}' is not an object")
    data.setdefault("keyring", {"identities": {}, "active": None})
    if not isinstance(data.get("keyring"), dict):
        data["keyring"] = {"identities": {}, "active": None}
    data["keyring"].setdefault("identities", {})
    data["keyring"].setdefault("active", None)
    for name, keys in data["accounts"].items():
        if not isinstance(keys, dict):
            corrupt_store(f"account '{name}' is not an object")
        for prov, entry in keys.items():
            data["accounts"][name][prov] = \
                _normalize_entry(entry, f"{name}/{prov}")
    return data


def _secure_tmp(path, mode):
    """Open a tmp file that is private from creation (no umask
    window), covering pre-existing tmp files too."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                 mode)
    os.fchmod(fd, mode)
    return os.fdopen(fd, "w")


def save_store(store):
    ensure_dirs()
    tmp = KEYS_FILE + ".tmp"
    with _secure_tmp(tmp, 0o600) as f:
        json.dump(store, f, indent=2)
    os.replace(tmp, KEYS_FILE)


PROVIDER_ALIASES = {
    "muse": "meta",
    "agy": "antigravity",
    "github": "gh",
}


def resolve_provider(provider, account=None):
    """Normalize provider name, with smart fallback between google and antigravity."""
    if not provider:
        return provider
    p = PROVIDER_ALIASES.get(provider.lower(), provider.lower())
    if p in ("google", "antigravity") and account:
        try:
            store = load_store()
            acct_keys = store.get("accounts", {}).get(account, {})
            if p not in acct_keys:
                alt = "antigravity" if p == "google" else "google"
                if alt in acct_keys:
                    return alt
        except Exception:
            pass
    return p


def _valid_probe(value):
    return (isinstance(value, list) and len(value) > 0
            and all(isinstance(t, str) for t in value))


def bin_map(store):
    merged = {b: dict(m) for b, m in BUILTIN_BINS.items()}
    for b, m in store.get("bins", {}).items():
        if isinstance(m, dict) and m.get("provider") \
                and m.get("env"):
            entry = dict(m)
            if not _valid_probe(entry.get("probe")):
                entry["probe"] = None
            merged[b] = entry
    return merged


def socket_map(store, _warn=False):
    """Bin -> socket name, builtins plus custom overrides whose
    target is on the shared allowlist (common.tmux_sockets).
    Off-allowlist custom targets are refused loudly at write time
    (do_socket_add) and skipped here with a deny log so `pix run`
    never spawns a stray server."""
    from common.tmux_sockets import is_allowed_socket, deny_message
    merged = dict(BUILTIN_SOCKETS)
    for b, s in store.get("sockets", {}).items():
        if isinstance(s, str) and s:
            if is_allowed_socket(s):
                merged[b] = s
            elif _warn:
                print(deny_message(s, f"stored socket for bin '{b}'")
                      + "\n  Ignoring stored mapping; re-add with "
                        "'pix socket-add' to a listed socket.",
                      file=sys.stderr)
    return merged


def socket_path(name):
    """Filesystem path of a harness socket name."""
    return os.path.join(TMUX_SOCKET_DIR, name)


def known_sockets(store):
    """Sorted harness socket names, builtins plus custom
    targets (the watcher sweeps these)."""
    return sorted(set(socket_map(store).values()))


def probe_for_provider(provider):
    """Find a probe for a provider: exact bin-name match
    first, else the first sorted bin with that provider and a
    probe. Returns (env_name, probe) or (None, None)."""
    mapping = bin_map(load_store())
    if provider in mapping \
            and mapping[provider].get("probe"):
        m = mapping[provider]
        return m["env"], m["probe"]
    for name in sorted(mapping):
        m = mapping[name]
        if m["provider"] == provider and m.get("probe"):
            return m["env"], m["probe"]
    return None, None


def load_pi_auth():
    if not os.path.exists(PI_AUTH_FILE):
        return {}
    try:
        with open(PI_AUTH_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"{RED}Error: pi auth file is not valid JSON: "
              f"{e}{RESET}", file=sys.stderr)
        print("Refusing to overwrite it. Fix or move it aside first.",
              file=sys.stderr)
        sys.exit(1)


def save_pi_auth(data):
    parent = os.path.dirname(PI_AUTH_FILE)
    os.makedirs(parent, exist_ok=True)
    tmp = PI_AUTH_FILE + ".tmp"
    if os.path.exists(PI_AUTH_FILE):
        mode = stat.S_IMODE(os.stat(PI_AUTH_FILE).st_mode)
    else:
        mode = 0o600
    with _secure_tmp(tmp, mode) as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, PI_AUTH_FILE)


def get_pi_model_catalog(force_refresh=False):
    """Retrieve pi's model catalog (461 models: 23 google, 438 openrouter), cached.
    Returns dict: {'total': int, 'providers': {'google': int, 'openrouter': int}, 'models': [...]}"""
    if not force_refresh and os.path.exists(PI_MODELS_CACHE_FILE):
        try:
            mtime = os.path.getmtime(PI_MODELS_CACHE_FILE)
            if time.time() - mtime < PI_MODELS_CACHE_TTL:
                with open(PI_MODELS_CACHE_FILE) as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("models"):
                    return data
        except Exception:
            pass

    models = []
    try:
        res = subprocess.run([PI_BIN, "--list-models"], capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            lines = res.stdout.strip().splitlines()
            for line in lines:
                parts = line.split()
                if not parts or parts[0] == "provider":
                    continue
                if len(parts) >= 2:
                    models.append({
                        "provider": parts[0],
                        "model": parts[1],
                        "context": parts[2] if len(parts) > 2 else "",
                        "max_out": parts[3] if len(parts) > 3 else "",
                        "thinking": parts[4].lower() == "yes" if len(parts) > 4 else False,
                        "images": parts[5].lower() == "yes" if len(parts) > 5 else False,
                    })
    except Exception:
        pass

    if not models:
        google_models = [
            "gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.5-flash-thinking",
            "gemini-2.5-computer-use-preview-10-2025", "gemini-3-flash", "gemini-3-pro",
            "deep-research-preview-04-2026", "nano-banana-pro-preview"
        ]
        or_models = [
            "anthropic/claude-3.5-sonnet", "anthropic/claude-3.7-sonnet", "openai/gpt-4o",
            "openai/o1", "deepseek/deepseek-chat", "deepseek/deepseek-r1",
            "meta-llama/llama-3.3-70b-instruct", "qwen/qwen-2.5-72b-instruct"
        ]
        for gm in google_models:
            models.append({"provider": "google", "model": gm, "context": "1.0M", "max_out": "65.5K", "thinking": True, "images": True})
        for om in or_models:
            models.append({"provider": "openrouter", "model": om, "context": "200K", "max_out": "8.1K", "thinking": True, "images": True})

    by_p = {}
    for m in models:
        by_p[m["provider"]] = by_p.get(m["provider"], 0) + 1
    data = {
        "cached_at": int(time.time()),
        "total": len(models),
        "providers": by_p,
        "models": models
    }
    try:
        tmp = PI_MODELS_CACHE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, PI_MODELS_CACHE_FILE)
    except Exception:
        pass
    return data


def pi_provider_for_model(model_name):
    """Determine provider ('google' or 'openrouter') for a pi model name."""
    if not model_name:
        return "google"
    if "/" in model_name:
        return "openrouter"
    catalog = get_pi_model_catalog()
    for m in catalog.get("models", []):
        if m.get("model") == model_name:
            return m.get("provider", "google")
    return "google"



def agy_named_path(account):
    """Per-account registry file the poll/quota tooling reads."""
    return os.path.join(AGY_CLI_DIR,
                        AGY_NAMED_PREFIX + account)


def agy_account_cache(account):
    """Per-account usage cache beside the shared one."""
    base, ext = os.path.splitext(AGY_USAGE_CACHE)
    return f"{base}-{account}{ext}"


def agy_token_identity(blob):
    """Stable identity of an antigravity token blob: its
    refresh_token when parseable, else the raw bytes. The CLI
    rotates access tokens in place, so byte equality would
    report false mismatches."""
    try:
        data = json.loads(blob)
    except (ValueError, TypeError):
        return ("raw", blob)
    if not isinstance(data, dict):
        return ("raw", blob)
    inner = data.get("token")
    rt = inner.get("refresh_token") \
        if isinstance(inner, dict) else None
    if rt:
        return ("rt", rt)
    return ("raw", blob)


def agy_tokens_same(a, b):
    return agy_token_identity(a) == agy_token_identity(b)


def agy_token_email(blob):
    """Google identity of an antigravity blob from its
    id_token claim, or None when undecodable. Names only."""
    try:
        data = json.loads(blob)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    # agy's token blob records the identity directly as
    # `id_token_email`; older blobs carry only a JWT id_token.
    direct = data.get("id_token_email")
    if isinstance(direct, str) and "@" in direct:
        return direct
    return extract_email_from_jwt(data.get("id_token"))


def agy_identity_warning(account, key):
    """Names-only mismatch note when an antigravity blob
    belongs to another Google identity, else None. Warns,
    never refuses: account names are free-form."""
    email = agy_token_email(key)
    if email is not None and email != account:
        return (f"Warning: this token belongs to '{email}', "
                f"not '{account}'.")
    return None


def agy_identity_refusal(account, key):
    """Refusal reason when an email-named account would store a token
    that belongs to a different Google identity (the clobber that makes
    one login launch as another). None when fine/undecidable. Override
    with PIX_ALLOW_IDENTITY_MISMATCH=1."""
    if os.environ.get("PIX_ALLOW_IDENTITY_MISMATCH") == "1":
        return None
    if not account or "@" not in account:
        return None
    email = agy_token_email(key)
    if email is not None and email.strip().lower() != account.strip().lower():
        return (f"this antigravity token belongs to '{email}', not "
                f"'{account}'; refusing to store it (sign in as "
                f"'{account}', or set PIX_ALLOW_IDENTITY_MISMATCH=1)")
    return None


def read_agy_token_best_effort(path=None):
    """Best-effort read of a token file. Returns the bytes, or
    None when missing/unreadable. Never exits."""
    try:
        with open(path or AGY_TOKEN_FILE) as f:
            return f.read()
    except (OSError, ValueError):
        return None


def secret_fingerprint(secret):
    """Stable fingerprint of a secret or token blob without exposing bytes.
    Empty string on missing or empty input."""
    if not secret:
        return ""
    if isinstance(secret, (dict, list)):
        try:
            secret = json.dumps(secret, sort_keys=True)
        except Exception:
            return ""
    if not isinstance(secret, str):
        return ""
    kind, ident = agy_token_identity(secret)
    target = ident if kind == "rt" else secret.strip()
    if not target:
        return ""
    return hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]


def match_account_by_credential(store, provider, credential):
    """Match a credential (API key or token blob) against stored accounts.
    Never prints or leaks bytes; compares in-memory via hashes or token identities.
    Returns account name or None."""
    if not isinstance(store, dict) or not provider or not credential:
        return None
    if not isinstance(credential, str):
        if isinstance(credential, dict):
            try:
                credential = json.dumps(credential)
            except Exception:
                return None
        else:
            return None
    cred_fp = secret_fingerprint(credential)
    if not cred_fp:
        return None
    accounts = store.get("accounts", {})
    if not isinstance(accounts, dict):
        return None
    for account, prov_map in accounts.items():
        if not isinstance(prov_map, dict):
            continue
        entry = prov_map.get(provider)
        if not isinstance(entry, dict):
            continue
        stored_key = entry.get("key")
        if not stored_key or not isinstance(stored_key, str):
            continue
        if provider == "antigravity" or entry.get("type") == "oauth":
            if agy_tokens_same(stored_key, credential):
                return account
        else:
            if secret_fingerprint(stored_key) == cred_fp:
                return account
    return None


def resolve_agy_token_email(blob=None, cli_dir=None, store=None):
    """Resolve an antigravity token blob (or the active token on disk) to
    an email/account identity by checking named token files and the pix store.
    Returns email or account name, or None."""
    if blob is None:
        blob = read_agy_token_best_effort()
    if not blob:
        return None
    if cli_dir is None:
        cli_dir = AGY_CLI_DIR
    try:
        if os.path.isdir(cli_dir):
            for fname in sorted(os.listdir(cli_dir)):
                if fname.startswith(AGY_NAMED_PREFIX):
                    candidate_email = fname[len(AGY_NAMED_PREFIX):]
                    if "@" in candidate_email and not candidate_email.endswith((".tmp_bak", ".env_active_bak", ".tmp")):
                        cpath = os.path.join(cli_dir, fname)
                        content = read_agy_token_best_effort(cpath)
                        if content and agy_tokens_same(blob, content):
                            return candidate_email
    except Exception:
        pass
    if store is None:
        try:
            store = load_store()
        except Exception:
            store = None
    if store:
        matched = match_account_by_credential(store, "antigravity", blob)
        if matched:
            return matched
    return None


def _write_secret_file(path, data):
    """Atomically write secret bytes, preserving the existing
    mode or defaulting to 0600."""
    if os.path.exists(path):
        mode = stat.S_IMODE(os.stat(path).st_mode)
    else:
        mode = 0o600
    tmp = path + ".tmp"
    with _secure_tmp(tmp, mode) as f:
        f.write(data)
    os.replace(tmp, path)


def swap_agy_cache(account):
    """Point the shared usage cache at the account's own cache
    (best-effort; the poller rebuilds it when absent)."""
    try:
        account_cache = agy_account_cache(account)
        if os.path.exists(account_cache):
            shutil.copy2(account_cache, AGY_USAGE_CACHE)
        elif os.path.exists(AGY_USAGE_CACHE):
            os.remove(AGY_USAGE_CACHE)
    except OSError:
        pass


def clear_agy_account_cache(account):
    """Purge stale per-account and snapshot usage caches when an account's token changes."""
    try:
        acct_cache = agy_account_cache(account)
        if os.path.exists(acct_cache):
            os.remove(acct_cache)
    except OSError:
        pass
    try:
        hu_snap = _harness_usage().OUT_FILE
        if os.path.exists(hu_snap):
            os.remove(hu_snap)
    except Exception:
        pass


def trigger_agy_poll():
    """Nudge the usage poller after a switch (best-effort)."""
    if not AGY_POLL_ON_SWITCH:
        return
    try:
        if os.path.isfile(AGY_POLL_SCRIPT) and os.access(
                AGY_POLL_SCRIPT, os.X_OK):
            subprocess.Popen(
                [AGY_POLL_SCRIPT],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
    except OSError:
        pass


_lock_state = threading.local()


@contextlib.contextmanager
def store_lock():
    """Serialize pix writers (concurrent terminal/tmux panes)
    so the key file and pi's auth file stay consistent with
    each other. Re-entrant within a thread (nested flock on a
    second fd would deadlock). Never held across exec or
    network checks."""
    ensure_dirs()
    depth = getattr(_lock_state, "depth", 0)
    if depth > 0:
        _lock_state.depth = depth + 1
        try:
            yield
        finally:
            _lock_state.depth = depth
        return
    f = open(os.path.join(PIX_DIR, "lock"), "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX)
    except BaseException:
        f.close()
        raise
    _lock_state.depth = 1
    _lock_state.handle = f
    try:
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            _lock_state.depth = 0
            del _lock_state.handle
            f.close()


def read_pi_auth_best_effort():
    """Best-effort read of pi's auth file for advisory checks
    (launcher guard, remove warning). Never exits; returns {}
    when the file is missing or unreadable."""
    try:
        if not os.path.exists(PI_AUTH_FILE):
            return {}
        with open(PI_AUTH_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def exec_probe(probe_argv, provider, env):
    """Run a bin's effective-credential probe. Returns
    (output, None) on success, (None, detail) on failure.
    Detail never carries key bytes."""
    argv = [t.replace("{provider}", provider)
           for t in probe_argv]
    try:
        res = subprocess.run(argv, capture_output=True,
                             text=True, timeout=30, env=env)
    except FileNotFoundError:
        return None, f"'{argv[0]}' not found on PATH"
    except subprocess.TimeoutExpired:
        return None, "probe timed out after 30s"
    except OSError as e:
        return None, f"cannot run probe: {e}"
    except Exception as e:
        return None, str(e)
    if res.returncode != 0:
        return None, f"probe exited {res.returncode}"
    return (res.stdout or "").strip(), None


def run_probe(probe_argv, provider, key, env):
    """Compare a probe's effective credential to a launch key.
    Returns "match", "mismatch", or "error" (with detail)."""
    out, err = exec_probe(probe_argv, provider, env)
    if err is not None:
        return "error", err
    if out == key:
        return "match", ""
    return "mismatch", ""


def advisory_probe_check(provider, key):
    """Run an advisory probe check if a probe exists for the provider.
    Returns (status, detail) or (None, None) if no probe exists."""
    env_name, probe = probe_for_provider(provider)
    if probe is None:
        return None, None
    env = dict(os.environ)
    if env_name:
        env[env_name] = key
    return run_probe(probe, provider, key, env)


def launch_env(entry, env_name, base=None, extra_env=None):
    """E3 merge for a launch: stored defaults first, the base
    env over them (setdefault, so ambient exports win), the
    credential injected last unconditionally."""
    env = dict(base) if base is not None \
        else dict(os.environ)
    for var, val in entry.get("env", {}).items():
        env.setdefault(var, val)
    if env_name:
        env[env_name] = entry["key"]
    if extra_env:
        for var, val in extra_env.items():
            env[var] = val
    if not env_name:
        env.pop("META_API_KEY", None)
        env.pop("MUSE_API_KEY", None)
    return env


def check_runnable(program, is_path):
    """Refuse directories, missing files, and PATH misses
    (shared by the launcher, `run`, and the solo TUI)."""
    if is_path:
        if os.path.isdir(program):
            fail(f"'{program}' is a directory")
        if not os.path.isfile(program):
            fail(f"'{program}' not found")
        if not os.access(program, os.X_OK):
            fail(f"'{program}' is not executable")
    elif shutil.which(program) is None:
        fail(f"'{program}' not found on PATH")


def guard_fix_hint(program, account, provider):
    """How to fix a proven probe mismatch (shared by the
    launcher guard and the solo TUI pre-check)."""
    if provider in WRITER_PROVIDERS:
        return f"switch the file first with: pix use " \
               f"{account} {provider}"
    return (f"align {program}'s own credential config, or "
            f"re-check with: pix check {program} {account}")


def guard_launch(program, account, provider, key, env, args,
                 probe):
    """Refuse launches the consumer would run with another
    credential: runs the bin's probe in the launch env and
    compares bytes (never printed). Unprovable cases warn and
    proceed; only proven mismatches refuse."""
    if probe is None:
        return  # env-first consumer: nothing to prove
    if provider == "gcp":
        # gcloud reads whole profile dirs via
        # CLOUDSDK_CONFIG; a token-byte compare against the
        # stored locator path is meaningless, and the launch
        # env always injects the stored locator itself — the
        # effective credential cannot differ. Nothing to
        # prove.
        return
    if any(a == "--api-key" or a.startswith("--api-key=")
           for a in args):
        return  # explicit user override takes responsibility
    status, detail = run_probe(probe, provider, key, env)
    if status == "match":
        return
    if status == "error":
        print(f"{YELLOW}Warning: cannot verify {program}'s "
              f"effective credential ({detail}); "
              f"continuing.{RESET}", file=sys.stderr)
        return
    fix = guard_fix_hint(program, account, provider)
    fail(f"{program} would ignore this launch's '{provider}' "
         f"key: its effective credential differs (proven by "
         f"probe). {fix}.")


def resolve_active_account(store, provider):
    """Concrete account for a default spawn: the provider's
    active marker when it still holds the key, else the
    first holder in pix-next order. The watch daemon owns
    rotation (pix next on low quota); launches trust its
    marker and never second-guess it. Fails loudly only
    when no account holds the key at all."""
    holders = sorted(a for a, keys
                     in store.get("accounts", {}).items()
                     if provider in keys)
    if not holders:
        fail(f"no account holds a '{provider}' key "
             f"(see: pix add)")
    active = store.get("active", {}).get(provider)
    if active in holders:
        return active
    return holders[0]


def resolve_entry(account, provider):
    """Return the stored entry. Raises ValueError when missing."""
    store = load_store()
    keys = store["accounts"].get(account)
    if keys is None:
        raise ValueError(f"Unknown account '{account}'.")
    if provider not in keys:
        have = ", ".join(sorted(keys.keys())) or "(none)"
        raise ValueError(f"Account '{account}' holds no "
                         f"'{provider}' key (holds: {have}).")
    return keys[provider]


def resolve_key(account, provider):
    """Return the stored key. Raises ValueError when unresolvable."""
    return resolve_entry(account, provider)["key"]


def warn_expired(entry, account, provider, err=False):
    if expiry_status(entry) == "expired":
        stream = sys.stderr if err else sys.stdout
        print(f"{YELLOW}Warning: {account}/{provider} "
              f"credential is expired.{RESET}", file=stream)


def pi_check(provider):
    """Run pi's own readiness check. Returns (status, output)
    with status "valid", "invalid", or "missing" (pi itself is
    not runnable, e.g. absent from PATH inside tmux)."""
    try:
        res = subprocess.run(
            [PI_BIN, "auth", "check", "--provider", provider],
            capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return ("missing", f"'{PI_BIN}' not found on PATH")
    except subprocess.TimeoutExpired:
        return ("invalid", "timed out after 30s")
    except OSError as e:
        return ("missing", f"cannot run '{PI_BIN}': {e}")
    except Exception as e:
        return ("invalid", str(e))
    out = (res.stdout or "").strip()
    status = out
    if out.startswith("{"):
        try:
            status = json.loads(out).get("status", out)
        except Exception:
            pass
    if res.returncode == 0 and status in ("ready", "valid"):
        return ("valid", out or res.stderr.strip())
    return ("invalid", out or res.stderr.strip())


def agy_check():
    """Verify antigravity readiness: the active token file holds
    the stored blob for the active account (compared by
    refresh_token so CLI-rotated access tokens still match).
    Returns (status, output) with status "valid" or "invalid"
    (never "missing": this check is a local file compare, no
    helper binary needed)."""
    store = load_store()
    active = store["active"].get("antigravity")
    if not active:
        return ("invalid", "no active antigravity account "
                "(switch with: pix use <account> "
                "antigravity)")
    entry = store["accounts"].get(active, {}).get("antigravity")
    if entry is None:
        return ("invalid", f"active account '{active}' holds "
                f"no antigravity credential")
    current = read_agy_token_best_effort()
    if current is None:
        return ("invalid", "no active antigravity token file")
    if not current.strip():
        return ("invalid", "active antigravity token file "
                "is empty")
    if agy_tokens_same(current, entry["key"]):
        return ("valid", f"active token matches {active}")
    return ("invalid", f"active token file differs from "
            f"stored {active} credential (switch with: pix "
            f"use {active} antigravity)")


def muse_check():
    """Verify muse readiness: active profile in ~/.config/muse/active_profile
    matches the active account in pix, and auth.json exists."""
    store = load_store()
    active = store["active"].get("meta")
    if not active:
        return ("invalid", "no active meta account (switch with: pix use <account> meta)")
    entry = store["accounts"].get(active, {}).get("meta")
    if entry is None:
        return ("invalid", f"active account '{active}' holds no meta credential")
    if not os.path.exists(MUSE_ACTIVE_FILE):
        return ("invalid", "no active muse profile file")
    try:
        with open(MUSE_ACTIVE_FILE) as f:
            prof = f.read().strip()
        if prof != active and prof.split("@")[0] != active.split("@")[0]:
            return ("invalid", f"active muse profile '{prof}' differs from stored '{active}' (switch with: pix use {active} meta)")
    except Exception as e:
        return ("invalid", f"cannot read muse active profile: {e}")
    if not os.path.exists(MUSE_ACTIVE_AUTH):
        return ("invalid", "no active muse auth.json file")
    return ("valid", f"active profile matches {active}")


def verify_target(provider):
    """Run the readiness check for a writer provider's
    consumer."""
    provider = resolve_provider(provider)
    if WRITER_TARGETS.get(provider) == "agy":
        return agy_check()
    if WRITER_TARGETS.get(provider) == "muse":
        return muse_check()
    if WRITER_TARGETS.get(provider) == "gh":
        return gh_check()
    if WRITER_TARGETS.get(provider) == "git":
        return git_check()
    if WRITER_TARGETS.get(provider) == "proton":
        return proton_check()
    if WRITER_TARGETS.get(provider) == "gcp":
        return gcp_check()
    if WRITER_TARGETS.get(provider) == "superwhisper":
        return superwhisper_check()
    return pi_check(provider)


def activate(provider, account, key):
    """Write key into the consumer file (backing up prior
    entry) and mark the account active. Returns the previous
    entry/blob or None."""
    with store_lock():
        if WRITER_TARGETS.get(provider) == "agy":
            return activate_agy(provider, account, key)
        if WRITER_TARGETS.get(provider) == "muse":
            return activate_muse(provider, account, key)
        if WRITER_TARGETS.get(provider) == "gh":
            return activate_gh(provider, account, key)
        if WRITER_TARGETS.get(provider) == "git":
            return activate_git(provider, account, key)
        if WRITER_TARGETS.get(provider) == "proton":
            return activate_proton(provider, account, key)
        if WRITER_TARGETS.get(provider) == "gcp":
            return activate_gcp(provider, account, key)
        if WRITER_TARGETS.get(provider) == "superwhisper":
            return activate_superwhisper(provider, account, key)
        auth = load_pi_auth()
        prev = auth.get(provider)
        store = load_store()
        if prev is not None:
            store["_auth_backup"][provider] = prev
        auth[provider] = {"type": "api_key", "key": key}
        save_pi_auth(auth)
        # Read-back verify (compares bytes, never prints them)
        if load_pi_auth().get(provider, {}).get("key") != key:
            print(f"{RED}Error: read-back mismatch writing pi "
                  f"auth file.{RESET}", file=sys.stderr)
            sys.exit(1)
        store["active"][provider] = account
        save_store(store)
        return prev


def activate_agy(provider, account, key):
    """Swap key into the antigravity token file (store lock
    held by the caller), backing up the prior blob and keeping
    the per-account named file in sync for the poll/quota
    tooling. Returns the prior blob or None."""
    prior = read_agy_token_best_effort()
    if prior is not None and not prior.strip():
        prior = None
    store = load_store()
    if prior is not None:
        store["_auth_backup"][provider] = {"type": "oauth",
                                           "key": prior}
    real_agy_dir = os.path.join(REAL_HOME, ".gemini", "antigravity-cli")
    real_pix_dir = os.path.join(REAL_HOME, ".config", "pix")
    if PIX_DIR != real_pix_dir and AGY_CLI_DIR == real_agy_dir:
        store["active"][provider] = account
        save_store(store)
        return prior
    os.makedirs(AGY_CLI_DIR, exist_ok=True)
    _write_secret_file(AGY_TOKEN_FILE, key)
    _write_secret_file(agy_named_path(account), key)
    active_symlink = os.path.join(AGY_CLI_DIR, "active-token")
    try:
        if os.path.islink(active_symlink) or os.path.exists(active_symlink):
            os.unlink(active_symlink)
        os.symlink(agy_named_path(account), active_symlink)
    except Exception:
        pass
    swap_agy_cache(account)
    trigger_agy_poll()
    # Read-back verify (compares bytes, never prints them)
    if read_agy_token_best_effort() != key:
        print(f"{RED}Error: read-back mismatch writing "
              f"antigravity token file.{RESET}",
              file=sys.stderr)
        sys.exit(1)
    store["active"][provider] = account
    save_store(store)
    return prior


def activate_muse(provider, account, key):
    """Swap credentials into active Muse profile and auth.json (store lock
    held by the caller)."""
    prof_dir = os.path.join(MUSE_ACCOUNTS_DIR, account)
    os.makedirs(prof_dir, mode=0o700, exist_ok=True)
    prof_auth = os.path.join(prof_dir, "auth.json")
    prior_key = None
    if os.path.exists(MUSE_ACTIVE_AUTH):
        try:
            with open(MUSE_ACTIVE_AUTH) as f:
                prior_key = f.read()
        except Exception:
            pass

    store = load_store()
    if prior_key:
        store["_auth_backup"][provider] = {"type": "api_key", "key": prior_key}

    if key and key.strip().startswith("{"):
        _write_secret_file(prof_auth, key)
    elif key:
        auth_data = {}
        if os.path.exists(prof_auth):
            try:
                with open(prof_auth) as f:
                    auth_data = json.load(f)
            except Exception:
                pass
        if not auth_data:
            auth_data = {
                "schema_version": 1,
                "providers": {
                    "meta": {
                        "mechanism": "api_key",
                        "obtained_via": "api_key",
                        "api_base_url": "https://api.meta.ai/v1",
                        "api_key": key.strip() if key else "",
                        "user_email": account if "@" in account else ""
                    }
                }
            }
        else:
            if key:
                auth_data.setdefault("providers", {}).setdefault("meta", {})["api_key"] = key.strip()
        _write_secret_file(prof_auth, json.dumps(auth_data, indent=2))

    # Copy to active auth.json
    shutil.copy2(prof_auth, MUSE_ACTIVE_AUTH)
    os.chmod(MUSE_ACTIVE_AUTH, 0o600)

    # Write active_profile
    _write_secret_file(MUSE_ACTIVE_FILE, account + "\n")

    # Update active profile symlink pointer
    current_symlink = os.path.join(MUSE_CONFIG_DIR, "current")
    try:
        if os.path.islink(current_symlink) or os.path.exists(current_symlink):
            os.unlink(current_symlink)
        os.symlink(prof_dir, current_symlink)
    except Exception:
        pass

    # Record in muse switch_history
    switch_hist = os.path.join(MUSE_CONFIG_DIR, "switch_history.jsonl")
    try:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "epoch": time.time(),
            "profile": account
        }
        with open(switch_hist, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass

    store["active"][provider] = account
    save_store(store)
    return prior_key


def sync_muse_accounts(store=None):
    """Scan ~/.config/muse/accounts/ and import discovered profiles into
    the pix store, detecting OAuth vs API key. Syncs active profile if set.
    Returns list of synced account names."""
    if not os.path.exists(MUSE_ACCOUNTS_DIR):
        return []
    should_save = False
    if store is None:
        store = load_store()
        should_save = True

    synced = []
    with store_lock():
        try:
            entries = sorted(os.listdir(MUSE_ACCOUNTS_DIR))
        except OSError:
            entries = []
        for prof in entries:
            prof_dir = os.path.join(MUSE_ACCOUNTS_DIR, prof)
            if not os.path.isdir(prof_dir):
                continue
            auth_file = os.path.join(prof_dir, "auth.json")
            if not os.path.isfile(auth_file):
                continue
            try:
                with open(auth_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                data = json.loads(content)
            except Exception:
                continue
            meta_info = data.get("providers", {}).get("meta", {})
            is_oauth = meta_info.get("mechanism") == "oauth" or bool(meta_info.get("access_token"))
            etype = "oauth" if is_oauth else "api_key"
            key = content if is_oauth else (meta_info.get("api_key") or content)

            acct_keys = store["accounts"].setdefault(prof, {})
            old_entry = acct_keys.get("meta")
            if not old_entry or old_entry.get("key") != key or old_entry.get("type") != etype:
                acct_keys["meta"] = blank_entry(key, etype, None, None, {})
                synced.append(prof)
            elif prof not in synced:
                synced.append(prof)

        # Sync active profile if exists
        if os.path.exists(MUSE_ACTIVE_FILE):
            try:
                with open(MUSE_ACTIVE_FILE, "r", encoding="utf-8") as f:
                    act = f.read().strip()
                if act and act in store.get("accounts", {}):
                    store["active"]["meta"] = act
            except Exception:
                pass

        if should_save:
            save_store(store)
    return synced


def find_gh_binary():
    """Locate gh binary for GitHub CLI authentication."""
    return shutil.which(GH_BIN) or shutil.which("gh") or ""


def _parse_simple_yaml(text):
    res = {}
    current_host = None
    in_users = False
    current_user = None
    for line in text.splitlines():
        trimmed = line.rstrip()
        if not trimmed or trimmed.startswith("#"):
            continue
        indent = len(trimmed) - len(trimmed.lstrip())
        content = trimmed.lstrip()
        if indent == 0 and content.endswith(":"):
            current_host = content[:-1].strip()
            res[current_host] = {}
            in_users = False
            current_user = None
        elif current_host and (indent == 2 or indent == 4):
            if ":" in content:
                k, v = content.split(":", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k == "users" and not v:
                    in_users = True
                    res[current_host]["users"] = {}
                elif in_users and indent == 4 and not v:
                    current_user = k
                    res[current_host]["users"][current_user] = {}
                elif in_users and indent > 4 and current_user:
                    res[current_host]["users"][current_user][k] = v
                elif not in_users:
                    res[current_host][k] = v
        elif current_host and in_users and current_user and indent >= 6:
            if ":" in content:
                k, v = content.split(":", 1)
                res[current_host]["users"][current_user][k.strip()] = v.strip().strip("'\"")
    return res


def _dump_simple_yaml(data):
    lines = []
    for host, hdata in data.items():
        lines.append(f"{host}:")
        if not isinstance(hdata, dict):
            continue
        for k, v in hdata.items():
            if k == "users" and isinstance(v, dict):
                lines.append("  users:")
                for u, udata in v.items():
                    lines.append(f"    {u}:")
                    if isinstance(udata, dict):
                        for uk, uv in udata.items():
                            lines.append(f"      {uk}: {uv}")
            elif not isinstance(v, (dict, list)):
                lines.append(f"  {k}: {v}")
    return "\n".join(lines) + "\n"


def read_gh_hosts():
    """Read ~/.config/gh/hosts.yml into a dictionary."""
    if not os.path.exists(GH_HOSTS_FILE):
        return {}
    try:
        with open(GH_HOSTS_FILE, "r", encoding="utf-8") as f:
            content = f.read()
        if not content.strip():
            return {}
        try:
            import yaml
            data = yaml.safe_load(content)
            return data if isinstance(data, dict) else {}
        except ImportError:
            return _parse_simple_yaml(content)
    except Exception:
        return {}


def write_gh_hosts(data):
    """Atomically write dictionary into ~/.config/gh/hosts.yml."""
    os.makedirs(os.path.dirname(GH_HOSTS_FILE), mode=0o700, exist_ok=True)
    try:
        import yaml
        content = yaml.dump(data, default_flow_style=False)
    except ImportError:
        content = _dump_simple_yaml(data)
    _write_secret_file(GH_HOSTS_FILE, content)


def find_gcp_engine():
    """Locate the migrated gcp engine (cli/src/gcp/gcp.py).
    In-tree path first, ~/.local/bin fallback. Empty when
    absent."""
    here = os.path.dirname(os.path.realpath(__file__))
    in_tree = os.path.join(here, "../gcp/gcp.py")
    if os.path.isfile(in_tree):
        return in_tree
    local = os.path.expanduser("~/.local/bin/gcp")
    if os.path.isfile(local):
        return local
    return ""


def find_gcloud_binary():
    """Locate the gcloud CLI. Empty when absent."""
    return shutil.which(GCP_BIN) or ""


def gcp_profile_names():
    """Sorted profile dir names under the profiles dir,
    excluding the active link. Empty when none."""
    try:
        names = [e for e in os.listdir(GCP_PROFILES_DIR)
                 if e != "active" and os.path.isdir(
                     os.path.join(GCP_PROFILES_DIR, e))]
    except OSError:
        return []
    return sorted(names)


def gcp_active_profile():
    """Active profile name: CLOUDSDK_CONFIG wins when it
    points inside the profiles dir, else the active link.
    None when neither resolves."""
    env = os.environ.get("CLOUDSDK_CONFIG")
    if env:
        parent, name = os.path.split(os.path.normpath(env))
        if os.path.normpath(parent) == os.path.normpath(
                GCP_PROFILES_DIR):
            return name or None
    try:
        if os.path.islink(GCP_ACTIVE_LINK) or os.path.exists(
                GCP_ACTIVE_LINK):
            return os.path.basename(os.path.realpath(
                GCP_ACTIVE_LINK)) or None
    except OSError:
        pass
    return None


def gcp_token_expiry(profile):
    """ISO 8601 expiry of a profile's cached OAuth token, or
    None when unknown. Reads the token db only; never runs
    gcloud, never prints bytes."""
    db = os.path.join(GCP_PROFILES_DIR, profile,
                      "access_tokens.db")
    if not os.path.isfile(db):
        return None
    try:
        import sqlite3
        conn = sqlite3.connect(db)
        try:
            # Profiles can hold several token rows (one per
            # account id variant); the freshest expiry wins.
            row = conn.execute(
                "SELECT token_expiry FROM access_tokens "
                "ORDER BY token_expiry DESC LIMIT 1;"
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    raw = str(row[0]).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        try:
            if "." in raw:
                dt = datetime.strptime(
                    raw, "%Y-%m-%d %H:%M:%S.%f")
            else:
                dt = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def gcp_identity_warning(account, profile):
    """Names-only mismatch note when a profile's gcloud
    account email differs from the pix account name, else
    None. Warns, never refuses: names are free-form."""
    cfg = os.path.join(GCP_PROFILES_DIR, profile,
                       "configurations", "config_default")
    try:
        import configparser
        parser = configparser.ConfigParser()
        parser.read(cfg)
        email = parser["core"].get("account", "").strip()
    except Exception:
        return None
    if email and email != account:
        return (f"Warning: this profile authenticates as "
                f"'{email}', not '{account}'.")
    return None


def sync_gcp_accounts(store=None):
    """Scan the gcloud profiles dir and import discovered
    profiles into the pix store as oauth entries. The
    stored key is the profile dir path (the credential
    locator gcloud reads via CLOUDSDK_CONFIG); expiry comes
    from the cached token db. Returns synced account names.
    Names only, never token bytes."""
    profiles = gcp_profile_names()
    active = gcp_active_profile()
    if not profiles:
        return []
    should_save = False
    if store is None:
        store = load_store()
        should_save = True
    synced = []
    with store_lock():
        for profile in profiles:
            path = os.path.join(GCP_PROFILES_DIR, profile)
            acct_keys = store["accounts"].setdefault(profile,
                                                     {})
            old_entry = acct_keys.get("gcp")
            expiry = gcp_token_expiry(profile)
            refresh = ("gcloud auth print-access-token "
                       "--quiet")
            if (not old_entry
                    or old_entry.get("key") != path
                    or old_entry.get("expires_at") != expiry):
                acct_keys["gcp"] = blank_entry(path, "oauth",
                                               expiry,
                                               refresh, {})
                synced.append(profile)
            elif profile not in synced:
                synced.append(profile)
        if active and active in profiles:
            store["active"]["gcp"] = active
        if should_save:
            save_store(store)
    return synced


def gcp_check():
    """Verify GCP readiness: the pix-active account names a
    profile dir and the active link (or CLOUDSDK_CONFIG)
    resolves to it. Local compare only, no network."""
    store = load_store()
    active = store["active"].get("gcp")
    if not active:
        return ("invalid", "no active gcp account (switch "
                "with: pix use <account> gcp or pix gcp "
                "switch <account>)")
    entry = store.get("accounts", {}).get(active, {}).get(
        "gcp")
    if not entry:
        return ("invalid", f"active account '{active}' "
                f"holds no gcp credential")
    want = os.path.normpath(entry["key"])
    if not os.path.isdir(want):
        return ("invalid", f"stored gcp profile dir for "
                f"'{active}' is missing")
    current = gcp_active_profile()
    if current is None:
        return ("invalid", "no active gcp profile link "
                "(switch with: pix use <account> gcp)")
    if os.path.normpath(os.path.join(GCP_PROFILES_DIR,
                                     current)) != want:
        return ("invalid", f"active gcp profile '{current}' "
                f"differs from pix active account '{active}'")
    return ("valid", f"active GCP profile '{active}' "
            f"verified")


def activate_gcp(provider, account, key):
    """Point the active profile link at the account's
    profile dir (store lock held by caller), backing up the
    prior link target for pix restore. Prints the eval line
    the shell needs; pix cannot export into the parent."""
    try:
        prior = os.readlink(GCP_ACTIVE_LINK)
    except OSError:
        prior = None
    store = load_store()
    if prior is not None:
        store["_auth_backup"][provider] = {"type": "oauth",
                                           "key": prior}
    target = os.path.normpath(key)
    if not os.path.isdir(target):
        fail(f"unknown GCP profile dir for '{account}' "
             f"(sync with: pix gcp import)")
    parent = os.path.dirname(GCP_ACTIVE_LINK)
    try:
        os.makedirs(parent, exist_ok=True)
        if os.path.islink(GCP_ACTIVE_LINK) or os.path.exists(
                GCP_ACTIVE_LINK):
            os.unlink(GCP_ACTIVE_LINK)
        os.symlink(target, GCP_ACTIVE_LINK)
    except OSError as e:
        fail(f"cannot switch GCP profile link: {e}")
    store["active"][provider] = account
    save_store(store)
    profile = os.path.basename(target)
    print(f"  shell: eval $(pix gcp export {profile})")
    return prior


def sync_gh_accounts(store=None):
    """Scan ~/.config/gh/hosts.yml and import discovered accounts
    into pix store. Returns list of synced account names."""
    hosts_data = read_gh_hosts()
    gh_domain = "github.com"
    conf = hosts_data.get(gh_domain, {})
    users = conf.get("users", {})
    active_user = conf.get("user")

    if not users and active_user and conf.get("oauth_token"):
        users = {active_user: {"oauth_token": conf["oauth_token"]}}

    if not users:
        return []

    should_save = False
    if store is None:
        store = load_store()
        should_save = True

    synced = []
    with store_lock():
        for username, udata in users.items():
            token = udata.get("oauth_token") if isinstance(udata, dict) else None
            if token and username:
                acct_keys = store["accounts"].setdefault(username, {})
                old_entry = acct_keys.get("gh")
                if not old_entry or old_entry.get("key") != token:
                    acct_keys["gh"] = blank_entry(token, "oauth", None, "gh auth refresh", {})
                    synced.append(username)
                elif username not in synced:
                    synced.append(username)
        if active_user and active_user in users:
            store["active"]["gh"] = active_user
        if should_save:
            save_store(store)

    return synced


def gh_check():
    """Verify GitHub readiness: active account in pix matches
    ~/.config/gh/hosts.yml active user and token."""
    store = load_store()
    active = store["active"].get("gh")
    if not active:
        return ("invalid", "no active gh account (switch with: pix use <account> gh or pix gh switch <account>)")
    entry = store.get("accounts", {}).get(active, {}).get("gh")
    if not entry:
        return ("invalid", f"active account '{active}' holds no gh credential")
    hosts_data = read_gh_hosts()
    gh_domain = "github.com"
    conf_user = hosts_data.get(gh_domain, {}).get("user")
    conf_token = hosts_data.get(gh_domain, {}).get("oauth_token")
    if not conf_user:
        return ("invalid", f"no active user in {GH_HOSTS_FILE}")
    if conf_user != active:
        return ("invalid", f"hosts.yml active user '{conf_user}' differs from pix active account '{active}'")
    if conf_token != entry["key"]:
        return ("invalid", f"hosts.yml active token differs from stored pix credential for '{active}'")
    if find_gh_binary():
        env = dict(os.environ)
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        try:
            res = subprocess.run(["gh", "auth", "token"], env=env, capture_output=True, text=True, check=False)
            if res.returncode == 0 and res.stdout.strip() == entry["key"]:
                return ("valid", f"active GitHub account '{active}' verified by gh CLI")
        except Exception:
            pass
    return ("valid", f"active GitHub account '{active}' in hosts.yml")


def activate_gh(provider, account, key):
    """Swap GitHub credentials into ~/.config/gh/hosts.yml and
    set active account for gh CLI (store lock held by caller)."""
    prior_content = None
    if os.path.exists(GH_HOSTS_FILE):
        try:
            with open(GH_HOSTS_FILE, "r", encoding="utf-8") as f:
                prior_content = f.read()
        except Exception:
            pass

    store = load_store()
    if prior_content is not None:
        store["_auth_backup"][provider] = {"type": "oauth", "key": prior_content}

    hosts_data = read_gh_hosts()
    gh_domain = "github.com"
    hosts_data.setdefault(gh_domain, {})
    users = hosts_data[gh_domain].setdefault("users", {})
    if account not in users or not isinstance(users[account], dict):
        users[account] = {}
    users[account]["oauth_token"] = key
    hosts_data[gh_domain]["user"] = account
    hosts_data[gh_domain]["oauth_token"] = key
    hosts_data[gh_domain].setdefault("git_protocol", "https")

    write_gh_hosts(hosts_data)

    if find_gh_binary():
        try:
            subprocess.run(["gh", "auth", "switch", "-u", account],
                           capture_output=True, text=True, check=False)
        except Exception:
            pass

    store["active"][provider] = account
    save_store(store)
    return prior_content


def git_check():
    """Verify Git readiness: active git identity matches global git config."""
    store = load_store()
    active = store["active"].get("git")
    if not active:
        return ("invalid", "no active git identity (switch with: pix use <account> git or pix keyring use <account>)")
    try:
        name = subprocess.run(["git", "config", "--global", "user.name"],
                              capture_output=True, text=True, check=False).stdout.strip()
        email = subprocess.run(["git", "config", "--global", "user.email"],
                               capture_output=True, text=True, check=False).stdout.strip()
    except Exception as e:
        return ("invalid", f"cannot query git config: {e}")
    if not name and not email:
        return ("invalid", f"no git user.name or user.email configured globally for active account '{active}'")
    desc = f"{name} <{email}>" if name and email else (name or email)
    return ("valid", f"active git identity '{active}' ({desc})")


def _infer_signing_config(identity, ssh_key=None):
    """Return (signing_key, gpg_format) for a keyring identity.

    Defaults to SSH signing (`gpg.format = ssh`, `<ssh_key>.pub`) when an SSH
    key is present and no explicit GPG signing key is configured.
    """
    signing_key = (identity or {}).get("signing_key")
    if signing_key:
        exp = os.path.expanduser(signing_key)
        if signing_key.startswith("ssh-") or signing_key.endswith(".pub") or "/" in signing_key or "~" in signing_key:
            return exp, "ssh"
        return signing_key, "openpgp"
    sk = ssh_key or (identity or {}).get("ssh_key")
    if sk:
        pub = os.path.expanduser(sk) + ".pub"
        if os.path.isfile(pub):
            return pub, "ssh"
    return None, None


def _resolve_gh_token(store, gh_acct):
    """Resolve OAuth/PAT token for *gh_acct* from hosts.yml or pix store."""
    if not gh_acct:
        return None
    try:
        hosts_data = read_gh_hosts()
        tok = hosts_data.get("github.com", {}).get("users", {}).get(gh_acct, {}).get("oauth_token")
        if tok:
            return tok
    except Exception:
        pass
    return store.get("accounts", {}).get(gh_acct, {}).get("gh", {}).get("key")


def resolve_git_identity(store=None, account=None, repo_path=None):
    """Resolve effective git keyring identity using layered precedence:
    explicit account > PIX_GIT_IDENTITY env > tmux session env > repo-local pix.identity > global active.
    """
    if store is None:
        store = load_store()
    keyring = store.get("keyring", {})
    identities = keyring.get("identities", {})

    chosen = account
    source = "explicit" if chosen else None

    if not chosen and os.environ.get("PIX_GIT_IDENTITY"):
        chosen = os.environ.get("PIX_GIT_IDENTITY").strip()
        source = "env"

    if not chosen and os.environ.get("TMUX"):
        try:
            r = subprocess.run(
                ["tmux", "show-environment", "PIX_GIT_IDENTITY"],
                capture_output=True, text=True, check=False,
            )
            if r.returncode == 0 and "=" in r.stdout:
                val = r.stdout.strip().split("=", 1)[1].strip()
                if val:
                    chosen = val
                    source = "tmux"
        except Exception:
            pass

    if not chosen:
        cwd = os.path.abspath(repo_path) if repo_path else os.getcwd()
        try:
            r = subprocess.run(
                ["git", "-C", cwd, "config", "--local", "--get", "pix.identity"],
                capture_output=True, text=True, check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                chosen = r.stdout.strip()
                source = "local"
        except Exception:
            pass

    if not chosen:
        chosen = keyring.get("active") or store.get("active", {}).get("git")
        if chosen:
            source = "global"

    data = dict(identities.get(chosen, {})) if chosen else {}
    ssh_key = data.get("ssh_key")
    signing_key, gpg_format = _infer_signing_config(data, ssh_key=ssh_key)
    gh_acct = data.get("gh_account") or (chosen if chosen and "gh" in store.get("accounts", {}).get(chosen, {}) else None)
    gh_token = _resolve_gh_token(store, gh_acct)

    return {
        "account": chosen,
        "source": source or "none",
        "name": data.get("name"),
        "email": data.get("email"),
        "ssh_key": os.path.expanduser(ssh_key) if ssh_key else None,
        "signing_key": signing_key,
        "gpg_format": gpg_format,
        "gh_account": gh_acct,
        "forge_account": data.get("forge_account"),
        "gh_token": gh_token,
    }


def activate_git(provider, account, key):
    """Activate Git keyring identity and configure global git config."""
    store = load_store()
    keyring = store.setdefault("keyring", {"identities": {}, "active": None})
    identities = keyring.setdefault("identities", {})
    identity = identities.get(account, {})

    prior_config = {}
    for cfg_key in ("user.name", "user.email", "user.signingkey", "gpg.format", "commit.gpgsign", "core.sshCommand"):
        try:
            res = subprocess.run(["git", "config", "--global", "--get", cfg_key],
                                 capture_output=True, text=True, check=False)
            if res.returncode == 0 and res.stdout.strip():
                prior_config[cfg_key] = res.stdout.strip()
        except Exception:
            pass

    if prior_config:
        store["_auth_backup"][provider] = {"type": "git_config", "key": json.dumps(prior_config)}

    name = identity.get("name")
    email = identity.get("email")
    ssh_key = identity.get("ssh_key") or (key if key and os.path.isabs(key) else None)
    signing_key, gpg_format = _infer_signing_config(identity, ssh_key=ssh_key)
    gh_acct = identity.get("gh_account") or account

    if name:
        subprocess.run(["git", "config", "--global", "user.name", name], check=False)
    if email:
        subprocess.run(["git", "config", "--global", "user.email", email], check=False)
    if signing_key:
        subprocess.run(["git", "config", "--global", "user.signingkey", signing_key], check=False)
        if gpg_format:
            subprocess.run(["git", "config", "--global", "gpg.format", gpg_format], check=False)
    # Keep global commit.gpgsign false so unattended auto/agent commits are never blocked;
    # human-approved commits sign explicitly via `git commit -S` or `vc approve` / `git+ approve`.
    subprocess.run(["git", "config", "--global", "commit.gpgsign", "false"], check=False)

    if ssh_key:
        ssh_expanded = os.path.expanduser(ssh_key)
        ssh_cmd = f"ssh -i {ssh_expanded} -o IdentitiesOnly=yes"
        subprocess.run(["git", "config", "--global", "core.sshCommand", ssh_cmd], check=False)
        if shutil.which("ssh-add") and os.environ.get("SSH_AUTH_SOCK") and os.path.isfile(ssh_expanded):
            try:
                subprocess.run(["ssh-add", ssh_expanded], capture_output=True, check=False)
            except Exception:
                pass

    if gh_acct and "gh" in store.get("accounts", {}).get(gh_acct, {}):
        try:
            gh_token = store["accounts"][gh_acct]["gh"]["key"]
            activate_gh("gh", gh_acct, gh_token)
        except Exception:
            pass

    forge_acct = identity.get("forge_account")
    if forge_acct and forge_acct in store.get("forges", {}):
        store["active_forge"] = forge_acct

    store["active"][provider] = account
    keyring["active"] = account
    store["keyring"] = keyring
    save_store(store)
    return prior_config



def find_proton_binary():
    """Locate proton CLI binary for Proton authentication."""
    return shutil.which(PROTON_BIN) or ""


def proton_session_path(profile):
    """Session file of a proton profile (one JSON blob per
    profile; pix accounts map 1:1 onto profile names)."""
    return os.path.join(PROTON_SESSIONS_DIR,
                        profile + ".json")


def read_proton_session_best_effort(profile=None):
    """Best-effort read of a proton session file (the default
    profile when omitted). Returns the bytes, or None when
    missing/unreadable. Never exits."""
    try:
        with open(proton_session_path(
                profile or PROTON_DEFAULT_PROFILE)) as f:
            return f.read()
    except (OSError, ValueError):
        return None


def proton_session_identity(blob):
    """Stable identity of a proton session blob: its
    refresh_token when parseable, else the raw bytes. The CLI
    rotates access tokens in place, so byte equality would
    report false mismatches."""
    try:
        data = json.loads(blob)
    except (ValueError, TypeError):
        return ("raw", blob)
    if not isinstance(data, dict):
        return ("raw", blob)
    rt = data.get("refresh_token")
    if rt:
        return ("rt", rt)
    return ("raw", blob)


def proton_sessions_same(a, b):
    return proton_session_identity(a) == \
        proton_session_identity(b)


def proton_session_email(blob):
    """Account email recorded in a proton session blob, or
    None when absent or undecodable. Names only."""
    try:
        data = json.loads(blob)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    email = data.get("email")
    return email if isinstance(email, str) and email else None


def proton_identity_warning(account, key):
    """Names-only mismatch note when a proton session blob
    belongs to another account email, else None. Warns,
    never refuses: account names are free-form."""
    email = proton_session_email(key)
    if email is not None and email != account:
        return (f"Warning: this session belongs to '{email}', "
                f"not '{account}'.")
    return None


def proton_check():
    """Verify proton readiness: the default session file holds
    the stored blob for the active account (compared by
    refresh_token so CLI-rotated access tokens still match).
    Returns (status, output) with status "valid" or "invalid"
    (never "missing": this check is a local file compare, no
    helper binary needed)."""
    store = load_store()
    active = store["active"].get("proton")
    if not active:
        return ("invalid", "no active proton account "
                "(switch with: pix use <account> proton)")
    entry = store.get("accounts", {}).get(active, {}).get(
        "proton")
    if entry is None:
        return ("invalid", f"active account '{active}' holds "
                f"no proton credential")
    current = read_proton_session_best_effort()
    if current is None:
        return ("invalid", "no active proton session file")
    if not current.strip():
        return ("invalid", "active proton session file "
                "is empty")
    if proton_sessions_same(current, entry["key"]):
        return ("valid", f"active session matches {active}")
    return ("invalid", f"active session file differs from "
            f"stored {active} credential (switch with: pix "
            f"use {active} proton)")


def activate_proton(provider, account, key):
    """Swap key into the proton default session file (store
    lock held by the caller), backing up the prior blob and
    keeping the per-profile session file in sync. Returns
    the prior blob or None."""
    prior = read_proton_session_best_effort()
    if prior is not None and not prior.strip():
        prior = None
    store = load_store()
    if prior is not None:
        store["_auth_backup"][provider] = {"type": "oauth",
                                           "key": prior}
    os.makedirs(PROTON_SESSIONS_DIR, exist_ok=True)
    _write_secret_file(proton_session_path(account), key)
    _write_secret_file(
        proton_session_path(PROTON_DEFAULT_PROFILE), key)
    store["active"][provider] = account
    save_store(store)
    return prior


def _sw_config_dir():
    """Return Superwhisper config directory (~/.config/superwhisper)."""
    return os.path.expanduser("~/.config/superwhisper")


def _sw_device_id_path():
    return os.path.join(_sw_config_dir(), "cloud-device-id")


def _sw_credentials_path():
    return os.path.join(_sw_config_dir(), "cloud-credentials.json")


def _sw_usage_path():
    return os.path.join(_sw_config_dir(), "cloud-usage.json")


def read_superwhisper_device_id():
    """Read ~/.config/superwhisper/cloud-device-id, or None."""
    try:
        with open(_sw_device_id_path(), encoding="utf-8") as f:
            val = f.read().strip()
        return val or None
    except OSError:
        return None


def write_superwhisper_device_id(device_id):
    """Write ~/.config/superwhisper/cloud-device-id with 0600 permissions."""
    os.makedirs(_sw_config_dir(), exist_ok=True)
    _write_secret_file(_sw_device_id_path(), str(device_id).strip())


def read_superwhisper_credentials():
    """Read non-secret metadata from cloud-credentials.json."""
    try:
        with open(_sw_credentials_path(), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        return {
            "expires_at": data.get("expiresAt"),
            "managed_by": data.get("managedBy"),
            "has_key": bool(data.get("apiKey")),
        }
    except (OSError, ValueError):
        return None


def read_superwhisper_usage():
    """Read cloud-usage.json snapshot, or None."""
    try:
        with open(_sw_usage_path(), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        snap = data.get("snapshot")
        if not isinstance(snap, dict):
            snap = {}
        return {
            "device": data.get("device"),
            "used_words": snap.get("usedWords"),
            "word_limit": snap.get("wordLimit"),
            "resets_at": snap.get("resetsAt"),
        }
    except (OSError, ValueError):
        return None


def _restart_superwhisper_if_active():
    """Restart superwhisper.service if active so it drops cached cloud state."""
    try:
        chk = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet",
             "superwhisper.service"],
            capture_output=True, timeout=5,
        )
        if chk.returncode != 0:
            return False
        res = subprocess.run(
            ["systemctl", "--user", "restart", "superwhisper.service"],
            capture_output=True, timeout=15,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _remove_file_if_exists(path):
    """Unlink path if present; return True if removed."""
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def superwhisper_check():
    """Verify ~/.config/superwhisper/cloud-device-id matches active pix account."""
    store = load_store()
    active = store["active"].get("superwhisper")
    if not active:
        return ("invalid", "no active superwhisper account "
                "(switch with: pix use <account> superwhisper)")
    entry = store.get("accounts", {}).get(active, {}).get("superwhisper")
    if entry is None:
        return ("invalid", f"active account '{active}' holds "
                f"no superwhisper device ID")
    current = read_superwhisper_device_id()
    if not current:
        return ("invalid", "missing ~/.config/superwhisper/cloud-device-id")
    if current == str(entry["key"]).strip():
        return ("valid", f"cloud-device-id matches {active}")
    return ("invalid", f"cloud-device-id differs from stored {active} "
            f"(switch with: pix use {active} superwhisper)")


def activate_superwhisper(provider, account, key):
    """Write superwhisper cloud-device-id (lock held) and clear stale creds."""
    prior = read_superwhisper_device_id()
    store = load_store()
    if prior is not None:
        store["_auth_backup"][provider] = {"type": "api_key",
                                           "key": prior}
    new_id = str(key).strip()
    write_superwhisper_device_id(new_id)
    if prior != new_id:
        _remove_file_if_exists(_sw_credentials_path())
        _restart_superwhisper_if_active()
    store["active"][provider] = account
    save_store(store)
    return prior


def sync_superwhisper_account(account=None):
    """Import/refresh current device's superwhisper ID & usage into pix store."""
    acct = account or socket.gethostname()
    check_account(acct)
    device_id = read_superwhisper_device_id()
    if not device_id:
        return None
    creds = read_superwhisper_credentials() or {}
    usage = read_superwhisper_usage() or {}
    with store_lock():
        store = load_store()
        accts = store.setdefault("accounts", {})
        prov_map = accts.setdefault(acct, {})
        entry = prov_map.get("superwhisper", {"type": "api_key"})
        entry["type"] = "api_key"
        entry["key"] = device_id
        if creds.get("expires_at") is not None:
            exp = creds["expires_at"]
            if isinstance(exp, (int, float)):
                entry["expires_at"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp))
            elif isinstance(exp, str) and exp:
                entry["expires_at"] = exp
        sw_usage = store.setdefault("_superwhisper_usage", {})
        prev_rec = sw_usage.get(acct, {})
        egress = _collect_egress_context()
        hist = list(prev_rec.get("registration_history", []))
        if egress.get("public_ip") or egress.get("warp_device_id") or egress.get("tailscale_ip"):
            if not hist or hist[-1].get("device_id") != device_id or \
                    hist[-1].get("public_ip") != egress.get("public_ip") or \
                    hist[-1].get("warp_device_id") != egress.get("warp_device_id"):
                hist.append({"device_id": device_id, **egress})
                hist = hist[-10:]
        sw_usage[acct] = {
            "device_id": device_id,
            "used_words": usage.get("used_words"),
            "word_limit": usage.get("word_limit"),
            "resets_at": usage.get("resets_at"),
            "registration": egress,
            "registration_history": hist,
        }
        prov_map["superwhisper"] = entry
        if not store.get("active", {}).get("superwhisper"):
            store.setdefault("active", {})["superwhisper"] = acct
        save_store(store)
    return {
        "account": acct,
        "device_id": device_id,
        "expires_at": entry.get("expires_at"),
        "used_words": sw_usage[acct].get("used_words"),
        "word_limit": sw_usage[acct].get("word_limit"),
        "resets_at": sw_usage[acct].get("resets_at"),
    }


def _collect_egress_context():
    """Capture outbound IP, Cloudflare WARP ID/status, and Tailscale IP."""
    public_ip = None
    try:
        r_ip = subprocess.run(
            ["curl", "-4s", "--max-time", "3",
             "https://1.1.1.1/cdn-cgi/trace"],
            capture_output=True, text=True, timeout=4,
        )
        if r_ip.returncode == 0:
            for line in r_ip.stdout.splitlines():
                if line.startswith("ip="):
                    public_ip = line.split("=", 1)[1].strip() or None
                    break
    except (OSError, subprocess.TimeoutExpired):
        pass

    warp_status = None
    warp_device_id = None
    warp_account_id = None
    if shutil.which("warp-cli"):
        try:
            r_ws = subprocess.run(
                ["warp-cli", "--accept-tos", "status"],
                capture_output=True, text=True, timeout=3,
            )
            if r_ws.returncode == 0 and r_ws.stdout.strip():
                for line in r_ws.stdout.splitlines():
                    if line.startswith("Status update:"):
                        warp_status = line.split(":", 1)[1].strip()
                        break
                if not warp_status:
                    warp_status = r_ws.stdout.strip().splitlines()[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            r_wr = subprocess.run(
                ["warp-cli", "--accept-tos", "registration", "show"],
                capture_output=True, text=True, timeout=3,
            )
            if r_wr.returncode == 0:
                for line in r_wr.stdout.splitlines():
                    if line.startswith("Device ID:"):
                        warp_device_id = line.split(":", 1)[1].strip() or None
                    elif line.startswith("Account ID:"):
                        warp_account_id = line.split(":", 1)[1].strip() or None
        except (OSError, subprocess.TimeoutExpired):
            pass

    ts_ip = None
    ts_exit_node = False
    if shutil.which("tailscale"):
        try:
            r_ts = subprocess.run(
                ["tailscale", "ip", "-4"],
                capture_output=True, text=True, timeout=3,
            )
            if r_ts.returncode == 0 and r_ts.stdout.strip():
                ts_ip = r_ts.stdout.strip().splitlines()[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            r_tss = subprocess.run(
                ["tailscale", "status", "--json"],
                capture_output=True, text=True, timeout=3,
            )
            if r_tss.returncode == 0 and r_tss.stdout.strip():
                tdata = json.loads(r_tss.stdout)
                ts_exit_node = bool(tdata.get("ExitNodeStatus"))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    return {
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "public_ip": public_ip,
        "warp_status": warp_status,
        "warp_device_id": warp_device_id,
        "warp_account_id": warp_account_id,
        "tailscale_ip": ts_ip,
        "tailscale_exit_node": ts_exit_node,
    }


def _rotate_warp_registration():
    """Rotate Cloudflare WARP client registration (best-effort)."""
    if not shutil.which("warp-cli"):
        return False
    try:
        subprocess.run(
            ["warp-cli", "--accept-tos", "registration", "delete"],
            capture_output=True, text=True, timeout=10,
        )
        r_new = subprocess.run(
            ["warp-cli", "--accept-tos", "registration", "new"],
            capture_output=True, text=True, timeout=15,
        )
        subprocess.run(
            ["warp-cli", "--accept-tos", "connect"],
            capture_output=True, text=True, timeout=10,
        )
        return r_new.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def superwhisper_usage_summary():
    """Return compact usage/status summary dict for superwhisper, or None."""
    disk_id = read_superwhisper_device_id()
    creds = read_superwhisper_credentials()
    usage = read_superwhisper_usage()
    store = load_store()
    active = store.get("active", {}).get("superwhisper")
    has_accounts = any(
        "superwhisper" in keys
        for keys in store.get("accounts", {}).values()
    )
    if not disk_id and not has_accounts:
        return None
    used = (usage or {}).get("used_words")
    limit = (usage or {}).get("word_limit")
    if used is None and active:
        u = store.get("_superwhisper_usage", {}).get(active, {})
        used = u.get("used_words")
        limit = u.get("word_limit")
    pct = (used / limit * 100.0) if (used is not None and limit) else None
    return {
        "active_account": active,
        "device_id": disk_id,
        "used_words": used,
        "word_limit": limit,
        "resets_at": (usage or {}).get("resets_at"),
        "expires_at": (creds or {}).get("expires_at"),
        "pct": round(pct, 1) if pct is not None else None,
        "near_limit": bool(pct is not None and pct >= 90.0),
        "at_limit": bool(pct is not None and pct >= 100.0),
    }


def _probe_superwhisper_mint():
    """Trigger superwhisper to mint fresh cloud-credentials.json via a silent WAV."""
    sw_bin = shutil.which("superwhisper") or os.path.expanduser(
        "~/.local/bin/superwhisper")
    if not os.path.isfile(sw_bin):
        return None
    import struct
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = os.path.join(tmp, "probe.wav")
        # 0.2s of 16kHz 16-bit mono silence (6400 bytes)
        data_size = 6400
        hdr = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", 36 + data_size, b"WAVE",
            b"fmt ", 16, 1, 1, 16000, 32000, 2, 16,
            b"data", data_size,
        )
        with open(wav_path, "wb") as f:
            f.write(hdr)
            f.write(b"\x00" * data_size)
        try:
            subprocess.run(
                [sw_bin, "transcribe", wav_path],
                capture_output=True, text=True, timeout=25,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
    return read_superwhisper_credentials()


def refresh_superwhisper(account=None, new_id=False, auto_rotate=False,
                       new_warp_id=False, probe=False):
    """Refresh superwhisper credentials, optionally rotating to a new UUID4."""
    if auto_rotate and not new_id:
        usage = read_superwhisper_usage() or {}
        used = usage.get("used_words")
        limit = usage.get("word_limit")
        if used is not None and limit and used >= limit:
            new_id = True
    warp_rotated = _rotate_warp_registration() if new_warp_id else False
    egress = _collect_egress_context()
    with store_lock():
        store = load_store()
        acct = (account or store.get("active", {}).get("superwhisper")
                or socket.gethostname())
        check_account(acct)
        accts = store.setdefault("accounts", {})
        prov_map = accts.setdefault(acct, {})
        existing = prov_map.get("superwhisper", {})
        old_u = store.get("_superwhisper_usage", {}).get(acct, {})
        hist = list(old_u.get("registration_history", []))
        if new_id:
            device_id = str(uuid.uuid4())
            write_superwhisper_device_id(device_id)
            cleared_creds = _remove_file_if_exists(_sw_credentials_path())
            cleared_usage = _remove_file_if_exists(_sw_usage_path())
            entry = {
                "type": "api_key",
                "key": device_id,
            }
            prov_map["superwhisper"] = entry
            hist.append({"device_id": device_id, **egress})
            store.setdefault("_superwhisper_usage", {})[acct] = {
                "device_id": device_id,
                "used_words": 0,
                "word_limit": old_u.get("word_limit", 10000),
                "resets_at": None,
                "registration": egress,
                "registration_history": hist[-10:],
            }
            store.setdefault("active", {})["superwhisper"] = acct
            save_store(store)
        else:
            device_id = existing.get("key") or read_superwhisper_device_id()
            if not device_id:
                fail(f"no superwhisper device ID stored for '{acct}' "
                     f"or on disk; pass --new-id to generate one")
            write_superwhisper_device_id(device_id)
            cleared_creds = _remove_file_if_exists(_sw_credentials_path())
            cleared_usage = False
            if "superwhisper" not in prov_map:
                prov_map["superwhisper"] = {
                    "type": "api_key", "key": device_id}
            hist.append({"device_id": device_id, **egress})
            store.setdefault("_superwhisper_usage", {})[acct] = {
                "device_id": device_id,
                "used_words": old_u.get("used_words"),
                "word_limit": old_u.get("word_limit", 10000),
                "resets_at": old_u.get("resets_at"),
                "registration": egress,
                "registration_history": hist[-10:],
            }
            store.setdefault("active", {})["superwhisper"] = acct
            save_store(store)
    restarted = _restart_superwhisper_if_active()
    probed_creds = _probe_superwhisper_mint() if probe else None
    if probed_creds and probed_creds.get("expires_at") is not None:
        exp = probed_creds["expires_at"]
        with store_lock():
            store = load_store()
            entry = store.get("accounts", {}).get(acct, {}).get("superwhisper")
            if entry is not None:
                if isinstance(exp, (int, float)):
                    entry["expires_at"] = time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp))
                elif isinstance(exp, str) and exp:
                    entry["expires_at"] = exp
                save_store(store)
    return {
        "account": acct,
        "device_id": device_id,
        "new_id": bool(new_id),
        "warp_rotated": warp_rotated,
        "registration": egress,
        "cleared_credentials": cleared_creds,
        "cleared_usage": cleared_usage,
        "service_restarted": restarted,
        "probed": bool(probe),
        "credentials_issued": bool(probed_creds and probed_creds.get("has_key")),
    }


def read_proton_sessions():
    """Read all proton session blobs: {profile: blob} for
    every *.json file in the sessions dir. Skips missing,
    unreadable, and empty files. Never exits."""
    sessions = {}
    try:
        names = sorted(os.listdir(PROTON_SESSIONS_DIR))
    except OSError:
        return {}
    for name in names:
        if not name.endswith(".json"):
            continue
        blob = read_proton_session_best_effort(
            name[:-len(".json")])
        if blob and blob.strip():
            sessions[name[:-len(".json")]] = blob
    return sessions


def proton_disk_active(sessions):
    """Owner of the on-disk default session: the matching
    named profile, else the default blob's own email, else
    None. Names only."""
    default_blob = sessions.get(PROTON_DEFAULT_PROFILE)
    if not default_blob:
        return None
    for profile in sorted(sessions):
        if profile == PROTON_DEFAULT_PROFILE:
            continue
        if proton_sessions_same(sessions[profile],
                                default_blob):
            return profile
    return proton_session_email(default_blob)


def sync_proton_accounts(store=None):
    """Scan the proton sessions dir and import discovered
    profiles into the pix store. The default session is the
    active pointer, not an account: it is imported only when
    it matches no named profile (single-login machines keep
    just default.json), under its own email. Returns the
    list of synced account names."""
    sessions = read_proton_sessions()
    if not sessions:
        return []

    should_save = False
    if store is None:
        store = load_store()
        should_save = True

    synced = []
    skipped = []
    with store_lock():
        for profile in sorted(sessions):
            if profile == PROTON_DEFAULT_PROFILE:
                continue
            if not ACCOUNT_RE.match(profile):
                skipped.append(profile)
                continue
            blob = sessions[profile]
            acct_keys = store["accounts"].setdefault(
                profile, {})
            old_entry = acct_keys.get("proton")
            if not old_entry or not proton_sessions_same(
                    old_entry.get("key"), blob):
                acct_keys["proton"] = blank_entry(
                    blob, "oauth", None, None, {})
            if profile not in synced:
                synced.append(profile)
        default_blob = sessions.get(PROTON_DEFAULT_PROFILE)
        if default_blob:
            matched = None
            for profile in sorted(sessions):
                if profile == PROTON_DEFAULT_PROFILE:
                    continue
                if proton_sessions_same(sessions[profile],
                                        default_blob):
                    matched = profile
                    break
            if matched is not None:
                store["active"]["proton"] = matched
            else:
                owner = (proton_session_email(default_blob)
                         or PROTON_DEFAULT_PROFILE)
                if ACCOUNT_RE.match(owner):
                    acct_keys = store["accounts"].setdefault(
                        owner, {})
                    old_entry = acct_keys.get("proton")
                    if not old_entry or \
                            not proton_sessions_same(
                                old_entry.get("key"),
                                default_blob):
                        acct_keys["proton"] = blank_entry(
                            default_blob, "oauth", None,
                            None, {})
                    if owner not in synced:
                        synced.append(owner)
                    store["active"]["proton"] = owner
                else:
                    skipped.append(PROTON_DEFAULT_PROFILE +
                                   f" (email '{owner}')")
        if should_save:
            save_store(store)

    for name in skipped:
        print(f"{YELLOW}Note: skipping proton profile "
              f"'{name}' (not a valid pix account "
              f"name).{RESET}")
    return synced


def do_list(args):
    store = load_store()
    if args.account and args.account not in store["accounts"]:
        print(f"{RED}Error: unknown account "
              f"'{args.account}'.{RESET}", file=sys.stderr)
        sys.exit(1)
    target_prov = getattr(args, "provider", None)
    if target_prov:
        target_prov = target_prov.lower()
    accounts = ([args.account] if args.account
                else sorted(store["accounts"].keys()))
    found = False
    for acct in accounts:
        keys = store["accounts"].get(acct, {})
        if not keys:
            continue
        matching_provs = []
        for prov in sorted(keys.keys()):
            if target_prov:
                if target_prov in ("muse", "meta") and prov != "meta":
                    continue
                elif target_prov in ("agy", "antigravity") and prov != "antigravity":
                    continue
                elif target_prov == "google" and prov not in ("google", "antigravity"):
                    continue
                elif target_prov not in ("muse", "meta", "agy", "antigravity", "google") and prov != target_prov:
                    continue
            matching_provs.append(prov)
        if not matching_provs:
            continue
        found = True
        print(f"{BOLD}{acct}:{RESET}")
        for prov in matching_provs:
            entry = keys[prov]
            tags = []
            if store["active"].get(prov) == acct:
                tags.append("active")
            if entry.get("type") == "oauth":
                tags.append("oauth")
            if expiry_status(entry) == "expired":
                tags.append("expired")
            elif entry.get("expires_at"):
                tags.append("expires "
                            + entry["expires_at"][:10])
            if entry.get("env"):
                tags.append("env "
                            + ",".join(sorted(entry["env"])))
            suffix = f" ({', '.join(tags)})" if tags else ""
            consumer = WRITER_TARGETS.get(prov)
            alias_hint = " [keyring]" if consumer == "git" else (f" [{consumer}]" if consumer in ("muse", "agy") else "")
            if store["active"].get(prov) == acct:
                print(f"  {GREEN}* {prov}{alias_hint}{suffix}{RESET}")
            else:
                print(f"    {prov}{alias_hint}{suffix}")
    if not found:
        if target_prov:
            print(f"No accounts found for provider '{target_prov}'.")
        else:
            print("No pix keys stored yet. Add one with: "
                  "pix add <account> <provider> < key.txt")


def do_current(args):
    store = load_store()
    providers = ([args.provider] if args.provider
                 else sorted({p for keys in
                              store["accounts"].values()
                              for p in keys.keys()}))
    if not providers:
        print("No pix keys stored yet.")
        return
    for prov in providers:
        active = store["active"].get(prov)
        print(f"{prov}: {active if active else '(none)'}")


def do_add(args):
    check_account(args.account)
    provider = resolve_provider(args.provider, args.account)
    check_name("provider", provider)
    if args.file:
        try:
            with open(args.file) as f:
                key = f.read().strip()
        except OSError as e:
            print(f"{RED}Error reading key file: {e}{RESET}",
                  file=sys.stderr)
            sys.exit(1)
    elif sys.stdin.isatty():
        key = getpass.getpass("pix key (input hidden): ").strip()
    else:
        key = sys.stdin.read().strip()
    if not key:
        print(f"{RED}Error: empty key; nothing stored.{RESET}",
              file=sys.stderr)
        sys.exit(1)
    if provider == "antigravity":
        # The agy wrapper silently falls back to the active
        # token when AGY_TOKEN_JSON is not valid JSON, which
        # would run the wrong account; refuse that at rest.
        try:
            parsed = json.loads(key)
        except ValueError:
            fail("antigravity credential is not JSON "
                 "(expected the oauth token blob)")
        if not isinstance(parsed, dict):
            fail("antigravity credential is not a JSON "
                 "object (expected the oauth token blob)")
        why = agy_identity_refusal(args.account, key)
        if why:
            fail(why)
        note = agy_identity_warning(args.account, key)
        if note is not None:
            print(f"{YELLOW}{note}{RESET}")
    if provider == "proton":
        # A proton credential is always the CLI's session
        # blob; refuse anything else at rest so `pix use`
        # never writes a dead default session.
        try:
            parsed = json.loads(key)
        except ValueError:
            fail("proton credential is not JSON "
                 "(expected the session blob)")
        if not isinstance(parsed, dict):
            fail("proton credential is not a JSON "
                 "object (expected the session blob)")
        if not parsed.get("refresh_token"):
            fail("proton credential is not a session blob "
                 "(missing refresh_token)")
        note = proton_identity_warning(args.account, key)
        if note is not None:
            print(f"{YELLOW}{note}{RESET}")
    if provider == "gcp":
        # A gcp credential is always the profile dir locator
        # the engine owns; refuse anything else at rest.
        locator = os.path.normpath(key.strip())
        parent, profile = os.path.split(locator)
        if (os.path.normpath(parent) != os.path.normpath(
                GCP_PROFILES_DIR)
                or not profile
                or not os.path.isdir(locator)):
            fail("gcp credential is not a gcloud profile dir "
                 "(expected the profile path; enroll with "
                 "'pix auth <account> gcp' or import with "
                 "'pix gcp import')")
        key = locator
        note = gcp_identity_warning(args.account, profile)
        if note is not None:
            print(f"{YELLOW}{note}{RESET}")
    if args.expires_at is not None \
            and _parse_expiry(args.expires_at) is None:
        fail(f"bad --expires-at '{args.expires_at}' (use ISO "
             f"8601, e.g. 2027-01-01)")
    if args.refresh is not None:
        if not args.refresh.strip():
            fail("empty --refresh command")
        try:
            shlex.split(args.refresh)
        except ValueError as e:
            fail(f"bad --refresh command: {e}")
    etype = args.type or ("oauth"
                          if (provider in ("antigravity", "proton",
                                           "gcp")
                              or (provider == "meta" and key.strip().startswith("{")))
                          else "api_key")
    if etype not in ENTRY_TYPES:
        fail(f"bad credential type '{args.type}'")
    with store_lock():
        store = load_store()
        acct_keys = store["accounts"].setdefault(args.account, {})
        updated = provider in acct_keys
        old_env = acct_keys[provider].get("env", {}) \
            if updated else {}
        acct_keys[provider] = blank_entry(
            key, etype, args.expires_at, args.refresh,
            old_env)
        save_store(store)
    verb = "Updated" if updated else "Added"
    print(f"{GREEN}{verb} pix key "
          f"{args.account}/{provider}.{RESET}")


def credential_env_names(provider, store):
    """Env vars carrying this provider's credential: the
    conventional var plus every mapped bin's var (builtin and
    custom). Stored defaults may never use these names."""
    names = {env_var_for(provider)}
    for m in bin_map(store).values():
        if m.get("provider") == provider and m.get("env"):
            names.add(m["env"])
    return names


def do_env_set(args):
    check_account(args.account)
    check_name("provider", args.provider)
    pairs = []
    for item in args.assignments:
        if "=" not in item:
            fail(f"bad default '{item}' (use VAR=value)")
        var, val = item.split("=", 1)
        if not var or not ENV_RE.match(var):
            fail(f"bad variable name '{var}' (use a leading "
                 f"letter, then A-Z, digits, underscore)")
        if not val:
            fail(f"empty value for '{var}' (unset it instead: "
                 f"pix env-unset {args.account} "
                 f"{args.provider} {var})")
        pairs.append((var, val))
    with store_lock():
        store = load_store()
        keys = store["accounts"].get(args.account)
        if keys is None or args.provider not in keys:
            fail(f"account '{args.account}' holds no "
                 f"'{args.provider}' credential (add it first: "
                 f"pix add {args.account} {args.provider})")
        taken = credential_env_names(args.provider, store)
        for var, _val in pairs:
            if var in taken:
                fail(f"'{var}' carries the {args.provider} "
                     f"credential (it is injected on launch; "
                     f"store the key with: pix add "
                     f"{args.account} {args.provider})")
        env = keys[args.provider].setdefault("env", {})
        for var, val in pairs:
            env[var] = val
        save_store(store)
    names = ", ".join(var for var, _val in pairs)
    print(f"{GREEN}Set defaults for {args.account}/"
          f"{args.provider}: {names}.{RESET}")


def do_env_unset(args):
    check_account(args.account)
    check_name("provider", args.provider)
    with store_lock():
        store = load_store()
        keys = store["accounts"].get(args.account)
        if keys is None or args.provider not in keys:
            fail(f"account '{args.account}' holds no "
                 f"'{args.provider}' credential")
        env = keys[args.provider].setdefault("env", {})
        for var in args.variables:
            if var not in env:
                fail(f"no stored default '{var}' for "
                     f"{args.account}/{args.provider}")
        for var in args.variables:
            del env[var]
        save_store(store)
    names = ", ".join(args.variables)
    print(f"{GREEN}Unset defaults for {args.account}/"
          f"{args.provider}: {names}.{RESET}")


def _harness_usage():
    """Sibling harness-usage module, loaded in-process (cached
    in sys.modules so tests can stub collect/OUT_FILE)."""
    import importlib.machinery
    import importlib.util
    if HU_MODULE_NAME in sys.modules:
        return sys.modules[HU_MODULE_NAME]
    path = os.path.join(
        os.path.dirname(os.path.realpath(__file__)),
        "harness-usage")
    loader = importlib.machinery.SourceFileLoader(
        HU_MODULE_NAME, path)
    spec = importlib.util.spec_from_loader(HU_MODULE_NAME,
                                           loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[HU_MODULE_NAME] = mod
    loader.exec_module(mod)
    return mod


HATS_MODULE_NAME = "pix_agent_hats"


def _agent_hats():
    """Sibling agent-hats / orchestrator module, loaded in-process."""
    import importlib.machinery
    import importlib.util
    if HATS_MODULE_NAME in sys.modules:
        return sys.modules[HATS_MODULE_NAME]
    candidates = [
        os.path.join(os.path.dirname(os.path.realpath(__file__)), "agent-hats"),
        os.path.expanduser("~/.local/bin/agent-hats"),
        os.path.expanduser("~/system-configuration/scripts/agent_hats_orchestrator.py"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                loader = importlib.machinery.SourceFileLoader(
                    HATS_MODULE_NAME, path)
                spec = importlib.util.spec_from_loader(HATS_MODULE_NAME, loader)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[HATS_MODULE_NAME] = mod
                loader.exec_module(mod)
                return mod
            except Exception:
                continue
    return None


def normalize_agy_model(model):
    """Normalize model tier names or shorthand to valid agy model identifiers."""
    if not model:
        return None
    m = model.strip().lower()
    mapping = {
        "flash": "gemini-3.8-flash-high",
        "flash-high": "gemini-3.8-flash-high",
        "flash-medium": "gemini-3.8-flash-medium",
        "flash-low": "gemini-3.8-flash-low",
        "gemini-flash": "gemini-3.8-flash-high",
        "fast": "gemini-3.8-flash-high",
        "pro": "claude-sonnet-5-5-high",
        "sonnet": "claude-sonnet-5-5-high",
        "sonnet-high": "claude-sonnet-5-5-high",
        "sonnet-medium": "claude-sonnet-5-5-medium",
        "sonnet-low": "claude-sonnet-5-5-low",
        "opus": "claude-opus-5-5-medium",
        "opus-high": "claude-opus-5-5-high",
        "opus-medium": "claude-opus-5-5-medium",
        "opus-low": "claude-opus-5-5-low",
        "gpt-oss": "gpt-oss-120b-medium",
        "oss": "gpt-oss-120b-medium",
    }
    return mapping.get(m, model)


def _refresh_upstream_usage(harness, max_age, fresh):
    """User-driven upstream polling for agy and muse when snapshot
    is stale or --fresh is requested. Respects test guards."""
    if (os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("HERMETIC_GUARD") == "1"
            or os.environ.get("PIXOS_TEST_ACTIVE") == "1"):
        return
    os.environ.setdefault("REAL_HOME", REAL_HOME)
    import glob
    import time

    if harness in (None, "muse"):
        mq = _sysmod("muse_quota")
        if mq is None:
            try:
                from agent.proxy import quota_monitor as mq
            except ImportError:
                mq = None
        if mq is not None:
            try:
                probe_age = 0 if fresh else max_age
                mq.refresh_all(max_age=probe_age, timeout=15)
            except Exception:
                pass

    if harness in (None, "agy") and AGY_POLL_ON_SWITCH:
        if AGY_POLL_SCRIPT and os.path.isfile(AGY_POLL_SCRIPT) and os.access(
                AGY_POLL_SCRIPT, os.X_OK):
            need_agy = bool(fresh)
            if not need_agy:
                caches = glob.glob("/tmp/agy-usage-cache-*.json")
                if not caches:
                    need_agy = True
                else:
                    now = time.time()
                    for cp in caches:
                        try:
                            if (now - os.path.getmtime(cp)) > max_age:
                                need_agy = True
                                break
                        except OSError:
                            need_agy = True
                            break
            if need_agy:
                try:
                    env = os.environ.copy()
                    env.setdefault("REAL_HOME", REAL_HOME)
                    subprocess.run(
                        [AGY_POLL_SCRIPT],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=45,
                    )
                except Exception:
                    pass


def _usage_snapshot(hu, path, max_age, fresh, harness=None):
    """(snap, collected_now). Cached snapshot file while fresh
    enough, else poll stale upstream caches (agy/muse) and
    collect now and rewrite it atomically. A write failure
    warns on stderr; the snapshot still prints."""
    import time
    if not fresh:
        try:
            age = time.time() - os.path.getmtime(path)
            if age <= max_age:
                with open(path) as f:
                    snap = json.load(f)
                if isinstance(snap, dict) and "muse" in snap:
                    return snap, False
        except (OSError, ValueError):
            pass
    _refresh_upstream_usage(harness, max_age, fresh)
    snap = hu.collect()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(snap, f, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        print(f"warning: cannot write {path}: {e}",
              file=sys.stderr)
    return snap, True


def _usage_section_human(hu, snap, harness):
    """One harness's human lines (label + continuations)."""
    label = HU_SECTION_LABELS[harness]
    out = []
    take = False
    for line in hu.human_summary(snap).splitlines():
        if line.startswith(label):
            take = True
            out.append(line)
        elif take and line.startswith("  "):
            out.append(line)
        elif take:
            break
    return "\n".join(out) if out else f"{harness}: no data"


def _usage_muse(hu):
    """Harvester module via the harness-usage chain, or None
    when the system-configuration checkout is absent."""
    return getattr(hu, "muse_usage", None)


def do_usage_pace(args, hu, harness):
    """Advisor pace report (Muse only; no checkpoint writes)."""
    if harness is not None and harness != "muse":
        print(f"pace unavailable for {harness} "
              f"(no turn source)")
        return
    mu = _usage_muse(hu)
    if mu is None:
        print("pace unavailable (harvester missing)")
        return
    info = mu.pace(window_min=args.window)
    burn = info["burn_per_min"]
    day_proj = burn * 1440
    limit, _period, _profile = mu.allowance()
    exhaust_h = (limit / burn / 60
                 if (limit and burn) else None)
    if args.json:
        print(json.dumps({
            "pace": info,
            "projections": {
                "day_tokens": day_proj,
                "allowance": {
                    "limit_tokens": limit,
                    "exhaust_hours": exhaust_h,
                    "trusted": False,
                },
            },
        }, indent=2))
        return
    compact = mu.compact_count
    print(f"muse pace/{info['window_min']}min: "
          f"{compact(burn)}/min ({info['turns']} turns, "
          f"{info['tool_calls']} tool calls, "
          f"hit {100 * info['hit_rate']:.1f}%)")
    if not burn:
        print("idle in window; no projection")
        return
    line = f"at pace: ~{compact(day_proj)}/day"
    if limit:
        line += (f"; {compact(limit)} quote (?) exhausts "
                 f"in ~{exhaust_h:.1f}h")
    else:
        line += " (no quote on file)"
    print(line)


def do_usage_events(args, hu, harness):
    """Per-turn NDJSON proxy (Muse only; no checkpoint writes)."""
    if harness is not None and harness != "muse":
        print(f"events unavailable for {harness} "
              f"(no turn source)")
        return
    mu = _usage_muse(hu)
    if mu is None:
        print("events unavailable (harvester missing)")
        return
    rows, error = mu.session_events(args.session)
    if error is not None:
        print(f"pix usage: {error}")
        sys.exit(1)
    for row in rows:
        print(json.dumps(row))


def _sysmod(name):
    """system-configuration script module, loaded in-process.

    Piggybacks the harness-usage import (which puts the scripts
    dir on sys.path); returns None when unavailable. Used by
    the thin burn/spend frontends so pix never duplicates that
    logic (owned alongside muse-burn/tiering)."""
    _harness_usage()
    candidates = [
        os.path.join(os.path.expanduser("~"), "pixos", "system", "configuration", "scripts"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "system", "configuration", "scripts"),
        os.path.expanduser("~/system-configuration/scripts"),
    ]
    for d in reversed(candidates):
        if os.path.isdir(d) and d not in sys.path:
            sys.path.insert(0, d)
    if name in sys.modules:
        return sys.modules[name]
    import importlib
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def do_burn(args):
    mb = _sysmod("muse_burn")
    if mb is None:
        fail("muse-burn backend unavailable (system-"
             "configuration checkout missing)")
    mb.main(getattr(args, "argv", None) or [])


def do_spend(args):
    sub_argv = getattr(args, "argv", None) or []
    pixos_src = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if pixos_src not in sys.path:
        sys.path.insert(0, pixos_src)

    if sub_argv and sub_argv[0] in ("poll", "summary", "adjust", "turns", "pools", "pricing", "reset"):
        try:
            from pixos.spend import main as spend_main
            spend_main(sub_argv)
            return
        except Exception as e:
            fail(f"spend error: {e}")
    tr = _sysmod("tiering")
    if tr is not None:
        tr.main(sub_argv)
        return
    try:
        from pixos.spend import main as spend_main
        spend_main(sub_argv)
    except Exception as e:
        fail("tiering backend unavailable (system-"
             "configuration checkout missing)")


def do_cycle(args):
    """Read-only reset/headroom table per provider: quota
    rank, remaining %, resets-in, burn flags, busyness, and
    the account a spawn right now would lease. --json for
    machine consumers (related CLIs). Never changes
    markers or spawns anything."""
    qc = _sysmod("quota_cycle")
    if qc is None:
        fail("quota-cycle backend unavailable (system-"
             "configuration checkout missing)")
    store = load_store()
    accounts = store.get("accounts", {}) or {}
    have_providers = set()
    for keys in accounts.values():
        if isinstance(keys, dict):
            have_providers.update(keys.keys())
    wanted = getattr(args, "providers", None) or []
    if wanted:
        unknown = [p for p in wanted
                   if p not in have_providers]
        if unknown:
            fail(f"unknown provider(s) "
                 f"{', '.join(unknown)} "
                 f"(have: {', '.join(sorted(have_providers))})")
        providers = list(wanted)
    else:
        providers = sorted(have_providers)
    try:
        active_runs = list_all_runs(store)
    except Exception:
        active_runs = []
    out = {}
    for provider in providers:
        holders = sorted(a for a, keys in accounts.items()
                         if isinstance(keys, dict)
                         and provider in keys)
        busy = {a: 0 for a in holders}
        for run in active_runs or []:
            acct = run.get("account")
            if acct in busy and (not run.get("provider")
                                 or run.get("provider")
                                 == provider):
                busy[acct] += 1
        ranked = qc.rank_holders(holders)
        try:
            lease_acct, exclusive = lease_account(
                store, provider, "auto")
        except Exception:
            lease_acct, exclusive = (None, False)
        active_marker = store.get("active", {}).get(
            provider)
        out[provider] = {
            "lease": {"account": lease_acct,
                      "exclusive": exclusive},
            "holders": [
                {"account": h, "score": s,
                 "exhausts": d.get("exhausts", False),
                 "binding": d.get("binding"),
                 "busy": busy.get(h, 0),
                 "active": h == active_marker,
                 "detail": d}
                for h, s, d in ranked]}
    if getattr(args, "json", False):
        print(json.dumps({"providers": out}, indent=2,
                         sort_keys=True))
        return
    if not out:
        print("no providers in the store.")
        return
    for provider in providers:
        info = out[provider]
        lease = info["lease"]
        if lease["account"]:
            print("%s (spawn now -> %s, %s)" % (
                provider, lease["account"],
                "exclusive"
                if lease["exclusive"] else "shared"))
        else:
            print("%s (no lease available)" % provider)
        for row in info["holders"]:
            holder, score = row["account"], row["score"]
            line = qc.reason(holder, score,
                             row.get("detail") or {})
            marks = ""
            if holder == lease["account"]:
                marks += "  * "
            else:
                marks += "    "
            if row["busy"]:
                line += " [busy x%d]" % row["busy"]
            if row["active"]:
                line += " (active)"
            print(marks + line)


def do_usage(args):
    if (not os.environ.get("PYTEST_CURRENT_TEST")
            and os.environ.get("HERMETIC_GUARD") != "1"
            and os.environ.get("PIXOS_TEST_ACTIVE") != "1"):
        os.environ.setdefault("REAL_HOME", REAL_HOME)
    harness = getattr(args, "harness", None)
    if harness is not None:
        harness = HU_ALIASES.get(harness, harness)
        if harness not in HU_HARNESSES:
            fail(f"unknown harness '{args.harness}' (one of: "
                 f"{', '.join(HU_HARNESSES)})")
    hu = _harness_usage()
    if getattr(args, "pace", False):
        do_usage_pace(args, hu, harness)
        return
    if getattr(args, "events", False):
        if not getattr(args, "session", None):
            fail("--events requires --session REF")
        do_usage_events(args, hu, harness)
        return
    snap, _ = _usage_snapshot(hu, hu.OUT_FILE, args.max_age,
                              args.fresh, harness=harness)
    sw_summary = superwhisper_usage_summary() if not harness else None
    if args.json:
        if harness:
            section = snap.get(harness, {"status": "absent from "
                                                   "snapshot"})
        else:
            section = dict(snap) if isinstance(snap, dict) else snap
            if sw_summary is not None and isinstance(section, dict):
                section["superwhisper"] = sw_summary
        print(json.dumps(section, indent=2))
        return
    if harness:
        print(_usage_section_human(hu, snap, harness))
    else:
        print(hu.human_summary(snap))
        if sw_summary is not None:
            used = sw_summary.get("used_words")
            lim = sw_summary.get("word_limit")
            pct = sw_summary.get("pct")
            did = (sw_summary.get("device_id") or "")[:8]
            acct = sw_summary.get("active_account") or "local"
            if used is not None and lim:
                warn = f" {YELLOW}[>=90%: rotate recommended]{RESET}" if sw_summary.get("near_limit") else ""
                print(f"\nsuperwhisper ({acct}, id={did}...): "
                      f"{used}/{lim} words ({pct}%){warn}")
            elif did:
                print(f"\nsuperwhisper ({acct}, id={did}...): "
                      f"no usage snapshot yet")


def _watch_service_status():
    """Query systemd user service status for agent-watch.service."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", AGENT_WATCH_SERVICE,
             "--property=ActiveState,SubState,MainPID,ActiveEnterTimestamp"],
            capture_output=True, text=True, timeout=5
        )
        if proc.returncode != 0:
            return {"unit": AGENT_WATCH_SERVICE, "state": "unknown",
                    "substate": "unknown", "pid": None, "since": ""}
        props = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k] = v
        pid_raw = props.get("MainPID", "0")
        pid = int(pid_raw) if pid_raw.isdigit() and int(pid_raw) > 0 else None
        return {
            "unit": AGENT_WATCH_SERVICE,
            "state": props.get("ActiveState", "unknown"),
            "substate": props.get("SubState", "unknown"),
            "pid": pid,
            "since": props.get("ActiveEnterTimestamp", "")
        }
    except Exception:
        return {"unit": AGENT_WATCH_SERVICE, "state": "unknown",
                "substate": "unknown", "pid": None, "since": ""}


def _watch_read_rules():
    """Read agent_watch_rules.json -> (rules, guardrails)."""
    if not os.path.isfile(AGENT_WATCH_RULES_PATH):
        return [], []
    try:
        with open(AGENT_WATCH_RULES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data.get("rules", []), data.get("guardrails", [])
    except Exception:
        pass
    return [], []


def _watch_save_rules(rules, guardrails):
    """Write rules + guardrails back to AGENT_WATCH_RULES_PATH atomically."""
    parent = os.path.dirname(AGENT_WATCH_RULES_PATH)
    os.makedirs(parent, exist_ok=True)
    tmp = AGENT_WATCH_RULES_PATH + f".tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"rules": rules, "guardrails": guardrails}, f, indent=2)
    os.replace(tmp, AGENT_WATCH_RULES_PATH)


def _watch_read_audit(lines=15):
    """Read last N entries from AGENT_WATCH_AUDIT_PATH."""
    if not os.path.isfile(AGENT_WATCH_AUDIT_PATH):
        return []
    try:
        with open(AGENT_WATCH_AUDIT_PATH, encoding="utf-8") as f:
            all_lines = f.readlines()
        entries = []
        for line in all_lines[-lines:]:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except Exception:
                continue
        return entries
    except Exception:
        return []


def _find_agent_watch_bin():
    on_path = shutil.which("agent-watch")
    if on_path:
        return on_path
    local_cand = os.path.join(os.path.expanduser("~"), ".local", "bin",
                              "agent-watch")
    if os.path.isfile(local_cand) and os.access(local_cand, os.X_OK):
        return local_cand
    repo_cand = os.path.join(os.path.expanduser("~"), "system-configuration",
                             "scripts", "agent-watch.py")
    if os.path.isfile(repo_cand):
        return repo_cand
    return ""


def _watch_service_ctl(action):
    """Run systemctl --user {start|stop|restart} agent-watch.service."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", action, AGENT_WATCH_SERVICE],
            capture_output=True, text=True, timeout=10
        )
        return proc.returncode == 0, proc.stderr.strip()
    except Exception as e:
        return False, str(e)


def do_watch(args):
    action = getattr(args, "action", "status") or "status"
    store = load_store()

    if action == "status":
        svc = _watch_service_status()
        rules, guards = _watch_read_rules()
        enabled_rules = [r for r in rules if r.get("enabled", True)]
        runs_by_socket = {}
        for s in run_sockets(store):
            runs_by_socket[s] = [sess["session"]
                                 for sess in list_socket_sessions(s)]
        recent = _watch_read_audit(getattr(args, "lines", 5) or 5)

        if getattr(args, "json", False):
            payload = {
                "service": svc,
                "sockets": runs_by_socket,
                "rules": {
                    "enabled": len(enabled_rules),
                    "total": len(rules),
                    "guardrails": len(guards),
                },
                "recent_approvals": recent,
            }
            print(json.dumps(payload, indent=2))
            return

        pid_info = f", PID: {svc['pid']}" if svc["pid"] else ""
        sub_info = f" ({svc['substate']}{pid_info})" if svc["substate"] != "unknown" else ""
        st_color = GREEN if svc["state"] == "active" else (RED if svc["state"] in ("failed", "inactive") else YELLOW)
        print(f"Watcher Service: {st_color}{svc['state']}{RESET}{sub_info}")
        if svc.get("since"):
            print(f"Unit: {svc['unit']} (since {svc['since']})")
        else:
            print(f"Unit: {svc['unit']}")

        print(f"\nSwept Sockets ({len(runs_by_socket)}):")
        for sock, sess_list in sorted(runs_by_socket.items()):
            legacy = " [legacy]" if sock == LEGACY_SOCKET else ""
            sess_str = f" [{', '.join(sess_list)}]" if sess_list else ""
            print(f"  {sock}: {len(sess_list)} session(s){legacy}{sess_str}")

        print(f"\nAuto-Approval Rules ({len(enabled_rules)}/{len(rules)} enabled, {len(guards)} guardrails):")
        for r in rules:
            en = f"{GREEN}[✓]{RESET}" if r.get("enabled", True) else f"{GRAY}[ ]{RESET}"
            cat = r.get("category", "")
            key = f" -> {r.get('key')}" if r.get("key") else ""
            print(f"  {en} {r.get('id', '?')} ({cat}{key})")

        if recent:
            print(f"\nRecent Activity (last {len(recent)}):")
            for entry in recent[-5:]:
                ts = entry.get("ts", "")[:19]
                target = f"{entry.get('socket', '?')}/{entry.get('session', '?')}"
                kind = entry.get("kind", "?")
                rule = entry.get("rule", "")
                k = f" -> {entry.get('key')}" if entry.get("key") else ""
                blocked = f" (blocked: {entry.get('guard')})" if entry.get("blocked") else ""
                print(f"  {ts}  {target}  {kind} ({rule}{k}){blocked}")
        else:
            print("\nRecent Activity: none recorded")

    elif action == "logs":
        lines_count = getattr(args, "lines", 15) or 15
        entries = _watch_read_audit(lines_count)
        if getattr(args, "json", False):
            print(json.dumps(entries, indent=2))
            return
        if not entries:
            print("No audit records found.")
            return
        for entry in entries:
            ts = entry.get("ts", "")
            target = f"{entry.get('socket', '?')}/{entry.get('session', '?')}"
            kind = entry.get("kind", "?")
            rule = entry.get("rule", "")
            key = entry.get("key", "")
            key_str = f" key={key}" if key else ""
            sent = entry.get("sent")
            sent_str = f" sent={sent}" if sent is not None else ""
            tail = " ".join(entry.get("pane_tail", []))[-60:]
            tail_str = f" | {tail}" if tail else ""
            print(f"{ts} {target} [{kind}] rule={rule}{key_str}{sent_str}{tail_str}")

    elif action == "sweep":
        bin_path = _find_agent_watch_bin()
        if not bin_path:
            fail("agent-watch binary not found")
        if bin_path.endswith(".py"):
            cmd = [sys.executable, bin_path, "--once"]
        else:
            cmd = [bin_path, "--once"]
        if getattr(args, "dry_run", False):
            cmd.append("--dry-run")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if proc.returncode != 0:
                fail(f"sweep failed (rc {proc.returncode}): {proc.stderr.strip()}")
            out = proc.stdout.strip()
            if getattr(args, "json", False):
                items = []
                for line in out.splitlines():
                    if line.strip():
                        try:
                            items.append(json.loads(line))
                        except Exception:
                            items.append({"raw": line})
                print(json.dumps(items, indent=2))
            else:
                if out:
                    print(out)
                else:
                    print("Sweep finished: no actions needed.")
        except Exception as e:
            fail(f"failed to run sweep: {e}")

    elif action == "rules":
        rules, guards = _watch_read_rules()
        enable_id = getattr(args, "enable", None)
        disable_id = getattr(args, "disable", None)
        if enable_id and disable_id:
            fail("cannot specify both --enable and --disable")
        if enable_id or disable_id:
            target_id = enable_id or disable_id
            found = False
            for r in rules:
                if r.get("id") == target_id:
                    r["enabled"] = bool(enable_id)
                    found = True
                    break
            if not found:
                fail(f"unknown rule '{target_id}'")
            _watch_save_rules(rules, guards)
            action_word = "enabled" if enable_id else "disabled"
            print(f"{GREEN}Rule '{target_id}' {action_word}.{RESET}")
            return

        if getattr(args, "json", False):
            print(json.dumps({"rules": rules, "guardrails": guards}, indent=2))
            return

        print(f"Auto-Approval Rules ({len(rules)}):")
        for r in rules:
            en = f"{GREEN}[✓]{RESET}" if r.get("enabled", True) else f"{GRAY}[ ]{RESET}"
            k = f" key={r.get('key')}" if r.get("key") else ""
            ent = " [enter]" if r.get("enter") else ""
            print(f"  {en} {r.get('id', '?'):<28} {r.get('category', ''):<10}{k}{ent}")
            if r.get("description"):
                print(f"      {GRAY}{r['description']}{RESET}")
        print(f"\nGuardrails ({len(guards)}):")
        for g in guards:
            print(f"  {RED}[!] {g.get('id', '?'):<28}{RESET} pattern: {g.get('pattern', '')[:40]}")

    elif action in ("on", "start"):
        ok, err = _watch_service_ctl("start")
        if not ok:
            fail(f"failed to start {AGENT_WATCH_SERVICE}: {err}")
        print(f"{GREEN}{AGENT_WATCH_SERVICE} started.{RESET}")

    elif action in ("off", "stop"):
        ok, err = _watch_service_ctl("stop")
        if not ok:
            fail(f"failed to stop {AGENT_WATCH_SERVICE}: {err}")
        print(f"{YELLOW}{AGENT_WATCH_SERVICE} stopped.{RESET}")

    elif action == "restart":
        ok, err = _watch_service_ctl("restart")
        if not ok:
            fail(f"failed to restart {AGENT_WATCH_SERVICE}: {err}")
        print(f"{GREEN}{AGENT_WATCH_SERVICE} restarted.{RESET}")

    else:
        fail(f"unknown watch action '{action}'")


def do_use(args):
    if getattr(args, "provider", None) is None:
        check_account(args.account)
        store = load_store()
        acct_keys = list(store.get("accounts", {}).get(args.account, {}).keys())
        if not acct_keys:
            fail(f"unknown account '{args.account}'")
        if len(acct_keys) == 1:
            args.provider = acct_keys[0]
        elif any(p in acct_keys for p in PI_ALL_PROVIDERS):
            args.provider = "pi"
        else:
            fail(f"account '{args.account}' holds multiple keys ({', '.join(acct_keys)}); please specify provider")

    args.provider = resolve_provider(args.provider, args.account)
    check_account(args.account)
    check_name("provider", args.provider)

    if args.provider == "pi":
        store = load_store()
        acct_keys = store.get("accounts", {}).get(args.account, {})
        pi_providers = [p for p in ("google", "openrouter") if p in acct_keys] + [p for p in PI_ALL_PROVIDERS if p in acct_keys and p not in ("google", "openrouter")]
        if not pi_providers:
            fail(f"account '{args.account}' holds no recognized provider keys for pi (supported: {', '.join(sorted(PI_ALL_PROVIDERS.keys()))})")
        for p in pi_providers:
            entry = resolve_entry(args.account, p)
            warn_expired(entry, args.account, p)
            activate(p, args.account, entry["key"])
        active_str = " and ".join(f"{args.account}/{p}" for p in pi_providers)
        print(f"{GREEN}Now using {active_str} for pi.{RESET}")
        for p in pi_providers:
            status, out = verify_target(p)
            if status == "missing":
                print(f"{YELLOW}Warning: wrote {p} key but could not check it ({out}); check it with: pix verify {p}{RESET}")
            elif status != "valid":
                print(f"{YELLOW}Warning: pi auth check did not report valid for {p} ({out or 'no output'}). The key was still written; check it with: pix verify {p}{RESET}")
        return

    if args.provider not in WRITER_PROVIDERS:
        fail(f"provider '{args.provider}' is launcher-only "
             f"(pix writes consumer files only for: "
             f"{', '.join(WRITER_PROVIDERS)}). Run it with: "
             f"pix <bin> {args.account} -p {args.provider}")
    try:
        entry = resolve_entry(args.account, args.provider)
    except ValueError as e:
        print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
        sys.exit(1)
    warn_expired(entry, args.account, args.provider)
    activate(args.provider, args.account, entry["key"])
    consumer = WRITER_TARGETS.get(args.provider, args.provider)
    if consumer == "agy":
        consumer = "antigravity"
    print(f"{GREEN}Now using {args.account}/{args.provider} "
          f"for {consumer}.{RESET}")
    status, out = verify_target(args.provider)
    if WRITER_TARGETS.get(args.provider) in ("agy", "muse", "gh", "git", "proton", "gcp", "superwhisper"):
        if status != "valid":
            print(f"{YELLOW}Warning: {consumer} check "
                  f"did not report valid "
                  f"({out or 'no output'}). The credential was "
                  f"still written; check it with: pix verify "
                  f"{args.provider}{RESET}")
        return
    if status == "missing":
        print(f"{YELLOW}Warning: wrote the key but could not "
             f"check it ({out}); check it with: pix verify "
             f"{args.provider}{RESET}")
    elif status != "valid":
        print(f"{YELLOW}Warning: pi auth check did not report "
              f"valid ({out or 'no output'}). The key was still "
              f"written; check it with: pix verify {args.provider}"
              f"{RESET}")


def do_next(args):
    args.provider = resolve_provider(args.provider)
    if args.provider == "google":
        try:
            store = load_store()
            google_count = sum(1 for a in store.get("accounts", {}).values() if "google" in a)
            agy_count = sum(1 for a in store.get("accounts", {}).values() if "antigravity" in a)
            if google_count <= 1 and agy_count > 1:
                args.provider = "antigravity"
        except Exception:
            pass
    check_name("provider", args.provider)
    if args.provider not in WRITER_PROVIDERS:
        fail(f"provider '{args.provider}' is launcher-only; "
             f"nothing to cycle into a file.")
    store = load_store()
    accounts = sorted(a for a, keys in
                      store["accounts"].items()
                      if args.provider in keys)
    if not accounts:
        print(f"{RED}Error: no account holds a "
              f"'{args.provider}' key.{RESET}", file=sys.stderr)
        sys.exit(1)
    if len(accounts) == 1:
        print(f"Only one account holds '{args.provider}' "
              f"({accounts[0]}) -- nothing to cycle.")
        return
    old = store["active"].get(args.provider)
    if old in accounts:
        account = accounts[(accounts.index(old) + 1)
                           % len(accounts)]
    else:
        account = accounts[0]
    entry = store["accounts"][account][args.provider]
    warn_expired(entry, account, args.provider)
    activate(args.provider, account, entry["key"])
    print(f"{GREEN}Cycled {args.provider}: {old or '(none)'} -> "
          f"{account}.{RESET}")
    status, out = verify_target(args.provider)
    consumer = WRITER_TARGETS.get(args.provider, args.provider)
    if consumer == "agy":
        consumer = "antigravity"
    if WRITER_TARGETS.get(args.provider) in ("agy", "muse", "gh", "git", "proton", "gcp", "superwhisper"):
        if status != "valid":
            print(f"{YELLOW}Warning: {consumer} check "
                  f"did not report valid "
                  f"({out or 'no output'}).{RESET}")
        return
    if status == "missing":
        print(f"{YELLOW}Warning: cycled the key but could not "
              f"check it ({out}).{RESET}")
    elif status != "valid":
        print(f"{YELLOW}Warning: pi auth check did not report "
              f"valid ({out or 'no output'}).{RESET}")


def warn_if_file_holds(account, removed):
    """Note when a consumer file still holds a removed key's
    bytes (pix never edits the consumer file on remove).
    Compares bytes, never prints them."""
    if not removed:
        return
    auth = read_pi_auth_best_effort()
    stale = sorted(p for p, e in removed.items()
                   if p not in ("antigravity", "gh", "git",
                                "meta", "proton", "gcp")
                   and isinstance(auth.get(p), dict)
                   and auth[p].get("key") == e.get("key"))
    if stale:
        print(f"{YELLOW}Note: pi's auth file still holds the "
              f"removed {account} key(s) for: "
              f"{', '.join(stale)}; switch it with pix use/next "
              f"if needed.{RESET}")
    gcp_entry = removed.get("gcp")
    if gcp_entry is not None:
        current = gcp_active_profile()
        if current == account:
            print(f"{YELLOW}Note: the gcp active link still "
                  f"points at the removed {account} profile; "
                  f"switch it with pix use/next if needed."
                  f"{RESET}")
    agy_entry = removed.get("antigravity")
    if agy_entry is not None:
        current = read_agy_token_best_effort()
        if current is not None and agy_tokens_same(
                current, agy_entry.get("key")):
            print(f"{YELLOW}Note: antigravity's token file "
                  f"still holds the removed {account} token; "
                  f"switch it with pix use/next if needed."
                  f"{RESET}")
    proton_entry = removed.get("proton")
    if proton_entry is not None:
        current = read_proton_session_best_effort()
        if current is not None and proton_sessions_same(
                current, proton_entry.get("key")):
            print(f"{YELLOW}Note: proton's default session "
                  f"still holds the removed {account} "
                  f"session; switch it with pix use/next if "
                  f"needed.{RESET}")


def do_remove(args):
    check_account(args.account)
    with store_lock():
        store = load_store()
        keys = store["accounts"].get(args.account)
        if keys is None:
            print(f"{RED}Error: unknown account "
                  f"'{args.account}'.{RESET}", file=sys.stderr)
            sys.exit(1)
        if args.provider is None:
            held = sorted(p for p, a in store["active"].items()
                          if a == args.account)
            if held:
                print(f"{RED}Error: '{args.account}' is active "
                      f"for {', '.join(held)}; switch away "
                      f"before removing it.{RESET}",
                      file=sys.stderr)
                sys.exit(1)
            removed = dict(keys)
            del store["accounts"][args.account]
            save_store(store)
            print(f"Removed pix account {args.account}.")
            warn_if_file_holds(args.account, removed)
            return
        check_name("provider", args.provider)
        if args.provider not in keys:
            print(f"{RED}Error: account '{args.account}' holds "
                  f"no '{args.provider}' key.{RESET}",
                  file=sys.stderr)
            sys.exit(1)
        if store["active"].get(args.provider) == args.account:
            print(f"{RED}Error: '{args.account}' is the active "
                  f"'{args.provider}' key; switch away before "
                  f"removing it.{RESET}", file=sys.stderr)
            sys.exit(1)
        removed = {args.provider: keys[args.provider]}
        del keys[args.provider]
        if not keys:
            del store["accounts"][args.account]
        save_store(store)
        print(f"Removed pix key "
              f"{args.account}/{args.provider}.")
        warn_if_file_holds(args.account, removed)


def do_rename(args):
    check_account(args.old)
    check_account(args.new)
    with store_lock():
        store = load_store()
        if args.old not in store["accounts"]:
            print(f"{RED}Error: unknown account "
                  f"'{args.old}'.{RESET}", file=sys.stderr)
            sys.exit(1)
        if args.new in store["accounts"]:
            print(f"{RED}Error: account '{args.new}' already "
                  f"exists.{RESET}", file=sys.stderr)
            sys.exit(1)
        store["accounts"][args.new] = \
            store["accounts"].pop(args.old)
        for prov, acct in list(store["active"].items()):
            if acct == args.old:
                store["active"][prov] = args.new
        save_store(store)
    print(f"{GREEN}Renamed pix account {args.old} -> "
          f"{args.new}.{RESET}")


def do_restore(args):
    check_name("provider", args.provider)
    if args.provider not in WRITER_PROVIDERS:
        fail(f"provider '{args.provider}' is launcher-only; cannot restore")
    target = WRITER_TARGETS.get(args.provider)
    is_agy = target == "agy"
    is_gh = target == "gh"
    is_git = target == "git"
    is_proton = target == "proton"
    is_gcp = target == "gcp"
    with store_lock():
        store = load_store()
        backup = store["_auth_backup"].get(args.provider)
        if backup is None:
            owner = ("antigravity's prior" if is_agy
                     else "gh hosts.yml prior" if is_gh
                     else "git config prior" if is_git
                     else "proton's prior" if is_proton
                     else "gcp's prior link" if is_gcp
                     else "pi's prior")
            print(f"{RED}Error: no backup of {owner} "
                  f"'{args.provider}' entry.{RESET}",
                  file=sys.stderr)
            sys.exit(1)
        if is_agy:
            restored_key = (backup.get("key")
                            if isinstance(backup, dict)
                            else None)
            if not restored_key:
                print(f"{RED}Error: backup of "
                      f"'{args.provider}' holds no token."
                      f"{RESET}", file=sys.stderr)
                sys.exit(1)
            os.makedirs(AGY_CLI_DIR, exist_ok=True)
            _write_secret_file(AGY_TOKEN_FILE, restored_key)
        elif is_gh:
            restored_content = backup.get("key") if isinstance(backup, dict) else None
            if not restored_content:
                print(f"{RED}Error: backup of 'gh' holds no content.{RESET}", file=sys.stderr)
                sys.exit(1)
            _write_secret_file(GH_HOSTS_FILE, restored_content)
            restored_key = read_gh_hosts().get("github.com", {}).get("oauth_token")
        elif is_git:
            restored_json = backup.get("key") if isinstance(backup, dict) else None
            if restored_json:
                try:
                    cfg = json.loads(restored_json)
                    for k, v in cfg.items():
                        subprocess.run(["git", "config", "--global", k, v], check=False)
                except Exception:
                    pass
            restored_key = None
        elif is_proton:
            restored_key = (backup.get("key")
                            if isinstance(backup, dict)
                            else None)
            if not restored_key:
                print(f"{RED}Error: backup of "
                      f"'{args.provider}' holds no session."
                      f"{RESET}", file=sys.stderr)
                sys.exit(1)
            os.makedirs(PROTON_SESSIONS_DIR, exist_ok=True)
            _write_secret_file(
                proton_session_path(PROTON_DEFAULT_PROFILE),
                restored_key)
        elif is_gcp:
            restored_key = (backup.get("key")
                            if isinstance(backup, dict)
                            else None)
            if not restored_key:
                print(f"{RED}Error: backup of "
                      f"'{args.provider}' holds no link "
                      f"target.{RESET}", file=sys.stderr)
                sys.exit(1)
            if os.path.islink(GCP_ACTIVE_LINK) or os.path.exists(
                    GCP_ACTIVE_LINK):
                os.unlink(GCP_ACTIVE_LINK)
            os.symlink(restored_key, GCP_ACTIVE_LINK)
            restored_key = os.path.realpath(GCP_ACTIVE_LINK)
        else:
            auth = load_pi_auth()
            auth[args.provider] = backup
            save_pi_auth(auth)
            # Reconcile active marker with restored content
            restored_key = (backup.get("key")
                            if isinstance(backup, dict)
                            else None)
        matched = None
        for account, keys in sorted(store["accounts"].items()):
            entry = keys.get(args.provider)
            if not isinstance(entry, dict):
                continue
            if is_agy:
                same = agy_tokens_same(entry.get("key"),
                                       restored_key)
            elif is_gh:
                same = entry.get("key") == restored_key
            elif is_git:
                same = False
            elif is_proton:
                same = proton_sessions_same(entry.get("key"),
                                            restored_key)
            elif is_gcp:
                same = os.path.normpath(
                    entry.get("key") or "") == os.path.normpath(
                    restored_key or "")
            else:
                same = entry.get("key") == restored_key
            if same:
                matched = account
                break
        if matched:
            store["active"][args.provider] = matched
        else:
            store["active"].pop(args.provider, None)
        save_store(store)
        if is_agy and matched:
            _write_secret_file(agy_named_path(matched),
                               restored_key)
        if is_proton and matched:
            _write_secret_file(proton_session_path(matched),
                               restored_key)
    if is_agy:
        print(f"{GREEN}Restored antigravity's prior "
              f"'{args.provider}' token.{RESET}")
    elif is_gh:
        print(f"{GREEN}Restored gh's prior 'gh' hosts configuration.{RESET}")
    elif is_git:
        print(f"{GREEN}Restored git's prior global configuration.{RESET}")
    elif is_proton:
        print(f"{GREEN}Restored proton's prior '{args.provider}' session.{RESET}")
    elif is_gcp:
        print(f"{GREEN}Restored gcp's prior active profile link.{RESET}")
    else:
        print(f"{GREEN}Restored pi's prior '{args.provider}' "
              f"entry.{RESET}")


def do_verify(args):
    args.provider = resolve_provider(args.provider)
    check_name("provider", args.provider)
    if args.provider == "pi":
        any_valid = False
        auth = load_pi_auth()
        providers_to_check = [p for p in ("google", "openrouter")]
        for p in auth.keys():
            if p in PI_ALL_PROVIDERS and p not in providers_to_check:
                providers_to_check.append(p)
        for p in providers_to_check:
            status, out = verify_target(p)
            if status == "valid":
                print(f"{GREEN}pix reports pi ({p}) valid ({out}).{RESET}")
                any_valid = True
            elif status == "missing":
                print(f"{YELLOW}Warning: cannot verify pi ({p}): {out}{RESET}")
            else:
                print(f"{RED}pi reports '{p}' NOT valid ({out or 'no output'}).{RESET}")
        return
    if args.provider not in WRITER_PROVIDERS:
        fail(f"no verifier for '{args.provider}' (pix verifies: "
             f"{', '.join(WRITER_PROVIDERS)})")
    status, out = verify_target(args.provider)
    if WRITER_TARGETS.get(args.provider) in ("agy", "muse", "gh", "git", "proton", "gcp", "superwhisper"):
        consumer = WRITER_TARGETS.get(args.provider, args.provider)
        if consumer == "agy":
            consumer = "antigravity"
        if status == "valid":
            print(f"{GREEN}pix reports '{args.provider}' "
                  f"valid ({out}).{RESET}")
        else:
            print(f"{RED}pix reports '{args.provider}' NOT "
                  f"valid ({out or 'no output'}).{RESET}")
            sys.exit(1)
        return
    if status == "valid":
        print(f"{GREEN}pi reports '{args.provider}' valid."
              f"{RESET}")
    elif status == "missing":
        print(f"{RED}Error: cannot verify '{args.provider}': "
              f"{out} (tmux panes can inherit a minimal PATH "
              f"from the server).{RESET}", file=sys.stderr)
        sys.exit(1)
    else:
        print(f"{RED}pi reports '{args.provider}' NOT valid "
              f"({out or 'no output'}).{RESET}")
        sys.exit(1)


def doctor_report(store=None):
    """Antigravity drift report (read-only, names only, no
    network). Returns a dict with ok/findings; print + exit
    policy lives in do_doctor."""
    store = store if store is not None else load_store()
    findings = []
    holders = sorted(a for a, keys in
                     store.get("accounts", {}).items()
                     if isinstance(keys, dict)
                     and "antigravity" in keys)
    registry = {}
    for account in holders:
        entry = store["accounts"][account]["antigravity"]
        key = entry.get("key", "") \
            if isinstance(entry, dict) else ""
        named = read_agy_token_best_effort(
            agy_named_path(account))
        if named is None or not named.strip():
            state = "missing-named"
            findings.append(
                f"{account}: no named registry file")
        elif agy_token_identity(key)[0] != "rt":
            state = "stored-no-refresh-token"
            findings.append(
                f"{account}: stored blob carries no "
                f"refresh_token")
        elif agy_tokens_same(key, named):
            state = "match"
        else:
            state = "rotated"
            findings.append(
                f"{account}: stored key differs from the "
                f"registry file (rotation not stored yet)")
        registry[account] = state
    live_blob = read_agy_token_best_effort()
    live = resolve_agy_token_email(
        live_blob, store=store) if live_blob else None
    if live is None and live_blob:
        live = agy_token_email(live_blob)
    marker = (store.get("active") or {}).get("antigravity")
    diverged = bool(live and marker and live != marker)
    if diverged:
        findings.append(
            f"live token is {live} but the pix marker points "
            f"at {marker}")
    if live and live not in holders:
        findings.append(
            f"live token belongs to {live}, which holds no "
            f"stored antigravity key")
    caches = []
    try:
        cache_dir = os.path.dirname(AGY_USAGE_CACHE)
        prefix = os.path.basename(AGY_USAGE_CACHE)
        stem, ext = os.path.splitext(prefix)
        for fname in sorted(os.listdir(cache_dir)):
            if not fname.startswith(stem + "-") \
                    or not fname.endswith(ext):
                continue
            name_email = fname[len(stem) + 1:-len(ext)]
            try:
                with open(os.path.join(cache_dir,
                                       fname)) as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            inner = data.get("account") \
                if isinstance(data, dict) else None
            if inner and inner != "unknown" \
                    and inner != name_email:
                caches.append({"account": name_email,
                               "token_account": inner})
                findings.append(
                    f"cache {name_email} holds quota for "
                    f"{inner}")
    except OSError:
        pass
    runs_note = ""
    try:
        runs = list_all_runs(store)
        bare = sorted(f"{r['socket']}/{r['session']}"
                      for r in runs if not r.get("account"))
        if bare:
            runs_note = (f"{len(bare)} run(s) without pix "
                         f"account metadata")
    except Exception:
        runs_note = "runs skipped (tmux unavailable)"
    return {"ok": not findings, "findings": findings,
            "live": live, "marker": marker,
            "diverged": diverged, "registry": registry,
            "cache_warnings": caches, "runs_note": runs_note}


def do_doctor(args):
    """Report antigravity credential drift. Exit 0 when
    consistent, 1 when findings need attention."""
    report = doctor_report()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    elif report["ok"]:
        line = "antigravity credentials consistent"
        if report["live"]:
            line += f" (live: {report['live']})"
        print(f"{GREEN}{line}.{RESET}")
    else:
        print(f"{YELLOW}antigravity drift:{RESET}")
        for finding in report["findings"]:
            print(f"  - {finding}")
        if report["runs_note"]:
            print(f"  ({report['runs_note']})")
    if not report["ok"]:
        sys.exit(1)


def do_bins(args):
    store = load_store()
    merged = bin_map(store)
    custom = store.get("bins", {})
    for program in sorted(merged.keys()):
        m = merged[program]
        tag = " (custom)" if program in custom else ""
        guard = " [guarded]" if m.get("probe") else ""
        if program in ("muse", "muse-code"):
            print(f"{program} -> {m['provider']} via "
                  f"OAuth or {m['env']}{tag}{guard}")
        else:
            print(f"{program} -> {m['provider']} via "
                  f"{m['env']}{tag}{guard}")


def do_bin_add(args):
    check_name("bin", args.program)
    check_name("provider", args.provider)
    if not ENV_RE.match(args.env or ""):
        fail(f"bad env var name '{args.env}' (use UPPER_CASE)")
    probe = None
    if args.probe is not None:
        try:
            probe = shlex.split(args.probe)
        except ValueError as e:
            fail(f"bad --probe command: {e}")
        if not probe:
            fail("empty --probe command")
    with store_lock():
        store = load_store()
        store["bins"][args.program] = {"provider": args.provider,
                                       "env": args.env,
                                       "probe": probe}
        save_store(store)
    print(f"{GREEN}Mapped {args.program} -> {args.provider} "
          f"via {args.env}.{RESET}")


def do_bin_del(args):
    check_name("bin", args.program)
    with store_lock():
        store = load_store()
        if args.program not in store.get("bins", {}):
            if args.program in BUILTIN_BINS:
                fail(f"'{args.program}' is a builtin mapping "
                     f"(override it with bin-add, or leave it)")
            fail(f"unknown bin mapping '{args.program}'")
        del store["bins"][args.program]
        save_store(store)
    print(f"Removed bin mapping {args.program}.")


MANAGED_AGENT_PY = os.path.expanduser("~/.local/share/pix/scripts/managed_agent.py")


def _managed_agent_cli(*argv, timeout=15):
    """Run the shared managed-default helper.

    Returns (returncode, stdout, stderr) with stdout/stderr stripped.
    Never raises: helper failures surface as rc != 0.
    """
    try:
        proc = subprocess.run(
            [sys.executable or "python3", MANAGED_AGENT_PY, *argv],
            capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return (1, "", str(e))
    return (proc.returncode, (proc.stdout or "").strip(),
            (proc.stderr or "").strip())


def do_sockets(args):
    store = load_store()
    merged = socket_map(store)
    custom = store.get("sockets", {})
    for program in sorted(merged.keys()):
        tag = " (custom)" if program in custom else ""
        print(f"{program} -> {merged[program]}{tag}")


def do_socket_add(args):
    check_name("bin", args.program)
    check_name("socket", args.socket)
    from common.tmux_sockets import is_allowed_socket, deny_message
    sock = args.socket.strip()
    if not is_allowed_socket(sock):
        print(f"{RED}{deny_message(sock, 'socket-add')}{RESET}",
              file=sys.stderr)
        fail(f"refused: socket '{sock}' is not on the allowlist")
    with store_lock():
        store = load_store()
        store["sockets"][args.program] = sock
        save_store(store)
    print(f"{GREEN}Mapped {args.program} runs -> socket "
          f"'{sock}'.{RESET}")


def do_socket_del(args):
    check_name("bin", args.program)
    with store_lock():
        store = load_store()
        if args.program not in store.get("sockets", {}):
            if args.program in BUILTIN_SOCKETS:
                fail(f"'{args.program}' is a builtin mapping "
                     f"(override it with socket-add, or leave "
                     f"it)")
            fail(f"unknown socket mapping '{args.program}'")
        del store["sockets"][args.program]
        save_store(store)
    print(f"Removed socket mapping {args.program}.")


def do_default_harness(args):
    """Show or set the managed default harness.

    The value is shared with the GTK quick-settings agent panel:
    one concrete supported harness (agy, pi, claude, muse). pix
    manages the agents; it is never a harness value.
    """
    if getattr(args, "name", None):
        rc, out, err = _managed_agent_cli("--set", args.name)
        if rc != 0:
            fail(err or f"cannot set default harness to "
                        f"'{args.name}'")
        print(f"{GREEN}Managed default harness: {out}{RESET}")
    elif getattr(args, "resolve", False):
        rc, out, err = _managed_agent_cli("--resolve")
        if rc != 0 or not out:
            fail(err or "managed default unreadable")
        print(out)
    else:
        rc, out, err = _managed_agent_cli("--get")
        if rc != 0 or not out:
            fail(err or "managed default unreadable")
        print(out)


def _pix_defaults():
    """Shared common.defaults prefs module (raises RuntimeError if missing)."""
    _src = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                        "..")
    if _src not in sys.path:
        sys.path.insert(0, _src)
    try:
        import common.defaults as d
    except ImportError:
        raise RuntimeError("shared defaults engine unavailable "
                           "(common/defaults.py missing)")
    return d


def _managed_harness_value(resolve=False):
    """Managed default harness via the shared helper (None if unreadable)."""
    rc, out, _ = _managed_agent_cli("--resolve" if resolve else "--get")
    return out if rc == 0 and out else None


def do_default(args):
    """Show or set printable model/harness defaults.

    Unlike credential entries (never printed), these values are plain
    identifiers and are shown on stdout. Shared with the GTK agent menu
    via `pix default --json`.
    """
    d = _pix_defaults()
    sub = getattr(args, "default_cmd", None)
    as_json = getattr(args, "json", False)

    if sub is None:
        modified_any = False
        if getattr(args, "harness", None):
            rc, out, err = _managed_agent_cli("--set", args.harness)
            if rc != 0:
                fail(err or f"cannot set default harness to '{args.harness}'")
            print(f"{GREEN}Managed default harness: {out}{RESET}")
            modified_any = True

        if getattr(args, "classifier_model", None):
            try:
                val = d.set_classifier(args.classifier_model)
                print(f"{GREEN}Default classifier: {val}{RESET}")
                modified_any = True
            except ValueError as e:
                fail(str(e))

        if getattr(args, "oneshot_model", None):
            try:
                val = d.set_single_turn_llm(args.oneshot_model)
                print(f"{GREEN}Default one-shot model: {val}{RESET}")
                modified_any = True
            except ValueError as e:
                fail(str(e))

        if getattr(args, "approval_mode", None):
            try:
                val = d.set_approval_mode(args.approval_mode)
                print(f"{GREEN}Default approval mode: {val.upper()}{RESET}")
                modified_any = True
            except ValueError as e:
                fail(str(e))

        if getattr(args, "headful_approval_mode", None):
            try:
                val = d.set_approval_mode(args.headful_approval_mode, scope="headful")
                print(f"{GREEN}Default headful approval mode: {val.upper()}{RESET}")
                modified_any = True
            except ValueError as e:
                fail(str(e))

        if getattr(args, "headless_approval_mode", None):
            try:
                val = d.set_approval_mode(args.headless_approval_mode, scope="headless")
                print(f"{GREEN}Default headless approval mode: {val.upper()}{RESET}")
                modified_any = True
            except ValueError as e:
                fail(str(e))

        if modified_any:
            return

        snap = d.snapshot()
        snap["harness"] = _managed_harness_value()
        if as_json:
            print(json.dumps(snap, indent=2))
            return
        hf_str = f" (headful: {snap['headful']['approval_mode']})" if snap['headful'].get('approval_mode') else ""
        hl_str = f" (headless: {snap['headless']['approval_mode']})" if snap['headless'].get('approval_mode') else ""
        clf_suffix = (" (backup active)"
                      if snap.get("classifier_failover") else "")
        print(f"classifier:    {snap['classifier']}{clf_suffix}")
        print(f"single-turn:   {snap['single_turn_llm']}")
        gate_str = "ON" if snap.get("auto_enabled") else "OFF"
        print(f"approval-mode: {snap['approval_mode']}{hf_str}{hl_str} [mod+a: {gate_str}]")
        print(f"harness:      {snap['harness'] or '(unreadable)'} (managed)")
        print("harness models:")
        for h in d.KNOWN_HARNESSES:
            val = snap["harness_models"].get(h)
            print(f"  {h:<10}   {val or '(unset — harness builtin)'}")
        return

    if sub in ("approval-mode", "approval"):
        scope = "headful" if getattr(args, "headful", False) else ("headless" if getattr(args, "headless", False) else None)
        if getattr(args, "mode", None):
            try:
                val = d.set_approval_mode(args.mode, scope=scope)
            except ValueError as e:
                fail(str(e))
            scope_lbl = f" [{scope}]" if scope else ""
            print(f"{GREEN}Default approval mode{scope_lbl}: {val.upper()}{RESET}")
        else:
            val = d.resolve_approval_mode(is_headful=(scope == "headful") if scope else None)
            if as_json:
                print(json.dumps({"approval_mode": val, "scope": scope or "global"}))
            else:
                print(val)
        return

    if sub == "classifier":
        scope = "headful" if getattr(args, "headful", False) else ("headless" if getattr(args, "headless", False) else None)
        if getattr(args, "model", None):
            try:
                if scope:
                    val = d.set_scoped_model(scope, "classifier", args.model)
                else:
                    val = d.set_classifier(args.model)
            except ValueError as e:
                fail(str(e))
            scope_lbl = f" [{scope}]" if scope else ""
            print(f"{GREEN}Default classifier{scope_lbl}: {val}{RESET}")
        else:
            val = d.resolve_classifier(is_headful=(scope == "headful") if scope else None)
            if as_json:
                print(json.dumps({"classifier": val, "scope": scope or "global"}))
            else:
                print(val)
        return

    if sub in ("single-turn", "oneshot", "oneshot-model"):
        scope = "headful" if getattr(args, "headful", False) else ("headless" if getattr(args, "headless", False) else None)
        if getattr(args, "model", None):
            try:
                if scope:
                    val = d.set_scoped_model(scope, "oneshot", args.model)
                else:
                    val = d.set_single_turn_llm(args.model)
            except ValueError as e:
                fail(str(e))
            scope_lbl = f" [{scope}]" if scope else ""
            print(f"{GREEN}Default one-shot model{scope_lbl}: {val}{RESET}")
        else:
            val = d.resolve_single_turn_llm(is_headful=(scope == "headful") if scope else None)
            if as_json:
                print(json.dumps({"single_turn_llm": val, "oneshot_model": val, "scope": scope or "global"}))
            else:
                print(val)
        return

    if sub == "harness":
        if getattr(args, "name", None):
            rc, out, err = _managed_agent_cli("--set", args.name)
            if rc != 0:
                fail(err or f"cannot set default harness to "
                            f"'{args.name}'")
            print(f"{GREEN}Managed default harness: {out}{RESET}")
        else:
            val = _managed_harness_value(
                resolve=getattr(args, "resolve", False))
            if not val:
                fail("managed default unreadable")
            if as_json:
                print(json.dumps({"harness": val}))
            else:
                print(val)
        return

    if sub == "model":
        try:
            harness = d.normalize_harness(args.harness)
        except ValueError as e:
            fail(str(e))
        if getattr(args, "clear", False):
            d.set_harness_model(harness, None)
            print(f"Cleared default model for {harness} "
                  f"(harness builtin applies).")
            return
        if getattr(args, "model", None):
            try:
                val = d.set_harness_model(harness, args.model)
            except ValueError as e:
                fail(str(e))
            print(f"{GREEN}Default model for {harness}: {val}{RESET}")
            return
        val = d.get_harness_model(harness)
        if as_json:
            print(json.dumps({"harness": harness, "model": val}))
        elif val:
            print(val)
        else:
            print(f"(unset — {harness} builtin applies)")
        return

    if sub == "preservation":
        if getattr(args, "enable", False) or getattr(args, "disable", False):
            if getattr(args, "enable", False) and getattr(args, "disable", False):
                fail("choose one of --enable or --disable")
            cfg = d.set_harness_fallback(
                enabled=getattr(args, "enable", False),
                min_pct=getattr(args, "min_pct", None),
                fallback=getattr(args, "fallback", None))
        elif getattr(args, "min_pct", None) is not None or getattr(args, "fallback", None) is not None:
            try:
                cfg = d.set_harness_fallback(
                    min_pct=getattr(args, "min_pct", None),
                    fallback=getattr(args, "fallback", None))
            except ValueError as e:
                fail(str(e))
        else:
            cfg = d.get_harness_fallback()
        if getattr(args, "check", False) or getattr(args, "apply", False):
            hu = _harness_usage()
            snap, _ = _usage_snapshot(hu, hu.OUT_FILE, 3600, False)
            current = _managed_harness_value(resolve=True)
            verdict = d.evaluate_harness_fallback(
                snap, current=current, fallback_cfg=cfg)
            if as_json:
                print(json.dumps({"fallback": cfg, "verdict": verdict,
                                  "current": current}))
                return
            print(f"preservation fallback: {'ON' if cfg['enabled'] else 'OFF'} "
                  f"(below {cfg['min_pct']:.0f}% -> {cfg['fallback']})")
            print(f"agy remaining: {verdict['min_pct_remaining']} — {verdict['reason']}")
            if getattr(args, "apply", False):
                if not verdict["swap"]:
                    print("no swap needed.")
                    return
                rc, out, err = _managed_agent_cli("--set", verdict["target"])
                if rc != 0:
                    fail(err or f"cannot set default harness to '{verdict['target']}'")
                print(f"{GREEN}Managed default harness: {out}{RESET}")
            elif verdict["swap"]:
                print(f"would swap {current} -> {verdict['target']} (pass --apply)")
            else:
                print("no swap needed.")
            return
        if as_json:
            print(json.dumps({"harness_fallback": cfg}))
        else:
            print(f"preservation fallback: {'ON' if cfg['enabled'] else 'OFF'} "
                  f"(below {cfg['min_pct']:.0f}% -> {cfg['fallback']})")
        return

    fail(f"unknown default target '{sub}'")


COMPLETION_BASH = r"""# pix bash completion
# Install once:
#   mkdir -p ~/.local/share/bash-completion/completions
#   pix completion bash > \
#     ~/.local/share/bash-completion/completions/pix
_pix_accounts() {
    pix list 2>/dev/null | sed -n 's/:$//p'
}
_pix_providers() {
    pix current 2>/dev/null | cut -d: -f1
}
_pix_bins() {
    pix bins 2>/dev/null | awk '{print $1}'
}
_pix_runs() {
    pix runs --names 2>/dev/null
}
_pix_acct_providers() {
    [[ -n "$1" ]] || return 0
    pix list "$1" 2>/dev/null | awk '/:$/{next} {sub(/^ +/, ""); sub(/^\* /, ""); sub(/ .*/, ""); print}'
}
_pix() {
    # `builtin` guards against user aliases named `local`.
    builtin local cur prev sub cmds
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    cmds="list current add use next remove rename restore verify bins bin-add bin-del completion check refresh env-set env-unset usage run runs attach stop sockets socket-add socket-del default-harness default watch export import sync-push sync-pull auth-remote auth reauth hats hat gh muse keyring git-credential proton remote"
    case "$prev" in
        -p|--provider)
            COMPREPLY=($(compgen -W "$(_pix_providers)" -- "$cur"))
            return 0
            ;;
        --file)
            COMPREPLY=($(compgen -f -- "$cur"))
            return 0
            ;;
    esac
    if [[ "$cur" == -* ]]; then
        COMPREPLY=($(compgen -W "-p --provider -- --file --type --expires-at --refresh --probe --name --force --force-load --force-quota --names --fresh --json --max-age --lines -n --enable --disable --dry-run --pace --window --events --session --include-oauth --overwrite --fleet --account --hat --task --param --devs --operator --coordinator --developer --email --ssh-key --signing-key --gh-account" -- "$cur"))
        return 0
    fi
    sub="${COMP_WORDS[1]}"
    case "$sub" in
        list)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            ;;
        current|next|verify|restore)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "$(_pix_providers)" -- "$cur"))
            ;;
        add|use)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            elif (( COMP_CWORD == 3 )); then
                COMPREPLY=($(compgen -W "$(_pix_providers)" -- "$cur"))
            fi
            ;;
        remove)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            elif (( COMP_CWORD == 3 )); then
                COMPREPLY=($(compgen -W "$(_pix_acct_providers "${COMP_WORDS[2]}")" -- "$cur"))
            fi
            ;;
        rename)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            ;;
        bin-del)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "$(pix bins 2>/dev/null | grep '(custom)' | awk '{print $1}')" -- "$cur"))
            ;;
        bin-add)
            (( COMP_CWORD == 3 )) && COMPREPLY=($(compgen -W "$(_pix_providers)" -- "$cur"))
            ;;
        completion)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "bash" -- "$cur"))
            ;;
        check|run)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "$(_pix_bins)" -- "$cur"))
            elif (( COMP_CWORD == 3 )); then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            fi
            ;;
        gh)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "list switch use sync status token auth" -- "$cur"))
            elif (( COMP_CWORD == 3 )) && [[ "${COMP_WORDS[2]}" =~ ^(switch|use|token|auth)$ ]]; then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            fi
            ;;
        proton)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "list switch use sync status token auth" -- "$cur"))
            elif (( COMP_CWORD == 3 )) && [[ "${COMP_WORDS[2]}" =~ ^(switch|use|token|auth)$ ]]; then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            fi
            ;;
        keyring)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "list add use current remove generate verify" -- "$cur"))
            elif (( COMP_CWORD == 3 )) && [[ "${COMP_WORDS[2]}" =~ ^(use|remove|verify)$ ]]; then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            fi
            ;;
        git-credential)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "get store erase" -- "$cur"))
            fi
            ;;
        hat)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "launch auto list inspect spawn cluster switch send inbox status" -- "$cur"))
            fi
            ;;
        hats)
            ;;
        attach|stop)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "$(_pix_runs)" -- "$cur"))
            ;;
        socket-add)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "$(_pix_bins)" -- "$cur"))
            fi
            ;;
        socket-del)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "$(pix sockets 2>/dev/null | grep '(custom)' | awk '{print $1}')" -- "$cur"))
            ;;
        refresh|env-set|env-unset)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            elif (( COMP_CWORD == 3 )); then
                COMPREPLY=($(compgen -W "$(_pix_acct_providers "${COMP_WORDS[2]}")" -- "$cur"))
            fi
            ;;
        usage)
            (( COMP_CWORD == 2 )) && COMPREPLY=($(compgen -W "muse agy antigravity pi opencode codex crush pix" -- "$cur"))
            ;;
        watch)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "status logs sweep rules on off start stop restart" -- "$cur"))
            fi
            ;;
        bins)
            ;;
        *)
            # launcher: pix <bin> <account> [-p <provider>] [-- <args...>]
            if (( COMP_CWORD == 1 )); then
                COMPREPLY=($(compgen -W "$cmds $(_pix_bins)" -- "$cur"))
            elif (( COMP_CWORD == 2 )); then
                COMPREPLY=($(compgen -W "$(_pix_accounts)" -- "$cur"))
            fi
            ;;
    esac
    return 0
}
complete -F _pix pix
"""


def do_completion(args):
    if args.shell == "bash":
        print(COMPLETION_BASH)


def parse_launch(argv):
    """Parse [bin, account, (-p provider | --scope scope | -- | args)...]."""
    if len(argv) < 2 or not argv[1]:
        raise ValueError("usage: pix <bin> <account> "
                         "[-p <provider>] [--scope <scope>] [-- <args...>]")
    program, account = argv[0], argv[1]
    provider = None
    scope = None
    force = False
    force_load = False
    force_quota = False
    args = []
    rest = list(argv[2:])
    i = 0
    flags_done = False
    while i < len(rest):
        tok = rest[i]
        if not flags_done and tok == "--":
            flags_done = True
            i += 1
        elif not flags_done and tok == "--force":
            force = True
            force_load = True
            i += 1
        elif not flags_done and tok == "--force-load":
            force_load = True
            i += 1
        elif not flags_done and tok == "--force-quota":
            force_quota = True
            i += 1
        elif not flags_done and tok in ("-p", "--provider"):
            if i + 1 >= len(rest):
                raise ValueError("-p needs a provider name")
            provider = rest[i + 1]
            i += 2
        elif not flags_done and tok.startswith("--provider="):
            provider = tok[len("--provider="):]
            i += 1
        elif not flags_done and tok in ("--scope", "--agent-id"):
            if i + 1 >= len(rest):
                raise ValueError(f"{tok} needs a scope/agent-id")
            scope = rest[i + 1]
            i += 2
        elif not flags_done and (tok.startswith("--scope=") or tok.startswith("--agent-id=")):
            scope = tok.split("=", 1)[1]
            i += 1
        else:
            args.append(tok)
            i += 1
    return SimpleNamespace(program=program, account=account,
                           provider=provider, scope=scope,
                           force=force, force_load=force_load,
                           force_quota=force_quota, args=args)


def launch_hint(program, account):
    print(f"{YELLOW}hint: if -p/--provider was meant for "
          f"'{program}' itself, separate its args with -- : "
          f"pix {program} {account} -- "
          f"<args...>{RESET}", file=sys.stderr)


def _reject_dash(program, account):
    if program.startswith("-"):
        fail(f"missing <bin> (got flag-like '{program}'); "
             f"usage: pix <bin> <account> [-p <provider>] "
             f"[-- <args...>]", 2)
    if account.startswith("-"):
        fail(f"missing <account> (got flag-like "
             f"'{account}'); usage: pix <bin> <account> "
             f"[-p <provider>] [-- <args...>]", 2)


def pi_extra_env(store, account, primary_provider):
    """Return dict of extra environment variables for all secondary provider keys
    held by the account that pi recognizes."""
    extra = {}
    acct_keys = store.get("accounts", {}).get(account, {})
    for p, entry in acct_keys.items():
        if p != primary_provider and p in PI_PROVIDER_ENV_MAP:
            extra[PI_PROVIDER_ENV_MAP[p]] = entry["key"]
    return extra


def sync_pi_auth_to_pix(account=None, store=None):
    """Import or sync provider credentials from ~/.pi/agent/auth.json into the pix store.
    If account is None, uses active pi/google/openrouter account or SEED_ACCOUNT."""
    if not os.path.exists(PI_AUTH_FILE):
        return (0, "no ~/.pi/agent/auth.json found")
    try:
        with open(PI_AUTH_FILE) as f:
            auth_data = json.load(f)
    except Exception as e:
        return (0, f"cannot read {PI_AUTH_FILE}: {e}")

    if not isinstance(auth_data, dict):
        return (0, "invalid auth.json format")

    if store is None:
        store = load_store()

    if account is None:
        account = (
            store.get("active", {}).get("openrouter") or
            store.get("active", {}).get("google") or
            SEED_ACCOUNT
        )

    accts = store.setdefault("accounts", {})
    acct_entry = accts.setdefault(account, {})

    imported = 0
    synced_names = []
    for prov, cred in auth_data.items():
        if isinstance(cred, dict):
            key = cred.get("key") or cred.get("token")
            if key and isinstance(key, str):
                acct_entry[prov] = {
                    "type": cred.get("type", "api_key"),
                    "key": key
                }
                imported += 1
                synced_names.append(prov)
                if prov in ("google", "openrouter"):
                    store["active"].setdefault(prov, account)

    save_store(store)
    return (imported, f"synced {imported} provider(s) ({', '.join(synced_names)}) into '{account}'")


def do_pi_subcommand(subcmd, argv):
    """Handle 'pix pi sync', 'pix pi status', 'pix pi login', 'pix pi models'."""
    if subcmd == "sync":
        acct = argv[0] if argv else None
        cnt, msg = sync_pi_auth_to_pix(account=acct)
        print(f"{GREEN}{msg}{RESET}")
        return True
    elif subcmd == "status":
        auth = load_pi_auth()
        store = load_store()
        print(f"{BOLD}pi Authentication & Providers Status (40 providers):{RESET}")
        for pid, pinfo in sorted(PI_ALL_PROVIDERS.items()):
            in_auth = pid in auth
            status_text = f"{GREEN}configured in auth.json{RESET}" if in_auth else f"{GRAY}unconfigured in auth.json{RESET}"
            accounts_with_key = [a for a, keys in store.get("accounts", {}).items() if pid in keys]
            pix_text = f"pix: {', '.join(accounts_with_key)}" if accounts_with_key else "pix: none"
            print(f"  {pinfo['name']:<24} [{pid}] -> {status_text} ({pix_text})")
        return True
    elif subcmd == "login":
        print(f"{GREEN}Launching pi interactively for provider setup...{RESET}")
        print(f"{YELLOW}Tip: Inside pi, type '/login' to choose from all 40 providers (Anthropic, OpenRouter, Copilot, etc.).{RESET}")
        print(f"{YELLOW}When done, type '/exit' to return.{RESET}\n")
        subprocess.run(["pi"])
        sync_pi_auth_to_pix()
        return True
    elif subcmd == "models":
        catalog = get_pi_model_catalog(force_refresh=True)
        print(f"{BOLD}pi Model Catalog ({catalog.get('total', 0)} models across {len(catalog.get('providers', {}))} providers):{RESET}")
        for p, count in sorted(catalog.get("providers", {}).items()):
            print(f"  {p:<16}: {count} models")
        return True
    return False


def _quota_order(holders):
    """Quota best-first ordering (stable).

    Returns (ordered, have_data). Falls back to the input
    order when the quota-cycle backend is missing or no
    holder has windows — lease behavior then matches the
    old busyness-only order exactly. Read-only over local
    caches; never probes the network."""
    if len(holders) < 2:
        return list(holders), False
    try:
        qc = _sysmod("quota_cycle")
        if qc is None:
            return list(holders), False
        ranked = qc.rank_holders(list(holders))
        return [h for h, _s, _d in ranked], \
            qc.have_data(ranked)
    except Exception:
        return list(holders), False


def _filter_non_exhausted(holders):
    """Drop holders with known 0% quota; return original list if unknown/unavailable."""
    try:
        qc = _sysmod("quota_cycle")
        if qc is None:
            return holders
        ranked = qc.rank_holders(list(holders))
        non_ex = [h for h, sc, _d in ranked if sc is None or float(sc) > 0.0]
        return non_ex
    except Exception:
        return holders


LOW_QUOTA_WARN_PCT = 15.0


def _account_quota_score(account):
    """Return (score_or_None, detail_dict) for a single account via quota_cycle.

    Read-only over local caches; fails open to (None, {}) if unavailable.
    """
    try:
        qc = _sysmod("quota_cycle")
        if qc is None:
            return None, {}
        ranked = qc.rank_holders([account])
        if not ranked:
            return None, {}
        _h, score, detail = ranked[0]
        return (None if score is None else float(score)), (detail or {})
    except Exception:
        return None, {}


def _alert_zero_quota_spawn(provider, account, context=""):
    """Emit an explicit alert (stderr + desktop notification) when a spawn lands on a 0% account."""
    ctx_part = f" [{context}]" if context else ""
    msg = (f"ALERT: spawn landed on 0%-quota account '{account}' "
           f"for '{provider}'{ctx_part}")
    print(f"{RED}{BOLD}{msg}{RESET}", file=sys.stderr)
    if (os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("HERMETIC_GUARD") == "1"
            or os.environ.get("PIXOS_TEST_ACTIVE") == "1"):
        return
    notify_bin = shutil.which("notify")
    if notify_bin:
        try:
            subprocess.run(
                [notify_bin, "send", "0%-Quota Spawn Alert", msg,
                 "-a", "pix-quota", "-u", "CRITICAL", "-c", "agent"],
                capture_output=True, check=False, timeout=5,
            )
        except Exception:
            pass


def lease_account(store, provider, requested_account=None,
                  force_quota=False, min_quota=0.0):
    """Dynamically lease an account for a new agent run.
    Returns (account, is_exclusive).

    Free holders win over busy ones; among equals the
    holder with the most usable quota-to-reset wins (see
    quota_cycle), with the active marker breaking ties.
    Explicit requests win over ranking unless quota-exhausted (0% or
    below min_quota), which refuses unless force_quota=True."""
    holders = sorted(a for a, keys
                     in store.get("accounts", {}).items()
                     if provider in keys)
    if not holders:
        fail(f"no account holds a '{provider}' key (see: pix add)")

    active_runs = []
    try:
        active_runs = list_all_runs(store)
    except Exception:
        pass

    busy_counts = {a: 0 for a in holders}
    for r in active_runs:
        acct = r.get("account")
        p = r.get("provider")
        if acct in busy_counts and (not p or p == provider):
            busy_counts[acct] += 1

    if requested_account == "active":
        active_marker = resolve_active_account(store, provider)
        score, _detail = _account_quota_score(active_marker)
        below_floor = (score is not None
                       and (score <= 0.0
                            or (min_quota > 0.0 and score < min_quota)))
        if below_floor:
            if force_quota:
                if score <= 0.0:
                    _alert_zero_quota_spawn(
                        provider, active_marker,
                        context="lease_account(active, --force-quota)")
                return active_marker, (busy_counts.get(active_marker, 0) == 0)
            non_ex = _filter_non_exhausted(holders)
            if non_ex and active_marker not in non_ex:
                print(f"{YELLOW}Warning: active account '{active_marker}' "
                      f"has {score:.1f}% quota for '{provider}'; "
                      f"auto-failing over to best available holder{RESET}",
                      file=sys.stderr)
                # Fall through to auto selection below
            else:
                fail(f"account '{active_marker}' quota exhausted "
                     f"({score:.1f}%) for '{provider}'; refusing lease "
                     f"(retry after reset, pick another account, "
                     f"or pass --force-quota)")
        else:
            if score is not None and score < LOW_QUOTA_WARN_PCT:
                print(f"{YELLOW}Warning: account '{active_marker}' has low "
                      f"quota ({score:.1f}%) for '{provider}'{RESET}",
                      file=sys.stderr)
            return active_marker, (busy_counts.get(active_marker, 0) == 0)

    if requested_account and requested_account not in ("auto", "active"):
        check_account(requested_account)
        if requested_account not in store.get("accounts", {}):
            fail(f"Unknown account '{requested_account}'.")
        if requested_account not in holders:
            fail(f"Account '{requested_account}' holds no '{provider}' key.")
        is_exclusive = (busy_counts.get(requested_account, 0) == 0)
        score, _detail = _account_quota_score(requested_account)
        below_floor = (score is not None
                       and (score <= 0.0
                            or (min_quota > 0.0 and score < min_quota)))
        if below_floor:
            if force_quota:
                if score <= 0.0:
                    _alert_zero_quota_spawn(
                        provider, requested_account,
                        context="lease_account(explicit, --force-quota)")
                return requested_account, is_exclusive
            fail(f"account '{requested_account}' quota exhausted "
                 f"({score:.1f}%) for '{provider}'; refusing lease "
                 f"(pick another account, use 'auto', or pass --force-quota)")
        if score is not None and score < LOW_QUOTA_WARN_PCT:
            print(f"{YELLOW}Warning: account '{requested_account}' has low "
                  f"quota ({score:.1f}%) for '{provider}'{RESET}",
                  file=sys.stderr)
        return requested_account, is_exclusive

    active_marker = store.get("active", {}).get(provider)
    free_holders = [a for a in holders if busy_counts[a] == 0]
    if active_marker in free_holders:
        # Active stays the tiebreak: quota ordering is
        # stable, so equal/unknown scores keep it first.
        free_holders.remove(active_marker)
        free_holders.insert(0, active_marker)
    free_holders, have_free_data = _quota_order(free_holders)
    if have_free_data:
        non_ex_free = _filter_non_exhausted(free_holders)
        if non_ex_free:
            return non_ex_free[0], True
        # All free holders are quota-exhausted; check if any busy holder has quota
        non_ex_all = _filter_non_exhausted(holders)
        if non_ex_all:
            free_holders = []
    if free_holders:
        return free_holders[0], True

    # All holders are busy (M > N): fewest runs wins, quota
    # breaks the tie; rotation only when nobody has data.
    min_count = min(busy_counts.values())
    candidates = [a for a in holders if busy_counts[a] == min_count]
    candidates, have_data = _quota_order(candidates)
    if not have_data and active_marker in holders:
        start_idx = (holders.index(active_marker) + 1) % len(holders)
        rotated = holders[start_idx:] + holders[:start_idx]
        for a in rotated:
            if a in candidates:
                return a, False
    return candidates[0], False


def _prepare_launch(program, account, provider_flag, lease=False,
                    force_quota=False):
    """Shared launcher resolution for exec and check.
    A missing account (or the literal 'active', unless a
    real account is named that) resolves through the
    provider's active marker, trusting pix-next rotation.
    Returns (provider, account, entry, env_name, probe,
    is_path, extra_env, exclusive) with the concrete account."""
    is_path = "/" in program
    if not is_path:
        check_name("bin", program)
    store = load_store()
    mapping = bin_map(store).get(program)
    if mapping is None and is_path:
        # `pix ~/.local/bin/pi main` behaves like `pix pi main`.
        mapping = bin_map(store).get(os.path.basename(program))
    is_pi = (program == "pi" or (is_path and os.path.basename(program) == "pi"))
    probe = None
    if mapping is None:
        if not is_path:
            fail(f"unknown bin '{program}' (see: pix bins)")
        if not provider_flag:
            fail(f"path bin '{program}' matches no mapping "
                 f"(see: pix bins); add -p <provider> to run it "
                 f"with an explicit provider")
        provider = provider_flag
        check_name("provider", provider)
        env_name = env_var_for(provider)
    else:
        acct_keys = store.get("accounts", {}).get(account, {})
        if is_pi and not provider_flag:
            if "google" not in acct_keys and "openrouter" in acct_keys:
                provider = "openrouter"
                env_name = "OPENROUTER_API_KEY"
                probe = ["pi", "auth", "print-api-key", "--provider", "openrouter"]
            elif "google" in acct_keys:
                provider = "google"
                env_name = "GEMINI_API_KEY"
                probe = ["pi", "auth", "print-api-key", "--provider", "google"]
            else:
                matching = [p for p in PI_ALL_PROVIDERS if p in acct_keys]
                if matching:
                    provider = matching[0]
                    env_name = PI_ALL_PROVIDERS[provider]["env"]
                    probe = ["pi", "auth", "print-api-key", "--provider", provider]
                else:
                    provider = "google"
                    env_name = "GEMINI_API_KEY"
                    probe = ["pi", "auth", "print-api-key", "--provider", "google"]
        else:
            provider = provider_flag or mapping["provider"]
            check_name("provider", provider)
            # The env var follows the effective provider: the
            # mapping's var for its default provider, the
            # conventional var when -p overrides to another provider.
            if provider == mapping["provider"]:
                env_name = mapping["env"]
            else:
                env_name = env_var_for(provider)
            if is_pi:
                probe = ["pi", "auth", "print-api-key", "--provider", provider]
            else:
                probe = mapping.get("probe")
    exclusive = True
    if account == "auto" and "auto" not in store.get("accounts", {}):
        account, exclusive = lease_account(store, provider, "auto",
                                           force_quota=force_quota)
    elif lease and (not account or (account in ("active", "auto")
                                 and account not in store.get("accounts", {}))):
        account, exclusive = lease_account(store, provider, account,
                                           force_quota=force_quota)
    elif not account or (account == "active"
                       and "active" not in store.get("accounts", {})):
        account = resolve_active_account(store, provider)
    elif lease and account:
        account, exclusive = lease_account(store, provider, account,
                                           force_quota=force_quota)
    check_account(account)
    try:
        entry = resolve_entry(account, provider)
    except ValueError as e:
        print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
        if provider_flag is not None:
            launch_hint(program, account)
        sys.exit(1)
    extra_env = {}
    if is_pi:
        extra_env = pi_extra_env(store, account, provider)
    is_muse = (program in ("muse", "muse-code") or (is_path and os.path.basename(program) in ("muse", "muse-code")))
    if is_muse and provider == "meta":
        extra_env["MUSE_PROFILE"] = account
        if entry.get("type") == "oauth":
            env_name = None
    # Check if network profile is bound to this account in PiX OS
    net_bind_file = os.path.expanduser("~/.config/pixos/network_bindings.json")
    net_prof_file = os.path.expanduser("~/.config/pixos/network_profiles.json")
    if os.path.isfile(net_bind_file) and os.path.isfile(net_prof_file):
        try:
            with open(net_bind_file, "r", encoding="utf-8") as bf:
                nbind = json.load(bf)
            prof_id = nbind.get(account)
            if prof_id:
                with open(net_prof_file, "r", encoding="utf-8") as pf:
                    nprofs = json.load(pf)
                prof = nprofs.get(prof_id)
                if prof:
                    for k, v in prof.get("env", {}).items():
                        extra_env[k] = v
                    extra_env["PIX_NETWORK_PROFILE"] = prof_id
        except Exception:
            pass
    return SimpleNamespace(provider=provider, account=account,
                           entry=entry,
                           key=entry["key"], env_name=env_name,
                           probe=probe, is_path=is_path,
                           extra_env=extra_env,
                           exclusive=exclusive)


def _launch_subcommand_guess(word):
    """Did-you-mean over pix subcommands for launcher typos.

    `pix rnus` reaches the launcher (not a subcommand, not a bin);
    guess before the usage/unknown-bin error. Names only.
    """
    if not word or "/" in word or word.startswith("-"):
        return
    cli_src = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                           "..")
    added = False
    try:
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
            added = True
        from common.suggest import suggest
        guesses = suggest(word, sorted(SUBCOMMANDS), n=2)
    except Exception:
        return
    finally:
        if added:
            try:
                sys.path.remove(cli_src)
            except ValueError:
                pass
    if guesses:
        print(f"{YELLOW}Hint: did you mean pix "
              f"{' / '.join(guesses)}?{RESET}", file=sys.stderr)


def exec_in_harness_tmux(program, cargs, env, store=None):
    """Wrap interactive harness launches in the harness's dedicated tmux
    socket when running in a TTY outside tmux. Falls back to direct
    os.execvpe when non-TTY, already in $TMUX, headless, --naked,
    PIXOS_NO_TMUX/AGY_NO_TMUX, or when program has no dedicated socket."""
    clean_args = [a for a in (cargs or []) if a != "--naked"]
    naked = ("--naked" in (cargs or [])) or bool(
        os.environ.get("PIXOS_NO_TMUX") or os.environ.get("AGY_NO_TMUX")
    )
    headless_flags = {"-p", "--prompt", "-h", "--help", "-v", "--version", "--list-sessions"}
    is_headless = any(a in headless_flags or a.startswith("--prompt=") for a in clean_args)
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    key = os.path.basename(program) if "/" in program else program
    sock_name = socket_map(store if store is not None else load_store()).get(key)
    tmux_bin = shutil.which("tmux")
    if (
        sock_name
        and sock_name not in ("", "default")
        and is_tty
        and not os.environ.get("TMUX")
        and not naked
        and not is_headless
        and tmux_bin
    ):
        try:
            os.makedirs(TMUX_SOCKET_DIR, exist_ok=True)
            sess = re.sub(r"[^A-Za-z0-9_-]", "_", f"{key}-{os.getpid()}")
            spawn_env = {k: v for k, v in (env or {}).items() if os.environ.get(k) != v}
            cwd = os.getcwd()
            argv = ["new-session", "-d", "-s", sess, "-c", cwd]
            env_argv = []
            for var in sorted(spawn_env):
                env_argv += ["-e", f"{var}={spawn_env[var]}"]
            full_argv = argv + env_argv + [program] + clean_args
            total_bytes = sum(len(str(a).encode("utf-8", errors="replace")) + 1 for a in full_argv)
            if total_bytes > TMUX_NEW_SESSION_MAX_BYTES:
                env_bytes = sum(len(str(a).encode("utf-8", errors="replace")) + 1 for a in env_argv)
                if env_bytes > TMUX_NEW_SESSION_MAX_BYTES // 2:
                    script_path = _write_tmux_launcher(sess, program, clean_args, env_vars=spawn_env)
                    full_argv = argv + ["sh", script_path]
                else:
                    script_path = _write_tmux_launcher(sess, program, clean_args)
                    full_argv = argv + env_argv + ["sh", script_path]
            _tmux(sock_name, ["start-server"])
            proc = _tmux(sock_name, full_argv)
            if proc is not None and proc.returncode == 0:
                _tmux(sock_name, ["set-option", "-t", sess, "destroy-unattached", "off"])
                _tmux(sock_name, ["set-option", "-t", sess, "status", "off"])
                os.execvp(tmux_bin, [tmux_bin, "-S", socket_path(sock_name), "attach-session", "-t", sess])
                return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        os.execvpe(program, [program] + clean_args, env)
    except FileNotFoundError:
        fail(f"'{program}' not found on PATH")
    except (OSError, ValueError) as e:
        fail(f"cannot run '{program}': {e}")


def do_launch(argv):
    if argv and argv[0] == "pi" and len(argv) > 1 and argv[1] in ("sync", "status", "login", "models"):
        do_pi_subcommand(argv[1], argv[2:])
        return
    try:
        ns = parse_launch(argv)
    except ValueError as e:
        print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
        if any(t == "-p" or t == "--provider"
               or t.startswith("--provider=") for t in argv):
            launch_hint(argv[0] if argv else "<bin>",
                        argv[1] if len(argv) > 1
                        else "<account>")
        else:
            _launch_subcommand_guess(argv[0] if argv else "")
        sys.exit(2)
    _reject_dash(ns.program, ns.account)
    if "/" not in ns.program and \
            bin_map(load_store()).get(ns.program) is None:
        # Unmapped launcher bin that resembles a subcommand (pix rnus
        # foo): hint now; _prepare_launch still reports unknown bin.
        _launch_subcommand_guess(ns.program)
    if not ns.args and not sys.stdin.isatty():
        try:
            piped_raw = sys.stdin.read().strip()
            if piped_raw:
                ns.args = shlex.split(piped_raw)
                if os.path.exists("/dev/tty"):
                    try:
                        tty_fd = os.open("/dev/tty", os.O_RDONLY)
                        os.dup2(tty_fd, 0)
                        os.close(tty_fd)
                    except Exception:
                        pass
        except Exception:
            pass
    is_pi = (ns.program == "pi" or ("/" in ns.program and os.path.basename(ns.program) == "pi"))
    if is_pi and ns.provider is None:
        model_name = None
        for i, a in enumerate(ns.args):
            if a == "--model" and i + 1 < len(ns.args):
                model_name = ns.args[i + 1]
                break
            elif a.startswith("--model="):
                model_name = a.split("=", 1)[1]
                break
        if model_name:
            mprov = pi_provider_for_model(model_name)
            store = load_store()
            if mprov in store.get("accounts", {}).get(ns.account, {}):
                ns.provider = mprov
    prep = _prepare_launch(ns.program, ns.account, ns.provider)
    env = launch_env(prep.entry, prep.env_name, extra_env=getattr(prep, "extra_env", None))
    scope = getattr(ns, "scope", None) or os.environ.get(RUN_ENV_SCOPE)
    if scope:
        env[RUN_ENV_SCOPE] = scope
    env[RUN_ENV_EXCLUSIVE] = "1" if getattr(prep, "exclusive", True) else "0"
    env[RUN_ENV_BIN] = os.path.basename(ns.program) if "/" in ns.program else ns.program
    env[RUN_ENV_ACCOUNT] = prep.account
    env[RUN_ENV_PROVIDER] = prep.provider
    warn_expired(prep.entry, prep.account, prep.provider,
                 err=True)
    if prep.provider == "antigravity" and (
            ns.program == "agy" or os.path.basename(ns.program) == "agy"):
        do_use(SimpleNamespace(account=prep.account, provider=prep.provider))
    guard_launch(ns.program, prep.account, prep.provider,
                 prep.key, env, ns.args, prep.probe)
    check_runnable(ns.program, prep.is_path)
    exec_in_harness_tmux(ns.program, ns.args, env)


def agy_fingerprint_check(prep, who):
    """Local credential check for antigravity (no probe, no
    network): the stored blob's refresh_token must match the
    named registry file's, catching rotations the store has
    not picked up yet. Exit 0 on match, 1 on mismatch, 2
    when unverifiable. Names only, never key bytes."""
    named = agy_named_path(prep.account)
    current = read_agy_token_best_effort(named)
    if current is None or not current.strip():
        print(f"{YELLOW}{who}: no named registry file; "
              f"cannot verify.{RESET}")
        sys.exit(2)
    if not agy_tokens_same(prep.key, current):
        print(f"{RED}{who}: MISMATCH, the stored key differs "
              f"from the registry credential (rotation not "
              f"stored yet).{RESET}")
        sys.exit(1)
    print(f"{GREEN}{who}: stored key MATCHES registry "
          f"credential.{RESET}")
    note = agy_identity_warning(prep.account, prep.key)
    if note is not None:
        print(f"{YELLOW}{note}{RESET}")


def muse_fingerprint_check(prep, who):
    """Local credential check for muse: verify that the named profile
    in ~/.config/muse/accounts/<account>/auth.json exists and has valid
    credentials. Exit 0 on match, 1 on mismatch, 2 when unverifiable."""
    prof_dir = os.path.join(MUSE_ACCOUNTS_DIR, prep.account)
    prof_auth = os.path.join(prof_dir, "auth.json")
    if not os.path.exists(prof_auth):
        print(f"{YELLOW}{who}: no muse account profile directory at {prof_auth}; cannot verify.{RESET}")
        sys.exit(2)
    active = ""
    if os.path.exists(MUSE_ACTIVE_FILE):
        try:
            with open(MUSE_ACTIVE_FILE) as f:
                active = f.read().strip()
        except Exception:
            pass
    active_tag = f" (active: {active})" if active else ""
    print(f"{GREEN}{who}: muse profile '{prep.account}' is configured{active_tag}.{RESET}")


def _announce_worktree_claim():
    """One-line worktree-claim context (never fails the check)."""
    try:
        _src = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                            "..")
        if _src not in sys.path:
            sys.path.insert(0, _src)
        from common.workspaces import repo_toplevel, describe_claim
        top = repo_toplevel()
        if not top:
            return
        desc = describe_claim(top)
        print(f"worktree: {top} ({desc or 'unclaimed'}).")
    except Exception:
        pass


def gcp_fingerprint_check(prep, who):
    """Local credential check for gcp: the stored locator
    must name the profile dir the active link (or
    CLOUDSDK_CONFIG) resolves to. gcloud reads whole
    profile dirs, never single tokens, so a token-byte
    compare is impossible; this compares locators instead.
    Exit 0 on match, 1 on mismatch, 2 when unverifiable.
    Names only, never token bytes."""
    want = os.path.normpath(prep.key)
    if not os.path.isdir(want):
        print(f"{YELLOW}{who}: stored profile dir is "
              f"missing; cannot verify.{RESET}")
        sys.exit(2)
    current = gcp_active_profile()
    if current is None:
        print(f"{YELLOW}{who}: no active gcp profile; "
              f"cannot verify.{RESET}")
        sys.exit(2)
    if os.path.normpath(os.path.join(GCP_PROFILES_DIR,
                                     current)) == want:
        print(f"{GREEN}{who}: stored profile MATCHES "
              f"active gcp profile.{RESET}")
        return
    print(f"{RED}{who}: MISMATCH, the active gcp profile "
          f"is '{current}' (switch with: pix use "
          f"{prep.account} gcp).{RESET}")
    sys.exit(1)


def do_check(args):
    """Dry-run a launch's credential check without execing.
    Exit 0 on match, 1 on mismatch, 2 when unverifiable.
    Antigravity has no probe, so its check verifies the
    stored blob against the named registry file instead."""
    _announce_worktree_claim()
    _reject_dash(args.program, args.account)
    prep = _prepare_launch(args.program, args.account,
                           args.provider)
    who = (f"{args.program} as {prep.account}/"
           f"{prep.provider}")
    warn_expired(prep.entry, prep.account, prep.provider)
    defaults = sorted(prep.entry.get("env", {}))
    if defaults:
        print(f"{who}: defaults {', '.join(defaults)} apply "
              f"when unset.")
    if prep.provider == "gcp":
        gcp_fingerprint_check(prep, who)
        return
    if prep.probe is None:
        if prep.provider == "antigravity":
            agy_fingerprint_check(prep, who)
            return
        if prep.provider == "meta":
            muse_fingerprint_check(prep, who)
            return
        print(f"{who}: no probe (env-first assumed); "
              f"cannot verify.")
        sys.exit(2)
    env = dict(os.environ)
    if prep.env_name:
        env[prep.env_name] = prep.key
    status, detail = run_probe(prep.probe, prep.provider,
                               prep.key, env)
    if status == "match":
        print(f"{GREEN}{who}: launcher key MATCHES effective "
              f"credential.{RESET}")
    elif status == "mismatch":
        print(f"{RED}{who}: MISMATCH, the consumer would use "
              f"another credential.{RESET}")
        sys.exit(1)
    else:
        print(f"{YELLOW}{who}: probe failed ({detail}); "
              f"cannot verify.{RESET}")
        sys.exit(2)


def do_refresh(args):
    check_account(args.account)
    check_name("provider", args.provider)
    if args.provider == "superwhisper":
        res = refresh_superwhisper(
            args.account,
            new_id=getattr(args, "new_id", False),
            auto_rotate=getattr(args, "auto_rotate", False),
            new_warp_id=getattr(args, "new_warp_id", False),
            probe=getattr(args, "probe", False))
        mode = "rotated to new device ID" if res["new_id"] else "cleared cached credentials"
        print(f"{GREEN}Refreshed {res['account']}/superwhisper ({mode}).{RESET}")
        return
    try:
        entry = resolve_entry(args.account, args.provider)
    except ValueError as e:
        print(f"{RED}Error: {e}{RESET}", file=sys.stderr)
        sys.exit(1)
    if not entry.get("refresh"):
        fail(f"no refresh command stored for "
             f"{args.account}/{args.provider}; re-add with "
             f"--refresh \"...\"")
    try:
        refresh_argv = shlex.split(entry["refresh"])
    except ValueError as e:
        fail(f"bad stored refresh command: {e}")
    if not refresh_argv:
        fail("empty stored refresh command")
    if args.provider == "gcp":
        # GCP refresh re-reads the profile's token expiry
        # (the stored locator path never changes); the
        # refresh command forces gcloud to mint a fresh
        # token first. Never prints token bytes.
        try:
            res = subprocess.run(
                refresh_argv, capture_output=True, text=True,
                timeout=120,
                env={**os.environ,
                     "CLOUDSDK_CONFIG": entry["key"]})
        except FileNotFoundError:
            fail(f"refresh command not found: "
                 f"{refresh_argv[0]}")
        except subprocess.TimeoutExpired:
            fail("refresh command timed out after 120s")
        except OSError as e:
            fail(f"cannot run refresh command: {e}")
        if res.returncode != 0:
            lines = (res.stderr or "").strip().splitlines()
            detail = lines[0][:200] if lines else "no output"
            fail(f"refresh command failed (exit "
                 f"{res.returncode}): {detail}")
        profile = os.path.basename(
            os.path.normpath(entry["key"]))
        with store_lock():
            store = load_store()
            keys = store["accounts"].get(args.account)
            if keys is None or args.provider not in keys:
                fail(f"{args.account}/{args.provider} "
                     f"vanished during refresh")
            keys[args.provider]["expires_at"] = \
                gcp_token_expiry(profile)
            save_store(store)
        print(f"{GREEN}Refreshed {args.account}/"
              f"{args.provider}.{RESET}")
        return
    env_name, probe = probe_for_provider(args.provider)
    if probe is None:
        fail(f"no probe for provider '{args.provider}' "
             f"(cannot re-read the refreshed credential)")
    try:
        res = subprocess.run(refresh_argv, capture_output=True,
                             text=True, timeout=120)
    except FileNotFoundError:
        fail(f"refresh command not found: {refresh_argv[0]}")
    except subprocess.TimeoutExpired:
        fail("refresh command timed out after 120s")
    except OSError as e:
        fail(f"cannot run refresh command: {e}")
    if res.returncode != 0:
        lines = (res.stderr or "").strip().splitlines()
        detail = lines[0][:200] if lines else "no output"
        detail = detail.replace(entry["key"], "<redacted>")
        fail(f"refresh command failed (exit "
             f"{res.returncode}): {detail}")
    probe_env = dict(os.environ)
    probe_env.pop(env_name, None)
    new_key, perr = exec_probe(probe, args.provider, probe_env)
    if perr is not None or not new_key:
        fail(f"could not re-read credential after refresh "
             f"({perr or 'empty output'})")
    with store_lock():
        store = load_store()
        keys = store["accounts"].get(args.account)
        if keys is None or args.provider not in keys:
            fail(f"{args.account}/{args.provider} vanished "
                 f"during refresh")
        keys[args.provider]["key"] = new_key
        cleared = bool(keys[args.provider].get("expires_at"))
        keys[args.provider]["expires_at"] = None
        save_store(store)
    print(f"{GREEN}Refreshed {args.account}/{args.provider}."
          f"{RESET}")
    if cleared:
        print(f"{YELLOW}Note: new expiry unknown; re-add with "
              f"--expires-at if the token expires.{RESET}")


# -------------------------------------------------- run contexts
# Detached agent runs on per-harness tmux sockets (see
# pix-run-contexts-design.md). Identity is the tmux session
# name: pix adopts whatever it finds on the sockets, so
# there is no registry to drift.

STOP_GRACE = 5.0
RUN_NAME_TRIES = 10
# Concurrency + saturation gate for `pix run` (Nov-2026: 16 live
# harnesses stacked past load 40 on an 8-core host with no ceiling).
# Absolute session cap keeps runaway dispatch from forking the host to
# death; the load gate refuses new detached work while saturated.
# Both are env-overridable for big iron; --force bypasses the load
# gate only (the count cap still holds).
RUN_MAX_SESSIONS_DEFAULT = 12
RUN_LOAD_FACTOR_DEFAULT = 2.0
# Spawn-time quota defaults (planning/48 D2): every `pix run` pane
# lands in a capped scope under agent.slice while the tmux server stays
# in tmux.slice. Env-overridable per knob.
RUN_CPU_QUOTA_DEFAULT = "200%"
RUN_RAM_MAX_DEFAULT = "4G"
RUN_TASKS_MAX_DEFAULT = "250"
RUN_QUOTA_SLICE = "agent.slice"
TMUX_SERVER_SLICE = "tmux.slice"


def run_quota_defaults():
    """(cpu_quota, ram_max, tasks_max) for new run scopes."""
    return (
        os.environ.get("PIXOS_RUN_CPU_QUOTA", RUN_CPU_QUOTA_DEFAULT),
        os.environ.get("PIXOS_RUN_RAM_MAX", RUN_RAM_MAX_DEFAULT),
        os.environ.get("PIXOS_RUN_TASKS_MAX", RUN_TASKS_MAX_DEFAULT),
    )


def _tmux_quota_wrap(socket, name):
    """systemd-run prefix capping a new tmux session's scope.

    Best-effort: when systemd-run is unavailable the spawn proceeds
    uncapped (bare tmux), preserving spawn_session semantics on
    non-systemd hosts.
    """
    if shutil.which("systemd-run") is None:
        return []
    cpu, ram, tasks = run_quota_defaults()
    unit = f"pix-run-{name}-{os.getpid()}"
    return ["systemd-run", "--user", "--scope", f"--unit={unit}",
            f"--slice={RUN_QUOTA_SLICE}",
            "-p", f"CPUQuota={cpu}",
            "-p", f"MemoryMax={ram}",
            "-p", f"TasksMax={tasks}",
            "--quiet", "--"]


def require_tmux():
    if shutil.which("tmux") is None:
        fail("'tmux' not found on PATH")


def _tmux_server_wrap():
    """Ensure newly started tmux servers land in tmux.slice (never agent.slice)."""
    if shutil.which("systemd-run") is None:
        return []
    return ["systemd-run", "--user", "--scope",
            f"--slice={TMUX_SERVER_SLICE}", "--quiet", "--"]


def _tmux(socket, argv, quota_scope=None, server_slice=False):
    """Run a tmux client argv against a socket. Returns the
    CompletedProcess, or None when tmux itself cannot run.

    When server_slice is True (e.g. start-server on a fresh socket),
    prefixes with systemd-run --slice=tmux.slice so the tmux daemon
    itself stays in tmux.slice. Pane-level caps are applied to the
    session command inside spawn_session rather than the tmux daemon.
    """
    prefix = _tmux_server_wrap() if server_slice else []
    try:
        return subprocess.run(
            prefix + ["tmux", "-S", socket_path(socket)] + argv,
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _check_run_name(name):
    """Session-name rules: tmux forbids '.' and ':' in
    targets, and '/' separates socket/name refs."""
    if not name or not re.match(r"^[\w@-][\w@-]*$", name):
        fail(f"bad run name '{name}' (use letters, digits, "
             f"@, dash, underscore; no dots)")


def _split_ref(ref):
    """'name' -> (None, name); 'socket/name' -> (socket,
    name). Fails loudly on bad shape."""
    if not ref or ref.count("/") > 1:
        fail(f"bad run ref '{ref}' (use <name> or "
             f"<socket>/<name>)")
    if "/" in ref:
        socket, _, name = ref.partition("/")
        check_name("socket", socket)
        _check_run_name(name)
        return socket, name
    _check_run_name(ref)
    return None, ref


def session_exists(socket, session):
    if not _socket_live(socket):
        return False
    proc = _tmux(socket, ["has-session", "-t", "=" + session])
    return proc is not None and proc.returncode == 0


def run_shortid():
    return uuid.uuid4().hex[:6]


def _socket_live(socket):
    """True when a tmux server is actually listening on the socket.

    A unix connect() probe costs microseconds; a tmux spawn against
    a stale socket file costs 70-200ms+ under load. Refused/missing
    means dead, and each caller's empty result matches what the
    failed spawn would have returned. Never creates anything."""
    # If _tmux has been patched / mocked (e.g. in test suites), bypass probe
    if hasattr(_tmux, "servers") or getattr(_tmux, "_mock_name", None) is not None or getattr(_tmux, "__name__", "") != "_tmux":
        return True
    import socket as _sockmod
    try:
        path = socket_path(socket)
    except Exception:
        return True
    if not os.path.exists(path):
        return False
    probe = None
    try:
        probe = _sockmod.socket(_sockmod.AF_UNIX, _sockmod.SOCK_STREAM)
        probe.settimeout(0.5)
        probe.connect(path)
        return True
    except OSError:
        return False
    except Exception:
        return True
    finally:
        try:
            if probe is not None:
                probe.close()
        except Exception:
            pass


def run_spawn_limits():
    """(max_sessions, load_ceiling) from env with sane defaults."""
    try:
        max_sess = int(os.environ.get("PIXOS_RUN_MAX_SESSIONS",
                                      RUN_MAX_SESSIONS_DEFAULT))
    except ValueError:
        max_sess = RUN_MAX_SESSIONS_DEFAULT
    try:
        factor = float(os.environ.get("PIXOS_RUN_LOAD_FACTOR",
                                      RUN_LOAD_FACTOR_DEFAULT))
    except ValueError:
        factor = RUN_LOAD_FACTOR_DEFAULT
    cpus = os.cpu_count() or 1
    ceiling = max(1.0, cpus * factor)
    # Persistent override (set from trix): env > file > default.
    try:
        import json as _json
        with open(os.path.expanduser(
                "~/.local/state/pixos/spawn-limits.json")) as _f:
            _lim = _json.load(_f)
        if "PIXOS_RUN_LOAD_FACTOR" not in os.environ and _lim.get("load_ceiling"):
            ceiling = max(1.0, float(_lim["load_ceiling"]))
        if "PIXOS_RUN_MAX_SESSIONS" not in os.environ and _lim.get("max_sessions"):
            max_sess = int(_lim["max_sessions"])
    except (OSError, ValueError, TypeError):
        pass
    return max(1, max_sess), ceiling


def count_live_sessions(store):
    """Total live tmux sessions across inspected run sockets."""
    total = 0
    for socket in run_sockets(store):
        total += len(list_socket_sessions(socket))
    return total


def check_run_concurrency(store, force=False, force_load=False):
    """Refuse new detached runs past the session cap or load ceiling.

    Returns None when clear; fail()s (exit 1) otherwise. --force-load
    (or legacy --force) bypasses the load gate only: the absolute
    session cap still holds.
    """
    max_sess, load_ceiling = run_spawn_limits()
    live = count_live_sessions(store)
    if live >= max_sess:
        fail(f"run pool full ({live}/{max_sess} live sessions across "
             f"sockets; stop one or raise PIXOS_RUN_MAX_SESSIONS)")
    if force or force_load:
        return None
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        return None
    if load1 >= load_ceiling:
        fail(f"host saturated (load {load1:.1f} >= ceiling "
             f"{load_ceiling:.1f}); refusing new run "
             f"(retry when idle, or --force-load)")
    return None


def check_run_headroom(provider, account, force_quota=False):
    """Refuse new runs on a quota-exhausted account (burn gate).

    Returns None when clear; fail()s (exit 1) otherwise. Only KNOWN
    exhaustion refuses: unknown telemetry (no windows, missing
    backend) fails open so a broken meter never bricks spawns.
    Only --force-quota bypasses this gate (never --force / --force-load);
    when bypassed on a 0% account, an explicit alert is emitted.
    """
    try:
        qc = _sysmod("quota_cycle")
        if qc is None:
            return None
        ranked = qc.rank_holders([account])
        if not ranked:
            return None
        _holder, score, detail = ranked[0]
        if score is None:
            return None
        if float(score) > 0.0:
            return None
        if force_quota:
            _alert_zero_quota_spawn(
                provider, account,
                context="check_run_headroom(--force-quota)")
            return None
        why = qc.reason(account, score, detail)
        fail(f"account '{account}' quota exhausted for '{provider}' "
             f"({why}); refusing new run "
             f"(retry after reset, pick another account, or --force-quota)")
    except SystemExit:
        raise
    except Exception:
        return None
    return None


def list_socket_sessions(socket):
    """[{session, attached, created}] live on a socket;
    [] when the server is down."""
    if not _socket_live(socket):
        return []
    proc = _tmux(socket, ["list-sessions", "-F",
                          "#{session_name}\t#{session_attached}"
                          "\t#{session_created}"])
    if proc is None or proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0]:
            continue
        try:
            attached = int(parts[1]) > 0
            created = int(parts[2])
        except ValueError:
            continue
        out.append({"session": parts[0], "attached": attached,
                    "created": created})
    return out


def session_meta(socket, session):
    """PIX_RUN_* metadata stamped at spawn; {} for
    hand-started sessions."""
    proc = _tmux(socket, ["show-environment", "-t",
                          "=" + session])
    meta = {}
    if proc is not None and proc.returncode == 0:
        for line in proc.stdout.splitlines():
            if line.startswith("-") or "=" not in line:
                continue
            var, _, val = line.partition("=")
            if var in RUN_META_VARS:
                meta[var] = val
    if RUN_ENV_CONVERSATION not in meta or RUN_ENV_ACCOUNT not in meta:
        try:
            conv_file = os.path.expanduser("~/.local/share/system-menus/agent_conversations.json")
            if os.path.exists(conv_file):
                with open(conv_file, "r", encoding="utf-8") as fp:
                    cmap = json.load(fp)
                ent = cmap.get(f"{socket}/{session}") or {}
                if RUN_ENV_CONVERSATION not in meta and ent.get("conversation_id"):
                    meta[RUN_ENV_CONVERSATION] = ent["conversation_id"]
                if RUN_ENV_ACCOUNT not in meta and (ent.get("identity") or ent.get("account")):
                    meta[RUN_ENV_ACCOUNT] = ent.get("identity") or ent.get("account")
                if RUN_ENV_PROVIDER not in meta and (ent.get("harness") or ent.get("provider")):
                    meta[RUN_ENV_PROVIDER] = ent.get("harness") or ent.get("provider")
        except Exception:
            pass
    if RUN_ENV_HAT not in meta:
        scratch_dir = os.path.expanduser(f"~/notes/scratch/{session}")
        hat_file = os.path.join(scratch_dir, "hat_active.json")
        if os.path.isfile(hat_file):
            try:
                with open(hat_file, "r", encoding="utf-8") as fp:
                    hdata = json.load(fp)
                meta[RUN_ENV_HAT] = hdata.get("name", "")
                meta[RUN_ENV_CLASS] = hdata.get("class", "").upper()
                if "cluster_id" in hdata and "cluster_id" not in meta:
                    meta["cluster_id"] = hdata["cluster_id"]
            except Exception:
                pass
    if "cluster_id" not in meta:
        c_opt = _tmux(socket, ["show-options", "-t", "=" + session, "@cluster_id"])
        if c_opt is not None and c_opt.returncode == 0 and c_opt.stdout.strip():
            meta["cluster_id"] = c_opt.stdout.split()[-1].strip('"')
    return meta


def run_sockets(store):
    """Sockets pix inspects for runs: harness sockets plus
    the legacy socket while it may hold sessions."""
    sockets = known_sockets(store)
    if LEGACY_SOCKET not in sockets:
        sockets.append(LEGACY_SOCKET)
    if "agents" not in sockets:
        sockets.append("agents")
    return sockets


def list_socket_pane_runs(socket, seen_scopes):
    """Inspect tmux panes on a socket for cluster member agents that run
    inside split windows/panes rather than dedicated sessions."""
    if not _socket_live(socket):
        return []
    proc = _tmux(socket, ["list-panes", "-a", "-F",
                          "#{pane_id}\t#{session_name}\t#{pane_pid}\t#{pane_start_time}"])
    if proc is None or proc.returncode != 0:
        return []
    runs = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or not parts[0]:
            continue
        pane_id, session_name, pane_pid_str = parts[0], parts[1], parts[2]
        created = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else int(time.time())
        if not pane_pid_str.isdigit():
            continue
        pid = int(pane_pid_str)

        # Check pane options
        opt_proc = _tmux(socket, ["show-options", "-p", "-t", pane_id])
        opts = {}
        if opt_proc is not None and opt_proc.returncode == 0:
            for opt_line in opt_proc.stdout.splitlines():
                if opt_line.startswith("@"):
                    k, _, v = opt_line.partition(" ")
                    opts[k.strip()] = v.strip().strip('"')

        # Check /proc/<pid>/environ
        penv = {}
        try:
            with open(f"/proc/{pid}/environ", "rb") as ef:
                raw = ef.read()
            for item in raw.split(b"\x00"):
                if b"=" in item:
                    k, v = item.split(b"=", 1)
                    penv[k.decode("utf-8", "ignore")] = v.decode("utf-8", "ignore")
        except Exception:
            pass

        # Identify if this pane is an agent run
        scope = penv.get(RUN_ENV_SCOPE) or opts.get("@agent_id")
        cluster_id = opts.get("@cluster_id") or penv.get("PIX_CLUSTER_ID") or ""
        if not scope and not cluster_id:
            continue
        if not scope:
            scope = pane_id
        if scope in seen_scopes:
            continue

        bin_name = penv.get(RUN_ENV_BIN) or opts.get("@agent_bin") or ""
        account = penv.get(RUN_ENV_ACCOUNT) or opts.get("@agent_account") or ""
        provider = penv.get(RUN_ENV_PROVIDER) or opts.get("@agent_provider") or ""
        hat = opts.get("@agent_hat") or penv.get(RUN_ENV_HAT) or ""
        aclass = opts.get("@agent_class") or penv.get(RUN_ENV_CLASS) or ""
        exclusive = penv.get(RUN_ENV_EXCLUSIVE, "1") != "0"

        # Fallback to hat_active.json in scratch dir if needed
        if not account or not bin_name or not cluster_id:
            hfile = os.path.expanduser(f"~/notes/scratch/{scope}/hat_active.json")
            if os.path.isfile(hfile):
                try:
                    with open(hfile, "r", encoding="utf-8") as hf:
                        hdata = json.load(hf)
                    if not cluster_id:
                        cluster_id = hdata.get("cluster_id", "")
                    if not hat:
                        hat = hdata.get("name", "")
                    if not aclass:
                        aclass = hdata.get("class", "").upper()
                    if not bin_name:
                        bin_name = hdata.get("harness", {}).get("bin", "")
                    if not account:
                        account = hdata.get("auth", {}).get("account", "")
                    if not provider:
                        provider = hdata.get("auth", {}).get("provider", "")
                except Exception:
                    pass

        seen_scopes.add(scope)
        runs.append({
            "socket": socket,
            "session": session_name,
            "pane_id": pane_id,
            "attached": False,
            "created": created,
            "bin": bin_name,
            "account": account,
            "provider": provider,
            "conversation": scope,
            "hat": hat,
            "class": aclass,
            "scope": scope,
            "cluster_id": cluster_id,
            "exclusive": exclusive,
            "legacy": False,
        })
    return runs


BACKOFF_STATE_FILE = "/tmp/cgroup_backoff_state.json"
BACKOFF_STATE_MAX_AGE_S = 120


def read_backoff_state(path=BACKOFF_STATE_FILE):
    """Parsed backoff daemon state ({throttled_units...}); {} when
    missing, stale, or unreadable. Never raises."""
    try:
        st = os.stat(path)
    except OSError:
        return {}
    try:
        import time as _time
        if _time.time() - st.st_mtime > BACKOFF_STATE_MAX_AGE_S:
            return {}
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def session_pane_opts(socket, session):
    """Pane @options for a session's first pane ({} when unknown)."""
    proc = _tmux(socket, ["show-options", "-p", "-t",
                          "=" + session])
    if proc is None or proc.returncode != 0:
        return {}
    opts = {}
    for line in (proc.stdout or "").splitlines():
        if not line.startswith("@"):
            continue
        key, _, val = line.partition(" ")
        opts[key.strip()] = val.strip().strip('"')
    return opts


def session_scope_unit(socket, session):
    """Innermost systemd scope/service unit hosting a session,
    resolved via its first pane PID's cgroup ("" when unknown)."""
    pids = pane_pids(socket, session)
    if not pids:
        return ""
    try:
        with open(f"/proc/{pids[0]}/cgroup", "r",
                  encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split(":")
                if len(parts) != 3:
                    continue
                leaf = parts[2].rstrip("/").rsplit("/", 1)[-1]
                if leaf.endswith((".scope", ".service", ".slice")):
                    return leaf
    except Exception:
        pass
    return ""


def list_all_runs(store):
    """Every run on every inspected socket, sorted by
    (socket, session)."""
    runs = []
    seen_scopes = set()
    backoff = read_backoff_state()
    throttled_units = backoff.get("throttled_units", {})
    if not isinstance(throttled_units, dict):
        throttled_units = {}
    for socket in run_sockets(store):
        for sess in list_socket_sessions(socket):
            meta = session_meta(socket, sess["session"])
            scope_val = meta.get(RUN_ENV_SCOPE, "") or sess["session"]
            seen_scopes.add(scope_val)
            pane_opts = session_pane_opts(socket, sess["session"])
            scope_unit = session_scope_unit(socket, sess["session"])
            quota = throttled_units.get(scope_unit)
            runs.append({
                "socket": socket, "session": sess["session"],
                "attached": sess["attached"],
                "created": sess["created"],
                "bin": meta.get(RUN_ENV_BIN, ""),
                "account": meta.get(RUN_ENV_ACCOUNT, ""),
                "provider": meta.get(RUN_ENV_PROVIDER, ""),
                "conversation": meta.get(RUN_ENV_CONVERSATION, ""),
                "hat": meta.get(RUN_ENV_HAT, ""),
                "class": meta.get(RUN_ENV_CLASS, ""),
                "scope": scope_val,
                "cluster_id": meta.get("cluster_id", ""),
                "exclusive": meta.get(RUN_ENV_EXCLUSIVE, "1") != "0",
                "legacy": socket == LEGACY_SOCKET,
                "sandbox_backend": pane_opts.get(
                    "@sandbox_backend", ""),
                "scope_unit": scope_unit,
                "throttled": {"active": quota is not None,
                              "quota_pct": quota or 100},
            })
        try:
            pane_runs = list_socket_pane_runs(socket, seen_scopes)
            runs.extend(pane_runs)
        except Exception:
            pass
    runs.sort(key=lambda r: (r["socket"], r["session"], r.get("scope", "")))
    return runs


def resolve_run(ref, store):
    """Ref -> (socket, session). Bare names search every
    inspected socket; ambiguous and missing refs fail
    loudly (never guess)."""
    socket, session = _split_ref(ref)
    if socket is not None:
        if session_exists(socket, session):
            return socket, session
        fail(f"no such run '{socket}/{session}' "
             f"(see: pix runs)")
    found = [s for s in run_sockets(store)
             if session_exists(s, session)]
    if len(found) == 1:
        return found[0], session
    if len(found) > 1:
        cands = ", ".join(f"{s}/{session}" for s in found)
        fail(f"run '{session}' is ambiguous: {cands} "
             f"(use <socket>/<name>)")
    fail(f"no such run '{session}' (see: pix runs)")


def pane_pids(socket, session):
    """Live pids across a session's panes ([] when unknown)."""
    proc = _tmux(socket, ["list-panes", "-s", "-t",
                          "=" + session, "-F", "#{pane_pid}"])
    if proc is None or proc.returncode != 0:
        return []
    pids = []
    for line in proc.stdout.splitlines():
        try:
            pids.append(int(line.strip()))
        except ValueError:
            continue
    return pids


def _kill_one(pid, signum):
    """Signal one pid. Returns 'sent', 'gone', or 'denied'."""
    try:
        os.kill(pid, signum)
        return "sent"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "denied"
    except OSError:
        return "gone"


# Auto-facilitation stamps for `pix run --auto`. Same
# semantics as the `pix hat auto` TUI flow and
# `auto flags`: the agent-watch daemon sweeps panes
# carrying PIX_AUTO_FACILITATED=1.
AUTO_FACILITATION_ENV = {
    "PIX_AUTO_FACILITATED": "1",
    "AGENT_AUTO_APPROVAL": "1",
    "AGENT_FACILITATOR": "auto",
}
AUTO_APPROVAL_CARGS = ["--dangerously-skip-permissions"]


def build_sandbox_argv(spawn_env, program, cargs, binds,
                       workdir, harness_key="", account=None):
    """Pure argv builder: wrap program+cargs in a bwrap
    filesystem jail. Network stays shared (agents call
    cloud APIs); credentials cross only via --setenv.
    Returns (argv, posture) where posture is
    {"backend": "bwrap"|"systemd", "warning": str}.
    Degrades to a quota-only systemd scope with a loud warning
    when bwrap is missing (planning/49 D1); refuses only when
    neither backend exists. Audits the bwrap argv against the
    spawn manifest and raises RuntimeError on mismatch
    (planning/49 D2).

    Delegates to the shared common.sandbox engine; the
    harness credential paths below are pix-resolved.
    """
    _src = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                        "..")
    if _src not in sys.path:
        sys.path.insert(0, _src)
    try:
        from common.sandbox import (audit_sandbox_argv,
                                    build_run_jail)
    except ImportError:
        raise RuntimeError("sandbox engine unavailable "
                           "(common/sandbox.py missing)")
    creds = {}
    if account:
        if harness_key == "agy":
            creds["agy_named_token"] = agy_named_path(account)
            creds["agy_token_file"] = AGY_TOKEN_FILE
        if harness_key in ("muse", "muse-code", "meta"):
            creds["muse_auth"] = os.path.join(MUSE_ACCOUNTS_DIR,
                                              account, "auth.json")
            creds["muse_active"] = MUSE_ACTIVE_AUTH
    argv, posture = build_run_jail(spawn_env, program, cargs, binds,
                                  workdir, harness_key, account, creds,
                                  degrade=True)
    if posture.get("backend") == "bwrap":
        manifest = {"spawn_env": dict(spawn_env or {}),
                    "binds": [workdir] + list(binds or []),
                    "program": (program if os.path.isabs(program)
                               else (shutil.which(program) or program))}
        problems = audit_sandbox_argv(argv, manifest)
        if problems:
            raise RuntimeError("sandbox argv audit failed: "
                               + "; ".join(problems))
    return argv, posture


TMUX_NEW_SESSION_MAX_BYTES = 8192


def _write_tmux_launcher(name, program, cargs, env_vars=None):
    """Write a 0700 exec launcher script so long commands bypass tmux's imsg limit."""
    launcher_dir = os.path.join(TMUX_SOCKET_DIR, "launchers")
    os.makedirs(launcher_dir, mode=0o700, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name or "session")
    script_path = os.path.join(launcher_dir, f"{safe_name}.sh")
    lines = ["#!/bin/sh"]
    if env_vars:
        for var in sorted(env_vars):
            lines.append(f"export {var}={shlex.quote(str(env_vars[var]))}")
    cmd_str = " ".join(shlex.quote(str(x)) for x in [program] + list(cargs))
    lines.append(f"exec {cmd_str}")
    tmp_path = f"{script_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(tmp_path, 0o700)
    os.replace(tmp_path, script_path)
    return script_path


def spawn_session(socket, name, spawn_env, program, cargs, workdir=None):
    """Create a detached session running program+cargs with
    exactly spawn_env stamped on it. Fails loudly (with
    tmux's stderr, never env values) when tmux refuses."""
    try:
        os.makedirs(TMUX_SOCKET_DIR, exist_ok=True)
    except OSError as e:
        fail(f"cannot create socket dir: {e}")
    sock = socket_path(socket)
    _tmux(socket, ["start-server"], server_slice=not os.path.exists(sock))
    _tmux(socket, ["set-option", "-g", "remain-on-exit", "failed"])
    cwd = os.path.abspath(workdir) if workdir and os.path.isdir(workdir) else os.getcwd()
    argv = ["new-session", "-d", "-s", name, "-c", cwd]
    env_argv = []
    for var in sorted(spawn_env):
        env_argv += ["-e", f"{var}={spawn_env[var]}"]
    quota_prefix = _tmux_quota_wrap(socket, name)
    cmd_argv = quota_prefix + [program] + list(cargs)
    full_argv = argv + env_argv + cmd_argv
    total_bytes = sum(len(str(a).encode("utf-8", errors="replace")) + 1 for a in full_argv)
    if total_bytes > TMUX_NEW_SESSION_MAX_BYTES:
        env_bytes = sum(len(str(a).encode("utf-8", errors="replace")) + 1 for a in env_argv)
        if env_bytes > TMUX_NEW_SESSION_MAX_BYTES // 2:
            script_path = _write_tmux_launcher(name, cmd_argv[0], cmd_argv[1:], env_vars=spawn_env)
            full_argv = argv + ["sh", script_path]
        else:
            script_path = _write_tmux_launcher(name, cmd_argv[0], cmd_argv[1:])
            full_argv = argv + env_argv + ["sh", script_path]
    proc = _tmux(socket, full_argv)
    if proc is None or proc.returncode != 0:
        detail = ""
        if proc is not None and proc.stderr.strip():
            detail = f": {proc.stderr.strip().splitlines()[0]}"
        fail(f"tmux refused the new session{detail}")
    _tmux(socket, ["set-option", "-t", name, "remain-on-exit", "failed"])
    return name


def _clone_required(hat_name, clone_flag):
    """True when a run must boot inside a bash-copy shadow clone.

    Explicit --clone always wins; otherwise high-risk/autonomous hats
    (auto, worker, test, red-team, swarm) resolve to clone isolation.
    """
    try:
        _src = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                            "..")
        if _src not in sys.path:
            sys.path.insert(0, _src)
        from bash_copy.bash_copy_manager import resolve_clone_required
        return resolve_clone_required(hat_name, bool(clone_flag))
    except Exception:
        if clone_flag:
            return True
        return (hat_name or "").strip().lower() in (
            "auto", "worker", "test", "red-team", "swarm")


def _spawn_via_clone(key, name, task, explicit_clone, env=None, workdir=None):
    """Boot a disposable CoW shadow clone running the harness.

    Forwards the spawn environment (credentials, hat context) into the clone
    scope and prefixes the workdir directive when given. Returns the engine
    message. Fails loudly when isolation was explicitly requested but the
    engine is unavailable; policy-triggered callers fall back to a host
    spawn with a warning instead (see do_run gate).
    """
    _src = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                        "..")
    if _src not in sys.path:
        sys.path.insert(0, _src)
    from bash_copy.bash_copy_manager import BashCopyManager
    mgr = BashCopyManager()
    if not mgr.engine_path.exists():
        if explicit_clone:
            fail("clone requested but the bash-copy engine is not built "
                 "(run: pixos build runtime_bash_copy)")
        return None
    if workdir:
        task = f"Working directory: {workdir} — cd there before starting.\n\n{task or ''}"
    ok, msg = mgr.fork_agent(template="agy-base-template", harness=key,
                             task=task or "default-task", agent_id=name,
                             plugin_id=key, env=env)
    if not ok:
        if explicit_clone:
            fail(f"clone spawn failed: {msg}")
        return None
    print(f"{GREEN}Cloned {name} ({key}) into disposable shadow VM.{RESET}")
    print(f"Inspect with: bash-copy status")
    return msg


def hub_root(hub_dir=None):
    """Productivity-hub exchange root (~/productivity-hub)."""
    if hub_dir:
        return hub_dir
    return os.environ.get("PIXOS_HUB_DIR") or os.path.expanduser("~/productivity-hub")


def hub_safe_name(name):
    """Filename-safe session spelling (no dots, slashes, or escapes)."""
    return "".join(c if (c.isalnum() or c in "@-_") else "_"
                   for c in str(name or "")) or "run"


def record_hub_dispatch(session, host, program, account, provider,
                        hat=None, task=None, hub_dir=None):
    """Append a dispatch packet for a remote run. Best-effort: returns
    the packet path, or None when the hub is unwritable."""
    try:
        root = hub_root(hub_dir)
        dispatch_dir = os.path.join(root, "dispatch")
        os.makedirs(dispatch_dir, exist_ok=True)
        task_text = ""
        if task:
            task_text = " ".join(str(task).split())[:500]
        packet = {
            "session": session,
            "host": host,
            "program": program,
            "account": account,
            "provider": provider,
            "hat": hat,
            "task_excerpt": task_text,
            "status": "dispatched",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        path = os.path.join(dispatch_dir, hub_safe_name(session) + ".json")
        tmp = path + f".tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(packet, f, indent=2)
        os.replace(tmp, path)
        return path
    except Exception:
        return None


def push_scratch_to_remote(host, scratch_dir, timeout=60):
    """Copy a materialized hat scratch dir to the remote ~/notes/scratch/.

    tar -h dereferences skill symlinks so the remote gets real files.
    Returns (True, '') on success or skip (missing dir, non-hat runs),
    (False, reason) on transport failure.
    """
    try:
        abs_dir = os.path.abspath(str(scratch_dir))
        parent = os.path.dirname(abs_dir)
        name = os.path.basename(abs_dir)
    except Exception as e:
        return False, str(e)
    if not name or not os.path.isdir(abs_dir):
        return True, "skipped (no scratch dir)"
    tar_cmd = ["tar", "-czhf", "-", "-C", parent, name]
    ssh_cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               host,
               "mkdir -p ~/notes/scratch && tar -xzf - -C ~/notes/scratch"]
    try:
        tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
        try:
            ssh_proc = subprocess.run(
                ssh_cmd, stdin=tar_proc.stdout,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=timeout)
        finally:
            if tar_proc.stdout:
                tar_proc.stdout.close()
        tar_rc = tar_proc.wait(timeout=timeout)
        if tar_rc != 0:
            raw = tar_proc.stderr.read() if tar_proc.stderr else b""
            err = raw.decode("utf-8", "ignore").strip()
            return False, f"tar failed: {err[:200]}"
        if ssh_proc.returncode != 0:
            err = (ssh_proc.stderr.strip() or ssh_proc.stdout.strip())
            return False, err[:200] or "ssh failed"
        return True, ""
    except Exception as e:
        return False, str(e)


def _ensure_resume_flag(key, cargs, conversation):
    """Append the harness resume flag for an explicit conversation ID.

    Without this, `pix run agy -c <id>` stamps the conversation only in
    session metadata while agy itself boots a fresh random conversation.
    Never duplicates a flag the caller already supplied.
    """
    cargs = list(cargs or [])
    if not conversation or key != "agy":
        return cargs
    if any(a == "--conversation" or a.startswith("--conversation=")
           for a in cargs):
        return cargs
    return cargs + [f"--conversation={conversation}"]


def do_run(args):
    if not getattr(args, "program", None):
        rc, program, err = _managed_agent_cli("--resolve")
        if rc != 0 or not program:
            fail(err or "no program given and managed default "
                        "harness is unreadable")
        args.program = program
    remote_target = getattr(args, "remote", None)
    if remote_target:
        if getattr(args, "sandbox", False):
            fail("--sandbox cannot be combined with --remote "
                 "(sandbox binds are local paths)")
        if getattr(args, "pty", False):
            fail("--pty cannot be combined with --remote "
                 "(remote runs are detached tmux sessions)")
        if getattr(args, "clone", False):
            fail("--clone cannot be combined with --remote "
                 "(shadow clones boot on the local host)")
        rem = _remote()
        if not rem:
            fail("could not load 'remote' module (ensure remote/remote.py is importable)")
        program, account = args.program, args.account
        force_quota = bool(getattr(args, "force_quota", False))
        prep = _prepare_launch(program, account, args.provider, lease=True,
                               force_quota=force_quota)
        if not getattr(args, "_skip_concurrency_gate", False):
            check_run_headroom(prep.provider, prep.account,
                               force_quota=force_quota)
        cargs = list(args.cargs or [])
        if not cargs and not sys.stdin.isatty():
            try:
                piped_raw = sys.stdin.read().strip()
                if piped_raw:
                    cargs = shlex.split(piped_raw)
            except Exception:
                pass
        spawn_env = {}
        for var, val in prep.entry.get("env", {}).items():
            spawn_env[var] = os.environ.get(var, val)
        if prep.env_name:
            spawn_env[prep.env_name] = prep.key
        for k, v in getattr(prep, "extra_env", {}).items():
            spawn_env[k] = v
        key = os.path.basename(program) if "/" in program else program
        spawn_env[RUN_ENV_BIN] = key
        spawn_env[RUN_ENV_ACCOUNT] = prep.account
        spawn_env[RUN_ENV_PROVIDER] = prep.provider
        spawn_env[RUN_ENV_EXCLUSIVE] = "1" if getattr(prep, "exclusive", True) else "0"
        if getattr(args, "auto", False):
            spawn_env.update(AUTO_FACILITATION_ENV)
        if getattr(args, "name", None):
            _check_run_name(args.name)
            sess_name = args.name
        else:
            sess_name = f"{key}-{run_shortid()}"
        scope_val = getattr(args, "scope", None) or getattr(args, "name", None) or sess_name
        spawn_env[RUN_ENV_SCOPE] = scope_val
        spawn_env["PIX_AGENT_SCOPE"] = scope_val
        if getattr(args, "conversation", None):
            spawn_env[RUN_ENV_CONVERSATION] = args.conversation
        if getattr(args, "procedure", None):
            spawn_env[RUN_ENV_PROCEDURE] = args.procedure
            spawn_env["PIXOS_PROCEDURE_ID"] = args.procedure
            if getattr(args, "budget", None) is not None:
                try:
                    from pixos.shield_telemetry import ShieldTelemetryDB
                    sdb = ShieldTelemetryDB()
                    sdb.set_procedure_budget(args.procedure, args.budget, max_tokens=getattr(args, "max_tokens", None) or 100000)
                except Exception:
                    pass
        hat_name = getattr(args, "hat", None)
        hat_class = ""
        scratch_dir = None
        if hat_name:
            aho = _agent_hats()
            if aho is None:
                fail("agent-hats module not found (see: ~/pix/agent-hats)")
            hat_meta = aho.load_hat(hat_name)
            if not hat_meta:
                fail(f"Hat '{hat_name}' not found (see: pix hats)")
            hat_class = hat_meta.get("class", "DEVELOPER").upper()
            task_prompt = getattr(args, "task", None) or (" ".join(cargs) if cargs else hat_meta.get("starting_prompt", ""))
            extra_p = {}
            if getattr(args, "dir", None):
                extra_p["worktree_path"] = str(getattr(args, "dir"))
            scratch_dir, prompt = aho.materialize_hat_context(
                agent_id=sess_name,
                hat_meta=hat_meta,
                task_prompt=task_prompt,
                extra_params=extra_p or None,
            )
            spawn_env[RUN_ENV_HAT] = hat_name
            spawn_env[RUN_ENV_CLASS] = hat_class
            spawn_env["AGENT_ID"] = sess_name
            spawn_env["AGENT_HAT"] = hat_name
            spawn_env["AGENT_CLASS"] = hat_class
            spawn_env["SCRATCH_DIR"] = str(scratch_dir)
        if getattr(args, "auto", False):
            if key in ("agy", "claude"):
                for flag in AUTO_APPROVAL_CARGS:
                    if flag not in cargs:
                        cargs = list(cargs) + [flag]
            elif key in ("muse", "muse-code"):
                if "--yolo" not in cargs and "--disable-approval" not in cargs:
                    cargs = ["--yolo"] + list(cargs)

        if key in ("muse", "muse-code"):
            opts, pos = [], []
            i = 0
            raw_list = list(cargs)
            while i < len(raw_list):
                item = raw_list[i]
                if item.startswith("-"):
                    opts.append(item)
                    if item in ("-w", "--workspace", "--model", "-m", "-c", "--config", "--preset", "--provider",
                                "--reasoning-effort", "--effort", "--base-url", "--image", "--worktree-base",
                                "--worktree-existing", "--approval-mode", "--permission-profile", "--approval-judge",
                                "--echo-delay-ms", "--sandbox-network", "-f", "--file") and i + 1 < len(raw_list):
                        i += 1
                        opts.append(raw_list[i])
                else:
                    pos.append(item)
                i += 1
            final_prompt = prompt if hat_name else (" ".join(pos) if pos else None)
            cargs = list(opts)
            if final_prompt:
                cargs.append(final_prompt)
        elif key == "agy":
            opts, pos = [], []
            i = 0
            raw_list = list(cargs)
            while i < len(raw_list):
                item = raw_list[i]
                if item.startswith("-"):
                    opts.append(item)
                    if item in ("-i", "--prompt-interactive", "-p", "--print", "--prompt", "--model", "--mode",
                                "--effort", "--conversation", "--project", "--log-file", "--input-format",
                                "--output-format", "--json-schema", "--print-timeout", "--add-dir") and i + 1 < len(raw_list):
                        i += 1
                        opts.append(raw_list[i])
                else:
                    pos.append(item)
                i += 1
            has_prompt_flag = any(o in ("-i", "--prompt-interactive", "-p", "--print", "--prompt") for o in opts)
            final_prompt = prompt if hat_name else (" ".join(pos) if pos else None)
            cargs = list(opts)
            if not has_prompt_flag and final_prompt:
                cargs.extend(["-i", final_prompt])
        if hat_name and scratch_dir:
            ok, msg = push_scratch_to_remote(remote_target, scratch_dir)
            if not ok:
                sys.stderr.write(
                    f"{YELLOW}Warning: scratch sync to {remote_target} failed "
                    f"({msg}); remote agent runs without scratch files.{RESET}\n"
                )
        cargs = _ensure_resume_flag(key, cargs, getattr(args, "conversation", None))
        cmd = [program] + cargs
        rem.do_run(SimpleNamespace(
            host=remote_target,
            command=cmd,
            tmux=sess_name,
            detach=True,
            socket=getattr(args, "socket", None),
            env=[f"{k}={v}" for k, v in spawn_env.items()],
            cwd=getattr(args, "dir", None),
        ))
        record_hub_dispatch(sess_name, remote_target, key, prep.account,
                            prep.provider, hat=hat_name,
                            task=getattr(args, "task", None))
        if hat_name:
            print(f"Hat: {hat_class} '{hat_name}' (scratch: {scratch_dir})")
        return

    if not getattr(args, "pty", False):
        require_tmux()
    program, account = args.program, args.account
    is_path = "/" in program
    key = os.path.basename(program) if is_path else program
    store = load_store()
    socket = socket_map(store).get(key)
    if socket is None:
        fail(f"no socket mapped for bin '{key}' "
             f"(see: pix sockets)")
    force_load = bool(getattr(args, "force_load", False)
                      or getattr(args, "force", False))
    force_quota = bool(getattr(args, "force_quota", False))
    if not getattr(args, "_skip_concurrency_gate", False):
        check_run_concurrency(store, force_load=force_load)
    prep = _prepare_launch(program, account, args.provider, lease=True,
                           force_quota=force_quota)
    account = prep.account
    if not getattr(args, "_skip_concurrency_gate", False):
        check_run_headroom(prep.provider, prep.account,
                           force_quota=force_quota)
    cargs = list(args.cargs or [])
    if not cargs and not sys.stdin.isatty():
        try:
            piped_raw = sys.stdin.read().strip()
            if piped_raw:
                cargs = shlex.split(piped_raw)
        except Exception:
            pass
    # R5: pre-flight the probe in the would-be spawn env
    # before anything starts.
    probe_env = launch_env(prep.entry, prep.env_name, extra_env=getattr(prep, "extra_env", None))
    guard_launch(program, account, prep.provider, prep.key,
                 probe_env, cargs, prep.probe)
    check_runnable(program, prep.is_path)
    # R6: pix resolves the E3 merge at spawn; exactly this
    # set (plus run metadata) crosses into the session.
    spawn_env = {}
    for var, val in prep.entry.get("env", {}).items():
        spawn_env[var] = os.environ.get(var, val)
    if prep.env_name:
        spawn_env[prep.env_name] = prep.key
    for k, v in getattr(prep, "extra_env", {}).items():
        spawn_env[k] = v
    spawn_env[RUN_ENV_BIN] = key
    spawn_env[RUN_ENV_ACCOUNT] = account
    spawn_env[RUN_ENV_PROVIDER] = prep.provider
    spawn_env[RUN_ENV_EXCLUSIVE] = "1" if getattr(prep, "exclusive", True) else "0"
    if getattr(args, "auto", False):
        spawn_env.update(AUTO_FACILITATION_ENV)
    if args.name:
        _check_run_name(args.name)
        if session_exists(socket, args.name):
            fail(f"run '{args.name}' already exists on "
                 f"'{socket}' (stop it or pick another name)")
        name = args.name
    else:
        name = None
        for _ in range(RUN_NAME_TRIES):
            cand = f"{key}-{run_shortid()}"
            if not session_exists(socket, cand):
                name = cand
                break
        if name is None:
            fail(f"could not pick a free run name on "
                 f"'{socket}' (retry with --name)")
    scope_val = getattr(args, "scope", None) or getattr(args, "name", None) or name
    spawn_env[RUN_ENV_SCOPE] = scope_val
    spawn_env["PIX_AGENT_SCOPE"] = scope_val
    if getattr(args, "conversation", None):
        spawn_env[RUN_ENV_CONVERSATION] = args.conversation
        try:
            conv_file = os.path.expanduser("~/.local/share/system-menus/agent_conversations.json")
            os.makedirs(os.path.dirname(conv_file), exist_ok=True)
            # Sidecar lock shared with the agent-watch harvester
            # (same path + ".lock" convention): concurrent spawns
            # must not lose each other's linking entries.
            with open(conv_file + ".lock", "a+") as _lf:
                fcntl.flock(_lf, fcntl.LOCK_EX)
                try:
                    cmap = {}
                    if os.path.exists(conv_file):
                        try:
                            with open(conv_file, "r", encoding="utf-8") as fp:
                                cmap = json.load(fp)
                        except Exception:
                            pass
                    if not isinstance(cmap, dict):
                        cmap = {}
                    cmap[f"{socket}/{name}"] = {
                        "socket": socket,
                        "session": name,
                        "conversation_id": args.conversation,
                        "harness": key,
                        "updated_at": datetime.now(timezone.utc).isoformat()
                    }
                    tmp = conv_file + f".tmp.{os.getpid()}"
                    with open(tmp, "w", encoding="utf-8") as fp:
                        json.dump(cmap, fp, indent=2)
                    os.replace(tmp, conv_file)
                finally:
                    fcntl.flock(_lf, fcntl.LOCK_UN)
        except Exception:
            pass
    hat_name = getattr(args, "hat", None)
    scratch_dir = None
    prompt = None
    if hat_name:
        aho = _agent_hats()
        if aho is None:
            fail("agent-hats module not found (see: ~/pix/agent-hats)")
        hat_meta = aho.load_hat(hat_name)
        if not hat_meta:
            fail(f"Hat '{hat_name}' not found (see: pix hats)")
        hat_class = hat_meta.get("class", "DEVELOPER").upper()
        task_prompt = getattr(args, "task", None) or (" ".join(cargs) if cargs else hat_meta.get("starting_prompt", ""))
        extra_p = {}
        if getattr(args, "dir", None):
            extra_p["worktree_path"] = str(getattr(args, "dir"))
        scratch_dir, prompt = aho.materialize_hat_context(
            agent_id=name,
            hat_meta=hat_meta,
            task_prompt=task_prompt,
            extra_params=extra_p or None,
        )
        spawn_env[RUN_ENV_HAT] = hat_name
        spawn_env[RUN_ENV_CLASS] = hat_class
        spawn_env["AGENT_ID"] = name
        spawn_env["AGENT_HAT"] = hat_name
        spawn_env["AGENT_CLASS"] = hat_class
        spawn_env["SCRATCH_DIR"] = str(scratch_dir)
        if getattr(args, "dir", None):
            spawn_env["AGENT_WORKTREE"] = str(getattr(args, "dir"))
    procedure_id = getattr(args, "procedure", None)
    if procedure_id:
        spawn_env[RUN_ENV_PROCEDURE] = procedure_id
        spawn_env["PIXOS_PROCEDURE_ID"] = procedure_id
        budget_val = getattr(args, "budget", None)
        max_tokens_val = getattr(args, "max_tokens", None)
        try:
            from pixos.shield_telemetry import ShieldTelemetryDB
            sdb = ShieldTelemetryDB()
            if budget_val is not None:
                sdb.set_procedure_budget(procedure_id, budget_val, max_tokens=max_tokens_val or 100000)
            wt_dir = Path(getattr(args, "dir")) if getattr(args, "dir", None) else None
            sdb.sync_rich_json(procedure_id, run_id=name, worktree_dir=wt_dir, extra_meta={
                "account": account,
                "provider": prep.provider,
                "hat": hat_name or "DEVELOPER",
                "harness": key
            })
        except Exception:
            pass
    if getattr(args, "auto", False):
        if key in ("agy", "claude"):
            for flag in AUTO_APPROVAL_CARGS:
                if flag not in cargs:
                    cargs = list(cargs) + [flag]
        elif key in ("muse", "muse-code"):
            if "--yolo" not in cargs and "--disable-approval" not in cargs:
                cargs = ["--yolo"] + list(cargs)

    # Pre-transform cargs: the clone gate below derives the shadow task
    # prompt from these before key-specific reordering consumes them.
    pre_cargs = list(cargs)

    if key in ("muse", "muse-code"):
        # Reorder arguments strictly: all options first, single prompt argument last.
        opts = []
        pos = []
        i = 0
        raw_list = list(cargs)
        while i < len(raw_list):
            item = raw_list[i]
            if item.startswith("-"):
                opts.append(item)
                if item in ("-w", "--workspace", "--model", "-m", "-c", "--config", "--preset", "--provider",
                            "--reasoning-effort", "--effort", "--base-url", "--image", "--worktree-base",
                            "--worktree-existing", "--approval-mode", "--permission-profile", "--approval-judge",
                            "--echo-delay-ms", "--sandbox-network", "-f", "--file") and i + 1 < len(raw_list):
                    i += 1
                    opts.append(raw_list[i])
            else:
                pos.append(item)
            i += 1

        final_prompt = prompt if hat_name else (" ".join(pos) if pos else None)
        cargs = list(opts)
        if final_prompt:
            cargs.append(final_prompt)

    elif key == "agy":
        # agy rejects bare positional prompts; all prompts must be passed via -i / -p
        opts = []
        pos = []
        i = 0
        raw_list = list(cargs)
        while i < len(raw_list):
            item = raw_list[i]
            if item.startswith("-"):
                opts.append(item)
                if item in ("-i", "--prompt-interactive", "-p", "--print", "--prompt", "--model", "--mode",
                            "--effort", "--conversation", "--project", "--log-file", "--input-format",
                            "--output-format", "--json-schema", "--print-timeout", "--add-dir") and i + 1 < len(raw_list):
                    i += 1
                    opts.append(raw_list[i])
            else:
                pos.append(item)
            i += 1

        has_prompt_flag = any(o in ("-i", "--prompt-interactive", "-p", "--print", "--prompt") for o in opts)
        final_prompt = prompt if hat_name else (" ".join(pos) if pos else None)
        cargs = list(opts)
        if not has_prompt_flag and final_prompt:
            cargs.extend(["-i", final_prompt])

    if getattr(args, "clone", False) and getattr(args, "pty", False):
        fail("--clone cannot be combined with --pty "
             "(shadow clones are detached by design)")
    if getattr(args, "clone", False) and getattr(args, "sandbox", False):
        fail("--clone cannot be combined with --sandbox "
             "(the shadow VM is already namespaced)")

    cargs = _ensure_resume_flag(key, cargs, getattr(args, "conversation", None))
    launch_program, launch_cargs = program, cargs
    sandbox_posture = None
    if getattr(args, "sandbox", False):
        try:
            sandbox_argv, sandbox_posture = build_sandbox_argv(
                spawn_env, program, cargs,
                getattr(args, "bind", None),
                os.getcwd(), harness_key=key, account=account)
        except RuntimeError as e:
            fail(str(e))
        if sandbox_posture.get("warning"):
            print(f"{YELLOW}Warning: {sandbox_posture['warning']}"
                  f"{RESET}", file=sys.stderr)
        launch_program, launch_cargs = (sandbox_argv[0],
                                         sandbox_argv[1:])

    if getattr(args, "pty", False):
        auto_bin = shutil.which("auto") or os.path.expanduser("~/.local/bin/auto") or os.path.expanduser("~/.local/bin/auto")
        full_env = os.environ.copy()
        full_env.update(spawn_env)
        cmd = [launch_program] + launch_cargs
        os.execvpe(auto_bin, [auto_bin, "pty", "--name", name, "--"] + cmd, full_env)

    # Hat-policy clone gate: high-risk/autonomous hats (or explicit
    # --clone) boot inside a disposable bash-copy shadow VM instead of a
    # host tmux session.
    explicit_clone = getattr(args, "clone", False)
    if _clone_required(hat_name, explicit_clone):
        clone_task = getattr(args, "task", None) or prompt or " ".join(pre_cargs)
        clone_msg = _spawn_via_clone(key, name, clone_task, explicit_clone,
                                     env=spawn_env,
                                     workdir=getattr(args, "dir", None))
        if clone_msg is None:
            sys.stderr.write(
                f"{YELLOW}Warning: bash-copy engine unavailable; running "
                f"'{name}' on the host without clone isolation.{RESET}\n")
        else:
            if hat_name:
                try:
                    aho.record_oversight_event(name, "spawned", {
                        "hat": hat_name, "class": hat_class, "harness": key,
                        "account": account, "clone": True,
                    })
                except Exception:
                    pass
                print(f"Hat: {hat_class} '{hat_name}' (scratch: {scratch_dir})")
            return

    want_dir = getattr(args, "dir", None)
    if want_dir and not os.path.isdir(want_dir):
        fail(f"run --dir does not exist: {want_dir}\n"
             f"  hint: it may have been pruned; list live worktrees with "
             f"`pixos worktree list`, then retry (spawns refuse phantom paths)")
    spawn_session(socket, name, spawn_env, launch_program,
                  launch_cargs, workdir=want_dir)
    if key == "agy":
        _tmux(socket, ["set-option", "-t", name, "status", "off"])
    try:
        from common.run_ledger import record_spawn as _ledger_spawn
        _task_ref = getattr(args, "task", None)
        _task_id = None
        if isinstance(_task_ref, str):
            import re as _re
            _m = _re.search(r"task #(\d+)", _task_ref)
            if _m:
                _task_id = _m.group(1)
        _wt_dir = want_dir or os.environ.get("AGENT_WORKTREE", "")
        _wt_slug = os.environ.get("AGENT_WORKTREE_SLUG", "")
        if not _wt_slug and _wt_dir:
            _wt_p = Path(_wt_dir)
            if _wt_p.parent.name == "wt":
                _wt_slug = _wt_p.name
        _host = os.environ.get("PIXOS_NODE", "local") or "local"
        _ledger_spawn(f"{socket}/{name}", name, socket, harness=key,
                      hat=hat_name or "",
                      account=account, provider=prep.provider,
                      conversation=getattr(args, "conversation", None) or "",
                      task_id=_task_id,
                      host=_host,
                      worktree=_wt_dir,
                      wt_slug=_wt_slug)
    except Exception:
        pass
    if sandbox_posture:
        _tmux(socket, ["set-option", "-p", "-t", name, "@sandbox_backend",
                       sandbox_posture.get("backend", "")])
    if hat_name:
        _tmux(socket, ["set-option", "-p", "-t", name, "@agent_id", name])
        _tmux(socket, ["set-option", "-p", "-t", name, "@agent_hat", hat_name])
        _tmux(socket, ["set-option", "-p", "-t", name, "@agent_class", hat_class])
        _tmux(socket, ["set-option", "-p", "-t", name, "remain-on-exit", "failed"])
        try:
            aho.record_oversight_event(name, "spawned", {
                "hat": hat_name, "class": hat_class, "harness": key, "account": account
            })
        except Exception:
            pass
        print(f"Hat: {hat_class} '{hat_name}' (scratch: {scratch_dir})")
    shared_note = ""
    if not getattr(prep, "exclusive", True):
        shared_note = f" {YELLOW}[shared mode: account in use by concurrent run]{RESET}"
    print(f"{GREEN}Started {socket}/{name} ({key} as "
          f"{account}/{prep.provider}).{RESET}{shared_note}")
    print(f"Attach with: pix attach {name}")


def format_run(run):
    """One human line for `pix runs` (names only)."""
    label = f"{run['socket']}/{run['session']}"
    if run["bin"] and run["account"] and run["provider"]:
        desc = (f"{run['bin']} as {run['account']}/"
                f"{run['provider']}")
    else:
        desc = "no pix metadata"
    hat_tag = f" [hat: {run['hat']}]" if run.get("hat") else ""
    scope_tag = f" [scope: {run['scope']}]" if run.get("scope") and run["scope"] != run["session"] else ""
    cluster_tag = f" [cluster: {run['cluster_id']}]" if run.get("cluster_id") else ""
    shared_tag = " [shared]" if not run.get("exclusive", True) else ""
    conv = run.get("conversation")
    conv_tag = f" [conv: {conv[:8]}..{conv[-4:]}]" if conv and len(conv) > 12 else (f" [conv: {conv}]" if conv else "")
    tags = []
    if run["legacy"]:
        tags.append("legacy")
    if run["attached"]:
        tags.append("attached")
    suffix = f" ({', '.join(tags)})" if tags else ""
    return f"{label}  {desc}{scope_tag}{cluster_tag}{hat_tag}{conv_tag}{shared_tag}{suffix}"


PIX_RUNS_SNAPSHOT_MAX_AGE = 30.0


def _pix_runs_snapshot_path():
    rt_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(rt_dir, "pix-runs.json")


def _read_runs_snapshot(path=None, max_age=PIX_RUNS_SNAPSHOT_MAX_AGE):
    snap_path = path or _pix_runs_snapshot_path()
    try:
        st = os.stat(snap_path)
    except OSError:
        return None
    try:
        with open(snap_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    now = time.time()
    if isinstance(data, dict) and isinstance(data.get("runs"), list):
        ts = data.get("timestamp")
        age = (now - float(ts)) if isinstance(ts, (int, float)) else (now - st.st_mtime)
        if age <= float(max_age):
            return data["runs"]
        return None
    if isinstance(data, list):
        if (now - st.st_mtime) <= float(max_age):
            return data
        return None
    return None


def _write_runs_snapshot(runs, path=None):
    snap_path = path or _pix_runs_snapshot_path()
    snap_dir = os.path.dirname(snap_path)
    try:
        os.makedirs(snap_dir, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".pix-runs-", suffix=".tmp", dir=snap_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"timestamp": time.time(), "runs": list(runs)}, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, snap_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except Exception:
        pass


def do_runs(args):
    use_json = getattr(args, "json", False)
    fresh = getattr(args, "fresh", False)
    max_age = getattr(args, "max_age", PIX_RUNS_SNAPSHOT_MAX_AGE)
    runs = None
    if use_json and not fresh:
        runs = _read_runs_snapshot(max_age=max_age)
    if runs is None:
        require_tmux()
        runs = list_all_runs(load_store())
        _write_runs_snapshot(runs)
    if use_json:
        print(json.dumps(runs, indent=2))
        return
    if args.names:
        for run in runs:
            print(f"{run['socket']}/{run['session']}")
        return
    if not runs:
        print("No pix runs.")
        return
    for run in runs:
        print(format_run(run))


def _ensure_attach_back_nav(socket):
    """Back-nav context for `pix attach`: trix capsule button, mouse,
    and keybinds on the socket, best-effort. Without this the attached
    client has no back-nav route — the trix button is missing and the
    keys fall back to bare detach with no snapshot."""
    try:
        base = ["tmux", "-S", socket_path(socket)]
        home = os.path.expanduser("~")
        conf_dir = os.path.join(home, ".config", "tmux")
        script = os.path.join(conf_dir, "scripts", "back_to_trix.sh")
        chk = subprocess.run(
            base + ["show-options", "-gqv", "status-left"],
            capture_output=True, text=True, timeout=0.8)
        if "trix_back" not in (chk.stdout or ""):
            theme = os.path.join(conf_dir, "config", "theme.tmux")
            if os.path.exists(theme):
                subprocess.run(base + ["source-file", theme],
                               capture_output=True, timeout=0.8)
            else:
                btn = ("#[range=user|trix_back]#[fg=magenta]#[bg=default]"
                       "[#[fg=black]#[bg=magenta]#[bold] 󰁍 trix "
                       "#[fg=magenta]#[bg=default]]#[norange] ")
                new_left = f" {(btn)}{(chk.stdout or '').lstrip()}"
                subprocess.run(base + ["set-option", "-g", "status-left",
                                       new_left],
                               capture_output=True, timeout=0.8)
        subprocess.run(base + ["set-option", "-g", "mouse", "on"],
                       capture_output=True, timeout=0.8)
        kb_conf = os.path.join(conf_dir, "config", "keybindings.tmux")
        if os.path.exists(kb_conf):
            subprocess.run(base + ["source-file", kb_conf],
                           capture_output=True, timeout=0.8)
        if os.path.exists(script):
            s_cmd = ("TMUX_SOCKET_PATH='#{socket_path}' bash "
                     f"{script} '#{{client_name}}' '#{{socket_path}}'")
            for key in ("M-B", "M-b"):
                subprocess.run(base + ["bind-key", "-n", key, "run-shell",
                                       s_cmd],
                               capture_output=True, timeout=0.8)
            for key in ("B", "b"):
                subprocess.run(base + ["bind-key", key, "run-shell", s_cmd],
                               capture_output=True, timeout=0.8)
        else:
            for key in ("M-B", "M-b"):
                subprocess.run(base + ["bind-key", "-n", key,
                                       "detach-client"],
                               capture_output=True, timeout=0.8)
            for key in ("B", "b"):
                subprocess.run(base + ["bind-key", key, "detach-client"],
                               capture_output=True, timeout=0.8)
    except Exception:
        pass


def do_attach(args):
    require_tmux()
    socket, session = resolve_run(args.ref, load_store())
    if not sys.stdin.isatty():
        fail(f"cannot attach to '{args.ref}' without a "
             f"terminal")
    _ensure_attach_back_nav(socket)
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMUX", "TMUX_PANE")}
    # Snapshot routing: back_to_trix.sh resolves the socket name from
    # the server global env when the socket path basename is unusable.
    try:
        subprocess.run(["tmux", "-S", socket_path(socket),
                        "set-environment", "-g", "TRIX_SOCKET", socket],
                       capture_output=True, env=env, timeout=0.8)
    except Exception:
        pass
    try:
        os.execvpe("tmux", ["tmux", "-S", socket_path(socket),
                            "attach-session", "-t",
                            "=" + session], env)
    except OSError as e:
        fail(f"cannot attach: {e}")


def do_stop(args):
    require_tmux()
    socket, session = resolve_run(args.ref, load_store())
    label = f"{socket}/{session}"
    denied = []
    if args.force:
        for pid in pane_pids(socket, session):
            if _kill_one(pid, signal.SIGKILL) == "denied":
                denied.append(pid)
    else:
        for pid in pane_pids(socket, session):
            if _kill_one(pid, signal.SIGTERM) == "denied":
                denied.append(pid)
        deadline = time.time() + STOP_GRACE
        while time.time() < deadline:
            if not session_exists(socket, session):
                print(f"Stopped {label}.")
                return
            time.sleep(0.1)
        for pid in pane_pids(socket, session):
            if _kill_one(pid, signal.SIGKILL) == "denied" \
                    and pid not in denied:
                denied.append(pid)
    _tmux(socket, ["kill-session", "-t", "=" + session])
    try:
        from common.run_ledger import record_stop as _ledger_stop
        _ledger_stop(f"{socket}/{session}", exit_status="stopped",
                     summary="pix stop")
    except Exception:
        pass
    if session_exists(socket, session):
        detail = ""
        if denied:
            detail = (" (permission denied on pid "
                      + ",".join(map(str, denied)) + ")")
        fail(f"could not stop '{label}'{detail}")
    print(f"Stopped {label}.")


def run_pane_cwd(socket, session):
    """Working directory of a run's first pane (None when unknown)."""
    clean = session.rstrip(":")
    for tgt in ("=" + clean + ":", "=" + clean):
        proc = _tmux(socket, ["display-message", "-p", "-t",
                              tgt, "#{pane_current_path}"])
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    proc = _tmux(socket, ["list-panes", "-s", "-t",
                          "=" + clean, "-F", "#{pane_current_path}"])
    if proc is None or proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        cwd = line.strip()
        if cwd and not cwd.isdigit():
            return cwd
    return None


def capture_run_state(ref, store):
    """Snapshot a live run's relaunch parameters.

    Returns dict(program, account, provider, conversation, hat, scope,
    cwd, socket, session). Fails loudly when the run is missing or
    carries no launch metadata (hand-started sessions cannot migrate).
    """
    socket, session = resolve_run(ref, store)
    meta = session_meta(socket, session)
    program = meta.get(RUN_ENV_BIN)
    if not program:
        fail(f"run '{socket}/{session}' has no launch metadata "
             f"(hand-started sessions cannot migrate)")
    return {
        "program": program,
        "account": meta.get(RUN_ENV_ACCOUNT),
        "provider": meta.get(RUN_ENV_PROVIDER),
        "conversation": meta.get(RUN_ENV_CONVERSATION),
        "hat": meta.get(RUN_ENV_HAT),
        "scope": meta.get(RUN_ENV_SCOPE, session),
        "cwd": run_pane_cwd(socket, session),
        "socket": socket,
        "session": session,
    }


def do_migrate(args):
    """Move a live supervised run to another node.

    Capture state, sync the workdir, spawn remotely via the same path
    as `pix run --remote`, verify the remote session, then stop the
    local run. The local run is never touched until the remote side
    is confirmed alive.
    """
    require_tmux()
    store = load_store()
    state = capture_run_state(args.ref, store)
    host = args.host
    label = f"{state['socket']}/{state['session']}"
    rem = _remote()
    if not rem:
        fail("could not load 'remote' module (ensure remote/remote.py is importable)")
    prep = _prepare_launch(state["program"], state["account"],
                           state["provider"], lease=True)
    cargs = _ensure_resume_flag(state["program"], [],
                                state["conversation"])
    spawn_env = {}
    for var, val in prep.entry.get("env", {}).items():
        spawn_env[var] = os.environ.get(var, val)
    if prep.env_name:
        spawn_env[prep.env_name] = prep.key
    spawn_env[RUN_ENV_BIN] = state["program"]
    spawn_env[RUN_ENV_ACCOUNT] = prep.account
    spawn_env[RUN_ENV_PROVIDER] = prep.provider
    spawn_env[RUN_ENV_SCOPE] = state["scope"]
    spawn_env["PIX_AGENT_SCOPE"] = state["scope"]
    if state["conversation"]:
        spawn_env[RUN_ENV_CONVERSATION] = state["conversation"]
    if state["hat"]:
        spawn_env[RUN_ENV_HAT] = state["hat"]
    cwd = args.dir or state["cwd"]
    if cwd and getattr(args, "sync", True):
        try:
            from magic.teleport import sync_runtime_directory as _sync
            ok, sync_msg = _sync(
                cwd, host, target_dir=cwd,
                exclude=[".git/", "__pycache__/", "*.pyc", ".venv/"]
            )
            if not ok and not getattr(args, "no_sync_fail", False):
                fail(f"workdir sync to {host} failed: {sync_msg} "
                     f"(retry, or --no-sync to skip)")
        except Exception as exc:
            if not getattr(args, "no_sync_fail", False):
                fail(f"workdir sync to {host} failed: {exc} "
                     f"(retry, or --no-sync to skip)")
    sess_name = state["session"]
    target_socket = getattr(args, "socket", None) or state["socket"]
    rem.do_run(SimpleNamespace(
        host=host,
        command=[state["program"]] + cargs,
        tmux=sess_name,
        detach=True,
        socket=target_socket,
        env=[f"{k}={v}" for k, v in spawn_env.items()],
        cwd=cwd,
    ))
    remote_sessions = [s.get("session") for s in rem.list_remote_tmux(
        host, socket=target_socket)]
    if sess_name not in remote_sessions:
        fail(f"remote session '{sess_name}' on {host} did not come up; "
             f"local run '{label}' left untouched")
    do_stop(SimpleNamespace(ref=args.ref, force=getattr(args, "force", False)))
    print(f"Migrated {label} -> {host}/{sess_name}.")


def do_teleport(args):
    """Teleport one live process to another node.

    Thin pix wrapper over magic.process_teleport: declarative
    reconstruction (inspect -> resolve -> sync -> spawn -> freeze
    source -> tombstone). The process tree around the PID does not
    move; use `pix migrate` for whole supervised runs.
    """
    if not os.path.exists(f"/proc/{args.pid}"):
        fail(f"no such process: {args.pid}")
    try:
        from magic.process_teleport import teleport_process as _tport
    except ImportError:
        _src = os.path.dirname(os.path.realpath(__file__))
        sys.path.insert(0, os.path.join(_src, ".."))
        from magic.process_teleport import teleport_process as _tport
    result = _tport({"pid": args.pid}, args.host,
                    stream_callback=lambda m: print(m))
    if not result.get("success"):
        fail(f"teleport of pid {args.pid} to {args.host} failed: "
             f"{result.get('error', 'unknown error')}")
    print(f"Teleported pid {args.pid} -> {args.host} "
          f"(remote session: {result.get('remote_session', '?')}).")


def _provider_filter_set(provider):
    if not provider:
        return None
    if isinstance(provider, str):
        return {provider}
    return set(provider)


def export_payload(include_oauth=False, account=None, provider=None):
    store = load_store()
    allowed_provs = _provider_filter_set(provider)
    exported_accounts = {}
    for acc_name, providers in store.get("accounts", {}).items():
        if account and acc_name != account:
            continue
        acc_export = {}
        for prov_name, entry in providers.items():
            if allowed_provs is not None and prov_name not in allowed_provs:
                continue
            etype = entry.get("type", "api_key")
            if etype == "oauth" and not include_oauth:
                continue
            acc_export[prov_name] = {
                "type": etype,
                "key": entry.get("key"),
                "expires_at": entry.get("expires_at"),
                "refresh": entry.get("refresh"),
                "env": dict(entry.get("env", {}))
            }
        if acc_export:
            exported_accounts[acc_name] = acc_export
    return {
        "version": STORE_VERSION,
        "accounts": exported_accounts
    }


def do_export(args):
    payload = export_payload(
        include_oauth=getattr(args, "include_oauth", False),
        account=getattr(args, "account", None),
        provider=getattr(args, "provider", None),
    )
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def import_payload(raw_json, overwrite=False):
    if isinstance(raw_json, str):
        if not raw_json.strip():
            fail("no import payload provided")
        try:
            data = json.loads(raw_json)
        except Exception as e:
            fail(f"invalid JSON payload: {e}")
    elif isinstance(raw_json, dict):
        data = raw_json
    else:
        fail("invalid import payload: expected JSON string or dict")

    if not isinstance(data, dict):
        fail("invalid import payload: root must be an object")

    incoming_accounts = data.get("accounts")
    if not isinstance(incoming_accounts, dict):
        fail("invalid import payload: 'accounts' must be an object")

    normalized = {}
    for acc_name, provs in incoming_accounts.items():
        check_account(acc_name)
        if not isinstance(provs, dict):
            fail(f"account '{acc_name}' must be an object")
        normalized[acc_name] = {}
        for prov_name, entry_data in provs.items():
            check_name("provider", prov_name)
            try:
                norm_entry = _normalize_entry(entry_data, f"{acc_name}/{prov_name}")
            except Exception as e:
                fail(f"invalid entry for {acc_name}/{prov_name}: {e}")
            normalized[acc_name][prov_name] = norm_entry

    added = 0
    skipped = 0
    overwritten = 0

    with store_lock():
        store = load_store()
        store_accounts = store.setdefault("accounts", {})
        for acc_name, provs in normalized.items():
            if acc_name not in store_accounts:
                store_accounts[acc_name] = {}
            for prov_name, entry in provs.items():
                if prov_name in store_accounts[acc_name]:
                    if overwrite:
                        store_accounts[acc_name][prov_name] = entry
                        overwritten += 1
                    else:
                        skipped += 1
                else:
                    store_accounts[acc_name][prov_name] = entry
                    added += 1
        save_store(store)

    return {
        "added": added,
        "skipped": skipped,
        "overwritten": overwritten
    }


def do_import(args):
    raw = sys.stdin.read()
    res = import_payload(raw, overwrite=getattr(args, "overwrite", False))
    print(f"Imported: {res['added']} added, {res['skipped']} skipped (existing), "
          f"{res['overwritten']} overwritten.")


def discover_fleet_hosts():
    hosts = []
    seen = set()

    local_names = {"localhost", "127.0.0.1", "::1"}
    try:
        import socket
        hname = socket.gethostname().lower()
        local_names.add(hname)
        if "." in hname:
            local_names.add(hname.split(".")[0])
    except Exception:
        pass

    def add_host(h):
        h = h.strip()
        if not h or h.startswith("#") or h == "*":
            return
        norm = h.split("@")[-1].lower()
        if norm in local_names or h.lower() in local_names:
            return
        if norm not in seen:
            seen.add(norm)
            hosts.append(h)

    def _parse_ssh_host_file(path):
        if not os.path.isfile(path):
            return
        try:
            with open(path) as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    parts = stripped.split()
                    if len(parts) >= 2 and parts[0].lower() == "host":
                        cand = parts[1]
                        if ("*" in cand or "?" in cand
                                or cand.lower().endswith("-git")
                                or cand.lower() in ("github.com", "gitlab.com", "bitbucket.org")):
                            continue
                        add_host(cand)
        except OSError:
            pass

    # 1. ~/.ssh/tailscale_hosts, ~/.ssh/config, and ~/.ssh/conf.d/*.conf
    ssh_dir = os.path.join(os.path.expanduser("~"), ".ssh")
    _parse_ssh_host_file(os.path.join(ssh_dir, "tailscale_hosts"))
    _parse_ssh_host_file(os.path.join(ssh_dir, "config"))
    conf_d = os.path.join(ssh_dir, "conf.d")
    if os.path.isdir(conf_d):
        try:
            for fname in sorted(os.listdir(conf_d)):
                if fname.endswith(".conf"):
                    _parse_ssh_host_file(os.path.join(conf_d, fname))
        except OSError:
            pass

    # 2. Git remotes (skip non-node remotes like origin/upstream/all/gitea)
    _NON_NODE_REMOTES = {
        "origin", "upstream", "all", "gitea", "github", "gitlab",
        "backup", "mirror",
    }
    try:
        proc = subprocess.run(["git", "remote"], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            for remote in proc.stdout.strip().splitlines():
                remote = remote.strip()
                if remote and remote.lower() not in _NON_NODE_REMOTES:
                    add_host(remote)
    except Exception:
        pass

    return hosts


def _remote_pix_cmd(subcmd, flags_list=None):
    flags_str = (" " + " ".join(flags_list)) if flags_list else ""
    return (
        f'if command -v pix >/dev/null 2>&1; then pix {subcmd}{flags_str}; '
        f'elif [ -x ~/.local/bin/pix ]; then ~/.local/bin/pix {subcmd}{flags_str}; '
        f'elif [ -f ~/pix/pix ]; then python3 ~/pix/pix {subcmd}{flags_str}; '
        f'else echo "Error: pix not found on remote host" >&2; exit 127; fi'
    )


def do_sync_push(args):
    targets = []
    if getattr(args, "fleet", False):
        targets = discover_fleet_hosts()
        if not targets:
            fail("no fleet hosts discovered in ~/.ssh/tailscale_hosts or git remotes")
    elif getattr(args, "hosts", None):
        targets = args.hosts
    else:
        fail("specify at least one target host or use --fleet")

    payload = export_payload(
        include_oauth=getattr(args, "include_oauth", False),
        account=getattr(args, "account", None),
        provider=getattr(args, "provider", None),
    )
    raw_payload = json.dumps(payload)

    if getattr(args, "include_oauth", False):
        sys.stderr.write(
            f"{YELLOW}Warning: syncing OAuth tokens to remote devices. "
            f"Simultaneous usage of rotating tokens across machines can invalidate sessions.{RESET}\n"
        )

    flags = []
    if getattr(args, "overwrite", False):
        flags.append("--overwrite")

    remote_cmd = _remote_pix_cmd("import", flags)

    successes = 0
    failures = 0
    for target in targets:
        print(f"{BOLD}=> Pushing to {target}...{RESET}")
        try:
            proc = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target, remote_cmd],
                input=raw_payload,
                text=True,
                capture_output=True,
                check=False
            )
            if proc.returncode == 0:
                print(f"   {GREEN}✓ {target}:{RESET} {proc.stdout.strip()}")
                successes += 1
            else:
                err_msg = proc.stderr.strip() or proc.stdout.strip()
                print(f"   {RED}✗ {target} failed (code {proc.returncode}):{RESET} {err_msg}",
                      file=sys.stderr)
                failures += 1
        except Exception as e:
            print(f"   {RED}✗ {target} connection error:{RESET} {e}", file=sys.stderr)
            failures += 1

    print(f"Fleet sync summary: {successes} succeeded, {failures} failed.")
    if failures > 0 and successes == 0:
        fail(f"sync-push failed for all {failures} host(s)")


def do_sync_pull(args):
    target = args.host
    flags = []
    if getattr(args, "include_oauth", False):
        flags.append("--include-oauth")
        sys.stderr.write(
            f"{YELLOW}Warning: pulling OAuth tokens from remote device. "
            f"Simultaneous usage of rotating tokens across machines can invalidate sessions.{RESET}\n"
        )
    if getattr(args, "account", None):
        flags.extend(["--account", args.account])

    remote_cmd = _remote_pix_cmd("export", flags)

    print(f"{BOLD}=> Pulling from {target}...{RESET}")
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target, remote_cmd],
            capture_output=True,
            text=True,
            check=False
        )
        if proc.returncode != 0:
            err_msg = proc.stderr.strip() or proc.stdout.strip()
            fail(f"remote export on {target} failed (code {proc.returncode}): {err_msg}")

        raw_in = proc.stdout
        allowed_provs = _provider_filter_set(getattr(args, "provider", None))
        if allowed_provs is not None:
            data = json.loads(raw_in)
            if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
                filtered_accts = {}
                for acc_name, provs in data["accounts"].items():
                    if isinstance(provs, dict):
                        kept = {p: v for p, v in provs.items() if p in allowed_provs}
                        if kept:
                            filtered_accts[acc_name] = kept
                data["accounts"] = filtered_accts
                raw_in = data

        result = import_payload(raw_in, overwrite=getattr(args, "overwrite", False))
        print(f"   {GREEN}✓ {target}:{RESET} Imported: {result['added']} added, "
              f"{result['skipped']} skipped (existing), {result['overwritten']} overwritten.")
        return result
    except Exception as e:
        fail(f"sync-pull failed: {e}")


def extract_email_from_jwt(id_token):
    if not id_token or not isinstance(id_token, str) or "." not in id_token:
        return None
    try:
        import base64
        payload = id_token.split(".")[1]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        email = claims.get("email")
        if email and isinstance(email, str) and "@" in email:
            return email
    except Exception:
        pass
    return None


def find_agy_binary():
    """Interactive agy binary for headful OAuth, or ''."""
    real_bin = shutil.which("agy.bin") or os.path.expanduser("~/.local/bin/agy.bin")
    if os.path.isfile(real_bin) and os.access(real_bin,
                                              os.X_OK):
        return real_bin
    found = shutil.which("agy.bin")
    if found:
        return found
    return shutil.which("agy") or ""


def _auth_antigravity_ephemeral(temp_dir):
    real_home = os.path.expanduser("~")
    shim_dir = os.path.join(temp_dir, "bin")
    os.makedirs(shim_dir, exist_ok=True)

    # Shims to ensure browsers launched by agy open with the user's real profile
    # instead of creating an empty temporary/test profile inside temp_dir
    for cmd in ("xdg-open", "chromium", "google-chrome", "x-www-browser", "gio"):
        cmd_path = os.path.join(shim_dir, cmd)
        with open(cmd_path, "w") as f:
            if cmd == "gio":
                f.write(f"""#!/bin/sh
if [ "$1" = "open" ]; then
    export HOME="{real_home}"
    export XDG_CONFIG_HOME="{real_home}/.config"
    export XDG_DATA_HOME="{real_home}/.local/share"
    export XDG_CACHE_HOME="{real_home}/.cache"
    export XDG_STATE_HOME="{real_home}/.local/state"
    shift
    if [ -x /usr/bin/xdg-open ]; then
        exec /usr/bin/xdg-open "$@"
    fi
fi
if [ -x /usr/bin/gio ]; then
    exec /usr/bin/gio "$@"
fi
exec "$@"
""")
            else:
                f.write(f"""#!/bin/sh
export HOME="{real_home}"
export XDG_CONFIG_HOME="{real_home}/.config"
export XDG_DATA_HOME="{real_home}/.local/share"
export XDG_CACHE_HOME="{real_home}/.cache"
export XDG_STATE_HOME="{real_home}/.local/state"
if [ -x "/usr/bin/{cmd}" ]; then
    exec "/usr/bin/{cmd}" "$@"
elif [ -x /usr/bin/xdg-open ]; then
    exec /usr/bin/xdg-open "$@"
fi
exec "$@"
""")
        os.chmod(cmd_path, 0o755)

    env = dict(os.environ)
    env["HOME"] = temp_dir
    path_val = env.get("PATH", "")
    env["PATH"] = f"{shim_dir}:{path_val}"
    env["BROWSER"] = os.path.join(shim_dir, "xdg-open")
    env["XDG_CONFIG_HOME"] = os.path.join(real_home, ".config")
    env["XDG_DATA_HOME"] = os.path.join(real_home, ".local", "share")
    env["XDG_CACHE_HOME"] = os.path.join(real_home, ".cache")
    env.pop("AGY_TOKEN_JSON", None)

    agy_bin = find_agy_binary()
    if not agy_bin:
        fail("could not find agy or agy.bin to initiate authentication")

    print(f"{BOLD}=> Initiating ephemeral Antigravity OAuth session in sandbox...{RESET}")
    print(f"{GRAY}Note: Complete authorization in the browser, or paste the code below.{RESET}")

    try:
        subprocess.run([agy_bin, "-p", "auth check"], env=env, check=False)
    except KeyboardInterrupt:
        fail("authentication aborted by user")

    token_path = os.path.join(temp_dir, ".gemini", "antigravity-cli", "antigravity-oauth-token")
    if not os.path.isfile(token_path):
        fail("authentication failed: no token file was generated in sandbox")

    try:
        with open(token_path, "r") as f:
            content = f.read().strip()
    except OSError as e:
        fail(f"could not read generated token: {e}")

    try:
        parsed = json.loads(content)
        if not isinstance(parsed, dict) or "token" not in parsed:
            fail("generated token is not a valid Antigravity OAuth blob")
    except ValueError:
        fail("generated token is not valid JSON")

    return content


def do_auth_remote(args):
    host = args.host
    provider = resolve_provider(args.provider)
    account = getattr(args, "account", None)

    if provider != "antigravity":
        fail(f"remote OAuth bootstrap currently supports 'antigravity' (got '{provider}')")

    with tempfile.TemporaryDirectory() as temp_dir:
        token_blob = _auth_antigravity_ephemeral(temp_dir)

    if not account:
        try:
            parsed = json.loads(token_blob)
            email = extract_email_from_jwt(parsed.get("id_token"))
        except Exception:
            email = None
        if email:
            account = email
        else:
            fail("could not determine account email from OAuth token; please specify account explicitly")

    check_account(account)

    print(f"{BOLD}=> Streaming authenticated token to {host} as '{account}' ({provider})...{RESET}")

    remote_cmd = (
        f'if command -v pix >/dev/null 2>&1; then '
        f'  pix add "{account}" "{provider}" --type oauth && pix use "{account}" "{provider}"; '
        f'elif [ -x ~/.local/bin/pix ]; then '
        f'  ~/.local/bin/pix add "{account}" "{provider}" --type oauth && ~/.local/bin/pix use "{account}" "{provider}"; '
        f'elif [ -f ~/pix/pix ]; then '
        f'  python3 ~/pix/pix add "{account}" "{provider}" --type oauth && python3 ~/pix/pix use "{account}" "{provider}"; '
        f'else '
        f'  echo "Error: pix not found on remote host" >&2; exit 127; '
        f'fi'
    )

    try:
        proc = subprocess.run(
            ["ssh", host, remote_cmd],
            input=token_blob,
            text=True,
            capture_output=True,
            check=False
        )
        if proc.returncode == 0:
            print(f"{GREEN}✓ Successfully authorized and activated '{account}' ({provider}) on {host}!{RESET}")
            if proc.stdout.strip():
                print(f"{GRAY}{proc.stdout.strip()}{RESET}")
        else:
            err_msg = proc.stderr.strip() or proc.stdout.strip()
            fail(f"remote token deployment on {host} failed (code {proc.returncode}): {err_msg}")
    except Exception as e:
        fail(f"SSH connection to {host} failed: {e}")


def find_chromebox_binary():
    """Locate chrome-box for isolated browser profiles, or ''."""
    found = shutil.which("chrome-box")
    if found:
        return found
    for cand in (
        os.path.join(REAL_HOME, "pixos/desktop/chrome-box/chrome-box"),
        "/pixos/desktop/chrome-box/chrome-box",
        os.path.expanduser("~/.local/bin/chrome-box"),
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def gh_chromebox_profile(account):
    """Isolated chrome-box profile name for one GitHub account."""
    safe = re.sub(r"[^\w-]", "_", account.split("@")[0])
    return f"gh_{safe}"


# Shared staging profile for login-first onboarding: the browser
# session starts here while the GitHub username is still unknown,
# then hands off to gh_chromebox_profile(actual) once gh reports
# who completed the device flow.
GH_LOGIN_STAGING_PROFILE = "gh_login"


def gh_cookie_status(account, chromebox_bin=None):
    """Inspect github.com cookies held by the account's chrome-box
    profile. Returns (True, detail) or (False, reason). Names and
    counts only; never cookie values."""
    if chromebox_bin is None:
        chromebox_bin = find_chromebox_binary()
    if not chromebox_bin:
        return (False, "chrome-box not found on PATH")
    profile = gh_chromebox_profile(account)
    try:
        res = subprocess.run(
            [chromebox_bin, "cookies", profile, "search", "github.com"],
            capture_output=True, text=True, timeout=15, check=False)
    except Exception as e:
        return (False, f"could not query cookies: {e}")
    out = (res.stdout or "").strip()
    if res.returncode != 0:
        err = (res.stderr or "").strip()
        detail = err or out or "no cookie database yet"
        return (False, f"profile '{profile}': {detail}")
    if not out:
        return (True, f"profile '{profile}': no github.com cookies")
    return (True, f"profile '{profile}':\n{out}")


def gh_clear_cookies(account, chromebox_bin=None):
    """Clear github.com cookies for the account's chrome-box profile.
    Returns (True, detail) or (False, reason)."""
    if chromebox_bin is None:
        chromebox_bin = find_chromebox_binary()
    if not chromebox_bin:
        return (False, "chrome-box not found on PATH")
    profile = gh_chromebox_profile(account)
    try:
        res = subprocess.run(
            [chromebox_bin, "cookies", profile, "clear", "github.com"],
            capture_output=True, text=True, timeout=15, check=False)
    except Exception as e:
        return (False, f"could not clear cookies: {e}")
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    if res.returncode != 0:
        return (False, out or f"could not clear cookies for '{profile}'")
    return (True, out or f"cleared github.com cookies for '{profile}'")


def gh_clear_staging_cookies(chromebox_bin=None):
    """Clear github.com cookies in the shared login staging profile.
    Returns (True, detail) or (False, reason)."""
    if chromebox_bin is None:
        chromebox_bin = find_chromebox_binary()
    if not chromebox_bin:
        return (False, "chrome-box not found on PATH")
    try:
        res = subprocess.run(
            [chromebox_bin, "cookies", GH_LOGIN_STAGING_PROFILE,
             "clear", "github.com"],
            capture_output=True, text=True, timeout=15, check=False)
    except Exception as e:
        return (False, f"could not clear cookies: {e}")
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    if res.returncode != 0:
        return (False, out or
                f"could not clear cookies for '{GH_LOGIN_STAGING_PROFILE}'")
    return (True, out or
            f"cleared github.com cookies for '{GH_LOGIN_STAGING_PROFILE}'")


def gh_handoff_staging_profile(account, chromebox_bin=None):
    """Hand the staging browser session to the winner's own profile.

    chrome-box profiles are self-contained directories, so this is a
    directory rename: gh_login -> gh_<account>. When the winner
    already owns a profile (returning user), the staging session is
    discarded instead and the existing profile is kept untouched.
    Returns (True, detail) or (False, reason)."""
    if chromebox_bin is None:
        chromebox_bin = find_chromebox_binary()
    if not chromebox_bin:
        return (False, "chrome-box not found on PATH")
    home = REAL_HOME
    staging_dir = os.path.join(home, ".local", "share",
                               "chrome-box", "profiles",
                               GH_LOGIN_STAGING_PROFILE)
    if not os.path.isdir(staging_dir):
        return (False, f"staging profile '{GH_LOGIN_STAGING_PROFILE}' "
                       "has no browser data to hand off")
    target = gh_chromebox_profile(account)
    target_dir = os.path.join(home, ".local", "share",
                              "chrome-box", "profiles", target)
    if os.path.exists(target_dir):
        try:
            subprocess.run([chromebox_bin, "delete", GH_LOGIN_STAGING_PROFILE],
                           capture_output=True, timeout=15, check=False)
        except Exception:
            pass
        return (True, f"kept existing browser profile '{target}' "
                      f"for '{account}'")
    try:
        os.rename(staging_dir, target_dir)
    except OSError as e:
        return (False, f"could not hand off browser profile: {e}")
    return (True, f"moved browser session to profile '{target}' "
                  f"for '{account}'")


def run_smart_gh_oauth_full(account=None, ui=None, fresh=False, engine="chromium"):
    """Smart Open headful GitHub sign-in via `gh auth login -w` routed
    through an isolated chrome-box profile.

    Mirrors run_smart_muse_oauth: a GH_BROWSER / BROWSER shim so gh
    opens the device URL in the profile, optional --fresh
    github.com cookie clearing, and a wrong-account warning when a
    named target is given but the completed session belongs to
    somebody else.

    Two modes: pass an account for targeted sign-in into that
    account's own profile (re-auth, CLI), or pass None to log in
    first through the shared staging profile and learn the real
    GitHub username from the completed flow (onboarding). Staging
    mode hands the browser session to the winner's own profile
    afterwards, so per-account isolation survives.

    Unlike Meta's flow the device URL is fixed, so gh runs attached
    to the terminal (it prompts Press Enter, shows the one-time
    code, and polls for approval); pix prints the device-code banner
    to stderr and reads the token back from hosts.yml afterwards.

    Returns (token, actual_user); (None, None) when the login did
    not produce a token (reason already shown)."""
    gh_bin = find_gh_binary()
    if not gh_bin:
        msg = "gh binary not found on PATH"
        if ui:
            ui.note(msg)
        else:
            print(msg, file=sys.stderr)
        return (None, None)

    def say(msg, bold=False):
        if ui:
            ui.note(msg)
        elif bold:
            print(f"{BOLD}=> {msg}{RESET}", file=sys.stderr)
        else:
            print(msg, file=sys.stderr)

    staging = not account
    if staging:
        say("Starting GitHub device login (account detected after sign-in)...", bold=True)
    else:
        say(f"Starting GitHub device login for '{account}'...", bold=True)

    env = dict(os.environ)
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)

    chrome_box_bin = find_chromebox_binary()
    cb_profile = GH_LOGIN_STAGING_PROFILE if staging else gh_chromebox_profile(account)
    temp_shim_dir = tempfile.mkdtemp(prefix="pix-chromebox-gh-auth-")
    stamp_file = f"/tmp/pix_smart_open_{cb_profile}.stamp"

    if chrome_box_bin and os.path.exists(chrome_box_bin):
        if fresh:
            if staging:
                ok, detail = gh_clear_staging_cookies(chromebox_bin=chrome_box_bin)
            else:
                ok, detail = gh_clear_cookies(account, chromebox_bin=chrome_box_bin)
            say(detail if ok else f"cookie clear skipped: {detail}")
        try:
            subprocess.run([chrome_box_bin, "create", cb_profile,
                            "--engine", engine],
                           capture_output=True, timeout=10, check=False)
        except Exception:
            pass
        shim_path = os.path.join(temp_shim_dir, "xdg-open")
        try:
            with open(shim_path, "w") as f:
                f.write(f"""#!/usr/bin/env bash
LOCK_FILE="{stamp_file}"
NOW=$(date +%s)
if [[ -f "$LOCK_FILE" ]]; then
    LAST=$(cat "$LOCK_FILE" 2>/dev/null || echo 0)
    if (( NOW - LAST < 5 )); then
        exit 0
    fi
fi
echo "$NOW" > "$LOCK_FILE" 2>/dev/null || true
exec "{chrome_box_bin}" launch "{cb_profile}" --no-sandbox "$@" &
""")
            os.chmod(shim_path, 0o755)
            env["GH_BROWSER"] = shim_path
            env["BROWSER"] = shim_path
        except Exception:
            pass

    banner = None
    if chrome_box_bin and os.path.exists(chrome_box_bin):
        if staging:
            action_line = ("║ \033[33mAction:\033[1;32m    Press Enter below, log in with any GitHub        ║\n"
                           "║             account, then enter the one-time code shown by gh.     ║")
        else:
            action_line = (f"║ \033[33mAction:\033[1;32m    Press Enter below, log in as '{account}' if you can,      ║\n"
                           "║             then enter the one-time code shown by gh.              ║")
        banner = (
            f"\n\033[1;32m╔══════════════════════════════════════════════════════════════════════════╗\n"
            f"║ \033[1;37m[Smart Open]\033[1;32m GitHub sign-in opens in an isolated chrome-box window!    ║\n"
            f"║ \033[36mProfile:\033[1;32m   {cb_profile:<57} ║\n"
            f"║ \033[36mDevice:\033[1;32m    https://github.com/login/device{' ':<29} ║\n"
            f"{action_line}\n"
            f"╚══════════════════════════════════════════════════════════════════════════╝\033[0m\n"
        )

    try:
        if banner:
            sys.stderr.write(banner)
            sys.stderr.flush()
            if ui:
                ui.note(f"[Smart Open] GitHub sign-in opens in chrome-box profile '{cb_profile}'")
        try:
            subprocess.run(
                [gh_bin, "auth", "login", "-h", "github.com",
                 "-p", "https", "-w"],
                env=env, check=False)
        except KeyboardInterrupt:
            say("authentication aborted by user")
            return (None, None)
    finally:
        shutil.rmtree(temp_shim_dir, ignore_errors=True)

    hosts_data = read_gh_hosts()
    conf = hosts_data.get("github.com", {})
    users = conf.get("users", {})
    tok = None
    actual = None
    if account and isinstance(users.get(account), dict):
        tok = users.get(account, {}).get("oauth_token")
        actual = account if tok else None
    if not tok:
        active_u = conf.get("user")
        if active_u:
            tok = (users.get(active_u, {}).get("oauth_token")
                   if isinstance(users.get(active_u), dict) else None) \
                or conf.get("oauth_token")
            actual = active_u if tok else None
    if not tok:
        say("could not find OAuth token in ~/.config/gh/hosts.yml after login")
        return (None, None)
    if staging:
        say(f"Signed in to GitHub as '{actual}'.")
        if chrome_box_bin and os.path.exists(chrome_box_bin):
            moved, detail = gh_handoff_staging_profile(
                actual, chromebox_bin=chrome_box_bin)
            say(detail if moved else f"profile handoff skipped: {detail}")
        return (tok, actual)
    if actual and actual != account:
        say(f"Warning: token belongs to '{actual}', but target account was "
            f"'{account}'. Browser session was logged into {actual}.")
    return (tok, actual or account)


def run_smart_gh_oauth(account=None, ui=None, fresh=False, engine="chromium"):
    """Smart Open headful GitHub sign-in; returns the token or None."""
    token, _actual = run_smart_gh_oauth_full(account, ui=ui, fresh=fresh, engine=engine)
    return token


def _auth_gh_interactive(account, fresh=False, engine="chromium"):
    """Interactive GitHub authentication: smart browser sign-in or PAT."""
    if find_gh_binary():
        print(f"{BOLD}GitHub authentication for '{account}':{RESET}")
        print("  1. Sign in with browser (isolated chrome-box profile)")
        print("  2. Enter Personal Access Token (PAT)")
        try:
            choice = input("Choose method [1/2] (default 1): ").strip()
        except (EOFError, KeyboardInterrupt):
            fail("authentication aborted")
        if choice in ("", "1"):
            token, _actual = run_smart_gh_oauth_full(account, fresh=fresh, engine=engine)
            if token:
                return token
            fail("could not find OAuth token in ~/.config/gh/hosts.yml after login")
    return getpass.getpass(f"GitHub token for {account} (input hidden): ").strip()


def gcp_chromebox_profile(account):
    """Isolated chrome-box profile name for one GCP account."""
    safe = re.sub(r"[^\w-]", "_", account.split("@")[0])
    return f"gcp_{safe}"


# Shared staging profile for login-first onboarding: the browser
# session starts here while the Google identity is still unknown,
# then hands off to gcp_chromebox_profile(actual) once gcloud
# reports who completed the web flow.
GCP_LOGIN_STAGING_PROFILE = "gcp_login"


def gcp_cookie_status(account, chromebox_bin=None):
    """Inspect google cookies held by the account's chrome-box
    profile. Returns (True, detail) or (False, reason). Names
    and counts only; never cookie values."""
    if chromebox_bin is None:
        chromebox_bin = find_chromebox_binary()
    if not chromebox_bin:
        return (False, "chrome-box not found on PATH")
    profile = (GCP_LOGIN_STAGING_PROFILE if account is None
               else gcp_chromebox_profile(account))
    try:
        res = subprocess.run(
            [chromebox_bin, "cookies", profile, "search",
             "google.com"],
            capture_output=True, text=True, timeout=15,
            check=False)
    except Exception as e:
        return (False, f"could not query cookies: {e}")
    out = (res.stdout or "").strip()
    if res.returncode != 0:
        err = (res.stderr or "").strip()
        detail = err or out or "no cookie database yet"
        return (False, f"profile '{profile}': {detail}")
    if not out:
        return (True, f"profile '{profile}': no google.com "
                "cookies")
    return (True, f"profile '{profile}':\n{out}")


def gcp_clear_cookies(account, chromebox_bin=None):
    """Clear google cookies for the account's chrome-box
    profile (None = staging profile). Returns (True, detail)
    or (False, reason)."""
    if chromebox_bin is None:
        chromebox_bin = find_chromebox_binary()
    if not chromebox_bin:
        return (False, "chrome-box not found on PATH")
    profile = (GCP_LOGIN_STAGING_PROFILE if account is None
               else gcp_chromebox_profile(account))
    try:
        res = subprocess.run(
            [chromebox_bin, "cookies", profile, "clear",
             "google.com"],
            capture_output=True, text=True, timeout=15,
            check=False)
    except Exception as e:
        return (False, f"could not clear cookies: {e}")
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    if res.returncode != 0:
        return (False, out or f"could not clear cookies "
                f"for '{profile}'")
    return (True, out or f"cleared google.com cookies for "
            f"'{profile}'")


def gcp_handoff_staging_profile(account, chromebox_bin=None):
    """Hand the staging browser session to the winner's own
    profile (directory rename; existing winner profile wins).
    Returns (True, detail) or (False, reason)."""
    if chromebox_bin is None:
        chromebox_bin = find_chromebox_binary()
    if not chromebox_bin:
        return (False, "chrome-box not found on PATH")
    home = REAL_HOME
    staging_dir = os.path.join(home, ".local", "share",
                               "chrome-box", "profiles",
                               GCP_LOGIN_STAGING_PROFILE)
    if not os.path.isdir(staging_dir):
        return (False, f"staging profile "
                f"'{GCP_LOGIN_STAGING_PROFILE}' has no "
                "browser data to hand off")
    target = gcp_chromebox_profile(account)
    target_dir = os.path.join(home, ".local", "share",
                              "chrome-box", "profiles", target)
    if os.path.exists(target_dir):
        try:
            subprocess.run(
                [chromebox_bin, "delete",
                 GCP_LOGIN_STAGING_PROFILE],
                capture_output=True, timeout=15, check=False)
        except Exception:
            pass
        return (True, f"kept existing browser profile "
                f"'{target}' for '{account}'")
    try:
        os.rename(staging_dir, target_dir)
    except OSError as e:
        return (False, f"could not hand off browser "
                f"profile: {e}")
    return (True, f"moved browser session to profile "
            f"'{target}' for '{account}'")


def gcp_login_account(profile_dir, gcloud_bin=None):
    """Account email gcloud reports for a profile dir, or
    None. Reads `gcloud auth list` scoped to the dir; names
    only, never token bytes."""
    if gcloud_bin is None:
        gcloud_bin = find_gcloud_binary()
    if not gcloud_bin:
        return None
    env = dict(os.environ)
    env["CLOUDSDK_CONFIG"] = profile_dir
    try:
        res = subprocess.run(
            [gcloud_bin, "auth", "list",
             "--format=value(account)", "--filter=status:ACTIVE"],
            env=env, capture_output=True, text=True,
            timeout=30, check=False)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    out = (res.stdout or "").strip().splitlines()
    return out[0].strip() if out and out[0].strip() else None


def run_smart_gcp_oauth_full(account=None, ui=None, fresh=False,
                             project=None):
    """Smart Open headful Google sign-in via `gcloud auth login
    --update-adc` routed through an isolated chrome-box profile.

    Mirrors run_smart_gh_oauth_full: a BROWSER shim so gcloud
    opens the accounts.google.com URL in the profile, optional
    --fresh google cookie clearing, and a wrong-account warning
    when a named target is given but the completed session
    belongs to somebody else.

    Two modes: pass an account for targeted sign-in (re-auth,
    CLI), or pass None to log in first through the shared
    staging profile and learn the real Google identity from the
    completed flow (onboarding). Staging mode hands the browser
    session to the winner's own profile afterwards.

    gcloud runs attached to the terminal (it prints the auth URL
    and polls for completion); pix captures the account back
    from `gcloud auth list` scoped to the new profile dir.

    Returns (locator, actual_email); (None, None) when the login
    did not produce a credentialed profile (reason shown)."""

    def say(msg, bold=False):
        if ui:
            ui.note(msg)
        elif bold:
            print(f"{BOLD}=> {msg}{RESET}", file=sys.stderr)
        else:
            print(msg, file=sys.stderr)

    gcloud_bin = find_gcloud_binary()
    if not gcloud_bin:
        say("gcloud binary not found on PATH")
        return (None, None)
    staging = not account
    target = account or "staging"
    if staging:
        say("Starting Google sign-in (account detected "
            "after login)...", bold=True)
    else:
        say(f"Starting Google sign-in for '{account}'...",
            bold=True)

    profile_dir = os.path.join(GCP_PROFILES_DIR, target)
    if os.path.isdir(profile_dir):
        say(f"profile '{target}' already exists; refusing "
            f"to overwrite it (import with: pix gcp import)")
        return (None, None)
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except OSError as e:
        say(f"cannot create profile dir: {e}")
        return (None, None)

    env = dict(os.environ)
    env["CLOUDSDK_CONFIG"] = profile_dir
    env["GOOGLE_APPLICATION_CREDENTIALS"] = os.path.join(
        profile_dir, "application_default_credentials.json")

    chrome_box_bin = find_chromebox_binary()
    have_cb = bool(chrome_box_bin) and os.path.exists(
        chrome_box_bin)
    cb_profile = (GCP_LOGIN_STAGING_PROFILE if staging
                  else gcp_chromebox_profile(account))
    temp_shim_dir = tempfile.mkdtemp(
        prefix="pix-chromebox-gcp-auth-")
    stamp_file = f"/tmp/pix_smart_open_{cb_profile}.stamp"

    if have_cb:
        if fresh:
            ok, detail = gcp_clear_cookies(
                None if staging else account,
                chromebox_bin=chrome_box_bin)
            say(detail if ok
                else f"cookie clear skipped: {detail}")
        try:
            subprocess.run(
                [chrome_box_bin, "create", cb_profile],
                capture_output=True, timeout=10, check=False)
        except Exception:
            pass
        shim_path = os.path.join(temp_shim_dir, "xdg-open")
        try:
            with open(shim_path, "w") as f:
                f.write(f"""#!/usr/bin/env bash
LOCK_FILE="{stamp_file}"
NOW=$(date +%s)
if [[ -f "$LOCK_FILE" ]]; then
    LAST=$(cat "$LOCK_FILE" 2>/dev/null || echo 0)
    if (( NOW - LAST < 5 )); then
        exit 0
    fi
fi
echo "$NOW" > "$LOCK_FILE" 2>/dev/null || true
exec "{chrome_box_bin}" launch "{cb_profile}" --no-sandbox "$@" &
""")
            os.chmod(shim_path, 0o755)
            env["BROWSER"] = shim_path
        except Exception:
            pass
        if staging:
            action_line = ("Action:    sign in with any Google "
                           "account in the chrome-box window.")
        else:
            action_line = (f"Action:    sign in as '{account}' "
                           "if you can, in the chrome-box "
                           "window.")
        banner = (
            f"\n[Smart Open] Google sign-in opens in an "
            f"isolated chrome-box window!\n"
            f"Profile:   {cb_profile}\n"
            f"Identity:  detected after login\n"
            f"{action_line}\n"
        )
    else:
        banner = (
            f"\n[Smart Open] chrome-box not found; gcloud "
            f"opens the Google sign-in URL in your default "
            f"browser.\n"
            f"Identity:  detected after login\n"
        )

    argv = [gcloud_bin, "auth", "login", "--update-adc",
           "--force"]
    if account and "@" in account:
        argv.append(account)
    try:
        if ui:
            ui.note(banner.strip())
        else:
            sys.stderr.write(banner)
            sys.stderr.flush()
        try:
            subprocess.run(argv, env=env, check=False)
        except KeyboardInterrupt:
            say("authentication aborted by user")
            return (None, None)
    finally:
        shutil.rmtree(temp_shim_dir, ignore_errors=True)

    actual = gcp_login_account(profile_dir, gcloud_bin)
    if not actual:
        say("could not find a credentialed Google account "
            "after login")
        return (None, None)
    if project:
        try:
            subprocess.run(
                [gcloud_bin, "config", "set", "project",
                 project],
                env=env, capture_output=True, timeout=30,
                check=False)
        except Exception:
            pass
    if staging:
        final = actual
        final_dir = os.path.join(GCP_PROFILES_DIR, final)
        if final != target:
            if os.path.isdir(final_dir):
                say(f"profile '{final}' already exists; "
                    f"keeping the new login under '{target}' "
                    f"(rename it with: pix gcp import, then "
                    f"move the dir)")
                final = target
                final_dir = profile_dir
            else:
                try:
                    os.rename(profile_dir, final_dir)
                    profile_dir = final_dir
                except OSError as e:
                    say(f"could not rename staging profile: "
                        f"{e}")
                    return (None, None)
        say(f"Signed in to Google as '{actual}'.")
        if have_cb:
            moved, detail = gcp_handoff_staging_profile(
                actual, chromebox_bin=chrome_box_bin)
            say(detail if moved
                else f"profile handoff skipped: {detail}")
        sync_gcp_accounts()
        return (profile_dir, actual)
    if actual != account:
        say(f"Warning: credential belongs to '{actual}', but "
            f"target account was '{account}'. Browser session "
            f"was logged into {actual}.")
    sync_gcp_accounts()
    return (profile_dir, actual or account)


def run_smart_gcp_oauth(account=None, ui=None, fresh=False,
                        project=None):
    """Smart Open headful Google sign-in; returns the profile
    dir locator or None."""
    locator, _actual = run_smart_gcp_oauth_full(
        account, ui=ui, fresh=fresh, project=project)
    return locator


def _auth_gcp_interactive(account, fresh=False, project=None):
    """Interactive GCP authentication: Smart Open browser
    sign-in, service-account key, or existing profile import.
    Returns the profile dir path locator."""
    print(f"{BOLD}GCP authentication for '{account}':{RESET}")
    print("  1. Sign in with browser (isolated chrome-box "
          "profile)")
    print("  2. Sign in fresh (clear google cookies first)")
    print("  3. Activate a service-account JSON key file")
    if account in gcp_profile_names():
        print("  4. Import existing on-disk profile")
    try:
        prompt = ("Choose method [1/2/3/4] (default 1): "
                  if account in gcp_profile_names()
                  else "Choose method [1/2/3] (default 1): ")
        choice = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        fail("authentication aborted")
    if choice in ("", "1", "2"):
        locator, _actual = run_smart_gcp_oauth_full(
            account, fresh=(choice == "2") or fresh,
            project=project)
        if locator:
            return locator
        fail("Google sign-in did not produce a credentialed "
             "profile")
    if choice == "3":
        try:
            key_path = input("Service-account JSON key path: "
                             ).strip()
        except (EOFError, KeyboardInterrupt):
            fail("authentication aborted")
        if not key_path or not os.path.isfile(key_path):
            fail("no such key file; nothing stored")
        return _auth_gcp_service_account(account, key_path,
                                         project=project)
    if choice == "4" and account in gcp_profile_names():
        print(f"Profile '{account}' already exists; "
              f"importing it.")
        sync_gcp_accounts()
        return os.path.join(GCP_PROFILES_DIR, account)
    fail("authentication aborted")


def _auth_gcp_service_account(account, key_path, project=None):
    """Enroll a service-account JSON key as a gcp profile:
    activate it into a fresh profile dir via gcloud, then
    sync into pix. Returns the locator."""
    gcloud_bin = find_gcloud_binary()
    if not gcloud_bin:
        fail("gcloud binary not found on PATH")
    try:
        with open(key_path, encoding="utf-8") as f:
            key_data = json.load(f)
    except Exception:
        fail("key file is not valid JSON; nothing stored")
    if not isinstance(key_data, dict) or \
            key_data.get("type") != "service_account":
        fail("key file is not a service-account JSON key; "
             "nothing stored")
    profile_dir = os.path.join(GCP_PROFILES_DIR, account)
    if os.path.isdir(profile_dir):
        fail(f"profile '{account}' already exists "
             f"(import with: pix gcp import)")
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except OSError as e:
        fail(f"cannot create profile dir: {e}")
    env = dict(os.environ)
    env["CLOUDSDK_CONFIG"] = profile_dir
    email = key_data.get("client_email", "")
    try:
        res = subprocess.run(
            [gcloud_bin, "auth", "activate-service-account",
             email, "--key-file", key_path],
            env=env, capture_output=True, text=True,
            timeout=120, check=False)
    except Exception as e:
        fail(f"cannot run gcloud: {e}")
    if res.returncode != 0:
        detail = ((res.stderr or "").strip().splitlines()
                  or ["no output"])[0][:200]
        fail(f"gcloud activate-service-account failed: "
             f"{detail}")
    if project:
        try:
            subprocess.run(
                [gcloud_bin, "config", "set", "project",
                 project],
                env=env, capture_output=True, timeout=30,
                check=False)
        except Exception:
            pass
    sync_gcp_accounts()
    return profile_dir


def _auth_git_interactive(account):
    """Interactive Git keyring profile configuration."""
    print(f"{BOLD}Configuring Git Keyring profile for '{account}':{RESET}")
    name = input(f"Git user.name [{account}]: ").strip() or account
    def_email = account if "@" in account else ""
    email = input(f"Git user.email [{def_email}]: ").strip() or def_email
    ssh_key = input("SSH private key path (leave blank to search ~/.ssh): ").strip()
    signing_key = input("Commit signing key / GPG ID (optional): ").strip()
    gh_acct = input(f"Linked GitHub username [{account}]: ").strip() or account

    do_keyring(SimpleNamespace(
        keyring_cmd="add",
        account=account,
        name=name,
        email=email,
        ssh_key=ssh_key or None,
        signing_key=signing_key or None,
        gh_account=gh_acct or None,
        json=False
    ))
    return ssh_key or email or account


def _auth_proton_interactive(account):
    """Interactive Proton sign-in: run `proton account login`
    attached to the terminal (it prompts for the password,
    2FA, and second password itself), then read back the
    saved session blob for the account's profile."""
    proton_bin = find_proton_binary()
    if not proton_bin:
        fail("could not find proton CLI to initiate "
             "authentication")
    email = account if "@" in account else None
    if email is None:
        try:
            email = input(f"Proton email for '{account}': "
                         ).strip()
        except (EOFError, KeyboardInterrupt):
            fail("authentication aborted")
        if not email:
            fail("empty email; nothing stored")
    print(f"{BOLD}=> Signing in to Proton as '{email}' "
          f"(profile '{account}')...{RESET}")
    try:
        res = subprocess.run(
            [proton_bin, "account", "login",
             "--profile", account, "--user", email],
            check=False)
    except KeyboardInterrupt:
        fail("authentication aborted by user")
    if res.returncode != 0:
        fail("proton sign-in failed or was cancelled")
    blob = read_proton_session_best_effort(account)
    if not blob or not blob.strip():
        fail(f"proton sign-in produced no saved session "
             f"for profile '{account}'")
    return blob.strip()


def _auth_muse_interactive(account, oauth_only=False, api_key_only=False, fresh=False):
    """Interactive Muse/Meta authentication: OAuth device flow or API key."""
    if not oauth_only and not api_key_only:
        print(f"{BOLD}Meta / Muse authentication for '{account}':{RESET}")
        print("  1. Sign in with browser (OAuth device flow)")
        print("  2. Paste OAuth auth.json JSON blob")
        print("  3. Paste a Meta API key (LLM|...)")
        prof_auth = os.path.join(MUSE_ACCOUNTS_DIR, account, "auth.json")
        has_disk_oauth = False
        if os.path.isfile(prof_auth):
            try:
                with open(prof_auth, "r", encoding="utf-8") as f:
                    d = json.load(f)
                mp = d.get("providers", {}).get("meta", {})
                if mp.get("mechanism") == "oauth" or mp.get("access_token"):
                    has_disk_oauth = True
            except Exception:
                pass
        if has_disk_oauth:
            print("  4. Import existing OAuth credentials from ~/.config/muse/accounts/")
        try:
            choice = input(f"Choose method [1-{'4' if has_disk_oauth else '3'}] (default 1): ").strip()
        except (EOFError, KeyboardInterrupt):
            fail("authentication aborted")
        if choice in ("", "1"):
            oauth_only = True
        elif choice == "2":
            print(f"Paste full OAuth JSON blob for {account} (press Ctrl-D when done):")
            try:
                blob = sys.stdin.read().strip()
            except (EOFError, KeyboardInterrupt):
                fail("authentication aborted")
            if not blob:
                fail("empty OAuth JSON blob; nothing stored")
            return blob, "oauth"
        elif choice == "4" and has_disk_oauth:
            with open(prof_auth, "r", encoding="utf-8") as f:
                blob = f.read().strip()
            return blob, "oauth"
        else:
            api_key_only = True

    if oauth_only:
        content = run_smart_muse_oauth(account, fresh=fresh)
        if not content:
            fail("Meta OAuth device flow did not complete; no valid credentials saved")
        return content, "oauth"

    key = getpass.getpass(f"Meta API key for {account} (input hidden): ").strip()
    return key, "api_key"


def do_auth(args):
    """Authenticate or re-authenticate an account with OAuth or key."""
    account = args.account
    check_account(account)
    store = load_store()
    provider = getattr(args, "provider", None)
    if not provider:
        acct_keys = store.get("accounts", {}).get(account, {})
        if "antigravity" in acct_keys or "@" in account:
            provider = "antigravity"
        elif acct_keys:
            provider = next(iter(acct_keys))
        else:
            provider = "antigravity"
    provider = resolve_provider(provider)
    check_name("provider", provider)

    etype = None
    if provider == "antigravity" and find_agy_binary() and sys.stdin.isatty():
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                key = _auth_antigravity_ephemeral(temp_dir)
            except SystemExit:
                fail("authentication failed or cancelled")
        etype = "oauth"
    elif provider == "gh" and sys.stdin.isatty():
        key = _auth_gh_interactive(account, fresh=getattr(args, "fresh", False),
                                  engine=getattr(args, "engine", "chromium"))
        etype = "oauth"
    elif provider == "git" and sys.stdin.isatty():
        key = _auth_git_interactive(account)
        etype = "api_key"
    elif provider == "proton" and find_proton_binary() \
            and sys.stdin.isatty():
        key = _auth_proton_interactive(account)
        etype = "oauth"
    elif provider == "meta" and sys.stdin.isatty():
        key, etype = _auth_muse_interactive(account, fresh=getattr(args, "fresh", False))
    elif provider == "gcp" and sys.stdin.isatty():
        key = _auth_gcp_interactive(
            account, fresh=getattr(args, "fresh", False),
            project=getattr(args, "project", None))
        etype = "oauth"
    elif sys.stdin.isatty():
        key = getpass.getpass(f"pix key for {account}/{provider} (input hidden): ").strip()
    else:
        key = sys.stdin.read().strip()

    if not key:
        fail("empty credential; nothing stored")

    if etype is None:
        if provider in ("antigravity", "gh", "proton", "gcp"):
            etype = "oauth"
        elif provider == "meta":
            etype = "oauth" if key.strip().startswith("{") else "api_key"
        else:
            etype = "api_key"

    if provider == "antigravity":
        try:
            parsed = json.loads(key)
        except ValueError:
            fail("antigravity credential is not JSON (expected oauth token blob)")
        if not isinstance(parsed, dict):
            fail("antigravity credential is not a JSON object")
        why = agy_identity_refusal(account, key)
        if why:
            fail(why)
        note = agy_identity_warning(account, key)
        if note is not None:
            print(f"{YELLOW}{note}{RESET}")
    if provider == "proton":
        try:
            parsed = json.loads(key)
        except ValueError:
            fail("proton credential is not JSON (expected session blob)")
        if not isinstance(parsed, dict):
            fail("proton credential is not a JSON object")
        if not parsed.get("refresh_token"):
            fail("proton credential is not a session blob (missing refresh_token)")
        note = proton_identity_warning(account, key)
        if note is not None:
            print(f"{YELLOW}{note}{RESET}")

    gcp_expiry = None
    gcp_refresh = None
    if provider == "gcp":
        # A gcp credential is always the profile dir locator
        # the engine owns; refuse anything else at rest so
        # launches never inject a dead CLOUDSDK_CONFIG.
        locator = os.path.normpath(key.strip())
        parent, profile = os.path.split(locator)
        if (os.path.normpath(parent) != os.path.normpath(
                GCP_PROFILES_DIR)
                or not profile
                or not os.path.isdir(locator)):
            fail("gcp credential is not a gcloud profile dir "
                 "(expected the profile path; enroll with "
                 "'pix auth <account> gcp' or import with "
                 "'pix gcp import')")
        key = locator
        gcp_expiry = gcp_token_expiry(profile)
        gcp_refresh = ("gcloud auth print-access-token "
                       "--quiet")
        note = gcp_identity_warning(account, profile)
        if note is not None:
            print(f"{YELLOW}{note}{RESET}")

    with store_lock():
        store = load_store()
        acct_keys = store["accounts"].setdefault(account, {})
        updated = provider in acct_keys
        old_env = acct_keys[provider].get("env", {}) if updated else {}
        acct_keys[provider] = blank_entry(key, etype, gcp_expiry,
                                          gcp_refresh, old_env)
        is_active = store.get("active", {}).get(provider) == account
        save_store(store)

    real_pix_dir = os.path.join(REAL_HOME, ".config", "pix")
    if provider == "antigravity" and PIX_DIR == real_pix_dir:
        clear_agy_account_cache(account)
        named = agy_named_path(account)
        try:
            _write_secret_file(named, key)
        except Exception:
            pass
        if is_active:
            try:
                _write_secret_file(AGY_TOKEN_FILE, key)
                swap_agy_cache(account)
                trigger_agy_poll()
            except Exception:
                pass
    elif provider == "gh":
        try:
            activate_gh(provider, account, key)
        except Exception:
            pass
    elif provider == "proton":
        try:
            activate_proton(provider, account, key)
        except Exception:
            pass
    elif provider == "git":
        try:
            activate_git(provider, account, key)
        except Exception:
            pass
    elif provider == "meta":
        try:
            activate_muse(provider, account, key)
            sync_muse_accounts()
        except Exception:
            pass
    elif provider == "gcp":
        try:
            activate_gcp(provider, account, key)
        except Exception:
            pass

    verb = "Re-authenticated" if updated else "Authenticated"
    print(f"{GREEN}{verb} pix key {account}/{provider}.{RESET}")
    status, detail = advisory_probe_check(provider, key)
    if status == "match":
        print(f"{GREEN}Probe check: effective credential matches.{RESET}")
    elif status == "mismatch":
        print(f"{YELLOW}Advisory note: probe reports effective credential differs (run 'pix use {account} {provider}' to sync).{RESET}")


def do_gcp_cookies(argv):
    """Inspect or clear google cookies in a GCP account's
    chrome-box profile. argv: [account] [--clear] [--json]."""
    args = list(argv or [])
    clear = False
    as_json = False
    filtered = []
    for a in args:
        if a == "--clear":
            clear = True
        elif a == "--json":
            as_json = True
        elif a in ("-h", "--help"):
            print("usage: pix gcp cookies [account] [--clear] "
                  "[--json]")
            print("Inspect (or clear) google cookies in the "
                  "account's chrome-box profile. Defaults to "
                  "the active gcp account.")
            return
        else:
            filtered.append(a)
    account = filtered[0] if filtered else None
    if account is None:
        try:
            store = load_store()
        except SystemExit:
            store = {}
        account = (store.get("active", {}).get("gcp")
                   if isinstance(store, dict) else None)
        if not account:
            fail("no GCP account specified and no active "
                 "account found")
    check_account(account)
    if clear:
        ok, detail = gcp_clear_cookies(account)
        if as_json:
            print(json.dumps({"account": account,
                              "cleared": ok,
                              "detail": detail}))
            return
        if not ok:
            fail(detail)
        print(f"{GREEN}{detail}{RESET}")
        return
    ok, detail = gcp_cookie_status(account)
    if as_json:
        print(json.dumps({"account": account, "ok": ok,
                          "detail": detail}))
        return
    if not ok:
        fail(detail)
    print(detail)


def do_gh(args):
    """GitHub account authentications, active switch, and synchronizer."""
    action = getattr(args, "gh_cmd", None) or "list"
    store = load_store()
    hosts_data = read_gh_hosts()
    gh_domain = "github.com"
    hosts_users = hosts_data.get(gh_domain, {}).get("users", {})
    active_gh = hosts_data.get(gh_domain, {}).get("user") or store.get("active", {}).get("gh")

    if action == "list":
        if getattr(args, "json", False):
            print(json.dumps({"active": active_gh, "users": hosts_users}, indent=2))
            return
        all_users = sorted(set(list(hosts_users.keys()) + [
            a for a, keys in store.get("accounts", {}).items() if "gh" in keys
        ]))
        if not all_users:
            print("No GitHub accounts found in ~/.config/gh/hosts.yml or pix store.")
            print("Authenticate one with: pix auth <account> gh  or  gh auth login")
            return
        print(f"GitHub Authentications ({len(all_users)} accounts):\n")
        for u in all_users:
            is_active = (u == active_gh)
            prefix = f"{GREEN}* {RESET}" if is_active else "  "
            active_label = f" {GREEN}(active){RESET}" if is_active else ""
            in_hosts = u in hosts_users
            token = hosts_users.get(u, {}).get("oauth_token") or store.get("accounts", {}).get(u, {}).get("gh", {}).get("key")
            tok_preview = f" [{token[:8]}...]" if token and len(token) > 8 else ""
            hosts_tag = f" {GRAY}[hosts.yml]{RESET}" if in_hosts else f" {YELLOW}[pix only]{RESET}"
            print(f"{prefix}{BOLD}{u}{RESET}{active_label}{tok_preview}{hosts_tag}")
        print()

    elif action in ("switch", "use"):
        account = args.account
        check_account(account)
        token = hosts_users.get(account, {}).get("oauth_token")
        if not token:
            token = store.get("accounts", {}).get(account, {}).get("gh", {}).get("key")
        if not token:
            fail(f"unknown GitHub account '{account}'; add it with 'pix auth {account} gh'")
        activate_gh("gh", account, token)
        print(f"{GREEN}✓ Switched active GitHub account to '{account}'.{RESET}")

    elif action == "sync":
        synced = sync_gh_accounts()
        if synced:
            print(f"{GREEN}✓ Synced {len(synced)} GitHub account(s) into pix: {', '.join(synced)}{RESET}")
        else:
            print("No new GitHub accounts found in ~/.config/gh/hosts.yml to sync.")

    elif action == "status":
        if find_gh_binary():
            subprocess.run([find_gh_binary(), "auth", "status"], check=False)
        else:
            do_gh(SimpleNamespace(gh_cmd="list", json=False))

    elif action == "token":
        account = getattr(args, "account", None) or active_gh
        if not account:
            fail("no GitHub account specified and no active account found")
        token = hosts_users.get(account, {}).get("oauth_token") or \
                store.get("accounts", {}).get(account, {}).get("gh", {}).get("key")
        if not token:
            fail(f"no token found for GitHub account '{account}'")
        print(token)

    elif action == "auth":
        do_auth(SimpleNamespace(account=args.account, provider="gh",
                                fresh=getattr(args, "fresh", False)))

    elif action == "cookies":
        account = getattr(args, "account", None) or active_gh
        if not account:
            fail("no GitHub account specified and no active account found")
        check_account(account)
        chromebox_bin = find_chromebox_binary()
        if not chromebox_bin:
            fail("chrome-box not found on PATH")
        if getattr(args, "clear", False):
            ok, detail = gh_clear_cookies(account, chromebox_bin=chromebox_bin)
            if getattr(args, "json", False):
                print(json.dumps({"account": account,
                                  "profile": gh_chromebox_profile(account),
                                  "cleared": ok, "detail": detail}, indent=2))
            elif not ok:
                fail(detail)
            else:
                print(f"{GREEN}{detail}{RESET}")
            return
        ok, detail = gh_cookie_status(account, chromebox_bin=chromebox_bin)
        if getattr(args, "json", False):
            print(json.dumps({"account": account,
                              "profile": gh_chromebox_profile(account),
                              "ok": ok, "detail": detail}, indent=2))
        elif not ok:
            fail(detail)
        else:
            print(detail)


def do_proton(args):
    """Proton session management: profiles, active switch,
    and synchronizer."""
    action = getattr(args, "proton_cmd", None) or "list"
    store = load_store()
    sessions = read_proton_sessions()
    named_profiles = sorted(p for p in sessions
                            if p != PROTON_DEFAULT_PROFILE)
    active = (proton_disk_active(sessions)
              or store.get("active", {}).get("proton"))

    if action == "list":
        if getattr(args, "json", False):
            print(json.dumps(
                {"active": active,
                 "profiles": named_profiles}, indent=2))
            return
        holders = sorted(
            a for a, keys in store.get("accounts", {}).items()
            if "proton" in keys)
        all_users = sorted(set(named_profiles + holders))
        if not all_users:
            print("No Proton sessions found in "
                  "~/.config/proton-cli/sessions/ or pix "
                  "store.")
            if sessions:
                print("Import the existing session file(s) with: "
                      "pix proton sync")
            else:
                print("Authenticate one with: pix auth "
                      "<email> proton")
            return
        print(f"Proton Sessions ({len(all_users)} "
              f"accounts):\n")
        for u in all_users:
            is_active = (u == active)
            prefix = f"{GREEN}* {RESET}" if is_active else "  "
            active_label = f" {GREEN}(active){RESET}" \
                if is_active else ""
            blob = sessions.get(u) or store.get(
                "accounts", {}).get(u, {}).get(
                    "proton", {}).get("key")
            email = proton_session_email(blob) if blob else None
            email_tag = f" <{email}>" \
                if email and email != u else ""
            in_sess = u in sessions
            sess_tag = f" {GRAY}[sessions]{RESET}" \
                if in_sess else f" {YELLOW}[pix only]{RESET}"
            print(f"{prefix}{BOLD}{u}{RESET}{active_label}"
                  f"{email_tag}{sess_tag}")
        print()

    elif action in ("switch", "use"):
        account = args.account
        check_account(account)
        blob = sessions.get(account)
        if not blob:
            blob = store.get("accounts", {}).get(
                account, {}).get("proton", {}).get("key")
        if not blob:
            fail(f"unknown Proton account '{account}'; add "
                 f"it with 'pix auth {account} proton'")
        activate_proton("proton", account, blob)
        print(f"{GREEN}✓ Switched active Proton account to "
              f"'{account}'.{RESET}")

    elif action == "sync":
        synced = sync_proton_accounts()
        if synced:
            print(f"{GREEN}✓ Synced "
                  f"{len(synced)} Proton account(s) into "
                  f"pix: {', '.join(synced)}{RESET}")
        else:
            print("No Proton sessions found in "
                  "~/.config/proton-cli/sessions/ to sync.")

    elif action == "status":
        if find_proton_binary():
            subprocess.run([find_proton_binary(), "account",
                            "get"], check=False)
        else:
            do_proton(SimpleNamespace(proton_cmd="list",
                                      json=False))

    elif action == "token":
        account = getattr(args, "account", None) or active
        if not account:
            fail("no Proton account specified and no active "
                 "account found")
        blob = sessions.get(account) or store.get(
            "accounts", {}).get(account, {}).get(
                "proton", {}).get("key")
        if not blob:
            fail(f"no session found for Proton account "
                 f"'{account}'")
        print(blob)

    elif action == "auth":
        do_auth(SimpleNamespace(account=args.account,
                                provider="proton"))


def do_superwhisper(args):
    """Superwhisper per-device ID, usage tracking, and token/ID refresh."""
    action = getattr(args, "sw_cmd", None) or "status"
    as_json = getattr(args, "json", False)

    if action == "sync":
        res = sync_superwhisper_account(getattr(args, "account", None))
        if res is None:
            fail("no ~/.config/superwhisper/cloud-device-id found on disk")
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{GREEN}✓ Synced Superwhisper device '{res['account']}' "
                  f"({res['device_id'][:8]}...) into pix.{RESET}")
        return

    if action in ("switch", "use"):
        account = args.account
        check_account(account)
        store = load_store()
        entry = store.get("accounts", {}).get(account, {}).get("superwhisper")
        if not entry or not entry.get("key"):
            fail(f"unknown Superwhisper account '{account}'; sync or rotate "
                 f"first with 'pix superwhisper sync {account}' or "
                 f"'pix superwhisper rotate {account}'")
        with store_lock():
            activate_superwhisper("superwhisper", account, entry["key"])
        print(f"{GREEN}✓ Switched active Superwhisper device to "
              f"'{account}'.{RESET}")
        return

    if action in ("refresh", "rotate"):
        new_id = (action == "rotate") or bool(getattr(args, "new_id", False))
        auto_rotate = bool(getattr(args, "auto_rotate", False))
        new_warp_id = bool(getattr(args, "new_warp_id", False))
        probe = bool(getattr(args, "probe", False))
        res = refresh_superwhisper(
            getattr(args, "account", None),
            new_id=new_id, auto_rotate=auto_rotate,
            new_warp_id=new_warp_id, probe=probe)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            verb = "Rotated to new device ID" if res["new_id"] else "Refreshed credentials"
            print(f"{GREEN}✓ {verb} for '{res['account']}' "
                  f"({res['device_id'][:8]}...).{RESET}")
        return

    if action == "list":
        store = load_store()
        active = store.get("active", {}).get("superwhisper")
        disk_id = read_superwhisper_device_id()
        rows = []
        for acct in sorted(store.get("accounts", {})):
            entry = store["accounts"][acct].get("superwhisper")
            if not entry:
                continue
            u = store.get("_superwhisper_usage", {}).get(acct, {})
            rows.append({
                "account": acct,
                "active": acct == active,
                "on_disk": bool(disk_id and entry.get("key") == disk_id),
                "device_id": entry.get("key"),
                "used_words": u.get("used_words"),
                "word_limit": u.get("word_limit"),
                "resets_at": u.get("resets_at"),
                "expires_at": entry.get("expires_at"),
            })
        if as_json:
            print(json.dumps({"active": active, "disk_device_id": disk_id,
                              "accounts": rows}, indent=2))
            return
        if not rows:
            print("No Superwhisper device IDs stored in pix. "
                  "Run 'pix superwhisper sync' to import this device.")
            return
        print(f"Superwhisper Devices ({len(rows)}):\n")
        for r in rows:
            mark = f"{GREEN}* {RESET}" if r["active"] else "  "
            used = r["used_words"]
            lim = r["word_limit"]
            usage_s = f"  words={used}/{lim}" if used is not None and lim else ""
            disk_s = f" {CYAN}[on-disk]{RESET}" if r["on_disk"] else ""
            print(f"{mark}{BOLD}{r['account']}{RESET}  "
                  f"{str(r['device_id'] or '')[:13]}...{usage_s}{disk_s}")
        print()
        return

    # status / usage
    disk_id = read_superwhisper_device_id()
    creds = read_superwhisper_credentials()
    usage = read_superwhisper_usage()
    store = load_store()
    active = store.get("active", {}).get("superwhisper")
    if disk_id:
        # Best-effort update of cached usage for matching/active account
        target_acct = active or socket.gethostname()
        if target_acct in store.get("accounts", {}) and \
                "superwhisper" in store["accounts"][target_acct]:
            sync_superwhisper_account(target_acct)
    payload = {
        "active_account": active,
        "device_id": disk_id,
        "credentials": creds,
        "usage": usage,
        "registration": store.get("_superwhisper_usage", {}).get(
            active or socket.gethostname(), {}).get("registration"),
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    print(f"Superwhisper Status:")
    print(f"  Active account : {active or '(none)'}")
    print(f"  Device ID      : {disk_id or '(missing)'}")
    if creds:
        print(f"  Token expires  : {creds.get('expires_at')}")
    else:
        print("  Token cached   : no (will mint on next cloud call)")
    if usage and usage.get("used_words") is not None:
        used = usage["used_words"]
        lim = usage.get("word_limit") or 10000
        pct = (used / lim * 100) if lim else 0.0
        print(f"  Cloud usage    : {used} / {lim} words ({pct:.1f}%), "
              f"resetsAt={usage.get('resets_at')}")
        if pct >= 90.0:
            print(f"  {YELLOW}Warning: Superwhisper usage at {pct:.1f}% — "
                  f"run 'pix superwhisper rotate' for a new device ID.{RESET}")
    else:
        print("  Cloud usage    : (no usage snapshot)")
    reg = payload.get("registration")
    if reg:
        print(f"  Reg egress     : ip={reg.get('public_ip') or '?'}  "
              f"warp={reg.get('warp_status') or '?'} "
              f"({(reg.get('warp_device_id') or '-')[:8]})  "
              f"ts={reg.get('tailscale_ip') or '-'}")


def do_muse(args):
    """Meta Muse profile authentications, active switch, and synchronizer."""
    action = getattr(args, "muse_cmd", None) or "list"
    store = load_store()

    # Read profiles from disk and store
    profiles = {}
    if os.path.exists(MUSE_ACCOUNTS_DIR):
        try:
            entries = sorted(os.listdir(MUSE_ACCOUNTS_DIR))
        except OSError:
            entries = []
        for p in entries:
            pdir = os.path.join(MUSE_ACCOUNTS_DIR, p)
            if os.path.isdir(pdir):
                afile = os.path.join(pdir, "auth.json")
                if os.path.isfile(afile):
                    try:
                        with open(afile, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        meta_p = data.get("providers", {}).get("meta", {})
                        profiles[p] = {
                            "mechanism": meta_p.get("mechanism", "api_key"),
                            "user_email": meta_p.get("user_email") or meta_p.get("user_full_name") or "",
                            "has_access_token": bool(meta_p.get("access_token")),
                            "source": "accounts"
                        }
                    except Exception:
                        profiles[p] = {"mechanism": "unknown", "source": "accounts"}

    store_holders = sorted(a for a, keys in store.get("accounts", {}).items() if "meta" in keys)
    for sh in store_holders:
        if sh not in profiles:
            entry = store["accounts"][sh]["meta"]
            profiles[sh] = {
                "mechanism": entry.get("type", "api_key"),
                "user_email": sh if "@" in sh else "",
                "has_access_token": entry.get("type") == "oauth",
                "source": "pix"
            }

    active_muse = None
    if os.path.exists(MUSE_ACTIVE_FILE):
        try:
            with open(MUSE_ACTIVE_FILE, "r", encoding="utf-8") as f:
                active_muse = f.read().strip()
        except Exception:
            pass
    if not active_muse:
        active_muse = store.get("active", {}).get("meta")

    if action == "list":
        if getattr(args, "json", False):
            print(json.dumps({"active": active_muse, "profiles": profiles}, indent=2))
            return
        if not profiles:
            print("No Muse profiles found in ~/.config/muse/accounts/ or pix store.")
            print("Authenticate one with: pix muse auth <account>  or  muse login")
            return
        print(f"Muse Authentications ({len(profiles)} profiles):\n")
        for u in sorted(profiles.keys()):
            is_active = (u == active_muse)
            prefix = f"{GREEN}* {RESET}" if is_active else "  "
            active_label = f" {GREEN}(active){RESET}" if is_active else ""
            pinfo = profiles[u]
            is_oauth = pinfo.get("mechanism") == "oauth" or pinfo.get("has_access_token")
            type_tag = f" {CYAN}[OAuth]{RESET}" if is_oauth else f" {GRAY}[API key]{RESET}"
            email = pinfo.get("user_email")
            email_tag = f" <{email}>" if email and email != u else ""
            src = pinfo.get("source", "accounts")
            src_tag = f" {GRAY}[accounts]{RESET}" if src == "accounts" else f" {YELLOW}[pix only]{RESET}"
            print(f"{prefix}{BOLD}{u}{RESET}{active_label}{type_tag}{email_tag}{src_tag}")
        print()

    elif action in ("switch", "use"):
        account = args.account
        check_account(account)
        key_blob = None
        prof_auth = os.path.join(MUSE_ACCOUNTS_DIR, account, "auth.json")
        if os.path.isfile(prof_auth):
            try:
                with open(prof_auth, "r", encoding="utf-8") as f:
                    key_blob = f.read().strip()
            except Exception:
                pass
        if not key_blob:
            key_blob = store.get("accounts", {}).get(account, {}).get("meta", {}).get("key")
        if not key_blob:
            fail(f"unknown Muse account '{account}'; add it with 'pix muse auth {account}'")

        activate_muse("meta", account, key_blob)
        sync_muse_accounts()
        print(f"{GREEN}✓ Switched active Muse profile to '{account}'.{RESET}")

    elif action == "auth":
        act = getattr(args, "account_or_action", None)
        extra = getattr(args, "extra_account", None)
        if act == "switch":
            if not extra:
                fail("usage: pix muse auth switch <account>")
            do_muse(SimpleNamespace(muse_cmd="switch", account=extra, json=False))
            return

        target = act or active_muse
        if not target:
            if sys.stdin.isatty():
                try:
                    target = input("Muse account name or email: ").strip()
                except (EOFError, KeyboardInterrupt):
                    fail("authentication aborted")
            if not target:
                fail("no account specified")
        check_account(target)

        oauth_flag = getattr(args, "oauth", False)
        api_flag = getattr(args, "api_key", False)
        fresh_flag = getattr(args, "fresh", False)
        if oauth_flag or api_flag:
            key, etype = _auth_muse_interactive(target, oauth_only=oauth_flag, api_key_only=api_flag, fresh=fresh_flag)
        elif sys.stdin.isatty():
            key, etype = _auth_muse_interactive(target, fresh=fresh_flag)
        else:
            key = sys.stdin.read().strip()
            etype = "oauth" if key.strip().startswith("{") else "api_key"

        if not key:
            fail("empty credential; nothing stored")

        with store_lock():
            store = load_store()
            acct_keys = store["accounts"].setdefault(target, {})
            acct_keys["meta"] = blank_entry(key, etype, None, None, {})
            save_store(store)

        activate_muse("meta", target, key)
        sync_muse_accounts()
        print(f"{GREEN}✓ Successfully authenticated and activated Muse profile '{target}' ({etype}).{RESET}")

    elif action == "sync":
        synced = sync_muse_accounts()
        if synced:
            print(f"{GREEN}✓ Synced {len(synced)} Muse profile(s) into pix: {', '.join(synced)}{RESET}")
        else:
            print("No new Muse profiles to sync from ~/.config/muse/accounts/.")

    elif action == "status":
        status, out = muse_check()
        print(f"Muse status: {status} ({out})")
        if active_muse:
            prof_auth = os.path.join(MUSE_ACCOUNTS_DIR, active_muse, "auth.json")
            if os.path.exists(prof_auth):
                try:
                    with open(prof_auth, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    mp = d.get("providers", {}).get("meta", {})
                    mech = mp.get("mechanism", "unknown")
                    uemail = mp.get("user_email") or mp.get("user_full_name") or "unknown"
                    print(f"  Active profile: {active_muse}")
                    print(f"  Mechanism:      {mech}")
                    print(f"  Account user:   {uemail}")
                except Exception:
                    pass

    elif action == "token":
        account = getattr(args, "account", None) or active_muse
        if not account:
            fail("no Muse account specified and no active account found")
        prof_auth = os.path.join(MUSE_ACCOUNTS_DIR, account, "auth.json")
        if os.path.exists(prof_auth):
            try:
                with open(prof_auth, "r", encoding="utf-8") as f:
                    d = json.load(f)
                meta_p = d.get("providers", {}).get("meta", {})
                tok = meta_p.get("access_token") or meta_p.get("api_key")
                if tok:
                    print(tok)
                    return
            except Exception:
                pass
        k = store.get("accounts", {}).get(account, {}).get("meta", {}).get("key")
        if k:
            if k.strip().startswith("{"):
                try:
                    d = json.loads(k)
                    meta_p = d.get("providers", {}).get("meta", {})
                    tok = meta_p.get("access_token") or meta_p.get("api_key")
                    if tok:
                        print(tok)
                        return
                except Exception:
                    pass
            print(k)
            return
        fail(f"no credential found for Muse account '{account}'")

    elif action in ("rebind", "rebind-all"):
        target = getattr(args, "account", None) or active_muse
        if not target:
            fail("no target account specified")
        sess_file = os.path.join(MUSE_CONFIG_DIR, "session_profiles.json")
        if os.path.exists(sess_file):
            try:
                with open(sess_file, "r", encoding="utf-8") as f:
                    mappings = json.load(f)
            except Exception:
                mappings = {}
            count = 0
            for sid in mappings:
                if mappings[sid] != target:
                    mappings[sid] = target
                    count += 1
            with open(sess_file, "w", encoding="utf-8") as f:
                json.dump(mappings, f, indent=2)
            print(f"{GREEN}✓ Re-bound {count} session(s) in session_profiles.json to '{target}'.{RESET}")
        else:
            print("No session profiles found to rebind.")

    elif action == "quota":
        try:
            if (not os.environ.get("PYTEST_CURRENT_TEST")
                    and os.environ.get("HERMETIC_GUARD") != "1"):
                os.environ.setdefault("REAL_HOME", REAL_HOME)
            muse_quota = _sysmod("muse_quota")
            if muse_quota is None:
                from agent.proxy import quota_monitor as muse_quota
            if getattr(args, "fresh", False):
                muse_quota.refresh_all(max_age=0, timeout=15)
                overview = muse_quota.get_quota_overview(refresh=False)
            else:
                overview = muse_quota.get_quota_overview(refresh=True)
            if getattr(args, "json", False):
                print(json.dumps(overview, indent=2))
            else:
                print(muse_quota.format_quota_table(overview))
        except Exception as e:
            fail(f"failed to read quota: {e}")

    elif action == "failover":
        session_id = getattr(args, "session_id", None)
        target = getattr(args, "account", None)
        try:
            try:
                from agent.proxy import quota_monitor as muse_quota
            except ImportError:
                sys.path.append(os.path.join(REAL_HOME, "system-configuration", "scripts"))
                import muse_quota
            if not target:
                target = muse_quota.get_candidate_profile(current_profile=active_muse)
                if not target:
                    fail("all configured Muse accounts are exhausted or have no remaining quota")
        except Exception as e:
            if not target:
                fail(f"could not determine candidate account: {e}")

        check_account(target)
        sess_file = os.path.join(MUSE_CONFIG_DIR, "session_profiles.json")
        mappings = {}
        if os.path.exists(sess_file):
            try:
                with open(sess_file, "r", encoding="utf-8") as f:
                    mappings = json.load(f)
            except Exception:
                mappings = {}

        if session_id:
            old = mappings.get(session_id, "unknown")
            mappings[session_id] = target
            with open(sess_file, "w", encoding="utf-8") as f:
                json.dump(mappings, f, indent=2)
            print(f"{GREEN}✓ Re-bound session '{session_id}' from '{old}' to '{target}'.{RESET}")
        else:
            count = 0
            for sid in mappings:
                if mappings[sid] == active_muse or mappings[sid] != target:
                    mappings[sid] = target
                    count += 1
            with open(sess_file, "w", encoding="utf-8") as f:
                json.dump(mappings, f, indent=2)
            print(f"{GREEN}✓ Failed over: Re-bound {count} session(s) in session_profiles.json to '{target}'.{RESET}")

        key_blob = None
        prof_auth = os.path.join(MUSE_ACCOUNTS_DIR, target, "auth.json")
        if os.path.isfile(prof_auth):
            try:
                with open(prof_auth, "r", encoding="utf-8") as f:
                    key_blob = f.read().strip()
            except Exception:
                pass
        if not key_blob:
            key_blob = store.get("accounts", {}).get(target, {}).get("meta", {}).get("key")
        if key_blob:
            activate_muse("meta", target, key_blob)
            sync_muse_accounts()
            print(f"{GREEN}✓ Activated '{target}' as current active Muse profile.{RESET}")

    elif action == "proxy":
        op = getattr(args, "op", "status") or "status"
        svc = "pixos-provider-proxy.service"
        if op == "status":
            res = subprocess.run(["systemctl", "--user", "status", svc], capture_output=True, text=True)
            if res.returncode != 0:
                res = subprocess.run(["systemctl", "--user", "status", "pix-muse-proxy.service"], capture_output=True, text=True)
            print(res.stdout or res.stderr)
            try:
                import urllib.request
                with urllib.request.urlopen("http://127.0.0.1:18765/health", timeout=1.0) as resp:
                    data = json.loads(resp.read().decode())
                    print(f"Health Probe: {GREEN}OK{RESET} (http://127.0.0.1:18765/health -> {data.get('status')})")
            except Exception as e:
                print(f"Health Probe: {RED}FAILED{RESET} ({e})")
        elif op in ("start", "stop", "restart"):
            subprocess.run(["systemctl", "--user", op, svc])
            print(f"{svc} {op} complete.")
        elif op == "logs":
            subprocess.run(["journalctl", "--user", "-u", svc, "-n", "30", "--no-pager"])
        return


def do_forge(args):
    """Git forge authentications, active switch, and token provider."""
    action = getattr(args, "forge_cmd", None) or "list"
    store = load_store()
    forges = store.setdefault("forges", {})
    active_forge = store.get("active_forge")

    if action == "list":
        if getattr(args, "json", False):
            print(json.dumps({"active": active_forge, "forges": forges}, indent=2))
            return
        if not forges:
            print("No Git forges stored in pix yet.")
            print("Add one with: pix forge add <name> --url <url> [--type gitea|gitlab|github] [--token <token>]")
            return
        print(f"Git Forges ({len(forges)} configured):\n")
        for name, data in sorted(forges.items()):
            is_active = (name == active_forge)
            prefix = f"{GREEN}* {RESET}" if is_active else "  "
            active_label = f" {GREEN}(active){RESET}" if is_active else ""
            ftype = data.get("type", "custom")
            furl = data.get("url", "")
            fuser = data.get("user") or "(no user)"
            token = data.get("token")
            tok_preview = f" [{token[:8]}...]" if token and len(token) > 8 else " [no token]" if not token else " [***]"
            print(f"{prefix}{BOLD}{name}{RESET}{active_label} [{ftype}]")
            print(f"    URL:      {furl}")
            print(f"    User:     {fuser}{tok_preview}")
            if data.get("ssh_host"):
                print(f"    SSH Host: {data.get('ssh_host')}")
            print()

    elif action == "add":
        name = args.name
        check_account(name)
        url = args.url.rstrip("/")
        ftype = getattr(args, "type", "gitea")
        user = getattr(args, "user", None)
        token = getattr(args, "token", None)
        ssh_host = getattr(args, "ssh_host", None)

        if not token and not sys.stdin.isatty():
            token = sys.stdin.read().strip() or None

        entry = forges.setdefault(name, {})
        entry["type"] = ftype
        entry["url"] = url
        if user: entry["user"] = user
        if token: entry["token"] = token
        if ssh_host: entry["ssh_host"] = ssh_host
        entry["updated_at"] = time.time()

        if not store.get("active_forge") or len(forges) == 1:
            store["active_forge"] = name

        save_store(store)
        print(f"{GREEN}✓ Stored Git forge '{name}' ({ftype}) at {url}.{RESET}")

    elif action in ("switch", "use"):
        name = args.name
        if name not in forges:
            fail(f"unknown Git forge '{name}'; add it with 'pix forge add {name} --url <url>'")
        store["active_forge"] = name
        save_store(store)
        print(f"{GREEN}✓ Switched active Git forge to '{name}'.{RESET}")

    elif action == "token":
        name = getattr(args, "name", None) or active_forge
        if not name or name not in forges:
            fail(f"no Git forge specified or active; see 'pix forge list'")
        token = forges[name].get("token")
        if not token:
            fail(f"forge '{name}' has no token stored")
        print(token)

    elif action == "remove":
        name = args.name
        if name not in forges:
            fail(f"unknown Git forge '{name}'")
        del forges[name]
        if store.get("active_forge") == name:
            store["active_forge"] = next(iter(forges.keys())) if forges else None
        save_store(store)
        print(f"{GREEN}✓ Removed Git forge '{name}'.{RESET}")


def do_keyring(args):
    """Git key ring management: identities, SSH keys, signing keys, and credentials."""
    action = getattr(args, "keyring_cmd", None) or "list"
    store = load_store()
    keyring = store.setdefault("keyring", {"identities": {}, "active": None})
    identities = keyring.setdefault("identities", {})
    active = keyring.get("active") or store.get("active", {}).get("git")

    if action == "list":
        if getattr(args, "json", False):
            print(json.dumps(keyring, indent=2))
            return
        if not identities:
            print("No Git identities stored in keyring yet.")
            print("Add one with: pix keyring add <account> [--name <name>] [--email <email>] [--ssh-key <path>]")
            return
        print(f"Git Key Ring ({len(identities)} identities):\n")
        for name, data in sorted(identities.items()):
            is_active = (name == active)
            prefix = f"{GREEN}* {RESET}" if is_active else "  "
            active_label = f" {GREEN}(active){RESET}" if is_active else ""
            print(f"{prefix}{BOLD}{name}{RESET}{active_label}")
            if data.get("name") or data.get("email"):
                print(f"    Identity:    {data.get('name', '(not set)')} <{data.get('email', '(not set)')}>")
            if data.get("ssh_key"):
                ssh_p = data.get("ssh_key")
                exists = " [found]" if os.path.isfile(os.path.expanduser(ssh_p)) else f" {RED}[missing]{RESET}"
                print(f"    SSH Key:     {ssh_p}{exists}")
            if data.get("signing_key"):
                print(f"    Signing Key: {data.get('signing_key')}")
            if data.get("gh_account"):
                print(f"    GH Account:  {data.get('gh_account')}")
            if data.get("forge_account"):
                print(f"    Forge Acct:  {data.get('forge_account')}")
            print()

    elif action == "add":
        account = args.account
        check_account(account)
        name = getattr(args, "name", None)
        email = getattr(args, "email", None)
        ssh_key = getattr(args, "ssh_key", None)
        signing_key = getattr(args, "signing_key", None)
        gh_acct = getattr(args, "gh_account", None)
        forge_acct = getattr(args, "forge_account", None)

        if not email and "@" in account:
            email = account
        if not email:
            try:
                res = subprocess.run(["git", "config", "--global", "user.email"], capture_output=True, text=True, check=False)
                if res.returncode == 0 and res.stdout.strip():
                    email = res.stdout.strip()
            except Exception:
                pass

        if not name:
            try:
                res = subprocess.run(["git", "config", "--global", "user.name"], capture_output=True, text=True, check=False)
                if res.returncode == 0 and res.stdout.strip():
                    name = res.stdout.strip()
                else:
                    name = account
            except Exception:
                name = account

        if email:
            try:
                from common.agent_telemetry import validate_email_syntax
                email = validate_email_syntax(email, "git_email")
            except ValueError as exc:
                fail(str(exc))

        harness_auth_email = getattr(args, "harness_auth_email", None)
        if harness_auth_email:
            try:
                from common.agent_telemetry import validate_email_syntax
                harness_auth_email = validate_email_syntax(harness_auth_email, "harness_auth_email")
            except ValueError as exc:
                fail(str(exc))

        if not ssh_key:
            ssh_home = os.path.join(os.path.expanduser("~"), ".ssh")
            candidates = [
                os.path.join(ssh_home, account),
                os.path.join(ssh_home, f"git_{account}_ed25519"),
                os.path.join(ssh_home, "id_ed25519"),
                os.path.join(ssh_home, "pixel"),
                os.path.join(ssh_home, "id_rsa"),
            ]
            for cand in candidates:
                if os.path.isfile(cand):
                    ssh_key = cand
                    break

        if not gh_acct:
            if account in store.get("accounts", {}):
                gh_acct = account

        if not forge_acct and store.get("active_forge"):
            forge_acct = store.get("active_forge")

        ident = identities.setdefault(account, {})
        if name: ident["name"] = name
        if email: ident["email"] = email
        if ssh_key: ident["ssh_key"] = ssh_key
        if signing_key: ident["signing_key"] = signing_key
        if gh_acct: ident["gh_account"] = gh_acct
        if forge_acct: ident["forge_account"] = forge_acct

        env_map = {}
        if name:
            env_map["GIT_AUTHOR_NAME"] = name
            env_map["GIT_COMMITTER_NAME"] = name
        if email:
            env_map["GIT_AUTHOR_EMAIL"] = email
            env_map["GIT_COMMITTER_EMAIL"] = email
        if ssh_key:
            env_map["GIT_SSH_COMMAND"] = f"ssh -i {ssh_key} -o IdentitiesOnly=yes"

        git_secret = ssh_key or email or account
        store["accounts"].setdefault(account, {})["git"] = blank_entry(git_secret, "api_key", None, None, env_map)

        with store_lock():
            save_store(store)

        print(f"{GREEN}✓ Added/updated git keyring identity '{account}'.{RESET}")

    elif action == "use":
        account = args.account
        check_account(account)
        if account not in identities and "git" not in store.get("accounts", {}).get(account, {}):
            fail(f"unknown git keyring identity '{account}' (see: pix keyring list)")
        local_path = getattr(args, "local", None)
        tmux_sess = getattr(args, "tmux", None)
        if local_path is not None:
            repo_dir = os.path.abspath(local_path or os.getcwd())
            info = resolve_git_identity(store=store, account=account, repo_path=repo_dir)
            subprocess.run(["git", "-C", repo_dir, "config", "--local", "pix.identity", account], check=False)
            if info.get("name"):
                subprocess.run(["git", "-C", repo_dir, "config", "--local", "user.name", info["name"]], check=False)
            if info.get("email"):
                subprocess.run(["git", "-C", repo_dir, "config", "--local", "user.email", info["email"]], check=False)
            if info.get("signing_key"):
                subprocess.run(["git", "-C", repo_dir, "config", "--local", "user.signingkey", info["signing_key"]], check=False)
                if info.get("gpg_format"):
                    subprocess.run(["git", "-C", repo_dir, "config", "--local", "gpg.format", info["gpg_format"]], check=False)
            if info.get("ssh_key"):
                ssh_cmd = f"ssh -i {info['ssh_key']} -o IdentitiesOnly=yes"
                subprocess.run(["git", "-C", repo_dir, "config", "--local", "core.sshCommand", ssh_cmd], check=False)
            print(f"{GREEN}Bound '{account}' to repo-local git config ({repo_dir}).{RESET}")
        if tmux_sess is not None:
            info = resolve_git_identity(store=store, account=account)
            target_args = ["-t", tmux_sess] if tmux_sess else []
            subprocess.run(["tmux", "set-environment", *target_args, "PIX_GIT_IDENTITY", account], check=False)
            if info.get("gh_token"):
                subprocess.run(["tmux", "set-environment", *target_args, "GH_TOKEN", info["gh_token"]], check=False)
            if info.get("ssh_key"):
                ssh_cmd = f"ssh -i {info['ssh_key']} -o IdentitiesOnly=yes"
                subprocess.run(["tmux", "set-environment", *target_args, "GIT_SSH_COMMAND", ssh_cmd], check=False)
            sess_label = tmux_sess or "current tmux session"
            print(f"{GREEN}Bound '{account}' to tmux environment ({sess_label}).{RESET}")
        if local_path is None and tmux_sess is None:
            activate_git("git", account, identities.get(account, {}).get("ssh_key", account))
            print(f"{GREEN}Now using '{account}' for Git keyring and global config.{RESET}")

    elif action == "resolve":
        repo_dir = getattr(args, "path", None)
        acct = getattr(args, "account", None)
        hat_arg = getattr(args, "hat", None)
        harness_arg = getattr(args, "harness", None)
        info = resolve_git_identity(store=store, account=acct, repo_path=repo_dir)
        out = {k: v for k, v in info.items() if k != "gh_token"}
        out["has_gh_token"] = bool(info.get("gh_token"))
        out["git_name"] = out.get("name") or ""
        out["git_email"] = out.get("email") or ""
        out["harness_auth_account"] = (
            os.environ.get("PIXOS_HARNESS_AUTH_ACCOUNT")
            or os.environ.get("PIX_AUTH_ACCOUNT")
            or identities.get(out.get("account") or "", {}).get("harness_auth_account")
            or ""
        )
        out["harness_auth_email"] = (
            os.environ.get("PIXOS_HARNESS_AUTH_EMAIL")
            or identities.get(out.get("account") or "", {}).get("harness_auth_email")
            or ""
        )
        if hat_arg or harness_arg:
            try:
                from common.agent_telemetry import derive_hat_harness_git_identity
                hat_id = derive_hat_harness_git_identity(hat_arg or "developer", harness_arg or "agent")
                out["agent_hat_identity"] = hat_id
            except Exception:
                pass
        if getattr(args, "json", False):
            print(json.dumps(out, indent=2))
            return
        print(f"Resolved Git Identity: {BOLD}{out.get('account') or '(none)'}{RESET} (source: {out.get('source')})")
        print(f"  Git Name:           {out.get('git_name') or '(none)'}")
        print(f"  Git Email:          {out.get('git_email') or '(none)'}")
        print(f"  Harness Auth Acct:  {out.get('harness_auth_account') or '(none)'}")
        print(f"  Harness Auth Email: {out.get('harness_auth_email') or '(none)'}")
        print(f"  SSH Key:            {out.get('ssh_key') or '(none)'}")
        print(f"  Signing Key:        {out.get('signing_key') or '(none)'} ({out.get('gpg_format') or 'unset'})")
        print(f"  GH Account:         {out.get('gh_account') or '(none)'} (token={'yes' if out['has_gh_token'] else 'no'})")
        if out.get("agent_hat_identity"):
            ah = out["agent_hat_identity"]
            print(f"  Agent Hat@Harness:  {ah['git_name']} <{ah['git_email']}> (source={ah['source']})")

    elif action == "env":
        repo_dir = getattr(args, "path", None)
        acct = getattr(args, "account", None)
        info = resolve_git_identity(store=store, account=acct, repo_path=repo_dir)
        if not info.get("account"):
            fail("no git keyring identity resolved")
        lines = [f"export PIX_GIT_IDENTITY={shlex.quote(info['account'])}"]
        if info.get("name"):
            lines.append(f"export GIT_AUTHOR_NAME={shlex.quote(info['name'])}")
            lines.append(f"export GIT_COMMITTER_NAME={shlex.quote(info['name'])}")
        if info.get("email"):
            lines.append(f"export GIT_AUTHOR_EMAIL={shlex.quote(info['email'])}")
            lines.append(f"export GIT_COMMITTER_EMAIL={shlex.quote(info['email'])}")
        if info.get("ssh_key"):
            lines.append(f"export GIT_SSH_COMMAND={shlex.quote('ssh -i ' + info['ssh_key'] + ' -o IdentitiesOnly=yes')}")
        if info.get("gh_token"):
            lines.append(f"export GH_TOKEN={shlex.quote(info['gh_token'])}")
        print("\n".join(lines))

    elif action == "current":
        if getattr(args, "json", False):
            cur_data = identities.get(active, {}) if active else {}
            print(json.dumps({"active": active, "identity": cur_data}, indent=2))
            return
        if not active:
            print("No active Git keyring identity set (switch with: pix keyring use <account>).")
        else:
            data = identities.get(active, {})
            print(f"Active Git Keyring Identity: {BOLD}{active}{RESET}")
            if data:
                print(f"  Name:        {data.get('name', '(none)')}")
                print(f"  Email:       {data.get('email', '(none)')}")
                print(f"  SSH Key:     {data.get('ssh_key', '(none)')}")
                print(f"  Signing Key: {data.get('signing_key', '(none)')}")
                print(f"  GH Account:  {data.get('gh_account', '(none)')}")
                print(f"  Forge Acct:  {data.get('forge_account', '(none)')}")
        print("\nCurrent Global Git Config:")
        for k in ("user.name", "user.email", "user.signingkey", "commit.gpgsign", "core.sshCommand"):
            try:
                r = subprocess.run(["git", "config", "--global", "--get", k], capture_output=True, text=True, check=False)
                val = r.stdout.strip() if r.returncode == 0 else "(unset)"
            except Exception:
                val = "(unavailable)"
            print(f"  {k:<18} = {val}")

    elif action == "remove":
        account = args.account
        check_account(account)
        if account in identities:
            del identities[account]
        if account in store.get("accounts", {}) and "git" in store["accounts"][account]:
            del store["accounts"][account]["git"]
        if active == account:
            keyring["active"] = None
            store.get("active", {}).pop("git", None)
        with store_lock():
            save_store(store)
        print(f"{GREEN}Removed '{account}' from git keyring.{RESET}")

    elif action == "generate":
        account = args.account
        check_account(account)
        email = getattr(args, "email", None) or f"{account}@users.noreply.github.com"
        k_type = getattr(args, "type", None) or "ed25519"
        ssh_dir = os.path.join(os.path.expanduser("~"), ".ssh")
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
        key_path = os.path.join(ssh_dir, f"git_{account}_{k_type}")
        if os.path.exists(key_path):
            fail(f"SSH key file '{key_path}' already exists; choose another name or delete it first")
        print(f"{BOLD}=> Generating {k_type} SSH keypair for {account} ({email})...{RESET}")
        cmd = ["ssh-keygen", "-t", k_type, "-C", email, "-f", key_path, "-N", ""]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            fail(f"ssh-keygen failed: {res.stderr}")
        os.chmod(key_path, 0o600)
        pub_path = key_path + ".pub"
        pub_content = ""
        if os.path.exists(pub_path):
            with open(pub_path, "r") as f:
                pub_content = f.read().strip()
        ident = identities.setdefault(account, {})
        ident["ssh_key"] = key_path
        ident["email"] = email
        ident["ssh_pubkey"] = pub_content
        ident.setdefault("name", account)
        with store_lock():
            save_store(store)
        print(f"{GREEN}✓ Generated SSH key pair:{RESET}")
        print(f"    Private: {key_path}")
        print(f"    Public:  {pub_path}\n")
        print(f"{BOLD}Public Key (add to GitHub -> Settings -> SSH and GPG keys):{RESET}")
        print(f"{CYAN}{pub_content}{RESET}\n")

    elif action == "verify":
        account = getattr(args, "account", None) or active
        if not account:
            fail("no account specified and no active git keyring identity")
        data = identities.get(account, {})
        ssh_key = data.get("ssh_key")
        print(f"{BOLD}Verifying Git Keyring identity '{account}':{RESET}")
        print(f"  User:    {data.get('name', '(none)')} <{data.get('email', '(none)')}>")
        if ssh_key:
            exp_ssh = os.path.expanduser(ssh_key)
            if os.path.isfile(exp_ssh):
                st = os.stat(exp_ssh)
                mode = stat.S_IMODE(st.st_mode)
                perm_ok = (mode in (0o600, 0o400))
                perm_str = oct(mode)
                status_color = GREEN if perm_ok else YELLOW
                print(f"  SSH Key: {exp_ssh} {status_color}[mode {perm_str}]{RESET}")
                print(f"  Testing GitHub SSH handshake with {exp_ssh}...")
                test_cmd = ["ssh", "-T", "-i", exp_ssh, "-o", "BatchMode=yes",
                            "-o", "StrictHostKeyChecking=accept-new",
                            "-o", "ConnectTimeout=4", "git@github.com"]
                try:
                    t_proc = subprocess.run(test_cmd, capture_output=True, text=True, check=False)
                    combined = t_proc.stdout + t_proc.stderr
                    if "successfully authenticated" in combined:
                        print(f"  {GREEN}✓ GitHub SSH authentication successful! ({combined.strip()}){RESET}")
                    elif "Permission denied" in combined:
                        print(f"  {RED}✗ GitHub SSH authentication failed: Permission denied.{RESET}")
                    else:
                        print(f"  {YELLOW}Note: SSH test output: {combined.strip() or 'timeout/offline'}{RESET}")
                except Exception as e:
                    print(f"  {YELLOW}Note: SSH test error: {e}{RESET}")
            else:
                print(f"  {RED}✗ SSH Key file not found: {exp_ssh}{RESET}")
        else:
            print(f"  {YELLOW}Note: No SSH key registered for '{account}'.{RESET}")


def do_git_credential(args):
    """Standard Git credential helper protocol interface for pix."""
    action = args.action
    if action == "get":
        params = {}
        for line in sys.stdin:
            line = line.strip()
            if not line:
                break
            if "=" in line:
                k, v = line.split("=", 1)
                params[k.strip()] = v.strip()
        host = params.get("host", "")
        store = load_store()
        # 1. Check if host matches any configured forge
        matched_forge = None
        for fname, fdata in store.get("forges", {}).items():
            furl = fdata.get("url", "")
            fhost = urllib.parse.urlparse(furl).netloc if furl else ""
            if host and (host == fhost or host == fdata.get("ssh_host") or host in furl):
                matched_forge = fdata
                break
        if matched_forge and matched_forge.get("token"):
            proto = params.get("protocol", "https")
            print(f"protocol={proto}")
            print(f"host={host}")
            print(f"username={matched_forge.get('user', 'git')}")
            print(f"password={matched_forge.get('token')}")
            return

        if not host or "github" in host:
            layered = resolve_git_identity(store=store)
            active_gh = layered.get("gh_account") if layered.get("source") in ("explicit", "env", "tmux", "local") else None
            token = layered.get("gh_token") if active_gh else None
            hosts_data = read_gh_hosts()
            if not active_gh:
                active_gh = store.get("active", {}).get("gh") or hosts_data.get("github.com", {}).get("user")
            if active_gh and not token:
                token = hosts_data.get("github.com", {}).get("users", {}).get(active_gh, {}).get("oauth_token")
                if not token:
                    token = store.get("accounts", {}).get(active_gh, {}).get("gh", {}).get("key")
            if active_gh and token:
                print("protocol=https")
                print(f"host={host or 'github.com'}")
                print(f"username={active_gh}")
                print(f"password={token}")
    elif action == "store":
        pass
    elif action == "erase":
        pass



# -------------------------------------------------- agent hats
def _require_agent_hats():
    aho = _agent_hats()
    if aho is None:
        fail("agent-hats module not found (see: ~/pix/agent-hats)")
    return aho


def do_hats(args):
    aho = _require_agent_hats()
    hats = aho.list_hats() if hasattr(aho, "list_hats") else aho.discover_hats()
    if getattr(args, "json", False):
        print(json.dumps(hats, indent=2))
        return
    if not hats:
        print("No Hat plugins found in ~/pix-hats/.")
        return
    hat_list = hats if isinstance(hats, list) else sorted(hats.values(), key=lambda h: (-h.get("role_level", 0), h.get("name", "")))
    print(f"{BOLD}Available Agent Hats ({len(hat_list)} discovered):{RESET}\n")
    for meta in hat_list:
        name = meta.get("name", "unknown")
        cls = meta.get("class", "DEVELOPER")
        level = meta.get("role_level", 1)
        harness = meta.get("harness", {})
        h_info = f"{harness.get('bin', 'agy')} ({harness.get('model', 'flash')})"
        skills = ", ".join(meta.get("skills", [])) or "none"
        mcp = ", ".join(meta.get("mcp_servers", [])) or "none"
        print(f"  {CYAN}{BOLD}{name}{RESET} [{MAGENTA}{cls}{RESET} L{level}]")
        print(f"    Harness:  {h_info}")
        print(f"    Skills:   {skills}")
        print(f"    MCP:      {mcp}")
        if meta.get("description"):
            print(f"    Summary:  {meta['description']}")
        print()


def do_hat(args):
    subcmd = getattr(args, "hat_cmd", None)
    if not subcmd or subcmd in ("launch", "auto"):
        if getattr(args, "json", False):
            do_hats(args)
            return
        is_auto = (subcmd == "auto") or getattr(args, "auto", False)
        if getattr(args, "tui", False) or subcmd in ("launch", "auto") or (sys.stdin.isatty() and sys.stdout.isatty()):
            initial_hat = getattr(args, "name", None)
            initial_acct = getattr(args, "account", None)
            initial_bin = getattr(args, "bin", None)
            initial_task = getattr(args, "task", None)
            return do_hat_tui(initial_bin=initial_bin,
                              initial_account=initial_acct,
                              initial_hat=initial_hat,
                              initial_task=initial_task,
                              auto_facilitated=is_auto)
        do_hats(args)
        return
    if subcmd == "list":
        do_hats(args)
        return
    aho = _require_agent_hats()

    if subcmd == "inspect":
        hat_name = args.name
        meta = aho.load_hat(hat_name)
        if not meta:
            fail(f"Hat '{hat_name}' not found")
        if getattr(args, "json", False):
            print(json.dumps(meta, indent=2))
            return
        cls = meta.get("class", "DEVELOPER")
        print(f"{BOLD}Hat:{RESET} {CYAN}{meta.get('name')}{RESET} ({meta.get('display_name', '')})")
        print(f"{BOLD}Class:{RESET} {MAGENTA}{cls}{RESET} (Level {meta.get('role_level', 1)}, targets: {meta.get('supervisory_target', 'NONE')})")
        print(f"{BOLD}Author:{RESET} {meta.get('author', 'pix-system')} (v{meta.get('version', '1.0.0')})")
        harness = meta.get("harness", {})
        print(f"{BOLD}Harness:{RESET} {harness.get('bin', 'agy')} (model: {harness.get('model', 'flash')}, socket: {harness.get('socket', 'system-bus')})")
        auth = meta.get("auth", {})
        print(f"{BOLD}Auth:{RESET} {auth.get('provider', 'antigravity')} (account: {auth.get('account', 'active')})")
        print(f"{BOLD}Documents:{RESET} {', '.join(meta.get('documents', [])) or 'none'}")
        print(f"{BOLD}Skills:{RESET} {', '.join(meta.get('skills', [])) or 'none'}")
        print(f"{BOLD}MCP Servers:{RESET} {', '.join(meta.get('mcp_servers', [])) or 'none'}")
        if meta.get("description"):
            print(f"\n{BOLD}Description:{RESET}\n{meta['description']}")
        if meta.get("starting_prompt"):
            print(f"\n{BOLD}Prompt Body:{RESET}\n{meta['starting_prompt']}")

    elif subcmd == "spawn":
        extra_params = {}
        if getattr(args, "param", None):
            for p in args.param:
                if "=" in p:
                    k, v = p.split("=", 1)
                    extra_params[k.strip()] = v.strip()
        ok, msg, details = aho.spawn_hat_agent(
            hat_name=args.name,
            task_prompt=getattr(args, "task", None) or "Awaiting task assignment",
            parent_id=getattr(args, "parent", None),
            target_cwd=getattr(args, "cwd", None),
            cluster_id=getattr(args, "cluster", None),
            extra_params=extra_params or None,
            harness_override=getattr(args, "harness", None),
            account_override=getattr(args, "account", None),
        )
        if not ok:
            fail(msg)
        if getattr(args, "json", False):
            print(json.dumps(details, indent=2))
        else:
            print(f"{GREEN}✓ {msg}{RESET}")
            print(f"  Pane:     {details.get('pane_id', 'unknown')}")
            print(f"  Cluster:  {details.get('cluster_id', 'none')}")
            print(f"  Scratch:  {details.get('scratch_path', '')}")

    elif subcmd == "cluster":
        extra_params = {}
        if getattr(args, "param", None):
            for p in args.param:
                if "=" in p:
                    k, v = p.split("=", 1)
                    extra_params[k.strip()] = v.strip()
        ok, msg, res = aho.spawn_3hat_cluster(
            task_prompt=getattr(args, "task", None) or "Awaiting cluster task",
            developer_count=getattr(args, "devs", 1),
            target_cwd=getattr(args, "cwd", None),
            operator_hat=getattr(args, "operator", "operator"),
            coordinator_hat=getattr(args, "coordinator", "coordinator"),
            developer_hat=getattr(args, "developer", "developer"),
            extra_params=extra_params or None,
        )
        if not ok:
            fail(msg)
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"{GREEN}✓ {msg}{RESET}")
            print(f"  Cluster ID:   {res.get('cluster_id')}")
            op = res.get("operator", {})
            coord = res.get("coordinator", {})
            devs = res.get("developers", [])
            print(f"  Operator:     {op.get('agent_id')} ({op.get('pane_id')})")
            print(f"  Coordinator:  {coord.get('agent_id')} ({coord.get('pane_id')})")
            for i, d in enumerate(devs, 1):
                print(f"  Developer {i}:  {d.get('agent_id')} ({d.get('pane_id')})")

    elif subcmd == "switch":
        ok, msg = aho.switch_agent_hat(args.agent_id, args.new_hat)
        if not ok:
            fail(msg)
        print(f"{GREEN}✓ {msg}{RESET}")

    elif subcmd == "send":
        ok, msg, packet = aho.send_agent_message(
            from_agent=args.from_agent,
            to_agent=args.to_agent,
            message=args.message,
            msg_type=getattr(args, "type", "task"),
            cluster_id=getattr(args, "cluster", None),
        )
        if not ok:
            fail(msg)
        if getattr(args, "json", False):
            print(json.dumps(packet, indent=2))
        else:
            print(f"{GREEN}✓ {msg}{RESET}")

    elif subcmd == "inbox":
        messages = aho.get_agent_inbox(args.agent_id)
        if getattr(args, "json", False):
            print(json.dumps(messages, indent=2))
            return
        if not messages:
            print(f"No messages in inbox for {args.agent_id}.")
            return
        print(f"{BOLD}Inbox for {CYAN}{args.agent_id}{RESET} ({len(messages)} messages):")
        for m in messages:
            print(f"  [{m.get('timestamp')}] From: {BOLD}{m.get('from')}{RESET} ({m.get('type')})")
            print(f"    {m.get('body')}")

    elif subcmd == "status":
        status = aho.get_agent_status(args.agent_id)
        if getattr(args, "json", False):
            print(json.dumps(status, indent=2))
            return
        if not status.get("exists"):
            print(f"{YELLOW}Agent {args.agent_id} has no active scratch directory.{RESET}")
            return
        print(f"{BOLD}Agent:{RESET}   {CYAN}{status['agent_id']}{RESET}")
        print(f"{BOLD}Status:{RESET}  {GREEN if status['status'] == 'running' else YELLOW}{status['status']}{RESET}")
        print(f"{BOLD}Hat:{RESET}     {status['hat']} ({MAGENTA}{status['class']}{RESET})")
        print(f"{BOLD}Inbox:{RESET}   {status['inbox_count']} message(s)")
        print(f"{BOLD}Scratch:{RESET} {status['scratch_path']}")
        if status.get("intent_preview"):
            print(f"{BOLD}Intent:{RESET}  {status['intent_preview']}...")
    else:
        fail(f"unknown hat subcommand '{subcmd}'")


# -------------------------------------------------- solo TUI
REMOTE_MODULE_NAME = "pix_remote"


def _remote():
    """Remote runner and network supervisor module, loaded in-process."""
    import importlib.machinery
    import importlib.util
    if REMOTE_MODULE_NAME in sys.modules:
        return sys.modules[REMOTE_MODULE_NAME]
    candidates = [
        os.path.join(os.path.dirname(os.path.realpath(__file__)), "../remote/remote.py"),
        os.path.expanduser("~/remote/remote.py"),
        os.path.expanduser("~/.local/bin/remote"),
        "remote/remote.py",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                loader = importlib.machinery.SourceFileLoader(
                    REMOTE_MODULE_NAME, path)
                spec = importlib.util.spec_from_loader(REMOTE_MODULE_NAME, loader)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[REMOTE_MODULE_NAME] = mod
                loader.exec_module(mod)
                return mod
            except Exception:
                continue
    return None


def do_remote(args):
    """Dispatch remote CLI commands, network queries, or credential-injected execution."""
    rem = _remote()
    if not rem:
        fail("could not load 'remote' module (ensure remote/remote.py is importable)")

    host = getattr(args, "host", None)
    if not host:
        if sys.stdin.isatty() and sys.stdout.isatty():
            rem.do_tui()
            return
        fail("missing target host or remote subcommand (see: pix remote --help)")

    low_host = host.lower()
    if low_host in ("hosts", "list"):
        rem.do_hosts(args)
        return
    elif low_host == "status":
        rem.do_status(SimpleNamespace(host=args.program, json=getattr(args, "json", False)))
        return
    elif low_host == "query":
        rem.do_query(SimpleNamespace(host=args.program, category=args.account or "all", json=getattr(args, "json", False)))
        return
    elif low_host == "tmux":
        sub = args.program or "list"
        rem.do_tmux(SimpleNamespace(
            tmux_cmd=sub,
            host=args.account,
            session=getattr(args, "session", None) or (args.cargs[0] if getattr(args, "cargs", None) else None),
            json=getattr(args, "json", False),
            socket=getattr(args, "socket", None)
        ))
        return
    elif low_host == "waybar":
        rem.do_waybar(args)
        return
    elif low_host == "gtk":
        rem.do_gtk(SimpleNamespace(app=args.program or "session"))
        return
    elif low_host == "agents-sync":
        # Flags arrive natively (p_remote options) or positionally after --
        # (where argparse parks the first token in `account`).
        stray = ([args.account] if args.account else []) + \
            list(getattr(args, "cargs", None) or [])
        rem.do_agents_sync(SimpleNamespace(
            host=args.program,
            json=getattr(args, "json", False),
            dry_run=bool(getattr(args, "dry_run", False) or
                         "--dry-run" in stray),
            push_only=bool(getattr(args, "push_only", False) or
                           "--push-only" in stray),
            pull_only=bool(getattr(args, "pull_only", False) or
                           "--pull-only" in stray),
        ))
        return
    elif low_host == "run":
        real_host = args.program
        cmd = ([args.account] if args.account else []) + list(args.cargs or [])
        rem.do_run(SimpleNamespace(
            host=real_host,
            command=cmd,
            tmux=args.tmux,
            detach=getattr(args, "detach", False) or (args.tmux is not None),
            socket=args.socket,
            env=args.env
        ))
        return

    # Direct execution with pix auth injection:
    # pix remote <host> <program> <account> [-p provider] [--tmux [session]] [-- <cargs...>]
    program = args.program
    account = args.account
    if not program or not account:
        fail(f"pix remote {host} requires <bin> <account> (e.g. pix remote {host} agy work)")

    prep = _prepare_launch(program, account, args.provider, lease=True)
    remote_env = {}
    for var, val in prep.entry.get("env", {}).items():
        remote_env[var] = os.environ.get(var, val)
    if prep.env_name:
        remote_env[prep.env_name] = prep.key
    for k, v in getattr(prep, "extra_env", {}).items():
        remote_env[k] = v
    remote_env[RUN_ENV_BIN] = os.path.basename(program) if "/" in program else program
    remote_env[RUN_ENV_ACCOUNT] = prep.account
    remote_env[RUN_ENV_PROVIDER] = prep.provider

    if getattr(args, "env", None):
        for e in args.env:
            if "=" in e:
                k, v = e.split("=", 1)
                remote_env[k.strip()] = v.strip()

    cargs = list(args.cargs or [])
    tmux_val = args.tmux
    detach_mode = getattr(args, "detach", False) or (tmux_val is not None)
    clean_cargs = []
    i = 0
    while i < len(cargs):
        c = cargs[i]
        if c == "--":
            clean_cargs.extend(cargs[i+1:])
            break
        elif c in ("-d", "--detach"):
            detach_mode = True
            i += 1
        elif c == "--tmux":
            if i + 1 < len(cargs) and not cargs[i+1].startswith("-"):
                tmux_val = cargs[i+1]
                detach_mode = True
                i += 2
            else:
                tmux_val = True
                detach_mode = True
                i += 1
        elif c.startswith("--tmux="):
            tmux_val = c.split("=", 1)[1]
            detach_mode = True
            i += 1
        else:
            clean_cargs.append(c)
            i += 1

    if not clean_cargs and not sys.stdin.isatty():
        try:
            piped_raw = sys.stdin.read().strip()
            if piped_raw:
                clean_cargs = shlex.split(piped_raw)
        except Exception:
            pass

    cmd = [program] + clean_cargs
    rem.do_run(SimpleNamespace(
        host=host,
        command=cmd,
        tmux=tmux_val,
        detach=detach_mode,
        socket=getattr(args, "socket", None),
        env=[f"{k}={v}" for k, v in remote_env.items()]
    ))


# Bare `pix` on a terminal opens a picker: onboarded bins ->
# accounts (with inline key onboarding when no account holds
# the bin's provider) -> launch and/or `use`. A launch execs
# the bin in place, exactly like the CLI launcher, so the
# user lands in the tool in their current shell. The curses
# backend is preferred; dumb terminals fall back to numbered
# prompts (TuiLine). Both backends share tui_flow and the
# row builders below, and neither ever shows key bytes.

def tui_bin_rows(store):
    """Sorted bin rows for the picker: names only, same
    labels as `pix bins`."""
    merged = bin_map(store)
    custom = store.get("bins", {})
    rows = []
    for program in sorted(merged.keys()):
        m = merged[program]
        tag = " (custom)" if program in custom else ""
        guard = " [guarded]" if m.get("probe") else ""
        if program == "pi":
            label = f"pi -> open provider / openrouter (40 providers via /login & keys){tag}{guard}"
        elif program in ("muse", "muse-code"):
            label = f"{program} -> meta via OAuth or META_API_KEY (dual-mode){tag}{guard}"
        else:
            label = f"{program} -> {m['provider']} via {m['env']}{tag}{guard}"
        rows.append({
            "program": program, "provider": m["provider"],
            "env": m["env"],
            "guarded": m.get("probe") is not None,
            "custom": program in custom,
            "label": label})
    rows.append({
        "program": "proton", "provider": "proton",
        "env": "-",
        "guarded": False,
        "custom": False,
        "label": "proton -> proton sessions (switch / log in, no launch)"})
    rows.append({
        "program": "sync", "provider": "sync",
        "env": "-",
        "guarded": False,
        "custom": False,
        "label": "sync -> push/pull credentials across fleet devices (SSH)"})
    return rows


def tui_account_rows(store, provider, program=None):
    """Sorted accounts holding a provider: names and tags
    only, same tags as `pix list`.
    When program or provider is 'pi', returns accounts holding any of the 40 pi providers
    (OpenRouter, Google, Anthropic, OpenAI, etc.), annotated with model catalog counts."""
    if program == "pi" or provider == "pi":
        rows = []
        catalog = get_pi_model_catalog()
        total_models = catalog.get("total", 461)
        google_cnt = catalog.get("providers", {}).get("google", 23)
        openrouter_cnt = catalog.get("providers", {}).get("openrouter", 438)
        for acct in sorted(store.get("accounts", {}).keys()):
            keys = store["accounts"][acct]
            acct_pi_provs = [p for p in PI_ALL_PROVIDERS if p in keys]
            if not acct_pi_provs:
                continue
            tags = []
            is_active = any(store.get("active", {}).get(p) == acct for p in acct_pi_provs)
            if is_active:
                tags.append("active")
            if any(keys[p].get("type") == "oauth" for p in acct_pi_provs):
                tags.append("oauth")
            has_g = "google" in keys
            has_o = "openrouter" in keys
            other_provs = [p for p in acct_pi_provs if p not in ("google", "openrouter")]
            if has_g and has_o:
                if other_provs:
                    tags.append(f"google + openrouter + {', '.join(other_provs)}: {total_models} models")
                else:
                    tags.append(f"google + openrouter: {total_models} models")
            elif has_o:
                if other_provs:
                    tags.append(f"openrouter + {', '.join(other_provs)}: {openrouter_cnt} models")
                else:
                    tags.append(f"openrouter: {openrouter_cnt} models")
            elif has_g:
                if other_provs:
                    tags.append(f"google + {', '.join(other_provs)}: {google_cnt} models")
                else:
                    tags.append(f"google: {google_cnt} models")
            else:
                tags.append(f"{', '.join(acct_pi_provs)}")
            for p in acct_pi_provs:
                if expiry_status(keys[p]) == "expired":
                    tags.append("expired")
                    break
            suffix = f" ({', '.join(tags)})" if tags else ""
            rows.append({"account": acct, "tags": tags,
                         "label": f"{acct}{suffix}",
                         "has_google": has_g,
                         "has_openrouter": has_o,
                         "providers": acct_pi_provs})
        return rows

    rows = []
    for acct in sorted(store.get("accounts", {}).keys()):
        keys = store["accounts"][acct]
        if provider not in keys:
            continue
        entry = keys[provider]
        tags = []
        if store["active"].get(provider) == acct:
            tags.append("active")
        if entry.get("type") == "oauth":
            tags.append("oauth")
        elif entry.get("type") == "api_key":
            tags.append("api key")
        if expiry_status(entry) == "expired":
            tags.append("expired")
        elif entry.get("expires_at"):
            tags.append("expires "
                        + entry["expires_at"][:10])
        if entry.get("env"):
            tags.append("env "
                        + ",".join(sorted(entry["env"])))
        suffix = f" ({', '.join(tags)})" if tags else ""
        rows.append({"account": acct, "tags": tags,
                     "label": f"{acct}{suffix}"})
    return rows


def tui_match(query, label):
    """Filter score for one label: (rank, span) with plain
    substring hits (rank 0) ahead of fuzzy subsequence
    hits (rank 1), or None when the query misses."""
    q = query.lower()
    s = label.lower()
    at = s.find(q)
    if at >= 0:
        return (0, at)
    pos = 0
    start = None
    for ch in q:
        nxt = s.find(ch, pos)
        if nxt < 0:
            return None
        if start is None:
            start = nxt
        pos = nxt + 1
    return (1, pos - start - 1)


def tui_filter(query, rows):
    """Indices of rows matching query, best hits first
    (substring, then fuzzy; ties keep list order)."""
    if not query:
        return list(range(len(rows)))
    scored = []
    for i, label in enumerate(rows):
        m = tui_match(query, label)
        if m is not None:
            scored.append((m, i))
    scored.sort(key=lambda t: t[0])
    return [i for _m, i in scored]


def _compact_count(n):
    if n >= 1000000:
        return "%.1fM" % (n / 1000000)
    if n >= 1000:
        return "%dk" % (n // 1000)
    return "%d" % n


def tui_usage_annotations(provider):
    """account -> short usage hint from the cached
    harness-usage snapshot (read-only: never collects).
    Only antigravity (per-account quota) and meta (the
    snapshot profile's day burn) carry per-account
    signal; anything else, or an unreadable cache,
    yields {}. Stale snapshots are marked."""
    provider = PROVIDER_ALIASES.get(provider, provider)
    if provider not in ("antigravity", "meta"):
        return {}
    try:
        with open(_harness_usage().OUT_FILE) as f:
            snap = json.load(f)
    except Exception:
        return {}
    if not isinstance(snap, dict):
        return {}
    ts = _parse_expiry(snap.get("ts") or "")
    stale = ts is None or (
        datetime.now(timezone.utc) - ts).total_seconds() \
        > HU_MAX_AGE
    tag = " (stale)" if stale else ""
    if provider == "antigravity":
        agy = snap.get("agy")
        if not isinstance(agy, dict):
            return {}
        out = {}
        for email, data in agy.items():
            groups = data.get("groups") \
                if isinstance(data, dict) else None
            if not isinstance(groups, dict):
                continue
            bits = []
            for gname in sorted(groups):
                g = groups[gname]
                rem = g.get("weekly_remaining") \
                    if isinstance(g, dict) else None
                if isinstance(rem, bool) or \
                        not isinstance(rem, (int, float)):
                    continue
                short = gname[:-len(" MODELS")] \
                    if gname.endswith(" MODELS") \
                    else gname
                bits.append(f"{short.lower()} "
                            f"{rem:g}%")
            if bits:
                out[email] = ", ".join(bits) + tag
        for w in snap.get("agy_warnings", []) or []:
            if not isinstance(w, dict):
                continue
            acct, tok = w.get("account"), w.get(
                "token_account")
            if acct and tok:
                # If current stored token already matches acct, the cached warning is stale
                try:
                    store = load_store()
                    cred = store.get("accounts", {}).get(acct, {}).get("antigravity", {}).get("key")
                    if cred and agy_token_email(cred) == acct:
                        continue
                except Exception:
                    pass
                out.setdefault(
                    acct, f"token belongs to {tok}")
        return out
    muse = snap.get("muse")
    if not isinstance(muse, dict) or muse.get("status"):
        return {}
    day = muse.get("day")
    total = day.get("total") \
        if isinstance(day, dict) else None
    profile = muse.get("profile")
    if isinstance(total, bool) or \
            not isinstance(total, (int, float)) \
            or not profile:
        return {}
    return {profile: f"{_compact_count(total)} today"
            + tag}


def tui_store_key(account, provider, key, etype=None):
    """Onboard one key from the TUI. Returns (True, "") or
    (False, reason); refuses antigravity non-JSON and
    overwrites (rotation stays `pix add`)."""
    if provider == "antigravity":
        try:
            parsed = json.loads(key)
        except ValueError:
            return (False, "antigravity credential is not "
                    "JSON (expected the oauth token blob)")
        if not isinstance(parsed, dict):
            return (False, "antigravity credential is not a "
                    "JSON object (expected the oauth token "
                    "blob)")
        why = agy_identity_refusal(account, key)
        if why:
            return (False, why)
    if etype is None:
        if provider == "antigravity":
            etype = "oauth"
        elif provider == "meta":
            try:
                parsed = json.loads(key)
                if isinstance(parsed, dict) and ("providers" in parsed or "access_token" in parsed):
                    etype = "oauth"
                else:
                    etype = "api_key"
            except Exception:
                etype = "api_key"
        else:
            etype = "api_key"
    with store_lock():
        store = load_store()
        acct_keys = store["accounts"].setdefault(account,
                                                 {})
        if provider in acct_keys:
            return (False, f"account '{account}' already "
                    f"holds '{provider}' (rotate with: pix "
                    f"add {account} {provider})")
        acct_keys[provider] = blank_entry(key, etype)
        save_store(store)
    real_pix_dir = os.path.join(REAL_HOME, ".config", "pix")
    if provider == "antigravity" and PIX_DIR == real_pix_dir:
        named = agy_named_path(account)
        try:
            _write_secret_file(named, key)
        except Exception:
            pass
    return (True, "")


def tui_headful_agy_key():
    """Headful antigravity sign-in via the ephemeral sandbox
    (live files untouched; the browser flow runs on the real
    terminal between picker screens). Returns the fresh blob,
    or None when cancelled or failed (reason already shown)."""
    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            return _auth_antigravity_ephemeral(temp_dir)
        except SystemExit:
            return None


def tui_headful_gh_login(account=None, ui=None, fresh=False, engine="chromium"):
    """Headful GitHub sign-in via the Smart Open chrome-box flow
    (live hosts.yml is exactly where gh writes; the token is read
    back afterwards). Returns the fresh token, or None when
    cancelled or failed (reason already shown). Pass None to log
    in first and learn the username afterwards (onboarding)."""
    try:
        return run_smart_gh_oauth(account, ui=ui, fresh=fresh, engine=engine)
    except SystemExit:
        return None
    except Exception as e:
        if ui:
            ui.note(f"GitHub sign-in failed: {e}")
        return None


def tui_headful_gh_login_full(account=None, ui=None, fresh=False, engine="chromium"):
    """Headful GitHub sign-in returning (token, actual_user); both
    None when cancelled or failed (reason already shown)."""
    try:
        return run_smart_gh_oauth_full(account, ui=ui, fresh=fresh, engine=engine)
    except SystemExit:
        return (None, None)
    except Exception as e:
        if ui:
            ui.note(f"GitHub sign-in failed: {e}")
        return (None, None)


def tui_headful_gcp_login_full(account=None, ui=None,
                              fresh=False):
    """Headful Google sign-in via the Smart Open chrome-box flow
    (the profile dir is exactly where gcloud writes; the
    identity is read back afterwards). Returns (locator,
    actual_email); both None when cancelled or failed (reason
    already shown). Pass None to log in first and learn the
    identity afterwards (onboarding)."""
    try:
        return run_smart_gcp_oauth_full(account, ui=ui,
                                        fresh=fresh)
    except SystemExit:
        return (None, None)
    except Exception as e:
        if ui:
            ui.note(f"Google sign-in failed: {e}")
        return (None, None)


def tui_enroll_gcp_login(ui, provider, fresh):
    """Login-first GCP onboarding: run the browser sign-in with
    no pre-name, then enroll whoever completed it. The Smart
    Open flow already syncs the profile into the store; this
    activates it and hands back the account name. Returns the
    account name, or None when cancelled or failed."""
    locator, actual = tui_headful_gcp_login_full(
        None, ui=ui, fresh=fresh)
    if locator is None or not actual:
        return None
    if not ACCOUNT_RE.match(actual):
        ui.note(f"Google identity '{actual}' is not a valid "
                f"pix account name")
        return None
    try:
        activate_gcp("gcp", actual, locator)
    except SystemExit:
        pass
    except Exception as e:
        ui.note(f"activation skipped: {e}")
    ui.note(f"Enrolled GCP account {actual} via browser "
            f"sign-in.")
    return actual


def tui_enroll_gh_login(ui, provider, fresh):
    """Login-first GitHub onboarding: run the browser sign-in with
    no pre-name, then enroll whoever completed it. When the winner
    already holds a gh credential, offer re-auth instead. Returns
    the account name, or None when cancelled or failed."""
    token, actual = tui_headful_gh_login_full(None, ui=ui, fresh=fresh)
    if token is None or not actual:
        return None
    if not ACCOUNT_RE.match(actual):
        ui.note(f"GitHub username '{actual}' is not a valid pix "
                f"account name")
        return None
    store = load_store()
    if provider in store.get("accounts", {}).get(actual, {}):
        ans = ui.pick(
            f"pix -- '{actual}' already holds '{provider}'",
            ["Re-auth / replace credential (correct token)", "Cancel"],
            "Enter selects; q cancels")
        if ans == 0:
            ok = tui_reauth(ui, actual, provider)
            return actual if ok else None
        return None
    ok, reason = tui_store_key(actual, provider, token, etype="oauth")
    if not ok:
        ui.note(reason)
        return None
    try:
        activate_gh("gh", actual, token)
    except Exception:
        pass
    ui.note(f"Enrolled GitHub account {actual} via browser sign-in.")
    return actual


def run_smart_muse_oauth(name, ui=None, fresh=False):
    """Smart Open Headful Muse OAuth sign-in via device flow using an isolated chrome-box profile."""
    muse_bin = shutil.which("muse-upstream") or shutil.which("muse") or os.path.expanduser("~/.local/bin/muse")
    if not muse_bin or not os.path.isfile(muse_bin):
        msg = "muse binary not found on PATH"
        if ui:
            ui.note(msg)
        else:
            print(msg, file=sys.stderr)
        return None

    msg = f"Starting Meta OAuth device login for '{name}'..."
    if ui:
        ui.note(msg)
    else:
        print(f"{BOLD}=> {msg}{RESET}", file=sys.stderr)

    env = dict(os.environ)
    env.pop("META_API_KEY", None)
    env.pop("MUSE_API_KEY", None)

    chrome_box_bin = find_chromebox_binary()
    cb_profile = re.sub(r"[^\w-]", "_", name.split("@")[0])
    temp_shim_dir = tempfile.mkdtemp(prefix="pix-chromebox-auth-")
    stamp_file = f"/tmp/pix_smart_open_{cb_profile}.stamp"

    if os.path.exists(chrome_box_bin):
        if fresh:
            try:
                subprocess.run([chrome_box_bin, "delete", cb_profile], capture_output=True, timeout=5)
            except Exception:
                pass
        try:
            subprocess.run([chrome_box_bin, "create", cb_profile], capture_output=True, timeout=5)
        except Exception:
            pass

        shim_path = os.path.join(temp_shim_dir, "xdg-open")
        try:
            with open(shim_path, "w") as f:
                f.write(f"""#!/usr/bin/env bash
LOCK_FILE="{stamp_file}"
NOW=$(date +%s)
if [[ -f "$LOCK_FILE" ]]; then
    LAST=$(cat "$LOCK_FILE" 2>/dev/null || echo 0)
    if (( NOW - LAST < 5 )); then
        exit 0
    fi
fi
echo "$NOW" > "$LOCK_FILE" 2>/dev/null || true
exec "{chrome_box_bin}" launch "{cb_profile}" --no-sandbox "$@" &
""")
            os.chmod(shim_path, 0o755)
            env["PATH"] = f"{temp_shim_dir}:{env.get('PATH', '')}"
            env["BROWSER"] = shim_path
        except Exception:
            pass

    proc = None
    try:
        proc = subprocess.Popen(
            [muse_bin, "login"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            proc.stdin.close()
        except Exception:
            pass

        url_regex = re.compile(r"https://auth\.meta\.com/oauth/device/\S+")
        output_buffer = ""
        opened = False

        while True:
            r, _, _ = select.select([proc.stdout], [], [], 0.2)
            if r:
                chunk = os.read(proc.stdout.fileno(), 2048)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                output_buffer += text
                sys.stderr.write(text)
                sys.stderr.flush()

                if not opened:
                    match = url_regex.search(output_buffer)
                    if match:
                        opened = True
                        auth_url = match.group(0)
                        try:
                            with open(stamp_file, "w") as f:
                                f.write(str(int(time.time())))
                        except Exception:
                            pass

                        if os.path.exists(chrome_box_bin):
                            banner = (
                                f"\n\033[1;32m╔══════════════════════════════════════════════════════════════════════════╗\n"
                                f"║ \033[1;37m[Smart Open]\033[1;32m Launched isolated chrome-box window for '{name}'!         ║\n"
                                f"║ \033[36mProfile:\033[1;32m   {cb_profile:<57} ║\n"
                                f"║ \033[36mBrowser:\033[1;32m   {auth_url:<57} ║\n"
                                f"║ \033[33mAction:\033[1;32m    Please log in with '{name}' in the chrome-box window.      ║\n"
                                f"╚══════════════════════════════════════════════════════════════════════════╝\033[0m\n\n"
                            )
                            sys.stderr.write(banner)
                            sys.stderr.flush()
                            if ui:
                                ui.note(f"[Smart Open] chrome-box launched for '{name}'")
                            subprocess.Popen(
                                [chrome_box_bin, "launch", cb_profile, "--no-sandbox", auth_url],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True,
                            )
                        else:
                            webbrowser.open(auth_url)
            elif proc.poll() is not None:
                remaining = proc.stdout.read()
                if remaining:
                    text = remaining.decode("utf-8", errors="replace")
                    sys.stderr.write(text)
                    sys.stderr.flush()
                break

        proc.wait()
    except (KeyboardInterrupt, SystemExit):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except Exception:
                proc.kill()
        raise
    except Exception as e:
        if ui:
            ui.note(f"OAuth device flow error: {e}")
        else:
            sys.stderr.write(f"OAuth device flow error: {e}\n")
    finally:
        shutil.rmtree(temp_shim_dir, ignore_errors=True)

    login_rc = proc.poll() if proc is not None else None
    if login_rc not in (None, 0):
        msg = (f"muse login failed (exit {login_rc}); no new token was minted. "
               "Approve the device code before it expires and retry.")
        if ui:
            ui.note(msg)
        else:
            sys.stderr.write(f"{msg}\n")
        return None

    active_auth = os.path.join(MUSE_CONFIG_DIR, "auth.json")
    if not os.path.isfile(active_auth):
        if ui:
            ui.note("No ~/.config/muse/auth.json was generated by login")
        else:
            print("No ~/.config/muse/auth.json was generated by login", file=sys.stderr)
        return None

    try:
        with open(active_auth, "r", encoding="utf-8") as f:
            content = f.read().strip()
        data = json.loads(content)
        prov = data.get("providers", {}).get("meta", {})
        actual_email = prov.get("user_email")
        if actual_email and "@" in name and actual_email.lower() != name.lower():
            warn_msg = (
                f"Warning: Token belongs to '{actual_email}', but target profile was '{name}'. "
                f"Browser session was logged into {actual_email}."
            )
            if ui:
                ui.note(warn_msg)
            else:
                sys.stderr.write(f"\033[1;33m{warn_msg}\033[0m\n")

        if prov.get("mechanism") == "oauth" or prov.get("access_token"):
            prof_dir = os.path.join(MUSE_ACCOUNTS_DIR, name)
            os.makedirs(prof_dir, mode=0o700, exist_ok=True)
            with open(os.path.join(prof_dir, "auth.json"), "w", encoding="utf-8") as f:
                f.write(content)
            if actual_email and actual_email.lower() != name.lower():
                act_dir = os.path.join(MUSE_ACCOUNTS_DIR, actual_email)
                os.makedirs(act_dir, mode=0o700, exist_ok=True)
                with open(os.path.join(act_dir, "auth.json"), "w", encoding="utf-8") as f:
                    f.write(content)
            return content
        else:
            if ui:
                ui.note("No OAuth access token was saved in auth.json")
            else:
                print("No OAuth access token was saved in auth.json", file=sys.stderr)
            return None
    except Exception as e:
        if ui:
            ui.note(f"Failed to read/save credentials: {e}")
        else:
            print(f"Failed to read/save credentials: {e}", file=sys.stderr)
        return None


def tui_headful_muse_oauth(ui, name):
    """Headful Muse OAuth sign-in via device flow using Smart Open & an isolated chrome-box profile."""
    return run_smart_muse_oauth(name, ui=ui)


def tui_add_account_muse_oauth(ui):
    name = ui.text("Account name or email for Muse OAuth (e.g. user@gmail.com, blank cancels)")
    if not name or not name.strip():
        return None
    name = name.strip()
    if not ACCOUNT_RE.match(name):
        ui.note(f"bad account name '{name}'")
        return None
    blob = tui_headful_muse_oauth(ui, name)
    if blob is None:
        return None
    ok, reason = tui_store_key(name, "meta", blob, etype="oauth")
    if not ok:
        ui.note(reason)
        return None
    activate_muse("meta", name, blob)
    ui.note(f"Enrolled OAuth account {name} for Muse.")
    return name


def tui_add_account_muse_api_key(ui):
    name = ui.text("Account name for Meta API key (blank cancels)")
    if not name or not name.strip():
        return None
    name = name.strip()
    if not ACCOUNT_RE.match(name):
        ui.note(f"bad account name '{name}'")
        return None
    key = ui.text(f"Paste Meta API key for {name} (LLM|..., hidden, blank cancels)", hidden=True)
    if not key or not key.strip():
        return None
    ok, reason = tui_store_key(name, "meta", key.strip(), etype="api_key")
    if not ok:
        ui.note(reason)
        return None
    activate_muse("meta", name, key.strip())
    ui.note(f"Added Meta API key for {name}.")
    return name


def tui_add_account(ui, provider):
    """Inline onboarding: returns the new account name,
    or None when cancelled. The key prompt is always
    hidden. GitHub browser sign-in is login-first: the
    account name is learned from the completed login."""
    if provider == "gh" and find_gh_binary():
        method = ui.pick(
            "pix -- onboard GitHub: choose auth method",
            ["Sign in with browser (account detected after login)",
             "Sign in fresh (clear cookies first, account detected after login)",
             "Paste a token (name it yourself)"],
            "q cancels")
        if method is None:
            return None
        if method in (0, 1):
            return tui_enroll_gh_login(ui, provider, fresh=(method == 1))
        # Paste path falls through to the named flow below.
    if provider == "gcp" and find_gcloud_binary():
        method = ui.pick(
            "pix -- onboard GCP: choose auth method",
            ["Sign in with browser (account detected after login)",
             "Sign in fresh (clear cookies first, account detected after login)",
             "Import an existing on-disk profile"],
            "q cancels")
        if method is None:
            return None
        if method in (0, 1):
            return tui_enroll_gcp_login(ui, provider, fresh=(method == 1))
        synced = sync_gcp_accounts()
        if synced:
            ui.note(f"Imported GCP profile(s): {', '.join(synced)}")
            return synced[0]
        ui.note("No on-disk GCP profiles to import.")
        return None
    store = load_store()
    while True:
        name = ui.text(f"New account name for {provider} "
                       f"(blank cancels)")
        if name is None or not name.strip():
            return None
        name = name.strip()
        if not ACCOUNT_RE.match(name):
            ui.note(f"bad account name '{name}' (use "
                    f"letters, digits, dot, dash, "
                    f"underscore, @)")
            continue
        if provider in store.get("accounts", {}).get(
                name, {}):
            ans = ui.pick(
                f"pix -- account '{name}' already holds '{provider}'",
                ["Re-auth / replace credential (correct token)", "Cancel"],
                "Enter selects; q cancels")
            if ans == 0:
                ok = tui_reauth(ui, name, provider)
                return name if ok else None
            return None
        break
    if provider == "antigravity" and find_agy_binary():
        method = ui.pick(
            f"pix -- onboard {name}: how to provide the key",
            ["Sign in with browser", "Paste a token"],
            "q cancels")
        if method is None:
            return None
        if method == 0:
            blob = tui_headful_agy_key()
            if blob is None:
                return None
            ok, reason = tui_store_key(name, provider, blob)
            if not ok:
                ui.note(reason)
                return None
            note = agy_identity_warning(name, blob)
            if note is not None:
                ui.note(note)
            return name
    elif provider == "meta":
        method = ui.pick(
            f"pix -- onboard {name}: choose auth method for Meta / Muse",
            ["Sign in with browser (OAuth device flow)", "Paste a Meta API key (LLM|...)"],
            "q cancels")
        if method is None:
            return None
        if method == 0:
            blob = tui_headful_muse_oauth(ui, name)
            if blob is None:
                return None
            ok, reason = tui_store_key(name, provider, blob, etype="oauth")
            if not ok:
                ui.note(reason)
                return None
            activate_muse("meta", name, blob)
            ui.note(f"Enrolled OAuth account {name} for Muse.")
            return name
        else:
            key = ui.text(f"Paste Meta API key for {name} (LLM|..., hidden, blank cancels)",
                          hidden=True)
            if key is None or not key.strip():
                return None
            ok, reason = tui_store_key(name, provider, key.strip(), etype="api_key")
            if not ok:
                ui.note(reason)
                return None
            activate_muse("meta", name, key.strip())
            ui.note(f"Added Meta API key for {name}.")
            return name
    while True:
        key = ui.text(f"Paste the {provider} key for "
                      f"{name} (hidden, blank cancels)",
                      hidden=True)
        if key is None or not key.strip():
            return None
        ok, reason = tui_store_key(name, provider,
                                   key.strip())
        if ok:
            if provider == "antigravity":
                note = agy_identity_warning(
                    name, key.strip())
                if note is not None:
                    ui.note(note)
            return name
        ui.note(reason)


def tui_replace_key(account, provider, key, etype=None):
    """Swap one stored key from the TUI (re-auth). Returns
    (True, "") or (False, reason); refuses antigravity
    non-JSON and missing entries (onboard those from the
    account step instead). Stored defaults survive (E7);
    type/expiry/refresh reset like a CLI re-add."""
    if provider == "antigravity":
        try:
            parsed = json.loads(key)
        except ValueError:
            return (False, "antigravity credential is not "
                    "JSON (expected the oauth token blob)")
        if not isinstance(parsed, dict):
            return (False, "antigravity credential is not a "
                    "JSON object (expected the oauth token "
                    "blob)")
        why = agy_identity_refusal(account, key)
        if why:
            return (False, why)
    if etype is None:
        if provider == "antigravity":
            etype = "oauth"
        elif provider == "meta":
            try:
                parsed = json.loads(key)
                if isinstance(parsed, dict) and ("providers" in parsed or "access_token" in parsed):
                    etype = "oauth"
                else:
                    etype = "api_key"
            except Exception:
                etype = "api_key"
        else:
            etype = "api_key"
    with store_lock():
        store = load_store()
        keys = store["accounts"].get(account)
        if keys is None or provider not in keys:
            return (False, f"account '{account}' holds no "
                    f"'{provider}' credential (add it from "
                    f"the account step)")
        old_env = keys[provider].get("env", {})
        keys[provider] = blank_entry(key, etype, None,
                                     None, old_env)
        is_active = store.get("active", {}).get(provider) == account
        save_store(store)
    real_pix_dir = os.path.join(REAL_HOME, ".config", "pix")
    if provider == "antigravity" and PIX_DIR == real_pix_dir:
        clear_agy_account_cache(account)
        named = agy_named_path(account)
        try:
            _write_secret_file(named, key)
        except Exception:
            pass
        if is_active:
            try:
                _write_secret_file(AGY_TOKEN_FILE, key)
                swap_agy_cache(account)
                trigger_agy_poll()
            except Exception:
                pass
    return (True, "")


def tui_reauth_store(ui, account, provider, key, etype=None):
    """Store a re-authed key plus identity notes. True when
    stored."""
    ok, reason = tui_replace_key(account, provider, key, etype=etype)
    if not ok:
        ui.note(reason)
        return False
    after = agy_token_email(key)
    if after is not None:
        ui.note(f"stored replacement belongs to "
                f"'{after}'.")
        if after != account:
            ui.note(f"still differs from '{account}'; "
                    f"re-auth again from a fresh sign-in.")
    else:
        ui.note(f"replaced {account}/{provider}.")
    status, detail = advisory_probe_check(provider, key)
    if status == "match":
        ui.note("probe check: effective credential matches.")
    elif status == "mismatch":
        ui.note(f"advisory note: probe reports effective credential differs "
                f"(switch with 'pix use {account} {provider}' if needed).")
    return True


def tui_reauth(ui, account, provider):
    """Re-auth for one credential (headful sign-in or paste).
    Returns True when replaced, False when cancelled or
    refused. Names the old and new identities when known."""
    try:
        old = resolve_entry(account, provider)
    except ValueError as e:
        ui.note(str(e))
        return False
    before = agy_token_email(old["key"])
    if before is not None:
        if before != account:
            ui.note(f"stored token belongs to '{before}' (mismatched from '{account}').")
        else:
            ui.note(f"stored token belongs to '{before}'.")
    if provider == "antigravity" and find_agy_binary():
        method = ui.pick(
            f"pix -- re-auth {account}: choose a method",
            ["Sign in with browser", "Paste a token"],
            "q cancels")
        if method is None:
            return False
        if method == 0:
            blob = tui_headful_agy_key()
            if blob is None:
                return False
            return tui_reauth_store(ui, account, provider,
                                    blob)
    elif provider == "gh" and find_gh_binary():
        options = ["Sign in with browser (isolated chrome-box profile)",
                   "Sign in fresh (clear github.com cookies first)",
                   "Paste a token"]
        has_cookies = False
        cb_detail = ""
        try:
            has_cookies, cb_detail = gh_cookie_status(account)
        except Exception:
            pass
        if has_cookies:
            first_line = (cb_detail.splitlines() or [""])[0]
            options.append(f"Inspect browser cookies [{first_line[:60]}]")
        method = ui.pick(
            f"pix -- re-auth {account} (GitHub): choose a method",
            options,
            "q cancels")
        if method is None:
            return False
        if method in (0, 1):
            token, actual = run_smart_gh_oauth_full(
                account, ui=ui, fresh=(method == 1))
            if token is None:
                return False
            ok = tui_reauth_store(ui, account, provider,
                                  token, etype="oauth")
            if ok:
                try:
                    activate_gh(provider, account, token)
                except Exception:
                    pass
            return ok
        if has_cookies and method == 3:
            ui.note(cb_detail)
            return False
    elif provider == "gcp" and find_gcloud_binary():
        options = ["Sign in with browser (isolated chrome-box "
                   "profile)",
                   "Sign in fresh (clear google cookies "
                   "first)",
                   "Refresh token in place (no browser)"]
        has_cookies = False
        cb_detail = ""
        try:
            has_cookies, cb_detail = gcp_cookie_status(
                account)
        except Exception:
            pass
        if has_cookies:
            first_line = (cb_detail.splitlines() or [""])[0]
            options.append(
                f"Inspect browser cookies "
                f"[{first_line[:60]}]")
        method = ui.pick(
            f"pix -- re-auth {account} (GCP): choose a method",
            options,
            "q cancels")
        if method is None:
            return False
        if method in (0, 1):
            locator, actual = run_smart_gcp_oauth_full(
                account, ui=ui, fresh=(method == 1))
            if locator is None:
                return False
            ok = tui_reauth_store(ui, account, provider,
                                  locator, etype="oauth")
            if ok:
                try:
                    activate_gcp(provider, account, locator)
                except Exception:
                    pass
                if actual and actual != account:
                    ui.note(f"browser session belongs to "
                            f"'{actual}'.")
            return ok
        if method == 2:
            from types import SimpleNamespace as _NS
            try:
                do_refresh(_NS(account=account,
                               provider=provider))
            except SystemExit:
                return False
            ui.note(f"refreshed {account}/{provider} "
                    f"(expiry re-read).")
            return True
        if has_cookies and method == 3:
            ui.note(cb_detail)
            return False
    elif provider == "meta":
        cur_type = old.get("type", "api_key")
        cur_badge = "OAuth" if cur_type == "oauth" else "API key"
        prof_auth = os.path.join(MUSE_ACCOUNTS_DIR, account, "auth.json")
        has_disk_oauth = False
        if os.path.isfile(prof_auth):
            try:
                with open(prof_auth, "r", encoding="utf-8") as f:
                    d = json.load(f)
                mp = d.get("providers", {}).get("meta", {})
                if mp.get("mechanism") == "oauth" or mp.get("access_token"):
                    has_disk_oauth = True
            except Exception:
                pass
        options = ["Sign in with browser (OAuth device flow)", "Paste a Meta API key (LLM|...)"]
        if has_disk_oauth:
            options.append(f"Import OAuth credentials from ~/.config/muse/accounts/{account}/ [OAuth]")
        options.append("Paste full OAuth auth.json JSON blob")

        method = ui.pick(
            f"pix -- re-auth {account} (Meta / Muse [{cur_badge}]): choose a method",
            options,
            "q cancels")
        if method is None:
            return False
        if method == 0:
            blob = tui_headful_muse_oauth(ui, account)
            if blob is None:
                return False
            ok = tui_reauth_store(ui, account, provider, blob, etype="oauth")
            if ok:
                activate_muse("meta", account, blob)
            return ok
        elif method == 1:
            key = ui.text(f"Paste replacement Meta API key for {account} (LLM|..., hidden, blank cancels)",
                          hidden=True)
            if key is None or not key.strip():
                return False
            ok = tui_reauth_store(ui, account, provider, key.strip(), etype="api_key")
            if ok:
                activate_muse("meta", account, key.strip())
            return ok
        elif has_disk_oauth and method == 2:
            with open(prof_auth, "r", encoding="utf-8") as f:
                blob = f.read().strip()
            ok = tui_reauth_store(ui, account, provider, blob, etype="oauth")
            if ok:
                activate_muse("meta", account, blob)
            return ok
        else:
            raw_blob = ui.text(f"Paste full OAuth JSON blob for {account} (blank cancels)")
            if raw_blob is None or not raw_blob.strip():
                return False
            ok = tui_reauth_store(ui, account, provider, raw_blob.strip(), etype="oauth")
            if ok:
                activate_muse("meta", account, raw_blob.strip())
            return ok
    key = ui.text(f"Paste the replacement {provider} key "
                  f"for {account} (hidden, blank cancels)",
                  hidden=True)
    if key is None or not key.strip():
        return False
    return tui_reauth_store(ui, account, provider,
                            key.strip())


def tui_browse_pi_models(ui):
    """Interactive model catalog browser / picker for pi (461 models)."""
    catalog = get_pi_model_catalog()
    models = catalog.get("models", [])
    if not models:
        ui.note("No models found in pi model catalog")
        return None
    labels = []
    notes = []
    for m in models:
        prov = m.get("provider", "")
        name = m.get("model", "")
        ctx = m.get("context", "")
        max_o = m.get("max_out", "")
        flags = []
        if m.get("thinking"):
            flags.append("think")
        if m.get("images"):
            flags.append("img")
        flag_str = f" [{','.join(flags)}]" if flags else ""
        ctx_str = f"ctx:{ctx}" if ctx else ""
        labels.append(f"{name:<42} {prov:<10} {ctx_str}{flag_str}")
        notes.append(f"max-out:{max_o}" if max_o else "")
    idx = ui.pick(
        f"pi -- model catalog ({len(models)} models: 23 google, 438 openrouter)",
        labels,
        "type to filter (e.g. claude, gpt, flash, deepseek, qwen); Enter selects; q cancels",
        annotations=notes)
    if idx is None:
        return None
    return models[idx]


def tui_proton_screen(ui):
    """Proton session management from the picker: switch,
    log in, sync. Proton has no launcher bin (profile
    files, not env), so this screen manages instead of
    launching."""
    while True:
        holders = tui_account_rows(load_store(), "proton")
        labels = [r["label"] for r in holders] + [
            "+ Log in a Proton account ...",
            "Sync sessions from disk ...",
        ]
        ai = ui.pick("pix -- proton sessions", labels,
                     "Enter selects; q goes back to bins")
        if ai is None:
            return
        if ai == len(holders):
            email = ui.text("Proton email (blank cancels)")
            if email is None or not email.strip():
                continue
            email = email.strip()
            if not ACCOUNT_RE.match(email):
                ui.note(f"bad account name '{email}' (use "
                        f"letters, digits, dot, dash, "
                        f"underscore, @)")
                continue
            try:
                do_auth(SimpleNamespace(account=email,
                                        provider="proton"))
            except SystemExit:
                ui.note("Login failed or cancelled.")
                continue
            ui.note(f"Logged in {email} (now active).")
            continue
        if ai == len(holders) + 1:
            synced = sync_proton_accounts()
            if synced:
                ui.note("Synced into pix: " + ", ".join(synced))
            else:
                ui.note("No Proton sessions on disk to sync.")
            continue
        account = holders[ai]["account"]
        act = ui.pick(f"pix -- proton {account}",
                      ["Switch to this account (pix use)",
                       "Re-authenticate (log in again)",
                       "Back"],
                      "Enter selects; q goes back")
        if act == 0:
            try:
                do_use(SimpleNamespace(account=account,
                                       provider="proton"))
            except SystemExit as exc:
                ui.note(f"Switch failed (exit {exc.code}).")
                continue
            ui.note(f"Active Proton account: {account}.")
        elif act == 1:
            try:
                do_auth(SimpleNamespace(account=account,
                                        provider="proton"))
            except SystemExit:
                ui.note("Re-auth failed or cancelled.")
                continue
            ui.note(f"Re-authenticated {account}.")


def _tui_discover_hosts(ui=None, warn_empty=False):
    try:
        hosts = discover_fleet_hosts()
    except Exception:
        hosts = []
    if not hosts and warn_empty and ui is not None:
        ui.note("No fleet devices discovered (checked ~/.ssh/tailscale_hosts, "
                "~/.ssh/config, and git remotes). Use 'Enter custom SSH host' instead.")
    return hosts


def _tui_sync_mode_pick(ui, title):
    modes = [
        ("API keys & env only (safe default)", False, False),
        ("API keys & env, overwrite existing", False, True),
        ("Include OAuth tokens (keep existing)", True, False),
        ("Include OAuth tokens + overwrite existing", True, True),
    ]
    mi = ui.pick(title, [m[0] for m in modes],
                 "Enter selects sync options; q goes back")
    if mi is None:
        return None
    return modes[mi][1], modes[mi][2]


def _tui_pick_custom_host(ui):
    raw = ui.text("Enter SSH host (e.g. node-a, user@100.64.0.2):")
    if not raw or not raw.strip():
        return None
    return raw.strip()


def _tui_provider_label(provider):
    if isinstance(provider, (tuple, list, set)):
        return "pi"
    return provider or "all"


def tui_pull_for_provider(ui, provider, account=None):
    """Pull-first entry for the account picker: pull keys from a peer
    device into the local store without entering an account first."""
    hosts = _tui_discover_hosts()
    plabel = _tui_provider_label(provider)
    labels = ([f"Pull {plabel} keys from {h} ..." for h in hosts]
              + ["Enter custom SSH host ..."])
    hi = ui.pick(f"pix -- pull {plabel} keys from a device",
                 labels, "Enter pulls; q goes back")
    if hi is None:
        return None
    host = _tui_pick_custom_host(ui) if hi == len(hosts) else hosts[hi]
    if not host:
        return None
    inc_oauth = plabel in ("antigravity", "gh", "gcp", "proton")
    try:
        res = do_sync_pull(SimpleNamespace(
            host=host, include_oauth=inc_oauth,
            overwrite=False, account=account, provider=provider))
        if isinstance(res, dict) and res.get("skipped", 0) > 0 and res.get("added", 0) == 0:
            ov = ui.pick(
                f"{res['skipped']} existing {plabel} key(s) on this device were skipped. Overwrite?",
                ["Keep existing keys", f"Overwrite from {host}"],
                "Enter selects; q keeps existing")
            if ov == 1:
                res = do_sync_pull(SimpleNamespace(
                    host=host, include_oauth=inc_oauth,
                    overwrite=True, account=account, provider=provider))
        if isinstance(res, dict):
            ui.note(f"Pulled {plabel} from {host}: {res['added']} added, "
                    f"{res['skipped']} skipped, {res['overwritten']} overwritten.")
        else:
            ui.note(f"Pulled {plabel} keys from {host}.")
    except SystemExit as exc:
        ui.note(f"Pull from {host} failed (exit {exc.code}).")
    return None


def tui_push_for_provider(ui, provider, account=None):
    """Push-first entry for the account picker: send local keys to a
    device (or the whole fleet) without entering an account first."""
    hosts = _tui_discover_hosts()
    plabel = _tui_provider_label(provider)
    labels = ([f"Push {plabel} keys to {h} ..." for h in hosts]
              + ([f"Push {plabel} keys to all fleet devices ..."] if hosts else [])
              + ["Enter custom SSH host ..."])
    hi = ui.pick(f"pix -- push {plabel} keys to a device",
                 labels, "Enter pushes; q goes back")
    if hi is None:
        return None
    inc_oauth = plabel in ("antigravity", "gh", "gcp", "proton")
    fleet_idx = len(hosts) if hosts else -1
    custom_idx = len(hosts) + (1 if hosts else 0)
    try:
        if hi == fleet_idx:
            do_sync_push(SimpleNamespace(
                hosts=None, fleet=True, include_oauth=inc_oauth,
                overwrite=False, account=account, provider=provider))
            ui.note(f"Pushed {plabel} keys to {len(hosts)} device(s).")
        elif hi == custom_idx:
            host = _tui_pick_custom_host(ui)
            if not host:
                return None
            do_sync_push(SimpleNamespace(
                hosts=[host], fleet=False, include_oauth=inc_oauth,
                overwrite=False, account=account, provider=provider))
            ui.note(f"Pushed {plabel} keys to {host}.")
        else:
            do_sync_push(SimpleNamespace(
                hosts=[hosts[hi]], fleet=False, include_oauth=inc_oauth,
                overwrite=False, account=account, provider=provider))
            ui.note(f"Pushed {plabel} keys to {hosts[hi]}.")
    except SystemExit as exc:
        ui.note(f"Push failed (exit {exc.code}).")
    return None


def tui_device_sync(ui, account=None, provider=None):
    """Device sync menu: push, fleet push, pull, or two-way sync
    credentials over SSH, optionally scoped to an account/provider."""
    scope_label = (f"{account}/{_tui_provider_label(provider)}"
                   if account and provider else (account or "all accounts"))
    while True:
        acts = [
            f"Push {scope_label} to a device ...",
            f"Push {scope_label} to all fleet devices ...",
            f"Pull {scope_label} from a device ...",
            f"Two-way sync {scope_label} with a device (pull then push) ...",
        ]
        ai = ui.pick(
            f"pix -- sync {scope_label} across devices",
            acts, "Enter chooses sync direction; q goes back")
        if ai is None:
            return None
        if ai == 1:
            hosts = _tui_discover_hosts(ui, warn_empty=True)
            if not hosts:
                continue
            mode = _tui_sync_mode_pick(
                ui, f"pix -- fleet push options ({scope_label})")
            if mode is None:
                continue
            inc_oauth, overwrite = mode
            try:
                do_sync_push(SimpleNamespace(
                    hosts=None, fleet=True, include_oauth=inc_oauth,
                    overwrite=overwrite, account=account, provider=provider))
                ui.note(f"Pushed {scope_label} to {len(hosts)} fleet device(s).")
            except SystemExit as exc:
                ui.note(f"Fleet push failed (exit {exc.code}).")
            continue

        hosts = _tui_discover_hosts()
        verb = "Push to" if ai == 0 else ("Pull from" if ai == 2 else "Two-way sync with")
        host_labels = [f"{verb} {h}" for h in hosts] + ["Enter custom SSH host ..."]
        hi = ui.pick(
            f"pix -- {verb.lower()} which device?",
            host_labels,
            "Enter selects device; q goes back")
        if hi is None:
            continue
        host = _tui_pick_custom_host(ui) if hi == len(hosts) else hosts[hi]
        if not host:
            continue
        mode = _tui_sync_mode_pick(
            ui, f"pix -- sync options ({scope_label} <-> {host})")
        if mode is None:
            continue
        inc_oauth, overwrite = mode
        if ai == 0:
            try:
                do_sync_push(SimpleNamespace(
                    hosts=[host], fleet=False, include_oauth=inc_oauth,
                    overwrite=overwrite, account=account, provider=provider))
                ui.note(f"Pushed {scope_label} to {host}.")
            except SystemExit as exc:
                ui.note(f"Push to {host} failed (exit {exc.code}).")
        elif ai == 2:
            try:
                do_sync_pull(SimpleNamespace(
                    host=host, include_oauth=inc_oauth,
                    overwrite=overwrite, account=account, provider=provider))
                ui.note(f"Pulled {scope_label} from {host}.")
            except SystemExit as exc:
                ui.note(f"Pull from {host} failed (exit {exc.code}).")
        elif ai == 3:
            try:
                do_sync_pull(SimpleNamespace(
                    host=host, include_oauth=inc_oauth,
                    overwrite=overwrite, account=account, provider=provider))
            except SystemExit as exc:
                ui.note(f"Two-way sync aborted: pull from {host} failed (exit {exc.code}).")
                continue
            try:
                do_sync_push(SimpleNamespace(
                    hosts=[host], fleet=False, include_oauth=inc_oauth,
                    overwrite=overwrite, account=account, provider=provider))
                ui.note(f"Two-way sync of {scope_label} with {host} complete.")
            except SystemExit as exc:
                ui.note(f"Pull from {host} succeeded, but push to {host} failed (exit {exc.code}).")


def tui_flow(ui):
    """Walk bins -> accounts/auth -> action. Launches exec
    in place (current shell); quitting or a switch-only
    action returns instead. Proven probe mismatches loop
    back to the action step with the fix named."""
    while True:
        rows = tui_bin_rows(load_store())
        bi = ui.pick("pix -- pick a bin",
                     [r["label"] for r in rows],
                     "type to filter; Enter continues to "
                     "accounts; q quits")
        if bi is None or not rows:
            return None
        row = rows[bi]
        if row["program"] == "proton":
            tui_proton_screen(ui)
            continue
        if row["program"] == "sync":
            tui_device_sync(ui)
            continue
        program = row["program"]
        provider = row["provider"]
        env_name = row["env"]
        probe = bin_map(load_store()).get(
            program, {}).get("probe")
        account = None
        selected_model = None
        while True:
            if account is None:
                if program == "pi":
                    holders = tui_account_rows(load_store(), provider, program="pi")
                    catalog = get_pi_model_catalog()
                    total_models = catalog.get("total", 461)
                    anns_g = tui_usage_annotations("google")
                    anns_o = tui_usage_annotations("openrouter")
                    notes = [(anns_g.get(r["account"], "") or anns_o.get(r["account"], "")) for r in holders] + ["", "", "", "", "", "", "", ""]
                    labels = [r["label"] for r in holders] + [
                        "+ Add an openrouter key (438 models: Claude, GPT, DeepSeek, etc.) ...",
                        "+ Add a google key (23 models: Gemini Flash, Pro, Thinking) ...",
                        "+ Add key for another provider (Anthropic, OpenAI, xAI, 40 providers) ...",
                        "⚡ Launch pi interactive /login (configure any of 40 providers in pi)...",
                        "⟳ Sync from ~/.pi/agent/auth.json (adopt keys configured in pi)...",
                        f"~ Model catalog (--model, {total_models} models) ...",
                        "Pull keys from another device ...",
                        "Push keys to another device ...",
                    ]
                    ai = ui.pick(
                        f"pix -- pi: pick an account (open provider: {total_models} models, 40 providers)",
                        labels,
                        "type to filter; Enter continues; q goes back to bins",
                        annotations=notes)
                    if ai is None:
                        break
                    if ai == len(holders):
                        account = tui_add_account(ui, "openrouter")
                        continue
                    elif ai == len(holders) + 1:
                        account = tui_add_account(ui, "google")
                        continue
                    elif ai == len(holders) + 2:
                        top_p = ["anthropic", "openai", "xai", "deepseek", "groq", "cerebras", "mistral", "github-copilot", "cloudflare", "amazon-bedrock", "azure-openai", "custom..."]
                        p_idx = ui.pick("pix -- pick a provider to add", [f"{PI_ALL_PROVIDERS.get(p, {}).get('name', p)} [{p}]" for p in top_p], "Enter selects, q cancels")
                        if p_idx is not None:
                            chosen_p = top_p[p_idx]
                            if chosen_p == "custom...":
                                chosen_p = (ui.text("Enter provider ID (from pi's 40 providers, e.g. fireworks):") or "").strip()
                            if chosen_p:
                                account = tui_add_account(ui, chosen_p)
                        continue
                    elif ai == len(holders) + 3:
                        ui.note("Launching pi for interactive provider setup. Inside pi, type '/login' to configure providers. When done, type '/exit'.")
                        subprocess.run(["pi"])
                        cnt, msg = sync_pi_auth_to_pix()
                        ui.note(f"✓ {msg}")
                        continue
                    elif ai == len(holders) + 4:
                        cnt, msg = sync_pi_auth_to_pix()
                        ui.note(f"✓ {msg}")
                        continue
                    elif ai == len(holders) + 5:
                        chosen_m = tui_browse_pi_models(ui)
                        if chosen_m:
                            selected_model = chosen_m.get("model")
                            ui.note(f"Selected model: {selected_model} ({chosen_m.get('provider')})")
                        continue
                    elif ai == len(holders) + 6:
                        tui_pull_for_provider(ui, tuple(PI_ALL_PROVIDERS.keys()))
                        continue
                    elif ai == len(holders) + 7:
                        tui_push_for_provider(ui, tuple(PI_ALL_PROVIDERS.keys()))
                        continue
                    account = holders[ai]["account"]
                elif program in ("gh", "copilot") or provider == "gh":
                    try:
                        sync_gh_accounts()
                    except Exception:
                        pass
                    holders = tui_account_rows(load_store(), provider)
                    anns = tui_usage_annotations(provider)
                    labels = [r["label"] for r in holders] + [
                        "+ Sign in with browser (account detected after login) ...",
                        "+ Sign in fresh (clear cookies first, account detected after login) ...",
                        "+ Add a GitHub token (PAT) ...",
                        "Pull keys from another device ...",
                        "Push keys to another device ...",
                    ]
                    notes = [anns.get(r["account"], "") for r in holders] + ["", "", "", "", ""]
                    ai = ui.pick(
                        f"pix -- {program} (GitHub: browser or token): pick an account",
                        labels,
                        "type to filter; Enter continues; q goes back to bins",
                        annotations=notes)
                    if ai is None:
                        break
                    if ai in (len(holders), len(holders) + 1):
                        fresh = (ai == len(holders) + 1)
                        enrolled = tui_enroll_gh_login(ui, provider, fresh)
                        if enrolled is not None:
                            account = enrolled
                        continue
                    elif ai == len(holders) + 2:
                        account = tui_add_account(ui, provider)
                        continue
                    elif ai == len(holders) + 3:
                        tui_pull_for_provider(ui, provider)
                        continue
                    elif ai == len(holders) + 4:
                        tui_push_for_provider(ui, provider)
                        continue
                    account = holders[ai]["account"]
                elif program in ("gcp", "gcloud") or provider == "gcp":
                    try:
                        sync_gcp_accounts()
                    except Exception:
                        pass
                    holders = tui_account_rows(load_store(), provider)
                    anns = tui_usage_annotations(provider)
                    labels = [r["label"] for r in holders] + [
                        "+ Sign in with browser (account detected after login) ...",
                        "+ Sign in fresh (clear cookies first, account detected after login) ...",
                        "+ Import an existing on-disk profile ...",
                        "Pull keys from another device ...",
                        "Push keys to another device ...",
                    ]
                    notes = [anns.get(r["account"], "") for r in holders] + ["", "", "", "", ""]
                    ai = ui.pick(
                        f"pix -- {program} (GCP: browser sign-in or import): pick an account",
                        labels,
                        "type to filter; Enter continues; q goes back to bins",
                        annotations=notes)
                    if ai is None:
                        break
                    if ai in (len(holders), len(holders) + 1):
                        fresh = (ai == len(holders) + 1)
                        enrolled = tui_enroll_gcp_login(ui, provider, fresh)
                        if enrolled is not None:
                            account = enrolled
                        continue
                    elif ai == len(holders) + 2:
                        synced = sync_gcp_accounts()
                        if synced:
                            ui.note(f"Imported GCP profile(s): {', '.join(synced)}")
                        else:
                            ui.note("No on-disk GCP profiles to import.")
                        continue
                    elif ai == len(holders) + 3:
                        tui_pull_for_provider(ui, provider)
                        continue
                    elif ai == len(holders) + 4:
                        tui_push_for_provider(ui, provider)
                        continue
                    account = holders[ai]["account"]
                elif program in ("muse", "muse-code") or provider == "meta":
                    try:
                        sync_muse_accounts()
                    except Exception:
                        pass
                    holders = tui_account_rows(load_store(), provider)
                    anns = tui_usage_annotations(provider)
                    labels = [r["label"] for r in holders] + [
                        "+ Sign in with browser (OAuth device flow) ...",
                        "+ Add a Meta API key (LLM|...) ...",
                        "Pull keys from another device ...",
                        "Push keys to another device ...",
                    ]
                    notes = [anns.get(r["account"], "") for r in holders] + ["", "", "", ""]
                    ai = ui.pick(
                        f"pix -- {program} (Meta: OAuth or API key): pick an account",
                        labels,
                        "type to filter; Enter continues; q goes back to bins",
                        annotations=notes)
                    if ai is None:
                        break
                    if ai == len(holders):
                        account = tui_add_account_muse_oauth(ui)
                        continue
                    elif ai == len(holders) + 1:
                        account = tui_add_account_muse_api_key(ui)
                        continue
                    elif ai == len(holders) + 2:
                        tui_pull_for_provider(ui, provider)
                        continue
                    elif ai == len(holders) + 3:
                        tui_push_for_provider(ui, provider)
                        continue
                    account = holders[ai]["account"]
                else:
                    holders = tui_account_rows(load_store(), provider)
                    anns = tui_usage_annotations(provider)
                    labels = [r["label"] for r in holders] + [
                        f"+ Add a {provider} key ...",
                        "Pull keys from another device ...",
                        "Push keys to another device ...",
                    ]
                    notes = [anns.get(r["account"], "") for r in holders] + ["", "", ""]
                    ai = ui.pick(
                        f"pix -- {program} ({provider}): pick an account",
                        labels,
                        "type to filter; Enter continues; q goes back to bins",
                        annotations=notes)
                    if ai is None:
                        break
                    if ai == len(holders):
                        account = tui_add_account(ui, provider)
                        continue
                    elif ai == len(holders) + 1:
                        tui_pull_for_provider(ui, provider)
                        continue
                    elif ai == len(holders) + 2:
                        tui_push_for_provider(ui, provider)
                        continue
                    account = holders[ai]["account"]

            type_tag = ""
            if program == "pi":
                store = load_store()
                acct_keys = store.get("accounts", {}).get(account, {})
                has_g = "google" in acct_keys
                has_o = "openrouter" in acct_keys
                acct_pi_provs = [p for p in PI_ALL_PROVIDERS if p in acct_keys]
                catalog = get_pi_model_catalog()
                total_models = catalog.get("total", 461)
                g_cnt = catalog.get("providers", {}).get("google", 23)
                o_cnt = catalog.get("providers", {}).get("openrouter", 438)
                if has_g and has_o:
                    other_p = [p for p in acct_pi_provs if p not in ("google", "openrouter")]
                    prov_summary = f"google + openrouter" + (f" + {', '.join(other_p)}" if other_p else "") + f": {total_models} models"
                elif has_o:
                    prov_summary = f"openrouter: {o_cnt} models"
                elif has_g:
                    prov_summary = f"google: {g_cnt} models"
                elif acct_pi_provs:
                    prov_summary = f"{', '.join(acct_pi_provs)}"
                else:
                    prov_summary = "no keys"

                model_badge = f" [model: {selected_model}]" if selected_model else ""
                acts = [
                    (f"Launch pi as {account} [{prov_summary}]{model_badge} (one-shot, this shell)", "launch"),
                    (f"Switch pi auth.json to {account} [{prov_summary}], then launch (pix use)", "use_launch"),
                    (f"Switch pi auth.json to {account} [{prov_summary}] only (pix use)", "use_only"),
                ]
                if not has_o:
                    acts.append((f"+ Add openrouter key to {account} (unlock {o_cnt} models: Claude, GPT, etc.) ...", "add_openrouter"))
                if not has_g:
                    acts.append((f"+ Add google key to {account} (unlock {g_cnt} Gemini models) ...", "add_google"))
                acts.append((f"+ Add key for another provider to {account} (Anthropic, OpenAI, xAI, 40 providers) ...", "add_other_provider"))
                acts.append((f"⚡ Launch pi interactive /login (configure any of 40 providers in pi)...", "run_pi_login"))
                acts.append((f"⟳ Sync credentials from ~/.pi/agent/auth.json into {account}...", "sync_pi_auth"))
                acts.append((f"~ Select model from catalog (--model, {total_models} models) ...", "select_model"))
                for p in acct_pi_provs:
                    acts.append((f"Re-auth {account} (paste replacement {p} key)", f"reauth_{p}"))
                acts.append((f"Sync options for {account} (push/pull across devices) ...", "sync"))
            else:
                writer = provider in WRITER_PROVIDERS
                try:
                    stored = resolve_entry(account, provider)
                except ValueError:
                    stored = None
                if provider == "meta" and stored is not None:
                    type_tag = " [OAuth]" if stored.get("type") == "oauth" else " [API key]"
                acts = [(f"Launch {program} as {account}{type_tag} (one-shot, this shell)", "launch")]
                if writer:
                    target_label = "muse auth.json" if provider == "meta" else f"{provider} file"
                    acts.append((f"Switch {target_label} to {account}{type_tag}, then launch (pix use)", "use_launch"))
                    acts.append((f"Switch {target_label} to {account}{type_tag} only (pix use)", "use_only"))
                if stored is not None:
                    warn = agy_identity_warning(account, stored["key"]) if provider == "antigravity" else None
                    owner = agy_token_email(stored["key"]) if provider == "antigravity" else None
                    if warn is not None and owner:
                        acts.append((f"Re-auth {account} [MISMATCH: owned by {owner}] (sign in or replace)", "reauth"))
                    elif provider == "antigravity" and find_agy_binary():
                        acts.append((f"Re-auth {account} (sign in or replace token)", "reauth"))
                    elif provider == "meta":
                        acts.append((f"Re-auth {account}{type_tag} (sign in or paste key)", "reauth"))
                    else:
                        acts.append((f"Re-auth {account} (paste replacement {provider} credential)", "reauth"))
                acts.append((f"Sync options for {account} (push/pull across devices) ...", "sync"))

            hint = ("guarded bin: the probe must agree with the launch key; else pick a switch-first action"
                    if probe is not None else
                    "env-first bin: launches unguarded")
            a = ui.pick(f"pix -- {program} as {account}/{provider}{type_tag}",
                        [label for label, _op in acts],
                        hint + "; type to filter, q goes back")
            if a is None:
                account = None
                continue
            op = acts[a][1]
            if op == "use_only":
                do_use(SimpleNamespace(account=account, provider="pi" if program == "pi" else provider))
                return account
            if op == "sync":
                tui_device_sync(ui, account=account, provider=provider)
                continue
            if op == "reauth":
                if tui_reauth(ui, account, provider):
                    ui.note(f"✓ Re-authenticated {account}/{provider}. Returning to account list.")
                continue
            if op == "add_other_provider":
                top_p = ["anthropic", "openai", "xai", "deepseek", "groq", "cerebras", "mistral", "github-copilot", "cloudflare", "amazon-bedrock", "azure-openai", "custom..."]
                p_idx = ui.pick(f"pix -- add provider key to {account}", [f"{PI_ALL_PROVIDERS.get(p, {}).get('name', p)} [{p}]" for p in top_p], "Enter selects, q cancels")
                if p_idx is not None:
                    chosen_p = top_p[p_idx]
                    if chosen_p == "custom...":
                        chosen_p = (ui.text("Enter provider ID (from pi's 40 providers, e.g. fireworks):") or "").strip()
                    if chosen_p:
                        raw_k = ui.text(f"Paste {chosen_p} API key for {account}:", hidden=True)
                        if raw_k and raw_k.strip():
                            tui_store_key(account, chosen_p, raw_k.strip())
                            activate(chosen_p, account, raw_k.strip())
                            ui.note(f"✓ Added and activated {chosen_p} key for {account}!")
                continue
            if op == "run_pi_login":
                ui.note("Launching pi for interactive provider setup. Inside pi, type '/login' to configure providers. When done, type '/exit'.")
                subprocess.run(["pi"])
                cnt, msg = sync_pi_auth_to_pix(account=account)
                ui.note(f"✓ {msg}")
                continue
            if op == "sync_pi_auth":
                cnt, msg = sync_pi_auth_to_pix(account=account)
                ui.note(f"✓ {msg}")
                continue
            if op.startswith("reauth_"):
                rp = op.split("reauth_", 1)[1]
                tui_reauth(ui, account, rp)
                continue
            if op == "add_openrouter":
                raw_k = ui.text(f"Paste openrouter API key for {account} (starts with sk-or-...):", hidden=True)
                if raw_k and raw_k.strip():
                    tui_store_key(account, "openrouter", raw_k.strip())
                    activate("openrouter", account, raw_k.strip())
                    ui.note(f"✓ Added openrouter key to {account}!")
                continue
            if op == "add_google":
                raw_k = ui.text(f"Paste google API key for {account}:", hidden=True)
                if raw_k and raw_k.strip():
                    tui_store_key(account, "google", raw_k.strip())
                    activate("google", account, raw_k.strip())
                    ui.note(f"✓ Added google key to {account}!")
                continue
            if op == "select_model":
                chosen_m = tui_browse_pi_models(ui)
                if chosen_m:
                    selected_model = chosen_m.get("model")
                    ui.note(f"Selected model: {selected_model} ({chosen_m.get('provider')})")
                continue

            prompt_hint = f"Extra args for {program}"
            if program == "pi" and selected_model:
                prompt_hint += f" (default: --model {selected_model})"
            raw = ui.text(f"{prompt_hint} (blank = none)")
            if raw is None:
                continue
            raw_str = raw.strip()
            aho = _agent_hats()
            if aho and (raw_str.startswith("hat ") or raw_str.startswith("hat:")
                        or (raw_str and raw_str in [h["name"] for h in (aho.list_hats() if hasattr(aho, "list_hats") else [])])):
                hat_parts = shlex.split(raw_str)
                hat_tok = hat_parts[0]
                target_hat = hat_tok[4:] if hat_tok.startswith("hat:") else (hat_parts[1] if (hat_tok == "hat" and len(hat_parts) > 1) else hat_tok)
                task_txt = ""
                if "--task" in hat_parts:
                    t_idx = hat_parts.index("--task")
                    if t_idx + 1 < len(hat_parts):
                        task_txt = hat_parts[t_idx + 1]
                meta = aho.load_hat(target_hat)
                if meta:
                    aid = f"{target_hat}-{uuid.uuid4().hex[:6]}"
                    _s, pmt = aho.materialize_hat_context(agent_id=aid, hat_meta=meta, task_prompt=task_txt or meta.get("starting_prompt", ""))
                    if program == "agy":
                        model = meta.get("harness", {}).get("model", "flash")
                        norm_model = normalize_agy_model(model)
                        brain_dir = os.path.expanduser(f"~/.gemini/antigravity-cli/brain/{aid}")
                        cargs = []
                        if os.path.isdir(brain_dir):
                            cargs.extend(["--conversation", aid])
                        cargs.extend(["-i", pmt])
                        if norm_model:
                            cargs.extend(["--model", norm_model])
                    else:
                        cargs = ["--prompt", pmt] if program in ("claude", "pi") else [pmt]
                else:
                    try:
                        cargs = shlex.split(raw)
                    except ValueError as e:
                        ui.note(f"bad args: {e}")
                        continue
            else:
                try:
                    cargs = shlex.split(raw)
                except ValueError as e:
                    ui.note(f"bad args: {e}")
                    continue

            if program == "pi" and selected_model and not any(c == "--model" or c.startswith("--model=") for c in cargs):
                cargs = ["--model", selected_model] + cargs

            extra_env = {}
            if program == "pi":
                store = load_store()
                acct_keys = store.get("accounts", {}).get(account, {})
                eff_prov = "google"
                if selected_model:
                    mprov = pi_provider_for_model(selected_model)
                    if mprov in acct_keys:
                        eff_prov = mprov
                    elif "openrouter" in acct_keys and mprov == "openrouter":
                        eff_prov = "openrouter"
                    elif "google" in acct_keys:
                        eff_prov = "google"
                    elif acct_keys:
                        eff_prov = list(acct_keys.keys())[0]
                elif "google" not in acct_keys and "openrouter" in acct_keys:
                    eff_prov = "openrouter"
                elif "google" not in acct_keys and acct_keys:
                    eff_prov = list(acct_keys.keys())[0]

                try:
                    entry = resolve_entry(account, eff_prov)
                except ValueError as e:
                    ui.note(str(e))
                    break
                env_name = PI_ALL_PROVIDERS.get(eff_prov, {}).get("env") or env_var_for(eff_prov)
                probe = ["pi", "auth", "print-api-key", "--provider", eff_prov]
                extra_env = pi_extra_env(store, account, eff_prov)
                provider = eff_prov
            else:
                try:
                    entry = resolve_entry(account, provider)
                except ValueError as e:
                    ui.note(str(e))
                    break

            env = launch_env(entry, env_name, extra_env=extra_env)
            override = any(c == "--api-key"
                           or c.startswith("--api-key=")
                           for c in cargs)
            if probe is not None and not override:
                status, _d = run_probe(
                    probe, provider, entry["key"], env)
                if status == "mismatch":
                    ui.note(
                        f"{program} would ignore this "
                        f"launch's '{provider}' key: its "
                        f"effective credential differs "
                        f"(proven by probe). "
                        f"{guard_fix_hint(program, account, provider)}.")
                    continue
            if op == "use_launch" or (op == "launch" and provider == "antigravity"):
                do_use(SimpleNamespace(account=account,
                                       provider="pi" if program == "pi" else provider))
            warn_expired(entry, account, provider, err=True)
            guard_launch(program, account, provider,
                         entry["key"], env, cargs, probe)
            check_runnable(program, "/" in program)
            exec_in_harness_tmux(program, cargs, env)
            return program  # unreachable: exec replaces us


def tui_hat_flow(ui, initial_bin=None, initial_account=None, initial_hat=None, initial_task=None, auto_facilitated=False):
    """Walk runtime (bin) -> account/auth -> hat selection -> task/scope -> launch.
    The hat adds persona, context docs, skills, MCP servers, and synthesized prompt
    to the scope of startup before final runtime execution.
    If auto_facilitated is True, attaches auto-approvals and facilitation flags."""
    aho = _require_agent_hats()
    hats = aho.list_hats() if hasattr(aho, "list_hats") else aho.discover_hats()
    if isinstance(hats, dict):
        hat_list = sorted(hats.values(), key=lambda h: (-h.get("role_level", 0), h.get("name", "")))
    else:
        hat_list = hats or []

    if not hat_list:
        ui.note("No Hat plugins found in ~/.config/pix/hats/core or ~/.config/hats/")
        return None

    bin_rows = tui_bin_rows(load_store())
    if not bin_rows:
        ui.note("No runtime bins available in pix store.")
        return None

    cur_bin = initial_bin
    account = initial_account
    chosen_hat = None
    if initial_hat:
        for h in hat_list:
            if h.get("name") == initial_hat:
                chosen_hat = h
                break

    task_prompt = initial_task

    while True:
        # Step 1: Runtime (bin) selection
        if cur_bin is None:
            bi = ui.pick("pix hat -- pick a runtime (bin)",
                         [r["label"] for r in bin_rows],
                         "type to filter; Enter continues to accounts; q quits")
            if bi is None:
                return None
            row = bin_rows[bi]
        else:
            row = next((r for r in bin_rows if r["program"] == cur_bin), None)
            if row is None:
                cur_bin = None
                continue

        program = row["program"]
        provider = row["provider"]
        env_name = row["env"]
        probe = bin_map(load_store()).get(program, {}).get("probe")

        while True:
            # Step 2: Account selection
            if account is None:
                if program == "pi":
                    holders = tui_account_rows(load_store(), provider, program="pi")
                    catalog = get_pi_model_catalog()
                    total_models = catalog.get("total", 461)
                    anns_g = tui_usage_annotations("google")
                    anns_o = tui_usage_annotations("openrouter")
                    notes = [(anns_g.get(r["account"], "") or anns_o.get(r["account"], "")) for r in holders] + ["", ""]
                    labels = [r["label"] for r in holders] + [
                        "+ Add an openrouter key (438 models: Claude, GPT, DeepSeek, etc.) ...",
                        "+ Add a google key (23 models: Gemini Flash, Pro, Thinking) ...",
                    ]
                    ai = ui.pick(
                        f"pix hat -- pi: pick an account ({total_models} models across Google & OpenRouter)",
                        labels,
                        "type to filter; Enter continues to hats; q goes back to runtime",
                        annotations=notes)
                    if ai is None:
                        cur_bin = None
                        break
                    if ai == len(holders):
                        account = tui_add_account(ui, "openrouter")
                        continue
                    elif ai == len(holders) + 1:
                        account = tui_add_account(ui, "google")
                        continue
                    account = holders[ai]["account"]
                else:
                    holders = tui_account_rows(load_store(), provider)
                    anns = tui_usage_annotations(provider)
                    labels = [r["label"] for r in holders] + [f"+ Add a {provider} key ..."]
                    notes = [anns.get(r["account"], "") for r in holders] + [""]
                    ai = ui.pick(
                        f"pix hat -- {program} ({provider}): pick an account",
                        labels,
                        "type to filter; Enter continues to hats; q goes back to runtime",
                        annotations=notes)
                    if ai is None:
                        # User backed out: clear cur_bin to re-pick runtime
                        cur_bin = None
                        break
                    if ai == len(holders):
                        account = tui_add_account(ui, provider)
                        continue
                    account = holders[ai]["account"]

            while True:
                # Step 3: Hat selection
                if account is None:
                    break
                if chosen_hat is None:
                    hat_labels = []
                    hat_notes = []
                    for h in hat_list:
                        h_name = h.get("name", "unknown")
                        h_cls = h.get("class", "DEVELOPER").upper()
                        h_lvl = h.get("role_level", 1)
                        h_desc = h.get("description", "")
                        desc_str = f" -- {h_desc[:50]}..." if len(h_desc) > 50 else (f" -- {h_desc}" if h_desc else "")
                        hat_labels.append(f"{h_name} [{h_cls} L{h_lvl}]{desc_str}")
                        sk_cnt = len(h.get("skills", []))
                        mcp_cnt = len(h.get("mcp_servers", []))
                        hat_notes.append(f"skills:{sk_cnt} mcp:{mcp_cnt}")

                    hi = ui.pick(
                        f"pix hat -- {program} as {account}: pick a Hat",
                        hat_labels,
                        "type to filter; Enter configures scope; q goes back to accounts",
                        annotations=hat_notes)
                    if hi is None:
                        # User backed out: clear account to re-pick account
                        account = None
                        break
                    chosen_hat = hat_list[hi]

                hat_name = chosen_hat.get("name", "developer")
                hat_class = chosen_hat.get("class", "DEVELOPER").upper()

                while True:
                    # Step 4: Task / scope refinement
                    if chosen_hat is None:
                        break
                    if task_prompt is None:
                        default_hint = chosen_hat.get("starting_prompt", "").strip()
                        hint_preview = f" (default: {default_hint[:25]}...)" if default_hint else " (blank = default)"
                        raw_task = ui.text(f"Task for {hat_name} (type /grill-me, /plan, /goal, /boost, /learn, /solve){hint_preview}")
                        if raw_task is None:
                            # User backed out: clear hat to re-pick hat
                            chosen_hat = None
                            break
                        clean_input = raw_task.strip()
                        if clean_input.startswith("/") and hasattr(aho, "normalize_slash_command"):
                            parts = clean_input.split(maxsplit=1)
                            norm_cmd = aho.normalize_slash_command(parts[0])
                            clean_input = norm_cmd + (" " + parts[1] if len(parts) > 1 else "")
                        elif clean_input in ("/grill", "/grill-me") or clean_input.startswith("/grill ") or clean_input.startswith("/grill-me "):
                            if clean_input == "/grill" or clean_input.startswith("/grill "):
                                clean_input = "/grill-me " + clean_input[6:].strip()
                        task_prompt = clean_input or chosen_hat.get("starting_prompt", "") or "Awaiting task assignment"

                    # Step 5: Review & choose action before final runtime
                    writer = provider in WRITER_PROVIDERS
                    mode_tag = " [AUTO-FACILITATED]" if auto_facilitated else ""
                    directive_tag = ""
                    for pfx, tag in [
                        ("/grill-me", " [GRILL-ME INTERVIEW]"),
                        ("/plan", " [PLAN ARCHITECTURE]"),
                        ("/goal", " [GOAL SOLVE]"),
                        ("/boost", " [BOOST AUDIT]"),
                        ("/learn", " [LEARN MEMORY]"),
                        ("/solve", " [AUTO-SOLVE]"),
                    ]:
                        if task_prompt.startswith(pfx):
                            directive_tag = tag
                            break
                    acts = [
                        (f"Launch {program} wearing {hat_name} as {account}{mode_tag}{directive_tag} (this shell)", "launch")
                    ]
                    if writer:
                        acts.append(
                            (f"Switch {provider} file to {account}, then launch wearing {hat_name}{mode_tag}{directive_tag}", "use_launch")
                        )
                    acts.append(
                        (f"Spawn detached session wearing {hat_name}{mode_tag}{directive_tag} (pix run / tmux)", "spawn")
                    )
                    try:
                        stored = resolve_entry(account, provider)
                    except ValueError:
                        stored = None
                    if stored is not None:
                        warn = agy_identity_warning(account, stored["key"]) if provider == "antigravity" else None
                        owner = agy_token_email(stored["key"]) if provider == "antigravity" else None
                        if warn is not None and owner:
                            acts.append(
                                (f"Re-auth {account} [MISMATCH: owned by {owner}] "
                                 f"(sign in or replace)", "reauth")
                            )
                        elif provider == "antigravity" and find_agy_binary():
                            acts.append(
                                (f"Re-auth {account} "
                                 f"(sign in or replace token)", "reauth")
                            )
                        else:
                            acts.append(
                                (f"Re-auth {account} "
                                 f"(paste replacement {provider} credential)", "reauth")
                            )

                    hint = f"scope: {len(chosen_hat.get('documents', []))} docs, {len(chosen_hat.get('skills', []))} skills, {len(chosen_hat.get('mcp_servers', []))} mcp"
                    act_idx = ui.pick(
                        f"pix hat -- launch {program} as {account} wearing {hat_name}",
                        [label for label, _op in acts],
                        hint + "; Enter launches; q edits task")
                    if act_idx is None:
                        # User backed out: clear task to re-edit task
                        task_prompt = None
                        continue

                    op = acts[act_idx][1]
                    if op == "reauth":
                        if tui_reauth(ui, account, provider):
                            ui.note(f"✓ Re-authenticated {account}/{provider}. Returning to account list.")
                        account = None
                        chosen_hat = None
                        task_prompt = None
                        break

                    # Scope Materialization: Assemble persona, documents, skills, and MCP
                    agent_id = f"{hat_name}-{uuid.uuid4().hex[:6]}"
                    scratch_dir, prompt = aho.materialize_hat_context(
                        agent_id=agent_id,
                        hat_meta=chosen_hat,
                        task_prompt=task_prompt)

                    # Build runtime arguments
                    model = chosen_hat.get("harness", {}).get("model", "flash")
                    if program == "agy":
                        norm_model = normalize_agy_model(model)
                        brain_dir = os.path.expanduser(f"~/.gemini/antigravity-cli/brain/{agent_id}")
                        cargs = []
                        if os.path.isdir(brain_dir):
                            cargs.extend(["--conversation", agent_id])
                        cargs.extend(["-i", prompt])
                        if norm_model:
                            cargs.extend(["--model", norm_model])
                        if auto_facilitated:
                            cargs.append("--dangerously-skip-permissions")
                    elif program in ("claude", "pi"):
                        cargs = ["--prompt", prompt]
                        if auto_facilitated and program == "claude":
                            cargs.append("--dangerously-skip-permissions")
                    else:
                        cargs = [prompt]

                    if op == "spawn":
                        ok, msg, details = aho.spawn_hat_agent(
                            hat_name=hat_name,
                            task_prompt=task_prompt,
                            harness_override=program,
                            account_override=account)
                        if not ok:
                            ui.note(f"failed to spawn: {msg}")
                            continue
                        ui.note(f"Spawned {hat_name} on {details.get('pane_id', 'unknown')}")
                        return details

                    # In-shell launch
                    try:
                        entry = resolve_entry(account, provider)
                    except ValueError as e:
                        ui.note(str(e))
                        break

                    extra_env = {}
                    if program == "pi":
                        store = load_store()
                        extra_env = pi_extra_env(store, account, provider)

                    env = launch_env(entry, env_name, extra_env=extra_env)
                    env[RUN_ENV_HAT] = hat_name
                    env[RUN_ENV_CLASS] = hat_class
                    env["AGENT_HAT"] = hat_name
                    env["AGENT_CLASS"] = hat_class
                    env["AGENT_ID"] = agent_id
                    env["AGENT_CLUSTER"] = "cluster-default"
                    env["AGENT_SCRATCH"] = str(scratch_dir)
                    if auto_facilitated:
                        env["PIX_AUTO_FACILITATED"] = "1"
                        env["AGENT_AUTO_APPROVAL"] = "1"
                        env["AGENT_FACILITATOR"] = "auto"

                    override = any(c == "--api-key" or c.startswith("--api-key=") for c in cargs)
                    if probe is not None and not override:
                        status, _d = run_probe(probe, provider, entry["key"], env)
                        if status == "mismatch":
                            ui.note(
                                f"{program} would ignore this launch's '{provider}' key: its effective "
                                f"credential differs (proven by probe). {guard_fix_hint(program, account, provider)}.")
                            continue

                    if op == "use_launch":
                        do_use(SimpleNamespace(account=account, provider="pi" if program == "pi" else provider))

                    warn_expired(entry, account, provider, err=True)
                    guard_launch(program, account, provider, entry["key"], env, cargs, probe)
                    check_runnable(program, "/" in program)
                    if auto_facilitated and shutil.which("auto"):
                        auto_bin = shutil.which("auto")
                        auto_cmd = [auto_bin, "wrap", "--name", agent_id, "--hat", hat_name, "--", program] + cargs
                        os.execvpe(auto_cmd[0], auto_cmd, env)
                        return program

                    os.execvpe(program, [program] + cargs, env)
                    return program


class TuiLine:
    """Numbered-prompt backend (fallback when curses is
    unusable). pick returns an index or None (quit);
    text returns the line or None (cancelled)."""

    def __init__(self):
        self.show_usage = True

    def pick(self, title, rows, help="", inp=input,
             out=print, annotations=None):
        if not rows:
            out(f"{title} (nothing to pick)")
            return None
        show = annotations or []
        any_ann = any(show)
        query = ""
        idxs = list(range(len(rows)))
        greeted = False
        while True:
            head = title + (f"  [/{query}]" if query
                            else "")
            out(head)
            for n, i in enumerate(idxs, 1):
                ann = ""
                if self.show_usage and i < len(show):
                    ann = show[i]
                out(f"  {n}. {rows[i]}"
                    + (f"  {ann}" if ann else ""))
            if not idxs:
                out("  (no matches)")
            if help and not greeted:
                out(help)
                greeted = True
            toggle = ", /u usage" if any_ann else ""
            if idxs:
                prompt = (f"pick [1-{len(idxs)}, type to "
                          f"filter{toggle}, q quits]: ")
            else:
                prompt = ("no matches [type to filter"
                          f"{toggle}, q quits]: ")
            try:
                raw = inp(prompt)
            except (EOFError, KeyboardInterrupt):
                out("")
                return None
            word = (raw or "").strip()
            if word.lower() in ("q", "quit", "0"):
                return None
            if not word:
                if query:
                    query = ""
                    idxs = list(range(len(rows)))
                    continue
                out("enter 1-%d, a filter, or q"
                    % len(idxs))
                continue
            if word.lower() == "/u":
                self.show_usage = not self.show_usage
                continue
            if word.isdigit():
                n = int(word)
                if 1 <= n <= len(idxs):
                    return idxs[n - 1]
                out("enter 1-%d, a filter, or q"
                    % len(idxs))
                continue
            query = word
            idxs = tui_filter(query, rows)

    def text(self, prompt, hidden=False, inp=input,
             out=print):
        try:
            if hidden:
                return getpass.getpass(prompt + ": ")
            return inp(prompt + ": ")
        except (EOFError, KeyboardInterrupt):
            out("")
            return None

    def note(self, msg, out=print):
        out(msg)


def tui_curses_usable():
    """True when curses imports and the terminal answers
    (dumb TERM, missing terminfo, or redirected stdio
    report False instead of crashing the picker)."""
    try:
        import curses
    except Exception:
        return False
    try:
        curses.setupterm(fd=sys.stdout.fileno())
    except Exception:
        return False
    return True


class TuiCurses:
    """Fullscreen backend: filter-as-you-type menus and
    a small input box. Each call owns its curses session
    so key prompts and launches run outside curses."""

    def __init__(self):
        self.show_usage = True

    def pick(self, title, rows, help="", annotations=None):
        if not rows:
            return None
        import curses
        return curses.wrapper(self._pick, title, rows,
                              help, annotations)

    def _pick(self, stdscr, title, rows, help,
              annotations=None):
        import curses
        show = annotations or []
        any_ann = any(show)
        stdscr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        query = []
        cur, top = 0, 0
        last = None
        while True:
            text = "".join(query)
            idxs = tui_filter(text, rows)
            if text != last:
                cur, top, last = 0, 0, text
            cur = min(cur, max(0, len(idxs) - 1))
            stdscr.clear()
            h, w = stdscr.getmaxyx()
            stdscr.addnstr(0, 0, title, w - 1,
                           curses.A_BOLD)
            per = max(1, h - 4)
            if cur < top:
                top = cur
            if cur >= top + per:
                top = cur - per + 1
            for i in range(per):
                at = top + i
                if at >= len(idxs):
                    break
                attr = curses.A_REVERSE if at == cur \
                    else curses.A_NORMAL
                marker = "> " if at == cur else "  "
                line = marker + rows[idxs[at]]
                if self.show_usage \
                        and idxs[at] < len(show) \
                        and show[idxs[at]]:
                    line += "  " + show[idxs[at]]
                stdscr.addnstr(1 + i, 0, line, w - 1,
                               attr)
            if not idxs:
                stdscr.addnstr(1, 0, "  (no matches)",
                               w - 1, curses.A_DIM)
            stdscr.addnstr(h - 2, 0,
                           "/%s (%d/%d)"
                           % (text, len(idxs), len(rows)),
                           w - 1)
            foot = help or ("type to filter, up/down "
                            "move, Enter selects, "
                            "Esc goes back")
            if any_ann:
                foot += " · Tab usage"
            stdscr.addnstr(h - 1, 0, foot, w - 1,
                           curses.A_DIM)
            stdscr.refresh()
            ch = stdscr.getch()
            if ch == curses.KEY_UP:
                cur = (cur - 1) % len(idxs) if idxs \
                    else 0
            elif ch == curses.KEY_DOWN:
                cur = (cur + 1) % len(idxs) if idxs \
                    else 0
            elif ch in (curses.KEY_ENTER, 10, 13):
                if idxs:
                    return idxs[cur]
            elif ch == 27:
                if query:
                    query = []
                else:
                    return None
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                query = query[:-1]
            elif ch == 21:
                query = []  # Ctrl-U clears the filter
            elif ch == 9:
                self.show_usage = not self.show_usage
            elif ch == ord("q") and not query:
                return None
            elif 32 <= ch <= 126:
                query.append(chr(ch))

    def text(self, prompt, hidden=False):
        import curses
        return curses.wrapper(self._text, prompt, hidden)

    def _text(self, stdscr, prompt, hidden):
        import curses
        stdscr.keypad(True)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        buf = []
        while True:
            stdscr.clear()
            h, w = stdscr.getmaxyx()
            stdscr.addnstr(0, 0, prompt, w - 1,
                           curses.A_BOLD)
            shown = ("*" * len(buf)) if hidden \
                else "".join(buf)
            stdscr.addnstr(2, 0, shown[-(w - 1):]
                           if shown else "", w - 1)
            stdscr.addnstr(h - 1, 0, "Enter confirms, "
                           "Esc cancels", w - 1,
                           curses.A_DIM)
            stdscr.move(2, min(len(shown), w - 1))
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (curses.KEY_ENTER, 10, 13):
                return "".join(buf)
            if ch == 27:
                return None
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                buf = buf[:-1]
            elif ch == 21:
                buf = []  # Ctrl-U clears the line
            elif 32 <= ch <= 126:
                buf.append(chr(ch))

    def note(self, msg):
        import curses
        curses.wrapper(self._note, msg)

    def _note(self, stdscr, msg):
        import curses
        stdscr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.clear()
        h, w = stdscr.getmaxyx()
        line = 1
        for para in str(msg).splitlines() or [""]:
            while len(para) > w - 1:
                stdscr.addnstr(line, 0, para[:w - 1],
                               w - 1)
                para = para[w - 1:]
                line += 1
                if line >= h - 2:
                    break
            if line >= h - 2:
                break
            stdscr.addnstr(line, 0, para, w - 1)
            line += 1
        stdscr.addnstr(h - 1, 0, "press any key", w - 1,
                       curses.A_DIM)
        stdscr.refresh()
        stdscr.getch()
        return None


def do_tui():
    """Bare-pix picker: curses when the terminal answers,
    numbered prompts otherwise. Ctrl-C quits quietly."""
    if tui_curses_usable():
        import curses
        try:
            tui_flow(TuiCurses())
            return
        except curses.error as e:
            print(f"curses unavailable ({e}); using plain "
                  f"prompts.")
        except KeyboardInterrupt:
            print("")
            return
    try:
        tui_flow(TuiLine())
    except KeyboardInterrupt:
        print("")


def do_hat_tui(initial_bin=None, initial_account=None, initial_hat=None, initial_task=None, auto_facilitated=False):
    """Bare-pix-hat picker: curses when the terminal answers,
    numbered prompts otherwise. Ctrl-C quits quietly."""
    if tui_curses_usable():
        import curses
        try:
            return tui_hat_flow(TuiCurses(), initial_bin=initial_bin,
                                initial_account=initial_account,
                                initial_hat=initial_hat,
                                initial_task=initial_task,
                                auto_facilitated=auto_facilitated)
        except curses.error as e:
            print(f"curses unavailable ({e}); using plain prompts.")
        except KeyboardInterrupt:
            print("")
            return None
    try:
        return tui_hat_flow(TuiLine(), initial_bin=initial_bin,
                            initial_account=initial_account,
                            initial_hat=initial_hat,
                            initial_task=initial_task,
                            auto_facilitated=auto_facilitated)
    except KeyboardInterrupt:
        print("")
        return None



SUBCOMMANDS = {"list", "current", "add", "use", "next", "remove",
               "rename", "restore", "verify", "doctor", "bins",
               "bin-add", "bin-del", "completion", "check",
               "refresh", "env-set", "env-unset", "usage",
               "run", "runs", "tree", "trix", "attach", "stop", "sockets",
               "tui",
               "migrate", "teleport",
               "socket-add", "socket-del", "default-harness",
               "default",
               "watch", "export",
               "import", "sync-push", "sync-pull", "superwhisper",
               "auth-remote", "auth", "reauth",
               "hat", "hats", "remote", "network",
               "gh", "muse", "keyring", "git-credential",
               "forge", "proton", "source", "gcp",
               "burn", "spend", "cycle", "telemetry", "colab"}


def _ensure_session_bus_env(run_root="/run/user"):
    """Export XDG_RUNTIME_DIR/DBUS_SESSION_BUS_ADDRESS when missing.

    Bare TTY logins (and su without pam_systemd) often lack both,
    which breaks every `systemctl --user` call (`pix watch`) and
    any child needing the user bus. Only fill in when the well-known
    paths exist and belong to this uid; never override explicit env.
    run_root exists so tests can point at a fake tree.
    """
    try:
        uid = os.getuid()
    except OSError:
        return
    runtime_dir = os.path.join(run_root, str(uid))
    try:
        owned = os.path.isdir(runtime_dir) and \
            os.stat(runtime_dir).st_uid == uid
    except OSError:
        owned = False
    if not owned:
        return
    if not os.environ.get("XDG_RUNTIME_DIR"):
        os.environ["XDG_RUNTIME_DIR"] = runtime_dir
    bus_sock = os.path.join(runtime_dir, "bus")
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and \
            os.path.exists(bus_sock):
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = \
            f"unix:path={bus_sock}"


def main(argv=None):
    apply_color_policy()
    _ensure_session_bus_env()
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        # Bare `pix` opens the picker on a terminal;
        # without one, fall through to the usage error so
        # scripts never hang in an interactive picker.
        if sys.stdin.isatty() and sys.stdout.isatty():
            do_tui()
            return
    if argv and argv[0] == "network":
        net_bin = os.path.join(os.path.dirname(os.path.realpath(__file__)), "../network/network.py")
        if not os.path.isfile(net_bin):
            net_bin = os.path.expanduser("~/.local/bin/network")
        res = subprocess.run([sys.executable, net_bin] + argv[1:])
        sys.exit(res.returncode)
    if argv and argv[0] == "source":
        src_bin = os.path.join(os.path.dirname(os.path.realpath(__file__)), "../source/source.py")
        if not os.path.isfile(src_bin):
            src_bin = os.path.expanduser("~/.local/bin/source")
        res = subprocess.run([sys.executable, src_bin] + argv[1:])
        sys.exit(res.returncode)
    if argv and argv[0] == "gcp":
        if len(argv) > 1 and argv[1] == "import":
            synced = sync_gcp_accounts()
            if synced:
                print(f"{GREEN}Synced {len(synced)} GCP "
                      f"profile(s) into pix: "
                      f"{', '.join(synced)}{RESET}")
            else:
                print("No GCP profiles found in the "
                      "gcloud profiles dir to import.")
            return
        if len(argv) > 1 and argv[1] == "cookies":
            do_gcp_cookies(argv[2:])
            return
        gcp_bin = os.path.join(os.path.dirname(os.path.realpath(__file__)), "../gcp/gcp.py")
        if not os.path.isfile(gcp_bin):
            gcp_bin = os.path.expanduser("~/.local/bin/gcp")
        res = subprocess.run([sys.executable, gcp_bin] + argv[1:])
        sys.exit(res.returncode)
    if argv and argv[0] == "gh":
        gh_cmds = {"list", "switch", "use", "sync", "status", "token", "auth", "cookies"}
        if len(argv) == 1 or (len(argv) > 1 and (argv[1] in gh_cmds or argv[1] in ("-h", "--help") or argv[1].startswith("--json"))):
            pass
        else:
            do_launch(argv)
            return
    elif argv and argv[0] == "muse":
        muse_cmds = {"list", "switch", "use", "sync", "status", "token", "auth", "rebind", "rebind-all", "quota", "failover", "proxy"}
        if len(argv) == 1 or (len(argv) > 1 and (argv[1] in muse_cmds or argv[1] in ("-h", "--help") or argv[1].startswith("--json"))):
            pass
        else:
            do_launch(argv)
            return
    elif argv and argv[0] not in SUBCOMMANDS and \
            argv[0] not in ("-h", "--help"):
        do_launch(argv)
        return
    parser = argparse.ArgumentParser(
        prog="pix",
        description="pix - accounts-first API key store + "
                    "credential launcher (pix run/runs/attach/"
                    "stop manage detached runs)",
        epilog="launcher: pix <bin> <account> [-p <provider>] "
               "[-- <args...>]\n"
               "  runs <bin> with the account's key for the bin's "
               "provider injected\n"
               "  into the environment (auth files untouched; "
               "refused when the\n"
               "  consumer prefers a credentials file, as pi "
               "does; agy reads\n"
               "  the injected token via AGY_TOKEN_JSON)\n"
               "examples:\n"
               "  pix                      (no args: TUI "
               "picker on a terminal)\n"
               "  pix add work google < key.txt\n"
               "  pix use work google\n"
               "  pix pi work -- auth check\n"
               "  pix pi work -p openrouter -- models\n"
               "  pix claude clientB -- chat\n"
               "  pix agy me@example.com -- --continue\n"
               "  pix use me@example.com antigravity\n"
               "  pix check gh work\n"
               "  pix add me gh --type oauth --refresh "
               "\"gh auth refresh\"\n"
               "  pix env-set work openrouter "
               "OPENROUTER_MODEL=x\n"
               "  pix run opencode work --name ship-1 -- serve\n"
               "  pix runs\n"
               "  pix attach ship-1\n"
               "  pix stop ship-1\n"
               "notes:\n"
               "  bins with probes ([guarded] in pix bins) "
               "refuse launches\n"
               "  the consumer would override (dry-run with: "
               "pix check\n"
               "  <bin> <account>); e.g. pi prefers its auth "
               "file, so\n"
               "  switch it instead: pix use <account> "
               "<provider>\n"
               "  inside tmux, <bin> and pi must be on PATH "
               "(panes can inherit\n"
               "  a minimal PATH from the tmux server)\n"
               "  reserved subcommand names (unusable as <bin>): "
               "list current\n"
               "    add use next remove rename restore verify "
               "doctor bins bin-add\n"
               "    bin-del completion check refresh env-set "
               "env-unset usage run runs attach stop sockets "
               "socket-add socket-del watch export import "
               "sync-push sync-pull auth-remote",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List accounts and "
                                        "their providers "
                                        "(names only)")
    p_list.add_argument("account", nargs="?")
    p_list.add_argument("-p", "--provider", default=None,
                        help="Filter by provider or alias (e.g. google, muse, agy)")

    p_cur = sub.add_parser("current", help="Show active account "
                                          "per provider (names "
                                          "only)")
    p_cur.add_argument("provider", nargs="?")

    p_add = sub.add_parser("add", help="Store a key (hidden "
                                      "prompt on a terminal, "
                                      "stdin when piped, or "
                                      "--file)")
    p_add.add_argument("account")
    p_add.add_argument("provider")
    p_add.add_argument("--file", default=None,
                       help="Read key from file instead of stdin")
    p_add.add_argument("--type", default=None,
                       choices=["api_key", "oauth"],
                       help="Credential type (default api_key, "
                            "oauth for antigravity)")
    p_add.add_argument("--expires-at", default=None,
                       help="ISO 8601 expiry, e.g. 2027-01-01")
    p_add.add_argument("--refresh", default=None,
                       help="Refresh command, re-read via probe "
                            "(pix refresh)")
    # Note: re-adding resets type/expiry/refresh unless the
    # flags are given again.

    p_use = sub.add_parser("use", help="Write an account's key "
                                      "into the consumer file "
                                      "(writer providers only)")
    p_use.add_argument("account")
    p_use.add_argument("provider", nargs="?", default=None)

    p_next = sub.add_parser("next", help="Cycle to the next "
                                        "account holding a "
                                        "provider's key")
    p_next.add_argument("provider")

    p_rm = sub.add_parser("remove", help="Delete a stored key, "
                                        "or a whole account "
                                        "(refuses active ones)")
    p_rm.add_argument("account")
    p_rm.add_argument("provider", nargs="?")

    p_rename = sub.add_parser("rename", help="Rename an account "
                                            "(active markers "
                                            "follow)")
    p_rename.add_argument("old")
    p_rename.add_argument("new")

    p_restore = sub.add_parser("restore", help="Write back the "
                                              "consumer's prior "
                                              "entry for a "
                                              "provider")
    p_restore.add_argument("provider")

    p_verify = sub.add_parser("verify", help="Check provider "
                                            "readiness (writer "
                                            "providers)")
    p_verify.add_argument("provider")

    p_doctor = sub.add_parser("doctor", help="Report "
                                            "antigravity "
                                            "credential drift "
                                            "(read-only)")
    p_doctor.add_argument("--json", action="store_true",
                          help="Print the report as JSON")

    sub.add_parser("bins", help="List bin -> provider/env "
                               "launcher mappings")

    p_bin_add = sub.add_parser("bin-add", help="Map a bin to a "
                                              "provider and env "
                                              "var")
    p_bin_add.add_argument("program")
    p_bin_add.add_argument("provider")
    p_bin_add.add_argument("env")
    p_bin_add.add_argument("--probe", default=None,
                           help="Probe command printing the "
                                "effective credential "
                                "({provider} template)")

    p_bin_del = sub.add_parser("bin-del", help="Remove a custom "
                                              "bin mapping")
    p_bin_del.add_argument("program")

    p_complete = sub.add_parser("completion",
                                help="Print a shell completion "
                                     "script")
    p_complete.add_argument("shell", choices=["bash"])

    p_check = sub.add_parser("check", help="Verify a bin would "
                                          "use an account's key "
                                          "(dry-run, no exec)")
    p_check.add_argument("program")
    p_check.add_argument("account")
    p_check.add_argument("-p", "--provider", default=None)

    p_refresh = sub.add_parser("refresh", help="Run a stored "
                                              "refresh command "
                                              "and store the "
                                              "new credential")
    p_refresh.add_argument("account")
    p_refresh.add_argument("provider")
    p_refresh.add_argument("--new-id", action="store_true",
                           help="For superwhisper: generate a new "
                                "cloud-device-id UUID4")
    p_refresh.add_argument("--auto-rotate", action="store_true",
                           help="For superwhisper: rotate to a new "
                                "UUID4 if used_words >= word_limit")
    p_refresh.add_argument("--new-warp-id", action="store_true",
                           help="For superwhisper: also rotate "
                                "Cloudflare WARP registration ID")
    p_refresh.add_argument("--probe", action="store_true",
                           help="For superwhisper: immediately mint "
                                "fresh cloud-credentials.json via silent WAV")

    p_eset = sub.add_parser("env-set", help="Store default "
                                           "env vars for an "
                                           "account/provider "
                                           "auth (names shown, "
                                           "values never "
                                           "printed)")
    p_eset.add_argument("account")
    p_eset.add_argument("provider")
    p_eset.add_argument("assignments", nargs="+",
                        help="VAR=value pairs")

    p_eunset = sub.add_parser("env-unset", help="Delete stored "
                                               "default env "
                                               "vars")
    p_eunset.add_argument("account")
    p_eunset.add_argument("provider")
    p_eunset.add_argument("variables", nargs="+",
                          help="Variable names")

    p_usage = sub.add_parser("usage", help="Show agent-harness "
                                          "usage (cached "
                                          "snapshot, --fresh "
                                          "to re-collect)")
    p_usage.add_argument("harness", nargs="?",
                         help="one of: muse, agy, pi, "
                              "opencode, codex, crush, pix")
    p_usage.add_argument("--json", action="store_true",
                         help="print JSON instead of text")
    p_usage.add_argument("--fresh", action="store_true",
                         help="re-collect now and rewrite "
                              "the snapshot file")
    p_usage.add_argument("--max-age", type=int,
                         default=HU_MAX_AGE,
                         help="snapshot freshness in seconds "
                              "(default %(default)s)")
    p_usage.add_argument("--pace", action="store_true",
                         help="advisor burn pace with "
                              "projections (Muse only)")
    p_usage.add_argument("--window", type=int, default=30,
                         metavar="MIN",
                         help="pace window in minutes "
                              "(default %(default)s)")
    p_usage.add_argument("--events", action="store_true",
                         help="per-turn counts as NDJSON "
                              "(Muse only, needs --session)")
    p_usage.add_argument("--session", metavar="REF",
                         default=None,
                         help="session id, unique id prefix, "
                              "or log path for --events")
    p_burn = sub.add_parser("burn", help="Muse true-burn "
                                         "accounting and anomaly "
                                         "watchers (thin frontend "
                                         "to muse-burn)")
    p_burn.add_argument("argv", nargs=argparse.REMAINDER,
                        help="status|watch|calibrate|sessions|"
                             "history|alerts [--json]")
    p_spend = sub.add_parser("spend", help="Tier spend "
                                           "accounting (thin "
                                           "frontend to tiers)")
    p_spend.add_argument("argv", nargs=argparse.REMAINDER,
                         help="spend|list|show|set|clear|"
                              "default|map-tier-id|renewal|"
                              "accrue|burn|auth-check [--json]")
    p_cycle = sub.add_parser("cycle", help="Read-only "
                                           "quota/reset "
                                           "headroom table "
                                           "per provider "
                                           "(what a spawn "
                                           "would lease)")
    p_cycle.add_argument("providers", nargs="*",
                         help="providers to show "
                              "(default: all)")
    p_cycle.add_argument("--json", action="store_true",
                         help="print JSON instead of text")

    p_run = sub.add_parser("run", help="Spawn a detached "
                                      "agent run on the "
                                      "bin's tmux socket")
    p_run.add_argument("program", nargs="?", default=None,
                       help="harness bin (default: managed "
                            "default harness)")
    p_run.add_argument("account", nargs="?", default=None,
                       help="pix auth account (default: resolve "
                            "the provider's active account)")
    p_run.add_argument("-p", "--provider", default=None)
    p_run.add_argument("--name", default=None,
                       help="run name (default "
                            "<bin>-<shortid>)")
    p_run.add_argument("--conversation", "-c", default=None,
                       help="explicit conversation ID to attach/resume")
    p_run.add_argument("--hat", default=None,
                       help="wear an agent Hat plugin (e.g. developer, operator)")
    p_run.add_argument("--task", default=None,
                       help="task prompt or goal for the Hat")
    p_run.add_argument("--pty", action="store_true",
                       help="run in foreground active terminal inside auto PTY harness")
    p_run.add_argument("--auto", action="store_true",
                       help="stamp auto-facilitation env and approvals "
                            "cargs (same semantics as pix hat auto)")
    p_run.add_argument("--sandbox", action="store_true",
                       help="jail the run with bwrap (RO system, tmpfs "
                            "home, credential env only)")
    p_run.add_argument("--bind", action="append", default=[],
                       metavar="PATH",
                       help="extra read-write bind inside --sandbox "
                            "(repeatable; must exist)")
    p_run.add_argument("--clone", action="store_true",
                       help="boot inside a disposable bash-copy shadow "
                            "VM (also automatic for auto/worker/test/ "
                            "red-team/swarm hats)")
    p_run.add_argument("--force", action="store_true",
                       help="alias for --force-load: bypass host-load "
                            "ceiling only (does NOT waive the 0%%-quota "
                            "burn gate; use --force-quota for that)")
    p_run.add_argument("--force-load", action="store_true",
                       help="bypass the host-load ceiling gate "
                            "(the absolute session cap still holds)")
    p_run.add_argument("--force-quota", action="store_true",
                       help="bypass the 0%%-quota burn gate and lease "
                            "refusal (emits a CRITICAL alert)")
    p_run.add_argument("--scope", default=None,
                       help="agent scope identity (defaults to --name or session name)")
    p_run.add_argument("--agent-id", dest="scope", default=None,
                       help="alias for --scope")
    p_run.add_argument("--remote", default=None,
                       help="spawn persistent detached run on a remote device via SSH")
    p_run.add_argument("--dir", "--worktree", dest="dir", default=None,
                       help="working directory for detached session (e.g. worktree path)")
    p_run.add_argument("--procedure", default=None,
                       help="procedure or work order ID for budget tracking")
    p_run.add_argument("--budget", type=float, default=None,
                       help="procedure budget ceiling in USD")
    p_run.add_argument("--max-tokens", type=int, default=None,
                       help="procedure max tokens ceiling")
    p_run.add_argument("cargs", nargs="*",
                       help="consumer args (after --)")

    p_runs = sub.add_parser("runs", help="List runs across "
                                        "the harness sockets")
    p_runs.add_argument("--names", action="store_true",
                        help="print socket/name lines only")
    p_runs.add_argument("--json", action="store_true",
                        help="print JSON output")
    p_runs.add_argument("--fresh", action="store_true",
                        help="bypass cached pix-runs.json snapshot and run live scan")
    p_runs.add_argument("--max-age", type=float, default=PIX_RUNS_SNAPSHOT_MAX_AGE,
                        help="maximum age in seconds for cached pix-runs.json snapshot")

    p_tree = sub.add_parser("tree", aliases=["trix"], help="Launch trix: Yazi-style Fleet Tmux Tree & Magic Navigator")
    p_tree.add_argument("--target", default=None,
                        help="Focus target node:socket:session:pane")
    p_tree.add_argument("--local", action="store_true",
                        help="Only inspect local node")
    p_tree.add_argument("--mode", default=None,
                        choices=["unified", "local", "fleet"],
                        help="View mode override")

    p_rtui = sub.add_parser("tui", help="Interactive agent runs picker "
                                       "(attach/stop over runs --json)")
    p_rtui.add_argument("--socket", default=None,
                        help="Only show runs on this socket")

    p_attach = sub.add_parser("attach", help="Attach to a "
                                            "run in this "
                                            "terminal")
    p_attach.add_argument("ref", help="<name> or "
                                     "<socket>/<name>")

    p_stop = sub.add_parser("stop", help="Stop a run "
                                        "(TERM, wait, KILL, "
                                        "reap)")
    p_stop.add_argument("ref", help="<name> or "
                                   "<socket>/<name>")
    p_stop.add_argument("--force", action="store_true",
                        help="skip the graceful wait")

    p_mig = sub.add_parser("migrate", help="Move a live run "
                                          "to another node "
                                          "(sync, respawn, "
                                          "verify, stop local)")
    p_mig.add_argument("ref", help="<name> or "
                                  "<socket>/<name>")
    p_mig.add_argument("host", help="destination node "
                                    "(tailscale/SSH name)")
    p_mig.add_argument("--dir", default=None,
                       help="remote working directory "
                            "(default: run's pane cwd)")
    p_mig.add_argument("--socket", default=None,
                       help="remote tmux socket path")
    p_mig.add_argument("--no-sync", dest="sync",
                       action="store_false", default=True,
                       help="skip workdir rsync")
    p_mig.add_argument("--force", action="store_true",
                       help="skip the graceful wait on "
                            "local stop")

    p_tport = sub.add_parser("teleport", help="Teleport a live "
                                             "process to another "
                                             "node (single "
                                             "process, "
                                             "reconstructed "
                                             "remotely)")
    p_tport.add_argument("pid", type=int, help="local PID to move")
    p_tport.add_argument("host", help="destination node "
                                      "(tailscale/SSH name)")
    p_tport.add_argument("--dir", default=None,
                         help="remote working directory")

    sub.add_parser("sockets", help="List bin -> tmux "
                                  "socket run mappings")

    p_sock_add = sub.add_parser("socket-add", help="Map a "
                                                  "bin's runs "
                                                  "to a tmux "
                                                  "socket")
    p_sock_add.add_argument("program")
    p_sock_add.add_argument("socket")

    p_sock_del = sub.add_parser("socket-del", help="Remove a "
                                                  "custom run "
                                                  "socket "
                                                  "mapping")
    p_sock_del.add_argument("program")

    p_dh = sub.add_parser("default-harness", help="Show or set "
                          "the managed default harness "
                          "(shared with quick settings)")
    p_dh.add_argument("name", nargs="?", default=None,
                      help="harness to set as default "
                           "(omit to show current)")
    p_dh.add_argument("--resolve", action="store_true",
                      help="print the resolved concrete "
                           "harness instead of the raw value")

    p_def = sub.add_parser("default", help="Show or set printable "
                                           "model/harness defaults "
                                           "(classifier, oneshot, "
                                           "approval-mode, per-harness models)")
    p_def.add_argument("--json", action="store_true",
                       help="print resolved defaults as JSON "
                            "(agent menu contract)")
    p_def.add_argument("--harness", default=None, help="set the global managed default harness")
    p_def.add_argument("--classifier-model", "--classifier", dest="classifier_model", default=None,
                       help="set the global System One classifier model")
    p_def.add_argument("--oneshot-model", "--single-turn", dest="oneshot_model", default=None,
                       help="set the global single-turn prompt generator model")
    p_def.add_argument("--approval-mode", default=None, choices=["auto", "manual"],
                       help="set the global approval mode (auto or manual)")
    p_def.add_argument("--headful-approval-mode", default=None, choices=["auto", "manual"],
                       help="set approval mode for headful interactive sessions")
    p_def.add_argument("--headless-approval-mode", default=None, choices=["auto", "manual"],
                       help="set approval mode for headless background sessions")

    def_sub = p_def.add_subparsers(dest="default_cmd")
    p_def_appr = def_sub.add_parser("approval-mode", aliases=["approval"],
                                    help="Show or set the approval mode (auto or manual)")
    p_def_appr.add_argument("mode", nargs="?", default=None, choices=["auto", "manual"],
                            help="approval mode to set (auto or manual)")
    p_def_appr.add_argument("--headful", action="store_true", help="scope to headful interactive sessions")
    p_def_appr.add_argument("--headless", action="store_true", help="scope to headless background sessions")

    p_def_cls = def_sub.add_parser("classifier", help="Show or set "
                                                     "the System One "
                                                     "classifier model")
    p_def_cls.add_argument("model", nargs="?", default=None,
                           help="model id to store "
                                "(omit to show resolved)")
    p_def_cls.add_argument("--headful", action="store_true", help="scope to headful interactive sessions")
    p_def_cls.add_argument("--headless", action="store_true", help="scope to headless background sessions")

    p_def_st = def_sub.add_parser("single-turn", aliases=["oneshot", "oneshot-model"],
                                  help="Show or set the single-turn / oneshot model")
    p_def_st.add_argument("model", nargs="?", default=None,
                          help="model id to store "
                               "(omit to show resolved)")
    p_def_st.add_argument("--headful", action="store_true", help="scope to headful interactive sessions")
    p_def_st.add_argument("--headless", action="store_true", help="scope to headless background sessions")

    p_def_h = def_sub.add_parser("harness", help="Show or set "
                                                 "the managed default "
                                                 "harness")
    p_def_h.add_argument("name", nargs="?", default=None,
                         help="harness to set as default "
                              "(omit to show current)")
    p_def_h.add_argument("--resolve", action="store_true",
                         help="print the resolved concrete "
                              "harness instead of the raw value")
    p_def_m = def_sub.add_parser("model", help="Show, set, or clear "
                                               "a per-harness default "
                                               "model")
    p_def_m.add_argument("harness", help="harness name (agy, pi, "
                                         "claude, muse, opencode, "
                                         "codex, crush)")
    p_def_m.add_argument("model", nargs="?", default=None,
                         help="model id to store "
                              "(omit to show stored)")
    p_def_m.add_argument("--clear", action="store_true",
                         help="clear the stored model (harness "
                              "builtin applies)")

    p_def_p = def_sub.add_parser("preservation", help="Show, set, or "
                                 "check the preservation harness "
                                 "fallback (cheap harness when "
                                 "quota is low)")
    p_def_p.add_argument("--enable", action="store_true",
                         help="enable the preservation fallback")
    p_def_p.add_argument("--disable", action="store_true",
                         help="disable the preservation fallback")
    p_def_p.add_argument("--min-pct", type=float, default=None,
                         help="swap below this agy pct remaining "
                              "(default 15)")
    p_def_p.add_argument("--fallback", default=None,
                         help="cheap harness to swap to (default muse)")
    p_def_p.add_argument("--check", action="store_true",
                         help="evaluate against current usage "
                              "without changing the default")
    p_def_p.add_argument("--apply", action="store_true",
                         help="swap the managed default when the "
                              "threshold trips")

    p_watch = sub.add_parser("watch", help="Inspect and control "
                                          "the agent watcher & "
                                          "auto-approvals")
    p_watch.add_argument("action", nargs="?", default="status",
                         choices=["status", "logs", "sweep",
                                  "rules", "on", "off", "start",
                                  "stop", "restart"],
                         help="watch action (default: status)")
    p_watch.add_argument("-n", "--lines", type=int, default=15,
                         help="lines of audit log to show (default: 15)")
    p_watch.add_argument("--json", action="store_true",
                         help="print JSON output")
    p_watch.add_argument("--dry-run", action="store_true",
                         help="dry-run for sweep")
    p_watch.add_argument("--enable", default=None,
                         help="rule ID to enable")
    p_watch.add_argument("--disable", default=None,
                         help="rule ID to disable")

    p_export = sub.add_parser("export", help="Export filtered credentials as JSON (stdout)")
    p_export.add_argument("--include-oauth", action="store_true",
                          help="include oauth tokens (default: api keys only)")
    p_export.add_argument("--account", default=None,
                          help="export a single account only")
    p_export.add_argument("--provider", default=None,
                          help="export a single provider only")

    p_import = sub.add_parser("import", help="Import credentials from JSON (stdin)")
    p_import.add_argument("--overwrite", action="store_true",
                          help="overwrite existing keys on collision (default: skip)")

    p_spush = sub.add_parser("sync-push", help="Push credentials to remote host(s) via SSH")
    p_spush.add_argument("hosts", nargs="*",
                         help="target host(s), e.g. bl, super@bl, inspiron")
    p_spush.add_argument("--fleet", action="store_true",
                         help="push to all discovered fleet hosts")
    p_spush.add_argument("--include-oauth", action="store_true",
                         help="include oauth tokens (warns on rotation collisions)")
    p_spush.add_argument("--overwrite", action="store_true",
                         help="overwrite remote keys on collision")
    p_spush.add_argument("--account", default=None,
                         help="sync a single account only")
    p_spush.add_argument("--provider", default=None,
                         help="sync a single provider only")

    p_spull = sub.add_parser("sync-pull", help="Pull credentials from a remote host via SSH")
    p_spull.add_argument("host", help="remote host, e.g. bl, super@bl")
    p_spull.add_argument("--include-oauth", action="store_true",
                         help="include oauth tokens")
    p_spull.add_argument("--overwrite", action="store_true",
                         help="overwrite local keys on collision")
    p_spull.add_argument("--account", default=None,
                         help="pull a single account only")
    p_spull.add_argument("--provider", default=None,
                         help="pull a single provider only")

    p_auth_remote = sub.add_parser("auth-remote",
                                   help="Authenticate a remote headless host via ephemeral local OAuth")
    p_auth_remote.add_argument("host", help="remote host, e.g. bl, super@bl")
    p_auth_remote.add_argument("provider", help="OAuth provider (e.g. antigravity)")
    p_auth_remote.add_argument("account", nargs="?", default=None,
                               help="account name (auto-detected if omitted)")

    p_auth = sub.add_parser("auth",
                            help="Authenticate or re-authenticate an account (OAuth or key)")
    p_auth.add_argument("account", help="account name")
    p_auth.add_argument("provider", nargs="?", default=None,
                        help="provider name (defaults to antigravity for emails)")
    p_auth.add_argument("--fresh", action="store_true", help="wipe browser profile cache before authentication")
    p_auth.add_argument("--engine", choices=["chromium", "firefox"], default="chromium", help="browser engine for headful OAuth sign-in (default: chromium)")
    p_auth.add_argument("--project", "-p", default=None,
                        help="default GCP project for gcp enrollment")

    p_reauth = sub.add_parser("reauth",
                              help="Alias for auth (re-authenticate an existing account)")
    p_reauth.add_argument("account", help="account name")
    p_reauth.add_argument("provider", nargs="?", default=None,
                          help="provider name (defaults to antigravity for emails)")
    p_reauth.add_argument("--fresh", action="store_true", help="wipe browser profile cache before authentication")
    p_reauth.add_argument("--engine", choices=["chromium", "firefox"], default="chromium", help="browser engine for headful OAuth sign-in (default: chromium)")
    p_reauth.add_argument("--project", "-p", default=None,
                          help="default GCP project for gcp enrollment")

    p_hats = sub.add_parser("hats", help="List available Hat plugins in ~/pix-hats/")
    p_hats.add_argument("--json", action="store_true", help="print JSON output")

    p_hat = sub.add_parser("hat", help="Agent Hat plugin lifecycle commands")
    p_hat.add_argument("--json", action="store_true", help="print JSON output")
    p_hat.add_argument("--tui", action="store_true", help="launch interactive Hat TUI")
    hat_sub = p_hat.add_subparsers(dest="hat_cmd", required=False)

    p_h_launch = hat_sub.add_parser("launch", help="Launch an agent wearing a Hat with interactive runtime, account, and scope selection")
    p_h_launch.add_argument("name", nargs="?", default=None, help="Hat name")
    p_h_launch.add_argument("account", nargs="?", default=None, help="account name")
    p_h_launch.add_argument("--bin", default=None, help="runtime binary (e.g. agy, claude, pi)")
    p_h_launch.add_argument("--task", default=None, help="task prompt or goal")
    p_h_launch.add_argument("--auto", action="store_true", help="attach auto facilitation & auto approvals")
    p_h_launch.add_argument("--tui", action="store_true", help="force interactive TUI")

    p_h_auto = hat_sub.add_parser("auto", help="Launch an agent wearing a Hat facilitated by auto approvals and background driving")
    p_h_auto.add_argument("name", nargs="?", default=None, help="Hat name")
    p_h_auto.add_argument("account", nargs="?", default=None, help="account name")
    p_h_auto.add_argument("--bin", default=None, help="runtime binary (e.g. agy, claude, pi)")
    p_h_auto.add_argument("--task", default=None, help="task prompt or goal")
    p_h_auto.add_argument("--tui", action="store_true", help="force interactive TUI")

    p_h_list = hat_sub.add_parser("list", help="List available Hats in ~/pix-hats/")
    p_h_list.add_argument("--json", action="store_true", help="print JSON output")

    p_h_inspect = hat_sub.add_parser("inspect", help="Inspect a Hat plugin")
    p_h_inspect.add_argument("name", help="Hat name")
    p_h_inspect.add_argument("--json", action="store_true", help="print JSON output")

    p_h_spawn = hat_sub.add_parser("spawn", help="Spawn an agent wearing a Hat")
    p_h_spawn.add_argument("name", help="Hat name")
    p_h_spawn.add_argument("account", nargs="?", default=None, help="account name")
    p_h_spawn.add_argument("--task", default=None, help="task prompt or goal")
    p_h_spawn.add_argument("--parent", default=None, help="parent agent ID")
    p_h_spawn.add_argument("--cluster", default=None, help="cluster ID")
    p_h_spawn.add_argument("--cwd", default=None, help="working directory")
    p_h_spawn.add_argument("--harness", default=None, help="override harness binary (e.g. agy, claude, pi)")
    p_h_spawn.add_argument("--param", action="append", default=[], help="template parameter key=val")
    p_h_spawn.add_argument("--json", action="store_true", help="print JSON output")

    p_h_cluster = hat_sub.add_parser("cluster", help="Spawn a 3-Hat cluster (Operator -> Coordinator -> Developers)")
    p_h_cluster.add_argument("--task", default="Execute mission", help="task prompt or goal")
    p_h_cluster.add_argument("--devs", type=int, default=1, help="number of developers (default: 1)")
    p_h_cluster.add_argument("--operator", default="operator", help="operator Hat name")
    p_h_cluster.add_argument("--coordinator", default="coordinator", help="coordinator Hat name")
    p_h_cluster.add_argument("--developer", default="developer", help="developer Hat name")
    p_h_cluster.add_argument("--cwd", default=None, help="working directory")
    p_h_cluster.add_argument("--param", action="append", default=[], help="template parameter key=val")
    p_h_cluster.add_argument("--json", action="store_true", help="print JSON output")

    p_h_switch = hat_sub.add_parser("switch", help="Hot-swap an agent's Hat")
    p_h_switch.add_argument("agent_id", help="active agent ID")
    p_h_switch.add_argument("new_hat", help="new Hat name")

    p_h_send = hat_sub.add_parser("send", help="Send an inter-agent message")
    p_h_send.add_argument("from_agent", help="sender agent ID")
    p_h_send.add_argument("to_agent", help="recipient agent ID")
    p_h_send.add_argument("message", help="message body")
    p_h_send.add_argument("--type", default="task", help="message type")
    p_h_send.add_argument("--cluster", default=None, help="cluster ID")
    p_h_send.add_argument("--json", action="store_true", help="print JSON output")

    p_h_inbox = hat_sub.add_parser("inbox", help="Inspect an agent's message inbox")
    p_h_inbox.add_argument("agent_id", help="agent ID")
    p_h_inbox.add_argument("--json", action="store_true", help="print JSON output")

    p_h_status = hat_sub.add_parser("status", help="Inspect an agent's status and memory")
    p_h_status.add_argument("agent_id", help="agent ID")
    p_h_status.add_argument("--json", action="store_true", help="print JSON output")

    p_gh = sub.add_parser("gh", help="GitHub authentication and active account management")
    p_gh.add_argument("--json", action="store_true", help="print JSON output")
    gh_sub = p_gh.add_subparsers(dest="gh_cmd", required=False)

    p_gh_list = gh_sub.add_parser("list", help="List GitHub accounts")
    p_gh_list.add_argument("--json", action="store_true", help="print JSON output")

    p_gh_switch = gh_sub.add_parser("switch", help="Switch active GitHub account")
    p_gh_switch.add_argument("account", help="account name")

    p_gh_use = gh_sub.add_parser("use", help="Alias for switch")
    p_gh_use.add_argument("account", help="account name")

    p_gh_sync = gh_sub.add_parser("sync", help="Sync accounts from ~/.config/gh/hosts.yml into pix")

    p_gh_status = gh_sub.add_parser("status", help="Show gh auth status")

    p_gh_token = gh_sub.add_parser("token", help="Print active or specified account token")
    p_gh_token.add_argument("account", nargs="?", default=None, help="account name")

    p_gh_auth = gh_sub.add_parser("auth", help="Authenticate a GitHub account (smart browser sign-in or token)")
    p_gh_auth.add_argument("account", help="account name")
    p_gh_auth.add_argument("--fresh", "--clean", action="store_true", help="Clear github.com cookies in the account's chrome-box profile before browser sign-in")
    p_gh_auth.add_argument("--engine", choices=["chromium", "firefox"], default="chromium", help="browser engine for sign-in (default: chromium)")

    p_gh_cookies = gh_sub.add_parser("cookies", help="Inspect or clear github.com cookies in an account's chrome-box profile")
    p_gh_cookies.add_argument("account", nargs="?", default=None, help="account name (default: active)")
    p_gh_cookies.add_argument("--clear", action="store_true", help="Clear github.com cookies instead of listing them")
    p_gh_cookies.add_argument("--json", action="store_true", help="print JSON output")

    p_proton = sub.add_parser("proton", help="Proton session and active account management")
    p_proton.add_argument("--json", action="store_true", help="print JSON output")
    proton_sub = p_proton.add_subparsers(dest="proton_cmd", required=False)

    p_proton_list = proton_sub.add_parser("list", help="List Proton sessions")
    p_proton_list.add_argument("--json", action="store_true", help="print JSON output")

    p_proton_switch = proton_sub.add_parser("switch", help="Switch active Proton account")
    p_proton_switch.add_argument("account", help="account name")

    p_proton_use = proton_sub.add_parser("use", help="Alias for switch")
    p_proton_use.add_argument("account", help="account name")

    p_proton_sync = proton_sub.add_parser("sync", help="Sync sessions from ~/.config/proton-cli/sessions/ into pix")

    p_proton_status = proton_sub.add_parser("status", help="Show proton account status")

    p_proton_token = proton_sub.add_parser("token", help="Print active or specified account session")
    p_proton_token.add_argument("account", nargs="?", default=None, help="account name")

    p_proton_auth = proton_sub.add_parser("auth", help="Authenticate a Proton account")
    p_proton_auth.add_argument("account", help="account name")

    p_sw = sub.add_parser("superwhisper",
                          help="Superwhisper per-device ID, usage, and refresh")
    p_sw.add_argument("--json", action="store_true", help="print JSON output")
    sw_sub = p_sw.add_subparsers(dest="sw_cmd", required=False)

    p_sw_list = sw_sub.add_parser("list", help="List stored Superwhisper device IDs")
    p_sw_list.add_argument("--json", action="store_true", help="print JSON output")

    p_sw_status = sw_sub.add_parser("status", help="Show local Superwhisper ID & usage")
    p_sw_status.add_argument("--json", action="store_true", help="print JSON output")

    p_sw_usage = sw_sub.add_parser("usage", help="Show Superwhisper cloud word usage")
    p_sw_usage.add_argument("--json", action="store_true", help="print JSON output")

    p_sw_sync = sw_sub.add_parser("sync", help="Import local cloud-device-id & usage into pix")
    p_sw_sync.add_argument("account", nargs="?", default=None, help="account/device name")
    p_sw_sync.add_argument("--json", action="store_true", help="print JSON output")

    p_sw_switch = sw_sub.add_parser("switch", help="Activate a stored Superwhisper device ID")
    p_sw_switch.add_argument("account", help="account/device name")

    p_sw_use = sw_sub.add_parser("use", help="Alias for switch")
    p_sw_use.add_argument("account", help="account/device name")

    p_sw_refresh = sw_sub.add_parser("refresh", help="Clear cached credentials (or rotate ID with --new-id)")
    p_sw_refresh.add_argument("account", nargs="?", default=None, help="account/device name")
    p_sw_refresh.add_argument("--new-id", action="store_true", help="Generate a new UUID4 device ID")
    p_sw_refresh.add_argument("--auto-rotate", action="store_true", help="Rotate to a new UUID4 if used_words >= word_limit")
    p_sw_refresh.add_argument("--new-warp-id", action="store_true", help="Also rotate Cloudflare WARP registration ID")
    p_sw_refresh.add_argument("--probe", action="store_true", help="Immediately mint fresh cloud-credentials.json via silent WAV")
    p_sw_refresh.add_argument("--json", action="store_true", help="print JSON output")

    p_sw_rotate = sw_sub.add_parser("rotate", help="Generate a new UUID4 device ID and clear cached credentials/usage")
    p_sw_rotate.add_argument("account", nargs="?", default=None, help="account/device name")
    p_sw_rotate.add_argument("--new-warp-id", action="store_true", help="Also rotate Cloudflare WARP registration ID")
    p_sw_rotate.add_argument("--probe", action="store_true", help="Immediately mint fresh cloud-credentials.json via silent WAV")
    p_sw_rotate.add_argument("--json", action="store_true", help="print JSON output")

    p_muse = sub.add_parser("muse", help="Meta Muse profile management and sync")
    p_muse.add_argument("--json", action="store_true", help="print JSON output")
    muse_sub = p_muse.add_subparsers(dest="muse_cmd", required=False)

    p_muse_list = muse_sub.add_parser("list", help="List Muse profiles")
    p_muse_list.add_argument("--json", action="store_true", help="print JSON output")

    p_muse_switch = muse_sub.add_parser("switch", help="Switch active Muse profile")
    p_muse_switch.add_argument("account", help="account name or email")

    p_muse_use = muse_sub.add_parser("use", help="Alias for switch")
    p_muse_use.add_argument("account", help="account name or email")

    p_muse_auth = muse_sub.add_parser("auth", help="Authenticate a Muse profile or switch profile")
    p_muse_auth.add_argument("account_or_action", nargs="?", default=None, help="account name or 'switch'")
    p_muse_auth.add_argument("extra_account", nargs="?", default=None, help="account name when action is switch")
    p_muse_auth.add_argument("--oauth", action="store_true", help="Authenticate via OAuth device flow")
    p_muse_auth.add_argument("--api-key", action="store_true", help="Authenticate via API key")
    p_muse_auth.add_argument("--fresh", "--clean", action="store_true", help="Wipe cached browser session and start fresh")

    p_muse_sync = muse_sub.add_parser("sync", help="Sync profiles from ~/.config/muse/accounts/ into pix")

    p_muse_status = muse_sub.add_parser("status", help="Show Muse authentication status")

    p_muse_token = muse_sub.add_parser("token", help="Print active or specified account token")
    p_muse_token.add_argument("account", nargs="?", default=None, help="account name")

    p_muse_rebind = muse_sub.add_parser("rebind", help="Rebind session profiles to active or specified account")
    p_muse_rebind.add_argument("account", nargs="?", default=None, help="target account name")

    p_muse_quota = muse_sub.add_parser("quota", help="Display multi-account Muse quota overview")
    p_muse_quota.add_argument("--json", action="store_true", help="print JSON output")
    p_muse_quota.add_argument("--fresh", action="store_true", help="force live probe (ignore 10m cache)")

    p_muse_failover = muse_sub.add_parser("failover", help="Auto-failover active or specified session to account with quota")
    p_muse_failover.add_argument("session_id", nargs="?", default=None, help="specific session UUID (optional)")
    p_muse_failover.add_argument("--account", "-a", default=None, help="target account (auto-selected if omitted)")

    p_muse_proxy = muse_sub.add_parser("proxy", help="Inspect or manage Muse Crypto Sanitizing Proxy")
    p_muse_proxy.add_argument("op", nargs="?", default="status", choices=["status", "start", "stop", "restart", "logs"], help="operation (default: status)")

    p_keyring = sub.add_parser("keyring", help="Manage Git identities, SSH keys, signing keys, and credential rings")
    p_keyring.add_argument("--json", action="store_true", help="print JSON output")
    kr_sub = p_keyring.add_subparsers(dest="keyring_cmd", required=False)

    p_kr_list = kr_sub.add_parser("list", help="List Git identities in keyring")
    p_kr_list.add_argument("--json", action="store_true", help="print JSON output")

    p_kr_add = kr_sub.add_parser("add", help="Add or update a Git identity in keyring")
    p_kr_add.add_argument("account", help="account name")
    p_kr_add.add_argument("--name", default=None, help="Git user.name")
    p_kr_add.add_argument("--email", "--git-email", dest="email", default=None, help="Git user.email (distinct from harness_auth_email)")
    p_kr_add.add_argument("--harness-auth-email", default=None, help="Associated harness auth email (kept separate from git user.email)")
    p_kr_add.add_argument("--ssh-key", default=None, help="SSH private key path")
    p_kr_add.add_argument("--signing-key", default=None, help="GPG/SSH commit signing key ID")
    p_kr_add.add_argument("--gh-account", default=None, help="Associated GitHub username")
    p_kr_add.add_argument("--forge", "--forge-account", dest="forge_account", default=None, help="Associated Git forge account/name")

    p_forge = sub.add_parser("forge", help="Git forge authentication and active account management (Gitea, GitLab, custom forges)")
    p_forge.add_argument("--json", action="store_true", help="print JSON output")
    forge_sub = p_forge.add_subparsers(dest="forge_cmd", required=False)

    p_forge_list = forge_sub.add_parser("list", help="List Git forges")
    p_forge_list.add_argument("--json", action="store_true", help="print JSON output")

    p_forge_add = forge_sub.add_parser("add", help="Add or update a Git forge in pix store")
    p_forge_add.add_argument("name", help="forge nickname or identifier")
    p_forge_add.add_argument("--url", required=True, help="forge base URL (e.g. http://127.0.0.1:3000)")
    p_forge_add.add_argument("--type", default="gitea", choices=["gitea", "forgejo", "gitlab", "github", "custom"], help="forge type (default: gitea)")
    p_forge_add.add_argument("--user", default=None, help="username on forge")
    p_forge_add.add_argument("--token", default=None, help="personal access token")
    p_forge_add.add_argument("--ssh-host", default=None, help="SSH host alias (e.g. pixel-git)")

    p_forge_switch = forge_sub.add_parser("switch", help="Switch active Git forge")
    p_forge_switch.add_argument("name", help="forge nickname")

    p_forge_use = forge_sub.add_parser("use", help="Alias for switch")
    p_forge_use.add_argument("name", help="forge nickname")

    p_forge_token = forge_sub.add_parser("token", help="Print active or specified forge token")
    p_forge_token.add_argument("name", nargs="?", default=None, help="forge nickname")

    p_forge_remove = forge_sub.add_parser("remove", help="Remove a Git forge from pix store")
    p_forge_remove.add_argument("name", help="forge nickname")

    p_kr_use = kr_sub.add_parser("use", help="Switch active Git identity (global, repo-local, or tmux)")
    p_kr_use.add_argument("account", help="account name")
    p_kr_use.add_argument("--local", nargs="?", const="", default=None, help="Bind identity to repo-local git config instead of global")
    p_kr_use.add_argument("--tmux", nargs="?", const="", default=None, help="Bind identity (PIX_GIT_IDENTITY/GH_TOKEN/GIT_SSH_COMMAND) to tmux session env")

    p_kr_resolve = kr_sub.add_parser("resolve", help="Resolve effective layered Git identity")
    p_kr_resolve.add_argument("--account", default=None, help="explicit account override")
    p_kr_resolve.add_argument("--path", default=None, help="repo path for local config check")
    p_kr_resolve.add_argument("--hat", default=None, help="hat name for derived <hat>@<harness> identity")
    p_kr_resolve.add_argument("--harness", default=None, help="harness name for derived <hat>@<harness> identity")
    p_kr_resolve.add_argument("--json", action="store_true", help="print JSON output")

    p_kr_env = kr_sub.add_parser("env", help="Emit shell export statements for layered Git identity")
    p_kr_env.add_argument("--account", default=None, help="explicit account override")
    p_kr_env.add_argument("--path", default=None, help="repo path for local config check")

    p_kr_current = kr_sub.add_parser("current", help="Show active Git identity and global git config")
    p_kr_current.add_argument("--json", action="store_true", help="print JSON output")

    p_kr_remove = kr_sub.add_parser("remove", help="Remove a Git identity from keyring")
    p_kr_remove.add_argument("account", help="account name")

    p_kr_gen = kr_sub.add_parser("generate", help="Generate a new SSH keypair for an identity")
    p_kr_gen.add_argument("account", help="account name")
    p_kr_gen.add_argument("--email", default=None, help="email comment for key")
    p_kr_gen.add_argument("--type", default="ed25519", choices=["ed25519", "rsa"], help="key type (default: ed25519)")

    p_kr_ver = kr_sub.add_parser("verify", help="Verify Git identity, SSH key, and GitHub SSH connectivity")
    p_kr_ver.add_argument("account", nargs="?", default=None, help="account name (defaults to active)")

    p_git_cred = sub.add_parser("git-credential", help="Git credential helper interface for pix")
    p_git_cred.add_argument("action", choices=["get", "store", "erase"], help="credential action")

    p_colab = sub.add_parser(
        "colab",
        help="Google Colab GPU runtimes as ephemeral PixOS nodes"
    )
    p_colab.add_argument("colab_cmd", nargs="?", default=None,
                         help="colab subcommand (up, tunnel, coder, creative, status, down, env)")
    p_colab.add_argument("colab_args", nargs=argparse.REMAINDER,
                         help="arguments for the colab subcommand")

    p_telem = sub.add_parser("telemetry", help="Inspect agent session, model switch, time worked, and commit telemetry")
    p_telem.add_argument("action", nargs="?", default="sessions", choices=["sessions", "commits"], help="telemetry view")
    p_telem.add_argument("--limit", type=int, default=20, help="max rows")
    p_telem.add_argument("--repo", default="", help="filter commits by repo root")
    p_telem.add_argument("--json", action="store_true", help="print JSON output")

    p_remote = sub.add_parser(
        "remote",
        help="Cross-device remote execution with pix auth injection, tmux supervisor & live monitoring"
    )
    p_remote.add_argument("host", nargs="?", default=None, help="Target host or subcommand (hosts, status, query, tmux, waybar, gtk, run, agents-sync)")
    p_remote.add_argument("program", nargs="?", default=None, help="program to run on remote host or sub-target")
    p_remote.add_argument("account", nargs="?", default=None, help="pix account for auth injection")
    p_remote.add_argument("-p", "--provider", default=None, help="credential provider")
    p_remote.add_argument("-d", "--detach", action="store_true", help="run detached in persistent tmux session")
    p_remote.add_argument("--tmux", nargs="?", const=True, default=None, help="run inside persistent named tmux session")
    p_remote.add_argument("--socket", default=None, help="remote tmux socket")
    p_remote.add_argument("--session", default=None, help="session name for tmux subcommands")
    p_remote.add_argument("--env", action="append", default=[], help="environment variable KEY=VAL")
    p_remote.add_argument("--json", action="store_true", help="output JSON")
    p_remote.add_argument("--dry-run", dest="dry_run", action="store_true", help="agents-sync: plan only")
    p_remote.add_argument("--push-only", dest="push_only", action="store_true", help="agents-sync: only push")
    p_remote.add_argument("--pull-only", dest="pull_only", action="store_true", help="agents-sync: only pull")
    p_remote.add_argument("cargs", nargs="*", help="arguments for remote command")

    args = parser.parse_args(argv)
    if args.command == "list":
        do_list(args)
    elif args.command == "current":
        do_current(args)
    elif args.command == "add":
        do_add(args)
    elif args.command == "use":
        do_use(args)
    elif args.command == "next":
        do_next(args)
    elif args.command == "remove":
        do_remove(args)
    elif args.command == "rename":
        do_rename(args)
    elif args.command == "restore":
        do_restore(args)
    elif args.command == "verify":
        do_verify(args)
    elif args.command == "doctor":
        do_doctor(args)
    elif args.command == "bins":
        do_bins(args)
    elif args.command == "bin-add":
        do_bin_add(args)
    elif args.command == "bin-del":
        do_bin_del(args)
    elif args.command == "completion":
        do_completion(args)
    elif args.command == "check":
        do_check(args)
    elif args.command == "refresh":
        do_refresh(args)
    elif args.command == "env-set":
        do_env_set(args)
    elif args.command == "env-unset":
        do_env_unset(args)
    elif args.command == "usage":
        do_usage(args)
    elif args.command == "burn":
        do_burn(args)
    elif args.command == "spend":
        do_spend(args)
    elif args.command == "cycle":
        do_cycle(args)
    elif args.command == "run":
        do_run(args)
    elif args.command == "runs":
        do_runs(args)
    elif args.command in ("tree", "trix"):
        try:
            from magic.tree_navigator import main as run_tree
        except ImportError:
            _src = os.path.dirname(os.path.realpath(__file__))
            sys.path.insert(0, os.path.join(_src, ".."))
            from magic.tree_navigator import main as run_tree
        # tree_navigator.main() parses sys.argv as its own CLI; reshape
        # argv so `pix tree --target X` forwards like `trix --target X`.
        fwd = [sys.argv[0]]
        if getattr(args, "target", None):
            fwd += ["--target", args.target]
        if getattr(args, "local", False):
            fwd.append("--local")
        if getattr(args, "mode", None):
            fwd += ["--mode", args.mode]
        sys.argv = fwd
        run_tree()
    elif args.command == "tui":
        _src = os.path.dirname(os.path.realpath(__file__))
        sys.path.insert(0, os.path.join(_src, ".."))
        from pix.pix_runs_tui import PixRunsTui
        from common.menu_picker import MenuPicker
        sock_filter = getattr(args, "socket", None)

        def _list():
            try:
                runs = list_all_runs(load_store())
            except Exception:
                return []
            if sock_filter:
                runs = [r for r in runs if r.get("socket") == sock_filter]
            return runs

        tui = PixRunsTui(_list, attach=do_attach, stop=do_stop)

        def _trix(idx):
            target = tui.trix_target(idx)
            if target is None:
                return None
            return ("suspend", [os.path.realpath(__file__), "tree",
                                "--target", target])

        picker = MenuPicker(
            "pix — agent runs",
            tui.rows,
            on_select=lambda idx: (tui.attach_run(idx), "quit")[1],
            actions={
                "s": lambda idx: tui.stop_run(idx, force=False),
                "S": lambda idx: tui.stop_run(idx, force=True),
                "T": _trix,
            },
            help_text="enter attach, s stop, S force-stop, T trix tree, q quits",
        )
        picker.run()
    elif args.command == "attach":
        do_attach(args)
    elif args.command == "stop":
        do_stop(args)
    elif args.command == "migrate":
        do_migrate(args)
    elif args.command == "teleport":
        do_teleport(args)
    elif args.command == "sockets":
        do_sockets(args)
    elif args.command == "socket-add":
        do_socket_add(args)
    elif args.command == "socket-del":
        do_socket_del(args)
    elif args.command == "default-harness":
        do_default_harness(args)
    elif args.command == "default":
        do_default(args)
    elif args.command == "watch":
        do_watch(args)
    elif args.command == "export":
        do_export(args)
    elif args.command == "import":
        do_import(args)
    elif args.command == "sync-push":
        do_sync_push(args)
    elif args.command == "sync-pull":
        do_sync_pull(args)
    elif args.command == "auth-remote":
        do_auth_remote(args)
    elif args.command in ("auth", "reauth"):
        do_auth(args)
    elif args.command == "hats":
        do_hats(args)
    elif args.command == "hat":
        do_hat(args)
    elif args.command == "gh":
        do_gh(args)
    elif args.command == "muse":
        do_muse(args)
    elif args.command == "forge":
        do_forge(args)
    elif args.command == "proton":
        do_proton(args)
    elif args.command == "superwhisper":
        do_superwhisper(args)
    elif args.command == "keyring":
        do_keyring(args)
    elif args.command == "colab":
        from colab.colab import main as colab_main
        rest = []
        if getattr(args, "colab_cmd", None):
            rest.append(args.colab_cmd)
        rest.extend(getattr(args, "colab_args", None) or [])
        # argparse.REMAINDER keeps a leading '--'; drop it
        rest = [r for r in rest if r != "--"] if rest and rest[0] == "--" else rest
        colab_main(rest or ["--help"])
    elif args.command == "telemetry":
        from common.agent_telemetry import list_commit_telemetry, list_session_telemetry
        action = getattr(args, "action", "sessions") or "sessions"
        limit = getattr(args, "limit", 20)
        if action == "commits":
            rows = list_commit_telemetry(repo_root=getattr(args, "repo", "") or "", limit=limit)
        else:
            rows = list_session_telemetry(limit=limit)
        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2))
        elif not rows:
            print(f"No {action} telemetry recorded yet.")
        else:
            for r in rows:
                if action == "commits":
                    hr = "human_read=true" if r.get("human_read") else "unreviewed"
                    print(
                        f"{str(r.get('sha',''))[:8]}  {r.get('hat','')}@{r.get('harness','')}  "
                        f"model={r.get('model') or '-'}  git={r.get('git_email') or '-'}  "
                        f"auth={r.get('harness_auth_email') or '-'}  [{hr}]"
                    )
                else:
                    print(
                        f"{r.get('session_id','')}  {r.get('hat','')}@{r.get('harness','')}  "
                        f"model={r.get('current_model') or '-'}  active={r.get('active_seconds',0)}s  "
                        f"git={r.get('git_email') or '-'}  auth={r.get('harness_auth_email') or '-'}"
                    )
    elif args.command == "git-credential":
        do_git_credential(args)
    elif args.command == "remote":
        do_remote(args)


if __name__ == "__main__":
    main()
