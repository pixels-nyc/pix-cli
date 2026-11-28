"""termcells — shared terminal cell-width helpers for trix.

Single home for ANSI stripping, display-cell measurement, and
width-preserving truncation used by the fleet navigator
(`magic.tree_navigator`) and the trix domain providers
(`magic.providers.*`).

Rules mirror terminal emulators (and `wcwidth` for every glyph trix
renders): wide characters occupy 2 cells, combining/control/format
characters occupy 0, everything else occupies 1. Truncation never
splits a wide glyph and always terminates styling with SGR reset.

Stdlib only. Importing this module must never pull in the `magic`
package `__init__` (sub-second trix startup depends on it), so keep
imports to `re`/`unicodedata` and copy-free of sibling modules.
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Dict, List

# CSI sequences trix emits or ingests from live panes (SGR colors, cursor
# moves, erases, kitty keyboard `u`, focus reports). Final byte `m`
# doubles as the mouse-tracking final, matched separately at input time.
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;:?]*[mK]")
CSI_ESCAPE = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z~]")
# APC/DCS/SOS/PM (kitty graphics, sixel): ESC _/P/X/^ ... ESC \ (or
# BEL for xterm-compat). Zero-width atomic in every measuring pass.
RE_APC_DCS = re.compile(r"\x1b[_PX^].*?(?:\x1b\\|\x07)")
RE_APC_DCS_UNCLOSED = re.compile(r"\x1b[_PX^].*$")
# OSC sequences (hyperlinks, cwd marks, clipboard) incl. unclosed tails.
RE_OSC_ESCAPE = re.compile(r"\x1b\].*?(?:\x1b\\|\x07)")
RE_OSC_UNCLOSED = re.compile(r"\x1b\].*$")


def strip_osc(s: str) -> str:
    """Strip OSC sequences (OSC 8 hyperlinks, OSC 7, OSC 52, ...)."""
    if not s or "\x1b]" not in s:
        return s or ""
    return RE_OSC_UNCLOSED.sub("", RE_OSC_ESCAPE.sub("", s))


# C1 CSI (single-byte 0x9B) plus ESC [ introducers.
_CSI_INTRO = r"(?:\x1b\[|\x9b)"
# Cursor-to-column redraws (spinner/progress frames) incl. C1 form.
RE_CURSOR_LINE_RETURN = re.compile(_CSI_INTRO + r"[0-9;]*[G`]")
# Absolute column motions (CUP/HVP/CHA/HPA) with captured params, for
# paint-run tracking: successive motions advancing left-to-right are
# letter-by-letter painting (keep accumulating); any jump backwards
# or to another row restarts the line (the next frame).
RE_ABS_COL_MOTION = re.compile(_CSI_INTRO + r"(?:(\d+)?(?:;(\d+))?)?([G`Hf])")
# Cursor-forward / erase-char / HPR: forward motion, NOT overwrite —
# expand to spaces (bounded) so stripping cannot fuse visually
# separated text.
RE_CURSOR_FORWARD = re.compile(_CSI_INTRO + r"([0-9]*)[CXa]")
# Cursor-back: destructive, like N backspaces.
RE_CURSOR_BACK = re.compile(_CSI_INTRO + r"([0-9]*)D")
# Cursor up: rewrite-last-line intent. Emits FRAME_RETRACT (RS, one per
# row retracted) so the ring drain can pop the overwritten rows instead
# of stacking each repainted frame as a new line. RS is control/Cf:
# zero cells, and truncate_ansi passes it through to the row like \r.
FRAME_RETRACT = "\x1e"
# Column-restart marker: GS + 1-based paint column + repaint mask,
# emitted between a burst's \r restarts and its composed cells.
# Downstream overwrite lands the repaint at its painted column
# instead of col 0 (a shimmer repainting cols 5..22 never shifts the
# settled prefix) and overlays only masked cells (unpainted gaps
# never resurrect stale tails). Shape: GS 'C' <col> ';' <mask> ';'.
# GS (\x1d) is disjoint from FRAME_RETRACT (\x1e): collapse maps bare
# \x1e to \r, so the marker cannot start with that byte.
BURST_COL_MARK = "\x1dC"
RE_CURSOR_UP = re.compile(_CSI_INTRO + r"([0-9]*)A")
# Cursor down / VPR / VPA: content for another row; down-relative is a
# new line, absolute-row restarts the accumulator.
RE_CURSOR_DOWN = re.compile(_CSI_INTRO + r"[0-9]*[Be]")
RE_VPA = re.compile(_CSI_INTRO + r"[0-9]*d")
# All other non-SGR CSI incl. C1 form.
RE_NON_SGR_CSI = re.compile(_CSI_INTRO + r"[0-9;:?><=]*[A-La-ln-z~]")
# Bare (non-CSI) line motions: NEL (E) and index-down (D) start a new
# line; reverse-index (M) rewrites the line above (overwrite intent).
RE_BARE_DOWN = re.compile(r"\x1b[ED]")
RE_BARE_UP = re.compile(r"\x1bM")
# Non-CSI escapes that move the cursor or switch charsets/modes:
# save/restore (7/8), home (H), full-reset (c), charset selects,
# line-attr (#), keypad-mode (<=>).
RE_NON_CSI_ESCAPE = re.compile(
    r"\x1b[78Hc<=>]|\x1b#[0-8]|\x1b\([0-9A-B]")
# Echoed SGR mouse reports and cursor-style selects (space param keeps
# them out of the generic CSI pattern): visible garbage if kept.
RE_STRAY_CSI = re.compile(r"\x1b\[<[0-9;]*[Mm]|\x1b\[[0-9]+ q")
# Lone ESC (not a CSI introducer): cannot be valid SGR.
RE_LONE_ESC = re.compile(r"\x1b(?!\[)")


def _forward_to_spaces(m: "re.Match[str]") -> str:
    n = int(m.group(1) or "1")
    return " " * max(0, min(n, 64))


def _back_to_backspaces(m: "re.Match[str]") -> str:
    n = int(m.group(1) or "1")
    return "\x08" * max(0, min(n, 64))


def _up_to_retracts(m: "re.Match[str]") -> str:
    n = int(m.group(1) or "1")
    return FRAME_RETRACT * max(0, min(n, 64))


def _paint_run_pass(line: str) -> str:
    """Resolve absolute cursor motions (CUP/HVP/CHA/HPA) in one line.

    Fullscreen painters (progress spinners, TUIs) address cells as
    ``CUP(row;col)`` + text, repainting one row in bursts separated by
    blank cursor parks or backward jumps. Each burst is composed by
    paint column into exactly the cells it repainted; bursts restart
    via \\r (same row, downstream overwrite) or \\n (another row):

    - a burst unions its segments by column: later segments overlay
      earlier ones at their painted cells, gaps keep prior text
    - a blank landing row is a cursor park (no content, no newline):
      it ends the current burst, and the next paint starts a fresh
      frame instead of a letter-by-letter continuation
    - same-or-backward column without an intervening park also ends
      the burst (classic spinner restart)
    - first motion emits \\r so downstream overwrite starts clean
    """
    parts = RE_ABS_COL_MOTION.split(line)
    if len(parts) == 1:
        return line
    out = [parts[0]]
    burst = _PaintBurst()
    burst_row: object = None  # row the open burst is composing
    watch_row: object = None  # row of the last emitted burst

    def _emit(sep: str) -> None:
        out.append(sep)
        out.append(BURST_COL_MARK)
        out.append(str(burst.start_col()))
        out.append(";")
        out.append(burst.repaint_mask())
        out.append(";")
        out.append(burst.render(keep_gaps=True))

    for i in range(1, len(parts), 4):
        g1, g2, final = parts[i], parts[i + 1], parts[i + 2]
        text = parts[i + 3] if i + 3 < len(parts) else ""
        if final in "G`":
            col = int(g1) if g1 else 1
            row = burst_row if burst_row is not None else (
                watch_row if watch_row is not None else 1)
        else:  # H f
            row = int(g1) if g1 else 1
            col = int(g2) if g2 else 1
        if not _has_visible_text(text):
            # Cursor park: ends the open burst (its row stays the
            # watch row); the next paint starts a fresh frame.
            # Styling-only residue (resets, OSC titles) rides the
            # burst tail instead of leaking into the next burst.
            if text and not burst.empty():
                burst.paint_trailer(text)
            if not burst.empty():
                _emit("\r" if watch_row is None or burst_row == watch_row else "\n")
                watch_row = burst_row
                burst = _PaintBurst()
                burst_row = None
            continue
        if burst.empty():
            burst_row = row
        elif row != burst_row:
            _emit("\r" if watch_row is None else "\n")
            watch_row = burst_row
            burst = _PaintBurst()
            burst_row = row
        elif col <= burst.end_col():
            _emit("\r")
            watch_row = burst_row
            burst = _PaintBurst()
        burst.paint(col, text)
    if not burst.empty():
        if watch_row is None:
            _emit("\r")
        elif burst_row is not None and burst_row != watch_row:
            _emit("\n")
        else:
            _emit("\r")
    return "".join(out)


class _PaintBurst:
    """One repaint burst: styled segments unioned by paint column.

    A burst is the run of same-row CUP paints between frame
    boundaries (parks, backward jumps, row changes). Segments overlay
    at their painted columns: later segments win overlapped cells,
    gaps keep the earlier text, and escape sequences travel with the
    cells they style — never sliced at raw-string offsets.
    """

    __slots__ = ("cells", "min_col")

    def __init__(self) -> None:
        # cells[i] is the styled atom list covering one display cell.
        self.cells: List[List[str]] = []
        self.min_col = 0  # 1-based paint column of cells[0]

    def empty(self) -> bool:
        return not self.cells

    def start_col(self) -> int:
        """1-based paint column of the first composed cell."""
        return self.min_col if self.cells else 1

    def end_col(self) -> int:
        """1-based column of the last composed cell (backward-jump edge)."""
        return self.min_col + len(self.cells) - 1

    # Gap sentinel: unpainted cells between burst segments were NOT
    # repainted. The render carries them as a private-use placeholder
    # (aligned 1:1 with the repaint mask) so downstream overwrite can
    # overlay by column; the collapse strips them from the final row.
    GAP: object = None
    # Placeholder glyph for gap cells in the render. U+E000 (private
    # use): zero collision with app text, one cell, stripped from
    # visible output by the collapse and by strip helpers.
    GAP_GLYPH = "\ue000"

    def paint(self, col: int, text: str) -> None:
        atoms = _split_styled_cells(text)
        if not atoms:
            return
        if self.empty():
            self.min_col = col
        idx = col - self.min_col
        if idx < 0:
            self.cells = [[self.GAP] for _ in range(-idx)] + self.cells
            self.min_col = col
            idx = 0
        need = idx + len(atoms) - len(self.cells)
        if need > 0:
            self.cells.extend([[self.GAP] for _ in range(need)])
        for off, atom in enumerate(atoms):
            if atom:
                self.cells[idx + off] = atom

    def paint_trailer(self, text: str) -> None:
        """Attach styling-only residue to the burst's last cell.

        Resets and OSC titles emitted after a burst (before the next
        paint or park) belong to the burst just composed — trailing
        them there keeps the next burst's first cell clean.
        """
        if self.empty():
            return
        self.cells[-1] = self.cells[-1] + [text]

    def render(self, keep_gaps: bool = False) -> str:
        if not keep_gaps:
            return "".join(part for cell in self.cells for part in cell
                           if part is not self.GAP)
        chunks: List[str] = []
        for cell in self.cells:
            if len(cell) == 1 and cell[0] is self.GAP:
                chunks.append(self.GAP_GLYPH)
            else:
                chunks.append("".join(part for part in cell
                                      if part is not self.GAP))
        return "".join(chunks)

    def repaint_mask(self) -> str:
        """Bitmask of painted cells: '1' repainted, '0' gap.

        The collapse overlays only masked cells, so unpainted gaps
        can neither resurrect stale tails nor shift later cells.
        """
        return "".join(
            "0" if (len(cell) == 1 and cell[0] is self.GAP) else "1"
            for cell in self.cells)


def _split_styled_cells(text: str) -> List[List[str]]:
    """Split styled text into per-cell atom lists.

    Each display cell becomes the list of raw string parts covering
    it: pending SGR/OSC openers attach to the next cell, zero-width
    controls vanish, wide glyphs occupy one entry (the composer is a
    merge buffer, not a measuring pass — cell counts stay aligned
    because every segment splits the same way).
    """
    cells: List[List[str]] = []
    pending: List[str] = []
    i, n = 0, len(text or "")
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            if text.startswith("\x1b]", i):
                end = text.find("\x07", i + 2)
                back = text.find("\x1b\\", i + 2)
                if end == -1 or (back != -1 and back < end):
                    end = back + 1 if back != -1 else -1
                else:
                    end += 1
                if end == -1:
                    break
                pending.append(text[i:end])
                i = end
                continue
            if i + 1 < n and text[i + 1] in "_PX^":
                term = text.find("\x1b\\", i + 2)
                bel = text.find("\x07", i + 2)
                if bel != -1 and (term == -1 or bel < term):
                    end = bel + 1
                elif term != -1:
                    end = term + 2
                else:
                    break
                pending.append(text[i:end])
                i = end
                continue
            if i + 1 < n and text[i + 1] == "[":
                end = _csi_end(text, i, n)
                pending.append(text[i:end])
                i = end
                continue
            i += 1
            continue
        if ch in "\x00\x07\x9b":
            i += 1
            continue
        if ch == "\n":
            i += 1
            continue
        cells.append(pending + [ch])
        pending = []
        i += 1
    if pending and cells:
        cells[-1] = cells[-1] + pending
    elif pending:
        cells.append(pending)
    return cells


def _has_visible_text(text: str) -> bool:
    """True when a paint segment carries visible glyphs.

    SGR styling, OSC hyperlinks, whitespace, zero-cell controls
    (BEL/NUL, bare C1), non-CSI escapes (save/restore, charset),
    cursor/scroll controls (reverse-index, scroll regions), and a
    trailing truncated escape (a FIFO read split mid-sequence) do
    not count: a segment of styling alone is a cursor park even
    when its byte length is nonzero.
    """
    if not text:
        return False
    s = strip_osc(text)
    s = RE_APC_DCS.sub("", s)
    s = RE_APC_DCS_UNCLOSED.sub("", s)
    s = CSI_ESCAPE.sub("", s)
    s = RE_STRAY_CSI.sub("", s)
    s = RE_NON_SGR_CSI.sub("", s)
    s = RE_NON_CSI_ESCAPE.sub("", s)
    s = RE_BARE_UP.sub("", s)
    s = RE_BARE_DOWN.sub("", s)
    s = RE_LONE_ESC.sub("", s)
    s = s.replace("\x9b", "").replace("\x00", "").replace("\x07", "")
    s = _strip_truncated_escape(s)
    return bool(s.strip(" \t"))


def _strip_truncated_escape(s: str) -> str:
    """Drop a trailing truncated escape sequence (split-read guard).

    A FIFO read can split mid-sequence (``ESC [ 38;2;118;123;13``):
    the dangling parameter digits are styling, not paint. Without
    this, the fragment reads as visible text and a park landing
    misclassifies as a content row. A lone trailing ESC / C1
    introducer is dropped the same way.
    """
    if not s:
        return s
    s = re.sub(r"\x1b\[[0-9;:?]*$", "", s)
    s = re.sub(r"\x9b[0-9;:?]*$", "", s)
    if s.endswith("\x1b"):
        s = s[:-1]
    return s


def sanitize_stream_text(chunk: str) -> str:
    """Make live-pane bytes safe to embed in trix's composed frame.

    The JIT stream carries raw pty output: cursor motions, redraws,
    and control bytes that kitty would otherwise honor *inside* the
    composed row — landing text on wrong rows/columns and cascading
    the whole frame out of alignment ("program break"). SGR colors
    survive; everything positional is interpreted or dropped:

    - absolute motions (CUP/HVP/CHA/HPA) -> paint-run tracking
      (advance accumulates; backward jump / row change restarts).
      Position bookkeeping runs FIRST on raw text, so control
      sequences the later stages strip (save/restore, scroll
      regions, reverse-index) are already neutralized as parks —
      their bytes can never leak as paint ('M8', '7').
    - cursor-forward / erase-char / HPR (C/X/a) -> spaces (no fusion)
    - cursor-back (D) -> backspaces (destructive, like spinners)
    - cursor-up (A) -> FRAME_RETRACT per row (ring pops the repaint)
    - bare reverse-index (M) -> \\r (rewrite intent)
    - cursor-down / VPR / VPA (B/e/d), bare NEL/index (E/D) -> newline
    - other CSI (erases, modes) + non-CSI escapes -> dropped
    - backspace -> deletes the preceding char (spinner semantics)
    - VT/FF -> newline (they are line separators, not in-line bytes)
    - NUL/BEL -> dropped (BEL would beep on every render)
    - lone ESC remnants -> dropped
    """
    if not chunk:
        return ""
    if not any(c in chunk for c in "\x1b\x08\x0b\x0c\x00\x07\x9b"):
        return chunk
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_sanitize_stream_fast"):
        import ctypes
        try:
            no_nul = chunk.replace("\x00", "") if "\x00" in chunk else chunk
            has_abs = ctypes.c_int32(0)
            s = _pix_cstr(lib, lib.pix_sanitize_stream_fast(
                no_nul.encode("utf-8", "replace"), ctypes.byref(has_abs)))
            if not has_abs.value:
                return s
            s = "\n".join(_paint_run_pass(ln) for ln in s.split("\n"))
            return _pix_cstr(lib, lib.pix_sanitize_stream_tail(s.encode("utf-8", "replace")))
        except Exception:
            pass
    if lib is not None and hasattr(lib, "pix_strip_osc_and_vt"):
        try:
            no_nul = chunk.replace("\x00", "") if "\x00" in chunk else chunk
            s = _pix_cstr(lib, lib.pix_strip_osc_and_vt(no_nul.encode("utf-8", "replace")))
        except Exception:
            s = strip_osc(chunk).replace("\x0b", "\n").replace("\x0c", "\n")
    else:
        s = strip_osc(chunk).replace("\x0b", "\n").replace("\x0c", "\n")
    if RE_ABS_COL_MOTION.search(s):
        s = "\n".join(_paint_run_pass(ln) for ln in s.split("\n"))
    if lib is not None and hasattr(lib, "pix_sanitize_stream_tail"):
        try:
            return _pix_cstr(lib, lib.pix_sanitize_stream_tail(s.encode("utf-8", "replace")))
        except Exception:
            pass
    s = RE_CURSOR_FORWARD.sub(_forward_to_spaces, s)
    s = RE_CURSOR_BACK.sub(_back_to_backspaces, s)
    s = RE_CURSOR_UP.sub(_up_to_retracts, s)
    s = RE_CURSOR_DOWN.sub("\n", s)
    s = RE_VPA.sub("\n", s)
    s = RE_BARE_DOWN.sub("\n", s)
    s = RE_BARE_UP.sub("\r", s)
    s = RE_NON_SGR_CSI.sub("", s)
    s = RE_NON_CSI_ESCAPE.sub("", s)
    s = RE_STRAY_CSI.sub("", s)
    s = s.replace("\x00", "").replace("\x07", "")
    if "\x08" in s:
        # Interpret backspaces (spinner redraw): drop each \b + the
        # char it overwrote; leading \b (nothing to erase) vanish.
        while "\x08" in s:
            ns = re.sub(r".\x08", "", s, count=0)
            ns = ns.lstrip("\x08")
            if ns == s:
                break
            s = ns
        s = s.replace("\x08", "")
    # Lone ESC (SGR's ESC [ survives by lookahead) and bare C1: cannot
    # be valid styling; dropping beats the terminal honoring exotica.
    s = RE_LONE_ESC.sub("", s)
    s = s.replace("\x9b", "")
    # Split-read guard: a FIFO read can end mid-sequence, leaving a
    # dangling opener whose parameters would render as text shrapnel
    # (';154;160;168;49mhi'). The continuation arrives with the next
    # read and re-sanitizes with the partial, so drop the fragment.
    s = re.sub(r"\x1b\[[0-9;:?]*$", "", s)
    if s.endswith("\x1b"):
        s = s[:-1]
    return s


def strip_ansi(s: str) -> str:
    """Strip SGR/erase, all other CSI, OSC, and APC/DCS sequences."""
    s = RE_APC_DCS.sub("", strip_osc(s or ""))
    s = RE_APC_DCS_UNCLOSED.sub("", s)
    return CSI_ESCAPE.sub("", s)


_CHAR_CELLS_CACHE: Dict[str, int] = {}


def _char_cells_uncached(ch: str) -> int:
    """Cell lookup via unicodedata (single C calls — keep, don't outsmart)."""
    category = unicodedata.category(ch)
    if category in ("Mn", "Me", "Cf"):
        return 0
    if category.startswith("C") and category != "Co":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def char_cells(ch: str) -> int:
    """Display cells for one character: wide=2, zero-width/control=0.

    Hot path (~9k calls/frame): a single dict lookup memoizes every
    codepoint — the rendered glyph set is a few hundred distinct chars,
    so after warmup ~all calls hit. Deliberately no ord()/branchy ASCII
    fast path: measured slower than the C-level unicodedata calls it
    tried to skip.
    """
    if not ch:
        return 0
    try:
        return _CHAR_CELLS_CACHE[ch]
    except KeyError:
        pass
    if ch in ("\n", "\r", "\t", "\x00"):
        cells = 0
    else:
        cells = _char_cells_uncached(ch)
    if len(_CHAR_CELLS_CACHE) < 4096:
        _CHAR_CELLS_CACHE[ch] = cells
    return cells


def cell_width(text: str) -> int:
    """Display cells of one line (stops at newline; tab counts 8)."""
    line = (text or "").split("\n")[0].split("\r")[-1]
    width = 0
    for ch in line:
        if ch == "\t":
            width += 8 - (width % 8)
        else:
            width += char_cells(ch)
    return width


def get_visible_width(s: str) -> int:
    """Display cells of styled text, ignoring ANSI/OSC sequences."""
    return cell_width(strip_ansi(s))


def _csi_end(s: str, i: int, n: int) -> int:
    """End index (exclusive) of the CSI sequence starting at ``s[i]``.

    Manual scan — measurably cheaper than a regex match per escape on
    this hot path. Reproduces the original two-phase semantics exactly:

    1. Regex path: ``ESC [ [0-9;:?]* [A-Za-z~]`` — params then an ASCII
       letter or ``~`` final.
    2. Fallback path (regex failed): scan for the first ``isalpha()``
       or backslash. Note ``~`` does NOT terminate this scan (it is
       only a final in phase 1), so a fallback scan runs past ``~`` —
       quirk preserved bit-for-bit (fuzz-verified).

    A bare ``ESC [`` at end-of-string consumes the rest.
    """
    j = i + 2
    while j < n and s[j] in "0123456789;:?":
        j += 1
    if j < n:
        c = s[j]
        if ("A" <= c <= "Z") or ("a" <= c <= "z") or c == "~":
            return j + 1
    while j < n:
        c = s[j]
        if c == "\\" or c.isalpha():
            return j + 1
        j += 1
    return n


def truncate_ansi(s: str, max_w: int, pad: bool = True) -> str:
    """Truncate styled text to `max_w` cells, preserving ANSI sequences.

    Wide glyphs straddling the cut are dropped whole; combining marks
    following a kept base travel with it. The result always ends with
    SGR reset and, when `pad` is set, trailing spaces to `max_w` cells.
    """
    s = strip_osc(s or "")
    max_w = max(0, int(max_w))
    visible = 0
    result: List[str] = []
    i = 0
    n = len(s)
    cache = _CHAR_CELLS_CACHE

    while i < n:
        ch = s[i]
        if ch == "\x1b":
            if i + 1 < n and s[i + 1] == "[":
                end = _csi_end(s, i, n)
                result.append(s[i:end])
                i = end
                continue
            if i + 1 < n and s[i + 1] in "_PX^":
                # APC/DCS/SOS/PM: zero-width atomic — keep whole or
                # drop whole (never truncate mid-payload: a cut
                # base64 chunk corrupts the image AND the frame).
                term = s.find("\x1b\\", i + 2)
                bel = s.find("\x07", i + 2)
                if bel != -1 and (term == -1 or bel < term):
                    end = bel + 1
                elif term != -1:
                    end = term + 2
                else:
                    break  # unclosed: drop the fragment
                result.append(s[i:end])
                i = end
                continue
            # Lone ESC (no CSI introducer): zero-width, keep verbatim.
            result.append(ch)
            i += 1
            continue
        # Plain run until the next ESC / newline: slice in bulk instead
        # of per-char appends, counting cached cells with early exit.
        j = i
        run_cells = 0
        while j < n:
            c = s[j]
            if c == "\x1b" or c == "\n":
                break
            if c == "\r":
                j += 1
                continue
            if c == "\t":
                step = 8 - ((visible + run_cells) % 8)
                if visible + run_cells + step > max_w:
                    break
                run_cells += step
                j += 1
                continue
            try:
                w = cache[c]
            except KeyError:
                w = char_cells(c)
            if w and visible + run_cells + w > max_w:
                break
            run_cells += w
            j += 1
        if j > i:
            chunk = s[i:j]
            if "\t" in chunk or "\r" in chunk:
                # Rare: tabs/CRs need expansion — fall back to per-char.
                for c in chunk:
                    if c == "\r":
                        continue
                    if c == "\t":
                        step = 8 - (visible % 8)
                        result.append(" " * step)
                        visible += step
                    else:
                        result.append(c)
                        visible += cache.get(c, 0)
            else:
                result.append(chunk)
                visible += run_cells
            i = j
            continue
        if j < n and s[j] == "\n":
            break
        # j == i means the very next char overflows: stop (wide glyph
        # straddling the cut is dropped whole, per contract).
        break

    if pad and visible < max_w:
        result.append(" " * (max_w - visible))

    result.append("\x1b[0m")
    return "".join(result)


# --- Optional Rust accelerator (pix_trix_core cdylib) -------------------
# Loaded transparently: when libpix_trix_core.so sits next to the crate
# target dir (or PIX_TRIX_CORE_LIB points at it), strip_ansi,
# get_visible_width and truncate_ansi route through zero-allocation Rust.
# Any load failure (or PIX_TRIX_CORE_DISABLE=1) keeps pure-Python paths.
_PIX_TRIX_CORE = None


def _load_pix_trix_core():
    global _PIX_TRIX_CORE
    if _PIX_TRIX_CORE is not None:
        return _PIX_TRIX_CORE
    if os.environ.get("PIX_TRIX_CORE_DISABLE") == "1":
        return None

    import ctypes
    import pathlib
    candidates = []
    try:
        here = pathlib.Path(__file__).resolve()
        # cli/src/magic/termcells.py -> cli/native/pix_trix_core/...
        cli_root = here.parents[2]
        candidates.append(cli_root / "native" / "pix_trix_core" / "target"
                          / "release" / "libpix_trix_core.so")
        candidates.append(cli_root / "native" / "pix_trix_core" / "target"
                          / "release" / "libpix_trix_core.dylib")
    except Exception:
        pass
    env = os.environ.get("PIX_TRIX_CORE_LIB")
    if env:
        import pathlib as _pl
        candidates.insert(0, _pl.Path(env))
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            lib = ctypes.CDLL(str(cand))
            lib.pix_strip_ansi.argtypes = [ctypes.c_char_p]
            lib.pix_strip_ansi.restype = ctypes.c_void_p
            lib.pix_visible_width.argtypes = [ctypes.c_char_p]
            lib.pix_visible_width.restype = ctypes.c_size_t
            lib.pix_truncate_ansi.argtypes = [ctypes.c_char_p,
                                              ctypes.c_size_t, ctypes.c_bool]
            lib.pix_truncate_ansi.restype = ctypes.c_void_p
            lib.pix_free_str.argtypes = [ctypes.c_void_p]
            lib.pix_free_str.restype = None
            if hasattr(lib, "pix_truncate_ansi_batch"):
                lib.pix_truncate_ansi_batch.argtypes = [
                    ctypes.c_char_p, ctypes.c_size_t, ctypes.c_bool]
                lib.pix_truncate_ansi_batch.restype = ctypes.c_void_p
            if hasattr(lib, "pix_decode_tmux_octal") and hasattr(lib, "pix_free_bytes"):
                lib.pix_decode_tmux_octal.argtypes = [
                    ctypes.c_char_p, ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_size_t)]
                lib.pix_decode_tmux_octal.restype = ctypes.c_void_p
                lib.pix_free_bytes.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                lib.pix_free_bytes.restype = None
            for sym in ("pix_strip_ansi_batch", "pix_collapse_overstruck_line",
                        "pix_collapse_overstruck_batch",
                        "pix_strip_osc_and_vt", "pix_sanitize_stream_tail"):
                if hasattr(lib, sym):
                    fn = getattr(lib, sym)
                    fn.argtypes = [ctypes.c_char_p]
                    fn.restype = ctypes.c_void_p
            if hasattr(lib, "pix_sanitize_stream_fast"):
                lib.pix_sanitize_stream_fast.argtypes = [
                    ctypes.c_char_p, ctypes.POINTER(ctypes.c_int32)]
                lib.pix_sanitize_stream_fast.restype = ctypes.c_void_p
            if hasattr(lib, "pix_vt_new") and hasattr(lib, "pix_vt_render"):
                lib.pix_vt_new.argtypes = [ctypes.c_uint16, ctypes.c_uint16]
                lib.pix_vt_new.restype = ctypes.c_void_p
                lib.pix_vt_free.argtypes = [ctypes.c_void_p]
                lib.pix_vt_free.restype = None
                lib.pix_vt_feed.argtypes = [
                    ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
                lib.pix_vt_feed.restype = None
                lib.pix_vt_resize.argtypes = [
                    ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
                lib.pix_vt_resize.restype = None
                lib.pix_vt_render.argtypes = [ctypes.c_void_p]
                lib.pix_vt_render.restype = ctypes.c_void_p
                if hasattr(lib, "pix_vt_render_tail"):
                    lib.pix_vt_render_tail.argtypes = [
                        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t,
                        ctypes.c_bool,
                    ]
                    lib.pix_vt_render_tail.restype = ctypes.c_void_p
            if hasattr(lib, "pix_png_to_kitty_rgba") and hasattr(lib, "pix_free_bytes"):
                lib.pix_png_to_kitty_rgba.argtypes = [
                    ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_size_t),
                ]
                lib.pix_png_to_kitty_rgba.restype = ctypes.c_void_p
            if hasattr(lib, "pix_frame_diff"):
                lib.pix_frame_diff.argtypes = [
                    ctypes.c_char_p, ctypes.c_char_p,
                    ctypes.c_size_t, ctypes.c_size_t,
                    ctypes.c_bool, ctypes.POINTER(ctypes.c_size_t),
                ]
                lib.pix_frame_diff.restype = ctypes.c_void_p
            if hasattr(lib, "pix_mux_hub_new"):
                lib.pix_mux_hub_new.argtypes = [ctypes.c_char_p, ctypes.c_int]
                lib.pix_mux_hub_new.restype = ctypes.c_void_p
                lib.pix_mux_hub_free.argtypes = [ctypes.c_void_p]
                lib.pix_mux_hub_free.restype = None
                lib.pix_mux_hub_register_pane.argtypes = [
                    ctypes.c_void_p, ctypes.c_char_p,
                    ctypes.c_uint16, ctypes.c_uint16,
                    ctypes.c_char_p, ctypes.c_size_t,
                ]
                lib.pix_mux_hub_register_pane.restype = None
                lib.pix_mux_hub_unregister_pane.argtypes = [
                    ctypes.c_void_p, ctypes.c_char_p,
                ]
                lib.pix_mux_hub_unregister_pane.restype = None
                lib.pix_mux_hub_switch_session.argtypes = [
                    ctypes.c_void_p, ctypes.c_char_p,
                ]
                lib.pix_mux_hub_switch_session.restype = None
                lib.pix_mux_hub_take_lifecycle_dirty.argtypes = [ctypes.c_void_p]
                lib.pix_mux_hub_take_lifecycle_dirty.restype = ctypes.c_bool
                lib.pix_mux_hub_render_tail_if_dirty.argtypes = [
                    ctypes.c_void_p, ctypes.c_char_p,
                    ctypes.c_size_t, ctypes.c_size_t,
                    ctypes.c_bool, ctypes.c_bool,
                ]
                lib.pix_mux_hub_render_tail_if_dirty.restype = ctypes.c_void_p
                if hasattr(lib, "pix_mux_hub_feed_test_line"):
                    lib.pix_mux_hub_feed_test_line.argtypes = [
                        ctypes.c_void_p, ctypes.c_char_p,
                    ]
                    lib.pix_mux_hub_feed_test_line.restype = None
            if hasattr(lib, "pix_mux_compose_card"):
                lib.pix_mux_compose_card.argtypes = [
                    ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                    ctypes.c_size_t, ctypes.c_size_t,
                ]
                lib.pix_mux_compose_card.restype = ctypes.c_void_p
            if hasattr(lib, "pix_reflow_preview_lines"):
                lib.pix_reflow_preview_lines.argtypes = [
                    ctypes.c_char_p, ctypes.c_ssize_t,
                    ctypes.POINTER(ctypes.c_size_t),
                ]
                lib.pix_reflow_preview_lines.restype = ctypes.c_void_p
            if hasattr(lib, "pix_pan_preview_lines"):
                lib.pix_pan_preview_lines.argtypes = [
                    ctypes.c_char_p, ctypes.c_ssize_t, ctypes.c_ssize_t,
                ]
                lib.pix_pan_preview_lines.restype = ctypes.c_void_p
            _PIX_TRIX_CORE = lib
            return lib
        except Exception:
            continue
    return None



def _pix_cstr(lib, ptr) -> str:
    import ctypes
    if not ptr:
        return ""
    try:
        out = ctypes.string_at(ptr).decode("utf-8", "replace")
    finally:
        try:
            lib.pix_free_str(ptr)
        except Exception:
            pass
    return out


def pix_trix_core_available() -> bool:
    """True when the Rust accelerator loaded (pure-Python otherwise)."""
    try:
        return _load_pix_trix_core() is not None
    except Exception:
        return False


_strip_ansi_py = strip_ansi
_get_visible_width_py = get_visible_width
_truncate_ansi_py = truncate_ansi


def strip_ansi(s: str) -> str:
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is None or not s or "\x1b" not in s:
        return _strip_ansi_py(s)
    try:
        return _pix_cstr(lib, lib.pix_strip_ansi(s.encode("utf-8", "replace")))
    except Exception:
        return _strip_ansi_py(s)


def get_visible_width(s: str) -> int:
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is None or not s:
        return _get_visible_width_py(s)
    try:
        if "\x1b" not in s:
            return _get_visible_width_py(s)
        return int(lib.pix_visible_width(s.encode("utf-8", "replace")))
    except Exception:
        return _get_visible_width_py(s)


def truncate_ansi(s: str, max_w: int, pad: bool = True) -> str:
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is None:
        return _truncate_ansi_py(s, max_w, pad)
    try:
        return _pix_cstr(lib, lib.pix_truncate_ansi(
            (s or "").encode("utf-8", "replace"),
            max(0, int(max_w)), bool(pad)))
    except Exception:
        return _truncate_ansi_py(s, max_w, pad)


def _join_batch_lines(lines: List[str]) -> str:
    """Fast-path NUL/newline-safe batch join without per-line Python loops."""
    try:
        joined = "\n".join(lines)
        if joined.count("\n") == len(lines) - 1:
            return joined
    except TypeError:
        pass
    return "\n".join((ln or "").replace("\n", " ") for ln in lines)


def truncate_ansi_batch(lines: List[str], max_w: int, pad: bool = True) -> List[str]:
    """Truncate/pad a list of ANSI lines in one Rust FFI crossing when available."""
    if not lines:
        return []
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_truncate_ansi_batch"):
        try:
            joined = _join_batch_lines(lines)
            out = _pix_cstr(lib, lib.pix_truncate_ansi_batch(
                joined.encode("utf-8", "replace"),
                max(0, int(max_w)), bool(pad)))
            return out.split("\n")
        except Exception:
            pass
    return [truncate_ansi(ln, max_w, pad) for ln in lines]


def _decode_tmux_octal_py(payload: str) -> bytes:
    out = bytearray()
    i = 0
    n = len(payload)
    while i < n:
        ch = payload[i]
        if ch == "\\" and i + 3 < n and all("0" <= c <= "7" for c in payload[i + 1:i + 4]):
            out.append(int(payload[i + 1:i + 4], 8))
            i += 4
        else:
            out.extend(ch.encode("utf-8", "replace"))
            i += 1
    return bytes(out)


def decode_tmux_octal(payload: str) -> bytes:
    """Decode tmux control-mode %output octal escapes to raw bytes (Rust FFI accelerated)."""
    if not payload:
        return b""
    if "\\" not in payload:
        return payload.encode("utf-8", "replace")
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_decode_tmux_octal"):
        import ctypes
        try:
            raw = payload.encode("utf-8", "replace")
            out_len = ctypes.c_size_t(0)
            ptr = lib.pix_decode_tmux_octal(raw, len(raw), ctypes.byref(out_len))
            if ptr:
                try:
                    return ctypes.string_at(ptr, out_len.value)
                finally:
                    lib.pix_free_bytes(ptr, out_len.value)
            return b""
        except Exception:
            pass
    return _decode_tmux_octal_py(payload)


def strip_ansi_batch(lines: List[str]) -> List[str]:
    """Strip ANSI sequences from a list of lines in one Rust FFI crossing."""
    if not lines:
        return []
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_strip_ansi_batch"):
        try:
            joined = _join_batch_lines(lines)
            if "\x1b" not in joined:
                return joined.split("\n")
            out = _pix_cstr(lib, lib.pix_strip_ansi_batch(
                joined.encode("utf-8", "replace")))
            return out.split("\n")
        except Exception:
            pass
    return [strip_ansi(ln) for ln in lines]


def _collapse_overstruck_line_py(line: str) -> str:
    """Pure-Python fallback for collapse_overstruck_line."""
    line = RE_CURSOR_LINE_RETURN.sub("\r", line)
    if FRAME_RETRACT in line:
        line = line.replace(FRAME_RETRACT, "\r")
    col_mark = BURST_COL_MARK
    gap = _PaintBurst.GAP
    gap_glyph = _PaintBurst.GAP_GLYPH

    def _strip_mark(seg: str):
        if seg.startswith(col_mark):
            semi = seg.find(";", len(col_mark))
            digits = seg[len(col_mark):semi] if semi != -1 else ""
            if semi != -1 and digits.isdigit():
                rest = seg[semi + 1:]
                semi2 = rest.find(";")
                mask = rest[:semi2] if semi2 != -1 else ""
                if semi2 != -1 and mask and all(c in "01" for c in mask):
                    return max(0, int(digits) - 1), rest[semi2 + 1:], mask
                return max(0, int(digits) - 1), rest, ""
            return 0, seg[len(col_mark):], ""
        return 0, seg, ""

    if "\r" not in line:
        _, seg, _ = _strip_mark(line)
        if gap_glyph in seg:
            seg = seg.replace(gap_glyph, "")
        if gap is not None and isinstance(gap, str) and gap in seg:
            seg = seg.replace(gap, "")
        return seg
    buf: List[List[str]] = []
    for seg in line.split("\r"):
        col0, seg, mask = _strip_mark(seg)
        seg_cells = _split_styled_cells(seg)
        if col0 > len(buf):
            buf = buf + [[" "] for _ in range(col0 - len(buf))]
        if mask:
            painted = [off for off, bit in enumerate(mask) if bit == "1"]
            last_painted = painted[-1] if painted else -1
            end = col0 + last_painted + 1
            if end > len(buf):
                buf = buf + [[" "] for _ in range(end - len(buf))]
            for off, (bit, cell) in enumerate(zip(mask, seg_cells)):
                if bit == "1" and not (len(cell) == 1 and cell[0] == gap_glyph):
                    buf[col0 + off] = list(cell)
            buf = buf[:end]
            while buf and buf[-1] == [" "]:
                buf.pop()
        else:
            end = col0 + len(seg_cells)
            if end >= len(buf):
                buf = buf[:col0] + [list(cell) for cell in seg_cells]
            else:
                buf = (buf[:col0] + [list(cell) for cell in seg_cells]
                       + buf[end:])
    out = "".join(part for cell in buf for part in cell if part is not gap)
    if gap_glyph in out:
        out = out.replace(gap_glyph, "")
    return out


def collapse_overstruck_line(line: str) -> str:
    """Rust-accelerated _collapse_overstruck_line with pure-Python fallback."""
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_collapse_overstruck_line"):
        try:
            return _pix_cstr(lib, lib.pix_collapse_overstruck_line(
                (line or "").encode("utf-8", "replace")))
        except Exception:
            pass
    return _collapse_overstruck_line_py(line or "")


def collapse_overstruck_batch(lines: List[str]) -> List[str]:
    """Rust-accelerated batch _collapse_overstruck_line with pure-Python fallback."""
    if not lines:
        return []
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_collapse_overstruck_batch"):
        try:
            joined = _join_batch_lines(lines)
            if ("\r" not in joined and "\x1b" not in joined
                    and "\x1e" not in joined and "\x1dC" not in joined
                    and "\ue000" not in joined):
                return joined.split("\n")
            out = _pix_cstr(lib, lib.pix_collapse_overstruck_batch(
                joined.encode("utf-8", "replace")))
            return out.split("\n")
        except Exception:
            pass
    return [_collapse_overstruck_line_py(ln or "") for ln in lines]


def vt_grid_available() -> bool:
    """True when the Rust vt100 grid FFI is loaded."""
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    return lib is not None and hasattr(lib, "pix_vt_new")


class RustVtGrid:
    """In-memory Rust vt100 terminal grid fed by raw PTY / %output bytes."""

    def __init__(self, rows: int = 24, cols: int = 80):
        self._lib = _PIX_TRIX_CORE or _load_pix_trix_core()
        if self._lib is None or not hasattr(self._lib, "pix_vt_new"):
            raise RuntimeError("pix_trix_core vt100 grid unavailable")
        self._ptr = self._lib.pix_vt_new(
            max(1, min(int(rows), 65535)),
            max(1, min(int(cols), 65535)),
        )

    def feed(self, data: bytes) -> None:
        if self._ptr and data:
            self._lib.pix_vt_feed(self._ptr, data, len(data))

    def resize(self, rows: int, cols: int) -> None:
        if self._ptr:
            self._lib.pix_vt_resize(
                self._ptr,
                max(1, min(int(rows), 65535)),
                max(1, min(int(cols), 65535)),
            )

    def render_lines(self) -> List[str]:
        if not self._ptr:
            return []
        s = _pix_cstr(self._lib, self._lib.pix_vt_render(self._ptr))
        return s.split("\n") if s else []

    def render_tail(self, max_lines: int, max_w: int = 0, pad: bool = False) -> List[str]:
        if not self._ptr:
            return []
        if hasattr(self._lib, "pix_vt_render_tail"):
            s = _pix_cstr(self._lib, self._lib.pix_vt_render_tail(
                self._ptr, max(0, int(max_lines)), max(0, int(max_w)), bool(pad)))
            return s.split("\n") if s else []
        lines = self.render_lines()
        while lines and not strip_ansi(lines[-1]).strip():
            lines.pop()
        if max_lines > 0 and len(lines) > max_lines:
            lines = lines[-max_lines:]
        if max_w > 0:
            lines = truncate_ansi_batch(lines, max_w, pad=pad)
        return lines

    def close(self) -> None:
        ptr = getattr(self, "_ptr", None)
        if ptr:
            self._ptr = None
            try:
                self._lib.pix_vt_free(ptr)
            except Exception:
                pass

    def __del__(self):
        self.close()


def compose_mux_card(b_col: str, title_core: str, tail_lines: List[str],
                     w: int, h: int) -> Optional[List[str]]:
    """Compose a full bordered mux card in one Rust FFI call, or return None."""
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is None or not hasattr(lib, "pix_mux_compose_card"):
        return None
    try:
        body_joined = _join_batch_lines(tail_lines) if tail_lines else ""
        s = _pix_cstr(lib, lib.pix_mux_compose_card(
            (b_col or "").encode("utf-8", "replace"),
            (title_core or "").encode("utf-8", "replace"),
            body_joined.encode("utf-8", "replace"),
            max(14, int(w)),
            max(3, int(h)),
        ))
        return s.split("\n") if s else None
    except Exception:
        return None


def png_to_kitty_rgba(path: str, max_w: int, max_h: int):
    """Fast Rust PNG decode + RGBA downscale; returns (w, h, rgba_bytes) or None."""
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is None or not hasattr(lib, "pix_png_to_kitty_rgba"):
        return None
    import ctypes
    try:
        ow = ctypes.c_uint32(0)
        oh = ctypes.c_uint32(0)
        olen = ctypes.c_size_t(0)
        ptr = lib.pix_png_to_kitty_rgba(
            str(path).encode("utf-8", "replace"),
            max(1, int(max_w)), max(1, int(max_h)),
            ctypes.byref(ow), ctypes.byref(oh), ctypes.byref(olen),
        )
        if not ptr:
            return None
        try:
            raw = ctypes.string_at(ptr, olen.value)
        finally:
            lib.pix_free_bytes(ptr, olen.value)
        return int(ow.value), int(oh.value), raw
    except Exception:
        return None


def frame_diff(prev_buf: Optional[str], cur_buf: str,
               last_h: int, height: int) -> Optional[Tuple[str, int]]:
    """Rust row-level frame diff returning (dec2026_payload, rows_written) or None."""
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is None or not hasattr(lib, "pix_frame_diff"):
        return None
    import ctypes
    try:
        out_rows = ctypes.c_size_t(0)
        has_prev = prev_buf is not None
        prev_b = (prev_buf or "").encode("utf-8", "replace")
        cur_b = (cur_buf or "").encode("utf-8", "replace")
        ptr = lib.pix_frame_diff(
            prev_b, cur_b,
            max(0, int(last_h)), max(0, int(height)),
            bool(has_prev), ctypes.byref(out_rows),
        )
        if not ptr:
            return ("", 0)
        payload = _pix_cstr(lib, ptr)
        return (payload, int(out_rows.value))
    except Exception:
        return None


def mux_hub_available() -> bool:
    """True when the Rust PixMuxHub background tmux -C reader is loaded."""
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    return lib is not None and hasattr(lib, "pix_mux_hub_new")


class RustMuxHub:
    """Off-GIL Rust tmux -C %output decoder + multi-pane vt100 hub."""

    def __init__(self, sock_args: str = "", wake_fd: int = -1):
        self._lib = _PIX_TRIX_CORE or _load_pix_trix_core()
        if self._lib is None or not hasattr(self._lib, "pix_mux_hub_new"):
            raise RuntimeError("pix_trix_core PixMuxHub unavailable")
        self._ptr = self._lib.pix_mux_hub_new(
            (sock_args or "").encode("utf-8", "replace"),
            int(wake_fd) if wake_fd is not None else -1,
        )

    def register_pane(self, pane_id: str, rows: int, cols: int,
                      seed: bytes = b"") -> None:
        if not self._ptr or not pane_id:
            return
        self._lib.pix_mux_hub_register_pane(
            self._ptr,
            pane_id.encode("utf-8", "replace"),
            max(1, min(int(rows), 65535)),
            max(1, min(int(cols), 65535)),
            seed or b"",
            len(seed or b""),
        )

    def unregister_pane(self, pane_id: str) -> None:
        if self._ptr and pane_id:
            self._lib.pix_mux_hub_unregister_pane(
                self._ptr, pane_id.encode("utf-8", "replace"))

    def switch_session(self, session: str) -> None:
        if self._ptr and session:
            self._lib.pix_mux_hub_switch_session(
                self._ptr, session.encode("utf-8", "replace"))

    def take_lifecycle_dirty(self) -> bool:
        if not self._ptr:
            return False
        return bool(self._lib.pix_mux_hub_take_lifecycle_dirty(self._ptr))

    def render_tail_if_dirty(self, pane_id: str, max_lines: int,
                             max_w: int = 0, pad: bool = False,
                             force: bool = False) -> Optional[List[str]]:
        if not self._ptr or not pane_id:
            return None
        ptr = self._lib.pix_mux_hub_render_tail_if_dirty(
            self._ptr,
            pane_id.encode("utf-8", "replace"),
            max(0, int(max_lines)),
            max(0, int(max_w)),
            bool(pad),
            bool(force),
        )
        if not ptr:
            return None
        s = _pix_cstr(self._lib, ptr)
        return s.split("\n") if s else []

    def feed_test_line(self, line: bytes) -> None:
        if self._ptr and hasattr(self._lib, "pix_mux_hub_feed_test_line"):
            self._lib.pix_mux_hub_feed_test_line(self._ptr, line)

    def close(self) -> None:
        ptr = getattr(self, "_ptr", None)
        if ptr:
            self._ptr = None
            try:
                self._lib.pix_mux_hub_free(ptr)
            except Exception:
                pass

    def __del__(self):
        self.close()


def compose_mux_card(b_col: str, title_core: str, tail_lines: List[str],
                     w: int, h: int) -> Optional[List[str]]:
    """Compose a full bordered mux card in one Rust FFI call, or return None."""
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is None or not hasattr(lib, "pix_mux_compose_card"):
        return None
    try:
        body_joined = _join_batch_lines(tail_lines) if tail_lines else ""
        s = _pix_cstr(lib, lib.pix_mux_compose_card(
            (b_col or "").encode("utf-8", "replace"),
            (title_core or "").encode("utf-8", "replace"),
            body_joined.encode("utf-8", "replace"),
            max(14, int(w)),
            max(3, int(h)),
        ))
        return s.split("\n") if s else None
    except Exception:
        return None


_PREVIEW_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?><=]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[PX^_][^\x1b]*\x1b\\"
)
_PREVIEW_FILLER = set(" ││─┼┌┐└┘├┤┬┴╭╮╰╯─━┃│")


