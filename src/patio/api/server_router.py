# -*- coding: utf-8 -*-
# @Author: zibai.gj

from fastapi import APIRouter
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST, REGISTRY
from starlette.responses import JSONResponse, Response

from patio.logger import init_logger
from patio.metrics.metrics import patio_registry
from patio.topo.status import get_fatal_error

server_router = APIRouter()
logger = init_logger(__name__)


@server_router.get("/")
async def root():
    return {"message": "Patio Server is running"}


@server_router.get("/metrics")
def metrics():
    """
    Returns the metrics for Prometheus.
    """
    data = generate_latest(patio_registry)
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)


# Health check endpoint
@server_router.get("/health")
async def health():
    # for liveness check. A fatal topo error (for example a permanently
    # rejected adopt) must be visible to the orchestrator, not just in logs.
    fatal = get_fatal_error()
    if fatal is not None:
        return JSONResponse(
            status_code=503, content={"status": "error", "error": fatal}
        )
    return JSONResponse(status_code=200, content={"status": "ok"})


@server_router.get("/ready")
async def ready():
    # Readiness alias of the /health fatal signal above: a terminal topo
    # failure (for example a permanently rejected Motor adopt) means this
    # Pod will never register, so it must not look ready. Point the
    # readinessProbe here (or at /health); do not point a livenessProbe at
    # either while fatal, or the orchestrator restart-loops a Pod whose
    # configuration error a restart cannot fix.
    fatal = get_fatal_error()
    if fatal is not None:
        return JSONResponse(
            status_code=503, content={"status": "not_ready", "error": fatal}
        )
    return JSONResponse(status_code=200, content={"status": "ok"})
