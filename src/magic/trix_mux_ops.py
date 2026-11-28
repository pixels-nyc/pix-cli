#!/usr/bin/env python3
"""Viewport, freshness, toast, and quick-spawn helpers for trix_mux (UX Wins #4 & #5).

Pure, side-effect-light helpers imported by ``magic.trix_mux``:
- Clip detection & badge formatting (``parse_dims``, ``format_clip_badge``)
- Safe unattached-only Focus-FitPTY guard (``should_auto_fit_focused``)
- Live freshness transparency badges (``format_freshness_badge``)
- Transient action toasts (``set_mux_toast``, ``active_mux_toast``, ``format_toast_bar``)
- Scope-aware tmux quick-spawn arg builder (``build_quick_spawn_args``)
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from magic.termcells import strip_ansi, truncate_ansi  # type: ignore
except Exception:
    try:
        from termcells import strip_ansi, truncate_ansi  # type: ignore
    except Exception:
        import re as _re

        _ANSI_RE = _re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

        def strip_ansi(s: str) -> str:
            return _ANSI_RE.sub("", s or "")

        def truncate_ansi(s: str, max_w: int, pad: bool = True) -> str:
            s = s or ""
            if max_w <= 0:
                return ""
            plain = strip_ansi(s)
            if len(plain) <= max_w:
                return s + (" " * (max_w - len(plain)) if pad else "")
            return plain[:max_w]


_CLIP_TOLERANCE = 2

_TOAST_PREFIXES: Dict[str, str] = {
    "ok": "\x1b[1;30;42m ✓ \x1b[0m \x1b[1;32m",
    "success": "\x1b[1;30;42m ✓ \x1b[0m \x1b[1;32m",
    "warn": "\x1b[1;30;43m ! \x1b[0m \x1b[1;33m",
    "warning": "\x1b[1;30;43m ! \x1b[0m \x1b[1;33m",
    "err": "\x1b[1;37;41m ✕ \x1b[0m \x1b[1;31m",
    "error": "\x1b[1;37;41m ✕ \x1b[0m \x1b[1;31m",
}
_TOAST_DEFAULT_PREFIX = "\x1b[1;30;46m • \x1b[0m \x1b[1;36m"


def parse_dims(dims: str) -> Tuple[int, int]:
    """Parse ``'WxH'`` (or ``'W×H'``) into ``(cols, rows)``; returns ``(0, 0)`` if invalid."""
    raw = str(dims or "").strip()
    if not raw:
        return (0, 0)
    for sep in ("x", "X", "×"):
        if sep in raw:
            w_s, h_s = raw.split(sep, 1)
            try:
                w = int(w_s.strip())
                h = int(h_s.strip())
            except ValueError:
                return (0, 0)
            if w > 0 and h > 0:
                return (w, h)
            return (0, 0)
    return (0, 0)


def format_clip_badge(
    dims: str,
    inner_w: int,
    body_h: int,
    *,
    transformed: bool = False,
) -> str:
    """Return a dim yellow ``✂WxH`` badge when an untransformed PTY exceeds card dims."""
    if transformed:
        return ""
    w, h = parse_dims(dims)
    if w <= 0 or h <= 0:
        return ""
    avail_w = max(0, int(inner_w))
    avail_h = max(0, int(body_h))
    if w > (avail_w + _CLIP_TOLERANCE) or h > (avail_h + _CLIP_TOLERANCE):
        return f"\x1b[2;33m✂{w}×{h}\x1b[0m "
    return ""


def should_auto_fit_focused(
    node: str,
    sock: str,
    window_id: str,
    has_attached_client_fn: Optional[Callable[[str, str, str], bool]],
) -> bool:
    """Return ``True`` only if ``window_id`` is non-empty and has no attached client.

    Fails closed to ``False`` on any exception so mux never resizes a window
    currently viewed by an interactive desktop client.
    """
    wid = str(window_id or "").strip()
    if not wid or has_attached_client_fn is None or not callable(has_attached_client_fn):
        return False
    try:
        return not bool(has_attached_client_fn(node, sock, wid))
    except Exception:
        return False


def format_freshness_badge(
    cache_entry: Any,
    now: float,
    *,
    cache_ttl: float = 2.0,
    is_remote: bool = False,
    is_hub_live: bool = False,
) -> str:
    """Return a compact ANSI freshness indicator for a mux card header.

    - Live Rust hub stream -> green ``●`` dot.
    - Pending remote sweep (no cache entry yet) -> cyan ``sync…``.
    - Stale cache (age > ``cache_ttl``) -> dim yellow ``<N>s``.
    - Fresh local/cached frame -> ``""``.
    """
    if is_hub_live:
        return "\x1b[32m●\x1b[0m "
    if cache_entry is None:
        return "\x1b[2;36msync…\x1b[0m " if is_remote else ""
    try:
        ts = float(cache_entry[1] or 0.0)
    except (TypeError, ValueError, IndexError):
        ts = 0.0
    age = max(0.0, float(now) - ts)
    if age > float(cache_ttl):
        secs = max(1, int(age))
        return f"\x1b[2;33m{secs}s\x1b[0m "
    return ""


def set_mux_toast(
    st: Dict[str, Any],
    text: str,
    *,
    kind: str = "info",
    ttl: float = 2.5,
    now: Optional[float] = None,
) -> None:
    """Store a transient action toast in mux state ``st``."""
    if st is None:
        return
    msg = " ".join(str(text or "").splitlines()).strip()
    if not msg or float(ttl) <= 0.0:
        st.pop("_mux_toast", None)
        return
    ts = time.monotonic() if now is None else float(now)
    st["_mux_toast"] = {
        "text": msg,
        "kind": str(kind or "info"),
        "expires_at": ts + float(ttl),
    }


def active_mux_toast(
    st: Dict[str, Any],
    now: Optional[float] = None,
) -> Optional[Tuple[str, str]]:
    """Return ``(text, kind)`` if an unexpired toast is active, clearing expired ones."""
    if not st:
        return None
    toast = st.get("_mux_toast")
    if not isinstance(toast, dict):
        return None
    ts = time.monotonic() if now is None else float(now)
    try:
        expires_at = float(toast.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        st.pop("_mux_toast", None)
        return None
    if ts >= expires_at:
        st.pop("_mux_toast", None)
        return None
    text = str(toast.get("text") or "").strip()
    if not text:
        st.pop("_mux_toast", None)
        return None
    return (text, str(toast.get("kind") or "info"))


def format_toast_bar(text: str, kind: str, width: int) -> str:
    """Format a single-line ANSI toast bar padded/truncated to ``width`` cells."""
    w = int(width)
    if w <= 0:
        return ""
    clean = " ".join(str(text or "").splitlines()).strip()
    prefix = _TOAST_PREFIXES.get(str(kind or "info").lower(), _TOAST_DEFAULT_PREFIX)
    bar = f"{prefix}{clean}\x1b[0m"
    return truncate_ansi(bar, w, pad=True)


def build_quick_spawn_args(
    cur: Optional[Dict[str, Any]],
    default_session: str = "",
) -> Optional[List[str]]:
    """Build safe tmux ``new-window`` args targeting the focused card's session."""
    sess = ""
    if isinstance(cur, dict):
        sess = str(cur.get("session") or "").strip()
    if not sess:
        sess = str(default_session or "").strip()
    sess = sess.rstrip(":")
    if not sess:
        return None
    return ["new-window", "-t", f"{sess}:", "-c", "#{pane_current_path}"]
