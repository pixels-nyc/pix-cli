#!/usr/bin/env python3
"""trix_preview.py — Pure col3 line transforms for trix.

Word-boundary reflow (line-oriented output) and horizontal pan
(fullscreen TUIs) over capture-pane rows. No TUI state, no curses:
both helpers take rows + width and return rows. Never raises.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import List, Optional, Tuple

_PREVIEW_CACHE_MAXSIZE = 64

try:
    import magic.termcells as _termcells
    from magic.termcells import (
        char_cells as _cell_width,
        get_visible_width,
        strip_ansi,
    )
except ImportError:  # pragma: no cover - direct-script fallback
    try:
        import termcells as _termcells  # type: ignore
        from termcells import (  # type: ignore
            char_cells as _cell_width,
            get_visible_width,
            strip_ansi,
        )
    except ImportError:
        _termcells = None  # type: ignore

        def get_visible_width(s):  # type: ignore
            return len(s or "")

        def strip_ansi(s):  # type: ignore
            return re.sub(r"\x1b\[[0-9;?><=]*[a-zA-Z]", "", s or "")

        def _cell_width(ch: str) -> int:  # type: ignore
            if unicodedata.combining(ch):
                return 0
            if ord(ch) > 0x1100 and unicodedata.east_asian_width(ch) in ("W", "F"):
                return 2
            return 1


_ANSI_RE = re.compile(r"\x1b\[[0-9;?><=]*[a-zA-Z]|\x1b\][^\x07\x1b]*"
                      r"(?:\x07|\x1b\\)|\x1b[PX^_][^\x1b]*\x1b\\")


def _vis_strip(s: str) -> str:
    try:
        return strip_ansi(s).strip()
    except Exception:
        return (s or "").strip()


def _reflow_preview_lines_py(raw_lines: Tuple[str, ...], width: int) -> List[str]:
    """Pure-Python word-boundary reflow implementation."""
    try:
        if width <= 0:
            return list(raw_lines or ())
        per_row: List[List[str]] = []
        for ln in raw_lines or ():
            row_out: List[str] = []
            try:
                if get_visible_width(ln) <= width:
                    per_row.append([ln])
                    continue
                cur_sgr = ""
                segs: List[tuple] = []
                pos = 0
                for m in _ANSI_RE.finditer(ln):
                    if m.start() > pos:
                        for ch in ln[pos:m.start()]:
                            segs.append((ch, cur_sgr, _cell_width(ch)))
                    seq = m.group(0)
                    segs.append((seq, "", 0))
                    if seq.startswith("\x1b[") and seq[-1:] == "m":
                        if seq in ("\x1b[0m", "\x1b[m"):
                            cur_sgr = ""
                        else:
                            cur_sgr += seq
                    pos = m.end()
                if pos < len(ln):
                    for ch in ln[pos:]:
                        segs.append((ch, cur_sgr, _cell_width(ch)))
                words: List[List[tuple]] = []
                cur: List[tuple] = []
                for tok, sgr, w in segs:
                    if w == 0:
                        cur.append((tok, sgr, w))
                        continue
                    if tok == " ":
                        cur.append((tok, sgr, w))
                        words.append(cur)
                        cur = []
                    else:
                        cur.append((tok, sgr, w))
                if cur:
                    words.append(cur)

                def _word_cells(wd: List[tuple]) -> int:
                    return sum(c[2] for c in wd if c[2] > 0)

                def _flush(buf: List[str]):
                    if buf:
                        while buf and len(buf[-1]) == 1 and \
                                buf[-1] in (" ", "\t"):
                            buf.pop()
                        row_out.append("".join(buf) + "\x1b[0m")

                buf = []
                vis = 0
                open_sgr = ""
                for wd in words:
                    ww = _word_cells(wd)
                    if ww > width:
                        for tok, sgr, w in wd:
                            if w == 0:
                                buf.append(tok)
                                continue
                            if vis + w > width and buf:
                                _flush(buf)
                                buf = [sgr] if sgr else []
                                open_sgr = sgr
                                vis = 0
                            elif not buf and sgr and sgr != open_sgr:
                                buf.append(sgr)
                                open_sgr = sgr
                            buf.append(tok)
                            vis += w
                        continue
                    if vis + ww > width and buf:
                        _flush(buf)
                        buf = []
                        vis = 0
                        open_sgr = ""
                        while wd and wd[0][0] == " " and wd[0][2] > 0:
                            wd = wd[1:]
                    for tok, sgr, w in wd:
                        if w == 0:
                            buf.append(tok)
                            continue
                        if not buf and sgr and sgr != open_sgr:
                            buf.append(sgr)
                            open_sgr = sgr
                        buf.append(tok)
                        vis += w
                _flush(buf)
                if not buf and not words:
                    row_out.append("")
            except Exception:
                row_out = [ln]
            per_row.append(row_out)
        filler = set(" ││─┼┌┐└┘├┤┬┴╭╮╰╯─━┃│")
        compact: List[str] = []
        for ln, wraps in zip(raw_lines or (), per_row):
            try:
                was_blank = not strip_ansi(ln).strip()
            except Exception:
                was_blank = False
            kept = []
            for w in wraps:
                s = _vis_strip(w)
                if not s:
                    continue
                if all(c in filler or not c.strip() for c in s):
                    continue
                kept.append(w)
            if kept:
                compact.extend(kept)
            elif was_blank:
                compact.append("")
        return compact
    except Exception:
        return list(raw_lines or ())


def _pan_preview_lines_py(raw_lines: Tuple[str, ...], width: int,
                          xoff: int = 0) -> List[str]:
    """Pure-Python horizontal pan implementation."""
    try:
        out: List[str] = []
        for ln in raw_lines or ():
            try:
                if get_visible_width(ln) <= width and xoff <= 0:
                    out.append(ln)
                    continue
                cur_sgr = ""
                cells: List[tuple] = []
                pos = 0
                for m in _ANSI_RE.finditer(ln):
                    if m.start() > pos:
                        for ch in ln[pos:m.start()]:
                            cells.append((ch, cur_sgr, _cell_width(ch)))
                    seq = m.group(0)
                    cells.append((seq, "", 0))
                    if seq.startswith("\x1b[") and seq[-1:] == "m":
                        if seq in ("\x1b[0m", "\x1b[m"):
                            cur_sgr = ""
                        else:
                            cur_sgr += seq
                    pos = m.end()
                if pos < len(ln):
                    for ch in ln[pos:]:
                        cells.append((ch, cur_sgr, _cell_width(ch)))
                buf: List[str] = []
                vis = 0
                pend_sgr = ""
                for tok, sgr, w in cells:
                    if w == 0:
                        if buf:
                            buf.append(tok)
                        else:
                            pend_sgr += tok
                        continue
                    if vis + w <= xoff:
                        vis += w
                        continue
                    if vis >= xoff + width:
                        break
                    if not buf:
                        if sgr:
                            buf.append(sgr)
                        elif pend_sgr:
                            buf.append(pend_sgr)
                    buf.append(tok)
                    vis += w
                out.append("".join(buf) + "\x1b[0m" if buf else "")
            except Exception:
                out.append(ln)
        return out
    except Exception:
        return list(raw_lines or ())


@lru_cache(maxsize=_PREVIEW_CACHE_MAXSIZE)
def _reflow_cached(lines_key: Tuple[str, ...], width: int) -> Tuple[str, ...]:
    if _termcells is not None and hasattr(_termcells, "reflow_preview_lines"):
        try:
            res = _termcells.reflow_preview_lines(list(lines_key), width)
            if res is not None:
                return tuple(res)
        except Exception:
            pass
    return tuple(_reflow_preview_lines_py(lines_key, width))


@lru_cache(maxsize=_PREVIEW_CACHE_MAXSIZE)
def _pan_cached(lines_key: Tuple[str, ...], width: int,
                xoff: int) -> Tuple[str, ...]:
    if _termcells is not None and hasattr(_termcells, "pan_preview_lines"):
        try:
            res = _termcells.pan_preview_lines(list(lines_key), width, xoff)
            if res is not None:
                return tuple(res)
        except Exception:
            pass
    return tuple(_pan_preview_lines_py(lines_key, width, xoff))


def reflow_preview_lines(raw_lines: List[str], width: int) -> List[str]:
    """Wrap over-wide capture rows into column-width visual rows.

    Pure helper: rows fitting `width` pass through; wider rows wrap
    on word boundaries. SGR color state re-opens at each wrap start
    and resets at each wrap end. Padding-only wraps (full-width pane
    gutters) drop out. Never raises.
    """
    try:
        lines_key = tuple(raw_lines) if raw_lines is not None else ()
        return list(_reflow_cached(lines_key, width))
    except Exception:
        try:
            return list(raw_lines or [])
        except Exception:
            return []


def pan_preview_lines(raw_lines: List[str], width: int,
                      xoff: int = 0) -> List[str]:
    """Horizontal window into full-width rows (fullscreen TUIs).

    Slices visible cells [xoff, xoff+width) per row on cell
    boundaries, preserving SGR colors. Geometry never changes:
    box borders stay aligned, just cropped. Never raises.
    """
    try:
        lines_key = tuple(raw_lines) if raw_lines is not None else ()
        return list(_pan_cached(lines_key, width, xoff))
    except Exception:
        try:
            return list(raw_lines or [])
        except Exception:
            return []


def clear_preview_cache() -> None:
    """Clear the bounded LRU caches for reflow and pan preview lines."""
    _reflow_cached.cache_clear()
    _pan_cached.cache_clear()


def preview_cache_info() -> dict:
    """Return cache_info dicts for reflow and pan preview caches."""
    return {
        "reflow": _reflow_cached.cache_info(),
        "pan": _pan_cached.cache_info(),
    }
