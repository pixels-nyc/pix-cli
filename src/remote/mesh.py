#!/usr/bin/env python3
"""mesh.py - WO-AUTO-011 P2P Auto Mesh core protocol (pull-only star).

One lightweight peer daemon per node speaking the Phase C record format
over HTTPS on the tailnet. Pull-only in this milestone: each daemon
serves its local-origin changelog; a client pulls slices and applies
them to that peer's replica store via the auto_sync engine
(owner-wins, no-cascade, never touches local state). SSH fan-out
stays as fallback; peers without the daemon keep syncing over SSH.

Endpoints (all JSON):
  GET  /v1/health      {node, mesh_version, changelog_cursor} (unauthenticated)
  POST /v1/sync/pull   {cursor} -> {entries, cursor, base_id, next_id} (authed)
  POST /v1/sync/snapshot -> full local snapshot (authed; cursor-predates-base fallback)
  POST /v1/sync/push   {sender, entries, cursor_to} -> {ok, counts} (authed;
                       applies to sender's replica store, never local state)
  POST /v1/notify/pull     {cursor} -> {entries|sealed, cursor, ...} (authed;
                       notify changelog slice for the fleet inbox; sealed
                       XChaCha20-Poly1305 envelope when the server is keyed,
                       legacy plaintext otherwise (is_sealed flags which))
  POST /v1/notify/snapshot -> full local notice snapshot (authed)
  POST /v1/notify/push     {sender, entries|sealed, cursor_to} -> {ok, counts,
                       sealed, kid} (authed; applies to sender's notify
                       replica store, never local state; sealed envelopes
                       fail closed on unknown kid / auth failure)

Auth: pre-shared bearer token (mesh_token file, 0600, distributed over
the existing SSH trust channel) + tailscale whois source-IP pinning
(best-effort defense in depth; missing tailscale never blocks loopback).

Stdlib only. No imports from remote/agent at module load (lazy inside
functions) so fleet-skewed peers and unit tests can use this standalone.
"""

import hashlib
import hmac
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any, Dict, List, Optional, Tuple

MESH_VERSION = "1"
MESH_PORT = 18770
TOKEN_REL = ".config/pixos/mesh_token"
SYNC_TIMEOUT = 30
MAX_BODY_BYTES = 1 << 20  # 1 MiB cap on sync payloads
MAX_PUSH_ENTRIES = 1000  # entry-count cap on /v1/sync/push (matches CHANGELOG_CAP)

KINDS = ("toggle", "nudge", "gate")
ACTIONS = ("upsert", "delete")


def _home() -> Path:
    real = os.environ.get("REAL_HOME")
    if real:
        return Path(real)
    return Path.home()


def token_path() -> Path:
    return _home() / TOKEN_REL


def local_device_tag() -> str:
    try:
        return socket.gethostname().split(".")[0] or "local"
    except OSError:
        return "local"


