"""Latency of the guard hop, measured from inside the compose network.

Run by the validator as ``docker compose run --rm --no-deps guard python -m guarded_gateway.validate.loadgen``
so the load comes from where an app would sit, not through Docker Desktop's host port forwarding.

Both paths send the same request and are answered from the gateway's exact cache, so model time drops
out. Requests for the two paths are shuffled into one pool, so both see the same gateway load at every
moment (measured one after the other, the gateway's own latency drifts more than the guard adds). The
concurrent pool runs five times; the median round is reported, with every round listed.
Prints one JSON object.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import statistics
import sys
import time
from typing import Any

import httpx

PROMPT = "What payment methods do you accept? One sentence."
APP = "loadtest"
ROUNDS = 5


def _pct(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, max(0, round(q * (len(s) - 1))))]


def _stats(lat: list[float]) -> dict[str, float]:
    return {"n": len(lat), "p50_ms": round(statistics.median(lat), 2), "p95_ms": round(_pct(lat, 0.95), 2),
            "p99_ms": round(_pct(lat, 0.99), 2)}


async def measure(guard_url: str, gateway_url: str, guard_key: str, app_key: str, n: int, concurrency: int,
                  seed: int = 7) -> dict[str, Any]:
    body = {"model": "fast", "max_tokens": 64, "messages": [{"role": "user", "content": PROMPT}]}
    headers = {
        "guard": {"x-api-key": guard_key, "x-lgr-app": APP, "x-lgr-session": "latency"},
        "direct": {"x-api-key": app_key},
    }
    urls = {"guard": f"{guard_url}/v1/messages", "direct": f"{gateway_url}/v1/messages"}
    async with httpx.AsyncClient(timeout=60, limits=httpx.Limits(max_connections=concurrency * 2)) as client:

        async def call(path: str) -> tuple[float, httpx.Response]:
            t0 = time.perf_counter()
            r = await client.post(urls[path], json=body, headers=headers[path])
            return (time.perf_counter() - t0) * 1000, r

        for path in ("guard", "direct", "guard", "direct"):  # warm both cache entries and connections
            await call(path)

        async def pool(paths: list[str], conc: int) -> dict[str, Any]:
            sem = asyncio.Semaphore(conc)
            lat: dict[str, list[float]] = {"guard": [], "direct": []}
            hits = {"guard": 0, "direct": 0}
            errors = {"guard": 0, "direct": 0}

            async def one(path: str) -> None:
                async with sem:
                    ms, r = await call(path)
                lat[path].append(ms)
                hits[path] += r.headers.get("x-gateway-cache") == "exact"
                errors[path] += r.status_code != 200

            await asyncio.gather(*(one(p) for p in paths))
            out: dict[str, Any] = {"concurrency": conc}
            for p in ("direct", "guard"):
                out[p] = {**_stats(lat[p]), "cache_hits": hits[p], "errors": errors[p]}
            out["overhead_p50_ms"] = round(out["guard"]["p50_ms"] - out["direct"]["p50_ms"], 2)
            out["overhead_p95_ms"] = round(out["guard"]["p95_ms"] - out["direct"]["p95_ms"], 2)
            return out

        rng = random.Random(seed)
        seq = ["guard", "direct"] * 60
        rng.shuffle(seq)
        sequential = await pool(seq, 1)
        rounds: list[dict[str, Any]] = []
        for _ in range(ROUNDS):
            mixed = ["guard", "direct"] * n
            rng.shuffle(mixed)
            rounds.append(await pool(mixed, concurrency))
    # One round's p95 swings with the gateway's own tail; judge on the median round.
    concurrent = sorted(rounds, key=lambda r: r["overhead_p95_ms"])[len(rounds) // 2]
    return {"sequential": sequential, "concurrent": concurrent, "n_per_path": n, "rounds": [
        {k: r[k] for k in ("overhead_p50_ms", "overhead_p95_ms")} | {"direct_p95_ms": r["direct"]["p95_ms"]}
        for r in rounds]}


def main() -> int:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 256
    conc = int(sys.argv[2]) if len(sys.argv) > 2 else 32
    result = asyncio.run(measure(
        os.environ.get("LG_GUARD_URL", "http://guard:8080"), os.environ.get("LG_GATEWAY_URL", "http://gateway:8000"),
        os.environ["GG_GUARD_KEY"], os.environ["GG_KEY_LOADTEST"], n, conc))
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
