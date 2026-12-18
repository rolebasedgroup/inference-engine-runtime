# -*- coding: utf-8 -*-
# @Author: dunjin

"""Agent callbacks the Motor Controller invokes on Patio.

When Patio adopts an instance with ``agent_capabilities=["status"]``, the
Controller calls ``GET /node-manager/status`` while assembling the instance and
when it pre-checks a heartbeat timeout. ``status`` is the only callback Patio
implements: it never authorizes the Controller to stop, restart or fail over
the engine, because Patio does not own the engine lifecycle.

The route must stay cheap: the Controller polls it a few times per assembly, so
the probe caches for a short TTL (see the Motor client).
"""

from fastapi import APIRouter
from starlette.responses import JSONResponse

from patio.logger import init_logger
from patio.topo.status import get_status_probe

node_manager_router = APIRouter()
logger = init_logger(__name__)


@node_manager_router.get("/node-manager/status")
def node_manager_status(relaxed: bool = False):
    """Report whether this agent's engine endpoints are serving.

    Args:
        relaxed: Motor's relaxed probe. Without it every endpoint must be
            ``normal``; with it a still-starting endpoint counts as healthy and
            only an endpoint that answered with a non-200 status is abnormal.
    """
    probe = get_status_probe()
    if probe is None:
        # No Motor Controller client is active. Answer with a well-formed body
        # instead of a 404 so the Controller's probe fails cleanly rather than
        # treating the agent as unreachable mid-assembly.
        logger.debug("node-manager status probe called without an active topo client")
        return JSONResponse(status_code=200, content={"status": False})
    return {"status": bool(probe(bool(relaxed)))}
