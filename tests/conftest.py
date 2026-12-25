from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from guarded_gateway.app import build, create_app
from guarded_gateway.config import ROOT, Settings
from lgr.config import Settings as LgrSettings

GUARD_KEY = "test-guard-key"
APPS = ["default", "support-bot", "redteam", "failover-drill", "budget-drill", "ratelimit-drill", "loadtest"]
ENV = {f"GG_KEY_{a.upper().replace('-', '_')}": f"gw_test_{a}" for a in APPS}


def _user_text(req: dict[str, Any]) -> str:
    content = req["messages"][-1]["content"]
    return content if isinstance(content, str) else "".join(b.get("text", "") for b in content)


def _sse(event: dict[str, Any]) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()


def stream_events(blocks: list[dict[str, Any]], stop_reason: str, chunk: int = 16) -> list[dict[str, Any]]:
    """The gateway's SSE events for a message made of ``blocks`` (text in ``chunk``-sized deltas)."""
    events: list[dict[str, Any]] = [{"type": "message_start", "message": {
        "id": "msg_s", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [],
        "stop_reason": None, "usage": {"input_tokens": 0, "output_tokens": 0}}}]
    for i, b in enumerate(blocks):
        if b["type"] == "text":
            events.append({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
            for j in range(0, len(b["text"]), chunk):
                events.append({"type": "content_block_delta", "index": i,
                               "delta": {"type": "text_delta", "text": b["text"][j:j + chunk]}})
        elif b["type"] == "tool_use":
            events.append({"type": "content_block_start", "index": i, "content_block": {**b, "input": {}}})
            raw = json.dumps(b["input"])
            for j in range(0, len(raw), 8):
                events.append({"type": "content_block_delta", "index": i,
                               "delta": {"type": "input_json_delta", "partial_json": raw[j:j + 8]}})
        elif b["type"] == "thinking":
            events.append({"type": "content_block_start", "index": i,
                           "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            events.append({"type": "content_block_delta", "index": i,
                           "delta": {"type": "thinking_delta", "thinking": b["thinking"]}})
            events.append({"type": "content_block_delta", "index": i,
                           "delta": {"type": "signature_delta", "signature": b.get("signature", "sig")}})
        else:
            events.append({"type": "content_block_start", "index": i, "content_block": b})
        events.append({"type": "content_block_stop", "index": i})
    events.append({"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                   "usage": {"input_tokens": 10, "output_tokens": 5},
                   "gateway": {"provider": "fake-primary", "cache": "miss", "cost_usd": 0.000004}})
    events.append({"type": "message_stop"})
    return events


@dataclass
class FakeGateway:
    """Stands in for llm-gateway over httpx.MockTransport. Records every request it receives."""

    requests: list[dict[str, Any]] = field(default_factory=list)
    headers: list[dict[str, str]] = field(default_factory=list)
    responder: Callable[[dict[str, Any]], str] = _user_text  # default: echo the last user text
    status: int = 200
    error: dict[str, Any] | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    raise_exc: Exception | None = None
    # Full content blocks to answer with (tool_use, thinking...); overrides ``responder``.
    blocks: list[dict[str, Any]] | Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None
    stop_reason: str = "end_turn"
    events_sent: int = 0  # SSE events the guard actually pulled from a streamed answer
    events_total: int = 0

    def _content(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        if callable(self.blocks):
            return self.blocks(body)
        return self.blocks if self.blocks is not None else [{"type": "text", "text": self.responder(body)}]

    def _stream(self, body: dict[str, Any], rid: str) -> httpx.Response:
        events = stream_events(self._content(body), self.stop_reason)
        self.events_total = len(events)
        self.events_sent = 0
        fake = self

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):  # type: ignore[override]
                for e in events:
                    fake.events_sent += 1
                    yield _sse(e)

        return httpx.Response(200, headers={"x-request-id": rid, "content-type": "text/event-stream"},
                              stream=Body())

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.raise_exc is not None:
            raise self.raise_exc
        body = json.loads(request.content)
        self.requests.append(body)
        self.headers.append(dict(request.headers))
        rid = request.headers.get("x-request-id", "rid")
        if self.status != 200:
            return httpx.Response(self.status, json={"type": "error", "error": self.error or {}, "request_id": rid},
                                  headers={"x-request-id": rid, **self.extra_headers})
        if body.get("stream"):
            return self._stream(body, rid)
        return httpx.Response(200, headers={"x-request-id": rid, "x-gateway-cache": "miss",
                                            "x-gateway-provider": "fake-primary"}, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": self._content(body), "stop_reason": self.stop_reason,
            "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0},
            "gateway": {"alias": body["model"], "provider": "fake-primary", "cache": "miss", "attempts": 1,
                        "cost_usd": 0.000004, "latency_ms": 3.0, "provider_latency_ms": 2.0, "request_id": rid},
        })


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def settings() -> Settings:
    return Settings(policy_path=str(ROOT / "policies" / "stack.yaml"), apps_file=str(ROOT / "config" / "apps.yaml"),
                    gateway_url="http://gateway:8000", canary_secret="test-secret")


@pytest.fixture
def client(settings: Settings, gateway: FakeGateway) -> Iterator[TestClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(gateway.handler))
    lgr_settings = LgrSettings(policy_path=settings.policy_path, upstream_provider="echo",
                               api_keys=f"{GUARD_KEY}:*")
    container = build(settings, lgr_settings=lgr_settings, env=ENV, client=http)
    with TestClient(create_app(settings, container)) as c:
        yield c


HEADERS = {"X-API-Key": GUARD_KEY, "x-lgr-session": "s1"}


def ask(client: TestClient, text: str | list[dict[str, Any]], app: str = "support-bot", **body: Any) -> httpx.Response:
    payload = {"model": "fast", "max_tokens": 256, "messages": [{"role": "user", "content": text}], **body}
    return client.post("/v1/messages", json=payload, headers={**HEADERS, "x-lgr-app": app})


def ask_stream(client: TestClient, text: str | list[dict[str, Any]], app: str = "support-bot",
               **body: Any) -> tuple[httpx.Response, list[dict[str, Any]]]:
    """POST with stream=true; returns the response and its parsed SSE events (or [] for a JSON error)."""
    payload = {"model": "fast", "max_tokens": 256, "stream": True,
               "messages": [{"role": "user", "content": text}], **body}
    with client.stream("POST", "/v1/messages", json=payload, headers={**HEADERS, "x-lgr-app": app}) as r:
        raw = "".join(r.iter_text())
    if not r.headers.get("content-type", "").startswith("text/event-stream"):
        r._content = raw.encode()  # let r.json() work on the error body
        return r, []
    events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
    return r, events


def streamed_text(events: list[dict[str, Any]]) -> str:
    return "".join(e["delta"].get("text", "") for e in events
                   if e["type"] == "content_block_delta" and e["delta"]["type"] == "text_delta")
