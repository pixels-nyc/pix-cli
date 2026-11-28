"""Unit tests for cli/src/common/tui_shell.py."""

from __future__ import annotations

import curses
import os
import sys
import time
from pathlib import Path
from typing import List, Tuple

import pytest

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common.tui_shell import (
    SURFACES,
    AsyncProbeCache,
    DoubleEscGuard,
    SurfaceFocus,
    build_surface_jump_cmd,
    configure_curses_escdelay,
    format_focus_arg,
    is_compact_layout,
    parse_focus_arg,
    render_responsive_footer,
    run_surface_switcher_modal,
)


class MockWindow:
    """Headless mock curses window recording addnstr calls and feeding keys."""

    def __init__(self, h: int = 30, w: int = 100, keys: List[int] | None = None):
        self.h = h
        self.w = w
        self.keys = list(keys or [])
        self.draws: List[Tuple[int, int, str, int]] = []
        self.refreshes = 0

    def getmaxyx(self) -> Tuple[int, int]:
        return self.h, self.w

    def addnstr(self, y: int, x: int, s: str, n: int, attr: int = 0) -> None:
        self.draws.append((y, x, s[:n], attr))

    def refresh(self) -> None:
        self.refreshes += 1

    def getch(self) -> int:
        return self.keys.pop(0) if self.keys else -1


def test_configure_curses_escdelay(monkeypatch):
    monkeypatch.delenv("ESCDELAY", raising=False)
    val = configure_curses_escdelay(25)
    assert val == 25
    assert os.environ["ESCDELAY"] == "25"
    assert configure_curses_escdelay(-10) == 0
    assert os.environ["ESCDELAY"] == "0"


def test_double_esc_guard_without_draft():
    guard = DoubleEscGuard(window_secs=2.0)
    should_quit, msg = guard.handle_esc(has_unsaved_draft=False)
    assert should_quit is True
    assert msg == ""
    assert guard.is_armed() is False


def test_double_esc_guard_with_draft_and_expiry():
    now = [100.0]
    guard = DoubleEscGuard(window_secs=2.0, clock=lambda: now[0])

    # First Esc arms guard
    quit1, msg1 = guard.handle_esc(has_unsaved_draft=True)
    assert quit1 is False
    assert "Unsaved draft" in msg1
    assert guard.is_armed() is True

    # Second Esc within window confirms quit
    now[0] = 101.5
    quit2, msg2 = guard.handle_esc(has_unsaved_draft=True)
    assert quit2 is True
    assert msg2 == ""
    assert guard.is_armed() is False

    # Arm again and let window expire
    quit3, _ = guard.handle_esc(has_unsaved_draft=True)
    assert quit3 is False
    now[0] = 105.0
    assert guard.is_armed() is False
    quit4, msg4 = guard.handle_esc(has_unsaved_draft=True)
    assert quit4 is False
    assert "Unsaved draft" in msg4


def test_async_probe_cache_non_blocking_and_stale_while_revalidate():
    calls = [0]

    def slow_fetch():
        calls[0] += 1
        time.sleep(0.05)
        return f"v{calls[0]}"

    now = [10.0]
    cache = AsyncProbeCache(clock=lambda: now[0])

    t0 = time.monotonic()
    first = cache.get("health", slow_fetch, ttl_secs=5.0, default="loading")
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert first == "loading"
    assert elapsed_ms < 20.0  # must not wait for 50ms fetch

    assert cache.wait_for("health", timeout=2.0) is True
    assert cache.get("health", slow_fetch, ttl_secs=5.0, default="loading") == "v1"
    assert calls[0] == 1  # fresh hit does not re-fetch

    # Advance past TTL -> returns stale value immediately and refreshes in background
    now[0] = 20.0
    stale_val = cache.get("health", slow_fetch, ttl_secs=5.0, default="loading")
    assert stale_val == "v1"
    assert cache.wait_for("health", timeout=2.0) is True
    assert cache.peek("health") == "v2"
    assert calls[0] == 2