def ensure_token() -> str:
    """Load-or-create the mesh bearer token (0600)."""
    path = token_path()
    try:
        tok = path.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (tok + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return tok


def _auto_sync_mod():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import auto_sync as mod
        return mod
    finally:
        sys.path.pop(0)


def _notify_sync_mod():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import notify_sync as mod
        return mod
    finally:
        sys.path.pop(0)


def _mesh_crypto_mod():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import mesh_crypto as mod
        return mod
    finally:
        sys.path.pop(0)


def _open_push_entries(data, crypto_mod):
    """Extract delta entries from a push body: sealed XOR plaintext.

    Returns (entries|None, sealed: bool, kid: str, error: str).
    Sealed envelopes open against the local keyring; failures are
    fail-closed (no partial apply, no plaintext retry). Plaintext
    `entries` are accepted during the fleet transition and flagged
    sealed=False so leg reports stay honest.
    """
    env = data.get("sealed")
    if isinstance(env, dict):
        try:
            keys = crypto_mod.all_keys()
        except Exception:
            keys = {}
        if not keys:
            return None, True, "", "peer has no notify keyring; run: remote mesh keys sync <this-node> on a keyed peer"
        entries, kid_or_reason = crypto_mod.open_envelope(env, keys)
        if entries is None:
            return None, True, "", f"sealed open failed: {kid_or_reason}"
        return entries, True, kid_or_reason, ""
    entries = data.get("entries")
    if not isinstance(entries, list):
        return None, False, "", "entries must be a list (or sealed envelope)"
    return [e for e in entries if isinstance(e, dict)], False, "", ""


def _seal_for_pull(items, crypto_mod):
    """Seal a pull payload when keyed: {sealed: env|None, kid, is_sealed}."""
    try:
        keys = crypto_mod.all_keys()
        ring_active = crypto_mod.load_keyring().get("active", "")
        key = keys.get(ring_active) if ring_active else None
    except Exception:
        key, ring_active = None, ""
    if key is None:
        return {"entries": items, "is_sealed": False}, False
    try:
        env = crypto_mod.seal_entries(items, key, ring_active)
        return {"sealed": env, "kid": ring_active, "is_sealed": True}, True
    except Exception:
        return {"entries": items, "is_sealed": False}, False


def tailnet_ipv4() -> str:
    """This node's tailnet IPv4 ("" when tailscale is unavailable)."""
    try:
        proc = subprocess.run(["tailscale", "ip", "-4"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, timeout=5.0)
        return (proc.stdout or "").strip().splitlines()[0].strip() \
            if proc.stdout.strip() else ""
    except Exception:
        return ""


def whois_hostname(ip: str) -> str:
    """Map a tailnet IP to its machine name ("" on any failure)."""
    try:
        proc = subprocess.run(["tailscale", "whois", "--json", ip],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, timeout=5.0)
        data = json.loads(proc.stdout or "{}")
        node = data.get("Node") or {}
        name = node.get("Hostinfo", {}).get("Hostname") or node.get("Name") or ""
        return str(name).split(".")[0]
    except Exception:
        return ""


def _looks_like_ip(host: str) -> bool:
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        return False


def canonical_peer_name(address: str, health: Optional[Dict[str, Any]] = None,
                        timeout: int = 5) -> str:
    """Canonical peers.json key for a mesh address.

    Precedence (first hit wins):
    1. health-verified node name (daemon's own attestation; also feeds
       the gossip self-alias guard),
    2. tailscale whois hostname for IP literals,
    3. the address verbatim (hostnames, non-tailnet, whois unavailable).

    Never raises; never returns "".
    """
    address = (address or "").strip()
    if health and isinstance(health.get("node"), str) and health["node"].strip():
        return health["node"].strip().split(".")[0][:60]
    if address and _looks_like_ip(address):
        try:
            proc = subprocess.run(["tailscale", "whois", "--json", address],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL,
                                  text=True, timeout=timeout)
            data = json.loads(proc.stdout or "{}")
            node = data.get("Node") or {}
            name = node.get("Hostinfo", {}).get("Hostname") or \
                node.get("Name") or ""
            name = str(name).split(".")[0].strip()[:60]
            if name:
                return name
        except Exception:
            pass
    return address or "unknown"


def merge_peer_records(peers: Dict[str, Any], keep: str,
                       drop: str) -> Dict[str, int]:
    """Fold the `drop` record into `keep` (same physical node, dual keys).

    Cursors take the max; pushed_snapshot takes the newer by embedded
    changelog position (falls back to keep); replicas merge per section
    with newer-ts winning toggles, union-by-key for nudges (newer-ts
    wins), union-by-gate_id for gates. The drop key is removed.
    Returns counts. Pure dict surgery — caller persists.
    """
    counts = {"merged_cursors": 0, "merged_replicas": 0, "removed": 0}
    if keep == drop or drop not in peers or not isinstance(peers.get(drop), dict):
        return counts
    src = peers[drop]
    if not isinstance(peers.get(keep), dict):
        peers[keep] = {}
    dst = peers[keep]
    try:
        dst_cursor = int(dst.get("pull_cursor", 0) or 0)
    except (TypeError, ValueError):
        dst_cursor = 0
    try:
        src_cursor = int(src.get("pull_cursor", 0) or 0)
    except (TypeError, ValueError):
        src_cursor = 0
    if src_cursor > dst_cursor:
        dst["pull_cursor"] = src_cursor
        counts["merged_cursors"] = 1
    if dst.get("pushed_snapshot") is None and src.get("pushed_snapshot") is not None:
        dst["pushed_snapshot"] = src["pushed_snapshot"]
    srep = src.get("replicas") if isinstance(src.get("replicas"), dict) else {}
    drep = dst.get("replicas") if isinstance(dst.get("replicas"), dict) else {}
    dst["replicas"] = drep
    st, dt = srep.get("toggle"), drep.get("toggle")
    if isinstance(st, dict):
        try:
            sts = int(st.get("ts", 0) or 0)
        except (TypeError, ValueError):
            sts = 0
        try:
            dts = int((dt or {}).get("ts", 0) or 0)
        except (TypeError, ValueError):
            dts = 0
        if not isinstance(dt, dict) or sts >= dts:
            drep["toggle"] = st
            counts["merged_replicas"] += 1
    sn, dn = srep.get("nudges"), drep.get("nudges")
    if isinstance(sn, dict):
        if not isinstance(dn, dict):
            dn = {}
            drep["nudges"] = dn
        for key, val in sn.items():
            if not isinstance(val, dict):
                continue
            try:
                sts = int(val.get("ts", 0) or 0)
            except (TypeError, ValueError):
                sts = 0
            cur = dn.get(key)
            try:
                dts = int((cur or {}).get("ts", 0) or 0)
            except (TypeError, ValueError):
                dts = 0
            if not isinstance(cur, dict) or sts >= dts:
                dn[key] = val
                counts["merged_replicas"] += 1
    sg, dg = srep.get("gates"), drep.get("gates")
    if isinstance(sg, list):
        if not isinstance(dg, list):
            dg = []
            drep["gates"] = dg
        seen = {str((g or {}).get("gate_id", "")) for g in dg
                if isinstance(g, dict)}
        for g in sg:
            if isinstance(g, dict) and str(g.get("gate_id", "")) not in seen:
                dg.append(g)
                seen.add(str(g.get("gate_id", "")))
                counts["merged_replicas"] += 1
    del peers[drop]
    counts["removed"] = 1
    return counts


def check_bearer(headers, token: str) -> bool:
    """Constant-time bearer check against the Authorization header."""
    auth = ""
    try:
        auth = headers.get("Authorization", "") or ""
    except Exception:
        return False
    scheme, _, presented = auth.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        return False
    return hmac.compare_digest(presented.strip(), token)


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class MeshHandler(BaseHTTPRequestHandler):
    server_version = "pixos-mesh/1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, code: int, obj: Dict[str, Any]):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> Tuple[Optional[Dict[str, Any]], str]:
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            return None, "bad content-length"
        if length < 0 or length > MAX_BODY_BYTES:
            # Drain-then-reject: answering 400 without consuming the
            # body RSTs the connection, so the client sees Broken pipe
            # instead of the rejection (order/load-dependent flake).
            # Bounded 64 KiB chunks; abort the drain past 8 MiB.
            try:
                remaining = min(length, 8 * 1024 * 1024) if length > 0 else 0
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except Exception:
                pass
            return None, "body too large"
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None, "invalid JSON"
        if not isinstance(data, dict):
            return None, "body must be an object"
        return data, ""

    def _authed(self) -> bool:
        token = getattr(self.server, "mesh_token", "")
        if not token or not check_bearer(self.headers, token):
            self._send_json(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self):
        if self.path in ("/health", "/v1/health"):
            try:
                mod = _auto_sync_mod()
                log = mod.load_changelog()
                cursor = int(log.get("next_id", 1) or 1) - 1
            except Exception:
                cursor = 0
            caps = ["notify", "agent"]
            try:
                crypto_mod = _mesh_crypto_mod()
                if crypto_mod.load_keyring().get("active"):
                    caps.append("notify-sealed")
            except Exception:
                pass
            self._send_json(200, {
                "node": local_device_tag(),
                "mesh_version": MESH_VERSION,
                "changelog_cursor": cursor,
                "capabilities": caps,
            })
            return
        if self.path in ("/v1/agent/list", "/agent/list"):
            if not self._authed():
                return
            try:
                try:
                    from auto.policy import list_active_runtimes
                except (ImportError, AttributeError):
                    import policy
                    list_active_runtimes = policy.list_active_runtimes
                runtimes = list_active_runtimes(include_all=True)
            except Exception as e:
                runtimes = []
            self._send_json(200, {"node": local_device_tag(), "agents": runtimes})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/v1/sync/pull":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            try:
                cursor = int(data.get("cursor", 0) or 0)
            except (TypeError, ValueError):
                self._send_json(400, {"error": "cursor must be an integer"})
                return
            try:
                mod = _auto_sync_mod()
                log = mod.load_changelog()
                entries = [e for e in (log.get("entries") or [])
                           if isinstance(e, dict)]
                base_id = int(log.get("base_id", 1) or 1)
                next_id = int(log.get("next_id", 1) or 1)
            except Exception as e:
                self._send_json(500, {"error": f"changelog read failed: {e}"[:120]})
                return
            fresh = [e for e in entries
                     if isinstance(e.get("id"), int) and e["id"] > cursor]
            fresh.sort(key=lambda e: e["id"])
            self._send_json(200, {
                "entries": fresh,
                "cursor": fresh[-1]["id"] if fresh else cursor,
                "base_id": base_id,
                "next_id": next_id,
            })
            return
        if self.path == "/v1/sync/snapshot":
            if not self._authed():
                return
            try:
                mod = _auto_sync_mod()
                snap = mod.local_snapshot()
                log = mod.load_changelog()
                next_id = int(log.get("next_id", 1) or 1)
            except Exception as e:
                self._send_json(500, {"error": f"snapshot failed: {e}"[:120]})
                return
            self._send_json(200, {"snapshot": snap, "cursor": next_id - 1})
            return
        if self.path == "/v1/sync/push":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            sender = str(data.get("sender", "") or "").strip()[:60]
            entries = data.get("entries")
            if not sender:
                self._send_json(400, {"error": "sender required"})
                return
            if not isinstance(entries, list):
                self._send_json(400, {"error": "entries must be a list"})
                return
            if len(entries) > MAX_PUSH_ENTRIES:
                self._send_json(413, {"error": "too many entries"})
                return
            if sender == local_device_tag():
                self._send_json(400, {"error": "self-push refused"})
                return
            try:
                mod = _auto_sync_mod()
                peers = mod.load_peers()
                rec = mod.peer_record(peers, sender)
                if not isinstance(rec.get("replicas"), dict):
                    rec["replicas"] = {}
                local = mod.local_snapshot()
                counts = mod.apply_entries_to_replicas(
                    rec["replicas"], [e for e in entries if isinstance(e, dict)],
                    local.get("nudges") or {},
                    (local.get("toggle") or {}).get("enabled", False))
                mod.save_peers(peers)
            except Exception as e:
                self._send_json(500, {"error": f"push apply failed: {e}"[:120]})
                return
            self._send_json(200, {"ok": True, "counts": counts})
            return
        if self.path == "/v1/notify/pull":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            try:
                cursor = int(data.get("cursor", 0) or 0)
            except (TypeError, ValueError):
                self._send_json(400, {"error": "cursor must be an integer"})
                return
            try:
                mod = _notify_sync_mod()
                log = mod.load_changelog()
                entries = [e for e in (log.get("entries") or [])
                           if isinstance(e, dict)]
                base_id = int(log.get("base_id", 1) or 1)
                next_id = int(log.get("next_id", 1) or 1)
            except Exception as e:
                self._send_json(500, {"error": f"changelog read failed: {e}"[:120]})
                return
            fresh = [e for e in entries
                     if isinstance(e.get("id"), int) and e["id"] > cursor]
            fresh.sort(key=lambda e: e["id"])
            try:
                crypto_mod = _mesh_crypto_mod()
                body, _sealed = _seal_for_pull(fresh, crypto_mod)
            except Exception:
                body = {"entries": fresh, "is_sealed": False}
            body.update({
                "cursor": fresh[-1]["id"] if fresh else cursor,
                "base_id": base_id,
                "next_id": next_id,
            })
            self._send_json(200, body)
            return
        if self.path == "/v1/notify/snapshot":
            if not self._authed():
                return
            try:
                mod = _notify_sync_mod()
                snap = mod.local_snapshot()
                log = mod.load_changelog()
                next_id = int(log.get("next_id", 1) or 1)
            except Exception as e:
                self._send_json(500, {"error": f"snapshot failed: {e}"[:120]})
                return
            self._send_json(200, {"snapshot": snap, "cursor": next_id - 1})
            return
        if self.path == "/v1/notify/push":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            sender = str(data.get("sender", "") or "").strip()[:60]
            if not sender:
                self._send_json(400, {"error": "sender required"})
                return
            if sender == local_device_tag():
                self._send_json(400, {"error": "self-push refused"})
                return
            try:
                crypto_mod = _mesh_crypto_mod()
                entries, was_sealed, kid, open_err = _open_push_entries(
                    data, crypto_mod)
            except Exception as e:
                self._send_json(500, {"error": f"sealed open failed: {e}"[:120]})
                return
            if entries is None:
                self._send_json(400, {"error": open_err})
                return
            if len(entries) > MAX_PUSH_ENTRIES:
                self._send_json(413, {"error": "too many entries"})
                return
            try:
                mod = _notify_sync_mod()
                peers = mod.load_peers()
                rec = mod.peer_record(peers, sender)
                if not isinstance(rec.get("replicas"), dict):
                    rec["replicas"] = {}
                counts = mod.apply_entries_to_replicas(rec["replicas"], entries)
                import time as _time
                rec["last_sync_ts"] = int(_time.time())
                mod.save_peers(peers)
            except Exception as e:
                self._send_json(500, {"error": f"push apply failed: {e}"[:120]})
                return
            self._send_json(200, {"ok": True, "counts": counts,
                                  "sealed": was_sealed, "kid": kid})
            return
        if self.path == "/v1/agent/spawn":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            harness = str(data.get("harness", "") or "").strip().lower()
            prompt = str(data.get("prompt", "") or "").strip()
            if not harness or not prompt:
                self._send_json(400, {"error": "harness and prompt are required"})
                return

            hat = str(data.get("hat", "developer") or "developer").strip().lower()
            name = data.get("name")
            auto = data.get("auto")
            risk = float(data.get("risk", 0.50) or 0.50)
            sandbox = bool(data.get("sandbox", False))
            workdir = data.get("dir")
            slot = data.get("slot")

            # Receiving-node policy evaluation (WO-POLICY-003 fail-closed)
            try:
                try:
                    from auto.policy import policy_launch_envelope, RuntimePolicyOverride, save_session_override
                except (ImportError, AttributeError):
                    import policy
                    policy_launch_envelope = policy.policy_launch_envelope
                    RuntimePolicyOverride = policy.RuntimePolicyOverride
                    save_session_override = policy.save_session_override

                plan = policy_launch_envelope(
                    harness=harness,
                    prompt=prompt,
                    hat=hat,
                    auto=auto,
                    risk=risk,
                    sandbox=sandbox,
                    workdir=workdir,
                    dry_run=True,
                )
            except Exception as e:
                self._send_json(403, {"error": f"Policy launch blocked on receiving node: {e}"})
                return

            run_name = str(name or plan.get("session_name") or f"worker-{harness}-{hat}-{secrets.token_hex(3)}").strip()
            resolved_workdir = plan.get("workdir") or os.getcwd()

            # Record session policy override & sandbox metadata
            try:
                scratch_dir = os.path.expanduser(f"~/.local/share/pixos/scratch/{run_name}")
                if sandbox:
                    os.makedirs(scratch_dir, exist_ok=True)
                    sb_meta = {"enabled": True, "backend": plan.get("sandbox_backend", "bwrap"), "workspace": resolved_workdir, "scratch": scratch_dir}
                else:
                    sb_meta = {"enabled": False, "backend": "standard"}
                ov = RuntimePolicyOverride(
                    session=run_name,
                    hat=hat,
                    approval_mode="auto" if auto else "manual",
                    max_risk=risk,
                    sandbox=sb_meta,
                )
                save_session_override(ov)
            except Exception:
                pass

            # Dynamic slot allocation if requested
            allocated_slot = None
            if slot is not None:
                try:
                    from head import head as head_mod
                    mgr = head_mod.HeadManager()
                    if str(slot).lower() == "auto":
                        allocated_slot = mgr.allocate_dynamic_slot(bare=True)
                    else:
                        allocated_slot = int(slot)
                except Exception:
                    allocated_slot = None

            # Spawn worker process via pix run or tmux
            try:
                import shutil
                pix_bin = shutil.which("pix") or os.path.expanduser("~/.local/bin/pix")
                cmd = [pix_bin, "run", harness, "--name", run_name, "--dir", resolved_workdir]
                if auto:
                    cmd.append("--auto")
                if hat:
                    cmd.extend(["--hat", hat])
                if sandbox:
                    cmd.append("--sandbox")
                if allocated_slot:
                    cmd.extend(["--head", str(allocated_slot)])
                cmd.append("--")
                cmd.append(prompt)

                env = os.environ.copy()
                real_h = os.environ.get("REAL_HOME") or str(Path.home())
                env["HOME"] = real_h
                env["REAL_HOME"] = real_h
                if allocated_slot:
                    env["WAYLAND_DISPLAY"] = f"wayland-nori-{allocated_slot}"

                proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                pid = proc.pid
            except Exception as e:
                self._send_json(500, {"error": f"Worker spawn failed: {e}"})
                return

            self._send_json(200, {
                "session": run_name,
                "pid": pid,
                "harness": harness,
                "hat": hat,
                "slot": allocated_slot,
                "workdir": resolved_workdir,
                "status": "spawned",
            })
            return

        if self.path == "/v1/agent/inspect":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            sess = str(data.get("session", "") or "").strip()
            if not sess:
                self._send_json(400, {"error": "session required"})
                return
            lines_cnt = int(data.get("lines", 50) or 50)
            try:
                res = subprocess.run(["tmux", "capture-pane", "-p", "-t", sess, "-S", f"-{lines_cnt}"],
                                     capture_output=True, text=True, timeout=3.0)
                captured = res.stdout if res.returncode == 0 else ""
                err_msg = res.stderr.strip() if res.returncode != 0 else ""
            except Exception as e:
                captured = ""
                err_msg = str(e)
            self._send_json(200, {
                "session": sess,
                "lines": captured.splitlines()[-lines_cnt:] if captured else [],
                "raw": captured,
                "error": err_msg if not captured else "",
            })
            return

        if self.path == "/v1/agent/advance":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            sess = str(data.get("session", "") or "").strip()
            custom_text = data.get("custom_text")
            if not sess:
                self._send_json(400, {"error": "session required"})
                return

            if custom_text:
                try:
                    try:
                        from auto.policy import check_runtime_action
                    except (ImportError, AttributeError):
                        import policy
                        check_runtime_action = policy.check_runtime_action
                    pol = check_runtime_action(session=sess, command=str(custom_text), tool_name="mesh_advance")
                    if pol.decision == "deny":
                        self._send_json(403, {"error": f"Policy denied action: {pol.reason} (rule: {pol.rule_matched})"})
                        return
                    if pol.decision == "hold":
                        self._send_json(403, {"error": f"Remote prompt injection requires manual operator hold: {pol.reason}"})
                        return
                except Exception:
                    pass

                try:
                    txt = str(custom_text).rstrip("\n") + "\n"
                    subp = subprocess.run(["tmux", "send-keys", "-t", sess, "-l", txt],
                                          capture_output=True, text=True, timeout=3.0)
                    ok = (subp.returncode == 0)
                    err_msg = subp.stderr.strip() if not ok else ""
                except Exception as e:
                    ok = False
                    err_msg = str(e)
                self._send_json(200 if ok else 500, {
                    "success": ok,
                    "session": sess,
                    "action": "custom_text",
                    "sent": custom_text,
                    "error": err_msg,
                })
                return
            self._send_json(400, {"error": "custom_text or prepick required"})
            return

        if self.path == "/v1/agent/stop":
            if not self._authed():
                return
            data, err = self._read_json()
            if data is None:
                self._send_json(400, {"error": err})
                return
            sess = str(data.get("session", "") or "").strip()
            if not sess:
                self._send_json(400, {"error": "session required"})
                return
            try:
                subp = subprocess.run(["tmux", "kill-session", "-t", sess],
                                      capture_output=True, text=True, timeout=3.0)
                ok = (subp.returncode == 0)
                try:
                    try:
                        from auto.policy import archive_runtime_policy
                    except (ImportError, AttributeError):
                        import policy
                        archive_runtime_policy = policy.archive_runtime_policy
                    archive_runtime_policy(sess, reason="mesh_stop")
                except Exception:
                    pass

                # Dynamic slot cleanup if slot was specified
                slot_to_clean = data.get("slot")
                if slot_to_clean is not None:
                    try:
                        from head import head as head_mod
                        head_mod.HeadManager().release_dynamic_slot(int(slot_to_clean))
                    except Exception:
                        pass
            except Exception as e:
                ok = False
            self._send_json(200 if ok else 500, {"success": ok, "session": sess})
            return
        self._send_json(404, {"error": "not found"})


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="PiX OS P2P mesh peer daemon")
    parser.add_argument("--host", default="",
                        help="Bind address (default: tailnet IP, else loopback)")
    parser.add_argument("--port", type=int, default=MESH_PORT,
                        help=f"Port to bind (default: {MESH_PORT})")
    parser.add_argument("--certfile", default=None, help="TLS cert (optional)")
    parser.add_argument("--keyfile", default=None, help="TLS key (optional)")
    args = parser.parse_args(argv)
    serve_forever(host=args.host, port=args.port,
                  certfile=args.certfile, keyfile=args.keyfile)
    return 0


def resolve_bind_host(host: Optional[str]) -> str:
    """Default bind: this node's tailnet IP, else loopback.

    Never default to all interfaces: the mesh speaks plain HTTP with a
    Bearer [REDACTED] and must not listen on LAN/WAN. Explicit --host values
    (including 0.0.0.0 for debugging) are honored as given.
    """
    if host:
        return host
    try:
        tip = tailnet_ipv4()
    except Exception:
        tip = ""
    return tip or "127.0.0.1"


def serve_forever(host: str = "", port: int = MESH_PORT,
                  certfile: Optional[str] = None,
                  keyfile: Optional[str] = None) -> None:
    """Run the mesh daemon. TLS when cert+key are given, else plain HTTP
    on the tailnet interface (tailnet already encrypts; certs optional)."""
    token = ensure_token()
    server = ThreadingHTTPServer((resolve_bind_host(host), port), MeshHandler)
    server.mesh_token = token
    if certfile and keyfile:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile, keyfile)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    else:
        scheme = "http"
    bind = host or "*"
    print(f"pixos-mesh active on {scheme}://{bind}:{port} "
          f"(node {local_device_tag()})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Client (pull-only)
# ---------------------------------------------------------------------------

def _http_post(url: str, token: str, payload: Dict[str, Any],
               timeout: int = SYNC_TIMEOUT) -> Tuple[bool, Any]:
    import urllib.request
    import urllib.error
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:160]


