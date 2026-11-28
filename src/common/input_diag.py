#!/usr/bin/env python3
"""input_diag.py — PiX OS shared evdev/libinput diagnostics library.

Small, dependency-light helpers reused by `device doctor`, `pix-touch doctor`,
`keyd doctor`, and the inputwatch background logger. Only `evdev` is optional:
every entry point degrades to a structured skip when it (or libinput, or a
device node) is absent, so headless/container nodes report cleanly instead of
crashing.

Entry points:
    find_touchpads() / find_keyboards() / find_touchscreens() / find_pointers()
    device_holders(node) -> list of PIDs with the node open (via /proc scan)
    mt_slot_state(node) -> {"slots","active","tracking_ids"} via EVIOCGMTSLOTS
    pressed_keys(node) -> list of active key/button code names
    try_grab(node) -> (free: bool, holder_hint: str|None)
    libinput_device_summary() -> parsed `libinput list-devices` blocks
    kernel_input_errors() -> journalctl/dmesg i2c/HID/input error lines
    keyboard_chain() / touchscreen_chain() / pointer_chain() -> chain records
    touchpad_snapshot() / keyboard_snapshot() / touchscreen_snapshot() / pointer_snapshot()
    summarize_chain() / all_chain_summaries() -> one-line health rollups

All helpers return plain data; CLI formatting lives in the callers.
"""

from __future__ import annotations

import fcntl
import glob
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import evdev  # type: ignore
    from evdev import ecodes  # type: ignore
    HAS_EVDEV = True
except ImportError:
    evdev = None  # type: ignore
    ecodes = None  # type: ignore
    HAS_EVDEV = False

PROC_INPUT_DEVICES = Path("/proc/bus/input/devices")

# ioctl request builders (mirrors <linux/input.h> _IOR/_IOC macros)
_IOC_READ = 2


def _ior(type_char: str, nr: int, size: int) -> int:
    return (_IOC_READ << 30) | (size << 16) | (ord(type_char) << 8) | nr


EVIOCGABS_BASE = 0x40
EVIOCGBIT_BASE = 0x20
EV_KEY_BIT = 0x18  # EVIOCGBIT(EV_KEY, len)
EVIOCGMTSLOTS = 0x0A

ABS_MT_SLOT = 0x2F
ABS_MT_TRACKING_ID = 0x39


# --------------------------------------------------------------------------
# Device discovery (pure /proc parsing, no evdev needed)
# --------------------------------------------------------------------------

def parse_proc_input_devices(path: Path = PROC_INPUT_DEVICES) -> List[Dict[str, Any]]:
    """Parse /proc/bus/input/devices into structured records."""
    records: List[Dict[str, Any]] = []
    try:
        content = path.read_text(errors="ignore")
    except OSError:
        return records
    for block in content.strip().split("\n\n"):
        name_m = re.search(r'N:\s+Name="([^"]+)"', block)
        if not name_m:
            continue
        handlers_m = re.search(r"H:\s+Handlers=([^\n]+)", block)
        phys_m = re.search(r"P:\s+Phys=([^\n]+)", block)
        sysfs_m = re.search(r"S:\s+Sysfs=([^\n]+)", block)
        handlers = handlers_m.group(1).split() if handlers_m else []
        records.append({
            "name": name_m.group(1),
            "handlers": handlers,
            "event": next((h for h in handlers if h.startswith("event")), None),
            "phys": phys_m.group(1).strip() if phys_m else "",
            "sysfs": sysfs_m.group(1).strip() if sysfs_m else "",
        })
    return records


def is_touchpad_record(rec: Dict[str, Any]) -> bool:
    name = rec.get("name", "").lower()
    return ("touchpad" in name or "trackpad" in name) and "virtual" not in name


