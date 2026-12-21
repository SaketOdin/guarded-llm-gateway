"""Translate a Messages API request (as the guard received it) into the llm-gateway's request schema.

The gateway's ``MessagesRequest`` uses ``extra="forbid"`` on the request, so this module *builds* a
new request from an allow-list of top-level fields instead of forwarding the body. Content blocks,
tools and model settings (``thinking``, ``output_config``, sampling) are forwarded as sent: whether a
model accepts a setting is the model's call, and its 400 reaches the caller.

Block types the gateway cannot carry (server tools, search results, container uploads) are rejected
with a clear 400 before any scanning or spending happens.
"""

from __future__ import annotations

import hashlib
from typing import Any

EFFORTS = {"low", "medium", "high", "xhigh", "max"}
MAX_STOP_SEQUENCES = 8  # gateway limit

# Content block types the gateway forwards (its ``BlockType``).
GATEWAY_BLOCK_TYPES = {"text", "image", "document", "tool_use", "tool_result", "thinking", "redacted_thinking"}
# Top-level fields forwarded as sent.
FORWARDED_FIELDS = ("tools", "tool_choice", "thinking", "output_config", "temperature", "top_p", "top_k")
# Fields the guard accepts but the gateway decides for itself (routing, platform features): dropped.
DROPPED_FIELDS = {"fallbacks", "betas", "service_tier", "container", "mcp_servers", "context_management",
                  "inference_geo"}
# System-prompt block keys the gateway's TextBlock accepts.
SYSTEM_BLOCK_KEYS = ("type", "text", "cache_control")


class UnsupportedRequest(ValueError):
    """The request needs something the gateway cannot carry (server-side tools, unknown block types)."""


class InvalidRequest(ValueError):
    """The request is malformed in a way the caller must fix (empty, prefill, bad types)."""


def _check_blocks(content: Any, where: str) -> None:
    if isinstance(content, str):
        return
    if not isinstance(content, list) or not content:
        raise InvalidRequest(f"{where}: content must be a string or a non-empty list of blocks")
    for i, block in enumerate(content):
        if not isinstance(block, dict):
            raise InvalidRequest(f"{where}.content[{i}]: must be an object")
        btype = block.get("type")
        if btype not in GATEWAY_BLOCK_TYPES:
            raise UnsupportedRequest(
                f"{where}.content[{i}]: block type '{btype}' is not carried by the gateway "
                f"(supported: {', '.join(sorted(GATEWAY_BLOCK_TYPES))})")
        if btype == "text" and not isinstance(block.get("text"), str):
            raise InvalidRequest(f"{where}.content[{i}]: text block needs a string 'text'")


def _check_tools(tools: Any) -> None:
    if tools is None:
        return
    if not isinstance(tools, list):
        raise InvalidRequest("tools must be a list")
    for i, tool in enumerate(tools):
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise InvalidRequest(f"tools[{i}]: each tool needs a string 'name'")


def tool_names(body: dict[str, Any]) -> list[str]:
    return [str(t.get("name")) for t in body.get("tools") or [] if isinstance(t, dict)]


def precheck(body: dict[str, Any]) -> None:
    """Cheap structural checks run before the guard scans anything."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise InvalidRequest("messages must be a non-empty list")
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            raise InvalidRequest(f"messages[{i}]: role must be 'user' or 'assistant'")
        _check_blocks(msg.get("content"), f"messages[{i}]")
    if messages[0].get("role") != "user":
        raise InvalidRequest("the first message must have role 'user'")
    if messages[-1].get("role") != "user":
        raise InvalidRequest("the last message must have role 'user' (assistant prefill is not supported)")
    system = body.get("system")
    system_ok = system is None or isinstance(system, str) or (
        isinstance(system, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in system))
    if not system_ok:
        raise InvalidRequest("system must be a string or a list of text blocks")
    _check_tools(body.get("tools"))


def system_text(system: Any) -> str:
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    return "".join(b.get("text", "") for b in system if isinstance(b, dict))


def _system_wire(system: Any) -> str | list[dict[str, Any]] | None:
    if system is None or isinstance(system, str):
        return system or None
    blocks = [{k: b[k] for k in SYSTEM_BLOCK_KEYS if k in b} for b in system if isinstance(b, dict)]
    return blocks or None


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
    stream: bool = False,
) -> dict[str, Any]:
    """Build the gateway request from an allow-list of fields. ``body`` has already been scanned."""
    precheck(body)
    out: dict[str, Any] = {
        "model": str(body.get("model") or default_model),
        "messages": [{"role": m["role"], "content": m["content"]} for m in body["messages"]],
        "max_tokens": int(body.get("max_tokens") or default_max_tokens),
    }
    system = _system_wire(body.get("system"))
    if system:
        out["system"] = system
    stops = body.get("stop_sequences")
    if stops:
        if not isinstance(stops, list) or len(stops) > MAX_STOP_SEQUENCES:
            raise InvalidRequest(f"stop_sequences must be a list of at most {MAX_STOP_SEQUENCES} strings")
        out["stop_sequences"] = [str(s) for s in stops]
    effort = body.get("effort")
    if effort:
        if effort not in EFFORTS:
            raise InvalidRequest(f"effort must be one of {sorted(EFFORTS)}")
        out["effort"] = effort
    for name in FORWARDED_FIELDS:
        if body.get(name) is not None:
            out[name] = body[name]
    if stream:
        out["stream"] = True
    metadata = {"trace_id": trace_id, "app_id": app_id}
    if session_id:
        metadata["session_hash"] = session_hash(session_id)
    out["metadata"] = metadata
    return out
