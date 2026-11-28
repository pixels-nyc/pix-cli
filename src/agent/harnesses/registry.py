#!/usr/bin/env python3
"""
registry.py - Central Harness Registry for PiX OS Agent Management Subsystem.
Singleton catalog providing fast lookup, discovery, and lifecycle dispatch across harnesses.
Supports built-in manifests, custom user manifests, and hot-reload.
"""

import os
import json
from pathlib import Path
from typing import Dict, List, Optional

from agent.harnesses.base import BaseHarness
from agent.harnesses.declarative import DeclarativeHarness, validate_manifest_v2
from agent.harnesses.muse_harness import MuseHarness
from agent.harnesses.agy_harness import AgyHarness
from agent.harnesses.pi_harness import PiHarness

_REGISTRY: Dict[str, BaseHarness] = {}
_ALIASES: Dict[str, str] = {
    "muse-code": "muse",
    "antigravity": "agy",
    "claude-code": "claude",
    "opencode-tui": "opencode",
}


def _get_builtin_harness_dir() -> Path:
    """Resolve path to system configuration harnesses directory."""
    # First check relative to this file
    try:
        repo_root = Path(__file__).resolve().parents[4]
        candidate = repo_root / "system" / "configuration" / "harnesses"
        if candidate.is_dir():
            return candidate
    except Exception:
        pass
    # Fallback to standard path
    return Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "harnesses"


def _get_user_harness_dir() -> Path:
    """Resolve path to user-defined harnesses directory."""
    return Path.home() / ".config" / "pixos" / "harnesses"


def _load_manifest_file(path: Path, source: str) -> Optional[DeclarativeHarness]:
    """Parse a JSON manifest and construct DeclarativeHarness."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "name" not in data:
            return None
        return DeclarativeHarness(data, source=source, manifest_path=str(path))
    except Exception:
        return None


def _init_registry(force_reload: bool = False):
    global _REGISTRY
    if _REGISTRY and not force_reload:
        return

    _REGISTRY = {}

    # 1. Base legacy instances for fallback
    _REGISTRY["agy"] = AgyHarness()
    _REGISTRY["muse"] = MuseHarness()
    _REGISTRY["pi"] = PiHarness()

    # 2. Built-in declarative manifests
    builtin_dir = _get_builtin_harness_dir()
    if builtin_dir.is_dir():
        for mf in sorted(builtin_dir.glob("*.json")):
            h = _load_manifest_file(mf, source="builtin")
            if h:
                _REGISTRY[h.name] = h

    # 3. User-defined declarative manifests (override built-ins)
    user_dir = _get_user_harness_dir()
    if user_dir.is_dir():
        for mf in sorted(user_dir.glob("*.json")):
            h = _load_manifest_file(mf, source="user")
            if h:
                _REGISTRY[h.name] = h


def reload_registry():
    """Force re-reading manifests from disk."""
    _init_registry(force_reload=True)


def get_harness(name: str) -> Optional[BaseHarness]:
    """Resolve a harness instance by name or alias."""
    if not name:
        return None
    _init_registry()
    norm = name.strip().lower()
    canonical = _ALIASES.get(norm, norm)
    return _REGISTRY.get(canonical)


PREFERRED_ORDER: List[str] = ["agy", "claude", "muse", "pi", "opencode", "codex", "crush"]


def list_harnesses() -> List[BaseHarness]:
    """Return all registered canonical harness instances ordered canonically."""
    _init_registry()
    ordered = []
    seen = set()
    for name in PREFERRED_ORDER:
        if name in _REGISTRY:
            ordered.append(_REGISTRY[name])
            seen.add(name)
    for name, h in _REGISTRY.items():
        if name not in seen:
            ordered.append(h)
            seen.add(name)
    return ordered


def register_harness(harness: BaseHarness, aliases: Optional[List[str]] = None):
    """Dynamically register or override a harness."""
    _init_registry()
    _REGISTRY[harness.name] = harness
    if aliases:
        for a in aliases:
            _ALIASES[a] = harness.name


def define_user_harness(manifest: Dict[str, Any]) -> DeclarativeHarness:
    """Save a user-defined harness manifest and register immediately."""
    name = manifest.get("name")
    if not name or not isinstance(name, str):
        raise ValueError("Manifest must contain a valid 'name' string")

    user_dir = _get_user_harness_dir()
    user_dir.mkdir(parents=True, exist_ok=True)
    target_path = user_dir / f"{name}.json"
    target_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    harness = DeclarativeHarness(manifest, source="user", manifest_path=str(target_path))
    register_harness(harness)
    return harness


def delete_user_harness(name: str) -> bool:
    """Delete a user-defined harness manifest and reload registry."""
    user_dir = _get_user_harness_dir()
    target_path = user_dir / f"{name}.json"
    deleted = False
    if target_path.exists():
        target_path.unlink()
        deleted = True
    reload_registry()
    return deleted


def validate_builtin_manifests(strict: bool = True) -> Dict[str, tuple]:
    """Validate all built-in harness JSON manifests against Contract v2."""
    results: Dict[str, tuple] = {}
    builtin_dir = _get_builtin_harness_dir()
    if not builtin_dir.is_dir():
        return results
    for mf in sorted(builtin_dir.glob("*.json")):
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except Exception as exc:
            results[mf.stem] = (False, [f"Invalid JSON: {exc}"])
            continue
        results[mf.stem] = validate_manifest_v2(data, strict=strict)
    return results