def find_touchpads(path: Path = PROC_INPUT_DEVICES) -> List[Dict[str, Any]]:
    """Return physical touchpad records with resolved /dev/input nodes."""
    pads = []
    for rec in parse_proc_input_devices(path):
        if not is_touchpad_record(rec):
            continue
        node = f"/dev/input/{rec['event']}" if rec.get("event") else None
        pads.append({
            "name": rec["name"],
            "node": node,
            "phys": rec.get("phys", ""),
            "sysfs": rec.get("sysfs", ""),
        })
    return pads


def find_touch_devices(path: Path = PROC_INPUT_DEVICES) -> List[Dict[str, Any]]:
    """Touchscreens + touchpads (physical only) for padwatch-style tooling."""
    out = []
    for rec in parse_proc_input_devices(path):
        name = rec.get("name", "").lower()
        if "virtual" in name or "helper" in name or "ydotool" in name or "keyd" in name:
            continue
        if any(k in name for k in ("finger", "touchscreen", "touchpad", "trackpad", "multitouch", "synaptics")):
            out.append({
                "name": rec["name"],
                "node": f"/dev/input/{rec['event']}" if rec.get("event") else None,
            })
    return out


def _rec_node(rec: Dict[str, Any]) -> Optional[str]:
    return f"/dev/input/{rec['event']}" if rec.get("event") else None


def _is_virtual_name(name_lower: str) -> bool:
    return any(k in name_lower for k in ("virtual", "helper", "ydotool", "fake",
                                         "remapped", "tinytask", "pixos-macro"))


#: Keyboard-class devices keyd intentionally ignores (single-purpose
#: switches/buttons with no remappable keys). Excluded from the "held by
#: keyd" health expectation — but still listed in chain snapshots.
KEYD_IGNORED_KEYBOARDS = ("sleep button", "lid switch", "power button",
                          "video bus", "hid switches")

#: Remappable keyboards keyd is expected to grab.
KEYD_GRABBABLE_KEYBOARDS = ("translated set", "extra buttons", "hid events",
                            "keyboard")


def find_keyboards(path: Path = PROC_INPUT_DEVICES) -> List[Dict[str, Any]]:
    """Physical keyboards (AT, ThinkPad Extra Buttons, HID) + keyd virtuals.

    Each record carries "role": "physical" | "keyd-virtual" | "other-virtual",
    and physical records carry "keyd_expected": True when keyd should grab it
    (remappable keyboards; power/lid/sleep/video/switch nodes are skipped by
    keyd by design).
    """
    out = []
    for rec in parse_proc_input_devices(path):
        name = rec.get("name", "")
        lower = name.lower()
        is_kb = ("keyboard" in lower or "translated set" in lower
                 or "extra buttons" in lower or "hid switches" in lower
                 or "hid events" in lower or "video bus" in lower
                 or "sleep button" in lower or "power button" in lower
                 or "lid switch" in lower)
        if not is_kb:
            continue
        if "keyd virtual keyboard" in lower:
            role = "keyd-virtual"
        elif _is_virtual_name(lower):
            role = "other-virtual"
        else:
            role = "physical"
        entry = {"name": name, "node": _rec_node(rec), "role": role,
                 "phys": rec.get("phys", ""), "sysfs": rec.get("sysfs", "")}
        if role == "physical":
            entry["keyd_expected"] = (
                any(k in lower for k in KEYD_GRABBABLE_KEYBOARDS)
                and not any(k in lower for k in KEYD_IGNORED_KEYBOARDS))
        out.append(entry)
    return out


def find_touchscreens(path: Path = PROC_INPUT_DEVICES) -> List[Dict[str, Any]]:
    """Physical touchscreens + their remapper virtuals.

    Each record carries "role": "physical" | "remap-virtual".
    """
    out = []
    for rec in parse_proc_input_devices(path):
        name = rec.get("name", "")
        lower = name.lower()
        is_ts = (("finger" in lower or "touchscreen" in lower or "multitouch" in lower)
                 and "touchpad" not in lower and "trackpad" not in lower)
        if not is_ts:
            continue
        role = "remap-virtual" if "virtual" in lower else "physical"
        out.append({"name": name, "node": _rec_node(rec), "role": role,
                    "phys": rec.get("phys", ""), "sysfs": rec.get("sysfs", "")})
    return out


