#!/usr/bin/env python3
"""remote_window — announce remote focus to the desktop window router.

The Niri workspace router groups a terminal window into `<host> @ Remote`
when it sees an `ssh: <host>` (or user@host) title marker or an
interactive ssh/mosh descendant. Non-interactive `ssh -T` plumbing —
which `remote` uses for run/query/tmux RPC — is deliberately ignored by
the router, so agent-driven `remote run bl ...` never groups the window
even though the agent's attention is on that host.

Calling `announce_remote_host(host)` before a user-directed ssh exec
emits the router-recognized `ssh: <host>` title marker, so agent and
human ssh activity groups the window the same way. Fire-and-forget:
best-effort, never raises, never writes into pipes (JSON feeds and
agent-captured output stay clean). The marker persists until the shell
or agent TUI redraws its own title — that dwell is what the router's
5s sweep samples.

Policy: announce every user-directed ssh exec (run, tmux, query,
agents-sync, group sync). Silent telemetry probes (ping, mosh viability,
host discovery) never announce — the user did not focus that host.

Kill switch: set PIXOS_NO_WINDOW_TITLE=1 to disable.
"""

import os
import sys

DISABLE_ENV = "PIXOS_NO_WINDOW_TITLE"
MAX_HOST_LEN = 64


def sanitize_host(host):
    """Terminal-safe host token, or '' when unusable."""
    if not host or not isinstance(host, str):
        return ""
    cleaned = "".join(ch for ch in host.strip() if ord(ch) >= 0x20 and ord(ch) != 0x7F)
    return cleaned[:MAX_HOST_LEN]


def marker_for(host):
    """Router-recognized title marker for host, or '' when unusable."""
    clean = sanitize_host(host)
    return f"ssh: {clean}" if clean else ""


def restore_title(marker_stream=None):
    """Restore the window title after a transient ssh marker. Never raises.

    Emits an OSC 0 reset (empty title) so the shell/tmux title stack
    takes over again instead of leaving a stale ``ssh: <host>`` marker
    behind. Marker-only remote probes (list/query/capture/send-keys)
    call this after the ssh round-trip; user-directed interactive
    sessions (attach/run/tmux exec) keep the marker so the router can
    group the window.
    """
    if os.environ.get(DISABLE_ENV):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    stream = marker_stream
    close_after = False
    if stream is None:
        stream = _stdout_terminal()
        if stream is None:
            stream = _tty_device()
            close_after = True
    if stream is None:
        return False
    try:
        stream.write("\033]0;\a")
        stream.flush()
        return True
    except Exception:
        return False
    finally:
        if close_after:
            try:
                stream.close()
            except Exception:
                pass


def _stdout_terminal():
    """sys.stdout when it is a real terminal, else None."""
    try:
        stream = sys.stdout
        if stream is not None and stream.isatty():
            return stream
    except Exception:
        pass
    return None


def _is_foreground():
    """True when our process group owns the controlling terminal."""
    try:
        return os.tcgetpgrp(0) == os.getpgrp()
    except Exception:
        try:
            fd = os.open("/dev/tty", os.O_RDONLY)
        except Exception:
            return False
        try:
            return os.tcgetpgrp(fd) == os.getpgrp()
        except Exception:
            return False
        finally:
            try:
                os.close(fd)
            except Exception:
                pass


def _tty_device():
    """Writable /dev/tty when foreground with a controlling terminal."""
    if not _is_foreground():
        return None
    try:
        return open("/dev/tty", "w")
    except Exception:
        return None


def announce_remote_host(host):
    """Set the terminal title to the `ssh: <host>` marker. Never raises.

    Uses stdout when it is a TTY, else the controlling terminal
    (/dev/tty) so agent-captured (piped) runs still reach the window.
    Returns True when the marker was emitted.
    """
    marker = marker_for(host)
    if not marker:
        return False
    if os.environ.get(DISABLE_ENV):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    stream = _stdout_terminal()
    close_after = False
    if stream is None:
        stream = _tty_device()
        close_after = True
    if stream is None:
        return False
    try:
        stream.write(f"\033]0;{marker}\a")
        stream.flush()
        return True
    except Exception:
        return False
    finally:
        if close_after:
            try:
                stream.close()
            except Exception:
                pass
