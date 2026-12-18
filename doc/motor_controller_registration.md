# Patio 接入 MindIE Motor Controller（AdoptInstance 纳管）

> 状态：已实现 · 协议依据：MindIE-Motor PR #1606（`POST /controller/adopt_instance`，已合入 master）
> 适用范围：`TOPO_TYPE=motor-controller` 的 Patio sidecar
> 相关实现：`src/patio/topo/client/motor_controller_client.py`、`src/patio/api/node_manager_router.py`

## 1. 结论先行

Patio 以**节点 agent** 的身份向 Motor Controller 纳管（adopt）一个**已经在运行**的推理实例，
由 Controller 提供 RAS（可靠性 / 可用性 / 可服务性）能力：

| 路径 | 协议 | 结论 |
|------|------|------|
| Coordinator External Deployer | `POST /instances/refresh` | 已放弃（PR #6 / #9 关闭） |
| 原生 NodeManager | `POST /controller/register` + StartCmd | 不适用：Patio 不负责拉起引擎 |
| **Controller 纳管** | `POST /controller/adopt_instance` | **采用** |

核心语义差异：`/controller/register` 是「Controller 拥有引擎生命周期」，而 `adopt_instance`
是「Controller 获得 RAS 观测与隔离权」。因此：

- Controller **永不下发 StartCmd**；
- 纳管 agent 的 `agent_type` 固定为 `external`；
- `external` 默认只有 `status` 能力，`stop` / `engine_restart` / `engine_ft` 必须显式声明；
- Patio 只声明 `status`，不声明任何生命周期能力（见 §5）。

## 2. 协议契约

Patio 实现三个端点，均由 Motor 定义：

| 方向 | 端点 | 用途 |
|------|------|------|
| Patio → Controller | `POST /controller/adopt_instance` | 上报本 Pod 的端点，加入实例组装 |
| Patio → Controller | `POST /controller/heartbeat` | 每 3s 上报端点状态 |
| Controller → Patio | `GET /node-manager/status` | 组装期探活、心跳超时预检、恢复轮询 |

### 2.1 AdoptInstanceMsg（实际发送字段）

| 字段 | Patio 取值 | 说明 |
|------|-----------|------|
| `job_name` | `MOTOR_JOB_NAME`，默认 `{group}-{role}` | 实例组装键；同角色多副本必须不同 |
| `model_name` | `MOTOR_MODEL_NAME` / instance info / `/v1/models` | 为空则不纳管 |
| `engine_type` | `vllm` | external agent 仅接受 vllm |
| `role` | `prefill` / `decode` / `union` / `encode` | 来自 `data.type` / `worker_type` |
| `parallel_config` | 见 §3.4 | `dp_size` 默认等于本 Pod 端点数 |
| `nnodes` / `node_rank` | `MOTOR_NNODES` / `MOTOR_NODE_RANK`，默认 `1/0` | 跨节点 PCP 才 >1 |
| `enable_multi_endpoints` | 默认 `true` | `false` 时要求唯一 `id=0` 且 `device_num>0` |
| `pod_ip` | `worker_info.pod_ip` 或 `POD_IP` | **必需**，心跳 `ip` 必须与之一致 |
| `agent_port` | `--port`（`MOTOR_AGENT_PORT` 设置时必须与之相等） | Patio 自身 HTTP 端口；不一致是启动错误，Controller 探活的是这个端口 |
| `agent_type` | `external` | 固定值 |
| `agent_capabilities` | `["status"]` | 只实现探活 |
| `device_num` | `worker_info.device_num` / `MOTOR_DEVICE_NUM` | 用于设备归属映射 |
| `endpoints` | `[{"business_port": ..., "ip"?: ..., "id"?: ...}]` | `ip` 省略时 Controller 用 `pod_ip` |
| `instance_id` / `endpoints[].id` | 持久化值（可选回传） | 见 §3.1 |

不发送 `start_cmd`、`device_infos`、`ft_capability`：设备归属由 Controller 构造
（`device_id = index * D + j`、`rank_id = endpoint_id * D + j`），只有容器内 NPU 编号非连续时
才需要 `device_infos` 覆盖（当前未实现该覆盖入口）。

### 2.2 AdoptInstanceResponse

```json
{
  "result": 0,
  "job_name": "demo-prefill",
  "instance_id": 7,
  "state": "assembling|assembled|active|inactive|paused",
  "already_managed": false,
  "registered_nodes": 2,
  "registered_endpoints": 4,
  "endpoints": [{"id": 0, "ip": "10.0.0.8", "business_port": "8000"}],
  "heartbeat_interval_seconds": 3,
  "heartbeat_timeout_seconds": 10
}
```

