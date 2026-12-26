"""Anthropic's web search tool is billed per search on top of tokens; budgets must see that cost."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.domain import MessagesRequest, Tenant, Usage
from app.pricing import cost_usd, estimate_cost_usd
from app.providers.base import BlockStart, ProviderError, ProviderRequest, ProviderResponse, StreamEvent
from app.providers.claude import _usage
from tests.conftest import MEMBER_KEY, ScriptedProvider, body


def search_tool(**extra: Any) -> dict[str, Any]:
    return {"type": "web_search_20250305", "name": "web_search", **extra}


def request(*tools: dict[str, Any]) -> MessagesRequest:
    return MessagesRequest(model="fast", max_tokens=100, messages=[{"role": "user", "content": "hi"}],
                           tools=list(tools) or None)


class SearchingProvider(ScriptedProvider):
    async def complete(self, req: ProviderRequest) -> ProviderResponse:
        resp = await super().complete(req)
        resp.usage.web_search_requests = 2
        return resp

    async def stream(self, req: ProviderRequest) -> AsyncIterator[StreamEvent]:
        yield BlockStart(0, {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}})
        raise ProviderError("reset", retryable=True)


def test_each_search_costs_one_cent_on_top_of_tokens() -> None:
    tokens = Usage(input_tokens=1000, output_tokens=1000)
    searched = tokens.model_copy(update={"web_search_requests": 3})
    extra = cost_usd("claude-haiku-5-5", searched) - cost_usd("claude-haiku-5-5", tokens)
    assert extra == pytest.approx(0.03)
    assert estimate_cost_usd("claude-haiku-5-5", 1000, 1000, 3) == pytest.approx(0.0306)


def test_adapter_reads_the_search_count() -> None:
    for tools, expected in ((SimpleNamespace(web_search_requests=2), 2), (None, 0)):
        raw = SimpleNamespace(input_tokens=1, output_tokens=1, server_tool_use=tools)
        assert _usage(raw).web_search_requests == expected


def test_max_searches_comes_from_max_uses_and_is_never_zero_when_unset() -> None:
    assert request(search_tool(max_uses=3)).max_web_searches() == 3
    assert request(search_tool()).max_web_searches() == 10
    own_tool = {"name": "web_search", "input_schema": {}}  # run by the caller, not billed by Anthropic
    assert request(own_tool).max_web_searches() == 0
    assert request().max_web_searches() == 0


def test_searches_reach_the_reported_cost(client_factory: Callable[..., TestClient]) -> None:
    client = client_factory(providers={"p1": SearchingProvider("p1"), "p2": ScriptedProvider("p2")})
    resp = client.post("/v1/messages", headers={"x-api-key": MEMBER_KEY},
                       json=body(model="fast", tools=[search_tool(max_uses=3)]))
    assert resp.status_code == 200, resp.text
    # 100 input + 50 output Haiku tokens, plus two searches.
    assert resp.json()["gateway"]["cost_usd"] == pytest.approx(0.02 + 0.000035)


def test_budget_too_small_for_the_allowed_searches_is_refused_before_the_call(
    client_factory: Callable[..., TestClient],
) -> None:
    p1 = SearchingProvider("p1")
    client = client_factory(providers={"p1": p1, "p2": ScriptedProvider("p2")})
    container = client.app.state.container  # type: ignore[attr-defined]
    container.keys.add("poor", Tenant("poor", "t", monthly_usd_budget=0.02))
    headers = {"x-api-key": "poor"}
    assert client.post("/v1/messages", headers=headers,
                       json=body(model="fast", tools=[search_tool(max_uses=3)])).status_code == 402
    assert not p1.calls
    assert client.post("/v1/messages", headers=headers, json=body(model="fast")).status_code == 200


def test_stream_cut_after_a_search_still_bills_the_search(client_factory: Callable[..., TestClient]) -> None:
    client = client_factory(providers={"p1": SearchingProvider("p1"), "p2": ScriptedProvider("p2")})
    resp = client.post("/v1/messages", headers={"x-api-key": MEMBER_KEY},
                       json=body(model="fast", stream=True, tools=[search_tool(max_uses=3)]))
    assert "event: error" in resp.text
    recorder = client.app.state.container.gateway.recorder  # type: ignore[attr-defined]
    client.portal.call(recorder.flush)  # type: ignore[union-attr]
    event = recorder.store.events[-1]
    assert event.status == "partial" and event.cost_usd > 0.01
