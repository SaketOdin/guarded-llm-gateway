from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from lgr.config import Settings as LgrSettings

from guarded_gateway.app import build, create_app
from guarded_gateway.config import ROOT, Settings

GUARD_KEY = "test-guard-key"
APPS = ["default", "support-bot", "redteam", "failover-drill", "budget-drill", "ratelimit-drill", "loadtest"]
ENV = {f"GG_KEY_{a.upper().replace('-', '_')}": f"gw_test_{a}" for a in APPS}


def _user_text(req: dict[str, Any]) -> str:
    content = req["messages"][-1]["content"]
    return content if isinstance(content, str) else "".join(b["text"] for b in content)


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
        text = self.responder(body)
        return httpx.Response(200, headers={"x-request-id": rid, "x-gateway-cache": "miss",
                                            "x-gateway-provider": "fake-primary"}, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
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


def ask(client: TestClient, text: str, app: str = "support-bot", **body: Any) -> httpx.Response:
    payload = {"model": "fast", "max_tokens": 256, "messages": [{"role": "user", "content": text}], **body}
    return client.post("/v1/messages", json=payload,
                       headers={"X-API-Key": GUARD_KEY, "x-lgr-app": app, "x-lgr-session": "s1"})
