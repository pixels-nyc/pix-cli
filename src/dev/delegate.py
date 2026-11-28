#!/usr/bin/env python3
"""Subprocess delegation from `dev` to sibling PiX OS CLIs.

Every engine call goes through `run_cli` so tests can stub one seam and
every failure carries which CLI was invoked and why. Timeouts are bounded;
a timed-out engine is reported as a failed step, never a hang.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

BIN_DIR = Path(__file__).resolve().parent.parent.parent / "bin"

DEFAULT_TIMEOUT = 120

__all__ = [
    "BIN_DIR",
    "DEFAULT_TIMEOUT",
    "EngineResult",
    "run_cli",
    "build_argv",
]


@dataclass
class EngineResult:
    """Outcome of one delegated engine invocation."""

    cli: str
    argv: List[str] = field(default_factory=list)
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    @property
    def detail(self) -> str:
        """One-line human summary for step reports."""
        if self.timed_out:
            return f"{self.cli} timed out"
        tail = (self.stderr or self.stdout or "").strip().splitlines()
        last = tail[-1].strip() if tail else ""
        if self.ok:
            return last or f"{self.cli} ok"
        return last or f"{self.cli} failed (rc={self.returncode})"


def build_argv(cli: str, args: Sequence[str]) -> List[str]:
    """Resolve a sibling CLI to an executable argv (PATH fallback)."""
    direct = BIN_DIR / cli
    if direct.is_file():
        return [str(direct), *args]
    return [cli, *args]


def run_cli(
    cli: str,
    args: Sequence[str],
    timeout: int = DEFAULT_TIMEOUT,
    env: Optional[Dict[str, str]] = None,
) -> EngineResult:
    """Run a sibling CLI, capturing output. Never raises on engine failure."""
    argv = build_argv(cli, args)
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=max(1, int(timeout)),
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
        return EngineResult(
            cli=cli, argv=argv, returncode=124,
            stdout=out, stderr=err, timed_out=True,
        )
    except FileNotFoundError:
        return EngineResult(
            cli=cli, argv=argv, returncode=127,
            stderr=f"CLI not found: {cli}",
        )
    except OSError as e:
        return EngineResult(
            cli=cli, argv=argv, returncode=1, stderr=str(e),
        )
    return EngineResult(
        cli=cli, argv=argv, returncode=proc.returncode,
        stdout=proc.stdout or "", stderr=proc.stderr or "",
    )
