#!/usr/bin/env python3
"""test_mesh_crypto.py - E2E delta encryption (XChaCha20-Poly1305, stdlib).

Primitive vectors come from RFC 8439 and draft-arciszewski-xchacha-03
(fetched 2026-11-04; A.5 cross-checked against the `cryptography`
package in both directions during development). Envelope/keyring tests
use REAL_HOME isolation like the other remote suites.
"""

import base64
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mesh_crypto as mc


class TestPrimitives(unittest.TestCase):
    def test_quarter_round_rfc8439_211(self):
        self.assertEqual(
            mc._quarter_round(0x11111111, 0x01020304, 0x9b8d6f43, 0x01234567),
            (0xea2a92f4, 0xcb1cf8ce, 0x4581472e, 0x5881c4bb))

    def test_chacha_block_rfc8439_232(self):
        blk = mc._chacha_block(bytes(range(32)), 1,
                               bytes.fromhex("000000090000004a00000000"))
        self.assertEqual(
            blk.hex(),
            "10f1e7e4d13b5915500fdd1fa32071c4"
            "c7d1f4c733c068030422aa9ac3d46c4e"
            "d2826446079faa0914c2d705d98b02a2"
            "b5129cd1de164eb9cbd083e8a2503c4e")

    def test_poly1305_rfc8439_252(self):
        key = bytes.fromhex(
            "85d6be7857556d337f4452fe42d506a8"
            "0103808afb0db2fd4abff6af4149f51b")
        mac = mc._poly1305_mac(b"Cryptographic Forum Research Group", key)
        self.assertEqual(mac.hex(), "a8061dc1305136c6c22b8baf0c0127a9")

    def test_aead_rfc8439_a5(self):
        key = bytes.fromhex(
            "1c9240a5eb55d38af333888604f6b5f0"
            "473917c1402b80099dca5cbc207075c0")
        nonce = bytes.fromhex("000000000102030405060708")
        aad = bytes.fromhex("f33388860000000000004e91")
        ct = bytes.fromhex(
            "64a0861575861af460f062c79be643bd"
            "5e805cfd345cf389f108670ac76c8cb2"
            "4c6cfc18755d43eea09ee94e382d26b0"
            "bdb7b73c321b0100d4f03b7f355894cf"
            "332f830e710b97ce98c8a84abd0b9481"
            "14ad176e008d33bd60f982b1ff37c855"
            "9797a06ef4f0ef61c186324e2b350638"
            "3606907b6a7c02b0f9f6157b53c867e4"
            "b9166c767b804d46a59b5216cde7a4e9"
            "9040c5a40433225ee282a1b0a06c523e"
            "af4534d7f83fa1155b0047718cbc546a"
            "0d072b04b3564eea1b422273f548271a"
            "0bb2316053fa76991955ebd63159434e"
            "cebb4e466dae5a1073a6727627097a10"
            "49e617d91d361094fa68f0ff77987130"
            "305beaba2eda04df997b714d6c6f2c29"
            "a6ad5cb4022b02709b")
        tag = bytes.fromhex("eead9d67890cbb22392336fea1851f38")
        pt = mc._aead_decrypt(key, nonce, ct + tag, aad)
        self.assertIsNotNone(pt)
        self.assertTrue(pt.startswith(b"Internet-Drafts are draft documents"))
        self.assertEqual(mc._aead_encrypt(key, nonce, pt, aad), ct + tag)
        bad = bytearray(ct + tag)
        bad[10] ^= 1
        self.assertIsNone(mc._aead_decrypt(key, nonce, bytes(bad), aad))

    def test_hchacha_draft_221(self):
        sub = mc._hchacha20(bytes(range(32)),
                            bytes.fromhex("000000090000004a0000000031415927"))
        self.assertEqual(sub.hex(),
                         "82413b4227b27bfed30e42508a877d73"
                         "a0f9e4d58a74a853c12ec41326d3ecdc")

    def test_xchacha_draft_a1(self):
        key = bytes(range(0x80, 0xA0))
        nonce = bytes.fromhex("404142434445464748494a4b4c4d4e4f5051525354555657")
        aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        pt = (b"Ladies and Gentlemen of the class of '99: If I could offer you "
              b"only one tip for the future, sunscreen would be it.")
        ct = bytes.fromhex(
            "bd6d179d3e83d43b9576579493c0e939"
            "572a1700252bfaccbed2902c21396cbb"
            "731c7f1b0b4aa6440bf3a82f4eda7e39"
            "ae64c6708c54c216cb96b72e1213b452"
            "2f8c9ba40db5d945b11b69b982c1bb9e"
            "3f3fac2bc369488f76b2383565d3fff9"
            "21f9664c97637da9768812f615c68b13"
            "b52e")
        tag = bytes.fromhex("c0875924c1c7987947deafd8780acf49")
        self.assertEqual(mc.xseal(key, nonce, pt, aad), ct + tag)
        self.assertEqual(mc.xopen(key, nonce, ct + tag, aad), pt)
        bad = bytearray(ct + tag)
        bad[-1] ^= 1
        self.assertIsNone(mc.xopen(key, nonce, bytes(bad), aad))
        self.assertIsNone(mc.xopen(key, nonce, ct + tag, b"wrong-aad"))


