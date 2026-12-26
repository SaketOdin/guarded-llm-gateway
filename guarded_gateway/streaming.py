"""Streamed answers, scanned as they are generated.

The guard relays the gateway's SSE stream to the app while running the output rules on it:

* **Text** is released with a hold-back window: every ``SCAN_EVERY`` new characters the whole block
  so far is scanned, and only text that ends at least ``HOLDBACK`` characters before the newest
  character is sent. A canary, key, e-mail address or link shorter than the window is therefore
  always seen whole before any of it leaves. Redactions are applied to what is sent, and reversible
  input redactions are restored for the app, as in the non-streamed path.
* **Tool calls** are buffered until the block is complete, then checked against the app's tool
  allowlist and scanned (arguments) before they are sent; a refused call becomes a text notice.
* **Thinking** blocks are buffered and scanned whole (they are signed, so they cannot be edited: one
  that needs redaction is dropped).
* A **blocking** hit sends an SSE ``error`` event and closes the gateway connection, which stops
  generation upstream; the gateway bills only what was generated up to that point.

What the app received before a block stays received: the hold-back window bounds how much of a
violation can leak (nothing, for patterns shorter than the window), it is not a retraction.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx

from guarded_gateway.metrics import OUTPUT_BLOCKED, STREAMS
from guarded_gateway.upstream import CallContext, GatewayUpstream
from lgr.domain import Action, Decision, Direction
from lgr.llm.claude import UpstreamError
from lgr.redaction import vault_key

if TYPE_CHECKING:
    from guarded_gateway.proxy import GatewayGuardedProxy
    from lgr.proxy import ProxyResult

HOLDBACK = 256
SCAN_EVERY = 64


class StreamBlocked(Exception):
    def __init__(self, decision: Decision | None, reason: str) -> None:
        super().__init__(reason)
        self.decision = decision
        self.reason = reason


def sse(event: dict[str, Any]) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n".encode()


async def iter_sse(resp: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    data: list[str] = []
    async for line in resp.aiter_lines():
        if line.startswith("data:"):
            data.append(line[5:].strip())
        elif not line and data:
            try:
                event = json.loads("\n".join(data))
            except ValueError:
                event = None
            data = []
            if isinstance(event, dict) and "type" in event:
                yield event
    if data:
        try:
            event = json.loads("\n".join(data))
        except ValueError:
            return
        if isinstance(event, dict) and "type" in event:
            yield event


@dataclass
class _Block:
    index: int  # the index the app sees
    start: dict[str, Any]
    raw: str = ""  # text / thinking / tool input JSON so far
    signature: str = ""
    sent: str = ""  # text already sent to the app (after redaction / restore)
    scanned_at: int = 0


@dataclass
class GuardedStream:
    """An open, guarded stream: ``events`` yields SSE bytes for the app."""

    headers: dict[str, str]
    events: AsyncIterator[bytes]


@dataclass
class _Relay:
    proxy: GatewayGuardedProxy
    resp: httpx.Response
    ctx: CallContext
    app_id: str
    session_id: str
    blocks: dict[int, _Block] = field(default_factory=dict)
    next_index: int = 0
    tool_removed: bool = False
    tool_sent: bool = False
    output_decisions: list[Decision] = field(default_factory=list)

    @property
    def engine(self) -> Any:
        return self.proxy.engine

    def _view(self, decision: Decision, raw: str) -> str:
        text = decision.output_text(raw)
        policy = self.engine.policy(self.app_id)
        if policy.reversible_redaction and self.session_id:
            text = self.engine.vault.restore(vault_key(self.app_id, self.session_id), text)
        return text

    async def _scan_text(self, block: _Block, *, final: bool) -> list[bytes]:
        # No session id: output redactions are irreversible ([REDACTED:label]); only placeholders
        # created from the *input* are restored for the app.
        d = await self.engine.scan(block.raw, Direction.OUTPUT, self.app_id,
                                   extra={"mode": "proxy-stream"})
        block.scanned_at = len(block.raw)
        if d.blocked:
            raise StreamBlocked(d, "response withheld by output policy")
        if final:
            self.output_decisions.append(d)
        view = self._view(d, block.raw)
        safe = view if final else view[: max(0, len(view) - HOLDBACK)]
        if not safe.startswith(block.sent):
            # A redaction reached into text already sent (a match longer than the window): it
            # cannot be taken back, so stop here rather than send an inconsistent answer.
            raise StreamBlocked(d, "redaction overlaps text already streamed")
        new = safe[len(block.sent):]
        if not new:
            return []
        block.sent = safe
        return [sse({"type": "content_block_delta", "index": block.index,
                     "delta": {"type": "text_delta", "text": new}})]

    async def _finish_tool(self, block: _Block) -> list[bytes]:
        try:
            args = json.loads(block.raw) if block.raw.strip() else {}
        except ValueError:
            args = {}
        name = str(block.start.get("name", ""))
        td = self.engine.check_tool(self.app_id, name)
        d = await self.engine.scan(json.dumps(args), Direction.OUTPUT, self.app_id,
                                   extra={"mode": "proxy-stream", "tool": name})
        self.output_decisions.append(d)
        if td.allowed and not d.blocked:
            self.tool_sent = True
            return [
                sse({"type": "content_block_start", "index": block.index, "content_block": {**block.start,
                                                                                         "input": {}}}),
                sse({"type": "content_block_delta", "index": block.index,
                     "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)}}),
                sse({"type": "content_block_stop", "index": block.index}),
            ]
        self.tool_removed = True
        why = td.reason if not td.allowed else "tool arguments violate output policy"
        notice = f"[tool call '{name}' blocked by guardrails: {why}]"
        return [
            sse({"type": "content_block_start", "index": block.index, "content_block": {"type": "text", "text": ""}}),
            sse({"type": "content_block_delta", "index": block.index, "delta": {"type": "text_delta", "text": notice}}),
            sse({"type": "content_block_stop", "index": block.index}),
        ]

    async def _thinking_ok(self, block: _Block) -> bool:
        """False: leave the block out (needs redaction, and signed blocks cannot be edited)."""
        if not block.raw:
            return True
        d = await self.engine.scan(block.raw, Direction.OUTPUT, self.app_id,
                                   extra={"mode": "proxy-stream", "source": "thinking"})
        if d.blocked:
            raise StreamBlocked(d, "response withheld by output policy")
        return d.action is not Action.REDACT

    @staticmethod
    def _thinking_frames(block: _Block) -> list[bytes]:
        out = [sse({"type": "content_block_start", "index": block.index,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""}})]
        if block.raw:
            out.append(sse({"type": "content_block_delta", "index": block.index,
                            "delta": {"type": "thinking_delta", "thinking": block.raw}}))
        if block.signature:
            out.append(sse({"type": "content_block_delta", "index": block.index,
                            "delta": {"type": "signature_delta", "signature": block.signature}}))
        out.append(sse({"type": "content_block_stop", "index": block.index}))
        return out

    def _open(self, upstream_index: int, start: dict[str, Any]) -> _Block:
        block = _Block(index=-1, start=start)
        self.blocks[upstream_index] = block
        return block

    def _assign(self, block: _Block) -> None:
        if block.index < 0:
            block.index = self.next_index
            self.next_index += 1

    async def handle(self, event: dict[str, Any]) -> list[bytes]:
        etype = event["type"]
        if etype == "content_block_start":
            start = dict(event.get("content_block") or {})
            block = self._open(int(event.get("index", 0)), start)
            if start.get("type") == "text":
                self._assign(block)
                block.raw = str(start.get("text") or "")
                return [sse({"type": "content_block_start", "index": block.index,
                             "content_block": {"type": "text", "text": ""}})]
            if start.get("type") == "thinking":
                block.raw = str(start.get("thinking") or "")
                block.signature = str(start.get("signature") or "")
            return []  # tool_use, thinking and anything else: buffered until complete
        if etype == "content_block_delta":
            open_block = self.blocks.get(int(event.get("index", 0)))
            if open_block is None:
                return []
            block = open_block
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                block.raw += str(delta.get("text", ""))
                if len(block.raw) - block.scanned_at >= SCAN_EVERY:
                    return await self._scan_text(block, final=False)
            elif dtype == "input_json_delta":
                block.raw += str(delta.get("partial_json", ""))
            elif dtype == "thinking_delta":
                block.raw += str(delta.get("thinking", ""))
            elif dtype == "signature_delta":
                block.signature += str(delta.get("signature", ""))
            return []
        if etype == "content_block_stop":
            if int(event.get("index", 0)) not in self.blocks:
                return []
            block = self.blocks.pop(int(event.get("index", 0)))
            btype = block.start.get("type")
            if btype == "text":
                out = await self._scan_text(block, final=True)
                return [*out, sse({"type": "content_block_stop", "index": block.index})]
            if btype == "tool_use":
                self._assign(block)
                return await self._finish_tool(block)
            if btype == "thinking":
                if not await self._thinking_ok(block):
                    return []
                self._assign(block)
                return self._thinking_frames(block)
            # redacted_thinking and other complete-at-start blocks: passed through as they came.
            self._assign(block)
            return [sse({"type": "content_block_start", "index": block.index, "content_block": block.start}),
                    sse({"type": "content_block_stop", "index": block.index})]
        if etype == "message_delta":
            delta = dict(event.get("delta") or {})
            if self.tool_removed and not self.tool_sent and delta.get("stop_reason") == "tool_use":
                delta["stop_reason"] = "end_turn"
            return [sse({**event, "delta": delta})]
        return [sse(event)]  # message_start, ping, message_stop, error


async def open_guarded_stream(proxy: GatewayGuardedProxy, body: dict[str, Any], app_id: str,
                              session_id: str) -> ProxyResult | GuardedStream:
    from guarded_gateway.proxy import PreparedRequest, RequestRejected, error_result

    ctx = proxy._new_context(app_id, session_id)
    try:
        body = await proxy.check_request(body, app_id, ctx)
    except RequestRejected as exc:
        return error_result(exc.status, exc.error_type, exc.message, ctx.trace_id)
    prepared = await proxy.scan_request(body, app_id, session_id)
    if not isinstance(prepared, PreparedRequest):
        from guarded_gateway.metrics import BLOCKED_BEFORE_GATEWAY

        BLOCKED_BEFORE_GATEWAY.labels(app_id).inc()
        prepared.body = {**prepared.body, "trace_id": ctx.trace_id}
        prepared.headers = {**prepared.headers, "x-trace-id": ctx.trace_id}
        return prepared
    upstream = proxy.upstream
    assert isinstance(upstream, GatewayUpstream)
    try:
        resp = await upstream.open_stream(prepared.body, ctx)
    except UpstreamError:
        STREAMS.labels(app_id, "gateway_error").inc()
        f = ctx.failure
        assert f is not None
        extra = {"gateway_request_id": f.gateway_request_id} if f.gateway_request_id else {}
        out = error_result(f.status, f.error_type, f.message, ctx.trace_id, **extra)
        if f.retry_after:
            out.headers["retry-after"] = f.retry_after
        return out

    headers = {"x-trace-id": ctx.trace_id, **proxy.input_headers(prepared.decisions), **ctx.gateway_headers,
               "cache-control": "no-cache", "x-accel-buffering": "no"}
    headers.update(ctx.extra_headers())
    relay = _Relay(proxy, resp, ctx, app_id, session_id)
    return GuardedStream(headers, _run(relay))


async def _run(relay: _Relay) -> AsyncIterator[bytes]:
    outcome = "client_disconnect"
    try:
        async for event in iter_sse(relay.resp):
            try:
                frames = await relay.handle(event)
            except StreamBlocked as exc:
                outcome = "blocked"
                OUTPUT_BLOCKED.labels(relay.app_id, "stream").inc()
                d = exc.decision
                yield sse({"type": "error", "error": {
                    "type": "guardrail_violation", "message": exc.reason,
                    "decision_id": d.decision_id if d else None,
                    "detectors": [h.detector for h in d.hits] if d else [],
                }, "trace_id": relay.ctx.trace_id})
                return  # closing the gateway response (finally) stops generation upstream
            for frame in frames:
                yield frame
            if event["type"] == "error":
                outcome = "gateway_error"
                return
            if event["type"] == "message_stop":
                outcome = "completed"
        if outcome == "client_disconnect":
            outcome = "gateway_error"  # the gateway ended the stream without message_stop
    finally:
        await relay.resp.aclose()
        STREAMS.labels(relay.app_id, outcome).inc()
