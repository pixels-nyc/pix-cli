#!/usr/bin/env python3
"""transfer_privacy.py — Shared persistent vs zero-trace transfer routing.

One routing decision for every PiX OS file movement surface: waypipe
portal transfers + drag/drop, VNC pathing, and SSH file transfers/views.

Modes (single source of truth: ~/.config/yazi/privacy_settings.json,
the same file the Super+Ctrl+Shift+P Pixels & Privacy menu writes):
  - standard (default): persistent, predictable staging under
    ~/.cache/pixos/transfers/<surface>/<session>/ (0700). Survives a
    reboot watch window, cleaned by age; the path in the screenshot
    (/tmp/waypipe-staging/wp-*) becomes a stable per-session dir.
  - zero-trace (ram_only_playback or ram_shield_clipboard_guard):
    memory-backed staging under /dev/shm/pixos-transfers/<surface>/
    with 0700 dirs, 0600 files, and shred-on-release; oversized
    files spill to /tmp with the same shred contract.

Only stdlib. Importable from runtime/ (waypipe bridge, portals) and
cli/ (vnc, remote, bus) without extra deps.
"""

from __future__ import annotations

import json
import logging
import re
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Iterator, Optional

logger = logging.getLogger("pixos-transfer-privacy")

PRIVACY_SETTINGS_PATH = Path.home() / ".config" / "yazi" / "privacy_settings.json"

# Persistent standard root: stable, per-session, age-cleaned.
STANDARD_ROOT = Path.home() / ".cache" / "pixos" / "transfers"
# Zero-trace root: tmpfs, shred-on-release.
SHM_ROOT = Path("/dev/shm/pixos-transfers")
# Oversize spill when tmpfs cannot hold the file (same shred contract).
SPILL_ROOT = Path("/tmp/pixos-transfers")
# Files larger than this (or >25% of free shm) spill to disk staging.
SPILL_BYTES_CAP = 1024 * 1024 * 1024

ZERO_TRACE_KEYS = ("ram_only_playback", "ram_shield_clipboard_guard")

# Surfaces own a subdirectory so one transport can never read another's
# staging by accident; unknown callers land in "shared".
KNOWN_SURFACES = frozenset({"waypipe", "vnc", "ssh", "shared"})


def privacy_settings_path() -> Path:
    """Overridable settings path (tests set PIXOS_PRIVACY_SETTINGS)."""
    override = os.environ.get("PIXOS_PRIVACY_SETTINGS")
    if override:
        return Path(override)
    return PRIVACY_SETTINGS_PATH


def is_zero_trace() -> bool:
    """True when the privacy menu requests zero-trace transfers."""
    try:
        data = json.loads(privacy_settings_path().read_text())
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    return bool(any(data.get(k, False) for k in ZERO_TRACE_KEYS))


def _surface_dir(surface: str) -> str:
    s = (surface or "").strip().lower() or "shared"
    return s if s in KNOWN_SURFACES else "shared"


def _seconds() -> int:
    return int(time.time())


def standard_session_dir(surface: str, session: str) -> Path:
    """Persistent per-session staging dir (created 0700)."""
    d = STANDARD_ROOT / _surface_dir(surface) / (session or "default")
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def check_shm_capacity(size_bytes: int = 0, shm_path: str = "/dev/shm") -> dict:
    """Pre-flight /dev/shm capacity telemetry and strict oversize guard."""
    exceeds_cap = size_bytes > SPILL_BYTES_CAP
    try:
        usage = shutil.disk_usage(shm_path)
        free_bytes = int(usage.free)
        total_bytes = int(usage.total)
        exceeds_free_ratio = size_bytes > free_bytes * 0.25
    except OSError:
        free_bytes = SPILL_BYTES_CAP * 4
        total_bytes = SPILL_BYTES_CAP * 4
        exceeds_free_ratio = False
    budget_bytes = min(SPILL_BYTES_CAP, int(free_bytes * 0.25))
    fits = not exceeds_cap and not exceeds_free_ratio
    return {
        "fits": fits,
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "budget_bytes": budget_bytes,
        "exceeds_cap": exceeds_cap,
        "exceeds_free_ratio": exceeds_free_ratio,
    }


def _shm_fits(size_bytes: int) -> bool:
    return bool(check_shm_capacity(size_bytes)["fits"])


