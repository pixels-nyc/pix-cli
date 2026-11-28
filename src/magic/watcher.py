#!/usr/bin/env python3
"""Autonomous Gate Watcher Daemon for PiX OS Magic.

Continuously monitors pending approval gates across agent sessions, extracts
unified context, evaluates fast 2nd opinions via OpenRouter/System One, enforces
input arbitration, and auto-resolves approved gates when safe.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from .supervisor import supervise_gate, log_transcript_audit
    from .context_extractor import capture_gate_buffer, compact_transcript_state
except ImportError:
    from supervisor import supervise_gate, log_transcript_audit
    from context_extractor import capture_gate_buffer, compact_transcript_state

SERVICE_NAME = "pixos-magic-watcher.service"
USER_SYSTEMD_DIR = Path.home() / ".config" / "systemd" / "user"
PROMPT_PATTERNS = [
    r"\[y/n\]",
    r"\(y/n\)",
    r"\[yes/no\]",
    r"do you want to continue\?",
    r"proceed\?",
    r"are you sure\?",
    r"confirm execution\?",
    r"allow command\?",
    r"\d+ messages? waiting",
    r"allow for this session",
    r"block for this session",
]


def is_service_active() -> Tuple[bool, str]:
    """Check if the systemd user service is running."""
    if not shutil.which("systemctl"):
        return False, "systemctl not available"
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=2.0
        )
        state = res.stdout.strip()
        return (state == "active"), state
    except Exception as e:
        return False, str(e)


def control_service(action: str) -> Tuple[bool, str]:
    """Start, stop, restart, or enable the systemd service."""
    if not shutil.which("systemctl"):
        return False, "systemctl not available"

    # Ensure service file exists
    USER_SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    svc_file = USER_SYSTEMD_DIR / SERVICE_NAME
    if not svc_file.exists():
        magic_bin = shutil.which("magic") or str(Path(__file__).parent / "magic.py")
        unit_content = f"""[Unit]
Description=PiX OS Magic Autonomous Gate Watcher Daemon
After=network.target

[Service]
Slice=pixos-daemons.slice
Type=simple
ExecStart={sys.executable} {magic_bin} watch --auto
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""
        try:
            with open(svc_file, "w", encoding="utf-8") as f:
                f.write(unit_content)
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=3.0)
        except Exception as e:
            return False, f"Failed to create service file: {e}"

    try:
        subprocess.run(["systemctl", "--user", action, SERVICE_NAME], check=True, timeout=5.0)
        active, state = is_service_active()
        return True, f"Service {action} completed (state: {state})"
    except subprocess.CalledProcessError as e:
        return False, f"systemctl error: {e}"


def _auto_tmux_lib():
    """auto tmux driver module or None (a tick must never crash)."""
    try:
        from auto.drivers import tmux as tmux_mod
        return tmux_mod
    except ImportError:
        pass
    try:
        from src.auto.drivers import tmux as tmux_mod
        return tmux_mod
    except ImportError:
        return None


def _auto_kitty_lib():
    """auto kitty driver module or None."""
    try:
        from auto.drivers import kitty as kitty_mod
        return kitty_mod
    except ImportError:
        pass
    try:
        from src.auto.drivers import kitty as kitty_mod
        return kitty_mod
    except ImportError:
        return None


