from __future__ import annotations

import pytest

from guarded_gateway.translate import InvalidRequest, UnsupportedRequest, precheck, to_gateway_request


def translate(body: dict, **kw):
    args = {"default_model": "fast", "default_max_tokens": 16000, "trace_id": "t" * 32, "app_id": "support-bot"}
    args.update(kw)
    return to_gateway_request(body, **args)


def test_blocks_and_settings_forwarded_platform_fields_dropped():
    tools = [{"name": "get_order_status", "input_schema": {"type": "object"}}]
    content = [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}},
               {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}}]
    body = {
        "model": "balanced", "max_tokens": 100,
        "system": [{"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"},
                    "citations": None}],
        "messages": [{"role": "user", "content": content}],
        "thinking": {"type": "adaptive"}, "fallbacks": "default", "betas": ["x"], "temperature": 0.2,
        "output_config": {"effort": "low"}, "tools": tools, "tool_choice": {"type": "auto"},
        "service_tier": "auto", "mcp_servers": [],
    }
    out = translate(body, session_id="sess")
    assert out == {
        "model": "balanced", "max_tokens": 100,
        "system": [{"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": content}],  # blocks as sent
        "thinking": {"type": "adaptive"}, "temperature": 0.2, "output_config": {"effort": "low"},
        "tools": tools, "tool_choice": {"type": "auto"},
        "metadata": {"trace_id": "t" * 32, "app_id": "support-bot", "session_hash": out["metadata"]["session_hash"]},
    }
    assert len(out["metadata"]["session_hash"]) == 16 and "sess" not in out["metadata"]["session_hash"]


def test_stream_flag_only_when_asked():
    body = {"stream": True, "messages": [{"role": "user", "content": "x"}]}
    assert "stream" not in translate(body)
    assert translate(body, stream=True)["stream"] is True


def test_defaults_applied_and_string_content_kept():
    out = translate({"messages": [{"role": "user", "content": "hello"}]})
    assert out["model"] == "fast" and out["max_tokens"] == 16000
    assert out["messages"] == [{"role": "user", "content": "hello"}]
    assert "system" not in out and "effort" not in out


@pytest.mark.parametrize("body", [
    {"stream": True, "messages": [{"role": "user", "content": "x"}]},
    {"tools": [{"name": "t"}], "messages": [{"role": "user", "content": "x"}]},
    {"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "text", "data": "d"}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "r"}]}]},
])
def test_carried_through_the_gateway(body):
    precheck(body)  # no exception


@pytest.mark.parametrize("body", [
    {"messages": [{"role": "user", "content": [{"type": "server_tool_use", "id": "a", "name": "w", "input": {}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "search_result", "source": "s", "content": []}]}]},
])
def test_block_types_the_gateway_cannot_carry(body):
    with pytest.raises(UnsupportedRequest):
        precheck(body)


@pytest.mark.parametrize("body", [
    {"messages": []},
    {"messages": [{"role": "assistant", "content": "x"}]},
    {"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "prefill"}]},
    {"messages": [{"role": "robot", "content": "x"}]},
    {"tools": "nope", "messages": [{"role": "user", "content": "x"}]},
    {"tools": [{"description": "no name"}], "messages": [{"role": "user", "content": "x"}]},
    {"system": [{"type": "image"}], "messages": [{"role": "user", "content": "x"}]},
])
def test_invalid(body):
    with pytest.raises(InvalidRequest):
        precheck(body)


def test_bad_effort_and_stop_sequences():
    with pytest.raises(InvalidRequest):
        translate({"effort": "turbo", "messages": [{"role": "user", "content": "x"}]})
    with pytest.raises(InvalidRequest):
        translate({"stop_sequences": [str(i) for i in range(9)], "messages": [{"role": "user", "content": "x"}]})
