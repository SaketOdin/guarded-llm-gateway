"""Translate a Messages API request (as the guard received it) into the llm-gateway's request schema.

The gateway's ``MessagesRequest`` uses ``extra="forbid"`` on the request, each message and each
text block, and accepts only text content. So this module *builds* a new request from an allow-list
of fields instead of forwarding the body, and rejects what the gateway cannot carry with a clear
400 before any scanning or spending happens.
"""

from __future__ import annotations

import hashlib
from typing import Any

EFFORTS = {"low", "medium", "high", "xhigh", "max"}
MAX_STOP_SEQUENCES = 8  # gateway limit

# Fields the guard accepts but the gateway applies its own policy for: dropped, never forwarded.
DROPPED_FIELDS = {"thinking", "fallbacks", "betas", "temperature", "top_p", "top_k", "output_config",
                  "service_tier", "container", "mcp_servers", "context_management", "inference_geo"}
# Fields that would change behaviour the gateway cannot provide: rejected.
UNSUPPORTED_FIELDS = {"tools", "tool_choice"}


class UnsupportedRequest(ValueError):
    """The request needs something the gateway cannot carry in v1 (tools, documents, images, streaming)."""


class InvalidRequest(ValueError):
    """The request is malformed in a way the caller must fix (empty, prefill, bad types)."""


def _text_of(content: Any, where: str) -> str | list[dict[str, str]]:
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        raise InvalidRequest(f"{where}: content must be a string or a non-empty list of blocks")
    blocks: list[dict[str, str]] = []
    for i, block in enumerate(content):
        if not isinstance(block, dict):
            raise InvalidRequest(f"{where}.content[{i}]: must be an object")
        btype = block.get("type")
        if btype != "text":
            raise UnsupportedRequest(
                f"{where}.content[{i}]: block type '{btype}' is not supported through the gateway yet "
                "(text only: tools, documents and images are not carried in v1)")
        text = block.get("text")
        if not isinstance(text, str):
            raise InvalidRequest(f"{where}.content[{i}]: text block needs a string 'text'")
        blocks.append({"type": "text", "text": text})  # strips cache_control, citations, ...
    return blocks


def precheck(body: dict[str, Any]) -> None:
    """Cheap structural checks run before the guard scans anything."""
    if body.get("stream"):
        raise UnsupportedRequest("stream=true is not supported through the guard yet (outputs are scanned whole)")
    present = sorted(UNSUPPORTED_FIELDS & set(body))
    if present:
        raise UnsupportedRequest(f"{', '.join(present)}: tool use is not supported through the gateway yet")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise InvalidRequest("messages must be a non-empty list")
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            raise InvalidRequest(f"messages[{i}]: role must be 'user' or 'assistant'")
        _text_of(msg.get("content"), f"messages[{i}]")
    if messages[0].get("role") != "user":
        raise InvalidRequest("the first message must have role 'user'")
    if messages[-1].get("role") != "user":
        raise InvalidRequest("the last message must have role 'user' (assistant prefill is not supported)")
    system = body.get("system")
    if system is not None and not isinstance(system, str):
        _text_of(system, "system")


def system_text(system: Any) -> str:
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    return "".join(b.get("text", "") for b in system if isinstance(b, dict))


def session_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()[:16] if session_id else ""


def to_gateway_request(
    body: dict[str, Any],
    *,
    default_model: str,
    default_max_tokens: int,
    trace_id: str,
    app_id: str,
    session_id: str = "",
) -> dict[str, Any]:
    """Build the gateway request from an allow-list of fields. ``body`` has already been scanned."""
    precheck(body)
    out: dict[str, Any] = {
        "model": str(body.get("model") or default_model),
        "messages": [
            {"role": m["role"], "content": _text_of(m["content"], f"messages[{i}]")}
            for i, m in enumerate(body["messages"])
        ],
        "max_tokens": int(body.get("max_tokens") or default_max_tokens),
    }
    sys_text = system_text(body.get("system"))
    if sys_text:
        out["system"] = sys_text
    stops = body.get("stop_sequences")
    if stops:
        if not isinstance(stops, list) or len(stops) > MAX_STOP_SEQUENCES:
            raise InvalidRequest(f"stop_sequences must be a list of at most {MAX_STOP_SEQUENCES} strings")
        out["stop_sequences"] = [str(s) for s in stops]
    effort = body.get("effort") or (body.get("output_config") or {}).get("effort")
    if effort:
        if effort not in EFFORTS:
            raise InvalidRequest(f"effort must be one of {sorted(EFFORTS)}")
        out["effort"] = effort
    metadata = {"trace_id": trace_id, "app_id": app_id}
    if session_id:
        metadata["session_hash"] = session_hash(session_id)
    out["metadata"] = metadata
    return out
