"""Exact-match TTL response cache for the query client.

Fragment of magic.system_one: loaded into the system_one
namespace by the system_one.py loader. Do not import directly.
"""
from __future__ import annotations
import concurrent.futures
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional, Tuple, Union



# Exact-match response cache: polling loops re-ask identical prompts every
# few seconds; hits return in ~0ms with $0 marginal cost. Keyed by the full
# request (model, messages, response_format, reasoning); failures are never
# cached. Guarded by a lock (fan-out uses threads); concurrent in-flight
# duplicates may both miss, which degrades to today's behavior.
_RESPONSE_CACHE: Dict[str, Any] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_MAX_SIZE = 256


def _cache_key(
    model: str,
    messages: List[Dict[str, str]],
    response_format: Optional[Dict[str, Any]],
    reasoning_effort: Optional[str],
) -> Optional[str]:
    """Canonical request hash (None when unhashable -> bypass cache)."""
    try:
        canonical = json.dumps(
            {"m": model, "msgs": messages, "fmt": response_format,
             "rsn": reasoning_effort},
            sort_keys=True, default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except Exception:
        return None


def clear_response_cache() -> int:
    """Drop all cached responses. Returns the number evicted."""
    with _CACHE_LOCK:
        n = len(_RESPONSE_CACHE)
        _RESPONSE_CACHE.clear()
        return n


def _cache_lookup(key: str) -> Optional[Dict[str, Any]]:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _RESPONSE_CACHE.get(key)
        if entry is None:
            return None
        expires, data = entry
        if expires <= now:
            _RESPONSE_CACHE.pop(key, None)
            return None
        return copy.deepcopy(data)


def _cache_store(key: str, data: Dict[str, Any], ttl: float) -> None:
    now = time.monotonic()
    try:
        snapshot = copy.deepcopy(data)
    except Exception:
        return
    with _CACHE_LOCK:
        for k in [k for k, (exp, _) in _RESPONSE_CACHE.items() if exp <= now]:
            _RESPONSE_CACHE.pop(k, None)
        while len(_RESPONSE_CACHE) >= _CACHE_MAX_SIZE:
            _RESPONSE_CACHE.pop(next(iter(_RESPONSE_CACHE)), None)
        _RESPONSE_CACHE[key] = (now + ttl, snapshot)
