"""
Unit tests for common.platform (WO-MACOS-DEV-001).
"""

import os
import sys
import unittest
from unittest.mock import patch, MagicMock

try:
    from common import platform as os_platform
except ImportError:
    from common import platform as os_platform


class TestPlatformAdapter(unittest.TestCase):
    def test_platform_constants(self):
        """Verify platform constants are properly typed and non-empty."""
        self.assertIsInstance(os_platform.IS_DARWIN, bool)
        self.assertIsInstance(os_platform.IS_LINUX, bool)
        self.assertIsInstance(os_platform.PLATFORM_NAME, str)
        self.assertIn(os_platform.PLATFORM_NAME, ("linux", "darwin", "windows", "unknown"))

    def test_is_process_alive_self(self):
        """Verify is_process_alive identifies current process as alive."""
        self.assertTrue(os_platform.is_process_alive(os.getpid()))

    def test_is_process_alive_invalid(self):
        """Verify invalid or non-existent PIDs report as not alive."""
        self.assertFalse(os_platform.is_process_alive(None))
        self.assertFalse(os_platform.is_process_alive(-1))
        self.assertFalse(os_platform.is_process_alive(0))
        self.assertFalse(os_platform.is_process_alive(999999999))

    def test_get_system_uptime(self):
        """Verify get_system_uptime returns a positive number."""
        uptime = os_platform.get_system_uptime()
        self.assertIsInstance(uptime, float)
        self.assertGreater(uptime, 0.0)

    def test_get_process_stats_self(self):
        """Verify get_process_stats retrieves valid metrics for current process."""
        stats = os_platform.get_process_stats(os.getpid())
        self.assertIn("rss_kb", stats)
        self.assertIn("threads", stats)
        self.assertIn("elapsed_s", stats)
        self.assertIn("cpu_pct", stats)
        self.assertGreater(stats["rss_kb"], 0)
        self.assertGreaterEqual(stats["threads"], 1)

    def test_darwin_fallback_simulation(self):
        """Simulate Darwin (HAS_PROC=False) to test fallback execution."""
        with patch.object(os_platform, "HAS_PROC", False), \
             patch.object(os_platform, "IS_DARWIN", True):
            # Test liveness fallback
            self.assertTrue(os_platform.is_process_alive(os.getpid()))
            self.assertFalse(os_platform.is_process_alive(999999999))

            # Test process stats fallback
            stats = os_platform.get_process_stats(os.getpid())
            self.assertIn("rss_kb", stats)
            self.assertIn("elapsed_s", stats)

    def test_tmux_socket_dir(self):
        """Verify get_tmux_socket_dir returns an existing or resolvable Path."""
        sock_dir = os_platform.get_tmux_socket_dir()
        self.assertTrue(sock_dir.is_dir() or sock_dir.parent.is_dir())

    def test_detect_container_engines(self):
        """Verify detect_container_engines returns a list of dictionaries."""
        engines = os_platform.detect_container_engines()
        self.assertIsInstance(engines, list)
        for eng in engines:
            self.assertIn("name", eng)
            self.assertIn("platform", eng)


if __name__ == "__main__":
    unittest.main()
