# Patio 实现汇总

> 本文 consolidation `src/patio` 的**实际实现**，基线 **`feat/fpm-fold`**（已 rebase 到 `origin/main`）。
> 相对 `origin/main` 的增量是 6 个提交：`d75b91d`（fold FPM/load/KV bridges）、
> `c4e3160`（discovery gating callbacks with OTel spans and metrics）、`29673f2`（本文）、
> `c7f4221` / `6d0b35f` / `f4f770b`（FPM relay 与 DP rank 订阅）。
> 路径相对 `src/patio/`。dynamo `design/e2e-observability/form-d-rbg-native.md` 的现网验收即基于本增强构建。
> 引用一律用符号名而非行号，避免随改动漂移。

## 1. 定位与双模式

FastAPI + uvicorn sidecar，默认端口 **9091**（`config.py` 的 `DEFAULT_PATIO_PORT`）。`app.py` 的 `main()` 双模式：

- **增强模式**：传 `--instance-info` + `--events-config` → `_configure_event_application` 构建 `PatioApplication`
  （`application.py`），并把 `event_application_lifespan` 挂到 FastAPI lifespan。注册插件 + discovery 回调、
  hook 经 `telemetry.wrap_hook` 包装、配置了 discovery 回调时启动后 `refresh_gate_state`、
  心跳仅在 start 含 `router_onboard` 时启用、offboard 信号处理后停心跳。
- **旧模式**：否则走 `run_topo_client`（wait_engine_ready → register → SIGTERM/SIGINT unregister → 心跳线程）。

三个观测面开关 `--fpm` / `--load` / `--kv`（flag > env > 默认 off）：`_resolve_fpm_enabled` /
`_resolve_plane_enabled` 判定，`_start_fpm_bridge` / `_start_load_poller` / `_start_kv_bridge` 启动。
信号源选择（`PatioApplication._select_signal_source`）：有 `LIFECYCLE_RI_NAME` + K8s 时按
`LIFECYCLE_SIGNAL_SOURCE`（默认 kubernetes，可选 file），否则 MemorySignalSource。

## 2. 生命周期执行器（`events/`）

串行执行器（`executor.py` 的 `EventExecutor`）：

- start 回调按 `retry_times` × `retry_interval` 重试（`run_start` → `_run_callbacks`）；end 回调走独立预算
  `end_retry_times` × `end_retry_interval`，并受 `end_timeout` 限制（`run_end`）。
- `run_once` 每轮执行**所有**匹配且不在冷却期内的 hook（`_signal_ready` 按 `signal_interval` 判定），
  单个回调失败只跳过该信号，不影响后续绑定。
- 回调成功后先通知 `on_hook_processed`，再由信号源原子校验并清除；值已变化时抛 `SignalChangedError`，
  跳过清除。`run_forever` 单次轮询失败只记日志，不退出。

`loader.py` 的 `load_event_bindings` 强制 YAML 顶层仅 `event_callbacks`；`models.py` 的 `parse_signal`
要求信号为 `key=value`；`registry.py` 的 `register_callback` 支持传入局部 registry（应用内注册表，
不污染进程全局 `callback_plugins`）。

**回调**（plugins/）：`register_sglang_callbacks` / `register_vllm_callbacks` 各注册
`engine_wait_ready` / `router_onboard` / `router_offboard`；`register_discovery_callbacks` 注册
`discovery_offboard`（删 Pod label）与 `discovery_onboard`（置 `"true"`），均刷新 gate gauge。

## 3. serving 门控与信号源（`lifecycle/`）

信号 = label `key=value`：

- `KubernetesSignalLabelSource`（`signal_label.py`）：读/清 RoleInstance（默认
  `workloads.x-k8s.io/v1alpha2/roleinstances`），`clear` 用 merge-patch 置 None。
- `FileSignalSource`（`signal_file.py`）：读 downwardAPI 文件（默认 `/etc/patio/pod-labels`），清除仍走 API。
- `KubernetesPodLabelClient`（`pod_labels.py`）：get/merge-patch 本 Pod labels。
- serving label **`patio.com/serving`**（`telemetry.py` 的 `SERVING_LABEL_KEY`），== `"true"` 置 gate=1。

## 4. 生命周期遥测（`lifecycle/telemetry.py`）

