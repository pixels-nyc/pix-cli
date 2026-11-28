"""Pixie I/O: statusline transport trait and focus-free line controller.

Extracts the transport and line I/O rules previously embedded inside
agent_auto_trigger.py (WO-PIXIE-001) so any workflow (prompt trigger,
sweep hold, interview prompt, worker handoff, solve) can adopt, swap,
clear, and abandon statuslines across local and distributed surfaces.

Also provides SshPixieTransport, InboxPixieTransport, and PixieFanout
for remote fleet nodes and durable inbox fallback (WO-PIXIE-003).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple, runtime_checkable

from common import pixie


_PIXIE_FAST_BIN_CACHE: Dict[str, Any] = {"ts": 0.0, "path": None, "checked": False}
_PIXIE_FAST_BIN_TTL_SEC = 30.0


def find_pixie_fast_binary(refresh: bool = False) -> Optional[str]:
    """Locate the native Rust pixie-fast micro-binary if present (WO-PIXIE-005).

    Cached with a short TTL to avoid repeated PATH/stat scans during tight
    workflow or sweep loops.
    """
    now = time.monotonic()
    if (
        not refresh
        and _PIXIE_FAST_BIN_CACHE["checked"]
        and (now - float(_PIXIE_FAST_BIN_CACHE["ts"])) < _PIXIE_FAST_BIN_TTL_SEC
    ):
        return _PIXIE_FAST_BIN_CACHE["path"]

    import shutil

    found: Optional[str] = shutil.which("pixie-fast")
    if not found:
        for p in (
            Path.home() / ".local/bin/pixie-fast",
            Path(__file__).resolve().parent.parent.parent
            / "runtime/pixie-fast/target/release/pixie-fast",
            Path(__file__).resolve().parent.parent.parent / "bin/pixie-fast",
        ):
            if p.is_file() and os.access(p, os.X_OK):
                found = str(p)
                break
    _PIXIE_FAST_BIN_CACHE["ts"] = now
    _PIXIE_FAST_BIN_CACHE["path"] = found
    _PIXIE_FAST_BIN_CACHE["checked"] = True
    return found


@runtime_checkable
class PixieTransport(Protocol):
    """Narrow transport protocol for focus-free statusline interaction."""

    def send(
        self,
        target: str,
        keys: Any,
        enter: bool = False,
        literal: bool = True,
        allow_focus: bool = False,
        **kw: Any,
    ) -> Tuple[bool, str]:
        """Send keys focus-free to the target. Returns (ok, delivery/reason)."""
        ...

    def read_tail(
        self,
        sess: str,
        sock: str,
        conv: str = "",
        ksock: Optional[str] = None,
        pane_id: str = "",
    ) -> str:
        """Read the current composer tail text after the prompt glyph."""
        ...


class DefaultPixieTransport:
    """Default transport routing via auto drivers and agent capture seams."""

    def __init__(
        self,
        send_fn: Optional[Callable[..., Tuple[bool, str]]] = None,
        capture_fn: Optional[Callable[..., Tuple[str, bool, str]]] = None,
    ):
        self._send_fn = send_fn
        self._capture_fn = capture_fn
        self.last_leg: str = "pane"
        self.last_read_error: str = ""

    def send(
        self,
        target: str,
        keys: Any,
        enter: bool = False,
        literal: bool = True,
        allow_focus: bool = False,
        **kw: Any,
    ) -> Tuple[bool, str]:
        self.last_leg = "pane"
        if self._send_fn is not None:
            return self._send_fn(
                target, keys, enter=enter, literal=literal, allow_focus=allow_focus, **kw
            )
        try:
            import agent_auto_base as base
        except ImportError:
            try:
                from agent import agent_auto_base as base
            except ImportError:
                base = None

        lib = base._auto_lib() if base and hasattr(base, "_auto_lib") else None
        if lib is None or not hasattr(lib, "send_keys_unified"):
            return False, "auto drivers unavailable"
        try:
            res = lib.send_keys_unified(
                target, keys, enter=enter, literal=literal, allow_focus=allow_focus, **kw
            )
            leg_fn = getattr(lib, "last_send_leg", None)
            if callable(leg_fn):
                try:
                    self.last_leg = str(leg_fn() or "pane")
                except Exception:
                    pass
            return res
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"[:80]

    def read_tail(
        self,
        sess: str,
        sock: str,
        conv: str = "",
        ksock: Optional[str] = None,
        pane_id: str = "",
    ) -> str:
        self.last_read_error = ""
        if self._capture_fn is not None:
            try:
                pane_text, _is_win, cap_err = self._capture_fn(
                    sock, sess, conv, allow_default=True, kitty_socket=ksock, pane_id=pane_id
                )
            except Exception as e:
                self.last_read_error = f"{type(e).__name__}: {e}"[:80]
                return ""
        else:
            try:
                import agent_auto_capture as capture
            except ImportError:
                try:
                    from agent import agent_auto_capture as capture
                except ImportError:
                    capture = None

            if capture and hasattr(capture, "_capture_agent_text"):
                try:
                    pane_text, _is_win, cap_err = capture._capture_agent_text(
                        sock, sess, conv, allow_default=True, kitty_socket=ksock, pane_id=pane_id
                    )
                except Exception as e:
                    self.last_read_error = f"{type(e).__name__}: {e}"[:80]
                    return ""
            else:
                self.last_read_error = "capture unavailable"
                return ""

        if cap_err or not (pane_text or "").strip():
            self.last_read_error = str(cap_err or "empty pane")
            return ""

        # Composer line lookup: the composer is at the bottom of the pane, but
        # modern agent TUIs (Gemini CLI, Antigravity, Aider) often render footer
        # chrome (e.g. 'esc to cancel', token counts, key hints) and horizontal
        # dividers ('─────') below the prompt line.
        # Scan upward through the bottom lines to identify the active prompt line.
        CHROME_SUBSTRINGS = (
            "esc to cancel",
            "ctrl+c to cancel",
            "? for shortcuts",
            "ai: out of credits",
            "{ai: out of credits}",
            "usage running low",
            "usage exhausted",
        )
        try:
            non_empty = [
                line.strip() for line in (pane_text or "").splitlines() if line.strip()
            ]
            if not non_empty:
                return ""
            for cand in reversed(non_empty[-8:]):
                if all(c in "─━═-_+│┃ ┌┐└┘├┤┬┴┼" for c in cand):
                    continue
                cand_lower = cand.lower()
                if any(s in cand_lower for s in CHROME_SUBSTRINGS) and not (
                    "[pixie:" in cand or pixie.is_prompt_line(cand)
                ):
                    continue
                if pixie.is_prompt_line(cand):
                    return pixie.tail_after_glyph(cand)
                if "[pixie:" in cand:
                    # Only treat as a bare Pixie frame if no operator text is co-typed on the line;
                    # returning only the [pixie:...] group when user text is present tricks
                    # adopt()/clear() into sending Ctrl+U and wiping user input.
                    if pixie.is_pixie_only(cand):
                        return cand
                    return cand

            # Fallback to last meaningful line if no prompt glyph was found
            import agent_auto_base as base

            s1 = base._system_one_lib()
            last_fn = getattr(s1, "last_meaningful_line", None) if s1 else None
            last = last_fn(pane_text) if last_fn else non_empty[-1]
            return pixie.tail_after_glyph(last)
        except Exception:
            return ""


class SshPixieTransport:
    """Remote Pixie transport over Tailscale/SSH tmux sessions (WO-PIXIE-003).

    Implements link-budgeted choreography: on slow links (RTT > threshold),
    intermediate swaps (checking -> drafting) are skipped to preserve latency,
    settling directly to terminal hold frames.
    """

    DEFAULT_RTT_THRESHOLD_MS: float = 120.0

    def __init__(
        self,
        host: str = "",
        session: str = "",
        socket: Optional[str] = None,
        rtt_threshold_ms: float = DEFAULT_RTT_THRESHOLD_MS,
        probe_fn: Optional[Callable[[str], float]] = None,
        send_fn: Optional[Callable[..., bool]] = None,
        capture_fn: Optional[Callable[..., str]] = None,
    ):
        self.host = host
        self.session = session
        self.socket = socket
        self.rtt_threshold_ms = rtt_threshold_ms
        self._probe_fn = probe_fn
        self._send_fn = send_fn
        self._capture_fn = capture_fn
        self._rtt_cached: Optional[float] = None
        self.last_leg: str = "ssh"

    def probe_rtt(self) -> float:
        """Measure RTT in milliseconds to the remote host."""
        if self._rtt_cached is not None:
            return self._rtt_cached
        if not self.host:
            self._rtt_cached = 0.0
            return 0.0
        if self._probe_fn is not None:
            self._rtt_cached = float(self._probe_fn(self.host))
            return self._rtt_cached
        try:
            from remote import remote
            start = time.monotonic()
            cmd = remote.build_ssh_args(self.host, "true", pty=False, multiplex=True)
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
            )
            elapsed_ms = (time.monotonic() - start) * 1000.0
            self._rtt_cached = elapsed_ms if proc.returncode == 0 else 9999.0
        except Exception:
            self._rtt_cached = 9999.0
        return self._rtt_cached

    @property
    def is_slow_link(self) -> bool:
        return self.probe_rtt() > self.rtt_threshold_ms

    def _parse_target(self, target: str) -> Tuple[str, str]:
        if target.startswith("remote:"):
            body = target[len("remote:"):].strip()
            h, _, s = body.partition("/")
            return (h or self.host, s or self.session)
        return (self.host, target or self.session)

    def send(
        self,
        target: str,
        keys: Any,
        enter: bool = False,
        literal: bool = True,
        allow_focus: bool = False,
        **kw: Any,
    ) -> Tuple[bool, str]:
        self.last_leg = "ssh"
        host, sess = self._parse_target(target)
        if not host or not sess:
            return False, "missing remote host or session"

        # Slow link budget: skip intermediate DRAFTING swap
        if self.is_slow_link and str(keys) == pixie.DRAFTING:
            return True, f"remote:{host}/{sess} (skipped: slow link)"

        socket = kw.get("socket") or self.socket
        key_list = keys if isinstance(keys, list) else [str(keys)]
        if self._send_fn is not None:
            ok = self._send_fn(host, sess, key_list, socket=socket, literal=literal)
        else:
            try:
                from remote import remote
                ok = remote.send_keys_remote_tmux(
                    host, sess, key_list, socket=socket, literal=literal
                )
            except Exception as e:
                return False, f"{type(e).__name__}: {e}"[:80]

        if not ok:
            return False, f"remote send to {host}/{sess} failed"
        return True, f"remote:{host}/{sess}"

    def read_tail(
        self,
        sess: str,
        sock: str,
        conv: str = "",
        ksock: Optional[str] = None,
        pane_id: str = "",
    ) -> str:
        host, s_name = self._parse_target(sess)
        if not host or not s_name:
            return ""
        if self._capture_fn is not None:
            text = self._capture_fn(host, s_name, socket=self.socket) or ""
        else:
            try:
                from remote import remote
                text = remote.capture_remote_tmux(host, s_name, lines=30, socket=self.socket) or ""
            except Exception:
                return ""
        if not text.strip():
            return ""

        try:
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            for cand in reversed(lines[-8:]):
                if all(c in "─━═-_+│┃ ┌┐└┘├┤┬┴┼" for c in cand):
                    continue
                if ("esc to cancel" in cand or "ctrl+c to cancel" in cand) and not (
                    "[pixie:" in cand or pixie.is_prompt_line(cand)
                ):
                    continue
                if pixie.is_prompt_line(cand):
                    return pixie.tail_after_glyph(cand)
                if "[pixie:" in cand:
                    # Only treat as a bare Pixie frame if no operator text is co-typed on the line;
                    # returning only the [pixie:...] group when user text is present tricks
                    # adopt()/clear() into sending Ctrl+U and wiping user input.
                    if pixie.is_pixie_only(cand):
                        return cand
                    return cand
            from magic.cascade import last_meaningful_line

            last = last_meaningful_line(text)
        except Exception:
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            last = lines[-1] if lines else ""
        return pixie.tail_after_glyph(last)


class InboxPixieTransport:
    """Durable fallback transport that records statuslines to the system inbox (WO-PIXIE-003).

    Used when pane sends fail or remote nodes are unreachable.
    Records carry frame text, target session, timestamp, and metadata.
    """

    def __init__(
        self,
        inbox_dir: Optional[Path] = None,
        write_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ):
        self.inbox_dir = (
            inbox_dir
            if inbox_dir is not None
            else Path.home() / ".config" / "pixos" / "inbox"
        )
        self._write_fn = write_fn
        self.records: List[Dict[str, Any]] = []
        self.last_leg: str = "inbox"

    def send(
        self,
        target: str,
        keys: Any,
        enter: bool = False,
        literal: bool = True,
        allow_focus: bool = False,
        **kw: Any,
    ) -> Tuple[bool, str]:
        self.last_leg = "inbox"
        line_str = "".join(keys) if isinstance(keys, list) else str(keys)
        rec = {
            "id": f"pixie-{int(time.time()*1000)}",
            "type": "pixie_statusline",
            "target": target,
            "frame": line_str,
            "timestamp": time.time(),
            "source": "pixie_fallback",
        }
        self.records.append(rec)

        if self._write_fn is not None:
            ok = bool(self._write_fn(rec))
            return ok, "inbox" if ok else "inbox write failed"

        try:
            self.inbox_dir.mkdir(parents=True, exist_ok=True)
            rec_file = self.inbox_dir / f"{rec['id']}.json"
            rec_file.write_text(json.dumps(rec, indent=2), encoding="utf-8")
            return True, str(rec_file)
        except Exception as e:
            return False, f"inbox write error: {e}"[:80]

    def read_tail(
        self,
        sess: str,
        sock: str,
        conv: str = "",
        ksock: Optional[str] = None,
        pane_id: str = "",
    ) -> str:
        for r in reversed(self.records):
            if r.get("target") in (sess, f"tmux:{sock}/{sess}", f"remote:{sess}"):
                return str(r.get("frame", ""))

        try:
            if not self.inbox_dir.is_dir():
                return ""
            files = sorted(self.inbox_dir.glob("pixie-*.json"), reverse=True)
            for f in files[:10]:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("target") in (sess, f"tmux:{sock}/{sess}"):
                    return str(data.get("frame", ""))
        except Exception:
            return ""
        return ""


class NvimPixieTransport:
    """Focus-free transport for Neovim editors via MsgPack-RPC (WO-PIXIE-005).

    Supports:
    - Target formats: 'nvim:auto', 'nvim:/path/to/socket', 'nvim:<pid>'
    - Virtual ghost text via nvim_buf_set_extmark (dimmed inline hint)
    - Buffer text insertion via nvim_put / nvim_paste
    - Floating review cards via nvim_open_win
    - Buffer and visual selection readback
    """

    def __init__(
        self,
        socket_path: Optional[str] = None,
        client_fn: Optional[Callable[[str], Any]] = None,
    ):
        self.socket_path = socket_path
        self._client_fn = client_fn
        self.last_leg: str = "nvim"

    @staticmethod
    def find_nvim_socket(target: str = "nvim:auto") -> Optional[str]:
        """Resolve an active Neovim Unix domain socket path."""
        import glob
        import socket

        target = (target or "").strip()
        candidate = ""
        if target.startswith("nvim:"):
            candidate = target[len("nvim:"):].strip()
        elif target.startswith("/"):
            candidate = target

        if candidate and candidate != "auto":
            if os.path.exists(candidate):
                return candidate
            if candidate.isdigit():
                uid = os.getuid()
                for pat in (f"/run/user/{uid}/nvim.{candidate}.*", f"/tmp/nvim*/{candidate}/*"):
                    for p in glob.glob(pat):
                        if os.path.exists(p):
                            return p

        # Auto-discovery
        env_sock = os.environ.get("NVIM")
        if env_sock and os.path.exists(env_sock):
            return env_sock

        uid = os.getuid()
        search_paths = glob.glob(f"/run/user/{uid}/nvim.*.*") + glob.glob("/tmp/nvim*/*")
        search_paths.sort(
            key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True
        )

        for p in search_paths:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(0.08)
                s.connect(p)
                s.close()
                return p
            except Exception:
                continue
        return None

    def _get_client(self, target: str = "") -> Optional[Any]:
        sock = self.socket_path or self.find_nvim_socket(target or "nvim:auto")
        if not sock:
            return None
        if self._client_fn is not None:
            return self._client_fn(sock)
        try:
            from common.msgpack_rpc import NvimRpcClient

            c = NvimRpcClient(sock)
            if c.connect():
                return c
        except Exception:
            pass
        return None

    def send(
        self,
        target: str,
        keys: Any,
        enter: bool = False,
        literal: bool = True,
        allow_focus: bool = False,
        **kw: Any,
    ) -> Tuple[bool, str]:
        self.last_leg = "nvim"
        client = self._get_client(target)
        if not client:
            return False, f"cannot connect to Neovim socket ({target})"

        mode = kw.get("mode", "extmark")
        namespace = kw.get("namespace", "pixie")
        text = str(keys)

        try:
            buf = client.call("nvim_get_current_buf")
            if mode == "extmark":
                cursor = client.call("nvim_win_get_cursor", 0)  # [row, col], 1-based row
                row = max(0, int(cursor[0]) - 1)
                col = int(cursor[1])
                ns = client.call("nvim_create_namespace", namespace)
                client.call("nvim_buf_clear_namespace", buf, ns, 0, -1)
                opts = {
                    "virt_text": [[text, kw.get("hl_group", "Comment")]],
                    "virt_text_pos": kw.get("virt_text_pos", "eol"),
                }
                client.call("nvim_buf_set_extmark", buf, ns, row, col, opts)
                return True, f"nvim (extmark:{row+1}:{col})"

            elif mode == "insert":
                lines = (text + ("\n" if enter else "")).splitlines() or [""]
                client.call("nvim_put", lines, "c", True, True)
                return True, f"nvim (insert:{len(lines)} lines)"

            elif mode == "float":
                lines = text.splitlines() or [text]
                max_w = max(len(l) for l in lines) if lines else 20
                width = min(80, max(20, max_w + 4))
                height = min(20, max(1, len(lines)))
                scratch = client.call("nvim_create_buf", False, True)
                client.call("nvim_buf_set_lines", scratch, 0, -1, False, lines)
                cfg = {
                    "relative": "cursor",
                    "row": 1,
                    "col": 0,
                    "width": width,
                    "height": height,
                    "style": "minimal",
                    "border": kw.get("border", "rounded"),
                }
                win = client.call("nvim_open_win", scratch, False, cfg)
                return True, f"nvim (win:{win})"

            elif mode == "command":
                client.call("nvim_command", text)
                return True, "nvim (command)"

            return False, f"unsupported nvim send mode: {mode}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"[:80]
        finally:
            if hasattr(client, "close"):
                client.close()

    def read_tail(
        self,
        sess: str = "",
        sock: str = "",
        conv: str = "",
        ksock: Optional[str] = None,
        pane_id: str = "",
    ) -> str:
        client = self._get_client(sess or "nvim:auto")
        if not client:
            return ""
        try:
            buf = client.call("nvim_get_current_buf")
            cursor = client.call("nvim_win_get_cursor", 0)
            row = max(0, int(cursor[0]) - 1)
            col = int(cursor[1])
            lines = client.call("nvim_buf_get_lines", buf, row, row + 1, False)
            if not lines:
                return ""
            line = str(lines[0])
            sub = line[:col] if col <= len(line) else line
            if pixie.is_prompt_line(sub):
                return pixie.tail_after_glyph(sub)
            return sub
        except Exception:
            return ""
        finally:
            if hasattr(client, "close"):
                client.close()

    def clear(self, target: str = "nvim:auto", namespace: str = "pixie") -> bool:
        client = self._get_client(target)
        if not client:
            return False
        try:
            buf = client.call("nvim_get_current_buf")
            ns = client.call("nvim_create_namespace", namespace)
            client.call("nvim_buf_clear_namespace", buf, ns, 0, -1)
            return True
        except Exception:
            return False
        finally:
            if hasattr(client, "close"):
                client.close()


class PixieFanout:
    """Tries transports in order (e.g. pane -> inbox fallback) and reports landing leg."""

    def __init__(
        self,
        primary: PixieTransport,
        *fallbacks: PixieTransport,
        leg_names: Optional[List[str]] = None,
    ):
        self.transports: List[PixieTransport] = [primary, *fallbacks]
        if leg_names is not None:
            self.leg_names = leg_names
        else:
            names = []
            for t in self.transports:
                if isinstance(t, InboxPixieTransport):
                    names.append("inbox")
                elif isinstance(t, SshPixieTransport):
                    names.append("ssh")
                else:
                    names.append(getattr(t, "last_leg", "pane"))
            self.leg_names = names
        self.last_leg: str = self.leg_names[0] if self.leg_names else "pane"

    def send(
        self,
        target: str,
        keys: Any,
        enter: bool = False,
        literal: bool = True,
        allow_focus: bool = False,
        **kw: Any,
    ) -> Tuple[bool, str]:
        last_reason = "no transports"
        for idx, transport in enumerate(self.transports):
            leg_name = self.leg_names[idx] if idx < len(self.leg_names) else f"leg_{idx}"
            try:
                ok, dest = transport.send(
                    target, keys, enter=enter, literal=literal,
                    allow_focus=allow_focus, **kw
                )
                if ok:
                    self.last_leg = leg_name
                    return True, dest
                last_reason = dest
            except Exception as e:
                last_reason = f"{type(e).__name__}: {e}"[:80]
        return False, last_reason

    def read_tail(
        self,
        sess: str,
        sock: str,
        conv: str = "",
        ksock: Optional[str] = None,
        pane_id: str = "",
    ) -> str:
        for transport in self.transports:
            try:
                tail = transport.read_tail(sess, sock, conv=conv, ksock=ksock, pane_id=pane_id)
                if tail:
                    return tail
            except Exception:
                continue
        return ""


class PixieLine:
    """Manages focus-free statusline lifecycle for an agent session."""

    def __init__(
        self,
        transport: Optional[PixieTransport] = None,
        sess: str = "",
        sock: str = "",
        conv: str = "",
        window_id: Any = None,
        ksock: Optional[str] = None,
        pane_id: str = "",
    ):
        self.transport: PixieTransport = (
            transport if transport is not None else DefaultPixieTransport()
        )
        self.sess = sess
        self.sock = sock
        self.conv = conv
        self.window_id = window_id
        self.ksock = ksock
        self.pane_id = pane_id

    @staticmethod
    def target_for(
        sess: str,
        sock: str,
        conv: str = "",
        window_id: Any = None,
        ksock: Optional[str] = None,
        pane_id: str = "",
    ) -> Optional[str]:
        """Focus-free send target for immediate statuslines.

        Returns unified target (tmux / kitty:id / agent:conv / remote:host/sess),
        or None when no focus-free path exists (bare window: targets, empty targets).
        When pane_id is present, pins directly to the tmux pane (%id) to guarantee
        keystrokes never spray across other panes in the same session.
        """
        try:
            if (sess or "").startswith("remote:"):
                return sess
            if (sess or "").startswith("kitty:"):
                return sess
            if sock == "window":
                if (conv or "").strip():
                    return f"agent:{conv.strip()}"
                return None
            sess_clean = (sess or "").strip()
            pane_clean = (pane_id or "").strip()
            if not sess_clean and not pane_clean:
                return None
            if pane_clean:
                return f"tmux:{sock}/{pane_clean}"
            # Slash grammar (tmux:<sock>/<sess>):
            return f"tmux:{sock}/{sess_clean}"
        except Exception:
            return None

    @property
    def target(self) -> Optional[str]:
        return self.target_for(
            self.sess, self.sock, self.conv, self.window_id, self.ksock, self.pane_id
        )

    def read_tail(self) -> str:
        """Current composer tail after prompt glyph ("" when unreadable or empty)."""
        return self.transport.read_tail(
            self.sess, self.sock, self.conv, self.ksock, self.pane_id
        )

    def type_statusline(self, line: str = pixie.DRAFTING) -> Dict[str, Any]:
        """Type one Pixie statusline (no submit). Focus-free, never raises."""
        # Statuslines must stay single-line so literal=True never injects a newline (Enter).
        line = " ".join((line or "").splitlines()).strip() or pixie.DRAFTING
        target = self.target
        leg = getattr(self.transport, "last_leg", "pane")
        if not target:
            return {
                "typed": False,
                "line": line,
                "reason": "no focus-free target",
                "leg": leg,
            }
        kw: Dict[str, Any] = {}
        if self.ksock and (self.sess or "").startswith("kitty:"):
            kw["socket_override"] = self.ksock
        try:
            ok, dest = self.transport.send(
                target, line, enter=False, literal=True, allow_focus=False, **kw
            )
        except Exception as e:
            return {
                "typed": False,
                "line": line,
                "reason": f"{type(e).__name__}: {e}"[:80],
                "leg": getattr(self.transport, "last_leg", leg),
            }
        if not ok:
            return {
                "typed": False,
                "line": line,
                "reason": dest or "send failed",
                "leg": getattr(self.transport, "last_leg", leg),
            }
        return {
            "typed": True,
            "line": line,
            "delivery": dest or "",
            "leg": getattr(self.transport, "last_leg", leg),
        }

    def clear(self) -> bool:
        """One focus-free Ctrl+U (no submit). Never raises."""
        target = self.target
        if not target:
            return False
        kw: Dict[str, Any] = {}
        if self.ksock and (self.sess or "").startswith("kitty:"):
            kw["socket_override"] = self.ksock
        try:
            ok, _dest = self.transport.send(
                target, ["C-u"], enter=False, literal=False, allow_focus=False, **kw
            )
            return bool(ok)
        except Exception:
            return False

    def adopt(self, line: str = "") -> Dict[str, Any]:
        """Adopt an existing Pixie line or type a fresh one. Never raises."""
        line = " ".join((line or "").splitlines()).strip() or pixie.CHECKING
        try:
            current = self.read_tail()
        except Exception:
            current = ""
        read_err = str(getattr(self.transport, "last_read_error", "") or "").strip()
        if read_err and not current:
            return {
                "typed": False,
                "line": line,
                "mode": "skipped",
                "reason": f"composer unreadable ({read_err[:40]})",
                "leg": getattr(self.transport, "last_leg", "pane"),
            }

        verdict = pixie.adopt(current, line)
        action = verdict.get("action")
        leg = getattr(self.transport, "last_leg", "pane")

        if action == "adopted":
            return {
                "typed": True,
                "line": verdict.get("line") or "",
                "mode": "adopted",
                "leg": leg,
            }
        if action == "skipped":
            return {
                "typed": False,
                "line": line,
                "mode": "skipped",
                "reason": verdict.get("reason") or "composer holds operator text",
                "leg": leg,
            }
        if action == "collapse":
            if not self.clear():
                return {
                    "typed": False,
                    "line": line,
                    "mode": "skipped",
                    "reason": "collapse clear failed",
                    "leg": leg,
                }
            mode = "collapsed"
        else:
            mode = "typed"

        res = self.type_statusline(line)
        res["mode"] = mode if res.get("typed") else "skipped"
        if not res.get("typed"):
            res.setdefault("reason", "send failed")
            return res

        # Post-type verify-and-collapse heal
        try:
            current = (self.read_tail() or "").strip()
        except Exception:
            return res
        if current == line.strip() or not current:
            return res
        if not pixie.is_pixie_only(current):
            return res
        if self.clear():
            healed = self.type_statusline(line)
            if healed.get("typed"):
                res["mode"] = mode + "+healed"
        return res

    def settle(self, line: str = "") -> Dict[str, Any]:
        """Settle into a terminal hold or completion frame via adopt."""
        return self.adopt(line)

    def swap(self, from_line: str, to_line: str) -> Dict[str, Any]:
        """Swap one Pixie frame for another (Ctrl+U + type). Never raises."""
        want = (from_line or "").strip()
        dest = (to_line or "").strip()
        leg = getattr(self.transport, "last_leg", "pane")
        if not want or not dest:
            return {"swapped": False, "line": want or dest, "reason": "empty frame", "leg": leg}
        try:
            current = (self.read_tail() or "").strip()
        except Exception:
            return {"swapped": False, "line": want, "reason": "composer unreadable", "leg": leg}

        abort = pixie.swap_guard(current, want)
        if abort:
            return {"swapped": False, "line": want, "reason": abort, "leg": leg}
        if not self.clear():
            return {"swapped": False, "line": want, "reason": "clear failed", "leg": leg}

        res = self.type_statusline(dest)
        if not res.get("typed"):
            return {
                "swapped": False,
                "line": "",
                "reason": res.get("reason") or "send failed",
                "leg": leg,
            }
        return {
            "swapped": True,
            "line": dest,
            "delivery": res.get("delivery") or "",
            "leg": getattr(self.transport, "last_leg", leg),
        }

    def abandon(self, line: str = "") -> bool:
        """Clear our line on a non-send exit. Best-effort, never raises."""
        want = (line or "").strip()
        if not want:
            return True
        try:
            current = (self.read_tail() or "").strip()
        except Exception:
            return False

        abort = pixie.swap_guard(current, want)
        if abort:
            # Operator draft or line already gone: composer is clear of our line
            return True
        return self.clear()


def make_line(
    sess: str = "main",
    sock: str = "agy",
    ksock: Optional[str] = None,
    wid: str = "",
    pid: str = "",
) -> PixieLine:
    """Convenience factory creating a PixieLine for the resolved target."""
    transport = DefaultPixieTransport()
    target_val = f"{sock}:{sess}" if sock else sess
    return PixieLine(
        transport=transport,
        sess=sess,
        sock=sock,
        conv="",
        target=target_val,
        ksock=ksock,
        pane_id=pid,
    )