### 2.3 HeartbeatMsg

```json
{"job_name": "demo-prefill", "ins_id": 7, "ip": "10.0.0.8", "status": {"0": "normal"}}
```

`status` 的 key 集合必须与本 Pod 的 endpoint id **精确匹配**。状态映射：`/health` 200 ->
`normal`；连接失败（引擎仍在启动或瞬时 DNS/超时抖动）-> `initial`（上游视为「仍在启动」，
不压成 `abnormal`）；非 2xx -> `abnormal`，且此前为 `normal` 时需连续 2 次探活非 2xx 才上报
（去抖）。错误语义：

| HTTP | 含义 | Patio 处理 |
|------|------|-----------|
| 200 | 成功 | 继续 |
| 503 | 实例不存在（Controller 重启 / 超时清理） | 重新 adopt |
| 500 | endpoint 集合不一致 | 重新 adopt 以对齐 |

adopt 本身的错误语义：400/401/403/404/405（旧 Controller 无 `adopt_instance`）为 terminal，
直接停止并在 `GET /health` 上以 503 暴露（`GET /ready` 为其就绪别名）；409 见 §3.1；
503 与传输错误按指数退避重试（`MOTOR_ADOPT_RETRY_INTERVAL` 起步、翻倍、
上限 `MOTOR_ADOPT_BACKOFF_MAX`，默认 30s），覆盖主备切换。

### 2.4 状态机要点

- 同一 `job_name` 跨 Pod 组装；组装期重复 adopt 会刷新超时，因此按 3s 周期重发。
- ACTIVE + 同拓扑重发幂等，返回 `already_managed=true`。
- ACTIVE 实例拓扑变更返回 409；组装中 / INACTIVE 允许替换节点。
- 心跳 10s 超时（ACTIVE）后实例转 INACTIVE；非 ACTIVE 为 300s。

## 3. Patio 实现映射

| 文件 | 职责 |
|------|------|
| `src/patio/config.py` | canonical 拓扑类型 `MotorController` 与别名规范化（`motor-controller` / `motor_controller` 等价） |
| `src/patio/topo/factory.py` | 按 canonical 类型分发（别名先规范化） |
| `src/patio/envs.py` | 全部 `MOTOR_*` 环境变量（数值型安全解析、Motor 路径构造期校验） |
| `src/patio/topo/client/motor_controller_client.py` | 配置解析、地址规范化、端点组、`MotorControllerTopoClient` |
| `src/patio/topo/status.py` | 探活回调与 fatal 错误的进程内交接 |
| `src/patio/api/node_manager_router.py` | `GET /node-manager/status` |
| `src/patio/api/server_router.py` | `GET /health`（fatal 时 503）/ `GET /ready`（同一 fatal 信号的就绪别名） |
| `src/patio/app.py` | 路由注册、agent_port 接线、TLS 参数、构造期校验 + lifespan adopt |
| `src/patio/application.py` | `--events-config` 路径明确拒绝 |

### 3.1 实例身份与幂等

1. **实例 ID**：首次 adopt 不传 `instance_id`，由 Controller 分配；`_apply_adopt_response`
   把 `instance_id` 与按地址匹配到的 `endpoints[].id` 一起写入
   `MOTOR_STATE_FILE`（默认 `/tmp/patio/motor-controller-state.json`）。
2. **容器重启**：`_load_state` 在 `job_name` 与 `pod_ip` 都匹配时恢复
   `instance_id` 与 `endpoint_ids`；替换 Pod（同 `job_name`、新 `pod_ip`）时丢弃
   `instance_id`，但复用持久化的 `endpoint_ids`（若 state 文件随 PVC 保留）作为显式
   重叠 id，供 Controller 清理旧 Pod 记录；不同 `job_name` 的记录整体忽略。state
   文件同时记录 `device_num` / `parallel_config` 指纹，变更时启动告警并提示将触发
   409 `topology_mismatch`。
3. **Controller 重装 / ID 被复用**：adopt 返回 409 且存在身份时，`_adopt_once` 清除
   Controller 分配的身份并**重试一次**；必备 id（单端点模式的 `id=0`）与运维显式钉住的
   `MOTOR_ENDPOINT_IDS` 会重新套用，避免重试因缺 id 变 400 或静默改变拓扑。若仍 409，
   或首次 adopt 就 409 且无身份可清（真实拓扑/注册冲突），`_fail_fatally` 停止重试并在
   `GET /health` 暴露 503（`/ready` 同信号），不再由应用级心跳无限重发。
