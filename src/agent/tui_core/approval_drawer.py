"""Unified Approval Queue & Cross-Harness Steering Drawer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from agent.tui_core.actions import dispatch_action
from agent.tui_core.models import HarnessSessionView


@dataclass
class ApprovalDrawerState:
    """State for the interactive Approval Queue & Steering Drawer."""

    open: bool = False
    items: List[Dict[str, Any]] = field(default_factory=list)
    selected_idx: int = 0
    reply_mode: bool = False
    reply_buf: str = ""
    steer_mode: bool = False
    steer_buf: str = ""
    target_harness: str = "agy"
    target_session: str = ""
    target_socket: str = ""
    status_message: str = ""

    def current_item(self) -> Optional[Dict[str, Any]]:
        if not self.items:
            return None
        idx = max(0, min(self.selected_idx, len(self.items) - 1))
        return self.items[idx]


def translate_steering_command(cmd_text: str, target_harness: str = "agy") -> Dict[str, Any]:
    """Translate a slash command (including /model and /mode) for target_harness."""
    raw = (cmd_text or "").strip()
    harness = (target_harness or "agy").strip().lower()
    if not raw.startswith("/"):
        return {
            "raw": raw,
            "translated": raw,
            "target_harness": harness,
            "kind": "text",
            "preview": raw,
        }

    parts = raw.split(None, 1)
    head = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if head in ("/model", "/mode"):
        return {
            "raw": raw,
            "translated": raw,
            "target_harness": harness,
            "kind": head.lstrip("/"),
            "preview": f"[{harness}] {raw}",
        }

    translated = raw
    try:
        from agent.slash_translator import translate_command
        res = translate_command(raw, to_harness=harness)
        if isinstance(res, tuple) and res and res[0]:
            translated = str(res[0])
        elif isinstance(res, str) and res:
            translated = f"{res} {rest}".strip() if rest else res
    except Exception:
        pass

    return {
        "raw": raw,
        "translated": translated,
        "target_harness": harness,
        "kind": "slash",
        "preview": f"[{harness}] {raw} -> {translated}" if translated != raw else f"[{harness}] {translated}",
    }


def render_approval_drawer(state: ApprovalDrawerState, width: int = 72) -> List[str]:
    """Render the Approval Queue & Steering Drawer lines."""
    w = max(32, int(width))
    lines: List[str] = [
        f" Approval Queue ({len(state.items)} pending) ".center(w, "="),
        " [y] Approve  [n] Deny  [r] Reply  [s] /swarm  [Enter] Jump  [:] Steer ",
    ]
    if not state.items:
        lines.append("  No pending approvals.")
    else:
        for idx, it in enumerate(state.items[:8]):
            marker = ">" if idx == state.selected_idx else " "
            tier = str(it.get("risk_tier") or "unknown")
            harn = str(it.get("harness") or "unknown").upper()
            sess = str(it.get("session") or it.get("run_id") or "-")
            prompt = str(it.get("prompt_text") or "").splitlines()[0] if it.get("prompt_text") else ""
            row = f"{marker} [{harn}] ({tier}) {sess}: {prompt}"
            lines.append(row[:w])

    if state.reply_mode:
        lines.append(f" Reply> {state.reply_buf}_"[:w])
    if state.steer_mode:
        tx = translate_steering_command(state.steer_buf, state.target_harness)
        lines.append(f" Steer ({state.target_harness})> {state.steer_buf}_"[:w])
        if state.steer_buf.strip():
            lines.append(f" Preview: {tx['preview']}"[:w])
    if state.status_message:
        lines.append(f" Status: {state.status_message}"[:w])
    return lines


def _normalize_key(key: Any) -> str:
    if isinstance(key, int):
        if key in (10, 13):
            return "\n"
        if key == 27:
            return "\x1b"
        if key in (8, 127):
            return "\x7f"
        if 0 <= key <= 0x10FFFF:
            return chr(key)
        return ""
    return str(key or "")


def handle_approval_drawer_key(
    state: ApprovalDrawerState,
    key: Any,
    *,
    queue: Any = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Handle a keypress inside the Approval Queue / Steering Drawer."""
    k = _normalize_key(key)
    if not k:
        return {"handled": False, "action": ""}

    if state.steer_mode:
        if k == "\x1b":
            state.steer_mode = False
            state.steer_buf = ""
            return {"handled": True, "action": "steer_cancel"}
        if k in ("\n", "\r"):
            raw = state.steer_buf.strip()
            tx = translate_steering_command(raw, state.target_harness)
            state.steer_mode = False
            state.steer_buf = ""
            if not raw:
                return {"handled": True, "action": "steer_empty"}
            cur = state.current_item() or {}
            view = HarnessSessionView(
                run_id=str(cur.get("run_id") or ""),
                session=state.target_session or str(cur.get("session") or ""),
                socket=state.target_socket or str(cur.get("socket") or ""),
                harness=state.target_harness,
            )
            res = dispatch_action("steer", view, dry_run=dry_run, text=tx["translated"])
            state.status_message = res.message
            return {"handled": True, "action": "steer", "translation": tx, "result": res}
        if k == "\x7f":
            state.steer_buf = state.steer_buf[:-1]
            return {"handled": True, "action": "steer_backspace"}
        if len(k) == 1 and k.isprintable():
            state.steer_buf += k
            return {"handled": True, "action": "steer_input"}
        return {"handled": True, "action": "steer_noop"}

    if state.reply_mode:
        if k == "\x1b":
            state.reply_mode = False
            state.reply_buf = ""
            return {"handled": True, "action": "reply_cancel"}
        if k in ("\n", "\r"):
            reply_text = state.reply_buf.strip()
            state.reply_mode = False
            state.reply_buf = ""
            cur = state.current_item()
            if cur and queue is not None and cur.get("id"):
                queue.resolve(cur["id"], "approve", by="operator", reply=reply_text)
                state.items = [it for it in state.items if it.get("id") != cur["id"]]
            state.status_message = f"Replied: {reply_text}"
            return {"handled": True, "action": "reply", "reply": reply_text, "item": cur}
        if k == "\x7f":
            state.reply_buf = state.reply_buf[:-1]
            return {"handled": True, "action": "reply_backspace"}
        if len(k) == 1 and k.isprintable():
            state.reply_buf += k
            return {"handled": True, "action": "reply_input"}
        return {"handled": True, "action": "reply_noop"}

    if k in ("\x1b", "q", "Q"):
        state.open = False
        return {"handled": True, "action": "close"}
    if k == ":":
        state.steer_mode = True
        state.steer_buf = ""
        return {"handled": True, "action": "steer_open"}
    if k in ("j",):
        if state.items:
            state.selected_idx = min(len(state.items) - 1, state.selected_idx + 1)
        return {"handled": True, "action": "move_down"}
    if k in ("k",):
        if state.items:
            state.selected_idx = max(0, state.selected_idx - 1)
        return {"handled": True, "action": "move_up"}

    cur = state.current_item()
    if k == "y":
        if cur and queue is not None and cur.get("id"):
            queue.resolve(cur["id"], "approve", by="operator")
            state.items = [it for it in state.items if it.get("id") != cur["id"]]
        state.status_message = "Approved"
        return {"handled": True, "action": "approve", "item": cur}
    if k == "n":
        if cur and queue is not None and cur.get("id"):
            queue.resolve(cur["id"], "deny", by="operator")
            state.items = [it for it in state.items if it.get("id") != cur["id"]]
        state.status_message = "Denied"
        return {"handled": True, "action": "deny", "item": cur}
    if k == "r":
        state.reply_mode = True
        state.reply_buf = ""
        return {"handled": True, "action": "reply_open"}
    if k == "s":
        if cur and queue is not None and cur.get("id"):
            queue.resolve(cur["id"], "delegate", by="operator")
            state.items = [it for it in state.items if it.get("id") != cur["id"]]
        state.status_message = "Delegated to /swarm"
        return {"handled": True, "action": "delegate", "item": cur}
    if k in ("\n", "\r"):
        if cur:
            return {
                "handled": True,
                "action": "jump",
                "session": cur.get("session", ""),
                "socket": cur.get("socket", ""),
                "item": cur,
            }
        return {"handled": True, "action": "jump_empty"}

    return {"handled": False, "action": ""}
