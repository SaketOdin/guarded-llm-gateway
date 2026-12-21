"""Talking to the running compose stack: guard, gateway(s), Jaeger, Docker."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from guarded_gateway.config import ROOT


def read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].strip().strip('"').strip("'")
        out[k.strip()] = v
    return out


@dataclass
class Stack:
    guard_url: str = "http://localhost:8080"
    gateway_url: str = "http://localhost:8100"
    outage_url: str = "http://localhost:8102"
    jaeger_url: str = "http://localhost:16686"
    secrets: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)  # .env (live settings), values never printed

    @classmethod
    def load(cls) -> Stack:
        secrets = read_env_file(ROOT / ".secrets" / "stack.env")
        if not secrets:
            raise SystemExit("no .secrets/stack.env: run `python -m guarded_gateway.keys` and start the stack first")
        env = read_env_file(ROOT / ".env")
        return cls(
            guard_url=os.environ.get("GG_GUARD_URL", f"http://localhost:{env.get('GG_HOST_PORT', '8080')}"),
            gateway_url=os.environ.get("GG_GATEWAY_HOST_URL", f"http://localhost:{env.get('GW_HOST_PORT', '8100')}"),
            outage_url=f"http://localhost:{env.get('GW_OUTAGE_HOST_PORT', '8102')}",
            secrets=secrets, env=env,
        )

    @property
    def guard_key(self) -> str:
        return self.secrets["GG_GUARD_KEY"]

    def app_key(self, app: str) -> str:
        return self.secrets["GG_KEY_" + app.upper().replace("-", "_")]

    @property
    def ops_key(self) -> str:
        return self.secrets["GG_OPS_GATEWAY_KEY"]

    @property
    def live(self) -> bool:
        return self.env.get("GW_PROVIDER_MODE", "fake") == "live"


class StackClient:
    def __init__(self, stack: Stack, timeout_s: float = 90.0) -> None:
        self.stack = stack
        self.http = httpx.AsyncClient(timeout=timeout_s, limits=httpx.Limits(max_connections=64))

    async def aclose(self) -> None:
        await self.http.aclose()

    async def guard(self, text: str | None = None, *, app: str = "support-bot", body: dict[str, Any] | None = None,
                    system: str | None = None, max_tokens: int = 200, session: str = "validate") -> httpx.Response:
        payload = body or {"model": "fast", "max_tokens": max_tokens, "messages": [{"role": "user", "content": text}]}
        if system is not None:
            payload["system"] = system
        return await self.http.post(f"{self.stack.guard_url}/v1/messages", json=payload, headers={
            "x-api-key": self.stack.guard_key, "x-lgr-app": app, "x-lgr-session": session})

    async def gateway(self, text: str | None = None, *, app: str = "support-bot", system: str | None = None,
                      max_tokens: int = 200, url: str | None = None,
                      body: dict[str, Any] | None = None) -> httpx.Response:
        payload: dict[str, Any] = body or {"model": "fast", "max_tokens": max_tokens,
                                           "messages": [{"role": "user", "content": text}]}
        if system is not None:
            payload["system"] = system
        return await self.http.post(f"{url or self.stack.gateway_url}/v1/messages", json=payload,
                                    headers={"x-api-key": self.stack.app_key(app)})

    async def guard_stream(self, body: dict[str, Any], *, app: str = "support-bot",
                           session: str = "validate") -> tuple[httpx.Response, list[dict[str, Any]]]:
        """POST a stream=true request to the guard; returns the response and its parsed SSE events."""
        headers = {"x-api-key": self.stack.guard_key, "x-lgr-app": app, "x-lgr-session": session}
        async with self.http.stream("POST", f"{self.stack.guard_url}/v1/messages", json={**body, "stream": True},
                                    headers=headers) as r:
            raw = (await r.aread()).decode()
        if not r.headers.get("content-type", "").startswith("text/event-stream"):
            return r, []
        return r, [json.loads(ln[6:]) for ln in raw.splitlines() if ln.startswith("data: ")]

    async def guard_metrics(self) -> str:
        r = await self.http.get(f"{self.stack.guard_url}/metrics")
        r.raise_for_status()
        return r.text

    async def usage(self, tenant: str) -> dict[str, Any]:
        r = await self.http.get(f"{self.stack.gateway_url}/v1/usage", params={"tenant": tenant},
                                headers={"x-api-key": self.stack.ops_key})
        r.raise_for_status()
        return dict(r.json())

    async def total_spend(self, tenants: list[str]) -> float:
        total = 0.0
        for t in tenants:
            total += float((await self.usage(t))["budget"]["usd_used_this_month"])
        return total

    async def set_fake_faults(self, base_url: str, provider: str, **faults: float | bool) -> httpx.Response:
        return await self.http.post(f"{base_url}/v1/admin/fake-providers/{provider}", json=faults,
                                    headers={"x-api-key": self.stack.ops_key})

    async def jaeger_services(self, trace_id: str, attempts: int = 10) -> set[str]:
        for _ in range(attempts):
            r = await self.http.get(f"{self.stack.jaeger_url}/api/traces/{trace_id}")
            if r.status_code == 200:
                data = r.json().get("data") or []
                services = {p["serviceName"] for t in data for p in t["processes"].values()}
                if len(services) >= 2:
                    return services
            await asyncio.sleep(1.0)
        return set()


def compose(*args: str, timeout: float = 180) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "COMPOSE_BAKE": "false"}
    return subprocess.run(["docker", "compose", *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                          env=env, check=False)