4. **端点 ID 匹配**：优先按 `(ip, business_port)` 匹配；若 Controller/代理改写了业务 IP，
   回退到「响应顺序即请求顺序」的位置匹配。两者都失败时判定响应非法并停止，避免心跳 key
   与实际不一致。
5. **心跳 key**：`_heartbeat_once` 严格用持久化的 endpoint id 组装 `status`，
   保证集合与 Controller 一致。
6. **state file 必须活过容器重启**：默认 `/tmp/patio/motor-controller-state.json` 在容器
   重启后丢失，恰好丢掉幂等 re-adopt 需要的身份；启动时若路径在 `/tmp` 下会告警。
   生产部署请挂 emptyDir（同 Pod 容器重启存活）或 PVC，并把 `MOTOR_STATE_FILE` 指过去
   （见 §4 示例）。
7. **替换 Pod 需要显式 endpoint id**：上游靠替换 Pod 上报显式、重叠的 endpoint id 清理
   旧 Pod 记录，单端点与多端点模式都适用。替换 Pod 是新 `pod_ip`：若 state 文件随
   PVC 保留，Patio 会复用持久化的 `endpoint_ids`（不含 `instance_id`）作为重叠 id；
   emptyDir 随旧 Pod 销毁时持久化 id 不存在，必须设置 `MOTOR_ENDPOINT_IDS` 每 Pod
   显式分配（见 §4.2），否则启动告警且旧记录残留。

### 3.2 心跳与探活

- `register()` 是 `GroupTopoClient` 的唯一入口，语义为「未纳管则 adopt，已纳管则心跳」。
- 首次成功 adopt 后启动 `patio-motor-controller` 线程（`_ensure_worker`）：
  - `state=assembling`：每 `MOTOR_ASSEMBLE_RETRY_INTERVAL`（3s）重发 adopt 刷新组装超时；
  - 其余状态：每 `MOTOR_HEARTBEAT_INTERVAL`（3s）发心跳；
  - 心跳 503/500：清空 `_adopted` 后重新 adopt；
  - 线程内异常被捕获，避免瞬时 DNS/解析错误杀死唯一心跳线程。
- 应用级心跳线程（`app.py`，10s）仍会调用 `register()`；此时 worker 已存在，
  `register()` 直接返回，避免请求翻倍与竞态。
- 探活缓存：`status_probe` 按 `MOTOR_STATUS_CACHE_TTL`（1s）缓存严格/宽松两种结果。
  严格模式要求全部 endpoint `normal`；宽松模式只要求没有 `abnormal`（`initial` 视为恢复中），
  与 Motor 文档一致。
- 心跳里的状态映射：`200 -> normal`；连接失败 -> `initial`；非 2xx -> `abnormal`
  （此前 normal 时连续 `MOTOR_ABNORMAL_THRESHOLD` 次才上报，默认 2，去抖）。
- terminal 失败（400/401/403/404/405、终局 409、非法响应）记录为 fatal 错误：
  `GET /health` 返回 503、`GET /ready` 为同一信号的就绪别名、状态探活返回
  `false`；成功 adopt 或新 client 构造后清除。部署的 readinessProbe 应指向
  `/ready`（或 `/health`），livenessProbe 不要指向两者，否则配置类 fatal
  会被编排器重启循环放大（见 §4.4 的 tcpSocket 写法）。

**启动顺序**：Motor 客户端在 `uvicorn.run` 之前**构造**（全量配置校验：端点组、
parallel_config/device_num、derive 来源、数值型 `MOTOR_*`、agent_port 与 `--port` 一致性），
配置错误直接启动失败、进程退出，编排器可见；但 **adopt 本身**在 FastAPI lifespan startup 里
等待本机端口可连接后再发起。原因：Controller 在组装期会调用
`GET /node-manager/status`，如果 adopt 先于 HTTP 端口监听完成，探活失败会让 Controller
把该节点从实例中移除。关闭时 lifespan 先置 `EXIT_EVENT` 再 `unregister()`，避免被取消的
启动线程在端口关闭后仍发起 adopt。

### 3.3 端点组解析（单端点默认）

`get_worker_endpoints` 按优先级解析，首个命中的来源生效：

