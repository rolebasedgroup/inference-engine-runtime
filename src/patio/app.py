# -*- coding: utf-8 -*-
# @Author: zibai.gj
import argparse
import asyncio
import json
import os
import signal
import socket
import sys
import threading
import time
import traceback
from contextlib import asynccontextmanager
from urllib.parse import urljoin
from prometheus_client import REGISTRY

from patio import envs
from patio.application import PatioApplication, parse_worker_instance_info
from patio.api.server_router import server_router
from patio.api.lora_router import lora_router
from patio.api.node_manager_router import node_manager_router
from patio.config import DEFAULT_PATIO_PORT, EXCLUDE_ENDPOINTS, EXIT_EVENT
from patio.logger import configure_logging, init_logger

from patio.metrics.engine_collector import EngineCollector
from patio.metrics.engine_metric_rules import get_metric_standard_rules
from patio.metrics.metrics import REQUEST_COUNT, REQUEST_LATENCY, patio_registry

from patio.topo.client.base_topo_client import GroupTopoClient

from fastapi import FastAPI, Request
import uvicorn

from patio.topo.factory import create_topo_client

app = FastAPI(title="Patio Server", debug=False)

# add router
app.include_router(server_router)
app.include_router(lora_router)
# Motor Controller agent callback. It is served for every topo type; the probe
# answers False when no Motor Controller client installed one.
app.include_router(node_manager_router)

topo_client: GroupTopoClient = None
patio_application: PatioApplication | None = None


# Middleware to collect metrics
@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    method = request.method
    endpoint = request.scope.get("path")

    # skip metrics endpoints
    for exclude_endpoint in EXCLUDE_ENDPOINTS:
        if endpoint.startswith(exclude_endpoint):
            response = await call_next(request)
            return response

    start_time = time.perf_counter()
    response = await call_next(request)
    status = response.status_code
    duration = time.perf_counter() - start_time

    # Update metrics
    REQUEST_COUNT.labels(method=method, endpoint=endpoint, status=status).inc()
    REQUEST_LATENCY.labels(method=method, endpoint=endpoint).observe(duration)
    return response


def _init_metrics(scrape_metrics: bool):
    if scrape_metrics and envs.INFERENCE_ENGINE_ENDPOINT:
        scrape_endpoint = urljoin(
            envs.INFERENCE_ENGINE_ENDPOINT, envs.METRIC_SCRAPE_PATH
        )
        engine_collector = EngineCollector(
            scrape_endpoint, get_metric_standard_rules(envs.INFERENCE_ENGINE)
        )
        patio_registry.register(engine_collector)


def stop_topo_client_signal_handler(signal, frame):
    global topo_client
    if topo_client is not None:
        topo_client.unregister()
    sys.exit(0)


def run_topo_client(
    worker_instance_info: str, install_signal_handlers: bool = True
) -> GroupTopoClient:
    logger = init_logger(__name__)
    logger.info("Starting Patio TopoClient...")
    logger.info(f"worker instance info: {worker_instance_info}")

    worker_dict = None
    try:
        worker_dict = json.loads(worker_instance_info)
    except json.decoder.JSONDecodeError as e:
        logger.error(
            f"Failed to decode worker instance info: {worker_instance_info}: {e}"
        )
        sys.exit(1)

    if not worker_dict.get("topo_type"):
        topo_type = envs.TOPO_TYPE
        if not topo_type:
            logger.error(
                f"No topo_type defined for worker instance, either --instance-info or env variable TOPO_TYPE should be set"
            )
            sys.exit(1)
        logger.info(f"Found topo type from env variable TOPO_TYPE: {topo_type}")
        worker_dict["topo_type"] = topo_type

    try:
        global topo_client
        worker_info = worker_dict["data"]
        if worker_info is None:
            logger.error(
                f'No worker info found for worker instance info, please set "data" field in instance info'
            )
            sys.exit(1)
        topo_client = create_topo_client(worker_dict["topo_type"], worker_info)
        topo_client.wait_engine_ready(worker_info)
        topo_client.register("", worker_info)
        if install_signal_handlers:
            signal.signal(signal.SIGTERM, stop_topo_client_signal_handler)
            signal.signal(signal.SIGINT, stop_topo_client_signal_handler)

        # Start a heartbeat thread to periodically re-register with the router,
        # ensuring workers automatically recover registration after a router restart.
        def _heartbeat_loop():
            interval = int(envs.HEARTBEAT_INTERVAL)
            while not EXIT_EVENT.wait(timeout=interval):
                try:
                    topo_client.register("", worker_info)
                    logger.debug("heartbeat register ok")
                except Exception as e:
                    logger.warning(f"heartbeat register failed: {e}")

        t = threading.Thread(
            target=_heartbeat_loop, daemon=True, name="patio-heartbeat"
        )
        t.start()
        logger.info(f"heartbeat thread started, interval={envs.HEARTBEAT_INTERVAL}s")

        return topo_client
    except Exception as e:
        logger.error(f"Failed to start Patio TopoClient: {e}")
        sys.exit(1)


