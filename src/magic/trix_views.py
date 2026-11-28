#!/usr/bin/env python3
"""trix_views.py — Saved views, pins, and refine-search for trix.

A *view* is a named scope over the fleet tree: an ordered list of
*scopes*, where each scope is one independently-syncable item
(pinned row, node filter, type filter, or text query). No master
list: sync merges per item id (last-writer-wins per item, tombstones
for deletes), so two nodes editing different views never clobber
each other.

Storage: ~/.config/pixos/trix/views.json (local file, rsync/syncthing
friendly — see merge_views_file()). Shape:

  {"version": 1,
   "items": {"<id>": {"id", "kind", "name", "rules": [...],
                       "updated": epoch, "deleted": bool,
                       "origin": hostname}, ...}}

Kinds: "pin" (one col1/col2 stable key), "view" (named rule set).
Rules: {"field", "op", "value"} with fields node/type/text/status
and ops is/is-not/contains/matches. Match = ALL rules (AND within
a scope); a view matches when ANY of its scopes match (OR across
scopes referenced by scope_ids) — the full builder without a query
language to parse.

Refine-search is a transient text rule applied on top of the active
view; it never persists.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import socket
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

VIEWS_VERSION = 1
VIEWS_PATH = Path.home() / ".config" / "pixos" / "trix" / "views.json"

RULE_FIELDS = ("node", "type", "text", "status")
RULE_OPS = ("is", "is-not", "contains", "matches")

# Built-in views ship when the file is missing; they are ordinary
# items (user-deletable) seeded once, never re-asserted.
BUILTIN_VIEWS: List[Dict[str, Any]] = [
    {"name": "All", "rules": [],
     "blurb": "Everything (no filter)"},
    {"name": "Local", "rules": [{"field": "node", "op": "is",
                                 "value": "local"}],
     "blurb": "Local node only"},
    {"name": "Fleet", "rules": [{"field": "node", "op": "is-not",
                                 "value": "local"}],
     "blurb": "Remote nodes only"},
    {"name": "Pinned", "rules": [{"field": "type", "op": "is",
                                  "value": "pin"}],
     "blurb": "Pinned rows only"},
    {"name": "Attention", "rules": [{"field": "status", "op": "is",
                                     "value": "attention"}],
     "blurb": "Dead/crashed/stale/gated rows"},
    {"name": "Background", "rules": [{"field": "status", "op": "is",
                                      "value": "background"}],
     "blurb": "Backgrounded tmux sockets"},
    {"name": "Headful", "rules": [{"field": "status", "op": "is",
                                   "value": "headful"}],
     "blurb": "Headful terminals & attached sockets"},
    {"name": "Restores", "rules": [{"field": "type", "op": "is",
                                    "value": "restore*"}],
     "blurb": "Restorable dead agent sessions"},
    {"name": "Diagnostics", "rules": [{"field": "type", "op": "is",
                                       "value": "diag*"}],
     "blurb": "Node & socket health diagnostics"},
]


def _now() -> float:
    return time.time()


def _origin() -> str:
    try:
        return socket.gethostname().split(".")[0]
    except Exception:
        return "unknown"


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def blank_store() -> Dict[str, Any]:
    return {"version": VIEWS_VERSION, "items": {}}


def load_store(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load the views file; seed built-ins when missing. Never raises."""
    p = Path(path) if path else VIEWS_PATH
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(
                    data.get("items"), dict):
                data.setdefault("version", VIEWS_VERSION)
                existing_names = {
                    v.get("name") for v in data["items"].values()
                    if isinstance(v, dict) and v.get("kind") == "view"
                }
                added = False
                for spec in BUILTIN_VIEWS:
                    if spec["name"] not in existing_names:
                        item = {"id": new_id(), "kind": "view", "name": spec["name"],
                                "rules": list(spec["rules"]),
                                "blurb": spec.get("blurb", ""), "updated": _now(),
                                "deleted": False, "origin": _origin()}
                        data["items"][item["id"]] = item
                        added = True
                if added:
                    save_store(data, p)
                return data
    except Exception:
        pass
    store = blank_store()
    for spec in BUILTIN_VIEWS:
        item = {"id": new_id(), "kind": "view", "name": spec["name"],
                "rules": list(spec["rules"]),
                "blurb": spec.get("blurb", ""), "updated": _now(),
                "deleted": False, "origin": _origin()}
        store["items"][item["id"]] = item
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(store, indent=2), encoding="utf-8")
    except Exception:
        pass
    return store


