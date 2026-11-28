#!/usr/bin/env python3
"""Headless-first display routing for PiX OS test runners.

Canonical rule (TESTING_RULES.md section 6): graphical suites run on a
nori headless slot (head 1..N) and never on the host head 0 compositor,
so test windows stop popping onto the operator's live desktop.

Both canonical runners (`pixos test` via test_runner.py and
run_all_tests.py) apply :func:`scoped_test_env` to every suite
subprocess. Selection order:

1. ``PIXOS_TEST_HEAD`` (``pixos test --head N`` / ``run_all_tests.py
   --head N`` sets it for the run): numeric slot, or ``0``/``host`` to
   opt back into the ambient host display.
2. Default head 1, falling forward to the first live slot 1..8.
3. No live slot: strip display vars so GUI suites skip cleanly.

The module is dependency-free (stdlib only) so runners can import it
without dragging in compositor managers.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

TEST_HEAD_ENV = "PIXOS_TEST_HEAD"
TEST_DISPLAY_ENV = "PIXOS_TEST_DISPLAY"
TEST_NOTIFY_ENV = "PIXOS_TEST_NOTIFY"
TEST_SIZE_ENV = "PIXOS_TEST_SIZE"
DEFAULT_TEST_HEAD = 1
MAX_SLOT_PROBE = 8
HOST_OPT_INS = frozenset({"0", "host", "head0", "head-0"})

# Canonical test-head geometry: every graphical suite renders at this
# size so window-fit assertions are reproducible across slots, agents,
# and runs. Refinable via prefs/env/flags, never ambient.
CANONICAL_SIZE = "1920x1200"

__all__ = [
    "TEST_HEAD_ENV",
    "TEST_DISPLAY_ENV",
    "TEST_NOTIFY_ENV",
    "TEST_SIZE_ENV",
    "CANONICAL_SIZE",
    "DEFAULT_TEST_HEAD",
    "MAX_SLOT_PROBE",
    "HOST_OPT_INS",
    "normalize_test_head",
    "runtime_dir",
    "is_head_live",
    "first_live_slot",
    "display_socket_name",
    "slot_ipc_socket",
    "scoped_test_env",
    "describe_test_display",
    "maybe_notify",
    "resolve_test_head",
    "canonical_size",
    "head_geometry",
    "ensure_head_geometry",
]


def normalize_test_head(raw: Optional[str] = None) -> int:
    """Parse the requested test head; 0 means the host opt-in.

    Chain: explicit arg > env > agent/user prefs > built-in default.
    """
    if raw is None:
        raw = os.environ.get(TEST_HEAD_ENV, "")
    text = raw.strip().lower()
    if not text:
        try:
            from common.test_prefs import get_pref
        except ImportError:
            get_pref = None  # type: ignore[assignment]
        if get_pref is not None:
            try:
                stored = get_pref("head")
            except Exception:
                stored = None
            if stored is not None:
                text = str(stored).strip().lower()
    if not text:
        return DEFAULT_TEST_HEAD
    if text in HOST_OPT_INS:
        return 0
    try:
        head = int(text)
    except (TypeError, ValueError):
        return DEFAULT_TEST_HEAD
    if head < 0:
        return DEFAULT_TEST_HEAD
    return head


def runtime_dir() -> Path:
    """XDG runtime dir honoring the environment override."""
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))


def _test_unix_socket(sock_path: Path | str, timeout: float = 0.2) -> bool:
    """Verifies if a UNIX domain socket is alive and accepting connections."""
    p = Path(sock_path)
    if not p.is_socket():
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(str(p))
        s.close()
        return True
    except Exception:
        return False


def display_socket_name(head: int, run: Optional[Path] = None) -> Optional[str]:
    """Display socket name for a head, preferring the canonical link."""
    run = run or runtime_dir()
    if head <= 0:
        return None
    canonical = f"wayland-head{head}"
    if (run / canonical).exists() and _test_unix_socket(run / canonical):
        return canonical
    raw = f"wayland-nori-{head}"
    if (run / raw).exists() and _test_unix_socket(run / raw):
        return raw
    return None


def slot_ipc_socket(head: int, run: Optional[Path] = None) -> Optional[str]:
    """IPC socket path for a slot head, newest match wins."""
    run = run or runtime_dir()
    if head <= 0:
        return None
    link = run / f"ipc-head{head}.sock"
    if link.exists():
        return str(link)
    cands = sorted(
        run.glob(f"niri.wayland-nori-{head}.*.sock"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
    )
    if cands:
        return str(cands[-1])
    return None


def _socket_connectable(path: Path, timeout: float = 1.0) -> bool:
    """True when a unix socket accepts a connection (no stale files)."""
    import socket as _socket

    try:
        sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    except OSError:
        return False
    try:
        sock.settimeout(timeout)
        sock.connect(str(path))
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return True


def is_head_live(head: int, run: Optional[Path] = None) -> bool:
    """A slot head is live when a display or IPC socket answers.

    Existence alone is not enough: crashed nori slots leave stale
    socket files behind, and routing GUI suites at a dead socket
    segfaults Gtk instead of skipping cleanly.
    """
    if head <= 0:
        return False
    run = run or runtime_dir()
    disp = display_socket_name(head, run)
    if disp and _socket_connectable(run / disp):
        return True
    ipc = slot_ipc_socket(head, run)
    if ipc and _socket_connectable(Path(ipc)):
        return True
    return False


def resolve_test_head(run: Optional[Path] = None) -> int:
    """Requested test head: explicit wins, else first live slot.

    Returns the requested head even when dead so callers can strip
    display vars (GUI suites skip) rather than guess wrong.
    """
    requested = normalize_test_head()
    if requested <= 0:
        return 0
    if is_head_live(requested, run):
        return requested
    fallback = first_live_slot(run)
    return fallback if fallback is not None else requested


def first_live_slot(run: Optional[Path] = None,
                    limit: int = MAX_SLOT_PROBE) -> Optional[int]:
    """First live slot head 1..limit, or None when no slot is up."""
    run = run or runtime_dir()
    try:
        cap = max(1, min(int(limit), 64))
    except (TypeError, ValueError):
        cap = MAX_SLOT_PROBE
    for head in range(1, cap + 1):
        if is_head_live(head, run):
            return head
    return None


def scoped_test_env(env: Dict[str, str], head: int,
                    runtime_dir: Optional[Path] = None) -> Dict[str, str]:
    """Route a suite env at a test head without touching head 0.

    - head 0 (explicit opt-in): ambient display untouched.
    - live slot: WAYLAND_DISPLAY/NIRI_SOCKET + PIXOS_HEAD markers point
      at the slot; the host DISPLAY is replaced (never inherited) so X
      clients cannot land on the host either.
    - dead slot: display vars are stripped so GUI suites skip.
    """
    out = dict(env)
    if head <= 0:
        out[TEST_DISPLAY_ENV] = "head0"
        return out
    run = runtime_dir or globals()["runtime_dir"]()
    disp = display_socket_name(head, run)
    if not disp or not is_head_live(head, run):
        for var in ("WAYLAND_DISPLAY", "WAYLAND_SOCKET", "DISPLAY",
                    "NIRI_SOCKET", "SWAYSOCK"):
            out.pop(var, None)
        out.pop("PIXOS_SLOT", None)
        out.pop("NORI_HEADLESS_SLOT", None)
        out[TEST_DISPLAY_ENV] = "none"
        return out
    out["WAYLAND_DISPLAY"] = disp
    out.pop("WAYLAND_SOCKET", None)
    out["DISPLAY"] = f":{head + 1}"
    out["PIXOS_HEAD"] = str(head)
    out["PIXOS_HEAD_ROLE"] = "slot"
    out["PIXOS_SLOT"] = str(head)
    out["NORI_HEADLESS_SLOT"] = str(head)
    ipc = slot_ipc_socket(head, run)
    if ipc:
        out["NIRI_SOCKET"] = ipc
    else:
        out.pop("NIRI_SOCKET", None)
    out["GDK_BACKEND"] = "wayland"
    out.setdefault("QT_QPA_PLATFORM", "wayland")
    out.setdefault("XDG_CURRENT_DESKTOP", "niri")
    out[TEST_DISPLAY_ENV] = f"head{head}"
    out[TEST_SIZE_ENV] = canonical_size()
    return out


def describe_test_display(head: int,
                          run: Optional[Path] = None) -> Dict[str, object]:
    """One-line status payload for runner banners and logs."""
    if head <= 0:
        return {"head": 0, "mode": "host",
                "detail": "ambient host display (explicit opt-in)"}
    disp = display_socket_name(head, run)
    if disp and is_head_live(head, run):
        return {"head": head, "mode": "slot", "display": disp,
                "detail": f"nori slot on {disp}"}
    return {"head": head, "mode": "none",
            "detail": "no live nori slot; display vars stripped (GUI suites skip)"}


def canonical_size(explicit: Optional[str] = None) -> str:
    """Effective canonical geometry: explicit > env > prefs > builtin."""
    if explicit and explicit.strip():
        return explicit.strip().lower()
    env_val = (os.environ.get(TEST_SIZE_ENV) or "").strip().lower()
    if env_val:
        return env_val
    try:
        from common.test_prefs import get_pref
    except ImportError:
        get_pref = None  # type: ignore[assignment]
    if get_pref is not None:
        try:
            stored = get_pref("size")
        except Exception:
            stored = None
        if isinstance(stored, str) and stored.strip():
            return stored.strip().lower()
    return CANONICAL_SIZE


def _nori_bin() -> Optional[str]:
    return shutil.which("nori")


def head_geometry(head: int, run: Optional[Path] = None) -> Optional[Tuple[int, int]]:
    """Live logical size of a slot head via `nori msg outputs -j`.

    Returns (width, height) or None when the slot is unreachable,
    headless output is absent, or parsing fails. Never raises.
    """
    if head <= 0:
        return None
    niri_sock = slot_ipc_socket(head, run)
    nori = _nori_bin()
    if not niri_sock or not nori:
        return None
    try:
        proc = subprocess.run(
            [nori, "msg", "-j", "outputs"],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, "NIRI_SOCKET": niri_sock},
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        outputs = json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    # Shape: {"headless-1": {"logical": {"width", "height"}, ...}, ...}
    if not isinstance(outputs, dict):
        return None
    for name, out in outputs.items():
        if not isinstance(out, dict):
            continue
        logical = out.get("logical")
        if isinstance(logical, dict):
            w, h = logical.get("width"), logical.get("height")
            if isinstance(w, int) and isinstance(h, int):
                if "headless" in str(name) or len(outputs) == 1:
                    return (w, h)
        modes = out.get("modes")
        idx = out.get("current_mode")
        if isinstance(modes, list) and isinstance(idx, int) and 0 <= idx < len(modes):
            mode = modes[idx]
            if isinstance(mode, dict):
                w, h = mode.get("width"), mode.get("height")
                if isinstance(w, int) and isinstance(h, int):
                    if "headless" in str(name) or len(outputs) == 1:
                        return (w, h)
    return None


def ensure_head_geometry(head: int, size: Optional[str] = None,
                         run: Optional[Path] = None) -> Dict[str, object]:
    """Resize a slot head to the canonical size when drifted.

    Returns a status dict: {"head", "want", "have", "resized", "detail"}.
    Head 0 (host opt-in) is never touched. Never raises; failures are
    reported in the dict so runners can warn instead of crashing.
    """
    want = canonical_size(size)
    if head <= 0:
        return {"head": head, "want": want, "have": None,
                "resized": False, "detail": "host head: never resized"}
    have = head_geometry(head, run)
    have_s = f"{have[0]}x{have[1]}" if have else None
    if have_s == want:
        return {"head": head, "want": want, "have": have_s,
                "resized": False, "detail": f"already {want}"}
    niri_sock = slot_ipc_socket(head, run)
    nori = _nori_bin()
    if not niri_sock or not nori:
        return {"head": head, "want": want, "have": have_s,
                "resized": False,
                "detail": "slot unreachable (no IPC socket or nori binary)"}
    try:
        w, h = want.lower().split("x", 1)
        proc = subprocess.run(
            [nori, "msg", "output", "headless-1", "custom-mode",
             f"{int(w)}x{int(h)}@60"],
            capture_output=True, text=True, timeout=15,
            env={**os.environ, "NIRI_SOCKET": niri_sock},
            check=False,
        )
    except Exception as exc:
        return {"head": head, "want": want, "have": have_s,
                "resized": False, "detail": f"resize failed: {exc}"}
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return {"head": head, "want": want, "have": have_s,
                "resized": False,
                "detail": f"resize rejected: {err[0] if err else 'unknown'}"}
    return {"head": head, "want": want, "have": have_s,
            "resized": True,
            "detail": f"resized {have_s or 'unknown'} -> {want}"}


def maybe_notify(title: str, body: str, urgency: str = "normal") -> bool:
    """Best-effort desktop ping, only when the dev opted in.

    Runners never notify by default (headless agents, cron gates);
    ``PIXOS_TEST_NOTIFY=1`` in the operator's dev shell enables
    failure / no-slot pings on their main session. Never raises.
    """
    if os.environ.get(TEST_NOTIFY_ENV) != "1":
        return False
    if not shutil.which("notify-send"):
        return False
    try:
        subprocess.run(
            ["notify-send", "-a", "PiX OS Tests", "-u", urgency,
             title, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
        return True
    except Exception:
        return False
