#!/usr/bin/env python3
"""
PiX OS modular graphical preview backends for trix.

One capture interface, several mutually-fallbacking implementations:

- ``grim``      — ``grim -o <output> <png>`` under the head's
  WAYLAND_DISPLAY (host outputs + nori slot headless-N outputs,
  local or over SSH). Preferred: per-output, compositor-agnostic.
- ``niri-shot`` — ``niri msg action screenshot-screen --path <png>``
  against the head's IPC socket (whole head, incl. floating +
  layer-shell). Fallback when grim is missing.
- ``atop-shot`` — atop supervised/attached surface capture
  (``atop shot <name>``), local or ``--host``. The headless-test
  path for slots without a live grim target.
- ``wayvnc``    — reserved: single-frame grab over an existing
  managed VNC endpoint. Not implemented; listed so trix can name
  the gap honestly instead of silently showing nothing.

Capture is content-only (PNG bytes + provenance). Rendering those
bytes into the TUI (kitty graphics / sixel / chafa / ascii) lives
in ``magic.pixel_preview`` and negotiates with $TERM at paint time.

Every entry point degrades instead of raising: a missing grim, a
frozen slot, or an unreachable node yields
``{"ok": False, "error": ...}`` and trix keeps its text card.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

CLI_SRC = Path(__file__).resolve().parent.parent
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

THUMBS_DIR = Path(os.path.expanduser("~/.cache/nori-thumbs"))
BACKENDS = ("grim", "niri-shot", "atop-shot", "wayvnc")

RunFn = Callable[..., Any]


def _thumb_path(prefix: str, key: str) -> Path:
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in key)[:80]
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    return THUMBS_DIR / f"{prefix}_{safe}_{int(time.time())}.png"


def available_backends() -> Dict[str, bool]:
    """Probe which capture backends exist on this machine."""
    return {
        "grim": shutil.which("grim") is not None,
        "niri-shot": shutil.which("niri") is not None,
        "atop-shot": _atop_bin() is not None,
        "wayvnc": False,  # reserved, see module docstring
    }


def _atop_bin() -> Optional[str]:
    try:
        repo = CLI_SRC.parent
        cand = repo / "runtime" / "atop" / "atop"
        if cand.exists():
            return str(cand)
    except Exception:
        pass
    return shutil.which("atop")


def _run(cmd: List[str], run: Optional[RunFn], timeout: float,
         **kwargs: Any) -> Any:
    runner = run or subprocess.run
    return runner(cmd, capture_output=True, timeout=timeout, **kwargs)


# ---------------------------------------------------------------------------
# grim backend (preferred)
# ---------------------------------------------------------------------------


def capture_grim(output: str = "", display: str = "",
                 node: str = "local", out: Optional[str] = None,
                 run: Optional[RunFn] = None,
                 timeout: float = 10.0) -> Dict[str, Any]:
    """Capture one output via grim, locally or over SSH.

    ``output`` is the compositor output name (``eDP-1``,
    ``headless-1``); empty captures the whole layout. ``display``
    scopes WAYLAND_DISPLAY. Remote nodes pipe remote grim bytes
    home over one SSH round-trip.
    """
    dest = Path(out) if out else _thumb_path("grim", f"{node}_{output or 'all'}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if node in ("local", "", None):
        if shutil.which("grim") is None and run is None:
            return {"ok": False, "backend": "grim", "error": "grim not installed"}
        env = dict(os.environ)
        if display:
            env["WAYLAND_DISPLAY"] = display
        cmd = ["grim"]
        if output:
            cmd += ["-o", output]
        cmd.append(str(dest))
        try:
            res = _run(cmd, run, timeout, env=env)
        except Exception as e:
            return {"ok": False, "backend": "grim", "error": str(e)[:200]}
        if getattr(res, "returncode", 1) != 0:
            err = (getattr(res, "stderr", b"") or b"")
            err = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)
            return {"ok": False, "backend": "grim", "error": err.strip()[:200] or "grim failed"}
        return {"ok": True, "backend": "grim", "path": str(dest),
                "output": output, "display": display, "node": node}
    # Remote: grim on the node, bytes piped home (no remote file kept).
    remote_tmp = f"/tmp/trix_grim_{os.getpid()}_{int(time.time())}.png"
    disp_prefix = f"WAYLAND_DISPLAY={display} " if display else ""
    out_flag = f"-o {output} " if output else ""
    ssh_cmd = (f"{disp_prefix}grim {out_flag}{remote_tmp} && cat {remote_tmp}; "
               f"rm -f {remote_tmp}")
    try:
        from remote.remote import build_ssh_args
    except ImportError:
        return {"ok": False, "backend": "grim", "error": "remote toolkit unavailable"}
    argv = build_ssh_args(node, ssh_cmd, pty=False, multiplex=True)
    try:
        runner = run or subprocess.run
        res = runner(argv, capture_output=True, timeout=timeout + 10)
    except Exception as e:
        return {"ok": False, "backend": "grim", "error": f"ssh failed: {e}"[:200]}
    data = getattr(res, "stdout", b"") or b""
    if getattr(res, "returncode", 1) != 0 or len(data) < 100:
        err = (getattr(res, "stderr", b"") or b"")
        err = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)
        return {"ok": False, "backend": "grim",
                "error": (err.strip()[:200] or "remote grim produced no bytes")}
    try:
        dest.write_bytes(data if isinstance(data, bytes) else data.encode())
    except Exception as e:
        return {"ok": False, "backend": "grim", "error": str(e)[:200]}
    return {"ok": True, "backend": "grim", "path": str(dest),
            "output": output, "display": display, "node": node}


# ---------------------------------------------------------------------------
# niri-shot backend (IPC fallback)
# ---------------------------------------------------------------------------


def capture_niri_shot(ipc_socket: str, node: str = "local",
                      out: Optional[str] = None,
                      run: Optional[RunFn] = None,
                      timeout: float = 20.0) -> Dict[str, Any]:
    """Whole-head capture via ``niri msg action screenshot-screen``."""
    if not ipc_socket:
        return {"ok": False, "backend": "niri-shot", "error": "no IPC socket"}
    dest = Path(out) if out else _thumb_path("niri", f"{node}_{Path(ipc_socket).name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if node in ("local", "", None):
        if shutil.which("niri") is None and run is None:
            return {"ok": False, "backend": "niri-shot", "error": "niri not installed"}
        env = dict(os.environ, NIRI_SOCKET=ipc_socket)
        try:
            res = _run(["niri", "msg", "action", "screenshot-screen",
                        "--path", str(dest)], run, timeout, env=env, text=True)
        except Exception as e:
            return {"ok": False, "backend": "niri-shot", "error": str(e)[:200]}
        if getattr(res, "returncode", 1) != 0:
            err = str(getattr(res, "stderr", "") or "").strip()[:200]
            return {"ok": False, "backend": "niri-shot", "error": err or "niri shot failed"}
        if not dest.exists() or dest.stat().st_size == 0:
            return {"ok": False, "backend": "niri-shot",
                    "error": "niri reported ok but no file appeared"}
        return {"ok": True, "backend": "niri-shot", "path": str(dest), "node": node}
    try:
        from remote.remote import build_ssh_args
    except ImportError:
        return {"ok": False, "backend": "niri-shot", "error": "remote toolkit unavailable"}
    remote_tmp = f"/tmp/trix_shot_{os.getpid()}_{int(time.time())}.png"
    ssh_cmd = (f"NIRI_SOCKET={ipc_socket} niri msg action screenshot-screen "
               f"--path {remote_tmp} >/dev/null 2>&1 && cat {remote_tmp}; "
               f"rm -f {remote_tmp}")
    argv = build_ssh_args(node, ssh_cmd, pty=False, multiplex=True)
    try:
        runner = run or subprocess.run
        res = runner(argv, capture_output=True, timeout=timeout + 10)
    except Exception as e:
        return {"ok": False, "backend": "niri-shot", "error": f"ssh failed: {e}"[:200]}
    data = getattr(res, "stdout", b"") or b""
    if getattr(res, "returncode", 1) != 0 or len(data) < 100:
        return {"ok": False, "backend": "niri-shot",
                "error": "remote niri shot produced no bytes"}
    try:
        dest.write_bytes(data if isinstance(data, bytes) else data.encode())
    except Exception as e:
        return {"ok": False, "backend": "niri-shot", "error": str(e)[:200]}
    return {"ok": True, "backend": "niri-shot", "path": str(dest), "node": node}


# ---------------------------------------------------------------------------
# atop-shot backend (test surfaces)
# ---------------------------------------------------------------------------


def capture_atop_shot(surface: str, node: str = "local",
                      out: Optional[str] = None,
                      run: Optional[RunFn] = None,
                      timeout: float = 30.0) -> Dict[str, Any]:
    """Capture an atop supervised/attached surface (``atop shot``)."""
    atop = _atop_bin()
    if atop is None and run is None:
        return {"ok": False, "backend": "atop-shot", "error": "atop not found"}
    dest = Path(out) if out else _thumb_path("atop", f"{node}_{surface}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [atop or "atop"]
    if node not in ("local", "", None):
        cmd += ["--host", node]
    cmd += ["shot", surface, "--out", str(dest), "--force"]
    try:
        res = _run(cmd, run, timeout, text=True)
    except Exception as e:
        return {"ok": False, "backend": "atop-shot", "error": str(e)[:200]}
    if getattr(res, "returncode", 1) != 0:
        err = str(getattr(res, "stderr", "") or "").strip()[:200]
        return {"ok": False, "backend": "atop-shot", "error": err or "atop shot failed"}
    if not dest.exists() or dest.stat().st_size == 0:
        return {"ok": False, "backend": "atop-shot", "error": "atop shot produced no file"}
    return {"ok": True, "backend": "atop-shot", "path": str(dest),
            "surface": surface, "node": node}


# ---------------------------------------------------------------------------
# orchestrated capture with fallback ladder
# ---------------------------------------------------------------------------


def capture_head(node: str = "local", head: int = 0, display: str = "",
                 ipc_socket: str = "", output: str = "",
                 backends: Optional[List[str]] = None,
                 out: Optional[str] = None,
                 run: Optional[RunFn] = None) -> Dict[str, Any]:
    """Capture a compositor head, trying backends in order.

    Default ladder: grim -> niri-shot. Returns the first success, or
    the last failure with ``tried: [...]`` provenance. ``output``
    defaults per head (headless-1 for slots, "" for the host layout).
    """
    ladder = list(backends) if backends else ["grim", "niri-shot"]
    tried: List[str] = []
    last: Dict[str, Any] = {"ok": False, "error": "no backends"}
    out_name = output or ("headless-1" if head > 0 else "")
    for backend in ladder:
        tried.append(backend)
        if backend == "grim":
            last = capture_grim(output=out_name, display=display, node=node,
                                out=out, run=run)
        elif backend == "niri-shot":
            last = capture_niri_shot(ipc_socket, node=node, out=out, run=run)
        elif backend == "atop-shot":
            last = {"ok": False, "backend": "atop-shot",
                    "error": "atop-shot needs a surface name, not a head"}
        elif backend == "wayvnc":
            last = {"ok": False, "backend": "wayvnc",
                    "error": "wayvnc single-frame grab not implemented yet"}
        else:
            last = {"ok": False, "backend": backend, "error": "unknown backend"}
        if last.get("ok"):
            last["tried"] = tried
            return last
    last["tried"] = tried
    return last


def capture_surface(surface: str, node: str = "local",
                    out: Optional[str] = None,
                    run: Optional[RunFn] = None) -> Dict[str, Any]:
    """Capture an atop surface (single backend, honest errors)."""
    res = capture_atop_shot(surface, node=node, out=out, run=run)
    res.setdefault("tried", ["atop-shot"])
    return res


def capture_desktop(node: str = "local", display: str = "",
                    ipc_socket: str = "",
                    out: Optional[str] = None,
                    run: Optional[RunFn] = None) -> Dict[str, Any]:
    """Full-desktop capture: whole host layout (no per-output crop)."""
    return capture_head(node=node, head=0, display=display,
                        ipc_socket=ipc_socket, output="", out=out, run=run)
