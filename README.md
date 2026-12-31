# Inference Engine Runtime (Patio)

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> A Python-based sidecar runtime for AI inference engines on Kubernetes. Patio provides a unified interface between workload controllers (such as [RoleBasedGroup](https://github.com/sgl-project/rbg)) and inference engines like SGLang and vLLM.

## Repository layout

This repository hosts two independent projects. They share no code, no package and no constants; each one builds, tests and ships on its own, and each documents its own build in its README.

| Project | What it is |
|---|---|
| Repository root | Patio — the runtime control-plane sidecar described below. Ships as its own container image. |
| [`inference-kit/`](inference-kit/) | A non-intrusive, tiered optimization kit for SGLang and vLLM — a zero-dependency wheel staged as a mountable directory and injected into the engine container through `PYTHONPATH`. |

## Overview

Patio is a lightweight FastAPI server that runs alongside inference engine containers and provides:

- **LoRA Adapter Management** — Dynamically load and unload LoRA adapters at runtime without restarting the engine
- **Unified Prometheus Metrics** — Scrape, normalize, and re-expose inference engine metrics with a `patio:` prefix
- **Distributed Topology Management** — Register workers with a central router, heartbeat-based recovery, and graceful shutdown
- **Event Callbacks** — Configure `start`, `hook`, and `end` operations in `events.yaml` without changing Patio code
- **Health Check & Readiness** — Standard Kubernetes liveness and readiness probes

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│  Pod                                                         │
│  ┌──────────────────┐    ┌─────────────────────────────────┐│
│  │  Inference Engine │    │  Patio Sidecar (port 9091)      ││
│  │  (SGLang/vLLM)   │◄──►│                                 ││
│  │                  │    │  - LoRA API                       ││
│  │  :8000           │    │  - Metrics (/metrics)            ││
│  │                  │    │  - Topology Client               ││
│  │                  │    │  - Health (/health)              ││
│  └──────────────────┘    └─────────────────────────────────┘│
└─────────────────────────────────────────────────────────────┘
```

Patio acts as a proxy and management layer, allowing RBG to control inference engines through a standardized HTTP API.

## Features

### LoRA Adapter Management

Dynamically manage LoRA adapters without engine restarts:

```bash
# Load a LoRA adapter
curl -X POST http://localhost:9091/load_lora_adapter \
  -H "Content-Type: application/json" \
  -d '{"lora_name": "my-adapter", "lora_path": "/models/my-adapter"}'

# Unload a LoRA adapter
curl -X POST http://localhost:9091/unload_lora_adapter \
  -H "Content-Type: application/json" \
  -d '{"lora_name": "my-adapter"}'
```

Patio proxies these requests to the underlying engine (SGLang or vLLM) using their native APIs.

### Unified Prometheus Metrics

Patio scrapes the inference engine's `/metrics` endpoint and normalizes metric names:

| Engine Metric | Patio Metric |
|--------------|--------------|
| `sglang:num_running_reqs` | `patio:num_requests_running` |
| `vllm:num_requests_running` | `patio:num_requests_running` |
| `sglang:num_prompt_tokens_total` | `patio:input_tokens_total` |

Access metrics at `http://localhost:9091/metrics` in Prometheus text format.

### Distributed Topology Management

For multi-node inference deployments, Patio manages worker registration and discovery:

- **Worker Registration** — Automatically registers with a central router on startup
- **Heartbeat** — Periodic heartbeats ensure automatic recovery if the router restarts
- **Graceful Shutdown** — Unregisters from the router on SIGTERM/SIGINT

Configure via environment variables:

```yaml
env:
  - name: TOPO_TYPE
    value: "SGLang"
  - name: ROUTER_ROLE_NAME
    value: "router"
  - name: ROUTER_PORT
    value: "8000"
```

For vLLM proxy registration, set `TOPO_TYPE` to `vLLM` and point
`ROUTER_ROLE_NAME` / `ROUTER_PORT` at the proxy service. Patio registers workers
with the proxy using `/instances/add`. Current vLLM proxy implementations use
different payload fields for this route, so Patio sends both `instance` and
`instances`. vLLM's proxy examples do not expose a stable removal API, so
offboarding is a no-op.

For MindIE Motor Controller integration, set `TOPO_TYPE` to `motor-controller`.
Patio acts as the per-node agent: it adopts the already-running engine with
`POST /controller/adopt_instance`, heartbeats endpoint status every 3s, and
serves the Controller's `GET /node-manager/status` probe. The Controller never
launches the engine and gains no lifecycle ownership over it — Patio declares
only the `status` capability. The advertised `agent_port` is wired to
`--port` (a mismatching `MOTOR_AGENT_PORT` is a startup error), terminal
adopt failures fail `GET /health` with 503 (`GET /ready` is its
readiness alias), and `--ssl-certfile` /
`--ssl-keyfile` serve the agent port over TLS when the Controller's
management TLS requires HTTPS callbacks. See
[`doc/motor_controller_registration.md`](doc/motor_controller_registration.md)
for the protocol mapping, deployment examples, environment variables, and
endpoint-group rules.

### Event Callbacks

Patio can run engine-specific operations as named callbacks. Configure the
event sequence in `events.yaml` and pass the file with `--events-config` or the
`EVENTS_CONFIG` environment variable:

```yaml
event_callbacks:
  start:
    - engine_wait_ready
    - router_onboard

  hook:
    - signal: "patio.com/router=offboard"
      callback: router_offboard

  end:
    - router_offboard
```

`start` and `end` run in configuration order at process startup and shutdown.
`hook` entries are checked in configuration order whenever the matching
`signal` is present. Patio clears the signal after the callback succeeds.
When no `hook` entries are configured, Patio does not start the signal polling
task.

#### Reading signals from a downwardAPI file

By default Patio polls the RoleInstance labels through the Kubernetes API.
When RBG syncs the RoleInstance `signalLabel` values onto the Pod labels,
Patio can read them from a downwardAPI projection instead:

```yaml
volumes:
- name: podinfo
  downwardAPI:
    items:
    - path: pod-labels
      fieldRef:
        fieldPath: metadata.labels
```

Set `LIFECYCLE_SIGNAL_SOURCE=file` to enable this mode. Reading from the
file removes the per-second API polling; clearing a signal still goes through
the API, because the downwardAPI file is read-only. After Patio clears the
signal on the RoleInstance, RBG removes the Pod label and the kubelet
refreshes the file. The refresh depends on the kubelet sync period and label
cache and can take tens of seconds (in some clusters up to about a minute).
Patio suppresses repeat execution of the same signal value for
`EVENT_SIGNAL_INTERVAL` seconds and hook callbacks must remain idempotent.

Before a hook callback runs, Patio validates the signal from the downwardAPI
file against the authoritative RoleInstance label. This prevents a forged Pod
label from triggering an offboard or onboard action.
The authoritative result is cached until the label file changes, so a stale
downwardAPI projection does not reintroduce per-second API polling.

Signal clearing is atomic on the API server: Patio sends a JSON Patch with a
`test` of the processed signal value followed by `remove`. If the controller
replaced the label while the callback ran, the patch fails and Patio leaves
the new value untouched.

#### Kubernetes RBAC

Reading and clearing RoleInstance signals requires a ServiceAccount that can
`get` and `patch` `roleinstances` in the pod namespace:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: patio-lifecycle-signals
rules:
- apiGroups: ["workloads.x-k8s.io"]
  resources: ["roleinstances"]
  verbs: ["get", "patch"]
```


## Docker Image

Patio is designed to run as a sidecar container next to the inference engine.
Build the image from the repository root:

```bash
docker build -t patio-runtime:dev .
```

The image entrypoint is `patio`, so container arguments are passed to the
runtime directly:

```bash
docker run patio-runtime:dev \
  --events-config /etc/patio/events.yaml \
  --instance-info '{"topo_type": "sglang", "data": {"port": "30000"}}'
```

Mount `events.yaml` into the container and pass the required RBG environment
variables (`RBG_GROUP_NAME`, `ROUTER_ROLE_NAME`, `ROUTER_PORT`, `POD_IP`, and
`LIFECYCLE_RI_NAME`) when running in Kubernetes.

## Quick Start

### Prerequisites

- Python 3.10+
- Kubernetes cluster with [RoleBasedGroup](https://github.com/sgl-project/rbg) installed
- Inference engine (SGLang or vLLM) running in the same pod

### Installation

Install the package from source (project uses `pyproject.toml` for packaging):

```bash
pip install .
```

For development, install in editable mode with test dependencies:

```bash
pip install -e ".[dev]"
```

### Running Locally

Start the Patio server:

```bash
patio --host 127.0.0.1 --port 9091
```

Or via the module entry:

```bash
python -m patio.app --host 127.0.0.1 --port 9091
```

### Command Line Options

| Option | Default | Description |
|--------|---------|-------------|
| `--host` | `0.0.0.0` | Host to listen on |
| `--port` | `9091` | Port to listen on |
| `--log-level` | `INFO` | Logging level (DEBUG, INFO, WARNING, ERROR) |
| `--enable-fastapi-docs` | `false` | Enable FastAPI documentation endpoints |
| `--scrape-engine-metrics` | `true` | Enable scraping of engine metrics |
| `--events-config` | none | Path to `events.yaml`; enables event callbacks |
| `--instance-info` | none | Worker instance JSON (`topo_type` + `data`); selects the topology client |
| `--ssl-certfile` | `MOTOR_AGENT_TLS_CERTFILE` | TLS certificate for the agent port (Motor Controller mgmt-TLS callbacks) |
| `--ssl-keyfile` | `MOTOR_AGENT_TLS_KEYFILE` | TLS private key for the agent port; must be set with `--ssl-certfile` |

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `INFERENCE_ENGINE` | Inference engine type (`sglang` or `vllm`) | `sglang` |
| `INFERENCE_ENGINE_VERSION` | Engine version | `v0.5.3` |
| `INFERENCE_ENGINE_ENDPOINT` | Engine endpoint URL | `http://localhost:8000` |
| `TOPO_TYPE` | Topology type (`SGLang`, `vLLM`, `motor-controller` — canonical `MotorController`, aliases accepted — or `None`) | `None` |
| `ROUTER_ROLE_NAME` | RBG role name for the topology router or proxy | `None` |
| `ROUTER_PORT` | Port for the topology router or proxy | `None` |
| `TOPO_CONNECT_TIMEOUT` | Connection timeout for topology HTTP requests (seconds) | `3` |
| `TOPO_HEALTH_CHECK_TIMEOUT` | Read timeout for engine health checks (seconds) | `30` |
| `TOPO_REGISTER_TIMEOUT` | Read timeout for topology register and unregister requests (seconds) | `10` |
| `GROUP_NAME` | RBG group name | `None` |
| `ROLE_NAME` | RBG role name | `None` |
| `ROLE_INDEX` | RBG role index | `None` |
| `HEARTBEAT_INTERVAL` | Topology heartbeat interval (seconds) | `30` |
| `MOTOR_CONTROLLER_ENDPOINT` | Motor Controller management address for `TOPO_TYPE=motor-controller`; falls back to RBG DNS | `None` |
| `MOTOR_CONTROLLER_SCHEME` | Management URL scheme used when the endpoint carries none | `http` |
| `MOTOR_CONTROLLER_VERIFY` | CA bundle path for the Controller's management TLS, or `false` to skip verification | `true` |
| `MOTOR_CONTROLLER_ROLE_NAME` | RBG role name used to derive the Controller DNS name | `controller` |
| `MOTOR_CONTROLLER_PORT` | Controller management port used with the derived DNS name | `1026` |
| `MOTOR_JOB_NAME` | Motor instance assembly key; supports `{group}`, `{role}`, `{index}` | `{group}-{role}` |
| `MOTOR_MODEL_NAME` | Model name advertised to the Motor Controller; auto-detected from `/v1/models` when unset | `None` |
| `MOTOR_ENGINE_TYPE` | Engine type advertised to the Controller; the adopt route accepts only `vllm` for external agents | `vllm` |
| `MOTOR_AGENT_PORT` | Agent port advertised to the Controller; must equal `--port` when set, otherwise `--port` is advertised | `--port` value |
| `MOTOR_AGENT_CAPABILITIES` | Controller callbacks Patio declares; only `status` is implemented | `status` |
| `MOTOR_DISPATCH_CAPABILITIES` | Comma-separated P/D dispatch plans advertised for the instance | `None` |
| `MOTOR_PARALLEL_CONFIG` | JSON `parallel_config` (`dp_size`, `tp_size`, `pp_size`, `pcp_size`, `ep_size`, `dp_master_port`) | `None` |
| `MOTOR_DEVICE_NUM` | NPUs visible to this Pod; must stay stable across re-adopts | `0` (unknown) |
| `MOTOR_NNODES` | Nodes per cross-node PCP group | `1` |
| `MOTOR_NODE_RANK` | This node's rank inside its PCP group | `0` |
| `MOTOR_ENABLE_MULTI_ENDPOINTS` | Controller multi-endpoint mode; `false` requires one endpoint with id 0 and `device_num > 0` | `true` |
| `MOTOR_ENDPOINT_IDS` | Explicit global endpoint ids for this Pod; required for replaced-Pod cleanup when the state file does not survive on a PVC | `None` (Controller allocates) |
| `MOTOR_INSTANCE_ID` | Explicit instance id (normally leave unset) | `None` |
| `MOTOR_STATE_FILE` | Path persisting the Controller-assigned instance id and endpoint ids; point it at an emptyDir/PVC mount, the `/tmp` default does not survive a container restart | `/tmp/patio/motor-controller-state.json` |
| `MOTOR_INSTANCE_ENDPOINTS` | Comma-separated explicit endpoint group (`host:port,...`) | `None` |
| `MOTOR_BASE_PORT` | First derived DP endpoint port | `10000` |
| `MOTOR_PORT_STEP` | Port step between derived DP endpoints | `2` |
| `MOTOR_ENDPOINT_NUM` | Number of endpoints to generate from `MOTOR_BASE_PORT` / `MOTOR_PORT_STEP` | `None` |
| `MOTOR_DERIVE_ENDPOINTS` | Derive DP endpoints from `parallel_config` + `device_num` (env-only configuration works) | `false` |
| `MOTOR_HEARTBEAT_INTERVAL` | Motor Controller heartbeat interval (seconds) | `3` |
| `MOTOR_HEARTBEAT_TIMEOUT` | Heartbeat request read timeout (seconds) | `5` |
| `MOTOR_HEALTH_PROBE_TIMEOUT` | Engine `/health` read timeout before a heartbeat (seconds) | `3` |
| `MOTOR_ADOPT_RETRY_TIMES` | Adopt attempts per adoption round | `3` |
| `MOTOR_ADOPT_RETRY_INTERVAL` | Base adopt retry interval (seconds); retries back off exponentially | `2` |
| `MOTOR_ADOPT_BACKOFF_MAX` | Cap for the exponential adopt retry backoff (seconds) | `30` |
| `MOTOR_ABNORMAL_THRESHOLD` | Consecutive non-2xx engine probes before a heartbeat reports `abnormal` | `2` |
| `MOTOR_ASSEMBLE_RETRY_INTERVAL` | Interval for re-sending adopt while the instance is assembling (seconds) | `3` |
| `MOTOR_STATUS_PROBE_TIMEOUT` | Engine probe read timeout for `/node-manager/status` (seconds) | `2` |
| `MOTOR_STATUS_CACHE_TTL` | `/node-manager/status` result cache TTL (seconds) | `1` |
| `MOTOR_AGENT_TLS_CERTFILE` | TLS certificate for the agent port (same as `--ssl-certfile`) | `None` |
| `MOTOR_AGENT_TLS_KEYFILE` | TLS private key for the agent port (same as `--ssl-keyfile`) | `None` |
| `EVENTS_CONFIG` | Path to the event callback configuration file | `None` |
| `LIFECYCLE_SIGNAL_SOURCE` | How hook signals are read: `kubernetes` (API polling) or `file` (downwardAPI label file) | `kubernetes` |
| `LIFECYCLE_SIGNAL_FILE` | Label file path for `LIFECYCLE_SIGNAL_SOURCE=file` | `/etc/patio/pod-labels` |
| `LIFECYCLE_API_TIMEOUT` | Kubernetes API request timeout for signal reads and clears (seconds) | `10` |
| `LIFECYCLE_API_INSECURE` | Skip Kubernetes API TLS verification; required explicitly for insecure test deployments | `false` |
| `EVENT_POLL_INTERVAL` | Delay between signal-polling iterations when no hook was processed (seconds) | `1` |
| `EVENT_CALLBACK_RETRY_TIMES` | Maximum attempts for start and end callbacks | `60` |
| `EVENT_CALLBACK_RETRY_INTERVAL` | Delay between start and end callback retries (seconds) | `3` |
| `EVENT_END_CALLBACK_RETRY_TIMES` | Maximum attempts for end callbacks; must fit `terminationGracePeriodSeconds` | `5` |
| `EVENT_END_CALLBACK_RETRY_INTERVAL` | Delay between end callback retries (seconds) | `1` |
| `EVENT_END_CALLBACK_TIMEOUT` | Total wall-clock budget for all end callbacks (seconds) | `15` |
| `EVENT_SIGNAL_INTERVAL` | Minimum interval between executions of the same hook signal (seconds); suppresses re-detection from a stale downwardAPI label file | `60` |

Hook callbacks are retried by the signal polling loop. The same signal value is
suppressed until `EVENT_SIGNAL_INTERVAL` elapses; `EVENT_CALLBACK_RETRY_*`
does not limit hook retries.

## Usage with RoleBasedGroup

Patio is typically deployed as a sidecar container within a RoleBasedGroup role. Use the `ClusterEngineRuntimeProfile` CRD (defined in RBG) to inject Patio automatically:

```yaml
apiVersion: workloads.x-k8s.io/v1alpha2
kind: ClusterEngineRuntimeProfile
metadata:
  name: patio-runtime
spec:
  containers:
    - name: patio
      image: rolebasedgroup/rbgs-patio-runtime:latest
      ports:
        - containerPort: 9091
          name: patio
      env:
        - name: INFERENCE_ENGINE
          value: "sglang"
        - name: INFERENCE_ENGINE_ENDPOINT
          value: "http://localhost:8000"
        - name: TOPO_TYPE
          value: "SGLang"
        - name: ROUTER_ROLE_NAME
          value: "router"
        - name: ROUTER_PORT
          value: "8000"
      resources:
        requests:
          cpu: "100m"
          memory: "128Mi"
---
apiVersion: workloads.x-k8s.io/v1alpha2
kind: RoleBasedGroup
metadata:
  name: my-inference
spec:
  roles:
    - name: inference
      replicas: 2
      engineRuntimes:
        - profileName: patio-runtime
      standalonePattern:
        template:
          spec:
            containers:
              - name: sglang
                image: lmsysorg/sglang:latest
                ports:
                  - containerPort: 8000
```

## API Reference

### Server Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | Server status |
| `GET` | `/health` | Health probe; 503 after a terminal topo failure (e.g. permanently rejected Motor adopt) |
| `GET` | `/ready` | Readiness alias of the `/health` fatal signal; point readinessProbe here (or at `/health`), not livenessProbe |
| `GET` | `/node-manager/status` | Motor Controller agent callback (`?relaxed=true` for the relaxed probe) |
| `GET` | `/metrics` | Prometheus metrics |

### LoRA Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/load_lora_adapter` | Load a LoRA adapter |
| `POST` | `/unload_lora_adapter` | Unload a LoRA adapter |

### Request Models

**LoadLoraAdapterRequest:**
```json
{
  "lora_name": "string",
  "lora_path": "string"
}
```

**UnLoadLoraAdapterRequest:**
```json
{
  "lora_name": "string"
}
```

## Project Structure

```
inference-engine-runtime/
├── pyproject.toml           # Packaging and project configuration
├── src/patio/               # Source package
│   ├── app.py               # Main entry point (FastAPI + uvicorn)
│   ├── config.py            # Configuration constants
│   ├── envs.py              # Environment variable parsing
│   ├── logger.py            # Logging configuration
│   ├── api/                 # HTTP API layer
│   │   ├── server_router.py # Server endpoints (/health, /ready, /metrics)
│   │   ├── lora_router.py   # LoRA endpoints
│   │   ├── node_manager_router.py # Motor Controller status callback
│   │   └── protocol.py      # Request/response models
│   ├── engine/              # Inference engine abstraction
│   │   ├── base.py          # Base engine interface
│   │   ├── sglang_engine.py # SGLang implementation
│   │   └── vllm_engine.py   # vLLM implementation
│   ├── metrics/             # Prometheus metrics
│   │   ├── metrics.py       # Built-in metrics
│   │   ├── engine_collector.py # Engine metrics scraper
│   │   └── standard_rules.py # Metric normalization
│   └── topo/                # Topology management
│       ├── factory.py       # Client/server factories
│       ├── status.py        # Status-probe / fatal-error hand-off
│       ├── client/          # Topology clients (incl. motor_controller_client.py)
│       └── server/          # Topology servers
├── tests/                   # Unit and E2E tests
└── doc/                     # Additional documentation (incl. motor_controller_registration.md)
```

## Development

### Running Tests

```bash
# Run all unit tests (requires pip install -e ".[dev]" first)
pytest

# Run specific test file
pytest tests/mock_tests/test_sglang_engine.py -v
```

### Building Docker Image

```bash
docker build -t inference-engine-runtime:latest .
```

### AI Coding Agents

Guidance for AI coding agents (architecture, conventions, development playbooks, and the review checklist)
lives in [AGENTS.md](AGENTS.md) and the skills under [`.agents/skills/`](.agents/skills).

## License

Apache License 2.0. See [LICENSE](LICENSE).

## Acknowledgments

Patio was originally developed as part of the [RoleBasedGroup](https://github.com/sgl-project/rbg) project and has been extracted into a standalone project for independent development and deployment.
