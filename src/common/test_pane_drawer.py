"""Unit tests for cli/src/common/pane_drawer.py."""

from __future__ import annotations

import curses
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List, Tuple

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common.pane_drawer import (
    PanePeekState,
    capture_pane_tail,
    detect_pane_stall,
    open_pane_drawer,
    send_pane_action,
)


class MockWindow:
    """Headless mock curses window for drawer rendering and input tests."""

    def __init__(self, h: int = 28, w: int = 100, keys: List[int] | None = None):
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


def test_detect_pane_stall_patterns_and_idle():
    stalled, reason = detect_pane_stall("Running migrations...\nProceed with drop? [y/N]")
    assert stalled is True
    assert "y/n" in reason.lower()

    stalled2, reason2 = detect_pane_stall("Tool call requires human approval\nDo you want to proceed?")
    assert stalled2 is True
    assert "approval_gate" in reason2

    stalled3, reason3 = detect_pane_stall("[sudo] password for super:")
    assert stalled3 is True
    assert "auth_prompt" in reason3

    stalled4, reason4 = detect_pane_stall("Compiling crate foo...\nStill working", idle_secs=150.0)
    assert stalled4 is True
    assert "idle>120s" in reason4

    stalled5, reason5 = detect_pane_stall("All 42 tests passed.", idle_secs=15.0)
    assert stalled5 is False
    assert reason5 == ""


def test_capture_pane_tail_success_and_error():
    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        return SimpleNamespace(returncode=0, stdout="line 1\nApply changes? [y/n]\n", stderr="")

    res = capture_pane_tail("spawn-agy-1", socket="/tmp/test.sock", lines=30, runner=fake_run)
    assert res["ok"] is True
    assert res["live"] is True
    assert res["stalled"] is True
    assert "y/n" in res["stall_reason"].lower()
    assert recorded[0][:3] == ["tmux", "-S", "/tmp/test.sock"]
    assert "-30" in recorded[0]

    # Empty session name
    empty = capture_pane_tail("")
    assert empty["ok"] is False
    assert "No session" in empty["error"]

    # Non-zero exit
    def fail_run(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="can't find session")

    err_res = capture_pane_tail("missing-sess", runner=fail_run)
    assert err_res["ok"] is False
    assert err_res["live"] is False
    assert "can't find session" in err_res["error"]


def test_send_pane_action_variants(monkeypatch):
    calls = []

    def ok_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok, msg = send_pane_action("sess-1", "approve", runner=ok_run)
    assert ok is True
    assert calls[-1][-3:] == ["sess-1", "y", "Enter"]

    ok, msg = send_pane_action("sess-1", "deny", runner=ok_run)
    assert ok is True
    assert calls[-1][-3:] == ["sess-1", "n", "Enter"]

    ok, msg = send_pane_action("sess-1", "inject", text="run pytest", runner=ok_run)
    assert ok is True
    assert calls[-1][-3:] == ["sess-1", "run pytest", "Enter"]

    # Empty inject rejected
    ok_empty, msg_empty = send_pane_action("sess-1", "inject", text="   ", runner=ok_run)
    assert ok_empty is False
    assert "Empty" in msg_empty

    # Attach outside tmux returns attach command
    monkeypatch.delenv("TMUX", raising=False)
    ok_att, msg_att = send_pane_action("sess-1", "attach", runner=ok_run)
    assert ok_att is True
    assert "attach-session" in msg_att

    # Attach inside tmux calls switch-client
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    ok_sw, _ = send_pane_action("sess-1", "attach", runner=ok_run)
    assert ok_sw is True
    assert "switch-client" in calls[-1]

    # Restore
    ok_rest, _ = send_pane_action("sess-1", "restore", runner=ok_run)
    assert ok_rest is True

    # Unknown action
    ok_bad, msg_bad = send_pane_action("sess-1", "explode", runner=ok_run)
    assert ok_bad is False
    assert "Unknown" in msg_bad


def test_open_pane_drawer_actions_and_scroll():
    actions_taken = []

    def fake_capture(session_name, socket=None, lines=40):
        return {
            "ok": True,
            "session": session_name,
            "live": True,
            "output": "\n".join(f"log line {i}" for i in range(30)) + "\nProceed? [y/n]",
            "stalled": True,
            "stall_reason": "interactive_prompt: y/n confirmation",
            "error": "",
        }

    def fake_action(session_name, action, text="", socket=None):
        actions_taken.append((session_name, action, text))
        return True, f"did {action}:{text}"

    # Scroll up, press 'y' (approve), then 'i' (inject), then Esc
    win = MockWindow(h=24, w=90, keys=[curses.KEY_UP, ord("y"), ord("i"), 27])
    res = open_pane_drawer(
        win,
        "spawn-dev-1",
        title="Worker #1",
        capture_fn=fake_capture,
        action_fn=fake_action,
        prompt_fn=lambda _scr, _p: "continue with tests",
        has_color=False,
    )
    assert res == "inject"
    assert actions_taken == [
        ("spawn-dev-1", "approve", ""),
        ("spawn-dev-1", "inject", "continue with tests"),
    ]
    assert any("STALLED" in txt for _, _, txt, _ in win.draws)
    assert any("[y] Approve" in txt for _, _, txt, _ in win.draws)

    # Press 'a' returns "attach" immediately
    win_att = MockWindow(h=24, w=90, keys=[ord("a")])
    assert (
        open_pane_drawer(
            win_att,
            "spawn-dev-1",
            capture_fn=fake_capture,
            action_fn=fake_action,
            has_color=False,
        )
        == "attach"
    )
    assert PanePeekState(session_name="s").lines == 40
