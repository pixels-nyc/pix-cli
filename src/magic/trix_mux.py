"""trix_mux: lazy multiplexing viewer for trix (Shift+X toggle).

Renders scoped tmux panes as ANSI-safe, box-framed live terminal cards:
exact cell-width truncation via magic.termcells (never slices mid-escape,
resets SGR at every border), smart bottom-biased viewport tails, and
master/stack tiling synced with awesomemux.py (@current_layout, @mwfact,
@master_pane_id).

Scope follows cursor: col1 socket -> all its sessions' panes; col2
session -> its panes; col2 window/pane -> that window.

Lazily imported on first X press: `from magic import trix_mux`.
"""

from __future__ import annotations

import collections
import json
import math
import os
import re
import shlex
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from mux.telemetry import emit as _mux_telem  # type: ignore
except Exception:
    def _mux_telem(*_args, **_kwargs) -> None:  # type: ignore
        return None

try:
    from mux.xform_lease import (  # type: ignore
        acquire_lease as _acquire_xform_lease,
        build_atomic_xform_cmd as _build_atomic_xform_cmd,
        build_restore_xform_cmds as _build_restore_xform_cmds,
        can_claim_server_lease as _can_claim_server_lease,
        decode_orig as _decode_xform_orig,
        encode_orig as _encode_xform_orig,
        is_lease_expired as _is_xform_lease_expired,
        make_owner_id as _make_xform_owner,
        read_lease as _read_xform_lease,
        release_lease as _release_xform_lease,
    )
except Exception:
    def _acquire_xform_lease(_sock, _wid, *, pid, req_ts, w, h, orig_w, orig_h, orig_ws="", **_kw):  # type: ignore
        return True, {"pid": pid, "req_ts": req_ts, "w": w, "h": h, "orig_w": orig_w, "orig_h": orig_h, "orig_ws": orig_ws}
    def _read_xform_lease(_sock, _wid, **_kw):  # type: ignore
        return None
    def _release_xform_lease(_sock, _wid, *, pid, **_kw):  # type: ignore
        return True, None
    def _make_xform_owner(pid=None, host=None):  # type: ignore
        return f"local:{pid or os.getpid()}"
    def _encode_xform_orig(orig_w, orig_h, orig_ws=""):  # type: ignore
        return f"{orig_w}x{orig_h}:{orig_ws}"
    def _decode_xform_orig(_raw):  # type: ignore
        return 0, 0, ""
    def _is_xform_lease_expired(_owner, _ts_str, **_kw):  # type: ignore
        return True
    def _can_claim_server_lease(_tag, _owner, _ts_str, **_kw):  # type: ignore
        return True
    def _build_atomic_xform_cmd(target, w, h, *, owner, ts, orig="", pane_id="", multi_pane=False):  # type: ignore
        cmd = ["set-window-option", "-t", str(target), "window-size", "manual", ";",
               "set-window-option", "-t", str(target), "@trix_xform", "1", ";",
               "resize-window", "-t", str(target), "-x", str(w), "-y", str(h)]
        if multi_pane and pane_id:
            cmd.extend([";", "resize-pane", "-t", str(pane_id), "-x", str(w), "-y", str(h)])
        return cmd
    def _build_restore_xform_cmds(wid, *, snap, orig_ws="", orig_w=0, orig_h=0):  # type: ignore
        cmd = (["resize-window", "-A", "-t", wid, ";"] if snap
               else (["resize-window", "-t", wid, "-x", str(orig_w), "-y", str(orig_h), ";"]
                     if orig_w >= 20 and orig_h >= 6 else []))
        cmd.extend(["set-window-option", "-u", "-t", wid, "window-size", ";",
                    "set-window-option", "-u", "-t", wid, "@trix_xform"])
        return cmd

try:
    from magic.termcells import (
        get_visible_width, strip_ansi, strip_osc, truncate_ansi,
        truncate_ansi_batch,
    )
except Exception:  # pragma: no cover - fallback for bare imports
    try:
        from termcells import (  # type: ignore
            get_visible_width, strip_ansi, strip_osc, truncate_ansi,
            truncate_ansi_batch,
        )
    except Exception:
        def strip_osc(s: str) -> str:
            return s or ""

        def strip_ansi(s: str) -> str:
            return s or ""

        def get_visible_width(s: str) -> int:
            return len(strip_ansi(s))

        def truncate_ansi(s: str, w: int, pad: bool = True) -> str:
            s = s or ""
            return s[:w].ljust(w) if pad else s[:w]

        def truncate_ansi_batch(lines, w: int, pad: bool = True):
            return [truncate_ansi(ln, w, pad=pad) for ln in lines]

DEBOUNCE_S = 0.15
CACHE_TTL = 2.0
MUX_SCRIPT = os.path.expanduser("~/.config/tmux/scripts/awesomemux.py")
_TLS = threading.local()


# Module-global viewer state: one trix process owns one mux view.
# (Earlier per-object `app._mux_view` storage was observed resetting
# between keypress and paint in the live session, so the toggle never
# held. Global-by-construction cannot be dropped by object churn.)
_MUX: Dict[str, Any] = {"on": False, "rows": [], "scope": "",
                        "built_at": 0.0, "cache": {}, "busy": False,
                        "idx": 0, "layout": "tile",
                        "hit_rects": [], "header_pills": [],
                        "last_click_idx": -1, "last_click_ts": 0.0,
                        "last_esc_ts": 0.0, "help_open": False,
                        "transforms": {}, "auto_transform": False,
                        "pending_auto_transform": False,
                        "focus_weighted": True,
                        "all_view": False}
_MUX_TICKER_STARTED = False

_MUX_LOCK = threading.RLock()
try:
    from magic.trix_mux_layouts import (
        MUX_LAYOUTS as _MUX_LAYOUTS,
        compute_center_layout,
        compute_columns_layout,
        compute_tile_nmaster_layout,
        compute_tile_top_layout,
        dissolve_materialized_window,
        materialize_scope_to_window,
        paginate_rows,
        render_compact_card_lines,
        spatial_step,
    )
except Exception:
    _MUX_LAYOUTS = ("tile", "center", "columns", "tile-top", "fair", "fleet", "max", "list")
    compute_center_layout = None  # type: ignore
    compute_columns_layout = None  # type: ignore
    compute_tile_nmaster_layout = None  # type: ignore
    compute_tile_top_layout = None  # type: ignore
    dissolve_materialized_window = None  # type: ignore
    materialize_scope_to_window = None  # type: ignore
    paginate_rows = None  # type: ignore
    render_compact_card_lines = None  # type: ignore
    spatial_step = None  # type: ignore

try:
    from magic.trix_mux_menus import (
        card_titlebar_buttons,
        close_menu,
        handle_menu_key,
        handle_menu_mouse,
        hit_card_titlebar_button,
        is_menu_open,
        open_card_context_menu,
        open_header_popover,
        render_menu_overlay,
    )
except Exception:
    card_titlebar_buttons = None  # type: ignore
    close_menu = None  # type: ignore
    handle_menu_key = None  # type: ignore
    handle_menu_mouse = None  # type: ignore
    hit_card_titlebar_button = None  # type: ignore
    is_menu_open = None  # type: ignore
    open_card_context_menu = None  # type: ignore
    open_header_popover = None  # type: ignore
    render_menu_overlay = None  # type: ignore

try:
    from magic.trix_mux_triage import (
        classify_pane_tail,
        format_activity_pill,
        quick_approve_payload,
        sort_attention_rows,
    )
except Exception:
    classify_pane_tail = None  # type: ignore
    format_activity_pill = None  # type: ignore
    quick_approve_payload = None  # type: ignore
    sort_attention_rows = None  # type: ignore

try:
    from magic.trix_mux_ops import (
        active_mux_toast,
        build_quick_spawn_args,
        format_clip_badge,
        format_freshness_badge,
        format_toast_bar,
        set_mux_toast,
        should_auto_fit_focused,
    )
except Exception:
    active_mux_toast = None  # type: ignore
    build_quick_spawn_args = None  # type: ignore
    format_clip_badge = None  # type: ignore
    format_freshness_badge = None  # type: ignore
    format_toast_bar = None  # type: ignore
    set_mux_toast = None  # type: ignore
    should_auto_fit_focused = None  # type: ignore