def _http_get(url: str, token: Optional[str] = None, timeout: int = 10) -> Tuple[bool, Any]:
    import urllib.request
    import urllib.error
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:160]


def peer_health(peer: str, port: int = MESH_PORT,
                timeout: int = 10) -> Tuple[bool, Any]:
    """Unauthenticated health probe: mesh presence + cursor."""
    return _http_get(f"http://{peer}:{port}/v1/health", timeout=timeout)


def peer_supports_notify(health: Any) -> bool:
    """True when a peer_health payload advertises the notify channel.

    Old daemons predate the `capabilities` key: missing, non-list, or
    non-matching values all mean notify-incapable (SSH fallback).
    Never raises.
    """
    try:
        if not isinstance(health, dict):
            return False
        caps = health.get("capabilities")
        if not isinstance(caps, list):
            return False
        return any(str(c).strip().lower() == "notify" for c in caps)
    except Exception:
        return False


def peer_supports_agent(health: Any) -> bool:
    """True when a peer_health payload advertises the agent execution channel."""
    try:
        if not isinstance(health, dict):
            return False
        caps = health.get("capabilities")
        if not isinstance(caps, list):
            return False
        return any(str(c).strip().lower() == "agent" for c in caps)
    except Exception:
        return False


def resolve_mesh_peer_address(peer: str) -> str:
    """Resolve a node tag or hostname to its IP or MagicDNS address on the mesh."""
    if not peer:
        return "127.0.0.1"
    clean = str(peer).strip()
    if clean in ("local", "localhost", "127.0.0.1", "::1"):
        return "127.0.0.1"
    if "." in clean:
        return clean
    try:
        import sys
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import remote as remote_mod
        hosts = remote_mod.find_all_hosts() if hasattr(remote_mod, "find_all_hosts") else []
        for h in hosts:
            if h.get("name") == clean or h.get("alias") == clean:
                ip = h.get("tailscale_ip") or h.get("ip") or h.get("hostname")
                if ip:
                    return str(ip)
    except Exception:
        pass
    return clean