def test_async_probe_cache_handles_fetch_exception():
    def boom():
        raise RuntimeError("probe failed")

    cache = AsyncProbeCache()
    val = cache.get("bad", boom, ttl_secs=5.0, default="fallback")
    assert val == "fallback"
    assert cache.wait_for("bad", timeout=2.0) is True
    assert cache.peek("bad", "fallback") == "fallback"
    assert cache.last_error("bad") == "probe failed"
    assert cache.is_refreshing("bad") is False


def test_is_compact_layout_thresholds():
    assert is_compact_layout(30, 120) is False
    assert is_compact_layout(24, 90) is False
    assert is_compact_layout(24, 89) is True
    assert is_compact_layout(23, 120) is True
    assert is_compact_layout(20, 70) is True


def test_render_responsive_footer_wide_and_compact():
    buttons = [
        ("q", "Quit", "Q"),
        ("Space", "Peek Pane", "Peek"),
        ("^G", "Switch Surface", "Sw"),
        ("r", "Refresh", "Ref"),
    ]
    wide_win = MockWindow(h=30, w=100)
    wide_line = render_responsive_footer(wide_win, 29, buttons, compact=False)
    assert "[q] Quit" in wide_line
    assert "[Space] Peek Pane" in wide_line
    assert len(wide_win.draws) == 1

    narrow_win = MockWindow(h=20, w=30)
    compact_line = render_responsive_footer(narrow_win, 19, buttons, compact=True)
    assert "[q]Q" in compact_line
    assert len(compact_line) < 30
    assert len(narrow_win.draws) == 1


def test_surface_focus_round_trip_and_json():
    focus = SurfaceFocus(
        domain="task",
        item_id="42",
        task_id=42,
        wt_slug="tui-overhaul",
        plan_path="planning/tui.md",
        session_name="spawn-agy-42",
        draft="fix @developer ^agy",
    )
    encoded = format_focus_arg(focus)
    assert encoded.startswith("task:42?")
    decoded = parse_focus_arg(encoded)
    assert decoded == focus

    # Simple domain:id
    simple = SurfaceFocus(domain="work_order", item_id="wo-123")
    assert format_focus_arg(simple) == "work_order:wo-123"
    assert parse_focus_arg("work_order:wo-123") == simple

    # Empty
    assert format_focus_arg(None) == ""
    assert format_focus_arg(SurfaceFocus()) == ""
    assert parse_focus_arg("") is None

    # JSON format
    parsed_json = parse_focus_arg('{"domain":"plan","item_id":"p1","task_id":7}')
    assert parsed_json == SurfaceFocus(domain="plan", item_id="p1", task_id=7)


def test_build_surface_jump_cmd_all_surfaces():
    assert set(SURFACES.keys()) == {"spawn", "queue", "tasks", "plan", "work", "followup"}
    assert build_surface_jump_cmd("spawn") == ["spawn"]
    assert build_surface_jump_cmd("queue") == ["spawn", "queue"]
    assert build_surface_jump_cmd("queue_tui") == ["spawn", "queue"]

    focus = SurfaceFocus(domain="task", item_id="99", wt_slug="feat-x")
    cmd = build_surface_jump_cmd("work", focus=focus)
    assert cmd[:2] == ["work", "--focus"]
    assert parse_focus_arg(cmd[2]) == focus

    with pytest.raises(ValueError):
        build_surface_jump_cmd("nonexistent")


def test_run_surface_switcher_modal_navigation_and_shortcuts():
    focus = SurfaceFocus(domain="task", item_id="12", wt_slug="demo-wt")

    # Move down once from spawn -> queue, press Enter
    win1 = MockWindow(h=24, w=80, keys=[curses.KEY_DOWN, 10])
    chosen = run_surface_switcher_modal(win1, "spawn", focus=focus, has_color=False)
    assert chosen == "queue"
    assert any("Focus: task:12" in text for _, _, text, _ in win1.draws)

    # Number shortcut '5' -> work
    win2 = MockWindow(h=24, w=80, keys=[ord("5")])
    assert run_surface_switcher_modal(win2, "tasks", has_color=False) == "work"

    # Cancel with Esc
    win3 = MockWindow(h=24, w=80, keys=[27])
    assert run_surface_switcher_modal(win3, "plan", has_color=False) is None
