#!/usr/bin/env python3
"""Tests for the lightweight MsgPack-RPC encoder/decoder."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import msgpack_rpc


class TestMsgPackRpc(unittest.TestCase):

    def test_primitive_roundtrip(self):
        cases = [
            None,
            True,
            False,
            0,
            1,
            42,
            -1,
            -32,
            -100,
            300,
            65535,
            70000,
            -70000,
            3.14159,
            "",
            "hello world",
            "🚀 Pixie ❯ Statusline",
            b"raw binary bytes",
            [1, 2, "three", True],
            {"key": "value", "count": 10, "nested": [False, None]},
        ]
        for val in cases:
            packed = msgpack_rpc.packb(val)
            unpacked = msgpack_rpc.unpackb(packed)
            if isinstance(val, float):
                self.assertAlmostEqual(val, unpacked, places=4)
            else:
                self.assertEqual(val, unpacked)

    def test_nvim_rpc_request_pack(self):
        req = [0, 1, "nvim_buf_set_lines", [0, 0, -1, False, ["line 1", "line 2"]]]
        packed = msgpack_rpc.packb(req)
        unpacked = msgpack_rpc.unpackb(packed)
        self.assertEqual(unpacked, req)

    def test_nvim_rpc_response_unpack(self):
        resp = [1, 1, None, "ok"]
        packed = msgpack_rpc.packb(resp)
        unpacked = msgpack_rpc.unpackb(packed)
        self.assertEqual(unpacked, resp)


if __name__ == "__main__":
    unittest.main()
