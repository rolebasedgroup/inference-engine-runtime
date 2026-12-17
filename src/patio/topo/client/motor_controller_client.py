# -*- coding: utf-8 -*-
# @Author: dunjin

"""Register a running Patio-managed engine with the MindIE Motor Controller.

Patio owns the engine process; Motor's Controller does not launch it. The
Controller therefore exposes the *adoption* path instead of the native
`register -> StartCmd` orchestration:

    POST /controller/adopt_instance   (AdoptInstanceMsg)
    POST /controller/heartbeat        (HeartbeatMsg)
    GET  /node-manager/status         (Controller -> agent callback)

Adoption means "the Controller gains RAS observability and isolation rights",
never lifecycle ownership. Patio declares exactly one agent capability,
``status``: it answers the Controller's liveness probe but never accepts
``stop`` / ``engine_restart`` / ``engine_ft`` instructions, because it does not
own the engine process.

Lifecycle implemented here:

1. Wait until every engine endpoint answers ``/health`` with 200.
2. Resolve the model name (``MOTOR_MODEL_NAME`` / instance info / ``/v1/models``).
3. Adopt this Pod's endpoints. The Controller assembles an instance by
   ``job_name`` across Pods, allocates the instance id and any omitted endpoint
   ids, and returns them.
4. While ``state=assembling``, re-send the idempotent adopt (the doc recommends
   2-5s) so a slow peer does not let the assembly time out.
5. Once ``assembled``/``active``, send a heartbeat every 3s carrying one status
   per endpoint id. A 503 means the Controller restarted or dropped the
   instance: adopt again. A 400/401/403/404/405 is terminal and stops the
   loop; a 409 first retries once without a stale persisted identity (when
   there is one to drop), then stops. Terminal failures are exposed on
   ``GET /health`` (503, with ``GET /ready`` as its readiness alias) so the
   orchestrator does not see a ready Pod that will never adopt.
6. On shutdown, stop heartbeating. The Controller marks the instance INACTIVE
   after its heartbeat timeout; there is no deregistration event on this path
   (`/controller/terminate_instance` is a recovery action, not a release).

One sidecar == one Pod of an instance. Endpoints are opt-in: a single endpoint
by default (TP/PP/EP and internal-LB DP expose one API server), or an explicit
DP group when this Pod runs one API server per DP rank. See
``get_worker_endpoints`` for the resolution order.

Endpoint ids are global across the instance, so this client keeps the ids the
Controller returned (``MOTOR_STATE_FILE`` persists them across a container
restart) and reuses them on re-adoption. Without persistence the Controller
still reuses ids by ``(ip, business_port)`` while its in-memory assembly state
survives.
"""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import requests

from patio import envs
from patio.config import DEFAULT_PATIO_PORT, EXIT_EVENT
from patio.logger import init_logger
from patio.topo import utils
from patio.topo.client.base_topo_client import GroupTopoClient
from patio.topo.status import (
    clear_fatal_error,
    clear_status_probe,
    set_fatal_error,
    set_status_probe,
)

logger = init_logger(__name__)

# The adopt route only serves already-running engines launched by a third
# party, and its external agent type currently accepts vLLM only.
MOTOR_ADOPT_ENGINE_TYPE = "vllm"

# AgentCapability values. Patio implements the status probe only: declaring
# stop/restart/FT would authorize the Controller to act on an engine whose
# lifecycle Patio does not own.
MOTOR_SUPPORTED_AGENT_CAPABILITIES = ("status",)

# Instance roles accepted by AdoptInstanceMsg (PDRole).
MOTOR_ADOPT_ROLES = ("prefill", "decode", "union", "encode")

# DispatchPlan values accepted by the Controller.
MOTOR_DISPATCH_PLANS = (
    "prefill_handoff_decode",
    "concurrent_engine_sync",
    "decode_colocation",
)

# Port assumed for a bare host without ":port" in worker_info.
DEFAULT_ENGINE_PORT = "8000"

# Motor's own port convention for DP endpoints of one instance
# (motor/config/node_manager.py: base_port=10000, port_step=2). Used only when
# a deployment hands Patio a DP size instead of an explicit endpoint list.
DEFAULT_BASE_PORT = 10000
DEFAULT_PORT_STEP = 2

# Default management port of the Motor Controller.
DEFAULT_CONTROLLER_PORT = "1026"

# Heartbeat status values (motor.common.resources.endpoint.EndpointStatus).
STATUS_NORMAL = "normal"
STATUS_ABNORMAL = "abnormal"
STATUS_INITIAL = "initial"

# Adopt responses that retrying cannot fix: invalid topology (400), missing
# credentials (401/403), and a Controller too old to serve adopt_instance
# (404/405). All of these stop adoption permanently instead of looping.
MOTOR_TERMINAL_ADOPT_STATUSES = (400, 401, 403, 404, 405)

# The exponential adopt retry backoff cap (master/standby switchover) is
# envs.MOTOR_ADOPT_BACKOFF_MAX; the consecutive non-2xx probes before a
# heartbeat reports "abnormal" for a previously normal endpoint
# (transient-blip debounce) is envs.MOTOR_ABNORMAL_THRESHOLD.

# Adoption states returned by AdoptInstanceResponse.
STATE_ASSEMBLING = "assembling"
STATE_ASSEMBLED = "assembled"
STATE_ACTIVE = "active"


# ---------------------------------------------------------------------------
# configuration helpers
# ---------------------------------------------------------------------------


def get_controller_endpoint(worker_info: dict) -> str:
    """Return the Controller management address (``host:port``).

    Priority:

    1. ``MOTOR_CONTROLLER_ENDPOINT`` / ``worker_info["controller_endpoint"]``
       for a Service, ingress or an out-of-RBG Controller.
    2. RBG headless DNS ``<group>-<controller>-0.s-<group>-<controller>:<port>``
       using ``MOTOR_CONTROLLER_ROLE_NAME`` (default ``controller``) and
       ``MOTOR_CONTROLLER_PORT`` (default 1026).
    """
    explicit = worker_info.get("controller_endpoint") or envs.MOTOR_CONTROLLER_ENDPOINT
    if explicit:
        return str(explicit).strip()

    group_name = envs.GROUP_NAME
    if group_name is None:
        raise RuntimeError(
            "cannot derive the Motor Controller endpoint: set MOTOR_CONTROLLER_ENDPOINT "
            "or RBG_GROUP_NAME"
        )
    role_name = envs.MOTOR_CONTROLLER_ROLE_NAME or "controller"
    port = envs.MOTOR_CONTROLLER_PORT or DEFAULT_CONTROLLER_PORT
    return "{}-{}-0.s-{}-{}:{}".format(group_name, role_name, group_name, role_name, port)


def get_controller_base_url(worker_info: dict) -> str:
    """Return the Controller base URL, including the management scheme.

    ``MOTOR_CONTROLLER_ENDPOINT`` may carry its own scheme for TLS; otherwise
    ``MOTOR_CONTROLLER_SCHEME`` (default ``http``) is applied.
    """
    endpoint = get_controller_endpoint(worker_info)
    if "://" in endpoint:
        return endpoint.rstrip("/")
    return "{}://{}".format(envs.MOTOR_CONTROLLER_SCHEME or "http", endpoint)


def get_controller_verify():
    """Return the ``requests`` verify argument for Controller management calls.

    Unset means normal CA verification. A path is used as the CA bundle and
    ``false`` disables verification for an isolated lab deployment.
    """
    raw = envs.MOTOR_CONTROLLER_VERIFY
    if raw is None or raw == "":
        return True
    if str(raw).strip().lower() in ("0", "false", "no", "off"):
        return False
    return str(raw).strip()


