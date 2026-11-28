"""Lightweight pure-Python MsgPack serializer, deserializer, and Unix domain socket RPC client.

Zero external dependencies (uses standard library struct, io, and socket).
Supports Neovim MsgPack-RPC protocol:
- Request:      [0, msgid, method, params]
- Response:     [1, msgid, error, result]
- Notification: [2, method, params]
"""
from __future__ import annotations

import io
import os
import socket
import struct
import threading
from typing import Any, Dict, List, Optional, Tuple, Union


class MsgPackDecodeError(ValueError):
    pass


class MsgPackEncodeError(TypeError):
    pass


class ExtType:
    """MsgPack extension type (used by Neovim for Buffer, Window, Tabpage)."""

    def __init__(self, type_id: int, data: bytes):
        self.type_id = type_id
        self.data = data

    def as_int(self) -> int:
        n = len(self.data)
        if n == 1:
            return struct.unpack(">B", self.data)[0]
        elif n == 2:
            return struct.unpack(">H", self.data)[0]
        elif n == 4:
            return struct.unpack(">I", self.data)[0]
        return int.from_bytes(self.data, "big")

    def __int__(self) -> int:
        return self.as_int()

    def __index__(self) -> int:
        return self.as_int()

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, ExtType):
            return self.type_id == other.type_id and self.data == other.data
        return False

    def __hash__(self) -> int:
        return hash((self.type_id, self.data))

    def __repr__(self) -> str:
        return f"ExtType(type={self.type_id}, data={self.data!r})"


def packb(val: Any) -> bytes:
    """Pack Python object into MsgPack binary bytes."""
    buf = io.BytesIO()
    _pack_val(buf, val)
    return buf.getvalue()


def unpackb(data: bytes) -> Any:
    """Unpack MsgPack binary bytes into Python object."""
    buf = io.BytesIO(data)
    res = _unpack_val(buf)
    return res


def _pack_val(buf: io.BytesIO, val: Any) -> None:
    if val is None:
        buf.write(b"\xc0")
    elif isinstance(val, bool):
        buf.write(b"\xc3" if val else b"\xc2")
    elif isinstance(val, int):
        if val >= 0:
            if val < 0x80:
                buf.write(struct.pack(">B", val))
            elif val <= 0xFF:
                buf.write(b"\xcc" + struct.pack(">B", val))
            elif val <= 0xFFFF:
                buf.write(b"\xcd" + struct.pack(">H", val))
            elif val <= 0xFFFFFFFF:
                buf.write(b"\xce" + struct.pack(">I", val))
            else:
                buf.write(b"\xcf" + struct.pack(">Q", val))
        else:
            if val >= -32:
                buf.write(struct.pack(">b", val))
            elif val >= -128:
                buf.write(b"\xd0" + struct.pack(">b", val))
            elif val >= -32768:
                buf.write(b"\xd1" + struct.pack(">h", val))
            elif val >= -2147483648:
                buf.write(b"\xd2" + struct.pack(">i", val))
            else:
                buf.write(b"\xd3" + struct.pack(">q", val))
    elif isinstance(val, float):
        buf.write(b"\xcb" + struct.pack(">d", val))
    elif isinstance(val, str):
        encoded = val.encode("utf-8")
        n = len(encoded)
        if n < 32:
            buf.write(struct.pack(">B", 0xA0 | n) + encoded)
        elif n <= 0xFF:
            buf.write(b"\xd9" + struct.pack(">B", n) + encoded)
        elif n <= 0xFFFF:
            buf.write(b"\xda" + struct.pack(">H", n) + encoded)
        else:
            buf.write(b"\xdb" + struct.pack(">I", n) + encoded)
    elif isinstance(val, (bytes, bytearray)):
        n = len(val)
        if n <= 0xFF:
            buf.write(b"\xc4" + struct.pack(">B", n) + bytes(val))
        elif n <= 0xFFFF:
            buf.write(b"\xc5" + struct.pack(">H", n) + bytes(val))
        else:
            buf.write(b"\xc6" + struct.pack(">I", n) + bytes(val))
    elif isinstance(val, (list, tuple)):
        n = len(val)
        if n < 16:
            buf.write(struct.pack(">B", 0x90 | n))
        elif n <= 0xFFFF:
            buf.write(b"\xdc" + struct.pack(">H", n))
        else:
            buf.write(b"\xdd" + struct.pack(">I", n))
        for item in val:
            _pack_val(buf, item)
    elif isinstance(val, dict):
        n = len(val)
        if n < 16:
            buf.write(struct.pack(">B", 0x80 | n))
        elif n <= 0xFFFF:
            buf.write(b"\xde" + struct.pack(">H", n))
        else:
            buf.write(b"\xdf" + struct.pack(">I", n))
        for k, v in val.items():
            _pack_val(buf, k)
            _pack_val(buf, v)
    elif isinstance(val, ExtType):
        data = val.data
        n = len(data)
        if n == 1:
            buf.write(b"\xd4" + struct.pack(">b", val.type_id) + data)
        elif n == 2:
            buf.write(b"\xd5" + struct.pack(">b", val.type_id) + data)
        elif n == 4:
            buf.write(b"\xd6" + struct.pack(">b", val.type_id) + data)
        elif n == 8:
            buf.write(b"\xd7" + struct.pack(">b", val.type_id) + data)
        elif n == 16:
            buf.write(b"\xd8" + struct.pack(">b", val.type_id) + data)
        elif n <= 0xFF:
            buf.write(b"\xc7" + struct.pack(">B", n) + struct.pack(">b", val.type_id) + data)
        elif n <= 0xFFFF:
            buf.write(b"\xc8" + struct.pack(">H", n) + struct.pack(">b", val.type_id) + data)
        else:
            buf.write(b"\xc9" + struct.pack(">I", n) + struct.pack(">b", val.type_id) + data)
    else:
        raise MsgPackEncodeError(f"Unsupported MsgPack type: {type(val)}")