**OTel span**（唯一 OTel 位置，`LifecycleTelemetry` 自建 TracerProvider，`OTEL_EXPORTER_OTLP_ENDPOINT`
存在时挂 OTLP gRPC BatchSpanProcessor，tracer 名 `patio.lifecycle`）：

- root span **`patio.reconcile.pass`**，attrs `patio.signal` / `patio.marker.key` / `patio.marker.value` /
  `patio.outcome`；用空 `Context()` 起 span，不嵌套进请求 trace。
- 子 span = 回调名，attr `patio.callback` / `patio.outcome`，outcome=success|fail。

**Prometheus 指标**（注册于 `patio_registry`，无 OTel meter）：

| 指标 | 类型 | labels |
|---|---|---|
| `patio_reconcile_pass_total` | Counter | outcome |
| `patio_reconcile_callback_duration_seconds` | Histogram | callback, outcome |
| `patio_serving_gate_state` | Gauge | —（1=带 serving label，0=否） |

## 5. 观测桥（`metrics/`）

### FPM 桥（`fpm.py` / `forward_pass_metrics.py`）

`FpmBridge.start` 用 ZMQ SUB 连 `{FPM_IPC_BASE}.{rank}`，labels `worker_id,dp_rank`。
`forward_pass_metrics.py` 为 msgspec schema v1。`handle_frame` 中 wall_time==0 的心跳只刷活性；
`_stale_ticker` 超过 max_age 置 stale。`_recv_loop` 先转发原始帧再解码，异常只丢当前帧；
订阅范围由 `resolve_dp_ranks` 推导，配置不自洽时记 error 并订阅空集合。

- gauge：`sglang_fpm_wall_time_seconds`、`sglang_fpm_scheduled_{7 字段}`、`sglang_fpm_queued_{6 字段}`、
  `sglang_fpm_frame_timestamp_seconds`、`sglang_fpm_stale`
- counter：`sglang_fpm_frame_gaps_total`、`sglang_fpm_unknown_version_total`

### KV 事件桥（`kv_events.py` / `kv_events_schema.py`）

labels `dp_rank`；`KvEventBridge._recv_loop` 先原样转发再解码（SUB `KV_EVENTS_ENDPOINT` → PUB
`KV_RELAY_ENDPOINT`，默认均为 loopback）；schema vendored SGLang v0.5.21。

- counter：`sglang_kv_blocks_stored_total` / `blocks_removed_total` / `cache_clears_total` /
  `seq_gaps_total` / `decode_errors_total`
- gauge：`sglang_kv_cached_blocks`（stored−removed 钳 0）、`sglang_kv_last_event_timestamp_seconds`（无 stale）

### 负载快照桥（`load_snapshot.py`）

`LoadPoller` GET `/v1/loads?include=core`，13 个 `sglang_load_*` gauge（`CORE_FIELDS`）+
`sglang_load_snapshot_timestamp_seconds` / `sglang_load_stale` / `sglang_load_poll_errors_total`。

### 引擎指标抓取 + 标准化（`engine_collector.py` / `standard_rules.py` / `engine_metric_rules.py`）

HTTP 拉引擎 `/metrics`，按规则**只改名**（保留 samples/labels/exemplar）统一到 `patio:*`：
`patio:num_requests_running` / `num_requests_waiting` / `time_to_first_token_seconds` /
`time_per_output_token_seconds` / `inter_token_latency_seconds` / `e2e_request_latency_seconds` /
`gpu_cache_usage_perc`（vLLM 7 条、SGLang 6 条）。

### Patio 自身 HTTP 指标（`metrics.py`）

`REQUEST_COUNT`（`http_requests_total`）、`REQUEST_LATENCY`（`http_request_latency_seconds`），
独立 `patio_registry`，由 `app.py` 的 `metrics_middleware` 采集（`EXCLUDE_ENDPOINTS` 排除 `/metrics`）。

## 6. adapters（`adapters/`）

- **router**（`router/base.py` 的 `RouterAdapter`：add/remove/query 返回 `MembershipState`）：
  sglang `add` POST `/workers`；`remove` 先按 URL 查 id 再 DELETE，DNS 解析失败返回 False 交执行器重试，
  202/404 视为已移除；`query` 按本地注册状态返回 PRESENT/ABSENT。
  vllm `add` POST `/instances/add`，`remove` 为 no-op 返回 True，`query` 返回 UNKNOWN。
