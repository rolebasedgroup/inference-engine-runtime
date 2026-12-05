# -*- coding: utf-8 -*-
# @Author: zibai.gj

# -*- coding: utf-8 -*-
# @Author: zibai.gj
# @Time  : 2025-03-07

import os

from patio.config import DEFAULT_PATIO_PORT

# Inference Engine Config
INFERENCE_ENGINE = os.getenv("INFERENCE_ENGINE", "sglang")
INFERENCE_ENGINE_VERSION = os.getenv("INFERENCE_ENGINE_VERSION", "v0.5.3")
INFERENCE_ENGINE_ENDPOINT = os.getenv("INFERENCE_ENGINE_ENDPOINT")

# Prometheus
PROMETHEUS_MULTIPROC_DIR = os.getenv("PROMETHEUS_MULTIPROC_DIR", "/tmp/patio/metrics/")

# Standard Inference Engine Metrics
METRIC_SCRAPE_PATH = os.getenv("METRIC_SCRAPE_PATH", "/metrics")

# Topo
TOPO_TYPE = os.getenv("TOPO_TYPE")
TOPO_CONFIG_FILE = os.getenv("TOPO_CONFIG_FILE", "/etc/patio/instance-config.yaml")
ROUTER_ROLE_NAME = os.getenv("ROUTER_ROLE_NAME") or os.getenv("SGL_ROUTER_ROLE_NAME")
ROUTER_PORT = os.getenv("ROUTER_PORT") or os.getenv("SGL_ROUTER_PORT")
TOPO_CONNECT_TIMEOUT = float(os.getenv("TOPO_CONNECT_TIMEOUT", "3"))
TOPO_HEALTH_CHECK_TIMEOUT = float(os.getenv("TOPO_HEALTH_CHECK_TIMEOUT", "30"))
TOPO_REGISTER_TIMEOUT = float(os.getenv("TOPO_REGISTER_TIMEOUT", "10"))
SCHEDULER_ROLE_NAME = os.getenv("SCHEDULER_ROLE_NAME")
_topo_register_endpoint = os.getenv("TOPO_REGISTER_ENDPOINT")

# MindIE Motor Controller adoption (TOPO_TYPE=motor-controller). Patio is the
# per-node agent: it adopts an already-running engine for RAS and heartbeats it.
# The Controller never launches the engine, so nothing here grants lifecycle
# ownership (see MOTOR_AGENT_CAPABILITIES).
MOTOR_CONTROLLER_ENDPOINT = os.getenv("MOTOR_CONTROLLER_ENDPOINT")
# Management-plane TLS: set the scheme to https and, when the Controller uses a
# private CA, point MOTOR_CONTROLLER_VERIFY at the CA bundle (or "false" to skip
# verification for a lab deployment).
MOTOR_CONTROLLER_SCHEME = os.getenv("MOTOR_CONTROLLER_SCHEME", "http")
MOTOR_CONTROLLER_VERIFY = os.getenv("MOTOR_CONTROLLER_VERIFY")
MOTOR_CONTROLLER_ROLE_NAME = os.getenv("MOTOR_CONTROLLER_ROLE_NAME")
MOTOR_CONTROLLER_PORT = os.getenv("MOTOR_CONTROLLER_PORT")
MOTOR_JOB_NAME = os.getenv("MOTOR_JOB_NAME")
MOTOR_MODEL_NAME = os.getenv("MOTOR_MODEL_NAME")
MOTOR_ENGINE_TYPE = os.getenv("MOTOR_ENGINE_TYPE")
MOTOR_AGENT_PORT = os.getenv("MOTOR_AGENT_PORT")
MOTOR_AGENT_CAPABILITIES = os.getenv("MOTOR_AGENT_CAPABILITIES")
MOTOR_DISPATCH_CAPABILITIES = os.getenv("MOTOR_DISPATCH_CAPABILITIES")
MOTOR_PARALLEL_CONFIG = os.getenv("MOTOR_PARALLEL_CONFIG")
MOTOR_DEVICE_NUM = os.getenv("MOTOR_DEVICE_NUM")
MOTOR_NNODES = os.getenv("MOTOR_NNODES")
MOTOR_NODE_RANK = os.getenv("MOTOR_NODE_RANK")
MOTOR_ENABLE_MULTI_ENDPOINTS = os.getenv("MOTOR_ENABLE_MULTI_ENDPOINTS")
MOTOR_ENDPOINT_IDS = os.getenv("MOTOR_ENDPOINT_IDS")
MOTOR_INSTANCE_ID = os.getenv("MOTOR_INSTANCE_ID")
MOTOR_STATE_FILE = os.getenv(
    "MOTOR_STATE_FILE", "/tmp/patio/motor-controller-state.json"
)
# Endpoint-group opt-in. One endpoint is adopted by default (TP/PP/EP and
# internal-LB DP expose a single API server); these select an explicit DP group
# or derive its ports from parallel_config + device_num.
MOTOR_INSTANCE_ENDPOINTS = os.getenv("MOTOR_INSTANCE_ENDPOINTS")
MOTOR_BASE_PORT = os.getenv("MOTOR_BASE_PORT")
MOTOR_PORT_STEP = os.getenv("MOTOR_PORT_STEP")
MOTOR_ENDPOINT_NUM = os.getenv("MOTOR_ENDPOINT_NUM")
MOTOR_DERIVE_ENDPOINTS = os.getenv("MOTOR_DERIVE_ENDPOINTS")
MOTOR_HEARTBEAT_INTERVAL = float(os.getenv("MOTOR_HEARTBEAT_INTERVAL", "3"))
MOTOR_HEARTBEAT_TIMEOUT = float(os.getenv("MOTOR_HEARTBEAT_TIMEOUT", "5"))
MOTOR_HEALTH_PROBE_TIMEOUT = float(os.getenv("MOTOR_HEALTH_PROBE_TIMEOUT", "3"))
MOTOR_ADOPT_RETRY_TIMES = int(os.getenv("MOTOR_ADOPT_RETRY_TIMES", "3"))
MOTOR_ADOPT_RETRY_INTERVAL = float(os.getenv("MOTOR_ADOPT_RETRY_INTERVAL", "2"))
MOTOR_ASSEMBLE_RETRY_INTERVAL = float(
    os.getenv("MOTOR_ASSEMBLE_RETRY_INTERVAL", "3")
)
MOTOR_STATUS_PROBE_TIMEOUT = float(os.getenv("MOTOR_STATUS_PROBE_TIMEOUT", "2"))
MOTOR_STATUS_CACHE_TTL = float(os.getenv("MOTOR_STATUS_CACHE_TTL", "1"))