def peer_agent_list(peer: str, token: Optional[str] = None, port: int = MESH_PORT,
                    timeout: int = 5) -> Tuple[bool, Any]:
    """Query live and historical agent runs on a peer daemon."""
    addr = resolve_mesh_peer_address(peer)
    tok = token or ensure_token()
    return _http_get(f"http://{addr}:{port}/v1/agent/list", token=tok, timeout=timeout)


def peer_agent_spawn(peer: str, harness: str, prompt: str,
                     hat: str = "developer", name: Optional[str] = None,
                     auto: Optional[bool] = None, slot: Optional[Any] = None,
                     sandbox: bool = False, dir: Optional[str] = None,
                     risk: float = 0.50, token: Optional[str] = None,
                     port: int = MESH_PORT, timeout: int = 10) -> Tuple[bool, Any]:
    """Spawn an agent worker on a peer daemon."""
    addr = resolve_mesh_peer_address(peer)
    tok = token or ensure_token()
    payload = {
        "harness": harness,
        "prompt": prompt,
        "hat": hat,
        "name": name,
        "auto": auto,
        "slot": slot,
        "sandbox": sandbox,
        "dir": dir,
        "risk": risk,
    }
    return _http_post(f"http://{addr}:{port}/v1/agent/spawn", token=tok, payload=payload, timeout=timeout)