def get_role(worker_info: dict) -> str:
    """Return the instance role advertised to the Controller.

    Unlike the Coordinator's External Deployer schema, adoption accepts all four
    roles; the engine type is still restricted to vLLM for external agents.
    """
    raw = worker_info.get("type") or worker_info.get("worker_type")
    if raw is None:
        raise ValueError(
            "worker type is not set; provide 'type' or 'worker_type' in instance info"
        )
    role = str(raw).strip().lower()
    if role not in MOTOR_ADOPT_ROLES:
        raise ValueError(
            "invalid worker type {!r}; the adopt route accepts {}".format(
                raw, "/".join(MOTOR_ADOPT_ROLES)
            )
        )
    return role


def get_job_name(worker_info: dict) -> str:
    """Return the logical instance name (the Controller's assembly key).

    ``MOTOR_JOB_NAME`` may be a template using ``{group}``, ``{role}`` and
    ``{index}``; the default is ``{group}-{role}``. Replicas of the same role
    must expand to distinct names, otherwise they assemble into one instance.
    """
    raw = worker_info.get("job_name") or envs.MOTOR_JOB_NAME
    if raw is None:
        raw = "{group}-{role}"
    values = {
        "group": envs.GROUP_NAME or "",
        "role": envs.ROLE_NAME or "",
        "index": envs.ROLE_INDEX or "",
    }
    try:
        job_name = str(raw).format(**values).strip("-")
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError(
            "invalid MOTOR_JOB_NAME {!r}: only {{group}}, {{role}} and {{index}} are "
            "supported ({})".format(raw, exc)
        )
    if not job_name:
        raise ValueError(
            "job_name is empty; set MOTOR_JOB_NAME or RBG_GROUP_NAME/RBG_ROLE_NAME"
        )
    return job_name


def get_pod_ip(worker_info: dict) -> str:
    """Return the Pod IP the Controller will heartbeat against.

    The heartbeat ``ip`` must equal this value, so it is a hard requirement:
    there is no useful fallback for a Controller that has to call back.
    """
    pod_ip = worker_info.get("pod_ip") or os.getenv("POD_IP")
    if not pod_ip:
        raise RuntimeError(
            "cannot determine pod_ip: set POD_IP (downward API) or 'pod_ip' in "
            "instance info"
        )
    return str(pod_ip).strip()


def get_agent_port(worker_info: dict) -> str:
    """Return the port serving Patio's own HTTP API (agent callbacks)."""
    port = worker_info.get("agent_port") or envs.MOTOR_AGENT_PORT
    if port is None:
        port = str(DEFAULT_PATIO_PORT)
    port = str(port).strip()
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError("invalid agent_port {!r}; expected 1..65535".format(port))
    return port


def get_agent_capabilities() -> list[str]:
    """Return the Controller callbacks Patio declares.

    Only ``status`` is implemented. Rejecting anything else at startup keeps a
    typo from authorizing the Controller to stop or restart an engine that
    Patio does not own.
    """
    raw = envs.MOTOR_AGENT_CAPABILITIES
    if raw is None:
        return list(MOTOR_SUPPORTED_AGENT_CAPABILITIES)
    capabilities = [item.strip() for item in str(raw).split(",") if item.strip()]
    unsupported = [
        item for item in capabilities if item not in MOTOR_SUPPORTED_AGENT_CAPABILITIES
    ]
    if unsupported:
        raise ValueError(
            "unsupported MOTOR_AGENT_CAPABILITIES {}; Patio only implements {}".format(
                unsupported, list(MOTOR_SUPPORTED_AGENT_CAPABILITIES)
            )
        )
    return capabilities or list(MOTOR_SUPPORTED_AGENT_CAPABILITIES)


def get_dispatch_capabilities() -> list[str]:
    """Return the P/D dispatch plans advertised for this instance."""
    raw = envs.MOTOR_DISPATCH_CAPABILITIES
    if raw is None:
        return []
    plans = [item.strip() for item in str(raw).split(",") if item.strip()]
    invalid = [item for item in plans if item not in MOTOR_DISPATCH_PLANS]
    if invalid:
        raise ValueError(
            "invalid MOTOR_DISPATCH_CAPABILITIES {}; expected values from {}".format(
                invalid, list(MOTOR_DISPATCH_PLANS)
            )
        )
    return plans


def get_engine_type() -> str:
    """Return the engine family advertised to the Controller."""
    engine_type = (envs.MOTOR_ENGINE_TYPE or MOTOR_ADOPT_ENGINE_TYPE).strip().lower()
    if engine_type != MOTOR_ADOPT_ENGINE_TYPE:
        raise ValueError(
            "invalid MOTOR_ENGINE_TYPE {!r}; the adopt route supports engine_type={!r} "
            "for external agents".format(engine_type, MOTOR_ADOPT_ENGINE_TYPE)
        )
    return engine_type


def get_parallel_config(worker_info: dict, endpoint_count: int) -> dict:
    """Build the ``parallel_config`` object sent with the adopt request.

    ``dp_size`` defaults to the number of endpoints this Pod reports: one
    endpoint per DP rank is exactly the external-LB shape adoption needs, and a
    single endpoint means ``dp_size=1``. Because the Controller bounds the
    whole instance by this value, a DP group spanning several Pods must set
    ``dp_size`` to the total group size explicitly. ``world_size`` /
    ``local_world_size`` are derived by the Controller from ``dp*tp*pp*pcp``;
    ``local_world_size`` is only sent when it can be computed from
    ``device_num``, so Motor can build a correct device -> rank mapping for
    hardware fault attribution.
    """
    config = dict(_raw_parallel_config(worker_info) or {})
    known = {"dp_size", "pcp_size", "tp_size", "pp_size", "ep_size", "dp_master_port"}
    unknown = sorted(set(config) - known)
    if unknown:
        # A typo such as dp_sise would otherwise be dropped silently and the
        # Controller would derive a different topology than the deployment.
        raise ValueError(
            "unsupported parallel_config keys {}; expected keys from {}".format(
                unknown, sorted(known)
            )
        )

    dp_size = config.get("dp_size", endpoint_count)
    dp_size = _as_int("parallel_config.dp_size", dp_size)
    if dp_size < 1:
        raise ValueError("parallel_config.dp_size must be >= 1, got {}".format(dp_size))

    result = {"dp_size": dp_size}
    for key in ("pcp_size", "tp_size", "pp_size", "ep_size"):
        if config.get(key) is not None:
            value = _as_int("parallel_config.{}".format(key), config[key])
            if value < 1:
                raise ValueError("parallel_config.{} must be >= 1".format(key))
            result[key] = value
    if config.get("dp_master_port") is not None:
        port = _as_int("parallel_config.dp_master_port", config["dp_master_port"])
        if not 1 <= port <= 65535:
            raise ValueError("parallel_config.dp_master_port must be within 1..65535")
        result["dp_master_port"] = port

    local_world_size = (
        result.get("pcp_size", 1) * result.get("tp_size", 1) * result.get("pp_size", 1)
    )
    device_num = get_device_num(worker_info)
    if device_num:
        if device_num % endpoint_count != 0:
            raise ValueError(
                "device_num {} is not divisible by {} endpoints".format(
                    device_num, endpoint_count
                )
            )
        derived = device_num // endpoint_count
        if derived != local_world_size:
            raise ValueError(
                "device_num {} / {} endpoints = {} devices per endpoint, but "
                "parallel_config implies local_world_size={}; set parallel_config.tp/pp/pcp "
                "accordingly or omit device_num. Note device_num must stay stable "
                "across re-adopts: changing it changes parallel_config "
                "(world_size/local_world_size), which the Controller rejects "
                "with 409 topology_mismatch".format(
                    device_num, endpoint_count, derived, local_world_size
                )
            )
        result["world_size"] = dp_size * local_world_size
        result["local_world_size"] = local_world_size
    return result