def iter_tmux_surfaces():
    """Yield (socket, session) across every live tmux server.

    Agent sockets enumerate via the auto driver; the default server
    (bare `tmux`, reported with socket "") keeps the legacy direct path
    so scratch sessions outside the agent sockets stay visible.
    """
    seen = set()
    lib = _auto_tmux_lib()
    if lib is not None:
        try:
            sockets = [s for s in (lib.list_sockets() or []) if s]
        except Exception:
            sockets = []
        for sock in sockets:
            try:
                entries = lib.list_sessions(sock) or []
            except Exception:
                continue
            for entry in entries:
                sess = (entry.get("session", "")
                        if isinstance(entry, dict) else "")
                sess = (sess or "").strip()
                if not sess:
                    continue
                sock_key = "" if sock == "default" else sock
                if (sock_key, sess) not in seen:
                    seen.add((sock_key, sess))
                    yield sock, sess
    if shutil.which("tmux"):
        try:
            res = subprocess.run(
                ["tmux", "list-sessions", "-F", "#{session_name}"],
                capture_output=True,
                text=True,
                timeout=2.0
            )
        except Exception:
            res = None
        if res is not None and res.returncode == 0:
            for line in (res.stdout or "").splitlines():
                sess = line.strip()
                if sess and ("", sess) not in seen and ("default", sess) not in seen:
                    seen.add(("", sess))
                    yield "", sess


def iter_kitty_surfaces():
    """Yield (rc_socket, window_id, title) for kitty windows running agents.

    Window ids repeat per kitty instance, so the RC socket travels with
    the id; without it a send or capture can land in the wrong window.
    """
    lib = _auto_kitty_lib()
    if lib is None:
        return
    try:
        windows = lib.list_kitty_windows() or []
    except Exception:
        return
    for win in windows:
        if not isinstance(win, dict):
            continue
        wid = win.get("id")
        sock = win.get("socket", "") or ""
        if wid is None or not sock:
            continue
        yield sock, wid, str(win.get("title", "") or "")


