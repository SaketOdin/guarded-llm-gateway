"""Routes this service adds in front of lgr's router (registered first, so they take precedence).

* ``POST /v1/messages``: lgr's proxy route, plus ``stream: true`` (guarded SSE, see ``streaming``).
* ``GET /metrics``: with ``PROMETHEUS_MULTIPROC_DIR`` set (the Docker image sets it), the counters of
  every uvicorn worker are aggregated, so one scrape sees the whole service, not one worker.
"""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from lgr.api import ContainerDep, authorize
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest, multiprocess

from guarded_gateway.proxy import GatewayGuardedProxy
from guarded_gateway.streaming import GuardedStream

router = APIRouter()


@router.post("/v1/messages")
async def messages(
    request: Request, c: ContainerDep,
    x_api_key: Annotated[str | None, Header()] = None,
    x_lgr_app: Annotated[str, Header(max_length=100)] = "default",
    x_lgr_session: Annotated[str, Header(max_length=200)] = "",
) -> Response:
    authorize(c, x_api_key, x_lgr_app)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    proxy = c.proxy
    if body.get("stream") and isinstance(proxy, GatewayGuardedProxy):
        outcome = await proxy.handle_stream(body, x_lgr_app, x_lgr_session)
        if isinstance(outcome, GuardedStream):
            return StreamingResponse(outcome.events, media_type="text/event-stream", headers=outcome.headers)
        return JSONResponse(outcome.body, status_code=outcome.status, headers=outcome.headers)
    result = await proxy.handle(body, x_lgr_app, x_lgr_session)
    return JSONResponse(result.body, status_code=result.status, headers=result.headers)


@router.get("/metrics")
async def metrics() -> Response:
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
