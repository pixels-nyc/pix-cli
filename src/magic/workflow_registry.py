#!/usr/bin/env python3
"""
workflow_registry.py — Modular Workflow Plugin Pack Discovery & Engine

Dynamically loads declarative agent workflows across Tasks, Calendar, and Notes
from:
  - System built-ins: <PIXOS_ROOT>/system/configuration/config/workflows/
  - User extensions:  ~/.config/pixos/workflows/
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import tomllib
except ImportError:  # Python < 3.11
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ImportError:
        tomllib = None  # type: ignore[assignment]


VALID_HARNESSES = frozenset({
    "agy", "pi", "claude", "muse", "opencode", "codex", "crush", "grok",
})


def _pixos_root() -> str:
    env = os.environ.get("PIXOS_ROOT")
    if env and os.path.isdir(env):
        return env
    if os.path.isdir("/pixos"):
        return "/pixos"
    home = os.path.expanduser("~/pixos")
    if os.path.isdir(home):
        return home
    here = os.path.dirname(os.path.realpath(__file__))
    return os.path.abspath(os.path.join(here, "..", "..", ".."))


DEFAULT_SYSTEM_DIR = os.path.join(_pixos_root(), "system", "configuration", "config", "workflows")
DEFAULT_USER_DIR = os.path.join(os.path.expanduser("~"), ".config", "pixos", "workflows")


class WorkflowRegistry:
    def __init__(self, system_dir: Optional[str] = None, user_dir: Optional[str] = None):
        self.system_dir = system_dir or DEFAULT_SYSTEM_DIR
        self.user_dir = user_dir or DEFAULT_USER_DIR
        self._workflows: Dict[str, Dict[str, Any]] = {}
        self.reload()

    def reload(self):
        """Scans system and user directories and merges workflow packs."""
        self._workflows = {}
        # 1. System packs
        self._load_from_dir(self.system_dir)
        # 2. User packs (override or add)
        self._load_from_dir(self.user_dir)

    def _load_from_dir(self, directory: str):
        if not directory or not os.path.isdir(directory):
            return
        for fname in sorted(os.listdir(directory)):
            fpath = os.path.join(directory, fname)
            if not os.path.isfile(fpath):
                continue
            if fname.endswith(".json"):
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    self._register_data(data, source=fpath)
                except Exception as e:
                    print(f"Warning: Failed to load workflow pack {fpath}: {e}")
            elif fname.endswith((".yaml", ".yml")):
                try:
                    import yaml
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = yaml.safe_load(f)
                    self._register_data(data, source=fpath)
                except Exception as e:
                    print(f"Warning: Failed to load YAML workflow pack {fpath}: {e}")
            elif fname.endswith(".toml"):
                if tomllib is None:
                    print(f"Warning: Skipping TOML workflow pack {fpath} "
                          f"(no tomllib/tomli available)")
                    continue
                try:
                    with open(fpath, "rb") as f:
                        data = tomllib.load(f)
                    self._register_data(data, source=fpath)
                except Exception as e:
                    print(f"Warning: Failed to load TOML workflow pack {fpath}: {e}")

    def _register_data(self, data: Any, source: str):
        if not data:
            return
        if isinstance(data, dict):
            # Check if it's a pack containing a list of workflows
            if "workflows" in data and isinstance(data["workflows"], list):
                for wf in data["workflows"]:
                    self._register_single_workflow(wf, source=source)
            elif "id" in data:
                self._register_single_workflow(data, source=source)
        elif isinstance(data, list):
            for wf in data:
                self._register_single_workflow(wf, source=source)

    def _register_single_workflow(self, wf: Dict[str, Any], source: str):
        if not isinstance(wf, dict) or "id" not in wf:
            return
        w_id = str(wf["id"]).strip().lower()
        wf_copy = dict(wf)
        wf_copy["id"] = w_id
        wf_copy.setdefault("title", w_id.capitalize())
        wf_copy.setdefault("icon", "󰚩")
        wf_copy.setdefault("directive", f"/{w_id}")
        wf_copy.setdefault("hat", "developer")
        wf_copy.setdefault("description", "")
        wf_copy.setdefault("target_types", ["task", "calendar", "note"])
        wf_copy.setdefault("context", ["entity", "notes", "profile"])
        wf_copy["_source"] = source
        self._workflows[w_id] = wf_copy

    def list_workflows(self, target_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all workflows, optionally filtered by target entity type ('task', 'calendar', 'note')."""
        out = []
        for wf in self._workflows.values():
            if target_type:
                targets = [t.lower() for t in wf.get("target_types", [])]
                if target_type.lower() not in targets:
                    continue
            out.append(dict(wf))
        return out

    def get_workflow(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        if not workflow_id:
            return None
        return self._workflows.get(str(workflow_id).strip().lower())

    def build_prompt(
        self,
        workflow_or_id: Any,
        entity_type: str,
        entity_id: Any,
        entity_data: Dict[str, Any],
        profile: Optional[Dict[str, Any]] = None,
        git_info: Optional[Dict[str, Any]] = None,
        test_cmd: Optional[str] = None,
        node: Optional[str] = None,
        calendar_span: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Assembles the enriched agent prompt according to the workflow definition and context flags."""
        wf = workflow_or_id if isinstance(workflow_or_id, dict) else self.get_workflow(workflow_or_id)
        if not wf:
            directive = "/solve"
            title = "Solve"
            ctx_flags = ["entity", "notes", "profile"]
        else:
            directive = wf.get("directive", f"/{wf.get('id', 'solve')}")
            title = wf.get("title", wf.get("id", "Workflow"))
            ctx_flags = wf.get("context", ["entity", "notes", "profile"])

        profile = profile or {}
        git_info = git_info or {}

        ent_title = entity_data.get("title", f"{entity_type} #{entity_id}")
        lines = [
            f"{directive} {title}: {entity_type} #{entity_id} - {ent_title}",
            "",
            f"## Target {entity_type.capitalize()} Context",
            f"- **ID**: #{entity_id}",
            f"- **Title**: {ent_title}",
        ]

        if "priority" in entity_data and entity_data["priority"]:
            lines.append(f"- **Priority**: {str(entity_data['priority']).upper()}")
        if "due_date" in entity_data and entity_data["due_date"]:
            lines.append(f"- **Due Date**: {entity_data['due_date']}")
        if "start_time" in entity_data and entity_data["start_time"]:
            lines.append(f"- **Scheduled**: {entity_data['start_time']} -> {entity_data.get('end_time', '')}")

        if "profile" in ctx_flags and profile:
            lines.append(f"- **Account Profile**: {profile.get('display_name', 'Default')} ({profile.get('id', 'default')})")

        if node and node.lower() not in ("local", "localhost", "127.0.0.1", ""):
            lines.append(f"- **Compute Node Target**: `{node}` (remote fleet compute node)")

        if entity_data.get("description"):
            lines.extend(["", "### Description", entity_data["description"]])

        # Subtasks
        subtasks = entity_data.get("subtasks") or entity_data.get("breakdown") or []
        if subtasks:
            lines.extend(["", "### Subtask Breakdown"])
            for s in subtasks:
                mark = "[X]" if s.get("status") == "completed" else "[ ]"
                lines.append(f"- {mark} #{s.get('id', '?')} {s.get('title', '')}")

        # Linked Notes
        if "notes" in ctx_flags:
            notes = entity_data.get("linked_notes") or []
            if notes:
                lines.extend(["", "### Linked Notes"])
                for n in notes:
                    lines.append(f"- `{n}`")

        # Calendar span context
        if "calendar_span" in ctx_flags and calendar_span:
            lines.extend(["", "### Schedule / Agenda Context"])
            for ev in calendar_span.get("events", [])[:5]:
                lines.append(f"- 📅 {ev.get('start_time', '')} {ev.get('title', '')}")

        # Git context
        if "git" in ctx_flags and git_info:
            lines.extend(["", "### Git Workspace Context",
                          f"- Branch: `{git_info.get('branch', 'unknown')}`",
                          f"- Uncommitted Changes: `{git_info.get('dirty', False)}`"])

        if test_cmd:
            lines.extend(["", f"### Verification Gate", f"- Test Command: `{test_cmd}`"])

        return "\n".join(lines)

    def list_packs(self) -> List[Dict[str, Any]]:
        """Returns metadata for all discovered pack files."""
        packs = {}
        for directory, scope in [(self.system_dir, "system"), (self.user_dir, "user")]:
            if not directory or not os.path.isdir(directory):
                continue
            for fname in sorted(os.listdir(directory)):
                if not (fname.endswith(".json") or fname.endswith(".toml")
                        or fname.endswith((".yaml", ".yml"))):
                    continue
                fpath = os.path.join(directory, fname)
                try:
                    if fname.endswith(".json"):
                        with open(fpath, "r", encoding="utf-8") as f:
                            data = json.load(f)
                    elif fname.endswith(".toml"):
                        if tomllib is None:
                            continue
                        with open(fpath, "rb") as f:
                            data = tomllib.load(f)
                    else:
                        import yaml
                        with open(fpath, "r", encoding="utf-8") as f:
                            data = yaml.safe_load(f)
                    p_id = data.get("pack_id", os.path.splitext(fname)[0]) if isinstance(data, dict) else os.path.splitext(fname)[0]
                    w_count = len(data.get("workflows", [])) if isinstance(data, dict) and "workflows" in data else (len(data) if isinstance(data, list) else 1)
                    packs[p_id] = {
                        "pack_id": p_id,
                        "name": data.get("name", p_id) if isinstance(data, dict) else p_id,
                        "version": data.get("version", "1.0.0") if isinstance(data, dict) else "1.0.0",
                        "scope": scope,
                        "path": fpath,
                        "workflow_count": w_count
                    }
                except Exception:
                    pass
        return list(packs.values())

    @staticmethod
    def validate_pack_data(data: Any) -> List[str]:
        """Validates pack data dictionary. Returns list of error messages (empty if valid)."""
        errors = []
        if not isinstance(data, dict):
            return ["Root of workflow pack must be a JSON object / YAML mapping."]
        if "workflows" not in data or not isinstance(data["workflows"], list):
            return ["Pack must contain a 'workflows' list."]
        if not data["workflows"]:
            return ["Pack 'workflows' list cannot be empty."]

        valid_targets = {"task", "calendar", "note"}
        valid_contexts = {"entity", "notes", "calendar_span", "git", "profile"}

        for i, wf in enumerate(data["workflows"]):
            prefix = f"workflows[{i}]"
            if not isinstance(wf, dict):
                errors.append(f"{prefix} must be an object.")
                continue
            if not wf.get("id"):
                errors.append(f"{prefix} missing required 'id'.")
            elif not str(wf["id"]).replace("-", "").replace("_", "").isalnum():
                errors.append(f"{prefix} 'id' must be alphanumeric (hyphens and underscores allowed).")
            if not wf.get("title"):
                errors.append(f"{prefix} missing required 'title'.")
            directive = wf.get("directive", "")
            if directive and not directive.startswith("/"):
                errors.append(f"{prefix} 'directive' must begin with '/' (got '{directive}').")
            harness = wf.get("harness")
            if harness is not None:
                if not isinstance(harness, str):
                    errors.append(f"{prefix} 'harness' must be a string "
                                  f"(got {type(harness).__name__}).")
                elif harness.strip().lower() not in VALID_HARNESSES:
                    errors.append(f"{prefix} invalid harness '{harness}'. "
                                  f"Must be one of: {sorted(VALID_HARNESSES)}")
            targets = wf.get("target_types", [])
            if not isinstance(targets, list):
                errors.append(f"{prefix} 'target_types' must be a list.")
            else:
                for t in targets:
                    if str(t).lower() not in valid_targets:
                        errors.append(f"{prefix} invalid target_type '{t}'. Must be one of: {sorted(valid_targets)}")
            contexts = wf.get("context", [])
            if not isinstance(contexts, list):
                errors.append(f"{prefix} 'context' must be a list.")
            else:
                for c in contexts:
                    if str(c).lower() not in valid_contexts:
                        errors.append(f"{prefix} invalid context flag '{c}'. Must be one of: {sorted(valid_contexts)}")

        return errors


# Singleton instance
_DEFAULT_REGISTRY: Optional[WorkflowRegistry] = None


def get_default_registry() -> WorkflowRegistry:
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = WorkflowRegistry()
    return _DEFAULT_REGISTRY
