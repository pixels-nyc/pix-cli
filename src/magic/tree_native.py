"""Native-accelerated directory walk & fuzzy rank with pure-Python parity.

Wraps `pix_walk_tree_json`, `pix_fuzzy_rank_json`, and `pix_free_cstr`
from `magic.termcells._load_pix_trix_core()`, falling back transparently
to a 100%-parity pure-Python implementation when the native library or
symbol is unavailable.
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

IGNORED_DIRS = frozenset({
    ".git",
    ".jj",
    "node_modules",
    "target",
    "__pycache__",
})


def _get_native_lib():
    """Load libpix_trix_core via termcells._load_pix_trix_core() if available."""
    try:
        from magic.termcells import _load_pix_trix_core
        return _load_pix_trix_core()
    except Exception:
        try:
            from termcells import _load_pix_trix_core  # type: ignore
            return _load_pix_trix_core()
        except Exception:
            return None


def _set_sig(fn: Any, argtypes: List[Any], restype: Any) -> None:
    try:
        fn.argtypes = argtypes
        fn.restype = restype
    except AttributeError:
        pass


def _free_native_str(lib: Any, ptr: int) -> None:
    """Free a C string returned by pix_trix_core."""
    if not ptr:
        return
    for sym in ("pix_free_cstr", "pix_free_str"):
        fn = getattr(lib, sym, None)
        if fn is not None:
            try:
                _set_sig(fn, [ctypes.c_void_p], None)
                fn(ptr)
                return
            except Exception:
                pass


def _walk_tree_python(
    root: Union[str, Path],
    max_depth: int = 4,
    include_hidden: bool = False,
) -> List[Dict[str, Any]]:
    """Pure-Python directory walk matching native parity rules."""
    base = Path(root)
    if not base.exists() or not base.is_dir():
        return []
    base_str = str(base.resolve())
    results: List[Dict[str, Any]] = []
    max_d = max(1, int(max_depth))

    def _visit(cur: Path, depth: int) -> None:
        if depth > max_d:
            return
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name in IGNORED_DIRS:
                continue
            if not include_hidden and name.startswith("."):
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            rel = os.path.relpath(entry.path, base_str).replace(os.sep, "/")
            results.append({
                "path": rel,
                "name": name,
                "is_dir": is_dir,
                "depth": depth,
            })
            if is_dir and depth < max_d:
                _visit(Path(entry.path), depth + 1)

    _visit(Path(base_str), 1)
    return results


def walk_tree(
    root: Union[str, Path],
    max_depth: int = 4,
    include_hidden: bool = False,
    *,
    lib: Any = None,
) -> List[Dict[str, Any]]:
    """Walk `root` up to `max_depth`, skipping ignored dirs."""
    native = lib if lib is not None else _get_native_lib()
    fn = getattr(native, "pix_walk_tree_json", None) if native is not None else None
    if fn is not None:
        ptr = None
        try:
            _set_sig(fn, [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_bool], ctypes.c_void_p)
            ptr = fn(
                str(root).encode("utf-8"),
                max(1, int(max_depth)),
                bool(include_hidden),
            )
            if ptr:
                raw = ctypes.c_char_p(ptr).value
                if raw:
                    parsed = json.loads(raw.decode("utf-8", errors="replace"))
                    if isinstance(parsed, list):
                        return _filter_walk_entries(parsed, include_hidden=include_hidden)
        except Exception:
            pass
        finally:
            if ptr:
                _free_native_str(native, ptr)
    return _walk_tree_python(root, max_depth=max_depth, include_hidden=include_hidden)


def _filter_walk_entries(
    entries: Iterable[Any],
    *,
    include_hidden: bool,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in entries:
        if isinstance(item, str):
            rel = item.replace("\\", "/")
            name = rel.rsplit("/", 1)[-1]
            depth = rel.count("/") + 1 if rel else 1
            rec = {"path": rel, "name": name, "is_dir": False, "depth": depth}
        elif isinstance(item, dict):
            rel = str(item.get("path") or "").replace("\\", "/")
            name = str(item.get("name") or (rel.rsplit("/", 1)[-1] if rel else ""))
            rec = {
                "path": rel,
                "name": name,
                "is_dir": bool(item.get("is_dir", False)),
                "depth": int(item.get("depth") or (rel.count("/") + 1 if rel else 1)),
            }
        else:
            continue
        parts = [p for p in rec["path"].split("/") if p]
        if any(p in IGNORED_DIRS for p in parts):
            continue
        if not include_hidden and any(p.startswith(".") for p in parts):
            continue
        out.append(rec)
    return out


def _item_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("path") or item.get("name") or item.get("title") or "")
    return str(item or "")


def _score_candidate(needle: str, haystack: str) -> Optional[Tuple[int, int, int, str]]:
    """Return sort key (tier, score, length, haystack) or None on no match.

    Lower tuple sorts first:
      tier 0: exact match
      tier 1: prefix match
      tier 2: substring match
      tier 3: subsequence match
    """
    n = needle.strip().lower()
    h = haystack.lower()
    if not n:
        return (0, 0, len(h), h)
    if h == n:
        return (0, -1000, len(h), h)
    if h.startswith(n):
        return (1, -500 + len(h), len(h), h)
    sub_pos = h.find(n)
    if sub_pos >= 0:
        boundary = 1 if (sub_pos == 0 or h[sub_pos - 1] in " _-/.:") else 0
        return (2, sub_pos * 2 - boundary * 10, len(h), h)

    idx = 0
    score = 0
    consec = 0
    for ch in n:
        pos = h.find(ch, idx)
        if pos < 0:
            return None
        gap = pos - idx
        boundary = pos == 0 or h[pos - 1] in " _-/.:"
        score += gap * 2 - (3 if boundary else 0) - min(consec, 4)
        consec = consec + 1 if gap == 0 else 0
        idx = pos + 1
    return (3, score, len(h), h)


def _fuzzy_rank_python(
    query: str,
    items: Sequence[Any],
    limit: int = 50,
) -> List[Any]:
    lim = max(0, int(limit))
    if lim == 0:
        return []
    q = (query or "").strip()
    if not q:
        return list(items)[:lim]

    scored: List[Tuple[Tuple[int, int, int, str], int, Any]] = []
    for idx, item in enumerate(items):
        key = _score_candidate(q, _item_text(item))
        if key is not None:
            scored.append((key, idx, item))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in scored[:lim]]


def fuzzy_rank(
    query: str,
    items: Sequence[Any],
    limit: int = 50,
    *,
    lib: Any = None,
) -> List[Any]:
    """Rank `items` against `query` and return up to `limit` matches."""
    lim = max(0, int(limit))
    if lim == 0:
        return []
    q = (query or "").strip()
    if not q:
        return list(items)[:lim]

    native = lib if lib is not None else _get_native_lib()
    fn = getattr(native, "pix_fuzzy_rank_json", None) if native is not None else None
    if fn is not None:
        ptr = None
        try:
            texts = [_item_text(it) for it in items]
            _set_sig(fn, [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t], ctypes.c_void_p)
            ptr = fn(
                q.encode("utf-8"),
                json.dumps(texts).encode("utf-8"),
                lim,
            )
            if ptr:
                raw = ctypes.c_char_p(ptr).value
                if raw:
                    parsed = json.loads(raw.decode("utf-8", errors="replace"))
                    if isinstance(parsed, list):
                        if all(isinstance(x, int) and 0 <= x < len(items) for x in parsed):
                            return [items[x] for x in parsed[:lim]]
                        by_text: Dict[str, List[Any]] = {}
                        for it in items:
                            by_text.setdefault(_item_text(it), []).append(it)
                        out: List[Any] = []
                        for x in parsed[:lim]:
                            key = _item_text(x)
                            bucket = by_text.get(key)
                            if bucket:
                                out.append(bucket.pop(0))
                        if out or not parsed:
                            return out
        except Exception:
            pass
        finally:
            if ptr:
                _free_native_str(native, ptr)
    return _fuzzy_rank_python(q, items, limit=lim)
