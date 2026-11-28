"""
display_manager.py — Output Topology, Virtual Displays, Mirroring & Overlay Conjunction.

Coordinates:
- Physical and virtual output discovery (via Niri IPC, wlr-randr, DRM)
- Virtual display daemon control (~/.cache/virtual-display-state.json and virtual-display.py)
- Screen mirroring (wl-mirror / glasses-mirror)
- Direct overlay conjunction (querying, binding, and attaching overlay surfaces to specific displays)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

VIRTUAL_DISPLAY_SCRIPT = Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "scripts" / "virtual-display.py"
if not VIRTUAL_DISPLAY_SCRIPT.exists():
    VIRTUAL_DISPLAY_SCRIPT = Path.home() / "system-configuration" / "scripts" / "virtual-display.py"

DISPLAY_MENU_SCRIPT = Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "scripts" / "display-menu.py"
if not DISPLAY_MENU_SCRIPT.exists():
    DISPLAY_MENU_SCRIPT = Path.home() / "system-configuration" / "scripts" / "display-menu.py"

EXCLUSIVITY_MENU_SCRIPT = Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "scripts" / "gtk" / "display-exclusivity-menu.py"


class DisplayManager:
    """Manager for output topology, virtual displays, and overlay conjunction.

    `head` selects the local head all Niri IPC targets: None means ambient
    (historical behavior), 0 for the host compositor, 1..N for nori slots.
    """

    def __init__(self, overlay_registry=None, head: Optional[int] = None):
        if overlay_registry is None:
            from overlay.overlay_registry import OverlayRegistry
            self.overlay_registry = OverlayRegistry()
        else:
            self.overlay_registry = overlay_registry
        self.head = head

    def _runtime_dir(self) -> Path:
        return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))

    def resolve_head_sockets(self, head: Optional[int] = None) -> Dict[str, str]:
        """Resolve NIRI_SOCKET / WAYLAND_DISPLAY overrides for a local head.

        Mirrors the `head link` symlink convention (`ipc-headN.sock`,
        `wayland-head0` / `wayland-nori-N`) with a newest-socket glob fallback
        for slots. Returns {} for ambient (head None) or unresolvable heads.
        """
        h = self.head if head is None else head
        if h is None:
            return {}
        run = self._runtime_dir()
        env: Dict[str, str] = {}
        if h == 0:
            ipc_link = run / "ipc-head0.sock"
            if ipc_link.exists():
                env["NIRI_SOCKET"] = str(ipc_link)
            disp_link = run / "wayland-head0"
            if disp_link.exists():
                env["WAYLAND_DISPLAY"] = "wayland-head0"
            return env
        disp_name = f"wayland-nori-{h}"
        if (run / disp_name).exists():
            env["WAYLAND_DISPLAY"] = disp_name
        ipc_link = run / f"ipc-head{h}.sock"
        if ipc_link.exists():
            env["NIRI_SOCKET"] = str(ipc_link)
        else:
            cands = sorted(
                run.glob(f"niri.{disp_name}.*.sock"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0,
            )
            if cands:
                env["NIRI_SOCKET"] = str(cands[-1])
        return env

    def head_env(self) -> Dict[str, str]:
        """Process environment with this manager's head overrides applied."""
        env = dict(os.environ)
        env.update(self.resolve_head_sockets())
        return env

    def get_outputs(self) -> List[Dict[str, Any]]:
        """
        Discover connected outputs with logical layout, resolution, refresh, and attached overlays.
        Attempts Niri IPC first, falls back to wlr-randr, then DRM or defaults.
        """
        outputs_map: Dict[str, Dict[str, Any]] = {}

        # 1. Probe Niri IPC (head-scoped when --head was given)
        try:
            res = subprocess.run(
                ["niri", "msg", "-j", "outputs"],
                capture_output=True, text=True, timeout=2, env=self.head_env(),
            )
            if res.returncode == 0 and res.stdout.strip():
                niri_outputs = json.loads(res.stdout)
                for name, data in niri_outputs.items():
                    log = data.get("logical") or {}
                    cur_mode = None
                    modes = data.get("modes", [])
                    cur_mode_idx = data.get("current_mode")
                    if cur_mode_idx is not None and cur_mode_idx < len(modes):
                        cur_mode = modes[cur_mode_idx]
                    elif modes:
                        cur_mode = modes[0]

                    res_str = f"{cur_mode['width']}x{cur_mode['height']}" if cur_mode else "Unknown"
                    refresh_hz = round(cur_mode["refresh_rate"] / 1000.0, 2) if (cur_mode and "refresh_rate" in cur_mode) else 60.0

                    outputs_map[name] = {
                        "name": name,
                        "make": data.get("make", "Generic"),
                        "model": data.get("model", "Display"),
                        "connected": True,
                        "active": log is not None and bool(log),
                        "is_virtual": name.lower().startswith("virtual"),
                        "resolution": res_str,
                        "refresh": refresh_hz,
                        "scale": log.get("scale", 1.0) if log else 1.0,
                        "transform": log.get("transform", "Normal") if log else "Normal",
                        "logical": log or {},
                    }
        except Exception:
            pass

        # 2. DRM fallback if Niri didn't produce outputs
        if not outputs_map:
            drm_path = Path("/sys/class/drm")
            if drm_path.exists():
                for card in drm_path.glob("card*-*"):
                    status_file = card / "status"
                    if status_file.exists():
                        status = status_file.read_text().strip()
                        raw_name = card.name.split("-", 1)[1] if "-" in card.name else card.name
                        outputs_map[raw_name] = {
                            "name": raw_name,
                            "make": "DRM",
                            "model": raw_name,
                            "connected": status == "connected",
                            "active": status == "connected",
                            "is_virtual": raw_name.lower().startswith("virtual"),
                            "resolution": "1920x1080",
                            "refresh": 60.0,
                            "scale": 1.0,
                            "transform": "Normal",
                            "logical": {},
                        }

        # 3. Default fallback if nothing discovered
        if not outputs_map:
            outputs_map["eDP-1"] = {
                "name": "eDP-1",
                "make": "Primary",
                "model": "Internal Display",
                "connected": True,
                "active": True,
                "is_virtual": False,
                "resolution": "1920x1200",
                "refresh": 60.0,
                "scale": 1.0,
                "transform": "Normal",
                "logical": {"x": 0, "y": 0, "width": 1920, "height": 1200},
            }

        # Associate attached overlay surfaces and input mappings with each output
        assigned_overlays = self.get_display_overlays()
        active_touch = None
        try:
            from touch.touch_manager import TouchManager
            active_touch = TouchManager().get_mapped_output()
        except Exception:
            pass

        active_stylus = None
        try:
            from stylus.stylus_manager import StylusManager
            active_stylus = StylusManager().get_current_mode()
        except Exception:
            pass

        res_list = []
        for name, out_info in outputs_map.items():
            attached = assigned_overlays.get(name, [])
            out_info["attached_overlays"] = attached
            out_info["touch_mapped"] = (name == active_touch)
            out_info["stylus_mapped"] = (name.lower() == (active_stylus or "").lower())
            res_list.append(out_info)

        return sorted(res_list, key=lambda x: (x["is_virtual"], x["name"]))

    def get_display_overlays(self) -> Dict[str, List[str]]:
        """Return map of {display_name: [overlay_id, ...]} across all discovered overlays."""
        assigned = self.overlay_registry.get_assigned_displays()
        mapping: Dict[str, List[str]] = {}

        for overlay in self.overlay_registry.list_all("all"):
            oid = overlay["id"]
            # Target display: custom assignment overrides manifest default
            target_disp = assigned.get(oid, overlay.get("display") or overlay.get("default_display") or "default")
            mapping.setdefault(target_disp, []).append(oid)

        return mapping

    def attach_overlay(self, display_name: str, overlay_id: str) -> bool:
        """Bind an overlay surface to target display output."""
        self.overlay_registry.set_assigned_display(overlay_id, display_name)
        return True

    def detach_overlay(self, overlay_id: str) -> bool:
        """Reset overlay display binding to default."""
        self.overlay_registry.reset_assigned_display(overlay_id)
        return True

    def virtual_status(self) -> Dict[str, Any]:
        """Inspect virtual display session state."""
        state_file = Path.home() / ".cache/virtual-display-state.json"
        state: Dict[str, Any] = {}
        if state_file.exists():
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        running = False
        pid = state.get("pid")
        if pid:
            try:
                os.kill(pid, 0)
                running = True
            except OSError:
                running = False

        state["running"] = running
        return state

    def virtual_control(self, action: str, *args) -> Dict[str, Any]:
        """Execute action via virtual-display.py script."""
        if not VIRTUAL_DISPLAY_SCRIPT.exists():
            return {"status": "error", "error": f"virtual-display script not found at {VIRTUAL_DISPLAY_SCRIPT}"}

        cmd = [sys.executable, str(VIRTUAL_DISPLAY_SCRIPT), action] + list(args)
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "returncode": res.returncode,
                "stdout": res.stdout.strip(),
                "stderr": res.stderr.strip(),
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def mirror_internal(self, secondary_output: str = "Virtual-1") -> Dict[str, Any]:
        """Mirror internal laptop display onto secondary/virtual output."""
        mirror_bin = shutil.which("glasses-mirror") or shutil.which("wl-mirror")
        if not mirror_bin:
            return {"status": "error", "error": "Neither wl-mirror nor glasses-mirror binary found"}

        try:
            # Kill previous mirror processes
            subprocess.run(["pkill", "-f", f"wl-mirror.*--fullscreen-output {secondary_output}"], capture_output=True)
            subprocess.run(["pkill", "-f", f"glasses-mirror.*--fullscreen-output {secondary_output}"], capture_output=True)

            # Spawn mirror
            internal = "eDP-1"
            proc = subprocess.Popen([mirror_bin, "-b", "auto", "--fullscreen-output", secondary_output, internal],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    env=self.head_env())
            return {"status": "ok", "pid": proc.pid, "target": secondary_output, "source": internal}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def stop_mirror(self, secondary_output: str = "Virtual-1") -> Dict[str, Any]:
        """Stop display mirroring."""
        try:
            subprocess.run(["pkill", "-f", f"wl-mirror.*--fullscreen-output {secondary_output}"], capture_output=True)
            subprocess.run(["pkill", "-f", f"glasses-mirror.*--fullscreen-output {secondary_output}"], capture_output=True)
            return {"status": "ok"}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def launch_gui(self) -> Dict[str, Any]:
        """Launch interactive GTK display switcher/configuration menu."""
        script = DISPLAY_MENU_SCRIPT if DISPLAY_MENU_SCRIPT.exists() else None
        if not script:
            return {"status": "error", "error": "display-menu.py script not found"}

        try:
            proc = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    env=self.head_env())
            return {"status": "ok", "pid": proc.pid}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def launch_exclusivity(self) -> Dict[str, Any]:
        """Launch display exclusivity switcher."""
        if not EXCLUSIVITY_MENU_SCRIPT.exists():
            return {"status": "error", "error": "display-exclusivity-menu.py not found"}
        try:
            proc = subprocess.Popen([sys.executable, str(EXCLUSIVITY_MENU_SCRIPT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    env=self.head_env())
            return {"status": "ok", "pid": proc.pid}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def get_run_vars(self, display_name: str) -> Dict[str, str]:
        """Query unique runtime variables for a specific display."""
        from overlay.overlay_controller import get_display_run_vars
        return get_display_run_vars(display_name)

    def ensure_run_env(self, display_name: str) -> Path:
        """Ensure runtime directory and env export file exist for display."""
        from overlay.overlay_controller import ensure_display_run_env
        return ensure_display_run_env(display_name)

    def move_overlay(self, overlay_id: str, target_display: str) -> Dict[str, Any]:
        """
        Move/relocate an overlay to target_display, preventing duplicate instances across screens.
        """
        from overlay.overlay_controller import OverlayController
        controller = OverlayController(self.overlay_registry)
        return controller.relocate_overlay(overlay_id, target_display)

    def rehome_disconnected_overlays(self, active_outputs: Optional[List[str]] = None) -> Dict[str, str]:
        """
        Dynamic Re-homing: If a target display output disconnects, temporarily re-home
        assigned overlays to primary display (eDP-1) and preserve original mapping.
        """
        if active_outputs is None:
            outputs = self.get_outputs()
            active_outputs = [o["name"] for o in outputs if o.get("connected")]

        primary = "eDP-1" if "eDP-1" in active_outputs else (active_outputs[0] if active_outputs else "default")
        rehome_file = Path.home() / ".cache/pixos/rehomed_overlays.json"
        rehomed: Dict[str, str] = {}
        if rehome_file.exists():
            try:
                rehomed = json.loads(rehome_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        assigned = self.overlay_registry.get_assigned_displays()
        newly_rehomed: Dict[str, str] = {}

        for oid, target_disp in list(assigned.items()):
            if target_disp != "default" and target_disp not in active_outputs:
                # Save original assignment
                rehomed[oid] = target_disp
                newly_rehomed[oid] = target_disp
                # Re-home to primary display
                self.attach_overlay(primary, oid)
                # If currently running, migrate to primary to prevent dangling/duplicate state
                try:
                    from overlay.overlay_controller import OverlayController
                    ctrl = OverlayController(self.overlay_registry)
                    running, _ = ctrl.is_running(oid)
                    if running:
                        ctrl.relocate_overlay(oid, primary)
                except Exception:
                    pass

        if newly_rehomed:
            rehome_file.parent.mkdir(parents=True, exist_ok=True)
            rehome_file.write_text(json.dumps(rehomed, indent=2), encoding="utf-8")

        return newly_rehomed

    def restore_rehomed_overlays(self, active_outputs: Optional[List[str]] = None) -> Dict[str, str]:
        """
        Restore re-homed overlays back to their original display output upon reconnection.
        """
        if active_outputs is None:
            outputs = self.get_outputs()
            active_outputs = [o["name"] for o in outputs if o.get("connected")]

        rehome_file = Path.home() / ".cache/pixos/rehomed_overlays.json"
        if not rehome_file.exists():
            return {}

        try:
            rehomed: Dict[str, str] = json.loads(rehome_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

        restored: Dict[str, str] = {}
        for oid, orig_disp in list(rehomed.items()):
            if orig_disp in active_outputs:
                self.attach_overlay(orig_disp, oid)
                restored[oid] = orig_disp
                del rehomed[oid]
                # If currently running on primary, restore back to orig_disp
                try:
                    from overlay.overlay_controller import OverlayController
                    ctrl = OverlayController(self.overlay_registry)
                    running, _ = ctrl.is_running(oid)
                    if running:
                        ctrl.relocate_overlay(oid, orig_disp)
                except Exception:
                    pass

        if restored:
            rehome_file.write_text(json.dumps(rehomed, indent=2), encoding="utf-8")

        return restored

    def sync_hotplug(self) -> Dict[str, Any]:
        """Full hotplug reconciliation: restore re-connected displays, re-home disconnected ones, and sync orientation flags."""
        outputs = self.get_outputs()
        active_outputs = [o["name"] for o in outputs if o.get("connected")]
        restored = self.restore_rehomed_overlays(active_outputs)
        rehomed = self.rehome_disconnected_overlays(active_outputs)
        orient = self.sync_orientation_flags()
        return {
            "status": "ok",
            "active_outputs": active_outputs,
            "restored": restored,
            "rehomed": rehomed,
            "orientation": orient,
        }

    def detect_orientation(self, target_display: Optional[str] = None) -> Dict[str, Any]:
        """
        Evaluate system and per-display orientation and tablet mode status.
        Detects portrait orientation (transform contains '90' or '270', or logical height > width)
        and tablet state (~/.cache/niri-tablet-mode or thinkpad sysfs).
        """
        outputs = self.get_outputs()
        active = [o for o in outputs if o.get("connected")]

        # Determine target display: specified or eDP-1 or first active
        chosen = None
        if target_display:
            chosen = next((o for o in active if o["name"] == target_display), None)
        if not chosen:
            chosen = next((o for o in active if o["name"] == "eDP-1"), None) or (active[0] if active else None)

        displays_info = []
        any_portrait = False
        primary_is_portrait = False

        for o in active:
            log = o.get("logical") or {}
            w = log.get("width", 0)
            h = log.get("height", 0)
            transform = (o.get("transform") or "Normal").lower()
            is_port = ("90" in transform or "270" in transform) or (h > w and h > 0 and w > 0)
            if is_port:
                any_portrait = True
            if chosen and o["name"] == chosen["name"]:
                primary_is_portrait = is_port

            displays_info.append({
                "name": o["name"],
                "width": w,
                "height": h,
                "transform": o.get("transform", "Normal"),
                "is_portrait": is_port,
                "orientation": "portrait" if is_port else "landscape",
            })

        # Tablet mode check
        tablet_mode = False
        sensor_source = "none"

        thinkpad_tablet = Path("/sys/devices/platform/thinkpad_acpi/hotkey_tablet_mode")
        if thinkpad_tablet.exists():
            try:
                if thinkpad_tablet.read_text().strip() == "1":
                    tablet_mode = True
                    sensor_source = "thinkpad_acpi"
            except Exception:
                pass

        runtime_tablet = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "pixos" / "tablet_mode"
        if runtime_tablet.exists():
            try:
                if runtime_tablet.read_text().strip() == "1":
                    tablet_mode = True
                    if sensor_source == "none":
                        sensor_source = "runtime_flag"
                elif runtime_tablet.read_text().strip() == "0" and sensor_source != "thinkpad_acpi":
                    tablet_mode = False
            except Exception:
                pass

        tablet_file = Path.home() / ".cache/niri-tablet-mode"
        if tablet_file.exists() and sensor_source == "none":
            try:
                if tablet_file.read_text().strip().lower() == "on":
                    tablet_mode = True
                    sensor_source = "cache_file"
            except Exception:
                pass

        eff_portrait = primary_is_portrait if chosen else any_portrait
        keyboard_spawn = eff_portrait or tablet_mode

        return {
            "portrait_mode": eff_portrait,
            "orientation": "portrait" if eff_portrait else "landscape",
            "keyboard_spawn": keyboard_spawn,
            "tablet_mode": tablet_mode,
            "sensor_source": sensor_source,
            "target_display": chosen["name"] if chosen else "default",
            "displays": displays_info,
            "timestamp": time.time(),
        }

    def _get_desktop_preferences(self) -> Dict[str, Any]:
        """Fetch user desktop preferences (tablet_column_paging, portrait_full_fit)."""
        try:
            from pixos.user_overlay import UserOverlayManager, DEFAULT_PREFERENCES
            mgr = UserOverlayManager()
            prefs = mgr.get_preferences().get("desktop", {})
            return {
                "tablet_column_paging": prefs.get("tablet_column_paging", DEFAULT_PREFERENCES["desktop"]["tablet_column_paging"]),
                "portrait_full_fit": prefs.get("portrait_full_fit", DEFAULT_PREFERENCES["desktop"]["portrait_full_fit"]),
            }
        except Exception:
            return {
                "tablet_column_paging": False,
                "portrait_full_fit": True,
            }

    def get_tablet_status(self, target_display: Optional[str] = None) -> Dict[str, Any]:
        """Inspect tablet mode status, layout paging preferences, and sensors."""
        info = self.detect_orientation(target_display=target_display)
        prefs = self._get_desktop_preferences()
        return {
            "tablet_mode": info["tablet_mode"],
            "orientation": info["orientation"],
            "portrait_mode": info["portrait_mode"],
            "keyboard_spawn": info["keyboard_spawn"],
            "tablet_column_paging": prefs["tablet_column_paging"],
            "portrait_full_fit": prefs["portrait_full_fit"],
            "sensor_source": info["sensor_source"],
            "target_display": info["target_display"],
            "timestamp": info["timestamp"],
        }

    def set_tablet_paging(self, enabled: bool) -> bool:
        """Update desktop.tablet_column_paging preference in user overlay."""
        try:
            from pixos.user_overlay import UserOverlayManager
            mgr = UserOverlayManager()
            mgr.set_preference("tablet_column_paging", bool(enabled))
            # Sync active columns if currently in tablet mode
            self.sync_orientation_flags()
            return True
        except Exception:
            return False

    def set_tablet_mode(self, action: str = "toggle") -> Dict[str, Any]:
        """Switch tablet mode on, off, or toggle via toggle-tablet-mode script."""
        script_candidates = [
            Path(os.environ.get("PIXOS_ROOT", Path.home() / "pixos")) / "system" / "configuration" / "scripts" / "toggle-tablet-mode.sh",
            Path.home() / ".local/bin/toggle-tablet-mode.sh",
        ]
        script = next((s for s in script_candidates if s.exists()), None)
        if not script:
            return {"status": "error", "error": "toggle-tablet-mode.sh not found"}

        act = action.lower()
        if act not in ("on", "off", "toggle"):
            act = "toggle"

        try:
            res = subprocess.run([str(script), act], capture_output=True, text=True, timeout=5.0)
            self.sync_orientation_flags()
            st = self.get_tablet_status()
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "tablet_mode": st["tablet_mode"],
                "returncode": res.returncode,
                "stdout": res.stdout.strip(),
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def control_tablet(self, action: str = "status", paging: Optional[bool] = None) -> Dict[str, Any]:
        """Unified tablet control helper (status, toggle, on, off) with optional paging configuration."""
        if paging is not None:
            self.set_tablet_paging(paging)
        if action == "status":
            return {"status": "ok", "data": self.get_tablet_status()}
        res = self.set_tablet_mode(action)
        if res.get("status") == "ok":
            res["data"] = self.get_tablet_status()
        return res

    def sync_orientation_flags(self, target_display: Optional[str] = None) -> Dict[str, Any]:
        """
        Atomically write orientation flags and runtime files:
        - $XDG_RUNTIME_DIR/pixos/portrait_mode ('1' or '0')
        - $XDG_RUNTIME_DIR/pixos/keyboard_spawn ('1' or '0')
        - $XDG_RUNTIME_DIR/pixos/tablet_mode ('1' or '0')
        - $XDG_RUNTIME_DIR/pixos/orientation.json (full state)
        - Refresh per-display env exports
        """
        info = self.detect_orientation(target_display=target_display)
        runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        pixos_run = runtime_dir / "pixos"
        pixos_run.mkdir(parents=True, exist_ok=True)

        port_file = pixos_run / "portrait_mode"
        kb_file = pixos_run / "keyboard_spawn"
        tab_file = pixos_run / "tablet_mode"
        orient_file = pixos_run / "orientation.json"

        port_file.write_text("1\n" if info["portrait_mode"] else "0\n", encoding="utf-8")
        kb_file.write_text("1\n" if info["keyboard_spawn"] else "0\n", encoding="utf-8")
        tab_file.write_text("1\n" if info["tablet_mode"] else "0\n", encoding="utf-8")
        orient_file.write_text(json.dumps(info, indent=2), encoding="utf-8")

        for disp in info.get("displays", []):
            try:
                self.ensure_run_env(disp["name"])
            except Exception:
                pass

        # Dynamically enforce full-fit column width if portrait or tablet paging configured
        try:
            self.sync_niri_column_widths(
                target_display=info.get("target_display"),
                is_portrait=info.get("portrait_mode", False),
                is_tablet=info.get("tablet_mode", False),
            )
        except Exception:
            pass

        return info

    def sync_niri_column_widths(
        self,
        target_display: Optional[str] = None,
        is_portrait: bool = False,
        is_tablet: bool = False
    ) -> None:
        """
        Dynamically adjust Niri column width to 100% full-fit when:
        1. In portrait mode and desktop.portrait_full_fit is enabled (default True)
        2. In tablet mode and desktop.tablet_column_paging is enabled (default False)

        In landscape desktop mode or when tablet_column_paging is disabled,
        DO NOT crush windows down to 50% — preserve user window geometries.
        """
        prefs = self._get_desktop_preferences()
        portrait_fit = is_portrait and prefs.get("portrait_full_fit", True)
        tablet_fit = is_tablet and prefs.get("tablet_column_paging", False)

        if not portrait_fit and not tablet_fit:
            return

        width_arg = "100%"
        env = self.head_env()
        try:
            # 1. Adjust currently focused window
            subprocess.run(["niri", "msg", "action", "set-column-width", width_arg], env=env, timeout=1.0, capture_output=True)
            subprocess.run(["niri", "msg", "action", "center-column"], env=env, timeout=1.0, capture_output=True)

            # 2. Check active window on target display workspace if not focused
            res_ws = subprocess.run(["niri", "msg", "-j", "workspaces"], env=env, capture_output=True, text=True, timeout=1.0)
            if res_ws.returncode == 0:
                workspaces = json.loads(res_ws.stdout)
                target = target_display or "eDP-1"
                for ws in workspaces:
                    if ws.get("output") == target and ws.get("is_active") and ws.get("active_window_id"):
                        subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(ws["active_window_id"])], env=env, timeout=1.0, capture_output=True)
                        subprocess.run(["niri", "msg", "action", "set-column-width", width_arg], env=env, timeout=1.0, capture_output=True)
                        subprocess.run(["niri", "msg", "action", "center-column"], env=env, timeout=1.0, capture_output=True)
                        break
        except Exception:
            pass

    def get_keyboard_status(self) -> Dict[str, Any]:
        """Inspect touch keyboard status and daemon state."""
        from display.touch_keyboard_daemon import get_touch_keyboard_status
        return get_touch_keyboard_status()

    def control_keyboard(self, action: str) -> Dict[str, Any]:
        """Send action to touch keyboard (show, hide, toggle, stop, hidden)."""
        from display.touch_keyboard_daemon import get_toggle_script_path
        script = get_toggle_script_path()
        try:
            res = subprocess.run([str(script), action], capture_output=True, text=True, timeout=3.0)
            return {
                "status": "ok",
                "action": action,
                "returncode": res.returncode,
                "stdout": res.stdout.strip(),
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def get_stylus_status(self) -> Dict[str, Any]:
        """Inspect stylus and digitizer status."""
        from stylus.stylus_manager import StylusManager
        sm = StylusManager()
        return sm.get_status()

    def map_stylus(self, mode: str) -> Dict[str, Any]:
        """Map stylus to output, window, span, or focused monitor."""
        from stylus.stylus_manager import StylusManager
        sm = StylusManager()
        return sm.map_stylus(mode)

    def cycle_stylus(self) -> Dict[str, Any]:
        """Cycle stylus mapping through connected displays."""
        from stylus.stylus_manager import StylusManager
        sm = StylusManager()
        return sm.cycle()

    def calibrate_stylus(self, reset: bool = False) -> Dict[str, Any]:
        """Calibrate stylus or reset matrix to identity."""
        from stylus.stylus_manager import StylusManager
        sm = StylusManager()
        return sm.calibrate(reset=reset)

    def get_touch_status(self) -> Dict[str, Any]:
        """Inspect touchscreen subsystem status."""
        from touch.touch_manager import TouchManager
        tm = TouchManager()
        return tm.get_status()

    def map_touch(self, output_name: str) -> Dict[str, Any]:
        """Map touchscreen input to a specific display output."""
        from touch.touch_manager import TouchManager
        tm = TouchManager()
        return tm.map_to_output(output_name)

    # -------------------------------------------------- doctor health probes
    def compositor_build(self, head: Optional[int] = None) -> str:
        """Short build tag for head's compositor ('g<hash>'), '-' unknown."""
        env = dict(os.environ)
        env.update(self.resolve_head_sockets(head))
        try:
            res = subprocess.run(
                ["niri", "msg", "version"], env=env,
                capture_output=True, text=True, timeout=2)
            if res.returncode != 0:
                return "-"
            for line in res.stdout.splitlines():
                if "Compositor version" in line and "-g" in line:
                    h = line.rsplit("-g", 1)[1].rstrip(") \n")
                    return f"g{h[:8]}" if h else "-"
            return "-"
        except Exception:
            return "-"

    def discover_heads(self) -> List[int]:
        """Local head IDs: 0 when the host compositor socket exists, plus
        every nori slot with a live wayland socket."""
        run = self._runtime_dir()
        heads = []
        host_socks = list(run.glob("niri.wayland-1.*.sock")) + \
            list(run.glob("niri.wayland-0.*.sock"))
        if host_socks or (run / "ipc-head0.sock").exists():
            heads.append(0)
        for sock in sorted(run.glob("wayland-nori-*")):
            try:
                heads.append(int(sock.name.rsplit("-", 1)[1]))
            except (ValueError, IndexError):
                continue
        return sorted(set(heads))

    @staticmethod
    def _proc_cmdlines() -> Dict[int, str]:
        """pid -> cmdline for all processes (best effort)."""
        import glob
        out: Dict[int, str] = {}
        for p in glob.glob("/proc/[0-9]*"):
            try:
                pid = int(os.path.basename(p))
                with open(f"{p}/cmdline", "rb") as f:
                    out[pid] = f.read().replace(b"\0", b" ").decode(
                        "utf-8", errors="ignore")
            except Exception:
                continue
        return out

    def event_stream_subscribers(self) -> int:
        """Live `niri msg event-stream` processes (bloat alarm past ~10)."""
        return sum(1 for c in self._proc_cmdlines().values()
                   if "event-stream" in c and "niri" in c)

    def orphaned_waybar_helpers(self) -> List[int]:
        """waybar-active-workspace-icons PIDs whose parent is not a live
        waybar (restart orphans that keep polling niri)."""
        procs = self._proc_cmdlines()
        waybar_pids = {pid for pid, cmd in procs.items()
                       if os.path.basename(cmd.split(" ")[0]) == "waybar"}
        orphans = []
        for pid, cmd in procs.items():
            if "waybar-active-workspace-icons" not in cmd:
                continue
            try:
                with open(f"/proc/{pid}/stat") as f:
                    ppid = int(f.read().split()[3])
            except Exception:
                continue
            if ppid not in waybar_pids:
                orphans.append(pid)
        return sorted(orphans)

    def deck_unit_states(self) -> Dict[int, str]:
        """nori-surfaces@N ActiveState per slot ('-' when unit missing)."""
        states: Dict[int, str] = {}
        for slot in self.discover_heads():
            if slot == 0:
                continue
            try:
                res = subprocess.run(
                    ["systemctl", "--user", "show", "-p", "ActiveState",
                     "--value", f"nori-surfaces@{slot}.service"],
                    capture_output=True, text=True, timeout=5)
                states[slot] = res.stdout.strip() or "-"
            except Exception:
                states[slot] = "-"
        return states

    def subsystem_health(self) -> Dict[str, Any]:
        """Aggregate display-subsystem health for `display doctor`."""
        heads = self.discover_heads()
        builds = {h: self.compositor_build(h) for h in heads}
        distinct = {b for b in builds.values() if b != "-"}
        return {
            "heads": heads,
            "builds": builds,
            "build_skew": len(distinct) > 1,
            "event_stream_subscribers": self.event_stream_subscribers(),
            "orphaned_helpers": self.orphaned_waybar_helpers(),
            "deck_units": self.deck_unit_states(),
        }