def _raw_parallel_config(worker_info: dict) -> Optional[dict]:
    """Return the unvalidated parallel_config from worker_info or the env.

    Both ``get_parallel_config`` and the derive-endpoints branch read through
    here so ``MOTOR_PARALLEL_CONFIG`` works in either place (an env-only
    deployment must not need a matching ``data`` field).
    """
    raw = worker_info.get("parallel_config")
    if raw is None and envs.MOTOR_PARALLEL_CONFIG:
        try:
            raw = json.loads(envs.MOTOR_PARALLEL_CONFIG)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "MOTOR_PARALLEL_CONFIG is not valid JSON: {}".format(exc)
            )
    if raw is not None and not isinstance(raw, dict):
        raise ValueError("parallel_config must be an object, got {!r}".format(raw))
    return raw


def get_device_num(worker_info: dict) -> int:
    """Return the number of NPUs visible to this Pod, or 0 when unknown."""
    raw = worker_info.get("device_num")
    if raw is None:
        raw = envs.MOTOR_DEVICE_NUM
    if raw is None or raw == "":
        return 0
    device_num = _as_int("device_num", raw)
    if device_num < 0:
        raise ValueError("device_num must be >= 0, got {}".format(device_num))
    return device_num


def get_pcp_topology(worker_info: dict) -> tuple[int, int]:
    """Return ``(nnodes, node_rank)`` for a cross-node PCP group.

    Defaults are ``(1, 0)``: DP multi-Pod instances keep ``nnodes=1`` and each
    Pod reports its own endpoints. For a PCP group, ``nnodes`` is the number of
    nodes per group and ``node_rank`` the node's rank inside it; nodes with
    ``node_rank != 0`` are adopted as headless (not routable).
    """
    raw_nnodes = worker_info.get("nnodes")
    if raw_nnodes is None:
        raw_nnodes = envs.MOTOR_NNODES
    nnodes = 1 if raw_nnodes in (None, "") else _as_int("nnodes", raw_nnodes)
    if nnodes < 1:
        raise ValueError("nnodes must be >= 1, got {}".format(nnodes))

    raw_rank = worker_info.get("node_rank")
    if raw_rank is None:
        raw_rank = envs.MOTOR_NODE_RANK
    node_rank = 0 if raw_rank in (None, "") else _as_int("node_rank", raw_rank)
    if node_rank < 0:
        raise ValueError("node_rank must be >= 0, got {}".format(node_rank))
    if nnodes > 1 and node_rank >= nnodes:
        raise ValueError(
            "node_rank {} must be less than nnodes {}".format(node_rank, nnodes)
        )
    return nnodes, node_rank


def get_enable_multi_endpoints(worker_info: dict) -> bool:
    """Return the Controller's ``enable_multi_endpoints`` flag (default true)."""
    raw = worker_info.get("enable_multi_endpoints")
    if raw is None:
        raw = envs.MOTOR_ENABLE_MULTI_ENDPOINTS
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def get_endpoint_ids(worker_info: dict) -> Optional[list[int]]:
    """Return explicit global endpoint ids, when the deployment supplies them.

    Ids must be unique across the whole instance. They are required only for
    ``enable_multi_endpoints=false`` or engine FT; otherwise the Controller
    allocates them and Patio persists the result.
    """
    raw = worker_info.get("endpoint_ids")
    if raw is None and envs.MOTOR_ENDPOINT_IDS:
        raw = envs.MOTOR_ENDPOINT_IDS
    if raw in (None, ""):
        return None
    if isinstance(raw, str):
        items = [item.strip() for item in raw.split(",") if item.strip()]
    else:
        items = list(raw)
    ids = [_as_int("endpoint id", item) for item in items]
    if any(value < 0 for value in ids):
        raise ValueError("endpoint ids must be >= 0, got {}".format(ids))
    if len(ids) != len(set(ids)):
        raise ValueError("endpoint ids must be unique, got {}".format(ids))
    return ids


def get_instance_id(worker_info: dict) -> Optional[int]:
    """Return an explicit instance id, when the deployment pins one."""
    raw = worker_info.get("instance_id")
    if raw is None and envs.MOTOR_INSTANCE_ID:
        raw = envs.MOTOR_INSTANCE_ID
    if raw in (None, ""):
        return None
    instance_id = _as_int("instance_id", raw)
    if instance_id < 1:
        raise ValueError("instance_id must be >= 1, got {}".format(instance_id))
    return instance_id


# ---------------------------------------------------------------------------
# address helpers
# ---------------------------------------------------------------------------


def split_address(address: str) -> tuple[str, str]:
    """Split ``host:port`` into ``(host, port)``.

    Handles a bare host (port defaults to 8000), IPv4/DNS ``host:port`` and
    bracketed IPv6. A bare unbracketed IPv6 literal is returned as host-only,
    because ``rpartition`` would read its last hextet as the port.
    """
    address = address.strip()
    if address.startswith("["):
        host, sep, remainder = address[1:].partition("]")
        if not sep:
            return address, DEFAULT_ENGINE_PORT
        port = remainder[1:] if remainder.startswith(":") else ""
        return host, port if port.isdigit() else DEFAULT_ENGINE_PORT
    host, sep, port = address.rpartition(":")
    if not sep or not host or not port.isdigit() or ":" in host:
        return address, DEFAULT_ENGINE_PORT
    return host, port


def format_address(host: str, port: str) -> str:
    """Render ``host:port``, bracketing IPv6 literals."""
    return "[{}]:{}".format(host, port) if ":" in host else "{}:{}".format(host, port)


def normalize_endpoint(item) -> str:
    """Normalize one endpoint entry to ``host:port``.

    Accepts ``"host:port"`` strings and mappings carrying ``address`` /
    ``instance``, or ``ip``/``host`` plus ``port``/``business_port``.
    """
    if isinstance(item, dict):
        address = item.get("address") or item.get("instance")
        if address:
            return str(address).strip()
        host = item.get("ip") or item.get("host")
        port = item.get("port") or item.get("business_port") or DEFAULT_ENGINE_PORT
        if not host:
            raise ValueError(
                "endpoint entry {!r} carries neither 'address' nor 'ip'/'host'".format(
                    item
                )
            )
        return format_address(str(host), str(port))
    address = str(item).strip()
    if not address:
        raise ValueError("empty endpoint address in the instance endpoint group")
    return address


def sort_endpoints(addresses) -> list[str]:
    """Return the group in canonical order, rejecting duplicates.

    Sorting by ``(host, int(port))`` keeps re-adoption stable: the Controller
    matches endpoints by address and reuses their ids, and a duplicate address
    is rejected by Motor anyway.
    """
    ordered: list[tuple[tuple[str, int], str]] = []
    seen: set[tuple[str, int]] = set()
    for address in addresses:
        host, port = split_address(normalize_endpoint(address))
        port_num = _as_int("endpoint port", port)
        if not 1 <= port_num <= 65535:
            raise ValueError(
                "endpoint port {} out of range 1..65535 in {!r}".format(
                    port_num, address
                )
            )
        key = (host, port_num)
        if key in seen:
            raise ValueError(
                "duplicate endpoint address {}:{} in the instance endpoint group".format(
                    host, port_num
                )
            )
        seen.add(key)
        ordered.append((key, format_address(host, str(port_num))))
    ordered.sort(key=lambda item: item[0])
    return [address for _, address in ordered]


