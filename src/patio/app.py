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

import uvicorn
from fastapi import FastAPI, Request

from patio import envs
from patio.api.lora_router import lora_router
from patio.api.node_manager_router import node_manager_router
from patio.api.server_router import server_router
from patio.application import PatioApplication, parse_worker_instance_info
from patio.config import (
    DEFAULT_PATIO_PORT,
    EXCLUDE_ENDPOINTS,
    EXIT_EVENT,
    MotorController,
    canonical_topo_type,
)
from patio.logger import configure_logging, init_logger
from patio.metrics.engine_collector import EngineCollector
from patio.metrics.engine_metric_rules import get_metric_standard_rules
from patio.metrics.fpm import FpmBridge
from patio.metrics.kv_events import KvEventBridge
from patio.metrics.load_snapshot import LoadPoller
from patio.metrics.metrics import REQUEST_COUNT, REQUEST_LATENCY, patio_registry
from patio.topo.client.base_topo_client import GroupTopoClient
from patio.topo.factory import create_topo_client
from patio.topo.status import set_fatal_error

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
        scrape_endpoint = urljoin(envs.INFERENCE_ENGINE_ENDPOINT, envs.METRIC_SCRAPE_PATH)
        engine_collector = EngineCollector(scrape_endpoint, get_metric_standard_rules(envs.INFERENCE_ENGINE))
        patio_registry.register(engine_collector)


def stop_topo_client_signal_handler(signal, frame):
    global topo_client
    if topo_client is not None:
        topo_client.unregister()
    sys.exit(0)


def run_topo_client(worker_instance_info: str, install_signal_handlers: bool = True) -> GroupTopoClient:
    logger = init_logger(__name__)
    logger.info("Starting Patio TopoClient...")
    logger.info(f"worker instance info: {worker_instance_info}")

    worker_dict = None
    try:
        worker_dict = json.loads(worker_instance_info)
    except json.decoder.JSONDecodeError as e:
        logger.error(f"Failed to decode worker instance info: {worker_instance_info}: {e}")
        sys.exit(1)

    if not worker_dict.get("topo_type"):
        topo_type = envs.TOPO_TYPE
        if not topo_type:
            logger.error(
                "No topo_type defined for worker instance, either --instance-info "
                "or env variable TOPO_TYPE should be set"
            )
            sys.exit(1)
        logger.info(f"Found topo type from env variable TOPO_TYPE: {topo_type}")
        worker_dict["topo_type"] = topo_type

    try:
        global topo_client
        worker_info = worker_dict["data"]
        if worker_info is None:
            logger.error('No worker info found for worker instance info, please set "data" field in instance info')
            sys.exit(1)
        topo_client = create_topo_client(worker_dict["topo_type"], worker_info)
        topo_client.wait_engine_ready(worker_info)
        topo_client.register("", worker_info)
        if install_signal_handlers:
            signal.signal(signal.SIGTERM, stop_topo_client_signal_handler)
            signal.signal(signal.SIGINT, stop_topo_client_signal_handler)

        _start_app_heartbeat(topo_client, worker_info, logger)

        return topo_client
    except Exception as e:
        logger.error(f"Failed to start Patio TopoClient: {e}")
        sys.exit(1)


def _start_app_heartbeat(client, worker_info: dict, logger) -> None:
    """Periodically re-register so a router/Controller restart recovers.

    For the Motor client register() is adopt-or-heartbeat and becomes a
    no-op once its internal worker thread owns heartbeats.
    """

    def _heartbeat_loop():
        interval = int(envs.HEARTBEAT_INTERVAL)
        while not EXIT_EVENT.wait(timeout=interval):
            try:
                client.register("", worker_info)
                logger.debug("heartbeat register ok")
            except Exception as e:
                logger.warning(f"heartbeat register failed: {e}")

    t = threading.Thread(target=_heartbeat_loop, daemon=True, name="patio-heartbeat")
    t.start()
    logger.info(f"heartbeat thread started, interval={envs.HEARTBEAT_INTERVAL}s")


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
    return canonical_topo_type(topo_type) == MotorController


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


def _prepare_motor_worker_info(worker_info: dict, agent_port: int) -> dict:
    """Wire the advertised agent_port to the port Patio actually listens on.

    The Controller probes ``pod_ip:agent_port``; advertising a different
    port than ``--port`` gets this Pod dropped from the instance. An
    explicitly configured port that disagrees is a startup error, an
    unset one inherits ``--port``.
    """
    prepared = dict(worker_info)
    configured = prepared.get("agent_port") or envs.MOTOR_AGENT_PORT
    if configured is not None and str(configured).strip() != str(agent_port):
        raise ValueError(
            "agent_port {!r} (instance info / MOTOR_AGENT_PORT) does not match "
            "--port {}; the Controller would probe a port Patio is not "
            "listening on".format(configured, agent_port)
        )
    prepared["agent_port"] = str(agent_port)
    return prepared