1. `worker_info["endpoints"]` — 显式完整组（可跨 Pod，交给同一 sidecar）；
2. `MOTOR_INSTANCE_ENDPOINTS` — 逗号分隔，适配只能注入环境变量的部署；
3. `worker_info["ports"]` — 本 Pod 的显式端口列表；
4. `worker_info["endpoint_num"]` / `MOTOR_ENDPOINT_NUM` — 按 `base_port + i*port_step` 生成；
5. `MOTOR_DERIVE_ENDPOINTS` — 由 `parallel_config` + `device_num` 推导（镜像 Motor 的
   `endpoint_num = min(dp_size, device_num // local_world_size)`）；来源与
   `get_parallel_config` / `get_device_num` 一致，纯 env 配置
   （`MOTOR_DERIVE_ENDPOINTS` + `MOTOR_PARALLEL_CONFIG` + `MOTOR_DEVICE_NUM`）可独立工作，
   不要求 `--instance-info` 里有对应字段；
6. 默认：`get_worker_address` 的单个地址（`instance` > `pod_ip:port` > RBG headless DNS）。

关键约束：

- `sort_endpoints` 按 `(host, int(port))` 规范化排序并拒绝重复地址，
  保证重启后端点组顺序稳定；端口收敛为整数形式并校验 `1..65535`。
- 地址支持 IPv4、DNS、带方括号的 IPv6；裸 IPv6 字面量不会被误拆出端口
  （`split_address`）。
- 显式来源存在但为空/越界直接报错，不静默退化为单端点，避免漏注册 DP rank。

### 3.4 parallel_config 与 device_num

`get_parallel_config` 默认 `dp_size = 本 Pod 端点数`（单端点即 1），并允许
`MOTOR_PARALLEL_CONFIG` 以 JSON 覆盖 `pcp_size` / `tp_size` / `pp_size` / `ep_size` /
`dp_master_port`；出现未知键（例如拼错成 `dp_sise`）会直接报错，避免 Controller 推导出与
部署意图不同的拓扑。

> **跨 Pod 的 DP 组必须显式设置 `dp_size`（整个组的总数）**。默认值只覆盖两类场景：
> 单 Pod DP（端点数 == dp_size）、以及每节点一个端点的单个 PCP 组（`nnodes * dp_size`
> 个节点）。否则 Controller 会按过小的 `dp_size` 拒绝第二个 Pod 的 adopt（400）。

当 `device_num > 0` 时额外校验：

```
device_num % endpoint_count == 0
device_num / endpoint_count == pcp_size * tp_size * pp_size
```

并把 `world_size = dp_size * local_world_size`、`local_world_size` 一并上送。这与 Controller
`_build_adopt_endpoints` 的校验一致；差异在客户端提前暴露（构造期校验，启动即失败），
而不是等 400。

**`device_num` 跨 re-adopt 必须稳定。** 改 `device_num` 且能过本地校验时，
`parallel_config` 必然同时变化（`world_size` / `local_world_size` 只在 `device_num` 非空时
上送），Controller 先在 `_validate_same_instance_fields` 以 409 `topology_mismatch` 拒绝；
`device_infos` 比对是第二道门。多数 `device_num` 变化会先被本地校验拦下并在启动期失败，
错误信息会点名这条稳定性要求，避免冲突看起来与配置变更无关。

### 3.5 跨节点 PCP

`get_pcp_topology` 默认 `(nnodes=1, node_rank=0)`：普通 DP 多 Pod 场景每个 Pod 上报
自己的端点。`nnodes>1` 时 `node_rank` 必须 `< nnodes`；`node_rank != 0` 的端点由 Controller
标记为 headless（不可路由），因此每个 PCP 组至少需要一个 `node_rank=0` 的 Pod。

### 3.6 生命周期边界

- `unregister()` 只停止心跳；Controller 在心跳超时后把实例置为 INACTIVE。
  **不调用** `/controller/terminate_instance`：那是故障恢复动作，不是注销接口。
- Patio 不实现 `stop` / `engine_restart` / `engine_ft` 回调，`get_agent_capabilities`
  对 `MOTOR_AGENT_CAPABILITIES` 中的任何其他值直接报错，防止拼写错误意外授权 Controller
  停止/重启一个 Patio 并不拥有的引擎。
- `--events-config` 路径不支持 `motor-controller`：`PatioApplication.__init__`（`application.py`）
  给出明确报错，因为 adopt 协议需要 per-Pod 持久化身份与心跳 key 集合，无法用无状态事件回调表达。

### 3.7 管理面 TLS（双向）

默认 `http://<controller>:1026`。开启 Controller `mgmt_tls_config` 时，两个方向都要对齐：

- **Patio -> Controller（出站）**：`MOTOR_CONTROLLER_ENDPOINT=https://<host>:<port>`，
  或 `MOTOR_CONTROLLER_SCHEME=https`；`MOTOR_CONTROLLER_VERIFY=/path/ca.crt` 指定 CA，
  实验环境可用 `false` 关闭校验。`get_controller_base_url` 与
  `get_controller_verify` 统一生成 URL 与 `requests` 的 `verify` 参数。