def scan_unnotified_terminal_gates(storage, pending_gates: Optional[List[Any]] = None) -> List[int]:
    """
    Scans every live surface — all tmux sockets plus agent kitty
    windows — for interactive confirmation prompts that haven't yet
    been logged as a gate notification, and registers them. Gates
    deduplicate per surface (`sock/session`, `kitty:<id>`), so
    same-named sessions on sibling sockets no longer alias each other.
    """
    candidates = []  # (kind, sock, sess, surface)
    for sock, sess in iter_tmux_surfaces():
        surface = f"{sock}/{sess}" if sock else sess
        candidates.append(("tmux", sock, sess, surface))
    for sock, wid, _title in iter_kitty_surfaces():
        base = os.path.basename(str(sock).rstrip("/")) or "kitty"
        candidates.append(("kitty", sock, f"kitty:{wid}", f"{base}/kitty:{wid}"))
    if not candidates:
        return []

    # Pending identity: exact surface for new gates; legacy rows (no
    # surface hint) suppress by bare session name until they close.
    pending_exact, pending_bare = set(), set()
    try:
        gates = pending_gates if pending_gates is not None else storage.get_pending_gates()
        for gate in gates:
            surf = (gate.hints or {}).get("surface", "") or ""
            if surf:
                pending_exact.add(surf)
            elif gate.session_name:
                pending_bare.add(gate.session_name)
    except Exception:
        pass

    new_gate_ids = []
    for kind, sock, sess, surface in candidates:
        if surface in pending_exact:
            continue
        if kind == "tmux" and sess in pending_bare:
            continue
        ref = sess if kind == "kitty" else (f"{sock}/{sess}" if sock else f"default/{sess}")
        try:
            is_alive, buffer = capture_gate_buffer(
                ref, tail_lines=15, socket_hint=sock or None)
        except Exception:
            continue
        if not is_alive or not buffer:
            continue

        buffer_lower = buffer.lower()
        live_lines = [l for l in buffer.splitlines() if l.strip()]
        # Live-prompt guard: the marker must sit in the last 3
        # non-empty lines. Matching anywhere in 15 lines of scrollback
        # mints gates from stale text (docs, transcripts, status
        # chrome) and the auto watcher then types 'y' into busy
        # sessions — re-minting every tick because the stale text
        # never leaves. Inbox menus keep the wider window (multi-line
        # option lists).
        live_window = "\n".join(live_lines[-3:]).lower()
        matched_prompt = None
        for pat in PROMPT_PATTERNS:
            inbox_pat = pat in (r"\d+ messages? waiting",
                                r"allow for this session",
                                r"block for this session")
            haystack = buffer_lower if inbox_pat else live_window
            m = re.search(pat, haystack)
            if m:
                matched_prompt = m.group(0)
                break

        if matched_prompt:
            # Muse peer-message inbox gates navigate an option menu with
            # arrow keys, not y/n: register with menu key sequences so
            # notify resolution drives the right keys. Supervisor never
            # auto-injects these (single-injector policy: auto sweep owns
            # the Down+Enter send).
            is_inbox = (
                "allow for this session" in buffer_lower
                or "message waiting" in buffer_lower
            )
            lines = [l.strip() for l in buffer.splitlines() if l.strip()]
            if is_inbox:
                sender_m = re.search(r"message from (\S+)", buffer, re.IGNORECASE)
                waiting_m = re.search(r"(\d+ messages? waiting)", buffer, re.IGNORECASE)
                sender = sender_m.group(1) if sender_m else "unknown"
                waiting = f" ({waiting_m.group(1)})" if waiting_m else ""
                summary_text = f"Inbox message from {sender}{waiting}"
            else:
                # Extract last line as summary
                summary_text = lines[-1] if lines else f"Confirmation required in {sess}"

            compacted_json = ""
            try:
                compacted = compact_transcript_state(
                    sess,
                    gate_info={"summary": summary_text, "command": summary_text, "prompt": matched_prompt},
                    socket_hint=sock or None
                )
                compacted_json = json.dumps(compacted)
            except Exception:
                pass

            from notify.models import Notification, NotificationStatus, Urgency
            # Identity: `surface` pins the exact pane (`sock/session`,
            # `kitty:<id>`, bare legacy); `pixos-session` stays the bare
            # tmux name (or kitty ref) so arbitration modes, focus
            # checks, and transcript lookups keep their exact-string
            # semantics. `tmux_socket` routes injection past same-named
            # sessions on sibling sockets.
            base_hints = {
                "command": summary_text,
                "session": sess,
                "pixos-session": sess,
                "surface": surface,
                "detected_by": "magic_watch",
            }
            if kind == "tmux" and sock:
                base_hints["tmux_socket"] = sock
            if kind == "kitty":
                base_hints["kitty_socket"] = sock
            if is_inbox:
                hints = dict(base_hints)
                hints.update({
                    "gate_kind": "muse_inbox",
                    "pixos-key-approve": ["Down", "Enter"],
                    "pixos-key-deny": ["Enter"],
                })
                actions = [
                    {"id": "approve", "label": "Allow (Down+Enter)"},
                    {"id": "deny", "label": "Reject (Enter)"},
                ]
                tags = ["gate", "muse-inbox", sess]
                app_name = "muse-inbox"
            else:
                hints = base_hints
                actions = [
                    {"id": "approve", "label": "Approve [y]"},
                    {"id": "deny", "label": "Deny [n]"},
                ]
                tags = [surface] if surface != sess else []
                app_name = "pixos-agent"
            if compacted_json:
                hints["compacted_state"] = compacted_json

            notif = Notification(
                summary=summary_text[:80],
                body=buffer[-300:],
                app_name=app_name,
                urgency=Urgency.CRITICAL.value,
                status=NotificationStatus.GATE_PENDING.value,
                hints=hints,
                actions=actions,
                tags=tags,
            )
            gid = storage.save_notification(notif)
            new_gate_ids.append(gid)

    return new_gate_ids


def _focus_lib():
    """focus FocusManager module or None (a tick must never crash)."""
    try:
        from focus import focus_manager as focus_mod
        return focus_mod
    except ImportError:
        pass
    try:
        from src.focus import focus_manager as focus_mod
        return focus_mod
    except ImportError:
        return None