def _read_exact(buf: io.BytesIO, n: int) -> bytes:
    chunk = buf.read(n)
    if len(chunk) < n:
        raise MsgPackDecodeError(f"Unexpected EOF: expected {n} bytes, got {len(chunk)}")
    return chunk


def _unpack_val(buf: io.BytesIO) -> Any:
    b = buf.read(1)
    if not b:
        raise MsgPackDecodeError("Unexpected EOF reading prefix byte")
    code = b[0]

    # Positive fixint
    if code <= 0x7F:
        return code
    # Fixmap
    if (code & 0xF0) == 0x80:
        count = code & 0x0F
        return { _unpack_val(buf): _unpack_val(buf) for _ in range(count) }
    # Fixarray
    if (code & 0xF0) == 0x90:
        count = code & 0x0F
        return [ _unpack_val(buf) for _ in range(count) ]
    # Fixstr
    if (code & 0xE0) == 0xA0:
        length = code & 0x1F
        return _read_exact(buf, length).decode("utf-8", "replace")
    # Negative fixint
    if code >= 0xE0:
        return struct.unpack(">b", bytes([code]))[0]

    if code == 0xC0:
        return None
    if code == 0xC2:
        return False
    if code == 0xC3:
        return True

    # Binaries
    if code == 0xC4:
        length = struct.unpack(">B", _read_exact(buf, 1))[0]
        return _read_exact(buf, length)
    if code == 0xC5:
        length = struct.unpack(">H", _read_exact(buf, 2))[0]
        return _read_exact(buf, length)
    if code == 0xC6:
        length = struct.unpack(">I", _read_exact(buf, 4))[0]
        return _read_exact(buf, length)

    # Floats
    if code == 0xCA:
        return struct.unpack(">f", _read_exact(buf, 4))[0]
    if code == 0xCB:
        return struct.unpack(">d", _read_exact(buf, 8))[0]

    # Uints
    if code == 0xCC:
        return struct.unpack(">B", _read_exact(buf, 1))[0]
    if code == 0xCD:
        return struct.unpack(">H", _read_exact(buf, 2))[0]
    if code == 0xCE:
        return struct.unpack(">I", _read_exact(buf, 4))[0]
    if code == 0xCF:
        return struct.unpack(">Q", _read_exact(buf, 8))[0]

    # Ints
    if code == 0xD0:
        return struct.unpack(">b", _read_exact(buf, 1))[0]
    if code == 0xD1:
        return struct.unpack(">h", _read_exact(buf, 2))[0]
    if code == 0xD2:
        return struct.unpack(">i", _read_exact(buf, 4))[0]
    if code == 0xD3:
        return struct.unpack(">q", _read_exact(buf, 8))[0]

    # Strings
    if code == 0xD9:
        length = struct.unpack(">B", _read_exact(buf, 1))[0]
        return _read_exact(buf, length).decode("utf-8", "replace")
    if code == 0xDA:
        length = struct.unpack(">H", _read_exact(buf, 2))[0]
        return _read_exact(buf, length).decode("utf-8", "replace")
    if code == 0xDB:
        length = struct.unpack(">I", _read_exact(buf, 4))[0]
        return _read_exact(buf, length).decode("utf-8", "replace")

    # Arrays
    if code == 0xDC:
        count = struct.unpack(">H", _read_exact(buf, 2))[0]
        return [ _unpack_val(buf) for _ in range(count) ]
    if code == 0xDD:
        count = struct.unpack(">I", _read_exact(buf, 4))[0]
        return [ _unpack_val(buf) for _ in range(count) ]

    # Maps
    if code == 0xDE:
        count = struct.unpack(">H", _read_exact(buf, 2))[0]
        return { _unpack_val(buf): _unpack_val(buf) for _ in range(count) }
    if code == 0xDF:
        count = struct.unpack(">I", _read_exact(buf, 4))[0]
        return { _unpack_val(buf): _unpack_val(buf) for _ in range(count) }

    # Extension types
    if code == 0xD4:  # fixext 1
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, 1))
    if code == 0xD5:  # fixext 2
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, 2))
    if code == 0xD6:  # fixext 4
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, 4))
    if code == 0xD7:  # fixext 8
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, 8))
    if code == 0xD8:  # fixext 16
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, 16))
    if code == 0xC7:  # ext 8
        length = struct.unpack(">B", _read_exact(buf, 1))[0]
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, length))
    if code == 0xC8:  # ext 16
        length = struct.unpack(">H", _read_exact(buf, 2))[0]
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, length))
    if code == 0xC9:  # ext 32
        length = struct.unpack(">I", _read_exact(buf, 4))[0]
        t = struct.unpack(">b", _read_exact(buf, 1))[0]
        return ExtType(t, _read_exact(buf, length))

    raise MsgPackDecodeError(f"Unknown MsgPack byte 0x{code:02x}")