- **Controller -> Patio（入站回调）**：上游要求 agent 的 HTTP/HTTPS 与 Controller 的
  `mgmt_tls_config` 一致。给 Patio 传 `--ssl-certfile <cert> --ssl-keyfile <key>`
  （或 `MOTOR_AGENT_TLS_CERTFILE` / `MOTOR_AGENT_TLS_KEYFILE`），agent 端口即以 HTTPS 服务；
  两者必须成对设置、文件必须存在，否则启动失败。证书 SAN 需覆盖 Controller 探活用的
  `pod_ip`（或其解析到的地址）。若出站已是 https 而 agent 端口仍是明文，启动会告警。
  注意 readinessProbe 也要改 `scheme: HTTPS`。

## 4. 部署示例

以下示例的输入都是完整、可复制的：env 块 + 完整 `--instance-info` JSON。
共同前提：引擎已由部署层拉起并在本 Pod 内监听；`POD_IP` 由 downward API 注入；
`agent_port` 不用写，自动等于 `--port`（写了就必须一致）。

### 4.1 单节点：一 Pod 两个 DP endpoint（8 NPU，TP=4 × DP=2）

```bash
export TOPO_TYPE=motor-controller
export POD_IP=<downward API 注入的 Pod IP>
export MOTOR_CONTROLLER_ENDPOINT=controller-0.s-controller:1026
export MOTOR_JOB_NAME=demo-prefill
export MOTOR_STATE_FILE=/var/lib/patio/motor-state.json   # emptyDir 挂载，见 §4.4

patio --port 9091 --instance-info '{
  "topo_type": "motor-controller",
  "data": {
    "type": "prefill",
    "model_name": "glm-4",
    "derive_endpoints": true,
    "parallel_config": {"dp_size": 2, "tp_size": 4},
    "device_num": 8,
    "endpoint_ids": [0, 1]
  }
}'
```

对齐关系：`endpoint_num = min(dp_size=2, device_num 8 // local_world_size 4) = 2`，
端点推导为 `pod_ip:10000`、`pod_ip:10002`（`base_port=10000`、`port_step=2` 默认值）；
上送 `parallel_config = {dp_size: 2, tp_size: 4, world_size: 8, local_world_size: 4}`、
`device_num=8`。`endpoint_ids` 显式钉住，Pod 被替换时新 Pod 用同一组 id 即可触发旧记录清理。

纯 env 等价写法（`data` 只剩角色与模型名）：

```bash
export MOTOR_DERIVE_ENDPOINTS=true
export MOTOR_PARALLEL_CONFIG='{"dp_size": 2, "tp_size": 4}'
export MOTOR_DEVICE_NUM=8
export MOTOR_ENDPOINT_IDS=0,1
patio --port 9091 --instance-info \
  '{"topo_type": "motor-controller", "data": {"type": "prefill", "model_name": "glm-4"}}'
```

单 endpoint 变体（TP=8、一个 API server）：`data` 改为
`{"type": "prefill", "model_name": "glm-4", "port": "8000", "device_num": 8,
"parallel_config": {"tp_size": 8}, "endpoint_ids": [0]}`；
`dp_size` 默认等于本 Pod 端点数 1，`world_size = local_world_size = 8`。

### 4.2 多节点：跨 Pod DP 组（2 Pod × TP=8，dp_size=2）

两个 Pod 的 `job_name` 必须相同（组装键），`dp_size` 必须是**组总数 2**（不是每 Pod 的 1），
endpoint id 跨 Pod 全局分配：

| | Pod A | Pod B |
|---|---|---|
| `MOTOR_JOB_NAME` | `demo-prefill` | `demo-prefill` |
| `data.endpoint_ids` | `[0]` | `[1]` |
| 其余 env / data | 相同 | 相同 |

```bash
# 两个 Pod 共同的 env（POD_IP 各自注入）
export TOPO_TYPE=motor-controller
export MOTOR_CONTROLLER_ENDPOINT=controller-0.s-controller:1026
export MOTOR_JOB_NAME=demo-prefill
export MOTOR_STATE_FILE=/var/lib/patio/motor-state.json

# Pod A（Pod B 只把 endpoint_ids 改为 [1]）
patio --port 9091 --instance-info '{
  "topo_type": "motor-controller",
  "data": {
    "type": "prefill",
    "model_name": "glm-4",
    "port": "8000",
    "parallel_config": {"dp_size": 2, "tp_size": 8},
    "device_num": 8,
    "endpoint_ids": [0]
  }
}'
```