def _start_motor_client(client, worker_info: dict, logger) -> None:
    """Wait for the engine, adopt, and start the app-level heartbeat."""
    client.wait_engine_ready(worker_info)
    client.register("", worker_info)
    _start_app_heartbeat(client, worker_info, logger)


@asynccontextmanager
async def _motor_lifespan(client, worker_info: dict, host: str, port: int, logger):
    """Adopt only after the agent port is listening; unregister on shutdown.

    The Controller probes ``GET /node-manager/status`` while assembling an
    instance. Adopting before uvicorn binds the port would let that probe
    fail and the Controller drop this Pod's node manager from the instance.
    """

    async def _start_client():
        if not await asyncio.to_thread(_wait_for_local_port, host, port):
            message = "agent port {}:{} did not open; Motor Controller adoption skipped".format(host, port)
            logger.error(message)
            set_fatal_error(message)
            return
        try:
            # Signal handlers can only be installed from the main thread;
            # uvicorn owns SIGTERM/SIGINT and runs this lifespan shutdown.
            await asyncio.to_thread(_start_motor_client, client, worker_info, logger)
        except Exception as exc:
            logger.exception("failed to start Motor Controller topology client")
            set_fatal_error("Motor Controller topology client failed to start: {}".format(exc))

    task = asyncio.create_task(_start_client(), name="patio-motor-adopt")
    try:
        yield
    finally:
        task.cancel()
        # Tell an in-flight adopt/heartbeat to stop before stopping the
        # process, so a cancelled startup thread cannot register after the
        # agent port closes.
        EXIT_EVENT.set()
        await asyncio.to_thread(client.unregister)


def _configure_motor_topo_client(
    worker_instance_info: str, host: str, port: int, logger, ssl_enabled: bool = False
) -> None:
    """Construct the Motor client eagerly; adopt in the lifespan.

    Construction validates the whole configuration (endpoints,
    parallel_config/device_num, derive-endpoints sources, numeric MOTOR_*
    values, agent_port vs --port) before uvicorn starts, so a config error
    is a startup failure the orchestrator can see instead of a Pod that
    serves HTTP, reports unhealthy and never adopts. Only the adopt itself
    is deferred until the agent port is listening.
    """
    worker_info, _ = parse_worker_instance_info(worker_instance_info)
    worker_info = _prepare_motor_worker_info(worker_info, port)

    global topo_client
    topo_client = create_topo_client(MotorController, worker_info)

    if topo_client.controller_base_url.startswith("https://") and not ssl_enabled:
        logger.warning(
            "Controller management endpoint is https but the agent port "
            "serves plain HTTP; if the Controller's mgmt_tls_config requires "
            "HTTPS callbacks, its /node-manager/status probe cannot succeed. "
            "Pass --ssl-certfile/--ssl-keyfile to serve the agent port over TLS"
        )

    app.router.lifespan_context = lambda _app: _motor_lifespan(topo_client, worker_info, host, port, logger)
    logger.info("Motor Controller adoption configured for the lifespan startup")


def _resolve_ssl_kwargs(certfile: str, keyfile: str) -> dict:
    """Validate agent-port TLS settings and return uvicorn ssl kwargs."""
    if bool(certfile) != bool(keyfile):
        raise ValueError(
            "--ssl-certfile and --ssl-keyfile must be set together "
            "(or MOTOR_AGENT_TLS_CERTFILE / MOTOR_AGENT_TLS_KEYFILE)"
        )
    if not certfile:
        return {}
    for label, path in (("ssl certfile", certfile), ("ssl keyfile", keyfile)):
        if not os.path.isfile(path):
            raise ValueError("{} not found: {}".format(label, path))
    return {"ssl_certfile": certfile, "ssl_keyfile": keyfile}


def _resolve_fpm_enabled(flag: str | None) -> bool:
    if flag is not None:
        return flag == "on"
    return os.getenv("PATIO_FPM_ENABLED", "false").strip().lower() in (
        "true",
        "1",
        "yes",
        "on",
    )


def _parse_optional_int(name: str, value: str | None, logger) -> int | None:
    if value is None or value.strip() == "":
        return None
    try:
        return int(value)
    except ValueError:
        logger.error("%s=%r is not an integer", name, value)
        sys.exit(1)


def _settings_or_exit(loader, plane: str, logger) -> dict:
    try:
        return loader()
    except ValueError as exc:
        logger.error("invalid %s configuration: %s", plane, exc)
        sys.exit(1)


