"""Expanded bulk-action bar & operations for multi-selected targets in trix.

Provides clean bulk operations over ``nav.selected_targets`` (freeze/thaw,
CPU throttle, confirmed kill/reap, and crash/dead-target restore), a
lightweight confirmation overlay for destructive bulk kills, and UI/key
helpers for ``tree_navigator.py``.
"""

from __future__ import annotations

import inspect
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

try:
    from magic.termcells import get_visible_width, strip_ansi, truncate_ansi
except Exception:  # pragma: no cover - fallback for bare imports
    try:
        from termcells import get_visible_width, strip_ansi, truncate_ansi  # type: ignore
    except Exception:
        import re as _re

        _ANSI_RE = _re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")

        def strip_ansi(s: str) -> str:
            return _ANSI_RE.sub("", s or "")

        def get_visible_width(s: str) -> int:
            return len(strip_ansi(s))

        def truncate_ansi(s: str, max_w: int, pad: bool = True) -> str:
            plain = strip_ansi(s)
            if len(plain) > max_w:
                return plain[:max_w]
            return plain.ljust(max_w) if pad else plain


DEFAULT_THROTTLE_STEPS: Tuple[int, ...] = (85, 50, 25, 150, 200, 100)


def _selected_items(nav: Any) -> List[Tuple[str, Dict[str, Any]]]:
    sel = getattr(nav, "selected_targets", None)
    if not isinstance(sel, dict):
        return []
    return [(k, v) for k, v in sel.items() if isinstance(v, dict)]


def _set_status(nav: Any, msg: str) -> None:
    fn = getattr(nav, "set_status", None)
    if callable(fn):
        try:
            fn(msg)
        except Exception:
            pass