def zero_trace_dir(surface: str, size_bytes: int = 0, session: str = "") -> Path:
    """Zero-trace staging dir: tmpfs, or spill dir for oversize files."""
    root = SHM_ROOT if _shm_fits(size_bytes) else SPILL_ROOT
    surf_dir = root / _surface_dir(surface)
    clean_session = (session or "").strip().strip("/")
    d = surf_dir / clean_session if clean_session else surf_dir
    d.mkdir(parents=True, exist_ok=True)
    for target in ((surf_dir, d) if clean_session else (d,)):
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
    return d


def stage_dir(surface: str, session: str = "",
              size_bytes: int = 0,
              ram_only: Optional[bool] = None) -> Path:
    """Route one transfer: persistent session dir or zero-trace dir."""
    use_zero_trace = is_zero_trace() if ram_only is None else bool(ram_only)
    if use_zero_trace:
        # Preserve backward compatibility when session is passed without explicit ram_only
        # unless session is explicitly requested on zero_trace_dir; wait:
        return zero_trace_dir(surface, size_bytes, session=session if ram_only is not None else "")
    return standard_session_dir(surface, session or "default")


def unique_path(directory: Path, filename: str) -> Path:
    """Collision-deduped path inside directory (stem, stem_1, ...)."""
    stem = Path(filename).stem or "transfer"
    suffix = Path(filename).suffix
    candidate = directory / f"{stem}{suffix}"
    count = 1
    while candidate.exists():
        candidate = directory / f"{stem}_{count}{suffix}"
        count += 1
    return candidate


def _split_compound_suffix(filename: str) -> tuple[str, str]:
    """Split filename into (stem, suffix), preserving compound .tar.* extensions."""
    p = Path(filename)
    suffixes = p.suffixes
    if len(suffixes) >= 2 and suffixes[-2].lower() == ".tar":
        compound = "".join(suffixes[-2:])
        stem = filename[:-len(compound)] or "transfer"
        return stem, compound
    return (p.stem or "transfer"), p.suffix


def dedupe_bracketed_path(dest_path: Path | str, node: str = "") -> Path:
    """Return a non-colliding path, annotating duplicates with `[]`.

    Examples:
    - `report.pdf` (exists) -> `report [1].pdf`, `report [2].pdf`
    - `report.pdf` (exists, node='bl') -> `report [bl].pdf`, `report [bl 1].pdf`
    """
    target = Path(dest_path)
    if not target.exists():
        return target

    parent = target.parent
    stem, suffix = _split_compound_suffix(target.name)
    clean_node = re.sub(r"[^A-Za-z0-9._-]+", "-", (node or "").strip()).strip("-")

    if clean_node and f"[{clean_node}]" not in stem:
        candidate = parent / f"{stem} [{clean_node}]{suffix}"
        if not candidate.exists():
            return candidate
        count = 1
        while True:
            candidate = parent / f"{stem} [{clean_node} {count}]{suffix}"
            if not candidate.exists():
                return candidate
            count += 1

    count = 1
    while True:
        candidate = parent / f"{stem} [{count}]{suffix}"
        if not candidate.exists():
            return candidate
        count += 1


def mirror_remote_vault_path(
    vault_dir: Path | str,
    remote_path: str,
    node: str = "",
) -> Path:
    """Build a safe mirrored path `<vault_dir>/<node>/<rel_path>` with `[]` dedupe."""
    root = Path(vault_dir)
    clean_node = re.sub(r"[^A-Za-z0-9._-]+", "-", (node or "").strip()).strip("-")
    raw = (remote_path or "").strip()
    if raw.startswith("~/"):
        raw = raw[2:]
    parts = [p for p in Path(raw).parts if p not in ("", "/", ".", "..")]
    if not parts:
        parts = ["transfer"]

    rel_target = root / clean_node / Path(*parts) if clean_node else root / Path(*parts)
    rel_target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(rel_target.parent, 0o700)
    except OSError:
        pass
    return dedupe_bracketed_path(rel_target, node="")


def shred_path(path: Path, original_name: str = "") -> bool:
    """Best-effort secure delete: shred -u, else overwrite+unlink.

    Returns True when the path is gone afterwards. Never raises.
    """
    try:
        p = Path(path)
        if not p.exists() or p.is_dir():
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            return not p.exists()
        try:
            res = subprocess.run(
                ["shred", "-u", "-n", "1", str(p)],
                capture_output=True, timeout=60.0)
            if res.returncode == 0 and not p.exists():
                return True
        except (FileNotFoundError, subprocess.SubprocessError, OSError):
            pass
        try:
            size = p.stat().st_size
            with open(p, "r+b") as f:
                f.write(os.urandom(min(size, 64 * 1024 * 1024)))
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        except OSError:
            pass
        try:
            p.unlink()
        except OSError:
            return False
        return not p.exists()
    except Exception as e:
        logger.warning("shred failed for %s: %s", path, e)
        return False


