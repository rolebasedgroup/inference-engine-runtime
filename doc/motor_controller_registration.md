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
| `agent_port` | `MOTOR_AGENT_PORT`，默认 `9091` | Patio 自身 HTTP 端口 |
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

`status` 的 key 集合必须与本 Pod 的 endpoint id **精确匹配**。错误语义：

| HTTP | 含义 | Patio 处理 |
|------|------|-----------|
| 200 | 成功 | 继续 |
| 503 | 实例不存在（Controller 重启 / 超时清理） | 重新 adopt |
| 500 | endpoint 集合不一致 | 重新 adopt 以对齐 |
| 400/409 | 配置或拓扑冲突 | 400 直接停止；409 先清除陈旧身份重试一次，见 §3.1 |

### 2.4 状态机要点

- 同一 `job_name` 跨 Pod 组装；组装期重复 adopt 会刷新超时，因此按 3s 周期重发。
- ACTIVE + 同拓扑重发幂等，返回 `already_managed=true`。
- ACTIVE 实例拓扑变更返回 409；组装中 / INACTIVE 允许替换节点。
- 心跳 10s 超时（ACTIVE）后实例转 INACTIVE；非 ACTIVE 为 300s。

## 3. Patio 实现映射

| 文件 | 位置 | 职责 |
|------|------|------|
| `src/patio/config.py` | `:21-23` | 新增 `MotorController` 拓扑类型 |
| `src/patio/topo/factory.py` | `:9-19` | `motor-controller` / `motorcontroller` 分发 |
| `src/patio/envs.py` | `:33-78` | 全部 `MOTOR_*` 环境变量 |
| `src/patio/topo/client/motor_controller_client.py` | `:114-730` | 配置解析、地址规范化、端点组 |
| 同上 | `:733-1380` | `MotorControllerTopoClient` |
| `src/patio/topo/status.py` | `:24-43` | 探活回调的进程内交接 |
| `src/patio/api/node_manager_router.py` | `:27-43` | `GET /node-manager/status` |
| `src/patio/app.py` | `:43` | 注册 agent 回调路由 |
| `src/patio/app.py` | `:188-270` | Motor 客户端的 lifespan 启动（端口就绪后再 adopt） |
| `src/patio/app.py` | `:90-145` | 通用 topo 客户端启动（首次 add/adopt + 应用级心跳） |
| `src/patio/application.py` | `:44-58` | `--events-config` 路径明确拒绝 |

### 3.1 实例身份与幂等

1. **实例 ID**：首次 adopt 不传 `instance_id`，由 Controller 分配；`_apply_adopt_response`
   （`:1096`）把 `instance_id` 与按地址匹配到的 `endpoints[].id` 一起写入
   `MOTOR_STATE_FILE`（默认 `/tmp/patio/motor-controller-state.json`）。
2. **容器重启**：`_load_state`（`:1328`）只在 `job_name` 与 `pod_ip` 都匹配时恢复身份，
   避免替换 Pod 复用旧记录。
3. **Controller 重装 / ID 被复用**：adopt 返回 409 时，`_adopt_once`（`:931`）清除持久化身份
   并**重试一次**且不携带 id。若仍 409，则为真实拓扑冲突，`_fail_fatally` 停止重试。
4. **端点 ID 匹配**：优先按 `(ip, business_port)` 匹配；若 Controller/代理改写了业务 IP，
   回退到「响应顺序即请求顺序」的位置匹配。两者都失败时判定响应非法并停止，避免心跳 key
   与实际不一致。
5. **心跳 key**：`_heartbeat_once`（`:1157`）严格用持久化的 endpoint id 组装 `status`，
   保证集合与 Controller 一致。

### 3.2 心跳与探活

- `register()`（`:849`）是 `GroupTopoClient` 的唯一入口，语义为「未纳管则 adopt，已纳管则心跳」。
- 首次成功 adopt 后启动 `patio-motor-controller` 线程（`_ensure_worker`，`:1205`）：
  - `state=assembling`：每 `MOTOR_ASSEMBLE_RETRY_INTERVAL`（3s）重发 adopt 刷新组装超时；
  - 其余状态：每 `MOTOR_HEARTBEAT_INTERVAL`（3s）发心跳；
  - 心跳 503/500：清空 `_adopted` 后重新 adopt；
  - 线程内异常被捕获，避免瞬时 DNS/解析错误杀死唯一心跳线程。
- 应用级心跳线程（`app.py:124-136`，10s）仍会调用 `register()`；此时 worker 已存在，
  `register()` 直接返回，避免请求翻倍与竞态。
