"""Layout, spatial navigation, compact card, and tmux materialization helpers for trix_mux."""

from __future__ import annotations

import inspect
import math
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

MUX_LAYOUTS: Tuple[str, ...] = (
    "tile",
    "center",
    "columns",
    "tile-top",
    "fair",
    "fleet",
    "max",
    "list",
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

Placement = Tuple[Dict[str, Any], int, int, int, int, bool, int]
HitRect = Tuple[int, int, int, int, int]


def _visible_width(s: str) -> int:
    return len(_ANSI_RE.sub("", s or ""))


def _find_row_idx(rows: Sequence[Dict[str, Any]], target: Optional[Dict[str, Any]]) -> Optional[int]:
    if target is None or not rows:
        return None
    for i, r in enumerate(rows):
        if r is target:
            return i
    for i, r in enumerate(rows):
        if r == target:
            return i
    return None


def _split_sizes(total: int, n: int, min_sz: int = 4) -> List[int]:
    """Divide `total` across `n` slots, keeping sums exact when total >= n."""
    if n <= 0:
        return []
    total = max(n, int(total))
    eff_min = min(min_sz, total // n) if total < n * min_sz else min_sz
    base = max(eff_min, total // n)
    rem = max(0, total - base * n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def _split_weighted_sizes(
    total: int,
    n: int,
    focus_idx: Optional[int],
    min_other: int,
    focus_ratio: float = 0.52,
) -> List[int]:
    """Divide `total` across `n` slots, giving `focus_idx` a larger share when space allows."""
    if n <= 0:
        return []
    if n == 1 or focus_idx is None or not (0 <= focus_idx < n):
        return _split_sizes(total, n, min_sz=min_other)
    equal = total // n
    target_focus = max(equal + 2, int(round(total * focus_ratio)))
    max_focus = total - (n - 1) * min_other
    if max_focus <= equal:
        return _split_sizes(total, n, min_sz=min_other)
    focus_sz = min(target_focus, max_focus)
    if focus_sz <= equal:
        return _split_sizes(total, n, min_sz=min_other)
    others = _split_sizes(total - focus_sz, n - 1, min_sz=min_other)
    out: List[int] = []
    oi = 0
    for i in range(n):
        if i == focus_idx:
            out.append(focus_sz)
        else:
            out.append(others[oi])
            oi += 1
    return out


def paginate_rows(
    rows: List[Dict[str, Any]],
    cur: Optional[Dict[str, Any]],
    cap: int,
    page_override: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Return `(visible_slice, page_idx_0based, total_pages)` keeping `cur` visible unless overridden."""
    cap = max(1, int(cap))
    if not rows:
        return ([], 0, 1)
    total_pages = max(1, math.ceil(len(rows) / cap))
    if page_override is not None:
        page_idx = max(0, min(total_pages - 1, int(page_override)))
    else:
        cur_idx = _find_row_idx(rows, cur)
        page_idx = (cur_idx // cap) if cur_idx is not None else 0
    start = page_idx * cap
    return (list(rows[start : start + cap]), page_idx, total_pages)


def _select_masters(
    rows: List[Dict[str, Any]],
    master_row: Optional[Dict[str, Any]],
    nmaster: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Pick 1 or 2 master rows and return `(masters, stack_all)`."""
    if not rows:
        return ([], [])
    n_want = 2 if int(nmaster or 1) >= 2 else 1
    m_idx = _find_row_idx(rows, master_row)
    primary = rows[m_idx] if m_idx is not None else rows[0]
    masters: List[Dict[str, Any]] = [primary]
    stack_all: List[Dict[str, Any]] = []
    for r in rows:
        if r is primary:
            continue
        if len(masters) < n_want:
            masters.append(r)
        else:
            stack_all.append(r)
    return (masters, stack_all)


def compute_columns_layout(
    rows: List[Dict[str, Any]],
    master_row: Optional[Dict[str, Any]],
    cur: Optional[Dict[str, Any]],
    width: int,
    body_h: int,
    body_y0: int,
    page_override: Optional[int] = None,
) -> Tuple[List[Placement], int, int]:
    """Niri-style side-by-side vertical strips weighted slightly toward the focused/master card."""
    if not rows:
        return ([], 0, 1)
    max_cols = max(1, (width + 1) // 21)
    vis, page_idx, total_pages = paginate_rows(rows, cur, max_cols, page_override=page_override)
    focus_idx = _find_row_idx(vis, cur)
    if focus_idx is None:
        focus_idx = _find_row_idx(vis, master_row)
    avail_w = max(len(vis), width - (len(vis) - 1))
    min_other = min(18, max(8, avail_w // max(1, len(vis))))
    widths = _split_weighted_sizes(avail_w, len(vis), focus_idx, min_other=min_other, focus_ratio=0.42)
    m_idx = _find_row_idx(vis, master_row)
    placements: List[Placement] = []
    x = 1
    for i, r in enumerate(vis):
        cw = widths[i]
        placements.append((r, x, body_y0, cw, body_h, (m_idx == i), i + 1))
        x += cw + 1
    return (placements, page_idx, total_pages)


def compute_tile_top_layout(
    rows: List[Dict[str, Any]],
    master_row: Optional[Dict[str, Any]],
    cur: Optional[Dict[str, Any]],
    width: int,
    body_h: int,
    body_y0: int,
    mwfact: int = 60,
    nmaster: int = 1,
    page_override: Optional[int] = None,
) -> Tuple[List[Placement], int, int]:
    """Top master(s) (`mwfact`% height, side-by-side when `nmaster=2`) + bottom paginated stack."""
    if not rows:
        return ([], 0, 1)
    masters, stack_all = _select_masters(rows, master_row, nmaster)
    placements: List[Placement] = []

    if not stack_all:
        avail_w = max(len(masters), width - (len(masters) - 1))
        m_widths = _split_sizes(avail_w, len(masters), min_sz=12)
        x = 1
        for i, m in enumerate(masters):
            mw = m_widths[i]
            placements.append((m, x, body_y0, mw, body_h, True, i + 1))
            x += mw + 1
        return (placements, 0, 1)

    mh = max(3, min(body_h - 3, int(round(body_h * (mwfact / 100.0))))) if body_h >= 6 else max(1, body_h // 2)
    sh = max(1, body_h - mh)

    avail_mw = max(len(masters), width - (len(masters) - 1))
    m_widths = _split_sizes(avail_mw, len(masters), min_sz=12)
    x = 1
    for i, m in enumerate(masters):
        mw = m_widths[i]
        placements.append((m, x, body_y0, mw, mh, True, i + 1))
        x += mw + 1

    stack_cap = max(1, (width + 1) // 19)
    stack_vis, page_idx, total_pages = paginate_rows(stack_all, cur, stack_cap, page_override=page_override)
    avail_sw = max(len(stack_vis), width - (len(stack_vis) - 1))
    s_widths = _split_sizes(avail_sw, len(stack_vis), min_sz=12)
    sx = 1
    sy = body_y0 + mh
    for i, sr in enumerate(stack_vis):
        sw = s_widths[i]
        placements.append((sr, sx, sy, sw, sh, False, len(masters) + i + 1))
        sx += sw + 1
    return (placements, page_idx, total_pages)


def compute_tile_nmaster_layout(
    rows: List[Dict[str, Any]],
    master_row: Optional[Dict[str, Any]],
    cur: Optional[Dict[str, Any]],
    width: int,
    body_h: int,
    body_y0: int,
    mwfact: int = 60,
    nmaster: int = 1,
    page_override: Optional[int] = None,
) -> Tuple[List[Placement], int, int]:
    """Left master(s) (1 or 2 stacked vertically) + paginated right stack."""
    if not rows:
        return ([], 0, 1)
    masters, stack_all = _select_masters(rows, master_row, nmaster)
    placements: List[Placement] = []

    if not stack_all:
        m_heights = _split_sizes(body_h, len(masters), min_sz=3)
        sy = body_y0
        for i, m in enumerate(masters):
            placements.append((m, 1, sy, width, m_heights[i], True, i + 1))
            sy += m_heights[i]
        return (placements, 0, 1)

    mw = max(20, min(width - 17, int(width * (mwfact / 100.0)))) if width >= 38 else max(1, width // 2)
    sw = max(12, width - mw - 1)
    m_heights = _split_sizes(body_h, len(masters), min_sz=3)
    sy = body_y0
    for i, m in enumerate(masters):
        placements.append((m, 1, sy, mw, m_heights[i], True, i + 1))
        sy += m_heights[i]

    stack_cap = max(1, min(6, body_h // 4))
    stack_vis, page_idx, total_pages = paginate_rows(stack_all, cur, stack_cap, page_override=page_override)
    s_heights = _split_sizes(body_h, len(stack_vis), min_sz=3)
    sy = body_y0
    sx = mw + 2
    for i, sr in enumerate(stack_vis):
        placements.append((sr, sx, sy, sw, s_heights[i], False, len(masters) + i + 1))
        sy += s_heights[i]
    return (placements, page_idx, total_pages)


def compute_center_layout(
    rows: List[Dict[str, Any]],
    master_row: Optional[Dict[str, Any]],
    cur: Optional[Dict[str, Any]],
    width: int,
    body_h: int,
    body_y0: int,
    mwfact: int = 50,
    page_override: Optional[int] = None,
) -> Tuple[List[Placement], int, int]:
    """Centered master honoring `mwfact` with paginated flanking stacks so `cur` is never clipped."""
    if not rows:
        return ([], 0, 1)
    m_idx = _find_row_idx(rows, master_row)
    m_row = rows[m_idx] if m_idx is not None else rows[0]
    stack_all = [r for r in rows if r is not m_row]
    if not stack_all:
        return ([(m_row, 1, body_y0, width, body_h, True, 1)], 0, 1)

    stack_cap = max(2, min(6, max(1, body_h // 4) * 2))
    stack_vis, page_idx, total_pages = paginate_rows(stack_all, cur, stack_cap, page_override=page_override)
    placements: List[Placement] = []

    if len(stack_vis) <= 1:
        mw = max(20, min(width - 17, int(round(width * (mwfact / 100.0))))) if width >= 38 else max(1, width // 2)
        lw = max(12, width - mw - 1)
        placements.append((stack_vis[0], 1, body_y0, lw, body_h, False, 1))
        placements.append((m_row, lw + 2, body_y0, mw, body_h, True, 2))
        return (placements, page_idx, total_pages)

    half = max(1, len(stack_vis) // 2)
    left_s, right_s = stack_vis[:half], stack_vis[half:]
    mw = max(20, min(width - 30, int(round(width * (mwfact / 100.0))))) if width >= 52 else max(14, width // 3)
    side_w = max(12, (width - mw - 2) // 2)
    rw = max(12, width - mw - side_w - 2)

    lh = _split_sizes(body_h, len(left_s), min_sz=3)
    rh = _split_sizes(body_h, len(right_s), min_sz=3)
    x_left = 1
    x_mid = side_w + 2
    x_right = x_mid + mw + 1

    sy = body_y0
    for i, r in enumerate(left_s):
        placements.append((r, x_left, sy, side_w, lh[i], False, i + 1))
        sy += lh[i]

    placements.append((m_row, x_mid, body_y0, mw, body_h, True, len(left_s) + 1))

    sy = body_y0
    for i, r in enumerate(right_s):
        placements.append((r, x_right, sy, rw, rh[i], False, len(left_s) + 2 + i))
        sy += rh[i]

    return (placements, page_idx, total_pages)


def spatial_step(
    hit_rects: Sequence[HitRect],
    cur_idx: int,
    direction: str,
) -> Optional[int]:
    """Jump focus 2D spatially (`left|right|up|down`) using card centroids from `hit_rects`."""
    if direction not in ("left", "right", "up", "down") or not hit_rects:
        return None
    cur_rect = next((r for r in hit_rects if r[4] == cur_idx), None)
    if cur_rect is None:
        return None

    x0, y0, x1, y1, _ = cur_rect
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0

    best_score: Optional[Tuple[int, float, float, int]] = None
    best_idx: Optional[int] = None

    for rx0, ry0, rx1, ry1, r_idx in hit_rects:
        if r_idx == cur_idx:
            continue
        rcx = (rx0 + rx1) / 2.0
        rcy = (ry0 + ry1) / 2.0
        dx = rcx - cx
        dy = rcy - cy

        if direction == "left":
            if dx >= -1e-6:
                continue
            primary, cross = -dx, abs(dy)
            overlaps_cross = (ry0 <= y1 and ry1 >= y0)
        elif direction == "right":
            if dx <= 1e-6:
                continue
            primary, cross = dx, abs(dy)
            overlaps_cross = (ry0 <= y1 and ry1 >= y0)
        elif direction == "up":
            if dy >= -1e-6:
                continue
            primary, cross = -dy, abs(dx)
            overlaps_cross = (rx0 <= x1 and rx1 >= x0)
        else:  # down
            if dy <= 1e-6:
                continue
            primary, cross = dy, abs(dx)
            overlaps_cross = (rx0 <= x1 and rx1 >= x0)

        in_cone = overlaps_cross or (cross <= primary * 1.5)
        score = (0 if in_cone else 1, primary + 2.0 * cross, math.hypot(dx, dy), r_idx)
        if best_score is None or score < best_score:
            best_score = score
            best_idx = r_idx

    return best_idx


def _apply_truncate(truncate_fn: Optional[Callable[..., str]], s: str, w: int, pad: bool) -> str:
    if truncate_fn is None:
        vis = s or ""
        return vis[:w].ljust(w) if pad else vis[:w]
    try:
        return truncate_fn(s, w, pad=pad)
    except TypeError:
        out = truncate_fn(s, w)
        if pad:
            vw = _visible_width(out)
            if vw < w:
                out = out + (" " * (w - vw))
        return out


def render_compact_card_lines(
    row: Dict[str, Any],
    w: int,
    h: int,
    focused: bool,
    is_master: bool,
    badge_text: str,
    tail_lines: Sequence[str],
    truncate_fn: Optional[Callable[..., str]] = None,
) -> List[str]:
    """Render a compact 3-4 row Bird's-Eye agent tile."""
    w = max(12, int(w))
    h = max(3, int(h))
    inner_w = max(1, w - 2)
    body_h = max(1, h - 2)

    is_dead = bool(row.get("dead", False))
    if is_dead:
        b_col = "\x1b[1;31m" if focused else "\x1b[31m"
    elif focused:
        b_col = "\x1b[1;36m"
    elif is_master:
        b_col = "\x1b[33m"
    else:
        b_col = "\x1b[2;37m"

    role = "*M " if is_master else ""
    harness = row.get("harness") or row.get("cmd") or ""
    sess = row.get("session") or ""
    pane = row.get("pane_id") or ""
    state = "DEAD" if is_dead else (row.get("state") or ("ACTIVE" if row.get("active") else ""))
    parts = [p for p in (badge_text, f"{role}{harness}".strip(), f"{sess}:{pane}".strip(":"), state) if p]
    title_core = " " + " ".join(parts) + " "
    title_fit = _apply_truncate(truncate_fn, title_core, inner_w, pad=False)
    dashes = max(0, inner_w - _visible_width(title_fit))
    top_bar = f"{b_col}\u256d\x1b[0m{title_fit}{b_col}{'\u2500' * dashes}\u256e\x1b[0m"

    recent = list(tail_lines[-body_h:]) if tail_lines else []
    while len(recent) < body_h:
        recent.append("")
    body = [
        f"{b_col}\u2502\x1b[0m{_apply_truncate(truncate_fn, ln, inner_w, pad=True)}\x1b[0m{b_col}\u2502\x1b[0m"
        for ln in recent
    ]
    bot_bar = f"{b_col}\u2570{'\u2500' * inner_w}\u256f\x1b[0m"
    return [top_bar, *body, bot_bar]


def _call_tmux(tmux_runner: Callable[..., Any], args: List[str]) -> str:
    try:
        sig = inspect.signature(tmux_runner)
        params = list(sig.parameters.values())
        if len(params) == 1 and params[0].kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            res = tmux_runner(args)
        else:
            res = tmux_runner(*args)
    except (TypeError, ValueError):
        res = tmux_runner(*args)
    return "" if res is None else str(res).strip()


def materialize_scope_to_window(
    rows: List[Dict[str, Any]],
    tmux_runner: Callable[..., Any],
) -> Dict[str, Any]:
    """Join local scoped panes into one awesomemux-tiled tmux window, recording origin windows."""
    local_rows = [
        r for r in rows
        if (r.get("node") or "local") == "local" and r.get("pane_id")
    ]
    skipped_remote = len(rows) - len(local_rows)
    if not local_rows:
        return {"window_id": "", "panes": [], "skipped_remote": skipped_remote}

    recorded: List[Dict[str, Any]] = []
    for r in local_rows:
        pid = str(r["pane_id"])
        origin_win = str(r.get("window_id") or "").strip()
        if not origin_win:
            origin_win = _call_tmux(tmux_runner, ["display-message", "-p", "-t", pid, "#{window_id}"])
        recorded.append({
            "pane_id": pid,
            "origin_window": origin_win,
            "session": r.get("session", ""),
            "socket": r.get("socket", "default"),
        })

    first_pid = recorded[0]["pane_id"]
    new_win_id = _call_tmux(
        tmux_runner,
        ["break-pane", "-d", "-P", "-F", "#{window_id}", "-s", first_pid],
    )
    if not new_win_id:
        new_win_id = "@awm_scope"

    for rec in recorded[1:]:
        _call_tmux(tmux_runner, ["join-pane", "-d", "-s", rec["pane_id"], "-t", new_win_id])

    _call_tmux(tmux_runner, ["set-window-option", "-t", new_win_id, "@awesomemux", "1"])
    _call_tmux(tmux_runner, ["select-layout", "-t", new_win_id, "tiled"])
    return {"window_id": new_win_id, "panes": recorded, "skipped_remote": skipped_remote}


def dissolve_materialized_window(
    state: Dict[str, Any],
    tmux_runner: Callable[..., Any],
) -> int:
    """Break panes from a materialized window back to their recorded origin windows."""
    panes = list(state.get("panes") or [])
    restored = 0
    for rec in panes:
        pid = str(rec.get("pane_id") or "")
        if not pid:
            continue
        origin_win = str(rec.get("origin_window") or "").strip()
        if origin_win:
            _call_tmux(tmux_runner, ["join-pane", "-d", "-s", pid, "-t", origin_win])
        else:
            _call_tmux(tmux_runner, ["break-pane", "-d", "-s", pid])
        restored += 1
    return restored
