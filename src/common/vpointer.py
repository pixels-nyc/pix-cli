#!/usr/bin/env python3
"""Direct Wayland virtual-pointer/keyboard input for headless nori piloting.

Speaks zwlr_virtual_pointer_manager_v1 + zwp_virtual_keyboard_manager_v1 over
raw Wayland wire protocol (no pywayland dependency): absolute motion with
roundtrip barriers, buttons, and keymap-backed key events. Deterministic
where VNC input is timing-sensitive, and needs no server, port, or auth.

Importable (VPInput) and a CLI for the RPA layer:
  vpointer.py DISPLAY move X Y W H
  vpointer.py DISPLAY click X Y W H [BUTTON=1]
  vpointer.py DISPLAY drag X0 Y0 X1 Y1 W H [STEPS=12]
  vpointer.py DISPLAY key KEYCODE[:DOWN]   (evdev code; ESC=1)
  vpointer.py DISPLAY type TEXT            (latin-1 subset)
"""
from __future__ import annotations

import os
import socket
import struct
import sys
import time

BTN_LEFT = 0x110
BTN_MIDDLE = 0x112
BTN_RIGHT = 0x111

# Minimal xkb keymap: common keys + latin-1 letters for type(). The
# compositor validates it with libxkbcommon; keep it self-contained.
KEYMAP = """xkb_keymap {
\txkb_keycodes "rpa" {
\t\tminimum = 8; maximum = 255;
\t\t<ESC> = 1; <AE01> = 2; <AE02> = 3; <AE03> = 4; <AE04> = 5;
\t\t<AE05> = 6; <AE06> = 7; <AE07> = 8; <AE08> = 9; <AE09> = 10;
\t\t<AE10> = 11; <AE11> = 12; <AE12> = 13;
\t\t<BKSP> = 14; <TAB> = 15;
\t\t<AD01> = 16; <AD02> = 17; <AD03> = 18; <AD04> = 19; <AD05> = 20;
\t\t<AD06> = 21; <AD07> = 22; <AD08> = 23; <AD09> = 24; <AD10> = 25;
\t\t<AD11> = 26; <AD12> = 27; <RTRN> = 28;
\t\t<LCTL> = 29;
\t\t<AC01> = 30; <AC02> = 31; <AC03> = 32; <AC04> = 33; <AC05> = 34;
\t\t<AC06> = 35; <AC07> = 36; <AC08> = 37; <AC09> = 38; <AC10> = 39;
\t\t<AC11> = 40;
\t\t<LFSH> = 42;
\t\t<AB01> = 44; <AB02> = 45; <AB03> = 46; <AB04> = 47; <AB05> = 48;
\t\t<AB06> = 49; <AB07> = 50; <AB08> = 51; <AB09> = 52; <AB10> = 53;
\t\t<RTSH> = 54;
\t\t<SPCE> = 57;
\t\talias <AC00> = <CAPS>; <CAPS> = 58;
\t};
\txkb_types "rpa" { include "complete" };
\txkb_compat "rpa" { include "complete" };
\txkb_symbols "rpa" { include "pc+us" };
};
"""


class WL:
    def __init__(self, display: str):
        path = display if "/" in display else \
            f"/run/user/{os.getuid()}/{display}"
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(path)
        self.s.settimeout(5.0)
        self.buf = b""
        self.globals: dict = {}
        self.errors: list = []

    def send(self, oid: int, opcode: int, payload: bytes = b"") -> None:
        size = 8 + len(payload)
        self.s.sendall(struct.pack("<II", oid, (size << 16) | opcode)
                       + payload)

    def send_fd(self, oid: int, opcode: int, payload: bytes, fd: int) -> None:
        size = 8 + len(payload)
        hdr = struct.pack("<II", oid, (size << 16) | opcode)
        self.s.sendmsg([hdr + payload],
                       [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                         struct.pack("i", fd))])

    @staticmethod
    def u(n: int) -> bytes:
        return struct.pack("<I", n)

    @staticmethod
    def sstr(s: str) -> bytes:
        b = s.encode() + b"\x00"
        return struct.pack("<I", len(b)) + b + b"\x00" * (-len(b) % 4)

    def _fill(self, n: int) -> None:
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("wayland closed")
            self.buf += chunk

    def roundtrip(self) -> None:
        self.send(1, 0, self.u(3))  # display.sync -> callback id 3
        while True:
            self._fill(8)
            oid, hdr = struct.unpack("<II", self.buf[:8])
            size, opcode = hdr >> 16, hdr & 0xffff
            self._fill(size)
            msg = self.buf[8:size]
            self.buf = self.buf[size:]
            if oid == 1 and opcode == 0:  # display.error
                o, c = struct.unpack("<II", msg[:8])
                ln = struct.unpack("<I", msg[8:12])[0]
                err = (o, c, msg[12:12 + ln - 1].decode("utf8", "replace"))
                self.errors.append(err)
            elif oid == 2 and opcode == 0:  # registry.global
                name = struct.unpack("<I", msg[:4])[0]
                ln = struct.unpack("<I", msg[4:8])[0]
                iface = msg[8:8 + ln - 1].decode()
                off = 8 + ln + (-ln % 4)
                ver = struct.unpack("<I", msg[off:off + 4])[0]
                self.globals[iface] = (name, ver)
            elif oid == 3 and opcode == 0:  # callback.done
                return

    def bind(self, iface: str, newid: int) -> None:
        name, ver = self.globals[iface]
        self.send(2, 0, self.u(name) + self.sstr(iface) + self.u(ver)
                  + self.u(newid))

    def close(self) -> None:
        try:
            self.s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.s.close()


