"""plugin_provider.py — trix Domain Provider for User Plugins & Extensions.

Discovers user plugins in ~/.pixos/plugins/<id>/plugin.json declaring hooks.trix.
Features:
- Manifest parsing & category/action extraction.
- Non-blocking dynamic item query via ThreadPoolExecutor with loading skeleton.
- Action execution engine (foreground terminal, background, or breakout popup).
- Breakout engine: Neovim edit ([e] via smart-open) and floating popup ([f]).
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .base_provider import (
    BaseProvider,
    get_visible_width,
    launch_breakout_floating,
    launch_breakout_terminal,
    truncate_ansi,
)

DEFAULT_PLUGIN_DIRS = [
    Path.home() / ".pixos" / "plugins",
    Path.home() / ".config" / "pixos" / "plugins",
]


def resolve_plugin_directories() -> List[Path]:
    dirs: List[Path] = []
    env_path = os.environ.get("PIXOS_PLUGIN_PATH")
    if env_path:
        for p in env_path.split(":"):
            if p.strip():
                dirs.append(Path(p.strip()))
    dirs.extend(DEFAULT_PLUGIN_DIRS)
    return [d for d in dirs if d.exists()]


class PluginProvider(BaseProvider):
    """Provider for User Plugins & Modular Extensions (F6 / DOMAIN_PLUGIN)."""

    def __init__(self):
        super().__init__(
            name="Plugins & Extensions",
            shortcut="F6",
            description="User plugins, external workflows, and custom modular tools",
        )
        self.plugin_dirs = resolve_plugin_directories()
        self._discovered_plugins: List[Dict[str, Any]] = []
        self._cached_plugin_items: Dict[str, List[Dict[str, Any]]] = {}
        self._loading_keys: set[str] = set()
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="trix_plugin")
        self.selected_category: str = ""

    def _discover_plugins(self) -> None:
        now = time.monotonic()
        if (now - self.last_cache_time) < 2.0:
            return

        plugins = []
        all_dirs = resolve_plugin_directories()
        for base_dir in all_dirs:
            if not base_dir.is_dir():
                continue
            for entry in base_dir.iterdir():
                manifest_path = None
                if entry.is_dir():
                    candidate = entry / "plugin.json"
                    if candidate.is_file():
                        manifest_path = candidate
                elif entry.name.endswith(".json") and entry.is_file():
                    manifest_path = entry

                if not manifest_path:
                    continue

                try:
                    with open(manifest_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    pid = data.get("id") or entry.stem
                    name = data.get("name") or pid
                    hooks = data.get("hooks") or {}
                    trix_hook = hooks.get("trix")
                    if trix_hook is not None or "actions" in data:
                        # Valid trix plugin
                        plugins.append({
                            "id": pid,
                            "name": name,
                            "version": data.get("version", "1.0.0"),
                            "description": data.get("description", ""),
                            "manifest_path": str(manifest_path),
                            "plugin_dir": str(entry if entry.is_dir() else entry.parent),
                            "data": data,
                            "trix_hook": trix_hook or {},
                        })
                except Exception:
                    continue

        self._discovered_plugins = plugins
        self.last_cache_time = now

    def get_col1_items(self) -> List[Dict[str, Any]]:
        self._discover_plugins()
        items: List[Dict[str, Any]] = []

        if not self._discovered_plugins:
            items.append({
                "id": "no_plugins",
                "title": "\x1b[38;5;244m(No plugins found in ~/.pixos/plugins)\x1b[0m",
                "type": "placeholder",
                "selectable": False,
            })
            return items

        for p in self._discovered_plugins:
            pid = p["id"]
            pname = p["name"]
            hook = p.get("trix_hook") or {}
            cats = hook.get("categories") or []

            items.append({
                "id": f"plugin_{pid}",
                "plugin_id": pid,
                "title": f"\x1b[1;36m⚡ {pname}\x1b[0m",
                "type": "plugin_header",
                "plugin": p,
            })

            for cat in cats:
                cid = cat.get("id") or "cat"
                cname = cat.get("name") or cid
                cicon = cat.get("icon") or "  ↳"
                items.append({
                    "id": f"cat_{pid}_{cid}",
                    "plugin_id": pid,
                    "cat_id": cid,
                    "title": f"   {cicon} {cname}",
                    "type": "plugin_category",
                    "plugin": p,
                    "category": cat,
                })

        return items

    def _fetch_dynamic_items_async(self, key: str, cmd: str, cwd: str) -> None:
        def worker():
            try:
                proc = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                )
                if proc.returncode == 0:
                    try:
                        parsed = json.loads(proc.stdout)
                        if isinstance(parsed, list):
                            self._cached_plugin_items[key] = parsed
                        elif isinstance(parsed, dict) and "items" in parsed:
                            self._cached_plugin_items[key] = parsed["items"]
                    except Exception:
                        pass
            except Exception:
                pass
            finally:
                self._loading_keys.discard(key)

        self._loading_keys.add(key)
        self._executor.submit(worker)

    def get_col2_items(self, col1_item: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not col1_item or col1_item.get("type") not in ("plugin_header", "plugin_category"):
            return [
                {
                    "id": "select_prompt",
                    "title": "\x1b[38;5;244m(Select a plugin or category in Column 1)\x1b[0m",
                    "type": "placeholder",
                    "selectable": False,
                }
            ]

        p = col1_item.get("plugin") or {}
        pid = col1_item.get("plugin_id") or ""
        hook = p.get("trix_hook") or {}
        pdir = p.get("plugin_dir") or str(Path.home())

        # Check static actions defined in manifest
        items: List[Dict[str, Any]] = []
        actions = hook.get("actions") or p.get("data", {}).get("actions") or []
        for a in actions:
            aid = a.get("id") or "action"
            atitle = a.get("title") or a.get("name") or aid
            cmd = a.get("cmd") or a.get("command") or ""
            key_hint = a.get("shortcut") or a.get("key") or ""
            hint_str = f" \x1b[38;5;116m[{key_hint}]\x1b[0m" if key_hint else ""

            items.append({
                "id": f"act_{pid}_{aid}",
                "title": f"\x1b[38;5;223m▶ {atitle}{hint_str}\x1b[0m",
                "type": "plugin_action",
                "action": a,
                "command": cmd,
                "plugin": p,
            })

        # Check dynamic command hook
        dyn_cmd = hook.get("command")
        if dyn_cmd:
            cache_key = f"{pid}_{col1_item.get('cat_id', 'root')}"
            if cache_key in self._loading_keys:
                items.insert(0, {
                    "id": "loading_skeleton",
                    "title": "\x1b[38;5;244m⏳ Querying plugin dynamic items...\x1b[0m",
                    "type": "placeholder",
                    "selectable": False,
                })
            elif cache_key in self._cached_plugin_items:
                raw_items = self._cached_plugin_items[cache_key]
                for idx, r in enumerate(raw_items):
                    rtitle = r.get("title") or r.get("name") or f"Item #{idx+1}"
                    rcmd = r.get("cmd") or r.get("command") or ""
                    items.append({
                        "id": f"dyn_{pid}_{idx}",
                        "title": f"\x1b[38;5;108m• {rtitle}\x1b[0m",
                        "type": "plugin_action",
                        "action": r,
                        "command": rcmd,
                        "plugin": p,
                    })
            else:
                self._fetch_dynamic_items_async(cache_key, dyn_cmd, pdir)
                items.insert(0, {
                    "id": "loading_skeleton",
                    "title": "\x1b[38;5;244m⏳ Querying plugin dynamic items...\x1b[0m",
                    "type": "placeholder",
                    "selectable": False,
                })

        if not items:
            items.append({
                "id": "no_items",
                "title": "\x1b[38;5;244m(No actions declared for this plugin)\x1b[0m",
                "type": "placeholder",
                "selectable": False,
            })

        return items

    def render_col3(
        self,
        target: Optional[Dict[str, Any]],
        width: int,
        height: int,
    ) -> List[str]:
        if not target or target.get("type") not in ("plugin_action", "plugin_header", "plugin_category"):
            return [
                "",
                "  \x1b[38;5;223mModular Plugin & Extension Inspector\x1b[0m",
                "  \x1b[38;5;244mDiscover, customize, and invoke user workflows from ~/.pixos/plugins/\x1b[0m",
                "",
                "  \x1b[1;36mKeybindings:\x1b[0m",
                "    \x1b[1;32m[Enter]\x1b[0m   Execute plugin action in terminal / runner",
                "    \x1b[1;32m[f]\x1b[0m       Breakout floating popup via smart-open",
                "    \x1b[1;32m[e]\x1b[0m       Edit plugin manifest in Neovim",
                "    \x1b[1;32m[R]\x1b[0m       Reload plugins from ~/.pixos/plugins",
                "    \x1b[1;32m[F1-F5]\x1b[0m   Switch between trix productivity views",
            ]

        p = target.get("plugin") or {}
        pid = p.get("id") or "unknown"
        pname = p.get("name") or pid
        ver = p.get("version") or "1.0.0"
        desc = p.get("description") or "(No description provided)"
        mpath = p.get("manifest_path") or "N/A"
        pdir = p.get("plugin_dir") or "N/A"

        lines: List[str] = [
            f" \x1b[1;36mPlugin:\x1b[0m  \x1b[1;37m{pname}\x1b[0m \x1b[38;5;244m(v{ver})\x1b[0m",
            f" \x1b[1;36mID:\x1b[0m      \x1b[38;5;109m{pid}\x1b[0m",
            f" \x1b[1;36mDir:\x1b[0m     \x1b[38;5;244m{pdir}\x1b[0m",
            f" \x1b[1;36mConfig:\x1b[0m  \x1b[38;5;73m{mpath}\x1b[0m",
            f" \x1b[38;5;240m{'─' * max(10, width - 4)}\x1b[0m",
            f" \x1b[38;5;252m{desc}\x1b[0m",
            "",
        ]

        if target.get("type") == "plugin_action":
            act = target.get("action") or {}
            atitle = act.get("title") or act.get("name") or target.get("id")
            cmd = target.get("command") or act.get("cmd") or "(none)"
            lines.extend([
                f" \x1b[1;33mSelected Action:\x1b[0m \x1b[1;37m{atitle}\x1b[0m",
                f" \x1b[1;36mCommand:\x1b[0m         \x1b[38;5;116m{cmd}\x1b[0m",
                "",
                " \x1b[1;37mPayload Inspector:\x1b[0m",
            ])
            try:
                dumped = json.dumps(act, indent=2)
                for dl in dumped.splitlines():
                    lines.append(f"   \x1b[38;5;244m{dl}\x1b[0m")
            except Exception:
                pass

        lines.extend([
            "",
            f" \x1b[38;5;240m╭─ Actions {'─' * max(0, width - 15)}╮\x1b[0m",
            " \x1b[38;5;240m│\x1b[0m \x1b[1;32m[Enter]\x1b[0m Run Action    \x1b[1;32m[e]\x1b[0m Edit plugin.json",
            " \x1b[38;5;240m│\x1b[0m \x1b[1;32m[f]\x1b[0m     Float Window  \x1b[1;32m[R]\x1b[0m Reload All",
            f" \x1b[38;5;240m╰{'─' * max(0, width - 4)}╯\x1b[0m",
        ])

        out = []
        for l in lines[:height]:
            out.append(truncate_ansi(l, width))
        return out

    def handle_key(self, key: str, tui: Any, target: Optional[Dict[str, Any]]) -> bool:
        if key == "R":
            self.invalidate_cache()
            self._cached_plugin_items.clear()
            self._discover_plugins()
            tui.flash_message = "✓ Reloaded plugins from ~/.pixos/plugins"
            return True

        if not target:
            return False

        p = target.get("plugin") or {}
        mpath = p.get("manifest_path")

        if key == "e":
            if mpath and os.path.exists(mpath):
                tui.flash_message = f"⚡ Editing plugin manifest: {mpath}"
                launch_breakout_floating(target=mpath, mode="edit", width=80)
                return True

        if key == "f":
            # Breakout floating window
            pdir = p.get("plugin_dir") or str(Path.home())
            tui.flash_message = f"⚡ Floating breakout for plugin: {p.get('name')}"
            launch_breakout_floating(target=pdir, mode="browse", width=75)
            return True

        if key in ("\n", "\r", "r") and target.get("type") == "plugin_action":
            cmd = target.get("command")
            if not cmd:
                tui.flash_message = "❌ Action has no command defined"
                return True

            pdir = p.get("plugin_dir") or str(Path.home())
            tui.flash_message = f"🚀 Executing action: {cmd[:40]}..."
            try:
                subprocess.Popen(
                    cmd,
                    shell=True,
                    cwd=pdir,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except Exception as e:
                tui.flash_message = f"❌ Execution error: {e}"
            return True

        return False

    def get_footer(self, target: Optional[Dict[str, Any]], width: int) -> str:
        s_part = f"\x1b[1;33m[F6 Plugins]\x1b[0m loaded:\x1b[1;36m{len(self._discovered_plugins)}\x1b[0m"
        keys_part = "\x1b[1;32m[Enter]\x1b[0mRun \x1b[1;32m[e]\x1b[0mEdit \x1b[1;32m[f]\x1b[0mFloat \x1b[1;32m[R]\x1b[0mReload \x1b[1;32m[F1-F5]\x1b[0mViews"
        vis_s = get_visible_width(s_part)
        vis_k = get_visible_width(keys_part)
        gap = max(2, width - vis_s - vis_k - 2)
        return truncate_ansi(f" {s_part}{' ' * gap}{keys_part} ", width)
