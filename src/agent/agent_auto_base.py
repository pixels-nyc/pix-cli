#!/usr/bin/env python3
"""agent_auto_base.py — Leaf runtime for the agent_auto strangler split.

Path constants (+ the import-time sys.path setup they carry), the
cross-module settle constant, the conditional screen-parser shims,
and every lazy driver seam (_auto_lib, _system_one_lib, _remote_lib,
_arbitration_lib, _classifier_query_fn). Imported by all sibling
agent_auto_* modules; imports nothing from them (no cycles).
Re-exported in full through the agent_auto facade.
"""

import os
import sys
from typing import Any, Dict, Optional

HOME = os.environ.get("REAL_HOME") or os.environ.get("HOME") or os.path.expanduser("~")
PIXOS_CONFIG_DIR = os.path.join(HOME, ".config", "pixos")
STATE_FILE = os.path.join(PIXOS_CONFIG_DIR, "agent_auto_state.json")
FALLBACK_STATE_FILE = os.path.join(HOME, ".local", "share", "system-menus", "agent_auto_state.json")

try:
    from common.paths import PIXOS_ROOT
    _root = str(PIXOS_ROOT)
except Exception:
    _root = os.environ.get("PIXOS_ROOT") or os.path.join(HOME, "pixos")

SCRIPTS_DIR = os.path.join(_root, "system", "configuration", "scripts")
if not os.path.isdir(SCRIPTS_DIR):
    SCRIPTS_DIR = os.path.join(HOME, "system-configuration", "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
GTK_DIR = os.path.join(SCRIPTS_DIR, "gtk")
if GTK_DIR not in sys.path:
    sys.path.insert(0, GTK_DIR)

TMUX_SOCKETS_DIR = os.path.join(HOME, ".config", "tmux", "sockets")

# Settle between pasted text and its submit-Enter. Proven live: 0.4s
# split delivery submits reliably on muse; single-shot bursts eat Enter.
SEND_SUBMIT_SETTLE_SEC = 0.5

# Maximum window to wait for in-flight sibling trigger lease handoff
TRIGGER_LEASE_HANDOFF_SEC = 1.5


def is_test_environment() -> bool:
    """Check if code is running in an automated test harness or hermetic guard."""
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("HERMETIC_GUARD")
        or os.environ.get("PIXOS_TEST")
        or "unittest" in sys.modules
    )

try:
    from agent_screen_parser import parse_pane_prompt
except ImportError:
    parse_pane_prompt = None

try:
    from agent_screen_delta import analyze_pane_activity
except ImportError:
    try:
        from agent.agent_screen_delta import analyze_pane_activity
    except ImportError:
        analyze_pane_activity = None


def _is_remote_session(sess: str) -> bool:
    """True when the session carries remote grammar ('remote:<host>/<sess>')."""
    return (sess or "").startswith("remote:")


def _auto_lib():
    """Lazily import auto.auto unified drivers (None when unavailable)."""
    try:
        import auto.auto as lib
        return lib
    except ImportError:
        pass
    except Exception:
        return None
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        import auto.auto as lib
        return lib
    except Exception:
        return None


def _remote_lib():
    """Lazily import the remote SSH engine (None when unavailable)."""
    try:
        from remote import remote as rmod
        return rmod
    except ImportError:
        pass
    except Exception:
        return None
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        from remote import remote as rmod
        return rmod
    except Exception:
        return None


def _arbitration_lib():
    """Lazily import auto.arbitration session-mode store (None when unavailable)."""
    try:
        import auto.arbitration as arb
        return arb
    except ImportError:
        pass
    except Exception:
        return None
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        import auto.arbitration as arb
        return arb
    except Exception:
        return None


def _system_one_lib():
    """Lazily import magic.system_one (None when unavailable)."""
    try:
        import system_one as s1
        return s1
    except ImportError:
        pass
    except Exception:
        return None
    try:
        cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if cli_src not in sys.path:
            sys.path.insert(0, cli_src)
        import magic.system_one as s1
        return s1
    except Exception:
        return None


_system_one_query = None


def _classifier_query_fn():
    """Lazily resolve query_openrouter_system_one (None when unavailable)."""
    global _system_one_query
    if _system_one_query is None:
        _system_one_query = False
        try:
            cli_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if cli_src not in sys.path:
                sys.path.insert(0, cli_src)
            from magic.system_one import query_openrouter_system_one
            _system_one_query = query_openrouter_system_one
        except Exception:
            _system_one_query = False
    return _system_one_query or None