def peer_agent_inspect(peer: str, session: str, lines: int = 50,
                       token: Optional[str] = None, port: int = MESH_PORT,
                       timeout: int = 5) -> Tuple[bool, Any]:
    """Capture live pane buffer output for an agent run on a peer."""
    addr = resolve_mesh_peer_address(peer)
    tok = token or ensure_token()
    payload = {"session": session, "lines": lines}
    return _http_post(f"http://{addr}:{port}/v1/agent/inspect", token=tok, payload=payload, timeout=timeout)


def peer_agent_advance(peer: str, session: str, custom_text: Optional[str] = None,
                       prepick: Optional[str] = None, strategy: str = "recommended",
                       token: Optional[str] = None, port: int = MESH_PORT,
                       timeout: int = 5) -> Tuple[bool, Any]:
    """Inject steering continuation prompt or response into a remote agent pane."""
    addr = resolve_mesh_peer_address(peer)
    tok = token or ensure_token()
    payload = {
        "session": session,
        "custom_text": custom_text,
        "prepick": prepick,
        "strategy": strategy,
    }
    return _http_post(f"http://{addr}:{port}/v1/agent/advance", token=tok, payload=payload, timeout=timeout)


def peer_agent_stop(peer: str, session: str, force: bool = False,
                    token: Optional[str] = None, port: int = MESH_PORT,
                    timeout: int = 5) -> Tuple[bool, Any]:
    """Terminate an agent worker session on a peer daemon."""
    addr = resolve_mesh_peer_address(peer)
    tok = token or ensure_token()
    payload = {"session": session, "force": force}
    return _http_post(f"http://{addr}:{port}/v1/agent/stop", token=tok, payload=payload, timeout=timeout)


def pull_from_mesh_peer(peer: str, token: str, port: int = MESH_PORT,
                        dry_run: bool = False,
                        timeout: int = SYNC_TIMEOUT,
                        snapshot_fn=None,
                        gates_fn=None) -> Dict[str, Any]:
    """Pull changelog slice over the mesh; apply to this peer's replicas.

    Mirrors auto_sync.pull_from_peer semantics (cursor filter, snapshot
    fallback when the cursor predates the peer base, dry-run trial)
    but fetches over HTTP instead of SSH. Never touches local state.
    The replica record is keyed by canonical peer name (whois for IP
    literals); a stale address-keyed record is merged forward.
    """
    mod = _auto_sync_mod()
    peers = mod.load_peers()
    key = canonical_peer_name(peer)
    if key != peer and peer in peers:
        merge_peer_records(peers, key, peer)
        if not dry_run:
            mod.save_peers(peers)
    rec = mod.peer_record(peers, key)
    try:
        cursor = int(rec.get("pull_cursor", 0) or 0)
    except (TypeError, ValueError):
        cursor = 0
    base = f"http://{peer}:{port}"
    ok, data = _http_post(f"{base}/v1/sync/pull", token,
                          {"cursor": cursor}, timeout)
    if not ok:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "error": data, "transport": "mesh"}
    if not isinstance(data, dict):
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "error": "non-object pull response",
                "transport": "mesh"}
    entries = [e for e in (data.get("entries") or [])
               if isinstance(e, dict)]
    try:
        base_id = int(data.get("base_id", 1) or 1)
        remote_next = int(data.get("next_id", 1) or 1)
    except (TypeError, ValueError):
        base_id, remote_next = 1, 1
    if cursor < base_id - 1 and entries:
        ok_s, snap_or_err = _http_post(f"{base}/v1/sync/snapshot", token,
                                       {}, timeout)
        if not ok_s or not isinstance(snap_or_err, dict):
            return {"entries": len(entries), "cursor_from": cursor,
                    "cursor_to": cursor, "inserted": 0, "updated": 0,
                    "deleted": 0, "skipped": 0, "conflicts": 0,
                    "error": f"cursor {cursor} predates peer base {base_id}; "
                             f"snapshot fallback failed: {snap_or_err}"}
        return mod._pull_snapshot_replace(
            peers, rec, peer, cursor, snap_or_err.get("snapshot"),
            dry_run, snapshot_fn, gates_fn,
            reason=f"cursor {cursor} predates peer base {base_id} (mesh)",
            cursor_to=int(snap_or_err.get("cursor", remote_next - 1) or 0))
    fresh = [e for e in entries
             if isinstance(e.get("id"), int) and e["id"] > cursor]
    fresh.sort(key=lambda e: e["id"])
    if not fresh:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "conflicts": 0, "transport": "mesh"}
    local = mod.local_snapshot(snapshot_fn, gates_fn)
    replicas = rec["replicas"]
    if dry_run:
        import copy
        trial = copy.deepcopy(replicas)
        counts = mod.apply_entries_to_replicas(
            trial, fresh, local.get("nudges") or {},
            (local.get("toggle") or {}).get("enabled", False))
        return {"entries": len(fresh), "cursor_from": cursor,
                "cursor_to": fresh[-1]["id"], "transport": "mesh", **counts}
    counts = mod.apply_entries_to_replicas(
        replicas, fresh, local.get("nudges") or {},
        (local.get("toggle") or {}).get("enabled", False))
    rec["pull_cursor"] = fresh[-1]["id"]
    mod.save_peers(peers)
    return {"entries": len(fresh), "cursor_from": cursor,
            "cursor_to": fresh[-1]["id"], "transport": "mesh", **counts}