def get_worker_address(worker_info: dict, pod_ip: Optional[str] = None) -> str:
    """Return this Pod's routable engine address (``host:port``)."""
    if worker_info.get("instance"):
        address = str(worker_info["instance"]).strip()
        for scheme in ("http://", "https://"):
            if address.startswith(scheme):
                return address[len(scheme):].rstrip("/")
        return address

    port = str(worker_info.get("port", DEFAULT_ENGINE_PORT))
    pod_ip = pod_ip or os.getenv("POD_IP")
    if pod_ip:
        return format_address(pod_ip, port)

    group_name = envs.GROUP_NAME
    role_name = envs.ROLE_NAME
    role_index = envs.ROLE_INDEX
    if group_name and role_name and role_index:
        return "{}-{}-{}.s-{}-{}:{}".format(
            group_name, role_name, role_index, group_name, role_name, port
        )

    raise RuntimeError(
        "cannot determine worker address: set 'instance' field, POD_IP, or RBG env vars"
    )


def derive_endpoint_ports(
    dp_size: int,
    local_world_size: int,
    device_num: int,
    base_port: int = DEFAULT_BASE_PORT,
    port_step: int = DEFAULT_PORT_STEP,
) -> list[str]:
    """Derive DP endpoint ports the way Motor's NodeManager does.

    Mirrors ``_generate_endpoint_ports``::

        endpoint_num = min(dp_size, device_num // local_world_size)
        ports = [base_port + i * port_step for i in range(endpoint_num)]
    """
    if dp_size < 1:
        raise ValueError("dp_size must be >= 1, got {}".format(dp_size))
    if local_world_size < 1:
        raise ValueError(
            "local_world_size must be >= 1, got {}".format(local_world_size)
        )
    if device_num < local_world_size:
        raise ValueError(
            "device_num {} is smaller than one DP rank's local_world_size {}".format(
                device_num, local_world_size
            )
        )
    endpoint_num = min(dp_size, device_num // local_world_size)
    return [str(base_port + index * port_step) for index in range(endpoint_num)]


def get_worker_endpoints(worker_info: dict, pod_ip: Optional[str] = None) -> list[str]:
    """Return the endpoints this Pod reports to the Controller.

    Default: exactly one endpoint resolved from ``instance`` / ``POD_IP`` /
    RBG headless DNS. A DP group is opt-in, first match wins:

    1. ``worker_info["endpoints"]`` — explicit group.
    2. ``MOTOR_INSTANCE_ENDPOINTS`` — comma-separated group.
    3. ``worker_info["ports"]`` — explicit ports on this Pod's host.
    4. ``worker_info["endpoint_num"]`` / ``MOTOR_ENDPOINT_NUM`` — count, ports
       emitted as ``base_port + i*port_step``.
    5. ``MOTOR_DERIVE_ENDPOINTS`` / ``worker_info["derive_endpoints"]`` — derive
       from ``parallel_config`` + ``device_num`` with Motor's convention.

    A configuration that is present but empty or out of range is an error: a
    silent fallback would adopt a subset of the instance's endpoints and leave
    the missing DP ranks unreachable.
    """
    explicit = worker_info.get("endpoints")
    if explicit is None and envs.MOTOR_INSTANCE_ENDPOINTS:
        explicit = [
            entry.strip()
            for entry in envs.MOTOR_INSTANCE_ENDPOINTS.split(",")
            if entry.strip()
        ]
    if explicit is not None:
        if not isinstance(explicit, (list, tuple)) or not explicit:
            raise ValueError(
                "worker_info['endpoints'] must be a non-empty list of host:port entries"
            )
        return sort_endpoints(list(explicit))

    host, _ = split_address(get_worker_address(worker_info, pod_ip))

    base_port = worker_info.get("base_port")
    if base_port is None:
        base_port = envs.MOTOR_BASE_PORT
    base_port = (
        DEFAULT_BASE_PORT
        if base_port in (None, "")
        else _as_int("base_port", base_port)
    )
    port_step = worker_info.get("port_step")
    if port_step is None:
        port_step = envs.MOTOR_PORT_STEP
    port_step = (
        DEFAULT_PORT_STEP
        if port_step in (None, "")
        else _as_int("port_step", port_step)
    )
    if port_step < 1:
        raise ValueError("port_step must be >= 1, got {}".format(port_step))

    ports = worker_info.get("ports")
    if ports is not None:
        if not isinstance(ports, (list, tuple)) or not ports:
            raise ValueError(
                "worker_info['ports'] must be a non-empty list of ports, got {!r}".format(
                    ports
                )
            )
        return sort_endpoints(
            [format_address(host, str(_as_int("port", port))) for port in ports]
        )

    endpoint_num = worker_info.get("endpoint_num")
    if endpoint_num is None:
        endpoint_num = envs.MOTOR_ENDPOINT_NUM
    if endpoint_num not in (None, ""):
        endpoint_num = _as_int("endpoint_num", endpoint_num)
        if endpoint_num < 1:
            raise ValueError("endpoint_num must be >= 1, got {}".format(endpoint_num))
        return sort_endpoints(
            [
                format_address(host, str(base_port + index * port_step))
                for index in range(endpoint_num)
            ]
        )

    if _derive_endpoints_enabled(worker_info):
        # Read the same sources as get_parallel_config()/get_device_num():
        # MOTOR_PARALLEL_CONFIG and MOTOR_DEVICE_NUM must work on their own,
        # without matching fields inside --instance-info.
        parallel_config = _raw_parallel_config(worker_info) or {}
        dp_size = parallel_config.get("dp_size", worker_info.get("data_parallel_size"))
        device_num = get_device_num(worker_info) or worker_info.get("npu_num")
        if dp_size is None or not device_num:
            raise ValueError(
                "derive_endpoints requires parallel_config.dp_size (or "
                "data_parallel_size / MOTOR_PARALLEL_CONFIG) and device_num "
                "(or npu_num / MOTOR_DEVICE_NUM)"
            )
        local_world_size = parallel_config.get("local_world_size")
        if local_world_size is None:
            local_world_size = (
                _as_int("tp_size", parallel_config.get("tp_size", 1))
                * _as_int("pp_size", parallel_config.get("pp_size", 1))
                * _as_int("pcp_size", parallel_config.get("pcp_size", 1))
            )
        ports = derive_endpoint_ports(
            _as_int("dp_size", dp_size),
            _as_int("local_world_size", local_world_size),
            _as_int("device_num", device_num),
            base_port,
            port_step,
        )
        return sort_endpoints([format_address(host, port) for port in ports])

    return sort_endpoints([get_worker_address(worker_info, pod_ip)])


def _as_int(name: str, value) -> int:
    """Parse a configuration value as an int with an actionable error."""
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError("{} must be an integer, got {!r}".format(name, value))


def _derive_endpoints_enabled(worker_info: dict) -> bool:
    """Whether the deployment explicitly asked for parallel_config derivation."""
    raw = worker_info.get("derive_endpoints")
    if raw is None:
        raw = envs.MOTOR_DERIVE_ENDPOINTS
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------

# Numeric MOTOR_* variables and their casts, mirroring envs._motor_number.
_NUMERIC_MOTOR_ENV = (
    ("MOTOR_HEARTBEAT_INTERVAL", float),
    ("MOTOR_HEARTBEAT_TIMEOUT", float),
    ("MOTOR_HEALTH_PROBE_TIMEOUT", float),
    ("MOTOR_ADOPT_RETRY_TIMES", int),
    ("MOTOR_ADOPT_RETRY_INTERVAL", float),
    ("MOTOR_ADOPT_BACKOFF_MAX", float),
    ("MOTOR_ASSEMBLE_RETRY_INTERVAL", float),
    ("MOTOR_STATUS_PROBE_TIMEOUT", float),
    ("MOTOR_STATUS_CACHE_TTL", float),
    ("MOTOR_ABNORMAL_THRESHOLD", int),
)


def _validate_numeric_motor_env() -> None:
    """Fail Motor client construction on a malformed numeric MOTOR_* value.

    Import-time parsing (envs._motor_number) stays lenient for other topo
    types; on the Motor path a typo is a startup error naming the variable,
    never a silent default.
    """
    for name, cast in _NUMERIC_MOTOR_ENV:
        raw = os.getenv(name)
        if raw in (None, ""):
            continue
        try:
            cast(raw)
        except (TypeError, ValueError):
            raise ValueError(
                "{} must be a number, got {!r}".format(name, raw)
            ) from None



class MotorControllerTopoClient(GroupTopoClient):
    """Adopt this Pod's engine with the MindIE Motor Controller (RAS only).

    The Controller never launches the engine. Patio reports an already-running
    instance, heartbeats its endpoint status, and answers the Controller's
    liveness probe. It does not accept lifecycle instructions.
    """

    def __init__(self, worker_info: dict):
        # Malformed numeric MOTOR_* values fail construction (startup),
        # instead of crashing import for every topo type or surfacing
        # mid-heartbeat. envs._motor_number only fails hard at import when
        # TOPO_TYPE already names the Motor path; when the Motor path is
        # selected via --instance-info instead, a typo would silently fall
        # back to the default, so re-check the raw values here.
        _validate_numeric_motor_env()
        self.worker_info = worker_info
        self.controller_endpoint = get_controller_endpoint(worker_info)
        self.controller_base_url = get_controller_base_url(worker_info)
        self.controller_verify = get_controller_verify()
        self.job_name = get_job_name(worker_info)
        self.role = get_role(worker_info)
        self.engine_type = get_engine_type()
        self.pod_ip = get_pod_ip(worker_info)
        self.agent_port = get_agent_port(worker_info)
        self.agent_capabilities = get_agent_capabilities()
        self.dispatch_capabilities = get_dispatch_capabilities()

        self.endpoints = get_worker_endpoints(worker_info, self.pod_ip)
        self.parallel_config = get_parallel_config(worker_info, len(self.endpoints))
        self.nnodes, self.node_rank = get_pcp_topology(worker_info)
        self.enable_multi_endpoints = get_enable_multi_endpoints(worker_info)
        self.device_num = get_device_num(worker_info)

        explicit_ids = get_endpoint_ids(worker_info)
        ids = explicit_ids
        if ids is not None and len(ids) != len(self.endpoints):
            raise ValueError(
                "endpoint_ids has {} entries but {} endpoints were resolved".format(
                    len(ids), len(self.endpoints)
                )
            )
        if not self.enable_multi_endpoints:
            if len(self.endpoints) != 1:
                raise ValueError(
                    "enable_multi_endpoints=false requires exactly one endpoint, got {}".format(
                        len(self.endpoints)
                    )
                )
            if ids is None:
                ids = [0]
            if ids != [0]:
                raise ValueError(
                    "enable_multi_endpoints=false requires endpoint id 0, got {}".format(ids)
                )
            if self.device_num <= 0:
                raise ValueError(
                    "device_num is required when enable_multi_endpoints=false"
                )
        self.endpoint_ids: Optional[list[int]] = ids
        # Ids the operator pinned explicitly. _clear_identity() re-applies
        # them after dropping a stale Controller-assigned identity:
        # silently dropping a pin would change the advertised topology.
        self._pinned_endpoint_ids: Optional[list[int]] = (
            list(explicit_ids) if explicit_ids is not None else None
        )

        self.instance_id = get_instance_id(worker_info)
        self._model_name = envs.MOTOR_MODEL_NAME

        self._state_path = envs.MOTOR_STATE_FILE
        self._adopted = False
        self._state: Optional[str] = None
        self._fatal_error: Optional[str] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._status_cache: Optional[tuple[float, bool, bool]] = None
        self._heartbeat_abnormal_streak: dict[str, int] = {}
        self._last_heartbeat_status: dict[str, str] = {}

        self._load_state()
        self._warn_on_ephemeral_state_file()
        if self.enable_multi_endpoints and self.endpoint_ids is None:
            # Without explicit or persisted ids the Controller allocates them,
            # and a replacement Pod (new pod_ip, no state file) cannot report
            # overlapping ids, so the Controller keeps the old Pod's record
            # instead of cleaning it up via _stale_adopted_pod_ips.
            logger.warning(
                "no explicit endpoint ids (MOTOR_ENDPOINT_IDS unset): if this "
                "Pod is replaced, the new Pod cannot report overlapping "
                "endpoint ids and the Controller will keep the old Pod's "
                "record; set MOTOR_ENDPOINT_IDS per Pod (or keep the state "
                "file on a PVC) to enable cleanup"
            )
        # Bound methods are created on every attribute access, so keep the exact
        # callable that gets installed; clear() compares identity to avoid
        # clearing a probe installed by a newer client instance.
        self._status_probe = self.status_probe
        clear_fatal_error()
        set_status_probe(self._status_probe)

        logger.info(
            "MotorControllerTopoClient: role=%s job=%s pod=%s endpoints=%s "
            "controller=%s instance_id=%s",
            self.role,
            self.job_name,
            self.pod_ip,
            self.endpoints,
            self.controller_endpoint,
            self.instance_id,
        )

    # ------------------------------------------------------------------
    # GroupTopoClient interface
    # ------------------------------------------------------------------

    def wait_engine_ready(self, worker_info: dict) -> bool:
        """Poll every registered endpoint's ``/health`` until all return 200."""
        def _check():
            if EXIT_EVENT.is_set():
                raise RuntimeError("shutdown in progress")
            states = self._probe_endpoints(envs.TOPO_HEALTH_CHECK_TIMEOUT)
            unhealthy = {
                address: state
                for address, state in states.items()
                if state != STATUS_NORMAL
            }
            if unhealthy:
                raise RuntimeError(
                    "health check failed for {}".format(
                        ", ".join(
                            "{}: {}".format(address, state)
                            for address, state in sorted(unhealthy.items())
                        )
                    )
                )
            logger.info("Health check OK, inference engine is now ready.")

        try:
            utils.retry(_check, retry_times=60, interval=3)
            return True
        except Exception as exc:
            logger.error("failed to wait for engine ready: %s", exc)
            return False

    def register(self, url: str, worker_info: dict,
                 file_path: Optional[str] = None) -> bool:
        """Adopt this Pod, or heartbeat when already adopted.

        Idempotent by design: the app heartbeat thread calls this periodically,
        so it doubles as recovery after a Controller restart (a 503 heartbeat
        clears the local adoption state and re-adopts).
        """
        if EXIT_EVENT.is_set():
            logger.debug("shutdown in progress, not registering instance")
            return False
        if self._fatal_error is not None:
            logger.debug("adoption is blocked by a fatal error: %s", self._fatal_error)
            return False

        if self._thread is not None and self._thread.is_alive():
            # The worker started by the first register() owns adoption and
            # heartbeats. The app-level heartbeat thread keeps calling
            # register(); letting it send too would double every request and
            # race the re-adoption path.
            return True

        if not self._adopted:
            return self._adopt_once()

        result = self._heartbeat_once()
        if result in ("re_register", "mismatch"):
            logger.warning(
                "Controller no longer accepts the heartbeat (%s); adopting again", result
            )
            self._adopted = False
            return self._adopt_once()
        return result == "ok"

    def unregister(self):
        """Stop heartbeating; the Controller marks the instance INACTIVE.

        The adopt protocol has no release event. ``/controller/terminate_instance``
        is a recovery action, not a deregistration call, so Patio must not send
        it: the engine itself is managed by the orchestrator, not by Patio.
        """
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        clear_status_probe(self._status_probe)
        self._adopted = False
        logger.info(
            "stopped heartbeats for instance %s; the Controller will mark it "
            "INACTIVE after its heartbeat timeout",
            self.instance_id,
        )
        return True

    # ------------------------------------------------------------------
    # agent callback
    # ------------------------------------------------------------------

    def status_probe(self, relaxed: bool) -> bool:
        """Answer ``GET /node-manager/status`` (cached for a short TTL).

        Strict mode requires every endpoint to answer 200. Relaxed mode treats
        an unreachable endpoint as still starting and only reports False when an
        endpoint answered with a non-200 status.
        """
        if self._fatal_error is not None:
            return False
        now = time.monotonic()
        cached = self._status_cache
        ttl = envs.MOTOR_STATUS_CACHE_TTL
        if cached is not None and now - cached[0] < ttl:
            return cached[1] if relaxed else cached[2]

        states = self._probe_endpoints(
            envs.MOTOR_STATUS_PROBE_TIMEOUT
        )
        strict = all(state == STATUS_NORMAL for state in states.values())
        # Relaxed: no endpoint is abnormal. A still-starting endpoint (initial)
        # counts as recovering, matching the Controller's own probe contract.
        relaxed_result = all(state != STATUS_ABNORMAL for state in states.values())
        self._status_cache = (now, relaxed_result, strict)
        return relaxed_result if relaxed else strict

    # ------------------------------------------------------------------
    # adoption
    # ------------------------------------------------------------------

    def _adopt_once(self) -> bool:
        if EXIT_EVENT.is_set() or self._fatal_error is not None:
            return False

        states = self._probe_endpoints(envs.TOPO_HEALTH_CHECK_TIMEOUT)
        if any(state != STATUS_NORMAL for state in states.values()):
            logger.warning(
                "engine is not ready at %s, skipping adoption",
                ", ".join(
                    "{}: {}".format(address, state)
                    for address, state in sorted(states.items())
                ),
            )
            return False

        model_name = self._resolve_model_name()
        if model_name is None:
            logger.error(
                "cannot adopt instance %s: model_name is unknown; set MOTOR_MODEL_NAME "
                "or expose exactly one model on /v1/models",
                self.job_name,
            )
            return False

        body = self._build_adopt_body(model_name)
        result, payload = self._post_adopt(body)
        if result == "conflict":
            if not self._has_droppable_identity():
                # Nothing stale to drop (typical first adopt): the conflict
                # is a real topology/identity clash. Upstream requires
                # stopping and reporting to the orchestrator, not retrying
                # the same adopt from the app heartbeat loop forever.
                self._fail_fatally(
                    "adopt conflicted (409) with no persisted identity to "
                    "drop; the Controller holds a different topology or "
                    "registration for job_name={} pod_ip={} agent_port={}; "
                    "stopping instead of retrying".format(
                        self.job_name, self.pod_ip, self.agent_port
                    )
                )
                return False
            # The persisted identity is stale: the Controller was reinstalled
            # and reassigned the id, or this Pod replaced another one. Retry
            # once without the Controller-assigned identity (mandatory and
            # operator-pinned endpoint ids are re-applied by
            # _clear_identity); a real topology conflict fails again.
            logger.warning(
                "adopt conflicted with the persisted identity (instance_id=%s, "
                "endpoint_ids=%s); retrying without it",
                self.instance_id,
                self.endpoint_ids,
            )
            self._clear_identity()
            result, payload = self._post_adopt(self._build_adopt_body(model_name))
            if result == "conflict":
                self._fail_fatally(
                    "adopt still conflicts after dropping the persisted identity; "
                    "the Controller holds a different topology for job_name={}".format(
                        self.job_name
                    )
                )
                return False
        if result == "fatal":
            return False
        if result != "ok":
            return False

        self._apply_adopt_response(payload)
        if self._fatal_error is not None:
            return False
        self._ensure_worker()
        return True

    def _build_adopt_body(self, model_name: str) -> dict:
        endpoints = []
        for index, address in enumerate(self.endpoints):
            host, port = split_address(address)
            spec = {"business_port": port}
            if host != self.pod_ip:
                # hostNetwork / multi-NIC / proxy deployments need an explicit
                # business IP; the Controller otherwise defaults to pod_ip.
                spec["ip"] = host
            if self.endpoint_ids is not None:
                spec["id"] = self.endpoint_ids[index]
            endpoints.append(spec)

        body = {
            "job_name": self.job_name,
            "model_name": model_name,
            "engine_type": self.engine_type,
            "role": self.role,
            "parallel_config": self.parallel_config,
            "nnodes": self.nnodes,
            "node_rank": self.node_rank,
            "enable_multi_endpoints": self.enable_multi_endpoints,
            "pod_ip": self.pod_ip,
            "agent_port": self.agent_port,
            "agent_type": "external",
            "agent_capabilities": self.agent_capabilities,
            "endpoints": endpoints,
        }
        if self.instance_id is not None:
            body["instance_id"] = self.instance_id
        if self.device_num:
            body["device_num"] = self.device_num
        if self.dispatch_capabilities:
            body["dispatch_capabilities"] = self.dispatch_capabilities
        return body

    def _post_adopt(self, body: dict) -> tuple[str, Optional[dict]]:
        retry_times = envs.MOTOR_ADOPT_RETRY_TIMES
        interval = envs.MOTOR_ADOPT_RETRY_INTERVAL
        url = "{}/controller/adopt_instance".format(self.controller_base_url)
        last_error: Optional[str] = None

        for attempt in range(max(1, retry_times)):
            if EXIT_EVENT.is_set():
                return "retry", None
            try:
                with self._lock:
                    resp = requests.post(
                        url,
                        json=body,
                        headers={"Content-Type": "application/json"},
                        timeout=(
                            envs.TOPO_CONNECT_TIMEOUT,
                            envs.TOPO_REGISTER_TIMEOUT,
                        ),
                        verify=self.controller_verify,
                    )
            except requests.RequestException as exc:
                last_error = str(exc)
                logger.warning(
                    "adopt attempt %d/%d failed: %s", attempt + 1, retry_times, exc
                )
                if attempt + 1 < retry_times:
                    time.sleep(self._adopt_retry_delay(interval, attempt))
                continue

            if 200 <= resp.status_code < 300:
                try:
                    payload = resp.json()
                except ValueError:
                    self._fail_fatally(
                        "adopt returned non-JSON body: {}".format(resp.text[:200])
                    )
                    return "fatal", None
                return "ok", payload

            if resp.status_code in MOTOR_TERMINAL_ADOPT_STATUSES:
                # Invalid configuration, missing credentials, or a Controller
                # without adopt_instance (404/405): a retry cannot succeed
                # and only delays the operator's fix.
                self._fail_fatally(
                    "adopt rejected: status={} body={}".format(
                        resp.status_code, resp.text[:500]
                    )
                )
                return "fatal", None

            if resp.status_code == 409:
                # Identity or topology conflict. The caller may still be able
                # to recover by dropping a stale persisted identity; a second
                # conflict is final.
                logger.warning("adopt conflicted: %s", resp.text[:500])
                return "conflict", None

            last_error = "status={} body={}".format(
                resp.status_code, resp.text[:200]
            )
            logger.warning(
                "adopt attempt %d/%d failed: %s", attempt + 1, retry_times, last_error
            )
            if attempt + 1 < retry_times:
                time.sleep(self._adopt_retry_delay(interval, attempt))

        logger.error("failed to adopt instance %s: %s", self.job_name, last_error)
        return "retry", None

    @staticmethod
    def _adopt_retry_delay(interval: float, attempt: int) -> float:
        """Exponential backoff between adopt attempts.

        A 503 during Controller master/standby switchover must back off
        exponentially (upstream error-code table) instead of hammering the
        new master at a fixed interval; the cap keeps recovery bounded.
        """
        return min(
            interval * (2 ** attempt),
            max(interval, envs.MOTOR_ADOPT_BACKOFF_MAX),
        )

    def _mandatory_endpoint_ids(self) -> Optional[list[int]]:
        """Endpoint ids that must be sent on every adopt, conflict or not."""
        if not self.enable_multi_endpoints:
            return [0]
        if self._pinned_endpoint_ids is not None:
            return list(self._pinned_endpoint_ids)
        return None

    def _has_droppable_identity(self) -> bool:
        """Whether a 409 gets one retry without the assigned identity.

        Any identity at all (assigned instance id, assigned/pinned/mandatory
        endpoint ids) earns the single retry, with mandatory and pinned ids
        re-applied so the retry stays well-formed. With no identity at all
        there is nothing to drop and the conflict is terminal.
        """
        return self.instance_id is not None or self.endpoint_ids is not None

    def _apply_adopt_response(self, payload: dict) -> None:
        instance_id = payload.get("instance_id")
        if not isinstance(instance_id, int) or instance_id < 1:
            self._fail_fatally(
                "adopt response carries no usable instance_id: {!r}".format(payload)
            )
            return

        returned = payload.get("endpoints") or []
        ids_by_address = {}
        for item in returned:
            if not isinstance(item, dict):
                continue
            address = format_address(
                str(item.get("ip", self.pod_ip)), str(item.get("business_port", ""))
            )
            if isinstance(item.get("id"), int):
                ids_by_address[address] = item["id"]

        self.instance_id = instance_id
        if len(ids_by_address) == len(self.endpoints) and all(
            address in ids_by_address for address in self.endpoints
        ):
            self.endpoint_ids = [ids_by_address[address] for address in self.endpoints]
        elif (
            len(returned) == len(self.endpoints)
            and all(isinstance(item, dict) and isinstance(item.get("id"), int) for item in returned)
        ):
            # The address did not round-trip (for example a proxy rewrote the
            # business IP). The response follows request order, so fall back to
            # positional mapping; heartbeat keys must still match the ids the
            # Controller holds.
            self.endpoint_ids = [item["id"] for item in returned]
            logger.warning(
                "matched endpoint ids by position, not address: request=%s response=%s",
                self.endpoints,
                returned,
            )
        else:
            self._fail_fatally(
                "adopt response endpoints do not match the request: request={} "
                "response={!r}".format(self.endpoints, returned)
            )
            return

        self._state = payload.get("state")
        self._adopted = True
        clear_fatal_error()
        # Adoption required every endpoint normal, so that is the baseline
        # the abnormal debounce measures from.
        for address in self.endpoints:
            self._last_heartbeat_status[address] = STATUS_NORMAL
            self._heartbeat_abnormal_streak[address] = 0
        self._persist_state()
        logger.info(
            "adopted instance %s (id=%s) state=%s endpoints=%s already_managed=%s",
            self.job_name,
            self.instance_id,
            self._state,
            self.endpoint_ids,
            payload.get("already_managed"),
        )

    # ------------------------------------------------------------------
    # heartbeat
    # ------------------------------------------------------------------

    def _heartbeat_once(self) -> str:
        if not self._adopted or self.instance_id is None or self.endpoint_ids is None:
            return "re_register"

        states = self._probe_endpoints(
            envs.MOTOR_HEALTH_PROBE_TIMEOUT
        )
        status = {}
        for address, endpoint_id in zip(self.endpoints, self.endpoint_ids):
            state = states.get(address, STATUS_ABNORMAL)
            status[str(endpoint_id)] = self._heartbeat_status(address, state)

        body = {
            "job_name": self.job_name,
            "ins_id": self.instance_id,
            "ip": self.pod_ip,
            "status": status,
        }
        url = "{}/controller/heartbeat".format(self.controller_base_url)
        try:
            with self._lock:
                resp = requests.post(
                    url,
                    json=body,
                    headers={"Content-Type": "application/json"},
                    timeout=(
                        envs.TOPO_CONNECT_TIMEOUT,
                        envs.MOTOR_HEARTBEAT_TIMEOUT,
                    ),
                    verify=self.controller_verify,
                )
        except requests.RequestException as exc:
            logger.warning("heartbeat failed: %s", exc)
            return "error"

        if 200 <= resp.status_code < 300:
            return "ok"
        if resp.status_code == 503:
            return "re_register"
        if resp.status_code == 500:
            # Endpoint id set no longer matches what the Controller holds.
            # Re-adopting is the documented way to reconcile it.
            return "mismatch"
        logger.warning(
            "heartbeat rejected: status=%s body=%s", resp.status_code, resp.text[:200]
        )
        return "error"

    def _heartbeat_status(self, address: str, state: str) -> str:
        """Map a probe result to the heartbeat status for one endpoint.

        ``initial`` (connection failure: engine still starting, or a
        transient DNS/timeout blip) is forwarded as-is instead of being
        collapsed into ``abnormal``; upstream treats it as still starting.
        ``abnormal`` is reserved for a real non-2xx answer, debounced by
        envs.MOTOR_ABNORMAL_THRESHOLD consecutive probes when the endpoint
        was previously reported normal.
        """
        if state == STATUS_NORMAL:
            self._heartbeat_abnormal_streak[address] = 0
            reported = STATUS_NORMAL
        elif state == STATUS_INITIAL:
            self._heartbeat_abnormal_streak[address] = 0
            reported = STATUS_INITIAL
        else:
            streak = self._heartbeat_abnormal_streak.get(address, 0) + 1
            self._heartbeat_abnormal_streak[address] = streak
            if (
                streak < max(1, envs.MOTOR_ABNORMAL_THRESHOLD)
                and self._last_heartbeat_status.get(address) == STATUS_NORMAL
            ):
                reported = STATUS_NORMAL
            else:
                reported = STATUS_ABNORMAL
        self._last_heartbeat_status[address] = reported
        return reported

    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True, name="patio-motor-controller"
        )
        self._thread.start()
        logger.info(
            "Motor Controller worker started (heartbeat=%ss, assemble retry=%ss)",
            envs.MOTOR_HEARTBEAT_INTERVAL,
            envs.MOTOR_ASSEMBLE_RETRY_INTERVAL,
        )

    def _heartbeat_loop(self) -> None:
        interval = envs.MOTOR_HEARTBEAT_INTERVAL
        while not self._stop_event.is_set() and not EXIT_EVENT.is_set():
            if self._fatal_error is not None:
                logger.error("stopping heartbeat loop: %s", self._fatal_error)
                return

            try:
                if not self._adopted:
                    self._adopt_once()
                    interval = envs.MOTOR_ASSEMBLE_RETRY_INTERVAL
                elif self._state == STATE_ASSEMBLING:
                    # The Controller's assembly timeout follows the last accepted
                    # adopt, so a slow peer Pod must be covered by repeated adopts.
                    self._adopt_once()
                    interval = envs.MOTOR_ASSEMBLE_RETRY_INTERVAL
                else:
                    result = self._heartbeat_once()
                    if result in ("re_register", "mismatch"):
                        self._adopted = False
                        self._adopt_once()
                    interval = envs.MOTOR_HEARTBEAT_INTERVAL
            except Exception:
                # Transient failures (DNS hiccup, malformed Controller reply)
                # must not kill the only heartbeat thread.
                logger.exception("Motor Controller heartbeat iteration failed")
                interval = envs.MOTOR_HEARTBEAT_INTERVAL

            if self._stop_event.wait(timeout=max(0.1, interval)):
                return

    # ------------------------------------------------------------------
    # engine probes
    # ------------------------------------------------------------------

    def _probe_endpoints(self, read_timeout: float) -> dict[str, str]:
        """Probe every endpoint and classify it as normal/abnormal/initial."""
        if not self.endpoints:
            return {}
        workers = min(8, len(self.endpoints))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(
                pool.map(lambda address: self._probe_one(address, read_timeout), self.endpoints)
            )
        return dict(zip(self.endpoints, results))

    @staticmethod
    def _probe_one(address: str, read_timeout: float) -> str:
        try:
            resp = requests.get(
                "http://{}/health".format(address),
                timeout=(envs.TOPO_CONNECT_TIMEOUT, read_timeout),
            )
        except requests.RequestException:
            # Connection refused / DNS failure: the engine is not answering yet.
            return STATUS_INITIAL
        return STATUS_NORMAL if 200 <= resp.status_code < 300 else STATUS_ABNORMAL

    def _resolve_model_name(self) -> Optional[str]:
        """Resolve the served model name, caching it after the first success."""
        if self._model_name:
            return self._model_name
        candidate = self.worker_info.get("model_name")
        if candidate:
            self._model_name = str(candidate)
            return self._model_name

        for address in self.endpoints:
            try:
                resp = requests.get(
                    "http://{}/v1/models".format(address),
                    timeout=(envs.TOPO_CONNECT_TIMEOUT, envs.TOPO_HEALTH_CHECK_TIMEOUT),
                )
            except requests.RequestException as exc:
                logger.debug("model probe failed on %s: %s", address, exc)
                continue
            if resp.status_code != 200:
                continue
            try:
                data = resp.json().get("data") or []
            except ValueError:
                continue
            ids = [item["id"] for item in data if isinstance(item, dict) and item.get("id")]
            if len(ids) == 1:
                self._model_name = ids[0]
                logger.info("resolved model name from /v1/models: %s", self._model_name)
                return self._model_name
            logger.warning(
                "engine %s returned %d model ids, expected exactly 1", address, len(ids)
            )
        return None

    # ------------------------------------------------------------------
    # state persistence
    # ------------------------------------------------------------------

    def _clear_identity(self) -> None:
        """Drop a Controller-assigned identity that no longer applies.

        Mandatory ids are restored immediately: single-endpoint mode must
        keep sending id=0 (omitting it makes the retry a 400), and
        operator-pinned MOTOR_ENDPOINT_IDS must not be dropped silently.
        """
        self.instance_id = None
        self.endpoint_ids = self._mandatory_endpoint_ids()
        path = self._state_path
        if not path:
            return
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("failed to remove Motor state file %s: %s", path, exc)

    def _load_state(self) -> None:
        """Restore the Controller-assigned identity after a container restart."""
        path = self._state_path
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                state = json.load(handle)
        except (OSError, ValueError) as exc:
            logger.warning("failed to read Motor state file %s: %s", path, exc)
            return
        if state.get("job_name") != self.job_name:
            # A different instance: its identity would collide with the live
            # record for this job_name, so ignore it entirely.
            logger.warning(
                "ignoring persisted Motor identity for job_name=%s pod_ip=%s "
                "(this Pod: job_name=%s pod_ip=%s)",
                state.get("job_name"),
                state.get("pod_ip"),
                self.job_name,
                self.pod_ip,
            )
            return

        same_pod = state.get("pod_ip") == self.pod_ip
        persisted_device_num = state.get("device_num")
        if (
            persisted_device_num is not None
            and persisted_device_num != self.device_num
        ):
            logger.warning(
                "Motor identity state recorded device_num=%s but this Pod has "
                "device_num=%s; re-adopting will be rejected with 409 "
                "topology_mismatch until the old instance is INACTIVE/cleared",
                persisted_device_num,
                self.device_num,
            )
        persisted_parallel = state.get("parallel_config")
        if (
            isinstance(persisted_parallel, dict)
            and persisted_parallel != self.parallel_config
        ):
            logger.warning(
                "Motor identity state recorded parallel_config=%s but this Pod "
                "resolves parallel_config=%s; re-adopting will be rejected "
                "with 409 topology_mismatch until the old instance is "
                "INACTIVE/cleared",
                persisted_parallel,
                self.parallel_config,
            )

        instance_id = state.get("instance_id")
        endpoint_ids = state.get("endpoint_ids")
        # The instance id belongs to the exact Pod identity (job_name + pod_ip):
        # a replacement Pod must let the Controller allocate/validate it.
        if (
            same_pod
            and isinstance(instance_id, int)
            and instance_id > 0
            and self.instance_id is None
        ):
            self.instance_id = instance_id

        # Endpoint ids, unlike the instance id, are reusable across Pod
        # replacement for the same job_name. Upstream's stale-Pod cleanup
        # (_stale_adopted_pod_ips) requires the replacement Pod to report
        # explicit ids that overlap the old Pod's ids, so dropping them here
        # would leave the old Pod's record behind even when the state file
        # survives on a PVC.
        if (
            self.endpoint_ids is None
            and isinstance(endpoint_ids, list)
            and len(endpoint_ids) == len(self.endpoints)
            and all(isinstance(item, int) for item in endpoint_ids)
        ):
            self.endpoint_ids = endpoint_ids
            if not same_pod:
                logger.warning(
                    "reusing persisted endpoint_ids=%s from the previous Pod "
                    "pod_ip=%s for this replaced Pod pod_ip=%s; the explicit "
                    "overlapping ids let the Controller clean up the old Pod",
                    endpoint_ids,
                    state.get("pod_ip"),
                    self.pod_ip,
                )
        elif not same_pod:
            logger.warning(
                "persisted Motor identity belongs to replaced Pod pod_ip=%s "
                "(this Pod pod_ip=%s) and carried no usable endpoint_ids; set "
                "MOTOR_ENDPOINT_IDS so the Controller can clean up the old Pod",
                state.get("pod_ip"),
                self.pod_ip,
            )

    def _persist_state(self) -> None:
        path = self._state_path
        if not path:
            return
        state = {
            "job_name": self.job_name,
            "pod_ip": self.pod_ip,
            "instance_id": self.instance_id,
            "endpoint_ids": self.endpoint_ids,
            "device_num": self.device_num,
            "parallel_config": self.parallel_config,
        }
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            temporary = path + ".tmp"
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(state, handle, indent=2)
            os.replace(temporary, path)
        except OSError as exc:
            logger.warning("failed to persist Motor state to %s: %s", path, exc)

    def _warn_on_ephemeral_state_file(self) -> None:
        """Warn when the identity file cannot survive a container restart."""
        path = self._state_path
        if path and os.path.abspath(path).startswith("/tmp/"):
            logger.warning(
                "MOTOR_STATE_FILE=%s is under /tmp and will not survive a "
                "container restart, losing the persisted instance/endpoint "
                "identity that makes re-adoption idempotent; mount an "
                "emptyDir (or PVC) volume and point MOTOR_STATE_FILE at it",
                path,
            )

    def _fail_fatally(self, message: str) -> None:
        self._fatal_error = message
        # Surface the failure on GET /health (503; /ready is its readiness
        # alias) and the status probe (false): fail-fast must be visible to
        # the orchestrator, not only to whoever reads the logs.
        set_fatal_error(message)
        logger.error(
            "Motor Controller adoption is permanently rejected: %s", message
        )