class NvimRpcClient:
    """Synchronous MsgPack-RPC client over Unix domain socket."""

    def __init__(self, socket_path: str, timeout: float = 3.0):
        self.socket_path = socket_path
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self._msg_id = 0
        self._lock = threading.Lock()

    def connect(self) -> bool:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            s.connect(self.socket_path)
            self.sock = s
            return True
        except Exception:
            self.sock = None
            return False

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def call(self, method: str, *args: Any) -> Any:
        """Call a remote Neovim API method synchronously. Returns result or raises."""
        with self._lock:
            if not self.sock:
                if not self.connect():
                    raise ConnectionError(f"Cannot connect to Neovim socket {self.socket_path}")

            self._msg_id += 1
            mid = self._msg_id
            payload = packb([0, mid, method, list(args)])
            assert self.sock is not None
            self.sock.sendall(payload)

            # Receive response loop
            buf = bytearray()
            while True:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise ConnectionError("Neovim closed RPC socket connection")
                buf.extend(chunk)
                try:
                    msg = unpackb(bytes(buf))
                    # Expected format: [1, mid, error, result]
                    if isinstance(msg, list) and len(msg) >= 4 and msg[0] == 1 and msg[1] == mid:
                        err = msg[2]
                        if err is not None:
                            raise RuntimeError(f"Neovim RPC error ({method}): {err}")
                        return msg[3]
                except MsgPackDecodeError:
                    continue

    def notify(self, method: str, *args: Any) -> None:
        """Send asynchronous RPC notification without waiting for reply."""
        with self._lock:
            if not self.sock and not self.connect():
                return
            assert self.sock is not None
            payload = packb([2, method, list(args)])
            try:
                self.sock.sendall(payload)
            except Exception:
                pass
