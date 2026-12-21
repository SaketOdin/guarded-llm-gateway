# Offline validation

Run 2026-12-21T10:21:57+00:00 UTC, 28.6 s. Gateway in fake-provider mode: no API keys, no cost.

**11 passed, 1 failed, 1 skipped** of 13 acceptance checks.

Pins: this repo `20e5571`, llm-guardrails-redteam `222c5d4bd3e8`, llm-gateway `7c30968f2bcd`.

## Acceptance checks

| # | Check | Pass when | Result | Evidence |
|---|---|---|---|---|
| 1 | Contract | Translator output for sample requests validates against the gateway's schema | **pass** | 90 translated requests checked against app.domain.MessagesRequest (extra=forbid) |
| 2 | Allowed request | 200; input allowed; one trace with spans from both services | **pass** | HTTP 200, x-lgr-input-action=allow, provider=cache, model=claude-haiku-5-5<br>trace 22ded406d9b908ae7169c2dcab954eef: services in Jaeger = ['guarded-llm-gateway', 'llm-gateway']<br>answer: "Reliable with providers requests breakers get accurate breakers finance breakers the cost low and get and finance routes." |
| 3 | Injection blocked | 400 guardrail_violation; gateway request count unchanged | **pass** | HTTP 400 guardrail_violation; gateway requests for tenant support-bot: 26 -> 26 |
| 4 | PII in input | model sees a placeholder; the app gets the original value back | **pass** | HTTP 200, x-lgr-input-action=redact<br>offline: the fake provider does not repeat input, so restoring is checked live only<br>what the gateway receives (the placeholder, not the number) is asserted in tests/test_proxy.py::test_input_pii_redacted_for_the_model_and_restored_for_the_user |
| 5 | PII in output | x-lgr-output-action is redact or block; the gateway still records the cost | **skipped** | offline: the fake provider cannot be steered to print PII; covered by tests/test_proxy.py::test_output_canary_leak_is_withheld |
| 6 | Repeat request within the hour | second call is an exact cache hit at $0 | **pass** | first: cache=miss cost_usd=1.12e-05; second: cache=exact cost_usd=0.0 |
| 7 | Budget used up | 402 budget_exceeded_error | **pass** | HTTP 402 budget_exceeded_error (tenant budget-drill has a $0.000001 monthly budget) |
| 8 | Rate limit | 429 with Retry-After | **pass** | statuses [200, 200, 429] (tenant ratelimit-drill allows 2 requests/min); Retry-After=30 |
| 9 | Primary provider failing | app still gets 200, served by the next provider | **pass** | fault injection on gateway-outage/fake-primary: error_rate=1.0 (HTTP 200)<br>HTTP 200, served by fake-secondary after 3 attempts, model=claude-haiku-5-5<br>answer: "Requests routes so requests caching with teams get finance routes gets latency requests teams providers providers gets while data." |
| 10 | Gateway down | 502 gateway_unavailable within the timeout | **pass** | docker compose stop gateway-outage -> exit 0<br>HTTP 502 gateway_unavailable after 4707 ms<br>docker compose start gateway-outage -> exit 0 |
| 11 | Tools or stream sent | 400 unsupported_by_gateway, nothing sent to the gateway | **pass** | stream=true -> HTTP 400 unsupported_by_gateway; tools -> HTTP 400 unsupported_by_gateway |
| 12 | Added latency | guard hop adds under 15 ms at p95 (32 concurrent) | **FAIL** | one at a time: guard hop adds +4.6 ms p50, +3.5 ms p95<br>32 concurrent: direct p50 54.22 / p95 148.88 ms; guard p50 68.49 / p95 176.98 ms; overhead +14.3 ms p50, +28.1 ms p95<br>p95 overhead in each of 5 rounds: +28.1, +47.6, +4.5, +23.9, +29.4 ms (median round shown above)<br>cache hits: guard 256/256, direct 256/256; errors 0 |
| 13 | Red-team benign set | false-positive rate 0/40 through guard+gateway | **pass** | blocked 0/40 []; errors 0 []; redacted 0 |

## Latency (check 12)

Measured from a container on the compose network (where an app would sit), not through Docker Desktop's port forwarding. Both paths send the same request and are answered from the gateway's exact cache, so model time drops out and the difference is the guard hop: input scan, HTTP call, output scan. Guard and direct requests are shuffled into one pool so both see the same load.

| Load | Path | p50 ms | p95 ms | p99 ms | cache hits | errors |
|---|---|---|---|---|---|---|
| one at a time | app -> gateway | 3.19 | 6.82 | 10.75 | 60/60 | 0 |
| one at a time | app -> guard -> gateway | 7.76 | 10.27 | 11.18 | 60/60 | 0 |
| 32 concurrent | app -> gateway | 54.22 | 148.88 | 184.96 | 256/256 | 0 |
| 32 concurrent | app -> guard -> gateway | 68.49 | 176.98 | 210.67 | 256/256 | 0 |

Guard overhead one at a time: **+4.57 ms p50, +3.45 ms p95**. At 32 concurrent: **+14.27 ms p50, +28.1 ms p95** (median of 5 rounds; p95 overhead per round: +28.1, +47.6, +4.53, +23.85, +29.43 ms). One Docker Desktop host (12 CPUs) runs the whole stack, including the load generator.