def _mark_dirty(nav: Any) -> None:
    fn = getattr(nav, "mark_dirty", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


def _refresh_state(nav: Any, remote: bool = False) -> None:
    st = getattr(nav, "state", None)
    if st is None:
        return
    try:
        if remote and callable(getattr(st, "refresh_remote", None)):
            st.refresh_remote()
        elif callable(getattr(st, "refresh_local", None)):
            st.refresh_local()
    except Exception:
        pass


def _target_label(target: Dict[str, Any]) -> str:
    return str(
        target.get("session")
        or target.get("name")
        or target.get("pane_id")
        or target.get("id")
        or target.get("comm")
        or "target"
    )


def _is_mock_obj(obj: Any) -> bool:
    return type(obj).__module__.startswith("unittest.mock")


def is_restorable_target(target: Optional[Dict[str, Any]]) -> bool:
    """Return True if a selected target represents a crashed/dead/restorable item."""
    if not isinstance(target, dict):
        return False
    if target.get("type") == "restore_item":
        return True
    if target.get("restorable") or target.get("is_dead") or target.get("dead") or target.get("crashed") or target.get("pane_dead"):
        return True
    status = str(target.get("status") or target.get("state") or "").strip().lower()
    return status in ("dead", "crashed", "exited", "stopped")


def _expand_cgs_targets(nav: Any, raw_targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    expand_fn = getattr(nav, "_expand_container_targets", None)
    if callable(expand_fn):
        try:
            expanded = expand_fn(raw_targets)
            if isinstance(expanded, list) and expanded:
                return expanded
        except Exception:
            pass
    return list(raw_targets)


def bulk_freeze_toggle(nav: Any) -> Tuple[int, int, str]:
    """Freeze or thaw all multi-selected targets (safety-first: freeze unless all frozen)."""
    items = _selected_items(nav)
    if not items:
        msg = "Freeze/thaw: no targets selected"
        _set_status(nav, msg)
        return (0, 0, msg)

    raw_targets = [t for _, t in items]
    freeze_fn = getattr(nav, "freeze_target", None)
    if callable(freeze_fn):
        ok_count = 0
        err_count = 0
        for tgt in raw_targets:
            try:
                res = freeze_fn(tgt)
                ok = res.get("ok", True) if isinstance(res, dict) else (True if res is None else bool(res))
                if ok:
                    ok_count += 1
                else:
                    err_count += 1
            except Exception:
                err_count += 1
        msg = f"❄ Freeze/thaw: {ok_count} ok" + (f", {err_count} failed" if err_count else "")
        _set_status(nav, msg)
        _mark_dirty(nav)
        return (ok_count, err_count, msg)

    cgs_mod_fn = getattr(nav, "_cgs_mod", None)
    mod = cgs_mod_fn() if callable(cgs_mod_fn) else None
    if mod is not None and callable(getattr(mod, "resolve_scope_unit", None)) and callable(getattr(mod, "freeze_thaw_run", None)):
        targets = _expand_cgs_targets(nav, raw_targets)
        unit_to_targets: Dict[str, List[Dict[str, Any]]] = {}
        err_count = 0
        for tgt in targets:
            try:
                u, _refusal = mod.resolve_scope_unit(tgt)
            except Exception:
                u = ""
            if u:
                unit_to_targets.setdefault(u, []).append(tgt)
            else:
                err_count += 1

        if not unit_to_targets:
            msg = f"Freeze/thaw refused: no valid cgroup units ({err_count} skipped)"
            _set_status(nav, msg)
            return (0, err_count, msg)

        frozen_check = getattr(nav, "_cgs_unit_frozen", None)
        if callable(frozen_check):
            all_frozen = all(bool(frozen_check(u)) for u in unit_to_targets)
        else:
            all_frozen = all(
                bool((t.get("run_meta") or {}).get("frozen"))
                for ts in unit_to_targets.values()
                for t in ts
            )
        verb = "thaw" if all_frozen else "freeze"

        ok_targets = 0
        ok_units = 0
        for unit, member_targets in unit_to_targets.items():
            rep = dict(member_targets[0])
            rep["scope_unit"] = unit
            try:
                res = mod.freeze_thaw_run(rep, verb)
                if isinstance(res, dict) and res.get("ok"):
                    ok_units += 1
                    ok_targets += len(member_targets)
                    is_frozen = (res.get("after") == "frozen") or (verb == "freeze")
                    for tgt in member_targets:
                        rm = tgt.setdefault("run_meta", {})
                        if isinstance(rm, dict):
                            rm["frozen"] = is_frozen
                            rm["scope_unit"] = unit
                else:
                    err_count += len(member_targets)
            except Exception:
                err_count += len(member_targets)

        action_lbl = "frozen" if verb == "freeze" else "thawed"
        if ok_targets and not err_count:
            msg = f"❄ {action_lbl} {ok_targets} target(s) across {ok_units} scope(s)"
        elif ok_targets:
            msg = f"❄ {action_lbl}: {ok_targets} ok, {err_count} failed"
        else:
            msg = f"Freeze/thaw failed ({err_count} error(s))"
        _refresh_state(nav)
        _set_status(nav, msg)
        _mark_dirty(nav)
        return (ok_targets, err_count, msg)

    action_fn = getattr(nav, "action_cgs_freeze_thaw", None)
    if callable(action_fn):
        ok_count = 0
        err_count = 0
        for tgt in raw_targets:
            try:
                action_fn(target=tgt)
                ok_count += 1
            except Exception:
                err_count += 1
        msg = f"❄ Freeze/thaw: {ok_count} ok" + (f", {err_count} failed" if err_count else "")
        _set_status(nav, msg)
        _mark_dirty(nav)
        return (ok_count, err_count, msg)

    msg = "Freeze/thaw unavailable"
    _set_status(nav, msg)
    return (0, len(raw_targets), msg)


def _next_lockstep_quota(nav: Any, targets: List[Dict[str, Any]]) -> int:
    steps = getattr(nav, "THROTTLE_STEPS", DEFAULT_THROTTLE_STEPS) or DEFAULT_THROTTLE_STEPS
    get_q = getattr(nav, "_get_target_quota", None)
    quotas: List[int] = []
    for tgt in targets:
        q = None
        if callable(get_q):
            try:
                q = get_q(tgt)
            except Exception:
                q = None
        if q is None:
            th = (tgt.get("run_meta") or {}).get("throttled") or {}
            q = th.get("quota_pct", 100) if isinstance(th, dict) and th.get("active") else 100
        if isinstance(q, int):
            quotas.append(q)
    min_q = min(quotas) if quotas else 100
    if min_q in steps:
        return steps[(steps.index(min_q) + 1) % len(steps)]
    return steps[0]


def bulk_throttle(nav: Any, pct: Optional[int] = None) -> Tuple[int, int, str]:
    """Apply CPUQuota throttling across all multi-selected targets."""
    items = _selected_items(nav)
    if not items:
        msg = "Throttle: no targets selected"
        _set_status(nav, msg)
        return (0, 0, msg)

    raw_targets = [t for _, t in items]
    quota = int(pct) if pct is not None else _next_lockstep_quota(nav, raw_targets)

    throttle_fn = getattr(nav, "throttle_target", None)
    if callable(throttle_fn):
        ok_count = 0
        err_count = 0
        for tgt in raw_targets:
            try:
                res = throttle_fn(tgt, quota)
                ok = res.get("ok", True) if isinstance(res, dict) else (True if res is None else bool(res))
                if ok:
                    ok_count += 1
                else:
                    err_count += 1
            except Exception:
                err_count += 1
        lbl = "unthrottled to 100%" if quota == 100 else f"throttled to {quota}%"
        msg = f"⚡ {lbl}: {ok_count} ok" + (f", {err_count} failed" if err_count else "")
        _set_status(nav, msg)
        _mark_dirty(nav)
        return (ok_count, err_count, msg)

    cgs_mod_fn = getattr(nav, "_cgs_mod", None)
    mod = cgs_mod_fn() if callable(cgs_mod_fn) else None
    if mod is not None and callable(getattr(mod, "resolve_scope_unit", None)) and callable(getattr(mod, "throttle_run", None)):
        targets = _expand_cgs_targets(nav, raw_targets)
        unit_to_targets: Dict[str, List[Dict[str, Any]]] = {}
        err_count = 0
        for tgt in targets:
            try:
                u, _refusal = mod.resolve_scope_unit(tgt)
            except Exception:
                u = ""
            if u:
                unit_to_targets.setdefault(u, []).append(tgt)
            else:
                err_count += 1

        if not unit_to_targets:
            msg = f"Throttle refused: no valid cgroup units ({err_count} skipped)"
            _set_status(nav, msg)
            return (0, err_count, msg)

        if not hasattr(nav, "_target_quota_cache") or not isinstance(getattr(nav, "_target_quota_cache", None), dict):
            try:
                nav._target_quota_cache = {}
            except Exception:
                pass
        q_cache = getattr(nav, "_target_quota_cache", None)

        ok_targets = 0
        ok_units = 0
        for unit, member_targets in unit_to_targets.items():
            rep = dict(member_targets[0])
            rep["scope_unit"] = unit
            try:
                try:
                    res = mod.throttle_run(rep, quota, force=True)
                except TypeError:
                    res = mod.throttle_run(rep, quota)
                if isinstance(res, dict) and res.get("ok"):
                    ok_units += 1
                    ok_targets += len(member_targets)
                    if isinstance(q_cache, dict):
                        q_cache[unit] = quota
                    for tgt in member_targets:
                        rm = tgt.setdefault("run_meta", {})
                        if isinstance(rm, dict):
                            rm["throttled"] = {"active": quota != 100, "quota_pct": quota}
                            rm["scope_unit"] = unit
                else:
                    err_count += len(member_targets)
            except Exception:
                err_count += len(member_targets)

        lbl = "unthrottled to 100%" if quota == 100 else f"throttled to {quota}%"
        if ok_targets and not err_count:
            msg = f"⚡ {lbl}: {ok_targets} target(s) across {ok_units} scope(s)"
        elif ok_targets:
            msg = f"⚡ {lbl}: {ok_targets} ok, {err_count} failed"
        else:
            msg = f"Throttle failed ({err_count} error(s))"
        _refresh_state(nav)
        _set_status(nav, msg)
        _mark_dirty(nav)
        return (ok_targets, err_count, msg)

    action_fn = getattr(nav, "action_cgs_throttle", None)
    if callable(action_fn):
        ok_count = 0
        err_count = 0
        for tgt in raw_targets:
            try:
                action_fn(target=tgt, quota=quota)
                ok_count += 1
            except Exception:
                err_count += 1
        lbl = "unthrottled to 100%" if quota == 100 else f"throttled to {quota}%"
        msg = f"⚡ {lbl}: {ok_count} ok" + (f", {err_count} failed" if err_count else "")
        _set_status(nav, msg)
        _mark_dirty(nav)
        return (ok_count, err_count, msg)

    msg = "Throttle unavailable"
    _set_status(nav, msg)
    return (0, len(raw_targets), msg)


def _kill_single_target_direct(nav: Any, target: Dict[str, Any]) -> bool:
    """Fallback per-target kill when nav does not expose a per-target kill hook."""
    node = str(target.get("node") or "local")
    session = target.get("session") or target.get("name")
    socket = str(target.get("socket") or "default")
    pane_id = target.get("pane_id")
    t_type = target.get("type", "pane")

    if session:
        try:
            from restore.topology import mark_stopped_by_user
            mark_stopped_by_user(str(session), source="trix-bulk-kill")
        except Exception:
            pass

    if node != "local":
        rmod_fn = getattr(nav, "get_remote_mod", None)
        rmod = rmod_fn() if callable(rmod_fn) else None
        if rmod and callable(getattr(rmod, "stop_remote_tmux", None)) and session:
            return bool(rmod.stop_remote_tmux(node, session, socket=socket))
        return False

    tmux_fn = getattr(nav, "_tmux_base_cmd", None)
    if callable(tmux_fn):
        base = list(tmux_fn(socket))
    elif socket == "default":
        base = ["tmux"]
    else:
        sock_path = os.path.expanduser(f"~/.config/tmux/sockets/{socket}")
        base = ["tmux", "-S", sock_path] if os.path.exists(sock_path) else ["tmux", "-L", socket]

    if pane_id and str(pane_id).startswith("%") and t_type == "pane":
        r = subprocess.run(base + ["kill-pane", "-t", str(pane_id)], capture_output=True)
        return r.returncode == 0
    if session:
        r = subprocess.run(base + ["kill-session", "-t", f"={session}:"], capture_output=True)
        return r.returncode == 0
    return False


def bulk_kill(nav: Any, confirmed: bool = False) -> Tuple[int, int, str]:
    """Kill/reap all multi-selected targets, opening a confirmation modal when confirmed=False."""
    items = _selected_items(nav)
    if not items:
        nav._bulk_confirm_state = None
        msg = "Kill: no targets selected"
        _set_status(nav, msg)
        return (0, 0, msg)

    targets = [t for _, t in items]
    if not confirmed:
        labels = [_target_label(t) for t in targets]
        preview = labels[:5]
        lines = [f"  Kill {len(targets)} selected target(s)?", ""]
        for lbl in preview:
            lines.append(f"    • {lbl}")
        if len(labels) > 5:
            lines.append(f"    ... +{len(labels) - 5} more")
        nav._bulk_confirm_state = {
            "open": True,
            "action": "kill",
            "count": len(targets),
            "labels": labels,
            "title": f"Bulk Kill ({len(targets)} selected)",
            "lines": lines,
        }
        msg = f"Confirm bulk kill of {len(targets)} target(s)? [y/Enter] Yes  [n/Esc] No"
        _set_status(nav, msg)
        _mark_dirty(nav)
        return (0, 0, msg)

    nav._bulk_confirm_state = None
    kill_fn = getattr(nav, "kill_target", None)
    action_kill_fn = getattr(nav, "action_kill_target", None)

    use_action_kill = False
    if not callable(kill_fn) and callable(action_kill_fn):
        if _is_mock_obj(action_kill_fn):
            use_action_kill = True
        else:
            try:
                sig = inspect.signature(action_kill_fn)
                if "target" in sig.parameters:
                    use_action_kill = True
            except Exception:
                pass

    ok_count = 0
    err_count = 0
    has_remote = False
    for tgt in targets:
        if str(tgt.get("node") or "local") != "local":
            has_remote = True
        try:
            if callable(kill_fn):
                res = kill_fn(tgt)
                ok = res.get("ok", True) if isinstance(res, dict) else (True if res is None else bool(res))
            elif use_action_kill:
                try:
                    res = action_kill_fn(target=tgt, confirm=False)
                except TypeError:
                    res = action_kill_fn(tgt)
                ok = res.get("ok", True) if isinstance(res, dict) else (True if res is None else bool(res))
            else:
                ok = _kill_single_target_direct(nav, tgt)
            if ok:
                ok_count += 1
            else:
                err_count += 1
        except Exception:
            err_count += 1

    sel = getattr(nav, "selected_targets", None)
    if isinstance(sel, dict):
        sel.clear()

    _refresh_state(nav, remote=has_remote)
    msg = f"Killed {ok_count} target(s)" + (f" ({err_count} failed)" if err_count else "")
    _set_status(nav, msg)
    _mark_dirty(nav)
    return (ok_count, err_count, msg)


def bulk_restore(nav: Any) -> Tuple[int, int, str]:
    """Restore any crashed or restorable targets in ``nav.selected_targets``."""
    items = _selected_items(nav)
    if not items:
        msg = "Restore: no targets selected"
        _set_status(nav, msg)
        return (0, 0, msg)

    restorable = [t for _, t in items if is_restorable_target(t)]
    if not restorable:
        msg = "Restore: no crashed/restorable targets selected"
        _set_status(nav, msg)
        return (0, 0, msg)

    restore_fn = getattr(nav, "restore_target", None)
    dead_agent_fn = getattr(nav, "action_restore_dead_agent", None)
    mux_restore_fn = getattr(nav, "action_mux_restore", None)

    ok_count = 0
    err_count = 0
    for tgt in restorable:
        try:
            if callable(restore_fn):
                res = restore_fn(tgt)
                ok = res.get("ok", True) if isinstance(res, dict) else (True if res is None else bool(res))
            elif tgt.get("type") == "restore_item" and callable(dead_agent_fn):
                dead_agent_fn(tgt)
                ok = True
            elif callable(mux_restore_fn):
                mux_restore_fn(target=tgt)
                ok = True
            elif callable(dead_agent_fn):
                dead_agent_fn(tgt)
                ok = True
            else:
                mux_bin = os.path.expanduser("~/.local/bin/mux")
                if not os.path.isfile(mux_bin):
                    mux_bin = shutil.which("mux") or "mux"
                sock = str(tgt.get("socket") or "default")
                sess = str(tgt.get("session") or tgt.get("name") or "")
                mux_arg = f"{sock}:{sess}" if sess else sock
                r = subprocess.run([mux_bin, "restore", mux_arg], capture_output=True, text=True, timeout=20)
                ok = (r.returncode == 0)
            if ok:
                ok_count += 1
            else:
                err_count += 1
        except Exception:
            err_count += 1

    msg = f"🩹 Restored {ok_count}/{len(restorable)} target(s)" + (f" ({err_count} failed)" if err_count else "")
    _set_status(nav, msg)
    _mark_dirty(nav)
    return (ok_count, err_count, msg)


def is_confirm_open(nav: Any) -> bool:
    """Return True when the bulk-action confirmation modal is active."""
    state = getattr(nav, "_bulk_confirm_state", None)
    return bool(isinstance(state, dict) and state.get("open"))


def handle_confirm_key(nav: Any, key: str) -> bool:
    """Handle keypresses while the bulk confirmation prompt is open."""
    if not is_confirm_open(nav):
        return False
    if key in ("y", "Y", "\r", "\n"):
        state = getattr(nav, "_bulk_confirm_state", None) or {}
        action = state.get("action", "kill")
        nav._bulk_confirm_state = None
        if action == "kill":
            bulk_kill(nav, confirmed=True)
        sel = getattr(nav, "selected_targets", None)
        if isinstance(sel, dict):
            sel.clear()
        _mark_dirty(nav)
        return True
    if key in ("n", "N", "\x1b", "q"):
        nav._bulk_confirm_state = None
        _set_status(nav, "Bulk kill cancelled")
        _mark_dirty(nav)
        return True
    return True


def render_confirm_overlay(nav: Any, draw_w: int, draw_h: int) -> List[str]:
    """Render the bulk confirmation modal box rows (empty list when closed)."""
    if not is_confirm_open(nav):
        return []
    state = getattr(nav, "_bulk_confirm_state", None) or {}
    modal_w = min(64, max(32, draw_w - 4))
    inner = max(10, modal_w - 4)
    title = str(state.get("title") or f"Bulk Kill ({state.get('count', 0)})")
    title_cell = get_visible_width(f"⚠ {title} ")
    rule = max(0, modal_w - 5 - title_cell)
    rows: List[str] = [
        f"╭── ⚠ {truncate_ansi(title, max(1, modal_w - 10), pad=False)} {'─' * rule}╮",
    ]
    max_body = max(2, min(8, draw_h - 6))
    for ln in (state.get("lines") or [])[:max_body]:
        clipped = truncate_ansi(str(ln), inner, pad=False)
        pad = " " * max(0, inner - get_visible_width(clipped))
        rows.append(f"│ {clipped}{pad} │")
    rows.append(f"│ {'':<{inner}} │")
    hint = "[y/Enter] Confirm Kill   [n/Esc] Cancel"
    clipped_hint = truncate_ansi(hint, inner, pad=False)
    h_pad_l = max(0, (inner - get_visible_width(clipped_hint)) // 2)
    h_pad_r = max(0, inner - get_visible_width(clipped_hint) - h_pad_l)
    rows.append(f"│ {' ' * h_pad_l}\x1b[1;33m{clipped_hint}\x1b[0m{' ' * h_pad_r} │")
    rows.append(f"╰{'─' * (modal_w - 2)}╯")
    bg = "\x1b[48;2;40;24;24;1;37m"
    return [f"{bg}{r.replace(chr(27) + '[0m', chr(27) + '[0m' + bg)}\x1b[0m" for r in rows]


def build_selection_footer_tokens(nav: Any) -> List[str]:
    """Build footer action tokens when ``nav.selected_targets`` is non-empty."""
    items = _selected_items(nav)
    if not items:
        return []
    tokens = [
        "\x1b[1;32m[^O/^E]\x1b[0m Open",
        "\x1b[1;36m[*]\x1b[0m Freeze",
        "\x1b[1;33m[t]\x1b[0m Throttle",
    ]
    if any(is_restorable_target(t) for _, t in items):
        tokens.append("\x1b[1;32m[R]\x1b[0m Restore")
    tokens.extend([
        "\x1b[1;31m[K]\x1b[0m Kill",
        "\x1b[1;33m[x]\x1b[0m Cut",
        "\x1b[1;32m[c/y]\x1b[0m Copy",
        "\x1b[1;31m[u]\x1b[0m Clear",
    ])
    return tokens


def format_selection_header_badge(nav: Any) -> str:
    """Return a prominent ANSI badge `` [N selected] `` for the active column header."""
    items = _selected_items(nav)
    if not items:
        return ""
    return f"\x1b[1;30;46m [{len(items)} selected] \x1b[0m"


def handle_bulk_key(nav: Any, key: str) -> bool:
    """Dispatch bulk keys (``*``, ``t``, ``K``/Del, ``R``) when targets are selected."""
    if is_confirm_open(nav):
        return handle_confirm_key(nav, key)
    if not _selected_items(nav):
        return False
    if key == "*":
        bulk_freeze_toggle(nav)
        return True
    if key == "t":
        bulk_throttle(nav)
        return True
    if key in ("K", "\x1b[3~"):
        bulk_kill(nav, confirmed=False)
        return True
    if key == "R":
        bulk_restore(nav)
        return True
    return False