def save_store(store: Dict[str, Any], path: Optional[Path] = None) -> bool:
    """Atomic write. Returns False on any failure."""
    p = Path(path) if path else VIEWS_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(store, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def live_items(store: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Non-deleted items by id."""
    items = store.get("items") or {}
    return {k: v for k, v in items.items()
            if isinstance(v, dict) and not v.get("deleted")}


def merge_stores(local: Dict[str, Any],
                 remote: Dict[str, Any]) -> Dict[str, Any]:
    """Per-item last-writer-wins merge. No master list.

    Each item id resolves independently by `updated` (ties: higher
    origin hostname wins, deterministic). Tombstones (`deleted`)
    propagate like any other write. Either side may be an older
    schema — unknown keys ride through untouched.
    """
    merged = {"version": VIEWS_VERSION, "items": {}}
    l_items = (local.get("items") or {})
    r_items = (remote.get("items") or {})
    for key in set(l_items) | set(r_items):
        l_it = l_items.get(key)
        r_it = r_items.get(key)
        if not isinstance(l_it, dict):
            pick = r_it
        elif not isinstance(r_it, dict):
            pick = l_it
        else:
            l_up = float(l_it.get("updated", 0) or 0)
            r_up = float(r_it.get("updated", 0) or 0)
            if (r_up, str(r_it.get("origin", ""))) > \
               (l_up, str(l_it.get("origin", ""))):
                pick = r_it
            else:
                pick = l_it
        merged["items"][key] = pick
    return merged


def sync_with_file(store: Dict[str, Any],
                   path: Optional[Path] = None) -> Dict[str, Any]:
    """Merge the on-disk file (possibly synced from another node).

    Reads the file fresh, per-item merges with the in-memory store,
    writes the merged result back. Returns the merged store. Never
    raises; on any failure returns the input store unchanged.
    """
    try:
        p = Path(path) if path else VIEWS_PATH
        if not p.exists():
            save_store(store, p)
            return store
        disk = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(disk, dict):
            return store
        merged = merge_stores(store, disk)
        save_store(merged, p)
        return merged
    except Exception:
        return store


# ---------------------------------------------------------------------------
# matching
# ---------------------------------------------------------------------------


def validate_rule(rule: Dict[str, Any]) -> Optional[str]:
    """Error string for a bad rule, or None when valid."""
    if not isinstance(rule, dict):
        return "rule must be an object"
    if rule.get("field") not in RULE_FIELDS:
        return f"field must be one of {', '.join(RULE_FIELDS)}"
    if rule.get("op") not in RULE_OPS:
        return f"op must be one of {', '.join(RULE_OPS)}"
    if not isinstance(rule.get("value"), str):
        return "value must be a string"
    if rule.get("op") == "matches":
        try:
            re.compile(rule["value"])
        except re.error as e:
            return f"bad regex: {e}"
    return None


def row_text(row: Dict[str, Any]) -> str:
    """Searchable text blob for one col1/col2 row."""
    parts = []
    for k in ("name", "id", "session", "comm", "detail", "peer",
              "app", "app_id", "display", "role", "origin", "path",
              "slug", "branch", "label", "val", "title", "hat",
              "subtask", "coordinator_session", "worker_name"):
        v = row.get(k)
        if isinstance(v, str) and v:
            parts.append(v)
    data = row.get("data")
    if isinstance(data, dict):
        for k in ("name", "title", "app_id", "comm"):
            v = data.get(k)
            if isinstance(v, str) and v:
                parts.append(v)
    return " ".join(parts)


def row_status_flags(row: Dict[str, Any]) -> List[str]:
    """Attention-worthy flags: dead/crashed/stale/gated/offline."""
    flags = []
    t = row.get("type", "")
    name = str(row.get("name", "")).lower()
    if row.get("is_dead") or row.get("dead") or "[dead]" in name \
            or "[crashed]" in name:
        flags.append("dead")
    if row.get("stale"):
        flags.append("stale")
    if row.get("class"):
        flags.append("gated")
    if t == "node" and not row.get("online", True):
        flags.append("offline")
    if row.get("drifted"):
        flags.append("drifted")
    if row.get("backgrounded"):
        flags.append("background")
    if row.get("attached_displays") or row.get("tmux_target") or (t == "tracked_open" and row.get("alive", True)):
        flags.append("headful")
    return flags


def match_rule(rule: Dict[str, Any], row: Dict[str, Any],
               pinned: Optional[set] = None) -> bool:
    """True when one rule matches one row."""
    field, op = rule.get("field"), rule.get("op")
    value = rule.get("value", "")
    if field == "node":
        target = str(row.get("node", "") or row.get("id", ""))
        if row.get("type") == "node":
            target = str(row.get("id", ""))
        hit = (target == value)
    elif field == "type":
        if value == "pin":
            hit = bool(pinned) and row.get("_key", "") in pinned
        else:
            hit = fnmatch.fnmatch(str(row.get("type", "")), value)
    elif field == "text":
        blob = row_text(row).lower()
        hit = value.lower() in blob
    elif field == "status":
        flags = row_status_flags(row)
        hit = (bool(flags) if value == "attention"
               else value in flags)
    else:
        return False
    if op == "is":
        return hit
    if op == "is-not":
        return not hit
    if op == "contains":
        # contains only meaningful on text-ish fields; node/type
        # fall back to substring over their target.
        if field == "text":
            return value.lower() in row_text(row).lower()
        target = (str(row.get("node", "")) if field == "node"
                  else str(row.get("type", "")))
        return value.lower() in target.lower()
    if op == "matches":
        try:
            rx = re.compile(value, re.IGNORECASE)
        except re.error:
            return False
        blob = row_text(row) if field in ("text", "status") \
            else str(row.get("node" if field == "node" else "type", ""))
        return bool(rx.search(blob))
    return False


def match_scope(rules: List[Dict[str, Any]], row: Dict[str, Any],
                pinned: Optional[set] = None) -> bool:
    """AND across rules; empty rules match everything."""
    return all(match_rule(r, row, pinned) for r in (rules or []))


def apply_view(view: Optional[Dict[str, Any]],
               rows: List[Dict[str, Any]],
               pins: Optional[set] = None,
               refine: str = "") -> List[Dict[str, Any]]:
    """Filter rows by a view plus transient refine text.

    Rows carry `_key` (stable col key) for pin matching; callers
    attach it before filtering. Refine is a case-insensitive
    substring over row_text, ANDed with the view rules.
    """
    rules = (view or {}).get("rules") or []
    out = []
    needle = (refine or "").strip().lower()
    for row in rows:
        if not match_scope(rules, row, pins):
            continue
        if needle and needle not in row_text(row).lower():
            continue
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# mutations (each stamps updated/origin for sync)
# ---------------------------------------------------------------------------


def upsert_view(store: Dict[str, Any], name: str,
                rules: List[Dict[str, Any]],
                view_id: Optional[str] = None,
                blurb: str = "") -> Dict[str, Any]:
    """Create or replace a named view. Returns the item."""
    for r in rules:
        err = validate_rule(r)
        if err:
            raise ValueError(f"invalid rule: {err}")
    vid = view_id or new_id()
    item = {"id": vid, "kind": "view", "name": name.strip(),
            "rules": [dict(r) for r in rules], "blurb": blurb,
            "updated": _now(), "deleted": False, "origin": _origin()}
    store.setdefault("items", {})[vid] = item
    return item


def delete_item(store: Dict[str, Any], item_id: str) -> bool:
    """Tombstone one item (propagates via sync)."""
    items = store.get("items") or {}
    it = items.get(item_id)
    if not isinstance(it, dict):
        return False
    it["deleted"] = True
    it["updated"] = _now()
    it["origin"] = _origin()
    return True


def pin_keys(store: Dict[str, Any]) -> set:
    """Stable keys of all live pins."""
    out = set()
    for it in live_items(store).values():
        if it.get("kind") == "pin" and it.get("key"):
            out.add(it["key"])
    return out


def toggle_pin(store: Dict[str, Any], key: str,
               label: str = "") -> bool:
    """Pin (True) or unpin (False) one stable row key."""
    for it in live_items(store).values():
        if it.get("kind") == "pin" and it.get("key") == key:
            delete_item(store, it["id"])
            return False
    item = {"id": new_id(), "kind": "pin", "name": label or key,
            "key": key, "rules": [], "updated": _now(),
            "deleted": False, "origin": _origin()}
    store.setdefault("items", {})[item["id"]] = item
    return True


def list_views(store: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Live views sorted by name (built-ins first by seed order)."""
    views = [it for it in live_items(store).values()
             if it.get("kind") == "view"]
    order = {v["name"]: i for i, v in enumerate(BUILTIN_VIEWS)}
    views.sort(key=lambda v: (order.get(v.get("name", ""), 99),
                              v.get("name", "")))
    return views
