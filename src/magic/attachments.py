"""File attachment resolution for magic harness spawns.

Single normalization point for every attachment source (clipboard bytes,
file paths, URLs, directory scans, TUI quick-action args, GTK
drag-drop URIs). Attachments are stored by PATH (not bytes): any file
type is accepted, no size cap — the spawn reads the file at use time.
`locate` output is kept alongside each record so moved files can be
re-found. Adapters translate UI events into resolver inputs; all
validation lives here.
"""
from __future__ import annotations

import mimetypes
import os
import shlex
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Union

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}

_MAGIC_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
    (b"BM", "image/bmp"),
)

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_BATCH = 8


def locate_candidates(path: str, limit: int = 5) -> List[str]:
    """Best-effort `pixos locate resolve` lookup (moved-file tracking).

    `pixos locate` tracks renames via git history: given a stale path it
    returns the current location plus the rename chain. Returns up to
    `limit` existing paths, [] when the CLI is missing, slow, or finds
    nothing. Never raises. Accepts a full path or a bare filename (the
    latter resolves against the rename index basename scan)."""
    if not path:
        return []
    pixos_bin = shutil.which("pixos")
    if pixos_bin is None:
        return []
    try:
        proc = subprocess.run(
            [pixos_bin, "locate", "resolve", path, "--json"],
            capture_output=True, text=True, timeout=8)
    except Exception:
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        import json
        payload = json.loads(proc.stdout)
    except Exception:
        return []
    out = []
    for key in ("current",):
        val = payload.get(key)
        if val and os.path.exists(val) and val not in out:
            out.append(val)
    chain = payload.get("chain") or []
    for entry in chain:
        if isinstance(entry, str) and os.path.exists(entry) and entry not in out:
            out.append(entry)
        if len(out) >= limit:
            break
    return out[:limit]


class AttachmentError(ValueError):
    """Raised when an attachment input cannot be normalized."""


@dataclass(frozen=True)
class Attachment:
    source: str  # "file" | "url" | "clipboard" | "scan"
    path: Optional[str]  # local path when materialized, else None
    data: Optional[bytes]  # inline bytes (clipboard/url), else None
    mime: str  # e.g. "image/png", "application/pdf", "" when unknown
    name: str  # display filename
    locate: tuple = ()  # locate(1) redundancy paths if the file moves

    def is_image(self) -> bool:
        return self.mime.startswith("image/")

    def best_path(self) -> Optional[str]:
        """Stored path when it still exists, else first live locate hit."""
        if self.path and os.path.exists(self.path):
            return self.path
        for cand in self.locate:
            if os.path.exists(cand):
                return cand
        if self.path:
            fresh = locate_candidates(os.path.basename(self.path))
            for cand in fresh:
                if os.path.exists(cand):
                    return cand
        return self.path


def _sniff_mime(data: bytes, fallback_name: str = "") -> Optional[str]:
    for sig, mime in _MAGIC_SIGNATURES:
        marker = sig if isinstance(sig, bytes) else sig.encode()
        if data.startswith(marker):
            return mime
    guessed, _ = mimetypes.guess_type(fallback_name)
    if guessed and guessed.startswith("image/"):
        return guessed
    return None


def _check_batch(count: int, max_batch: int) -> None:
    if count > max_batch:
        raise AttachmentError(f"too many attachments: {count} > {max_batch}")