_DEFAULT_SCOPE_PREFS_FILE = os.path.expanduser("~/.config/pixos/trix_mux_views.json")
_SCOPE_PREFS_FILE = _DEFAULT_SCOPE_PREFS_FILE
_SCOPE_PREFS_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def _get_scope_prefs() -> Dict[str, Dict[str, Any]]:
    """Load persisted per-scope mux layout & master preferences once."""
    global _SCOPE_PREFS_CACHE
    if _SCOPE_PREFS_CACHE is not None:
        return _SCOPE_PREFS_CACHE
    if os.environ.get("PYTEST_CURRENT_TEST") and _SCOPE_PREFS_FILE == _DEFAULT_SCOPE_PREFS_FILE:
        _SCOPE_PREFS_CACHE = {}
        return _SCOPE_PREFS_CACHE
    try:
        if os.path.isfile(_SCOPE_PREFS_FILE):
            with open(_SCOPE_PREFS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _SCOPE_PREFS_CACHE = data
                return _SCOPE_PREFS_CACHE
    except Exception:
        pass
    _SCOPE_PREFS_CACHE = {}
    return _SCOPE_PREFS_CACHE


def _record_scope_pref(st: Dict[str, Any], *, layout: Optional[str] = None,
                       master_key: Optional[tuple] = None) -> None:
    """Persist per-scope mux layout/master preference in memory and on disk."""
    scope = st.get("scope") or ""
    if not scope:
        return
    prefs = _get_scope_prefs()
    rec = dict(prefs.get(scope) or {})
    if layout is not None and layout in _MUX_LAYOUTS:
        rec["layout"] = layout
    if master_key is not None and len(master_key) == 3 and master_key[2]:
        rec["master_key"] = list(master_key)
    prefs[scope] = rec
    if len(prefs) > 64:
        # Evict oldest entries to keep file compact.
        for k in list(prefs.keys())[:-64]:
            prefs.pop(k, None)
    if os.environ.get("PYTEST_CURRENT_TEST") and _SCOPE_PREFS_FILE == _DEFAULT_SCOPE_PREFS_FILE:
        return
    try:
        os.makedirs(os.path.dirname(_SCOPE_PREFS_FILE), exist_ok=True)
        tmp = f"{_SCOPE_PREFS_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=2)
        os.replace(tmp, _SCOPE_PREFS_FILE)
    except Exception:
        pass


def _set_mux_layout(app, st: Dict[str, Any], new_l: str) -> None:
    """Switch mux layout, retire stale transforms, and persist per-scope pref."""
    if new_l not in _MUX_LAYOUTS:
        new_l = "tile"
    try:
        retire_transforms(app, silent=True, async_restore=True)
    except Exception:
        pass
    st["layout"] = new_l
    if st.get("auto_transform"):
        st["pending_auto_transform"] = True
        st["auto_transform_at"] = time.monotonic()
    _record_scope_pref(st, layout=new_l)
    try:
        app.set_status(f"Mux layout: {new_l}")
        app.mark_dirty()
    except Exception:
        pass


def _mux_state(app) -> Dict[str, Any]:
    return _MUX


def is_on(app) -> bool:
    try:
        return bool(_mux_state(app).get("on"))
    except Exception:
        return False


def _ensure_mux_ticker(app) -> None:
    """Background 1.5s pulse while mux is open so live panes animate continuously."""
    global _MUX_TICKER_STARTED
    if _MUX_TICKER_STARTED:
        return
    _MUX_TICKER_STARTED = True

    def _loop() -> None:
        last_state_refresh = 0.0
        while True:
            time.sleep(1.5)
            if not _MUX.get("on"):
                continue
            retired_any = False
            try:
                for (tn, ts, tw) in list((_MUX.get("transforms") or {}).keys()):
                    if _has_attached_client(tn, ts, tw):
                        retire_one_transform(app, tn, ts, tw)
                        retired_any = True
            except Exception:
                pass
            now_t = time.monotonic()
            if now_t - last_state_refresh >= CACHE_TTL:
                last_state_refresh = now_t
                try:
                    st_obj = getattr(app, "state", None)
                    if (st_obj is not None
                            and not getattr(st_obj, "paused", False)
                            and callable(getattr(st_obj, "refresh_local", None))):
                        st_obj.refresh_local()
                except Exception:
                    pass
            try:
                rows_m = _MUX.get("rows") or []
                hub_panes = _MUX.get("_rust_hub_panes") or {}
                has_non_hub = any(
                    (r.get("node", "local") or "local") != "local"
                    or (
                        "local",
                        r.get("socket", "default") or "default",
                        r.get("pane_id", "") or "",
                    ) not in hub_panes
                    for r in rows_m
                )
                if (retired_any or has_non_hub or _MUX.get("local_built_at", 0.0) == 0.0) and hasattr(app, "mark_dirty"):
                    app.mark_dirty()
            except Exception:
                pass

    threading.Thread(target=_loop, name="trix-mux-ticker", daemon=True).start()


def _parse_pane_dims(dims: str) -> Tuple[int, int]:
    """Parse 'WxH' into (rows, cols), defaulting to (24, 80)."""
    try:
        if "x" in (dims or ""):
            w_s, h_s = dims.split("x", 1)
            return max(4, min(int(h_s), 500)), max(10, min(int(w_s), 500))
    except Exception:
        pass
    return 24, 80


def _clear_visible_subscriptions(st: Dict[str, Any]) -> None:
    """Unsubscribe all active visible-card %output & lifecycle callbacks."""
    subs = st.pop("_vis_subs", None)
    if subs:
        for k, (cs, cb) in list(subs.items()):
            try:
                cs.unsubscribe(k[2], cb)
            except Exception:
                pass
    lc_subs = st.pop("_vt_lifecycle", None)
    if lc_subs:
        for _lk, (cs, lcb) in list(lc_subs.items()):
            try:
                if hasattr(cs, "unsubscribe_lifecycle"):
                    cs.unsubscribe_lifecycle(lcb)
            except Exception:
                pass
    vts = st.pop("_vt_grids", None)
    if vts:
        for vt_entry in vts.values():
            try:
                vt_entry["vt"].close()
            except Exception:
                pass
    hubs = st.pop("_rust_hubs", None)
    if hubs:
        for hub in hubs.values():
            try:
                hub.close()
            except Exception:
                pass
    st.pop("_rust_hub_panes", None)


def _capture_vt_seed(sock: str, pane_id: str, node: str = "local") -> Tuple[bytes, Optional[List[str]]]:
    """Capture visible screen + cursor coordinates in one tmux -C round-trip."""
    import shlex as _shlex
    raw: Optional[str] = None
    cy, cx = 0, 0
    q_pid = _shlex.quote(str(pane_id))
    try:
        from magic.tree_navigator import get_control_session as _gcs
        cs = _gcs(sock, node=node)
        if cs and cs.alive():
            combined = cs.run_command(
                f"display-message -p -t {q_pid} '__CUR__:#{{cursor_y}}:#{{cursor_x}}' ; capture-pane -e -p -t {q_pid}",
                timeout=0.25,
            )
            if combined is not None:
                lines = combined.splitlines()
                if lines and lines[0].startswith("__CUR__:"):
                    parts = lines[0].split(":")
                    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                        cy, cx = int(parts[1]), int(parts[2])
                    raw = "\n".join(lines[1:])
                else:
                    raw = combined
    except Exception:
        pass
    if raw is None and node == "local":
        raw = _run(sock, ["capture-pane", "-e", "-p", "-t", pane_id])
        cur_s = _run(sock, ["display-message", "-p", "-t", pane_id, "#{cursor_y} #{cursor_x}"])
        parts = (cur_s or "").strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            cy, cx = int(parts[0]), int(parts[1])
    if raw is None:
        return b"", None
    screen_lines = raw.splitlines()
    body = "\r\n".join(screen_lines).encode("utf-8", "replace")
    cursor_seq = f"\x1b[{cy + 1};{cx + 1}H".encode("ascii")
    return b"\x1b[2J\x1b[H" + body + cursor_seq, _clean_tail(raw)


def _get_cache_epoch(st: Dict[str, Any], k: Tuple[str, str, str]) -> int:
    with _MUX_LOCK:
        return int((st.get("_cache_epochs") or {}).get(k, 0))


def _bump_cache_epoch(st: Dict[str, Any], k: Tuple[str, str, str]) -> int:
    with _MUX_LOCK:
        epochs = st.setdefault("_cache_epochs", {})
        nxt = int(epochs.get(k, 0)) + 1
        epochs[k] = nxt
        return nxt


def _store_clean_cache(st: Dict[str, Any], k: Tuple[str, str, str],
                       clean_lines: List[str], now_ts: float,
                       *, expected_epoch: Optional[int] = None) -> bool:
    """Update st['cache'][k] under _MUX_LOCK, dropping stale epoch writes and brief flashes."""
    with _MUX_LOCK:
        if expected_epoch is not None:
            cur_epoch = int((st.get("_cache_epochs") or {}).get(k, 0))
            if cur_epoch != expected_epoch:
                return False
        cache = st.setdefault("cache", {})
        if not clean_lines:
            prev = cache.get(k)
            if prev and len(prev[0]) >= 2 and (now_ts - float(prev[1] or 0.0)) < 0.25:
                return False
        cache[k] = (clean_lines, now_ts)
        ccache = st.get("_card_cache")
        if ccache:
            for ck in list(ccache.keys()):
                if ck[:3] == k:
                    ccache.pop(ck, None)
        return True


def _schedule_remote_batch_refresh(app, st: Dict[str, Any], node: str, sock: str,
                                   pane_id: str, get_control_session) -> None:
    """Queue a non-blocking batched tmux -C capture-pane for remote panes."""
    with _MUX_LOCK:
        q = st.setdefault("_remote_cap_queue", {})
        inflight = st.setdefault("_remote_cap_inflight", set())
        ns = (node, sock)
        q.setdefault(ns, set()).add(pane_id)
        if ns in inflight:
            return
        inflight.add(ns)
        _gen = st.get("_gen", 0)

    def _run_bg() -> None:
        try:
            while True:
                with _MUX_LOCK:
                    batch = sorted(q.pop(ns, set()))
                    cur_gen = st.get("_gen", 0)
                    epochs_before = {
                        (node, sock, pid): int((st.get("_cache_epochs") or {}).get((node, sock, pid), 0))
                        for pid in batch
                    }
                if not batch or cur_gen != _gen:
                    break
                cs = get_control_session(sock, node=node)
                if not cs or not cs.alive():
                    break
                res = cs.capture_panes_batch(batch, timeout=0.8)
                now_b = time.monotonic()
                if res and st.get("_gen", 0) == _gen:
                    for pid, raw in res.items():
                        k = (node, sock, pid)
                        _store_clean_cache(
                            st, k, _clean_tail(raw), now_b,
                            expected_epoch=epochs_before.get(k),
                        )
                    try:
                        if hasattr(app, "mark_dirty"):
                            app.mark_dirty()
                    except Exception:
                        pass
                with _MUX_LOCK:
                    if not q.get(ns):
                        break
        except Exception:
            pass
        finally:
            with _MUX_LOCK:
                inflight.discard(ns)

    try:
        threading.Thread(target=_run_bg, name=f"mux-rcap-{node}", daemon=True).start()
    except Exception:
        with _MUX_LOCK:
            inflight.discard(ns)


def _sync_visible_subscriptions(app, st: Dict[str, Any], rows: List[Dict[str, Any]],
                                hit: List[Tuple[int, int, int, int, int]],
                                sock: str) -> None:
    """Maintain %output + RustVtGrid & lifecycle subscriptions for visible cards."""
    vis_keys: set = set()
    row_by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for _, _, _, _, ridx in hit:
        if 0 <= ridx < len(rows):
            r = rows[ridx]
            rn = r.get("node", "local") or "local"
            rs = r.get("socket", sock) or "default"
            rp = r.get("pane_id", "")
            if rp and not r.get("dead"):
                k = (rn, rs, rp)
                vis_keys.add(k)
                row_by_key[k] = r
    subs = st.setdefault("_vis_subs", {})
    vts = st.setdefault("_vt_grids", {})
    for k in list(subs.keys()):
        if k not in vis_keys:
            cs, cb = subs.pop(k)
            try:
                cs.unsubscribe(k[2], cb)
            except Exception:
                pass
            vt_entry = vts.pop(k, None)
            if vt_entry is not None:
                try:
                    vt_entry["vt"].close()
                except Exception:
                    pass
    if not vis_keys:
        return
    # Fast-path for local sockets when RustMuxHub + real TreeNavigator are available:
    # off-GIL tmux -C reader decodes %output + feeds vt100 + wakes app._wake_w.
    if getattr(app, "stream_manager", None) is not None:
        try:
            from magic.termcells import RustMuxHub, mux_hub_available
            if mux_hub_available():
                hubs = st.setdefault("_rust_hubs", {})
                hub_panes = st.setdefault("_rust_hub_panes", {})
                local_vis = {k: row_by_key[k] for k in vis_keys if k[0] == "local"}
                active_hub_keys = {
                    (rs, (r.get("session", "") or ""))
                    for (_rn, rs, _rp), r in local_vis.items()
                }
                for hk in list(hub_panes.keys()):
                    if hk not in local_vis:
                        hkey = hub_panes.pop(hk)
                        h = hubs.get(hkey)
                        if h is not None:
                            h.unregister_pane(hk[2])
                for hkey in list(hubs.keys()):
                    if hkey not in active_hub_keys:
                        h = hubs.pop(hkey)
                        try:
                            h.close()
                        except Exception:
                            pass
                wake_fd = getattr(app, "_wake_w", None)
                wfd = int(wake_fd) if isinstance(wake_fd, int) else -1
                now_h = time.monotonic()
                cap_ts = st.setdefault("_rust_hub_cap_ts", {})
                cur_idx_h = st.get("idx", 0)
                cur_row_h = rows[cur_idx_h] if (rows and 0 <= cur_idx_h < len(rows)) else None
                focused_k = (
                    ((cur_row_h.get("node", "local") or "local"),
                     (cur_row_h.get("socket", sock) or "default"),
                     (cur_row_h.get("pane_id", "") or ""))
                    if cur_row_h else None
                )
                hub_dims = st.setdefault("_rust_hub_dims", {})
                for k, r in local_vis.items():
                    _rn, rs, rp = k
                    r_sess = r.get("session", "") or ""
                    hkey = (rs, r_sess)
                    pr, pc = _parse_pane_dims(r.get("dims", ""))
                    hub = hubs.get(hkey)
                    if hub is None:
                        s_args = " ".join(_base_cmd(rs)[1:])
                        hub = RustMuxHub(s_args, wake_fd=wfd)
                        if r_sess:
                            hub.switch_session(r_sess)
                        hubs[hkey] = hub
                    is_new = k not in hub_panes
                    resized = hub_dims.get(k) != (pr, pc)
                    if is_new or resized:
                        seed_bytes, clean_lines = _capture_vt_seed(rs, rp, "local")
                        hub.register_pane(rp, pr, pc, seed_bytes)
                        hub_panes[k] = hkey
                        hub_dims[k] = (pr, pc)
                        if clean_lines is not None:
                            _store_clean_cache(st, k, clean_lines, now_h)
                        cap_ts[k] = now_h
                    else:
                        hub.register_pane(rp, pr, pc, b"")
                        hub_panes[k] = hkey
                        tail_h = hub.render_tail_if_dirty(rp, 60)
                        min_dt = 0.033 if k == focused_k else 0.120
                        if tail_h is not None and (now_h - cap_ts.get(k, 0.0)) >= min_dt:
                            _store_clean_cache(st, k, tail_h, now_h)
                            cap_ts[k] = now_h
                    if hub.take_lifecycle_dirty():
                        st["local_built_at"] = 0.0
                        st["built_at"] = 0.0
                vis_keys = {k for k in vis_keys if k[0] != "local"}
                if not vis_keys:
                    return
        except Exception:
            pass
    try:
        from magic.tree_navigator import get_control_session
    except Exception:
        return
    try:
        from magic.termcells import RustVtGrid, vt_grid_available
        use_vt = vt_grid_available()
    except Exception:
        RustVtGrid = None  # type: ignore
        use_vt = False

    lc_subs = st.setdefault("_vt_lifecycle", {})
    cur_idx = st.get("idx", 0)
    cur_r = rows[cur_idx] if (rows and 0 <= cur_idx < len(rows)) else None
    cur_ns = (
        ((cur_r.get("node", "local") or "local"),
         (cur_r.get("socket", sock) or "default"),
         (cur_r.get("session", "") or ""))
        if cur_r else ("", "", "")
    )
    switched_sessions: set = set()
    vt_dirty_ts = st.setdefault("_vt_dirty_ts", {})
    now_vt = time.monotonic()
    for k in vis_keys:
        rn, rs, rp = k
        r = row_by_key[k]
        pr, pc = _parse_pane_dims(r.get("dims", ""))
        if k in vts and vts[k].get("dims") != (pr, pc):
            try:
                vts[k]["vt"].resize(pr, pc)
                vts[k]["dims"] = (pr, pc)
            except Exception:
                pass
        try:
            cs = get_control_session(rs, node=rn)
            if cs and not cs.alive():
                if (rn == "local" or (rn, rs) == cur_ns[:2]) and hasattr(cs, "ensure_started_async"):
                    try:
                        cs.ensure_started_async(on_ready=getattr(app, "mark_dirty", None))
                    except TypeError:
                        cs.ensure_started_async()
            if not cs or not cs.alive():
                continue
            if (rn, rs) == cur_ns[:2] and cur_ns[2] and (rn, rs) not in switched_sessions:
                switched_sessions.add((rn, rs))
                if hasattr(cs, "switch_session"):
                    cs.switch_session(cur_ns[2])
        except Exception:
            continue
        if k in subs:
            if k in vt_dirty_ts and k in vts:
                min_dt = 0.05 if rn == "local" else (0.15 if (rn, rs) == cur_ns[:2] and rp == (cur_r or {}).get("pane_id") else 0.40)
                if (now_vt - vt_dirty_ts[k]) >= min_dt:
                    vt_dirty_ts.pop(k, None)
                    if rn == "local":
                        _, clean_lines = _capture_vt_seed(rs, rp, rn)
                        if clean_lines is not None:
                            _store_clean_cache(st, k, clean_lines, now_vt)
                    else:
                        _schedule_remote_batch_refresh(app, st, rn, rs, rp, get_control_session)
            continue

        if (rn, rs) not in lc_subs and hasattr(cs, "subscribe_lifecycle"):
            def _on_lifecycle(_ev: str) -> None:
                st["local_built_at"] = 0.0
                st["built_at"] = 0.0
                try:
                    if hasattr(app, "mark_dirty"):
                        app.mark_dirty()
                except Exception:
                    pass
            try:
                cs.subscribe_lifecycle(_on_lifecycle)
                lc_subs[(rn, rs)] = (cs, _on_lifecycle)
            except Exception:
                pass

        vt_obj = None
        if use_vt and RustVtGrid is not None:
            try:
                vt_obj = RustVtGrid(pr, pc)
                if rn == "local":
                    seed_b, clean_lines = _capture_vt_seed(rs, rp, rn)
                    if clean_lines is not None:
                        st.setdefault("cache", {})[k] = (clean_lines, now_vt)
                    if seed_b:
                        vt_obj.feed(seed_b)
                    else:
                        seed = (st.get("cache") or {}).get(k)
                        if seed and seed[0]:
                            vt_obj.feed("\r\n".join(seed[0]).encode("utf-8", "replace"))
                else:
                    # Remote: never block render on SSH capture-pane; seed from cache
                    # and reconcile asynchronously via persistent tmux -C batch.
                    seed = (st.get("cache") or {}).get(k)
                    if seed and seed[0]:
                        vt_obj.feed("\r\n".join(seed[0]).encode("utf-8", "replace"))
                    else:
                        _schedule_remote_batch_refresh(app, st, rn, rs, rp, get_control_session)
                vts[k] = {"vt": vt_obj, "dims": (pr, pc)}
            except Exception:
                vt_obj = None

        def _make_cb(target_k: Tuple[str, str, str], vt_ref):
            def _on_out(decoded: bytes) -> None:
                cache = st.setdefault("cache", {})
                if vt_ref is not None:
                    try:
                        vt_ref.feed(decoded)
                        lines_out = vt_ref.render_tail(60)
                        vt_dirty_ts[target_k] = time.monotonic()
                    except Exception:
                        lines_out = None
                else:
                    lines_out = None
                if lines_out is not None:
                    cache[target_k] = (lines_out, time.monotonic())
                    ccache = st.get("_card_cache")
                    if ccache:
                        for ck in list(ccache.keys()):
                            if ck[:3] == target_k:
                                ccache.pop(ck, None)
                    try:
                        if hasattr(app, "mark_dirty"):
                            app.mark_dirty()
                    except Exception:
                        pass
                else:
                    raw = decoded.decode("utf-8", "replace") if isinstance(decoded, (bytes, bytearray)) else str(decoded)
                    # A bare "\r" (carriage return NOT followed by "\n") means the
                    # pane redrew its current line (progress bar, prompt) — plain
                    # "\r\n" line endings are normal output, not a redraw.
                    # (task #1288: CRLF wrongly took the redraw path, popping
                    # the cache and stalling scroll with a capture round-trip.)
                    has_bare_cr = bool(re.search(r"\r(?!\n)", raw))
                    if (has_bare_cr or "\x1b[H" in raw or "\x1b[2J" in raw
                            or "\x1b[?1049h" in raw):
                        if target_k[0] != "local":
                            _schedule_single_pane_prime(
                                app, st, target_k[0], target_k[1], target_k[2], 0.08
                            )
                        else:
                            cache.pop(target_k, None)
                        ccache = st.get("_card_cache")
                        if ccache:
                            for ck in list(ccache.keys()):
                                if ck[:3] == target_k:
                                    ccache.pop(ck, None)
                        try:
                            if hasattr(app, "mark_dirty"):
                                app.mark_dirty()
                        except Exception:
                            pass
                        return
                    prev = cache.get(target_k)
                    prev_lines = prev[0] if (prev and isinstance(prev[0], list)) else []
                    prev_txt = "\n".join(prev_lines)
                    combined = (prev_txt + raw) if prev_txt else raw
                    lines_out = combined.splitlines()[-60:]
                cache[target_k] = (lines_out, time.monotonic())
                ccache = st.get("_card_cache")
                if ccache:
                    for ck in list(ccache.keys()):
                        if ck[:3] == target_k:
                            ccache.pop(ck, None)
                try:
                    if hasattr(app, "mark_dirty"):
                        app.mark_dirty()
                except Exception:
                    pass
            return _on_out

        cb = _make_cb(k, vt_obj)
        try:
            cs.subscribe(rp, cb)
            subs[k] = (cs, cb)
        except Exception:
            if vt_obj is not None:
                vts.pop(k, None)
                try:
                    vt_obj.close()
                except Exception:
                    pass


_AWM_TO_MUX_LAYOUT = {
    "tile-left": "tile",
    "tile-right": "tile",
    "tile-center": "center",
    "tile-top": "tile-top",
    "fair": "fair",
    "columns": "columns",
    "max": "max",
}


def _read_last_active_handoff(raw_override: Optional[str] = None) -> Optional[Dict[str, str]]:
    """Parse /tmp/trix_last_active (4-field or 7-field sock:sess:widx:pane_id:layout:mwfact:master_id)."""
    raw = (raw_override or "").strip()
    if not raw:
        try:
            p = "/tmp/trix_last_active"
            if not os.path.exists(p):
                return None
            if (time.time() - os.path.getmtime(p)) > 600.0:
                return None
            with open(p, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
        except Exception:
            return None
    if not raw:
        return None
    parts = raw.split(":")
    if len(parts) >= 4:
        return {
            "socket": os.path.basename(parts[0]) or "default",
            "session": parts[1],
            "window_index": parts[2],
            "pane_id": parts[3],
            "layout": parts[4] if len(parts) >= 5 else "",
            "mwfact": parts[5] if len(parts) >= 6 else "",
            "master_id": parts[6] if len(parts) >= 7 else "",
        }
    if len(parts) == 3:
        return {
            "socket": "default",
            "session": parts[0],
            "window_index": parts[1],
            "pane_id": parts[2],
            "layout": "",
            "mwfact": "",
            "master_id": "",
        }
    return None


def sync_from_last_active(app, raw_t: Optional[str] = None, *, consume: bool = False) -> bool:
    """Restore mux focus (and master_key/layout) from /tmp/trix_last_active."""
    info = _read_last_active_handoff(raw_override=raw_t)
    if not info or not info.get("pane_id"):
        return False
    if consume:
        try:
            if os.path.exists("/tmp/trix_last_active"):
                os.remove("/tmp/trix_last_active")
        except Exception:
            pass
    st = _mux_state(app)
    sock = info["socket"] or "default"
    pid = info["pane_id"]
    st["initial_pane"] = ("local", sock, pid)
    if info.get("master_id"):
        st["master_key"] = ("local", sock, info["master_id"])
    mapped_l = _AWM_TO_MUX_LAYOUT.get(info.get("layout", ""))
    if mapped_l and mapped_l in _MUX_LAYOUTS:
        st["layout"] = mapped_l
    rows = st.get("rows") or []
    for i, r in enumerate(rows):
        if (r.get("node", "local") or "local") == "local" and (r.get("socket", "default") or "default") == sock and r.get("pane_id") == pid:
            st["idx"] = i
            break
    return True


def _sync_col2_to_row(app, cur: Optional[Dict[str, Any]]) -> None:
    """Sync app's Col 2 selection to the focused mux card when exiting mux."""
    if not cur or not hasattr(app, "_get_col2_items") or not hasattr(app, "col2_idx"):
        return
    try:
        c2 = app._get_col2_items() or []
    except Exception:
        return
    if not c2:
        return
    c_node = _node_id(cur.get("node"))
    c_sock = cur.get("socket", "default") or "default"
    c_sess = cur.get("session", "") or ""
    c_wid = cur.get("window_id", "") or ""
    c_pid = cur.get("pane_id", "") or ""

    def _same_loc(it: Dict[str, Any]) -> bool:
        return (
            _node_id(it.get("node")) == c_node
            and (it.get("socket", "default") or "default") == c_sock
        )

    for i, it in enumerate(c2):
        if it.get("type") == "pane" and c_pid and it.get("pane_id") == c_pid and _same_loc(it):
            app.col2_idx = i
            return
    for i, it in enumerate(c2):
        if (it.get("type") == "window" and c_wid and it.get("window_id") == c_wid
                and it.get("session", "") == c_sess and _same_loc(it)):
            app.col2_idx = i
            return
    for i, it in enumerate(c2):
        if it.get("type") == "session" and c_sess and it.get("session", "") == c_sess and _same_loc(it):
            app.col2_idx = i
            return


def _save_scope_workspace(st: Dict[str, Any], scope: str) -> None:
    """Persist curated workspace state (pins, attention, master, focus) per scope."""
    if not scope:
        return
    rows = st.get("rows") or []
    idx = st.get("idx", 0)
    cur = rows[idx] if (rows and 0 <= idx < len(rows)) else None
    ws_map = st.setdefault("_scope_workspace", {})
    ws_map[scope] = {
        "pinned_keys": set(st.get("pinned_keys") or ()),
        "attention_only": bool(st.get("attention_only")),
        "master_key": st.get("master_key"),
        "focus_key": _row_key(cur) if (cur and cur.get("pane_id")) else None,
    }


def _restore_scope_workspace(st: Dict[str, Any], scope: str) -> None:
    """Restore saved per-scope workspace state into st if present."""
    if not scope:
        return
    ws = (st.get("_scope_workspace") or {}).get(scope)
    if not ws:
        return
    if ws.get("pinned_keys"):
        st["pinned_keys"] = set(ws["pinned_keys"])
    if ws.get("attention_only"):
        st["attention_only"] = True
    mk = ws.get("master_key")
    if isinstance(mk, (list, tuple)) and len(mk) == 3 and mk[2]:
        st["master_key"] = (str(mk[0]), str(mk[1]), str(mk[2]))
    fk = ws.get("focus_key")
    if not st.get("initial_pane") and isinstance(fk, (list, tuple)) and len(fk) == 3 and fk[2]:
        st["initial_pane"] = (str(fk[0]), str(fk[1]), str(fk[2]))


def toggle(app) -> None:
    st = _mux_state(app)
    if st.get("on"):
        _save_scope_workspace(st, st.get("scope") or "")
        _rows = st.get("rows") or []
        _idx = st.get("idx", 0)
        _cur = _rows[_idx] if (_rows and 0 <= _idx < len(_rows)) else None
        _sync_col2_to_row(app, _cur)
        try:
            retire_transforms(app, silent=True, async_restore=True)
        except Exception:
            pass
        _clear_visible_subscriptions(st)
    st["on"] = not st.get("on")
    st["built_at"] = 0.0  # force rebuild on next render
    st["local_built_at"] = 0.0
    st["remote_built_at"] = 0.0
    st.pop("_card_cache", None)
    st["_gen"] = st.get("_gen", 0) + 1
    if st["on"]:
        try:
            if hasattr(app, "_restore_passthrough_tmux_size"):
                app._restore_passthrough_tmux_size()
        except Exception:
            pass
        # Default [X] to cursor/selection scope; [A] toggles all-fleet view.
        env_scope = (os.environ.get("TRIX_MUX_SCOPE") or "").strip().lower()
        st["all_view"] = (env_scope == "all")
        if env_scope in ("sessions", "windows", "panes", "agents"):
            st["mux_scope_mode"] = env_scope
        else:
            st.pop("mux_scope_mode", None)
        st.pop("locked_scopes", None)
        st.pop("locked_pane_filter", None)
        st["rows"] = []
        st["scope"] = ""
        st.pop("initial_pane", None)
        try:
            st["locked_scopes"] = resolve_mux_scopes(app)
            st["locked_pane_filter"] = _resolve_selection_scopes(app)[1]
        except Exception:
            pass
        try:
            if not _resolve_selection_scopes(app)[0] and getattr(app, "active_col", 0) != 0:
                c2 = app._get_col2_items() or []
                if c2:
                    idx2 = min(max(0, getattr(app, "col2_idx", 0)), len(c2) - 1)
                    sel2 = c2[idx2]
                    if sel2.get("type") == "pane" and sel2.get("pane_id"):
                        st["initial_pane"] = (
                            _node_id(sel2.get("node")),
                            sel2.get("socket", "default"),
                            sel2.get("pane_id", ""),
                        )
        except Exception:
            pass
        if not st.get("initial_pane"):
            pass
    else:
        st.pop("initial_pane", None)
        st.pop("locked_scopes", None)
        st.pop("locked_pane_filter", None)
    st.pop("_gone_panes", None)
    st.pop("_seen_tails", None)
    st.pop("_unread_keys", None)
    st.pop("_card_states", None)
    st.pop("_card_reasons", None)
    st.pop("attention_only", None)
    st.pop("pinned_keys", None)
    st.pop("marked_keys", None)
    st.pop("broadcast_active", None)
    st.pop("rename_active", None)
    st.pop("kill_confirm_row", None)
    st.pop("filter_active", None)
    st.pop("filter_query", None)
    st.pop("master_key", None)
    st.pop("focused_mode", None)
    st.pop("max_zoom", None)
    st.pop("scroll_offset", None)
    st.pop("_scroll_cache", None)
    st["needs_prime"] = bool(st["on"])
    if st["on"]:
        try:
            _scopes_now = st.get("locked_scopes") or resolve_mux_scopes(app)
            _pf_now = (None if st.get("all_view", False)
                       else st.get("locked_pane_filter"))
            _restore_scope_workspace(st, _scope_key(_scopes_now, _pf_now))
        except Exception:
            pass
        if not st.get("initial_pane"):
            try:
                sync_from_last_active(app, consume=False)
            except Exception:
                pass
        try:
            sweep_orphaned_xform_locks(app)
        except Exception:
            pass
        _ensure_mux_ticker(app)
    st["idx"] = 0
    # Full-bleed compositor: tile/center modes render 2-3 columns of
    # live cards side by side, which needs the whole terminal width.
    # Park/restore the host fullscreen_preview flag around the session.
    try:
        if st["on"]:
            st["prev_fullscreen"] = getattr(app, "fullscreen_preview", False)
            app.fullscreen_preview = True
        else:
            app.fullscreen_preview = st.get("prev_fullscreen", False)
    except Exception:
        pass
    try:
        app.mark_dirty()
        app.set_status("Mux view ON (X/Esc exits · f focus · s swap · Tab layout)"
                       if st["on"] else "Mux view OFF")
    except Exception:
        pass


def _base_cmd(sock: str) -> List[str]:
    if not sock or sock == "default":
        return ["tmux", "-L", "default"]
    if os.path.isabs(sock) and os.path.exists(sock):
        return ["tmux", "-S", sock]
    for d in (
        os.path.expanduser("~/.config/tmux/sockets"),
        f"/tmp/tmux-{os.getuid()}",
    ):
        p = os.path.join(d, sock)
        if os.path.exists(p):
            return ["tmux", "-S", p]
    return ["tmux", "-L", sock]


def _run(sock: str, args: List[str]) -> str:
    try:
        out = subprocess.run(_base_cmd(sock) + args, capture_output=True,
                             text=True, timeout=8)
        _TLS.last_rc = out.returncode
        _TLS.last_err = out.stderr or ""
        _TLS.timed_out = False
        return out.stdout or ""
    except subprocess.TimeoutExpired:
        _TLS.last_rc = 1
        _TLS.last_err = ""
        _TLS.timed_out = True
        return ""
    except Exception:
        _TLS.last_rc = 1
        _TLS.last_err = ""
        _TLS.timed_out = False
        return ""


def _node_id(v) -> str:
    if isinstance(v, dict):
        return v.get("id", "local")
    return v or "local"


def _is_own_local_pane(node: str, sock: str, pane_id: str) -> bool:
    """True when (node, sock, pane_id) is trix's own local tmux pane.

    Local-only: remote nodes' panes (including remote trix instances)
    are never filtered.
    """
    if (node or "local") != "local":
        return False
    own_pane = os.environ.get("TMUX_PANE", "")
    if not own_pane or not pane_id or pane_id != own_pane:
        return False
    tmux_env = os.environ.get("TMUX", "")
    if tmux_env:
        sock_path = tmux_env.split(",", 1)[0]
        own_sock = os.path.basename(sock_path) if sock_path else ""
        if own_sock and sock and sock != own_sock:
            return False
    return True


def _scope_from_item(sel: Dict[str, Any],
                     allow_untyped_col1: bool = False) -> Optional[Tuple[str, str, str, str]]:
    """Map a trix col1/col2/selected item to (node, socket, session, window)."""
    if not isinstance(sel, dict):
        return None
    t = sel.get("type", "")
    if t == "socket":
        return _node_id(sel.get("node")), sel.get("name") or sel.get("socket") or "default", "", ""
    if t in ("node", "node_action", "node_info"):
        nid = sel.get("node_id") or sel.get("id") or sel.get("host") or sel.get("node") or "local"
        return _node_id(nid), "*", "", ""
    if t == "session":
        return (_node_id(sel.get("node")), sel.get("socket", "default"),
                sel.get("session") or sel.get("name") or "", sel.get("window_id", ""))
    if t in ("window", "pane"):
        return (_node_id(sel.get("node")), sel.get("socket", "default"),
                sel.get("session", ""), sel.get("window_id", ""))
    if t in ("socket_hdr", "swarm_group") and (sel.get("socket") or sel.get("name")):
        return _node_id(sel.get("node")), sel.get("socket") or sel.get("name") or "default", "", ""
    if sel.get("session"):
        return (_node_id(sel.get("node")), sel.get("socket", "default"),
                sel.get("session", ""), sel.get("window_id", ""))
    if allow_untyped_col1:
        nid = sel.get("node") or sel.get("node_id") or sel.get("host") or "local"
        return _node_id(nid), "*", "", ""
    return None


def resolve_scope(app) -> Tuple[str, str, str, str]:
    """Return (node, socket, session, window) from cursor position.

    Col1 node row -> (node, '*', '', ''): ALL sockets on the machine.
    Col1 socket row -> (node, socket, '', ''). Col2 session row ->
    (node, socket, session, ''). Col2 window/pane row ->
    (node, socket, session, window_id).
    """
    try:
        c1 = app._get_col1_items()
        c2 = app._get_col2_items()
    except Exception:
        return "local", "default", "", ""
    try:
        if getattr(app, "active_col", 0) == 0 and c1:
            sel = c1[min(max(0, getattr(app, "col1_idx", 0)), len(c1) - 1)]
            sc = _scope_from_item(sel, allow_untyped_col1=True)
            if sc is not None:
                return sc
        if c2:
            idx = min(max(0, getattr(app, "col2_idx", 0)), len(c2) - 1)
            sel = c2[idx]
            if sel.get("type") in ("socket_hdr", "swarm_group"):
                hdr_sc = _scope_from_item(sel, allow_untyped_col1=False)
                if hdr_sc is not None:
                    return hdr_sc
                if idx + 1 < len(c2):
                    sel = c2[idx + 1]
            sc = _scope_from_item(sel, allow_untyped_col1=False)
            if sc is not None:
                return sc
        if c1:
            sel = c1[min(max(0, getattr(app, "col1_idx", 0)), len(c1) - 1)]
            sc = _scope_from_item(sel, allow_untyped_col1=True)
            if sc is not None:
                return sc
    except Exception:
        pass
    return "local", "*", "", ""


_PANE_FMT = ("#{session_name}|#{window_id}|#{window_index}|#{window_name}|"
             "#{window_active}|#{@current_layout}|#{@mwfact}|#{@master_pane_id}|"
             "#{pane_id}|#{pane_index}|#{pane_active}|#{pane_current_command}|"
             "#{pane_width}x#{pane_height}|#{pane_title}|#{pane_dead}|"
             "#{session_created}|#{session_activity}|#{session_attached}")


def _discover_local_sockets() -> List[str]:
    """All live local tmux sockets: default + socket dirs."""
    socks = ["default"]
    try:
        cfg = os.path.expanduser("~/.config/tmux/sockets")
        if os.path.isdir(cfg):
            for f in sorted(os.listdir(cfg)):
                if f not in socks:
                    socks.append(f)
        tmp = f"/tmp/tmux-{os.getuid()}"
        if os.path.isdir(tmp):
            for f in sorted(os.listdir(tmp)):
                if f not in socks:
                    socks.append(f)
    except Exception:
        pass
    # Probe liveness: keep sockets that answer display-message.
    live = []
    for s in socks:
        try:
            out = _run(s, ["display-message", "-p", "#{socket_name}"])
            if out.strip():
                live.append(s)
        except Exception:
            pass
    return live or ["default"]


def _rows_from_panes_output(node: str, sock: str, panes_raw: str,
                            session: str = "", window: str = "") -> List[Dict[str, Any]]:
    """Parse list-panes -F output into tagged pane rows."""
    rows: List[Dict[str, Any]] = []
    for ln in panes_raw.splitlines():
        pp = ln.split("|")
        if len(pp) < 12:
            continue
        sess, wid, widx, wname, wact = pp[0], pp[1], pp[2], pp[3], pp[4] == "1"
        wlayout = (pp[5] or "tile-left").strip("\"'")
        try:
            mwfact = max(25, min(80, int((pp[6] or "60").strip("\"'"))))
        except ValueError:
            mwfact = 60
        master_pid = (pp[7] or "").strip()
        pid, pidx, pact, pcmd = pp[8], pp[9], pp[10] == "1", pp[11]
        pdims = pp[12] if len(pp) > 12 else ""
        if len(pp) > 18:
            ptitle = "|".join(pp[13:-4]).strip()
            tail = pp[-4:]
            pdead = tail[0].strip() == "1"
            screated = int(tail[1]) if tail[1].strip().isdigit() else 0
            sactivity = int(tail[2]) if tail[2].strip().isdigit() else 0
            sattached = tail[3].strip().isdigit() and int(tail[3].strip()) > 0
        else:
            ptitle = pp[13].strip() if len(pp) > 13 else ""
            pdead = (pp[14].strip() == "1") if len(pp) > 14 else False
            screated = int(pp[15]) if len(pp) > 15 and pp[15].strip().isdigit() else 0
            sactivity = int(pp[16]) if len(pp) > 16 and pp[16].strip().isdigit() else 0
            sattached = (pp[17].strip().isdigit() and int(pp[17].strip()) > 0) if len(pp) > 17 else False
        if session and sess != session:
            continue
        if window and wid != window:
            continue
        rows.append({"node": node, "session": sess, "window_id": wid,
                     "window_index": widx, "wname": wname or wid,
                     "wactive": wact, "wlayout": wlayout, "mwfact": mwfact,
                     "master_pane_id": master_pid, "pane_id": pid,
                     "pane_index": pidx, "active": pact, "cmd": pcmd,
                     "dims": pdims, "title": ptitle, "dead": pdead,
                     "created": screated, "activity": sactivity,
                     "attached": sattached, "socket": sock})
    return rows


def _rows_from_state(app, node: str, sock: str,
                     session: str = "", window: str = "") -> List[Dict[str, Any]]:
    """Pane rows straight from the already-populated FleetTreeState tree.

    Zero subprocesses: the state tree already holds every socket,
    session, window and pane for local AND remote nodes. Falls back
    to the CLI sweep when the tree has no panes for the scope.
    """
    rows: List[Dict[str, Any]] = []
    try:
        get_nodes = getattr(getattr(app, "state", None), "get_nodes", None)
        view_mode = getattr(app, "view_mode", 0)
        nodes = get_nodes(view_mode) if callable(get_nodes) else []
    except Exception:
        return rows
    for n in nodes or []:
        nid = n.get("id", "") or ""
        if nid != node and (n.get("host", "") or "") != node:
            continue
        for sock_obj in n.get("sockets", []) or []:
            sname = sock_obj.get("name", "default")
            if sock != "*" and sname != sock:
                continue
            for sess_obj in sock_obj.get("sessions", []) or []:
                sname_sess = sess_obj.get("name", "")
                if session and sname_sess != session:
                    continue
                for win_obj in sess_obj.get("windows", []) or []:
                    wid = win_obj.get("window_id", "")
                    if window and wid != window:
                        continue
                    wname = win_obj.get("name", "") or wid
                    wlayout = (win_obj.get("layout") or "tile-left")
                    try:
                        mwfact = max(25, min(80, int(win_obj.get("mwfact") or 60)))
                    except (TypeError, ValueError):
                        mwfact = 60
                    for p in win_obj.get("panes", []) or []:
                        pid = p.get("pane_id", "")
                        if not pid:
                            continue
                        rows.append({
                            "node": node, "socket": sname,
                            "session": sname_sess, "window_id": wid,
                            "window_index": win_obj.get("index", ""),
                            "wname": wname, "wactive": bool(win_obj.get("active", False)),
                            "wlayout": wlayout, "mwfact": mwfact,
                            "master_pane_id": win_obj.get("master_pane_id", "") or "",
                            "pane_id": pid,
                            "pane_index": p.get("index", ""),
                            "active": bool(p.get("active", False)),
                            "cmd": (p.get("display_command")
                                    or p.get("command", "")),
                            "dims": p.get("dims", ""),
                            "title": p.get("pane_title", ""),
                            "dead": bool(p.get("dead", False)),
                            "created": int(sess_obj.get("created") or 0),
                            "activity": int(sess_obj.get("activity") or 0),
                            "attached": bool(sess_obj.get("attached", False)),
                        })
    rows.sort(key=lambda r: (r.get("socket", ""), r.get("session", ""),
                             r.get("window_index", ""),
                             str(r.get("pane_index", ""))))
    return rows


def _build_rows(sock: str, session: str, window: str = "",
                node: str = "local", app=None) -> List[Dict[str, Any]]:
    """Pane rows across scope, with awesomemux window metadata.

    sock == "*": sweep every live local socket in parallel, tagging
    each row with its owning socket. Otherwise a single socket.
    Cache keys are (node, sock, pane_id) 3-tuples. When `app` is
    given, the zero-subprocess state tree wins; CLI sweep is fallback.
    """
    if app is not None:
        try:
            state_rows = _rows_from_state(app, node, sock, session, window)
            if state_rows:
                return state_rows
        except Exception:
            pass
    if node != "local":
        # Remote rows land via _bg_sweep_remote; never block here.
        st_rows = [r for r in _MUX.get("rows", [])
                   if r.get("node") == node
                   and (sock == "*" or r.get("socket") == sock)]
        if session:
            st_rows = [r for r in st_rows if r.get("session") == session]
        if window:
            st_rows = [r for r in st_rows if r.get("window_id") == window]
        return st_rows
    targets = _discover_local_sockets() if sock == "*" else [sock]
    fmt = _PANE_FMT
    rows: List[Dict[str, Any]] = []
    if len(targets) == 1:
        panes_raw = _run(targets[0], ["list-panes", "-a", "-F", fmt])
        return _rows_from_panes_output(node, targets[0], panes_raw,
                                       session, window)
    try:
        import concurrent.futures as _cf
        with _cf.ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(_run, s, ["list-panes", "-a", "-F", fmt]): s
                    for s in targets}
            for fut in _cf.as_completed(futs):
                s = futs[fut]
                try:
                    raw = fut.result()
                except Exception:
                    continue
                rows.extend(_rows_from_panes_output(node, s, raw,
                                                   session, window))
    except Exception:
        for s in targets:
            rows.extend(_rows_from_panes_output(node, s, _run(
                s, ["list-panes", "-a", "-F", fmt]), session, window))
    # Deterministic order: socket, then session/window/pane index.
    rows.sort(key=lambda r: (r.get("socket", ""), r.get("session", ""),
                             r.get("window_index", ""),
                             str(r.get("pane_index", ""))))
    return rows


def _sort_and_rank_mux_rows(
    app,
    rows: List[Dict[str, Any]],
    *,
    st: Optional[Dict[str, Any]] = None,
    preserve_existing: bool = False,
) -> List[Dict[str, Any]]:
    """Order mux rows to match Col 2's active sort modality and stamp synced [#rank].

    Uses deterministic tie-breakers on every sort mode so tied rows never
    flip-flop across refreshes. When `preserve_existing=True` and `st` holds a
    recorded slot order for the same `(scope, mode)`, existing sessions stay
    pinned to their visual slots across background refresh pulses while newly
    created sessions append cleanly in sorted order.
    """
    if not rows:
        return rows
    mode = ""
    try:
        mode = str((getattr(app, "_col_sort", {}) or {}).get(1, "") or "")
    except Exception:
        mode = ""
    # Group panes by (node, socket, session) with deterministic within-session order.
    groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    order: List[Tuple[str, str, str]] = []
    for r in rows:
        sk = (
            r.get("node", "local") or "local",
            r.get("socket", "default") or "default",
            r.get("session", "") or "",
        )
        if sk not in groups:
            groups[sk] = []
            order.append(sk)
        groups[sk].append(r)
    for grp in groups.values():
        grp.sort(key=lambda r: (
            str(r.get("window_index", "")),
            str(r.get("pane_index", "")),
            str(r.get("pane_id", "")),
        ))

    def _tie(sk: Tuple[str, str, str]) -> Tuple[str, str, str]:
        return (sk[0].lower(), sk[1].lower(), sk[2].lower())

    def _grp_created(sk):
        return max((int(r.get("created") or 0) for r in groups[sk]), default=0)

    def _grp_activity(sk):
        return max((int(r.get("activity") or 0) or int(r.get("created") or 0)
                    for r in groups[sk]), default=0)

    def _grp_attached(sk):
        return any(bool(r.get("attached")) for r in groups[sk])

    def _grp_attn(sk):
        best = 1
        for r in groups[sk]:
            if r.get("dead"):
                best = max(best, 4)
            elif r.get("attached"):
                best = max(best, 3)
            else:
                cmd = str(r.get("cmd") or "").lower()
                if cmd and cmd not in ("bash", "zsh", "sh", "fish", "tmux"):
                    best = max(best, 2)
        return best

    def _sort_keys(keys: List[Tuple[str, str, str]]) -> List[Tuple[str, str, str]]:
        ks = list(keys)
        if mode in ("", "newest"):
            ks.sort(key=lambda sk: (-_grp_created(sk), _tie(sk)))
        elif mode == "oldest":
            ks.sort(key=lambda sk: (_grp_created(sk), _tie(sk)))
        elif mode == "asc":
            ks.sort(key=lambda sk: (sk[2].lower(), sk[1].lower(), sk[0].lower()))
        elif mode == "desc":
            ks.sort(key=lambda sk: (sk[2].lower(), sk[1].lower(), sk[0].lower()), reverse=True)
        elif mode == "activity":
            ks.sort(key=lambda sk: (-_grp_activity(sk), 0 if _grp_attached(sk) else 1, _tie(sk)))
        elif mode == "size":
            ks.sort(key=lambda sk: (-len(groups[sk]), _tie(sk)))
        elif mode == "attention":
            ks.sort(key=lambda sk: (-_grp_attn(sk), -_grp_created(sk), _tie(sk)))
        else:
            ks.sort(key=_tie)
        return ks

    cur_scope = str((st or {}).get("scope") or "")
    saved_order = (st or {}).get("_stable_order") if isinstance(st, dict) else None
    saved_meta = (st or {}).get("_stable_order_meta") if isinstance(st, dict) else None
    if (
        preserve_existing
        and isinstance(saved_order, dict)
        and saved_order
        and saved_meta == (cur_scope, mode)
    ):
        existing = [sk for sk in order if sk in saved_order]
        existing.sort(key=lambda sk: (saved_order[sk], _tie(sk)))
        incoming = _sort_keys([sk for sk in order if sk not in saved_order])
        order = existing + incoming
    else:
        order = _sort_keys(order)

    if isinstance(st, dict):
        st["_stable_order"] = {sk: idx for idx, sk in enumerate(order)}
        st["_stable_order_meta"] = (cur_scope, mode)

    out: List[Dict[str, Any]] = []
    for rank_idx, sk in enumerate(order, start=1):
        grp = groups[sk]
        for r in grp:
            r["rank"] = rank_idx
        out.extend(grp)
    return out


def _clean_tail(raw: str) -> List[str]:
    if not raw:
        return []
    if "\t" in raw:
        raw = raw.replace("\t", "  ")
    if "\x1b]" in raw:
        cleaned = [strip_osc(ln) if "\x1b]" in ln else ln for ln in raw.splitlines()]
    else:
        cleaned = raw.splitlines()
    while cleaned and cleaned[0].startswith("__CUR__:"):
        cleaned.pop(0)
    # Bottom-biased viewport: prompt/live output sits at the bottom
    # of the card, not empty top scrollback.
    while cleaned:
        last = cleaned[-1]
        if last and ("\x1b" not in last or strip_ansi(last).strip()):
            if last.strip():
                break
        cleaned.pop()
    return cleaned


def _capture_local_tail(node: str, sock: str, pane_id: str) -> List[str]:
    _TLS.last_rc = 0
    _TLS.last_err = ""
    raw: Optional[str] = None
    try:
        from magic.tree_navigator import get_control_session as _gcs
        cs = _gcs(sock)
        if cs.alive():
            raw = cs.capture_pane(pane_id, hist="-90", join=True, timeout=0.3)
    except Exception:
        raw = None
    if raw is None:
        raw = _run(sock, ["capture-pane", "-e", "-p", "-J", "-t", pane_id,
                          "-S", "-90"])
        if not raw and getattr(_TLS, "last_rc", 0) != 0:
            err = (getattr(_TLS, "last_err", "") or "").lower()
            if any(tok in err for tok in ("can't find pane", "session not found",
                                          "window not found", "can't find session",
                                          "can't find window")):
                raise LookupError(f"pane gone: {sock}:{pane_id}")
    return _clean_tail(raw)


def _prime_focused_card(st: Dict[str, Any], cur: Optional[Dict[str, Any]],
                       now: float) -> None:
    """Synchronously fetch the focused card's tail when cold on open/scope-switch."""
    if not cur:
        return
    node = cur.get("node", "local") or "local"
    sock = cur.get("socket", "default") or "default"
    pid = cur.get("pane_id", "")
    if not pid:
        return
    c = st.setdefault("cache", {})
    key = (node, sock, pid)
    cached, ts = c.get(key, ([], 0.0))
    if cached and (now - ts) <= CACHE_TTL:
        return
    if node == "local":
        try:
            c[key] = (_capture_local_tail(node, sock, pid), now)
        except Exception:
            pass
        return
    # Remote focused card: prefer existing persistent tmux -C tunnel over
    # spawning a fresh SSH channel.
    try:
        from magic.tree_navigator import get_control_session as _gcs_p
        cs = _gcs_p(sock, node=node)
        if cs and cs.alive():
            raw = cs.capture_pane(pid, hist="-90", join=True, timeout=0.6)
            if raw:
                c[key] = (_clean_tail(raw), now)
                return
    except Exception:
        pass
    try:
        from magic.tree_navigator import get_remote_mod
    except Exception:
        try:
            from tree_navigator import get_remote_mod
        except Exception:
            return
    try:
        rmod = get_remote_mod()
        if rmod is None or not hasattr(rmod, "build_ssh_args"):
            return
        q_pid = shlex.quote(pid)
        if not sock or sock == "default":
            tcmd = f"tmux capture-pane -e -p -J -t {q_pid} -S -90 2>/dev/null"
        else:
            q_sock = shlex.quote(sock)
            tcmd = (
                f"S={q_sock}; "
                f"[ -S \"$HOME/.config/tmux/sockets/$S\" ] && S=\"$HOME/.config/tmux/sockets/$S\"; "
                f"case \"$S\" in /*) tmux -S \"$S\" capture-pane -e -p -J -t {q_pid} -S -90 2>/dev/null;; "
                f"*) tmux -L \"$S\" capture-pane -e -p -J -t {q_pid} -S -90 2>/dev/null;; esac"
            )
        ssh_cmd = rmod.build_ssh_args(node, tcmd, multiplex=True)
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=1.5)
        if proc.returncode == 0 and proc.stdout:
            c[key] = (_clean_tail(proc.stdout), now)
    except Exception:
        pass


def _batch_capture_tails(node: str, st: Dict[str, Any], jobs: List[tuple],
                         now: float, cur_pane_id: str = "") -> List[tuple]:
    """Fill st["cache"][(node, sock, pid)] for visible cards in parallel.

    Returns list of (node, sock, pid) keys whose pane no longer exists.
    """
    c = st.setdefault("cache", {})
    sub_panes = st.get("_rust_hub_panes") or {}
    vis_subs = st.get("_vis_subs") or {}
    gone: List[tuple] = []
    missing = [
        (s, p) for s, p in jobs
        if not c.get((node, s, p))
        or (
            (node, s, p) not in sub_panes
            and (node, s, p) not in vis_subs
            and (now - c[(node, s, p)][1]) > (0.1 if (cur_pane_id and p == cur_pane_id) else CACHE_TTL)
        )
    ]
    if not missing:
        return gone
    try:
        import concurrent.futures as _cf
        with _cf.ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(_capture_local_tail, node, s, p): (s, p)
                    for s, p in missing}
            for fut in _cf.as_completed(futs):
                s, p = futs[fut]
                try:
                    c[(node, s, p)] = (fut.result(), now)
                except LookupError:
                    gone.append((node, s, p))
                except Exception:
                    pass
    except Exception:
        for s, p in missing:
            try:
                c[(node, s, p)] = (_capture_local_tail(node, s, p), now)
            except LookupError:
                gone.append((node, s, p))
            except Exception:
                pass
    return gone


def _capture_scrollback_lines(node: str, sock: str, pane_id: str,
                              min_lines: int) -> List[str]:
    """Fetch deeper pane history for scrollback inspection in FOCUSED/PASS."""
    depth = max(200, int(min_lines))
    hist = f"-{depth}"
    if node == "local":
        raw: Optional[str] = None
        try:
            from magic.tree_navigator import get_control_session as _gcs
            cs = _gcs(sock)
            if cs.alive():
                raw = cs.capture_pane(pane_id, hist=hist, join=True, timeout=0.35)
        except Exception:
            raw = None
        if raw is None:
            raw = _run(sock, ["capture-pane", "-e", "-p", "-J", "-t", pane_id,
                              "-S", hist])
        return _clean_tail(raw) if raw else []
    try:
        from magic.tree_navigator import get_control_session as _gcs_s
        cs = _gcs_s(sock, node=node)
        if cs and cs.alive():
            raw = cs.capture_pane(pane_id, hist=hist, join=True, timeout=0.6)
            if raw:
                return _clean_tail(raw)
    except Exception:
        pass
    try:
        from magic.tree_navigator import get_remote_mod
    except Exception:
        try:
            from tree_navigator import get_remote_mod
        except Exception:
            return []
    try:
        rmod = get_remote_mod()
        if rmod is None or not hasattr(rmod, "build_ssh_args"):
            return []
        q_pid = shlex.quote(pane_id)
        if not sock or sock == "default":
            tcmd = f"tmux capture-pane -e -p -J -t {q_pid} -S {hist} 2>/dev/null"
        else:
            q_sock = shlex.quote(sock)
            tcmd = (
                f"S={q_sock}; "
                f"[ -S \"$HOME/.config/tmux/sockets/$S\" ] && S=\"$HOME/.config/tmux/sockets/$S\"; "
                f"case \"$S\" in /*) tmux -S \"$S\" capture-pane -e -p -J -t {q_pid} -S {hist} 2>/dev/null;; "
                f"*) tmux -L \"$S\" capture-pane -e -p -J -t {q_pid} -S {hist} 2>/dev/null;; esac"
            )
        ssh_cmd = rmod.build_ssh_args(node, tcmd, multiplex=True)
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=1.5)
        if proc.returncode == 0 and proc.stdout:
            return _clean_tail(proc.stdout)
    except Exception:
        pass
    return []


def _pane_tail_lines(sock: str, st: Dict[str, Any], pane_id: str,
                     need_lines: int, now: float,
                     node: str = "local",
                     scroll_offset: int = 0) -> List[str]:
    """Cached ANSI capture; returns the bottom non-empty tail lines.

    When scroll_offset > 0 (FOCUSED/PASS scrollback), returns a frozen
    historical window ending scroll_offset lines above the bottom so
    live output does not jump the user's reading position.
    """
    if need_lines <= 0:
        return []
    key = (node, sock, pane_id)
    if scroll_offset > 0:
        sc = st.setdefault("_scroll_cache", {})
        sentry = sc.get(key)
        need_total = need_lines + scroll_offset
        lines, s_ts, s_depth = sentry if sentry is not None else ([], 0.0, 0)
        if (not lines) or (len(lines) < need_total and s_depth < 4000) or (now - s_ts) > 5.0:
            want_depth = min(4000, max(500, need_total + 200))
            fetched = _capture_scrollback_lines(node, sock, pane_id, want_depth)
            if fetched:
                lines = fetched
                sc[key] = (lines, now, want_depth)
        if not lines:
            c_entry = (st.get("cache") or {}).get(key)
            lines = list(c_entry[0]) if c_entry and c_entry[0] else []
        max_off = max(0, len(lines) - need_lines)
        if max_off == 0:
            st["_scroll_max_zero"] = key
        else:
            st.pop("_scroll_max_zero", None)
        if scroll_offset > max_off:
            scroll_offset = max_off
            st["scroll_offset"] = scroll_offset
        if scroll_offset <= 0:
            return list(lines[-need_lines:]) if len(lines) > need_lines else list(lines)
        end = len(lines) - scroll_offset
        start = max(0, end - need_lines)
        return list(lines[start:end])
    c = st.setdefault("cache", {})
    entry = c.get(key)
    cached, ts = entry if entry is not None else ([], 0.0)
    if (not cached or (now - ts) > CACHE_TTL) and node == "local":
        try:
            cleaned = _capture_local_tail(node, sock, pane_id)
            c[key] = (cleaned, now)
            cached = cleaned
            ts = now
        except LookupError:
            st.setdefault("_gone_panes", {})[key] = now
            st["local_built_at"] = 0.0
        except Exception:
            pass
    if len(cached) <= need_lines:
        return list(cached)
    return list(cached[-need_lines:])


_MUX_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MUX_SPINNER_CHARS = frozenset("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")


