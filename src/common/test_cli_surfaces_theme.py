#!/usr/bin/env python3
"""Tests for unified CLI surfaces, theme/wallpaper IPC, and TUI theme wiring."""
from __future__ import annotations

import contextlib
import curses
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

CLI_SRC = Path(__file__).resolve().parents[1]
REPO_ROOT = CLI_SRC.parents[1]
ATOP_DIR = REPO_ROOT / "runtime" / "atop"

for p in (str(CLI_SRC), str(ATOP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from common.tui import GlyphEngine, ThemePalette
from surface import surface as surface_cli
from theme import theme as theme_cli
from wallpaper import cli as wallpaper_cli


class _MockUnixServer:
    """Lightweight newline-delimited JSON Unix socket server for tests."""

    def __init__(self, sock_path: Path, handler):
        self.sock_path = sock_path
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.sock_path.exists():
            self.sock_path.unlink()
        self.handler = handler
        self.received: list[dict] = []
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(self.sock_path))
        self._srv.listen(8)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                if not data:
                    continue
                req = json.loads(data.decode("utf-8").strip())
                self.received.append(req)
                resp = self.handler(req)
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def close(self):
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)
        if self.sock_path.exists():
            self.sock_path.unlink()


class TestTuiThemeWiring(unittest.TestCase):
    def test_load_theme_state_reads_json_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "theme.json"
            tpath.write_text(json.dumps({
                "theme": "Catppuccin Latte",
                "accent_color": "#10b981",
                "icon_style": "nerd",
            }))
            st = ThemePalette.load_theme_state(theme_path=tpath)
            self.assertEqual(st["theme"], "Catppuccin Latte")
            self.assertEqual(st["accent_color"], "#10b981")
            self.assertEqual(st["icon_style"], "nerd")
            self.assertFalse(st["is_dark"])

            missing = Path(tmp) / "missing.json"
            st_def = ThemePalette.load_theme_state(theme_path=missing)
            self.assertEqual(st_def["theme"], "Flexoki Dark")
            self.assertEqual(st_def["accent_color"], "#4385be")
            self.assertIsNone(st_def["icon_style"])
            self.assertTrue(st_def["is_dark"])

    def test_hex_to_xterm256_and_setup_colors(self):
        idx_green = ThemePalette.hex_to_xterm256("#10b981")
        self.assertGreaterEqual(idx_green, 16)
        self.assertLessEqual(idx_green, 255)
        self.assertEqual(ThemePalette.hex_to_xterm256("#ffffff"), 231)
        self.assertEqual(ThemePalette.hex_to_xterm256("invalid"), curses.COLOR_CYAN)

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "theme.json"
            tpath.write_text(json.dumps({"accent_color": "#ef4444"}))
            expected_256 = ThemePalette.hex_to_xterm256("#ef4444")

            with mock.patch.object(curses, "has_colors", return_value=True), \
                 mock.patch.object(curses, "start_color"), \
                 mock.patch.object(curses, "use_default_colors"), \
                 mock.patch.object(curses, "init_pair") as init_pair, \
                 mock.patch.object(curses, "COLORS", 256, create=True):
                self.assertTrue(ThemePalette.setup_colors(theme_path=tpath))
                init_pair.assert_any_call(1, expected_256, -1)

            with mock.patch.object(curses, "has_colors", return_value=True), \
                 mock.patch.object(curses, "start_color"), \
                 mock.patch.object(curses, "use_default_colors"), \
                 mock.patch.object(curses, "init_pair") as init_pair, \
                 mock.patch.object(curses, "COLORS", 16, create=True):
                self.assertTrue(ThemePalette.setup_colors(theme_path=tpath))
                init_pair.assert_any_call(1, curses.COLOR_CYAN, -1)

    def test_glyph_engine_env_override_and_theme_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "theme.json"
            tpath.write_text(json.dumps({"icon_style": "nerd"}))

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("PIXOS_NERD_FONTS", None)
                self.assertTrue(GlyphEngine.is_nerd_fonts_enabled(theme_path=tpath))

                tpath.write_text(json.dumps({"icon_style": "unicode"}))
                self.assertFalse(GlyphEngine.is_nerd_fonts_enabled(theme_path=tpath))

                missing = Path(tmp) / "absent.json"
                self.assertFalse(GlyphEngine.is_nerd_fonts_enabled(theme_path=missing))

                os.environ["PIXOS_NERD_FONTS"] = "1"
                self.assertTrue(GlyphEngine.is_nerd_fonts_enabled(theme_path=missing))
                os.environ["PIXOS_NERD_FONTS"] = "0"
                tpath.write_text(json.dumps({"icon_style": "nerd"}))
                self.assertFalse(GlyphEngine.is_nerd_fonts_enabled(theme_path=tpath))


