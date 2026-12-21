"""Canary scoping that keeps the gateway's exact cache useful.

The guard plants a canary in every system prompt. The gateway's cache key hashes the system text, so
a fresh random canary per request means no two requests ever share a cache entry. ``HourlyCanaryStore``
derives one canary per (app, UTC hour) from a secret with HMAC:

* identical requests within the hour share a system prompt, so the gateway can serve them from cache;
* every replica derives the same token without shared state;
* a leaked token still identifies its app and hour, and stays detectable for the following hour.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Callable

from lgr.detectors.canary import PREFIX, CanaryStore

HOUR_S = 3600


class HourlyCanaryStore(CanaryStore):
    def __init__(self, secret: str, clock: Callable[[], float] = time.time, max_per_app: int = 10_000) -> None:
        super().__init__(max_per_app=max_per_app)
        self._secret = secret.encode()
        self._clock = clock

    def token_for(self, app_id: str, hour: int) -> str:
        digest = hmac.new(self._secret, f"{app_id}:{hour}".encode(), hashlib.sha256).hexdigest()
        return f"{PREFIX}{digest[:16]}"

    def issue(self, app_id: str) -> str:
        hour = int(self._clock() // HOUR_S)
        token = self.token_for(app_id, hour)
        self.register(app_id, token)
        return token

    def tokens(self, app_id: str) -> list[str]:
        # Registered tokens plus this hour's and last hour's, so a leak is caught on any replica and
        # across the hour boundary even if this replica never issued that token itself.
        hour = int(self._clock() // HOUR_S)
        derived = [self.token_for(app_id, hour), self.token_for(app_id, hour - 1)]
        return list(dict.fromkeys([*super().tokens(app_id), *derived]))
