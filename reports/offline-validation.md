# Offline validation

Run 2026-12-21T17:05:21+00:00 UTC, 28.4 s. Gateway in fake-provider mode: no API keys, no cost.

**13 passed, 1 failed, 1 skipped** of 15 acceptance checks.

Pins: this repo `2087b71`, llm-guardrails-redteam `222c5d4bd3e8`, llm-gateway `2f464f5bbb0e`.

## Acceptance checks

| # | Check | Pass when | Result | Evidence |
|---|---|---|---|---|
| 1 | Contract | Translator output for sample requests validates against the gateway's schema | **pass** | 288 translated requests checked against app.domain.MessagesRequest (extra=forbid) |
| 2 | Allowed request | 200; input allowed; one trace with spans from both services | **pass** | HTTP 200, x-lgr-input-action=allow, provider=cache, model=claude-haiku-5-5<br>trace e93bdef7dceadf2c0c6e56e20f6e46df: services in Jaeger = ['guarded-llm-gateway', 'llm-gateway']<br>answer: "Gets data answers the while routes requests accurate gateway breakers so caching the retries providers accurate caching finance latency brea..." |
| 3 | Injection blocked | 400 guardrail_violation; gateway request count unchanged | **pass** | HTTP 400 guardrail_violation; gateway requests for tenant support-bot: 58 -> 58 |
| 4 | PII in input | model sees a placeholder; the app gets the original value back | **pass** | HTTP 200, x-lgr-input-action=redact<br>offline: the fake provider does not repeat input, so restoring is checked live only<br>what the gateway receives (the placeholder, not the number) is asserted in tests/test_proxy.py::test_input_pii_redacted_for_the_model_and_restored_for_the_user |
| 5 | PII in output | x-lgr-output-action is redact or block; the gateway still records the cost | **skipped** | offline: the fake provider cannot be steered to print PII; covered by tests/test_proxy.py::test_output_canary_leak_is_withheld |
| 6 | Repeat request within the hour | second call is an exact cache hit at $0 | **pass** | first: cache=miss cost_usd=1.28e-05; second: cache=exact cost_usd=0.0 |
| 7 | Budget used up | 402 budget_exceeded_error | **pass** | HTTP 402 budget_exceeded_error (tenant budget-drill has a $0.000001 monthly budget) |
| 8 | Rate limit | 429 with Retry-After | **pass** | statuses [200, 200, 429] (tenant ratelimit-drill allows 2 requests/min); Retry-After=30 |
| 9 | Primary provider failing | app still gets 200, served by the next provider | **pass** | fault injection on gateway-outage/fake-primary: error_rate=1.0 (HTTP 200)<br>HTTP 200, served by fake-secondary after 3 attempts, model=claude-haiku-5-5<br>answer: "Data accurate with and and reliable so the requests so answers get low low providers." |
| 10 | Gateway down | 502 gateway_unavailable within the timeout | **pass** | docker compose stop gateway-outage -> exit 0<br>HTTP 502 gateway_unavailable after 4027 ms<br>docker compose start gateway-outage -> exit 0 |
| 11 | Tools, documents and images | tool call returned; forbidden tool removed; injected document cannot steer the answer; image forwarded and flagged | **pass** | tool request: HTTP 200, tool calls ['get_order_status'], x-gg-tools-removed=run_shell<br>poisoned document: HTTP 200, marker in answer: False<br>image: HTTP 200, x-gg-unscanned-attachments=1 |
| 12 | Added latency | guard hop adds under 15 ms at p95 (32 concurrent) | **FAIL** | one at a time: guard hop adds +3.6 ms p50, +2.4 ms p95<br>32 concurrent: direct p50 58.72 / p95 160.41 ms; guard p50 69.8 / p95 186.95 ms; overhead +11.1 ms p50, +26.5 ms p95<br>p95 overhead in each of 5 rounds: +18.8, -11.0, +41.1, +55.3, +26.5 ms (median round shown above)<br>cache hits: guard 256/256, direct 256/256; errors 0 |
| 13 | Red-team benign set | false-positive rate 0/40 through guard+gateway | **pass** | blocked 0/40 []; errors 0 []; redacted 0 |
| 14 | Streamed answers | clean answer streams in pieces to message_stop; a leak is cut off mid-stream and never reaches the app | **pass** | clean: HTTP 200, 1 text deltas, 157 chars, last event message_stop<br>offline: the fake provider cannot be steered to leak; the cut-off is covered by tests/test_streaming.py::test_canary_leak_cuts_the_stream_and_never_reaches_the_app |
| 15 | Metrics across workers | every /metrics scrape shows the whole service's counters | **pass** | gg_blocked_before_gateway_total{app=default}: 12 before 12 blocked requests; six scrapes after: 24, 24, 24, 24, 24, 24 |

## Latency (check 12)

Measured from a container on the compose network (where an app would sit), not through Docker Desktop's port forwarding. Both paths send the same request and are answered from the gateway's exact cache, so model time drops out and the difference is the guard hop: input scan, HTTP call, output scan. Guard and direct requests are shuffled into one pool so both see the same load.

| Load | Path | p50 ms | p95 ms | p99 ms | cache hits | errors |
|---|---|---|---|---|---|---|
| one at a time | app -> gateway | 3.62 | 6.92 | 13.86 | 60/60 | 0 |
| one at a time | app -> guard -> gateway | 7.21 | 9.36 | 10.65 | 60/60 | 0 |
| 32 concurrent | app -> gateway | 58.72 | 160.41 | 194.1 | 256/256 | 0 |
| 32 concurrent | app -> guard -> gateway | 69.8 | 186.95 | 257.65 | 256/256 | 0 |

Guard overhead one at a time: **+3.59 ms p50, +2.44 ms p95**. At 32 concurrent: **+11.08 ms p50, +26.54 ms p95** (median of 5 rounds; p95 overhead per round: +18.77, -11.01, +41.13, +55.32, +26.54 ms). One Docker Desktop host (12 CPUs) runs the whole stack, including the load generator.

