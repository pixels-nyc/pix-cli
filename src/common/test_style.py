#!/usr/bin/env python3
"""Test-file style detection shared by the canonical runners.

A pytest-style file (bare `def test_*` functions, no unittest.TestCase)
executed as `python3 file.py` silently runs zero tests with exit 0 —
a false green. Both runners route such files to pytest instead.
"""

from __future__ import annotations

import re
from pathlib import Path

__all__ = ["needs_pytest", "parse_pytest_count"]

_BARE_TEST_RE = re.compile(r"^def test_", re.MULTILINE)
_SUMMARY_RE = re.compile(r"(?:(\d+) failed,\s*)?(?:(\d+) passed)?")


def needs_pytest(test_file: Path) -> bool:
    """True when the file has bare test functions but no unittest classes."""
    try:
        text = Path(test_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if "unittest.TestCase" in text or "(TestCase)" in text:
        return False
    return bool(_BARE_TEST_RE.search(text))


def parse_pytest_count(output: str) -> int:
    """Extract total test count from pytest's summary line."""
    total = 0
    for line in output.splitlines():
        if "passed" not in line and "failed" not in line:
            continue
        m = _SUMMARY_RE.search(line)
        if not m or (not m.group(1) and not m.group(2)):
            continue
        failed = int(m.group(1)) if m.group(1) else 0
        passed = int(m.group(2)) if m.group(2) else 0
        # 'failed' also matches 'X failed, Y passed'; bare 'X failed' too
        if "passed" not in line:
            m2 = re.search(r"(\d+) failed", line)
            failed = int(m2.group(1)) if m2 else 0
            passed = 0
        total = max(total, failed + passed)
    return total