- 探活缓存：`status_probe`（`:906`）按 `MOTOR_STATUS_CACHE_TTL`（1s）缓存严格/宽松两种结果。
  严格模式要求全部 endpoint `normal`；宽松模式只要求没有 `abnormal`（`initial` 视为恢复中），
  与 Motor 文档一致。
- 心跳里的状态映射：`200 -> normal`，连接失败或非 2xx -> `abnormal`。

**启动顺序**：Motor 客户端不在 `uvicorn.run` 之前注册，而是在 FastAPI lifespan startup 里
等待本机端口可连接后再 adopt（`app.py:226-270`）。原因：Controller 在组装期会调用
`GET /node-manager/status`，如果 adopt 先于 HTTP 端口监听完成，探活失败会让 Controller
把该节点从实例中移除。关闭时 lifespan 先置 `EXIT_EVENT` 再 `unregister()`，避免被取消的
启动线程在端口关闭后仍发起 adopt。

### 3.3 端点组解析（单端点默认）

`get_worker_endpoints`（`:601`）按优先级解析，首个命中的来源生效：

1. `worker_info["endpoints"]` — 显式完整组（可跨 Pod，交给同一 sidecar）；
2. `MOTOR_INSTANCE_ENDPOINTS` — 逗号分隔，适配只能注入环境变量的部署；
3. `worker_info["ports"]` — 本 Pod 的显式端口列表；
4. `worker_info["endpoint_num"]` / `MOTOR_ENDPOINT_NUM` — 按 `base_port + i*port_step` 生成；
5. `MOTOR_DERIVE_ENDPOINTS` — 由 `parallel_config` + `device_num` 推导（镜像 Motor 的
   `endpoint_num = min(dp_size, device_num // local_world_size)`）；
6. 默认：`get_worker_address` 的单个地址（`instance` > `pod_ip:port` > RBG headless DNS）。

关键约束：

- `sort_endpoints`（`:513`）按 `(host, int(port))` 规范化排序并拒绝重复地址，
  保证重启后端点组顺序稳定；端口收敛为整数形式并校验 `1..65535`。
- 地址支持 IPv4、DNS、带方括号的 IPv6；裸 IPv6 字面量不会被误拆出端口
  （`split_address`，`:463`）。
- 显式来源存在但为空/越界直接报错，不静默退化为单端点，避免漏注册 DP rank。

### 3.4 parallel_config 与 device_num

`get_parallel_config`（`:292`）默认 `dp_size = 本 Pod 端点数`（单端点即 1），并允许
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
`_build_adopt_endpoints` 的校验一致；差异在客户端提前暴露（启动即失败），而不是等 400。

### 3.5 跨节点 PCP

`get_pcp_topology`（`:381`）默认 `(nnodes=1, node_rank=0)`：普通 DP 多 Pod 场景每个 Pod 上报
自己的端点。`nnodes>1` 时 `node_rank` 必须 `< nnodes`；`node_rank != 0` 的端点由 Controller
标记为 headless（不可路由），因此每个 PCP 组至少需要一个 `node_rank=0` 的 Pod。

### 3.6 生命周期边界

- `unregister()`（`:883`）只停止心跳；Controller 在心跳超时后把实例置为 INACTIVE。
  **不调用** `/controller/terminate_instance`：那是故障恢复动作，不是注销接口。
- Patio 不实现 `stop` / `engine_restart` / `engine_ft` 回调，`get_agent_capabilities`（`:242`）
  对 `MOTOR_AGENT_CAPABILITIES` 中的任何其他值直接报错，防止拼写错误意外授权 Controller
  停止/重启一个 Patio 并不拥有的引擎。
- `--events-config` 路径不支持 `motor-controller`：`PatioApplication.__init__`（`application.py:46-58`）
  给出明确报错，因为 adopt 协议需要 per-Pod 持久化身份与心跳 key 集合，无法用无状态事件回调表达。

### 3.7 管理面 TLS

默认 `http://<controller>:1026`。开启 Controller `mgmt_tls_config` 时：

- `MOTOR_CONTROLLER_ENDPOINT=https://<host>:<port>`，或 `MOTOR_CONTROLLER_SCHEME=https`；
- `MOTOR_CONTROLLER_VERIFY=/path/ca.crt` 指定 CA；实验环境可用 `false` 关闭校验。

`get_controller_base_url`（`:140`）与 `get_controller_verify`（`:152`）统一生成 URL 与
`requests` 的 `verify` 参数，adopt 与 heartbeat 共用。

## 4. 部署示例（RBG）