def follow_new_gates(storage, gate_ids: List[int],
                     verbose: bool = True) -> List[Dict[str, Any]]:
    """Auto-follow freshly registered gates when their head is armed.

    Resolves each gate's surface (`sock/session`, `kitty:<id>`) to the
    Niri window showing it, attributes the window to its hosting
    head(s), and hard-steals focus there through the first armed
    head — so `focus auto on --head 0` arms the daemon path, not
    just the ambient flag. Disarmed heads stay untouched:
    `maybe_follow` fails closed per head. Never raises; a tick must
    never crash because focus moved.
    """
    followed: List[Dict[str, Any]] = []
    if not gate_ids:
        return followed
    focus_mod = _focus_lib()
    if focus_mod is None:
        return followed
    try:
        ambient = focus_mod.FocusManager()
    except Exception:
        return followed
    managers: Dict[Any, Any] = {None: ambient}
    try:
        heads_for_window = focus_mod.heads_for_window
    except AttributeError:
        heads_for_window = None

    def _manager_for(head):
        if head not in managers:
            try:
                managers[head] = focus_mod.FocusManager(head=head)
            except Exception:
                return None
        return managers[head]

    for gid in gate_ids or []:
        try:
            gate = storage.get_notification(gid)
        except Exception:
            continue
        if gate is None:
            continue
        hints = getattr(gate, "hints", None) or {}
        sock_hint = ""
        if hints.get("gate_kind") == "muse_inbox":
            continue
        if hints.get("kitty_socket"):
            sock_hint = os.path.basename(
                str(hints["kitty_socket"]).replace("unix:", "")
                .rstrip("/"))
        ref = (hints.get("surface") or hints.get("pixos-session")
               or hints.get("session") or "")
        ref = str(ref or "").strip()
        if not ref:
            continue
        if sock_hint and ref.lower().startswith("kitty:") \
                and "/" not in ref:
            ref = f"{sock_hint}/{ref}"
        try:
            resolved = ambient.resolve_needs_input(ref)
        except Exception:
            continue
        wid = (resolved or {}).get("window_id")
        if wid is None:
            continue
        heads = [None]
        if heads_for_window is not None:
            try:
                found = heads_for_window(wid) or []
                heads = [h for h in found if h is not None]
                if not heads:
                    heads = [None]
            except Exception:
                heads = [None]
        for head in heads:
            manager = _manager_for(head)
            if manager is None:
                continue
            try:
                res = manager.maybe_follow(
                    wid, reason=f"watcher:gate-{gid}:{ref}")
            except Exception:
                continue
            if res.get("followed"):
                followed.append({"gate_id": gid, "surface": ref,
                                 "window_id": res.get("window_id"),
                                 "previous_id": res.get("previous_id"),
                                 "head": head})
                if verbose:
                    print(f"[WATCH] Auto-followed {ref} "
                          f"-> window #{res.get('window_id')} (Gate #{gid})")
                break
    return followed