#: Pointer nodes grabbed by PiX OS daemons by design (mirrors the
#: keyd_expected semantics): the overview-scroll daemon grabs physical
#: mice with BTN_RIGHT+REL, and wacom-remap grabs the TrackPoint.
POINTER_GRABBED_BY_DESIGN = ("trackpoint",)


def find_pointers(path: Path = PROC_INPUT_DEVICES) -> List[Dict[str, Any]]:
    """Mice, trackpoints, and virtual pointers (roles like keyboards).

    Physical records carry "grab_expected": True when a PiX OS daemon
    should hold the node (TrackPoint -> wacom-remap; physical mice with
    right-button+relative axes -> overview-scroll daemon).
    """
    out = []
    for rec in parse_proc_input_devices(path):
        name = rec.get("name", "")
        lower = name.lower()
        is_ptr = ("mouse" in lower or "trackpoint" in lower or "pointer" in lower)
        if not is_ptr:
            continue
        if "keyd virtual pointer" in lower:
            role = "keyd-virtual"
        elif _is_virtual_name(lower):
            role = "other-virtual"
        else:
            role = "physical"
        entry = {"name": name, "node": _rec_node(rec), "role": role,
                 "phys": rec.get("phys", ""), "sysfs": rec.get("sysfs", "")}
        if role == "physical":
            entry["grab_expected"] = (
                any(k in lower for k in POINTER_GRABBED_BY_DESIGN)
                or ("mouse" in lower and "virtual" not in lower))
        out.append(entry)
    return out


def classify_device(name: str) -> str:
    """Best-effort device class for logger/watch routing.

    Order matters: functional-role keywords (mouse/keyboard in helper
    names) win over the vendor line ("stylus"/"pen"), so remapper
    helpers route to the worker matching what they emit.
    """
    lower = name.lower()
    if "touchpad" in lower or "trackpad" in lower:
        return "touchpad"
    if ("finger" in lower or "touchscreen" in lower or "multitouch" in lower) \
            and "touchpad" not in lower and "trackpad" not in lower:
        return "touchscreen"
    if "trackpoint" in lower:
        return "trackpoint"
    if "mouse" in lower or "pointer" in lower:
        return "mouse"
    if ("keyboard" in lower or "translated set" in lower or "extra buttons" in lower
            or "hid switches" in lower or "button" in lower or "lid switch" in lower
            or "video bus" in lower):
        return "keyboard"
    if "pen" in lower or "stylus" in lower:
        return "pen"
    return "other"


def find_input_devices(device_class: Optional[str] = None,
                       path: Path = PROC_INPUT_DEVICES) -> List[Dict[str, Any]]:
    """All input devices, optionally filtered by classify_device() class."""
    out = []
    for rec in parse_proc_input_devices(path):
        cls = classify_device(rec.get("name", ""))
        if device_class and cls != device_class:
            continue
        out.append({"name": rec["name"], "node": _rec_node(rec), "class": cls,
                    "phys": rec.get("phys", ""), "sysfs": rec.get("sysfs", "")})
    return out


# --------------------------------------------------------------------------
# Open-handle / grab inventory (no evdev needed)
# --------------------------------------------------------------------------

def device_holders(node: str) -> List[int]:
    """PIDs holding `node` open, via a bounded /proc fd scan."""
    try:
        target = os.path.realpath(node)
    except OSError:
        return []
    holders: List[int] = []
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return []
    for pid in pids:
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    if os.path.realpath(f"/proc/{pid}/fd/{fd}") == target:
                        holders.append(int(pid))
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return sorted(holders)


def pid_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return "?"