每 Pod 上送一个端点 `pod_ip:8000`，`world_size = dp 2 × local 8 = 16`。
漏写 `dp_size` 时默认 1，第二个 Pod 的 adopt 会被 400 拒绝。

### 4.3 跨节点 PCP 组（nnodes=2）

一个 PCP 组跨 2 个节点、每节点 8 NPU（`pcp_size=2`、`tp_size=4`，`local_world_size=8`）：

```bash
# 节点 0：MOTOR_NODE_RANK=0；节点 1：MOTOR_NODE_RANK=1。其余相同。
export TOPO_TYPE=motor-controller
export MOTOR_CONTROLLER_ENDPOINT=controller-0.s-controller:1026
export MOTOR_JOB_NAME=demo-prefill
export MOTOR_NNODES=2
export MOTOR_NODE_RANK=0
export MOTOR_STATE_FILE=/var/lib/patio/motor-state.json

patio --port 9091 --instance-info '{
  "topo_type": "motor-controller",
  "data": {
    "type": "prefill",
    "model_name": "glm-4",
    "port": "8000",
    "parallel_config": {"dp_size": 1, "pcp_size": 2, "tp_size": 4},
    "device_num": 8
  }
}'
```

`node_rank != 0` 的端点由 Controller 标记为 headless（不可路由）；
普通跨 Pod DP（§4.2）保持 `nnodes=1`，不要用 PCP 字段表达 DP。

### 4.4 Pod 规格要点（state 持久化 + probe）

```yaml
containers:
  - name: patio
    args: ["--port", "9091", "--instance-info", "{...见上...}"]
    env:
      - name: POD_IP
        valueFrom: {fieldRef: {fieldPath: status.podIP}}
      - name: MOTOR_STATE_FILE
        value: /var/lib/patio/motor-state.json
      # ...其余 MOTOR_* 见各示例
    volumeMounts:
      - name: patio-state
        mountPath: /var/lib/patio
    # liveness 只看进程/端口是否活着：fatal（配置类 terminal 失败）重启也
    # 修不好，不要让 livenessProbe 指向 /health 或 /ready 造成重启循环。
    livenessProbe:
      tcpSocket: {port: 9091}
    # readiness 看 fatal 信号：terminal adopt 失败时 503，Pod 不进就绪集。
    # 指向 /health 效果相同（同一信号），/ready 只是语义更明确的别名。
    readinessProbe:
      httpGet: {path: /ready, port: 9091}   # terminal adopt 失败时 503
volumes:
  - name: patio-state
    emptyDir: {}   # 同 Pod 容器重启存活；跨 Pod 替换靠显式 endpoint_ids 清理
```

开启 agent TLS（§3.7）时 args 加 `--ssl-certfile/--ssl-keyfile`
（或 env `MOTOR_AGENT_TLS_CERTFILE` / `MOTOR_AGENT_TLS_KEYFILE`），
readinessProbe 的 `httpGet` 要加 `scheme: HTTPS`（livenessProbe 是
tcpSocket，不受影响）。

### 4.5 `data`（worker_info）字段总表