def watcher_tick(
    storage=None,
    model: str = "qwen/qwen3.8-omni-flash",
    auto_resolve: bool = False,
    verbose: bool = True
) -> List[Dict[str, Any]]:
    """
    Executes a single sweep over pending approval gates:
    1. Discovers unnotified terminal prompts.
    2. Auto-follows newly gated surfaces when the head is armed.
    3. Runs supervisor evaluation on unevaluated gates.
    4. Triggers arbitration-gated auto-injection for approved actions.
    """
    if storage is None:
        try:
            from notify.storage import NotificationStorage
            storage = NotificationStorage()
        except ImportError:
            from src.notify.storage import NotificationStorage
            storage = NotificationStorage()

    # 1. Purge stale pending gates older than 1h to prevent DB accumulation
    try:
        storage.deny_stale_gates(ttl_sec=3600.0)
    except Exception:
        pass

    # 2. Fetch current pending gates (used for candidate filtering)
    pending = storage.get_pending_gates()

    # 3. Scan for interactive terminal prompts
    newly_created = scan_unnotified_terminal_gates(storage, pending_gates=pending)
    if newly_created:
        if verbose:
            for gid in newly_created:
                print(f"[WATCH] Intercepted new interactive prompt in terminal -> Registered Gate #{gid}")
        # Refresh pending list if new gates were created
        pending = storage.get_pending_gates()

    # 4. Auto-follow newly gated surfaces on armed heads
    try:
        follow_new_gates(storage, newly_created, verbose=verbose)
    except Exception:
        pass

    # 5. Process pending gates
    results = []

    for gate in pending:
        hints = gate.hints or {}
        is_evaluated = bool(hints.get("gate_evaluated"))
        stored = hints.get("second_opinion") or {}
        stored_decision = stored.get("decision", "") if isinstance(stored, dict) else ""

        # Supervise if not yet evaluated or if auto_resolve requested.
        # If gate is already evaluated and has no session, auto-resolve cannot arbitrate/inject.
        if not is_evaluated or auto_resolve:
            if is_evaluated and not (gate.session_name or hints.get("session", "")):
                continue
            res = supervise_gate(
                gate.id,
                model=model,
                auto_resolve=auto_resolve,
                storage=storage,
                reevaluate=not is_evaluated,
            )
            results.append(res)
            if verbose:
                resol = res.get("resolution", "pending")
                # In daemon mode, only report fresh evaluations or state transitions
                if not is_evaluated or resol != "pending_human":
                    ev = res.get("evaluation", {})
                    sess = res.get("session", "unknown")
                    badge = ev.get("badge", f"Decision: {ev.get('decision', '').upper()}")
                    arb = res.get("arbitration", {})
                    arb_str = "PERMITTED" if arb.get("allowed") else f"BLOCKED ({arb.get('reason')})"
                    timestamp = datetime.now().strftime("%H:%M:%S")
                    print(f"[{timestamp}] Gate #{gate.id} ({sess}): {badge} | Arbitration: {arb_str} -> {resol}")

    return results


def run_watch_loop(
    interval_sec: float = 2.0,
    model: str = "qwen/qwen3.8-omni-flash",
    auto_resolve: bool = False,
    once: bool = False
) -> None:
    """Run the continuous watcher loop."""
    try:
        from notify.storage import NotificationStorage
        storage = NotificationStorage()
    except ImportError:
        from src.notify.storage import NotificationStorage
        storage = NotificationStorage()

    print(f"PiX OS Magic Gate Watcher active (model: {model}, auto_resolve: {auto_resolve}, interval: {interval_sec}s)")
    if once:
        watcher_tick(storage=storage, model=model, auto_resolve=auto_resolve, verbose=True)
        return

    running = True

    def _sig_handler(sig, frame):
        nonlocal running
        print("\nStopping Magic Gate Watcher...")
        running = False

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        from common.events import subscribe_agent_events
    except ImportError:
        try:
            from src.common.events import subscribe_agent_events
        except ImportError:
            subscribe_agent_events = None

    ev_stream = (
        subscribe_agent_events(
            filter_events={
                "prompt_gated",
                "waiting_approval",
                "waiting_input",
                "agent_spawned",
                "agent_exited",
                "gate_created",
                "gate_resolved",
                "heartbeat_timeout",
            },
            heartbeat_interval=float(interval_sec),
        )
        if subscribe_agent_events
        else None
    )

    min_tick_interval_sec = float(os.environ.get("PIXOS_MAGIC_MIN_TICK_SEC", "5.0"))
    last_tick_ts = 0.0

    while running:
        now = time.monotonic()
        wait_rem = min_tick_interval_sec - (now - last_tick_ts)
        if last_tick_ts > 0.0 and wait_rem > 0.0:
            time.sleep(min(wait_rem, min_tick_interval_sec))
        last_tick_ts = time.monotonic()
        try:
            watcher_tick(storage=storage, model=model, auto_resolve=auto_resolve, verbose=True)
        except Exception as e:
            print(f"[WATCH ERROR] Tick failed: {e}", file=sys.stderr)

        if not running:
            break

        if ev_stream is not None:
            try:
                next(ev_stream)
            except Exception:
                time.sleep(interval_sec)
        else:
            time.sleep(interval_sec)