```yaml
env:
  - name: TOPO_TYPE
    value: "motor-controller"
  - name: POD_IP                    # downward API
    valueFrom:
      fieldRef:
        fieldPath: status.podIP
  - name: MOTOR_CONTROLLER_ENDPOINT
    value: "controller-0.s-controller:1026"
  - name: MOTOR_MODEL_NAME
    value: "glm-4"
  - name: MOTOR_JOB_NAME
    value: "{group}-{role}"         # 同一 role 多副本请带 {index}
  - name: MOTOR_DEVICE_NUM
    value: "8"
  - name: MOTOR_PARALLEL_CONFIG
    value: '{"tp_size": 8}'
```

实例信息（`--instance-info`）中 `data.type` 决定角色：

```json
{"topo_type": "motor-controller",
 "data": {"type": "prefill", "port": "8000"}}
```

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
| `MOTOR_AGENT_PORT` | `9091` | Patio HTTP 端口 |
| `MOTOR_AGENT_CAPABILITIES` | `status` | 仅允许 `status` |
| `MOTOR_DISPATCH_CAPABILITIES` | 空 | `prefill_handoff_decode` 等 |
| `MOTOR_PARALLEL_CONFIG` | 空 | JSON 覆盖 parallel_config |
| `MOTOR_DEVICE_NUM` | `0` | 本 Pod 可见 NPU 数 |
| `MOTOR_NNODES` / `MOTOR_NODE_RANK` | `1` / `0` | 跨节点 PCP |
| `MOTOR_ENABLE_MULTI_ENDPOINTS` | `true` | `false` 时需唯一 `id=0` + `device_num` |
| `MOTOR_ENDPOINT_IDS` | 空 | 显式全局 endpoint id 列表 |
| `MOTOR_INSTANCE_ID` | 空 | 显式实例 ID（一般不要设置） |
| `MOTOR_STATE_FILE` | `/tmp/patio/motor-controller-state.json` | 身份持久化 |
| `MOTOR_INSTANCE_ENDPOINTS` | 空 | 显式端点组 |
| `MOTOR_BASE_PORT` / `MOTOR_PORT_STEP` | `10000` / `2` | 生成 DP 端口 |
| `MOTOR_ENDPOINT_NUM` | 空 | 端点数量 |
| `MOTOR_DERIVE_ENDPOINTS` | `false` | 按 parallel_config 推导 |
| `MOTOR_HEARTBEAT_INTERVAL` | `3` | 心跳周期 |
| `MOTOR_HEARTBEAT_TIMEOUT` | `5` | 心跳请求读超时 |
| `MOTOR_HEALTH_PROBE_TIMEOUT` | `3` | 心跳前 `/health` 读超时 |
| `MOTOR_ADOPT_RETRY_TIMES` | `3` | 单次 adopt 的传输层重试次数 |
| `MOTOR_ADOPT_RETRY_INTERVAL` | `2` | 重试间隔 |
| `MOTOR_ASSEMBLE_RETRY_INTERVAL` | `3` | 组装期重发 adopt 间隔 |
| `MOTOR_STATUS_PROBE_TIMEOUT` | `2` | 探活请求读超时 |
| `MOTOR_STATUS_CACHE_TTL` | `1` | 探活缓存 |

## 6. 测试

`tests/mock_tests/test_motor_controller_client.py` 覆盖：

- 配置解析：Controller 地址（显式 / RBG DNS / HTTPS / CA）、job_name、role、能力白名单、
  agent_port、parallel_config、PCP、单端点模式的 `id=0` + `device_num` 约束；
- 地址与端点组：IPv4 / DNS / 括号 IPv6、端口规范化、重复拒绝、六个入口（含默认）、默认单端点、
  空组报错、`device_num` 整除校验；
- adopt：请求体不含生命周期字段、hostNetwork 显式 IP、身份持久化与跨 Pod 隔离、
  409 清除陈旧身份后重试、位置回退匹配、非法响应 fail-fast、400 不重试、引擎未就绪跳过；
- 心跳：`status` key 集合、异常端点映射、503 重新 adopt；
- 探活：严格/宽松语义、TTL 缓存、无探活时的路由响应；
- 工厂与路由注册。

执行：

```bash
PYTHONPATH=src pytest tests/mock_tests -q
```

## 7. 限制

1. **ACTIVE 拓扑不可热改**：需要先让旧 Pod 停止心跳进入 INACTIVE，再重新纳管。
2. **单端点模式不支持自动替换 Pod**：所有 Pod 的 endpoint id 都是 0，Controller 无法据此识别
   被替换节点。
3. **非连续 NPU 号**：当前未提供 `device_infos` 覆盖入口，设备故障可能归因到错误实例。
4. **events 路径未接入**：`--events-config` 与 `motor-controller` 互斥，当前明确报错。
5. **TLS 仅服务端校验**：支持 CA 与关闭校验；未实现客户端证书（Motor 管理面当前也未强制 mTLS）。