def _reflow_preview_lines_py(raw_lines: List[str], width: int) -> List[str]:
    """Pure-Python fallback for reflow_preview_lines."""
    try:
        if width <= 0:
            return list(raw_lines or [])
        per_row: List[List[str]] = []
        for ln in raw_lines or []:
            row_out: List[str] = []
            try:
                if get_visible_width(ln) <= width:
                    per_row.append([ln])
                    continue
                cur_sgr = ""
                segs: List[tuple] = []
                pos = 0
                for m in _PREVIEW_ANSI_RE.finditer(ln):
                    if m.start() > pos:
                        for ch in ln[pos:m.start()]:
                            segs.append((ch, cur_sgr, char_cells(ch)))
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
                        segs.append((ch, cur_sgr, char_cells(ch)))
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
                        while buf and len(buf[-1]) == 1 and buf[-1] in (" ", "\t"):
                            buf.pop()
                        row_out.append("".join(buf) + "\x1b[0m")

                buf: List[str] = []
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
        compact: List[str] = []
        for ln, wraps in zip(raw_lines or [], per_row):
            try:
                was_blank = not strip_ansi(ln).strip()
            except Exception:
                was_blank = False
            kept = []
            for w in wraps:
                try:
                    s = strip_ansi(w).strip()
                except Exception:
                    s = (w or "").strip()
                if not s:
                    continue
                if all(c in _PREVIEW_FILLER or not c.strip() for c in s):
                    continue
                kept.append(w)
            if kept:
                compact.extend(kept)
            elif was_blank:
                compact.append("")
        return compact
    except Exception:
        return list(raw_lines or [])


