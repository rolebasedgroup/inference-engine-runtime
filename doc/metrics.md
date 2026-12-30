# Metrics Documentation

This document describes the metrics components in the Patio module.

## Overview

The metrics module provides Prometheus metrics collection and exposition for the Patio server. It includes both built-in
metrics for the HTTP server and support for collecting metrics from inference engines.

## Built-in Metrics

### REQUEST_COUNT

A Counter metric tracking the total number of HTTP requests.

Labels:

- `method`: HTTP method (GET, POST, etc.)
- `endpoint`: Request endpoint path
- `status`: HTTP status code

### REQUEST_LATENCY

A Histogram metric tracking HTTP request latency in seconds.

Labels:

- `method`: HTTP method (GET, POST, etc.)
- `endpoint`: Request endpoint path

## Engine Metrics Collection

### EngineCollector

The `EngineCollector` class collects metrics from inference engines and standardizes them for consistent reporting.

#### Constructor Parameters

- `scrape_endpoint` (str): URL to scrape metrics from
- `metric_rules` (Dict[str, StandardRule]): Rules for standardizing metrics
- `prefix` (str, optional): Prefix for metric names (default: "")
- `timeout` (float, optional): Timeout for scraping requests (default: 2.0)

#### Methods

##### collect()

Collect and yield standardized metrics from the inference engine.

### StandardRule

Abstract base class for metric standardization rules.

### RenameStandardRule

Rule for renaming metrics and their sample names.

#### Constructor Parameters

- `old_name` (str): Original metric name
- `new_name` (str): New metric name

## Engine Metric Standardization

### SGLang Metrics

SGLang metrics are standardized to use the `patio:` prefix:

| Original Name                        | Standardized Name                   |
|--------------------------------------|-------------------------------------|
| `sglang:num_running_reqs`            | `patio:num_requests_running`        |
| `sglang:num_queue_reqs`              | `patio:num_requests_waiting`        |
| `sglang:token_usage`                 | `patio:gpu_cache_usage_perc`        |
| `sglang:time_to_first_token_seconds` | `patio:time_to_first_token_seconds` |
| `sglang:inter_token_latency_seconds` | `patio:inter_token_latency_seconds` |
| `sglang:e2e_request_latency_seconds` | `patio:e2e_request_latency_seconds` |

## Usage Examples

### Accessing Metrics

Metrics are exposed through the `/metrics` endpoint:

```bash
curl http://localhost:9091/metrics
```

### Custom Metric Collection

To collect metrics from a custom inference engine:

```python
from patio.metrics.engine_collector import EngineCollector
from patio.metrics.engine_metric_rules import get_metric_standard_rules

# Get standardization rules for your engine
rules = get_metric_standard_rules("sglang")

# Create collector
collector = EngineCollector(
    scrape_endpoint="http://<sglang_host>/metrics",
    metric_rules=rules
)

# Register collector
from patio.metrics.metrics import patio_registry

patio_registry.register(collector)
```

## FPM Bridge Relay and Subscription Scope

The FPM bridge (`patio.metrics.fpm`) forwards every raw frame it receives to a ZMQ PUB
endpoint. A consumer of this endpoint receives the same bytes the engine published.

### Relay

| Variable             | Description                                                         | Default                |
|----------------------|---------------------------------------------------------------------|------------------------|
| `FPM_RELAY_ENDPOINT` | ZMQ endpoint on which the bridge binds a PUB socket when FPM is on  | `tcp://127.0.0.1:5559` |

The relay is active whenever FPM is enabled. Frames are forwarded before they are decoded,
so heartbeat frames (`wall_time == 0`) and undecodable frames are forwarded as well. A
message has three frames: an empty topic frame, an 8-byte big-endian sequence number, and
the MessagePack-encoded `ForwardPassMetrics`.

The default binds loopback only: relayed frames expose per-request scheduling detail, and
the PUB socket has no authentication. Set an explicit endpoint (for example
`tcp://0.0.0.0:5559`) only when a consumer outside the Pod must read the stream, and
restrict access to it at the network level.

### Subscription scope

One replica can contain several pods, and one pod can contain several FPM publishers.
The bridge uses the following variables to decide which DP ranks this pod subscribes to.

| Variable                | Description                                                              | Default |
|-------------------------|--------------------------------------------------------------------------|---------|
| `FPM_DP_SIZE`           | Number of FPM publishers in one replica. Equals the engine argument `dp_size` | unset |
| `RBG_LWP_GROUP_SIZE`    | Number of pods in one replica, injected by RBG                            | unset   |
| `RBG_LWP_WORKER_INDEX`  | Index of this pod in the replica, injected by RBG                         | unset   |

When `FPM_DP_SIZE` is unset, the bridge subscribes to the ranks listed in `FPM_DP_RANKS`
(comma-separated, default `0`). When it is set, the subscribed ranks depend on the number
of pods in one replica.

| Pods per replica | Subscribed ranks |
|---|---|
| 1 | `0` to `FPM_DP_SIZE - 1` |
| More than 1, and `FPM_DP_SIZE` is divisible by the pod count | Pod `k` subscribes to the contiguous block that starts at `k * (FPM_DP_SIZE / pods)` |
| More than 1, and `FPM_DP_SIZE` is 1 | Only the leader pod (index 0) subscribes to rank 0 |
| `RBG_LWP_WORKER_INDEX` is not below the pod count; or `FPM_DP_SIZE` is below 1; or `RBG_LWP_WORKER_INDEX` is negative | Unsupported. The bridge logs an error and subscribes to no rank |
| Any other case | Unsupported. The bridge logs an error and subscribes to no rank |

The pod count is `RBG_LWP_GROUP_SIZE` when it is set and positive, and 1 otherwise. A
`RBG_LWP_WORKER_INDEX` of 1 or more with an unset `RBG_LWP_GROUP_SIZE` is therefore rejected
instead of subscribing to every rank.

## Environment Variables

| Variable                       | Description                                                        | Default                  |
|--------------------------------|--------------------------------------------------------------------|--------------------------|
| `METRIC_SCRAPE_PATH`           | Path to scrape engine metrics from                                 | /metrics                 |
| `PATIO_FPM_ENABLED`            | Enable the FPM observation plane (`--fpm` overrides)               | false                    |
| `FPM_IPC_BASE`                 | ZMQ IPC base path; the bridge subscribes to `{base}.{rank}`        | unset (required when on) |
| `FPM_DP_RANKS`                 | Comma-separated ranks used when `FPM_DP_SIZE` is unset             | `0`                      |
| `FPM_MAX_AGE_SECONDS`          | Age after which a stream is marked stale                           | 15                       |
| `PATIO_LOAD_ENABLED`           | Enable the load observation plane (`--load` overrides)             | false                    |
| `INFERENCE_ENGINE_ENDPOINT`    | Engine base URL polled by the load plane                           | `http://localhost:30000` |
| `LOAD_POLL_INTERVAL_SECONDS`   | Load polling interval                                              | 5                        |
| `LOAD_MAX_AGE_SECONDS`         | Age after which the load snapshot is marked stale                  | 15                       |
| `PATIO_KV_ENABLED`             | Enable the KV-event observation plane (`--kv` overrides)           | false                    |
| `KV_EVENTS_ENDPOINT`           | ZMQ endpoint the KV bridge subscribes to                           | `tcp://127.0.0.1:5557`   |
| `KV_RELAY_ENDPOINT`            | ZMQ endpoint the KV bridge binds for raw re-publishing             | `tcp://127.0.0.1:5558`   |