- **engine probe**：ready（sglang `/health`，vllm 复用旧 client）；**quiescent** = 引擎 `/metrics` 中
  running+waiting/queue 全 0。
- LoRA 不在 adapters，在 `engine/` + `api/lora_router`。

## 7. HTTP API（`api/`）

`GET /` / `/metrics` / `/health`（`server_router.py`）；`POST /load_lora_adapter` / `/unload_lora_adapter`
（`lora_router.py`）。**无新增 topo/callback/lifecycle HTTP 端点**——topo 注册走 `topo/` 客户端线程，非 HTTP API。

## 8. 配置与 env 开关（`config.py` / `envs.py` / `application.py`）

端口 9091。关键 env（默认值）：

- 执行器：`EVENT_POLL_INTERVAL=1`、`EVENT_CALLBACK_RETRY_TIMES=60`、`EVENT_CALLBACK_RETRY_INTERVAL=3`、
  `EVENT_END_CALLBACK_RETRY_TIMES=5`、`EVENT_END_CALLBACK_RETRY_INTERVAL=1`、
  `EVENT_END_CALLBACK_TIMEOUT=15`、`EVENT_SIGNAL_INTERVAL=60`、`EVENTS_CONFIG`。
- 生命周期：`LIFECYCLE_RI_NAME` / `RI_NAMESPACE` / `RI_API_GROUP` / `RI_API_VERSION` / `RI_PLURAL` /
  `API_TIMEOUT=10` / `SIGNAL_SOURCE=kubernetes` / `SIGNAL_FILE=/etc/patio/pod-labels`。
- FPM：`PATIO_FPM_ENABLED=false` + `FPM_IPC_BASE` / `FPM_DP_RANKS=0` / `FPM_MAX_AGE_SECONDS=15` /
  `FPM_RELAY_ENDPOINT=tcp://127.0.0.1:5559` / `FPM_DP_SIZE` / `RBG_LWP_GROUP_SIZE` / `RBG_LWP_WORKER_INDEX`。
- load：`PATIO_LOAD_ENABLED=false` + `INFERENCE_ENGINE_ENDPOINT` / `LOAD_POLL_INTERVAL_SECONDS=5` /
  `LOAD_MAX_AGE_SECONDS=15`。
- KV：`PATIO_KV_ENABLED=false` + `KV_EVENTS_ENDPOINT=tcp://127.0.0.1:5557` /
  `KV_RELAY_ENDPOINT=tcp://127.0.0.1:5558`。
- 其他：`HEARTBEAT_INTERVAL=10`、`POD_IP`、`INFERENCE_ENGINE=sglang`、`METRIC_SCRAPE_PATH=/metrics`。

## 9. doc/ 现状与差距

现有 doc（README / api_protocol / engine / metrics / examples / topo）**只覆盖基座**：
api_protocol 仅数据模型、engine 仅 LoRA 接口、metrics 仅 HTTP 指标 + EngineCollector + SGLang 改名表、
examples 仅 env+启动（K8s "Coming soon"）、**topo.md 为空文件**。

**本文补齐的增强（此前未入 doc）**：events 执行器与 5 回调、最小间隔/心跳停用语义、lifecycle 信号源
（RI label / downwardAPI）与 `patio.com/serving` 门控、OTel span 与 `patio_reconcile_*` / `patio_serving_gate_state`、
FPM/KV/load 三桥全部 `sglang_fpm_*` / `sglang_kv_*` / `sglang_load_*` 指标与 `PATIO_*_ENABLED` env、
adapters 与 quiescent 判定、`--events-config/--fpm/--load/--kv` CLI。
`doc/metrics.md` 另记录 FPM relay 与订阅范围规则、三桥的 env 表。

## 10. 来源

- `src/patio/{app,application}.py`、`events/`、`lifecycle/`、`metrics/`、`adapters/`、`api/`、`config.py`、`envs.py`
- 基线分支 `feat/fpm-fold`（rebase 到 `origin/main` 后的 6 个提交，见文首）
- dynamo `design/e2e-observability/patio-inference-kit-iteration-direction.md` / `form-d-rbg-native.md`（现网验收映射）