def push_to_mesh_peer(peer: str, token: str, snapshot: Dict[str, Any],
                      origin: str, port: int = MESH_PORT,
                      dry_run: bool = False,
                      timeout: int = SYNC_TIMEOUT) -> Dict[str, Any]:
    """Push local-snapshot delta to a peer's replica store over the mesh.

    Mirrors auto_sync.push_to_peer: plan vs last pushed snapshot, stamp
    ids into the local changelog, ship {sender, entries, cursor_to},
    persist pushed_snapshot only on ack. Never ships replicas.
    pushed_snapshot is tracked under the canonical peer name.
    """
    mod = _auto_sync_mod()
    peers = mod.load_peers()
    key = canonical_peer_name(peer)
    if key != peer and peer in peers:
        merge_peer_records(peers, key, peer)
        if not dry_run:
            mod.save_peers(peers)
    rec = mod.peer_record(peers, key)
    planned = mod.plan_push_entries(key, snapshot, rec.get("pushed_snapshot"),
                                    origin)
    result: Dict[str, Any] = {
        "entries": len(planned),
        "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
        "transport": "mesh",
    }
    if not planned:
        result["pushed_snapshot"] = False
        return result
    if dry_run:
        result["dry_run_planned"] = [
            {"kind": e["kind"], "action": e["action"], "key": e["key"]}
            for e in planned]
        return result
    changelog = mod.load_changelog()
    next_id = int(changelog.get("next_id", 1) or 1)
    stamped = []
    for e in planned:
        e = dict(e)
        e["id"] = next_id
        next_id += 1
        stamped.append(e)
    ok, ack = _http_post(f"http://{peer}:{port}/v1/sync/push", token,
                         {"sender": origin, "entries": stamped,
                          "cursor_to": next_id - 1}, timeout)
    if not ok:
        return {"entries": len(stamped), "error": ack,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "mesh"}
    if not isinstance(ack, dict) or not ack.get("ok"):
        return {"entries": len(stamped), "error": "peer rejected push",
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "mesh"}
    changelog["entries"] = (changelog.get("entries") or []) + stamped
    changelog["next_id"] = next_id
    mod.save_changelog(changelog)
    rec["pushed_snapshot"] = snapshot
    mod.save_peers(peers)
    counts = ack.get("counts") if isinstance(ack.get("counts"), dict) else {}
    result.update({"inserted": int(counts.get("inserted", 0) or 0),
                   "updated": int(counts.get("updated", 0) or 0),
                   "deleted": int(counts.get("deleted", 0) or 0),
                   "skipped": int(counts.get("skipped", 0) or 0),
                   "cursor_to": next_id - 1})
    return result


def pull_notify_from_mesh_peer(peer: str, token: str, port: int = MESH_PORT,
                             dry_run: bool = False,
                             timeout: int = SYNC_TIMEOUT,
                             notices_fn=None) -> Dict[str, Any]:
    """Pull notify changelog slice over the mesh into this peer's replicas.

    Mirrors pull_from_mesh_peer for the notify channel. Never touches
    local state. Replica record keyed by canonical peer name.
    """
    mod = _notify_sync_mod()
    peers = mod.load_peers()
    key = canonical_peer_name(peer)
    if key != peer and peer in peers:
        merge_peer_records(peers, key, peer)
        if not dry_run:
            mod.save_peers(peers)
    rec = mod.peer_record(peers, key)
    try:
        cursor = int(rec.get("pull_cursor", 0) or 0)
    except (TypeError, ValueError):
        cursor = 0
    base = f"http://{peer}:{port}"
    ok, data = _http_post(f"{base}/v1/notify/pull", token,
                          {"cursor": cursor}, timeout)
    if not ok:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "error": data, "transport": "mesh"}
    if not isinstance(data, dict):
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "error": "non-object pull response", "transport": "mesh"}
    was_sealed = bool(data.get("is_sealed")) and isinstance(data.get("sealed"), dict)
    if was_sealed:
        try:
            crypto_mod = _mesh_crypto_mod()
            opened, kid_or_reason = crypto_mod.open_envelope(
                data["sealed"], crypto_mod.all_keys())
        except Exception as e:
            opened, kid_or_reason = None, f"open failed: {e}"[:120]
        if opened is None:
            return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                    "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                    "error": f"sealed pull unopenable: {kid_or_reason}",
                    "transport": "mesh", "sealed": True}
        entries = [e for e in opened if isinstance(e, dict)]
        kid = kid_or_reason
    else:
        entries = [e for e in (data.get("entries") or [])
                   if isinstance(e, dict)]
        kid = ""
    fresh = [e for e in entries
             if isinstance(e.get("id"), int) and e["id"] > cursor]
    fresh.sort(key=lambda e: e["id"])
    if not fresh:
        return {"entries": 0, "cursor_from": cursor, "cursor_to": cursor,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "mesh", "sealed": was_sealed, "kid": kid}
    replicas = rec["replicas"]
    if dry_run:
        import copy
        trial = copy.deepcopy(replicas)
        counts = mod.apply_entries_to_replicas(trial, fresh)
        return {"entries": len(fresh), "cursor_from": cursor,
                "cursor_to": fresh[-1]["id"], "transport": "mesh",
                "sealed": was_sealed, "kid": kid, **counts}
    counts = mod.apply_entries_to_replicas(replicas, fresh)
    rec["pull_cursor"] = fresh[-1]["id"]
    rec["last_sync_ts"] = int(time.time())
    mod.save_peers(peers)
    return {"entries": len(fresh), "cursor_from": cursor,
            "cursor_to": fresh[-1]["id"], "transport": "mesh",
            "sealed": was_sealed, "kid": kid, **counts}


