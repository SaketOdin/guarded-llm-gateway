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
CONTENTS: list[Any] = [
    "plain text",
    [{"type": "text", "text": "block"}],
    [{"type": "text", "text": "x", "citations": None}, {"type": "text", "text": "y"}],
]
EXTRAS: list[dict[str, Any]] = [
    {},
    {"thinking": {"type": "adaptive"}, "fallbacks": "default"},
    {"output_config": {"effort": "high"}},
    {"effort": "low", "stop_sequences": ["END"]},
    {"temperature": 1.0, "top_p": 0.9, "betas": ["b"]},
]


def _turns(content: Any, multi: bool) -> list[dict[str, Any]]:
    last = {"role": "user", "content": content}
    if not multi:
        return [last]
    return [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}, last]


def sample_bodies() -> list[dict[str, Any]]:
    bodies: list[dict[str, Any]] = []
    for system, content, extra, multi in itertools.product(SYSTEMS, CONTENTS, EXTRAS, (False, True)):
        body: dict[str, Any] = {"model": "fast", "messages": _turns(content, multi), **extra}
        if system is not None:
            body["system"] = system
        bodies.append(body)
    return bodies


def translate_sample(body: dict[str, Any]) -> dict[str, Any]:
    return to_gateway_request(body, default_model="fast", default_max_tokens=16000, trace_id="a" * 32,
                              app_id="support-bot", session_id="s")


def check_against_gateway_schema() -> tuple[int, list[str]]:
    """Returns (cases checked, failures). Raises ImportError if the gateway package is not installed."""
    from app.domain import MessagesRequest  # llm-gateway at the pinned commit (dev extra)

    failures: list[str] = []
    bodies = sample_bodies()
    for i, body in enumerate(bodies):
        try:
            MessagesRequest.model_validate(translate_sample(body))
        except Exception as exc:  # noqa: BLE001 - report every schema failure
            failures.append(f"case {i}: {exc}")
    return len(bodies), failures