def try_grab(node: str) -> Tuple[Optional[bool], str]:
    """Probe whether `node` is EVIOCGRAB-held. Returns (free, detail).

    free=None when the probe itself cannot run (no evdev / no access).
    A successful grab is immediately released.
    """
    if not HAS_EVDEV:
        return None, "evdev unavailable"
    try:
        dev = evdev.InputDevice(node)
    except OSError as e:
        return None, f"cannot open: {e.strerror or e}"
    try:
        dev.grab()
    except OSError as e:
        if e.errno == 16:  # EBUSY
            holders = [f"{p}({pid_comm(p)})" for p in device_holders(node)]
            return False, f"grabbed; holders: {', '.join(holders) or 'unknown'}"
        return None, f"grab probe error: {e}"
    except Exception as e:  # noqa: BLE001 - probe must never raise
        return None, f"grab probe error: {e}"
    try:
        dev.ungrab()
    except OSError:
        pass
    try:
        dev.close()
    except OSError:
        pass
    return True, "free"


# --------------------------------------------------------------------------
# Kernel input state (evdev ioctls; evdev-gated)
# --------------------------------------------------------------------------

def mt_slot_state(node: str) -> Optional[Dict[str, Any]]:
    """Read multitouch slot occupancy via EVIOCGMTSLOTS. None if unavailable."""
    if not HAS_EVDEV:
        return None
    try:
        fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        # EVIOCGABS(ABS_MT_SLOT) -> max slot index
        buf = struct.pack("iiiiii", 0, 0, 0, 0, 0, 0)
        try:
            out = fcntl.ioctl(fd, _ior("E", EVIOCGABS_BASE + ABS_MT_SLOT, 24), buf)
        except OSError:
            return None
        _, _, maxv, _, _, _ = struct.unpack("iiiiii", out)
        nslots = maxv + 1
        size = 4 + 4 * nslots
        req = _ior("E", EVIOCGMTSLOTS, size)
        buf = struct.pack("i", ABS_MT_TRACKING_ID) + b"\x00" * (4 * nslots)
        try:
            out = fcntl.ioctl(fd, req, buf)
        except OSError:
            return None
        vals = struct.unpack("i" + "i" * nslots, out)[1:]
        active = [i for i, t in enumerate(vals) if t != -1]
        return {"slots": nslots, "active": len(active),
                "active_slots": active, "tracking_ids": list(vals)}
    finally:
        os.close(fd)


def _key_name(code: int) -> str:
    if HAS_EVDEV:
        try:
            raw = evdev.ecodes.keys[code]
            # keys[] may be an alias tuple, e.g. ('BTN_LEFT','BTN_MOUSE').
            if isinstance(raw, (list, tuple)):
                return str(raw[0])
            return str(raw)
        except KeyError:
            pass
    return f"code_{code}"