# evdev keycodes for type() (unshifted set + space/enter/tab/backspace)
_TYPEMAP = {}
for _i, _ch in enumerate("1234567890"):
    _TYPEMAP[_ch] = 2 + _i
for _i, _ch in enumerate("qwertyuiop"):
    _TYPEMAP[_ch] = 16 + _i
for _i, _ch in enumerate("asdfghjkl"):
    _TYPEMAP[_ch] = 30 + _i
for _i, _ch in enumerate("zxcvbnm"):
    _TYPEMAP[_ch] = 44 + _i
_TYPEMAP.update({" ": 57, "\n": 28, "\t": 15, "\b": 14, "-": 12, "=": 13,
                 "[": 26, "]": 27, ";": 39, "'": 40, ",": 51, ".": 52,
                 "/": 53})


class VPInput:
    """Virtual pointer (+keyboard) on one Wayland display."""

    def __init__(self, display: str, width: int, height: int,
                 with_kbd: bool = True):
        self.wl = WL(display)
        self.width = width
        self.height = height
        self._t = 1000
        wl = self.wl
        wl.send(1, 1, wl.u(2))  # get_registry
        wl.roundtrip()
        if "zwlr_virtual_pointer_manager_v1" not in wl.globals:
            raise RuntimeError("compositor lacks virtual-pointer")
        # NOTE: object ids must be allocated sequentially (4,5,6..); the
        # server kills clients that skip ahead (e.g. first bind as id 8).
        wl.bind("wl_seat", 4)
        wl.bind("zwlr_virtual_pointer_manager_v1", 5)
        wl.send(5, 0, wl.u(4) + wl.u(6))  # create_virtual_pointer(seat, 6)
        if with_kbd and "zwp_virtual_keyboard_manager_v1" in wl.globals:
            wl.bind("zwp_virtual_keyboard_manager_v1", 7)
            wl.send(7, 0, wl.u(4) + wl.u(8))  # create_virtual_keyboard
            self._kbd = True
            self._upload_keymap()
        else:
            self._kbd = False
        wl.roundtrip()
        if wl.errors:
            raise RuntimeError(f"wayland errors: {wl.errors}")

    def _tick(self) -> int:
        self._t += 50
        return self._t

    def _upload_keymap(self) -> None:
        data = KEYMAP.encode() + b"\x00"
        fd = os.memfd_create("rpa-keymap")
        try:
            os.write(fd, data)
            # keymap(format=1 xkb v1, fd, size)
            self.wl.send_fd(8, 0, self.wl.u(1) + self.wl.u(len(data)), fd)
        finally:
            os.close(fd)

    def move(self, x: int, y: int) -> None:
        wl = self.wl
        wl.send(6, 1, wl.u(self._tick()) + wl.u(x) + wl.u(y)
                  + wl.u(self.width) + wl.u(self.height))
        wl.send(6, 4)  # frame
        wl.roundtrip()

    def button(self, code: int, pressed: bool) -> None:
        wl = self.wl
        wl.send(6, 2, wl.u(self._tick()) + wl.u(code)
                  + wl.u(1 if pressed else 0))
        wl.send(6, 4)
        wl.roundtrip()

    def click(self, x: int, y: int, button: int = BTN_LEFT,
              dwell: float = 0.15) -> None:
        self.move(x, y)
        time.sleep(0.1)
        self.button(button, True)
        time.sleep(dwell)
        self.button(button, False)
        time.sleep(0.1)

    def drag(self, x0: int, y0: int, x1: int, y1: int,
             steps: int = 12, hold: float = 0.3) -> None:
        self.move(x0, y0)
        time.sleep(hold)
        self.button(BTN_LEFT, True)
        time.sleep(hold)
        for i in range(1, steps + 1):
            t = i / steps
            self.move(int(x0 + (x1 - x0) * t), int(y0 + (y1 - y0) * t))
            time.sleep(0.03)
        time.sleep(0.2)
        self.button(BTN_LEFT, False)

    def key(self, code: int, down: bool) -> None:
        if not self._kbd:
            raise RuntimeError("compositor lacks virtual-keyboard")
        self.wl.send(8, 1, self.wl.u(self._tick()) + self.wl.u(code)
                       + self.wl.u(1 if down else 0))
        self.wl.roundtrip()

    def type_text(self, text: str, gap: float = 0.03) -> None:
        for ch in text.lower():
            if ch in _TYPEMAP:
                self.key(_TYPEMAP[ch], True)
                self.key(_TYPEMAP[ch], False)
                time.sleep(gap)

    def close(self) -> None:
        self.wl.close()


def main(argv: list) -> int:
    if len(argv) < 3:
        print("usage: vpointer.py DISPLAY CMD ...")
        return 2
    display = argv[1]
    cmd, args = argv[2], argv[3:]
    if cmd in ("move", "click", "drag"):
        w, h = int(args[-2]), int(args[-1])
        vpi = VPInput(display, w, h)
    else:
        vpi = VPInput(display, 1920, 1200)
    try:
        if cmd == "move":
            vpi.move(int(args[0]), int(args[1]))
        elif cmd == "click":
            vpi.click(int(args[0]), int(args[1]),
                      int(args[2]) if len(args) > 4 else BTN_LEFT)
        elif cmd == "drag":
            vpi.drag(*[int(a) for a in args[:4]],
                     steps=int(args[4]) if len(args) > 6 else 12)
        elif cmd == "key":
            for spec in args:
                code, _, st = spec.partition(":")
                vpi.key(int(code, 0), st != "0")
        elif cmd == "type":
            vpi.type_text(" ".join(args))
        else:
            print(f"unknown cmd {cmd}")
            return 2
        if vpi.wl.errors:
            print(f"wayland errors: {vpi.wl.errors}")
            return 1
        print("OK", flush=True)
        return 0
    finally:
        vpi.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