| 字段 | 示例中 | 默认 / 推导 | env 等价 |
|------|--------|-------------|----------|
| `type` / `worker_type` | 必填 | 无默认，`prefill/decode/union/encode` | 无 |
| `model_name` | 显式写 | `MOTOR_MODEL_NAME`，否则 `/v1/models` 恰一个 | `MOTOR_MODEL_NAME` |
| `instance` | 未用 | 单端点地址（`host:port`，可带 scheme） | 无 |
| `port` | §4.2/4.3 用 `8000` | `8000`，与 `pod_ip` 拼单端点 | 无 |
| `pod_ip` | 未写 | `POD_IP` env | `POD_IP` |
| `agent_port` | 未写 | 等于 `--port`；写了必须一致 | `MOTOR_AGENT_PORT`（同约束） |
| `endpoints` | 未用 | 显式端点组，优先级最高 | `MOTOR_INSTANCE_ENDPOINTS` |
| `ports` | 未用 | 本 Pod 显式端口列表 | 无 |
| `endpoint_num` | 未用 | 按 `base_port + i*port_step` 生成 | `MOTOR_ENDPOINT_NUM` |
| `derive_endpoints` | §4.1 用 | `false`；推导见 §3.3 | `MOTOR_DERIVE_ENDPOINTS` |
| `base_port` / `port_step` | 未写 | `10000` / `2` | `MOTOR_BASE_PORT` / `MOTOR_PORT_STEP` |
| `parallel_config` | 显式写 | `dp_size` 默认本 Pod 端点数；`world/local` 由 `device_num` 推导 | `MOTOR_PARALLEL_CONFIG` |
| `device_num` | 显式写 | `0`（未知，不上送 world/local） | `MOTOR_DEVICE_NUM` |
| `npu_num` | 未用 | `device_num` 的别名（仅 derive 分支回退） | 无 |
| `data_parallel_size` | 未用 | `parallel_config.dp_size` 的回退（仅 derive 分支） | 无 |
| `endpoint_ids` | §4.1/4.2 显式写 | Controller 分配并持久化；替换清理需显式 | `MOTOR_ENDPOINT_IDS` |
| `instance_id` | 未写 | Controller 分配并持久化 | `MOTOR_INSTANCE_ID` |
| `nnodes` / `node_rank` | §4.3 用 env | `1` / `0` | `MOTOR_NNODES` / `MOTOR_NODE_RANK` |
| `enable_multi_endpoints` | 未写 | `true`；`false` 需唯一 `id=0` + `device_num>0` | `MOTOR_ENABLE_MULTI_ENDPOINTS` |
| `job_name` | 用 env | `{group}-{role}` 模板 | `MOTOR_JOB_NAME` |
| `controller_endpoint` | 用 env | RBG headless DNS 推导 | `MOTOR_CONTROLLER_ENDPOINT` |

## 5. 环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `MOTOR_CONTROLLER_ENDPOINT` | RBG DNS | Controller 管理地址，可带 scheme |
| `MOTOR_CONTROLLER_SCHEME` | `http` | 未带 scheme 时使用 |
| `MOTOR_CONTROLLER_VERIFY` | `true` | CA bundle 路径或 `false` |
| `MOTOR_CONTROLLER_ROLE_NAME` | `controller` | RBG 角色名 |
| `MOTOR_CONTROLLER_PORT` | `1026` | RBG 端口 |
| `MOTOR_JOB_NAME` | `{group}-{role}` | 实例组装键，支持 `{group}/{role}/{index}` |
| `MOTOR_MODEL_NAME` | 自动探测 | `/v1/models` 必须恰好一个 |
| `MOTOR_ENGINE_TYPE` | `vllm` | 仅接受 vllm |
| `MOTOR_AGENT_PORT` | `--port` 值 | Patio HTTP 端口；设置时必须与 `--port` 相等 |
| `MOTOR_AGENT_CAPABILITIES` | `status` | 仅允许 `status` |
| `MOTOR_DISPATCH_CAPABILITIES` | 空 | `prefill_handoff_decode` 等 |
| `MOTOR_PARALLEL_CONFIG` | 空 | JSON 覆盖 parallel_config |
| `MOTOR_DEVICE_NUM` | `0` | 本 Pod 可见 NPU 数 |
| `MOTOR_NNODES` / `MOTOR_NODE_RANK` | `1` / `0` | 跨节点 PCP |
| `MOTOR_ENABLE_MULTI_ENDPOINTS` | `true` | `false` 时需唯一 `id=0` + `device_num` |
| `MOTOR_ENDPOINT_IDS` | 空 | 显式全局 endpoint id 列表；替换 Pod 清理旧记录必需，未设时启动告警 |
| `MOTOR_INSTANCE_ID` | 空 | 显式实例 ID（一般不要设置） |
| `MOTOR_STATE_FILE` | `/tmp/patio/motor-controller-state.json` | 身份持久化；`/tmp` 下启动告警，应指 emptyDir/PVC 挂载 |
| `MOTOR_INSTANCE_ENDPOINTS` | 空 | 显式端点组 |
| `MOTOR_BASE_PORT` / `MOTOR_PORT_STEP` | `10000` / `2` | 生成 DP 端口 |
| `MOTOR_ENDPOINT_NUM` | 空 | 端点数量 |
| `MOTOR_DERIVE_ENDPOINTS` | `false` | 按 parallel_config 推导 |
| `MOTOR_HEARTBEAT_INTERVAL` | `3` | 心跳周期 |
| `MOTOR_HEARTBEAT_TIMEOUT` | `5` | 心跳请求读超时 |
| `MOTOR_HEALTH_PROBE_TIMEOUT` | `3` | 心跳前 `/health` 读超时 |
| `MOTOR_ADOPT_RETRY_TIMES` | `3` | 单次 adopt 的传输层重试次数 |
| `MOTOR_ADOPT_RETRY_INTERVAL` | `2` | 重试基数间隔，指数退避 |
| `MOTOR_ADOPT_BACKOFF_MAX` | `30` | 指数退避上限 |
| `MOTOR_ABNORMAL_THRESHOLD` | `2` | 连续非 2xx 探活达到此数才上报 `abnormal` |
| `MOTOR_ASSEMBLE_RETRY_INTERVAL` | `3` | 组装期重发 adopt 间隔 |
| `MOTOR_STATUS_PROBE_TIMEOUT` | `2` | 探活请求读超时 |
| `MOTOR_STATUS_CACHE_TTL` | `1` | 探活缓存 |
| `MOTOR_AGENT_TLS_CERTFILE` / `MOTOR_AGENT_TLS_KEYFILE` | 空 | agent 端口 TLS 证书/私钥（§3.7），须成对；等价 `--ssl-certfile` / `--ssl-keyfile` |

