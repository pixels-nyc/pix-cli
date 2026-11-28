"""
PiX OS Capability-Aware Routing Engine.

Maps agent hats, tasks, and hardware requirements (GPU, storage, CPU)
to optimal fleet nodes (configured via PIX_FLEET_HOSTS / nodes.json) with explicit override support.
"""

import os
import json
from pathlib import Path
from typing import Dict, List, Optional, Any

CONFIG_FILE = Path(os.path.expanduser(os.environ.get("PIX_NODES_FILE", "~/.config/pix/nodes.json")))

EXAMPLE_NODE_CAPABILITIES: Dict[str, Dict[str, Any]] = {
    # Scrubbed open-core template: personal fleet hostnames removed.
    # Define your own nodes in ~/.config/pix/nodes.json or via PIX_FLEET_HOSTS.
    # See get_fleet_capabilities() below.
    "gpu-node": {
        "capabilities": ["gpu", "cuda", "compute", "training", "high-cpu"],
        "description": "GPU Workstation Node (example)",
        "priority": 10,
    },
    "storage-node": {
        "capabilities": ["storage", "backup", "server", "archive", "database"],
        "description": "Storage & Server Node (example)",
        "priority": 10,
    },
    "edge-node": {
        "capabilities": ["edge", "auxiliary", "test", "low-power"],
        "description": "Edge / Remote Node (example)",
        "priority": 5,
    },
    "primary-node": {
        "capabilities": ["controller", "interactive", "primary", "laptop"],
        "description": "Primary Controller Workstation (example)",
        "priority": 20,
    },
}

# Back-compat alias (deprecated): prefer EXAMPLE_NODE_CAPABILITIES.
DEFAULT_NODE_CAPABILITIES = EXAMPLE_NODE_CAPABILITIES


def get_fleet_capabilities() -> Dict[str, Dict[str, Any]]:
    """Return fleet node capability profiles, loading custom configs if present."""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return DEFAULT_NODE_CAPABILITIES.copy()


def resolve_target_node(
    requested_node: Optional[str] = None,
    hat_meta: Optional[Dict[str, Any]] = None,
    task: Optional[str] = None,
    default_node: str = "tp"
) -> str:
    """Resolve destination node based on explicit request or capability requirements.
    
    1. Explicit override: If requested_node is provided, returns it directly.
    2. Hat requirements: Inspects hat metadata for capability tags (e.g. requires_gpu).
    3. Task semantics: Inspects task text for cues (e.g. CUDA, model training, massive storage).
    4. Fallback: Returns default_node.
    """
    if requested_node and requested_node.strip():
        return requested_node.strip().lower()

    fleet = get_fleet_capabilities()

    # Check hat requirements
    if hat_meta:
        skills = [s.lower() for s in hat_meta.get("skills", []) or []]
        name = hat_meta.get("name", "").lower()
        requires_gpu = hat_meta.get("requires_gpu", False)

        if requires_gpu or any("gpu" in s or "cuda" in s or "flash" in s for s in skills):
            for node, profile in fleet.items():
                if "gpu" in profile.get("capabilities", []):
                    return node

        if any("storage" in s or "backup" in s for s in skills):
            for node, profile in fleet.items():
                if "storage" in profile.get("capabilities", []):
                    return node

    # Check task prompt
    if task:
        task_lower = task.lower()
        if any(kw in task_lower for kw in ("--gpu", "cuda", "pytorch", "train model", "whisper", "comfyui")):
            for node, profile in fleet.items():
                if "gpu" in profile.get("capabilities", []):
                    return node

        if any(kw in task_lower for kw in ("backup", "archive", "storage", "postgres", "sync-all")):
            for node, profile in fleet.items():
                if "storage" in profile.get("capabilities", []):
                    return node

    return default_node
