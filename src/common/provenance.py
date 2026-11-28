"""Shared remote-file origin provenance & version snapshot helper for PiX OS CLIs."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

PROVENANCE_LOG = Path.home() / ".local" / "share" / "pixos" / "remote-provenance.jsonl"


def file_rank_mod():
    """Load desktop/file-rank/file_rank.py if available."""
    for p in (
        str(Path(__file__).resolve().parents[3] / "desktop" / "file-rank"),
        "file-rank",
    ):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    try:
        import file_rank  # type: ignore
        return file_rank
    except Exception:
        return None


def file_sha256(path: Path) -> str:
    """Compute SHA256 hex digest of a regular file, or '' if not a file."""
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_existing_file(target: Path, versions_dir: Path) -> tuple[Optional[str], Optional[str]]:
    """Snapshot an existing file into versions_dir before overwriting."""
    if not target.is_file():
        return None, None
    prev_sha = file_sha256(target)
    if not prev_sha:
        return None, None
    versions_dir.mkdir(parents=True, exist_ok=True)
    snap = versions_dir / f"{prev_sha[:12]}_{target.name}"
    if not snap.exists():
        shutil.copy2(target, snap)
    return prev_sha, str(snap)


def record_provenance(
    local_path: str,
    *,
    node: str,
    remote_path: str,
    remote_uri: str,
    sha256: str,
    prev_sha256: Optional[str] = None,
    snapshot_path: Optional[str] = None,
    size_bytes: int = 0,
    encrypted: bool = False,
    event: str = "pull",
    caller: str = "pixos",
) -> dict:
    """Record remote origin in file_rank ledger and append immutable provenance JSONL."""
    fr = file_rank_mod()
    if fr is not None and hasattr(fr, "record_origin"):
        try:
            return fr.record_origin(
                local_path,
                node=node,
                remote_path=remote_path,
                remote_uri=remote_uri,
                sha256=sha256,
                prev_sha256=prev_sha256,
                snapshot_path=snapshot_path,
                size_bytes=size_bytes,
                encrypted=encrypted,
                event=event,
                caller=caller,
            )
        except Exception:
            pass

    PROVENANCE_LOG.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": time.time(),
        "event": event,
        "node": node,
        "remote_path": remote_path,
        "remote_uri": remote_uri,
        "local_path": local_path,
        "sha256": sha256,
        "prev_sha256": prev_sha256,
        "snapshot_path": snapshot_path,
        "bytes": int(size_bytes),
        "encrypted": bool(encrypted),
        "caller": caller,
    }
    with open(PROVENANCE_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return rec


def get_provenance(path_or_uri: str) -> dict:
    """Query origin metadata and version history for a local path or remote:// URI."""
    fr = file_rank_mod()
    if fr is not None and hasattr(fr, "get_origin"):
        return fr.get_origin(path_or_uri)
    return {"origin": None, "history": []}
