#!/usr/bin/env python3
"""
Pixel preview renderer for trix col3 (kitty / sixel / chafa / ascii).

Negotiates the richest protocol the terminal speaks, then turns a PNG
path into frame lines at a cell budget:

- ``kitty`` — kitty graphics protocol (chunked base64, placement ids).
- ``sixel`` — DEC sixel via ``img2sixel``/``sixel`` when present.
- ``chafa`` — ``chafa --format symbols`` half-block art (always
  available in PiX OS: ~/.local/bin/chafa fallback).
- ``ascii`` — pure-Python luminance ramp; zero dependencies, the
  guaranteed floor so previews never render blank.

Detection is env-first (TERM_PROGRAM, KITTY_WINDOW_ID, SIXEL caps),
never a blocking query: trix paints at 10fps and must not stall on
a terminal that never answers DA1. Callers pass explicit ``protocol``
to pin a renderer (tests, --preview-proto).
"""

from __future__ import annotations

import base64
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

PROTOCOLS = ("kitty", "sixel", "chafa", "ascii")

RunFn = Callable[..., Any]


def detect_protocol(env: Optional[Dict[str, str]] = None) -> str:
    """Richest pixel protocol this terminal speaks (env-only, no queries).

    Kitty needs STRONG evidence: TERM=xterm-kitty alone is a lie that
    propagates through ssh/tmux to terminals with partial or no kitty
    support (fragments + misplaced strips). Bare-xterm-kitty falls
    through to chafa — always correct, merely less pretty. Override
    with PIXOS_PREVIEW_PROTO=kitty|sixel|chafa|ascii.
    """
    e = env if env is not None else os.environ
    forced = (e.get("PIXOS_PREVIEW_PROTO") or "").lower()
    if forced in PROTOCOLS:
        return forced
    term_program = (e.get("TERM_PROGRAM") or "").lower()
    term = (e.get("TERM") or "").lower()
    if e.get("KITTY_WINDOW_ID") or "kitty" in term_program:
        return "kitty"
    if "wezterm" in term_program or e.get("WEZTERM_PANE"):
        return "kitty"  # wezterm implements kitty graphics
    if "foot" in term_program or term.startswith("foot"):
        return "sixel" if _has_sixel_bin() else "chafa"
    if "sixel" in term or e.get("SIXEL_CAPABLE") == "1":
        return "sixel"
    if term_program in ("mintty",) or "mlterm" in term_program:
        return "sixel"
    return "chafa"


def _has_sixel_bin() -> bool:
    return shutil.which("img2sixel") is not None or shutil.which("sixel") is not None


def _chafa_bin() -> Optional[str]:
    found = shutil.which("chafa")
    if found:
        return found
    cand = Path.home() / ".local" / "bin" / "chafa"
    return str(cand) if cand.exists() else None


# ---------------------------------------------------------------------------
# PNG decode (stdlib-only; enough for thumbs)
# ---------------------------------------------------------------------------


def read_png_rgba(path: str) -> Tuple[int, int, List[bytes]]:
    """Decode a PNG into (width, height, rows-of-RGBA-bytes).

    PIL-first (0.18s for 1920x1200) with a stdlib fallback (~8s same
    file — the trix freeze when it ran on the TUI thread every frame).
    Supports 8-bit color types 0/2/3/4/6 (grayscale, RGB, palette,
    gray+alpha, RGBA), non-interlaced. Raises ValueError otherwise —
    callers fall back to the next renderer.
    """
    try:
        from PIL import Image  # type: ignore

        with Image.open(path) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            px = rgba.tobytes()
            stride = w * 4
            return w, h, [px[y * stride:(y + 1) * stride] for y in range(h)]
    except ImportError:
        pass
    except Exception as e:
        raise ValueError(f"PIL decode failed: {e}")
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, width, height, bit_depth, color_type = 8, 0, 0, 0, 0
    palette: bytes = b""
    trns: bytes = b""
    idat = bytearray()
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, comp, filt, inter = struct.unpack(
                ">IIBBBBB", chunk)
            if bit_depth != 8 or comp != 0 or filt != 0 or inter != 0:
                raise ValueError("unsupported PNG variant")
            if color_type not in (0, 2, 3, 4, 6):
                raise ValueError(f"unsupported color type {color_type}")
        elif ctype == b"PLTE":
            palette = chunk
        elif ctype == b"tRNS":
            trns = chunk
        elif ctype == b"IDAT":
            idat += chunk
        elif ctype == b"IEND":
            break
        pos += 12 + length
    if not width or not height:
        raise ValueError("missing IHDR")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    stride = width * channels
    raw = zlib.decompress(bytes(idat))
    rows: List[bytes] = []
    prev = bytearray(stride)
    p = 0
    for _ in range(height):
        f = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        if f == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif f == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif f == 3:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif f == 4:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                pp = a + b - c
                pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        elif f != 0:
            raise ValueError(f"bad filter {f}")
        prev = line
        if color_type == 2:
            rows.append(b"".join(bytes(line[i:i + 3]) + b"\xff"
                                 for i in range(0, stride, 3)))
        elif color_type == 6:
            rows.append(bytes(line))
        elif color_type == 0:
            rows.append(b"".join(bytes([v]) * 3 + b"\xff" for v in line))
        elif color_type == 3:
            out = bytearray()
            for idx in line:
                base = idx * 3
                if base + 3 <= len(palette):
                    out += palette[base:base + 3]
                else:
                    out += b"\x00\x00\x00"
                out.append(trns[idx] if idx < len(trns) else 0xFF)
            rows.append(bytes(out))
        else:  # color_type == 4 (gray + alpha)
            out = bytearray()
            for i in range(0, stride, 2):
                out += bytes([line[i]]) * 3 + bytes([line[i + 1]])
            rows.append(bytes(out))
    return width, height, rows