数值型 `MOTOR_*` 在 import 时安全解析（保持数值类型）：`TOPO_TYPE` 不是
Motor 路径时写错只告警并用默认值，不拖垮其他 topo 类型；是 Motor 路径时
import 即点名报错。经 `--instance-info` 选 Motor 路径时，Motor 客户端构造期
再校验一遍原始值，写错同样是点名变量的启动错误，不会静默用默认值。

## 6. 测试

`tests/mock_tests/test_motor_controller_client.py`（78 个用例）覆盖：

- 配置解析：Controller 地址（显式 / RBG DNS / HTTPS / CA）、job_name、role、能力白名单、
  agent_port 与 `--port` 接线、parallel_config、PCP、单端点模式的 `id=0` + `device_num` 约束、
  数值型 env 写错不崩 import 但构造期点名失败、canonical topo_type 与别名规范化；
- 地址与端点组：IPv4 / DNS / 括号 IPv6、端口规范化、重复拒绝、六个入口（含默认）、
  纯 env derive、空组报错、`device_num` 整除校验；
- adopt：请求体不含生命周期字段、hostNetwork 显式 IP、身份持久化与跨 job 隔离、
  替换 Pod 复用持久化 endpoint id（不重用 instance id）、拓扑指纹变更告警、
  409 清除陈旧身份后重试（单端点保 `id=0`、钉住 id 重新套用）、无身份 409 terminal、
  404/405 terminal、503 指数退避、位置回退匹配、非法响应 fail-fast、引擎未就绪跳过；
- 心跳：`status` key 集合、`initial` 转发、非 2xx 去抖后 `abnormal`、503 重新 adopt；
- 探活与 fatal 信号：严格/宽松语义、TTL 缓存、terminal 失败 `/health` 与
  `/ready` 均 503、成功 adopt / 新 client 清除 fatal；
- lifespan：端口未监听时 adopt 延后、关机 `EXIT_EVENT` 先于 `unregister()`、
  端口不开记录 fatal 错误；配置错误在构造期即启动失败；
- 告警：state file 在 `/tmp`、未设显式 endpoint id；TLS 参数成对/存在校验。

执行：

```bash
PYTHONPATH=src pytest tests/mock_tests -q   # 210 passed
```

## 7. 限制

1. **ACTIVE 拓扑不可热改**：需要先让旧 Pod 停止心跳进入 INACTIVE，再重新纳管；
   `device_num` / `parallel_config` 变更同理（409 `topology_mismatch`）。
2. **替换 Pod 清理依赖显式 endpoint id**：单端点与多端点模式都一样；state 文件在
   PVC 上时复用它持久化的 `endpoint_ids`，否则需显式设置 `MOTOR_ENDPOINT_IDS`，
   未设时旧 Pod 记录残留（启动告警）；单端点模式所有 Pod 的 id 都是 0，
   即使显式设置也无法据此区分被替换节点。
3. **非连续 NPU 号**：当前未提供 `device_infos` 覆盖入口，设备故障可能归因到错误实例。
4. **events 路径未接入**：`--events-config` 与 `motor-controller` 互斥，当前明确报错。
5. **TLS 无客户端证书**：出站支持 CA 与关闭校验，入站支持服务端证书
   （`--ssl-certfile/--ssl-keyfile`）；未实现 mTLS 客户端证书
   （Motor 管理面当前也未强制 mTLS）。
6. **fatal 信号需部署配合**：terminal 失败反映在 `GET /health`（503）、
   其就绪别名 `GET /ready` 与状态探活上；readinessProbe 应指向 `/ready`
   （或 `/health`），livenessProbe 不要指向两者，避免配置类 fatal 被重启
   循环放大（示例见 §4.4）。
