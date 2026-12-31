# -*- coding: utf-8 -*-
# @Author: zibai.gj

# -*- coding: utf-8 -*-
# @Author: zibai.gj
# @Time  : 2025-03-07

import logging
import os

from patio.config import DEFAULT_PATIO_PORT

_logger = logging.getLogger(__name__)


def _motor_number(name: str, default, cast):
    """Parse a numeric ``MOTOR_*`` variable without breaking other topologies.

    ``patio.envs`` is imported for every ``TOPO_TYPE``. Raising at import time
    for a malformed Motor-only value would make an SGLang/vLLM deployment fail
    because of an unrelated typo, so only the Motor Controller path fails hard.
    """
    raw = os.getenv(name)
    if raw in (None, ""):
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        topo = (os.getenv("TOPO_TYPE") or "").strip().lower().replace("_", "-")
        if topo in ("motor-controller", "motorcontroller"):
            raise ValueError(f"{name} must be a number, got {raw!r}")
        _logger.warning("ignoring invalid %s=%r; using %r", name, raw, default)
        return default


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
MOTOR_STATE_FILE = os.getenv("MOTOR_STATE_FILE", "/tmp/patio/motor-controller-state.json")
# Endpoint-group opt-in. One endpoint is adopted by default (TP/PP/EP and
# internal-LB DP expose a single API server); these select an explicit DP group
# or derive its ports from parallel_config + device_num.
MOTOR_INSTANCE_ENDPOINTS = os.getenv("MOTOR_INSTANCE_ENDPOINTS")
MOTOR_BASE_PORT = os.getenv("MOTOR_BASE_PORT")
MOTOR_PORT_STEP = os.getenv("MOTOR_PORT_STEP")
MOTOR_ENDPOINT_NUM = os.getenv("MOTOR_ENDPOINT_NUM")
MOTOR_DERIVE_ENDPOINTS = os.getenv("MOTOR_DERIVE_ENDPOINTS")
MOTOR_HEARTBEAT_INTERVAL = _motor_number("MOTOR_HEARTBEAT_INTERVAL", 3.0, float)
MOTOR_HEARTBEAT_TIMEOUT = _motor_number("MOTOR_HEARTBEAT_TIMEOUT", 5.0, float)
MOTOR_HEALTH_PROBE_TIMEOUT = _motor_number("MOTOR_HEALTH_PROBE_TIMEOUT", 3.0, float)
MOTOR_ADOPT_RETRY_TIMES = _motor_number("MOTOR_ADOPT_RETRY_TIMES", 3, int)
MOTOR_ADOPT_RETRY_INTERVAL = _motor_number("MOTOR_ADOPT_RETRY_INTERVAL", 2.0, float)
# 503 retries back off exponentially up to this cap (master/standby switchover).
MOTOR_ADOPT_BACKOFF_MAX = _motor_number("MOTOR_ADOPT_BACKOFF_MAX", 30.0, float)
MOTOR_ASSEMBLE_RETRY_INTERVAL = _motor_number("MOTOR_ASSEMBLE_RETRY_INTERVAL", 3.0, float)
MOTOR_STATUS_PROBE_TIMEOUT = _motor_number("MOTOR_STATUS_PROBE_TIMEOUT", 2.0, float)
MOTOR_STATUS_CACHE_TTL = _motor_number("MOTOR_STATUS_CACHE_TTL", 1.0, float)
# Consecutive non-2xx probes before a previously normal endpoint is reported
# ``abnormal``; below the threshold it keeps reporting its previous healthy
# status so a single blip does not flap the instance.
MOTOR_ABNORMAL_THRESHOLD = _motor_number("MOTOR_ABNORMAL_THRESHOLD", 2, int)

# The Controller probes the agent over the same scheme it uses for management
# (upstream: mgmt_tls_config). Set both to serve /node-manager/status over TLS.
MOTOR_AGENT_TLS_CERTFILE = os.getenv("MOTOR_AGENT_TLS_CERTFILE")
MOTOR_AGENT_TLS_KEYFILE = os.getenv("MOTOR_AGENT_TLS_KEYFILE")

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
    return float(os.getenv("EVENT_CALLBACK_RETRY_INTERVAL", EVENT_CALLBACK_RETRY_INTERVAL))


def get_event_end_callback_retry_times() -> int:
    return int(os.getenv("EVENT_END_CALLBACK_RETRY_TIMES", EVENT_END_CALLBACK_RETRY_TIMES))


def get_event_end_callback_retry_interval() -> float:
    return float(os.getenv("EVENT_END_CALLBACK_RETRY_INTERVAL", EVENT_END_CALLBACK_RETRY_INTERVAL))


def get_event_end_callback_timeout() -> float:
    return float(os.getenv("EVENT_END_CALLBACK_TIMEOUT", EVENT_END_CALLBACK_TIMEOUT))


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


# FPM observation plane (read at call time, not import time, so --fpm can override env)
def get_fpm_settings() -> dict:
    return {
        "ipc_base": os.getenv("FPM_IPC_BASE"),
        "dp_ranks": os.getenv("FPM_DP_RANKS", "0"),
        "max_age_seconds": float(os.getenv("FPM_MAX_AGE_SECONDS", "15")),
        # Loopback by default: relayed frames carry per-request scheduling
        # detail, so a cross-host consumer must be opted into explicitly.
        "relay_endpoint": os.getenv("FPM_RELAY_ENDPOINT", "tcp://127.0.0.1:5559"),
        "dp_size": os.getenv("FPM_DP_SIZE"),
        "group_size": os.getenv("RBG_LWP_GROUP_SIZE"),
        "worker_index": os.getenv("RBG_LWP_WORKER_INDEX"),
    }


# Load observation plane (read at call time, same discipline as FPM)
def get_load_settings() -> dict:
    return {
        "engine_endpoint": os.getenv("INFERENCE_ENGINE_ENDPOINT", "http://localhost:30000"),
        "interval_seconds": float(os.getenv("LOAD_POLL_INTERVAL_SECONDS", "5")),
        "max_age_seconds": float(os.getenv("LOAD_MAX_AGE_SECONDS", "15")),
    }


# KV observation plane (read at call time, same discipline as FPM)
def get_kv_settings() -> dict:
    return {
        "sub_endpoint": os.getenv("KV_EVENTS_ENDPOINT", "tcp://127.0.0.1:5557"),
        # Loopback by default: the relayed stream contains prompt token ids.
        "relay_endpoint": os.getenv("KV_RELAY_ENDPOINT", "tcp://127.0.0.1:5558"),
    }


def get_topo_register_endpoint() -> str | None:
    if _topo_register_endpoint:
        return _topo_register_endpoint
    if SCHEDULER_ROLE_NAME and GROUP_NAME:
        return f"http://{GROUP_NAME}-{SCHEDULER_ROLE_NAME}-0.{GROUP_NAME}-{SCHEDULER_ROLE_NAME}:{DEFAULT_PATIO_PORT}"
    return None