class TestWallpaperCliIpc(unittest.TestCase):
    def test_ipc_dispatch_and_enriched_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "rt"
            sock_path = rt / "pixos" / "wallpaper-daemon.sock"
            theme_path = Path(tmp) / "theme.json"
            theme_path.write_text(json.dumps({
                "theme": "Flexoki Dark",
                "background_image": "/tmp/wp.png",
                "theme_wallpaper_locks": {"Flexoki Dark": True},
            }))

            def handle(req):
                cmd = req.get("cmd")
                if cmd == "status":
                    return {"ok": True, "previewing": False}
                return {"ok": True, "cmd": cmd}

            srv = _MockUnixServer(sock_path, handle)
            try:
                with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(rt)}), \
                     mock.patch.object(wallpaper_cli, "THEME_JSON", str(theme_path)), \
                     mock.patch.object(wallpaper_cli, "save_wallpapers_config"), \
                     mock.patch.object(wallpaper_cli, "load_wallpapers_config", return_value={"default": "/tmp/wp.png"}):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = wallpaper_cli.main(["--target", "local:1", "status", "--json"])
                    self.assertEqual(rc, 0)
                    st = json.loads(buf.getvalue())
                    self.assertTrue(st["ipc_connected"])
                    self.assertEqual(st["active_theme"], "Flexoki Dark")
                    self.assertTrue(st["theme_is_dark"])
                    self.assertTrue(st["wallpaper_locked"])

                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(wallpaper_cli.main(["preview", "/tmp/p.png"]), 0)
                        self.assertEqual(wallpaper_cli.main(["revert"]), 0)
                        self.assertEqual(wallpaper_cli.main(["next", "--group", "nature"]), 0)
                        self.assertEqual(wallpaper_cli.main(["set", "/tmp/new.png"]), 0)

                    cmds = [r["cmd"] for r in srv.received]
                    self.assertEqual(cmds, ["status", "preview", "revert", "next", "set"])
            finally:
                srv.close()

    def test_ipc_fallback_when_socket_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "empty_rt"
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(rt)}), \
                 mock.patch.object(wallpaper_cli, "save_wallpapers_config"), \
                 mock.patch.object(wallpaper_cli, "load_wallpapers_config", return_value={}), \
                 mock.patch.object(wallpaper_cli, "_apply") as apply_mock, \
                 mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as sp_run:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_set = wallpaper_cli.main(["set", "/tmp/a.png"])
                self.assertEqual(rc_set, 0)
                apply_mock.assert_called_once()

                rc_next = wallpaper_cli.main(["next"])
                self.assertEqual(rc_next, 0)
                sp_run.assert_called()


