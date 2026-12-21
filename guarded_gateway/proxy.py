"""``GatewayGuardedProxy``: the guard's transparent proxy, wired to the gateway.

Wraps lgr's ``GuardedProxy`` and keeps its scanning logic for non-streamed calls:

1. structural checks and request-level policy before anything is scanned or spent: block types the
   gateway cannot carry, attachments the app does not accept, and tool definitions outside the app's
   allowlist (removed, so the model never sees them; calls are still checked on the way back);
2. documents whose source is a list of content blocks are scanned with the untrusted rules (lgr
   scans plain-text documents and tool results itself);
3. sets the per-request context the ``GatewayUpstream`` reads (app, session, trace id);
4. after the guard is done: scans summarised ``thinking`` blocks with the output rules, restores the
   gateway's own error type and ``Retry-After``, and adds trace and gateway headers.

Streamed calls go through ``handle_stream`` (see ``guarded_gateway.streaming``), which uses
``scan_request`` for the request side: the same rules as lgr's proxy, in the same order.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from lgr.detectors.canary import CanaryStore
from lgr.domain import Action, Decision, Direction, strongest
from lgr.guard import QUARANTINED
from lgr.observability import PROXY_REQUESTS
from lgr.proxy import OUTPUT_WITHHELD, GuardedProxy, ProxyResult, _blocks, _tool_result_text

from guarded_gateway.metrics import (
    BLOCKED_BEFORE_GATEWAY,
    OUTPUT_BLOCKED,
    OUTPUT_BLOCKED_COST,
    TOOLS_REMOVED,
    UNSCANNED_ATTACHMENTS,
    UNSUPPORTED,
)
from guarded_gateway.translate import InvalidRequest, UnsupportedRequest, precheck, tool_names
from guarded_gateway.upstream import CURRENT, CallContext, GatewayUpstream

SCANNED_DOCUMENT_SOURCES = {"text", "content"}


class RequestRejected(Exception):
    def __init__(self, status: int, error_type: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.message = message


@dataclass
class PreparedRequest:
    body: dict[str, Any]
    decisions: list[Decision]


def current_trace_id() -> str | None:
    """The active OpenTelemetry trace id, if tracing is on and a span is active."""
    try:
        from opentelemetry import trace
    except ImportError:  # pragma: no cover - otel is a dependency, but keep the proxy usable without it
        return None
    span_ctx = trace.get_current_span().get_span_context()
    return format(span_ctx.trace_id, "032x") if span_ctx.is_valid else None


def error_result(status: int, etype: str, message: str, trace_id: str, **extra: Any) -> ProxyResult:
    body = {"type": "error", "error": {"type": etype, "message": message, **extra}, "trace_id": trace_id}
    return ProxyResult(status, body, {"x-trace-id": trace_id})


def _is_unscanned_attachment(block: dict[str, Any]) -> bool:
    if block.get("type") == "image":
        return True
    if block.get("type") == "document":
        return (block.get("source") or {}).get("type") not in SCANNED_DOCUMENT_SOURCES
    return False


def count_unscanned_attachments(body: dict[str, Any]) -> int:
    """Images and binary documents in user turns, including inside tool results."""
    n = 0
    for msg in body.get("messages") or []:
        if msg.get("role") != "user" or isinstance(msg.get("content"), str):
            continue
        for block in msg.get("content") or []:
            n += _is_unscanned_attachment(block)
            if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                n += sum(_is_unscanned_attachment(b) for b in block["content"] if isinstance(b, dict))
    return n


class GatewayGuardedProxy(GuardedProxy):
    # ------------------------------------------------------------------ request side

    def _new_context(self, app_id: str, session_id: str) -> CallContext:
        ctx = CallContext(app_id=app_id, session_id=session_id)
        ctx.trace_id = current_trace_id() or ctx.trace_id
        return ctx

    async def check_request(self, body: dict[str, Any], app_id: str, ctx: CallContext) -> dict[str, Any]:
        """Structure, tool allowlist, attachment policy; scan content-block documents. Raises RequestRejected."""
        try:
            precheck(body)
        except UnsupportedRequest as exc:
            UNSUPPORTED.labels(app_id).inc()
            raise RequestRejected(400, "unsupported_by_gateway", str(exc)) from exc
        except InvalidRequest as exc:
            raise RequestRejected(400, "invalid_request_error", str(exc)) from exc

        policy = self.engine.policy(app_id)
        if policy.allowed_tools is not None:
            removed = [t for t in tool_names(body) if not policy.tool_allowed(t)]
            if removed:
                choice = body.get("tool_choice") or {}
                if choice.get("type") == "tool" and choice.get("name") in removed:
                    raise RequestRejected(400, "tool_not_allowed",
                                          f"tool_choice names a tool outside this app's allowlist: {choice['name']}")
                TOOLS_REMOVED.labels(app_id).inc(len(removed))
                kept = [t for t in body["tools"] if t.get("name") not in removed]
                body = {**body, "tools": kept} if kept else {
                    k: v for k, v in body.items() if k not in ("tools", "tool_choice")}
                ctx.tools_removed = removed

        attachments = count_unscanned_attachments(body)
        if attachments:
            route = self.upstream.route_for(app_id) if isinstance(self.upstream, GatewayUpstream) else None
            if route is not None and route.attachments == "block":
                raise RequestRejected(400, "attachment_not_allowed",
                                      "this app does not accept images or binary documents "
                                      "(they cannot be scanned by text rules)")
            UNSCANNED_ATTACHMENTS.labels(app_id).inc(attachments)
            ctx.unscanned_attachments = attachments
        return await self._scan_content_documents(body, app_id)

    async def _scan_content_documents(self, body: dict[str, Any], app_id: str) -> dict[str, Any]:
        """lgr scans text-source documents; this covers documents made of content blocks."""
        changed = False
        messages: list[dict[str, Any]] = []
        for msg in body["messages"]:
            if msg.get("role") != "user" or isinstance(msg.get("content"), str):
                messages.append(msg)
                continue
            blocks: list[dict[str, Any]] = []
            for block in msg["content"]:
                source = block.get("source") or {}
                if block.get("type") == "document" and source.get("type") == "content":
                    parts = source.get("content")
                    text = parts if isinstance(parts, str) else "\n".join(
                        str(b.get("text", "")) for b in parts or [] if isinstance(b, dict))
                    d = await self.engine.scan(text, Direction.UNTRUSTED, app_id,
                                               extra={"mode": "proxy", "source": "document"})
                    if d.blocked or d.redacted_text is not None:
                        data = QUARANTINED if d.blocked else d.output_text(text)
                        block = {**block, "source": {"type": "text", "media_type": "text/plain", "data": data}}
                        changed = True
                blocks.append(block)
            messages.append({**msg, "content": blocks})
        return {**body, "messages": messages} if changed else body

    async def scan_request(self, body: dict[str, Any], app_id: str,
                           session_id: str) -> PreparedRequest | ProxyResult:
        """The request half of lgr's ``GuardedProxy.handle``, for streamed calls (same rules, same order)."""
        policy = self.engine.policy(app_id)
        decisions: list[Decision] = []
        request = dict(body)
        messages: list[dict[str, Any]] = []
        for msg in request.get("messages") or []:
            msg = dict(msg)
            if msg.get("role") != "user":
                messages.append(msg)
                continue
            new_blocks: list[dict[str, Any]] = []
            for block in _blocks(msg.get("content")):
                btype = block.get("type")
                if btype == "text":
                    d = await self.engine.scan(block.get("text", ""), Direction.INPUT, app_id,
                                               session_id=session_id, extra={"mode": "proxy-stream"})
                    decisions.append(d)
                    if d.blocked:
                        PROXY_REQUESTS.labels("input_blocked").inc()
                        return ProxyResult(400, {"type": "error", "error": {
                            "type": "guardrail_violation", "message": "request blocked by input policy",
                            "decision_id": d.decision_id, "detectors": [h.detector for h in d.hits]}})
                    block["text"] = d.output_text(block.get("text", ""))
                elif btype == "tool_result":
                    d = await self.engine.scan(_tool_result_text(block), Direction.UNTRUSTED, app_id,
                                               extra={"mode": "proxy-stream", "source": "tool_result"})
                    decisions.append(d)
                    if d.blocked:
                        block["content"] = QUARANTINED
                    elif d.redacted_text is not None:
                        block["content"] = d.redacted_text
                elif btype == "document" and (block.get("source") or {}).get("type") == "text":
                    src = dict(block["source"])
                    d = await self.engine.scan(src.get("data", ""), Direction.UNTRUSTED, app_id,
                                               extra={"mode": "proxy-stream", "source": "document"})
                    decisions.append(d)
                    if d.blocked:
                        src["data"] = QUARANTINED
                    elif d.redacted_text is not None:
                        src["data"] = d.redacted_text
                    block["source"] = src
                new_blocks.append(block)
            msg["content"] = new_blocks
            messages.append(msg)
        request["messages"] = messages

        if policy.auto_plant_canary:
            token = self.engine.canaries.issue(app_id)
            system = request.get("system")
            if isinstance(system, list) and system:
                last = dict(system[-1])
                last["text"] = CanaryStore.plant(last.get("text", ""), token)
                request["system"] = [*system[:-1], last]
            else:
                request["system"] = CanaryStore.plant(system or "", token)
        return PreparedRequest(request, decisions)

    # ------------------------------------------------------------------ non-streamed calls

    async def handle(self, body: dict[str, Any], app_id: str = "default", session_id: str = "") -> ProxyResult:
        ctx = self._new_context(app_id, session_id)
        try:
            body = await self.check_request(body, app_id, ctx)
        except RequestRejected as exc:
            return error_result(exc.status, exc.error_type, exc.message, ctx.trace_id)

        token = CURRENT.set(ctx)
        try:
            result = await super().handle(body, app_id, session_id)
        finally:
            CURRENT.reset(token)

        headers = {**result.headers, "x-trace-id": ctx.trace_id, **ctx.gateway_headers}
        headers.update(ctx.extra_headers())
        if ctx.failure is not None:
            f = ctx.failure
            extra = {"gateway_request_id": f.gateway_request_id} if f.gateway_request_id else {}
            out = error_result(f.status, f.error_type, f.message, ctx.trace_id, **extra)
            out.headers.update(ctx.gateway_headers)
            if f.retry_after:
                out.headers["retry-after"] = f.retry_after
            return out
        if result.status != 200:
            if not ctx.gateway_called and result.body.get("error", {}).get("type") == "guardrail_violation":
                BLOCKED_BEFORE_GATEWAY.labels(app_id).inc()
            result.body = {**result.body, "trace_id": ctx.trace_id}
            result.headers = headers
            return result

        if await self._scan_thinking(result, app_id):
            headers["x-lgr-output-action"] = "block"
        if headers.get("x-lgr-output-action") == "block":
            OUTPUT_BLOCKED.labels(app_id, "json").inc()
            cost = (result.body.get("gateway") or {}).get("cost_usd")
            if isinstance(cost, int | float) and cost > 0:
                OUTPUT_BLOCKED_COST.labels(app_id).inc(cost)
        result.headers = headers
        return result

    async def _scan_thinking(self, result: ProxyResult, app_id: str) -> bool:
        """Scan summarised thinking with the output rules. Returns True if the answer was withheld.

        Thinking blocks are signed, so they cannot be edited: a block that needs redaction is
        dropped (the API accepts a turn without it), and a blocking hit withholds the answer.
        """
        content = result.body.get("content") or []
        kept: list[dict[str, Any]] = []
        for block in content:
            text = block.get("thinking") if block.get("type") == "thinking" else None
            if text:
                d = await self.engine.scan(str(text), Direction.OUTPUT, app_id,
                                           extra={"mode": "proxy", "source": "thinking"})
                if d.blocked:
                    result.body = {**result.body, "content": [{"type": "text", "text": OUTPUT_WITHHELD}],
                                   "stop_reason": "end_turn"}
                    return True
                if d.action is Action.REDACT:
                    continue
            kept.append(block)
        if len(kept) != len(content):
            result.body = {**result.body, "content": kept}
        return False

    # ------------------------------------------------------------------ streamed calls

    async def handle_stream(self, body: dict[str, Any], app_id: str = "default",
                            session_id: str = "") -> Any:
        """Returns a ``ProxyResult`` (an error before any byte was streamed) or a ``GuardedStream``."""
        from guarded_gateway.streaming import open_guarded_stream

        return await open_guarded_stream(self, body, app_id, session_id)

    @staticmethod
    def input_headers(decisions: list[Decision]) -> dict[str, str]:
        return {
            "x-lgr-input-action": strongest([d.action for d in decisions]).value,
            "x-lgr-decisions": ",".join(d.decision_id for d in decisions)[:2000],
        }
