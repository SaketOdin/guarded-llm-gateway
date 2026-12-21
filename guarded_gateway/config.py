"""Settings (``GG_``-prefixed env vars) and the per-app gateway routing table.

The guardrails engine keeps its own ``LGR_*`` settings (API keys, judge, audit). This module adds
only what the integration needs: where the gateway is, which gateway key each app uses, and how
canaries are scoped.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]
DEV_CANARY_SECRET = "dev-canary-secret-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="GG_", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    service_name: str = "guarded-llm-gateway"

    policy_path: str = "policies/stack.yaml"
    apps_file: str = "config/apps.yaml"

    gateway_url: str = "http://localhost:8000"
    gateway_timeout_s: float = 60.0

    # "app_hourly": one canary per app per UTC hour, derived from canary_secret, so identical requests
    # share a system prompt (gateway cache hits) and every replica derives the same token.
    # "request": a fresh canary on every request (strongest attribution, no gateway cache hits).
    canary_scope: Literal["app_hourly", "request"] = "app_hourly"
    canary_secret: str = DEV_CANARY_SECRET

    default_model: str = "fast"
    default_max_tokens: int = Field(default=16000, ge=1, le=128_000)

    otel_enabled: bool = False
    otel_endpoint: str = "http://localhost:4317"

    def validate_for_prod(self) -> None:
        if self.env == "prod" and self.canary_secret == DEV_CANARY_SECRET:
            raise ValueError("GG_CANARY_SECRET must be set to a secret value in prod")


class AppRoute(BaseModel):
    key_env: str  # name of the env var holding this app's gateway key (never the key itself)
    model: str | None = None  # default alias when the request names none
    gateway_url: str | None = None  # override, e.g. a second gateway for an outage drill
    # Images and binary documents (PDF, file or URL sources) cannot be scanned by text rules.
    # "allow": forward them, counted in x-gg-unscanned-attachments; "block": reject with 400.
    attachments: Literal["allow", "block"] = "allow"


class AppsFile(BaseModel):
    apps: dict[str, AppRoute]


@dataclass(frozen=True)
class ResolvedRoute:
    app_id: str
    gateway_url: str
    api_key: str
    model: str
    attachments: Literal["allow", "block"] = "allow"


def resolve_path(p: str | Path) -> Path:
    path = Path(p)
    if path.is_absolute() or path.exists():
        return path
    return ROOT / path


def load_routes(settings: Settings, app_ids: set[str], env: dict[str, str] | None = None) -> dict[str, ResolvedRoute]:
    """Resolve every policy app to a gateway URL + key. Refuses to start if any app is unmapped.

    Failing here, at startup, means a missing key shows up at deploy time rather than as a 5xx on
    some user's request.
    """
    env = dict(os.environ) if env is None else env
    raw = yaml.safe_load(resolve_path(settings.apps_file).read_text(encoding="utf-8"))
    parsed = AppsFile.model_validate(raw)
    missing_route = sorted(app_ids - set(parsed.apps))
    if missing_route:
        raise ValueError(f"apps in the guard policy with no gateway route in {settings.apps_file}: {missing_route}")
    routes: dict[str, ResolvedRoute] = {}
    missing_key: list[str] = []
    for app_id in sorted(app_ids):
        r = parsed.apps[app_id]
        key = env.get(r.key_env, "").strip()
        if not key:
            missing_key.append(f"{app_id} ({r.key_env})")
            continue
        routes[app_id] = ResolvedRoute(
            app_id=app_id,
            gateway_url=(r.gateway_url or settings.gateway_url).rstrip("/"),
            api_key=key,
            model=r.model or settings.default_model,
            attachments=r.attachments,
        )
    if missing_key:
        raise ValueError("gateway keys missing from the environment for: " + ", ".join(missing_key)
                         + ". Run `python -m guarded_gateway.keys` to mint dev keys.")
    return routes


@lru_cache
def get_settings() -> Settings:
    return Settings()
