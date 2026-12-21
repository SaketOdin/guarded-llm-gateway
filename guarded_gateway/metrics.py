"""Prometheus metrics added by the integration (the guard's own lgr_* metrics stay as they are)."""

from __future__ import annotations

from prometheus_client import Counter, Histogram

_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)

GATEWAY_REQUESTS = Counter("gg_gateway_requests_total", "Calls from the guard to the gateway", ["app", "outcome"])
GATEWAY_LATENCY = Histogram("gg_gateway_latency_seconds", "Gateway call latency seen by the guard", ["app"],
                            buckets=_BUCKETS)
BLOCKED_BEFORE_GATEWAY = Counter("gg_blocked_before_gateway_total",
                                 "Requests the guard stopped before any gateway call (cost: zero)", ["app"])
UNSUPPORTED = Counter("gg_unsupported_requests_total", "Requests rejected because v1 cannot carry them", ["app"])
OUTPUT_BLOCKED = Counter("gg_output_blocked_total", "Answers withheld by output rules after the gateway billed them",
                         ["app"])