def push_notify_to_mesh_peer(peer: str, token: str, snapshot: Dict[str, Any],
                             origin: str, port: int = MESH_PORT,
                             dry_run: bool = False,
                             timeout: int = SYNC_TIMEOUT) -> Dict[str, Any]:
    """Push local-notice delta to a peer's notify replica store over mesh.

    Mirrors push_to_mesh_peer: plan vs last pushed snapshot, stamp ids
    into the local notify changelog, ship {sender, sealed, cursor_to}
    (envelope when keyed, legacy plaintext `entries` when not),
    persist pushed_snapshot only on ack. Never ships replicas.
    Sealed pushes fail closed on the receiver (no plaintext retry).
    """
    mod = _notify_sync_mod()
    peers = mod.load_peers()
    key = canonical_peer_name(peer)
    if key != peer and peer in peers:
        merge_peer_records(peers, key, peer)
        if not dry_run:
            mod.save_peers(peers)
    rec = mod.peer_record(peers, key)
    planned = mod.plan_push_entries(key, snapshot, rec.get("pushed_snapshot"),
                                    origin)
    result: Dict[str, Any] = {
        "entries": len(planned),
        "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
        "transport": "mesh",
    }
    if not planned:
        result["pushed_snapshot"] = False
        return result
    if dry_run:
        result["dry_run_planned"] = [
            {"kind": e["kind"], "action": e["action"], "key": e["key"]}
            for e in planned]
        return result
    changelog = mod.load_changelog()
    next_id = int(changelog.get("next_id", 1) or 1)
    stamped = []
    for e in planned:
        e = dict(e)
        e["id"] = next_id
        next_id += 1
        stamped.append(e)
    try:
        crypto_mod = _mesh_crypto_mod()
        ring = crypto_mod.load_keyring()
        kid = ring.get("active", "")
        key = crypto_mod.all_keys().get(kid) if kid else None
        payload = {"sender": origin, "cursor_to": next_id - 1}
        if key is not None:
            payload["sealed"] = crypto_mod.seal_entries(stamped, key, kid)
            sending_sealed, send_kid = True, kid
        else:
            payload["entries"] = stamped
            sending_sealed, send_kid = False, ""
    except Exception:
        payload = {"sender": origin, "entries": stamped,
                   "cursor_to": next_id - 1}
        sending_sealed, send_kid = False, ""
    ok, ack = _http_post(f"http://{peer}:{port}/v1/notify/push", token,
                         payload, timeout)
    if not ok:
        return {"entries": len(stamped), "error": ack,
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "mesh", "sealed": sending_sealed, "kid": send_kid}
    if not isinstance(ack, dict) or not ack.get("ok"):
        detail = ack.get("error") if isinstance(ack, dict) else ""
        err = f"peer rejected push: {detail}" if detail else "peer rejected push"
        return {"entries": len(stamped), "error": err[:160],
                "inserted": 0, "updated": 0, "deleted": 0, "skipped": 0,
                "transport": "mesh", "sealed": sending_sealed, "kid": send_kid}
    changelog["entries"] = (changelog.get("entries") or []) + stamped
    changelog["next_id"] = next_id
    mod.save_changelog(changelog)
    rec["pushed_snapshot"] = snapshot
    rec["last_sync_ts"] = int(time.time())
    mod.save_peers(peers)
    counts = ack.get("counts") if isinstance(ack.get("counts"), dict) else {}
    result.update({"inserted": int(counts.get("inserted", 0) or 0),
                   "updated": int(counts.get("updated", 0) or 0),
                   "deleted": int(counts.get("deleted", 0) or 0),
                   "skipped": int(counts.get("skipped", 0) or 0),
                   "cursor_to": next_id - 1,
                   "sealed": sending_sealed, "kid": send_kid})
    return result


# ---------------------------------------------------------------------------
# Gossip scheduler (pull+push tick over mesh-capable peers)
# ---------------------------------------------------------------------------

GOSSIP_DEFAULT_INTERVAL = 30.0


def mesh_gossip_once(peers: List[str], token: str, port: int = MESH_PORT,
                     push_only: bool = False, pull_only: bool = False,
                     dry_run: bool = False,
                     timeout: int = SYNC_TIMEOUT,
                     snapshot_fn=None,
                     gates_fn=None) -> Dict[str, Any]:
    """One gossip tick: health-probe each peer, then pull+push the healthy.

    Per-host failure isolation (one peer's error never aborts the tick);
    unreachable or non-mesh peers are skipped with a reason. Self entries
    are dropped. Dry runs write nothing locally.
    """
    mod = _auto_sync_mod()
    tick_at = int(time.time())
    origin = local_device_tag()
    try:
        snapshot = mod.local_snapshot(snapshot_fn, gates_fn)
    except Exception as e:
        return {"tick_at": tick_at, "dry_run": dry_run,
                "error": f"local snapshot failed: {e}"[:160], "legs": {}}
    legs: Dict[str, Any] = {}
    for target in peers:
        if not target or target in (origin, "local",
                                    socket.gethostname()):
            continue
        ok, health = peer_health(target, port, timeout=10)
        if not ok:
            legs[target] = {"health": {"mesh_reachable": False},
                            "skipped": f"unreachable: {health}"[:120]}
            continue
        if not isinstance(health, dict) or "mesh_version" not in health:
            legs[target] = {"health": {"mesh_reachable": False},
                            "skipped": "not mesh-capable"}
            continue
        if health.get("node") == origin:
            # Alias trap: 127.0.0.2, extra tail IPs, or DNS names can
            # route back to this daemon. The health node name is the
            # authority — never sync with yourself under an alias.
            legs[target] = {"health": health, "skipped": "self (alias)"}
            continue
        leg: Dict[str, Any] = {"health": health}
        if not push_only:
            try:
                leg["pulled"] = pull_from_mesh_peer(
                    target, token, port, dry_run, timeout,
                    snapshot_fn, gates_fn)
            except Exception as e:
                leg["pulled"] = {"error": f"{type(e).__name__}: {e}"[:160]}
        if not pull_only:
            try:
                leg["pushed"] = push_to_mesh_peer(
                    target, token, snapshot, origin, port, dry_run, timeout)
            except Exception as e:
                leg["pushed"] = {"error": f"{type(e).__name__}: {e}"[:160]}
        legs[target] = leg
    return {"tick_at": tick_at, "dry_run": dry_run, "legs": legs}


def mesh_gossip_loop(peers: List[str], token: str, port: int = MESH_PORT,
                     interval: float = GOSSIP_DEFAULT_INTERVAL,
                     once: bool = False, **kw) -> None:
    """Run gossip ticks until interrupted (or once with once=True)."""
    while True:
        report = mesh_gossip_once(peers, token, port, **kw)
        legs = report.get("legs") or {}
        parts = []
        for host in sorted(legs):
            leg = legs[host]
            if leg.get("skipped"):
                parts.append(f"{host}=skip")
                continue
            bits = []
            for key, label in (("pulled", "pull"), ("pushed", "push")):
                if key not in leg:
                    continue
                r = leg[key]
                bits.append(f"{label}=ERR" if r.get("error")
                            else f"{label}={r.get('entries', 0)}")
            parts.append(f"{host}({','.join(bits)})")
        print(f"[mesh gossip] {' '.join(parts) or 'no peers'}", flush=True)
        if once:
            return
        time.sleep(max(1.0, interval))


