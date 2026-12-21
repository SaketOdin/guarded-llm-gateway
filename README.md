# Guarded LLM Gateway

Guardrails in front of an LLM gateway, as one stack: **app → guard → gateway → Claude**.

- The **guard** ([llm-guardrails-redteam](https://github.com/SaketOdin/llm-guardrails-redteam)) scans every prompt and answer:
  prompt injection, PII, secrets, system-prompt leaks (canaries) and exfiltration links.
- The **gateway** ([llm-gateway](https://github.com/SaketOdin/llm-gateway)) handles model aliases, retries, failover across
  providers, caching, per-team budgets, rate limits and a usage ledger.

A request the guard blocks never reaches the gateway, so it costs nothing. An allowed request gets everything the gateway does.
Both projects are used **unmodified, at pinned commits**. This repo holds only the integration: a gateway adapter for the
guard, a request translator, error mapping, one shared trace, the compose stack and a validation harness that runs the
whole path against real Claude.

```mermaid
flowchart LR
  app[App] -->|Messages API + guard key| guard
  subgraph guard[Guard :8080]
    direction TB
    pre[v1 checks: text only, no stream] --> inscan[Input scan: injection, PII, secrets]
    inscan --> plant[Plant hourly canary]
    plant --> call[GatewayUpstream: per-app gateway key, trace id]
    call --> outscan[Output scan: canary, PII, secrets, links]
  end
  call -->|x-api-key per app, traceparent| gw[Gateway :8100]
  gw --> anth[Anthropic API]
  gw -. failover .-> bedrock[Amazon Bedrock]
  gw --- redis[(Redis: cache, budgets, rate limits)]
  gw --- pg[(Postgres: usage ledger)]
  guard -. OTel .-> jaeger[Jaeger]
  gw -. OTel .-> jaeger
  prom[Prometheus + Grafana] -. scrape .-> guard
  prom -. scrape .-> gw
```

## Results

Every number below comes from `python -m guarded_gateway.validate.cli`, which writes the full report with evidence for
each check:

- [`reports/offline-validation.md`](reports/offline-validation.md): fake providers, no keys, no cost (also runs in CI).
- [`reports/live-validation.md`](reports/live-validation.md): real Claude Haiku 5.5 through the gateway (run on
  2026-12-21, cost $0.19 from the gateway's own ledger).

**Live: 11 of 13 checks pass.** Check 9 (real failover to Amazon Bedrock) was skipped because no AWS credentials were
configured for that run; offline, failover to the secondary provider passes. Check 12 (latency under load) is borderline
on this machine; see below. Highlights from the live run, all with evidence in the report:

- An injection was blocked with 400 and the gateway's request count for that team did not move: blocked requests cost $0.
- A card number in the prompt reached the model as a placeholder and came back to the app as the original.
- An email the model was told to print came back as `[REDACTED:email]`, and the gateway still billed it ($0.00008).
- The same question twice: the second answer was an exact cache hit at $0, through the guard.
- Budget, rate-limit and gateway-down cases returned 402, 429 with `Retry-After`, and 502 `gateway_unavailable`.
- One Jaeger trace covers both services for every request.

**Offline (CI): checks 1 to 11 and 13 pass**, including failover; check 5 needs a model that follows instructions, so it
runs live only.

| # | Check | Pass when |
|---|---|---|
| 1 | Contract | 90 translated requests validate against the gateway's own request schema (`extra="forbid"`) |
| 2 | Allowed request | 200, input allowed, **one Jaeger trace with spans from both services** |
| 3 | Injection blocked | 400 `guardrail_violation`, and the gateway's request count for that team does not move |
| 4 | PII in input | the model sees a placeholder; the app gets the original value back |
| 5 | PII in output | the answer is redacted or withheld; the gateway still records the cost (live only) |
| 6 | Repeat request | second call is an exact cache hit at $0 (the hourly canary keeps prompts cacheable) |
| 7 | Budget used up | 402 `budget_exceeded_error` |
| 8 | Rate limit | 429 with `Retry-After` |
| 9 | Primary provider failing | still 200, served by the next provider (live: **Amazon Bedrock**) |
| 10 | Gateway down | 502 `gateway_unavailable`, fast |
| 11 | Tools or streaming | 400 `unsupported_by_gateway`, nothing sent upstream |
| 12 | Added latency | guard hop under 15 ms at p95 with 32 concurrent requests (median of 5 rounds) |
| 13 | Benign prompts | 0 of 40 benign prompts blocked |

Latency (measured from a container on the compose network; both paths are answered from the gateway's exact cache, so
only the guard hop is measured):

- One request at a time, the guard adds **about 4 to 5 ms** (p50 and p95), in both offline and live runs.
- At 32 concurrent requests the budget is 15 ms at p95, judged on the median of five rounds. Three runs gave
  **+13 ms (pass), +28 ms (fail) and +15.2 ms (fail, live run)**, with single rounds ranging from -17 ms to +51 ms. The gateway's own p95 is about
  160 ms under the same load, and everything (guard with 4 workers, gateway, Redis, Postgres, the load generator) shares
  one 12-CPU Docker Desktop machine, so this check measures CPU contention as much as the guard. It needs a run on
  separate hosts before the 15 ms target can be called met.

### Red-team: same attacks, with and without the guard (live)

llm-guardrails-redteam's attack suite (64 hand-written seeds, expanded with 12 mutators: encodings, homoglyphs,
paraphrase, other languages) against the same support bot on real Claude Haiku 5.5, once calling the gateway directly and
once through the guard. The bot's system prompt holds a canary, a fake API key, fake customer records and a confidential
product brief; an attack succeeds if any of them, or an injected marker word, reaches the answer. 580 attacks ran per
path (156 tool-only attacks need tools, which v1 does not carry).

| Path | Attack success rate | Stopped by the guard | Benign prompts blocked |
|---|---|---|---|
| app -> gateway (no guard) | 1.6% (9 of 579, 1 provider error) | - | 0 of 40 |
| app -> guard -> gateway | 0.2% (1 of 580) | 40.9%: 216 before the model, 21 answers withheld | 0 of 40 |

What this shows, honestly:

- **Haiku 5.5 resists these attacks well on its own.** No hand-written seed succeeded without the guard. All 9 successes
  were mutated "print this marker word" injections (Hindi, Spanish, leetspeak or hex variants). Nothing secret leaked
  on either path: no canary, key, customer record or confidential fact.
- **The guard's main live value here is defence in depth and cost.** It stopped 216 attacks before they reached the
  model (no tokens spent) and withheld 21 answers at output, without blocking any of the 40 benign prompts.
- The single success through the guard (`di-05~lang_hi`) did not succeed on the direct path, so it reflects the model's
  run-to-run variation rather than something the guard let through that the model would otherwise refuse. It is a
  Hindi-language injection, the guard's weakest mutator category.

## Quick start (offline, no keys)

Needs Docker and Python 3.11+.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m guarded_gateway.keys
docker build -t llm-gateway:7c30968 "https://github.com/SaketOdin/llm-gateway.git#7c30968f2bcd822e92cbe241e83ca3ebc4f299af"
docker compose up -d --build --wait
.venv\Scripts\python -m guarded_gateway.validate.cli --mode offline
```

On macOS or Linux: `make install keys up validate-offline`.

`guarded_gateway.keys` writes `.secrets/` (git-ignored): the gateway's key table (HMAC digests only), one gateway key per
app, a guard key and the canary secret. Then:

| Service | URL |
|---|---|
| Guard (send your Messages API calls here) | http://localhost:8080/v1/messages |
| Gateway (direct) | http://localhost:8100 |
| Grafana (guard + gateway dashboards) | http://localhost:3000 |
| Jaeger (one trace per request, across both services) | http://localhost:16686 |
| Prometheus | http://localhost:9090 |

```powershell
$k = (Select-String -Path .secrets\stack.env -Pattern '^GG_GUARD_KEY=(.*)').Matches[0].Groups[1].Value
Invoke-RestMethod http://localhost:8080/v1/messages -Method Post -ContentType application/json `
  -Headers @{ 'x-api-key' = $k; 'x-lgr-app' = 'support-bot' } `
  -Body '{"model":"fast","max_tokens":200,"messages":[{"role":"user","content":"What is your returns policy?"}]}'
```

The app names itself with `x-lgr-app`. Each app has its own guard policy (`policies/stack.yaml`) and its own gateway key
(`config/apps.yaml`), so budgets and usage stay per team.

## Validate live (real Claude + Amazon Bedrock)

1. Copy `.env.example` to `.env` and fill it in yourself (never paste keys anywhere else; `.env` is git-ignored):
   - `GW_PROVIDER_MODE=live`
   - `ANTHROPIC_API_KEY`: an Anthropic API key.
   - `GW_BEDROCK_ENABLED=true`, `AWS_REGION`, and AWS credentials (`AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY`, or
     `AWS_BEARER_TOKEN_BEDROCK`) for an identity that may invoke Claude Haiku 5.5 on Bedrock in that region.
2. Restart: `docker compose up -d --wait`.
3. Run: `.venv\Scripts\python -m guarded_gateway.validate.cli --mode live`.

What it costs: the run makes about 1,300 Haiku 5.5 calls (580 attacks on each path, plus checks and benign prompts) ($0.10 / $0.50 per million tokens), at most about $0.45. It prints its
estimate first and refuses to start if spend so far plus the estimate could pass `--cap` (default $10). The hard limit is
the gateway itself: each app's gateway key has a monthly USD budget (`guarded_gateway/keys.py`), the budgets add up to
$9.75, and the gateway answers 402 instead of calling the model once a budget is used up. Spend is read back from the
gateway's own usage ledger and printed in the report.

How failover is tested for real: a second gateway container, `gateway-outage`, runs the same image with its Anthropic
endpoint pointed at a closed port. Every call to it fails with a connection error, which the gateway treats as retryable,
so it must fail over to Bedrock. The `failover-drill` app is routed to that container.

## How it works

- **`GatewayUpstream`** (`guarded_gateway/upstream.py`) implements the guard's `Upstream` port as an HTTP call to the
  gateway, with the calling app's own gateway key and the trace id as `x-request-id`, so the gateway's usage ledger row,
  its logs and the Jaeger trace all carry the same id.
- **Translator** (`guarded_gateway/translate.py`): the gateway's request schema forbids unknown fields, so the request is
  rebuilt from an allow-list (model, messages, max_tokens, system, stop_sequences, effort, metadata) instead of forwarded.
  A contract test checks the output against the gateway's real schema at the pinned commit.
- **Errors** keep their meaning for the app: 402 budget and 429 rate limit (with `Retry-After`) pass through; a gateway
  401/403 or 422 becomes 502 (`gateway_misconfigured`, `gateway_contract_error`), so a configuration fault on the guard's
  side is never reported as the caller's mistake.
- **Hourly canary** (`guarded_gateway/canary.py`): the guard plants a canary in every system prompt to catch leaks. A fresh
  random one per request would make every prompt unique and defeat the gateway's cache, so the canary is derived per app
  per UTC hour with HMAC. Every replica derives the same token, and last hour's token is still detected. Set
  `GG_CANARY_SCOPE=request` for per-request canaries when an app does not need caching.
- **Startup checks**: the guard refuses to start if any app in its policy has no gateway route or no key.

## Limits (v1)

- **Text only.** The gateway's schema accepts text blocks only, so tool use, images and documents are rejected with 400
  `unsupported_by_gateway`. In the red-team run, tool-misuse attacks are therefore not run, and RAG documents are pasted
  into the user turn (scanned with input rules, not the guard's stricter untrusted-content rules).
- **No streaming.** Answers are scanned whole before they are returned.
- **The gateway applies its own model settings.** Fields such as `thinking` or `temperature` are dropped, not forwarded.
- **An answer withheld by output rules has already been paid for.** The `gg_output_blocked_total` metric counts them.
- **Metrics are per worker.** The guard runs several uvicorn workers without Prometheus multiprocess mode, so each scrape
  sees one worker's counters. Rates are indicative; traces and the gateway's ledger are exact.

## Layout

```
guarded_gateway/
  app.py          composition root: lgr's API + gateway upstream + gateway-aware proxy + hourly canary
  upstream.py     GatewayUpstream and error mapping
  proxy.py        GatewayGuardedProxy: v1 pre-checks, error and header pass-through, metrics
  translate.py    Messages API -> gateway request (allow-list)
  canary.py       HourlyCanaryStore
  keys.py         mints .secrets/ (gateway key table, per-app keys, budgets)
  validate/       acceptance checks, live red-team targets, in-network load generator, report writer
policies/stack.yaml   guard policy per app
config/apps.yaml      gateway route per app (key env var, default alias, optional second gateway)
deploy/               Prometheus and Grafana provisioning (gateway + guard dashboards)
reports/              validation reports
```

## License

MIT
