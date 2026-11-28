#!/usr/bin/env python3
"""mesh_crypto.py - E2E delta encryption for the PiX OS mesh (stdlib only).

Pure-Python XChaCha20-Poly1305 (RFC 8439 chacha20poly1305 + the
draft-arciszewski XChaCha construction) with HKDF-SHA256 subkey
derivation. No third-party crypto: minimal edge nodes may lack the `cryptography`
package, and mesh/sync modules must stay stdlib-only for fleet-skewed
peers and the SSH-shipped apply script.

Envelope (v1):
  {"v": 1, "kid": "<key id>", "nonce": b64u(24B), "ct": b64u(ciphertext+tag)}

AAD = "pixos-mesh-delta-v1" || 0x00 || kid (binds ciphertext to key id
and envelope version). Keys are 32 random bytes; per-message nonces
are 24 random bytes (XChaCha: safe to randomize).

Keyring file (~/.config/pixos/mesh_notify.key, 0600, REAL_HOME-aware):
  {"active": "<kid>", "keys": {"<kid>": b64u(32B), ...}}

Rotation keeps the previous kid(s) decrypt-only for overlap; pruning
drops all but the newest N. Keyring distribution rides the existing
SSH trust channel (`remote mesh keys sync`), never mesh traffic.
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ENVELOPE_VERSION = 1
KEYRING_REL = ".config/pixos/mesh_notify.key"
KEY_BYTES = 32
NONCE_BYTES = 24
TAG_BYTES = 16
AAD_PREFIX = b"pixos-mesh-delta-v1\x00"


def _home() -> Path:
    real = os.environ.get("REAL_HOME")
    if real:
        return Path(real)
    return Path.home()


def keyring_path() -> Path:
    return _home() / KEYRING_REL


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s.encode("ascii"))


# ---------------------------------------------------------------------------
# ChaCha20 core (RFC 8439 section 2)
# ---------------------------------------------------------------------------

def _rotl(v: int, n: int) -> int:
    return ((v << n) & 0xFFFFFFFF) | (v >> (32 - n))


def _quarter_round(a: int, b: int, c: int, d: int):
    a = (a + b) & 0xFFFFFFFF
    d = _rotl(d ^ a, 16)
    c = (c + d) & 0xFFFFFFFF
    b = _rotl(b ^ c, 12)
    a = (a + b) & 0xFFFFFFFF
    d = _rotl(d ^ a, 8)
    c = (c + d) & 0xFFFFFFFF
    b = _rotl(b ^ c, 7)
    return a, b, c, d


def _chacha_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    """One 64-byte ChaCha20 block (RFC 8439 2.3 layout)."""
    consts = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)
    k = struct.unpack("<8I", key)
    state = [
        consts[0], consts[1], consts[2], consts[3],
        k[0], k[1], k[2], k[3], k[4], k[5], k[6], k[7],
        counter & 0xFFFFFFFF,
        struct.unpack("<I", nonce[0:4])[0],
        struct.unpack("<I", nonce[4:8])[0],
        struct.unpack("<I", nonce[8:12])[0],
    ]
    working = list(state)
    for _ in range(10):
        working[0], working[4], working[8], working[12] = _quarter_round(
            working[0], working[4], working[8], working[12])
        working[1], working[5], working[9], working[13] = _quarter_round(
            working[1], working[5], working[9], working[13])
        working[2], working[6], working[10], working[14] = _quarter_round(
            working[2], working[6], working[10], working[14])
        working[3], working[7], working[11], working[15] = _quarter_round(
            working[3], working[7], working[11], working[15])
        working[0], working[5], working[10], working[15] = _quarter_round(
            working[0], working[5], working[10], working[15])
        working[1], working[6], working[11], working[12] = _quarter_round(
            working[1], working[6], working[11], working[12])
        working[2], working[7], working[8], working[13] = _quarter_round(
            working[2], working[7], working[8], working[13])
        working[3], working[4], working[9], working[14] = _quarter_round(
            working[3], working[4], working[9], working[14])
    return struct.pack("<16I", *[((w + s) & 0xFFFFFFFF)
                                  for w, s in zip(working, state)])


def _hchacha20(key: bytes, nonce16: bytes) -> bytes:
    """HChaCha20 (RFC 8439 2.2): 32-byte subkey from 16-byte nonce."""
    consts = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)
    k = struct.unpack("<8I", key)
    n = struct.unpack("<4I", nonce16)
    state = [consts[0], consts[1], consts[2], consts[3],
             k[0], k[1], k[2], k[3], k[4], k[5], k[6], k[7],
             n[0], n[1], n[2], n[3]]
    working = list(state)
    for _ in range(10):
        working[0], working[4], working[8], working[12] = _quarter_round(
            working[0], working[4], working[8], working[12])
        working[1], working[5], working[9], working[13] = _quarter_round(
            working[1], working[5], working[9], working[13])
        working[2], working[6], working[10], working[14] = _quarter_round(
            working[2], working[6], working[10], working[14])
        working[3], working[7], working[11], working[15] = _quarter_round(
            working[3], working[7], working[11], working[15])
        working[0], working[5], working[10], working[15] = _quarter_round(
            working[0], working[5], working[10], working[15])
        working[1], working[6], working[11], working[12] = _quarter_round(
            working[1], working[6], working[11], working[12])
        working[2], working[7], working[8], working[13] = _quarter_round(
            working[2], working[7], working[8], working[13])
        working[3], working[4], working[9], working[14] = _quarter_round(
            working[3], working[4], working[9], working[14])
    out = working[0:4] + working[12:16]
    return struct.pack("<8I", *out)


# ---------------------------------------------------------------------------
# Poly1305 (RFC 8439 section 2.5)
# ---------------------------------------------------------------------------

def _poly1305_mac(msg: bytes, key32: bytes) -> bytes:
    r = int.from_bytes(key32[0:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(key32[16:32], "little")
    p = (1 << 130) - 5
    acc = 0
    for off in range(0, len(msg), 16):
        block = msg[off:off + 16]
        n = int.from_bytes(block, "little") + (1 << (8 * len(block)))
        acc = ((acc + n) * r) % p
    acc = (acc + s) % (1 << 128)
    return acc.to_bytes(16, "little")


def _aead_encrypt(key: bytes, nonce12: bytes, plaintext: bytes, aad: bytes) -> bytes:
    """ChaCha20-Poly1305 with a 12-byte nonce (RFC 8439 2.8)."""
    otk = _chacha_block(key, 0, nonce12)
    ct = bytearray()
    for i in range(0, len(plaintext), 64):
        ks = _chacha_block(key, 1 + i // 64, nonce12)
        chunk = plaintext[i:i + 64]
        ct += bytes(c ^ k for c, k in zip(chunk, ks))
    ct = bytes(ct)

    def _pad16(b: bytes) -> bytes:
        return b + (b"\x00" * ((-len(b)) % 16))
    mac_data = (_pad16(aad) + _pad16(ct)
                + struct.pack("<Q", len(aad)) + struct.pack("<Q", len(ct)))
    tag = _poly1305_mac(mac_data, otk[:32])
    return ct + tag


def _aead_decrypt(key: bytes, nonce12: bytes, ct_tag: bytes, aad: bytes) -> Optional[bytes]:
    if len(ct_tag) < TAG_BYTES:
        return None
    ct, tag = ct_tag[:-TAG_BYTES], ct_tag[-TAG_BYTES:]
    otk = _chacha_block(key, 0, nonce12)

    def _pad16(b: bytes) -> bytes:
        return b + (b"\x00" * ((-len(b)) % 16))
    mac_data = (_pad16(aad) + _pad16(ct)
                + struct.pack("<Q", len(aad)) + struct.pack("<Q", len(ct)))
    expect = _poly1305_mac(mac_data, otk[:32])
    if not hmac.compare_digest(expect, tag):
        return None
    pt = bytearray()
    for i in range(0, len(ct), 64):
        ks = _chacha_block(key, 1 + i // 64, nonce12)
        chunk = ct[i:i + 64]
        pt += bytes(c ^ k for c, k in zip(chunk, ks))
    return bytes(pt)


# ---------------------------------------------------------------------------
# XChaCha20-Poly1305 (draft-arciszewski): 24-byte nonces
# ---------------------------------------------------------------------------

def xseal(key: bytes, nonce24: bytes, plaintext: bytes, aad: bytes) -> bytes:
    """Encrypt with XChaCha20-Poly1305. Returns ciphertext+tag."""
    if len(key) != KEY_BYTES or len(nonce24) != NONCE_BYTES:
        raise ValueError("bad key/nonce length")
    subkey = _hchacha20(key, nonce24[:16])
    nonce12 = b"\x00\x00\x00\x00" + nonce24[16:]
    return _aead_encrypt(subkey, nonce12, plaintext, aad)


def xopen(key: bytes, nonce24: bytes, ct_tag: bytes, aad: bytes) -> Optional[bytes]:
    """Decrypt; None on auth failure. Never raises on adversarial input."""
    try:
        if len(key) != KEY_BYTES or len(nonce24) != NONCE_BYTES:
            return None
        subkey = _hchacha20(key, nonce24[:16])
        nonce12 = b"\x00\x00\x00\x00" + nonce24[16:]
        return _aead_decrypt(subkey, nonce12, ct_tag, aad)
    except Exception:
        return None


def hkdf_derive(master: bytes, kid: str, nbytes: int = KEY_BYTES) -> bytes:
    """HKDF-SHA256(master, info='pixos-mesh-delta' || kid)."""
    prk = hmac.new(b"\x00" * 32, master, hashlib.sha256).digest()
    info = b"pixos-mesh-delta\x00" + kid.encode("utf-8")
    out = b""
    t = b""
    counter = 1
    while len(out) < nbytes:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        out += t
        counter += 1
    return out[:nbytes]


# ---------------------------------------------------------------------------
# Envelope seal/open over delta entry lists
# ---------------------------------------------------------------------------

def seal_entries(entries: List[Dict[str, Any]], key: bytes, kid: str) -> Dict[str, Any]:
    """Seal a delta entry list into a v1 envelope dict."""
    raw = json.dumps(entries, separators=(",", ":")).encode("utf-8")
    nonce = secrets.token_bytes(NONCE_BYTES)
    aad = AAD_PREFIX + kid.encode("utf-8")
    return {
        "v": ENVELOPE_VERSION,
        "kid": kid,
        "nonce": _b64e(nonce),
        "ct": _b64e(xseal(key, nonce, raw, aad)),
    }


def open_envelope(env: Dict[str, Any], keys: Dict[str, bytes]) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """Open a v1 envelope. Returns (entries|None, kid-or-error).

    Unknown kid, bad version, b64 errors, and auth failures all yield
    (None, reason) — never partial plaintext, never raises.
    """
    try:
        if not isinstance(env, dict):
            return None, "envelope not an object"
        if env.get("v") != ENVELOPE_VERSION:
            return None, f"unsupported envelope v{env.get('v')!r}"
        kid = str(env.get("kid", "") or "")
        key = keys.get(kid)
        if key is None or len(key) != KEY_BYTES:
            return None, f"unknown key id {kid!r}"
        nonce = _b64d(str(env.get("nonce", "") or ""))
        ct = _b64d(str(env.get("ct", "") or ""))
        aad = AAD_PREFIX + kid.encode("utf-8")
        raw = xopen(key, nonce, ct, aad)
        if raw is None:
            return None, "authentication failed"
        entries = json.loads(raw.decode("utf-8"))
        if not isinstance(entries, list):
            return None, "payload not a list"
        return [e for e in entries if isinstance(e, dict)], kid
    except Exception as e:
        return None, f"envelope error: {e}"[:120]


# ---------------------------------------------------------------------------
# Keyring lifecycle
# ---------------------------------------------------------------------------

def load_keyring() -> Dict[str, Any]:
    path = keyring_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("keys"), dict):
            return {"active": str(data.get("active", "") or ""),
                    "keys": {str(k): str(v) for k, v in data["keys"].items()}}
    except (OSError, ValueError):
        pass
    return {"active": "", "keys": {}}


def save_keyring(data: Dict[str, Any]) -> None:
    path = keyring_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"active": data.get("active", ""),
                          "keys": data.get("keys", {})}, indent=2)
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(str(tmp), 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _new_kid() -> str:
    return "k" + secrets.token_hex(4) + f"-{int(time.time())}"


def ensure_keyring() -> Dict[str, Any]:
    """Load-or-create the keyring with one active key. Returns keyring dict."""
    ring = load_keyring()
    if ring["active"] and ring["active"] in ring["keys"]:
        try:
            if len(_b64d(ring["keys"][ring["active"]])) == KEY_BYTES:
                return ring
        except Exception:
            pass
    kid = _new_kid()
    ring["keys"][kid] = _b64e(secrets.token_bytes(KEY_BYTES))
    ring["active"] = kid
    save_keyring(ring)
    return ring


def active_key() -> Tuple[str, bytes]:
    """(kid, key_bytes) for the active key. Creates the keyring if needed."""
    ring = ensure_keyring()
    return ring["active"], _b64d(ring["keys"][ring["active"]])


def all_keys() -> Dict[str, bytes]:
    """All usable kid->key bytes (skips malformed entries). Never raises."""
    out: Dict[str, bytes] = {}
    try:
        for kid, b64 in load_keyring().get("keys", {}).items():
            try:
                raw = _b64d(b64)
            except Exception:
                continue
            if len(raw) == KEY_BYTES:
                out[str(kid)] = raw
    except Exception:
        pass
    return out


def rotate_key() -> Tuple[str, str]:
    """Generate a new active key, keeping the old for decrypt overlap.

    Returns (new_kid, prev_kid). Callers distribute the ring, then prune
    after the fleet converges. Never deletes.
    """
    ring = load_keyring()
    prev = ring.get("active", "")
    kid = _new_kid()
    ring.setdefault("keys", {})[kid] = _b64e(secrets.token_bytes(KEY_BYTES))
    ring["active"] = kid
    save_keyring(ring)
    return kid, prev


def prune_keys(keep: int = 2) -> List[str]:
    """Drop all but the newest `keep` kids (active always kept).

    Returns pruned kids. CAUTION: pruning a kid still in flight on some
    peer breaks that peer's decrypt until it receives the new ring.
    """
    ring = load_keyring()
    kids = sorted((ring.get("keys") or {}).keys())
    active = ring.get("active", "")
    ordered = sorted(kids, key=lambda k: (k != active, k))
    if len(ordered) <= keep:
        return []
    drop = [k for k in ordered[keep:] if k != active]
    for k in drop:
        ring["keys"].pop(k, None)
    save_keyring(ring)
    return drop


def keyring_status() -> Dict[str, Any]:
    """Operator view: active kid, kid count, file mode. Never raises."""
    try:
        ring = load_keyring()
        mode = oct(keyring_path().stat().st_mode & 0o777)
    except Exception:
        return {"active": "", "kids": [], "mode": "", "exists": False}
    return {"active": ring.get("active", ""),
            "kids": sorted((ring.get("keys") or {}).keys()),
            "mode": mode, "exists": True}
