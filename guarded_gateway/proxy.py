"""``GatewayGuardedProxy``: the guard's transparent proxy, wired to the gateway.

Wraps lgr's ``GuardedProxy`` without changing its scanning logic:

1. rejects what the gateway cannot carry (tools, non-text blocks, streaming) before scanning,
2. sets the per-request context the ``GatewayUpstream`` reads (app, session, trace id),
3. after the guard is done, restores the gateway's own error type and ``Retry-After`` (the base proxy
   wraps every upstream failure as ``upstream_error``), and adds trace and gateway headers.
"""

from __future__ import annotations

from typing import Any

from lgr.proxy import GuardedProxy, ProxyResult

from guarded_gateway.metrics import BLOCKED_BEFORE_GATEWAY, OUTPUT_BLOCKED, UNSUPPORTED
from guarded_gateway.translate import InvalidRequest, UnsupportedRequest, precheck
from guarded_gateway.upstream import CURRENT, CallContext


def current_trace_id() -> str | None:
    """The active OpenTelemetry trace id, if tracing is on and a span is active."""
    try:
        from opentelemetry import trace
    except ImportError:  # pragma: no cover - otel is a dependency, but keep the proxy usable without it
        return None
    span_ctx = trace.get_current_span().get_span_context()
    return format(span_ctx.trace_id, "032x") if span_ctx.is_valid else None


def _error(status: int, etype: str, message: str, trace_id: str, **extra: Any) -> ProxyResult:
    body = {"type": "error", "error": {"type": etype, "message": message, **extra}, "trace_id": trace_id}
    return ProxyResult(status, body, {"x-trace-id": trace_id})


class GatewayGuardedProxy(GuardedProxy):
    async def handle(self, body: dict[str, Any], app_id: str = "default", session_id: str = "") -> ProxyResult:
        ctx = CallContext(app_id=app_id, session_id=session_id)
        ctx.trace_id = current_trace_id() or ctx.trace_id
        try:
            precheck(body)
        except UnsupportedRequest as exc:
            UNSUPPORTED.labels(app_id).inc()
            return _error(400, "unsupported_by_gateway", str(exc), ctx.trace_id)
        except InvalidRequest as exc:
            return _error(400, "invalid_request_error", str(exc), ctx.trace_id)

        token = CURRENT.set(ctx)
        try:
            result = await super().handle(body, app_id, session_id)
        finally:
            CURRENT.reset(token)

        headers = {**result.headers, "x-trace-id": ctx.trace_id, **ctx.gateway_headers}
        if ctx.failure is not None:
            f = ctx.failure
            extra = {"gateway_request_id": f.gateway_request_id} if f.gateway_request_id else {}
            out = _error(f.status, f.error_type, f.message, ctx.trace_id, **extra)
            out.headers.update(ctx.gateway_headers)
            if f.retry_after:
                out.headers["retry-after"] = f.retry_after
            return out
        if result.status != 200:
            if not ctx.gateway_called and result.body.get("error", {}).get("type") == "guardrail_violation":
                BLOCKED_BEFORE_GATEWAY.labels(app_id).inc()
            result.body = {**result.body, "trace_id": ctx.trace_id}
        elif headers.get("x-lgr-output-action") == "block":
            OUTPUT_BLOCKED.labels(app_id).inc()
        result.headers = headers
        return result