def reflow_preview_lines(raw_lines: List[str], width: int) -> List[str]:
    """Rust-accelerated reflow_preview_lines with pure-Python fallback."""
    if not raw_lines:
        return []
    if width <= 0:
        return list(raw_lines)
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_reflow_preview_lines"):
        import ctypes
        try:
            joined = _join_batch_lines(raw_lines)
            out_count = ctypes.c_size_t(0)
            ptr = lib.pix_reflow_preview_lines(
                joined.encode("utf-8", "replace"),
                int(width),
                ctypes.byref(out_count),
            )
            out = _pix_cstr(lib, ptr)
            if out_count.value == 0:
                return []
            return out.split("\n")
        except Exception:
            pass
    return _reflow_preview_lines_py(raw_lines, width)


def _pan_preview_lines_py(raw_lines: List[str], width: int,
                          xoff: int = 0) -> List[str]:
    """Pure-Python fallback for pan_preview_lines."""
    try:
        out: List[str] = []
        for ln in raw_lines or []:
            try:
                if get_visible_width(ln) <= width and xoff <= 0:
                    out.append(ln)
                    continue
                cur_sgr = ""
                cells: List[tuple] = []
                pos = 0
                for m in _PREVIEW_ANSI_RE.finditer(ln):
                    if m.start() > pos:
                        for ch in ln[pos:m.start()]:
                            cells.append((ch, cur_sgr, char_cells(ch)))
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
                        cells.append((ch, cur_sgr, char_cells(ch)))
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
        return list(raw_lines or [])


def pan_preview_lines(raw_lines: List[str], width: int,
                      xoff: int = 0) -> List[str]:
    """Rust-accelerated pan_preview_lines with pure-Python fallback."""
    if not raw_lines:
        return []
    lib = _PIX_TRIX_CORE or _load_pix_trix_core()
    if lib is not None and hasattr(lib, "pix_pan_preview_lines"):
        try:
            joined = _join_batch_lines(raw_lines)
            out = _pix_cstr(lib, lib.pix_pan_preview_lines(
                joined.encode("utf-8", "replace"),
                int(width),
                int(xoff),
            ))
            return out.split("\n")
        except Exception:
            pass
    return _pan_preview_lines_py(raw_lines, width, xoff)