class TestEnvelope(unittest.TestCase):
    def test_round_trip(self):
        key = b"\x11" * 32
        entries = [{"kind": "notice", "action": "upsert", "key": "tp/a",
                    "payload": {"uuid": "a"}, "origin": "tp", "id": 1}]
        env = mc.seal_entries(entries, key, "k1")
        self.assertEqual(env["v"], 1)
        self.assertEqual(env["kid"], "k1")
        # Ciphertext reveals nothing about the payload.
        blob = env["nonce"] + env["ct"]
        self.assertNotIn("notice", blob)
        self.assertNotIn("tp/a", blob)
        out, kid = mc.open_envelope(dict(env), {"k1": key})
        self.assertEqual(kid, "k1")
        self.assertEqual(out, entries)

    def test_tamper_and_skew(self):
        key = b"\x22" * 32
        env = mc.seal_entries([{"a": 1}], key, "k1")
        tampered = dict(env)
        raw = bytearray(base64.urlsafe_b64decode(env["ct"]))
        raw[5] ^= 1
        tampered["ct"] = base64.urlsafe_b64encode(bytes(raw)).decode()
        out, reason = mc.open_envelope(tampered, {"k1": key})
        self.assertIsNone(out)
        self.assertIn("authentication", reason)
        out, reason = mc.open_envelope(dict(env), {"k2": b"\x33" * 32})
        self.assertIsNone(out)
        self.assertIn("unknown key", reason)
        out, reason = mc.open_envelope({"v": 99, "kid": "k1"}, {"k1": key})
        self.assertIsNone(out)
        self.assertIn("unsupported", reason)
        out, reason = mc.open_envelope({"v": 1, "kid": "k1", "nonce": "!!!",
                                        "ct": "!!!"}, {"k1": key})
        self.assertIsNone(out)
        out, reason = mc.open_envelope("nope", {"k1": key})
        self.assertIsNone(out)

    def test_nonce_randomness(self):
        key = b"\x44" * 32
        e1 = mc.seal_entries([{"a": 1}], key, "k1")
        e2 = mc.seal_entries([{"a": 1}], key, "k1")
        self.assertNotEqual(e1["nonce"], e2["nonce"])
        self.assertNotEqual(e1["ct"], e2["ct"])


class TestKeyring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mesh-crypto-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old_home = os.environ.get("REAL_HOME")
        os.environ["REAL_HOME"] = self.tmp
        self.addCleanup(self._restore_home)

    def _restore_home(self):
        if self.old_home is None:
            os.environ.pop("REAL_HOME", None)
        else:
            os.environ["REAL_HOME"] = self.old_home

    def test_ensure_creates_0600(self):
        ring = mc.ensure_keyring()
        self.assertTrue(ring["active"])
        self.assertIn(ring["active"], ring["keys"])
        mode = stat.S_IMODE(os.stat(mc.keyring_path()).st_mode)
        self.assertEqual(mode, 0o600)
        # Second ensure is stable (no rotation).
        self.assertEqual(mc.ensure_keyring()["active"], ring["active"])

    def test_rotate_keeps_overlap_and_prune(self):
        kid1, _ = mc.active_key()
        kid2, prev = mc.rotate_key()
        self.assertNotEqual(kid2, kid1)
        self.assertEqual(prev, kid1)
        keys = mc.all_keys()
        self.assertIn(kid1, keys)
        self.assertIn(kid2, keys)
        # Old-kid envelopes still open after rotation.
        env = mc.seal_entries([{"a": 1}], keys[kid1], kid1)
        out, _ = mc.open_envelope(env, mc.all_keys())
        self.assertEqual(out, [{"a": 1}])
        # Prune drops the old kid; its envelopes then fail closed.
        mc.prune_keys(keep=1)
        self.assertNotIn(kid1, mc.all_keys())
        out, reason = mc.open_envelope(env, mc.all_keys())
        self.assertIsNone(out)
        self.assertIn("unknown key", reason)

    def test_status_never_raises(self):
        st = mc.keyring_status()
        self.assertFalse(st["exists"])
        mc.ensure_keyring()
        st = mc.keyring_status()
        self.assertTrue(st["exists"])
        self.assertEqual(st["mode"], "0o600")
        self.assertEqual(len(st["kids"]), 1)


if __name__ == "__main__":
    unittest.main()