class TestThemeAndSurfaceCli(unittest.TestCase):
    def test_theme_status_cross_linked_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "rt"
            sh_sock = rt / "pixos" / "surface-host.sock"
            srv = _MockUnixServer(sh_sock, lambda req: {"ok": True, "theme_generation": 42})
            try:
                fake_cfg = {
                    "theme": "Flexoki Dark",
                    "accent_color": "#4385be",
                    "icon_style": "nerd",
                    "background_image": "/tmp/wall.png",
                    "theme_wallpaper_locks": {"Flexoki Dark": True},
                    "_mesh_timestamp": 1700000123,
                }
                with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(rt)}), \
                     mock.patch.object(theme_cli, "engine_record", return_value=fake_cfg), \
                     mock.patch.object(theme_cli, "engine_is_dark", return_value=True):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf), \
                         mock.patch.object(sys, "argv", ["pixos-theme", "--target", "local:1", "status", "--json"]):
                        rc = theme_cli.main()
                    self.assertEqual(rc, 0)
                    payload = json.loads(buf.getvalue())
                    self.assertEqual(payload["paired_wallpaper"], "/tmp/wall.png")
                    self.assertTrue(payload["wallpaper_locked"])
                    self.assertEqual(payload["mesh_timestamp"], 1700000123)
                    self.assertEqual(payload["surface_theme_generation"], 42)
            finally:
                srv.close()

            # Absent socket -> surface_theme_generation is None
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(Path(tmp) / "none")}):
                self.assertIsNone(theme_cli._query_surface_theme_generation())

    def test_surface_reload_theme_and_theme_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "rt"
            sh_sock = rt / "pixos" / "surface-host.sock"
            wp_sock = rt / "pixos" / "wallpaper-daemon.sock"
            theme_path = Path(tmp) / "theme.json"
            theme_path.write_text(json.dumps({
                "theme": "Flexoki Dark",
                "accent_color": "#10b981",
                "background_image": "/tmp/paired.png",
            }))

            sh_srv = _MockUnixServer(
                sh_sock,
                lambda req: {"ok": True, "cmd": req.get("cmd"), "theme_generation": 7},
            )
            wp_srv = _MockUnixServer(
                wp_sock,
                lambda req: {"ok": True, "cmd": req.get("cmd"), "previewing": False},
            )
            try:
                with mock.patch.dict(os.environ, {
                    "XDG_RUNTIME_DIR": str(rt),
                    "PIXOS_THEME_JSON": str(theme_path),
                }):
                    buf1 = io.StringIO()
                    with contextlib.redirect_stdout(buf1), \
                         mock.patch.object(sys, "argv", ["pixos-surface", "reload-theme", "--json"]):
                        rc1 = surface_cli.main()
                    self.assertEqual(rc1, 0)
                    out1 = json.loads(buf1.getvalue())
                    self.assertTrue(out1["ok"])
                    self.assertEqual(sh_srv.received[-1]["cmd"], "reload_theme")
                    self.assertEqual(wp_srv.received[-1]["cmd"], "reload")

                    buf2 = io.StringIO()
                    with contextlib.redirect_stdout(buf2), \
                         mock.patch.object(sys, "argv", ["pixos-surface", "theme-status", "--json"]):
                        rc2 = surface_cli.main()
                    self.assertEqual(rc2, 0)
                    out2 = json.loads(buf2.getvalue())
                    self.assertEqual(out2["theme"], "Flexoki Dark")
                    self.assertEqual(out2["accent_color"], "#10b981")
                    self.assertEqual(out2["paired_wallpaper"], "/tmp/paired.png")
                    self.assertEqual(out2["theme_generation"], 7)
                    self.assertTrue(out2["surface_host_connected"])
                    self.assertTrue(out2["wallpaper_daemon"]["connected"])
            finally:
                sh_srv.close()
                wp_srv.close()

    def test_spi_manifests_valid_against_schema(self):
        import yaml
        schema = json.loads((REPO_ROOT / "desktop" / "surfaces" / "schema.json").read_text())
        for rel in (
            "desktop/surfaces/menus/theme_menu/surface.yaml",
            "desktop/surfaces/menus/background_menu/surface.yaml",
        ):
            manifest_path = REPO_ROOT / rel
            self.assertTrue(manifest_path.is_file(), rel)
            data = yaml.safe_load(manifest_path.read_text())
            for req in schema["required"]:
                self.assertIn(req, data, rel)
            self.assertIn(data["schema_version"], schema["properties"]["schema_version"]["enum"])
            self.assertRegex(data["name"], re.compile(schema["properties"]["name"]["pattern"]))
            self.assertIn(data["domain"], schema["properties"]["domain"]["enum"])
            self.assertIn(data["layer_shell"]["layer"], schema["properties"]["layer_shell"]["properties"]["layer"]["enum"])
            self.assertIsInstance(data["runtime"]["exec"], list)
            self.assertGreater(len(data["runtime"]["exec"]), 0)


if __name__ == "__main__":
    unittest.main()