def scale_rgba(width: int, height: int, rows: List[bytes],
               max_w: int, max_h: int) -> Tuple[int, int, List[bytes]]:
    """Nearest-neighbor downscale into a cell budget (1px per cell min)."""
    max_w, max_h = max(1, max_w), max(1, max_h)
    if width <= max_w and height <= max_h:
        return width, height, rows
    fx, fy = width / max_w, height / max_h
    f = max(fx, fy)
    nw, nh = max(1, int(width / f)), max(1, int(height / f))
    out = []
    for y in range(nh):
        src = rows[min(height - 1, int(y * f))]
        out.append(b"".join(src[min(width - 1, int(x * f)) * 4:
                               min(width - 1, int(x * f)) * 4 + 4]
                            for x in range(nw)))
    return nw, nh, out


# ---------------------------------------------------------------------------
# renderers
# ---------------------------------------------------------------------------

def render_ascii(path: str, width: int, height: int) -> List[str]:
    """Half-block art (stdlib-only, guaranteed floor).

    Two pixel rows per cell row (▀ with fg=top, bg=bottom): matches
    the 1:2 cell aspect so the floor isn't a stretched strip, and
    doubles vertical resolution over one-char-per-pixel.
    """
    try:
        w, h, rows = read_png_rgba(path)
    except Exception as e:
        return [f"(preview unreadable: {e})"]
    cols = max(1, width - 2)
    w, h, rows = scale_rgba(w, h, rows, cols, max(1, height * 2))
    lines = []
    for y in range(0, h, 2):
        top, bot = rows[y], rows[min(h - 1, y + 1)]
        chars = []
        for i in range(0, len(top), 4):
            r1, g1, b1 = top[i], top[i + 1], top[i + 2]
            j = min(i, len(bot) - 4)
            r2, g2, b2 = bot[j], bot[j + 1], bot[j + 2]
            chars.append(f"\x1b[38;2;{r1};{g1};{b1};48;2;{r2};{g2};{b2}m▀\x1b[0m")
        lines.append("".join(chars))
    return lines[:max(1, height)]


def render_chafa(path: str, width: int, height: int,
                 run: Optional[RunFn] = None) -> List[str]:
    """Half-block art via the chafa binary (falls back to ascii)."""
    chafa = _chafa_bin()
    if chafa is None:
        return render_ascii(path, width, height)
    try:
        runner = run or subprocess.run
        res = runner([chafa, "--format", "symbols", "--symbols", "block",
                      "--size", f"{max(1, width - 2)}x{max(1, height)}",
                      path], capture_output=True, text=True, timeout=5.0)
        out = (getattr(res, "stdout", "") or "").rstrip("\n")
        if getattr(res, "returncode", 1) != 0 or not out.strip():
            return render_ascii(path, width, height)
        return out.splitlines()[:height]
    except Exception:
        return render_ascii(path, width, height)


def render_sixel(path: str, width: int, height: int,
                 run: Optional[RunFn] = None) -> List[str]:
    """DEC sixel via img2sixel (single escape blob, one logical line)."""
    conv = shutil.which("img2sixel") or shutil.which("sixel")
    if conv is None and run is None:
        return render_chafa(path, width, height, run=run)
    cmd = [conv or "img2sixel", "-w", str(max(1, (width - 2) * 8)),
           "-h", str(max(1, height * 16)), path]
    try:
        runner = run or subprocess.run
        res = runner(cmd, capture_output=True, timeout=5.0)
        blob = getattr(res, "stdout", b"") or b""
        if getattr(res, "returncode", 1) != 0 or b"\x1bP" not in blob:
            return render_chafa(path, width, height, run=run)
        text = blob.decode("utf-8", "replace") if isinstance(blob, bytes) else str(blob)
        return [text]
    except Exception:
        return render_chafa(path, width, height, run=run)


