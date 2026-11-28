"""
PiX OS Display Subsystem — Output Topology, Virtual Displays & Overlay Mapping.
"""

from .display_manager import DisplayManager
from .lease import HeadLeaseManager

__all__ = ["DisplayManager", "HeadLeaseManager"]