class AttachmentResolver:
    """Normalize heterogeneous image inputs into Attachment records."""

    def __init__(self, max_bytes: int = DEFAULT_MAX_BYTES,
                 max_batch: int = DEFAULT_MAX_BATCH) -> None:
        self.max_bytes = max_bytes
        self.max_batch = max_batch

    def resolve(self, inputs) -> List[Attachment]:
        if inputs is None:
            return []
        if isinstance(inputs, (str, bytes, os.PathLike)):
            inputs = [inputs]
        else:
            inputs = list(inputs)
        if not inputs:
            return []
        _check_batch(len(inputs), self.max_batch)
        out: List[Attachment] = []
        for item in inputs:
            out.extend(self._resolve_one(item))
        _check_batch(len(out), self.max_batch)
        return out

    def _resolve_one(self, item) -> List[Attachment]:
        if isinstance(item, bytes):
            return self.resolve_clipboard(item)
        if isinstance(item, os.PathLike):
            item = str(item)
        if not isinstance(item, str):
            raise AttachmentError(f"unsupported input type: {type(item).__name__}")
        text = item.strip()
        if not text:
            raise AttachmentError("empty attachment input")
        if text.startswith(("http://", "https://")):
            return [self._resolve_url(text)]
        p = Path(text).expanduser()
        if p.is_dir():
            return self._resolve_dir(p)
        if p.is_file():
            return [self._resolve_file(p)]
        raise AttachmentError(f"no such file: {text}")

    def resolve_clipboard(self, data: bytes, name: str = "clipboard.png") -> List[Attachment]:
        if not data:
            raise AttachmentError("empty clipboard data")
        if len(data) > self.max_bytes:
            raise AttachmentError("clipboard data exceeds size limit")
        mime = _sniff_mime(data, "")
        if mime is None:
            raise AttachmentError("clipboard data is not a recognized image")
        return [Attachment(source="clipboard", path=None, data=data, mime=mime, name=name)]

    def resolve_files(self, paths) -> List[Attachment]:
        return self.resolve(list(paths))

    def resolve_urls(self, urls) -> List[Attachment]:
        return self.resolve(list(urls))

    def _resolve_file(self, path: Path) -> Attachment:
        # Path-stored: any file type accepted, no size cap. Mime is
        # advisory only (spawn decides how to read it).
        try:
            with open(path, "rb") as fh:
                head = fh.read(64)
        except OSError as exc:
            raise AttachmentError(f"cannot read file: {path}: {exc}") from exc
        mime = _sniff_mime(head, path.name) or ""
        if not mime:
            guessed, _ = mimetypes.guess_type(path.name)
            mime = guessed or ""
        return Attachment(source="file", path=str(path), data=None,
                          mime=mime, name=path.name,
                          locate=tuple(locate_candidates(str(path))))

    def _resolve_dir(self, path: Path) -> List[Attachment]:
        found = sorted(p for p in path.iterdir() if p.is_file())
        _check_batch(len(found), self.max_batch)
        return [self._resolve_file(p) for p in found]

    def _resolve_url(self, url: str) -> Attachment:
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                data = resp.read(self.max_bytes + 1)
        except Exception as exc:
            raise AttachmentError(f"failed to fetch URL: {url}: {exc}") from exc
        if len(data) > self.max_bytes:
            raise AttachmentError(f"URL content exceeds size limit: {url}")
        name = url.rstrip("/").rsplit("/", 1)[-1] or "download"
        mime = _sniff_mime(data, name) or ""
        if not mime:
            guessed, _ = mimetypes.guess_type(name)
            mime = guessed or ""
        return Attachment(source="url", path=None, data=data, mime=mime, name=name)


def split_args(text: str) -> List[str]:
    """Tokenize quick-action arg text (respects quoting)."""
    return shlex.split(text)


def parse_attach_args(text: str) -> List[str]:
    """Split quick-action text into tokens, dropping a leading 'attach' keyword."""
    tokens = split_args(text)
    if tokens and tokens[0].lower() == "attach":
        tokens = tokens[1:]
    return tokens


def format_attachments_block(attachments: List[Attachment]) -> str:
    """Render attachments as a prompt block appended to the spawn prompt."""
    if not attachments:
        return ""
    lines = ["", "## Attached Files"]
    for att in attachments:
        loc = att.best_path() if att.path else f"<{len(att.data or b'')} bytes inline>"
        kind = "image" if att.is_image() else (att.mime or "file")
        moved = ""
        if att.path and loc != att.path:
            moved = f" (moved from {att.path})"
        lines.append(f"- [{att.source}] {att.name} ({kind}): {loc}{moved}")
    return "\n".join(lines)
