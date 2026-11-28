"""
PiX OS Hybrid Stream Protocol.

Provides auto-detection and serialization between raw Unix streams
(plain text / markdown / CLI flags) and structured JSON/JSONL pipeline envelopes.
"""

import sys
import json
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, Union


@dataclass
class StreamEnvelope:
    version: int = 1
    session_id: Optional[str] = None
    node: Optional[str] = None
    hat: Optional[str] = None
    auth_account: Optional[str] = None
    auth_provider: Optional[str] = None
    harness: Optional[str] = None
    task: Optional[str] = None
    payload: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    is_structured: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": "pixos_envelope",
            "version": self.version,
            "session_id": self.session_id,
            "node": self.node,
            "hat": self.hat,
            "auth_account": self.auth_account,
            "auth_provider": self.auth_provider,
            "harness": self.harness,
            "task": self.task,
            "payload": self.payload,
            "metadata": self.metadata,
        }

    def to_json(self, indent: Optional[int] = None) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def read_stream(source=sys.stdin) -> StreamEnvelope:
    """Read from stdin or a file-like object with hybrid auto-detection.
    
    If the content parses as a structured JSON envelope, extracts all metadata.
    Otherwise, treats the entire input as raw Unix stream payload.
    """
    if hasattr(source, "read"):
        content = source.read()
    else:
        content = str(source)

    content_stripped = content.strip()
    if not content_stripped:
        return StreamEnvelope(payload="", is_structured=False)

    if content_stripped.startswith("{") and content_stripped.endswith("}"):
        try:
            data = json.loads(content_stripped)
            if isinstance(data, dict):
                # Standard envelope format
                if data.get("type") == "pixos_envelope":
                    return StreamEnvelope(
                        version=data.get("version", 1),
                        session_id=data.get("session_id"),
                        node=data.get("node"),
                        hat=data.get("hat"),
                        auth_account=data.get("auth_account"),
                        auth_provider=data.get("auth_provider"),
                        harness=data.get("harness"),
                        task=data.get("task"),
                        payload=data.get("payload", ""),
                        metadata=data.get("metadata", {}),
                        is_structured=True,
                    )
                # Generic JSON object wrapper
                return StreamEnvelope(
                    payload=content,
                    metadata=data,
                    is_structured=True,
                )
        except Exception:
            pass

    # Raw Unix text / markdown stream
    return StreamEnvelope(
        payload=content,
        is_structured=False,
    )


def emit_stream(envelope: StreamEnvelope, as_envelope: bool = False, dest=sys.stdout):
    """Emit stream content: plain Unix text/markdown by default, or JSON envelope if requested."""
    if as_envelope:
        dest.write(envelope.to_json(indent=2) + "\n")
    else:
        dest.write(envelope.payload if envelope.payload.endswith("\n") else envelope.payload + "\n")
