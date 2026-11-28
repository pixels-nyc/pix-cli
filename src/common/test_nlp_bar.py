"""Unit tests for cli/src/common/nlp_bar.py."""

from __future__ import annotations

import curses
import sys
from pathlib import Path
from typing import List, Tuple

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from common.nlp_bar import (
    TokenValidation,
    complete_nlp_token,
    get_ghost_hint,
    render_nlp_line,
    tokenize_nlp_input,
    validate_nlp_input,
)


CATALOGS = {
    "hats": ["developer", "auditor", "planner", "coordinator", "researcher"],
    "harnesses": ["agy", "claude", "muse", "pi", "codex"],
    "lenses": ["security", "perf", "architecture"],
    "nodes": ["local", "inspiron", "pixel", "bl"],
    "modes": ["!goal", "!plan", "!solve", "!review", "high", "low"],
    "files": ["cli/src/common/tui.py", "cli/src/common/tui_shell.py", "README.md"],
    "subjects": ["tui", "nori", "spawn"],
}


class MockWindow:
    """Headless mock curses window capturing addnstr calls with attributes."""

    def __init__(self, h: int = 10, w: int = 120):
        self.h = h
        self.w = w
        self.draws: List[Tuple[int, int, str, int]] = []

    def getmaxyx(self) -> Tuple[int, int]:
        return self.h, self.w

    def addnstr(self, y: int, x: int, s: str, n: int, attr: int = 0) -> None:
        self.draws.append((y, x, s[:n], attr))


def test_tokenize_all_sigils_and_node_disambiguation():
    text = "Fix crash @developer @inspiron ~pixel ^agy %security *tui +README.md !goal // check edge cases"
    tokens = tokenize_nlp_input(text, catalogs=CATALOGS)
    kinds = [(t.raw, t.kind, t.value) for t in tokens]
    assert ("@developer", "hat", "developer") in kinds
    assert ("@inspiron", "node", "inspiron") in kinds
    assert ("~pixel", "node", "pixel") in kinds
    assert ("^agy", "harness", "agy") in kinds
    assert ("%security", "lens", "security") in kinds
    assert ("*tui", "subject", "tui") in kinds
    assert ("+README.md", "file", "README.md") in kinds
    assert ("!goal", "tag", "goal") in kinds
    assert ("// check edge cases", "notes", "check edge cases") in kinds


def test_validate_nlp_input_valid_and_invalid_with_suggestions():
    text = "@devloper ^claud %sec ~inspirn !gol +README.md // note"
    vals = validate_nlp_input(text, catalogs=CATALOGS)
    by_raw = {v.raw: v for v in vals}

    assert by_raw["@devloper"].valid is False
    assert by_raw["@devloper"].suggestion == "developer"

    assert by_raw["^claud"].valid is False
    assert by_raw["^claud"].suggestion == "claude"

    assert by_raw["%sec"].valid is False
    assert by_raw["%sec"].suggestion == "security"

    assert by_raw["~inspirn"].valid is False
    assert by_raw["~inspirn"].suggestion == "inspiron"

    assert by_raw["!gol"].valid is False
    assert by_raw["!gol"].suggestion == "goal"

    assert by_raw["+README.md"].valid is True
    assert by_raw["// note"].valid is True


def test_validate_nlp_input_all_valid():
    text = "Ship feature @developer ^agy %perf ~inspiron *tui !plan +tui.py"
    vals = validate_nlp_input(text, catalogs=CATALOGS)
    assert len(vals) == 7
    assert all(v.valid for v in vals)


def test_complete_nlp_token_unique_and_multiple_and_ghost():
    # Unique completion
    new_text, new_pos, matches = complete_nlp_token("Fix @dev", 8, CATALOGS)
    assert new_text == "Fix @developer"
    assert new_pos == len("Fix @developer")
    assert matches == ["@developer"]

    # Multiple matches with common prefix extension
    cats = {"hats": ["dev-core", "dev-ui", "auditor"]}
    new_t2, new_p2, matches2 = complete_nlp_token("Run @d", 6, cats)
    assert new_t2 == "Run @dev-"
    assert new_p2 == len("Run @dev-")
    assert matches2 == ["@dev-core", "@dev-ui"]

    # Ghost hint at end of token
    hint = get_ghost_hint("Fix @dev", 8, CATALOGS)
    assert hint == "eloper"

    # No completion inside //notes
    t_notes = "Fix // @dev"
    out_t, out_p, out_m = complete_nlp_token(t_notes, len(t_notes), CATALOGS)
    assert (out_t, out_p, out_m) == (t_notes, len(t_notes), [])


def test_render_nlp_line_highlights_valid_invalid_and_ghost(monkeypatch):
    # Mock color_pair so we can verify green (pair 2) vs red (pair 4) headlessly
    monkeypatch.setattr(curses, "color_pair", lambda n: n * 1000)

    text = "Fix @developer ^badh"
    vals = validate_nlp_input(text, catalogs=CATALOGS)
    win = MockWindow(h=5, w=80)
    render_nlp_line(win, 1, 2, 60, text, vals, ghost_hint="arness", has_color=True)

    rendered = [(chunk, attr) for _, _, chunk, attr in win.draws]
    assert ("Fix ", curses.A_NORMAL) in rendered
    assert ("@developer", 2000 | curses.A_BOLD) in rendered
    assert ("^badh", 4000 | curses.A_BOLD) in rendered
    assert ("arness", curses.A_DIM) in rendered

    # Narrow width clips safely without raising
    narrow_win = MockWindow(h=5, w=12)
    render_nlp_line(narrow_win, 0, 0, 10, text, vals, ghost_hint="arness", has_color=False)
    total_chars = sum(len(chunk) for _, _, chunk, _ in narrow_win.draws)
    assert total_chars <= 10

    # Manual TokenValidation without spans also renders cleanly
    manual_vals = [TokenValidation(raw="@developer", kind="hat", value="developer", valid=True)]
    win2 = MockWindow(h=5, w=40)
    render_nlp_line(win2, 0, 0, 40, "Do @developer", manual_vals, has_color=True)
    assert any(chunk == "@developer" and attr == (2000 | curses.A_BOLD) for _, _, chunk, attr in win2.draws)