def render_kitty(path: str, width: int, height: int,
                 image_id: int = 31, placement_id: int = 1) -> List[str]:
    """Kitty graphics protocol (chunked RGBA, unicode placeholders).

    Exact geometry contract: returns exactly rows_n <= height lines,
    and the placement (c=cols, r=rows_n) matches the emitted
    placeholder block cell-for-cell — the terminal can neither gap
    nor bleed past the card. All transmit chunks ride on the FIRST
    placeholder row (zero extra frame rows); the image aspect-fits
    the cell budget at 2x supersampling. Callers must delete the
    image (a=d) when leaving the row.
    """
    cols = max(1, width - 2)
    rows_n = max(1, height)
    rust_rgba = None
    try:
        try:
            from magic.termcells import png_to_kitty_rgba
        except ImportError:
            from termcells import png_to_kitty_rgba  # type: ignore
        rust_rgba = png_to_kitty_rgba(path, cols * 8, rows_n * 16)
    except Exception:
        rust_rgba = None

    if rust_rgba is not None:
        w, h, raw = rust_rgba
    else:
        try:
            w, h, rows = read_png_rgba(path)
        except Exception as e:
            return [f"(preview unreadable: {e})"]
        # Pixel budget ≈ cell pixels at 8x16 (kitty downscales for smaller
        # fonts): cols*8 wide, rows*16 tall. Anything less upscales into
        # blur (a 57x36 bitmap on 232x144 cell px = 4x mush). Cell aspect
        # 1:2 is preserved by the 8:16 ratio — fitting in square-pixel
        # space renders every image as a tall strip (screenshot bug).
        w, h, rows = scale_rgba(w, h, rows, cols * 8, rows_n * 16)
        # Transmit cap: ~256KB RGBA (~340KB base64) per frame max. A big
        # fullscreen budget must shrink pixels, never ship megabytes.
        while w * h > 65536 and (w > 8 or h > 8):
            w2, h2, rows = scale_rgba(w, h, rows, max(8, w // 2), max(8, h // 2))
            if (w2, h2) == (w, h):
                break
            w, h = w2, h2
        raw = b"".join(rows)
    cols = max(1, min(cols, (w + 7) // 8))
    rows_n = max(1, min(rows_n, (h + 15) // 16))
    payload = base64.b64encode(raw).decode("ascii")
    esc = "\x1b"
    parts: List[str] = []
    first = True
    while payload:
        piece, payload = payload[:4096], payload[4096:]
        more = 1 if payload else 0
        if first:
            # a=t transmits WITHOUT displaying; the single a=p below
            # is the only display op (a=T would display twice — once
            # here, once at a=p — an offset double on quirky stacks).
            parts.append(f"{esc}_Gq=2,a=t,f=32,s={w},v={h},i={image_id},m={more};{piece}{esc}\\")
            first = False
        else:
            parts.append(f"{esc}_Gm={more},i={image_id};{piece}{esc}\\")
    parts.append(f"{esc}_Gq=2,a=p,p={placement_id},i={image_id},"
                 f"c={cols},r={rows_n};{esc}\\")
    ph = "\U0010EEEE"
    head = "".join(parts) + ph * cols
    return [head] + [ph * cols] * (rows_n - 1)


def kitty_delete(image_id: int = 31, placement_id: int = 1) -> str:
    """Delete sequence for a transmitted image (call on row change)."""
    return f"\x1b_Gq=2,a=d,d=I,i={image_id},p={placement_id};\x1b\\"


def kitty_delete_all() -> str:
    """Delete all kitty images/placements (call on TUI exit)."""
    return "\x1b_Gq=2,a=d,d=A;\x1b\\"


def render_preview(path: str, width: int, height: int,
                   protocol: Optional[str] = None,
                   run: Optional[RunFn] = None,
                   env: Optional[Dict[str, str]] = None,
                   image_id: int = 31,
                   placement_id: int = 1) -> List[str]:
    """Render a PNG into frame lines via the negotiated protocol."""
    proto = protocol or detect_protocol(env)
    if proto == "kitty":
        return render_kitty(path, width, height, image_id=image_id,
                            placement_id=placement_id)
    if proto == "sixel":
        return render_sixel(path, width, height, run=run)
    if proto == "chafa":
        return render_chafa(path, width, height, run=run)
    return render_ascii(path, width, height)
