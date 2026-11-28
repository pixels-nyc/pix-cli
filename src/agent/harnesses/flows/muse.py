"""Lazy flow driver for Meta Muse (`muse`)."""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.harnesses.flows import HarnessFlow

SESSION_PROFILES = Path.home() / ".config" / "muse" / "session_profiles.json"


SESSIONS_DIR = Path(os.environ.get("REAL_HOME") or Path.home()) / ".local" / "share" / "muse" / "sessions"


class MuseFlow(HarnessFlow):
    def resolve_conversation_id(self, conv_id: Optional[str]) -> Optional[str]:
        """muse stores sessions at sessions/YYYY/MM/DD/<id>/session.jsonl."""
        if not conv_id:
            return None
        pat = str(SESSIONS_DIR / "*" / "*" / "*" / conv_id / "session.jsonl")
        return conv_id if glob.glob(pat) else None

    def build_resume_args(self, conv_id: str) -> List[str]:
        flags = (self.cfg.get("handoff") or {}).get("resume_flags")
        if isinstance(flags, list) and flags:
            return [f.replace("{conv_id}", conv_id) for f in flags]
        return ["--conversation", conv_id]

    def get_conversation_locator(self) -> Dict[str, Any]:
        """Return Contract v2 conversation locator metadata for muse."""
        return dict((self.cfg.get("handoff") or {}).get("conversation_locator") or {})

    def resolve_mapped_account(self, conv_id: Optional[str]) -> Optional[str]:
        if not conv_id or not SESSION_PROFILES.is_file():
            return None
        try:
            data = json.loads(SESSION_PROFILES.read_text())
            if isinstance(data, dict):
                val = data.get(conv_id)
                return str(val) if val else None
        except Exception:
            pass
        return None

    def bind_conversation_account(self, conv_id: Optional[str], account: Optional[str]) -> None:
        if not conv_id or not account:
            return
        try:
            SESSION_PROFILES.parent.mkdir(parents=True, exist_ok=True)
            data: Dict[str, Any] = {}
            if SESSION_PROFILES.is_file():
                loaded = json.loads(SESSION_PROFILES.read_text())
                if isinstance(loaded, dict):
                    data = loaded
            data[conv_id] = account
            SESSION_PROFILES.write_text(json.dumps(data, indent=2))
        except Exception:
            pass