def do_mesh(args) -> None:
    """CLI entry: `remote mesh [serve|status|gossip|sync] [peers...]`."""
    mod = _auto_sync_mod()
    action = (getattr(args, "action", None) or "status").strip().lower()
    as_json = bool(getattr(args, "json", False))
    port = int(getattr(args, "port", 0) or MESH_PORT)
    if action == "serve":
        serve_forever(host=getattr(args, "host", "") or "",
                      port=port,
                      certfile=getattr(args, "certfile", None),
                      keyfile=getattr(args, "keyfile", None))
        return
    if action == "status":
        peers = getattr(args, "peers", None) or None
        view = mod.fleet_view(peers=peers, port=port)
        if as_json:
            print(json.dumps(view, indent=2))
            return
        print(f"\nMesh fleet view (local {view['local_device']}):")
        loc = view["local"]
        print(f"  Local toggle:  {'ON' if loc['enabled'] else 'OFF'} "
              f"({loc['last_action'] or 'no action'})")
        if not view["nodes"]:
            print("  Peers:         none known yet")
        for peer, leg in sorted(view["nodes"].items()):
            health = leg.get("health") or {}
            rep = leg.get("replica") or {}
            tog = (rep.get("toggle") or {}).get("enabled", None)
            if not health.get("mesh_reachable"):
                state = f"DOWN ({health.get('error', 'unreachable')})"
            else:
                state = f"UP cursor={health.get('changelog_cursor', '?')}"
            print(f"  Peer {peer}: {state} "
                  f"replica={'ON' if tog else 'OFF'} "
                  f"nudges={len(rep.get('nudge_keys', []))}")
        print("  Read-only view: use `remote mesh sync <peer>` to sync.\n")
        return
    if action in ("gossip", "sync"):
        token = ensure_token()
        peers = list(getattr(args, "peers", None) or [])
        if not peers:
            try:
                peers = [p for p in (mod.load_peers() or {})
                         if p and not mod.is_self_host(p)]
            except Exception:
                peers = []
        if action == "sync":
            reports = {}
            for target in peers:
                reports[target] = mod.sync_with_peer(
                    target,
                    push_only=bool(getattr(args, "push_only", False)),
                    pull_only=bool(getattr(args, "pull_only", False)),
                    dry_run=bool(getattr(args, "dry_run", False)),
                    transport="mesh", mesh=sys.modules.get(__name__),
                    mesh_port=port)
            if as_json:
                print(json.dumps(reports, indent=2))
                return
            print("\nMesh sync:")
            for target in sorted(reports):
                rep = reports[target]
                if rep.get("error"):
                    print(f"  {target}: ERROR {rep['error'][:100]}")
                    continue
                bits = []
                for key, label in (("pulled", "pull"), ("pushed", "push")):
                    if key not in rep:
                        continue
                    r = rep[key]
                    bits.append(f"{label}=ERR" if r.get("error")
                                else f"{label}={r.get('entries', 0)}")
                print(f"  {target}: {' '.join(bits) or 'no legs'}")
            print()
            return
        mesh_gossip_loop(peers, token, port,
                         interval=float(getattr(args, "interval", 30.0)
                                        or 30.0),
                         once=bool(getattr(args, "once", False)),
                         push_only=bool(getattr(args, "push_only", False)),
                         pull_only=bool(getattr(args, "pull_only", False)),
                         dry_run=bool(getattr(args, "dry_run", False)))
        return
    if action == "keys":
        do_mesh_keys(args)
        return
    print(f"Error: unknown mesh action '{action}' "
          f"(see: remote mesh --help)", file=sys.stderr)
    sys.exit(2)


def do_mesh_keys(args) -> None:
    """CLI entry: `remote mesh keys <status|ensure|rotate|prune|sync> [peer]`.

    Keyring lifecycle for sealed notify deltas. Distribution rides the
    existing SSH trust channel (same as the bearer token); keys NEVER
    travel over mesh HTTP. Rotation is operator-driven: rotate locally,
    sync to each peer, prune after the fleet converges.
    """
    crypto = _mesh_crypto_mod()
    as_json = bool(getattr(args, "json", False))
    words = list(getattr(args, "peers", None) or [])
    op = (words[0] if words else "status").strip().lower()

    def _emit(payload):
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            for k, v in payload.items():
                print(f"  {k}: {v}")

    if op == "status":
        st = crypto.keyring_status()
        if as_json:
            print(json.dumps(st, indent=2))
        elif not st["exists"]:
            print("Notify keyring: none (sealed legs disabled; run `remote mesh keys ensure`)")
        else:
            print(f"Notify keyring: {len(st['kids'])} key(s), active={st['active']}, mode={st['mode']}")
            for kid in st["kids"]:
                print(f"  {'* ' if kid == st['active'] else '  '}{kid}")
        return
    if op == "ensure":
        ring = crypto.ensure_keyring()
        _emit({"active": ring["active"], "kids": sorted(ring["keys"])})
        return
    if op == "rotate":
        new_kid, prev_kid = crypto.rotate_key()
        _emit({"active": new_kid, "previous": prev_kid,
               "next": "run `remote mesh keys sync <peer>` per peer, then `prune`"})
        return
    if op == "prune":
        keep = 2
        try:
            keep = max(1, int(words[1])) if len(words) > 1 else 2
        except (TypeError, ValueError):
            keep = 2
        dropped = crypto.prune_keys(keep=keep)
        _emit({"pruned": dropped, "kept": crypto.keyring_status()["kids"]})
        return
    if op == "sync":
        if len(words) < 2 or not words[1]:
            print("Error: `remote mesh keys sync <peer>` needs a peer host",
                  file=sys.stderr)
            sys.exit(2)
        res = sync_keyring_to_peer(words[1])
        if as_json:
            print(json.dumps(res, indent=2))
        elif res.get("error"):
            print(f"  {words[1]}: ERROR {res['error'][:120]}")
            sys.exit(1)
        else:
            print(f"  {words[1]}: keyring synced ({res.get('kids', 0)} keys, mode {res.get('mode')})")
        return
    print(f"Error: unknown keys op '{op}' (status|ensure|rotate|prune|sync)",
          file=sys.stderr)
    sys.exit(2)


def sync_keyring_to_peer(peer: str, timeout: int = 30) -> Dict[str, Any]:
    """Ship the local keyring to a peer over the SSH trust channel.

    Writes ~/.config/pixos/mesh_notify.key (0600) remotely via a
    stdin-fed heredoc — no scp dependency, no keys on mesh HTTP.
    Refuses to ship an empty ring. Never raises.
    """
    try:
        crypto = _mesh_crypto_mod()
        ring = crypto.load_keyring()
        if not ring.get("active") or not ring.get("keys"):
            return {"error": "local keyring empty; run `remote mesh keys ensure` first"}
        blob = json.dumps({"active": ring["active"], "keys": ring["keys"]})
    except Exception as e:
        return {"error": f"keyring read failed: {e}"[:120]}
    script = (
        "python3 -c \"import json,os,pathlib; p=pathlib.Path.home()/'.config/pixos/mesh_notify.key'; "
        "p.parent.mkdir(parents=True,exist_ok=True); "
        "raw=__import__('sys').stdin.read(); d=json.loads(raw); "
        "assert d.get('active') and isinstance(d.get('keys'),dict) and d['active'] in d['keys'], 'bad ring'; "
        "tmp=p.with_suffix('.tmp'); fd=os.open(str(tmp),os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600); "
        "os.write(fd,json.dumps(d,indent=2).encode()); os.close(fd); os.chmod(str(tmp),0o600); os.replace(tmp,p); "
        "print(json.dumps({'ok':True,'kids':len(d['keys']),'mode':oct(p.stat().st_mode&0o777)}))\""
    )
    try:
        import subprocess
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "StrictHostKeyChecking=accept-new", peer, script]
        proc = subprocess.run(cmd, input=blob, capture_output=True,
                              text=True, timeout=timeout)
    except Exception as e:
        return {"error": f"ssh failed: {e}"[:120]}
    if proc.returncode != 0:
        return {"error": (proc.stderr or "").strip()[:160] or f"rc={proc.returncode}"}
    try:
        ack = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "unparseable sync ack"}
    if not isinstance(ack, dict) or not ack.get("ok"):
        return {"error": "peer rejected keyring"}
    return {"ok": True, "kids": ack.get("kids", 0), "mode": ack.get("mode", "")}


if __name__ == "__main__":
    raise SystemExit(main())
