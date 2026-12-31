# Vendored: forward_pass_metrics.py

来源：Dynamo 仓库 `deploy/observability/fpm-bridge/forward_pass_metrics.py`
（其本身 vendor 自 SGLang/Dynamo ForwardPassMetrics schema，NVIDIA Apache-2.0，
版权头保留）。与 SGLang v0.5.21 `sglang.srt.observability.forward_pass_metrics`
线上 schema 对齐（FPM_VERSION=1，msgspec msgpack）。

同步纪律：schema 是跨仓契约（对应 Dynamo `test_fpm_contract.py` 思想）。
引擎侧 schema 升版时，先更新 Dynamo fpm-bridge 目录的 vendored 副本并跑契约测试，
再逐字同步到本文件；不得在 Patio 侧单独改字段。`fpm.py` 的 gauge 契约
（`sglang_fpm_*` 名/labels/心跳/stale/gap 语义）锁稳，不随实现位置变化。

# Vendored: kv_events_schema.py

来源：Dynamo 仓库 `deploy/observability/kv-events/kv_events_schema.py`（权威副本，
其本身 vendor 自 SGLang `sglang.srt.disaggregation.kv_events`，SGLang Team
Apache-2.0，版权头保留）。与 SGLang v0.5.21 线上 schema 对齐（EventBatch
array_like `[ts, events, attn_dp_rank]`；事件 tagged msgpack map，omit_defaults；
**无 version 字段**，未知事件类型→解码失败计数）。

同步纪律与 FPM 相同：先改 Dynamo kv-events 权威副本＋跑
`tests/mock_tests/test_kv_events.py`，再逐字同步到本目录；不得在 Patio 侧单独改字段。
`kv_events.py` 的指标契约（`sglang_kv_*` 名/labels/聚合语义/无 stale/原始流字节
不动转发）与 `load_snapshot.py` 的 `sglang_load_*` 契约锁稳（指标名、labels、聚合语义
以 `kv_events.py` / `load_snapshot.py` 的模块 docstring 为准）。`load_snapshot.py` 无 vendored schema（/v1/loads
是 JSON HTTP 面，字段清单即契约）。