def _detect_card_activity(st: Dict[str, Any], key_id: tuple,
                          tail_tuple: tuple, is_dead: bool,
                          focused: bool) -> Tuple[bool, str, str]:
    """Track unread background output and classify compact card state."""
    seen_tails = st.setdefault("_seen_tails", {})
    unread_set = st.setdefault("_unread_keys", set())
    if focused:
        unread_set.discard(key_id)
        seen_tails[key_id] = tail_tuple
    else:
        prev_tail = seen_tails.get(key_id)
        if prev_tail is None:
            seen_tails[key_id] = tail_tuple
        elif tail_tuple and tail_tuple != prev_tail:
            seen_tails[key_id] = tail_tuple
            unread_set.add(key_id)
    has_unread = (not focused) and (key_id in unread_set)

    state = ""
    reason = ""
    if not is_dead and tail_tuple:
        act_cache = st.setdefault("_activity_cache", {})
        cached_act = act_cache.get(key_id)
        if cached_act is not None and cached_act[0] == tail_tuple:
            state = cached_act[1]
            reason = cached_act[2] if len(cached_act) > 2 else ""
        else:
            if classify_pane_tail is not None:
                state, reason = classify_pane_tail(tail_tuple, is_dead=is_dead)
            else:
                recent = []
                for ln in reversed(tail_tuple):
                    clean = (_MUX_ANSI_RE.sub("", ln) if "\x1b" in ln else ln).strip()
                    if clean:
                        recent.append(clean)
                        if len(recent) >= 4:
                            break
                recent.reverse()
                joined_low = "\n".join(recent).lower()
                last_low = recent[-1].lower() if recent else ""
                if any(tok in joined_low for tok in (
                    "traceback (most recent", "panic:", "error:", "exception:", "failed!"
                )):
                    state = "ERR"
                elif any(tok in last_low for tok in (
                    "[y/n]", "(y/n)", "press enter", "waiting for",
                    "approve", "allow ", "confirm?", "continue?"
                )):
                    state = "WAIT"
                elif any(ch in _MUX_SPINNER_CHARS for ch in (recent[-1] if recent else "")) or any(
                    tok in last_low for tok in ("thinking", "working", "running", "streaming")
                ):
                    state = "RUN"
            act_cache[key_id] = (tail_tuple, state, reason)

    st.setdefault("_card_states", {})[key_id] = state
    st.setdefault("_card_reasons", {})[key_id] = reason
    if format_activity_pill is not None:
        return has_unread, state, format_activity_pill(has_unread, state, reason)
    dot = "\x1b[1;36m●\x1b[0m " if has_unread else ""
    if state == "ERR":
        pill = "\x1b[1;31mERR\x1b[0m "
    elif state == "WAIT":
        pill = "\x1b[1;33mWAIT\x1b[0m "
    elif state == "RUN":
        pill = "\x1b[32mRUN\x1b[0m "
    else:
        pill = ""
    return has_unread, state, f"{dot}{pill}"


def _mux_highlight_terms(
    row: str,
    terms: List[str],
    is_focused: bool = False,
    case_sensitive: bool = False,
    is_regex: bool = False,
) -> str:
    """Highlight occurrences of `terms` in a mux card line."""
    clean_terms = [t for t in (terms or []) if t]
    if not clean_terms or not row:
        return row
    try:
        from magic import termcells as _tc
        cells = _tc._split_styled_cells(row)
    except Exception:
        try:
            import termcells as _tc  # type: ignore
            cells = _tc._split_styled_cells(row)
        except Exception:
            cells = None
    if not cells:
        return row
    plain_parts: List[str] = []
    char_to_cell: List[int] = []
    for c_idx, cell in enumerate(cells):
        vis = strip_ansi("".join(cell))
        if vis:
            plain_parts.append(vis)
            for _ in vis:
                char_to_cell.append(c_idx)
    plain = "".join(plain_parts)
    if not plain:
        return row
    hit_cells = set()
    if is_regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        for term in clean_terms:
            try:
                for m in re.finditer(str(term), plain, flags):
                    if m.start() < m.end():
                        for ci in range(m.start(), m.end()):
                            if ci < len(char_to_cell):
                                hit_cells.add(char_to_cell[ci])
            except re.error:
                pass
    else:
        hay = plain if case_sensitive else plain.lower()
        for term in clean_terms:
            q_s = str(term) if case_sensitive else str(term).lower()
            q_len = len(q_s)
            if not q_len:
                continue
            pos = 0
            while pos <= len(hay) - q_len:
                found = hay.find(q_s, pos)
                if found == -1:
                    break
                for ci in range(found, found + q_len):
                    if ci < len(char_to_cell):
                        hit_cells.add(char_to_cell[ci])
                pos = found + max(1, q_len)
    if not hit_cells:
        return row
    hl_on = "\x1b[1;30;43m" if is_focused else "\x1b[1;30;46m"
    hl_off = "\x1b[0m"
    out: List[str] = []
    for i, cell in enumerate(cells):
        chunk = "".join(cell)
        if i in hit_cells:
            chunk = hl_on + chunk.replace("\x1b[0m", "\x1b[0m" + hl_on)
            if not chunk.endswith(hl_off):
                chunk += hl_off
        out.append(chunk)
    return "".join(out)


