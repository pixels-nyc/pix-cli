#!/usr/bin/env python3
"""Zero-dependency non-blocking keypress reader for ANSI shell TUIs.

Shared by the dock/sidebar/topbar/pocket terminal monitors so a single
key press (no Enter) dispatches to existing CLI verbs. Falls back to
"no input" when stdin is not a TTY, keeping the monitors usable under
pipes and in tests.
"""

import contextlib
import io
import select
import sys

try:
    import termios
    import tty
    _HAVE_TERMIOS = True
except ImportError:  # pragma: no cover - non-POSIX platforms
    _HAVE_TERMIOS = False

# Named keys returned for escape sequences.
UP = "UP"
DOWN = "DOWN"
RIGHT = "RIGHT"
LEFT = "LEFT"

_ESCAPE_SEQUENCES = {
    "[A": UP,
    "[B": DOWN,
    "[C": RIGHT,
    "[D": LEFT,
}


def read_key(timeout=1.0):
    """Wait up to ``timeout`` seconds for one keypress; return key or None.

    Returns a single character for plain keys, a named constant (UP/DOWN/
    LEFT/RIGHT) for arrow keys, or None on timeout / non-TTY stdin.
    Restores terminal settings before returning.
    """
    try:
        stdin = sys.stdin
        if not stdin.isatty():
            return None
        ready, _, _ = select.select([stdin], [], [], timeout)
        if not ready:
            return None
        if not _HAVE_TERMIOS:
            try:
                return stdin.read(1) or None
            except Exception:
                return None
        fd = stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = stdin.read(1)
            if ch == "\x1b":
                # Best-effort escape-sequence read; plain ESC on failure.
                seq = ""
                try:
                    ready2, _, _ = select.select([stdin], [], [], 0.05)
                    if ready2:
                        seq = stdin.read(2)
                except Exception:
                    seq = ""
                return _ESCAPE_SEQUENCES.get(seq, "\x1b")
            return ch or None
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            except Exception:
                pass
    except Exception:
        return None
    return None


def run_quiet(func, *args, **kwargs):
    """Run a CLI cmd_* function with stdout/stderr suppressed.

    Key handlers dispatch to the same functions as the CLI parser; those
    print human output, which would corrupt the TUI frame. The handler
    surfaces its own one-line status message instead. Returns the
    function's return value.
    """
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        return func(*args, **kwargs)