def _configure_event_application(
    worker_instance_info: str,
    events_config: str,
    logger,
) -> None:
    """Create the event application and register FastAPI lifecycle handlers."""

    worker_info, topo_type = parse_worker_instance_info(worker_instance_info)
    application = PatioApplication(
        worker_info=worker_info,
        topo_type=topo_type,
        events_config=events_config,
    )
    global patio_application
    patio_application = application

    @asynccontextmanager
    async def event_application_lifespan(_app: FastAPI):
        try:
            await application.start()
            yield
        finally:
            await application.stop()

    # FastAPI deprecated the @app.on_event startup/shutdown decorators in
    # favor of a router lifespan context.
    app.router.lifespan_context = event_application_lifespan

    logger.info(
        "event callback application configured",
        extra={"events_config": events_config, "topo_type": topo_type},
    )


def _is_motor_controller(worker_instance_info: str) -> bool:
    """Whether this worker registers through the Motor Controller adopt path."""

    try:
        _, topo_type = parse_worker_instance_info(worker_instance_info)
    except ValueError:
        return False
    return topo_type.lower().replace("_", "-") in (
        "motor-controller",
        "motorcontroller",
    )


def _wait_for_local_port(host: str, port: int, timeout: float = 30.0) -> bool:
    """Wait until Patio's own HTTP port accepts connections."""

    if host in ("", "0.0.0.0"):
        target = "127.0.0.1"
    elif host == "::":
        target = "::1"
    else:
        target = host
    family = socket.AF_INET6 if ":" in target else socket.AF_INET
    address = (target, port, 0, 0) if family == socket.AF_INET6 else (target, port)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                if sock.connect_ex(address) == 0:
                    return True
        except OSError:
            pass
        time.sleep(0.1)
    return False


def _configure_motor_topo_client(
    worker_instance_info: str, host: str, port: int, logger
) -> None:
    """Adopt with the Motor Controller only after the agent port is listening.

    The Controller probes ``GET /node-manager/status`` while assembling an
    instance. Adopting before uvicorn binds the port would let that probe fail
    and the Controller drop this Pod's node manager from the instance, so the
    client starts in the lifespan startup instead of before ``uvicorn.run``.
    """

    @asynccontextmanager
    async def motor_lifespan(_app: FastAPI):
        async def _start_client():
            if not await asyncio.to_thread(_wait_for_local_port, host, port):
                logger.error(
                    "agent port %s:%s did not open; skipping Motor Controller adoption",
                    host,
                    port,
                )
                return
            try:
                # Signal handlers can only be installed from the main thread;
                # uvicorn owns SIGTERM/SIGINT and runs this lifespan shutdown.
                await asyncio.to_thread(run_topo_client, worker_instance_info, False)
            except SystemExit as exc:
                logger.error("Motor Controller topology client exited: %s", exc.code)
            except Exception:
                logger.exception("failed to start Motor Controller topology client")

        task = asyncio.create_task(_start_client(), name="patio-motor-adopt")
        try:
            yield
        finally:
            task.cancel()
            # Tell an in-flight adopt/heartbeat to stop before stopping the
            # process, so a cancelled startup thread cannot register after the
            # agent port closes.
            EXIT_EVENT.set()
            client = topo_client
            if client is not None:
                await asyncio.to_thread(client.unregister)

    app.router.lifespan_context = motor_lifespan
    logger.info("Motor Controller adoption configured for the lifespan startup")


def main():
    parser = argparse.ArgumentParser(description="Run patio runtime server")
    parser.add_argument(
        "--enable-fastapi-docs",
        action="store_true",
        default=False,
        help="Enable FastAPI docs",
    )
    parser.add_argument("--host", type=str, default="0.0.0.0", help="Host to listen on")
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PATIO_PORT, help="Port to listen on"
    )
    parser.add_argument("--instance-info", type=str, default="", help="instance info")
    parser.add_argument(
        "--events-config",
        type=str,
        default=os.getenv("EVENTS_CONFIG", ""),
        help="Path to events.yaml; when set, startup and shutdown use event callbacks",
    )
    parser.add_argument(
        "--scrape-engine-metrics",
        type=bool,
        default=True,
        help="Enable to scrape engine metrics",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Set the logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )
    args = parser.parse_args()
    configure_logging(log_level=args.log_level)
    logger = init_logger(__name__)
    logger.info("Use %s to start up runtime server", args)

    if args.events_config and not args.instance_info:
        logger.error(
            "--events-config requires --instance-info to select the engine and worker"
        )
        sys.exit(1)

    _init_metrics(args.scrape_engine_metrics)

    if args.instance_info and args.events_config:
        try:
            _configure_event_application(args.instance_info, args.events_config, logger)
        except Exception as exc:
            logger.error("Failed to configure event callbacks: %s", exc)
            sys.exit(1)
    elif args.instance_info:
        if _is_motor_controller(args.instance_info):
            _configure_motor_topo_client(
                args.instance_info, args.host, args.port, logger
            )
        else:
            run_topo_client(args.instance_info)

    # Run the server
    try:
        uvicorn.run(
            app=app,
            host=args.host,
            port=args.port,
            reload=False,
            timeout_graceful_shutdown=10,
        )
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    except Exception as e:
        logger.error(f"Failed to start server: {e}")
        traceback.print_exception(e)
        sys.exit(1)


if __name__ == "__main__":
    main()