def release_path(path: Path, zero_trace: Optional[bool] = None) -> bool:
    """Release a staged path: shred in zero-trace mode, else keep.

    Persistent mode keeps files for the age-based sweeper; zero-trace
    shreds immediately. Returns True when nothing sensitive remains.
    """
    zt = is_zero_trace() if zero_trace is None else zero_trace
    if not zt:
        return True
    return shred_path(path)


def sweep_standard_root(max_age_seconds: int = 7 * 24 * 3600) -> int:
    """Remove standard staging entries older than max_age. Returns count."""
    removed = 0
    try:
        entries = list(STANDARD_ROOT.iterdir())
    except OSError:
        return 0
    now = _seconds()
    for entry in entries:
        try:
            if now - entry.stat().st_mtime < max_age_seconds:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed


def temp_transfer_file(surface: str, filename: str,
                       session: str = "",
                       size_bytes: int = 0,
                       ram_only: Optional[bool] = None) -> Path:
    """Reserve a staged destination path (parent created, file not)."""
    directory = stage_dir(surface, session, size_bytes, ram_only=ram_only)
    return unique_path(directory, filename or "transfer")


def list_vault_files(surface: str = "waypipe", session: str = "") -> list[dict]:
    """List active RAM-staged (and spill-staged) vault files sorted by mtime desc."""
    surf = _surface_dir(surface)
    clean_session = (session or "").strip().strip("/")
    results: list[dict] = []

    for root, in_shm in ((SHM_ROOT, True), (SPILL_ROOT, False)):
        surf_dir = root / surf
        if not surf_dir.is_dir():
            continue
        search_root = surf_dir / clean_session if clean_session else surf_dir
        if not search_root.is_dir():
            continue
        for dirpath, _dirnames, filenames in os.walk(search_root):
            dpath = Path(dirpath)
            for fname in filenames:
                fpath = dpath / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if clean_session:
                    file_session = clean_session
                else:
                    try:
                        rel = fpath.relative_to(surf_dir)
                        file_session = rel.parts[0] if len(rel.parts) > 1 else ""
                    except ValueError:
                        file_session = ""
                results.append({
                    "name": fpath.name,
                    "path": str(fpath),
                    "size_bytes": int(st.st_size),
                    "mtime": float(st.st_mtime),
                    "session": file_session,
                    "in_shm": in_shm,
                })

    results.sort(key=lambda item: item["mtime"], reverse=True)
    return results


def promote_to_drive(shm_path: Path | str, dest_path: Path | str) -> Path:
    """Promote a RAM-staged file to persistent storage and shred the RAM copy."""
    src = Path(shm_path)
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"RAM staged file not found: {src}")
    src_size = src.stat().st_size

    dest = Path(dest_path).expanduser()
    if dest.exists() and dest.is_dir():
        final_dest = dedupe_bracketed_path(dest / src.name)
    else:
        final_dest = dedupe_bracketed_path(dest)

    final_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, final_dest)
    try:
        os.chmod(final_dest, 0o644)
    except OSError:
        pass

    if not final_dest.exists() or final_dest.stat().st_size != src_size:
        raise IOError(f"Failed to verify promoted file at {final_dest}")

    shred_path(src)
    return final_dest


def wipe_session_vault(surface: str = "waypipe", session: str = "") -> int:
    """Securely shred all files in the RAM/spill vault for a surface/session."""
    surf = _surface_dir(surface)
    clean_session = (session or "").strip().strip("/")
    shredded = 0

    for root in (SHM_ROOT, SPILL_ROOT):
        surf_dir = root / surf
        if not surf_dir.is_dir():
            continue
        target_dir = surf_dir / clean_session if clean_session else surf_dir
        if not target_dir.is_dir():
            continue
        files_to_shred: list[Path] = []
        dirs_to_clean: list[Path] = []
        for dirpath, _dirnames, filenames in os.walk(target_dir, topdown=False):
            dpath = Path(dirpath)
            for fname in filenames:
                files_to_shred.append(dpath / fname)
            if dpath != surf_dir:
                dirs_to_clean.append(dpath)

        for fpath in files_to_shred:
            if shred_path(fpath):
                shredded += 1

        for dpath in dirs_to_clean:
            try:
                dpath.rmdir()
            except OSError:
                pass

    return shredded