# Patio config
HEALTH_CHECK_INTERVAL = os.getenv("HEALTH_CHECK_INTERVAL", 300)
HEARTBEAT_INTERVAL = os.getenv("HEARTBEAT_INTERVAL", 10)

# Event callback defaults. The helpers read the process environment lazily so
# tests and embedded callers can override it with monkeypatch.
EVENT_POLL_INTERVAL = "1"
EVENT_CALLBACK_RETRY_TIMES = "60"
EVENT_CALLBACK_RETRY_INTERVAL = "3"
# End callbacks must fit inside a Pod's termination grace period. The legacy
# 60 x 3s retry loop is too long for the default 30s grace period.
EVENT_END_CALLBACK_RETRY_TIMES = "5"
EVENT_END_CALLBACK_RETRY_INTERVAL = "1"
EVENT_END_CALLBACK_TIMEOUT = "15"
# The downwardAPI label file can lag label removal by tens of seconds.
EVENT_SIGNAL_INTERVAL = "60"


def get_event_poll_interval() -> float:
    return float(os.getenv("EVENT_POLL_INTERVAL", EVENT_POLL_INTERVAL))


def get_event_callback_retry_times() -> int:
    return int(os.getenv("EVENT_CALLBACK_RETRY_TIMES", EVENT_CALLBACK_RETRY_TIMES))


def get_event_callback_retry_interval() -> float:
    return float(
        os.getenv("EVENT_CALLBACK_RETRY_INTERVAL", EVENT_CALLBACK_RETRY_INTERVAL)
    )


def get_event_end_callback_retry_times() -> int:
    return int(
        os.getenv("EVENT_END_CALLBACK_RETRY_TIMES", EVENT_END_CALLBACK_RETRY_TIMES)
    )


def get_event_end_callback_retry_interval() -> float:
    return float(
        os.getenv(
            "EVENT_END_CALLBACK_RETRY_INTERVAL", EVENT_END_CALLBACK_RETRY_INTERVAL
        )
    )


def get_event_end_callback_timeout() -> float:
    return float(
        os.getenv("EVENT_END_CALLBACK_TIMEOUT", EVENT_END_CALLBACK_TIMEOUT)
    )


def get_event_signal_interval() -> float:
    return float(os.getenv("EVENT_SIGNAL_INTERVAL", EVENT_SIGNAL_INTERVAL))


def is_lifecycle_api_insecure() -> bool:
    return os.getenv("LIFECYCLE_API_INSECURE", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }

# RBG Env
GROUP_NAME = os.getenv("RBG_GROUP_NAME")
ROLE_NAME = os.getenv("RBG_ROLE_NAME")
ROLE_INDEX = os.getenv("RBG_ROLE_INDEX")

LWS_GROUP_SIZE = os.getenv("LWS_GROUP_SIZE")


def get_topo_register_endpoint() -> str | None:
    if _topo_register_endpoint:
        return _topo_register_endpoint
    if SCHEDULER_ROLE_NAME and GROUP_NAME:
        return f"http://{GROUP_NAME}-{SCHEDULER_ROLE_NAME}-0.{GROUP_NAME}-{SCHEDULER_ROLE_NAME}:{DEFAULT_PATIO_PORT}"
    return None
