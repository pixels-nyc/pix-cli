#!/usr/bin/env python3
"""Screenshot baselines and diffs for the `dev` hub CLI.

Baselines live under ~/.config/pixos/dev/shots/<name>.png
($DEV_SHOTS_DIR overrides) plus a sidecar JSON with capture metadata.
Diffs use PIL when available (mean-abs-diff over RGB) and fall back to
ImageMagick `compare -metric RMSE` when PIL is missing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SHOTS_DIR_ENV = "DEV_SHOTS_DIR"

__all__ = [
    "SHOTS_DIR_ENV",
    "shots_dir",
    "baseline_path",
    "save_baseline",
    "list_baselines",
    "baseline_meta",
    "diff_images",
    "diff_against_baseline",
]


def shots_dir() -> Path:
    """Directory holding baseline PNGs and sidecar metadata."""
    override = os.environ.get(SHOTS_DIR_ENV)
    if override:
        return Path(override)
    return Path.home() / ".config" / "pixos" / "dev" / "shots"


def baseline_path(name: str) -> Path:
    """PNG path for a baseline name (sanitized to basename)."""
    safe = Path(name).name or "baseline"
    if not safe.endswith(".png"):
        safe += ".png"
    return shots_dir() / safe


def _meta_path(png: Path) -> Path:
    return png.with_suffix(".json")


def save_baseline(name: str, src: Path,
                  meta: Optional[Dict[str, Any]] = None) -> Path:
    """Copy a capture into the baseline store with sidecar metadata."""
    dest = baseline_path(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    payload = dict(meta or {})
    payload.setdefault("captured",
                       datetime.now(timezone.utc).isoformat(timespec="seconds"))
    payload["baseline"] = dest.stem
    _meta_path(dest).write_text(json.dumps(payload, indent=2) + "\n")
    return dest


def list_baselines() -> List[Dict[str, Any]]:
    """Baseline entries (name, bytes, captured) sorted by name."""
    try:
        files = sorted(shots_dir().glob("*.png"))
    except OSError:
        return []
    out: List[Dict[str, Any]] = []
    for png in files:
        try:
            size = png.stat().st_size
        except OSError:
            continue
        entry: Dict[str, Any] = {"name": png.stem, "bytes": size,
                                 "path": str(png)}
        try:
            meta = json.loads(_meta_path(png).read_text())
            if isinstance(meta, dict) and meta.get("captured"):
                entry["captured"] = meta["captured"]
        except (OSError, ValueError):
            pass
        out.append(entry)
    return out


def baseline_meta(name: str) -> Optional[Dict[str, Any]]:
    """Sidecar metadata for a baseline, or None when missing."""
    try:
        data = json.loads(_meta_path(baseline_path(name)).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _diff_pil(a: Path, b: Path) -> Optional[float]:
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return None
    try:
        with Image.open(a) as im_a, Image.open(b) as im_b:
            rgb_a = im_a.convert("RGB")
            rgb_b = im_b.convert("RGB").resize(rgb_a.size)
            diff = ImageChops.difference(rgb_a, rgb_b)
            hist = diff.histogram()
    except (OSError, ValueError):
        return None
    total = sum(i * n for i, n in enumerate(hist[:256]))
    px = (hist and sum(hist[:256])) or 1
    return round(total / px / 255.0, 6)


def _diff_magick(a: Path, b: Path) -> Optional[float]:
    compare = shutil.which("compare")
    if not compare:
        return None
    with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
        try:
            proc = subprocess.run(
                [compare, "-metric", "RMSE", str(a), str(b), tmp.name],
                capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
    raw = ((proc.stderr or "") + " " + (proc.stdout or "")).strip()
    token = raw.split()[0] if raw else ""
    token = token.strip("()")
    try:
        return round(float(token), 6)
    except ValueError:
        return None


def diff_images(a: Path, b: Path) -> Dict[str, Any]:
    """Mean-abs pixel difference between two images (0.0 = identical).

    Returns {"score", "backend"}; score is None when neither PIL nor
    ImageMagick is available or the images are unreadable.
    """
    score = _diff_pil(a, b)
    if score is not None:
        return {"score": score, "backend": "pil"}
    score = _diff_magick(a, b)
    if score is not None:
        return {"score": score, "backend": "magick"}
    return {"score": None, "backend": "none",
            "error": "no image backend (need PIL or ImageMagick)"}


def diff_against_baseline(name: str, capture: Path) -> Dict[str, Any]:
    """Diff a fresh capture against a stored baseline."""
    base = baseline_path(name)
    if not base.is_file():
        return {"baseline": name, "score": None,
                "error": f"baseline '{name}' not found"}
    res = diff_images(base, capture)
    res["baseline"] = name
    return res