def _render_card(sock: str, st: Dict[str, Any], r: Dict[str, Any],
                 w: int, h: int, now: float,
                 focused: bool, is_master: bool = False,
                 card_num: int = 0) -> List[str]:
    """One bordered pane card of exact terminal dimensions (w x h cells).

    Every cell is measured by true visible width (truncate_ansi), so
    borders stay straight and SGR resets at each edge prevent color
    bleed into neighboring cards.
    """
    w = max(14, w)
    h = max(3, h)
    inner_w = max(1, w - 2)
    body_h = max(1, h - 2)

    is_dead = bool(r.get("dead", False))
    if is_dead:
        b_col = "\x1b[1;31m" if focused else "\x1b[31m"
        badge = "\x1b[1;37;41m DEAD \x1b[0m "
    elif focused and st.get("pass"):
        b_col = "\x1b[1;32m"
        badge = "\x1b[1;30;42m LIVE \x1b[0m "
    elif focused and st.get("focused_mode"):
        b_col = "\x1b[1;36m"
        badge = "\x1b[1;30;46m FOCUS \x1b[0m "
    elif focused:
        b_col = "\x1b[36m"
        badge = "\x1b[1;36m[NORMAL]\x1b[0m "
    elif r.get("active"):
        b_col = "\x1b[36m"
        badge = "\x1b[36m*\x1b[0m "
    else:
        b_col = "\x1b[2;37m"
        badge = "  "

    role = "\x1b[1;33m*M\x1b[0m " if is_master else ""
    r_node = r.get("node", "local") or "local"
    r_sock = r.get("socket", sock) or "default"
    if st.get("net_scope"):
        _ncol = 33 if r_node == "local" else (31 + (sum(ord(c) for c in r_node) % 6))
        sock_pill = f"\x1b[1;{_ncol}m[{r_node}:{r_sock}]\x1b[0m "
    elif st.get("scope_sock") == "*":
        sock_pill = f"\x1b[36m[{r_sock}]\x1b[0m "
    else:
        sock_pill = ""
    sess_win = f"\x1b[1m{r['session']}:{r['wname']}\x1b[0m"
    pid_cmd = f"\x1b[35m{r['pane_id']}\x1b[0m \x1b[32m{r['cmd']}\x1b[0m"
    dims = f"\x1b[2m{r.get('dims', '')}\x1b[0m"
    r_pid = r.get("pane_id", "")
    cache_entry = (st.get("cache") or {}).get((r_node, r_sock, r_pid))
    is_hub_live = (r_node, r_sock, r_pid) in (st.get("_rust_hub_panes") or {})
    if format_freshness_badge is not None:
        stale_badge = format_freshness_badge(
            cache_entry, now, cache_ttl=CACHE_TTL,
            is_remote=(r_node != "local"), is_hub_live=is_hub_live,
        )
    else:
        stale_badge = ""
        if cache_entry is not None:
            _age = max(0.0, now - float(cache_entry[1] or 0.0))
            if _age > CACHE_TTL:
                stale_badge = f"\x1b[2;33m{int(_age)}s\x1b[0m "
        elif r_node != "local":
            stale_badge = "\x1b[2;36m[…]\x1b[0m "
    try:
        _tk = (r.get("node", "local") or "local",
               r.get("socket", sock) or "default",
               r.get("window_id", "") or "")
        _xformed = _tk in (st.get("transforms") or {})
    except Exception:
        _xformed = False
    clip_badge = (
        format_clip_badge(str(r.get("dims", "") or ""), inner_w, body_h, transformed=_xformed)
        if format_clip_badge is not None else ""
    )
    pty_badge = (f"\x1b[1;35m[PTY:{r.get('vis_w', '?')}x{r.get('vis_h', '?')}]\x1b[0m "
                 if _xformed else "")
    scroll_off = (int(st.get("scroll_offset", 0) or 0) if focused else 0)
    if is_dead and cache_entry is not None and not cache_entry[0]:
        tail = []
    else:
        tail = _pane_tail_lines(r.get("socket", sock), st, r["pane_id"],
                                body_h, now, node=r.get("node", "local"),
                                scroll_offset=scroll_off)
    if not tail and is_dead:
        tail = ["\x1b[1;31m[Pane exited / dead]\x1b[0m",
                "\x1b[2m  Press x/Del to reap, or r to respawn\x1b[0m"]
    elif not tail and cache_entry is None and r_node != "local":
        tail = [f"\x1b[2m[… waiting for {r_node} sweep]\x1b[0m"]
    tail_tuple = tuple(tail) if tail else ()
    if tail:
        st.setdefault("_rendered_tails", {})[(r_node, r_sock, r_pid)] = tail_tuple

    _search_on = bool(st.get("filter_active") and (st.get("filter_query") or "").strip())
    _hl_terms = tuple(st.get("search_hl_terms") or ()) if _search_on else ()
    _s_case = bool(st.get("search_case"))
    _s_regex = bool(st.get("search_regex"))
    _rows_list = st.get("rows") or []
    _matched_rows = st.get("search_matched_rows") or set()
    _row_counts = st.get("search_row_counts") or {}
    _is_dimmed = False
    _hit_n = 0
    _is_confirmed_hit = False
    if _search_on:
        try:
            _r_idx = _rows_list.index(r)
        except ValueError:
            _r_idx = -1
        _hit_n = int(_row_counts.get(_r_idx, 0) or 0)
        _is_confirmed_hit = _r_idx in (st.get("search_confirmed_rows") or ())
        if not focused and _r_idx not in _matched_rows:
            _is_dimmed = True
            b_col = "\x1b[2;37m"
    if _search_on and _hl_terms and tail:
        tail = [
            _mux_highlight_terms(
                ln, list(_hl_terms), is_focused=focused,
                case_sensitive=_s_case, is_regex=_s_regex,
            )
            for ln in tail
        ]
        tail_tuple = tuple(tail)
    has_unread, card_state, activity_badge = _detect_card_activity(
        st, (r_node, r_sock, r_pid), tail_tuple, is_dead, focused
    )
    is_marked = (r_node, r_sock, r_pid) in (st.get("marked_keys") or ())
    is_pinned = (r_node, r_sock, r_pid) in (st.get("pinned_keys") or ())

    cc = st.get("_card_cache")
    if not isinstance(cc, collections.OrderedDict):
        cc = collections.OrderedDict()
        st["_card_cache"] = cc
    rank_val = int(r.get("rank") or 0)
    try:
        _top_n_preview = int(st.get("_rank_count_buf") or 0)
    except (TypeError, ValueError):
        _top_n_preview = 0
    in_top_n = bool(_top_n_preview > 0 and 1 <= rank_val <= _top_n_preview)
    if in_top_n and not focused:
        b_col = "\x1b[1;33m"
    card_key = (
        r_node, r_sock, r_pid, w, h, focused, is_master, card_num, rank_val, in_top_n,
        bool(st.get("pass")), bool(st.get("focused_mode")), bool(st.get("prefix")), scroll_off,
        is_dead, bool(r.get("active")),
        has_unread, card_state, is_marked, is_pinned,
        tail_tuple, clip_badge, stale_badge, pty_badge, sock_pill,
        _search_on, _hl_terms, _is_dimmed, _s_case, _s_regex, _hit_n, _is_confirmed_hit,
        r.get("session", ""), r.get("wname", ""), r.get("cmd", ""),
        r.get("dims", ""),
    )
    if card_key in cc:
        cc.move_to_end(card_key)
        return list(cc[card_key])

    if in_top_n:
        rank_badge = f"\x1b[1;30;43m[#{rank_val}]\x1b[0m "
    else:
        rank_badge = f"\x1b[2;36m[#{rank_val}]\x1b[0m " if rank_val > 0 else ""
    qj_badge = f"\x1b[2;33m^{card_num}\x1b[0m " if (st.get("prefix") and 1 <= card_num <= 9) else ""
    num_badge = f"{rank_badge}{qj_badge}"
    pin_badge = "\x1b[1;33m[PIN]\x1b[0m " if is_pinned else ""
    mark_badge = "\x1b[1;35m[✓]\x1b[0m " if is_marked else ""
    scroll_badge = f"\x1b[1;33m[+{scroll_off}]\x1b[0m " if scroll_off > 0 else ""
    if _search_on and _hit_n > 0:
        if _is_confirmed_hit:
            hit_badge = f"\x1b[1;32m[{_hit_n} ✓]\x1b[0m "
        else:
            hit_badge = f"\x1b[1;33m[{_hit_n} hit{'s' if _hit_n != 1 else ''}]\x1b[0m "
    else:
        hit_badge = ""
    title_core = f" {num_badge}{pin_badge}{mark_badge}{badge}{hit_badge}{scroll_badge}{activity_badge}{role}{sock_pill}{sess_win} {pid_cmd} {dims} {clip_badge}{stale_badge}{pty_badge}"
    card = None
    try:
        from magic.termcells import compose_mux_card as _rust_compose_card
        card = _rust_compose_card(b_col, title_core, tail or [], w, h)
    except Exception:
        card = None
    if card is None:
        tb_btns = ""
        if card_titlebar_buttons is not None and inner_w >= 26:
            try:
                tb_btns, _ = card_titlebar_buttons(is_master, bool(st.get("max_zoom")))
            except Exception:
                tb_btns = ""
        tb_w = get_visible_width(tb_btns) if tb_btns else 0
        avail_title_w = max(1, inner_w - tb_w)
        title_fit = truncate_ansi(title_core, avail_title_w, pad=False)
        dashes = max(0, avail_title_w - get_visible_width(title_fit))
        top_bar = f"{b_col}\u256d\x1b[0m{title_fit}{b_col}{'\u2500' * dashes}\x1b[0m{tb_btns}{b_col}\u256e\x1b[0m"

        raw_rows = [tail[i] if i < len(tail) else "" for i in range(body_h)]
        cells = truncate_ansi_batch(raw_rows, inner_w, pad=True)
        body = [f"{b_col}\u2502\x1b[0m{cell}\x1b[0m{b_col}\u2502\x1b[0m" for cell in cells]

        bot_bar = f"{b_col}\u2570{'\u2500' * inner_w}\u256f\x1b[0m"
        card = [top_bar] + body + [bot_bar]
    if scroll_off > 0 and body_h >= 2 and len(card) >= body_h + 2:
        sc_entry = (st.get("_scroll_cache") or {}).get((r_node, r_sock, r_pid))
        total_hist = len(sc_entry[0]) if (sc_entry and sc_entry[0]) else (body_h + scroll_off)
        max_off = max(1, total_hist - body_h)
        thumb_h = max(1, min(body_h, (body_h * body_h) // max(1, total_hist)))
        frac = min(1.0, max(0.0, 1.0 - (scroll_off / max_off)))
        thumb_top = int(round(frac * (body_h - thumb_h)))
        for bi in range(thumb_top, min(body_h, thumb_top + thumb_h)):
            ln = card[1 + bi]
            pos = ln.rfind("\u2502")
            if pos != -1:
                card[1 + bi] = ln[:pos] + "\x1b[1;33m\u2588\x1b[0m" + ln[pos + 1:]
    cc[card_key] = card
    if len(cc) > 32:
        cc.popitem(last=False)
    return list(card)


def _hstack(blocks: List[List[str]], widths: List[int],
            height: int, gap: str = " ") -> List[str]:
    """Join rendered card blocks horizontally without ANSI bleed."""
    out: List[str] = []
    for row_i in range(max(0, height)):
        parts: List[str] = []
        for col_i, blk in enumerate(blocks):
            w = widths[col_i] if col_i < len(widths) else 20
            if row_i < len(blk):
                parts.append(blk[row_i])
            else:
                parts.append(" " * w)
        out.append(gap.join(parts))
    return out


def _vstack(blocks: List[List[str]], width: int, total_h: int) -> List[str]:
    """Stack card blocks vertically, padded to total_h."""
    out: List[str] = []
    for blk in blocks:
        out.extend(blk)
    while len(out) < total_h:
        out.append(" " * width)
    return out[:total_h]


def _split_heights(total_h: int, n: int, min_h: int = 4) -> List[int]:
    """Divide total_h cleanly across n stacked cards."""
    if n <= 0:
        return []
    base = max(min_h, total_h // n)
    rem = max(0, total_h - base * n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def _split_weighted_sizes(total: int, n: int, focus_idx: Optional[int],
                          min_other: int, focus_ratio: float = 0.52) -> List[int]:
    """Divide `total` across `n` slots, giving `focus_idx` a larger share when space allows."""
    if n <= 0:
        return []
    if n == 1 or focus_idx is None or not (0 <= focus_idx < n):
        return _split_heights(total, n, min_h=min_other)
    equal = total // n
    target_focus = max(equal + 2, int(round(total * focus_ratio)))
    max_focus = total - (n - 1) * min_other
    if max_focus <= equal:
        return _split_heights(total, n, min_h=min_other)
    focus_sz = min(target_focus, max_focus)
    if focus_sz <= equal:
        return _split_heights(total, n, min_h=min_other)
    others = _split_heights(total - focus_sz, n - 1, min_h=min_other)
    out: List[int] = []
    oi = 0
    for i in range(n):
        if i == focus_idx:
            out.append(focus_sz)
        else:
            out.append(others[oi])
            oi += 1
    return out


def _render_mux_header(app, st: Dict[str, Any], node: str, sock: str,
                       sess: str, rows: List[Dict[str, Any]],
                       cur: Dict[str, Any] | None,
                       layout: str, width: int) -> str:
    """Top pill bar (y == 1) + records header_pills hit ranges."""
    mode = (
        "PASS" if st.get("pass")
        else ("PREFIX" if st.get("prefix")
              else ("FOCUSED" if st.get("focused_mode") else "NORMAL"))
    )
    awm_layout = (cur or {}).get("wlayout") or "tile-left"
    mwfact = (
        int(st["mwfact_override"])
        if st.get("mwfact_override") is not None
        else (cur or {}).get("mwfact", 60)
    )
    compact = width < 120
    if st.get("all_view"):
        _scope_lbl = "[All]" if compact else "[Scope: ALL]"
    elif _resolve_selection_scopes(app)[0]:
        _scope_lbl = "[Sel]" if compact else "[Scope: Sel]"
    else:
        _scope_lbl = "[Cur]" if compact else "[Scope: Cur]"
    try:
        from magic.trix_columns import col2_sort_label as _c2_s_lbl
        _sort_lbl = _c2_s_lbl((getattr(app, "_col_sort", {}) or {}).get(1, ""))
    except Exception:
        _sort_lbl = "Newest"
    pills: List[Tuple[str, str, str]] = [
        ("scope", _scope_lbl, "toggle all-fleet vs cursor-scoped"),
        ("mode", f"[{mode}]", "toggle passthrough"),
        ("view", f"[{layout}]" if compact else f"[View: {layout} ▾]", "cycle grid view"),
        ("sort", f"[{_sort_lbl}]" if compact else f"[Sort: {_sort_lbl}]", "cycle synced rank/sort"),
        ("awm", f"[{awm_layout[:4]} {mwfact}%]" if compact else f"[AWM: {awm_layout} {mwfact}%]", "cycle awesomemux layout"),
    ]
    nx = len(st.get("transforms") or {})
    if nx or st.get("auto_transform"):
        pills.append(("xform", f"[XF:{nx}]" if compact else f"[XFORM:{nx}]", "retire viewport transforms"))
        fw = "FOC" if (compact and st.get("focus_weighted")) else ("FOCUS" if st.get("focus_weighted") else "ALL")
        pills.append(("xmode", f"\x1b[1;30;45m[T:{nx} {fw}]\x1b[0m" if compact else f"\x1b[1;30;45m [T] PTY:{nx} ({fw}) \x1b[0m",
                      "toggle focus/all"))
    else:
        pills.append(("xmode", "\x1b[2m[T]\x1b[0m" if compact else "\x1b[2m [T] FitPTY \x1b[0m",
                      "apply viewport transforms"))
    right_pills: List[Tuple[str, str, str]] = [
        ("help", "[?]" if compact else "[? Help]", "keymap legend"),
        ("exit", "[X]" if compact else "[X Exit]", "exit mux"),
    ]
    fq = st.get("filter_query", "")
    if fq:
        _fq_show = fq if (not compact or len(fq) <= 10) else (fq[:9] + "…")
        pills.insert(0, ("filter", f"[/{_fq_show}]", "live pane filter"))
    mk_set = st.get("marked_keys") or ()
    marked_n = len(mk_set)
    if marked_n:
        _mk_ranks = [
            f"#{int(r.get('rank') or (i + 1))}"
            for i, r in enumerate(rows)
            if (r.get("node", "local") or "local",
                r.get("socket", "default") or "default",
                r.get("pane_id", "")) in mk_set
        ]
        if _mk_ranks and not compact:
            _mr_str = (",".join(_mk_ranks) if len(_mk_ranks) <= 3
                       else ",".join(_mk_ranks[:3]) + f"+{len(_mk_ranks) - 3}")
            _mk_lbl = f"\x1b[1;35m[Marked:{marked_n} ({_mr_str})]\x1b[0m"
        else:
            _mk_lbl = f"\x1b[1;35m[M:{marked_n}]\x1b[0m" if compact else f"\x1b[1;35m[Marked:{marked_n}]\x1b[0m"
        pills.insert(0, ("marked", _mk_lbl, "marked cards for broadcast/open"))
    pinned_n = len(st.get("pinned_keys") or ())
    if pinned_n:
        pills.insert(0, ("pinned", f"\x1b[33m[P:{pinned_n}]\x1b[0m" if compact else f"\x1b[33m[Pin:{pinned_n}]\x1b[0m", "pinned cards"))
    if st.get("attention_only"):
        pills.insert(0, ("attn", "\x1b[1;33m[!]\x1b[0m" if compact else "\x1b[1;33m[! Attn]\x1b[0m", "attention-only filter"))
    if st.get("max_zoom"):
        pills.insert(0, ("max_zoom", "\x1b[1;30;46m[MAX]\x1b[0m" if compact else "\x1b[1;30;46m [MAX] \x1b[0m", "restore grid"))
    _tp = int(st.get("total_pages", 1) or 1)
    _pi = int(st.get("page_idx", 0) or 0)
    if _tp > 1:
        pills.insert(0, ("page", f"[\u25c0 {_pi + 1}/{_tp} \u25b6]", "prev/next page"))
    vis_n = st.get("_last_vis_count", len(rows))
    idx_cur = st.get("idx", 0) + 1 if rows else 0
    win_tag = f" showing {vis_n}/{len(rows)} #{idx_cur}" if len(rows) > vis_n else f" ({len(rows)} panes)"
    max_node_len = 14 if compact else 26
    short_node = node if len(node) <= max_node_len else (node[:max_node_len - 3] + "...")
    left = f" MUX {short_node}/{sock}/{sess or '*'}{win_tag} "
    # Reserve space for right-pinned [?] and [X] pills so they are never truncated off.
    right_w = sum(get_visible_width(lbl) for _, lbl, _ in right_pills) + len(right_pills)
    pills_w = sum(get_visible_width(lbl) + 1 for _, lbl, _ in pills)
    if not compact and (get_visible_width(left) + pills_w + right_w > width):
        right_pills = [("help", "[?]", "keymap legend"), ("exit", "[X]", "exit mux")]
        right_w = sum(get_visible_width(lbl) for _, lbl, _ in right_pills) + len(right_pills)
        if get_visible_width(left) + pills_w + right_w > width:
            _comp_map = {
                "scope": "[All]" if st.get("all_view") else ("[Sel]" if _resolve_selection_scopes(app)[0] else "[Cur]"),
                "awm": f"[{awm_layout[:4]} {mwfact}%]",
                "sort": f"[{_sort_lbl}]",
            }
            pills = [
                (pid, _comp_map.get(pid, lbl), hint)
                for pid, lbl, hint in pills
            ]
    avail = max(0, width - right_w)
    if get_visible_width(left) > avail:
        left = truncate_ansi(left, avail, pad=False)
    bar = left
    ranges: List[Tuple[str, int, int, int]] = []
    x = get_visible_width(left) + 1  # 1-based terminal columns
    for pid, label, _hint in pills:
        lw = get_visible_width(label)
        if x - 1 + lw + 1 > avail:
            continue
        bar += label + " "
        x1 = x + lw - 1
        ranges.append((pid, 1, x, x1))
        x = x1 + 2
    cur_w = get_visible_width(bar)
    if cur_w < avail:
        bar += " " * (avail - cur_w)
    rx = max(1, width - right_w + 1)
    for pid, label, _hint in right_pills:
        lw = get_visible_width(label)
        if rx - 1 + lw <= width:
            bar += label + " "
            ranges.append((pid, 1, rx, rx + lw - 1))
            rx += lw + 1
    st["header_pills"] = [(pid, y0, xa, xb) for pid, y0, xa, xb in ranges]
    return truncate_ansi(bar, width, pad=True)


def _render_mux_keybar(app, st: Dict[str, Any],
                       cur: Dict[str, Any] | None, width: int) -> str:
    """Mode-aware bottom keybar (y == height)."""
    if st.get("kill_confirm_row"):
        kr = st["kill_confirm_row"]
        bar = (f"-- MUX KILL PANE ({kr.get('session', '')}:{kr.get('wname', '')} "
               f"{kr.get('pane_id', '')}) -- Kill live pane? │ [y] Yes │ [n/Esc] Cancel")
        return truncate_ansi(bar, width, pad=True)
    if st.get("rename_active"):
        rr = st.get("_rename_target") or cur or {}
        buf = st.get("rename_buf", "")
        bar = (f"-- MUX RENAME ({rr.get('session', '')}:{rr.get('wname', '')}) -- "
               f"> {buf}▌ │ [Enter] Apply │ [Ctrl+U] Clear │ [Esc] Cancel")
        return truncate_ansi(bar, width, pad=True)
    if st.get("broadcast_active"):
        buf = st.get("broadcast_buf", "")
        n_tgt = len(st.get("_broadcast_targets") or [])
        bar = (f"-- MUX BROADCAST ({n_tgt} pane{'s' if n_tgt != 1 else ''}) -- "
               f"> {buf}▌ │ [Enter] Send │ [Ctrl+U] Clear │ [Esc/Ctrl+C] Cancel")
        return truncate_ansi(bar, width, pad=True)
    if st.get("filter_active"):
        fq = st.get("filter_query", "")
        scope_lbl = "FOCUSED" if st.get("focused_mode") else "GRID+READBACK"
        m_list = st.get("search_matches") or []
        m_cnt = len(m_list)
        m_pos = (int(st.get("search_match_idx", -1)) + 1) if m_cnt > 0 and st.get("search_match_idx", -1) >= 0 else 0
        m_info = f"({m_pos}/{m_cnt})" if fq.strip() else "(type query or [↑] hist)"
        aa_pill = "\x1b[1;30;43m[Aa]\x1b[0m" if st.get("search_case") else "\x1b[2m[Aa]\x1b[0m"
        re_pill = "\x1b[1;30;43m[.*]\x1b[0m" if st.get("search_regex") else "\x1b[2m[.*]\x1b[0m"
        flt_pill = "\x1b[1;30;43m[Filter]\x1b[0m" if st.get("search_hide_nonmatch") else "\x1b[2m[Filter]\x1b[0m"
        bar = (f"\x1b[1;30;45m -- MUX SEARCH (/) [{scope_lbl}] -- \x1b[0m "
               f"\x1b[1;35m/\x1b[1;37m{fq}\x1b[7m \x1b[0m {aa_pill}{re_pill}{flt_pill} "
               f"\x1b[1;33m{m_info}\x1b[0m │ [↑/↓/Enter] Match │ [^Space] Mark │ [^A] AllHits │ [^O/^E] Open │ [Ctrl+F] Filter │ [Esc] Exit")
        return truncate_ansi(bar, width, pad=True)
    if active_mux_toast is not None and format_toast_bar is not None:
        _toast = active_mux_toast(st)
        if _toast is not None:
            return format_toast_bar(_toast[0], _toast[1], width)
    if st.get("pass"):
        sess = (cur or {}).get("session", "")
        wname = (cur or {}).get("wname", "")
        pid = (cur or {}).get("pane_id", "")
        soff = int(st.get("scroll_offset", 0) or 0)
        stag = f" +{soff}L" if soff > 0 else ""
        bar = (f"\x1b[1;30;42m -- MUX PASSTHROUGH ({sess}:{wname} {pid}{stag}) LIVE PTY -- \x1b[0m "
               f"\x1b[32mKeys live to PTY │ [Wheel] History │ [Double-Esc / Ctrl+]] Exit │ [Esc] Send Esc\x1b[0m")
    elif st.get("prefix"):
        bar = ("-- MUX PREFIX -- [1-9] Jump │ [h/l] MasterWidth ±5% │ [Enter] SwapMaster "
               "│ [z] TmuxZoom │ [n/b] Win │ [c] NewWin │ [C-u] BreakPane "
               "│ [T] AutoFit │ [w] Focus/All │ [Esc] Cancel")
    elif st.get("_rank_count_buf"):
        _total_r = len(st.get("rows") or ())
        try:
            _raw_n = int(st["_rank_count_buf"])
        except (TypeError, ValueError):
            _raw_n = 0
        _eff_n = min(_raw_n, _total_r)
        bar = (f"\x1b[1;30;43m -- MUX TOP-{_eff_n}/{_total_r} -- \x1b[0m "
               f"[#1..#{_eff_n}] │ [^O] Full (kitty) │ [^E] Fast (foot) "
               f"│ [Space] Smart-Mark │ [Bksp] Edit │ [Esc] Clear")
    elif st.get("focused_mode"):
        sess = (cur or {}).get("session", "")
        wname = (cur or {}).get("wname", "")
        pid = (cur or {}).get("pane_id", "")
        soff = int(st.get("scroll_offset", 0) or 0)
        stag = f" +{soff}L" if soff > 0 else ""
        bar = (f"-- MUX FOCUSED ({sess}:{wname} {pid}{stag}) -- [Wheel/PgUp/PgDn] History "
               f"│ [G] Live │ [i / R-Click] Type │ [Enter / 2xClick] Attach │ [Esc] Normal")
    else:
        _cur_state = ((st.get("_card_states") or {}).get(_row_key(cur)) if cur else "")
        _act5 = "[y] Approve" if _cur_state == "WAIT" else "[s] Swap"
        bar = (f"-- MUX NORMAL -- [h/j/k/l] Move │ [i] Type │ [Enter] Attach "
               f"│ [/] Filter │ {_act5} │ [?] Help")
    return truncate_ansi(bar, width, pad=True)


def _transform_key(node: str, sock: str, window_id: str) -> tuple:
    return (node or "local", sock or "default", window_id or "")


def _evict_window_cache(st: Dict[str, Any], node: str, sock: str,
                        window_id: str) -> None:
    try:
        with _MUX_LOCK:
            c = st.get("cache", {})
            ccache = st.get("_card_cache")
            scache = st.get("_scroll_cache")
            epochs = st.setdefault("_cache_epochs", {})
            rows = st.get("rows", []) or []
            # Pane ids are computed ONCE, matched on the full 3-tuple so
            # same-%N / same-@wid panes on other nodes never collide.
            if window_id:
                pids = {r.get("pane_id") for r in rows
                        if (r.get("node", "local") or "local") == node
                        and (r.get("socket", "default") or "default") == sock
                        and r.get("window_id") == window_id}
            else:
                pids = set()
            evict_keys = set()
            for k in [k for k in c if k[0] == node and k[1] == sock]:
                if not window_id or k[2] in pids:
                    c.pop(k, None)
                    evict_keys.add(k)
            for pid in pids:
                if pid:
                    evict_keys.add((node, sock, pid))
            for ek in evict_keys:
                epochs[ek] = int(epochs.get(ek, 0)) + 1
                if scache:
                    scache.pop(ek, None)
            if ccache and evict_keys:
                for ck in list(ccache.keys()):
                    if ck[:3] in evict_keys:
                        ccache.pop(ck, None)
    except Exception:
        pass


_ATEXIT_REGISTERED = False


def _ensure_atexit_retire() -> None:
    """Ensure active viewport transforms are retired on process exit."""
    global _ATEXIT_REGISTERED
    if _ATEXIT_REGISTERED:
        return
    _ATEXIT_REGISTERED = True
    try:
        import atexit
        atexit.register(lambda: retire_transforms(None, silent=True))
    except Exception:
        pass


def _has_attached_client(node: str, sock: str, window_id: str) -> bool:
    """True when an interactive (non-control-mode) tmux client is viewing `window_id`."""
    if not window_id:
        return False
    args = ["list-clients", "-F", "#{client_flags}|#{window_id}"]
    try:
        out = _run(sock, args) if node == "local" else _run_remote(node, sock, args)
    except Exception:
        return False
    for line in (out or "").splitlines():
        if "|" not in line:
            continue
        flags, c_wid = line.split("|", 1)
        if "control-mode" in flags:
            continue
        if c_wid.strip() == window_id:
            return True
    return False


def _retire_client_viewed_transforms(app, now: float) -> int:
    """Release any active mux window-size lock currently viewed by a real client."""
    st = _mux_state(app)
    transforms = st.get("transforms") or {}
    if not transforms:
        return 0
    last_ts = float(st.get("_last_client_yield_at") or 0.0)
    if (now - last_ts) < 0.3:
        return 0
    st["_last_client_yield_at"] = now
    by_ns: Dict[Tuple[str, str], List[str]] = {}
    for (node, sock, wid) in list(transforms.keys()):
        if wid:
            by_ns.setdefault((node, sock), []).append(wid)
    retired = 0
    for (node, sock), wids in by_ns.items():
        args = ["list-clients", "-F", "#{client_flags}|#{window_id}"]
        try:
            out = _run(sock, args) if node == "local" else _run_remote(node, sock, args)
        except Exception:
            continue
        viewed: set = set()
        for line in (out or "").splitlines():
            if "|" not in line:
                continue
            flags, c_wid = line.split("|", 1)
            if "control-mode" in flags:
                continue
            c_wid = c_wid.strip()
            if c_wid:
                viewed.add(c_wid)
        for wid in wids:
            if wid in viewed and retire_one_transform(app, node, sock, wid):
                retired += 1
    return retired


def _send_control_cmd(node: str, sock: str, cmd: List[str]) -> bool:
    """Route tmux command(s) through a persistent control-mode stdin pipe when alive."""
    if not cmd:
        return False
    try:
        from magic.tree_navigator import get_control_session
        cs = get_control_session(sock or "default", node=node or "local")
        if not cs or not cs.alive():
            return False
        proc = getattr(cs, "proc", None)
        stdin = getattr(proc, "stdin", None)
        if stdin is None:
            return False
        subcmds: List[List[str]] = []
        cur_c: List[str] = []
        for tok in cmd:
            if tok == ";":
                if cur_c:
                    subcmds.append(cur_c)
                    cur_c = []
            else:
                cur_c.append(tok)
        if cur_c:
            subcmds.append(cur_c)
        if not subcmds:
            return False
        payload = "".join(
            " ".join(shlex.quote(t) for t in sc) + "\n"
            for sc in subcmds
        ).encode("utf-8")
        lock = getattr(cs, "lock", None)
        if lock is not None:
            with lock:
                if hasattr(cs, "last_used_ts"):
                    cs.last_used_ts = time.monotonic()
                stdin.write(payload)
                stdin.flush()
        else:
            if hasattr(cs, "last_used_ts"):
                cs.last_used_ts = time.monotonic()
            stdin.write(payload)
            stdin.flush()
        return True
    except Exception:
        return False


def _restore_window_size(node: str, sock: str, wid: str, orig: str,
                         orig_w: int = 0, orig_h: int = 0) -> None:
    """Release manual resize lock, clear @trix_xform* tags, and snap size."""
    if not wid:
        return
    if node == "local":
        should_restore, _ = _release_xform_lease(str(sock), str(wid), pid=os.getpid())
        if not should_restore:
            _mux_telem(
                "trix_mux", "resize", "skip_restore_peer_lease",
                socket=str(sock), target=str(wid),
            )
            return
    snap = _has_attached_client(node, sock, wid)
    cmd = _build_restore_xform_cmds(
        wid, snap=snap, orig_ws=orig, orig_w=orig_w, orig_h=orig_h,
    )
    if node == "local":
        if not _send_control_cmd(node, sock, cmd):
            _run(sock, cmd)
        return
    if not _send_control_cmd(node, sock, cmd):
        _run_remote(node, sock, cmd)


def _discover_local_sockets(app=None) -> List[str]:
    """Return deduplicated local tmux socket names/paths to inspect."""
    socks: List[str] = ["default"]
    seen = {"default"}

    def _add(s: str) -> None:
        s = (s or "").strip()
        if s and s not in seen:
            seen.add(s)
            socks.append(s)

    if app is not None:
        st_obj = getattr(app, "state", None)
        for s in (getattr(st_obj, "sockets", None) or ()):
            _add(str(s))
        for r in (_mux_state(app).get("rows") or ()):
            if (r.get("node") or "local") == "local":
                _add(str(r.get("socket") or "default"))
    sock_dir = os.path.expanduser("~/.config/tmux/sockets")
    try:
        if os.path.isdir(sock_dir):
            for name in os.listdir(sock_dir):
                _add(os.path.join(sock_dir, name))
    except Exception:
        pass
    return socks


def sweep_orphaned_xform_locks(app=None,
                               sockets: Optional[List[str]] = None) -> int:
    """Release expired @trix_xform=1 (or client-stuck manual) locks left by dead trix runs."""
    active = set((_mux_state(app).get("transforms") or {}).keys())
    socks = list(sockets) if sockets is not None else _discover_local_sockets(app)
    swept = 0
    fmt = "#{window_id}|#{window-size}|#{@trix_xform}|#{@trix_xform_owner}|#{@trix_xform_ts}|#{@trix_xform_orig}"
    for sock in socks:
        try:
            out = _run(sock, ["list-windows", "-a", "-F", fmt])
        except Exception:
            continue
        for line in (out or "").splitlines():
            parts = line.split("|", 5)
            if len(parts) < 3:
                continue
            wid = parts[0].strip()
            ws = parts[1].strip()
            tag = parts[2].strip()
            owner = parts[3].strip() if len(parts) > 3 else ""
            ts_str = parts[4].strip() if len(parts) > 4 else ""
            orig_raw = parts[5].strip() if len(parts) > 5 else ""
            if not wid or ("local", sock, wid) in active:
                continue
            should_sweep = False
            orig_ws = ""
            orig_w = 0
            orig_h = 0
            if tag == "1":
                if _is_xform_lease_expired(owner, ts_str):
                    should_sweep = True
                    orig_w, orig_h, orig_ws = _decode_xform_orig(orig_raw)
            elif ws == "manual" and _has_attached_client("local", sock, wid):
                should_sweep = True
            if should_sweep:
                try:
                    _restore_window_size(
                        "local", sock, wid, orig_ws, orig_w=orig_w, orig_h=orig_h,
                    )
                    swept += 1
                except Exception:
                    pass
    return swept


def apply_viewport_transforms(app) -> int:
    """Resize visible card windows/panes to card inner dims. Returns count."""
    st = _mux_state(app)
    rows = st.get("rows", []) or []
    vis = [r for r in rows
           if isinstance(r.get("vis_w"), int)
           and isinstance(r.get("vis_h"), int)]
    if not vis:
        return 0
    # Group by window; focused card wins shared-window dims.
    by_win: Dict[tuple, Dict[str, Any]] = {}
    order: List[tuple] = []
    for r in vis:
        k = _transform_key(r.get("node", "local"), r.get("socket", "default"),
                           r.get("window_id", ""))
        if k not in by_win:
            by_win[k] = r
            order.append(k)
    my_owner = _make_xform_owner()
    now_epoch = int(time.time())
    applied = 0
    for k in order:
        node, sock, wid = k
        r = by_win[k]
        target = wid or r.get("pane_id", "")
        # Yield resize priority to any main interactive tmux viewport viewing this window.
        if should_auto_fit_focused is not None:
            if not should_auto_fit_focused(node, sock, wid, _has_attached_client):
                if wid:
                    retire_one_transform(app, node, sock, wid)
                continue
        elif _has_attached_client(node, sock, wid):
            retire_one_transform(app, node, sock, wid)
            continue
        w, h = max(10, r["vis_w"]), max(3, r["vis_h"])
        if k not in st.setdefault("transforms", {}):
            orig = ""
            srv_tag = ""
            srv_owner = ""
            srv_ts = ""
            srv_orig = ""
            try:
                q_args = ["display-message", "-p", "-t", target,
                          "#{window-size}|#{@trix_xform}|#{@trix_xform_owner}|#{@trix_xform_ts}|#{@trix_xform_orig}"]
                raw_meta = (_run(sock, q_args) if node == "local"
                            else _run_remote(node, sock, q_args)).strip()
                mparts = raw_meta.split("|", 4)
                if mparts:
                    orig = mparts[0].strip()
                if len(mparts) > 1:
                    srv_tag = mparts[1].strip()
                if len(mparts) > 2:
                    srv_owner = mparts[2].strip()
                if len(mparts) > 3:
                    srv_ts = mparts[3].strip()
                if len(mparts) > 4:
                    srv_orig = mparts[4].strip()
            except Exception:
                orig = ""
            if not _can_claim_server_lease(srv_tag, srv_owner, srv_ts, requester_owner=my_owner):
                _mux_telem(
                    "trix_mux", "resize", "yield_server_lease",
                    socket=str(sock), target=str(target),
                    detail={"owner": srv_owner, "ts": srv_ts, "me": my_owner},
                )
                continue
            orig_w, orig_h = _parse_pane_dims(str(r.get("dims") or ""))
            if srv_orig:
                dec_w, dec_h, dec_ws = _decode_xform_orig(srv_orig)
                if dec_w >= 20 and dec_h >= 6:
                    orig_w, orig_h = dec_w, dec_h
                if dec_ws:
                    orig = dec_ws
            st["transforms"][k] = {
                "orig_ws": orig, "orig_w": orig_w, "orig_h": orig_h,
                "w": w, "h": h, "target": target,
            }
            _ensure_atexit_retire()
        else:
            st["transforms"][k]["w"] = w
            st["transforms"][k]["h"] = h
            st["transforms"][k].setdefault("target", target)
        if node == "local" and wid:
            _req_ts = (
                getattr(app, "_last_user_action_ts", 0.0)
                or getattr(app, "_init_ts", 0.0)
                or st.setdefault("_init_ts", time.time())
            )
            _cur_tr = st["transforms"][k]
            _won, _lease = _acquire_xform_lease(
                str(sock), str(wid),
                pid=os.getpid(), req_ts=_req_ts,
                w=int(w), h=int(h),
                orig_w=int(_cur_tr.get("orig_w", 0)),
                orig_h=int(_cur_tr.get("orig_h", 0)),
                orig_ws=str(_cur_tr.get("orig_ws", "")),
            )
            if not _won:
                _mux_telem(
                    "trix_mux", "resize", "yield_lease",
                    socket=str(sock), target=str(wid),
                    detail={"owner_pid": _lease.get("pid"), "owner_req_ts": _lease.get("req_ts"), "my_req_ts": _req_ts},
                )
                continue
            _cur_tr["orig_w"] = int(_lease.get("orig_w", _cur_tr.get("orig_w", 0)))
            _cur_tr["orig_h"] = int(_lease.get("orig_h", _cur_tr.get("orig_h", 0)))
            _cur_tr["orig_ws"] = str(_lease.get("orig_ws", _cur_tr.get("orig_ws", "")))
        # Multi-pane window: fit the focused pane to the card too.
        try:
            mates = [x for x in rows
                     if _transform_key(x.get("node", "local"),
                                       x.get("socket", "default"),
                                       x.get("window_id", "")) == k]
            _multi = len(mates) > 1
        except Exception:
            _multi = False
        _cur_tr = st["transforms"][k]
        _orig_enc = _encode_xform_orig(
            int(_cur_tr.get("orig_w", 0)),
            int(_cur_tr.get("orig_h", 0)),
            str(_cur_tr.get("orig_ws", "")),
        )
        _rp = str(r.get("pane_id", ""))
        atomic_cmd = _build_atomic_xform_cmd(
            str(target), int(w), int(h),
            owner=my_owner, ts=now_epoch, orig=_orig_enc,
            pane_id=_rp, multi_pane=_multi,
        )
        if node == "local":
            if not _send_control_cmd(node, sock, atomic_cmd):
                _run(sock, atomic_cmd)
        else:
            if not _send_control_cmd(node, sock, atomic_cmd):
                _run_remote(node, sock, atomic_cmd)
        _evict_window_cache(st, node, sock, wid)
        applied += 1
    try:
        app.set_status(f"Mux: transformed {applied} viewport(s) to card dims "
                       "([T] retire/reapply)")
        app.mark_dirty()
    except Exception:
        pass
    return applied


def retire_one_transform(app, node: str, sock: str, window_id: str) -> bool:
    """Retire a single window's transform (`-u` when no saved non-manual size)."""
    st = _mux_state(app)
    transforms = st.get("transforms") or {}
    key = (node or "local", sock or "default", window_id or "")
    info = transforms.pop(key, None)
    if info is None:
        return False
    orig = (info or {}).get("orig_ws", "")
    orig_w = int((info or {}).get("orig_w") or 0)
    orig_h = int((info or {}).get("orig_h") or 0)
    target = key[2] or (info or {}).get("target", "")
    try:
        _restore_window_size(key[0], key[1], target, orig, orig_w=orig_w, orig_h=orig_h)
        _evict_window_cache(st, key[0], key[1], key[2])
    except Exception:
        pass
    return True


def retire_transforms(app, silent: bool = False, async_restore: bool = False) -> int:
    """Restore pre-transform window sizes. Returns retired count."""
    st = _mux_state(app)
    transforms = st.get("transforms") or {}
    if not transforms:
        return 0
    items = list(transforms.items())
    st["transforms"] = {}
    n = 0
    to_restore = []
    for (node, sock, wid), info in items:
        orig = (info or {}).get("orig_ws", "")
        orig_w = int((info or {}).get("orig_w") or 0)
        orig_h = int((info or {}).get("orig_h") or 0)
        target = wid or (info or {}).get("target", "")
        if not target:
            continue
        _evict_window_cache(st, node, sock, wid)
        to_restore.append((node, sock, target, orig, orig_w, orig_h))
        n += 1
    if to_restore:
        if async_restore:
            # Release local leases synchronously (<0.1ms) before spawning the
            # background restore thread so a subsequent col3 passthrough sync
            # on the same PID isn't clobbered by the background thread.
            filtered = []
            for node, sock, target, orig, orig_w, orig_h in to_restore:
                if node == "local":
                    try:
                        should_restore, _ = _release_xform_lease(str(sock), str(target), pid=os.getpid())
                        if not should_restore:
                            continue
                    except Exception:
                        pass
                filtered.append((node, sock, target, orig, orig_w, orig_h))
            to_restore = filtered

        def _do_restore() -> None:
            for node, sock, target, orig, orig_w, orig_h in to_restore:
                try:
                    if async_restore and node == "local":
                        if _read_xform_lease(str(sock), str(target)) is not None:
                            continue
                    _restore_window_size(node, sock, target, orig, orig_w=orig_w, orig_h=orig_h)
                except Exception:
                    pass

        if to_restore and async_restore:
            threading.Thread(
                target=_do_restore,
                name="trix-mux-retire",
                daemon=True,
            ).start()
        elif to_restore:
            _do_restore()
    if not silent and app is not None:
        try:
            app.set_status(f"Mux: retired {n} viewport transform(s)")
            app.mark_dirty()
        except Exception:
            pass
    return n


def _compute_weighted_dims(st: Dict[str, Any], rows: List[Dict[str, Any]],
                           hit: List[tuple],
                           cur: Dict[str, Any] | None,
                           width: int, body_h: int) -> None:
    """Stamp inner card dims per visible row; boost the focused card.

    `r["vis_w"]`/`r["vis_h"]` come straight from the rendered card box
    (extent - 2); hidden rows are cleared. When `focus_weighted` is on
    and transforms are armed, a small focused stack card is promoted to
    generous interactive dims: `(max(56, 55% width - 2),
    max(14, 65% body_h - 2))`.
    """
    vis_pids: set = set()
    for (_x0, _y0, _x1, _y1, _ri) in hit:
        if 0 <= _ri < len(rows):
            rows[_ri]["vis_w"] = max(10, (_x1 - _x0 + 1) - 2)
            rows[_ri]["vis_h"] = max(3, (_y1 - _y0 + 1) - 2)
            vis_pids.add(rows[_ri].get("pane_id"))
    for _r in rows:
        if _r.get("pane_id") not in vis_pids:
            _r.pop("vis_w", None)
            _r.pop("vis_h", None)
    if st.get("focus_weighted") and len(rows) > 1 and \
            (st.get("transforms") or st.get("auto_transform")) and cur:
        try:
            _fw = max(56, int(width * 0.55) - 2)
            _fh = max(14, int(body_h * 0.65) - 2)
            if cur.get("vis_w", 0) < _fw or cur.get("vis_h", 0) < _fh:
                cur["vis_w"] = max(int(cur.get("vis_w", 0) or 0), _fw)
                cur["vis_h"] = max(int(cur.get("vis_h", 0) or 0), _fh)
        except Exception:
            pass


def _render_help_overlay(width: int, height: int) -> List[str]:
    rows = [
        " MUX HELP — keymap legend ",
        "",
        "  Focus:      h/j/k/l, arrows, Click,  g/G first/last,  </> Page (Wheel scrolls)",
        "  QuickJump:  C-Space/Alt+1-9 (#1-#9),  u next WAIT/ERR/unread,  y Approve WAIT",
        "  Pin/Attn:   p pin ([PIN]),  ! attention-only,  A Scope (Cursor vs All-Fleet)",
        "  Layout:     v / 1-6 View,  d Compact,  N 2-Master,  L Lock Master,  m Peek/Max",
        "  Workspace:  W Materialize scope to window,  + Spawn window,  C-r Refresh card",
        "  Filter:     / fuzzy filter (Up/Down/Tab step, Enter keep, Esc/Ctrl+C reset)",
        "  Mark/Bcast: Space mark+step,  M mark all,  B broadcast prompt",
        "  Lifecycle:  R rename window,  |/- split pane,  x/Del kill (confirm live)",
        "  Type:       i / a, Right-Click  (Double-Esc or Ctrl+] exits)",
        "  Attach:     Enter, Double-Click  (Alt/Ctrl+Click passthrough)",
        "  SwapMaster: s  (prefix Enter)    AwmLayout: Tab / [AWM] pill   Col3/Full: z",
        "  Prefix:     C-Space (h/l width, z zoom, n/b win, c new, C-u break)",
        "  FitPTY:     T apply/retire (C-Space T auto, C-Space w focus/all)",
        "              [XFORM] pill (R-click flips FOCUS/ALL)",
        "  Dead pane:  x / Del (kill-pane),  r (respawn-pane)",
        "  Help/Exit:  ? / [?] pill,  q / X / [X] pill / Esc",
        "",
        " [Click anywhere to close] ",
    ]
    out: List[str] = []
    for r in rows:
        out.append(truncate_ansi("  " + r, width, pad=True))
    while len(out) < height:
        out.append(" " * width)
    return [truncate_ansi(ln, width, pad=True) for ln in out[:height]]


_REMOTE_SWEEP_SCRIPT = r"""
_seen_real=""
for _s in default ~/.config/tmux/sockets/*; do
  _name="${_s##*/}"; [ "$_name" = "*" ] && continue
  if [ "$_name" = "default" ]; then _t="tmux"; else _t="tmux -S $_s"; fi
  # Skip dead socket files: a hung server would otherwise pin the
  # whole single-round-trip sweep until the Python-side timeout.
  $_t has-session 2>/dev/null || continue
  _rp=$($_t display-message -p '#{socket_path}' 2>/dev/null)
  if [ -n "$_rp" ]; then
    case " $_seen_real " in *" $_rp "*) continue;; esac
    _seen_real="$_seen_real $_rp"
  fi
  timeout 3s $_t list-panes -a -F "__SOCK__=${_name}|__FMT__" 2>/dev/null | while IFS= read -r _ln; do
    case "$_ln" in __SOCK__=*) ;;
      *) continue;;
    esac
    _meta="${_ln#__SOCK__=}"; _sk="${_meta%%|*}"; _rest="${_meta#*|}"
    _pid=$(printf '%s' "$_rest" | cut -d'|' -f9)
    printf '===PANE===%s|%s\n' "$_sk" "$_rest"
    if [ "$_name" = "default" ]; then _c="tmux"; else _c="tmux -S $_s"; fi
    timeout 3s $_c capture-pane -e -p -J -t "$_pid" -S -90 2>/dev/null
    printf '\n===ENDPANE===\n'
  done
done
"""


def _remote_sweep_script(sock: str) -> str:
    fmt = _PANE_FMT
    script = _REMOTE_SWEEP_SCRIPT.replace("__FMT__", fmt)
    if sock and sock != "*":
        script = ("_ONLY=%s\n" % sock) + script.replace(
            "for _s in default ~/.config/tmux/sockets/*;",
            'for _s in ${_ONLY:-default} ${_ONLY:+~/.config/tmux/sockets/${_ONLY}}; '
            '[ -e "$_s" ] || [ "$_s" = "default" ] || continue;')
    return script


def _parse_remote_sweep(node: str, sock: str, output: str,
                        session: str = "", window: str = "") -> tuple:
    """Parse one-shot remote sweep stdout into (rows, {(n,s,pid): lines})."""
    rows: List[Dict[str, Any]] = []
    tails: Dict[tuple, List[str]] = {}
    cur_key = None
    cur_meta = None
    cur_body: List[str] = []
    for ln in output.splitlines():
        if ln.startswith("===PANE==="):
            rest = ln[len("===PANE==="):]
            sk, _, meta = rest.partition("|")
            cur_key = (node, sk, "")
            cur_meta = meta
            cur_body = []
            continue
        if ln.strip() == "===ENDPANE===" and cur_meta is not None:
            parsed = _rows_from_panes_output(node, cur_key[1], cur_meta,
                                             session, window)
            if sock != "*" and cur_key[1] != sock:
                parsed = []
            for r in parsed:
                rows.append(r)
                tails[(node, r["socket"], r["pane_id"])] = _clean_tail(
                    "\n".join(cur_body))
            cur_key, cur_meta, cur_body = None, None, []
            continue
        if cur_meta is not None:
            cur_body.append(ln)
    return rows, tails


def _bg_sweep_remote(app, st: Dict[str, Any], node: str, sock: str,
                     sess: str, win: str) -> None:
    """One SSH round-trip: all sockets' panes + tails. Never blocks render.

    Serialized per host (non-blocking) with a 3s floor: fleet_all
    fans out one thread per node, but only one SSH channel per host
    is ever in flight — losers skip the tick instead of stacking
    onto the same ControlMaster.
    """
    _rkey = f"{node}/{sock}/{sess}/{win}"
    _gen = st.get("_gen", 0)
    def _release():
        with _MUX_LOCK:
            try:
                st.get("remote_busy_nodes", set()).discard(_rkey)
            except Exception:
                pass
            try:
                st["remote_busy"] = False
            except Exception:
                pass
    def _record_err(msg: str) -> None:
        now_e = time.monotonic()
        with _MUX_LOCK:
            errs = st.setdefault("_remote_errs", {})
            prev = errs.get(node) or {}
            cnt = int(prev.get("count", 0)) + 1
            backoff = min(30.0, 2.0 * (2 ** min(4, cnt - 1)))
            errs[node] = {
                "count": cnt,
                "err": msg,
                "ts": now_e,
                "backoff_until": now_e + backoff,
            }
    try:
        from magic.tree_navigator import get_remote_mod
    except Exception:
        try:
            from tree_navigator import get_remote_mod as _g
            get_remote_mod = _g
        except Exception:
            _release()
            return
    try:
        rmod = get_remote_mod()
        if rmod is None or not hasattr(rmod, "build_ssh_args"):
            _release()
            return
        # Per-host gate: at most one SSH sweep per host per 3s window.
        # Losers skip instead of stacking channels on the ControlMaster.
        try:
            if not rmod.host_sweep_gate(node):
                _release()
                return
            _gate_held = True
        except AttributeError:
            _gate_held = False
        except Exception:
            _release()
            return
        with _MUX_LOCK:
            epochs_before = dict(st.get("_cache_epochs") or {})
        try:
            script = _remote_sweep_script(sock)
            ssh_cmd = rmod.build_ssh_args(node, script, multiplex=True)
            proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=15)
        finally:
            if _gate_held:
                try:
                    rmod.host_sweep_release(node)
                except Exception:
                    pass
        if proc.returncode != 0 or not proc.stdout:
            _record_err(f"rc={proc.returncode}")
            return
        rows, tails = _parse_remote_sweep(node, sock, proc.stdout, sess, win)
        with _MUX_LOCK:
            if st.get("_gen", 0) != _gen:
                return
            st.setdefault("_remote_errs", {}).pop(node, None)
            _pane_filter = None
            try:
                _cur_scopes = resolve_mux_scopes(app)
                active_nodes = {n for (n, _s, _se, _w) in _cur_scopes}
                if node not in active_nodes:
                    return
                if not st.get("all_view", False):
                    _, _pane_filter = _resolve_selection_scopes(app)
            except Exception:
                _cur_scopes = []
            if _pane_filter is not None:
                rows = [r for r in rows if _row_matches_pane_filter(r, _pane_filter)]
            old_key = None
            old_rows = st.get("rows") or []
            old_idx = st.get("idx", 0)
            if 0 <= old_idx < len(old_rows):
                orow = old_rows[old_idx]
                old_key = (
                    orow.get("node") or "local",
                    orow.get("socket") or "default",
                    orow.get("pane_id") or "",
                )
            # Merge: replace only this node's rows, keep local + other
            # nodes' rows landed by parallel sweeps.
            merged = [r for r in old_rows
                      if (r.get("node", "local") or "local") != node]
            seen_r: set = set()
            for r in rows:
                rk = (r.get("node", ""), r.get("socket", ""),
                      r.get("session", ""), r.get("window_id", ""),
                      r.get("pane_id", ""))
                if rk not in seen_r:
                    seen_r.add(rk)
                    merged.append(r)
            # Apply the same stabilized rank sort as render_grid so remote
            # sweep landings never flip-flop card order against local ticks.
            rows = _sort_and_rank_mux_rows(app, merged, st=st, preserve_existing=True)
            st["rows"] = rows
            st["_last_sort_mode"] = str((getattr(app, "_col_sort", {}) or {}).get(1, "") or "")
            now_ts = time.monotonic()
            st["remote_built_at"] = now_ts
            st.setdefault("_remote_node_built_at", {})[node] = now_ts
            st["built_at"] = now_ts
            # Single-remote views have no local branch to stamp the key;
            # multi-scope keys are stamped by the local branch / first set.
            if _cur_scopes and all(n != "local" for (n, _s, _se, _w) in _cur_scopes):
                st["scope"] = _scope_key(_cur_scopes, _pane_filter)
                if len(_cur_scopes) == 1:
                    st["scope_sock"] = _cur_scopes[0][1]
            c = st.setdefault("cache", {})
            cur_epochs = st.get("_cache_epochs") or {}
            ccache = st.get("_card_cache")
            for k, v in tails.items():
                if int(cur_epochs.get(k, 0)) != int(epochs_before.get(k, 0)):
                    continue
                c[k] = (v, now_ts)
                if ccache:
                    for ck in list(ccache.keys()):
                        if ck[:3] == k:
                            ccache.pop(ck, None)
            if old_key and old_key[2]:
                match = next((i for i, r in enumerate(rows)
                              if (r.get("node") or "local",
                                  r.get("socket") or "default",
                                  r.get("pane_id") or "") == old_key), None)
                st["idx"] = match if match is not None else 0
            else:
                st["idx"] = min(st.get("idx", 0), max(0, len(rows) - 1))
        try:
            app.mark_dirty()
        except Exception:
            pass
    except Exception as exc:
        _record_err(str(exc) or type(exc).__name__)
    finally:
        _release()


def _all_fleet_scopes(app) -> List[Tuple[str, str, str, str]]:
    """Every known node as (node, '*', '', '') scopes."""
    out_all: List[Tuple[str, str, str, str]] = []
    seen_all: set = set()
    try:
        get_nodes = getattr(getattr(app, "state", None), "get_nodes", None)
        view_mode = getattr(app, "view_mode", 0)
        nodes = get_nodes(view_mode) if callable(get_nodes) else []
        for n in nodes or []:
            nid = n.get("id") or n.get("host") or ""
            if nid and nid not in seen_all:
                seen_all.add(nid)
                out_all.append((nid, "*", "", ""))
        if not out_all:
            for it in (app._get_col1_items() or []):
                if it.get("type") == "node":
                    d = it.get("data") if isinstance(it.get("data"), dict) else it
                    nid = d.get("id") or it.get("id") or ""
                    if nid and nid not in seen_all:
                        seen_all.add(nid)
                        out_all.append((nid, "*", "", ""))
    except Exception:
        pass
    out_all.sort(key=lambda sc: (0 if sc[0] == "local" else 1, sc[0].lower()))
    return out_all


def _expand_group_scopes(app, sel: Dict[str, Any]) -> List[Tuple[str, str, str, str]]:
    """Expand a net_group or fleet_all item into deduplicated node scopes."""
    out: List[Tuple[str, str, str, str]] = []
    for m in sel.get("members") or []:
        d = m.get("data") if isinstance(m.get("data"), dict) else m
        nid = d.get("id") or m.get("id") or m.get("host") or ""
        if nid:
            out.append((_node_id(nid), "*", "", ""))
    if not out and sel.get("type") == "fleet_all":
        out = _all_fleet_scopes(app)
    seen: set = set()
    uniq: List[Tuple[str, str, str, str]] = []
    for s in out:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


def _resolve_selection_scopes(
    app,
) -> Tuple[List[Tuple[str, str, str, str]], Optional[Tuple[set, set]]]:
    """Resolve app.selected_targets into (scopes, pane_filter).

    Returns ([], None) when no tmux-scoped items are selected.
    When specific panes are selected alongside or without broader
    scopes, `pane_filter` is (broad_scopes, pane_keys) so untagged
    sibling panes in the same window are excluded.
    """
    selected = getattr(app, "selected_targets", None)
    if not isinstance(selected, dict) or not selected:
        return [], None
    # Focused column's [x]-selection wins; ignore [x]-tags from the unfocused column.
    col1_focused = getattr(app, "active_col", 0) == 0
    allowed_types = ({"node", "socket", "net_group", "fleet_all"}
                     if col1_focused else {"session", "window", "pane"})
    scopes: List[Tuple[str, str, str, str]] = []
    seen_scopes: set = set()
    broad_scopes: set = set()
    pane_keys: set = set()
    for item in selected.values():
        if not isinstance(item, dict):
            continue
        t = item.get("type", "")
        sel_col = item.get("_select_col")
        if sel_col is not None:
            if (sel_col == 0) != col1_focused:
                continue
        elif t not in allowed_types:
            continue
        if t in ("net_group", "fleet_all"):
            for sc in _expand_group_scopes(app, item):
                broad_scopes.add(sc)
                if sc not in seen_scopes:
                    seen_scopes.add(sc)
                    scopes.append(sc)
        elif t == "pane":
            sc = _scope_from_item(item, allow_untyped_col1=False)
            if sc is not None:
                if sc not in seen_scopes:
                    seen_scopes.add(sc)
                    scopes.append(sc)
                pid = item.get("pane_id", "")
                if pid:
                    pane_keys.add((sc[0], sc[1], pid))
        else:
            sc = _scope_from_item(item, allow_untyped_col1=False)
            if sc is not None:
                broad_scopes.add(sc)
                if sc not in seen_scopes:
                    seen_scopes.add(sc)
                    scopes.append(sc)
    if not scopes:
        return [], None
    pane_filter = (broad_scopes, pane_keys) if pane_keys else None
    return scopes, pane_filter


def _row_matches_pane_filter(r: Dict[str, Any], pane_filter: Tuple[set, set]) -> bool:
    """True when row `r` is in selected panes or covered by a broad selected scope."""
    broad_scopes, pane_keys = pane_filter
    rn = _node_id(r.get("node", "local"))
    rs = r.get("socket", "default") or "default"
    rp = r.get("pane_id", "")
    if (rn, rs, rp) in pane_keys:
        return True
    rse = r.get("session", "")
    rw = r.get("window_id", "")
    for bn, bs, bse, bw in broad_scopes:
        if (bn == rn and (bs == "*" or bs == rs)
                and (not bse or bse == rse) and (not bw or bw == rw)):
            return True
    return False


def _scope_key(scopes: List[Tuple[str, str, str, str]],
               pane_filter: Optional[Tuple[set, set]] = None) -> str:
    base = "|".join(f"{n}/{s}/{se}/{w}" for (n, s, se, w) in scopes)
    if pane_filter is not None:
        pk = ",".join(sorted(f"{n}:{s}:{p}" for (n, s, p) in pane_filter[1]))
        return f"{base}#panes={pk}"
    return base


def resolve_mux_scopes(app) -> List[Tuple[str, str, str, str]]:
    """One scope per muxed node/target.

    When `all_view` is enabled, fans out to every known node. Otherwise,
    if `app.selected_targets` contains tmux-scoped items, uses those
    selected scopes; otherwise elects scope from the focused cursor
    column (Col 1 vs Col 2) via `resolve_scope()`.
    """
    st = _mux_state(app)
    if st.get("all_view", False):
        out_all = _all_fleet_scopes(app)
        if out_all:
            return out_all
    scope_mode = st.get("mux_scope_mode")
    if scope_mode in ("sessions", "windows", "panes", "agents") and not st.get("locked_scopes"):
        cur_sock = "default"
        cur_sess = ""
        cur_wid = ""
        try:
            tmux_env = os.environ.get("TMUX", "")
            if tmux_env:
                sock_path = tmux_env.split(",", 1)[0]
                if sock_path:
                    cur_sock = os.path.basename(sock_path) or "default"
                info = _run(cur_sock, ["display-message", "-p", "#{session_name}\t#{window_id}"]).strip()
                if "\t" in info:
                    cur_sess, cur_wid = info.split("\t", 1)
        except Exception:
            pass
        if scope_mode in ("sessions", "agents"):
            return [("local", cur_sock, "", "")]
        if scope_mode == "windows":
            return [("local", cur_sock, cur_sess, "")]
        if scope_mode == "panes":
            return [("local", cur_sock, cur_sess, cur_wid)]
    locked = st.get("locked_scopes")
    if locked:
        return locked
    sel_scopes, _ = _resolve_selection_scopes(app)
    if sel_scopes:
        return sel_scopes
    try:
        if getattr(app, "active_col", 0) == 0:
            c1 = app._get_col1_items() or []
            idx = min(max(0, getattr(app, "col1_idx", 0)), max(0, len(c1) - 1))
            sel = c1[idx] if c1 else None
            if sel and sel.get("type") in ("net_group", "fleet_all"):
                uniq = _expand_group_scopes(app, sel)
                if uniq:
                    return uniq
    except Exception:
        pass
    try:
        return [resolve_scope(app)]
    except Exception:
        return [("local", "default", "", "")]


def render_grid(app, width: int, height: int) -> List[str]:
    """ANSI-safe boxed-card compositor grid for the active scope.

    Reserves y == 1 (header pills) and y == height (mode keybar);
    records exact card hit rects for handle_mouse. Remote nodes sweep
    async (never blocks render); local tails batch-fetch in parallel.
    A net_group selection fans out to one scope per member node.
    """
    st = _mux_state(app)
    scopes = resolve_mux_scopes(app)
    pane_filter = (
        None if st.get("all_view", False)
        else (st["locked_pane_filter"] if "locked_pane_filter" in st
              else _resolve_selection_scopes(app)[1])
    )
    node, sock, sess, win = scopes[0]
    st["scope_sock"] = sock
    scope = _scope_key(scopes, pane_filter)
    if len(scopes) > 1:
        try:
            st["net_scope"] = scopes
        except Exception:
            pass
    else:
        st.pop("net_scope", None)
    now = time.monotonic()
    if st.get("transforms"):
        try:
            _retire_client_viewed_transforms(app, now)
        except Exception:
            pass
    # Scope change retires stale viewport transforms first: a resized
    # PTY must never stay pinned to an old card's dims.
    scope_changed = (scope != st.get("scope"))
    if scope_changed:
        st.pop("_card_cache", None)
        st.pop("_stable_order", None)
        st.pop("_stable_order_meta", None)
        st["_gen"] = st.get("_gen", 0) + 1
        st.pop("master_key", None)
        try:
            retire_transforms(app, silent=True, async_restore=True)
        except Exception:
            pass
        _sp = _get_scope_prefs().get(scope) or {}
        _saved_layout = _sp.get("layout")
        _saved_mk = _sp.get("master_key")
        if isinstance(_saved_mk, (list, tuple)) and len(_saved_mk) == 3 and _saved_mk[2]:
            st["master_key"] = (str(_saved_mk[0]), str(_saved_mk[1]), str(_saved_mk[2]))
        _restore_scope_workspace(st, scope)
        if _saved_layout in _MUX_LAYOUTS:
            st["layout"] = _saved_layout
        elif st.get("all_view") and len(scopes) > 1 and st.get("layout") == "tile":
            st["_single_layout"] = "tile"
            st["layout"] = "fleet"
        elif (not st.get("all_view") or len(scopes) == 1) and st.get("layout") == "fleet":
            st["layout"] = st.pop("_single_layout", "tile")
    remote_scopes = [(n, s, se, w) for (n, s, se, w) in scopes if n != "local"]
    local_scopes = [(n, s, se, w) for (n, s, se, w) in scopes if n == "local"]
    # Local and remote sweeps run on independent clocks so a local
    # refresh never suppresses (or wipes) in-flight remote rows.
    local_stale = (scope != st.get("scope")
                   or now - st.get("local_built_at", 0) > CACHE_TTL)
    if remote_scopes:
        # Async single-round-trip sweep per remote node; serve cache meanwhile.
        # Focused-priority throttling: during active passthrough, relax
        # non-focused remote nodes from CACHE_TTL (3.0s) to 8.0s.
        busy = st.setdefault("remote_busy_nodes", set())
        in_pass = bool(st.get("pass"))
        cur_node_hint = ""
        try:
            _c_rows = st.get("rows") or []
            _c_idx = st.get("idx", 0)
            if _c_rows and 0 <= _c_idx < len(_c_rows):
                cur_node_hint = _c_rows[_c_idx].get("node", "local") or "local"
        except Exception:
            pass
        for (rn, rs, rse, rw) in remote_scopes:
            node_ttl = (8.0 if (in_pass and cur_node_hint and rn != cur_node_hint)
                        else CACHE_TTL)
            with _MUX_LOCK:
                err_info = (st.get("_remote_errs") or {}).get(rn) or {}
                if float(err_info.get("backoff_until") or 0.0) > now:
                    continue
                node_built = float(
                    (st.get("_remote_node_built_at") or {}).get(rn)
                    or st.get("remote_built_at", 0)
                )
                remote_stale = (scope != st.get("scope") or (now - node_built) > node_ttl)
                if not remote_stale:
                    continue
                rkey = f"{rn}/{rs}/{rse}/{rw}"
                if rkey in busy:
                    continue
                busy.add(rkey)
            try:
                import threading as _th
                _th.Thread(target=_bg_sweep_remote,
                           args=(app, st, rn, rs, rse, rw),
                           daemon=True).start()
            except Exception:
                with _MUX_LOCK:
                    busy.discard(rkey)
    if local_scopes and local_stale:
        if not (now - st.get("local_built_at", 0) < DEBOUNCE_S and st.get("rows")) \
                and not st.get("busy"):
            st["busy"] = True
            try:
                _gone_map = st.get("_gone_panes") or {}
                if _gone_map:
                    _gone_map = {gk: gts for gk, gts in _gone_map.items()
                                 if now - gts < 4.0}
                    st["_gone_panes"] = _gone_map
                new_rows: List[Dict[str, Any]] = []
                _seen_local: set = set()
                _TLS.timed_out = False
                for (ln, ls, lse, lw) in local_scopes:
                    for r in _build_rows(ls, lse, lw, node=ln, app=app):
                        if pane_filter is not None and not _row_matches_pane_filter(r, pane_filter):
                            continue
                        if _is_own_local_pane(ln, r.get("socket", ls) or "default",
                                              r.get("pane_id", "")):
                            continue
                        _gk = (r.get("node", "local") or "local",
                               r.get("socket", ls) or "default",
                               r.get("pane_id", ""))
                        if _gk in _gone_map:
                            continue
                        rk = (r.get("node", ""), r.get("socket", ""),
                              r.get("session", ""), r.get("window_id", ""),
                              r.get("pane_id", ""))
                        if rk not in _seen_local:
                            _seen_local.add(rk)
                            new_rows.append(r)
                with _MUX_LOCK:
                    old_key = None
                    old_rows = st.get("rows") or []
                    old_idx = st.get("idx", 0)
                    if 0 <= old_idx < len(old_rows):
                        orow = old_rows[old_idx]
                        old_key = (
                            orow.get("node") or "local",
                            orow.get("socket") or "default",
                            orow.get("pane_id") or "",
                        )
                    init_pane = st.pop("initial_pane", None)
                    if getattr(_TLS, "timed_out", False) and not scope_changed and old_rows:
                        new_socks = {
                            (r.get("node", "local") or "local", r.get("socket", sock) or "default")
                            for r in new_rows
                        }
                        seen_lk = {(r.get("node"), r.get("socket"), r.get("pane_id")) for r in new_rows}
                        for r in old_rows:
                            rn = r.get("node", "local") or "local"
                            rs = r.get("socket", sock) or "default"
                            if rn == "local" and (rn, rs) not in new_socks:
                                if (r.get("node"), r.get("socket"), r.get("pane_id")) not in seen_lk:
                                    seen_lk.add((r.get("node"), r.get("socket"), r.get("pane_id")))
                                    new_rows.append(r)
                    # Keep remote rows landed by _bg_sweep_remote: a local
                    # refresh must never wipe the other half of the grid.
                    remote_nodes = {n for (n, _s, _se, _w) in remote_scopes}
                    if remote_nodes:
                        kept = [r for r in old_rows
                                if (r.get("node", "local") or "local") in remote_nodes
                                and (pane_filter is None or _row_matches_pane_filter(r, pane_filter))]
                        seen = {(r.get("node"), r.get("socket"), r.get("pane_id"))
                                for r in new_rows}
                        for r in kept:
                            if (r.get("node"), r.get("socket"), r.get("pane_id")) not in seen:
                                new_rows.append(r)
                    st["scope"] = scope
                    new_rows = _sort_and_rank_mux_rows(
                        app, new_rows, st=st, preserve_existing=not scope_changed
                    )
                    st["rows"] = new_rows
                    st["_last_sort_mode"] = str((getattr(app, "_col_sort", {}) or {}).get(1, "") or "")
                    st["local_built_at"] = now
                    st["built_at"] = now
                    if not scope_changed and old_rows and st.get("transforms"):
                        _new_keys = {(r.get("node", "local") or "local",
                                      r.get("socket", sock) or "default",
                                      r.get("pane_id", ""))
                                     for r in new_rows}
                        for _or in old_rows:
                            _ok = (_or.get("node", "local") or "local",
                                   _or.get("socket", sock) or "default",
                                   _or.get("pane_id", ""))
                            if _ok not in _new_keys and _or.get("window_id"):
                                retire_one_transform(
                                    app, _ok[0], _ok[1], _or.get("window_id", ""))
                    # Preserve selection across rebuilds when pane still
                    # exists — matched on (node, socket, pane_id) so %0
                    # on one machine never steals focus from another.
                    focus_key = old_key if (old_key and old_key[2]) else init_pane
                    if focus_key and focus_key[2]:
                        match = next((i for i, r in enumerate(new_rows)
                                      if (r.get("node") or "local",
                                          r.get("socket") or "default",
                                          r.get("pane_id") or "") == focus_key), None)
                        if match is None and old_key and old_key[2] and st.get("pass"):
                            st.pop("pass", None)
                            try:
                                app.set_status("Focused pane exited — Mux NORMAL")
                            except Exception:
                                pass
                        st["idx"] = match if match is not None else 0
                    else:
                        st["idx"] = min(st.get("idx", 0), max(0, len(new_rows) - 1))
            finally:
                st["busy"] = False
    with _MUX_LOCK:
        rows = list(st.get("rows", []))
        _cur_sort_mode = str((getattr(app, "_col_sort", {}) or {}).get(1, "") or "")
        _sort_changed = st.get("_last_sort_mode") != _cur_sort_mode
        if rows and (_sort_changed or any("rank" not in r for r in rows)):
            _pre_cur = rows[st["idx"]] if 0 <= st.get("idx", 0) < len(rows) else None
            _pre_k = (
                (_pre_cur.get("node") or "local", _pre_cur.get("socket") or "default", _pre_cur.get("pane_id") or "")
                if _pre_cur else None
            )
            if _sort_changed:
                st.pop("_stable_order", None)
                st.pop("_stable_order_meta", None)
            rows = _sort_and_rank_mux_rows(
                app, rows, st=st, preserve_existing=not _sort_changed
            )
            st["rows"] = rows
            st["_last_sort_mode"] = _cur_sort_mode
            if _pre_k and _pre_k[2]:
                _rm = next(
                    (i for i, r in enumerate(rows)
                     if (r.get("node") or "local", r.get("socket") or "default", r.get("pane_id") or "") == _pre_k),
                    None,
                )
                if _rm is not None:
                    st["idx"] = _rm
    idx = min(max(0, st.get("idx", 0)), max(0, len(rows) - 1))
    st["idx"] = idx
    cur = rows[idx] if rows and 0 <= idx < len(rows) else None
    all_rows = rows
    fq = (st.get("filter_query") or "").strip()
    if st.get("filter_active") and st.get("search_hide_nonmatch") and fq and rows:
        matched_set = st.get("search_matched_rows") or set()
        pinned = st.get("pinned_keys") or set()
        vis_rows = [
            r for i, r in enumerate(rows)
            if i in matched_set or _row_key(r) in pinned
        ]
        if vis_rows and cur not in vis_rows:
            cur = vis_rows[0]
            try:
                st["idx"] = all_rows.index(cur)
            except ValueError:
                pass
        rows = vis_rows
    elif ((fq and not st.get("filter_active")) or st.get("attention_only")) and rows:
        vis_rows = _visible_mux_rows(st, rows)
        if vis_rows and cur not in vis_rows:
            cur = vis_rows[0]
            try:
                st["idx"] = all_rows.index(cur)
            except ValueError:
                pass
        rows = vis_rows
    if scope_changed or st.pop("needs_prime", False):
        _prime_focused_card(st, cur, now)
    st["_rendered_tails"] = {}
    st["_last_vis_count"] = len(rows)
    layout = "max" if st.get("max_zoom") else st.get("layout", "tile")  # tile | center | fair | max | list
    if st.get("help_open"):
        return _render_help_overlay(width, height)
    try:
        _scopes = list(scopes)
    except Exception:
        _scopes = [(node, sock, sess, win)]
    if len(_scopes) > 1:
        _nodes = sorted({n for (n, _s, _se, _w) in _scopes})
        _hdr_node = "+".join((n.split()[0][:10]) for n in _nodes[:3])
        if len(_nodes) > 3:
            _hdr_node += f"+{len(_nodes) - 3}"
        # Never leak the first scope's session/window into a
        # multi-node header: the grid spans many sessions.
        node, sock, sess, win = _hdr_node, "*", "", ""
    lines = [_render_mux_header(app, st, node, sock, sess, rows, cur,
                                layout, width)]
    body_h = max(3, height - 2)  # reserve header (y=1) + keybar (y=height)
    if not rows or not cur:
        _empty_msg = (
            f"  \x1b[2m(no panes matching '/{fq}')\x1b[0m"
            if fq else "  \x1b[2m(no panes in scope)\x1b[0m"
        )
        lines.append(truncate_ansi(_empty_msg, width, pad=True))
        while len(lines) < height - 1:
            lines.append(" " * width)
        lines.append(_render_mux_keybar(app, st, cur, width))
        return truncate_ansi_batch(lines[:height], width, pad=True)

    def _resolve_master(c_row: Dict[str, Any], c_node: str, c_sock: str) -> Dict[str, Any]:
        mk = st.get("master_key")
        m_row = next(
            (r for r in rows
             if (r.get("node", "local") or "local",
                 r.get("socket", sock) or "default",
                 r.get("pane_id", "")) == mk),
            None,
        ) if mk else None
        if m_row is not None:
            return m_row
        exp_pid = c_row.get("master_pane_id") or ""
        if exp_pid:
            return next(
                (r for r in rows
                 if (r.get("node", "local") or "local") == c_node
                 and (r.get("socket", sock) or "default") == c_sock
                 and r.get("pane_id") == exp_pid),
                c_row,
            )
        return rows[0] if rows else c_row

    cur_node = cur.get("node", "local") or "local"
    cur_sock = cur.get("socket", sock) or "default"
    master_row = _resolve_master(cur, cur_node, cur_sock)
    try:
        _mnode = master_row.get("node", "local") or "local"
        _msock = master_row.get("socket", sock) or "default"
        master_key = (_mnode, _msock, master_row.get("pane_id", ""))
        if not fq:
            st["master_key"] = master_key
    except Exception:
        master_key = ("", "", "")
    mwfact = (
        int(st["mwfact_override"])
        if st.get("mwfact_override") is not None
        else (cur or {}).get("mwfact", 60)
    )

    # Parallel batch-fetch for all local rows not actively owned by RustMuxHub.
    _hub_owned = st.get("_rust_hub_panes") or {}
    local_jobs = [
        (r.get("socket", sock), r.get("pane_id", ""))
        for r in rows
        if (r.get("node", "local") or "local") == "local"
        and ("local", r.get("socket", sock) or "default", r.get("pane_id", "") or "") not in _hub_owned
    ]
    if local_jobs:
        gone_keys = _batch_capture_tails(
            "local", st, local_jobs, now,
            cur_pane_id=cur.get("pane_id", "") if cur else "",
        ) or []
        if gone_keys:
            gone_set = set(gone_keys)
            gm = st.setdefault("_gone_panes", {})
            cache_map = st.get("cache") or {}
            for gk in gone_set:
                gm[gk] = now
                cache_map.pop(gk, None)
            cur_key = (cur_node, cur_sock, cur.get("pane_id", ""))
            _exited_wins = {
                (r.get("node", "local") or "local",
                 r.get("socket", sock) or "default",
                 r.get("window_id", ""))
                for r in rows
                if (r.get("node", "local") or "local",
                    r.get("socket", sock) or "default",
                    r.get("pane_id", "")) in gone_set
                and r.get("window_id")
            }
            for _wn, _ws, _ww in _exited_wins:
                retire_one_transform(app, _wn, _ws, _ww)
            rows = [r for r in rows
                    if (r.get("node", "local") or "local",
                        r.get("socket", sock) or "default",
                        r.get("pane_id", "")) not in gone_set]
            st["rows"] = rows
            st["local_built_at"] = 0.0
            if cur_key in gone_set:
                if st.get("pass"):
                    st.pop("pass", None)
                    try:
                        app.set_status("Focused pane exited — Mux NORMAL")
                    except Exception:
                        pass
                st["idx"] = 0
            else:
                st["idx"] = next(
                    (i for i, r in enumerate(rows)
                     if (r.get("node", "local") or "local",
                         r.get("socket", sock) or "default",
                         r.get("pane_id", "")) == cur_key),
                    0,
                )
            cur = rows[st["idx"]] if rows else None
            st["_last_vis_count"] = len(rows)
            lines[0] = _render_mux_header(app, st, node, sock, sess, rows,
                                          cur, layout, width)
            if not rows or not cur:
                lines.append(truncate_ansi("  \x1b[2m(no panes in scope)\x1b[0m",
                                           width, pad=True))
                while len(lines) < height - 1:
                    lines.append(" " * width)
                lines.append(_render_mux_keybar(app, st, cur, width))
                return truncate_ansi_batch(lines[:height], width, pad=True)
            cur_node = cur.get("node", "local") or "local"
            cur_sock = cur.get("socket", sock) or "default"
            master_row = _resolve_master(cur, cur_node, cur_sock)
            _mnode = master_row.get("node", "local") or "local"
            _msock = master_row.get("socket", sock) or "default"
            master_key = (_mnode, _msock, master_row.get("pane_id", ""))
            mwfact = cur.get("mwfact", 60)

    # Hit-map: 1-based terminal coords; body starts at y == 2.
    hit: List[Tuple[int, int, int, int, int]] = []
    body_y0 = 2

    def _place(card: List[str], x0: int, y0: int, row_idx: int) -> None:
        x1 = x0 + max(1, get_visible_width(card[0]) if card else 14) - 1
        hit.append((x0, y0, x1, y0 + len(card) - 1, row_idx))
        lines.extend(card)

    def _row_index(r: Dict[str, Any]) -> int:
        try:
            return all_rows.index(r)
        except ValueError:
            return st.get("idx", 0)

    def _interleave_by_node(seq: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Round-robin interleave rows across nodes so every host appears on page 1."""
        if not st.get("net_scope") or len(seq) <= 1:
            return seq
        by_n: Dict[str, List[Dict[str, Any]]] = {}
        for item in seq:
            by_n.setdefault(item.get("node", "local") or "local", []).append(item)
        if len(by_n) <= 1:
            return seq
        out_i: List[Dict[str, Any]] = []
        buckets = list(by_n.values())
        max_len = max(len(b) for b in buckets)
        for bi in range(max_len):
            for b in buckets:
                if bi < len(b):
                    out_i.append(b[bi])
        return out_i

    def _compose_placements(
        placements: List[Tuple[Dict[str, Any], int, int, int, int, bool, int]],
        page_idx: int,
        total_pages: int,
    ) -> None:
        st["page_idx"] = page_idx
        st["total_pages"] = total_pages
        st["_vis_card_rows"] = [p[0] for p in placements]
        row_segs: List[List[Tuple[int, int, str]]] = [[] for _ in range(body_h)]
        use_compact = bool(st.get("compact_mode")) and render_compact_card_lines is not None
        for r, x0, y0, cw, ch, is_m, cnum in placements:
            if use_compact:
                rk = _row_key(r)
                tail = _pane_tail_lines(
                    r.get("socket", sock), st, r["pane_id"],
                    max(1, ch - 2), now, node=r.get("node", "local"),
                )
                badge_txt = (
                    "LIVE" if (r is cur and st.get("pass"))
                    else ("DEAD" if r.get("dead")
                          else ("WAIT" if (st.get("_card_states") or {}).get(rk) == "WAIT" else ""))
                )
                card = render_compact_card_lines(
                    r, cw, ch, focused=(r is cur), is_master=is_m,
                    badge_text=badge_txt, tail_lines=tail,
                    truncate_fn=truncate_ansi,
                )
            else:
                card = _render_card(
                    sock, st, r, cw, ch, now,
                    focused=(r is cur), is_master=is_m, card_num=cnum,
                )
            hit.append((x0, y0, x0 + cw - 1, y0 + ch - 1, _row_index(r)))
            for ci, cline in enumerate(card):
                ri = (y0 - body_y0) + ci
                if 0 <= ri < body_h:
                    row_segs[ri].append((x0 - 1, cw, cline))
        for ri in range(body_h):
            segs = sorted(row_segs[ri], key=lambda s: s[0])
            out_row = ""
            col_cur = 0
            for sx, sw, sline in segs:
                if sx > col_cur:
                    out_row += " " * (sx - col_cur)
                out_row += truncate_ansi(sline, sw, pad=True)
                col_cur = sx + sw
            if col_cur < width:
                out_row += " " * (width - col_cur)
            lines.append(out_row)

    if layout == "max" or len(rows) == 1:
        st["page_idx"] = 0
        st["total_pages"] = 1
        st["_vis_card_rows"] = [cur]
        fit_w = max(20, width)
        _place(_render_card(sock, st, cur, fit_w, body_h, now,
                            focused=True,
                            is_master=((cur.get("node", "local"),
                                        cur.get("socket", sock),
                                        cur.get("pane_id")) == master_key),
                            card_num=1),
               1, body_y0, _row_index(cur))
    elif layout == "columns" and compute_columns_layout is not None:
        pls, pi, tp = compute_columns_layout(
            rows, master_row, cur, width, body_h, body_y0,
            page_override=st.get("page_override"),
        )
        _compose_placements(pls, pi, tp)
    elif layout == "tile-top" and compute_tile_top_layout is not None:
        pls, pi, tp = compute_tile_top_layout(
            rows, master_row, cur, width, body_h, body_y0,
            mwfact=mwfact, nmaster=int(st.get("nmaster", 1) or 1),
            page_override=st.get("page_override"),
        )
        _compose_placements(pls, pi, tp)
    elif layout == "tile" and (
        int(st.get("nmaster", 1) or 1) > 1
        or st.get("page_override") is not None
        or st.get("compact_mode")
    ) and compute_tile_nmaster_layout is not None:
        pls, pi, tp = compute_tile_nmaster_layout(
            rows, master_row, cur, width, body_h, body_y0,
            mwfact=mwfact, nmaster=int(st.get("nmaster", 1) or 1),
            page_override=st.get("page_override"),
        )
        _compose_placements(pls, pi, tp)
    elif layout == "tile":
        # master left + stack right (up to 4 visible stack panes)
        stack_all = _interleave_by_node([r for r in rows if r is not master_row])
        if not stack_all:
            _place(_render_card(sock, st, master_row, width, body_h, now,
                                focused=True, is_master=True),
                   1, body_y0, _row_index(master_row))
        else:
            if cur in stack_all and len(stack_all) > 4:
                pos = stack_all.index(cur)
                start = max(0, min(pos - 1, len(stack_all) - 4))
                stack_vis = stack_all[start:start + 4]
            else:
                stack_vis = stack_all[:4]
            mw = max(24, min(width - 20, int(width * (mwfact / 100.0))))
            sw = max(16, width - mw - 1)
            m_card = _render_card(sock, st, master_row, mw, body_h, now,
                                  focused=(master_row is cur),
                                  is_master=True, card_num=1)
            sh = _split_heights(body_h, len(stack_vis), min_h=4)
            s_cards = [_render_card(sock, st, sr, sw, sh[i], now,
                                    focused=(sr is cur), card_num=i + 2)
                       for i, sr in enumerate(stack_vis)]
            right_col = _vstack(s_cards, sw, body_h)
            lines.extend(_hstack([m_card, right_col], [mw, sw], body_h, gap=" "))
            hit.append((1, body_y0, mw, body_y0 + body_h - 1,
                        _row_index(master_row)))
            sy = body_y0
            for i, sr in enumerate(stack_vis):
                hit.append((mw + 2, sy, mw + 1 + sw, sy + sh[i] - 1,
                            _row_index(sr)))
                sy += sh[i]
    elif layout == "center" and compute_center_layout is not None:
        pls, pi, tp = compute_center_layout(
            rows, master_row, cur, width, body_h, body_y0,
            mwfact=mwfact, page_override=st.get("page_override"),
        )
        _compose_placements(pls, pi, tp)
    elif layout == "center":
        stack_all = [r for r in rows if r is not master_row][:6]
        if len(stack_all) <= 1:
            lw = max(18, (width - 1) // 3)
            mw = max(24, width - lw - 1)
            cols, widths = [], []
            placed: List[Tuple[int, Dict[str, Any]]] = []
            x = 1
            if stack_all:
                cols.append(_render_card(sock, st, stack_all[0], lw, body_h,
                                         now, focused=(stack_all[0] is cur)))
                widths.append(lw)
                placed.append((x, stack_all[0]))
                x += lw + 1
            cols.append(_render_card(sock, st, master_row, mw, body_h, now,
                                     focused=(master_row is cur),
                                     is_master=True))
            widths.append(mw)
            placed.append((x, master_row))
            lines.extend(_hstack(cols, widths, body_h, gap=" "))
            for x0, r in placed:
                w = lw if r is not master_row else mw
                hit.append((x0, body_y0, x0 + w - 1, body_y0 + body_h - 1,
                            _row_index(r)))
        else:
            half = max(1, len(stack_all) // 2)
            left_s, right_s = stack_all[:half], stack_all[half:]
            mw = max(26, int(width * 0.46))
            side_w = max(16, (width - mw - 2) // 2)
            rw = max(16, width - mw - side_w - 2)
            lh = _split_heights(body_h, len(left_s), min_h=4)
            rh = _split_heights(body_h, len(right_s), min_h=4)
            l_col = _vstack([_render_card(sock, st, r, side_w, lh[i], now,
                                          focused=(r is cur), card_num=i + 1)
                             for i, r in enumerate(left_s)], side_w, body_h)
            m_col = _render_card(sock, st, master_row, mw, body_h, now,
                                 focused=(master_row is cur), is_master=True,
                                 card_num=len(left_s) + 1)
            r_col = _vstack([_render_card(sock, st, r, rw, rh[i], now,
                                          focused=(r is cur),
                                          card_num=len(left_s) + 2 + i)
                             for i, r in enumerate(right_s)], rw, body_h)
            lines.extend(_hstack([l_col, m_col, r_col],
                                 [side_w, mw, rw], body_h, gap=" "))
            x_left, x_mid = 1, side_w + 2
            x_right = x_mid + mw + 1
            sy = body_y0
            for i, r in enumerate(left_s):
                hit.append((x_left, sy, x_left + side_w - 1, sy + lh[i] - 1,
                            _row_index(r)))
                sy += lh[i]
            hit.append((x_mid, body_y0, x_mid + mw - 1, body_y0 + body_h - 1,
                        _row_index(master_row)))
            sy = body_y0
            for i, r in enumerate(right_s):
                hit.append((x_right, sy, x_right + rw - 1, sy + rh[i] - 1,
                            _row_index(r)))
                sy += rh[i]
    elif layout == "fleet":
        # Multi-node matrix: one vertical column per machine, stacked panes inside.
        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            by_node.setdefault(r.get("node", "local") or "local", []).append(r)
        node_names = list(by_node.keys())
        # Fit every node on screen simultaneously (min 20 cols/lane, min 3 rows/card)
        max_cols = max(1, min(len(node_names), width // 20))
        cur_n_idx = node_names.index(cur_node) if cur_node in node_names else 0
        n_start = max(0, min(cur_n_idx - max_cols // 2, len(node_names) - max_cols))
        vis_nodes = node_names[n_start:n_start + max_cols]
        per_col_cap = max(1, body_h // 3)
        focus_node = (master_row.get("node", "local") or "local") if master_row in rows else cur_node
        focus_col_idx = vis_nodes.index(focus_node) if focus_node in vis_nodes else None
        avail_w = max(18 * len(vis_nodes), width - (len(vis_nodes) - 1))
        col_widths = _split_weighted_sizes(avail_w, len(vis_nodes), focus_col_idx, 18, focus_ratio=0.56)
        cols_blk: List[List[str]] = []
        x = 1
        for ci, nn in enumerate(vis_nodes):
            cw = col_widths[ci]
            n_rows = by_node[nn]
            if cur in n_rows and len(n_rows) > per_col_cap:
                p_pos = n_rows.index(cur)
                p_start = max(0, min(p_pos - per_col_cap // 2, len(n_rows) - per_col_cap))
                n_vis = n_rows[p_start:p_start + per_col_cap]
            else:
                n_vis = n_rows[:per_col_cap]
            focus_in_col = master_row if master_row in n_vis else (cur if cur in n_vis else None)
            f_pi = n_vis.index(focus_in_col) if focus_in_col is not None else None
            ch_list = _split_weighted_sizes(body_h, len(n_vis), f_pi, 3, focus_ratio=0.52)
            cards_c = [_render_card(sock, st, pr, cw, ch_list[pi], now,
                                    focused=(pr is cur),
                                    is_master=(pr is master_row or (master_row not in n_vis and pi == 0)))
                       for pi, pr in enumerate(n_vis)]
            cols_blk.append(_vstack(cards_c, cw, body_h))
            sy = body_y0
            for pi, pr in enumerate(n_vis):
                hit.append((x, sy, x + cw - 1, sy + ch_list[pi] - 1,
                            _row_index(pr)))
                sy += ch_list[pi]
            x += cw + 1
        lines.extend(_hstack(cols_blk, col_widths, body_h, gap=" "))
    elif layout == "fair":
        ordered = _interleave_by_node(rows)
        max_c = max(2, min(4, width // 38))
        max_r = max(2, min(4, body_h // 7))
        fair_cap = max(6, min(16, max_c * max_r))
        if len(ordered) > fair_cap:
            c_pos = ordered.index(cur) if cur in ordered else 0
            f_start = max(0, min(c_pos - fair_cap // 2, len(ordered) - fair_cap))
            vis = list(ordered[f_start:f_start + fair_cap])
        else:
            vis = list(ordered)
        ncol = max(1, min(max_c, math.ceil(math.sqrt(len(vis)))))
        nrow = math.ceil(len(vis) / ncol)
        focus_card = master_row if master_row in vis else (cur if cur in vis else None)
        f_idx = vis.index(focus_card) if focus_card is not None else None
        f_ri = (f_idx // ncol) if f_idx is not None else None
        f_ci = (f_idx % ncol) if f_idx is not None else None
        row_heights = _split_weighted_sizes(body_h, nrow, f_ri, 4, focus_ratio=0.52)
        grid_rows: List[str] = []
        sy = body_y0
        for ri in range(nrow):
            rh = row_heights[ri]
            slice_panes = vis[ri * ncol:(ri + 1) * ncol]
            row_cards: List[List[str]] = []
            n_in_row = len(slice_panes)
            avail_rw = max(18 * n_in_row, width - (n_in_row - 1))
            row_f_ci = f_ci if (ri == f_ri and f_ci is not None and f_ci < n_in_row) else None
            row_widths = _split_weighted_sizes(avail_rw, n_in_row, row_f_ci, 18, focus_ratio=0.50)
            x = 1
            for ci, pr in enumerate(slice_panes):
                cw = row_widths[ci]
                row_cards.append(_render_card(
                    sock, st, pr, cw, rh, now, focused=(pr is cur),
                    is_master=((pr.get("node", "local"),
                                pr.get("socket", sock),
                                pr.get("pane_id")) == master_key)))
                hit.append((x, sy, x + cw - 1, sy + rh - 1,
                            _row_index(pr)))
                x += cw + 1
            grid_rows.extend(_hstack(row_cards, row_widths, rh, gap=" "))
            sy += rh
        lines.extend(grid_rows[:body_h])
    else:  # list: stacked horizontal cards with live previews
        vis_cnt = min(len(rows), max(2, body_h // 6))
        start = max(0, min(idx - vis_cnt // 2, len(rows) - vis_cnt))
        vis = rows[start:start + vis_cnt]
        focus_card = master_row if master_row in vis else (cur if cur in vis else None)
        f_li = vis.index(focus_card) if focus_card is not None else None
        rh_list = _split_weighted_sizes(body_h, len(vis), f_li, 4, focus_ratio=0.52)
        sy = body_y0
        for i, pr in enumerate(vis):
            card = _render_card(sock, st, pr, width, rh_list[i], now,
                                focused=(pr is cur),
                                is_master=((pr.get("node", "local"),
                                            pr.get("socket", sock),
                                            pr.get("pane_id")) == master_key),
                                card_num=i + 1)
            _place(card, 1, sy, _row_index(pr))
            sy += rh_list[i]
    st["hit_rects"] = hit
    st["quick_jump"] = [h[4] for h in hit[:9]]
    st["_last_vis_count"] = len(hit)
    # Re-patch header line if overflow changed the layout slicing.
    if len(rows) > len(hit):
        lines[0] = _render_mux_header(app, st, node, sock, sess, rows, cur,
                                      layout, width)
    # De-dupe guard: if two visible cards painted byte-identical
    # non-empty tails, evict the non-focused entry so the next pass
    # refreshes it instead of showing a frozen clone.
    try:
        rtails = st.get("_rendered_tails") or {}
        seen_sigs: Dict[tuple, tuple] = {}
        cur_k = ((cur.get("node", "local") or "local",
                  cur.get("socket", sock) or "default",
                  cur.get("pane_id", "")) if cur else None)
        for rk, sig in rtails.items():
            if len(sig) < 2:
                continue
            if sig in seen_sigs:
                other_k = seen_sigs[sig]
                victim = rk if rk != cur_k else other_k
                if victim and victim != cur_k:
                    (st.get("cache") or {}).pop(victim, None)
            else:
                seen_sigs[sig] = rk
    except Exception:
        pass
    _compute_weighted_dims(st, rows, hit, cur, width, body_h)
    _sync_visible_subscriptions(app, st, rows, hit, sock)
    # Max-view entry fit: geometry is stamped now, so a 1:1 fit lands exact.
    if st.pop("_pending_max_fit", False):
        try:
            _m_at = float(st.pop("_pending_max_fit_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            _m_at = 0.0
        if (now - _m_at) >= 0.1:
            try:
                _apply_single_viewport(app, st, cur)
            except Exception:
                pass
    # Re-fit active transforms when terminal resize (SIGWINCH) alters card dims.
    if st.get("transforms") and cur:
        _ck_t = _transform_key(cur.get("node", "local"), cur.get("socket", sock), cur.get("window_id", ""))
        _tinfo = (st.get("transforms") or {}).get(_ck_t)
        if _tinfo and isinstance(cur.get("vis_w"), int) and isinstance(cur.get("vis_h"), int):
            if (_tinfo.get("w"), _tinfo.get("h")) != (cur["vis_w"], cur["vis_h"]):
                st["pending_auto_transform"] = True
                st.setdefault("auto_transform_at", now)
    # Auto-transform follow-through (150ms debounce after view change).
    if st.get("pending_auto_transform") and (st.get("auto_transform") or st.get("transforms")):
        try:
            last_v = float(st.get("auto_transform_at", 0.0))
        except (TypeError, ValueError):
            last_v = 0.0
        if (now - last_v) >= 0.15:
            st["pending_auto_transform"] = False
            try:
                apply_viewport_transforms(app)
            except Exception:
                pass
    # keybar last: pad body so y == height holds the mode keybar.
    while len(lines) < height - 1:
        lines.append(" " * width)
    lines.append(_render_mux_keybar(app, st, cur, width))
    while len(lines) < height:
        lines.append(" " * width)
    if int(st.get("total_pages", 1) or 1) > 1:
        lines[0] = _render_mux_header(app, st, node, sock, sess, rows, cur, layout, width)
    if is_menu_open is not None and render_menu_overlay is not None and is_menu_open(st):
        lines = render_menu_overlay(lines, st, width, height)
    return truncate_ansi_batch(lines[:height], width, pad=True)


def render(app, width: int, height: int) -> List[str]:
    """Col3 fallback: delegate to full-grid renderer."""
    return render_grid(app, width, height)


def invalidate(app, sock: str, window_id: str = "") -> None:
    try:
        st = _mux_state(app)
        cache = st.get("cache", {})
        if not window_id:
            for k in [k for k in cache if k[0] == sock]:
                cache.pop(k, None)
        else:
            win_pids = {
                r.get("pane_id")
                for r in (st.get("rows") or [])
                if r.get("window_id") == window_id
            }
            for pid in win_pids:
                cache.pop((sock, pid), None)
        st["built_at"] = 0.0
    except Exception:
        pass


def mux_cmd(app, *args: str, _cur: Dict[str, Any] | None = None) -> str:
    """Run awesomemux.py against the row's socket; invalidate.

    Remote rows run awesomemux.py on the far end over multiplexed SSH
    with TMUX_SOCKET_PATH pointed at the row's socket.
    """
    st = _mux_state(app)
    if _cur is None:
        _, _, _c = _cur_pane(app)
        _cur = _c
    node, sock = _row_target(app, _cur)
    if node != "local":
        try:
            from magic.tree_navigator import get_remote_mod
        except Exception:
            try:
                from tree_navigator import get_remote_mod as _g
                get_remote_mod = _g
            except Exception:
                return ""
        try:
            rmod = get_remote_mod()
            if rmod is None or not hasattr(rmod, "build_ssh_args"):
                return ""
            sock_path = ("~/.config/tmux/sockets/%s" % sock
                         if sock != "default" else "")
            remote_cmd = ("TMUX_SOCKET_PATH=%s python3 ~/.config/tmux/scripts/awesomemux.py %s"
                          % (sock_path or "$TMUX_SOCKET_PATH",
                             " ".join(args)))
            ssh_cmd = rmod.build_ssh_args(node, remote_cmd, multiplex=True)
            proc = subprocess.run(ssh_cmd, capture_output=True, text=True,
                                  timeout=15)
            st["built_at"] = 0.0
            return (proc.stdout or "") + (proc.stderr or "")
        except Exception as e:
            return f"mux error: {e}"
        finally:
            try:
                app.mark_dirty()
            except Exception:
                pass
    st["busy"] = True
    try:
        env = dict(os.environ)
        p = os.path.expanduser(f"~/.config/tmux/sockets/{sock}")
        if os.path.exists(p):
            env["TMUX_SOCKET_PATH"] = p
        else:
            # Resolve -L/default socket path so awesomemux (which
            # only honors TMUX_SOCKET_PATH) hits the scoped server.
            try:
                q = subprocess.run(_base_cmd(sock) + ["display-message", "-p",
                                   "#{socket_path}"],
                                   capture_output=True, text=True, timeout=5)
                sp = (q.stdout or "").strip()
                if sp:
                    env["TMUX_SOCKET_PATH"] = sp
            except Exception:
                pass
        proc = subprocess.run(["python3", MUX_SCRIPT, *args], capture_output=True,
                              text=True, timeout=10, env=env)
        invalidate(app, sock, "")
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception as e:
        return f"mux error: {e}"
    finally:
        st["busy"] = False
        try:
            app.mark_dirty()
        except Exception:
            pass


def _is_relayed_node(app, node: str) -> bool:
    """Return True if discovery metadata marks `node` as relayed / non-direct."""
    if not node or node == "local":
        return False
    try:
        get_nodes = getattr(getattr(app, "state", None), "get_nodes", None)
        view_mode = getattr(app, "view_mode", 0)
        for n in (get_nodes(view_mode) if callable(get_nodes) else []) or []:
            if (n.get("id") == node or n.get("host") == node):
                if n.get("relay"):
                    return True
                if n.get("direct") is False:
                    return True
                return False
    except Exception:
        pass
    return False


def _schedule_single_pane_prime(app, st: Dict[str, Any], node: str, sock: str,
                                pane_id: str, delay_s: float) -> None:
    """Trailing debounce timer for remote single-pane capture during typing."""
    if not node or node == "local" or not pane_id:
        return
    prev_timer = st.get("_prime_timer")
    if prev_timer is not None:
        try:
            prev_timer.cancel()
        except Exception:
            pass
    t = threading.Timer(delay_s, _bg_prime_single_pane,
                        args=(app, st, node, sock, pane_id))
    t.daemon = True
    st["_prime_timer"] = t
    t.start()


def _bg_prime_single_pane(app, st: Dict[str, Any], node: str, sock: str,
                          pane_id: str) -> None:
    """Fast single-pane tail refresh for interactive passthrough (no full sweep)."""
    if not node or node == "local" or not pane_id:
        return
    busy = st.setdefault("_pane_prime_busy", set())
    pkey = (node, sock, pane_id)
    if pkey in busy:
        return
    busy.add(pkey)
    try:
        row_stub = {"node": node, "socket": sock, "pane_id": pane_id}
        _prime_focused_card(st, row_stub, time.monotonic())
        try:
            app.mark_dirty()
        except Exception:
            pass
    finally:
        busy.discard(pkey)


_MUX_PASS_KEY_MAP: Dict[str, List[str]] = {
    "\r": ["Enter"],
    "\n": ["Enter"],
    "\t": ["Tab"],
    "\x7f": ["BSpace"],
    "\x08": ["BSpace"],
    "\x1b[A": ["Up"],
    "\x1bOA": ["Up"],
    "\x1b[B": ["Down"],
    "\x1bOB": ["Down"],
    "\x1b[C": ["Right"],
    "\x1bOC": ["Right"],
    "\x1b[D": ["Left"],
    "\x1bOD": ["Left"],
    "\x1b[5~": ["PPage"],
    "\x1b[6~": ["NPage"],
    "\x1b[H": ["Home"],
    "\x1b[F": ["End"],
    "\x1b[1~": ["Home"],
    "\x1b[4~": ["End"],
    "\x1b[3~": ["DC"],
    "\x1b[2~": ["IC"],
    "\x01": ["C-a"],
    "\x02": ["C-b"],
    "\x03": ["C-c"],
    "\x04": ["C-d"],
    "\x05": ["C-e"],
    "\x06": ["C-f"],
    "\x0b": ["C-k"],
    "\x0c": ["C-l"],
    "\x0e": ["C-n"],
    "\x0f": ["C-o"],
    "\x10": ["C-p"],
    "\x12": ["C-r"],
    "\x14": ["C-t"],
    "\x15": ["C-u"],
    "\x16": ["C-v"],
    "\x17": ["C-w"],
    "\x18": ["C-x"],
    "\x19": ["C-y"],
    "\x1a": ["C-z"],
    "Escape": ["Escape"],
}


def _mux_mark_local_pt_refresh(app, st: Dict[str, Any], cur: Dict[str, Any],
                               node: str, sock: str,
                               snap_scroll: bool = True) -> None:
    """Snap to live tail, drop cached frame, and arm 15ms recheck after local passthrough key."""
    if snap_scroll and int(st.get("scroll_offset", 0) or 0) > 0:
        st["scroll_offset"] = 0
        st.pop("_scroll_cache", None)
    (st.get("cache") or {}).pop((node, sock, cur["pane_id"]), None)
    if hasattr(app, "_pt_recheck_at"):
        app._pt_recheck_at = time.monotonic() + 0.015
    try:
        app.mark_dirty()
    except Exception:
        pass


def invalidate_focused_cache(app) -> None:
    """Drop the focused mux pane's cached frame (used by main loop _pt_recheck_at)."""
    st, _, cur = _cur_pane(app)
    if not st.get("on") or not cur:
        return
    node, sock = _row_target(app, cur)
    (st.get("cache") or {}).pop((node, sock, cur["pane_id"]), None)


def _flush_mux_passthrough(app, st, cur) -> None:
    """Enqueue the buffered literal batch and trigger a single-pane tail refresh."""
    ft = st.pop("_pt_flush_timer", None)
    if ft is not None:
        try:
            ft.cancel()
        except Exception:
            pass
    buf = st.get("pt_buf") or []
    st["pt_buf"] = []
    if not buf or not cur:
        return
    _mux_send(app, cur["pane_id"], ("literal", "".join(buf)), cur=cur)
    try:
        node, sock = _row_target(app, cur)
        # Keep existing cached frame visible (no black flash) while refreshing
        # only this single pane over SSH instead of sweeping all 57 panes.
        if node != "local":
            if (node, sock, cur["pane_id"]) not in (st.get("_vis_subs") or {}):
                debounce_s = 0.35 if _is_relayed_node(app, node) else 0.08
                _schedule_single_pane_prime(app, st, node, sock,
                                            cur["pane_id"], debounce_s)
        else:
            st.get("cache", {}).pop((node, sock, cur["pane_id"]), None)
            if hasattr(app, "_pt_recheck_at"):
                app._pt_recheck_at = time.monotonic() + 0.015
    except Exception:
        pass
    try:
        app.mark_dirty()
    except Exception:
        pass


def _cur_pane(app):
    st = _mux_state(app)
    rows = st.get("rows", [])
    idx = st.get("idx", 0)
    cur = rows[idx] if rows and 0 <= idx < len(rows) else None
    return st, rows, cur


def _on_focus_changed(app) -> bool:
    """Shift the active PTY transform to the newly focused card.

    No-op when transforms are retired and auto is off (zero overhead).
    In FOCUS mode, windows that are no longer focused are retired
    (`-u`) so exactly one window holds `manual` + `resize-window`;
    in ALL mode, windows that left the visible set are retired.
    Either way the newly focused card is re-applied immediately and
    repainted at its new geometry on the very next frame.
    """
    st = _mux_state(app)
    st["scroll_offset"] = 0
    st.pop("_scroll_cache", None)
    st.pop("_scroll_max_zero", None)
    if not st.get("transforms") and not st.get("auto_transform"):
        return False
    try:
        _, _, cur = _cur_pane(app)
        rows = st.get("rows", []) or []
        vis_keys = {((r.get("node", "local") or "local"),
                     (r.get("socket", "default") or "default"),
                     r.get("pane_id", ""))
                    for r in rows if isinstance(r.get("vis_w"), int)}
        focus_key = (None, None, None)
        if cur:
            focus_key = _transform_key(
                cur.get("node", "local") or "local",
                cur.get("socket", "default") or "default",
                cur.get("window_id", "") or "")
        for (node, sock, wid) in list((st.get("transforms") or {}).keys()):
            if not wid:
                continue
            tk = _transform_key(node, sock, wid)
            # Full 3-tuple match: same @wid on another node/socket is
            # a different window and must never satisfy these checks.
            pids = {r.get("pane_id") for r in rows
                    if _transform_key(r.get("node", "local") or "local",
                                      r.get("socket", "default") or "default",
                                      r.get("window_id", "") or "") == tk}
            gone = not (pids and any(
                ((r.get("node", "local") or "local"),
                 (r.get("socket", "default") or "default"),
                 r.get("pane_id", "")) in vis_keys
                for r in rows
                if _transform_key(r.get("node", "local") or "local",
                                  r.get("socket", "default") or "default",
                                  r.get("window_id", "") or "") == tk))
            unfocused = bool(st.get("focus_weighted")) and tk != focus_key
            if gone or unfocused:
                try:
                    retire_one_transform(app, node, sock, wid)
                except Exception:
                    pass
        if st.get("focus_weighted"):
            _apply_single_viewport(app, st, cur)
        else:
            apply_viewport_transforms(app)
        try:
            if cur:
                node = cur.get("node", "local") or "local"
                sock = cur.get("socket", "default") or "default"
                st.setdefault("cache", {}).pop(
                    (node, sock, cur.get("pane_id", "")), None)
            app.mark_dirty()
        except Exception:
            pass
        return True
    except Exception:
        return False


def _apply_single_viewport(app, st: Dict[str, Any],
                           cur: Dict[str, Any] | None) -> int:
    """Apply the transform for exactly one (focused) row's window."""
    if not cur or not isinstance(cur.get("vis_w"), int):
        return 0
    node = cur.get("node", "local") or "local"
    sock = cur.get("socket", "default") or "default"
    keep = [r for r in (st.get("rows", []) or [])
            if r.get("window_id") == cur.get("window_id")
            and r.get("node", "local") == node
            and r.get("socket", "default") == sock
            and isinstance(r.get("vis_w"), int)]
    if not keep:
        return 0
    saved = st.get("rows", [])
    try:
        st["rows"] = keep
        return apply_viewport_transforms(app)
    finally:
        st["rows"] = saved


def _filter_mux_rows(rows: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    """Filter mux pane rows by fuzzy match (preserving stable row order)."""
    q = (query or "").strip()
    if not q or not rows:
        return rows
    try:
        from magic.trix_columns import fuzzy_score
    except Exception:
        fuzzy_score = None
    out: List[Dict[str, Any]] = []
    ql = q.lower()
    for r in rows:
        hay = (
            f"{r.get('node', '')} {r.get('socket', '')} {r.get('session', '')} "
            f"{r.get('wname', '')} {r.get('pane_id', '')} "
            f"{r.get('title', '')} {r.get('command', '')}"
        )
        if fuzzy_score is not None:
            if fuzzy_score(q, hay) is not None:
                out.append(r)
        elif ql in hay.lower():
            out.append(r)
    return out


def _row_key(r: Dict[str, Any]) -> Tuple[str, str, str]:
    return (
        r.get("node", "local") or "local",
        r.get("socket", "default") or "default",
        r.get("pane_id", "") or "",
    )


def _visible_mux_rows(st: Dict[str, Any], rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return visible rows after applying '/' filter and '!' attention-only mode.

    Pinned cards always stay visible under both '/' and '!' filters, and
    original row order is preserved.
    """
    if not rows:
        return rows
    fq = (st.get("filter_query") or "").strip()
    attn = bool(st.get("attention_only"))
    if not fq and not attn:
        return rows
    pinned = st.get("pinned_keys") or set()
    unread = st.get("_unread_keys") or set()
    states = st.get("_card_states") or {}
    matched = set(id(r) for r in _filter_mux_rows(rows, fq)) if fq else None
    out: List[Dict[str, Any]] = []
    for r in rows:
        rk = _row_key(r)
        is_pin = rk in pinned
        if matched is not None and not is_pin and id(r) not in matched:
            continue
        if attn and not is_pin:
            if not r.get("dead") and rk not in unread and states.get(rk) not in ("WAIT", "ERR"):
                continue
        out.append(r)
    if attn and out and sort_attention_rows is not None:
        out = sort_attention_rows(out, states, unread, pinned)
    return out


def _step(app, d: int) -> bool:
    st, rows, cur = _cur_pane(app)
    vis = _visible_mux_rows(st, rows)
    if not vis:
        return True
    old = st.get("idx", 0)
    if vis is rows:
        n = len(rows)
        st["idx"] = max(0, min(n - 1, old + d))
    else:
        try:
            pos = vis.index(cur) if cur in vis else 0
        except ValueError:
            pos = 0
        nxt = max(0, min(len(vis) - 1, pos + d))
        try:
            st["idx"] = rows.index(vis[nxt])
        except ValueError:
            pass
    if st.get("idx", 0) != old:
        try:
            _on_focus_changed(app)
        except Exception:
            pass
    try:
        app.mark_dirty()
    except Exception:
        pass
    return True


def _row_target(app, cur) -> tuple:
    """(node, sock) owning a pane row (machine-scope safe)."""
    return (cur.get("node", "local") if cur else "local",
            cur.get("socket", "default") if cur else "default")


def _tmux(app, *args: str, _cur: Dict[str, Any] | None = None) -> str:
    """Raw tmux against the row's socket (or the scoped socket)."""
    if _cur is not None:
        _, sock = _row_target(app, _cur)
    else:
        _, sock, _, _ = resolve_scope(app)
    node = (_cur.get("node", "local") if _cur else "local")
    if node != "local":
        return _run_remote(node, sock, list(args))
    return _run(sock, list(args))


def _run_remote(node: str, sock: str, args: List[str]) -> str:
    """One multiplexed SSH tmux call on a remote node. Returns stdout."""
    try:
        from magic.tree_navigator import get_remote_mod
    except Exception:
        try:
            from tree_navigator import get_remote_mod as _g
            get_remote_mod = _g
        except Exception:
            return ""
    try:
        rmod = get_remote_mod()
        if rmod is None or not hasattr(rmod, "build_ssh_args"):
            return ""
        # Escape bare ';' so the remote shell passes it to tmux as a
        # command separator instead of splitting the SSH command line, and
        # quote every other argument so format strings like '#{client_flags}|#{window_id}'
        # are never interpreted as shell pipes on the remote host.
        escaped_args = [r"\;" if a == ";" else shlex.quote(str(a)) for a in args]
        if sock and sock != "default":
            remote_cmd = "tmux -S ~/.config/tmux/sockets/%s %s" % (
                shlex.quote(str(sock)), " ".join(escaped_args))
        else:
            remote_cmd = "tmux %s" % " ".join(escaped_args)
        ssh_cmd = rmod.build_ssh_args(node, remote_cmd, multiplex=True)
        proc = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=10)
        return proc.stdout or ""
    except Exception:
        return ""


def _select_row_pane(app, cur) -> None:
    """Focus the highlighted row's pane+window on its owning socket."""
    node, sock = _row_target(app, cur)
    if node != "local":
        _run_remote(node, sock, ["select-pane", "-t", cur["pane_id"],
                                 ";", "select-window", "-t",
                                 cur["window_id"]])
        return
    subprocess.run(_base_cmd(sock) + ["select-pane", "-t", cur["pane_id"]],
                   capture_output=True, timeout=5)
    subprocess.run(_base_cmd(sock) + ["select-window", "-t", cur["window_id"]],
                   capture_output=True, timeout=5)


def _mux_search_prefs_path() -> str:
    return os.environ.get(
        "TRIX_SEARCH_PREFS_PATH",
        os.path.expanduser("~/.config/pixos/trix_search.json"),
    )


def _mux_load_search_prefs(st: Dict[str, Any]) -> None:
    try:
        p = _mux_search_prefs_path()
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                st["search_case"] = bool(data.get("case", False))
                st["search_regex"] = bool(data.get("regex", False))
                hist = data.get("history")
                if isinstance(hist, list):
                    st["search_history"] = [str(x) for x in hist[-25:] if x]
    except Exception:
        pass


def _mux_save_search_prefs(st: Dict[str, Any]) -> None:
    try:
        p = _mux_search_prefs_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        payload = {
            "case": bool(st.get("search_case", False)),
            "regex": bool(st.get("search_regex", False)),
            "history": list((st.get("search_history") or [])[-25:]),
        }
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass


def _mux_search_mod():
    """Lazy-load `cli/src/search` via the shared `load_search_module` helper."""
    try:
        import os as _os
        import sys as _sys

        _src = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        if _src not in _sys.path:
            _sys.path.insert(0, _src)
        from search import load_search_module

        mod = load_search_module()
        if mod is not None and hasattr(mod, "flows"):
            return mod
    except Exception:
        pass
    return None


def _mux_row_readback_lines(st: Dict[str, Any], r: Dict[str, Any]) -> List[str]:
    """Return cached/polled terminal readback lines for a mux pane row."""
    node = r.get("node", "local") or "local"
    sock = r.get("socket", "default") or "default"
    pid = r.get("pane_id", "") or ""
    key = (node, sock, pid)
    sc = (st.get("_scroll_cache") or {}).get(key)
    if sc and sc[0]:
        return list(sc[0])
    ce = (st.get("cache") or {}).get(key)
    if ce and ce[0]:
        return list(ce[0])
    rt = (st.get("_rendered_tails") or {}).get(key)
    if rt:
        return list(rt)
    if node == "local" and pid:
        try:
            lines = _capture_local_tail(node, sock, pid)
            if lines:
                st.setdefault("cache", {})[key] = (lines, time.monotonic())
                return list(lines)
        except Exception:
            pass
    return []


def _mux_apply_search_match(app, st: Dict[str, Any], match: Dict[str, Any]) -> None:
    """Focus the matched mux card and scroll to the matched readback line."""
    rows = st.get("rows") or []
    r_idx = match.get("row_idx", 0)
    if rows and 0 <= r_idx < len(rows):
        old_idx = st.get("idx", 0)
        st["idx"] = r_idx
        if old_idx != r_idx:
            try:
                _on_focus_changed(app)
            except Exception:
                pass
    line_idx = match.get("line_idx")
    total_lines = match.get("total_lines") or 0
    # Verify against live pane readback so scroll_offset lands on a confirmed line
    if rows and 0 <= r_idx < len(rows):
        fq = (st.get("filter_query") or "").strip()
        hl_terms = st.get("search_hl_terms") or ([fq] if fq else [])
        case_sens = bool(st.get("search_case"))
        is_regex = bool(st.get("search_regex"))
        live_rb = _mux_row_readback_lines(st, rows[r_idx])
        if live_rb and fq:
            def _line_ok(pln: str) -> bool:
                if is_regex:
                    try:
                        return bool(re.search(fq, pln, 0 if case_sens else re.IGNORECASE))
                    except re.error:
                        return False
                hay = pln if case_sens else pln.lower()
                return any((t if case_sens else t.lower()) in hay for t in hl_terms if t)
            confirmed_lines = [li for li, rl in enumerate(live_rb) if _line_ok(strip_ansi(str(rl)))]
            conf_set = st.setdefault("search_confirmed_rows", set())
            if confirmed_lines:
                conf_set.add(r_idx)
                if line_idx is None or line_idx not in confirmed_lines:
                    line_idx = confirmed_lines[0]
                total_lines = len(live_rb)
            else:
                conf_set.discard(r_idx)
    if line_idx is not None and total_lines > 0:
        # Place matched line near middle of a ~12-line card viewport
        dist_from_bottom = max(0, (total_lines - 1) - int(line_idx))
        st["scroll_offset"] = max(0, dist_from_bottom - 4)
    else:
        st["scroll_offset"] = 0


def _mux_get_rb_entry(st: Dict[str, Any], r: Dict[str, Any]) -> Dict[str, Any]:
    """Return cached (raw, plain, lower) readback lines for a mux row."""
    raw = _mux_row_readback_lines(st, r)
    n_raw = len(raw)
    tail_sig = raw[-1] if n_raw else ""
    rk = (r.get("node", "local") or "local",
          r.get("socket", "default") or "default",
          r.get("pane_id", ""))
    rb_cache = st.setdefault("_mux_search_rb_cache", {})
    ent = rb_cache.get(rk)
    if ent is not None and ent.get("n") == n_raw and ent.get("tail") == tail_sig:
        return ent
    plain = [strip_ansi(str(ln)) for ln in raw]
    built = {
        "n": n_raw,
        "tail": tail_sig,
        "raw": raw,
        "plain": plain,
        "lower": [p.lower() for p in plain],
    }
    rb_cache[rk] = built
    return built


def _mux_run_search(app, st: Dict[str, Any], query: str, jump: bool = True) -> None:
    """Search mux pane cards + terminal readback (scope-aware for FOCUSED vs NORMAL)."""
    st["filter_query"] = query
    st["search_matches"] = []
    st["search_match_idx"] = -1
    st["search_hl_terms"] = []
    st["search_matched_rows"] = set()
    st["search_confirmed_rows"] = set()
    q = (query or "").strip()
    if not q:
        st["_mux_search_prev"] = None
        return

    smod = _mux_search_mod()
    ast = None
    hl_terms = [q]
    if smod is not None:
        try:
            _dsl_q = q
            if not (_dsl_q.startswith("{") and _dsl_q.endswith("}")) and any(
                op in _dsl_q for op in (" AND ", " OR ", " NOT ")
            ):
                _dsl_q = "{" + _dsl_q + "}"
            ast = smod.flows.dsl.parse_bool_query(_dsl_q)
            extracted = smod.flows.dsl.extract_highlight_terms(ast)
            if extracted:
                hl_terms = extracted
        except Exception:
            ast = None
    st["search_hl_terms"] = hl_terms

    case_sens = bool(st.get("search_case"))
    is_regex = bool(st.get("search_regex"))
    _re_pat = None
    if is_regex:
        try:
            _re_pat = re.compile(q, 0 if case_sens else re.IGNORECASE)
        except re.error:
            _re_pat = None
    needle = q if case_sens else q.lower()
    _tier_score = smod.flows.ranking.tier_score if smod is not None else None
    _bool_match = smod.flows.dsl.match_bool_query if (ast is not None and smod is not None and not case_sens) else None

    def _match_and_score(text: str, boost: float = 0.0, lower_text: Optional[str] = None) -> Tuple[bool, float]:
        if is_regex:
            if _re_pat is None or not _re_pat.search(text):
                return False, 0.0
            ts = _tier_score(q, text) if _tier_score is not None else 0.0
            return True, ts + boost
        if _bool_match is not None:
            ok, bw = _bool_match(ast, text)
            if not ok:
                return False, 0.0
            ts = _tier_score(q, text) if _tier_score is not None else 0.0
            return True, ts + bw + boost
        hay = text if case_sens else (lower_text if lower_text is not None else text.lower())
        if needle in hay:
            ts = _tier_score(q, text) if _tier_score is not None else 0.0
            return True, ts + boost
        return False, 0.0

    rows = st.get("rows") or []
    matches: List[Dict[str, Any]] = []
    if st.get("focused_mode") and rows:
        cur_idx = min(max(0, st.get("idx", 0)), len(rows) - 1)
        ent = _mux_get_rb_entry(st, rows[cur_idx])
        plain_list = ent["plain"]
        lower_list = ent["lower"]
        for l_idx, plain_ln in enumerate(plain_list):
            ok, sc = _match_and_score(plain_ln, boost=0.0, lower_text=lower_list[l_idx])
            if ok:
                matches.append({
                    "row_idx": cur_idx,
                    "source": "readback",
                    "line_idx": l_idx,
                    "total_lines": len(plain_list),
                    "score": sc,
                })
    else:
        prev = st.get("_mux_search_prev")
        can_narrow = (
            isinstance(prev, dict)
            and not is_regex
            and _bool_match is None
            and prev.get("query")
            and q.startswith(prev["query"])
            and prev.get("case_sens") == case_sens
            and prev.get("n_rows") == len(rows)
            and not prev.get("focused_mode")
        )
        row_indices = [i for i in range(len(rows)) if i in prev.get("matched_rows", ())] if can_narrow else range(len(rows))
        for i in row_indices:
            r = rows[i]
            hay = (
                f"{r.get('node', '')} {r.get('socket', '')} {r.get('session', '')} "
                f"{r.get('wname', '')} {r.get('pane_id', '')} "
                f"{r.get('title', '')} {r.get('command', '')} {r.get('cmd', '')}"
            )
            ok_lbl, sc_lbl = _match_and_score(hay, boost=10.0)
            if ok_lbl:
                matches.append({
                    "row_idx": i,
                    "source": "label",
                    "line_idx": None,
                    "total_lines": 0,
                    "score": sc_lbl,
                })
            ent = _mux_get_rb_entry(st, r)
            plain_list = ent["plain"]
            lower_list = ent["lower"]
            for l_idx, plain_ln in enumerate(plain_list):
                ok_rb, sc_rb = _match_and_score(plain_ln, boost=0.0, lower_text=lower_list[l_idx])
                if ok_rb:
                    matches.append({
                        "row_idx": i,
                        "source": "readback",
                        "line_idx": l_idx,
                        "total_lines": len(plain_list),
                        "score": sc_rb,
                    })
        # Preserve card order when scores tie; otherwise best-first
        matches.sort(key=lambda m: (-m.get("score", 0.0), m.get("row_idx", 0), m.get("line_idx") or 0))

    st["search_matches"] = matches
    matched_set = {m["row_idx"] for m in matches}
    st["search_matched_rows"] = matched_set
    st["_mux_search_prev"] = {
        "query": q,
        "case_sens": case_sens,
        "n_rows": len(rows),
        "focused_mode": bool(st.get("focused_mode")),
        "matched_rows": matched_set,
    }
    row_counts: Dict[int, int] = {}
    for m in matches:
        ri = m["row_idx"]
        row_counts[ri] = row_counts.get(ri, 0) + 1
    st["search_row_counts"] = row_counts
    if matches and jump:
        st["search_match_idx"] = 0
        _mux_apply_search_match(app, st, matches[0])


def _mux_search_step(app, st: Dict[str, Any], delta: int) -> None:
    """Step forward (+1) or backward (-1) through mux search matches."""
    matches = st.get("search_matches") or []
    if not matches:
        return
    cur = int(st.get("search_match_idx", -1))
    n = len(matches)
    nxt = (0 if delta >= 0 else n - 1) if cur < 0 else (cur + delta) % n
    st["search_match_idx"] = nxt
    _mux_apply_search_match(app, st, matches[nxt])


def _mux_search_step_card(app, st: Dict[str, Any], delta: int) -> None:
    """Jump to next (+1) or previous (-1) distinct mux pane card match."""
    matches = st.get("search_matches") or []
    if not matches:
        return
    n = len(matches)
    pos = max(0, int(st.get("search_match_idx", 0)))
    cur_row = matches[pos].get("row_idx")
    step = 1 if delta >= 0 else -1
    for offset in range(1, n + 1):
        cand = (pos + step * offset) % n
        if matches[cand].get("row_idx") != cur_row:
            st["search_match_idx"] = cand
            _mux_apply_search_match(app, st, matches[cand])
            return
    _mux_search_step(app, st, delta)


def _adjust_mwfact(app, st: Dict[str, Any], cur: Optional[Dict[str, Any]], delta: int) -> None:
    cur_mw = (
        int(st["mwfact_override"])
        if st.get("mwfact_override") is not None
        else int((cur or {}).get("mwfact", 60) or 60)
    )
    new_mw = max(25, min(80, cur_mw + delta))
    st["mwfact_override"] = new_mw
    if cur is not None:
        cur["mwfact"] = new_mw
    wid = (cur or {}).get("window_id", "")
    if wid:
        mux_cmd(app, "set-mwfact", str(new_mw), wid, _cur=cur)
    try:
        app.set_status(f"Mux mwfact: {new_mw}%")
        app.mark_dirty()
    except Exception:
        pass


def _dispatch_menu_action(app, st: Dict[str, Any], action: Tuple[str, Any]) -> None:
    """Execute an action tuple returned by trix_mux_menus."""
    if not action or not isinstance(action, tuple):
        return
    kind, val = action[0], action[1] if len(action) > 1 else None
    rows = st.get("rows") or []
    cur = rows[st.get("idx", 0)] if (rows and 0 <= st.get("idx", 0) < len(rows)) else None
    wid = (cur or {}).get("window_id", "")
    if kind == "set_layout" and val in _MUX_LAYOUTS:
        st.pop("page_override", None)
        _set_mux_layout(app, st, val)
    elif kind == "toggle_compact":
        st["compact_mode"] = not st.get("compact_mode", False)
        app.set_status(f"Mux: Compact tiles {'ON' if st['compact_mode'] else 'OFF'}")
    elif kind == "toggle_scope":
        st["all_view"] = (val == "all") if val in ("all", "cur") else (not st.get("all_view", False))
        st["built_at"] = 0.0
        st["needs_prime"] = True
        app.set_status("Mux scope: ALL FLEET" if st["all_view"] else "Mux scope: CURSOR SCOPED")
    elif kind == "cycle_sort":
        if hasattr(app, "_cycle_col_sort"):
            app._cycle_col_sort(1)
            st["_last_sort_mode"] = None
    elif kind == "set_awm_layout" and val:
        mux_cmd(app, "set-layout", str(val), wid, _cur=cur) if wid else mux_cmd(app, "layout-all", _cur=cur)
        st["built_at"] = 0.0
        app.set_status(f"Mux AWM: {val}")
    elif kind == "set_mwfact" and val is not None:
        new_mw = max(25, min(80, int(val)))
        st["mwfact_override"] = new_mw
        if cur is not None:
            cur["mwfact"] = new_mw
        if wid:
            mux_cmd(app, "set-mwfact", str(new_mw), wid, _cur=cur)
        app.set_status(f"Mux mwfact: {new_mw}%")
    elif kind == "toggle_nmaster":
        st["nmaster"] = 2 if int(st.get("nmaster", 1) or 1) == 1 else 1
        if wid:
            mux_cmd(app, "nmaster", str(st["nmaster"]), wid, _cur=cur)
        app.set_status(f"Mux nmaster: {st['nmaster']}")
    elif kind == "toggle_lock_master":
        st["lock_master"] = not st.get("lock_master", False)
        app.set_status(f"Mux: Lock Master {'ON' if st['lock_master'] else 'OFF'}")
    elif kind in ("passthrough", "attach", "peek", "promote", "pin", "mark", "split_v", "split_h", "broadcast", "materialize", "kill"):
        r_idx = int(val) if isinstance(val, int) and 0 <= val < len(rows) else st.get("idx", 0)
        t_row = rows[r_idx] if (rows and 0 <= r_idx < len(rows)) else cur
        if t_row is None:
            return
        st["idx"] = r_idx
        if kind == "passthrough":
            _enter_mux_passthrough(app, st, t_row)
        elif kind == "attach":
            _mux_enter_row(app, t_row)
        elif kind == "peek":
            st["max_zoom"] = not bool(st.get("max_zoom"))
            if st["max_zoom"]:
                _apply_single_viewport(app, st, t_row)
        elif kind == "promote":
            _mk = _row_key(t_row)
            if _mk[2]:
                st["master_key"] = _mk
                _record_scope_pref(st, master_key=_mk)
            if t_row.get("window_id"):
                _select_row_pane(app, t_row)
                mux_cmd(app, "swap-master", t_row["window_id"], _cur=t_row)
        elif kind == "pin":
            pk = _row_key(t_row)
            pset = st.setdefault("pinned_keys", set())
            pset.discard(pk) if pk in pset else pset.add(pk)
        elif kind == "mark":
            mk = _row_key(t_row)
            mset = st.setdefault("marked_keys", set())
            mset.discard(mk) if mk in mset else mset.add(mk)
        elif kind == "split_v":
            _tmux(app, "split-window", "-h", "-t", t_row["pane_id"], _cur=t_row)
            st["built_at"] = 0.0
        elif kind == "split_h":
            _tmux(app, "split-window", "-v", "-t", t_row["pane_id"], _cur=t_row)
            st["built_at"] = 0.0
        elif kind == "broadcast":
            st["broadcast_active"] = True
            st["broadcast_buf"] = ""
            st["_broadcast_targets"] = [t_row]
        elif kind == "materialize" and materialize_scope_to_window is not None:
            m_res = materialize_scope_to_window(rows, lambda args: _run(t_row.get("socket", "default") or "default", args))
            st["_materialized_win"] = m_res
        elif kind == "kill":
            st["kill_confirm_row"] = t_row
    try:
        app.mark_dirty()
    except Exception:
        pass


def handle_key(app, key: str) -> bool:
    """Keys while mux view is on. Return True if consumed."""
    st = _mux_state(app)
    if is_menu_open is not None and handle_menu_key is not None and is_menu_open(st):
        consumed, action = handle_menu_key(st, key)
        if action:
            _dispatch_menu_action(app, st, action)
        try:
            app.mark_dirty()
        except Exception:
            pass
        if consumed:
            return True
    if st.get("kill_confirm_row"):
        kr = st.pop("kill_confirm_row", None)
        if key in ("y", "Y") and kr:
            _tmux(app, "kill-pane", "-t", kr["pane_id"], _cur=kr)
            _kn, _ks = _row_target(app, kr)
            _kk = (_kn, _ks, kr["pane_id"])
            st.setdefault("_gone_panes", {})[_kk] = time.monotonic()
            (st.get("cache") or {}).pop(_kk, None)
            st["local_built_at"] = 0.0
            st["built_at"] = 0.0
            try:
                app.set_status(f"Mux: killed pane {kr['pane_id']}")
            except Exception:
                pass
        else:
            try:
                app.set_status("Mux: kill cancelled")
            except Exception:
                pass
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if st.get("rename_active"):
        if key in ("\x1b", "\x03"):
            st["rename_active"] = False
            st["rename_buf"] = ""
            st.pop("_rename_target", None)
        elif key in ("\r", "\n"):
            new_name = (st.get("rename_buf") or "").strip()
            rr = st.pop("_rename_target", None)
            st["rename_active"] = False
            st["rename_buf"] = ""
            if new_name and rr and rr.get("window_id"):
                _tmux(app, "rename-window", "-t", rr["window_id"], new_name, _cur=rr)
                rr["wname"] = new_name
                st.pop("_card_cache", None)
                st["local_built_at"] = 0.0
                st["built_at"] = 0.0
                try:
                    app.set_status(f"Mux: renamed window to {new_name}")
                except Exception:
                    pass
        elif key in ("\x7f", "\x08"):
            st["rename_buf"] = st.get("rename_buf", "")[:-1]
        elif key == "\x15":
            st["rename_buf"] = ""
        elif len(key) == 1 and key.isprintable():
            st["rename_buf"] = st.get("rename_buf", "") + key
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if st.get("broadcast_active"):
        if key in ("\x1b", "\x03"):
            st["broadcast_active"] = False
            st["broadcast_buf"] = ""
            st.pop("_broadcast_targets", None)
        elif key in ("\r", "\n"):
            text = st.get("broadcast_buf", "")
            tgts = st.get("_broadcast_targets") or []
            st["broadcast_active"] = False
            st["broadcast_buf"] = ""
            st.pop("_broadcast_targets", None)
            if text and tgts:
                sent_n = 0
                for tr in tgts:
                    if tr.get("dead"):
                        continue
                    _mux_send(app, tr["pane_id"], ("literal", text), cur=tr)
                    _mux_send(app, tr["pane_id"], ("keys", ["Enter"]), cur=tr)
                    sent_n += 1
                try:
                    app.set_status(f"Mux: broadcast sent to {sent_n} pane(s)")
                except Exception:
                    pass
        elif key in ("\x7f", "\x08"):
            st["broadcast_buf"] = st.get("broadcast_buf", "")[:-1]
        elif key == "\x15":
            st["broadcast_buf"] = ""
        elif len(key) == 1 and key.isprintable():
            st["broadcast_buf"] = st.get("broadcast_buf", "") + key
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if st.get("filter_active"):
        if key == "\x1b":
            # Esc exits '/' search mode, keeping focus + scroll on the matched card
            q_save = (st.get("filter_query") or "").strip()
            if q_save:
                hist = st.setdefault("search_history", [])
                if not hist or hist[-1] != q_save:
                    hist.append(q_save)
                    if len(hist) > 25:
                        del hist[:-25]
            st["filter_active"] = False
            st["filter_query"] = ""
            st["search_matches"] = []
            st["search_match_idx"] = -1
            st["search_hl_terms"] = []
            st["search_matched_rows"] = set()
            st["search_row_counts"] = {}
            _mux_save_search_prefs(st)
        elif key == "\x03":
            # Ctrl+C cancels and clears filter
            st["filter_active"] = False
            st["filter_query"] = ""
            st["search_matches"] = []
            st["search_match_idx"] = -1
            st["search_hl_terms"] = []
            st["search_matched_rows"] = set()
            st["search_row_counts"] = {}
        elif key in ("\x1bc", "\x1bC"):  # Alt+C: toggle case-sensitive
            st["search_case"] = not bool(st.get("search_case"))
            _mux_save_search_prefs(st)
            _mux_run_search(app, st, st.get("filter_query", ""), jump=True)
        elif key in ("\x1br", "\x1bR"):  # Alt+R: toggle regex
            st["search_regex"] = not bool(st.get("search_regex"))
            _mux_save_search_prefs(st)
            _mux_run_search(app, st, st.get("filter_query", ""), jump=True)
        elif key in ("\x1b[13;5u", "\x1b[27;5;13~"):  # Ctrl+Enter: exit search & attach
            st["filter_active"] = False
            st["filter_query"] = ""
            st["search_matches"] = []
            st["search_match_idx"] = -1
            st["search_hl_terms"] = []
            st["search_matched_rows"] = set()
            st["search_row_counts"] = {}
            _mux_save_search_prefs(st)
            if cur is not None:
                try:
                    _mux_enter_row(app, cur)
                except Exception:
                    pass
        elif key in ("\x1bi", "\x1bI"):  # Alt+I: exit search & enter Passthrough
            st["filter_active"] = False
            st["filter_query"] = ""
            st["search_matches"] = []
            st["search_match_idx"] = -1
            st["search_hl_terms"] = []
            st["search_matched_rows"] = set()
            st["search_row_counts"] = {}
            _mux_save_search_prefs(st)
            st["focused_mode"] = True
            st["pass"] = True
        elif key in ("\x00", "\x1b "):  # Ctrl+Space / Alt+Space: toggle mark on current card while in /search
            _f_rows = st.get("rows") or []
            if _f_rows:
                _f_idx = min(max(0, st.get("idx", 0)), len(_f_rows) - 1)
                _f_cur = _f_rows[_f_idx]
                rk = (_f_cur.get("node", "local") or "local",
                      _f_cur.get("socket", "default") or "default",
                      _f_cur.get("pane_id", ""))
                mk = st.setdefault("marked_keys", set())
                if rk in mk:
                    mk.discard(rk)
                else:
                    mk.add(rk)
                try:
                    app.set_status(f"Mux search: {len(mk)} marked")
                except Exception:
                    pass
        elif key == "\x01":  # Ctrl+A: smart-mark all matched cards while in /search
            m_rows = st.get("search_matched_rows") or set()
            all_rows = st.get("rows") or []
            matched_keys = {
                (all_rows[ri].get("node", "local") or "local",
                 all_rows[ri].get("socket", "default") or "default",
                 all_rows[ri].get("pane_id", ""))
                for ri in m_rows if 0 <= ri < len(all_rows)
            }
            if matched_keys:
                mk = st.setdefault("marked_keys", set())
                if matched_keys.issubset(mk):
                    mk -= matched_keys
                else:
                    mk |= matched_keys
                try:
                    app.set_status(f"Mux search: {len(mk)} marked ({len(matched_keys)} matched)")
                except Exception:
                    pass
        elif key in ("\x0f", "\x05"):  # Ctrl+O full / Ctrl+E fast bulk open from /search
            mode = "full" if key == "\x0f" else "fast"
            all_rows = st.get("rows") or []
            mk = st.get("marked_keys") or set()
            if mk:
                chosen = [
                    r for r in all_rows
                    if (r.get("node", "local") or "local",
                        r.get("socket", "default") or "default",
                        r.get("pane_id", "")) in mk
                ]
            else:
                m_rows = st.get("search_matched_rows") or set()
                chosen = [all_rows[ri] for ri in sorted(m_rows) if 0 <= ri < len(all_rows)]
            if not chosen and all_rows:
                _f_idx = min(max(0, st.get("idx", 0)), len(all_rows) - 1)
                chosen = [all_rows[_f_idx]]
            st["filter_active"] = False
            st["filter_query"] = ""
            st["search_matches"] = []
            st["search_match_idx"] = -1
            st["search_hl_terms"] = []
            st["search_matched_rows"] = set()
            st["search_confirmed_rows"] = set()
            st["search_row_counts"] = {}
            _mux_save_search_prefs(st)
            targets = [
                {
                    "type": r.get("type") or "session",
                    "node": r.get("node", "local") or "local",
                    "socket": r.get("socket", "default") or "default",
                    "session": r.get("session", ""),
                    "window_id": r.get("window_id", ""),
                    "pane_id": r.get("pane_id", ""),
                    "name": r.get("session", ""),
                    "_rank": r.get("rank") or r.get("_rank"),
                }
                for r in chosen if r.get("session") or r.get("pane_id")
            ]
            if targets and hasattr(app, "action_open_terminals"):
                try:
                    app.action_open_terminals(mode, targets=targets)
                except Exception:
                    pass
        elif key == "\x06":  # Ctrl+F: toggle hide non-matching cards
            st["search_hide_nonmatch"] = not bool(st.get("search_hide_nonmatch"))
        elif key in ("\x1b[A", "\x1bOA") and not st.get("filter_query"):
            hist = st.get("search_history") or []
            if hist:
                _mux_run_search(app, st, hist[-1], jump=True)
        elif key in ("\r", "\n", "\x1b[B", "\x1bOB", "\t", "\x0e"):
            _mux_search_step(app, st, +1)
        elif key in ("\x1b[A", "\x1bOA", "\x1b[Z", "\x1b[13;2u", "\x1b\r"):
            _mux_search_step(app, st, -1)
        elif key in ("\x1b[1;5B", "\x1b[1;2B", "\x1b[1;3B"):
            _mux_search_step_card(app, st, +1)
        elif key in ("\x1b[1;5A", "\x1b[1;2A", "\x1b[1;3A"):
            _mux_search_step_card(app, st, -1)
        elif key in ("\x7f", "\x08"):
            _mux_run_search(app, st, st.get("filter_query", "")[:-1], jump=True)
        elif key == "\x15":
            _mux_run_search(app, st, "", jump=False)
        elif key == "\x17":
            trimmed = st.get("filter_query", "").rstrip()
            w_idx = trimmed.rfind(" ")
            _mux_run_search(app, st, trimmed[:w_idx + 1] if w_idx >= 0 else "", jump=True)
        elif len(key) == 1 and key.isprintable():
            _mux_run_search(app, st, st.get("filter_query", "") + key, jump=True)
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("X",) and not st.get("pass"):
        st.pop("prefix", None)
        st.pop("_rank_count_buf", None)
        st.pop("pass", None)
        toggle(app)
        return True
    if key == "\x1b":
        if st.get("pass"):
            # Double-Esc exits (trix.py parity); single Esc goes to the pane.
            now = time.monotonic()
            _, _, _esc_cur = _cur_pane(app)
            if (now - st.get("last_esc_ts", 0.0)) < 0.45:
                _flush_mux_passthrough(app, st, _esc_cur)
                st.pop("pass", None)
                st["last_esc_ts"] = 0.0
                try:
                    app.set_status(
                        "Mux FOCUSED (Double-Esc)"
                        if st.get("focused_mode")
                        else "Mux NORMAL (Double-Esc)"
                    )
                    app.mark_dirty()
                except Exception:
                    pass
            else:
                _flush_mux_passthrough(app, st, _esc_cur)
                if _esc_cur:
                    _mux_send(app, _esc_cur["pane_id"], ("keys", ["Escape"]), cur=_esc_cur)
                    _en, _es = _row_target(app, _esc_cur)
                    if _en == "local":
                        _mux_mark_local_pt_refresh(app, st, _esc_cur, _en, _es,
                                                   snap_scroll=False)
                # Stamp AFTER the send: the double-tap window starts
                # when the pane actually got the Esc (import + enqueue
                # latency must not eat the user's 0.45s budget).
                st["last_esc_ts"] = time.monotonic()
                try:
                    app.set_status("Mux PASSTHROUGH: sent Esc "
                                   "(press Esc again or Ctrl+] to exit)")
                    app.mark_dirty()
                except Exception:
                    pass
            return True
        st.pop("prefix", None)
        if st.pop("_rank_count_buf", None):
            try:
                app.set_status("Mux: count cleared")
                app.mark_dirty()
            except Exception:
                pass
            return True
        if st.get("help_open"):
            st["help_open"] = False
            try:
                app.mark_dirty()
            except Exception:
                pass
            return True
        if st.get("filter_query") or st.get("attention_only"):
            st["filter_query"] = ""
            st["attention_only"] = False
            try:
                app.set_status("Mux filter cleared")
                app.mark_dirty()
            except Exception:
                pass
            return True
        if int(st.get("scroll_offset", 0) or 0) > 0:
            st["scroll_offset"] = 0
            st.pop("_scroll_cache", None)
            try:
                app.set_status(
                    "Mux FOCUSED: live tail (Esc again for Normal)"
                    if st.get("focused_mode")
                    else "Mux: live tail"
                )
                app.mark_dirty()
            except Exception:
                pass
            return True
        if st.get("max_zoom"):
            st["max_zoom"] = False
            try:
                app.set_status("Mux: grid restored")
                app.mark_dirty()
            except Exception:
                pass
            return True
        if st.get("focused_mode"):
            st["focused_mode"] = False
            st["scroll_offset"] = 0
            st.pop("_scroll_cache", None)
            try:
                app.set_status("Mux NORMAL")
                app.mark_dirty()
            except Exception:
                pass
            return True
        toggle(app)
        return True
    if key == "\x1d":  # Ctrl+]: exit passthrough (trix.py parity)
        if st.get("pass"):
            _, _, _pass_cur = _cur_pane(app)
            _flush_mux_passthrough(app, st, _pass_cur)
            st.pop("pass", None)
            try:
                app.set_status(
                    "Mux FOCUSED" if st.get("focused_mode") else "Mux NORMAL"
                )
                app.mark_dirty()
            except Exception:
                pass
            return True
    if st.get("help_open") and key in ("q", "?"):
        st["help_open"] = False
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "?" and not st.get("pass"):
        st["help_open"] = not st.get("help_open", False)
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if not st.get("pass"):
        try:
            from agent.tui_core import (
                ApprovalDrawerState as _ApprovalDrawerState,
                HarnessSessionView as _HarnessSessionView,
                dispatch_action as _tui_dispatch,
                handle_approval_drawer_key as _drawer_key,
                resolve_key_action as _resolve_shared_key,
            )
        except Exception:
            _ApprovalDrawerState = None  # type: ignore
            _HarnessSessionView = None  # type: ignore
            _tui_dispatch = None  # type: ignore
            _drawer_key = None  # type: ignore
            _resolve_shared_key = None  # type: ignore
        _drawer = st.get("approval_drawer")
        if _drawer is not None and getattr(_drawer, "open", False) and _drawer_key is not None:
            _dres = _drawer_key(_drawer, key, dry_run=True)
            if _dres.get("handled"):
                try:
                    app.mark_dirty()
                except Exception:
                    pass
                return True
        _shared_act = _resolve_shared_key(key) if _resolve_shared_key else None
        if _shared_act and _ApprovalDrawerState is not None and _HarnessSessionView is not None:
            _, _, _cur = _cur_pane(app)
            _cur_d = dict(_cur or {})
            if _shared_act in ("approval_queue", "steer"):
                if _drawer is None:
                    _drawer = _ApprovalDrawerState()
                    st["approval_drawer"] = _drawer
                _drawer.open = True
                _drawer.steer_mode = (_shared_act == "steer")
                _drawer.target_session = str(_cur_d.get("session") or "")
                _drawer.target_socket = str(_cur_d.get("socket") or "")
                _drawer.target_harness = str(_cur_d.get("harness") or "agy")
                try:
                    app.set_status("Mux: Approval/Steering Drawer opened")
                    app.mark_dirty()
                except Exception:
                    pass
                return True
            if _tui_dispatch is not None:
                _view = _HarnessSessionView.from_dict(_cur_d)
                _res = _tui_dispatch(_shared_act, _view, dry_run=True)
                try:
                    app.set_status(f"Mux: {_res.message}")
                    app.mark_dirty()
                except Exception:
                    pass
                return True
    if st.get("pass"):
        _, _, cur = _cur_pane(app)
        if cur and len(key) == 1 and key.isprintable():
            node, sock = _row_target(app, cur)
            if node == "local":
                _mux_send(app, cur["pane_id"], ("literal", key), cur=cur)
                _mux_mark_local_pt_refresh(app, st, cur, node, sock)
            else:
                # Coalesce rapid remote keystrokes (15ms direct, 60ms relayed)
                # so SSH send-keys + capture-pane don't flood the link.
                buf = st.get("pt_buf") or []
                buf.append(key)
                st["pt_buf"] = buf
                prev_ft = st.get("_pt_flush_timer")
                if prev_ft is not None:
                    try:
                        prev_ft.cancel()
                    except Exception:
                        pass
                coalesce_s = 0.060 if _is_relayed_node(app, node) else 0.015
                ft = threading.Timer(coalesce_s, _flush_mux_passthrough,
                                     args=(app, st, cur))
                ft.daemon = True
                st["_pt_flush_timer"] = ft
                ft.start()
        elif cur:
            _flush_mux_passthrough(app, st, cur)
            mapped = _MUX_PASS_KEY_MAP.get(key)
            _mux_send(app, cur["pane_id"],
                      ("keys", list(mapped)) if mapped else ("keys", [key]),
                      cur=cur)
            node, sock = _row_target(app, cur)
            if node == "local":
                _mux_mark_local_pt_refresh(app, st, cur, node, sock)
            else:
                debounce_s = 0.35 if _is_relayed_node(app, node) else 0.08
                _schedule_single_pane_prime(app, st, node, sock,
                                            cur["pane_id"], debounce_s)
        return True
    if key == "\x00":  # C-Space: arm tmux-style prefix
        st["prefix"] = True
        try:
            app.set_status("Mux PREFIX — Enter swap · n/b win · z zoom · c new · C-u break · Tab layout")
        except Exception:
            pass
        return True
    prefixed = bool(st.pop("prefix", None))
    _rank_count_n = 0
    _rcb_cur = st.get("_rank_count_buf", "")
    if (not prefixed and (key in "123456789" or (key == "0" and _rcb_cur))):
        st["_rank_count_buf"] = (_rcb_cur + key)[:2]
        _n = int(st["_rank_count_buf"])
        _total = len(st.get("rows") or ())
        _eff = min(_n, _total)
        try:
            if _total > 0:
                app.set_status(
                    f"Mux Top {_eff}/{_total} ([#1..#{_eff}] → Ctrl+O full / Ctrl+E fast / Space mark)")
            else:
                app.set_status("Mux Top 0/0 (no ranked panes)")
            app.mark_dirty()
        except Exception:
            pass
        return True
    elif (not prefixed and _rcb_cur and key in ("\x7f", "\x08")):
        st["_rank_count_buf"] = _rcb_cur[:-1]
        try:
            if st["_rank_count_buf"]:
                _n = int(st["_rank_count_buf"])
                _total = len(st.get("rows") or ())
                _eff = min(_n, _total)
                if _total > 0:
                    app.set_status(
                        f"Mux Top {_eff}/{_total} ([#1..#{_eff}] → Ctrl+O full / Ctrl+E fast / Space mark)")
                else:
                    app.set_status("Mux Top 0/0 (no ranked panes)")
            else:
                st.pop("_rank_count_buf", None)
                app.set_status("Mux count cleared")
            app.mark_dirty()
        except Exception:
            pass
        return True
    else:
        _rcb = st.pop("_rank_count_buf", "")
        if _rcb:
            try:
                _rank_count_n = int(_rcb)
            except ValueError:
                _rank_count_n = 0
    if key in ("j", "\x1b[B", "\x1bOB", "k", "\x1b[A", "\x1bOA"):
        is_down = key in ("j", "\x1b[B", "\x1bOB")
        if st.get("focused_mode"):
            soff = max(0, int(st.get("scroll_offset", 0) or 0) + (-3 if is_down else 3))
            st["scroll_offset"] = soff
            if soff == 0:
                st.pop("_scroll_cache", None)
            try:
                app.set_status(
                    f"Mux FOCUSED: +{soff} lines in history (G/Esc for live)"
                    if soff > 0 else "Mux FOCUSED: live tail"
                )
                app.mark_dirty()
            except Exception:
                pass
            return True
        return _step(app, 1 if is_down else -1)
    if key == "A":
        st["all_view"] = not st.get("all_view", True)
        st["built_at"] = 0.0
        st["needs_prime"] = True
        try:
            app.set_status(
                "Mux scope: ALL FLEET" if st["all_view"] else "Mux scope: CURSOR SCOPED"
            )
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "N":
        st["nmaster"] = 2 if int(st.get("nmaster", 1) or 1) == 1 else 1
        try:
            app.set_status(f"Mux nmaster: {st['nmaster']}")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "d":
        st["compact_mode"] = not st.get("compact_mode", False)
        try:
            app.set_status(f"Mux: Compact tiles {'ON' if st['compact_mode'] else 'OFF'}")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("<", ">"):
        tp = max(1, int(st.get("total_pages", 1) or 1))
        pi = int(st.get("page_idx", 0) or 0)
        new_p = max(0, min(tp - 1, pi + (-1 if key == "<" else 1)))
        st["page_override"] = new_p
        try:
            app.set_status(f"Mux page: {new_p + 1}/{tp}")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if len(key) == 2 and key[0] == "\x1b" and key[1] in "123456789":
        vis_cards = st.get("_vis_card_rows") or st.get("rows") or []
        all_rows_k = st.get("rows") or []
        ci = int(key[1]) - 1
        if 0 <= ci < len(vis_cards):
            target_r = vis_cards[ci]
            try:
                st["idx"] = all_rows_k.index(target_r)
                st.pop("page_override", None)
                _on_focus_changed(app)
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key in ("\x1bh", "\x1bl"):
        _, _, cur_mw = _cur_pane(app)
        _adjust_mwfact(app, st, cur_mw, -5 if key == "\x1bh" else 5)
        return True
    if key == "W" and not prefixed:
        _, _, cur_w = _cur_pane(app)
        wsock = (cur_w or {}).get("socket", "default") or "default"
        if st.get("_materialized_win") and dissolve_materialized_window is not None:
            dissolve_materialized_window(st, lambda args: _run(wsock, args))
            st.pop("_materialized_win", None)
            try:
                app.set_status("Mux: dissolved materialized window")
                app.mark_dirty()
            except Exception:
                pass
        elif materialize_scope_to_window is not None:
            wrows = st.get("rows") or []
            res_w = materialize_scope_to_window(wrows, lambda args: _run(wsock, args))
            st["_materialized_win"] = res_w
            try:
                app.set_status("Mux: materialized scope to window")
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key == "L" and st.get("layout") != "fleet":
        st["lock_master"] = not st.get("lock_master", False)
        try:
            app.set_status(
                f"Mux: Lock Master {'ON' if st['lock_master'] else 'OFF'}"
            )
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("H", "L") and st.get("layout") == "fleet":
        # Horizontal node-column jump: land on the prev/next node's first pane.
        try:
            rows = st.get("rows") or []
            order: List[str] = []
            for r in rows:
                nn = r.get("node", "local") or "local"
                if nn not in order:
                    order.append(nn)
            cur = rows[st.get("idx", 0)] if rows else {}
            cur_n = (cur.get("node", "local") or "local") if cur else ""
            if cur_n in order and len(order) > 1:
                ni = order.index(cur_n) + (-1 if key == "H" else 1)
                ni = max(0, min(len(order) - 1, ni))
                tgt = next((i for i, r in enumerate(rows)
                            if (r.get("node", "local") or "local") == order[ni]), None)
                if tgt is not None:
                    st["idx"] = tgt
                    try:
                        _on_focus_changed(app)
                    except Exception:
                        pass
                    try:
                        app.mark_dirty()
                    except Exception:
                        pass
                    return True
        except Exception:
            pass
    if key == "T":
        if prefixed:
            st["auto_transform"] = not st.get("auto_transform", False)
            try:
                app.set_status(
                    f"Mux auto-transform {'ON' if st['auto_transform'] else 'OFF'}")
                app.mark_dirty()
            except Exception:
                pass
        elif st.get("transforms"):
            retire_transforms(app)
        else:
            apply_viewport_transforms(app)
        return True
    if key == "t" and prefixed:
        st["auto_transform"] = not st.get("auto_transform", False)
        try:
            app.set_status(
                f"Mux auto-transform {'ON' if st['auto_transform'] else 'OFF'}")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("w", "W") and prefixed:
        st["focus_weighted"] = not st.get("focus_weighted", True)
        try:
            app.set_status(
                "Mux PTY mode: %s"
                % ("FOCUS" if st["focus_weighted"] else "ALL"))
            app.mark_dirty()
        except Exception:
            pass
        if st.get("transforms") or st.get("auto_transform"):
            try:
                apply_viewport_transforms(app)
            except Exception:
                pass
        return True
    stt, rows, cur = _cur_pane(app)
    wid = (cur or {}).get("window_id", "")
    if key in ("i", "a") and cur:
        try:
            _select_row_pane(app, cur)
        except Exception:
            pass
        st["focused_mode"] = True
        st["pass"] = True
        # Auto-fit focused pane to card dims so full-screen TUIs don't clip
        try:
            _apply_single_viewport(app, st, cur)
        except Exception:
            pass
        try:
            r_node, r_sock = _row_target(app, cur)
            if r_node != "local":
                try:
                    from magic.tree_navigator import get_control_session
                    _cs = get_control_session(r_sock or "default", node=r_node)
                    if _cs and not _cs.alive() and hasattr(_cs, "ensure_started_async"):
                        try:
                            _cs.ensure_started_async(on_ready=getattr(app, "mark_dirty", None))
                        except TypeError:
                            _cs.ensure_started_async()
                    elif _cs and _cs.alive() and cur.get("session") and hasattr(_cs, "switch_session"):
                        _cs.switch_session(cur["session"])
                except Exception:
                    pass
            if _is_relayed_node(app, r_node):
                app.set_status(
                    f"Mux PASSTHROUGH → {cur['session']}:{cur['wname']} "
                    f"[RELAYED: Enter for 1x RTT Attach | Double-Esc exit]")
            else:
                app.set_status(f"Mux PASSTHROUGH → {cur['session']}:{cur['wname']} "
                               f"({cur['pane_id']}) [Double-Esc/Ctrl+]]")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("[", "]"):
        _adjust_mwfact(app, st, cur, -5 if key == "[" else 5)
        return True
    if key in ("h", "\x1b[D"):
        if prefixed and wid:
            _adjust_mwfact(app, st, cur, -5)
            return True
        if spatial_step is not None and not st.get("max_zoom"):
            nxt_i = spatial_step(st.get("hit_rects", []), st.get("idx", 0), "left")
            if nxt_i is not None:
                st["idx"] = nxt_i
                st.pop("page_override", None)
                _on_focus_changed(app)
                try:
                    app.mark_dirty()
                except Exception:
                    pass
                return True
        if wid:
            try:
                _select_row_pane(app, cur)
                _tmux(app, "select-pane", "-L", _cur=cur)
                _sync_idx_to_tmux(app)
            except Exception:
                pass
        return True
    if key in ("l", "\x1b[C"):
        if prefixed and wid:
            _adjust_mwfact(app, st, cur, 5)
            return True
        if spatial_step is not None and not st.get("max_zoom"):
            nxt_i = spatial_step(st.get("hit_rects", []), st.get("idx", 0), "right")
            if nxt_i is not None:
                st["idx"] = nxt_i
                st.pop("page_override", None)
                _on_focus_changed(app)
                try:
                    app.mark_dirty()
                except Exception:
                    pass
                return True
        if wid:
            try:
                _select_row_pane(app, cur)
                _tmux(app, "select-pane", "-R", _cur=cur)
                _sync_idx_to_tmux(app)
            except Exception:
                pass
        return True
    if key == "m" and cur:
        new_m = not bool(st.get("max_zoom"))
        st["max_zoom"] = new_m
        if new_m:
            try:
                _apply_single_viewport(app, st, cur)
            except Exception:
                pass
        else:
            try:
                retire_transforms(app, silent=True, async_restore=True)
            except Exception:
                pass
        try:
            app.set_status(
                f"Mux: maximized {cur.get('session')}:{cur.get('wname')} ({cur.get('pane_id')}) [m/Tab/Esc]"
                if new_m else "Mux: grid restored"
            )
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "f" and cur:
        if prefixed and wid:
            mux_cmd(app, "focus-next", wid, _cur=cur)
            _sync_idx_to_tmux(app)
            app.set_status("Mux: focus-next")
            return True
        new_f = not bool(st.get("focused_mode"))
        st["focused_mode"] = new_f
        if not new_f:
            st["scroll_offset"] = 0
            st.pop("_scroll_cache", None)
        try:
            app.set_status(
                f"Mux FOCUSED → {cur.get('session')}:{cur.get('wname')} ({cur.get('pane_id')}) [Wheel history · Esc Normal]"
                if new_f else "Mux NORMAL"
            )
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("\x1b[5~", "\x1b[6~") and st.get("focused_mode"):
        step_n = 10 if key == "\x1b[5~" else -10
        soff = max(0, int(st.get("scroll_offset", 0) or 0) + step_n)
        st["scroll_offset"] = soff
        if soff == 0:
            st.pop("_scroll_cache", None)
        try:
            app.set_status(
                f"Mux FOCUSED: +{soff} lines in history (G for live)"
                if soff > 0 else "Mux FOCUSED: live tail"
            )
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "s" and wid:
        if cur:
            try:
                _select_row_pane(app, cur)
            except Exception:
                pass
        mux_cmd(app, "swap-master", wid, _cur=cur)
        if cur:
            _mk = (cur.get("node") or "local", cur.get("socket") or "default", cur.get("pane_id") or "")
            if _mk[2]:
                st["master_key"] = _mk
                _record_scope_pref(st, master_key=_mk)
        app.set_status("Mux: swap-master")
        return True
    if key in ("\t", "\x1b[Z"):
        if st.get("max_zoom"):
            _step(app, 1 if key == "\t" else -1)
            _, _, ncur = _cur_pane(app)
            if ncur:
                try:
                    _apply_single_viewport(app, st, ncur)
                except Exception:
                    pass
            return True
        mux_cmd(app, "cycle-layout", "forward", wid, _cur=cur) if wid else mux_cmd(app, "layout-all", _cur=cur)
        st["built_at"] = 0.0  # rebuild to pick up the new awm layout
        app.set_status("Mux: cycle-layout")
        return True
    if key == "v":
        cur_l = st.get("layout", "tile")
        new_l = (_MUX_LAYOUTS[(_MUX_LAYOUTS.index(cur_l) + 1) % len(_MUX_LAYOUTS)]
                 if cur_l in _MUX_LAYOUTS else "tile")
        _set_mux_layout(app, st, new_l)
        return True
    if key in ("\x0f", "\x05"):  # Ctrl+O full (kitty) / Ctrl+E fast (foot) bulk open in rank order
        mode = "full" if key == "\x0f" else "fast"
        mk = st.get("marked_keys") or set()
        if _rank_count_n > 0 and rows:
            chosen = rows[:_rank_count_n]
        elif mk and rows:
            chosen = [
                r for r in rows
                if (r.get("node", "local") or "local",
                    r.get("socket", "default") or "default",
                    r.get("pane_id", "")) in mk
            ]
        else:
            chosen = [cur] if cur else []
        mux_targets = [
            {
                "type": "pane",
                "node": r.get("node") or "local",
                "socket": r.get("socket") or "default",
                "session": r.get("session") or "",
                "pane_id": r.get("pane_id") or "",
                "_rank": r.get("_rank"),
            }
            for r in chosen if r and (r.get("session") or r.get("pane_id"))
        ]
        if mux_targets and hasattr(app, "action_open_terminals"):
            app.action_open_terminals(mode, targets=mux_targets)
        elif hasattr(app, "set_status"):
            app.set_status("Mux: nothing to open")
        return True
    if key == ";":
        if hasattr(app, "_cycle_col_sort"):
            app._cycle_col_sort(1)
            st["_last_sort_mode"] = None
            try:
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key == "n":
        _tmux(app, "next-window", _cur=cur)
        st["built_at"] = 0.0
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "b":
        _tmux(app, "previous-window", _cur=cur)
        st["built_at"] = 0.0
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("z", "Z"):
        if prefixed and cur:
            _tmux(app, "resize-pane", "-Z", "-t", cur["pane_id"], _cur=cur)
            st["built_at"] = 0.0
            app.mark_dirty()
            return True
        app.fullscreen_preview = not getattr(app, "fullscreen_preview", False)
        app.set_status(
            "Mux Fullscreen View ([z] restore Tri-View)"
            if app.fullscreen_preview
            else "Mux Tri-View Column 3 ([z] fullscreen)"
        )
        app.mark_dirty()
        return True
    if key == "c":
        try:
            sweep_orphaned_xform_locks(app)
        except Exception:
            pass
        _tmux(app, "new-window", _cur=cur)
        st["built_at"] = 0.0
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "\x15" and cur:  # C-u: break pane to new window
        _tmux(app, "break-pane", "-d", "-s", cur["pane_id"], _cur=cur)
        st["built_at"] = 0.0
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "\r" and cur:
        if prefixed:
            # C-Space Enter: cycle swap-master on highlighted window
            if wid:
                mux_cmd(app, "swap-master", wid, _cur=cur)
                _mk = (cur.get("node") or "local", cur.get("socket") or "default", cur.get("pane_id") or "")
                if _mk[2]:
                    st["master_key"] = _mk
                    _record_scope_pref(st, master_key=_mk)
                app.set_status("Mux: swap-master")
            return True
        # bare Enter: switch the underlying viewer to the
        # highlighted row (session/window/pane), like the main
        # tree view's Enter-to-attach. `i` is the passthrough key.
        try:
            _mux_enter_row(app, cur)
        except Exception:
            pass
        return True
    if key in ("x", "\x1b[3~") and cur:
        if cur.get("dead"):
            _tmux(app, "kill-pane", "-t", cur["pane_id"], _cur=cur)
            _dn, _ds = _row_target(app, cur)
            _dk = (_dn, _ds, cur["pane_id"])
            st.setdefault("_gone_panes", {})[_dk] = time.monotonic()
            (st.get("cache") or {}).pop(_dk, None)
            st["local_built_at"] = 0.0
            st["built_at"] = 0.0
            try:
                app.set_status(f"Mux: killed dead pane {cur['pane_id']}")
                app.mark_dirty()
            except Exception:
                pass
        else:
            st["kill_confirm_row"] = cur
            try:
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key == "R" and cur and cur.get("window_id"):
        st["rename_active"] = True
        st["rename_buf"] = cur.get("wname", "") or ""
        st["_rename_target"] = cur
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("|", "-") and cur and not cur.get("dead"):
        split_flag = "-h" if key == "|" else "-v"
        _tmux(app, "split-window", split_flag, "-t", cur["pane_id"], _cur=cur)
        st["local_built_at"] = 0.0
        st["built_at"] = 0.0
        try:
            app.set_status(f"Mux: split {cur['pane_id']} ({'horiz' if key == '|' else 'vert'})")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "r" and cur and cur.get("dead"):
        _tmux(app, "respawn-pane", "-k", "-t", cur["pane_id"], _cur=cur)
        _dn, _ds = _row_target(app, cur)
        (st.get("cache") or {}).pop((_dn, _ds, cur["pane_id"]), None)
        cur["dead"] = False
        st["local_built_at"] = 0.0
        st["built_at"] = 0.0
        try:
            app.set_status(f"Mux: respawned {cur['pane_id']}")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "\x0e" and cur:  # C-Enter: open highlighted pane full in tmux
        try:
            _cn, _cs = _row_target(app, cur)
            retire_one_transform(app, _cn, _cs, cur.get("window_id", "") or "")
            _select_row_pane(app, cur)
            _tmux(app, "resize-pane", "-Z", "-t", cur["pane_id"], _cur=cur)
        except Exception:
            pass
        app.set_status(f"Mux: zoomed {cur['pane_id']} in tmux")
        return True
    if key == "q":
        st.pop("prefix", None)
        st.pop("_rank_count_buf", None)
        st.pop("pass", None)
        toggle(app)
        return True
    if key == "/":
        _mux_load_search_prefs(st)
        st["filter_active"] = True
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "G" and st.get("focused_mode") and int(st.get("scroll_offset", 0) or 0) > 0:
        st["scroll_offset"] = 0
        st.pop("_scroll_cache", None)
        try:
            app.set_status("Mux FOCUSED: live tail")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key in ("g", "G") and rows:
        vis = _visible_mux_rows(st, rows)
        if vis:
            tgt = vis[0] if key == "g" else vis[-1]
            try:
                st["idx"] = rows.index(tgt)
            except ValueError:
                st["idx"] = 0
        try:
            _on_focus_changed(app)
            app.mark_dirty()
        except Exception:
            pass
        return True
    if prefixed and key in "123456789":
        qj = st.get("quick_jump") or []
        slot = int(key) - 1
        if 0 <= slot < len(qj) and 0 <= qj[slot] < len(rows):
            old_idx = st.get("idx", 0)
            st["idx"] = qj[slot]
            if st["idx"] != old_idx:
                try:
                    _on_focus_changed(app)
                except Exception:
                    pass
            try:
                app.set_status(f"Mux: card #{key}")
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key == " " and rows:
        if _rank_count_n > 0:
            mk = st.setdefault("marked_keys", set())
            top_rows = rows[:_rank_count_n]
            top_keys = {
                (r.get("node", "local") or "local",
                 r.get("socket", "default") or "default",
                 r.get("pane_id", ""))
                for r in top_rows
            }
            if top_keys and top_keys.issubset(mk):
                mk -= top_keys
            else:
                mk |= top_keys
            try:
                app.set_status(
                    f"Mux: marked Top {len(top_rows)} [#1..#{len(top_rows)}] ({len(mk)} marked)")
                app.mark_dirty()
            except Exception:
                pass
            return True
        vis = _visible_mux_rows(st, rows)
        if vis:
            cur_idx = min(max(0, st.get("idx", 0)), len(rows) - 1)
            cur_row = rows[cur_idx]
            rk = (cur_row.get("node", "local") or "local",
                  cur_row.get("socket", "default") or "default",
                  cur_row.get("pane_id", ""))
            mk = st.setdefault("marked_keys", set())
            if rk in mk:
                mk.discard(rk)
            else:
                mk.add(rk)
            if len(vis) > 1:
                try:
                    vi = vis.index(cur_row)
                except ValueError:
                    vi = 0
                nxt = vis[(vi + 1) % len(vis)]
                try:
                    st["idx"] = rows.index(nxt)
                except ValueError:
                    pass
                try:
                    _on_focus_changed(app)
                except Exception:
                    pass
            try:
                app.set_status(f"Mux: {len(mk)} marked")
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key == "M" and rows:
        vis = _visible_mux_rows(st, rows)
        mk = st.setdefault("marked_keys", set())
        vis_keys = {
            (r.get("node", "local") or "local",
             r.get("socket", "default") or "default",
             r.get("pane_id", ""))
            for r in vis
        }
        if vis_keys and vis_keys.issubset(mk):
            mk -= vis_keys
        else:
            mk |= vis_keys
        try:
            app.set_status(f"Mux: {len(mk)} marked")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "B" and rows:
        vis = _visible_mux_rows(st, rows)
        mk = st.get("marked_keys") or set()
        if mk:
            tgts = [
                r for r in vis
                if not r.get("dead") and (
                    r.get("node", "local") or "local",
                    r.get("socket", "default") or "default",
                    r.get("pane_id", ""),
                ) in mk
            ]
        else:
            tgts = [r for r in vis if not r.get("dead")]
        if tgts:
            st["broadcast_active"] = True
            st["broadcast_buf"] = ""
            st["_broadcast_targets"] = tgts
        else:
            try:
                app.set_status("Mux: no live target panes for broadcast")
            except Exception:
                pass
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "p" and cur:
        pk = _row_key(cur)
        pins = st.setdefault("pinned_keys", set())
        if pk in pins:
            pins.discard(pk)
            lbl = "unpinned"
        else:
            pins.add(pk)
            lbl = "pinned"
        try:
            app.set_status(f"Mux: {lbl} {cur.get('wname', cur.get('pane_id', ''))}")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "!":
        st["attention_only"] = not st.get("attention_only", False)
        try:
            app.set_status(
                f"Mux attention-only {'ON' if st['attention_only'] else 'OFF'}"
            )
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "y" and not prefixed and cur:
        _rk = _row_key(cur)
        _c_state = (st.get("_card_states") or {}).get(_rk, "")
        _c_reason = (st.get("_card_reasons") or {}).get(_rk, "")
        _ap_keys = (quick_approve_payload(_c_state, _c_reason)
                    if quick_approve_payload is not None else None)
        if _ap_keys:
            _mux_send(app, cur.get("pane_id", ""), ("keys", list(_ap_keys)), cur=cur)
            _msg = f"Approved {cur.get('session', '')}:{cur.get('wname', '')} ({_c_reason or 'WAIT'})"
            if set_mux_toast is not None:
                set_mux_toast(st, _msg, kind="ok")
            try:
                app.set_status(f"Mux: {_msg}")
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key == "+" and not prefixed:
        _def_sess = (cur or {}).get("session", "")
        _sp_args = (build_quick_spawn_args(cur, default_session=_def_sess)
                    if build_quick_spawn_args is not None else None)
        if _sp_args:
            _sp_node, _sp_sock = _row_target(app, cur)
            try:
                if _sp_node == "local":
                    _run(_sp_sock, _sp_args)
                else:
                    _run_remote(_sp_node, _sp_sock, _sp_args)
                st["built_at"] = 0.0
                st["local_built_at"] = 0.0
                st["needs_prime"] = True
                _msg = f"Spawned window in {_def_sess or 'session'}"
                if set_mux_toast is not None:
                    set_mux_toast(st, _msg, kind="ok")
                app.set_status(f"Mux: {_msg}")
                app.mark_dirty()
            except Exception:
                if set_mux_toast is not None:
                    set_mux_toast(st, "Quick-spawn failed", kind="err")
        else:
            if set_mux_toast is not None:
                set_mux_toast(st, "No target session to spawn", kind="warn")
            try:
                app.mark_dirty()
            except Exception:
                pass
        return True
    if key == "\x12" and cur:
        invalidate_focused_cache(app)
        st["built_at"] = 0.0
        st["local_built_at"] = 0.0
        st["needs_prime"] = True
        _msg = f"Refreshed {cur.get('session', '')}:{cur.get('wname', '')} {cur.get('pane_id', '')}"
        if set_mux_toast is not None:
            set_mux_toast(st, _msg, kind="info")
        try:
            app.set_status(f"Mux: {_msg}")
            app.mark_dirty()
        except Exception:
            pass
        return True
    if key == "u" and rows:
        vis = _visible_mux_rows(st, rows)
        if vis:
            cur_idx = min(max(0, st.get("idx", 0)), len(rows) - 1)
            cur_row = rows[cur_idx]
            try:
                start_vi = vis.index(cur_row)
            except ValueError:
                start_vi = -1
            states = st.get("_card_states") or {}
            unread_set = st.get("_unread_keys") or set()
            chosen = None
            for priority in ("attention", "unread"):
                for step in range(1, len(vis) + 1):
                    cand = vis[(start_vi + step) % len(vis)]
                    if cand is cur_row:
                        continue
                    c_node = cand.get("node", "local") or "local"
                    c_sock = cand.get("socket", "default") or "default"
                    c_pid = cand.get("pane_id", "")
                    ck = (c_node, c_sock, c_pid)
                    if priority == "attention":
                        if states.get(ck) in ("WAIT", "ERR"):
                            chosen = cand
                            break
                    elif ck in unread_set:
                        chosen = cand
                        break
                if chosen is not None:
                    break
            if chosen is not None:
                try:
                    st["idx"] = rows.index(chosen)
                except ValueError:
                    pass
                try:
                    _on_focus_changed(app)
                    app.set_status(f"Mux: jumped to {chosen.get('wname', chosen.get('pane_id', ''))}")
                    app.mark_dirty()
                except Exception:
                    pass
            else:
                try:
                    app.set_status("Mux: no unread or waiting cards")
                    app.mark_dirty()
                except Exception:
                    pass
        return True
    if key in ("1", "2", "3", "4", "5", "6"):
        new_l = _MUX_LAYOUTS[int(key) - 1]
        if st.get("layout") != new_l:
            _set_mux_layout(app, st, new_l)
        return True
    # Swallow unhandled keys while Mux is active so they never mutate
    # TreeNavigatorTUI's background tree/view_mode behind the grid.
    return True


def _mux_send(app, pane_id: str, payload: tuple,
              cur: Dict[str, Any] | None = None) -> None:
    """Non-blocking send-keys via dispatchers (row-aware).

    Local rows use the shared LocalKeyDispatcher (single chained tmux
    call). Remote rows go through the RemoteKeyDispatcher over
    multiplexed SSH and schedule a sweep re-prime.
    """
    node = (cur or {}).get("node", "local") if cur else "local"
    sock = (cur or {}).get("socket", "default") if cur else None
    if sock is None:
        try:
            _, sock, _, _ = resolve_scope(app)
        except Exception:
            sock = "default"
    if node != "local":
        kind = payload[0] if payload else "keys"
        data = payload[1] if len(payload) > 1 else []
        try:
            from magic.tree_navigator import get_control_session
            cs = get_control_session(sock or "default", node=node)
            if cs and cs.alive():
                ok = (cs.send_keys_fast(pane_id, literal=data)
                      if kind == "literal"
                      else cs.send_keys_fast(pane_id, special=list(data)))
                if ok:
                    _mux_telem(
                        "trix_mux", "send_keys", "dispatch",
                        socket=str(sock or ""), target=str(pane_id),
                        detail={"node": node, "via": "control", "kind": kind},
                    )
                    return
        except Exception:
            pass
        try:
            from magic.tree_navigator import get_remote_key_dispatcher
            tgt = pane_id
            disp = get_remote_key_dispatcher()
            if kind == "literal":
                disp.dispatch(node, sock, tgt, ["-l", "--", data])
            else:
                disp.dispatch(node, sock, tgt, data)
            # No separate stream_manager.repoll_remote_now() here: the
            # caller triggers _bg_prime_single_pane (one pane, one SSH
            # round-trip) instead of a second full sweep + poll.
        except Exception:
            try:
                from tree_navigator import get_remote_key_dispatcher as _g
                _g().dispatch(node, sock, pane_id, payload[1])
            except Exception:
                pass
        return
    try:
        from magic.tree_navigator import get_local_key_dispatcher
        get_local_key_dispatcher().dispatch(sock, pane_id, payload)
        _mux_telem(
            "trix_mux", "send_keys", "dispatch",
            socket=str(sock or ""), target=str(pane_id),
            detail={"node": "local", "via": "dispatcher", "kind": payload[0] if payload else "keys"},
        )
    except Exception:
        try:
            from tree_navigator import get_local_key_dispatcher as _g
            _g().dispatch(sock, pane_id, payload)
        except Exception:
            pass


def _enter_mux_passthrough(app, st: Dict[str, Any], row: Dict[str, Any]) -> bool:
    if row.get("dead"):
        try:
            app.set_status(
                f"Pane {row.get('pane_id', '')} is dead — [x] kill or [r] respawn")
            app.mark_dirty()
        except Exception:
            pass
        return False
    old = st.get("idx", 0)
    target_k = (row.get("node", "local"), row.get("socket", "default"), row.get("pane_id"))
    st["idx"] = next((i for i, r in enumerate(st.get("rows", []))
                      if (r.get("node", "local"), r.get("socket", "default"), r.get("pane_id")) == target_k),
                     st.get("idx", 0))
    if st.get("idx", 0) != old:
        try:
            _on_focus_changed(app)
        except Exception:
            pass
    try:
        _select_row_pane(app, row)
    except Exception:
        pass
    st["focused_mode"] = True
    st["pass"] = True
    # Auto-fit focused pane to card dims so full-screen TUIs don't clip
    try:
        _apply_single_viewport(app, st, row)
    except Exception:
        pass
    try:
        r_node, _ = _row_target(app, row)
        if _is_relayed_node(app, r_node):
            app.set_status(
                f"Mux PASSTHROUGH → {row.get('session')}:{row.get('wname')} "
                f"[RELAYED: Enter for 1x RTT Attach | Double-Esc exit]")
        else:
            app.set_status(f"Mux PASSTHROUGH → {row.get('session')}:{row.get('wname')} "
                           f"({row.get('pane_id')}) [Double-Esc/Ctrl+]]")
        app.mark_dirty()
    except Exception:
        pass
    return True


def handle_mouse(app, btn: int, x: int, y: int, is_press: bool) -> bool:
    """Mouse for the mux grid. Returns True (consumed) when mux is on."""
    st = _mux_state(app)
    if not st.get("on"):
        return False
    now = time.monotonic()
    # Wheel: always scroll history of the active pane (never cycle cards/windows).
    if btn in (64, 65) or (btn & 64):
        wdir = btn & 3
        if wdir in (0, 1):
            cur_off = int(st.get("scroll_offset", 0) or 0)
            _, _, cur_p = _cur_pane(app)
            cur_k = (
                ((cur_p.get("node") or "local"),
                 (cur_p.get("socket") or "default"),
                 (cur_p.get("pane_id") or ""))
                if cur_p else None
            )
            can_forward = bool(
                st.get("pass")
                or getattr(app, "fullscreen_preview", False)
                or st.get("max_zoom")
            )
            is_alt_zero = (cur_p is not None and cur_off == 0 and st.get("_scroll_max_zero") == cur_k)
            if not is_alt_zero and can_forward and cur_p and cur_off == 0:
                try:
                    from magic.tree_navigator import pane_is_fullscreen_tui as _is_ftui
                    if _is_ftui(
                        cur_p.get("node") or "local",
                        cur_p.get("socket") or "default",
                        cur_p.get("session") or "",
                        cur_p.get("pane_id") or "",
                    ):
                        is_alt_zero = True
                except Exception:
                    pass
            if can_forward and is_alt_zero:
                payload = ("keys", ["PPage" if wdir == 0 else "NPage"])
                try:
                    from magic.tree_navigator import pane_mouse_scroll_info as _pm_info
                    sgr_m, any_m, std_m, pw, ph = _pm_info(
                        cur_p.get("node") or "local",
                        cur_p.get("socket") or "default",
                        cur_p.get("session") or "",
                        cur_p.get("pane_id") or "",
                    )
                    px = max(1, min(pw, x))
                    py = max(1, min(ph, y - 1))
                    if sgr_m:
                        payload = ("literal", f"\x1b[<{64 + wdir};{px};{py}M")
                    elif any_m or std_m:
                        payload = ("literal", f"\x1b[M{chr(32 + 64 + wdir)}{chr(32 + min(223, px))}{chr(32 + min(223, py))}")
                except Exception:
                    pass
                _mux_send(app, cur_p["pane_id"], payload, cur=cur_p)
                try:
                    app._pt_recheck_at = now + 0.03
                except Exception:
                    pass
            else:
                delta = 3 if wdir == 0 else -3
                soff = max(0, cur_off + delta)
                st["scroll_offset"] = soff
                if soff == 0:
                    st.pop("_scroll_cache", None)
            try:
                app.mark_dirty()
            except Exception:
                pass
        return True
    if btn & 32:
        return True
    if not is_press:
        return True
    if is_menu_open is not None and handle_menu_mouse is not None and is_menu_open(st):
        consumed, action = handle_menu_mouse(st, btn, x, y, is_press)
        if action:
            _dispatch_menu_action(app, st, action)
        try:
            app.mark_dirty()
        except Exception:
            pass
        if consumed:
            return True
    if st.get("help_open"):
        st["help_open"] = False
        try:
            app.mark_dirty()
        except Exception:
            pass
        return True
    # Header pills live on y == 1.
    if y == 1:
        for pid, _y0, xa, xb in st.get("header_pills", []):
            if xa <= x <= xb:
                if pid == "exit":
                    toggle(app)
                elif pid == "max_zoom":
                    st["max_zoom"] = False
                    try:
                        app.set_status("Mux: grid restored")
                        app.mark_dirty()
                    except Exception:
                        pass
                elif pid == "page":
                    tp = max(1, int(st.get("total_pages", 1) or 1))
                    pi = int(st.get("page_idx", 0) or 0)
                    mid = (xa + xb) // 2
                    st["page_override"] = max(0, min(tp - 1, pi + (-1 if x <= mid else 1)))
                    try:
                        app.mark_dirty()
                    except Exception:
                        pass
                elif pid in ("view", "scope", "sort", "awm") and open_header_popover is not None:
                    rows = st.get("rows", [])
                    cur = rows[st.get("idx", 0)] if rows else None
                    try:
                        from magic.trix_columns import col2_sort_label as _c2_s_lbl
                        _sort_lbl = _c2_s_lbl((getattr(app, "_col_sort", {}) or {}).get(1, ""))
                    except Exception:
                        _sort_lbl = "Newest"
                    open_header_popover(
                        st, pid, xa,
                        layouts=_MUX_LAYOUTS,
                        cur_layout=st.get("layout", "tile"),
                        all_view=bool(st.get("all_view", False)),
                        sort_label=_sort_lbl,
                        awm_layout=(cur or {}).get("wlayout") or "tile-left",
                        mwfact=int(st["mwfact_override"]) if st.get("mwfact_override") is not None else int((cur or {}).get("mwfact", 60) or 60),
                        nmaster=int(st.get("nmaster", 1) or 1),
                        lock_master=bool(st.get("lock_master", False)),
                        compact_mode=bool(st.get("compact_mode", False)),
                    )
                    try:
                        app.mark_dirty()
                    except Exception:
                        pass
                elif pid == "scope":
                    st["all_view"] = not st.get("all_view", True)
                    st["built_at"] = 0.0
                    st["needs_prime"] = True
                    try:
                        app.set_status(
                            "Mux scope: ALL FLEET" if st["all_view"] else "Mux scope: CURSOR SCOPED"
                        )
                        app.mark_dirty()
                    except Exception:
                        pass
                elif pid == "xform":
                    try:
                        if btn == 2:
                            st["focus_weighted"] = not st.get("focus_weighted", True)
                            try:
                                app.set_status(
                                    "Mux PTY mode: %s" % (
                                        "FOCUS" if st["focus_weighted"] else "ALL"))
                                app.mark_dirty()
                            except Exception:
                                pass
                            if st.get("transforms") or st.get("auto_transform"):
                                apply_viewport_transforms(app)
                        elif st.get("transforms"):
                            retire_transforms(app)
                        else:
                            apply_viewport_transforms(app)
                    except Exception:
                        pass
                elif pid == "xmode":
                    try:
                        if btn == 2:
                            st["focus_weighted"] = not st.get("focus_weighted", True)
                            if st.get("transforms") or st.get("auto_transform"):
                                apply_viewport_transforms(app)
                        elif st.get("transforms"):
                            retire_transforms(app)
                        else:
                            apply_viewport_transforms(app)
                        try:
                            app.set_status(
                                "Mux PTY mode: %s" % (
                                    "FOCUS" if st.get("focus_weighted") else "ALL"))
                            app.mark_dirty()
                        except Exception:
                            pass
                    except Exception:
                        pass
                elif pid == "help":
                    st["help_open"] = True
                    try:
                        app.mark_dirty()
                    except Exception:
                        pass
                elif pid == "mode":
                    rows = st.get("rows", [])
                    cur = rows[st.get("idx", 0)] if rows else None
                    if st.get("pass"):
                        _flush_mux_passthrough(app, st, cur)
                        st.pop("pass", None)
                        try:
                            app.set_status(
                                "Mux FOCUSED" if st.get("focused_mode") else "Mux NORMAL"
                            )
                            app.mark_dirty()
                        except Exception:
                            pass
                    elif st.get("focused_mode"):
                        st["focused_mode"] = False
                        st["scroll_offset"] = 0
                        st.pop("_scroll_cache", None)
                        try:
                            app.set_status("Mux NORMAL")
                            app.mark_dirty()
                        except Exception:
                            pass
                    elif cur:
                        _enter_mux_passthrough(app, st, cur)
                elif pid == "view":
                    cur_l = st.get("layout", "tile")
                    new_l = (_MUX_LAYOUTS[(_MUX_LAYOUTS.index(cur_l) + 1) % len(_MUX_LAYOUTS)]
                             if cur_l in _MUX_LAYOUTS else "tile")
                    _set_mux_layout(app, st, new_l)
                elif pid == "sort":
                    if hasattr(app, "_cycle_col_sort"):
                        app._cycle_col_sort(1)
                        st["_last_sort_mode"] = None
                        try:
                            app.mark_dirty()
                        except Exception:
                            pass
                elif pid == "awm":
                    rows = st.get("rows", [])
                    cur = rows[st.get("idx", 0)] if rows else None
                    wid = (cur or {}).get("window_id", "")
                    mux_cmd(app, "cycle-layout", "forward", wid, _cur=cur) if wid else mux_cmd(app, "layout-all", _cur=cur)
                    st["built_at"] = 0.0
                    try:
                        app.set_status("Mux: cycle-layout")
                        app.mark_dirty()
                    except Exception:
                        pass
                return True
    # Cards.
    for x0, y0, x1, y1, row_idx in st.get("hit_rects", []):
        if x0 <= x <= x1 and y0 <= y <= y1:
            rows = st.get("rows", [])
            if not (0 <= row_idx < len(rows)):
                return True
            row = rows[row_idx]
            if btn == 2:  # right-click: open card context menu (Passthrough is item #1)
                if open_card_context_menu is not None:
                    open_card_context_menu(st, row, row_idx, x, y)
                    try:
                        app.mark_dirty()
                    except Exception:
                        pass
                else:
                    _enter_mux_passthrough(app, st, row)
                return True
            if y == y0 and hit_card_titlebar_button is not None:
                btn_hit = hit_card_titlebar_button(x0, y0, x1 - x0 + 1, x, y)
                if btn_hit == "star":
                    _mk = _row_key(row)
                    if _mk[2]:
                        st["master_key"] = _mk
                        _record_scope_pref(st, master_key=_mk)
                    if row.get("window_id"):
                        _select_row_pane(app, row)
                        mux_cmd(app, "swap-master", row["window_id"], _cur=row)
                    app.mark_dirty()
                    return True
                if btn_hit == "zoom":
                    st["idx"] = row_idx
                    st["max_zoom"] = not bool(st.get("max_zoom"))
                    if st["max_zoom"]:
                        _apply_single_viewport(app, st, row)
                    app.mark_dirty()
                    return True
                if btn_hit == "menu" and open_card_context_menu is not None:
                    open_card_context_menu(st, row, row_idx, x, y)
                    app.mark_dirty()
                    return True
            # Left-click: double-click attaches, single-click focuses + promotes to larger slot.
            _last_pos = st.get("last_click_pos")
            _same_spot = (
                isinstance(_last_pos, tuple)
                and len(_last_pos) == 2
                and abs(_last_pos[0] - x) <= 2
                and abs(_last_pos[1] - y) <= 1
            )
            _dbl_idx = st.get("last_click_idx", -1)
            if (_dbl_idx >= 0
                    and (row_idx == _dbl_idx or _same_spot)
                    and (now - st.get("last_click_ts", 0.0)) < 0.55):
                _target_row = rows[_dbl_idx] if 0 <= _dbl_idx < len(rows) else row
                st["last_click_idx"] = -1
                st.pop("last_click_pos", None)
                mod = getattr(app, "_mux_click_mod", "")
                if mod in ("alt", "ctrl"):
                    _enter_mux_passthrough(app, st, _target_row)
                else:
                    try:
                        _mux_enter_row(app, _target_row)
                    except Exception:
                        pass
                return True
            old_click = st.get("idx", 0)
            st["idx"] = row_idx
            st["focused_mode"] = True
            _mk = (
                row.get("node", "local") or "local",
                row.get("socket", "default") or "default",
                row.get("pane_id", "") or "",
            )
            _master_changed = bool(
                not st.get("lock_master", False)
                and _mk[2]
                and st.get("master_key") != _mk
            )
            if _mk[2] and not st.get("lock_master", False):
                st["master_key"] = _mk
                _record_scope_pref(st, master_key=_mk)
            if row_idx != old_click or _master_changed:
                st["scroll_offset"] = 0
                st.pop("_scroll_cache", None)
                try:
                    _on_focus_changed(app)
                except Exception:
                    pass
            try:
                _select_row_pane(app, row)
            except Exception:
                pass
            st["last_click_idx"] = row_idx
            st["last_click_ts"] = now
            st["last_click_pos"] = (x, y)
            try:
                app.set_status(f"Mux FOCUSED → {row.get('session')}:{row.get('wname')} "
                               f"({row.get('pane_id')}) [Wheel history · Esc Normal]")
                app.mark_dirty()
            except Exception:
                pass
            return True
    return True


def _mux_enter_row(app, cur) -> None:
    """Switch the invoking viewer to the highlighted row, then exit.

    - Remote rows: open a local tmux window running ssh onto the node
      (inside $TMUX), or focus+attach via the fleet target contract.
    - Inside tmux (or TRIX_BASE_CLIENT set): steer via switch-client.
    - Outer TUI ($TMUX unset): focus + action_attach for a real attach.
    """
    node, sock = _row_target(app, cur)
    base = (os.environ.get("TRIX_BASE_CLIENT") or "").strip()
    in_tmux = bool(os.environ.get("TMUX"))

    st = _mux_state(app)
    st.pop("pass", None)
    _clear_visible_subscriptions(st)
    try:
        retire_transforms(app, silent=True, async_restore=True)
    except Exception:
        pass
    st["on"] = False
    try:
        app.fullscreen_preview = st.get("prev_fullscreen", False)
    except Exception:
        pass

    if node != "local":
        if cur.get("window_id"):
            _rcmd = ["resize-window", "-A", "-t", cur["window_id"],
                     ";", "set-window-option", "-u", "-t", cur["window_id"], "window-size",
                     ";", "set-window-option", "-u", "-t", cur["window_id"], "@trix_xform"]
            if not _send_control_cmd(node, sock, _rcmd):
                _run_remote(node, sock, _rcmd)
        sock_flag = ("-S ~/.config/tmux/sockets/%s" % sock
                     if sock and sock != "default" else "")
        # Dedicated no-mux SSH lane for interactive attach: background
        # sweeps share the ControlMaster bulk socket, and on a DERP
        # relay their capture-pane dumps head-of-line-block live keys.
        ssh_attach = ("ssh -tt -o ControlMaster=no -o ControlPath=none "
                      "-o ServerAliveInterval=10 -o ServerAliveCountMax=3 "
                      "-o IPQoS=lowdelay -o Compression=no %s "
                      "\"exec tmux -u %s attach -t =%s || exec tmux -u attach -t =%s\""
                      % (shlex.quote(node), sock_flag, shlex.quote(cur["session"]), shlex.quote(cur["session"])))
        if in_tmux or base:
            try:
                subprocess.run(["tmux", "new-window", "-n",
                                "mux:%s" % cur["session"], ssh_attach],
                               capture_output=True, timeout=5.0)
            except Exception:
                pass
            try:
                app.set_status(f"Mux: ssh → {node}:{sock} [X] reopen")
                app.mark_dirty()
            except Exception:
                pass
            return
        if hasattr(app, "action_attach"):
            if hasattr(app, "_focus_target"):
                app._focus_target(
                    f"{node}:{sock}:{cur['session']}:{cur['pane_id']}")
            app.action_attach()
            return
        return

    if not in_tmux and not base and hasattr(app, "action_attach"):
        if cur.get("window_id"):
            _run(sock, ["resize-window", "-A", "-t", cur["window_id"]])
            _run(sock, ["set-window-option", "-u", "-t", cur["window_id"], "window-size"])
            _run(sock, ["set-window-option", "-u", "-t", cur["window_id"], "@trix_xform"])
        if hasattr(app, "_focus_target"):
            app._focus_target(f"{node}:{sock}:{cur['session']}:{cur['pane_id']}")
        app.action_attach()
        return

    if cur.get("window_id"):
        _run(sock, ["resize-window", "-A", "-t", cur["window_id"]])
        _run(sock, ["set-window-option", "-u", "-t", cur["window_id"], "window-size"])
        _run(sock, ["set-window-option", "-u", "-t", cur["window_id"], "@trix_xform"])
        mk = st.get("master_key")
        if isinstance(mk, tuple) and len(mk) == 3 and mk[0] == "local" and mk[1] == sock and mk[2]:
            same_win = any(
                (r.get("node", "local") or "local") == "local"
                and (r.get("socket", sock) or "default") == sock
                and r.get("window_id") == cur.get("window_id")
                and r.get("pane_id") == mk[2]
                for r in (st.get("rows") or [])
            )
            if same_win or mk[2] == cur.get("pane_id"):
                _run(sock, ["set-window-option", "-t", cur["window_id"], "@master_pane_id", mk[2]])

    if os.environ.get("TRIX_MUX_POPUP") == "1":
        cmd = _base_cmd(sock)
        sess_t = f"={cur['session']}" if cur.get("session") else ""
        chain: List[str] = []
        if sess_t:
            if base:
                chain += ["switch-client", "-c", base, "-t", sess_t]
            else:
                chain += ["switch-client", "-t", sess_t]
        if cur.get("window_id"):
            if chain:
                chain.append(";")
            chain += ["select-window", "-t", cur["window_id"]]
        if cur.get("pane_id"):
            if chain:
                chain.append(";")
            chain += ["select-pane", "-t", cur["pane_id"]]
        if chain:
            try:
                subprocess.run(cmd + chain, capture_output=True, timeout=2.0)
            except Exception:
                pass
        try:
            app.running = False
        except Exception:
            pass
        return

    target = f"={cur['session']}"
    if cur.get("window_id"):
        try:
            widx = _run(sock, ["display-message", "-p", "-t",
                               cur["window_id"], "#{window_index}"]).strip()
        except Exception:
            widx = ""
        if widx and widx.isdigit():
            target = f"{target}:{widx}"
    cmd = _base_cmd(sock)
    try:
        from magic.mobility import _ensure_tmux_status_bar
        _ensure_tmux_status_bar(cmd, f"={cur['session']}")
    except Exception:
        pass
    if base:
        subprocess.run(cmd + ["switch-client", "-c", base, "-t", target],
                       capture_output=True, timeout=2.0)
    else:
        subprocess.run(cmd + ["switch-client", "-t", target],
                       capture_output=True, timeout=2.0)
    try:
        subprocess.run(cmd + ["select-pane", "-t", cur["pane_id"]],
                       capture_output=True, timeout=2.0)
    except Exception:
        pass
    try:
        app.set_status(f"Mux: viewing {target} [X] reopen")
        app.mark_dirty()
    except Exception:
        pass


def _sync_idx_to_tmux(app) -> None:
    """After directional focus moves, point idx at tmux's active pane."""
    try:
        out = _tmux(app, "display-message", "-p", "#{pane_id}")
        pid = (out or "").strip()
        if not pid:
            return
        st = _mux_state(app)
        old = st.get("idx", 0)
        for i, r in enumerate(st.get("rows", [])):
            if r.get("pane_id") == pid:
                st["idx"] = i
                break
        if st.get("idx", 0) != old:
            try:
                _on_focus_changed(app)
            except Exception:
                pass
        app.mark_dirty()
    except Exception:
        pass