def _start_fpm_bridge(logger) -> None:
    settings = _settings_or_exit(envs.get_fpm_settings, "FPM", logger)
    if not settings["ipc_base"]:
        logger.error("FPM enabled but FPM_IPC_BASE is not set")
        sys.exit(1)
    FpmBridge(
        patio_registry,
        ipc_base=settings["ipc_base"],
        dp_ranks=settings["dp_ranks"],
        max_age=settings["max_age_seconds"],
        relay_endpoint=settings["relay_endpoint"],
        dp_size=_parse_optional_int("FPM_DP_SIZE", settings["dp_size"], logger),
        group_size=_parse_optional_int("RBG_LWP_GROUP_SIZE", settings["group_size"], logger),
        worker_index=_parse_optional_int("RBG_LWP_WORKER_INDEX", settings["worker_index"], logger),
    ).start()


def _resolve_plane_enabled(flag: str | None, env_var: str) -> bool:
    if flag is not None:
        return flag == "on"
    return os.getenv(env_var, "false").strip().lower() in (
        "true",
        "1",
        "yes",
        "on",
    )


def _start_load_poller(logger) -> None:
    settings = _settings_or_exit(envs.get_load_settings, "load", logger)
    LoadPoller(
        patio_registry,
        engine_endpoint=settings["engine_endpoint"],
        interval=settings["interval_seconds"],
        max_age=settings["max_age_seconds"],
    ).start()


def _start_kv_bridge(logger) -> None:
    settings = envs.get_kv_settings()
    KvEventBridge(
        patio_registry,
        sub_endpoint=settings["sub_endpoint"],
        relay_endpoint=settings["relay_endpoint"],
    ).start()


def main():
    parser = argparse.ArgumentParser(description="Run patio runtime server")
    parser.add_argument(
        "--enable-fastapi-docs",
        action="store_true",
        default=False,
        help="Enable FastAPI docs",
    )
    parser.add_argument("--host", type=str, default="0.0.0.0", help="Host to listen on")
    parser.add_argument("--port", type=int, default=DEFAULT_PATIO_PORT, help="Port to listen on")
    parser.add_argument("--instance-info", type=str, default="", help="instance info")
    parser.add_argument(
        "--ssl-certfile",
        type=str,
        default=os.getenv("MOTOR_AGENT_TLS_CERTFILE", ""),
        help="TLS certificate for the agent port (Controller mgmt TLS callbacks)",
    )
    parser.add_argument(
        "--ssl-keyfile",
        type=str,
        default=os.getenv("MOTOR_AGENT_TLS_KEYFILE", ""),
        help="TLS private key for the agent port",
    )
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
        "--fpm",
        choices=["on", "off"],
        default=None,
        help="FPM observation plane; overrides PATIO_FPM_ENABLED (flag > env > default off)",
    )
    parser.add_argument(
        "--load",
        choices=["on", "off"],
        default=None,
        help="Load observation plane; overrides PATIO_LOAD_ENABLED (flag > env > default off)",
    )
    parser.add_argument(
        "--kv",
        choices=["on", "off"],
        default=None,
        help="KV observation plane; overrides PATIO_KV_ENABLED (flag > env > default off)",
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
        logger.error("--events-config requires --instance-info to select the engine and worker")
        sys.exit(1)

    try:
        ssl_kwargs = _resolve_ssl_kwargs(args.ssl_certfile, args.ssl_keyfile)
    except ValueError as exc:
        logger.error("Invalid TLS configuration: %s", exc)
        sys.exit(1)

    _init_metrics(args.scrape_engine_metrics)

    if _resolve_fpm_enabled(args.fpm):
        _start_fpm_bridge(logger)

    if _resolve_plane_enabled(args.load, "PATIO_LOAD_ENABLED"):
        _start_load_poller(logger)

    if _resolve_plane_enabled(args.kv, "PATIO_KV_ENABLED"):
        _start_kv_bridge(logger)

    if args.instance_info and args.events_config:
        try:
            _configure_event_application(args.instance_info, args.events_config, logger)
        except Exception as exc:
            logger.error("Failed to configure event callbacks: %s", exc)
            sys.exit(1)
    elif args.instance_info:
        if _is_motor_controller(args.instance_info):
            try:
                _configure_motor_topo_client(
                    args.instance_info,
                    args.host,
                    args.port,
                    logger,
                    ssl_enabled=bool(ssl_kwargs),
                )
            except Exception as exc:
                # Configuration errors are startup failures: exiting lets
                # the orchestrator surface them (CrashLoopBackOff) instead
                # of a healthy-looking Pod that never adopts.
                logger.error("Failed to configure Motor Controller topology client: %s", exc)
                sys.exit(1)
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
            **ssl_kwargs,
        )
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    except Exception as e:
        logger.error(f"Failed to start server: {e}")
        traceback.print_exception(e)
        sys.exit(1)


if __name__ == "__main__":
    main()
