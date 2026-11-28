"""Unified Fuzzy Command & Action Palette for trix (TreeNavigator).

Provides a context-aware, fuzzy-searchable command palette overlay that
integrates cleanly with TreeNavigator's key, mouse, and modal-rendering
conventions without coupling directly to TreeNavigator internals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from magic import termcells as _termcells

    def get_visible_width(s: str) -> int:
        return _termcells.get_visible_width(s)

    def truncate_ansi(s: str, max_w: int, pad: bool = True) -> str:
        return _termcells.truncate_ansi(s, max_w, pad=pad)

except Exception:  # pragma: no cover - fallback for isolated imports
    import re

    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

    def get_visible_width(s: str) -> int:
        return len(_ANSI_RE.sub("", s))

    def truncate_ansi(s: str, max_w: int, pad: bool = True) -> str:
        plain = _ANSI_RE.sub("", s)
        if len(plain) > max_w:
            out = plain[:max_w]
        else:
            out = plain
        if pad and len(out) < max_w:
            out += " " * (max_w - len(out))
        return out


# Domain constants matching tree_navigator.py
DOMAIN_FLEET = 0
DOMAIN_TASKS = 1
DOMAIN_FILES = 2
DOMAIN_NOTES = 3
DOMAIN_CALENDAR = 4
DOMAIN_PLUGIN = 5

INTERACT_NORMAL = 0
INTERACT_COMMAND = 1
INTERACT_PASSTHROUGH = 2


@dataclass(frozen=True)
class PaletteAction:
    """A single command/action entry in the trix command palette."""

    id: str
    label: str
    key_hint: str
    category: str
    keywords: Tuple[str, ...]
    when: Callable[[Any], bool]
    run: Callable[[Any], None]


@dataclass
class _PaletteState:
    open: bool = False
    query: str = ""
    selected_idx: int = 0
    scroll: int = 0
    recent: List[str] = field(default_factory=list)
    # (sx, sy, modal_w, modal_h, list_start_y, visible_rows)
    last_box: Optional[Tuple[int, int, int, int, int, int]] = None
    filtered_ids: List[str] = field(default_factory=list)


def _get_state(nav: Any) -> _PaletteState:
    st = getattr(nav, "_cmd_palette_state", None)
    if not isinstance(st, _PaletteState):
        st = _PaletteState()
        setattr(nav, "_cmd_palette_state", st)
    return st


def _mark_dirty(nav: Any) -> None:
    fn = getattr(nav, "mark_dirty", None)
    if callable(fn):
        fn()


def _set_status(nav: Any, msg: str) -> None:
    fn = getattr(nav, "set_status", None)
    if callable(fn):
        fn(msg)


def _has_target(nav: Any) -> bool:
    fn = getattr(nav, "get_selected_target", None)
    if callable(fn):
        return fn() is not None
    return False


def _has_selection_or_staged(nav: Any) -> bool:
    return bool(
        getattr(nav, "selected_targets", None)
        or getattr(nav, "staged_move_targets", None)
    )


def _always(_nav: Any) -> bool:
    return True


def _call_if_present(nav: Any, method_name: str, *args: Any, **kwargs: Any) -> bool:
    fn = getattr(nav, method_name, None)
    if callable(fn):
        fn(*args, **kwargs)
        return True
    return False


def _run_domain(domain_id: int, name: str) -> Callable[[Any], None]:
    def _runner(nav: Any) -> None:
        if not _call_if_present(nav, "set_domain", domain_id):
            setattr(nav, "domain", domain_id)
            _set_status(nav, f"Domain View: {name}")

    return _runner


def _run_toggle_zoom(nav: Any) -> None:
    cur = bool(getattr(nav, "fullscreen_preview", False))
    nxt = not cur
    setattr(nav, "fullscreen_preview", nxt)
    if nxt:
        setattr(nav, "active_col", 2)
        _set_status(nav, "Fullscreen Pane View (z/Esc to restore)")
    else:
        _set_status(nav, "Restored Tri-View")


def _run_toggle_compact(nav: Any) -> None:
    cur = bool(getattr(nav, "compact_mode", False))
    nxt = not cur
    setattr(nav, "compact_mode", nxt)
    _set_status(nav, f"Compact mode {'ON' if nxt else 'OFF'}")


def _run_toggle_mux(nav: Any) -> None:
    try:
        from magic import trix_mux as _mux

        _mux.toggle(nav)
    except Exception as exc:
        _set_status(nav, f"Mux toggle failed: {exc}")


def _run_passthrough(nav: Any) -> None:
    setattr(nav, "interact_mode", INTERACT_PASSTHROUGH)
    setattr(nav, "input_mode", False)
    setattr(nav, "active_col", 2)
    setattr(nav, "preview_scroll", 0)
    _set_status(nav, "Terminal Passthrough: keys streamed to pane PTY")


def _run_copy_id(nav: Any) -> None:
    target = nav.get_selected_target() if callable(getattr(nav, "get_selected_target", None)) else None
    if not target:
        _set_status(nav, "No target selected")
        return
    tid = (
        target.get("pane_id")
        or target.get("id")
        or target.get("session")
        or target.get("name")
        or ""
    )
    if tid:
        try:
            from magic.tree_navigator import copy_text_to_clipboard

            copy_text_to_clipboard(str(tid))
        except Exception:
            pass
        _set_status(nav, f"Copied ID: {tid}")
    else:
        _call_if_present(nav, "action_copy_targets")


def _run_view_builder(nav: Any) -> None:
    setattr(nav, "_view_palette_open", False)
    try:
        from magic import trix_view_builder as _tvb
        _tvb.open_builder(nav, prefill_from_search=False)
        return
    except Exception:
        pass
    setattr(nav, "_view_editor_open", True)
    setattr(nav, "_view_editor_err", "")
    setattr(nav, "interact_mode", INTERACT_COMMAND)
    setattr(nav, "input_mode", True)
    setattr(nav, "input_buf", '{"name": "", "rules": []}')
    _set_status(nav, "New view: edit JSON, Enter to save (Esc cancels)")


def _run_activity_log(nav: Any) -> None:
    try:
        from magic import trix_toast_log as _toast_log
        _toast_log.open_log(nav)
        return
    except Exception:
        pass
    if _call_if_present(nav, "action_open_activity_log"):
        return
    if _call_if_present(nav, "action_open_health_drawer"):
        return
    setattr(nav, "output_drawer_open", True)
    _set_status(nav, "Opened Activity / Output Drawer")


def _run_agent_switcher(nav: Any) -> None:
    setattr(nav, "agent_switcher_open", True)
    setattr(nav, "agent_switcher_idx", 0)
    setattr(nav, "agent_switcher_filter", "")
    setattr(nav, "magic_modal_open", True)
    _set_status(nav, "Quick Agent Switcher")


def _run_sort(nav: Any) -> None:
    col = int(getattr(nav, "active_col", 0))
    if col not in (0, 1):
        col = 0
    if not _call_if_present(nav, "_cycle_col_sort", col):
        _set_status(nav, f"Cycled sort for column {col + 1}")


def _run_search(nav: Any) -> None:
    if not _call_if_present(nav, "_enter_search_mode"):
        setattr(nav, "search_mode", True)
        setattr(nav, "interact_mode", 3)
        _set_status(nav, "Search mode")


def _run_spawn_agent(nav: Any) -> None:
    target = nav.get_selected_target() if callable(getattr(nav, "get_selected_target", None)) else None
    nid = "local"
    sock = None
    if isinstance(target, dict):
        nid = target.get("node_id") or target.get("node") or target.get("id") or "local"
        sock = target.get("socket")
    _call_if_present(nav, "action_open_spawn_modal", nid, is_agent=True, socket=sock)


def _run_keys_help(nav: Any) -> None:
    setattr(nav, "footer_help_open", True)
    setattr(nav, "footer_help_q", "")
    setattr(nav, "footer_help_idx", 0)


def _run_quit(nav: Any) -> None:
    setattr(nav, "running", False)


def default_actions() -> List[PaletteAction]:
    """Return the built-in registry of context-aware trix actions."""
    return [
        # Domain jumps
        PaletteAction(
            id="domain.fleet",
            label="Jump to Fleet & Tmux Sockets",
            key_hint="F1",
            category="Navigate",
            keywords=("fleet", "tmux", "sockets", "nodes", "domain", "1"),
            when=_always,
            run=_run_domain(DOMAIN_FLEET, "Fleet"),
        ),
        PaletteAction(
            id="domain.tasks",
            label="Jump to Tasks & DAG Swarms",
            key_hint="F2",
            category="Navigate",
            keywords=("tasks", "dag", "swarms", "calendar.db", "domain", "2"),
            when=_always,
            run=_run_domain(DOMAIN_TASKS, "Tasks"),
        ),
        PaletteAction(
            id="domain.files",
            label="Jump to Files & Worktrees",
            key_hint="F3",
            category="Navigate",
            keywords=("files", "worktrees", "yazi", "git", "domain", "3"),
            when=_always,
            run=_run_domain(DOMAIN_FILES, "Files"),
        ),
        PaletteAction(
            id="domain.notes",
            label="Jump to Notes Vault & Checklists",
            key_hint="F4",
            category="Navigate",
            keywords=("notes", "vault", "markdown", "checklists", "domain", "4"),
            when=_always,
            run=_run_domain(DOMAIN_NOTES, "Notes"),
        ),
        PaletteAction(
            id="domain.calendar",
            label="Jump to Calendar & Agenda",
            key_hint="F5",
            category="Navigate",
            keywords=("calendar", "agenda", "schedule", "events", "domain", "5"),
            when=_always,
            run=_run_domain(DOMAIN_CALENDAR, "Calendar"),
        ),
        PaletteAction(
            id="domain.plugin",
            label="Jump to Plugins & Extensions",
            key_hint="F6",
            category="Navigate",
            keywords=("plugins", "extensions", "modular", "domain", "6"),
            when=_always,
            run=_run_domain(DOMAIN_PLUGIN, "Plugins"),
        ),
        # Target / Session actions
        PaletteAction(
            id="session.attach",
            label="Attach Live to Target",
            key_hint="Enter",
            category="Session",
            keywords=("attach", "live", "tmux", "connect", "pane"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_attach"),
        ),
        PaletteAction(
            id="session.passthrough",
            label="Enter Terminal Passthrough",
            key_hint="a",
            category="Session",
            keywords=("terminal", "passthrough", "pty", "type", "interact"),
            when=_has_target,
            run=_run_passthrough,
        ),
        PaletteAction(
            id="session.freeze",
            label="Freeze / Thaw Run Scope",
            key_hint="*",
            category="Session",
            keywords=("freeze", "thaw", "pause", "resume", "cgroup", "cgs"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_cgs_freeze_thaw"),
        ),
        PaletteAction(
            id="session.throttle",
            label="Throttle CPU / Quota",
            key_hint="t",
            category="Session",
            keywords=("throttle", "cpu", "quota", "limit", "cgs"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_cgs_throttle"),
        ),
        PaletteAction(
            id="session.rename",
            label="Rename Target",
            key_hint="r",
            category="Session",
            keywords=("rename", "title", "name", "session", "window", "pane"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_start_rename"),
        ),
        PaletteAction(
            id="session.kill",
            label="Kill / Reap Target",
            key_hint="x",
            category="Session",
            keywords=("kill", "reap", "close", "terminate", "stop"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_kill_target", confirm=True),
        ),
        PaletteAction(
            id="session.batch_reap",
            label="Batch Reap Modal",
            key_hint="^X",
            category="Session",
            keywords=("batch", "reap", "cleanup", "prune", "kill"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_open_batch_reap_modal"),
        ),
        PaletteAction(
            id="session.copy_id",
            label="Copy Target ID",
            key_hint="y",
            category="Session",
            keywords=("copy", "id", "clipboard", "yank", "pane_id"),
            when=_has_target,
            run=_run_copy_id,
        ),
        PaletteAction(
            id="session.new_window",
            label="New Window in Session",
            key_hint="N",
            category="Session",
            keywords=("new", "window", "tmux", "create"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_new_window"),
        ),
        PaletteAction(
            id="session.split_v",
            label="Split Pane Vertical",
            key_hint="v",
            category="Session",
            keywords=("split", "vertical", "pane", "tmux"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_split_pane", vertical=True),
        ),
        PaletteAction(
            id="session.split_h",
            label="Split Pane Horizontal",
            key_hint="_",
            category="Session",
            keywords=("split", "horizontal", "pane", "tmux"),
            when=_has_target,
            run=lambda nav: _call_if_present(nav, "action_split_pane", vertical=False),
        ),
        # View & Layout actions
        PaletteAction(
            id="view.zoom",
            label="Toggle Fullscreen Pane Zoom",
            key_hint="z",
            category="View",
            keywords=("zoom", "fullscreen", "preview", "maximize", "tri-view"),
            when=_always,
            run=_run_toggle_zoom,
        ),
        PaletteAction(
            id="view.health_drawer",
            label="Open Quick Health Drawer",
            key_hint="Alt+1",
            category="View",
            keywords=("health", "drawer", "diagnostics", "status", "alerts"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_open_health_drawer"),
        ),
        PaletteAction(
            id="view.views_palette",
            label="Open Saved Views Palette",
            key_hint="V",
            category="View",
            keywords=("views", "saved", "palette", "filter", "preset"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_open_views_palette"),
        ),
        PaletteAction(
            id="view.next_view",
            label="Cycle Next Saved View",
            key_hint=">",
            category="View",
            keywords=("next", "view", "cycle", "switch"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_cycle_view", 1),
        ),
        PaletteAction(
            id="view.builder",
            label="Open View Builder",
            key_hint="Vn",
            category="View",
            keywords=("view", "builder", "editor", "create", "json", "rules"),
            when=_always,
            run=_run_view_builder,
        ),
        PaletteAction(
            id="view.mux_mode",
            label="Toggle Mux Grid Mode",
            key_hint="X",
            category="View",
            keywords=("mux", "grid", "awesomemux", "tiles"),
            when=_always,
            run=_run_toggle_mux,
        ),
        PaletteAction(
            id="view.layout",
            label="Open Layout Picker",
            key_hint="L",
            category="View",
            keywords=("layout", "master", "stack", "grid", "columns"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_open_layout_modal"),
        ),
        PaletteAction(
            id="view.compact",
            label="Toggle Compact Mode",
            key_hint="C",
            category="View",
            keywords=("compact", "dense", "density", "rows"),
            when=_always,
            run=_run_toggle_compact,
        ),
        PaletteAction(
            id="view.sort",
            label="Cycle Column Sort",
            key_hint=";",
            category="View",
            keywords=("sort", "order", "az", "za", "column"),
            when=_always,
            run=_run_sort,
        ),
        PaletteAction(
            id="view.search",
            label="Filter / Search Columns",
            key_hint="/",
            category="View",
            keywords=("filter", "search", "find", "grep", "regex"),
            when=_always,
            run=_run_search,
        ),
        PaletteAction(
            id="view.jump_needs_input",
            label="Jump to Next Needs-Input",
            key_hint="^N",
            category="Navigate",
            keywords=("needs", "input", "prompt", "attention", "next", "jump"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_jump_needs_input"),
        ),
        # Agent & Swarm actions
        PaletteAction(
            id="agent.spawn",
            label="Spawn Agent / Session",
            key_hint="s",
            category="Agent",
            keywords=("spawn", "agent", "new", "session", "claude", "codex"),
            when=_always,
            run=_run_spawn_agent,
        ),
        PaletteAction(
            id="agent.swarm",
            label="Open Fleet Swarm Dispatcher",
            key_hint="S",
            category="Agent",
            keywords=("swarm", "fleet", "dispatch", "distributed", "parallel"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_open_swarm_modal"),
        ),
        PaletteAction(
            id="agent.switcher",
            label="Quick Agent Switcher",
            key_hint="@",
            category="Agent",
            keywords=("agent", "switcher", "jump", "filter"),
            when=_always,
            run=_run_agent_switcher,
        ),
        PaletteAction(
            id="agent.task_add",
            label="Quick-Add Task",
            key_hint="T",
            category="Agent",
            keywords=("task", "add", "todo", "create", "calendar"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_open_task_modal"),
        ),
        # Bulk & System actions
        PaletteAction(
            id="bulk.actions",
            label="Bulk Actions / Move Picker",
            key_hint="P",
            category="Bulk",
            keywords=("bulk", "move", "picker", "selected", "staged", "batch"),
            when=_has_selection_or_staged,
            run=lambda nav: _call_if_present(nav, "action_open_move_picker"),
        ),
        PaletteAction(
            id="system.activity_log",
            label="Toast / Activity Log",
            key_hint="A",
            category="System",
            keywords=("toast", "activity", "log", "history", "events", "drawer"),
            when=_always,
            run=_run_activity_log,
        ),
        PaletteAction(
            id="system.keys_help",
            label="Show All Keybindings",
            key_hint="?",
            category="System",
            keywords=("help", "keys", "keybindings", "shortcuts", "cheatsheet"),
            when=_always,
            run=_run_keys_help,
        ),
        PaletteAction(
            id="system.reload",
            label="Hot-Reload Trix",
            key_hint="^\\",
            category="System",
            keywords=("reload", "restart", "hot", "refresh"),
            when=_always,
            run=lambda nav: _call_if_present(nav, "action_reload"),
        ),
        PaletteAction(
            id="system.quit",
            label="Quit Trix",
            key_hint="q",
            category="System",
            keywords=("quit", "exit", "close", "bye"),
            when=_always,
            run=_run_quit,
        ),
    ]


def _get_registry(nav: Any) -> List[PaletteAction]:
    custom = getattr(nav, "_cmd_palette_actions", None)
    if custom is not None:
        return list(custom)
    return default_actions()


def _subsequence_score(needle: str, haystack: str) -> Optional[int]:
    """Return fuzzy subsequence score if all chars of needle appear in order in haystack."""
    if not needle:
        return 0
    n_len = len(needle)
    h_len = len(haystack)
    if n_len > h_len:
        return None
    ni = 0
    score = 0
    prev_match = -2
    for hi, ch in enumerate(haystack):
        if ch == needle[ni]:
            score += 10
            if hi == prev_match + 1:
                score += 15  # consecutive bonus
            if hi == 0 or haystack[hi - 1] in (" ", "-", "_", "/", ".", ":"):
                score += 12  # word-boundary bonus
            prev_match = hi
            ni += 1
            if ni == n_len:
                # Prefer tighter matches
                score -= (hi - n_len) // 4
                return score
    return None


def _score_token(token: str, action: PaletteAction) -> Optional[int]:
    """Score a single lowercase query token against an action."""
    lbl = action.label.lower()
    cat = action.category.lower()
    hint = action.key_hint.lower()
    kw_str = " ".join(action.keywords).lower()
    aid = action.id.lower()

    best: Optional[int] = None

    def _consider(val: Optional[int]) -> None:
        nonlocal best
        if val is not None and (best is None or val > best):
            best = val

    # Exact / prefix / substring checks on label
    if lbl == token:
        _consider(200)
    elif lbl.startswith(token):
        _consider(150)
    elif token in lbl:
        idx = lbl.find(token)
        if idx > 0 and lbl[idx - 1] in (" ", "-", "/"):
            _consider(135)
        else:
            _consider(110)

    # Word-prefix acronym match on label (e.g. "br" -> "Batch Reap")
    words = [w for w in lbl.replace("/", " ").replace("-", " ").split() if w]
    if len(token) >= 2 and len(words) >= len(token):
        initials = "".join(w[0] for w in words)
        if initials.startswith(token):
            _consider(125)

    # Keywords & category & key_hint
    for kw in action.keywords:
        kwl = kw.lower()
        if kwl == token:
            _consider(120)
        elif kwl.startswith(token):
            _consider(105)
        elif token in kwl:
            _consider(85)

    if cat.startswith(token):
        _consider(90)
    elif token in cat:
        _consider(70)

    if hint == token:
        _consider(115)
    elif token in hint:
        _consider(80)

    if token in aid:
        _consider(75)

    # Fuzzy subsequence fallback on label, then combined searchable text
    sub_lbl = _subsequence_score(token, lbl)
    if sub_lbl is not None:
        _consider(40 + sub_lbl)

    combined = f"{lbl} {cat} {kw_str} {hint}"
    sub_comb = _subsequence_score(token, combined)
    if sub_comb is not None:
        _consider(10 + sub_comb)

    return best


def filter_actions(nav: Any, query: str) -> List[PaletteAction]:
    """Filter and rank context-eligible actions for ``query`` + recency."""
    st = _get_state(nav)
    registry = _get_registry(nav)
    eligible: List[PaletteAction] = []
    for act in registry:
        try:
            if act.when(nav):
                eligible.append(act)
        except Exception:
            continue

    recent_map: Dict[str, int] = {}
    for rank, aid in enumerate(st.recent):
        if aid not in recent_map:
            recent_map[aid] = rank

    tokens = [t for t in (query or "").strip().lower().split() if t]
    if not tokens:
        # Sort recently used first (preserving MRU order), then registry order
        def _empty_key(item: Tuple[int, PaletteAction]) -> Tuple[int, int]:
            orig_idx, act = item
            if act.id in recent_map:
                return (0, recent_map[act.id])
            return (1, orig_idx)

        ranked = sorted(enumerate(eligible), key=_empty_key)
        return [act for _, act in ranked]

    scored: List[Tuple[int, int, PaletteAction]] = []
    for orig_idx, act in enumerate(eligible):
        total = 0
        matched_all = True
        for tok in tokens:
            s = _score_token(tok, act)
            if s is None:
                matched_all = False
                break
            total += s
        if not matched_all:
            continue
        if act.id in recent_map:
            # Boost recently used actions
            total += max(5, 40 - recent_map[act.id] * 4)
        scored.append((total, -orig_idx, act))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [act for _, _, act in scored]


def open_palette(nav: Any, initial_query: str = "") -> None:
    """Open the command palette on ``nav`` with an optional initial query."""
    st = _get_state(nav)
    st.open = True
    try:
        setattr(nav, "jump_palette_open", True)
    except Exception:
        pass
    st.query = initial_query or ""
    st.selected_idx = 0
    st.scroll = 0
    st.last_box = None
    _mark_dirty(nav)


def close_palette(nav: Any) -> None:
    """Close the command palette on ``nav``."""
    st = _get_state(nav)
    st.open = False
    try:
        setattr(nav, "jump_palette_open", False)
    except Exception:
        pass
    st.last_box = None
    _mark_dirty(nav)


def is_open(nav: Any) -> bool:
    """Return True if the command palette is currently open on ``nav``."""
    st = getattr(nav, "_cmd_palette_state", None)
    return bool(st and st.open)


def _execute_action(nav: Any, action: PaletteAction) -> None:
    st = _get_state(nav)
    if action.id in st.recent:
        st.recent.remove(action.id)
    st.recent.insert(0, action.id)
    if len(st.recent) > 20:
        del st.recent[20:]
    close_palette(nav)
    action.run(nav)


def handle_key(nav: Any, key: str) -> bool:
    """Handle a keypress while the palette is open. Returns True if consumed."""
    if not is_open(nav):
        return False
    st = _get_state(nav)
    matches = filter_actions(nav, st.query)

    if key == "\x1b":  # Esc
        close_palette(nav)
        try:
            nav.jump_palette_open = False
        except Exception:
            pass
        return True

    if key in ("\r", "\n"):  # Enter
        if matches:
            idx = max(0, min(st.selected_idx, len(matches) - 1))
            _execute_action(nav, matches[idx])
        else:
            close_palette(nav)
        return True

    # Navigation: Up/Down arrows, Ctrl+P/Ctrl+N always; k/j when query is empty
    is_up = key in ("\x1b[A", "\x10") or (key == "k" and st.query == "")
    is_down = key in ("\x1b[B", "\x0e") or (key == "j" and st.query == "")
    if is_up:
        if matches:
            st.selected_idx = (st.selected_idx - 1) % len(matches)
            _mark_dirty(nav)
        return True
    if is_down:
        if matches:
            st.selected_idx = (st.selected_idx + 1) % len(matches)
            _mark_dirty(nav)
        return True

    # Legacy jump-palette digit shortcut: empty query + 1..6 selects domain.
    if st.query == "" and key in ("1", "2", "3", "4", "5", "6"):
        try:
            from magic.tree_navigator import (DOMAIN_CALENDAR as _D_CAL,
                DOMAIN_FILES as _D_FIL, DOMAIN_FLEET as _D_FLE,
                DOMAIN_NOTES as _D_NOT, DOMAIN_PLUGIN as _D_PLU,
                DOMAIN_TASKS as _D_TAS)
            _dom_map = {"1": _D_FLE, "2": _D_TAS, "3": _D_FIL,
                        "4": _D_NOT, "5": _D_CAL, "6": _D_PLU}
            close_palette(nav)
            nav.set_domain(_dom_map[key])
        except Exception:
            close_palette(nav)
        return True

    if key in ("\x7f", "\x08"):  # Backspace
        if st.query:
            st.query = st.query[:-1]
            st.selected_idx = 0
            st.scroll = 0
            _mark_dirty(nav)
        return True

    if key == "\x15":  # Ctrl+U
        if st.query:
            st.query = ""
            st.selected_idx = 0
            st.scroll = 0
            _mark_dirty(nav)
        return True

    # Printable character typing
    if len(key) == 1 and ord(key) >= 32 and ord(key) != 127:
        st.query += key
        st.selected_idx = 0
        st.scroll = 0
        _mark_dirty(nav)
        return True

    return True


def handle_mouse(nav: Any, btn: int, x: int, y: int, is_press: bool) -> bool:
    """Handle mouse events while the palette is open. Returns True if consumed."""
    if not is_open(nav):
        return False
    st = _get_state(nav)
    matches = filter_actions(nav, st.query)
    is_wheel = bool(btn & 64) or (64 <= btn <= 95)

    if is_wheel:
        if matches:
            wheel_dir = btn & 3
            if wheel_dir == 0:
                st.selected_idx = max(0, st.selected_idx - 1)
            elif wheel_dir == 1:
                st.selected_idx = min(len(matches) - 1, st.selected_idx + 1)
            _mark_dirty(nav)
        return True

    if not is_press:
        return True

    box = st.last_box
    if box is None:
        return True
    sx, sy, modal_w, modal_h, list_start_y, visible_rows = box

    # Click outside modal -> close
    if x < sx or x >= sx + modal_w or y < sy or y >= sy + modal_h:
        close_palette(nav)
        return True

    # Click on an action row -> execute
    if list_start_y <= y < list_start_y + visible_rows and matches:
        clicked_idx = st.scroll + (y - list_start_y)
        if 0 <= clicked_idx < len(matches):
            _execute_action(nav, matches[clicked_idx])
            return True

    return True


def render_overlay(
    nav: Any,
    lines: Any,
    draw_w: Optional[int] = None,
    draw_h: Optional[int] = None,
) -> List[str]:
    """Paint the command palette modal over ``lines`` (or blank canvas if 2-arg).

    Supports both TreeNavigator modal style:
        render_overlay(nav, lines, draw_w, draw_h) -> List[str]
    and standalone 2-arg style:
        render_overlay(nav, draw_w, draw_h) -> List[str]
    """
    if isinstance(lines, int) and draw_w is not None and draw_h is None:
        # 2-arg call: render_overlay(nav, draw_w, draw_h)
        w = lines
        h = draw_w
        base_lines = [" " * w for _ in range(h)]
    else:
        base_lines = list(lines) if lines is not None else []
        w = int(draw_w or (max((get_visible_width(l) for l in base_lines), default=80)))
        h = int(draw_h or len(base_lines) or 24)
        while len(base_lines) < h:
            base_lines.append("")

    if not is_open(nav):
        return base_lines

    st = _get_state(nav)
    matches = filter_actions(nav, st.query)
    total_eligible = sum(1 for a in _get_registry(nav) if _safe_when(a, nav))

    modal_w = min(72, max(32, w - 4))
    inner_w = modal_w - 4  # "│ " + content + " │"
    max_body = max(3, min(14, h - 7))

    if matches:
        st.selected_idx = max(0, min(st.selected_idx, len(matches) - 1))
        if st.selected_idx < st.scroll:
            st.scroll = st.selected_idx
        elif st.selected_idx >= st.scroll + max_body:
            st.scroll = st.selected_idx - max_body + 1
        st.scroll = max(0, min(st.scroll, max(0, len(matches) - max_body)))
    else:
        st.selected_idx = 0
        st.scroll = 0

    def _row(content: str) -> str:
        t = truncate_ansi(content, inner_w, pad=False)
        vis = get_visible_width(t)
        return f"│ {t}{' ' * max(0, inner_w - vis)} │"

    title = " COMMAND PALETTE "
    fill_l = max(1, (modal_w - 2 - len(title)) // 2)
    fill_r = max(1, modal_w - 2 - len(title) - fill_l)
    rows: List[str] = [f"╭{'─' * fill_l}{title}{'─' * fill_r}╮"]

    count_str = f"{len(matches)}/{total_eligible}"
    q_max = max(4, inner_w - len(count_str) - 5)
    q_disp = st.query[-q_max:] if len(st.query) > q_max else st.query
    rows.append(_row(f"\x1b[1;36m>\x1b[0m {q_disp}\x1b[7m \x1b[0m  \x1b[2m{count_str}\x1b[0m"))
    rows.append(f"├{'─' * (modal_w - 2)}┤")

    list_offset_in_rows = len(rows)
    if not matches:
        rows.append(_row("  \x1b[2m(no matching commands)\x1b[0m"))
        for _ in range(max_body - 1):
            rows.append(_row(""))
        visible_rows = 0
    else:
        end = min(len(matches), st.scroll + max_body)
        visible_rows = end - st.scroll
        for idx in range(st.scroll, end):
            act = matches[idx]
            is_sel = idx == st.selected_idx
            cat_tag = f"[{act.category[:8]}]"
            hint_tag = f"[{act.key_hint}]" if act.key_hint else ""
            # Reserve space for cursor (2), category, and key hint
            cat_w = min(10, len(cat_tag))
            hint_w = len(hint_tag)
            lbl_budget = max(8, inner_w - 2 - cat_w - 1 - hint_w - 2)
            lbl = act.label[:lbl_budget]
            pad_mid = max(1, inner_w - 2 - len(lbl) - cat_w - 1 - hint_w)
            if is_sel:
                line = (
                    f"\x1b[1;32m▶\x1b[0m \x1b[1;37m{lbl}\x1b[0m"
                    f"{' ' * pad_mid}\x1b[36m{cat_tag}\x1b[0m \x1b[1;33m{hint_tag}\x1b[0m"
                )
            else:
                line = (
                    f"  \x1b[38;5;250m{lbl}\x1b[0m"
                    f"{' ' * pad_mid}\x1b[2m{cat_tag} {hint_tag}\x1b[0m"
                )
            rows.append(_row(line))
        while len(rows) < list_offset_in_rows + max_body:
            rows.append(_row(""))

    footer_txt = "\x1b[2m[↑/↓] Move │ [Enter] Run │ [^U] Clear │ [Esc] Close\x1b[0m"
    rows.append(_row(footer_txt))
    rows.append(f"╰{'─' * (modal_w - 2)}╯")

    modal_h = len(rows)
    sx = max(0, (w - modal_w) // 2)
    sy = max(0, (h - modal_h) // 2)
    st.last_box = (sx, sy, modal_w, modal_h, sy + list_offset_in_rows, visible_rows)
    st.filtered_ids = [a.id for a in matches]

    out = list(base_lines)
    for i, r in enumerate(rows):
        ri = sy + i
        if 0 <= ri < len(out):
            base = truncate_ansi(out[ri], sx, pad=True)
            out[ri] = truncate_ansi(f"{base}\x1b[0m\x1b[48;2;20;28;44;37m{r}\x1b[0m", w, pad=False)
    return out


def _safe_when(action: PaletteAction, nav: Any) -> bool:
    try:
        return bool(action.when(nav))
    except Exception:
        return False


# Alias matching paint_overlay naming if used by callers
paint_overlay = render_overlay
