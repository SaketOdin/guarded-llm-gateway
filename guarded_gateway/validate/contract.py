"""Sample requests for the contract check: every translated request must pass the gateway's own schema."""

from __future__ import annotations

import itertools
from typing import Any

from guarded_gateway.translate import to_gateway_request

SYSTEMS: list[Any] = [
    None,
    "You are AcmeBot.",
    [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}}, {"type": "text", "text": "b"}],
]
PDF = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0x"},
       "title": "terms.pdf", "citations": {"enabled": True}}
CONTENTS: list[Any] = [
    "plain text",
    [{"type": "text", "text": "block"}],
    [{"type": "text", "text": "x", "citations": None}, {"type": "text", "text": "y", "cache_control": {"type": "x"}}],
    [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
     {"type": "text", "text": "what is this?"}],
    [PDF, {"type": "text", "text": "summarise"}],
    [{"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "kb article"}},
     {"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": "chunk"}]}},
     {"type": "text", "text": "answer from these"}],
    [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "order 42 shipped"}],
    [{"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
      "content": [{"type": "text", "text": "not found"}]}, {"type": "text", "text": "try again"}],
]
TOOLS = [{"name": "get_order_status", "description": "Order lookup",
          "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}}, "strict": True}]
EXTRAS: list[dict[str, Any]] = [
    {},
    {"thinking": {"type": "adaptive", "display": "summarized"}, "fallbacks": "default"},
    {"output_config": {"effort": "high", "format": {"type": "json_schema", "schema": {"type": "object"}}}},
    {"effort": "low", "stop_sequences": ["END"]},
    {"temperature": 1.0, "top_p": 0.9, "top_k": 5, "betas": ["b"]},
    {"tools": TOOLS, "tool_choice": {"type": "auto"}},
]


def _turns(content: Any, multi: bool) -> list[dict[str, Any]]:
    last = {"role": "user", "content": content}
    if not multi:
        return [last]
    assistant: Any = "a1"
    if isinstance(content, list) and any(b.get("type") == "tool_result" for b in content):
        assistant = [{"type": "thinking", "thinking": "", "signature": "sig"},
                     {"type": "text", "text": "Let me check."},
                     {"type": "tool_use", "id": "toolu_1", "name": "get_order_status", "input": {"order_id": "42"}}]
    return [{"role": "user", "content": "q1"}, {"role": "assistant", "content": assistant}, last]


def sample_bodies() -> list[dict[str, Any]]:
    bodies: list[dict[str, Any]] = []
    for system, content, extra, multi in itertools.product(SYSTEMS, CONTENTS, EXTRAS, (False, True)):
        body: dict[str, Any] = {"model": "fast", "messages": _turns(content, multi), **extra}
        if system is not None:
            body["system"] = system
        bodies.append(body)
    return bodies


def translate_sample(body: dict[str, Any], *, stream: bool = False) -> dict[str, Any]:
    return to_gateway_request(body, default_model="fast", default_max_tokens=16000, trace_id="a" * 32,
                              app_id="support-bot", session_id="s", stream=stream)


def check_against_gateway_schema() -> tuple[int, list[str]]:
    """Returns (cases checked, failures). Raises ImportError if the gateway package is not installed."""
    from app.domain import MessagesRequest  # llm-gateway at the pinned commit (dev extra)

    failures: list[str] = []
    bodies = sample_bodies()
    for i, body in enumerate(bodies):
        try:
            MessagesRequest.model_validate(translate_sample(body, stream=i % 2 == 1))
        except Exception as exc:  # noqa: BLE001 - report every schema failure
            failures.append(f"case {i}: {exc}")
    return len(bodies), failures