def pressed_keys(node: str) -> Optional[List[str]]:
    """Names of currently-pressed keys/buttons on `node`. None if unavailable."""
    try:
        fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        try:
            out = fcntl.ioctl(fd, _ior("E", EV_KEY_BIT, 96), b"\x00" * 96)
        except OSError:
            return None
        bits = struct.unpack("96B", out)
        return [_key_name(i) for i in range(768) if bits[i // 8] & (1 << (i % 8))]
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# libinput + kernel log summaries (subprocess-gated)
# --------------------------------------------------------------------------

def libinput_device_summary() -> Dict[str, Any]:
    """Parse `libinput list-devices` touchpad blocks. Empty dict if unavailable."""
    if not shutil.which("libinput"):
        return {"available": False, "reason": "libinput binary not found"}
    try:
        proc = subprocess.run(["libinput", "list-devices"], capture_output=True,
                              text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return {"available": False, "reason": str(e)}
    devices: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in proc.stdout.splitlines():
        if line.startswith("Device:"):
            current = {"name": line.split(":", 1)[1].strip()}
            devices.append(current)
        elif current is not None and ":" in line:
            k, v = line.split(":", 1)
            k = k.strip().lower().replace("-", "_").replace(" ", "_")
            if k in ("kernel", "size", "capabilities", "tap_to_click",
                     "scroll_methods", "click_methods", "disable_w_typing",
                     "disable_w_trackpointing", "seat", "group"):
                current[k] = v.strip()
    for d in devices:
        d["class"] = classify_device(d.get("name", ""))
    pads = [d for d in devices if d["class"] == "touchpad"]
    return {"available": True, "touchpads": pads, "devices": devices,
            "device_count": len(devices)}


def kernel_input_errors(limit: int = 15) -> List[str]:
    """Recent kernel i2c/HID/input error lines. Empty when none or unavailable."""
    lines: List[str] = []
    cmds = [
        ["journalctl", "-k", "-b", "--no-pager", "-p", "warning"],
        ["dmesg", "-l", "warn,err,crit,alert,emerg"],
    ]
    blob = ""
    for cmd in cmds:
        if not shutil.which(cmd[0]):
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if proc.returncode == 0 and proc.stdout.strip():
                blob = proc.stdout
                break
        except (OSError, subprocess.SubprocessError):
            continue
    if not blob:
        return lines
    want = re.compile(r"i2c|hid|elan|synaptics|alps|input|touchpad|trackpad|multitouch", re.I)
    for line in blob.splitlines():
        if want.search(line):
            lines.append(line.strip())
    return lines[-limit:]


# --------------------------------------------------------------------------
# Session snapshot: one structured record for logs / fleet reports
# --------------------------------------------------------------------------

def _node_state(node: Optional[str], want_slots: bool = False) -> Dict[str, Any]:
    """Per-node grab/holder/pressed (+optional MT slot) state. Never raises."""
    if not node:
        return {"node": None, "grab_free": None, "grab_detail": "no node",
                "holders": [], "pressed": None,
                **({"mt_slots": None} if want_slots else {})}
    try:
        free, grab_detail = try_grab(node)
    except Exception as e:  # noqa: BLE001 - snapshot must never raise
        free, grab_detail = None, f"probe failed: {e}"
    try:
        holders = [f"{p}({pid_comm(p)})" for p in device_holders(node)]
    except Exception:  # noqa: BLE001
        holders = []
    try:
        pressed = pressed_keys(node)
    except Exception:  # noqa: BLE001
        pressed = None
    entry: Dict[str, Any] = {"node": node, "grab_free": free,
                             "grab_detail": grab_detail, "holders": holders,
                             "pressed": pressed}
    if want_slots:
        try:
            entry["mt_slots"] = mt_slot_state(node)
        except Exception:  # noqa: BLE001
            entry["mt_slots"] = None
    return entry


def touchpad_snapshot() -> Dict[str, Any]:
    """Structured snapshot of every physical touchpad for logging/support."""
    pads = []
    for pad in find_touchpads():
        entry = {"name": pad["name"], **_node_state(pad.get("node"), want_slots=True)}
        pads.append(entry)
    return {
        "touchpads": pads,
        "evdev": HAS_EVDEV,
        "libinput": libinput_device_summary(),
        "kernel_errors": kernel_input_errors(),
    }


def libinput_entry_for(devices: List[Dict[str, Any]], node: Optional[str]) -> Optional[Dict[str, Any]]:
    """Find the libinput list-devices block matching an evdev node."""
    if not node:
        return None
    for d in devices:
        if d.get("kernel") == node:
            return d
    return None


def keyboard_chain(path: Path = PROC_INPUT_DEVICES) -> Dict[str, Any]:
    """Physical keyboard(s) -> keyd grab -> keyd virtual keyboard chain.

    The healthy shape: physical node(s) grab-HELD by keyd, keyd virtual
    keyboard node present and FREE, both visible to libinput.
    """
    kbs = find_keyboards(path)
    physical = [k for k in kbs if k["role"] == "physical"]
    vkb = next((k for k in kbs if k["role"] == "keyd-virtual"), None)
    libin = libinput_device_summary()
    libdevs = libin.get("devices", []) if libin.get("available") else []

    phys_entries = []
    for k in physical:
        st = _node_state(k.get("node"))
        st["name"] = k["name"]
        st["keyd_expected"] = k.get("keyd_expected", True)
        st["libinput"] = libinput_entry_for(libdevs, k.get("node"))
        phys_entries.append(st)
    vkb_entry = None
    if vkb:
        vkb_entry = {"name": vkb["name"], **_node_state(vkb.get("node"))}
        vkb_entry["libinput"] = libinput_entry_for(libdevs, vkb.get("node"))
    return {
        "physical": phys_entries,
        "keyd_virtual": vkb_entry,
        "evdev": HAS_EVDEV,
        "libinput_available": libin.get("available", False),
        "kernel_errors": kernel_input_errors(),
    }


def keyboard_snapshot() -> Dict[str, Any]:
    """Alias: keyboard chain snapshot for logging/support."""
    return keyboard_chain()


def touchscreen_chain(path: Path = PROC_INPUT_DEVICES) -> Dict[str, Any]:
    """Physical touchscreen -> remapper grab -> virtual touchscreen chain.

    The healthy shape: physical node grab-HELD by the remapper
    (wacom-remap), virtual node present and FREE, compositor mapping the
    virtual node to an output (see compositor touch config).
    """
    tss = find_touchscreens(path)
    physical = [t for t in tss if t["role"] == "physical"]
    virtuals = [t for t in tss if t["role"] == "remap-virtual"]
    libin = libinput_device_summary()
    libdevs = libin.get("devices", []) if libin.get("available") else []

    def _entry(t: Dict[str, Any]) -> Dict[str, Any]:
        st = _node_state(t.get("node"), want_slots=True)
        st["name"] = t["name"]
        st["libinput"] = libinput_entry_for(libdevs, t.get("node"))
        return st

    return {
        "physical": [_entry(t) for t in physical],
        "virtual": [_entry(t) for t in virtuals],
        "evdev": HAS_EVDEV,
        "libinput_available": libin.get("available", False),
        "kernel_errors": kernel_input_errors(),
    }


def touchscreen_snapshot() -> Dict[str, Any]:
    """Alias: touchscreen chain snapshot for logging/support."""
    return touchscreen_chain()


def pointer_chain(path: Path = PROC_INPUT_DEVICES) -> Dict[str, Any]:
    """Physical pointers (mice, trackpoints) + virtual pointer daemons.

    Two PiX OS daemons hold pointer nodes by design: wacom-remap grabs
    the TrackPoint, the overview-scroll daemon grabs physical mice.
    Healthy shape: daemon-owned physicals HELD, other physicals FREE,
    virtuals FREE, no stuck buttons anywhere, all visible to libinput.
    """
    ptrs = find_pointers(path)
    physical = [p for p in ptrs if p["role"] == "physical"]
    virtuals = [p for p in ptrs if p["role"] != "physical"]
    libin = libinput_device_summary()
    libdevs = libin.get("devices", []) if libin.get("available") else []

    def _entry(p: Dict[str, Any]) -> Dict[str, Any]:
        st = _node_state(p.get("node"))
        st["name"] = p["name"]
        st["role"] = p["role"]
        st["grab_expected"] = p.get("grab_expected", False)
        st["libinput"] = libinput_entry_for(libdevs, p.get("node"))
        return st

    return {
        "physical": [_entry(p) for p in physical],
        "virtual": [_entry(p) for p in virtuals],
        "evdev": HAS_EVDEV,
        "libinput_available": libin.get("available", False),
        "kernel_errors": kernel_input_errors(),
    }


def pointer_snapshot() -> Dict[str, Any]:
    """Alias: pointer chain snapshot for logging/support."""
    return pointer_chain()


def summarize_chain(chain: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """One-line health rollup for status rows. Pure function of a chain dict.

    kind: "keyboard" | "touchscreen" | "touchpad" | "pointer".
    Returns {"ok": bool, "detail": str} — never raises.
    """
    try:
        if kind == "keyboard":
            phys = chain.get("physical", [])
            vkb = chain.get("keyd_virtual")
            expected = [p for p in phys if p.get("keyd_expected", True)]
            held = [p for p in expected if p.get("grab_free") is False]
            stuck = [p for p in phys + ([vkb] if vkb else []) if p and p.get("pressed")]
            if stuck:
                return {"ok": False, "detail": f"STUCK keys on {stuck[0].get('node')}"}
            if not expected:
                return {"ok": False, "detail": "no remappable keyboards"}
            if len(held) != len([p for p in expected if p.get("grab_free") is not None]):
                return {"ok": False, "detail": f"{len(held)}/{len(expected)} held by keyd"}
            if not vkb or vkb.get("grab_free") is False:
                return {"ok": False, "detail": "virtual keyboard missing/grabbed"}
            return {"ok": True, "detail": f"{len(held)}/{len(expected)} held, vkb live"}
        if kind == "touchscreen":
            phys = chain.get("physical", [])
            virt = chain.get("virtual", [])
            if not phys and not virt:
                return {"ok": True, "detail": "absent (non-convertible)"}
            held = [p for p in phys if p.get("grab_free") is False]
            probed = [p for p in phys if p.get("grab_free") is not None]
            if len(held) != len(probed):
                return {"ok": False, "detail": f"{len(held)}/{len(phys)} held by remapper"}
            if not virt or any(v.get("grab_free") is False for v in virt):
                return {"ok": False, "detail": "virtual node missing/grabbed"}
            return {"ok": True, "detail": f"{len(held)} held, {len(virt)} virtual live"}
        if kind == "touchpad":
            pads = chain.get("touchpads", [])
            if not pads:
                return {"ok": False, "detail": "no touchpad found"}
            for p in pads:
                if p.get("grab_free") is False:
                    return {"ok": False, "detail": f"{p.get('node')} grabbed"}
                if p.get("pressed"):
                    return {"ok": False, "detail": f"STUCK on {p.get('node')}"}
                mt = p.get("mt_slots") or {}
                if mt.get("active", 0):
                    return {"ok": False, "detail": f"contacts active on {p.get('node')}"}
            return {"ok": True, "detail": f"{len(pads)} pad(s) free, 0 slots"}
        if kind == "pointer":
            phys = chain.get("physical", [])
            virt = chain.get("virtual", [])
            for p in phys + virt:
                if p.get("pressed"):
                    return {"ok": False, "detail": f"STUCK buttons on {p.get('node')}"}
            for p in phys:
                if p.get("grab_free") is None:
                    continue
                want_held = bool(p.get("grab_expected", False))
                if want_held and p.get("grab_free") is True:
                    return {"ok": False, "detail": f"{p.get('node')} FREE, daemon grab missing"}
                if not want_held and p.get("grab_free") is False:
                    return {"ok": False, "detail": f"{p.get('node')} unexpectedly grabbed"}
            for v in virt:
                if v.get("grab_free") is False:
                    return {"ok": False, "detail": f"{v.get('node')} unexpectedly grabbed"}
            held = sum(1 for p in phys if p.get("grab_free") is False)
            return {"ok": True, "detail": f"{len(phys)} phys ({held} daemon-held) + {len(virt)} virt free"}
        return {"ok": False, "detail": f"unknown kind {kind!r}"}
    except Exception as e:  # noqa: BLE001 - summary must never raise
        return {"ok": False, "detail": f"summary failed: {e}"}


def all_chain_summaries(path: Path = PROC_INPUT_DEVICES) -> Dict[str, Dict[str, Any]]:
    """Rollup for all four chains. Each entry degrades independently."""
    out: Dict[str, Dict[str, Any]] = {}
    for kind, fn in (("keyboard", keyboard_chain), ("touchscreen", touchscreen_chain),
                     ("pointer", pointer_chain)):
        try:
            out[kind] = summarize_chain(fn(path), kind)
        except Exception as e:  # noqa: BLE001
            out[kind] = {"ok": False, "detail": f"probe failed: {e}"}
    try:
        out["touchpad"] = summarize_chain(touchpad_snapshot(), "touchpad")
    except Exception as e:  # noqa: BLE001
        out["touchpad"] = {"ok": False, "detail": f"probe failed: {e}"}
    return out
